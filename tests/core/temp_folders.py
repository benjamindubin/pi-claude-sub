"""The one way a test makes a temporary folder. No test calls tempfile's folder functions itself;
tests/core/test_temp_folders.py fails when one does.

temp_folder(owner, prefix) makes the folder and registers its removal with the owner: a test case removes it when the
test ends, pass or fail, and a test class when its last test ends. unittest runs cleanups last in, first out, so a
test makes its folders before it starts any process and registers that process's stop after: the folder is removed
only after the stop has run. scratch_folder(prefix) is the same folder for code that has no test to own it, such as
a context manager; it is removed when the block ends.
"""

from __future__ import annotations

import contextlib
import os
import secrets
import shutil
import string
import tempfile
import unittest
from collections.abc import Iterator
from pathlib import Path

_SOCKET_ALPHABET = string.ascii_lowercase + string.digits


def remove(folder: Path) -> None:
    """Remove a folder this module made, and everything in it."""
    shutil.rmtree(folder, ignore_errors=True)


def temp_folder(owner: unittest.TestCase | type[unittest.TestCase], prefix: str) -> Path:
    """A new folder in TMPDIR, resolved, removed when its owner's test (an instance) or class (a class) ends."""
    folder = Path(tempfile.mkdtemp(prefix=prefix)).resolve()
    if isinstance(owner, type):
        owner.addClassCleanup(remove, folder)
    else:
        owner.addCleanup(remove, folder)
    return folder


@contextlib.contextmanager
def scratch_folder(prefix: str) -> Iterator[Path]:
    """A new folder in TMPDIR, resolved, removed when the block ends."""
    folder = Path(tempfile.mkdtemp(prefix=prefix)).resolve()
    try:
        yield folder
    finally:
        remove(folder)


def _socket_base(prefix: str) -> Path:
    """Short base folder for `--socket-root`: uses `BRIDGE_TEST_SOCKET_ROOT` when set (checked by
    `script/check-leftovers`), else `TMPDIR` when a nested `bcs-*` socket fits in macOS's 103-byte Unix socket
    limit or when `/tmp` is not writable, else `/tmp`."""
    configured = os.environ.get("BRIDGE_TEST_SOCKET_ROOT")
    if configured:
        return Path(configured).resolve()
    tmp = Path(tempfile.gettempdir()).resolve()
    if len(f"{tmp}/{prefix}12345678/bcs-12345678/s".encode()) <= 103:
        return tmp
    if not os.access("/tmp", os.W_OK):  # nosec B108
        return tmp
    return Path("/tmp").resolve()  # nosec B108


_SOCKET_PATH_LIMIT = 103
_SOCKET_TAIL = "/bcs-12345678/s"


def _make_socket_dir(base: Path, prefix: str) -> Path:
    """Make a private folder under `base`, shortening the name when needed so `.../bcs-XXXXXXXX/s` still fits
    inside macOS's 103-byte Unix socket limit (for example inside an isolated run's TMPDIR). Refuses bases too long
    to fit even a 1-byte subdirectory within 103 bytes."""
    max_name_len = _SOCKET_PATH_LIMIT - len(f"{base}/{_SOCKET_TAIL[1:]}".encode()) - 1
    if max_name_len < 1:
        size = len(str(base).encode())
        raise RuntimeError(f"socket root {base} ({size} bytes) exceeds the {_SOCKET_PATH_LIMIT}-byte Unix socket limit")
    if len(f"{prefix}12345678".encode()) <= max_name_len:
        return Path(tempfile.mkdtemp(prefix=prefix, dir=base)).resolve()
    compact_len = min(3, max_name_len)
    if compact_len == 1:
        start = secrets.randbelow(len(_SOCKET_ALPHABET))
        for offset in range(len(_SOCKET_ALPHABET)):
            candidate = base / _SOCKET_ALPHABET[(start + offset) % len(_SOCKET_ALPHABET)]
            try:
                candidate.mkdir(mode=0o700)
            except FileExistsError:
                continue
            return candidate.resolve()
    else:
        for _ in range(64):
            name = "".join(secrets.choice(_SOCKET_ALPHABET) for _ in range(compact_len))
            candidate = base / name
            try:
                candidate.mkdir(mode=0o700)
            except FileExistsError:
                continue
            return candidate.resolve()
    if max_name_len >= 8:
        fallback = Path(tempfile.mkdtemp(prefix="", dir=base)).resolve()
        if len(f"{fallback}{_SOCKET_TAIL}".encode()) <= _SOCKET_PATH_LIMIT:
            return fallback
        remove(fallback)
    raise RuntimeError(f"could not allocate a private socket folder under {base} within {_SOCKET_PATH_LIMIT} bytes")


def socket_folder(owner: unittest.TestCase | type[unittest.TestCase], prefix: str = "bct-") -> Path:
    """A short temporary folder for --socket-root (stays well under the 103-byte Unix socket limit),
    removed when its owner's test or class ends."""
    folder = _make_socket_dir(_socket_base(prefix), prefix)
    if isinstance(owner, type):
        owner.addClassCleanup(remove, folder)
    else:
        owner.addCleanup(remove, folder)
    return folder


@contextlib.contextmanager
def scratch_socket_folder(prefix: str = "bct-") -> Iterator[Path]:
    """A short temporary folder for --socket-root, removed when the block ends."""
    folder = _make_socket_dir(_socket_base(prefix), prefix)
    try:
        yield folder
    finally:
        remove(folder)
