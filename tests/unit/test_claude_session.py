"""Whole requests through the real endpoint and Claude connector, with a fake worker in place of the Node worker and
Claude Code. The fake answers each turn with a scripted stream of the events the SDK emits, so the connector's own
stream parse, failure handling and receipts run as they do for Claude Code. No model request is made."""

from __future__ import annotations

import base64
import contextlib
import http.client
import json
import os
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tests.core.support import TOOLS, Response, bound, user  # noqa: E402
from tests.core.temp_folders import scratch_folder, scratch_socket_folder  # noqa: E402

MODEL = "claude-haiku-5-5"

# Started by the connector as `<python> fake_worker.py` with the connector's replaced environment, so it finds its
# scripts and log beside itself. Each user line is a turn: the first script whose key appears in the text runs.
# A script event "CALL" calls Pi's `read` through the bridge's MCP server, as Claude Code would, and the turn then
# ends with the result as text; "HANG" waits until the worker is stopped.
FAKE_WORKER = r"""
import json, os, subprocess, sys, threading, time
HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = json.load(open(os.path.join(HERE, "scripts.json")))
LOG = open(os.path.join(HERE, "worker-log.jsonl"), "a")
OUT = threading.Lock()
mcp = None
HOLDER = '''
import os, sys, time

base, fd = sys.argv[1], int(sys.argv[2])
spill = os.open("fake-tool-result.txt", os.O_WRONLY | os.O_CREAT, 0o600, dir_fd=fd)
os.write(spill, b"fixture marker")
os.close(spill)
open(os.path.join(base, "holder-ready"), "w").close()
while os.path.isdir(base) and not os.path.exists(os.path.join(base, "release-project")):
    time.sleep(0.02)
'''

def emit(event):
    with OUT:
        sys.stdout.write(json.dumps(event) + "\n")
        sys.stdout.flush()

class Mcp:
    def __init__(self, server):
        self.proc = subprocess.Popen([server["command"], *server["args"]], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, text=True)
        self.n = 0
        self.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
        listed = self.request("tools/list", {})
        with OUT:
            LOG.write(json.dumps({"type": "mcp_tools", "tools": listed.get("tools")}) + "\n")
            LOG.flush()

    def request(self, method, params):
        self.n += 1
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params}) + "\n")
        self.proc.stdin.flush()
        for line in self.proc.stdout:
            reply = json.loads(line)
            if reply.get("id") == self.n:
                return reply.get("result") or {}
        return {}

def init():
    emit({"type": "system", "subtype": "init", "model": "claude-haiku-5-5", "tools": ["mcp__pi__read"]})

def call_read():
    usage = {"input_tokens": 10, "output_tokens": 2}
    emit({"type": "stream_event", "event": {"type": "message_start", "message": {"id": "m1", "model":
          "claude-haiku-5-5", "usage": usage}}})
    emit({"type": "stream_event", "event": {"type": "content_block_start", "index": 0, "content_block":
          {"type": "tool_use", "id": "toolu_fake1", "name": "mcp__pi__read", "input": {}}}})
    emit({"type": "stream_event", "event": {"type": "message_delta", "delta": {"stop_reason": "tool_use"},
          "usage": usage}})
    result = mcp.request("tools/call", {"name": "read", "arguments": {"path": "x.txt"},
                                        "_meta": {"claudecode/toolUseId": "toolu_fake1"}})
    with OUT:
        LOG.write(json.dumps({"type": "mcp_result", "content": result.get("content")}) + "\n")
        LOG.flush()
    text = "".join(c.get("text", "") for c in result.get("content") or [])
    emit({"type": "assistant", "message": {"id": "m2", "model": "claude-haiku-5-5",
          "content": [{"type": "text", "text": "GOT:" + text}]}})
    emit({"type": "result", "subtype": "success", "is_error": False, "result": "GOT:" + text})

def call_reads(gap):
    # One model request that asks for two reads. Claude Code sends the second call `gap` seconds after the first.
    usage = {"input_tokens": 10, "output_tokens": 2}
    ids = ["toolu_first", "toolu_second"]
    emit({"type": "stream_event", "event": {"type": "message_start", "message": {"id": "m1", "model":
          "claude-haiku-5-5", "usage": usage}}})
    for index, tool_id in enumerate(ids):
        emit({"type": "stream_event", "event": {"type": "content_block_start", "index": index, "content_block":
              {"type": "tool_use", "id": tool_id, "name": "mcp__pi__read", "input": {}}}})
    emit({"type": "stream_event", "event": {"type": "message_delta", "delta": {"stop_reason": "tool_use"},
          "usage": usage}})
    for number, tool_id in enumerate(ids):
        time.sleep(gap * number)
        mcp.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 100 + number, "method": "tools/call", "params":
            {"name": "read", "arguments": {"path": tool_id}, "_meta": {"claudecode/toolUseId": tool_id}}}) + "\n")
        mcp.proc.stdin.flush()

def turn(text):
    name = next((key for key in SCRIPTS if key in text), "default")
    for event in SCRIPTS[name]:
        if event == "INIT":
            init()
        elif event == "CALL":
            threading.Thread(target=call_read, daemon=True).start()
        elif isinstance(event, dict) and "CALLS" in event:
            threading.Thread(target=call_reads, args=(event["CALLS"],), daemon=True).start()
        elif event == "HANG":
            time.sleep(600)
        else:
            emit(event)

if os.path.exists(os.path.join(HERE, "cannot-start")):
    # As the real worker does without the Agent SDK, but with its input closed first, so the endpoint's write fails
    # before the reason arrives.
    os.close(0)
    time.sleep(0.3)
    emit({"type": "worker", "event": "error", "class": "startup", "reason": "the Agent SDK is not installed"})
    os._exit(2)

with OUT:
    LOG.write(json.dumps({"type": "environment", "max_mcp_output_tokens": os.environ.get("MAX_MCP_OUTPUT_TOKENS")})
              + "\n")
    LOG.flush()

for line in sys.stdin:
    with OUT:
        LOG.write(line)
        LOG.flush()
    message = json.loads(line)
    kind = message.get("type")
    if kind == "start":
        if os.path.exists(os.path.join(HERE, "hold-project")):
            fd = int(os.environ["PI_BRIDGE_CLAUDE_PROJECT_FD"])
            subprocess.Popen([sys.executable, "-c", HOLDER, HERE, str(fd)], pass_fds=(fd,), start_new_session=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        server = (message["options"].get("mcpServers") or {}).get("pi")
        if server:
            mcp = Mcp(server)
        emit({"type": "worker", "event": "ready", "sdk_version": "fake"})
    elif kind == "user" and message.get("priority") == "next":
        emit({"type": "command_lifecycle", "command_uuid": message["uuid"], "state": "queued"})
    elif kind == "user":
        text = message["text"] if isinstance(message["text"], str) else json.dumps(message["text"])
        threading.Thread(target=turn, args=(text,), daemon=True).start()
    elif kind == "close":
        break
"""

# The endpoint, with the worker and its Node replaced by the fake and this Python. Everything else is the package's.
LAUNCHER = r"""
import os, sys
from pathlib import Path
sys.path[:0] = [sys.argv[1] + "/endpoint", sys.argv[1] + "/endpoint/core"]
import claude_connector, provider_core
claude_connector.WORKER = Path(sys.argv[2])
claude_connector.check_worker = lambda: Path(sys.executable)
if os.environ.get("TEST_SETTLE_SECONDS"):
    provider_core.SETTLE_SECONDS = float(os.environ["TEST_SETTLE_SECONDS"])
raise SystemExit(provider_core.main(sys.argv[3:], [claude_connector.ClaudeConnector()]))
"""

INIT_TEXT = [
    "INIT",
    {"type": "assistant", "message": {"id": "m1", "model": MODEL, "content": [{"type": "text", "text": "HELLO"}]}},
    {"type": "result", "subtype": "success", "is_error": False, "result": "HELLO"},
]
SCRIPTS: dict[str, list[Any]] = {
    "SAY-HELLO": INIT_TEXT,
    "COMPACT": [
        "INIT",
        {
            "type": "system",
            "subtype": "compact_boundary",
            "compact_metadata": {"trigger": "auto", "pre_tokens": 190000},
        },
        "HANG",
    ],
    "AUTH-ERROR": [
        "INIT",
        {
            "type": "assistant",
            "error": "authentication_failed",
            "message": {
                "id": "m1",
                "model": "<synthetic>",
                "content": [{"type": "text", "text": "Invalid bearer token"}],
            },
        },
        {
            "type": "result",
            "subtype": "success",
            "is_error": True,
            "result": "Failed to authenticate. API Error: 401 Invalid bearer token",
        },
    ],
    "AUTH-RETRY": ["INIT"]
    + [
        {
            "type": "system",
            "subtype": "api_retry",
            "attempt": n,
            "max_retries": 10,
            "retry_delay_ms": 1000,
            "error_status": 401,
            "error": "authentication_failed",
        }
        for n in (1, 2)
    ]
    + ["HANG"],
    "CALL-READ": ["INIT", "CALL"],
    "CALL-TWO-READS": ["INIT", {"CALLS": 0.3}],
    "NO-MODEL": [
        "INIT",
        {
            "type": "result",
            "subtype": "success",
            "is_error": True,
            "result": "There's an issue with the selected model (claude-haiku-5-5). It may not exist or you may not"
            " have access to it.",
        },
    ],
    "default": INIT_TEXT,
}


class ClaudeEndpoint:
    def __init__(self, **env: str) -> None:
        self.env = env
        # The folder is removed only after the endpoint has exited (stop), also when it fails to start.
        self.folders = contextlib.ExitStack()
        self.root = self.folders.enter_context(scratch_folder("cs-"))
        self.socket_root = self.folders.enter_context(scratch_socket_folder("cs-sock-"))
        try:
            self.start()
        except BaseException:
            self.stop()
            raise

    def start(self) -> None:
        worker = self.root / "worker" / "fake_worker.py"
        worker.parent.mkdir()
        worker.write_text(FAKE_WORKER)
        (worker.parent / "scripts.json").write_text(json.dumps(SCRIPTS))
        self.worker_log = worker.parent / "worker-log.jsonl"
        (self.root / "launcher.py").write_text(LAUNCHER)
        fixture = self.root / "fixture"
        fixture.mkdir()
        self.projects = fixture / "claude-home" / ".claude" / "projects"
        claude = self.root / "claude"
        claude.write_text("#!/bin/sh\nexit 1\n")
        claude.chmod(0o755)
        marker = {"claude": str(claude), "base_url": "http://127.0.0.1:9", "api_key": "fixture-key"}
        (fixture / ".claude-provider-fixture").write_text(json.dumps(marker))
        self.state = self.root / "state"
        ready = self.root / "ready.json"
        argv = [
            sys.executable,
            str(self.root / "launcher.py"),
            str(ROOT),
            str(worker),
            "serve",
            "--port",
            "0",
            "--fixture",
            str(fixture),
            "--state-dir",
            str(self.state),
            "--session-root",
            str(self.root / "s"),
            "--socket-root",
            str(self.socket_root),
            "--ready-file",
            str(ready),
        ]
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PI_CLAUDE_SUB_CATALOG_DIR": str(self.root / "cat")}
        env.update(self.env)
        with (self.root / "endpoint.log").open("wb") as log:
            self.proc = subprocess.Popen(argv, env=env, stderr=log)  # nosec B603
        deadline = time.monotonic() + 20
        while not ready.exists():
            if self.proc.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError((self.root / "endpoint.log").read_text())
            time.sleep(0.02)
        self.port = int(json.loads(ready.read_text())["port"])

    def __enter__(self) -> ClaudeEndpoint:
        return self

    def __exit__(self, *_: object) -> None:
        self.stop()

    def stop(self) -> None:
        """Stop the endpoint and wait for it to exit, then remove its folder."""
        proc: subprocess.Popen[bytes] | None = getattr(self, "proc", None)
        if proc is not None and proc.poll() is None:
            proc.send_signal(signal.SIGINT)
            try:
                proc.wait(20)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        self.folders.close()

    def instance(self) -> str:
        """The endpoint's instance id, which a request from Pi's extension names in its path."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("GET", "/status")
            return str(json.loads(conn.getresponse().read())["instance"])
        finally:
            conn.close()

    def messages(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None, **headers: str
    ) -> Response:
        body = {"model": MODEL, "stream": True, "max_tokens": 1000, "messages": messages, "tools": tools or TOOLS}
        path = "/v1/messages"
        if headers.get("x-pi-extension") == "1":
            path = f"/_pi/instance/{self.instance()}{path}"
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        conn.request("POST", path, json.dumps(body), {"content-type": "application/json", **headers})
        response = conn.getresponse()
        if response.getheader("content-type") != "text/event-stream":
            return Response(response.status, [], json.loads(response.read() or b"null"))
        events: list[tuple[str, Any]] = []
        name = ""
        for raw in response:
            line = raw.decode().rstrip("\n")
            if line.startswith("event: "):
                name = line[7:]
            elif line.startswith("data: "):
                events.append((name, json.loads(line[6:])))
        return Response(response.status, events)

    def receipts(self, outcome: str, timeout: float = 15) -> list[dict[str, Any]]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            found = [json.loads(p.read_text()) for p in sorted((self.state / "receipts").glob("*.json"))]
            final = [r for r in found if r.get("outcome") == outcome]
            if final:
                return final
            time.sleep(0.1)
        raise AssertionError(f"no receipt with outcome {outcome}")

    def sent(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.worker_log.read_text().splitlines()]


class ClaudeSessionTest(unittest.TestCase):
    def test_a_project_reservation_failure_is_a_provider_error_and_cleans_up_before_start(self) -> None:
        with ClaudeEndpoint() as endpoint:
            endpoint.projects.parent.mkdir(parents=True)
            endpoint.projects.write_text("fixture file")
            response = endpoint.messages([user("SAY-HELLO")], **bound("c1", 1))
            self.assertEqual(response.status, 500)
            self.assertIn("did not start", response.error or "")
            (receipt,) = endpoint.receipts("error")
            self.assertIsNone(receipt["worker_pid"])
            self.assertFalse(Path(receipt["session_dir"]).exists())
            self.assertFalse(endpoint.worker_log.exists())
            self.assertEqual(endpoint.projects.read_text(), "fixture file")

    def test_close_keeps_a_project_locked_by_an_unreported_child_then_removes_it(self) -> None:
        with ClaudeEndpoint() as endpoint:
            worker_dir = endpoint.worker_log.parent
            (worker_dir / "hold-project").touch()
            release = worker_dir / "release-project"
            try:
                response = endpoint.messages([user("SAY-HELLO")], **bound("c1", 1))
                self.assertEqual(response.text, "HELLO", response.error)
                self.wait_for_file(worker_dir / "holder-ready")
                (project,) = endpoint.projects.iterdir()
                spill = project / "fake-tool-result.txt"
                conn = http.client.HTTPConnection("127.0.0.1", endpoint.port, timeout=10)
                try:
                    conn.request(
                        "POST",
                        f"/_pi/instance/{endpoint.instance()}/v1/conversation/cancel",
                        json.dumps({"conversation": "c1", "generation": 1, "reason": "abort"}),
                        {"content-type": "application/json"},
                    )
                    self.assertEqual(conn.getresponse().status, 200)
                finally:
                    conn.close()
                self.assertEqual(spill.read_text(), "fixture marker")
                self.assertTrue((project / ".pi-claude-sub-tool-project-v1").is_file())
            finally:
                release.touch()
            self.wait_for_file(project, present=False)

    def wait_for_file(self, path: Path, *, present: bool = True) -> None:
        deadline = time.monotonic() + 5
        while path.exists() != present and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(path.exists(), present, str(path))

    def test_a_worker_that_cannot_start_names_its_own_reason_not_the_closed_pipe(self) -> None:
        with ClaudeEndpoint() as endpoint:
            (endpoint.root / "worker" / "cannot-start").touch()
            # More than a pipe holds, so the write is still going when the worker closes its input.
            response = endpoint.messages([{"role": "user", "content": "word " * 60_000}])
        self.assertIn("the Agent SDK is not installed", json.dumps([response.body, response.events]))
        self.assertNotIn("Broken pipe", json.dumps([response.body, response.events]))

    def test_a_turn_streams_claude_codes_text_and_ends(self) -> None:
        with ClaudeEndpoint() as endpoint:
            response = endpoint.messages([user("SAY-HELLO")], **bound("c1", 1))
        self.assertEqual((response.text, response.stop_reason), ("HELLO", "end_turn"), response.error)

    def test_same_model_reconnect_still_sends_claudes_entire_history(self) -> None:
        with ClaudeEndpoint() as old:
            first = old.messages([user("SAY-HELLO")], **bound("same", 1))
            self.assertEqual(first.text, "HELLO", first.error)
            instance = old.instance()
        history = [
            user("Original user message. " + "é" * 240_000),
            {"role": "assistant", "content": [{"type": "text", "text": "HELLO"}]},
            user("SAY-HELLO"),
        ]
        with ClaudeEndpoint() as new:
            self.assertNotEqual(new.instance(), instance)
            replay = new.messages(history, **bound("same", 2))
            self.assertEqual(replay.text, "HELLO", replay.error)
            (sent,) = [row["text"] for row in new.sent() if row["type"] == "user"]
        self.assertIsInstance(sent, str)
        self.assertTrue(history[0]["content"] in sent)
        self.assertIn("SAY-HELLO", sent)

    def test_a_model_claude_code_does_not_know_ends_with_one_clear_error(self) -> None:
        with ClaudeEndpoint() as endpoint:
            response = endpoint.messages([user("NO-MODEL")], **bound("c1", 1))
            endpoint.receipts("model-rejected")
        self.assertIn(f"Claude Code does not offer the model {MODEL}", response.error or "")

    def test_claude_code_is_started_to_keep_no_session_file_and_read_no_settings(self) -> None:
        with ClaudeEndpoint() as endpoint:
            response = endpoint.messages([user("SAY-HELLO")], **bound("c1", 1))
            self.assertEqual(response.text, "HELLO", response.error)
            (start,) = [m for m in endpoint.sent() if m.get("type") == "start"]
        options = start["options"]
        self.assertIs(options["persistSession"], False)
        self.assertEqual(options["settingSources"], [])

    def test_a_compaction_by_claude_code_ends_the_turn_and_the_session_as_compacted(self) -> None:
        with ClaudeEndpoint() as endpoint:
            response = endpoint.messages([user("COMPACT")], **bound("c1", 1))
            self.assertIn("Claude Code compacted the conversation", response.error or "")
            (receipt,) = endpoint.receipts("compacted")
        self.assertEqual(receipt["compaction"], {"trigger": "auto", "pre_tokens": 190000})

    def test_an_authentication_error_result_ends_the_turn_with_the_sign_in_failure(self) -> None:
        with ClaudeEndpoint() as endpoint:
            response = endpoint.messages([user("AUTH-ERROR")], **bound("c1", 1))
            self.assertIn("authentication failure (authentication_failed)", response.error or "")
            (receipt,) = endpoint.receipts("auth-failed")
        self.assertEqual(receipt["auth_failure"]["code"], "authentication_failed")

    def test_a_sign_in_claude_code_keeps_retrying_ends_the_turn_without_waiting_for_its_retries(self) -> None:
        with ClaudeEndpoint() as endpoint:
            started = time.monotonic()
            response = endpoint.messages([user("AUTH-RETRY")], **bound("c1", 1))
            self.assertLess(time.monotonic() - started, 20)
            self.assertIn("/login", response.error or "")
            endpoint.receipts("auth-failed")

    def test_compaction_guidance_after_the_tool_results_reaches_claude_code_once_as_a_next_priority_message(
        self,
    ) -> None:
        guidance = "Context is at 82% of the window. Save a compaction note now."
        with ClaudeEndpoint() as endpoint:
            first = endpoint.messages([user("CALL-READ")], **bound("c1", 1))
            self.assertEqual(first.stop_reason, "tool_use", first.error)
            call = first.tool_uses[0]
            history = [
                user("CALL-READ"),
                {"role": "assistant", "content": [{**call, "input": {"path": "x.txt"}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call["id"], "content": "V-9"}]},
                user(guidance),
            ]
            second = endpoint.messages(history, **bound("c1", 2))
            self.assertEqual((second.text, second.stop_reason), ("GOT:V-9", "end_turn"), second.error)
            steers = [m for m in endpoint.sent() if m.get("type") == "user" and m.get("priority") == "next"]
        self.assertEqual([m["text"] for m in steers], [guidance])

    def test_a_response_ends_as_soon_as_pi_has_every_call_claude_asked_for(self) -> None:
        # With a wait far longer than the test allows, a response that still waited for more calls would be late.
        with ClaudeEndpoint(TEST_SETTLE_SECONDS="8") as endpoint:
            for name, count in (("CALL-READ", 1), ("CALL-TWO-READS", 2)):
                with self.subTest(name=name):
                    started = time.monotonic()
                    response = endpoint.messages([user(name)], **bound(name, 1))
                    took = time.monotonic() - started
                    self.assertEqual(response.stop_reason, "tool_use", response.error)
                    self.assertEqual(len(response.tool_uses), count)
                    self.assertLess(took, 6, f"the response took {took:.1f} s")

    def test_every_tool_is_declared_with_the_largest_result_size_claude_code_allows(self) -> None:
        other = {"name": "other", "description": "Another of Pi's tools.", "input_schema": {"type": "object"}}
        with ClaudeEndpoint() as endpoint:
            first = endpoint.messages([user("CALL-READ")], tools=[*TOOLS, other], **bound("sizes", 1))
            self.assertEqual(first.stop_reason, "tool_use", first.error)
            (listed,) = [m["tools"] for m in endpoint.sent() if m.get("type") == "mcp_tools"]
        # 500,000 is where Claude Code 2.1.319 caps the annotation.
        self.assertEqual(
            {tool["name"]: tool.get("_meta") for tool in listed},
            {tool["name"]: {"anthropic/maxResultSizeChars": 500_000} for tool in [*TOOLS, other]},
        )

    def test_claude_code_s_token_limit_does_not_cut_a_result_that_holds_an_image(self) -> None:
        with ClaudeEndpoint() as endpoint:
            response = endpoint.messages([user("SAY-HELLO")], **bound("tokens", 1))
            self.assertEqual(response.stop_reason, "end_turn", response.error)
            (limit,) = [m["max_mcp_output_tokens"] for m in endpoint.sent() if m.get("type") == "environment"]
        # Claude Code takes this limit, not the declared size, for a result with an image in it.
        self.assertEqual(limit, "500000")

    def test_large_user_attached_and_tool_result_images_cross_endpoint_and_real_mcp_bridge(self) -> None:
        large_png = base64.b64encode(
            base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
            )
            + b"\x00" * 16_000
        ).decode("ascii")
        # 1. User-attached >12 KiB PNG crosses HTTP -> ClaudeConnector -> worker stdin inline unchanged.
        with ClaudeEndpoint() as endpoint:
            attached = {
                "role": "user",
                "content": [
                    {"type": "text", "text": "SAY-HELLO"},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": large_png}},
                ],
            }
            response = endpoint.messages([attached], **bound("img-user", 1))
            self.assertEqual((response.text, response.stop_reason), ("HELLO", "end_turn"), response.error)
            (sent_user,) = [m["text"] for m in endpoint.sent() if m.get("type") == "user"]
        self.assertEqual(
            sent_user,
            [
                {"type": "text", "text": "SAY-HELLO\n"},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": large_png}},
            ],
        )

        # 2. Tool-result >12 KiB PNG crosses HTTP -> provider_core -> Unix socket -> real provider_mcp.py -> MCP client.
        with ClaudeEndpoint() as endpoint:
            first = endpoint.messages([user("CALL-READ")], **bound("img-tool", 1))
            self.assertEqual(first.stop_reason, "tool_use", first.error)
            call = first.tool_uses[0]
            history = [
                user("CALL-READ"),
                {"role": "assistant", "content": [{**call, "input": {"path": "x.txt"}}]},
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": call["id"],
                            "content": [
                                {"type": "text", "text": "Read image file [image/png]"},
                                {
                                    "type": "image",
                                    "source": {"type": "base64", "media_type": "image/png", "data": large_png},
                                },
                            ],
                        }
                    ],
                },
            ]
            second = endpoint.messages(history, **bound("img-tool", 2))
            self.assertEqual(
                (second.text, second.stop_reason), ("GOT:Read image file [image/png]", "end_turn"), second.error
            )
            (mcp_result,) = [m["content"] for m in endpoint.sent() if m.get("type") == "mcp_result"]
        self.assertEqual(
            mcp_result,
            [
                {"type": "text", "text": "Read image file [image/png]"},
                {"type": "image", "data": large_png, "mimeType": "image/png"},
            ],
        )


if __name__ == "__main__":
    unittest.main()
