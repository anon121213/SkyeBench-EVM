# SkyeBench EVM

[![CI](https://github.com/anon121213/skye-bench-evm/actions/workflows/ci.yml/badge.svg)](https://github.com/anon121213/skye-bench-evm/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.11%2B-blue)
![License](https://img.shields.io/badge/license-MIT-green)
![Lint](https://img.shields.io/badge/lint-ruff-261230)
![Types](https://img.shields.io/badge/mypy-strict-blue)

**Async load-testing & benchmarking harness for EVM RPC nodes and
Uniswap-V2-compatible DEX routers.**

SkyeBench EVM spins up many independent virtual users that concurrently drive a
realistic DEX workload — `native → stablecoin → native` round trips through a V2
router — and measures how the **RPC node** and **router** behave under that load.
The deliverable of a run is a metrics report (submit/confirm latency
distributions, throughput, gas, and a failure taxonomy), not on-chain activity
for its own sake.

It is part of the **SkyeBench** family of benchmarking tools; this one targets
EVM chains.

## Intended use & guardrails

This is a benchmarking tool for infrastructure you are **authorized** to test —
your own nodes/routers, public testnets, local devnets. It is deliberately
**not** a Sybil / airdrop-farming tool and ships with no anti-detection features:

- **Network-neutral, verified.** No mainnet/testnet allowlist, but the live chain
  id must match the explicitly configured `[network].chain_id` (checked on every
  connection at startup), and `router.factory()` must match the configured
  factory — a guard against pointing at the wrong router.
- **`dry_run`** builds and signs transactions but **never broadcasts**, enforced
  at a single choke point so no code path can leak a live send.
- **Bounded by design.** Runs are time-boxed and/or capped by a global swap
  budget; the optional monitoring bot only triggers discrete, time-boxed runs.
- **Aggregate-only reporting.** Metrics are fleet-level (throughput, latency
  percentiles, error taxonomy) — no per-wallet tracking.

Use dedicated keys and only benchmark infrastructure you are authorized to test.

## Features

- **Async & isolated** — one `AsyncWeb3` connection per virtual user, so a slow
  or rate-limited endpoint for one user never stalls the others.
- **Concurrency-safe nonce management** — per-address local allocation behind a
  lock, seeded from chain and resynced on hard nonce errors.
- **Smart gas oracle** — EIP-1559 with legacy auto-downgrade, TTL-cached polls,
  configurable fee headroom + hard ceiling, and **OP-stack L1-fee awareness**
  (`getL1Fee`) so rollup costs are accounted for.
- **Fee budget & balance guard** — refuses to broadcast when the worst-case fee
  would breach the configured cap or drop the wallet below its reserve.
- **Durable pending-tx journal** — the deterministic tx hash is committed before
  broadcast; a crash or lost response is reconciled on restart (rebroadcast +
  receipt poll) instead of risking nonce reuse / double-spends.
- **Pre-flight revert gate** — optional `estimate_gas` simulation blocks a swap
  that would revert on-chain, saving gas.
- **Percentile metrics** — submit/confirm latency p50–p99 via a bounded
  reservoir (flat memory over arbitrarily long runs), throughput, gas, and a
  stable RPC/EVM error taxonomy.
- **Secret-safe** — private keys never logged; registered secrets are redacted
  from every log line (plain and JSON); secret files must be `0600`.
- **Config that fails fast** — typed TOML + `SKYE_*` env overrides with strict
  validation (rejects NaN/inf, bad addresses, inconsistent stop conditions).
- **Optional monitoring service** — Telegram control bot + Google Sheets export
  of aggregate reports, for running benchmarks on a server.

## Architecture

```
skye-bench-evm/
├── abis/uniswap_v2_router.json      # minimal V2 router ABI
├── config.example.toml              # copy → config.toml
├── wallets.example.txt              # copy → wallets.txt  (private keys, gitignored)
├── proxies.example.txt              # copy → proxies.txt  (optional, gitignored)
├── .env.example                     # optional SKYE_* env overrides
├── deploy/                          # optional systemd unit for the monitoring bot
└── src/skye_bench_evm/
    ├── __main__.py       # CLI: arg parsing, dotenv, overrides, asyncio.run
    ├── config.py         # typed dataclass config; TOML + env loader; validation
    ├── logging_setup.py  # human + JSON logging with secret redaction
    ├── secure_files.py   # refuse to read group/world-readable secret files
    ├── models.py         # dependency-free value objects (Wallet, FeeParams, TxResult…)
    ├── wallets.py        # load & validate private keys; derive addresses only
    ├── proxies.py        # round-robin egress-proxy pool (HTTP/SOCKS)
    ├── rpc.py            # AsyncWeb3 factory (proxy + POA middleware) + helpers
    ├── nonce.py          # async per-address nonce manager (concurrency-safe)
    ├── gas.py            # EIP-1559/legacy fee oracle + TTL cache + fee budget
    ├── errors.py         # RPC/EVM error-string → stable failure labels
    ├── pending_state.py  # durable pre-broadcast journal + crash reconciliation
    ├── dex_client.py     # forward swap + ERC-20 approve + reverse swap
    ├── metrics.py        # latency percentiles, throughput, taxonomy, report
    ├── user_simulator.py # VirtualUser behaviour loop + global SwapBudget
    └── orchestrator.py   # assembles users, verifies endpoints, ramps, drives, reports
```

### Data flow of one round trip

```
VirtualUser.run()  (sequential round trips per wallet)
  ├─ GasOracle.get_fee_params()      → cached EIP-1559 / legacy fees (+ headroom)
  ├─ NonceManager.reserve(address)   → next nonce (per-address lock)
  ├─ swap_native_for_stable()
  │     ├─ getAmountsOut() → quote → amountOutMin (slippage-adjusted)
  │     ├─ (optional) estimate_gas() → skip if it would revert
  │     ├─ fee/balance cap check + journal the tx hash
  │     └─ send_raw_transaction()    → measure submit latency, await receipt
  ├─ think-time ∈ [min_delay, max_delay]
  ├─ approve() when allowance is insufficient
  └─ swap_stable_for_native()        → return the received stablecoin to native
```

Round trips are **sequential per wallet** so token balance and allowance reads
cannot race. Wallets are deduplicated at load, so exactly one user drives each
address; users on the same endpoint share a gas oracle (and its fee cache).

## Install

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e .                     # core
pip install -e '.[socks]'            # + SOCKS proxy support
pip install -e '.[service]'          # + Telegram bot & Google Sheets export
```

Python ≥ 3.11 is required (uses stdlib `tomllib`).

## Configure

```bash
cp config.example.toml config.toml
cp wallets.example.txt  wallets.txt   # fill with dedicated keys, chmod 600
cp proxies.example.txt  proxies.txt   # optional
```

At minimum set `[network].rpc_urls` / `chain_id` and the `[dex]`
`router_address`, `factory_address`, and `stablecoin_address` for your target
network. Secrets and URLs can also be supplied via environment as
`SKYE_<SECTION>__<FIELD>` (see `.env.example`).

## Run

```bash
# validate wiring without spending funds
python -m skye_bench_evm --config config.toml --dry-run

# a real 5-minute run with 25 users, writing a JSON report
python -m skye_bench_evm --config config.toml --users 25 --duration 300 \
    --report-out run.report.json
```

If installed, the console script `skye-bench-evm` is equivalent. CLI overrides:
`--users`, `--duration`, `--max-swaps`, `--dry-run`, `--log-level`,
`--json-logs`, `--report-out`, `--env`.

### Exit codes

| code | meaning |
|------|---------|
| 0 | completed (Ctrl-C also ends here: the run drains gracefully and reports) |
| 1 | config / safety-guard / fatal error |
| 2 | swaps attempted but the node accepted none (every attempt failed at submit) |
| 130 | interrupted before graceful drain (platforms without signal-handler support) |

## Example report

```
==================== LOAD TEST REPORT ====================
 duration            : 120.34 s
 transaction attempts: 1842
 confirmed (status=1): 1791
 reverted  (status=0): 12
 submit failures     : 39
 throughput (submit) : 15.31 tx/s
 throughput (mined)  : 14.88 tx/s
 submit latency (ms)  : p50=88.1 p90=142.7 p95=190.3 p99=402.5 max=1130.0
 confirm latency (ms) : p50=2015.4 p90=6033.9 p95=8110.2 p99=12044.1 max=18300.0
 error breakdown:
       21  rate limited
       12  execution reverted
        6  timeout
==========================================================
```

The full report is also emitted as JSON on stdout (and to `--report-out`).

## Monitoring service (optional)

For running benchmarks on a server, an optional service layer wraps the same
harness — it adds no new capability, only remote control and result collection:

- **Telegram bot** (`skye_bench_evm.tg_bot`) — an authorized operator issues
  `/run_benchmark [seconds]` for one *time-boxed* run (the configured
  `max_total_swaps` cap still applies) and receives the aggregate report;
  `/status` shows live RPC latency and run progress; `/stop` drains early.
  Commands are restricted to `telegram.admin_ids`.
- **Google Sheets export** — appends one row of *aggregate* metrics per run, for
  comparing node/config setups over time. No per-wallet data is written.

```bash
pip install -e '.[service]'
python -m skye_bench_evm.tg_bot --config config.toml
```

See [`deploy/`](deploy/) for a systemd unit and server-hardening notes.

## Development

```bash
pip install -e '.[dev,service,socks]'
ruff check . && ruff format --check .
mypy src
python -m unittest discover -s tests
```

CI runs the same checks on every push and pull request. See
[CONTRIBUTING.md](CONTRIBUTING.md).

## License

[MIT](LICENSE).
