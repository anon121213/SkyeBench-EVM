"""Load signing keys from a flat file.

File format (wallets.txt): one private key per line, ``0x``-prefixed or bare hex.
Blank lines and ``#`` comments are ignored. Keys are validated by deriving their
address via eth-account; a malformed key aborts startup rather than silently
shrinking the load fleet.

SECURITY: this file holds private keys. Use dedicated keys and never commit it.
The loader never logs key material — only derived addresses.
"""

from __future__ import annotations

from pathlib import Path

from eth_account import Account

from .logging_setup import get_logger, register_secret
from .models import Wallet
from .secure_files import SecureFileError, open_private_text

log = get_logger("wallets")


class WalletLoadError(RuntimeError):
    pass


def load_wallets(path: str | Path) -> list[Wallet]:
    p = Path(path)
    wallets: list[Wallet] = []
    seen: set[str] = set()

    # The same descriptor is opened, checked with fstat and read. O_NOFOLLOW
    # closes the symlink-swap race that exists with separate is_symlink/stat/open
    # calls; an attacker cannot replace the checked pathname before it is read.
    try:
        with open_private_text(p, "wallets file") as handle:
            for lineno, raw in enumerate(handle, start=1):
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue

                key = line if line.startswith("0x") else "0x" + line
                register_secret(key)
                register_secret(key.removeprefix("0x"))
                try:
                    acct = Account.from_key(key)
                except Exception as exc:  # eth-account raises ValueError (and subclasses)
                    raise WalletLoadError(
                        f"invalid private key on line {lineno}: {type(exc).__name__}"
                    ) from exc

                normalized_key = acct.key.hex().removeprefix("0x")
                register_secret(normalized_key)
                register_secret("0x" + normalized_key)
                addr = acct.address
                if addr in seen:
                    log.warning("duplicate wallet skipped: %s (line %d)", addr, lineno)
                    continue
                seen.add(addr)
                wallets.append(Wallet(index=len(wallets), signer=acct))
    except SecureFileError as exc:
        raise WalletLoadError(str(exc)) from exc

    if not wallets:
        raise WalletLoadError(f"no usable private keys found in {p}")

    log.info("loaded %d wallet(s) from %s", len(wallets), p)
    return wallets


__all__ = ["load_wallets", "WalletLoadError"]
