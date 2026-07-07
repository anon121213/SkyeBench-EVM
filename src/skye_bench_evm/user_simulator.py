"""One virtual user's behavior loop.

A user owns a wallet and a dedicated RPC connection and repeatedly executes an
atomic round trip:
  1. native -> stablecoin,
  2. wait for confirmation and a randomized think-time,
  3. approve the router when the current allowance is insufficient,
  4. stablecoin -> native for the complete current stablecoin balance.

Round trips are sequential per wallet. This is required because concurrent
cycles would race over the same ERC-20 balance and allowance.
"""

from __future__ import annotations

import asyncio
import random
from typing import Optional

from .config import BehaviorConfig, LoadConfig, native_amount_to_wei
from .dex_client import AsyncDexRouterClient
from .errors import classify_error
from .gas import GasCeilingExceeded, GasOracle
from .logging_setup import get_logger
from .metrics import MetricsCollector
from .models import FeeParams, TxOutcome, TxResult, UserRuntime, Wallet
from .nonce import NonceManager

log = get_logger("user")

# Pause after an iteration that failed before reaching the network, so a
# persistent local failure cannot become a tight skip loop that floods the
# metrics (and, with everything cached, starves the event loop).
_FAILURE_BACKOFF_S = 1.0

# Short wait between allowance re-reads after a confirmed approve. The receipt is
# already mined, so the on-chain state exists; this only rides out a node/replica
# serving a briefly stale read, which resolves in well under a block.
_ALLOWANCE_SETTLE_BACKOFF_S = 0.5
_FINAL_RECOVERY_INITIAL_BACKOFF_S = 1.0
_FINAL_RECOVERY_MAX_BACKOFF_S = 30.0


class FinalRecoveryError(RuntimeError):
    """Raised when a wallet cannot be returned to a stable terminal state."""


class VirtualUser:
    def __init__(
        self,
        runtime: UserRuntime,
        *,
        client: AsyncDexRouterClient,
        gas_oracle: GasOracle,
        nonce_manager: NonceManager,
        metrics: MetricsCollector,
        behavior: BehaviorConfig,
        load: LoadConfig,
        gas_limit: int,
        stop_event: asyncio.Event,
        swap_budget: Optional["SwapBudget"] = None,
        wallet_lock: Optional[asyncio.Lock] = None,
        gas_fee_ceiling_wei: Optional[int] = None,
        dry_run: bool = False,
    ) -> None:
        self._rt = runtime
        self._wallet: Wallet = runtime.wallet
        self._client = client
        self._gas = gas_oracle
        self._nonce = nonce_manager
        self._metrics = metrics
        self._behavior = behavior
        self._load = load
        self._gas_limit = gas_limit
        self._stop = stop_event
        self._budget = swap_budget
        self._wallet_lock = wallet_lock or asyncio.Lock()
        self._gas_fee_ceiling_wei = gas_fee_ceiling_wei
        self._dry_run = dry_run
        # Reproducible traffic shaping, never a security/identity primitive.
        self._rng = random.Random(runtime.seed)  # nosec B311
        # The fee ceiling cannot clear before the oracle's cache expires, so a
        # ceiling-skip backs off at least one TTL (floored for TTL=0 oracles).
        self._gas_backoff_s = max(
            getattr(gas_oracle, "refresh_interval_s", 0.0), _FAILURE_BACKOFF_S
        )
        self._uncertain_tx = False
        self._nonce_unreconciled = False
        self._halted = False

    # ---- public API ---------------------------------------------------------

    async def run(self, start_delay_s: float = 0.0) -> None:
        """Drive the user until the stop event is set or the swap budget is spent."""
        try:
            if start_delay_s > 0:
                await self._sleep_or_stop(start_delay_s)

            while not self._stop.is_set() and not self._uncertain_tx and not self._halted:
                if self._budget is not None and not self._budget.take():
                    self._stop.set()
                    break

                async with self._wallet_lock:
                    if self._stop.is_set():
                        break
                    await self._one_iteration()
        finally:
            await self._final_recovery()

    # ---- internals ----------------------------------------------------------

    async def _one_iteration(self) -> None:
        """Execute one native->stable->native cycle."""
        amount_wei = 0
        nonce_reserved = False
        forward_attempted = False
        try:
            if (
                not self._dry_run
                and self._load.await_receipts
                and not await self._recover_stable_balance()
            ):
                self._halted = True
                return

            amount_wei = await self._draw_amount_wei()
            fees = await self._fee_params()
            nonce = await self._nonce.reserve(self._wallet.address)
            nonce_reserved = True
            forward_attempted = True
            result = await self._client.swap_native_for_stable(
                self._wallet,
                amount_wei,
                fees,
                nonce,
                await_receipt=self._load.await_receipts,
                receipt_timeout_s=self._load.receipt_timeout_s,
            )
            nonce_reserved = False
            if (
                result.outcome is TxOutcome.SUBMIT_FAILED
                and result.nonce is None
                and self._budget is not None
            ):
                # Quote/function construction failed before _submit received the
                # reserved nonce, so no forward transaction was attempted.
                self._budget.refund()
            result = await self._settle_receipt_timeout(result)
            self._metrics.record(result)

            if result.outcome is TxOutcome.SUBMIT_FAILED:
                await self._handle_submit_failure()
                return

            if self._dry_run or not self._load.await_receipts:
                return

            if result.outcome is not TxOutcome.CONFIRMED:
                return

            # The stop signal short-circuits the delay, but never the recovery leg:
            # once stablecoins were received, return them before this user exits.
            think = self._draw_delay_s()
            await self._sleep_or_stop(think)

            if not await self._recover_stable_balance():
                self._halted = True
        except GasCeilingExceeded as exc:
            self._record_skip(amount_wei, exc)
            if not forward_attempted and self._budget is not None:
                # No swap happened; give the unit back so a fee spike cannot
                # silently drain the global swap budget with skip records.
                self._budget.refund()
            await self._sleep_or_stop(self._gas_backoff_s)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # defensive: never let one iteration kill the user
            if nonce_reserved:
                await self._handle_submit_failure()
            if not forward_attempted and self._budget is not None:
                # Local/pre-submit failures (for example a transient balance RPC
                # read) must not consume the global forward-swap budget.
                self._budget.refund()
            self._record_skip(amount_wei, exc)
            await self._sleep_or_stop(_FAILURE_BACKOFF_S)

    async def _recover_stable_balance(self) -> bool:
        """Approve and sell the complete stablecoin balance, if any."""
        amount = await self._client.stable_balance(self._wallet.address)
        if amount <= 0:
            return True

        allowance = await self._client.stable_allowance(self._wallet.address)
        if allowance < amount:
            # Some ERC-20 implementations reject non-zero -> non-zero allowance
            # changes. Reset first when a stale partial allowance remains.
            if allowance > 0:
                reset = await self._approve(0)
                if reset.outcome is not TxOutcome.CONFIRMED:
                    return False
            approved = await self._approve(amount)
            if approved.outcome is not TxOutcome.CONFIRMED:
                return False
            # Some nodes serve the approve receipt before their state trie
            # reflects the new allowance. Confirm it actually landed before the
            # reverse swap, which would otherwise revert on a stale allowance and
            # waste gas.
            if not await self._allowance_settled(amount):
                return False

        swapped = await self._swap_back(amount)
        return swapped.outcome is TxOutcome.CONFIRMED

    async def _allowance_settled(self, required: int, *, attempts: int = 3) -> bool:
        """Poll the router allowance until it covers ``required``.

        Guards against a race with nodes that return the approve receipt before
        the allowance read reflects it. Sleeps are stop-aware so this never
        delays shutdown.
        """
        allowance = 0
        for attempt in range(attempts):
            allowance = await self._client.stable_allowance(self._wallet.address)
            if allowance >= required:
                return True
            if attempt + 1 < attempts:
                await self._sleep_or_stop(_ALLOWANCE_SETTLE_BACKOFF_S)
        log.warning(
            "router allowance for %s still %d < %d after %d checks; skipping reverse swap",
            self._wallet.address,
            allowance,
            required,
            attempts,
        )
        return False

    async def _approve(self, amount: int) -> TxResult:
        fees = await self._fee_params()
        nonce = await self._nonce.reserve(self._wallet.address)
        try:
            result = await self._client.approve_stable(
                self._wallet,
                amount,
                fees,
                nonce,
                receipt_timeout_s=self._load.receipt_timeout_s,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            await self._handle_submit_failure()
            raise
        result = await self._settle_receipt_timeout(result)
        self._metrics.record(result)
        if result.outcome is TxOutcome.SUBMIT_FAILED:
            await self._handle_submit_failure()
        return result

    async def _swap_back(self, amount: int) -> TxResult:
        fees = await self._fee_params()
        nonce = await self._nonce.reserve(self._wallet.address)
        try:
            result = await self._client.swap_stable_for_native(
                self._wallet,
                amount,
                fees,
                nonce,
                receipt_timeout_s=self._load.receipt_timeout_s,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            await self._handle_submit_failure()
            raise
        result = await self._settle_receipt_timeout(result)
        self._metrics.record(result)
        if result.outcome is TxOutcome.SUBMIT_FAILED:
            await self._handle_submit_failure()
        return result

    async def _settle_receipt_timeout(self, result: TxResult) -> TxResult:
        """Give an accepted transaction one extra receipt window before halting."""
        if result.outcome is not TxOutcome.RECEIPT_TIMEOUT:
            return result
        result = await self._client.await_receipt_for(
            result, receipt_timeout_s=self._load.receipt_timeout_s
        )
        if result.outcome is TxOutcome.RECEIPT_TIMEOUT:
            self._uncertain_tx = True
            log.error(
                "wallet %s has an unresolved transaction %s; "
                "halting this user to avoid duplicate spending",
                self._wallet.address,
                result.tx_hash,
            )
        return result

    async def _final_recovery(self) -> None:
        if self._dry_run or not self._load.await_receipts:
            return
        if self._uncertain_tx or self._nonce_unreconciled:
            reason = (
                "transaction state is uncertain"
                if self._uncertain_tx
                else "the pending nonce could not be reconciled"
            )
            raise FinalRecoveryError(
                f"cannot safely recover wallet {self._wallet.address}: {reason}; "
                "the durable pending-transaction journal must be reconciled first"
            )

        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._load.final_recovery_timeout_s
        backoff = _FINAL_RECOVERY_INITIAL_BACKOFF_S
        attempt = 0
        last_error: Optional[BaseException] = None

        async with self._wallet_lock:
            while True:
                attempt += 1
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                try:
                    recovered = await asyncio.wait_for(
                        self._recover_stable_balance(),
                        timeout=remaining,
                    )
                    if self._uncertain_tx or self._nonce_unreconciled:
                        reason = (
                            "transaction state became uncertain"
                            if self._uncertain_tx
                            else "pending nonce could not be reconciled"
                        )
                        raise FinalRecoveryError(reason)
                    if recovered:
                        remaining = deadline - loop.time()
                        if remaining <= 0:
                            break
                        balance = await asyncio.wait_for(
                            self._client.stable_balance(self._wallet.address),
                            timeout=remaining,
                        )
                        if balance <= 0:
                            log.info(
                                "final stablecoin recovery completed for %s after %d attempt(s)",
                                self._wallet.address,
                                attempt,
                            )
                            return
                        last_error = FinalRecoveryError(
                            f"stablecoin balance remains non-zero after recovery: {balance}"
                        )
                    else:
                        last_error = FinalRecoveryError("recovery transaction did not confirm")
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    last_error = exc

                if self._uncertain_tx or self._nonce_unreconciled:
                    break

                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                delay = min(backoff, remaining)
                log.warning(
                    "final recovery attempt %d failed for %s (%s); retrying in %.1fs",
                    attempt,
                    self._wallet.address,
                    last_error,
                    delay,
                )
                await asyncio.sleep(delay)
                backoff = min(backoff * 2.0, _FINAL_RECOVERY_MAX_BACKOFF_S)

        error = FinalRecoveryError(
            "final stablecoin recovery exhausted its "
            f"{self._load.final_recovery_timeout_s:.0f}s deadline for {self._wallet.address}"
        )
        self._record_skip(0, last_error or error)
        raise error from last_error

    async def _handle_submit_failure(self) -> bool:
        # A nonce is reserved before build/broadcast. Any submit failure may leave
        # it unused, so always refetch the pending nonce in this sequential flow.
        try:
            await self._nonce.resync(self._wallet.address)
            return True
        except Exception as exc:  # resync itself may hit the RPC
            self._nonce_unreconciled = True
            self._halted = True
            log.error(
                "nonce resync failed for %s; halting wallet to prevent a nonce gap: %s",
                self._wallet.address,
                exc,
            )
            return False

    def _record_skip(self, amount_wei: int, exc: BaseException) -> None:
        cls, detail = classify_error(exc)
        self._metrics.record(
            TxResult(
                wallet_index=self._wallet.index,
                outcome=TxOutcome.SUBMIT_FAILED,
                amount_in_wei=amount_wei,
                operation="round_trip",
                error_class=cls,
                error_detail=detail,
            )
        )

    async def _draw_amount_wei(self) -> int:
        """Draw a configured native-token amount and convert it to wei exactly."""
        minimum = native_amount_to_wei(self._behavior.min_amount_native)
        maximum = native_amount_to_wei(self._behavior.max_amount_native)
        amount = self._rng.randint(minimum, maximum)
        if amount <= 0:  # validate() should catch this; keep the invariant local.
            raise RuntimeError("configured native amount rounded to zero")
        return amount

    async def _fee_params(self) -> FeeParams:
        """Resolve fee parameters and enforce the configured fee ceiling."""
        fees = await self._gas.get_fee_params(self._gas_limit)

        if fees.is_eip1559:
            self._require_fee_field(fees.max_fee_per_gas, "maxFeePerGas")
            self._require_fee_field(fees.max_priority_fee_per_gas, "maxPriorityFeePerGas")
            self._enforce_fee_ceiling(fees.max_fee_per_gas, "maxFeePerGas")
            return fees

        self._require_fee_field(fees.gas_price, "gasPrice")
        self._enforce_fee_ceiling(fees.gas_price, "gasPrice")
        return fees

    @staticmethod
    def _require_fee_field(value: Optional[int], field: str) -> None:
        if value is None:
            raise RuntimeError(f"GasOracle returned no {field}")

    def _enforce_fee_ceiling(self, value: Optional[int], field: str) -> None:
        if value is None:
            raise RuntimeError(f"GasOracle returned no {field}")
        ceiling = self._gas_fee_ceiling_wei
        if ceiling is not None and value > ceiling:
            raise GasCeilingExceeded(f"{field} {value} wei exceeds ceiling {ceiling} wei")

    def _draw_delay_s(self) -> float:
        """Draw the configured inter-round think time."""
        return self._rng.uniform(self._behavior.min_delay_s, self._behavior.max_delay_s)

    async def _sleep_or_stop(self, seconds: float) -> None:
        """Sleep, but wake immediately if the stop event fires."""
        if seconds <= 0:
            return
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass


class SwapBudget:
    """Shared atomic counter enforcing a global cap on total swaps.

    Single-event-loop use: ``take`` does not await, so the check-and-decrement is
    race-free across coroutines.
    """

    def __init__(self, limit: int) -> None:
        self._remaining = limit
        self._enabled = limit > 0

    def take(self) -> bool:
        if not self._enabled:
            return True
        if self._remaining <= 0:
            return False
        self._remaining -= 1
        return True

    def refund(self) -> None:
        """Return one unit taken by an iteration that never attempted a swap."""
        if self._enabled:
            self._remaining += 1

    @property
    def remaining(self) -> int:
        return self._remaining


__all__ = ["VirtualUser", "SwapBudget", "FinalRecoveryError"]
