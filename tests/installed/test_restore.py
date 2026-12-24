"""Pi restores a session saved on a Claude model the package's seed list does not name, once the saved list (the
last one Claude Code reported) has it. The installed Pi and Claude Code run in a throwaway agent folder; Pi answers
over RPC, so no model request is made."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "endpoint"), str(ROOT / "endpoint" / "core")]

import claude_connector  # noqa: E402

from tests.core.temp_folders import temp_folder  # noqa: E402
from tests.installed.sign_in import claude_environment, require_readable_sign_in  # noqa: E402

PI = shutil.which("pi")
CLAUDE = shutil.which("claude") or (
    os.path.expanduser("~/.local/bin/claude") if os.path.exists(os.path.expanduser("~/.local/bin/claude")) else None
)
SDK = (ROOT / "node_modules" / "@anthropic-ai" / "claude-agent-sdk").is_dir()


def session_file(path: Path, cwd: Path, model: str) -> None:
    """A Pi session whose last model is claude-sub/<model>."""
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
    now = int(time.time() * 1000)
    usage = {"input": 1, "output": 1, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 2}
    usage["cost"] = {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0}  # type: ignore[assignment]
    body: list[dict[str, Any]] = [
        {"type": "model_change", "provider": claude_connector.PROVIDER_ID, "modelId": model},
        {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": "hi"}], "timestamp": now}},
        {
            "type": "message",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "hi"}],
                "api": f"{claude_connector.PROVIDER_ID}-api",
                "provider": claude_connector.PROVIDER_ID,
                "model": model,
                "usage": usage,
                "stopReason": "stop",
                "timestamp": now,
            },
        },
    ]
    lines: list[dict[str, Any]] = [
        {
            "type": "session",
            "version": 3,
            "id": "01a1aaaa-0000-7000-8000-000000000001",
            "timestamp": stamp,
            "cwd": str(cwd),
        }
    ]
    parent = None
    for number, entry in enumerate(body, 1):
        lines.append({**entry, "id": f"e{number}", "parentId": parent, "timestamp": stamp})
        parent = f"e{number}"
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))


@unittest.skipUnless(PI and CLAUDE and SDK, "skipped: pi, claude or the Agent SDK is not installed")
class RestoreTest(unittest.TestCase):
    def test_a_session_on_a_model_beyond_the_seed_list_is_restored_on_that_model(self) -> None:
        # Without the sign-in, the refresh below falls back to the seed list, and the skip would give the wrong cause.
        require_readable_sign_in(self)
        name = str(temp_folder(self, "pcs-restore-"))
        home = Path(name)
        state, agent, cwd = home / "state", home / "agent", home / "cwd"
        for folder in (state, agent, cwd):
            folder.mkdir()
        # Pi's loader keeps its cache in TMPDIR too.
        env = {**claude_environment(), "PI_CLAUDE_SUB_STATE_DIR": str(state), "PI_CODING_AGENT_DIR": str(agent)}
        refreshed = subprocess.run(  # nosec B603
            ["/usr/bin/python3", str(ROOT / "endpoint" / "endpoint.py"), "models", "--refresh"],
            capture_output=True,
            text=True,
            timeout=180,
            env=env,
            check=False,
        )
        ids = [m["id"] for m in json.loads(refreshed.stdout.splitlines()[0])["models"]]
        seed_ids = {m["id"] for m in claude_connector.ClaudeConnector().seed_models()}
        beyond = [i for i in ids if i not in seed_ids]
        if not beyond:
            self.skipTest("Claude Code lists no model beyond the seed list")
        target = beyond[0]
        settings = {"packages": [str(ROOT)], "quietStartup": True}
        (agent / "settings.json").write_text(json.dumps(settings))
        session = home / "session.jsonl"
        session_file(session, cwd, target)
        # Use the saved catalog without starting a background refresh that can outlive Pi and recreate state
        # after fixture cleanup.
        env.update(PI_OFFLINE="1", PI_TELEMETRY="0", PI_CLAUDE_SUB_PORT="39981", PI_DELEGATED_RUN="1")
        proc = subprocess.Popen(  # nosec B603
            [str(PI), "-nc", "-nt", "--mode", "rpc", "--session", str(session)],
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        restored = None
        try:
            assert proc.stdin is not None and proc.stdout is not None  # nosec B101
            deadline = time.monotonic() + 90
            proc.stdin.write(json.dumps({"id": "state", "type": "get_state"}) + "\n")
            proc.stdin.flush()
            for line in proc.stdout:
                reply = json.loads(line)
                if reply.get("id") == "state":
                    restored = (reply.get("data") or {}).get("model", {}).get("id")
                    break
                if time.monotonic() > deadline:
                    break
        finally:
            proc.kill()
            proc.wait()
        self.assertEqual(restored, target, f"listed: {ids}")


if __name__ == "__main__":
    unittest.main()
