"""The core's endpoint with the fake connector: sessions, cancel, compaction, the owner watch and draining."""

from __future__ import annotations

import contextlib
import ctypes
import errno
import http.client
import http.server
import importlib.util
import io
import json
import os
import pwd
import re
import resource
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from tests.core.fake_endpoint import RESUME_ERROR
from tests.core.support import ENV_PREFIX, HERE, ROOT, TOOLS, WIRE, Endpoint, Response, bound, pid_alive, user
from tests.core.temp_folders import socket_folder, temp_folder

CONFIG_PACKAGE = json.loads((ROOT / "bridge.json").read_text())["package"]


def session_pids(endpoint: Endpoint) -> list[int]:
    return [int(s["pid"]) for s in endpoint.status()["sessions"] if s.get("pid")]


class TokenNumbersTest(unittest.TestCase):
    def test_usage_keeps_the_last_request_and_the_total_consumed_sums_every_request(self) -> None:
        with Endpoint() as endpoint:
            response = endpoint.messages([user("CMD:ECHO")])
        self.assertEqual(response.text, "ECHO")
        # The fake CLI reports two model requests: 10/1/100 and 20/2/200.
        self.assertEqual(response.usage["input_tokens"], 20)
        self.assertEqual(response.usage["cache_read_input_tokens"], 200)
        consumed = response.consumed
        self.assertEqual(consumed["requests"], 2)
        self.assertEqual(consumed["input_tokens"], 30)
        self.assertEqual(consumed["output_tokens"], 3)
        self.assertEqual(consumed["cache_read_input_tokens"], 300)

    def test_a_request_that_ends_in_the_next_response_counts_once(self) -> None:
        with Endpoint() as endpoint:
            first = endpoint.messages([user('CMD:SPLIT read {"path": "a"}')], tools=TOOLS, headers=bound("c1", 1))
            call = first.tool_uses[0]
            history = [
                user('CMD:SPLIT read {"path": "a"}'),
                {"role": "assistant", "content": [{**call, "input": {"path": "a"}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call["id"], "content": "AAA"}]},
            ]
            second = endpoint.messages(history, tools=TOOLS, headers=bound("c1", 2))
            later = [
                *history,
                {"role": "assistant", "content": [{"type": "text", "text": "GOT:AAA"}]},
                user("CMD:ECHO"),
            ]
            third = endpoint.messages(later, tools=TOOLS, headers=bound("c1", 3))
        self.assertEqual(second.text, "GOT:AAA")
        # Both responses say how large the context is.
        for response in (first, second):
            self.assertEqual(response.usage["input_tokens"], 10)
            self.assertEqual(response.usage["cache_read_input_tokens"], 100)
        self.assertEqual(second.usage["output_tokens"], 9)
        # The second one adds only what the first had not reported, and names the part of its usage that is a repeat.
        self.assertEqual([first.consumed["requests"], first.consumed["output_tokens"]], [1, 1])
        self.assertNotIn("repeated", first.consumed)
        repeated = second.consumed["repeated"]
        self.assertEqual(
            repeated,
            {"input_tokens": 10, "output_tokens": 1, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 0},
        )
        self.assertEqual([second.consumed["requests"], second.consumed["output_tokens"]], [0, 8])
        self.assertEqual([second.consumed["input_tokens"], second.consumed["cache_read_input_tokens"]], [0, 0])
        self.assertEqual(third.consumed["requests"], 2)
        self.assertNotIn("repeated", third.consumed)

    def test_context_usage_sets_response_usage_without_emitting_consumed_and_pairs_with_consumed_event(self) -> None:
        with Endpoint() as endpoint:
            ctx_only = endpoint.messages([user("CMD:CTXONLY")])
            both = endpoint.messages([user("CMD:CTXANDCONSUMED")])
        # context-usage sets assistant-message usage without inserting into consumed or emitting <wire>_consumed.
        self.assertEqual(ctx_only.text, "CTXONLY")
        self.assertEqual(ctx_only.usage["input_tokens"], 40)
        self.assertEqual(ctx_only.usage["cache_read_input_tokens"], 400)
        self.assertEqual(ctx_only.consumed, {})
        # Pairing context-usage with an authoritative consumed event separates single-call context from billed total.
        self.assertEqual(both.text, "BOTH")
        self.assertEqual(both.usage["input_tokens"], 10)
        self.assertEqual(both.usage["cache_read_input_tokens"], 100)
        self.assertEqual(both.consumed["requests"], 1)
        self.assertEqual(both.consumed["input_tokens"], 30)
        self.assertEqual(both.consumed["output_tokens"], 3)
        self.assertEqual(both.consumed["cache_read_input_tokens"], 300)


class SessionRootTest(unittest.TestCase):
    def test_a_session_root_removed_while_the_endpoint_runs_is_made_again_for_the_next_request(self) -> None:
        with Endpoint() as endpoint:
            self.assertEqual(endpoint.messages([user("CMD:ECHO")]).text, "ECHO")
            root = endpoint.root / "s"
            # As a cleanup of the system's temporary folder would, while the endpoint runs.
            shutil.rmtree(root)
            response = endpoint.messages([user("CMD:ECHO")])
            self.assertEqual((response.status, response.text), (200, "ECHO"))
            self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
            # Once it is there again, the next request makes nothing and logs nothing.
            self.assertEqual(endpoint.messages([user("CMD:ECHO")]).text, "ECHO")
            log = (endpoint.root / "endpoint.log").read_text()
        self.assertEqual(log.count(f"the session folder {root} was missing, so the endpoint made it again"), 1, log)

    def test_a_file_where_the_session_root_belongs_is_left_as_at_start_and_not_reported_as_made(self) -> None:
        with Endpoint() as endpoint:
            root = endpoint.root / "s"
            shutil.rmtree(root)
            root.write_text("not a folder")
            # As at start: a file there is not replaced, and the request fails at the session's own folder.
            with self.assertRaises(ConnectionError):
                endpoint.messages([user("CMD:ECHO")])
            self.assertEqual(root.read_text(), "not a folder")
            log = (endpoint.root / "endpoint.log").read_text()
        self.assertNotIn("was missing, so the endpoint made it again", log)

    def test_a_session_root_removed_between_ensure_and_mkdtemp_is_retried_once(self) -> None:
        sys.path[:0] = [str(ROOT / "endpoint"), str(ROOT / "endpoint" / "core")]
        import provider_core  # noqa: PLC0415

        root = temp_folder(self, "session-root-toctou-") / "s"
        root.mkdir(mode=0o700)
        calls = 0

        class FakeProvider:
            session_root = root
            write_receipt = None

            def ensure_session_root(self) -> None:
                nonlocal calls
                calls += 1
                root.mkdir(mode=0o700, exist_ok=True)

        class FakeConnector:
            session_prefix = "s-"
            receipt_schema = "test.receipt"
            provider_id = "test"

            def request_controls(self, _body: dict[str, Any]) -> dict[str, Any]:
                return {}

            def receipt_fields(self, *_args: Any) -> dict[str, Any]:
                return {}

        raced = False

        def racing_make_temp(prefix: str = "", dir: Any = None) -> str:
            nonlocal raced
            parent = Path(dir)
            if not raced:
                raced = True
                shutil.rmtree(root)
            created = parent / f"{prefix}retried"
            created.mkdir(mode=0o700)
            return str(created)

        with mock.patch("provider_core.tempfile.mkdtemp", side_effect=racing_make_temp):
            session = provider_core.Session(
                FakeProvider(),  # type: ignore[arg-type]
                FakeConnector(),  # type: ignore[arg-type]
                {"model": "m", "messages": []},
                {"selector": "m", "identity": "m"},
                {"auth": "test"},
            )
        self.assertEqual(calls, 2)
        self.assertTrue(session.dir.is_dir())
        self.assertEqual(session.dir.parent, root)
        self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)


class TerminalSafetyTest(unittest.TestCase):
    def test_terminal_control_sequences_in_model_text_never_reach_pi(self) -> None:
        said = "A\x1b]0;title\x07\x1b[31mB\x1b]52;c;eA==\x07\u009b2J\x00C\tD\nE"
        with Endpoint() as endpoint:
            response = endpoint.messages([user("CMD:SAY " + json.dumps(said))])
        # Each control character goes, so no sequence can start, even one split across two deltas.
        self.assertEqual(response.text, "A]0;title[31mB]52;c;eA==2JC\tD\nE")

    def test_a_call_whose_arguments_are_not_an_object_is_refused_at_the_bridge_and_never_reaches_pi(self) -> None:
        with Endpoint() as endpoint:
            response = endpoint.messages([user('CMD:BADARGS read "not an object"')], tools=TOOLS)
            self.assertEqual(response.tool_uses, [])
            self.assertIn("arguments", response.text)
            self.assertEqual(response.stop_reason, "end_turn")

    def test_every_falsy_non_object_is_refused_too_and_never_stored_as_an_empty_object(self) -> None:
        for raw in ("false", "0", '""', "[]"):
            with self.subTest(arguments=raw), Endpoint() as endpoint:
                response = endpoint.messages([user(f"CMD:BADARGS read {raw}")], tools=TOOLS)
                self.assertEqual(response.tool_uses, [])
                self.assertIn("must be a JSON object", response.text)
                self.assertEqual(response.stop_reason, "end_turn")


def pi_retries(error: str) -> bool:
    """Whether Pi's own retry rule, from the installed Pi package, would retry this error text."""
    retry = ROOT / "node_modules/@earendil-works/pi-ai/dist/utils/retry.js"
    script = (
        f"import({json.dumps(retry.as_uri())}).then(m => process.stdout.write(String("
        "m.isRetryableAssistantError({stopReason: 'error', errorMessage: process.argv[1]}))))"
    )
    done = subprocess.run(["node", "-e", script, error], capture_output=True, text=True, check=True)  # nosec B603
    return done.stdout == "true"


class NativeStderrTest(unittest.TestCase):
    """The receipt keeps the end of the CLI's standard error, bounded and with secrets taken out, so a failed start
    can be diagnosed later."""

    def test_the_receipt_keeps_a_bounded_redacted_tail_of_the_clis_standard_error(self) -> None:
        noise = "x" * 3000
        # Credential-shaped values are built at run time, so the repository's secret scanner sees none.
        piece = "q1W2" + "e3R4" + "t5Y6"
        bearer = "Bearer " + piece * 3
        key = "sk" + "-" + "test" + "-" + "Zz09" * 6
        token = "token=" + "plain" + "SECRETVALUE"
        said = (
            f"{noise}\nMCP server pi: connection timed out after 33s\n"
            f"{token} Authorization: {bearer}\n"
            f"key {key} for person@example.com\x1b[31m\n"
        )
        with Endpoint() as endpoint:
            response = endpoint.messages([user("CMD:STDERR " + json.dumps(said))], headers={"x-pi-extension": "1"})
            self.assertEqual(response.text, "COMPLAINED")
            receipt = endpoint.wait_for(lambda: next((r for r in endpoint.receipts() if r.get("outcome")), None))
        tail = receipt["native_stderr"]
        self.assertLessEqual(len(tail), 500)
        self.assertIn("connection timed out after 33s", tail)
        hidden = ("plain" + "SECRETVALUE", piece, key, "person@example.com", "\x1b")
        for secret in hidden:
            self.assertNotIn(secret, tail)
        self.assertIn("[redacted]", tail)

    def test_a_cli_that_writes_nothing_to_standard_error_leaves_the_field_empty(self) -> None:
        with Endpoint() as endpoint:
            endpoint.messages([user("CMD:ECHO")], headers={"x-pi-extension": "1"})
            receipt = endpoint.wait_for(lambda: next((r for r in endpoint.receipts() if r.get("outcome")), None))
        self.assertIn("native_stderr", receipt)
        self.assertIsNone(receipt["native_stderr"])


class IdentityTest(unittest.TestCase):
    def test_status_names_the_resolved_state_folder_the_package_folder_and_the_code(self) -> None:
        with Endpoint() as endpoint:
            status = endpoint.status()
            self.assertEqual(status["state_dir"], os.path.realpath(endpoint.root / "state"))
        self.assertEqual(status["root"], os.path.realpath(ROOT))
        sys.path.insert(0, str(ROOT / "endpoint" / "core"))
        import provider_core  # noqa: PLC0415

        self.assertEqual(status["code"], provider_core.code_digest())


class FixtureHomeTest(unittest.TestCase):
    def test_a_fixture_endpoint_leaves_the_supplied_home_unchanged(self) -> None:
        home = temp_folder(self, "fake-home-")
        (home / ".local" / "state").mkdir(parents=True)
        env = {"HOME": str(home), f"{ENV_PREFIX}_STATE_DIR": "", "XDG_STATE_HOME": "", "XDG_CACHE_HOME": ""}
        before = sorted(str(p.relative_to(home)) for p in home.rglob("*"))
        with Endpoint(env=env) as endpoint:
            endpoint.messages([user("CMD:ECHO")], headers={"x-pi-extension": "1"})
            endpoint.messages([user('CMD:STDERR "a warning"')], headers={"x-pi-extension": "1"})
            endpoint.messages([user("CMD:FAIL 3")], headers={"x-pi-extension": "1"})
            endpoint.wait_for(lambda: len([r for r in endpoint.receipts() if r.get("outcome")]) >= 3)
        self.assertEqual(sorted(str(p.relative_to(home)) for p in home.rglob("*")), before)


class SilenceTest(unittest.TestCase):
    """A CLI that sends nothing during a turn for the silence limit ends that turn with an error naming the setting.
    A held tool call and an idle session wait for Pi, not for the CLI, and are not ended."""

    SETTING = f"{ENV_PREFIX}_SILENCE_SECONDS"

    def test_a_silent_cli_ends_the_turn_with_an_error_pi_does_not_retry(self) -> None:
        with Endpoint(env={self.SETTING: "2"}) as endpoint:
            started = time.monotonic()
            response = endpoint.messages([user("CMD:SLOW")], headers=bound("c1", 1))
            self.assertLess(time.monotonic() - started, 15)
            error = response.error or ""
            self.assertIn("sent nothing for 2 s", error)
            self.assertIn(self.SETTING, error)
            self.assertFalse(pi_retries(error), error)
            outcomes = endpoint.wait_for(lambda: [r["outcome"] for r in endpoint.receipts() if r.get("outcome")])
            self.assertEqual(outcomes, ["cli-silent"])
            endpoint.wait_for(lambda: endpoint.status()["sessions"] == [] or None)

    def test_a_held_call_and_an_idle_session_outlast_the_silence_limit(self) -> None:
        with Endpoint(env={self.SETTING: "1"}) as endpoint:
            first = endpoint.messages([user('CMD:TOOL read {"path": "a"}')], tools=TOOLS, headers=bound("c1", 1))
            self.assertEqual(first.stop_reason, "tool_use")
            call = first.tool_uses[0]
            time.sleep(2.5)
            history = [
                user('CMD:TOOL read {"path": "a"}'),
                {"role": "assistant", "content": [{**call, "input": {"path": "a"}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call["id"], "content": "AAA"}]},
            ]
            second = endpoint.messages(history, tools=TOOLS, headers=bound("c1", 2))
            self.assertEqual(second.text, "GOT:AAA", second.error)
            time.sleep(2.5)
            later = [
                *history,
                {"role": "assistant", "content": [{"type": "text", "text": "GOT:AAA"}]},
                user("CMD:ECHO"),
            ]
            third = endpoint.messages(later, tools=TOOLS, headers=bound("c1", 3))
            self.assertEqual(third.text, "ECHO", third.error)
            self.assertEqual(len({p["pid"] for p in endpoint.prompts()}), 1, "the same native served every turn")

    def after_one_turn(self, endpoint: Endpoint, *added: dict[str, Any]) -> tuple[Response, list[dict[str, Any]]]:
        """One finished turn, then a request with the `added` messages. Its answer, and the prompts the CLI got."""
        first = endpoint.messages([user("EARLIERTURN")], tools=TOOLS, headers=bound("c1", 1))
        self.assertEqual(first.text, "DONE", first.error)
        reply = {"role": "assistant", "content": [{"type": "text", "text": "DONE"}]}
        second = endpoint.messages([user("EARLIERTURN"), reply, *added], tools=TOOLS, headers=bound("c1", 2))
        return second, endpoint.prompts()

    def test_messages_that_arrive_together_go_to_the_idle_session_in_order(self) -> None:
        picture = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "QUJD"}}
        cases: dict[str, list[dict[str, Any]]] = {
            "two": [user("NOTICE"), user("ORDER")],
            "three, one with a picture": [
                user("NOTICE"),
                {"role": "user", "content": [{"type": "text", "text": "PICTURE"}, picture]},
                user("ORDER"),
            ],
            "two, one of them blank": [user("  "), user("NOTICE"), user("ORDER")],
        }
        for name, added in cases.items():
            with self.subTest(name), Endpoint() as endpoint:
                second, prompts = self.after_one_turn(endpoint, *added)
                self.assertEqual(second.text, "DONE", second.error)
                self.assertEqual(len({p["pid"] for p in prompts}), 1, "the same native served both turns")
                sent = json.dumps(prompts[-1]["prompt"])
                self.assertNotIn("EARLIERTURN", sent, "the conversation is not sent again")
                self.assertLess(sent.index("NOTICE"), sent.index("ORDER"))
                self.assertNotIn("NOTICEORDER", sent, "the messages stay apart")
                # The next turn finds both messages in the history the session holds.
                history = [user("EARLIERTURN"), {"role": "assistant", "content": "DONE"}, *added]
                third = endpoint.messages(
                    [*history, {"role": "assistant", "content": "DONE"}, user("LATER")],
                    tools=TOOLS,
                    headers=bound("c1", 3),
                )
                self.assertEqual(third.text, "DONE", third.error)
                self.assertEqual(len({p["pid"] for p in endpoint.prompts()}), 1, "the third turn goes on too")

    def test_an_idle_session_takes_no_tool_result_and_no_changed_history(self) -> None:
        result = {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "AAA"}]}
        answer = {"role": "assistant", "content": [{"type": "text", "text": "ELSEWHERE"}]}
        for name, added in {
            "a tool result": [result, user("ORDER")],
            "an answer": [user("NOTICE"), answer, user("ORDER")],
        }.items():
            with self.subTest(name), Endpoint() as endpoint:
                second, prompts = self.after_one_turn(endpoint, *added)
                self.assertEqual(second.text, "DONE", second.error)
                self.assertEqual(len({p["pid"] for p in prompts}), 2, "a new native got the whole conversation")
                self.assertIn("EARLIERTURN", json.dumps(prompts[-1]["prompt"]))

    def test_a_rate_limit_report_counts_as_output_and_reaches_the_receipt_but_not_pi(self) -> None:
        with Endpoint(env={self.SETTING: "2"}) as endpoint:
            # Three reports 1.2 s apart: the turn outlasts the limit only because each one counts.
            response = endpoint.messages([user("CMD:LIMITS 3 1.2")], headers=bound("c1", 1))
            self.assertEqual(response.text, "UNDER", response.error)
            self.assertNotIn("rate_limit", json.dumps(response.events))
            reported = {"status": "allowed", "rateLimitType": "five_hour"}
            limits = endpoint.wait_for(
                lambda: [r["rate_limit"] for r in endpoint.receipts() if r.get("rate_limit")], timeout=10
            )
            self.assertEqual(limits, [reported])


class ModelRejectedTest(unittest.TestCase):
    """A CLI that does not know the requested model ends the turn with one clear error that says the model list is
    being read again, and that Pi does not retry."""

    def test_a_rejected_model_is_a_clear_error_pi_does_not_retry(self) -> None:
        with Endpoint() as endpoint:
            response = endpoint.messages([user("CMD:NOMODEL")])
            outcomes = endpoint.wait_for(lambda: [r["outcome"] for r in endpoint.receipts() if r.get("outcome")])
        error = response.error or ""
        self.assertIn("does not offer the model fake-model", error)
        self.assertIn("model list", error)
        self.assertFalse(pi_retries(error), error)
        self.assertEqual(outcomes, ["model-rejected"])
        self.assertEqual(len([e for e in response.events if e[0] == "error"]), 1)


class ProgressTest(unittest.TestCase):
    def test_retry_progress_reaches_pi_as_a_stream_event_without_text(self) -> None:
        with Endpoint() as endpoint:
            response = endpoint.messages([user("CMD:RETRY 3")])
        self.assertEqual(response.text, "AFTER-RETRY")
        progress = [d[f"{WIRE}_progress"] for d in response.data("message_delta") if f"{WIRE}_progress" in d]
        self.assertEqual([p["info"]["attempt"] for p in progress], [1, 2, 3])
        self.assertEqual(progress[0]["info"]["max_retries"], 10)


class ErrorTextTest(unittest.TestCase):
    def test_pi_gets_one_readable_line_and_the_log_keeps_the_whole_error(self) -> None:
        with Endpoint() as endpoint:
            response = endpoint.messages([user("CMD:FAIL 400")])
            log = (endpoint.root / "endpoint.log").read_text()
        error = response.error or ""
        self.assertTrue(error.startswith("The CLI failed: overloaded."), error)
        self.assertNotIn("\n", error)
        self.assertLessEqual(len(error), 300)
        self.assertTrue(error.endswith("\u2026"), error)
        whole = "The CLI failed: overloaded. " + " ".join(f"word{i}" for i in range(400)) + " END-OF-DETAIL"
        self.assertTrue(whole.startswith(error[:-1] + " "), "cut at a word boundary")
        self.assertIn("END-OF-DETAIL", log)


class OpenFilesTest(unittest.TestCase):
    """Each open conversation holds a few files. macOS lets a process that launchd starts open 256 at first."""

    def test_many_open_conversations_are_served_where_the_system_starts_with_few_files(self) -> None:
        with Endpoint(open_files=64) as endpoint:
            replies = [endpoint.messages([user(f"CMD:ECHO {number}")]) for number in range(30)]
            open_now = len(endpoint.status()["sessions"])
            log = (endpoint.root / "endpoint.log").read_text()
        self.assertEqual([reply.error for reply in replies if reply.status != 200 or reply.error], [])
        self.assertEqual(open_now, 30, "the conversations are open at the same time")
        self.assertNotIn("Too many open files", log)

    def test_the_endpoint_takes_what_the_system_allows_but_always_a_finite_number(self) -> None:
        sys.path.insert(0, str(ROOT / "endpoint" / "core"))
        import provider_core  # noqa: PLC0415

        endless, finite, huge = resource.RLIM_INFINITY, 1048575, 1073741816
        for begins, most, refused, result, tries in (
            (256, endless, set(), "1048575", [finite]),
            (256, huge, set(), "1048575", [finite]),
            (256, 4096, set(), "4096", [4096]),
            (4096, 4096, set(), "4096", []),
            # What it starts with is finite only after a step down.
            (endless, endless, set(), "1048575", [finite]),
            (huge, huge, set(), "1048575", [finite]),
            # The system refuses.
            (256, endless, {finite}, "10240", [finite, 10240]),
            (256, endless, {finite, 10240}, "256", [finite, 10240]),
            (65536, endless, {finite}, "65536", [finite]),
            (endless, endless, {finite}, "10240", [finite, 10240]),
        ):
            asked: list[tuple[int, int]] = []

            def set_limit(_which: int, limits: tuple[int, int], no: set[int] = refused, to: Any = asked) -> None:
                to.append(limits)
                if limits[0] in no:
                    raise ValueError("invalid argument")

            limits = mock.patch.object(resource, "getrlimit", return_value=(begins, most))
            with limits, mock.patch.object(resource, "setrlimit", set_limit):
                given = provider_core.allow_open_files()
            # The hard limit stays as it is.
            self.assertEqual((given, asked), (result, [(wanted, most) for wanted in tries]), (begins, most, refused))

    def test_a_program_that_the_endpoint_starts_gets_a_finite_number_of_files(self) -> None:
        # Some programs close all files up to their limit as they start. Without an end they fail or never finish.
        for begins in (256, "$(ulimit -H -n)"):
            with self.subTest(begins=begins), Endpoint(open_files=begins) as endpoint:
                files = endpoint.messages([user("CMD:FILES")]).text
                self.assertRegex(files, r"^\d+$")
                self.assertTrue(256 < int(files) <= 1048575, files)

    def test_without_a_free_file_the_refusal_says_so_and_what_to_do(self) -> None:
        with Endpoint(open_files=64, most_files=64) as endpoint:
            replies = [endpoint.messages([user(f"CMD:ECHO {number}")]) for number in range(30)]
        refused = {reply.error for reply in replies if reply.error}
        text = json.loads((ROOT / "messages.json").read_text(encoding="utf-8"))["tooManyOpenFiles"]
        text = text.format(package=json.loads((ROOT / "bridge.json").read_text(encoding="utf-8"))["package"])
        self.assertEqual(refused, {text})

    def test_a_folder_that_could_not_be_deleted_is_deleted_later(self) -> None:
        sys.path.insert(0, str(ROOT / "endpoint" / "core"))
        import provider_core  # noqa: PLC0415

        root = temp_folder(self, "bc-later-")
        folder, sockets = root / "bcp-left", root / "bcs-left"
        folder.mkdir()
        sockets.mkdir()
        provider: Any = SimpleNamespace(unremoved=[], removing=threading.Lock())
        session: Any = SimpleNamespace(lock=threading.RLock(), dir=folder, socket_dir=sockets, provider=provider)
        # Deleting a folder needs a free file, so it fails while the endpoint has none.
        with mock.patch.object(shutil, "rmtree"), self.assertRaises(OSError):
            provider_core.Session._remove_folder(session)
        self.assertEqual(provider.unremoved, [folder, sockets])
        provider_core.Provider.remove_leftovers(provider)
        self.assertEqual(list(root.iterdir()), [])
        self.assertEqual(provider.unremoved, [])

    def test_a_folder_left_by_the_last_conversations_is_deleted_as_the_endpoint_stops(self) -> None:
        sys.path.insert(0, str(ROOT / "endpoint" / "core"))
        import provider_core  # noqa: PLC0415

        folder = temp_folder(self, "bc-stop-") / "bcp-left"
        folder.mkdir()
        provider: Any = object.__new__(provider_core.Provider)
        provider.stopping, provider.lock, provider.removing = threading.Event(), threading.RLock(), threading.Lock()
        provider.responding, provider.responses, provider.unremoved = threading.Condition(), 0, []
        # The close at the stop is what could not delete the folder, so no cleanup pass follows it.
        session: Any = SimpleNamespace(id="s", dir=folder, cleaned=threading.Event(), cleanup_errors=[])
        session.close = lambda *_args, **_kwargs: (provider.unremoved.append(folder), session.cleaned.set())
        provider.sessions = {"s": session}
        self.assertEqual(provider.stop(), [])
        self.assertFalse(folder.exists())


class SlowStatusEvidenceTest(unittest.TestCase):
    """What the endpoint records for a status request it answers too late. Evidence only: nothing it does changes."""

    def test_the_start_line_names_a_scheduling_priority(self) -> None:
        # A launchd job with no ProcessType runs the endpoint below a Pi window's priority, and under load such an
        # endpoint can leave status requests unanswered for many seconds. macOS moves a process's priority with load
        # and boosts, so a later reading need not match the one at start: the line is checked, not compared.
        with Endpoint() as endpoint:
            # The endpoint writes its ready file just before its start line, and answers only after that line.
            endpoint.status()
            log = (endpoint.root / "endpoint.log").read_text()
        line = next(line for line in log.splitlines() if "listening on" in line)
        found = re.search(r", scheduling priority (\d+)$", line)
        self.assertIsNotNone(found, line)
        if sys.platform == "darwin":
            # A Mach scheduling priority runs from 0 to 127.
            self.assertLessEqual(int(found.group(1)), 127, line)  # type: ignore[union-attr]

    def test_the_priority_is_what_ps_prints_for_the_endpoint_itself(self) -> None:
        # The value comes from ps for this process, read once, as the start line takes it; "unknown" when ps cannot run.
        sys.path.insert(0, str(ROOT / "endpoint" / "core"))
        import provider_core  # noqa: PLC0415

        folder = temp_folder(self, "bc-ps-")
        asked = folder / "asked"
        ps = folder / "ps"
        ps.write_text(f'#!/bin/sh\necho "$@" > "{asked}"\necho " 42"\n')
        ps.chmod(0o755)
        with mock.patch.object(provider_core, "PS", str(ps)):
            self.assertEqual(provider_core.scheduling_priority(), "42")
        self.assertEqual(asked.read_text().split(), ["-o", "pri=", "-p", str(os.getpid())])
        with mock.patch.object(provider_core, "PS", str(folder / "missing")):
            self.assertEqual(provider_core.scheduling_priority(), "unknown")

    def test_a_status_answer_whose_client_left_is_one_log_line(self) -> None:
        # Pi's status request gives up after 800 ms. An answer written after that is logged with how long it took and
        # how busy the endpoint was, instead of a traceback.
        sys.path.insert(0, str(ROOT / "endpoint" / "core"))
        import provider_core  # noqa: PLC0415

        server = provider_core.Server(("127.0.0.1", 0), provider_core.Handler, bind_and_activate=False)
        self.addCleanup(server.server_close)
        provider = mock.Mock()
        provider.status.return_value = {"package": CONFIG_PACKAGE, "sessions": [{"state": "idle"}, {"state": "held"}]}
        server.provider = provider  # type: ignore[attr-defined]
        ours, theirs = socket.socketpair()
        self.addCleanup(ours.close)
        theirs.sendall(b"GET /status HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        theirs.close()
        lines: list[str] = []
        with mock.patch.object(provider_core, "log", lines.append):
            server.finish_request(ours, ("127.0.0.1", 1))
        self.assertEqual(len(lines), 1, lines)
        self.assertRegex(
            lines[0],
            r"^a status request's client left before its answer was written, \d+\.\d s after the connection was "
            r"accepted \(2 open sessions, \d+ threads; BrokenPipeError\)$",
        )

    def test_server_bind_skips_fqdn_and_fails_immediately_on_listen_eaddrinuse(self) -> None:
        sys.path.insert(0, str(ROOT / "endpoint" / "core"))
        import provider_core  # noqa: PLC0415

        with mock.patch("socket.getfqdn", side_effect=AssertionError("reverse DNS lookup in server_bind")):
            server = provider_core.bind_server("127.0.0.1", 0)
            self.addCleanup(server.server_close)
            self.assertEqual(server.server_name, "127.0.0.1")
            self.assertGreater(server.server_port, 0)

        activate_calls = 0

        def fail_listen(_srv: Any) -> None:
            nonlocal activate_calls
            activate_calls += 1
            raise OSError(errno.EADDRINUSE, "Address already in use")

        with (
            mock.patch.object(provider_core.Server, "server_activate", fail_listen),
            mock.patch("time.sleep") as sleep_mock,
        ):
            with self.assertRaises(OSError) as raised:
                provider_core.bind_server("127.0.0.1", 0)
            self.assertEqual(raised.exception.errno, errno.EADDRINUSE)
            self.assertEqual(activate_calls, 1)
            sleep_mock.assert_not_called()

        bind_calls = 0

        def fail_bind(_srv: Any) -> None:
            nonlocal bind_calls
            bind_calls += 1
            raise OSError(errno.EADDRINUSE, "Address already in use")

        with (
            mock.patch.object(provider_core.Server, "server_bind", fail_bind),
            mock.patch("time.sleep") as sleep_mock,
        ):
            with self.assertRaises(OSError) as raised:
                provider_core.bind_server("127.0.0.1", 0)
            self.assertEqual(raised.exception.errno, errno.EADDRINUSE)
            self.assertEqual(bind_calls, 1)
            sleep_mock.assert_not_called()


class ToolCallTest(unittest.TestCase):
    def test_a_held_tool_call_is_answered_by_pi_result_on_the_same_native(self) -> None:
        with Endpoint() as endpoint:
            first = endpoint.messages([user('CMD:TOOL read {"path": "a"}')], tools=TOOLS, headers=bound("c1", 1))
            self.assertEqual(first.stop_reason, "tool_use")
            call = first.tool_uses[0]
            self.assertEqual(call["name"], "read")
            history = [
                user('CMD:TOOL read {"path": "a"}'),
                {"role": "assistant", "content": [{**call, "input": {"path": "a"}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call["id"], "content": "AAA"}]},
            ]
            second = endpoint.messages(history, tools=TOOLS, headers=bound("c1", 2))
            self.assertEqual(second.text, "GOT:AAA")
            self.assertEqual(len(endpoint.prompts()), 1, "the answer went to the same native, not a replay")

    def test_the_receipt_records_that_the_cli_listed_the_bridges_tools(self) -> None:
        with Endpoint() as endpoint:
            first = endpoint.messages([user('CMD:TOOL read {"path": "a"}')], tools=TOOLS, headers=bound("c1", 1))
            self.assertEqual(first.stop_reason, "tool_use")
            call = first.tool_uses[0]
            history = [
                user('CMD:TOOL read {"path": "a"}'),
                {"role": "assistant", "content": [{**call, "input": {"path": "a"}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call["id"], "content": "AAA"}]},
            ]
            self.assertEqual(endpoint.messages(history, tools=TOOLS, headers=bound("c1", 2)).text, "GOT:AAA")
            listed = endpoint.wait_for(
                lambda: [r["bridge_tools_listed"] for r in endpoint.receipts() if r.get("bridge_tools_listed")]
            )
            self.assertTrue(listed, "the bridge told the endpoint before answering tools/list")
            self.assertEqual(listed[0]["tools"], len(TOOLS))

    def test_a_reloaded_history_reaches_the_native_with_tool_calls_as_sentences(self) -> None:
        history = [
            user("Read it."),
            {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_9", "name": "read", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_9", "content": "x"}]},
            user("CMD:ECHO"),
        ]
        with Endpoint() as endpoint:
            endpoint.messages(history, tools=TOOLS)
            prompt = endpoint.prompts()[0]["prompt"]
        self.assertIn("you called the tool fake__read through your tool interface", prompt)
        self.assertNotIn("[tool call", prompt)


class SocketPathTest(unittest.TestCase):
    """A session's tool-server socket path does not grow with the depth of the session folder or TMPDIR: a Unix socket
    path holds at most 104 bytes on macOS."""

    def test_a_deep_session_folder_still_runs_tools(self) -> None:
        deep = "/".join(["d" * 40] * 3)
        with Endpoint(sessions=deep) as endpoint:
            self.assertGreater(len(str(endpoint.root / deep)), 104)
            first = endpoint.messages([user('CMD:TOOL read {"path": "a"}')], tools=TOOLS, headers=bound("c1", 1))
            self.assertEqual(first.stop_reason, "tool_use", first.error)


class SettingPathsCommandTest(unittest.TestCase):
    """endpoint.py setting-paths prints the paths exactly: script/setup reads and writes the files they name, so a path
    is never scrubbed, even where a folder's name looks like an e-mail address or a key."""

    def test_paths_with_email_and_key_shaped_folders_come_out_unchanged(self) -> None:
        sys.path.insert(0, str(ROOT / "endpoint" / "core"))
        import provider_core  # noqa: PLC0415

        key_shaped = "".join(("Ab12", "Cd34", "Ef56", "Gh78", "Ij90", "Kl12", "Mn34", "Op56", "Qr78"))
        settings = f"/Users/alice@example.com/{key_shaped}/settings.json"
        inherited = f"/Users/alice@example.com/{key_shaped}/config.json"

        class Paths:
            def setting_paths(self) -> dict[str, Any]:
                return {"file": settings, "inherit": [inherited]}

        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            status = provider_core.print_setting_paths([Paths()])  # type: ignore[list-item]
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(printed.getvalue()), {"file": settings, "inherit": [inherited]})


class SocketFolderCancelTest(unittest.TestCase):
    """A session closed while its start is under way never holds a socket folder: start makes the folder only while
    the session is open, under the session's lock, and close removes whatever folder exists then."""

    def session(self, root: Path, closed: bool) -> Any:
        sys.path.insert(0, str(ROOT / "endpoint" / "core"))
        import provider_core  # noqa: PLC0415

        session = provider_core.Session.__new__(provider_core.Session)
        session.connector = types.SimpleNamespace(result_part_chars=None)  # type: ignore[assignment]
        session.receipt = {}
        session.lock = threading.RLock()
        session.closed = closed
        session.dir = root / "run"
        session.dir.mkdir()
        session.socket_dir = None
        return session

    def test_a_start_after_the_close_makes_no_socket_folder(self) -> None:
        sys.path.insert(0, str(ROOT / "endpoint" / "core"))
        import provider_core  # noqa: PLC0415

        root = temp_folder(self, "sk-")
        sockets = root / "sockets"
        sockets.mkdir()
        session = self.session(root, closed=True)
        body = {"tools": [{"name": "read", "description": "", "input_schema": {"type": "object"}}]}
        with (
            mock.patch.object(provider_core, "SOCKET_ROOT", str(sockets)),
            self.assertRaises(provider_core.ProviderError) as caught,
        ):
            session.start(body, {})
        self.assertEqual(caught.exception.outcome, "canceled")
        self.assertEqual(list(sockets.iterdir()), [], "no socket folder is left")

    def test_a_close_after_the_folder_is_made_removes_it(self) -> None:
        sys.path.insert(0, str(ROOT / "endpoint" / "core"))
        import provider_core  # noqa: PLC0415

        root = temp_folder(self, "sk-")
        sockets = root / "sockets"
        sockets.mkdir()
        session = self.session(root, closed=False)
        with mock.patch.object(provider_core, "SOCKET_ROOT", str(sockets)):
            folder = session.make_socket_folder()
        self.assertTrue(folder.is_dir())
        session.closed = True
        session._remove_folder()
        self.assertEqual(list(sockets.iterdir()), [])


class RewrittenHistoryTest(unittest.TestCase):
    """An earlier message rewritten in Pi (an edit in the session tree) while a tool call is held must reach a fresh
    native with the new history, never the held native that still holds the old one."""

    def test_a_rewritten_earlier_message_starts_a_fresh_native_with_the_new_history(self) -> None:
        asked = 'Say BLUE. CMD:TOOL read {"path": "a"}'
        with Endpoint() as endpoint:
            first = endpoint.messages([user(asked)], tools=TOOLS, headers=bound("c1", 1))
            self.assertEqual(first.stop_reason, "tool_use")
            call = first.tool_uses[0]
            held_pid = session_pids(endpoint)
            history = [
                user(asked.replace("BLUE", "GREEN")),
                {"role": "assistant", "content": [{**call, "input": {"path": "a"}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call["id"], "content": "AAA"}]},
            ]
            second = endpoint.messages(history, tools=TOOLS, headers=bound("c1", 2))
            prompts = endpoint.prompts()
            self.assertEqual(len(prompts), 2, "the rewritten history went to a new native")
            self.assertNotEqual(prompts[1]["pid"], held_pid[0])
            self.assertIn("Say GREEN", json.dumps(prompts[1]["prompt"]))
            self.assertNotIn("Say BLUE", json.dumps(prompts[1]["prompt"]))
            self.assertIn("AAA", json.dumps(prompts[1]["prompt"]), "the tool result came with the new history")
            self.assertIsNone(second.error)
            outcomes = endpoint.wait_for(lambda: [r["outcome"] for r in endpoint.receipts() if r.get("outcome")])
            self.assertIn("replaced", outcomes)


class HistoryImageTest(unittest.TestCase):
    """A fresh native seeded from Pi's history receives each image of that history as an image, a user's and a tool
    result's alike, never a placeholder."""

    PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="

    def test_a_reloaded_history_carries_its_user_and_tool_result_images(self) -> None:
        image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": self.PNG}}
        history: list[dict[str, Any]] = [
            {"role": "user", "content": [{"type": "text", "text": "Here is a picture."}, image]},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_7", "name": "read", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_7", "content": [image]}]},
            user("CMD:ECHO"),
        ]
        with Endpoint() as endpoint:
            response = endpoint.messages(history, tools=TOOLS)
            self.assertEqual(response.text, "ECHO", response.error)
            prompt = endpoint.prompts()[0]["prompt"]
        self.assertIsInstance(prompt, list)
        images = [p for p in prompt if isinstance(p, dict) and p.get("type") == "image"]
        self.assertEqual([i["source"]["data"] for i in images], [self.PNG, self.PNG])
        text = json.dumps(prompt)
        self.assertNotIn("attachment-not-carried", text)
        self.assertNotIn("[image]", text)


class OneShotTest(unittest.TestCase):
    def test_a_marked_request_without_a_conversation_ends_with_its_response(self) -> None:
        with Endpoint() as endpoint:
            response = endpoint.messages([user("CMD:ECHO")], headers={"x-pi-extension": "1"})
            self.assertEqual(response.text, "ECHO")
            receipts = endpoint.wait_for(endpoint.receipts)
            self.assertTrue(receipts[0].get("one_shot"))
            self.assertEqual(receipts[0]["outcome"], "end_turn")
            self.assertEqual(endpoint.wait_for(lambda: not endpoint.status()["sessions"]), True)

    def test_a_summary_request_during_compaction_is_not_ended_by_the_conversation_cancel(self) -> None:
        with Endpoint() as endpoint:
            endpoint.messages([user("CMD:ECHO")], headers=bound("c1", 1))
            results: dict[str, Response] = {}
            summary = threading.Thread(
                target=lambda: results.setdefault(
                    "summary", endpoint.messages([user("CMD:SLOW")], headers={"x-pi-extension": "1"}, timeout=60)
                )
            )
            summary.start()
            endpoint.wait_for(lambda: len(endpoint.status()["sessions"]) == 2)
            # Compaction commits: the extension cancels the conversation's bound session.
            status, answer = endpoint.post(
                "/v1/conversation/cancel", {"conversation": "c1", "generation": 1, "reason": "compaction"}
            )
            self.assertEqual(status, 200)
            self.assertEqual(len(answer["canceled"]), 1)
            unbound = [s for s in endpoint.status()["sessions"] if s["conversation"] is None]
            self.assertEqual(len(unbound), 1, "the one-shot summary session is still running")
            summary.join(60)
            self.assertEqual(results["summary"].text, "DONE")


class ResumeFailedTest(unittest.TestCase):
    """A connector can resume a saved conversation. When that fails, Pi gets an answer or an error, in every order."""

    def test_a_resume_that_fails_before_output_gives_one_fresh_session_in_the_same_response(self) -> None:
        for way in ("raise", "queue"):
            with self.subTest(way=way), Endpoint() as endpoint:
                endpoint.log.with_suffix(".resume").write_text(way)
                answer = endpoint.messages([user("CMD:ECHO")], headers=bound("c1", 1))
                self.assertEqual(answer.text, "ECHO", answer.error)
                self.assertEqual(len(endpoint.prompts()), 1, "one fresh session")

    def test_a_second_failure_in_the_same_response_reaches_pi_as_an_error(self) -> None:
        for way in ("raise", "queue"):
            with self.subTest(way=way), Endpoint() as endpoint:
                endpoint.log.with_suffix(".resume").write_text(f"{way}\n{way}")
                answer = endpoint.messages([user("CMD:ECHO")], headers=bound("c1", 1))
                self.assertIn(RESUME_ERROR, str(answer.error))
                self.assertEqual(endpoint.prompts(), [], "no third session")
                self.assertEqual(endpoint.status()["sessions"], [])

    def test_a_resume_that_fails_after_its_tool_call_reaches_pi_as_an_error_and_ends_the_session(self) -> None:
        with Endpoint() as endpoint:
            endpoint.log.with_suffix(".resume").write_text("after-call")
            question = user('CMD:TOOL read {"path": "a"}')
            first = endpoint.messages([question], tools=TOOLS, headers=bound("c1", 1))
            self.assertEqual(first.stop_reason, "tool_use", first.error)
            call = first.tool_uses[0]
            result = {"type": "tool_result", "tool_use_id": call["id"], "content": "AAA"}
            history = [
                question,
                {"role": "assistant", "content": [{**call, "input": {"path": "a"}}]},
                {"role": "user", "content": [result]},
            ]
            second = endpoint.messages(history, tools=TOOLS, headers=bound("c1", 2))
            self.assertIn(RESUME_ERROR, str(second.error))
            self.assertEqual(endpoint.status()["sessions"], [])


class CompactionTest(unittest.TestCase):
    def test_after_a_compaction_the_next_request_opens_a_fresh_native_with_the_compacted_history_quickly(
        self,
    ) -> None:
        with Endpoint() as endpoint:
            endpoint.messages(
                [user("EARLIERTURN"), {"role": "assistant", "content": "ok"}, user("CMD:ECHO")], headers=bound("c1", 1)
            )
            old = session_pids(endpoint)
            endpoint.post("/v1/conversation/cancel", {"conversation": "c1", "generation": 1, "reason": "compaction"})
            compacted = [user("Summary of the conversation so far."), user("CMD:ECHO")]
            started = time.monotonic()
            response = endpoint.messages(compacted, headers=bound("c1", 2))
            elapsed = time.monotonic() - started
            self.assertEqual(response.text, "ECHO")
            self.assertLess(elapsed, 5, "the first turn after a compaction starts at once")
            prompts = endpoint.prompts()
            self.assertIn("Summary of the conversation so far.", prompts[-1]["prompt"])
            self.assertNotIn("EARLIERTURN", prompts[-1]["prompt"])
            self.assertNotEqual(prompts[-1]["pid"], prompts[0]["pid"])
            for pid in old:
                self.assertFalse(endpoint.wait_for(lambda pid=pid: not pid_alive(pid)) is False, pid)

    def test_a_cancel_during_a_held_tool_then_a_compaction_leaves_no_native_or_held_call(self) -> None:
        with Endpoint() as endpoint:
            first = endpoint.messages([user("CMD:TOOL bash {}")], tools=TOOLS, headers=bound("c1", 1))
            self.assertEqual(first.stop_reason, "tool_use")
            pids = session_pids(endpoint)
            endpoint.post("/v1/conversation/cancel", {"conversation": "c1", "generation": 1, "reason": "abort"})
            endpoint.post("/v1/conversation/cancel", {"conversation": "c1", "generation": 1, "reason": "compaction"})
            self.assertTrue(endpoint.wait_for(lambda: not endpoint.status()["sessions"]))
            for pid in pids:
                self.assertTrue(endpoint.wait_for(lambda pid=pid: not pid_alive(pid)), pid)
            receipt = endpoint.wait_for(endpoint.receipts)[0]
            self.assertEqual(receipt["outcome"], "canceled")
            self.assertEqual(len(receipt["released_calls"]), 1)

    def test_a_late_request_of_a_canceled_generation_is_refused(self) -> None:
        with Endpoint() as endpoint:
            endpoint.post("/v1/conversation/cancel", {"conversation": "c1", "generation": 5, "reason": "abort"})
            response = endpoint.messages([user("CMD:ECHO")], headers=bound("c1", 4))
            self.assertEqual(response.status, 409)


class OwnerWatchTest(unittest.TestCase):
    def test_a_session_ends_soon_after_its_pi_process_ends_and_a_live_owner_keeps_its_session(self) -> None:
        sys.path.insert(0, str(ROOT / "endpoint" / "core"))
        import provider_core  # noqa: PLC0415

        owner = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            with Endpoint(env={f"{ENV_PREFIX}_OWNER_WATCH_SECONDS": "0.3"}) as endpoint:
                observed = provider_core.process_start(owner.pid)
                self.assertIsNotNone(observed)
                assert observed is not None
                started = round(observed)
                header = {"x-pi-process": f"{owner.pid}:{started}"}
                endpoint.messages([user("CMD:TOOL bash {}")], tools=TOOLS, headers=bound("c1", 1, **header))
                time.sleep(1.5)
                self.assertEqual(len(endpoint.status()["sessions"]), 1, "a live owner keeps its session")
                owner.kill()
                owner.wait()
                self.assertTrue(endpoint.wait_for(lambda: not endpoint.status()["sessions"], timeout=10))
                receipt = endpoint.wait_for(endpoint.receipts)[0]
                self.assertEqual(receipt["outcome"], "owner-gone")
        finally:
            if owner.poll() is None:
                owner.kill()


class CatalogProofTest(unittest.TestCase):
    def test_only_the_opt_in_catalog_request_checks_the_subscription_and_leaves_the_body_unchanged(self) -> None:
        with Endpoint() as endpoint:
            config = json.loads((ROOT / "bridge.json").read_text())
            record = {
                "schema": f"{config['schemaPrefix']}.catalog.v1",
                "provider": config["provider"],
                "models": [{"id": "example-model", "name": "Model"}],
                "observedAt": 1750000000123,
            }
            folder = endpoint.state / "catalog"
            folder.mkdir()
            expected = json.dumps(record).encode()
            (folder / f"{config['provider']}.json").write_bytes(expected)
            marker = endpoint.log.with_suffix(".proof")

            def catalog(headers: dict[str, str]) -> tuple[int, bytes, str | None]:
                with contextlib.closing(endpoint.connection()) as conn:
                    conn.request("GET", "/v1/models", headers=headers)
                    response = conn.getresponse()
                    return response.status, response.read(), response.getheader("x-pi-subscription-account")

            self.assertEqual(catalog({}), (200, expected, None))
            self.assertEqual(catalog({"X-Pi-Subscription-Proof": "0"}), (200, expected, None))
            self.assertFalse(marker.exists())
            proof_request = {"X-Pi-Subscription-Proof": "1"}
            self.assertEqual(catalog(proof_request), (200, expected, "example:00000000000000000000000000000000"))
            self.assertTrue(marker.exists())
            # The fake connector refuses its second check. The server must not return the first check's account.
            self.assertEqual(catalog(proof_request), (200, expected, None))
            self.assertEqual(catalog({}), (200, expected, None))
            self.assertEqual(endpoint.prompts(), [])


NO_OVERAGE = {"X-Pi-Subscription-No-Overage": "1"}
# Each refusal starts "Request refused" and gives its reason. Each names billing, which Pi does not retry.
REFUSAL_UNKNOWN = (
    "Request refused: the bridge has no fresh reading that shows billing beyond the subscription is off, and"
    " X-Pi-Subscription-No-Overage forbids that billing."
)
# It names the bridge's own CLI (or "the serving provider" when the bridge cannot bill overage), checked below.
REFUSAL_POSSIBLE = json.loads((ROOT / "messages.json").read_text(encoding="utf-8"))["noOveragePossible"]
REFUSAL_UNENFORCED = (
    "Request refused: the serving endpoint's status did not confirm X-Pi-Subscription-No-Overage enforcement,"
    " so billing beyond the subscription is not ruled out."
)
REFUSAL_UNVERIFIED = (
    "Request refused: the bridge could not confirm X-Pi-Subscription-No-Overage enforcement because the serving"
    " endpoint gave no usable status reply, so billing beyond the subscription is not ruled out."
)
REFUSALS = {
    "noOverageUnknown": REFUSAL_UNKNOWN,
    "noOveragePossible": REFUSAL_POSSIBLE,
    "noOverageUnenforced": REFUSAL_UNENFORCED,
    "noOverageUnverified": REFUSAL_UNVERIFIED,
}
SIX_HOURS = 6 * 60 * 60


def set_overage(endpoint: Endpoint, can_cover: bool | None, age: float = 0.0) -> None:
    """The fake connector's overage reading, `age` seconds old; None removes it (not known)."""
    path = endpoint.log.with_suffix(".overage")
    if can_cover is None:
        path.unlink(missing_ok=True)
    else:
        path.write_text(json.dumps({"canCover": can_cover, "observedAt": time.time() - age}))


class PaidCreditsTest(unittest.TestCase):
    """Once the plan is used up, a request that would run on paid credits is refused, unless the person's settings
    file says to continue on them."""

    RESET = "2030-01-01T00:00:00Z"
    # The same moment on the person's own clock, which these endpoints keep in New York.
    RESET_WORDS = "Monday, December 31 at 7:00 PM EST"

    def endpoint(self, settings: dict[str, Any] | None = None) -> Endpoint:
        """An endpoint with its own agent folder, holding `settings` when given."""
        self.agent = Path(temp_folder(self, "paid-"))
        if settings is not None:
            self.save(settings)
        endpoint = Endpoint(env={"PI_CODING_AGENT_DIR": str(self.agent), "TZ": "America/New_York"})
        self.addCleanup(endpoint.__exit__, None, None, None)
        return endpoint.__enter__()

    def save(self, settings: dict[str, Any]) -> None:
        package = json.loads((ROOT / "bridge.json").read_text())["package"]
        self.settings_file = self.agent / f"{package}.json"
        self.settings_file.write_text(json.dumps(settings))

    def spend(self, endpoint: Endpoint, model: str | None = None) -> None:
        endpoint.log.with_suffix(".paid").write_text(
            json.dumps({"model": model, "limit": "weekly limit", "resetAt": self.RESET})
        )

    def test_by_default_a_request_that_would_run_on_paid_credits_reaches_no_model(self) -> None:
        endpoint = self.endpoint({"docsTrim": True})
        self.spend(endpoint)
        reply = endpoint.messages([user("CMD:ECHO")])
        self.assertEqual(reply.status, 429)
        self.assertEqual(reply.headers.get("x-should-retry"), "false")
        error = reply.body["error"]
        self.assertEqual((error["type"], error["code"]), ("subscription_exhausted", "insufficient_quota"))
        for part in ("weekly limit", self.RESET_WORDS, "allowPaidCredits", str(self.settings_file)):
            self.assertIn(part, error["message"])
        # The extension adds the status to a refusal, and Pi retries most messages that name 429.
        self.assertFalse(pi_retries(f"{error['message']} (HTTP 429)"), error["message"])
        self.assertEqual(endpoint.prompts(), [])

    def test_a_person_can_choose_to_continue_on_paid_credits_without_a_restart(self) -> None:
        endpoint = self.endpoint()
        self.spend(endpoint)
        self.assertEqual(endpoint.messages([user("CMD:ECHO")]).status, 429)
        self.save({"allowPaidCredits": True})
        self.assertEqual(endpoint.messages([user("CMD:ECHO")]).text, "ECHO")

    def test_credits_that_are_on_block_nothing_while_the_plan_has_allowance_left(self) -> None:
        endpoint = self.endpoint()
        set_overage(endpoint, True)
        self.assertEqual(endpoint.messages([user("CMD:ECHO")]).text, "ECHO")

    def test_a_turn_that_starts_to_run_on_paid_credits_ends_before_its_next_request(self) -> None:
        endpoint = self.endpoint({"docsTrim": True})
        reply = endpoint.messages([user("CMD:PAID")])
        self.assertNotIn("AFTER", reply.text)
        errors = reply.data("error")
        self.assertEqual(len(errors), 1)
        error = errors[0]["error"]
        self.assertEqual((error["type"], error["code"]), ("subscription_exhausted", "insufficient_quota"))
        for part in ("weekly limit", self.RESET_WORDS, "allowPaidCredits", str(self.settings_file)):
            self.assertIn(part, error["message"])
        self.assertIn("may have been charged", error["message"])
        self.assertFalse(pi_retries(error["message"]), error["message"])
        receipt = endpoint.wait_for(endpoint.receipts)[0]
        self.assertEqual(receipt["outcome"], "paid-credits")
        time.sleep(1)
        self.assertNotIn("NEXT REQUEST", [row["prompt"] for row in endpoint.prompts()])

    def test_a_turn_continues_on_paid_credits_when_the_person_allowed_them(self) -> None:
        endpoint = self.endpoint({"allowPaidCredits": True})
        self.assertEqual(endpoint.messages([user("CMD:PAID")]).text, "AFTER")
        self.assertIn("NEXT REQUEST", [row["prompt"] for row in endpoint.prompts()])

    def test_a_limit_of_another_model_blocks_nothing(self) -> None:
        endpoint = self.endpoint()
        self.spend(endpoint, model="another-model")
        self.assertEqual(endpoint.messages([user("CMD:ECHO")]).text, "ECHO")


class NoOverageTest(unittest.TestCase):
    def proof(self, endpoint: Endpoint, headers: dict[str, str]) -> dict[str, str]:
        config = json.loads((ROOT / "bridge.json").read_text())
        folder = endpoint.state / "catalog"
        folder.mkdir(exist_ok=True)
        record = {
            "schema": f"{config['schemaPrefix']}.catalog.v1",
            "provider": config["provider"],
            "models": [{"id": "example-model", "name": "Model"}],
        }
        (folder / f"{config['provider']}.json").write_text(json.dumps(record))
        with contextlib.closing(endpoint.connection()) as conn:
            conn.request("GET", "/v1/models", headers=headers)
            response = conn.getresponse()
            response.read()
            self.assertEqual(response.status, 200)
            return {name.lower(): value for name, value in response.getheaders()}

    def assert_refused(self, reply: Response, text: str) -> None:
        self.assertEqual(reply.status, 429)
        self.assertEqual(reply.headers.get("x-pi-subscription-refusal"), "no-overage")
        self.assertEqual(reply.headers.get("x-should-retry"), "false")
        self.assertNotIn("retry-after", reply.headers)
        self.assertEqual(reply.body["type"], "error")
        error = reply.body["error"]
        self.assertEqual(
            (error["type"], error["code"], error["message"]),
            ("subscription_exhausted", "insufficient_quota", text),
        )

    def test_a_proof_attests_enforcement_and_reports_extra_usage_only_from_a_fresh_reading(self) -> None:
        with Endpoint() as endpoint:
            plain = self.proof(endpoint, {})
            self.assertNotIn("x-pi-subscription-no-overage-enforced", plain)
            self.assertNotIn("x-pi-subscription-extra-usage", plain)
            proof = {"X-Pi-Subscription-Proof": "1"}
            unknown = self.proof(endpoint, proof)
            self.assertEqual(unknown.get("x-pi-subscription-no-overage-enforced"), "true")
            self.assertNotIn("x-pi-subscription-extra-usage", unknown)
            set_overage(endpoint, False)
            self.assertEqual(self.proof(endpoint, proof).get("x-pi-subscription-extra-usage"), "false")
            set_overage(endpoint, True)
            self.assertEqual(self.proof(endpoint, proof).get("x-pi-subscription-extra-usage"), "true")
            set_overage(endpoint, False, age=SIX_HOURS + 60)
            stale = self.proof(endpoint, proof)
            self.assertEqual(stale.get("x-pi-subscription-no-overage-enforced"), "true")
            self.assertNotIn("x-pi-subscription-extra-usage", stale)

    def test_a_request_that_forbids_overage_runs_only_while_a_fresh_reading_says_overage_cannot_cover_it(
        self,
    ) -> None:
        with Endpoint() as endpoint:
            self.assert_refused(endpoint.messages([user("CMD:ECHO")], headers=NO_OVERAGE), REFUSAL_UNKNOWN)
            set_overage(endpoint, True)
            self.assert_refused(endpoint.messages([user("CMD:ECHO")], headers=NO_OVERAGE), REFUSAL_POSSIBLE)
            set_overage(endpoint, False, age=SIX_HOURS + 60)
            self.assert_refused(endpoint.messages([user("CMD:ECHO")], headers=NO_OVERAGE), REFUSAL_UNKNOWN)
            self.assertEqual(endpoint.prompts(), [], "a refused request reaches no model")
            set_overage(endpoint, False)
            self.assertEqual(endpoint.messages([user("CMD:ECHO")], headers=NO_OVERAGE).text, "ECHO")

    def test_a_request_without_the_header_is_served_as_before(self) -> None:
        with Endpoint() as endpoint:
            set_overage(endpoint, True)
            reply = endpoint.messages([user("CMD:ECHO")])
            self.assertEqual((reply.status, reply.text), (200, "ECHO"))
            self.assertEqual(endpoint.messages([user("CMD:OVERAGE")]).text, "AFTER")

    def test_overage_shown_during_a_turn_that_forbids_it_ends_the_turn_with_the_refusal(self) -> None:
        with Endpoint() as endpoint:
            set_overage(endpoint, False)
            reply = endpoint.messages([user("CMD:OVERAGE")], headers=NO_OVERAGE)
            self.assertNotIn("AFTER", reply.text)
            errors = reply.data("error")
            self.assertEqual(len(errors), 1)
            error = errors[0]["error"]
            self.assertEqual(
                (error["type"], error["code"], error["message"]),
                ("subscription_exhausted", "insufficient_quota", REFUSAL_POSSIBLE),
            )
            receipt = endpoint.wait_for(endpoint.receipts)[0]
            self.assertEqual(receipt["outcome"], "no-overage")

    def overage_at_handoff(self, tool: str) -> tuple[Endpoint, Response, dict[str, Any]]:
        """A turn that forbids overage, where the connector sees overage become possible while it hands Pi a call to
        `tool`, after the turn's last read of its queue: the moment a tool handoff could return without the refusal."""
        endpoint = Endpoint()
        self.addCleanup(endpoint.__exit__, None, None, None)
        endpoint.__enter__()
        set_overage(endpoint, False)
        endpoint.log.with_suffix(".overage-at-handoff").touch()
        reply = endpoint.messages(
            [user(f"CMD:TOOL {tool} {{}}")], tools=TOOLS, headers={**bound("c1", 1), **NO_OVERAGE}
        )
        receipts = endpoint.wait_for(lambda: [r for r in endpoint.receipts() if r.get("outcome")], timeout=5)
        self.assertTrue(receipts, f"the session did not end: {reply.events}")
        return endpoint, reply, receipts[0]

    def test_overage_shown_as_a_call_is_handed_off_ends_the_turn_with_the_refusal(self) -> None:
        # A call to bash ends the response at once, so the handoff reads no more of the queue.
        endpoint, reply, receipt = self.overage_at_handoff("bash")
        self.assertNotEqual(reply.stop_reason, "tool_use")
        errors = reply.data("error")
        self.assertEqual(len(errors), 1, reply.events)
        error = errors[0]["error"]
        self.assertEqual(
            (error["type"], error["code"], error["message"]),
            ("subscription_exhausted", "insufficient_quota", REFUSAL_POSSIBLE),
        )
        self.assertEqual(receipt["outcome"], "no-overage")
        self.assertEqual(endpoint.status()["sessions"], [])

    def test_a_connector_can_refuse_a_protected_request_as_it_starts_the_cli(self) -> None:
        # Such as a CLI that reads its credit setting when it starts, and started with credits on.
        with Endpoint() as endpoint:
            set_overage(endpoint, False)
            endpoint.log.with_suffix(".refuse-at-start").touch()
            reply = endpoint.messages([user("CMD:ECHO")], headers={**bound("c1", 1), **NO_OVERAGE})
            self.assert_refused(reply, REFUSAL_POSSIBLE)
            receipts = endpoint.wait_for(lambda: [r for r in endpoint.receipts() if r.get("outcome")])
            self.assertEqual([r["outcome"] for r in receipts], ["no-overage"])
            self.assertEqual(endpoint.prompts(), [])
            self.assertEqual(endpoint.messages([user("CMD:ECHO")], headers=bound("c2", 1)).text, "ECHO")

    def test_the_refusal_stops_the_cli_before_its_held_call_is_released(self) -> None:
        # A call to read waits for parallel calls, so the refusal arrives while the call is held.
        _endpoint, reply, receipt = self.overage_at_handoff("read")
        self.assertEqual([e["error"]["message"] for e in reply.data("error")], [REFUSAL_POSSIBLE])
        self.assertEqual(receipt["outcome"], "no-overage")
        self.assertEqual(len(receipt["released_calls"]), 1, "the held call was released")
        self.assertIs(receipt["fake_released_before_stop"], False, "the CLI was stopped first")

    def drained(self, *, attests: bool) -> tuple[Endpoint, Endpoint, str, list[dict[str, Any]]]:
        """An endpoint holding a call for conversation c1 that drains, and its replacement on the same port. Without
        `attests`, the draining endpoint is one that does not say on /status that it enforces the header."""
        shared = temp_folder(self, "bridge-no-overage-drain-")
        old = Endpoint(state=shared, env={} if attests else {"FAKE_NO_ATTESTATION": "1"})
        self.addCleanup(old.__exit__, None, None, None)
        old.__enter__()
        set_overage(old, False)
        initial = user('CMD:TOOL read {"path": "a"}')
        call = old.messages([initial], tools=TOOLS, headers=bound("c1", 1)).tool_uses[0]
        instance = str(old.status()["instance"])
        status, answer = old.post("/v1/drain", {"protocol": -1, "release_port": True})
        self.assertEqual((status, answer["draining"]), (200, True))

        def port_free() -> bool:
            conn = http.client.HTTPConnection("127.0.0.1", old.port, timeout=1)
            try:
                conn.request("GET", "/status")
                conn.getresponse().read()
                return False
            except OSError:
                return True
            finally:
                conn.close()

        self.assertTrue(old.wait_for(port_free, timeout=5))
        replacement = Endpoint(port=old.port, state=shared)
        self.addCleanup(replacement.__exit__, None, None, None)
        replacement.__enter__()
        set_overage(replacement, False)
        history: list[dict[str, Any]] = [
            initial,
            {"role": "assistant", "content": [{**call, "input": {"path": "a"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call["id"], "content": "B"}]},
        ]
        return old, replacement, instance, history

    @staticmethod
    def post_to_instance(endpoint: Endpoint, instance: str, messages: list[Any], headers: dict[str, str]) -> Response:
        body = json.dumps(
            {"model": "fake-model", "stream": True, "max_tokens": 10, "messages": messages, "tools": TOOLS}
        )
        with contextlib.closing(endpoint.connection()) as conn:
            conn.request(
                "POST", f"/_pi/instance/{instance}/v1/messages", body, {"content-type": "application/json", **headers}
            )
            response = conn.getresponse()
            raw = response.read()
            answer = json.loads(raw) if response.getheader("content-type") == "application/json" else None
            return Response(response.status, [], answer, {k.lower(): v for k, v in response.getheaders()})

    def test_a_protected_request_reaches_a_draining_endpoint_only_when_it_says_it_enforces_the_header(self) -> None:
        old, replacement, _instance, history = self.drained(attests=False)
        reply = replacement.messages(history, tools=TOOLS, headers={**bound("c1", 2), **NO_OVERAGE})
        self.assert_refused(reply, REFUSAL_UNENFORCED)
        # The call is still held: the same continuation without the header gets its result to the CLI.
        self.assertEqual(replacement.messages(history, tools=TOOLS, headers=bound("c1", 2)).text, "GOT:B")
        self.assertEqual(len(old.prompts()), 1)
        self.assertEqual(replacement.prompts(), [])

    def test_a_protected_request_reaches_a_draining_endpoint_that_says_it_enforces_the_header(self) -> None:
        _old, replacement, _instance, history = self.drained(attests=True)
        reply = replacement.messages(history, tools=TOOLS, headers={**bound("c1", 2), **NO_OVERAGE})
        self.assertEqual(reply.text, "GOT:B", reply.body)

    def test_a_refusal_from_a_draining_endpoint_reaches_pi_with_its_refusal_headers(self) -> None:
        # The draining endpoint attests, then sees overage become possible, so it refuses the continuation itself.
        old, replacement, _instance, history = self.drained(attests=True)
        set_overage(old, True)
        reply = replacement.messages(history, tools=TOOLS, headers={**bound("c1", 2), **NO_OVERAGE})
        self.assert_refused(reply, REFUSAL_POSSIBLE)
        self.assertEqual(replacement.prompts(), [])

    def test_a_protected_request_that_names_a_draining_endpoint_needs_its_word_that_it_enforces_the_header(
        self,
    ) -> None:
        _old, replacement, instance, history = self.drained(attests=False)
        headers = {**bound("c1", 2), **NO_OVERAGE}
        self.assert_refused(self.post_to_instance(replacement, instance, history, headers), REFUSAL_UNENFORCED)
        reply = self.post_to_instance(replacement, instance, history, bound("c1", 2))
        self.assertEqual(reply.status, 200, "without the header, the request is served")
        self.assertEqual(replacement.prompts(), [])

    def test_a_request_for_an_endpoint_that_is_gone_is_refused_as_before(self) -> None:
        with Endpoint() as endpoint:
            set_overage(endpoint, False)
            for headers in ({"x-pi-extension": "1", **NO_OVERAGE}, {"x-pi-extension": "1"}):
                with self.subTest(headers=headers):
                    reply = self.post_to_instance(endpoint, "0" * 32, [user("CMD:ECHO")], headers)
                    self.assertEqual(reply.status, 409)
            self.assertEqual(endpoint.prompts(), [])

    def test_every_refusal_text_comes_from_the_messages_file_and_pi_does_not_retry_it(self) -> None:
        sys.path.insert(0, str(ROOT / "endpoint" / "core"))
        import provider_core  # noqa: PLC0415

        messages = json.loads((ROOT / "messages.json").read_text(encoding="utf-8"))
        for key, text in REFUSALS.items():
            with self.subTest(key=key):
                self.assertEqual(messages[key], text)
                self.assertTrue(text.startswith("Request refused: "))
                self.assertFalse(pi_retries(f"{text} (HTTP 429)"), text)
        self.assertNotIn("noOverageRefused", messages)
        self.assertIn("messages.json", provider_core.code_files())

    def _package_connector_class(self) -> type[Any]:
        for folder in (str(ROOT / "endpoint"), str(ROOT / "endpoint" / "core")):
            if folder not in sys.path:
                sys.path.insert(0, folder)
        import provider_core  # noqa: PLC0415

        provider_id = json.loads((ROOT / "bridge.json").read_text(encoding="utf-8"))["provider"]
        matches: list[type[Any]] = []
        for path in sorted((ROOT / "endpoint").glob("*_connector.py")):
            spec = importlib.util.spec_from_file_location(path.stem, path)
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            previous = sys.modules.get(spec.name)
            sys.modules[spec.name] = module
            try:
                spec.loader.exec_module(module)
            finally:
                if previous is None:
                    sys.modules.pop(spec.name, None)
                else:
                    sys.modules[spec.name] = previous
            for value in vars(module).values():
                if (
                    isinstance(value, type)
                    and issubclass(value, provider_core.Connector)
                    and value is not provider_core.Connector
                    and getattr(value, "provider_id", None) == provider_id
                ):
                    matches.append(value)
        self.assertEqual(len(matches), 1, f"expected one connector for {provider_id}, found {matches}")
        return matches[0]

    def _assert_no_overage_possible_wording(
        self, text: str, *, can_bill_overage: bool, cli_label: str, readme: str
    ) -> None:
        wording = re.fullmatch(
            r"Request refused: (?P<cli>.+?) could charge you for this request beyond your subscription, and"
            r" X-Pi-Subscription-No-Overage forbids that billing\.",
            text,
        )
        self.assertIsNotNone(wording, text)
        assert wording is not None
        cli = wording["cli"]
        if can_bill_overage:
            self.assertNotEqual(cli, "the serving provider", "a connector that can bill overage must name its CLI")
            self.assertEqual(cli, cli_label, "the refusal must use the connector's CLI label")
            self.assertIn(cli, readme, "the README's name for it")
        elif cli != "the serving provider":
            self.assertEqual(cli, cli_label, "the refusal must use the connector's CLI label")
            self.assertIn(cli, readme, "the README's name for it")

    def test_the_refusal_when_overage_is_possible_states_the_cost_risk_and_names_the_cli(self) -> None:
        connector_cls = self._package_connector_class()
        self.assertIsInstance(connector_cls.can_bill_overage, bool)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self._assert_no_overage_possible_wording(
            REFUSAL_POSSIBLE,
            can_bill_overage=connector_cls.can_bill_overage,
            cli_label=connector_cls.label,
            readme=readme,
        )
        generic = (
            "Request refused: the serving provider could charge you for this request beyond your subscription, and"
            " X-Pi-Subscription-No-Overage forbids that billing."
        )
        # Dropping the CLI name to generic wording must fail whenever the connector can bill overage.
        with self.assertRaises(AssertionError):
            self._assert_no_overage_possible_wording(
                generic, can_bill_overage=True, cli_label=connector_cls.label, readme=readme
            )
        self._assert_no_overage_possible_wording(
            generic, can_bill_overage=False, cli_label=connector_cls.label, readme=readme
        )

    def test_the_loader_reads_each_refusal_text_and_names_a_missing_one(self) -> None:
        sys.path.insert(0, str(ROOT / "endpoint" / "core"))
        import provider_core  # noqa: PLC0415

        root = temp_folder(self, "bridge-messages-")
        messages = json.loads((ROOT / "messages.json").read_text(encoding="utf-8"))
        (root / "messages.json").write_text(json.dumps(messages), encoding="utf-8")
        self.assertEqual(provider_core.load_no_overage_texts(root), REFUSALS)
        del messages["noOverageUnenforced"]
        (root / "messages.json").write_text(json.dumps(messages), encoding="utf-8")
        with self.assertRaisesRegex(provider_core.SystemExit2, "noOverageUnenforced"):
            provider_core.load_no_overage_texts(root)
        (root / "messages.json").unlink()
        with self.assertRaisesRegex(provider_core.SystemExit2, "messages.json"):
            provider_core.load_no_overage_texts(root)

    def test_an_endpoint_whose_messages_file_lacks_a_refusal_text_exits_before_it_is_ready(self) -> None:
        # A copy of the package whose messages.json lacks one refusal text, started as the tests start an endpoint.
        package = temp_folder(self, "bridge-package-")
        for name in ("bridge.json", "package.json", "package-lock.json"):
            shutil.copy2(ROOT / name, package / name)
        shutil.copytree(ROOT / "endpoint", package / "endpoint", ignore=shutil.ignore_patterns("__pycache__"))
        (package / "tests" / "core").mkdir(parents=True)
        for name in ("fake_endpoint.py", "fake_cli.py"):
            shutil.copy2(HERE / name, package / "tests" / "core" / name)
        messages = json.loads((ROOT / "messages.json").read_text(encoding="utf-8"))
        del messages["noOverageUnenforced"]
        (package / "messages.json").write_text(json.dumps(messages), encoding="utf-8")
        work = temp_folder(self, "bridge-start-")
        (work / "fixture").mkdir()
        (work / "fixture" / ".fake-cli-fixture").write_text(json.dumps({"log": str(work / "prompts.jsonl")}))
        ready = work / "ready.json"
        argv = [sys.executable, str(package / "tests" / "core" / "fake_endpoint.py"), "serve", "--port", "0"]
        argv += ["--fixture", str(work / "fixture"), "--state-dir", str(work / "state")]
        argv += ["--session-root", str(work / "sessions"), "--socket-root", str(socket_folder(self, "bms-"))]
        argv += ["--ready-file", str(ready), "--exit-idle", "1"]
        done = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )
        self.assertNotEqual(done.returncode, 0, done.stderr)
        self.assertIn("noOverageUnenforced", done.stderr)
        self.assertFalse(ready.exists(), "the endpoint never said it was ready")

    def test_a_peer_whose_status_did_not_answer_is_not_asked_again(self) -> None:
        # Drive _proxy_to_draining_held directly with a peer whose status probe returns None:
        # assert exactly one status probe and nothing forwarded (nor refused on behalf of that peer).
        sys.path.insert(0, str(ROOT / "endpoint" / "core"))
        import email  # noqa: PLC0415

        import provider_core  # noqa: PLC0415

        handler = provider_core.Handler.__new__(provider_core.Handler)
        handler.raw_body = b"{}"
        handler.request_path = "/v1/messages"
        handler.headers = email.message_from_string("X-Pi-Subscription-No-Overage: 1\n")
        peer = {"port": 19999, "instance": "a" * 32}
        handler.server = types.SimpleNamespace(  # type: ignore[assignment]
            provider=types.SimpleNamespace(draining_peers=lambda: [peer])
        )
        with contextlib.ExitStack() as stack:
            peer_status = stack.enter_context(mock.patch.object(handler, "_peer_status", return_value=None))
            proxy_request = stack.enter_context(mock.patch.object(handler, "_proxy_request", return_value=True))
            refuse_overage = stack.enter_context(mock.patch.object(handler, "_refuse_overage"))
            self.assertFalse(handler._proxy_to_draining_held("c1"))
        peer_status.assert_called_once_with(19999)
        proxy_request.assert_not_called()
        refuse_overage.assert_not_called()

    def test_a_peer_with_an_unreadable_status_refuses_as_unverified_distinct_from_a_status_without_enforcement(
        self,
    ) -> None:
        sys.path.insert(0, str(ROOT / "endpoint" / "core"))
        import email  # noqa: PLC0415

        import provider_core  # noqa: PLC0415

        self.assertNotEqual(REFUSAL_UNENFORCED, REFUSAL_UNVERIFIED)
        for text in (REFUSAL_UNENFORCED, REFUSAL_UNVERIFIED):
            self.assertNotIn("older", text.lower())
            self.assertNotIn("ignores", text.lower())

        instance = "a" * 32
        peer: dict[str, Any] = {"port": 19999, "instance": instance}
        for label, status_reply, expected_key in (
            ("unreadable", None, "noOverageUnverified"),
            ("missing_field", {"package": "example", "protocol": 1}, "noOverageUnenforced"),
        ):
            with self.subTest(case=label):
                handler = provider_core.Handler.__new__(provider_core.Handler)
                handler.close_connection = False
                handler.headers = email.message_from_string("Content-Length: 2\nX-Pi-Subscription-No-Overage: 1\n")
                handler.server = types.SimpleNamespace(  # type: ignore[assignment]
                    provider=types.SimpleNamespace(
                        messages_route=lambda subpath: subpath == "/v1/messages" or None,
                        draining_peer=lambda target: peer if target == instance else None,
                    )
                )
                with contextlib.ExitStack() as stack:
                    peer_status = stack.enter_context(
                        mock.patch.object(handler, "_peer_status", return_value=status_reply)
                    )
                    proxy_request = stack.enter_context(mock.patch.object(handler, "_proxy_request", return_value=True))
                    refuse_overage = stack.enter_context(mock.patch.object(handler, "_refuse_overage"))
                    self.assertTrue(handler._proxy_other_instance(instance, "/v1/messages"))
                self.assertTrue(handler.close_connection)
                peer_status.assert_called_once_with(19999)
                proxy_request.assert_not_called()
                refuse_overage.assert_called_once_with(expected_key)

    def test_an_empty_200_status_reply_from_a_draining_peer_is_unreadable(self) -> None:
        sys.path.insert(0, str(ROOT / "endpoint" / "core"))
        import email  # noqa: PLC0415

        import provider_core  # noqa: PLC0415

        for label, payload in (("empty", b""), ("whitespace", b"   \n")):
            with self.subTest(body=label):

                class EmptyStatusHandler(http.server.BaseHTTPRequestHandler):
                    response_body = payload

                    def do_GET(self) -> None:
                        self.send_response(200)
                        self.send_header("Content-Length", str(len(self.response_body)))
                        self.end_headers()
                        if self.response_body:
                            self.wfile.write(self.response_body)

                    def log_message(self, format: str, *args: object) -> None:
                        return

                server = http.server.HTTPServer(("127.0.0.1", 0), EmptyStatusHandler)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    port = server.server_address[1]
                    self.assertIsNone(provider_core.Handler._peer_status(port))
                    instance = "b" * 32
                    peer: dict[str, Any] = {"port": port, "instance": instance}
                    handler = provider_core.Handler.__new__(provider_core.Handler)
                    handler.close_connection = False
                    handler.headers = email.message_from_string("Content-Length: 2\nX-Pi-Subscription-No-Overage: 1\n")
                    handler.server = types.SimpleNamespace(  # type: ignore[assignment]
                        provider=types.SimpleNamespace(
                            messages_route=lambda subpath: subpath == "/v1/messages" or None,
                            draining_peer=lambda target, p=peer, inst=instance: p if target == inst else None,
                        )
                    )
                    with (
                        mock.patch.object(handler, "_proxy_request", return_value=True) as proxy_request,
                        mock.patch.object(handler, "_refuse_overage") as refuse_overage,
                    ):
                        self.assertTrue(handler._proxy_other_instance(instance, "/v1/messages"))
                    self.assertTrue(handler.close_connection)
                    proxy_request.assert_not_called()
                    refuse_overage.assert_called_once_with("noOverageUnverified")
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=5)

    def test_a_continuation_after_overage_became_possible_is_refused_before_its_results_reach_the_cli(self) -> None:
        with Endpoint() as endpoint:
            set_overage(endpoint, False)
            first = endpoint.messages(
                [user('CMD:TOOL read {"path": "a"}')], tools=TOOLS, headers={**bound("c1", 1), **NO_OVERAGE}
            )
            call = first.tool_uses[0]
            set_overage(endpoint, True)
            history: list[dict[str, Any]] = [
                user('CMD:TOOL read {"path": "a"}'),
                {"role": "assistant", "content": [{**call, "input": {"path": "a"}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call["id"], "content": "B"}]},
            ]
            self.assert_refused(
                endpoint.messages(history, tools=TOOLS, headers={**bound("c1", 2), **NO_OVERAGE}), REFUSAL_POSSIBLE
            )
            sessions = endpoint.status()["sessions"]
            self.assertEqual([s["state"] for s in sessions], ["held"], "the held call is still unanswered")


class DrainTest(unittest.TestCase):
    def test_an_endpoint_of_the_same_protocol_keeps_serving(self) -> None:
        with Endpoint() as endpoint:
            status, answer = endpoint.post("/v1/drain", {"protocol": endpoint.status()["protocol"]})
            self.assertEqual((status, answer["draining"]), (200, False))
            self.assertEqual(endpoint.messages([user("CMD:ECHO")]).text, "ECHO")

    def test_a_draining_endpoint_refuses_new_sessions_finishes_a_held_call_and_then_exits(self) -> None:
        with Endpoint() as endpoint:
            first = endpoint.messages([user('CMD:TOOL read {"path": "a"}')], tools=TOOLS, headers=bound("c1", 1))
            call = first.tool_uses[0]
            status, answer = endpoint.post("/v1/drain", {"protocol": 999})
            self.assertEqual((status, answer["draining"], answer["sessions"]), (200, True, 1))
            refused = endpoint.messages([user("CMD:ECHO")], headers=bound("c2", 1))
            self.assertEqual(refused.status, 503)
            self.assertIn("finishing open turns", refused.error or "")
            history: list[dict[str, Any]] = [
                user('CMD:TOOL read {"path": "a"}'),
                {"role": "assistant", "content": [{**call, "input": {"path": "a"}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call["id"], "content": "B"}]},
            ]
            self.assertEqual(endpoint.messages(history, tools=TOOLS, headers=bound("c1", 2)).text, "GOT:B")
            # The session is now idle: the draining endpoint closes it and exits.
            self.assertEqual(endpoint.proc.wait(20), 0)

    def test_draining_closes_idle_conversations_and_exits_without_waiting_for_holders(self) -> None:
        with Endpoint() as endpoint:
            self.assertEqual(endpoint.messages([user("CMD:ECHO")], headers=bound("c1", 1)).text, "ECHO")
            self.assertEqual(endpoint.messages([user("CMD:ECHO")], headers=bound("c2", 1)).text, "ECHO")
            self.assertEqual(len(endpoint.status()["sessions"]), 2)
            status, answer = endpoint.post("/v1/drain", {"protocol": -1})
            self.assertEqual((status, answer["draining"]), (200, True))
            self.assertEqual(endpoint.proc.wait(20), 0)

    def test_sigterm_keeps_a_held_turn_and_the_catalog_until_the_turn_finishes(self) -> None:
        with Endpoint(service=True, exit_idle=0.01) as endpoint:
            self.assertTrue(endpoint.status()["service"])
            status, body = endpoint.get("/v1/models")
            self.assertEqual(status, 404)
            self.assertEqual(body["error"]["type"], "not_found_error")
            config = json.loads((ROOT / "bridge.json").read_text())
            folder = endpoint.state / "catalog"
            folder.mkdir()
            record = {
                "schema": f"{config['schemaPrefix']}.catalog.v1",
                "provider": config["provider"],
                "models": [{"id": "example-model", "name": "Model (model@example.invalid)"}],
                "observedAt": 1750000000123,
            }
            (folder / f"{config['provider']}.json").write_text(json.dumps(record))
            self.assertEqual(endpoint.get("/v1/models"), (200, record))
            self.assertEqual(endpoint.prompts(), [])
            initial = user('CMD:TOOL read {"path": "a"}')
            first = endpoint.messages([initial], tools=TOOLS, headers=bound("c1", 1))
            call = first.tool_uses[0]
            endpoint.proc.terminate()
            self.assertTrue(endpoint.wait_for(lambda: bool(endpoint.status()["draining"])))
            self.assertEqual(endpoint.get("/v1/models"), (200, record))
            self.assertEqual(endpoint.messages([user("CMD:ECHO")], headers=bound("c2", 1)).status, 503)
            history: list[dict[str, Any]] = [
                initial,
                {"role": "assistant", "content": [{**call, "input": {"path": "a"}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call["id"], "content": "B"}]},
            ]
            self.assertEqual(endpoint.messages(history, tools=TOOLS, headers=bound("c1", 2)).text, "GOT:B")
            self.assertEqual(endpoint.proc.wait(20), 0)

    def test_sigint_and_a_second_sigterm_end_a_held_turn(self) -> None:
        for last in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(last=last), Endpoint() as endpoint:
                endpoint.messages([user("CMD:TOOL read {}")], tools=TOOLS, headers=bound("c1", 1))
                endpoint.proc.terminate()
                self.assertTrue(endpoint.wait_for(lambda: bool(endpoint.status()["draining"])))
                endpoint.proc.send_signal(last)
                self.assertEqual(endpoint.proc.wait(10), 0)

    def test_code_watch_drains_only_for_changes_in_its_own_package(self) -> None:
        sys.path.insert(0, str(ROOT / "endpoint" / "core"))
        import provider_core  # noqa: PLC0415

        folder = temp_folder(self, "bridge-watch-")
        package_file = folder / "own" / "bridge.json"
        other_file = folder / "other" / "bridge.json"
        for path in (package_file, other_file):
            path.parent.mkdir()
            path.write_text("before")
        original_digest = provider_core.code_digest
        checked = threading.Event()

        def digest() -> str:
            answer = original_digest(package_file.parent)
            checked.set()
            return answer

        with mock.patch.object(provider_core, "code_digest", side_effect=digest):
            provider = provider_core.Provider(folder / "state", folder / "sessions", 0, [], service=True)
            self.addCleanup(provider.stopping.set)
            other_file.write_text("after")
            checked.clear()
            watcher = threading.Thread(target=provider_core.watch_code, args=(provider, 0.01), daemon=True)
            watcher.start()
            try:
                self.assertTrue(checked.wait(3))
                self.assertFalse(provider.draining.is_set())
                package_file.write_text("after")
                self.assertTrue(provider.draining.wait(3))
            finally:
                provider.stopping.set()
                watcher.join(3)

    def test_a_caller_that_hangs_up_before_the_drain_reply_still_frees_the_port(self) -> None:
        import provider_core  # noqa: PLC0415

        class HungUp:
            """The write side of a connection its caller has closed."""

            closed = False

            def write(self, data: bytes) -> int:
                raise ConnectionResetError("fixture caller hung up")

            def flush(self) -> None: ...

            def close(self) -> None: ...

        class HungUpHandler(provider_core.Handler):
            def setup(self) -> None:
                super().setup()
                self.wfile = HungUp()  # type: ignore[assignment]

        folder = temp_folder(self, "bridge-hung-up-")
        provider = provider_core.Provider(folder / "state", folder / "sessions", 0, [], service=True)
        self.addCleanup(provider.stopping.set)
        server = provider_core.Server(("127.0.0.1", 0), HungUpHandler)
        self.addCleanup(server.server_close)
        server.provider = provider  # type: ignore[attr-defined]
        server.handle_error = lambda *_: None  # type: ignore[method-assign]
        provider.canonical_server = server
        with provider.responding:
            provider.responses += 1  # another request's answer is still open
        serving = threading.Thread(target=server.serve_forever, daemon=True)
        serving.start()
        self.addCleanup(server.shutdown)

        body = json.dumps({"protocol": -1, "release_port": True}).encode()
        address = f"127.0.0.1:{server.server_address[1]}"
        lines = [
            f"POST /_pi/instance/{provider.instance}/v1/drain HTTP/1.1",
            f"Host: {address}",
            "Content-Type: application/json",
            f"Content-Length: {len(body)}",
        ]
        head = "\r\n".join(lines) + "\r\n\r\n"
        with socket.create_connection(("127.0.0.1", server.server_address[1]), timeout=5) as caller:
            caller.sendall(head.encode() + body)
            self.assertTrue(provider.draining.wait(5))
            serving.join(5)
        self.addCleanup(provider.remove_draining_record)
        self.assertIsNotNone(provider.drain_server, "the open answer moved to a private port")
        assert provider.drain_server is not None
        self.addCleanup(provider.drain_server.server_close)
        self.addCleanup(provider.drain_server.shutdown)
        self.assertFalse(serving.is_alive(), "the endpoint kept the public port")

    def test_the_status_names_the_package_version_and_protocol(self) -> None:
        with Endpoint() as endpoint:
            status = endpoint.status()
        self.assertEqual(set(status) >= {"package", "version", "protocol", "draining"}, True)
        self.assertFalse(status["draining"])

    def test_zero_downtime_drain_releases_canonical_port_serves_new_turns_and_finishes_old_turn_via_proxy(
        self,
    ) -> None:
        shared_state = temp_folder(self, "bridge-zdt-state-")
        with Endpoint(state=shared_state) as old:
            canonical_port = old.port
            old_instance = old.status()["instance"]
            initial = user('CMD:TOOL read {"path": "a"}')
            first = old.messages([initial], tools=TOOLS, headers=bound("c1", 1))
            call = first.tool_uses[0]

            # Start an in-flight streaming turn so both active SSE and held tool turns survive port release.
            slow_result: dict[str, Any] = {}

            def run_slow() -> None:
                slow_result["resp"] = old.messages([user("CMD:SLOW")], headers=bound("c-slow", 1), timeout=60)

            slow_thread = threading.Thread(target=run_slow, daemon=True)
            slow_thread.start()
            self.assertTrue(
                old.wait_for(
                    lambda: any(s.get("conversation") == "c-slow" for s in old.status()["sessions"]),
                    timeout=10,
                )
            )

            status, answer = old.post("/v1/drain", {"protocol": -1, "release_port": True})
            self.assertEqual((status, answer["draining"]), (200, True))
            self.assertIsInstance(answer.get("drain_port"), int)
            self.assertGreater(answer["drain_port"], 0)
            self.assertNotEqual(answer["drain_port"], canonical_port)

            # Canonical port is released immediately while the old endpoint stays alive finishing open turns.
            def port_free() -> bool:
                conn = http.client.HTTPConnection("127.0.0.1", canonical_port, timeout=1)
                try:
                    conn.request("GET", "/status")
                    conn.getresponse().read()
                    return False
                except OSError:
                    return True
                finally:
                    conn.close()

            self.assertTrue(old.wait_for(port_free, timeout=5))
            self.assertIsNone(old.proc.poll())

            # A replacement binds the canonical port immediately and serves new turns with zero wait.
            with Endpoint(port=canonical_port, state=shared_state) as replacement:
                self.assertNotEqual(replacement.status()["instance"], old_instance)
                self.assertEqual(replacement.messages([user("CMD:ECHO")], headers=bound("c2", 1)).text, "ECHO")

                # Heartbeat for the old held turn forwards transparently to the draining peer.
                hb_status, hb_body = replacement.post(
                    "/v1/conversation/heartbeat", {"conversation": "c1", "generation": 1}
                )
                self.assertEqual(hb_status, 200)
                self.assertTrue(hb_body["touched"])

                # Held tool_result sent to the canonical port (replacement) proxies transparently to the old peer.
                history: list[dict[str, Any]] = [
                    initial,
                    {"role": "assistant", "content": [{**call, "input": {"path": "a"}}]},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call["id"], "content": "B"}]},
                ]
                resumed = replacement.messages(history, tools=TOOLS, headers=bound("c1", 2))
                self.assertEqual(resumed.text, "GOT:B")

                # The in-flight streaming turn also completes cleanly without being cut short.
                slow_thread.join(30)
                self.assertFalse(slow_thread.is_alive())
                self.assertEqual(slow_result["resp"].text, "DONE")

                # Once all open turns finish, the draining endpoint removes its record and exits cleanly.
                self.assertEqual(old.proc.wait(20), 0)
                self.assertFalse((shared_state / "draining" / f"{old_instance}.json").exists())
                # Replacement continues serving normally.
                self.assertEqual(replacement.messages([user("CMD:ECHO")], headers=bound("c3", 1)).text, "ECHO")

    def test_zero_downtime_drain_in_service_mode_spawns_replacement_while_old_worker_finishes_open_turn(self) -> None:
        with Endpoint(service=True, exit_idle=0.01) as service:
            before = service.status()
            old_pid = int(before["pid"])
            old_instance = str(before["instance"])
            initial = user('CMD:TOOL read {"path": "a"}')
            first = service.messages([initial], tools=TOOLS, headers=bound("c-svc-1", 1))
            call = first.tool_uses[0]

            status, answer = service.post("/v1/drain", {"protocol": -1, "release_port": True})
            self.assertEqual((status, answer["draining"]), (200, True))
            self.assertGreater(int(answer.get("drain_port") or 0), 0)

            # Supervisor spawns a replacement service worker immediately on the canonical port.
            def replaced_ready() -> bool:
                try:
                    cur = service.status()
                except OSError:
                    return False
                return cur.get("instance") != old_instance and cur.get("draining") is False

            self.assertTrue(service.wait_for(replaced_ready, timeout=10))
            after = service.status()
            self.assertNotEqual(after["pid"], old_pid)
            self.assertTrue(after["service"])

            # New turns succeed immediately on the replacement worker while the old worker still holds c-svc-1.
            self.assertEqual(service.messages([user("CMD:ECHO")], headers=bound("c-svc-new", 1)).text, "ECHO")

            # Old worker is still alive finishing c-svc-1; sending tool_result to the canonical port finishes it.
            os.kill(old_pid, 0)
            history: list[dict[str, Any]] = [
                initial,
                {"role": "assistant", "content": [{**call, "input": {"path": "a"}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call["id"], "content": "OK_SVC"}]},
            ]
            self.assertEqual(service.messages(history, tools=TOOLS, headers=bound("c-svc-1", 2)).text, "GOT:OK_SVC")

            def old_exited() -> bool:
                try:
                    os.kill(old_pid, 0)
                    return False
                except ProcessLookupError:
                    return True

            self.assertTrue(service.wait_for(old_exited, timeout=15))
            self.assertEqual(service.messages([user("CMD:ECHO")], headers=bound("c-svc-after", 1)).text, "ECHO")

    def test_zero_downtime_drain_forwards_cancel_to_draining_peer(self) -> None:
        shared_state = temp_folder(self, "bridge-zdt-cancel-")
        with Endpoint(state=shared_state) as old:
            canonical_port = old.port
            old.messages([user('CMD:TOOL read {"path": "a"}')], tools=TOOLS, headers=bound("c-cancel", 1))
            status, answer = old.post("/v1/drain", {"protocol": -1, "release_port": True})
            self.assertEqual((status, answer["draining"]), (200, True))
            self.assertTrue(
                old.wait_for(
                    lambda: not self._port_listening(canonical_port),
                    timeout=5,
                )
            )
            with Endpoint(port=canonical_port, state=shared_state) as replacement:
                c_status, c_body = replacement.post(
                    "/v1/conversation/cancel",
                    {"conversation": "c-cancel", "generation": 1, "reason": "abort"},
                )
                self.assertEqual(c_status, 200)
                self.assertTrue(c_body["canceled"])
                self.assertEqual(old.proc.wait(20), 0)

    def test_zero_downtime_drain_peer_death_mid_stream_never_falls_back_to_second_response(self) -> None:
        shared_state = temp_folder(self, "bridge-zdt-midstream-")
        with Endpoint(state=shared_state) as old:
            canonical_port = old.port
            initial = user('CMD:TOOL read {"path": "a"}')
            first = old.messages([initial], tools=TOOLS, headers=bound("c-kill", 1))
            call = first.tool_uses[0]

            status, answer = old.post("/v1/drain", {"protocol": -1, "release_port": True})
            self.assertEqual((status, answer["draining"]), (200, True))
            self.assertTrue(old.wait_for(lambda: not self._port_listening(canonical_port), timeout=5))

            with Endpoint(port=canonical_port, state=shared_state) as replacement:
                history: list[dict[str, Any]] = [
                    initial,
                    {"role": "assistant", "content": [{**call, "input": {"path": "a"}}]},
                    {
                        "role": "user",
                        "content": [{"type": "tool_result", "tool_use_id": call["id"], "content": "SLOW_KILL"}],
                    },
                ]
                # Connect directly so we can kill the draining peer as soon as the SSE stream starts.
                body = json.dumps(
                    {
                        "model": "fake-model",
                        "stream": True,
                        "max_tokens": 1000,
                        "messages": history,
                        "tools": TOOLS,
                    }
                )
                headers = {
                    "content-type": "application/json",
                    **bound("c-kill", 2),
                }
                conn = http.client.HTTPConnection("127.0.0.1", canonical_port, timeout=15)
                try:
                    rep_id = replacement.status()["instance"]
                    conn.request("POST", f"/_pi/instance/{rep_id}/v1/messages", body, headers)
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 200)
                    # Wait until the first SSE bytes arrive so the kill deterministically lands mid-stream.
                    first_chunk = resp.read1(4096)
                    self.assertTrue(first_chunk)
                    old.proc.kill()
                    old.proc.wait(timeout=10)
                    raw = (first_chunk + resp.read()).decode("utf-8", errors="replace")
                finally:
                    conn.close()
                # Must not append a second HTTP response or launch a replacement native session.
                self.assertNotIn("HTTP/1.", raw)
                self.assertEqual(replacement.prompts(), [])

    @staticmethod
    def _port_listening(port: int) -> bool:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
        try:
            conn.request("GET", "/status")
            conn.getresponse().read()
            return True
        except OSError:
            return False
        finally:
            conn.close()


def long_result(marker: str, lines: int = 40) -> str:
    """A tool result of `lines` lines, each naming its line, with `marker` on each."""
    return "".join(f"{marker} line {i:03d} " + "x" * 60 + "\n" for i in range(lines))


def reload_history(final: str) -> list[dict[str, Any]]:
    """A conversation with two long tool results, then `final`, as Pi sends it to a fresh session."""
    history: list[dict[str, Any]] = [user("start")]
    for n, marker in ((1, "ALPHA"), (2, "BRAVO")):
        call = {"type": "tool_use", "id": f"toolu_old_{n}", "name": "read", "input": {"path": f"f{n}"}}
        history.append({"role": "assistant", "content": [call]})
        result = {"type": "tool_result", "tool_use_id": f"toolu_old_{n}", "content": long_result(marker)}
        history.append({"role": "user", "content": [result]})
    history.append({"role": "assistant", "content": [{"type": "text", "text": "noted"}]})
    history.append(user(final))
    return history


class ReplayPagingTest(unittest.TestCase):
    """A fresh session reloads Pi's history with each long result in parts, as a live result would arrive."""

    def test_a_reload_shows_each_long_result_by_its_first_part_and_the_native_can_read_the_rest(self) -> None:
        with Endpoint(env={"FAKE_RESULT_PART_CHARS": "1000"}) as endpoint:
            answer = endpoint.messages(reload_history('CMD:TOOL pi_result_part {"id": "r1", "n": 2}'), tools=TOOLS)
            prompt = json.dumps(endpoint.prompts()[0]["prompt"])
            self.assertIn("ALPHA line 000", prompt)
            self.assertNotIn("ALPHA line 039", prompt)
            self.assertIn("ALPHA line 0", answer.text)
            self.assertNotIn("ALPHA line 000", answer.text)

    def test_past_the_budget_the_oldest_long_result_is_held_back_whole_and_can_still_be_read(self) -> None:
        env = {"FAKE_RESULT_PART_CHARS": "1000", "FAKE_REPLAY_BUDGET": "2600"}
        with Endpoint(env=env) as endpoint:
            answer = endpoint.messages(reload_history('CMD:TOOL pi_result_part {"id": "r1", "n": 1}'), tools=TOOLS)
            prompt = json.dumps(endpoint.prompts()[0]["prompt"])
            self.assertIn("result held back", prompt)
            self.assertNotIn("ALPHA line 000", prompt)
            self.assertIn("BRAVO line 000", prompt)
            self.assertIn("ALPHA line 000", answer.text)

    def test_a_reload_still_too_large_is_refused_so_pi_compacts_first(self) -> None:
        env = {"FAKE_RESULT_PART_CHARS": "1000", "FAKE_REPLAY_BUDGET": "1600"}
        with Endpoint(env=env) as endpoint:
            refused = endpoint.messages(reload_history("una abridged final message " * 100), tools=TOOLS)
            self.assertEqual(refused.status, 400)
            self.assertIn("prompt is too long", refused.error or "")
            self.assertEqual(endpoint.prompts(), [])

    def test_parts_keep_whole_lines_and_multibyte_characters_within_the_byte_limit(self) -> None:
        sys.path.insert(0, str(HERE.parents[1] / "endpoint" / "core"))
        import provider_core  # noqa: PLC0415 # the core folder is on the path only from here

        text = "é" * 20 + "\n" + "short\n" + "ü" * 120 + "\n"
        pieces = provider_core.split_parts(text, 50)
        self.assertEqual("".join(pieces), text)
        self.assertTrue(all(len(p.encode("utf-8")) <= 50 for p in pieces))
        self.assertTrue(pieces[0].endswith("\n"))


class ShutdownRefusalTest(unittest.TestCase):
    def test_a_request_that_arrives_while_the_endpoint_stops_is_refused_with_a_retryable_error(self) -> None:
        sys.path.insert(0, str(HERE.parents[1] / "endpoint" / "core"))
        import provider_core  # noqa: PLC0415 # the core folder is on the path only from here

        from tests.core import fake_endpoint  # noqa: PLC0415 # the fake connector the other tests start

        root = temp_folder(self, "stop-")
        provider = provider_core.Provider(root / "state", root / "s", 60.0, [fake_endpoint.FakeConnector()], False)
        self.assertEqual(provider.stop(), [])
        body = {"model": "fake-model", "stream": True, "max_tokens": 10, "messages": [user("CMD:ECHO")]}
        with self.assertRaises(provider_core.ProviderError) as refused:
            provider.handle(body, None)
        self.assertEqual((refused.exception.status, refused.exception.outcome), (503, "endpoint-stopped"))
        self.assertIn("stopping", str(refused.exception))


class ReceiptOrderTest(unittest.TestCase):
    def test_an_older_snapshot_written_late_never_replaces_the_final_receipt(self) -> None:
        sys.path.insert(0, str(HERE.parents[1] / "endpoint" / "core"))
        import provider_core  # noqa: PLC0415 # the core folder is on the path only from here

        written: list[str] = []
        writer = provider_core.ReceiptWriter(lambda receipt, _quiet: written.append(receipt["outcome"]))
        idle = writer.number()  # taken when the turn ended
        final = writer.number()  # taken when a cancel closed the session
        writer.write({"outcome": "canceled"}, final)
        writer.write({"outcome": None}, idle)  # the idle snapshot's write arrives last
        self.assertEqual(written, ["canceled"])


class TrustedCallerTest(unittest.TestCase):
    """Only a local program may drive the endpoint. A web page can send a cross-origin POST to a loopback port, so a
    request from a browser (an Origin header, a body that is not declared JSON, or a Host that is not this loopback
    address) is refused before it can start a model request or change the endpoint's state."""

    def send(self, endpoint: Endpoint, path: str, body: Any, headers: dict[str, str]) -> int:
        conn = endpoint.connection(10)
        conn.request("POST", path, json.dumps(body), headers)
        status = conn.getresponse().status
        conn.close()
        return status

    def test_a_request_from_a_web_page_starts_no_model_request(self) -> None:
        body = {"model": "fake-model", "stream": True, "max_tokens": 10, "messages": [user("CMD:ECHO")]}
        with Endpoint() as endpoint:
            json_type = {"content-type": "application/json"}
            from_page = {**json_type, "origin": "https://example.com"}
            self.assertEqual(self.send(endpoint, "/v1/messages", body, from_page), 403)
            self.assertEqual(self.send(endpoint, "/v1/messages", body, {"content-type": "text/plain"}), 415)
            self.assertEqual(self.send(endpoint, "/v1/messages", body, {**json_type, "host": "example.com"}), 403)
            self.assertEqual(endpoint.prompts(), [])
            self.assertEqual(endpoint.messages([user("CMD:ECHO")]).text, "ECHO")

    def test_a_page_after_a_dns_change_cannot_read_the_status(self) -> None:
        with Endpoint() as endpoint:
            conn = endpoint.connection(10)
            conn.request("GET", "/status", headers={"host": "attacker.example"})
            self.assertEqual(conn.getresponse().status, 403)
            conn.close()
            self.assertEqual(endpoint.status()["package"], CONFIG_PACKAGE)

    def test_a_request_over_the_size_limit_is_refused_by_its_size(self) -> None:
        with Endpoint() as endpoint:
            conn = endpoint.connection(10)
            conn.putrequest("POST", "/v1/messages")
            conn.putheader("content-type", "application/json")
            conn.putheader("content-length", str(65 * 1024 * 1024))
            conn.endheaders()
            response = conn.getresponse()
            body = json.loads(response.read())
            conn.close()
        self.assertEqual(response.status, 413)
        self.assertIn("64 MB", body["error"]["message"])

    def test_a_request_from_a_web_page_cannot_drain_or_cancel(self) -> None:
        with Endpoint() as endpoint:
            self.assertEqual(self.send(endpoint, "/v1/drain", {"protocol": -1}, {"content-type": "text/plain"}), 415)
            origin = {"content-type": "application/json", "origin": "null"}
            self.assertEqual(self.send(endpoint, "/v1/drain", {"protocol": -1}, origin), 403)
            cancel = {"conversation": "c1", "generation": 1}
            self.assertEqual(self.send(endpoint, "/v1/conversation/cancel", cancel, origin), 403)
            self.assertFalse(endpoint.status()["draining"])


class RoutesTest(unittest.TestCase):
    def test_an_unknown_path_gets_404(self) -> None:
        with Endpoint() as endpoint:
            status, body = endpoint.post("/v1/other", {})
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["type"], "not_found_error")


class CommandsTest(unittest.TestCase):
    def run_command(self, *args: str, env: dict[str, str]) -> list[dict[str, Any]]:
        out = subprocess.run(
            [sys.executable, str(HERE / "fake_endpoint.py"), *args],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        return [json.loads(line) for line in out.stdout.splitlines()]

    def test_models_prints_the_seed_then_the_refreshed_list_saved(self) -> None:
        folder = str(temp_folder(self, "commands-"))
        env = {**os.environ, f"{ENV_PREFIX}_STATE_DIR": folder}
        seed = self.run_command("models", env=env)[0]
        self.assertEqual((seed["source"], [m["id"] for m in seed["models"]]), ("seed", ["fake-model"]))
        refreshed = self.run_command("models", "--refresh", env=env)[0]
        self.assertEqual(refreshed["source"], "cli")
        saved = self.run_command("models", env=env)[0]
        self.assertEqual((saved["source"], len(saved["models"])), ("saved", 2))

    def test_usage_prints_the_rows_with_a_time_and_status(self) -> None:
        record = self.run_command("usage", env=dict(os.environ))[0]
        self.assertEqual(record["status"], "available")
        self.assertEqual(record["rows"][0]["usedPercent"], 12)
        self.assertIsInstance(record["observedAt"], int)


class SocketLeakAndOrphanSweepTest(unittest.TestCase):
    """Fixture endpoints never leave /tmp/bcs-* behind after SIGKILL, and endpoint startup sweeps dead owner-owned
    bcs-* orphans while leaving live peer socket folders and unowned folders with a socket intact."""

    def test_sigkilled_fixture_endpoint_leaves_zero_bcs_dirs_in_tmp(self) -> None:
        tmp_path = Path("/tmp")  # nosec B108
        endpoint = Endpoint()
        killed_pid = endpoint.proc.pid
        try:
            first = endpoint.messages([user('CMD:TOOL read {"path": "a"}')], tools=TOOLS, headers=bound("c1", 1))
            self.assertEqual(first.stop_reason, "tool_use")
            # Confirm the live socket folder sits inside the disposable socket_root with owner.json for this endpoint.
            live = list(endpoint.socket_root.glob("bcs-*"))
            self.assertEqual(len(live), 1, f"expected one live socket folder in socket_root, got {live}")
            owner = json.loads((live[0] / "owner.json").read_text())
            self.assertEqual(owner["pid"], killed_pid)
            endpoint.proc.kill()
            endpoint.proc.wait(timeout=10)
        finally:
            endpoint.stop()
        self.assertFalse(endpoint.socket_root.exists(), "disposable socket_root was not removed")
        leaked_in_tmp = []
        for candidate in tmp_path.glob("bcs-*"):
            owner_file = candidate / "owner.json"
            if owner_file.is_file():
                try:
                    if json.loads(owner_file.read_text()).get("pid") == killed_pid:
                        leaked_in_tmp.append(candidate)
                except (OSError, ValueError):
                    pass
        self.assertEqual(leaked_in_tmp, [], f"SIGKILLed fixture endpoint leaked bcs-* into /tmp: {leaked_in_tmp}")

    def test_startup_sweeps_dead_orphans_and_preserves_live_peer_socket_folder(self) -> None:
        shared_sockets = socket_folder(self, "bct-sweep-")
        with Endpoint(socket_root=shared_sockets) as peer:
            first = peer.messages([user('CMD:TOOL read {"path": "a"}')], tools=TOOLS, headers=bound("peer1", 1))
            self.assertEqual(first.stop_reason, "tool_use")
            live_dirs = list(shared_sockets.glob("bcs-*"))
            self.assertEqual(len(live_dirs), 1, f"expected one live peer socket folder, got {live_dirs}")
            live_dir = live_dirs[0]
            owner = json.loads((live_dir / "owner.json").read_text())
            self.assertEqual(owner["pid"], peer.proc.pid)

            # Plant a dead-PID orphan, a stale empty folder, an unowned folder with an s socket, and null-start
            # folders (one for the live peer PID, one for the dead PID).
            dead_child = subprocess.Popen([sys.executable, "-c", "pass"])  # nosec B603
            dead_pid = dead_child.pid
            dead_child.wait(timeout=10)
            dead_orphan = shared_sockets / "bcs-deadorph"
            dead_orphan.mkdir(mode=0o700)
            (dead_orphan / "owner.json").write_text(json.dumps({"pid": dead_pid, "started": 1, "package": "test"}))
            (dead_orphan / "s").write_text("")
            dead_null_start = shared_sockets / "bcs-deadnull"
            dead_null_start.mkdir(mode=0o700)
            (dead_null_start / "owner.json").write_text(
                json.dumps({"pid": dead_pid, "started": None, "package": "test"})
            )
            (dead_null_start / "s").write_text("")
            live_null_start = shared_sockets / "bcs-livenull"
            live_null_start.mkdir(mode=0o700)
            (live_null_start / "owner.json").write_text(
                json.dumps({"pid": peer.proc.pid, "started": None, "package": "test"})
            )
            (live_null_start / "s").write_text("")
            stale_empty = shared_sockets / "bcs-staleemp"
            stale_empty.mkdir(mode=0o700)
            old_time = time.time() - 3600
            os.utime(stale_empty, (old_time, old_time))
            legacy_with_sock = shared_sockets / "bcs-legacysk"
            legacy_with_sock.mkdir(mode=0o700)
            (legacy_with_sock / "s").write_text("")
            os.utime(legacy_with_sock, (old_time, old_time))

            # Starting a second endpoint against the same socket_root must sweep only dead orphans.
            with Endpoint(socket_root=shared_sockets):
                self.assertFalse(dead_orphan.exists(), "dead-PID orphan must be removed on startup")
                self.assertFalse(dead_null_start.exists(), "dead-PID null-start orphan must be removed on startup")
                self.assertFalse(stale_empty.exists(), "stale empty orphan must be removed on startup")
                self.assertTrue(live_null_start.exists(), "live-PID null-start folder must be preserved")
                self.assertTrue(legacy_with_sock.exists(), "a folder with s and no owner.json must be preserved")
                self.assertTrue(live_dir.exists(), "live peer socket folder must be preserved")

    def test_not_disposable_accepts_tmp_socket_root_when_tmpdir_is_nested(self) -> None:
        sys.path.insert(0, str(ROOT / "endpoint" / "core"))
        import provider_core  # noqa: PLC0415

        tmp_resolved = Path("/tmp").resolve()  # nosec B108
        self.assertIn(tmp_resolved, provider_core.TEMPORARY_BASES)
        self.assertIsNone(provider_core.not_disposable(tmp_resolved))
        self.assertIsNone(provider_core.not_disposable(tmp_resolved / "bct-sample"))

    def test_not_disposable_refuses_every_folder_in_the_owners_home(self) -> None:
        sys.path.insert(0, str(ROOT / "endpoint" / "core"))
        import provider_core  # noqa: PLC0415

        # The owner's home is a temporary folder here, so only the home check can refuse these paths.
        fake_home = temp_folder(self, "owner-home-")
        run = fake_home / ".local" / "state" / "example-runner" / "runs" / "run-1"
        run_tmp = run / "tmp"
        run_tmp.mkdir(parents=True)
        outside = temp_folder(self, "outside-home-")
        escape_link = outside / "escape"
        escape_link.symlink_to(run_tmp)
        with (
            mock.patch.object(provider_core, "owner_home", return_value=fake_home.resolve()),
            mock.patch.dict(
                os.environ, {"TMPDIR": str(run_tmp), "PI_CODING_AGENT_DIR": str(run / "agent")}, clear=False
            ),
        ):
            for forbidden in (fake_home, run_tmp, run_tmp / "fixture", escape_link):
                with self.subTest(path=forbidden):
                    self.assertIn("owner's home", str(provider_core.not_disposable(forbidden)))
            self.assertIsNone(provider_core.not_disposable(outside))
            self.assertIn("not under a temporary folder", str(provider_core.not_disposable("/usr/share")))

    def test_service_supervisor_forwards_socket_root_to_worker(self) -> None:
        tmp_path = Path("/tmp")  # nosec B108
        with Endpoint(service=True) as endpoint:
            worker_pid = endpoint.status()["pid"]
            first = endpoint.messages([user('CMD:TOOL read {"path": "a"}')], tools=TOOLS, headers=bound("svc1", 1))
            self.assertEqual(first.stop_reason, "tool_use")
            live = list(endpoint.socket_root.glob("bcs-*"))
            self.assertEqual(len(live), 1, f"expected one live worker socket folder in socket_root, got {live}")
            owner = json.loads((live[0] / "owner.json").read_text())
            self.assertEqual(owner["pid"], worker_pid)
            leaked_in_tmp = []
            for candidate in tmp_path.glob("bcs-*"):
                owner_file = candidate / "owner.json"
                if owner_file.is_file():
                    try:
                        if json.loads(owner_file.read_text()).get("pid") in {endpoint.proc.pid, worker_pid}:
                            leaked_in_tmp.append(candidate)
                    except (OSError, ValueError):
                        pass
            self.assertEqual(leaked_in_tmp, [], f"service worker leaked bcs-* into /tmp: {leaked_in_tmp}")
        self.assertFalse(endpoint.socket_root.exists(), "disposable socket_root was not removed")


class KeychainStatusTest(unittest.TestCase):
    def _security_script(self, folder: Path, body: str) -> Path:
        script_path = folder / "security-stand-in"
        script_path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        script_path.chmod(script_path.stat().st_mode | stat.S_IEXEC)
        return script_path

    def test_status_reports_keychain_locked_when_security_denies_interaction(self) -> None:
        if sys.platform != "darwin":
            self.skipTest("macOS Keychain only")
        home = temp_folder(self, "keychain-locked-")
        keychain = home / "Library" / "Keychains" / "login.keychain-db"
        keychain.parent.mkdir(parents=True)
        keychain.write_bytes(b"")
        asked = home / "asked"
        security = self._security_script(
            home,
            f'printf "%s\n" "$*" > "{asked}"\n'
            f'echo "security: SecKeychainCopySettings {keychain}: User interaction is not allowed." >&2\n'
            "exit 36",
        )
        env = {"HOME": str(home), f"{ENV_PREFIX}_SECURITY": str(security), f"{ENV_PREFIX}_SIGN_IN_FILES": ""}
        with Endpoint(env=env) as endpoint:
            self.assertIs(endpoint.status()["keychain_locked"], True)
        self.assertEqual(asked.read_text(encoding="utf-8").split(), ["show-keychain-info", str(keychain)])

    def test_status_reports_keychain_unlocked_when_security_succeeds_or_sign_in_file_exists(self) -> None:
        if sys.platform != "darwin":
            self.skipTest("macOS Keychain only")
        home = temp_folder(self, "keychain-open-")
        keychain = home / "Library" / "Keychains" / "login.keychain-db"
        keychain.parent.mkdir(parents=True)
        keychain.write_bytes(b"")
        open_security = self._security_script(home, f"echo 'Keychain \"{keychain}\" no-timeout'\nexit 0")
        with Endpoint(
            env={"HOME": str(home), f"{ENV_PREFIX}_SECURITY": str(open_security), f"{ENV_PREFIX}_SIGN_IN_FILES": ""}
        ) as endpoint:
            self.assertIs(endpoint.status()["keychain_locked"], False)

        asked = home / "asked-with-file"
        locked_security = self._security_script(
            home,
            f'printf "%s\n" "$*" > "{asked}"\necho "security: User interaction is not allowed." >&2\nexit 36',
        )
        sign_in = home / "credentials.json"
        sign_in.write_text('{"token": "present"}\n', encoding="utf-8")
        with Endpoint(
            env={
                "HOME": str(home),
                f"{ENV_PREFIX}_SECURITY": str(locked_security),
                f"{ENV_PREFIX}_SIGN_IN_FILES": str(sign_in),
            }
        ) as endpoint:
            self.assertIs(endpoint.status()["keychain_locked"], False)
        self.assertFalse(asked.exists(), "security is not asked when a readable sign-in file exists")


class BackgroundUsageRefreshTest(unittest.TestCase):
    def test_service_refreshes_usage_cache_and_sandbox_files_while_idle(self) -> None:
        home = temp_folder(self, "usage-refresh-")
        agent = home / "agent"
        agent.mkdir()
        xdg_state = home / "xdg-state"
        sandbox = xdg_state / "pi-subagent-sandbox"
        sandbox.mkdir(parents=True)
        (agent / f"{CONFIG_PACKAGE}.json").write_text(
            json.dumps({"docsTrim": True, "usageReserve": [{"seconds": 3600, "percent": 20}]}),
            encoding="utf-8",
        )
        env = {
            "HOME": str(home),
            "PI_CODING_AGENT_DIR": str(agent),
            "XDG_STATE_HOME": str(xdg_state),
            f"{ENV_PREFIX}_USAGE_REFRESH_SECONDS": "0.15",
        }
        provider = json.loads((ROOT / "bridge.json").read_text())["provider"]
        with Endpoint(service=True, env=env) as endpoint:
            usage_file = endpoint.state / "usage.json"
            pool_file = sandbox / "usage.d" / f"{provider}.json"
            self.assertTrue(
                endpoint.wait_for(lambda: usage_file.is_file() and pool_file.is_file(), timeout=10),
                "service wrote usage.json and the sandbox usage file while idle",
            )
            self.assertEqual(stat.S_IMODE(usage_file.stat().st_mode), 0o600)
            cached = json.loads(usage_file.read_text(encoding="utf-8"))
            self.assertEqual(cached["status"], "available")
            self.assertEqual(cached["provider"], provider)
            self.assertEqual(cached["account"], "example:4f07a69a6c0bea194b64728e01f99d40")
            self.assertNotIn("accountIdentity", json.dumps(cached))
            usage_record = json.loads(pool_file.read_text(encoding="utf-8"))
            self.assertEqual(usage_record["schema"], "pi-subagent-sandbox.usage.v1")
            self.assertEqual(usage_record["account"], "example:4f07a69a6c0bea194b64728e01f99d40")
            self.assertEqual(usage_record["reserve"], [{"seconds": 3600, "percent": 20}])

    def test_add_pool_fields_sets_top_level_account_and_strips_invalid_account(self) -> None:
        core_dir = str(ROOT / "endpoint" / "core")
        if core_dir not in sys.path:
            sys.path.insert(0, core_dir)
        import usage_files  # noqa: PLC0415

        expected = usage_files.account_id("example", ["member-1"])
        self.assertIsNotNone(expected)

        no_pools: dict[str, Any] = {
            "status": "available",
            "pools": [],
            "accountIdentity": {"namespace": "example", "identifiers": ["member-1"]},
        }
        usage_files.add_pool_fields(no_pools, f"{CONFIG_PACKAGE}.json")
        self.assertEqual(no_pools.get("account"), expected)
        self.assertNotIn("accountIdentity", no_pools)

        raw_account: dict[str, Any] = {"status": "available", "account": "user@example.invalid", "pools": []}
        usage_files.add_pool_fields(raw_account, f"{CONFIG_PACKAGE}.json")
        self.assertNotIn("account", raw_account)

    def test_service_skips_usage_refresh_when_disabled_with_zero(self) -> None:
        home = temp_folder(self, "usage-refresh-off-")
        agent = home / "agent"
        agent.mkdir()
        (agent / f"{CONFIG_PACKAGE}.json").write_text(
            json.dumps({"docsTrim": True, "usageRefreshSeconds": 0}),
            encoding="utf-8",
        )
        env = {
            "HOME": str(home),
            "PI_CODING_AGENT_DIR": str(agent),
            f"{ENV_PREFIX}_USAGE_REFRESH_SECONDS": "0",
        }
        with Endpoint(service=True, env=env) as endpoint:
            time.sleep(0.4)
            self.assertFalse((endpoint.state / "usage.json").exists())

    def test_sigusr1_writes_thread_stacks_to_a_private_file_and_the_service_keeps_running(self) -> None:
        with Endpoint(service=True) as endpoint:
            conn = http.client.HTTPConnection("127.0.0.1", endpoint.port, timeout=5)
            try:
                conn.request("GET", "/status")
                worker = int(json.loads(conn.getresponse().read())["pid"])
            finally:
                conn.close()
            self.assertNotEqual(worker, endpoint.proc.pid)
            log_file = endpoint.root / "endpoint.log"
            stacks_file = endpoint.state / "stacks.log"
            # Each thread's stack is headed "Thread 0x...", and the thread that ran the handler
            # "Current thread 0x...".
            stacks = re.compile(r"^(?:Current thread|Thread) 0x", re.MULTILINE)
            named = f"wrote the Python stacks of up to 100 threads, 100 frames each, to {stacks_file}"
            dump = ""
            for pid in (endpoint.proc.pid, worker):
                before = log_file.read_text(encoding="utf-8", errors="replace").count(named)
                dumped = len(stacks.findall(stacks_file.read_text(encoding="utf-8", errors="replace")))
                os.kill(pid, signal.SIGUSR1)
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    dump = stacks_file.read_text(encoding="utf-8", errors="replace")
                    told = log_file.read_text(encoding="utf-8", errors="replace").count(named) > before
                    grew = len(stacks.findall(dump)) > dumped
                    if told and grew and (pid != worker or "refresh_usage_forever" in dump):
                        break
                    time.sleep(0.05)
                log_text = log_file.read_text(encoding="utf-8", errors="replace")
                self.assertGreater(len(stacks.findall(dump)), dumped, log_text[-2000:])
                self.assertGreater(log_text.count(named), before, log_text[-2000:])
            # The worker's dump holds each thread, including the background usage refresh. None of it reaches the
            # endpoint's log, which only names the file.
            self.assertIn("refresh_usage_forever", dump)
            log_text = log_file.read_text(encoding="utf-8", errors="replace")
            self.assertEqual(stacks.findall(log_text), [])
            # The supervisor and the worker each say at start that dumps are on, naming the file.
            self.assertEqual(log_text.count(f"stack dumps on SIGUSR1 are on: {stacks_file}"), 2, log_text[-2000:])
            self.assertEqual(stat.S_IMODE(stacks_file.stat().st_mode), 0o600)
            self.assertIsNone(endpoint.proc.poll())
            self.assertTrue(pid_alive(worker))
            self.assertTrue(DrainTest._port_listening(endpoint.port))

    def test_a_process_writes_every_threads_stack_and_keeps_running(self) -> None:
        state = temp_folder(self, "stacks-every-thread-") / "state"
        code = (
            "import os, signal, sys, threading\n"
            "sys.path.insert(0, 'endpoint/core')\n"
            "import provider_core\n"
            "from pathlib import Path\n"
            "gate, ready = threading.Event(), threading.Event()\n"
            "def waits_here():\n"
            "    ready.set()\n"
            "    gate.wait()\n"
            "threading.Thread(target=waits_here, daemon=True).start()\n"
            "ready.wait()\n"
            "provider_core.register_stack_dump(Path(sys.argv[1]))\n"
            "os.kill(os.getpid(), signal.SIGUSR1)\n"
            "gate.wait(0.2)\n"
            "print('still running')\n"
        )
        done = subprocess.run(
            [sys.executable, "-B", "-c", code, str(state)], cwd=ROOT, capture_output=True, text=True, check=False
        )
        self.assertEqual((done.returncode, done.stdout), (0, "still running\n"), done.stderr)
        dump = (state / "stacks.log").read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r"(?m)^Current thread 0x", dump)), 1, dump)
        self.assertRegex(dump, r"(?m)^Thread 0x[0-9a-f]+ \(most recent call first\):$")
        self.assertRegex(dump, r'(?m)^  File ".*", line \d+ in waits_here$')
        self.assertIn("wrote the Python stacks", done.stderr)

    def test_a_stacks_file_that_is_a_link_is_not_followed(self) -> None:
        elsewhere = temp_folder(self, "stacks-elsewhere-") / "target.txt"
        elsewhere.write_text("untouched\n", encoding="utf-8")
        state_parent = temp_folder(self, "stacks-link-")
        state = state_parent / "state"
        state.mkdir(mode=0o700)
        (state / "stacks.log").symlink_to(elsewhere)
        with Endpoint(service=True, state=state) as endpoint:
            log_text = (endpoint.root / "endpoint.log").read_text(encoding="utf-8", errors="replace")
            self.assertIn(f"stack dumps on SIGUSR1 are off: {state / 'stacks.log'}", log_text)
            self.assertTrue(DrainTest._port_listening(endpoint.port))
        self.assertEqual(elsewhere.read_text(encoding="utf-8"), "untouched\n")
        self.assertTrue((state / "stacks.log").is_symlink())

    def test_an_existing_stacks_file_is_made_owner_only(self) -> None:
        state = temp_folder(self, "stacks-existing-") / "state"
        state.mkdir(mode=0o700)
        (state / "stacks.log").write_text("an earlier dump\n", encoding="utf-8")
        (state / "stacks.log").chmod(0o644)
        with Endpoint(service=True, state=state) as endpoint:
            log_text = (endpoint.root / "endpoint.log").read_text(encoding="utf-8", errors="replace")
            self.assertNotIn("stack dumps on SIGUSR1 are off", log_text)
            self.assertEqual(stat.S_IMODE((state / "stacks.log").stat().st_mode), 0o600)
        self.assertTrue((state / "stacks.log").read_text(encoding="utf-8").startswith("an earlier dump\n"))

    def test_a_stacks_file_with_another_name_is_refused_and_left_unchanged(self) -> None:
        elsewhere = temp_folder(self, "stacks-other-name-") / "target.txt"
        elsewhere.write_text("untouched\n", encoding="utf-8")
        elsewhere.chmod(0o644)
        state = temp_folder(self, "stacks-hardlink-") / "state"
        state.mkdir(mode=0o700)
        os.link(elsewhere, state / "stacks.log")
        with Endpoint(service=True, state=state) as endpoint:
            log_text = (endpoint.root / "endpoint.log").read_text(encoding="utf-8", errors="replace")
            self.assertIn(
                f"stack dumps on SIGUSR1 are off: {state / 'stacks.log'}: [Errno 1] the file has more than one name",
                log_text,
            )
        self.assertEqual(elsewhere.read_text(encoding="utf-8"), "untouched\n")
        self.assertEqual(stat.S_IMODE(elsewhere.stat().st_mode), 0o644)

    @unittest.skipUnless(
        sys.platform == "darwin", "the endpoint reads access control lists from the descriptor on macOS; ls only checks"
    )
    def test_a_stacks_file_whose_access_list_allows_another_account_is_refused(self) -> None:
        state = temp_folder(self, "stacks-acl-") / "state"
        state.mkdir(mode=0o700)
        stacks_file = state / "stacks.log"
        stacks_file.touch(mode=0o600)
        subprocess.run(["/bin/chmod", "+a", "group:everyone allow read", str(stacks_file)], check=True)  # nosec B603
        with Endpoint(service=True, state=state) as endpoint:
            log_text = (endpoint.root / "endpoint.log").read_text(encoding="utf-8", errors="replace")
            self.assertIn(
                f"stack dumps on SIGUSR1 are off: {stacks_file}: [Errno 1] its access control list allows another"
                " account: group:everyone allow read",
                log_text,
            )
        self.assertIn(
            "group:everyone allow read",
            subprocess.run(  # nosec B603
                ["/bin/ls", "-led", str(stacks_file)], capture_output=True, text=True, check=True
            ).stdout,
            "the endpoint strips no entry",
        )

    @unittest.skipUnless(sys.platform == "darwin", "access control lists are read from the descriptor on macOS")
    def test_the_stacks_file_access_list_is_read_from_the_open_file(self) -> None:
        core_dir = str(ROOT / "endpoint" / "core")
        if core_dir not in sys.path:
            sys.path.insert(0, core_dir)
        import provider_core  # noqa: PLC0415

        folder = temp_folder(self, "stacks-acl-fd-")
        name = folder / "stacks.log"

        def plain(path: Path) -> Path:
            path.touch(mode=0o600)
            return path

        def with_entry(path: Path, entry: str) -> Path:
            plain(path)
            subprocess.run(["/bin/chmod", "+a", entry, str(path)], check=True)  # nosec B603
            return path

        def refusal_of_open(path: Path) -> str | None:
            fd = os.open(path, os.O_RDONLY)
            try:
                return provider_core.acl_refusal(fd)
            finally:
                os.close(fd)

        self.assertIsNone(refusal_of_open(plain(name)))
        name.unlink()
        self.assertIsNone(refusal_of_open(with_entry(name, "group:everyone deny write")))
        name.unlink()
        me = pwd.getpwuid(os.getuid()).pw_name
        self.assertIsNone(refusal_of_open(with_entry(name, f"user:{me} allow write")))
        name.unlink()
        open_refusal = "its access control list allows another account: group:everyone allow read"
        self.assertEqual(refusal_of_open(with_entry(name, "group:everyone allow read")), open_refusal)
        fd = os.open(name, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        with mock.patch.object(provider_core, "ACL_LIBRARY", str(folder / "no-such-library.dylib")):
            reason = provider_core.acl_refusal(fd)
        self.assertTrue(str(reason).startswith("its access control list could not be read"), reason)

    def _register_in_process(self, provider_core: Any, state: Path, *patches: Any) -> str:
        """Run register_stack_dump in this process under `patches` and return what it logged. The cleanup undoes any
        registration, so a check that accepts the file leaves no handler behind for later tests."""
        before = signal.getsignal(signal.SIGUSR1)

        def restore() -> None:
            signal.signal(signal.SIGUSR1, before)
            opened = provider_core.STACK_DUMP.pop("file", None)
            if opened is not None:
                opened.close()
            provider_core.STACK_DUMP.clear()

        self.addCleanup(restore)
        stream = io.StringIO()
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            stack.enter_context(contextlib.redirect_stderr(stream))
            provider_core.register_stack_dump(state)
        return stream.getvalue()

    @unittest.skipUnless(sys.platform == "darwin", "access control lists are read from the descriptor on macOS")
    def test_a_file_swapped_in_at_the_stacks_name_after_the_open_changes_nothing(self) -> None:
        core_dir = str(ROOT / "endpoint" / "core")
        if core_dir not in sys.path:
            sys.path.insert(0, core_dir)
        import provider_core  # noqa: PLC0415

        real_open = os.open

        def swap_after_open(state: Path, replacement: Path) -> tuple[Any, list[bool]]:
            """os.open that, right after it opens the state folder's stacks.log, moves the opened file aside and puts
            `replacement` at its name. Every other path opens as usual. The list records that the swap ran."""
            name = state / "stacks.log"
            swapped: list[bool] = []

            def opener(path: Any, flags: int, mode: int = 0o777, *args: Any, **kwargs: Any) -> int:
                fd = real_open(path, flags, mode, *args, **kwargs)
                if not swapped and os.fspath(path) == os.fspath(name):
                    swapped.append(True)
                    os.replace(name, state / "stacks.log.moved")
                    os.replace(replacement, name)
                return fd

            return mock.patch.object(os, "open", opener), swapped

        def entry(path: Path, line: str) -> None:
            subprocess.run(["/bin/chmod", "+a", line, str(path)], check=True)  # nosec B603

        # The opened file allows everyone to read, and a clean file takes its name: dumps stay off, and the signal keeps
        # its action.
        state = temp_folder(self, "stacks-swap-open-") / "state"
        state.mkdir(mode=0o700)
        (state / "stacks.log").touch(mode=0o600)
        entry(state / "stacks.log", "group:everyone allow read")
        clean = temp_folder(self, "stacks-swap-clean-") / "clean.log"
        clean.touch(mode=0o600)
        swap, swapped = swap_after_open(state, clean)
        before = signal.getsignal(signal.SIGUSR1)
        text = self._register_in_process(provider_core, state, swap)
        self.assertEqual(swapped, [True])
        self.assertIn(
            f"stack dumps on SIGUSR1 are off: {state / 'stacks.log'}: [Errno 1] its access control list allows another"
            " account: group:everyone allow read",
            text,
        )
        self.assertNotIn("are on", text)
        self.assertIs(signal.getsignal(signal.SIGUSR1), before)
        self.assertEqual(provider_core.STACK_DUMP, {})

        # The opened file is clean, and a file that allows everyone takes its name: dumps are on.
        state = temp_folder(self, "stacks-swap-clean-open-") / "state"
        state.mkdir(mode=0o700)
        (state / "stacks.log").touch(mode=0o600)
        other = temp_folder(self, "stacks-swap-other-") / "other.log"
        other.touch(mode=0o600)
        entry(other, "group:everyone allow read")
        swap, swapped = swap_after_open(state, other)
        text = self._register_in_process(provider_core, state, swap)
        self.assertEqual(swapped, [True])
        self.assertIn(f"stack dumps on SIGUSR1 are on: {state / 'stacks.log'}", text)
        self.assertIsNot(signal.getsignal(signal.SIGUSR1), before)

    @unittest.skipUnless(sys.platform == "darwin", "access control lists are read from the descriptor on macOS")
    def test_a_stacks_file_whose_access_list_read_fails_is_refused(self) -> None:
        core_dir = str(ROOT / "endpoint" / "core")
        if core_dir not in sys.path:
            sys.path.insert(0, core_dir)
        import provider_core  # noqa: PLC0415

        def acl_get_fd(_fd: int) -> None:
            ctypes.set_errno(errno.EACCES)

        def unused(*_args: Any) -> None:
            raise AssertionError("not called after acl_get_fd fails")

        # A stand-in for the library whose acl_get_fd returns NULL with an errno other than ENOENT.
        library = types.SimpleNamespace(acl_get_fd=acl_get_fd, acl_to_text=unused, acl_free=unused)
        state = temp_folder(self, "stacks-acl-errno-") / "state"
        state.mkdir(mode=0o700)
        before = signal.getsignal(signal.SIGUSR1)
        text = self._register_in_process(
            provider_core,
            state,
            mock.patch.object(ctypes, "CDLL", lambda *_args, **_kwargs: library),
        )
        self.assertIn(
            f"stack dumps on SIGUSR1 are off: {state / 'stacks.log'}: [Errno 1] its access control list could not be"
            f" read: {os.strerror(errno.EACCES)}",
            text,
        )
        self.assertIs(signal.getsignal(signal.SIGUSR1), before)

    def test_a_refused_fixture_service_start_writes_nothing_to_its_state_folder(self) -> None:
        folder = temp_folder(self, "stacks-fixture-")
        sockets = socket_folder(self, "bct-")
        (folder / "fixture").mkdir()  # no marker: the fixture is refused
        done = subprocess.run(  # nosec B603
            [
                sys.executable,
                str(HERE / "fake_endpoint.py"),
                "serve",
                "--service",
                "--port",
                "0",
                "--fixture",
                str(folder / "fixture"),
                "--state-dir",
                str(folder / "state"),
                "--session-root",
                str(folder / "s"),
                "--socket-root",
                str(sockets),
            ],
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("fixture refused", done.stderr)
        self.assertFalse((folder / "state").exists(), done.stderr)

    def test_a_stacks_file_that_is_not_a_regular_file_is_refused(self) -> None:
        state = temp_folder(self, "stacks-fifo-") / "state"
        state.mkdir(mode=0o700)
        fifo = state / "stacks.log"
        os.mkfifo(fifo, 0o600)
        # A reader keeps the pipe open, so the endpoint's open succeeds and only the file-type check refuses it.
        reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, reader)
        with Endpoint(service=True, state=state) as endpoint:
            log_text = (endpoint.root / "endpoint.log").read_text(encoding="utf-8", errors="replace")
            self.assertIn(
                f"stack dumps on SIGUSR1 are off: {fifo}: [Errno 1] not a regular file of this account", log_text
            )
            self.assertTrue(DrainTest._port_listening(endpoint.port))

    def test_held_figures_keep_their_observation_time_while_a_new_reading_gets_the_current_time(self) -> None:
        core_dir = str(ROOT / "endpoint" / "core")
        if core_dir not in sys.path:
            sys.path.insert(0, core_dir)
        import provider_core  # noqa: PLC0415

        state = temp_folder(self, "usage-observation-")
        connector = mock.Mock(provider_id="example")
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(provider_core, "state_dir", return_value=state))
            stack.enter_context(mock.patch.object(provider_core, "read_catalog", return_value=None))
            stack.enter_context(mock.patch.object(provider_core, "read_model_specs", return_value=None))
            stack.enter_context(mock.patch.object(time, "time", return_value=2_000_000_000))
            stack.enter_context(mock.patch.dict(os.environ, {"PI_CODING_AGENT_DIR": str(state)}))
            connector.usage.return_value = {"rows": [], "observedAt": 1_900_000_000_000}
            held = provider_core.collect_usage_record(connector)
            self.assertEqual(held["observedAt"], 1_900_000_000_000)
            connector.usage.return_value = {"rows": []}
            current = provider_core.collect_usage_record(connector)
            self.assertEqual(current["observedAt"], 2_000_000_000_000)

    def test_one_probe_serves_two_refreshes_even_when_the_figures_are_old(self) -> None:
        core_dir = str(ROOT / "endpoint" / "core")
        if core_dir not in sys.path:
            sys.path.insert(0, core_dir)
        import provider_core  # noqa: PLC0415

        state = temp_folder(self, "held-usage-")
        provider = json.loads((ROOT / "bridge.json").read_text())["provider"]
        connector = mock.Mock(provider_id=provider, fixture_mode=True)
        connector.usage.return_value = {"observedAt": 1_000, "rows": [], "pools": []}
        with mock.patch.dict(os.environ, {"PI_CODING_AGENT_DIR": str(state), "XDG_STATE_HOME": str(state)}):
            self.assertTrue(provider_core.refresh_usage_once([connector], state, interval_seconds=900))
            self.assertFalse(provider_core.refresh_usage_once([connector], state, interval_seconds=900))
        connector.usage.assert_called_once_with()
        self.assertEqual(json.loads((state / "usage.json").read_text())["observedAt"], 1_000)

    def test_refresh_usage_once_skips_fresh_cache_and_keeps_available_cache_on_failure(self) -> None:
        core_dir = str(ROOT / "endpoint" / "core")
        if core_dir not in sys.path:
            sys.path.insert(0, core_dir)
        import provider_core  # noqa: PLC0415

        state = temp_folder(self, "usage-once-")
        calls = 0

        class CountingConnector(provider_core.Connector):
            provider_id = json.loads((ROOT / "bridge.json").read_text())["provider"]

            def __init__(self, fail: bool = False) -> None:
                self.fail = fail

            def usage(self) -> dict[str, Any]:
                nonlocal calls
                calls += 1
                if self.fail:
                    raise provider_core.ProviderError(503, "api_error", "temporary failure")
                return {
                    "plan": "Example",
                    "rows": [{"id": "weekly", "windowMinutes": 10080, "usedPercent": 42, "models": None}],
                    "pools": [
                        {
                            "pool": self.provider_id,
                            "label": "Example",
                            "weekly": {"usedPercent": 42, "resetAt": None},
                        }
                    ],
                }

        # The sandbox state folder is a temporary one: a test never writes to the account's live usage folder.
        xdg_state = temp_folder(self, "usage-once-xdg-")
        sandbox = xdg_state / "pi-subagent-sandbox"
        (sandbox / "usage.d").mkdir(parents=True)
        patched = mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(xdg_state)})
        patched.start()
        self.addCleanup(patched.stop)
        good = CountingConnector()
        self.assertTrue(provider_core.refresh_usage_once([good], state, interval_seconds=900))
        self.assertEqual([p.name for p in (sandbox / "usage.d").glob("*.json")], [f"{good.provider_id}.json"])
        self.assertEqual(calls, 1)
        # Immediately calling again sees the fresh cache and makes no second probe.
        self.assertFalse(provider_core.refresh_usage_once([good], state, interval_seconds=900))
        self.assertEqual(calls, 1)
        # Expire the cache, then simulate a failed probe: the previous available reading stays on disk.
        usage_file = state / "usage.json"
        cached = json.loads(usage_file.read_text(encoding="utf-8"))
        cached["checkedAt"] = cached["observedAt"] = 1_000
        usage_file.write_text(json.dumps(cached), encoding="utf-8")
        failing = CountingConnector(fail=True)
        self.assertTrue(provider_core.refresh_usage_once([failing], state, interval_seconds=900))
        self.assertEqual(calls, 2)
        kept = json.loads(usage_file.read_text(encoding="utf-8"))
        self.assertEqual(kept["status"], "available")
        self.assertEqual(kept["rows"][0]["usedPercent"], 42)

    def test_a_usage_cache_that_does_not_say_when_it_was_checked_is_due(self) -> None:
        sys.path.insert(0, str(ROOT / "endpoint" / "core"))
        import provider_core  # noqa: PLC0415

        state = temp_folder(self, "usage-unchecked-")
        now = 1_900_000_000_000
        cached = {"provider": "p", "status": "available", "observedAt": now - 1000}
        for extra, remaining in (({"checkedAt": now - 1000}, 899.0), ({}, 0.0), ({"checkedAt": "soon"}, 0.0)):
            with self.subTest(extra=extra):
                (state / "usage.json").write_text(json.dumps({**cached, **extra}), encoding="utf-8")
                self.assertEqual(provider_core.usage_cache_remaining(state, "p", 900, now), remaining)

    def test_refresh_usage_once_logs_each_outcome_and_who_holds_the_lock(self) -> None:
        core_dir = str(ROOT / "endpoint" / "core")
        if core_dir not in sys.path:
            sys.path.insert(0, core_dir)
        import provider_core  # noqa: PLC0415

        provider = json.loads((ROOT / "bridge.json").read_text())["provider"]
        state = temp_folder(self, "usage-log-")
        xdg_state = temp_folder(self, "usage-log-xdg-")
        patched = mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(xdg_state)})
        patched.start()
        self.addCleanup(patched.stop)

        class Reading(provider_core.Connector):
            provider_id = provider

            def __init__(self, fail: bool = False) -> None:
                self.fail = fail

            def usage(self) -> dict[str, Any]:
                if self.fail:
                    raise provider_core.ProviderError(503, "api_error", "temporary failure")
                return {"plan": "Example", "rows": [], "pools": []}

        def logged(connector: Reading) -> tuple[bool, str]:
            stream = io.StringIO()
            with contextlib.redirect_stderr(stream):
                result = provider_core.refresh_usage_once([connector], state, interval_seconds=900)
            return result, stream.getvalue()

        def make_stale() -> None:
            usage_file = state / "usage.json"
            cached = json.loads(usage_file.read_text(encoding="utf-8"))
            cached["checkedAt"] = cached["observedAt"] = 1_000
            usage_file.write_text(json.dumps(cached), encoding="utf-8")

        # No reading yet, and the probe fails: the unavailable reading is written.
        result, text = logged(Reading(fail=True))
        self.assertTrue(result)
        self.assertIn(f"usage refresh for {provider}: the reading was unavailable (temporary failure); wrote it", text)

        result, text = logged(Reading())
        self.assertTrue(result)
        self.assertIn(f"usage refresh for {provider}: wrote an available reading", text)

        result, text = logged(Reading())
        self.assertFalse(result)
        self.assertRegex(
            text, rf"usage refresh for {re.escape(provider)}: skipped, usage\.json is fresh for \d+\.\d more s"
        )

        make_stale()
        result, text = logged(Reading(fail=True))
        self.assertTrue(result)
        self.assertIn(
            f"usage refresh for {provider}: the reading was unavailable (temporary failure);"
            " kept the last available reading",
            text,
        )

        # A live process holds usage.lock: the skip names its pid, its start and its executable, never its arguments.
        holder = subprocess.Popen(["/bin/sleep", "300"])
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        started = int(provider_core.process_start(holder.pid) or 0)
        self.assertGreater(started, 0)
        (state / "usage.lock").write_text(
            json.dumps({"pid": holder.pid, "start": started, "at": 0, "token": os.urandom(8).hex()})
        )
        result, text = logged(Reading())
        self.assertFalse(result)
        line = next((row for row in text.splitlines() if "usage refresh skipped" in row), "")
        when = datetime.fromtimestamp(started, timezone.utc).isoformat()
        self.assertTrue(
            line.endswith(
                f"usage refresh skipped: usage.lock is held by pid {holder.pid}, started {when}, executable sleep"
            ),
            text,
        )
        (state / "usage.lock").unlink()

    def test_a_dead_holders_usage_lock_nobody_has_read_is_taken_on_the_first_try(self) -> None:
        core_dir = str(ROOT / "endpoint" / "core")
        if core_dir not in sys.path:
            sys.path.insert(0, core_dir)
        import provider_core  # noqa: PLC0415

        state = temp_folder(self, "usage-dead-lock-")
        lock = state / "usage.lock"
        ended = subprocess.Popen(["/usr/bin/true"])
        ended.wait()
        lock.write_text(json.dumps({"pid": ended.pid, "start": 1_700_000_000, "at": 0, "token": os.urandom(8).hex()}))
        past = time.time() - 600
        os.utime(lock, (past, past))
        # A first read moves only the access time (APFS, and relatime on Linux). The lock is observed before and after
        # that read, and the two observations differ in the access time alone. os.utime would also move the change
        # time on macOS, so the test supplies the second observation itself.
        before = os.stat(lock)
        visible = ("st_mode", "st_ino", "st_dev", "st_nlink", "st_uid", "st_gid", "st_size")
        hidden = {name: getattr(before, name) for name in dir(before) if name.startswith("st_") and name not in visible}
        hidden.update(st_atime=before.st_atime + 5, st_atime_ns=before.st_atime_ns + 5_000_000_000)
        fields = list(before)
        fields[stat.ST_ATIME] = int(before.st_atime) + 5
        observations = [before, os.stat_result(fields, hidden)]
        real_stat = Path.stat

        def observed_stat(path: Path, *args: Any, **kwargs: Any) -> os.stat_result:
            return observations.pop(0) if path == lock and observations else real_stat(path, *args, **kwargs)

        with mock.patch.object(Path, "stat", observed_stat), provider_core.try_usage_lock(lock) as taken:
            self.assertEqual(observations, [], "the lock was observed before and after its read")
            self.assertTrue(taken)
            self.assertEqual(json.loads(lock.read_text(encoding="utf-8"))["pid"], os.getpid())
        self.assertFalse(lock.exists())

    def test_a_usage_lock_replaced_while_it_is_judged_stale_is_left_alone(self) -> None:
        core_dir = str(ROOT / "endpoint" / "core")
        if core_dir not in sys.path:
            sys.path.insert(0, core_dir)
        import provider_core  # noqa: PLC0415
        import usage_files  # noqa: PLC0415

        state = temp_folder(self, "usage-replaced-lock-")
        lock = state / "usage.lock"
        ended = subprocess.Popen(["/usr/bin/true"])
        ended.wait()
        lock.write_text(json.dumps({"pid": ended.pid, "start": 1_700_000_000, "at": 0, "token": os.urandom(8).hex()}))
        me = os.getpid()
        live = {"pid": me, "start": int(provider_core.process_start(me) or 0), "at": 1, "token": os.urandom(8).hex()}
        real_read = usage_files.read_object

        def read_then_replace(path: Path) -> dict[str, Any]:
            # The dead holder's lock is read, then a live process takes the lock before the stale one is removed.
            held = real_read(path)
            if path == lock and held.get("pid") == ended.pid:
                lock.unlink()
                lock.write_text(json.dumps(live))
            return held

        # provider_core imports read_object from usage_files and calls it by that name.
        replaced = mock.patch("provider_core.read_object", read_then_replace)
        with replaced, provider_core.try_usage_lock(lock) as taken:
            self.assertFalse(taken)
        self.assertEqual(json.loads(lock.read_text(encoding="utf-8")), live)

    def test_the_usage_lock_holder_is_called_gone_only_when_the_process_table_says_so(self) -> None:
        core_dir = str(ROOT / "endpoint" / "core")
        if core_dir not in sys.path:
            sys.path.insert(0, core_dir)
        import provider_core  # noqa: PLC0415

        state = temp_folder(self, "usage-holder-")
        lock = state / "usage.lock"
        ended = subprocess.Popen(["/usr/bin/true"])
        ended.wait()
        lock.write_text(json.dumps({"pid": ended.pid, "start": 1_700_000_000, "at": 0}))
        self.assertEqual(
            provider_core.usage_lock_holder(lock),
            f"usage.lock was held by pid {ended.pid}, started 2023-11-14T22:13:20+00:00, which has since exited",
        )
        # ps cannot run, and the holder still runs: its executable is unknown, and it is not called gone.
        me = os.getpid()
        lock.write_text(json.dumps({"pid": me, "start": 1_700_000_000, "at": 0}))
        with mock.patch.object(provider_core, "PS", str(state / "no-such-ps")):
            self.assertEqual(
                provider_core.usage_lock_holder(lock),
                f"usage.lock is held by pid {me}, started 2023-11-14T22:13:20+00:00; its executable could not be read",
            )
        lock.write_text("{}")
        self.assertEqual(provider_core.usage_lock_holder(lock), "usage.lock was held, and its holder could not be read")

    def test_background_refresh_logs_a_fresh_cache_and_a_failure_with_its_exception(self) -> None:
        core_dir = str(ROOT / "endpoint" / "core")
        if core_dir not in sys.path:
            sys.path.insert(0, core_dir)
        import provider_core  # noqa: PLC0415

        provider = json.loads((ROOT / "bridge.json").read_text())["provider"]
        state = temp_folder(self, "usage-loop-")
        xdg_state = temp_folder(self, "usage-loop-xdg-")
        patched = mock.patch.dict(
            os.environ,
            {"XDG_STATE_HOME": str(xdg_state), f"{ENV_PREFIX}_USAGE_REFRESH_SECONDS": "0.2", "PI_DELEGATED_RUN": "0"},
        )
        patched.start()
        self.addCleanup(patched.stop)
        probes = threading.Event()
        # The loop reads the wall clock only to judge freshness; the test moves it.
        clock = [1_800_000_000.0]
        clocked = mock.patch.object(time, "time", lambda: clock[0])
        clocked.start()
        self.addCleanup(clocked.stop)

        class Broken(provider_core.Connector):
            provider_id = provider

            def usage(self) -> dict[str, Any]:
                probes.set()
                raise OSError("disk gone")

        fake = types.SimpleNamespace(
            keychain_locked=False,
            stopping=threading.Event(),
            draining=threading.Event(),
            state_dir=state,
            connectors=[Broken()],
            fixture_mode=True,
        )
        # Another writer's reading, taken just now: the loop waits it out and says so. Then the clock moves past the
        # interval, and the next refresh fails.
        (state / "usage.json").write_text(
            json.dumps({"provider": provider, "status": "available", "checkedAt": int(clock[0] * 1000)}),
            encoding="utf-8",
        )
        stream = io.StringIO()
        with contextlib.redirect_stderr(stream):
            loop = threading.Thread(target=provider_core.refresh_usage_forever, args=(fake,), daemon=True)
            loop.start()
            deadline = time.monotonic() + 10
            while "usage refresh skipped" not in stream.getvalue() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertFalse(probes.is_set())
            clock[0] += 60
            self.assertTrue(probes.wait(10))
            deadline = time.monotonic() + 5
            while "usage refresh failed" not in stream.getvalue() and time.monotonic() < deadline:
                time.sleep(0.02)
            fake.stopping.set()
            loop.join(5)
        text = stream.getvalue()
        self.assertFalse(loop.is_alive())
        self.assertIn("usage refresh skipped: usage.json is fresh for 0.2 more s", text)
        self.assertIn("usage refresh failed: OSError: disk gone", text)

    def test_fixture_mode_refresh_refuses_non_disposable_sandbox_usage_and_survives_unwritable_dir(self) -> None:
        core_dir = str(ROOT / "endpoint" / "core")
        if core_dir not in sys.path:
            sys.path.insert(0, core_dir)
        import provider_core  # noqa: PLC0415

        provider = json.loads((ROOT / "bridge.json").read_text())["provider"]

        class StaticConnector(provider_core.Connector):
            provider_id = provider

            def __init__(self, *, fixture_mode: bool = True) -> None:
                self.fixture_mode = fixture_mode

            def usage(self) -> dict[str, Any]:
                return {
                    "plan": "Fixture",
                    "rows": [{"id": "weekly", "windowMinutes": 10080, "usedPercent": 33, "models": None}],
                    "pools": [
                        {
                            "pool": self.provider_id,
                            "label": "Fixture",
                            "weekly": {"usedPercent": 33, "resetAt": None},
                        }
                    ],
                }

        fake_owner = temp_folder(self, "fake-owner-home-")
        live_sandbox = fake_owner / ".local" / "state" / "pi-subagent-sandbox"
        live_usage = live_sandbox / "usage.d"
        live_usage.mkdir(parents=True)
        sentinel = json.dumps({"schema": "pi-subagent-sandbox.usage.v1", "providers": [provider], "sentinel": "keep"})
        extra = json.dumps({"schema": "pi-subagent-sandbox.usage.v1", "providers": [provider], "sentinel": "prune"})
        (live_usage / f"{provider}.json").write_text(sentinel, encoding="utf-8")
        (live_usage / "other-pool.json").write_text(extra, encoding="utf-8")

        # 1. Non-disposable HOME fallback in fixture mode leaves live usage files untouched while refreshing usage.json.
        state_home = temp_folder(self, "fixture-home-state-")
        with (
            mock.patch.object(provider_core, "owner_home", return_value=fake_owner.resolve()),
            mock.patch.dict(os.environ, {"HOME": str(fake_owner), "XDG_STATE_HOME": ""}),
        ):
            self.assertTrue(provider_core.refresh_usage_once([StaticConnector()], state_home, interval_seconds=900))
        self.assertTrue((state_home / "usage.json").is_file())
        self.assertEqual((live_usage / f"{provider}.json").read_text(encoding="utf-8"), sentinel)
        self.assertEqual((live_usage / "other-pool.json").read_text(encoding="utf-8"), extra)

        # 2. A symlinked usage.d inside a disposable XDG_STATE_HOME targeting owner_home is also refused.
        xdg_link = temp_folder(self, "fixture-symlink-xdg-")
        (xdg_link / "pi-subagent-sandbox").mkdir(parents=True)
        (xdg_link / "pi-subagent-sandbox" / "usage.d").symlink_to(live_usage)
        state_link = temp_folder(self, "fixture-link-state-")
        with (
            mock.patch.object(provider_core, "owner_home", return_value=fake_owner.resolve()),
            mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(xdg_link)}),
        ):
            self.assertTrue(
                provider_core.refresh_usage_once(
                    [StaticConnector(fixture_mode=False)], state_link, interval_seconds=900, fixture_mode=True
                )
            )
        self.assertTrue((state_link / "usage.json").is_file())
        self.assertEqual((live_usage / f"{provider}.json").read_text(encoding="utf-8"), sentinel)
        self.assertEqual((live_usage / "other-pool.json").read_text(encoding="utf-8"), extra)

        # 3. A symlinked pi-subagent-sandbox folder targeting owner_home is also refused.
        xdg_parent_link = temp_folder(self, "fixture-parent-link-xdg-")
        (xdg_parent_link / "pi-subagent-sandbox").symlink_to(live_sandbox)
        state_parent = temp_folder(self, "fixture-parent-state-")
        with (
            mock.patch.object(provider_core, "owner_home", return_value=fake_owner.resolve()),
            mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(xdg_parent_link)}),
        ):
            self.assertTrue(provider_core.refresh_usage_once([StaticConnector()], state_parent, interval_seconds=900))
        self.assertTrue((state_parent / "usage.json").is_file())
        self.assertEqual((live_usage / f"{provider}.json").read_text(encoding="utf-8"), sentinel)
        self.assertEqual((live_usage / "other-pool.json").read_text(encoding="utf-8"), extra)

        # 4. An unwritable sandbox folder still completes usage.json refresh without throwing.
        xdg_ro = temp_folder(self, "fixture-ro-xdg-")
        ro_sandbox = xdg_ro / "pi-subagent-sandbox"
        ro_sandbox.mkdir(parents=True)
        ro_sandbox.chmod(0o500)
        self.addCleanup(lambda: ro_sandbox.chmod(0o700))
        state_ro = temp_folder(self, "fixture-ro-state-")
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(xdg_ro)}):
            self.assertTrue(
                provider_core.refresh_usage_once([StaticConnector(fixture_mode=False)], state_ro, interval_seconds=900)
            )
        self.assertTrue((state_ro / "usage.json").is_file())

    def test_fixture_mode_refuses_writable_sandbox_components_and_handles_symlinks_and_unreadable_usage_dir(
        self,
    ) -> None:
        core_dir = str(ROOT / "endpoint" / "core")
        if core_dir not in sys.path:
            sys.path.insert(0, core_dir)
        import provider_core  # noqa: PLC0415

        provider = json.loads((ROOT / "bridge.json").read_text())["provider"]

        class StaticConnector(provider_core.Connector):
            provider_id = provider

            def __init__(self, *, available: bool = True, fixture_mode: bool = True) -> None:
                self.fixture_mode = fixture_mode
                self._available = available

            def usage(self) -> dict[str, Any]:
                if not self._available:
                    return {"status": "unavailable", "reason": "none"}
                return {
                    "plan": "Fixture",
                    "rows": [{"id": "weekly", "windowMinutes": 10080, "usedPercent": 33, "models": None}],
                    "pools": [
                        {
                            "pool": self.provider_id,
                            "label": "Fixture",
                            "weekly": {"usedPercent": 33, "resetAt": None},
                        }
                    ],
                }

        # 1. Group-writable or world-writable pi-subagent-sandbox parent is refused in fixture mode.
        for bad_mode in (0o775, 0o777):
            with self.subTest(bad_mode=oct(bad_mode)):
                xdg_bad = temp_folder(self, "fixture-bad-sandbox-")
                bad_sandbox = xdg_bad / "pi-subagent-sandbox"
                bad_sandbox.mkdir(mode=0o700)
                bad_sandbox.chmod(bad_mode)
                self.addCleanup(bad_sandbox.chmod, 0o700)
                state_bad = temp_folder(self, "fixture-bad-state-")
                with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(xdg_bad)}):
                    self.assertTrue(
                        provider_core.refresh_usage_once([StaticConnector()], state_bad, interval_seconds=900)
                    )
                self.assertTrue((state_bad / "usage.json").is_file())
                self.assertFalse((bad_sandbox / "usage.d").exists())

        # 2. A world-writable ancestor (XDG_STATE_HOME) is refused in fixture mode even if sandbox is 0o700.
        xdg_wide = temp_folder(self, "fixture-wide-xdg-")
        wide_sandbox = xdg_wide / "pi-subagent-sandbox"
        wide_sandbox.mkdir(mode=0o700)
        xdg_wide.chmod(0o777)
        self.addCleanup(lambda: xdg_wide.chmod(0o700))
        state_wide = temp_folder(self, "fixture-wide-state-")
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(xdg_wide)}):
            self.assertTrue(provider_core.refresh_usage_once([StaticConnector()], state_wide, interval_seconds=900))
        self.assertTrue((state_wide / "usage.json").is_file())
        self.assertFalse((wide_sandbox / "usage.d").exists())

        # 3. A symlinked provider file inside usage.d never modifies its live target on replace.
        live_target_dir = temp_folder(self, "fixture-live-target-")
        live_sentinel_file = live_target_dir / "sentinel.json"
        sentinel_text = json.dumps({"schema": "pi-subagent-sandbox.usage.v1", "providers": [provider], "keep": True})
        live_sentinel_file.write_text(sentinel_text, encoding="utf-8")
        xdg_file_link = temp_folder(self, "fixture-file-link-xdg-")
        fl_usage = xdg_file_link / "pi-subagent-sandbox" / "usage.d"
        fl_usage.mkdir(parents=True, mode=0o700)
        (fl_usage / f"{provider}.json").symlink_to(live_sentinel_file)
        state_fl = temp_folder(self, "fixture-file-link-state-")
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(xdg_file_link)}):
            self.assertTrue(provider_core.refresh_usage_once([StaticConnector()], state_fl, interval_seconds=900))
        self.assertEqual(live_sentinel_file.read_text(encoding="utf-8"), sentinel_text)
        self.assertFalse((fl_usage / f"{provider}.json").is_symlink())

        # 4. Non-listable usage.d (0o300) keeps an existing figured provider file instead of writing a placeholder.
        xdg_nolist = temp_folder(self, "fixture-nolist-xdg-")
        nl_usage = xdg_nolist / "pi-subagent-sandbox" / "usage.d"
        nl_usage.mkdir(parents=True, mode=0o700)
        existing_file = nl_usage / f"{provider}.json"
        existing_text = json.dumps(
            {
                "schema": "pi-subagent-sandbox.usage.v1",
                "pool": provider,
                "label": "Fixture",
                "providers": [provider],
                "weekly": {"usedPercent": 42, "resetAt": None},
            }
        )
        existing_file.write_text(existing_text, encoding="utf-8")
        nl_usage.chmod(0o300)
        self.addCleanup(lambda: nl_usage.chmod(0o700))
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(xdg_nolist)}):
            provider_core.publish_usage_files({"status": "unavailable"}, provider, "Fixture", fixture_mode=True)
        nl_usage.chmod(0o700)
        self.assertEqual(existing_file.read_text(encoding="utf-8"), existing_text)

        # 5. On macOS, a 0o700 fixture sandbox dir with an allow ACL is still refused.
        if sys.platform == "darwin":
            xdg_acl = temp_folder(self, "fixture-acl-xdg-")
            acl_sandbox = xdg_acl / "pi-subagent-sandbox"
            acl_sandbox.mkdir(mode=0o700)
            subprocess.run(["/bin/chmod", "+a", "everyone allow add_file", str(acl_sandbox)], check=True)
            self.addCleanup(subprocess.run, ["/bin/chmod", "-N", str(acl_sandbox)], check=False)
            state_acl = temp_folder(self, "fixture-acl-state-")
            with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(xdg_acl)}):
                self.assertTrue(provider_core.refresh_usage_once([StaticConnector()], state_acl, interval_seconds=900))
            self.assertTrue((state_acl / "usage.json").is_file())
            self.assertFalse((acl_sandbox / "usage.d").exists())

        # 6. Production mode (fixture_mode=False) still follows an existing usage.d symlink.
        xdg_prod_link = temp_folder(self, "prod-symlink-xdg-")
        real_usage = temp_folder(self, "prod-symlink-target-")
        (xdg_prod_link / "pi-subagent-sandbox").mkdir(mode=0o700)
        (xdg_prod_link / "pi-subagent-sandbox" / "usage.d").symlink_to(real_usage)
        state_prod = temp_folder(self, "prod-symlink-state-")
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(xdg_prod_link)}):
            self.assertTrue(
                provider_core.refresh_usage_once(
                    [StaticConnector(fixture_mode=False)], state_prod, interval_seconds=900, fixture_mode=False
                )
            )
        self.assertTrue((real_usage / f"{provider}.json").is_file())

        # 7. Production mode refuses a usage.d symlink inside a group/world-writable sandbox dir.
        xdg_prod_untrusted = temp_folder(self, "prod-untrusted-symlink-xdg-")
        untrusted_target = temp_folder(self, "prod-untrusted-target-")
        untrusted_sandbox = xdg_prod_untrusted / "pi-subagent-sandbox"
        untrusted_sandbox.mkdir(mode=0o700)
        (untrusted_sandbox / "usage.d").symlink_to(untrusted_target)
        untrusted_sandbox.chmod(0o777)
        self.addCleanup(untrusted_sandbox.chmod, 0o700)
        state_prod_bad = temp_folder(self, "prod-untrusted-state-")
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(xdg_prod_untrusted)}):
            self.assertTrue(
                provider_core.refresh_usage_once(
                    [StaticConnector(fixture_mode=False)], state_prod_bad, interval_seconds=900, fixture_mode=False
                )
            )
        self.assertTrue((state_prod_bad / "usage.json").is_file())
        self.assertFalse((untrusted_target / f"{provider}.json").exists())

        # 8. Production mode refuses a usage.d symlink whose target traversal crosses a group/world-writable ancestor.
        xdg_prod_target_bad = temp_folder(self, "prod-bad-target-xdg-")
        writable_parent = temp_folder(self, "prod-writable-target-parent-")
        nested_target = writable_parent / "usage-target"
        nested_target.mkdir(mode=0o700)
        writable_parent.chmod(0o777)
        self.addCleanup(writable_parent.chmod, 0o700)
        good_sandbox = xdg_prod_target_bad / "pi-subagent-sandbox"
        good_sandbox.mkdir(mode=0o700)
        (good_sandbox / "usage.d").symlink_to(nested_target)
        state_prod_target_bad = temp_folder(self, "prod-bad-target-state-")
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(xdg_prod_target_bad)}):
            self.assertTrue(
                provider_core.refresh_usage_once(
                    [StaticConnector(fixture_mode=False)],
                    state_prod_target_bad,
                    interval_seconds=900,
                    fixture_mode=False,
                )
            )
        self.assertTrue((state_prod_target_bad / "usage.json").is_file())
        self.assertFalse((nested_target / f"{provider}.json").exists())


class PortInUseTest(unittest.TestCase):
    def test_linux_fixed_port_start_survives_a_contender_between_bind_and_listen(self) -> None:
        sys.path.insert(0, str(ROOT / "endpoint" / "core"))
        import provider_core  # noqa: PLC0415

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            address = probe.getsockname()
        native_linux = sys.platform == "linux"
        claim_path = None if native_linux else socket_folder(self) / "claim"
        test = self
        contending = False
        contender_bound = False
        interleaved = False

        class InterleavedSocket(socket.socket):
            owns_claim = False

            def bind(self, addr: Any) -> None:
                nonlocal contender_bound
                if self.family == socket.AF_UNIX and claim_path is not None:
                    # Use real Unix address exclusion on macOS, which has no abstract namespace.
                    test.assertTrue(addr.startswith("\0"))
                    super().bind(str(claim_path))
                    self.owns_claim = True
                elif self.family == socket.AF_INET and contending:
                    # Model the Linux kernel allowing the second SO_REUSEADDR bind before either listens.
                    test.assertEqual(addr, address)
                    test.assertTrue(self.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR))
                    contender_bound = True
                else:
                    super().bind(addr)

            def getsockname(self) -> Any:
                if self.family == socket.AF_INET and contending:
                    return address
                return super().getsockname()

            def listen(self, backlog: int = 0) -> None:
                nonlocal contending, interleaved
                if contending:
                    raise OSError(errno.EADDRINUSE, "the first TCP socket is bound but not yet listening")
                if not interleaved:
                    interleaved = True
                    contending = True
                    try:
                        with test.assertRaises(OSError) as loser:
                            provider_core.bind_server(*address)
                        test.assertEqual(loser.exception.errno, errno.EADDRINUSE)
                    finally:
                        contending = False
                    if contender_bound:
                        raise OSError(errno.EADDRINUSE, "both TCP sockets bound before either could listen")
                super().listen(backlog)

            def close(self) -> None:
                try:
                    super().close()
                finally:
                    if self.owns_claim and claim_path is not None:
                        claim_path.unlink()
                        self.owns_claim = False

        with mock.patch.object(sys, "platform", "linux"), mock.patch.object(socket, "socket", InterleavedSocket):
            with provider_core.bind_server(*address) as winner:
                self.assertEqual(winner.server_address, address)
                self.assertTrue(interleaved)
                self.assertFalse(contender_bound)
            with provider_core.bind_server(*address) as replacement:
                self.assertEqual(replacement.server_address, address)

    def test_an_endpoint_that_cannot_listen_says_only_that(self) -> None:
        """The port's holder may be this package's own endpoint, busy: the message names no holder."""
        import socket  # noqa: PLC0415

        folder = temp_folder(self, "bc-port-")
        sockets = socket_folder(self, "bct-")
        (folder / "fixture").mkdir()
        (folder / "fixture" / ".fake-cli-fixture").write_text(json.dumps({"log": str(folder / "prompts.jsonl")}))
        with socket.socket() as holder:
            holder.bind(("127.0.0.1", 0))
            holder.listen()
            port = holder.getsockname()[1]
            done = subprocess.run(  # nosec B603
                [
                    sys.executable,
                    str(HERE / "fake_endpoint.py"),
                    "serve",
                    "--port",
                    str(port),
                    "--fixture",
                    str(folder / "fixture"),
                    "--state-dir",
                    str(folder / "state"),
                    "--session-root",
                    str(folder / "s"),
                    "--socket-root",
                    str(sockets),
                ],
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn(
            f"could not listen on port {port} (Address already in use), so this endpoint did not start", done.stderr
        )
        self.assertNotIn("does not answer", done.stderr)

    @staticmethod
    def _stop_proc(proc: subprocess.Popen[str]) -> None:
        if proc.poll() is None:
            proc.send_signal(signal.SIGINT)
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()

    def test_two_concurrent_starts_on_one_fixed_port_keep_existing_behavior_without_retry(self) -> None:
        """Two concurrent starts on one fixed port leave one winner and one immediate EADDRINUSE exit, with no retry."""
        import socket  # noqa: PLC0415

        folder = temp_folder(self, "bc-port-race-")
        sockets = socket_folder(self, "bct-")
        (folder / "fixture").mkdir()
        (folder / "fixture" / ".fake-cli-fixture").write_text(json.dumps({"log": str(folder / "prompts.jsonl")}))
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]

        procs: list[tuple[subprocess.Popen[str], Path]] = []
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        for name in ("a", "b"):
            ready = folder / f"{name}.ready"
            proc = subprocess.Popen(  # nosec B603
                [
                    sys.executable,
                    str(HERE / "fake_endpoint.py"),
                    "serve",
                    "--port",
                    str(port),
                    "--fixture",
                    str(folder / "fixture"),
                    "--state-dir",
                    str(folder / f"state-{name}"),
                    "--session-root",
                    str(folder / f"s-{name}"),
                    "--socket-root",
                    str(sockets),
                    "--ready-file",
                    str(ready),
                ],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.addCleanup(self._stop_proc, proc)
            procs.append((proc, ready))

        deadline = time.monotonic() + 20.0
        winner: subprocess.Popen[str] | None = None
        loser: subprocess.Popen[str] | None = None
        while time.monotonic() < deadline and (winner is None or loser is None):
            winner = next((p for p, r in procs if r.is_file() and p.poll() is None), winner)
            loser = next((p for p, _ in procs if p.poll() is not None), loser)
            time.sleep(0.02)

        self.assertIsNotNone(winner, "one concurrent start must bind and become ready")
        self.assertIsNotNone(loser, "the losing concurrent start must exit immediately")
        assert loser is not None and winner is not None
        _, loser_err = loser.communicate(timeout=10)
        self.assertEqual(loser.returncode, 2, loser_err)
        self.assertIn(
            f"could not listen on port {port} (Address already in use), so this endpoint did not start",
            loser_err,
        )
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", "/status")
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        status = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(status["pid"], winner.pid)


if __name__ == "__main__":
    unittest.main()
