#!/usr/bin/env python3
"""Start one endpoint process and keep it as this program's child until the start ends.

The start path runs this program with the system's python3 and sends one command per line on stdin:

- `start` forks the endpoint command given as arguments, in a new session and process group. Answer: `{"pid": ...}`.
- `status` answers `{"exited": true}` once that process has exited.
- `handoff` lets the endpoint run on without signaling it. Answer: `{"handed_off": true}`.
- `stop`, the end of stdin, SIGTERM, SIGHUP or SIGINT end the group. Answer, when stdout is still open:
  `{"stopped": true}`.

The endpoint process stays this program's child, unreaped even after it exits, until the group has ended. While it is
unreaped the system keeps its process id and group id, so every signal here reaches only the group this start created.
The id is released only by the final waitpid, after the last signal.

A desktop start owns a unique launchd job instead of a child process group. Its launchd wrapper starts the endpoint
only while the attempt folder exists and unloads its own job at endpoint exit. Until handoff, this supervisor keeps the
start lock and revokes the attempt before unloading the job, even when bootstrap did not confirm whether it ran.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import json
import os
import re
import select
import shutil
import signal
import subprocess  # nosec B404
import sys
import time
from pathlib import Path
from typing import Any

_CORE_DIR = str(Path(__file__).resolve().parent)
if _CORE_DIR not in sys.path:
    sys.path.insert(0, _CORE_DIR)
import process_table  # noqa: E402

ROW_FIELDS = 3
PS_ATTEMPTS = 3
LAUNCHD_NOT_FOUND = 113
# macOS's <spawn.h>: replace the calling process instead of starting another one.
POSIX_SPAWN_SETEXEC = 0x0040
STOP_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
interrupted = False


class Start:
    """The endpoint process this program started: its process id, and the pipe that reports its new group."""

    def __init__(self) -> None:
        self.pid = 0
        self.ready = -1
        self.handed_off = False


def answer(**value: Any) -> None:
    print(json.dumps(value), flush=True)


def launchctl(tool: str, args: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603  # nosec B603
        [tool, *args], capture_output=True, text=True, timeout=timeout, check=False
    )


def launchctl_detail(result: subprocess.CompletedProcess[str]) -> str:
    return result.stderr.strip() or result.stdout.strip() or f"launchctl exited with {result.returncode}"


class DesktopStart:
    """The caller-side owner of a one-shot desktop launch until handoff."""

    def __init__(self, tool: str, target: str, folder: str) -> None:
        self.tool = tool
        self.target = target
        self.folder = Path(folder)
        self.owned = False
        self.submitted = False
        self.handed_off = False

    def start(self, data: str) -> None:
        request = json.loads(data)
        self.folder.mkdir(mode=0o700)
        self.owned = True
        plist = self.folder / "job.plist"
        with plist.open("x", encoding="utf-8") as stream:
            stream.write(request["plist"])
        remaining = (request["deadline"] - time.time() * 1000) / 1000
        if remaining <= 0:
            answer(error="the startup deadline passed before launchctl ran")
            return
        self.submitted = True
        try:
            result = launchctl(self.tool, ["bootstrap", self.target.rpartition("/")[0], str(plist)], remaining)
        except (OSError, subprocess.TimeoutExpired) as error:
            answer(error=str(error))
            return
        if result.returncode:
            answer(error=launchctl_detail(result))
        else:
            answer(started=True)

    def status(self) -> None:
        try:
            pid = int((self.folder / "pid").read_text(encoding="ascii"))
        except (FileNotFoundError, ValueError):
            pid = 0
        result = launchctl(self.tool, ["print", self.target], 2)
        # The wrapper records its child's status before removing the job, so a missing job can still have a status.
        try:
            record = json.loads((self.folder / "exit.json").read_text(encoding="ascii"))
            code = record.get("returncode") if isinstance(record, dict) else None
        except (FileNotFoundError, ValueError):
            code = None
        if type(code) is int:
            if code < 0:
                answer(pid=pid, exited=True, exit_signal=-code)
            else:
                answer(pid=pid, exited=True, exit_status=code)
        elif result.returncode == LAUNCHD_NOT_FOUND:
            answer(pid=pid, disappeared=True)
        elif result.returncode:
            answer(error=launchctl_detail(result))
        else:
            exit_code = re.search(r"^[ \t]*last exit code = ([0-9]+)[ \t]*$", result.stdout, re.MULTILINE)
            if "state = not running" in result.stdout and exit_code:
                answer(pid=pid, exited=True, exit_status=int(exit_code[1]))
            else:
                answer(pid=pid, exited=False)

    def revoke(self) -> None:
        if self.owned:
            with contextlib.suppress(FileNotFoundError):
                shutil.rmtree(self.folder)
            self.owned = False

    def handoff(self) -> None:
        self.revoke()
        self.handed_off = True

    def unload(self) -> None:
        deadline = time.monotonic() + 5
        try:
            result = launchctl(self.tool, ["bootout", self.target], 5)
            failure = launchctl_detail(result) if result.returncode else ""
        except (OSError, subprocess.TimeoutExpired) as error:
            failure = str(error)
        # launchctl can report success before launchd has removed the job.
        while True:
            found = launchctl(self.tool, ["print", self.target], 2)
            if found.returncode == LAUNCHD_NOT_FOUND:
                return
            if failure:
                raise RuntimeError(failure)
            if found.returncode:
                raise RuntimeError(launchctl_detail(found))
            if time.monotonic() >= deadline:
                raise RuntimeError(f"launchctl still lists {self.target} after bootout")
            time.sleep(0.05)

    def stop(self) -> None:
        # Revocation also stops a late bootstrap from starting an endpoint after a failed launchctl call.
        try:
            self.revoke()
        finally:
            if self.submitted:
                self.unload()

    def respond(self, command: str) -> bool:
        verb, _, arguments = command.partition(" ")
        try:
            if verb == "start" and not self.owned:
                self.start(arguments)
            elif verb == "status":
                self.status()
            elif verb == "handoff":
                self.handoff()
                answer(handed_off=True)
                return False
            else:
                raise ValueError(f"unknown command: {command}")
        except (OSError, subprocess.SubprocessError) as error:
            answer(error=str(error))
        return True


def desktop_job(tool: str, target: str, folder: str, argv: list[str]) -> int:
    """Run in the desktop session. The job uninstalls only itself, after the endpoint exits."""
    attempt = Path(folder)
    child = None
    try:
        if not attempt.is_dir():
            return 1
        child = subprocess.Popen(argv)  # noqa: S603  # nosec B603
        (attempt / "pid").write_text(str(child.pid), encoding="ascii")
        status = child.wait()
        # Handoff or cancellation may have removed the attempt. Do not recreate it or change the child's result.
        with contextlib.suppress(OSError):
            temporary = attempt / "exit.tmp"
            temporary.write_text(json.dumps({"returncode": status}), encoding="ascii")
            temporary.replace(attempt / "exit.json")
        return status
    finally:
        if child is not None and child.poll() is None:
            child.kill()
            child.wait()
        launchctl(tool, ["bootout", target], 5)


def processes() -> list[tuple[int, int, str]]:
    """Each process's id, group id and state, zombies included. Uses the OS kernel table first so restricted sandboxes
    that deny setuid `/bin/ps` never spin, then falls back to `/bin/ps`, and raises RuntimeError when neither source
    can be read."""
    kernel_rows = process_table.list_processes()
    if kernel_rows is not None:
        return [(row.pid, row.pgid, row.state) for row in kernel_rows]
    for _ in range(PS_ATTEMPTS):
        try:
            result = subprocess.run(  # nosec B603
                ["/bin/ps", "-A", "-o", "pid=,pgid=,stat="],
                capture_output=True,
                text=True,
                check=True,
            )
            rows = []
            for line in result.stdout.splitlines():
                fields = line.split()
                if len(fields) == ROW_FIELDS:
                    rows.append((int(fields[0]), int(fields[1]), fields[2]))
            return rows
        except PermissionError as error:
            raise RuntimeError("could not read the process table") from error
        except (OSError, subprocess.SubprocessError, ValueError):
            time.sleep(0.01)
    raise RuntimeError("could not read the process table")


def running(state: str) -> bool:
    """A process state other than none or zombie."""
    return bool(state) and not state.startswith("Z")


def child_exited(pid: int) -> bool:
    """Whether direct child `pid` has exited, without reaping it so its pid and process group stay reserved."""
    waitid = getattr(os, "waitid", None)
    p_pid = getattr(os, "P_PID", None)
    wexited = getattr(os, "WEXITED", None)
    wnohang = getattr(os, "WNOHANG", None)
    wnowait = getattr(os, "WNOWAIT", None)
    if (
        callable(waitid)
        and isinstance(p_pid, int)
        and isinstance(wexited, int)
        and isinstance(wnohang, int)
        and isinstance(wnowait, int)
    ):
        try:
            info = waitid(p_pid, pid, wexited | wnohang | wnowait)
        except ChildProcessError:
            return True
        except OSError:
            pass
        else:
            return info is not None and getattr(info, "si_pid", None) == pid
    ok, row = process_table.try_inspect_process(pid)
    if ok:
        return row is None or not running(row.state)
    table = processes()
    state = next((state for process, _, state in table if process == pid), "")
    return not running(state)


def end_group(pid: int, ready: int) -> None:
    """End the endpoint process and its group, wait until no member runs, then reap the process and so free its ids."""
    try:
        # Still this program's child, running or unreaped, so the id cannot name another process.
        os.kill(pid, signal.SIGKILL)
    except OSError as error:
        if error.errno not in (errno.ESRCH, errno.EPERM):
            raise
    # The child writes G once setsid has made its group, and the pipe closes when it execs or dies. With no G it
    # made no group and started nothing, so there is no group to signal.
    marker = b""
    while True:
        part = os.read(ready, 64)
        if not part:
            break
        marker += part
    os.close(ready)
    if marker == b"G":
        while True:
            try:
                table = processes()
            except RuntimeError:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(pid, signal.SIGKILL)
                raise
            if not any(group == pid and running(state) for _, group, state in table):
                break
            try:
                # The unreaped leader keeps this group id from being reused.
                os.killpg(pid, signal.SIGKILL)
            except OSError as error:
                # macOS answers EPERM for a group whose members are all zombies; the next scan decides.
                if error.errno not in (errno.ESRCH, errno.EPERM):
                    raise
            time.sleep(0.01)
    os.waitpid(pid, 0)


def exec_disclaimed(argv: list[str]) -> None:
    """Replace this process with `argv` as its own responsible process. Returns only by raising, when macOS cannot.

    macOS names one process as responsible for each program, by default the one that started Pi. The endpoint serves
    other sessions too, so neither it nor what it starts may count as a part of that program."""
    system = ctypes.CDLL(None)
    disclaim = system.responsibility_spawnattrs_setdisclaim
    attributes = ctypes.c_void_p()
    environment = [name + b"=" + value for name, value in os.environb.items()]
    failed = system.posix_spawnattr_init(ctypes.byref(attributes))
    failed = failed or system.posix_spawnattr_setflags(ctypes.byref(attributes), ctypes.c_short(POSIX_SPAWN_SETEXEC))
    failed = failed or disclaim(ctypes.byref(attributes), 1)
    if not failed:
        failed = system.posix_spawnp(
            None,
            os.fsencode(argv[0]),
            None,
            ctypes.byref(attributes),
            (ctypes.c_char_p * (len(argv) + 1))(*map(os.fsencode, argv), None),
            (ctypes.c_char_p * (len(environment) + 1))(*environment, None),
        )
    raise OSError(failed, os.strerror(failed))


def launch(argv: list[str]) -> tuple[int, int]:
    """Fork the endpoint command in a new session. Returns its process id and the read end of its group pipe."""
    ready, writer = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            os.close(ready)
            os.setsid()
            os.write(writer, b"G")
            os.close(writer)
            null = os.open(os.devnull, os.O_RDONLY)
            os.dup2(null, 0)
            os.close(null)
            os.dup2(2, 1)
            if sys.platform == "darwin":
                try:
                    exec_disclaimed(argv)
                except (AttributeError, OSError) as error:
                    os.write(2, f"the endpoint counts as a part of the program that started it: {error}\n".encode())
            os.execvp(argv[0], argv)  # noqa: S606  # nosec B606
        except BaseException as error:
            os.write(2, f"Python {argv[0]} could not run: {error}\n".encode(errors="replace"))
            os._exit(127)
    os.close(writer)
    return pid, ready


def interrupt(_number: int, _frame: Any) -> None:
    global interrupted  # noqa: PLW0603
    interrupted = True


def respond(start: Start | DesktopStart, command: str) -> bool:
    """Answer one command. False when the command ends this program."""
    if isinstance(start, DesktopStart):
        return start.respond(command)
    if command == "start" and not start.pid:
        start.pid, start.ready = launch(sys.argv[1:])
        answer(pid=start.pid)
        return True
    if command == "status" and start.pid:
        answer(exited=child_exited(start.pid))
        return True
    if command == "handoff" and start.pid:
        start.handed_off = True
        os.close(start.ready)
        answer(handed_off=True)
        return False
    raise ValueError(f"unknown command: {command}")


def serve(start: Start | DesktopStart, wake: int) -> None:
    """Read commands until one ends this program, stdin ends, or a stop signal arrives."""
    while not interrupted:
        readable, _, _ = select.select([sys.stdin, wake], [], [])
        if wake in readable:
            os.read(wake, 4096)
            continue
        command = sys.stdin.readline().strip()
        if not command or command == "stop" or not respond(start, command):
            return


def main() -> None:
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    if sys.argv[1:2] == ["--desktop-job"]:
        raise SystemExit(desktop_job(sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5:]))
    wake, writer = os.pipe()
    os.set_blocking(writer, False)
    signal.set_wakeup_fd(writer)
    for number in STOP_SIGNALS:
        signal.signal(number, interrupt)
    start: Start | DesktopStart = DesktopStart(*sys.argv[2:5]) if sys.argv[1:2] == ["--desktop-start"] else Start()
    try:
        serve(start, wake)
    finally:
        if not start.handed_off:
            for number in STOP_SIGNALS:
                signal.signal(number, signal.SIG_IGN)
            try:
                if isinstance(start, DesktopStart):
                    start.stop()
                elif start.pid:
                    end_group(start.pid, start.ready)
                with contextlib.suppress(BrokenPipeError):
                    answer(stopped=True)
            except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                with contextlib.suppress(BrokenPipeError):
                    answer(error=str(error))
        signal.set_wakeup_fd(-1)
        os.close(wake)
        os.close(writer)


if __name__ == "__main__":
    main()
