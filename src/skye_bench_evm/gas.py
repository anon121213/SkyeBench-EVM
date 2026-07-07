"""Gas-fee oracle.

Polls the target network for a current, *slightly overpriced* fee so that test
transactions are mined promptly instead of sitting in the mempool — a stuck
queue would distort the throughput/latency numbers the benchmark is trying to
measure.

Supports EIP-1559 (maxFeePerGas / maxPriorityFeePerGas) and legacy (gasPrice),
auto-downgrading to legacy on chains that do not expose a base fee. Freshly
polled values are cached for a short, configurable TTL so we do not issue an RPC
call for every single transaction.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Callable, Optional

from web3 import AsyncWeb3, Web3

from .config import GasConfig
from .logging_setup import get_logger
from .models import FeeParams

log = get_logger("gas")


class GasCeilingExceeded(RuntimeError):
    """Raised when the resolved fee exceeds the configured safety ceiling."""


class FeeBudget:
    """Single-event-loop aggregate fee reservation ledger."""

    def __init__(self, limit_wei: int) -> None:
        self._limit = limit_wei
        self._reserved = 0
        self._spent = 0

    def reserve(self, worst_case_wei: int) -> None:
        if worst_case_wei <= 0:
            raise ValueError("fee reservation must be positive")
        if self._spent + self._reserved + worst_case_wei > self._limit:
            raise GasCeilingExceeded(
                "run fee budget exhausted: "
                f"spent={self._spent} reserved={self._reserved} "
                f"requested={worst_case_wei} limit={self._limit}"
            )
        self._reserved += worst_case_wei

    def release(self, reserved_wei: int) -> None:
        self._reserved = max(0, self._reserved - reserved_wei)

    def settle(self, reserved_wei: int, actual_wei: int) -> None:
        self.release(reserved_wei)
        self._spent += max(0, actual_wei)

    @property
    def remaining_wei(self) -> int:
        return max(0, self._limit - self._spent - self._reserved)


class GasOracle:
    """Caches and dispenses fee parameters for outgoing transactions.

    Thread/async-safe: concurrent callers within the TTL share one poll result;
    the first caller past expiry performs the refresh while others await it.
    """

    def __init__(
        self,
        w3: AsyncWeb3[Any],
        cfg: GasConfig,
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._w3 = w3
        self._cfg = cfg
        self._monotonic = monotonic
        self._lock = asyncio.Lock()
        self._cached: Optional[_RawFees] = None
        self._fetched_at: float = -1.0
        # Resolved once against the live chain: does it support EIP-1559?
        self._eip1559: Optional[bool] = None

    async def _raw(self) -> "_RawFees":
        now = self._monotonic()
        ttl = self._cfg.refresh_interval_s
        if self._cached is not None and ttl > 0 and (now - self._fetched_at) < ttl:
            return self._cached

        async with self._lock:
            now = self._monotonic()
            if self._cached is not None and ttl > 0 and (now - self._fetched_at) < ttl:
                return self._cached
            self._cached = await self._poll()
            self._fetched_at = self._monotonic()
            return self._cached

    async def _poll(self) -> "_RawFees":
        want_1559 = self._cfg.strategy == "eip1559"
        base_fee: Optional[int] = None
        priority_fee: Optional[int] = None

        if want_1559:
            block = await self._w3.eth.get_block("latest")
            base_fee = block.get("baseFeePerGas")
            if base_fee is not None:
                try:
                    priority_fee = await self._w3.eth.max_priority_fee
                except Exception:  # some nodes lack eth_maxPriorityFeePerGas
                    priority_fee = None

        if self._eip1559 is None:
            self._eip1559 = want_1559 and base_fee is not None
            if want_1559 and not self._eip1559:
                log.warning("chain does not expose baseFeePerGas; falling back to legacy gasPrice")

        gas_price: Optional[int] = None
        if not self._eip1559:
            gas_price = await self._w3.eth.gas_price

        return _RawFees(base_fee=base_fee, priority_fee=priority_fee, gas_price=gas_price)

    @property
    def refresh_interval_s(self) -> float:
        """The fee-cache TTL. Nothing can change before the next poll, so callers
        skipping work on ``GasCeilingExceeded`` should back off at least this long."""
        return self._cfg.refresh_interval_s

    async def get_fee_params(self, gas_limit: int) -> FeeParams:
        """Resolve concrete fee fields for one transaction."""
        raw = await self._raw()
        multiplier = self._cfg.fee_multiplier
        ceiling_wei = int(self._cfg.max_fee_ceiling_gwei * 1e9)

        if self._eip1559:
            priority = raw.priority_fee
            floor = int(self._cfg.min_priority_fee_gwei * 1e9)
            if priority is None or priority < floor:
                priority = floor
            base = raw.base_fee or 0
            # Ceiling covers a few blocks of base-fee growth plus the tip.
            max_fee = int(base * multiplier) + priority
            if max_fee > ceiling_wei:
                raise GasCeilingExceeded(
                    f"maxFeePerGas {max_fee} wei exceeds ceiling {ceiling_wei} wei"
                )
            return FeeParams(
                gas_limit=gas_limit,
                max_fee_per_gas=max_fee,
                max_priority_fee_per_gas=min(priority, max_fee),
            )

        if raw.gas_price is None:
            raise RuntimeError("legacy fee poll returned no gas price")
        price = int(raw.gas_price * multiplier)
        if price > ceiling_wei:
            raise GasCeilingExceeded(f"gasPrice {price} wei exceeds ceiling {ceiling_wei} wei")
        return FeeParams(gas_limit=gas_limit, gas_price=price)

    def snapshot_gwei(self) -> Optional[float]:
        """Last polled headline price in gwei, for progress logging."""
        if self._cached is None:
            return None
        if self._eip1559 and self._cached.base_fee is not None:
            return round(float(Web3.from_wei(self._cached.base_fee, "gwei")), 3)
        if self._cached.gas_price is not None:
            return round(float(Web3.from_wei(self._cached.gas_price, "gwei")), 3)
        return None


class _RawFees:
    __slots__ = ("base_fee", "priority_fee", "gas_price")

    def __init__(
        self,
        base_fee: Optional[int],
        priority_fee: Optional[int],
        gas_price: Optional[int],
    ) -> None:
        self.base_fee = base_fee
        self.priority_fee = priority_fee
        self.gas_price = gas_price


__all__ = ["FeeBudget", "GasOracle", "GasCeilingExceeded"]
