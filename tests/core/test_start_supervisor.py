"""The start supervisor retains its group leader until cleanup or handoff."""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import select
import subprocess
import sys
import time
import unittest
from typing import Any
from unittest.mock import Mock, patch

from tests.core.support import ROOT
from tests.core.temp_folders import temp_folder

_CORE_DIR = str(ROOT / "endpoint" / "core")
if _CORE_DIR not in sys.path:
    sys.path.insert(0, _CORE_DIR)
import process_table  # noqa: E402

SUPERVISOR = ROOT / "endpoint" / "core" / "start_supervisor.py"


def row(pid: int) -> tuple[int, int, str] | None:
    ok, entry = process_table.try_inspect_process(pid)
    if ok:
        return (entry.ppid, entry.pgid, entry.state) if entry is not None else None
    result = subprocess.run(
        ["/bin/ps", "-o", "ppid=,pgid=,stat=", "-p", str(pid)], capture_output=True, text=True, check=False
    )
    fields = result.stdout.split()
    return (int(fields[0]), int(fields[1]), fields[2]) if len(fields) >= 3 else None


def wait_for(check: Any) -> None:
    deadline = time.monotonic() + 15
    while not check():
        if time.monotonic() >= deadline:
            raise AssertionError("the expected process state did not arrive")
        time.sleep(0.01)


class SupervisorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.home = temp_folder(self, "supervisor-")
        self.log = (self.home / "log").open("w+")
        self.addCleanup(self.log.close)

    def start(self, script: str, before: str = "") -> subprocess.Popen[str]:
        """Start the supervisor of a program with this script. `before` is Python that runs first in the supervisor."""
        target = self.home / "target.py"
        target.write_text(script)
        supervisor = [str(SUPERVISOR)]
        if before:
            rest = "import runpy, sys\nsys.argv = sys.argv[1:]\nrunpy.run_path(sys.argv[0], run_name='__main__')\n"
            supervisor = ["-c", f"{before}\n{rest}", str(SUPERVISOR)]
        proc = subprocess.Popen(
            [sys.executable, "-B", "-u", *supervisor, sys.executable, "-B", str(target)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.log,
            text=True,
        )

        def finish() -> None:
            try:
                if proc.stdin and not proc.stdin.closed:
                    proc.stdin.close()
                try:
                    proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                    raise
            finally:
                if proc.stdout:
                    proc.stdout.close()

        self.addCleanup(finish)
        return proc

    def command(self, proc: subprocess.Popen[str], command: str) -> dict[str, Any]:
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(command + "\n")
        proc.stdin.flush()
        self.assertTrue(select.select([proc.stdout], [], [], 15)[0], f"no answer to {command}")
        line = proc.stdout.readline()
        self.assertTrue(line, f"supervisor exited before answering {command}")
        answer: dict[str, Any] = json.loads(line)
        return answer

    def test_no_child_is_started_if_the_caller_disappears_before_start(self) -> None:
        marker = self.home / "started"
        proc = self.start(f"from pathlib import Path\nPath({str(marker)!r}).touch()\n")
        assert proc.stdin is not None
        proc.stdin.close()
        self.assertEqual(proc.wait(timeout=15), 0)
        self.assertFalse(marker.exists())

    def test_an_exited_leader_is_retained_until_cleanup_stops_its_descendant(self) -> None:
        for stopped in (False, True):
            with self.subTest(stopped=stopped):
                marker = self.home / f"descendant-{stopped}"
                script = (
                    "import os, signal\n"
                    "r, w = os.pipe()\n"
                    "child = os.fork()\n"
                    "if child == 0:\n"
                    "    os.close(r)\n"
                    "    os.write(w, b'r')\n"
                    "    os.close(w)\n"
                    + ("    os.kill(os.getpid(), signal.SIGSTOP)\n" if stopped else "")
                    + "    while True: signal.pause()\n"
                    "os.close(w)\n"
                    "os.read(r, 1)\n"
                    + ("os.waitpid(child, os.WUNTRACED)\n" if stopped else "")
                    + f"open({str(marker)!r}, 'w').write(str(child))\n"
                    "os._exit(17)\n"
                )
                proc = self.start(script)
                leader = int(self.command(proc, "start")["pid"])
                wait_for(lambda m=marker, p=leader: m.exists() and (row(p) or (0, 0, ""))[2].startswith("Z"))
                descendant = int(marker.read_text())
                leader_row = row(leader)
                assert leader_row is not None
                self.assertEqual(leader_row[:2], (proc.pid, leader))
                self.assertTrue(leader_row[2].startswith("Z"))
                before = row(descendant)
                self.assertIsNotNone(before)
                assert before is not None
                self.assertEqual(before[1], leader)
                self.assertEqual(before[2].startswith("T"), stopped)
                self.assertTrue(self.command(proc, "status")["exited"])
                self.assertTrue(self.command(proc, "stop")["stopped"])
                self.assertEqual(proc.wait(timeout=15), 0)
                self.assertIsNone(row(leader), "the supervisor did not reap its leader")
                after = row(descendant)
                self.assertTrue(after is None or after[2].startswith("Z"), str(after))

    def test_parent_loss_ends_the_started_group(self) -> None:
        marker = self.home / "ready"
        proc = self.start(f"import os, signal\nopen({str(marker)!r}, 'w').write(str(os.getpid()))\nsignal.pause()\n")
        leader = int(self.command(proc, "start")["pid"])
        wait_for(marker.exists)
        assert proc.stdin is not None
        proc.stdin.close()
        self.assertEqual(proc.wait(timeout=15), 0)
        self.assertIsNone(row(leader))

    def test_supervisor_termination_ends_the_started_group(self) -> None:
        marker = self.home / "ready"
        proc = self.start(f"import os, signal\nopen({str(marker)!r}, 'w').write(str(os.getpid()))\nsignal.pause()\n")
        leader = int(self.command(proc, "start")["pid"])
        wait_for(marker.exists)
        proc.terminate()
        self.assertEqual(proc.wait(timeout=15), 0)
        self.assertIsNone(row(leader))

    def test_handoff_releases_the_reservation_without_stopping_the_endpoint(self) -> None:
        ready = self.home / "ready"
        gate = self.home / "gate"
        os.mkfifo(gate)
        gate_fd = os.open(gate, os.O_RDWR | os.O_NONBLOCK)
        self.addCleanup(os.close, gate_fd)
        proc = self.start(
            f"import os\nopen({str(ready)!r}, 'w').write(str(os.getpid()))\n"
            f"fd = os.open({str(gate)!r}, os.O_RDONLY)\nos.read(fd, 1)\nos.close(fd)\n"
        )
        leader = int(self.command(proc, "start")["pid"])
        wait_for(ready.exists)
        try:
            self.assertTrue(self.command(proc, "handoff")["handed_off"])
            self.assertEqual(proc.wait(timeout=15), 0)
            self.assertIsNotNone(row(leader))
        finally:
            os.write(gate_fd, b"x")
        wait_for(lambda: row(leader) is None or (row(leader) or (0, 0, ""))[2].startswith("Z"))

    def responsible(self, before: str = "") -> tuple[int, int]:
        """Start a program that asks macOS which process is responsible for it. Returns its id and the answer."""
        said = self.home / "said"
        proc = self.start(
            "import ctypes, os, signal\n"
            "answer = ctypes.CDLL(None).responsibility_get_pid_responsible_for_pid(os.getpid())\n"
            f"open({str(said) + '.new'!r}, 'w').write(str(answer))\nos.rename({str(said) + '.new'!r}, {str(said)!r})\n"
            "signal.pause()\n",
            before,
        )
        leader = int(self.command(proc, "start")["pid"])
        wait_for(said.exists)
        return leader, int(said.read_text())

    @unittest.skipUnless(sys.platform == "darwin", "only macOS names a responsible process")
    def test_the_endpoint_is_its_own_responsible_process(self) -> None:
        leader, answer = self.responsible()
        self.assertEqual(answer, leader)
        self.assertEqual((self.home / "log").read_text(), "")

    @unittest.skipUnless(sys.platform == "darwin", "only macOS names a responsible process")
    def test_the_endpoint_starts_and_says_so_when_macos_cannot_make_it_its_own_responsible_process(self) -> None:
        # Both calls are not part of Apple's documented interface, so a later macOS can lack them or refuse them.
        lacking = "import ctypes\nctypes.CDLL = lambda _name: object()"
        refusing = (
            "import ctypes\nsystem = ctypes.CDLL(None)\n"
            "class Refuses:\n"
            "    def __getattr__(self, name):\n"
            "        return (lambda *_: 1) if 'disclaim' in name else getattr(system, name)\n"
            "ctypes.CDLL = lambda _name: Refuses()"
        )
        for number, before in enumerate((lacking, refusing), 1):
            with self.subTest(before):
                (self.home / "said").unlink(missing_ok=True)
                leader, answer = self.responsible(before)
                self.assertNotEqual(answer, leader)
                log = (self.home / "log").read_text()
                self.assertEqual(log.count("counts as a part of the program that started it"), number, log)

    def test_group_signals_precede_reaping_and_zombie_only_needs_no_group_signal(self) -> None:
        spec = importlib.util.spec_from_file_location("start_supervisor", SUPERVISOR)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        for initial in ("S", "Z"):
            with self.subTest(initial=initial):
                calls = Mock()
                with contextlib.ExitStack() as stack:
                    stack.enter_context(patch.object(module.os, "kill", calls.leader))
                    stack.enter_context(patch.object(module.os, "killpg", calls.group))
                    stack.enter_context(patch.object(module.os, "waitpid", calls.reap))
                    stack.enter_context(patch.object(module.os, "read", side_effect=[b"G", b""]))
                    stack.enter_context(patch.object(module.os, "close"))
                    tables = [[(42, 42, initial)], [(42, 42, "Z")]]
                    stack.enter_context(patch.object(module, "processes", side_effect=tables))
                    stack.enter_context(patch.object(module.time, "sleep"))
                    module.end_group(42, 3)
                order = [name for name, _, _ in calls.mock_calls]
                self.assertEqual(order, ["leader", "group", "reap"] if initial == "S" else ["leader", "reap"])


class DesktopStatusTest(unittest.TestCase):
    def setUp(self) -> None:
        self.attempt = temp_folder(self, "desktop-status-")
        spec = importlib.util.spec_from_file_location("start_supervisor", SUPERVISOR)
        assert spec is not None and spec.loader is not None
        self.supervisor = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.supervisor)
        self.start = self.supervisor.DesktopStart("launchctl", "gui/501/example", str(self.attempt))

    def test_wrapper_records_child_status_before_removing_its_job(self) -> None:
        for script, expected in (
            ("raise SystemExit(23)", 23),
            ("import os, signal; os.kill(os.getpid(), signal.SIGTERM)", -15),
        ):
            with self.subTest(expected=expected):

                def bootout(
                    tool: str, args: list[str], timeout: float, expected_status: int = expected
                ) -> subprocess.CompletedProcess[str]:
                    self.assertEqual(args, ["bootout", "gui/501/example"])
                    reported = json.loads((self.attempt / "exit.json").read_text())
                    self.assertEqual(reported, {"returncode": expected_status})
                    return subprocess.CompletedProcess(args, 0, "", "")

                with patch.object(self.supervisor, "launchctl", side_effect=bootout):
                    self.assertEqual(
                        self.supervisor.desktop_job(
                            "launchctl", "gui/501/example", str(self.attempt), [sys.executable, "-B", "-c", script]
                        ),
                        expected,
                    )
                self.assertFalse((self.attempt / "endpoint.log").exists())

    def test_report_separates_observed_exit_missing_job_and_live_job(self) -> None:
        for output, code, record, expected in (
            ("", 113, {"returncode": 23}, {"pid": 42, "exited": True, "exit_status": 23}),
            ("", 113, {"returncode": -15}, {"pid": 42, "exited": True, "exit_signal": 15}),
            ("", 113, None, {"pid": 42, "disappeared": True}),
            ("state = not running\nlast exit code = 17\n", 0, None, {"pid": 42, "exited": True, "exit_status": 17}),
            ("state = running\nlast exit code = 17\n", 0, None, {"pid": 42, "exited": False}),
        ):
            with self.subTest(expected=expected):
                (self.attempt / "pid").write_text("42")
                report = self.attempt / "exit.json"
                report.unlink(missing_ok=True)
                if record is not None:
                    report.write_text(json.dumps(record))
                response = subprocess.CompletedProcess([], code, output, "")
                printed = patch.object(self.supervisor, "launchctl", return_value=response)
                with printed, patch.object(self.supervisor, "answer") as reply:
                    self.start.status()
                reply.assert_called_once_with(**expected)


if __name__ == "__main__":
    unittest.main()
