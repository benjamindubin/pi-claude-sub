"""Start the core's endpoint with the fake connector, and talk to it as Pi's Anthropic client does."""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from tests.core.temp_folders import scratch_folder, scratch_socket_folder

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
_CORE_DIR = str(ROOT / "endpoint" / "core")
if _CORE_DIR not in sys.path:
    sys.path.insert(0, _CORE_DIR)
import process_table  # noqa: E402

CONFIG = json.loads((ROOT / "bridge.json").read_text())
ENV_PREFIX = CONFIG["envPrefix"]
WIRE = ENV_PREFIX.lower()
MODEL = "fake-model"
TOOLS = [
    {"name": name, "description": f"Pi's {name} tool", "input_schema": {"type": "object"}}
    for name in ("read", "grep", "find", "ls", "bash", "edit", "write")
]


class Response:
    """One streamed response: its status, its SSE events in order, and what they add up to."""

    def __init__(
        self, status: int, events: list[tuple[str, Any]], body: Any = None, headers: dict[str, str] | None = None
    ) -> None:
        self.status = status
        self.events = events
        self.body = body
        # The response's headers, by lowercase name.
        self.headers = headers or {}

    def data(self, name: str) -> list[Any]:
        return [data for event, data in self.events if event == name]

    @property
    def text(self) -> str:
        return "".join(
            d["delta"].get("text", "") for d in self.data("content_block_delta") if d["delta"]["type"] == "text_delta"
        )

    @property
    def stop_reason(self) -> Any:
        deltas = [d for d in self.data("message_delta") if d.get("delta", {}).get("stop_reason")]
        return deltas[-1]["delta"]["stop_reason"] if deltas else None

    @property
    def tool_uses(self) -> list[dict[str, Any]]:
        blocks = [d["content_block"] for d in self.data("content_block_start")]
        return [b for b in blocks if b["type"] == "tool_use"]

    @property
    def usage(self) -> dict[str, Any]:
        deltas = [d for d in self.data("message_delta") if d.get("delta", {}).get("stop_reason")]
        return dict(deltas[-1]["usage"]) if deltas else {}

    @property
    def consumed(self) -> dict[str, Any]:
        deltas = [d for d in self.data("message_delta") if f"{WIRE}_consumed" in d]
        return dict(deltas[-1][f"{WIRE}_consumed"]) if deltas else {}

    @property
    def error(self) -> str | None:
        errors = self.data("error")
        if errors:
            return str(errors[-1]["error"]["message"])
        if isinstance(self.body, dict) and "error" in self.body:
            return str(self.body["error"]["message"])
        return None


class Endpoint:
    """The fake endpoint in a disposable folder. Use as a context manager."""

    def __init__(
        self,
        *,
        port: int = 0,
        exit_idle: float = 0.0,
        service: bool = False,
        env: dict[str, str] | None = None,
        state: str | Path = "state",
        sessions: str = "s",
        socket_root: Path | None = None,
        open_files: int | str | None = None,
        most_files: int | None = None,
    ) -> None:
        # How many files the endpoint may open when it starts, as the system or launchd hands it on, and the most that
        # it may allow itself. A text is what the shell makes of it, such as the hard limit.
        self.open_files = open_files
        self.most_files = most_files
        # The folder is removed only after the endpoint has exited (stop), also when it fails to start.
        self.folders = contextlib.ExitStack()
        self.root = self.folders.enter_context(scratch_folder("bc-"))
        self.socket_root = (
            Path(socket_root) if socket_root is not None else self.folders.enter_context(scratch_socket_folder("bct-"))
        )
        try:
            self.start(port=port, exit_idle=exit_idle, service=service, env=env, state=state, sessions=sessions)
        except BaseException:
            self.stop()
            raise

    def start(
        self,
        *,
        port: int,
        exit_idle: float,
        service: bool,
        env: dict[str, str] | None,
        state: str | Path,
        sessions: str,
    ) -> None:
        # A name is a folder of this endpoint's own; an absolute path is a state folder another endpoint may share.
        self.state = self.root / state
        self.log = self.root / "prompts.jsonl"
        (self.root / "fixture").mkdir()
        (self.root / "fixture" / ".fake-cli-fixture").write_text(json.dumps({"log": str(self.log)}))
        ready = self.root / "ready.json"
        argv = [
            sys.executable,
            str(HERE / "fake_endpoint.py"),
            "serve",
            "--port",
            str(port),
            "--fixture",
            str(self.root / "fixture"),
            "--state-dir",
            str(self.state),
            "--session-root",
            str(self.root / sessions),
            "--socket-root",
            str(self.socket_root),
            "--ready-file",
            str(ready),
            "--exit-idle",
            str(exit_idle),
        ]
        if service:
            argv.append("--service")
        if self.open_files is not None:
            limits = f'ulimit -S -n "{self.open_files}"'
            if self.most_files is not None:
                limits += f" && ulimit -H -n {self.most_files}"
            argv = ["/bin/sh", "-c", f'{limits} && exec "$@"', "sh", *argv]
        environment = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", **(env or {})}
        with (self.root / "endpoint.log").open("wb") as log:
            self.proc = subprocess.Popen(argv, env=environment, stderr=log)
        while not ready.exists():
            if self.proc.poll() is not None:
                log_text = (self.root / "endpoint.log").read_text()
                self.stop()
                raise RuntimeError(log_text)
            time.sleep(0.02)
        self.port = int(json.loads(ready.read_text())["port"])

    def __enter__(self) -> Endpoint:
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

    def connection(self, timeout: float = 60) -> http.client.HTTPConnection:
        return http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)

    def messages(
        self,
        messages: list[dict[str, Any]],
        *,
        headers: dict[str, str] | None = None,
        tools: list[dict[str, Any]] | None = None,
        model: str = MODEL,
        timeout: float = 60,
    ) -> Response:
        """POST /v1/messages and read the whole stream."""
        body = {"model": model, "stream": True, "max_tokens": 1000, "messages": messages, "tools": tools or []}
        conn = self.connection(timeout)
        path = "/v1/messages"
        if (headers or {}).get("x-pi-extension") == "1":
            path = f"/_pi/instance/{self.status()['instance']}{path}"
        conn.request("POST", path, json.dumps(body), {"content-type": "application/json", **(headers or {})})
        response = conn.getresponse()
        headers = {name.lower(): value for name, value in response.getheaders()}
        if response.getheader("content-type") != "text/event-stream":
            return Response(response.status, [], json.loads(response.read() or b"null"), headers)
        events: list[tuple[str, Any]] = []
        name = ""
        for raw in response:
            line = raw.decode().rstrip("\n")
            if line.startswith("event: "):
                name = line[7:]
            elif line.startswith("data: "):
                events.append((name, json.loads(line[6:])))
        conn.close()
        return Response(response.status, events, headers=headers)

    def post(self, path: str, body: Any) -> tuple[int, Any]:
        if path in ("/v1/drain", "/v1/hold", "/v1/conversation/cancel", "/v1/conversation/heartbeat"):
            path = f"/_pi/instance/{self.status()['instance']}{path}"
        conn = self.connection(10)
        conn.request("POST", path, json.dumps(body), {"content-type": "application/json"})
        response = conn.getresponse()
        return response.status, json.loads(response.read() or b"null")

    def get(self, path: str) -> tuple[int, Any]:
        conn = self.connection(10)
        conn.request("GET", path)
        response = conn.getresponse()
        return response.status, json.loads(response.read() or b"null")

    def status(self) -> dict[str, Any]:
        return dict(self.get("/status")[1])

    def prompts(self) -> list[dict[str, Any]]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def receipts(self) -> list[dict[str, Any]]:
        folder = self.state / "receipts"
        return [json.loads(p.read_text()) for p in sorted(folder.glob("*.json"))] if folder.exists() else []

    def wait_for(self, check: Any, timeout: float | None = None) -> Any:
        deadline = None if timeout is None else time.monotonic() + timeout
        while deadline is None or time.monotonic() < deadline:
            value = check()
            if value:
                return value
            time.sleep(0.05)
        return check()


def user(text: str) -> dict[str, Any]:
    return {"role": "user", "content": text}


def bound(conversation: str, generation: int, **extra: str) -> dict[str, str]:
    """Headers of a request that Pi's extension binds to a conversation."""
    return {
        "x-pi-extension": "1",
        "x-pi-conversation": conversation,
        "x-pi-generation": str(generation),
        **extra,
    }


def process_state(pid: int) -> str:
    """Process `pid`'s state letters without invoking setuid `/bin/ps`, empty when gone. A state that starts with Z
    is a zombie: the process has exited and only waits for its parent to collect it."""
    return process_table.process_state(pid)


def pid_alive(pid: int) -> bool:
    """Whether process `pid` still runs: answers `os.kill(pid, 0)` and is not a zombie."""
    return process_table.process_alive(pid)
