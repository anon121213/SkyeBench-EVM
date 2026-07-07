"""Async DEX router client (Uniswap-V2-compatible).

Encapsulates a complete Uniswap-V2-compatible round trip:
native -> stablecoin, ERC-20 approval, and stablecoin -> native. The same minimal
ABI is used to create both the router and token contract handles.
"""

from __future__ import annotations

import time
from typing import Any, Optional

from web3 import AsyncWeb3, Web3
from web3.contract.async_contract import AsyncContract
from web3.exceptions import ContractLogicError

from .config import DexConfig, GasConfig
from .errors import classify_error, is_ambiguous_broadcast_error
from .gas import FeeBudget
from .logging_setup import get_logger
from .models import FeeParams, TxOutcome, TxResult, Wallet
from .pending_state import PendingTransaction, PendingTxStore

log = get_logger("dex")

_L1_FEE_ORACLE_ABI = [
    {
        "inputs": [{"internalType": "bytes", "name": "_data", "type": "bytes"}],
        "name": "getL1Fee",
        "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    }
]


class DexClientError(RuntimeError):
    pass


class UnresolvedPendingTransaction(DexClientError):
    """A durable journal entry still has no terminal on-chain receipt."""


def _is_execution_revert(exc: BaseException) -> bool:
    """True when an eth_estimateGas failure was an on-chain revert (not transport).

    web3 raises the typed ``ContractLogicError`` for a reverting simulation; the
    text fallback covers providers that surface the revert as a plain error.
    """
    return isinstance(exc, ContractLogicError) or "revert" in str(exc).lower()


def _receipt_int(value: Any) -> int:
    """Coerce a receipt integer field to int, accepting hex strings and bytes.

    OP-stack receipts return non-standard fields such as ``l1Fee`` as ``'0x…'``
    hex strings — web3 does not auto-decode them, so a bare ``int()`` would raise
    ``ValueError``. Other providers/paths may hand back a plain int or HexBytes.
    """
    if isinstance(value, str):
        return int(value, 16)
    if isinstance(value, (bytes, bytearray)):
        return int.from_bytes(value, "big")
    return int(value)


class AsyncDexRouterClient:
    def __init__(
        self,
        w3: AsyncWeb3[Any],
        *,
        router_address: str,
        router_abi: list[dict[str, Any]],
        chain_id: int,
        stablecoin_address: str,
        cfg: DexConfig,
        gas_cfg: GasConfig,
        wrapped_native_address: str = "",
        estimate_gas: bool = False,
        dry_run: bool = False,
        receipt_poll_latency_s: float = 2.0,
        pending_store: Optional[PendingTxStore] = None,
        fee_budget: Optional[FeeBudget] = None,
    ) -> None:
        self._w3 = w3
        self._chain_id = chain_id
        self._cfg = cfg
        self._gas_cfg = gas_cfg
        self._estimate_gas = estimate_gas
        # Enforced once at the sign/broadcast choke point (_submit) so no code
        # path can forget to thread it through: dry-run NEVER broadcasts.
        self._dry_run = dry_run
        # web3's default poll_latency of 0.1s would hammer the node with
        # eth_getTransactionReceipt calls; poll on a block-time-ish cadence.
        self._receipt_poll_latency_s = receipt_poll_latency_s
        self._pending_store = pending_store
        self._fee_budget = fee_budget
        self._router_address = Web3.to_checksum_address(router_address)
        self._stablecoin = Web3.to_checksum_address(stablecoin_address)
        self._wrapped_native = (
            Web3.to_checksum_address(wrapped_native_address) if wrapped_native_address else ""
        )
        self._router: AsyncContract = w3.eth.contract(address=self._router_address, abi=router_abi)
        self._token: AsyncContract = w3.eth.contract(address=self._stablecoin, abi=router_abi)
        self._l1_fee_oracle: Optional[AsyncContract] = None
        if gas_cfg.l1_fee_oracle_address:
            self._l1_fee_oracle = w3.eth.contract(
                address=Web3.to_checksum_address(gas_cfg.l1_fee_oracle_address),
                abi=_L1_FEE_ORACLE_ABI,
            )

    # ---- lifecycle ----------------------------------------------------------

    async def initialize(self) -> None:
        """Validate contracts and resolve the router's wrapped-native address."""
        router_code = await self._w3.eth.get_code(self._router_address)
        if not router_code:
            raise DexClientError(
                f"no contract code at router address {self._router_address} on chain "
                f"{self._chain_id} (wrong address, or config points at a different network?)"
            )
        token_code = await self._w3.eth.get_code(self._stablecoin)
        if not token_code:
            raise DexClientError(
                f"no contract code at stablecoin address {self._stablecoin} on chain "
                f"{self._chain_id} (wrong address, or config points at a different network?)"
            )

        try:
            weth = Web3.to_checksum_address(await self._router.functions.WETH().call())
            factory = Web3.to_checksum_address(await self._router.functions.factory().call())
        except Exception as exc:  # non-standard router without WETH()
            raise DexClientError(f"router identity call failed ({exc})") from exc

        expected_factory = Web3.to_checksum_address(self._cfg.factory_address)
        if factory != expected_factory:
            raise DexClientError(
                "configured factory address does not match router.factory(): "
                f"{expected_factory} != {factory}"
            )

        if self._wrapped_native and self._wrapped_native != weth:
            raise DexClientError(
                "configured wrapped-native address does not match router.WETH(): "
                f"{self._wrapped_native} != {weth}"
            )
        if not self._wrapped_native:
            self._wrapped_native = weth
        log.info(
            "router=%s path=%s->%s",
            self._router_address,
            self._wrapped_native,
            self._stablecoin,
        )

    @property
    def path(self) -> list[str]:
        return [self._wrapped_native, self._stablecoin]

    @property
    def reverse_path(self) -> list[str]:
        return [self._stablecoin, self._wrapped_native]

    # ---- quoting ------------------------------------------------------------

    async def quote_out(self, amount_in_wei: int) -> int:
        """Expected stablecoin output for ``amount_in_wei`` of native token."""
        amounts = await self._router.functions.getAmountsOut(amount_in_wei, self.path).call()
        return int(amounts[-1])

    async def quote_native_out(self, amount_in_token_units: int) -> int:
        """Expected native output for an exact stablecoin input."""
        amounts = await self._router.functions.getAmountsOut(
            amount_in_token_units, self.reverse_path
        ).call()
        return int(amounts[-1])

    async def stable_balance(self, owner: str) -> int:
        """Return ``owner``'s stablecoin balance in the token's smallest unit."""
        owner = Web3.to_checksum_address(owner)
        return int(await self._token.functions.balanceOf(owner).call())

    async def stable_allowance(self, owner: str) -> int:
        """Return the stablecoin allowance granted to this router."""
        owner = Web3.to_checksum_address(owner)
        return int(await self._token.functions.allowance(owner, self._router_address).call())

    def _min_out(self, quoted_out: int) -> int:
        if quoted_out <= 0:
            raise DexClientError("router quote must be positive")
        bps = self._cfg.slippage_bps
        min_out = (quoted_out * (10_000 - bps)) // 10_000
        if min_out <= 0:
            raise DexClientError(
                "slippage-adjusted amountOutMin rounded to zero; refusing an unprotected swap"
            )
        return min_out

    def _after_transfer_fee(self, amount: int) -> int:
        """Conservatively apply one configured token-transfer fee."""
        if not self._cfg.supports_fee_on_transfer:
            return amount
        return (amount * (10_000 - self._cfg.fee_on_transfer_bps)) // 10_000

    # ---- swapping -----------------------------------------------------------

    async def swap_native_for_stable(
        self,
        wallet: Wallet,
        amount_in_wei: int,
        fees: FeeParams,
        nonce: int,
        *,
        recipient: Optional[str] = None,
        await_receipt: bool = True,
        receipt_timeout_s: float = 120.0,
    ) -> TxResult:
        """Execute one swap and return its telemetry.

        Never raises for on-chain/RPC failures — every failure mode is folded into
        a :class:`TxResult` so the load loop keeps running and the metrics stay
        complete. Programmer errors (bad config) may still raise.
        """
        to = Web3.to_checksum_address(recipient) if recipient else wallet.address
        try:
            quoted = await self.quote_out(amount_in_wei)
            # In the forward leg the fee-on-transfer token is moved from the pair
            # to the wallet, so the recipient observes the post-tax amount.
            quoted = self._after_transfer_fee(quoted)
            min_out = self._min_out(quoted)
            deadline = int(time.time()) + self._cfg.deadline_s

            fn_name = (
                "swapExactETHForTokensSupportingFeeOnTransferTokens"
                if self._cfg.supports_fee_on_transfer
                else "swapExactETHForTokens"
            )
            fn = getattr(self._router.functions, fn_name)(min_out, self.path, to, deadline)
        except Exception as exc:  # quote or function selection failure
            return self._failed_result(wallet, amount_in_wei, exc)

        return await self._submit(
            fn,
            wallet,
            amount_in_wei,
            fees,
            nonce,
            operation="swap_native_for_stable",
            value_wei=amount_in_wei,
            await_receipt=await_receipt,
            receipt_timeout_s=receipt_timeout_s,
        )

    async def approve_stable(
        self,
        wallet: Wallet,
        amount_in_token_units: int,
        fees: FeeParams,
        nonce: int,
        *,
        await_receipt: bool = True,
        receipt_timeout_s: float = 120.0,
    ) -> TxResult:
        """Approve the router to spend an exact stablecoin amount."""
        try:
            fn = self._token.functions.approve(self._router_address, amount_in_token_units)
        except Exception as exc:
            return self._failed_result(
                wallet,
                amount_in_token_units,
                exc,
                operation="approve_stable",
            )
        return await self._submit(
            fn,
            wallet,
            amount_in_token_units,
            fees,
            nonce,
            operation="approve_stable",
            value_wei=0,
            await_receipt=await_receipt,
            receipt_timeout_s=receipt_timeout_s,
        )

    async def swap_stable_for_native(
        self,
        wallet: Wallet,
        amount_in_token_units: int,
        fees: FeeParams,
        nonce: int,
        *,
        recipient: Optional[str] = None,
        await_receipt: bool = True,
        receipt_timeout_s: float = 120.0,
    ) -> TxResult:
        """Swap an exact stablecoin amount back to the native token."""
        to = Web3.to_checksum_address(recipient) if recipient else wallet.address
        try:
            # In the reverse leg the pair receives less token input than the
            # wallet sends. Quote the post-tax input that the supporting router
            # will actually observe, while keeping amountIn at the full balance.
            effective_input = self._after_transfer_fee(amount_in_token_units)
            quoted = await self.quote_native_out(effective_input)
            min_out = self._min_out(quoted)
            deadline = int(time.time()) + self._cfg.deadline_s
            fn_name = (
                "swapExactTokensForETHSupportingFeeOnTransferTokens"
                if self._cfg.supports_fee_on_transfer
                else "swapExactTokensForETH"
            )
            fn = getattr(self._router.functions, fn_name)(
                amount_in_token_units,
                min_out,
                self.reverse_path,
                to,
                deadline,
            )
        except Exception as exc:
            return self._failed_result(
                wallet,
                amount_in_token_units,
                exc,
                operation="swap_stable_for_native",
            )

        return await self._submit(
            fn,
            wallet,
            amount_in_token_units,
            fees,
            nonce,
            operation="swap_stable_for_native",
            value_wei=0,
            await_receipt=await_receipt,
            receipt_timeout_s=receipt_timeout_s,
        )

    async def _submit(
        self,
        fn: Any,
        wallet: Wallet,
        amount_in: int,
        fees: FeeParams,
        nonce: int,
        *,
        operation: str,
        value_wei: int,
        await_receipt: bool,
        receipt_timeout_s: float,
    ) -> TxResult:
        result = TxResult(
            wallet_index=wallet.index,
            outcome=TxOutcome.SUBMIT_FAILED,
            amount_in_wei=amount_in,
            operation=operation,
            nonce=nonce,
        )
        broadcast_started = False
        state_recorded = False
        try:
            tx_params = self._base_tx_params(wallet.address, value_wei, nonce, fees)
            if self._estimate_gas:
                estimate_params = dict(tx_params)
                estimate_params.pop("gas", None)
                try:
                    estimate = await fn.estimate_gas(estimate_params)
                    tx_params["gas"] = max(21_000, int(estimate * 1.2))
                except Exception as exc:
                    if _is_execution_revert(exc):
                        # eth_estimateGas simulates the call: a revert here means
                        # the router would revert on-chain too. Don't spend gas
                        # broadcasting a doomed tx — record the simulation failure
                        # (keeping its specific taxonomy label, e.g. slippage or
                        # expired) and let the caller move to the next iteration.
                        error_class, error_detail = classify_error(exc)
                        result.error_class = error_class
                        result.error_detail = f"gas estimation reverted: {error_detail}"
                        return result
                    # Transient/unsupported estimation error: fall back to the
                    # configured limit and still attempt the broadcast.
                    log.warning(
                        "gas estimation failed for %s; using configured limit %d: %s",
                        operation,
                        fees.gas_limit,
                        exc,
                    )
            tx = await fn.build_transaction(tx_params)
            signed = wallet.signer.sign_transaction(tx)
            raw = signed.raw_transaction

            if self._dry_run:
                result.outcome = TxOutcome.SUBMITTED
                result.error_detail = "dry-run: built and signed, not broadcast"
                return result

            worst_case_fee, estimated_l1_fee = await self._enforce_fee_and_balance_cap(
                wallet.address,
                value_wei=value_wei,
                gas_limit=int(tx_params["gas"]),
                fees=fees,
                raw_tx=bytes(raw),
            )
            if self._fee_budget is not None:
                self._fee_budget.reserve(worst_case_fee)
                result.fee_reservation_wei = worst_case_fee
                result.estimated_l1_fee_wei = estimated_l1_fee

            # The signed transaction hash is deterministic. Keep it before the RPC
            # call so a transport timeout can still be reconciled via receipt polling.
            tx_hash = Web3.keccak(raw)
            result.tx_hash = Web3.to_hex(tx_hash)
            if self._pending_store is not None:
                # Commit the deterministic hash before the request can leave the
                # process. A crash or lost response can no longer erase this nonce.
                await self._pending_store.record(
                    PendingTransaction(
                        chain_id=self._chain_id,
                        address=wallet.address,
                        nonce=nonce,
                        tx_hash=result.tx_hash,
                        operation=operation,
                        raw_tx=bytes(raw),
                    )
                )
                state_recorded = True
            t0 = time.monotonic()
            result.broadcast_monotonic_s = t0
            broadcast_started = True
            returned_hash = await self._w3.eth.send_raw_transaction(raw)
            result.submit_latency_ms = (time.monotonic() - t0) * 1000.0
            if Web3.to_hex(returned_hash) != result.tx_hash:
                raise DexClientError(
                    "RPC returned a transaction hash that differs from the locally computed hash"
                )
            result.outcome = TxOutcome.SUBMITTED
        except Exception as exc:  # build/sign/broadcast failure
            result.error_class, result.error_detail = classify_error(exc)
            if broadcast_started:
                result.submit_latency_ms = (time.monotonic() - t0) * 1000.0
                if is_ambiguous_broadcast_error(result.error_class) or isinstance(
                    exc, DexClientError
                ):
                    # The node may have accepted the raw transaction before the
                    # response was lost (or it is already in-flight). Never
                    # resync/reuse this nonce until the deterministic hash has
                    # been polled to a terminal result.
                    result.outcome = TxOutcome.RECEIPT_TIMEOUT
                else:
                    # A conclusive node rejection means this raw transaction never
                    # entered the mempool; its nonce may be safely resynchronised.
                    if state_recorded:
                        await self._clear_pending(result.tx_hash)
                    self._release_fee_reservation(result)
            else:
                self._release_fee_reservation(result)
            return result

        if not await_receipt:
            return result
        return await self._await_receipt(result, tx_hash, receipt_timeout_s)

    async def _enforce_fee_and_balance_cap(
        self,
        owner: str,
        *,
        value_wei: int,
        gas_limit: int,
        fees: FeeParams,
        raw_tx: bytes,
    ) -> tuple[int, int]:
        fee_per_gas = fees.max_fee_per_gas if fees.is_eip1559 else fees.gas_price
        if fee_per_gas is None:
            raise DexClientError("transaction fee parameters are incomplete")

        l1_fee = 0
        if self._l1_fee_oracle is not None:
            try:
                l1_fee = int(await self._l1_fee_oracle.functions.getL1Fee(raw_tx).call())
            except Exception as exc:
                raise DexClientError(f"cannot determine rollup L1 fee: {exc}") from exc

        worst_case_fee = gas_limit * fee_per_gas + l1_fee
        max_total_fee = Web3.to_wei(self._gas_cfg.max_total_fee_native, "ether")
        if worst_case_fee > max_total_fee:
            raise DexClientError(
                "gas ceiling exceeded: worst-case total transaction fee "
                f"{worst_case_fee} wei exceeds {max_total_fee} wei"
            )

        reserve = Web3.to_wei(self._gas_cfg.min_native_reserve, "ether")
        balance = await self._w3.eth.get_balance(Web3.to_checksum_address(owner), "pending")
        required = value_wei + worst_case_fee + reserve
        if balance < required:
            raise DexClientError(
                f"insufficient funds: pending balance {balance} wei is below "
                f"value + capped fee + reserve ({required} wei)"
            )
        return worst_case_fee, l1_fee

    @staticmethod
    def _failed_result(
        wallet: Wallet,
        amount_in: int,
        exc: Exception,
        operation: str = "swap_native_for_stable",
    ) -> TxResult:
        error_class, error_detail = classify_error(exc)
        return TxResult(
            wallet_index=wallet.index,
            outcome=TxOutcome.SUBMIT_FAILED,
            amount_in_wei=amount_in,
            operation=operation,
            error_class=error_class,
            error_detail=error_detail,
        )

    async def await_receipt_for(
        self, result: TxResult, receipt_timeout_s: float = 120.0
    ) -> TxResult:
        """Poll or re-poll the receipt of an already-broadcast transaction."""
        if not result.tx_hash or result.outcome not in (
            TxOutcome.SUBMITTED,
            TxOutcome.RECEIPT_TIMEOUT,
        ):
            return result
        return await self._await_receipt(result, result.tx_hash, receipt_timeout_s)

    async def reconcile_pending(self, owner: str, receipt_timeout_s: float) -> None:
        """Resolve durable entries for ``owner`` before allocating any new nonce."""
        if self._pending_store is None:
            return
        entries = await self._pending_store.list_for(self._chain_id, owner)
        for entry in entries:
            log.warning(
                "reconciling persisted transaction wallet=%s nonce=%d hash=%s",
                owner,
                entry.nonce,
                entry.tx_hash,
            )
            if entry.raw_tx is None:
                raise UnresolvedPendingTransaction(
                    "persisted transaction predates raw-tx recovery and cannot be "
                    "rebroadcast safely; operator reconciliation is required for "
                    f"wallet={owner} nonce={entry.nonce} hash={entry.tx_hash}"
                )
            local_hash = Web3.to_hex(Web3.keccak(entry.raw_tx))
            if local_hash.lower() != entry.tx_hash.lower():
                raise UnresolvedPendingTransaction(
                    "persisted raw transaction does not match its hash; refusing "
                    f"wallet={owner} nonce={entry.nonce}"
                )
            try:
                returned_hash = await self._w3.eth.send_raw_transaction(entry.raw_tx)
                if Web3.to_hex(returned_hash).lower() != entry.tx_hash.lower():
                    raise UnresolvedPendingTransaction(
                        "RPC returned a different hash while rebroadcasting "
                        f"wallet={owner} nonce={entry.nonce}"
                    )
                log.info(
                    "rebroadcast persisted transaction wallet=%s nonce=%d hash=%s",
                    owner,
                    entry.nonce,
                    entry.tx_hash,
                )
            except UnresolvedPendingTransaction:
                raise
            except Exception as exc:
                # Rebroadcasting identical signed bytes is idempotent. "Already
                # known" and "nonce too low" are expected when the original send
                # reached a node; every other response is still inconclusive, so
                # retain the journal and poll the deterministic hash.
                log.warning(
                    "persisted transaction rebroadcast was inconclusive "
                    "wallet=%s nonce=%d hash=%s (%s)",
                    owner,
                    entry.nonce,
                    entry.tx_hash,
                    classify_error(exc)[0],
                )
            result = TxResult(
                wallet_index=-1,
                outcome=TxOutcome.RECEIPT_TIMEOUT,
                amount_in_wei=0,
                operation=entry.operation,
                tx_hash=entry.tx_hash,
                nonce=entry.nonce,
            )
            result = await self._await_receipt(result, entry.tx_hash, receipt_timeout_s)
            if result.outcome is TxOutcome.RECEIPT_TIMEOUT:
                raise UnresolvedPendingTransaction(
                    "persisted transaction remains unresolved; refusing new nonces for "
                    f"wallet={owner} nonce={entry.nonce} hash={entry.tx_hash}"
                )

    async def _await_receipt(self, result: TxResult, tx_hash: Any, timeout_s: float) -> TxResult:
        if result.broadcast_monotonic_s is None:
            result.broadcast_monotonic_s = time.monotonic()
        try:
            receipt = await self._w3.eth.wait_for_transaction_receipt(
                tx_hash,
                timeout=timeout_s,
                poll_latency=self._receipt_poll_latency_s,
            )
        except Exception as exc:  # web3 raises TimeExhausted on timeout
            result.outcome = TxOutcome.RECEIPT_TIMEOUT
            result.error_class, result.error_detail = classify_error(exc)
            return result

        result.confirm_latency_ms = (time.monotonic() - result.broadcast_monotonic_s) * 1000.0
        result.gas_used = int(receipt.get("gasUsed", 0)) or None
        result.block_number = receipt.get("blockNumber")
        egp = receipt.get("effectiveGasPrice")
        result.effective_gas_price = int(egp) if egp is not None else None
        if result.fee_reservation_wei:
            execution_fee = (result.gas_used or 0) * (result.effective_gas_price or 0)
            receipt_l1_fee = receipt.get("l1Fee")
            l1_fee = (
                _receipt_int(receipt_l1_fee)
                if receipt_l1_fee is not None
                else result.estimated_l1_fee_wei
            )
            if self._fee_budget is not None:
                self._fee_budget.settle(
                    result.fee_reservation_wei,
                    execution_fee + l1_fee,
                )
            result.fee_reservation_wei = 0
        result.outcome = TxOutcome.CONFIRMED if receipt.get("status") == 1 else TxOutcome.REVERTED
        await self._clear_pending(result.tx_hash)
        if result.outcome is TxOutcome.CONFIRMED:
            result.error_class = None
            result.error_detail = None
        else:
            result.error_class = "execution reverted"
            result.error_detail = f"on-chain revert in block {result.block_number}"
        return result

    def _release_fee_reservation(self, result: TxResult) -> None:
        if self._fee_budget is not None and result.fee_reservation_wei:
            self._fee_budget.release(result.fee_reservation_wei)
        result.fee_reservation_wei = 0

    async def _clear_pending(self, tx_hash: Optional[str]) -> None:
        if self._pending_store is None or not tx_hash:
            return
        try:
            await self._pending_store.remove(tx_hash)
        except Exception as exc:
            # Keeping a stale entry is fail-safe: the next run will reconcile it
            # again and refuse nonce allocation if the journal cannot be updated.
            log.error("failed to clear durable pending transaction %s: %s", tx_hash, exc)

    def _base_tx_params(
        self, from_addr: str, value_wei: int, nonce: int, fees: FeeParams
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "from": from_addr,
            "value": value_wei,
            "nonce": nonce,
            "chainId": self._chain_id,
            "gas": fees.gas_limit,
        }
        if fees.is_eip1559:
            params["type"] = 2
            params["maxFeePerGas"] = fees.max_fee_per_gas
            params["maxPriorityFeePerGas"] = fees.max_priority_fee_per_gas
        else:
            params["gasPrice"] = fees.gas_price
        return params


__all__ = ["AsyncDexRouterClient", "DexClientError", "UnresolvedPendingTransaction"]
