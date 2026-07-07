"""Telegram control/notification bot for the load-test harness.

A thin operational wrapper around :class:`LoadTestOrchestrator` for running the
benchmark on a server and watching it from Telegram. It deliberately exposes
only bounded, benchmark-oriented controls — there is no persistent background
"process" to babysit, only discrete, time-boxed runs:

  * ``/run_benchmark [seconds]`` — run the orchestrator once for a capped
    duration, then post the final *aggregate* report (throughput, latency
    percentiles, error taxonomy) and optionally append it to Google Sheets.
  * ``/status`` — probe the configured RPC endpoints' latency and report the
    live progress of an in-flight run (users, attempts, mined tx/s).
  * ``/help`` — list the available commands.

Only ids in ``telegram.admin_ids`` may issue commands (the bot fails closed).

Run it as a long-lived service:

    python -m skye_bench_evm.tg_bot --config config.toml

or via the ``skye-bench-evm-bot`` console script (see ``deploy/skye-bench-evm.service``
for a systemd unit). Requires the optional 'bot' extra (aiogram); Google Sheets
export additionally needs the 'sheets' extra.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import sys
import time
from typing import Optional
from urllib.parse import urlsplit

from .config import Config, ConfigError, maybe_load_dotenv
from .logging_setup import configure_logging, get_logger, redact_secrets
from .metrics import Report, export_report_to_sheets, render_report
from .orchestrator import LoadTestOrchestrator
from .rpc import disconnect_web3, make_async_web3, redact_url

try:  # optional 'bot' extra
    from aiogram import Bot, Dispatcher
    from aiogram.client.default import DefaultBotProperties
    from aiogram.enums import ParseMode
    from aiogram.filters import Command, CommandObject, CommandStart
    from aiogram.types import Message

    _AIOGRAM_AVAILABLE = True
except ImportError:  # pragma: no cover - exercised only without the extra installed
    _AIOGRAM_AVAILABLE = False

log = get_logger("tg_bot")

# Latency of a per-endpoint /status probe is capped so a dead node can't hang the
# whole command; kept well under Telegram's handler expectations.
_PROBE_TIMEOUT_S = 10.0
# The application deadline is intentionally lower than systemd's 2000-second
# TimeoutStopSec, leaving 100 seconds for session cleanup and process teardown.
GRACEFUL_DRAIN_TIMEOUT_S = 1900.0


# ----------------------------------------------------------------------------- helpers


def _timeboxed_config(base: Config, duration_s: float) -> Config:
    """Return a validated copy of ``base`` bounded to a single time-boxed run.

    The operator's configured ``load.max_total_swaps`` cap is preserved: it can
    only stop the run earlier than the time box, never extend it.
    """
    cfg = copy.deepcopy(base)
    cfg.load.duration_s = duration_s
    cfg.validate()
    return cfg


def _run_label(cfg: Config) -> str:
    """A short, human label identifying the node/config for the Sheets row."""
    host = ""
    if cfg.network.rpc_urls:
        host = urlsplit(cfg.network.rpc_urls[0]).hostname or ""
    return f"chain{cfg.network.chain_id} {host}".strip()


def _parse_seconds(raw: Optional[str]) -> Optional[float]:
    """Parse an optional leading number of seconds from a command argument."""
    if not raw:
        return None
    try:
        value = float(raw.strip().split()[0])
    except (ValueError, IndexError):
        return None
    return value if value > 0 else None


async def _probe_endpoints(cfg: Config) -> list[tuple[str, str]]:
    """Time a lightweight call against each distinct RPC endpoint, concurrently."""
    timeout = min(cfg.network.request_timeout_s, _PROBE_TIMEOUT_S)

    async def probe(url: str) -> tuple[str, str]:
        try:
            w3 = await make_async_web3(url, timeout_s=timeout, poa=cfg.network.poa)
        except Exception as exc:
            return redact_url(url), f"connect error: {type(exc).__name__}"
        start = time.perf_counter()
        try:
            block = await asyncio.wait_for(w3.eth.get_block_number(), timeout=timeout)
            elapsed_ms = (time.perf_counter() - start) * 1000.0
            return redact_url(url), f"{elapsed_ms:8.1f} ms   block={block}"
        except Exception as exc:
            return redact_url(url), f"error: {type(exc).__name__}"
        finally:
            await disconnect_web3(w3)

    urls = list(dict.fromkeys(cfg.network.rpc_urls))  # de-dup, keep order
    return list(await asyncio.gather(*(probe(u) for u in urls)))


def _render_status(controller: "BenchmarkController", latencies: list[tuple[str, str]]) -> str:
    lines = ["==== RPC ENDPOINT LATENCY ===="]
    for url, info in latencies:
        lines.append(f" {url}   {info}")
    lines.append("")
    orchestrator = controller.orchestrator
    if controller.is_running and orchestrator is not None:
        s = orchestrator.live_status()
        lines.append("==== ACTIVE RUN ====")
        lines.append(f" users           : {s['users']}")
        lines.append(f" elapsed         : {s['elapsed_s']:.1f} s")
        lines.append(f" attempts        : {s['attempts']}")
        lines.append(f" confirmed       : {s['confirmed']}")
        lines.append(f" reverted        : {s['reverted']}")
        lines.append(f" submit failures : {s['submit_failed']}")
        lines.append(f" mined tx/s      : {s['confirm_tps']:.2f}")
    else:
        lines.append("no benchmark run in progress")
    return "\n".join(lines)


# ----- MarkdownV2 formatting -------------------------------------------------

_MD_SPECIALS = set("_*[]()~`>#+-=|{}.!\\")


def _md_escape(text: str) -> str:
    """Escape a plain string for Telegram MarkdownV2 body text."""
    text = redact_secrets(text)
    return "".join("\\" + ch if ch in _MD_SPECIALS else ch for ch in text)


def _code_block(text: str) -> str:
    """Wrap monospaced content in a MarkdownV2 fenced block."""
    text = redact_secrets(text)
    escaped = text.replace("\\", "\\\\").replace("`", "\\`")
    return f"```\n{escaped}\n```"


async def _safe_send(bot: "Bot", chat_id: int, text: str) -> None:
    """Send a message, logging (not raising) on a delivery failure.

    Used everywhere the background run reports to the operator: a transient
    Telegram error (network blip, 429/5xx, blocked bot) must never crash the
    fire-and-forget run task.
    """
    try:
        await bot.send_message(chat_id, redact_secrets(text))
    except Exception as exc:  # noqa: BLE001 - delivery is best-effort
        log.warning("failed to deliver message to chat %s: %s", chat_id, exc)


def _log_task_exception(task: "asyncio.Task[object]") -> None:
    """Done-callback: surface an exception that escaped a fire-and-forget task."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("benchmark-run task crashed: %r", exc)


# ----------------------------------------------------------------------------- controller


class BenchmarkController:
    """Owns the single-run-at-a-time lifecycle of the orchestrator.

    A run is launched as a background task so command handlers return promptly
    and ``/status`` can read the live orchestrator while a run is in flight.
    """

    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        self._orchestrator: Optional[LoadTestOrchestrator] = None
        self._task: Optional[asyncio.Task[None]] = None

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def orchestrator(self) -> Optional[LoadTestOrchestrator]:
        return self._orchestrator

    def resolve_duration(self, requested: Optional[float]) -> float:
        tg = self._cfg.telegram
        duration = requested if (requested and requested > 0) else tg.default_run_duration_s
        return min(duration, tg.max_run_duration_s)

    def launch(self, duration_s: float, *, chat_id: int, bot: "Bot") -> bool:
        """Start a background run. Returns False if one is already in flight."""
        if self.is_running:
            return False
        self._task = asyncio.create_task(
            self._run_and_report(duration_s, chat_id=chat_id, bot=bot),
            name="benchmark-run",
        )
        # The task is fire-and-forget; surface any escaped error instead of
        # letting it vanish into "Task exception was never retrieved".
        self._task.add_done_callback(_log_task_exception)
        return True

    def request_stop(self) -> bool:
        """Ask an in-flight run to drain and stop early. Returns False if idle."""
        if self.is_running and self._orchestrator is not None:
            self._orchestrator.request_stop()
            return True
        return False

    async def shutdown(self, *, timeout_s: Optional[float] = None) -> None:
        """On service stop: ask an in-flight run to drain and await it fully.

        Awaiting the run task to completion means every VirtualUser has run its
        ``finally`` recovery — the final round trip's reverse leg (approve +
        stablecoin->native), which is what keeps wallet state consistent. The
        default drain budget covers the longest in-flight four-transaction phase
        plus the configured final recovery, while remaining below systemd's
        TimeoutStopSec so cleanup can complete before SIGKILL.
        """
        task = self._task
        if task is None or task.done():
            return
        if timeout_s is None:
            timeout_s = GRACEFUL_DRAIN_TIMEOUT_S
        self.request_stop()
        log.info("draining in-flight benchmark run before shutdown (<=%.0fs)", timeout_s)
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout_s)
        except asyncio.TimeoutError:
            log.critical("run did not drain within %.0fs; aborting service shutdown", timeout_s)
            raise RuntimeError(
                f"benchmark did not complete durable recovery within {timeout_s:.0f}s"
            )
        except Exception as exc:  # noqa: BLE001 - already reported to the operator
            log.debug("drained run finished with an already-reported failure: %s", exc)

    async def _run_and_report(self, duration_s: float, *, chat_id: int, bot: "Bot") -> None:
        cfg = self._cfg
        try:
            run_cfg = _timeboxed_config(cfg, duration_s)
            # install_signal_handlers=False: the bot's aiogram polling loop owns
            # SIGINT/SIGTERM; the orchestrator must not replace those handlers.
            orchestrator = LoadTestOrchestrator(run_cfg, install_signal_handlers=False)
            self._orchestrator = orchestrator
            report = await orchestrator.run()
        except (ConfigError, FileNotFoundError, ValueError) as exc:
            await _safe_send(bot, chat_id, _md_escape(f"Run aborted ({type(exc).__name__}): {exc}"))
            return
        except Exception as exc:  # noqa: BLE001 - report and keep the bot alive
            log.exception("benchmark run failed")
            await _safe_send(bot, chat_id, _md_escape(f"Benchmark run failed: {exc}"))
            return
        finally:
            self._orchestrator = None

        await _safe_send(bot, chat_id, _code_block(render_report(report)))
        await self._maybe_export(report, chat_id=chat_id, bot=bot)

    async def _maybe_export(self, report: Report, *, chat_id: int, bot: "Bot") -> None:
        if not self._cfg.sheets.enabled:
            return
        try:
            await export_report_to_sheets(self._cfg.sheets, report, label=_run_label(self._cfg))
        except Exception as exc:  # noqa: BLE001 - export is best-effort
            log.warning("sheets export failed: %s", exc)
            await _safe_send(bot, chat_id, _md_escape(f"Sheets export failed: {exc}"))
            return
        await _safe_send(bot, chat_id, _md_escape("Aggregate report appended to Google Sheets."))


# ----------------------------------------------------------------------------- dispatcher


_HELP_TEXT = (
    "EVM benchmark bot — authorized load testing only.\n"
    "\n"
    "/run_benchmark [seconds]  run one time-boxed benchmark, then post the report\n"
    "/status                   RPC endpoint latency + live run progress\n"
    "/stop                     ask an in-flight run to drain and stop early\n"
    "/help                     show this message"
)


def _authorized(message: "Message", cfg: Config) -> bool:
    user = message.from_user
    return user is not None and user.id in set(cfg.telegram.admin_ids)


def _build_dispatcher(cfg: Config) -> tuple["Bot", "Dispatcher", BenchmarkController]:
    bot = Bot(
        cfg.telegram.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.MARKDOWN_V2),
    )
    dp = Dispatcher()
    controller = BenchmarkController(cfg)

    async def _deny(message: "Message") -> None:
        log.warning(
            "rejected command from unauthorized user id=%s", getattr(message.from_user, "id", None)
        )
        await message.answer(_md_escape("Unauthorized."))

    @dp.message(CommandStart())
    async def _start(message: "Message") -> None:
        if not _authorized(message, cfg):
            await _deny(message)
            return
        await message.answer(_code_block(_HELP_TEXT))

    @dp.message(Command("help"))
    async def _help(message: "Message") -> None:
        if not _authorized(message, cfg):
            await _deny(message)
            return
        await message.answer(_code_block(_HELP_TEXT))

    @dp.message(Command("run_benchmark"))
    async def _run_benchmark(message: "Message", command: "CommandObject") -> None:
        if not _authorized(message, cfg):
            await _deny(message)
            return
        if controller.is_running:
            await message.answer(_md_escape("A benchmark run is already in progress. Use /status."))
            return
        duration = controller.resolve_duration(_parse_seconds(command.args))
        started = controller.launch(duration, chat_id=message.chat.id, bot=bot)
        if started:
            await message.answer(
                _md_escape(f"Starting a {duration:.0f}s benchmark run. The report will follow.")
            )
        else:
            await message.answer(_md_escape("A benchmark run is already in progress. Use /status."))

    @dp.message(Command("status"))
    async def _status(message: "Message") -> None:
        if not _authorized(message, cfg):
            await _deny(message)
            return
        await message.answer(_md_escape("Probing endpoints…"))
        latencies = await _probe_endpoints(cfg)
        await message.answer(_code_block(_render_status(controller, latencies)))

    @dp.message(Command("stop"))
    async def _stop(message: "Message") -> None:
        if not _authorized(message, cfg):
            await _deny(message)
            return
        if controller.request_stop():
            await message.answer(
                _md_escape("Stop requested; the current run will drain and finish.")
            )
        else:
            await message.answer(_md_escape("No benchmark run is in progress."))

    return bot, dp, controller


async def _serve(cfg: Config) -> None:
    bot, dp, controller = _build_dispatcher(cfg)
    log.info(
        "starting Telegram benchmark bot (admins=%s, sheets=%s)",
        cfg.telegram.admin_ids,
        "on" if cfg.sheets.enabled else "off",
    )
    try:
        # aiogram owns SIGINT/SIGTERM here (the orchestrator opts out), so systemd
        # stop unblocks this call cleanly; we then drain any in-flight run.
        await dp.start_polling(bot, handle_signals=True)
    finally:
        try:
            await controller.shutdown()
        finally:
            await bot.session.close()


# ----------------------------------------------------------------------------- entrypoint


def _parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="skye-bench-evm-bot",
        description="Telegram monitoring bot for the EVM benchmark harness.",
    )
    p.add_argument("-c", "--config", default="config.toml", help="path to the TOML config file")
    p.add_argument("--log-level", help="override logging.level (e.g. DEBUG)")
    p.add_argument(
        "--env",
        default=".env",
        help="dotenv file to load SKYE_* overrides from (skipped if missing)",
    )
    return p.parse_args(argv)


def run_cli(argv: list[str] | None = None) -> int:
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    maybe_load_dotenv(args.env)
    configure_logging(level=args.log_level or "INFO", json_output=False)

    if not _AIOGRAM_AVAILABLE:
        log.error(
            "aiogram is not installed; install the 'bot' extra: pip install 'skye-bench-evm[bot]'"
        )
        return 1

    try:
        cfg = Config.from_file(args.config)
    except ConfigError as exc:
        log.error("configuration error: %s", exc)
        return 1

    if args.log_level:
        cfg.logging.level = args.log_level
    configure_logging(level=cfg.logging.level, json_output=cfg.logging.json)

    if not cfg.telegram.enabled:
        log.error("telegram.enabled is false; enable it (with bot_token/admin_ids) to run the bot")
        return 1
    if not cfg.telegram.bot_token:
        log.error("telegram.bot_token is empty; set it or supply SKYE_TELEGRAM__BOT_TOKEN")
        return 1

    try:
        asyncio.run(_serve(cfg))
    except KeyboardInterrupt:
        log.warning("interrupted")
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(run_cli())
