#!/usr/bin/python3
"""Session resume matching, atomic note storage, and per-Claude-session locks for the Claude connector."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
for _folder in (HERE, HERE / "core"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

import provider_core  # noqa: E402

RESUME_SCHEMA = f"{provider_core.SCHEMA_PREFIX}.resume.v1"
RESUME_DIR_NAME = "resumes"
SESSION_CWD_NAME = "session-cwd"
UUID_PATTERN = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
LOCK_FILE_PATTERN = re.compile(
    r"^claude-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.lock$",
    re.IGNORECASE,
)
LEASE_RETRY_ATTEMPTS = 8

_LEASE_LOCK = threading.Lock()
_ACTIVE_LEASES: set[tuple[str, str]] = set()


@dataclass(frozen=True)
class ResumeRequest:
    pi_conversation: str | None
    normalized_messages: list[Any]
    model: Any
    selector: str
    effort: str | None
    thinking: dict[str, Any]
    system_digest: str
    tools_digest: str
    account: str | None
    claude_code_version: str | None
    cwd: str


@dataclass(frozen=True)
class ResumeDecision:
    resume: bool
    reason: str
    claude_session_id: str | None = None
    resume_at: str | None = None
    message_count: int = 0


def is_uuid(value: Any) -> bool:
    return isinstance(value, str) and bool(UUID_PATTERN.fullmatch(value))


def digest_messages(normalized: list[Any]) -> str:
    return hashlib.sha256(provider_core.canonical(normalized).encode("utf-8", "surrogatepass")).hexdigest()


def digest_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def digest_tools(tools: list[Any]) -> str:
    return hashlib.sha256(provider_core.canonical(tools).encode("utf-8", "surrogatepass")).hexdigest()


def tail_after_normalized_prefix(raw_messages: list[Any], count: int) -> list[Any]:
    """Return the raw messages with non-empty normalized content that follow the first `count` normalized messages."""
    seen = 0
    tail: list[Any] = []
    for message in raw_messages or []:
        if not provider_core.normalized_messages([message]):
            continue
        if seen < count:
            seen += 1
        else:
            tail.append(message)
    return tail


def _nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value)


def _tail_rejection(tail: list[Any]) -> str | None:
    for role, blocks in tail:
        if role != "user":
            return "tail-not-user"
        if any(isinstance(block, tuple) and block and block[0] == "tool_result" for block in blocks):
            return "tail-has-tool-result"
    return None


def match_resume_note(note: dict[str, Any] | None, request: ResumeRequest) -> ResumeDecision:
    """Decide whether a new process may resume the noted Claude session for `request`.

    Resume only when every identity and control field matches (Pi conversation, Claude account,
    Claude Code version, model/selector/effort/thinking, system prompt digest, tool list digest,
    working folder, and the digest of the noted message prefix) and Pi's history strictly extends
    the noted prefix with user messages containing no tool results. Every other case starts new.
    """
    if note is None:
        return ResumeDecision(False, "no-note")
    if not isinstance(note, dict) or note.get("schema") != RESUME_SCHEMA:
        return ResumeDecision(False, "invalid-note")
    claude_session_id = note.get("claude_session_id")
    resume_at = note.get("resume_at")
    count = note.get("message_count")
    if (
        not is_uuid(claude_session_id)
        or not is_uuid(resume_at)
        or isinstance(count, bool)
        or not isinstance(count, int)
        or count <= 0
    ):
        return ResumeDecision(False, "invalid-note")
    checks = (
        (
            _nonempty_str(request.pi_conversation) and note.get("pi_conversation") == request.pi_conversation,
            "conversation-mismatch",
        ),
        (_nonempty_str(request.account) and note.get("account") == request.account, "account-mismatch"),
        (
            _nonempty_str(request.claude_code_version)
            and note.get("claude_code_version") == request.claude_code_version,
            "version-mismatch",
        ),
        (note.get("model") == request.model and note.get("selector") == request.selector, "model-mismatch"),
        (note.get("effort") == request.effort and note.get("thinking") == request.thinking, "controls-mismatch"),
        (
            _nonempty_str(request.system_digest) and note.get("system_digest") == request.system_digest,
            "system-mismatch",
        ),
        (_nonempty_str(request.tools_digest) and note.get("tools_digest") == request.tools_digest, "tools-mismatch"),
        (_nonempty_str(request.cwd) and note.get("cwd") == request.cwd, "cwd-mismatch"),
        (len(request.normalized_messages) > count, "history-not-extended"),
    )
    failure = next((reason for ok, reason in checks if not ok), None)
    if failure is None and note.get("messages_digest") != digest_messages(request.normalized_messages[:count]):
        failure = "history-digest-mismatch"
    if failure is None:
        failure = _tail_rejection(request.normalized_messages[count:])
    if failure is not None:
        return ResumeDecision(False, failure)
    return ResumeDecision(
        True,
        "match",
        claude_session_id=str(claude_session_id),
        resume_at=str(resume_at),
        message_count=count,
    )


def resume_dir(state_dir: Path) -> Path:
    return state_dir / RESUME_DIR_NAME


def resume_cwd(state_dir: Path) -> Path:
    """Stable private working folder for persisted Claude Code sessions under `state_dir`."""
    provider_core.make_private_dir(state_dir)
    folder = state_dir / SESSION_CWD_NAME
    provider_core.make_private_dir(folder)
    return folder.resolve()


def note_path(state_dir: Path, pi_conversation: str) -> Path:
    key = hashlib.sha256(pi_conversation.encode("utf-8", "surrogatepass")).hexdigest()
    return resume_dir(state_dir) / f"conv-{key}.json"


def build_resume_note(
    request: ResumeRequest,
    *,
    claude_session_id: str,
    resume_at: str,
    updated_at: float | None = None,
) -> dict[str, Any]:
    """Build a resume note holding digests and IDs only, never conversation text."""
    return {
        "schema": RESUME_SCHEMA,
        "pi_conversation": request.pi_conversation,
        "claude_session_id": claude_session_id,
        "resume_at": resume_at,
        "cwd": request.cwd,
        "message_count": len(request.normalized_messages),
        "messages_digest": digest_messages(request.normalized_messages),
        "model": request.model,
        "selector": request.selector,
        "effort": request.effort,
        "thinking": dict(request.thinking),
        "system_digest": request.system_digest,
        "tools_digest": request.tools_digest,
        "account": request.account,
        "claude_code_version": request.claude_code_version,
        "updated_at": time.time() if updated_at is None else updated_at,
    }


def write_resume_note(state_dir: Path, note: dict[str, Any]) -> bool:
    """Atomically write `note` under `state_dir/resumes/` with owner-only permissions (0600)."""
    pi_conversation = note.get("pi_conversation")
    if not _nonempty_str(pi_conversation):
        return False
    folder = resume_dir(state_dir)
    target = note_path(state_dir, str(pi_conversation))
    temporary: Path | None = None
    try:
        provider_core.make_private_dir(state_dir)
        provider_core.make_private_dir(folder)
        fd, name = tempfile.mkstemp(prefix=".note-", dir=str(folder))
        temporary = Path(name)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            os.fchmod(out.fileno(), 0o600)
            json.dump(note, out, sort_keys=True)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, target)
        temporary = None
        return True
    except OSError as exc:
        provider_core.log(f"could not save resume note: {exc}")
        if temporary is not None:
            with contextlib.suppress(OSError):
                temporary.unlink()
        return False


def read_resume_note(state_dir: Path, pi_conversation: str) -> dict[str, Any] | None:
    """Read the saved resume note for `pi_conversation`, or None when missing or unreadable."""
    if not _nonempty_str(pi_conversation):
        return None
    try:
        data = json.loads(note_path(state_dir, pi_conversation).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


class SessionLease:
    """Exclusive non-blocking lease for one Claude session ID across threads and processes."""

    def __init__(self, path: Path, fd: int, key: tuple[str, str]) -> None:
        self.path = path
        self.fd = fd
        self._key = key
        self._lock = threading.Lock()
        self._released = False

    @classmethod
    def try_acquire(cls, state_dir: Path, claude_session_id: str) -> SessionLease | None:
        if not is_uuid(claude_session_id):
            return None
        folder = resume_dir(state_dir)
        try:
            provider_core.make_private_dir(state_dir)
            provider_core.make_private_dir(folder)
            lock_path = (folder / f"claude-{claude_session_id}.lock").resolve()
        except OSError:
            return None
        key = (str(lock_path), claude_session_id.lower())
        with _LEASE_LOCK:
            if key in _ACTIVE_LEASES:
                return None
            _ACTIVE_LEASES.add(key)
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        for _ in range(LEASE_RETRY_ATTEMPTS):
            fd: int | None = None
            try:
                fd = os.open(lock_path, flags, 0o600)
                os.fchmod(fd, 0o600)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK) and not _same_inode(fd, lock_path):
                        with contextlib.suppress(OSError):
                            os.close(fd)
                        continue
                    raise
                if not _same_inode(fd, lock_path):
                    with contextlib.suppress(OSError):
                        os.close(fd)
                    continue
                return cls(lock_path, fd, key)
            except OSError:
                if fd is not None:
                    with contextlib.suppress(OSError):
                        os.close(fd)
                with _LEASE_LOCK:
                    _ACTIVE_LEASES.discard(key)
                return None
        with _LEASE_LOCK:
            _ACTIVE_LEASES.discard(key)
        return None

    def release(self) -> None:
        with self._lock:
            if self._released:
                return
            self._released = True
            fd = self.fd
        try:
            os.close(fd)
        except OSError:
            pass
        finally:
            with _LEASE_LOCK:
                _ACTIVE_LEASES.discard(self._key)


def _same_inode(fd: int, path: Path) -> bool:
    """True when `fd` still refers to the exact file currently linked at `path`."""
    try:
        fd_stat = os.fstat(fd)
        path_stat = os.lstat(path)
    except OSError:
        return False
    return (fd_stat.st_dev, fd_stat.st_ino) == (path_stat.st_dev, path_stat.st_ino)


def _referenced_claude_ids(folder: Path) -> set[str]:
    """The lowercase Claude session IDs named by current resume notes in `folder`."""
    ids: set[str] = set()
    try:
        entries = list(folder.iterdir())
    except OSError:
        return ids
    for entry in entries:
        if not entry.name.startswith("conv-") or not entry.name.endswith(".json"):
            continue
        try:
            data = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("schema") == RESUME_SCHEMA:
            sid = data.get("claude_session_id")
            if is_uuid(sid):
                ids.add(str(sid).lower())
    return ids


def _try_unlink_stale_lock(folder: Path, entry: Path, sid_lower: str) -> bool:
    """Remove `entry` only if unlocked, unreferenced, not held in-process, and still the same inode."""
    try:
        lock_path = entry.resolve()
    except OSError:
        return False
    key = (str(lock_path), sid_lower)
    with _LEASE_LOCK:
        if key in _ACTIVE_LEASES:
            return False
    fd: int | None = None
    removed = False
    try:
        flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(lock_path, flags)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with _LEASE_LOCK:
            still_free = key not in _ACTIVE_LEASES
        if still_free and _same_inode(fd, lock_path) and sid_lower not in _referenced_claude_ids(folder):
            os.unlink(lock_path)
            removed = True
    except OSError:
        return False
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
    return removed


def sweep_stale_locks(state_dir: Path) -> int:
    """Remove unlocked `claude-<uuid>.lock` files in `state_dir/resumes/` that no current note names.

    Locks named by any current note or held by any live process stay untouched. Each candidate lock is
    acquired non-blockingly and re-verified against its inode and current notes before unlinking, while
    `SessionLease.try_acquire` verifies its inode after locking so concurrent endpoints never share an
    unlinked lock file.
    """
    folder = resume_dir(state_dir)
    if not folder.is_dir():
        return 0
    referenced = _referenced_claude_ids(folder)
    removed = 0
    try:
        entries = list(folder.iterdir())
    except OSError:
        return 0
    for entry in entries:
        match = LOCK_FILE_PATTERN.fullmatch(entry.name)
        if not match:
            continue
        sid_lower = match.group(1).lower()
        if sid_lower in referenced:
            continue
        if _try_unlink_stale_lock(folder, entry, sid_lower):
            removed += 1
    return removed
