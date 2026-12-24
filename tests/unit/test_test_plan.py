"""script/test-plan.json lists every Python test the pool runs. script/test-plan-write writes those targets from
unittest's discovery, so a test added without rewriting the plan fails here instead of never running."""

from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path

from tests.core.temp_folders import temp_folder

ROOT = Path(__file__).resolve().parents[2]


class TestPlanTest(unittest.TestCase):
    def test_the_plan_lists_exactly_the_tests_discovery_finds(self) -> None:
        done = subprocess.run(  # nosec B603 B607
            ["python3", "-B", str(ROOT / "script" / "test-plan-write"), "--check"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_a_class_imported_into_a_second_module_is_listed_and_counted_once(self) -> None:
        root = temp_folder(self, "plan-write-")
        (root / "script").mkdir()
        shutil.copy2(ROOT / "script" / "test-plan-write", root / "script" / "test-plan-write")
        plan = {"schema": "test-plan.v1", "jobs": [{"name": "core-py", "unittest": [], "python": ["python3", "-B"]}]}
        (root / "script" / "test-plan.json").write_text(json.dumps(plan), encoding="utf-8")
        core = root / "tests" / "core"
        core.mkdir(parents=True)
        (root / "tests" / "__init__.py").write_text("", encoding="utf-8")
        (core / "__init__.py").write_text("", encoding="utf-8")
        shared = (
            "import unittest\n\n\nclass Shared(unittest.TestCase):\n    def test_one(self) -> None:\n        pass\n"
        )
        (core / "test_a.py").write_text(shared, encoding="utf-8")
        own = (
            "import unittest\n\nfrom tests.core.test_a import Shared  # noqa: F401\n\n\nclass Own(unittest.TestCase):\n"
        )
        (core / "test_b.py").write_text(own + "    def test_two(self) -> None:\n        pass\n", encoding="utf-8")
        subprocess.run(  # nosec B603 B607
            ["python3", "-B", str(root / "script" / "test-plan-write")], cwd=root, timeout=120, check=True
        )
        job = json.loads((root / "script" / "test-plan.json").read_text(encoding="utf-8"))["jobs"][0]
        self.assertEqual(job["unittest"], ["tests.core.test_a.Shared", "tests.core.test_b.Own"])
        self.assertEqual(job["expect"], 2)

    def test_unit_py_excludes_host_only_classes_and_moves_them_to_unit_py_host(self) -> None:
        root = temp_folder(self, "plan-write-host-")
        (root / "script").mkdir()
        shutil.copy2(ROOT / "script" / "test-plan-write", root / "script" / "test-plan-write")
        plan = {
            "schema": "test-plan.v1",
            "jobs": [
                {"name": "unit-py", "unittest": [], "python": ["python3", "-B"], "sandbox": True},
                {"name": "unit-py-host", "unittest": [], "python": ["python3", "-B"]},
            ],
        }
        (root / "script" / "test-plan.json").write_text(json.dumps(plan), encoding="utf-8")
        unit = root / "tests" / "unit"
        unit.mkdir(parents=True)
        (root / "tests" / "__init__.py").write_text("", encoding="utf-8")
        (unit / "__init__.py").write_text("", encoding="utf-8")
        (unit / "test_plain.py").write_text(
            "import unittest\n\n\nclass PlainTest(unittest.TestCase):\n    def test_one(self) -> None:\n        pass\n",
            encoding="utf-8",
        )
        (unit / "test_claude_session.py").write_text(
            "import unittest\n\n\n"
            "class ClaudeSessionTest(unittest.TestCase):\n"
            "    def test_one(self) -> None:\n"
            "        pass\n",
            encoding="utf-8",
        )
        (unit / "test_bench.py").write_text(
            "import unittest\n\n\n"
            "class BridgeCatalogTest(unittest.TestCase):\n"
            "    def test_one(self) -> None:\n"
            "        pass\n",
            encoding="utf-8",
        )
        (unit / "test_claude_connector.py").write_text(
            "import unittest\n\n\n"
            "class NativeGroupTest(unittest.TestCase):\n"
            "    def test_one(self) -> None:\n"
            "        pass\n",
            encoding="utf-8",
        )
        expected_host = [
            "tests.unit.test_bench.BridgeCatalogTest",
            "tests.unit.test_claude_connector.NativeGroupTest",
            "tests.unit.test_claude_session.ClaudeSessionTest",
        ]
        subprocess.run(  # nosec B603 B607
            ["python3", "-B", str(root / "script" / "test-plan-write")], cwd=root, check=True
        )
        jobs = {job["name"]: job for job in json.loads((root / "script" / "test-plan.json").read_text("utf-8"))["jobs"]}
        self.assertEqual(jobs["unit-py"]["unittest"], ["tests.unit.test_plain.PlainTest"])
        self.assertEqual(jobs["unit-py"]["expect"], 1)
        self.assertIs(jobs["unit-py"]["sandbox"], True)
        self.assertEqual(jobs["unit-py-host"]["unittest"], expected_host)
        self.assertEqual(jobs["unit-py-host"]["expect"], 3)
        self.assertNotIn("sandbox", jobs["unit-py-host"])

        # Removing unit-py-host from the plan causes --check to fail and write to recreate it.
        plan_without_host = {
            "schema": "test-plan.v1",
            "jobs": [
                {
                    "name": "unit-py",
                    "unittest": ["tests.unit.test_plain.PlainTest"],
                    "python": ["python3", "-B"],
                    "sandbox": True,
                    "expect": 1,
                },
            ],
        }
        (root / "script" / "test-plan.json").write_text(
            json.dumps(plan_without_host, indent=2) + "\n", encoding="utf-8"
        )
        check_missing = subprocess.run(  # nosec B603 B607
            ["python3", "-B", str(root / "script" / "test-plan-write"), "--check"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(check_missing.returncode, 1)
        subprocess.run(  # nosec B603 B607
            ["python3", "-B", str(root / "script" / "test-plan-write")], cwd=root, check=True
        )
        recreated = json.loads((root / "script" / "test-plan.json").read_text("utf-8"))["jobs"]
        self.assertEqual([job["name"] for job in recreated], ["unit-py", "unit-py-host"])
        self.assertEqual(recreated[1]["unittest"], expected_host)
        self.assertEqual(recreated[1]["expect"], 3)
        self.assertNotIn("sandbox", recreated[1])

        # Removing the host-only test files succeeds without refusing and drops the empty split entry.
        for fname in ("test_claude_session.py", "test_bench.py", "test_claude_connector.py"):
            (unit / fname).unlink()
        subprocess.run(  # nosec B603 B607
            ["python3", "-B", str(root / "script" / "test-plan-write")], cwd=root, check=True
        )
        after_removal = json.loads((root / "script" / "test-plan.json").read_text("utf-8"))["jobs"]
        self.assertEqual([job["name"] for job in after_removal], ["unit-py"])
        self.assertEqual(after_removal[0]["unittest"], ["tests.unit.test_plain.PlainTest"])
        self.assertEqual(after_removal[0]["expect"], 1)


if __name__ == "__main__":
    unittest.main()
