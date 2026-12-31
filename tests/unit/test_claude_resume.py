"""Table tests for the Claude session resume matching rule, note storage, and per-session locks."""

from __future__ import annotations

import contextlib
import copy
import fcntl
import http.client
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "endpoint"), str(ROOT / "endpoint" / "core")]

from unittest import mock  # noqa: E402

import claude_connector  # noqa: E402
import claude_resume  # noqa: E402
import provider_core  # noqa: E402
import usage_files  # noqa: E402

from tests.core.support import TOOLS as CORE_TOOLS  # noqa: E402
from tests.core.support import Response, bound  # noqa: E402
from tests.core.support import user as core_user  # noqa: E402
from tests.core.temp_folders import scratch_folder, scratch_socket_folder  # noqa: E402

CLAUDE_ID = "11111111-2222-4333-8444-555555555555"
RESUME_AT = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
ACCOUNT = "anthropic:0123456789abcdef0123456789abcdef"
OTHER_ACCOUNT = "anthropic:fedcba9876543210fedcba9876543210"
SYSTEM_PROMPT = "You are a helpful assistant."
TOOLS = [
    {
        "name": "read",
        "description": "Read a file",
        "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}},
    }
]


def _user(text: str) -> dict[str, Any]:
    return {"role": "user", "content": [{"type": "text", "text": text}]}


def _assistant(text: str) -> dict[str, Any]:
    return {"role": "assistant", "content": [{"type": "text", "text": text}]}


def _tool_use(call_id: str, name: str, args: dict[str, Any]) -> dict[str, Any]:
    return {"role": "assistant", "content": [{"type": "tool_use", "id": call_id, "name": name, "input": args}]}


def _tool_result(call_id: str, text: str) -> dict[str, Any]:
    return {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call_id, "content": text}]}


def _base_pair() -> tuple[dict[str, Any], claude_resume.ResumeRequest]:
    noted_raw = [
        _user("First question"),
        _tool_use("toolu_1", "read", {"path": "a.txt"}),
        _tool_result("toolu_1", "hello"),
        _assistant("The file says hello."),
    ]
    noted_norm = provider_core.normalized_messages(noted_raw)
    incoming_raw = [*noted_raw, _user("Follow-up question")]
    incoming_norm = provider_core.normalized_messages(incoming_raw)
    note: dict[str, Any] = {
        "schema": claude_resume.RESUME_SCHEMA,
        "pi_conversation": "pi-conv-1",
        "claude_session_id": CLAUDE_ID,
        "resume_at": RESUME_AT,
        "cwd": "/var/state/session-cwd",
        "message_count": len(noted_norm),
        "messages_digest": claude_resume.digest_messages(noted_norm),
        "model": "claude-opus-5-6",
        "selector": "claude-opus-5-6",
        "effort": "high",
        "thinking": {"type": "adaptive"},
        "system_digest": claude_resume.digest_text(SYSTEM_PROMPT),
        "tools_digest": claude_resume.digest_tools(TOOLS),
        "account": ACCOUNT,
        "claude_code_version": "2.1.319",
        "updated_at": time.time(),
    }
    request = claude_resume.ResumeRequest(
        pi_conversation="pi-conv-1",
        normalized_messages=incoming_norm,
        model="claude-opus-5-6",
        selector="claude-opus-5-6",
        effort="high",
        thinking={"type": "adaptive"},
        system_digest=claude_resume.digest_text(SYSTEM_PROMPT),
        tools_digest=claude_resume.digest_tools(TOOLS),
        account=ACCOUNT,
        claude_code_version="2.1.319",
        cwd="/var/state/session-cwd",
    )
    return note, request


class ResumeMatchTableTest(unittest.TestCase):
    def test_digests_are_sha256_hex_and_distinguish_changes(self) -> None:
        m1 = provider_core.normalized_messages([_user("alpha"), _assistant("beta")])
        m2 = provider_core.normalized_messages([_user("alpha"), _assistant("gamma")])
        d1 = claude_resume.digest_messages(m1)
        d2 = claude_resume.digest_messages(m2)
        self.assertEqual(len(d1), 64)
        self.assertNotEqual(d1, d2)
        self.assertNotEqual(claude_resume.digest_text("sys A"), claude_resume.digest_text("sys B"))
        other_tools = [{**TOOLS[0], "description": "Read a file differently"}]
        self.assertNotEqual(claude_resume.digest_tools(TOOLS), claude_resume.digest_tools(other_tools))

    def test_digests_accept_lone_surrogates(self) -> None:
        d_text_a = claude_resume.digest_text("before \ud800 after")
        d_text_b = claude_resume.digest_text("before \ud801 after")
        self.assertEqual(len(d_text_a), 64)
        self.assertNotEqual(d_text_a, d_text_b)
        d_tools_a = claude_resume.digest_tools([{"name": "read", "description": "desc \ud800"}])
        d_tools_b = claude_resume.digest_tools([{"name": "read", "description": "desc \ud801"}])
        self.assertEqual(len(d_tools_a), 64)
        self.assertNotEqual(d_tools_a, d_tools_b)
        d_msgs_a = claude_resume.digest_messages([("user", [("text", "msg \ud800")])])
        d_msgs_b = claude_resume.digest_messages([("user", [("text", "msg \ud801")])])
        self.assertEqual(len(d_msgs_a), 64)
        self.assertNotEqual(d_msgs_a, d_msgs_b)

    def test_matching_rule_table(self) -> None:
        def mutate_request(req: claude_resume.ResumeRequest, **changes: Any) -> claude_resume.ResumeRequest:
            fields = {**req.__dict__, **changes}
            return claude_resume.ResumeRequest(**fields)

        note, req = _base_pair()
        noted_raw = [
            _user("First question"),
            _tool_use("toolu_1", "read", {"path": "a.txt"}),
            _tool_result("toolu_1", "hello"),
            _assistant("The file says hello."),
        ]
        # Each row: (case name, note override, request override, expected resume bool, expected reason)
        cases: list[tuple[str, dict[str, Any] | None, claude_resume.ResumeRequest, bool, str]] = [
            ("exact match with one new user message", copy.deepcopy(note), req, True, "match"),
            (
                "exact match after a pause over an hour (3 hours old)",
                {**copy.deepcopy(note), "updated_at": time.time() - 3 * 3600},
                req,
                True,
                "match",
            ),
            (
                "exact match with two trailing user messages and no tool_result",
                copy.deepcopy(note),
                mutate_request(
                    req,
                    normalized_messages=provider_core.normalized_messages(
                        [*noted_raw, _user("First follow-up"), _user("Second follow-up")]
                    ),
                ),
                True,
                "match",
            ),
            (
                "exact match with image block in new user message",
                copy.deepcopy(note),
                mutate_request(
                    req,
                    normalized_messages=provider_core.normalized_messages(
                        [
                            *noted_raw,
                            {
                                "role": "user",
                                "content": [
                                    {"type": "text", "text": "See image"},
                                    {
                                        "type": "image",
                                        "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"},
                                    },
                                ],
                            },
                        ]
                    ),
                ),
                True,
                "match",
            ),
            ("no note on disk", None, req, False, "no-note"),
            ("wrong schema", {**copy.deepcopy(note), "schema": "other.v1"}, req, False, "invalid-note"),
            (
                "invalid claude_session_id",
                {**copy.deepcopy(note), "claude_session_id": "not-a-uuid"},
                req,
                False,
                "invalid-note",
            ),
            ("missing resume_at", {**copy.deepcopy(note), "resume_at": None}, req, False, "invalid-note"),
            ("invalid resume_at", {**copy.deepcopy(note), "resume_at": "bad-uuid"}, req, False, "invalid-note"),
            (
                "different Pi conversation",
                copy.deepcopy(note),
                mutate_request(req, pi_conversation="pi-conv-2"),
                False,
                "conversation-mismatch",
            ),
            (
                "unbound request (no Pi conversation)",
                copy.deepcopy(note),
                mutate_request(req, pi_conversation=None),
                False,
                "conversation-mismatch",
            ),
            (
                "another model",
                copy.deepcopy(note),
                mutate_request(req, model="claude-sonnet-5-6"),
                False,
                "model-mismatch",
            ),
            (
                "another resolved selector",
                copy.deepcopy(note),
                mutate_request(req, selector="claude-opus-5-7"),
                False,
                "model-mismatch",
            ),
            ("another effort", copy.deepcopy(note), mutate_request(req, effort="low"), False, "controls-mismatch"),
            (
                "another thinking config",
                copy.deepcopy(note),
                mutate_request(req, thinking={"type": "disabled"}),
                False,
                "controls-mismatch",
            ),
            (
                "another system prompt (e.g. new skill list after restart)",
                copy.deepcopy(note),
                mutate_request(req, system_digest=claude_resume.digest_text(SYSTEM_PROMPT + "\nNew skill")),
                False,
                "system-mismatch",
            ),
            (
                "another tool list",
                copy.deepcopy(note),
                mutate_request(req, tools_digest=claude_resume.digest_tools([])),
                False,
                "tools-mismatch",
            ),
            (
                "another Claude account",
                copy.deepcopy(note),
                mutate_request(req, account=OTHER_ACCOUNT),
                False,
                "account-mismatch",
            ),
            (
                "unverified Claude account",
                copy.deepcopy(note),
                mutate_request(req, account=None),
                False,
                "account-mismatch",
            ),
            (
                "Claude Code updated (different version)",
                copy.deepcopy(note),
                mutate_request(req, claude_code_version="2.1.320"),
                False,
                "version-mismatch",
            ),
            (
                "unverified Claude Code version",
                copy.deepcopy(note),
                mutate_request(req, claude_code_version=None),
                False,
                "version-mismatch",
            ),
            (
                "different session cwd",
                copy.deepcopy(note),
                mutate_request(req, cwd="/var/other/session-cwd"),
                False,
                "cwd-mismatch",
            ),
            (
                "history edited in an earlier turn",
                copy.deepcopy(note),
                mutate_request(
                    req,
                    normalized_messages=provider_core.normalized_messages(
                        [
                            _user("Edited first question"),
                            _tool_use("toolu_1", "read", {"path": "a.txt"}),
                            _tool_result("toolu_1", "hello"),
                            _assistant("The file says hello."),
                            _user("Follow-up question"),
                        ]
                    ),
                ),
                False,
                "history-digest-mismatch",
            ),
            (
                "Pi compacted (shorter history with summary)",
                copy.deepcopy(note),
                mutate_request(
                    req,
                    normalized_messages=provider_core.normalized_messages(
                        [_user("Compaction summary"), _user("Follow-up question")]
                    ),
                ),
                False,
                "history-not-extended",
            ),
            (
                "branch chosen (same message count, no new message)",
                copy.deepcopy(note),
                mutate_request(req, normalized_messages=provider_core.normalized_messages(noted_raw)),
                False,
                "history-not-extended",
            ),
            (
                "tail includes an assistant message (interrupted tool turn or another model answered)",
                copy.deepcopy(note),
                mutate_request(
                    req,
                    normalized_messages=provider_core.normalized_messages(
                        [
                            *noted_raw,
                            _user("Run read"),
                            _tool_use("toolu_2", "read", {"path": "b.txt"}),
                            _tool_result("toolu_2", "world"),
                        ]
                    ),
                ),
                False,
                "tail-not-user",
            ),
            (
                "tail includes a tool_result block",
                copy.deepcopy(note),
                mutate_request(
                    req,
                    normalized_messages=provider_core.normalized_messages(
                        [*noted_raw, _tool_result("toolu_orphan", "orphan")]
                    ),
                ),
                False,
                "tail-has-tool-result",
            ),
        ]

        for label, case_note, case_req, want_resume, want_reason in cases:
            with self.subTest(case=label):
                decision = claude_resume.match_resume_note(case_note, case_req)
                self.assertEqual(decision.resume, want_resume, f"{label}: got {decision}")
                self.assertEqual(decision.reason, want_reason, f"{label}: got {decision}")
                if want_resume:
                    self.assertEqual(decision.claude_session_id, CLAUDE_ID)
                    self.assertEqual(decision.resume_at, RESUME_AT)
                    self.assertEqual(decision.message_count, 4)
                else:
                    self.assertIsNone(decision.claude_session_id)

    def test_tail_after_normalized_prefix_skips_blank_messages(self) -> None:
        raw = [
            _user("First"),
            {"role": "user", "content": [{"type": "text", "text": "   "}]},  # dropped by normalized_messages
            _assistant("Answer"),
            {"role": "user", "content": []},  # dropped by normalized_messages
            _user("New question"),
        ]
        tail = claude_resume.tail_after_normalized_prefix(raw, 2)
        self.assertEqual(tail, [_user("New question")])


class ResumeStorageAndLeaseTest(unittest.TestCase):
    def test_note_is_owner_only_atomic_and_holds_no_conversation_text(self) -> None:
        private_user = "PRIVATE_USER_TEXT_NEVER_SAVE_ON_DISK"
        private_assistant = "PRIVATE_ASSISTANT_TEXT_NEVER_SAVE_ON_DISK"
        private_system = "PRIVATE_SYSTEM_PROMPT_NEVER_SAVE_ON_DISK"
        private_tool = "PRIVATE_TOOL_DESCRIPTION_NEVER_SAVE_ON_DISK"
        messages = provider_core.normalized_messages([_user(private_user), _assistant(private_assistant)])
        tools = [{"name": "read", "description": private_tool, "inputSchema": {"type": "object"}}]
        with scratch_folder("resume-note-") as state_dir:
            cwd = claude_resume.resume_cwd(state_dir)
            self.assertEqual(stat.S_IMODE(cwd.stat().st_mode), 0o700)
            note = claude_resume.build_resume_note(
                claude_resume.ResumeRequest(
                    pi_conversation="pi-conv-private",
                    normalized_messages=messages,
                    model="claude-opus-5-6",
                    selector="claude-opus-5-6",
                    effort="high",
                    thinking={"type": "adaptive"},
                    system_digest=claude_resume.digest_text(private_system),
                    tools_digest=claude_resume.digest_tools(tools),
                    account=ACCOUNT,
                    claude_code_version="2.1.319",
                    cwd=str(cwd),
                ),
                claude_session_id=CLAUDE_ID,
                resume_at=RESUME_AT,
            )
            self.assertTrue(claude_resume.write_resume_note(state_dir, note))
            folder = claude_resume.resume_dir(state_dir)
            path = claude_resume.note_path(state_dir, "pi-conv-private")
            self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            # No temp files left beside the note.
            self.assertEqual([p.name for p in folder.iterdir()], [path.name])
            raw_text = path.read_text(encoding="utf-8")
            for forbidden in (private_user, private_assistant, private_system, private_tool):
                self.assertNotIn(forbidden, raw_text)
            loaded = claude_resume.read_resume_note(state_dir, "pi-conv-private")
            self.assertEqual(loaded, note)

    def test_corrupt_note_reads_as_none(self) -> None:
        with scratch_folder("resume-corrupt-") as state_dir:
            path = claude_resume.note_path(state_dir, "pi-conv-1")
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            path.write_text("{not valid json", encoding="utf-8")
            self.assertIsNone(claude_resume.read_resume_note(state_dir, "pi-conv-1"))

    def test_lease_allows_only_one_holder_in_process_and_across_processes(self) -> None:
        with scratch_folder("resume-lease-") as state_dir:
            first = claude_resume.SessionLease.try_acquire(state_dir, CLAUDE_ID)
            self.assertIsNotNone(first)
            assert first is not None
            try:
                self.assertEqual(stat.S_IMODE(first.path.stat().st_mode), 0o600)
                # Same process cannot take a second lease on the same Claude session.
                self.assertIsNone(claude_resume.SessionLease.try_acquire(state_dir, CLAUDE_ID))
                # Another OS process cannot take a lease on the same Claude session either.
                probe = (
                    f"import sys; sys.path[:0] = [{str(ROOT / 'endpoint')!r}, {str(ROOT / 'endpoint' / 'core')!r}]; "
                    "from pathlib import Path; import claude_resume; "
                    f"lease = claude_resume.SessionLease.try_acquire(Path({str(state_dir)!r}), {CLAUDE_ID!r}); "
                    "print('TAKEN' if lease else 'BUSY'); "
                    "lease.release() if lease else None"
                )
                out = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)  # nosec B603
                self.assertEqual(out.stdout.strip(), "BUSY")
            finally:
                first.release()
            # After release, another process can acquire the lease.
            out_after = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)  # nosec B603
            self.assertEqual(out_after.stdout.strip(), "TAKEN")
            # And this process can acquire again too.
            second = claude_resume.SessionLease.try_acquire(state_dir, CLAUDE_ID)
            self.assertIsNotNone(second)
            assert second is not None
            second.release()

    def test_lease_rejects_non_uuid_session_id(self) -> None:
        with scratch_folder("resume-lease-bad-") as state_dir:
            self.assertIsNone(claude_resume.SessionLease.try_acquire(state_dir, "../escape"))

    def test_lock_left_by_killed_process_does_not_block_next_resume(self) -> None:
        with scratch_folder("resume-lease-kill-") as state_dir:
            ready = state_dir / "holder-ready"
            holder_code = (
                f"import sys, time; sys.path[:0] = [{str(ROOT / 'endpoint')!r}, {str(ROOT / 'endpoint' / 'core')!r}]; "
                "from pathlib import Path; import claude_resume; "
                f"lease = claude_resume.SessionLease.try_acquire(Path({str(state_dir)!r}), {CLAUDE_ID!r}); "
                "assert lease is not None; "
                f"Path({str(ready)!r}).write_text(str(lease.path), encoding='utf-8'); "
                "time.sleep(60)"
            )
            proc = subprocess.Popen([sys.executable, "-c", holder_code])  # nosec B603
            try:
                deadline = time.monotonic() + 10
                while not ready.exists():
                    self.assertLess(time.monotonic(), deadline, "holder child did not acquire lease")
                    time.sleep(0.02)
                lock_path = Path(ready.read_text(encoding="utf-8"))
                self.assertTrue(lock_path.exists())
                # While the holder is alive, another process cannot take the lease.
                self.assertIsNone(claude_resume.SessionLease.try_acquire(state_dir, CLAUDE_ID))
                # Hard-kill the holder (SIGKILL), leaving the .lock file behind on disk.
                proc.kill()
                proc.wait(timeout=10)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=10)
            self.assertTrue(lock_path.exists(), "lock file remains on disk after SIGKILL")
            # The next process acquires the lease cleanly despite the leftover lock file.
            reacquired = claude_resume.SessionLease.try_acquire(state_dir, CLAUDE_ID)
            self.assertIsNotNone(reacquired)
            assert reacquired is not None
            reacquired.release()

    def test_lease_released_when_check_worker_fails_after_acquire(self) -> None:
        with scratch_folder("resume-lease-leak-") as root:
            state_dir = root / "state"
            agent_dir = root / "agent"
            agent_dir.mkdir(mode=0o700)
            (agent_dir / "pi-claude-sub.json").write_text(
                json.dumps({"docsTrim": True, "resumeSessions": True}) + "\n", encoding="utf-8"
            )
            fixture_home = root / "claude-home"
            fixture_home.mkdir(mode=0o700)
            (fixture_home / ".claude.json").write_text(
                json.dumps({"oauthAccount": {"accountUuid": ACCOUNT_UUID_1}}) + "\n", encoding="utf-8"
            )
            cwd = claude_resume.resume_cwd(state_dir)
            account = usage_files.account_id("anthropic", (ACCOUNT_UUID_1,))
            assert account is not None
            noted_raw = [_user("First question"), _assistant("First answer")]
            note = claude_resume.build_resume_note(
                claude_resume.ResumeRequest(
                    pi_conversation="conv-leak",
                    normalized_messages=provider_core.normalized_messages(noted_raw),
                    model=RESUME_MODEL,
                    selector=RESUME_MODEL,
                    effort=None,
                    thinking={"type": "disabled"},
                    system_digest=claude_resume.digest_text(SYSTEM_PROMPT),
                    tools_digest=claude_resume.digest_tools([]),
                    account=account,
                    claude_code_version="2.1.319",
                    cwd=str(cwd),
                ),
                claude_session_id=CLAUDE_ID,
                resume_at=RESUME_AT,
            )
            self.assertTrue(claude_resume.write_resume_note(state_dir, note))

            connector = claude_connector.ClaudeConnector()
            connector.fixture_mode = True
            provider = provider_core.Provider(
                state_dir=state_dir,
                session_root=root / "sessions",
                idle_timeout=60,
                connectors=[connector],
                fixture_mode=True,
                socket_root=root / "sockets",
            )
            body: dict[str, Any] = {
                "model": RESUME_MODEL,
                "stream": True,
                "system": SYSTEM_PROMPT,
                "tools": [],
                "messages": [*noted_raw, _user("Follow-up")],
            }
            launch: dict[str, Any] = {
                "exe": root / "claude",
                "env": {},
                "auth": "fixture-loopback-api-key",
                "fixture_home": fixture_home,
                "version": "2.1.319",
            }
            model = {
                **connector.resolve_model(body),
                "identity": connector.expected_identity({"selector": RESUME_MODEL}, launch),
            }
            session = provider_core.Session(provider, connector, body, model, launch, one_shot=False)
            session.bind("conv-leak", 1)

            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.dict(os.environ, {"PI_CODING_AGENT_DIR": str(agent_dir)}))
                stack.enter_context(
                    mock.patch.object(
                        claude_connector,
                        "check_worker",
                        side_effect=provider_core.ProviderError(424, "api_error", "missing worker"),
                    )
                )
                with self.assertRaises(provider_core.ProviderError):
                    connector.start(session, body, launch, bridge=None)
                session.close("error", "missing worker")

            # After the failed start and session close, the same Claude session ID must be leasable again.
            reacquired = claude_resume.SessionLease.try_acquire(state_dir, CLAUDE_ID)
            self.assertIsNotNone(reacquired, "lease leaked after check_worker failed in start()")
            assert reacquired is not None
            reacquired.release()

            # Closing a session that already owns a lease before its process exists also releases it.
            session2 = provider_core.Session(provider, connector, body, model, launch, one_shot=False)
            session2.bind("conv-leak", 2)
            claimed = connector._claim_lease(session2, state_dir, CLAUDE_ID)
            self.assertIsNotNone(claimed)
            self.assertIsNone(claude_resume.SessionLease.try_acquire(state_dir, CLAUDE_ID))
            self.assertIsNone(session2.proc)
            session2.close("canceled", "closed before process started")
            after_close = claude_resume.SessionLease.try_acquire(state_dir, CLAUDE_ID)
            self.assertIsNotNone(after_close, "lease leaked when session closed before proc existed")
            assert after_close is not None
            after_close.release()

    def test_start_skips_resume_digests_when_setting_is_off(self) -> None:
        with scratch_folder("resume-skip-digests-") as root:
            state_dir = root / "state"
            agent_dir = root / "agent"
            agent_dir.mkdir(mode=0o700)
            (agent_dir / "pi-claude-sub.json").write_text(
                json.dumps({"docsTrim": True, "resumeSessions": False}) + "\n", encoding="utf-8"
            )
            connector = claude_connector.ClaudeConnector()
            connector.fixture_mode = True
            provider = provider_core.Provider(
                state_dir=state_dir,
                session_root=root / "sessions",
                idle_timeout=60,
                connectors=[connector],
                fixture_mode=True,
                socket_root=root / "sockets",
            )
            body: dict[str, Any] = {
                "model": RESUME_MODEL,
                "stream": True,
                "system": "prompt with lone surrogate \ud800",
                "tools": [{"name": "read", "description": "tool \ud800", "input_schema": {"type": "object"}}],
                "messages": [_user("hi")],
            }
            launch: dict[str, Any] = {
                "exe": root / "claude",
                "env": {},
                "auth": "fixture-loopback-api-key",
                "fixture_home": root / "claude-home",
                "version": "2.1.319",
            }
            model = {
                **connector.resolve_model(body),
                "identity": connector.expected_identity({"selector": RESUME_MODEL}, launch),
            }
            session = provider_core.Session(provider, connector, body, model, launch, one_shot=False)
            session.bind("conv-off", 1)
            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.dict(os.environ, {"PI_CODING_AGENT_DIR": str(agent_dir)}))
                stack.enter_context(
                    mock.patch.object(claude_resume, "digest_text", side_effect=AssertionError("digest_text called"))
                )
                stack.enter_context(
                    mock.patch.object(claude_resume, "digest_tools", side_effect=AssertionError("digest_tools called"))
                )
                stack.enter_context(
                    mock.patch.object(
                        claude_connector,
                        "check_worker",
                        side_effect=provider_core.ProviderError(424, "api_error", "stop before spawn"),
                    )
                )
                with self.assertRaises(provider_core.ProviderError):
                    connector.start(session, body, launch, bridge=None)
                session.close("error", "stop before spawn")

    def test_sweep_stale_locks_removes_unreferenced_unlocked_and_keeps_live_or_noted(self) -> None:
        stale_id = "11111111-1111-4111-8111-111111111111"
        noted_id = "22222222-2222-4222-8222-222222222222"
        held_id = "33333333-3333-4333-8333-333333333333"
        racing_id = "44444444-4444-4444-8444-444444444444"
        with scratch_folder("resume-sweep-") as state_dir:
            folder = claude_resume.resume_dir(state_dir)
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            # 1. Stale unreferenced unlocked lock file -> must be removed.
            stale_lease = claude_resume.SessionLease.try_acquire(state_dir, stale_id)
            assert stale_lease is not None
            stale_lock = stale_lease.path
            stale_lease.release()
            self.assertTrue(stale_lock.exists())

            # 2. Lock file referenced by a current note -> must stay.
            noted_lease = claude_resume.SessionLease.try_acquire(state_dir, noted_id)
            assert noted_lease is not None
            noted_lock = noted_lease.path
            noted_lease.release()
            note = claude_resume.build_resume_note(
                claude_resume.ResumeRequest(
                    pi_conversation="conv-noted",
                    normalized_messages=provider_core.normalized_messages([_user("hi"), _assistant("yo")]),
                    model=RESUME_MODEL,
                    selector=RESUME_MODEL,
                    effort=None,
                    thinking={"type": "disabled"},
                    system_digest=claude_resume.digest_text(SYSTEM_PROMPT),
                    tools_digest=claude_resume.digest_tools([]),
                    account=ACCOUNT,
                    claude_code_version="2.1.319",
                    cwd="/var/state/session-cwd",
                ),
                claude_session_id=noted_id,
                resume_at=RESUME_AT,
            )
            self.assertTrue(claude_resume.write_resume_note(state_dir, note))

            # 3. Unreferenced lock actively held by another OS process -> must stay.
            held_ready = state_dir / "held-ready"
            held_release = state_dir / "held-release"
            holder_code = (
                f"import sys, time; sys.path[:0] = [{str(ROOT / 'endpoint')!r}, {str(ROOT / 'endpoint' / 'core')!r}]; "
                "from pathlib import Path; import claude_resume; "
                f"lease = claude_resume.SessionLease.try_acquire(Path({str(state_dir)!r}), {held_id!r}); "
                "assert lease is not None; "
                f"Path({str(held_ready)!r}).write_text(str(lease.path), encoding='utf-8'); "
                f"deadline = time.monotonic() + 15\n"
                f"while not Path({str(held_release)!r}).exists() and time.monotonic() < deadline: time.sleep(0.02)\n"
                "lease.release()"
            )
            holder = subprocess.Popen([sys.executable, "-c", holder_code])  # nosec B603
            try:
                deadline = time.monotonic() + 10
                while not held_ready.exists():
                    self.assertLess(time.monotonic(), deadline, "holder child did not acquire held_id")
                    time.sleep(0.02)
                held_lock = Path(held_ready.read_text(encoding="utf-8"))

                # 4. Second endpoint concurrently taking an unreferenced lock while sweeper runs:
                #    once the second endpoint acquires racing_id, a third process must NEVER also acquire it.
                rival_lock_init = claude_resume.SessionLease.try_acquire(state_dir, racing_id)
                assert rival_lock_init is not None
                rival_lock_init.release()
                rival_stop = state_dir / "rival-stop"
                rival_started = state_dir / "rival-started"
                ep_dir = str(ROOT / "endpoint")
                core_dir = str(ROOT / "endpoint" / "core")
                rival_code = (
                    f"import os, sys, time; sys.path[:0] = [{ep_dir!r}, {core_dir!r}]; "
                    "from pathlib import Path; import claude_resume; "
                    f"state = Path({str(state_dir)!r}); stop = Path({str(rival_stop)!r}); "
                    f"Path({str(rival_started)!r}).write_text('ok', encoding='utf-8'); "
                    "taken = 0\n"
                    "while not stop.exists():\n"
                    f"    lease = claude_resume.SessionLease.try_acquire(state, {racing_id!r})\n"
                    "    if lease is not None:\n"
                    "        taken += 1\n"
                    "        if not lease.path.exists():\n"
                    "            sys.exit(11)\n"
                    "        if os.fstat(lease.fd).st_ino != os.lstat(lease.path).st_ino:\n"
                    "            sys.exit(13)\n"
                    f"        if claude_resume.SessionLease.try_acquire(state, {racing_id!r}) is not None:\n"
                    "            sys.exit(12)\n"
                    "        time.sleep(0.002)\n"
                    "        lease.release()\n"
                    "print(taken)\n"
                )
                rival = subprocess.Popen(
                    [sys.executable, "-c", rival_code], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
                )  # nosec B603
                try:
                    deadline = time.monotonic() + 10
                    while not rival_started.exists():
                        self.assertLess(time.monotonic(), deadline, "rival child did not start")
                        time.sleep(0.01)
                    removed_total = 0
                    for _ in range(25):
                        removed_total += claude_resume.sweep_stale_locks(state_dir)
                        time.sleep(0.002)
                    rival_stop.write_text("stop", encoding="utf-8")
                    out, err = rival.communicate(timeout=10)
                    self.assertEqual(
                        rival.returncode, 0, f"rival saw inconsistent lock: rc={rival.returncode} err={err}"
                    )
                    self.assertGreater(int(out.strip() or "0"), 0)
                finally:
                    if rival.poll() is None:
                        rival.kill()
                        rival.wait(timeout=10)

                # Verify sweep outcomes for stale, noted, and held locks.
                self.assertGreaterEqual(removed_total, 1)
                self.assertFalse(stale_lock.exists(), "unreferenced unlocked lock should have been removed")
                self.assertTrue(noted_lock.exists(), "lock named by a current note must stay")
                self.assertTrue(held_lock.exists(), "lock actively held by another process must stay")
                self.assertIsNone(
                    claude_resume.SessionLease.try_acquire(state_dir, held_id),
                    "held lock must still exclude another acquirer after sweep",
                )
            finally:
                held_release.write_text("go", encoding="utf-8")
                holder.wait(timeout=10)

    def test_try_acquire_recovers_when_sweeper_unlinks_between_open_and_flock(self) -> None:
        sid = "66666666-6666-4666-8666-666666666666"
        with scratch_folder("resume-sweep-race-") as state_dir:
            initial = claude_resume.SessionLease.try_acquire(state_dir, sid)
            assert initial is not None
            initial.release()
            real_flock = fcntl.flock
            swept = [False]

            ep_dir = str(ROOT / "endpoint")
            core_dir = str(ROOT / "endpoint" / "core")

            def flock_with_interleaved_sweep(fd: int, op: int) -> None:
                if not swept[0]:
                    swept[0] = True
                    # Simulate a second endpoint process sweeping the lock right after open() and before flock().
                    sweep_cmd = (
                        f"import sys; sys.path[:0] = [{ep_dir!r}, {core_dir!r}]; "
                        "from pathlib import Path; import claude_resume; "
                        f"print(claude_resume.sweep_stale_locks(Path({str(state_dir)!r})))"
                    )
                    res = subprocess.run(  # nosec B603
                        [sys.executable, "-c", sweep_cmd], capture_output=True, text=True, check=True
                    )
                    self.assertEqual(res.stdout.strip(), "1")
                real_flock(fd, op)

            with mock.patch.object(fcntl, "flock", side_effect=flock_with_interleaved_sweep):
                lease = claude_resume.SessionLease.try_acquire(state_dir, sid)
            self.assertTrue(swept[0])
            self.assertIsNotNone(lease)
            assert lease is not None
            try:
                self.assertTrue(lease.path.exists())
                self.assertEqual(os.fstat(lease.fd).st_ino, os.lstat(lease.path).st_ino)
                # Another OS process sees the live lock as BUSY, proving no split-brain on an unlinked inode.
                probe = (
                    f"import sys; sys.path[:0] = [{str(ROOT / 'endpoint')!r}, {str(ROOT / 'endpoint' / 'core')!r}]; "
                    "from pathlib import Path; import claude_resume; "
                    f"lease = claude_resume.SessionLease.try_acquire(Path({str(state_dir)!r}), {sid!r}); "
                    "print('TAKEN' if lease else 'BUSY'); "
                    "lease.release() if lease else None"
                )
                out = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)  # nosec B603
                self.assertEqual(out.stdout.strip(), "BUSY")
            finally:
                lease.release()

    def test_native_env_forwards_delegated_marker_so_worker_refuses_persistence(self) -> None:
        with scratch_folder("resume-worker-del-") as root:
            fake_claude = root / "claude"
            fake_claude.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_claude.chmod(0o755)
            launch: dict[str, Any] = {"exe": fake_claude, "env": {}, "fixture_home": root / "claude-home"}
            clean_env = {k: v for k, v in os.environ.items() if k != "PI_DELEGATED_RUN"}
            with mock.patch.dict(os.environ, clean_env, clear=True):
                non_delegated = claude_connector.native_env(launch, True, tool_wait=10)
                self.assertNotIn("PI_DELEGATED_RUN", non_delegated)
                delegated_env = claude_connector.native_env(launch, True, tool_wait=10, delegated=True)
                self.assertEqual(delegated_env.get("PI_DELEGATED_RUN"), "1")
            with mock.patch.dict(os.environ, {**clean_env, "PI_DELEGATED_RUN": "1"}, clear=True):
                inherited = claude_connector.native_env(launch, True, tool_wait=10)
                self.assertEqual(inherited.get("PI_DELEGATED_RUN"), "1")

            # Real worker process check: native_env(..., delegated=True) causes claude_sdk_worker.mjs to refuse
            # persistSession: true with a delegated-run error and exit code 2.
            node = claude_connector.check_worker()
            start_line = json.dumps(
                {
                    "type": "start",
                    "options": {
                        "pathToClaudeCodeExecutable": str(fake_claude),
                        "tools": [],
                        "permissionMode": "dontAsk",
                        "persistSession": True,
                        "sessionId": CLAUDE_ID,
                        "settingSources": [],
                        "strictMcpConfig": True,
                        "cwd": str(root),
                    },
                }
            )
            run = subprocess.run(  # nosec B603
                [str(node), str(claude_connector.WORKER)],
                input=start_line + "\n",
                env=delegated_env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(run.returncode, 2, f"stdout={run.stdout!r} stderr={run.stderr!r}")
            events = [json.loads(line) for line in run.stdout.splitlines() if line.strip()]
            errors = [e for e in events if e.get("type") == "worker" and e.get("event") == "error"]
            self.assertEqual(len(errors), 1, events)
            self.assertIn("delegated", str(errors[0].get("reason", "")))


RESUME_MODEL = "claude-haiku-5-5"
TURN1_UUID = "10000000-0000-4000-8000-000000000001"
TURN2_UUID = "20000000-0000-4000-8000-000000000002"
TURN3_UUID = "30000000-0000-4000-8000-000000000003"

FAKE_RESUME_WORKER = r"""
import json, os, subprocess, sys, threading, time
HERE = os.path.dirname(os.path.abspath(__file__))
LOG = open(os.path.join(HERE, "worker-log.jsonl"), "a")
OUT = threading.Lock()
mcp = None
start_options = {}

def emit(event):
    with OUT:
        sys.stdout.write(json.dumps(event) + "\n")
        sys.stdout.flush()

def record(obj):
    with OUT:
        LOG.write(json.dumps(obj) + "\n")
        LOG.flush()

class Mcp:
    def __init__(self, server):
        self.proc = subprocess.Popen([server["command"], *server["args"]], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, text=True)
        self.n = 0
        self.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
        self.request("tools/list", {})

    def request(self, method, params):
        self.n += 1
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params}) + "\n")
        self.proc.stdin.flush()
        for line in self.proc.stdout:
            reply = json.loads(line)
            if reply.get("id") == self.n:
                return reply.get("result") or {}
        return {}

def run_turn(text):
    resuming = "resume" in start_options
    sid = start_options.get("resume") or start_options.get("sessionId") or "ephemeral"
    emit({"type": "system", "subtype": "init", "session_id": sid, "model": "claude-haiku-5-5",
          "claude_code_version": "2.1.319", "tools": ["mcp__pi__read"]})
    if "RESUME-FAIL-PRE" in text and resuming:
        emit({"type": "result", "subtype": "error_during_execution", "is_error": True,
              "result": "No conversation found with session ID"})
        return
    if "RESUME-EXIT-PRE" in text and resuming:
        os._exit(1)
    if "RESUME-MCP-DROP-PRE" in text and resuming:
        if mcp is not None:
            mcp.proc.kill()
            mcp.proc.wait()
        time.sleep(0.15)
        os._exit(1)
    if "RESUME-BILLING-FAIL" in text and resuming:
        emit({"type": "worker", "event": "error", "class": "billing",
              "reason": "Claude Code would use an API key"})
        os._exit(2)
    if "RESUME-FAIL-MID" in text and resuming:
        emit({"type": "stream_event", "event": {"type": "message_start", "message": {"id": "m_mid",
              "model": "claude-haiku-5-5", "usage": {"input_tokens": 5, "output_tokens": 1}}}})
        emit({"type": "stream_event", "event": {"type": "content_block_start", "index": 0,
              "content_block": {"type": "text", "text": "PARTIAL"}}})
        emit({"type": "stream_event", "event": {"type": "content_block_stop", "index": 0}})
        emit({"type": "result", "subtype": "error_during_execution", "is_error": True,
              "result": "mid-stream boom"})
        return
    if "CRASH-MID" in text:
        emit({"type": "assistant", "uuid": "99999999-0000-4000-8000-000000000099", "parent_tool_use_id": None,
              "session_id": sid, "message": {"id": "m_crash", "model": "claude-haiku-5-5",
              "content": [{"type": "text", "text": "HALF"}]}})
        os._exit(1)
    if "HOLD-OPEN" in text:
        open(os.path.join(HERE, "held-started"), "w").close()
        while not os.path.exists(os.path.join(HERE, "release-hold")):
            time.sleep(0.02)
        emit({"type": "assistant", "uuid": "30000000-0000-4000-8000-000000000003", "parent_tool_use_id": None,
              "session_id": sid, "message": {"id": "m_hold", "model": "claude-haiku-5-5",
              "content": [{"type": "text", "text": "HELD-DONE"}]}})
        emit({"type": "result", "subtype": "success", "is_error": False, "session_id": sid, "result": "HELD-DONE"})
        return
    if "TOOL-TURN" in text:
        usage = {"input_tokens": 10, "output_tokens": 2}
        emit({"type": "stream_event", "event": {"type": "message_start", "message": {"id": "m1",
              "model": "claude-haiku-5-5", "usage": usage}}})
        emit({"type": "stream_event", "event": {"type": "content_block_start", "index": 0,
              "content_block": {"type": "tool_use", "id": "toolu_r1", "name": "mcp__pi__read", "input": {}}}})
        emit({"type": "stream_event", "event": {"type": "message_delta", "delta": {"stop_reason": "tool_use"},
              "usage": usage}})
        result = mcp.request("tools/call", {"name": "read", "arguments": {"path": "x.txt"},
                                            "_meta": {"claudecode/toolUseId": "toolu_r1"}})
        got = "".join(c.get("text", "") for c in result.get("content") or [])
        emit({"type": "assistant", "uuid": "10000000-0000-4000-8000-000000000001", "parent_tool_use_id": None,
              "session_id": sid, "message": {"id": "m2", "model": "claude-haiku-5-5",
              "content": [{"type": "text", "text": "GOT:" + got}]}})
        emit({"type": "result", "subtype": "success", "is_error": False, "session_id": sid, "result": "GOT:" + got})
        return
    answer_uuid = "20000000-0000-4000-8000-000000000002" if resuming else "10000000-0000-4000-8000-000000000001"
    reply = ("RESUMED:" if resuming else "FRESH:") + text
    emit({"type": "assistant", "uuid": answer_uuid, "parent_tool_use_id": None, "session_id": sid,
          "message": {"id": "m_ok", "model": "claude-haiku-5-5", "content": [{"type": "text", "text": reply}]}})
    emit({"type": "result", "subtype": "success", "is_error": False, "session_id": sid, "result": reply})

for line in sys.stdin:
    message = json.loads(line)
    record(message)
    kind = message.get("type")
    if kind == "start":
        start_options = message.get("options") or {}
        server = (start_options.get("mcpServers") or {}).get("pi")
        if server:
            mcp = Mcp(server)
        emit({"type": "worker", "event": "ready", "sdk_version": "fake"})
    elif kind == "user":
        text = message["text"] if isinstance(message["text"], str) else json.dumps(message["text"])
        threading.Thread(target=run_turn, args=(text,), daemon=True).start()
    elif kind == "close":
        break
"""

LAUNCHER = r"""
import os, sys
from pathlib import Path
sys.path[:0] = [sys.argv[1] + "/endpoint", sys.argv[1] + "/endpoint/core"]
import claude_connector, provider_core
claude_connector.WORKER = Path(sys.argv[2])
claude_connector.check_worker = lambda: Path(sys.executable)
raise SystemExit(provider_core.main(sys.argv[3:], [claude_connector.ClaudeConnector()]))
"""


ACCOUNT_UUID_1 = "aaaaaaaa-1111-4222-8333-000000000001"
ACCOUNT_UUID_2 = "bbbbbbbb-1111-4222-8333-000000000002"


class ResumeHarness:
    """Runs one or more sequential endpoint processes over one shared state dir, agent dir, and fixture home."""

    def __init__(
        self, *, resume_enabled: bool = True, version: str = "2.1.319", account_uuid: str = ACCOUNT_UUID_1
    ) -> None:
        self.folders = contextlib.ExitStack()
        self.root = self.folders.enter_context(scratch_folder("cr-"))
        self.socket_root = self.folders.enter_context(scratch_socket_folder("cr-sock-"))
        self.state = self.root / "state"
        self.agent_dir = self.root / "agent"
        self.agent_dir.mkdir(mode=0o700)
        self.set_setting(resume_enabled)
        self.worker_dir = self.root / "worker"
        self.worker_dir.mkdir()
        self.worker = self.worker_dir / "fake_worker.py"
        self.worker.write_text(FAKE_RESUME_WORKER, encoding="utf-8")
        self.worker_log = self.worker_dir / "worker-log.jsonl"
        (self.root / "launcher.py").write_text(LAUNCHER, encoding="utf-8")
        self.fixture = self.root / "fixture"
        self.fixture.mkdir()
        self.fixture_home = self.fixture / "claude-home"
        self.fixture_home.mkdir(mode=0o700)
        self.set_account(account_uuid)
        self.claude = self.root / "claude"
        self.set_claude_version(version)
        marker = {"claude": str(self.claude), "base_url": "http://127.0.0.1:9", "api_key": "fixture-key"}
        (self.fixture / ".claude-provider-fixture").write_text(json.dumps(marker), encoding="utf-8")
        self.proc: subprocess.Popen[bytes] | None = None
        self.port = 0
        self.run_n = 0

    def set_setting(self, enabled: bool | None) -> None:
        path = self.agent_dir / "pi-claude-sub.json"
        if enabled is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(json.dumps({"docsTrim": True, "resumeSessions": enabled}) + "\n", encoding="utf-8")

    def set_account(self, account_uuid: str | None) -> None:
        path = self.fixture_home / ".claude.json"
        if account_uuid is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(json.dumps({"oauthAccount": {"accountUuid": account_uuid}}) + "\n", encoding="utf-8")

    def set_claude_version(self, version: str) -> None:
        self.claude.write_text(f"#!/bin/sh\necho '{version} (Claude Code)'\n", encoding="utf-8")
        self.claude.chmod(0o755)
        # Ensure mtime/size change is visible to claude_version cache.
        now = time.time() + 1.0
        os.utime(self.claude, (now, now))

    def start_endpoint(self, extra_env: dict[str, str] | None = None) -> None:
        self.stop_endpoint()
        self.run_n += 1
        ready = self.root / f"ready-{self.run_n}.json"
        argv = [
            sys.executable,
            str(self.root / "launcher.py"),
            str(ROOT),
            str(self.worker),
            "serve",
            "--port",
            "0",
            "--fixture",
            str(self.fixture),
            "--state-dir",
            str(self.state),
            "--session-root",
            str(self.root / f"s-{self.run_n}"),
            "--socket-root",
            str(self.socket_root),
            "--ready-file",
            str(ready),
        ]
        env = {k: v for k, v in os.environ.items() if k not in ("PI_DELEGATED_RUN",)}
        env.update(
            {
                "PYTHONDONTWRITEBYTECODE": "1",
                "PI_CODING_AGENT_DIR": str(self.agent_dir),
                "PI_CLAUDE_SUB_CATALOG_DIR": str(self.root / "cat"),
            }
        )
        if extra_env:
            env.update(extra_env)
        with (self.root / f"endpoint-{self.run_n}.log").open("wb") as log_file:
            self.proc = subprocess.Popen(argv, env=env, stderr=log_file)  # nosec B603
        deadline = time.monotonic() + 20
        while not ready.exists():
            if self.proc.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError((self.root / f"endpoint-{self.run_n}.log").read_text(encoding="utf-8"))
            time.sleep(0.02)
        self.port = int(json.loads(ready.read_text(encoding="utf-8"))["port"])

    def stop_endpoint(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGINT)
            try:
                self.proc.wait(20)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.proc = None

    def instance(self) -> str:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("GET", "/status")
            return str(json.loads(conn.getresponse().read())["instance"])
        finally:
            conn.close()

    def cancel(self, conversation: str = "conv-1", generation: int = 1, reason: str = "cancel") -> int:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(
                "POST",
                f"/_pi/instance/{self.instance()}/v1/conversation/cancel",
                json.dumps({"conversation": conversation, "generation": generation, "reason": reason}).encode("utf-8"),
                {"content-type": "application/json"},
            )
            return conn.getresponse().status
        finally:
            conn.close()

    def send(
        self,
        messages: list[dict[str, Any]],
        *,
        conversation: str | None = "conv-1",
        generation: int = 1,
        model: str = RESUME_MODEL,
        system: str = SYSTEM_PROMPT,
        tools: list[dict[str, Any]] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> Response:
        headers: dict[str, str] = {"content-type": "application/json"}
        if conversation is not None:
            headers.update(bound(conversation, generation))
        if extra_headers:
            headers.update(extra_headers)
        path = f"/_pi/instance/{self.instance()}/v1/messages" if conversation is not None else "/v1/messages"
        body: dict[str, Any] = {
            "model": model,
            "stream": True,
            "system": system,
            "tools": CORE_TOOLS if tools is None else tools,
            "messages": messages,
        }
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        try:
            conn.request("POST", path, json.dumps(body).encode("utf-8"), headers)
            resp = conn.getresponse()
            resp_headers = {name.lower(): value for name, value in resp.getheaders()}
            if resp.getheader("content-type") != "text/event-stream":
                return Response(resp.status, [], json.loads(resp.read() or b"null"), resp_headers)
            events: list[tuple[str, Any]] = []
            event_name = ""
            for raw in resp:
                line = raw.decode("utf-8").rstrip("\n")
                if line.startswith("event: "):
                    event_name = line[7:]
                elif line.startswith("data: "):
                    events.append((event_name, json.loads(line[6:])))
            return Response(resp.status, events, headers=resp_headers)
        finally:
            conn.close()

    def logged(self) -> list[dict[str, Any]]:
        if not self.worker_log.exists():
            return []
        return [json.loads(line) for line in self.worker_log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def close(self) -> None:
        self.stop_endpoint()
        self.folders.close()

    def __enter__(self) -> ResumeHarness:
        self.start_endpoint()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class ClaudeSessionResumeTest(unittest.TestCase):
    def test_setting_off_by_default_keeps_ephemeral_sessions(self) -> None:
        with ResumeHarness(resume_enabled=False) as h:
            r1 = h.send([core_user("TURN-1")], generation=1)
            self.assertEqual(r1.status, 200)
            self.assertIn("FRESH:TURN-1", r1.text)
            self.assertIsNone(claude_resume.read_resume_note(h.state, "conv-1"))
            starts = [row["options"] for row in h.logged() if row.get("type") == "start"]
            self.assertEqual(len(starts), 1)
            self.assertIs(starts[0]["persistSession"], False)
            self.assertNotIn("sessionId", starts[0])
            self.assertNotIn("resume", starts[0])

    def test_tool_turn_saved_and_resumed_in_new_endpoint_with_only_new_message(self) -> None:
        with ResumeHarness(resume_enabled=True) as h:
            m1 = [core_user("TOOL-TURN")]
            r1 = h.send(m1, generation=1)
            self.assertEqual(r1.status, 200)
            calls = r1.tool_uses
            self.assertEqual(len(calls), 1)
            # Tool call is held, NOT finished yet -> no resume note yet.
            self.assertIsNone(claude_resume.read_resume_note(h.state, "conv-1"))
            m2 = [
                *m1,
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": calls[0]["id"], "name": "read", "input": {"path": "x.txt"}}],
                },
                {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": calls[0]["id"], "content": "secret-content"}],
                },
            ]
            r2 = h.send(m2, generation=2)
            self.assertEqual(r2.status, 200)
            self.assertEqual(r2.text, "GOT:secret-content")
            note1 = claude_resume.read_resume_note(h.state, "conv-1")
            self.assertIsNotNone(note1)
            assert note1 is not None
            self.assertEqual(note1["resume_at"], TURN1_UUID)
            self.assertEqual(note1["message_count"], 4)
            # Restart the endpoint completely (new process!).
            h.start_endpoint()
            m3 = [*m2, _assistant("GOT:secret-content"), core_user("NEXT-ONLY")]
            r3 = h.send(m3, generation=3)
            self.assertEqual(r3.status, 200)
            self.assertEqual(r3.text, "RESUMED:NEXT-ONLY")
            starts = [row["options"] for row in h.logged() if row.get("type") == "start"]
            users = [row["text"] for row in h.logged() if row.get("type") == "user"]
            self.assertEqual(len(starts), 2)
            self.assertIs(starts[0]["persistSession"], True)
            self.assertEqual(starts[0]["sessionId"], note1["claude_session_id"])
            self.assertIs(starts[1]["persistSession"], True)
            self.assertEqual(starts[1]["resume"], note1["claude_session_id"])
            self.assertEqual(starts[1]["resumeSessionAt"], TURN1_UUID)
            self.assertNotIn("sessionId", starts[1])
            self.assertEqual(starts[1]["cwd"], starts[0]["cwd"])
            # The resumed worker received ONLY the new message, never the earlier turns.
            self.assertEqual(users[-1], "NEXT-ONLY")
            note2 = claude_resume.read_resume_note(h.state, "conv-1")
            assert note2 is not None
            self.assertEqual(note2["resume_at"], TURN2_UUID)
            self.assertEqual(note2["message_count"], 6)

    def test_mid_answer_crash_resumes_at_last_finished_answer(self) -> None:
        with ResumeHarness(resume_enabled=True) as h:
            r1 = h.send([core_user("TURN-1")], generation=1)
            self.assertEqual(r1.status, 200)
            note1 = claude_resume.read_resume_note(h.state, "conv-1")
            assert note1 is not None
            self.assertEqual(note1["resume_at"], TURN1_UUID)
            # Second turn crashes in the middle of an answer (after emitting an assistant uuid, before result).
            r_crash = h.send([core_user("TURN-1"), _assistant(r1.text), core_user("CRASH-MID")], generation=2)
            self.assertIsNotNone(r_crash.error)
            # Note on disk must still point to Turn 1's finished answer!
            note_after_crash = claude_resume.read_resume_note(h.state, "conv-1")
            self.assertEqual(note_after_crash, note1)
            # Restart endpoint and retry Turn 2 -> resumes at Turn 1's resumeSessionAt!
            h.start_endpoint()
            r2 = h.send([core_user("TURN-1"), _assistant(r1.text), core_user("TURN-2-RETRY")], generation=3)
            self.assertEqual(r2.status, 200)
            self.assertEqual(r2.text, "RESUMED:TURN-2-RETRY")
            starts = [row["options"] for row in h.logged() if row.get("type") == "start"]
            self.assertEqual(starts[-1]["resume"], note1["claude_session_id"])
            self.assertEqual(starts[-1]["resumeSessionAt"], TURN1_UUID)

    def test_two_windows_same_conversation_never_share_one_claude_session(self) -> None:
        with ResumeHarness(resume_enabled=True) as h:
            r1 = h.send([core_user("TURN-1")], generation=1)
            self.assertEqual(r1.status, 200)
            note1 = claude_resume.read_resume_note(h.state, "conv-1")
            assert note1 is not None
            h.start_endpoint()
            results: dict[str, Response] = {}

            def window_one() -> None:
                # Superseded on the same endpoint once Window 2 starts its fresh session.
                with contextlib.suppress(http.client.RemoteDisconnected):
                    results["w1"] = h.send(
                        [core_user("TURN-1"), _assistant(r1.text), core_user("HOLD-OPEN")],
                        generation=2,
                    )

            t1 = threading.Thread(target=window_one)
            t1.start()
            deadline = time.monotonic() + 10
            while not (h.worker_dir / "held-started").exists():
                self.assertLess(time.monotonic(), deadline, "window 1 worker did not start")
                time.sleep(0.02)
            # Window 2 opens the same conversation while Window 1 holds the Claude session.
            r2 = h.send([core_user("TURN-1"), _assistant(r1.text), core_user("WINDOW-2")], generation=3)
            (h.worker_dir / "release-hold").write_text("go", encoding="utf-8")
            t1.join(timeout=10)
            self.assertEqual(r2.status, 200)
            self.assertIn("FRESH:", r2.text)
            self.assertIn("WINDOW-2", r2.text)
            starts = [row["options"] for row in h.logged() if row.get("type") == "start"]
            self.assertEqual(len(starts), 3)
            # Window 1 resumed S1; Window 2 started a fresh session S2 != S1!
            self.assertEqual(starts[1].get("resume"), note1["claude_session_id"])
            self.assertNotIn("resume", starts[2])
            self.assertIsNotNone(starts[2].get("sessionId"))
            self.assertNotEqual(starts[2]["sessionId"], note1["claude_session_id"])

    def test_resume_error_before_output_falls_back_to_fresh_in_same_request(self) -> None:
        for marker in ("RESUME-FAIL-PRE", "RESUME-EXIT-PRE", "RESUME-MCP-DROP-PRE"):
            with self.subTest(marker=marker), ResumeHarness(resume_enabled=True) as h:
                r1 = h.send([core_user("TURN-1")], generation=1)
                self.assertEqual(r1.status, 200)
                note1 = claude_resume.read_resume_note(h.state, "conv-1")
                assert note1 is not None
                h.start_endpoint()
                r2 = h.send([core_user("TURN-1"), _assistant(r1.text), core_user(marker)], generation=2)
                self.assertEqual(r2.status, 200)
                self.assertIsNone(r2.error)
                # Person got the fresh answer cleanly, once!
                self.assertTrue(r2.text.startswith("FRESH:"), r2.text)
                self.assertIn(marker, r2.text)
                self.assertEqual(r2.text.count(marker), 1)
                starts = [row["options"] for row in h.logged() if row.get("type") == "start"]
                self.assertEqual(len(starts), 3)
                self.assertIn("resume", starts[1])
                self.assertIn("sessionId", starts[2])
                self.assertNotIn("resume", starts[2])
                # Note is updated to the new Claude session id so the next restart resumes it cleanly.
                note2 = claude_resume.read_resume_note(h.state, "conv-1")
                assert note2 is not None
                self.assertNotEqual(note2["claude_session_id"], note1["claude_session_id"])
                self.assertEqual(note2["claude_session_id"], starts[2]["sessionId"])

    def test_billing_error_during_resume_does_not_fall_back(self) -> None:
        with ResumeHarness(resume_enabled=True) as h:
            r1 = h.send([core_user("TURN-1")], generation=1)
            self.assertEqual(r1.status, 200)
            h.start_endpoint()
            r2 = h.send([core_user("TURN-1"), _assistant(r1.text), core_user("RESUME-BILLING-FAIL")], generation=2)
            self.assertIsNotNone(r2.error)
            self.assertIn("API key", str(r2.error))
            starts = [row["options"] for row in h.logged() if row.get("type") == "start"]
            # Must NOT start a third worker!
            self.assertEqual(len(starts), 2)

    def test_error_after_output_started_does_not_fall_back_or_duplicate(self) -> None:
        with ResumeHarness(resume_enabled=True) as h:
            r1 = h.send([core_user("TURN-1")], generation=1)
            self.assertEqual(r1.status, 200)
            h.start_endpoint()
            r2 = h.send([core_user("TURN-1"), _assistant(r1.text), core_user("RESUME-FAIL-MID")], generation=2)
            self.assertEqual(r2.text, "PARTIAL")
            self.assertIsNotNone(r2.error)
            starts = [row["options"] for row in h.logged() if row.get("type") == "start"]
            self.assertEqual(len(starts), 2)

    def test_mismatches_start_fresh_and_pause_over_hour_still_resumes(self) -> None:
        with ResumeHarness(resume_enabled=True) as h:
            r1 = h.send([core_user("TURN-1")], generation=1)
            self.assertEqual(r1.status, 200)
            note1 = claude_resume.read_resume_note(h.state, "conv-1")
            assert note1 is not None
            # Pause over an hour: backdate note by 2 hours -> still resumes!
            note1["updated_at"] = time.time() - 7200
            claude_resume.write_resume_note(h.state, note1)
            h.start_endpoint()
            r_pause = h.send([core_user("TURN-1"), _assistant(r1.text), core_user("AFTER-PAUSE")], generation=2)
            self.assertEqual(r_pause.text, "RESUMED:AFTER-PAUSE")

            # Now test mismatches: system prompt changed, account changed, Claude Code version changed.
            h.start_endpoint()
            r_sys = h.send(
                [
                    core_user("TURN-1"),
                    _assistant(r1.text),
                    core_user("AFTER-PAUSE"),
                    _assistant(r_pause.text),
                    core_user("NEW-SYS"),
                ],
                generation=3,
                system=SYSTEM_PROMPT + " changed",
            )
            self.assertTrue(r_sys.text.startswith("FRESH:"), r_sys.text)

            h.set_account(ACCOUNT_UUID_2)
            h.start_endpoint()
            r_acc = h.send(
                [
                    core_user("TURN-1"),
                    _assistant(r1.text),
                    core_user("AFTER-PAUSE"),
                    _assistant(r_pause.text),
                    core_user("NEW-SYS"),
                    _assistant(r_sys.text),
                    core_user("NEW-ACC"),
                ],
                generation=4,
                system=SYSTEM_PROMPT + " changed",
            )
            self.assertTrue(r_acc.text.startswith("FRESH:"), r_acc.text)

            h.set_claude_version("2.1.320")
            h.start_endpoint()
            r_ver = h.send(
                [
                    core_user("TURN-1"),
                    _assistant(r1.text),
                    core_user("AFTER-PAUSE"),
                    _assistant(r_pause.text),
                    core_user("NEW-SYS"),
                    _assistant(r_sys.text),
                    core_user("NEW-ACC"),
                    _assistant(r_acc.text),
                    core_user("NEW-VER"),
                ],
                generation=5,
                system=SYSTEM_PROMPT + " changed",
            )
            self.assertTrue(r_ver.text.startswith("FRESH:"), r_ver.text)

    def test_delegated_run_never_resumes_and_never_saves(self) -> None:
        with ResumeHarness(resume_enabled=True) as h:
            r1 = h.send([core_user("TURN-1")], generation=1)
            self.assertEqual(r1.status, 200)
            note1 = claude_resume.read_resume_note(h.state, "conv-1")
            assert note1 is not None
            h.start_endpoint()
            # Delegated request via x-pi-delegated header on the same conversation.
            r_del = h.send(
                [core_user("TURN-1"), _assistant(r1.text), core_user("DELEGATED-TURN")],
                generation=2,
                extra_headers={"x-pi-delegated": "1"},
            )
            self.assertEqual(r_del.status, 200)
            self.assertTrue(r_del.text.startswith("FRESH:"), r_del.text)
            starts = [row["options"] for row in h.logged() if row.get("type") == "start"]
            self.assertIs(starts[-1]["persistSession"], False)
            self.assertNotIn("resume", starts[-1])
            self.assertNotIn("sessionId", starts[-1])
            # Original note must be untouched!
            self.assertEqual(claude_resume.read_resume_note(h.state, "conv-1"), note1)

            # Delegated endpoint environment (PI_DELEGATED_RUN=1) also never resumes or saves.
            h.start_endpoint(extra_env={"PI_DELEGATED_RUN": "1"})
            r_env = h.send([core_user("TURN-1"), _assistant(r1.text), core_user("DELEGATED-ENV")], generation=3)
            self.assertEqual(r_env.status, 200)
            self.assertTrue(r_env.text.startswith("FRESH:"), r_env.text)
            starts = [row["options"] for row in h.logged() if row.get("type") == "start"]
            self.assertIs(starts[-1]["persistSession"], False)
            self.assertEqual(claude_resume.read_resume_note(h.state, "conv-1"), note1)

    def test_compaction_starts_fresh_without_error_and_replaces_note(self) -> None:
        with ResumeHarness(resume_enabled=True) as h:
            r1 = h.send([core_user("TURN-1")], generation=1)
            self.assertEqual(r1.status, 200)
            r2 = h.send([core_user("TURN-1"), _assistant(r1.text), core_user("TURN-2")], generation=2)
            self.assertEqual(r2.status, 200)
            note1 = claude_resume.read_resume_note(h.state, "conv-1")
            assert note1 is not None
            self.assertEqual(note1["message_count"], 4)
            # Pi compacts: extension cancels the live session, then sends a compacted summary + new prompt.
            self.assertEqual(h.cancel("conv-1", 2, "compaction"), 200)
            r3 = h.send([core_user("COMPACTION SUMMARY"), core_user("AFTER-COMPACT")], generation=3)
            self.assertEqual(r3.status, 200)
            self.assertIsNone(r3.error)
            self.assertTrue(r3.text.startswith("FRESH:"), r3.text)
            starts = [row["options"] for row in h.logged() if row.get("type") == "start"]
            self.assertEqual(len(starts), 2)
            self.assertNotIn("resume", starts[1])
            self.assertIn("sessionId", starts[1])
            self.assertNotEqual(starts[1]["sessionId"], note1["claude_session_id"])
            note2 = claude_resume.read_resume_note(h.state, "conv-1")
            assert note2 is not None
            self.assertEqual(note2["claude_session_id"], starts[1]["sessionId"])
            self.assertEqual(note2["message_count"], 3)

    def test_tree_branch_starts_fresh_without_error_and_replaces_note(self) -> None:
        with ResumeHarness(resume_enabled=True) as h:
            r1 = h.send([core_user("TURN-1")], generation=1)
            self.assertEqual(r1.status, 200)
            r2 = h.send([core_user("TURN-1"), _assistant(r1.text), core_user("TURN-2")], generation=2)
            self.assertEqual(r2.status, 200)
            note1 = claude_resume.read_resume_note(h.state, "conv-1")
            assert note1 is not None
            self.assertEqual(note1["message_count"], 4)
            # Pi /tree switches to an earlier branch: extension cancels live session, next turn rewinds to after TURN-1.
            self.assertEqual(h.cancel("conv-1", 2, "branch change"), 200)
            r3 = h.send([core_user("TURN-1"), _assistant(r1.text), core_user("OTHER-BRANCH")], generation=3)
            self.assertEqual(r3.status, 200)
            self.assertIsNone(r3.error)
            self.assertTrue(r3.text.startswith("FRESH:"), r3.text)
            starts = [row["options"] for row in h.logged() if row.get("type") == "start"]
            self.assertEqual(len(starts), 2)
            self.assertNotIn("resume", starts[1])
            self.assertIn("sessionId", starts[1])
            self.assertNotEqual(starts[1]["sessionId"], note1["claude_session_id"])
            note2 = claude_resume.read_resume_note(h.state, "conv-1")
            assert note2 is not None
            self.assertEqual(note2["claude_session_id"], starts[1]["sessionId"])
            self.assertEqual(note2["message_count"], 4)

    def test_cancel_mid_answer_then_immediate_next_message_resumes(self) -> None:
        with ResumeHarness(resume_enabled=True) as h:
            r1 = h.send([core_user("TURN-1")], generation=1)
            self.assertEqual(r1.status, 200)
            note1 = claude_resume.read_resume_note(h.state, "conv-1")
            assert note1 is not None

            def mid_answer() -> None:
                with contextlib.suppress(http.client.RemoteDisconnected, OSError):
                    h.send([core_user("TURN-1"), _assistant(r1.text), core_user("HOLD-OPEN")], generation=2)

            t = threading.Thread(target=mid_answer)
            t.start()
            deadline = time.monotonic() + 10
            while not (h.worker_dir / "held-started").exists():
                self.assertLess(time.monotonic(), deadline, "mid-answer turn did not start")
                time.sleep(0.02)

            # Cancel mid-answer and send the next message right after cancel returns, in the same endpoint.
            cancel_started = time.monotonic()
            status = h.cancel("conv-1", generation=2, reason="abort")
            cancel_elapsed = time.monotonic() - cancel_started
            self.assertEqual(status, 200)
            r3 = h.send([core_user("TURN-1"), _assistant(r1.text), core_user("AFTER-ESC")], generation=3)
            t.join(timeout=10)
            self.assertEqual(r3.status, 200)
            self.assertIsNone(r3.error)
            self.assertEqual(r3.text, "RESUMED:AFTER-ESC")
            starts = [row["options"] for row in h.logged() if row.get("type") == "start"]
            self.assertEqual(starts[-1].get("resume"), note1["claude_session_id"])
            self.assertEqual(starts[-1].get("resumeSessionAt"), TURN1_UUID)
            self.assertLess(cancel_elapsed, 4.5)

    def test_lone_surrogate_succeeds_with_resume_off_and_on(self) -> None:
        surrogate_tools = [
            {
                "name": "read",
                "description": "Read a file \ud800",
                "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}},
            }
        ]
        surrogate_system = "System prompt with lone surrogate \ud800"
        with ResumeHarness(resume_enabled=False) as h:
            r_off = h.send([core_user("TURN-OFF")], generation=1, system=surrogate_system, tools=surrogate_tools)
            self.assertEqual(r_off.status, 200)
            self.assertIsNone(r_off.error)
            self.assertEqual(r_off.text, "FRESH:TURN-OFF")

        with ResumeHarness(resume_enabled=True) as h:
            r1 = h.send([core_user("TURN-1")], generation=1, system=surrogate_system, tools=surrogate_tools)
            self.assertEqual(r1.status, 200)
            self.assertIsNone(r1.error)
            note1 = claude_resume.read_resume_note(h.state, "conv-1")
            self.assertIsNotNone(note1)
            h.start_endpoint()
            r2 = h.send(
                [core_user("TURN-1"), _assistant(r1.text), core_user("TURN-2")],
                generation=2,
                system=surrogate_system,
                tools=surrogate_tools,
            )
            self.assertEqual(r2.status, 200)
            self.assertIsNone(r2.error)
            self.assertEqual(r2.text, "RESUMED:TURN-2")

    def test_endpoint_startup_sweeps_stale_lock_files(self) -> None:
        stale_id = "55555555-5555-4555-8555-555555555555"
        with ResumeHarness(resume_enabled=True) as h:
            r1 = h.send([core_user("TURN-1")], generation=1)
            self.assertEqual(r1.status, 200)
            note1 = claude_resume.read_resume_note(h.state, "conv-1")
            assert note1 is not None
            noted_lock = claude_resume.resume_dir(h.state) / f"claude-{note1['claude_session_id']}.lock"
            stale_lock = claude_resume.resume_dir(h.state) / f"claude-{stale_id}.lock"
            stale_lock.write_text("", encoding="utf-8")
            self.assertTrue(stale_lock.exists())
            self.assertTrue(noted_lock.exists())
            # Restarting the endpoint sweeps the unreferenced stale lock and keeps the noted lock.
            h.start_endpoint()
            self.assertFalse(stale_lock.exists(), "stale lock file should be removed at endpoint startup")
            self.assertTrue(noted_lock.exists(), "lock file named by current note must remain")


if __name__ == "__main__":
    unittest.main()
