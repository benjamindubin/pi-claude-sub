"""The stand-in for launchd ends with its test, also when nobody is left to stop it."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
import unittest

from tests.core.support import ROOT, pid_alive
from tests.core.temp_folders import temp_folder


class FakeLaunchdEndsTest(unittest.TestCase):
    def test_the_endpoint_ends_when_the_folder_of_its_test_is_gone(self) -> None:
        for command in ("endpoint", "supervise"):
            with self.subTest(command):
                world = temp_folder(self, "fake-launchd-")
                args = ["--port", "0", "--root", str(ROOT), "--state", str(world), "--service"]
                started = subprocess.Popen(  # nosec B603
                    [sys.executable, "-B", str(ROOT / "tests/core/fake_launchd.py"), command, *args],
                    env={**os.environ, "FAKE_LAUNCHD_WORLD": str(world)},
                    start_new_session=True,
                )
                self.addCleanup(started.wait)
                self.addCleanup(started.kill)
                wanted = 1 if command == "endpoint" else 2  # the supervisor has a child of its own
                log = world / "endpoints"
                pids: list[int] = []
                deadline = time.monotonic() + 20
                while len(pids) < wanted and time.monotonic() < deadline:
                    time.sleep(0.02)
                    pids = [int(line) for line in log.read_text().split()] if log.exists() else []
                self.assertEqual(len(pids), wanted)
                shutil.rmtree(world)
                self.assertEqual(started.wait(20), 0)
                while any(map(pid_alive, pids)) and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertEqual([pid for pid in pids if pid_alive(pid)], [])
