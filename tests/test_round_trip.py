from __future__ import annotations

import asyncio
import unittest

from eth_account import Account

from skye_bench_evm.config import BehaviorConfig, LoadConfig
from skye_bench_evm.gas import GasCeilingExceeded
from skye_bench_evm.metrics import MetricsCollector
from skye_bench_evm.models import FeeParams, TxOutcome, TxResult, UserRuntime, Wallet
from skye_bench_evm.user_simulator import FinalRecoveryError, SwapBudget, VirtualUser


class _Client:
    def __init__(self, *, allowance: int = 0) -> None:
        self._balance_calls = 0
        self._balance = 0
        self._allowance = allowance
        self.approvals: list[int] = []
        self.forward_amounts: list[int] = []
        self.reverse_amounts: list[int] = []
        self.forward_fees: list[FeeParams] = []
        self.approval_fees: list[FeeParams] = []
        self.reverse_fees: list[FeeParams] = []

    async def stable_balance(self, owner: str) -> int:
        self._balance_calls += 1
        if self._balance_calls == 2:
            self._balance = 100
        return self._balance

    async def stable_allowance(self, owner: str) -> int:
        return self._allowance

    async def swap_native_for_stable(self, wallet, amount, fees, nonce, **kwargs):
        self.forward_amounts.append(amount)
        self.forward_fees.append(fees)
        return _result(wallet, amount, "swap_native_for_stable")

    async def approve_stable(self, wallet, amount, fees, nonce, **kwargs):
        self.approvals.append(amount)
        self.approval_fees.append(fees)
        self._allowance = amount
        return _result(wallet, amount, "approve_stable")

    async def swap_stable_for_native(self, wallet, amount, fees, nonce, **kwargs):
        self.reverse_amounts.append(amount)
        self.reverse_fees.append(fees)
        self._balance = 0
        return _result(wallet, amount, "swap_stable_for_native")


class _GasOracle:
    async def get_fee_params(self, gas_limit: int) -> FeeParams:
        return FeeParams(gas_limit=gas_limit, gas_price=1_000)


class _NonceManager:
    def __init__(self) -> None:
        self.nonces: list[int] = []
        self.resyncs = 0

    async def reserve(self, address: str) -> int:
        nonce = len(self.nonces)
        self.nonces.append(nonce)
        return nonce

    async def resync(self, address: str) -> int:
        self.resyncs += 1
        return len(self.nonces)


def _result(wallet: Wallet, amount: int, operation: str) -> TxResult:
    return TxResult(
        wallet_index=wallet.index,
        outcome=TxOutcome.CONFIRMED,
        amount_in_wei=amount,
        operation=operation,
    )


class RoundTripTests(unittest.IsolatedAsyncioTestCase):
    async def _run(
        self, client: _Client, nonce: _NonceManager | None = None
    ) -> tuple[MetricsCollector, _NonceManager]:
        wallet = Wallet(
            index=0,
            signer=Account.from_key(
                "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
            ),
        )
        metrics = MetricsCollector()
        metrics.start()
        nonce = nonce or _NonceManager()
        user = VirtualUser(
            UserRuntime(wallet=wallet, rpc_url="http://localhost", seed=1),
            client=client,
            gas_oracle=_GasOracle(),
            nonce_manager=nonce,
            metrics=metrics,
            behavior=BehaviorConfig(min_delay_s=0, max_delay_s=0),
            load=LoadConfig(
                duration_s=0,
                max_total_swaps=1,
                final_recovery_timeout_s=0.05,
            ),
            gas_limit=250_000,
            stop_event=asyncio.Event(),
            swap_budget=SwapBudget(1),
        )
        await user.run()
        return metrics, nonce

    async def test_forward_swap_uses_configured_native_amount_range(self) -> None:
        client = _Client()
        await self._run(client)

        self.assertEqual(len(client.forward_amounts), 1)
        self.assertGreaterEqual(client.forward_amounts[0], 500_000_000_000_000)
        self.assertLessEqual(client.forward_amounts[0], 2_000_000_000_000_000)
        self.assertEqual(client.reverse_amounts, [100])

    async def test_approves_and_swaps_entire_balance_back(self) -> None:
        client = _Client()
        metrics, nonce = await self._run(client)

        self.assertEqual(client.approvals, [100])
        self.assertEqual(client.reverse_amounts, [100])
        self.assertEqual(nonce.nonces, [0, 1, 2])
        self.assertEqual(
            metrics.snapshot().operations,
            {
                "swap_native_for_stable": 1,
                "approve_stable": 1,
                "swap_stable_for_native": 1,
            },
        )

    async def test_global_budget_exhaustion_signals_stop_event(self) -> None:
        wallet = Wallet(
            index=0,
            signer=Account.from_key(
                "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
            ),
        )
        metrics = MetricsCollector()
        metrics.start()
        stop = asyncio.Event()
        user = VirtualUser(
            UserRuntime(wallet=wallet, rpc_url="http://localhost", seed=1),
            client=_Client(),
            gas_oracle=_GasOracle(),
            nonce_manager=_NonceManager(),
            metrics=metrics,
            behavior=BehaviorConfig(min_delay_s=0, max_delay_s=0),
            load=LoadConfig(duration_s=0, max_total_swaps=1),
            gas_limit=250_000,
            stop_event=stop,
            swap_budget=SwapBudget(1),
        )

        await user.run()

        self.assertTrue(stop.is_set())

    async def test_gas_params_are_forwarded_from_oracle(self) -> None:
        client = _Client()
        await self._run(client)

        gas_prices = [
            client.forward_fees[0].gas_price,
            client.approval_fees[0].gas_price,
            client.reverse_fees[0].gas_price,
        ]
        self.assertTrue(all(price is not None for price in gas_prices))
        concrete_prices = [int(price) for price in gas_prices if price is not None]
        self.assertEqual(concrete_prices, [1_000, 1_000, 1_000])

    async def test_wait_delay_uses_configured_range(self) -> None:
        wallet = Wallet(
            index=0,
            signer=Account.from_key(
                "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
            ),
        )
        client = _Client()
        metrics = MetricsCollector()
        metrics.start()
        user = VirtualUser(
            UserRuntime(wallet=wallet, rpc_url="http://localhost", seed=1),
            client=client,
            gas_oracle=_GasOracle(),
            nonce_manager=_NonceManager(),
            metrics=metrics,
            behavior=BehaviorConfig(min_delay_s=100, max_delay_s=200),
            load=LoadConfig(duration_s=0, max_total_swaps=1),
            gas_limit=250_000,
            stop_event=asyncio.Event(),
        )

        delays = [user._draw_delay_s() for _ in range(20)]

        self.assertTrue(all(100 <= delay <= 200 for delay in delays))
        self.assertGreater(len({round(delay, 6) for delay in delays}), 1)

    async def test_resets_partial_allowance_before_approval(self) -> None:
        client = _Client(allowance=50)
        _, nonce = await self._run(client)

        self.assertEqual(client.approvals, [0, 100])
        self.assertEqual(client.reverse_amounts, [100])
        self.assertEqual(nonce.nonces, [0, 1, 2, 3])

    async def test_final_recovery_retries_a_failed_reverse_swap(self) -> None:
        class FlakyReverseClient(_Client):
            async def swap_stable_for_native(self, wallet, amount, fees, nonce, **kwargs):
                self.reverse_amounts.append(amount)
                if len(self.reverse_amounts) == 1:
                    return TxResult(
                        wallet_index=wallet.index,
                        outcome=TxOutcome.REVERTED,
                        amount_in_wei=amount,
                        operation="swap_stable_for_native",
                    )
                self._balance = 0
                return _result(wallet, amount, "swap_stable_for_native")

        client = FlakyReverseClient()
        await self._run(client)

        self.assertEqual(client.reverse_amounts, [100, 100])

    async def test_reverse_swap_skipped_when_allowance_never_settles(self) -> None:
        # A node that confirms the approve receipt but never reflects the new
        # allowance must not trigger a reverse swap that would revert.
        class StaleAllowanceClient(_Client):
            async def stable_allowance(self, owner: str) -> int:
                return 0  # never updates, even after approve confirms

        client = StaleAllowanceClient()
        with self.assertRaises(FinalRecoveryError):
            await self._run(client)

        # The reverse swap is never initiated on a stale allowance...
        self.assertEqual(client.reverse_amounts, [])
        # ...though approve is attempted (the in-iteration recovery, then the
        # final-recovery safety net), always for the full balance.
        self.assertTrue(client.approvals)
        self.assertTrue(all(amount == 100 for amount in client.approvals))

    async def test_unresolved_receipt_never_reuses_or_resyncs_nonce(self) -> None:
        class UncertainClient(_Client):
            async def stable_balance(self, owner: str) -> int:
                return 0

            async def swap_native_for_stable(self, wallet, amount, fees, nonce, **kwargs):
                return TxResult(
                    wallet_index=wallet.index,
                    outcome=TxOutcome.RECEIPT_TIMEOUT,
                    amount_in_wei=amount,
                    operation="swap_native_for_stable",
                    tx_hash="0x" + "ab" * 32,
                )

            async def await_receipt_for(self, result, receipt_timeout_s):
                return result

        client = UncertainClient()
        nonce = _NonceManager()
        with self.assertRaises(FinalRecoveryError):
            await self._run(client, nonce)

        self.assertEqual(nonce.nonces, [0])
        self.assertEqual(nonce.resyncs, 0)
        self.assertEqual(client.approvals, [])
        self.assertEqual(client.reverse_amounts, [])

    async def test_gas_ceiling_skip_refunds_budget_and_backs_off(self) -> None:
        class CeilingOracle:
            # Long TTL: the user's backoff must park it until the stop event,
            # proving the skip path cannot busy-spin through the budget.
            refresh_interval_s = 30.0

            def __init__(self) -> None:
                self.calls = 0

            async def get_fee_params(self, gas_limit: int) -> FeeParams:
                self.calls += 1
                raise GasCeilingExceeded("maxFeePerGas over ceiling")

        wallet = Wallet(
            index=0,
            signer=Account.from_key(
                "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
            ),
        )
        metrics = MetricsCollector()
        metrics.start()
        oracle = CeilingOracle()
        stop = asyncio.Event()
        budget = SwapBudget(5)
        user = VirtualUser(
            UserRuntime(wallet=wallet, rpc_url="http://localhost", seed=1),
            client=_Client(),
            gas_oracle=oracle,
            nonce_manager=_NonceManager(),
            metrics=metrics,
            behavior=BehaviorConfig(min_delay_s=0, max_delay_s=0),
            load=LoadConfig(duration_s=0, max_total_swaps=5),
            gas_limit=250_000,
            stop_event=stop,
            swap_budget=budget,
            dry_run=True,  # skips recovery RPCs: the loop has no natural pacing
        )

        async def stopper() -> None:
            await asyncio.sleep(0.05)
            stop.set()

        stopper_task = asyncio.create_task(stopper())
        await asyncio.wait_for(user.run(), timeout=5.0)
        await stopper_task

        # One skip, then the backoff parked the loop until stop — no spin.
        self.assertEqual(oracle.calls, 1)
        self.assertEqual(metrics.snapshot().submit_failed, 1)
        # The unit taken for the skipped iteration was returned.
        self.assertEqual(budget.remaining, 5)

    async def test_failed_nonce_resync_halts_without_final_transactions(self) -> None:
        class SubmitFailedClient(_Client):
            async def stable_balance(self, owner: str) -> int:
                return 0

            async def swap_native_for_stable(self, wallet, amount, fees, nonce, **kwargs):
                return TxResult(
                    wallet_index=wallet.index,
                    outcome=TxOutcome.SUBMIT_FAILED,
                    amount_in_wei=amount,
                    operation="swap_native_for_stable",
                    error_class="connection error",
                )

        class FailingNonceManager(_NonceManager):
            async def resync(self, address: str) -> int:
                self.resyncs += 1
                raise TimeoutError("RPC unavailable")

        client = SubmitFailedClient()
        nonce = FailingNonceManager()
        with self.assertRaises(FinalRecoveryError):
            await self._run(client, nonce)

        self.assertEqual(nonce.nonces, [0])
        self.assertEqual(nonce.resyncs, 1)
        self.assertEqual(client.approvals, [])
        self.assertEqual(client.reverse_amounts, [])


if __name__ == "__main__":
    unittest.main()
