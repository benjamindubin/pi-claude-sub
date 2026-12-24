#!/usr/bin/python3
"""The one stdio MCP server a bridge conversation gives its CLI.

The endpoint starts the CLI with this server as its only MCP server:

    provider_mcp.py TOOLS.json SOCKET [--server-name NAME] [--no-tool-use-id] [--label TEXT]

TOOLS.json lists exactly the tools Pi offered in its request (name, description, inputSchema),
plus the bridge's own `pi_result_part` when the connector delivers long results in parts. Each
`tools/call` goes to the endpoint over the conversation's private Unix socket, with the CLI's
tool-use id from `_meta.claudecode/toolUseId` (none with --no-tool-use-id) and the names of the
`_meta` keys the CLI sent; the answer is whatever the endpoint sends back: Pi's tool result, a
part of a long one, or an error when the call is released. The server runs no tool itself.
When the CLI lists the tools, the server first sends the endpoint `{"type": "listed", "tools": N}`,
so a connector can check that its CLI has Pi's tools. Whether the check comes before the CLI's
first model request depends on the CLI; each connector says where its check runs.
Messages are newline-delimited JSON-RPC on stdin and stdout; the socket carries one JSON object
per line. The defaults (server `pi`, the Claude Code id key) are the Claude connector's.
"""

from __future__ import annotations

import itertools
import json
import os
import socket
import sys
import threading
from typing import Any

sys.dont_write_bytecode = True

PROTOCOL_VERSION = "2024-11-05"
TOOL_USE_ID = "claudecode/toolUseId"
USAGE = "usage: provider_mcp.py TOOLS.json SOCKET [--server-name NAME] [--no-tool-use-id] [--label TEXT]"


def options(argv: list[str]) -> tuple[str, str, str, str | None, str] | None:
    """(tools file, socket, server name, tool-use id key, label), or None for a usage error."""
    if len(argv) < 3:
        return None
    server, label = "pi", "Pi subscription bridge"
    key: str | None = TOOL_USE_ID
    rest = list(argv[3:])
    while rest:
        flag = rest.pop(0)
        if flag == "--server-name" and rest:
            server = rest.pop(0)
        elif flag == "--label" and rest:
            label = rest.pop(0)
        elif flag == "--no-tool-use-id":
            key = None
        else:
            return None
    return argv[1], argv[2], server, key, label


def diagnostic(text: str) -> None:
    """The server's one writer to standard error, which the CLI keeps and the endpoint scrubs before a receipt holds it.
    It writes only this file's own words: the usage line, or that the socket could not be reached with the system's
    reason (an errno's text). It never writes a path, an argument, the environment or a message from the endpoint,
    so it holds no credential (tests/core/test_receipts.py OneSinkTest)."""
    sys.stderr.write(f"provider_mcp: {text}\n")


def connect(socket_path: str) -> socket.socket | None:
    """The endpoint's socket for this conversation, or None when it cannot be reached."""
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        conn.connect(socket_path)
    except OSError as exc:
        diagnostic(f"endpoint socket: {os.strerror(exc.errno) if exc.errno else type(exc).__name__}")
        conn.close()
        return None
    return conn


def main(argv: list[str]) -> int:
    parsed = options(argv)
    if parsed is None:
        diagnostic(USAGE)
        return 2
    tools_file, socket_path, server_name, id_key, label = parsed
    with open(tools_file, encoding="utf-8") as stream:
        tools = json.load(stream)
    names = {tool["name"] for tool in tools}

    out_lock = threading.Lock()
    waiting: dict[int, Any] = {}
    waiting_lock = threading.Lock()
    numbers = itertools.count(1)

    def send(message: dict[str, Any]) -> None:
        """The JSON-RPC channel to the CLI: Pi's tool results and this file's own error texts, the model's input. They
        pass as Pi sent them, as a model's output does on the endpoint's stream, and are never diagnostics."""
        with out_lock:
            sys.stdout.write(json.dumps(message) + "\n")
            sys.stdout.flush()

    def tool_error(rpc_id: Any, text: str) -> None:
        send(
            {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": {
                    "content": [{"type": "text", "text": text}],
                    "isError": True,
                },
            }
        )

    conn: socket.socket | None = connect(socket_path)
    conn_lock = threading.Lock()
    endpoint_closed = threading.Event()

    def read_answers(conn: socket.socket) -> None:
        try:
            with conn.makefile("r", encoding="utf-8") as reader:
                for line in reader:
                    try:
                        message = json.loads(line)
                    except ValueError:
                        continue
                    with waiting_lock:
                        rpc_id = waiting.pop(message.get("call_id"), None)
                    if rpc_id is None:
                        continue
                    send(
                        {
                            "jsonrpc": "2.0",
                            "id": rpc_id,
                            "result": {
                                "content": message.get("content") or [],
                                "isError": bool(message.get("is_error")),
                            },
                        }
                    )
        except OSError:
            pass
        finally:
            with waiting_lock:
                endpoint_closed.set()
                orphans = list(waiting.values())
                waiting.clear()
            for rpc_id in orphans:
                tool_error(rpc_id, f"The {label} closed this call.")

    if conn is not None:
        threading.Thread(target=read_answers, args=(conn,), daemon=True).start()

    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict):
            continue
        rpc_id, method = message.get("id"), message.get("method")
        params = message.get("params") or {}
        if method == "initialize":
            send(
                {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "result": {
                        "protocolVersion": params.get("protocolVersion", PROTOCOL_VERSION),
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": server_name, "version": "1"},
                    },
                }
            )
        elif method == "tools/list":
            # Tell the endpoint before the CLI can go on: its startup tool check waits for this.
            if conn is not None:
                try:
                    with conn_lock:
                        conn.sendall((json.dumps({"type": "listed", "tools": len(tools)}) + "\n").encode("utf-8"))
                except OSError:
                    pass  # The endpoint is gone; the next tools/call reports it.
            send({"jsonrpc": "2.0", "id": rpc_id, "result": {"tools": tools}})
        elif method == "notifications/cancelled":
            # Native cancellation abandons a continuation, not the Pi-owned command.
            # Completed and unknown request ids must not terminate a working session.
            request_id = params.get("requestId")
            with waiting_lock:
                canceled = next(
                    (key for key, value in waiting.items() if value == request_id),
                    None,
                )
                if canceled is not None:
                    waiting.pop(canceled)
            if canceled is not None and conn is not None:
                try:
                    with conn_lock:
                        conn.sendall((json.dumps({"type": "cancel", "call_id": canceled}) + "\n").encode("utf-8"))
                except OSError:
                    pass  # A canceled JSON-RPC request receives no reply.
        elif method == "tools/call":
            name = params.get("name")
            if name not in names or conn is None:
                tool_error(rpc_id, f"tool {name!r} is not available")
                continue
            call_id = next(numbers)
            with waiting_lock:
                if endpoint_closed.is_set():
                    tool_error(rpc_id, f"The {label} is not reachable.")
                    continue
                waiting[call_id] = rpc_id
            # A call without the id key has no CLI tool-use id; the endpoint then makes one.
            raw_meta = params.get("_meta")
            meta = raw_meta if isinstance(raw_meta, dict) else {}
            call: dict[str, Any] = {
                "type": "call",
                "call_id": call_id,
                "tool_use_id": meta.get(id_key) if id_key else None,
                "name": name,
                # Passed on as the CLI sent them; the endpoint refuses anything but an object. Only a call with
                # no arguments at all means an empty object.
                "arguments": {} if params.get("arguments") is None else params.get("arguments"),
            }
            if id_key is None:
                call["meta_keys"] = sorted(str(k) for k in meta)
            try:
                with conn_lock:
                    conn.sendall((json.dumps(call) + "\n").encode("utf-8"))
            except OSError:
                with waiting_lock:
                    unanswered = waiting.pop(call_id, None)
                if unanswered is not None:
                    tool_error(rpc_id, f"The {label} is not reachable.")
        elif rpc_id is not None:
            send({"jsonrpc": "2.0", "id": rpc_id, "result": {}})
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
