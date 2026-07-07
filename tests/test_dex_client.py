from __future__ import annotations

import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch

from eth_account import Account
from web3 import Web3
from web3.exceptions import ContractLogicError

from skye_bench_evm.config import DexConfig, GasConfig
from skye_bench_evm.dex_client import (
    AsyncDexRouterClient,
    UnresolvedPendingTransaction,
    _receipt_int,
)
from skye_bench_evm.errors import is_ambiguous_broadcast_error
from skye_bench_evm.models import FeeParams, TxOutcome, TxResult, Wallet
from skye_bench_evm.pending_state import PendingTransaction, PendingTxStore

_DEV_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
_ROUTER = "0x7a250d5630b4cf539739df2c5dacb4c659f2488d"
_STABLE = "0x1f9840a85d5af5bf1d1762f925bdaddc4201f984"


class ReceiptIntTests(unittest.TestCase):
    def test_parses_op_stack_hex_string_l1_fee(self) -> None:
        # OP-stack (Base) receipts return l1Fee as a hex string; a bare int()
        # would raise ValueError("invalid literal for int() with base 10").
        self.assertEqual(_receipt_int("0x7aee8e984"), 0x7AEE8E984)

    def test_parses_plain_int_and_bytes(self) -> None:
        self.assertEqual(_receipt_int(33_050_368_900), 33_050_368_900)
        self.assertEqual(_receipt_int(b"\x01\x00"), 256)


class _FakeEth:
    def __init__(self) -> None:
        self.sent: list = []

    def contract(self, address, abi):  # noqa: ANN001 - test double
        return object()

    async def send_raw_transaction(self, raw):  # noqa: ANN001 - test double
        self.sent.append(raw)
        return Web3.keccak(raw)

    async def get_balance(self, owner, block_identifier):  # noqa: ANN001 - test double
        return 10**30


class _FakeW3:
    def __init__(self, eth=None) -> None:
        self.eth = eth or _FakeEth()


class _RevertingFn:
    async def estimate_gas(self, params):  # noqa: ANN001 - test double
        raise ContractLogicError("execution reverted: UniswapV2Router: INSUFFICIENT_OUTPUT_AMOUNT")

    async def build_transaction(self, params):  # noqa: ANN001 - test double
        raise AssertionError("must not build after an estimation revert")


class _TransientEstimateFn:
    async def estimate_gas(self, params):  # noqa: ANN001 - test double
        raise TimeoutError("request timed out")

    async def build_transaction(self, params):  # noqa: ANN001 - test double
        raise RuntimeError("BUILD_REACHED")


class _BuildableFn:
    async def estimate_gas(self, params):  # noqa: ANN001 - test double
        return 50_000

    async def build_transaction(self, params):  # noqa: ANN001 - test double
        tx = dict(params)
        tx.pop("from", None)
        tx["to"] = Web3.to_checksum_address(_ROUTER)
        tx["data"] = "0x"
        return tx


class _UnknownBroadcastEth(_FakeEth):
    async def send_raw_transaction(self, raw):  # noqa: ANN001 - test double
        self.sent.append(raw)
        raise RuntimeError("provider returned an unknown post-send failure")


def _client(
    cfg: DexConfig | None = None,
    *,
    gas_cfg: GasConfig | None = None,
    w3: _FakeW3 | None = None,
    pending_store: PendingTxStore | None = None,
) -> tuple[AsyncDexRouterClient, _FakeW3]:
    w3 = w3 or _FakeW3()
    client = AsyncDexRouterClient(
        w3,
        router_address=_ROUTER,
        router_abi=[],
        chain_id=1,
        stablecoin_address=_STABLE,
        cfg=cfg or DexConfig(),
        gas_cfg=gas_cfg or GasConfig(),
        estimate_gas=True,
        pending_store=pending_store,
    )
    return client, w3


def _wallet() -> Wallet:
    return Wallet(index=0, signer=Account.from_key(_DEV_KEY))


class EstimateGasSimulationTests(unittest.IsolatedAsyncioTestCase):
    async def test_estimation_revert_blocks_broadcast(self) -> None:
        client, w3 = _client()
        result = await client._submit(
            _RevertingFn(),
            _wallet(),
            1000,
            FeeParams(gas_limit=250_000, gas_price=1),
            0,
            operation="swap_native_for_stable",
            value_wei=1000,
            await_receipt=False,
            receipt_timeout_s=1.0,
        )
        self.assertEqual(result.outcome, TxOutcome.SUBMIT_FAILED)
        # The specific revert reason is preserved in the taxonomy...
        self.assertEqual(result.error_class, "slippage: insufficient output")
        self.assertIn("gas estimation reverted", result.error_detail)
        # ...and no raw transaction was ever broadcast.
        self.assertEqual(w3.eth.sent, [])

    async def test_transient_estimation_error_falls_through_to_build(self) -> None:
        client, w3 = _client()
        result = await client._submit(
            _TransientEstimateFn(),
            _wallet(),
            1000,
            FeeParams(gas_limit=250_000, gas_price=1),
            0,
            operation="swap_native_for_stable",
            value_wei=1000,
            await_receipt=False,
            receipt_timeout_s=1.0,
        )
        # A timeout in estimation is not a revert: we fall back to the configured
        # limit and proceed (here build fails, proving we got past estimation).
        self.assertEqual(result.outcome, TxOutcome.SUBMIT_FAILED)
        self.assertNotEqual(result.error_class, "execution reverted")
        self.assertIn("BUILD_REACHED", result.error_detail)
        self.assertEqual(w3.eth.sent, [])


class BroadcastAmbiguityTests(unittest.TestCase):
    def test_transport_and_inflight_errors_are_ambiguous(self) -> None:
        # These do not prove rejection: the tx may have been accepted before the
        # response was lost, so the nonce must not be resynced/reused.
        for error_class in (
            "timeout",
            "connection error",
            "rate limited",
            "gateway 5xx",
            "already known",
            "nonce too low",
        ):
            self.assertTrue(is_ambiguous_broadcast_error(error_class), error_class)

    def test_only_definitive_rejections_are_not_ambiguous(self) -> None:
        # These responses prove that the submitted raw transaction was rejected.
        for error_class in (
            "insufficient funds",
            "underpriced",
            "execution reverted",
            "slippage: insufficient output",
            "gas limit too low",
        ):
            self.assertFalse(is_ambiguous_broadcast_error(error_class), error_class)

    def test_unknown_post_broadcast_errors_are_ambiguous(self) -> None:
        # A provider can accept the tx and then return an unrecognised gateway or
        # client error. Fail closed: never turn that into nonce reuse.
        self.assertTrue(is_ambiguous_broadcast_error("other: ValueError"))
        self.assertTrue(is_ambiguous_broadcast_error(None))


class FeeOnTransferTests(unittest.TestCase):
    def test_transfer_fee_is_applied_before_slippage(self) -> None:
        cfg = DexConfig(
            supports_fee_on_transfer=True,
            fee_on_transfer_bps=200,
            slippage_bps=50,
        )
        client, _ = _client(cfg)

        post_tax = client._after_transfer_fee(10_000)
        self.assertEqual(post_tax, 9_800)
        self.assertEqual(client._min_out(post_tax), 9_751)

    def test_zero_minimum_output_is_rejected(self) -> None:
        client, _ = _client(DexConfig(slippage_bps=1))
        with self.assertRaisesRegex(Exception, "rounded to zero"):
            client._min_out(1)


class FeeSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def test_worst_case_total_fee_blocks_broadcast(self) -> None:
        gas_cfg = GasConfig(max_total_fee_native=1e-18, min_native_reserve=0)
        client, w3 = _client(gas_cfg=gas_cfg)
        result = await client._submit(
            _BuildableFn(),
            _wallet(),
            1,
            FeeParams(gas_limit=250_000, gas_price=1),
            0,
            operation="swap_native_for_stable",
            value_wei=1,
            await_receipt=False,
            receipt_timeout_s=0.01,
        )

        self.assertEqual(result.outcome, TxOutcome.SUBMIT_FAILED)
        self.assertEqual(result.error_class, "gas ceiling exceeded")
        self.assertEqual(w3.eth.sent, [])


class _ReceiptEth(_FakeEth):
    def __init__(self) -> None:
        super().__init__()
        self.receipt_calls = 0

    async def wait_for_transaction_receipt(self, tx_hash, **kwargs):  # noqa: ANN001
        self.receipt_calls += 1
        if self.receipt_calls == 1:
            raise TimeoutError("first receipt window expired")
        return {
            "status": 1,
            "gasUsed": 42_000,
            "blockNumber": 123,
            "effectiveGasPrice": 7,
        }


class ConfirmationLatencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_receipt_retry_keeps_original_broadcast_timestamp(self) -> None:
        w3 = _FakeW3(_ReceiptEth())
        client, _ = _client(w3=w3)
        result = TxResult(
            wallet_index=0,
            outcome=TxOutcome.SUBMITTED,
            amount_in_wei=1,
            tx_hash="0x" + "ab" * 32,
            broadcast_monotonic_s=10.0,
        )

        first = await client.await_receipt_for(result, receipt_timeout_s=1.0)
        self.assertEqual(first.outcome, TxOutcome.RECEIPT_TIMEOUT)
        with patch("skye_bench_evm.dex_client.time.monotonic", return_value=25.0):
            settled = await client.await_receipt_for(first, receipt_timeout_s=1.0)

        self.assertEqual(settled.outcome, TxOutcome.CONFIRMED)
        self.assertEqual(settled.confirm_latency_ms, 15_000.0)


class PendingReconciliationTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_reconciliation_blocks_then_clears_terminal_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = PendingTxStore(Path(temp_dir, "pending.sqlite3"))
            await store.initialize()
            wallet = _wallet()
            raw_tx = b"persisted-signed-transaction"
            tx_hash = Web3.to_hex(Web3.keccak(raw_tx))

            await store.record(
                PendingTransaction(
                    1,
                    wallet.address,
                    9,
                    tx_hash,
                    "swap_native_for_stable",
                    raw_tx=raw_tx,
                )
            )
            client, _ = _client(w3=_FakeW3(_ReceiptEth()), pending_store=store)

            with self.assertRaises(UnresolvedPendingTransaction):
                await client.reconcile_pending(wallet.address, receipt_timeout_s=0.01)
            self.assertEqual(len(await store.list_for(1, wallet.address)), 1)

            await client.reconcile_pending(wallet.address, receipt_timeout_s=0.01)
            self.assertEqual(await store.list_for(1, wallet.address), [])

    async def test_hash_is_persisted_before_unknown_broadcast_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = PendingTxStore(Path(temp_dir, "pending.sqlite3"))
            await store.initialize()
            wallet = _wallet()
            client, w3 = _client(
                w3=_FakeW3(_UnknownBroadcastEth()),
                pending_store=store,
            )

            result = await client._submit(
                _BuildableFn(),
                wallet,
                1,
                FeeParams(gas_limit=250_000, gas_price=1),
                4,
                operation="swap_native_for_stable",
                value_wei=1,
                await_receipt=False,
                receipt_timeout_s=0.01,
            )

            self.assertEqual(result.outcome, TxOutcome.RECEIPT_TIMEOUT)
            entries = await store.list_for(1, wallet.address)
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0].nonce, 4)
            self.assertEqual(entries[0].tx_hash, result.tx_hash)
            self.assertIsNotNone(entries[0].raw_tx)
            self.assertEqual(Web3.to_hex(Web3.keccak(entries[0].raw_tx)), result.tx_hash)
            self.assertEqual(len(w3.eth.sent), 1)


if __name__ == "__main__":
    unittest.main()
