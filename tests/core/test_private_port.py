"""Every Node test file that loads the extension sets its own port before loading it.

This keeps those tests from reaching the package's default port, where a live endpoint may serve real sessions."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

from tests.core.temp_folders import temp_folder

TESTS = Path(__file__).resolve().parents[1]
# A test that loads the extension: an import of it, or its path handed to a child process.
LOADS = re.compile(r"extensions/index\.ts|\"extensions\",\s*\"index\.ts\"")
# The port setting, set in this process's environment or in a child's.
PORT = re.compile(r"_PORT`\]\s*(=|:)")


def without_port(root: Path) -> list[str]:
    """Each Node test file under `root` that loads the extension and never sets the port."""
    return [
        str(path.relative_to(root))
        for path in sorted(root.rglob("*.test.mjs"))
        if LOADS.search(text := path.read_text(encoding="utf-8")) and not PORT.search(text)
    ]


class PrivatePortTest(unittest.TestCase):
    def test_every_test_that_loads_the_extension_sets_its_own_port(self) -> None:
        self.assertEqual(without_port(TESTS), [])

    def test_the_scan_finds_a_test_that_loads_the_extension_without_a_port(self) -> None:
        folder = temp_folder(self, "port-scan-")
        load = 'const ext = await import("../../extensions/index.ts");\n'
        (folder / "a.test.mjs").write_text(load, encoding="utf-8")
        (folder / "b.test.mjs").write_text('process.env[`${ENV}_PORT`] = "9";\n' + load, encoding="utf-8")
        (folder / "c.test.mjs").write_text('spawn(node, [join(root, "extensions", "index.ts")]);\n', encoding="utf-8")
        (folder / "d.test.mjs").write_text("const x = 1;\n", encoding="utf-8")
        self.assertEqual(without_port(folder), ["a.test.mjs", "c.test.mjs"])


if __name__ == "__main__":
    unittest.main()
