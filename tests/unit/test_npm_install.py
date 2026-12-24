"""An install from npm: the packed files in a node_modules folder, with the package's own dependencies beside it and no
package-lock.json, which npm never packs."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

from tests.core.support import CONFIG, ROOT
from tests.core.temp_folders import temp_folder
from tests.core.test_setup import SetupFixture, script

PACKAGE = str(CONFIG["package"])
SDK = "@anthropic-ai/claude-agent-sdk"


class NpmInstallTest(SetupFixture):
    def setUp(self) -> None:
        work = temp_folder(self, "npm-")
        subprocess.run(
            ["npm", "pack", "--silent", "--ignore-scripts", "--pack-destination", str(work)],
            cwd=ROOT,
            capture_output=True,
            check=True,
        )
        subprocess.run(["tar", "xzf", str(next(work.glob("*.tgz"))), "-C", str(work)], check=True)
        self.modules = work / "node_modules"
        self.package = self.modules / PACKAGE
        self.modules.mkdir()
        (work / "package").rename(self.package)
        self.sdk = self.modules / SDK
        self.sdk.mkdir(parents=True)
        pinned = json.loads((ROOT / "package.json").read_text())["dependencies"][SDK]
        self.write_sdk(pinned)
        (self.sdk / "index.js").write_text("")
        super().setUp()
        self.python_reads_usage()
        self.removed = self.home / "removed"
        script(
            self.home / "bin" / "pi",
            f'case "$1" in --version) echo 1.5.0 ;; list) echo "  npm:{PACKAGE}"; echo "    {self.package}" ;;'
            f' remove) echo "$2" >> "{self.removed}"; rm -rf "{self.package}" ;; esac',
        )

    def checkout(self) -> Path:
        return self.package

    def write_sdk(self, version: str) -> None:
        (self.sdk / "package.json").write_text(json.dumps({"name": SDK, "version": version}))

    def test_check_passes_and_prints_no_warning_from_node(self) -> None:
        self.assertFalse((self.package / "package-lock.json").exists())
        # Node prints a warning a moment after it is raised, and setup can end before that. This prints it at once.
        preload = self.home / "warnings.cjs"
        preload.write_text(
            "const warn = process.emitWarning;\n"
            "process.emitWarning = (warning, ...rest) => {\n"
            '  require("node:fs").writeSync(2, `raised: ${warning}\\n`);\n'
            "  return Reflect.apply(warn, process, [warning, ...rest]);\n"
            "};\n"
        )
        check = self.setup(self.free_port(), "--check", preload=preload)
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertEqual(check.stderr, "")

    def test_the_endpoint_finds_the_sdk_beside_the_package(self) -> None:
        code = (
            "import sys; sys.path[:0] = ['endpoint', 'endpoint/core']\n"
            "import claude_connector; claude_connector.check_worker()"
        )
        found = subprocess.run(
            [sys.executable, "-B", "-c", code], cwd=self.package, capture_output=True, text=True, check=False
        )
        self.assertEqual(found.returncode, 0, found.stderr)

    def test_the_worker_reports_the_version_of_the_sdk_beside_the_package(self) -> None:
        self.write_sdk("9.8.7")
        code = "import('./endpoint/claude_sdk_worker.mjs').then((worker) => console.log(worker.sdkVersion()))"
        said = subprocess.run(["node", "-e", code], cwd=self.package, capture_output=True, text=True, check=False)
        self.assertEqual(said.stdout.strip(), "9.8.7", said.stderr)

    @unittest.skipIf(os.geteuid() == 0, "root reads every folder")
    def test_a_folder_that_cannot_be_read_leaves_the_missing_sdk_as_the_reason(self) -> None:
        closed = self.home / "closed"
        closed.mkdir(mode=0)
        self.addCleanup(closed.chmod, 0o700)
        code = (
            "import sys; sys.path[:0] = ['endpoint', 'endpoint/core']\n"
            "import claude_connector, pathlib\n"
            f"claude_connector.SDK_PLACES = [pathlib.Path({str(closed / 'sdk')!r})]\n"
            "try: claude_connector.check_worker()\n"
            "except claude_connector.ProviderError as error: print(error)"
        )
        # Python before 3.14 raises here where later ones answer no, so this runs on the system's own when there is one.
        python = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else sys.executable
        said = subprocess.run([python, "-B", "-c", code], cwd=self.package, capture_output=True, text=True, check=False)
        self.assertIn("the Claude Agent SDK is not installed", said.stdout, said.stderr)

    def test_check_and_setup_say_to_install_the_package_again_when_the_sdk_is_wrong(self) -> None:
        for case in ("another version", "missing", "broken"):
            with self.subTest(case=case):
                if case == "another version":
                    self.write_sdk("0.0.0-another")
                elif case == "missing":
                    shutil.rmtree(self.sdk)
                else:
                    self.sdk.mkdir(parents=True)
                    self.write_sdk(json.loads((ROOT / "package.json").read_text())["dependencies"][SDK])
                for args in (("--check",), ()) if case != "broken" else (("--check",),):
                    done = self.setup(self.free_port(), *args)
                    self.assertNotEqual(done.returncode, 0, done.stdout)
                    self.assertIn(SDK, done.stdout)
                    self.assertIn(f"pi install npm:{PACKAGE}", done.stdout)
                    self.assertNotIn("npm ci", done.stdout)

    def test_uninstall_removes_the_package_under_the_name_pi_lists_it_by(self) -> None:
        # `npm install` followed by setup registers the folder's path, and a pinned install lists its version.
        # Pi's folder can also be reached through a link, and Pi then lists the linked path.
        folder = str(self.package)
        (self.home / "linked").symlink_to(self.modules)
        linked = str(self.home / "linked" / PACKAGE)
        for listed, removed in (
            ([folder, folder], [folder]),
            ([f"npm:{PACKAGE}", linked], [f"npm:{PACKAGE}"]),
            ([linked, folder], [linked]),
            ([f"npm:{PACKAGE}@1.0.0", folder], [f"npm:{PACKAGE}@1.0.0"]),
            # Another package without a folder line of its own, just above this one.
            (["npm:another-package", folder, folder], [folder]),
            ([f"npm:{PACKAGE}-extras", folder], [folder]),
            ([f"npm:{PACKAGE}", folder, folder, folder], [f"npm:{PACKAGE}", folder]),
        ):
            with self.subTest(listed=listed):
                self.removed.unlink(missing_ok=True)
                lines = "; ".join(f'echo "  {line}"' for line in listed)
                script(
                    self.home / "bin" / "pi",
                    f'case "$1" in --version) echo 1.5.0 ;; list) {lines} ;;'
                    f' remove) echo "$2" >> "{self.removed}" ;; esac',
                )
                done = self.setup(self.free_port(), "--uninstall")
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertEqual(self.removed.read_text().split(), removed)

    def test_setup_adds_no_second_copy_when_pi_lists_the_package_through_a_link(self) -> None:
        (self.home / "linked").symlink_to(self.modules)
        added = self.home / "added"
        script(
            self.home / "bin" / "pi",
            f'case "$1" in --version) echo 1.5.0 ;; install) echo "$2" >> "{added}" ;;'
            f' list) echo "  npm:{PACKAGE}"; echo "    {self.home / "linked" / PACKAGE}" ;; esac',
        )
        done = self.setup(self.free_port())
        self.assertIn("model list", done.stdout, "setup got past the step that adds the package")
        self.assertFalse(added.exists(), done.stdout)

    def test_uninstall_removes_the_npm_package_last(self) -> None:
        state = self.home / "state"
        state.mkdir()
        done = self.setup(self.free_port(), "--uninstall")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.removed.read_text().split(), [f"npm:{PACKAGE}"])
        self.assertFalse(self.package.exists())
        self.assertFalse(state.exists())
        self.assertFalse((self.home / "agent" / f"{PACKAGE}.json").exists())
        self.assertTrue(done.stdout.endswith("Removed the package from Pi.\nDone.\n"), done.stdout)


if __name__ == "__main__":
    unittest.main()
