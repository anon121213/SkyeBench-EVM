"""Error-string classification.

RPC/EVM errors arrive as free-form strings that vary across clients (geth, erigon,
reth, nethermind, provider gateways). We fold them into a small, stable set of
labels so the metrics report shows an actionable failure taxonomy instead of a
thousand unique messages.
"""

from __future__ import annotations

import re
from typing import Optional

# Ordered: first match wins, so put the specific ones first. Bare HTTP status
# codes are guarded against hex neighbours so they cannot match digits inside a
# transaction hash embedded in the message (e.g. web3's TimeExhausted text).
_ERROR_RULES: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern), label)
    for pattern, label in (
        ("insufficient_output_amount", "slippage: insufficient output"),
        ("insufficient_liquidity", "router: insufficient liquidity"),
        ("expired", "deadline expired"),
        ("nonce too low", "nonce too low"),
        ("nonce too high", "nonce too high"),
        ("already known", "already known"),
        ("known transaction", "already known"),
        ("replacement transaction underpriced", "replacement underpriced"),
        ("transaction underpriced", "underpriced"),
        ("insufficient funds", "insufficient funds"),
        ("intrinsic gas too low", "gas limit too low"),
        ("gas required exceeds", "gas limit too low"),
        ("exceeds block gas limit", "gas over block limit"),
        ("max fee per gas less than block base fee", "maxfee below basefee"),
        ("execution reverted", "execution reverted"),
        ("too many requests", "rate limited"),
        ("rate limit", "rate limited"),
        (r"(?<![0-9a-fx])429(?![0-9a-f])", "rate limited"),
        (r"(?<![0-9a-fx])502(?![0-9a-f])", "gateway 5xx"),
        (r"(?<![0-9a-fx])503(?![0-9a-f])", "gateway 5xx"),
        (r"(?<![0-9a-fx])504(?![0-9a-f])", "gateway 5xx"),
        ("bad gateway", "gateway 5xx"),
        ("service unavailable", "gateway 5xx"),
        ("timed out", "timeout"),
        ("timeout", "timeout"),
        ("not in the chain after", "timeout"),
        ("connection", "connection error"),
        ("gas ceiling", "gas ceiling exceeded"),
    )
)

# Error classes observed *after* send_raw_transaction was issued that explicitly
# do NOT prove the node rejected the transaction. This set is exported for
# reporting/tests; the decision helper below is deliberately more conservative:
# every unknown post-broadcast failure is ambiguous unless it is in the
# definitive-rejection set.
AMBIGUOUS_BROADCAST_ERRORS: frozenset[str] = frozenset(
    {
        "timeout",
        "connection error",
        "rate limited",
        "gateway 5xx",
        "already known",
        "nonce too low",
    }
)

# These responses prove that the submitted raw transaction itself was rejected
# before entering the mempool. Only these permit the sequential caller to
# resynchronise its pending nonce. Unknown provider/client errors are excluded:
# the request may have reached the node before its response was lost.
DEFINITIVE_BROADCAST_REJECTIONS: frozenset[str] = frozenset(
    {
        "nonce too high",
        "replacement underpriced",
        "underpriced",
        "insufficient funds",
        "gas limit too low",
        "gas over block limit",
        "maxfee below basefee",
        "execution reverted",
        "slippage: insufficient output",
        "router: insufficient liquidity",
        "deadline expired",
        "gas ceiling exceeded",
    }
)


def is_ambiguous_broadcast_error(error_class: Optional[str]) -> bool:
    """True unless a post-broadcast error conclusively proves rejection.

    This is intentionally fail-closed for nonce reuse. A new provider error must
    halt and reconcile by deterministic transaction hash rather than silently
    becoming permission to reuse the reserved nonce.
    """
    return error_class not in DEFINITIVE_BROADCAST_REJECTIONS


def classify_error(exc: BaseException) -> tuple[str, str]:
    """Return (short_class, detail) for an exception."""
    detail = str(exc).strip() or type(exc).__name__
    haystack = detail.lower()
    for rule, label in _ERROR_RULES:
        if rule.search(haystack):
            return label, detail
    return f"other: {type(exc).__name__}", detail


__all__ = [
    "classify_error",
    "is_ambiguous_broadcast_error",
    "AMBIGUOUS_BROADCAST_ERRORS",
    "DEFINITIVE_BROADCAST_REJECTIONS",
]
