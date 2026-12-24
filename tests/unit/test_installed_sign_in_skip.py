"""The installed Claude Code tests that need its sign-in skip, with the reason, when claude reports it is not signed in
and this session cannot tell that from a real sign-out: the login Keychain is locked, as over SSH, or HOME is not the
account's home and holds no login Keychain, as under a test runner that gives the run a HOME of its own. A claude that
reports a sign-in, or whose answer names none, runs them, and so does a session in the account's home whose Keychain is
open or absent, so a real sign-out fails them.

Each case runs those installed tests in a child process, with stand-ins for claude, Pi and macOS's `security`."""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from tests.core.temp_folders import temp_folder
from tests.installed import sign_in

ROOT = Path(__file__).resolve().parents[2]
INSTALLED = "tests.installed.test_claude_installed"
RESTORE = "tests.installed.test_restore"
MODELS_TEST = "test_claude_code_reports_its_models_and_the_bridge_saves_them"
WORKER_TEST = "test_the_worker_waits_for_the_bridge_tool_server_before_any_message"
SDK = (ROOT / "node_modules" / "@anthropic-ai" / "claude-agent-sdk").is_dir()
LOCKED_REASON = (
    "claude's sign-in could not be read, because the login Keychain is locked in this session "
    '(macOS says "User interaction is not allowed"), as over SSH. That does not mean claude is signed out. '
    "Run the installed tests in a desktop session of the signed-in user to tell."
)
NO_KEYCHAIN_REASON = (
    "claude reports it is not signed in, and this session's HOME is not the account's home and holds no login "
    "Keychain, as when a test runner gives the run a HOME of its own. That does not mean claude is signed out. Run the "
    "installed tests in a desktop session of the signed-in user, with that user's HOME, to tell."
)


def executable(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    return path


@unittest.skipUnless(sys.platform == "darwin", "the login Keychain is macOS's")
@unittest.skipUnless(SDK, "skipped: the Agent SDK is not installed, so the installed tests do not run")
class InstalledSignInSkipTest(unittest.TestCase):
    def run_installed(
        self,
        module: str,
        *names: str,
        keychain_locked: bool,
        login_keychain: bool = True,
        signed_in: bool = False,
        status: str | None = None,
        account_home: bool = False,
    ) -> tuple[subprocess.CompletedProcess[str], Path]:
        """The named installed tests, run against a stand-in claude, and the stand-in's call log. The stand-in's
        `auth status` prints `status` when given, else a sign-in only when `signed_in`, and every other call answers as
        signed out. With `account_home`, the child sees the run's HOME as the account's home, as in a real session."""
        folder = temp_folder(self, "pcs-sign-in-skip-")
        home = folder / "home"
        (home / "Library" / "Keychains").mkdir(parents=True)
        if login_keychain:
            (home / "Library" / "Keychains" / "login.keychain-db").write_bytes(b"")
        (home / ".local" / "bin").mkdir(parents=True)
        calls = folder / "claude-calls"
        if status is None:
            status = '{"loggedIn": true, "authMethod": "claude.ai"}' if signed_in else '{"loggedIn": false}'
        claude = executable(
            home / ".local" / "bin" / "claude",
            f'#!/bin/sh\necho "$*" >> "{calls}"\n'
            f'if [ "$1 $2" = "auth status" ]; then echo \'{status}\'; exit {0 if signed_in else 1}; fi\n'
            'echo "Invalid API key · Please run /login"\nexit 1\n',
        )
        # A stand-in Pi on PATH lets the restore test start. It never runs when the guard skips the test first.
        bin_dir = folder / "bin"
        bin_dir.mkdir()
        executable(bin_dir / "pi", f'#!/bin/sh\necho "pi $*" >> "{calls}"\nexit 1\n')
        security = executable(
            folder / "security",
            '#!/bin/sh\necho "security: SecKeychainCopySettings $2: User interaction is not allowed." >&2\nexit 51\n'
            if keychain_locked
            else '#!/bin/sh\necho "Keychain \\"$2\\" no-timeout"\nexit 0\n',
        )
        env = {
            **os.environ,
            "HOME": str(home),
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "PI_CLAUDE_SUB_CLAUDE": str(claude),
            "PI_CLAUDE_SUB_SECURITY": str(security),
            "PI_CLAUDE_SUB_SIGN_IN_FILES": str(folder / "no-sign-in-file"),
        }
        if account_home:
            # The child's account database names the run's HOME as this account's home, so the guard treats it as the
            # real home, as it would be outside a test runner.
            site = folder / "site"
            site.mkdir()
            (site / "sitecustomize.py").write_text(
                "import pwd\n"
                "_real = pwd.getpwuid\n"
                "def _getpwuid(uid):\n"
                "    entry = _real(uid)\n"
                f"    return pwd.struct_passwd((*entry[:5], {str(home)!r}, entry[6]))\n"
                "pwd.getpwuid = _getpwuid\n",
                encoding="utf-8",
            )
            env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(site), os.environ.get("PYTHONPATH")]))
        args = [sys.executable, "-B", "-m", "unittest", "-v"]
        for name in names:
            args += ["-k", name]
        args.append(module)
        # No time limit of its own: the stand-ins answer at once, and the child ends when the installed tests do.
        done = subprocess.run(args, cwd=ROOT, env=env, capture_output=True, text=True, check=False)  # nosec B603
        return done, calls

    def claude_calls(self, calls: Path) -> list[str]:
        return calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []

    def test_a_locked_keychain_skips_the_sign_in_tests_with_the_reason_and_asks_claude_only_for_its_status(
        self,
    ) -> None:
        done, calls = self.run_installed(INSTALLED, MODELS_TEST, WORKER_TEST, keychain_locked=True)
        output = done.stdout + done.stderr
        self.assertEqual(done.returncode, 0, output)
        self.assertEqual(output.count(f"skipped {LOCKED_REASON!r}"), 2, output)
        self.assertEqual(
            set(self.claude_calls(calls)), {"auth status"}, "a skipped test asks claude only for its status"
        )

    def test_a_home_with_no_login_keychain_skips_the_sign_in_tests_with_the_reason(self) -> None:
        # As under a test runner that gives the run an empty HOME: the Keychain there is not locked, it is absent.
        done, calls = self.run_installed(
            INSTALLED, MODELS_TEST, WORKER_TEST, keychain_locked=False, login_keychain=False
        )
        output = done.stdout + done.stderr
        self.assertEqual(done.returncode, 0, output)
        self.assertEqual(output.count(f"skipped {NO_KEYCHAIN_REASON!r}"), 2, output)
        self.assertEqual(set(self.claude_calls(calls)), {"auth status"})

    def test_the_account_home_with_no_login_keychain_and_a_signed_out_claude_still_fails(self) -> None:
        # Only a HOME that is not the account's own shows a test runner's isolation. In the account's home, a missing
        # Keychain does not hide a sign-in, so a signed-out claude fails the test.
        done, _ = self.run_installed(
            INSTALLED, MODELS_TEST, keychain_locked=False, login_keychain=False, account_home=True
        )
        output = done.stdout + done.stderr
        self.assertNotEqual(done.returncode, 0, output)
        self.assertNotIn("skipped", output)
        self.assertIn("'seed' != 'cli'", output)

    def test_a_claude_whose_status_is_not_json_or_names_no_sign_in_runs_the_tests(self) -> None:
        # Only an answer that says "not signed in" can skip a test. One that cannot be read runs it, Keychain or not.
        for status in ("Not logged in", '{"authMethod": "none"}', '{"loggedIn": "no"}', "[]"):
            with self.subTest(status=status):
                done, calls = self.run_installed(INSTALLED, MODELS_TEST, keychain_locked=True, status=status)
                output = done.stdout + done.stderr
                self.assertNotIn("skipped", output)
                self.assertGreater(len(set(self.claude_calls(calls)) - {"auth status"}), 0, output)

    def test_the_restore_test_skips_with_the_reason_before_it_refreshes_the_models(self) -> None:
        done, calls = self.run_installed(RESTORE, keychain_locked=True)
        output = done.stdout + done.stderr
        self.assertEqual(done.returncode, 0, output)
        self.assertEqual(output.count(f"skipped {LOCKED_REASON!r}"), 1, output)
        self.assertEqual(set(self.claude_calls(calls)), {"auth status"}, "neither the refresh nor Pi ran")

    def test_an_open_keychain_with_a_signed_out_claude_still_fails(self) -> None:
        done, _ = self.run_installed(INSTALLED, MODELS_TEST, keychain_locked=False)
        output = done.stdout + done.stderr
        self.assertNotEqual(done.returncode, 0, output)
        self.assertNotIn("skipped", output)
        self.assertIn("'seed' != 'cli'", output)

    def test_a_claude_that_reports_a_sign_in_runs_the_tests_even_with_a_locked_keychain(self) -> None:
        # The skip follows what claude reports, not the Keychain alone: this stand-in is signed in, so the test runs,
        # and fails only because the stand-in answers nothing else.
        done, calls = self.run_installed(INSTALLED, MODELS_TEST, keychain_locked=True, signed_in=True)
        output = done.stdout + done.stderr
        self.assertNotIn("skipped", output)
        self.assertGreater(len(set(self.claude_calls(calls)) - {"auth status"}), 0, output)


class NoKeychainSystemTest(unittest.TestCase):
    """Off macOS there is no login Keychain, so what claude reports decides alone."""

    def require(self, reported: bool | None) -> None:
        answer = mock.patch.object(sign_in, "claude_reports_a_sign_in", return_value=reported)
        with mock.patch.object(sys, "platform", "linux"), answer:
            sign_in.require_readable_sign_in(self)

    def test_a_claude_that_is_not_signed_in_skips_the_test_with_the_reason(self) -> None:
        with self.assertRaisesRegex(unittest.SkipTest, "not signed in"):
            self.require(False)

    def test_a_signed_in_claude_or_an_unclear_answer_runs_the_test(self) -> None:
        for reported in (True, None):
            with self.subTest(reported=reported):
                self.require(reported)


if __name__ == "__main__":
    unittest.main()
