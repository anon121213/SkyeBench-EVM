"""Shared value objects passed between modules.

Kept dependency-free (no web3 imports) so every other module can import these
without creating import cycles.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from typing import Any, Optional

from eth_account.signers.local import LocalAccount


class TxOutcome(enum.Enum):
    """Terminal state of a single swap attempt."""

    CONFIRMED = "confirmed"
    """Mined and status == 1."""

    REVERTED = "reverted"
    """Mined but status == 0 (on-chain revert)."""

    SUBMITTED = "submitted"
    """Broadcast accepted, or transaction built successfully in dry-run mode."""

    SUBMIT_FAILED = "submit_failed"
    """Rejected before/at broadcast (nonce, funds, RPC error, timeout)."""

    RECEIPT_TIMEOUT = "receipt_timeout"
    """Broadcast succeeded but no receipt within the wait window."""


@dataclass(slots=True)
class Wallet:
    """A single signer used by one or more virtual users."""

    index: int
    signer: LocalAccount = field(repr=False, compare=False)

    @property
    def address(self) -> str:
        return self.signer.address

    def __repr__(self) -> str:  # never leak the key in logs/tracebacks
        return f"Wallet(index={self.index}, address={self.address})"


@dataclass(slots=True)
class Proxy:
    """An egress proxy used to spread load across source IPs."""

    index: int
    url: str

    def __repr__(self) -> str:  # credentials may be embedded in the URL
        scheme = self.url.split("://", 1)[0] if "://" in self.url else "?"
        return f"Proxy(index={self.index}, scheme={scheme})"


@dataclass(slots=True)
class FeeParams:
    """Resolved gas pricing for one transaction.

    Exactly one pricing mode is populated: EIP-1559 (max_fee_per_gas +
    max_priority_fee_per_gas) or legacy (gas_price).
    """

    gas_limit: int
    max_fee_per_gas: Optional[int] = None
    max_priority_fee_per_gas: Optional[int] = None
    gas_price: Optional[int] = None

    @property
    def is_eip1559(self) -> bool:
        return self.gas_price is None


@dataclass(slots=True)
class TxResult:
    """Per-attempt telemetry consumed by the metrics collector."""

    wallet_index: int
    outcome: TxOutcome
    amount_in_wei: int
    operation: str = "swap_native_for_stable"
    tx_hash: Optional[str] = None
    nonce: Optional[int] = None
    # Wall-clock latency of the send_raw_transaction RPC call, milliseconds.
    submit_latency_ms: Optional[float] = None
    # Local monotonic timestamp captured immediately before send_raw_transaction.
    # Retained across receipt retries so confirmation latency never resets.
    broadcast_monotonic_s: Optional[float] = field(default=None, repr=False)
    # Wall-clock latency from the first broadcast attempt to receipt, milliseconds.
    confirm_latency_ms: Optional[float] = None
    gas_used: Optional[int] = None
    block_number: Optional[int] = None
    effective_gas_price: Optional[int] = None
    # Pessimistic run-fee reservation held until a terminal receipt is known.
    fee_reservation_wei: int = field(default=0, repr=False)
    estimated_l1_fee_wei: int = field(default=0, repr=False)
    # Short, grouped error label (e.g. "nonce too low", "insufficient funds").
    error_class: Optional[str] = None
    error_detail: Optional[str] = None

    @property
    def is_success(self) -> bool:
        return self.outcome in (TxOutcome.CONFIRMED, TxOutcome.SUBMITTED)


@dataclass(slots=True)
class UserRuntime:
    """Everything a single virtual user needs to operate, assembled once at startup."""

    wallet: Wallet
    rpc_url: str
    proxy: Optional[Proxy] = None
    # Per-user deterministic RNG seed for reproducible traffic shaping.
    seed: int = 0
    extra: dict[str, Any] = field(default_factory=dict)
