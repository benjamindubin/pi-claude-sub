#!/usr/bin/python3
"""The Claude connector: Pi provider `claude-sub`, through Claude Code and the Agent SDK.

Pi selects `claude-sub/<id>`, such as `claude-opus-5-5`. Each Pi conversation runs one native
Claude Code session, driven through Anthropic's Agent SDK (TypeScript, `query` with streaming
input) by a thin Node worker, `claude_sdk_worker.mjs`, which this connector starts and ends:
  * later Pi user turns go to the same native session (rule 2 of the core's session rule), so a
    long conversation is not replayed as text on every turn; a steering message that Pi delivers
    with the tool results is queued on the same session;
  * the native is the installed `claude`, passed to the SDK as `pathToClaudeCodeExecutable`; the
    SDK's own bundled binary is never used (the package installs the SDK without its optional
    binary package), and the worker refuses to start without that path;
  * the native signs in with Claude Code's own login. HOME, USER and Claude Code's config folder
    stay the user's own, because a different config folder is a different login; the bridge
    holds no token. Isolation comes from the SDK's options: no built-in tools, no setting
    sources, strict MCP config, permission mode `dontAsk`, no slash commands, and a replaced
    environment that turns off CLAUDE.md files and auto memory. Session persistence stays off
    by default (`persistSession: false`), and turns on only for bound conversations outside a
    delegated run when `resumeSessions` is `true` in `pi-claude-sub.json` (never for delegated
    runs or one-shot requests), with an explicit UUID `sessionId` or `resume` + `resumeSessionAt`,
    digest-only notes in `state_dir/resumes/`, and per-session `flock` leases (`claude_resume.py`);
  * billing safety: the environment carries no API key, auth token or base URL, and the worker
    sends no user message until Claude Code's init and account info show the subscription
    sign-in (`apiKeySource` none, a subscription type, first-party, no token source); anything
    else stops the session with a clear error before any model request;
  * Pi's system prompt replaces Claude Code's;
  * one stdio MCP server (provider_mcp.py) offers exactly the tools the request names, with their
    schemas, and `allowedTools` names exactly those;
  * a request that does not extend what the session holds starts a fresh session seeded by Pi's
    actual history; when `resumeSessions` is `true` and a saved resume note matches every
    identity, control, and prefix-digest check (with an uncontested session lease), a new
    process resumes that saved Claude session at its last finished answer (`resumeSessionAt`)
    instead of replaying earlier turns;
  * Pi's effort (`output_config.effort`) becomes the SDK's `effort`;
  * `DISABLE_AUTO_COMPACT=1` turns off Claude Code's automatic compaction, so Pi compacts. A
    `compact_boundary` event still ends the turn as an error to Pi and ends the session, because
    Claude's history would no longer match Pi's.

Processes. The endpoint owns the worker (a group leader of its own); the worker owns the native
(also a group leader, which the SDK is made to start through the worker's own spawn so its pid is
known). A session ends the worker on `close`, then the native's group if it is still alive.

Failures. A worker `error` event, an error `result` and a worker that exits are errors to Pi that
end the session, with a bounded, secret-free reason in the receipt. The endpoint never retries a
failed turn once output has started or on billing, auth, usage-limit, thinking-required, or
cancel errors; only a resume attempt that fails before any output reaches Pi falls back to a
fresh session in the same response. Pi may retry a request when the error reads as transient,
such as an HTTP 429; a used-up allowance reads "quota exceeded", which Pi does not retry.

The fixture marker `.claude-provider-fixture` names a Claude Code executable and a loopback
Messages API with a fixture key; the account checks are skipped for it.
"""

from __future__ import annotations

# subprocess runs the Node worker and `claude --version`, each with a list of arguments and no shell.
import contextlib
import fcntl
import json
import math
import os
import pwd
import queue
import re
import signal
import stat
import struct
import subprocess  # nosec B404
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from itertools import islice
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
for _folder in (HERE, HERE / "core"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

import claude_resume  # noqa: E402
import process_table  # noqa: E402
import provider_core  # noqa: E402
from provider_core import (  # noqa: E402
    Connector,
    ProviderError,
    Session,
    SystemExit2,
    kill_group,
    log,
    merged_usage,
    system_text,
)
from usage_files import account_id, agent_folder, read_object  # noqa: E402

__all__ = ["ClaudeConnector"]

PROVIDER_ID = provider_core.PROVIDER_ID
RECEIPT_SCHEMA = f"{provider_core.SCHEMA_PREFIX}.receipt.v1"
MCP_SERVER = "pi"
MCP_PREFIX = "mcp__pi__"
# Claude Code saves a tool result over 50,000 characters to a file and gives the model a short preview, unless the
# tool declares another limit. Pi shortens the output of its own tools to 51,200 bytes, so 50,000 would cut that a
# second time. A larger result still goes to a file.
MAX_RESULT_CHARS = 60_000
TOOL_USE_ID_KEY = "claudecode/toolUseId"
FIXTURE_MARKER = ".claude-provider-fixture"
PROJECT_MARKER = ".pi-claude-sub-tool-project-v1"
PROJECT_FD_ENV = "PI_BRIDGE_CLAUDE_PROJECT_FD"
PROJECT_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
# Claude Code resolves these aliases to the newest model of each line.
ALIASES = ("fable", "opus", "sonnet", "haiku")
# Where the worker's Node is looked for when PATH has none, as in a job with a minimal PATH.
NODE_CANDIDATES = ("/opt/homebrew/bin/node", "/usr/local/bin/node")
WORKER = HERE / "claude_sdk_worker.mjs"
# Where Node finds the SDK: in this package's own node_modules (a clone) or in one above it (an install from npm).
SDK_PLACES = [folder / "node_modules/@anthropic-ai/claude-agent-sdk" for folder in HERE.parents]
# The model name the SDK's synthetic API-error messages carry; never a served model.
SYNTHETIC_MODEL = "<synthetic>"
# Assistant-message errors that mean the credential or the account, not the request.
AUTH_ERRORS = (
    "authentication_failed",
    "oauth_org_not_allowed",
    "account_on_hold",
    "verification_required",
)
# How long a steering message waits for Claude Code to say it is queued, before the held calls
# are answered. Claude Code answers a message that carries a uuid with a `command_lifecycle`
# frame (state `queued`, then `started`), so the answer to the calls cannot overtake it. A
# message with no such frame in time, or with any other first state (`cancelled`), was not
# delivered: the request fails and the session ends before the calls are answered. A confirmation normally arrives
# well under a second but can take many seconds on a busy computer, so the wait is long.
STEER_ACK_SECONDS = 30.0
STEER_TAKEN = ("queued", "started", "completed")
# How long Claude Code may take to start the bridge's MCP server and list its tools before the first message.
MCP_START_SECONDS = 60.0
# The worker ends itself after `close`; the native it started gets its own wait after that.
WORKER_STOP_SECONDS = 4.0
NATIVE_STOP_SECONDS = 1.5
# Receipt text is bounded: a failure reason is a short, scrubbed sentence, never raw stderr.
REASON_CHARS = 300
# Claude Code's error text for Pi: bounded, but long enough that the endpoint log keeps the cause's detail.
ERROR_TEXT_CHARS = 4000
SECRET_KEYS = re.compile(r"TOKEN|KEY|SECRET|PASSWORD", re.IGNORECASE)


# A missing program does not pass by retrying. 424 (failed dependency) is a status neither Pi nor its Anthropic
# client retries, so the error shows at once instead of after Pi's backoff.
MISSING = 424

# ── Finding Claude Code ─────────────────────────────────────────────────────────────────────

CLAUDE_ENV = f"{provider_core.ENV_PREFIX}_CLAUDE"
VERSION_SECONDS = 15.0


def find_claude() -> Path:
    """The installed Claude Code: `<ENV_PREFIX>_CLAUDE`, else `claude` on PATH, then `~/.local/bin/claude`. A
    configured path that is not an absolute executable file, including an empty one, is an error, never a reason to run
    another Claude Code found on PATH. The SDK's bundled binary is never one of them."""
    configured = os.environ.get(CLAUDE_ENV)
    # Only an absent variable means "find it on PATH"; a set one, even empty, must name the executable.
    if configured is not None:
        if os.path.isabs(configured) and os.path.isfile(configured) and os.access(configured, os.X_OK):
            return Path(configured)
        raise ProviderError(
            MISSING,
            "api_error",
            f"{CLAUDE_ENV} names {configured}, which is not an absolute path to an executable file; correct it, or"
            " unset it to use the claude on PATH",
        )
    home = Path.home()
    candidates = [provider_core.program_on_path("claude"), str(home / ".local/bin/claude")]
    for candidate in candidates:
        if candidate and os.path.isabs(candidate) and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return Path(candidate)
    raise ProviderError(
        MISSING,
        "api_error",
        f"Claude Code was not found; install it, or set {CLAUDE_ENV} to its absolute path",
    )


# Claude Code's version by executable and the file's identity, so each request that may reuse a session does not
# start `claude --version` again; an update (a new file, size or time) is asked again.
_VERSIONS: dict[tuple[str, int, int, int], str | None] = {}


def claude_version(exe: Path) -> str | None:
    try:
        found = os.stat(exe)
        key = (os.path.realpath(exe), found.st_ino, found.st_size, found.st_mtime_ns)
    except OSError:
        key = None
    if key is not None and key in _VERSIONS:
        return _VERSIONS[key]
    version = _ask_version(exe)
    if key is not None and version is not None:
        _VERSIONS[key] = version
    return version


def _ask_version(exe: Path) -> str | None:
    try:
        # The checked absolute Claude Code executable, with a fixed argument and no shell.
        out = subprocess.run(  # noqa: S603  # nosec B603
            [str(exe), "--version"],
            capture_output=True,
            text=True,
            timeout=VERSION_SECONDS,
            check=False,
            env={"HOME": str(Path(pwd.getpwuid(os.getuid()).pw_dir)), "PATH": "/usr/bin:/bin"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"\d+\.\d+\.\d+", out.stdout or "")
    return match.group(0) if match else None


# Families whose releases from this (major, minor) onward refuse `thinking: {type: "disabled"}` at every effort
# level (Claude API: 400). Claude Code turns a disabled request into adaptive thinking for them, so the connector
# asks for adaptive itself and records that, instead of a value the native does not send. Matched by parsed family
# and version (ignoring any `-YYYYMMDD` date), so newer releases need no edit here.
NO_DISABLED_THINKING_FROM: dict[str, tuple[int, int]] = {
    "opus": (5, 5),
    "sonnet": (5, 5),
    "fable": (5, 0),
    "mythos": (5, 0),
}


def refuses_disabled_thinking(model_id: str) -> bool:
    """Whether this model id's family and version refuse `thinking: {type: "disabled"}`."""
    found = FAMILY_ID.fullmatch(model_id)
    if not found:
        return False
    minimum = NO_DISABLED_THINKING_FROM.get(found.group(1))
    if minimum is None:
        return False
    version = (int(found.group(2)), int(found.group(3)) if found.group(3) else 0)
    return version >= minimum


# Claude Code's model list says nothing about turning thinking off. A model that refused it once is remembered here
# (in the state folder), so a release no rule above covers needs one refusal, not a code change.
THINKING_REQUIRED_FILE = "thinking-required.json"
THINKING_REFUSAL = re.compile(
    r"thinking.{0,80}(?:disabled|disable|turn(?:ed)? off).{0,80}(?:not supported|cannot|must|required|invalid)"
    r"|thinking.{0,40}(?:must|is required)",
    re.IGNORECASE,
)


def thinking_required() -> set[str]:
    """The models that refused thinking off, as remembered in the state folder."""
    try:
        value = json.loads((provider_core.state_dir() / THINKING_REQUIRED_FILE).read_text("utf-8"))
    except (OSError, ValueError):
        return set()
    return {m for m in value.get("models", []) if isinstance(m, str)} if isinstance(value, dict) else set()


# The endpoint serves every Pi window from threads; one lock keeps each read, merge and replace whole.
THINKING_REQUIRED_LOCK = threading.Lock()


def remember_thinking_required(model_id: str) -> bool:
    """Add one model to the remembered set; return whether it was saved."""
    folder = provider_core.state_dir()
    with THINKING_REQUIRED_LOCK:
        models = sorted(thinking_required() | {model_id})
        temporary = None
        try:
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            handle, name = tempfile.mkstemp(prefix=f".{THINKING_REQUIRED_FILE}.", dir=folder)
            temporary = Path(name)
            with os.fdopen(handle, "w", encoding="utf-8") as out:
                out.write(json.dumps({"models": models}) + "\n")
            os.replace(temporary, folder / THINKING_REQUIRED_FILE)
            return True
        except OSError as exc:
            log(f"could not remember that {model_id} needs thinking: {exc}")
            if temporary is not None:
                with contextlib.suppress(OSError):
                    temporary.unlink()
            return False


def effective_thinking(thinking: dict[str, Any], model_id: Any) -> dict[str, Any]:
    """The thinking value the native actually sends for this model: a disabled request is adaptive on a model that
    cannot disable thinking (remembered from its refusal, else by family); every other value passes unchanged."""
    if thinking.get("type") == "disabled" and isinstance(model_id, str):
        base = re.sub(r"-\d{8}$", "", model_id)
        if model_id in thinking_required() or base in thinking_required() or refuses_disabled_thinking(model_id):
            return {"type": "adaptive"}
    return thinking


def accepts_model(model_id: Any) -> bool:
    """A Claude Code model id Pi lists (`claude-opus-5-5`), or an alias from an older entry."""
    return isinstance(model_id, str) and (model_id in ALIASES or bool(FAMILY_ID.fullmatch(model_id)))


def resolve_model(model_id: Any) -> dict[str, Any]:
    """The selector for a Pi model id: Claude Code is asked for exactly that id."""
    if not accepts_model(model_id):
        raise ProviderError(
            400,
            "invalid_request_error",
            f"{PROVIDER_ID} {provider_core.MODEL_REJECTED_TEXT} {model_id}; the provider reads the model list again."
            " Choose a model in /model.",
        )
    return {"selector": model_id, "identity": None}


def expected_identity(selector: str, exe: Any) -> dict[str, Any]:
    """A full model id: the served model must be that id or that id with a date. An alias is
    resolved by Claude Code itself; the init event names the model it chose."""
    if selector in ALIASES:
        return {"match": "alias", "value": selector}
    return {"match": "id-or-dated", "value": selector}


def identity_matches(served: Any, identity: Any) -> bool:
    """The served model is the requested id, or that id with a release date (-YYYYMMDD)."""
    if identity.get("match") == "alias":
        return isinstance(served, str) and f"-{identity.get('value')}-" in f"-{served}-"
    value = str(identity.get("value"))
    return isinstance(served, str) and bool(re.fullmatch(re.escape(value) + r"(-\d{8})?", served))


def account_identifiers(path: Path) -> tuple[str, ...]:
    """Read only Claude Code's OAuth account and organization UUIDs, in that order."""
    try:
        account = json.loads(path.read_text(encoding="utf-8")).get("oauthAccount")
    except (OSError, ValueError, AttributeError):
        return ()
    if not isinstance(account, dict):
        return ()
    uuid_pattern = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
    member, organization = account.get("accountUuid"), account.get("organizationUuid")
    if not isinstance(member, str) or not re.fullmatch(uuid_pattern, member):
        return ()
    if isinstance(organization, str) and re.fullmatch(uuid_pattern, organization):
        return (member, organization)
    return (member,)


KEYCHAIN_SERVICE = "Claude Code-credentials"
LOGIN_ENDED_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")


def _format_expiry_utc(value: Any) -> str | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0:
        try:
            millis = int(value) if value >= 1e11 else int(value * 1000)
            when = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=millis)
            return when.strftime("%Y-%m-%dT%H:%M:%SZ")
        except (ValueError, OverflowError):
            return None
    if isinstance(value, str):
        parsed = reset_instant(value)
        if parsed is not None:
            return parsed[0].strftime("%Y-%m-%dT%H:%M:%SZ")
    return None


def read_sign_in_metadata(*, fixture_mode: bool = False) -> dict[str, Any]:
    """Read non-secret sign-in metadata (refresh-token expiry and loginEnded reason) from the macOS Keychain.
    Never returns, logs, or retains any token value."""
    configured = os.environ.get(f"{provider_core.ENV_PREFIX}_SECURITY")
    if (fixture_mode or sys.platform != "darwin") and not configured:
        return {}
    program = provider_core.security_program()
    if program is None:
        return {}
    try:
        # The checked security executable, with fixed arguments and no shell.
        out = subprocess.run(  # noqa: S603  # nosec B603
            [str(program), "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
            capture_output=True,
            text=True,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if out.returncode != 0 or not out.stdout:
        return {}
    try:
        data = json.loads(out.stdout)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    oauth = data.get("claudeAiOauth")
    oauth_dict = oauth if isinstance(oauth, dict) else {}
    result: dict[str, Any] = {}
    expires = _format_expiry_utc(oauth_dict.get("refreshTokenExpiresAt"))
    if expires is not None:
        result["signInExpiresAt"] = expires
    ended_raw = oauth_dict.get("loginEnded") if oauth_dict.get("loginEnded") is not None else data.get("loginEnded")
    if isinstance(ended_raw, str):
        ended = ended_raw.strip()
        if LOGIN_ENDED_RE.fullmatch(ended):
            result["loginEnded"] = ended
    return result


def login_ended_message(meta: dict[str, Any], command: bool) -> str:
    """Say that the sign-in has ended, why, and when if known. With `command`, also how to sign in again. It names no
    account, because an e-mail address never passes the scrubber."""
    expires = meta.get("signInExpiresAt")
    date = expires.split("T", 1)[0] if isinstance(expires, str) and "T" in expires else ""
    key = "loginEnded" + ("Expired" if date else "") + ("SignIn" if command else "")
    return provider_core.message(key).format(reason=meta["loginEnded"], date=date)


def production_launch() -> dict[str, Any]:
    """Claude Code's own sign-in: the bridge passes no credential. The worker checks the
    account before it sends any message."""
    exe = find_claude()
    return {"exe": exe, "env": {}, "auth": "claude-code-login", "version": claude_version(exe)}


def load_fixture(folder: Path) -> dict[str, Any] | None:
    """The test seam's settings; anything but a loopback API and an absolute executable is
    refused. None when the folder has no Claude marker."""
    value = provider_core.read_marker(folder, FIXTURE_MARKER)
    if value is None:
        return None
    if set(value) != {"claude", "base_url", "api_key"}:
        raise SystemExit2("fixture refused: the marker needs claude, base_url, api_key")
    url = urlparse(str(value["base_url"]))
    if url.scheme != "http" or url.hostname not in ("127.0.0.1", "localhost"):
        raise SystemExit2("fixture refused: base_url is not a loopback http URL")
    claude = Path(str(value["claude"]))
    if not claude.is_absolute() or not claude.is_file():
        raise SystemExit2("fixture refused: claude is not an absolute executable path")
    if not isinstance(value["api_key"], str) or not value["api_key"]:
        raise SystemExit2("fixture refused: api_key is empty")
    return {
        "exe": claude,
        "env": {
            "ANTHROPIC_API_KEY": value["api_key"],
            "ANTHROPIC_BASE_URL": value["base_url"],
        },
        "auth": "fixture-loopback-api-key",
        "fixture_home": folder.resolve() / "claude-home",
    }


def system_certificates() -> bool:
    """Whether Claude Code also trusts the certificates of the system, its own default. `systemCertificates` set to
    false in the settings file turns that off. Then it does not search the Keychain at its start, where macOS
    can leave it waiting for good. Read at each start, so a change needs no restart."""
    return read_object(agent_folder() / f"{provider_core.PACKAGE}.json").get("systemCertificates") is not False


def resume_sessions_enabled() -> bool:
    """Whether the bridge lets Claude Code save conversations and resumes them in a new process. Off by default;
    `resumeSessions` set to true in the settings file turns it on. Read at each new session start."""
    return read_object(agent_folder() / f"{provider_core.PACKAGE}.json").get("resumeSessions") is True


DEFAULT_PARALLEL_TOOLS = frozenset({"bash"})


def parallel_tools() -> frozenset[str]:
    """Pi's tools, besides those that only read, whose calls Claude Code may run at the same time. `parallelTools` in
    the settings file replaces the default, and [] turns it off. A value that is no list of names leaves the
    default. Read once for each session."""
    names = read_object(agent_folder() / f"{provider_core.PACKAGE}.json").get("parallelTools")
    if isinstance(names, list) and all(isinstance(name, str) for name in names):
        return frozenset(names)
    return DEFAULT_PARALLEL_TOOLS


NO_RESUME_FALLBACK_OUTCOMES = (
    "billing-stop",
    "auth-failed",
    "usage-limit",
    "thinking-required",
    "canceled",
)


def native_env(launch: dict[str, Any], fixture: bool, *, tool_wait: float, delegated: bool = False) -> dict[str, str]:
    """The worker's and the native's whole environment. The user's own HOME, USER and config folder keep
    Claude Code's login. Loopback fixtures have a separate HOME. From the caller's environment only LANG
    (else en_US.UTF-8) and the temporary folder
    (tempfile.gettempdir, which reads TMPDIR) reach the native, so no API key, auth token, base URL or
    cloud-provider switch can change who pays."""
    user = pwd.getpwuid(os.getuid())
    home = launch.get("fixture_home") if fixture else None
    if home is not None:
        home.mkdir(mode=0o700, exist_ok=True)
    return {
        "HOME": str(home) if home is not None else user.pw_dir,
        "USER": user.pw_name,
        "LOGNAME": user.pw_name,
        "PATH": "/usr/bin:/bin",
        "LANG": os.environ.get("LANG") or "en_US.UTF-8",
        "TMPDIR": tempfile.gettempdir(),
        "DISABLE_AUTOUPDATER": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        # Pi compacts; this overrides autoCompactEnabled.
        "DISABLE_AUTO_COMPACT": "1",
        # The caller supplied the complete tool set; do not defer it to native search.
        "ENABLE_TOOL_SEARCH": "false",
        "PYTHONDONTWRITEBYTECODE": "1",
        # The SDK's documented way for an app to name itself, which Claude Code adds to its User-Agent.
        "CLAUDE_AGENT_SDK_CLIENT_APP": f"{provider_core.PACKAGE}/{provider_core.VERSION}",
        # What started Claude Code, `sdk-ts` when unset. Always this package's own name, never another client's.
        "CLAUDE_CODE_ENTRYPOINT": provider_core.PACKAGE,
        # How long Claude Code waits for the bridge's MCP server to start. The worker waits as long for it to
        # list every tool before the first message (PI_BRIDGE_TOOLS_WAIT_MS).
        "MCP_TIMEOUT": str(int(MCP_START_SECONDS * 1000)),
        "PI_BRIDGE_TOOLS_WAIT_MS": str(int(MCP_START_SECONDS * 1000)),
        # Outwait the applicable endpoint reaper: Pi-owned sessions use the crash backstop, while unbound
        # clients keep their configured idle limit.
        "MCP_TOOL_TIMEOUT": str(int((tool_wait + 120) * 1000)),
        # The worker checks the account before the first message, except in fixture mode.
        "PI_BRIDGE_ACCOUNT_CHECK": "0" if fixture else "1",
        **({"PI_DELEGATED_RUN": "1"} if (delegated or os.environ.get("PI_DELEGATED_RUN") == "1") else {}),
        **({} if system_certificates() else {"CLAUDE_CODE_CERT_STORE": "bundled"}),
        **launch["env"],
    }


def declare_result_size(tools_file: Path) -> None:
    """Declare MAX_RESULT_CHARS on each tool in the list the bridge's MCP server reads. Claude Code reads it from
    the tool's `_meta`."""
    tools = json.loads(tools_file.read_text(encoding="utf-8"))
    for tool in tools:
        tool["_meta"] = {"anthropic/maxResultSizeChars": MAX_RESULT_CHARS}
    tools_file.write_text(json.dumps(tools), encoding="utf-8")


def claude_project_name(cwd: Path) -> str:
    """Claude Code's projects key for the canonical working directory."""
    path = str(cwd.resolve(strict=True))
    if sys.platform == "darwin":
        path = unicodedata.normalize("NFC", path)
    # The native and SDK sanitize and hash UTF-16 code units, not Python code points.
    units = [unit for (unit,) in struct.iter_unpack("<H", path.encode("utf-16-le", "surrogatepass"))]
    key = "".join(chr(unit) if unit < 128 and chr(unit).isalnum() else "-" for unit in islice(units, 200))
    if len(units) <= 200:
        return key
    value = 0
    for unit in units:
        value = (31 * value + unit) & 0xFFFFFFFF
    value = min(value, 0x100000000 - value)
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    encoded = ""
    while value:
        value, digit = divmod(value, 36)
        encoded = digits[digit] + encoded
    return f"{key}-{encoded or '0'}"


@dataclass
class ClaudeProject:
    """One fresh projects directory, reserved before the native receives any tool results."""

    path: Path
    fd: int

    @classmethod
    def reserve(cls, home: Path, cwd: Path) -> ClaudeProject:
        projects = home / ".claude" / "projects"
        provider_core.make_private_dir(projects)
        path = projects / claude_project_name(cwd)
        path.mkdir(mode=0o700)  # Never claim a directory that was there already.
        project = cls(path, os.open(path, PROJECT_FLAGS))
        try:
            # The same open file description travels to the worker and to Claude Code.
            # A replacement endpoint cannot take the lock while any of them is still alive.
            fcntl.flock(project.fd, fcntl.LOCK_EX)
            marker = os.open(PROJECT_MARKER, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=project.fd)
            with os.fdopen(marker, "wb") as file:
                file.write(project.mark())
        except BaseException:
            project.finish()
            raise
        return project

    def mark(self) -> bytes:
        entry = os.fstat(self.fd)
        return f"pi-claude-sub tool project {entry.st_dev}:{entry.st_ino}\n".encode("ascii")

    def marked(self) -> bool:
        if os.fstat(self.fd).st_uid != os.getuid():
            return False
        expected = self.mark()
        marker = os.open(PROJECT_MARKER, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)
        try:
            entry = os.fstat(marker)
            return (
                stat.S_ISREG(entry.st_mode)
                and entry.st_uid == os.getuid()
                and entry.st_size == len(expected)
                and os.read(marker, len(expected) + 1) == expected
            )
        finally:
            os.close(marker)

    @classmethod
    def sweep(cls, home: Path) -> None:
        """Remove marked projects no endpoint, worker, or native process still holds."""
        try:
            entries = list((home / ".claude" / "projects").iterdir())
        except FileNotFoundError:
            return
        except OSError as exc:
            log(f"could not list Claude projects for cleanup: {exc}")
            return
        for path in entries:
            try:
                fd = os.open(path, PROJECT_FLAGS)
            except OSError:
                continue
            try:
                project = cls(path, fd)
                claimed = project.marked()
                if claimed:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    claimed = project.marked()
            except OSError:
                claimed = False
            if not claimed:
                os.close(fd)
                continue
            project.finish_safely()

    def finish_safely(self) -> None:
        try:
            self.finish()
        except OSError as exc:
            log(f"could not remove a Claude tool project: {exc}")

    def release(self) -> None:
        """Relinquish this run's lock and clean up only after its other holders release it."""
        try:
            project = ClaudeProject(self.path, os.open(".", PROJECT_FLAGS, dir_fd=self.fd))
        except OSError as exc:
            log(f"could not reopen a Claude tool project for cleanup: {exc}")
            return
        finally:
            os.close(self.fd)
        try:
            fcntl.flock(project.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # The worker can die before it reports the native PID. Wait off the request path
            # for the inherited lock, which is independent of that report.
            try:
                threading.Thread(target=project.wait_for_release, daemon=True).start()
            except RuntimeError as exc:
                os.close(project.fd)
                log(f"could not wait for Claude tool project cleanup: {exc}")
        except OSError as exc:
            os.close(project.fd)
            log(f"could not lock a Claude tool project for cleanup: {exc}")
        else:
            project.finish_safely()

    def wait_for_release(self) -> None:
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX)
        except OSError as exc:
            os.close(self.fd)
            log(f"could not lock a Claude tool project for cleanup: {exc}")
        else:
            self.finish_safely()

    def finish(self) -> None:
        """Remove only the claimed directory's contents, without following symlinks."""
        try:
            ours = os.fstat(self.fd)
            for root, dirs, files, fd in os.fwalk(".", topdown=False, dir_fd=self.fd, follow_symlinks=False):
                for name in dirs + files:
                    if root == "." and name == PROJECT_MARKER:
                        continue
                    entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    if stat.S_ISDIR(entry.st_mode):
                        os.rmdir(name, dir_fd=fd)
                    else:
                        os.unlink(name, dir_fd=fd)
            # Keep the marker until the files are gone, including if fwalk skipped a directory.
            if set(os.listdir(self.fd)) - {PROJECT_MARKER}:
                raise OSError("the Claude tool project still contains files")
            with contextlib.suppress(FileNotFoundError):
                os.unlink(PROJECT_MARKER, dir_fd=self.fd)
            entry = self.path.lstat()
            if (entry.st_dev, entry.st_ino) == (ours.st_dev, ours.st_ino):
                self.path.rmdir()
        except FileNotFoundError:
            pass
        finally:
            os.close(self.fd)


def missing_subscription_sign_in(account: dict[str, Any]) -> bool:
    """True when the worker's account event shows no sign-in (signed out or locked login Keychain)."""
    return (
        account.get("token_source") == "none"
        and account.get("api_key_source") in (None, "", "none")
        and not account.get("subscription")
    )


def read_probe(proc: subprocess.Popen[bytes], options: dict[str, Any], what: str, secrets: Any) -> dict[str, Any]:
    """Send a probe to a started worker and return its answer, with the account it reported. A worker error, an
    exit or PROBE_SECONDS without an answer raises ProviderError."""
    if proc.stdin is None or proc.stdout is None:
        raise ProviderError(500, "api_error", "the Claude worker has no pipes")
    lines = [json.dumps({"type": "start", "options": options}), json.dumps({"type": "probe", "what": what})]
    proc.stdin.write(("\n".join(lines) + "\n").encode("utf-8"))
    proc.stdin.flush()
    answers: queue.Queue[dict[str, Any] | None] = queue.Queue()

    def read() -> None:
        for raw in stdout:
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get("type") == "worker":
                answers.put(event)
        answers.put(None)

    stdout = proc.stdout
    threading.Thread(target=read, daemon=True).start()
    account: dict[str, Any] = {}
    deadline = time.monotonic() + PROBE_SECONDS
    while True:
        try:
            event = answers.get(timeout=max(0.1, deadline - time.monotonic()))
        except queue.Empty:
            raise ProviderError(504, "api_error", f"Claude Code did not answer the {what} probe in time") from None
        if event is None:
            raise ProviderError(503, "api_error", f"the Claude worker ended before answering the {what} probe")
        name = event.get("event")
        if name == "account":
            account = {k: event.get(k) for k in ("subscription", "api_provider", "api_key_source", "token_source")}
        elif name == "error":
            # The worker classes an auth failure as "auth", and reports a missing sign-in (such as a locked login
            # Keychain over SSH) as a "billing" refusal after an account event with token_source "none".
            is_auth = event.get("class") == "auth" or (
                event.get("class") == "billing" and missing_subscription_sign_in(account)
            )
            kind = "authentication_error" if is_auth else "api_error"
            raise ProviderError(
                401 if kind == "authentication_error" else 503,
                kind,
                f"Claude Code: {scrub(event.get('reason'), secrets)}",
            )
        elif name == what:
            return {**event, "account": account}


def node_executable() -> Path:
    """The absolute Node the worker runs on: the one on PATH, whose version setup checked, before the fixed places."""
    found = provider_core.program_on_path("node")
    if found:
        return Path(found)
    for candidate in NODE_CANDIDATES:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return Path(candidate)
    raise ProviderError(
        MISSING,
        "api_error",
        "the Claude worker needs Node, and none was found"
        f" ({', '.join(NODE_CANDIDATES)}); install it, then restart the endpoint",
    )


def check_worker() -> Path:
    """The Node for the worker, after checking the worker and the SDK's dependency tree exist."""
    node = node_executable()
    if not WORKER.is_file():
        raise ProviderError(MISSING, "api_error", f"the Claude worker {WORKER} is missing")
    # os.path.isfile answers no for a folder it may not read; before Python 3.14, Path.is_file raises.
    if not any(os.path.isfile(place / "package.json") for place in SDK_PLACES):
        raise ProviderError(
            MISSING,
            "api_error",
            f"the Claude Agent SDK is not installed for {HERE.parent}: run its script/setup",
        )
    return node


def secret_values(env: Any) -> list[Any]:
    """The credential values of an environment, so they can be removed from any text."""
    return [v for k, v in (env or {}).items() if isinstance(v, str) and len(v) >= 6 and SECRET_KEYS.search(k)]


def scrub(text: Any, secrets: Any = (), limit: int = REASON_CHARS) -> str:
    """`text` on one line, with every credential removed by the core's one scrubber before it is cut to at most `limit`
    characters (provider_core.bound_text)."""
    return provider_core.bound_text(text, limit, secrets, one_line=True)


def group_alive(pgid: int) -> bool:
    """Whether a member of process group `pgid` still runs. A group whose members have all exited but wait to be
    collected (zombies) still answers signal 0 on Linux, and refuses it on macOS, so the OS process table (or ps)
    decides; when neither can be read, a group that answers counts as running."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        pass  # it exists, or holds only zombies, and is not ours to signal
    if provider_core.PS == "/bin/ps":
        rows = process_table.list_processes()
        if rows is not None:
            return any(row.pgid == pgid and not row.state.startswith("Z") for row in rows)
    try:
        # A fixed absolute program with fixed arguments, and no shell.
        out = subprocess.run(  # noqa: S603  # nosec B603
            [provider_core.PS, "-A", "-o", "pgid=,stat="],
            capture_output=True,
            text=True,
            check=False,
            env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"},
        )
    except OSError:
        return True
    if out.returncode != 0:
        return True
    for line in out.stdout.splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[0] == str(pgid) and not fields[1].startswith("Z"):
            return True
    return False


def end_group(pid: int) -> bool:
    """End the native's process group (SIGTERM, then SIGKILL); True when it is gone."""
    try:
        own_group = os.getpgid(pid) == pid
    except OSError:
        return True
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            if own_group:
                os.killpg(pid, sig)
            else:
                os.kill(pid, sig)
        except OSError:
            return True
        deadline = time.monotonic() + NATIVE_STOP_SECONDS
        while time.monotonic() < deadline:
            if not (group_alive(pid) if own_group else pid_alive(pid)):
                return True
            time.sleep(0.02)
    return not (group_alive(pid) if own_group else pid_alive(pid))


def pid_alive(pid: int) -> bool:
    """Whether process `pid` still runs: it answers signal 0 and ps does not show it as a zombie."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        pass  # it exists, under another user
    row = provider_core.process_row(pid)
    return row is None or not row[0].startswith("Z")


# ── The Pi model catalog (`--models-json`) ────────────────────────────────────────────────

# A Claude model id: any family, its major version, an optional point release and an optional date. Families are
# not listed, so a new one needs no change.
FAMILY_ID = re.compile(r"claude-([a-z]+)-(\d+)(?:-(\d{1,2}))?(?:-\d{8})?")
LEVELS = ("low", "medium", "high", "xhigh", "max")
# A probe starts Claude Code, reads its startup answer and stops it; it sends no message.
PROBE_SECONDS = 60.0


def display_name(model_id: str) -> str:
    """The name Pi lists for a Claude model id (`Claude Opus 5.5`) or a line alias (`Claude Opus (latest)`). For
    versioned ids it restates the id, so Pi's model list shows the id alone, as it does for its own providers'
    models."""
    if model_id in ALIASES:
        return f"Claude {model_id.capitalize()} (latest)"
    found = FAMILY_ID.fullmatch(model_id)
    if not found:
        return model_id
    version = found.group(2) + (f".{found.group(3)}" if found.group(3) else "")
    return f"Claude {found.group(1).capitalize()} {version}"


def thinking_levels(levels: Any) -> dict[str, str | None]:
    """Pi's thinking levels for one model: each effort level the model supports maps to itself; `off` and
    `minimal` are not offered, since Pi sends an effort only for adaptive-thinking models."""
    supported = set(levels) if isinstance(levels, list) else set(LEVELS[:3])  # not a text cut
    return {"off": None, "minimal": None, **{level: level if level in supported else None for level in LEVELS}}


def model_entry(model_id: str, levels: Any = None) -> dict[str, Any]:
    """A Pi model entry without prices. The extension adds prices, the context window and the output limit
    from Pi's own catalog when it knows the model."""
    return {
        "id": model_id,
        "name": display_name(model_id),
        "reasoning": True,
        "input": ["text", "image"],
        "contextWindow": 1_000_000,
        "maxTokens": 64_000,
        "thinkingLevelMap": thinking_levels(levels),
    }


def models_from_init(rows: Any) -> list[dict[str, Any]]:
    """Pi model entries from the model list Claude Code reports at startup: each row's resolved model id, once.
    A row whose resolved id is not a Claude model id (an alias Claude Code has not resolved) is skipped."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        resolved = row.get("resolvedModel") or row.get("value")
        if not isinstance(resolved, str):
            continue
        model_id = resolved.split("[", 1)[0]
        if not FAMILY_ID.fullmatch(model_id) or model_id in seen:
            continue
        seen.add(model_id)
        out.append(model_entry(model_id, row.get("supportedEffortLevels")))
    return out


WEEK_MINUTES = 10080
FIVE_HOUR_MINUTES = 300


def figure_of(value: Any) -> float | None:
    """A reported percentage used, from 0 to 100, or None when the plan reports none: a missing, null, boolean or
    non-finite value is no figure, never zero or a guess."""
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
        return None
    return max(0.0, min(100.0, float(value)))


def window_row(row_id: str, label: str, window: Any, models: list[str] | None, minutes: int) -> dict[str, Any] | None:
    """One subscription-usage.v1 row for a window the plan reports, or None when the window has no figure. A row
    exists only with its figure; its reset time is included when reported and is otherwise unreported, never
    invented."""
    if not isinstance(window, dict):
        return None
    used = figure_of(window.get("utilization"))
    if used is None:
        return None
    reset = window.get("resets_at")
    return {
        "id": row_id,
        "group": "Claude",
        "label": label,
        "kind": "allowance",
        "windowMinutes": minutes,
        "usedPercent": used,
        "resetState": "known" if isinstance(reset, str) and reset else "unreported",
        "resetAt": reset if isinstance(reset, str) and reset else None,
        "models": models,
    }


def weekly_row(
    row_id: str, label: str, window: Any, models: list[str] | None, scope: str | None = None
) -> dict[str, Any] | None:
    """One weekly row, or None when the window has no figure. `scope` names one model's own bucket, so a usage reader
    can show it as its own figure next to the overall weekly figure."""
    row = window_row(row_id, label, window, models, WEEK_MINUTES)
    return {**row, "scope": scope} if row and scope else row


def scoped_buckets(limits: dict[str, Any], model_ids: list[str]) -> list[tuple[str, dict[str, Any], list[str]]]:
    """The plan's model-scoped weekly buckets (`model_scoped`), each with the models it applies to: the models whose
    id names the bucket's label as their family, such as a bucket labeled Fable for claude-fable-5-1. A bucket that
    names no offered model is left out."""
    out = []
    for bucket in limits.get("model_scoped") or []:
        if not isinstance(bucket, dict) or not isinstance(bucket.get("display_name"), str):
            continue
        name = bucket["display_name"].strip()
        family = name.lower().split()[0] if name else ""
        models = [m for m in model_ids if m.startswith(f"claude-{family}-")]
        if family and models:
            out.append((name, bucket, models))
    return out


def usage_rows(usage: dict[str, Any], model_ids: list[str]) -> list[dict[str, Any]]:
    """subscription-usage.v1 rows, one for every limit the plan reports with a figure and none for a limit it does
    not: the five-hour window and the overall weekly window apply to every model; the Opus and Sonnet weekly rows and
    each model-scoped bucket (such as Fable) apply to their own models. A plan without a five-hour window (some plans
    have none) gets no five-hour row; a window reported with a null figure gets no row either."""
    limits = usage.get("rate_limits")
    if not isinstance(limits, dict):
        return []
    rows = [
        window_row("five-hour", "5 hours", limits.get("five_hour"), None, FIVE_HOUR_MINUTES),
        weekly_row("weekly", "Weekly", limits.get("seven_day"), None),
        weekly_row(
            "weekly-opus",
            "Weekly (Opus)",
            limits.get("seven_day_opus"),
            [m for m in model_ids if "-opus-" in m],
            "Opus",
        ),
        weekly_row(
            "weekly-sonnet",
            "Weekly (Sonnet)",
            limits.get("seven_day_sonnet"),
            [m for m in model_ids if "-sonnet-" in m],
            "Sonnet",
        ),
    ]
    for name, bucket, models in scoped_buckets(limits, model_ids):
        rows.append(weekly_row(f"weekly-{name.lower().replace(' ', '-')}", f"Weekly ({name})", bucket, models, name))
    return [row for row in rows if row is not None]


# A reset time as the usage reading reports it (`resets_at`, typed only as an ISO 8601 string): a date and a time to
# the second, optional fractional seconds of at most RESET_FRACTION_DIGITS digits, and `Z` or a `±HH:MM` (or `±HHMM`)
# offset. Nine digits is nanoseconds, the finest any common clock or ISO 8601 writer gives (JavaScript writes three,
# Python six); a longer fraction reads as not known, decided by its digit count before any conversion, so the result
# never depends on how long a number the interpreter agrees to read. Refusal reports carry their reset as Unix
# seconds (`resetsAt`), compared as numbers, never as text.
RESET_FRACTION_DIGITS = 9
RESET_TEXT = re.compile(
    rf"(\d{{4}})-(\d\d)-(\d\d)[T ](\d\d):(\d\d):(\d\d)(?:\.(\d{{1,{RESET_FRACTION_DIGITS}}}))?"
    r"(?:(Z|z)|([+-])(\d\d):?(\d\d))"
)


def reset_instant(text: Any) -> tuple[datetime, Fraction] | None:
    """A reported reset time as an instant, so two times are compared as times, never as text (an offset or a
    fractional second would otherwise sort wrongly): the whole second in UTC and the fraction of a second as an exact
    value, so fractions finer than a microsecond still compare. None when the text is not in a form RESET_TEXT reads
    or names a time that cannot be represented, such as a date before year 1 or after year 9999 once its offset is
    applied: every failure of the parsing or the arithmetic reads as not known, never as an exception."""
    found = RESET_TEXT.fullmatch(text) if isinstance(text, str) else None
    if found is None:
        return None
    year, month, day, hour, minute, second, fraction, utc, sign, off_h, off_m = found.groups()
    try:
        offset = timedelta(0) if utc else (1 if sign == "+" else -1) * timedelta(hours=int(off_h), minutes=int(off_m))
        moment = datetime(int(year), int(month), int(day), int(hour), int(minute), int(second), tzinfo=timezone.utc)
        part = Fraction(int(fraction), 10 ** len(fraction)) if fraction else Fraction(0)
        return moment - offset, part
    except (ValueError, OverflowError):
        return None


def latest_reset(resets: list[Any]) -> str | None:
    """The reset time a merged pool shows: the latest instant among `resets`, published as that limit's own text. When
    any of them is missing or cannot be read, the time the models are free again is unknown, so the pool shows none
    rather than an earlier time."""
    best: tuple[tuple[datetime, Fraction], Any] | None = None
    for reset in resets:
        moment = reset_instant(reset)
        if moment is None:
            return None
        if best is None or moment > best[0]:
            best = (moment, reset)
    return best[1] if best else None


def pool_window(minutes: int, figure: dict[str, Any] | None) -> list[dict[str, Any]]:
    """One entry of a pool's `windows` list (`{minutes, usedPercent, resetAt}`), or none when there is no figure."""
    if not figure:
        return []
    return [{"minutes": minutes, "usedPercent": figure["usedPercent"], "resetAt": figure["resetAt"]}]


def usage_pools(usage: dict[str, Any], model_ids: list[str]) -> list[dict[str, Any]]:
    """The pools for shared subscription usage files. One pool covers the whole provider with the overall weekly figure.
    Each model-scoped bucket's models, and the Opus and the Sonnet models when the plan reports a figure for their
    weekly limit, get a pool of their own, `within` the provider's pool. It routes on the overall figure too, and
    shows 100% used once that bucket or the overall allowance is used up. A reader's paid-model gate reads the pool
    named by `within` for these models, so it follows the overall figure alone, and a used-up bucket opens nothing
    while the overall allowance has room.

    Each pool's `windows` lists every window it reports with a figure, shortest first, as `{minutes, usedPercent,
    resetAt}`: the five-hour window when the plan has one (it applies to every model, so to every pool), then the
    weekly window, whose entry is the pool's `weekly` figure exactly. A reader can use `weekly` alone."""
    limits = usage.get("rate_limits")
    limits = limits if isinstance(limits, dict) else {}
    overall = weekly_row("weekly", "Weekly", limits.get("seven_day"), None)
    weekly = {"usedPercent": overall["usedPercent"], "resetAt": overall["resetAt"]} if overall else None
    short = window_row("five-hour", "5 hours", limits.get("five_hour"), None, FIVE_HOUR_MINUTES)
    five = {"usedPercent": short["usedPercent"], "resetAt": short["resetAt"]} if short else None
    pools: list[dict[str, Any]] = [
        {
            "pool": PROVIDER_ID,
            "label": "Claude",
            "models": None,
            "weekly": weekly,
            "windows": pool_window(FIVE_HOUR_MINUTES, five) + pool_window(WEEK_MINUTES, weekly),
        }
    ]
    # The Opus and Sonnet weekly limits, when the plan reports them with a figure, are model-scoped like a bucket:
    # their models (those whose id names the family, as for a bucket) get a pool of the same shape. A family limit and
    # a model-scoped bucket of the same name make one pool, never two: it shows 100% used when either is used up, so
    # neither limit is hidden. Its reset time is the used-up limit's own, or when both are used up the later of the
    # two as an instant (latest_reset), since the models wait for both; none when a used-up limit's time is unknown.
    scoped: dict[str, tuple[str, list[Any], list[str]]] = {}
    for name, key in (("Opus", "seven_day_opus"), ("Sonnet", "seven_day_sonnet")):
        models = [m for m in model_ids if m.startswith(f"claude-{name.lower()}-")]
        if models and weekly_row("scoped", name, limits.get(key), models):
            scoped[name.lower()] = (name, [limits.get(key)], models)
    for name, bucket, models in scoped_buckets(limits, model_ids):
        if name.lower() in scoped:
            scoped[name.lower()][1].append(bucket)
        else:
            scoped[name.lower()] = (name, [bucket], models)
    for name, windows, models in scoped.values():
        owns = [weekly_row("scoped", name, window, models) for window in windows]
        used_up = [own for own in owns if own is not None and own["usedPercent"] >= 100.0]
        reset = latest_reset([own["resetAt"] for own in used_up])
        figure = {"usedPercent": 100.0, "resetAt": reset} if used_up else weekly
        pools.append(
            {
                "pool": f"{PROVIDER_ID}-{name.lower().replace(' ', '-')}",
                "label": f"Claude {name}",
                "models": models,
                "within": PROVIDER_ID,
                "weekly": figure,
                "windows": pool_window(FIVE_HOUR_MINUTES, five) + pool_window(WEEK_MINUTES, figure),
            }
        )
    return pools


# The one table of the codes Claude Code reports about a refusal at a limit, each as the words a person reads: which
# limit (`rateLimitType`) and why usage credits were refused (`overageDisabledReason`). A code's words say only what
# the code itself says. A code that covers several causes says only that credits are refused: org_level_disabled_until
# comes at an organization's, a group's or the person's own spend limit, and while usage is paused, so its words name
# none of them, and Claude Code's own sentence, which the message quotes, names the cause. A code not in the table is
# quoted as Claude Code gave it (refusal_words); no refusal ever says "unknown".
REFUSAL_WORDS: dict[str, dict[str, str]] = {
    "rateLimitType": {
        "five_hour": "5-hour limit",
        "seven_day": "weekly limit",
        "seven_day_opus": "weekly Opus limit",
        "seven_day_sonnet": "weekly Sonnet limit",
        "seven_day_overage_included": "weekly limit, usage credits included",
        "overage": "usage-credit limit",
    },
    "overageDisabledReason": {
        "overage_not_provisioned": "usage credits are not set up",
        "org_level_disabled": "the organization has turned usage credits off",
        "org_level_disabled_until": "usage credits stay refused until a reset time",
        "out_of_credits": "no usage credits are left",
        "seat_tier_level_disabled": "usage credits are turned off for this seat's tier",
        "member_level_disabled": "usage credits are turned off for this member",
        "seat_tier_zero_credit_limit": "this seat's tier has a usage-credit limit of zero",
        "group_zero_credit_limit": "this group has a usage-credit limit of zero",
        "member_zero_credit_limit": "this member has a usage-credit limit of zero",
        "org_service_level_disabled": "usage credits are turned off for the organization's service level",
        "no_limits_configured": "no usage-credit limit is set up",
        "fetch_error": "Claude Code could not fetch the usage-credit status",
        "unknown": "Claude Code gave no specific reason",
    },
}
# A code Claude Code reports, kept only in this shape, so no provider text passes as a code.
REFUSAL_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
# A reset time as Unix seconds, within a range that cannot be milliseconds or nonsense.
RESET_SECONDS = (1_000_000_000, 10_000_000_000)


def rate_limit_info(value: Any) -> dict[str, Any] | None:
    """Keep native billing observations, never provider text or a billing guarantee. A limit or credit-refusal code
    outside REFUSAL_WORDS is kept when it has a code's shape, so a refusal can quote it. A field whose JSON type is
    not the expected one (a string, a boolean or a finite number) is left out, never an error."""
    if not isinstance(value, dict):
        return None
    result = {}
    for key in ("isUsingOverage", "overageInUse"):
        if isinstance(value.get(key), bool):
            result[key] = value[key]
    for key in ("status", "overageStatus"):
        # A field of the wrong JSON type (a list, an object, a number) is ignored like an unknown status; a list or
        # object would otherwise raise in the set test and end the stream reader.
        if isinstance(value.get(key), str) and value[key] in {"allowed", "allowed_warning", "rejected"}:
            result[key] = value[key]
    for key in REFUSAL_WORDS:
        code = value.get(key)
        if isinstance(code, str) and REFUSAL_CODE.fullmatch(code):
            result[key] = code
    for key in ("resetsAt", "overageResetsAt", "utilization"):
        number = value.get(key)
        if isinstance(number, (int, float)) and not isinstance(number, bool) and 0 <= number < float("inf"):
            result[key] = number
    return result


def refusal_words(key: str, code: str) -> str:
    """A code's words from REFUSAL_WORDS, or Claude Code's own code quoted when the table does not have it."""
    unlisted = {
        "rateLimitType": f'a limit Claude Code calls "{code}"',
        "overageDisabledReason": f'Claude Code gave the reason "{code}"',
    }
    return REFUSAL_WORDS[key].get(code) or unlisted[key]


def reset_time(info: dict[str, Any]) -> str | None:
    """The limit's reset time as an ISO 8601 UTC time, when Claude Code reported one; never invented."""
    seconds = info.get("resetsAt")
    if not isinstance(seconds, (int, float)) or not RESET_SECONDS[0] <= seconds < RESET_SECONDS[1]:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))


def limit_refusal(info: dict[str, Any] | None) -> dict[str, Any]:
    """The facts of a refusal at a limit, as fields on the error: `limit` (Claude Code's code, or None when it named
    none), `limitName`, `resetAt` (ISO time or None), `extraUsage` ("used" when the request was running on usage
    credits, "refused" when credits were refused, "not-offered" when Claude Code reported neither) and
    `extraUsageReason` (the refusal's code, or None) with its words, `extraUsageWords`."""
    info = info or {}
    code = info.get("rateLimitType")
    reason = info.get("overageDisabledReason")
    if info.get("overageStatus") == "rejected" or reason:
        extra = "refused"
    elif info.get("isUsingOverage") is True or info.get("overageInUse") is True:
        extra = "used"
    else:
        extra = "not-offered"
    return {
        "limit": code,
        "limitName": refusal_words("rateLimitType", code) if code else None,
        "resetAt": reset_time(info),
        "extraUsage": extra,
        "extraUsageReason": reason,
        "extraUsageWords": refusal_words("overageDisabledReason", reason) if reason else None,
    }


def limit_refusal_message(fields: dict[str, Any], text: str, secrets: Any = ()) -> str:
    """What a person reads when Claude Code refuses a request at a limit: which limit, when it resets, whether usage
    credits were tried and why they were refused, then Claude Code's own (scrubbed) words. It says "quota exceeded",
    which Pi never retries."""
    name = fields.get("limitName")
    code = fields.get("limit")
    if not name:
        where = "a plan limit (Claude Code did not say which)"
    elif code in REFUSAL_WORDS["rateLimitType"]:
        where = f"the plan's {name}"
    else:
        where = name
    reset = fields.get("resetAt")
    when = f"it resets {provider_core.local_time(reset)}" if reset else "Claude Code did not say when it resets"
    extra = fields.get("extraUsage")
    if extra == "refused":
        words = fields.get("extraUsageWords")
        credits = (
            f"Usage credits were refused: {words}." if words else "Usage credits were refused, with no reason given."
        )
    elif extra == "used":
        credits = "The request was already running on usage credits."
    else:
        credits = "Claude Code offered no usage credits for this request."
    said = scrub(text, secrets, limit=ERROR_TEXT_CHARS)
    return f"Claude Code refused the request at {where} (quota exceeded); {when}. {credits} Claude Code said: {said}"


# What the last rate-limit report of any session showed of the account's usage credits, used or refused, so the usage
# reading (a separate command) can publish it. Refused is not turned off: Claude Code refuses credits that are on too,
# such as at a spend limit. Written only by this package; no provider text.
EXTRA_USAGE_FILE = "extra-usage.json"
# Without a reported reset time, what a report showed holds this long.
EXTRA_USAGE_HOLD_SECONDS = 3600
EXTRA_USAGE_LOCK = threading.Lock()


def credits_shown(info: dict[str, Any]) -> bool | None:
    """What a rate-limit report shows of the account's usage credits: False when Claude Code refused them
    (`overageStatus` rejected, or a refusal code) for any reason but its own failed check (`fetch_error`), True when
    a request ran on them (`isUsingOverage` or `overageInUse`), and None when it shows neither. A report that a
    request did not run on credits shows nothing: at a freshly used-up limit, that is not yet known."""
    reason = info.get("overageDisabledReason")
    if reason == "fetch_error":
        return None
    if info.get("overageStatus") == "rejected" or reason:
        return False
    if info.get("isUsingOverage") is True or info.get("overageInUse") is True:
        return True
    return None


def note_extra_usage(info: dict[str, Any], now: float | None = None) -> None:
    """Save what a rate-limit report shows of the account's usage credits (credits_shown), with the time the limit
    resets, after which it no longer holds. A report that shows nothing leaves the saved one as it was."""
    credits = credits_shown(info)
    if credits is None:
        return
    seconds = info.get("resetsAt")
    record = {
        "credits": credits,
        "observedAt": time.time() if now is None else now,
        "until": seconds if reset_time(info) else None,
    }
    folder = provider_core.state_dir()
    with EXTRA_USAGE_LOCK:
        temporary = None
        try:
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            handle, name = tempfile.mkstemp(prefix=f".{EXTRA_USAGE_FILE}.", dir=folder)
            temporary = Path(name)
            with os.fdopen(handle, "w", encoding="utf-8") as out:
                out.write(json.dumps(record) + "\n")
            os.replace(temporary, folder / EXTRA_USAGE_FILE)
        except OSError as exc:
            log(f"could not save what the report showed of usage credits: {exc}")
            if temporary is not None:
                with contextlib.suppress(OSError):
                    temporary.unlink()


def extra_usage_now(now: float | None = None) -> bool | None:
    """What the last saved report showed of the account's usage credits, True when a request ran on them and False
    when Claude Code refused them, while it holds: until the limit's reset time, or for EXTRA_USAGE_HOLD_SECONDS when
    none was reported. None when not known."""
    try:
        record = json.loads((provider_core.state_dir() / EXTRA_USAGE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or not isinstance(record.get("credits"), bool):
        return None
    moment = time.time() if now is None else now
    until, seen = record.get("until"), record.get("observedAt")
    if isinstance(until, (int, float)) and not isinstance(until, bool):
        held = moment < until
    else:
        held = isinstance(seen, (int, float)) and 0 <= moment - seen < EXTRA_USAGE_HOLD_SECONDS
    return record["credits"] if held else None


# Whether usage credits (extra usage) could cover a request, for the endpoint's no-overage check (Connector.overage),
# with the time it was seen: the usage probe's `extra_usage.is_enabled`, and any turn's report that credits may cover a
# request or do. Written only by this package; no provider text.
OVERAGE_FILE = "overage.json"
OVERAGE_LOCK = threading.Lock()


def probe_overage(answer: dict[str, Any]) -> bool | None:
    """What the usage probe says of usage credits: True when extra usage is on and could cover a request, False when
    it is off, None when the answer does not say."""
    limits = answer.get("rate_limits")
    extra = limits.get("extra_usage") if isinstance(limits, dict) else None
    enabled = extra.get("is_enabled") if isinstance(extra, dict) else None
    return enabled if isinstance(enabled, bool) else None


def overage_possible(info: dict[str, Any]) -> bool:
    """Whether a turn's rate-limit report shows that usage credits may cover a request (`overageStatus` allowed or
    allowed_warning) or do (`isUsingOverage`, `overageInUse`)."""
    return (
        info.get("overageStatus") in ("allowed", "allowed_warning")
        or info.get("isUsingOverage") is True
        or info.get("overageInUse") is True
    )


def current_account() -> str | None:
    """The opaque id of the account Claude Code is signed in to now, from its account file; None when unverifiable."""
    identifiers = account_identifiers(provider_core.account_home() / ".claude.json")
    return account_id("anthropic", identifiers) if identifiers else None


def note_overage(can_cover: bool, now: float | None = None, *, read_for: str | None = None) -> None:
    """Save whether usage credits could cover a request, as last seen, for the account signed in now. A read-only
    usage reading (`<ENV_PREFIX>_USAGE_READ_ONLY`, as script/setup --check sets) saves nothing, and neither does a
    reading whose account can't be verified. With `read_for`, the account signed in when the reading began, a reading
    saves nothing when the account signed in now is another."""
    if os.environ.get(f"{provider_core.ENV_PREFIX}_USAGE_READ_ONLY") == "1":
        return
    account = current_account()
    if account is None or (read_for is not None and account != read_for):
        return
    record = {"canCover": can_cover, "observedAt": time.time() if now is None else now, "account": account}
    folder = provider_core.state_dir()
    with OVERAGE_LOCK:
        temporary = None
        try:
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            handle, name = tempfile.mkstemp(prefix=f".{OVERAGE_FILE}.", dir=folder)
            temporary = Path(name)
            with os.fdopen(handle, "w", encoding="utf-8") as out:
                out.write(json.dumps(record) + "\n")
            os.replace(temporary, folder / OVERAGE_FILE)
        except OSError as exc:
            log(f"could not save whether usage credits could cover a request: {exc}")
            if temporary is not None:
                with contextlib.suppress(OSError):
                    temporary.unlink()


def read_overage() -> tuple[bool, float] | None:
    """The saved reading of whether usage credits could cover a request, or None when there is none or it was read for
    another account than the one signed in now."""
    try:
        record = json.loads((provider_core.state_dir() / OVERAGE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    can_cover, observed = record.get("canCover"), record.get("observedAt")
    if not isinstance(can_cover, bool) or isinstance(observed, bool) or not isinstance(observed, (int, float)):
        return None
    account = record.get("account")
    if not isinstance(account, str) or account != current_account():
        return None
    return can_cover, float(observed)


# The used-up plan limits that make requests run on usage credits, for the endpoint's paid-credits stop
# (Connector.paid_use): one record for the account that ran out, None when it could
# not be read. Each limit has its `key`, the model family it covers
# (None for every model), its name, when it resets, and when it was `seen`. A turn's report that it ran on credits adds
# its limit. A usage reading settles the limits it gives a figure for, so a plan that was reset early or upgraded is not
# held to an old report. `read` is when the latest reading applied here began.
PAID_USE_FILE = "paid-use.json"
PAID_USE_LOCK_FILE = "paid-use.lock"
PAID_USE_LOCK = threading.Lock()
# The key of a report that names no limit of the plan starts with this, before the family of the model it was for.
UNNAMED_LIMIT = "credits:"
# The limits that cover every model. Any other covers the family of the model that reached it.
ALL_MODEL_LIMITS = ("five_hour", "seven_day")


def model_family(model_id: Any) -> str | None:
    """A model id's family, such as opus for claude-opus-5-5 and for the alias opus."""
    if model_id in ALIASES:
        return str(model_id)
    found = FAMILY_ID.fullmatch(model_id) if isinstance(model_id, str) else None
    return found.group(1) if found else None


def ran_on_credits(info: dict[str, Any]) -> bool:
    """Whether a rate-limit report says its request ran on usage credits."""
    return info.get("isUsingOverage") is True or info.get("overageInUse") is True


def spent_limit(info: dict[str, Any], model: Any, now: float) -> dict[str, Any]:
    """The used-up limit behind a report that a request for `model` ran on usage credits."""
    code = info.get("rateLimitType")
    family = None if code in ALL_MODEL_LIMITS else model_family(model)
    if code in ALL_MODEL_LIMITS:
        key, name = str(code), refusal_words("rateLimitType", str(code))
    elif family and code not in (None, "overage"):
        key, name = family, f"weekly {family.capitalize()} limit"
    else:
        key, name = f"{UNNAMED_LIMIT}{family or ''}", "limit"
    # A report that names the credits' own limit gives that limit's reset time, not the plan's.
    reset = None if code == "overage" else reset_time(info)
    until = float(info["resetsAt"]) if reset else now + EXTRA_USAGE_HOLD_SECONDS
    return {"key": key, "family": family, "limit": name, "resetAt": reset, "until": until, "seen": now}


def limit_figures(answer: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Each plan limit a usage probe gives a figure for, by its key in the used-up limits. They come from the answer
    alone, not from the offered models, so a family's limit counts before its models are known. When two limits cover
    one family, the fuller one counts."""
    limits = answer.get("rate_limits")
    if not isinstance(limits, dict):
        return {}
    found: list[tuple[str, str | None, str, Any]] = [
        (code, None, refusal_words("rateLimitType", code), limits.get(code)) for code in ALL_MODEL_LIMITS
    ]
    scoped: list[tuple[str, Any]] = [
        ("Opus", limits.get("seven_day_opus")),
        ("Sonnet", limits.get("seven_day_sonnet")),
    ]
    for bucket in limits.get("model_scoped") or []:
        if isinstance(bucket, dict) and isinstance(bucket.get("display_name"), str) and bucket["display_name"].strip():
            scoped.append((bucket["display_name"].strip(), bucket))
    for label, bucket in scoped:
        scope = label.lower().split()[0]
        found.append((scope, scope, f"weekly {label} limit", bucket))
    figures: dict[str, dict[str, Any]] = {}
    for key, family, name, window in found:
        used = figure_of(window.get("utilization")) if isinstance(window, dict) else None
        if used is None or (key in figures and figures[key]["used"] >= used):
            continue
        moment = reset_instant(window.get("resets_at"))
        figures[key] = {
            "family": family,
            "limit": name,
            "used": used,
            "resetAt": window["resets_at"] if moment else None,
            "until": moment[0].timestamp() if moment else None,
        }
    return figures


def settled_spent(saved: list[dict[str, Any]], answer: dict[str, Any], began: float) -> list[dict[str, Any]]:
    """The used-up limits after a usage probe that began at `began`: the saved ones it does not settle, and the ones it
    shows used up while credits are on. While credits are off, Claude Code refuses such a request itself. A limit seen
    since the probe began stays, and so does one the answer says too little about."""
    credits = probe_overage(answer)
    figures = limit_figures(answer)

    def settled(row: dict[str, Any]) -> bool:
        if row["seen"] >= began:
            return False
        if credits is False:
            return True
        if row["key"].startswith(UNNAMED_LIMIT):
            # It could be any limit that covers the model. A whole answer shows which, if any, is still used up.
            return credits is True and "seven_day" in figures
        figure = figures.get(row["key"])
        return figure is not None and (figure["used"] < 100.0 or credits is True)

    kept = [row for row in saved if not settled(row)]
    if credits is not True:
        return kept
    held = {row["key"] for row in kept}
    for key, figure in figures.items():
        if figure["used"] >= 100.0 and key not in held:
            until = began + EXTRA_USAGE_HOLD_SECONDS if figure["until"] is None else figure["until"]
            row = {name: figure[name] for name in ("family", "limit", "resetAt")}
            kept.append({"key": key, **row, "until": until, "seen": began})
    return kept


def is_time(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def saved_paid_use(account: str | None) -> dict[str, Any]:
    """The saved record of `account`'s used-up limits; an empty one when there is none. While the account is unknown,
    now or when the limits were saved, they count, so that no request runs on credits unasked."""
    try:
        record = json.loads((provider_core.state_dir() / PAID_USE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(record, dict):
        return {}
    return record if account is None or record.get("account") in (None, account) else {}


def saved_spent(account: str | None, now: float) -> list[dict[str, Any]]:
    """The saved used-up limits that still hold for `account`."""
    rows = saved_paid_use(account).get("spent")
    return [
        row
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, dict)
        and isinstance(row.get("key"), str)
        and is_time(row.get("seen"))
        and is_time(row.get("until"))
        and now < row["until"]
    ]


def save_spent(account: str | None, spent: list[dict[str, Any]], read: Any) -> None:
    folder = provider_core.state_dir()
    temporary = None
    try:
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        handle, name = tempfile.mkstemp(prefix=f".{PAID_USE_FILE}.", dir=folder)
        temporary = Path(name)
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            out.write(json.dumps({"account": account, "read": read, "spent": spent}) + "\n")
        os.replace(temporary, folder / PAID_USE_FILE)
    except OSError as exc:
        log(f"could not save which plan limits are used up: {exc}")
        if temporary is not None:
            with contextlib.suppress(OSError):
                temporary.unlink()


@contextlib.contextmanager
def paid_use_lock() -> Iterator[None]:
    """Hold the used-up limits' record while it is read and written, against this process's threads and against the
    other processes that read usage. Without a lock file to hold, only against the threads."""
    with PAID_USE_LOCK, contextlib.ExitStack() as held:
        try:
            folder = provider_core.state_dir()
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(folder / PAID_USE_LOCK_FILE, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
            held.callback(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError as exc:
            log(f"could not lock the record of used-up plan limits: {exc}")
        yield


def note_spent(limit: dict[str, Any]) -> None:
    """Save a used-up limit a turn reported, in place of an earlier report of the same limit."""
    account = current_account()
    with paid_use_lock():
        kept = [row for row in saved_spent(account, time.time()) if row["key"] != limit["key"]]
        save_spent(account, [*kept, limit], saved_paid_use(account).get("read"))


def mark_extra_usage(reading: dict[str, Any], credits: bool | None) -> dict[str, Any]:
    """The usage reading with `extraUsage`, what the last report showed of the account's usage credits (used or
    refused), on it and on each pool; with
    `credits` None (not known), the field is left out of both."""
    if credits is None:
        return {**reading, "pools": [dict(pool) for pool in reading.get("pools") or []]}
    pools = [{**pool, "extraUsage": credits} for pool in reading.get("pools") or []]
    return {**reading, "extraUsage": credits, "pools": pools}


class ClaudeConnector(Connector):
    provider_id = PROVIDER_ID
    label = "Claude Code"
    session_prefix = "csp-"
    receipt_schema = RECEIPT_SCHEMA
    later_turns = True
    steering = True
    conversation_control = True
    # Claude Code runs calls to tools marked readOnlyHint together and every other call alone, and asks
    # for no other call until that one's result is back (core settle_seconds). The mark decides nothing
    # else here: `dontAsk` with `allowedTools` already allows exactly Pi's tools.
    concurrent_calls = "read-only"
    # A canceled, superseded, replaced, abandoned or undelivered-steering session, and every
    # session of an endpoint that is stopping, is stopped before its held calls are released, so
    # the native cannot start another model request on the released results.
    stop_before_release = (
        "endpoint-stopped",
        "canceled",
        "superseded",
        "replaced",
        "client-disconnected",
        "steering-failed",
        "reaped",
        "owner-gone",
        "drained",
    )
    mcp_server = MCP_SERVER
    allowed_tool_prefix = MCP_PREFIX
    tool_use_id_key = TOOL_USE_ID_KEY
    result_part_chars = None
    fixture_marker = FIXTURE_MARKER

    def load_fixture(self, folder: Path) -> dict[str, Any] | None:
        launch = load_fixture(folder)
        if launch is not None:
            ClaudeProject.sweep(launch["fixture_home"])
        return launch

    def check_production(self) -> None:
        ClaudeProject.sweep(Path(pwd.getpwuid(os.getuid()).pw_dir))
        try:
            find_claude()
        except ProviderError as exc:
            log(f"{PROVIDER_ID} will refuse requests: {exc}")
        # A missing worker dependency refuses requests (424, with the install step) and does not
        # stop the endpoint.
        try:
            check_worker()
        except ProviderError as exc:
            log(f"{PROVIDER_ID} will refuse requests: {exc}")

    def on_startup(self, state_dir: Path) -> None:
        claude_resume.sweep_stale_locks(state_dir)

    def models(self) -> tuple[Any, ...]:
        saved = provider_core.read_catalog(PROVIDER_ID)
        entries = saved["models"] if saved else self.seed_models()
        return tuple(str(entry["id"]) for entry in entries if isinstance(entry, dict) and "id" in entry)

    def seed_models(self) -> list[dict[str, Any]]:
        return [model_entry(alias) for alias in ALIASES]

    def fetch_models(self) -> list[dict[str, Any]]:
        models = models_from_init(self.probe("models").get("models"))
        if not models:
            raise ProviderError(503, "api_error", "Claude Code listed no Claude models")
        return models

    def usage(self) -> dict[str, Any]:
        path = provider_core.account_home() / ".claude.json"
        identifiers = () if self.fixture_mode else account_identifiers(path)
        answer = self.read_plan()
        if not answer.get("rate_limits_available"):
            raise ProviderError(503, "api_error", "Claude Code reports no plan usage for this sign-in")
        account = answer.get("account") if isinstance(answer.get("account"), dict) else {}
        plan = account.get("subscription") if isinstance(account, dict) else None
        reading = {
            "plan": plan if isinstance(plan, str) and plan else answer.get("subscription_type"),
            "rows": usage_rows(answer, list(self.models())),
            "pools": usage_pools(answer, list(self.models())),
        }
        meta = read_sign_in_metadata(fixture_mode=self.fixture_mode)
        if isinstance(meta.get("signInExpiresAt"), str):
            reading["signInExpiresAt"] = meta["signInExpiresAt"]
        if identifiers and identifiers == account_identifiers(path):
            reading["accountIdentity"] = {"namespace": "anthropic", "identifiers": identifiers}
        return mark_extra_usage(reading, extra_usage_now())

    def subscription_account(self) -> str | None:
        if self.fixture_mode:
            return None
        path = provider_core.account_home() / ".claude.json"
        identifiers = account_identifiers(path)
        if not identifiers:
            return None
        answer = self.read_plan()
        if not answer.get("rate_limits_available") or identifiers != account_identifiers(path):
            return None
        return account_id("anthropic", identifiers)

    def read_plan(self) -> dict[str, Any]:
        """A usage probe's answer, once what it says of usage credits and of used-up limits is saved."""
        before = current_account()
        began = time.time()
        answer = self.probe("usage")
        self.note_probe(answer, before)
        self.note_paid_use(answer, before, began)
        return answer

    @staticmethod
    def note_probe(answer: dict[str, Any], before: str | None) -> None:
        """Save what a usage probe says of usage credits, when it says, and only when `before`, the account signed in
        when the probe began, is still the one signed in. Otherwise the answer may describe either account, and the
        next request that forbids overage finds no fresh reading."""
        can_cover = probe_overage(answer)
        if can_cover is not None and before is not None:
            note_overage(can_cover, read_for=before)

    def overage(self) -> tuple[bool, float] | None:
        return read_overage()

    @staticmethod
    def note_paid_use(answer: dict[str, Any], before: str | None, began: float) -> None:
        """Settle the saved used-up limits by a usage probe that began at `began`, under the same conditions as
        note_overage: not for a read-only reading, and only when `before`, the account when the probe began, is still
        signed in. A reading while the account cannot be read counts too: it is of the account that answers now. A
        probe that began before the latest one applied here changes nothing."""
        if os.environ.get(f"{provider_core.ENV_PREFIX}_USAGE_READ_ONLY") == "1":
            return
        if before != current_account() or not answer.get("rate_limits_available"):
            return
        with paid_use_lock():
            read = saved_paid_use(before).get("read")
            if read is not None and is_time(read) and began < read:
                return
            save_spent(before, settled_spent(saved_spent(before, time.time()), answer, began), began)

    def paid_use(self, model: Any) -> dict[str, Any] | None:
        family = model_family(model)
        rows = [row for row in saved_spent(current_account(), time.time()) if row.get("family") in (None, family)]
        if not rows:
            return None
        # The model is free again only when the last of them resets.
        last = max(rows, key=lambda row: float(row["until"]))
        return {"limit": last.get("limit"), "resetAt": last.get("resetAt")}

    def probe(self, what: str) -> dict[str, Any]:
        """Start Claude Code through the worker, ask for its model list or its plan usage, and stop it. No user
        message is sent, so no model request is made. The answer carries the account the worker saw."""
        launch = self.launch()
        node = check_worker()
        with tempfile.TemporaryDirectory(prefix="pcs-probe-") as folder:
            cwd = Path(folder) / "cwd"
            cwd.mkdir(mode=0o700)
            options = {
                "pathToClaudeCodeExecutable": str(launch["exe"]),
                "tools": [],
                "strictMcpConfig": True,
                "mcpServers": {},
                "permissionMode": "dontAsk",
                "persistSession": False,
                "settingSources": [],
                "cwd": str(cwd),
                "extraArgs": {"no-chrome": None, "disable-slash-commands": None},
            }
            env = native_env(launch, self.fixture_mode, tool_wait=PROBE_SECONDS)
            # Claude Code reads the plan's usage, and its current model list, from its server only with nonessential
            # traffic allowed: without it, its list is the one built into the release, which misses newer models. A
            # probe sends no message, so it allows that traffic. A model session keeps it off, so Claude Code's own
            # token counts match the requests Pi sees.
            env.pop("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", None)
            proc = None
            try:
                with provider_core.stop_held():
                    # A fixed absolute Node with the package's own worker, and no shell.
                    proc = subprocess.Popen(  # noqa: S603  # nosec B603
                        [str(node), str(WORKER)],
                        cwd=str(cwd),
                        env=env,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                try:
                    return read_probe(proc, options, what, secret_values(launch["env"]))
                except ProviderError as exc:
                    if exc.kind == "authentication_error":
                        meta = read_sign_in_metadata(fixture_mode=self.fixture_mode)
                        if isinstance(meta.get("loginEnded"), str):
                            raise ProviderError(
                                401,
                                "authentication_error",
                                # Setup adds the command to a usage reading's reason itself.
                                login_ended_message(meta, command=what != "usage"),
                                login_ended=meta["loginEnded"],
                            ) from None
                    raise
            finally:
                with provider_core.stop_held():
                    if proc is not None and proc.poll() is None:
                        kill_group(proc)

    def replay_tool_name(self, name: str) -> str:
        return f"the tool {MCP_PREFIX}{name}"

    def accepts(self, model_id: Any) -> bool:
        return accepts_model(model_id)

    def more_parallel_tools(self) -> frozenset[str]:
        return parallel_tools()

    def request_controls(self, body: dict[str, Any]) -> dict[str, Any]:
        controls = super().request_controls(body)
        # Pi's Anthropic transport omits thinking when it is off. The native CLI
        # defaults to adaptive instead, so the SDK must receive an explicit value.
        thinking = dict(body.get("thinking") or {"type": "disabled"})
        if "budget_tokens" in thinking:
            thinking["budgetTokens"] = thinking.pop("budget_tokens")
        controls["thinking"] = thinking
        return controls

    def resolve_model(self, body: dict[str, Any]) -> dict[str, Any]:
        return resolve_model(body.get("model"))

    def launch(self) -> dict[str, Any]:
        if self.fixture_mode:
            if self.fixture is None:
                raise ProviderError(503, "api_error", f"{PROVIDER_ID} has no fixture in this endpoint")
            check_worker()
            return {**self.fixture, "version": claude_version(self.fixture["exe"])}
        check_worker()
        return production_launch()

    def resume_account(self, launch: dict[str, Any]) -> str | None:
        home = launch.get("fixture_home") if self.fixture_mode else provider_core.account_home()
        if not isinstance(home, Path):
            return None
        identifiers = account_identifiers(home / ".claude.json")
        return account_id("anthropic", identifiers) if identifiers else None

    def expected_identity(self, model: dict[str, Any], launch: dict[str, Any]) -> dict[str, Any]:
        return expected_identity(model["selector"], launch["exe"])

    def identity_matches(self, served: Any, identity: Any) -> bool:
        return identity_matches(served, identity)

    def receipt_fields(
        self, session: Session, body: dict[str, Any], model: dict[str, Any], launch: dict[str, Any]
    ) -> dict[str, Any]:
        return {
            "claude_executable": str(launch["exe"]),
            "claude_pid": None,  # the native's pid, once the worker reports it
            "worker_pid": None,
            "native_pgid": None,
            "native_exit": None,
            "claude_executable_started": None,
            "node_executable": None,
            "sdk_version": None,
            "claude_code_version": None,
            "driver": "agent-sdk-streaming",
            "thinking": session.controls["thinking"],
            "builtin_tools": None,
            "steers": [],
            "pi_conversation": None,
            "pi_generation": None,
            "auth_failure": None,
            "worker_failure": None,
            # What native_env and the SDK options actually provide. The native keeps the user's own HOME and
            # Claude Code config folder, which hold its login; it gets a private working folder.
            "isolation": {
                "private_home": False,
                "private_config_dir": False,
                "private_cwd": True,
                "setting_sources": "",
                "builtin_tools": "off",
                "strict_mcp_config": True,
                "session_persistence": False,
                "auto_compact": "off",
            },
        }

    def status_fields(self, session: Session) -> dict[str, Any]:
        proc = session.proc
        return {
            "worker_pid": proc.pid if proc else None,
            "native_pid": session.extra.get("native_pid"),
            "conversation": session.pi_conversation,
            "generation": session.pi_generation,
            "rate_limit": session.receipt.get("rate_limit"),
        }

    # -- starting -----------------------------------------------------------------------------

    @staticmethod
    def _claim_lease(session: Session, state_dir: Path, claude_session_id: str) -> claude_resume.SessionLease | None:
        """Acquire the lease for `claude_session_id` and immediately transfer ownership to `session`."""
        lease = claude_resume.SessionLease.try_acquire(state_dir, claude_session_id)
        if lease is None:
            return None
        with session.lock:
            if session.closed:
                lease.release()
                return None
            previous = session.extra.get("resume_lease")
            session.extra["resume_lease"] = lease
        if previous is not None and previous is not lease:
            previous.release()
        return lease

    @staticmethod
    def _release_lease(session: Session) -> None:
        """Release and clear any resume lease owned by `session` (safe to call more than once)."""
        with session.lock:
            lease = session.extra.pop("resume_lease", None)
        if lease is not None:
            lease.release()

    def start(self, session: Session, body: dict[str, Any], launch: dict[str, Any], bridge: Any) -> None:
        servers = {}
        if bridge is not None:
            declare_result_size(bridge.tools_file)
            servers[MCP_SERVER] = {
                "type": "stdio",
                "command": sys.executable,
                "args": self.bridge_args(bridge.tools_file, bridge.socket_path),
            }
        # Pi's controls stay as requested, so a continuation still matches the session; the
        # SDK and the receipt get what the native will actually send for the resolved model.
        thinking = effective_thinking(
            session.controls["thinking"],
            self.expected_identity({"selector": session.receipt["selector"]}, launch)["value"],
        )
        session.receipt["thinking"] = thinking
        version = launch.get("version")
        session.receipt["claude_code_version"] = version
        system = system_text(body.get("system"))
        tools = session.receipt["tools_offered"]
        raw_messages = body.get("messages") or []

        # Decide whether this session may persist and whether an existing saved Claude session matches.
        may_persist = (
            resume_sessions_enabled()
            and not session.delegated
            and not session.one_shot
            and bool(session.pi_conversation)
        )
        account = self.resume_account(launch) if may_persist else None
        persist_session = False
        resuming = False
        claude_session_id: str | None = None
        resume_at: str | None = None
        system_digest: str | None = None
        tools_digest: str | None = None
        resume_reason = "disabled"
        prompt_messages: list[Any] = raw_messages
        cwd = session.dir / "cwd"

        try:
            if may_persist and account is not None and isinstance(version, str) and version:
                tool_defs = provider_core.request_tools(body)
                system_digest = claude_resume.digest_text(system)
                tools_digest = claude_resume.digest_tools(tool_defs)
                try:
                    stable_cwd = claude_resume.resume_cwd(session.provider.state_dir)
                except OSError as exc:
                    log(f"{session.id}: could not prepare session cwd for persistence: {exc}")
                    stable_cwd = None
                if stable_cwd is not None:
                    if not session.no_resume and session.pi_conversation is not None:
                        note = claude_resume.read_resume_note(session.provider.state_dir, session.pi_conversation)
                        request_info = claude_resume.ResumeRequest(
                            pi_conversation=session.pi_conversation,
                            normalized_messages=provider_core.normalized_messages(raw_messages),
                            model=session.requested,
                            selector=session.receipt["selector"],
                            effort=session.effort,
                            thinking=session.controls["thinking"],
                            system_digest=system_digest,
                            tools_digest=tools_digest,
                            account=account,
                            claude_code_version=version,
                            cwd=str(stable_cwd),
                        )
                        decision = claude_resume.match_resume_note(note, request_info)
                        resume_reason = decision.reason
                        if decision.resume and decision.claude_session_id and decision.resume_at:
                            tail = claude_resume.tail_after_normalized_prefix(raw_messages, decision.message_count)
                            if tail:
                                if self._claim_lease(session, session.provider.state_dir, decision.claude_session_id):
                                    resuming = True
                                    persist_session = True
                                    claude_session_id = decision.claude_session_id
                                    resume_at = decision.resume_at
                                    cwd = stable_cwd
                                    if len(tail) == 1:
                                        prompt_messages = tail
                                    else:
                                        merged: list[Any] = []
                                        for item in tail:
                                            merged.extend(provider_core.content_blocks(item))
                                        prompt_messages = [{"role": "user", "content": merged}]
                                else:
                                    resume_reason = "session-in-use"
                    else:
                        resume_reason = "fallback"
                    if not resuming:
                        candidate_id = str(uuid.uuid4())
                        if self._claim_lease(session, session.provider.state_dir, candidate_id):
                            persist_session = True
                            claude_session_id = candidate_id
                            cwd = stable_cwd
            if not persist_session:
                cwd.mkdir(mode=0o700)

            options: dict[str, Any] = {
                # The installed Claude Code. The worker refuses to start without it, so the SDK's
                # bundled binary cannot stand in.
                "pathToClaudeCodeExecutable": str(launch["exe"]),
                "model": session.receipt["selector"],
                "thinking": thinking,
                "tools": [],
                "strictMcpConfig": True,
                "mcpServers": servers,
                "permissionMode": "dontAsk",
                "persistSession": persist_session,
                "settingSources": [],
                "cwd": str(cwd),
                # The raw API events carry each request's own usage (message_start, message_delta).
                "includePartialMessages": True,
                "extraArgs": {"no-chrome": None, "disable-slash-commands": None},
            }
            if resuming and claude_session_id is not None:
                options["resume"] = claude_session_id
                if resume_at is not None:
                    options["resumeSessionAt"] = resume_at
            elif persist_session and claude_session_id is not None:
                options["sessionId"] = claude_session_id
            if session.effort:
                options["effort"] = session.effort
            if system:
                options["systemPrompt"] = system
            if tools:
                options["allowedTools"] = [MCP_PREFIX + t for t in tools]
            tool_wait = provider_core.PI_BACKSTOP_SECONDS if session.pi_conversation else session.provider.idle_timeout
            env = native_env(launch, self.fixture_mode, tool_wait=tool_wait, delegated=session.delegated)
            session.extra["secrets"] = secret_values(launch["env"])
            # The receipt writer removes these values from every receipt.
            provider_core.register_secrets(session.extra["secrets"])
            node = check_worker()
            with session.lock:
                if session.closed:
                    raise ProviderError(409, "invalid_request_error", "Pi canceled this request while it was starting")
                # `persistSession:false` does not cover tool output spills on a forced exit. Reserve the
                # native's exact per-run project so the endpoint can remove it, without changing sign-in.
                # Persisted sessions keep their project directory so Claude Code's saved transcript stays intact.
                project = ClaudeProject.reserve(Path(env["HOME"]), cwd) if (tools and not persist_session) else None
                if project is not None:
                    env[PROJECT_FD_ENV] = str(project.fd)
                session.receipt["isolation"]["session_persistence"] = persist_session
                session.receipt["resume"] = {
                    "attempted": resuming,
                    "reason": resume_reason,
                    "claude_session_id": claude_session_id if persist_session else None,
                    "resume_at": resume_at,
                }
                session.resuming = resuming
                session.extra["persist_session"] = persist_session
                session.extra["resuming"] = resuming
                session.extra["resume_output_seen"] = False
                session.extra["resume_no_fallback"] = False
                session.extra["resume_fallback_sent"] = False
                session.extra["last_assistant_uuid"] = None
                session.extra["claude_session_id"] = claude_session_id
                session.extra["claude_session_id_seen"] = None
                session.extra["resume_account"] = account
                session.extra["resume_version"] = version
                session.extra["resume_cwd"] = str(cwd)
                session.extra["resume_system_digest"] = system_digest
                session.extra["resume_tools_digest"] = tools_digest
                try:
                    with (session.dir / "worker.stderr").open("wb") as stderr:
                        # A fixed absolute Node with the package's own worker, and no shell.
                        session.proc = subprocess.Popen(  # noqa: S603  # nosec B603
                            [str(node), str(WORKER)],
                            cwd=str(cwd),
                            env=env,
                            stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE,
                            stderr=stderr,
                            pass_fds=(project.fd,) if project is not None else (),
                            start_new_session=True,
                        )
                except BaseException:
                    if project is not None:
                        project.release()
                    raise
                session.extra["claude_project"] = project
                session.receipt["worker_pid"] = session.proc.pid
                session.receipt["node_executable"] = str(node)
                session.native_reader = threading.Thread(target=self.read_stream, args=(session,), daemon=True)
                session.native_reader.start()
        except BaseException:
            if session.proc is None:
                self._release_lease(session)
            raise
        try:
            self.write(session, {"type": "start", "options": options})
            self.send_turn(session, session.prompt(prompt_messages))
        except ProviderError as exc:
            if resuming and not session.extra.get("resume_no_fallback"):
                raise provider_core.ResumeFailed(str(exc)) from exc
            raise

    def write(self, session: Session, message: dict[str, Any], quiet: bool = False) -> None:
        """One line to the worker's input. A failure is an error to Pi unless `quiet`."""
        proc = session.proc
        line = (json.dumps(message) + "\n").encode("utf-8")
        try:
            if proc is None or proc.stdin is None:
                raise OSError("the worker has no input")
            with session.stdin_lock:
                proc.stdin.write(line)
                proc.stdin.flush()
        except (OSError, ValueError) as exc:
            if quiet:
                return
            # A worker that ends itself says why on its output. Let that already-written line arrive, because the closed
            # pipe names no cause.
            reader = session.native_reader
            if reader is not None and reader is not threading.current_thread():
                reader.join(2)
            with session.lock:
                said = session.extra.get("worker_failure")
            raise ProviderError(500, "api_error", said or f"the Claude worker did not take the message: {exc}") from exc

    def send_turn(self, session: Session, text: Any) -> None:
        with session.lock:
            session.extra["last_assistant_uuid"] = None
        self.write(session, {"type": "user", "text": text, "uuid": str(uuid.uuid4())})

    def send_steer(self, session: Session, text: Any) -> dict[str, Any]:
        """Queue a user message while the native waits for its held tool calls, so it folds the
        message into the turn where the results arrive. The calls are answered only after
        Claude Code has said the message is taken in. If it has not said so within
        STEER_ACK_SECONDS, or said anything else, the message may still be waiting somewhere
        ahead of the native, so the request fails (the core then ends the session before it
        answers the calls) and the message is never sent again."""
        message_uuid = str(uuid.uuid4())
        slot: dict[str, Any] = {"event": threading.Event(), "state": None}
        with session.lock:
            session.extra.setdefault("acks", {})[message_uuid] = slot
        try:
            self.write(
                session,
                {
                    "type": "user",
                    "text": text,
                    "uuid": message_uuid,
                    "priority": "next",
                },
            )
            slot["event"].wait(STEER_ACK_SECONDS)
        finally:
            with session.lock:
                session.extra.get("acks", {}).pop(message_uuid, None)
        state = slot["state"]
        if state not in STEER_TAKEN:
            # 409, as for a request that arrives after Pi canceled it: Pi retries a 5xx or a
            # timeout on its own, and a retry would send the turn again.
            seen = "no answer" if state is None else scrub(state, limit=20)
            raise ProviderError(
                409,
                "invalid_request_error",
                f"Claude Code did not confirm the steering message ({seen}), so the provider"
                " stopped the session and left the held tool calls unanswered. The message"
                " was not delivered and nothing was retried. Send it again as a new request.",
            )
        return {"uuid": message_uuid, "acknowledged": state}

    def turn_finished(self, session: Session, accepted: list[Any]) -> None:
        """Record the finished answer in the state folder so a new process can resume this Claude session."""
        if (
            not accepted
            or session.delegated
            or session.one_shot
            or not session.pi_conversation
            or not resume_sessions_enabled()
        ):
            return
        with session.lock:
            if not session.extra.get("persist_session"):
                return
            claude_session_id = session.extra.get("claude_session_id")
            seen_session_id = session.extra.get("claude_session_id_seen")
            resume_at = session.extra.get("last_assistant_uuid")
            account = session.extra.get("resume_account")
            version = session.extra.get("resume_version")
            cwd = session.extra.get("resume_cwd")
            system_digest = session.extra.get("resume_system_digest")
            tools_digest = session.extra.get("resume_tools_digest")
            selector = session.receipt.get("selector")
        if (
            not claude_resume.is_uuid(claude_session_id)
            or not claude_resume.is_uuid(resume_at)
            or not isinstance(account, str)
            or not account
            or not isinstance(version, str)
            or not version
            or not isinstance(cwd, str)
            or not cwd
            or not isinstance(system_digest, str)
            or not isinstance(tools_digest, str)
            or not isinstance(selector, str)
        ):
            return
        if isinstance(seen_session_id, str) and seen_session_id and seen_session_id != claude_session_id:
            return
        note = claude_resume.build_resume_note(
            claude_resume.ResumeRequest(
                pi_conversation=session.pi_conversation,
                normalized_messages=accepted,
                model=session.requested,
                selector=selector,
                effort=session.effort,
                thinking=session.controls["thinking"],
                system_digest=system_digest,
                tools_digest=tools_digest,
                account=account,
                claude_code_version=version,
                cwd=cwd,
            ),
            claude_session_id=str(claude_session_id),
            resume_at=str(resume_at),
        )
        claude_resume.write_resume_note(session.provider.state_dir, note)

    def can_fallback_resume(self, session: Session) -> bool:
        return self._should_fallback_resume(session)

    def _should_fallback_resume(self, session: Session) -> bool:
        with session.lock:
            if (
                not session.extra.get("resuming")
                or session.extra.get("resume_output_seen")
                or session.extra.get("resume_no_fallback")
                or session.extra.get("resume_fallback_sent")
                or session.closed
                or session.ending is not None
            ):
                return False
            session.extra["resume_fallback_sent"] = True
            return True

    # -- ending -------------------------------------------------------------------------------

    def stop_process(self, session: Session, outcome: str) -> None:
        """End the worker, then the native if it is still there. The worker ends the native's
        group itself on `close`; the endpoint does not rely on that."""
        try:
            proc = session.proc
            if proc is None:
                return
            if outcome in self.stop_before_release:
                self.write(session, {"type": "interrupt"}, quiet=True)
            self.write(session, {"type": "close"}, quiet=True)
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except (OSError, ValueError):
                pass
            try:
                proc.wait(timeout=WORKER_STOP_SECONDS)
            except subprocess.TimeoutExpired:
                kill_group(proc)
            pid = session.extra.get("native_pid")
            if pid is not None and not session.extra.get("native_exited"):
                gone = end_group(pid)
                with session.lock:
                    session.receipt["native_gone"] = gone
            project = session.extra.pop("claude_project", None)
            if project is not None:
                project.release()
        finally:
            self._release_lease(session)

    def close_session(self, session: Session, outcome: str) -> None:
        self._release_lease(session)

    def fail(
        self, session: Session, message: str, outcome: str, detail: str, fields: dict[str, Any] | None = None
    ) -> None:
        """A failed turn: an error to Pi if a turn is running, else the session just ends. `fields` are the failure's
        facts, carried on the error beside its message."""
        if outcome in NO_RESUME_FALLBACK_OUTCOMES:
            with session.lock:
                session.extra["resume_no_fallback"] = True
        elif self._should_fallback_resume(session):
            with session.lock:
                session.extra["worker_failure"] = message
            session.queue.put(("resume-failed", message))
            return
        with session.lock:
            session.extra["worker_failure"] = message
            idle = session.state == "idle"
        if idle:
            threading.Thread(target=session.close, args=(outcome, detail), daemon=True).start()
            return
        failure: dict[str, Any] = {"message": message, "outcome": outcome, "detail": detail}
        if fields:
            failure["fields"] = fields
        session.queue.put(("fail", failure))

    def fail_at_limit(self, session: Session, text: str, detail: str) -> None:
        """Claude Code refused the request at a used-up limit: the error says which limit, when it resets and what
        became of usage credits, and carries those facts as fields."""
        with session.lock:
            info = session.extra.get("rate_limit")
        fields = limit_refusal(info if isinstance(info, dict) else None)
        message = limit_refusal_message(fields, text, session.extra.get("secrets") or ())
        self.fail(session, message, "usage-limit", detail, fields)

    # -- the worker's output ------------------------------------------------------------------

    def worker_event(self, session: Session, event: dict[str, Any]) -> None:
        name = event.get("event")
        secrets = session.extra.get("secrets") or ()
        with session.lock:
            receipt = session.receipt
            if name == "ready":
                receipt["sdk_version"] = event.get("sdk_version")
            elif name == "account":
                receipt["account"] = {
                    k: event.get(k) for k in ("subscription", "api_provider", "api_key_source", "token_source")
                }
                receipt["account_models"] = event.get("models")
            elif name == "native":
                pid = event.get("pid")
                session.extra["native_pid"] = pid if isinstance(pid, int) else None
                session.extra["native_exited"] = False
                receipt["claude_pid"] = session.extra["native_pid"]
                receipt["native_pgid"] = event.get("pgid")
                receipt["claude_executable_started"] = event.get("executable")
            elif name == "tools":
                receipt["tools_ready"] = {"waited_ms": event.get("waited_ms"), "servers": event.get("servers")}
            elif name == "stderr":
                text = event.get("text")
                if isinstance(text, str) and text:
                    # Kept scrubbed as it arrives and redacted again when the receipt is written (provider_core.Tail).
                    provider_core.keep_stderr(session, text)
            elif name == "native-exit":
                session.extra["native_exited"] = True
                receipt["native_exit"] = {
                    "code": event.get("code"),
                    "signal": event.get("signal"),
                }
        if name == "error":
            kind = scrub(event.get("class") or "sdk", limit=20)
            reason = scrub(event.get("reason"), secrets)
            auth = kind == "auth"
            if kind == "tools":
                with session.lock:
                    session.receipt["tools_missing"] = reason
                self.fail(session, f"{PROVIDER_ID} stopped before any request: {reason}", "tools-missing", reason)
                return
            if auth or kind == "billing":
                with session.lock:
                    seen_account = session.receipt.get("account")
                if auth or (isinstance(seen_account, dict) and missing_subscription_sign_in(seen_account)):
                    meta = read_sign_in_metadata(fixture_mode=self.fixture_mode)
                    if isinstance(meta.get("loginEnded"), str):
                        ended_msg = login_ended_message(meta, command=True)
                        with session.lock:
                            session.receipt["auth_failure"] = {
                                "code": "login_ended",
                                "message": meta["loginEnded"],
                            }
                        self.fail(session, ended_msg, "auth-failed", f"loginEnded: {meta['loginEnded']}")
                        return
            if kind == "billing":
                with session.lock:
                    session.receipt["billing_stop"] = reason
                self.fail(session, f"{PROVIDER_ID} stopped before any request: {reason}", "billing-stop", reason)
                return
            with session.lock:
                session.receipt["worker_failure"] = {"class": kind, "reason": reason}
                if auth:
                    session.receipt["auth_failure"] = {
                        "code": "worker",
                        "message": reason,
                    }
            self.fail(
                session,
                (
                    "Claude Code reported an authentication failure; the provider ended the"
                    f" session and the next request signs in again: {reason}"
                    if auth
                    else f"the Claude Code session failed ({kind}): {reason}"
                ),
                "auth-failed" if auth else "worker-failed",
                f"worker {kind}: {reason}",
            )

    def api_retry(self, session: Session, event: dict[str, Any]) -> None:
        """Claude Code is about to retry a refused model request (up to ten times, over minutes; Pi shows each
        retry as a notice on its status line). A passing failure is left to those retries. A sign-in refused again
        after Claude Code's own renewal (its first retry), or a used-up allowance, cannot pass by waiting: the turn
        ends now."""
        attempt = event.get("attempt")
        error = event.get("error")
        with session.lock:
            retries = session.receipt.setdefault("api_retries", [])
            if isinstance(retries, list) and len(retries) < 20:
                retries.append({"attempt": attempt, "status": event.get("error_status"), "error": error})
            used_up = session.extra.get("rate_limit_status") == "rejected"
        if error in AUTH_ERRORS and isinstance(attempt, int) and attempt >= 2:
            with session.lock:
                session.receipt["auth_failure"] = {"code": error, "message": f"refused on {attempt} attempts"}
            self.fail(
                session,
                f"Claude Code's sign-in was refused ({error}); the provider ended the session. Sign in again:"
                " run `claude` in a terminal and use /login, then send again",
                "auth-failed",
                f"api_retry {error} attempt {attempt}",
            )
        elif error == "rate_limit" and used_up:
            self.fail_at_limit(session, "rate_limit", f"api_retry rate_limit attempt {attempt}")
        else:
            # A passing failure: Pi hears the attempt, so its status line can say that Claude Code is retrying.
            progress = {
                key: event.get(key)
                for key in ("attempt", "max_retries", "retry_delay_ms", "error_status")
                if isinstance(event.get(key), int) and not isinstance(event.get(key), bool)
            }
            if isinstance(error, str):
                progress["error"] = scrub(error, session.extra.get("secrets") or (), limit=40)
            with session.lock:
                session.extra["resume_output_seen"] = True
            session.queue.put(("progress", progress))

    def read_stream(self, session: Session) -> None:
        """The worker's output (the SDK's messages, and its own events), as neutral events."""
        proc = session.proc
        if proc is None or proc.stdout is None:
            return
        secrets = session.extra.get("secrets") or ()
        usage: dict[str, Any] = {}
        tool_ids: list[Any] = []
        stream_message_id = None
        streamed_types: set[Any] = set()
        open_blocks: dict[Any, Any] = {}
        for raw in proc.stdout:
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if kind == "worker":
                self.worker_event(session, event)
            elif kind == "rate_limit_event":
                info = rate_limit_info(event.get("rate_limit_info"))
                if info is not None:
                    with session.lock:
                        session.extra["rate_limit_status"] = info.get("status")
                        session.extra["rate_limit"] = info
                        # Recorded before a stop below can end the turn and write the receipt.
                        session.receipt["rate_limit"] = dict(info)
                    note_extra_usage(info)
                    if overage_possible(info):
                        note_overage(True)
                        session.overage_shown()
                    if ran_on_credits(info):
                        limit = spent_limit(info, session.requested, time.time())
                        note_spent(limit)
                        session.paid_use_shown({"limit": limit["limit"], "resetAt": limit["resetAt"]})
                    session.queue.put(("rate-limit", info))
            elif kind == "command_lifecycle":
                with session.lock:
                    slot = (session.extra.get("acks") or {}).get(event.get("command_uuid"))
                if slot is not None:
                    slot["state"] = slot["state"] or event.get("state")
                    slot["event"].set()
            elif kind == "system" and event.get("subtype") == "init":
                # An init event without a tools list records no tools.
                listed = event.get("tools")
                tools = listed if isinstance(listed, list) else []
                with session.lock:
                    session.receipt["init_model"] = event.get("model")
                    session.receipt["init_tools"] = tools
                    session.receipt["claude_code_version"] = event.get("claude_code_version")
                    session.receipt["builtin_tools"] = [t for t in tools if not str(t).startswith("mcp__")]
                    if isinstance(event.get("session_id"), str):
                        session.extra["claude_session_id_seen"] = event["session_id"]
            elif kind == "system" and event.get("subtype") == "api_retry":
                self.api_retry(session, event)
            elif kind == "system" and event.get("subtype") == "compact_boundary":
                metadata = event.get("compact_metadata")
                detail = (
                    f"compact_boundary {json.dumps(metadata, sort_keys=True)}"
                    if isinstance(metadata, dict)
                    else "compact_boundary"
                )
                with session.lock:
                    session.receipt["compaction"] = metadata if isinstance(metadata, dict) else {}
                self.fail(
                    session,
                    "Claude Code compacted the conversation, so its history no longer"
                    " matches Pi's; the provider ended the session",
                    "compacted",
                    detail,
                )
            elif kind == "assistant":
                message = event.get("message") or {}
                model = message.get("model")
                if isinstance(model, str) and model != SYNTHETIC_MODEL:
                    with session.lock:
                        session.served_model = model
                        models = session.receipt["assistant_models"]
                        if model not in models:
                            models.append(model)
                error = event.get("error")
                if isinstance(error, str):
                    # The turn's error result follows; the message text is the error's own.
                    with session.lock:
                        session.extra["assistant_error"] = error
                    continue
                if (
                    model != SYNTHETIC_MODEL
                    and event.get("parent_tool_use_id") is None
                    and claude_resume.is_uuid(event.get("uuid"))
                ):
                    with session.lock:
                        session.extra["last_assistant_uuid"] = event["uuid"]
                for block in message.get("content") or []:
                    if not isinstance(block, dict):
                        continue
                    block_type = block.get("type")
                    # SDK assistant messages repeat completed blocks after their partial
                    # events. Keep the completed-only fallback, but never repeat a stream.
                    if message.get("id") == stream_message_id and block_type in streamed_types:
                        continue
                    if block_type == "text" and block.get("text"):
                        with session.lock:
                            session.extra["resume_output_seen"] = True
                        session.queue.put(("text", block["text"]))
                        session.queue.put(("block-end", None))
                    elif block_type == "thinking":
                        with session.lock:
                            session.extra["resume_output_seen"] = True
                        session.queue.put(("thinking", block.get("thinking", "")))
                        if block.get("signature"):
                            session.queue.put(("signature", block["signature"]))
                        session.queue.put(("block-end", None))
            elif kind == "stream_event":
                raw_event = event.get("event")
                api_event = raw_event if isinstance(raw_event, dict) else {}
                api_kind = api_event.get("type")
                if api_kind == "message_start":
                    raw_message = api_event.get("message")
                    message = raw_message if isinstance(raw_message, dict) else {}
                    usage = merged_usage({}, message.get("usage"))
                    stream_message_id = message.get("id")
                    with session.lock:
                        session.receipt.setdefault("native_requests", {})[str(stream_message_id)] = dict(usage)
                    streamed_types.clear()
                    open_blocks.clear()
                    model = message.get("model")
                    if isinstance(model, str) and model != SYNTHETIC_MODEL:
                        with session.lock:
                            session.served_model = model
                    tool_ids = []
                    session.queue.put(("usage", dict(usage), stream_message_id))
                elif api_kind == "content_block_start":
                    raw_block = api_event.get("content_block")
                    block = raw_block if isinstance(raw_block, dict) else {}
                    block_type = block.get("type")
                    if block_type == "tool_use":
                        with session.lock:
                            session.extra["resume_output_seen"] = True
                        tool_ids.append(block.get("id"))
                    elif block_type in ("text", "thinking"):
                        with session.lock:
                            session.extra["resume_output_seen"] = True
                        open_blocks[api_event.get("index")] = block_type
                        streamed_types.add(block_type)
                        session.queue.put((block_type, block.get(block_type, "")))
                        if block_type == "thinking" and block.get("signature"):
                            session.queue.put(("signature", block["signature"]))
                elif api_kind == "content_block_delta":
                    delta = api_event.get("delta") or {}
                    block_type = open_blocks.get(api_event.get("index"))
                    delta_type = delta.get("type")
                    field = {
                        "text_delta": "text",
                        "thinking_delta": "thinking",
                        "signature_delta": "signature",
                    }.get(delta_type if isinstance(delta_type, str) else "")
                    if field and (field == block_type or (field == "signature" and block_type == "thinking")):
                        session.queue.put((field, delta.get(field, "")))
                elif api_kind == "content_block_stop":
                    if open_blocks.pop(api_event.get("index"), None) is not None:
                        session.queue.put(("block-end", None))
                elif api_kind == "message_delta":
                    usage = merged_usage(usage, api_event.get("usage"))
                    with session.lock:
                        session.receipt.setdefault("native_requests", {})[str(stream_message_id)] = dict(usage)
                    session.queue.put(("usage", dict(usage), stream_message_id))
                    # A tool call is handed to Pi once its request's final usage is known. By then every call the
                    # request made is known too, so the response need not wait for more.
                    if tool_ids:
                        session.queue.put(("asked", list(tool_ids)))
                    for tool_id in tool_ids:
                        session.queue.put(("seen", tool_id))
            elif kind == "result":
                self.result(session, event, secrets)
        exit_code = proc.wait()
        if self._should_fallback_resume(session):
            session.queue.put(("resume-failed", f"Claude Code exited ({exit_code}) while resuming"))
        else:
            session.queue.put(("exit", exit_code))

    def result(self, session: Session, event: dict[str, Any], secrets: Any) -> None:
        errored = bool(event.get("is_error")) or event.get("subtype") != "success"
        queued = event.get("queued_turn_count")
        with session.lock:
            session.receipt["result"] = {
                "subtype": event.get("subtype"),
                "is_error": event.get("is_error"),
                "num_turns": event.get("num_turns"),
                "usage": event.get("usage"),
                "model_usage": event.get("modelUsage"),
                "terminal_reason": event.get("terminal_reason"),
                "queued_turn_count": queued,
            }
            assistant_error = session.extra.pop("assistant_error", None)
        if errored:
            # The whole (scrubbed) text goes to the core, which gives Pi one line and logs the rest.
            text = scrub(event.get("result") or event.get("subtype") or "error", secrets, limit=ERROR_TEXT_CHARS)
            short = scrub(text, secrets)  # receipts stay bounded
            with session.lock:
                selector = session.receipt.get("selector")
                sent = session.receipt.get("thinking")
            if (
                isinstance(selector, str)
                and isinstance(sent, dict)
                and sent.get("type") == "disabled"
                and THINKING_REFUSAL.search(text)
            ):
                if remember_thinking_required(selector):
                    message = (
                        f"Claude Code's model {selector} cannot turn thinking off; the provider now sends adaptive"
                        " thinking for it, so send again"
                    )
                else:
                    message = (
                        f"Claude Code's model {selector} cannot turn thinking off, and the provider could not save"
                        " that in its state folder; choose a thinking level above off and send again"
                    )
                self.fail(session, message, "thinking-required", short)
                return
            if assistant_error in AUTH_ERRORS:
                with session.lock:
                    session.receipt["auth_failure"] = {
                        "code": assistant_error,
                        "message": short,
                    }
                self.fail(
                    session,
                    "Claude Code reported an authentication failure"
                    f" ({assistant_error}); the provider ended the session and the next"
                    f" request signs in again: {text}",
                    "auth-failed",
                    f"{assistant_error}: {short}",
                )
                return
            with session.lock:
                used_up = session.extra.get("rate_limit_status") == "rejected"
            if used_up:
                # Claude Code rejected the request because a limit of the plan is used up. Say which, and
                # "quota exceeded", which Pi never retries, whatever status code the text names.
                self.fail_at_limit(session, text, short)
                return
            self.fail(
                session,
                f"Claude Code ended the turn with an error: {text}",
                "error",
                short,
            )
        elif isinstance(queued, int) and not isinstance(queued, bool) and queued > 0:
            # A message queued while a tool call was held did not fold into this turn and is
            # its own turn, whose result follows. Pi's response goes on until then.
            return
        else:
            with session.lock:
                if isinstance(event.get("session_id"), str):
                    session.extra["claude_session_id_seen"] = event["session_id"]
                session.extra["resume_output_seen"] = True
            session.queue.put(("end", None))
