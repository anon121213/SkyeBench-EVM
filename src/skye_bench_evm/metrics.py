"""In-memory metrics collection and reporting.

This is the actual point of the tool: quantifying how the RPC nodes and the DEX
router behave under concurrent load. We track submit/confirm latency
distributions, throughput, and a taxonomy of failures. All recording happens on
the single asyncio event loop, so plain attribute mutation is safe without locks
(no ``await`` occurs inside a record call).
"""

from __future__ import annotations

import asyncio
import json
import math
import random
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Optional

from .logging_setup import get_logger, register_secret
from .models import TxOutcome, TxResult
from .secure_files import SecureFileError, open_private_text

if TYPE_CHECKING:  # avoid importing config at runtime (keeps this module light)
    from .config import SheetsConfig

log = get_logger("metrics")


# Cap on raw latency samples retained per stream. Past this, the reservoir
# rotates samples in place (Algorithm R) so memory stays flat over an
# arbitrarily long run instead of growing one float per transaction forever.
# ~200k floats is ~1.6 MB per stream; count/min/max/mean stay exact and the
# retained sample keeps percentiles representative.
_DEFAULT_MAX_SAMPLES = 200_000


def _percentile(sorted_samples: list[float], pct: float) -> float:
    """Nearest-rank percentile over a pre-sorted, non-empty list."""
    if not sorted_samples:
        return 0.0
    if len(sorted_samples) == 1:
        return sorted_samples[0]
    rank = pct / 100.0 * (len(sorted_samples) - 1)
    lo = int(rank)
    hi = min(lo + 1, len(sorted_samples) - 1)
    frac = rank - lo
    return sorted_samples[lo] * (1 - frac) + sorted_samples[hi] * frac


@dataclass(slots=True)
class LatencyStats:
    count: int
    min_ms: float
    max_ms: float
    avg_ms: float
    p50_ms: float
    p90_ms: float
    p95_ms: float
    p99_ms: float

    @classmethod
    def from_samples(cls, samples: list[float]) -> "LatencyStats":
        if not samples:
            return cls(0, 0, 0, 0, 0, 0, 0, 0)
        s = sorted(samples)
        return cls(
            count=len(s),
            min_ms=round(s[0], 2),
            max_ms=round(s[-1], 2),
            avg_ms=round(sum(s) / len(s), 2),
            p50_ms=round(_percentile(s, 50), 2),
            p90_ms=round(_percentile(s, 90), 2),
            p95_ms=round(_percentile(s, 95), 2),
            p99_ms=round(_percentile(s, 99), 2),
        )


@dataclass(slots=True)
class Report:
    elapsed_s: float
    attempts: int
    confirmed: int
    reverted: int
    submitted_only: int
    submit_failed: int
    receipt_timeout: int
    outcomes: dict[str, int]
    operations: dict[str, int]
    error_classes: dict[str, int]
    submit_latency: LatencyStats
    confirm_latency: LatencyStats
    total_gas_used: int
    submit_tps: float
    confirm_tps: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "elapsed_s": self.elapsed_s,
            "attempts": self.attempts,
            "confirmed": self.confirmed,
            "reverted": self.reverted,
            "submitted_only": self.submitted_only,
            "submit_failed": self.submit_failed,
            "receipt_timeout": self.receipt_timeout,
            "outcomes": self.outcomes,
            "operations": self.operations,
            "error_classes": self.error_classes,
            "submit_latency": _stats_dict(self.submit_latency),
            "confirm_latency": _stats_dict(self.confirm_latency),
            "total_gas_used": self.total_gas_used,
            "submit_tps": self.submit_tps,
            "confirm_tps": self.confirm_tps,
        }


def _stats_dict(s: LatencyStats) -> dict[str, int | float]:
    return {
        "count": s.count,
        "min_ms": s.min_ms,
        "max_ms": s.max_ms,
        "avg_ms": s.avg_ms,
        "p50_ms": s.p50_ms,
        "p90_ms": s.p90_ms,
        "p95_ms": s.p95_ms,
        "p99_ms": s.p99_ms,
    }


class _LatencyReservoir:
    """Bounded, cyclically-rotated sample buffer for one latency stream.

    Retains exact count, sum, min and max; caps the raw samples used for
    percentile estimation at ``max_samples`` via reservoir sampling (Algorithm
    R), so a long-running benchmark cannot grow this without bound. The RNG is
    seeded for reproducibility — it only decides which samples are retained once
    the cap is reached, never the traffic itself.
    """

    __slots__ = ("_max", "_rng", "_samples", "_seen", "_sum", "_min", "_max_v")

    def __init__(self, max_samples: int, *, rng: Optional[random.Random] = None) -> None:
        self._max = max_samples
        # Deterministic reservoir sampling is intentional and not used for
        # authentication, keys, identifiers or traffic generation.
        self._rng = rng if rng is not None else random.Random(0)  # nosec B311
        self._samples: list[float] = []
        self._seen = 0
        self._sum = 0.0
        self._min = math.inf
        self._max_v = -math.inf

    def add(self, value: float) -> None:
        self._seen += 1
        self._sum += value
        if value < self._min:
            self._min = value
        if value > self._max_v:
            self._max_v = value
        if len(self._samples) < self._max:
            self._samples.append(value)
        else:
            j = self._rng.randrange(self._seen)
            if j < self._max:
                self._samples[j] = value

    def stats(self) -> "LatencyStats":
        if self._seen == 0:
            return LatencyStats(0, 0, 0, 0, 0, 0, 0, 0)
        s = sorted(self._samples)
        return LatencyStats(
            count=self._seen,
            min_ms=round(self._min, 2),
            max_ms=round(self._max_v, 2),
            avg_ms=round(self._sum / self._seen, 2),
            p50_ms=round(_percentile(s, 50), 2),
            p90_ms=round(_percentile(s, 90), 2),
            p95_ms=round(_percentile(s, 95), 2),
            p99_ms=round(_percentile(s, 99), 2),
        )


class MetricsCollector:
    def __init__(
        self,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        max_samples: int = _DEFAULT_MAX_SAMPLES,
    ) -> None:
        self._monotonic = monotonic
        self._start: Optional[float] = None
        self._stop: Optional[float] = None
        self._attempts = 0
        self._outcomes: Counter[str] = Counter()
        self._operations: Counter[str] = Counter()
        self._errors: Counter[str] = Counter()
        self._submit_latency = _LatencyReservoir(max_samples)
        self._confirm_latency = _LatencyReservoir(max_samples)
        self._total_gas = 0

    def start(self) -> None:
        self._start = self._monotonic()

    def stop(self) -> None:
        self._stop = self._monotonic()

    def record(self, result: TxResult) -> None:
        self._attempts += 1
        self._outcomes[result.outcome.value] += 1
        self._operations[result.operation] += 1
        if result.error_class:
            self._errors[result.error_class] += 1
        if result.submit_latency_ms is not None:
            self._submit_latency.add(result.submit_latency_ms)
        if result.confirm_latency_ms is not None:
            self._confirm_latency.add(result.confirm_latency_ms)
        if result.gas_used:
            self._total_gas += result.gas_used

    # ---- reporting ----------------------------------------------------------

    @property
    def elapsed_s(self) -> float:
        if self._start is None:
            return 0.0
        end = self._stop if self._stop is not None else self._monotonic()
        return max(end - self._start, 1e-9)

    def _count(self, outcome: TxOutcome) -> int:
        return self._outcomes.get(outcome.value, 0)

    def snapshot(self) -> Report:
        elapsed = self.elapsed_s
        rate_window = max(elapsed, 1e-9)
        confirmed = self._count(TxOutcome.CONFIRMED)
        submitted_only = self._count(TxOutcome.SUBMITTED)
        submit_failed = self._count(TxOutcome.SUBMIT_FAILED)
        # Every attempt that was accepted for broadcast, regardless of on-chain
        # outcome (confirmed, reverted, timed-out receipt, or fire-and-forget).
        broadcast_ok = self._attempts - submit_failed
        return Report(
            elapsed_s=round(elapsed, 3),
            attempts=self._attempts,
            confirmed=confirmed,
            reverted=self._count(TxOutcome.REVERTED),
            submitted_only=submitted_only,
            submit_failed=submit_failed,
            receipt_timeout=self._count(TxOutcome.RECEIPT_TIMEOUT),
            outcomes=dict(self._outcomes),
            operations=dict(self._operations),
            error_classes=dict(self._errors),
            submit_latency=self._submit_latency.stats(),
            confirm_latency=self._confirm_latency.stats(),
            total_gas_used=self._total_gas,
            submit_tps=round(broadcast_ok / rate_window, 3),
            confirm_tps=round(confirmed / rate_window, 3),
        )

    def format_report(self) -> str:
        return render_report(self.snapshot())

    def format_progress(self) -> str:
        return render_progress(self.snapshot())


# ----------------------------------------------------------------------------- rendering
#
# Free functions so callers holding a plain ``Report`` (e.g. the Telegram bot,
# which receives a Report back from the orchestrator) can render it without a
# live collector.


def render_report(r: Report) -> str:
    lines = [
        "",
        "==================== LOAD TEST REPORT ====================",
        f" duration            : {r.elapsed_s:.2f} s",
        f" transaction attempts: {r.attempts}",
        f" confirmed (status=1): {r.confirmed}",
        f" reverted  (status=0): {r.reverted}",
        f" submitted (no wait) : {r.submitted_only}",
        f" submit failures     : {r.submit_failed}",
        f" receipt timeouts    : {r.receipt_timeout}",
        f" throughput (submit) : {r.submit_tps:.2f} tx/s",
        f" throughput (mined)  : {r.confirm_tps:.2f} tx/s",
        f" total gas used      : {r.total_gas_used}",
        "",
        " submit latency (ms)  "
        f": p50={r.submit_latency.p50_ms} p90={r.submit_latency.p90_ms} "
        f"p95={r.submit_latency.p95_ms} p99={r.submit_latency.p99_ms} "
        f"max={r.submit_latency.max_ms}",
        " confirm latency (ms) "
        f": p50={r.confirm_latency.p50_ms} p90={r.confirm_latency.p90_ms} "
        f"p95={r.confirm_latency.p95_ms} p99={r.confirm_latency.p99_ms} "
        f"max={r.confirm_latency.max_ms}",
    ]
    if r.error_classes:
        lines.append("")
        lines.append(" error breakdown:")
        for name, count in sorted(r.error_classes.items(), key=lambda kv: kv[1], reverse=True):
            lines.append(f"   {count:>6}  {name}")
    if r.operations:
        lines.append("")
        lines.append(" operations:")
        for name, count in sorted(r.operations.items()):
            lines.append(f"   {count:>6}  {name}")
    lines.append("==========================================================")
    return "\n".join(lines)


def render_progress(r: Report) -> str:
    return (
        f"[{r.elapsed_s:6.1f}s] attempts={r.attempts} "
        f"confirmed={r.confirmed} failed={r.submit_failed} "
        f"reverted={r.reverted} mined_tps={r.confirm_tps:.2f}"
    )


# ----------------------------------------------------------------------------- sheets export
#
# Optional: append the *aggregate* report of a finished run as one row to a
# shared Google Sheet, for comparing node/config setups over time. This writes
# fleet-level metrics only (throughput, latency percentiles, error taxonomy) —
# never per-wallet data. Needs the optional 'sheets' extra (gspread-asyncio +
# google-auth); imports are deferred so the core harness stays dependency-light.

SHEETS_HEADER: list[str] = [
    "timestamp",
    "label",
    "elapsed_s",
    "attempts",
    "confirmed",
    "reverted",
    "submitted_only",
    "submit_failed",
    "receipt_timeout",
    "submit_tps",
    "confirm_tps",
    "submit_p50_ms",
    "submit_p90_ms",
    "submit_p95_ms",
    "submit_p99_ms",
    "submit_max_ms",
    "confirm_p50_ms",
    "confirm_p90_ms",
    "confirm_p95_ms",
    "confirm_p99_ms",
    "confirm_max_ms",
    "total_gas_used",
    "error_breakdown",
]


class SheetsExportError(RuntimeError):
    """Raised when the aggregate report cannot be written to Google Sheets."""


def report_to_row(r: Report, *, label: str = "", timestamp: str = "") -> list[Any]:
    """Flatten an aggregate report into one spreadsheet row matching SHEETS_HEADER."""
    sl = r.submit_latency
    cl = r.confirm_latency
    errors = "; ".join(
        f"{name}={count}"
        for name, count in sorted(r.error_classes.items(), key=lambda kv: kv[1], reverse=True)
    )
    row = [
        timestamp,
        label,
        r.elapsed_s,
        r.attempts,
        r.confirmed,
        r.reverted,
        r.submitted_only,
        r.submit_failed,
        r.receipt_timeout,
        r.submit_tps,
        r.confirm_tps,
        sl.p50_ms,
        sl.p90_ms,
        sl.p95_ms,
        sl.p99_ms,
        sl.max_ms,
        cl.p50_ms,
        cl.p90_ms,
        cl.p95_ms,
        cl.p99_ms,
        cl.max_ms,
        r.total_gas_used,
        errors,
    ]
    if len(row) != len(SHEETS_HEADER):
        raise RuntimeError("row/header column mismatch")
    return row


def _isoformat_utc(timestamp: Any) -> str:
    from datetime import datetime, timezone

    if timestamp is None:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(timestamp, str):
        return timestamp
    return str(timestamp.isoformat())


class SheetsExporter:
    """Appends aggregate benchmark reports to a Google Sheet worksheet.

    A single instance can be reused across runs; the authorized gspread client is
    lazily built and cached by ``gspread_asyncio``.
    """

    _SCOPES = ("https://www.googleapis.com/auth/spreadsheets",)

    def __init__(
        self,
        *,
        service_account_path: str,
        spreadsheet_id: str,
        worksheet_name: str = "benchmarks",
    ) -> None:
        self._service_account_path = service_account_path
        self._spreadsheet_id = spreadsheet_id
        self._worksheet_name = worksheet_name
        self._agcm: Any = None  # gspread_asyncio manager, built lazily

    def _credentials(self) -> Any:
        try:
            from google.oauth2.service_account import Credentials
        except ImportError as exc:  # pragma: no cover - optional 'sheets' extra
            raise SheetsExportError(
                "Google Sheets export requires the 'sheets' extra: "
                "pip install 'skye-bench-evm[sheets]'"
            ) from exc
        path = Path(self._service_account_path)
        try:
            with open_private_text(path, "Google service-account file") as handle:
                service_account_info = json.load(handle)
        except FileNotFoundError:
            raise SheetsExportError(f"Google service-account file not found: {path}")
        except SecureFileError as exc:
            raise SheetsExportError(str(exc)) from exc
        except (json.JSONDecodeError, OSError) as exc:
            raise SheetsExportError(f"invalid Google service-account file {path}: {exc}") from exc
        if not isinstance(service_account_info, dict):
            raise SheetsExportError(f"Google service-account file {path} must contain an object")
        for key in ("private_key", "private_key_id", "client_email"):
            register_secret(str(service_account_info.get(key, "")))
        credentials_cls: Any = Credentials
        return credentials_cls.from_service_account_info(
            service_account_info,
            scopes=list(self._SCOPES),
        )

    def _manager(self) -> Any:
        if self._agcm is None:
            try:
                import gspread_asyncio
            except ImportError as exc:  # pragma: no cover - optional 'sheets' extra
                raise SheetsExportError(
                    "Google Sheets export requires the 'sheets' extra: "
                    "pip install 'skye-bench-evm[sheets]'"
                ) from exc
            self._agcm = gspread_asyncio.AsyncioGspreadClientManager(self._credentials)
        return self._agcm

    async def export(self, report: Report, *, label: str = "", timestamp: Any = None) -> None:
        """Append one aggregate-metrics row (creating the worksheet/header if needed)."""
        ts = _isoformat_utc(timestamp)
        try:
            client = await self._manager().authorize()
            spreadsheet = await client.open_by_key(self._spreadsheet_id)
            worksheet = await self._get_or_create_worksheet(spreadsheet)
            await self._ensure_header(worksheet)
            row = report_to_row(report, label=label, timestamp=ts)
            await worksheet.append_row(row, value_input_option="USER_ENTERED")
        except SheetsExportError:
            raise
        except Exception as exc:  # network / auth / API errors
            raise SheetsExportError(f"failed to append report to Google Sheets: {exc}") from exc
        log.info(
            "appended aggregate report to sheet %s/%s", self._spreadsheet_id, self._worksheet_name
        )

    async def export_periodic(
        self,
        get_report: Callable[[], Report],
        *,
        interval_s: float,
        stop_event: asyncio.Event,
        label: str = "",
    ) -> None:
        """Append a snapshot row every ``interval_s`` until ``stop_event`` is set.

        Failures are logged and swallowed so a transient Sheets/API error never
        interrupts the benchmark run itself.
        """
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval_s)
            except asyncio.TimeoutError:
                pass  # interval elapsed — take a snapshot
            else:
                break  # stop_event was set: don't emit a snapshot triggered by the stop
            try:
                await self.export(get_report(), label=label)
            except Exception as exc:  # never let export kill the caller
                log.warning("periodic sheets export failed: %s", exc)

    async def _get_or_create_worksheet(self, spreadsheet: Any) -> Any:
        from gspread.exceptions import WorksheetNotFound

        try:
            return await spreadsheet.worksheet(self._worksheet_name)
        except WorksheetNotFound:
            return await spreadsheet.add_worksheet(
                self._worksheet_name, rows=1000, cols=len(SHEETS_HEADER)
            )

    async def _ensure_header(self, worksheet: Any) -> None:
        existing = await worksheet.row_values(1)
        if not existing:
            await worksheet.append_row(SHEETS_HEADER, value_input_option="RAW")
        elif existing[: len(SHEETS_HEADER)] != SHEETS_HEADER:
            # Don't clobber a sheet with a different layout; just warn and append.
            log.warning(
                "worksheet %s header differs from the expected schema; appending anyway",
                self._worksheet_name,
            )


async def export_report_to_sheets(
    sheets_cfg: "SheetsConfig",
    report: Report,
    *,
    label: str = "",
    timestamp: Any = None,
) -> None:
    """Convenience wrapper: build a one-shot exporter from config and append a row."""
    exporter = SheetsExporter(
        service_account_path=sheets_cfg.service_account_path,
        spreadsheet_id=sheets_cfg.spreadsheet_id,
        worksheet_name=sheets_cfg.worksheet_name,
    )
    await exporter.export(report, label=label, timestamp=timestamp)


__all__ = [
    "MetricsCollector",
    "Report",
    "LatencyStats",
    "render_report",
    "render_progress",
    "SHEETS_HEADER",
    "SheetsExporter",
    "SheetsExportError",
    "report_to_row",
    "export_report_to_sheets",
]
