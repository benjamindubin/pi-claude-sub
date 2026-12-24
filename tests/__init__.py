"""The tests. Pi's agent folder and XDG_STATE_HOME are temporary folders before discovery, so no test writes the files
that Pi, the sandbox launcher, and the live endpoints keep in the account's folders."""

import atexit
import contextlib
import os

from tests.core.temp_folders import scratch_folder

_folders = contextlib.ExitStack()
atexit.register(_folders.close)
os.environ["XDG_STATE_HOME"] = str(_folders.enter_context(scratch_folder("tests-xdg-state-")))
os.environ["PI_CODING_AGENT_DIR"] = str(_folders.enter_context(scratch_folder("tests-agent-")))
