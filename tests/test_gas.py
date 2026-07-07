from __future__ import annotations

import unittest

from skye_bench_evm.gas import FeeBudget, GasCeilingExceeded


class FeeBudgetTests(unittest.TestCase):
    def test_reservations_cannot_exceed_run_limit(self) -> None:
        budget = FeeBudget(100)
        budget.reserve(60)
        with self.assertRaisesRegex(GasCeilingExceeded, "run fee budget"):
            budget.reserve(41)
        self.assertEqual(budget.remaining_wei, 40)

    def test_terminal_receipt_refunds_worst_case_difference(self) -> None:
        budget = FeeBudget(100)
        budget.reserve(80)
        budget.settle(80, 25)
        self.assertEqual(budget.remaining_wei, 75)

        budget.reserve(75)
        budget.release(75)
        self.assertEqual(budget.remaining_wei, 75)


if __name__ == "__main__":
    unittest.main()
