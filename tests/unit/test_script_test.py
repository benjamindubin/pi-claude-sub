"""script/test sets up the run and hands over to the test pool, which gives each job a temporary folder of its own,
fails a job that leaves anything in it, and removes the run's folders. script/check-leftovers checks the shared
socket folder after every test, through script/test-run-checks."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

from tests.core.temp_folders import socket_folder, temp_folder

ROOT = Path(__file__).resolve().parents[2]
CHECK = ROOT / "script" / "check-leftovers"


def check(folder: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([str(CHECK), str(folder)], capture_output=True, text=True, timeout=30, check=False)  # nosec B603


class LeftoverCheckTest(unittest.TestCase):
    def test_an_empty_folder_passes(self) -> None:
        done = check(temp_folder(self, "leftovers-"))
        self.assertEqual((done.returncode, done.stderr), (0, ""))

    def test_a_file_or_folder_left_behind_fails_and_is_named(self) -> None:
        folder = temp_folder(self, "leftovers-")
        (folder / "receipts-x1").mkdir()
        (folder / ".hidden").write_text("x")
        done = check(folder)
        self.assertEqual(done.returncode, 1)
        self.assertIn("receipts-x1", done.stderr)
        self.assertIn(".hidden", done.stderr)

    @unittest.skipIf(os.geteuid() == 0, "root lists any folder")
    def test_a_folder_that_cannot_be_listed_fails(self) -> None:
        folder = temp_folder(self, "leftovers-")
        closed = folder / "closed"
        closed.mkdir()
        (closed / "left").write_text("x")
        closed.chmod(0)
        self.addCleanup(closed.chmod, 0o700)
        done = check(closed)
        self.assertEqual(done.returncode, 1)
        self.assertIn("could not be listed", done.stderr)

    def test_a_missing_folder_fails(self) -> None:
        done = check(temp_folder(self, "leftovers-") / "none")
        self.assertEqual(done.returncode, 1)
        self.assertIn("could not be listed", done.stderr)


class ScriptTestTest(unittest.TestCase):
    """script/test's setup, read from the script: it makes the run's short folders, exports the environment the
    credential-free tests need, and hands over to the standard pool, which removes the folders at the end."""

    text = (ROOT / "script" / "test").read_text(encoding="utf-8")
    plan = json.loads((ROOT / "script" / "test-plan.json").read_text(encoding="utf-8"))

    def test_a_direct_run_keeps_its_passes_where_the_caller_keeps_them(self) -> None:
        job = "tests/core/abort-start.test.mjs"
        # Where shared /tmp is not writable, the nested script/test needs a short TMPDIR for its socket folder.
        nested_tmp = os.environ.get("BRIDGE_TEST_SOCKET_ROOT") or str(socket_folder(self, "n-"))
        for chosen, saves_in in ((None, "state/test-records"), ("records", "records"), ("", None)):
            with self.subTest(TEST_RECORDS_DIR=chosen):
                folder = temp_folder(self, "state-")
                env = {**os.environ, "TMPDIR": nested_tmp, "XDG_STATE_HOME": str(folder / "state")}
                # The pool turns saving off for its own jobs, this one included.
                env.pop("TEST_RECORDS_DIR", None)
                if chosen is not None:
                    env["TEST_RECORDS_DIR"] = str(folder / chosen) if chosen else ""
                command = [str(ROOT / "script" / "test"), "--only", job]
                done = subprocess.run(command, capture_output=True, text=True, env=env, check=False)  # nosec B603
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                # The pool keeps the times of its jobs beside the passes, in a file without a target.
                saved = {
                    str(path.parents[1].relative_to(folder))
                    for path in folder.rglob("*.json")
                    if json.loads(path.read_text()).get("target") == job
                }
                self.assertEqual(saved, {saves_in} if saves_in else set(), done.stdout)

    def test_the_run_makes_short_folders_and_the_pool_removes_them(self) -> None:
        self.assertRegex(
            self.text,
            r"run=\$\(mktemp[ ]-d /tmp/pcs\.XXXXXX 2>/dev/null\) \|\| "
            r'run=\$\(mktemp[ ]-d "\$\{TMPDIR:-/tmp\}/pcs\.XXXXXX"\)',
        )
        self.assertRegex(self.text, r'sock_run="\$\(mktemp[ ]-d /tmp/[\w.-]+\.XXXXXX 2>/dev/null\)"')
        self.assertIn('base = os.path.realpath(os.environ.get("TMPDIR") or "/tmp")', self.text)
        self.assertIn("if base_len > 84:", self.text)
        # A setup step that fails removes both folders; after the handover the pool removes them.
        self.assertIn("trap cleanup_setup EXIT", self.text)
        self.assertLess(
            self.text.index("trap cleanup_setup EXIT"),
            self.text.index("if ! sock_run="),
            "the trap must arm before the socket folder is made, so a failed step never leaves the run folder",
        )
        cleanup = self.text[
            self.text.index("cleanup_setup() {") : self.text.index("}", self.text.index("cleanup_setup() {"))
        ]
        self.assertIn('rm -rf "$run"', cleanup)
        self.assertIn('rm -rf "$sock_run"', cleanup)
        self.assertIn('--run-root "$run" --own "$run" --own "$sock_run" "$@"', self.text)

    def test_fallback_socket_root_fits_103_byte_limit_for_81_byte_tmpdir(self) -> None:
        match = re.search(r"sock_run=\"\$\(python3 -c '\n(.*?)\n'\)\"", self.text, re.DOTALL)
        self.assertIsNotNone(match, "compact socket fallback python snippet missing from script/test")
        assert match is not None
        snippet = match.group(1)

        parent = temp_folder(self, "s")
        parent_real = os.path.realpath(parent)
        pad = 81 - len(os.fsencode(parent_real)) - 1
        if pad > 0:
            long_tmp = parent / ("x" * pad)
            long_tmp.mkdir(mode=0o700)
            self.assertEqual(len(os.fsencode(os.path.realpath(long_tmp))), 81)

            env = dict(os.environ)
            env["TMPDIR"] = str(long_tmp)
            done = subprocess.run(["python3", "-c", snippet], capture_output=True, text=True, env=env, check=True)  # nosec B603 B607
            sock_run = Path(done.stdout.strip())
            self.assertTrue(sock_run.is_dir())
            self.assertLessEqual(len(os.fsencode(os.path.realpath(sock_run))), 83)

            prev = os.environ.get("BRIDGE_TEST_SOCKET_ROOT")
            os.environ["BRIDGE_TEST_SOCKET_ROOT"] = str(sock_run)
            try:
                sub = socket_folder(self, "end-sock-")
                self.assertLessEqual(len(f"{sub}/bcs-12345678/s".encode()), 103)
            finally:
                if prev is None:
                    os.environ.pop("BRIDGE_TEST_SOCKET_ROOT", None)
                else:
                    os.environ["BRIDGE_TEST_SOCKET_ROOT"] = prev
        else:
            # Inside a deep sandbox TMPDIR (>79B), script/test already chose BRIDGE_TEST_SOCKET_ROOT;
            # verify live socket_folder fits 103 bytes and exercise the snippet's 81-byte branch in memory.
            sub = socket_folder(self, "end-sock-")
            self.assertLessEqual(len(f"{sub}/bcs-12345678/s".encode()), 103)
            fake_81 = "/" + ("a" * 80)
            self.assertEqual(len(os.fsencode(fake_81)), 81)
            harness = (
                "import os\n"
                f"os.path.realpath = lambda _p: {fake_81!r}\n"
                "def _fake_mkdir(path, mode=0o777):\n"
                "    assert mode == 0o700\n"
                "os.mkdir = _fake_mkdir\n" + snippet
            )
            done = subprocess.run(["python3", "-c", harness], capture_output=True, text=True, check=True)  # nosec B603 B607
            out_path = done.stdout.strip()
            self.assertTrue(out_path.startswith(fake_81 + "/"))
            self.assertEqual(len(os.fsencode(out_path)), 83)

        # Verify TMPDIR longer than 84 bytes fails clearly instead of creating an unusable socket root.
        fake_85 = "/" + ("b" * 84)
        self.assertEqual(len(os.fsencode(fake_85)), 85)
        overlong = subprocess.run(
            ["python3", "-c", f"import os\nos.path.realpath = lambda _p: {fake_85!r}\n" + snippet],
            capture_output=True,
            text=True,
            check=False,
        )  # nosec B603 B607
        self.assertNotEqual(overlong.returncode, 0)
        self.assertIn("exceeds the 103-byte Unix socket limit", overlong.stderr)

    def test_the_tests_get_the_runs_caches_state_and_stand_ins_before_the_pool_starts(self) -> None:
        exported = self.text[: self.text.index("exec python3 -B")]
        for line in (
            'XDG_STATE_HOME="$run/xdg-state"',
            'NODE_COMPILE_CACHE="$run/cache/node"',
            'BRIDGE_TEST_CACHE="$run/cache"',
            'BRIDGE_TEST_GUARD="$guard"',
            'BRIDGE_TEST_SOCKET_ROOT="$sock_run"',
            'PI_CLAUDE_SUB_LAUNCH_AGENTS_DIR="$run/launch-agents"',
            'PI_CLAUDE_SUB_LAUNCHCTL="$run/no-launchctl"',
            'PI_CLAUDE_SUB_SECURITY="$run/no-security"',
            'PATH="$guard:$PATH"',
        ):
            self.assertIn(line, exported)
        for name in (
            "XDG_STATE_HOME",
            "BRIDGE_TEST_GUARD",
            "PI_CLAUDE_SUB_LAUNCH_AGENTS_DIR",
            "PI_CLAUDE_SUB_LAUNCHCTL",
            "PI_CLAUDE_SUB_SECURITY",
            "PATH",
        ):
            self.assertRegex(exported, rf"export [^\n]*\b{name}\b")
        self.assertRegex(exported, r"unset [^\n]*\bPI_CLAUDE_SUB_SECURITY\b")
        # The pool gives each job a TMPDIR of its own and checks it for leftovers, so script/test sets none.
        self.assertNotRegex(exported, r"(?m)^TMPDIR=")

    def test_the_checks_and_the_installed_tests_run_without_the_guard_and_the_keychain_stand_in(self) -> None:
        check = next(job for job in self.plan["jobs"] if job["name"] == "check")
        self.assertEqual(check["command"], ["script/test-without-guard", "script/check"])
        installed = next(job for job in self.plan["jobs"] if job["name"] == "installed-py")
        self.assertEqual(installed["python"][0], "script/test-without-guard")
        self.assertIs(installed["installed"], True)
        guard = temp_folder(self, "guard-")
        env = {**os.environ, "BRIDGE_TEST_GUARD": str(guard), "PI_CLAUDE_SUB_SECURITY": "/stand-in"}
        env["PATH"] = f"{guard}:{env['PATH']}:{guard}"
        done = subprocess.run(  # nosec B603
            [
                str(ROOT / "script" / "test-without-guard"),
                "/bin/sh",
                "-c",
                'printf "%s\\n%s" "$PATH" "${PI_CLAUDE_SUB_SECURITY-unset}"',
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
            check=True,
        )
        path, security = done.stdout.split("\n")
        self.assertNotIn(str(guard), path.split(":"))
        self.assertIn("/bin", path.split(":"))
        self.assertEqual(security, "unset")

    def test_the_installed_tests_get_the_callers_home_and_the_other_jobs_keep_their_own(self) -> None:
        """claude finds no sign-in in the HOME that the pool gives each job, so its sign-in tests would always skip."""
        jobs = {job["name"]: job for job in self.plan["jobs"]}

        def home(prefix: list[str], **extra: str) -> str:
            env = {**os.environ, "HOME": "/job-home", **extra}
            if not extra:
                env.pop("BRIDGE_TEST_INSTALLED_HOME", None)
            return subprocess.run(  # nosec B603
                [str(ROOT / prefix[0]), *prefix[1:], "/bin/sh", "-c", 'printf %s "$HOME"'],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
                check=True,
            ).stdout

        python = jobs["installed-py"]["python"]
        installed = python[: python.index("python3")]
        self.assertEqual(home(installed, BRIDGE_TEST_INSTALLED_HOME="/caller-home"), "/caller-home")
        self.assertEqual(home(installed), "/job-home")
        check = jobs["check"]["command"][:-1]
        self.assertEqual(home(check, BRIDGE_TEST_INSTALLED_HOME="/caller-home"), "/job-home")
        script = (ROOT / "script" / "test").read_text(encoding="utf-8")
        self.assertRegex(script, r'--installed\)\n\s+installed=1\n\s+export BRIDGE_TEST_INSTALLED_HOME="\$HOME"')

    def test_the_runs_own_checks_run_after_every_test_and_fail_on_a_guard_call_or_a_socket_leftover(self) -> None:
        last = self.plan["jobs"][-1]
        self.assertEqual(
            (last["name"], last["command"], last.get("finally")), ("run-checks", ["script/test-run-checks"], True)
        )
        guard = temp_folder(self, "guard-")
        sockets = temp_folder(self, "sockets-")
        env = {**os.environ, "BRIDGE_TEST_GUARD": str(guard), "BRIDGE_TEST_SOCKET_ROOT": str(sockets)}

        def run_checks() -> subprocess.CompletedProcess[str]:
            return subprocess.run(  # nosec B603
                [str(ROOT / "script" / "test-run-checks")],
                cwd=ROOT,
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
                check=False,
            )

        self.assertEqual(run_checks().returncode, 0)
        (guard / "calls").write_text("claude --version\n", encoding="utf-8")
        called = run_checks()
        self.assertEqual(called.returncode, 1)
        self.assertIn("claude --version", called.stderr)
        (guard / "calls").unlink()
        (sockets / "bcs-left").mkdir()
        left = run_checks()
        self.assertEqual(left.returncode, 1)
        self.assertIn("bcs-left", left.stderr)

    def test_script_test_hands_over_to_the_pool_and_tests_only_runs_every_test_entry_but_the_checks(self) -> None:
        code = [line for line in self.text.splitlines() if line.strip() and not line.lstrip().startswith("#")]
        self.assertTrue(code[-1].startswith('exec python3 -B "$repo_root/script/test-pool" '), code[-1])
        named = set(re.findall(r"--only ([\w-]+)", "\n".join(code)))
        jobs = self.plan["jobs"]
        tests = {job["name"] for job in jobs if not job.get("checker") and not job.get("finally")}
        self.assertEqual(named, tests)
        # Stop at the pool handover. The wrapper must not expand a caller's single target to every test group.
        work = temp_folder(self, "selected-")
        for folder in (
            "script",
            "node_modules/@biomejs/biome",
            "node_modules/typescript",
            "node_modules/publint",
            "node_modules/@earendil-works/pi-coding-agent",
        ):
            (work / folder).mkdir(parents=True)
        shutil.copy2(ROOT / "script/test", work / "script/test")
        (work / "script/test-pool").write_text(
            "import json, shutil, sys\n"
            "for i, arg in enumerate(sys.argv):\n"
            "    if arg == '--own': shutil.rmtree(sys.argv[i+1])\n"
            "print(json.dumps(sys.argv[7:]))\n",
            encoding="utf-8",
        )
        env = dict(os.environ)
        env["TMPDIR"] = os.environ.get("BRIDGE_TEST_SOCKET_ROOT") or str(socket_folder(self, "n-"))
        selected = ["--installed", "--only", "unit-py", "--results-fd", "3"]
        done = subprocess.run(  # nosec B603
            [str(work / "script/test"), "--tests-only", *selected],
            cwd=work,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(json.loads(done.stdout), selected)
        self.assertEqual({job["name"] for job in jobs if job.get("checker")}, {"check"})


class DevToolsInstallTest(unittest.TestCase):
    """script/test installs the dev tools with npm ci when they are missing. npm ci empties node_modules before it
    installs, so when node_modules is a symbolic link to another checkout's folder, script/test removes only the link
    and installs into a real folder in this checkout. The other folder keeps everything."""

    def test_a_linked_node_modules_is_replaced_and_its_target_is_left_alone(self) -> None:
        work = temp_folder(self, "script-test-")
        copy = work / "checkout"
        shutil.copytree(
            ROOT,
            copy,
            symlinks=True,
            ignore=shutil.ignore_patterns("node_modules", ".git", "__pycache__", ".mypy_cache", ".ruff_cache"),
        )
        other = work / "other-checkout" / "node_modules"
        (other / "some-package").mkdir(parents=True)
        (other / "some-package" / "package.json").write_text("{}\n", encoding="utf-8")
        (copy / "node_modules").symlink_to(other)
        bin_dir = work / "bin"
        bin_dir.mkdir()
        log = work / "npm-calls.jsonl"
        fake = bin_dir / "npm"
        # Like npm ci: record the call, empty node_modules' contents (through a link, as npm does), then stop the run,
        # since only the install step is under test.
        fake.write_text(
            f"""#!{sys.executable}
import json, os, shutil, sys
import json
import shutil
import sys
from pathlib import Path

nm = Path("node_modules")
with open({str(log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"argv": sys.argv[1:], "cwd": os.getcwd(), "link": nm.is_symlink()}}) + "\\n")
if nm.exists():
    for entry in os.listdir(nm):
        path = nm / entry
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
else:
    nm.mkdir()
sys.exit(1)
""",
            encoding="utf-8",
        )
        fake.chmod(0o755)
        # Where shared /tmp is not writable, the nested script/test puts its socket root inside TMPDIR and refuses one
        # longer than 84 bytes, so it gets a short folder: the outer run's socket root, else a fresh socket folder.
        nested_tmp = os.environ.get("BRIDGE_TEST_SOCKET_ROOT") or str(socket_folder(self, "n-"))
        env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "TMPDIR": nested_tmp}
        done = subprocess.run(  # nosec B603
            [str(copy / "script" / "test"), "--tests-only"],
            cwd=copy,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(calls), 1, done.stderr)
        self.assertEqual(calls[0]["argv"][0], "ci")
        self.assertEqual(Path(calls[0]["cwd"]).resolve(), copy.resolve())
        self.assertTrue((other / "some-package" / "package.json").exists(), "the linked folder was emptied")
        self.assertFalse(calls[0]["link"], "npm ci ran through the link")
        self.assertFalse((copy / "node_modules").is_symlink())


if __name__ == "__main__":
    unittest.main()
