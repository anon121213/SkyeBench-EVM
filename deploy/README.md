# Server deployment

The monitoring bot (`skye_bench_evm.tg_bot`) is a long-lived service that
triggers **time-boxed** benchmark runs on demand and posts their aggregate
report to Telegram. It runs under systemd and is updated by the
`.github/workflows/deploy.yml` pipeline on every push to `main`.

## One-time server setup (Ubuntu)

```bash
# 1. Code + virtualenv under a dedicated user.
sudo useradd --system --create-home --home-dir /opt/skye-bench-evm evm
sudo -u evm git clone <your-repo-url> /opt/skye-bench-evm
cd /opt/skye-bench-evm
sudo -u evm python3.12 -m venv .venv
sudo -u evm ./.venv/bin/pip install --require-hashes -r requirements.lock
sudo -u evm ./.venv/bin/pip install --no-deps --no-build-isolation -e .

# 2. Runtime files (never committed): fill these in on the server.
sudo -u evm cp config.example.toml config.toml        # set [network]/[dex] + enable [telegram]
# Provision newly generated dedicated low-value keys; wallets.example.txt is
# public and is only for local development chains.
sudo -u evm install -m 600 /secure/provisioning/path/wallets.txt wallets.txt
#   Put the Google service-account JSON at the project root if using Sheets:
#   /opt/skye-bench-evm/service_account.json  (chmod 600, owned by evm)
#   Secrets are best set as SKYE_* in /opt/skye-bench-evm/.env, e.g.:
#     SKYE_TELEGRAM__BOT_TOKEN=123456:ABC...
#     SKYE_TELEGRAM__ADMIN_IDS=11111111
sudo -u evm chmod 600 wallets.txt config.toml
test "$(stat -c '%a' wallets.txt)" = 600
sudo -u evm install -d -m 700 runtime
sudo -u evm chmod 600 config.toml .env service_account.json 2>/dev/null || true

# 3. systemd unit.
sudo cp deploy/skye-bench-evm.service /etc/systemd/system/skye-bench-evm.service
sudo systemctl daemon-reload
sudo systemctl enable --now skye-bench-evm.service
sudo systemctl status skye-bench-evm.service
```

## Let the service owner deploy and control the unit

The SSH key used by GitHub must authenticate directly as the dedicated `evm`
user. The pipeline refuses any other login user, stops the service before
mutating code or the virtualenv, and rolls back to the prior commit if install
or startup fails. Grant only start/stop:

```bash
# /etc/sudoers.d/evm-deploy   (edit with: sudo visudo -f /etc/sudoers.d/evm-deploy)
evm ALL=(root) NOPASSWD: /usr/bin/systemctl start skye-bench-evm.service, /usr/bin/systemctl stop skye-bench-evm.service
```

Set `SSH_USER=evm`. Group membership is deliberately insufficient: private
runtime files are mode 0600 and must be owned by the service account.

## GitHub repository secrets

| secret | purpose |
|--------|---------|
| `SSH_HOST` | server hostname / IP |
| `SSH_USER` | must be `evm`, the owner of `DEPLOY_PATH` and private files |
| `SSH_KEY` | private key authorized on the server |
| `SSH_PORT` | optional; defaults to 22 |
| `DEPLOY_PATH` | e.g. `/opt/skye-bench-evm` |
| `DEPLOY_TG_TOKEN` | bot token used only for deploy notifications |
| `DEPLOY_TG_CHAT_ID` | chat id to notify on deploy success/failure |

## Notes

- The service performs discrete, operator-triggered runs; it does not run the
  benchmark continuously. Each `/run_benchmark` is capped by
  `telegram.max_run_duration_s`.
- Runtime dependencies are installed exclusively from `requirements.lock` with
  exact versions and SHA-256 hashes. `requirements-dev.lock` is the corresponding
  CI/development graph. Regenerate them intentionally with `pip-compile` after
  dependency updates; deploy never runs `pip install --upgrade`.
- The pending-transaction SQLite journal lives under `runtime/` (mode 0700).
  It must survive service restarts and deploys; never delete it while a wallet
  may have an unresolved transaction.
- The pipeline resets to the exact tested `GITHUB_SHA` and discards tracked local
  edits under `DEPLOY_PATH`. Keep server-only files (`config.toml`, `wallets.txt`,
  `service_account.json`, `.env`) gitignored — they are, by default — so they
  survive deploys.
- Watch logs with `journalctl -u skye-bench-evm.service -f`.
