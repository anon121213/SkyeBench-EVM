"""Typed configuration model plus a TOML + environment loader.

Config precedence (highest wins):
    1. Environment variables (SKYE_* overrides, useful for secrets/CI)
    2. Values in the TOML file
    3. Dataclass defaults

The loader validates aggressively and fails fast: a load test that silently runs
with the wrong slippage or gas ceiling is a footgun.
"""

from __future__ import annotations

import math
import os
import tomllib
from dataclasses import dataclass, field, fields
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from web3 import Web3

from .secure_files import SecureFileError, open_private_binary, open_private_text


class ConfigError(ValueError):
    """Raised for any invalid or internally inconsistent configuration."""


_WEI_PER_NATIVE = Decimal(10) ** 18


@dataclass(slots=True)
class NetworkConfig:
    # One or more RPC endpoints. Requests are spread across them round-robin so a
    # single node/provider is not the sole bottleneck of the benchmark.
    rpc_urls: list[str] = field(default_factory=list)
    # Expected chain id. Validated against the live node at startup.
    chain_id: int = 0
    # Inject POA extra-data middleware (needed on most L2 / sidechain testnets).
    poa: bool = True
    request_timeout_s: float = 30.0


_NON_PRODUCTION_RPC_HOSTS = {
    "mainnet.base.org",
    "mainnet-preconf.base.org",
    "sepolia.base.org",
    "sepolia-preconf.base.org",
}


@dataclass(slots=True)
class DexConfig:
    router_address: str = ""
    # Expected factory returned by router.factory(). Configuration-controlled so
    # the executor remains network-neutral while rejecting a substituted router.
    factory_address: str = ""
    stablecoin_address: str = ""
    # WETH/wrapped-native address. If empty it is read from router.WETH() at startup.
    wrapped_native_address: str = ""
    # Allowed slippage in basis points (100 bps = 1%).
    slippage_bps: int = 50
    # Swap deadline offset from submission time, seconds.
    deadline_s: int = 300
    # Use the fee-on-transfer-safe swap variant (needed for some test tokens).
    supports_fee_on_transfer: bool = False
    # Maximum expected fee charged on one transfer of the routed token. Required
    # when the supporting swap variant is enabled so amountOutMin is not built
    # from an impossible, pre-tax quote.
    fee_on_transfer_bps: int = 0


@dataclass(slots=True)
class LoadConfig:
    # Number of concurrent virtual users, capped at the number of wallets.
    concurrent_users: int = 10
    # Kept for config compatibility; must stay false for balance-based round trips.
    reuse_wallets: bool = False
    # Linearly stagger user start over this window to avoid a thundering herd.
    ramp_up_s: float = 5.0
    # Stop conditions (whichever is hit first). 0 disables that condition.
    duration_s: float = 120.0
    # Cap on initiated round trips (forward swaps). One round trip can add up to
    # three more transactions on-chain: allowance reset, approve, reverse swap.
    max_total_swaps: int = 0
    # Retained for backward-compatible config parsing. Round trips are sequential.
    max_inflight_per_user: int = 4
    # Round trips require receipts so the received token amount is known.
    await_receipts: bool = True
    receipt_timeout_s: float = 120.0
    # How often to poll for a pending receipt. web3's default (0.1s) floods the
    # node with eth_getTransactionReceipt calls; keep this near the block time.
    receipt_poll_latency_s: float = 2.0
    # Hard deadline for the final stablecoin recovery loop. This stays below the
    # service's graceful-drain budget, leaving time to close clients and report.
    final_recovery_timeout_s: float = 900.0


@dataclass(slots=True)
class BehaviorConfig:
    # Inter-transaction think time is drawn uniformly from [min, max] seconds.
    min_delay_s: float = 0.5
    max_delay_s: float = 3.0
    # Swap value is drawn uniformly from [min, max] native tokens (e.g. test ETH).
    min_amount_native: float = 0.0005
    max_amount_native: float = 0.002
    # Base RNG seed; each user derives seed = base_seed + wallet_index.
    base_seed: int = 1337


@dataclass(slots=True)
class GasConfig:
    # "eip1559" or "legacy". EIP-1559 is auto-downgraded to legacy if the target
    # chain does not expose a base fee.
    strategy: str = "eip1559"
    # Headroom multiplier applied to the resolved fee ceiling so transactions do
    # not get stuck when the base fee rises mid-test.
    fee_multiplier: float = 1.25
    # Priority fee floor (gwei) for EIP-1559 chains that report 0 priority fee.
    min_priority_fee_gwei: float = 1.5
    # Cache freshly polled network fees for this long to avoid an RPC round-trip
    # per transaction. 0 forces a fresh poll every time.
    refresh_interval_s: float = 3.0
    # Hard ceiling; if the resolved max fee exceeds this, the swap is skipped.
    max_fee_ceiling_gwei: float = 500.0
    # Fixed gas limit for the swap (v2 ETH->token swap fits comfortably here).
    # If estimate_gas is true this is used only as a fallback.
    gas_limit: int = 250_000
    estimate_gas: bool = False
    # Hard upper bound for execution gas plus any configured rollup L1 data fee.
    max_total_fee_native: float = 0.01
    # Aggregate fee budget for one process run. Reservations are pessimistic
    # until a terminal receipt provides the actual execution/L1 fee.
    max_run_fee_native: float = 1.0
    # Native balance that must remain after value + the worst-case transaction fee.
    min_native_reserve: float = 0.001
    # Optional OP-stack GasPriceOracle exposing getL1Fee(bytes). Leave empty on L1.
    l1_fee_oracle_address: str = ""


@dataclass(slots=True)
class FilesConfig:
    wallets_path: str = "wallets.txt"
    proxies_path: str = "proxies.txt"
    abi_path: str = "abis/uniswap_v2_router.json"
    pending_state_path: str = "runtime/pending_transactions.sqlite3"


@dataclass(slots=True)
class SafetyConfig:
    # Build and sign transactions but never broadcast them.
    dry_run: bool = True


@dataclass(slots=True)
class LoggingConfig:
    level: str = "INFO"
    # Emit a metrics snapshot to the log every N seconds (0 disables).
    progress_interval_s: float = 10.0
    json: bool = False


@dataclass(slots=True)
class TelegramConfig:
    """Optional notification/control bot for the benchmark harness.

    Exposes only bounded, benchmark-oriented controls: trigger a *time-boxed*
    run and read its aggregate report, or poll live RPC latency and run status.
    Disabled unless explicitly enabled with a token and at least one admin id.
    """

    enabled: bool = False
    # BotFather token. Prefer supplying this via SKYE_TELEGRAM__BOT_TOKEN in the
    # environment (or an EnvironmentFile) over committing it to config.toml.
    bot_token: str = ""
    # Numeric Telegram user ids allowed to issue commands. Empty = deny everyone
    # (the bot fails closed).
    admin_ids: list[int] = field(default_factory=list)
    # Default duration (seconds) for /run_benchmark when the command omits one,
    # and a hard ceiling so a single command can only start a bounded run.
    default_run_duration_s: float = 120.0
    max_run_duration_s: float = 1800.0


@dataclass(slots=True)
class SheetsConfig:
    """Optional export of each finished run's *aggregate* report to Google Sheets.

    One row per run (throughput, latency percentiles, error taxonomy) so results
    from different node/config setups can be compared over time. No per-wallet
    data is exported. Requires the optional 'sheets' extra.
    """

    enabled: bool = False
    # Service-account JSON (from the project root by default) with edit access to
    # the target spreadsheet.
    service_account_path: str = "service_account.json"
    # Spreadsheet key (the long id from its URL) and the worksheet/tab to append to.
    spreadsheet_id: str = ""
    worksheet_name: str = "benchmarks"


@dataclass(slots=True)
class Config:
    network: NetworkConfig = field(default_factory=NetworkConfig)
    dex: DexConfig = field(default_factory=DexConfig)
    load: LoadConfig = field(default_factory=LoadConfig)
    behavior: BehaviorConfig = field(default_factory=BehaviorConfig)
    gas: GasConfig = field(default_factory=GasConfig)
    files: FilesConfig = field(default_factory=FilesConfig)
    safety: SafetyConfig = field(default_factory=SafetyConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    telegram: TelegramConfig = field(default_factory=TelegramConfig)
    sheets: SheetsConfig = field(default_factory=SheetsConfig)

    # ---- construction -------------------------------------------------------

    @classmethod
    def from_file(cls, path: str | os.PathLike[str]) -> "Config":
        """Load, merge (TOML < env), validate and return a Config.

        Named ``from_file`` (not ``load``) deliberately: the dataclass has a
        ``load`` field, and under ``slots=True`` that field's descriptor would
        shadow a same-named classmethod.
        """
        raw = _read_toml(Path(path))
        _apply_env_overrides(raw)
        cfg = _build(cls, raw)
        _register_config_secrets(cfg)
        cfg.validate()
        return cfg

    # ---- validation ---------------------------------------------------------

    def validate(self) -> None:
        # NaN/inf slip through float() and would silently poison every downstream
        # comparison (a ceiling of inf never trips, a delay of nan breaks sleeps);
        # reject them up front across every float field, including CLI overrides.
        _reject_nonfinite_floats(self)

        network = self.network
        dex = self.dex
        load = self.load
        behavior = self.behavior
        gas = self.gas

        if not network.rpc_urls:
            raise ConfigError("network.rpc_urls must contain at least one endpoint")
        for rpc_url in network.rpc_urls:
            parsed = urlsplit(rpc_url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise ConfigError(f"network.rpc_urls contains an invalid HTTP(S) URL: {rpc_url!r}")
            if parsed.scheme == "http" and parsed.hostname not in {
                "localhost",
                "127.0.0.1",
                "::1",
            }:
                raise ConfigError("remote network.rpc_urls must use HTTPS")
            if (
                not self.safety.dry_run
                and (parsed.hostname or "").lower() in _NON_PRODUCTION_RPC_HOSTS
            ):
                raise ConfigError(
                    f"live runs cannot use rate-limited public RPC host {parsed.hostname}; "
                    "configure a dedicated provider or your own node"
                )
        if network.chain_id <= 0:
            raise ConfigError("network.chain_id must be a positive integer")
        if network.request_timeout_s <= 0:
            raise ConfigError("network.request_timeout_s must be > 0")

        if not dex.router_address:
            raise ConfigError("dex.router_address is required")
        if not dex.factory_address:
            raise ConfigError("dex.factory_address is required")
        if not dex.stablecoin_address:
            raise ConfigError("dex.stablecoin_address is required")
        for name, address in (
            ("router_address", dex.router_address),
            ("factory_address", dex.factory_address),
            ("stablecoin_address", dex.stablecoin_address),
            ("wrapped_native_address", dex.wrapped_native_address),
        ):
            if address and not Web3.is_address(address):
                raise ConfigError(f"dex.{name} is not a valid EVM address")
        if (
            len(
                {
                    dex.router_address.lower(),
                    dex.factory_address.lower(),
                    dex.stablecoin_address.lower(),
                }
            )
            != 3
        ):
            raise ConfigError("dex router, factory and stablecoin addresses must differ")
        if not (0 <= dex.slippage_bps < 10_000):
            raise ConfigError("dex.slippage_bps must be within [0, 9999]")
        if dex.deadline_s <= 0:
            raise ConfigError("dex.deadline_s must be > 0")
        if not (0 <= dex.fee_on_transfer_bps < 10_000):
            raise ConfigError("dex.fee_on_transfer_bps must be within [0, 9999]")
        if dex.supports_fee_on_transfer and dex.fee_on_transfer_bps <= 0:
            raise ConfigError(
                "dex.supports_fee_on_transfer requires a positive dex.fee_on_transfer_bps"
            )
        if not dex.supports_fee_on_transfer and dex.fee_on_transfer_bps:
            raise ConfigError(
                "dex.fee_on_transfer_bps must be 0 when supports_fee_on_transfer is false"
            )

        if load.concurrent_users <= 0:
            raise ConfigError("load.concurrent_users must be > 0")
        if load.reuse_wallets:
            raise ConfigError("load.reuse_wallets must be false for balance-based round trips")
        if load.duration_s < 0:
            raise ConfigError("load.duration_s must be >= 0")
        if load.max_total_swaps < 0:
            raise ConfigError("load.max_total_swaps must be >= 0")
        if not self.safety.dry_run and load.max_total_swaps <= 0:
            raise ConfigError(
                "live runs require a positive load.max_total_swaps financial safety cap"
            )
        if load.duration_s <= 0 and load.max_total_swaps <= 0:
            raise ConfigError(
                "at least one stop condition is required: load.duration_s or load.max_total_swaps"
            )
        if load.max_inflight_per_user <= 0:
            raise ConfigError("load.max_inflight_per_user must be > 0")
        if not load.await_receipts and not self.safety.dry_run:
            raise ConfigError("load.await_receipts must be true for stablecoin recovery")
        if load.ramp_up_s < 0:
            raise ConfigError("load.ramp_up_s must be >= 0")
        if load.receipt_timeout_s <= 0:
            raise ConfigError("load.receipt_timeout_s must be > 0")
        if load.receipt_poll_latency_s <= 0:
            raise ConfigError("load.receipt_poll_latency_s must be > 0")
        if load.final_recovery_timeout_s <= 0:
            raise ConfigError("load.final_recovery_timeout_s must be > 0")

        if behavior.min_delay_s < 0 or behavior.max_delay_s < behavior.min_delay_s:
            raise ConfigError("behavior delays must satisfy 0 <= min_delay <= max_delay")
        if (
            behavior.min_amount_native <= 0
            or behavior.max_amount_native < behavior.min_amount_native
        ):
            raise ConfigError("behavior amounts must satisfy 0 < min_amount <= max_amount")
        min_amount_wei = native_amount_to_wei(
            behavior.min_amount_native,
            field_name="behavior.min_amount_native",
        )
        max_amount_wei = native_amount_to_wei(
            behavior.max_amount_native,
            field_name="behavior.max_amount_native",
        )
        if min_amount_wei <= 0:
            raise ConfigError("behavior.min_amount_native must be at least 1 wei")
        if max_amount_wei < min_amount_wei:
            raise ConfigError(
                "behavior amounts round to an invalid wei range; "
                "increase behavior.max_amount_native"
            )

        if gas.strategy not in ("eip1559", "legacy"):
            raise ConfigError("gas.strategy must be 'eip1559' or 'legacy'")
        if gas.fee_multiplier < 1.0:
            raise ConfigError("gas.fee_multiplier must be >= 1.0")
        if gas.min_priority_fee_gwei < 0:
            raise ConfigError("gas.min_priority_fee_gwei must be >= 0")
        if gas.refresh_interval_s < 0:
            raise ConfigError("gas.refresh_interval_s must be >= 0")
        if gas.gas_limit <= 21_000:
            raise ConfigError("gas.gas_limit must be > 21000 for a contract call")
        if gas.max_fee_ceiling_gwei <= 0:
            raise ConfigError("gas.max_fee_ceiling_gwei must be > 0")
        if gas.max_total_fee_native <= 0:
            raise ConfigError("gas.max_total_fee_native must be > 0")
        if gas.max_run_fee_native < gas.max_total_fee_native:
            raise ConfigError("gas.max_run_fee_native must be >= max_total_fee_native")
        if gas.min_native_reserve < 0:
            raise ConfigError("gas.min_native_reserve must be >= 0")
        if gas.l1_fee_oracle_address and not Web3.is_address(gas.l1_fee_oracle_address):
            raise ConfigError("gas.l1_fee_oracle_address is not a valid EVM address")
        if self.logging.progress_interval_s < 0:
            raise ConfigError("logging.progress_interval_s must be >= 0")
        if self.logging.level.upper() not in {
            "CRITICAL",
            "ERROR",
            "WARNING",
            "INFO",
            "DEBUG",
        }:
            raise ConfigError("logging.level is not a supported log level")

        telegram = self.telegram
        if telegram.enabled:
            if not telegram.bot_token:
                raise ConfigError(
                    "telegram.enabled requires telegram.bot_token "
                    "(set it or supply SKYE_TELEGRAM__BOT_TOKEN)"
                )
            if not telegram.admin_ids:
                raise ConfigError("telegram.enabled requires at least one id in telegram.admin_ids")
        if any(admin_id <= 0 for admin_id in telegram.admin_ids):
            raise ConfigError("telegram.admin_ids must contain positive integer user ids")
        if telegram.default_run_duration_s <= 0:
            raise ConfigError("telegram.default_run_duration_s must be > 0")
        if telegram.max_run_duration_s < telegram.default_run_duration_s:
            raise ConfigError(
                "telegram.max_run_duration_s must be >= telegram.default_run_duration_s"
            )

        sheets = self.sheets
        if sheets.enabled:
            if not sheets.spreadsheet_id:
                raise ConfigError("sheets.enabled requires sheets.spreadsheet_id")
            if not sheets.service_account_path:
                raise ConfigError("sheets.enabled requires sheets.service_account_path")
        if not sheets.worksheet_name:
            raise ConfigError("sheets.worksheet_name must not be empty")
        if not self.files.pending_state_path:
            raise ConfigError("files.pending_state_path must not be empty")


# ----------------------------------------------------------------------------- helpers


def _reject_nonfinite_floats(config: "Config") -> None:
    """Raise ConfigError if any float field is NaN or +/-inf."""
    for section in fields(config):
        obj = getattr(config, section.name)
        for f in fields(obj):
            value = getattr(obj, f.name)
            # bool is an int subclass, not float, so flags are unaffected.
            if isinstance(value, float) and not math.isfinite(value):
                raise ConfigError(f"{section.name}.{f.name} must be a finite number (got {value})")


def native_amount_to_wei(amount: float, *, field_name: str = "native amount") -> int:
    """Convert a native-token decimal amount to wei without binary-float drift."""
    try:
        decimal = Decimal(str(amount))
    except (InvalidOperation, ValueError) as exc:
        raise ConfigError(f"{field_name} is not a valid decimal amount: {amount!r}") from exc
    if not decimal.is_finite():
        raise ConfigError(f"{field_name} must be a finite number (got {amount!r})")
    return int(decimal * _WEI_PER_NATIVE)


def maybe_load_dotenv(path: str) -> None:
    """Load SKYE_* overrides from a dotenv file if both the file and the optional
    python-dotenv dependency are present; a missing file or package is not an error."""
    try:
        from dotenv import load_dotenv
    except ImportError:
        from .logging_setup import get_logger

        get_logger("config").debug("python-dotenv not installed; skipping %s", path)
        return
    try:
        with open_private_text(path, "dotenv file") as handle:
            load_dotenv(stream=handle, override=False)
    except FileNotFoundError:
        return
    except SecureFileError as exc:
        raise ConfigError(str(exc)) from exc


def _register_config_secrets(cfg: Config) -> None:
    """Register credentials before validation errors can reach a logger."""
    from .logging_setup import register_secret

    register_secret(cfg.telegram.bot_token)
    for url in cfg.network.rpc_urls:
        _register_url_secrets(url, register_secret)


def _register_url_secrets(url: str, register: Callable[[str], None]) -> None:
    """Register both the complete URL and credential-bearing components.

    Network libraries often normalize a URL before putting it in an exception.
    Registering only the original string would miss a standalone password,
    path API key, or query value in that normalized representation.
    """
    parsed = urlsplit(url)
    sensitive = bool(
        parsed.username or parsed.password or parsed.path not in ("", "/") or parsed.query
    )
    if sensitive:
        register(url)
    register(parsed.username or "")
    register(parsed.password or "")
    for segment in parsed.path.split("/"):
        register(segment)
    for item in parsed.query.split("&"):
        if not item:
            continue
        key, separator, value = item.partition("=")
        register(value if separator else key)


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        with open_private_binary(path, "config file") as fh:
            return tomllib.load(fh)
    except FileNotFoundError as exc:
        raise ConfigError(f"config file not found: {path}") from exc
    except SecureFileError as exc:
        raise ConfigError(str(exc)) from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {path}: {exc}") from exc


# Environment overrides use the shape SKYE_<SECTION>__<FIELD>. Lists are comma
# separated; booleans accept 1/0/true/false/yes/no.
_ENV_PREFIX = "SKYE_"


def _apply_env_overrides(raw: dict[str, Any]) -> None:
    for env_key, value in os.environ.items():
        if not env_key.startswith(_ENV_PREFIX):
            continue
        body = env_key[len(_ENV_PREFIX) :].lower()
        if "__" not in body:
            continue
        section, _, fieldname = body.partition("__")
        raw.setdefault(section, {})
        if isinstance(raw[section], dict):
            raw[section][fieldname] = value


def _build(cls: type[Config], raw: dict[str, Any]) -> Config:
    """Instantiate the nested dataclass tree, coercing scalar types."""
    valid_sections = {f.name for f in fields(cls)}
    unknown_sections = set(raw) - valid_sections
    if unknown_sections:
        names = ", ".join(sorted(unknown_sections))
        raise ConfigError(f"unknown config section(s): {names}")

    sections: dict[str, Any] = {}
    for f in fields(cls):
        section_cls = f.type if isinstance(f.type, type) else None
        # Resolve the concrete dataclass for this section.
        section_cls = {
            "network": NetworkConfig,
            "dex": DexConfig,
            "load": LoadConfig,
            "behavior": BehaviorConfig,
            "gas": GasConfig,
            "files": FilesConfig,
            "safety": SafetyConfig,
            "logging": LoggingConfig,
            "telegram": TelegramConfig,
            "sheets": SheetsConfig,
        }[f.name]
        provided = raw.get(f.name, {})
        if not isinstance(provided, dict):
            raise ConfigError(f"config section [{f.name}] must be a table")
        sections[f.name] = _build_section(section_cls, provided, f.name)
    return cls(**sections)


def _build_section(section_cls: type, provided: dict[str, Any], section_name: str) -> Any:
    kwargs: dict[str, Any] = {}
    valid = {sf.name: sf for sf in fields(section_cls)}
    for key, value in provided.items():
        if key not in valid:
            raise ConfigError(f"unknown key '{key}' in section [{section_name}]")
        kwargs[key] = _coerce(valid[key], value, f"{section_name}.{key}")
    return section_cls(**kwargs)


def _coerce(sf: Any, value: Any, dotted: str) -> Any:
    """Coerce a raw (possibly string, from env) value to the field's declared type."""
    target = sf.type
    origin = getattr(target, "__origin__", None)

    # list[...] fields
    if target in ("list[str]", "list[int]") or origin is list or target is list:
        items = value if isinstance(value, list) else _split_csv(value)
        # Integer lists are currently used for Telegram administrator ids.
        if target == "list[int]":
            return [int(str(x).strip()) for x in items]
        return [str(x).strip() for x in items]

    if target in (bool, "bool"):
        return _to_bool(value)
    if target in (int, "int"):
        return int(str(value).strip())
    if target in (float, "float"):
        result = float(str(value).strip())
        if not math.isfinite(result):
            raise ConfigError(f"{dotted} must be a finite number (got {value!r})")
        return result
    if target in (str, "str"):
        return str(value)
    return value


def _split_csv(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        return [str(x) for x in value]
    return [part.strip() for part in str(value).split(",") if part.strip()]


def _to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in ("1", "true", "yes", "y", "on"):
        return True
    if normalized in ("0", "false", "no", "n", "off"):
        return False
    raise ConfigError(f"invalid boolean value: {value!r}")


__all__ = [
    "Config",
    "ConfigError",
    "maybe_load_dotenv",
    "native_amount_to_wei",
    "NetworkConfig",
    "DexConfig",
    "LoadConfig",
    "BehaviorConfig",
    "GasConfig",
    "FilesConfig",
    "SafetyConfig",
    "LoggingConfig",
    "TelegramConfig",
    "SheetsConfig",
]
