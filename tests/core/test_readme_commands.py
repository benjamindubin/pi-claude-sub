"""The README's table of setup's commands has a row for every option script/setup.mjs reads, and names none it does
not, so an option added later cannot go undocumented."""

from __future__ import annotations

import os
import re
import subprocess
import unittest
from pathlib import Path

from tests.core.support import ENV_PREFIX
from tests.core.temp_folders import temp_folder
from tests.core.test_setup import script

ROOT = Path(__file__).resolve().parents[2]
HEADER = "| Command or key | What it does |"


def readme_commands() -> list[str]:
    """The first cell of each row of the README's command tables, without its backticks."""
    lines = (ROOT / "README.md").read_text(encoding="utf-8").splitlines()
    rows = []
    for at, line in enumerate(lines):
        if line != HEADER:
            continue
        for row in lines[at + 2 :]:
            if not row.startswith("|"):
                break
            rows.append(row.split(" | ")[0].removeprefix("| ").strip("`"))
    return rows


class ReadmeCommandsTest(unittest.TestCase):
    def setup_options(self) -> set[str]:
        """Read the actual help text from the isolated checkout."""
        home = temp_folder(self, "help-")
        script(home / "npm", "exit 1")
        env = {
            **os.environ,
            "HOME": str(home),
            "PATH": f"{home}{os.pathsep}{os.environ['PATH']}",
            "PI_CODING_AGENT_DIR": str(home / "agent"),
            f"{ENV_PREFIX}_STATE_DIR": str(home / "state"),
            f"{ENV_PREFIX}_LAUNCH_AGENTS_DIR": str(home / "launch-agents"),
            f"{ENV_PREFIX}_LAUNCHCTL": str(home / "no-launchctl"),
            f"{ENV_PREFIX}_PORT": "0",
        }
        env.pop("XDG_STATE_HOME", None)
        result = subprocess.run(  # nosec B603
            [str(ROOT / "script" / "setup"), "--help"],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Usage:", result.stdout)
        return set(re.findall(r"--[a-z][a-z-]*", result.stdout))

    def test_every_setup_option_has_a_row_and_every_row_is_an_option(self) -> None:
        rows = readme_commands()
        self.assertIn("script/setup", rows)
        source = (ROOT / "endpoint/core/provider_core.py").read_text()
        for command, parser, option in (("usage", "usage", "--write"), ("serve", "run", "--service")):
            row = f"python3 endpoint/endpoint.py {command} {option}"
            self.assertIn(row, rows)
            self.assertIn(f'{parser}.add_argument("{option}"', source)
            rows.remove(row)
        for command in ("usage", "models"):
            row = f"python3 endpoint/endpoint.py {command}"
            self.assertIn(row, rows)
            self.assertIn(f'add_parser("{command}"', source)
            rows.remove(row)
        named = {word for row in rows for word in row.split() if word.startswith("--")}
        self.assertTrue(all(row.startswith("script/setup") for row in rows), rows)
        self.assertEqual(named, self.setup_options())

    def test_the_rows_are_phrases_alike(self) -> None:
        lines = (ROOT / "README.md").read_text(encoding="utf-8").splitlines()
        at = lines.index(HEADER)
        self.assertEqual(lines[at + 1], "|---|---|")
        cells = [row.split("|")[2].strip() for row in lines[at + 2 :] if row.startswith("|")]
        self.assertTrue(cells)
        self.assertTrue(all(cells), "every row needs a description")
        self.assertFalse(any(cell.endswith(".") for cell in cells), "no row ends with a period")


if __name__ == "__main__":
    unittest.main()
