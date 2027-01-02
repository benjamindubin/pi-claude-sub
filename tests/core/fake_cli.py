#!/usr/bin/env python3
"""A stand-in CLI for the core's tests. It makes no network call.

    fake_cli.py LOG [--mcp PYTHON BRIDGE_ARGS...]

One JSON object per stdin line, `{"text": PROMPT}`, is one turn. Each received prompt is appended to LOG as
`{"pid", "prompt"}`, so a test sees exactly what reached "the model". With `--mcp`, the CLI starts the bridge's
MCP server (the rest of the arguments) and talks JSON-RPC to it, as a real CLI does.

A turn's command is the last `CMD:` in its prompt:

  CMD:ECHO              text `ECHO`, two model requests' usage, then the end of the turn
  CMD:TOOL NAME JSON    call Pi's tool NAME with arguments JSON, then text `GOT:<result text>` and the end
  CMD:SPLIT NAME JSON   the same, and the text belongs to the model request that made the call
  CMD:TOOLS N           call `read` N times at once, then text `GOT:<n results>` and the end
  CMD:PARALLEL          text that is a JSON list of the tools marked as allowed to run together, then the end
  CMD:FILES             text that is how many files this program may open, then the end
  CMD:SLOW              wait 30 s, then end; meanwhile the process can be canceled
  CMD:DIE               exit 3 without ending the turn
  CMD:SAY JSON          text that is the JSON string JSON, then the end
  CMD:RETRY N           report retry progress N times (as a CLI retrying an overloaded request), then text
  CMD:FAIL N            fail the turn with an error text of N words (word0 word1 ...) after a first line and before a
                        last one, over three lines
  CMD:NOMODEL           fail the turn as a CLI that does not know the requested model
  CMD:BADARGS NAME JSON call Pi's tool NAME with arguments JSON as sent, even when they are not an object
  CMD:PAID              report that the turn ran on paid credits, then text `AFTER` and the end
  CMD:OVERAGE           report that paid overage could now cover sends, then text `AFTER` and the end
  CMD:LIMITS N SECONDS  report the account's rate limit N times, SECONDS before each, then text `UNDER` and the end
  anything else         text `DONE` and the end

stdout events: {"type": "text", "text"}, {"type": "usage", "id", "usage"}, {"type": "seen", "id"},
{"type": "end"}.
"""

from __future__ import annotations

import itertools
import json
import os
import re
import resource
import subprocess
import sys
import threading
import time
from typing import Any

OUT = threading.Lock()


def emit(event: dict[str, Any]) -> None:
    with OUT:
        sys.stdout.write(json.dumps(event) + "\n")
        sys.stdout.flush()


class Mcp:
    """A minimal MCP client of the bridge's stdio server."""

    def __init__(self, argv: list[str]) -> None:
        self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.ids = itertools.count(1)
        self.waiting: dict[int, Any] = {}
        self.lock = threading.Lock()
        threading.Thread(target=self.read, daemon=True).start()
        self.call("initialize", {"protocolVersion": "2024-11-05"})
        listed = self.call("tools/list", {})["tools"]
        self.tools = [t["name"] for t in listed]
        self.parallel = [t["name"] for t in listed if (t.get("annotations") or {}).get("readOnlyHint") is True]

    def read(self) -> None:
        stdout = self.proc.stdout
        if stdout is None:
            return
        for line in stdout:
            message = json.loads(line)
            with self.lock:
                slot = self.waiting.get(message.get("id"))
            if slot is not None:
                slot["answer"] = message.get("result")
                slot["event"].set()

    def call(self, method: str, params: dict[str, Any]) -> Any:
        rpc_id = next(self.ids)
        slot: dict[str, Any] = {"event": threading.Event(), "answer": None}
        with self.lock:
            self.waiting[rpc_id] = slot
        stdin = self.proc.stdin
        if stdin is None:
            return None
        with self.lock:
            stdin.write(json.dumps({"jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params}) + "\n")
            stdin.flush()
        slot["event"].wait(120)
        return slot["answer"]


def usage(n: int) -> dict[str, int]:
    return {
        "input_tokens": 10 * n,
        "output_tokens": n,
        "cache_read_input_tokens": 100 * n,
        "cache_creation_input_tokens": 0,
    }


def tool_call(mcp: Mcp, name: str, arguments: Any, tool_id: str) -> str:
    emit({"type": "seen", "id": tool_id})
    answer = mcp.call("tools/call", {"name": name, "arguments": arguments, "_meta": {"claudecode/toolUseId": tool_id}})
    content = (answer or {}).get("content") or []
    return "".join(str(c.get("text", "")) for c in content if isinstance(c, dict))


def retry(rest: str) -> bool:
    for attempt in range(1, int(rest or "1") + 1):
        emit({"type": "progress", "info": {"attempt": attempt, "max_retries": 10, "retry_delay_ms": 10}})
    emit({"type": "text", "text": "AFTER-RETRY"})
    return False


def fail(rest: str) -> bool:
    words = " ".join(f"word{i}" for i in range(int(rest or "100")))
    emit({"type": "fail", "message": "The CLI failed: overloaded.\n" + words + "\nEND-OF-DETAIL"})
    return True  # the turn has ended


def say(rest: str) -> bool:
    emit({"type": "text", "text": json.loads(rest)})
    return False


def files(_rest: str) -> bool:
    limit = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
    emit({"type": "text", "text": "unlimited" if limit == resource.RLIM_INFINITY else str(limit)})
    return False


# Commands that need no MCP server: each returns whether it has ended the turn itself.
def no_model(_rest: str) -> bool:
    emit(
        {
            "type": "fail",
            "message": "The CLI ended the turn with an error: There's an issue with the selected model (fake-model)."
            " It may not exist or you may not have access to it.",
        }
    )
    return True


def complain(rest: str) -> bool:
    """Write the JSON text to standard error, as a CLI's own warnings go, then answer."""
    sys.stderr.write(json.loads(rest))
    sys.stderr.flush()
    emit({"type": "text", "text": "COMPLAINED"})
    return False


def fail_with(rest: str) -> bool:
    """End the turn with an error whose message is the JSON text."""
    emit({"type": "fail", "message": json.loads(rest)})
    return True


def fail_with_fields(rest: str) -> bool:
    """End the turn with an error carrying facts as fields: the JSON text is {message, fields}."""
    given = json.loads(rest)
    emit({"type": "fail", "message": given["message"], "fields": given["fields"]})
    return True


def paid(_rest: str) -> bool:
    emit({"type": "paid", "spent": {"limit": "weekly limit", "resetAt": "2030-01-01T00:00:00Z"}})
    # Time for the endpoint to act on the report before the turn's next model request, which the log records.
    time.sleep(0.5)
    with open(sys.argv[1], "a", encoding="utf-8") as stream:
        stream.write(json.dumps({"pid": os.getpid(), "prompt": "NEXT REQUEST"}) + "\n")
    emit({"type": "text", "text": "AFTER"})
    return False


def overage(_rest: str) -> bool:
    emit({"type": "overage"})
    # Time for the endpoint to act on the report before the turn's text.
    time.sleep(0.5)
    emit({"type": "text", "text": "AFTER"})
    return False


def limits(rest: str) -> bool:
    count, seconds = rest.split()
    for _ in range(int(count)):
        time.sleep(float(seconds))
        emit({"type": "rate-limit", "info": {"status": "allowed", "rateLimitType": "five_hour"}})
    emit({"type": "text", "text": "UNDER"})
    return False


def ctx_only(_rest: str) -> bool:
    emit({"type": "context-usage", "usage": usage(4)})
    emit({"type": "text", "text": "CTXONLY"})
    return False


def ctx_and_consumed(_rest: str) -> bool:
    emit({"type": "context-usage", "usage": usage(1)})
    emit({"type": "consumed", "id": "ctx-total", "usage": usage(3)})
    emit({"type": "text", "text": "BOTH"})
    return False


SIMPLE = {
    "RETRY": retry,
    "FAIL": fail,
    "SAY": say,
    "FILES": files,
    "NOMODEL": no_model,
    "STDERR": complain,
    "FAILWITH": fail_with,
    "FAILFIELDS": fail_with_fields,
    "CTXONLY": ctx_only,
    "CTXANDCONSUMED": ctx_and_consumed,
    "OVERAGE": overage,
    "PAID": paid,
    "LIMITS": limits,
}


def emit_tool_result(result: str) -> None:
    if "SLOW_KILL" in result:
        emit({"type": "text", "text": "START:"})
        time.sleep(10)
    emit({"type": "text", "text": f"GOT:{result}"})


def read_together(mcp: Mcp, n: int, turn: int) -> None:
    emit({"type": "usage", "id": f"t{turn}-a", "usage": usage(1)})
    results: list[str] = [""] * n

    def one(i: int) -> None:
        results[i] = tool_call(mcp, "read", {"path": f"f{i}"}, f"toolu_fake_{turn}_{i}")

    threads = [threading.Thread(target=one, args=(i,)) for i in range(n)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    emit({"type": "text", "text": f"GOT:{len(results)}"})


def main(argv: list[str]) -> int:
    log = argv[1]
    mcp = Mcp(argv[argv.index("--mcp") + 1 :]) if "--mcp" in argv else None
    for turn, line in enumerate(sys.stdin, 1):
        prompt = json.loads(line)["text"]
        with open(log, "a", encoding="utf-8") as stream:
            stream.write(json.dumps({"pid": os.getpid(), "prompt": prompt}) + "\n")
        commands = re.findall(r"CMD:(\w+)([^\n]*)", prompt if isinstance(prompt, str) else json.dumps(prompt))
        command, rest = commands[-1] if commands else ("", "")
        rest = rest.strip()
        if command == "DIE":
            return 3
        if command == "SLOW":
            time.sleep(30)
        if command in SIMPLE:
            if SIMPLE[command](rest):
                continue
        elif command == "PARALLEL" and mcp is not None:
            emit({"type": "text", "text": json.dumps(mcp.parallel)})
        elif command == "BADARGS" and mcp is not None:
            name, _, raw = rest.partition(" ")
            answer = mcp.call("tools/call", {"name": name, "arguments": json.loads(raw)})
            content = (answer or {}).get("content") or []
            emit({"type": "text", "text": "GOT:" + "".join(str(c.get("text", "")) for c in content)})
        elif command == "ECHO":
            emit({"type": "usage", "id": f"t{turn}-a", "usage": usage(1)})
            emit({"type": "usage", "id": f"t{turn}-b", "usage": usage(2)})
            emit({"type": "text", "text": "ECHO"})
        elif command in ("TOOL", "SPLIT") and mcp is not None:
            name, _, raw = rest.partition(" ")
            emit({"type": "usage", "id": f"t{turn}-a", "usage": usage(1)})
            result = tool_call(mcp, name, json.loads(raw or "{}"), f"toolu_fake_{turn}")
            same = {"id": f"t{turn}-a", "usage": {**usage(1), "output_tokens": 9}}
            emit({"type": "usage", **(same if command == "SPLIT" else {"id": f"t{turn}-b", "usage": usage(2)})})
            emit_tool_result(result)
        elif command == "TOOLS" and mcp is not None:
            read_together(mcp, int(rest or "2"), turn)
        else:
            emit({"type": "text", "text": "DONE"})
        emit({"type": "end"})
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
