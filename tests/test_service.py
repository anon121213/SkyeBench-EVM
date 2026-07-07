from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from _fixtures import TEST_PRIVATE_KEY, write_config
from eth_account import Account

from skye_bench_evm import tg_bot
from skye_bench_evm.config import Config, ConfigError
from skye_bench_evm.metrics import (
    SHEETS_HEADER,
    MetricsCollector,
    SheetsExporter,
    render_report,
    report_to_row,
)
from skye_bench_evm.models import Wallet
from skye_bench_evm.orchestrator import LoadTestOrchestrator, _linear_start_delays
from skye_bench_evm.pending_state import PendingStateError, PendingTransaction


def _fixture_config(extra: str = "") -> Config:
    with tempfile.TemporaryDirectory() as temp_dir:
        return Config.from_file(write_config(Path(temp_dir), extra))


class TelegramConfigTests(unittest.TestCase):
    def test_defaults_are_disabled(self) -> None:
        cfg = _fixture_config()
        self.assertFalse(cfg.telegram.enabled)
        self.assertFalse(cfg.sheets.enabled)

    def test_enabled_telegram_requires_token_and_admin(self) -> None:
        with self.assertRaisesRegex(ConfigError, "telegram.bot_token"):
            _fixture_config("\n[telegram]\nenabled = true\n")

    def test_admin_ids_from_env_coerced_to_ints(self) -> None:
        env = {
            "SKYE_TELEGRAM__ENABLED": "true",
            "SKYE_TELEGRAM__BOT_TOKEN": "123:abc",
            "SKYE_TELEGRAM__ADMIN_IDS": "11111111, 22222222",
        }
        with patch.dict(os.environ, env, clear=False):
            cfg = _fixture_config()
        self.assertEqual(cfg.telegram.admin_ids, [11111111, 22222222])

    def test_max_run_duration_must_not_be_below_default(self) -> None:
        with self.assertRaisesRegex(ConfigError, "max_run_duration_s"):
            _fixture_config("\n[telegram]\ndefault_run_duration_s = 600\nmax_run_duration_s = 60\n")


class SheetsRowTests(unittest.TestCase):
    def _report(self):
        m = MetricsCollector()
        m.start()
        m.stop()
        return m.snapshot()

    def test_row_matches_header_width(self) -> None:
        row = report_to_row(self._report(), label="chain8453 node.example.test", timestamp="t0")
        self.assertEqual(len(row), len(SHEETS_HEADER))

    def test_row_carries_label_and_timestamp(self) -> None:
        row = report_to_row(self._report(), label="node-a", timestamp="2026-07-06T00:00:00Z")
        self.assertEqual(row[SHEETS_HEADER.index("timestamp")], "2026-07-06T00:00:00Z")
        self.assertEqual(row[SHEETS_HEADER.index("label")], "node-a")

    def test_render_report_is_plain_text(self) -> None:
        text = render_report(self._report())
        self.assertIn("LOAD TEST REPORT", text)


class TimeboxTests(unittest.TestCase):
    def test_timeboxed_config_bounds_the_run_and_keeps_the_swap_cap(self) -> None:
        base = _fixture_config()
        boxed = tg_bot._timeboxed_config(base, 45.0)
        self.assertEqual(boxed.load.duration_s, 45.0)
        # The operator's configured swap cap survives a bot-triggered run: it
        # can only stop the run earlier than the time box.
        self.assertEqual(boxed.load.max_total_swaps, base.load.max_total_swaps)
        self.assertEqual(boxed.load.max_total_swaps, 7)
        # The base config is left untouched (deep-copied).
        self.assertEqual(base.load.duration_s, 120.0)

    def test_parse_seconds(self) -> None:
        self.assertEqual(tg_bot._parse_seconds("90"), 90.0)
        self.assertIsNone(tg_bot._parse_seconds(None))
        self.assertIsNone(tg_bot._parse_seconds("abc"))
        self.assertIsNone(tg_bot._parse_seconds("-5"))

    def test_markdown_escaping(self) -> None:
        self.assertEqual(tg_bot._md_escape("a.b-c"), "a\\.b\\-c")
        self.assertTrue(tg_bot._code_block("x").startswith("```"))


class OrchestratorSignalOptOutTests(unittest.TestCase):
    def test_signal_handlers_are_opt_in(self) -> None:
        cfg = _fixture_config()
        # The bot constructs the orchestrator with signals disabled so it cannot
        # clobber aiogram's SIGINT/SIGTERM handlers.
        self.assertFalse(LoadTestOrchestrator(cfg, install_signal_handlers=False)._install_signals)
        # The CLI keeps the default so Ctrl-C still drains a run.
        self.assertTrue(LoadTestOrchestrator(cfg)._install_signals)


class OrchestratorPendingScopeTests(unittest.IsolatedAsyncioTestCase):
    async def test_foreign_chain_pending_entry_blocks_run(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            cfg = _fixture_config()
            cfg.files.pending_state_path = str(Path(temp_dir, "pending.sqlite3"))
            orchestrator = LoadTestOrchestrator(cfg, install_signal_handlers=False)
            await orchestrator._pending_store.initialize()
            wallet = Wallet(index=0, signer=Account.from_key(TEST_PRIVATE_KEY))
            await orchestrator._pending_store.record(
                PendingTransaction(
                    chain_id=8453,
                    address=wallet.address,
                    nonce=1,
                    tx_hash="0x" + "12" * 32,
                    operation="approve_stable",
                    raw_tx=b"signed",
                )
            )

            with self.assertRaisesRegex(PendingStateError, "outside the active run scope"):
                await orchestrator._validate_pending_scope([wallet])


class OrchestratorDrainTests(unittest.IsolatedAsyncioTestCase):
    async def test_drive_assigns_configured_linear_start_delays(self) -> None:
        cfg = _fixture_config()
        cfg.logging.progress_interval_s = 0
        cfg.load.ramp_up_s = 6.0
        orchestrator = LoadTestOrchestrator(cfg, install_signal_handlers=False)
        delays: list[float] = []

        class RecordingUser:
            async def run(self, start_delay_s: float = 0.0) -> None:
                delays.append(start_delay_s)

        await orchestrator._drive([RecordingUser(), RecordingUser(), RecordingUser()])

        self.assertEqual(delays, [0.0, 3.0, 6.0])

    def test_linear_start_delays_handle_edge_cases(self) -> None:
        self.assertEqual(_linear_start_delays(0, 10.0), [])
        self.assertEqual(_linear_start_delays(1, 10.0), [0.0])
        self.assertEqual(_linear_start_delays(3, 0.0), [0.0, 0.0, 0.0])
        self.assertEqual(_linear_start_delays(3, 10.0), [0.0, 5.0, 10.0])

    async def test_critical_user_failure_stops_and_drains_peer_tasks(self) -> None:
        cfg = _fixture_config()
        cfg.logging.progress_interval_s = 0
        orchestrator = LoadTestOrchestrator(cfg, install_signal_handlers=False)
        peer_drained = asyncio.Event()

        class FailingUser:
            async def run(self, start_delay_s: float = 0.0) -> None:
                raise RuntimeError("critical recovery failure")

        class PeerUser:
            async def run(self, start_delay_s: float = 0.0) -> None:
                try:
                    await orchestrator._stop.wait()
                finally:
                    peer_drained.set()

        with self.assertRaises(ExceptionGroup):
            await orchestrator._drive([FailingUser(), PeerUser()])

        self.assertTrue(peer_drained.is_set())


class GracefulShutdownTests(unittest.IsolatedAsyncioTestCase):
    async def test_controller_leaves_systemd_teardown_margin(self) -> None:
        cfg = _fixture_config()
        controller = tg_bot.BenchmarkController(cfg)
        blocker = asyncio.Event()
        task = asyncio.create_task(blocker.wait())
        controller._task = task

        class Orchestrator:
            def request_stop(self) -> None:
                pass

        controller._orchestrator = Orchestrator()
        wait_for = AsyncMock(return_value=None)
        with patch.object(tg_bot.asyncio, "wait_for", wait_for):
            await controller.shutdown()

        self.assertEqual(
            wait_for.await_args.kwargs["timeout"],
            tg_bot.GRACEFUL_DRAIN_TIMEOUT_S,
        )
        self.assertEqual(tg_bot.GRACEFUL_DRAIN_TIMEOUT_S, 1900.0)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def test_controller_raises_when_drain_deadline_is_exhausted(self) -> None:
        cfg = _fixture_config()
        controller = tg_bot.BenchmarkController(cfg)
        blocker = asyncio.Event()
        task = asyncio.create_task(blocker.wait())
        controller._task = task

        class Orchestrator:
            def request_stop(self) -> None:
                pass

        controller._orchestrator = Orchestrator()
        with (
            patch.object(tg_bot.asyncio, "wait_for", AsyncMock(side_effect=asyncio.TimeoutError)),
            self.assertRaisesRegex(RuntimeError, "durable recovery"),
        ):
            await controller.shutdown()

        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


class ExportPeriodicTests(unittest.IsolatedAsyncioTestCase):
    def _exporter_counting(self, calls: list) -> SheetsExporter:
        exp = SheetsExporter(service_account_path="x", spreadsheet_id="y")

        async def fake_export(report, *, label: str = "", timestamp=None) -> None:
            calls.append(1)

        exp.export = fake_export  # type: ignore[method-assign]
        return exp

    async def test_no_export_when_already_stopped(self) -> None:
        calls: list = []
        stop = asyncio.Event()
        stop.set()
        await self._exporter_counting(calls).export_periodic(
            lambda: None, interval_s=0.01, stop_event=stop
        )
        self.assertEqual(calls, [])

    async def test_no_export_when_stopped_during_wait(self) -> None:
        calls: list = []
        stop = asyncio.Event()
        exp = self._exporter_counting(calls)

        async def stopper() -> None:
            await asyncio.sleep(0.02)
            stop.set()

        task = asyncio.create_task(stopper())
        await exp.export_periodic(lambda: None, interval_s=5.0, stop_event=stop)
        await task
        self.assertEqual(calls, [])

    async def test_exports_when_interval_elapses(self) -> None:
        calls: list = []
        stop = asyncio.Event()
        exp = SheetsExporter(service_account_path="x", spreadsheet_id="y")

        async def fake_export(report, *, label: str = "", timestamp=None) -> None:
            calls.append(1)
            stop.set()  # stop after the first interval-triggered export

        exp.export = fake_export  # type: ignore[method-assign]
        await exp.export_periodic(lambda: None, interval_s=0.01, stop_event=stop)
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
