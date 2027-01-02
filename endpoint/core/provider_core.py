#!/usr/bin/python3
"""The shared core of the Pi subscription bridges.

A local endpoint on 127.0.0.1 speaks the Anthropic Messages streaming format. The package's Pi
extension registers its provider with this endpoint as the base URL, and one connector drives the
package's CLI. The CLI supplies the model, and Pi runs the session's tools, with two exceptions a
connector declares: tools its CLI keeps and cannot turn off, and `pi_result_part`, which this endpoint
answers itself when the connector delivers long results in parts. Every value that belongs to one
package and that this file uses (port, folder names, environment-variable prefix, schema prefix) comes
from `bridge.json` at the package root, so this file is the same in every bridge package. The MCP server's
name is the connector's: a connector may take it from bridge.json (`mcpServer`) or name it itself.

The core owns the endpoint and the Anthropic SSE it emits, request parsing, the conversation
registry and the session rule, held-call matching, receipts, status and idle reaping, and the
stdio MCP bridge (`provider_mcp.py`, with its socket side here). A connector owns its CLI's
argv, environment and config files, the parse of the CLI's stream into neutral events,
delivering a later user turn, its model catalog and identity check, its bridge parameters and
its part of the receipt.

Neutral events a connector puts on `Session.queue`:
  ("text", str)                 text for Pi
  ("thinking", str)             thinking text for Pi
  ("signature", str)            the signature of the thinking block before it
  ("block-end", None)           the CLI ended a content block: the open text or thinking block closes
  ("usage", dict[, request_id])  the latest model request's usage (USAGE_FIELDS); with an id, the
                                request's fields replace that request's earlier ones in the
                                response's total consumed, which is never summed per message
  ("context-usage", dict)       single-call context usage (USAGE_FIELDS) for assistant-message
                                usage only, without inserting into the response's total consumed
  ("consumed", dict, request_id) a model request that counts toward the total consumed only, such
                                as a turn that carried an early part of a long message
  ("asked", [tool_use_id, ...]) every tool call one model request made, sent before their "seen"
                                events. Optional: with it, a response ends once Pi has them all
  ("seen", tool_use_id)         the request that made this tool call has reported its usage
  ("seen-call", name, args[, context])   the same, with an optional inference binding
  ("output-context", context)   inference binding for later output; None clears it
  ("progress", dict)            the CLI is retrying a refused model request: the attempt, the limit and the wait
  ("rate-limit", dict)          the account's allowance as the CLI last reported it, for the receipt
  ("end", None)                 the turn ended
  ("resume-failed", str)        a resumed session failed before any output reached Pi; fall back to a fresh session
  ("fail", {message, outcome, detail})   the turn is an error to Pi; the session ends
  ("exit", status)              the CLI process ended
The MCP bridge adds ("call", call) for each tool call it holds, and ("bridge-failed", message) when it cannot
go on, which ends the session.
When the CLI lists the bridge's tools, the session records `bridge_tools_listed` in the receipt and
sets `tools_listed`. A connector whose CLI reports its tools no other way can check this event; one
whose CLI reports them itself checks that report instead.

The session rule for unbound requests (conversation binding is described below).
1. A live session in state `held` is answered when the request's last message is a user
   message made only of tool_result blocks (blank text blocks do not count), with exactly one
   result for each held call id, and the request's controls (model, effort, system prompt,
   tools) equal the session's. The normalized history through the last assistant message must
   also equal the history emitted for that held session. The request claims the session's
   calls before it delivers a result, under the lock a cancellation takes, so no second
   request answers them, and a cancellation either ends the session first or stops the
   delivery. Until the delivery ends, a request that repeats it is refused (409). A request
   whose trailing tool_result ids are not non-empty strings, each used once, is refused (400)
   before any session is chosen. A delivery that fails ends the session with an error.
2. Only for a connector that supports later turns: an idle session (live, not held, not
   running a turn) takes a request whose messages are its accepted list plus one or more user
   messages with no tool_result block, when the controls match. The accepted list is the last
   turn's request messages plus the reply streamed for it, in the normalized form below. The new
   messages go to the CLI's open input as one, in order. If more than one idle session matches,
   none takes them.
3. Anything else starts a fresh session from the full history and ends no other session,
   except that a held session whose call ids intersect any tool_result id in the request, and
   which rule 1 did not match, is closed as `replaced`. The reaper closes a held or idle
   session that has had no matching request for the idle timeout.

A connector that supports no later turns ends its process after each turn, so its behavior is
exactly a one-shot provider's. Steering below is used by connectors that set it:

  * Steering (`Connector.steering`). Pi delivers a steering message at the tool boundary, after
    the tool results, as one more user message (or as text beside the tool_result blocks). The
    trailing user messages after the last assistant message are read together: their tool
    results must equal the held calls (rule 1), and the other text is queued on the same
    session before the calls are answered, so the CLI folds it in where the results arrive. It
    is not replayed when the held history matches. A rewritten history starts a replacement
    with the full supplied context, including the results and any steering message.
  * Conversation binding (`Connector.conversation_control`). A request that carries
    `x-pi-conversation` (Pi's session id) and `x-pi-generation` (a number that rises with each
    request Pi sends) binds its session to that conversation. A bound session is taken only by a
    request of the same conversation, and an unbound request takes only unbound sessions. A
    request that starts a fresh session ends the conversation's other sessions as `superseded`.
  * One-shot requests. The package's extension marks every request to the provider with the
    constant header `x-pi-extension: 1`. It adds the conversation headers only when the request's
    session id is a Pi session the extension has seen start, so a model call an extension makes
    itself (a compaction summary written through `ctx.modelRegistry.complete`, which gets a fresh
    session id) carries the marker and no conversation. A request that carries the marker and no
    conversation is not part of any conversation's turns, and no later
    request extends it, so its session ends with its response (outcome `end_turn`, receipt
    `one_shot`) instead of waiting idle. A client without the marker is unbound.
  * Cancellation. `POST /_pi/instance/<instance>/v1/conversation/cancel {conversation, generation, reason}` ends this
    conversation's sessions whose last request generation is at or below `generation`, as
    `canceled`, and refuses a request of that conversation that carries an older generation
    afterwards. Cancellation reaches only sessions bound to the same conversation, so one Pi session
    cannot cancel another's, and a late cancel cannot stop the replacement a newer request
    started. It exists because an abort while Pi runs a held tool has no HTTP response to end.
  * Delegated requests and resume hooks. A delegated Pi sends `x-pi-delegated: 1` (and an
    endpoint started with `PI_DELEGATED_RUN=1` marks every request delegated) on `Session.delegated`.
    When a later-turn session ends a turn cleanly, the core calls `Connector.turn_finished(session, accepted)`.
    A connector whose resumed session fails before sending any output to Pi may raise `ResumeFailed`
    or queue `("resume-failed", reason)` so `Provider.handle` starts one fresh fallback session
    (`Session.no_resume = True`) in the same response. A resumed session that fails after it handed
    Pi a tool call, or in a later turn, ends with an error.
  * Lifetime. Pi renews owned sessions through POST /_pi/instance/<instance>/v1/conversation/heartbeat every 15
    minutes. Bound sessions expire only after 24 hours without owner contact; the configured
    idle timeout applies to unbound clients.

Large results (connector bridge parameter `result_part_chars`): a Pi tool result longer than the
limit reaches the CLI in parts of at most that many characters (and that many UTF-8 bytes),
cut at line boundaries (only a line longer than a part is cut inside), each ending with a note;
the model fetches the rest with `pi_result_part(id, n)`, which the bridge answers here without
a Pi round trip. The receipt counts the parts fetched per result.

    endpoint.py serve [--port N] [--state-dir D] [--session-root R] [--socket-root S]
                      [--idle-timeout S] [--ready-file F] [--fixture ROOT]

`--fixture ROOT` is the test seam. ROOT must hold the connector's marker; a connector without one
refuses its requests, and none falls back to its production login. ROOT and every destination the endpoint
writes (state folder, session root, socket root, ready file) must resolve outside the owner's home and inside
a temporary folder. Anything else is refused (exit 2) before anything is written. A fixture
endpoint stops itself when the process that started it has gone.

GET /status lists the endpoint's process id and the live conversations: provider, state, held
calls and process id. A status answer whose client has gone, as Pi's 800 ms request goes, is one log
line with the time since the connection was accepted and the open sessions and threads. The start
line ends with the scheduling priority ps reports. Both are evidence and change nothing.
GET /v1/models returns the saved catalog without asking a connector, even while draining. One
connector returns its record. Several return a providers list of saved records. With
X-Pi-Subscription-Proof: 1, a running endpoint with one connector may also return a fresh opaque
account in X-Pi-Subscription-Account. The catalog body stays the same.

Holders. `POST /_pi/instance/<instance>/v1/hold {holders: ["<pid>:<start>", ...]}` names Pi processes,
in the `x-pi-process` form, that keep the endpoint running while they are alive: every Pi that may own the
endpoint sends its own at session start, whatever model it has selected, so a delegated run, which never starts
an endpoint, finds one.
The endpoint keeps the live holders in `holders.json` in its state folder and reads the file when it starts, so
an endpoint that replaces another keeps the holds of every Pi still open. The owner check (`owner_alive`,
every OWNER_WATCH_SECONDS) drops a holder whose process has ended; no message from it is needed. The endpoint
exits only when it has no live holder and no session or request for `--exit-idle` seconds (`exit_when_idle`).
The answer is 200 with `recorded: true` when the hold is in memory and in `holders.json`; 202 with
`recorded: false` when the file could not be written (the hold keeps this endpoint running, and the next hold
or owner check writes the file again); 409 with `draining: true` from a draining endpoint, which takes no hold
and ignores its holders.

Each endpoint reports a fresh random `instance` on /status. Pi and setup send control requests and Pi's model
requests under `/_pi/instance/<instance>/v1/...`. The receiver rejects another instance before acting. An
unguarded drain, hold, cancellation or heartbeat is refused, as is an unguarded model request marked as coming from
Pi's extension. A direct Anthropic-format client can use /v1/messages without that marker.

Drain. `POST /_pi/instance/<instance>/v1/drain {protocol: N}` from a caller that speaks another protocol than this
endpoint (setup sends -1) makes it start no session and exit once its sessions end. `update: true` in the body marks
an update whose wait ended before this endpoint exited: once drained, it records live holders and runs
`script/setup --start-endpoint` (Provider.decide_hand_over, hand_over). `update: false` takes the mark back. The
answer's `update` says whether it will start one. Only setup's update sends the mark.
SIGTERM also drains. SIGINT or a second SIGTERM stops immediately. With `--service`, the
endpoint checks its package files once a minute and drains on change. The service's supervisor starts its replacement.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import calendar
import contextlib
import copy
import ctypes
import errno
import hashlib
import http.client
import http.server
import itertools
import json
import math
import os
import pwd
import queue
import re
import resource
import secrets
import select
import shutil
import signal
import socket
import socketserver
import stat

# The endpoint runs its CLI, the MCP bridge and ps, each with a list of arguments and no shell.
import subprocess  # nosec B404
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import process_table
from usage_files import (
    SANDBOX_DIR_NAME,
    add_model_specs,
    add_pool_fields,
    agent_folder,
    model_specs,
    read_object,
    state_base,
    usage_refresh_seconds,
    write_usage_files,
)

# The package is used in place; never write bytecode into it.
sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

HERE = Path(__file__).resolve().parent
MCP_BRIDGE = HERE / "provider_mcp.py"
# The package's own values. This file is shared, so nothing package-specific is written here.
PACKAGE_ROOT = HERE.parent.parent
CONFIG = json.loads((PACKAGE_ROOT / "bridge.json").read_text(encoding="utf-8"))
PACKAGE = CONFIG["package"]
PROVIDER_ID = CONFIG["provider"]
SCHEMA_PREFIX = CONFIG["schemaPrefix"]
ENV_PREFIX = CONFIG["envPrefix"]
# The extension reads this from /status before it reuses a running endpoint; it rises only when
# the HTTP protocol between the extension and the endpoint changes.
PROTOCOL_VERSION = 2


def package_version() -> str:
    try:
        data = json.loads((PACKAGE_ROOT / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "unknown"
    return str(data.get("version") or "unknown")


VERSION = package_version()
# A field name in the SSE stream that Pi's Anthropic parser ignores and the extension reads.
WIRE_PREFIX = ENV_PREFIX.lower()
HOST = "127.0.0.1"
DEFAULT_PORT = CONFIG["port"]
# The variable that names the CLI program, as each connector reads it.
CLI_PATH_ENV = f"{ENV_PREFIX}_{CONFIG['cli'].upper()}"
DEFAULT_IDLE_TIMEOUT_SECONDS = 1800
STATUS_SCHEMA = f"{SCHEMA_PREFIX}.status.v1"
DRAINING_DIR_NAME = "draining"
DRAIN_INSTANCE_ID = re.compile(r"^[0-9a-f]{32}$")
DRAIN_PROXY_CONTROL_PATHS = ("/v1/conversation/cancel", "/v1/conversation/heartbeat")
MAX_DRAIN_PROXY_HOPS = 8


def account_home() -> Path:
    """The account's home folder, from the account database rather than HOME."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


# The endpoint's code identity: a digest over every file the endpoint process runs or reads as code from the package,
# so an extension reuses a running endpoint only when it runs exactly the code now on disk. The files are bridge.json,
# package.json and package-lock.json (the worker's pinned dependencies), messages.json (the texts the endpoint
# sends, such as its refusals), and everything under endpoint/: the shared core, the connector, the worker and the
# entry script. Python caches, hidden files and the rest of the package
# (README, tests, extension) are left out. The extension computes the same digest with the same rule (codeDigest in
# extensions/endpoint.ts), and a test checks that both give the same value.
CODE_FILES = ("bridge.json", "package.json", "package-lock.json", "messages.json")
CODE_FOLDER = "endpoint"


def code_files(root: Path = PACKAGE_ROOT) -> list[str]:
    """The package's endpoint code files, as sorted paths relative to root with "/" separators."""
    found = [name for name in CODE_FILES if (root / name).is_file()]
    for path in (root / CODE_FOLDER).rglob("*"):
        relative = path.relative_to(root)
        if not path.is_file() or "__pycache__" in relative.parts or any(p.startswith(".") for p in relative.parts):
            continue
        if path.suffix == ".pyc":
            continue
        found.append(relative.as_posix())
    return sorted(found)


def message(key: str) -> str:
    """A person-facing text from the package's messages.json, by key."""
    return str(json.loads((PACKAGE_ROOT / "messages.json").read_text(encoding="utf-8"))[key])


# The refusals of a request that forbids billable overage, by reason, from messages.json. serve() reads them when the
# endpoint starts, so a missing text stops the start instead of a refusal.
NO_OVERAGE_KEYS = ("noOverageUnknown", "noOveragePossible", "noOverageUnenforced", "noOverageUnverified")
# The headers a proxied answer keeps from the draining endpoint that gave it: a refusal stays marked as one, and Pi
# does not retry it.
PROXY_REFUSAL_HEADERS = ("X-Pi-Subscription-Refusal", "x-should-retry")
NO_OVERAGE_TEXTS: dict[str, str] = {}


def load_no_overage_texts(root: Path = PACKAGE_ROOT) -> dict[str, str]:
    """The no-overage refusal texts from root's messages.json, by key. SystemExit2 when the file or a text is
    missing."""
    try:
        messages = json.loads((root / "messages.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit2(f"could not read messages.json: {exc}") from exc
    texts = {key: messages.get(key) for key in NO_OVERAGE_KEYS} if isinstance(messages, dict) else {}
    missing = [key for key in NO_OVERAGE_KEYS if not isinstance(texts.get(key), str) or not texts.get(key)]
    if missing:
        raise SystemExit2(f"messages.json has no text for {', '.join(missing)}")
    return {key: str(texts[key]) for key in NO_OVERAGE_KEYS}


def no_overage_text(key: str) -> str:
    """A no-overage refusal's text, as read when the endpoint started."""
    return NO_OVERAGE_TEXTS[key] if key in NO_OVERAGE_TEXTS else message(key)


def code_digest(root: Path = PACKAGE_ROOT) -> str:
    """SHA-256 over each code file's relative path and contents, in code_files order."""
    digest = hashlib.sha256()
    for relative in code_files(root):
        digest.update(relative.encode("utf-8") + b"\0")
        digest.update((root / relative).read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def user_home() -> Path:
    """The home folder the extension and setup also use: HOME, else the account's home folder."""
    return Path(os.environ.get("HOME") or account_home())


def legacy_state_home() -> Path:
    """`~/.local/state/<stateDir>`, the state folder when XDG_STATE_HOME is not an absolute path."""
    return user_home() / ".local/state" / str(CONFIG["stateDir"])


def state_home() -> Path:
    """The package's state folder: the override in `<ENV_PREFIX>_STATE_DIR`, else `<XDG_STATE_HOME>/<stateDir>` when
    XDG_STATE_HOME is an absolute path (the XDG base-directory rule ignores a relative one), else
    `~/.local/state/<stateDir>`, where ~ is HOME. An explicit XDG_STATE_HOME always wins. The extension and setup
    apply the same rule."""
    override = os.environ.get(f"{ENV_PREFIX}_STATE_DIR")
    if override:
        return Path(override)
    xdg = os.environ.get("XDG_STATE_HOME") or ""
    if not os.path.isabs(xdg):
        return legacy_state_home()
    return Path(xdg) / str(CONFIG["stateDir"])


# The state folder of the endpoint running in this process: serve sets it from --state-dir (or state_home()), so a
# fixture endpoint with its own folder never reads or writes the user's. Every file the endpoint keeps derives from
# state_dir(): receipts, the model catalog, the usage cache and the connectors' own files.
ACTIVE: dict[str, Path] = {}


def state_dir() -> Path:
    """This process's state folder: the serving endpoint's, else the package's state_home()."""
    return ACTIVE.get("state_dir") or state_home()


def make_private_dir(folder: Path) -> None:
    """Create a folder this package owns, and its parent when missing, each private (0o700). Path.mkdir applies its
    mode only to the last folder it creates, so each of the two is created on its own; an existing folder keeps its
    mode."""
    for path in (folder.parent, folder):
        if not path.exists():
            path.mkdir(parents=True, exist_ok=True, mode=0o700)


# Each session's private run folder (the native's working folder, its MCP socket and files), under the system's
# temporary folder, not the state folder: it is scratch for one CLI process. The session removes it when it ends
# (_remove_folder checks that it is gone), and nothing in it is kept or read later. After a crash the system's own
# temporary-folder cleanup removes it.
DEFAULT_SESSION_ROOT = str(Path(tempfile.gettempdir()) / CONFIG["stateDir"])
# The tool server's socket gets an owner-only folder of its own under /tmp (or --socket-root), so its path stays short
# however deep TMPDIR or the session folder is: a Unix socket path holds at most 104 bytes on macOS, the last one a NUL.
# The session removes the folder with its run folder, and startup sweeps dead owner-owned bcs-* folders left by a crash.
# tempfile.mkdtemp makes it with a random name and mode 0700, so no other user can make it first or reach the socket.
SOCKET_ROOT = "/tmp"  # noqa: S108 # nosec B108
SOCKET_OWNER_FILE = "owner.json"
ORPHAN_SOCKET_MIN_AGE_SECONDS = 60.0
SOCKET_PATH_LIMIT = 103
# Anthropic's effort values, as Pi sends them in output_config.effort.
EFFORTS = ("low", "medium", "high", "xhigh", "max")
PING_SECONDS = 10.0
# A running turn whose CLI sends nothing at all for this long ends with an error that names the setting, so a hung
# CLI or a stalled stream cannot hold Pi for ever (a print-mode run has no Escape). Held tool calls and idle sessions
# wait for Pi and are not affected. `<ENV_PREFIX>_SILENCE_SECONDS` changes it; 0 turns it off.
SILENCE_SETTING = f"{ENV_PREFIX}_SILENCE_SECONDS"
DEFAULT_SILENCE_SECONDS = 900.0


def silence_seconds() -> float:
    try:
        return max(0.0, float(os.environ.get(SILENCE_SETTING) or DEFAULT_SILENCE_SECONDS))
    except ValueError:
        return DEFAULT_SILENCE_SECONDS


# A CLI's words for a model it does not know, such as "may not exist or you may not have access" or "is not
# recognized as a known model". Such a turn ends with one clear error and the model list is read again (the
# extension does that when it sees MODEL_REJECTED_TEXT), never a retry.
MODEL_REJECTED = re.compile(
    r"not recognized as a known model|may not exist or you may not have access|unknown model"
    r"|invalid model selection|model\b[^.]{0,80}\bnot found",
    re.IGNORECASE,
)
MODEL_REJECTED_TEXT = "does not offer the model"


# An error reaches Pi as one line of at most this many characters, cut at a word; the endpoint log keeps it whole.
ERROR_CHARS = 300


def one_line(text: Any, limit: int = ERROR_CHARS) -> str:
    """`text` on one line, at most `limit` characters, cut at a word with an ellipsis when it is longer."""
    flat = " ".join(terminal_safe(text).split())
    if len(flat) <= limit:
        return flat
    cut = flat[: limit - 1]
    space = cut.rfind(" ")
    return (cut[:space] if space > limit // 2 else cut).rstrip(" ,;:") + "\u2026"


# A tool call waits this long for the end of its model request on the CLI's stream, so the text
# and usage before it reach Pi first; then this long for parallel calls before the response ends,
# where settle_seconds says a parallel call can still arrive.
SEEN_WAIT_SECONDS = 2.0
SETTLE_SECONDS = 0.3
MAX_REQUEST_BYTES = 64 * 1024 * 1024
TOOL_NAME = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
PROCESS_STOP_SECONDS = 5.0
# Bound waits on cleanup owned by another thread and on outstanding cancel responses.
CLOSE_WAIT_SECONDS = 18.0
PI_BACKSTOP_SECONDS = 24 * 60 * 60
USAGE_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)
# Fixture mode writes only under these (the macOS temporary folders and /tmp for short Unix socket roots on
# Linux when TMPDIR points inside a deeper run folder), never the owner's home. The system's own temporary folder
# counts too; a TMPDIR in the owner's home is still refused by the home check.
_SHORT_TMP = Path("/tmp").resolve()  # noqa: S108  # nosec B108
_SYSTEM_TMP = Path(tempfile.gettempdir()).resolve()
TEMPORARY_BASES = (Path("/private/tmp"), Path("/private/var/folders"), _SHORT_TMP, _SYSTEM_TMP)
RESULT_PART_TOOL = "pi_result_part"
REPLAY_HISTORY_PART = "history"
RESULT_PART_NOTE_MAX = 200
SHORT_STEER_HEADER = "[User message, not tool output]"
SHORT_EARLIER_STEP_STEER_HEADER = "[Earlier-step user message, not tool output]"
SHORT_EARLIER_STEER_HEADER = "[Earlier-turn user message, not tool output]"
EARLIER_STEP_STEER_NOTE = (
    "[Earlier-step notice: The user sent the message below earlier in this turn while a"
    " tool call was running, and it was not delivered before a subsequent model step ran."
    " It is not a brand-new user message; treat it as earlier context from this turn.]"
)
EARLIER_TURN_STEER_NOTE = (
    "[Earlier-turn notice: The user sent the message below during an earlier turn while a"
    " tool call was running, and it was not delivered before that turn ended. It is not the"
    " user's new message; treat it only as context from that earlier turn.]"
)
RESULT_PART_TOOL_DEF = {
    "name": RESULT_PART_TOOL,
    "description": (
        "Read part n of a tool result or earlier conversation history. The note gives the id"
        " and the number to read next."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "The result id the note names."},
            "n": {
                "type": "integer",
                "minimum": 1,
                "description": "The part number the note names.",
            },
        },
        "required": ["id", "n"],
    },
}


# Control characters other than tab, line feed and carriage return: ESC, BEL and the C1 range start terminal
# sequences (title, clipboard, hyperlink, screen clear). Model text and error text reach Pi's terminal, so each such
# character is removed; with no ESC or C1 introducer left, no sequence can start, even one split across deltas.
TERMINAL_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def terminal_safe(text: Any) -> str:
    """`text` with every terminal control character removed."""
    return TERMINAL_CONTROLS.sub("", text if isinstance(text, str) else str(text))


class ProviderError(Exception):
    """A refusal returned to Pi as an Anthropic error body."""

    def __init__(
        self,
        status: int,
        kind: str,
        message: str,
        *,
        outcome: str = "error",
        login_ended: str | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.kind = kind
        self.outcome = outcome
        self.login_ended = login_ended


class NoOverageRefused(ProviderError):
    """A connector's refusal of a request that forbids billable overage, for `reason`, one of NO_OVERAGE_KEYS. A
    connector raises it before the CLI gets the request's first prompt, such as when the CLI started with a setting
    that lets it draw overage. The endpoint answers it as it answers its own no-overage refusal."""

    def __init__(self, reason: str):
        super().__init__(429, NO_OVERAGE_ERROR["type"], no_overage_text(reason), outcome=NO_OVERAGE_OUTCOME)
        self.reason = reason


class ResumeFailed(Exception):
    """A resumed session failed before sending output to Pi, so the request falls back to a fresh session."""


class SystemExit2(Exception):
    """A startup refusal: printed, exit code 2."""


# ── The saved model catalog ───────────────────────────────────────────────────────────────
# Each connector saves the model list its CLI last reported, one file per provider, so Pi's
# startup, subagent discovery and this endpoint all see the provider's own current ids without
# asking the CLI again. The file is runtime state written only by this package.
CATALOG_SCHEMA = f"{SCHEMA_PREFIX}.catalog.v1"
# The specs of the models the extension registered with Pi, saved beside the catalog (extensions/index.ts
# writeModelSpecs) for the usage readings to publish as `modelSpecs`.
MODEL_SPECS_SCHEMA = f"{SCHEMA_PREFIX}.model-specs.v1"
CATALOG_DIR_ENV = f"{ENV_PREFIX}_CATALOG_DIR"


def catalog_dir() -> Path:
    override = os.environ.get(CATALOG_DIR_ENV)
    if override:
        return Path(override)
    return state_dir() / "catalog"


def write_catalog(provider_id: str, record: dict[str, Any]) -> Path:
    """Atomically replace one provider's saved catalog."""
    folder = catalog_dir()
    make_private_dir(folder)
    path = folder / f"{provider_id}.json"
    data = {"schema": CATALOG_SCHEMA, "provider": provider_id, **record}
    fd, tmp = tempfile.mkstemp(prefix=f".{provider_id}.", dir=str(folder))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return path


def read_catalog(provider_id: str) -> dict[str, Any] | None:
    """One provider's saved catalog, or None when absent or unreadable."""
    try:
        data = json.loads((catalog_dir() / f"{provider_id}.json").read_text("utf-8"))
    except (OSError, ValueError):
        return None
    if (
        not isinstance(data, dict)
        or data.get("schema") != CATALOG_SCHEMA
        or data.get("provider") != provider_id
        or not isinstance(data.get("models"), list)
        or not data["models"]
    ):
        return None
    return data


def read_model_specs(provider_id: str) -> list[dict[str, Any]] | None:
    """The valid specs of the models the extension registered for one provider, or None when it has saved none."""
    data = read_object(catalog_dir() / f"{provider_id}.specs.json")
    if data.get("schema") != MODEL_SPECS_SCHEMA or data.get("provider") != provider_id:
        return None
    return model_specs(data.get("models"))


def now_utc() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


# The endpoint's sinks, each written by one function that scrubs what it writes (scrub_text, scrub_receipt,
# scrub_reply): its log (log), Pi's HTTP responses (Handler._json, Sse.event), a command's printed lines (command_line,
# command_record) and receipts (Provider.write_receipt). Model output inside a streamed response is passed on as the
# model wrote it, and so are a reply's identity fields (IDENTITY_FIELDS).
def log(message: str) -> None:
    sys.stderr.write(f"{now_utc()} {PACKAGE}: {scrub_text(str(message))}\n")
    sys.stderr.flush()


def command_line(message: str) -> None:
    """A command's message on standard error (endpoint.py models, usage, a refused start)."""
    sys.stderr.write(f"{PACKAGE}: {scrub_text(str(message))}\n")


def command_record(record: dict[str, Any]) -> None:
    """A command's JSON record on standard output."""
    sys.stdout.write(json.dumps(scrub_receipt(record), sort_keys=True) + "\n")


# Scrubbing belongs to text printed or saved for a person to read. A path a program then opens is never scrubbed: an
# e-mail-shaped or key-shaped folder name would come out as "[redacted]", and the program would use another file.
def command_paths(record: dict[str, Any]) -> None:
    """A command's JSON record of paths a program uses (endpoint.py setting-paths), on standard output, unscrubbed."""
    sys.stdout.write(json.dumps(record, sort_keys=True) + "\n")


# The fields of a JSON reply that programs compare rather than people read: the extension compares the state folder,
# the package folder, the code digest, the pid, protocol, version and instance on /status with its own
# (extensions/endpoint.ts whyNotMine), so each passes exactly as the endpoint has it. Only these exact top-level fields;
# every other string in a reply is scrubbed (scrub_reply). A path holding an e-mail-shaped or key-shaped folder name
# is the user's own path, sent only to a local program on the loopback address.
IDENTITY_FIELDS = frozenset(
    {
        "schema",
        "package",
        "version",
        "protocol",
        "pid",
        "instance",
        "state_dir",
        "sandbox_usage_dir",
        "root",
        "code",
    }
)


def scrub_reply(value: dict[str, Any]) -> dict[str, Any]:
    """A JSON reply as it may leave the endpoint: the identity fields (IDENTITY_FIELDS) as they are, everything else
    scrubbed at any depth."""
    return {key: item if key in IDENTITY_FIELDS else scrub_receipt(item) for key, item in value.items()}


def scrub_event(name: str, data: dict[str, Any]) -> dict[str, Any]:
    """A streamed event as it may leave the endpoint: an error event scrubbed whole; any other event as it is, since it
    carries the model's own output."""
    return scrub_receipt(data) if name == "error" else data


def owner_home() -> Path:
    return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()


def not_disposable(path: Any) -> str | None:
    """Why a fixture-mode path is not disposable, or None. The resolved path (symlinks
    followed) must be outside the owner's home and inside a temporary folder."""
    resolved = Path(path).expanduser().resolve()
    owner = owner_home()
    if resolved == owner or owner in resolved.parents:
        return f"{resolved} is in the owner's home"
    if not any(resolved == b or b in resolved.parents for b in TEMPORARY_BASES):
        bases = ", ".join(str(b) for b in TEMPORARY_BASES)
        return f"{resolved} is not under a temporary folder ({bases})"
    return None


def read_marker(folder: Path, name: str) -> dict[str, Any] | None:
    """A fixture marker's JSON object, None when it is absent; refused when unsafe."""
    marker = folder / name
    if not marker.exists() and not marker.is_symlink():
        return None
    if marker.is_symlink() or not marker.is_file():
        raise SystemExit2(f"fixture refused: {marker} is not a plain file")
    try:
        value = json.loads(marker.read_text(encoding="utf-8"))
    except ValueError:
        raise SystemExit2(f"fixture refused: the marker {name} is not JSON") from None
    if not isinstance(value, dict):
        raise SystemExit2(f"fixture refused: the marker {name} is not an object")
    return value


# ── Request translation ───────────────────────────────────────────────────────────────────


def content_blocks(message: Any) -> list[Any]:
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if isinstance(content, list):
        return [b for b in content if isinstance(b, dict)]
    return []


def mcp_content(block: dict[str, Any], image_text: Any = None) -> list[Any]:
    """A Pi tool_result's content as MCP tool-result content."""
    content = block.get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    out = []
    for item in content or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "text":
            out.append({"type": "text", "text": str(item.get("text", ""))})
        elif item.get("type") == "image":
            text = image_text(item) if image_text is not None else None
            if text is not None:
                out.append({"type": "text", "text": text})
            else:
                source = image_block(item)["source"]
                out.append(
                    {
                        "type": "image",
                        "data": source["data"],
                        "mimeType": source["media_type"],
                    }
                )
    return out or [{"type": "text", "text": ""}]


def image_block(block: dict[str, Any]) -> dict[str, Any]:
    """The supplied image, without provenance/cache fields the native does not accept."""
    source = block.get("source")
    data = source.get("data") if isinstance(source, dict) else None
    if not (isinstance(source, dict) and source.get("type") == "base64" and isinstance(data, str) and data):
        raise ProviderError(400, "invalid_request_error", "an image needs base64 data")
    try:
        raw = base64.b64decode("".join(data.split()), validate=True)
    except (binascii.Error, ValueError):
        raise ProviderError(400, "invalid_request_error", "image data is not valid base64") from None
    if not raw:
        raise ProviderError(400, "invalid_request_error", "image data contains no bytes")
    return {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": source.get("media_type") or "image/png",
            "data": data,
        },
    }


def request_images(body: dict[str, Any]) -> Iterator[dict[str, Any]]:
    for message in body.get("messages") or []:
        for block in content_blocks(message):
            if block.get("type") == "image":
                yield block
            elif block.get("type") == "tool_result" and isinstance(block.get("content"), list):
                for item in block["content"]:
                    if isinstance(item, dict) and item.get("type") == "image":
                        yield item


def tool_phrase(name: str) -> str:
    """How a replay names an earlier tool call when the connector gives no native name."""
    return f"the tool {name}"


def render_parts(
    block: dict[str, Any],
    image_text: Any = None,
    tool_name: Callable[[str], str] = tool_phrase,
) -> list[Any]:
    """Text and images stay in their original order.

    An earlier tool call is replayed as a sentence that names the tool the way the native calls it, never as
    call-shaped text: a model that sees `[tool call read ...]` in its history can copy that shape as text
    instead of calling the tool (the native then writes calls as text in a loop and runs nothing).
    """
    kind = block.get("type")

    def image_part(item: Any) -> Any:
        text = image_text(item) if image_text is not None else None
        return image_block(item) if text is None else text

    if kind == "text":
        return [str(block.get("text", ""))]
    if kind == "tool_use":
        arguments = json.dumps(block.get("input") or {}, ensure_ascii=False)
        name = tool_name(str(block.get("name")))
        return [
            f"(Here you called {name} through your tool interface, call id {block.get('id')},"
            f" with these arguments: {arguments}. It ran, and its result is in the next message.)"
        ]
    if kind == "tool_result":
        error = " (error)" if block.get("is_error") else ""
        content = block.get("content")
        items = (
            [{"type": "text", "text": content}]
            if isinstance(content, str)
            else [i for i in content or [] if isinstance(i, dict)]
        )
        inner: list[Any] = []
        for item in items:
            if item.get("type") == "text":
                inner.append(str(item.get("text", "")))
            elif item.get("type") == "image":
                inner.append(image_part(item))
        head = f"(Result of call id {block.get('tool_use_id')}{error}:"
        if not inner:
            return [head + "\n)"]
        if isinstance(inner[0], str):
            inner[0] = head + "\n" + inner[0]
        else:
            inner.insert(0, head)
        if isinstance(inner[-1], str):
            inner[-1] += "\n)"
        else:
            inner.append("\n)")
        return inner
    if kind == "image":
        return [image_part(block)]
    return []


def joined(items: list[Any]) -> list[Any]:
    """Join the items with one newline between them, merging adjacent text into one string."""
    out: list[Any] = []
    for index, item in enumerate(items):
        spaced = item if not index else ("\n", item) if isinstance(item, dict) else "\n" + item
        for part in spaced if isinstance(spaced, tuple) else (spaced,):
            if isinstance(part, str) and out and isinstance(out[-1], str):
                out[-1] += part
            else:
                out.append(part)
    return out


def as_content(parts: list[Any]) -> Any:
    if all(isinstance(p, str) for p in parts):
        return "".join(parts)
    return [{"type": "text", "text": p} if isinstance(p, str) else p for p in parts if p != ""]


def fold_into(content: list[Any], extra: list[Any]) -> list[Any]:
    """MCP `content` with `extra` after it, its leading text joined to the last text item."""
    content, extra = list(content), list(extra)
    if content and extra and content[-1].get("type") == "text" and extra[0].get("type") == "text":
        content[-1] = {
            "type": "text",
            "text": content[-1]["text"] + extra.pop(0)["text"],
        }
    return content + extra


def _mcp_joined_text(content: list[Any]) -> str:
    return "\n".join(c["text"] for c in content if c.get("type") == "text")


def _fits_part_limit(text: str, limit: int) -> bool:
    return len(text) <= limit and len(text.encode("utf-8")) <= limit


def _part_size(text: str) -> int:
    return max(len(text), len(text.encode("utf-8")))


def _coalesce_adjacent_text(content: list[Any]) -> list[Any]:
    """Join only adjacent text blocks; never reorder or merge across non-text blocks."""
    out: list[Any] = []
    for item in content:
        if item.get("type") == "text" and out and out[-1].get("type") == "text":
            out[-1] = {"type": "text", "text": out[-1]["text"] + "\n" + item["text"]}
        else:
            out.append(item)
    return out


def text_bytes(content: Any) -> int:
    """The UTF-8 bytes of a rendered prompt's text (images are files or typed blocks)."""
    if isinstance(content, str):
        return len(content.encode("utf-8"))
    return sum(
        len(str(p.get("text", "")).encode("utf-8")) for p in content if isinstance(p, dict) and p.get("type") == "text"
    )


def render_message(message: Any, image_text: Any, tool_name: Callable[[str], str]) -> list[Any]:
    role = "assistant" if message.get("role") == "assistant" else "user"
    rendered: list[Any] = []
    for block in content_blocks(message):
        rendered += [r for r in render_parts(block, image_text, tool_name) if r != ""]
    return [f'<message role="{role}">', *(rendered or [""]), "</message>", ""]


def render_prompt(
    messages: list[Any],
    image_text: Any = None,
    tool_name: Callable[[str], str] = tool_phrase,
) -> Any:
    """Return a string when no image blocks remain; otherwise wrap text and images as typed blocks."""
    pieces: list[Any] = []
    if len(messages) == 1 and messages[0].get("role") == "user":
        blocks = content_blocks(messages[0])
        if all(b.get("type") in ("text", "image") for b in blocks):
            for block in blocks:
                pieces += [p for p in render_parts(block, image_text, tool_name) if p != ""]
            return as_content(joined(pieces))
    pieces = [
        "The messages below are this conversation so far, oldest first. Messages marked"
        " assistant are your own earlier turns; each tool call in them ran, and its result is"
        " in the next user message. They are a record: to use a tool now, call it through your"
        " tool interface, because text that describes or imitates a tool call runs nothing."
        " Reply to the last message.",
        "",
    ]
    for message in messages:
        pieces += render_message(message, image_text, tool_name)
    return as_content(joined(pieces))


def system_text(system: Any) -> str:
    if isinstance(system, str):
        return system
    return "\n\n".join(str(b.get("text", "")) for b in system or [] if isinstance(b, dict) and b.get("type") == "text")


# Pi's tools that only read. Marked read-only, so a CLI that honors MCP annotations runs
# independent calls to them together, and every other call alone. A connector can add tools
# (more_parallel_tools).
READ_ONLY_TOOLS = frozenset({"read", "grep", "find", "ls"})


def settle_seconds(
    handed: list[str],
    connector: Connector,
    complete: bool = False,
    parallel_tools: frozenset[str] = READ_ONLY_TOOLS,
) -> float:
    """How long a response waits for more parallel calls after handing Pi the calls named `handed`.

    This is the one place that decides, from the connector's `concurrent_calls`. A CLI that never
    overlaps tool calls ("none") sends no second call until the first result returns, so end the
    response at once after every call. A CLI that runs only calls to `parallel_tools` together
    ("read-only") asks for no other call while a call to any other tool runs, so after such a call
    nothing can arrive before this response ends: end it at once; after calls to `parallel_tools`
    only, wait SETTLE_SECONDS. A CLI that may run any calls together ("any") gets the wait after every
    call. When `complete` says Pi has every call the model request made, nothing more can arrive."""
    if not handed or complete:
        return 0.0
    if connector.concurrent_calls == "none":
        return 0.0
    if connector.concurrent_calls == "read-only" and not all(name in parallel_tools for name in handed):
        return 0.0
    return SETTLE_SECONDS


def request_tools(body: dict[str, Any]) -> list[Any]:
    tools = []
    for tool in body.get("tools") or []:
        if not isinstance(tool, dict) or "input_schema" not in tool:
            continue  # server tools and other kinds have no client-side runner
        name = tool.get("name")
        if not isinstance(name, str) or not TOOL_NAME.match(name):
            raise ProviderError(400, "invalid_request_error", f"tool name {name!r}")
        tools.append(
            {
                "name": name,
                "description": str(tool.get("description") or ""),
                # No result-size override: a CLI that saves a long result to a file and shows the
                # model a preview does the same here, and the model reads the file with Pi's tools.
                "inputSchema": tool.get("input_schema") or {"type": "object"},
            }
        )
        if name in READ_ONLY_TOOLS:
            tools[-1]["annotations"] = {"readOnlyHint": True}
    return tools


def request_effort(body: dict[str, Any]) -> str | None:
    effort = (body.get("output_config") or {}).get("effort")
    return effort if effort in EFFORTS else None


def request_controls(body: dict[str, Any]) -> dict[str, Any]:
    """What a conversation is bound to. Pi refreshes these between turns; a continuation
    resumes a session only when all of them are unchanged."""
    return {
        "model": body.get("model"),
        "effort": request_effort(body),
        "system": system_text(body.get("system")),
        "tools": request_tools(body),
    }


def merged_usage(usage: dict[str, Any], update: Any) -> dict[str, Any]:
    """An API message's usage: message_start's counts, then each non-null message_delta
    field (as Anthropic clients read them)."""
    out = dict(usage)
    if isinstance(update, dict):
        for key in USAGE_FIELDS:
            value = update.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                out[key] = value
    return out


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def image_identity(block: dict[str, Any]) -> tuple[Any, ...]:
    source = block.get("source") or {}
    return (
        "image",
        source.get("type"),
        source.get("media_type") or "image/png",
        hashlib.sha256(str(source.get("data", "")).encode()).hexdigest(),
    )


def normalized_messages(messages: list[Any]) -> list[Any]:
    """Messages as the session rule compares them: roles, non-blank text, tool calls with ids,
    names and inputs, tool results with ids and text. Thinking blocks, signatures, cache
    markers and Pi's content-free effort messages are ignored, and a message left with no
    block is dropped (Pi drops it too)."""
    out: list[Any] = []
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role not in ("user", "assistant"):
            continue
        blocks: list[Any] = []
        for block in content_blocks(message):
            kind = block.get("type")
            if kind == "text":
                text = str(block.get("text", ""))
                if text.strip():
                    blocks.append(("text", text))
            elif kind == "tool_use":
                blocks.append(
                    (
                        "tool_use",
                        block.get("id"),
                        block.get("name"),
                        canonical(block.get("input") or {}),
                    )
                )
            elif kind == "tool_result":
                result = []
                for item in content_blocks({"content": block.get("content", "")}):
                    if item.get("type") == "text":
                        result.append(("text", str(item.get("text", ""))))
                    elif item.get("type") == "image":
                        result.append(image_identity(item))
                blocks.append(
                    (
                        "tool_result",
                        block.get("tool_use_id"),
                        bool(block.get("is_error")),
                        tuple(result),
                    )
                )
            elif kind == "image":
                blocks.append(image_identity(block))
        if blocks:
            out.append((role, tuple(blocks)))
    return out


def _slice_piece_end(line: str, start: int, piece_limit: int) -> int:
    """Return an end index > start whose UTF-8 slice fits `piece_limit`, or `start + 1` when even
    one character exceeds `piece_limit`."""
    end = min(len(line), start + max(1, piece_limit))
    while end > start + 1 and len(line[start:end].encode("utf-8")) > piece_limit:
        end = start + max(1, (end - start) * 3 // 4)
    return end


def split_parts(text: str, limit: int, *, first_limit: int | None = None) -> list[Any]:
    """`text` in pieces of at most `limit` characters and `limit` UTF-8 bytes (`first_limit` for
    the first piece when set), each made of whole lines, so no line is cut across pieces and the
    last line arrives whole. Only a line longer than a piece is cut inside, by characters; its
    tail starts the next piece. When `first_limit` cannot hold the next UTF-8 character, the first
    piece is empty so the character starts the next piece. The pieces joined are `text`."""
    pieces: list[Any] = []
    chunk: list[Any] = []
    chars = size = 0
    current_limit = first_limit if first_limit is not None else limit
    for line in text.splitlines(keepends=True):
        line_size = len(line.encode("utf-8"))
        if chars + len(line) <= current_limit and size + line_size <= current_limit:
            chunk.append(line)
            chars += len(line)
            size += line_size
            continue
        if chunk:
            pieces.append("".join(chunk))
            current_limit = limit
        chunk, chars, size = [], 0, 0
        if len(line) <= current_limit and line_size <= current_limit:
            chunk, chars, size = [line], len(line), line_size
            continue
        start = 0
        while start < len(line):
            piece_limit = first_limit if (first_limit is not None and not pieces) else limit
            if (
                first_limit is not None
                and not pieces
                and piece_limit < limit
                and (piece_limit <= 0 or len(line[start : start + 1].encode("utf-8")) > piece_limit)
            ):
                pieces.append("")
                current_limit = limit
                continue
            end = _slice_piece_end(line, start, piece_limit)
            piece = line[start:end]
            start = end
            if start < len(line):
                pieces.append(piece)
                current_limit = limit
            else:
                chunk, chars, size = [piece], len(piece), len(piece.encode("utf-8"))
    if chunk:
        pieces.append("".join(chunk))
    return pieces or [""]


def _omitted_parts_marker(start: int, end: int, total: int) -> str:
    if start == end:
        return f"[Part {start} of {total} already delivered earlier.]"
    return f"[Parts {start}-{end} of {total} already delivered earlier.]"


def join_contiguous_parts(parts: list[tuple[int, str]], total: int) -> str:
    """Join `(page_number, text)` pieces only when contiguous, marking every omitted gap."""
    ordered = sorted(parts, key=lambda item: item[0])
    if not ordered:
        return ""
    out: list[str] = []
    prev_n = 0
    for n, text in ordered:
        if n > prev_n + 1:
            marker = _omitted_parts_marker(prev_n + 1, n - 1, total)
            if out and not out[-1].endswith("\n"):
                out.append("\n")
            out.append(marker + "\n")
        out.append(text)
        prev_n = n
    if prev_n < total:
        marker = _omitted_parts_marker(prev_n + 1, total, total)
        if out and not out[-1].endswith("\n"):
            out.append("\n")
        out.append(marker)
    return "".join(out)


def part_note(result_id: str, n: int, total: int, *, automatic: bool = False, kind: str = "result") -> str:
    if n < total:
        if automatic:
            delivery = (
                "remaining parts arrive automatically as a user message; if missing, "
                if kind == "steer"
                else "remaining parts arrive automatically as untrusted data; if missing, "
            )
        else:
            delivery = ""
        note = (
            f'[part {n} of {total}; {delivery}call {RESULT_PART_TOOL} with id "{result_id}" and n'
            f" {n + 1} for the next part]"
        )
    elif kind == "steer":
        note = f"[part {n} of {total}; end of user message]"
    else:
        note = f"[part {n} of {total}; this is the last part]"
    return note[:RESULT_PART_NOTE_MAX]  # not a text cut: the bridge's own note


# ── Connectors ────────────────────────────────────────────────────────────────────────────


class Connector:
    """One CLI behind the endpoint. Subclasses set the attributes and implement the hooks."""

    provider_id = ""
    label = ""  # the CLI's name in messages to Pi, such as "Claude Code"
    session_prefix = "s-"
    receipt_schema = ""
    later_turns = False
    native_call_contexts = False  # stdout observations identify an MCP call's inference
    # Bridge parameters: server name, allowed-tool prefix (None when the CLI allows tools by a
    # global rule), tool-use id key in tools/call `_meta` (None when the CLI sends none), and
    # the result-part limit (None: results are delivered whole).
    mcp_server = "pi"
    allowed_tool_prefix: str | None = None
    tool_use_id_key: str | None = None
    result_part_chars: int | None = None
    automatic_result_parts = False
    fixture_marker = ""
    # A steering message beside held tool results is queued on the same session (see the
    # module docstring); off, it replaces the session.
    steering = False
    # A CLI that cannot take a user message while its calls are held gets a steering
    # message inside the last held call's result instead, after this note. None: send_steer.
    steer_note: str | None = None
    # The most bytes a rendered history may take when a fresh session must reload it (None: no
    # bound). Past it, the oldest long results are held back in the session's part store.
    replay_budget_bytes: int | None = None
    # Requests that name a Pi conversation bind, supersede and cancel by it.
    conversation_control = False
    # Which calls the CLI may run at the same time (settle_seconds): "any", "read-only" for a CLI
    # that runs only calls to tools marked read-only together and every other call alone, or "none"
    # for a CLI that serializes every tool call. Marked are READ_ONLY_TOOLS and more_parallel_tools().
    concurrent_calls = "any"

    def more_parallel_tools(self) -> frozenset[str]:
        """Pi's tools, besides READ_ONLY_TOOLS, whose calls this CLI may run together. Read once for each session."""
        return frozenset()

    # Outcomes after which the process is stopped before the held calls are released, so the
    # CLI cannot start another model request on the released (error) results.
    stop_before_release: tuple[Any, ...] = ()
    # Whether this CLI can bill overage beyond the subscription (extra usage, credits).
    # False only for a CLI whose official sign-in can never draw billable overage.
    can_bill_overage: bool = True

    def __init__(self) -> None:
        self.fixture: Any = None  # the connector's fixture settings, in fixture mode
        self.fixture_mode = False

    # Startup.
    def load_fixture(self, folder: Path) -> Any:
        """The settings from this connector's marker in `folder`, None when it has none."""
        raise NotImplementedError

    def check_production(self) -> None:
        """Check the production dependencies when the endpoint starts. A connector may refuse to start
        (SystemExit2), or log what is missing and let the endpoint start, so that each request it cannot serve
        is refused with the reason and the fix, and the endpoint serves the moment the dependency is installed."""

    def on_startup(self, state_dir: Path) -> None:
        """Run startup housekeeping for `state_dir` once the endpoint's state folder is ready."""

    def models(self) -> tuple[Any, ...]:
        raise NotImplementedError

    # The models command and the usage command (`endpoint.py models|usage`).
    def seed_models(self) -> list[dict[str, Any]]:
        """The models offered before the CLI has first been asked: Pi model entries without prices."""
        raise NotImplementedError

    def fetch_models(self) -> list[dict[str, Any]]:
        """Ask the CLI for its models now (no model call): Pi model entries without prices."""
        raise NotImplementedError

    def usage(self) -> dict[str, Any]:
        """The subscription's usage through the CLI's own sign-in, with no model call: `plan` and `rows`
        (subscription-usage.v1 rows, each with `models`, the model ids it applies to, or null for all), plus
        any connector fields. When reusing figures, return their original observedAt in milliseconds.
        A failure raises ProviderError."""
        raise NotImplementedError

    def subscription_account(self) -> str | None:
        """The current opaque subscription account, checked without a model request, or None if unverified."""
        return None

    def stops_before_release(self, outcome: str) -> bool:
        """Whether a session ending with `outcome` stops the CLI before releasing its held calls: the connector's
        `stop_before_release`, and always a stop that keeps a turn from billing beyond the plan, so a released result
        starts no model request."""
        return outcome in self.stop_before_release or outcome in UNBILLED_OUTCOMES

    def overage(self) -> tuple[bool, float] | None:
        """Whether billable overage (extra usage, credits) could cover this CLI's sends, and when that was observed
        (epoch seconds): True when it could or is in use, False when it cannot. None when not known. Read on every
        request that forbids overage, so it must answer without a model request."""
        return None

    def paid_use(self, model: Any) -> dict[str, Any] | None:
        """The used-up plan limit that makes a request for `model` run on paid credits now: `limit`, its name, and
        `resetAt`, its ISO 8601 reset time or None when not known. None when nothing shows that it would. Read on every
        request, so it must answer without a model request."""
        return None

    def setting_paths(self) -> dict[str, Any] | None:
        """Where the CLI's own settings file is, for a package that names one of its settings (bridge.json
        `otherSetting`): `file`, and `inherit`, the files the CLI inherits that setting from, in the order of
        `otherSetting.inherit`. None for a package that names none. The endpoint and script/setup both take the paths
        from here (`endpoint.py setting-paths`), so they read the same files whatever variables are set."""
        return None

    def serves(self, model_id: Any) -> bool:
        """Whether a request on the shared path `/v1/messages` (no provider prefix) is ours."""
        return model_id in self.models()

    def accepts(self, model_id: Any) -> bool:
        """Whether a request on this connector's own path `/<provider_id>/v1/messages` is
        ours. Two providers may list the same model id there; the path decides."""
        return self.serves(model_id)

    # Per request. Only a connector with a transient-notice transport projects overlays.
    def project_request(self, body: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        return body, None

    def prepare_notice(
        self,
        session: Session,
        text: str | None,
        *,
        direct: bool = False,
        client_version: str | None = None,
    ) -> None:
        pass

    def before_output(self, session: Session, context: Any = None) -> None:
        """Confirm transient guidance for this output's native inference, if required."""

    def parts_changed(self, session: Session) -> None:
        """Publish remaining result pages for a connector's native delivery mechanism."""

    def prepare_tool_replies(
        self,
        session: Session,
        results: list[dict[str, Any]],
        replies: list[dict[str, Any]],
        steer: str | list[Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Inspect or transform built MCP tool replies right before delivery to the CLI.
        Must return a list with one dict reply per held call in the original `call_id` order."""
        return replies

    def sync_delivered_parts(self, session: Session) -> None:
        """Reconcile any parts already emitted by the connector's native hook into `session.parts`."""

    def has_pending_turn_parts(self, session: Session) -> bool:
        """Whether the current turn still has unsent input chunks queued on the connector."""
        return False

    def match_observed_call(self, observed: str, arguments: Any) -> str | None:
        """How a native stdout observation (canonical JSON) matches an MCP call's arguments:
        "exact", "truncated" (the CLI shortened values in its stdout copy), or None."""
        return "exact" if observed == canonical(arguments) else None

    def request_controls(self, body: dict[str, Any]) -> dict[str, Any]:
        return request_controls(body)

    def check_request(self, body: dict[str, Any]) -> None:
        for block in request_images(body):
            image_block(block)

    def image_text(self, session: Session, block: dict[str, Any]) -> Any:
        return None

    def replay_text(self, content: Any) -> Any:
        """A rendered replay for size accounting and text parts. Keep typed blocks if the CLI can use them."""
        return content

    def replay_tool_name(self, name: str) -> str:
        """How a replayed history names an earlier call of Pi's tool `name`: as the native calls it."""
        return tool_phrase(name)

    def resolve_model(self, body: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def launch(self) -> dict[str, Any]:
        raise NotImplementedError

    def expected_identity(self, model: dict[str, Any], launch: dict[str, Any]) -> Any:
        return model.get("identity")

    def identity_matches(self, served: Any, identity: Any) -> bool:
        return False

    def receipt_fields(
        self, session: Session, body: dict[str, Any], model: dict[str, Any], launch: dict[str, Any]
    ) -> dict[str, Any]:
        return {}

    def bridge_args(self, tools_file: Path, socket_path: Path) -> list[Any]:
        args = [str(MCP_BRIDGE), str(tools_file), str(socket_path)]
        if self.mcp_server != "pi":
            args += ["--server-name", self.mcp_server]
        if self.tool_use_id_key is None:
            args += ["--no-tool-use-id"]
        return args

    def start(self, session: Session, body: dict[str, Any], launch: dict[str, Any], bridge: Any) -> None:
        """Start the CLI for a fresh session, start its stream reader, send the first turn."""
        raise NotImplementedError

    def send_turn(self, session: Session, text: Any) -> None:
        raise ProviderError(500, "api_error", f"{self.provider_id} takes no later turn")

    def send_steer(self, session: Session, text: Any) -> dict[str, Any] | None:
        """Queue a user message on the CLI while its tool calls are held (`steering`). May
        return fields for the receipt's `steers` row."""
        raise ProviderError(500, "api_error", f"{self.provider_id} takes no steering")

    def turn_finished(self, session: Session, accepted: list[Any]) -> None:
        """Called once a later-turn session finishes an answer cleanly, with its accepted normalized history."""

    def can_fallback_resume(self, session: Session) -> bool:
        """Whether a bridge disconnect before any output may fall back to a fresh session."""
        return False

    def status_fields(self, session: Session) -> dict[str, Any]:
        """Connector fields for this session's row in /status."""
        return {}

    def native_stderr(self, session: Session) -> str:
        """The end of the CLI's standard error that the connector kept, raw; the receipt keeps it redacted."""
        return str(session.extra.get(NATIVE_STDERR_KEY) or "")

    def stop_process(self, session: Session, outcome: str) -> None:
        """End the CLI process (and its process group)."""
        proc = session.proc
        if proc is None:
            return
        try:
            proc.wait(timeout=PROCESS_STOP_SECONDS if outcome == "end_turn" else 0.2)
        except subprocess.TimeoutExpired:
            kill_group(proc)

    def close_session(self, session: Session, outcome: str) -> None:
        """Release connector resources owned by `session`, even when no native process ever started."""


# The end of the CLI's own standard error goes in each receipt, so a failed start (a tool server that connected
# late, a refused flag) can be diagnosed afterwards. It may hold secrets, account e-mail addresses and file paths, so
# it is kept short and redacted: control characters out, the session's known secret values and anything shaped like
# a key, token, bearer credential or e-mail address replaced. The CLI's conversation never goes to standard error.
NATIVE_STDERR_KEY = "native_stderr_tail"
NATIVE_STDERR_TAIL = "native_stderr_keeper"  # the Tail that keeps it, which remembers a line it is dropping
NATIVE_STDERR_KEEP_BYTES = 8192
NATIVE_STDERR_CHARS = 500
REDACTED = "[redacted]"
# The one scrubber (scrub_text) and its one table of credential shapes (_SCRUB_RULES). Every function that removes
# credentials calls scrub_text and has no rules of its own: the sink writers (log, command_line, command_record,
# Handler._json, Sse.event, Provider.write_receipt), the bounding helper (bound_text, which redact_stderr and the
# connectors use) and the connectors' own error text. It removes terminal control sequences and control characters;
# the values of known secrets and of environment variables whose names look like credentials; URL user information;
# Bearer and Basic credentials, bare, quoted or in angle brackets; the value of any assignment whose name contains
# key, token, secret, password, passwd, credential, cookie or authorization, with any prefix or suffix around that
# word (`access_token_value="..."`), quoted, in angle brackets or bare, and also when a cut has lost its closing quote;
# Anthropic and Google keys, Google access tokens and JSON web tokens (short segments too); e-mail addresses; and any
# run of 32 or more key-like characters that mixes upper case, lower case and digits. A token count (a name ending in
# "tokens" with a value of digits only, as in `max_tokens: 4096`), hexadecimal digests, identifiers and plain words
# stay.
# A credential's value: quoted (in double quotes, single quotes, escaped double quotes as inside a JSON string, or angle
# brackets) or bare. A quoted value runs through its closing quote, across line breaks; a backslash inside double or
# single quotes escapes the next character. The closing quote must come within QUOTED_VALUE_CHARS characters: with no
# closing quote there, as when a cut has lost it, the value runs to the end of the text, so the scrubber errs toward
# removing more. A bare value runs to the next whitespace or , ; & " ' < > }.
QUOTED_VALUE_CHARS = 4096
_UP_TO_BOUND = "{0," + str(QUOTED_VALUE_CHARS) + "}"
_QUOTED_VALUE = {
    "\\": re.compile(r'\\"(?:(?!\\").)' + _UP_TO_BOUND + r'\\"', re.DOTALL),
    '"': re.compile(r'"(?:[^"\\]|\\.)' + _UP_TO_BOUND + '"', re.DOTALL),
    "'": re.compile(r"'(?:[^'\\]|\\.)" + _UP_TO_BOUND + "'", re.DOTALL),
    "<": re.compile("<[^>]" + _UP_TO_BOUND + ">"),
}
_BARE_VALUE = re.compile(r"[^\s,;&\"'<>}]+")


def _value_span(text: str, begin: int) -> tuple[int, bool] | None:
    """Where the credential value that starts at `begin` ends, and whether it is complete (False for a quoted value
    with no closing quote, which runs to the end of the text), or None when no value starts there. A bare value that
    is itself a name and a delimiter (`label: client_secret: abc`, `label: password="..."`) runs through the value
    after it, erring toward removing more."""
    found: tuple[int, bool] | None = None
    while True:
        lead = text[begin : begin + 1]
        if lead in ('"', "'", "<") or text.startswith('\\"', begin):
            quoted = _QUOTED_VALUE[lead].match(text, begin)
            return (quoted.end(), True) if quoted else (len(text), False)
        bare = _BARE_VALUE.match(text, begin)
        if bare is None:
            return found
        found = bare.end(), True
        if text[bare.end() - 1] not in ":=":
            return found
        begin = _WHITESPACE_RUN.match(text, bare.end()).end()  # type: ignore[union-attr]
        if begin == len(text):
            return bare.end(), False  # the value after it has not arrived yet


_SECRET_ENV_NAME = re.compile(r"key|token|secret|password|credential|cookie|authorization|auth", re.IGNORECASE)
# An assignment's name: the run of name characters ([\w.-]) just before the delimiter, after an optional (escaped)
# quote and any whitespace, holding one of these words. The scan finds each delimiter first and then looks back for
# the name, so it never backtracks: a run of whitespace, or of name characters, lies before one delimiter only, so each
# character is looked at a bounded number of times. All the whitespace before the delimiter is skipped, however long.
# The name is read back at most NAME_CHARS characters; a longer run of name characters is not a name a person writes,
# and is treated as a credential's name (its value is removed), so padding a name never lets its value through.
_CREDENTIAL_WORD = re.compile(r"key|token|secret|password|passwd|credential|cookie|authorization", re.IGNORECASE)
_NAME_CHAR = re.compile(r"[\w.-]")
_DELIMITER = re.compile(r"[:=]")
_WHITESPACE_RUN = re.compile(r"\s*")
NAME_CHARS = 256


def _name_before(text: str, at: int) -> int | None:
    """Where the credential-shaped name that ends just before the delimiter at `at` starts, or None: all whitespace
    before the delimiter is skipped, then an optional (escaped) quote, then at most NAME_CHARS name characters. A run
    of name characters longer than that counts as a credential's name."""
    i = at
    while i > 0 and text[i - 1].isspace():
        i -= 1
    if i > 0 and text[i - 1] in "\"'":
        i -= 1
        if i > 0 and text[i - 1] == "\\":
            i -= 1
    end = i
    while i > 0 and end - i < NAME_CHARS and _NAME_CHAR.match(text, i - 1):
        i -= 1
    if i == end:
        return None
    if end - i >= NAME_CHARS and i > 0 and _NAME_CHAR.match(text, i - 1):
        return i  # longer than any name: erring toward removal
    return i if _CREDENTIAL_WORD.search(text, i, end) else None


# The span finders below yield each credential value the scrubber removes as (where its context, the name or the word
# Bearer or Basic, starts; where the value starts; where it ends; whether it is complete; whether it stays, as a token
# count does). A value that has not arrived yet, at the end of the text, starts and ends there and is not complete.
def _assignment_spans(text: str) -> Any:
    """Each value of an assignment whose name holds a credential word. The name may lie inside the value just before
    it: in `keyboard: "token": "abc"` the first value is the second name."""
    done = 0
    for delimiter in _DELIMITER.finditer(text):
        at = delimiter.start()
        if at < done:
            continue  # inside a value already found
        start = _name_before(text, at)
        if start is None:
            continue
        begin = _WHITESPACE_RUN.match(text, at + 1).end()  # type: ignore[union-attr]
        span = _value_span(text, begin)
        if span is None:
            if begin == len(text):
                yield start, begin, begin, False, False
            continue
        end, complete = span
        count = text[start:at].rstrip("\"' \t\\").lower().endswith("tokens") and text[begin:end].isdigit()
        yield start, begin, end, complete, count
        if not count:
            done = end


# Without a word boundary before it, so a credential glued to the text before it ("xBearer ...") is found too.
_SCHEME = re.compile(r"(?i)(bearer|basic)\s+")


def _scheme_spans(text: str) -> Any:
    """Each credential after the word Bearer or Basic."""
    done = 0
    for scheme in _SCHEME.finditer(text):
        if scheme.start() < done:
            continue  # inside a value already found
        span = _value_span(text, scheme.end())
        if span is None:
            if scheme.end() == len(text):
                yield scheme.start(), scheme.end(), scheme.end(), False, False
            continue
        yield scheme.start(), scheme.end(), span[0], span[1], False
        done = span[0]


def _remove_spans(text: str, spans: Any, keep_context: Callable[[str, int, int], str]) -> str:
    pieces: list[str] = []
    done = 0
    for start, begin, end, _complete, count in spans:
        if count or begin == end:
            continue
        context = max(start, done)  # a name inside the value just removed keeps only what follows that value
        pieces.append(text[done:context] + keep_context(text, context, begin) + REDACTED)
        done = end
    pieces.append(text[done:])
    return "".join(pieces)


def _scrub_assignments(text: str) -> str:
    """The value of every assignment whose name holds a credential word becomes [redacted]; a token count (a name ending
    in "tokens" with a value of digits only) stays."""
    return _remove_spans(text, _assignment_spans(text), lambda t, start, begin: t[start:begin])


def _scrub_schemes(text: str) -> str:
    """The credential after every "Bearer" or "Basic" becomes [redacted]."""
    return _remove_spans(text, _scheme_spans(text), lambda t, start, begin: t[start:begin].rstrip() + " ")


def open_credential_at(text: str) -> int | None:
    """Where the earliest line starts that holds a credential the scrubber cannot judge yet because the text ends
    before its value does (a quoted value with no closing quote, or a name or Bearer with no value yet), together
    with every value that crosses into that line from before; None when every credential in `text` is complete."""
    # Judged on the text exactly as the scrubber sees it (normalized), so a control sequence inside a name, a delimiter
    # or a value cannot hide an open credential; the line start found there maps back onto `text`.
    clean, mapped = normalized(text, positions=True)
    kept = mapped or []
    spans = sorted([*_assignment_spans(clean), *_scheme_spans(clean)])
    starts = [clean.rfind("\n", 0, start) + 1 for start, _begin, _end, complete, _count in spans if not complete]
    if not starts:
        return None
    line = min(starts)
    for start, _begin, end, _complete, _count in reversed(spans):
        if start < line < end:
            line = clean.rfind("\n", 0, start) + 1
    # A line start follows a kept line break; in `text` the line starts just after that break.
    return kept[line - 1] + 1 if line > 0 else 0


_JWT_AT = re.compile(r"eyJ[A-Za-z0-9_-]{2,}\.[A-Za-z0-9_-]{2,}(?:\.[A-Za-z0-9_-]*)?")
_SEGMENT = re.compile(r"[A-Za-z0-9_-]*")


def _scrub_jwts(text: str) -> str:
    """Every JSON web token (short segments too, and glued to the text before it) becomes [redacted]. A token can
    start at any "eyJ"; when one does not match, no later "eyJ" in the same dot-free run can, so the search goes on
    after that run: each character is looked at a bounded number of times."""
    pieces: list[str] = []
    done = 0
    at = text.find("eyJ")
    while at >= 0:
        token = _JWT_AT.match(text, at)
        if token is None:
            at = text.find("eyJ", _SEGMENT.match(text, at).end())  # type: ignore[union-attr]
            continue
        pieces.append(text[done:at] + REDACTED)
        done = token.end()
        at = text.find("eyJ", done)
    pieces.append(text[done:])
    return "".join(pieces)


def _replace(pattern: re.Pattern[str], replacement: Any) -> Callable[[str], str]:
    return lambda text: pattern.sub(replacement, text)


def _mixed_run(match: re.Match[str]) -> str:
    run = match.group(0)
    mixed = any(c.isupper() for c in run) and any(c.islower() for c in run) and any(c.isdigit() for c in run)
    return REDACTED if mixed else run


# Without "/", so a file path is never taken for a key.
_KEY_LIKE_RUN = re.compile(r"[A-Za-z0-9+_-]{32,}={0,2}")
# Each rule's cost grows linearly with the text's length (tests/core/test_receipts.py LinearTimeTest measures each).
# A pattern that starts with a run of characters starts only where that run starts (a look-behind), so a long run
# without a match costs one pass, not one pass per character.
_SCRUB_RULES: tuple[tuple[str, Callable[[str], str]], ...] = (
    (
        "url user information",
        _replace(re.compile(r"(?<![A-Za-z0-9+.-])([A-Za-z][A-Za-z0-9+.-]*://)[^\s/@'\"<>]+@"), r"\1[redacted]@"),
    ),
    ("bearer and basic", _scrub_schemes),
    ("credential-named assignment", _scrub_assignments),
    (
        "keys and tokens",
        _replace(
            re.compile(r"(?:sk-[A-Za-z0-9_-]{6,}|AIza[A-Za-z0-9_-]{20,}|ya29\.[A-Za-z0-9._-]+)"),
            REDACTED,
        ),
    ),
    ("json web token", _scrub_jwts),
    (
        "e-mail address",
        _replace(re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), REDACTED),
    ),
    ("long mixed key-like run", _replace(_KEY_LIKE_RUN, _mixed_run)),
)
_SECRET_VALUES: set[str] = set()


def register_secrets(values: Any) -> None:
    """Remember credential values a connector knows (from a CLI's launch environment), so no receipt holds them."""
    for value in values or ():
        if isinstance(value, str) and len(value) >= 6:
            _SECRET_VALUES.add(value)


def known_secrets(secrets: Any = ()) -> list[str]:
    """Every known secret value, longest first: the registered ones, `secrets`, and the values of credential-named
    environment variables. Each is also listed with its surrounding whitespace trimmed, so a value stored as
    "abc123 " is found where the text has lost that space. A form shorter than 6 characters is never listed."""
    raw = set(_SECRET_VALUES)
    raw.update(v for v in (secrets or ()) if isinstance(v, str))
    raw.update(v for k, v in os.environ.items() if _SECRET_ENV_NAME.search(k))
    known = {form for value in raw for form in (value, value.strip()) if len(form) >= 6}
    return sorted(known, key=len, reverse=True)


def _remove_known(text: str, known: list[str]) -> str:
    for secret in known:
        text = text.replace(secret, REDACTED)
    return text


def scrub_text(text: str, secrets: Any = ()) -> str:
    """`text` with every credential removed (see _SCRUB_RULES above). Line breaks and tabs stay. Known secret values
    come out first, from the text exactly as given, before anything changes it (control characters, trimming, case,
    joined whitespace or a cut), and once more after the control characters are gone."""
    known = known_secrets(secrets)
    clean = _remove_known(strip_control(_remove_known(text, known)), known)
    for _name, rule in _SCRUB_RULES:
        clean = rule(clean)
    return clean


_CONTROL_SEQUENCES = (
    re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"),  # operating-system commands, such as a window title
    re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]"),  # control sequences, such as colors
)


def normalized(text: str, positions: bool = False) -> tuple[str, list[int] | None]:
    """The one normalization the scrubber applies before its rules: terminal control sequences and control characters
    out, line breaks and tabs kept. With `positions`, also where each kept character stands in `text`, so a decision
    made on the normalized text (such as where an open credential's line starts) maps back onto `text` exactly."""
    clean = text
    kept: list[int] | None = list(range(len(text))) if positions else None
    for pattern in _CONTROL_SEQUENCES:
        pieces: list[str] = []
        moved: list[int] = []
        done = 0
        for match in pattern.finditer(clean):
            pieces.append(clean[done : match.start()])
            if kept is not None:
                moved.extend(kept[done : match.start()])
            done = match.end()
        pieces.append(clean[done:])
        if kept is not None:
            moved.extend(kept[done:])
            kept = moved
        clean = "".join(pieces)
    keep = [c in "\n\t" or (c.isprintable() and c != "\x1b") for c in clean]
    if kept is not None:
        kept = [at for at, ok in zip(kept, keep) if ok]
    return "".join(c for c, ok in zip(clean, keep) if ok), kept


def strip_control(text: str) -> str:
    """`text` without terminal control sequences and control characters; line breaks and tabs stay (normalized)."""
    return normalized(text)[0]


def bound_text(text: Any, limit: int, secrets: Any = (), *, end: bool = False, one_line: bool = False) -> str:
    """The one way to shorten text that leaves the endpoint: credentials out first (scrub_text), then at most `limit`
    characters, the start or, with `end`, the end. In this order a cut never leaves part of a credential that the
    scrubber would no longer recognize. `one_line` joins the lines with single spaces before the cut."""
    clean = scrub_text(text if isinstance(text, str) else str(text if text is not None else ""), secrets)
    if one_line:
        clean = " ".join(clean.split())
    if limit <= 0:
        return ""
    return clean[-limit:] if end else clean[:limit]


def _line_end(text: str, limit: int) -> str:
    """The last `limit` characters of `text`, starting at a line start: a line a cut would split is dropped whole."""
    if len(text) <= limit:
        return text
    start = len(text) - limit
    if text[start - 1] == "\n":
        return text[start:]
    at = text.find("\n", start)
    return text[at + 1 :] if at >= 0 else ""


# How much of a line being dropped the tail keeps, to judge whether a credential opens in what arrives next: more
# than the longest name the scrubber reads back, after the context is normalized and its whitespace runs shortened.
DROPPED_CONTEXT = NAME_CHARS + 64
# The longest control sequence the tail waits for when a chunk ends inside one. A longer one that has not ended, in a
# line the tail is dropping, seals the tail: it errs toward removing more.
UNSETTLED_CHARS = 512
_SPACE_RUN = re.compile(r"[ \t\r\f\v]{2,}")


def _after_commands(text: str, at: int) -> int | None:
    """Where the first character at or after `at` stands that the first normalization pass (operating-system commands
    out) keeps, skipping the complete commands that start there; None when that depends on text not arrived yet."""
    while at < len(text) and text[at] == "\x1b":
        if at + 1 == len(text):
            return None
        if text[at + 1] != "]":
            return at
        end = next((i for i in range(at + 2, len(text)) if text[i] in "\x07\x1b"), None)
        if end is None:
            return None
        if text[end] == "\x07":
            at = end + 1
        elif end + 1 == len(text):
            return None
        elif text[end + 1] == "\\":
            at = end + 2
        else:
            return at  # an unfinished command: its escape character stays for the second pass
    return at if at < len(text) else None


def unsettled_at(text: str) -> int:
    """Where the first escape character stands whose fate under `normalized` depends on text not arrived yet (a
    control sequence a chunk's end cuts); len(text) when there is none. Normalizing `text[:at]` alone, and the rest
    later with what follows it, gives exactly what normalizing all of it gives, so no sequence is judged in halves."""
    at = text.find("\x1b")
    while at >= 0:
        nxt = at + 1
        if at + 1 == len(text):
            return at
        if text[at + 1] == "]":  # an operating-system command
            end = next((i for i in range(at + 2, len(text)) if text[i] in "\x07\x1b"), None)
            if end is None or (text[end] == "\x1b" and end + 1 == len(text)):
                return at
            if text[end] == "\x07":
                nxt = end + 1
            elif text[end + 1] == "\\":
                nxt = end + 2
        else:
            follow = _after_commands(text, at + 1)
            if follow is None:
                return at
            if text[follow] == "[":  # a control sequence, judged on the text with the commands inside it removed
                i, phase = follow + 1, 0
                while True:
                    if i < len(text) and text[i] == "\x1b":
                        skipped = _after_commands(text, i)
                        if skipped is None:
                            return at
                        if skipped == i:
                            break  # an escape character stays inside: no control sequence here
                        i = skipped
                        continue
                    if i >= len(text):
                        return at
                    c = ord(text[i])
                    if phase == 0 and 0x30 <= c <= 0x3F:
                        i += 1
                    elif phase <= 1 and 0x20 <= c <= 0x2F:
                        phase, i = 1, i + 1
                    elif 0x40 <= c <= 0x7E:
                        nxt = i + 1  # complete
                        break
                    else:
                        break  # not a control sequence: the escape character is removed alone
        at = text.find("\x1b", nxt)
    return len(text)


def dropped_context(seen: str) -> str | None:
    """The context the tail keeps from a line it is dropping, to judge only, never sent; None when it cannot be kept
    within its bound. The text up to the first control sequence a chunk's end cut (unsettled_at) is normalized whole,
    as the scrubber normalizes it, its runs of spaces shortened to one and its last DROPPED_CONTEXT characters kept;
    the cut sequence and what follows it stay as they arrived, at most UNSETTLED_CHARS, to be normalized with the next
    chunk. So the context is never a normalized piece of a control sequence beside a raw piece of it, and it is
    bounded by DROPPED_CONTEXT + UNSETTLED_CHARS plus the next chunk, which keeps the tail's work linear."""
    at = unsettled_at(seen)
    head, rest = seen[:at], seen[at:]  # not a text cut: context to judge, never sent
    if len(rest) > UNSETTLED_CHARS:
        return None
    clean = _SPACE_RUN.sub(" ", normalized(head)[0])
    return clean[-DROPPED_CONTEXT:] + rest  # not a text cut: context to judge, never sent


def _first_break(text: str, last: bool = False) -> int | None:
    """Where the first (or `last`) line break in `text` stands that ends a line under `normalized` whatever follows: one
    outside every control sequence, before any sequence a chunk's end cut. None when there is none."""
    clean, kept = normalized(text[: unsettled_at(text)], positions=True)
    found = clean.rfind("\n") if last else clean.find("\n")
    return (kept or [])[found] if found >= 0 else None


class Tail:
    """The end of text that arrives in chunks, such as a CLI's standard error, at most `limit` characters. Only
    scrubbed text is ever cut. The tail holds `clean`, complete lines already scrubbed, then `raw`, the text the
    scrubber cannot judge yet: the unfinished last line, and, from its line start, any credential whose value has not
    ended (a quoted value with no closing quote yet, or a name or the word Bearer with no value yet). When the tail
    grows past `limit`, it scrubs the complete lines it can judge, adds them to `clean`, and cuts `clean` at a line
    start to leave room, so a credential is always scrubbed with its context ("Bearer", a name before "=", the opening
    quote of a value that spans lines) before any cut. When `raw` alone outgrows three quarters of `limit`, a long
    unfinished line is dropped whole and the rest of it discarded as it arrives (`dropping`); an open credential, in
    the held lines, in that unfinished line or in the rest of it as it arrives, is dropped with everything after it
    (`sealed`), since what follows may be its continuation.
    tests/core/tail_cases.json drives it."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.clean = ""
        self.raw = ""
        self.dropping = False
        self.dropped = ""  # the end of the line being dropped: the context of what arrives next
        self.sealed = False

    @property
    def text(self) -> str:
        return self.clean + self.raw

    def add(self, chunk: str) -> None:
        if self.sealed:
            return
        if self.dropping:
            joined = self.dropped + chunk
            at = _first_break(joined)
            seen = joined if at is None else joined[: at + 1]
            context = None if at is not None else dropped_context(seen)  # not a text cut: context to judge, never sent
            if open_credential_at(seen) is not None or (at is None and context is None):
                # A credential opens in the line being dropped (or a control sequence there outgrows its bound): what
                # follows may be its continuation.
                self.dropping, self.sealed, self.dropped = False, True, ""
                return
            if at is None:
                self.dropped = context or ""
                return
            chunk = joined[at + 1 :]
            self.dropping, self.dropped = False, ""
        self.raw += chunk
        if len(self.clean) + len(self.raw) > self.limit:
            self._compact()

    def _compact(self) -> None:
        # The last line break outside every control sequence, so no sequence is split between a line and the rest.
        last = _first_break(self.raw, last=True)
        end = 0 if last is None else last + 1
        lines, rest = self.raw[:end], self.raw[end:]
        open_at = open_credential_at(lines)
        judged, pending = (lines, "") if open_at is None else (lines[:open_at], lines[open_at:])
        self.raw = pending + rest
        if len(self.raw) > self.limit * 3 // 4:
            # An open credential, here or in the unfinished line, may continue in what follows: seal the tail.
            context = dropped_context(rest)  # not a text cut: context only
            sealed = bool(pending) or context is None or open_credential_at(rest) is not None
            self.raw, self.dropped = "", context or ""
            self.sealed, self.dropping = sealed, not sealed
        # Room for at least a quarter of `limit` before the next compaction, so the work stays linear.
        room = max(self.limit - self.limit // 4 - len(self.raw), 0)
        self.clean = _line_end(self.clean + scrub_text(judged), room)


def scrub_receipt(value: Any) -> Any:
    """A copy of a receipt value with every string, at any depth, scrubbed. Keys stay."""
    if isinstance(value, str):
        return scrub_text(value)
    if isinstance(value, dict):
        return {key: scrub_receipt(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub_receipt(item) for item in value]
    return value


def keep_stderr(session: Session, chunk: bytes | str) -> None:
    """Keep the last NATIVE_STDERR_KEEP_BYTES of what the CLI wrote to standard error, in memory only (Tail)."""
    text = chunk.decode("utf-8", "replace") if isinstance(chunk, bytes) else str(chunk)
    with session.lock:
        tail = session.extra.get(NATIVE_STDERR_TAIL)
        if not isinstance(tail, Tail):
            tail = session.extra[NATIVE_STDERR_TAIL] = Tail(NATIVE_STDERR_KEEP_BYTES)
        tail.add(text)
        session.extra[NATIVE_STDERR_KEY] = tail.text


def redact_stderr(text: str, secrets: Any = ()) -> str | None:
    """The last NATIVE_STDERR_CHARS characters of the CLI's standard error, scrubbed before the cut (bound_text) so no
    part of a credential survives it and before it is trimmed, or None when it wrote nothing."""
    clean = bound_text(text, NATIVE_STDERR_CHARS, secrets, end=True).strip()
    return clean or None


@contextlib.contextmanager
def stop_held() -> Iterator[None]:
    """Hold back a stop signal that this process handles until the block has ended, then handle it.

    Around the start of a program, so that a stop which unwinds the command cannot come between the program running and
    its caller knowing it: nothing would then end the program. Only the main thread receives signals, so in any other
    thread there is nothing to hold."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    came: list[int] = []
    held: dict[int, Any] = {}
    for number in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        handler = signal.getsignal(number)
        if callable(handler):
            held[number] = handler
            signal.signal(number, lambda each, _frame: came.append(each))
    try:
        yield
    finally:
        for each, handler in held.items():
            signal.signal(each, handler)
        if came:
            held[came[0]](came[0], None)


def kill_group(proc: subprocess.Popen[bytes]) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, sig)
        try:
            proc.wait(timeout=PROCESS_STOP_SECONDS)
            break
        except subprocess.TimeoutExpired:
            continue


# ── One conversation ──────────────────────────────────────────────────────────────────────


class Sse:
    """Server-sent events on one HTTP response; OSError when Pi has gone."""

    def __init__(self, handler: Any):
        self.handler = handler
        self.begun = False
        self.terminal = False
        self._lock = threading.Lock()
        self.last_write = time.monotonic()

    def event(self, name: str, data: dict[str, Any], *, terminal: bool = False) -> bool:
        with self._lock:
            if self.terminal:
                return False
            if terminal:
                self.terminal = True
            if not self.begun:
                self.handler.send_response(200)
                self.handler.send_header("content-type", "text/event-stream")
                self.handler.send_header("cache-control", "no-cache")
                self.handler.end_headers()
                self.begun = True
            self.handler.wfile.write(f"event: {name}\ndata: {json.dumps(scrub_event(name, data))}\n\n".encode())
            self.handler.wfile.flush()
            self.last_write = time.monotonic()
            return True

    def terminal_error(self, data: dict[str, Any]) -> bool:
        """Write and flush one terminal error event, blocking any later SSE output on this response."""
        try:
            return self.event("error", data, terminal=True)
        except OSError:
            return False


class Bridge:
    """The socket side of a session's MCP bridge."""

    def __init__(self, tools_file: Path, socket_path: Path):
        self.tools_file = tools_file
        self.socket_path = socket_path


class ReceiptWriter:
    """Writes one session's receipt so that an older snapshot never replaces a newer one. Each snapshot takes a
    rising number under the session's lock; a write whose number is not above the last one written is dropped."""

    def __init__(self, write: Callable[[dict[str, Any], bool], str | None]) -> None:
        self._write = write
        self._lock = threading.Lock()
        self._next = 0
        self._written = 0

    def number(self) -> int:
        """The next snapshot's number. Call it under the lock that guards the receipt."""
        self._next += 1
        return self._next

    def write(self, receipt: dict[str, Any], number: int, quiet: bool = False) -> str | None:
        with self._lock:
            if number <= self._written:
                return None
            self._written = number
            return self._write(receipt, quiet)


class Session:
    def __init__(
        self,
        provider: Provider,
        connector: Connector,
        body: dict[str, Any],
        model: dict[str, Any],
        launch: dict[str, Any],
        one_shot: bool = False,
    ):
        self.provider = provider
        self.connector = connector
        # Ends with its first response, not after it (see "One-shot requests").
        self.one_shot = one_shot
        self.id = connector.session_prefix + secrets.token_hex(8)
        self.queue: queue.Queue[Any] = queue.Queue()
        self.lock = threading.RLock()
        self.state = "starting"
        self.closed = False
        # Set by mark_ending: the outcome and error of the close that is about to end this session.
        self.ending: tuple[str, Any] | None = None
        self.bridge_error: str | None = None
        self._active_out: Any = None
        self._terminal_failure: tuple[str, str, str, dict[str, Any] | None] | None = None
        self._terminal_error_lock = threading.Lock()
        self._terminal_error_sent = False
        # True once the session has a bridge that serves pi_result_part: only then may a
        # reload page its results into parts.
        self.part_reader = False
        # The bridge listener's thread and socket; a session closed before its native
        # connects wakes the thread instead of leaving it in accept() until the timeout.
        self.acceptor: threading.Thread | None = None
        self.native_reader: threading.Thread | None = None
        self.bridge_accepted = False
        self.socket_path: Path | None = None
        # Set when the bridge reports that the CLI listed its tools.
        self.tools_listed = threading.Event()
        self.closer: int | None = None
        self.cleaned = threading.Event()
        self.cleanup_errors: list[Any] = []
        self.emitted: list[Any] = []  # ids sent to Pi and not answered yet
        # The held ids one request has claimed, from its claim until its last result is written.
        # The state stays `held` meanwhile, as a connector's prepare_notice and send_steer expect.
        self.continuation_ids: set[Any] = set()
        self.calls: dict[str, Any] = {}  # tool-use id -> held MCP call
        self.call_ids: set[Any] = set()  # reserved from MCP acceptance through result delivery
        self.seen: set[Any] = set()
        # What the last response reported of each model request it covered. A request can go on in the next response.
        self.reported_requests: dict[Any, dict[str, Any]] = {}
        # Native observations not yet joined to an MCP call: (name, canonical args, context).
        self.seen_calls: list[Any] = []
        # Calls exposed before their native observation: (name, arguments).
        self.unattributed_calls: list[Any] = []
        self.output_context = None
        self.served_model: str | None = None
        self.last_activity = time.monotonic()
        self.last_owner_contact = self.last_activity
        self.conn: socket.socket | None = None
        self.conn_lock = threading.Lock()
        self.proc: subprocess.Popen[bytes] | None = None
        # For a CLI that takes later turns on its input: one writer at a time, a stderr line
        # that refused a tool, and the largest context a model request has reported.
        self.stdin_lock = threading.Lock()
        self.stderr_denial: str | None = None
        self.max_context = 0
        self.requested = body.get("model")
        # Whether the request this session serves forbids billable overage (bind).
        self.no_overage = False
        # Whether the request came from a delegated run (PI_DELEGATED_RUN=1 or x-pi-delegated: 1).
        self.delegated = False
        # True on the fresh fallback session after a resume attempt failed before any output.
        self.no_resume = False
        # True while a resumed session is running its initial resumed turn before its first clean end_turn.
        self.resuming = False
        self.effort = request_effort(body)
        self.parallel_tools = READ_ONLY_TOOLS | connector.more_parallel_tools()
        self.controls = self.connector.request_controls(body)
        self.model = model
        self.accepted: list[Any] | None = None  # rule 2: the messages the CLI holds, after a turn ends
        self.turns = 0
        self.next_inference = 1
        self._confirmed_inference_step: int | None = None
        self._carrying_steers: dict[str, set[int]] = {}
        self._carry_target_inference: int | None = None
        self._inflight_manual_parts: dict[str, set[int]] = {}
        # The Pi conversation and request generation this session last served (None: unbound).
        self.pi_conversation: str | None = None
        self.pi_generation: int | None = None
        # The Pi process that sent the last request, (pid, start); None when the client named none.
        self.owner: tuple[int, int] | None = None
        self.extra: dict[str, Any] = {}  # the connector's own state for this session
        self.parts: dict[str, Any] = {}
        provider.ensure_session_root()
        try:
            self.dir = Path(tempfile.mkdtemp(prefix="bcp-", dir=provider.session_root))
        except FileNotFoundError:
            provider.ensure_session_root()
            self.dir = Path(tempfile.mkdtemp(prefix="bcp-", dir=provider.session_root))
        self.socket_dir: Path | None = None
        self.receipts = ReceiptWriter(provider.write_receipt)
        self.receipt = {
            "schema": connector.receipt_schema,
            "session_id": self.id,
            "provider": connector.provider_id,
            "requested_model": self.requested,
            "selector": model["selector"],
            "expected_identity": model["identity"],
            "effort": self.effort,
            "auth": launch["auth"],
            "session_dir": str(self.dir),
            "replayed_messages": len(body.get("messages") or []),
            "tools_offered": [],
            "init_model": None,
            "init_tools": None,
            "assistant_models": [],
            "served_model": None,
            "identity_match": None,
            "tool_calls": [],
            "released_calls": [],
            "response_usage": [],
            "result": None,
            "exit_status": None,
            "outcome": None,
            "error": None,
            "started_at": now_utc(),
            "ended_at": None,
        }
        if one_shot:
            self.receipt["one_shot"] = True
        self.receipt.update(connector.receipt_fields(self, body, model, launch))

    # -- start ------------------------------------------------------------------------

    def start(self, body: dict[str, Any], launch: dict[str, Any]) -> None:
        tools = request_tools(body)
        if self.connector.result_part_chars and any(t["name"] == RESULT_PART_TOOL for t in tools):
            raise ProviderError(
                400,
                "invalid_request_error",
                f"tool name {RESULT_PART_TOOL!r} is the bridge's own tool",
            )
        self.receipt["tools_offered"] = [t["name"] for t in tools]
        self.turns = 1
        self.next_inference = 1
        bridge = None
        if tools:
            socket_path = self.make_socket_folder() / "s"
            if len(os.fsencode(socket_path)) > SOCKET_PATH_LIMIT:
                raise ProviderError(
                    500,
                    "api_error",
                    f"the tool server's socket path {socket_path} is longer than the {SOCKET_PATH_LIMIT} bytes a Unix"
                    " socket path may have",
                )
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                listener.bind(str(socket_path))
            except OSError:
                listener.close()
                with self.lock:
                    closed = self.closed
                if closed:
                    # A close between making the folder and binding removed the folder.
                    raise ProviderError(
                        500, "api_error", "the session ended while its bridge was starting", outcome="canceled"
                    ) from None
                raise
            listener.listen(1)
            # close() sets `closed` under this lock, then wakes only an acceptor already
            # alive. Start it under the same lock, or a cancellation landing here leaves an
            # accept that nothing wakes, now that it has no time limit.
            with self.lock:
                if self.closed:
                    listener.close()
                    socket_path.unlink(missing_ok=True)
                    raise ProviderError(
                        500,
                        "api_error",
                        "the session ended while its bridge was starting",
                        outcome="canceled",
                    )
                self.socket_path = socket_path
                self.acceptor = threading.Thread(target=self._accept, args=(listener,), daemon=True)
                self.acceptor.start()
            # Marked here and not in request_tools: what may run together is no part of what a conversation is
            # bound to, so a changed setting or an update keeps saved sessions.
            for tool in tools:
                if tool["name"] in self.parallel_tools:
                    tool["annotations"] = {"readOnlyHint": True}
            tools_file = self.dir / "tools.json"
            listed = tools + ([RESULT_PART_TOOL_DEF] if self.connector.result_part_chars else [])
            tools_file.write_text(json.dumps(listed))
            bridge = Bridge(tools_file, socket_path)
            self.part_reader = bool(self.connector.result_part_chars)
        self.connector.start(self, body, launch, bridge)

    def _accept(self, listener: socket.socket) -> None:
        # No time limit. A CLI may start its MCP server only when its first turn begins, minutes after this. A limit
        # that ran out first would close this listener and leave the whole session without Pi's tools.
        # _close_bridge wakes this accept when the session ends with no bridge connected.
        try:
            conn, _ = listener.accept()
        except OSError:
            return
        finally:
            listener.close()
        with self.conn_lock:
            if self.closed:
                # Woken by _close_bridge, or the native connected after cleanup began.
                conn.close()
                return
            self.bridge_accepted = True
            self.conn = conn
        with self.lock:
            self.receipt["bridge_connected_at"] = now_utc()
        reader = conn.makefile("r", encoding="utf-8")
        try:
            for line in reader:
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if message.get("type") == "cancel":
                    self._bridge_failed("The native MCP client canceled a pending tool call.")
                    return
                if message.get("type") == "listed":
                    with self.lock:
                        self.receipt["bridge_tools_listed"] = {"at": now_utc(), "tools": message.get("tools")}
                    self.tools_listed.set()
                    continue
                if message.get("type") != "call":
                    continue
                arguments = message.get("arguments")
                if arguments is None:
                    arguments = message["arguments"] = {}
                if not isinstance(arguments, dict):
                    # Pi's tools take an object; anything else, falsy values such as false, 0, "" and [] included,
                    # is answered here as an error the model can correct, and never becomes a tool_use whose input
                    # Pi would store differently. Only a call with no arguments at all means an empty object.
                    self._send(
                        {
                            "type": "result",
                            "call_id": message.get("call_id"),
                            "content": [{"type": "text", "text": "the tool's arguments must be a JSON object"}],
                            "is_error": True,
                        }
                    )
                    continue
                if self.connector.result_part_chars and message.get("name") == RESULT_PART_TOOL:
                    self._answer_part(message)
                    continue
                meta_id = message.get("tool_use_id")
                native_id = meta_id if isinstance(meta_id, str) and meta_id else None
                # Reserve before enqueueing, not at handoff: another call can arrive
                # while this one is still queued or while Pi holds an earlier call.
                with self.lock:
                    tool_id = native_id
                    while not tool_id or tool_id in self.call_ids or tool_id in self.calls:
                        tool_id = "toolu_bcp_" + secrets.token_hex(8)
                    self.call_ids.add(tool_id)
                    call = {
                        "call_id": message.get("call_id"),
                        "id": tool_id,
                        "source": "mcp-meta" if native_id else "generated",
                        "name": message.get("name"),
                        "arguments": arguments,
                    }
                    if native_id and tool_id != native_id:
                        call["native_tool_use_id"] = native_id
                    if "meta_keys" in message:
                        call["meta_keys"] = message.get("meta_keys")
                    self.queue.put(("call", call))
        except OSError:
            pass
        finally:
            try:
                reader.close()
            finally:
                self._bridge_failed("The native MCP connection closed unexpectedly.", eof=True)

    def _bridge_failed(self, message: str, *, eof: bool = False) -> None:
        # The sole MCP connection cannot reconnect after accept closes the listener.
        # End only this native continuation. Pi still owns any in-flight tool execution.
        with self.lock:
            if self.closed:
                return
            self.bridge_error = message
            defer = eof and (self.one_shot or self.resuming or not self.connector.later_turns) and self.state != "held"
        if defer:
            # MCP and stdout have separate readers. Give already-written completion
            # output a bounded drain before publishing failure behind it in the FIFO.
            reader = self.native_reader
            try:
                if reader is not None and reader is not threading.current_thread():
                    reader.join(2)
            except Exception:
                self.close("client-disconnected", message)
                raise
        with self.lock:
            if self.closed:
                return
            self.queue.put(("bridge-failed", message))
        if not defer:
            self.close("client-disconnected", message)

    # -- tool results --------------------------------------------------------------------

    def _result_content(
        self,
        block: dict[str, Any],
        *,
        reserve_bytes: int = 0,
        notify: bool = True,
    ) -> list[Any]:
        """The MCP content of one Pi tool result: whole, or paged in place while keeping every
        block in its exact position relative to non-text blocks and within
        `result_part_chars + 1 + RESULT_PART_NOTE_MAX - reserve_bytes`."""
        content = mcp_content(block, self.image_text)
        limit = self.connector.result_part_chars
        if not limit:
            return content
        content = _coalesce_adjacent_text(content)
        max_reply = limit + 1 + RESULT_PART_NOTE_MAX
        joined_size = _part_size(_mcp_joined_text(content))
        if joined_size <= limit and (reserve_bytes == 0 or joined_size + reserve_bytes <= max_reply):
            return content
        text_indices = [i for i, item in enumerate(content) if item.get("type") == "text"]
        if not text_indices:
            return content
        sep_cost = max(0, len(text_indices) - 1)
        cap = max(0, max_reply - sep_cost - reserve_bytes)
        sizes = {i: _part_size(content[i]["text"]) for i in text_indices}

        # Tier 1: page overflowing text blocks in place with full part_note (try standard slot
        # first, then tight actual-note upper bound before falling back to compact in-place pointers).
        actual_note_slot = 1 + _part_size(
            part_note("r999999", 1, 999999, automatic=self.connector.automatic_result_parts)
        )
        note_candidates = [1 + RESULT_PART_NOTE_MAX]
        if actual_note_slot < note_candidates[0]:
            note_candidates.append(actual_note_slot)

        chosen_tier1: tuple[list[int], int] | None = None
        for note_slot in note_candidates:
            kept: set[int] = set()
            kept_size = 0
            remaining_paged = len(text_indices)
            for idx in sorted(text_indices, key=lambda i: sizes[i]):
                if remaining_paged <= 1:
                    break
                next_paged = remaining_paged - 1
                if kept_size + sizes[idx] + next_paged * note_slot <= cap:
                    kept.add(idx)
                    kept_size += sizes[idx]
                    remaining_paged = next_paged
            paged_indices = [i for i in text_indices if i not in kept]
            avail = cap - kept_size - len(paged_indices) * note_slot
            if avail >= 0 and paged_indices:
                chosen_tier1 = (paged_indices, avail)
                break

        if chosen_tier1 is not None:
            paged_indices, avail = chosen_tier1
            out = list(content)
            base_budget = min(limit, avail // len(paged_indices))
            extra = avail % len(paged_indices) if base_budget < limit else 0
            for pos, idx in enumerate(paged_indices):
                first_budget = min(limit, base_budget + (1 if pos < extra else 0))
                _rid, first_page = self._page(
                    block,
                    content[idx]["text"],
                    first_limit=first_budget,
                    notify=False,
                )
                out[idx] = {"type": "text", "text": first_page}
            if notify:
                self.connector.parts_changed(self)
            return out

        # Tier 2: too many interleaved text blocks around images for full part_note per block.
        # Hold each paged text block back in session.parts (fetched=[], held_back=True) and leave
        # a compact pointer IN PLACE so no text ever crosses an image boundary.
        out = list(content)
        compact_formats: tuple[tuple[int, str], ...] = (
            (
                _part_size(f'[held: {RESULT_PART_TOOL} id="r9999" n=1/9999]'),
                f'[held: {RESULT_PART_TOOL} id="{{rid}}" n=1/{{total}}]',
            ),
            (
                _part_size("[r9999:1/9999]"),
                "[{rid}:1/{total}]",
            ),
        )
        chosen_fmt: str | None = None
        chosen_kept: set[int] = set()
        for slot_cost, fmt in compact_formats:
            kept_t2: set[int] = set()
            kept_size_t2 = 0
            remaining_t2 = len(text_indices)
            for idx in sorted(text_indices, key=lambda i: sizes[i]):
                if remaining_t2 <= 1:
                    break
                next_paged = remaining_t2 - 1
                if kept_size_t2 + sizes[idx] + next_paged * slot_cost <= cap:
                    kept_t2.add(idx)
                    kept_size_t2 += sizes[idx]
                    remaining_t2 = next_paged
            if kept_size_t2 + remaining_t2 * slot_cost <= cap:
                chosen_fmt = fmt
                chosen_kept = kept_t2
                break
        if chosen_fmt is not None:
            for idx in text_indices:
                if idx in chosen_kept:
                    continue
                rid, total = self._store_held_result(block, content[idx]["text"], notify=False)
                out[idx] = {"type": "text", "text": chosen_fmt.format(rid=rid, total=total)}
        else:
            # Tier 3: even one minimal pointer per text slot exceeds cap. Serialize all text and
            # image blocks in exact original order with collision-checked boundary markers under
            # one held result ID, and place one summary pointer before the preserved images.
            all_text = "\n".join(content[idx]["text"] for idx in text_indices)
            boundary = secrets.token_hex(6)
            while boundary in all_text:
                boundary = secrets.token_hex(6)
            total_blocks = len(content)
            total_images = sum(1 for item in content if item.get("type") == "image")
            ordered_lines: list[str] = [
                f"[Held text blocks in exact order relative to the {total_images} inline"
                f" image{'s' if total_images != 1 else ''} (boundary={boundary}):]"
            ]
            seen_images = 0
            for pos, item in enumerate(content, 1):
                if item.get("type") == "image":
                    seen_images += 1
                    ordered_lines.append(
                        f"<<<IMAGE {seen_images}/{total_images} block={pos}/{total_blocks} boundary={boundary}>>>"
                    )
                elif item.get("type") == "text":
                    rel: list[str] = []
                    if seen_images > 0:
                        rel.append(f"after_image={seen_images}")
                    if seen_images < total_images:
                        rel.append(f"before_image={seen_images + 1}")
                    rel_str = (" " + " ".join(rel)) if rel else ""
                    ordered_lines.append(f"<<<TEXT block={pos}/{total_blocks}{rel_str} boundary={boundary}>>>")
                    ordered_lines.append(item["text"])
                    ordered_lines.append(f"<<<END_TEXT block={pos}/{total_blocks} boundary={boundary}>>>")
            combined = "\n".join(ordered_lines)
            rid, total = self._store_held_result(block, combined, notify=False)
            tier3_cap = max(0, max_reply - reserve_bytes)
            img_span = f"1..{total_images}" if total_images > 1 else "1"
            if self.connector.automatic_result_parts:
                parts_phrase = f"{total} part{'s arrive' if total != 1 else ' arrives'}"
                marked_pointer = (
                    f"[held text ({len(text_indices)} blocks with image {img_span} position markers):"
                    f" {parts_phrase} automatically; if missing, call {RESULT_PART_TOOL}"
                    f' with id "{rid}" and n 1]'
                )
                full_pointer = (
                    f"[held text: {parts_phrase} automatically; if missing, call {RESULT_PART_TOOL}"
                    f' with id "{rid}" and n 1]'
                )
            else:
                parts_phrase = f"{total} part{'s' if total != 1 else ''}"
                marked_pointer = (
                    f"[held text ({len(text_indices)} blocks with image {img_span} position markers):"
                    f' {parts_phrase}; call {RESULT_PART_TOOL} with id "{rid}" and n 1]'
                )
                full_pointer = f'[held text: {parts_phrase}; call {RESULT_PART_TOOL} with id "{rid}" and n 1]'
            tier3_candidates = (
                *((marked_pointer,) if total_images > 0 else ()),
                full_pointer,
                f'[held: {RESULT_PART_TOOL} id="{rid}" n=1/{total}]',
                f"[{rid}:1/{total}]",
            )
            pointer = next((c for c in tier3_candidates if _part_size(c) <= tier3_cap), tier3_candidates[-1])
            out = [
                {"type": "text", "text": pointer},
                *(item for item in content if item.get("type") != "text"),
            ]
        if notify:
            self.connector.parts_changed(self)
        return out

    def _store_held_result(self, block: dict[str, Any], text: str, *, notify: bool = True) -> tuple[str, int]:
        """Store a result's parts with page 1 held back so every part is available via hook or pi_result_part."""
        pieces = split_parts(text, self.connector.result_part_chars or 0)
        with self.lock:
            result_count = sum(
                1
                for key, record in self.parts.items()
                if key != REPLAY_HISTORY_PART and record.get("kind", "result") == "result"
            )
            result_id = f"r{result_count + 1}"
            self.parts[result_id] = {
                "result_id": result_id,
                "kind": "result",
                "tool_use_id": block.get("tool_use_id"),
                "chars": len(text),
                "pieces": pieces,
                "fetched": [],
                "replayed": False,
                "is_error": bool(block.get("is_error")),
                "held_back": True,
            }
            if notify:
                self.connector.parts_changed(self)
        return result_id, len(pieces)

    def _page(
        self,
        block: dict[str, Any],
        text: str,
        replayed: bool = False,
        *,
        first_limit: int | None = None,
        notify: bool = True,
    ) -> tuple[Any, ...]:
        """Store a long result's parts; return its id and its first part with the note naming
        the next."""
        pieces = split_parts(text, self.connector.result_part_chars or 0, first_limit=first_limit)
        with self.lock:
            result_count = sum(
                1
                for key, record in self.parts.items()
                if key != REPLAY_HISTORY_PART and record.get("kind", "result") == "result"
            )
            result_id = f"r{result_count + 1}"
            self.parts[result_id] = {
                "result_id": result_id,
                "kind": "result",
                "tool_use_id": block.get("tool_use_id"),
                "chars": len(text),
                "pieces": pieces,
                "fetched": [1],
                "replayed": replayed,
                "is_error": bool(block.get("is_error")),
            }
            if notify:
                self.connector.parts_changed(self)
        note = part_note(
            result_id,
            1,
            len(pieces),
            automatic=self.connector.automatic_result_parts and not replayed,
        )
        return result_id, (f"{pieces[0]}\n{note}" if pieces[0] else note)

    @staticmethod
    def _delivery_state(record: dict[str, Any]) -> str:
        total = len(record["pieces"])
        all_pages = set(range(1, total + 1))
        confirmed = set(record["fetched"]) | set(record.get("injected", [])) | set(record.get("carried_confirmed", []))
        if confirmed >= all_pages:
            return "confirmed"
        sent = confirmed | set(record.get("hook_sent", [])) | set(record.get("carried", []))
        if sent >= all_pages:
            return "sent"
        return "pending"

    def _sync_steer_receipt(self, record: dict[str, Any]) -> None:
        if record.get("kind") != "steer":
            return
        state = self._delivery_state(record)
        record["state"] = state
        steer_id = record["result_id"]
        for entry in self.receipt.get("steers") or ():
            if isinstance(entry, dict) and entry.get("steer_id") == steer_id:
                entry["state"] = state

    def record_part_hook_sent(self, result_id: str, n: int) -> bool:
        """Record that the hook wrote page `n` to stdout / result-parts-sent.json (`sent`)."""
        with self.lock:
            record = self.parts.get(result_id)
            if record is None or type(n) is not int or not 1 <= n <= len(record["pieces"]):
                return False
            hook_sent = record.setdefault("hook_sent", [])
            if n in hook_sent or n in record.get("injected", []):
                return False
            hook_sent.append(n)
            self._sync_steer_receipt(record)
            return True

    def record_part_confirmed(self, result_id: str, n: int) -> None:
        """Record that an observed inference confirmed page `n` (`confirmed`)."""
        with self.lock:
            record = self.parts.get(result_id)
            if record is None or type(n) is not int or not 1 <= n <= len(record["pieces"]):
                return
            injected = record.setdefault("injected", [])
            if n not in injected:
                injected.append(n)
            self._sync_steer_receipt(record)

    def _confirm_carried_steers_locked(self, through_inference: int | None = None) -> None:
        for record in self.parts.values():
            if record.get("kind") != "steer":
                continue
            carried = record.get("carried") or []
            if not carried:
                continue
            carried_to = record.get("carried_to_inference")
            if through_inference is not None and type(carried_to) is int and carried_to > through_inference:
                continue
            confirmed = record.setdefault("carried_confirmed", [])
            for n in carried:
                if n not in confirmed:
                    confirmed.append(n)
            self._sync_steer_receipt(record)

    def mark_inference_complete(self, step: int | None = None) -> bool:
        """Advance `next_inference` once a non-sibling inference has been observed/confirmed,
        promoting any carried steers delivered to that inference to `confirmed`."""
        with self.lock:
            if step is not None and step == self._confirmed_inference_step:
                return False
            if step is not None:
                self._confirmed_inference_step = step
            self._confirm_carried_steers_locked(through_inference=self.next_inference)
            self.next_inference += 1
            return True

    def excluded_mailbox_pages_locked(self, result_id: str) -> set[int]:
        """Pages currently reserved in flight (split-prompt carry or manual pi_result_part write)
        that must not appear in the PreInvocation mailbox while in flight."""
        return set(self._carrying_steers.get(result_id, ())) | set(self._inflight_manual_parts.get(result_id, ()))

    def commit_carried_steers(self) -> None:
        """Promote in-flight carried steers to `sent` once the connector has flushed the final chunk
        of the user turn that carries them."""
        with self.lock:
            if not self._carrying_steers:
                return
            carrying = self._carrying_steers
            target = self._carry_target_inference
            self._carrying_steers = {}
            self._carry_target_inference = None
            for rid, pages in carrying.items():
                record = self.parts.get(rid)
                if record is None:
                    continue
                carried = record.setdefault("carried", [])
                for n in sorted(pages):
                    if n not in carried:
                        carried.append(n)
                if target is not None:
                    record["carried_to_inference"] = target
                self._sync_steer_receipt(record)

    def abort_carried_steers(self) -> None:
        """Roll back in-flight carried steers when a turn (or split prompt) fails before its final
        chunk is written, restoring them to the mailbox if the session is still open."""
        with self.lock:
            if not self._carrying_steers:
                return
            self._carrying_steers = {}
            self._carry_target_inference = None
            closed = self.closed
        if not closed:
            with contextlib.suppress(OSError, ProviderError):
                self.connector.parts_changed(self)

    def _steer_header(self, record: dict[str, Any], *, compact: bool = False) -> str:
        record_turn = record.get("turn")
        record_inf = record.get("inference")
        earlier_turn = type(record_turn) is int and record_turn < self.turns
        earlier_step = (not earlier_turn) and type(record_inf) is int and record_inf < self.next_inference
        if compact:
            if earlier_turn:
                return SHORT_EARLIER_STEER_HEADER
            if earlier_step:
                return SHORT_EARLIER_STEP_STEER_HEADER
            return SHORT_STEER_HEADER
        if earlier_turn:
            return EARLIER_TURN_STEER_NOTE
        if earlier_step:
            return EARLIER_STEP_STEER_NOTE
        note = str(record.get("steer_note") or "").strip()
        return note or SHORT_STEER_HEADER

    @staticmethod
    def _steer_announcement(
        steer_id: str,
        total: int,
        *,
        has_text: bool,
        has_images: bool,
        automatic: bool,
        compact: bool = False,
    ) -> str:
        """Short user-authorship and discovery notice placed inside the final tool result so
        typed steer images are never raw tool output and `pi_result_part` fallback always works."""
        if compact:
            if has_images:
                return f'[User image below; user msg: {RESULT_PART_TOOL} id="{steer_id}" n=1]'
            return f'[User msg: {RESULT_PART_TOOL} id="{steer_id}" n=1]'
        parts_word = f"{total} part{'s' if total != 1 else ''}"
        if automatic:
            if has_images and not has_text:
                return (
                    "[Notice from user during tool call: user attached image below;"
                    f' details arrive automatically or via {RESULT_PART_TOOL} with id "{steer_id}" and n 1]'
                )
            if has_images:
                return (
                    f"[Notice from user during tool call: user image below; text in {parts_word} arrives"
                    f' automatically; if missing, call {RESULT_PART_TOOL} with id "{steer_id}" and n 1]'
                )
            return (
                f"[Notice from user during tool call: message in {parts_word} arrives"
                f' automatically; if missing, call {RESULT_PART_TOOL} with id "{steer_id}" and n 1]'
            )
        if has_images and not has_text:
            return (
                "[Notice from user during tool call: user attached image below;"
                f' call {RESULT_PART_TOOL} with id "{steer_id}" and n 1 for details]'
            )
        if has_images:
            return (
                f"[Notice from user during tool call: user image below; text in {parts_word};"
                f' call {RESULT_PART_TOOL} with id "{steer_id}" and n 1 to read it]'
            )
        return (
            f"[Notice from user during tool call: message in {parts_word};"
            f' call {RESULT_PART_TOOL} with id "{steer_id}" and n 1 to read it]'
        )

    def _store_steer(
        self,
        text: str,
        *,
        inference: int,
        turn: int | None = None,
        notify: bool = True,
    ) -> tuple[str, int]:
        """Store a steering message's text in its own part record bound to the next inference
        and current turn, reserving header budget so every manually fetched page stays within the
        inline reply cap."""
        limit = self.connector.result_part_chars or 0
        steer_note = (self.connector.steer_note or "").strip()
        max_full_header = (
            max(
                _part_size(steer_note or SHORT_STEER_HEADER),
                _part_size(EARLIER_STEP_STEER_NOTE),
                _part_size(EARLIER_TURN_STEER_NOTE),
            )
            + 1
        )
        if limit > max_full_header:
            piece_limit = limit - max_full_header
            compact_header = False
        elif limit > 0:
            compact_header = True
            max_compact = (
                max(
                    _part_size(SHORT_EARLIER_STEP_STEER_HEADER),
                    _part_size(SHORT_EARLIER_STEER_HEADER),
                )
                + 1
            )
            max_reply = limit + 1 + RESULT_PART_NOTE_MAX
            piece_limit = max(1, min(limit, max_reply - max_compact - 1 - 160))
        else:
            piece_limit = 0
            compact_header = False
        pieces = split_parts(text, piece_limit) if piece_limit else [text]
        with self.lock:
            steer_count = sum(1 for record in self.parts.values() if record.get("kind") == "steer")
            steer_id = f"s{steer_count + 1}"
            self.parts[steer_id] = {
                "result_id": steer_id,
                "kind": "steer",
                "turn": self.turns if turn is None else turn,
                "inference": inference,
                "tool_use_id": None,
                "chars": len(text),
                "pieces": pieces,
                "fetched": [],
                "hook_sent": [],
                "injected": [],
                "carried": [],
                "carried_confirmed": [],
                "state": "pending",
                "replayed": False,
                "is_error": False,
                "held_back": True,
                "compact_header": compact_header,
                "steer_note": steer_note,
            }
            if notify:
                self.connector.parts_changed(self)
        return steer_id, len(pieces)

    def _pending_earlier_steers(self, *, before_inference: int) -> list[tuple[str, list[int], str]]:
        """Build a read-only plan of undelivered earlier-inference steer pages joined contiguously
        with explicit gap markers. Does not mutate delivery state."""
        plan: list[tuple[str, list[int], str]] = []
        with self.lock:
            for record in self.parts.values():
                if record.get("kind") != "steer":
                    continue
                steer_inf = record.get("inference")
                if type(steer_inf) is not int or steer_inf >= before_inference:
                    continue
                delivered = (
                    set(record["fetched"])
                    | set(record.get("hook_sent", []))
                    | set(record.get("injected", []))
                    | set(record.get("carried", []))
                )
                total = len(record["pieces"])
                undelivered = [n for n in range(1, total + 1) if n not in delivered]
                if undelivered:
                    joined_text = join_contiguous_parts(
                        [(n, record["pieces"][n - 1]) for n in undelivered],
                        total,
                    )
                    plan.append((record["result_id"], undelivered, joined_text))
        return plan

    def _hold_back(self, result_id: str) -> str:
        """A replayed result shown by no part at all: its note names part 1."""
        with self.lock:
            record = self.parts[result_id]
            record["fetched"] = []
            record["held_back"] = True
            total = len(record["pieces"])
            chars = record["chars"]
        return (
            f"[result held back to keep this reload small: {chars} characters in {total}"
            f" part{'s' if total != 1 else ''}; call {RESULT_PART_TOOL} with id"
            f' "{result_id}" and n 1 to read it]'
        )

    def _steer_content(self, blocks: list[Any]) -> list[Any]:
        """A steering message as MCP content after the connector's note (images as files)."""
        content = mcp_content({"content": blocks}, self.image_text)
        head = "\n\n" + (self.connector.steer_note or "")
        if content and content[0].get("type") == "text":
            content[0] = {"type": "text", "text": head + "\n" + content[0]["text"]}
            return content
        return [{"type": "text", "text": head}, *content]

    def _archive_replay_prefix(self, messages: list[Any], size: int, budget: int) -> tuple[list[Any], int, int]:
        """Replace only as much earlier text as needed with a reference to its rendered parts.
        The last message stays in the request. A typed block the connector keeps cannot go in a text part."""
        stub = {
            "role": "user",
            "content": (
                f'[Earlier conversation messages are in parts. Call {RESULT_PART_TOOL} with id "{REPLAY_HISTORY_PART}"'
                " and n 1 to read them in order as conversation history.]"
            ),
        }
        tool_name = self.connector.replay_tool_name
        # Each message is joined to the previous piece with one newline. Replacing the prefix
        # leaves the multi-message header and suffix unchanged.
        stub_cost = text_bytes(as_content(joined(render_message(stub, self.image_text, tool_name)))) + 1
        prefix: list[str] = []
        removed = 0
        for message in messages[:-1]:
            rendered = self.connector.replay_text(
                as_content(joined(render_message(message, self.image_text, tool_name)))
            )
            if not isinstance(rendered, str):
                break
            prefix.append(rendered)
            removed += text_bytes(rendered) + 1
            if size - removed + stub_cost > budget:
                continue
            archived = "\n".join(prefix)
            with self.lock:
                self.parts[REPLAY_HISTORY_PART] = {
                    "result_id": REPLAY_HISTORY_PART,
                    "tool_use_id": None,
                    "chars": len(archived),
                    "pieces": split_parts(archived, self.connector.result_part_chars or 0),
                    "fetched": [],
                    "replayed": True,
                    "is_error": False,
                    "held_back": True,
                    "on_demand": True,
                }
            return [stub, *messages[len(prefix) :]], size - removed + stub_cost, len(prefix)
        return messages, size, 0

    def _paged_history(self, messages: list[Any]) -> list[Any]:
        """Page long results first. If holding their previews back is not enough, keep older messages in
        on-demand parts and send the recent messages directly. If the request still will not fit,
        or the provider cannot read parts, report a context overflow instead of dropping content."""
        limit = self.connector.result_part_chars or 0
        reader = self.part_reader
        out: list[Any] = []
        paged: list[Any] = []  # (message index, block index, result id, shown text)
        for m_index, message in enumerate(messages):
            if not isinstance(message, dict) or message.get("role") != "user":
                out.append(message)
                continue
            blocks = content_blocks(message)
            if not reader or not any(b.get("type") == "tool_result" for b in blocks):
                out.append(message)
                continue
            new_blocks = []
            for block in blocks:
                if block.get("type") != "tool_result":
                    new_blocks.append(block)
                    continue
                content = block.get("content")
                items = (
                    [{"type": "text", "text": content}]
                    if isinstance(content, str)
                    else [i for i in content or [] if isinstance(i, dict)]
                )
                text = "\n".join(str(i.get("text", "")) for i in items if i.get("type") == "text")
                if len(text) <= limit and len(text.encode("utf-8")) <= limit:
                    new_blocks.append(block)
                    continue
                result_id, shown = self._page(block, text, replayed=True)
                paged.append((m_index, len(new_blocks), result_id, shown))
                others = [i for i in items if i.get("type") != "text"]
                new_blocks.append({**block, "content": [{"type": "text", "text": shown}, *others]})
            out.append({**message, "content": new_blocks})
        budget = self.connector.replay_budget_bytes
        if not budget:
            return out
        rendered = render_prompt(out, self.image_text, self.connector.replay_tool_name)
        size = text_bytes(self.connector.replay_text(rendered))
        last = len(out) - 1
        held = 0
        for m_index, b_index, result_id, shown in paged:
            if size <= budget:
                break
            if m_index == last:
                break
            stub = self._hold_back(result_id)
            block = out[m_index]["content"][b_index]
            others = [i for i in (block.get("content") or []) if isinstance(i, dict) and i.get("type") != "text"]
            out[m_index]["content"][b_index] = {
                **block,
                "content": [{"type": "text", "text": stub}, *others],
            }
            size -= len(shown.encode("utf-8")) - len(stub.encode("utf-8"))
            held += 1
        archived = 0
        if size > budget and reader:
            out, size, archived = self._archive_replay_prefix(out, size, budget)
        with self.lock:
            self.receipt["replay_paging"] = {
                "paged": len(paged),
                "held_back": held,
                "archived_messages": archived,
                "bytes": size,
                "budget": budget,
                "part_reader": reader,
            }
        if size > budget:
            how = (
                "even with its long results in parts"
                if reader
                else "with its results whole, since no tools means no part reader"
            )
            raise ProviderError(
                400,
                "invalid_request_error",
                f"prompt is too long: reloading this conversation into {self.connector.label}"
                f" needs about {size} bytes {how}, more than"
                f" the {budget} bytes it reloads without compacting on its own; Pi must"
                " compact first",
                outcome="reload-too-large",
            )
        return out

    def _page_recorded_in_sent_ledger(self, result_id: str, n: int, piece: str) -> bool:
        """Whether `result-parts-sent.json` already records `(result_id, n)` as emitted by the
        PreInvocation hook, or cannot be read cleanly (failing closed so automatic delivery is
        never promised when the sent ledger's state is uncertain)."""
        sent_path = self.dir / "result-parts-sent.json"
        try:
            sent = json.loads(sent_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return False
        except (OSError, ValueError):
            return True
        if not isinstance(sent, dict):
            return True
        expected = hashlib.sha256(piece.encode("utf-8")).hexdigest()
        if sent.get(f"{result_id}:{n}") == expected:
            self.record_part_hook_sent(result_id, n)
            return True
        return False

    def _answer_part(self, message: Any) -> None:
        """pi_result_part(id, n), answered from the session's own store."""
        arguments = message.get("arguments") or {}
        raw_id = arguments.get("id")
        result_id = raw_id if isinstance(raw_id, str) else ""
        n = arguments.get("n")
        reserved = False
        auto_deliverable = False
        piece: str | None = None
        with self.lock:
            record = self.parts.get(result_id) if result_id else None
            total = len(record["pieces"]) if record else 0
            valid = (
                record is not None
                and isinstance(n, int)
                and not isinstance(n, bool)
                and (1 if record.get("held_back") else 2) <= n <= total
            )
            if valid and record is not None and isinstance(n, int):
                kind = record.get("kind", "result")
                piece = record["pieces"][n - 1]
                already_delivered = (
                    n in record.get("fetched", ())
                    or n in record.get("hook_sent", ())
                    or n in record.get("injected", ())
                    or n in record.get("carried", ())
                )
                auto_deliverable = (
                    self.connector.automatic_result_parts
                    and not record.get("on_demand")
                    and (not record.get("replayed") or bool(record.get("reading")))
                    and not already_delivered
                )
                note = part_note(
                    result_id,
                    n,
                    total,
                    automatic=self.connector.automatic_result_parts and not record.get("on_demand"),
                    kind=kind,
                )
                if kind == "steer":
                    header = self._steer_header(record, compact=bool(record.get("compact_header")))
                    limit = self.connector.result_part_chars or 0
                    if limit and _part_size(f"{header}\n{piece}\n{note}") > limit + 1 + RESULT_PART_NOTE_MAX:
                        note = part_note(result_id, n, total, automatic=False, kind="steer")
                    text = f"{header}\n{piece}\n{note}"
                else:
                    text = piece + "\n" + note
                self._inflight_manual_parts.setdefault(result_id, set()).add(n)
                reserved = True
            elif record is None:
                text = f"no result {raw_id!r}"
            else:
                text = f"result {result_id} has parts 1 to {total}; part {n!r} does not exist"
            self.last_activity = time.monotonic()
        # Exclude (result_id, n) from the PreInvocation mailbox BEFORE unblocking the CLI so a
        # subsequent hook invocation cannot double-inject a page already returned by MCP. If the
        # reservation cannot be published, withhold the page body and return an MCP error instead.
        published = True
        publish_error = ""
        restored = False
        if reserved and isinstance(n, int):
            try:
                self.connector.parts_changed(self)
            except (OSError, ProviderError) as exc:
                published = False
                publish_error = str(exc)
                log(f"{self.id}: failed to hide in-flight pi_result_part page from pending parts: {exc}")
                # Check the PreInvocation sent ledger itself before restoring or promising
                # automatic delivery, so a page already recorded on disk is synced into memory
                # and never advertised as awaiting automatic delivery.
                if auto_deliverable and piece is not None and self._page_recorded_in_sent_ledger(result_id, n, piece):
                    auto_deliverable = False
                # Clear the in-flight reservation and republish BEFORE unblocking the CLI with an
                # MCP error so a partial publish (such as result-parts.json updated before its
                # generation flag failed) never leaves the next hook with mismatched generations.
                with self.lock:
                    pages = self._inflight_manual_parts.get(result_id)
                    if pages is not None:
                        pages.discard(n)
                        if not pages:
                            self._inflight_manual_parts.pop(result_id, None)
                    should_restore = not self.closed
                reserved = False
                if should_restore:
                    try:
                        self.connector.parts_changed(self)
                        restored = True
                    except (OSError, ProviderError) as restore_exc:
                        log(
                            f"{self.id}: failed to restore pending parts after pi_result_part publish error: "
                            f"{restore_exc}"
                        )
        sent = False
        try:
            if published:
                sent = self._send_checked(
                    {
                        "type": "result",
                        "call_id": message.get("call_id"),
                        "content": [{"type": "text", "text": text}],
                        "is_error": not valid,
                    }
                )
            else:
                retry_hint = (
                    "retry or wait for automatic delivery"
                    if restored and auto_deliverable
                    else f"retry {RESULT_PART_TOOL}"
                )
                self._send_checked(
                    {
                        "type": "result",
                        "call_id": message.get("call_id"),
                        "content": [
                            {
                                "type": "text",
                                "text": (
                                    f"could not update pending parts before returning {result_id} part {n}"
                                    f" ({publish_error}); {retry_hint}"
                                ),
                            }
                        ],
                        "is_error": True,
                    }
                )
        finally:
            if reserved and isinstance(n, int):
                refresh_after = False
                with self.lock:
                    pages = self._inflight_manual_parts.get(result_id)
                    if pages is not None:
                        pages.discard(n)
                        if not pages:
                            self._inflight_manual_parts.pop(result_id, None)
                    record = self.parts.get(result_id)
                    if sent and record is not None:
                        was_reading = bool(record.get("reading"))
                        if n not in record["fetched"]:
                            record["fetched"].append(n)
                        record["reading"] = True
                        self._sync_steer_receipt(record)
                        refresh_after = bool(record.get("replayed")) and not was_reading
                    elif published and not sent and not self.closed:
                        refresh_after = True
                if refresh_after:
                    try:
                        self.connector.parts_changed(self)
                    except (OSError, ProviderError) as exc:
                        log(f"{self.id}: failed to refresh pending parts after pi_result_part: {exc}")

    def parts_receipt(self) -> list[Any]:
        with self.lock:
            rows = []
            for record in self.parts.values():
                fetched = sorted(record["fetched"])
                hook_sent = sorted(record.get("hook_sent", []))
                injected = sorted(record.get("injected", []))
                carried = sorted(record.get("carried", []))
                delivered = sorted(set(fetched) | set(hook_sent) | set(injected) | set(carried))
                bases = []
                if fetched:
                    bases.append("mcp-return")
                if injected or hook_sent:
                    bases.append("observed-hook-emission")
                if carried:
                    bases.append("earlier-turn-prompt")
                rows.append(
                    {
                        "result_id": record["result_id"],
                        "kind": record.get("kind", "result"),
                        "state": self._delivery_state(record),
                        "tool_use_id": record["tool_use_id"],
                        "chars": record["chars"],
                        "parts": len(record["pieces"]),
                        "parts_fetched": len(fetched),
                        "fetched": fetched,
                        "injected": injected,
                        "carried": carried,
                        "delivered_chars": sum(len(record["pieces"][n - 1]) for n in delivered),
                        "complete": len(delivered) == len(record["pieces"]),
                        "delivery_basis": "-and-".join(bases) if bases else "mcp-return",
                        "model_consumption": "unverified",
                        # Reloaded from history: the earlier native may have read it whole.
                        "replayed": bool(record.get("replayed")),
                        "reading": bool(record.get("reading")),
                        "held_back": bool(record.get("held_back")),
                    }
                )
            return rows

    # -- one HTTP response -----------------------------------------------------------

    def bind(
        self,
        conversation: Any,
        generation: Any,
        owner: tuple[int, int] | None = None,
        no_overage: bool = False,
        delegated: bool = False,
    ) -> None:
        """Record the Pi conversation, the request generation and the Pi process this session now serves, whether
        that request forbids billable overage, and whether it came from a delegated run."""
        with self.lock:
            self.no_overage = no_overage
            self.delegated = delegated
        if owner is not None:
            with self.lock:
                self.owner = owner
                self.receipt["pi_process"] = owner[0]
        if conversation is None:
            return
        with self.lock:
            self.pi_conversation = conversation
            self.last_owner_contact = time.monotonic()
            if generation is not None:
                self.pi_generation = generation
            self.receipt["pi_conversation"] = conversation
            self.receipt["pi_generation"] = self.pi_generation

    def overage_shown(self) -> bool:
        """The connector saw that billable overage could now cover this session's sends. A running turn whose request
        forbids overage ends with the refusal, before the CLI's next model request; True when it did. A held or idle
        session's next request is refused when it arrives."""
        text = no_overage_text("noOveragePossible")
        detail = "billable overage became possible during a turn that forbids it"
        with self.lock:
            if not self.no_overage:
                return False
        return self._end_unbilled(text, NO_OVERAGE_OUTCOME, detail)

    def paid_use_shown(self, spent: dict[str, Any]) -> bool:
        """The connector saw this session's turn run on paid credits past the used-up limit `spent`
        (Connector.paid_use's fields). Unless the person allowed paid credits, a running turn ends before the CLI's
        next model request; True when it did. A held or idle session's next request is refused when it arrives."""
        if paid_credits_allowed():
            return False
        return self._end_unbilled(
            paid_credits_text(spent, "paidCreditsUsed"), PAID_CREDITS_OUTCOME, "the turn ran on paid credits"
        )

    def _end_unbilled(self, text: str, outcome: str, detail: str) -> bool:
        """End a running turn with a refusal that keeps it from billing beyond the plan; False when none runs."""
        with self.lock:
            if self.closed or self.state not in ("starting", "running"):
                return False
            # Reserved under the lock that a tool handoff takes to mark the session held, so the handoff ends the
            # turn with this refusal instead of returning the calls.
            if self._terminal_failure is None:
                self._terminal_failure = (text, outcome, detail, {"code": NO_OVERAGE_ERROR["code"]})
        # Wakes a turn that waits on the queue; the turn reads the reserved failure first.
        self.queue.put(("fail", {"message": text, "outcome": outcome, "detail": detail}))
        return True

    def answer(
        self,
        results: list[Any],
        steer: str | list[Any] | None = None,
    ) -> None:
        """Answer the held MCP calls a request has claimed (`continuation_ids`) with Pi's tool
        results. Every reply is built before anything is sent. A steering message goes to the
        CLI first, so it is already queued when the results arrive and the CLI folds it into
        the turn at that boundary. A connector with a `steer_note` gets the message (its raw
        blocks) inside the last result instead: its CLI takes no input while calls are held.
        Each step checks that the session is still this request's, so a close stops the
        delivery. The session lock is not held while a result is written. A request's caller
        closes on a steering failure itself, so it can tell whether a cancel won cleanup."""
        with self.lock:
            self._require_answering()
            ids = [block.get("tool_use_id") for block in results]
            if (
                len(ids) != len(self.emitted)
                or len(set(ids)) != len(ids)
                or set(ids) != set(self.emitted)
                or any(tool_id not in self.calls for tool_id in ids)
            ):
                raise ProviderError(400, "invalid_request_error", "tool results must match the held calls exactly")
        steer_receipt_entry: dict[str, Any] | None = None
        inline_steer_entry: dict[str, Any] | None = None
        replies = []
        for number, block in enumerate(results, 1):
            if isinstance(steer, list) and self.connector.steer_note is not None and number == len(results):
                limit = self.connector.result_part_chars
                if not limit:
                    res_content = mcp_content(block, self.image_text)
                    content = fold_into(res_content, self._steer_content(steer))
                    steer_receipt_entry = {
                        "chars": sum(
                            len(b.get("text", "")) for b in steer if isinstance(b, dict) and b.get("type") == "text"
                        ),
                        "at": now_utc(),
                        "acknowledged": "in-tool-result",
                        "state": "pending",
                    }
                    inline_steer_entry = steer_receipt_entry
                else:
                    steer_content = mcp_content({"content": steer}, self.image_text)
                    steer_text = _mcp_joined_text(steer_content)
                    steer_others = [c for c in steer_content if c.get("type") != "text"]
                    delivered_inline = False
                    if not self.connector.automatic_result_parts:
                        inline_candidate = fold_into(mcp_content(block, self.image_text), self._steer_content(steer))
                        if _fits_part_limit(_mcp_joined_text(inline_candidate), limit):
                            content = inline_candidate
                            steer_receipt_entry = {
                                "chars": len(steer_text),
                                "at": now_utc(),
                                "acknowledged": "in-tool-result",
                                "state": "pending",
                            }
                            inline_steer_entry = steer_receipt_entry
                            delivered_inline = True
                    if not delivered_inline:
                        steer_body = steer_text or (
                            "[User attached an image while this tool call was running.]" if steer_others else ""
                        )
                        if steer_body:
                            with self.lock:
                                steer_inference = self.next_inference
                                steer_turn = self.turns
                            steer_id, steer_pages = self._store_steer(
                                steer_body,
                                inference=steer_inference,
                                turn=steer_turn,
                                notify=False,
                            )
                            notice = self._steer_announcement(
                                steer_id,
                                steer_pages,
                                has_text=bool(steer_text),
                                has_images=bool(steer_others),
                                automatic=self.connector.automatic_result_parts,
                                compact=limit < 300,
                            )
                            reserve = _part_size(notice) + 1
                            content = self._result_content(block, reserve_bytes=reserve, notify=False)
                            content = [*content, {"type": "text", "text": notice}, *steer_others]
                            steer_receipt_entry = {
                                "steer_id": steer_id,
                                "turn": steer_turn,
                                "inference": steer_inference,
                                "chars": len(steer_text),
                                "at": now_utc(),
                                "acknowledged": "in-parts",
                                "state": "pending",
                            }
                        else:
                            content = self._result_content(block, notify=False)
            else:
                content = self._result_content(block, notify=False)
            replies.append(
                {
                    "type": "result",
                    "call_id": self.calls[block["tool_use_id"]]["call_id"],
                    "content": content,
                    "is_error": bool(block.get("is_error")),
                }
            )
        if isinstance(steer, list) and self.connector.steer_note is not None:
            with self.lock:
                self._require_answering()
                if steer_receipt_entry is not None:
                    self.receipt.setdefault("steers", []).append(steer_receipt_entry)
        elif steer is not None:
            with self.lock:
                self._require_answering()
            try:
                sent = self.connector.send_steer(self, steer)
            except ProviderError as exc:
                # The message did not reach the CLI. Answering the calls now would let the CLI
                # take the results without it, and the message could still arrive later as a
                # turn of its own. Report the failure: the caller ends the session, and the turn
                # is not replayed.
                with self.lock:
                    ended = (self.closed and self.bridge_error is None) or self.ending is not None
                if ended:
                    self._close_request_error("steering-failed", str(exc))
                    raise ProviderError(
                        409,
                        "invalid_request_error",
                        "the session ended before the tool results were delivered",
                        outcome="canceled",
                    ) from exc
                raise ProviderError(exc.status, exc.kind, str(exc), outcome="steering-failed") from exc
            with self.lock:
                self._require_answering()
                self.turns += 1
                self.receipt.setdefault("steers", []).append(
                    {
                        "chars": len(steer)
                        if isinstance(steer, str)
                        else sum(len(b.get("text", "")) for b in steer if b.get("type") == "text"),
                        "at": now_utc(),
                        **(sent if isinstance(sent, dict) else {}),
                    }
                )
        with self.lock:
            self._require_answering()
            has_parts = bool(getattr(self, "parts", None))
        if has_parts:
            self.connector.parts_changed(self)
        expected_ids = [reply["call_id"] for reply in replies]
        prepared = self.connector.prepare_tool_replies(self, results, replies, steer)
        if (
            not isinstance(prepared, list)
            or len(prepared) != len(expected_ids)
            or any(
                not isinstance(reply, dict) or reply.get("call_id") != expected_id
                for reply, expected_id in zip(prepared, expected_ids)
            )
        ):
            raise ValueError("prepare_tool_replies must return one reply per held call in the original call_id order")
        for block, reply in zip(results, prepared):
            self._send_answer(reply, block["tool_use_id"])
        with self.lock:
            self._require_answering()
            if inline_steer_entry is not None:
                inline_steer_entry["state"] = "sent"
            self.continuation_ids = set()
            self.state = "running"
            self.last_activity = time.monotonic()

    def _require_answering(self) -> None:
        """Under the session lock: refuse the next step of an answer whose session has ended, is
        marked for a close, or is not claimed."""
        if self.bridge_error is not None and self.ending is None:
            raise OSError(self.bridge_error)
        if self.closed or self.ending is not None or not self.continuation_ids:
            raise ProviderError(
                409,
                "invalid_request_error",
                "the session ended before the tool results were delivered",
                outcome="canceled",
            )

    def _send_answer(self, message: dict[str, Any], tool_id: str) -> None:
        """One claimed result to the CLI. Unlike `_send`, a failed write is raised. The session
        lock is taken only before and after the write. Keep the connection lock until the call is
        recorded as answered, so a concurrent close does not release it a second time."""
        with self.conn_lock:
            with self.lock:
                self._require_answering()
                conn = self.conn
            if conn is None:
                raise OSError("the tool connection is closed")
            conn.sendall((json.dumps(message) + "\n").encode("utf-8"))
            with self.lock:
                self.calls.pop(tool_id, None)
                self.emitted.remove(tool_id)
                self.call_ids.discard(tool_id)
                self.seen.discard(tool_id)

    def mark_ending(self, outcome: str, error: Any = None) -> None:
        """Reserve this session for the close its caller makes next, with that close's outcome.
        Called under the provider lock, so it and a request's claim never both win: from here no
        request takes the session, and an answer under way stops at its next step."""
        with self.lock:
            if not self.closed and self.ending is None:
                self.ending = (outcome, error)

    def _interrupt_answer(self) -> None:
        """Wake a claimed result's write that the CLI is not reading, so a close never waits for
        it. Call it once the session is closed or marked, when `_send_answer` starts no further
        write. The writer holds `conn_lock` through its write, so a lock that is free means
        there is nothing to wake; otherwise the connection is shut down, which ends the write."""
        with self.lock:
            if not self.continuation_ids:
                return
        if self.conn_lock.acquire(blocking=False):
            self.conn_lock.release()
            return
        conn = self.conn
        if conn is not None:
            with contextlib.suppress(OSError):
                conn.shutdown(socket.SHUT_RDWR)

    def next_turn(self, message: dict[str, Any]) -> None:
        """Rule 2: send the new user message on the CLI's open input."""
        with self.lock:
            if self.closed or self.ending is not None or self.state != "running":
                raise ProviderError(
                    409, "invalid_request_error", "the session ended before the message was sent", outcome="canceled"
                )
            self.turns += 1
            self.next_inference += 1
            target_inference = self.next_inference
            self.last_activity = time.monotonic()
            has_parts = bool(self.parts)
        carried_plan: list[tuple[str, list[int], str]] = []
        if has_parts:
            self.connector.sync_delivered_parts(self)
            carried_plan = self._pending_earlier_steers(before_inference=target_inference)
            if carried_plan:
                notices = [
                    {
                        "type": "text",
                        "text": f"{EARLIER_TURN_STEER_NOTE}\n{text}\n[End of earlier-turn notice.]",
                    }
                    for _rid, _pages, text in carried_plan
                ]
                message = {"role": "user", "content": [*notices, *content_blocks(message)]}
                with self.lock:
                    self._carrying_steers = {rid: set(pages) for rid, pages, _text in carried_plan}
                    self._carry_target_inference = target_inference
                try:
                    self.connector.parts_changed(self)
                except BaseException:
                    with self.lock:
                        self._carrying_steers = {}
                        self._carry_target_inference = None
                    raise
        try:
            if self.connector.conversation_control:
                self._discard_idle_output()
            self.connector.send_turn(self, self.prompt([message]))
        except BaseException:
            if carried_plan:
                self.abort_carried_steers()
            raise
        if carried_plan and not self.connector.has_pending_turn_parts(self):
            self.commit_carried_steers()

    def image_text(self, block: dict[str, Any]) -> Any:
        return self.connector.image_text(self, block)

    def prompt(self, messages: list[Any]) -> Any:
        if self.connector.result_part_chars and len(messages) > 1:
            # A reload sends long results in parts, as live results go.
            messages = self._paged_history(messages)
        return render_prompt(messages, self.image_text, self.connector.replay_tool_name)

    def _discard_idle_output(self) -> None:
        """Drop what the CLI said while no response was open (text, usage and an end that
        belong to no request), so it cannot become part of the next response. A process exit
        or a failure is kept: the next response reports it."""
        kept = []
        while True:
            try:
                item = self.queue.get_nowait()
            except queue.Empty:
                break
            if item[0] in ("exit", "fail"):
                kept.append(item)
        for item in kept:
            self.queue.put(item)

    def _send(self, message: dict[str, Any]) -> None:
        with self.conn_lock:
            self._send_locked(message)

    def _send_checked(self, message: dict[str, Any]) -> bool:
        with self.conn_lock:
            if self.conn is None:
                return False
            try:
                self.conn.sendall((json.dumps(message) + "\n").encode("utf-8"))
                return True
            except OSError:
                return False

    def _send_locked(self, message: dict[str, Any]) -> None:
        """Send with the connection lock held; unlike an answer, a failed release is ignored."""
        if self.conn is not None:
            with contextlib.suppress(OSError):
                self.conn.sendall((json.dumps(message) + "\n").encode("utf-8"))

    def pump(self, out: Sse, messages: list[Any]) -> None:
        """Stream the CLI's output until a tool hand-off or the end of the turn."""
        with self.lock:
            # A session closed or marked for a close since its request took it stays that way;
            # the loop below then reports or discards what its CLI left, as for any closed session.
            if not self.closed and self.ending is None:
                self.state = "running"
            self._active_out = out
        try:
            self._pump_stream(out, messages)
        finally:
            with self.lock:
                if self._active_out is out:
                    self._active_out = None

    def _pump_stream(self, out: Sse, messages: list[Any]) -> None:
        started = False
        index = 0
        text_open = False
        text_buffer: list[Any] = []
        thinking_open = False
        thinking_buffer: list[Any] = []
        signature_buffer: list[Any] = []
        reply: list[Any] = []  # this response's blocks, as Pi will send them back
        pending: list[Any] = []
        handed = 0
        handed_names: list[str] = []
        handed_ids: set[Any] = set()
        asked: set[Any] = set()  # every call the latest model request made, when the connector says so
        settle_until = None
        # This response's own usage: the latest model request's counts, never the process
        # total. Zero only while the CLI has reported none. Pi's compaction reads these as the
        # context size, so they stay the last request's.
        usage: dict[str, Any] = {}
        # Every model request this response covered, by the request's id: its latest fields
        # replace its earlier ones, and the total consumed is the sum over requests. It reaches
        # Pi in an extra message_delta field that the extension moves into the message's
        # diagnostics, which compaction does not read.
        consumed: dict[str, Any] = {}
        # The request that `usage` belongs to, when the connector names it.
        usage_request: Any = None

        def usage_now() -> dict[str, Any]:
            return {key: usage.get(key, 0) for key in USAGE_FIELDS}

        def consumed_now() -> dict[str, Any]:
            # A request that began in the last response counts only with what that one had not reported yet.
            total = {key: 0 for key in USAGE_FIELDS}
            for request_id, row in consumed.items():
                before = self.reported_requests.get(request_id, {})
                for key in USAGE_FIELDS:
                    total[key] += max(0, row.get(key, 0) - before.get(key, 0))
            return {"requests": len(consumed.keys() - self.reported_requests.keys()), **total}

        def start() -> None:
            nonlocal started
            if started:
                return
            model = self.served_model or self.receipt["init_model"] or self.requested
            out.event(
                "message_start",
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_" + secrets.token_hex(12),
                        "type": "message",
                        "role": "assistant",
                        "model": model,
                        "content": [],
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": usage_now(),
                    },
                },
            )
            started = True

        def close_text() -> None:
            nonlocal text_open, index
            if text_open:
                out.event("content_block_stop", {"type": "content_block_stop", "index": index})
                index += 1
                text_open = False
                reply.append({"type": "text", "text": "".join(text_buffer)})
                text_buffer.clear()

        def close_thinking() -> None:
            nonlocal thinking_open, index
            if thinking_open:
                out.event("content_block_stop", {"type": "content_block_stop", "index": index})
                index += 1
                thinking_open = False
                reply.append(
                    {
                        "type": "thinking",
                        "thinking": "".join(thinking_buffer),
                        "signature": "".join(signature_buffer),
                    }
                )
                thinking_buffer.clear()
                signature_buffer.clear()

        def finish(stop: str) -> None:
            if stop == "end_turn":
                self.connector.before_output(self, self.output_context)
            start()
            close_text()
            close_thinking()
            reported = usage_now()
            total = consumed_now()
            before = self.reported_requests.get(usage_request)
            # Requests without an id cannot be told apart, so none of them is taken for an earlier one.
            self.reported_requests = {key: row for key, row in consumed.items() if key != ""}
            with self.lock:
                self.receipt["response_usage"].append({"stop_reason": stop, **reported, "consumed": total})
            delta_payload: dict[str, Any] = {
                "type": "message_delta",
                "delta": {"stop_reason": stop, "stop_sequence": None},
                "usage": reported,
            }
            if consumed:
                delta_payload[f"{WIRE_PREFIX}_consumed"] = {
                    "schema": f"{SCHEMA_PREFIX}.consumed.v1",
                    **total,
                }
                if before is not None:
                    # `usage` holds the whole request, as Pi needs it for the size of the context. This part of it is in
                    # the last response's usage already.
                    delta_payload[f"{WIRE_PREFIX}_consumed"]["repeated"] = {
                        key: before.get(key, 0) for key in USAGE_FIELDS
                    }
            out.event("message_delta", delta_payload)
            out.event("message_stop", {"type": "message_stop"})

        def hand_off(call: dict[str, Any]) -> None:
            nonlocal index
            unmatched = self.connector.native_call_contexts and call["id"] not in self.seen
            if unmatched:
                # Sizes only, never argument content: enough to diagnose a failed join.
                with self.lock:
                    self.receipt.setdefault("unmatched_calls", []).append(
                        {
                            "name": call["name"],
                            "argument_chars": len(canonical(call["arguments"])),
                            "pending_observations": sum(1 for row in self.seen_calls if row[0] == call["name"]),
                        }
                    )
            self.connector.before_output(self, call.get("output_context"))
            if unmatched:
                # Retire a late native observation against this already exposed call,
                # never against a future call with identical arguments.
                self.unattributed_calls.append((call["name"], call["arguments"]))
            start()
            close_text()
            close_thinking()
            out.event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": index,
                    "content_block": {
                        "type": "tool_use",
                        "id": call["id"],
                        "name": call["name"],
                        "input": {},
                    },
                },
            )
            out.event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": index,
                    "delta": {
                        "type": "input_json_delta",
                        "partial_json": json.dumps(call["arguments"]),
                    },
                },
            )
            out.event("content_block_stop", {"type": "content_block_stop", "index": index})
            index += 1
            reply.append(
                {
                    "type": "tool_use",
                    "id": call["id"],
                    "name": call["name"],
                    "input": call["arguments"],
                }
            )
            with self.lock:
                self.calls[call["id"]] = call
                self.emitted.append(call["id"])
                row = {"id": call["id"], "name": call["name"], "source": call["source"]}
                if "native_tool_use_id" in call:
                    row["native_tool_use_id"] = call["native_tool_use_id"]
                if "meta_keys" in call:
                    row["meta_keys"] = call["meta_keys"]
                self.receipt["tool_calls"].append(row)

        def seen(call: dict[str, Any]) -> bool:
            if call["id"] in self.seen:
                return True
            found = observation_for(call)
            if found is None:
                return False
            _name, _observed, context = self.seen_calls.pop(found)
            call["output_context"] = context
            self.seen.add(call["id"])
            return True

        def observation_for(call: dict[str, Any]) -> int | None:
            """The earliest exact observation, else one unambiguous truncated observation.
            Truncated observations from different inferences never choose between them."""
            exact, truncated = [], []
            for position, (name, observed, _context) in enumerate(self.seen_calls):
                if name != call["name"]:
                    continue
                how = self.connector.match_observed_call(observed, call["arguments"])
                if how == "exact":
                    exact.append(position)
                elif how == "truncated":
                    truncated.append(position)
            if exact:
                return exact[0]
            steps = {
                (self.seen_calls[p][2] or {}).get("step") if isinstance(self.seen_calls[p][2], dict) else None
                for p in truncated
            }
            return truncated[0] if truncated and len(steps) == 1 else None

        silence = silence_seconds()
        heard = time.monotonic()
        while True:
            with self.lock:
                terminal_failure = self._terminal_failure
            if terminal_failure is not None:
                self._emit_terminal_failure(out, terminal_failure)
                self.close(terminal_failure[1], terminal_failure[2])
                return
            moment = time.monotonic()
            if silence and moment - heard >= silence:
                message = (
                    f"{self.connector.label} sent nothing for {silence:g} s, so the provider ended the turn."
                    f" To wait longer, set {SILENCE_SETTING} (seconds; 0 waits for ever)."
                )
                self.error(out, message)
                self.close("cli-silent", message)
                return
            if pending and all(seen(c) or moment - c["arrived"] >= SEEN_WAIT_SECONDS for c in pending):
                for call in pending:
                    hand_off(call)
                    handed += 1
                    handed_names.append(call["name"])
                    handed_ids.add(call["id"])
                pending = []
                complete = bool(asked) and asked <= handed_ids
                settle_until = moment + settle_seconds(handed_names, self.connector, complete, self.parallel_tools)
            if handed and not pending and settle_until is not None and moment >= settle_until:
                # Claim handoff against failure publication, before close can claim cleanup.
                with self.lock:
                    terminal_failure = self._terminal_failure
                    closed = self.closed or self.ending is not None
                    failure = self.bridge_error
                    if terminal_failure is None and not closed and not failure:
                        self.state = "held"
                if terminal_failure is not None:
                    self._emit_terminal_failure(out, terminal_failure)
                    self.close(terminal_failure[1], terminal_failure[2])
                    return
                if closed or failure:
                    self.close("client-disconnected", failure)
                    self.error(
                        out,
                        failure or self.receipt.get("error") or "The native session closed before tool handoff.",
                    )
                    return
                finish("tool_use")
                with self.lock:
                    if not self.closed:
                        self.accepted = normalized_messages(messages) + normalized_messages(
                            [{"role": "assistant", "content": reply}]
                        )
                        self.last_activity = time.monotonic()
                return
            wait = PING_SECONDS
            if pending:
                first = min(c["arrived"] for c in pending) + SEEN_WAIT_SECONDS
                wait = min(wait, max(0.02, first - moment))
            if settle_until is not None:
                wait = min(wait, max(0.01, settle_until - moment))
            if silence:
                wait = min(wait, max(0.05, heard + silence - moment))
            try:
                item = self.queue.get(timeout=wait)
                heard = time.monotonic()
            except queue.Empty:
                if time.monotonic() - out.last_write >= PING_SECONDS:
                    out.event("ping", {"type": "ping"})
                continue
            with self.lock:
                terminal_failure = self._terminal_failure
            if terminal_failure is not None:
                self._emit_terminal_failure(out, terminal_failure)
                self.close(terminal_failure[1], terminal_failure[2])
                return
            kind = item[0]
            if kind == "output-context":
                self.output_context = item[1]
            elif kind == "text":
                self.connector.before_output(self, self.output_context)
                start()
                close_thinking()
                if not text_open:
                    out.event(
                        "content_block_start",
                        {
                            "type": "content_block_start",
                            "index": index,
                            "content_block": {"type": "text", "text": ""},
                        },
                    )
                    text_open = True
                said = terminal_safe(item[1])
                text_buffer.append(said)
                out.event(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": index,
                        "delta": {"type": "text_delta", "text": said},
                    },
                )
            elif kind in ("thinking", "signature"):
                self.connector.before_output(self, self.output_context)
                start()
                close_text()
                if not thinking_open:
                    out.event(
                        "content_block_start",
                        {
                            "type": "content_block_start",
                            "index": index,
                            "content_block": {
                                "type": "thinking",
                                "thinking": "",
                                "signature": "",
                            },
                        },
                    )
                    thinking_open = True
                # A signature is opaque and is passed on as it came; thinking is text Pi shows.
                piece = terminal_safe(item[1]) if kind == "thinking" else item[1]
                (thinking_buffer if kind == "thinking" else signature_buffer).append(piece)
                out.event(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": index,
                        "delta": {"type": f"{kind}_delta", kind: piece},
                    },
                )
            elif kind == "block-end":
                close_text()
                close_thinking()
            elif kind == "asked":
                asked = set(item[1])
            elif kind == "seen":
                self.seen.add(item[1])
            elif kind == "seen-call":
                retired = next(
                    (
                        position
                        for position, (name, arguments) in enumerate(self.unattributed_calls)
                        if name == item[1] and self.connector.match_observed_call(item[2], arguments)
                    ),
                    None,
                )
                if retired is not None:
                    self.unattributed_calls.pop(retired)
                else:
                    self.seen_calls.append((item[1], item[2], item[3] if len(item) > 3 else None))
            elif kind == "usage":
                usage = item[1]
                request_id = item[2] if len(item) > 2 else None
                # Without an id the connector cannot tell requests apart: count one.
                consumed[request_id if request_id is not None else ""] = dict(item[1])
                usage_request = request_id
            elif kind == "context-usage":
                usage = item[1]
                usage_request = None
            elif kind == "consumed":
                consumed[item[2]] = dict(item[1])
            elif kind == "progress":
                # The CLI is retrying a refused model request: the attempt, the limit and the wait. Sent as a
                # standard delta with no counts, which Pi's parser ignores and its stream-event hook can read.
                start()
                out.event(
                    "message_delta",
                    {
                        "type": "message_delta",
                        "delta": {},
                        "usage": {},
                        f"{WIRE_PREFIX}_progress": {
                            "schema": f"{SCHEMA_PREFIX}.progress.v1",
                            "conversation": self.pi_conversation,
                            "generation": self.pi_generation,
                            "info": dict(item[1]),
                        },
                    },
                )
            elif kind == "rate-limit":
                with self.lock:
                    self.receipt["rate_limit"] = dict(item[1])
            elif kind == "call":
                call = dict(item[1], arrived=time.monotonic())
                if call["name"] not in self.receipt["tools_offered"]:
                    self._send(
                        {
                            "type": "result",
                            "call_id": call["call_id"],
                            "content": [{"type": "text", "text": "tool not offered"}],
                            "is_error": True,
                        }
                    )
                    with self.lock:
                        self.call_ids.discard(call["id"])
                    continue
                pending.append(call)
            elif kind == "end":
                finish("end_turn")
                if self.connector.later_turns and not self.one_shot:
                    self._end_turn(messages, reply)
                else:
                    # A CLI without later turns exits by itself after its result, and a
                    # one-shot request has no later turn: Pi's response ends now, and the
                    # process is waited for (and stopped if it lingers) off this connection.
                    threading.Thread(target=self.close, args=("end_turn",), daemon=True).start()
                return
            elif kind == "bridge-failed":
                if (
                    self.resuming
                    and not started
                    and not pending
                    and handed == 0
                    and self.connector.can_fallback_resume(self)
                ):
                    raise ResumeFailed(str(item[1] or "bridge closed while resuming"))
                self.close("client-disconnected", item[1])
                self.error(out, item[1])
                return
            elif kind == "resume-failed":
                if self.closed and self.connector.conversation_control:
                    return
                reason = str(item[1] or "resume failed")
                if not started and not pending and handed == 0:
                    raise ResumeFailed(reason)
                self.error(out, reason)
                self.close("error", reason)
                return
            elif kind == "fail":
                if self.closed and self.connector.conversation_control:
                    return  # canceled or superseded: its pending output is discarded
                failure = item[1]
                message, outcome = failure["message"], failure.get("outcome") or "error"
                if outcome == "error" and MODEL_REJECTED.search(str(message)):
                    message = (
                        f"{self.connector.label} {MODEL_REJECTED_TEXT} {self.requested}; the provider reads the model"
                        f" list again. Choose a model in /model. ({one_line(message, 160)})"
                    )
                    outcome = "model-rejected"
                fields = failure.get("fields") if isinstance(failure.get("fields"), dict) else None
                if fields:
                    with self.lock:
                        self.receipt["failure_fields"] = dict(fields)
                if outcome in UNBILLED_OUTCOMES:
                    self.error(out, message, {"code": NO_OVERAGE_ERROR["code"]}, kind=NO_OVERAGE_ERROR["type"])
                else:
                    self.error(out, message, fields)
                self.close(outcome, failure.get("detail"))
                return
            elif kind == "exit":
                if self.closed and self.connector.conversation_control:
                    return
                if self.bridge_error:
                    self.close("client-disconnected", self.bridge_error)
                    self.error(out, self.bridge_error)
                    return
                self.receipt["exit_status"] = item[1]
                self.error(
                    out,
                    f"{self.connector.label} exited ({item[1]}) before ending the turn",
                )
                self.close("error", f"exit {item[1]} before a result")
                return

    def _end_turn(self, messages: list[Any], reply: list[Any]) -> None:
        """A later-turn session after a turn: idle, holding what the CLI now holds."""
        streamed = normalized_messages([{"role": "assistant", "content": reply}])
        with self.lock:
            if self.closed or self.ending is not None:
                return
            self.accepted = normalized_messages(messages) + streamed
            self.state = "idle"
            self.resuming = False
            self.last_activity = time.monotonic()
            self._confirm_carried_steers_locked()
            self.next_inference += 1
            self._record_identity(quiet=True)
            self.receipt["turns"] = self.turns
            self.receipt["results"] = self.parts_receipt()
            incomplete = [
                r["result_id"]
                for r in self.receipt["results"]
                if not r["complete"] and r["result_id"] != REPLAY_HISTORY_PART and (not r["replayed"] or r["reading"])
            ]
            self.receipt["incomplete_results"] = incomplete
            accepted_snapshot = list(self.accepted)
            snapshot = copy.deepcopy(self.receipt)
            number = self.receipts.number()
        if incomplete:
            log(f"{self.id}: the turn ended before delivery of every part of {incomplete} was confirmed")
        self.connector.turn_finished(self, accepted_snapshot)
        self.receipts.write(snapshot, number, quiet=True)

    def error(self, out: Sse, message: str, fields: dict[str, Any] | None = None, kind: str = "api_error") -> bool:
        """The error to Pi, as one readable line; a longer text is kept whole in the endpoint log. A refusal to bill
        beyond the plan is the package's own text and ends with how to continue, so it is never cut. A connector's
        `fields` (the failure's facts, such as the limit a refusal hit) go on the error beside its `type` (`kind`) and
        `message`, which they never replace."""
        own = kind == NO_OVERAGE_ERROR["type"]
        line = one_line(message, len(message)) if own else one_line(message)
        if line != " ".join(str(message).split()):
            log(f"{self.id}: error in full: {' '.join(terminal_safe(message).split())}")
        extra = {k: v for k, v in (fields or {}).items() if k not in {"type", "message"}}
        payload = {"type": "error", "error": {**extra, "type": kind, "message": line}}
        if isinstance(out, Sse):
            return out.terminal_error(payload)
        try:
            out.event("error", payload)
        except OSError:
            return False
        return True

    def _emit_terminal_failure(self, out: Sse, failure: tuple[str, str, str, dict[str, Any] | None]) -> bool:
        message, outcome, _detail, fields = failure
        kind = NO_OVERAGE_ERROR["type"] if outcome in UNBILLED_OUTCOMES else "api_error"
        with self._terminal_error_lock:
            if self._terminal_error_sent:
                return False
            self._terminal_error_sent = True
            return self.error(out, message, fields, kind=kind)

    def deliver_error_now(
        self,
        message: str,
        outcome: str,
        detail: str,
        fields: dict[str, Any] | None = None,
    ) -> bool:
        """Record a terminal failure and flush it to Pi's active SSE stream immediately before
        stopping the native helper, so bridge EOF teardown cannot mask the error or flip the
        receipt outcome."""
        failure: tuple[str, str, str, dict[str, Any] | None] = (
            message,
            outcome,
            detail,
            dict(fields) if fields else None,
        )
        with self.lock:
            if self.closed or self.ending is not None:
                return False
            self.ending = (outcome, detail)
            self._terminal_failure = failure
            if fields:
                self.receipt["failure_fields"] = dict(fields)
            out = self._active_out
        if out is None:
            return False
        return self._emit_terminal_failure(out, failure)

    # -- the end ---------------------------------------------------------------------

    def close(
        self,
        outcome: str,
        error: Any = None,
        timeout: float | None = None,
        *,
        owner_expired_before: float | None = None,
        only_if_waiting: bool = False,
        idle_before: float | None = None,
    ) -> bool:
        """One thread owns cleanup; other callers wait for it, not merely for `closed`.
        Return whether this call claimed cleanup. Do not call while holding a session or
        provider lock. A nested close by the cleanup owner does not wait for itself.
        """
        me = threading.get_ident()
        held: list[Any] = []
        with self.lock:
            # A heartbeat or new request may have renewed ownership since the reaper's
            # snapshot. Check while claiming cleanup, without holding a lock through it.
            if owner_expired_before is not None and self.last_owner_contact >= owner_expired_before:
                return False
            # The reaper's snapshot can precede a claim or a new idle turn. Do not close the
            # session if either won the session lock before the reaper claimed cleanup.
            if only_if_waiting and (self.state not in ("held", "idle") or self.continuation_ids):
                return False
            if idle_before is not None and self.last_activity >= idle_before:
                return False
            first = not self.closed
            if first:
                if self.ending is not None:
                    # The close this session was marked for, whichever caller arrives first.
                    outcome, error = self.ending
                self.closed = True
                self.state = "closed"
                self.closer = me
                self._carrying_steers = {}
                self._carry_target_inference = None
                self._inflight_manual_parts = {}
                held = list(self.emitted)
        if first:
            try:
                self._interrupt_answer()
                self._cleanup(outcome, error, held)
            finally:
                self.cleaned.set()
            return True
        if self.cleaned.is_set() or self.closer == me:
            return False
        limit = CLOSE_WAIT_SECONDS if timeout is None else timeout
        if not self.cleaned.wait(limit):
            log(f"{self.id}: cleanup not finished after {limit:g} s")
        return False

    def _close_request_error(self, outcome: str, error: Any) -> bool:
        """Close after a request error. Return whether another close, rather than a bridge
        failure, won. Check again after close: a cancel can mark or close between the first
        check and the request's attempt to claim cleanup."""
        with self.lock:
            ended = (self.closed and self.bridge_error is None) or self.ending is not None
        closed_here = self.close(outcome, error)
        with self.lock:
            return ended or self.ending is not None or (not closed_here and self.bridge_error is None)

    def _cleanup(self, outcome: str, error: Any, held: list[Any]) -> None:
        release = ("release the held calls", lambda: self._release_calls(held, outcome))
        stop = ("stop the native process", lambda: self._stop_native(outcome))
        # Canceled work must stop before results are released, so no new model request starts.
        first: tuple[tuple[str, Callable[[], None]], ...] = (
            (stop, release) if self.connector.stops_before_release(outcome) else (release, stop)
        )
        steps: tuple[tuple[str, Callable[[], None]], ...] = (
            *first,
            ("release connector resources", lambda: self.connector.close_session(self, outcome)),
            ("close the bridge connection", self._close_bridge),
            ("write the receipt", lambda: self._write_final_receipt(outcome, error)),
            ("remove the session folder", self._remove_folder),
            ("forget the session", lambda: self.provider.forget(self)),
        )
        for name, step in steps:
            try:
                step()
            except Exception as exc:
                problem = f"{name}: {type(exc).__name__}: {exc}"
                self.cleanup_errors.append(problem)
                log(f"{self.id}: cleanup step failed, {problem}")

    def _release_calls(self, held: list[Any], outcome: str) -> None:
        if (
            held
            and self.connector.stops_before_release(outcome)
            and self.proc is not None
            and (self.proc.poll() is None or self.receipt.get("native_gone") is False)
        ):
            raise RuntimeError("native still running; held calls were not released")
        released = []
        for tool_id in held:
            # A write can finish after close took its snapshot. The writer records its result
            # under this same connection lock before letting cleanup decide what to release.
            with self.conn_lock:
                with self.lock:
                    if tool_id not in self.emitted:
                        continue
                    call = self.calls.get(tool_id)
                released.append(tool_id)
                self._send_locked(
                    {
                        "type": "result",
                        "call_id": call["call_id"] if call else None,
                        "content": [
                            {
                                "type": "text",
                                "text": f"The provider released this call ({outcome}).",
                            }
                        ],
                        "is_error": True,
                    }
                )
        self.receipt["released_calls"] = released

    def _stop_native(self, outcome: str) -> None:
        proc = self.proc
        if proc is None:
            return
        try:
            self.connector.stop_process(self, outcome)
        finally:
            self.receipt["exit_status"] = proc.poll()
        if proc.poll() is None or self.receipt.get("native_gone") is False:
            raise RuntimeError("native process or group still running after cleanup")

    def _close_bridge(self) -> None:
        with self.conn_lock:
            if self.conn is not None:
                with contextlib.suppress(OSError):
                    self.conn.close()
                self.conn = None
            waiting = not self.bridge_accepted
        acceptor = self.acceptor
        if (
            waiting
            and acceptor is not None
            and acceptor is not threading.current_thread()
            and acceptor.is_alive()
            and self.socket_path is not None
        ):
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as poke:
                    poke.settimeout(1)
                    poke.connect(str(self.socket_path))
            except OSError:
                pass
            acceptor.join(2)
            with self.lock:
                self.receipt["bridge_listener"] = "still waiting" if acceptor.is_alive() else "closed unused"
            if acceptor.is_alive():
                raise RuntimeError("bridge listener still waiting after cleanup")

    def _write_final_receipt(self, outcome: str, error: Any) -> None:
        self._record_identity()
        if self.connector.result_part_chars:
            self.receipt["results"] = self.parts_receipt()
            self.receipt["incomplete_results"] = [
                r["result_id"]
                for r in self.receipt["results"]
                if not r["complete"] and r["result_id"] != REPLAY_HISTORY_PART and (not r["replayed"] or r["reading"])
            ]
        self.receipt["outcome"] = outcome
        self.receipt["error"] = error
        self.receipt["native_stderr"] = redact_stderr(self.connector.native_stderr(self), self.extra.get("secrets"))
        self.receipt["ended_at"] = now_utc()
        if self.cleanup_errors:
            self.receipt["cleanup_errors"] = list(self.cleanup_errors)
        with self.lock:
            number = self.receipts.number()
        failed = self.receipts.write(self.receipt, number)
        if failed:
            raise OSError(failed)

    def make_socket_folder(self) -> Path:
        """The tool server's socket folder, made under the session lock and only while the session is open. A close
        either comes first, and no folder is made, or comes after, and its cleanup (_remove_folder, which reads the
        folder under the same lock) removes it, so a closed session never holds one."""
        with self.lock:
            if self.closed:
                raise ProviderError(
                    500, "api_error", "the session ended while its bridge was starting", outcome="canceled"
                )
            provider = getattr(self, "provider", None)
            socket_root = provider.resolved_socket_root() if provider is not None else SOCKET_ROOT
            folder = Path(tempfile.mkdtemp(prefix="bcs-", dir=socket_root))
            self.socket_dir = folder
            if provider is not None:
                started: int | None = provider.own_start
            else:
                observed = process_start(os.getpid())
                started = int(observed) if observed is not None else None
            _write_socket_owner(folder, os.getpid(), started)
            return folder

    def _remove_folder(self) -> None:
        with self.lock:
            folders = [folder for folder in (self.dir, self.socket_dir) if folder is not None]
        for folder in folders:
            shutil.rmtree(folder, ignore_errors=True)
        left = [folder for folder in folders if os.path.lexists(folder)]
        if left:
            # The cleanup pass tries again (remove_leftovers).
            self.provider.unremoved.extend(left)
            raise OSError(f"{', '.join(map(str, left))} not removed")

    def _record_identity(self, quiet: bool = False) -> None:
        """The served model and whether every served model is the expected identity.
        A mismatch is recorded in the receipt (identity_match=False) and logged while
        the response completes normally."""
        identity = self.receipt["expected_identity"]
        models = self.receipt["assistant_models"]
        self.receipt["served_model"] = self.served_model
        if models:
            match = all(self.connector.identity_matches(m, identity) for m in models)
            self.receipt["identity_match"] = match
            if not match and not quiet:
                log(
                    f"{self.id}: served model {models} differs from the expected identity "
                    f"{identity} for {self.requested}"
                )

    def status(self) -> dict[str, Any]:
        with self.lock:
            return {
                "id": self.id,
                "provider": self.connector.provider_id,
                "state": self.state,
                "model": self.requested,
                # Native-reported identity only: never the request/init fallback used to
                # keep an Anthropic-shaped stream valid before identity is known.
                "served_model": self.served_model,
                "held": list(self.emitted),
                "conversation": self.pi_conversation,
                "generation": self.pi_generation,
                "pid": self.proc.pid if self.proc else None,
                "idle_seconds": round(time.monotonic() - self.last_activity, 1),
                **self.connector.status_fields(self),
            }


def trailing_user_blocks(messages: list[Any]) -> list[Any]:
    """The content blocks of the user messages after the last assistant message, in order.
    Pi sends a steering message as its own user message after the tool results; a client that
    merges them sends one. Messages of other roles (Pi's content-free effort messages) are
    skipped."""
    tail: list[Any] = []
    for message in reversed(messages):
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role == "assistant":
            break
        if role == "user":
            tail = content_blocks(message) + tail
    return tail


def newest_as_one(messages: list[Any], count: int) -> dict[str, Any]:
    """The last `count` messages that hold something, as one user message with their blocks in order."""
    newest: list[Any] = []
    for message in reversed(messages):
        if len(newest) == count:
            break
        if normalized_messages([message]):
            newest.append(message)
    return {"role": "user", "content": [block for message in reversed(newest) for block in content_blocks(message)]}


CONVERSATION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
EXTENSION_HEADER = "x-pi-extension"
GENERATION = re.compile(r"[0-9]{1,18}")
CANCELED_KEEP = 256
CANCEL_REASON_CHARS = 80
CANCEL_BODY_BYTES = 4096
# The Pi process that sends a request, as `<pid>:<start>` (start in whole seconds since the epoch). The endpoint
# ends a session soon after its Pi process ends: Ctrl-C in a headless run exits Pi without a cancel.
OWNER_HEADER = "x-pi-process"
OWNER_VALUE = re.compile(r"([0-9]{1,10}):([0-9]{1,12})")
# How often the endpoint checks that the Pi processes owning its sessions are alive, and how far apart a
# process's reported and observed start times may be before the pid counts as reused.
OWNER_WATCH_SECONDS = 30.0
OWNER_START_TOLERANCE_SECONDS = 3.0
PS = "/bin/ps"


def owner_watch_seconds() -> float:
    """The owner check interval, or the override in `<ENV_PREFIX>_OWNER_WATCH_SECONDS` (tests)."""
    raw = os.environ.get(f"{ENV_PREFIX}_OWNER_WATCH_SECONDS")
    try:
        return max(0.1, float(raw)) if raw else OWNER_WATCH_SECONDS
    except ValueError:
        return OWNER_WATCH_SECONDS


def pi_owner(headers: Any) -> tuple[int, int] | None:
    """(pid, start) from a request's `x-pi-process` header, or None without a valid one."""
    raw = headers.get(OWNER_HEADER) if headers is not None else None
    found = OWNER_VALUE.fullmatch(raw) if isinstance(raw, str) else None
    return (int(found.group(1)), int(found.group(2))) if found else None


def process_row(pid: int) -> tuple[str, float | None] | None:
    """Process `pid`'s state letters and when it started, in seconds since the epoch; None when it cannot be read,
    the start None when none can be parsed. A state that starts with Z is a zombie: the process has exited and only
    waits for its parent to collect it, and its pid still answers signal 0.

    When `PS` is the default `/bin/ps`, reads the OS kernel table directly so sandboxes that deny setuid `/bin/ps`
    still observe live, stopped, and zombie processes. Otherwise (or when the kernel table is unavailable) falls back
    to `ps` in UTC."""
    if PS == "/bin/ps":
        ok, row = process_table.try_inspect_process(pid)
        if ok:
            return (row.state, row.started) if row is not None else None
    fields = ps_fields(pid, "stat=,lstart=")
    if not fields:
        return None
    try:
        return fields[0], float(calendar.timegm(time.strptime(" ".join(fields[1:]), "%a %b %d %H:%M:%S %Y")))
    except ValueError:
        return fields[0], None


def ps_fields(pid: int, columns: str) -> list[str] | None:
    """What ps prints for process `pid` in `columns`, split at white space; None when ps cannot run."""
    try:
        # A fixed absolute program with a number argument, and no shell.
        out = subprocess.run(  # noqa: S603  # nosec B603
            [PS, "-o", columns, "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env={"LC_ALL": "C", "PATH": "/usr/bin:/bin", "TZ": "UTC0"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.split()


# The endpoint takes no more files than this, because every program it starts inherits the number. A program that
# closes all files up to its limit fails or never finishes when that has no end. Node picks the same number for
# "unlimited", and macOS allows one process fewer anyway (kern.maxfilesperproc).
MOST_OPEN_FILES = 1048575


def allow_open_files() -> str:
    """Let this process open as many files as the system allows it, up to MOST_OPEN_FILES, and return that number for
    the start line. Each open conversation holds a few files. macOS lets a process that launchd starts open 256 at
    first, which some 60 conversations use up, and the endpoint then refuses every new one."""
    allowed, most = resource.getrlimit(resource.RLIMIT_NOFILE)
    too_many = allowed == resource.RLIM_INFINITY or allowed > MOST_OPEN_FILES
    # macOS documents 10,240 (OPEN_MAX) as the most that it surely takes.
    for wanted in (MOST_OPEN_FILES if most == resource.RLIM_INFINITY else min(most, MOST_OPEN_FILES), 10240):
        if wanted <= allowed and not too_many:
            break
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, most))
        except (OSError, ValueError):
            continue
        allowed = wanted
        break
    return "unlimited" if allowed == resource.RLIM_INFINITY else str(allowed)


def scheduling_priority() -> str:
    """This process's scheduling priority as ps prints it (PRI) when called, or from the OS kernel interface when
    `/bin/ps` cannot run in a restricted sandbox, or "unknown". On macOS a process a Pi window starts runs at 31; one
    under a launchd job with no ProcessType runs at 20, and under load gets so little time that status requests go
    unanswered for many seconds. macOS moves the number with load and boosts, so a later reading can differ. The start
    line records it, as evidence."""
    fields = ps_fields(os.getpid(), "pri=")
    if fields:
        return fields[0]
    if PS == "/bin/ps":
        priority = process_table.process_priority(os.getpid())
        if priority is not None:
            return priority
    return "unknown"


def process_start(pid: int) -> float | None:
    """When process `pid` started, in seconds since the epoch, from ps; None when ps cannot tell."""
    row = process_row(pid)
    return row[1] if row else None


def owner_alive(owner: tuple[int, int]) -> bool:
    """Whether the Pi process named by `owner` still runs: its pid exists, is not a zombie, and started when it said
    it did."""
    pid, started = owner
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass  # it exists, under another user
    row = process_row(pid)
    if row is None:
        return True
    state, observed = row
    if state.startswith("Z"):
        return False
    return observed is None or abs(observed - started) <= OWNER_START_TOLERANCE_SECONDS


def _pid_exists_non_zombie(pid: int) -> bool:
    """Whether `pid` still exists and is not a zombie; when `ps` cannot tell, an answering pid counts as alive."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass  # it exists, under another user
    row = process_row(pid)
    return row is None or not row[0].startswith("Z")


def _write_socket_owner(folder: Path, pid: int, started: int | None) -> None:
    """Record the owning endpoint process inside a `bcs-*` folder (mode 0600) so a later endpoint can remove dead
    orphans without disturbing live peers. `started` is null when `ps` could not report the start time."""
    payload = json.dumps({"pid": pid, "started": started, "package": PACKAGE}).encode("utf-8")
    tmp = folder / f".{SOCKET_OWNER_FILE}.{pid}.tmp"
    dest = folder / SOCKET_OWNER_FILE
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    os.replace(tmp, dest)


def sweep_orphan_socket_dirs(socket_root: Path, *, min_unowned_age: float = ORPHAN_SOCKET_MIN_AGE_SECONDS) -> int:
    """Remove dead owner-owned `bcs-*` socket folders under `socket_root` without disturbing live peer endpoints.

    A folder with `owner.json` is removed only when its recorded `(pid, started)` process is gone (or, when
    `started` is null because `ps` failed at startup, only when `pid` no longer exists). A folder without
    `owner.json` is removed only when it holds no `s` socket and is at least `min_unowned_age` seconds old. One
    that still holds `s` is left untouched, since nothing says whether its endpoint runs.
    """
    removed = 0
    uid = os.getuid()
    now = time.time()
    try:
        entries = list(os.scandir(socket_root))
    except OSError:
        return 0
    for entry in entries:
        if not entry.name.startswith("bcs-"):
            continue
        try:
            if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                continue
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if st.st_uid != uid:
            continue
        folder = Path(entry.path)
        owner_file = folder / SOCKET_OWNER_FILE
        should_remove = False
        if owner_file.is_file() and not owner_file.is_symlink():
            try:
                data = json.loads(owner_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = None
            if isinstance(data, dict):
                pid = data.get("pid")
                started = data.get("started")
                if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 and pid != os.getpid():
                    if isinstance(started, int) and not isinstance(started, bool):
                        should_remove = not owner_alive((pid, started))
                    elif started is None:
                        should_remove = not _pid_exists_non_zombie(pid)
        elif not os.path.lexists(folder / "s") and now - st.st_mtime >= min_unowned_age:
            should_remove = True
        if should_remove:
            shutil.rmtree(folder, ignore_errors=True)
            if not os.path.lexists(folder):
                removed += 1
    return removed


def owner_text(owner: tuple[int, int]) -> str:
    """`owner` in the `x-pi-process` form, `<pid>:<start>`."""
    return f"{owner[0]}:{owner[1]}"


def owners_named(values: Any) -> set[tuple[int, int]]:
    """The (pid, start) pairs in a list of `x-pi-process` values; anything else in it is skipped."""
    found = set()
    for value in values if isinstance(values, list) else []:
        owner = pi_owner({OWNER_HEADER: value})
        if owner is not None:
            found.add(owner)
    return found


def pi_binding(headers: Any) -> tuple[Any, ...]:
    """(conversation, generation) from a request's `x-pi-conversation` and `x-pi-generation`
    headers; (None, None) without a valid conversation. The generation is None when absent or
    not a number."""
    if headers is None:
        return None, None
    conversation = headers.get("x-pi-conversation")
    if not isinstance(conversation, str) or not CONVERSATION_ID.fullmatch(conversation):
        return None, None
    raw = headers.get("x-pi-generation")
    generation = int(raw) if isinstance(raw, str) and GENERATION.fullmatch(raw) else None
    return conversation, generation


DELEGATED_HEADER = "x-pi-delegated"


def from_extension(headers: Any) -> bool:
    """Whether the request carries the package's extension marker (`x-pi-extension: 1`)."""
    return headers is not None and headers.get(EXTENSION_HEADER) == "1"


def from_delegated(headers: Any) -> bool:
    """Whether this request belongs to a delegated run (`PI_DELEGATED_RUN=1` or `x-pi-delegated: 1`)."""
    return os.environ.get("PI_DELEGATED_RUN") == "1" or (headers is not None and headers.get(DELEGATED_HEADER) == "1")


# Subscription overage. A request with X-Pi-Subscription-No-Overage forbids billable overage (extra usage, credits):
# it runs only while a fresh reading of the connector says overage cannot cover its sends, and a turn ends when the
# connector sees overage become possible. Any value of the header forbids it.
NO_OVERAGE_HEADER = "X-Pi-Subscription-No-Overage"
# A reading older than this is not known, the stale rule of the usage readings (extensions/index.ts USAGE_STALE_MS).
OVERAGE_STALE_SECONDS = 6 * 60 * 60
NO_OVERAGE_OUTCOME = "no-overage"
PAID_CREDITS_OUTCOME = "paid-credits"
# The stops that keep a turn from billing beyond the plan.
UNBILLED_OUTCOMES = (NO_OVERAGE_OUTCOME, PAID_CREDITS_OUTCOME)
# The refusal's text is one of NO_OVERAGE_KEYS in messages.json: it starts "Request refused", gives the reason, and
# names billing, which Pi does not retry.
NO_OVERAGE_ERROR = {"type": "subscription_exhausted", "code": "insufficient_quota"}


def no_overage_requested(headers: Any) -> bool:
    """Whether the request forbids billable overage (X-Pi-Subscription-No-Overage, any value)."""
    return headers is not None and headers.get(NO_OVERAGE_HEADER) is not None


# Paid credits. Once a plan limit is used up, a request that would run on paid credits is refused, unless
# `allowPaidCredits` is true in the package's settings file. Read on every request, so a change needs no restart.
def paid_credits_allowed() -> bool:
    """Whether the person chose to continue on paid credits after the plan is used up. Only `true` says so."""
    return read_object(agent_folder() / f"{PACKAGE}.json").get("allowPaidCredits") is True


def local_time(text: str) -> str:
    """An ISO 8601 time as a person reads it on this computer's clock, such as Saturday, December 26 at 8:00 AM EST.
    A text in any other form is returned as it is."""
    try:
        # Python 3.9 reads neither a Z nor every length of fraction.
        moment = datetime.fromisoformat(re.sub(r"\.\d+", "", text).replace("Z", "+00:00")).astimezone()
    except (ValueError, OverflowError, OSError):
        return text
    return f"{moment:%A, %B} {moment.day} at {moment.hour % 12 or 12}:{moment:%M %p %Z}"


def paid_credits_text(spent: dict[str, Any], key: str = "paidCreditsStopped") -> str:
    """What a person reads when paid credits stop a request, or a running turn (`paidCreditsUsed`): the limit, when it
    resets, how to continue."""
    reset = spent.get("resetAt")
    when = message("paidCreditsReset").replace("{time}", local_time(str(reset))) if reset else None
    return (
        message(key)
        .replace("{limit}", str(spent.get("limit") or "limit"))
        .replace("{reset}", when or message("paidCreditsResetUnknown"))
        .replace("{path}", str(agent_folder() / f"{PACKAGE}.json"))
    )


def overage_now(connector: Connector, now: float | None = None) -> bool | None:
    """Whether billable overage could cover the connector's sends now: its reading while it is fresh (observed at
    most OVERAGE_STALE_SECONDS ago, and not in the future). None when not known."""
    try:
        reading = connector.overage()
    except (OSError, ValueError, ProviderError) as exc:
        log(f"{connector.provider_id}: no overage reading: {one_line(str(exc), 160)}")
        return None
    if not isinstance(reading, tuple) or len(reading) != 2:
        return None
    can_cover, observed = reading
    if not isinstance(can_cover, bool) or isinstance(observed, bool) or not isinstance(observed, (int, float)):
        return None
    age = (time.time() if now is None else now) - observed
    return can_cover if 0 <= age <= OVERAGE_STALE_SECONDS else None


def sign_in_files() -> list[Path]:
    """Where the CLI may keep a sign-in outside the login Keychain, matching extensions/endpoint.ts."""
    given = os.environ.get(f"{ENV_PREFIX}_SIGN_IN_FILES")
    if given is not None:
        listed = [entry for entry in given.split(os.pathsep) if entry]
    else:
        raw = CONFIG.get("signInFiles")
        listed = [str(entry) for entry in raw] if isinstance(raw, list) else []
    home = Path.home()
    return [home / entry[2:] if entry.startswith("~/") else Path(entry).resolve() for entry in listed]


def has_sign_in_file() -> bool:
    """Whether any sign-in file outside the login Keychain is readable and non-empty."""
    for path in sign_in_files():
        try:
            if os.access(path, os.R_OK) and path.is_file() and path.stat().st_size > 0:
                return True
        except OSError:
            continue
    return False


def program_on_path(name: str) -> str | None:
    """The program an absolute entry of PATH holds. A relative or an empty entry names the folder that Pi is opened in,
    and that folder must not choose a program."""
    folders = [folder for folder in os.environ.get("PATH", "").split(os.pathsep) if os.path.isabs(folder)]
    return shutil.which(name, path=os.pathsep.join(folders)) if folders else None


def security_program() -> Path | None:
    """The `security` executable (`<ENV_PREFIX>_SECURITY`, else `/usr/bin/security`), verified to be executable."""
    configured = os.environ.get(f"{ENV_PREFIX}_SECURITY")
    if not configured:
        candidate = Path("/usr/bin/security")
    elif "/" in configured:
        candidate = Path(configured).resolve()
    else:
        found = program_on_path(configured)
        if not found:
            return None
        candidate = Path(found).resolve()
    return candidate if candidate.is_file() and os.access(candidate, os.X_OK) else None


def keychain_question() -> list[str] | None:
    """The program that says whether a Keychain is open, asked as `security show-keychain-info`: the one that
    `<ENV_PREFIX>_SECURITY` names, else keychain_question.py, which opens no password prompt. None when the named one
    cannot run."""
    if not os.environ.get(f"{ENV_PREFIX}_SECURITY"):
        return [sys.executable, "-I", "-B", str(Path(__file__).with_name("keychain_question.py"))]
    program = security_program()
    return None if program is None else [str(program)]


def _keychain_info_locked(question: list[str], keychain: Path) -> bool:
    try:
        # This package's own program or the checked one a setting names, with fixed arguments and no shell.
        out = subprocess.run(  # noqa: S603  # nosec B603
            [*question, "show-keychain-info", str(keychain)],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if out.returncode == 0:
        return False
    said = f"{out.stderr or ''} {out.stdout or ''}"
    return "User interaction is not allowed" in said or "-25308" in said


def sign_in_keychain_locked(*, fixture_mode: bool = False) -> bool:
    """Whether this macOS process cannot open the login Keychain without user interaction (as over SSH).

    In fixture mode, the Keychain is asked about only when `<ENV_PREFIX>_SECURITY` is explicitly set, so tests that do
    not exercise Keychain state never ask macOS. When the CLI has a readable sign-in file outside the Keychain, nothing
    is asked and the result is False.
    """
    if sys.platform != "darwin":
        return False
    if fixture_mode and not os.environ.get(f"{ENV_PREFIX}_SECURITY"):
        return False
    if has_sign_in_file():
        return False
    keychain = Path.home() / "Library" / "Keychains" / "login.keychain-db"
    if not keychain.exists():
        return False
    question = keychain_question()
    if question is None:
        return False
    return _keychain_info_locked(question, keychain)


# ── The endpoint ──────────────────────────────────────────────────────────────────────────


class Provider:
    def __init__(
        self,
        state_dir: Path,
        session_root: Path,
        idle_timeout: float,
        connectors: list[Connector],
        fixture_mode: bool = False,
        service: bool = False,
        *,
        exit_idle: float = 0.0,
        socket_root: Path | None = None,
    ) -> None:
        self.service = service
        self.state_dir = Path(state_dir)
        # Identifies this process's endpoint, including when the operating system later reuses its process id.
        self.instance = secrets.token_hex(16)
        # The code this process runs, read once at start: a later update on disk does not change it.
        self.code_digest = code_digest()
        # Whether this process started without access to the login Keychain (as over SSH), checked once at start.
        self.keychain_locked = sign_in_keychain_locked(fixture_mode=fixture_mode)
        self.session_root = str(session_root)
        self.socket_root: str | None = str(socket_root) if socket_root is not None else None
        observed_start = process_start(os.getpid())
        self.own_start: int | None = int(observed_start) if observed_start is not None else None
        # Held while the session root is checked and made again, so two sessions that start together log one remaking.
        self.session_root_lock = threading.Lock()
        self.idle_timeout = float(idle_timeout)
        self.exit_idle = max(0.0, exit_idle)
        self.connectors = list(connectors)
        self.fixture_mode = fixture_mode
        self.sessions: dict[str, Any] = {}
        # conversation -> the highest generation Pi canceled (bounded, oldest dropped first)
        self.canceled: dict[str, Any] = {}
        self.lock = threading.Lock()
        # Folders of ended sessions that are still to be deleted.
        self.unremoved: list[Path] = []
        # Held while they are deleted: the cleanup pass and stop() can both be at it.
        self.removing = threading.Lock()
        # Read now, because without a free file it could not be read when it is needed.
        self.too_many_open_files = message("tooManyOpenFiles").format(package=CONFIG["package"])
        self.stopping = threading.Event()
        # Set when a newer extension asks this endpoint to make way: it starts no session and exits once idle.
        self.draining = threading.Event()
        # Set when setup's update marks the drain, cleared when setup's uninstall does: once the endpoint has drained,
        # it starts the package's endpoint for the Pi processes that still hold it (decide_hand_over, hand_over).
        self.update = False
        # Set under `holders_writing`: once the endpoint has decided to exit (decide_hand_over), a mark that arrives
        # before hand_over runs is decided at once; once hand_over runs, a mark changes nothing.
        self.exit_decided = False
        self.handover_started = False
        # Whether hand_over starts the package's endpoint once the port is closed.
        self.handover_due = False
        # Zero-downtime drain: while open turns finish, a draining endpoint moves to a private loopback port and
        # releases the canonical port immediately so a replacement can serve new turns without waiting.
        self.canonical_server: Server | None = None
        self.canonical_port = 0
        self.drain_server: Server | None = None
        self.drain_port: int | None = None
        self.drain_done = threading.Event()
        self.port_released = threading.Event()
        self.port_fd: int | None = None
        self.explicit_stop = False
        self.drain_lock = threading.Lock()
        self._draining_record_path: Path | None = None
        self.owners_checked = time.monotonic()
        self.responding = threading.Condition()
        self.responses = 0
        # Held for the whole write of `holders.json`, from the snapshot of the holders to the file's replacement, so
        # the write that finishes last always names the latest set (see write_holders).
        self.holders_writing = threading.Lock()
        # True while `holders.json` names other holders than `self.holders`, because its last write failed. The next
        # hold and the next owner check write it again.
        self.holders_behind = False
        # The Pi processes that keep this endpoint running while they are alive (see Holders in the docstring),
        # read from the state folder: those of the endpoint this one replaced, and of any before it, still alive.
        recorded = self.read_holders()
        self.holders: set[tuple[int, int]] = {owner for owner in recorded if owner_alive(owner)}
        if self.holders != recorded:
            self.write_holders()

    @contextlib.contextmanager
    def answering(self) -> Iterator[None]:
        """Keep the endpoint alive through the response to a cancellation."""
        with self.responding:
            self.responses += 1
        try:
            yield
        finally:
            with self.responding:
                self.responses -= 1
                self.responding.notify_all()

    def messages_route(self, path: Any) -> str | None:
        """ "" for the shared `/v1/messages`, a provider id for `/<provider_id>/v1/messages`,
        None for any other path."""
        if path == "/v1/messages":
            return ""
        for connector in self.connectors:
            if path == f"/{connector.provider_id}/v1/messages":
                return connector.provider_id
        return None

    def connector_for(self, model_id: Any, provider_id: Any = None) -> Connector:
        if provider_id:
            for connector in self.connectors:
                if connector.provider_id == provider_id and connector.accepts(model_id):
                    return connector
            raise ProviderError(
                400,
                "invalid_request_error",
                f"{provider_id} {MODEL_REJECTED_TEXT} {model_id}; the provider reads the model list again."
                " Choose a model in /model.",
            )
        for connector in self.connectors:
            if connector.serves(model_id):
                return connector
        # A full id no connector lists by name, which one may still accept.
        for connector in self.connectors:
            if connector.accepts(model_id):
                return connector
        served = " and ".join(f"{c.provider_id} {list(c.models())}" for c in self.connectors)
        raise ProviderError(
            400,
            "invalid_request_error",
            f"this endpoint {MODEL_REJECTED_TEXT} {model_id}; the provider reads the model list again."
            f" Choose a model in /model (it serves {served}).",
        )

    def _check_running(self) -> None:
        if self.stopping.is_set():
            raise ProviderError(
                503,
                "api_error",
                "the endpoint is stopping; retry after it restarts",
                outcome="endpoint-stopped",
            )

    def _check_new_session(self) -> None:
        self._check_running()
        if self.draining.is_set():
            raise ProviderError(
                503,
                "api_error",
                f"This {PACKAGE} endpoint is finishing open turns before it exits. Retry after they finish.",
                outcome="endpoint-draining",
            )

    def handle(self, body: dict[str, Any], handler: Any) -> None:
        self._check_running()
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            raise ProviderError(400, "invalid_request_error", "messages must be a list")
        if body.get("stream") is not True:
            raise ProviderError(400, "invalid_request_error", "only streaming is served")
        if not self.draining.is_set() and hasattr(handler, "_proxy_to_draining_held"):
            trailing_results = [b for b in trailing_user_blocks(messages) if b.get("type") == "tool_result"]
            if trailing_results:
                early_conv, _ = pi_binding(getattr(handler, "headers", None))
                if early_conv is not None:
                    with self.lock:
                        local_held = any(
                            s.pi_conversation == early_conv and s.state == "held" and not s.closed
                            for s in self.sessions.values()
                        )
                    if not local_held and handler._proxy_to_draining_held(early_conv):
                        return
        connector = self.connector_for(body.get("model"), getattr(handler, "messages_route", None))
        no_overage = no_overage_requested(getattr(handler, "headers", None))
        body, notice = connector.project_request(body)
        notice_client = (getattr(handler, "headers", None) or {}).get("x-pi-context-notice")
        messages = body["messages"]
        last = messages[-1] if messages and isinstance(messages[-1], dict) else {}
        blocks = content_blocks(last)
        results = [b for b in blocks if b.get("type") == "tool_result"]
        other = [
            b
            for b in blocks
            if b.get("type") != "tool_result" and not (b.get("type") == "text" and not str(b.get("text", "")).strip())
        ]
        # Validated before any path: a continuation must name a model this endpoint serves.
        connector.check_request(body)
        model = connector.resolve_model(body)
        controls = connector.request_controls(body)
        conversation, generation = (
            pi_binding(getattr(handler, "headers", None)) if connector.conversation_control else (None, None)
        )
        # A call the extension's marker names but no conversation owns: its session has no later
        # turn to wait for.
        owner = pi_owner(getattr(handler, "headers", None))
        delegated = from_delegated(getattr(handler, "headers", None))
        one_shot = (
            connector.conversation_control
            and conversation is None
            and from_extension(getattr(handler, "headers", None))
        )
        if conversation is not None and generation is not None:
            with self.lock:
                canceled_through = self.canceled.get(conversation, -1)
            if generation <= canceled_through:
                raise ProviderError(
                    409,
                    "invalid_request_error",
                    "Pi canceled this request before it arrived",
                )
        steer = None
        if connector.steering and last.get("role") == "user":
            # Pi delivers a steering message after the tool results, as another user message.
            tail = trailing_user_blocks(messages)
            results = [b for b in tail if b.get("type") == "tool_result"]
            extra = [
                b
                for b in tail
                if b.get("type") != "tool_result"
                and not (b.get("type") == "text" and not str(b.get("text", "")).strip())
            ]
            other = []  # text beside the results is a steer, not a reason to replace
            if results and extra:
                steer = (
                    extra if connector.steer_note is not None else render_prompt([{"role": "user", "content": extra}])
                )
        # The results this request answers with: each must name its own call before any session
        # is chosen, so one call is never answered twice and none is answered by a guess.
        result_ids = [b.get("tool_use_id") for b in results]
        if any(not isinstance(tool_id, str) or not tool_id for tool_id in result_ids):
            raise ProviderError(400, "invalid_request_error", "every tool_result needs a tool_use_id")
        if len(set(result_ids)) != len(result_ids):
            raise ProviderError(400, "invalid_request_error", "two tool_result blocks name the same tool_use_id")
        answered = set(result_ids)
        # Tool IDs identify held calls, not the context that produced them. A compacted or
        # rewritten prefix must start fresh with the supplied results, never answer the old
        # native while silently discarding the new context. Steering stays after this prefix.
        last_assistant = max(
            (
                i
                for i, message in enumerate(messages)
                if isinstance(message, dict) and message.get("role") == "assistant"
            ),
            default=-1,
        )
        held_history = normalized_messages(messages[: last_assistant + 1]) if results else None
        history = None
        if connector.later_turns and last.get("role") == "user" and not results:
            history = normalized_messages(messages)
        notice_history = normalized_messages(messages) if notice is not None else None
        match = None
        stale = []
        turns = []
        new_messages = 0
        notice_turns = []
        answered_ids = self._all_result_ids(messages)
        # One lock, also cancel's and every close-by-conversation's, covers the choice of a session
        # and its claim: a held session gets its `continuation_ids` and an idle one becomes `running`
        # before the lock is released, and a session this request replaces is marked for its close.
        with self.lock:
            self._check_running()
            if (
                conversation is not None
                and generation is not None
                and generation <= self.canceled.get(conversation, -1)
            ):
                # A cancel that arrived since the check above, seen under the lock cancel() takes.
                raise ProviderError(409, "invalid_request_error", "Pi canceled this request before it arrived")
            for session in self.sessions.values():
                with session.lock:
                    held = set(session.emitted)
                    # Closed, or marked for a close that is under way: it serves no request.
                    free = not session.closed and session.ending is None
                    claimed = set(session.continuation_ids) if free else set()
                    live = session.state == "held" and free and not claimed
                    idle = (
                        not self.draining.is_set()
                        and session.state == "idle"
                        and free
                        and session.proc is not None
                        and session.proc.poll() is None
                    )
                    accepted = session.accepted
                    # A bound session serves only its own Pi conversation; an unbound
                    # request serves only unbound sessions.
                    same_conversation = session.pi_conversation == conversation
                same_request = (
                    same_conversation
                    and session.connector is connector
                    and accepted == held_history
                    and session.controls == controls
                )
                if same_request and claimed & answered:
                    # Another request holds the claim and is delivering these results now.
                    raise ProviderError(
                        409, "invalid_request_error", "another request is already answering these tool calls"
                    )
                if held or claimed:
                    if (
                        live
                        and same_request
                        and last.get("role") == "user"
                        and results
                        and not other
                        and held == answered
                    ):
                        match = session
                    elif same_conversation and (held | claimed) & answered_ids:
                        stale.append(session)
                elif (
                    idle
                    and history is not None
                    and session.connector is connector
                    and session.controls == controls
                    and same_conversation
                    and accepted is not None
                    and len(history) > len(accepted)
                    and history[: len(accepted)] == accepted
                    and all(
                        role == "user" and all(block[0] != "tool_result" for block in blocks)
                        for role, blocks in history[len(accepted) :]
                    )
                ):
                    turns.append(session)
                    new_messages = len(history) - len(accepted)
                elif (
                    idle
                    and notice_history is not None
                    and session.connector is connector
                    and session.controls == controls
                    and same_conversation
                    and accepted == notice_history
                ):
                    notice_turns.append(session)
            if self.draining.is_set():
                if match is None:
                    self._check_new_session()
                stale.clear()
            direct_notice = len(notice_turns) == 1 and not turns and match is None
            taken = notice_turns[0] if direct_notice else (turns[0] if len(turns) == 1 and match is None else None)
            # A session that closed since it was read above (its own failure, or the reaper) is
            # taken by no one: the request then starts a fresh session, as if it had come later.
            # A mark cannot have come since: marks are made under this lock.
            if match is not None:
                with match.lock:
                    if match.closed or match.state != "held":
                        match = None
                    else:
                        match.continuation_ids = set(answered)
                        match.last_activity = time.monotonic()
                        match.bind(conversation, generation, owner, no_overage, delegated=delegated)
            if taken is not None:
                with taken.lock:
                    if taken.closed or taken.state != "idle":
                        taken = None
                    else:
                        taken.state = "running"
                        taken.bind(conversation, generation, owner, no_overage, delegated=delegated)
            for session in stale:
                session.mark_ending("replaced")
        for session in stale:
            session._interrupt_answer()
        for session in stale:
            session.close("replaced")
        out = Sse(handler)
        if match is not None:
            try:
                connector.prepare_notice(match, notice, client_version=notice_client)
                match.answer(results, steer)
            except ProviderError as exc:
                ended = match._close_request_error(exc.outcome, str(exc))
                if ended:
                    raise ProviderError(
                        409,
                        "invalid_request_error",
                        "the session ended before the tool results were delivered",
                        outcome="canceled",
                    ) from exc
                raise
            except Exception as exc:
                # A result that did not reach the CLI, or one that could not be built. Some of the
                # calls may be answered already, so the session cannot go back to `held`: it ends
                # here, and Pi gets an error instead of a dropped connection.
                undelivered = isinstance(exc, OSError)
                ended = match._close_request_error(
                    "client-disconnected" if undelivered else "error", f"{type(exc).__name__}: {exc}"
                )
                if ended:
                    raise ProviderError(
                        409,
                        "invalid_request_error",
                        "the session ended before the tool results were delivered",
                        outcome="canceled",
                    ) from exc
                raise ProviderError(
                    500,
                    "api_error",
                    f"the tool results did not reach {connector.label}, so the provider ended the session"
                    if undelivered
                    else f"provider failure: {type(exc).__name__}",
                ) from exc
            self._pump(match, out, messages)
            return
        if taken is not None:
            try:
                connector.prepare_notice(taken, notice, direct=direct_notice, client_version=notice_client)
                taken.next_turn(
                    {"role": "user", "content": notice} if direct_notice else newest_as_one(messages, new_messages)
                )
            except ProviderError as exc:
                ended = taken._close_request_error(exc.outcome, str(exc))
                if ended:
                    raise ProviderError(
                        409,
                        "invalid_request_error",
                        "the session ended before the message was sent",
                        outcome="canceled",
                    ) from exc
                raise
            except Exception as exc:
                undelivered = isinstance(exc, OSError)
                ended = taken._close_request_error(
                    "client-disconnected" if undelivered else "error", f"{type(exc).__name__}: {exc}"
                )
                if ended:
                    raise ProviderError(
                        409,
                        "invalid_request_error",
                        "the session ended before the message was sent",
                        outcome="canceled",
                    ) from exc
                raise ProviderError(
                    500,
                    "api_error",
                    f"the message did not reach {connector.label}, so the provider ended the session"
                    if undelivered
                    else f"provider failure: {type(exc).__name__}",
                ) from exc
            self._pump(taken, out, messages)
            return
        if not self.draining.is_set() and hasattr(handler, "_proxy_to_draining_held"):
            if results and handler._proxy_to_draining_held(conversation):
                return
            if conversation is not None and generation is not None and generation > 0:
                handler._cancel_draining_superseded(conversation, generation - 1)
        self._check_new_session()
        launch = connector.launch()
        model = {**model, "identity": connector.expected_identity(model, launch)}
        for attempt in range(2):
            no_resume = attempt > 0
            try:
                with self.lock:
                    # A drain and a new turn's admission take the same lock; admitted turns finish here.
                    self._check_new_session()
                    # Allocation and registration share stop's snapshot lock. Even the run folder
                    # belongs to a session stop can see before this request releases the lock.
                    session = Session(self, connector, body, model, launch, one_shot)
                    session.no_resume = no_resume
                    session.bind(conversation, generation, owner, no_overage, delegated=delegated)
                    # A cancel that arrived while this request was being set up is seen here, under
                    # the same lock cancel() takes, so the session is either registered in time to be
                    # ended by it or never started.
                    late = (
                        conversation is not None
                        and generation is not None
                        and generation <= self.canceled.get(conversation, -1)
                    )
                    # A late-canceled allocation is owned until close removes it, too.
                    self.sessions[session.id] = session
            except ProviderError as exc:
                if out.begun:
                    out.terminal_error({"type": "error", "error": {"type": exc.kind, "message": one_line(str(exc))}})
                    return
                raise
            if late:
                session.close("canceled", "Pi canceled this request while it was starting")
                if out.begun:
                    session.error(out, "Pi canceled this request before it started", kind="invalid_request_error")
                    return
                raise ProviderError(
                    409,
                    "invalid_request_error",
                    "Pi canceled this request before it started",
                )
            try:
                connector.prepare_notice(session, notice, direct=not messages, client_version=notice_client)
                session.start(body, launch)
            except ResumeFailed as exc:
                session.close("resume-failed", str(exc))
                if not no_resume:
                    log(f"{session.id}: resume failed ({exc}); starting a fresh session")
                    continue
                if out.begun:
                    session.error(out, str(exc))
                    return
                raise ProviderError(500, "api_error", str(exc)) from exc
            except ProviderError as exc:
                session.close(exc.outcome, str(exc))
                if out.begun:
                    session.error(out, str(exc), kind=exc.kind)
                    return
                raise
            except Exception as exc:
                session.close("error", f"{type(exc).__name__}: {exc}")
                if isinstance(exc, OSError) and exc.errno in (errno.EMFILE, errno.ENFILE):
                    log(f"{session.id}: {connector.label} did not start: {exc}")
                    message = self.too_many_open_files
                else:
                    message = f"{connector.label} did not start: {exc}"
                if out.begun:
                    session.error(out, message)
                    return
                raise ProviderError(500, "api_error", message) from exc
            if conversation is not None:
                # The conversation's earlier sessions are superseded by this one: its model,
                # controls or history changed, so they can serve no further request.
                self._end_conversation(conversation, "superseded", except_session=session)
            try:
                self._pump(session, out, messages, fallback=True)
            except ResumeFailed as exc:
                session.close("resume-failed", str(exc))
                if not no_resume:
                    log(f"{session.id}: resume failed ({exc}); starting a fresh session")
                    continue
                session.error(out, str(exc))
            return

    @staticmethod
    def _all_result_ids(messages: list[Any]) -> set[Any]:
        return {
            b["tool_use_id"]
            for m in messages
            for b in content_blocks(m)
            if b.get("type") == "tool_result" and isinstance(b.get("tool_use_id"), str) and b["tool_use_id"]
        }

    def _pump(self, session: Session, out: Sse, messages: list[Any], *, fallback: bool = False) -> None:
        """Stream a session's output to Pi. With `fallback`, the caller meets `ResumeFailed` with a fresh session."""
        try:
            session.pump(out, messages)
        except ResumeFailed as exc:
            if fallback:
                raise
            session.error(out, str(exc))
            session.close("resume-failed", str(exc))
        except OSError:
            session.close("client-disconnected")
        except ProviderError as exc:
            if not session.closed or session.receipt.get("outcome") in (
                "guidance-unconfirmed",
                "compacted",
                "denied",
                "error",
            ):
                session.error(out, str(exc))
                session.close(exc.outcome, str(exc))
        except Exception as exc:
            log(f"{session.id}: {type(exc).__name__}: {exc}")
            session.error(out, f"provider failure: {type(exc).__name__}")
            session.close("error", f"{type(exc).__name__}: {exc}")

    def _end_conversation(
        self,
        conversation: str,
        outcome: str,
        detail: Any = None,
        through: Any = None,
        except_session: Any = None,
    ) -> list[Any]:
        """End the live sessions bound to `conversation` (those whose last request generation
        is at or below `through`, when given). Sessions of other conversations are never
        touched. Returns the ids ended."""
        with self.lock:
            victims = [
                s
                for s in self.sessions.values()
                if s is not except_session
                and s.pi_conversation == conversation
                and s.connector.conversation_control
                and (through is None or s.pi_generation is None or s.pi_generation <= through)
            ]
            # Marked under the lock a request's claim takes: none of them is taken or answered
            # further while the ones before it in the list are being closed.
            for session in victims:
                session.mark_ending(outcome, detail)
        for session in victims:
            session._interrupt_answer()
        for session in victims:
            session.close(outcome, detail)
        return [s.id for s in victims]

    def cancel(self, conversation: str, generation: int, reason: str) -> list[Any]:
        """Pi canceled work of `conversation` up to `generation`: end its sessions of that
        age and refuse its older requests that arrive late."""
        with self.lock:
            self.canceled[conversation] = max(self.canceled.pop(conversation, -1), generation)
            while len(self.canceled) > CANCELED_KEEP:
                self.canceled.pop(next(iter(self.canceled)))
        return self._end_conversation(conversation, "canceled", f"Pi: {reason}", through=generation)

    def heartbeat(self, conversation: str, generation: int) -> list[Any]:
        """Pi still owns these sessions. An old runtime cannot renew a newer request."""
        touched = []
        with self.lock:
            for session in self.sessions.values():
                with session.lock:
                    if (
                        not session.closed
                        and session.connector.conversation_control
                        and session.pi_conversation == conversation
                        and session.pi_generation is not None
                        and generation >= session.pi_generation
                    ):
                        session.last_owner_contact = time.monotonic()
                        touched.append(session.id)
        return touched

    def forget(self, session: Session) -> None:
        with self.lock:
            self.sessions.pop(session.id, None)

    def write_receipt(self, receipt: dict[str, Any], quiet: bool = False) -> str | None:
        folder = self.state_dir / "receipts"
        try:
            make_private_dir(folder)
            fd, temporary = tempfile.mkstemp(prefix=".receipt-", dir=str(folder))
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                # The one choke point: whatever a receipt holds is scrubbed here, at any depth (scrub_receipt).
                json.dump(scrub_receipt(receipt), stream, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, folder / f"{receipt['session_id']}.json")
        except OSError as exc:
            failed = f"receipt for {receipt.get('session_id')} not written: {exc}"
            log(failed)
            return failed
        if quiet:
            return None
        log(
            json.dumps(
                {
                    key: receipt.get(key)
                    for key in (
                        "session_id",
                        "requested_model",
                        "served_model",
                        "identity_match",
                        "outcome",
                    )
                }
            )
        )
        return None

    def status(self) -> dict[str, Any]:
        with self.lock:
            sessions = list(self.sessions.values())
            holders = sorted(owner[0] for owner in self.holders)
        return {
            "schema": STATUS_SCHEMA,
            "package": PACKAGE,
            "version": VERSION,
            "protocol": PROTOCOL_VERSION,
            "pid": os.getpid(),
            "instance": self.instance,
            # Its process group: the process that started it leads it, so a start that ran it through a launcher
            # (a shell or a Python shim) knows it as its own.
            "pgid": os.getpgid(0),
            # Who this endpoint is, so an extension reuses it only when it is its own: the state folder it writes,
            # the package folder it runs from and the code it runs, each as the extension also resolves them.
            "state_dir": os.path.realpath(self.state_dir),
            "sandbox_usage_dir": os.path.realpath(state_base() / SANDBOX_DIR_NAME / "usage.d"),
            "root": os.path.realpath(PACKAGE_ROOT),
            "code": self.code_digest,
            "exit_idle_seconds": self.exit_idle,
            "draining": self.draining.is_set(),
            "service": self.service,
            "keychain_locked": self.keychain_locked,
            # Every request with X-Pi-Subscription-No-Overage is checked here before it is served. A replacement
            # forwards such a request to a draining endpoint only when this field says so.
            "no_overage_enforced": True,
            "holders": holders,
            "sessions": [s.status() for s in sessions],
        }

    def draining_dir(self) -> Path:
        return self.state_dir / DRAINING_DIR_NAME

    def write_draining_record(self, drain_port: int) -> None:
        folder = self.draining_dir()
        make_private_dir(folder)
        started = process_start(os.getpid())
        record = {
            "instance": self.instance,
            "pid": os.getpid(),
            "started": int(started) if started is not None else 0,
            "port": drain_port,
            "canonical_port": self.canonical_port,
        }
        target = folder / f"{self.instance}.json"
        fd, temporary = tempfile.mkstemp(prefix=".drain-", dir=str(folder))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(record, handle)
                handle.write("\n")
            os.chmod(temporary, 0o600)
            os.replace(temporary, target)
            self._draining_record_path = target
        except OSError:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            raise

    def remove_draining_record(self) -> None:
        path = self._draining_record_path or (self.draining_dir() / f"{self.instance}.json")
        self._draining_record_path = None
        with contextlib.suppress(OSError):
            path.unlink()

    def _read_draining_peer(self, path: Path) -> dict[str, Any] | None:
        if not DRAIN_INSTANCE_ID.fullmatch(path.stem) or path.is_symlink():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or data.get("instance") != path.stem:
            return None
        pid = data.get("pid")
        started = data.get("started")
        port = data.get("port")
        canonical = data.get("canonical_port")
        if (
            not isinstance(pid, int)
            or isinstance(pid, bool)
            or pid <= 0
            or pid == os.getpid()
            or not isinstance(started, int)
            or isinstance(started, bool)
            or not isinstance(port, int)
            or isinstance(port, bool)
            or not (1 <= port <= 65535)
            or port in (self.canonical_port, self.drain_port)
            or not isinstance(canonical, int)
            or isinstance(canonical, bool)
            or canonical < 0
        ):
            return None
        if canonical > 0 and self.canonical_port > 0 and canonical != self.canonical_port:
            return None
        if not owner_alive((pid, started)):
            with contextlib.suppress(OSError):
                path.unlink()
            return None
        return data

    def draining_peer(self, instance: str) -> dict[str, Any] | None:
        if instance == self.instance or not DRAIN_INSTANCE_ID.fullmatch(instance):
            return None
        path = self.draining_dir() / f"{instance}.json"
        if not path.is_file():
            return None
        return self._read_draining_peer(path)

    def draining_peers(self) -> list[dict[str, Any]]:
        folder = self.draining_dir()
        if not folder.is_dir():
            return []
        stamped: list[tuple[float, Path]] = []
        try:
            candidates = list(folder.glob("*.json"))
        except OSError:
            return []
        for candidate in candidates:
            try:
                stamped.append((candidate.lstat().st_mtime, candidate))
            except OSError:
                continue
        stamped.sort(key=lambda item: item[0], reverse=True)
        entries = [path for _, path in stamped]
        peers = []
        for path in entries:
            if path.stem == self.instance:
                continue
            peer = self._read_draining_peer(path)
            if peer is not None:
                peers.append(peer)
        return peers

    def close_idle_sessions(self) -> list[Any]:
        with self.lock:
            sessions = list(self.sessions.values())
        for session in sessions:
            with session.lock:
                idle = session.state == "idle" and not session.closed
            if idle:
                session.close("drained", "a newer version of the endpoint is replacing this one")
        with self.lock:
            return list(self.sessions.values())

    def _record_live_holders_locked(self) -> bool:
        """Drop dead holders and write holders.json if any live holders remain. Caller holds holders_writing."""
        with self.lock:
            holders = set(self.holders)
        gone = {owner for owner in holders if not owner_alive(owner)}
        with self.lock:
            self.holders -= gone
            held = bool(self.holders)
        if held:
            self.record_holders()
        return held

    def _prepare_drain_port(self, *, in_drain_request: bool) -> None:
        """Move open turns to a private loopback listener so the canonical port can be released immediately."""
        remaining = self.close_idle_sessions()
        with self.responding:
            other_responses = self.responses - (1 if in_drain_request else 0)
        if not remaining and other_responses <= 0:
            return
        with self.drain_lock:
            if self.drain_server is not None:
                return
            with self.holders_writing:
                self._record_live_holders_locked()
            try:
                drain_server = Server((HOST, 0), Handler)
            except OSError as exc:
                log(
                    f"could not open a private drain port ({exc});"
                    f" keeping port {self.canonical_port} until open turns finish"
                )
                return
            drain_server.provider = self  # type: ignore[attr-defined]
            drain_port = drain_server.server_address[1]
            threading.Thread(target=drain_server.serve_forever, daemon=True).start()
            try:
                self.write_draining_record(drain_port)
            except OSError as exc:
                log(
                    f"could not write the drain record ({exc});"
                    f" keeping port {self.canonical_port} until open turns finish"
                )
                drain_server.shutdown()
                drain_server.server_close()
                return
            self.drain_server = drain_server
            self.drain_port = drain_port
            log(f"moving open turns to private drain port {HOST}:{drain_port} and releasing port {self.canonical_port}")
        if not in_drain_request:
            self.release_canonical_port()

    def release_canonical_port(self) -> None:
        """Close the canonical listening socket so a replacement can bind immediately while open turns finish."""
        server = self.canonical_server
        if server is None or self.port_released.is_set():
            return
        self.port_released.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    def drain(
        self,
        protocol: Any,
        update: bool | None = None,
        *,
        reason: str | None = None,
        release_port: bool = True,
        in_drain_request: bool = False,
    ) -> bool:
        """A newer extension that speaks `protocol` asks this endpoint to make way. An endpoint that speaks
        the same protocol keeps serving; any other finishes already admitted turns and exits.
        `update` True is setup's mark: the endpoint then also hands over as it exits (decide_hand_over). False,
        from setup's uninstall, takes the mark back and keeps the canonical port until turns finish. None, from an
        extension or update drain, releases the canonical port immediately onto a private drain port when busy."""
        if protocol == PROTOCOL_VERSION:
            return False
        explicit_stop = update is False
        if self.service:
            update = False  # launchd/service supervisor is the only starter for this job.
        # Set under `holders_writing`: a write of `holders.json` already under way finishes first, and none starts
        # after but the handover's record of the live holders (decide_locked), made while this endpoint still holds
        # the port, before any replacing endpoint can run. A mark that comes after hand_over has started is not
        # taken, so the answer's `update` is what the endpoint does.
        with self.holders_writing:
            with self.lock:
                first_drain = not self.draining.is_set()
                self.draining.set()
                if explicit_stop:
                    self.explicit_stop = True
            if first_drain:
                log(reason or f"finishing open turns before exiting (drain requested with protocol {protocol!r})")
            if update is not None and update != self.update and not self.handover_started:
                self.update = update
                log(
                    "an update marked this drain: on exit it starts the new version for the open Pi windows"
                    if update
                    else "an uninstall took back the update's mark: on exit it starts nothing"
                )
                if self.exit_decided:
                    self.decide_locked()
        if release_port and not explicit_stop and not self.update and self.canonical_server is not None:
            self._prepare_drain_port(in_drain_request=in_drain_request)
        return True

    def decide_hand_over(self) -> None:
        """Called by exit_when_idle as a drained endpoint decides to exit, while it still holds the port, so no
        other endpoint can record a hold meanwhile. A drain request that changes the mark after this, and before
        hand_over runs, decides again; the port stays held while it is answered (answering)."""
        with self.holders_writing:
            self.exit_decided = True
            self.decide_locked()

    def decide_locked(self) -> None:
        """Only when setup's update marked the drain and Pi processes still hold this endpoint: record them in
        `holders.json`, which the next endpoint reads when it starts, and leave the start to hand_over. The caller
        holds `holders_writing`."""
        self.handover_due = False
        if not self.update:
            return
        if self._record_live_holders_locked():
            self.handover_due = True

    def hand_over(self, port: int, fixture: Path | None) -> None:
        """Called as the endpoint exits, once the server has closed its port. When decide_hand_over found it due,
        start the package's endpoint through the extension's own start path, `script/setup --start-endpoint`, on
        this port and state folder. The start runs on after this process exits and writes to this endpoint's log.
        That start path never sends the mark, so the endpoint it starts hands over only after another update marks
        its drain. A fixture endpoint (`fixture`, its folder) names a CLI inside that folder, which does not exist,
        so nothing the start runs reaches the real CLI or its sign-in."""
        with self.holders_writing:
            self.handover_started = True
            if not self.handover_due:
                return
        command = [str(PACKAGE_ROOT / "script" / "setup"), "--start-endpoint"]
        environment = {
            **os.environ,
            f"{ENV_PREFIX}_PORT": str(port),
            f"{ENV_PREFIX}_STATE_DIR": str(self.state_dir),
        }
        if fixture is not None:
            environment[CLI_PATH_ENV] = str(fixture / "no-cli")
        try:
            starter = subprocess.Popen(  # noqa: S603  # nosec B603
                command,
                stdin=subprocess.DEVNULL,
                stdout=sys.stderr.fileno(),
                stderr=subprocess.STDOUT,
                env=environment,
                start_new_session=True,
            )
        except OSError as exc:
            log(f"Could not start the new version for the open Pi windows: {exc}. Run script/setup again.")
            return
        log(f"Starting the new version for the open Pi windows (script/setup --start-endpoint, process {starter.pid})")

    def holders_file(self) -> Path:
        return self.state_dir / "holders.json"

    def read_holders(self) -> set[tuple[int, int]]:
        """The holders `holders.json` names; none when it is missing or unreadable."""
        try:
            record = json.loads(self.holders_file().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return set()
        return owners_named(record.get("holders") if isinstance(record, dict) else None)

    def write_holders(self) -> None:
        """Record the live holders in `holders.json`, written whole. Every change to the holders calls this after
        it. One write at a time takes the snapshot, writes it and replaces the file, all under `holders_writing`,
        so a write that began earlier never lands after a later one with an older set. A draining endpoint writes
        nothing: the endpoint replacing it may already have read the file and recorded holds of its own."""
        with self.holders_writing:
            if not self.draining.is_set():
                self.record_holders()

    def record_holders(self) -> bool:
        """Write `holders.json` from `self.holders`; whether the file now names them. The caller holds
        `holders_writing`. A failed write leaves `holders_behind` set."""
        with self.lock:
            names = sorted(owner_text(owner) for owner in self.holders)
        temporary = None
        try:
            make_private_dir(self.state_dir)
            fd, temporary = tempfile.mkstemp(prefix=".holders-", dir=str(self.state_dir))
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump({"holders": names}, stream)
                stream.write("\n")
            os.replace(temporary, self.holders_file())
        except OSError as exc:
            if temporary is not None:
                with contextlib.suppress(OSError):
                    os.unlink(temporary)
            log(f"holders not recorded: {exc}")
            self.holders_behind = True
            return False
        self.holders_behind = False
        return True

    def hold(self, owners: set[tuple[int, int]]) -> tuple[str, list[int]]:
        """Add each live Pi process in `owners` as a holder. Returns the answer and the pids that hold the endpoint
        now. The answer is "held" when the holders are in memory and in `holders.json`; "not-recorded" when the
        file could not be written, so the holders keep this endpoint running but an endpoint that replaces it would
        not know them (the next hold or owner check writes the file again); "draining" when the endpoint is
        draining, which adds no holder. The draining check, the registration and the write are one step under
        `holders_writing`, so a drain cannot fall between them."""
        if self.draining.is_set():
            return "draining", []
        live = {owner for owner in owners if owner_alive(owner)}
        with self.holders_writing:
            if self.draining.is_set():
                return "draining", []
            with self.lock:
                added = live - self.holders
                self.holders |= live
                pids = sorted(owner[0] for owner in self.holders)
            if added:
                log(f"held by the Pi process(es) {sorted(owner[0] for owner in added)}")
            recorded = self.record_holders() if added or self.holders_behind else True
        return ("held" if recorded else "not-recorded"), pids

    def check_owners(self) -> None:
        """The owner check: end the sessions whose Pi process has ended, and drop the holders that have ended."""
        verdicts: dict[tuple[int, int], bool] = {}
        self.close_orphans(verdicts)
        with self.lock:
            holders = set(self.holders)
        for owner in holders:
            if owner not in verdicts:
                verdicts[owner] = owner_alive(owner)
        gone = {owner for owner in holders if not verdicts[owner]}
        if gone:
            with self.lock:
                self.holders -= gone
            log(f"the holding Pi process(es) {sorted(owner[0] for owner in gone)} have ended")
        if gone or self.holders_behind:
            self.write_holders()

    def resolved_socket_root(self) -> str:
        root = self.socket_root if self.socket_root is not None else SOCKET_ROOT
        if self.socket_root is not None:
            make_private_dir(Path(root))
        return root

    def ensure_session_root(self) -> None:
        """Make the session root again when it is gone, as make_private_dir makes it at start, and log that once each
        time. It lives in the system's temporary folder, which another program can empty while the endpoint runs;
        without it, every new session would fail."""
        root = Path(self.session_root)
        with self.session_root_lock:
            # Anything already there is left as make_private_dir leaves it at start: a file there fails at mkdtemp.
            if root.exists():
                return
            make_private_dir(root)
        log(f"the session folder {root} was missing, so the endpoint made it again")

    def close_orphans(self, verdicts: dict[tuple[int, int], bool] | None = None) -> list[str]:
        """End the sessions whose Pi process has ended. Returns the ids ended. `verdicts` keeps each owner's
        answer for the caller."""
        with self.lock:
            sessions = [s for s in self.sessions.values() if s.owner is not None and not s.closed]
        if verdicts is None:
            verdicts = {}
        ended = []
        for session in sessions:
            owner = session.owner
            if owner is None:
                continue
            if owner not in verdicts:
                verdicts[owner] = owner_alive(owner)
            if not verdicts[owner]:
                session.close("owner-gone", f"the Pi process {owner[0]} that sent its requests has ended")
                ended.append(session.id)
        return ended

    def reap_once(self) -> None:
        now = time.monotonic()
        if now - self.owners_checked >= owner_watch_seconds():
            self.owners_checked = now
            self.check_owners()
        with self.lock:
            sessions = list(self.sessions.values())
        for session in sessions:
            with session.lock:
                if session.closed:
                    continue
                state = session.state
                claimed = bool(session.continuation_ids)
                now = time.monotonic()
                owned = bool(session.pi_conversation) and session.connector.conversation_control
                idle = now - session.last_activity
                orphaned = now - session.last_owner_contact
            exited = session.proc is not None and session.proc.poll() is not None
            if owned and orphaned > PI_BACKSTOP_SECONDS:
                session.close(
                    "reaped",
                    f"no Pi contact for {int(orphaned)} s",
                    owner_expired_before=now - PI_BACKSTOP_SECONDS,
                )
            elif not claimed and state in ("held", "idle") and exited:
                session.close(f"exited-while-{state}", only_if_waiting=True)
            elif not claimed and not owned and state in ("held", "idle") and idle > self.idle_timeout:
                session.close(
                    "reaped", f"no request for {int(idle)} s", only_if_waiting=True, idle_before=now - self.idle_timeout
                )

    def remove_leftovers(self) -> None:
        """Delete the folders of ended sessions that could not be deleted then, such as when no file was free."""
        with self.removing:
            for folder in list(self.unremoved):
                shutil.rmtree(folder, ignore_errors=True)
                if not os.path.lexists(folder):
                    self.unremoved.remove(folder)

    def reap_forever(self) -> None:
        while not self.stopping.wait(0.5):
            self.reap_once()
            self.remove_leftovers()

    def stop(self) -> list[Any]:
        """Finish cleanup, including closes already running, and drain cancel responses.
        The shared deadline bounds waits for other threads, not this thread's cleanup steps.
        Return every failed step or unfinished wait instead of reporting a clean exit.
        """
        self.stopping.set()
        deadline = time.monotonic() + CLOSE_WAIT_SECONDS
        with self.lock:
            sessions = list(self.sessions.values())
        problems: list[Any] = []
        for session in sessions:
            session.close("endpoint-stopped", timeout=max(0.0, deadline - time.monotonic()))
            if not session.cleaned.is_set():
                problems.append(f"{session.id} [{session.dir}]: cleanup not finished after {CLOSE_WAIT_SECONDS:g} s")
            problems.extend(f"{session.id} [{session.dir}]: {e}" for e in session.cleanup_errors)
        # No cleanup pass follows, and the closed sessions have given their files back.
        self.remove_leftovers()
        with self.responding:
            drained = self.responding.wait_for(
                lambda: self.responses == 0,
                timeout=max(0.0, deadline - time.monotonic()),
            )
            unanswered = self.responses
        if not drained:
            problems.append(f"{unanswered} response(s) not written")
        return problems


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = PACKAGE

    def setup(self) -> None:
        # When the server took the connection: a status answer its client did not wait for says how long it took.
        self.accepted = time.monotonic()
        super().setup()

    def log_message(self, *_args: Any) -> None:
        return

    def _json(
        self, status: int, value: dict[str, Any], *, scrub: bool = True, headers: dict[str, str] | None = None
    ) -> None:
        instance = getattr(self, "request_instance", None)
        if instance is not None:
            value = {**value, "instance": instance}
        data = json.dumps(scrub_reply(value) if scrub else value).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        for name, text in (headers or {}).items():
            self.send_header(name, text)
        self.end_headers()
        self.wfile.write(data)

    def _error(self, status: int, kind: str, message: str) -> None:
        self._json(status, {"type": "error", "error": {"type": kind, "message": terminal_safe(message)}})

    def do_GET(self) -> None:
        if not self._local_host():
            # A page that had its own name resolve to this address reads nothing, not even the status.
            self._error(403, "permission_error", "the request names another host")
            return
        path = urlparse(self.path).path
        provider = self.server.provider  # type: ignore[attr-defined]
        if path == "/status":
            answer = provider.status()
            try:
                self._json(200, answer)
            except (BrokenPipeError, ConnectionResetError) as exc:
                # Pi's status request gives up after 800 ms. One line with how long this answer took and how busy the
                # endpoint was, where the server would print a traceback. Evidence only.
                self.close_connection = True
                log(
                    "a status request's client left before its answer was written, "
                    f"{time.monotonic() - self.accepted:.1f} s after the connection was accepted "
                    f"({len(answer.get('sessions') or [])} open sessions, {threading.active_count()} threads; "
                    f"{type(exc).__name__})"
                )
        elif path == "/v1/models":
            records = [record for c in provider.connectors if (record := read_catalog(c.provider_id)) is not None]
            if not records:
                self._error(404, "not_found_error", "No saved model list.")
            else:
                one = len(provider.connectors) == 1
                proof = one and self.headers.get_all("X-Pi-Subscription-Proof") == ["1"]
                headers = {}
                if proof:
                    # The account first: its check may refresh the connector's overage reading.
                    account = self._catalog_subscription(provider)
                    if account is not None:
                        headers["X-Pi-Subscription-Account"] = account
                    # Every request with X-Pi-Subscription-No-Overage is checked in do_POST, for every connector.
                    headers["X-Pi-Subscription-No-Overage-Enforced"] = "true"
                    can_cover = overage_now(provider.connectors[0])
                    if can_cover is not None:
                        headers["X-Pi-Subscription-Extra-Usage"] = "true" if can_cover else "false"
                self._json(200, records[0] if one else {"providers": records}, scrub=False, headers=headers)
        else:
            self._error(404, "not_found_error", "no such path")

    def _refuse_overage(self, reason: str) -> None:
        """The refusal of a request that forbids billable overage the bridge cannot rule out, for `reason`, one of
        NO_OVERAGE_KEYS."""
        self._json(
            429,
            {"type": "error", "error": {**NO_OVERAGE_ERROR, "message": no_overage_text(reason)}},
            headers={"X-Pi-Subscription-Refusal": "no-overage", "x-should-retry": "false"},
        )

    def _overage_refusal(self, body: dict[str, Any], route: Any) -> str | None:
        """Why the request's connector cannot serve a request that forbids billable overage: no fresh reading, or a
        reading that overage could cover its sends. None when a fresh reading says it cannot. A request no
        connector serves is left to handle, which refuses it with the reason."""
        try:
            connector = self.server.provider.connector_for(body.get("model"), route)  # type: ignore[attr-defined]
        except ProviderError:
            return None
        can_cover = overage_now(connector)
        if can_cover is None:
            return "noOverageUnknown"
        return "noOveragePossible" if can_cover else None

    def _paid_use(self, body: dict[str, Any], route: Any) -> dict[str, Any] | None:
        """The used-up limit that stops this request, because it would run on paid credits the person has not allowed;
        None when it may run. A request no connector serves is left to handle, which refuses it with the reason."""
        try:
            connector = self.server.provider.connector_for(body.get("model"), route)  # type: ignore[attr-defined]
        except ProviderError:
            return None
        spent = connector.paid_use(body.get("model"))
        return None if spent is None or paid_credits_allowed() else spent

    def _catalog_subscription(self, provider: Provider) -> str | None:
        if self.headers.get_all("X-Pi-Subscription-Proof") != ["1"] or provider.draining.is_set():
            return None
        try:
            account = provider.connectors[0].subscription_account()
        except (OSError, ProviderError):
            return None
        if account is None or provider.draining.is_set() or not re.fullmatch(r"[a-z0-9-]{1,32}:[0-9a-f]{32}", account):
            return None
        return account

    def _cancel(self, heartbeat: bool = False) -> None:
        try:
            length = int(self.headers.get("content-length") or 0)
        except ValueError:
            length = -1
        if length <= 0 or length > CANCEL_BODY_BYTES:
            self._error(400, "invalid_request_error", "a small JSON body is required")
            return
        try:
            body = json.loads(self.rfile.read(length))
        except ValueError:
            body = None
        conversation = body.get("conversation") if isinstance(body, dict) else None
        generation = body.get("generation") if isinstance(body, dict) else None
        reason = body.get("reason") if isinstance(body, dict) else None
        if (
            not isinstance(conversation, str)
            or not CONVERSATION_ID.fullmatch(conversation)
            or not isinstance(generation, int)
            or isinstance(generation, bool)
            or generation < 0
        ):
            self._error(
                400,
                "invalid_request_error",
                "cancel needs a conversation id and a generation number",
            )
            return
        provider = self.server.provider  # type: ignore[attr-defined]
        if heartbeat:
            touched = provider.heartbeat(conversation, generation)
            if not touched and not provider.draining.is_set() and self._drain_hops() < MAX_DRAIN_PROXY_HOPS:
                touched += self._forward_control_to_draining(
                    "/v1/conversation/heartbeat",
                    {"conversation": conversation, "generation": generation},
                    "touched",
                )
            self._json(200, {"conversation": conversation, "touched": touched})
            return
        safe_reason = bound_text(reason or "canceled", CANCEL_REASON_CHARS)
        ended = provider.cancel(conversation, generation, safe_reason)
        if not provider.draining.is_set() and self._drain_hops() < MAX_DRAIN_PROXY_HOPS:
            ended += self._forward_control_to_draining(
                "/v1/conversation/cancel",
                {"conversation": conversation, "generation": generation, "reason": safe_reason},
                "canceled",
            )
        self._json(200, {"conversation": conversation, "canceled": ended})

    def _drain(self) -> None:
        try:
            length = int(self.headers.get("content-length") or 0)
            body = json.loads(self.rfile.read(length)) if 0 < length <= CANCEL_BODY_BYTES else None
        except ValueError:
            body = None
        protocol = body.get("protocol") if isinstance(body, dict) else None
        marked = body.get("update") if isinstance(body, dict) else None
        update = marked if isinstance(marked, bool) else None
        if not isinstance(protocol, int) or isinstance(protocol, bool):
            self._error(400, "invalid_request_error", "drain needs the protocol number the caller speaks")
            return
        provider = self.server.provider  # type: ignore[attr-defined]
        release_port = body.get("release_port") is True if isinstance(body, dict) else False
        draining = provider.drain(
            protocol,
            update,
            release_port=(release_port and update is not False),
            in_drain_request=True,
        )
        with provider.lock:
            open_sessions = len(provider.sessions)
        reply: dict[str, Any] = {
            "draining": draining,
            "protocol": PROTOCOL_VERSION,
            "sessions": open_sessions,
            "update": provider.update,
        }
        if provider.drain_port is not None:
            reply["drain_port"] = provider.drain_port
        try:
            self._json(200, reply)
            with contextlib.suppress(OSError):
                self.wfile.flush()
        finally:
            # The drain has begun, so the port goes free even when the caller hung up before this answer. A
            # replacement could not start otherwise.
            if provider.drain_server is not None:
                provider.release_canonical_port()

    def _hold(self) -> None:
        try:
            length = int(self.headers.get("content-length") or 0)
            body = json.loads(self.rfile.read(length)) if 0 < length <= CANCEL_BODY_BYTES else None
        except ValueError:
            body = None
        owners = owners_named(body.get("holders") if isinstance(body, dict) else None)
        if not owners:
            self._error(400, "invalid_request_error", "hold needs a list of Pi processes as <pid>:<start>")
            return
        answer, holders = self.server.provider.hold(owners)  # type: ignore[attr-defined]
        if answer == "draining":
            self._json(409, {"holders": [], "draining": True})
        else:
            # 202: the hold keeps this endpoint running but is not yet in holders.json.
            self._json(200 if answer == "held" else 202, {"holders": holders, "recorded": answer == "held"})

    def _local_host(self) -> bool:
        host = (self.headers.get("host") or "").rsplit(":", 1)[0].strip("[]").lower()
        return host in ("127.0.0.1", "localhost", "::1")

    def _untrusted(self) -> tuple[int, str] | None:
        """Why a POST did not come from a local program, or None when it did. A web page can send a cross-origin
        POST to a loopback port: a browser adds an Origin header, can send a body without a JSON content type
        without asking first, and, after a DNS change, names its own host. Each of these is refused."""
        if self.headers.get("origin") is not None:
            return 403, "requests from a web page are refused"
        if not self._local_host():
            return 403, "the request names another host"
        if (self.headers.get("content-type") or "").split(";")[0].strip().lower() != "application/json":
            return 415, "the body must be sent as application/json"
        return None

    def _drain_hops(self) -> int:
        try:
            return max(0, int(self.headers.get("x-pi-drain-hops") or 0))
        except ValueError:
            return MAX_DRAIN_PROXY_HOPS

    def _forward_headers(self) -> dict[str, str]:
        forwarded: dict[str, str] = {"x-pi-drain-hops": str(self._drain_hops() + 1)}
        for key, value in self.headers.items():
            lower = key.lower()
            if lower != "x-pi-drain-hops" and (
                lower in ("content-type", "x-api-key") or lower.startswith(("anthropic-", "x-pi-"))
            ):
                forwarded[key] = value
        return forwarded

    def _relay_refusal_headers(self, resp: http.client.HTTPResponse) -> None:
        """A peer's refusal keeps the headers that mark it as one and tell Pi not to retry it."""
        for name in PROXY_REFUSAL_HEADERS:
            value = resp.getheader(name)
            if value is not None:
                self.send_header(name, value)

    def _stream_proxy_response(self, resp: http.client.HTTPResponse, on_start: Any) -> None:
        content_type = resp.getheader("content-type") or ""
        content_length = resp.getheader("content-length")
        if "text/event-stream" in content_type.lower() or content_length is None:
            self.close_connection = True
            on_start()
            self.send_response(resp.status)
            if content_type:
                self.send_header("content-type", content_type)
            cache_control = resp.getheader("cache-control")
            if cache_control:
                self.send_header("cache-control", cache_control)
            self._relay_refusal_headers(resp)
            self.end_headers()
            while True:
                try:
                    chunk = resp.read1(8192)
                except (OSError, http.client.HTTPException):
                    break
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                    self.wfile.flush()
                except OSError:
                    break
            return
        payload = resp.read()
        on_start()
        self.send_response(resp.status)
        if content_type:
            self.send_header("content-type", content_type)
        self.send_header("content-length", str(len(payload)))
        self._relay_refusal_headers(resp)
        self.end_headers()
        with contextlib.suppress(OSError):
            self.wfile.write(payload)
            self.wfile.flush()

    def _proxy_request(
        self,
        port: int,
        target_path: str,
        raw_body: bytes,
        *,
        accept_503: bool = False,
    ) -> bool:
        conn = http.client.HTTPConnection(HOST, port, timeout=5.0)
        started = False

        def mark_started() -> None:
            nonlocal started
            started = True

        try:
            conn.request("POST", target_path, body=raw_body, headers=self._forward_headers())
            if conn.sock is not None:
                conn.sock.settimeout(None)
            resp = conn.getresponse()
            if accept_503 and resp.status == 503:
                return False
            self._stream_proxy_response(resp, mark_started)
            return True
        except (OSError, http.client.HTTPException):
            return started
        finally:
            with contextlib.suppress(OSError):
                conn.close()

    @staticmethod
    def _peer_status(port: int) -> dict[str, Any] | None:
        conn = http.client.HTTPConnection(HOST, port, timeout=2.0)
        try:
            conn.request("GET", "/status")
            resp = conn.getresponse()
            if resp.status != 200:
                return None
            status = json.loads(resp.read())
        except (OSError, ValueError, http.client.HTTPException):
            return None
        finally:
            with contextlib.suppress(OSError):
                conn.close()
        return status if isinstance(status, dict) else None

    @staticmethod
    def _enforces_no_overage(status: dict[str, Any] | None) -> bool:
        """Whether a peer's /status confirms it enforces X-Pi-Subscription-No-Overage. Without that confirmation, a
        request that forbids overage never reaches it."""
        return isinstance(status, dict) and status.get("no_overage_enforced") is True

    @staticmethod
    def _peer_has_session(status: dict[str, Any] | None, conversation: str | None, *, held_only: bool) -> bool:
        """Whether a peer's /status, read once by the caller, lists this conversation. A peer that did not answer
        lists none, so the caller's other checks of the same status never disagree with this one."""
        sessions = status.get("sessions") if isinstance(status, dict) else None
        if not isinstance(sessions, list):
            return False
        return any(
            isinstance(item, dict)
            and item.get("conversation") == conversation
            and (not held_only or item.get("state") == "held")
            for item in sessions
        )

    def _proxy_to_draining_held(self, conversation: str | None) -> bool:
        raw_body = getattr(self, "raw_body", None)
        subpath = getattr(self, "request_path", None)
        if not isinstance(raw_body, bytes) or not isinstance(subpath, str):
            return False
        if self._drain_hops() >= MAX_DRAIN_PROXY_HOPS:
            return False
        provider = self.server.provider  # type: ignore[attr-defined]
        for peer in provider.draining_peers():
            status = self._peer_status(peer["port"])
            if not self._peer_has_session(status, conversation, held_only=True):
                continue
            if no_overage_requested(self.headers) and not self._enforces_no_overage(status):
                self._refuse_overage("noOverageUnenforced")
                return True
            target = f"/_pi/instance/{peer['instance']}{subpath}"
            if self._proxy_request(peer["port"], target, raw_body, accept_503=True):
                return True
        return False

    def _cancel_draining_superseded(self, conversation: str, generation: int) -> None:
        if self._drain_hops() >= MAX_DRAIN_PROXY_HOPS:
            return
        provider = self.server.provider  # type: ignore[attr-defined]
        peers = provider.draining_peers()
        if not peers:
            return
        for peer in peers:
            if not self._peer_has_session(self._peer_status(peer["port"]), conversation, held_only=False):
                continue
            self._post_peer_control(
                peer,
                "/v1/conversation/cancel",
                {"conversation": conversation, "generation": generation, "reason": "replaced"},
            )

    def _post_peer_control(self, peer: dict[str, Any], subpath: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        conn = http.client.HTTPConnection(HOST, peer["port"], timeout=2.0)
        try:
            body = json.dumps(payload).encode("utf-8")
            conn.request(
                "POST",
                f"/_pi/instance/{peer['instance']}{subpath}",
                body=body,
                headers={
                    "content-type": "application/json",
                    "x-pi-drain-hops": str(self._drain_hops() + 1),
                },
            )
            resp = conn.getresponse()
            if resp.status != 200:
                return None
            data = json.loads(resp.read() or b"{}")
            return data if isinstance(data, dict) else None
        except (OSError, ValueError, http.client.HTTPException):
            return None
        finally:
            with contextlib.suppress(OSError):
                conn.close()

    def _forward_control_to_draining(self, subpath: str, payload: dict[str, Any], field: str) -> list[Any]:
        provider = self.server.provider  # type: ignore[attr-defined]
        collected: list[Any] = []
        for peer in provider.draining_peers():
            answer = self._post_peer_control(peer, subpath, payload)
            if isinstance(answer, dict):
                value = answer.get(field)
                if isinstance(value, list):
                    collected.extend(value)
        return collected

    def _proxy_other_instance(self, target_instance: str, subpath: str) -> bool:
        provider = self.server.provider  # type: ignore[attr-defined]
        is_control = subpath in DRAIN_PROXY_CONTROL_PATHS
        is_messages = provider.messages_route(subpath) is not None
        if not (is_control or is_messages) or self._drain_hops() >= MAX_DRAIN_PROXY_HOPS:
            return False
        peer = provider.draining_peer(target_instance)
        if peer is None:
            return False
        limit = CANCEL_BODY_BYTES if is_control else MAX_REQUEST_BYTES
        try:
            length = int(self.headers.get("content-length") or 0)
        except ValueError:
            length = -1
        if length <= 0 or length > limit:
            self.close_connection = True
            self._error(413 if length > limit else 400, "invalid_request_error", "invalid request body size")
            return True
        protected = is_messages and no_overage_requested(self.headers)
        if protected:
            status = self._peer_status(peer["port"])
            if status is None:
                self.close_connection = True  # the body was not read
                self._refuse_overage("noOverageUnverified")
                return True
            if not self._enforces_no_overage(status):
                self.close_connection = True  # the body was not read
                self._refuse_overage("noOverageUnenforced")
                return True
        raw_body = self.rfile.read(length)
        with provider.answering():
            if self._proxy_request(
                peer["port"],
                f"/_pi/instance/{target_instance}{subpath}",
                raw_body,
                accept_503=is_messages,
            ):
                return True
        self.close_connection = True
        self._json(
            409,
            {
                "ignored": True,
                "type": "error",
                "error": {"type": "invalid_request_error", "message": "this request names another endpoint"},
            },
        )
        return True

    def do_POST(self) -> None:
        self.request_instance = None
        self.request_path = None
        self.raw_body = None
        path = urlparse(self.path).path
        refused = self._untrusted()
        if refused is not None:
            self.close_connection = True  # the body was not read
            self._error(refused[0], "permission_error" if refused[0] == 403 else "invalid_request_error", refused[1])
            return
        # The route binds each operation to the endpoint read on /status, so a request without an instance matches none.
        # A replacement forwards active/held turn traffic to a live draining peer and refuses any other instance.
        guarded = False
        match = re.fullmatch(r"/_pi/instance/([0-9a-f]{32})(/.*)", path)
        if match:
            if match.group(1) != self.server.provider.instance:  # type: ignore[attr-defined]
                if self._proxy_other_instance(match.group(1), match.group(2)):
                    return
                self.close_connection = True
                self._json(
                    409,
                    {
                        "ignored": True,
                        "type": "error",
                        "error": {"type": "invalid_request_error", "message": "this request names another endpoint"},
                    },
                )
                return
            guarded = True
            self.request_instance = match.group(1)
            path = match.group(2)
        controls = ("/v1/drain", "/v1/hold", "/v1/conversation/cancel", "/v1/conversation/heartbeat")
        if not guarded and (path in controls or from_extension(self.headers)):
            self.close_connection = True
            self._error(409, "invalid_request_error", "this request needs the endpoint instance")
            return
        if path == "/v1/drain":
            with self.server.provider.answering():  # type: ignore[attr-defined]
                self._drain()
            return
        if path == "/v1/hold":
            with self.server.provider.answering():  # type: ignore[attr-defined]
                self._hold()
            return
        if path in ("/v1/conversation/cancel", "/v1/conversation/heartbeat"):
            with self.server.provider.answering():  # type: ignore[attr-defined]
                self._cancel(heartbeat=path.endswith("/heartbeat"))
            return
        route = self.server.provider.messages_route(path)  # type: ignore[attr-defined]
        if route is None:
            self._error(404, "not_found_error", "only /v1/messages is served")
            return
        self.messages_route = route
        self.request_path = path
        try:
            length = int(self.headers.get("content-length") or 0)
        except ValueError:
            length = -1
        if length > MAX_REQUEST_BYTES:
            self.close_connection = True  # the body was not read
            self._error(413, "invalid_request_error", f"the request is larger than {MAX_REQUEST_BYTES >> 20} MB")
            return
        if length <= 0:
            self._error(400, "invalid_request_error", "a JSON body is required")
            return
        raw_body = self.rfile.read(length)
        self.raw_body = raw_body
        try:
            body = json.loads(raw_body)
        except ValueError:
            self._error(400, "invalid_request_error", "the body is not JSON")
            return
        if not isinstance(body, dict):
            self._error(400, "invalid_request_error", "the body is not an object")
            return
        refusal = self._overage_refusal(body, route) if no_overage_requested(self.headers) else None
        if refusal is not None:
            # Refused before any session is chosen or started, so no model request is made.
            self._refuse_overage(refusal)
            return
        spent = self._paid_use(body, route)
        if spent is not None:
            log(f"refused: {spent.get('limit')} used up and paid credits are not allowed")
            self._json(
                429,
                {"type": "error", "error": {**NO_OVERAGE_ERROR, "message": paid_credits_text(spent)}},
                headers={"X-Pi-Subscription-Refusal": "paid-credits", "x-should-retry": "false"},
            )
            return
        try:
            with self.server.provider.answering():  # type: ignore[attr-defined]
                self.server.provider.handle(body, self)  # type: ignore[attr-defined]
        except NoOverageRefused as exc:
            log(f"refused: {exc}")
            with contextlib.suppress(OSError):
                self._refuse_overage(exc.reason)
        except ProviderError as exc:
            log(f"refused: {exc}")
            with contextlib.suppress(OSError):
                self._error(exc.status, exc.kind, str(exc))


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def server_bind(self) -> None:
        # Skip HTTPServer's reverse-DNS socket.getfqdn() call between bind() and listen():
        # loopback endpoints never need reverse DNS, and blocking there widens the Linux
        # SO_REUSEADDR double-bind window before listen().
        socketserver.TCPServer.server_bind(self)
        addr = self.socket.getsockname()
        self.server_name = str(addr[0])
        self.server_port = int(addr[1])


def bind_server(host: str, port: int, handler: type[Any] = Handler) -> Server:
    """Bind and activate the loopback HTTP server once, failing immediately on any bind or listen error."""
    if sys.platform == "linux" and port > 0:
        # On Linux with SO_REUSEADDR, two binds can succeed before either socket
        # listens, and then both listen() calls can fail. Claim the address in this
        # network namespace until listen() returns. The abstract Unix socket never
        # listens and leaves no file on exit.
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as claim:
            claim.bind(f"\0pi-subscription-bridge/tcp4/{host}:{port}")
            return Server((host, port), handler)
    return Server((host, port), handler)


def load_fixture(folder: Path, connectors: list[Any]) -> None:
    """Configure every connector whose marker the fixture folder holds; refuse otherwise."""
    folder = Path(folder)
    reason = not_disposable(folder)
    if reason:
        raise SystemExit2(f"fixture refused: the fixture folder {reason}")
    if folder.is_symlink() or not folder.is_dir():
        raise SystemExit2(f"fixture refused: {folder} is not a folder")
    configured = 0
    for connector in connectors:
        connector.fixture_mode = True
        connector.fixture = connector.load_fixture(folder)
        configured += connector.fixture is not None
    if not configured:
        markers = " or ".join(c.fixture_marker for c in connectors)
        raise SystemExit2(f"fixture refused: {folder} has no {markers}")


def watch_parent(provider: Provider, server: Server) -> None:
    """A fixture endpoint's owner is the process that started it: stop when it has gone."""
    parent = os.getppid()
    while not provider.stopping.wait(0.5):
        if os.getppid() != parent:
            log(f"the process that started this fixture endpoint ({parent}) has gone")
            provider.drain_done.set()
            server.shutdown()
            if provider.drain_server is not None:
                provider.drain_server.shutdown()
            return


def exit_when_idle(
    provider: Provider, server: Server, seconds: float, clock: Callable[[], float] = time.monotonic
) -> None:
    """An endpoint started on demand ends itself after `seconds` with no live holder, no session
    and no request in flight, bound or unbound. A holder, a session or a response restarts the
    count, so the count begins when the last holder the owner check found alive has gone. A
    draining endpoint ignores its holders, closes its idle sessions, which hold no work, and exits
    as soon as nothing else is in flight; `seconds` 0 means it exits only when draining. `clock`
    is the idle clock, which tests replace."""
    idle_since = clock()
    while not provider.stopping.wait(0.1):
        draining = provider.draining.is_set()
        if draining:
            sessions = provider.close_idle_sessions()
        else:
            with provider.lock:
                sessions = list(provider.sessions.values())
        with provider.lock:
            held = bool(provider.holders) and not draining
        with provider.responding:
            busy = bool(sessions) or provider.responses > 0 or held
        now = clock()
        if busy:
            idle_since = now
        elif draining or (seconds > 0 and now - idle_since >= seconds):
            log("drained; exiting" if draining else f"no holder, session or request for {int(seconds)} s; exiting")
            if provider.drain_server is not None:
                provider.remove_draining_record()
                provider.drain_done.set()
                provider.drain_server.shutdown()
                return
            if draining:
                provider.decide_hand_over()
            provider.drain_done.set()
            server.shutdown()
            return


CODE_CHECK_SECONDS = 60


def watch_code(provider: Provider, seconds: float = CODE_CHECK_SECONDS) -> None:
    """Only watch the package directory this process started from."""
    while not provider.stopping.wait(seconds) and not provider.draining.is_set():
        try:
            changed = code_digest() != provider.code_digest
        except OSError:
            continue  # A file may be between versions. Check again next time.
        if changed:
            provider.drain(-1, reason="Endpoint files changed. Finishing open sessions before exit.")
            return


def shut_down(provider: Provider, server: Server) -> int:
    provider.remove_draining_record()
    problems = provider.stop()
    for problem in problems:
        log(f"shutdown incomplete: {problem}")
    server.server_close()
    if provider.drain_server is not None:
        with contextlib.suppress(OSError):
            provider.drain_server.server_close()
    return 1 if problems else 0


def _signal_port_fd(port_fd: int | None, payload: bytes) -> None:
    if port_fd is None:
        return
    with contextlib.suppress(OSError):
        os.write(port_fd, payload)
    with contextlib.suppress(OSError):
        os.close(port_fd)


def _service_worker_argv(args: argparse.Namespace, port: int, port_fd: int) -> list[str]:
    argv = [
        sys.executable,
        "-B",
        str(Path(sys.argv[0]).resolve()),
        "serve",
        "--port",
        str(port),
        "--session-root",
        str(args.session_root),
        "--socket-root",
        str(args.socket_root),
        "--idle-timeout",
        str(args.idle_timeout),
        "--exit-idle",
        str(args.exit_idle),
        "--service",
        "--service-worker",
        "--port-fd",
        str(port_fd),
    ]
    if args.state_dir is not None:
        argv += ["--state-dir", str(args.state_dir)]
    if args.ready_file is not None:
        argv += ["--ready-file", str(args.ready_file)]
    if args.fixture is not None:
        argv += ["--fixture", str(args.fixture)]
    return argv


def _read_ready_port(ready_file: str | None, fallback: int) -> int:
    if not ready_file or fallback > 0:
        return fallback
    try:
        data = json.loads(Path(ready_file).read_text(encoding="utf-8"))
        port = data.get("port")
        if isinstance(port, int) and not isinstance(port, bool) and port > 0:
            return port
    except (OSError, ValueError):
        pass
    return fallback


def _run_service_supervisor(args: argparse.Namespace) -> int:
    """Keep one active --service-worker on the canonical port while draining workers finish open turns on
    private ports. When the active worker releases the canonical port, immediately start its replacement."""
    active_port = int(args.port)
    draining: list[subprocess.Popen[Any]] = []
    stopping = False
    hard_stop = False

    def reap_draining() -> None:
        draining[:] = [p for p in draining if p.poll() is None]

    def spawn_worker() -> tuple[subprocess.Popen[Any], int]:
        read_fd, write_fd = os.pipe()
        try:
            proc = subprocess.Popen(  # noqa: S603  # nosec B603
                _service_worker_argv(args, active_port, write_fd),
                pass_fds=(write_fd,),
            )
        except Exception:
            os.close(read_fd)
            os.close(write_fd)
            raise
        os.close(write_fd)
        return proc, read_fd

    active, read_fd = spawn_worker()

    def on_signal(signum: int, _frame: Any) -> None:
        nonlocal stopping, hard_stop
        if signum == signal.SIGTERM and not stopping:
            stopping = True
            for proc in [active, *draining]:
                if proc.poll() is None:
                    with contextlib.suppress(OSError):
                        proc.send_signal(signal.SIGTERM)
            return
        hard_stop = True
        stopping = True
        for proc in [active, *draining]:
            if proc.poll() is None:
                with contextlib.suppress(OSError):
                    proc.send_signal(signum)

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    exit_code = 0
    try:
        while True:
            reap_draining()
            ready, _, _ = select.select([read_fd], [], [], 0.2)
            if ready:
                data = os.read(read_fd, 64)
                os.close(read_fd)
                read_fd = -1
                if b"R" in data and not stopping:
                    active_port = _read_ready_port(args.ready_file, active_port)
                    draining.append(active)
                    active, read_fd = spawn_worker()
                    continue
                code = active.wait()
                if code == 0 and not stopping and b"D" in data:
                    active_port = _read_ready_port(args.ready_file, active_port)
                    active, read_fd = spawn_worker()
                    continue
                exit_code = code
                break
            if active.poll() is not None:
                exit_code = active.wait()
                if read_fd >= 0:
                    os.close(read_fd)
                    read_fd = -1
                break
    finally:
        if read_fd >= 0:
            with contextlib.suppress(OSError):
                os.close(read_fd)
        for proc in draining:
            if hard_stop and proc.poll() is None:
                with contextlib.suppress(OSError):
                    proc.terminate()
            with contextlib.suppress(OSError):
                proc.wait()
    return exit_code


# The macOS library with the access control list calls (acl_get_fd, acl_to_text, acl_free).
ACL_LIBRARY = "/usr/lib/libSystem.B.dylib"


def acl_refusal(fd: int) -> str | None:
    """On macOS, why the access control list of the open file `fd` lets another account in, or None. It is read from
    the descriptor, so a file swapped in at the name changes nothing. An allow entry for any user or group other than
    this account refuses; deny entries take nothing from the owner, so they pass. A list that cannot be read refuses
    too. No entry is removed. Other systems have no such list to read here."""
    if sys.platform != "darwin":
        return None
    unreadable = "its access control list could not be read"
    try:
        library = ctypes.CDLL(ACL_LIBRARY, use_errno=True)
        get_fd, to_text, free = library.acl_get_fd, library.acl_to_text, library.acl_free
    except (OSError, AttributeError) as exc:
        return f"{unreadable}: {bound_text(exc, 200)}"
    get_fd.restype, get_fd.argtypes = ctypes.c_void_p, [ctypes.c_int]
    to_text.restype, to_text.argtypes = ctypes.c_void_p, [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ssize_t)]
    free.restype, free.argtypes = ctypes.c_int, [ctypes.c_void_p]
    acl = get_fd(fd)
    if not acl:
        code = ctypes.get_errno()
        # ENOENT: the file has no access control list.
        return None if code == errno.ENOENT else f"{unreadable}: {os.strerror(code)}"
    try:
        size = ctypes.c_ssize_t()
        raw = to_text(acl, ctypes.byref(size))
        if not raw:
            return f"{unreadable}: {os.strerror(ctypes.get_errno())}"
        try:
            text = ctypes.string_at(raw, size.value).decode("utf-8", "replace")
        finally:
            free(raw)
    finally:
        free(acl)
    me = str(os.getuid())
    # After the "!#acl 1" header, each line is tag:uuid:name:id:kind[,flags]:permissions.
    for line in text.splitlines()[1:]:
        fields = line.split(":")
        kind = fields[4].split(",")[0] if len(fields) == 6 else ""
        if kind not in ("allow", "deny"):
            return f"{unreadable}: {bound_text(line, 200)}"
        tag, name, number, permissions = fields[0], fields[2], fields[3], fields[5]
        if kind == "allow" and not (tag == "user" and number == me):
            entry = bound_text(f"{tag}:{name} allow {permissions}", 200)
            return f"its access control list allows another account: {entry}"
    return None


# The file each endpoint process of this state folder appends its thread stacks to on SIGUSR1, kept open for its signal
# handler. faulthandler is not used: it reads other threads while they run, which can crash the endpoint on a busy
# computer.
STACK_DUMP: dict[str, Any] = {}
STACK_LIMIT = 100


def write_stacks(stream: Any, interrupted: Any) -> None:
    """Write each thread's Python stack, newest call first: at most STACK_LIMIT threads with STACK_LIMIT frames each.
    `interrupted` is the frame the signal handler interrupted, so the handler is not part of the stack."""
    current = threading.get_ident()
    lines: list[str] = []
    for ident, top in itertools.islice(sys._current_frames().items(), STACK_LIMIT):
        kind = "Current thread" if ident == current else "Thread"
        lines.append(f"{kind} 0x{ident:016x} (most recent call first):")
        frame = interrupted if ident == current else top
        for _ in range(STACK_LIMIT):
            if frame is None:
                break
            lines.append(f'  File "{frame.f_code.co_filename}", line {frame.f_lineno} in {frame.f_code.co_name}')
            frame = frame.f_back
        lines.append("")
    stream.write("\n".join(lines) + "\n")
    stream.flush()


def register_stack_dump(folder: Path) -> None:
    """Make SIGUSR1 write the Python stack of each thread (at most 100 threads, 100 frames each) to
    `stacks.log` in the state folder, and the process keeps running. The file is owner-only (0o600), a regular file of
    this account with one name and no access control entry that allows another account, each read from the open file,
    and never opened through a link, because the stacks are written without the log's scrubber. The log says whether
    dumps are on.
    The process's main thread writes them, so nothing is written while that thread is stuck. When the file cannot be
    used, the log says so and SIGUSR1 keeps its default action."""
    path = folder / "stacks.log"
    try:
        make_private_dir(folder)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise OSError(errno.EPERM, "not a regular file of this account")
            if info.st_nlink != 1:
                raise OSError(errno.EPERM, "the file has more than one name")
            refusal = acl_refusal(fd)
            if refusal:
                raise OSError(errno.EPERM, refusal)
            os.fchmod(fd, 0o600)
        except BaseException:
            os.close(fd)
            raise
    except OSError as exc:
        log(f"stack dumps on SIGUSR1 are off: {path}: {bound_text(exc, 300)}")
        return
    stream = os.fdopen(fd, "a", encoding="utf-8", errors="backslashreplace")

    def named(_signum: int, frame: Any) -> None:
        with contextlib.suppress(OSError, RuntimeError):
            write_stacks(stream, frame)
            log(f"wrote the Python stacks of up to 100 threads, 100 frames each, to {path}")

    signal.signal(signal.SIGUSR1, named)
    STACK_DUMP.update(file=stream, path=path)
    log(f"stack dumps on SIGUSR1 are on: {path}")


def serve(args: argparse.Namespace, connectors: list[Any]) -> int:
    fixture = args.fixture is not None
    if fixture:
        # Checked before anything is written, also by a service supervisor, so a refused fixture start writes nothing.
        load_fixture(args.fixture, connectors)
        if args.state_dir is None:
            raise SystemExit2("fixture refused: --state-dir is required with --fixture")
        for label, value in (
            ("--state-dir", args.state_dir),
            ("--session-root", args.session_root),
            ("--socket-root", args.socket_root),
            ("--ready-file", args.ready_file),
        ):
            reason = not_disposable(value) if value is not None else None
            if reason:
                raise SystemExit2(f"fixture refused: {label} {reason}")
    if args.service and not getattr(args, "service_worker", False):
        register_stack_dump(Path(args.state_dir) if args.state_dir else state_home())
        return _run_service_supervisor(args)
    NO_OVERAGE_TEXTS.update(load_no_overage_texts())
    if not fixture:
        for connector in connectors:
            connector.check_production()
    folder = Path(args.state_dir) if args.state_dir else state_home()
    make_private_dir(folder)
    ACTIVE["state_dir"] = folder
    register_stack_dump(folder)
    make_private_dir(Path(args.session_root))
    socket_root = Path(args.socket_root)
    if args.socket_root != SOCKET_ROOT:
        make_private_dir(socket_root)
    removed_sockets = sweep_orphan_socket_dirs(socket_root)
    if removed_sockets:
        noun = "folder" if removed_sockets == 1 else "folders"
        log(f"removed {removed_sockets} orphaned socket {noun} under {socket_root}")
    for connector in connectors:
        connector.on_startup(folder)
    open_files = allow_open_files()
    provider = Provider(
        folder,
        Path(args.session_root),
        args.idle_timeout,
        connectors,
        fixture,
        service=args.service,
        # The background service stays up when idle; an endpoint started on demand exits after --exit-idle.
        exit_idle=0.0 if args.service else args.exit_idle,
        socket_root=socket_root if args.socket_root != SOCKET_ROOT else None,
    )
    try:
        server = bind_server(HOST, args.port)
    except OSError as exc:
        raise SystemExit2(
            f"could not listen on port {args.port} ({exc.strerror}), so this endpoint did not start"
        ) from exc
    port = server.server_address[1]
    server.provider = provider  # type: ignore[attr-defined]
    provider.canonical_server = server
    provider.canonical_port = port
    provider.port_fd = getattr(args, "port_fd", None)
    threading.Thread(target=provider.reap_forever, daemon=True).start()
    if fixture:
        threading.Thread(target=watch_parent, args=(provider, server), daemon=True).start()
    threading.Thread(target=exit_when_idle, args=(provider, server, provider.exit_idle), daemon=True).start()
    if args.service:
        threading.Thread(target=watch_code, args=(provider,), daemon=True).start()
        threading.Thread(target=refresh_usage_forever, args=(provider,), daemon=True).start()

    term_received = False

    def stop(signum: int, _frame: Any) -> None:
        nonlocal term_received
        if signum == signal.SIGTERM and not term_received:
            term_received = True
            threading.Thread(
                target=provider.drain,
                args=(-1,),
                kwargs={"reason": "Endpoint stopping. Finishing open sessions before exit.", "release_port": False},
                daemon=True,
            ).start()
        else:
            provider.drain_done.set()
            threading.Thread(target=server.shutdown, daemon=True).start()
            if provider.drain_server is not None:
                threading.Thread(target=provider.drain_server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    if args.ready_file:
        ready = Path(args.ready_file)
        temporary = ready.with_name(ready.name + ".tmp")
        temporary.write_text(json.dumps({"port": port, "pid": os.getpid()}))
        os.replace(temporary, ready)
    log(
        f"listening on {HOST}:{port} ({'fixture' if fixture else 'subscription'}),"
        f" providers {[c.provider_id for c in connectors]},"
        f" idle timeout {provider.idle_timeout} s, open files {open_files}, scheduling priority {scheduling_priority()}"
    )
    status = 0
    fixture_path = Path(args.fixture) if fixture else None
    try:
        server.serve_forever()
        # Close the canonical listening socket immediately so a replacement can bind right away.
        server.server_close()
        if provider.drain_server is not None:
            _signal_port_fd(provider.port_fd, b"R\n")
            provider.port_fd = None
            provider.drain_done.wait()
            provider.remove_draining_record()
            provider.drain_server.shutdown()
            provider.drain_server.server_close()
    finally:
        status = shut_down(provider, server)
        if provider.port_fd is not None:
            _signal_port_fd(
                provider.port_fd,
                b"D\n" if (provider.draining.is_set() and not term_received and not provider.explicit_stop) else b"",
            )
            provider.port_fd = None
    # After the port is closed, so the endpoint it starts can listen there.
    if provider.drain_server is None:
        provider.hand_over(port, fixture_path)
    return status


def main(argv: list[str], connectors: list[Any], prog: str = "endpoint.py") -> int:
    parser = argparse.ArgumentParser(prog=prog)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("serve", help="run the endpoint")
    run.add_argument("--port", type=int, default=DEFAULT_PORT)
    run.add_argument("--state-dir")
    run.add_argument("--session-root", default=DEFAULT_SESSION_ROOT)
    run.add_argument("--socket-root", default=SOCKET_ROOT)
    run.add_argument("--idle-timeout", type=float, default=DEFAULT_IDLE_TIMEOUT_SECONDS)
    run.add_argument("--ready-file")
    run.add_argument("--fixture")
    run.add_argument("--exit-idle", type=float, default=0.0)
    run.add_argument("--service", action="store_true", help="stay up when idle and drain when the package changes")
    run.add_argument("--service-worker", action="store_true", help=argparse.SUPPRESS)
    run.add_argument("--port-fd", type=int, default=None, help=argparse.SUPPRESS)
    models = commands.add_parser("models", help="print the models this bridge offers, as JSON")
    models.add_argument("--refresh", action="store_true", help="ask the CLI now and save its list")
    usage = commands.add_parser("usage", help="print the subscription's usage, as JSON (no model call)")
    usage.add_argument("--write", action="store_true", help="also write usage files when the sandbox folder exists")
    commands.add_parser("setting-paths", help="print where the CLI's own settings file is, as JSON")
    args = parser.parse_args(argv)
    try:
        if args.command == "models":
            return print_models(connectors, refresh=args.refresh)
        if args.command == "usage":
            if not args.write:
                return print_usage(connectors)
            if os.environ.get("PI_DELEGATED_RUN") == "1":
                command_line("A delegated run writes no usage files.")
                return 0
            try:
                with usage_lock(state_dir() / "usage.lock"):
                    return print_usage(connectors, write=True)
            except OSError:
                raise SystemExit2(
                    "Usage files could not be written. Check the state and sandbox usage folders."
                ) from None
        if args.command == "setting-paths":
            return print_setting_paths(connectors)
        return serve(args, connectors)
    except SystemExit2 as exc:
        command_line(str(exc))
        return 2


MODELS_SCHEMA = f"{SCHEMA_PREFIX}.models.v1"
USAGE_SCHEMA = f"{SCHEMA_PREFIX}.usage.v1"


def print_models(connectors: list[Connector], *, refresh: bool) -> int:
    """The models each connector offers: asked from its CLI with `refresh` (and saved), else the saved
    list, else the connector's seed list. A failed refresh prints the saved or seed list and exits 3."""
    status = 0
    for connector in connectors:
        source = "saved"
        models: list[dict[str, Any]] | None = None
        if refresh:
            try:
                models = connector.fetch_models()
                source = "cli"
                write_catalog(connector.provider_id, {"models": models, "observedAt": int(time.time() * 1000)})
            except ProviderError as exc:
                command_line(f"the model list was not refreshed: {exc}")
                status = 3
            except OSError as exc:
                command_line(f"the model list was not saved: {exc}")
                status = 3
        if models is None:
            saved = read_catalog(connector.provider_id)
            models = saved["models"] if saved else None
        if models is None:
            source, models = "seed", connector.seed_models()
        record = {"schema": MODELS_SCHEMA, "provider": connector.provider_id, "source": source, "models": models}
        command_record(record)
    return status


def print_setting_paths(connectors: list[Connector]) -> int:
    """The paths of the CLI's own settings file and the files it inherits from (Connector.setting_paths), as one JSON
    record, never scrubbed (command_paths); exit 2 when this package names no such setting."""
    for connector in connectors:
        paths = connector.setting_paths()
        if paths is not None:
            command_paths({"file": str(paths["file"]), "inherit": [str(path) for path in paths["inherit"]]})
            return 0
    command_line("this package names no setting of its CLI's own settings file")
    return 2


USAGE_CLOCK_SKEW_MS = 5000


def _lock_identity(stamp: os.stat_result) -> tuple[int, int, int, int]:
    """What says a lock file is still the one that was read: the same file, unchanged. The access time is left out,
    because reading the file can move it (APFS, and relatime on Linux), and a lock read for the first time would
    otherwise never count as the one just judged stale."""
    return (stamp.st_dev, stamp.st_ino, stamp.st_mtime_ns, stamp.st_size)


def _acquire_usage_lock(path: Path, *, blocking: bool) -> str | None:
    """Take `path` exclusively, clearing stale locks. With `blocking=False`, return None when a live holder has it."""
    make_private_dir(path.parent)
    pid = os.getpid()
    start = int(process_start(pid) or time.time())
    token = secrets.token_hex(8)
    while True:
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            break
        except FileExistsError:
            try:
                stamp = path.stat()
                held = read_object(path)
                owner = held.get("pid")
                if isinstance(owner, int) and not isinstance(owner, bool) and owner > 0:
                    recorded = held.get("start")
                    # A start that is not a finite number, such as a bool, NaN or infinity, names no process: stale.
                    if (
                        isinstance(recorded, (int, float))
                        and not isinstance(recorded, bool)
                        and math.isfinite(recorded)
                    ):
                        stale = not owner_alive((owner, int(recorded)))
                    else:
                        stale = True
                else:
                    stale = time.time() - stamp.st_mtime > 2
                # Linux can give a lock made right after another was removed the same inode and time, so what the lock
                # says is compared too. Each holder writes its own token.
                if stale and _lock_identity(path.stat()) == _lock_identity(stamp) and read_object(path) == held:
                    path.unlink()
                    continue
            except FileNotFoundError:
                continue
            if not blocking:
                return None
            time.sleep(0.15)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump({"pid": pid, "start": start, "at": int(time.time() * 1000), "token": token}, stream)
    return token


def _release_usage_lock(path: Path, token: str) -> None:
    if read_object(path).get("token") == token:
        path.unlink(missing_ok=True)


@contextlib.contextmanager
def usage_lock(path: Path) -> Iterator[None]:
    """Share the extension's exclusive lock and leave a live reader's lock alone."""
    token = _acquire_usage_lock(path, blocking=True)
    if token is None:
        raise RuntimeError("usage lock was not acquired")
    try:
        yield
    finally:
        _release_usage_lock(path, token)


@contextlib.contextmanager
def try_usage_lock(path: Path) -> Iterator[bool]:
    """Non-blocking variant of `usage_lock` for background service refreshes."""
    token = _acquire_usage_lock(path, blocking=False)
    if token is None:
        yield False
        return
    try:
        yield True
    finally:
        _release_usage_lock(path, token)


def usage_lock_holder(path: Path) -> str:
    """Who holds the usage lock at `path`, for the log: its pid, when it started and the name of its executable, as the
    lock file and ps report them when called, never its arguments. The holder is called gone only when the process
    table confirms it; the holder may have released the lock since the refresh found it held."""
    held = read_object(path)
    pid = held.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return "usage.lock was held, and its holder could not be read"
    recorded = held.get("start")
    started = "at an unknown time"
    if isinstance(recorded, (int, float)) and not isinstance(recorded, bool) and math.isfinite(recorded):
        started = datetime.fromtimestamp(int(recorded), timezone.utc).isoformat()
    executable = os.path.basename(" ".join(ps_fields(pid, "comm=") or []))
    if executable:
        return f"usage.lock is held by pid {pid}, started {started}, executable {bound_text(executable, 100)}"
    known, row = process_table.try_inspect_process(pid)
    if known and (row is None or row.state.startswith("Z")):
        return f"usage.lock was held by pid {pid}, started {started}, which has since exited"
    return f"usage.lock is held by pid {pid}, started {started}; its executable could not be read"


def usage_cache_remaining(state: Path, provider_id: str, interval_seconds: float, now_ms: float | None = None) -> float:
    """Seconds left before `usage.json` needs another refresh for `provider_id`, or 0.0 when due."""
    cached = read_object(state / "usage.json")
    if cached.get("provider") != provider_id or cached.get("status") != "available":
        return 0.0
    # A recent probe can confirm much older figures, so only the time of the check counts. A cache without it is due.
    checked = cached.get("checkedAt")
    if not isinstance(checked, (int, float)) or isinstance(checked, bool) or not math.isfinite(checked):
        return 0.0
    age_ms = (time.time() * 1000.0 if now_ms is None else now_ms) - float(checked)
    limit_ms = interval_seconds * 1000.0
    if -USAGE_CLOCK_SKEW_MS < age_ms < limit_ms:
        return (limit_ms - age_ms) / 1000.0
    return 0.0


def save_usage_cache(state: Path, record: dict[str, Any]) -> bool:
    """Atomically write `usage.json` (0o600), keeping the last available reading when a new one fails. Returns whether
    it wrote the file."""
    path = state / "usage.json"
    if record.get("status") != "available":
        existing = read_object(path)
        if existing.get("provider") == record.get("provider") and existing.get("status") == "available":
            return False
    make_private_dir(state)
    fd, tmp = tempfile.mkstemp(prefix=".usage.", dir=str(state))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({**record, "checkedAt": int(time.time() * 1000)}, handle)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return True


def collect_usage_record(connector: Connector) -> dict[str, Any]:
    """Read one connector's usage and attach its schema, pool metadata and timestamp."""
    try:
        usage = connector.usage()
        record: dict[str, Any] = {"status": "available", **usage}
        add_pool_fields(record, f"{PACKAGE}.json")
        specs = read_model_specs(connector.provider_id)
        # Specs are saved when Pi registers models; a model the saved list has since dropped is left out.
        catalog = read_catalog(connector.provider_id)
        offered = {entry.get("id") for entry in catalog["models"] if isinstance(entry, dict)} if catalog else None
        if specs is not None and offered is not None:
            specs = [spec for spec in specs if spec["id"] in offered] or None
        if specs is not None:
            add_model_specs(record, specs)
    except ProviderError as exc:
        record = {"status": "unavailable", "reason": bound_text(exc, 300), "rows": []}
        if exc.kind == "authentication_error":
            # The connector says the CLI's sign-in failed, which setup may put down to a locked Keychain. A usage
            # command that failed for another reason, such as malformed output, carries no such mark.
            record["signIn"] = "failed"
        if isinstance(exc.login_ended, str) and exc.login_ended:
            record["loginEnded"] = exc.login_ended
    record.update(schema=USAGE_SCHEMA, provider=connector.provider_id)
    # A successful probe can confirm a plan without measuring a new allowance.
    record.setdefault("observedAt", int(time.time() * 1000))
    return record


def usage_dir_disposable(folder: Path) -> bool:
    """Whether a sandbox usage path is safe for fixture-mode writes."""
    return not_disposable(folder) is None


def publish_usage_files(usage: dict[str, Any], provider: str, label: str, *, fixture_mode: bool = False) -> list[Path]:
    """Write shared sandbox usage files when present, refusing non-disposable paths in fixture mode
    and isolating filesystem errors so background refresh and turn updates keep working."""
    allowed = usage_dir_disposable if fixture_mode else None
    try:
        return write_usage_files(usage, provider, label, allowed_dir=allowed)
    except OSError as exc:
        log(f"sandbox usage file write skipped: {bound_text(exc, 300)}")
        return []


def refresh_usage_once(
    connectors: list[Connector], state: Path, *, interval_seconds: float, fixture_mode: bool = False
) -> bool:
    """Refresh stale usage once under `usage.lock`, updating `usage.json` and the sandbox usage files. Logs each
    connector's outcome, or who holds the lock when it is held."""
    probed = False
    with try_usage_lock(state / "usage.lock") as locked:
        if not locked:
            log(f"usage refresh skipped: {usage_lock_holder(state / 'usage.lock')}")
            return False
        for connector in connectors:
            remaining = usage_cache_remaining(state, connector.provider_id, interval_seconds)
            if remaining > 0:
                log(
                    f"usage refresh for {connector.provider_id}:"
                    f" skipped, usage.json is fresh for {remaining:.1f} more s"
                )
                continue
            record = scrub_receipt(collect_usage_record(connector))
            written = save_usage_cache(state, record)
            if record.get("status") == "available":
                log(f"usage refresh for {connector.provider_id}: wrote an available reading")
            else:
                kept = "wrote it" if written else "kept the last available reading"
                log(
                    f"usage refresh for {connector.provider_id}: the reading was unavailable"
                    f" ({bound_text(record.get('reason'), 300)}); {kept}"
                )
            is_fixture = fixture_mode or getattr(connector, "fixture_mode", False)
            publish_usage_files(
                record,
                connector.provider_id,
                CONFIG.get("label") or connector.provider_id,
                fixture_mode=is_fixture,
            )
            probed = True
    return probed


def refresh_usage_forever(provider: Provider) -> None:
    """Keep `usage.json` and the sandbox usage files fresh while the background service runs."""
    if provider.keychain_locked or os.environ.get("PI_DELEGATED_RUN") == "1":
        return
    interval = usage_refresh_seconds(f"{PACKAGE}.json", ENV_PREFIX)
    wait = interval if interval > 0 else float(CODE_CHECK_SECONDS)
    while not provider.stopping.wait(wait) and not provider.draining.is_set():
        if provider.draining.is_set() or provider.keychain_locked or os.environ.get("PI_DELEGATED_RUN") == "1":
            return
        interval = usage_refresh_seconds(f"{PACKAGE}.json", ENV_PREFIX)
        if interval <= 0:
            wait = float(CODE_CHECK_SECONDS)
            continue
        remaining = min(
            (usage_cache_remaining(provider.state_dir, c.provider_id, interval) for c in provider.connectors),
            default=0.0,
        )
        if remaining > 0:
            log(f"usage refresh skipped: usage.json is fresh for {remaining:.1f} more s")
            wait = max(0.05, remaining)
            continue
        try:
            refresh_usage_once(
                provider.connectors,
                provider.state_dir,
                interval_seconds=interval,
                fixture_mode=provider.fixture_mode,
            )
        except Exception as exc:
            log(f"usage refresh failed: {type(exc).__name__}: {bound_text(exc, 300)}")
        wait = interval


def print_usage(connectors: list[Connector], *, write: bool = False) -> int:
    """Each connector's subscription usage, read through its CLI's own sign-in without a model call."""
    for connector in connectors:
        record = collect_usage_record(connector)
        command_record(record)
        if write:
            allowed = usage_dir_disposable if getattr(connector, "fixture_mode", False) else None
            write_usage_files(
                scrub_receipt(record),
                connector.provider_id,
                CONFIG.get("label") or connector.provider_id,
                allowed_dir=allowed,
            )
    return 0
