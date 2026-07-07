"""AsyncWeb3 client construction and shared connection helpers.

Each virtual user gets its own AsyncWeb3 instance bound to one RPC endpoint and
(optionally) one egress proxy, so their connections and aiohttp sessions are
fully independent — a slow or rate-limited endpoint for one user does not stall
the others.
"""

from __future__ import annotations

import ssl
from typing import Any, Optional
from urllib.parse import urlsplit, urlunsplit

import aiohttp
import certifi
from web3 import AsyncHTTPProvider, AsyncWeb3

try:  # POA extra-data middleware moved/renamed across web3 versions.
    from web3.middleware import ExtraDataToPOAMiddleware as _POAMiddleware
except ImportError:  # pragma: no cover - very old web3
    _POAMiddleware = None

from .logging_setup import get_logger
from .models import Proxy

log = get_logger("rpc")


class RpcError(RuntimeError):
    pass


def _split_proxy(url: str) -> tuple[str, Optional[aiohttp.BasicAuth]]:
    """Return (proxy_url_without_creds, BasicAuth|None).

    aiohttp wants proxy credentials passed via ``proxy_auth`` rather than embedded
    in the URL, so we normalise them out here.
    """
    parts = urlsplit(url)
    if parts.username is None and parts.password is None:
        return url, None
    netloc = parts.hostname or ""
    if parts.port:
        netloc = f"{netloc}:{parts.port}"
    clean = urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    auth = aiohttp.BasicAuth(parts.username or "", parts.password or "")
    return clean, auth


async def make_async_web3(
    rpc_url: str,
    *,
    proxy: Optional[Proxy] = None,
    timeout_s: float = 30.0,
    poa: bool = True,
) -> AsyncWeb3[Any]:
    """Build a ready-to-use AsyncWeb3 client.

    HTTP/HTTPS proxies are wired through aiohttp's ``proxy`` request kwarg. SOCKS
    proxies require the optional ``aiohttp-socks`` package; when requested we build
    a dedicated connector-backed session and cache it on the provider.
    """
    # Use certifi explicitly so framework Python installations without a populated
    # system trust store still verify HTTPS RPC certificates correctly.
    ssl_context = ssl.create_default_context(cafile=certifi.where())
    request_kwargs: dict[str, Any] = {
        "timeout": aiohttp.ClientTimeout(total=timeout_s),
        "ssl": ssl_context,
    }
    socks_session: Optional[aiohttp.ClientSession] = None

    if proxy is not None:
        scheme = proxy.url.split("://", 1)[0].lower()
        if scheme.startswith("socks"):
            socks_session = _build_socks_session(proxy.url, timeout_s)
        else:
            clean_url, auth = _split_proxy(proxy.url)
            request_kwargs["proxy"] = clean_url
            if auth is not None:
                request_kwargs["proxy_auth"] = auth

    provider = AsyncHTTPProvider(rpc_url, request_kwargs=request_kwargs)
    if socks_session is not None:
        # Route all traffic through the SOCKS connector session.
        await provider.cache_async_session(socks_session)

    w3 = AsyncWeb3(provider)

    if poa and _POAMiddleware is not None:
        w3.middleware_onion.inject(_POAMiddleware, layer=0)

    return w3


def _build_socks_session(proxy_url: str, timeout_s: float) -> aiohttp.ClientSession:
    try:
        from aiohttp_socks import ProxyConnector
    except ImportError as exc:  # pragma: no cover
        raise RpcError(
            "SOCKS proxy requested but 'aiohttp-socks' is not installed; "
            "install it or use an HTTP/HTTPS proxy"
        ) from exc
    connector = ProxyConnector.from_url(proxy_url)
    return aiohttp.ClientSession(
        connector=connector, timeout=aiohttp.ClientTimeout(total=timeout_s)
    )


async def verify_connection(w3: AsyncWeb3[Any], expected_chain_id: int) -> int:
    """Assert the node is reachable and reports the expected chain id."""
    try:
        connected = await w3.is_connected(show_traceback=True)
    except Exception as exc:  # network/DNS/proxy failure
        raise RpcError(f"RPC endpoint unreachable: {exc}") from exc
    if not connected:
        raise RpcError("RPC endpoint is not connected")

    live_chain_id = await w3.eth.chain_id
    if live_chain_id != expected_chain_id:
        raise RpcError(
            f"chain id mismatch: node reports {live_chain_id}, config expects {expected_chain_id}"
        )
    return live_chain_id


def redact_url(url: str) -> str:
    """Hide API keys embedded in RPC URLs before logging or showing them."""
    parsed = urlsplit(url)
    if not parsed.scheme or not parsed.hostname:
        return url
    host = parsed.hostname
    if parsed.port is not None:
        host = f"{host}:{parsed.port}"
    return f"{parsed.scheme}://{host}/…"


async def disconnect_web3(w3: AsyncWeb3[Any]) -> None:
    """Best-effort provider disconnect (closes the underlying aiohttp session)."""
    provider = getattr(w3, "provider", None)
    disconnect = getattr(provider, "disconnect", None)
    if disconnect is None:
        return
    try:
        await disconnect()
    except Exception as exc:  # best-effort cleanup
        log.debug("provider disconnect failed: %s", exc)


__all__ = [
    "make_async_web3",
    "verify_connection",
    "redact_url",
    "disconnect_web3",
    "RpcError",
]
