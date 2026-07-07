"""Logging configuration.

Provides a plain human-readable formatter and an optional single-line JSON
formatter for ingestion by log pipelines during CI benchmark runs.
"""

from __future__ import annotations

import json
import hashlib
import logging
import sys
import threading
from collections import defaultdict
from typing import Any

_secret_hashes: dict[int, set[bytes]] = defaultdict(set)
_secrets_lock = threading.RLock()


def register_secret(value: str) -> None:
    """Register only a digest of secret text, never another plaintext copy."""
    if not isinstance(value, str) or len(value) < 8:
        return
    with _secrets_lock:
        _secret_hashes[len(value)].add(hashlib.sha256(value.encode()).digest())


def _redact_length(text: str, length: int, digests: set[bytes]) -> str:
    if len(text) < length:
        return text
    output: list[str] = []
    index = 0
    last_start = len(text) - length
    while index <= last_start:
        candidate = text[index : index + length]
        if hashlib.sha256(candidate.encode()).digest() in digests:
            output.append("[REDACTED]")
            index += length
        else:
            output.append(text[index])
            index += 1
    output.append(text[index:])
    return "".join(output)


def redact_secrets(value: object) -> str:
    """Replace registered secrets in arbitrary user-facing text."""
    text = str(value)
    with _secrets_lock:
        secret_hashes = {length: set(digests) for length, digests in _secret_hashes.items()}
    for length in sorted(secret_hashes, reverse=True):
        text = _redact_length(text, length, secret_hashes[length])
    return text


class SecretSafeFormatter(logging.Formatter):
    """Apply redaction after the complete log record/traceback is rendered."""

    def format(self, record: logging.LogRecord) -> str:
        return redact_secrets(super().format(record))


class JsonFormatter(SecretSafeFormatter):
    """Minimal structured formatter — one JSON object per line."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        # Attach any structured extras the caller passed via `extra={...}`.
        for key, value in record.__dict__.items():
            if key.startswith("est_"):
                payload[key[4:]] = value
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return redact_secrets(json.dumps(payload, ensure_ascii=False, default=str))


def configure_logging(level: str = "INFO", json_output: bool = False) -> None:
    """Install a single stderr handler on the root logger (idempotent)."""
    root = logging.getLogger()
    root.setLevel(level.upper())

    for handler in list(root.handlers):
        root.removeHandler(handler)

    handler = logging.StreamHandler(stream=sys.stderr)
    if json_output:
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(
            SecretSafeFormatter(
                fmt="%(asctime)s %(levelname)-7s %(name)-28s %(message)s",
                datefmt="%H:%M:%S",
            )
        )
    root.addHandler(handler)

    # web3/aiohttp are chatty at DEBUG; keep them one notch quieter than app code.
    for noisy in ("web3", "aiohttp", "asyncio", "urllib3"):
        logging.getLogger(noisy).setLevel(max(logging.WARNING, root.level))


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f"skye.{name}")


__all__ = [
    "configure_logging",
    "get_logger",
    "JsonFormatter",
    "SecretSafeFormatter",
    "register_secret",
    "redact_secrets",
]
