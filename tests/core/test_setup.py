"""script/setup against stand-in programs: Pi, the CLI and Python are small scripts on PATH, and the running endpoint
is the fake endpoint. The tests that need launchd, the login Keychain or a CLI setting that setup manages on macOS
are skipped elsewhere."""

from __future__ import annotations

import errno
import hashlib
import http.client
import json
import os
import re
import select
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
import unittest
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

from tests.core.support import CONFIG, ENV_PREFIX, ROOT, TOOLS, Endpoint, bound, pid_alive, user
from tests.core.temp_folders import temp_folder
from tests.core.test_holders import pi_process

# Keep every status read, but do not wait for a test endpoint that stays busy until setup returns.
# Limit this to stopEndpoint's poll interval. Request deadlines and other setup timers still use the real clock.
FAST_DRAIN_POLLS = (
    "const timeout = globalThis.setTimeout;\n"
    "globalThis.setTimeout = (fn, ms, ...args) => {\n"
    "  const stack = new Error().stack || '';\n"
    "  const poll = ms === 200 && (\n"
    "    stack.includes('\\n    at stopEndpoint (') || stack.includes('\\n    at waitDrainingPeers (')\n"
    "  );\n"
    "  return timeout(fn, poll ? 1 : ms, ...args);\n"
    "};\n"
)


def script(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def clone_current(path: Path) -> None:
    """Clone the checkout and apply its tracked working changes without sharing its dependencies."""
    subprocess.run(  # nosec B603 B607
        ["git", "clone", "--quiet", "--no-hardlinks", str(ROOT), str(path)], check=True, capture_output=True
    )
    patch = subprocess.run(  # nosec B603 B607
        ["git", "-C", str(ROOT), "diff", "--binary", "HEAD"], check=True, capture_output=True
    ).stdout
    if patch:
        subprocess.run(  # nosec B603 B607
            ["git", "-C", str(path), "apply"], input=patch, check=True, capture_output=True
        )


def install_record(checkout: Path) -> None:
    """What npm ci --omit=dev --omit=optional leaves in a checkout: npm's record of the packages it installed,
    node_modules/.package-lock.json, and each of those packages at the version package-lock.json pins, as an empty
    module that loads."""
    lock = json.loads((checkout / "package-lock.json").read_text())
    installed = {
        path: entry
        for path, entry in lock["packages"].items()
        if path.startswith("node_modules/")
        and not (entry.get("dev") or entry.get("optional") or entry.get("devOptional"))
    }
    for path, entry in installed.items():
        (checkout / path).mkdir(parents=True, exist_ok=True)
        name = path.rsplit("node_modules/", 1)[1]
        (checkout / path / "package.json").write_text(json.dumps({"name": name, "version": entry["version"]}))
        (checkout / path / "index.js").write_text("")
    (checkout / "node_modules").mkdir(exist_ok=True)
    record = {"name": lock.get("name"), "lockfileVersion": lock.get("lockfileVersion"), "packages": installed}
    (checkout / "node_modules" / ".package-lock.json").write_text(json.dumps(record))


def pin_another_dependency(checkout: Path) -> None:
    """Change package-lock.json as an update that adds a runtime package does: node_modules no longer holds it all."""
    path = checkout / "package-lock.json"
    lock = json.loads(path.read_text())
    lock["packages"]["node_modules/example-added-dependency"] = {
        "version": "1.0.0",
        "resolved": "https://registry.npmjs.org/example-added-dependency/-/example-added-dependency-1.0.0.tgz",
    }
    path.write_text(json.dumps(lock, indent=2) + "\n")


needs_launchd = unittest.skipUnless(sys.platform == "darwin", "the background service needs launchd")
needs_keychain = unittest.skipUnless(sys.platform == "darwin", "only macOS has a login Keychain")


class SetupFixture(unittest.TestCase):
    """A test home with stand-ins for Pi, the CLI and Python, and the ways to run script/setup in it."""

    def checkout(self) -> Path:
        """The checkout whose script/setup runs, which Pi lists as installed: this one."""
        return ROOT

    def setUp(self) -> None:
        self.home = temp_folder(self, "bs-")
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        # Pi lists this checkout as installed, so setup takes the update path.
        script(bin_dir / "pi", f'case "$1" in --version) echo 1.5.0 ;; list) echo "  {self.checkout()}" ;; esac')
        script(bin_dir / CONFIG["cli"], "echo 9.9.9")
        script(bin_dir / "launchctl", "exit 113")
        script(bin_dir / "npm", "exit 0")
        # Python answers the version check and fails everything else at once, so no model list or usage is read.
        script(
            bin_dir / "python",
            '[ "$1" = --version ] && echo "Python 3.9.6" && exit 0\n'
            f'[ "$2" = setting-paths ] && exec "{sys.executable}" -B "$@"\nexit 1',
        )
        agent = self.home / "agent"
        agent.mkdir()
        (agent / f"{CONFIG['package']}.json").write_text(json.dumps({"docsTrim": True}))
        # Resolve the CLI's settings under this test's HOME, not at paths set by another test or the caller.
        excluded = {"PI_DELEGATED_RUN", *(f"{ENV_PREFIX}_{key}" for key in CONFIG.get("endpointPathSettings", []))}
        self.env = {
            **{name: value for name, value in os.environ.items() if name not in excluded},
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(self.home / "user-home"),
            "XDG_STATE_HOME": str(self.home / "xdg-state"),
            "PI_CODING_AGENT_DIR": str(agent),
            f"{ENV_PREFIX}_PYTHON": str(bin_dir / "python"),
            f"{ENV_PREFIX}_STATE_DIR": str(self.home / "state"),
            f"{ENV_PREFIX}_LAUNCH_AGENTS_DIR": str(self.home / "LaunchAgents"),
            f"{ENV_PREFIX}_LAUNCHCTL": str(bin_dir / "launchctl"),
        }
        if OTHER:
            # The other program's setting is on, so setup has nothing to offer unless a test turns it off.
            other = Path(self.setting_paths()["file"])
            other.parent.mkdir(parents=True)
            other.write_text(json.dumps({OTHER["key"]: True}))

    def listing(self, *skip: Path) -> dict[str, tuple[Any, ...]]:
        """Everything in the test home but the folders `skip`: each folder with its mode, each file with its mode,
        size, digest and modification time, each link with its target. A folder's own modification time is left out:
        taking and letting go of a lock folder changes the time of the folder it sits in, and nothing else."""
        found: dict[str, tuple[Any, ...]] = {}
        for top, folders, files in os.walk(self.home):
            if Path(top) in skip:
                folders[:] = []
                continue
            for name in folders + files:
                path = Path(top) / name
                info = path.lstat()
                key = str(path.relative_to(self.home))
                if path.is_symlink():
                    found[key] = ("link", os.readlink(path))
                elif path.is_dir():
                    found[key] = ("folder", oct(info.st_mode))
                else:
                    digest = hashlib.sha256(path.read_bytes()).hexdigest()
                    found[key] = ("file", oct(info.st_mode), info.st_size, digest, info.st_mtime_ns)
        return found

    def python_reads_usage(self, path: Path | None = None) -> None:
        """Python answers the sign-in check with a usage record, so setup's read-back passes."""
        record = json.dumps({"provider": CONFIG["provider"], "status": "available", "plan": "example plan"})
        script(
            path or self.home / "bin" / "python",
            '[ "$1" = --version ] && echo "Python 3.9.6" && exit 0\n'
            f'[ "$2" = setting-paths ] && exec "{sys.executable}" -B "$@"\n'
            f"[ \"$2\" = usage ] && echo '{record}' && exit 0\nexit 1",
        )

    def setting_paths(self, env: dict[str, str] | None = None) -> dict[str, Any]:
        """Where the endpoint, and so setup, finds the other program's settings file and the files it inherits from."""
        done = subprocess.run(  # nosec B603
            [sys.executable, "-B", str(ROOT / "endpoint" / "endpoint.py"), "setting-paths"],
            env={**self.env, **(env or {})},
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        paths: dict[str, Any] = json.loads(done.stdout)
        return paths

    def setup(self, port: int, *args: str, preload: Path | None = None) -> subprocess.CompletedProcess[str]:
        env = {**self.env, f"{ENV_PREFIX}_PORT": str(port)}
        node_args = ["--require", str(preload)] if preload is not None else []
        return subprocess.run(
            ["node", *node_args, str(self.checkout() / "script" / "setup.mjs"), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    def setup_after_drain_polls(self, port: int, *args: str) -> subprocess.CompletedProcess[str]:
        """Use only when the test endpoint's open turn cannot end during the polling loop."""
        preload = self.home / "drain-polls.cjs"
        preload.write_text(FAST_DRAIN_POLLS)
        return self.setup(port, *args, preload=preload)

    @staticmethod
    def free_port() -> int:
        import socket  # noqa: PLC0415

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            return int(probe.getsockname()[1])

    def setup_in_terminal(
        self, port: int, *args: str, typed: str = "", before_typing: Callable[[], object] | None = None
    ) -> tuple[int | None, str]:
        """script/setup with a terminal on its input and output, as a person runs it. `typed` is typed once a [y/N]
        question shows, after `before_typing` runs; otherwise nothing is typed, so a question waits until the timeout.
        Returns the exit code (None when it was still waiting) and everything printed."""
        main, side = os.openpty()
        env = {**self.env, f"{ENV_PREFIX}_PORT": str(port)}
        proc = subprocess.Popen(
            ["node", str(ROOT / "script" / "setup.mjs"), *args], stdin=side, stdout=side, stderr=side, env=env
        )
        os.close(side)
        printed = bytearray()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            ready, _, _ = select.select([main], [], [], 0.5)
            if not ready:
                if proc.poll() is not None:
                    break
                continue
            try:
                chunk = os.read(main, 4096)
            except OSError:
                break
            if not chunk:
                break
            printed += chunk
            if typed and b"[y/N]" in printed:
                if before_typing:
                    before_typing()
                os.write(main, typed.encode())
                typed = ""
        try:
            code: int | None = proc.wait(max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            code = None
            proc.kill()
            proc.wait(10)
        os.close(main)
        return code, printed.decode(errors="replace")


class ServiceTest(SetupFixture):
    @needs_launchd
    def test_invalid_service_timeout_is_reported_without_installing_a_job(self) -> None:
        self.python_reads_usage()
        settings = Path(self.env["PI_CODING_AGENT_DIR"]) / f"{CONFIG['package']}.json"
        settings.write_text(json.dumps({"docsTrim": True, "serviceExitTimeoutSeconds": 0}))
        port = self.free_port()
        for flag in ("--check", "--service"):
            with self.subTest(flag=flag):
                result = self.setup(port, flag)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('"serviceExitTimeoutSeconds" must be an integer', result.stdout)
                self.assertFalse((self.home / "LaunchAgents").exists())

    def test_check_names_an_invalid_reserve(self) -> None:
        self.python_reads_usage()
        settings = Path(self.env["PI_CODING_AGENT_DIR"]) / f"{CONFIG['package']}.json"
        settings.write_text(
            json.dumps(
                {
                    "docsTrim": True,
                    "usageReserve": [
                        {"seconds": 60, "percent": 80},
                        {"seconds": 60, "percent": 20},
                    ],
                }
            )
        )
        check = self.setup(self.free_port(), "--check")
        self.assertNotEqual(check.returncode, 0)
        self.assertIn('"usageReserve" is invalid', check.stdout)

    def test_check_names_an_invalid_usage_refresh_seconds(self) -> None:
        self.python_reads_usage()
        settings = Path(self.env["PI_CODING_AGENT_DIR"]) / f"{CONFIG['package']}.json"
        for bad in (-1, 1.5, True, "900", None):
            with self.subTest(bad=bad):
                settings.write_text(json.dumps({"docsTrim": True, "usageRefreshSeconds": bad}))
                check = self.setup(self.free_port(), "--check")
                self.assertNotEqual(check.returncode, 0)
                self.assertIn('"usageRefreshSeconds" must be a non-negative integer', check.stdout)

    def test_check_accepts_zero_and_positive_usage_refresh_seconds(self) -> None:
        self.python_reads_usage()
        settings = Path(self.env["PI_CODING_AGENT_DIR"]) / f"{CONFIG['package']}.json"
        for good in (0, 900, 3600):
            with self.subTest(good=good):
                settings.write_text(json.dumps({"docsTrim": True, "usageRefreshSeconds": good}))
                check = self.setup(self.free_port(), "--check")
                self.assertEqual(check.returncode, 0, check.stdout)
                self.assertNotIn("usageRefreshSeconds", check.stdout)

    def test_check_names_an_invalid_paid_credits_choice(self) -> None:
        self.python_reads_usage()
        settings = Path(self.env["PI_CODING_AGENT_DIR"]) / f"{CONFIG['package']}.json"
        for value, valid in ((True, True), (False, True), ("yes", False), (1, False), (None, False)):
            with self.subTest(value=value):
                settings.write_text(json.dumps({"docsTrim": True, "allowPaidCredits": value}))
                check = self.setup(self.free_port(), "--check")
                self.assertEqual(check.returncode == 0, valid, check.stdout)
                self.assertEqual('"allowPaidCredits" must be true or false' in check.stdout, not valid)

    def test_check_names_an_invalid_list_of_parallel_tools(self) -> None:
        self.python_reads_usage()
        settings = Path(self.env["PI_CODING_AGENT_DIR"]) / f"{CONFIG['package']}.json"
        for value, valid in (([], True), (["bash", "web_search"], True), ("bash", False), (["bash", 1], False)):
            with self.subTest(value=value):
                settings.write_text(json.dumps({"docsTrim": True, "parallelTools": value}))
                check = self.setup(self.free_port(), "--check")
                self.assertEqual(check.returncode == 0, valid, check.stdout)
                self.assertEqual('"parallelTools" must be a list of tool names' in check.stdout, not valid)

    def test_check_names_an_invalid_login_expiry_warn_days(self) -> None:
        self.python_reads_usage()
        settings = Path(self.env["PI_CODING_AGENT_DIR"]) / f"{CONFIG['package']}.json"
        for bad in (-1, 1.5, True, "7", None):
            with self.subTest(bad=bad):
                settings.write_text(json.dumps({"docsTrim": True, "loginExpiryWarnDays": bad}))
                check = self.setup(self.free_port(), "--check")
                self.assertEqual(check.returncode, 0, check.stdout)
                self.assertIn("note: ", check.stdout)
                self.assertIn('"loginExpiryWarnDays" must be a non-negative integer', check.stdout)
                self.assertIn("Using the default of 7 days.", check.stdout)
                self.assertIn("ok: installed in ", check.stdout)

    def test_check_accepts_zero_and_positive_login_expiry_warn_days(self) -> None:
        self.python_reads_usage()
        settings = Path(self.env["PI_CODING_AGENT_DIR"]) / f"{CONFIG['package']}.json"
        for good in (0, 7, 30):
            with self.subTest(good=good):
                settings.write_text(json.dumps({"docsTrim": True, "loginExpiryWarnDays": good}))
                check = self.setup(self.free_port(), "--check")
                self.assertEqual(check.returncode, 0, check.stdout)
                self.assertNotIn("loginExpiryWarnDays", check.stdout)

    def test_check_reports_login_days_left_and_warns_within_lead_time(self) -> None:
        settings = Path(self.env["PI_CODING_AGENT_DIR"]) / f"{CONFIG['package']}.json"
        now = datetime.now(timezone.utc)
        far = (now + timedelta(days=20, hours=12)).strftime("%Y-%m-%dT%H:%M:%SZ")
        near = (now + timedelta(days=3, hours=12)).strftime("%Y-%m-%dT%H:%M:%SZ")
        past = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

        def python_usage_with(expires_at: str) -> None:
            record = json.dumps(
                {
                    "provider": CONFIG["provider"],
                    "status": "available",
                    "plan": "example plan",
                    "signInExpiresAt": expires_at,
                }
            )
            script(
                self.home / "bin" / "python",
                '[ "$1" = --version ] && echo "Python 3.9.6" && exit 0\n'
                f'[ "$2" = setting-paths ] && exec "{sys.executable}" -B "$@"\n'
                f"[ \"$2\" = usage ] && echo '{record}' && exit 0\n"
                "exit 1",
            )

        # Far from expiry with default 7-day lead time: shows days left, no warning note.
        settings.write_text(json.dumps({"docsTrim": True}))
        python_usage_with(far)
        check_far = self.setup(self.free_port(), "--check")
        self.assertEqual(check_far.returncode, 0, check_far.stdout)
        self.assertIn(f"sign-in expires in 20 days ({far[:10]})", check_far.stdout)
        self.assertNotIn("Sign in again before then", check_far.stdout)

        # Raise lead time above 20 days: warns on the same login.
        settings.write_text(json.dumps({"docsTrim": True, "loginExpiryWarnDays": 25}))
        check_custom = self.setup(self.free_port(), "--check")
        self.assertEqual(check_custom.returncode, 0, check_custom.stdout)
        self.assertIn("note: ", check_custom.stdout)
        self.assertIn(f"expires in 20 days ({far[:10]})", check_custom.stdout)

        # Within default 7-day lead time: warns.
        settings.write_text(json.dumps({"docsTrim": True}))
        python_usage_with(near)
        check_near = self.setup(self.free_port(), "--check")
        self.assertEqual(check_near.returncode, 0, check_near.stdout)
        self.assertIn(f"sign-in expires in 3 days ({near[:10]})", check_near.stdout)
        self.assertIn("note: ", check_near.stdout)
        self.assertIn("Sign in again before then", check_near.stdout)

        # Lead time 0 disables warning.
        settings.write_text(json.dumps({"docsTrim": True, "loginExpiryWarnDays": 0}))
        check_quiet = self.setup(self.free_port(), "--check")
        self.assertEqual(check_quiet.returncode, 0, check_quiet.stdout)
        self.assertIn(f"sign-in expires in 3 days ({near[:10]})", check_quiet.stdout)
        self.assertNotIn("Sign in again before then", check_quiet.stdout)

        # Past expiry date warns with expired message.
        settings.write_text(json.dumps({"docsTrim": True}))
        python_usage_with(past)
        check_past = self.setup(self.free_port(), "--check")
        self.assertEqual(check_past.returncode, 0, check_past.stdout)
        self.assertIn(f"sign-in expired on {past[:10]}", check_past.stdout)
        self.assertIn("Sign in again to restore it.", check_past.stdout)


class DependencyStepTest(unittest.TestCase):
    """script/setup's first step installs the package's dependencies with npm ci. It is quiet when it works; when npm
    fails, setup says which step failed and shows npm's own error."""

    def test_a_failed_npm_ci_names_the_step_and_shows_npms_error(self) -> None:
        bin_dir = temp_folder(self, "npm-")
        script(bin_dir / "npm", 'echo "npm error code ENOTCACHED (a stand-in)" >&2\nexit 1')
        # A checkout whose node_modules does not hold what package-lock.json pins, so setup runs npm ci.
        package = temp_folder(self, "checkout-") / "package"
        clone_current(package)
        pin_another_dependency(package)
        done = subprocess.run(  # nosec B603
            [str(package / "script" / "setup")],
            env={
                **os.environ,
                "HOME": str(bin_dir),
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                f"{ENV_PREFIX}_PORT": str(SetupFixture.free_port()),
            },
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("npm ci", done.stderr)
        self.assertIn("dependencies", done.stderr)
        self.assertIn("npm error code ENOTCACHED (a stand-in)", done.stderr)


class CheckInstallTest(SetupFixture):
    """--check fails when node_modules does not hold what package-lock.json pins for run time, as after an npm ci that
    stopped partway or a package left at another version, and not only when a package's folder is missing."""

    def setUp(self) -> None:
        self.package = temp_folder(self, "checkout-") / "package"
        clone_current(self.package)
        # A runtime package every bridge's lock then pins, whether or not the bridge has runtime packages of its own.
        pin_another_dependency(self.package)
        install_record(self.package)
        super().setUp()
        self.python_reads_usage()

    def checkout(self) -> Path:
        return self.package

    def test_check_passes_when_node_modules_holds_what_the_lock_pins(self) -> None:
        check = self.setup(self.free_port(), "--check")
        self.assertEqual(check.returncode, 0, check.stdout)

    def test_check_tells_a_settings_file_it_cannot_read_from_one_without_a_docs_trim_value(self) -> None:
        settings = Path(self.env["PI_CODING_AGENT_DIR"]) / f"{CONFIG['package']}.json"
        for text, wanted, unwanted in (
            ("not json", "is not a JSON object", '"docsTrim"'),
            ('{"other": 1}', 'has no "docsTrim"', "is not a JSON object"),
            ('{"docsTrim": "yes"}', 'has no "docsTrim"', "is not a JSON object"),
        ):
            with self.subTest(text=text):
                settings.write_text(text, encoding="utf-8")
                check = self.setup(self.free_port(), "--check")
                self.assertNotEqual(check.returncode, 0, check.stdout)
                lines = [line for line in check.stdout.splitlines() if str(settings) in line]
                self.assertTrue(any(wanted in line for line in lines), check.stdout)
                self.assertFalse(any(unwanted in line for line in lines), check.stdout)

    def test_check_fails_when_a_runtime_package_is_not_the_version_the_lock_pins(self) -> None:
        installed = self.package / "node_modules" / "example-added-dependency" / "package.json"
        record = json.loads(installed.read_text())
        installed.write_text(json.dumps({**record, "version": "0.0.0-another"}))
        check = self.setup(self.free_port(), "--check")
        self.assertNotEqual(check.returncode, 0, check.stdout)
        self.assertIn("node_modules does not hold what package-lock.json pins", check.stdout)
        self.assertIn(f"is not on disk at version {record['version']}", check.stdout)

    def test_check_fails_on_a_wrong_version_when_npm_wrote_no_record(self) -> None:
        # An npm ci that stopped partway can leave package folders without npm's own record of the install.
        (self.package / "node_modules" / ".package-lock.json").unlink()
        installed = self.package / "node_modules" / "example-added-dependency" / "package.json"
        record = json.loads(installed.read_text())
        installed.write_text(json.dumps({**record, "version": "0.0.0-another"}))
        check = self.setup(self.free_port(), "--check")
        self.assertNotEqual(check.returncode, 0, check.stdout)
        self.assertIn(f"is not on disk at version {record['version']}", check.stdout)

    def test_check_passes_without_npm_record_when_every_runtime_package_is_the_pinned_version(self) -> None:
        (self.package / "node_modules" / ".package-lock.json").unlink()
        check = self.setup(self.free_port(), "--check")
        self.assertEqual(check.returncode, 0, check.stdout)

    def test_check_fails_when_a_runtime_package_has_the_right_version_but_does_not_load(self) -> None:
        # The bridge's own package.json names the package, so its endpoint would load it at the first call.
        own = self.package / "package.json"
        own.write_text(
            json.dumps({**json.loads(own.read_text()), "dependencies": {"example-added-dependency": "1.0.0"}})
        )
        (self.package / "node_modules" / "example-added-dependency" / "index.js").unlink()
        check = self.setup(self.free_port(), "--check")
        self.assertNotEqual(check.returncode, 0, check.stdout)
        self.assertIn("example-added-dependency is installed but does not load", check.stdout)

    def test_check_fails_when_npms_record_is_there_but_cannot_be_read(self) -> None:
        # Only an absent record lets the versions on disk decide. A record npm left truncated is a mismatch, even
        # with every runtime package at its pinned version.
        (self.package / "node_modules" / ".package-lock.json").write_text("")
        check = self.setup(self.free_port(), "--check")
        self.assertNotEqual(check.returncode, 0, check.stdout)
        self.assertIn("node_modules does not hold what package-lock.json pins", check.stdout)
        self.assertIn("npm's record of the install, node_modules/.package-lock.json, cannot be read", check.stdout)


class StepFailureTest(SetupFixture):
    """When a command setup runs fails, setup names the step and shows the command's own error: what it printed, else
    why it could not start, else its exit status."""

    def pi(self, body: str) -> None:
        script(self.home / "bin" / "pi", f'case "$1" in --version) echo 1.5.0 ;; {body} esac')

    def test_a_failed_pi_list_shows_pis_error(self) -> None:
        self.pi('list) echo "pi: the package list is locked" >&2; exit 1 ;;')
        done = self.setup(self.free_port())
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("pi list failed): pi: the package list is locked", done.stdout)

    def test_a_failed_pi_install_shows_pis_error(self) -> None:
        self.pi('list) ;; install) echo "pi: no network" >&2; exit 1 ;;')
        done = self.setup(self.free_port())
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("stop: pi install failed:\npi: no network", done.stdout)

    def test_a_failed_pi_remove_shows_pis_error(self) -> None:
        self.pi(f'list) echo "  {ROOT}" ;; remove) echo "pi: the package is in use" >&2; exit 1 ;;')
        done = self.setup(self.free_port(), "--uninstall")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("pi remove failed: pi: the package is in use", done.stdout)

    def test_a_silent_failure_shows_its_exit_status(self) -> None:
        self.pi("list) exit 3 ;;")
        done = self.setup(self.free_port())
        self.assertIn("pi list failed): it exited with status 3", done.stdout)

    def test_a_command_that_cannot_start_shows_why(self) -> None:
        (self.home / "bin" / "pi").unlink()
        node = shutil.which("node") or "node"
        done = subprocess.run(  # nosec B603
            [node, str(ROOT / "script" / "setup.mjs"), "--uninstall"],
            env={**self.env, "PATH": f"{self.home / 'bin'}{os.pathsep}/usr/bin{os.pathsep}/bin"},
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("pi list failed: spawnSync pi ENOENT", done.stdout)

    def test_a_runtime_dependency_that_is_not_installed_is_named(self) -> None:
        # Setup checks dependency paths. The fixture has one such path and omits the other.
        package = self.home / "package"
        clone_current(package)
        record = json.loads((ROOT / "package.json").read_text())
        record["dependencies"] = {"@earendil-works/pi-coding-agent": "*", "example-missing-package": "1.0.0"}
        (package / "package.json").write_text(json.dumps(record))
        (package / "node_modules" / "@earendil-works" / "pi-coding-agent").mkdir(parents=True)
        done = subprocess.run(  # nosec B603
            ["node", str(package / "script" / "setup.mjs"), "--check"],
            env={**self.env, f"{ENV_PREFIX}_PORT": str(self.free_port())},
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        out = done.stdout + done.stderr
        self.assertNotEqual(done.returncode, 0, out)
        self.assertIn("example-missing-package is not installed. script/setup installs it", out)
        self.assertNotIn("@earendil-works/pi-coding-agent is not installed", out)

    def test_a_failed_model_list_refresh_shows_its_error(self) -> None:
        record = json.dumps({"provider": CONFIG["provider"], "status": "available", "plan": "example plan"})
        script(
            self.home / "bin" / "python",
            '[ "$1" = --version ] && echo "Python 3.9.6" && exit 0\n'
            f'[ "$2" = setting-paths ] && exec "{sys.executable}" -B "$@"\n'
            f"[ \"$2\" = usage ] && echo '{record}' && exit 0\n"
            '[ "$2" = models ] && echo "the CLI is not signed in" >&2 && exit 3\nexit 1',
        )
        done = self.setup(self.free_port())
        self.assertIn(
            f"note: the model list refresh from {CONFIG['cli']} was not confirmed: the CLI is not signed in",
            done.stdout,
        )


# A preload that makes this Node behave as one that cannot run setup: it reports the version VERSION and the TypeScript
# support TYPESCRIPT, and, as such a Node does, refuses to load a TypeScript file. With REFUSE_BUILT_INS true it also
# refuses every built-in module a script imports, as an old Node refuses the ones it lacks (Node 16 has no
# node:readline/promises), so a built-in imported before the Node check fails the test.
OLD_NODE = """
import { builtinModules, register } from "node:module";
Object.defineProperty(process.versions, "node", { value: "VERSION" });
Object.defineProperty(process.features, "typescript", { value: TYPESCRIPT });
const builtIns = JSON.stringify(builtinModules);
const hooks = `export async function resolve(specifier, context, next) {
  if (REFUSE_BUILT_INS && (specifier.startsWith("node:") || ${builtIns}.includes(specifier)))
    throw Object.assign(new Error("No such built-in module: " + specifier), { code: "ERR_UNKNOWN_BUILTIN_MODULE" });
  return next(specifier, context);
}
export async function load(url, context, next) {
  if (!url.endsWith(".ts")) return next(url, context);
  throw Object.assign(new Error("Unknown file extension .ts"), { code: "ERR_UNKNOWN_FILE_EXTENSION" });
}`;
register(`data:text/javascript,${encodeURIComponent(hooks)}`);
"""


def old_node(folder: Path, version: str, typescript: str, refuse_built_ins: bool = False) -> Path:
    """The preload for a Node of `version` with `typescript` support, written into `folder`."""
    preload = folder / f"node-{version}.mjs"
    text = OLD_NODE.replace("VERSION", version).replace("TYPESCRIPT", typescript)
    preload.write_text(text.replace("REFUSE_BUILT_INS", "true" if refuse_built_ins else "false"))
    return preload


class OldNodeTest(SetupFixture):
    """On a Node that cannot load the extension's TypeScript, every command of script/setup, the public command, names
    the Node it needs and stops before it runs npm or Pi, or reads or changes anything: an old Node that lacks modern
    built-in modules, an older Node, a Node 23 before type stripping was on by default, and a current Node with type
    stripping turned off.

    The old Nodes are this Node with a preload, so the tests cannot catch syntax an old Node cannot parse, or a
    global or method it lacks: script/node-check.cjs keeps to the syntax and APIs its header names for that reason."""

    def test_each_command_names_the_node_it_needs_and_changes_nothing(self) -> None:
        calls = self.home / "calls"
        for name in ("npm", "pi"):
            script(self.home / "bin" / name, f'echo "{name} $*" >> "{calls}"\nexit 1')
        state = Path(self.env[f"{ENV_PREFIX}_STATE_DIR"])
        state.mkdir()
        (state / "usage.json").write_text("saved")
        settings = Path(self.env["PI_CODING_AGENT_DIR"]) / f"{CONFIG['package']}.json"
        kept = settings.read_text()
        nodes: dict[str, tuple[str, str]] = {}
        nodes["16.20.0"] = (f"--import {old_node(self.home, '16.20.0', 'undefined', True)}", "found 16.20.0")
        for version, typescript in (("22.5.0", "undefined"), ("23.3.0", "false")):
            nodes[version] = (f"--import {old_node(self.home, version, typescript)}", f"found {version}")
        nodes["type stripping off"] = ("--no-experimental-strip-types", "which does not strip TypeScript types")
        commands: list[tuple[str, ...]] = [(), ("--check",), ("--start-endpoint",), ("--uninstall",)]
        if OTHER:
            commands.append((OTHER["restoreFlag"],))
        for node, (options, found) in nodes.items():
            for args in commands:
                with self.subTest(node=node, command=" ".join(("script/setup", *args))):
                    calls.unlink(missing_ok=True)
                    done = subprocess.run(  # nosec B603
                        [str(ROOT / "script" / "setup"), *args],
                        env={**self.env, f"{ENV_PREFIX}_PORT": str(self.free_port()), "NODE_OPTIONS": options},
                        capture_output=True,
                        text=True,
                        timeout=120,
                        check=False,
                    )
                    out = done.stdout + done.stderr
                    self.assertNotEqual(done.returncode, 0, out)
                    self.assertIn("Node 22.19 or later", out)
                    self.assertIn(found, out)
                    self.assertNotIn("ERR_UNKNOWN_FILE_EXTENSION", out)
                    self.assertFalse(calls.exists(), out)
                    self.assertEqual(settings.read_text(), kept, out)
                    self.assertEqual((state / "usage.json").read_text(), "saved", out)

    def test_setup_mjs_run_directly_names_the_node_before_it_loads_any_built_in(self) -> None:
        preload = old_node(self.home, "16.20.0", "undefined", True)
        done = subprocess.run(  # nosec B603
            ["node", "--import", str(preload), str(ROOT / "script" / "setup.mjs"), "--uninstall"],
            env={**self.env, f"{ENV_PREFIX}_PORT": str(self.free_port())},
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        out = done.stdout + done.stderr
        self.assertNotEqual(done.returncode, 0, out)
        self.assertIn("Node 22.19 or later", out)
        self.assertIn("found 16.20.0", out)
        self.assertNotIn("ERR_UNKNOWN_BUILTIN_MODULE", out)
        self.assertTrue((Path(self.env["PI_CODING_AGENT_DIR"]) / f"{CONFIG['package']}.json").exists(), out)

    def test_node_check_on_a_node_that_can_run_setup_exits_0_and_runs_nothing(self) -> None:
        calls = self.home / "calls"
        for name in ("npm", "pi"):
            script(self.home / "bin" / name, f'echo "{name} $*" >> "{calls}"\nexit 1')
        done = subprocess.run(  # nosec B603
            [str(ROOT / "script" / "setup"), "--node-check"],
            env={**self.env, f"{ENV_PREFIX}_PORT": str(self.free_port())},
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(done.stdout + done.stderr, "")
        self.assertFalse(calls.exists())


class SetupRestartTest(SetupFixture):
    def test_help_and_invalid_arguments_do_not_touch_a_running_endpoint(self) -> None:
        npm_calls = self.home / "npm-calls"
        script(self.home / "bin" / "npm", f'echo "$@" >> "{npm_calls}"')
        requests = self.home / "requests"
        preload = self.home / "record.mjs"
        preload.write_text(
            'import { appendFileSync } from "node:fs";\n'
            f"import {{ local }} from {json.dumps(str(ROOT / 'extensions/local-request.ts'))};\n"
            "const request = local.fetch;\n"
            f"local.fetch = (...args) => {{ appendFileSync({json.dumps(str(requests))}, String(args[0])); "
            "return request(...args); };\n"
        )
        for args, code in (
            (("--help",), 0),
            (("--hlep",), 2),
            (("--answers", "--check"), 2),
            (("--check", "--uninstall"), 2),
            (("--",), 2),
        ):
            with self.subTest(args=args), Endpoint() as endpoint:
                npm_calls.unlink(missing_ok=True)
                requests.unlink(missing_ok=True)
                self.assertEqual(endpoint.messages([user("CMD:ECHO")], headers=bound("one", 1)).text, "ECHO")
                self.env[f"{ENV_PREFIX}_STATE_DIR"] = str(endpoint.state)
                self.env[f"{ENV_PREFIX}_PORT"] = str(endpoint.port)
                before = {p.relative_to(self.home): p.read_bytes() for p in self.home.rglob("*") if p.is_file()}
                status = endpoint.status()
                done = subprocess.run(  # nosec B603
                    [str(ROOT / "script" / "setup"), *args],
                    env={**self.env, "NODE_OPTIONS": f"--import {preload.as_uri()}"},
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                self.assertFalse(npm_calls.exists(), "setup ran npm")
                self.assertFalse(requests.exists(), "setup contacted the endpoint")
                self.assertEqual(done.returncode, code, done.stdout + done.stderr)
                self.assertIn("Usage:", done.stdout if code == 0 else done.stderr)
                after = {p.relative_to(self.home): p.read_bytes() for p in self.home.rglob("*") if p.is_file()}
                self.assertEqual(after, before)
                self.assertEqual(endpoint.status()["instance"], status["instance"])
                self.assertFalse(endpoint.status()["draining"])
                self.assertEqual(endpoint.messages([user("CMD:ECHO")], headers=bound("two", 1)).text, "ECHO")

    def test_unchanged_setup_keeps_the_endpoint_accepting_work(self) -> None:
        self.python_reads_usage()
        script(self.home / "bin" / "npm", 'echo "setup must not reinstall matching dependencies" >&2\nexit 1')
        self.env.pop(f"{ENV_PREFIX}_EXIT_IDLE", None)
        with Endpoint(exit_idle=600) as endpoint:
            self.assertEqual(endpoint.messages([user("CMD:ECHO")], headers=bound("one", 1)).text, "ECHO")
            status = endpoint.status()
            self.assertEqual(status["exit_idle_seconds"], 600)
            self.env[f"{ENV_PREFIX}_STATE_DIR"] = str(endpoint.state)
            done = self.setup(endpoint.port)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            after = endpoint.status()
            self.assertEqual(after["instance"], status["instance"])
            self.assertFalse(after["draining"])
            self.assertEqual(endpoint.messages([user("CMD:ECHO")], headers=bound("two", 1)).text, "ECHO")

    def test_changing_the_exit_idle_option_replaces_an_otherwise_matching_endpoint(self) -> None:
        self.python_reads_usage()
        self.env[f"{ENV_PREFIX}_EXIT_IDLE"] = "900"
        with Endpoint(exit_idle=600) as endpoint:
            self.assertEqual(endpoint.messages([user("CMD:ECHO")]).text, "ECHO")
            self.env[f"{ENV_PREFIX}_STATE_DIR"] = str(endpoint.state)
            done = self.setup(endpoint.port)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertEqual(endpoint.proc.wait(20), 0, done.stdout + done.stderr)
        self.assertIn("next request starts", done.stdout)

    def update_with_a_holding_window(self, state: str) -> None:
        """A window that uses another provider holds the endpoint in `state` and sends no request. After the update,
        a new endpoint must answer with that hold, so a delegated run, which never starts one, still finds it."""
        script(
            self.home / "bin" / "python",
            '[ "$1" = --version ] && echo "Python 3.9.6" && exit 0\n'
            f'case "$2" in setting-paths|serve) exec "{sys.executable}" -B "$@" ;; esac\nexit 1',
        )
        # The new endpoint keeps its session folders under TMPDIR, so they go in this test's folder.
        (self.home / "tmp").mkdir()
        self.env["TMPDIR"] = str(self.home / "tmp")
        window, process = pi_process(self)
        with Endpoint(state=state) as endpoint:
            self.assertEqual(endpoint.post("/v1/hold", {"holders": [process]})[0], 200)
            done = self.setup(endpoint.port)
            out = done.stdout + done.stderr
            self.assertEqual(endpoint.proc.wait(20), 0, out)
            try:
                status = endpoint.status()
            except OSError:
                self.fail(f"no endpoint answers after the update while a window holds it:\n{out}")
            started = int(status["pid"])
            try:
                self.assertNotEqual(started, endpoint.proc.pid)
                self.assertEqual(status["holders"], [window.pid], out)
                self.assertFalse(status["draining"])
            finally:
                os.kill(started, 15)
                self.assertTrue(endpoint.wait_for(lambda: not pid_alive(started)), "the new endpoint did not stop")
        self.assertIn("started the new version for the open Pi windows", out)

    def test_an_update_with_a_window_holding_the_endpoint_starts_the_new_version_for_it(self) -> None:
        state = self.home / "held-state"
        state.mkdir()
        self.env[f"{ENV_PREFIX}_STATE_DIR"] = str(state)
        self.update_with_a_holding_window(str(state))

    def test_setup_run_again_starts_the_endpoint_for_holds_left_with_no_endpoint_running(self) -> None:
        # An earlier run could not start the new version: no endpoint answers, and holders.json still lists the window.
        script(
            self.home / "bin" / "python",
            '[ "$1" = --version ] && echo "Python 3.9.6" && exit 0\n'
            f'case "$2" in setting-paths|serve) exec "{sys.executable}" -B "$@" ;; esac\nexit 1',
        )
        (self.home / "tmp").mkdir()
        self.env["TMPDIR"] = str(self.home / "tmp")
        state = self.home / "held-state"
        state.mkdir()
        self.env[f"{ENV_PREFIX}_STATE_DIR"] = str(state)
        window, process = pi_process(self)
        (state / "holders.json").write_text(json.dumps({"holders": [process]}))
        port = self.free_port()
        done = self.setup(port)
        out = done.stdout + done.stderr
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("GET", "/status")
            status = json.loads(conn.getresponse().read())
            conn.close()
        except OSError:
            self.fail(f"no endpoint answers after setup ran again:\n{out}")
        started = int(status["pid"])
        try:
            self.assertEqual(status["holders"], [window.pid], out)
        finally:
            os.kill(started, 15)
            deadline = time.monotonic() + 15
            while pid_alive(started) and time.monotonic() < deadline:
                time.sleep(0.05)
        self.assertIn("Started the new version for the open Pi windows", out)

    def test_an_update_passes_the_holds_of_an_endpoint_on_the_legacy_folder_to_the_new_one(self) -> None:
        legacy = Path(self.env["HOME"]) / ".local/state" / CONFIG["stateDir"]
        legacy.parent.mkdir(parents=True)
        self.env.pop(f"{ENV_PREFIX}_STATE_DIR")
        self.env["XDG_STATE_HOME"] = str(self.home / "xdg")
        self.update_with_a_holding_window(str(legacy))

    def test_uninstall_drains_this_homes_endpoint_on_the_legacy_folder_before_deleting_it(self) -> None:
        legacy = Path(self.env["HOME"]) / ".local/state" / CONFIG["stateDir"]
        legacy.parent.mkdir(parents=True)
        self.env.pop(f"{ENV_PREFIX}_STATE_DIR")
        self.env["XDG_STATE_HOME"] = str(self.home / "xdg")
        with Endpoint(state=str(legacy)) as endpoint:
            self.assertEqual(endpoint.messages([user("CMD:ECHO")]).text, "ECHO")
            done = self.setup(endpoint.port, "--uninstall")
            self.assertEqual(endpoint.proc.wait(20), 0, done.stdout + done.stderr)
        self.assertNotIn("another home", done.stdout)

    def nameless(self, more: dict[str, Any] | None = None) -> int:
        """A program on a port that says it is this package's endpoint and names no state folder, unless `more` does."""
        said = {"package": CONFIG["package"], "protocol": 1, **(more or {})}

        class Nameless(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                body = json.dumps(said).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:
                raise AssertionError("setup asked an endpoint of unknown home to drain")

            def log_message(self, *_: Any) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Nameless)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return int(server.server_address[1])

    def test_an_endpoint_whose_home_cannot_be_told_stops_setup_and_uninstall_deletes_nothing(self) -> None:
        state = Path(self.env[f"{ENV_PREFIX}_STATE_DIR"])
        state.mkdir()
        (state / "usage.json").write_text("saved")
        settings = Path(self.env["PI_CODING_AGENT_DIR"]) / f"{CONFIG['package']}.json"
        port = self.nameless()
        done = self.setup(port, "--uninstall")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("not done: the running endpoint cannot be identified safely", done.stdout)
        self.assertEqual((state / "usage.json").read_text(), "saved")
        self.assertTrue(settings.exists(), "the settings file stays")
        installed = self.setup(port)
        self.assertNotEqual(installed.returncode, 0)
        self.assertIn("stop: the running endpoint cannot be identified safely", installed.stdout)

    def test_another_homes_endpoint_without_a_usable_instance_id_stops_neither_setup_nor_uninstall(self) -> None:
        settings = Path(self.env["PI_CODING_AGENT_DIR"]) / f"{CONFIG['package']}.json"
        other = str(self.home / "another-home" / "state")
        for instance in (None, "bad"):
            with self.subTest(instance=instance):
                port = self.nameless({"state_dir": other, "instance": instance})
                installed = self.setup(port)
                self.assertIn("belongs to another home", installed.stdout)
                self.assertNotIn("cannot be identified safely", installed.stdout)
                self.assertTrue(settings.exists())
                gone = self.setup(port, "--uninstall")
                self.assertNotIn("cannot be identified safely", gone.stdout)
                self.assertFalse(settings.exists(), gone.stdout + gone.stderr)

    def test_setup_leaves_another_homes_endpoint_on_the_same_port_running(self) -> None:
        with Endpoint() as endpoint:
            self.assertEqual(endpoint.messages([user("CMD:ECHO")]).text, "ECHO")
            self.assertNotEqual(Path(self.env[f"{ENV_PREFIX}_STATE_DIR"]), endpoint.state)
            done = self.setup(endpoint.port)
            self.assertIsNone(endpoint.proc.poll(), done.stdout + done.stderr)
            self.assertFalse(endpoint.status()["draining"])
            self.assertIn("belongs to another home", done.stdout)
            gone = self.setup(endpoint.port, "--uninstall")
            self.assertIsNone(endpoint.proc.poll(), gone.stdout + gone.stderr)
            self.assertFalse(endpoint.status()["draining"])

    def stand_in(self, drain_answers: bool, state: str | None = None) -> int:
        """A program on a port that says it is this package's endpoint and never exits. With `drain_answers`, it agrees
        to drain; without, it drops the drain request unanswered. It names this home's state folder. Returns its
        port."""
        state = state or self.env[f"{ENV_PREFIX}_STATE_DIR"]

        class StandIn(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.answer(
                    {"package": CONFIG["package"], "protocol": 2, "state_dir": state, "instance": RECORDER_INSTANCE}
                )

            def do_POST(self) -> None:
                if drain_answers:
                    self.answer({"draining": True, "protocol": 2, "sessions": 1, "instance": RECORDER_INSTANCE})
                else:
                    self.close_connection = True

            def answer(self, value: Any) -> None:
                body = json.dumps(value).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_: Any) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), StandIn)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return int(server.server_address[1])

    def test_an_update_says_the_endpoint_exits_after_its_open_turns_when_it_agreed_to_drain(self) -> None:
        done = self.setup_after_drain_polls(self.stand_in(drain_answers=True))
        self.assertIn("exits when its open turns end", done.stdout)
        self.assertNotIn("could not ask", done.stdout)

    def test_an_update_says_so_when_it_could_not_ask_the_endpoint_to_exit(self) -> None:
        done = self.setup(self.stand_in(drain_answers=False))
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("did not confirm the request", done.stdout)
        self.assertNotIn("exits when its open turns end", done.stdout)

    def test_uninstall_finds_the_state_folder_under_an_absolute_xdg_state_home(self) -> None:
        xdg = self.home / "xdg-state"
        state = xdg / CONFIG["stateDir"]
        state.mkdir(parents=True)
        self.env.pop(f"{ENV_PREFIX}_STATE_DIR")
        self.env["XDG_STATE_HOME"] = str(xdg)
        done = self.setup(self.free_port(), "--uninstall")
        self.assertIn(f"Removed the endpoint's state folder {state}", done.stdout, done.stdout + done.stderr)
        self.assertFalse(state.exists())

    def test_uninstall_removes_only_this_providers_sandbox_usage_files_and_keeps_other_and_legacy_files(self) -> None:
        provider = CONFIG["provider"]
        agent = Path(self.env["PI_CODING_AGENT_DIR"])
        legacy_dir = agent / "other-tool" / "usage.d"
        legacy_dir.mkdir(parents=True)
        legacy_file = legacy_dir / f"{provider}.json"
        legacy_file.write_text(
            json.dumps({"schema": "other-tool.usage.v1", "providers": [provider]}),
            encoding="utf-8",
        )
        for label, xdg_value, base in (
            ("absolute", str(self.home / "xdg-uninstall"), self.home / "xdg-uninstall"),
            ("relative-fallback", "relative/state", Path(self.env["HOME"]) / ".local" / "state"),
        ):
            with self.subTest(case=label):
                usage_dir = base / "pi-subagent-sandbox" / "usage.d"
                usage_dir.mkdir(parents=True, exist_ok=True)
                mine = usage_dir / f"{provider}.json"
                other = usage_dir / "other-provider.json"
                wrong_schema = usage_dir / "old-schema.json"
                mine.write_text(
                    json.dumps({"schema": "pi-subagent-sandbox.usage.v1", "providers": [provider]}),
                    encoding="utf-8",
                )
                other.write_text(
                    json.dumps({"schema": "pi-subagent-sandbox.usage.v1", "providers": ["other"]}),
                    encoding="utf-8",
                )
                wrong_schema.write_text(
                    json.dumps({"schema": "other-tool.usage.v1", "providers": [provider]}),
                    encoding="utf-8",
                )
                self.env["XDG_STATE_HOME"] = xdg_value
                done = self.setup(self.free_port(), "--uninstall")
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertIn("Removed 1 usage file from the sandbox usage folder.", done.stdout)
                self.assertFalse(mine.exists(), "this provider's sandbox usage file is removed")
                self.assertTrue(other.exists(), "other providers' sandbox usage files stay")
                self.assertTrue(wrong_schema.exists(), "non-matching schema files stay")
                self.assertTrue(legacy_file.exists(), "another tool's usage files stay untouched")

    def test_uninstall_removes_sandbox_usage_files_after_endpoint_finishes_draining(self) -> None:
        provider = CONFIG["provider"]
        own_state = Path(self.env[f"{ENV_PREFIX}_STATE_DIR"])
        own_state.mkdir(parents=True, exist_ok=True)
        xdg = self.home / "xdg-drain-usage"
        usage_dir = xdg / "pi-subagent-sandbox" / "usage.d"
        usage_dir.mkdir(parents=True)
        mine = usage_dir / f"{provider}.json"
        instance = "c" * 32
        drained = threading.Event()
        server_box: list[ThreadingHTTPServer] = []

        class DrainingWriter(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                body = json.dumps(
                    {
                        "package": CONFIG["package"],
                        "protocol": 2,
                        "state_dir": str(own_state),
                        "root": str(ROOT.resolve()),
                        "instance": instance,
                        "sessions": ["turn-1"],
                        "draining": False,
                    }
                ).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:
                length = int(self.headers.get("content-length") or 0)
                if length:
                    self.rfile.read(length)
                # Simulate a turn finishing during drain and writing a fresh pool usage file.
                mine.write_text(
                    json.dumps({"schema": "pi-subagent-sandbox.usage.v1", "providers": [provider]}),
                    encoding="utf-8",
                )
                body = json.dumps({"draining": True, "instance": instance, "sessions": 0}).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                drained.set()

                def stop_server() -> None:
                    server_box[0].shutdown()
                    server_box[0].server_close()

                threading.Thread(target=stop_server, daemon=True).start()

            def log_message(self, *_: Any) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), DrainingWriter)
        server_box.append(server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        self.env["XDG_STATE_HOME"] = str(xdg)
        done = self.setup(server.server_address[1], "--uninstall")
        self.assertTrue(drained.is_set(), done.stdout + done.stderr)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("Removed 1 usage file from the sandbox usage folder.", done.stdout)
        self.assertFalse(mine.exists(), "usage file written during endpoint drain must be removed after drain exits")

    def test_uninstall_removes_this_homes_sandbox_usage_files_when_another_homes_endpoint_uses_the_port(self) -> None:
        provider = CONFIG["provider"]
        xdg = self.home / "xdg-other-home-port"
        usage_dir = xdg / "pi-subagent-sandbox" / "usage.d"
        usage_dir.mkdir(parents=True)
        mine = usage_dir / f"{provider}.json"
        other_provider = usage_dir / "other-provider.json"
        mine.write_text(
            json.dumps({"schema": "pi-subagent-sandbox.usage.v1", "providers": [provider]}), encoding="utf-8"
        )
        other_provider.write_text(
            json.dumps({"schema": "pi-subagent-sandbox.usage.v1", "providers": ["other"]}), encoding="utf-8"
        )
        self.env["XDG_STATE_HOME"] = str(xdg)
        with Endpoint() as other_endpoint:
            self.assertNotEqual(Path(self.env[f"{ENV_PREFIX}_STATE_DIR"]), other_endpoint.state)
            done = self.setup(other_endpoint.port, "--uninstall")
            self.assertIsNone(other_endpoint.proc.poll(), done.stdout + done.stderr)
            self.assertFalse(other_endpoint.status()["draining"])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("belongs to another home", done.stdout)
        self.assertIn("Removed 1 usage file from the sandbox usage folder.", done.stdout)
        self.assertFalse(mine.exists(), "this installation's sandbox usage file must be removed")
        self.assertTrue(other_provider.exists(), "another provider's sandbox usage file must stay")

        # When another installation uses a different STATE_DIR override but shares this XDG_STATE_HOME,
        # uninstall leaves that endpoint running and preserves the shared sandbox usage files.
        mine.write_text(
            json.dumps({"schema": "pi-subagent-sandbox.usage.v1", "providers": [provider]}), encoding="utf-8"
        )
        with Endpoint(env={"XDG_STATE_HOME": str(xdg)}) as shared_xdg_endpoint:
            self.assertNotEqual(Path(self.env[f"{ENV_PREFIX}_STATE_DIR"]), shared_xdg_endpoint.state)
            kept = self.setup(shared_xdg_endpoint.port, "--uninstall")
            self.assertIsNone(shared_xdg_endpoint.proc.poll(), kept.stdout + kept.stderr)
            self.assertFalse(shared_xdg_endpoint.status()["draining"])
        self.assertEqual(kept.returncode, 0, kept.stdout + kept.stderr)
        self.assertNotIn("Removed 1 usage file", kept.stdout)
        self.assertTrue(mine.exists(), "shared sandbox usage file must stay while another endpoint uses the same dir")

        # On case-insensitive volumes (default macOS APFS), case-differing XDG_STATE_HOME spellings still
        # refer to the same usage.d directory and preserve shared sandbox usage files.
        alt_xdg = xdg.parent / xdg.name.upper()
        if alt_xdg.exists() and os.path.samefile(xdg, alt_xdg) and str(alt_xdg) != str(xdg):
            with Endpoint(env={"XDG_STATE_HOME": str(alt_xdg)}) as case_xdg_endpoint:
                kept_case = self.setup(case_xdg_endpoint.port, "--uninstall")
                self.assertIsNone(case_xdg_endpoint.proc.poll(), kept_case.stdout + kept_case.stderr)
            self.assertEqual(kept_case.returncode, 0, kept_case.stdout + kept_case.stderr)
            self.assertNotIn("Removed 1 usage file", kept_case.stdout)
            self.assertTrue(mine.exists(), "case-differing spelling of the same usage dir must preserve shared files")

    def test_uninstall_waits_for_draining_peer_before_cleanup_and_fails_if_it_outlasts_wait(self) -> None:
        core_dir = str(ROOT / "endpoint" / "core")
        if core_dir not in sys.path:
            sys.path.insert(0, core_dir)
        import provider_core  # noqa: PLC0415

        provider = CONFIG["provider"]
        own_state = Path(self.env[f"{ENV_PREFIX}_STATE_DIR"])
        draining_dir = own_state / "draining"
        draining_dir.mkdir(parents=True, exist_ok=True)
        xdg = self.home / "xdg-draining-peer"
        usage_dir = xdg / "pi-subagent-sandbox" / "usage.d"
        usage_dir.mkdir(parents=True)
        mine = usage_dir / f"{provider}.json"
        self.env["XDG_STATE_HOME"] = str(xdg)

        started = int(provider_core.process_start(os.getpid()) or 0)
        self.assertGreater(started, 0)

        def start_peer(
            instance: str, probed: threading.Event | None = None, on_probe: Any = None
        ) -> ThreadingHTTPServer:
            class PeerHandler(BaseHTTPRequestHandler):
                def do_GET(self) -> None:
                    if on_probe is not None:
                        on_probe()
                    if probed is not None:
                        probed.set()
                    body = json.dumps(
                        {
                            "package": CONFIG["package"],
                            "protocol": 2,
                            "pid": os.getpid(),
                            "state_dir": str(own_state),
                            "root": str(ROOT.resolve()),
                            "instance": instance,
                            "draining": True,
                            "sessions": ["turn-1"],
                        }
                    ).encode()
                    self.send_response(200)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *_: Any) -> None:
                    pass

            srv = ThreadingHTTPServer(("127.0.0.1", 0), PeerHandler)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
            return srv

        def start_public(instance: str, drained: threading.Event) -> ThreadingHTTPServer:
            box: list[ThreadingHTTPServer] = []

            class PublicHandler(BaseHTTPRequestHandler):
                def do_GET(self) -> None:
                    body = json.dumps(
                        {
                            "package": CONFIG["package"],
                            "protocol": 2,
                            "pid": os.getpid(),
                            "state_dir": str(own_state),
                            "root": str(ROOT.resolve()),
                            "instance": instance,
                            "draining": False,
                            "sessions": [],
                        }
                    ).encode()
                    self.send_response(200)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def do_POST(self) -> None:
                    length = int(self.headers.get("content-length") or 0)
                    if length:
                        self.rfile.read(length)
                    drained.set()
                    body = json.dumps({"draining": True, "instance": instance, "sessions": 0}).encode()
                    self.send_response(200)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                    def stop_public() -> None:
                        box[0].shutdown()
                        box[0].server_close()

                    threading.Thread(target=stop_public, daemon=True).start()

                def log_message(self, *_: Any) -> None:
                    pass

            srv = ThreadingHTTPServer(("127.0.0.1", 0), PublicHandler)
            box.append(srv)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
            return srv

        # 1. Peer finishes only after uninstall probes it; public endpoint stays serving until peer finishes.
        inst_ok = "d" * 32
        probed = threading.Event()
        public_drained = threading.Event()
        drained_before_probe: list[bool] = []
        srv_pub = start_public("f" * 32, public_drained)
        srv_ok = start_peer(
            inst_ok, probed=probed, on_probe=lambda: drained_before_probe.append(public_drained.is_set())
        )
        record_ok = draining_dir / f"{inst_ok}.json"
        record_ok.write_text(
            json.dumps(
                {
                    "instance": inst_ok,
                    "pid": os.getpid(),
                    "started": started,
                    "port": srv_ok.server_address[1],
                    "canonical_port": srv_pub.server_address[1],
                }
            ),
            encoding="utf-8",
        )

        def finish_peer() -> None:
            if not probed.wait(timeout=10):
                return
            mine.write_text(
                json.dumps({"schema": "pi-subagent-sandbox.usage.v1", "providers": [provider]}), encoding="utf-8"
            )
            record_ok.unlink(missing_ok=True)
            srv_ok.shutdown()
            srv_ok.server_close()

        finisher = threading.Thread(target=finish_peer, daemon=True)
        finisher.start()
        done_ok = self.setup(srv_pub.server_address[1], "--uninstall")
        finisher.join(timeout=5)
        self.assertTrue(probed.is_set(), "uninstall must probe the live draining peer")
        self.assertTrue(
            drained_before_probe and not any(drained_before_probe),
            "public endpoint must stay up while peer drains",
        )
        self.assertTrue(public_drained.is_set(), "public endpoint must drain after private peer finishes")
        self.assertEqual(done_ok.returncode, 0, done_ok.stdout + done_ok.stderr)
        self.assertIn("Done.", done_ok.stdout)
        self.assertFalse(own_state.exists())
        self.assertFalse(
            mine.exists(), "usage file written while peer was draining must be cleaned after peer finishes"
        )

        # 2. A draining peer outlasts the wait: public endpoint stays up, files stay, failure uses messages.json.
        draining_dir.mkdir(parents=True, exist_ok=True)
        mine.write_text(
            json.dumps({"schema": "pi-subagent-sandbox.usage.v1", "providers": [provider]}), encoding="utf-8"
        )
        inst_busy = "e" * 32
        pub_busy_drained = threading.Event()
        srv_pub_busy = start_public("a" * 32, pub_busy_drained)
        srv_busy = start_peer(inst_busy)
        (draining_dir / f"{inst_busy}.json").write_text(
            json.dumps(
                {
                    "instance": inst_busy,
                    "pid": os.getpid(),
                    "started": started,
                    "port": srv_busy.server_address[1],
                    "canonical_port": srv_pub_busy.server_address[1],
                }
            ),
            encoding="utf-8",
        )
        done_busy = self.setup_after_drain_polls(srv_pub_busy.server_address[1], "--uninstall")
        self.assertNotEqual(done_busy.returncode, 0, done_busy.stdout + done_busy.stderr)
        self.assertNotIn("Done.", done_busy.stdout)
        self.assertFalse(pub_busy_drained.is_set(), "public endpoint must not drain while private peer outlasts wait")
        self.assertTrue(own_state.exists(), "busy draining peer's state folder must stay")
        self.assertTrue(mine.exists(), "sandbox usage file must stay while draining peer is still alive")
        messages = json.loads((ROOT / "messages.json").read_text(encoding="utf-8"))
        self.assertIn("setupUninstallDrainingPeer", messages)
        self.assertIn(messages["setupUninstallDrainingPeer"].replace("{folder}", str(own_state)), done_busy.stdout)

        # 3. Even when another checkout's LaunchAgent claims this state folder on a different port,
        # uninstall still waits for a private draining peer whose canonical_port is our public port.
        other_checkout = self.home / "other-checkout"
        other_checkout.mkdir(parents=True, exist_ok=True)
        pub_shared_drained = threading.Event()
        srv_pub_shared = start_public("b" * 32, pub_shared_drained)
        other_port = self.free_port()
        while other_port == srv_pub_shared.server_address[1]:
            other_port = self.free_port()
        service_label = f"{CONFIG['package']}.endpoint"
        fake_plist = self.home / "LaunchAgents" / f"{service_label}.plist"
        fake_plist.parent.mkdir(parents=True, exist_ok=True)
        import plistlib  # noqa: PLC0415

        fake_plist.write_bytes(
            plistlib.dumps(
                {
                    "Label": service_label,
                    "ProgramArguments": [
                        sys.executable,
                        str(other_checkout / "endpoint" / "endpoint.py"),
                        "serve",
                        "--service",
                        "--port",
                        str(other_port),
                        "--state-dir",
                        str(own_state),
                    ],
                    "KeepAlive": True,
                }
            )
        )
        self.addCleanup(fake_plist.unlink, missing_ok=True)
        inst_shared = "c" * 32
        shared_peer_probed = threading.Event()
        srv_shared_peer = start_peer(inst_shared, probed=shared_peer_probed)
        for old_rec in draining_dir.glob("*.json"):
            old_rec.unlink()
        (draining_dir / f"{inst_shared}.json").write_text(
            json.dumps(
                {
                    "instance": inst_shared,
                    "pid": os.getpid(),
                    "started": started,
                    "port": srv_shared_peer.server_address[1],
                    "canonical_port": srv_pub_shared.server_address[1],
                }
            ),
            encoding="utf-8",
        )
        done_shared = self.setup_after_drain_polls(srv_pub_shared.server_address[1], "--uninstall")
        self.assertNotEqual(done_shared.returncode, 0, done_shared.stdout + done_shared.stderr)
        self.assertTrue(
            shared_peer_probed.is_set(),
            "uninstall must probe the private draining peer in the shared state folder",
        )
        self.assertIn(messages["setupUninstallDrainingPeer"].replace("{folder}", str(own_state)), done_shared.stdout)
        self.assertFalse(
            pub_shared_drained.is_set(),
            "public endpoint must stay up while peer using its canonical port drains in a shared state folder",
        )

    def test_uninstall_removes_the_old_state_folder_and_the_xdg_one(self) -> None:
        home, xdg = self.home / "user-home", self.home / "xdg-both"
        legacy, current = home / ".local/state" / CONFIG["stateDir"], xdg / CONFIG["stateDir"]
        for folder in (legacy, current):
            folder.mkdir(parents=True)
        self.env.pop(f"{ENV_PREFIX}_STATE_DIR")
        self.env.update(XDG_STATE_HOME=str(xdg), HOME=str(home))
        done = self.setup(self.free_port(), "--uninstall")
        self.assertFalse(current.exists(), done.stdout + done.stderr)
        self.assertFalse(legacy.exists(), done.stdout + done.stderr)

    def old_and_new(self, xdg: Path) -> tuple[Path, Path]:
        """Point HOME and XDG_STATE_HOME at test folders; return the old folder and the one in use."""
        home = self.home / "user-home"
        self.env.pop(f"{ENV_PREFIX}_STATE_DIR", None)
        self.env.update(XDG_STATE_HOME=str(xdg), HOME=str(home))
        return home / ".local/state" / CONFIG["stateDir"], xdg / CONFIG["stateDir"]

    @staticmethod
    def saved(folder: Path) -> None:
        (folder / "catalog").mkdir(parents=True, exist_ok=True)
        (folder / "catalog" / f"{CONFIG['provider']}.json").write_text("{}", encoding="utf-8")
        (folder / "usage.json").write_text("{}", encoding="utf-8")

    def test_uninstall_removes_the_folder_in_use_once_under_any_spelling(self) -> None:
        home = self.home / "user-home"
        (home / ".local/state").mkdir(parents=True)
        link = self.home / "state-link"
        link.symlink_to(home / ".local/state")
        for xdg in (home / ".local/state", link):
            legacy, _current = self.old_and_new(xdg)
            self.saved(legacy)
            done = self.setup(self.free_port(), "--uninstall")
            self.assertEqual(done.stdout.count("Removed the endpoint's state folder"), 1, done.stdout + done.stderr)
            self.assertFalse(legacy.exists())

    def link_state(self, *chain: Path) -> tuple[Path, Path]:
        """XDG_STATE_HOME/<stateDir> as a symbolic link (through the given links in turn) to the old folder."""
        legacy, current = self.old_and_new(self.home / "xdg-link")
        self.saved(legacy)
        current.parent.mkdir(parents=True)
        target = legacy
        for link in reversed(chain):
            link.symlink_to(target)
            target = link
        current.symlink_to(target)
        return legacy, current

    def test_uninstall_removes_the_real_folder_when_the_state_folder_is_a_symbolic_link(self) -> None:
        legacy, current = self.link_state()
        done = self.setup(self.free_port(), "--uninstall")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertFalse(legacy.exists(), done.stdout)
        self.assertFalse(os.path.lexists(current), "the link goes too")
        self.assertIn(f"Removed the endpoint's state folder {legacy}", done.stdout)

    def test_uninstall_follows_a_chain_of_two_links_and_removes_each_link(self) -> None:
        middle = self.home / "middle-link"
        legacy, current = self.link_state(middle)
        done = self.setup(self.free_port(), "--uninstall")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertFalse(legacy.exists(), done.stdout)
        self.assertFalse(os.path.lexists(current))
        self.assertFalse(os.path.lexists(middle))

    def test_uninstall_removes_a_dangling_link_and_does_not_claim_a_folder_was_removed(self) -> None:
        _legacy, current = self.old_and_new(self.home / "xdg-dangling")
        current.parent.mkdir(parents=True)
        current.symlink_to(self.home / "gone")
        done = self.setup(self.free_port(), "--uninstall")
        self.assertFalse(os.path.lexists(current))
        self.assertIn("no longer exists", done.stdout, done.stdout + done.stderr)
        self.assertNotIn("Removed the endpoint's state folder", done.stdout)

    def test_uninstall_keeps_a_linked_folder_that_is_not_the_packages_own(self) -> None:
        _legacy, current = self.old_and_new(self.home / "xdg-foreign")
        foreign = self.home / "outside" / "my-notes"
        foreign.mkdir(parents=True)
        (foreign / "keep.txt").write_text("mine", encoding="utf-8")
        current.parent.mkdir(parents=True)
        current.symlink_to(foreign)
        done = self.setup(self.free_port(), "--uninstall")
        self.assertTrue((foreign / "keep.txt").exists(), done.stdout + done.stderr)
        self.assertIn(f"kept {foreign}", done.stdout)
        # The folder's name says nothing about who made it: setup can create a state folder under any name.
        self.assertNotIn("did not create", done.stdout)
        self.assertNotIn(f"Removed the endpoint's state folder {foreign}", done.stdout)

    def test_uninstall_keeps_a_linked_folder_that_an_explicit_state_folder_names(self) -> None:
        foreign = self.home / "outside" / "my-notes"
        foreign.mkdir(parents=True)
        (foreign / "keep.txt").write_text("mine", encoding="utf-8")
        link = self.home / "state-link"
        link.symlink_to(foreign)
        self.env[f"{ENV_PREFIX}_STATE_DIR"] = str(link)
        done = self.setup(self.free_port(), "--uninstall")
        self.assertTrue((foreign / "keep.txt").exists(), done.stdout + done.stderr)
        self.assertTrue(os.path.lexists(link), "the link stays with its folder")
        self.assertIn(f"kept {foreign}", done.stdout)

    def test_check_with_the_real_endpoint_changes_no_state_folder(self) -> None:
        legacy, current = self.old_and_new(self.home / "xdg-new")
        self.saved(legacy)
        # The real Python runs the real usage command, which reaches the stand-in CLI and fails; setup still asks it.
        self.env[f"{ENV_PREFIX}_PYTHON"] = sys.executable

        def snapshot() -> list[tuple[str, int, str]]:
            found = []
            for root in (legacy.parent, current.parent):
                if not root.exists():
                    continue
                for path in sorted([root, *root.rglob("*")]):
                    data = path.read_bytes() if path.is_file() else b""
                    found.append((str(path), path.lstat().st_mode, hashlib.sha256(data).hexdigest()))
            return found

        before = snapshot()
        done = self.setup(self.free_port(), "--check")
        # An endpoint that cannot ask the stand-in CLI at all makes setup say the sign-in was not checked. The others
        # ask it and report that it is not signed in.
        reached = r"sign-in could not be checked" if CONFIG["cli"] == "muse" else r"not signed in|usage command"
        self.assertRegex(done.stdout, reached, "setup reached the endpoint's usage command")
        self.assertEqual(snapshot(), before, done.stdout + done.stderr)
        self.assertFalse(current.exists())

    def test_check_reads_usage_read_only_and_changes_no_file(self) -> None:
        state, agent, record = self.home / "state", self.home / "agent", self.home / "usage-env"
        state.mkdir()
        (state / "usage.json").write_text('{"status": "available"}', encoding="utf-8")
        # Python answers the version check and records the read-only marker the usage command was given.
        marker = f"{ENV_PREFIX}_USAGE_READ_ONLY"
        script(
            self.home / "bin" / "python",
            f'[ "$1" = --version ] && echo "Python 3.9.6" && exit 0\n'
            f'[ "$2" = usage ] && printf "%s" "${{{marker}-unset}}" > "{record}"\nexit 1',
        )

        def snapshot() -> list[tuple[str, int, str]]:
            found = []
            for root in (state, agent):
                for path in sorted([root, *root.rglob("*")]):
                    data = path.read_bytes() if path.is_file() else b""
                    found.append((str(path), path.lstat().st_mode, hashlib.sha256(data).hexdigest()))
            return found

        before = snapshot()
        done = self.setup(self.free_port(), "--check")
        self.assertEqual(record.read_text(encoding="utf-8"), "1", done.stdout + done.stderr)
        self.assertEqual(snapshot(), before, done.stdout + done.stderr)

    def test_uninstall_with_an_override_keeps_the_other_state_folders(self) -> None:
        legacy = Path(self.env["HOME"]) / ".local/state" / CONFIG["stateDir"]
        xdg = self.home / "xdg"
        current = xdg / CONFIG["stateDir"]
        own = Path(self.env[f"{ENV_PREFIX}_STATE_DIR"])
        for folder in (legacy, current, own):
            folder.mkdir(parents=True)
        self.env["XDG_STATE_HOME"] = str(xdg)
        done = self.setup(self.free_port(), "--uninstall")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertFalse(own.exists())
        self.assertTrue(legacy.exists())
        self.assertTrue(current.exists())

    def test_uninstall_keeps_both_state_folders_while_the_endpoint_is_busy(self) -> None:
        legacy = Path(self.env["HOME"]) / ".local/state" / CONFIG["stateDir"]
        xdg = self.home / "xdg"
        current = xdg / CONFIG["stateDir"]
        for folder in (legacy, current):
            folder.mkdir(parents=True)
            (folder / "usage.json").write_text("saved", encoding="utf-8")
        self.env.pop(f"{ENV_PREFIX}_STATE_DIR")
        self.env["XDG_STATE_HOME"] = str(xdg)
        done = self.setup_after_drain_polls(self.stand_in(drain_answers=True, state=str(current)), "--uninstall")
        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        for folder in (legacy, current):
            self.assertEqual((folder / "usage.json").read_text(encoding="utf-8"), "saved")

    def test_uninstall_keeps_the_state_folder_when_the_endpoint_answers_but_cannot_be_asked_to_exit(self) -> None:
        own_state = self.env[f"{ENV_PREFIX}_STATE_DIR"]
        drains: list[str] = []

        class Stubborn(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                body = json.dumps(
                    {
                        "package": CONFIG["package"],
                        "protocol": 2,
                        "state_dir": own_state,
                        "instance": RECORDER_INSTANCE,
                    }
                ).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:
                drains.append(self.path)
                self.close_connection = True  # no answer: the drain request fails

            def log_message(self, *_: Any) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Stubborn)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        state = self.home / "state"
        state.mkdir()
        done = self.setup(server.server_address[1], "--uninstall")
        self.assertTrue(state.exists(), done.stdout)
        self.assertIn("did not confirm that it would exit", done.stdout)
        self.assertEqual(drains, [f"/_pi/instance/{RECORDER_INSTANCE}/v1/drain"])
        self.assertNotEqual(done.returncode, 0)

    def check_without_the_cli_on_path(self, **env: str) -> str:
        """`--check` output with the CLI absent from PATH, so only a configured path or ~/.local/bin can supply it."""
        bare = self.home / "bare"
        bare.mkdir(exist_ok=True)
        for name in ("pi", "python"):
            shutil.copy(self.home / "bin" / name, bare / name)
        # Node alone, linked in, so a CLI installed beside it stays out of reach.
        if not (bare / "node").exists():
            (bare / "node").symlink_to(shutil.which("node") or "node")
        path = os.pathsep.join([str(bare), "/usr/bin", "/bin"])
        done = subprocess.run(
            ["node", str(ROOT / "script" / "setup.mjs"), "--check"],
            # Without the configured-path variable, unless this test sets it, so the user's own setting cannot
            # supply the CLI.
            env={
                **{k: v for k, v in self.env.items() if k != f"{ENV_PREFIX}_{CONFIG['cli'].upper()}"},
                "PATH": path,
                **env,
            },
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        return done.stdout

    def test_setup_finds_the_cli_at_its_configured_path(self) -> None:
        program = self.home / "elsewhere" / CONFIG["cli"]
        program.parent.mkdir()
        script(program, "echo 9.9.9")
        missing = f"{CONFIG['cli']} is not on PATH"
        self.assertIn(missing, self.check_without_the_cli_on_path(HOME=str(self.home)))
        self.assertNotIn(
            missing, self.check_without_the_cli_on_path(**{f"{ENV_PREFIX}_{CONFIG['cli'].upper()}": str(program)})
        )

    def test_setup_finds_the_cli_in_the_users_local_bin(self) -> None:
        local = self.home / ".local" / "bin"
        local.mkdir(parents=True)
        script(local / CONFIG["cli"], "echo 9.9.9")
        self.assertNotIn(f"{CONFIG['cli']} is not on PATH", self.check_without_the_cli_on_path(HOME=str(self.home)))

    def test_setup_keeps_the_settings_files_other_keys(self) -> None:
        settings = Path(self.env["PI_CODING_AGENT_DIR"]) / f"{CONFIG['package']}.json"
        settings.write_text(json.dumps({"docsTrim": True, "customFlag": False, "other": [1, 2]}))
        answers = self.home / "answers.json"
        answers.write_text(json.dumps({"docsTrim": False}))
        with Endpoint() as endpoint:
            done = self.setup(endpoint.port, "--reconfigure", "--answers", str(answers))
        self.assertEqual(json.loads(settings.read_text()), {"docsTrim": False, "customFlag": False, "other": [1, 2]})
        self.assertIn("Saved: shorter prompts off", done.stdout)

    def test_install_in_a_terminal_asks_nothing_and_saves_the_shipped_docs_trim(self) -> None:
        settings = Path(self.env["PI_CODING_AGENT_DIR"]) / f"{CONFIG['package']}.json"
        settings.unlink()
        code, printed = self.setup_in_terminal(self.free_port())
        self.assertIsNotNone(code, f"setup waited for an answer:\n{printed}")
        self.assertNotIn("[Y/n]", printed)
        self.assertNotIn("question", printed)
        self.assertEqual(json.loads(settings.read_text()), {"docsTrim": True})
        self.assertIn(f"Saved: shorter prompts on ({settings})", printed)

    def test_reconfigure_in_a_terminal_asks_nothing_and_restores_the_shipped_docs_trim(self) -> None:
        settings = Path(self.env["PI_CODING_AGENT_DIR"]) / f"{CONFIG['package']}.json"
        settings.write_text(json.dumps({"docsTrim": False, "other": 1}))
        code, printed = self.setup_in_terminal(self.free_port(), "--reconfigure")
        self.assertIsNotNone(code, f"setup waited for an answer:\n{printed}")
        self.assertNotIn("[Y/n]", printed)
        self.assertEqual(json.loads(settings.read_text()), {"docsTrim": True, "other": 1})

    def test_an_install_keeps_a_docs_trim_the_person_turned_off(self) -> None:
        settings = Path(self.env["PI_CODING_AGENT_DIR"]) / f"{CONFIG['package']}.json"
        settings.write_text(json.dumps({"docsTrim": False}))
        code, printed = self.setup_in_terminal(self.free_port())
        self.assertIsNotNone(code, f"setup waited for an answer:\n{printed}")
        self.assertEqual(json.loads(settings.read_text()), {"docsTrim": False})
        self.assertIn(f"Keeping your settings in {settings}", printed)

    def test_answers_in_a_terminal_set_the_docs_trim_without_asking(self) -> None:
        settings = Path(self.env["PI_CODING_AGENT_DIR"]) / f"{CONFIG['package']}.json"
        answers = self.home / "answers.json"
        answers.write_text(json.dumps({"docsTrim": False}))
        code, printed = self.setup_in_terminal(self.free_port(), "--answers", str(answers))
        self.assertIsNotNone(code, f"setup waited for an answer:\n{printed}")
        self.assertNotIn("[Y/n]", printed)
        self.assertEqual(json.loads(settings.read_text()), {"docsTrim": False})

    def test_check_leaves_the_running_endpoint_alone(self) -> None:
        with Endpoint() as endpoint:
            self.setup(endpoint.port, "--check")
            self.assertIsNone(endpoint.proc.poll())
            self.assertFalse(endpoint.status()["draining"])


OTHER: dict[str, Any] = CONFIG.get("otherSetting") or {}
# A settings file as a person keeps it: another key, a nested value, two-space indentation, a final newline.
KEPT = '{\n  "theme": "dark",\n  "nested": {"list": [1, 2], "text": "a,b}"}\n}\n'
# A preload for setup: writeFileSync into the folder CUT_WRITES_IN names writes half the text, then fails as a full
# disk would.
CUT_WRITES = """
import fs from "node:fs";
import { syncBuiltinESMExports } from "node:module";
import { dirname, resolve } from "node:path";
const folder = fs.realpathSync(process.env.CUT_WRITES_IN);
const write = fs.writeFileSync;
fs.writeFileSync = (path, data, options) => {
  if (typeof path === "string" && dirname(resolve(path)) === folder) {
    const text = String(data);
    write(path, text.slice(0, Math.floor(text.length / 2)), options);
    throw Object.assign(new Error("no space left on device"), { code: "ENOSPC" });
  }
  return write(path, data, options);
};
syncBuiltinESMExports();
"""


HANDOVER_LINE = re.compile(
    r"Starting the new version for the open Pi windows \(script/setup --start-endpoint, process (\d+)\)"
)
CLI_VARIABLE = f"{ENV_PREFIX}_{CONFIG['cli'].upper()}"
LATE_LINE = "The running endpoint starts the new version for the open Pi windows when its open turns end."
NEXT_REQUEST_LINE = "the next request after that starts the new version"
# The process id a stand-in endpoint reports: one no other endpoint in these tests has.
RECORDER_PID = 4_000_001
RECORDER_INSTANCE = "a" * 32


class HandOverTest(SetupFixture):
    """An update whose old endpoint is still finishing open turns when setup's wait ends. Real endpoint processes on
    private ports and state folders; a stand-in Pi process holds the endpoint; no Pi session. Each path of the rule:
    after an update, whenever windows held the old endpoint, an endpoint of the installed version ends up running with
    those holds, and only setup's update drain makes an endpoint start another."""

    def setUp(self) -> None:
        super().setUp()
        # Python runs the endpoint for real, noting the CLI it is given, and fails everything else, so no model list
        # or usage is read.
        self.cli_seen = self.home / "cli-seen"
        self.gates: dict[str, int] = {}
        script(
            self.home / "bin" / "python",
            '[ "$1" = --version ] && echo "Python 3.9.6" && exit 0\n'
            f'[ "$2" = serve ] && printf %s "${CLI_VARIABLE}" > "{self.cli_seen}"\n'
            f'case "$2" in setting-paths|serve) exec "{sys.executable}" -B "$@" ;; esac\nexit 1',
        )
        (self.home / "tmp").mkdir()
        self.env["TMPDIR"] = str(self.home / "tmp")
        self.state = self.home / "held-state"
        (self.state / "catalog").mkdir(parents=True)
        # A saved model list, so the start path asks the CLI for none.
        (self.state / "catalog" / f"{CONFIG['provider']}.json").write_text(
            json.dumps(
                {
                    "schema": f"{CONFIG['schemaPrefix']}.catalog.v1",
                    "provider": CONFIG["provider"],
                    "models": [{"id": "model-a", "name": "model-a", "contextWindow": 100000, "maxTokens": 1000}],
                }
            )
        )
        self.env[f"{ENV_PREFIX}_STATE_DIR"] = str(self.state)

    def old_endpoint(self) -> Endpoint:
        """The running endpoint, started with this test's home as a Pi window would start it, so what it starts at a
        handover uses the stand-ins and this test's folders."""
        names = ("PATH", "HOME", "TMPDIR", "XDG_STATE_HOME", "PI_CODING_AGENT_DIR", f"{ENV_PREFIX}_PYTHON")
        endpoint = Endpoint(state=self.state, env={name: self.env[name] for name in names})
        self.addCleanup(endpoint.stop)
        return endpoint

    @staticmethod
    def open_turn(endpoint: Endpoint) -> dict[str, Any]:
        """A turn that waits for Pi's tool result, so the endpoint has open work when it is asked to exit."""
        first = endpoint.messages([user('CMD:TOOL read {"path": "a"}')], tools=TOOLS, headers=bound("c1", 1))
        return dict(first.tool_uses[0])

    @staticmethod
    def end_turn(endpoint: Endpoint, call: dict[str, Any]) -> None:
        history: list[dict[str, Any]] = [
            user('CMD:TOOL read {"path": "a"}'),
            {"role": "assistant", "content": [{**call, "input": {"path": "a"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call["id"], "content": "B"}]},
        ]
        assert endpoint.messages(history, tools=TOOLS, headers=bound("c1", 2)).text == "GOT:B"

    def handed_over(self, endpoint: Endpoint) -> list[int]:
        """The start processes the old endpoint ran as it exited, each waited for until it has exited."""
        assert endpoint.proc.wait(20) == 0
        log = (endpoint.root / "endpoint.log").read_text()
        starters = [int(found) for found in HANDOVER_LINE.findall(log)]
        for pid in starters:
            self.assertTrue(
                endpoint.wait_for(lambda pid=pid: not pid_alive(pid), 60), f"start {pid} still runs:\n{log}"
            )
        return starters

    def answering(self, port: int) -> dict[str, Any] | None:
        """The status of what answers on `port`, or None when nothing listens. What answers is stopped once the test
        ends, and waited for."""
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            conn.request("GET", "/status")
            status: dict[str, Any] = json.loads(conn.getresponse().read())
        except ConnectionRefusedError:
            return None
        finally:
            conn.close()
        pid = int(status["pid"])

        def stop() -> None:
            for signal_number in (15, 9):
                if pid_alive(pid):
                    os.kill(pid, signal_number)
                deadline = time.monotonic() + 15
                while pid_alive(pid) and time.monotonic() < deadline:
                    time.sleep(0.05)
            self.assertFalse(pid_alive(pid), f"the endpoint {pid} did not exit")

        self.addCleanup(stop)
        return status

    def test_an_update_with_an_open_turn_starts_the_new_version_immediately_and_finishes_the_old_turn(self) -> None:
        window, process = pi_process(self)
        endpoint = self.old_endpoint()
        self.assertEqual(endpoint.post("/v1/hold", {"holders": [process]})[0], 200)
        call = self.open_turn(endpoint)
        done = self.setup(endpoint.port)
        out = done.stdout + done.stderr
        # Old endpoint is still alive on its private drain port finishing the open turn.
        self.assertIsNone(endpoint.proc.poll(), out)
        # New endpoint is ALREADY answering on the canonical port for the open window and new turns.
        status = self.answering(endpoint.port)
        self.assertIsNotNone(status, f"no replacement answers immediately during update:\n{out}")
        assert status is not None
        self.assertNotEqual(status["pid"], endpoint.proc.pid)
        self.assertEqual(status["holders"], [window.pid])
        self.assertFalse(status["draining"])
        # New endpoint serves requests immediately (e.g. saved model catalog) while the old endpoint drains.
        conn = http.client.HTTPConnection("127.0.0.1", endpoint.port, timeout=10)
        conn.request("GET", "/v1/models")
        models_resp = conn.getresponse()
        models_body = json.loads(models_resp.read())
        conn.close()
        self.assertEqual(models_resp.status, 200)
        self.assertTrue(models_body.get("models"))
        # Completing the old held turn through the canonical port finishes the old endpoint cleanly.
        self.end_turn(endpoint, call)
        self.assertEqual(endpoint.proc.wait(20), 0)

    def test_an_update_that_outlasts_setups_wait_starts_the_new_version_when_the_turns_end(self) -> None:
        # An endpoint marked update=True without releasing its port hands over when it exits.
        window, process = pi_process(self)
        endpoint = self.old_endpoint()
        self.assertEqual(endpoint.post("/v1/hold", {"holders": [process]})[0], 200)
        call = self.open_turn(endpoint)
        self.assertTrue(endpoint.post("/v1/drain", {"protocol": -1})[1]["draining"])
        self.assertTrue(endpoint.post("/v1/drain", {"protocol": -1, "update": True})[1]["update"])
        done = self.setup(endpoint.port)
        out = done.stdout + done.stderr
        self.assertIsNone(endpoint.proc.poll(), out)
        self.end_turn(endpoint, call)
        starters = self.handed_over(endpoint)
        status = self.answering(endpoint.port)
        self.assertIsNotNone(status, f"no endpoint answers once the old one finished its turns:\n{out}")
        assert status is not None
        self.assertEqual(len(starters), 1)
        self.assertNotEqual(status["pid"], endpoint.proc.pid)
        self.assertEqual(status["holders"], [window.pid])
        self.assertFalse(status["draining"])
        self.assertIn(LATE_LINE, out)
        # A fixture endpoint's start names a CLI inside its fixture folder, so the real CLI is never reached.
        self.assertEqual(self.cli_seen.read_text(), str(endpoint.root / "fixture" / "no-cli"))

    def test_a_second_update_while_the_first_waits_hands_over_once(self) -> None:
        window, process = pi_process(self)
        endpoint = self.old_endpoint()
        endpoint.post("/v1/hold", {"holders": [process]})
        call = self.open_turn(endpoint)
        # The first update's two requests, as setup sends them: the drain, then the mark once its wait has ended.
        self.assertTrue(endpoint.post("/v1/drain", {"protocol": -1})[1]["draining"])
        self.assertTrue(endpoint.post("/v1/drain", {"protocol": -1, "update": True})[1]["update"])
        setup_python = self.home / "bin" / "python-usage"
        self.python_reads_usage(setup_python)
        self.env[f"{ENV_PREFIX}_PYTHON"] = str(setup_python)
        done = self.setup_after_drain_polls(endpoint.port)
        out = done.stdout + done.stderr
        self.assertIn(LATE_LINE, out)
        self.assertEqual(done.returncode, 0, out)
        self.assertNotIn("no endpoint runs for the open Pi windows", out)
        self.end_turn(endpoint, call)
        starters = self.handed_over(endpoint)
        status = self.answering(endpoint.port)
        self.assertIsNotNone(status, f"no endpoint answers after two updates:\n{out}")
        assert status is not None
        self.assertEqual(len(starters), 1, "one handover however many updates asked for it")
        self.assertEqual(status["holders"], [window.pid])

    def test_a_drain_without_the_mark_starts_nothing(self) -> None:
        # The drain an extension sends when it meets an endpoint of another version, and the one uninstall sends.
        _window, process = pi_process(self)
        endpoint = self.old_endpoint()
        endpoint.post("/v1/hold", {"holders": [process]})
        call = self.open_turn(endpoint)
        status, answer = endpoint.post("/v1/drain", {"protocol": -1})
        self.assertEqual((status, answer["draining"], answer.get("update")), (200, True, False))
        self.end_turn(endpoint, call)
        starters = self.handed_over(endpoint)
        self.assertIsNone(self.answering(endpoint.port))
        self.assertEqual(starters, [])

    def test_an_uninstall_after_the_mark_starts_nothing(self) -> None:
        _window, process = pi_process(self)
        endpoint = self.old_endpoint()
        endpoint.post("/v1/hold", {"holders": [process]})
        call = self.open_turn(endpoint)
        self.assertTrue(endpoint.post("/v1/drain", {"protocol": -1, "update": True})[1]["update"])
        # The drain uninstall sends.
        self.assertFalse(endpoint.post("/v1/drain", {"protocol": -1, "update": False})[1]["update"])
        self.end_turn(endpoint, call)
        starters = self.handed_over(endpoint)
        self.assertIsNone(self.answering(endpoint.port))
        self.assertEqual(starters, [])

    def test_no_holds_left_when_the_turns_end_starts_nothing(self) -> None:
        window, process = pi_process(self)
        endpoint = self.old_endpoint()
        endpoint.post("/v1/hold", {"holders": [process]})
        call = self.open_turn(endpoint)
        self.assertTrue(endpoint.post("/v1/drain", {"protocol": -1, "update": True})[1]["update"])
        window.kill()
        window.wait(10)
        self.end_turn(endpoint, call)
        starters = self.handed_over(endpoint)
        self.assertIsNone(self.answering(endpoint.port))
        self.assertEqual(starters, [])

    def test_a_handover_that_cannot_start_the_new_version_is_logged_and_check_reports_it(self) -> None:
        _window, process = pi_process(self)
        # A Python that cannot run the endpoint, so the new version cannot start.
        script(self.home / "bin" / "python", '[ "$1" = --version ] && echo "Python 3.9.6" && exit 0\nexit 1')
        endpoint = self.old_endpoint()
        endpoint.post("/v1/hold", {"holders": [process]})
        self.assertTrue(endpoint.post("/v1/drain", {"protocol": -1, "update": True})[1]["update"])
        starters = self.handed_over(endpoint)
        log = (endpoint.root / "endpoint.log").read_text()
        self.assertEqual(len(starters), 1, log)
        self.assertIn(f"stop: {CONFIG['package']}'s endpoint did not start", log)
        self.assertIsNone(self.answering(endpoint.port))
        self.python_reads_usage()
        checked = self.setup(endpoint.port, "--check")
        self.assertIn(
            "missing: no endpoint runs for the open Pi windows that held it, so their delegated runs fail."
            f" Run '{ROOT}/script/setup' to start it. Its log is {self.state}/endpoint.log.",
            checked.stdout,
        )
        self.assertNotEqual(checked.returncode, 0)

    @staticmethod
    def _http_server(
        handler: type[BaseHTTPRequestHandler], port: int = 0, sock: socket.socket | None = None
    ) -> ThreadingHTTPServer:
        if sock is None:
            return ThreadingHTTPServer(("127.0.0.1", port), handler)
        server = ThreadingHTTPServer(("127.0.0.1", port), handler, bind_and_activate=False)
        server.socket.close()
        server.socket = sock
        server.server_address = sock.getsockname()
        server.server_activate()
        return server

    def reserved_port(self) -> tuple[int, socket.socket]:
        """A free port held by a bound, non-listening socket until a stand-in activates it.

        While held, another process cannot bind or claim this port, and nothing answers on it (Linux refuses
        connections; macOS lets them time out) so a starting endpoint sees nothing listening yet."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
        self.addCleanup(self.answering, port)
        self.addCleanup(sock.close)
        return port, sock

    def recorder(
        self,
        root: Path = ROOT,
        state_folder: Path | None = None,
        replaced: bool = False,
        ignores: int = 0,
        port: int = 0,
        *,
        sock: socket.socket | None = None,
        replacement: dict[str, Any] | None = None,
    ) -> tuple[int, list[Any]]:
        """An endpoint running from `root` on `state_folder` (this test's by default) that agrees to drain, never exits,
        ignores the mark and does not answer it. With `replaced`, another endpoint (another
        process id) answers on its port from its first drain on, with optional `replacement` status fields.
        Returns its port and the drain requests it received."""
        bodies: list[Any] = []
        state = str(state_folder or self.state)

        class Older(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                pid = RECORDER_PID + (1 if replaced and bodies else 0)
                instance = "b" * 32 if replaced and bodies else RECORDER_INSTANCE
                self.answer(
                    {
                        "package": CONFIG["package"],
                        "protocol": 2,
                        "state_dir": state,
                        "root": str(root),
                        "pid": pid,
                        "instance": instance,
                        **(replacement if replaced and bodies and replacement is not None else {}),
                    }
                )

            def do_POST(self) -> None:
                bodies.append(json.loads(self.rfile.read(int(self.headers["content-length"]))))
                # With `ignores`, the drain of that number (1 the first) answers that it named another endpoint.
                if len(bodies) == ignores:
                    self.answer({"ignored": True})
                else:
                    self.answer({"draining": True, "protocol": 2, "sessions": 1, "instance": RECORDER_INSTANCE})

            def answer(self, value: Any) -> None:
                body = json.dumps(value).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_: Any) -> None:
                pass

        server = self._http_server(Older, port=port, sock=sock)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return int(server.server_address[1]), bodies

    def test_an_endpoint_from_before_the_mark_gets_it_and_setup_promises_only_the_next_request(self) -> None:
        (self.state / "holders.json").write_text(json.dumps({"holders": ["1:1"]}))
        port, bodies = self.recorder()
        done = self.setup_after_drain_polls(port)
        self.assertIn(
            {"protocol": -1, "update": True},
            bodies,
            "setup marks the drain once its wait has ended",
        )
        self.assertIn(NEXT_REQUEST_LINE, done.stdout)
        self.assertNotIn(LATE_LINE, done.stdout)

    def test_an_endpoint_from_another_package_folder_gets_no_mark(self) -> None:
        # It would start its own folder's code, not the version setup just installed.
        (self.state / "holders.json").write_text(json.dumps({"holders": ["1:1"]}))
        port, bodies = self.recorder(root=self.home)
        done = self.setup_after_drain_polls(port)
        self.assertEqual(bodies, [{"protocol": -1, "release_port": True}])
        self.assertIn(NEXT_REQUEST_LINE, done.stdout)

    def test_an_endpoint_on_the_old_state_folder_gets_no_mark(self) -> None:
        # XDG_STATE_HOME now names another folder: the endpoint would start on the old one, which Pi no longer uses.
        legacy = Path(self.env["HOME"]) / ".local/state" / CONFIG["stateDir"]
        legacy.mkdir(parents=True)
        (legacy / "holders.json").write_text(json.dumps({"holders": ["1:1"]}))
        self.env.pop(f"{ENV_PREFIX}_STATE_DIR")
        self.env["XDG_STATE_HOME"] = str(self.home / "xdg")
        port, bodies = self.recorder(state_folder=legacy)
        done = self.setup_after_drain_polls(port)
        self.assertEqual(bodies, [{"protocol": -1, "release_port": True}])
        self.assertIn(NEXT_REQUEST_LINE, done.stdout)

    def test_a_mark_that_arrives_after_the_endpoint_decided_to_exit_still_starts_the_new_version(self) -> None:
        # The last turn ends between setup's last look and its marked request: the endpoint has decided to exit, still
        # holds the port, and answers the request.
        import provider_core  # noqa: PLC0415  # on sys.path through tests.core.test_holders

        _window, process = pi_process(self)
        provider = provider_core.Provider(self.state, self.home / "s", 600, [], fixture_mode=True)
        provider.hold(provider_core.owners_named([process]))
        provider.drain(-1)
        provider.decide_hand_over()
        self.assertFalse(provider.handover_due)
        provider.drain(-1, True)
        self.assertTrue(provider.handover_due)
        self.assertEqual(json.loads((self.state / "holders.json").read_text()), {"holders": [process]})

    def test_uninstall_takes_back_an_updates_mark(self) -> None:
        port, bodies = self.recorder()
        self.setup_after_drain_polls(port, "--uninstall")
        self.assertEqual(bodies, [{"protocol": -1, "update": False}])

    def test_a_handover_start_that_runs_after_an_uninstall_creates_nothing(self) -> None:
        # The reviewer's order: the old endpoint has closed its port, uninstall runs to success, then the start the old
        # endpoint ran at its handover begins.
        installed = self.home / "installed"
        installed.write_text("")
        script(
            self.home / "bin" / "pi",
            f'case "$1" in --version) echo 1.5.0 ;; list) if [ -f "{installed}" ]; then echo "  {ROOT}"; fi ;;'
            f' remove) rm -f "{installed}" ;; esac',
        )
        _window, process = pi_process(self)
        (self.state / "holders.json").write_text(json.dumps({"holders": [process]}))
        port = self.free_port()
        gone = self.setup(port, "--uninstall")
        self.assertEqual(gone.returncode, 0, gone.stdout + gone.stderr)
        self.assertFalse(self.state.exists())
        starter = subprocess.run(  # as Provider.hand_over runs it
            [str(ROOT / "script" / "setup"), "--start-endpoint"],
            env={**self.env, f"{ENV_PREFIX}_PORT": str(port), f"{ENV_PREFIX}_STATE_DIR": str(self.state)},
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        status = self.answering(port)
        self.assertIsNone(status, starter.stdout + starter.stderr)
        self.assertFalse(self.state.exists(), "the start created the state folder again")
        self.assertNotEqual(starter.returncode, 0)
        self.assertIn(f"stop: {CONFIG['package']} is not installed in Pi", starter.stderr)

    def test_a_marked_drain_goes_only_to_the_endpoint_setup_waited_for(self) -> None:
        # The endpoint setup asked exits during the wait, and another takes the port: setup reads the endpoint again
        # before the mark, finds another process, and takes the path for an endpoint that exited in time.
        (self.state / "holders.json").write_text(json.dumps({"holders": ["1:1"]}))
        port, bodies = self.recorder(replaced=True)
        done = self.setup(port)
        self.assertEqual(bodies[0], {"protocol": -1, "release_port": True})
        self.assertNotIn(True, [body.get("update") for body in bodies], done.stdout)
        self.assertIn("stop: the endpoint did not confirm the request or changed during setup", done.stdout)

    def test_an_update_accepts_only_a_matching_replacement_after_the_old_endpoint_confirms_drain(self) -> None:
        import provider_core  # noqa: PLC0415  # on sys.path through tests.core.test_holders

        self.python_reads_usage()
        self.env[f"{ENV_PREFIX}_EXIT_IDLE"] = "600"
        ready = {"code": provider_core.code_digest(), "exit_idle_seconds": 600, "draining": False, "service": False}
        cases: tuple[tuple[dict[str, Any], int, bool], ...] = (
            ({}, 0, True),
            ({"code": "other"}, 0, False),
            ({"draining": True}, 0, False),
            ({"root": str(self.home)}, 0, False),
            ({"service": True, "exit_idle_seconds": 0}, 0, False),
            ({}, 1, False),
        )
        for changed, ignores, accepted in cases:
            with self.subTest(changed=changed, ignores=ignores):
                port, bodies = self.recorder(replaced=True, ignores=ignores, replacement={**ready, **changed})
                done = self.setup(port)
                output = done.stdout + done.stderr
                self.assertEqual(bodies, [{"protocol": -1, "release_port": True}], output)
                if accepted:
                    self.assertEqual(done.returncode, 0, output)
                    self.assertIn("Done. Start Pi", output)
                else:
                    self.assertNotEqual(done.returncode, 0, output)
                    self.assertIn("did not confirm the request", output)

    def test_an_unconfirmed_handover_mark_stops_setup_unless_nothing_listens(self) -> None:
        # The first drain is confirmed, but the marked drain loses its reply. Even a status from the same instance
        # cannot confirm that the mark was taken. Speed up only setup's 200 ms wait, not its request timeouts.
        self.python_reads_usage()
        preload = self.home / "mark-replies.mjs"
        calls = self.home / "mark-calls"
        preload.write_text(
            'import fs from "node:fs";\n'
            f"import {{ local }} from {json.dumps(str(ROOT / 'extensions/local-request.ts'))};\n"
            + FAST_DRAIN_POLLS
            + "let drained = false, marked = false;\n"
            "const refused = () => { const e = new Error('refused'); e.cause = {code: 'ECONNREFUSED'}; throw e; };\n"
            "const reset = () => { const e = new Error('reset'); e.cause = {code: 'ECONNRESET'}; throw e; };\n"
            "const reply = value => new Response(JSON.stringify(value), {status: 200});\n"
            "local.fetch = async (url, options) => {\n"
            "  if (String(url).endsWith('/status')) {\n"
            "    const mode = marked ? process.env.AFTER_MARK : drained ? process.env.DURING_WAIT : 'same';\n"
            "    if (marked) fs.appendFileSync(process.env.MARK_CALLS, 'status-after\\n');\n"
            "    if (mode === 'gone') return refused();\n"
            "    if (mode === 'reset') return reset();\n"
            "    if (mode === 'invalid') return new Response('not JSON', {status: 200});\n"
            "    return reply(JSON.parse(process.env.MARK_STATUS));\n"
            "  }\n"
            "  if (options?.method === 'POST' && String(url).endsWith('/v1/drain')) {\n"
            "    const body = JSON.parse(options.body);\n"
            "    if (!body.update) { drained = true; "
            "return reply({instance: process.env.MARK_INSTANCE, draining: true}); }\n"
            "    marked = true; fs.appendFileSync(process.env.MARK_CALLS, String(url) + '\\n');\n"
            "    if (process.env.MARK_FAILURE === 'refused') return refused();\n"
            "    if (process.env.MARK_FAILURE === 'reset') return reset();\n"
            "    if (process.env.MARK_FAILURE === 'timeout') throw new DOMException('timed out', 'TimeoutError');\n"
            "    return new Response('not JSON', {status: 200});\n"
            "  }\n"
            "  throw new Error('unexpected request: ' + url);\n"
            "};\n"
        )
        status = {
            "package": CONFIG["package"],
            "protocol": 2,
            "state_dir": str(self.state.resolve()),
            "root": str(ROOT.resolve()),
            "pid": os.getpid(),
            "instance": RECORDER_INSTANCE,
        }
        self.env.update(
            {
                "NODE_OPTIONS": f"--import={preload.as_uri()}",
                "MARK_STATUS": json.dumps(status),
                "MARK_INSTANCE": RECORDER_INSTANCE,
                "MARK_CALLS": str(calls),
            }
        )
        cases = (
            ("invalid", "same", "same", False),
            ("reset", "same", "same", False),
            ("timeout", "invalid", "invalid", False),
            ("reset", "reset", "reset", False),
            ("reset", "invalid", "gone", True),
            ("refused", "same", "same", True),
        )
        for failure, during, after, exited in cases:
            with self.subTest(failure=failure, during=during, after=after):
                calls.unlink(missing_ok=True)
                self.env.update({"MARK_FAILURE": failure, "DURING_WAIT": during, "AFTER_MARK": after})
                done = self.setup(self.free_port())
                output = done.stdout + done.stderr
                self.assertIn(f"/_pi/instance/{RECORDER_INSTANCE}/v1/drain", calls.read_text(), output)
                if exited:
                    self.assertEqual(done.returncode, 0, output)
                    self.assertIn("Stopped the running endpoint", output)
                else:
                    self.assertNotEqual(done.returncode, 0, output)
                    self.assertIn("did not confirm the request", output)
                    self.assertNotIn("exits when its open turns end", output)

    def test_an_update_stops_when_a_drain_is_answered_as_meant_for_another_endpoint(self) -> None:
        # The endpoint setup asked has gone between its read and either drain: the one now on the port says so.
        for ignores in (1, 2):  # the first drain, then the marked one
            with self.subTest(ignores=ignores):
                (self.state / "holders.json").write_text(json.dumps({"holders": ["1:1"]}))
                port, bodies = self.recorder(ignores=ignores)
                done = self.setup_after_drain_polls(port)
                self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertIn("stop: the endpoint did not confirm the request or changed during setup", done.stdout)
                self.assertNotIn(NEXT_REQUEST_LINE, done.stdout)
                self.assertEqual(len([body for body in bodies if body.get("update") is True]), ignores - 1)

    # ── One lock between a start and an uninstall ──────────────────────────────────────────────────────────────
    # A start (script/setup --start-endpoint, and an update's start for the open windows) takes the lock before it
    # checks that the package is installed and keeps it until its endpoint answers; uninstall takes it before its first
    # change and keeps it to its last. Each test below is one interleaving.

    def lock_fixture(self) -> Path:
        """Pi lists the package while the file `installed` exists and removes that file at `pi remove`. Each stand-in
        step can pause at a gate (pause_at): the first program that reaches it creates `<gate>.reached` and waits there
        until the test opens it (open_gate)."""
        installed = self.home / "installed"
        installed.write_text("")
        # A setup this test stops leaves its lock; a later one would take it as free, but it is removed here.
        self.addCleanup(shutil.rmtree, self.lock_path(), True)
        # An endpoint a start brings up names a CLI that does not exist, so nothing reaches the real CLI.
        self.env[CLI_VARIABLE] = str(self.home / "no-cli")
        gate = (
            f'gate() {{ if mv "{self.home}/gate-$1" "{self.home}/gate-$1.taken" 2>/dev/null; then'
            f' touch "{self.home}/gate-$1.reached"; IFS= read -r _ < "{self.home}/gate-$1.taken"; fi; }}\n'
        )
        script(
            self.home / "bin" / "pi",
            gate + f'case "$1" in --version) echo 1.5.0 ;; list) gate list; if [ -f "{installed}" ]; then'
            f' echo "  {ROOT}"; fi ;; remove) gate remove; rm -f "{installed}" ;; esac',
        )
        script(
            self.home / "bin" / "python",
            gate + '[ "$1" = --version ] && echo "Python 3.9.6" && exit 0\n'
            '[ "$2" = models ] && gate models && exit 1\n'
            f'[ "$2" = serve ] && echo $$ > "{self.home}/serve.pid" && gate serve\n'
            f'case "$2" in setting-paths|serve) exec "{sys.executable}" -B "$@" ;; esac\nexit 1',
        )
        return installed

    def cli_stand_in(self) -> None:
        """The CLI is this test's stand-in, which only answers --version, so an install's prerequisites pass."""
        self.env[CLI_VARIABLE] = str(self.home / "bin" / CONFIG["cli"])

    def lock_path(self) -> Path:
        """The lock setup takes for this test's state folder."""
        return Path(f"{os.path.realpath(self.state)}.lock")

    def pause_at(self, gate: str) -> None:
        path = self.home / f"gate-{gate}"
        os.mkfifo(path)
        self.gates[gate] = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        self.addCleanup(os.close, self.gates[gate])
        self.addCleanup(self.open_gate, gate)

    def private_port(self) -> int:
        """A free port, and whatever answers on it once the test ends is stopped."""
        port = self.free_port()
        self.addCleanup(self.answering, port)
        return port

    def reached(self, gate: str) -> None:
        deadline = time.monotonic() + 30
        while not (self.home / f"gate-{gate}.reached").exists():
            self.assertLess(time.monotonic(), deadline, f"nothing reached the gate {gate}")
            time.sleep(0.05)

    def open_gate(self, gate: str) -> None:
        """Release the gate, including when its program has not opened the FIFO yet."""
        if gate in self.gates:
            os.write(self.gates[gate], b"\n")

    def in_background(self, port: int, *args: str) -> subprocess.Popen[str]:
        proc = subprocess.Popen(
            ["node", str(ROOT / "script" / "setup.mjs"), *args],
            env={**self.env, f"{ENV_PREFIX}_PORT": str(port)},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.addCleanup(proc.communicate, timeout=60)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        return proc

    @staticmethod
    def finished(proc: subprocess.Popen[str], expected: int) -> tuple[int, int, str]:
        """The exit code of a program run in the background, the code expected, and what it printed."""
        out, _ = proc.communicate(timeout=60)
        return proc.returncode, expected, out

    def state_files(self) -> list[str]:
        return (
            sorted(str(path.relative_to(self.state)) for path in self.state.rglob("*")) if self.state.exists() else []
        )

    def assert_start_refused_by_uninstall(self, port: int) -> None:
        before = self.state_files()
        started = self.setup(port, "--start-endpoint")
        self.assertNotEqual(started.returncode, 0, started.stdout + started.stderr)
        self.assertIn(f"stop: an uninstall of {CONFIG['package']} is running", started.stderr)
        self.assertEqual(self.state_files(), before, "the refused start wrote into the state folder")

    def test_a_start_during_uninstall_before_its_first_change_starts_nothing(self) -> None:
        self.lock_fixture()
        port = self.private_port()
        self.pause_at("list")
        uninstall = self.in_background(port, "--uninstall")
        self.reached("list")
        self.assert_start_refused_by_uninstall(port)
        self.assertIsNone(self.answering(port))
        self.open_gate("list")
        self.assertEqual(*self.finished(uninstall, 0))
        self.assertFalse(self.state.exists())

    def test_a_start_while_uninstall_removes_the_package_starts_nothing(self) -> None:
        self.lock_fixture()
        port = self.private_port()
        self.pause_at("remove")
        uninstall = self.in_background(port, "--uninstall")
        self.reached("remove")
        self.assert_start_refused_by_uninstall(port)
        self.assertIsNone(self.answering(port))
        self.open_gate("remove")
        self.assertEqual(*self.finished(uninstall, 0))
        self.assertFalse(self.state.exists())

    def test_a_start_while_uninstall_waits_for_the_endpoint_to_exit_starts_nothing(self) -> None:
        self.lock_fixture()
        endpoint = self.old_endpoint()
        call = self.open_turn(endpoint)
        uninstall = self.in_background(endpoint.port, "--uninstall")
        log = endpoint.root / "endpoint.log"
        self.assertTrue(
            endpoint.wait_for(lambda: (self.answering(endpoint.port) or {}).get("draining") is True, 30),
            log.read_text(),
        )
        self.assert_start_refused_by_uninstall(endpoint.port)
        self.assertEqual(self.answering(endpoint.port)["pid"], endpoint.proc.pid)  # type: ignore[index]
        self.assertEqual(*self.finished(uninstall, 1))
        self.end_turn(endpoint, call)

    def test_an_uninstall_while_a_start_waits_for_its_endpoint_changes_nothing(self) -> None:
        # The reviewer's case: the start has found the package installed and is still refreshing the model list.
        installed = self.lock_fixture()
        (self.state / "catalog" / f"{CONFIG['provider']}.json").unlink()
        port = self.private_port()
        self.pause_at("models")
        start = self.in_background(port, "--start-endpoint")
        self.reached("models")
        before = self.state_files()
        gone = self.setup(port, "--uninstall")
        self.assertNotEqual(gone.returncode, 0, gone.stdout)
        self.assertIn(
            f"not done: {CONFIG['package']}'s endpoint is starting (process {start.pid}), so uninstall changed"
            " nothing. Run uninstall again once it has started.",
            gone.stdout,
        )
        self.assertTrue(installed.exists(), "uninstall removed the package from Pi")
        self.assertEqual(self.state_files(), before)
        self.open_gate("models")
        code, _, out = self.finished(start, 0)
        self.assertEqual(code, 0, out)
        status = self.answering(port)
        self.assertIsNotNone(status, out)
        # Once the endpoint answers, the start has let go of the lock, and uninstall runs.
        again = self.setup(port, "--uninstall")
        self.assertEqual(again.returncode, 0, again.stdout)
        self.assertFalse(self.state.exists())

    # ── The paths out of a start, each taken while the start's own process is still starting ─────────────────────
    # The rule: when a start returns, by any path, the only process it started that may still run is the endpoint it
    # returns. (a) the wait ends: test_a_start_that_gives_up_leaves_no_process_that_starts_after_an_uninstall;
    # (b) a step fails; (c) another matching endpoint answers and is returned; (d) its own process answers and is
    # returned; (e) another endpoint answers first and a later step fails:
    # test_a_start_that_fails_after_another_endpoint_answered_ends_its_own_process.

    def other_program(self, port: int, status: dict[str, Any], sock: socket.socket | None = None) -> None:
        """A program on `port` that answers /status with `status`, and a drain by agreeing, with no open session, and
        then closing its port, as an endpoint that exits does. It is stopped once the test ends."""

        class Other(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.answer(status)

            def do_POST(self) -> None:
                self.rfile.read(int(self.headers["content-length"]))
                self.answer({"draining": True, "protocol": 2, "sessions": 0, "instance": status.get("instance")})
                threading.Thread(target=close, daemon=True).start()

            def answer(self, value: Any) -> None:
                body = json.dumps(value).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_: Any) -> None:
                pass

        def close() -> None:
            server.shutdown()
            server.server_close()

        server = self._http_server(Other, port=port, sock=sock)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def start_still_starting(self, *, reserve: bool = False) -> tuple[int, subprocess.Popen[str], socket.socket | None]:
        """A start whose own endpoint process waits before it serves, under way in the background."""
        self.lock_fixture()
        if reserve:
            port, sock = self.reserved_port()
        else:
            port, sock = self.private_port(), None
        self.pause_at("serve")
        start = self.in_background(port, "--start-endpoint")
        self.reached("serve")
        return port, start, sock

    def own_process_gone(self) -> None:
        serving = int((self.home / "serve.pid").read_text())
        self.assertFalse(pid_alive(serving), "the start left a process of its own running besides its endpoint")

    def test_reserved_port_blocks_a_second_bind_and_stays_silent_until_activated(self) -> None:
        port, start, sock = self.start_still_starting(reserve=True)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as second:
            with self.assertRaises(OSError) as raised:
                second.bind(("127.0.0.1", port))
            self.assertEqual(raised.exception.errno, errno.EADDRINUSE)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
            client.settimeout(0.2)
            with self.assertRaises((ConnectionRefusedError, TimeoutError, socket.timeout)):
                client.connect(("127.0.0.1", port))
        self.other_program(port, {"name": "reserved stand-in"}, sock=sock)
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            connection.request("GET", "/status")
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.read()), {"name": "reserved stand-in"})
        finally:
            connection.close()
        code, _, out = self.finished(start, 1)
        self.assertEqual(code, 1, out)
        self.own_process_gone()

    def test_b_a_start_that_fails_while_its_process_starts_ends_it(self) -> None:
        port, start, sock = self.start_still_starting(reserve=True)
        self.other_program(port, {"name": "another program"}, sock=sock)
        code, _, out = self.finished(start, 1)
        self.assertEqual(code, 1, out)
        self.assertIn("is in use by a program that is not", out)
        self.own_process_gone()

    def test_c_a_start_that_returns_another_matching_endpoint_ends_its_own_process(self) -> None:
        import provider_core  # noqa: PLC0415  # on sys.path through tests.core.test_holders

        port, start, sock = self.start_still_starting(reserve=True)
        self.other_program(
            port,
            {
                "package": CONFIG["package"],
                "protocol": 2,
                "pid": RECORDER_PID,
                "instance": RECORDER_INSTANCE,
                "state_dir": os.path.realpath(self.state),
                "root": os.path.realpath(ROOT),
                "code": provider_core.code_digest(),
                "draining": False,
                "sessions": [],
            },
            sock=sock,
        )
        code, _, out = self.finished(start, 0)
        self.assertEqual(code, 0, out)
        self.assertIn(f"(process {RECORDER_PID})", out)
        self.own_process_gone()
        gone = self.setup(port, "--uninstall")
        self.assertEqual(gone.returncode, 0, gone.stdout)
        self.open_gate("serve")
        self.assertIsNone(self.answering(port))
        self.assertFalse(self.state.exists())

    def test_a_gate_released_before_its_reader_opens_stays_open(self) -> None:
        self.lock_fixture()
        port = self.private_port()
        self.pause_at("serve")
        self.open_gate("serve")
        start = self.in_background(port, "--start-endpoint")
        self.reached("serve")
        code, _, out = self.finished(start, 0)
        self.assertEqual(code, 0, out)
        self.assertIsNotNone(self.answering(port))

    def test_d_a_start_that_returns_its_own_process_keeps_it_running(self) -> None:
        port, start, _ = self.start_still_starting()
        self.open_gate("serve")
        code, _, out = self.finished(start, 0)
        self.assertEqual(code, 0, out)
        serving = int((self.home / "serve.pid").read_text())
        status = self.answering(port)
        assert status is not None
        self.assertEqual(status["pid"], serving)
        self.assertTrue(pid_alive(serving))

    def test_a_start_that_gives_up_leaves_no_process_that_starts_after_an_uninstall(self) -> None:
        # The reviewer's order: the endpoint's Python is slow to start serving, the start's wait ends, uninstall runs
        # to success, and then the Python would go on to serve.
        self.lock_fixture()
        port = self.private_port()
        self.pause_at("serve")
        started = self.setup(port, "--start-endpoint")
        self.assertNotEqual(started.returncode, 0, started.stdout + started.stderr)
        self.assertIn("did not start within 15 s", started.stderr)
        serving = int((self.home / "serve.pid").read_text())
        self.assertFalse(pid_alive(serving), "the start that gave up left its endpoint process running")
        gone = self.setup(port, "--uninstall")
        self.assertEqual(gone.returncode, 0, gone.stdout)
        self.open_gate("serve")
        self.assertIsNone(self.answering(port))
        self.assertFalse(self.state.exists())
        self.assertFalse(self.lock_path().exists())

    def test_a_lock_folder_that_holds_something_else_stops_the_start_and_uninstall(self) -> None:
        self.lock_fixture()
        lock = self.lock_path()
        lock.mkdir()
        (lock / "note.txt").write_text("not an owner")
        for args in (["--start-endpoint"], ["--uninstall"]):
            done = subprocess.run(
                ["node", str(ROOT / "script" / "setup.mjs"), *args],
                env={**self.env, f"{ENV_PREFIX}_PORT": str(self.private_port())},
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertIn("could not take its lock beside", done.stdout + done.stderr)
        self.assertTrue(self.state.exists())

    def test_an_updates_start_for_the_windows_starts_nothing_once_the_package_is_uninstalled(self) -> None:
        # Pi lists the package at setup's first look and no more after it, as when an uninstall ran in between.
        installed = self.lock_fixture()
        self.cli_stand_in()
        script(
            self.home / "bin" / "pi",
            f'case "$1" in --version) echo 1.5.0 ;; list) if [ -f "{installed}" ]; then echo "  {ROOT}";'
            f' rm -f "{installed}"; fi ;; esac',
        )
        _window, process = pi_process(self)
        (self.state / "holders.json").write_text(json.dumps({"holders": [process]}))
        before = self.state_files()
        port = self.private_port()
        done = self.setup(port)
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn(
            "stop: setup could not start the new version for the open Pi windows:"
            f" {CONFIG['package']} is not installed in Pi. Run script/setup again.",
            done.stdout,
        )
        self.assertIsNone(self.answering(port))
        self.assertEqual(self.state_files(), before)
        self.assertFalse(self.lock_path().exists())

    def test_an_updates_start_for_the_windows_starts_nothing_while_an_uninstall_holds_the_lock(self) -> None:
        self.lock_fixture()
        self.cli_stand_in()
        _window, process = pi_process(self)
        (self.state / "holders.json").write_text(json.dumps({"holders": [process]}))
        uninstalling, uninstall_process = pi_process(self)
        pid, start = uninstall_process.split(":")
        lock = self.lock_path()
        lock.mkdir()
        (lock / "owner.json").write_text(json.dumps({"pid": int(pid), "start": int(start), "kind": "uninstall"}))
        before = self.state_files()
        port = self.private_port()
        done = self.setup(port)
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn(
            "stop: setup could not start the new version for the open Pi windows: an uninstall of"
            f" {CONFIG['package']} is running (process {pid}), so no endpoint starts. Run script/setup again.",
            done.stdout,
        )
        self.assertIsNone(self.answering(port))
        self.assertEqual(self.state_files(), before)
        self.assertTrue((lock / "owner.json").exists(), "the start took the uninstall's lock")
        self.assertIsNone(uninstalling.poll())

    def test_a_start_that_fails_after_another_endpoint_answered_ends_its_own_process(self) -> None:
        # The start's own Python is slow to serve; meanwhile an older endpoint on the same state folder takes the
        # port and is finishing its sessions. The process the start spawned must not outlive the failed start.
        port, start, sock = self.start_still_starting(reserve=True)
        self.recorder(port=port, sock=sock)
        code, _, out = self.finished(start, 1)
        self.assertEqual(code, 1, out)
        self.assertIn("finishes open turns", out)
        serving = int((self.home / "serve.pid").read_text())
        self.assertFalse(pid_alive(serving), "the start that failed left its endpoint process running")

    def test_uninstall_takes_the_lock_of_the_old_state_folder_too(self) -> None:
        # XDG_STATE_HOME now names another folder, and a start on the old folder holds that folder's lock.
        installed = self.lock_fixture()
        window, process = pi_process(self)
        pid, start = process.split(":")
        legacy = Path(self.env["HOME"]) / ".local/state" / CONFIG["stateDir"]
        legacy.mkdir(parents=True)
        lock = Path(f"{os.path.realpath(legacy)}.lock")
        lock.mkdir()
        self.addCleanup(shutil.rmtree, lock, True)
        (lock / "start.json").write_text(json.dumps({"pid": int(pid), "start": int(start), "kind": "start"}))
        self.env.pop(f"{ENV_PREFIX}_STATE_DIR")
        self.env["XDG_STATE_HOME"] = str(self.home / "xdg")
        gone = self.setup(self.private_port(), "--uninstall")
        self.assertIn(f"endpoint is starting (process {pid}), so uninstall changed nothing.", gone.stdout)
        self.assertNotEqual(gone.returncode, 0)
        self.assertTrue(installed.exists() and legacy.exists())
        self.assertFalse(Path(f"{self.home}/xdg/{CONFIG['stateDir']}.lock").exists(), "uninstall kept the other lock")
        self.assertIsNone(window.poll())

    def test_a_lock_whose_holder_is_gone_is_free(self) -> None:
        self.lock_fixture()
        port = self.private_port()
        window, process = pi_process(self)
        pid, start = process.split(":")
        lock = self.lock_path()
        for owner in (
            {"pid": 4_000_002, "start": int(time.time()), "kind": "start"},  # no such process
            {"pid": int(pid), "start": int(start) - 600, "kind": "start"},  # its process id now names another process
        ):
            lock.mkdir(parents=True)
            (lock / "left.json").write_text(json.dumps(owner))
            started = self.setup(port, "--start-endpoint")
            self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
            self.assertFalse(lock.exists(), "the start left the lock")
            lock.mkdir()
            (lock / "left.json").write_text(json.dumps({**owner, "kind": "uninstall"}))
            gone = self.setup(port, "--uninstall")
            self.assertEqual(gone.returncode, 0, gone.stdout)
            self.assertFalse(lock.exists(), "uninstall left the lock")
            self.assertIsNone(self.answering(port))
            (self.home / "installed").write_text("")
            (self.state / "catalog").mkdir(parents=True)
            (self.state / "catalog" / f"{CONFIG['provider']}.json").write_text("{}")
        self.assertIsNone(window.poll())

    @needs_launchd
    def test_a_lock_released_while_setup_finds_it_full_is_taken_again(self) -> None:
        """Setup removes a lock whose holder is gone; another process puts its owner file in first, so the folder is
        not empty, then lets go and removes the folder before setup reads it again. Setup takes the lock."""
        lock = self.lock_path()
        lock.mkdir(parents=True)
        (lock / "left.json").write_text(json.dumps({"pid": 4_000_002, "start": int(time.time()), "kind": "start"}))
        # The race, at the moment it happens: the first removal of the lock folder finds it full, and by the time setup
        # reads it again the other process has removed it.
        race = self.home / "race.mjs"
        race.write_text(
            'import fs from "node:fs";\n'
            'import { syncBuiltinESMExports } from "node:module";\n'
            "const rmdirSync = fs.rmdirSync;\n"
            "let raced = false;\n"
            "fs.rmdirSync = (path, ...rest) => {\n"
            f"  if (!raced && String(path) === {json.dumps(str(lock))}) {{\n"
            "    raced = true;\n"
            "    fs.rmSync(path, { recursive: true, force: true });\n"
            '    throw Object.assign(new Error("ENOTEMPTY: directory not empty"), { code: "ENOTEMPTY" });\n'
            "  }\n"
            "  return rmdirSync(path, ...rest);\n"
            "};\n"
            "syncBuiltinESMExports();\n"
        )
        self.env["NODE_OPTIONS"] = f"--import={race.as_uri()}"
        done = self.setup(self.free_port(), "--revert-service")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("Background service: removed.", done.stdout)
        self.assertFalse(lock.exists(), "setup let go of the lock")

    def test_check_names_no_window_whose_process_id_another_process_now_has(self) -> None:
        window, process = pi_process(self)
        pid, start = process.split(":")
        (self.state / "holders.json").write_text(json.dumps({"holders": [f"{pid}:{int(start) - 600}"]}))
        self.python_reads_usage()
        checked = self.setup(self.free_port(), "--check")
        self.assertNotIn("no endpoint runs", checked.stdout)
        (self.state / "holders.json").write_text(json.dumps({"holders": [process]}))
        checked = self.setup(self.free_port(), "--check")
        self.assertIn("no endpoint runs for the open Pi windows", checked.stdout)
        self.assertIsNone(window.poll())


@unittest.skipUnless(sys.platform == "darwin" and bool(OTHER), "requires a CLI setting managed by macOS setup")
class SetupSettingsIsolationTest(unittest.TestCase):
    def test_cli_settings_stay_inside_the_fixture_home(self) -> None:
        outside = temp_folder(self, "bs-")
        overrides = {
            f"{ENV_PREFIX}_{key}": str(outside / key / "settings.json")
            for key in CONFIG.get("endpointPathSettings", [])
        }
        fixture = SetupFixture()
        self.addCleanup(fixture.doCleanups)
        with patch.dict(os.environ, overrides):
            fixture.setUp()
            paths = fixture.setting_paths()

        settings = Path(paths["file"])
        for path in [settings, *map(Path, paths["inherit"])]:
            self.assertTrue(path.is_relative_to(fixture.home), str(path))
        self.assertTrue(settings.is_file())
        fixture.doCleanups()
        self.assertFalse(settings.exists())
        self.assertEqual(list(outside.iterdir()), [])


class OtherSettingTest(SetupFixture):
    """The one question setup may ask: turning on a setting in the CLI's own settings file (bridge.json
    `otherSetting`). Every file lives in the test's own home; whole files are compared, byte for byte."""

    def setUp(self) -> None:
        super().setUp()
        if not OTHER:
            return
        paths = self.setting_paths()
        self.other = Path(paths["file"])
        self.other.unlink()
        self.inherited = Path(paths["inherit"][0])
        self.settings = Path(self.env["PI_CODING_AGENT_DIR"]) / f"{CONFIG['package']}.json"
        self.key = OTHER["key"]

    def answer(self, value: bool) -> str:
        answers = self.home / "answers.json"
        answers.write_text(json.dumps({OTHER["answer"]: value}))
        return str(answers)

    def test_a_package_without_another_programs_setting_asks_nothing_and_has_no_restore_option(self) -> None:
        if OTHER:
            self.skipTest("this package offers another program's setting")
        code, printed = self.setup_in_terminal(self.free_port())
        self.assertIsNotNone(code, printed)
        self.assertNotIn("[y/N]", printed)
        self.assertNotIn("changedSetting", self.settings_text())

    def settings_text(self) -> str:
        path = Path(self.env["PI_CODING_AGENT_DIR"]) / f"{CONFIG['package']}.json"
        return path.read_text() if path.exists() else ""

    def test_yes_sets_only_the_key_and_the_restore_option_puts_the_file_back_byte_for_byte(self) -> None:
        if not OTHER:
            self.skipTest("this package offers no other program's setting")
        self.other.write_text(KEPT)
        code, printed = self.setup_in_terminal(self.free_port(), typed="y\n")
        self.assertIsNotNone(code, printed)
        self.assertIn(str(self.other), printed.split("[y/N]")[0], "the question names the file")
        before = printed.split("[y/N]")[0]
        self.assertIn("Setup has one question.", before, "setup says how many questions follow")
        self.assertIn(f"script/setup {OTHER['restoreFlag']}", before, "and how to change the answer later")
        self.assertIn(f"changes {OTHER['app']}'s own settings file", printed)
        self.assertIn(OTHER["restoreFlag"], printed)
        self.assertEqual(self.other.read_text(), KEPT.replace('{\n  "theme"', f'{{\n  "{self.key}": true,\n  "theme"'))
        done = self.setup(self.free_port(), OTHER["restoreFlag"])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.other.read_bytes(), KEPT.encode())
        self.assertNotIn("changedSetting", self.settings_text())

    def test_enter_answers_no_and_changes_nothing(self) -> None:
        if not OTHER:
            self.skipTest("this package offers no other program's setting")
        self.other.write_text(KEPT)
        code, printed = self.setup_in_terminal(self.free_port(), typed="\n")
        self.assertIsNotNone(code, printed)
        self.assertIn("Left", printed)
        self.assertEqual(self.other.read_bytes(), KEPT.encode())

    def test_without_a_terminal_or_an_answer_setup_changes_nothing_says_how_and_succeeds(self) -> None:
        if not OTHER:
            self.skipTest("this package offers no other program's setting")
        self.other.write_text(KEPT)
        self.python_reads_usage()
        done = self.setup(self.free_port())
        self.assertIn(f'"{self.key}": true', done.stdout)
        self.assertEqual(self.other.read_bytes(), KEPT.encode())
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("Done.", done.stdout)

    def test_an_answer_creates_a_missing_file_and_uninstall_removes_it_again(self) -> None:
        if not OTHER:
            self.skipTest("this package offers no other program's setting")
        self.setup(self.free_port(), "--answers", self.answer(True))
        self.assertEqual(json.loads(self.other.read_text()), {self.key: True})
        done = self.setup(self.free_port(), "--uninstall")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertFalse(self.other.exists())

    def test_a_false_value_comes_back_exactly_after_uninstall_with_kept_settings(self) -> None:
        if not OTHER:
            self.skipTest("this package offers no other program's setting")
        before = f'{{"theme":"dark","{self.key}":false}}'
        self.other.write_text(before)
        self.setup(self.free_port(), "--answers", self.answer(True))
        self.assertEqual(self.other.read_text(), f'{{"theme":"dark","{self.key}":true}}')
        self.setup(self.free_port(), "--uninstall", "--keep-settings")
        self.assertEqual(self.other.read_text(), before)

    def test_restore_keeps_what_the_person_changed_since_and_takes_out_only_the_key(self) -> None:
        if not OTHER:
            self.skipTest("this package offers no other program's setting")
        self.other.write_text(KEPT)
        self.setup(self.free_port(), "--answers", self.answer(True))
        self.other.write_text(self.other.read_text().replace('"dark"', '"light"'))
        self.setup(self.free_port(), OTHER["restoreFlag"])
        self.assertEqual(self.other.read_text(), KEPT.replace('"dark"', '"light"'))

    def test_restore_leaves_a_value_the_person_set_since(self) -> None:
        if not OTHER:
            self.skipTest("this package offers no other program's setting")
        self.other.write_text(KEPT)
        self.setup(self.free_port(), "--answers", self.answer(True))
        changed = self.other.read_text().replace(f'"{self.key}": true', f'"{self.key}": false')
        self.other.write_text(changed)
        done = self.setup(self.free_port(), OTHER["restoreFlag"])
        self.assertIn("Left", done.stdout)
        self.assertEqual(self.other.read_text(), changed)

    def test_a_setting_already_on_or_inherited_is_named_and_not_asked_about(self) -> None:
        if not OTHER:
            self.skipTest("this package offers no other program's setting")
        self.other.write_text(f'{{"{self.key}": true}}')
        code, printed = self.setup_in_terminal(self.free_port())
        self.assertIsNotNone(code, printed)
        self.assertNotIn("[y/N]", printed)
        self.other.write_text(KEPT)
        self.inherited.parent.mkdir(parents=True)
        value: Any = True
        for step in reversed(OTHER["inherit"][0]["path"]):
            value = {step: value}
        self.inherited.write_text(json.dumps(value))
        code, printed = self.setup_in_terminal(self.free_port())
        self.assertIsNotNone(code, printed)
        self.assertNotIn("[y/N]", printed)
        self.assertIn(str(self.inherited), printed)
        self.assertEqual(self.other.read_bytes(), KEPT.encode())

    def test_a_write_cut_off_midway_leaves_the_file_whole_and_records_nothing(self) -> None:
        if not OTHER:
            self.skipTest("this package offers no other program's setting")
        self.other.write_text(KEPT)
        self.other.chmod(0o640)
        # A stand-in file system: a write into the other program's folder stops halfway with "no space left".
        preload = self.home / "cut-writes.mjs"
        preload.write_text(CUT_WRITES)
        env = {**self.env, "NODE_OPTIONS": f"--import={preload}", "CUT_WRITES_IN": str(self.other.parent)}
        done = subprocess.run(
            ["node", str(ROOT / "script" / "setup.mjs"), "--answers", self.answer(True)],
            env={**env, f"{ENV_PREFIX}_PORT": str(self.free_port())},
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        self.assertEqual(self.other.read_bytes(), KEPT.encode(), done.stdout + done.stderr)
        self.assertEqual(stat.S_IMODE(self.other.stat().st_mode), 0o640)
        self.assertEqual(sorted(p.name for p in self.other.parent.iterdir()), [self.other.name], "no file is left")
        self.assertNotIn("changedSetting", self.settings_text())
        self.assertIn("not done", done.stdout)
        self.assertNotEqual(done.returncode, 0)

    def test_a_write_keeps_the_files_mode(self) -> None:
        if not OTHER:
            self.skipTest("this package offers no other program's setting")
        self.other.write_text(KEPT)
        self.other.chmod(0o640)
        self.setup(self.free_port(), "--answers", self.answer(True))
        self.assertIn(f'"{self.key}": true', self.other.read_text())
        self.assertEqual(stat.S_IMODE(self.other.stat().st_mode), 0o640)
        self.setup(self.free_port(), OTHER["restoreFlag"])
        self.assertEqual(self.other.read_bytes(), KEPT.encode())
        self.assertEqual(stat.S_IMODE(self.other.stat().st_mode), 0o640)

    def test_a_change_made_while_the_question_was_open_is_kept_and_recorded_as_the_original(self) -> None:
        if not OTHER:
            self.skipTest("this package offers no other program's setting")
        self.other.write_text(KEPT)
        changed = KEPT.replace('"dark"', '"light"')
        code, printed = self.setup_in_terminal(
            self.free_port(), typed="y\n", before_typing=lambda: self.other.write_text(changed)
        )
        self.assertIsNotNone(code, printed)
        self.assertEqual(
            self.other.read_text(), changed.replace('{\n  "theme"', f'{{\n  "{self.key}": true,\n  "theme"')
        )
        done = self.setup(self.free_port(), OTHER["restoreFlag"])
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.other.read_bytes(), changed.encode())

    def test_a_restore_that_cannot_read_the_file_keeps_its_record_and_says_how_to_retry(self) -> None:
        if not OTHER:
            self.skipTest("this package offers no other program's setting")
        self.other.write_text(KEPT)
        self.setup(self.free_port(), "--answers", self.answer(True))
        self.other.chmod(0)
        self.addCleanup(self.other.chmod, 0o600)
        done = self.setup(self.free_port(), "--uninstall")
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn("could not be read", done.stdout)
        self.assertIn(f"script/setup {OTHER['restoreFlag']}", done.stdout)
        self.assertIn("changedSetting", self.settings_text(), "the record of the original stays")
        self.other.chmod(0o600)
        again = self.setup(self.free_port(), OTHER["restoreFlag"])
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual(self.other.read_bytes(), KEPT.encode())
        self.assertNotIn("changedSetting", self.settings_text())

    def test_an_empty_object_in_any_form_keeps_every_byte_and_comes_back_exactly(self) -> None:
        if not OTHER:
            self.skipTest("this package offers no other program's setting")
        entry = f'"{self.key}": true'
        for text in ("{}", "{ }", "{\n}", "{\n}\n", "  {\t\n\n  }  \n", "{\r\n}\r\n", "\n{  }"):
            with self.subTest(text=text):
                self.other.write_bytes(text.encode())
                self.setup(self.free_port(), "--answers", self.answer(True))
                written = self.other.read_bytes().decode()
                self.assertEqual(json.loads(written), {self.key: True})
                at = written.index(entry)
                added = written[: at + len(entry)].rindex("{") + 1
                self.assertEqual(
                    written[:added] + written[at + len(entry) :].removeprefix("\n")
                    if text[added : added + 1] != "\n"
                    else written[:added] + written[at + len(entry) :],
                    text,
                    "every byte of the original stays, in order",
                )
                done = self.setup(self.free_port(), OTHER["restoreFlag"])
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertEqual(self.other.read_bytes(), text.encode())

    def test_a_file_that_is_not_a_json_object_is_left_unchanged(self) -> None:
        if not OTHER:
            self.skipTest("this package offers no other program's setting")
        self.other.write_text("not json")
        self.setup(self.free_port(), "--answers", self.answer(True))
        self.assertEqual(self.other.read_text(), "not json")


class KeychainCheckTest(SetupFixture):
    """`script/setup --check` with a sign-in it cannot read: a login Keychain that macOS will not open without asking
    (a locked Keychain in a session that cannot ask, such as over SSH) is told apart from a missing sign-in. A stand-in
    for `security` answers `show-keychain-info`, and a stand-in Python fails the usage reading."""

    def setUp(self) -> None:
        super().setUp()
        record = json.dumps(
            {"provider": CONFIG["provider"], "status": "unavailable", "reason": "not logged in", "signIn": "failed"}
        )
        script(
            self.home / "bin" / "python",
            '[ "$1" = --version ] && echo "Python 3.9.6" && exit 0\n'
            f'[ "$2" = setting-paths ] && exec "{sys.executable}" -B "$@"\n'
            f"[ \"$2\" = usage ] && echo '{record}' && exit 0\nexit 1",
        )
        self.keychain = Path(self.env["HOME"]) / "Library" / "Keychains" / "login.keychain-db"
        self.asked = self.home / "security-asked"
        self.env[f"{ENV_PREFIX}_SECURITY"] = str(self.home / "bin" / "security-stand-in")

    def security(self, body: str) -> None:
        script(self.home / "bin" / "security-stand-in", f'echo "$*" >> "{self.asked}"\n{body}')

    def check(self) -> str:
        done = self.setup(self.free_port(), "--check")
        self.assertNotEqual(done.returncode, 0, done.stdout)
        return done.stdout + done.stderr

    def locked_keychain(self) -> None:
        self.keychain.parent.mkdir(parents=True)
        self.keychain.write_bytes(b"")
        self.security(
            f'echo "security: SecKeychainCopySettings {self.keychain}: User interaction is not allowed." >&2\nexit 36'
        )

    @needs_keychain
    def test_without_a_terminal_a_locked_keychain_is_a_note_and_fails_nothing(self) -> None:
        # As over SSH, where an install runs setup unattended: the sign-in can't be read there, and that says nothing
        # about it. Every other check still counts.
        self.locked_keychain()
        done = self.setup(self.free_port(), "--check")
        out = done.stdout + done.stderr
        self.assertEqual(self.asked.read_text().split(), ["show-keychain-info", str(self.keychain)])
        lines = out.splitlines()
        notes = [line for line in lines if line.startswith("note:") and "Keychain is locked in this session" in line]
        self.assertEqual(len(notes), 1, out)
        self.assertIn("desktop session of the signed-in user", notes[0])
        # The command to run there is printed whole, the package folder quoted for the shell.
        self.assertIn(f"'{ROOT / 'script' / 'setup'}' --check", notes[0])
        self.assertNotIn("is not signed in", out)
        missing = [line for line in lines if line.startswith("missing:")]
        self.assertEqual([line for line in missing if "Keychain" in line], [], out)
        self.assertEqual(done.returncode == 0, not missing, out)

    def test_without_a_terminal_a_usage_probe_that_gives_no_answer_still_fails_with_the_keychain_locked(self) -> None:
        # Only a sign-in the usage command reports it could not read is put down to the Keychain.
        script(
            self.home / "bin" / "python",
            '[ "$1" = --version ] && echo "Python 3.9.6" && exit 0\n'
            f'[ "$2" = setting-paths ] && exec "{sys.executable}" -B "$@"\n'
            '[ "$2" = usage ] && echo "not json" && exit 1\nexit 1',
        )
        self.locked_keychain()
        out = self.check()
        self.assertIn("missing: ", out)
        self.assertNotIn("note: " + CONFIG["cli"], out)
        # The check says the usage command failed, with its exit status, and says nothing of the sign-in.
        self.assertIn(f"missing: {CONFIG['cli']}'s sign-in could not be checked: the usage command", out)
        self.assertIn("exit status 1", out)
        self.assertNotIn("is not signed in", out)
        self.assertNotIn("Keychain is locked", out)

    def test_without_a_terminal_a_usage_command_that_fails_or_prints_bad_json_is_not_a_keychain_note(self) -> None:
        # Only a usage command that ran cleanly and reported the sign-in unavailable is put down to the Keychain.
        record = json.dumps({"provider": CONFIG["provider"], "status": "unavailable", "reason": "not logged in"})
        for name, answer, expected, forbidden in (
            (
                "failed",
                f"echo '{record}' && exit 1",
                "the usage command gave no usable reading (exit status 1)",
                "not JSON",
            ),
            (
                "bad JSON",
                f"echo '{record}' && echo 'not json' && exit 0",
                "the usage command printed a line that is not JSON. Detail: exit status 0",
                ", or it printed",
            ),
        ):
            with self.subTest(usage=name):
                script(
                    self.home / "bin" / "python",
                    '[ "$1" = --version ] && echo "Python 3.9.6" && exit 0\n'
                    f'[ "$2" = setting-paths ] && exec "{sys.executable}" -B "$@"\n'
                    f'[ "$2" = usage ] && {answer}\nexit 1',
                )
                if not self.keychain.exists():
                    self.locked_keychain()
                out = self.check()
                self.assertIn(f"missing: {CONFIG['cli']}'s sign-in could not be checked: {expected}", out)
                self.assertNotIn(forbidden, out)
                self.assertNotIn("note: " + CONFIG["cli"], out)

    def test_without_a_terminal_a_reading_that_failed_for_another_reason_is_not_a_keychain_note(self) -> None:
        # The usage command ran cleanly and reported the reading unavailable, but not as a failed sign-in: its native
        # command failed or printed malformed JSON. That is no evidence the Keychain is the cause.
        record = json.dumps({"provider": CONFIG["provider"], "status": "unavailable", "reason": "the CLI exited 2"})
        script(
            self.home / "bin" / "python",
            '[ "$1" = --version ] && echo "Python 3.9.6" && exit 0\n'
            f'[ "$2" = setting-paths ] && exec "{sys.executable}" -B "$@"\n'
            f"[ \"$2\" = usage ] && echo '{record}' && exit 0\nexit 1",
        )
        self.locked_keychain()
        out = self.check()
        self.assertIn(f"missing: {CONFIG['cli']}'s sign-in could not be checked: the CLI exited 2", out)
        self.assertNotIn("note: " + CONFIG["cli"], out)
        self.assertNotIn("Keychain is locked", out)

    def test_sign_in_diagnostic_and_error_texts_live_in_messages_json(self) -> None:
        messages = json.loads((ROOT / "messages.json").read_text(encoding="utf-8"))
        for key in (
            "setupUsageUnreadable",
            "setupUsageUnreadableNonJson",
            "setupSignInUnchecked",
            "setupLoginExpiring",
            "setupLoginExpired",
            "setupLoginEnded",
            "setupLoginExpiryWarnDaysInvalid",
            "statusLoginExpired",
            "statusLoginExpiresUnderDay",
            "statusLoginExpiresDays",
        ):
            self.assertIsInstance(messages.get(key), str, key)
            self.assertTrue(messages[key].strip(), key)
        source = (ROOT / "script" / "setup.mjs").read_text(encoding="utf-8")
        self.assertNotIn("the usage command gave no usable reading", source)
        self.assertNotIn("sign-in could not be checked", source)

    @needs_keychain
    def test_in_a_terminal_a_locked_keychain_still_fails_the_check(self) -> None:
        self.locked_keychain()
        code, out = self.setup_in_terminal(self.free_port(), "--check")
        self.assertNotIn(code, (0, None), out)
        self.assertIn("missing: ", out)
        self.assertIn("login Keychain is locked in this session", out)
        self.assertNotIn("note: " + CONFIG["cli"], out)

    def test_a_keychain_that_opens_leaves_the_missing_sign_in_as_the_reason(self) -> None:
        self.keychain.parent.mkdir(parents=True)
        self.keychain.write_bytes(b"")
        self.security(f"echo 'Keychain \"{self.keychain}\" no-timeout'")
        out = self.check()
        self.assertIn(f"{CONFIG['cli']} is not signed in to a subscription the bridge can use: not logged in", out)
        self.assertNotIn("Keychain", out)

    @needs_keychain
    def test_a_keychain_answer_that_tells_neither_names_both_possibilities(self) -> None:
        self.keychain.parent.mkdir(parents=True)
        self.keychain.write_bytes(b"")
        self.security('echo "security: something else went wrong" >&2\nexit 1')
        out = self.check()
        self.assertIn("is not signed in", out)
        self.assertIn("or its sign-in could not be read from the login Keychain in this session", out)
        self.assertIn("something else went wrong", out)
        self.assertIn("desktop session of the signed-in user", out)

    # A sign-in file the CLI reads without the Keychain. Each case lists its own file through <ENV>_SIGN_IN_FILES, the
    # same seam as <ENV>_SECURITY and <ENV>_PYTHON, so it runs whatever this repository's bridge.json lists.
    LOCKED = 'echo "security: User interaction is not allowed." >&2\nexit 36'
    OPENS = "echo 'Keychain opens'"

    def sign_in_file(self, contents: str | None, readable: bool = True) -> Path:
        self.clear_case()
        file = self.home / "sign-in" / "token"
        self.env[f"{ENV_PREFIX}_SIGN_IN_FILES"] = str(file)
        if contents is not None:
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(contents)
            if not readable:
                file.chmod(0)
        self.keychain.parent.mkdir(parents=True)
        self.keychain.write_bytes(b"")
        return file

    def test_a_sign_in_file_that_can_be_read_means_the_keychain_is_not_needed_for_it(self) -> None:
        for answer in (self.LOCKED, self.OPENS):
            with self.subTest(keychain="locked" if answer == self.LOCKED else "opens"):
                file = self.sign_in_file("{}")
                self.security(answer)
                out = self.check()
                self.assertFalse(self.asked.exists(), "security is not asked")
                self.assertIn(
                    f"{CONFIG['cli']} is not signed in to a subscription the bridge can use, or the sign-in it keeps in"
                    f" {file} could not be used: not logged in",
                    out,
                )
                self.assertIn("so the Keychain is not needed for it", out)
                self.assertNotIn("is locked in this session", out)

    @needs_keychain
    def test_an_empty_unreadable_or_missing_sign_in_file_is_no_evidence_and_the_keychain_is_asked(self) -> None:
        cases = {"empty": ("", True), "unreadable": ("{}", False), "missing": (None, True)}
        for name, (contents, readable) in cases.items():
            for answer in (self.LOCKED, self.OPENS):
                locked = answer == self.LOCKED
                with self.subTest(file=name, keychain="locked" if locked else "opens"):
                    file = self.sign_in_file(contents, readable)
                    self.security(answer)
                    done = self.setup(self.free_port(), "--check")
                    out = done.stdout + done.stderr
                    self.assertEqual(self.asked.read_text().split(), ["show-keychain-info", str(self.keychain)])
                    self.assertNotIn(str(file), out)
                    if locked:
                        # Without a terminal, a locked Keychain is a note, and nothing else fails here.
                        self.assertEqual(done.returncode, 0, out)
                        self.assertIn("note: ", out)
                        self.assertIn("login Keychain is locked in this session", out)
                        self.assertNotIn("is not signed in", out)
                    else:
                        self.assertNotEqual(done.returncode, 0, out)
                        self.assertIn(
                            f"{CONFIG['cli']} is not signed in to a subscription the bridge can use: not logged in", out
                        )

    def clear_case(self) -> None:
        """Clears what an earlier case of a loop made, so each case starts as setUp left it."""
        import shutil  # noqa: PLC0415

        for path in (self.home / "sign-in", self.keychain.parent):
            if path.exists():
                for each in path.rglob("*"):
                    each.chmod(0o700 if each.is_dir() else 0o600)
                shutil.rmtree(path)
        self.asked.unlink(missing_ok=True)

    @needs_keychain
    def test_a_refresh_that_fails_with_the_keychain_locked_keeps_its_error_and_adds_the_possible_cause(self) -> None:
        self.keychain.parent.mkdir(parents=True)
        self.keychain.write_bytes(b"")
        self.security(self.LOCKED)
        errors = (
            "the CLI is not signed in: run it in a terminal",
            "the saved model list could not be written (EACCES)",
            "the CLI is not installed",
        )
        for error in errors:
            script(
                self.home / "bin" / "python",
                '[ "$1" = --version ] && echo "Python 3.9.6" && exit 0\n'
                f'[ "$2" = setting-paths ] && exec "{sys.executable}" -B "$@"\n'
                f'[ "$2" = models ] && echo "{error}" >&2 && exit 3\nexit 1',
            )
            for args in ((), ("--start-endpoint",)):
                with self.subTest(error=error, command=" ".join(("script/setup", *args))):
                    done = self.setup(self.free_port(), *args)
                    out = done.stdout + done.stderr
                    self.assertIn(f"note: the model list refresh from {CONFIG['cli']} was not confirmed: {error}", out)
                    self.assertIn(
                        f"{CONFIG['cli']}'s sign-in could not be read in this session, because the login Keychain is"
                        " locked (as over SSH), so that may be the cause.",
                        out,
                    )
                    self.assertIn(f"'{ROOT / 'script' / 'setup'}' --check says more.", out)

    def test_a_refresh_that_fails_with_the_keychain_open_keeps_the_clis_words(self) -> None:
        script(
            self.home / "bin" / "python",
            '[ "$1" = --version ] && echo "Python 3.9.6" && exit 0\n'
            f'[ "$2" = setting-paths ] && exec "{sys.executable}" -B "$@"\n'
            '[ "$2" = models ] && echo "the CLI is not signed in: run it in a terminal" >&2 && exit 3\nexit 1',
        )
        self.keychain.parent.mkdir(parents=True)
        self.keychain.write_bytes(b"")
        self.security(self.OPENS)
        for args in ((), ("--start-endpoint",)):
            with self.subTest(command=" ".join(("script/setup", *args))):
                done = self.setup(self.free_port(), *args)
                self.assertIn(
                    f"note: the model list refresh from {CONFIG['cli']} was not confirmed: the CLI is not signed in:"
                    " run it in a terminal",
                    done.stdout,
                )
                self.assertNotIn("could not be read in this session", done.stdout)

    def test_bridge_json_sign_in_files_are_read_when_the_variable_is_unset(self) -> None:
        # setup reads bridge.json from the package it runs from, so this runs a copy of the package whose bridge.json
        # lists a sign-in file under HOME, whatever this repository's own bridge.json lists.
        package = self.home / "package"
        clone_current(package)
        # A complete install, so --check reaches the sign-in: what package-lock.json pins, on disk and in npm's record.
        install_record(package)
        record = {**CONFIG, "signInFiles": ["~/sign-in/token"]}
        (package / "bridge.json").write_text(json.dumps(record))
        script(self.home / "bin" / "pi", f'case "$1" in --version) echo 1.5.0 ;; list) echo "  {package}" ;; esac')
        self.env.pop(f"{ENV_PREFIX}_SIGN_IN_FILES", None)
        file = Path(self.env["HOME"]) / "sign-in" / "token"
        file.parent.mkdir(parents=True)
        file.write_text("{}")
        self.keychain.parent.mkdir(parents=True)
        self.keychain.write_bytes(b"")
        self.security(self.LOCKED)
        done = subprocess.run(  # nosec B603
            ["node", str(package / "script" / "setup.mjs"), "--check"],
            env={**self.env, f"{ENV_PREFIX}_PORT": str(self.free_port())},
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        out = done.stdout + done.stderr
        self.assertFalse(self.asked.exists(), out)
        self.assertIn(f"the sign-in it keeps in {file} could not be used", out)

    def test_without_a_login_keychain_security_is_not_asked(self) -> None:
        self.security("exit 0")
        out = self.check()
        self.assertFalse(self.asked.exists())
        self.assertIn("is not signed in to a subscription the bridge can use: not logged in", out)

    def test_login_ended_reports_real_cause_without_blaming_locked_keychain(self) -> None:
        ended_reason = "Example login ended (time_limit) (expired 2026-12-19)."
        record = json.dumps(
            {
                "provider": CONFIG["provider"],
                "status": "unavailable",
                "signIn": "failed",
                "loginEnded": "time_limit",
                "reason": ended_reason,
                "rows": [],
            }
        )
        script(
            self.home / "bin" / "python",
            '[ "$1" = --version ] && echo "Python 3.9.6" && exit 0\n'
            f'[ "$2" = setting-paths ] && exec "{sys.executable}" -B "$@"\n'
            f"[ \"$2\" = usage ] && echo '{record}' && exit 0\n"
            "exit 1",
        )
        self.locked_keychain()
        done = self.setup(self.free_port(), "--check")
        out = done.stdout + done.stderr
        self.assertNotEqual(done.returncode, 0, out)
        self.assertIn(f"missing: {ended_reason}", out)
        said = json.loads((ROOT / "messages.json").read_text(encoding="utf-8"))["setupLoginEnded"]
        self.assertIn(said.format(detail=ended_reason, cli=CONFIG["cli"]), out)
        self.assertNotIn("Keychain is locked", out)
        self.assertFalse(self.asked.exists())

    def test_refresh_note_does_not_blame_locked_keychain_when_login_ended(self) -> None:
        ended_error = (
            "Claude Code login ended (time_limit) (expired 2026-12-19); "
            "sign in again with: claude auth login --claudeai"
        )
        script(
            self.home / "bin" / "python",
            '[ "$1" = --version ] && echo "Python 3.9.6" && exit 0\n'
            f'[ "$2" = setting-paths ] && exec "{sys.executable}" -B "$@"\n'
            f'[ "$2" = models ] && echo "{ended_error}" >&2 && exit 3\n'
            "exit 1",
        )
        self.keychain.parent.mkdir(parents=True)
        self.keychain.write_bytes(b"")
        self.security(self.LOCKED)
        done = self.setup(self.free_port())
        out = done.stdout + done.stderr
        self.assertIn(f"note: the model list refresh from {CONFIG['cli']} was not confirmed: {ended_error}", out)
        self.assertNotIn("Keychain is locked", out)
        self.assertNotIn("may be the cause", out)


if __name__ == "__main__":
    unittest.main()
