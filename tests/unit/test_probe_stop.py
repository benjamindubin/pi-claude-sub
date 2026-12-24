"""A stopped `models` or `usage` command ends the program it started and removes its temporary folder. Pi stops these
commands with SIGTERM, a closing terminal with SIGHUP and Ctrl+C with SIGINT."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time
import unittest
from itertools import product
from pathlib import Path

from tests.core.temp_folders import temp_folder

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "endpoint"), str(ROOT / "endpoint" / "core")]

import endpoint  # noqa: E402

SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)

# The real command line, with a program that never answers in place of Node.
RUN = """
import signal
import sys
from pathlib import Path
from unittest import mock
# This test may itself run where a stop signal is ignored, as under nohup, and the command would inherit that.
for number in (signal.SIGHUP, signal.SIGTERM):
    signal.signal(number, signal.SIG_DFL)
signal.signal(signal.SIGINT, signal.default_int_handler)
sys.path.insert(0, sys.argv[1])
import endpoint
import claude_connector
program = Path(sys.argv[2])
with mock.patch.object(claude_connector, "check_worker", return_value=program):
    with mock.patch.object(claude_connector.ClaudeConnector, "launch", return_value={"exe": program, "env": {}}):
        raise SystemExit(endpoint.main(sys.argv[3:]))
"""

# The same, with the signal in argv[3] sent at one moment: once the program runs and before its start has returned.
RUN_STOPPED_AT_START = """
import os
import subprocess
import sys
import time
start = subprocess.Popen._execute_child
def start_and_stop(self, *args, **kwargs):
    start(self, *args, **kwargs)
    if self.args[0] == sys.argv[2]:
        while not os.path.exists(os.path.join(os.path.dirname(sys.argv[2]), "started")):
            time.sleep(0.005)
        os.kill(os.getpid(), number)
        time.sleep(0.05)
subprocess.Popen._execute_child = start_and_stop
number = int(sys.argv.pop(3))
""" + RUN.replace("for number in", "for each in").replace(
    "signal.signal(number, signal.SIG_DFL)", "signal.signal(each, signal.SIG_DFL)"
)


# The same, with the signal sent as the command looks whether the program, which has given its answer, still runs.
RUN_STOPPED_AT_END = """
import os
import subprocess
import sys
import time
import signal
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/core"]
import claude_connector
import provider_core
def read_probe(*args):
    while not os.path.exists(os.path.join(os.path.dirname(sys.argv[2]), "started")):
        time.sleep(0.005)
    raise provider_core.ProviderError(500, "api_error", "no answer")
claude_connector.read_probe = read_probe
look = subprocess.Popen.poll
sent = []
def look_and_stop(self):
    if self.args[0] == sys.argv[2] and not sent:
        sent.append(True)
        os.kill(os.getpid(), number)
        time.sleep(0.05)
    return look(self)
subprocess.Popen.poll = look_and_stop
number = int(sys.argv.pop(3))
""" + RUN.replace("for number in", "for each in").replace(
    "signal.signal(number, signal.SIG_DFL)", "signal.signal(each, signal.SIG_DFL)"
)


class ProbeStopTest(unittest.TestCase):
    def test_a_stopped_command_ends_its_program_and_leaves_no_folder(self) -> None:
        for command in (["models", "--refresh"], ["usage"]):
            for number in SIGNALS:
                with self.subTest(command=command[0], signal=number.name):
                    self.stop(command, number)

    def test_a_stop_while_the_program_starts_or_is_being_ended_still_ends_it(self) -> None:
        for (moment, run), number in product((("start", RUN_STOPPED_AT_START), ("end", RUN_STOPPED_AT_END)), SIGNALS):
            with self.subTest(moment=moment, signal=number.name):
                folder = temp_folder(self, "stop-start-")
                scratch = folder / "scratch"
                scratch.mkdir()
                started = folder / "started"
                program = folder / "program"
                program.write_text(
                    f"#!/bin/sh\necho $$ > '{started}.part'\nmv '{started}.part' '{started}'\n"
                    "while :; do sleep 5 & wait; done\n"
                )
                program.chmod(0o755)
                done = subprocess.run(  # nosec B603
                    [
                        sys.executable,
                        "-B",
                        "-c",
                        run,
                        str(ROOT / "endpoint"),
                        str(program),
                        str(int(number)),
                        "usage",
                    ],
                    env={**os.environ, "TMPDIR": str(scratch)},
                    capture_output=True,
                    text=True,
                    timeout=60,
                    check=False,
                )
                pid = int(started.read_text())
                try:
                    with self.assertRaises(ProcessLookupError, msg=done.stderr):
                        os.kill(pid, 0)
                finally:
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.killpg(pid, signal.SIGKILL)
                self.assertEqual(done.returncode, 128 + number, done.stderr)
                self.assertEqual(sorted(path.name for path in scratch.iterdir()), [], done.stderr)

    def test_a_signal_the_caller_ignores_stays_ignored(self) -> None:
        held = signal.signal(signal.SIGHUP, signal.SIG_IGN)
        self.addCleanup(signal.signal, signal.SIGHUP, held)
        self.addCleanup(signal.signal, signal.SIGTERM, signal.signal(signal.SIGTERM, signal.SIG_DFL))
        with endpoint.unwinding_on_stop():
            self.assertIs(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)
            self.assertIsNot(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)
        self.assertIs(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)
        self.assertIs(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)

    def stop(self, command: list[str], number: signal.Signals) -> None:
        folder = temp_folder(self, "stop-")
        scratch = folder / "scratch"
        scratch.mkdir()
        started = folder / "started"
        program = folder / "program"
        # It takes a moment to end, so the signals below also land while the command cleans up. It names itself only
        # once it is running, and is read whole because the rename is one step.
        program.write_text(
            "#!/bin/sh\ntrap 'sleep 0.2; exit 0' TERM\n"
            f"echo $$ > '{started}.part'\nmv '{started}.part' '{started}'\n"
            "while :; do sleep 5 & wait; done\n"
        )
        program.chmod(0o755)
        run = subprocess.Popen(  # nosec B603
            [sys.executable, "-B", "-c", RUN, str(ROOT / "endpoint"), str(program), *command],
            env={**os.environ, "TMPDIR": str(scratch)},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )

        def clean_up() -> None:
            if run.poll() is None:
                run.kill()
                run.communicate()
            if started.exists():
                # The program leads a process group of its own. Usually the command has already ended it.
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(int(started.read_text()), signal.SIGKILL)

        self.addCleanup(clean_up)
        while not started.exists() and run.poll() is None:
            time.sleep(0.005)
        self.assertIsNone(run.poll(), run.stderr.read() if run.poll() is not None and run.stderr else "")
        self.assertNotEqual(list(scratch.iterdir()), [], "the command has its folder while it waits")
        # Again and again, as when a terminal closes and Pi then stops the command as well.
        while run.poll() is None:
            run.send_signal(number)
            time.sleep(0.005)
        _, errors = run.communicate()
        self.assertEqual(sorted(path.name for path in scratch.iterdir()), [], errors)
        with self.assertRaises(ProcessLookupError):
            os.kill(int(started.read_text()), 0)
