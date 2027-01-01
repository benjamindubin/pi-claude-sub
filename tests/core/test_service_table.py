"""The background service's table: script/setup --service, --revert-service and --uninstall from every combination of
what is installed, what is loaded, whose checkout it is, and how the endpoint's open turn behaves, plus a failing
bootout or bootstrap, a bootout that launchd finishes late or never, an instance launchd puts in place mid-drain, a
second setup arriving at each step, an endpoint start, a state folder or an uninstall that refuses, a setup killed
between unloading the old job and loading the new one, and a Pi window that starts while setup is between those steps.
Each row states what is on disk, what is loaded and what Pi does next; where a row starts a Pi window, what it did. A
setup that refuses, or finds nothing to do, changes nothing on disk; an uninstall keeps the state folder only when
another checkout's service writes it. service-table.txt holds the stated rows; write it again after a change of the
rules with `python3 -B -m tests.core.test_service_table --write`, and read its diff. The concurrency rows cover two
explicit service commands. They do not cover plain setup racing an explicit service command.

launchd and the endpoints are tests/core/fake_launchd.py: bootstrap starts an endpoint from the plist's arguments,
bootout stops it, and an on-demand endpoint exits once it is draining with no open turn, as the real ones do. A Pi
window is tests/core/pi_window.mjs, the extension's own start."""

from __future__ import annotations

import contextlib
import json
import os
import plistlib
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import unittest
from dataclasses import dataclass, fields
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

from tests.core import fake_launchd
from tests.core.support import CONFIG, ENV_PREFIX, ROOT, pid_alive
from tests.core.temp_folders import temp_folder
from tests.core.test_setup import (
    SetupFixture,
    clone_current,
    install_record,
    needs_launchd,
    pin_another_dependency,
    script,
)

sys.path.insert(0, str(ROOT / "endpoint" / "core"))

import provider_core

FAKE = Path(__file__).resolve().parent / "fake_launchd.py"
TABLE = Path(__file__).resolve().parent / "service-table.txt"
LABEL = f"{CONFIG['package']}.endpoint"
WAIT = 2  # short serviceExitTimeoutSeconds only for rows that expect the wait to expire
DEFAULT_WAIT = 86400  # shipped default serviceExitTimeoutSeconds


@dataclass(frozen=True)
class Row:
    command: str  # "service", "revert" or "uninstall"
    plist: str  # "absent"; "same" as setup writes now; "different", with another port; "moved", another state folder
    loaded: str  # "no"; "matching" the plist; "not-matching", loaded with another port before the plist changed
    owner: str  # "this" checkout, or "another" one, by the package folder the plist names
    turn: str  # the open turn of the endpoint now serving: "none", one that "ends", or one that "outlasts" the wait
    fails: str = "nothing"  # "bootout" or "bootstrap" fails
    second: str = "none"  # a second setup of the same command arrives at "drain", "bootout" or "bootstrap"
    # "start": a live Pi holds the endpoint's start lock; "state": the state folder is read-only; "lock": a live
    # uninstall holds the state folder's setup lock, and the state folder does not exist
    refuses: str = "nothing"
    # how launchd's bootout ends: at once ("prompt"), "late", or "never"; or launchd "replaces" the service's endpoint
    # with a new instance once it is asked to drain
    launchd: str = "prompt"
    killed: str = "no"  # setup is killed with SIGKILL "after-bootout", or at "bootstrap", before the plist is loaded
    window: str = "none"  # a Pi window starts "after-bootout", or at "bootstrap", while setup waits there

    def name(self) -> str:
        return " ".join(getattr(self, each.name) for each in fields(self))


def state_rows() -> list[Row]:
    """Every combination of what is installed, loaded and whose, and of the open turn, for --service and --revert."""
    table: list[Row] = []
    for command in ("service", "revert"):
        for plist in ("absent", "same", "different"):
            for loaded in ("no", "matching", "not-matching"):
                for owner in ("this", "another"):
                    # A job loaded from a plist needs that plist; another checkout is told by its plist.
                    if plist == "absent" and (loaded == "matching" or owner == "another"):
                        continue
                    table += [Row(command, plist, loaded, owner, turn) for turn in ("none", "ends", "outlasts")]
    return table


def event_rows() -> list[Row]:
    """A failing launchctl step, a second setup arriving at each step, a refusal, and uninstall."""
    table = [
        Row(c, p, "matching", "this", "none", fails="bootout")
        for c in ("service", "revert")
        for p in ("same", "different")
    ]
    table.append(Row("service", "absent", "no", "this", "none", fails="bootstrap"))
    table += [
        Row("service", p, loaded, "this", "none", fails="bootstrap")
        for p in ("same", "different")
        for loaded in ("no", "matching")
    ]
    table += [
        Row("service", "different", "matching", "this", "ends", second=step)
        for step in ("drain", "bootout", "bootstrap")
    ]
    table += [Row("revert", "same", "matching", "this", "ends", second=step) for step in ("drain", "bootout")]
    table.append(Row("service", "absent", "no", "this", "ends", second="drain"))
    # launchctl bootout returns before launchd has finished: with a port change, with a state folder change on the same
    # port, and for a removal; or it never finishes.
    table += [
        Row("service", p, "matching", "this", "none", launchd=late)
        for late in ("late", "never")
        for p in ("different", "moved")
    ]
    table += [Row("revert", "same", "matching", "this", "none", launchd=late) for late in ("late", "never")]
    table += [
        Row("service", "different", "matching", "this", "ends", launchd="replaces"),
        Row("revert", "same", "matching", "this", "ends", launchd="replaces"),
    ]
    # A setup killed between unloading the old job and loading the new one: the plist, and no job.
    table += [
        Row("service", "different", "matching", "this", "none", killed=step) for step in ("after-bootout", "bootstrap")
    ]
    table.append(Row("revert", "same", "matching", "this", "none", killed="after-bootout"))
    # A Pi window that starts while setup is between those steps.
    table += [
        Row("service", "different", "matching", "this", "none", window=step) for step in ("after-bootout", "bootstrap")
    ]
    table.append(Row("service", "absent", "no", "this", "none", window="bootstrap"))
    table.append(Row("revert", "same", "matching", "this", "none", window="after-bootout"))
    for refuses in ("start", "state", "lock"):
        table.append(Row("service", "different", "matching", "this", "none", refuses=refuses))
        table.append(Row("service", "absent", "no", "this", "none", refuses=refuses))
    table += [Row("uninstall", "different", "matching", owner, "none") for owner in ("this", "another")]
    return table


def rows() -> list[Row]:
    return state_rows() + event_rows()


@dataclass(frozen=True)
class Outcome:
    code: int
    plist: str  # "absent"; "current", as setup writes it now; or the "old" one it found
    loaded: str  # "nothing", "the old job" or "the new job"
    pi: str  # what the next Pi window does
    second: str = ""  # the second setup's answer, when one arrived
    disk: str = ""  # "disk unchanged" where the row states it; for uninstall, what is left of the state folder
    cut: str = ""  # the open turns an unload cut off: none, in every row
    window: str = ""  # what the Pi window did, where the row starts one: during setup, or after the kill

    def text(self) -> str:
        parts = [f"exit {self.code}", f"plist {self.plist}", f"loaded {self.loaded}", f"Pi {self.pi}"]
        if self.second:
            parts.append(f"second setup {self.second}")
        if self.disk:
            parts.append(self.disk)
        if self.cut:
            parts.append(f"cut {self.cut}")
        if self.window:
            parts.append(f"window {self.window}")
        return ", ".join(parts)


def pi_next(row: Row, plist: str, loaded: str) -> str:
    """What the next Pi window does with this disk and launchd state."""
    if plist == "absent":
        return "starts an endpoint on demand" if loaded == "nothing" else "starts an endpoint beside a loaded job"
    if row.owner == "another" and plist == "old":
        # The other checkout's plist names the port only in the rows with the same port.
        return (
            "refuses: another checkout's service holds the port"
            if row.plist == "same"
            else "starts an endpoint on demand"
        )
    if loaded == "nothing":
        # launchd has not loaded the plist, so no service runs: Pi starts an endpoint on demand, under the start lock.
        return "starts an endpoint on demand"
    if loaded == "the old job" and row.loaded == "not-matching":
        return "uses a job that runs other arguments than its plist"
    return "uses the service"


def refused(row: Row) -> bool:
    """Whether setup refuses before any change: a refusal, another checkout's service, a job loaded from a plist that
    changed since, or a job with no plist."""
    return row.command != "uninstall" and (
        row.refuses != "nothing"
        or row.owner == "another"
        or row.loaded == "not-matching"
        or (row.plist == "absent" and row.loaded != "no")
    )


def nothing_to_do(row: Row) -> bool:
    """Whether setup finds the service as asked: installed and loaded, or neither."""
    return not refused(row) and (
        (row.command == "service" and row.loaded == "matching" and row.plist == "same")
        or (row.command == "revert" and row.loaded == "no" and row.plist == "absent")
    )


def expect(row: Row) -> Outcome:
    """The rules: refuse before any change; then drain, unload, wait until launchd has unloaded the job and its endpoint
    has let go of a port the new job takes, wait for the port, write and load; a failure from the first change on leaves
    the old service loaded, or no service and no plist. A refusal and a setup with nothing to do change nothing on disk.
    Uninstall keeps the state folder another checkout's service writes, and removes it otherwise."""
    before_plist = (
        "absent" if row.plist == "absent" else "current" if row.plist == "same" and row.owner == "this" else "old"
    )
    before_loaded = "nothing" if row.loaded == "no" else "the old job"
    second = "refused: another setup is changing the service" if row.second != "none" else ""
    disk = "disk unchanged" if refused(row) or nothing_to_do(row) else ""
    # The Pi window waits behind setup's start lock and then uses the service setup loads; a removal holds no start
    # lock and leaves no service, so the window starts its own endpoint.
    window = ""
    if row.killed != "no":
        window = "starts an endpoint on demand"
    elif row.window != "none":
        got = "starts an endpoint on demand" if row.command == "revert" else "uses the service"
        window = f"began while setup ran, then {got}"
    if row.killed != "no":
        # Killed: the job is unloaded, and the plist is the old one, or the new one when it was written.
        code, plist, loaded = -9, "current" if row.killed == "bootstrap" else before_plist, "nothing"
    elif row.command == "uninstall":
        # Another checkout's service is left as it is, with the state folder it writes; this checkout's is removed.
        code, plist, loaded = (0, before_plist, before_loaded) if row.owner == "another" else (0, "absent", "nothing")
        disk = "state folder kept" if row.owner == "another" else "state folder removed"
    elif refused(row) or nothing_to_do(row):
        code, plist, loaded = (1 if refused(row) else 0), before_plist, before_loaded
    elif row.loaded == "matching" and (row.turn == "outlasts" or row.fails == "bootout" or row.launchd == "never"):
        code, plist, loaded = 1, before_plist, before_loaded  # the old service stays loaded
    elif row.command == "revert":
        code, plist, loaded = 0, "absent", "nothing"
    elif (row.loaded == "no" and row.turn == "outlasts") or row.fails == "bootstrap":
        # The on-demand endpoint keeps the port (it holds it only when no job was loaded), or the load fails.
        code, plist, loaded = 1, "absent", "nothing"
    else:
        code, plist, loaded = 0, "current", "the new job"
    return Outcome(code, plist, loaded, pi_next(row, plist, loaded), second, disk, "", window)


def stated() -> str:
    return "".join(f"{row.name()}: {expect(row).text()}\n" for row in rows())


@needs_launchd
class ServiceFixture(SetupFixture):
    """A test home with the fake launchd world, this checkout's plist as setup writes it now, and the ways to arrange
    a row and observe what setup did."""

    maxDiff = None

    def setUp(self) -> None:
        super().setUp()
        self.python_reads_usage()
        self.world = self.home / "launchd"
        self.world.mkdir()
        script(self.home / "bin" / "launchctl", f'exec "{sys.executable}" -B "{FAKE}" launchctl "$@"')
        self.env["FAKE_LAUNCHD_WORLD"] = str(self.world)
        self.settings = Path(self.env["PI_CODING_AGENT_DIR"]) / f"{CONFIG['package']}.json"
        self.settings.write_text(json.dumps({"docsTrim": True}))
        self.plist = self.home / "LaunchAgents" / f"{LABEL}.plist"
        self.state = Path(self.env[f"{ENV_PREFIX}_STATE_DIR"])
        self.moved = self.home / "state-moved"
        self.state_lock = Path(f"{os.path.realpath(self.state)}.lock")
        self.other = self.home / "other-checkout"
        (self.other / "endpoint").mkdir(parents=True)
        # Setup writes these ports into the plist and the environment before an endpoint binds them, so the test
        # cannot hold them from the pick to the bind, as a test that binds a port itself does (on port 0). A port
        # another socket takes in that gap stops the run where an endpoint starts: start_endpoint checks that its
        # endpoint answers, and names the port.
        self.port = self.free_port()
        self.old_port = self.free_port()
        self.edited_port = self.free_port()
        # A Pi window's endpoint, when it starts one, is the fake endpoint.
        script(
            self.home / "bin" / "pi-python",
            f'[ "$2" = serve ] && exec "{sys.executable}" -B "{FAKE}" endpoint --port "$4"'
            f' --root "$(dirname "$(dirname "$1")")" --state "${ENV_PREFIX}_STATE_DIR"\n'
            f'exec "{self.home / "bin" / "python"}" "$@"',
        )
        self.pids: list[int] = []
        self.procs: list[subprocess.Popen[bytes]] = []
        self.addCleanup(self.clear)
        # What setup writes now, from a first install in an empty world.
        first = self.setup(self.port, "--service")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.desired_default = self.plist.read_bytes()
        self.desired_wait = self.desired_default.replace(
            f"<key>ExitTimeOut</key>\n\t<integer>{DEFAULT_WAIT}</integer>".encode(),
            f"<key>ExitTimeOut</key>\n\t<integer>{WAIT}</integer>".encode(),
            1,
        )
        self.assertEqual(plistlib.loads(self.desired_wait)["ExitTimeOut"], WAIT)
        self.desired = self.desired_default
        self.clear()

    def set_wait(self, seconds: int | None) -> None:
        """Set serviceExitTimeoutSeconds for the next setup run and align self.desired's ExitTimeOut."""
        if seconds is None:
            self.settings.write_text(json.dumps({"docsTrim": True}))
            self.desired = self.desired_default
        else:
            self.settings.write_text(json.dumps({"docsTrim": True, "serviceExitTimeoutSeconds": seconds}))
            if seconds == WAIT:
                self.desired = self.desired_wait

    def clear(self) -> None:
        """An empty world: no endpoint, no job, no plist, no state folder."""
        endpoints = self.world / "endpoints"
        if endpoints.exists():
            self.pids += [int(line) for line in endpoints.read_text().split()]
        loaded = self.world / "loaded.json"
        if loaded.exists():
            self.pids.append(int(json.loads(loaded.read_text())["pid"]))
        pids = set(self.pids)
        for pid in pids:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        for proc in self.procs:
            proc.kill()
            proc.wait()
        # Reaping the supervisor does not reap its worker. Finish stopping both before reusing the same port.
        while {pid for pid in pids if pid_alive(pid)}:
            time.sleep(0.02)
        self.pids.clear()
        self.procs.clear()
        for each in self.world.iterdir():
            each.unlink()
        self.plist.unlink(missing_ok=True)
        for folder in (self.state, self.moved):
            if folder.exists():
                folder.chmod(0o700)
                shutil.rmtree(folder)
        shutil.rmtree(self.state_lock, ignore_errors=True)
        # A killed setup leaves its lock beside the plist.
        shutil.rmtree(f"{self.plist}.lock", ignore_errors=True)

    def variant(self, port: int, owner: str, state: Path | None = None) -> bytes:
        job = plistlib.loads(self.desired)
        args = job["ProgramArguments"]
        args[args.index("--port") + 1] = str(port)
        if state is not None:
            args[args.index("--state-dir") + 1] = str(state)
        if owner == "another":
            args[1] = str(self.other / "endpoint" / "endpoint.py")
            job["WorkingDirectory"] = str(self.other)
        return plistlib.dumps(job)

    def start_endpoint(self, args: list[str], service: bool) -> int:
        port = int(args[args.index("--port") + 1])
        root = os.path.realpath(os.path.dirname(os.path.dirname(args[1])))
        state = os.path.realpath(args[args.index("--state-dir") + 1])
        os.environ["FAKE_LAUNCHD_WORLD"] = str(self.world)
        proc = fake_launchd.start_endpoint(port, root, state, service)
        self.procs.append(proc)
        pid = proc.pid
        self.assertTrue(fake_launchd.answers(port), f"the fake endpoint on {port} did not start")
        return pid

    def arrange(self, row: Row) -> tuple[bytes | None, dict[str, Any] | None]:
        (self.world / "turn").write_text(row.turn)
        plist = None
        if row.plist != "absent":
            plist = self.variant(
                self.old_port if row.plist == "different" else self.port,
                row.owner,
                self.moved if row.plist == "moved" else None,
            )
            if row.owner == "this" and row.plist == "same":
                plist = self.desired
            self.plist.write_bytes(plist)
        loaded = None
        if row.loaded != "no":
            source = plistlib.loads(plist if plist is not None else self.desired)
            args = list(source["ProgramArguments"])
            if row.loaded == "not-matching":
                args[args.index("--port") + 1] = str(self.edited_port)
            pid = self.start_endpoint(args, True)
            env = {str(k): str(v) for k, v in (source.get("EnvironmentVariables") or {}).items()}
            loaded = {"program": args[0], "args": args, "pid": pid, "env": env}
            (self.world / "loaded.json").write_text(json.dumps(loaded))
        else:
            self.start_endpoint(plistlib.loads(self.desired)["ProgramArguments"], False)
        self.arrange_launchd(row)
        if row.command == "uninstall":
            # What an endpoint leaves in its state folder.
            for name, data in self.state_files().items():
                (self.state / name).parent.mkdir(parents=True, exist_ok=True)
                (self.state / name).write_bytes(data)
        if row.second != "none":
            flag = "--service" if row.command == "service" else "--revert-service"
            command = ["node", str(ROOT / "script" / "setup.mjs"), flag]
            spec = {"command": command, "env": {**self.env, f"{ENV_PREFIX}_PORT": str(self.port)}}
            (self.world / f"second-at-{row.second}").write_text(json.dumps(spec))
        if row.refuses == "start":
            start = provider_core.process_start(os.getpid())
            record = {"pid": os.getpid(), "start": start, "at": int(time.time() * 1000), "token": secrets.token_hex(8)}
            self.state.mkdir(parents=True, exist_ok=True)
            (self.state / "endpoint.lock").write_text(json.dumps(record))
        if row.refuses == "state":
            self.state.mkdir(parents=True, exist_ok=True)
            self.state.chmod(0o500)
        if row.refuses == "lock":
            start = provider_core.process_start(os.getpid())
            self.state_lock.mkdir()
            owner = {"pid": os.getpid(), "start": start, "kind": "uninstall"}
            (self.state_lock / f"{secrets.token_hex(8)}.json").write_text(json.dumps(owner))
        return plist, loaded

    def arrange_launchd(self, row: Row) -> None:
        """How launchctl's steps fail or end in this row."""
        if row.fails != "nothing":
            (self.world / f"fail-{row.fails}").touch()
        if row.launchd in ("late", "never"):
            (self.world / f"bootout-{row.launchd}").touch()
        if row.launchd == "replaces":
            (self.world / "replace-on-drain").touch()
        if row.killed != "no":
            (self.world / f"kill-at-{row.killed}").touch()
        if row.window != "none":
            spec = {"command": self.window_command(), "env": self.window_env()}
            (self.world / f"window-at-{row.window}").write_text(json.dumps(spec))

    def window_command(self) -> list[str]:
        return ["node", str(ROOT / "tests" / "core" / "pi_window.mjs")]

    def window_env(self) -> dict[str, str]:
        """A Pi window's environment: this home, the setup's port, and the fake endpoint as its Python."""
        return {
            **self.env,
            f"{ENV_PREFIX}_PORT": str(self.port),
            f"{ENV_PREFIX}_PYTHON": str(self.home / "bin" / "pi-python"),
        }

    def window_did(self, line: str, setup_ended: float | None = None) -> str:
        """What a Pi window did, from its line of output; with `setup_ended`, whether it began before setup ended."""
        try:
            done = json.loads(line)
        except ValueError:
            return f"printed {line.strip()[:80]!r}"
        got = (
            f"failed: {done['error'][:100]}"
            if "error" in done
            else "uses the service"
            if done["service"]
            else "starts an endpoint on demand"
        )
        if setup_ended is None:
            return got
        when = "began while setup ran" if done["started"] < setup_ended else "began after setup ended"
        return f"{when}, then {got}"

    def window(self, row: Row, setup_ended: float) -> str:
        """What the row's Pi window did: the one that started during setup, or one started now, after the kill."""
        if row.killed != "no":
            done = subprocess.run(  # nosec B603
                self.window_command(), env=self.window_env(), capture_output=True, text=True, check=False
            )
            return self.window_did(done.stdout)
        if row.window == "none":
            return ""
        out = self.world / "window.out"
        pid_file = self.world / "window.pid"
        # Setup has already exited; if the window hook never ran, report that immediately instead of waiting forever.
        if not (out.exists() or pid_file.exists()):
            return self.window_did("", setup_ended)
        while not (out.exists() and out.read_text().strip()):
            if pid_file.exists():
                pid = int(pid_file.read_text().strip())
                if not pid_alive(pid):
                    break
            time.sleep(0.05)
        return self.window_did(out.read_text() if out.exists() else "", setup_ended)

    def state_files(self) -> dict[str, bytes]:
        """The files an uninstall row puts in the state folder: the endpoint's log, holds, model list and usage."""
        return {
            "endpoint.log": b"a line of the endpoint's log\n",
            "holders.json": json.dumps({"holders": []}).encode(),
            f"catalog/{CONFIG['provider']}.json": b"{}",
            "usage.json": b"{}",
        }

    def state_left(self) -> str:
        """What an uninstall left of the state folder."""
        if not self.state.exists():
            return "state folder removed"
        kept = all(
            (self.state / name).is_file() and (self.state / name).read_bytes() == data
            for name, data in self.state_files().items()
        )
        return "state folder kept" if kept else "state folder changed"

    def observe(
        self,
        row: Row,
        plist: bytes | None,
        loaded: dict[str, Any] | None,
        code: int,
        *,
        before: dict[str, tuple[Any, ...]],
        setup_ended: float,
    ) -> Outcome:
        now = self.plist.read_bytes() if self.plist.exists() else None
        plist_state = (
            "absent" if now is None else "current" if now == self.desired else "old" if now == plist else "other"
        )
        loaded_file = self.world / "loaded.json"
        job = json.loads(loaded_file.read_text()) if loaded_file.exists() else None
        if job is None:
            loaded_state = "nothing"
        elif loaded is not None and job["pid"] == loaded["pid"]:
            loaded_state = "the old job"
        elif job["args"] == plistlib.loads(self.desired)["ProgramArguments"]:
            loaded_state = "the new job"
        else:
            loaded_state = "another job"
        second = ""
        log = self.world / "second.jsonl"
        if log.exists():
            answers = [json.loads(line) for line in log.read_text().splitlines()]
            second = "; ".join(
                "refused: another setup is changing the service"
                if each["code"] != 0 and "Another setup is changing the background service" in each["out"]
                else f"exit {each['code']}: {each['out'].strip().splitlines()[-1] if each['out'].strip() else ''}"
                for each in answers
            )
        elif row.second != "none":
            second = "never ran"
        disk = ""
        if row.command == "uninstall":
            disk = self.state_left()
        elif refused(row) or nothing_to_do(row):
            after = self.listing(self.world)
            changed = sorted(
                [f"+{key}" for key in after.keys() - before.keys()]
                + [f"-{key}" for key in before.keys() - after.keys()]
                + [f"~{key}" for key in before.keys() & after.keys() if before[key] != after[key]]
            )
            disk = "disk unchanged" if not changed else f"disk changed: {' '.join(changed[:6])}"
        cut_file = self.world / "cut"
        cut = " ".join(cut_file.read_text().split("\n")).strip() if cut_file.exists() else ""
        return Outcome(
            code,
            plist_state,
            loaded_state,
            pi_next(row, plist_state, loaded_state),
            second,
            disk,
            cut,
            self.window(row, setup_ended),
        )

    def run_row(self, row: Row) -> tuple[Outcome, str]:
        self.clear()
        # Shorten serviceExitTimeoutSeconds only for rows that test timeout expiry.
        self.set_wait(WAIT if (row.turn == "outlasts" or row.launchd == "never") else None)
        plist, loaded = self.arrange(row)
        before = self.listing(self.world)
        flag = {"service": "--service", "revert": "--revert-service", "uninstall": "--uninstall"}[row.command]
        done = self.setup(self.port, flag)
        setup_ended = time.time() * 1000
        outcome = self.observe(row, plist, loaded, done.returncode, before=before, setup_ended=setup_ended)
        return outcome, done.stdout + done.stderr


class ServiceTableTest(ServiceFixture):
    def test_the_table_is_stated_once_per_row(self) -> None:
        names = [row.name() for row in rows()]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(TABLE.read_text(), stated(), "write the table again and read the diff")

    def test_every_row_gives_its_stated_outcome(self) -> None:
        differ = []
        for row in rows():
            got, printed = self.run_row(row)
            want = expect(row)
            if got != want:
                differ.append(f"{row.name()}\n  stated: {want.text()}\n  got:    {got.text()}\n  printed: {printed!r}")
        self.assertEqual(differ, [], f"{len(differ)} of {len(rows())} rows differ")

    def test_clearing_waits_for_a_service_worker_to_release_its_port(self) -> None:
        args = plistlib.loads(self.desired)["ProgramArguments"]
        supervisor = self.start_endpoint(args, True)
        (worker,) = {int(line) for line in (self.world / "endpoints").read_text().splitlines()} - {supervisor}
        kill = os.kill
        pending = False

        def defer_worker_exit(pid: int, sig: int) -> None:
            # The worker can still be alive after SIGKILL returns and its supervisor has exited.
            nonlocal pending
            if pid == worker:
                if sig == signal.SIGKILL:
                    pending = True
                    return
                if sig == 0 and pending:
                    kill(worker, signal.SIGKILL)
                    pending = False
            kill(pid, sig)

        try:
            with patch.object(os, "kill", defer_worker_exit):
                self.clear()
            self.assertFalse(fake_launchd.answers(self.port), "the old worker still answers on the next row's port")
        finally:
            if pending:
                with contextlib.suppress(ProcessLookupError):
                    kill(worker, signal.SIGKILL)

    def test_failures_and_refusals_say_what_is_left(self) -> None:
        cases = {
            Row("service", "absent", "no", "this", "outlasts"): "No service is loaded and no plist is installed",
            Row(
                "service", "different", "matching", "this", "none", fails="bootstrap"
            ): "No service is loaded and no plist",
            Row("service", "different", "matching", "this", "none", fails="bootout"): "The service stays loaded.",
            Row("service", "different", "matching", "this", "outlasts"): "The service stays loaded.",
            Row("service", "different", "not-matching", "this", "none"): "runs other arguments than its plist",
            Row("service", "different", "matching", "this", "none", refuses="start"): "The endpoint is starting.",
            Row("service", "absent", "no", "this", "none", refuses="lock"): "An uninstall of",
            Row("service", "absent", "no", "this", "none", refuses="state"): "not writable. Nothing changed",
            Row("service", "different", "matching", "this", "none", launchd="never"): "had not stopped after",
            Row("uninstall", "different", "matching", "another", "none"): "belongs to another checkout, so uninstall",
        }
        for row, words in cases.items():
            with self.subTest(row=row.name()):
                _, printed = self.run_row(row)
                self.assertIn(words, printed)
        # Uninstall says which folder it keeps, and whose service writes it.
        _, printed = self.run_row(Row("uninstall", "different", "matching", "another", "none"))
        self.assertIn(
            f"Kept {self.state}: the background service of another checkout, {self.other}, writes it.", printed
        )
        self.assertNotIn(f"Removed {self.state}", printed)

    def test_a_launchctl_that_tells_nothing_stops_setup_and_changes_nothing(self) -> None:
        """Only exit 0 (loaded) and launchd's not-found code (not loaded) are answers. A launchctl ended by a signal or
        exiting with another code tells nothing: setup stops before any change, and --check says the load status is
        unknown."""
        fake = f'exec "{sys.executable}" -B "{FAKE}" launchctl "$@"'
        for body, why in (("kill -9 $$", "launchctl ended by SIGKILL"), ("exit 1", "launchctl exited with 1")):
            for flag in ("--service", "--revert-service"):
                with self.subTest(launchctl=why, flag=flag):
                    self.clear()
                    self.arrange(Row("service", "different", "matching", "this", "none"))
                    script(self.home / "bin" / "launchctl", body)
                    try:
                        before = self.listing(self.world)
                        done = self.setup(self.port, flag)
                        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                        self.assertIn(
                            f"Could not check the background service with launchctl ({why}). Nothing changed.",
                            done.stdout,
                        )
                        self.assertEqual(self.listing(self.world), before)
                        self.assertIn("load status unknown", self.setup(self.port, "--check").stdout)
                    finally:
                        script(self.home / "bin" / "launchctl", fake)

    def test_plain_setup_updates_on_demand_without_a_plist_when_launchctl_fails(self) -> None:
        (self.world / "stale-code").touch()
        self.arrange(Row("service", "absent", "no", "this", "none"))
        script(self.home / "bin" / "launchctl", "exit 1")

        done = self.setup(self.port)

        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("Stopped the running endpoint; the next request starts the new version.", done.stdout)
        self.assertEqual([item["port"] for item in self.read_drains()], [self.port])
        self.assertFalse(self.plist.exists())

    def test_unclear_launchctl_does_not_let_plain_setup_drain_a_service_without_a_plist(self) -> None:
        (self.world / "stale-code").touch()
        self.arrange(Row("service", "absent", "matching", "this", "none"))
        script(self.home / "bin" / "launchctl", "exit 1")

        done = self.setup(self.port)

        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("load status unknown", done.stdout)
        self.assertEqual(self.read_drains(), [])
        self.assertTrue(fake_launchd.answers(self.port))

    def test_plain_setup_does_not_drain_a_service_that_answers_after_the_first_probe(self) -> None:
        for delegated in (False, True):
            with self.subTest(delegated=delegated):
                self.clear()
                (self.world / "stale-code").touch()
                self.arrange(Row("service", "absent", "matching", "this", "none"))
                script(self.home / "bin" / "launchctl", "exit 1")
                (self.world / "timeout-next-status").touch()
                (self.world / "refuse-drain").touch()
                if delegated:
                    self.env["PI_DELEGATED_RUN"] = "1"

                done = self.setup(self.port)

                self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertTrue((self.world / "timeout-next-status.taken").exists(), done.stdout)
                self.assertEqual(self.read_drains(), [], done.stdout)
                self.assertIn("load status unknown", done.stdout)
                self.assertIn("Service readiness: not confirmed.", done.stdout)
                self.assertTrue(fake_launchd.answers(self.port))

    def test_an_unload_waits_for_the_old_endpoint_to_leave_its_port(self) -> None:
        """launchd reports a job gone before its endpoint has stopped. Setup waits for both before it goes on, so an
        uninstall never asks the endpoint launchd is stopping to drain, and finds no endpoint to keep the state folder
        for."""
        # The short timeout belongs to tests that expect it to expire. These rows check the order of events.
        self.settings.write_text(json.dumps({"docsTrim": True}))
        for row in (
            Row("uninstall", "same", "matching", "this", "none", launchd="late"),
            Row("revert", "same", "matching", "this", "none", launchd="late"),
            Row("service", "different", "matching", "this", "none", launchd="late"),
        ):
            with self.subTest(row=row.name()):
                outcome, printed = self.run_row(row)
                self.assertEqual(outcome.code, 0, printed)
                self.assertTrue((self.world / "bootout-late-job.json.taken").exists(), printed)
                self.assertFalse((self.world / "drained-after-unload").exists(), printed)
                if row.command == "uninstall":
                    self.assertEqual(outcome.disk, "state folder removed", printed)

    def test_an_install_judges_this_checkouts_service_by_launchd(self) -> None:
        """An install leaves the endpoint to a service launchd has loaded, which restarts it after its files change. A
        plist launchd has not loaded runs nothing, so the install says so and replaces the on-demand endpoint, as for no
        plist. node_modules holds what package-lock.json pins, so neither runs npm ci."""
        npm_calls = self.home / "npm-calls"
        script(self.home / "bin" / "npm", f'echo "$@" >> "{npm_calls}"')
        for loaded, said, drained in (
            ("matching", "Background service: Setup leaves the loaded job in place.", False),
            ("no", "Background service: The service plist is installed, but launchd has not loaded the job", True),
        ):
            with self.subTest(loaded=loaded):
                self.clear()
                npm_calls.unlink(missing_ok=True)
                self.arrange(Row("service", "same", loaded, "this", "none"))
                (self.world / "requests.log").unlink(missing_ok=True)
                done = self.setup(self.port)
                self.assertIn(said, done.stdout)
                self.assertFalse(npm_calls.exists(), "npm ci runs only when node_modules differs from the lock")
                log = self.world / "requests.log"
                drains = [
                    line
                    for line in (log.read_text().splitlines() if log.exists() else [])
                    if line.startswith(f"{self.port} POST ") and line.endswith("/v1/drain")
                ]
                self.assertEqual(bool(drains), drained, done.stdout)
                if drained:
                    self.assertIn("Stopped the running endpoint", done.stdout)

    def read_drains(self) -> list[dict[str, Any]]:
        path = self.world / "drains.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

    def write_live_holder(self) -> None:
        start = provider_core.process_start(os.getpid())
        self.assertIsNotNone(start)
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "holders.json").write_text(json.dumps({"holders": [f"{os.getpid()}:{start}"]}))

    def test_service_does_not_claim_success_when_the_plist_changes_during_print(self) -> None:
        _, loaded = self.arrange(Row("service", "different", "matching", "this", "none"))
        original_job = (self.world / "loaded.json").read_bytes()
        (self.world / "move-service-on-print").write_text(
            json.dumps({"plist": str(self.plist), "contents": self.desired.decode(), "job": loaded})
        )

        done = self.setup(self.port, "--service")

        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("not confirmed", done.stdout)
        self.assertIn("The service plist changed", done.stdout)
        self.assertEqual(self.plist.read_bytes(), self.desired)
        self.assertEqual((self.world / "loaded.json").read_bytes(), original_job)
        self.assertEqual(self.read_drains(), [])

    def test_current_code_is_not_enough_to_confirm_the_service(self) -> None:
        for case, failed_link in (
            ("keepalive", "KeepAlive"),
            ("wrong-port", "launchd"),
            ("different-parent", "worker belongs to"),
            ("direct-listener", "worker belongs to"),
        ):
            with self.subTest(case=case):
                self.clear()
                self.arrange(
                    Row("service", "different" if case == "wrong-port" else "same", "matching", "this", "none")
                )
                if case == "keepalive":
                    (self.world / "no-keepalive").touch()
                elif case == "different-parent":
                    (self.world / "printed-pid").write_text(str(os.getpid()))
                elif case == "direct-listener":
                    worker = (self.world / "endpoints").read_text().splitlines()[-1]
                    (self.world / "printed-pid").write_text(worker)

                done = self.setup(self.port, "--check")

                self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertIn("not confirmed", done.stdout)
                self.assertIn(failed_link, done.stdout)
                self.assertNotIn("The worker is answering with this package's code.", done.stdout)
                self.assertEqual(self.read_drains(), [])

    def test_service_registration_requires_keepalive_in_launchd(self) -> None:
        self.arrange(Row("service", "same", "matching", "this", "none"))
        (self.world / "no-keepalive").touch()

        for _ in range(2):
            done = self.setup(self.port, "--service")
            self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertIn("show KeepAlive enabled", done.stdout)
            self.assertNotIn("Launchd registered the service.", done.stdout)

        self.assertEqual(self.plist.read_bytes(), self.desired)
        self.assertEqual(self.read_drains(), [])
        self.assertTrue(fake_launchd.answers(self.port))

    def test_plain_setup_does_not_use_a_plist_with_a_non_string_program(self) -> None:
        (self.world / "stale-code").touch()
        self.arrange(Row("service", "same", "matching", "this", "none"))
        malformed = plistlib.loads(self.desired)
        malformed["Program"] = False
        self.plist.write_bytes(plistlib.dumps(malformed))

        done = self.setup(self.port)

        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("The installed plist does not match", done.stdout)
        self.assertEqual(self.read_drains(), [])
        self.assertTrue(fake_launchd.answers(self.port))

    def test_service_registration_can_finish_before_the_worker_binds(self) -> None:
        (self.world / "hold-before-bind").touch()

        for attempt in ("bootstrap", "already registered"):
            with self.subTest(attempt=attempt):
                done = self.setup(self.port, "--service")
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertIn("Launchd registered the service.", done.stdout)
                self.assertIn("not confirmed", done.stdout)
                self.assertNotIn("The worker is answering", done.stdout)
                self.assertFalse(fake_launchd.answers(self.port))

        job = json.loads((self.world / "loaded.json").read_text())
        args = plistlib.loads(self.plist.read_bytes())["ProgramArguments"]
        self.assertEqual((job["program"], job["args"]), (args[0], args))
        for flags in ((), ("--check",)):
            done = self.setup(self.port, *flags)
            self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertIn("not confirmed", done.stdout)
            self.assertNotIn("The worker is answering", done.stdout)

    def test_service_registration_does_not_confirm_a_missing_or_changed_plist(self) -> None:
        changed = plistlib.loads(self.desired)
        changed["KeepAlive"] = False
        for contents in (None, plistlib.dumps(changed).decode()):
            with self.subTest(removed=contents is None):
                self.clear()
                (self.world / "move-service-on-print").write_text(
                    json.dumps({"plist": str(self.plist), "contents": contents})
                )
                done = self.setup(self.port, "--service")
                self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertIn("The installed plist does not match", done.stdout)
                self.assertNotIn("Launchd registered the service.", done.stdout)
                self.assertNotIn("The worker is answering", done.stdout)
                job = json.loads((self.world / "loaded.json").read_text())
                args = plistlib.loads(self.desired)["ProgramArguments"]
                self.assertEqual((job["program"], job["args"]), (args[0], args))
                self.assertEqual(self.plist.read_text() if self.plist.exists() else None, contents)

    def test_an_unloaded_plist_from_another_checkout_still_claims_the_port(self) -> None:
        plist, _ = self.arrange(Row("service", "same", "no", "another", "none"))

        for flags in ((), ("--check",)):
            done = self.setup(self.port, *flags)
            self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertIn("Another checkout's service plist claims this port.", done.stdout)

        self.assertEqual(self.read_drains(), [])
        self.assertEqual(self.plist.read_bytes(), plist)
        self.assertTrue(fake_launchd.answers(self.port))

    def test_another_checkouts_service_on_a_different_port_leaves_this_update_on_demand(self) -> None:
        plist, job = self.arrange(Row("service", "different", "matching", "another", "none"))
        self.start_endpoint(plistlib.loads(self.desired)["ProgramArguments"], False)

        done = self.setup(self.port)

        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("Stopped the running endpoint; the next request starts the new version.", done.stdout)
        self.assertNotIn("The worker is answering", done.stdout)
        self.assertEqual([item["port"] for item in self.read_drains()], [self.port])
        self.assertEqual(self.plist.read_bytes(), plist)
        self.assertEqual(json.loads((self.world / "loaded.json").read_text()), job)
        self.assertTrue(fake_launchd.answers(self.old_port))
        self.assertEqual(self.setup(self.port, "--check").returncode, 0)

    def test_uninstall_removes_this_checkouts_service_installed_under_another_case_spelling(self) -> None:
        job = plistlib.loads(self.desired)
        root = job["WorkingDirectory"]
        alias = root.swapcase()
        if alias == root or not os.path.exists(alias) or not os.path.samefile(root, alias):
            self.skipTest("this volume tells the two spellings apart")
        job["ProgramArguments"][1] = job["ProgramArguments"][1].replace(root, alias, 1)
        job["WorkingDirectory"] = alias
        self.desired = plistlib.dumps(job)
        self.arrange(Row("uninstall", "different", "matching", "this", "none"))

        done = self.setup(self.port, "--uninstall")

        self.assertFalse((self.world / "loaded.json").exists(), done.stdout + done.stderr)
        self.assertFalse(self.plist.exists(), done.stdout + done.stderr)
        self.assertFalse(self.state.exists(), done.stdout + done.stderr)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_uninstall_does_not_wait_for_the_draining_peer_of_a_service_it_leaves_running(self) -> None:
        self.arrange(Row("uninstall", "same", "matching", "another", "none"))
        instance = "d" * 32
        status = {
            "package": CONFIG["package"],
            "protocol": 2,
            "pid": os.getpid(),
            "state_dir": os.path.realpath(self.state),
            "root": os.path.realpath(self.other),
            "instance": instance,
            "draining": True,
            "sessions": ["turn-1"],
        }

        class Peer(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                return

            def do_GET(self) -> None:
                body = json.dumps(status).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        with ThreadingHTTPServer(("127.0.0.1", 0), Peer) as peer:
            threading.Thread(target=peer.serve_forever, daemon=True).start()
            record = self.state / "draining" / f"{instance}.json"
            record.parent.mkdir(parents=True, exist_ok=True)
            record.write_text(
                json.dumps(
                    {
                        "instance": instance,
                        "pid": os.getpid(),
                        "started": int(provider_core.process_start(os.getpid()) or 0),
                        "port": peer.server_address[1],
                        "canonical_port": self.port,
                    }
                )
            )
            try:
                done = self.setup_after_drain_polls(self.port, "--uninstall")
            finally:
                peer.shutdown()

        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(record.exists(), "the other checkout's service keeps its state folder")
        self.assertTrue(self.plist.exists())
        self.assertEqual(self.read_drains(), [])
        self.assertTrue(fake_launchd.answers(self.port))

    def test_check_accepts_a_compatible_endpoint_for_delegated_holders_in_another_home(self) -> None:
        other = plistlib.loads(self.variant(self.port, "another", self.moved))
        self.start_endpoint(other["ProgramArguments"], False)
        self.write_live_holder()

        done = self.setup(self.port, "--check")

        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertNotIn("their delegated runs fail", done.stdout)
        self.assertEqual(self.read_drains(), [])

    def test_service_port_must_answer_without_redirecting_to_another_port(self) -> None:
        _, loaded = self.arrange(Row("service", "different", "matching", "this", "none"))
        assert loaded is not None
        self.plist.write_bytes(self.desired)
        loaded["args"] = plistlib.loads(self.desired)["ProgramArguments"]
        (self.world / "loaded.json").write_text(json.dumps(loaded))
        old_port = self.old_port

        class Redirect(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                return

            def do_GET(self) -> None:
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{old_port}/status")
                self.end_headers()

        with ThreadingHTTPServer(("127.0.0.1", self.port), Redirect) as redirect:
            thread = threading.Thread(target=redirect.serve_forever, daemon=True)
            thread.start()
            try:
                done = self.setup(self.port, "--check")
            finally:
                redirect.shutdown()
                thread.join(5)

        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("not with this package's /status response.", done.stdout)
        self.assertEqual(self.read_drains(), [])

    def test_setup_does_not_send_the_drain_to_a_redirected_port(self) -> None:
        (self.world / "stale-code").touch()
        self.arrange(Row("service", "same", "matching", "this", "none"))
        other = self.variant(self.old_port, "another")
        self.start_endpoint(plistlib.loads(other)["ProgramArguments"], False)
        (self.world / "redirect-drain-to").write_text(str(self.old_port))

        done = self.setup(self.port)

        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("setup could not confirm that it started draining.", done.stdout)
        posts = [line for line in (self.world / "requests.log").read_text().splitlines() if " POST " in line]
        self.assertEqual([line.split()[0] for line in posts], [str(self.port)])

    def test_setup_reports_only_the_service_handoff_it_observed(self) -> None:
        cases = (
            # Most rows use a stale worker proved to belong to the loaded job.
            ("read-only", ("stale-code",), "this", False, 0, "The running worker reports older code."),
            ("current", (), "this", True, 0, "The worker is answering with this package's code."),
            ("own-drain", ("stale-code",), "this", False, 1, "The running worker is draining."),
            (
                "already-draining",
                ("stale-code", "already-draining"),
                "this",
                False,
                0,
                "The running worker is draining.",
            ),
            (
                "new-digest",
                ("stale-code", "swap-to-current-on-drain"),
                "this",
                True,
                1,
                "The worker is answering with this package's code.",
            ),
            (
                "late-replacement",
                ("stale-code", "late-on-drain"),
                "this",
                True,
                1,
                "The worker is answering with this package's code.",
            ),
            (
                "pending",
                ("stale-code", "drop-port-on-drain"),
                "this",
                False,
                1,
                "The replacement has not answered yet.",
            ),
            (
                "current-holders",
                ("stale-code", "drop-port-on-drain"),
                "this",
                False,
                1,
                "The replacement has not answered yet.",
            ),
            (
                "legacy-holders",
                ("stale-code", "drop-port-on-drain"),
                "this",
                False,
                0,
                "The program or arguments in launchd do not match",
            ),
            ("delegated", ("stale-code",), "this", False, 0, "A delegated run cannot restart the background service."),
            (
                "refused-drain",
                ("stale-code", "refuse-drain"),
                "this",
                False,
                1,
                "setup could not confirm that it started draining.",
            ),
            (
                "job-stopped",
                ("stale-code", "drop-port-on-drain", "replacement-exited"),
                "this",
                False,
                1,
                "the supervisor process named by launchd is running.",
            ),
            (
                "foreign-replacement",
                ("stale-code", "foreign-on-drain"),
                "this",
                False,
                1,
                "not with this package's /status response.",
            ),
            (
                "changed-port",
                ("stale-code", "drop-port-on-drain"),
                "this",
                False,
                1,
                "The program or arguments in launchd do not match",
            ),
            (
                "another-checkout-took-job",
                ("stale-code", "drop-port-on-drain"),
                "this",
                False,
                1,
                "Service readiness: not confirmed. The loaded service belongs to another checkout",
            ),
            (
                "same-args-reload",
                ("stale-code", "drop-port-on-drain"),
                "this",
                False,
                1,
                "the supervisor process named by launchd is running.",
            ),
            ("no-keepalive", ("stale-code", "no-keepalive"), "this", False, 0, "show KeepAlive enabled."),
            ("no-keepalive-in-plist", ("stale-code",), "this", False, 0, "show KeepAlive enabled."),
            (
                "independent-worker",
                ("stale-code",),
                "this",
                False,
                0,
                "the supervisor process named by launchd is running.",
            ),
            (
                "missing-instance",
                ("stale-code", "missing-instance"),
                "this",
                False,
                0,
                "does not identify a compatible service worker",
            ),
            (
                "another-checkout",
                ("stale-code",),
                "another",
                False,
                0,
                "Another checkout's service plist claims this port.",
            ),
            ("another-home", ("stale-code",), "this", False, 0, "The program or arguments in launchd do not match"),
        )
        for case, files, owner, succeeds, drains, message in cases:
            with self.subTest(case=case):
                done = self.run_handoff_case(case, files, owner)
                self.assertIn(message, done.stdout)
                self.assertEqual(done.returncode == 0, succeeds, done.stdout + done.stderr)
                self.assertEqual(
                    [each["body"] for each in self.read_drains()], [{"protocol": -1, "release_port": True}] * drains
                )
                if succeeds:
                    self.assertIn(f"Background service: installed, loaded. {message}", done.stdout)
                else:
                    self.assertIn("Service readiness: not confirmed.", done.stdout)
                    self.assertNotIn("The worker is answering with this package's code.", done.stdout)
                if case in {"changed-port", "same-args-reload"}:
                    self.assertTrue((self.world / "move-service-on-print.taken").exists(), done.stdout)
                if case in {"changed-port", "same-args-reload", "current-holders"}:
                    self.assertIn("no endpoint runs for the open Pi windows", done.stdout)

    def run_handoff_case(self, case: str, files: tuple[str, ...], owner: str) -> subprocess.CompletedProcess[str]:
        self.clear()
        self.python_reads_usage()
        for name in files:
            (self.world / name).write_text("0" * 64 if name == "stale-code" else "")
        legacy = Path(self.env["HOME"]) / ".local" / "state" / CONFIG["stateDir"]
        desired = self.desired
        if case == "legacy-holders":
            self.desired = self.variant(self.port, "this", legacy)
        elif case == "another-home":
            self.desired = self.variant(self.port, "this", self.moved)
        try:
            _, loaded = self.arrange(Row("service", "same", "matching", owner, "none"))
        finally:
            self.desired = desired
        assert loaded is not None
        if case == "no-keepalive-in-plist":
            installed = plistlib.loads(self.plist.read_bytes())
            installed["KeepAlive"] = False
            self.plist.write_bytes(plistlib.dumps(installed))
        if case == "independent-worker":
            (self.world / "printed-pid").write_text("2147483646")
        if case in {"current-holders", "legacy-holders", "changed-port", "same-args-reload"}:
            self.write_live_holder()
        if case in {"changed-port", "same-args-reload", "another-checkout-took-job"}:
            self.move_job_during_sign_in(loaded, case)
        env = self.env.copy()
        try:
            if case == "legacy-holders":
                legacy.mkdir(parents=True, exist_ok=True)
                (self.state / "holders.json").rename(legacy / "holders.json")
                self.env.pop(f"{ENV_PREFIX}_STATE_DIR")
                self.env["XDG_STATE_HOME"] = str(self.home / "xdg-state")
            if case == "delegated":
                self.env["PI_DELEGATED_RUN"] = "1"
            preload = None
            if case in {"pending", "current-holders"}:
                # No replacement comes. Setup's wait for one ends after a thirtieth of its time.
                preload = self.home / "quick-clock.cjs"
                preload.write_text(
                    "const now = Date.now, began = now();\nDate.now = () => began + (now() - began) * 30;\n"
                )
            return self.setup(self.port, *(("--check",) if case in {"read-only", "current"} else ()), preload=preload)
        finally:
            self.env = env
            (legacy / "holders.json").unlink(missing_ok=True)

    def move_job_during_sign_in(self, loaded: dict[str, Any], case: str) -> None:
        job = plistlib.loads(self.plist.read_bytes())
        if case == "same-args-reload":
            job["ExitTimeOut"] += 1
            loaded = {**loaded, "runs": 1, "exited": True}
        else:
            owner = "another" if case == "another-checkout-took-job" else "this"
            job = plistlib.loads(self.variant(self.edited_port, owner))
            loaded = {**loaded, "args": job["ProgramArguments"]}
        staged = self.world / "staged-move"
        moved = self.world / "move-service-on-print"
        staged.write_text(
            json.dumps({"plist": str(self.plist), "contents": plistlib.dumps(job).decode(), "job": loaded})
        )
        record = json.dumps({"provider": CONFIG["provider"], "status": "available"})
        script(
            self.home / "bin" / "python",
            '[ "$1" = --version ] && echo "Python 3.9.6" && exit 0\n'
            f'[ "$2" = setting-paths ] && exec "{sys.executable}" -B "$@"\n'
            f'if [ "$2" = usage ]; then mv "{staged}" "{moved}"; echo \'{record}\'; exit 0; fi\n'
            "exit 1",
        )

    def test_negative_service_states_report_not_answering_and_never_drain(self) -> None:
        """Mismatched jobs, other checkouts, endpoints without an instance id, dead services, and foreign listeners are
        not drained."""
        # 1. Mismatched loaded args vs plist on disk.
        with self.subTest(case="mismatched-plist"):
            self.clear()
            (self.world / "stale-code").write_text("0" * 64)
            _, loaded = self.arrange(Row("service", "same", "matching", "this", "none"))
            assert loaded is not None
            loaded["args"] += ["--exit-idle", "99"]
            (self.world / "loaded.json").write_text(json.dumps(loaded))
            self.assertTrue(fake_launchd.answers(self.port))
            for args in (("--check",), ()):
                done = self.setup(self.port, *args)
                self.assertIn("The program or arguments in launchd do not match", done.stdout)
                self.assertEqual(self.read_drains(), [], done.stdout)

        # 2. Another checkout's loaded service on the same port.
        with self.subTest(case="other-checkout"):
            self.clear()
            (self.world / "stale-code").write_text("0" * 64)
            self.arrange(Row("service", "same", "matching", "another", "none"))
            for args in (("--check",), ()):
                done = self.setup(self.port, *args)
                self.assertIn("Another checkout's service plist claims this port.", done.stdout)
                self.assertEqual(self.read_drains(), [], done.stdout)

        # 3. An endpoint with no instance id on /status.
        with self.subTest(case="missing-instance"):
            self.clear()
            (self.world / "stale-code").write_text("0" * 64)
            (self.world / "missing-instance").touch()
            self.arrange(Row("service", "same", "matching", "this", "none"))
            for args in (("--check",), ()):
                done = self.setup(self.port, *args)
                self.assertIn("does not identify a compatible service worker", done.stdout)
                self.assertEqual(self.read_drains(), [], done.stdout)

        # 4. Dead loaded service (worker crashed before setup, with a live Pi holder): must still report not answering
        #    AND still flag missing endpoint for open Pi windows.
        with self.subTest(case="dead-service"):
            self.clear()
            self.arrange(Row("service", "same", "matching", "this", "none"))
            for proc in self.procs:
                proc.terminate()
                proc.wait(10)
            self.procs.clear()
            self.write_live_holder()
            for args in (("--check",), ()):
                done = self.setup(self.port, *args)
                self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertIn("the supervisor process named by launchd is running.", done.stdout)
                self.assertIn("no endpoint runs for the open Pi windows", done.stdout)
                self.assertEqual(self.read_drains(), [], done.stdout)

        # 5. Foreign HTTP server answering on the service port.
        with self.subTest(case="foreign-server"):
            self.clear()
            self.arrange(Row("service", "same", "matching", "this", "none"))
            for proc in self.procs:
                proc.terminate()
                proc.wait(10)
            self.procs.clear()
            foreign_posts: list[str] = []

            class Foreign(BaseHTTPRequestHandler):
                def log_message(self, *_args: Any) -> None:
                    return

                def do_GET(self) -> None:
                    data = b'{"package":"other-service"}'
                    self.send_response(200)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)

                def do_POST(self) -> None:
                    self.rfile.read(int(self.headers.get("content-length") or 0))
                    foreign_posts.append(self.path)
                    data = b'{"ok":true}'
                    self.send_response(200)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)

            ThreadingHTTPServer.allow_reuse_address = True
            foreign = ThreadingHTTPServer(("127.0.0.1", self.port), Foreign)
            thread = threading.Thread(target=foreign.serve_forever, daemon=True)
            thread.start()
            try:
                for args in (("--check",), ()):
                    done = self.setup(self.port, *args)
                    self.assertIn("the supervisor process named by launchd is running.", done.stdout)
                    self.assertEqual(self.read_drains(), [], done.stdout)
                    self.assertEqual(foreign_posts, [], done.stdout)
            finally:
                foreign.shutdown()
                foreign.server_close()
                thread.join(5)

        # 6. Foreign server takes the port right after drain ack while a live Pi holder exists: setup must NOT
        #    suppress the missing-endpoint error.
        with self.subTest(case="foreign-steals-port-during-handoff"):
            self.clear()
            (self.world / "stale-code").write_text("0" * 64)
            (self.world / "foreign-on-drain").touch()
            self.arrange(Row("service", "same", "matching", "this", "none"))
            self.write_live_holder()
            done = self.setup(self.port)
            self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertIn("not with this package's /status response.", done.stdout)
            self.assertIn("no endpoint runs for the open Pi windows", done.stdout)

        # 7. A foreign server takes the port during sign-in. The live-holder check must see it and fail setup.
        with self.subTest(case="foreign-steals-port-during-signin"):
            self.clear()
            (self.world / "stale-code").write_text("0" * 64)
            (self.world / "drop-port-on-drain").touch()
            self.arrange(Row("service", "same", "matching", "this", "none"))
            self.write_live_holder()
            started = self.world / "signin-started"
            bound = self.world / "foreign-bound"
            record = json.dumps({"provider": CONFIG["provider"], "status": "available", "plan": "example plan"})
            script(
                self.home / "bin" / "python",
                '[ "$1" = --version ] && echo "Python 3.9.6" && exit 0\n'
                f'[ "$2" = setting-paths ] && exec "{sys.executable}" -B "$@"\n'
                'if [ "$2" = usage ]; then\n'
                f'  : > "{started}"\n'
                f'  while [ ! -f "{bound}" ]; do sleep 0.02; done\n'
                f"  echo '{record}'\n"
                "  exit 0\n"
                "fi\n"
                "exit 1",
            )

            class SignInForeign(BaseHTTPRequestHandler):
                def log_message(self, *_args: Any) -> None:
                    return

                def do_GET(self) -> None:
                    self.send_error(404)  # The holder's port answers HTML, not the replacement's status.

            foreign_holder: list[ThreadingHTTPServer] = []
            stop_wait = threading.Event()

            def bind_during_signin() -> None:
                while not stop_wait.is_set():
                    if started.exists():
                        ThreadingHTTPServer.allow_reuse_address = True
                        srv = ThreadingHTTPServer(("127.0.0.1", self.port), SignInForeign)
                        foreign_holder.append(srv)
                        bound.touch()
                        srv.serve_forever()
                        return
                    stop_wait.wait(0.02)

            binder = threading.Thread(target=bind_during_signin, daemon=True)
            binder.start()
            try:
                done = self.setup(self.port)
            finally:
                stop_wait.set()
                bound.touch()
                for srv in foreign_holder:
                    srv.shutdown()
                    srv.server_close()
                binder.join(5)
                self.python_reads_usage()
            self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertIn("no endpoint runs for the open Pi windows", done.stdout)

        # 8. Another setup moves this checkout's service to a different port during sign-in: the new job matches its
        #    new plist, so the post-sign-in live-holder check must still verify the original port and fail setup.
        with self.subTest(case="service-moves-port-during-signin"):
            self.clear()
            (self.world / "stale-code").write_text("0" * 64)
            (self.world / "drop-port-on-drain").touch()
            self.arrange(Row("service", "same", "matching", "this", "none"))
            self.write_live_holder()
            started = self.world / "signin-started"
            moved = self.world / "service-moved"
            record = json.dumps({"provider": CONFIG["provider"], "status": "available", "plan": "example plan"})
            script(
                self.home / "bin" / "python",
                '[ "$1" = --version ] && echo "Python 3.9.6" && exit 0\n'
                f'[ "$2" = setting-paths ] && exec "{sys.executable}" -B "$@"\n'
                'if [ "$2" = usage ]; then\n'
                f'  : > "{started}"\n'
                f'  while [ ! -f "{moved}" ]; do sleep 0.02; done\n'
                f"  echo '{record}'\n"
                "  exit 0\n"
                "fi\n"
                "exit 1",
            )
            stop_wait = threading.Event()

            def move_during_signin() -> None:
                while not stop_wait.is_set():
                    if started.exists():
                        new_plist = self.variant(self.edited_port, "this")
                        self.plist.write_bytes(new_plist)
                        loaded_file = self.world / "loaded.json"
                        loaded_data = json.loads(loaded_file.read_text())
                        loaded_data["args"] = plistlib.loads(new_plist)["ProgramArguments"]
                        loaded_file.write_text(json.dumps(loaded_data))
                        moved.touch()
                        return
                    stop_wait.wait(0.02)

            mover = threading.Thread(target=move_during_signin, daemon=True)
            mover.start()
            try:
                done = self.setup(self.port)
            finally:
                stop_wait.set()
                moved.touch()
                mover.join(5)
                self.python_reads_usage()
            self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertIn("no endpoint runs for the open Pi windows", done.stdout)

    def test_an_instance_put_in_place_mid_drain_is_drained_too(self) -> None:
        for row in (
            Row("service", "different", "matching", "this", "ends", launchd="replaces"),
            Row("revert", "same", "matching", "this", "ends", launchd="replaces"),
        ):
            with self.subTest(row=row.name()):
                self.run_row(row)
                port = self.old_port if row.plist == "different" else self.port
                drains = {
                    line.split()[2]
                    for line in (self.world / "requests.log").read_text().splitlines()
                    if line.startswith(f"{port} POST ") and line.endswith("/v1/drain")
                }
                self.assertEqual(len(drains), 2, "the first instance and the one put in its place were each drained")

    def test_install_update_check_and_revert_the_service(self) -> None:
        port = self.port
        self.clear()
        self.assertIn("not installed, not loaded", self.setup(port, "--check").stdout)
        first = self.setup(port, "--service")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        job = plistlib.loads(self.plist.read_bytes())
        self.assertEqual(job["Label"], LABEL)
        self.assertEqual(
            job["ProgramArguments"],
            [
                "/usr/bin/python3",
                str(ROOT.resolve() / "endpoint" / "endpoint.py"),
                "serve",
                "--port",
                str(port),
                "--state-dir",
                self.env[f"{ENV_PREFIX}_STATE_DIR"],
                "--service",
            ],
        )
        self.assertTrue(job["RunAtLoad"])
        self.assertTrue(job["KeepAlive"])
        # With no ProcessType, launchd runs the job and every process it starts at utility priority, and under load
        # the endpoint stops answering. Interactive runs them as a Pi window's processes run.
        self.assertEqual(job["ProcessType"], "Interactive")
        self.assertEqual(job["ExitTimeOut"], DEFAULT_WAIT)
        self.assertEqual(job["StandardOutPath"], str(self.state / "endpoint.log"))
        self.assertEqual(job["StandardErrorPath"], job["StandardOutPath"])
        self.assertEqual(job["EnvironmentVariables"]["PI_CODING_AGENT_DIR"], self.env["PI_CODING_AGENT_DIR"])
        self.assertEqual(job["EnvironmentVariables"]["XDG_STATE_HOME"], self.env["XDG_STATE_HOME"])
        self.assertNotIn("OTHER_TOOL_DIR", job["EnvironmentVariables"])
        # Run again unchanged: nothing is written or loaded again.
        stamp = self.plist.stat().st_mtime_ns
        self.assertEqual(self.setup(port, "--service").returncode, 0)
        self.assertEqual(self.plist.stat().st_mtime_ns, stamp)
        uid = f"gui/{os.getuid()}"
        boot = f"bootstrap {uid} {self.plist}"
        out = f"bootout {uid}/{LABEL}"
        calls = self.world / "calls"
        self.assertEqual(calls.read_text().splitlines().count(boot), 1)
        check = self.setup(port, "--check")
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn(
            "Background service: installed, loaded. The worker is answering with this package's code.", check.stdout
        )
        # A changed setting: drain the open turn, unload, load the new plist.
        self.env[f"{ENV_PREFIX}_CATALOG_DIR"] = str(self.home / "catalog")
        self.settings.write_text(json.dumps({"docsTrim": True, "serviceExitTimeoutSeconds": 7200}))
        (self.world / "turn").write_text("ends")
        calls.write_text("")
        changed = self.setup(port, "--service")
        self.assertEqual(changed.returncode, 0, changed.stdout + changed.stderr)
        self.assertEqual([line for line in calls.read_text().splitlines() if not line.startswith("print")], [out, boot])
        self.assertIn("Background service: waiting up to 7200 seconds for 1 open turn to finish.", changed.stdout)
        updated = plistlib.loads(self.plist.read_bytes())
        self.assertEqual(updated["EnvironmentVariables"][f"{ENV_PREFIX}_CATALOG_DIR"], str(self.home / "catalog"))
        self.assertEqual(updated["ExitTimeOut"], 7200)
        # The wait for open turns is serviceExitTimeoutSeconds too: after it, setup leaves the service loaded.
        self.settings.write_text(json.dumps({"docsTrim": True, "serviceExitTimeoutSeconds": 1}))
        (self.world / "turn").write_text("outlasts")
        calls.write_text("")
        started = time.monotonic()
        gave_up = self.setup(port, "--revert-service")
        self.assertNotEqual(gave_up.returncode, 0)
        self.assertLess(time.monotonic() - started, 30)
        self.assertIn("waiting up to 1 second for 1 open turn to finish", gave_up.stdout)
        self.assertIn("still finishing its turns after serviceExitTimeoutSeconds (1 second)", gave_up.stdout)
        self.assertIn("The service stays loaded.", gave_up.stdout)
        self.assertTrue(self.plist.exists())
        self.assertNotIn(out, calls.read_text().splitlines())
        # Removed: only the plist goes; the settings, other plists and the state folder stay.
        self.settings.write_text(json.dumps({"docsTrim": True, "serviceExitTimeoutSeconds": 7200}))
        (self.world / "turn").write_text("none")
        calls.write_text("")
        saved = self.settings.read_bytes()
        sentinel = self.plist.parent / "other.plist"
        sentinel.write_text("other")
        reverted = self.setup(port, "--revert-service")
        self.assertEqual(reverted.returncode, 0, reverted.stdout + reverted.stderr)
        self.assertEqual([line for line in calls.read_text().splitlines() if not line.startswith("print")], [out])
        self.assertFalse(self.plist.exists())
        self.assertFalse(Path(f"{self.plist}.lock").exists())
        self.assertEqual(self.settings.read_bytes(), saved)
        self.assertEqual(sentinel.read_text(), "other")
        self.assertTrue(self.state.is_dir())
        sentinel.unlink()

    def test_service_plist_forwards_only_absolute_xdg_state_home_and_drops_other_variables(self) -> None:
        port = self.port
        self.clear()
        self.env["OTHER_TOOL_DIR"] = str(self.home / "other-tool")
        self.env["XDG_STATE_HOME"] = "relative/state"
        first = self.setup(port, "--service")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        job = plistlib.loads(self.plist.read_bytes())
        self.assertNotIn("XDG_STATE_HOME", job["EnvironmentVariables"])
        self.assertNotIn("OTHER_TOOL_DIR", job["EnvironmentVariables"])
        absolute_xdg = str(self.home / "custom-xdg-state")
        self.env["XDG_STATE_HOME"] = absolute_xdg
        second = self.setup(port, "--service")
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        updated = plistlib.loads(self.plist.read_bytes())
        self.assertEqual(updated["EnvironmentVariables"]["XDG_STATE_HOME"], absolute_xdg)
        self.assertNotIn("OTHER_TOOL_DIR", updated["EnvironmentVariables"])

    def test_plain_setup_and_check_note_when_loaded_plist_lacks_shell_xdg_state_home(self) -> None:
        port = self.port
        saved_env = self.env.copy()
        try:
            self.clear()
            self.python_reads_usage()
            custom_xdg = str(self.home / "custom-xdg-upgrade")
            self.env.pop(f"{ENV_PREFIX}_STATE_DIR", None)
            self.env["XDG_STATE_HOME"] = custom_xdg
            installed = self.setup(port, "--service")
            self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
            # Simulate a pre-update LaunchAgent plist that has --state-dir under custom_xdg but no XDG_STATE_HOME env.
            job = plistlib.loads(self.plist.read_bytes())
            job["EnvironmentVariables"].pop("XDG_STATE_HOME", None)
            self.plist.write_bytes(plistlib.dumps(job))
            for flags in (("--check",), ()):
                with self.subTest(flags=flags):
                    done = self.setup(port, *flags)
                    self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                    self.assertIn("XDG_STATE_HOME", done.stdout)
                    self.assertIn("--service", done.stdout)
            migrated = self.setup(port, "--service")
            self.assertEqual(migrated.returncode, 0, migrated.stdout + migrated.stderr)
            updated = plistlib.loads(self.plist.read_bytes())
            self.assertEqual(updated["EnvironmentVariables"]["XDG_STATE_HOME"], custom_xdg)
            clean = self.setup(port, "--check")
            self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
            self.assertNotIn("XDG_STATE_HOME", clean.stdout)
        finally:
            self.env = saved_env

    def test_xdg_note_shows_when_shell_switches_xdg_state_home_and_changes_state_dir(self) -> None:
        port = self.port
        saved_env = self.env.copy()
        try:
            self.clear()
            self.python_reads_usage()
            xdg_one = str(self.home / "xdg-switch-one")
            xdg_two = str(self.home / "xdg-switch-two")
            self.env.pop(f"{ENV_PREFIX}_STATE_DIR", None)
            self.env["XDG_STATE_HOME"] = xdg_one
            installed = self.setup(port, "--service")
            self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)

            # Switch XDG_STATE_HOME without a STATE_DIR override: expected --state-dir changes too.
            self.env["XDG_STATE_HOME"] = xdg_two
            for flags in (("--check",), ()):
                with self.subTest(flags=flags):
                    done = self.setup(port, *flags)
                    self.assertIn("XDG_STATE_HOME", done.stdout)
                    self.assertIn(xdg_two, done.stdout)
                    self.assertIn("--service", done.stdout)
        finally:
            self.env = saved_env

    def test_edited_plist_without_reload_still_notes_and_reloads_on_service(self) -> None:
        port = self.port
        saved_env = self.env.copy()
        try:
            self.clear()
            self.python_reads_usage()
            custom_xdg = str(self.home / "xdg-edited-without-reload")
            self.env.pop("XDG_STATE_HOME", None)
            installed = self.setup(port, "--service")
            self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
            before_loaded = json.loads((self.world / "loaded.json").read_text())
            self.assertNotIn("XDG_STATE_HOME", before_loaded["env"])

            # Capture the exact plist bytes setup would write for custom_xdg, then put them on disk
            # without reloading launchd so `same` is true while the loaded job env still lacks XDG_STATE_HOME.
            self.env["XDG_STATE_HOME"] = custom_xdg
            with_xdg = self.setup(port, "--service")
            self.assertEqual(with_xdg.returncode, 0, with_xdg.stdout + with_xdg.stderr)
            desired_bytes = self.plist.read_bytes()
            self.env.pop("XDG_STATE_HOME", None)
            without_xdg = self.setup(port, "--service")
            self.assertEqual(without_xdg.returncode, 0, without_xdg.stdout + without_xdg.stderr)
            before_loaded = json.loads((self.world / "loaded.json").read_text())
            self.assertNotIn("XDG_STATE_HOME", before_loaded["env"])
            self.env["XDG_STATE_HOME"] = custom_xdg
            self.plist.write_bytes(desired_bytes)

            checked = self.setup(port, "--check")
            self.assertIn("XDG_STATE_HOME", checked.stdout)
            self.assertIn(custom_xdg, checked.stdout)

            reloaded = self.setup(port, "--service")
            self.assertEqual(reloaded.returncode, 0, reloaded.stdout + reloaded.stderr)
            after_loaded = json.loads((self.world / "loaded.json").read_text())
            self.assertNotEqual(after_loaded["pid"], before_loaded["pid"], "launchd job must reload when env drifted")
            self.assertEqual(after_loaded["env"].get("XDG_STATE_HOME"), custom_xdg)
            clean = self.setup(port, "--check")
            self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
            self.assertNotIn("XDG_STATE_HOME", clean.stdout)
        finally:
            self.env = saved_env


class DependencyInstallTest(ServiceFixture):
    """npm ci empties node_modules before it fills it again, and this checkout's endpoint loads its runtime packages
    from there. An install runs npm ci only when node_modules does not hold what package-lock.json pins, and then only
    once no endpoint and no loaded service runs this checkout's code: it waits for a running endpoint's open turns to
    end, and refuses what it cannot stop. Each test runs setup in its own clone, whose node_modules it arranges."""

    def checkout(self) -> Path:
        if not hasattr(self, "package"):
            self.package = temp_folder(self, "checkout-") / "package"
            clone_current(self.package)
            install_record(self.package)
        return self.package

    def npm_calls(self) -> Path:
        calls = self.home / "npm-calls"
        script(self.home / "bin" / "npm", f'echo "$*" >> "{calls}"')
        return calls

    def drains(self) -> list[str]:
        log = self.world / "requests.log"
        lines = log.read_text().splitlines() if log.exists() else []
        return [line for line in lines if line.endswith("/v1/drain")]

    def test_an_update_whose_lock_is_unchanged_runs_no_npm_ci(self) -> None:
        calls = self.npm_calls()
        for running in ("nothing", "an endpoint to replace"):
            with self.subTest(running=running):
                self.clear()
                calls.unlink(missing_ok=True)
                if running != "nothing":
                    # An on-demand endpoint of this checkout. It reports no idle exit, as one that older code started.
                    self.start_endpoint(plistlib.loads(self.desired)["ProgramArguments"], False)
                done = self.setup(self.port)
                out = done.stdout + done.stderr
                self.assertFalse(calls.exists(), out)
                if running != "nothing":
                    self.assertIn("Stopped the running endpoint", out)

    def service_calls(self, status: int = 0) -> Path:
        """A stand-in npm that writes down whether the service was loaded while it ran, and exits with `status`."""
        calls = self.home / "npm-calls"
        script(
            self.home / "bin" / "npm",
            f'state=unloaded\n[ -e "{self.world / "loaded.json"}" ] && state=loaded\n'
            f'echo "$1 while $state" >> "{calls}"\nexit {status}',
        )
        return calls

    def test_a_changed_lock_stops_the_loaded_service_for_npm_ci_and_loads_it_again(self) -> None:
        pin_another_dependency(self.package)
        calls = self.service_calls()
        self.arrange(Row("service", "same", "matching", "this", "ends"))
        # The stand-in endpoint reports this test's own code unless told the changed checkout's.
        (self.world / "stale-code").write_text(provider_core.code_digest(self.package))
        before = self.plist.read_bytes()
        old_job = json.loads((self.world / "loaded.json").read_text())["pid"]
        done = self.setup(self.port)
        out = done.stdout + done.stderr
        self.assertEqual(calls.read_text().splitlines() if calls.exists() else [], ["ci while unloaded"], out)
        self.assertEqual(self.plist.read_bytes(), before, out)
        self.assertNotEqual(json.loads((self.world / "loaded.json").read_text())["pid"], old_job, out)
        self.assertFalse((self.world / "cut").exists(), "no open turn was cut off")
        self.assertEqual(done.returncode, 0, out)

    def test_a_changed_lock_keeps_the_service_file_when_setup_runs_from_another_shell(self) -> None:
        # The service holds PATH, LANG and TMPDIR of the shell that installed it. They differ from shell to shell, and
        # the file goes back as it was, not with the values of the shell that runs the update.
        pin_another_dependency(self.package)
        calls = self.service_calls()
        self.arrange(Row("service", "same", "matching", "this", "ends"))
        (self.world / "stale-code").write_text(provider_core.code_digest(self.package))
        before = self.plist.read_bytes()
        old_job = json.loads((self.world / "loaded.json").read_text())["pid"]
        other_temp = self.home / "other-temp"
        other_temp.mkdir()
        self.env["PATH"] += f"{os.pathsep}{self.home / 'other-bin'}"
        self.env["LANG"] = "xx_XX.UTF-8"
        self.env["TMPDIR"] = str(other_temp)
        done = self.setup(self.port)
        out = done.stdout + done.stderr
        self.assertEqual(calls.read_text().splitlines() if calls.exists() else [], ["ci while unloaded"], out)
        self.assertEqual(self.plist.read_bytes(), before, out)
        self.assertNotEqual(json.loads((self.world / "loaded.json").read_text())["pid"], old_job, out)
        self.assertFalse((self.world / "cut").exists(), "no open turn was cut off")
        self.assertEqual(done.returncode, 0, out)

    def test_a_changed_lock_refuses_a_service_that_lacks_a_variable_of_this_package(self) -> None:
        # Unlike PATH, a variable of this package is a choice for the endpoint, so setup leaves it to the user.
        pin_another_dependency(self.package)
        calls = self.npm_calls()
        self.arrange(Row("service", "same", "matching", "this", "none"))
        before = self.plist.read_bytes()
        loaded = (self.world / "loaded.json").read_text()
        self.env[f"{ENV_PREFIX}_EXAMPLE"] = "1"
        done = self.setup(self.port)
        out = done.stdout + done.stderr
        self.assertNotEqual(done.returncode, 0, out)
        self.assertFalse(calls.exists(), out)
        self.assertIn("--revert-service", out)
        self.assertEqual(self.plist.read_bytes(), before, out)
        self.assertEqual((self.world / "loaded.json").read_text(), loaded, "the service stays loaded")

    def test_a_failed_npm_ci_loads_the_service_again_and_setup_fails(self) -> None:
        pin_another_dependency(self.package)
        calls = self.service_calls(status=1)
        self.arrange(Row("service", "same", "matching", "this", "none"))
        before = self.plist.read_bytes()
        done = self.setup(self.port)
        out = done.stdout + done.stderr
        self.assertEqual(calls.read_text().splitlines() if calls.exists() else [], ["ci while unloaded"], out)
        self.assertNotEqual(done.returncode, 0, out)
        self.assertIn("npm ci failed", out)
        self.assertEqual(self.plist.read_bytes(), before, out)
        self.assertTrue((self.world / "loaded.json").exists(), out)

    def test_packages_stay_and_the_service_stays_loaded_when_setup_cannot_replace_them(self) -> None:
        pin_another_dependency(self.package)
        calls = self.npm_calls()
        for stopped_by, says in (("a read-only state folder", "is not writable"), ("a failed unload", "stays loaded")):
            with self.subTest(stopped_by=stopped_by):
                self.clear()
                self.arrange(Row("service", "same", "matching", "this", "none"))
                before = self.plist.read_bytes()
                loaded = (self.world / "loaded.json").read_text()
                if stopped_by == "a failed unload":
                    (self.world / "fail-bootout").touch()
                else:
                    self.state.mkdir(parents=True, exist_ok=True)
                    self.state.chmod(0o500)
                try:
                    done = self.setup(self.port)
                finally:
                    if self.state.exists():
                        self.state.chmod(0o700)
                out = done.stdout + done.stderr
                self.assertNotEqual(done.returncode, 0, out)
                self.assertTrue(self.plist.exists(), out)
                self.assertEqual(self.plist.read_bytes(), before, out)
                self.assertEqual((self.world / "loaded.json").read_text(), loaded, out)
                self.assertFalse(calls.exists(), out)
                self.assertIn(says, out)

    def test_a_changed_lock_with_a_service_setup_would_write_differently_is_refused(self) -> None:
        # Setup can put back only the service it would write itself, so a service on another port stays loaded.
        pin_another_dependency(self.package)
        calls = self.npm_calls()
        self.arrange(Row("service", "different", "matching", "this", "none"))
        before = self.plist.read_bytes()
        loaded = (self.world / "loaded.json").read_text()
        done = self.setup(self.port)
        out = done.stdout + done.stderr
        self.assertNotEqual(done.returncode, 0, out)
        self.assertFalse(calls.exists(), out)
        self.assertIn("background service is loaded", out)
        self.assertIn("--revert-service", out)
        self.assertEqual(self.plist.read_bytes(), before)
        self.assertEqual((self.world / "loaded.json").read_text(), loaded, "the service stays loaded")
        self.assertEqual(self.drains(), [], out)

    def test_a_changed_lock_leaves_another_checkouts_reserved_port_alone(self) -> None:
        pin_another_dependency(self.package)
        calls = self.npm_calls()
        plist, _ = self.arrange(Row("service", "same", "no", "another", "none"))

        done = self.setup(self.port)

        out = done.stdout + done.stderr
        self.assertNotEqual(done.returncode, 0, out)
        self.assertIn("Another checkout's service plist claims this port.", out)
        self.assertFalse(calls.exists(), out)
        self.assertEqual(self.drains(), [], out)
        self.assertEqual(self.plist.read_bytes(), plist)
        self.assertTrue(fake_launchd.answers(self.port))

    def test_a_changed_lock_waits_for_the_running_endpoints_open_turn(self) -> None:
        pin_another_dependency(self.package)
        calls = self.home / "npm-calls"
        pid = self.start_endpoint(plistlib.loads(self.desired)["ProgramArguments"], False)
        (self.world / "turn").write_text("outlasts")
        # A process that has exited and waits for this test to collect it is a zombie (state Z): no longer running.
        table = ROOT / "endpoint" / "core" / "process_table.py"
        script(
            self.home / "bin" / "npm",
            f'if ! info="$("{sys.executable}" -B "{table}" info {pid})"; then\n'
            f'  echo "$* could not inspect endpoint" >> "{calls}"\n'
            f"  exit 1\n"
            f"fi\n"
            f"state=\"$(printf '%s\\n' \"$info\" | awk '{{print $3}}')\"\n"
            f'case "$state" in "" | Z*) echo "$* after the endpoint exited" >> "{calls}" ;;'
            f' *) echo "$* while the endpoint ran" >> "{calls}" ;; esac',
        )
        setup = subprocess.Popen(  # nosec B603
            ["node", str(self.package / "script" / "setup.mjs")],
            env={**self.env, f"{ENV_PREFIX}_PORT": str(self.port)},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(setup.wait)
        self.addCleanup(setup.kill)
        # Wait until setup actually asks the endpoint to drain, then stay open longer than the 10-second limit used
        # elsewhere so the test proves this wait has no limit even when setup starts slowly under load.
        while not self.drains():
            if setup.poll() is not None:
                out, err = setup.communicate()
                self.fail(f"setup exited before asking the endpoint to drain: {setup.returncode}\n{out}{err}")
            time.sleep(0.02)
        time.sleep(11)
        self.assertIsNone(setup.poll(), "setup gave up while the turn was open")
        self.assertFalse(calls.exists(), "npm ci ran while the endpoint had an open turn")
        self.assertEqual(len(self.drains()), 1, "setup asked the endpoint to finish and exit")
        (self.world / "turn").write_text("none")
        out, err = setup.communicate()
        self.assertEqual(setup.returncode, 0, out + err)
        ran = calls.read_text().splitlines()
        self.assertEqual(len(ran), 1, ran)
        self.assertTrue(ran[0].startswith("ci ") and ran[0].endswith("after the endpoint exited"), ran)
        self.assertFalse((self.world / "cut").exists(), "no endpoint was stopped with an open turn")
        self.assertIn("Waiting for the running endpoint", out)

    def test_a_changed_lock_with_a_port_that_does_not_answer_is_refused(self) -> None:
        pin_another_dependency(self.package)
        calls = self.npm_calls()
        # A listener the test binds itself: on port 0, held from the bind until setup has run, so no other socket
        # can take its port between the pick and the bind.
        with socket.socket() as silent:
            silent.bind(("127.0.0.1", 0))
            silent.listen(16)
            port = silent.getsockname()[1]
            done = self.setup(port)
        out = done.stdout + done.stderr
        self.assertNotEqual(done.returncode, 0, out)
        self.assertFalse(calls.exists(), out)
        self.assertIn(f"port {port} did not answer", out)

    def test_a_record_entry_the_lock_does_not_pin_runs_npm_ci(self) -> None:
        # A package an older lock installed, with nothing npm's record compares: the lock does not pin it, so the
        # endpoint must not load it. npm ci removes it.
        record_path = self.package / "node_modules" / ".package-lock.json"
        record = json.loads(record_path.read_text())
        record["packages"]["node_modules/example-left-over"] = {"license": "MIT"}
        record_path.write_text(json.dumps(record))
        calls = self.npm_calls()
        done = self.setup(self.port)
        self.assertTrue(calls.exists(), done.stdout + done.stderr)
        self.assertTrue(calls.read_text().startswith("ci "), calls.read_text())

    def test_a_changed_lock_with_this_checkouts_endpoint_running_as_a_service_is_refused(self) -> None:
        # The endpoint on the port says it is this checkout's background service, though setup finds no plist, as
        # when the plist was removed after launchd loaded it. launchd would start it again under npm ci, so setup
        # neither drains it nor waits for it.
        pin_another_dependency(self.package)
        calls = self.npm_calls()
        pid = self.start_endpoint(plistlib.loads(self.desired)["ProgramArguments"], True)
        self.assertFalse(self.plist.exists())
        try:
            done = subprocess.run(  # nosec B603
                ["node", str(self.package / "script" / "setup.mjs")],
                env={**self.env, f"{ENV_PREFIX}_PORT": str(self.port)},
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except subprocess.TimeoutExpired:
            self.fail("setup waited for a service's endpoint, which launchd would start again")
        out = done.stdout + done.stderr
        self.assertNotEqual(done.returncode, 0, out)
        self.assertFalse(calls.exists(), out)
        self.assertIn("runs as a background service", out)
        self.assertIn("--revert-service", out)
        self.assertIn(f"launchctl bootout gui/{os.getuid()}/{LABEL}", out)
        self.assertEqual(self.drains(), [], out)
        row = provider_core.process_row(pid)
        self.assertTrue(row is not None and not row[0].startswith("Z"), "the service's endpoint still runs")

    def test_a_changed_lock_with_this_checkouts_endpoint_code_running_elsewhere_is_refused(self) -> None:
        # A process that runs this checkout's endpoint code without answering on setup's port, as an endpoint on
        # another port, or a model-list read, does.
        pin_another_dependency(self.package)
        calls = self.npm_calls()
        other = subprocess.Popen(  # nosec B603
            [sys.executable, "-c", "import time; time.sleep(600)", str(self.package / "endpoint" / "endpoint.py")]
        )
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        done = self.setup(self.port)
        out = done.stdout + done.stderr
        self.assertNotEqual(done.returncode, 0, out)
        self.assertFalse(calls.exists(), out)
        self.assertIn(f"process {other.pid}", out)


if __name__ == "__main__":
    if sys.argv[1:] == ["--write"]:
        TABLE.write_text(stated())
        print(f"wrote {len(rows())} rows to {TABLE}")
    else:
        unittest.main()
