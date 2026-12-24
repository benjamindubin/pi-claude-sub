"""Shared subscription usage file format (`pi-subagent-sandbox.usage.v1`).

Keep in step with extensions/index.ts and usage-fields.ts."""

from __future__ import annotations

import contextlib
import ctypes
import errno
import functools
import hashlib
import json
import math
import os
import re
import secrets
import socket
import stat
import sys
import time
import unicodedata
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

ACCOUNT = re.compile(r"[a-z0-9-]{1,32}:[0-9a-f]{32}")
SCOPE = re.compile(r"[A-Za-z0-9._-]{1,64}")
POOL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
SCHEMA = "pi-subagent-sandbox.usage.v1"
SANDBOX_DIR_NAME = "pi-subagent-sandbox"
FULL_PERCENT = 100
# JSON.stringify switches to exponential notation below this magnitude.
DECIMAL_MIN = 1e-6
# Pi's thinking levels, in Pi's order.
EFFORTS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
DEFAULT_USAGE_REFRESH_SECONDS = 900
ISO_UTC = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?Z")


def account_id(namespace: Any, identifiers: Any) -> str | None:
    if not isinstance(namespace, str) or not re.fullmatch(r"[a-z0-9-]{1,32}", namespace):
        return None
    if (
        not isinstance(identifiers, (list, tuple))
        or not identifiers
        or not all(
            isinstance(item, str) and item.strip() and "\n" not in item and "\r" not in item for item in identifiers
        )
    ):
        return None
    try:
        digest = hashlib.sha256("\n".join(("account.v1", namespace, *identifiers)).encode()).hexdigest()
    except UnicodeEncodeError:
        return None
    return f"{namespace}:{digest[:32]}"  # not a text cut: the account digest is 128 bits


def figure(value: Any) -> bool:
    return type(value) in (int, float) and 0 <= value <= FULL_PERCENT


def positive_integer(value: Any) -> bool:
    return type(value) in (int, float) and 0 < value <= 2**53 - 1 and int(value) == value


def valid_usage_refresh_seconds(value: Any) -> int | None:
    if type(value) is int and 0 <= value <= 2**53 - 1:
        return value
    if type(value) is float and math.isfinite(value) and 0 <= value <= 2**53 - 1 and int(value) == value:
        return int(value)
    return None


def valid_sign_in_expires_at(value: Any) -> bool:
    if not isinstance(value, str) or not ISO_UTC.fullmatch(value):
        return False
    try:
        datetime.strptime(value.split(".", 1)[0].rstrip("Z"), "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return False
    return True


def usage_refresh_seconds(settings_name: str, env_prefix: str) -> float:
    """How often the background service refreshes usage, in seconds. 0 disables it.

    `<env_prefix>_USAGE_REFRESH_SECONDS` overrides the settings file for tests (accepting fractional seconds >= 0);
    otherwise `usageRefreshSeconds` in `<settings_name>` (integer >= 0), defaulting to DEFAULT_USAGE_REFRESH_SECONDS.
    """
    raw = os.environ.get(f"{env_prefix}_USAGE_REFRESH_SECONDS")
    if raw is not None and raw.strip() != "":
        try:
            override = float(raw)
        except ValueError:
            override = -1.0
        if math.isfinite(override) and override >= 0:
            return override
    settings = read_object(agent_folder() / settings_name)
    if "usageRefreshSeconds" in settings:
        parsed = valid_usage_refresh_seconds(settings["usageRefreshSeconds"])
        if parsed is not None:
            return float(parsed)
    return float(DEFAULT_USAGE_REFRESH_SECONDS)


def reserve_table(value: Any) -> list[dict[str, Any]] | None:
    if not isinstance(value, list) or not value:
        return None
    table = []
    seen = set()
    for row in value:
        if not isinstance(row, dict) or set(row) != {"seconds", "percent"}:
            return None
        seconds, percent = row["seconds"], row["percent"]
        if not positive_integer(seconds) or seconds in seen or not figure(percent):
            return None
        seen.add(seconds)
        table.append({"seconds": seconds, "percent": percent})
    return table


def plain(value: Any, limit: int) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and len(value) <= limit
        and not any(unicodedata.category(ch) in {"Cc", "Cf", "Cs"} for ch in value)
    )


def extra_fields(pool: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    if isinstance(account := pool.get("account"), str) and ACCOUNT.fullmatch(account):
        result["account"] = account
    if isinstance(scope := pool.get("scope"), str) and SCOPE.fullmatch(scope):
        result["scope"] = scope
    for key, limit in (("plan", 64), ("computer", 128)):
        if plain(value := pool.get(key), limit):
            result[key] = value
    if (reserve := reserve_table(pool.get("reserve"))) is not None:
        result["reserve"] = reserve
    if valid_sign_in_expires_at(expires := pool.get("signInExpiresAt")):
        result["signInExpiresAt"] = expires
    return result


def model_specs(value: Any) -> list[dict[str, Any]] | None:
    """The valid entries of a `modelSpecs` list: each model's id, the thinking levels Pi accepts for it (at least one,
    each once), and its context window and output limit as positive whole numbers. None when no entry is valid."""
    if not isinstance(value, list):
        return None
    specs = []
    for entry in value:
        if not isinstance(entry, dict):
            continue
        efforts = entry.get("efforts")
        if (
            plain(entry.get("id"), 128)
            and isinstance(efforts, list)
            and efforts
            and all(isinstance(effort, str) and effort in EFFORTS for effort in efforts)
            and len(set(efforts)) == len(efforts)
            and whole(entry.get("contextWindow"))
            and whole(entry.get("maxTokens"))
        ):
            specs.append(
                {
                    "id": entry["id"],
                    "efforts": list(efforts),
                    "contextWindow": entry["contextWindow"],
                    "maxTokens": entry["maxTokens"],
                }
            )
    return specs or None


def whole(value: Any) -> bool:
    return type(value) is int and 0 < value <= 2**53 - 1


def add_model_specs(usage: dict[str, Any], specs: list[dict[str, Any]]) -> None:
    """Put on each pool the specs of the models it serves: a pool that lists its models gets theirs, and a pool for the
    whole provider gets those of every model no listing pool names."""
    pools = [pool for pool in usage.get("pools") or [] if isinstance(pool, dict)]
    listed = {model for pool in pools if isinstance(pool.get("models"), list) for model in pool["models"]}
    by_id = {spec["id"]: spec for spec in specs}
    for pool in pools:
        models = pool.get("models")
        if isinstance(models, list):
            chosen = [by_id[model] for model in models if isinstance(model, str) and model in by_id]
        else:
            chosen = [spec for spec in specs if spec["id"] not in listed]
        if chosen:
            pool["modelSpecs"] = chosen


def agent_folder() -> Path:
    given = os.environ.get("PI_CODING_AGENT_DIR")
    if not given:
        return Path.home() / ".pi" / "agent"
    return Path(given).expanduser() if given == "~" or given.startswith("~/") else Path(given)


def state_base() -> Path:
    """XDG_STATE_HOME when it is an absolute path, else ~/.local/state."""
    xdg = os.environ.get("XDG_STATE_HOME") or ""
    if os.path.isabs(xdg):
        return Path(xdg)
    return Path.home() / ".local" / "state"


def add_pool_fields(usage: dict[str, Any], settings_name: str) -> None:
    """Consume connector identity before the reading can be printed or written."""
    identity = usage.pop("accountIdentity", None)
    account = account_id(identity.get("namespace"), identity.get("identifiers")) if isinstance(identity, dict) else None
    if account is not None:
        usage["account"] = account
    elif not (isinstance(usage.get("account"), str) and ACCOUNT.fullmatch(usage["account"])):
        usage.pop("account", None)
    if not valid_sign_in_expires_at(usage.get("signInExpiresAt")):
        usage.pop("signInExpiresAt", None)
    settings = read_object(agent_folder() / settings_name)
    try:
        computer = socket.gethostname()
    except OSError:
        computer = None
    for pool in usage.get("pools", []):
        if not isinstance(pool, dict):
            continue
        scope = pool.get("pool") if pool.get("within") and pool["within"] != pool.get("pool") else None
        pool.update(
            extra_fields(
                {
                    "account": account,
                    "scope": scope,
                    "plan": usage.get("plan"),
                    "computer": computer,
                    "reserve": settings.get("usageReserve"),
                    "signInExpiresAt": usage.get("signInExpiresAt"),
                }
            )
        )


def read_object(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def usage_dir() -> Path | None:
    """`usage.d` inside the sandbox launcher's state folder when that state folder exists, else None."""
    sandbox = state_base() / SANDBOX_DIR_NAME
    return sandbox / "usage.d" if sandbox.is_dir() else None


def timestamp(value: Any) -> str:
    try:
        millis = int(float(value or time.time() * 1000))
        when = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=millis)
    except (ValueError, OverflowError, TypeError):
        when = datetime.now(timezone.utc)
    return when.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def window(used: Any, reset: Any) -> dict[str, Any]:
    return {"usedPercent": used, "resetAt": reset if isinstance(reset, str) else None}


def records(usage: dict[str, Any], provider: str, label: str) -> tuple[bool, dict[str, Any]]:
    """Whether the reading may replace old files, and the records it supplies by pool id."""
    pools = usage.get("pools") if usage.get("status") == "available" else None
    valid = (
        [p for p in pools if isinstance(p, dict) and isinstance(p.get("pool"), str) and p["pool"]]
        if isinstance(pools, list)
        else []
    )
    if not valid:
        valid = [{"pool": provider, "label": label}]
    reading = False
    result = {}
    for pool in valid:
        name = pool["pool"]
        if not POOL.fullmatch(name):
            continue
        record: dict[str, Any] = {
            "schema": SCHEMA,
            "pool": name,
            "label": pool["label"] if isinstance(pool.get("label"), str) else name,
            "providers": [provider],
            "observedAt": timestamp(usage.get("observedAt")),
        }
        if isinstance(models := pool.get("models"), list) and all(isinstance(m, str) for m in models):
            record["models"] = models
        if isinstance(within := pool.get("within"), str) and within and within != name:
            record["within"] = within
        if figure(floor := pool.get("floor")):
            record["floor"] = floor
        if isinstance(weekly := pool.get("weekly"), dict) and figure(weekly.get("usedPercent")):
            record["weekly"] = window(weekly["usedPercent"], weekly.get("resetAt"))
            reading = True
        if isinstance(windows := pool.get("windows"), list):
            record["windows"] = [
                {"minutes": w["minutes"], **window(w["usedPercent"], w.get("resetAt"))}
                for w in windows
                if isinstance(w, dict) and positive_integer(w.get("minutes")) and figure(w.get("usedPercent"))
            ]
        if isinstance(credits := pool.get("extraUsage"), bool):
            record["extraUsage"] = credits
        if (specs := model_specs(pool.get("modelSpecs"))) is not None:
            record["modelSpecs"] = specs
        record.update(extra_fields(pool))
        result[name] = record
    return reading, result


def json_text(value: Any, depth: int = 0) -> str:
    """Match JSON.stringify(value, null, 2) for usage records, including decimal notation and UTF-8."""
    if isinstance(value, (dict, list)) and value:
        indent = "  " * (depth + 1)
        if isinstance(value, dict):
            items = (f"{json_text(key)}: {json_text(item, depth + 1)}" for key, item in value.items())
            opening, closing = "{", "}"
        else:
            items = (json_text(item, depth + 1) for item in value)
            opening, closing = "[", "]"
        return opening + "\n" + indent + (",\n" + indent).join(items) + "\n" + "  " * depth + closing
    if isinstance(value, float):
        if not value:
            return "0"
        number = Decimal(repr(value)).normalize()
        return format(number, "f") if abs(value) >= DECIMAL_MIN else format(number, "e")
    text = json.dumps(value, ensure_ascii=False)
    return re.sub(r"[\ud800-\udfff]", lambda match: f"\\u{ord(match[0]):04x}", text)


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0)
_DIR_NOFOLLOW_FLAGS = _DIR_FLAGS | os.O_NOFOLLOW
_FILE_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
_FILE_CREATE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
_DARWIN_ACL_TYPE_EXTENDED = 0x00000100
_DARWIN_ACL_FIRST_ENTRY = 0
_DARWIN_ACL_NEXT_ENTRY = -1
_DARWIN_ACL_EXTENDED_DENY = 2


@functools.lru_cache(maxsize=1)
def _darwin_acl_lib() -> ctypes.CDLL | None:
    if sys.platform != "darwin":
        return None
    try:
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        lib.acl_get_fd_np.argtypes = [ctypes.c_int, ctypes.c_int]
        lib.acl_get_fd_np.restype = ctypes.c_void_p
        lib.acl_get_entry.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
        lib.acl_get_entry.restype = ctypes.c_int
        lib.acl_get_tag_type.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
        lib.acl_get_tag_type.restype = ctypes.c_int
        lib.acl_free.argtypes = [ctypes.c_void_p]
        lib.acl_free.restype = ctypes.c_int
    except (OSError, AttributeError):
        return None
    return lib


def _darwin_has_granting_acl(fd: int) -> bool:
    lib = _darwin_acl_lib()
    if lib is None:
        return True
    ctypes.set_errno(0)
    acl = lib.acl_get_fd_np(fd, _DARWIN_ACL_TYPE_EXTENDED)
    if not acl:
        return ctypes.get_errno() != errno.ENOENT
    try:
        entry = ctypes.c_void_p()
        entry_id = _DARWIN_ACL_FIRST_ENTRY
        while lib.acl_get_entry(acl, entry_id, ctypes.byref(entry)) == 0:
            tag = ctypes.c_int()
            if lib.acl_get_tag_type(entry, ctypes.byref(tag)) != 0 or tag.value != _DARWIN_ACL_EXTENDED_DENY:
                return True
            entry_id = _DARWIN_ACL_NEXT_ENTRY
    finally:
        lib.acl_free(acl)
    return False


def _has_granting_acl(fd: int) -> bool:
    """Whether `fd` has an ACL that may grant access beyond POSIX mode bits (fail-closed on lookup errors)."""
    if sys.platform == "darwin":
        return _darwin_has_granting_acl(fd)
    if sys.platform.startswith("linux") and hasattr(os, "listxattr"):
        try:
            return "system.posix_acl_access" in os.listxattr(fd)
        except OSError as exc:
            return exc.errno not in (errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENODATA)
    return False


def _trusted_component(fd: int, euid: int, *, is_target: bool) -> bool:
    entry = os.fstat(fd)
    if not stat.S_ISDIR(entry.st_mode) or _has_granting_acl(fd):
        return False
    if is_target:
        return entry.st_uid == euid and (entry.st_mode & 0o022) == 0
    if entry.st_uid not in (0, euid):
        return False
    if entry.st_mode & 0o022:
        return entry.st_uid == 0 and bool(entry.st_mode & stat.S_ISVTX)
    return True


def _open_verified_dir(resolved: Path, *, check_trust: bool) -> int | None:
    """Walk every component of `resolved` from `/` with O_NOFOLLOW|O_DIRECTORY.
    When `check_trust` is true, refuse any component a less-trusted account could replace."""
    parts = resolved.parts
    if not parts or parts[0] != os.sep or (len(parts) == 1 and check_trust):
        return None
    euid = os.geteuid()
    cur_fd = os.open(os.sep, _DIR_NOFOLLOW_FLAGS)
    try:
        for idx, part in enumerate(parts[1:], start=1):
            if check_trust and not _trusted_component(cur_fd, euid, is_target=False):
                os.close(cur_fd)
                return None
            try:
                next_fd = os.open(part, _DIR_NOFOLLOW_FLAGS, dir_fd=cur_fd)
            except OSError:
                os.close(cur_fd)
                return None
            os.close(cur_fd)
            cur_fd = next_fd
            if idx == len(parts) - 1 and check_trust and not _trusted_component(cur_fd, euid, is_target=True):
                os.close(cur_fd)
                return None
        return cur_fd
    except BaseException:
        os.close(cur_fd)
        raise


def _read_object_at(dir_fd: int, name: str) -> dict[str, Any]:
    try:
        fd = os.open(name, _FILE_READ_FLAGS, dir_fd=dir_fd)
    except OSError:
        return {}
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return {}
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            fd = -1
            data = json.load(stream)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}
    finally:
        if fd >= 0:
            os.close(fd)


def _write_atomic_at(dir_fd: int, name: str, content: str) -> None:
    for _ in range(64):
        temporary = f".{name}.{secrets.token_hex(6)}.tmp"
        try:
            fd = os.open(temporary, _FILE_CREATE_FLAGS, 0o600, dir_fd=dir_fd)
        except FileExistsError:
            continue
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                fd = -1
                stream.write(content)
            os.replace(temporary, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            return
        except BaseException:
            if fd >= 0:
                os.close(fd)
            with contextlib.suppress(OSError):
                os.unlink(temporary, dir_fd=dir_fd)
            raise
    raise FileExistsError(f"could not allocate temporary file for {name}")


class _UnsafePath(Exception):
    """Raised when a fixture-mode destination fails path or permission verification."""


def _read_link_target(cur_fd: int, part: str, seen_links: set[tuple[int, int]], step_exc: OSError) -> Path | None:
    try:
        link_stat = os.lstat(part, dir_fd=cur_fd)
        if not stat.S_ISLNK(link_stat.st_mode):
            raise _UnsafePath from step_exc
        link_id = (link_stat.st_dev, link_stat.st_ino)
        if link_id in seen_links:
            raise _UnsafePath from step_exc
        seen_links.add(link_id)
        return Path(os.readlink(part, dir_fd=cur_fd))
    except FileNotFoundError:
        return None
    except _UnsafePath:
        raise
    except OSError:
        raise _UnsafePath from step_exc


def _open_trusted_symlink_dir(start_fd: int, link_name: str, exc: OSError) -> int | None:
    """Walk `link_name` from verified `start_fd`, verifying trust on every traversed directory and target."""
    euid = os.geteuid()
    cur_fd = os.dup(start_fd)
    pending: list[str] = [link_name]
    seen_links: set[tuple[int, int]] = set()
    try:
        while pending:
            part = pending.pop(0)
            if part in ("", "."):
                continue
            if not _trusted_component(cur_fd, euid, is_target=False):
                raise _UnsafePath from exc
            try:
                next_fd = os.open(part, _DIR_NOFOLLOW_FLAGS, dir_fd=cur_fd)
            except FileNotFoundError:
                return None
            except OSError as step_exc:
                if step_exc.errno not in (errno.ELOOP, errno.ENOTDIR):
                    raise
                target = _read_link_target(cur_fd, part, seen_links, step_exc)
                if target is None:
                    return None
                if target.is_absolute():
                    root_fd = os.open(os.sep, _DIR_NOFOLLOW_FLAGS)
                    os.close(cur_fd)
                    cur_fd = root_fd
                pending = [*[p for p in target.parts if p != os.sep], *pending]
                continue
            os.close(cur_fd)
            cur_fd = next_fd
        if os.path.samestat(os.fstat(cur_fd), os.stat(os.sep)) or not _trusted_component(cur_fd, euid, is_target=True):
            raise _UnsafePath from exc
        result, cur_fd = cur_fd, -1
        return result
    finally:
        if cur_fd >= 0:
            os.close(cur_fd)


def _open_production_usage_symlink(sandbox_fd: int, resolved_sandbox: Path, exc: OSError) -> int | None:
    try:
        is_link = stat.S_ISLNK(os.lstat("usage.d", dir_fd=sandbox_fd).st_mode)
    except OSError:
        raise exc from None
    if not is_link:
        raise exc
    verified = _open_verified_dir(resolved_sandbox, check_trust=True)
    if verified is None:
        raise _UnsafePath from exc
    try:
        if not os.path.samestat(os.fstat(verified), os.fstat(sandbox_fd)):
            raise _UnsafePath from exc
        return _open_trusted_symlink_dir(verified, "usage.d", exc)
    finally:
        os.close(verified)


def _open_usage_dir(
    sandbox_fd: int,
    *,
    create: bool,
    check_trust: bool,
    resolved_sandbox: Path,
) -> int | None:
    if create:
        with contextlib.suppress(FileExistsError):
            os.mkdir("usage.d", mode=0o700, dir_fd=sandbox_fd)
    usage_fd: int | None
    try:
        usage_fd = os.open("usage.d", _DIR_NOFOLLOW_FLAGS, dir_fd=sandbox_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno not in (errno.ELOOP, errno.ENOTDIR):
            raise
        if check_trust:
            raise _UnsafePath from exc
        usage_fd = _open_production_usage_symlink(sandbox_fd, resolved_sandbox, exc)
        if usage_fd is None:
            return None
    if check_trust and not _trusted_component(usage_fd, os.geteuid(), is_target=True):
        os.close(usage_fd)
        raise _UnsafePath
    return usage_fd


def _provider_files_at(usage_fd: int, provider: str) -> list[str]:
    found: list[str] = []
    for name in os.listdir(usage_fd):
        if not name.endswith(".json"):
            continue
        record = _read_object_at(usage_fd, name)
        providers = record.get("providers")
        if record.get("schema") == SCHEMA and isinstance(providers, list) and provider in providers:
            found.append(name)
    return found


def _open_sandbox_fd(sandbox: Path, allowed_dir: Callable[[Path], bool] | None) -> tuple[int, Path] | None:
    if allowed_dir is not None and sandbox.is_symlink():
        return None
    try:
        resolved_sandbox = sandbox.resolve(strict=True)
    except OSError:
        return None
    if allowed_dir is not None and not (allowed_dir(resolved_sandbox) and allowed_dir(resolved_sandbox / "usage.d")):
        return None
    sandbox_fd = _open_verified_dir(resolved_sandbox, check_trust=allowed_dir is not None)
    if sandbox_fd is None:
        return None
    return sandbox_fd, resolved_sandbox


def write_usage_files(
    usage: dict[str, Any],
    provider: str,
    label: str,
    *,
    allowed_dir: Callable[[Path], bool] | None = None,
) -> list[Path]:
    """Write one file per pool without creating the sandbox state folder. The caller holds usage.lock."""
    sandbox = state_base() / SANDBOX_DIR_NAME
    check_trust = allowed_dir is not None
    opened = _open_sandbox_fd(sandbox, allowed_dir)
    if opened is None:
        return []
    sandbox_fd, resolved_sandbox = opened
    folder = sandbox / "usage.d"
    usage_fd: int | None = None
    try:
        reading, ready = records(usage, provider, label)
        usage_fd = _open_usage_dir(sandbox_fd, create=False, check_trust=check_trust, resolved_sandbox=resolved_sandbox)
        existing = _provider_files_at(usage_fd, provider) if usage_fd is not None else []
        if not reading and existing:
            return []
        if usage_fd is None:
            usage_fd = _open_usage_dir(
                sandbox_fd, create=True, check_trust=check_trust, resolved_sandbox=resolved_sandbox
            )
            if usage_fd is None:
                return []
        written_names: list[str] = []
        for pool_name, record in ready.items():
            filename = f"{pool_name}.json"
            _write_atomic_at(usage_fd, filename, json_text(record) + "\n")
            written_names.append(filename)
        if reading:
            written_set = set(written_names)
            for old_name in existing:
                if old_name not in written_set:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(old_name, dir_fd=usage_fd)
        return [folder / filename for filename in written_names]
    except _UnsafePath:
        return []
    finally:
        if usage_fd is not None:
            os.close(usage_fd)
        os.close(sandbox_fd)
