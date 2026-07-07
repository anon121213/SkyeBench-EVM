# SkyeBench EVM — setup guide

This guide describes a safe, production-style setup for authorized EVM DEX/RPC
benchmarking. It is not a Sybil, airdrop-farming, or anti-detection guide.

## Current safe defaults

The repository is configured to fail closed:

- `config.toml` has `safety.dry_run = true`.
- `wallets.txt` is intentionally empty.
- `config.toml`, `wallets.txt`, and `proxies.txt` must be regular files with
  permissions exactly `0600`.
- The example wallet file contains public development keys only. Never fund or
  reuse those keys on mainnet.

## 1. Create the Python environment

From the project root:

```bash
cd skye-bench-evm

python3.12 -m venv .venv
source .venv/bin/activate

python -m pip install --upgrade pip
pip install --require-hashes -r requirements.lock
pip install --no-deps --no-build-isolation -e .
```

For development checks, install the dev lock instead:

```bash
pip install --require-hashes -r requirements-dev.lock
pip install --no-deps --no-build-isolation -e .
```

Quick check:

```bash
skye-bench-evm --help
skye-bench-evm-bot --help
```

## 2. Secure private runtime files

```bash
chmod 600 config.toml wallets.txt proxies.txt
```

On macOS:

```bash
stat -f '%OLp %N' config.toml wallets.txt proxies.txt
```

On Linux:

```bash
stat -c '%a %n' config.toml wallets.txt proxies.txt
```

Expected result:

```text
600 config.toml
600 wallets.txt
600 proxies.txt
```

The loader rejects symlinks and any mode other than `0600`.

## 3. Add dedicated wallets

Edit `wallets.txt`.

Format:

```text
0xPRIVATE_KEY_1
0xPRIVATE_KEY_2
0xPRIVATE_KEY_3
0xPRIVATE_KEY_4
0xPRIVATE_KEY_5
```

Rules:

- Use newly generated, dedicated, low-value benchmark wallets.
- Do not use personal wallets.
- Do not use public Hardhat/example keys.
- Do not commit `wallets.txt`.
- Keep one private key per line.
- Blank lines and `#` comments are allowed.

After editing:

```bash
chmod 600 wallets.txt
```

## 4. Configure RPC

In `config.toml`:

```toml
[network]
rpc_urls = ["https://YOUR_DEDICATED_BASE_RPC_ENDPOINT"]
chain_id = 8453
poa = true
request_timeout_s = 30.0
```

Recommendations:

- Use a dedicated RPC provider, paid endpoint, or self-hosted node.
- Do not use public rate-limited Base RPC for live runs.
- `chain_id = 8453` is Base Mainnet.
- For another chain, update `chain_id`, router, factory, wrapped-native, and
  stablecoin addresses together.

## 5. Configure the DEX router

Base Mainnet example:

```toml
[dex]
router_address = "0x4752ba5dbc23f44d87826276bf6fd6b1c372ad24"
factory_address = "0x8909Dc15e40173Ff4699343b6eB8132c65e18eC6"
stablecoin_address = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
wrapped_native_address = "0x4200000000000000000000000000000000000006"
slippage_bps = 50
deadline_s = 300
supports_fee_on_transfer = false
fee_on_transfer_bps = 0
```

Before a live run, verify:

- the router is Uniswap-V2-compatible;
- `router.WETH()` matches `wrapped_native_address`;
- `router.factory()` matches `factory_address`;
- the stablecoin address is the intended token;
- the WETH/stablecoin pair has enough liquidity.

## 6. Configure load limits

Conservative first live-run settings:

```toml
[load]
concurrent_users = 1
reuse_wallets = false
ramp_up_s = 5.0
duration_s = 60.0
max_total_swaps = 1
max_inflight_per_user = 1
await_receipts = true
receipt_timeout_s = 180.0
receipt_poll_latency_s = 2.0
final_recovery_timeout_s = 900.0
```

Notes:

- `concurrent_users` is capped by the number of wallets.
- `await_receipts = true` is required for safe stablecoin recovery.
- Live runs require a positive `max_total_swaps`.
- `ramp_up_s` linearly spreads user starts over the configured window.

## 7. Configure swap amounts and delays

```toml
[behavior]
min_delay_s = 1.0
max_delay_s = 3.0
min_amount_native = 0.00001
max_amount_native = 0.00002
base_seed = 1337
```

Amounts are in the chain's native token, then converted to wei exactly. The
config validator fails before runtime if the amount range rounds below 1 wei.

## 8. Configure gas limits

Base Mainnet example:

```toml
[gas]
strategy = "eip1559"
fee_multiplier = 1.25
min_priority_fee_gwei = 0.001
refresh_interval_s = 3.0
max_fee_ceiling_gwei = 5.0
gas_limit = 250000
estimate_gas = false
max_total_fee_native = 0.001
max_run_fee_native = 0.03
min_native_reserve = 0.0002
l1_fee_oracle_address = "0x420000000000000000000000000000000000000F"
```

Meaning:

- `max_total_fee_native` caps one transaction's worst-case execution + L1 fee.
- `max_run_fee_native` caps the process-wide pessimistic fee budget.
- `min_native_reserve` is the native balance that must remain on each wallet.
- On OP Stack chains, keep the L1 fee oracle configured so fee caps include
  rollup data fees.

## 9. Keep dry-run enabled until the final live check

Dry-run mode:

```toml
[safety]
dry_run = true
```

Dry-run command:

```bash
source .venv/bin/activate
python -m skye_bench_evm --config config.toml --dry-run
```

If `wallets.txt` is still empty, the expected error is:

```text
WalletLoadError: no usable private keys found in wallets.txt
```

That is a safe pre-Web3 failure.

## 10. Optional proxies

`proxies.txt` may stay empty.

Supported formats:

```text
http://user:pass@host:port
socks5://user:pass@host:port
```

After editing:

```bash
chmod 600 proxies.txt
```

Use proxies only for infrastructure load distribution. They do not make on-chain
activity independent or anonymous.

## 11. Pre-flight checks

Run these before every serious run:

```bash
source .venv/bin/activate

python -m unittest discover -s tests -p 'test*.py'
ruff check .
ruff format --check .
mypy src
python -m pip check
```

Expected:

```text
Ran 76 tests ... OK
All checks passed!
Success: no issues found
No broken requirements found.
```

## 12. First live run

Only after the dry-run is clean:

```toml
[safety]
dry_run = false
```

Run one tiny round trip:

```bash
python -m skye_bench_evm \
  --config config.toml \
  --users 1 \
  --duration 60 \
  --max-swaps 1 \
  --report-out first-live.report.json
```

After completion, check:

- the wallet has no unexpected stablecoin residue;
- `runtime/pending_transactions.sqlite3` has no unresolved transaction for the
  active wallet;
- the report does not show repeated `receipt_timeout`, `insufficient funds`, or
  `gas ceiling exceeded`;
- gas spent stayed within the configured caps.

Increase `concurrent_users`, `duration_s`, and `max_total_swaps` only after this
single-wallet run is clean.

## 13. Telegram bot

Configure:

```toml
[telegram]
enabled = true
bot_token = ""
admin_ids = [123456789]
default_run_duration_s = 120.0
max_run_duration_s = 1800.0
```

Prefer supplying the token via environment:

```bash
export SKYE_TELEGRAM__BOT_TOKEN="123456:ABC..."
```

Run:

```bash
python -m skye_bench_evm.tg_bot --config config.toml
```

Commands:

```text
/run_benchmark 120
/status
/stop
/help
```

## 14. systemd deployment

Use a dedicated OS user:

```bash
sudo useradd --system --create-home --shell /usr/sbin/nologin evm
```

Recommended deployment path:

```text
/opt/skye-bench-evm
```

Prepare private files:

```bash
sudo -u evm install -m 600 /secure/path/wallets.txt /opt/skye-bench-evm/wallets.txt
sudo -u evm chmod 600 /opt/skye-bench-evm/config.toml
sudo -u evm chmod 600 /opt/skye-bench-evm/proxies.txt
sudo -u evm install -d -m 700 /opt/skye-bench-evm/runtime
```

Install the unit:

```bash
sudo cp deploy/skye-bench-evm.service /etc/systemd/system/skye-bench-evm.service
sudo systemctl daemon-reload
sudo systemctl enable skye-bench-evm.service
sudo systemctl start skye-bench-evm.service
```

Logs:

```bash
journalctl -u skye-bench-evm.service -f
```

## 15. Troubleshooting

`WalletLoadError: no usable private keys found`

: Add dedicated private keys to `wallets.txt` and keep mode `0600`.

`expected exactly 0600`

: Run `chmod 600 config.toml wallets.txt proxies.txt`.

`chain id mismatch`

: The RPC endpoint and `network.chain_id` do not match.

`router identity call failed`

: The router address or ABI is wrong, or the router is not V2-compatible.

`configured factory address does not match router.factory()`

: Update `dex.factory_address` or verify the router address.

`insufficient funds`

: Lower the amount range, fund the wallet, or adjust `min_native_reserve`.

`gas ceiling exceeded`

: The configured gas caps are too low for current network conditions.

`receipt_timeout`

: The network/RPC did not return a terminal receipt in time. Do not reuse the
  wallet until the durable pending journal has reconciled.

## 16. Operational safety

For mainnet benchmarks:

1. Use only dedicated low-value wallets.
2. Keep a manifest of benchmark addresses, config, commit, and report.
3. Coordinate the test window with the RPC/DEX/operator when possible.
4. Do not use benchmark wallets for airdrops, quests, governance, or identity
   scoring.
5. Keep `runtime/pending_transactions.sqlite3` across restarts until all pending
   entries are reconciled.
