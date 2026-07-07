"""Durable journal for transactions whose terminal receipt is not yet known.

The journal is written *before* ``eth_sendRawTransaction``. A process crash or a
lost RPC response therefore cannot erase the relationship between wallet, nonce
and deterministic transaction hash. Entries are removed only after a terminal
receipt or a conclusive pre-mempool rejection.
"""

from __future__ import annotations

import asyncio
import fcntl
import os
import sqlite3
import stat
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path


class PendingStateError(RuntimeError):
    """Raised when the durable pending-transaction journal cannot be trusted."""


@dataclass(frozen=True, slots=True)
class PendingTransaction:
    chain_id: int
    address: str
    nonce: int
    tx_hash: str
    operation: str
    raw_tx: bytes | None = None
    created_at: float = 0.0


class RunLease:
    """Process-wide exclusive lease for one pending-state database."""

    def __init__(self, path: Path) -> None:
        self._path = path.with_name(path.name + ".lock")
        self._fd: int | None = None

    def acquire(self) -> None:
        if self._fd is not None:
            return
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(self._path, flags, 0o600)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(f"run lease is not a regular file: {self._path}")
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode())
        except BlockingIOError as exc:
            if "fd" in locals():
                os.close(fd)
            raise PendingStateError(
                f"another benchmark process already holds the run lease: {self._path}"
            ) from exc
        except OSError as exc:
            if "fd" in locals():
                os.close(fd)
            raise PendingStateError(f"cannot acquire run lease {self._path}: {exc}") from exc
        self._fd = fd

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


class PendingTxStore:
    """Small SQLite-backed transaction journal.

    All instances use short-lived SQLite connections, so separate CLI/bot
    processes cannot corrupt the file. The in-process lock avoids avoidable
    SQLITE_BUSY contention between concurrent virtual users.
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self._path = Path(path)
        self._lock = asyncio.Lock()
        self._initialized = False
        self._lease = RunLease(self._path)

    @property
    def path(self) -> Path:
        return self._path

    def acquire_run_lease(self) -> None:
        self._require_initialized()
        self._lease.acquire()

    def release_run_lease(self) -> None:
        self._lease.release()

    async def initialize(self) -> None:
        async with self._lock:
            await asyncio.to_thread(self._initialize_sync)
            self._initialized = True

    async def record(self, pending: PendingTransaction) -> None:
        self._require_initialized()
        normalized = PendingTransaction(
            chain_id=pending.chain_id,
            address=pending.address.lower(),
            nonce=pending.nonce,
            tx_hash=pending.tx_hash.lower(),
            operation=pending.operation,
            raw_tx=pending.raw_tx,
            created_at=pending.created_at or time.time(),
        )
        async with self._lock:
            await asyncio.to_thread(self._record_sync, normalized)

    async def remove(self, tx_hash: str) -> None:
        self._require_initialized()
        async with self._lock:
            await asyncio.to_thread(self._remove_sync, tx_hash.lower())

    async def list_for(self, chain_id: int, address: str) -> list[PendingTransaction]:
        self._require_initialized()
        async with self._lock:
            return await asyncio.to_thread(self._list_for_sync, chain_id, address.lower())

    async def list_all(self) -> list[PendingTransaction]:
        self._require_initialized()
        async with self._lock:
            return await asyncio.to_thread(self._list_all_sync)

    def _require_initialized(self) -> None:
        if not self._initialized:
            raise PendingStateError("pending transaction store is not initialized")

    def _initialize_sync(self) -> None:
        parent = self._path.parent
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if parent.is_symlink():
            raise PendingStateError(f"pending-state directory must not be a symlink: {parent}")
        # A bare filename legitimately uses the current working directory.
        # Securing the journal must never chmod the project/deployment root.
        if parent.resolve() != Path.cwd().resolve():
            try:
                parent.chmod(0o700)
            except OSError as exc:
                raise PendingStateError(
                    f"cannot secure pending-state directory {parent}: {exc}"
                ) from exc

        if self._path.is_symlink():
            raise PendingStateError(f"pending-state database must not be a symlink: {self._path}")

        with closing(self._connect()) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pending_transactions (
                    chain_id INTEGER NOT NULL,
                    address TEXT NOT NULL,
                    nonce INTEGER NOT NULL,
                    tx_hash TEXT PRIMARY KEY,
                    operation TEXT NOT NULL,
                    raw_tx BLOB,
                    created_at REAL NOT NULL,
                    UNIQUE(chain_id, address, nonce)
                )
                """
            )
            columns = {
                str(row[1])
                for row in conn.execute("PRAGMA table_info(pending_transactions)").fetchall()
            }
            if "raw_tx" not in columns:
                conn.execute("ALTER TABLE pending_transactions ADD COLUMN raw_tx BLOB")
            conn.commit()

        mode = stat.S_IMODE(self._path.stat().st_mode)
        if mode != 0o600:
            try:
                self._path.chmod(0o600)
            except OSError as exc:
                raise PendingStateError(
                    f"cannot secure pending-state database {self._path}: {exc}"
                ) from exc
        if stat.S_IMODE(self._path.stat().st_mode) != 0o600:
            raise PendingStateError(
                f"pending-state database {self._path} must have permissions 0600"
            )

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path, timeout=30.0)
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _record_sync(self, pending: PendingTransaction) -> None:
        try:
            with closing(self._connect()) as conn:
                conn.execute(
                    """
                    INSERT INTO pending_transactions
                        (chain_id, address, nonce, tx_hash, operation, raw_tx, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        pending.chain_id,
                        pending.address,
                        pending.nonce,
                        pending.tx_hash,
                        pending.operation,
                        pending.raw_tx,
                        pending.created_at,
                    ),
                )
                conn.commit()
        except sqlite3.IntegrityError as exc:
            raise PendingStateError(
                "refusing to overwrite an unresolved transaction for "
                f"chain={pending.chain_id} address={pending.address} nonce={pending.nonce}"
            ) from exc
        except sqlite3.Error as exc:
            raise PendingStateError(f"cannot persist pending transaction: {exc}") from exc

    def _remove_sync(self, tx_hash: str) -> None:
        try:
            with closing(self._connect()) as conn:
                conn.execute("DELETE FROM pending_transactions WHERE tx_hash = ?", (tx_hash,))
                conn.commit()
        except sqlite3.Error as exc:
            raise PendingStateError(f"cannot clear pending transaction {tx_hash}: {exc}") from exc

    def _list_for_sync(self, chain_id: int, address: str) -> list[PendingTransaction]:
        try:
            with closing(self._connect()) as conn:
                rows = conn.execute(
                    """
                    SELECT chain_id, address, nonce, tx_hash, operation, raw_tx, created_at
                    FROM pending_transactions
                    WHERE chain_id = ? AND address = ?
                    ORDER BY nonce, created_at
                    """,
                    (chain_id, address),
                ).fetchall()
        except sqlite3.Error as exc:
            raise PendingStateError(f"cannot read pending transaction journal: {exc}") from exc
        return [PendingTransaction(*row) for row in rows]

    def _list_all_sync(self) -> list[PendingTransaction]:
        try:
            with closing(self._connect()) as conn:
                rows = conn.execute(
                    """
                    SELECT chain_id, address, nonce, tx_hash, operation, raw_tx, created_at
                    FROM pending_transactions
                    ORDER BY chain_id, address, nonce, created_at
                    """
                ).fetchall()
        except sqlite3.Error as exc:
            raise PendingStateError(f"cannot read pending transaction journal: {exc}") from exc
        return [PendingTransaction(*row) for row in rows]


__all__ = [
    "PendingStateError",
    "PendingTransaction",
    "PendingTxStore",
    "RunLease",
]
