"""The suites write nothing in the account's own Pi agent or XDG state folders, where Pi, the sandbox launcher, and
the live endpoints keep their files. A test that resolved those folders to the real ones would write its
fake files there."""

from __future__ import annotations

import json
import os
import pwd
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "endpoint" / "core"))

import usage_files

from tests.core.temp_folders import temp_folder

REAL_HOME = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
REAL_AGENT = REAL_HOME / ".pi" / "agent"
REAL_STATE = REAL_HOME / ".local" / "state"


class AgentFolderIsolationTest(unittest.TestCase):
    def test_the_suite_resolves_pis_agent_folder_and_state_folder_away_from_the_accounts_own(self) -> None:
        agent = usage_files.agent_folder().resolve()
        self.assertFalse(
            agent == REAL_AGENT or REAL_AGENT in agent.parents,
            f"the agent folder is the account's own: {agent}",
        )
        for name, folder in (
            ("state base", usage_files.state_base()),
            ("sandbox usage folder", usage_files.usage_dir()),
        ):
            if folder is None:
                continue
            resolved = folder.resolve()
            with self.subTest(folder=name):
                self.assertFalse(
                    resolved == REAL_STATE or REAL_STATE in resolved.parents,
                    f"the {name} is the account's own: {resolved}",
                )

    def test_direct_python_test_run_isolates_agent_and_xdg_state_home_away_from_live_and_account_state(self) -> None:
        root = Path(__file__).resolve().parents[2]
        work = temp_folder(self, "xdg-state-direct-run-")
        live_xdg = work / "live-xdg"
        (live_xdg / "pi-subagent-sandbox").mkdir(parents=True)
        custom_profile = work / "custom-profile"
        custom_profile.mkdir()
        probe = (
            "import json, os, sys; "
            "sys.path.insert(0, 'endpoint/core'); "
            "import tests, usage_files; "
            "usage = usage_files.usage_dir(); "
            "print(json.dumps({"
            "'xdg': os.environ.get('XDG_STATE_HOME'), "
            "'state_base': str(usage_files.state_base().resolve()), "
            "'usage_dir': str(usage.resolve()) if usage else None, "
            "'agent_dir': str(usage_files.agent_folder().resolve())"
            "}))"
        )
        for label, extra in (("inherited", {"XDG_STATE_HOME": str(live_xdg)}), ("unset", {})):
            env = {k: v for k, v in os.environ.items() if k != "XDG_STATE_HOME"}
            env["PI_CODING_AGENT_DIR"] = str(custom_profile)
            env.update(extra)
            done = subprocess.run(
                [sys.executable, "-B", "-c", probe],
                cwd=str(root),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            data = json.loads(done.stdout)
            xdg = data["xdg"]
            with self.subTest(case=label):
                self.assertNotEqual(data["agent_dir"], str(custom_profile.resolve()))
                self.assertIsNone(data["usage_dir"])
                self.assertIsInstance(xdg, str)
                self.assertTrue(os.path.isabs(xdg), f"XDG_STATE_HOME must be absolute: {xdg!r}")
                resolved = Path(xdg).resolve()
                self.assertEqual(data["state_base"], str(resolved))
                self.assertNotEqual(resolved, live_xdg.resolve())
                self.assertFalse(
                    resolved == REAL_STATE or REAL_STATE in resolved.parents,
                    f"XDG_STATE_HOME is the account's own state folder: {resolved}",
                )

    def test_script_test_exports_isolated_agent_and_xdg_state_folders(self) -> None:
        root = Path(__file__).resolve().parents[2]
        text = (root / "script" / "test").read_text(encoding="utf-8")
        self.assertIn('PI_CODING_AGENT_DIR="$run/agent"', text)
        self.assertIn('XDG_STATE_HOME="$run/xdg-state"', text)
        self.assertIn("export XDG_STATE_HOME PI_CODING_AGENT_DIR", text)


if __name__ == "__main__":
    unittest.main()
