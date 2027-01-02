#!/usr/bin/env python3
"""The shared core's endpoint with a fake connector that drives tests/core/fake_cli.py.

    fake_endpoint.py serve --fixture ROOT --state-dir D --session-root R --ready-file F [...]

ROOT holds `.fake-cli-fixture`, `{"log": PATH}`: the file where the fake CLI records each prompt it receives.
Beside PATH, a test may put `<log>.overage`, `{"canCover": bool, "observedAt": seconds}`, the connector's overage
reading, and `<log>.overage-at-handoff`, which makes the connector see overage become possible as it hands Pi the
next tool call, and `<log>.refuse-at-start`, which makes the connector refuse a request that forbids overage as it
starts the CLI, before the first prompt, and `<log>.paid`, `{"model": ID or null, "limit": NAME, "resetAt": TIME}`,
the used-up limit that makes that model's requests (every model's when null) run on paid credits.
`<log>.resume` makes each CLI start take its next line, as a connector that resumes saved conversations would meet it:
`raise` and `queue` are a resume that fails before any output, told in the connector's two ways, and `after-call` is
one that hands Pi a tool call and fails when the result is there.
FAKE_NO_ATTESTATION=1 leaves out the /status field that says the endpoint enforces X-Pi-Subscription-No-Overage.
The connector uses the core's defaults wherever it can, so the tests exercise the core, not a CLI's wiring.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from collections.abc import Iterable, Iterator
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
CORE = HERE.parents[1] / "endpoint" / "core"
sys.path.insert(0, str(CORE))

import provider_core  # noqa: E402
from provider_core import Connector, ProviderError, Session, keep_stderr  # noqa: E402

MODEL = "fake-model"
FAKE_CLI = HERE / "fake_cli.py"


def entry(model_id: str) -> dict[str, Any]:
    return {"id": model_id, "name": "Fake model", "contextWindow": 100_000, "maxTokens": 1000}


RESUME_ERROR = "the saved conversation is gone"


def next_resume(path: Path) -> str | None:
    """The next line of a `<log>.resume` file, taken from it; None when there is none left."""
    if not path.is_file():
        return None
    first, *rest = path.read_text().split()
    if rest:
        path.write_text("\n".join(rest))
    else:
        path.unlink()
    return first


def cli_events(session: Session, lines: Iterable[bytes]) -> Iterator[dict[str, Any]]:
    """The CLI's events. An `after-call` resume fails at a tool turn's second model request, which begins with the
    call's result."""
    for raw in lines:
        event = json.loads(raw)
        if session.extra.get("resume_fails_after_call") and str(event.get("id", "")).endswith("-b"):
            session.queue.put(("resume-failed", RESUME_ERROR))
            return
        yield event


class FakeConnector(Connector):
    provider_id = provider_core.PROVIDER_ID
    label = "the fake CLI"
    session_prefix = "fake-"
    receipt_schema = "fake.receipt.v1"
    later_turns = True
    conversation_control = True
    concurrent_calls = "read-only"
    tool_use_id_key = "claudecode/toolUseId"
    fixture_marker = ".fake-cli-fixture"
    stop_before_release = ("canceled", "superseded", "replaced", "client-disconnected", "reaped", "owner-gone")

    def load_fixture(self, folder: Path) -> dict[str, Any] | None:
        value = provider_core.read_marker(folder, self.fixture_marker)
        return None if value is None else {"log": str(value["log"])}

    def models(self) -> tuple[Any, ...]:
        return (MODEL,)

    def seed_models(self) -> list[dict[str, Any]]:
        return [entry(MODEL)]

    def fetch_models(self) -> list[dict[str, Any]]:
        return [entry(MODEL), entry("fake-model-2")]

    def usage(self) -> dict[str, Any]:
        return {
            "plan": "Example plan",
            "accountIdentity": {"namespace": "example", "identifiers": ["member-é", "organization-a"]},
            "rows": [{"id": "weekly", "windowMinutes": 10080, "usedPercent": 12, "models": None}],
            "pools": [
                {"pool": self.provider_id, "label": "Example", "weekly": {"usedPercent": 12, "resetAt": None}},
                {
                    "pool": f"{self.provider_id}-small",
                    "label": "Example é",
                    "within": self.provider_id,
                    "models": [MODEL],
                    "floor": 50.0,
                    "weekly": {"usedPercent": 15.25, "resetAt": "2030-01-01T00:00:00Z"},
                    "windows": [{"minutes": 300.0, "usedPercent": 1e-7, "resetAt": None}],
                    "extraUsage": False,
                },
            ],
        }

    def subscription_account(self) -> str | None:
        if self.fixture is None:
            return None
        probe = Path(self.fixture["log"]).with_suffix(".proof")
        if probe.is_file():
            raise ProviderError(503, "api_error", "The sign-in is unavailable.")
        probe.touch()
        return "example:00000000000000000000000000000000"

    def overage(self) -> tuple[bool, float] | None:
        if self.fixture is None:
            return None
        try:
            reading = json.loads(Path(self.fixture["log"]).with_suffix(".overage").read_text())
        except (OSError, ValueError):
            return None
        return reading["canCover"], reading["observedAt"]

    def paid_use(self, model: Any) -> dict[str, Any] | None:
        if self.fixture is None:
            return None
        try:
            spent = json.loads(Path(self.fixture["log"]).with_suffix(".paid").read_text())
        except (OSError, ValueError):
            return None
        if spent["model"] not in (None, model):
            return None
        return {"limit": spent["limit"], "resetAt": spent["resetAt"]}

    def before_output(self, session: Session, context: Any = None) -> None:
        if self.fixture is None:
            return
        marker = Path(self.fixture["log"]).with_suffix(".overage-at-handoff")
        # The fake CLI's CMD:TOOL sends no text before its call, so its first output is the call's handoff.
        if marker.is_file():
            marker.unlink()
            session.overage_shown()

    def stop_process(self, session: Session, outcome: str) -> None:
        # The receipt says whether cleanup released the held calls before it stopped the CLI.
        session.receipt["fake_released_before_stop"] = bool(session.receipt.get("released_calls"))
        super().stop_process(session, outcome)

    def resolve_model(self, body: dict[str, Any]) -> dict[str, Any]:
        refused = str(body.get("model") or "")
        if refused.startswith("refuse:"):
            # A connector's refusal that quotes the request: the text after "refuse:" is the whole message.
            raise ProviderError(400, "invalid_request_error", refused[len("refuse:") :])
        if body.get("model") != MODEL:
            raise ProviderError(400, "invalid_request_error", f"no model {body.get('model')!r}")
        return {"selector": MODEL, "identity": {"value": MODEL}}

    def launch(self) -> dict[str, Any]:
        if self.fixture is None:
            raise ProviderError(503, "api_error", "no fixture")
        return {"exe": sys.executable, "auth": "fixture", "env": {}, "log": self.fixture["log"]}

    def identity_matches(self, served: Any, identity: Any) -> bool:
        return bool(served == identity.get("value"))

    def replay_tool_name(self, name: str) -> str:
        return f"the tool fake__{name}"

    def more_parallel_tools(self) -> frozenset[str]:
        return frozenset(filter(None, os.environ.get("FAKE_PARALLEL_TOOLS", "").split(",")))

    def start(self, session: Session, body: dict[str, Any], launch: dict[str, Any], bridge: Any) -> None:
        if session.no_overage and Path(launch["log"]).with_suffix(".refuse-at-start").is_file():
            raise provider_core.NoOverageRefused("noOveragePossible")
        resume = next_resume(Path(launch["log"]).with_suffix(".resume"))
        if resume == "raise":
            raise provider_core.ResumeFailed(RESUME_ERROR)
        session.resuming = resume is not None
        if resume == "queue":
            session.queue.put(("resume-failed", RESUME_ERROR))
            return
        session.extra["resume_fails_after_call"] = resume == "after-call"
        argv = [sys.executable, str(FAKE_CLI), launch["log"]]
        if bridge is not None:
            argv += ["--mcp", sys.executable, *self.bridge_args(bridge.tools_file, bridge.socket_path)]
        session.proc = subprocess.Popen(  # nosec B603
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True
        )
        threading.Thread(target=self.read_stderr, args=(session,), daemon=True).start()
        session.served_model = MODEL
        session.receipt["assistant_models"].append(MODEL)
        threading.Thread(target=self.read, args=(session,), daemon=True).start()
        self.send_turn(session, session.prompt(body.get("messages") or []))

    def read_stderr(self, session: Session) -> None:
        proc = session.proc
        if proc is None or proc.stderr is None:
            return
        for raw in proc.stderr:
            keep_stderr(session, raw)

    def send_turn(self, session: Session, text: Any) -> None:
        proc = session.proc
        if proc is None or proc.stdin is None:
            raise ProviderError(500, "api_error", "the fake CLI has no input")
        with session.stdin_lock:
            proc.stdin.write((json.dumps({"text": text}) + "\n").encode())
            proc.stdin.flush()

    def read(self, session: Session) -> None:
        proc = session.proc
        if proc is None or proc.stdout is None:
            return
        for event in cli_events(session, proc.stdout):
            kind = event.get("type")
            if kind == "text":
                session.queue.put(("text", event["text"]))
            elif kind in ("usage", "consumed"):
                session.queue.put((kind, event["usage"], event["id"]))
            elif kind == "context-usage":
                session.queue.put(("context-usage", event["usage"]))
            elif kind == "seen":
                session.queue.put(("seen", event["id"]))
            elif kind == "end":
                session.queue.put(("end", None))
            elif kind in ("progress", "rate-limit"):
                session.queue.put((kind, event["info"]))
            elif kind == "paid":
                session.paid_use_shown(event["spent"])
            elif kind == "overage":
                session.overage_shown()
            elif kind == "fail":
                failure = {"message": event["message"], "outcome": "error", "detail": "fake"}
                if isinstance(event.get("fields"), dict):
                    failure["fields"] = event["fields"]
                session.queue.put(("fail", failure))
        session.queue.put(("exit", proc.wait()))


def connector_from_env() -> FakeConnector:
    """The fake connector, with long results in parts when FAKE_RESULT_PART_CHARS is set, a reload budget when
    FAKE_REPLAY_BUDGET is set, and a concurrency mode when FAKE_CONCURRENT_CALLS is set. FAKE_PARALLEL_TOOLS names
    more tools whose calls may run together, separated by commas."""
    connector = FakeConnector()
    if os.environ.get("FAKE_RESULT_PART_CHARS"):
        connector.result_part_chars = int(os.environ["FAKE_RESULT_PART_CHARS"])
    if os.environ.get("FAKE_REPLAY_BUDGET"):
        connector.replay_budget_bytes = int(os.environ["FAKE_REPLAY_BUDGET"])
    if os.environ.get("FAKE_CONCURRENT_CALLS"):
        connector.concurrent_calls = os.environ["FAKE_CONCURRENT_CALLS"]
    return connector


def watch_fixture_owner(owner: int, provider: provider_core.Provider, server: provider_core.Server) -> None:
    """A test can own an endpoint past the lifetime of the start supervisor that launched it."""
    while not provider.stopping.wait(0.5):
        try:
            os.kill(owner, 0)
        except ProcessLookupError:
            server.shutdown()
            return


if __name__ == "__main__":
    if owner := os.environ.get("FAKE_OWNER_PID"):
        provider_core.watch_parent = partial(watch_fixture_owner, int(owner))
    # FAKE_CODE_DIGEST stands for other endpoint code than the files on disk, as an endpoint started before an update
    # reports it, so a test can have the extension replace it.
    if os.environ.get("FAKE_NO_ATTESTATION"):
        status = provider_core.Provider.status

        def status_without_attestation(self: provider_core.Provider) -> dict[str, Any]:
            answer = status(self)
            answer.pop("no_overage_enforced", None)
            return answer

        provider_core.Provider.status = status_without_attestation  # type: ignore[method-assign]
    if os.environ.get("FAKE_CODE_DIGEST"):
        provider_core.code_digest = lambda root=provider_core.PACKAGE_ROOT: os.environ["FAKE_CODE_DIGEST"]
    if sys.argv[1:2] == ["usage"] and (computer := os.environ.get("FAKE_USAGE_COMPUTER")):
        with patch("socket.gethostname", return_value=computer):
            raise SystemExit(provider_core.main(sys.argv[1:], [connector_from_env()]))
    raise SystemExit(provider_core.main(sys.argv[1:], [connector_from_env()]))
