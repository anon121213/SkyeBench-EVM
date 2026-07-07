from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from _fixtures import write_config

from skye_bench_evm.config import Config, ConfigError, SafetyConfig, native_amount_to_wei


class ConfigTests(unittest.TestCase):
    def _load(self, extra: str = "") -> Config:
        with tempfile.TemporaryDirectory() as temp_dir:
            return Config.from_file(write_config(Path(temp_dir), extra))

    def test_no_allowlist_switch_exists(self) -> None:
        cfg = self._load()
        self.assertFalse(hasattr(cfg.safety, "allow_mainnet"))
        self.assertFalse(hasattr(cfg.safety, "allowed_chain_ids"))

    def test_library_safety_default_is_dry_run(self) -> None:
        self.assertTrue(SafetyConfig().dry_run)

    def test_live_run_requires_bounded_swap_count(self) -> None:
        cfg = self._load()
        cfg.safety.dry_run = False
        cfg.load.max_total_swaps = 0
        with self.assertRaisesRegex(ConfigError, "max_total_swaps"):
            cfg.validate()

    def test_remote_plain_http_rpc_is_rejected(self) -> None:
        cfg = self._load()
        cfg.network.rpc_urls = ["http://rpc.example.test"]
        with self.assertRaisesRegex(ConfigError, "HTTPS"):
            cfg.validate()

    def test_rate_limited_base_rpc_is_dry_run_only(self) -> None:
        cfg = self._load()
        cfg.network.rpc_urls = ["https://mainnet.base.org"]
        cfg.safety.dry_run = False
        with self.assertRaisesRegex(ConfigError, "rate-limited public RPC"):
            cfg.validate()

    def test_config_file_permissions_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = write_config(Path(temp_dir))
            path.chmod(0o644)
            with self.assertRaisesRegex(ConfigError, "expected exactly 0600"):
                Config.from_file(path)

    def test_config_file_symlink_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            directory = Path(temp_dir)
            target = write_config(directory)
            link = directory / "linked-config.toml"
            link.symlink_to(target)
            with self.assertRaisesRegex(ConfigError, "symbolic link"):
                Config.from_file(link)

    def test_arbitrary_positive_chain_ids_validate(self) -> None:
        cfg = self._load()
        for chain_id in (1, 56, 8453, 42161, 999_999_999):
            with self.subTest(chain_id=chain_id):
                cfg.network.chain_id = chain_id
                cfg.validate()

    def test_invalid_environment_boolean_is_rejected(self) -> None:
        with patch.dict(os.environ, {"SKYE_SAFETY__DRY_RUN": "definitely"}, clear=False):
            with self.assertRaisesRegex(ConfigError, "invalid boolean"):
                self._load()

    def test_unknown_top_level_section_is_rejected(self) -> None:
        with self.assertRaisesRegex(ConfigError, "unknown config section"):
            self._load("\n[typo]\nvalue = 1\n")

    def test_receipt_poll_latency_must_be_positive(self) -> None:
        cfg = self._load()
        cfg.load.receipt_poll_latency_s = 0.0
        with self.assertRaisesRegex(ConfigError, "receipt_poll_latency_s"):
            cfg.validate()

    def test_fee_on_transfer_requires_explicit_fee(self) -> None:
        cfg = self._load()
        cfg.dex.supports_fee_on_transfer = True
        with self.assertRaisesRegex(ConfigError, "fee_on_transfer_bps"):
            cfg.validate()

        cfg.dex.fee_on_transfer_bps = 200
        cfg.validate()

    def test_transfer_fee_is_rejected_when_support_is_disabled(self) -> None:
        cfg = self._load()
        cfg.dex.fee_on_transfer_bps = 200
        with self.assertRaisesRegex(ConfigError, "must be 0"):
            cfg.validate()

    def test_nonfinite_float_from_env_is_rejected(self) -> None:
        with patch.dict(os.environ, {"SKYE_NETWORK__REQUEST_TIMEOUT_S": "nan"}, clear=False):
            with self.assertRaisesRegex(ConfigError, "finite number"):
                self._load()

    def test_infinite_float_is_rejected_by_validate(self) -> None:
        cfg = self._load()
        cfg.gas.max_fee_ceiling_gwei = float("inf")
        with self.assertRaisesRegex(ConfigError, "finite number"):
            cfg.validate()

    def test_nan_float_override_is_rejected_by_validate(self) -> None:
        cfg = self._load()
        cfg.behavior.max_delay_s = float("nan")
        with self.assertRaisesRegex(ConfigError, "finite number"):
            cfg.validate()

    def test_behavior_amounts_must_survive_wei_conversion(self) -> None:
        cfg = self._load()
        cfg.behavior.min_amount_native = 0.0000000000000000001
        cfg.behavior.max_amount_native = 0.0000000000000000002
        with self.assertRaisesRegex(ConfigError, "at least 1 wei"):
            cfg.validate()

    def test_native_amount_to_wei_uses_decimal_conversion(self) -> None:
        self.assertEqual(native_amount_to_wei(0.0005), 500_000_000_000_000)
        self.assertEqual(native_amount_to_wei(1.25), 1_250_000_000_000_000_000)


if __name__ == "__main__":
    unittest.main()
