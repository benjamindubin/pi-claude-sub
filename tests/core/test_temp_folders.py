"""Tests make their temporary folders only through tests/core/temp_folders.py (Python) and tests/core/temp-dir.mjs
(Node), and those folders are removed when the test ends, after the processes it started."""

from __future__ import annotations

import io
import os
import re
import subprocess
import unittest
from pathlib import Path
from typing import ClassVar
from unittest import mock

from tests.core.temp_folders import scratch_folder, socket_folder, temp_folder

TESTS = Path(__file__).resolve().parents[1]
# The helpers, and this file, whose own cases show each form.
EXEMPT = {TESTS / "core" / "temp_folders.py", TESTS / "core" / "temp-dir.mjs", Path(__file__).resolve()}
# A call that makes a temporary folder without the helper: Python's tempfile, Node's fs, or the shell's mktemp.
DIRECT = re.compile(r"\bmkdtemp(?:Sync)?\s*\(|\bTemporaryDirectory\s*\(|\bmktemp\s+(?:-\w*d|--directory)")


def direct_calls(root: Path) -> list[str]:
    """Each line under `root`'s test files, but the helpers', that makes a temporary folder itself."""
    found = []
    for path in sorted(root.rglob("*")):
        if path.suffix not in (".py", ".mjs", ".sh") or path in EXEMPT or "__pycache__" in path.parts:
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if DIRECT.search(line) and not line.lstrip().startswith(("#", "//", "*")):
                found.append(f"{path.relative_to(root)}:{number}: {line.strip()}")
    return found


class NoDirectCallTest(unittest.TestCase):
    def test_no_test_file_makes_a_temporary_folder_itself(self) -> None:
        self.assertEqual(direct_calls(TESTS), [])

    def test_the_scan_finds_each_direct_form(self) -> None:
        folder = temp_folder(self, "scan-")
        (folder / "core").mkdir()
        forms = [
            'Path(tempfile.mkdtemp(prefix="x-"))',
            "with tempfile.TemporaryDirectory() as name:",
            'const home = mkdtempSync(join(tmpdir(), "x-"));',
            'dir="$(mktemp -d)"',
        ]
        (folder / "a_test.py").write_text("\n".join(forms[:2]) + "\n", encoding="utf-8")
        (folder / "b.test.mjs").write_text(forms[2] + "\n// mkdtempSync( in a comment\n", encoding="utf-8")
        (folder / "c.sh").write_text(forms[3] + "\n", encoding="utf-8")
        self.assertEqual(
            direct_calls(folder),
            [
                f"a_test.py:1: {forms[0]}",
                f"a_test.py:2: {forms[1]}",
                f"b.test.mjs:1: {forms[2]}",
                f"c.sh:1: {forms[3]}",
            ],
        )


class HelperTest(unittest.TestCase):
    def run_case(self, case: type[unittest.TestCase]) -> unittest.TestResult:
        result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(
            unittest.defaultTestLoader.loadTestsFromTestCase(case)
        )
        return result

    def test_a_tests_folder_is_removed_when_it_ends_pass_or_fail_after_the_process_it_started(self) -> None:
        seen: dict[str, Path] = {}
        alive_at_removal: list[bool] = []

        class Case(unittest.TestCase):
            def test_pass(self) -> None:
                seen["pass"] = temp_folder(self, "case-")
                (seen["pass"] / "file").write_text("x")

            def test_fail(self) -> None:
                seen["fail"] = temp_folder(self, "case-")
                self.fail("on purpose")

            def test_process(self) -> None:
                folder = temp_folder(self, "case-")
                seen["process"] = folder
                proc = subprocess.Popen(["/bin/sleep", "30"], cwd=folder)  # nosec B603

                def stop() -> None:
                    alive_at_removal.append(folder.exists())
                    proc.kill()
                    proc.wait()

                self.addCleanup(stop)

        result = self.run_case(Case)
        self.assertEqual((result.testsRun, len(result.failures)), (3, 1))
        for name, folder in seen.items():
            self.assertFalse(folder.exists(), name)
        self.assertEqual(alive_at_removal, [True], "the folder outlives the process stop registered after it")

    def test_a_class_folder_is_removed_when_the_class_ends(self) -> None:
        seen: list[Path] = []

        class Case(unittest.TestCase):
            folder: ClassVar[Path]

            @classmethod
            def setUpClass(cls) -> None:
                cls.folder = temp_folder(cls, "class-")

            def test_one(self) -> None:
                seen.append(self.folder)
                self.assertTrue(self.folder.is_dir())

        self.run_case(Case)
        self.assertFalse(seen[0].exists())

    def test_a_scratch_folder_is_removed_when_the_block_ends(self) -> None:
        with scratch_folder("block-") as folder:
            (folder / "file").write_text("x")
        self.assertFalse(folder.exists())
        with self.assertRaises(RuntimeError), scratch_folder("block-") as failed:
            raise RuntimeError("on purpose")
        self.assertFalse(failed.exists())

    def test_socket_folder_adapts_name_length_and_rejects_overlong_roots(self) -> None:
        import tests.core.temp_folders as tf  # noqa: PLC0415

        # Always verify the real socket_folder stays inside the 103-byte Unix socket limit.
        live = socket_folder(self, "sb-")
        self.assertLessEqual(len(f"{live}/bcs-12345678/s".encode()), 103)

        # Exercise all three compact name lengths (3, 2, 1) and the overlong refusal regardless of host TMPDIR depth.
        root = temp_folder(self, "sb-")
        base3 = root / "a"
        base2 = root / "aa"
        base1 = root / "aaa"
        base0 = root / "aaaa"
        for d in (base3, base2, base1, base0):
            d.mkdir()
        synthetic_limit = len(str(base3.resolve()).encode()) + 1 + 3 + len(tf._SOCKET_TAIL)
        with mock.patch.object(tf, "_SOCKET_PATH_LIMIT", synthetic_limit):
            for base, expected_name_len in ((base3, 3), (base2, 2), (base1, 1)):
                with mock.patch.dict(os.environ, {"BRIDGE_TEST_SOCKET_ROOT": str(base)}, clear=False):
                    folder = socket_folder(self)
                self.assertEqual(folder.parent, base.resolve())
                self.assertEqual(len(folder.name), expected_name_len)
                self.assertLessEqual(len(f"{folder}/bcs-12345678/s".encode()), synthetic_limit)
            with (
                mock.patch.dict(os.environ, {"BRIDGE_TEST_SOCKET_ROOT": str(base0)}, clear=False),
                self.assertRaises(RuntimeError),
            ):
                socket_folder(self)
