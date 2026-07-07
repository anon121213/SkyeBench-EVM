"""Shared test fixtures.

Tests must be hermetic: they never read the operator's real config.toml,
wallets.txt or proxies.txt (which hold live endpoints and private keys). This
module provides a minimal valid config template and a well-known throwaway key.
"""

from __future__ import annotations

from pathlib import Path

# Hardhat/Anvil dev key #0 — publicly known, never holds real funds.
TEST_PRIVATE_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"

# A complete, valid config without [telegram]/[sheets], so tests can append
# their own tables without declaring one twice.
CONFIG_TOML = """\
[network]
rpc_urls = ["https://rpc.example.test"]
chain_id = 11155111
poa = true
request_timeout_s = 30.0

[dex]
router_address = "0x7a250d5630b4cf539739df2c5dacb4c659f2488d"
factory_address = "0x5c69bee701ef814a2b6a3edd4b1652cb9cc5aa6f"
stablecoin_address = "0x1f9840a85d5af5bf1d1762f925bdaddc4201f984"
wrapped_native_address = ""
slippage_bps = 50
deadline_s = 300
supports_fee_on_transfer = false
fee_on_transfer_bps = 0

[load]
concurrent_users = 10
reuse_wallets = false
ramp_up_s = 5.0
duration_s = 120.0
max_total_swaps = 7
max_inflight_per_user = 4
await_receipts = true
receipt_timeout_s = 120.0
receipt_poll_latency_s = 2.0
final_recovery_timeout_s = 0.2

[behavior]
min_delay_s = 0.5
max_delay_s = 3.0
min_amount_native = 0.0005
max_amount_native = 0.002
base_seed = 1337

[gas]
strategy = "eip1559"
fee_multiplier = 1.25
min_priority_fee_gwei = 1.5
refresh_interval_s = 3.0
max_fee_ceiling_gwei = 500.0
gas_limit = 250000
estimate_gas = false
max_total_fee_native = 0.01
max_run_fee_native = 1.0
min_native_reserve = 0.001
l1_fee_oracle_address = ""

[files]
wallets_path = "wallets.txt"
proxies_path = "proxies.txt"
abi_path = "abis/uniswap_v2_router.json"
pending_state_path = "runtime/pending_transactions.sqlite3"

[safety]
dry_run = false

[logging]
level = "INFO"
progress_interval_s = 10.0
json = false
"""


def write_config(directory: Path, extra: str = "") -> Path:
    """Write the fixture config (plus optional extra TOML) and return its path."""
    path = Path(directory, "config.toml")
    path.write_text(CONFIG_TOML + extra, encoding="utf-8")
    path.chmod(0o600)
    return path


def write_wallets(directory: Path, keys: tuple[str, ...] = (TEST_PRIVATE_KEY,)) -> Path:
    """Write a wallets file with throwaway keys and return its path."""
    path = Path(directory, "wallets.txt")
    path.write_text("\n".join(keys) + "\n", encoding="utf-8")
    path.chmod(0o600)
    return path
