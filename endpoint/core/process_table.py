#!/usr/bin/env python3
"""Read process state, parentage, start times, priorities, and command lines without invoking setuid /bin/ps.

On macOS (64-bit Darwin), queries the kernel process table directly via `sysctl` (`KERN_PROC_ALL`,
`KERN_PROC_PID`, `KERN_PROCARGS2`) and `proc_pidinfo` (`PROC_PIDTASKINFO`) so restricted sandboxes that deny
setuid `/bin/ps` still observe live, stopped, and zombie processes accurately. On Linux, reads `/proc`.
When neither kernel interface is available, liveness checks fall back to `os.kill(pid, 0)`.

Command-line interface (used by Node helpers when `/bin/ps` is unavailable):
    process_table.py rows                  print `<pid> <pgid> <state>` per process
    process_table.py match <needle> [...]  print `<pid>` per process whose command line contains any needle
    process_table.py info <pid>            print `<ppid> <pgid> <state> <started>` for one pid, or nothing if gone
"""

from __future__ import annotations

import ctypes
import errno
import os
import struct
import sys
import time
from pathlib import Path
from typing import NamedTuple

CTL_KERN = 1
KERN_PROC = 14
KERN_PROC_ALL = 0
KERN_PROC_PID = 1
KERN_PROCARGS2 = 49

PROC_PIDTASKINFO = 4
PROC_TASKINFO_SIZE = 96
PROC_TASKINFO_PRIORITY_OFFSET = 92

PTR_BYTES_64 = 8
KINFO_PROC_SIZE = 648
KINFO_START_SEC_OFFSET = 0
KINFO_STAT_OFFSET = 36
KINFO_PID_OFFSET = 40
KINFO_EUID_OFFSET = 420
KINFO_PPID_OFFSET = 560
KINFO_PGID_OFFSET = 564
KINFO_EXTRA_SLOTS = 32

PROCARGS_HEADER_BYTES = 4
LINUX_STAT_MIN_FIELDS = 20
LINUX_STAT_PPID_INDEX = 1
LINUX_STAT_PGID_INDEX = 2
LINUX_STAT_PRIORITY_INDEX = 15
LINUX_STAT_START_INDEX = 19
LINUX_STATUS_UID_MIN_FIELDS = 3
LINUX_STATUS_EUID_INDEX = 2

CLI_INFO_ARGC = 2
TRANSIENT_CMD_ATTEMPTS = 5
TRANSIENT_CMD_DELAY_SECONDS = 0.01
TRANSIENT_CMD_ERRNOS = frozenset(
    {
        errno.EINVAL,
        errno.ESRCH,
        errno.ENOENT,
        errno.ENOMEM,
        errno.EAGAIN,
        errno.EBUSY,
        errno.EIO,
    }
)

DARWIN_STATE_CODES: dict[int, str] = {
    1: "I",  # SIDL
    2: "R",  # SRUN
    3: "S",  # SSLEEP
    4: "T",  # SSTOP
    5: "Z",  # SZOMB
}

_LIBSYSTEM: ctypes.CDLL | None = None


class ProcessRow(NamedTuple):
    """One process entry from the OS kernel table."""

    pid: int
    ppid: int
    pgid: int
    state: str
    started: float | None
    uid: int | None = None


def os_kill_alive(pid: int) -> bool:
    """Whether `pid` answers `os.kill(pid, 0)` (success or EPERM)."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _darwin_lib() -> ctypes.CDLL | None:
    global _LIBSYSTEM  # noqa: PLW0603
    if sys.platform != "darwin" or struct.calcsize("P") != PTR_BYTES_64:
        return None
    if _LIBSYSTEM is not None:
        return _LIBSYSTEM
    try:
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        lib.sysctl.argtypes = [
            ctypes.POINTER(ctypes.c_int),
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_size_t),
            ctypes.c_void_p,
            ctypes.c_size_t,
        ]
        lib.sysctl.restype = ctypes.c_int
        lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
        lib.proc_pidinfo.restype = ctypes.c_int
    except (OSError, AttributeError):
        return None
    _LIBSYSTEM = lib
    return lib


def _parse_darwin_kinfo(raw: bytes, offset: int) -> ProcessRow:
    start_sec = struct.unpack_from("<q", raw, offset + KINFO_START_SEC_OFFSET)[0]
    stat_code = raw[offset + KINFO_STAT_OFFSET]
    pid = struct.unpack_from("<i", raw, offset + KINFO_PID_OFFSET)[0]
    euid = struct.unpack_from("<I", raw, offset + KINFO_EUID_OFFSET)[0]
    ppid = struct.unpack_from("<i", raw, offset + KINFO_PPID_OFFSET)[0]
    pgid = struct.unpack_from("<i", raw, offset + KINFO_PGID_OFFSET)[0]
    state = DARWIN_STATE_CODES.get(stat_code, "S")
    started = float(start_sec) if start_sec > 0 else None
    return ProcessRow(pid=pid, ppid=ppid, pgid=pgid, state=state, started=started, uid=euid)


def _darwin_list_processes() -> list[ProcessRow] | None:
    lib = _darwin_lib()
    if lib is None:
        return None
    mib = (ctypes.c_int * 3)(CTL_KERN, KERN_PROC, KERN_PROC_ALL)
    size = ctypes.c_size_t(0)
    if lib.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0 or size.value == 0:
        return None
    buf = ctypes.create_string_buffer(size.value + KINFO_PROC_SIZE * KINFO_EXTRA_SLOTS)
    size.value = len(buf)
    if lib.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
        return None
    raw = buf.raw[: size.value]
    return [_parse_darwin_kinfo(raw, offset) for offset in range(0, len(raw) - KINFO_PROC_SIZE + 1, KINFO_PROC_SIZE)]


def _darwin_inspect_process(pid: int) -> tuple[bool, ProcessRow | None]:
    lib = _darwin_lib()
    if lib is None:
        return False, None
    mib = (ctypes.c_int * 4)(CTL_KERN, KERN_PROC, KERN_PROC_PID, pid)
    buf = ctypes.create_string_buffer(KINFO_PROC_SIZE)
    size = ctypes.c_size_t(KINFO_PROC_SIZE)
    if lib.sysctl(mib, 4, buf, ctypes.byref(size), None, 0) != 0:
        return False, None
    if size.value < KINFO_PROC_SIZE:
        return True, None
    return True, _parse_darwin_kinfo(buf.raw, 0)


def _darwin_priority(pid: int) -> str | None:
    lib = _darwin_lib()
    if lib is None:
        return None
    buf = ctypes.create_string_buffer(PROC_TASKINFO_SIZE)
    filled = int(lib.proc_pidinfo(pid, PROC_PIDTASKINFO, 0, buf, PROC_TASKINFO_SIZE))
    if filled != PROC_TASKINFO_SIZE:
        return None
    priority = int(struct.unpack_from("<i", buf.raw, PROC_TASKINFO_PRIORITY_OFFSET)[0])
    return str(priority)


def _parse_darwin_procargs2(raw: bytes) -> str | None:
    """Parse 64-bit Darwin `KERN_PROCARGS2` bytes into `argv` without ever reading into `envp`.

    XNU lays out `KERN_PROCARGS2` as: int32 `argc`, NUL-terminated `exec_path`, zero-padding aligning `exec_path`
    (including its NUL terminator) up to a 64-bit pointer boundary, then `argc` NUL-terminated argument strings,
    followed by `envp`. Computing the exact aligned start of `argv[0]` preserves an empty `argv[0]` (`b"\\x00"`)
    instead of skipping it and reading `envp[0]` as an argument.
    """
    if len(raw) < PROCARGS_HEADER_BYTES:
        return None
    argc = int(struct.unpack_from("<i", raw, 0)[0])
    if argc <= 0:
        return None
    exec_end = raw.find(b"\x00", PROCARGS_HEADER_BYTES)
    if exec_end < 0:
        return None
    exec_with_nul = (exec_end - PROCARGS_HEADER_BYTES) + 1
    aligned = ((exec_with_nul + PTR_BYTES_64 - 1) // PTR_BYTES_64) * PTR_BYTES_64
    pos = PROCARGS_HEADER_BYTES + aligned
    if pos > len(raw) or any(byte != 0 for byte in raw[exec_end:pos]):
        return None
    args: list[str] = []
    for _ in range(argc):
        if pos >= len(raw):
            break
        end = raw.find(b"\x00", pos)
        if end < 0:
            break
        args.append(raw[pos:end].decode("utf-8", "replace"))
        pos = end + 1
    return " ".join(args) if any(args) else None


def _darwin_command_status(pid: int) -> tuple[str | None, int]:
    lib = _darwin_lib()
    if lib is None:
        return None, errno.ENOSYS
    mib = (ctypes.c_int * 3)(CTL_KERN, KERN_PROCARGS2, pid)
    size = ctypes.c_size_t(0)
    ctypes.set_errno(0)
    if lib.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0:
        return None, ctypes.get_errno() or errno.EIO
    if size.value < PROCARGS_HEADER_BYTES:
        return None, 0
    buf = ctypes.create_string_buffer(size.value)
    ctypes.set_errno(0)
    if lib.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
        return None, ctypes.get_errno() or errno.EIO
    return _parse_darwin_procargs2(buf.raw[: size.value]), 0


def _linux_clock() -> tuple[float, float] | None:
    try:
        clk_tck = float(os.sysconf("SC_CLK_TCK"))
    except (OSError, ValueError):
        return None
    if clk_tck <= 0:
        return None
    try:
        raw = Path("/proc/stat").read_bytes().decode("utf-8", "replace")
        for line in raw.splitlines():
            if line.startswith("btime "):
                return float(line.split()[1]), clk_tck
    except (OSError, ValueError, IndexError):
        return None
    return None


def _linux_stat_fields(pid: int) -> tuple[bool, list[str] | None]:
    try:
        raw = Path(f"/proc/{pid}/stat").read_bytes().decode("utf-8", "replace")
    except (FileNotFoundError, ProcessLookupError):
        return Path("/proc").is_dir(), None
    except OSError:
        return False, None
    rparen = raw.rfind(")")
    if rparen < 0:
        return False, None
    fields = raw[rparen + 2 :].split()
    if len(fields) < LINUX_STAT_MIN_FIELDS:
        return False, None
    return True, fields


def _linux_row_from_fields(
    pid: int, fields: list[str], clock: tuple[float, float] | None, uid: int | None = None
) -> ProcessRow | None:
    try:
        state = fields[0]
        ppid = int(fields[LINUX_STAT_PPID_INDEX])
        pgid = int(fields[LINUX_STAT_PGID_INDEX])
        start_ticks = int(fields[LINUX_STAT_START_INDEX])
    except (ValueError, IndexError):
        return None
    started = clock[0] + start_ticks / clock[1] if clock is not None else None
    return ProcessRow(pid=pid, ppid=ppid, pgid=pgid, state=state, started=started, uid=uid)


def _linux_euid(pid: int) -> int | None:
    """Effective UID for Linux `pid` from `/proc/<pid>/status` (accurate even for non-dumpable processes)."""
    try:
        raw = Path(f"/proc/{pid}/status").read_bytes()
    except OSError:
        return None
    # Split on literal LF only: Linux escapes LF inside `Name:`, whereas str.splitlines() also splits on CR/VT/FF/etc.
    for line in raw.split(b"\n"):
        if line.startswith(b"Uid:\t"):
            parts = line.decode("ascii", "ignore").split()
            if len(parts) >= LINUX_STATUS_UID_MIN_FIELDS:
                try:
                    return int(parts[LINUX_STATUS_EUID_INDEX])
                except ValueError:
                    return None
            return None
    return None


def _linux_inspect_process(pid: int) -> tuple[bool, ProcessRow | None]:
    ok, fields = _linux_stat_fields(pid)
    if not ok or fields is None:
        return ok, None
    row = _linux_row_from_fields(pid, fields, _linux_clock(), uid=_linux_euid(pid))
    return (True, row) if row is not None else (False, None)


def _linux_list_processes() -> list[ProcessRow] | None:
    proc = Path("/proc")
    if not proc.is_dir():
        return None
    clock = _linux_clock()
    rows: list[ProcessRow] = []
    try:
        entries = list(os.scandir(proc))
    except OSError:
        return None
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        ok, fields = _linux_stat_fields(pid)
        if not ok or fields is None:
            continue
        row = _linux_row_from_fields(pid, fields, clock, uid=_linux_euid(pid))
        if row is not None:
            rows.append(row)
    return rows


def _linux_priority(pid: int) -> str | None:
    ok, fields = _linux_stat_fields(pid)
    if not ok or fields is None:
        return None
    try:
        return str(int(fields[LINUX_STAT_PRIORITY_INDEX]))
    except (ValueError, IndexError):
        return None


def _linux_command_status(pid: int) -> tuple[str | None, int]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except PermissionError:
        return None, errno.EPERM
    except OSError as error:
        return None, error.errno or errno.EIO
    parts = [part.decode("utf-8", "replace") for part in raw.split(b"\x00") if part]
    return (" ".join(parts) if parts else None), 0


def _process_command_status(pid: int) -> tuple[str | None, int]:
    if sys.platform == "darwin":
        return _darwin_command_status(pid)
    if sys.platform.startswith("linux"):
        return _linux_command_status(pid)
    return None, errno.ENOSYS


def list_processes() -> list[ProcessRow] | None:
    """All processes from the OS kernel table, or None when unavailable on this platform."""
    if sys.platform == "darwin":
        return _darwin_list_processes()
    if sys.platform.startswith("linux"):
        return _linux_list_processes()
    return None


def try_inspect_process(pid: int) -> tuple[bool, ProcessRow | None]:
    """Inspect `pid` via the OS kernel table.

    Returns `(True, row)` when the process exists, `(True, None)` when it does not exist, and `(False, None)` when
    the kernel table is unavailable on this platform or denied.
    """
    if pid <= 0:
        return True, None
    if sys.platform == "darwin":
        return _darwin_inspect_process(pid)
    if sys.platform.startswith("linux"):
        return _linux_inspect_process(pid)
    return False, None


def process_state(pid: int) -> str:
    """Process `pid`'s state letters without invoking `/bin/ps`, empty when gone."""
    ok, row = try_inspect_process(pid)
    if ok:
        return row.state if row is not None else ""
    return "R" if os_kill_alive(pid) else ""


def process_alive(pid: int) -> bool:
    """Whether `pid` still runs: answers signal 0 and is not a zombie when the kernel table can tell."""
    if not os_kill_alive(pid):
        return False
    ok, row = try_inspect_process(pid)
    if ok:
        return row is not None and not row.state.startswith("Z")
    return True


def process_priority(pid: int) -> str | None:
    """Scheduling priority for `pid` from the kernel interface, or None when unavailable."""
    if sys.platform == "darwin":
        return _darwin_priority(pid)
    if sys.platform.startswith("linux"):
        return _linux_priority(pid)
    return None


def process_command(pid: int) -> str | None:
    """Command line for `pid` from the kernel interface, or None when unavailable."""
    cmd, _ = _process_command_status(pid)
    return cmd


def _read_command_settled(row: ProcessRow, caller_uids: frozenset[int]) -> tuple[bool, str | None]:
    """Read `row.pid`'s command line, settling transient fork/exec/exit races before failing closed.

    Always re-inspects the live process before skipping a denied read so PID reuse by a same-UID process cannot
    hide behind a stale snapshot UID. Returns `(True, cmd)` when inspection succeeded (`cmd` is `None` if the
    process exited, belongs to another user, or has empty arguments) and `(False, None)` when a live process
    could not be inspected.
    """
    for attempt in range(TRANSIENT_CMD_ATTEMPTS):
        cmd, err = _process_command_status(row.pid)
        if err == 0:
            return True, cmd
        ok, current = try_inspect_process(row.pid)
        if not ok:
            return False, None
        if current is None or current.state.startswith("Z"):
            return True, None
        if (
            current.uid is not None
            and current.uid not in caller_uids
            and current.started is not None
            and current.started == row.started
            and err in (errno.EPERM, errno.EACCES, errno.EINVAL)
        ):
            return True, None
        if err not in TRANSIENT_CMD_ERRNOS or attempt + 1 >= TRANSIENT_CMD_ATTEMPTS:
            return False, None
        time.sleep(TRANSIENT_CMD_DELAY_SECONDS)
    return False, None


def list_matching_pids(needles: list[str]) -> list[int] | None:
    """PIDs of live processes other than this one whose command line contains any of `needles`.

    Ownership is checked against the live kernel table's effective UID (`current.uid`) compared with both the
    caller's effective and real UIDs, never via signal permission or `/proc/<pid>` ownership. Returns `None` when
    the process table cannot be read, when this process's own arguments cannot be read, when any live same-UID
    (or unknown-UID) process fails argument inspection, or when any process fails with an unexpected error such as
    persistent `EIO`, so callers fail closed instead of mistaking an incomplete scan for zero matches.
    """
    patterns = [needle for needle in needles if needle]
    if not patterns:
        return None
    rows = list_processes()
    if rows is None:
        return None
    me = os.getpid()
    caller_uids = frozenset({os.geteuid(), os.getuid()})
    self_cmd, self_err = _process_command_status(me)
    if self_cmd is None or self_err != 0:
        return None
    found: list[int] = []
    for row in rows:
        if row.pid == me or row.state.startswith("Z"):
            continue
        ok, cmd = _read_command_settled(row, caller_uids)
        if not ok:
            return None
        if cmd is not None and any(needle in cmd for needle in patterns):
            found.append(row.pid)
    return found


def main(argv: list[str]) -> int:
    """CLI entry point for non-Python helpers when `/bin/ps` cannot be executed."""
    if argv == ["rows"]:
        rows = list_processes()
        if rows is not None:
            for row in rows:
                print(f"{row.pid} {row.pgid} {row.state}")
        return 0 if rows is not None else 1
    if len(argv) >= CLI_INFO_ARGC and argv[0] == "match":
        matched = list_matching_pids(argv[1:])
        if matched is not None:
            for pid in matched:
                print(pid)
        return 0 if matched is not None else 1
    if len(argv) == CLI_INFO_ARGC and argv[0] == "info":
        try:
            pid = int(argv[1])
        except ValueError:
            return 2
        ok, found = try_inspect_process(pid)
        if ok and found is not None:
            started = str(int(found.started)) if found.started is not None else ""
            print(f"{found.ppid} {found.pgid} {found.state} {started}".rstrip())
        return 0 if ok else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
