from __future__ import annotations

import asyncio
import unittest

from skye_bench_evm.nonce import NonceManager


class NonceManagerTests(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_reservations_are_unique_and_seed_once(self) -> None:
        fetches = 0

        async def fetch(address: str) -> int:
            nonlocal fetches
            fetches += 1
            await asyncio.sleep(0)
            return 17

        manager = NonceManager(fetch)
        address = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"
        nonces = await asyncio.gather(*(manager.reserve(address) for _ in range(50)))

        self.assertEqual(fetches, 1)
        self.assertEqual(sorted(nonces), list(range(17, 67)))

    async def test_address_case_cannot_create_a_second_nonce_stream(self) -> None:
        async def fetch(address: str) -> int:
            return 3

        manager = NonceManager(fetch)
        checksum = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"
        lower = checksum.lower()

        first = await manager.reserve(checksum)
        second = await manager.reserve(lower)
        self.assertEqual((first, second), (3, 4))


if __name__ == "__main__":
    unittest.main()
