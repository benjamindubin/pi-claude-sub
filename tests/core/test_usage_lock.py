"""The usage files' lock treats a record it cannot trust as stale, instead of failing."""

from __future__ import annotations

import json
import os
import sys
import unittest

from tests.core.support import ROOT
from tests.core.temp_folders import temp_folder

sys.path.insert(0, str(ROOT / "endpoint" / "core"))

import provider_core


class UsageLockTest(unittest.TestCase):
    def test_a_recorded_start_that_is_not_a_finite_number_makes_the_lock_stale(self) -> None:
        path = temp_folder(self, "usage-lock-") / "usage.lock"
        # A live process id, so only the start decides; JSON's bool and Python's NaN and infinity literals.
        for start in ("true", "NaN", "Infinity", "-Infinity"):
            with self.subTest(start=start):
                path.write_text(f'{{"pid": {os.getpid()}, "start": {start}}}', encoding="utf-8")
                with provider_core.usage_lock(path):
                    held = json.loads(path.read_text(encoding="utf-8"))
                    self.assertEqual(held["pid"], os.getpid())
                    self.assertIsInstance(held["start"], int)
                self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
