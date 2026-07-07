"""Atomic helpers for reading files that contain credentials.

The pathname is opened once with ``O_NOFOLLOW`` and the resulting descriptor is
validated with ``fstat`` before any bytes are read. This avoids both symlink and
check-then-open races. Private runtime files must be regular files owned with
mode 0600.
"""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path
from typing import BinaryIO, TextIO


class SecureFileError(RuntimeError):
    """Raised when a private file cannot be opened without weakening security."""


def _open_private_fd(path: Path, label: str) -> int:
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        raise SecureFileError(f"this platform cannot atomically reject {label} symlinks")

    flags = os.O_RDONLY | nofollow | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        raise
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SecureFileError(f"{label} must not be a symbolic link: {path}") from exc
        raise SecureFileError(f"cannot securely open {label} {path}: {exc}") from exc

    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode):
            raise SecureFileError(f"{label} is not a regular file: {path}")
        mode = stat.S_IMODE(metadata.st_mode)
        if mode != 0o600:
            raise SecureFileError(
                f"{label} {path} has unsafe permissions {mode:04o}; "
                f"expected exactly 0600 (run: chmod 600 {path})"
            )
        return fd
    except Exception:
        os.close(fd)
        raise


def open_private_text(path: str | Path, label: str) -> TextIO:
    """Atomically open a private UTF-8 text file after validating mode 0600."""
    fd = _open_private_fd(Path(path), label)
    try:
        return os.fdopen(fd, "r", encoding="utf-8")
    except Exception:
        os.close(fd)
        raise


def open_private_binary(path: str | Path, label: str) -> BinaryIO:
    """Atomically open a private binary file after validating mode 0600."""
    fd = _open_private_fd(Path(path), label)
    try:
        return os.fdopen(fd, "rb")
    except Exception:
        os.close(fd)
        raise


def validate_private_file(path: str | Path, label: str) -> None:
    """Validate a private file without retaining its descriptor."""
    with open_private_binary(path, label):
        pass


__all__ = [
    "SecureFileError",
    "open_private_binary",
    "open_private_text",
    "validate_private_file",
]
