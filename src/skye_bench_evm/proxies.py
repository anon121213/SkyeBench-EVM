"""Egress-proxy pool.

Purpose in this tool: spread the load generator's RPC traffic across multiple
source IPs so a single client IP does not hit a provider's per-IP rate limit
before the target throughput is reached. This is about *distributing generated
load*, not about disguising the origin of individual transactions.

File format (proxies.txt): one proxy URL per line. Supported schemes:
    http://[user:pass@]host:port
    https://[user:pass@]host:port
    socks5://[user:pass@]host:port   (requires the optional aiohttp-socks extra)
Blank lines and ``#`` comments are ignored. If the file is missing or empty the
tool runs without proxies (direct connections).
"""

from __future__ import annotations

import itertools
import threading
from pathlib import Path
from typing import Iterator, Optional
from urllib.parse import urlsplit

from .logging_setup import get_logger, register_secret
from .models import Proxy
from .secure_files import SecureFileError, open_private_text

log = get_logger("proxies")

_SUPPORTED_SCHEMES = ("http://", "https://", "socks5://", "socks5h://", "socks4://")


def load_proxies(path: str | Path) -> list[Proxy]:
    p = Path(path)
    try:
        handle = open_private_text(p, "proxies file")
    except FileNotFoundError:
        log.info("no proxies file at %s; running with direct connections", p)
        return []
    except SecureFileError as exc:
        raise ValueError(str(exc)) from exc

    proxies: list[Proxy] = []
    with handle:
        for lineno, raw in enumerate(handle, start=1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if not line.lower().startswith(_SUPPORTED_SCHEMES):
                raise ValueError(
                    f"unsupported proxy scheme on line {lineno}: {line.split('://', 1)[0]!r}"
                )
            _register_proxy_secrets(line)
            proxies.append(Proxy(index=len(proxies), url=line))

    log.info("loaded %d prox(ies) from %s", len(proxies), p)
    return proxies


def _register_proxy_secrets(url: str) -> None:
    register_secret(url)
    parsed = urlsplit(url)
    register_secret(parsed.username or "")
    register_secret(parsed.password or "")


class ProxyPool:
    """Thread-safe round-robin dispenser over the loaded proxies.

    ``next()`` returns ``None`` when the pool is empty, which callers treat as
    "connect directly". The round-robin cursor is shared so that, across users,
    proxy assignment stays balanced regardless of startup ordering.
    """

    def __init__(self, proxies: list[Proxy]) -> None:
        self._proxies = list(proxies)
        self._lock = threading.Lock()
        self._cycle: Optional[Iterator[Proxy]] = (
            itertools.cycle(self._proxies) if self._proxies else None
        )

    def __len__(self) -> int:
        return len(self._proxies)

    @property
    def is_empty(self) -> bool:
        return not self._proxies

    def next(self) -> Optional[Proxy]:
        if self._cycle is None:
            return None
        with self._lock:
            return next(self._cycle)

    def assign(self, count: int) -> list[Optional[Proxy]]:
        """Deterministically assign one proxy per user index (round-robin)."""
        if self._cycle is None:
            return [None] * count
        return [self.next() for _ in range(count)]


__all__ = ["load_proxies", "ProxyPool"]
