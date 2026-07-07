from __future__ import annotations

import logging
import tempfile
import unittest
from pathlib import Path

from _fixtures import TEST_PRIVATE_KEY, write_wallets
from eth_account.signers.local import LocalAccount

from skye_bench_evm import tg_bot
from skye_bench_evm.logging_setup import (
    JsonFormatter,
    SecretSafeFormatter,
    redact_secrets,
    register_secret,
)
from skye_bench_evm.proxies import load_proxies
from skye_bench_evm.wallets import WalletLoadError, load_wallets


class SecretHandlingTests(unittest.TestCase):
    def test_wallet_keeps_only_local_account_signer(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            wallet = load_wallets(write_wallets(Path(temp_dir)))[0]

        self.assertIsInstance(wallet.signer, LocalAccount)
        self.assertFalse(hasattr(wallet, "private_key"))
        self.assertNotIn(wallet.signer.key.hex(), repr(wallet))
        self.assertNotIn(TEST_PRIVATE_KEY.removeprefix("0x"), repr(wallet))

    def test_wallet_file_permissions_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = write_wallets(Path(temp_dir))
            path.chmod(0o640)
            with self.assertRaisesRegex(WalletLoadError, "expected exactly 0600"):
                load_wallets(path)

    def test_wallet_file_symlink_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            directory = Path(temp_dir)
            target = write_wallets(directory)
            link = directory / "linked-wallets.txt"
            link.symlink_to(target)
            with self.assertRaisesRegex(WalletLoadError, "symbolic link"):
                load_wallets(link)

    def test_registered_secret_is_removed_from_plain_and_json_logs(self) -> None:
        secret = "0x" + "9a" * 32
        register_secret(secret)
        record = logging.LogRecord(
            "security-test",
            logging.ERROR,
            __file__,
            1,
            "accidental secret=%s",
            (secret,),
            None,
        )

        plain = SecretSafeFormatter("%(message)s").format(record)
        structured = JsonFormatter().format(record)
        self.assertNotIn(secret, plain)
        self.assertNotIn(secret, structured)
        self.assertIn("[REDACTED]", plain)
        self.assertIn("[REDACTED]", structured)

    def test_telegram_helpers_redact_before_markdown_escaping(self) -> None:
        secret = "telegram-secret-123456"
        register_secret(secret)

        self.assertNotIn(secret, tg_bot._md_escape(f"error: {secret}"))
        self.assertNotIn(secret, tg_bot._code_block(f"error: {secret}"))
        self.assertEqual(redact_secrets(secret), "[REDACTED]")

    def test_proxy_password_is_redacted_even_without_full_url(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir, "proxies.txt")
            password = "proxy-password-12345"
            path.write_text(f"http://user:{password}@127.0.0.1:8080\n", encoding="utf-8")
            path.chmod(0o600)
            load_proxies(path)

        self.assertEqual(redact_secrets(password), "[REDACTED]")


class TelegramSendTests(unittest.IsolatedAsyncioTestCase):
    async def test_safe_send_never_transmits_registered_secret(self) -> None:
        secret = "private-material-abcdef"
        register_secret(secret)

        class Bot:
            sent = ""

            async def send_message(self, chat_id: int, text: str) -> None:
                self.sent = text

        bot = Bot()
        await tg_bot._safe_send(bot, 1, f"failure: {secret}")
        self.assertNotIn(secret, bot.sent)
        self.assertIn("[REDACTED]", bot.sent)


if __name__ == "__main__":
    unittest.main()
