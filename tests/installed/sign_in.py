"""Skips an installed test that needs Claude Code's sign-in when claude reports none and this session cannot tell that
from a real sign-out."""

from __future__ import annotations

import json
import os
import pwd
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "endpoint"), str(ROOT / "endpoint" / "core")]

import claude_connector  # noqa: E402
import provider_core  # noqa: E402

# The sentence script/setup --check gives for the same state, with this run in place of the check to run again.
SIGN_IN_LOCKED = (
    "claude's sign-in could not be read, because the login Keychain is locked in this session "
    '(macOS says "User interaction is not allowed"), as over SSH. That does not mean claude is signed out. '
    "Run the installed tests in a desktop session of the signed-in user to tell."
)
NO_LOGIN_KEYCHAIN = (
    "claude reports it is not signed in, and this session's HOME is not the account's home and holds no login "
    "Keychain, as when a test runner gives the run a HOME of its own. That does not mean claude is signed out. Run the "
    "installed tests in a desktop session of the signed-in user, with that user's HOME, to tell."
)

NOT_SIGNED_IN = (
    "claude reports it is not signed in, and this test needs a Claude subscription sign-in. Sign in with `claude`, "
    "then run the installed tests again."
)


def claude_environment() -> dict[str, str]:
    """This environment, for a process that starts the installed claude. Claude Code leaves small files of its own in
    TMPDIR on Linux, so under script/test it gets the run's cache folder, which is not checked for leftovers."""
    cache = os.environ.get("BRIDGE_TEST_CACHE")
    return {**os.environ, "TMPDIR": cache} if cache else dict(os.environ)


def claude_reports_a_sign_in() -> bool | None:
    """What the installed claude's `auth status` says about its sign-in, or None when there is no claude or its answer
    names none."""
    try:
        claude = claude_connector.find_claude()
    except provider_core.ProviderError:
        return None
    # The installed claude, with fixed arguments and no shell. It answers from its own files and the Keychain.
    done = subprocess.run(  # nosec B603
        [str(claude), "auth", "status"], capture_output=True, text=True, check=False, env=claude_environment()
    )
    try:
        logged_in = json.loads(done.stdout).get("loggedIn")
    except (ValueError, AttributeError):
        return None
    return logged_in if isinstance(logged_in, bool) else None


def isolated_home() -> bool:
    """Whether HOME is not this account's home from the account database, as under a test runner that gives the run a
    HOME of its own."""
    return Path.home().resolve() != Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()


def require_readable_sign_in(test: unittest.TestCase) -> None:
    """Skip `test` when claude reports it is not signed in, unless this session can tell that it is a real sign-out.
    Off macOS it cannot, so the test is skipped. On macOS it cannot when HOME is not the account's home and holds no
    login Keychain, or when the login Keychain is locked, as over SSH. A claude that reports a sign-in, or whose answer
    names none, runs the test. So does a macOS session in the account's home whose login Keychain is open or absent, so
    a real sign-out fails it there."""
    if claude_reports_a_sign_in() is not False:
        return
    if sys.platform != "darwin":
        test.skipTest(NOT_SIGNED_IN)
    if isolated_home() and not (Path.home() / "Library" / "Keychains" / "login.keychain-db").exists():
        test.skipTest(NO_LOGIN_KEYCHAIN)
    if provider_core.sign_in_keychain_locked():
        test.skipTest(SIGN_IN_LOCKED)
