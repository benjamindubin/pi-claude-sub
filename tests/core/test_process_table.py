"""Process-table helpers work without setuid /bin/ps, detect zombies, and fail closed on incomplete scans."""

from __future__ import annotations

import contextlib
import errno
import importlib.util
import os
import signal
import struct
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tests.core.support import ROOT, pid_alive, process_state

_CORE_DIR = str(ROOT / "endpoint" / "core")
if _CORE_DIR not in sys.path:
    sys.path.insert(0, _CORE_DIR)
import process_table  # noqa: E402
import provider_core  # noqa: E402

SUPERVISOR = ROOT / "endpoint" / "core" / "start_supervisor.py"
PROCESS_TABLE_SCRIPT = ROOT / "endpoint" / "core" / "process_table.py"


def _deny_ps(*_args: object, **_kwargs: object) -> object:
    raise PermissionError(1, "Operation not permitted", "/bin/ps")


class ProcessTableTest(unittest.TestCase):
    def test_support_liveness_works_without_bin_ps_for_live_zombie_and_reaped_children(self) -> None:
        live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        zombie = subprocess.Popen([sys.executable, "-c", "pass"])
        try:
            with patch.object(subprocess, "run", side_effect=_deny_ps):
                self.assertTrue(pid_alive(live.pid))
                self.assertNotEqual(process_state(live.pid), "")
                self.assertFalse(process_state(live.pid).startswith("Z"))

                deadline = time.monotonic() + 5
                while not process_state(zombie.pid).startswith("Z"):
                    if time.monotonic() >= deadline:
                        self.fail(f"zombie state never observed (got {process_state(zombie.pid)!r})")
                    time.sleep(0.01)
                self.assertFalse(pid_alive(zombie.pid), "a zombie child must not count as alive")

                live.kill()
                live.wait(timeout=10)
                self.assertFalse(pid_alive(live.pid))
                self.assertEqual(process_state(live.pid), "")
        finally:
            if live.poll() is None:
                live.kill()
                live.wait(timeout=10)
            zombie.wait(timeout=10)

    def test_process_alive_falls_back_to_os_kill_when_kernel_table_is_unavailable(self) -> None:
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            with patch.object(process_table, "try_inspect_process", return_value=(False, None)):
                self.assertTrue(process_table.process_alive(child.pid))
                child.kill()
                child.wait(timeout=10)
                self.assertFalse(process_table.process_alive(child.pid))
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)

    def test_provider_core_reads_process_state_start_and_priority_when_bin_ps_is_denied(self) -> None:
        with patch.object(provider_core, "ps_fields", return_value=None):
            row = provider_core.process_row(os.getpid())
            self.assertIsNotNone(row)
            assert row is not None
            self.assertTrue(row[0] and not row[0].startswith("Z"))
            self.assertIsNotNone(row[1])
            priority = provider_core.scheduling_priority()
            self.assertRegex(priority, r"^\d+$")

    def test_darwin_procargs2_parser_preserves_empty_argv0_and_never_reads_envp(self) -> None:
        # Layout: argc=2, exec_path="/bin/sleep" (10 bytes + 6 NULs to align to 16), argv[0]="", argv[1]="10", envp.
        raw = struct.pack("<i", 2) + b"/bin/sleep" + b"\x00" * 6 + b"\x0010\x00API_KEY=must_not_appear\x00"
        parsed = process_table._parse_darwin_procargs2(raw)
        self.assertEqual(parsed, " 10")
        self.assertNotIn("API_KEY", parsed or "")
        self.assertNotIn("must_not_appear", parsed or "")

        if sys.platform == "darwin":
            sentinel = f"ENV_SENTINEL_{os.getpid()}"
            child = subprocess.Popen(
                ["", "30"],
                executable="/bin/sleep",
                env={"BRIDGE_SECRET_PROBE": sentinel},
            )
            try:
                time.sleep(0.05)
                cmd = process_table.process_command(child.pid)
                self.assertIsNotNone(cmd)
                self.assertNotIn("BRIDGE_SECRET_PROBE", cmd or "")
                self.assertNotIn(sentinel, cmd or "")
            finally:
                child.kill()
                child.wait(timeout=10)

    def test_linux_stat_fields_tolerates_non_utf8_process_name(self) -> None:
        stat_bytes = b"1234 (bad\xffname) S 1 1234 1234 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 999 0 0\n"
        with patch.object(Path, "read_bytes", return_value=stat_bytes):
            ok, fields = process_table._linux_stat_fields(1234)
        self.assertTrue(ok)
        self.assertIsNotNone(fields)
        assert fields is not None
        self.assertEqual(fields[0], "S")
        self.assertEqual(fields[process_table.LINUX_STAT_PPID_INDEX], "1")

        status_bytes = b"Name:\tfake\rUid:\t0\t0\t0\t0\nUid:\t1000\t501\t501\t501\n"
        with patch.object(Path, "read_bytes", return_value=status_bytes):
            self.assertEqual(process_table._linux_euid(1234), 501)

    def test_list_matching_pids_fails_closed_on_same_uid_denial_or_unexpected_errors(self) -> None:
        me = os.getpid()
        my_uid = os.geteuid()
        other_uid = my_uid + 1
        same_uid_live = process_table.ProcessRow(pid=999_991, ppid=1, pgid=999_991, state="S", started=1.0, uid=my_uid)
        other_uid_live = process_table.ProcessRow(
            pid=999_992, ppid=1, pgid=999_992, state="S", started=1.0, uid=other_uid
        )
        reused_same_uid = process_table.ProcessRow(
            pid=999_992, ppid=1, pgid=999_992, state="S", started=2.0, uid=my_uid
        )
        self_row = process_table.ProcessRow(
            pid=me, ppid=os.getppid(), pgid=os.getpgrp(), state="R", started=1.0, uid=my_uid
        )

        # 1. Self argument read denied -> fail closed.
        with (
            patch.object(process_table, "list_processes", return_value=[self_row, same_uid_live]),
            patch.object(process_table, "_process_command_status", return_value=(None, errno.EPERM)),
        ):
            self.assertIsNone(process_table.list_matching_pids(["needle"]))

        # 2. Same-UID live process denied even when os.kill would also be denied -> fail closed via kernel row.uid.
        def deny_same_uid(pid: int) -> tuple[str | None, int]:
            return ("python3 process_table.py", 0) if pid == me else (None, errno.EPERM)

        with (
            patch.object(process_table, "list_processes", return_value=[self_row, same_uid_live]),
            patch.object(process_table, "_process_command_status", side_effect=deny_same_uid),
            patch.object(process_table, "try_inspect_process", return_value=(True, same_uid_live)),
            patch.object(os, "kill", side_effect=PermissionError),
        ):
            self.assertIsNone(process_table.list_matching_pids(["needle"]))

        # 3. PID reused by a same-UID process after an other-UID snapshot -> re-inspection catches it and fails closed.
        def einval_reused(pid: int) -> tuple[str | None, int]:
            return ("python3 process_table.py", 0) if pid == me else (None, errno.EINVAL)

        with (
            patch.object(process_table, "list_processes", return_value=[self_row, other_uid_live]),
            patch.object(process_table, "_process_command_status", side_effect=einval_reused),
            patch.object(process_table, "try_inspect_process", return_value=(True, reused_same_uid)),
        ):
            self.assertIsNone(process_table.list_matching_pids(["needle"]))

        # 4. Caller effective UID differs from real UID -> target matching effective UID still fails closed.
        with (
            patch.object(os, "getuid", return_value=other_uid),
            patch.object(os, "geteuid", return_value=my_uid),
            patch.object(process_table, "list_processes", return_value=[self_row, same_uid_live]),
            patch.object(process_table, "_process_command_status", side_effect=deny_same_uid),
            patch.object(process_table, "try_inspect_process", return_value=(True, same_uid_live)),
        ):
            self.assertIsNone(process_table.list_matching_pids(["needle"]))

        # 5. Unexpected EIO on any live process (even another UID) -> fail closed.
        def eio_other(pid: int) -> tuple[str | None, int]:
            return ("python3 process_table.py", 0) if pid == me else (None, errno.EIO)

        with (
            patch.object(process_table, "list_processes", return_value=[self_row, other_uid_live]),
            patch.object(process_table, "_process_command_status", side_effect=eio_other),
            patch.object(process_table, "try_inspect_process", return_value=(True, other_uid_live)),
        ):
            self.assertIsNone(process_table.list_matching_pids(["needle"]))

        # 6. Live other-UID EPERM and genuinely exited same-UID process are tolerated cleanly.
        def mixed_expected(pid: int) -> tuple[str | None, int]:
            if pid == me:
                return ("python3 process_table.py", 0)
            if pid == other_uid_live.pid:
                return (None, errno.EPERM)
            return (None, errno.ESRCH)

        def inspect_mixed(pid: int) -> tuple[bool, process_table.ProcessRow | None]:
            return (True, other_uid_live) if pid == other_uid_live.pid else (True, None)

        with (
            patch.object(process_table, "list_processes", return_value=[self_row, other_uid_live, same_uid_live]),
            patch.object(process_table, "_process_command_status", side_effect=mixed_expected),
            patch.object(process_table, "try_inspect_process", side_effect=inspect_mixed),
        ):
            self.assertEqual(process_table.list_matching_pids(["needle"]), [])

    def test_start_supervisor_fails_closed_without_table_and_detects_unreaped_zombie(self) -> None:
        spec = importlib.util.spec_from_file_location("start_supervisor", SUPERVISOR)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        with patch.object(module.subprocess, "run", side_effect=_deny_ps):
            table = module.processes()
            self.assertTrue(any(pid == os.getpid() for pid, _, _ in table))

        calls = Mock()
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(module.process_table, "list_processes", return_value=None))
            stack.enter_context(patch.object(module.subprocess, "run", side_effect=_deny_ps))
            stack.enter_context(patch.object(module.os, "kill", calls.leader))
            stack.enter_context(patch.object(module.os, "killpg", calls.group))
            stack.enter_context(patch.object(module.os, "waitpid", calls.reap))
            stack.enter_context(patch.object(module.os, "read", side_effect=[b"G", b""]))
            stack.enter_context(patch.object(module.os, "close"))
            with self.assertRaises(RuntimeError):
                module.processes()
            with self.assertRaises(RuntimeError):
                module.end_group(42, 3)
        self.assertEqual([name for name, _, _ in calls.mock_calls], ["leader", "group"])
        calls.group.assert_called_once_with(42, signal.SIGKILL)
        calls.reap.assert_not_called()

        zombie = subprocess.Popen([sys.executable, "-c", "pass"])
        try:
            deadline = time.monotonic() + 5
            while not process_state(zombie.pid).startswith("Z"):
                if time.monotonic() >= deadline:
                    self.fail("zombie child never appeared")
                time.sleep(0.01)
            with (
                patch.object(module.process_table, "list_processes", return_value=None),
                patch.object(module.subprocess, "run", side_effect=_deny_ps),
            ):
                self.assertTrue(module.child_exited(zombie.pid))
            self.assertTrue(process_state(zombie.pid).startswith("Z"), "child_exited must not reap the zombie")

            # If waitid itself is rejected by the runtime (e.g. ENOSYS/EPERM), child_exited falls back cleanly.
            with (
                patch.object(module.os, "waitid", side_effect=OSError(errno.ENOSYS, "not implemented"), create=True),
                patch.object(module.os, "P_PID", getattr(os, "P_PID", 1), create=True),
                patch.object(module.os, "WEXITED", getattr(os, "WEXITED", 1), create=True),
                patch.object(module.os, "WNOHANG", getattr(os, "WNOHANG", 2), create=True),
                patch.object(module.os, "WNOWAIT", getattr(os, "WNOWAIT", 4), create=True),
            ):
                self.assertTrue(module.child_exited(zombie.pid))
        finally:
            zombie.wait(timeout=10)

    def test_cli_outputs_rows_info_and_pid_only_match_preserving_newlines_without_echoing_args(self) -> None:
        me = str(os.getpid())
        info = subprocess.run(
            [sys.executable, "-B", str(PROCESS_TABLE_SCRIPT), "info", me],
            capture_output=True,
            text=True,
            check=True,
        )
        fields = info.stdout.strip().split()
        self.assertGreaterEqual(len(fields), 3)
        self.assertEqual(int(fields[0]), os.getppid())
        self.assertFalse(fields[2].startswith("Z"))

        rows = subprocess.run(
            [sys.executable, "-B", str(PROCESS_TABLE_SCRIPT), "rows"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertTrue(any(line.split()[0] == me for line in rows.stdout.splitlines() if line.strip()))

        needle = f"bridge-newline-match-{os.getpid()}"
        arg_secret = f"CLI_ARG_SECRET_{os.getpid()}"
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)", f"first-line\n{needle}", arg_secret],
        )
        try:
            time.sleep(0.05)
            matched = subprocess.run(
                [sys.executable, "-B", str(PROCESS_TABLE_SCRIPT), "match", needle],
                capture_output=True,
                text=True,
                check=True,
            )
            lines = [line.strip() for line in matched.stdout.splitlines() if line.strip()]
            self.assertEqual(lines, [str(child.pid)], f"expected only matching PID, got: {lines!r}")
            self.assertNotIn(arg_secret, matched.stdout)
            self.assertNotIn(needle, matched.stdout)
        finally:
            child.kill()
            child.wait(timeout=10)


if __name__ == "__main__":
    unittest.main()
