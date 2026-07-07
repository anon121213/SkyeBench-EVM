from __future__ import annotations

import stat
import tempfile
import unittest
from pathlib import Path

from skye_bench_evm.pending_state import (
    PendingStateError,
    PendingTransaction,
    PendingTxStore,
)

_ADDRESS = "0xf39fd6e51aad88f6f4ce6ab8827279cfffb92266"


class PendingTxStoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_entries_survive_new_store_instance_and_are_owner_only(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir, "runtime", "pending.sqlite3")
            first = PendingTxStore(path)
            await first.initialize()
            await first.record(
                PendingTransaction(
                    chain_id=8453,
                    address=_ADDRESS,
                    nonce=7,
                    tx_hash="0x" + "ab" * 32,
                    operation="swap_native_for_stable",
                    raw_tx=b"signed",
                )
            )

            second = PendingTxStore(path)
            await second.initialize()
            entries = await second.list_for(8453, _ADDRESS.upper())

            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0].nonce, 7)
            self.assertEqual(entries[0].tx_hash, "0x" + "ab" * 32)
            self.assertEqual(entries[0].raw_tx, b"signed")
            self.assertEqual(await second.list_all(), entries)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)

            await second.remove(entries[0].tx_hash)
            self.assertEqual(await first.list_for(8453, _ADDRESS), [])

    async def test_unresolved_nonce_cannot_be_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = PendingTxStore(Path(temp_dir, "pending.sqlite3"))
            await store.initialize()
            await store.record(
                PendingTransaction(1, _ADDRESS, 3, "0x" + "11" * 32, "approve_stable")
            )
            with self.assertRaises(PendingStateError):
                await store.record(
                    PendingTransaction(
                        1,
                        _ADDRESS,
                        3,
                        "0x" + "22" * 32,
                        "swap_stable_for_native",
                    )
                )

    async def test_run_lease_rejects_a_second_process_owner(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir, "pending.sqlite3")
            first = PendingTxStore(path)
            second = PendingTxStore(path)
            await first.initialize()
            await second.initialize()
            first.acquire_run_lease()
            try:
                with self.assertRaisesRegex(PendingStateError, "already holds"):
                    second.acquire_run_lease()
            finally:
                first.release_run_lease()

            second.acquire_run_lease()
            second.release_run_lease()


if __name__ == "__main__":
    unittest.main()
