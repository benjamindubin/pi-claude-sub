"""The CLI this bridge drives is installed and reports a version. It makes no model call."""

from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CLI = json.loads((ROOT / "bridge.json").read_text())["cli"]


@unittest.skipIf(shutil.which(CLI) is None, f"skipped: {CLI} is not installed")
class InstalledCliTest(unittest.TestCase):
    def test_the_cli_reports_a_version(self) -> None:
        path = shutil.which(CLI)
        assert path is not None
        result = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, r"\d+\.\d+\.\d+")


if __name__ == "__main__":
    unittest.main()
