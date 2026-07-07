"""Async, per-account nonce manager.

Under concurrency a single account can have several transactions in flight. The
node's ``pending`` transaction count is not a reliable per-call allocator (two
coroutines can read the same value), so we allocate nonces locally behind a
per-address lock, seeded once from the chain and advanced monotonically.

On a hard nonce error the caller invokes :meth:`resync` to refetch the on-chain
value and discard stale local state.
"""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable

from web3 import AsyncWeb3, Web3

from .logging_setup import get_logger

log = get_logger("nonce")

# A callable that returns the current on-chain (pending) nonce for an address.
NonceFetcher = Callable[[str], Awaitable[int]]


class NonceManager:
    """Allocates strictly increasing nonces per address across coroutines."""

    def __init__(self, fetcher: NonceFetcher) -> None:
        self._fetch = fetcher
        self._next: dict[str, int] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._guard = asyncio.Lock()  # protects the maps themselves

    @staticmethod
    def _normalize(address: str) -> str:
        return Web3.to_checksum_address(address)

    async def _lock_for(self, address: str) -> asyncio.Lock:
        async with self._guard:
            lock = self._locks.get(address)
            if lock is None:
                lock = asyncio.Lock()
                self._locks[address] = lock
            return lock

    async def reserve(self, address: str) -> int:
        """Return the next nonce to use for ``address`` and advance the counter."""
        address = self._normalize(address)
        lock = await self._lock_for(address)
        async with lock:
            if address not in self._next:
                self._next[address] = await self._fetch(address)
                log.debug("seeded nonce for %s at %d", address, self._next[address])
            nonce = self._next[address]
            self._next[address] = nonce + 1
            return nonce

    async def resync(self, address: str) -> int:
        """Refetch the on-chain nonce and reset local state (call after a nonce error)."""
        address = self._normalize(address)
        lock = await self._lock_for(address)
        async with lock:
            fresh = await self._fetch(address)
            self._next[address] = fresh
            log.debug("resynced nonce for %s to %d", address, fresh)
            return fresh


def make_pending_fetcher(w3: AsyncWeb3[Any]) -> NonceFetcher:
    """Adapt an AsyncWeb3 into a NonceFetcher over the 'pending' block tag."""

    async def _fetch(address: str) -> int:
        return await w3.eth.get_transaction_count(Web3.to_checksum_address(address), "pending")

    return _fetch


__all__ = ["NonceManager", "NonceFetcher", "make_pending_fetcher"]
