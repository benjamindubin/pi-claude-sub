"""script/bench's pieces that run without a model: the bridge arm's tools and the deadline on a child's output."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import subprocess
import sys
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from tests.core.temp_folders import temp_folder

ROOT = Path(__file__).resolve().parents[2]
_loader = importlib.machinery.SourceFileLoader("bench", str(ROOT / "script" / "bench"))
_spec = importlib.util.spec_from_loader("bench", _loader)
assert _spec is not None
bench = importlib.util.module_from_spec(_spec)
_loader.exec_module(bench)


class NewTaskTest(unittest.TestCase):
    """Each task builds a fixture with values no model can guess, and a script checks the answer."""

    def build(self, task: str) -> tuple[Path, dict[str, Any]]:
        folder = temp_folder(self, "bench-test-")
        work = folder / "work"
        return work, bench.fixture(task, work)

    def test_every_planned_task_is_offered(self) -> None:
        for task in ("read", "parallel-search", "fix-test", "read-50kb", "image"):
            self.assertIn(task, bench.TASKS)

    def test_read_and_the_50_kb_read_are_checked_by_their_hidden_code(self) -> None:
        for task in ("read", "read-50kb"):
            work, fx = self.build(task)
            (code,) = fx["expect"]
            text = "".join(p.read_text() for p in work.iterdir())
            self.assertIn(code, text)
            if task == "read-50kb":
                (big,) = list(work.iterdir())
                self.assertGreaterEqual(big.stat().st_size, 50_000)
                self.assertGreater(big.read_text().index(code), 45_000, "the code sits near the end")
            self.assertTrue(bench.correct(task, f"It is {code}.", fx["expect"], work))
            self.assertFalse(bench.correct(task, "I could not find it.", fx["expect"], work))

    def test_parallel_search_needs_both_values_from_two_files(self) -> None:
        work, fx = self.build("parallel-search")
        first, second = fx["expect"]
        holders = [p.name for p in work.iterdir() if first in p.read_text() or second in p.read_text()]
        self.assertEqual(len(holders), 2)
        self.assertGreaterEqual(len(list(work.iterdir())), 6)
        self.assertTrue(bench.correct("parallel-search", f"{first}\n{second}", fx["expect"], work))
        self.assertFalse(bench.correct("parallel-search", first, fx["expect"], work))

    def test_fix_test_is_correct_only_when_the_test_passes_afterwards(self) -> None:
        work, fx = self.build("fix-test")
        self.assertFalse(bench.correct("fix-test", "DONE", fx["expect"], work), "the fixture's test fails at first")
        source = (work / "calc.py").read_text().replace("a - b", "a + b")
        (work / "calc.py").write_text(source)
        self.assertTrue(bench.correct("fix-test", "DONE", fx["expect"], work))

    def test_the_image_task_shows_digits_only_the_picture_holds(self) -> None:
        work, fx = self.build("image")
        (digits,) = fx["expect"]
        image = work / "number.png"
        self.assertEqual(image.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
        self.assertNotIn(digits, "".join(fx["turns"]))
        self.assertTrue(bench.correct("image", f"The number is {digits}", fx["expect"], work))


class OutTest(unittest.TestCase):
    def test_reports_go_to_a_folder_in_the_current_folder_by_default(self) -> None:
        args = bench.parser().parse_args(["--task", "multi-turn", "--model", "m"])
        self.assertEqual(Path(args.out), Path(f"{bench.CONFIG['package']}-bench"))
        self.assertFalse(Path(args.out).is_absolute(), "relative, so it lands where the bench runs")
        self.assertIn("current folder", bench.parser().format_help())


class BridgeToolsTest(unittest.TestCase):
    def test_the_large_result_arm_offers_a_way_to_read_the_whole_result(self) -> None:
        tools = bench.bridge_tools("large-result")
        # Claude Code shows a preview and a file path; Pi's read tool reaches the rest, as Read does directly.
        self.assertEqual(tools, ["--tools", "fixture_blob,read"])

    def test_other_tasks_keep_pis_default_tools(self) -> None:
        self.assertEqual(bench.bridge_tools("multi-turn"), [])


def feed(arm: str, timed: list[tuple[float, dict[str, Any]]]) -> dict[str, Any]:
    """The tool report for recorded stream lines, each with the second it arrived."""
    log = bench.ToolLog(arm, 0.0)
    for at, record in timed:
        log.feed(record, at)
    return dict(log.report())


def claude_use(*ids: str) -> dict[str, Any]:
    blocks = [{"type": "tool_use", "id": i, "name": f"tool_{i}", "input": {}} for i in ids]
    return {"type": "assistant", "message": {"id": "m", "content": blocks}}


def claude_result(*ids: str) -> dict[str, Any]:
    blocks = [{"type": "tool_result", "tool_use_id": i, "content": "x"} for i in ids]
    return {"type": "user", "message": {"content": blocks}}


def pi_tool(kind: str, call: str, name: str) -> dict[str, Any]:
    return {"type": f"tool_execution_{kind}", "toolCallId": call, "toolName": name}


class ToolLogTest(unittest.TestCase):
    """Every tool call is logged with its name, order and times, and calls whose intervals intersect overlap."""

    def test_claude_calls_end_at_their_results_and_two_answered_together_overlap(self) -> None:
        report = feed(
            "claude",
            [
                (1.0, claude_use("a", "b")),
                (2.0, claude_result("a", "b")),
                (3.0, claude_use("c")),
                (4.0, claude_result("c")),
            ],
        )
        self.assertEqual(
            [(c["order"], c["name"]) for c in report["calls"]], [(1, "tool_a"), (2, "tool_b"), (3, "tool_c")]
        )
        self.assertEqual((report["calls"][2]["start"], report["calls"][2]["end"]), (3.0, 4.0))
        self.assertEqual(report["overlaps"], [[1, 2]])
        self.assertEqual(report["overlapping_calls"], 2)

    def test_pi_calls_run_one_after_another_do_not_overlap(self) -> None:
        report = feed(
            "pi",
            [
                (1.0, pi_tool("start", "t1", "read")),
                (2.0, pi_tool("end", "t1", "read")),
                (2.0, pi_tool("start", "t2", "bash")),
                (3.0, pi_tool("end", "t2", "bash")),
            ],
        )
        self.assertEqual(
            [(c["name"], c["start"], c["end"]) for c in report["calls"]], [("read", 1.0, 2.0), ("bash", 2.0, 3.0)]
        )
        self.assertEqual(report["overlaps"], [])
        self.assertEqual(report["overlapping_calls"], 0)


class LinesTest(unittest.TestCase):
    def test_a_child_that_stays_alive_and_prints_nothing_does_not_hold_the_read_past_its_deadline(self) -> None:
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"], stdout=subprocess.PIPE, text=True
        )
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        started = time.monotonic()
        records = bench.Lines(child).until(lambda _record: False, time.monotonic() + 0.5)
        self.assertEqual(records, [])
        self.assertLess(time.monotonic() - started, 5)

    def test_records_arrive_until_the_stop_record(self) -> None:
        script = "import json\nfor i in range(3): print(json.dumps({'n': i}), flush=True)\nimport time; time.sleep(30)"
        child = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        records = bench.Lines(child).until(lambda record: record["n"] == 1, time.monotonic() + 10)
        self.assertEqual(records, [{"n": 0}, {"n": 1}])

    def test_a_closed_output_ends_every_later_read_at_once(self) -> None:
        script = "import os, time\nos.close(1)\ntime.sleep(30)"
        child = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        lines = bench.Lines(child)
        self.assertEqual(lines.until(lambda _record: False, time.monotonic() + 10), [])
        started = time.monotonic()
        self.assertEqual(lines.until(lambda _record: False, time.monotonic() + 10), [])
        self.assertLess(time.monotonic() - started, 2)


class ToolLogPrecisionTest(unittest.TestCase):
    def test_calls_less_than_a_millisecond_apart_still_overlap(self) -> None:
        log = bench.ToolLog("pi", 0.0)
        start = {"type": "tool_execution_start", "toolCallId": "a", "toolName": "read"}
        log.feed(start, 1.0001)
        log.feed({**start, "toolCallId": "b"}, 1.0002)
        log.feed({"type": "tool_execution_end", "toolCallId": "a", "toolName": "read"}, 1.0003)
        log.feed({"type": "tool_execution_end", "toolCallId": "b", "toolName": "read"}, 1.0004)
        self.assertEqual(log.report()["overlaps"], [[1, 2]])


class TotalTimeTest(unittest.TestCase):
    """A run's total time ends at the last answer, so neither arm is charged for how its process ends."""

    def total(self, run: Any, answer: dict[str, Any]) -> float:
        scratch = temp_folder(self, "bench-total-")
        line = json.dumps(answer)
        body = f"import sys, time\nsys.stdin.readline()\nprint({line!r}, flush=True)\ntime.sleep(1)"
        real = subprocess.Popen

        def stand_in(_argv: list[str], **options: Any) -> Any:
            return real([sys.executable, "-c", body], **options)

        with mock.patch.object(bench.subprocess, "Popen", stand_in), mock.patch.object(bench, "ensure_catalog"):
            return float(run(scratch)["seconds"])

    def test_the_direct_arm_stops_the_clock_at_the_last_answer(self) -> None:
        end = {"type": "result"}
        self.assertLess(self.total(lambda s: bench.run_direct("read", "m", None, s, {"turns": ["hi"]}), end), 0.9)

    def test_the_bridge_arm_stops_the_clock_at_the_last_answer(self) -> None:
        end = {"type": "agent_settled"}
        self.assertLess(self.total(lambda s: bench.run_bridge("read", "m", None, s, {"turns": ["hi"]}, s), end), 0.9)


if __name__ == "__main__":
    unittest.main()


class BridgeCatalogTest(unittest.TestCase):
    """A bridge run starts in a fresh state folder, where the extension offers no model until the CLI's list is saved:
    the bench saves that list first, so Pi can resolve --model."""

    def test_the_bridge_arm_saves_the_model_list_before_it_starts_pi(self) -> None:
        scratch = temp_folder(self, "bench-catalog-")
        calls: list[Any] = []

        def seed(model: str, env: dict[str, Any]) -> None:
            calls.append(("seed", model, env[f"{bench.ENV}_STATE_DIR"]))

        def start(argv: list[str], **_: Any) -> Any:
            calls.append(("start", argv[0]))
            raise RuntimeError("stop here")

        with (
            mock.patch.object(bench, "ensure_catalog", side_effect=seed),
            mock.patch.object(bench.subprocess, "Popen", side_effect=start),
            self.assertRaises(RuntimeError),
        ):
            bench.run_bridge("read", "model-a", None, scratch, {"turns": ["hi"]}, scratch)
        self.assertEqual(calls[0], ("seed", "model-a", str(scratch / "state")))
        self.assertEqual(calls[1], ("start", "pi"))

    def test_a_failed_save_of_the_model_list_stops_the_run_with_its_reason_even_when_the_model_is_listed(self) -> None:
        listed = json.dumps({"provider": bench.PROVIDER, "source": "cli", "models": [{"id": "model-a"}]})
        failed = subprocess.CompletedProcess(
            [], 3, stdout=listed + "\n", stderr="pi-bridge: could not save the catalog: disk full\n"
        )
        with (
            mock.patch.object(bench.subprocess, "run", return_value=failed),
            self.assertRaisesRegex(SystemExit, r"exited 3\).*could not save the catalog: disk full"),
        ):
            bench.ensure_catalog("model-a", {})

    def test_a_model_the_cli_does_not_list_stops_the_run_with_a_clear_error(self) -> None:
        listed = json.dumps({"provider": bench.PROVIDER, "source": "cli", "models": [{"id": "model-b"}]})
        done = subprocess.CompletedProcess([], 0, stdout=listed + "\n", stderr="")
        with mock.patch.object(bench.subprocess, "run", return_value=done):
            with self.assertRaisesRegex(SystemExit, "model-a"):
                bench.ensure_catalog("model-a", {})
            bench.ensure_catalog("model-b", {})
