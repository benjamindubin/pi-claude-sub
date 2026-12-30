"""Run the installed Claude worker against an in-process API using a disposable home and a dummy tool result."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import RemoteDisconnected
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from tests.core.support import Endpoint, bound, pid_alive, user
from tests.installed.sign_in import claude_environment
from tests.installed.test_claude_installed import PRESENT, SDK

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "endpoint"))

import claude_connector  # noqa: E402

MODEL = "claude-sonnet-4-6"
TOOLS = [{"name": "read", "description": "Read the fixture.", "input_schema": {"type": "object"}}]
MARKER = "fixture-relay-marker-432-not-a-credential"
# Longer than the 500,000 characters the bridge declares for each tool, so Claude Code saves it to a file.
RESULT = MARKER + " " + "x " * 260_000


class SpillEndpoint(Endpoint):
    def __init__(self, upstream_port: int, *, long_path: bool = False, fixture: Path | None = None) -> None:
        self.upstream_port = upstream_port
        self.long_path = long_path
        self.shared_fixture = fixture
        super().__init__()

    def start(self, **_: Any) -> None:
        self.state = self.root / "state"
        self.fixture = self.shared_fixture or self.root / "fixture"
        if self.shared_fixture is None:
            self.fixture.mkdir()
            (self.fixture / ".claude-provider-fixture").write_text(
                json.dumps(
                    {
                        "claude": str(claude_connector.find_claude()),
                        "base_url": f"http://127.0.0.1:{self.upstream_port}",
                        "api_key": "fixture-key-not-live",
                    }
                )
            )
        self.home = self.fixture / "claude-home"
        sessions = self.root / ("é-🤝-" + "p" * 140 if self.long_path else "s")
        ready = self.root / "ready.json"
        argv = [
            sys.executable,
            str(ROOT / "endpoint" / "endpoint.py"),
            "serve",
            "--port",
            "0",
            "--fixture",
            str(self.fixture),
            "--state-dir",
            str(self.state),
            "--session-root",
            str(sessions),
            "--socket-root",
            str(self.socket_root),
            "--ready-file",
            str(ready),
        ]
        env = {
            **claude_environment(),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PI_CLAUDE_SUB_CATALOG_DIR": str(self.root / "cat"),
        }
        with (self.root / "endpoint.log").open("wb") as log:
            self.proc = subprocess.Popen(argv, env=env, stderr=log)  # nosec B603
        self.assert_ready(ready)

    def assert_ready(self, ready: Path) -> None:
        deadline = time.monotonic() + 20
        while not ready.exists():
            if self.proc.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError((self.root / "endpoint.log").read_text())
            time.sleep(0.02)
        self.port = int(json.loads(ready.read_text())["port"])


class FixtureAPI(ThreadingHTTPServer):
    def __init__(self, pause: bool) -> None:
        self.home: Path | None = None
        self.pause = pause
        self.tool_result_received = threading.Event()
        self.result_content: Any = None
        self.allow_reply = threading.Event()
        self.spill: Path | None = None
        self.spill_checked = False
        super().__init__(("127.0.0.1", 0), Handler)


class Handler(BaseHTTPRequestHandler):
    server: FixtureAPI

    def log_message(self, *_: Any) -> None:
        pass

    def do_POST(self) -> None:
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.headers.get("x-api-key") != "fixture-key-not-live":
            self.send_error(401)
            return
        if self.path.startswith("/v1/messages/count_tokens"):
            # About four characters a token, so that Claude Code's token limit for a tool result can act.
            count = {"input_tokens": int(self.headers["Content-Length"]) // 4}
            self.reply(json.dumps(count).encode(), "application/json")
            return
        if self.path.split("?", 1)[0] != "/v1/messages":
            self.send_error(404)
            return
        result = next(
            (
                block
                for message in request.get("messages", [])
                for block in message.get("content", [])
                if isinstance(block, dict) and block.get("type") == "tool_result"
            ),
            None,
        )
        if result is not None:
            # Inspect only the dummy file in this fixture. The model request does not point at owner data.
            match = re.search(r"(/[^\s<>]+/tool-results/[^\s<>]+\.(?:txt|json))", str(result["content"]))
            if match and self.server.home is not None:
                spill = Path(match.group(1)).resolve()
                if self.server.home.resolve() in spill.parents:
                    self.server.spill = spill
                    self.server.spill_checked = spill.is_file() and MARKER.encode() in spill.read_bytes()
            self.server.result_content = result["content"]
            self.server.tool_result_received.set()
            if self.server.pause:
                self.server.allow_reply.wait(20)
                return
        is_tool = result is None
        block = (
            {"type": "tool_use", "id": "toolu_fixture", "name": "mcp__pi__read", "input": {}}
            if is_tool
            else {"type": "text", "text": ""}
        )
        delta = {"type": "input_json_delta", "partial_json": "{}"} if is_tool else {"type": "text_delta", "text": "OK"}
        events: list[tuple[str, dict[str, Any]]] = [
            (
                "message_start",
                {
                    "message": {
                        "id": f"msg_{int(is_tool)}",
                        "type": "message",
                        "role": "assistant",
                        "model": MODEL,
                        "content": [],
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {"input_tokens": 20, "output_tokens": 1},
                    }
                },
            ),
            ("content_block_start", {"index": 0, "content_block": block}),
            ("content_block_delta", {"index": 0, "delta": delta}),
            ("content_block_stop", {"index": 0}),
            (
                "message_delta",
                {
                    "delta": {"stop_reason": "tool_use" if is_tool else "end_turn", "stop_sequence": None},
                    "usage": {"output_tokens": 6},
                },
            ),
            ("message_stop", {}),
        ]
        stream = "".join(f"event: {name}\ndata: {json.dumps(dict(type=name, **data))}\n\n" for name, data in events)
        self.reply(stream.encode(), "text/event-stream")

    def reply(self, payload: bytes, content_type: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


@unittest.skipUnless(PRESENT and SDK, "skipped: claude or the Agent SDK is not installed")
class InstalledToolResultCleanupTest(unittest.TestCase):
    def test_tool_result_absent_after_normal_completion(self) -> None:
        self.exercise("complete")

    def test_tool_result_absent_after_interruption(self) -> None:
        self.exercise("interrupt")

    def test_tool_result_absent_after_sigkill(self) -> None:
        self.exercise("kill")

    def test_tool_result_absent_after_sigkill_with_a_long_unicode_working_directory(self) -> None:
        self.exercise("kill", long_path=True)

    def test_endpoint_restart_sweeps_only_dead_runs_that_reserved_their_projects(self) -> None:
        self.exercise("crash")

    def exercise(self, ending: str, *, long_path: bool = False) -> None:
        with FixtureAPI(pause=ending != "complete") as api:
            thread = threading.Thread(target=api.serve_forever, daemon=True)
            thread.start()
            try:
                self.run_session(ending, api, long_path=long_path)
            finally:
                api.allow_reply.set()
                api.shutdown()
                thread.join()

    def run_session(self, ending: str, api: FixtureAPI, *, long_path: bool) -> None:
        endpoint = SpillEndpoint(api.server_address[1], long_path=long_path)
        with endpoint:
            api.home = endpoint.home
            sibling = endpoint.home / ".claude" / "projects" / "existing-project" / "saved.jsonl"
            sibling.parent.mkdir(parents=True)
            sibling.write_text("owner history fixture")
            settings = endpoint.home / ".claude" / "settings.json"
            settings.write_text("{}\n")
            prompt = user("Read the fixture and reply OK.")
            first_headers = {"x-pi-extension": "1"} if ending == "complete" else bound("spill", 1)
            next_headers = first_headers if ending == "complete" else bound("spill", 2)
            first = endpoint.messages([prompt], headers=first_headers, tools=TOOLS, model=MODEL, timeout=20)
            self.assertEqual(first.stop_reason, "tool_use", first.error)
            (call,) = first.tool_uses
            messages = [
                prompt,
                {"role": "assistant", "content": [call]},
                {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": call["id"], "content": RESULT}],
                },
            ]
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(
                    endpoint.messages, messages, headers=next_headers, tools=TOOLS, model=MODEL, timeout=25
                )
                try:
                    self.assertTrue(api.tool_result_received.wait(15), "the fixture API did not receive a tool result")
                    self.assertTrue(api.spill_checked, "the installed Claude did not put the dummy in a spill file")
                    if ending == "interrupt":
                        code, canceled = endpoint.post(
                            "/v1/conversation/cancel",
                            {
                                "conversation": "spill",
                                "generation": 2,
                                "reason": "abort",
                            },
                        )
                        self.assertEqual(code, 200)
                        self.assertEqual(len(canceled["canceled"]), 1)
                    elif ending in ("kill", "crash"):
                        worker, native = self.fixture_groups(endpoint)
                        if ending == "crash":
                            assert api.spill is not None
                            self.exercise_startup_sweep(endpoint, worker, native, api.spill)
                        else:
                            os.killpg(native, signal.SIGKILL)
                            os.killpg(worker, signal.SIGKILL)
                    try:
                        result = pending.result(timeout=25)
                    except RemoteDisconnected:
                        self.assertIn(ending, ("interrupt", "crash"))
                    else:
                        if ending == "complete":
                            self.assertEqual((result.text, result.stop_reason), ("OK", "end_turn"), result.error)
                finally:
                    api.allow_reply.set()
            if ending != "crash":
                self.assertTrue(endpoint.wait_for(lambda: not endpoint.status()["sessions"]))
            if ending in ("kill", "crash"):
                self.assertFalse(pid_alive(worker))
                self.assertFalse(pid_alive(native))
            assert api.spill is not None
            self.assertFalse(api.spill.exists(), "a tool result survived inside Claude's projects folder")
            for path in (endpoint.home / ".claude").rglob("*"):
                if path.is_file():
                    self.assertNotIn(MARKER.encode(), path.read_bytes(), f"dummy marker in {path.name}")
            self.assertEqual(sibling.read_text(), "owner history fixture")
            self.assertEqual(settings.read_text(), "{}\n")

    def fixture_groups(self, endpoint: SpillEndpoint) -> tuple[int, int]:
        (session,) = endpoint.status()["sessions"]
        worker, native = int(session["worker_pid"]), int(session["native_pid"])
        for pid, parent in ((worker, endpoint.proc.pid), (native, worker)):
            fields = subprocess.check_output(["/bin/ps", "-o", "ppid=,pgid=", "-p", str(pid)], text=True).split()
            self.assertEqual([int(value) for value in fields], [parent, pid])
        return worker, native

    def exercise_startup_sweep(self, endpoint: SpillEndpoint, worker: int, native: int, spill: Path) -> None:
        with SpillEndpoint(endpoint.upstream_port, fixture=endpoint.fixture):
            self.assertTrue(spill.exists(), "startup removed a live endpoint's project")
        # Suspend these fixture processes so their graceful exit cannot remove the spill as a side effect.
        os.killpg(native, signal.SIGSTOP)
        try:
            os.killpg(worker, signal.SIGSTOP)
            try:
                endpoint.proc.kill()
                self.assertEqual(endpoint.proc.wait(timeout=10), -signal.SIGKILL)
            finally:
                os.killpg(worker, signal.SIGKILL)
            self.assertTrue(endpoint.wait_for(lambda: not pid_alive(worker)))
            with SpillEndpoint(endpoint.upstream_port, fixture=endpoint.fixture):
                self.assertTrue(spill.exists(), "startup removed a project whose Claude process was still alive")
        finally:
            os.killpg(native, signal.SIGKILL)
        self.assertTrue(endpoint.wait_for(lambda: not pid_alive(native)))
        self.assertTrue(spill.exists(), "the spill must survive until the replacement endpoint starts")
        with SpillEndpoint(endpoint.upstream_port, fixture=endpoint.fixture):
            self.assertFalse(spill.exists(), "the replacement endpoint left an abandoned tool result")
