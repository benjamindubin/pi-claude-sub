"""The installed Claude Code gives the bridge what it relies on, with no model request: the model list, the plan's
usage, and the bridge's tool server connected before the first message."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "endpoint"), str(ROOT / "endpoint" / "core")]

import claude_connector  # noqa: E402

from tests.core.temp_folders import temp_folder  # noqa: E402
from tests.installed.sign_in import claude_environment, require_readable_sign_in  # noqa: E402

PRESENT = shutil.which("claude") is not None or os.path.exists(os.path.expanduser("~/.local/bin/claude"))
SDK = (ROOT / "node_modules" / "@anthropic-ai" / "claude-agent-sdk").is_dir()


def endpoint(*args: str, state: str) -> dict[str, Any]:
    out = subprocess.run(
        ["/usr/bin/python3", str(ROOT / "endpoint" / "endpoint.py"), *args],
        capture_output=True,
        text=True,
        timeout=180,
        env={**claude_environment(), "PI_CLAUDE_SUB_STATE_DIR": state},
        check=False,
    )
    return dict(json.loads(out.stdout.splitlines()[0]))


@unittest.skipUnless(PRESENT and SDK, "skipped: claude or the Agent SDK is not installed")
class InstalledClaudeTest(unittest.TestCase):
    def test_claude_code_reports_its_models_and_the_bridge_saves_them(self) -> None:
        require_readable_sign_in(self)
        state = str(temp_folder(self, "pcs-state-"))
        record = endpoint("models", "--refresh", state=state)
        self.assertEqual(record["source"], "cli")
        ids = [m["id"] for m in record["models"]]
        self.assertTrue(any(i.startswith("claude-opus-") for i in ids), ids)
        self.assertEqual(endpoint("models", state=state)["source"], "saved")

    def test_the_usage_command_answers_with_a_status_and_rows(self) -> None:
        state = str(temp_folder(self, "pcs-state-"))
        record = endpoint("usage", state=state)
        self.assertIn(record["status"], ("available", "unavailable"))
        if record["status"] == "available":
            for row in record["rows"]:
                self.assertEqual(row["windowMinutes"], 300 if row["id"] == "five-hour" else 10080, row)

    def test_the_worker_waits_for_the_bridge_tool_server_before_any_message(self) -> None:
        require_readable_sign_in(self)
        launch = claude_connector.production_launch()
        node = claude_connector.check_worker()
        name = str(temp_folder(self, "pcs-"))
        folder = Path(name)
        (folder / "cwd").mkdir()
        tools = [{"name": "read", "description": "Read a file.", "inputSchema": {"type": "object"}}]
        (folder / "tools.json").write_text(json.dumps(tools))
        sock = folder / "s"
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(sock))
        listener.listen(1)
        threading.Thread(target=listener.accept, daemon=True).start()
        options = {
            "pathToClaudeCodeExecutable": str(launch["exe"]),
            "tools": [],
            "strictMcpConfig": True,
            "mcpServers": {
                "pi": {
                    "type": "stdio",
                    "command": sys.executable,
                    "args": [str(ROOT / "endpoint/core/provider_mcp.py"), str(folder / "tools.json"), str(sock)],
                }
            },
            "allowedTools": ["mcp__pi__read"],
            "permissionMode": "dontAsk",
            "persistSession": False,
            "settingSources": [],
            "cwd": str(folder / "cwd"),
            "extraArgs": {"no-chrome": None, "disable-slash-commands": None},
        }
        env = claude_connector.native_env(launch, False, tool_wait=60)
        env["TMPDIR"] = claude_environment().get("TMPDIR", env["TMPDIR"])
        proc = subprocess.Popen(
            [str(node), str(claude_connector.WORKER)],
            cwd=str(folder / "cwd"),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(json.dumps({"type": "start", "options": options}) + "\n")
            proc.stdin.flush()
            deadline = time.monotonic() + 90
            events: list[dict[str, Any]] = []
            while time.monotonic() < deadline:
                line = proc.stdout.readline()
                if not line:
                    break
                event = json.loads(line)
                if event.get("type") == "worker":
                    events.append(event)
                    if event.get("event") in ("tools", "error"):
                        break
            proc.stdin.write(json.dumps({"type": "close"}) + "\n")
            proc.stdin.flush()
        finally:
            try:
                proc.wait(15)
            except subprocess.TimeoutExpired:
                proc.kill()
            listener.close()
        names = [e.get("event") for e in events]
        self.assertIn("tools", names, events)
        tools_event = next(e for e in events if e.get("event") == "tools")
        self.assertEqual(tools_event["servers"][0]["status"], "connected")
        self.assertGreaterEqual(tools_event["servers"][0]["tools"], 1)


if __name__ == "__main__":
    unittest.main()
