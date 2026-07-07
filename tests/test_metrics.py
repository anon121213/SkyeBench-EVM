from __future__ import annotations

import unittest

from skye_bench_evm.metrics import MetricsCollector
from skye_bench_evm.models import TxOutcome, TxResult


def _submit_result(latency_ms: float) -> TxResult:
    return TxResult(
        wallet_index=0,
        outcome=TxOutcome.SUBMITTED,
        amount_in_wei=1,
        operation="swap_native_for_stable",
        submit_latency_ms=latency_ms,
    )


class LatencyReservoirTests(unittest.TestCase):
    def test_samples_are_bounded_while_count_min_max_stay_exact(self) -> None:
        cap = 100
        m = MetricsCollector(max_samples=cap)
        n = 10_000
        for i in range(n):
            m.record(_submit_result(float(i)))

        stats = m.snapshot().submit_latency
        # Aggregate scalars are exact regardless of the sample cap.
        self.assertEqual(stats.count, n)
        self.assertEqual(stats.min_ms, 0.0)
        self.assertEqual(stats.max_ms, float(n - 1))
        # Memory is bounded: the retained sample never exceeds the cap.
        self.assertLessEqual(len(m._submit_latency._samples), cap)

    def test_under_cap_percentiles_are_exact(self) -> None:
        m = MetricsCollector(max_samples=1000)
        for value in range(1, 101):  # 1..100
            m.record(_submit_result(float(value)))
        stats = m.snapshot().submit_latency
        self.assertEqual(stats.count, 100)
        self.assertEqual(stats.min_ms, 1.0)
        self.assertEqual(stats.max_ms, 100.0)
        # Nearest-rank/interpolated p50 over 1..100.
        self.assertAlmostEqual(stats.p50_ms, 50.5, places=1)


if __name__ == "__main__":
    unittest.main()
