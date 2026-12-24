"""How the core reads a request and replays a history, without starting an endpoint."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "endpoint" / "core"))

import provider_core  # noqa: E402

from tests.core.support import TOOLS, pid_alive, process_state  # noqa: E402
from tests.core.temp_folders import temp_folder  # noqa: E402


class ToolListTest(unittest.TestCase):
    def test_pi_read_only_tools_are_marked_read_only_and_the_others_are_not(self) -> None:
        tools = {t["name"]: t for t in provider_core.request_tools({"tools": TOOLS})}
        for name in ("read", "grep", "find", "ls"):
            self.assertEqual(tools[name].get("annotations"), {"readOnlyHint": True}, name)
        for name in ("bash", "edit", "write"):
            self.assertNotIn("annotations", tools[name], name)

    def test_no_tool_carries_a_result_size_override(self) -> None:
        for tool in provider_core.request_tools({"tools": TOOLS}):
            self.assertNotIn("_meta", tool, tool["name"])


class ReplayTest(unittest.TestCase):
    HISTORY = [  # noqa: RUF012
        {"role": "user", "content": "Read a file."},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_1", "name": "read", "input": {"p": 1}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "the text"}]},
        {"role": "user", "content": "Now answer."},
    ]

    def test_an_earlier_tool_call_is_replayed_as_a_sentence_naming_the_native_tool(self) -> None:
        prompt = provider_core.render_prompt(self.HISTORY, None, lambda name: f"the tool cli__{name}")
        self.assertIn("you called the tool cli__read through your tool interface", prompt)
        self.assertIn('call id toolu_1, with these arguments: {"p": 1}', prompt)
        self.assertIn("(Result of call id toolu_1:\nthe text\n)", prompt)

    def test_a_replay_has_no_call_shaped_text_and_says_text_runs_nothing(self) -> None:
        prompt = provider_core.render_prompt(self.HISTORY)
        for shape in ("[tool call", "[tool result", "<invoke", "<function_calls>"):
            self.assertNotIn(shape, prompt)
        self.assertIn("text that describes or imitates a tool call runs nothing", prompt)

    def test_a_thinking_block_with_an_empty_signature_leaves_the_session_rule_unchanged(self) -> None:
        # The endpoint streams thinking with an empty signature, and Pi replays it as a thinking block.
        replayed = [
            {"role": "user", "content": "Explain the cache."},
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "first, the prefix", "signature": ""},
                    {"type": "text", "text": "The prefix is cached."},
                ],
            },
            {"role": "user", "content": "And the rest?"},
        ]
        without = [
            {"role": "user", "content": "Explain the cache."},
            {"role": "assistant", "content": [{"type": "text", "text": "The prefix is cached."}]},
            {"role": "user", "content": "And the rest?"},
        ]
        self.assertEqual(
            provider_core.normalized_messages(replayed),
            provider_core.normalized_messages(without),
        )
        prompt = provider_core.render_prompt(replayed)
        self.assertNotIn("first, the prefix", prompt)
        self.assertIn("The prefix is cached.", prompt)


class OwnerTest(unittest.TestCase):
    def test_the_owner_header_is_read_as_a_pid_and_a_start_time(self) -> None:
        self.assertEqual(provider_core.pi_owner({"x-pi-process": "123:1794000000"}), (123, 1794000000))
        for bad in ("123", "x:1", "1:2:3", "", None):
            self.assertIsNone(provider_core.pi_owner({"x-pi-process": bad}), bad)
        self.assertIsNone(provider_core.pi_owner(None))

    def test_a_live_process_is_alive_and_an_ended_one_or_a_reused_pid_is_not(self) -> None:
        started = round(time.time() - 1)
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            observed = provider_core.process_start(child.pid)
            self.assertIsNotNone(observed)
            assert observed is not None
            self.assertTrue(provider_core.owner_alive((child.pid, round(observed))))
            # The same pid with a start time far from the real one is another process.
            self.assertFalse(provider_core.owner_alive((child.pid, started - 3600)))
        finally:
            child.kill()
            child.wait()
        self.assertFalse(provider_core.owner_alive((child.pid, started)))

    def test_a_process_that_has_exited_and_waits_to_be_collected_is_not_alive(self) -> None:
        # A child that exits at once and that this test collects only at the end: until then, a zombie that still
        # answers signal 0.
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        try:
            while not process_state(child.pid).startswith("Z"):
                time.sleep(0.01)
            started = provider_core.process_start(child.pid)
            self.assertIsNotNone(started)
            assert started is not None
            self.assertFalse(provider_core.owner_alive((child.pid, round(started))), "a zombie owner has ended")
            self.assertFalse(pid_alive(child.pid), "the tests' check counts a zombie as stopped")
        finally:
            child.wait()


class StateHomeTest(unittest.TestCase):
    """The state folder: the package's override, else <XDG_STATE_HOME>/<stateDir> when XDG_STATE_HOME is absolute,
    else ~/.local/state/<stateDir>, where ~ is HOME, as the extension and setup find it."""

    def setUp(self) -> None:
        self.name = str(provider_core.CONFIG["stateDir"])
        self.override = f"{provider_core.ENV_PREFIX}_STATE_DIR"
        self.base = temp_folder(self, "state-home-")
        # The account database names another folder than HOME, so a rule that reads it instead of HOME shows.
        account = mock.patch("provider_core.pwd.getpwuid", return_value=mock.Mock(pw_dir=str(self.base / "account")))
        account.start()
        self.addCleanup(account.stop)
        self.home = self.base / "home"

    def environment(self, **values: str) -> Any:
        patch = mock.patch.dict(os.environ, {"HOME": str(self.home), **values}, clear=False)
        patch.start()
        self.addCleanup(patch.stop)
        if self.override not in values:
            os.environ.pop(self.override, None)
        if "XDG_STATE_HOME" not in values:
            os.environ.pop("XDG_STATE_HOME", None)

    def test_an_absolute_xdg_state_home_holds_the_state_folder_and_a_relative_one_is_ignored(self) -> None:
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "XDG_STATE_HOME": "/srv/state"}, clear=False):
            os.environ.pop(self.override, None)
            self.assertEqual(provider_core.state_home(), Path("/srv/state") / self.name)
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "XDG_STATE_HOME": "relative/state"}, clear=False):
            os.environ.pop(self.override, None)
            self.assertEqual(provider_core.state_home(), self.home / ".local/state" / self.name)
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": "/srv/state", self.override: "/x/own"}, clear=False):
            self.assertEqual(provider_core.state_home(), Path("/x/own"))

    def test_the_old_folder_is_under_home_not_the_account_database_home(self) -> None:
        self.environment()
        self.assertEqual(provider_core.state_home(), self.home / ".local/state" / self.name)

    def test_an_explicit_xdg_state_home_wins_even_while_only_the_old_folder_exists(self) -> None:
        legacy = self.home / ".local/state" / self.name
        legacy.mkdir(parents=True)
        xdg = self.base / "xdg"
        self.environment(XDG_STATE_HOME=str(xdg))
        self.assertEqual(provider_core.state_home(), xdg / self.name)


class LegacyStateTest(unittest.TestCase):
    """The endpoint's read-only commands never create a folder or copy a file, also when XDG_STATE_HOME was set after
    `~/.local/state` was used."""

    def test_the_read_only_commands_create_no_state_folder_and_copy_nothing(self) -> None:
        name = str(provider_core.CONFIG["stateDir"])
        provider = str(provider_core.CONFIG["provider"])
        folder = str(temp_folder(self, "legacy-state-"))
        home, xdg = Path(folder) / "home", Path(folder) / "xdg"
        legacy = home / ".local/state" / name
        (legacy / "catalog").mkdir(parents=True)
        saved = {"schema": provider_core.CATALOG_SCHEMA, "provider": provider, "models": [{"id": "saved-model"}]}
        (legacy / "catalog" / f"{provider}.json").write_text(json.dumps(saved), encoding="utf-8")
        (legacy / "usage.json").write_text("{}", encoding="utf-8")
        env = {**os.environ, "HOME": str(home), "XDG_STATE_HOME": str(xdg), "PYTHONDONTWRITEBYTECODE": "1"}
        env.pop(f"{provider_core.ENV_PREFIX}_STATE_DIR", None)
        # A stand-in CLI that fails at once, so neither command can reach the real CLI or anything it reads.
        fake = Path(folder) / "fake-cli"
        fake.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        fake.chmod(0o755)
        env[f"{provider_core.ENV_PREFIX}_{str(provider_core.CONFIG['cli']).upper()}"] = str(fake)
        for command in (["models"], ["usage"]):
            subprocess.run(  # nosec B603
                [sys.executable, str(ROOT / "endpoint" / "endpoint.py"), *command],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            self.assertFalse(xdg.exists(), command)
        self.assertEqual(sorted(p.name for p in legacy.rglob("*")), ["catalog", f"{provider}.json", "usage.json"])


class PrivateStateFolderTest(unittest.TestCase):
    """A state folder the endpoint creates is private (0o700), the folder itself and not only the last one."""

    def test_saving_the_model_list_creates_a_private_state_folder(self) -> None:
        folder = str(temp_folder(self, "private-state-"))
        state = Path(folder) / "new-state"
        with mock.patch.dict(os.environ, {f"{provider_core.ENV_PREFIX}_STATE_DIR": str(state)}, clear=False):
            os.environ.pop(provider_core.CATALOG_DIR_ENV, None)
            old = os.umask(0o022)
            try:
                provider_core.write_catalog(str(provider_core.CONFIG["provider"]), {"models": [{"id": "m"}]})
            finally:
                os.umask(old)
        self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((state / "catalog").stat().st_mode), 0o700)


class SourceTest(unittest.TestCase):
    def test_no_source_file_names_a_fixed_temporary_folder_for_its_state(self) -> None:
        for path in [*(ROOT / "endpoint").rglob("*.py"), *(ROOT / "extensions").rglob("*.ts")]:
            text = path.read_text()
            for line in text.splitlines():
                if "/private/tmp" in line and "TEMPORARY_BASES" not in line and "Fixture mode" not in line:
                    self.fail(f"{path.relative_to(ROOT)}: {line.strip()}")
        self.assertTrue(os.path.isdir(ROOT / "endpoint"))


if __name__ == "__main__":
    unittest.main()
