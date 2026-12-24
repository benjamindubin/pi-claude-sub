"""The tables in docs/reference.md that name model families agree with the connector's own tables, so a family Claude
Code adds or drops cannot leave the page out of date unnoticed."""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "endpoint"), str(ROOT / "endpoint" / "core")]

import claude_connector  # noqa: E402

REFERENCE = ROOT / "docs" / "reference.md"
# The contracts with other packages, the usage files among them, sit on their own page.
AUTHORS = ROOT / "docs" / "for-package-authors.md"
CHECKED = "checked against the code by `tests/unit/test_reference_tables.py`"


def docs_text() -> str:
    """The reference page and the page for package authors, one after the other."""
    return REFERENCE.read_text(encoding="utf-8") + "\n" + AUTHORS.read_text(encoding="utf-8")


def tables() -> list[tuple[int, str, list[list[str]]]]:
    """Every table on the page: its line number, its header row as written, and its body rows of stripped cells."""
    found = []
    lines = docs_text().splitlines()
    for at, line in enumerate(lines):
        if line.startswith("|") and at + 1 < len(lines) and lines[at + 1].startswith("|---"):
            rows = []
            for row in lines[at + 2 :]:
                if not row.startswith("|"):
                    break
                rows.append([cell.strip() for cell in row.strip().strip("|").split("|")])
            found.append((at, line, rows))
    return found


def table(header: str, first: str | None = None) -> tuple[list[list[str]], str]:
    """The table with this header row (and, when given, whose first column holds `first`), and the paragraph just
    above it."""
    lines = docs_text().splitlines()
    for at, line, rows in tables():
        if line == header and (first is None or any(row[0] == first for row in rows)):
            above: list[str] = []
            for text in reversed(lines[:at]):
                if not text.strip() and above:
                    break
                if text.strip():
                    above.insert(0, text)
            return rows, " ".join(above)
    raise AssertionError(f"docs/reference.md has no table headed {header}")


class Reads(dict):  # type: ignore[type-arg]
    """A rate_limits object that records every key the connector asks it for."""

    def __init__(self) -> None:
        super().__init__()
        self.asked: set[str] = set()

    def get(self, key: Any, default: Any = None) -> Any:
        self.asked.add(key)
        return super().get(key, default)


def fields_read() -> set[str]:
    """The rate_limits fields the connector reads for the usage rows and the pools."""
    limits = Reads()
    claude_connector.usage_rows({"rate_limits": limits}, [])
    claude_connector.usage_pools({"rate_limits": limits}, [])
    return limits.asked


def family_fields() -> list[str]:
    """The weekly limits of one model family, such as `seven_day_` and the family: every field read but the
    plan-wide windows and the model-scoped buckets."""
    return sorted(fields_read() - {"five_hour", "seven_day", "model_scoped"})


def family_rows() -> list[dict[str, Any]]:
    """The connector's usage row for each family limit, with a figure and one model of that family offered."""
    rows = []
    for field in family_fields():
        family = field.removeprefix("seven_day_")
        limits = {field: {"utilization": 10, "resets_at": None}}
        made = claude_connector.usage_rows({"rate_limits": limits}, [f"claude-{family}-example"])
        rows += made
    return rows


def code(cell: str) -> list[str]:
    """The values written in code font in a cell."""
    return re.findall(r"`([^`]+)`", cell)


class ReferenceTablesTest(unittest.TestCase):
    def test_the_limits_table_names_every_field_the_connector_reads_and_no_other(self) -> None:
        rows, above = table("| Limit | Applies to | Claude Code's field |")
        named = {field.removeprefix("rate_limits.") for row in rows for field in code(row[2])}
        self.assertEqual(named, fields_read())
        self.assertIn(CHECKED, above)

    def test_the_row_table_names_each_family_rows_id_and_scope(self) -> None:
        found, above = table("| Field | Value |", "`scope`")
        rows = {row[0]: row[1] for row in found}
        made = family_rows()
        self.assertTrue(made, "the connector makes a row for each family limit")
        self.assertEqual({row["id"] for row in made}, set(code(rows["`id`"])) - {"five-hour", "weekly", "weekly-"})
        self.assertEqual({row["scope"] for row in made}, set(code(rows["`scope`"])))
        self.assertIn(CHECKED, above)

    def test_the_files_table_names_the_overall_pool_and_each_family_pool(self) -> None:
        rows, above = table("| File | Pool | Models |")
        named = {cell[0] for row in rows if len(cell := code(row[0])) == 1}
        limits = {field: {"utilization": 10, "resets_at": None} for field in family_fields()}
        limits["seven_day"] = {"utilization": 10, "resets_at": None}
        models = [f"claude-{field.removeprefix('seven_day_')}-example" for field in family_fields()]
        pools = claude_connector.usage_pools({"rate_limits": limits}, models)
        self.assertEqual(named, {f"{pool['pool']}.json" for pool in pools})
        self.assertIn(CHECKED, above)

    def test_the_limit_names_table_is_the_connectors_table(self) -> None:
        rows, above = table("| `limit` | `limitName` |")
        named = {code(row[0])[0]: row[1] for row in rows}
        self.assertEqual(named, claude_connector.REFUSAL_WORDS["rateLimitType"])
        self.assertIn(CHECKED, above)

    def test_the_credit_reasons_table_is_the_connectors_table(self) -> None:
        rows, _ = table("| `extraUsageReason` | The message says |")
        named = {code(row[0])[0]: row[1] for row in rows}
        self.assertEqual(named, claude_connector.REFUSAL_WORDS["overageDisabledReason"])


if __name__ == "__main__":
    unittest.main()
