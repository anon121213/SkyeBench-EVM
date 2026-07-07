"""Asynchronous EVM load-testing harness.

Simulates concurrent virtual users executing native-token -> stablecoin -> native
round trips through a DEX router to benchmark RPC-node throughput and router
resilience under load. There is no chain-id allowlist: the live chain id is
verified against the configured ``network.chain_id`` at startup, and
``config.SafetyConfig.dry_run`` builds and signs without ever broadcasting.
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "1.0.0"
