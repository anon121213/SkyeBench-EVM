# Contributing

Thanks for your interest in improving SkyeBench EVM. This is an infrastructure
benchmarking tool; contributions that make load testing more accurate, more
robust, or easier to run are very welcome.

> **Scope note.** SkyeBench EVM is for benchmarking infrastructure you are
> authorized to test. It is deliberately *not* a Sybil / airdrop-farming or
> anti-detection tool, and PRs adding per-wallet allocation tracking, detection
> evasion, or continuous unattended multi-wallet farming will be declined.

## Development setup

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e '.[dev,service,socks]'
```

## Before you open a PR

The CI runs exactly these checks — run them locally first:

```bash
ruff check .
ruff format --check .
mypy src
python -m unittest discover -s tests
```

- Keep `mypy` clean (the project is configured `strict = true`).
- Add or update tests for any behaviour change. Tests must be **hermetic** —
  they never read real `wallets.txt` / `config.toml`; use `tests/_fixtures.py`.
- Match the surrounding style: type hints, small focused functions, comments
  that explain *why* (a constraint) rather than *what*.

## Reporting bugs

Open an issue with the config that reproduces it (redact secrets), the chain id,
and the full traceback or report. On-chain repro tx hashes help a lot.
