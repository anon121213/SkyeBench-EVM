"""Command-line entrypoint: ``python -m skye_bench_evm``.

Loads configuration (TOML + SKYE_* env overrides), applies a few CLI overrides,
runs the load test, and optionally writes the JSON report to a file.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from .config import Config, ConfigError, maybe_load_dotenv
from .dex_client import DexClientError
from .logging_setup import configure_logging, get_logger
from .orchestrator import LoadTestOrchestrator
from .rpc import RpcError
from .wallets import WalletLoadError

log = get_logger("main")

# Expected operational failures: report concisely (no traceback).
_OPERATIONAL_ERRORS = (
    RpcError,
    DexClientError,
    WalletLoadError,
    ConfigError,
    FileNotFoundError,
    ValueError,
)


def _parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="skye-bench-evm",
        description="Async EVM load tester for V2 DEX routers and RPC nodes.",
    )
    p.add_argument("-c", "--config", default="config.toml", help="path to the TOML config file")
    p.add_argument("--users", type=int, help="override load.concurrent_users")
    p.add_argument("--duration", type=float, help="override load.duration_s (seconds)")
    p.add_argument("--max-swaps", type=int, help="override load.max_total_swaps")
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="build and sign but do not broadcast (overrides safety.dry_run)",
    )
    p.add_argument("--log-level", help="override logging.level (e.g. DEBUG)")
    p.add_argument("--json-logs", action="store_true", help="emit logs as JSON lines")
    p.add_argument(
        "--report-out",
        help="write the final JSON report to this path in addition to stdout",
    )
    p.add_argument(
        "--env",
        default=".env",
        help="dotenv file to load SKYE_* overrides from (skipped if missing)",
    )
    return p.parse_args(argv)


def _apply_overrides(cfg: Config, args: argparse.Namespace) -> None:
    if args.users is not None:
        cfg.load.concurrent_users = args.users
    if args.duration is not None:
        cfg.load.duration_s = args.duration
    if args.max_swaps is not None:
        cfg.load.max_total_swaps = args.max_swaps
    if args.dry_run:
        cfg.safety.dry_run = True
    if args.log_level:
        cfg.logging.level = args.log_level
    if args.json_logs:
        cfg.logging.json = True
    cfg.validate()  # re-validate after mutation


async def _run(cfg: Config, report_out: str | None) -> int:
    orchestrator = LoadTestOrchestrator(cfg)
    report = await orchestrator.run()

    payload = json.dumps(report.as_dict(), indent=2, ensure_ascii=False)
    print(payload)
    if report_out:
        Path(report_out).write_text(payload, encoding="utf-8")
        log.info("report written to %s", report_out)

    # Non-zero exit if we attempted swaps but the node accepted none of them —
    # useful as a CI signal that the endpoint/router is fully unhealthy.
    # Accepted = anything that made it past broadcast (confirmed, reverted,
    # fire-and-forget submitted, or awaiting a late receipt).
    if report.attempts > 0 and report.attempts == report.submit_failed:
        return 2
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    maybe_load_dotenv(args.env)

    # Bootstrap logging early with CLI-provided level so config errors are visible.
    configure_logging(level=args.log_level or "INFO", json_output=args.json_logs)

    try:
        cfg = Config.from_file(args.config)
    except ConfigError as exc:
        log.error("configuration error: %s", exc)
        return 1

    try:
        _apply_overrides(cfg, args)
    except ConfigError as exc:
        log.error("configuration error after overrides: %s", exc)
        return 1
    # Reconfigure logging with the final, merged settings.
    configure_logging(level=cfg.logging.level, json_output=cfg.logging.json)

    try:
        return asyncio.run(_run(cfg, args.report_out))
    except KeyboardInterrupt:
        log.warning("interrupted")
        return 130
    except _OPERATIONAL_ERRORS as exc:
        log.error("load test aborted: %s: %s", type(exc).__name__, exc)
        return 1
    except Exception as exc:  # noqa: BLE001 - unexpected: keep the traceback
        log.exception("unexpected failure: %s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
