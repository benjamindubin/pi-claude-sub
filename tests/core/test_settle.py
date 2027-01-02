"""How long a response that hands Pi tool calls waits for more parallel calls before it ends."""

from __future__ import annotations

import json
import sys
import time
import unittest
from pathlib import Path
from typing import Any

from tests.core.support import TOOLS, Endpoint, bound, user

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "endpoint" / "core"))

import provider_core


def timed_stream(endpoint: Endpoint, prompt: str, conversation: str = "c1") -> tuple[list[str], float]:
    """The tool names one response hands Pi, and the seconds from its last tool call's end to the response's end."""
    body = {"model": "fake-model", "stream": True, "max_tokens": 1000, "messages": [user(prompt)], "tools": TOOLS}
    conn = endpoint.connection(60)
    path = f"/_pi/instance/{endpoint.status()['instance']}/v1/messages"
    conn.request("POST", path, json.dumps(body), {"content-type": "application/json", **bound(conversation, 1)})
    response = conn.getresponse()
    names: list[str] = []
    name, last_call, ended = "", 0.0, 0.0
    for raw in response:
        line = raw.decode().rstrip("\n")
        if line.startswith("event: "):
            name = line[7:]
        elif line.startswith("data: "):
            data: Any = json.loads(line[6:])
            block = data.get("content_block") or {}
            if name == "content_block_start" and block.get("type") == "tool_use":
                names.append(block["name"])
            if name == "content_block_stop" and names:
                last_call = time.monotonic()
            if name == "message_stop":
                ended = time.monotonic()
    conn.close()
    if not names or last_call <= 0.0:
        raise AssertionError("stream ended without handing off a tool_use block")
    if ended <= 0.0:
        raise AssertionError("stream ended without message_stop")
    return names, ended - last_call


class SettleRuleTest(unittest.TestCase):
    def connector(self, concurrent_calls: str) -> provider_core.Connector:
        cli = provider_core.Connector()
        cli.concurrent_calls = concurrent_calls
        return cli

    def test_a_cli_that_runs_only_read_only_calls_together_ends_the_response_after_any_other_call(self) -> None:
        cli = self.connector("read-only")
        for handed in (["bash"], ["edit"], ["write"], ["read", "bash"]):
            with self.subTest(handed=handed):
                self.assertEqual(provider_core.settle_seconds(handed, cli), 0.0)
        for handed in (["read"], ["grep", "find", "ls"]):
            with self.subTest(handed=handed):
                self.assertEqual(provider_core.settle_seconds(handed, cli), provider_core.SETTLE_SECONDS)

    def test_a_cli_that_may_run_any_calls_together_waits_after_every_call(self) -> None:
        cli = self.connector("any")
        for handed in (["bash"], ["edit"], ["write"], ["read"]):
            with self.subTest(handed=handed):
                self.assertEqual(provider_core.settle_seconds(handed, cli), provider_core.SETTLE_SECONDS)

    def test_a_cli_that_runs_no_calls_together_ends_the_response_after_every_call(self) -> None:
        cli = self.connector("none")
        for handed in (["read"], ["grep", "find", "ls"], ["bash"], ["edit"], ["write"], ["read", "bash"]):
            with self.subTest(handed=handed):
                self.assertEqual(provider_core.settle_seconds(handed, cli), 0.0)

    def test_a_connector_that_says_nothing_keeps_the_wait(self) -> None:
        self.assertEqual(provider_core.Connector.concurrent_calls, "any")

    def test_timed_stream_rejects_a_stream_that_closes_without_message_stop(self) -> None:
        class TruncatedResponse:
            def __iter__(self) -> Any:
                return iter(
                    [
                        b"event: content_block_start\n",
                        b'data: {"content_block": {"type": "tool_use", "name": "read"}}\n',
                        b"event: content_block_stop\n",
                        b"data: {}\n",
                    ]
                )

        class FakeConn:
            def request(self, *_args: Any, **_kwargs: Any) -> None:
                pass

            def getresponse(self) -> TruncatedResponse:
                return TruncatedResponse()

            def close(self) -> None:
                pass

        class FakeEndpoint:
            def connection(self, _timeout: int) -> FakeConn:
                return FakeConn()

            def status(self) -> dict[str, str]:
                return {"instance": "test"}

        with self.assertRaises(AssertionError):
            timed_stream(FakeEndpoint(), "CMD:TOOL read {}")  # type: ignore[arg-type]


class AskedRuleTest(unittest.TestCase):
    """A connector that says which calls a model request made ends the wait once Pi has all of them."""

    def setUp(self) -> None:
        self.cli = provider_core.Connector()
        self.cli.concurrent_calls = "read-only"

    def wait(self, handed: dict[str, str], asked: set[str]) -> float:
        return provider_core.settle_seconds(list(handed.values()), self.cli, bool(asked) and asked <= set(handed))

    def test_nothing_more_can_arrive_once_every_asked_call_is_handed_over(self) -> None:
        self.assertEqual(self.wait({"a": "read"}, {"a"}), 0.0)
        self.assertEqual(self.wait({"a": "read", "b": "grep"}, {"a", "b"}), 0.0)

    def test_a_missing_or_unknown_call_keeps_the_wait(self) -> None:
        self.assertEqual(self.wait({"a": "read"}, {"a", "b"}), provider_core.SETTLE_SECONDS)
        self.assertEqual(self.wait({"a": "read"}, set()), provider_core.SETTLE_SECONDS)


class SettleTest(unittest.TestCase):
    def test_a_call_to_a_tool_that_is_not_read_only_ends_the_response_at_once(self) -> None:
        for tool in ("bash", "edit", "write"):
            with self.subTest(tool=tool), Endpoint() as endpoint:
                names, gap = timed_stream(endpoint, f"CMD:TOOL {tool} {{}}")
                self.assertEqual(names, [tool])
                self.assertGreaterEqual(gap, 0.0)
                self.assertLess(gap, 0.15, f"the response waited {gap:.3f} s after a call to {tool}")

    def test_after_a_call_to_a_read_only_tool_the_response_still_waits_for_parallel_calls(self) -> None:
        with Endpoint() as endpoint:
            names, gap = timed_stream(endpoint, 'CMD:TOOL read {"path": "a"}')
            self.assertEqual(names, ["read"])
            self.assertGreaterEqual(gap, 0.25, f"the response waited only {gap:.3f} s after a read")

    def test_with_concurrent_calls_none_even_a_read_only_call_ends_the_response_at_once(self) -> None:
        with Endpoint(env={"FAKE_CONCURRENT_CALLS": "none"}) as endpoint:
            names, gap = timed_stream(endpoint, 'CMD:TOOL read {"path": "a"}')
            self.assertEqual(names, ["read"])
            self.assertGreaterEqual(gap, 0.0)
            self.assertLess(gap, 0.15, f"the response waited {gap:.3f} s after a read under concurrent_calls='none'")

    def test_after_a_call_to_a_tool_that_the_connector_lets_run_together_the_response_waits_too(self) -> None:
        with Endpoint(env={"FAKE_PARALLEL_TOOLS": "bash"}) as endpoint:
            names, gap = timed_stream(endpoint, "CMD:TOOL bash {}")
            self.assertEqual(names, ["bash"])
            self.assertGreaterEqual(gap, 0.25, f"the response waited only {gap:.3f} s after a shell call")
            _names, gap = timed_stream(endpoint, "CMD:TOOL edit {}", "c2")
            self.assertLess(gap, 0.15, f"the response waited {gap:.3f} s after an edit")

    def test_the_cli_learns_which_tools_may_run_together(self) -> None:
        reads = ["read", "grep", "find", "ls"]
        for added, marked in (("", reads), ("bash,web_search", [*reads, "bash"])):
            with self.subTest(added=added), Endpoint(env={"FAKE_PARALLEL_TOOLS": added}) as endpoint:
                answer = endpoint.messages([user("CMD:PARALLEL")], tools=TOOLS)
                self.assertEqual(json.loads(answer.text), marked)

    def test_parallel_reads_reach_pi_in_one_response(self) -> None:
        with Endpoint() as endpoint:
            names, _gap = timed_stream(endpoint, "CMD:TOOLS 3")
            self.assertEqual(names, ["read", "read", "read"])


if __name__ == "__main__":
    unittest.main()
