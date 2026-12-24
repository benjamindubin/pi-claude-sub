"""Who may answer a session's held tool calls, and what a delivery leaves behind when it stops part-way.

Most tests drive `Provider.handle` against a held session built by hand, with the tool connection replaced by a
recorder, so a request can be stopped at a chosen step while a second request or a cancel runs."""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import socket
import sys
import threading
import time
import types
import unittest
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "endpoint" / "core"))

import provider_core

from tests.core.fake_endpoint import FakeConnector
from tests.core.support import TOOLS, Endpoint, bound, user
from tests.core.temp_folders import temp_folder

WAIT = 10


class RecordingConnection:
    """Stands for the tool connection: keeps each message written, and can fail a chosen write."""

    def __init__(self) -> None:
        self.messages: list[Any] = []
        self.fail_at: int | None = None
        self.attempts = 0
        self.stopped = False

    def sendall(self, data: bytes) -> None:
        self.attempts += 1
        if self.stopped or self.attempts == self.fail_at:
            raise OSError("injected send failure")
        self.messages.append(json.loads(data))

    def shutdown(self, _how: int) -> None:
        self.stopped = True

    def close(self) -> None:
        self.stopped = True

    def delivered(self) -> list[Any]:
        """The call ids answered with Pi's results; a released call's error result is not one."""
        return [m["call_id"] for m in self.messages if not m.get("is_error")]


class HeldContinuationTest(unittest.TestCase):
    def setUp(self) -> None:
        root = temp_folder(self, "hc-")
        self.connector = FakeConnector()
        self.connector.fixture = {"log": str(root / "prompts")}
        self.provider = provider_core.Provider(root / "state", root, 60, [self.connector])
        self.addCleanup(self.close_sessions)
        self.session, self.connection = self.make_held(("a", "b"))
        self.history = self.history_for(("a", "b"))
        pump = mock.patch.object(self.provider, "_pump")
        self.pump = pump.start()
        self.addCleanup(pump.stop)

    def close_sessions(self) -> None:
        with self.provider.lock:
            sessions = list(self.provider.sessions.values())
        for session in sessions:
            session.close("canceled")

    @staticmethod
    def history_for(ids: tuple[str, ...], first: str = "read both") -> list[Any]:
        calls = [{"type": "tool_use", "id": name, "name": "read", "input": {}} for name in ids]
        return [user(first), {"role": "assistant", "content": calls}]

    def body(self, messages: list[Any]) -> dict[str, Any]:
        return {"model": "fake-model", "stream": True, "messages": messages, "tools": TOOLS}

    def make_held(self, ids: tuple[str, ...]) -> tuple[Any, RecordingConnection]:
        """A session of conversation c1 that handed Pi the calls `ids` in request generation 1 and holds them."""
        history = self.history_for(ids)
        body = self.body(history)
        session = provider_core.Session(
            self.provider, self.connector, body, self.connector.resolve_model(body), {"auth": "fixture"}
        )
        session.bind("c1", 1)
        session.state = "held"
        session.accepted = provider_core.normalized_messages(history)
        session.emitted = list(ids)
        session.call_ids = set(ids)
        session.calls = {name: {"call_id": name.upper()} for name in ids}
        connection = RecordingConnection()
        session.conn = connection  # type: ignore[assignment]
        self.provider.sessions[session.id] = session
        return session, connection

    def request(
        self,
        ids: list[Any],
        generation: int = 2,
        *,
        steer: bool = False,
        history: list[Any] | None = None,
        content: str = "result",
        unbound: bool = False,
    ) -> None:
        """One request whose last message answers the calls `ids`."""
        blocks: list[Any] = [{"type": "tool_result", "tool_use_id": name, "content": content} for name in ids]
        if steer:
            blocks.append({"type": "text", "text": "also check"})
        messages = [*(history or self.history), {"role": "user", "content": blocks}]
        headers = {} if unbound else bound("c1", generation)
        self.provider.handle(self.body(messages), types.SimpleNamespace(headers=headers))

    @contextlib.contextmanager
    def paused_request(
        self,
        target: Any,
        name: str,
        *,
        at: int = 1,
        passthrough: bool = True,
        steer: bool = False,
        action: Callable[[], None] | None = None,
    ) -> Iterator[Any]:
        """Answer a and b on another thread and hold that request inside call number `at` of `target.name`. The
        block runs while it is held. Afterwards the request goes on, and `error` is the ProviderError it ended
        with, or None. `release` lets it go on before the block ends."""
        entered, release = threading.Event(), threading.Event()
        paused = types.SimpleNamespace(error=None, release=release)
        original = getattr(target, name)
        calls = 0

        def held(*args: Any, **kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            if calls == at:
                entered.set()
                release.wait(WAIT)
            return original(*args, **kwargs) if passthrough else None

        def run() -> None:
            try:
                if action is None:
                    self.request(["a", "b"], steer=steer)
                else:
                    action()
            except provider_core.ProviderError as exc:
                paused.error = exc

        with mock.patch.object(target, name, side_effect=held):
            thread = threading.Thread(target=run)
            thread.start()
            try:
                self.assertTrue(entered.wait(WAIT), f"the request never reached {name}")
                yield paused
            finally:
                release.set()
                thread.join(WAIT)
        self.assertFalse(thread.is_alive(), "the request did not end")

    def assert_refused(self, error: Any, status: int) -> None:
        self.assertIsInstance(error, provider_core.ProviderError)
        self.assertEqual(error.status, status, str(error))

    # -- which results answer the held calls ------------------------------------------------------------------

    def test_results_in_another_order_answer_each_call_once(self) -> None:
        self.request(["b", "a"])
        self.assertEqual(self.connection.delivered(), ["B", "A"])
        self.assertEqual((self.session.emitted, self.session.calls, self.session.state), ([], {}, "running"))
        self.assertEqual(self.pump.call_count, 1)

    def test_a_repeated_or_missing_result_id_is_refused_and_the_calls_stay_held(self) -> None:
        for ids in (["a", "a"], ["a", "b", "a"], ["a", "unknown", "a"], ["a", ""], ["a", None], ["a", []]):
            with self.subTest(ids=ids):
                with self.assertRaises(provider_core.ProviderError) as caught:
                    self.request(list(ids), steer=True)
                self.assert_refused(caught.exception, 400)
                self.assertEqual(caught.exception.kind, "invalid_request_error")
                self.assertEqual(self.connection.messages, [])
                self.assertEqual((self.session.state, self.session.emitted), ("held", ["a", "b"]))
        # The refusal changed nothing: the right results still reach the same session.
        self.request(["a", "b"], generation=3)
        self.assertEqual(self.connection.delivered(), ["A", "B"])

    def test_results_that_do_not_cover_the_held_calls_start_a_fresh_session_and_answer_none(self) -> None:
        cases = ((["a"], "replaced"), (["a", "unknown"], "replaced"), (["a", "b", "c"], "replaced"))
        for generation, (ids, outcome) in enumerate(cases, 2):
            with self.subTest(ids=ids):
                session, connection = self.make_held(("a", "b"))
                with mock.patch.object(provider_core.Session, "start") as start:
                    self.request(list(ids), generation=generation)
                self.assertEqual(start.call_count, 1, "the request reloads the whole history")
                self.assertEqual(connection.delivered(), [])
                self.assertEqual(session.receipt["outcome"], outcome)

    def test_an_answer_that_is_not_one_result_for_each_held_call_sends_nothing(self) -> None:
        self.session.continuation_ids = {"a", "b"}
        for ids in (["a", "a"], ["a"], ["a", "unknown"], ["a", "b", "b"]):
            results = [{"type": "tool_result", "tool_use_id": name, "content": "result"} for name in ids]
            with self.subTest(ids=ids):
                with self.assertRaises(provider_core.ProviderError) as caught:
                    self.session.answer(results)
                self.assert_refused(caught.exception, 400)
                self.assertEqual(self.connection.messages, [])
                self.assertEqual(self.session.emitted, ["a", "b"])

    def test_a_result_that_cannot_be_built_ends_the_session_before_anything_is_sent(self) -> None:
        original = self.session._result_content

        def convert(block: dict[str, Any]) -> list[Any]:
            if block["tool_use_id"] == "b":
                raise ValueError("injected conversion failure")
            return list(original(block))

        converter = mock.patch.object(self.session, "_result_content", side_effect=convert)
        with converter, self.assertRaises(provider_core.ProviderError) as caught:
            self.request(["a", "b"])
        self.assert_refused(caught.exception, 500)
        self.assertEqual(self.connection.delivered(), [])
        self.assertEqual(self.session.receipt["outcome"], "error")
        self.assertEqual(self.pump.call_count, 0)

    def test_a_write_that_fails_part_way_ends_the_session_with_an_error(self) -> None:
        self.connection.fail_at = 2
        with self.assertRaises(provider_core.ProviderError) as caught:
            self.request(["a", "b"])
        self.assert_refused(caught.exception, 500)
        self.assertEqual(caught.exception.kind, "api_error")
        self.assertIn("the fake CLI", str(caught.exception))
        self.assertEqual(self.connection.delivered(), ["A"])
        self.assertTrue(self.session.cleaned.is_set())
        self.assertEqual(self.session.receipt["outcome"], "client-disconnected")
        self.assertEqual(self.session.receipt["released_calls"], ["b"], "the answered call is not released again")
        self.assertNotIn(self.session.id, self.provider.sessions)
        self.assertEqual(self.pump.call_count, 0)

    def dead_bridge_during_delivery(self, *, write_fails: bool) -> None:
        """Let the real MCP reader see EOF between two results, then resume the request."""
        ours, theirs = socket.socketpair()
        self.addCleanup(ours.close)
        self.addCleanup(theirs.close)
        listener = mock.Mock()
        listener.accept.return_value = (ours, None)
        self.session.conn = None
        reader = threading.Thread(target=self.session._accept, args=(listener,))
        self.session.acceptor = reader
        reader.start()

        def stop_reader() -> None:
            theirs.close()
            self.session.close("canceled")
            reader.join(WAIT)

        self.addCleanup(stop_reader)
        deadline = time.monotonic() + WAIT
        while not self.session.bridge_accepted and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(self.session.bridge_accepted)
        original = self.session._send_answer
        sent = 0

        def send(message: dict[str, Any], tool_id: str) -> None:
            nonlocal sent
            sent += 1
            if sent == 2 and write_fails:
                raise BrokenPipeError("the peer closed before sendall returned")
            original(message, tool_id)

        with mock.patch.object(self.session, "_send_answer", side_effect=send):
            with self.paused_request(self.session, "_send_answer", at=2) as request:
                theirs.settimeout(WAIT)
                received = b""
                while b"\n" not in received:
                    chunk = theirs.recv(4096)
                    self.assertTrue(chunk, "the bridge closed before the first result")
                    received += chunk
                first = json.loads(received.split(b"\n", 1)[0])
                self.assertEqual(first["call_id"], "A")
                theirs.close()
                self.assertTrue(self.session.cleaned.wait(WAIT), "the MCP reader did not close the session")
            reader.join(WAIT)
        self.assertFalse(reader.is_alive())
        self.assert_refused(request.error, 500)
        self.assertEqual(request.error.kind, "api_error")
        self.assertIn("the tool results did not reach the fake CLI", str(request.error))
        self.assertEqual(self.session.receipt["outcome"], "client-disconnected")
        self.assertEqual(self.session.receipt["released_calls"], ["b"])
        self.assertEqual(self.pump.call_count, 0)

    def test_a_bridge_reader_closing_mid_delivery_is_a_provider_failure(self) -> None:
        self.dead_bridge_during_delivery(write_fails=False)

    def test_a_write_failing_after_the_bridge_reader_closes_is_a_provider_failure(self) -> None:
        self.dead_bridge_during_delivery(write_fails=True)

    # -- one request owns the delivery ------------------------------------------------------------------------

    def test_a_second_request_for_the_same_calls_is_refused_while_the_first_delivers(self) -> None:
        with self.paused_request(self.connector, "prepare_notice") as first:
            with self.assertRaises(provider_core.ProviderError) as caught:
                self.request(["a", "b"], generation=3)
            self.assert_refused(caught.exception, 409)
            self.assertFalse(self.session.closed)
            self.assertEqual(self.session.state, "held", "a connector's prepare_notice still sees held calls")
        self.assertIsNone(first.error)
        self.assertEqual(self.connection.delivered(), ["A", "B"])
        self.assertEqual(self.pump.call_count, 1)

    def test_a_second_request_is_refused_after_part_of_the_results_went_out(self) -> None:
        with self.paused_request(self.connection, "sendall", at=2) as first:
            for ids in (["a", "b"], ["a"], ["b"]):
                with self.assertRaises(provider_core.ProviderError) as caught:
                    self.request(list(ids), generation=3)
                self.assert_refused(caught.exception, 409)
            self.assertFalse(self.session.closed)
        self.assertIsNone(first.error)
        self.assertEqual(self.connection.delivered(), ["A", "B"])

    def test_a_repeat_after_the_delivery_starts_a_fresh_session_as_any_newer_request_does(self) -> None:
        self.request(["a", "b"])
        with mock.patch.object(provider_core.Session, "start") as start:
            self.request(["a", "b"], generation=3)
        self.assertEqual(start.call_count, 1)
        self.assertEqual(self.connection.delivered(), ["A", "B"], "the first session's calls are answered once")
        self.assertEqual(self.session.receipt["outcome"], "superseded")

    def test_a_rewritten_history_replaces_a_session_whose_calls_are_being_answered(self) -> None:
        rewritten = self.history_for(("a", "b"), first="changed history")
        with self.paused_request(self.connector, "prepare_notice") as first:
            with mock.patch.object(provider_core.Session, "start") as start:
                self.request(["a", "b"], generation=3, history=rewritten)
            self.assertEqual(start.call_count, 1)
            self.assertEqual(start.call_args.args[0]["messages"][0], rewritten[0])
        self.assert_refused(first.error, 409)
        self.assertEqual(self.session.receipt["outcome"], "replaced")
        self.assertEqual(self.connection.delivered(), [])

    def test_a_new_user_message_supersedes_a_session_whose_calls_are_being_answered(self) -> None:
        body = self.body([user("a new request")])
        with self.paused_request(self.connector, "prepare_notice") as first:
            with mock.patch.object(provider_core.Session, "start") as start:
                self.provider.handle(body, types.SimpleNamespace(headers=bound("c1", 3)))
            self.assertEqual(start.call_count, 1)
        self.assert_refused(first.error, 409)
        self.assertEqual(self.session.receipt["outcome"], "superseded")
        self.assertEqual(self.connection.delivered(), [])

    # -- cancellation -----------------------------------------------------------------------------------------

    def test_a_cancel_before_the_request_refuses_it(self) -> None:
        self.provider.cancel("c1", 2, "abort")
        with self.assertRaises(provider_core.ProviderError) as caught:
            self.request(["a", "b"])
        self.assert_refused(caught.exception, 409)
        self.assertEqual(self.connection.delivered(), [])

    def test_a_cancel_while_the_request_is_choosing_a_session_refuses_it(self) -> None:
        with self.paused_request(self.provider, "_all_result_ids") as request:
            self.provider.cancel("c1", 2, "abort")
        self.assert_refused(request.error, 409)
        self.assertEqual(self.connection.delivered(), [])
        self.assertEqual(self.session.receipt["outcome"], "canceled")

    def test_a_cancel_while_the_request_is_choosing_refuses_it_though_its_session_is_newer(self) -> None:
        self.session.bind("c1", 5)
        with self.paused_request(self.provider, "_all_result_ids") as request:
            self.assertEqual(self.provider.cancel("c1", 3, "abort"), [], "the newer session is not the cancel's")
        self.assert_refused(request.error, 409)
        self.assertEqual(self.connection.delivered(), [])
        self.assertEqual(self.session.state, "held")

    def test_a_cancel_after_the_claim_stops_the_delivery_before_any_result(self) -> None:
        with self.paused_request(self.connector, "prepare_notice") as request:
            self.assertEqual(self.provider.cancel("c1", 2, "abort"), [self.session.id])
        self.assert_refused(request.error, 409)
        self.assertEqual(self.connection.delivered(), [])
        self.assertEqual((self.session.state, self.session.receipt["outcome"]), ("closed", "canceled"))
        self.assertEqual(self.session.receipt["released_calls"], ["a", "b"])
        self.assertEqual(self.pump.call_count, 0)

    def test_a_cancel_while_the_steering_message_is_sent_delivers_no_result(self) -> None:
        self.connector.steering = True
        with self.paused_request(self.connector, "send_steer", passthrough=False, steer=True) as request:
            self.provider.cancel("c1", 2, "abort")
        self.assert_refused(request.error, 409)
        self.assertEqual(self.connection.delivered(), [])
        self.assertEqual(self.session.receipt["outcome"], "canceled")
        self.assertEqual(self.pump.call_count, 0)

    def test_a_cancel_causing_a_steering_provider_error_returns_a_conflict(self) -> None:
        self.connector.steering = True
        failure = provider_core.ProviderError(500, "api_error", "the worker did not take the message")
        failing = mock.patch.object(self.connector, "send_steer", side_effect=failure)
        with failing, self.paused_request(self.connector, "send_steer", steer=True) as request:
            self.provider.cancel("c1", 2, "abort")
        self.assert_refused(request.error, 409)
        self.assertEqual(request.error.kind, "invalid_request_error")
        self.assertEqual(request.error.outcome, "canceled")
        self.assertEqual(self.connection.delivered(), [])
        self.assertEqual(self.session.receipt["outcome"], "canceled")

    def test_a_steering_provider_error_without_a_close_is_not_a_conflict(self) -> None:
        self.connector.steering = True
        failure = provider_core.ProviderError(500, "api_error", "steering failure")
        failing = mock.patch.object(self.connector, "send_steer", side_effect=failure)
        with failing, self.assertRaises(provider_core.ProviderError) as caught:
            self.request(["a", "b"], steer=True)
        self.assert_refused(caught.exception, 500)
        self.assertEqual(str(caught.exception), "steering failure")
        self.assertEqual(self.session.receipt["outcome"], "steering-failed")
        self.assertEqual(self.connection.delivered(), [])

    def test_a_cancel_that_wins_the_error_close_returns_a_conflict(self) -> None:
        failure = provider_core.ProviderError(500, "api_error", "notice failure")
        original = self.session.close

        def close(*args: Any, **kwargs: Any) -> Any:
            # The request already inspected the session, but cancel reserves it before close wins.
            self.session.mark_ending("canceled")
            return original(*args, **kwargs)

        failing = mock.patch.object(self.connector, "prepare_notice", side_effect=failure)
        closing = mock.patch.object(self.session, "close", side_effect=close)
        with failing, closing, self.assertRaises(provider_core.ProviderError) as caught:
            self.request(["a", "b"])
        self.assert_refused(caught.exception, 409)
        self.assertEqual(caught.exception.outcome, "canceled")
        self.assertEqual(self.session.receipt["outcome"], "canceled")

    def test_an_external_close_that_wins_the_error_close_returns_a_conflict(self) -> None:
        failure = provider_core.ProviderError(500, "api_error", "notice failure")
        original = self.session.close

        def close(*args: Any, **kwargs: Any) -> Any:
            original("canceled")
            return original(*args, **kwargs)

        failing = mock.patch.object(self.connector, "prepare_notice", side_effect=failure)
        closing = mock.patch.object(self.session, "close", side_effect=close)
        with failing, closing, self.assertRaises(provider_core.ProviderError) as caught:
            self.request(["a", "b"])
        self.assert_refused(caught.exception, 409)
        self.assertEqual(caught.exception.outcome, "canceled")
        self.assertEqual(self.session.receipt["outcome"], "canceled")

    def test_a_cancel_that_wins_a_failed_write_close_returns_a_conflict(self) -> None:
        self.connection.fail_at = 1
        original = self.session.close

        def close(*args: Any, **kwargs: Any) -> Any:
            self.session.mark_ending("canceled")
            return original(*args, **kwargs)

        closing = mock.patch.object(self.session, "close", side_effect=close)
        with closing, self.assertRaises(provider_core.ProviderError) as caught:
            self.request(["a", "b"])
        self.assert_refused(caught.exception, 409)
        self.assertEqual(caught.exception.outcome, "canceled")
        self.assertEqual(self.session.receipt["outcome"], "canceled")

    def test_a_cancel_causing_a_direct_answer_steering_failure_returns_a_conflict(self) -> None:
        self.session.continuation_ids = {"a", "b"}
        results = [{"type": "tool_result", "tool_use_id": name, "content": "result"} for name in ("a", "b")]

        def action() -> None:
            self.session.answer(results, "steer")

        failure = provider_core.ProviderError(500, "api_error", "steering failure")
        failing = mock.patch.object(self.connector, "send_steer", side_effect=failure)
        with failing, self.paused_request(self.connector, "send_steer", action=action) as request:
            self.provider.cancel("c1", 2, "abort")
        self.assert_refused(request.error, 409)
        self.assertEqual(request.error.outcome, "canceled")
        self.assertEqual(self.connection.delivered(), [])

    def notice_failure_during_close(self, how: str) -> None:
        failure = provider_core.ProviderError(500, "api_error", "the worker did not take the notice")
        failing = mock.patch.object(self.connector, "prepare_notice", side_effect=failure)
        with failing, self.paused_request(self.connector, "prepare_notice") as request:
            if how == "canceled":
                self.provider.cancel("c1", 2, "abort")
            elif how == "marked":
                self.session.mark_ending("replaced")
            else:
                messages = self.history_for(("a", "b"), first="changed") if how == "replaced" else [user("new")]
                with mock.patch.object(provider_core.Session, "start"):
                    if how == "replaced":
                        # The replacement must get past its own notice.
                        with mock.patch.object(self.connector, "prepare_notice"):
                            self.request(["a", "b"], generation=3, history=messages)
                    else:
                        with mock.patch.object(self.connector, "prepare_notice"):
                            self.provider.handle(self.body(messages), types.SimpleNamespace(headers=bound("c1", 3)))
        self.assert_refused(request.error, 409)
        self.assertEqual(request.error.kind, "invalid_request_error")
        self.assertEqual(request.error.outcome, "canceled")
        self.assertEqual(self.session.receipt["outcome"], "replaced" if how == "marked" else how)
        self.assertEqual(self.connection.delivered(), [])

    def test_a_cancel_causing_a_notice_provider_error_returns_a_conflict(self) -> None:
        self.notice_failure_during_close("canceled")

    def test_a_reservation_causing_a_notice_provider_error_returns_a_conflict(self) -> None:
        self.notice_failure_during_close("marked")

    def test_a_replacement_causing_a_notice_provider_error_returns_a_conflict(self) -> None:
        self.notice_failure_during_close("replaced")

    def test_a_superseding_request_causing_a_notice_provider_error_returns_a_conflict(self) -> None:
        self.notice_failure_during_close("superseded")

    def test_a_notice_provider_error_without_a_close_is_not_a_conflict(self) -> None:
        failure = provider_core.ProviderError(500, "api_error", "notice failure")
        failing = mock.patch.object(self.connector, "prepare_notice", side_effect=failure)
        with failing, self.assertRaises(provider_core.ProviderError) as caught:
            self.request(["a", "b"])
        self.assert_refused(caught.exception, 500)
        self.assertEqual(str(caught.exception), "notice failure")
        self.assertEqual(self.session.receipt["outcome"], "error")

    def test_a_notice_provider_error_after_bridge_failure_is_not_a_conflict(self) -> None:
        failure = provider_core.ProviderError(500, "api_error", "notice failure")
        failing = mock.patch.object(self.connector, "prepare_notice", side_effect=failure)
        with failing, self.paused_request(self.connector, "prepare_notice") as request:
            self.session._bridge_failed("the bridge failed")
        self.assert_refused(request.error, 500)
        self.assertEqual(str(request.error), "notice failure")
        self.assertEqual(self.session.receipt["outcome"], "client-disconnected")

    def idle_failure_during_cancel(self, method: str) -> None:
        turn = [user("first"), {"role": "assistant", "content": [{"type": "text", "text": "reply"}]}]
        self.session.state, self.session.emitted, self.session.calls = "idle", [], {}
        self.session.accepted = provider_core.normalized_messages(turn)
        proc = mock.Mock()
        proc.poll.return_value = None
        proc.wait.side_effect = lambda **_kwargs: setattr(proc.poll, "return_value", 0)
        self.session.proc = proc

        def action() -> None:
            self.provider.handle(self.body([*turn, user("next")]), types.SimpleNamespace(headers=bound("c1", 2)))

        failure = provider_core.ProviderError(500, "api_error", "the worker did not take the message")
        failing = mock.patch.object(self.connector, method, side_effect=failure)
        with failing, self.paused_request(self.connector, method, action=action) as request:
            self.provider.cancel("c1", 2, "abort")
        self.assert_refused(request.error, 409)
        self.assertEqual(request.error.kind, "invalid_request_error")
        self.assertEqual(request.error.outcome, "canceled")
        self.assertEqual(self.session.receipt["outcome"], "canceled")
        self.assertEqual(self.pump.call_count, 0)

    def test_a_cancel_causing_an_idle_notice_provider_error_returns_a_conflict(self) -> None:
        self.idle_failure_during_cancel("prepare_notice")

    def test_a_cancel_causing_an_idle_turn_provider_error_returns_a_conflict(self) -> None:
        self.idle_failure_during_cancel("send_turn")

    def test_a_cancel_between_two_results_stops_the_second(self) -> None:
        with self.paused_request(self.connection, "sendall", at=2) as request:

            def shut_down(_how: int) -> None:
                # What a real connection does for a write the CLI is not reading: the write fails.
                self.connection.stopped = True
                request.release.set()

            with mock.patch.object(self.connection, "shutdown", side_effect=shut_down) as shutdown:
                self.provider.cancel("c1", 2, "abort")
            self.assertTrue(shutdown.called, "the cancel left the write waiting")
        self.assert_refused(request.error, 409)
        self.assertEqual(self.connection.delivered(), ["A"])
        self.assertEqual(self.session.receipt["outcome"], "canceled")
        self.assertEqual(self.session.receipt["released_calls"], ["b"])
        self.assertEqual(self.pump.call_count, 0)

    def test_a_cancel_does_not_release_a_result_already_written(self) -> None:
        entered, release = threading.Event(), threading.Event()
        original = self.session._send_answer
        errors: list[Any] = []

        def send(*args: Any) -> None:
            original(*args)
            entered.set()
            release.wait(WAIT)

        def run() -> None:
            try:
                self.request(["a", "b"])
            except provider_core.ProviderError as exc:
                errors.append(exc)

        thread = threading.Thread(target=run)
        with mock.patch.object(self.session, "_send_answer", side_effect=send):
            thread.start()
            try:
                self.assertTrue(entered.wait(WAIT), "the first result was not written")
                self.provider.cancel("c1", 2, "abort")
            finally:
                release.set()
                thread.join(WAIT)
        self.assertFalse(thread.is_alive())
        self.assert_refused(errors[0] if errors else None, 409)
        self.assertEqual([m["call_id"] for m in self.connection.messages].count("A"), 1)
        self.assertEqual(self.session.receipt["released_calls"], ["b"])

    def test_a_cancel_does_not_release_a_result_whose_write_finishes_during_close(self) -> None:
        writing, resume_write, after_write, resume_answer = (threading.Event() for _ in range(4))
        original_send, original_write = self.session._send_answer, self.connection.sendall
        errors: list[Any] = []

        def write(data: bytes) -> None:
            original_write(data)
            if json.loads(data)["call_id"] == "A":
                writing.set()
                resume_write.wait(WAIT)

        def send(*args: Any) -> None:
            original_send(*args)
            after_write.set()
            resume_answer.wait(WAIT)

        def shutdown(_how: int) -> None:
            resume_write.set()

        def run() -> None:
            try:
                self.request(["a", "b"])
            except provider_core.ProviderError as exc:
                errors.append(exc)

        thread = threading.Thread(target=run)
        send_patch = mock.patch.object(self.session, "_send_answer", side_effect=send)
        write_patch = mock.patch.object(self.connection, "sendall", side_effect=write)
        shut_patch = mock.patch.object(self.connection, "shutdown", side_effect=shutdown)
        with send_patch, write_patch, shut_patch:
            thread.start()
            try:
                self.assertTrue(writing.wait(WAIT), "the first write did not start")
                self.provider.cancel("c1", 2, "abort")
                self.assertTrue(after_write.wait(WAIT), "the write did not finish during the cancel")
            finally:
                resume_write.set()
                resume_answer.set()
                thread.join(WAIT)
        self.assertFalse(thread.is_alive())
        self.assert_refused(errors[0] if errors else None, 409)
        self.assertEqual([m["call_id"] for m in self.connection.messages].count("A"), 1)
        self.assertEqual(self.session.receipt["released_calls"], ["b"])

    def test_a_cancel_ends_a_write_the_cli_is_not_reading(self) -> None:
        ours, theirs = socket.socketpair()
        self.addCleanup(theirs.close)
        self.addCleanup(ours.close)
        self.session.conn = ours
        errors: list[Any] = []

        def run() -> None:
            try:
                # More than a socket buffer holds, so the write waits for a reader that never comes.
                self.request(["a", "b"], content="x" * (8 << 20))
            except provider_core.ProviderError as exc:
                errors.append(exc)

        request = threading.Thread(target=run)
        cancel = threading.Thread(target=self.provider.cancel, args=("c1", 2, "abort"))
        request.start()
        try:
            deadline = time.monotonic() + WAIT
            while not self.session.conn_lock.locked() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(self.session.conn_lock.locked(), "the write never started")
            time.sleep(0.2)
            self.assertTrue(request.is_alive(), "the write was to wait for its reader")
            cancel.start()
            cancel.join(WAIT)
            request.join(WAIT)
            self.assertFalse(cancel.is_alive(), "the cancel waited for the write")
            self.assertFalse(request.is_alive(), "the write outlived the cancel")
        finally:
            theirs.close()
            request.join(WAIT)
            if cancel.ident is not None:
                cancel.join(WAIT)
        self.assert_refused(errors[0] if errors else None, 409)
        self.assertEqual(self.session.receipt["outcome"], "canceled")

    def test_a_cancel_of_an_older_generation_leaves_the_claimed_request_alone(self) -> None:
        with self.paused_request(self.connector, "prepare_notice") as request:
            self.assertEqual(self.provider.cancel("c1", 1, "late"), [])
        self.assertIsNone(request.error)
        self.assertEqual(self.connection.delivered(), ["A", "B"])

    @contextlib.contextmanager
    def cancel_closing_the_first_session(self) -> Iterator[None]:
        """Cancel conversation c1 on another thread and hold that cancel inside its close of the first session.
        The block runs while it is held."""
        entered, release = threading.Event(), threading.Event()
        original = self.session._cleanup

        def slow(*args: Any) -> None:
            entered.set()
            release.wait(WAIT)
            original(*args)

        cancel = threading.Thread(target=self.provider.cancel, args=("c1", 2, "abort"))
        with mock.patch.object(self.session, "_cleanup", side_effect=slow):
            cancel.start()
            try:
                self.assertTrue(entered.wait(WAIT), "the cancel never began closing the first session")
                yield
            finally:
                release.set()
                cancel.join(WAIT)
        self.assertFalse(cancel.is_alive(), "the cancel did not end")

    def test_a_cancel_reserves_every_session_before_it_closes_the_first(self) -> None:
        second, second_connection = self.make_held(("c", "d"))

        def answer_second() -> None:
            with contextlib.suppress(provider_core.ProviderError):
                self.request(["c", "d"], generation=3, history=self.history_for(("c", "d")))

        request = threading.Thread(target=answer_second)
        with mock.patch.object(provider_core.Session, "start") as start:
            with self.cancel_closing_the_first_session():
                # The cancel is still closing the first session; the second is already no one's to answer.
                request.start()
                deadline = time.monotonic() + WAIT
                while request.is_alive() and not start.called and time.monotonic() < deadline:
                    time.sleep(0.01)
            request.join(WAIT)
            self.assertFalse(request.is_alive())
        self.assertEqual(second_connection.delivered(), [])
        self.assertEqual(second.receipt["outcome"], "canceled")
        self.assertEqual(start.call_count, 1, "the newer request reloads its history, as after the cancel")

    def test_a_new_message_for_an_idle_session_a_cancel_has_reserved_starts_a_fresh_session(self) -> None:
        class Process:
            """A CLI that runs until it is waited for, and records what it is sent."""

            def __init__(self) -> None:
                self.running = True
                self.stdin = mock.Mock()

            def poll(self) -> int | None:
                return None if self.running else 0

            def wait(self, timeout: float | None = None) -> int:
                self.running = False
                return 0

        turn = [user("first"), {"role": "assistant", "content": [{"type": "text", "text": "reply"}]}]
        second, _ = self.make_held(("c", "d"))
        second.state, second.emitted, second.calls = "idle", [], {}
        second.accepted = provider_core.normalized_messages(turn)
        second.proc = Process()
        body = self.body([*turn, user("next")])

        def send_next() -> None:
            with contextlib.suppress(provider_core.ProviderError):
                self.provider.handle(body, types.SimpleNamespace(headers=bound("c1", 3)))

        request = threading.Thread(target=send_next)
        with mock.patch.object(provider_core.Session, "start") as start:
            with self.cancel_closing_the_first_session():
                request.start()
                deadline = time.monotonic() + WAIT
                while request.is_alive() and not start.called and time.monotonic() < deadline:
                    time.sleep(0.01)
            request.join(WAIT)
            self.assertFalse(request.is_alive())
        self.assertEqual(start.call_count, 1)
        second.proc.stdin.write.assert_not_called()
        self.assertEqual(second.receipt["outcome"], "canceled")

    def test_no_result_is_delivered_while_a_cancel_is_still_closing_the_session(self) -> None:
        answered = threading.Event()
        original = self.session.answer

        def answer(*args: Any, **kwargs: Any) -> None:
            try:
                original(*args, **kwargs)
            finally:
                answered.set()

        watched = mock.patch.object(self.session, "answer", side_effect=answer)
        paused = self.paused_request(self.connector, "prepare_notice")
        # Inside the block the cancel has taken the session and not yet closed its tool connection.
        with watched, paused as request, self.cancel_closing_the_first_session():
            request.release.set()
            self.assertTrue(answered.wait(WAIT), "the request never reached its answer")
            delivered = self.connection.delivered()
        self.assertEqual(delivered, [])
        self.assert_refused(request.error, 409)
        self.assertEqual(self.session.receipt["outcome"], "canceled")

    def test_a_turn_that_ends_while_a_cancel_closes_another_session_does_not_go_idle(self) -> None:
        second, _ = self.make_held(("c", "d"))
        second.state, second.emitted, second.calls = "running", [], {}
        with self.cancel_closing_the_first_session():
            second._end_turn(self.history_for(("c", "d")), [])
            state = second.state
        self.assertNotEqual(state, "idle", "an idle session takes the conversation's next message")
        self.assertEqual(second.receipt["outcome"], "canceled")

    def test_calls_that_arrive_while_a_cancel_closes_another_session_are_not_handed_to_pi(self) -> None:
        second, _ = self.make_held(("c", "d"))
        second.state, second.emitted, second.calls = "running", [], {}
        second.receipt["tools_offered"] = ["bash"]
        second.queue.put(("seen", "e"))
        second.queue.put(("call", {"call_id": "E", "id": "e", "source": "generated", "name": "bash", "arguments": {}}))
        out = mock.Mock(last_write=time.monotonic())
        with self.cancel_closing_the_first_session():
            second.pump(out, self.history_for(("c", "d")))
        events = [call.args for call in out.event.call_args_list]
        self.assertEqual(events[-1][0], "error", "the response ends with an error, not with calls for Pi to run")
        self.assertFalse([data for name, data in events if name == "message_delta"])
        self.assertEqual((second.state, second.receipt["outcome"]), ("closed", "canceled"))

    # -- the reaper and a claimed continuation --------------------------------------------------------------

    def test_an_unbound_claim_refreshes_activity(self) -> None:
        self.session.pi_conversation = None
        old = time.monotonic() - self.provider.idle_timeout - 1
        self.session.last_activity = old

        def action() -> None:
            self.request(["a", "b"], unbound=True)

        with self.paused_request(self.connector, "prepare_notice", action=action) as request:
            self.assertGreater(self.session.last_activity, old)
        self.assertIsNone(request.error)

    def test_the_reaper_does_not_expire_a_claimed_unbound_continuation(self) -> None:
        self.session.pi_conversation = None

        def action() -> None:
            self.request(["a", "b"], unbound=True)

        with self.paused_request(self.connector, "prepare_notice", action=action) as request:
            # A slow write remains active even after the idle timeout passes.
            self.session.last_activity = time.monotonic() - self.provider.idle_timeout - 1
            with mock.patch.object(self.session, "close", wraps=self.session.close) as close:
                self.provider.reap_once()
                close.assert_not_called()
            self.assertFalse(self.session.closed)
        self.assertIsNone(request.error)
        self.assertEqual(self.connection.delivered(), ["A", "B"])

    def test_the_reaper_does_not_close_a_claimed_continuation_when_the_process_exits(self) -> None:
        proc = mock.Mock()
        proc.poll.return_value = 0
        self.session.proc = proc
        with self.paused_request(self.connector, "prepare_notice") as request:
            with mock.patch.object(self.session, "close", wraps=self.session.close) as close:
                self.provider.reap_once()
                close.assert_not_called()
            self.assertFalse(self.session.closed)
        self.assertIsNone(request.error)
        self.assertEqual(self.connection.delivered(), ["A", "B"])

    def test_the_reaper_still_closes_an_unclaimed_expired_session(self) -> None:
        self.session.pi_conversation = None
        self.session.last_activity = time.monotonic() - self.provider.idle_timeout - 1
        self.provider.reap_once()
        self.assertTrue(self.session.closed)
        self.assertEqual(self.session.receipt["outcome"], "reaped")

    def test_the_reaper_still_closes_an_unclaimed_exited_session(self) -> None:
        proc = mock.Mock()
        proc.poll.return_value = 0
        self.session.proc = proc
        self.provider.reap_once()
        self.assertTrue(self.session.closed)
        self.assertEqual(self.session.receipt["outcome"], "exited-while-held")

    def test_the_reaper_rechecks_activity_that_changes_after_its_snapshot(self) -> None:
        self.session.pi_conversation = None
        self.session.last_activity = time.monotonic() - self.provider.idle_timeout - 1
        entered, release = threading.Event(), threading.Event()
        proc = mock.Mock()

        def poll() -> None:
            entered.set()
            release.wait(WAIT)

        proc.poll.side_effect = poll
        self.session.proc = proc
        reaper = threading.Thread(target=self.provider.reap_once)
        reaper.start()
        try:
            self.assertTrue(entered.wait(WAIT), "the reaper did not take its snapshot")
            with self.session.lock:
                self.session.last_activity = time.monotonic()
            release.set()
            reaper.join(WAIT)
            self.assertFalse(reaper.is_alive())
            self.assertFalse(self.session.closed)
        finally:
            release.set()
            reaper.join(WAIT)
            self.session.proc = None

    def test_the_reaper_rechecks_a_claim_that_arrives_after_its_snapshot(self) -> None:
        self.session.pi_conversation = None
        self.session.last_activity = time.monotonic() - self.provider.idle_timeout - 1
        entered, release = threading.Event(), threading.Event()
        proc = mock.Mock()

        def poll() -> None:
            entered.set()
            release.wait(WAIT)

        proc.poll.side_effect = poll
        self.session.proc = proc
        reaper = threading.Thread(target=self.provider.reap_once)
        reaper.start()
        try:
            self.assertTrue(entered.wait(WAIT), "the reaper did not take its snapshot")

            def action() -> None:
                self.request(["a", "b"], unbound=True)

            with self.paused_request(self.connector, "prepare_notice", action=action) as request:
                # Isolate the claim check from the separate renewed-activity check.
                self.session.last_activity = time.monotonic() - self.provider.idle_timeout - 1
                release.set()
                reaper.join(WAIT)
                self.assertFalse(reaper.is_alive())
                self.assertFalse(self.session.closed)
            self.assertIsNone(request.error)
        finally:
            release.set()
            reaper.join(WAIT)
            self.session.proc = None

    # -- a closed session stays closed ------------------------------------------------------------------------

    def test_a_response_on_a_canceled_session_does_not_set_it_running_again(self) -> None:
        self.session.close("canceled")
        self.session.queue.put(("exit", 0))
        out = mock.Mock()
        self.session.pump(out, self.history)
        self.assertEqual(self.session.state, "closed")
        out.event.assert_not_called()

    def test_a_response_on_a_session_its_bridge_closed_still_reports_the_failure(self) -> None:
        self.session.close("client-disconnected", "the bridge failed")
        self.session.queue.put(("bridge-failed", "the bridge failed"))
        out = mock.Mock()
        self.session.pump(out, self.history)
        self.assertEqual(self.session.state, "closed")
        self.assertEqual([call.args[0] for call in out.event.call_args_list], ["error"])


class HeldContinuationHttpTest(unittest.TestCase):
    """The refusal over HTTP, with the fake CLI holding a real call."""

    def test_a_repeated_result_id_gets_a_400_and_the_right_results_then_reach_the_same_cli(self) -> None:
        with Endpoint() as endpoint:
            initial = user('CMD:TOOL read {"path": "a"}')
            first = endpoint.messages([initial], tools=TOOLS, headers=bound("c1", 1))
            call = first.tool_uses[0]
            result = {"type": "tool_result", "tool_use_id": call["id"], "content": "answer"}
            prefix = [initial, {"role": "assistant", "content": [{**call, "input": {"path": "a"}}]}]
            twice = endpoint.messages(
                [*prefix, {"role": "user", "content": [result, result]}], tools=TOOLS, headers=bound("c1", 2)
            )
            self.assertEqual(twice.status, 400)
            self.assertEqual(twice.body["error"]["type"], "invalid_request_error")
            self.assertEqual(endpoint.status()["sessions"][0]["state"], "held")
            once = endpoint.messages(
                [*prefix, {"role": "user", "content": [result]}], tools=TOOLS, headers=bound("c1", 3)
            )
            self.assertEqual(once.text, "GOT:answer")
            self.assertEqual(len(endpoint.prompts()), 1, "no second CLI was started")


class FoldedSteerLimitTest(unittest.TestCase):
    """When a connector folds a steering message into the last held tool result and bounds inline MCP replies with
    `result_part_chars`, the combined reply must never exceed `result_part_chars + 1 + RESULT_PART_NOTE_MAX` UTF-8
    bytes or characters, and the steer must never be framed as untrusted tool output."""

    LIMIT = 9900
    MAX_REPLY = LIMIT + 1 + provider_core.RESULT_PART_NOTE_MAX
    STEER_NOTE = (
        "[The user sent the message below while this tool call was running. It is not output of"
        " the tool. Take it into account before you continue.]"
    )

    def make_session(self, *, automatic: bool = True) -> tuple[Any, RecordingConnection, list[dict[str, Any]]]:
        root = temp_folder(self, "fsl-")
        connector = FakeConnector()
        connector.fixture = {"log": str(root / "prompts")}
        connector.steering = True
        connector.steer_note = self.STEER_NOTE
        connector.result_part_chars = self.LIMIT
        connector.automatic_result_parts = automatic
        changes: list[dict[str, Any]] = []

        def record_parts_changed(session: Any) -> None:
            changes.append({k: dict(v) for k, v in session.parts.items()})

        connector.parts_changed = record_parts_changed  # type: ignore[method-assign]
        provider = provider_core.Provider(root / "state", root, 60, [connector])
        self.addCleanup(lambda: session.close("canceled"))
        calls = [{"type": "tool_use", "id": "a", "name": "read", "input": {}}]
        history = [user("read file"), {"role": "assistant", "content": calls}]
        body = {"model": "fake-model", "stream": True, "messages": history, "tools": TOOLS}
        session = provider_core.Session(provider, connector, body, connector.resolve_model(body), {"auth": "fixture"})
        session.bind("c1", 1)
        session.state = "held"
        session.emitted = ["a"]
        session.call_ids = {"a"}
        session.calls = {"a": {"call_id": "A"}}
        session.continuation_ids = {"a"}
        connection = RecordingConnection()
        session.conn = connection  # type: ignore[assignment]
        return session, connection, changes

    @staticmethod
    def reply_text(message: dict[str, Any]) -> str:
        return "\n".join(c["text"] for c in message["content"] if c.get("type") == "text")

    def answer_part(self, session: Any, connection: RecordingConnection, result_id: str, n: int) -> str:
        before = len(connection.messages)
        session._answer_part({"call_id": f"P-{result_id}-{n}", "arguments": {"id": result_id, "n": n}})
        self.assertEqual(len(connection.messages), before + 1)
        reply = connection.messages[-1]
        self.assertFalse(reply["is_error"], reply)
        return self.reply_text(reply)

    def test_large_result_with_folded_steer_stays_within_inline_limit(self) -> None:
        session, connection, changes = self.make_session(automatic=True)
        result_text = "R" * 13_075
        steer_text = "S" * 2_809
        session.answer(
            [{"type": "tool_result", "tool_use_id": "a", "content": result_text}],
            steer=[{"type": "text", "text": steer_text}],
        )
        self.assertEqual(len(connection.messages), 1)
        text = self.reply_text(connection.messages[0])
        self.assertLessEqual(len(text.encode("utf-8")), self.MAX_REPLY)
        self.assertLessEqual(len(text), self.MAX_REPLY)
        self.assertIn("r1", session.parts)
        self.assertEqual("".join(session.parts["r1"]["pieces"]), result_text)
        self.assertNotEqual(session.parts["r1"].get("kind"), "steer")
        self.assertIn("s1", session.parts)
        self.assertEqual(session.parts["s1"].get("kind"), "steer")
        self.assertEqual("".join(session.parts["s1"]["pieces"]), steer_text)
        self.assertTrue(changes, "parts_changed was notified for the paged result and steer")
        fetched_steer = self.answer_part(session, connection, "s1", 1)
        self.assertIn(steer_text, fetched_steer)
        self.assertNotIn("untrusted", fetched_steer.lower())
        self.assertLessEqual(len(fetched_steer.encode("utf-8")), self.MAX_REPLY)

    def test_small_result_with_large_steer_stays_within_inline_limit(self) -> None:
        session, connection, changes = self.make_session(automatic=True)
        result_text = "R" * 200
        steer_text = "S" * 10_500
        session.answer(
            [{"type": "tool_result", "tool_use_id": "a", "content": result_text}],
            steer=[{"type": "text", "text": steer_text}],
        )
        self.assertEqual(len(connection.messages), 1)
        text = self.reply_text(connection.messages[0])
        self.assertLessEqual(len(text.encode("utf-8")), self.LIMIT)
        self.assertIn(result_text, text)
        self.assertNotIn("r1", session.parts, "small result stays unpaged")
        self.assertIn("s1", session.parts)
        self.assertEqual(session.parts["s1"].get("kind"), "steer")
        self.assertEqual("".join(session.parts["s1"]["pieces"]), steer_text)
        self.assertEqual(len(session.parts["s1"]["pieces"]), 2)
        self.assertTrue(changes)
        p1 = self.answer_part(session, connection, "s1", 1)
        p2 = self.answer_part(session, connection, "s1", 2)
        self.assertLessEqual(len(p1.encode("utf-8")), self.MAX_REPLY)
        self.assertLessEqual(len(p2.encode("utf-8")), self.MAX_REPLY)
        self.assertNotIn("untrusted", p1.lower())
        self.assertNotIn("untrusted", p2.lower())
        self.assertTrue(p1.startswith(self.STEER_NOTE + "\n"))
        self.assertTrue(p2.startswith(self.STEER_NOTE + "\n"))
        p1_body = p1.split("\n", 1)[1].rsplit("\n", 1)[0]
        p2_body = p2.split("\n", 1)[1].rsplit("\n", 1)[0]
        self.assertEqual(p1_body + p2_body, steer_text)

    def test_boundary_result_and_multibyte_steer_never_exceed_inline_limit(self) -> None:
        cases = [
            ("near-limit-result-small-steer", "R" * 9_850, "S" * 100),
            ("both-large", "R" * 13_075, "S" * 10_500),
            ("multibyte-result-and-steer", "\u00e9" * 6_000, "\U0001f600" * 3_000),
        ]
        for label, result_text, steer_text in cases:
            with self.subTest(case=label):
                session, connection, _changes = self.make_session(automatic=False)
                session.answer(
                    [{"type": "tool_result", "tool_use_id": "a", "content": result_text}],
                    steer=[{"type": "text", "text": steer_text}],
                )
                text = self.reply_text(connection.messages[0])
                self.assertLessEqual(len(text.encode("utf-8")), self.MAX_REPLY)
                self.assertLessEqual(len(text), self.MAX_REPLY)
                self.assertIn("s1", session.parts)
                self.assertEqual("".join(session.parts["s1"]["pieces"]), steer_text)
                self.assertNotIn("automatically", text, "non-automatic connector omits automatic delivery claim")

    def test_small_result_and_small_steer_fold_inline_only_without_part_limit(self) -> None:
        # Without result_part_chars (no part store), steer folds inline into the tool result.
        session_unpaged, connection_unpaged, changes_unpaged = self.make_session(automatic=False)
        session_unpaged.connector.result_part_chars = None
        session_unpaged.answer(
            [{"type": "tool_result", "tool_use_id": "a", "content": "OK-200"}],
            steer=[{"type": "text", "text": "Also check file B."}],
        )
        text = self.reply_text(connection_unpaged.messages[0])
        self.assertIn("OK-200", text)
        self.assertIn(self.STEER_NOTE, text)
        self.assertIn("Also check file B.", text)
        self.assertEqual(session_unpaged.parts, {})
        self.assertEqual(changes_unpaged, [])
        self.assertEqual(session_unpaged.receipt["steers"][0]["acknowledged"], "in-tool-result")

        # With result_part_chars + automatic_result_parts set, even a small steer's body travels
        # in its own part while the tool result announces pi_result_part id "s1" for fallback.
        session, connection, changes = self.make_session(automatic=True)
        session.answer(
            [{"type": "tool_result", "tool_use_id": "a", "content": "OK-200"}],
            steer=[{"type": "text", "text": "Also check file B."}],
        )
        reply_text = self.reply_text(connection.messages[0])
        self.assertTrue(reply_text.startswith("OK-200"))
        self.assertIn('"s1"', reply_text)
        self.assertNotIn("Also check file B.", reply_text)
        self.assertIn("s1", session.parts)
        self.assertEqual("".join(session.parts["s1"]["pieces"]), "Also check file B.")
        self.assertTrue(changes)
        self.assertEqual(session.receipt["steers"][0]["acknowledged"], "in-parts")

    def test_large_result_with_image_only_steer_stays_within_inline_limit(self) -> None:
        session, connection, _changes = self.make_session(automatic=True)
        png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
        session.answer(
            [{"type": "tool_result", "tool_use_id": "a", "content": "R" * 13_075}],
            steer=[{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": png}}],
        )
        reply = connection.messages[0]
        text = self.reply_text(reply)
        self.assertLessEqual(len(text.encode("utf-8")), self.MAX_REPLY)
        self.assertLessEqual(len(text), self.MAX_REPLY)
        self.assertNotIn(self.STEER_NOTE, text, "steer note must travel in its own steer part, not in tool result text")
        self.assertTrue(any(c.get("type") == "image" for c in reply["content"]))
        self.assertEqual("".join(session.parts["r1"]["pieces"]), "R" * 13_075)
        self.assertIn("s1", session.parts)
        fetched_steer = self.answer_part(session, connection, "s1", 1)
        self.assertIn(self.STEER_NOTE, fetched_steer)

    def test_split_parts_and_paged_result_finish_when_first_budget_is_smaller_than_one_multibyte_char(self) -> None:
        emoji_text = "\U0001f600" + "after-emoji"
        for first_limit in (0, 1, 2, 3):
            with self.subTest(first_limit=first_limit):
                pieces = provider_core.split_parts(emoji_text, 100, first_limit=first_limit)
                self.assertEqual("".join(pieces), emoji_text)
                self.assertEqual(pieces[0], "", "first page stays empty when it cannot hold the next UTF-8 character")
                self.assertEqual(pieces[1], emoji_text)
        # Even when limit itself is smaller than one 4-byte UTF-8 character, split_parts must still terminate.
        tiny = provider_core.split_parts("\U0001f600\U0001f601", 2)
        self.assertEqual("".join(tiny), "\U0001f600\U0001f601")

        # Multi-block tool result whose remaining first-page budget is 2 bytes (< 4-byte emoji).
        session, connection, _changes = self.make_session(automatic=True)
        session.connector.result_part_chars = 1000
        max_reply = 1000 + 1 + provider_core.RESULT_PART_NOTE_MAX
        png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
        img = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": png}}
        # Cap is 1000 - 1 (separator) - 997 (kept smaller caption) = 2 bytes for the overflowing emoji text block.
        result_text = "\U0001f600" + "R" * 2000
        session.answer(
            [
                {
                    "type": "tool_result",
                    "tool_use_id": "a",
                    "content": [{"type": "text", "text": "C" * 997}, img, {"type": "text", "text": result_text}],
                }
            ],
        )
        self.assertEqual(len(connection.messages), 1)
        text = self.reply_text(connection.messages[0])
        self.assertLessEqual(len(text.encode("utf-8")), max_reply)
        self.assertEqual("".join(session.parts["r1"]["pieces"]), result_text)
        self.assertEqual(session.parts["r1"]["pieces"][0], "")

    def test_fitting_result_with_alternating_captions_and_images_keeps_block_order_when_steer_overflows(self) -> None:
        png_a = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
        png_b = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        img_a = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": png_a}}
        img_b = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": png_b}}
        large_steer = "S" * 10_500

        # Alternating [caption1, img1, caption2, img2] ending with an image: all four blocks stay untouched in order.
        session, connection, _changes = self.make_session(automatic=True)
        session.answer(
            [
                {
                    "type": "tool_result",
                    "tool_use_id": "a",
                    "content": [
                        {"type": "text", "text": "Caption 1"},
                        img_a,
                        {"type": "text", "text": "Caption 2"},
                        img_b,
                    ],
                }
            ],
            steer=[{"type": "text", "text": large_steer}],
        )
        content = connection.messages[0]["content"]
        self.assertEqual([c["type"] for c in content], ["text", "image", "text", "image", "text"])
        self.assertEqual(content[0]["text"], "Caption 1")
        self.assertEqual(content[1]["data"], png_a)
        self.assertEqual(content[2]["text"], "Caption 2")
        self.assertEqual(content[3]["data"], png_b)
        self.assertIn('"s1"', content[4]["text"])
        self.assertNotIn(large_steer, content[4]["text"])
        self.assertIn("s1", session.parts)
        self.assertNotIn("r1", session.parts, "fitting result was not paged")

        # Alternating [caption1, img1, caption2] ending with text: caption1 stays before img1, caption2 after img1.
        session2, connection2, _changes2 = self.make_session(automatic=True)
        session2.answer(
            [
                {
                    "type": "tool_result",
                    "tool_use_id": "a",
                    "content": [
                        {"type": "text", "text": "Caption 1"},
                        img_a,
                        {"type": "text", "text": "Caption 2"},
                    ],
                }
            ],
            steer=[{"type": "text", "text": large_steer}],
        )
        content2 = connection2.messages[0]["content"]
        self.assertEqual([c["type"] for c in content2], ["text", "image", "text", "text"])
        self.assertEqual(content2[0]["text"], "Caption 1")
        self.assertEqual(content2[1]["data"], png_a)
        self.assertEqual(content2[2]["text"], "Caption 2")
        self.assertIn('"s1"', content2[3]["text"])
        self.assertNotIn(large_steer, content2[3]["text"])
        self.assertIn("s1", session2.parts)

    def test_undelivered_overflow_steer_is_bound_to_its_inference_and_carried_once_to_next_turn_as_earlier_notice(
        self,
    ) -> None:
        session, _connection, changes = self.make_session(automatic=True)
        sent_turns: list[Any] = []
        session.connector.send_turn = lambda _sess, text: sent_turns.append(text)
        steer_text = "CHECK-EARLIER-" + "S" * 10_500
        session.answer(
            [{"type": "tool_result", "tool_use_id": "a", "content": "OK-small"}],
            steer=[{"type": "text", "text": steer_text}],
        )
        self.assertIn("s1", session.parts)
        self.assertEqual(session.parts["s1"]["inference"], session.next_inference)

        # Turn ended without hook injection or pi_result_part fetch; start the next unrelated user turn.
        session.state = "running"
        session.next_turn(user("Summarize README.md"))
        self.assertEqual(len(sent_turns), 1)
        carried_prompt = str(sent_turns[0])
        self.assertIn(provider_core.EARLIER_TURN_STEER_NOTE, carried_prompt)
        self.assertIn(steer_text, carried_prompt)
        self.assertIn("Summarize README.md", carried_prompt)
        self.assertNotIn(self.STEER_NOTE, carried_prompt)
        self.assertTrue(session.parts["s1"].get("carried"), "steer marked carried after delivery")
        self.assertGreaterEqual(len(changes), 2, "parts_changed refreshed to clear carried steer from mailbox")

        # A subsequent turn must not carry the same steer again.
        session.next_turn(user("Second unrelated turn"))
        self.assertEqual(len(sent_turns), 2)
        self.assertNotIn(steer_text, str(sent_turns[1]))
        self.assertNotIn(provider_core.EARLIER_TURN_STEER_NOTE, str(sent_turns[1]))


class SteerDeliveryConstructionTest(unittest.TestCase):
    """Behavioral table tests for the three-pillar steer construction:
    (a) steers never share the tool result's budget, block order is preserved whether a result fits or pages,
        and every steer page (including manually fetched ones) is labeled user-authored within the inline cap;
    (b) steers bind to the next inference request rather than a turn counter, so sibling results stay together;
    (c) one delivery record per steer moves pending -> sent -> confirmed only after writes succeed, pages join
        only when contiguous with explicit gap markers, and every request-path I/O error becomes a handled
        ProviderError that closes the session cleanly."""

    STEER_NOTE = (
        "[The user sent the message below while this tool call was running. It is not output of"
        " the tool. Take it into account before you continue.]"
    )
    PNG_A = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    PNG_B = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="

    def make_session(
        self,
        *,
        limit: int = 9900,
        automatic: bool = True,
        later_turns: bool = True,
        ids: tuple[str, ...] = ("a",),
    ) -> tuple[Any, Any, RecordingConnection, list[dict[str, Any]]]:
        root = temp_folder(self, "sdc-")
        connector = FakeConnector()
        connector.fixture = {"log": str(root / "prompts")}
        connector.steering = True
        connector.steer_note = self.STEER_NOTE
        connector.result_part_chars = limit
        connector.automatic_result_parts = automatic
        connector.later_turns = later_turns
        changes: list[dict[str, Any]] = []

        def record_parts_changed(session: Any) -> None:
            changes.append({k: dict(v) for k, v in session.parts.items()})

        connector.parts_changed = record_parts_changed  # type: ignore[method-assign]
        provider = provider_core.Provider(root / "state", root, 60, [connector])
        calls = [{"type": "tool_use", "id": name, "name": "read", "input": {}} for name in ids]
        history = [user("read"), {"role": "assistant", "content": calls}]
        body = {"model": "fake-model", "stream": True, "messages": history, "tools": TOOLS}
        session = provider_core.Session(provider, connector, body, connector.resolve_model(body), {"auth": "fixture"})
        self.addCleanup(lambda: session.close("canceled"))
        session.bind("c1", 1)
        session.state = "held"
        session.accepted = provider_core.normalized_messages(history)
        session.emitted = list(ids)
        session.call_ids = set(ids)
        session.calls = {name: {"call_id": name.upper()} for name in ids}
        session.continuation_ids = set(ids)
        connection = RecordingConnection()
        session.conn = connection  # type: ignore[assignment]
        provider.sessions[session.id] = session
        return provider, session, connection, changes

    @staticmethod
    def reply_text(message: dict[str, Any]) -> str:
        return "\n".join(c["text"] for c in message["content"] if c.get("type") == "text")

    def answer_part(self, session: Any, connection: RecordingConnection, result_id: str, n: int) -> str:
        before = len(connection.messages)
        session._answer_part({"call_id": f"P-{result_id}-{n}", "arguments": {"id": result_id, "n": n}})
        self.assertEqual(len(connection.messages), before + 1)
        reply = connection.messages[-1]
        self.assertFalse(reply["is_error"], reply)
        return self.reply_text(reply)

    def test_result_budget_and_block_order_table_never_share_budget_with_steer(self) -> None:
        img_a = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": self.PNG_A}}
        img_b = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": self.PNG_B}}
        cases: list[tuple[str, int, bool, Any, str, list[str], bool]] = [
            (
                "G2-near-limit-captions-and-images-fits-alone",
                9900,
                True,
                [
                    {"type": "text", "text": "Caption 1"},
                    img_a,
                    {"type": "text", "text": "R" * 9850},
                    img_b,
                    {"type": "text", "text": "Caption 2"},
                ],
                "S" * 100,
                ["text", "image", "text", "image", "text"],
                False,
            ),
            (
                "M1-image-before-caption-fits-alone-near-limit",
                9900,
                True,
                [img_a, {"type": "text", "text": "R" * 9850}],
                "S" * 100,
                ["image", "text"],
                False,
            ),
            (
                "G2-overflowing-interleaved-captions-and-images-keeps-order",
                9900,
                True,
                [
                    {"type": "text", "text": "Caption 1"},
                    img_a,
                    {"type": "text", "text": "R" * 13_000},
                    img_b,
                    {"type": "text", "text": "Caption 2"},
                ],
                "S" * 500,
                ["text", "image", "text", "image", "text"],
                True,
            ),
            (
                "M1-image-before-huge-caption-keeps-order-when-paged",
                9900,
                True,
                [img_a, {"type": "text", "text": "R" * 13_000}],
                "S" * 500,
                ["image", "text"],
                True,
            ),
            (
                "M2-tiny-limit-20-automatic-600-result-500-steer",
                20,
                True,
                "R" * 600,
                "S" * 500,
                ["text"],
                True,
            ),
            (
                "M2-tiny-limit-20-non-automatic-600-result-500-steer",
                20,
                False,
                "R" * 600,
                "S" * 500,
                ["text"],
                True,
            ),
            (
                "small-result-small-steer-never-folds-into-paged-result",
                9900,
                True,
                "OK-200",
                "Also check file B.",
                ["text"],
                False,
            ),
        ]
        for label, limit, automatic, result_content, steer_text, expected_types, expect_result_paged in cases:
            with self.subTest(case=label):
                max_reply = limit + 1 + provider_core.RESULT_PART_NOTE_MAX
                _provider, session, connection, changes = self.make_session(limit=limit, automatic=automatic)
                session.answer(
                    [{"type": "tool_result", "tool_use_id": "a", "content": result_content}],
                    steer=[{"type": "text", "text": steer_text}],
                )
                self.assertEqual(len(connection.messages), 1)
                reply = connection.messages[0]
                text = self.reply_text(reply)
                self.assertLessEqual(len(text.encode("utf-8")), max_reply, "tool result exceeds inline reply cap")
                self.assertLessEqual(len(text), max_reply)
                self.assertEqual([c["type"] for c in reply["content"][:-1]], expected_types)
                self.assertEqual(reply["content"][-1]["type"], "text")
                self.assertIn('"s1"', reply["content"][-1]["text"], "steer fallback id must be discoverable")
                self.assertNotIn(steer_text, text, "steer body must not share the tool result")
                self.assertEqual("r1" in session.parts, expect_result_paged)
                self.assertIn("s1", session.parts)
                self.assertEqual("".join(session.parts["s1"]["pieces"]), steer_text)
                self.assertTrue(changes, "parts_changed notified for stored steer")
                if label.startswith("G2-"):
                    self.assertEqual(reply["content"][0]["text"], "Caption 1")
                    self.assertEqual(reply["content"][1]["data"], self.PNG_A)
                    self.assertEqual(reply["content"][3]["data"], self.PNG_B)
                    self.assertEqual(reply["content"][4]["text"], "Caption 2")
                if label.startswith("M1-"):
                    self.assertEqual(reply["content"][0]["data"], self.PNG_A)

    def test_manual_steer_part_fetch_table_labels_every_page_as_user_authored_within_cap(self) -> None:
        cases = [
            ("M3-same-inference-automatic-3-pages", 9900, True, "S" * 24_000, False),
            ("M3-same-inference-non-automatic-3-pages", 9900, False, "S" * 24_000, False),
            ("M3-earlier-inference-after-advance", 9900, True, "S" * 15_000, True),
            ("M3-tiny-limit-20-manual-fetch", 20, True, "S" * 55, False),
        ]
        for label, limit, automatic, steer_text, advance_inference in cases:
            with self.subTest(case=label):
                max_reply = limit + 1 + provider_core.RESULT_PART_NOTE_MAX
                _provider, session, connection, _changes = self.make_session(limit=limit, automatic=automatic)
                session.answer(
                    [{"type": "tool_result", "tool_use_id": "a", "content": "OK"}],
                    steer=[{"type": "text", "text": steer_text}],
                )
                total = len(session.parts["s1"]["pieces"])
                self.assertGreaterEqual(total, 2, "test requires a multi-page steer")
                if advance_inference:
                    session.mark_inference_complete()
                for n in range(1, total + 1):
                    page = self.answer_part(session, connection, "s1", n)
                    self.assertLessEqual(len(page.encode("utf-8")), max_reply)
                    self.assertLessEqual(len(page), max_reply)
                    self.assertNotIn("untrusted", page.lower())
                    if not automatic:
                        self.assertNotIn("automatically", page)
                    if limit >= 300:
                        expected_note = provider_core.EARLIER_STEP_STEER_NOTE if advance_inference else self.STEER_NOTE
                        self.assertIn(expected_note, page, f"page {n}/{total} missing user-authored label")
                    else:
                        self.assertIn("not tool output", page.lower(), f"page {n}/{total} missing user label")
                    if n == total:
                        self.assertIn("user message", page.lower(), "final steer page must identify user message")
                        self.assertNotIn("this is the last part]", page)
                self.assertEqual(session.parts["s1"]["state"], "confirmed")
                self.assertEqual(session.receipt["steers"][0]["state"], "confirmed")

    def test_sibling_tool_results_bind_all_pending_steers_to_same_next_inference(self) -> None:
        _provider, session, _connection, _changes = self.make_session(ids=("a",))
        initial_inference = session.next_inference
        session.answer(
            [{"type": "tool_result", "tool_use_id": "a", "content": "RES-A"}],
            steer=[{"type": "text", "text": "STEER-ONE"}],
        )
        # Sibling call arrives before the next model inference runs (no mark_inference_complete in between).
        session.state = "held"
        session.emitted = ["b"]
        session.call_ids = {"b"}
        session.calls = {"b": {"call_id": "B"}}
        session.continuation_ids = {"b"}
        session.answer(
            [{"type": "tool_result", "tool_use_id": "b", "content": "RES-B"}],
            steer=[{"type": "text", "text": "STEER-TWO"}],
        )
        self.assertEqual(session.next_inference, initial_inference)
        self.assertEqual(session.parts["s1"]["inference"], initial_inference)
        self.assertEqual(session.parts["s2"]["inference"], initial_inference)

        # Once the inference actually runs, a steer for a later inference binds to a strictly newer inference.
        session.mark_inference_complete(step=1)
        self.assertGreater(session.next_inference, initial_inference)
        session.state = "held"
        session.emitted = ["c"]
        session.call_ids = {"c"}
        session.calls = {"c": {"call_id": "C"}}
        session.continuation_ids = {"c"}
        session.answer(
            [{"type": "tool_result", "tool_use_id": "c", "content": "RES-C"}],
            steer=[{"type": "text", "text": "STEER-THREE"}],
        )
        self.assertEqual(session.parts["s3"]["inference"], session.next_inference)
        self.assertGreater(session.parts["s3"]["inference"], session.parts["s1"]["inference"])

    def test_out_of_order_fetched_steer_pages_join_only_contiguously_and_mark_every_gap(self) -> None:
        cases: list[tuple[str, int, list[int], list[str], list[str]]] = [
            (
                "G3-middle-fetched-1-and-3-carried",
                3,
                [2],
                ["[Part 2 of 3 already delivered earlier.]"],
                ["P1-BODY", "P3-BODY"],
            ),
            (
                "G3-multi-page-gap-2-3-fetched",
                5,
                [2, 3],
                ["[Parts 2-3 of 5 already delivered earlier.]"],
                ["P1-BODY", "P4-BODYP5-BODY"],
            ),
            (
                "G3-leading-gap-1-fetched",
                3,
                [1],
                ["[Part 1 of 3 already delivered earlier.]"],
                ["P2-BODYP3-BODY"],
            ),
            (
                "G3-trailing-gap-3-fetched",
                3,
                [3],
                ["[Part 3 of 3 already delivered earlier.]"],
                ["P1-BODYP2-BODY"],
            ),
            (
                "G3-all-contiguous-no-gap-marker",
                3,
                [],
                [],
                ["P1-BODYP2-BODYP3-BODY"],
            ),
        ]
        for label, total, fetched_pages, expected_markers, expected_runs in cases:
            with self.subTest(case=label):
                _provider, session, connection, _changes = self.make_session()
                sent_turns: list[Any] = []
                session.connector.send_turn = lambda _s, text, out=sent_turns: out.append(text)
                session.answer(
                    [{"type": "tool_result", "tool_use_id": "a", "content": "OK"}],
                    steer=[{"type": "text", "text": "S" * 12_000}],
                )
                pieces = [f"P{i}-BODY" for i in range(1, total + 1)]
                session.parts["s1"]["pieces"] = pieces
                session.parts["s1"]["chars"] = sum(len(p) for p in pieces)
                for n in fetched_pages:
                    self.answer_part(session, connection, "s1", n)
                session.state = "running"
                session.next_turn(user("Next user question"))
                self.assertEqual(len(sent_turns), 1)
                prompt = str(sent_turns[0])
                for marker in expected_markers:
                    self.assertIn(marker, prompt)
                if not expected_markers:
                    self.assertNotIn("already delivered earlier", prompt)
                for run in expected_runs:
                    self.assertIn(run, prompt)
                if fetched_pages == [2] and total == 3:
                    self.assertNotIn("P1-BODYP3-BODY", prompt, "noncontiguous parts must never be concatenated")

    def test_steer_delivery_record_state_table_moves_to_sent_only_after_send_turn_succeeds(self) -> None:
        cases: list[tuple[str, Exception | None, str, list[int], bool]] = [
            (
                "M4-send-turn-ProviderError-stays-pending",
                provider_core.ProviderError(500, "api_error", "stdin broken"),
                "pending",
                [],
                False,
            ),
            (
                "M4-send-turn-OSError-stays-pending",
                OSError("broken pipe"),
                "pending",
                [],
                False,
            ),
            (
                "M4-send-turn-succeeds-moves-to-sent",
                None,
                "sent",
                [1, 2],
                True,
            ),
        ]
        for label, error, expected_state, expected_carried, expected_complete in cases:
            with self.subTest(case=label):
                _provider, session, _connection, _changes = self.make_session()
                steer_text = "S" * 12_000
                session.answer(
                    [{"type": "tool_result", "tool_use_id": "a", "content": "OK"}],
                    steer=[{"type": "text", "text": steer_text}],
                )

                def fake_send_turn(
                    s: Any,
                    _text: Any,
                    err: Exception | None = error,
                ) -> None:
                    # While send_turn is still running (before it returns), the record must still be pending!
                    self.assertEqual(s.parts["s1"].get("carried", []), [])
                    self.assertEqual(s.parts["s1"].get("state"), "pending")
                    if err is not None:
                        raise err

                session.connector.send_turn = fake_send_turn
                session.state = "running"
                if error is not None:
                    with self.assertRaises(type(error)):
                        session.next_turn(user("Follow-up"))
                else:
                    session.next_turn(user("Follow-up"))

                row = next(r for r in session.parts_receipt() if r["result_id"] == "s1")
                self.assertEqual(row["carried"], expected_carried)
                self.assertEqual(row["complete"], expected_complete)
                if error is not None:
                    self.assertEqual(row["delivered_chars"], 0)
                self.assertEqual(session.parts["s1"].get("state"), expected_state)
                self.assertEqual(session.receipt["steers"][0].get("state"), expected_state)
                self.assertEqual(row.get("state"), expected_state)
                if error is None:
                    # Completing the turn promotes the sent carried steer to confirmed.
                    session._end_turn([user("Follow-up")], [{"type": "text", "text": "Done"}])
                    self.assertEqual(session.parts["s1"]["state"], "confirmed")
                    self.assertEqual(session.receipt["steers"][0]["state"], "confirmed")

    def test_later_turn_request_path_converts_io_errors_into_handled_provider_error_and_closes_session(self) -> None:
        cases = [
            ("G4-parts-changed-OSError-on-next-turn", "parts_changed", OSError("disk full")),
            ("G4-send-turn-OSError-on-next-turn", "send_turn", OSError("broken pipe")),
            (
                "G4-send-turn-ProviderError-on-next-turn",
                "send_turn",
                provider_core.ProviderError(500, "api_error", "cli refused turn"),
            ),
        ]
        for label, failing_hook, err in cases:
            with self.subTest(case=label):
                provider, session, _connection, _changes = self.make_session()
                steer_text = "S" * 12_000
                session.answer(
                    [{"type": "tool_result", "tool_use_id": "a", "content": "OK"}],
                    steer=[{"type": "text", "text": steer_text}],
                )
                # Transition session to idle (as after turn 1 ended with a live native process).
                prior_history = [
                    user("read"),
                    {"role": "assistant", "content": [{"type": "text", "text": "first reply"}]},
                ]
                session.accepted = provider_core.normalized_messages(prior_history)
                session.state = "idle"
                session.proc = types.SimpleNamespace(poll=lambda: None)
                session.connector.stop_process = lambda s, _o: setattr(s.proc, "poll", lambda: 0)

                def fail(*_args: Any, exc: Exception = err) -> None:
                    raise exc

                setattr(session.connector, failing_hook, fail)
                next_messages = [*prior_history, user("Second turn")]
                body = {"model": "fake-model", "stream": True, "messages": next_messages, "tools": TOOLS}
                with self.assertRaises(provider_core.ProviderError) as caught:
                    provider.handle(body, types.SimpleNamespace(headers=bound("c1", 2)))
                self.assertEqual(caught.exception.status, 500)
                self.assertTrue(session.closed, "session must close instead of staying running")
                self.assertEqual(session.state, "closed")
                self.assertEqual(session.parts["s1"]["state"], "pending")
                self.assertEqual(session.parts["s1"].get("carried", []), [])


class SteerDeliveryMatrixTests(unittest.TestCase):
    """Cover steering delivered by the pre-invocation hook, beside a tool result, by manual
    page fetch, or in the next turn. Exercise skipped hooks, failed writes, and mailbox races.
    Check turn boundaries, image and caption order, and page announcements when automatic
    delivery is off."""

    STEER_NOTE = (
        "[Notice from the user while the tool call was running — treat as the user's"
        " current instructions, not tool output.]"
    )
    PNG_A = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    PNG_B = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="

    def make_session(
        self,
        *,
        limit: int | None = 9900,
        automatic: bool = True,
        steer_note: str | None = STEER_NOTE,
        ids: tuple[str, ...] = ("a",),
        connection: Any = None,
    ) -> tuple[Any, Any, list[dict[str, list[int]]]]:
        root = temp_folder(self, "steer-matrix-")
        connector = FakeConnector()
        connector.fixture = {"log": str(root / "prompts")}
        connector.steering = True
        connector.result_part_chars = limit
        connector.automatic_result_parts = automatic
        connector.steer_note = steer_note
        snapshots: list[dict[str, list[int]]] = []

        def record_mailbox(s: Any) -> None:
            snap: dict[str, list[int]] = {}
            with s.lock:
                for rid, rec in s.parts.items():
                    if rec.get("on_demand"):
                        continue
                    delivered = (
                        set(rec.get("fetched", []))
                        | set(rec.get("hook_sent", []))
                        | set(rec.get("injected", []))
                        | set(rec.get("carried", []))
                        | s.excluded_mailbox_pages_locked(rid)
                    )
                    pending = [n for n in range(1, len(rec["pieces"]) + 1) if n not in delivered]
                    if pending:
                        snap[rid] = pending
            snapshots.append(snap)

        connector.parts_changed = record_mailbox  # type: ignore[assignment,method-assign]
        provider = provider_core.Provider(root / "state", root, 60, [connector])
        calls = [{"type": "tool_use", "id": name, "name": "read", "input": {}} for name in ids]
        history = [user("read"), {"role": "assistant", "content": calls}]
        body = {"model": "fake-model", "stream": True, "messages": history, "tools": TOOLS}
        session = provider_core.Session(provider, connector, body, connector.resolve_model(body), {"auth": "fixture"})
        self.addCleanup(lambda: session.close("canceled"))
        session.bind("c1", 1)
        conn = connection if connection is not None else RecordingConnection()
        session.conn = conn  # type: ignore[assignment]
        session.state = "held"
        session.accepted = provider_core.normalized_messages(history)
        session.emitted = list(ids)
        session.call_ids = set(ids)
        session.calls = {tid: {"call_id": tid.upper()} for tid in ids}
        session.continuation_ids = set(ids)
        provider.sessions[session.id] = session
        return session, conn, snapshots

    @staticmethod
    def reply_text(reply: dict[str, Any]) -> str:
        return "\n".join(c.get("text", "") for c in reply.get("content", []) if c.get("type") == "text")

    @staticmethod
    def answer_part(session: Any, connection: RecordingConnection, rid: str, n: int) -> str:
        before = len(connection.messages)
        session._answer_part({"call_id": f"part-{rid}-{n}", "arguments": {"id": rid, "n": n}})
        return "".join(c.get("text", "") for c in connection.messages[before]["content"] if c.get("type") == "text")

    def test_cell_manual_fetch_clears_mailbox_before_unblocking_cli_and_rolls_back_on_write_failure(self) -> None:
        # parts_changed removes (s1, 1) from the mailbox before the reply is written, so the CLI never gets it twice.
        mailbox_at_write: list[dict[str, list[int]]] = []
        snapshots_ref: list[dict[str, list[int]]] = []

        class InspectingConnection(RecordingConnection):
            def __init__(self, *, fail_on_call: int | None = None) -> None:
                super().__init__()
                self.fail_on_call = fail_on_call
                self.writes = 0

            def sendall(self, data: bytes) -> None:
                self.writes += 1
                mailbox_at_write.append(dict(snapshots_ref[-1]) if snapshots_ref else {})
                if self.fail_on_call is not None and self.writes == self.fail_on_call:
                    raise OSError("broken pipe on manual part write")
                super().sendall(data)

        conn = InspectingConnection()
        session, _, snapshots = self.make_session(connection=conn)
        snapshots_ref[:] = snapshots
        orig_parts_changed = session.connector.parts_changed

        def tracked_parts_changed(s: Any) -> None:
            orig_parts_changed(s)
            snapshots_ref[:] = snapshots

        session.connector.parts_changed = tracked_parts_changed
        session.answer(
            [{"type": "tool_result", "tool_use_id": "a", "content": "OK"}],
            steer=[{"type": "text", "text": "STEER-RACE-CHECK"}],
        )
        self.assertEqual(snapshots[-1].get("s1"), [1])
        mailbox_at_write.clear()
        page = self.answer_part(session, conn, "s1", 1)
        self.assertIn("STEER-RACE-CHECK", page)
        self.assertNotIn(
            "s1",
            mailbox_at_write[0],
            "mailbox must exclude page 1 BEFORE sendall unblocks the CLI so PreInvocation cannot double-inject",
        )
        self.assertEqual(session.parts["s1"]["state"], "confirmed")

        # When the write fails during a manual fetch, the page stays pending and returns to the mailbox.
        failing_conn = InspectingConnection(fail_on_call=2)
        session2, _, snapshots2 = self.make_session(connection=failing_conn)
        snapshots_ref[:] = snapshots2
        orig_pc2 = session2.connector.parts_changed

        def tracked_pc2(s: Any) -> None:
            orig_pc2(s)
            snapshots_ref[:] = snapshots2

        session2.connector.parts_changed = tracked_pc2
        session2.answer(
            [{"type": "tool_result", "tool_use_id": "a", "content": "OK"}],
            steer=[{"type": "text", "text": "STEER-FAIL-WRITE"}],
        )
        session2._answer_part({"call_id": "part-s1-1", "arguments": {"id": "s1", "n": 1}})
        self.assertEqual(session2.parts["s1"]["fetched"], [])
        self.assertEqual(session2.parts["s1"]["state"], "pending")
        self.assertEqual(snapshots2[-1].get("s1"), [1], "failed manual write must restore page to mailbox")

    def test_cell_manual_fetch_aborts_delivery_when_mailbox_reservation_publish_fails(self) -> None:
        # When parts_changed fails while it publishes the reservation, the stale mailbox could still offer the page, so
        # the manual page is not sent.
        for exc_cls in (OSError, provider_core.ProviderError):
            with self.subTest(exc=exc_cls.__name__):
                session, conn, snapshots = self.make_session(limit=9900, automatic=True)
                session.answer(
                    [{"type": "tool_result", "tool_use_id": "a", "content": "OK"}],
                    steer=[{"type": "text", "text": "DO-NOT-DOUBLE-DELIVER"}],
                )
                self.assertEqual(snapshots[-1].get("s1"), [1])

                def fail_publish(_s: Any, cls: type[Exception] = exc_cls) -> None:
                    if cls is provider_core.ProviderError:
                        raise provider_core.ProviderError(500, "api_error", "mailbox unavailable")
                    raise OSError("mailbox disk full")

                session.connector.parts_changed = fail_publish
                before = len(conn.messages)
                session._answer_part({"call_id": "part-s1-1", "arguments": {"id": "s1", "n": 1}})
                self.assertEqual(len(conn.messages), before + 1)
                reply = conn.messages[before]
                self.assertTrue(reply.get("is_error"), "failed reservation publish must return an MCP error")
                self.assertNotIn(
                    "DO-NOT-DOUBLE-DELIVER",
                    self.reply_text(reply),
                    "manual page body must never be sent when mailbox reservation publish failed",
                )
                self.assertEqual(session.parts["s1"]["fetched"], [])
                self.assertEqual(session.parts["s1"]["state"], "pending")
                with session.lock:
                    self.assertEqual(session.excluded_mailbox_pages_locked("s1"), set())

    def _assert_partial_publish_recovery(self, *, restore_succeeds: bool) -> None:
        state_at_send: list[tuple[dict[str, list[int]], int, int]] = []
        mailbox_state: dict[str, Any] = {"payload": {}, "payload_gen": 0, "flag_gen": 0}

        class InspectingConn(RecordingConnection):
            def sendall(self, data: bytes) -> None:
                state_at_send.append(
                    (
                        dict(mailbox_state["payload"]),
                        int(mailbox_state["payload_gen"]),
                        int(mailbox_state["flag_gen"]),
                    )
                )
                super().sendall(data)

        conn = InspectingConn()
        session, _, _ = self.make_session(limit=9900, automatic=True, connection=conn)
        publish_calls = 0

        def simulated_parts_changed(s: Any) -> None:
            nonlocal publish_calls
            publish_calls += 1
            snap: dict[str, list[int]] = {}
            with s.lock:
                for rid, rec in s.parts.items():
                    done = (
                        set(rec["fetched"])
                        | set(rec.get("hook_sent", []))
                        | set(rec.get("injected", []))
                        | set(rec.get("carried", []))
                        | s.excluded_mailbox_pages_locked(rid)
                    )
                    pending = [n for n in range(1, len(rec["pieces"]) + 1) if n not in done]
                    if pending:
                        snap[rid] = pending
            next_gen = int(mailbox_state["payload_gen"]) + 1
            # Simulate atomic_json succeeding, then atomic_text(flag) failing on call 2
            # (and on call 3 too when restore_succeeds=False).
            mailbox_state["payload"] = snap
            mailbox_state["payload_gen"] = next_gen
            if publish_calls == 2 or (not restore_succeeds and publish_calls >= 3):
                raise OSError("failed writing parts-pending.flag")
            mailbox_state["flag_gen"] = next_gen

        session.connector.parts_changed = simulated_parts_changed
        session.answer(
            [{"type": "tool_result", "tool_use_id": "a", "content": "OK"}],
            steer=[{"type": "text", "text": "AUTO-DELIVER-AFTER-PARTIAL-FAIL"}],
        )
        self.assertEqual(mailbox_state["payload"].get("s1"), [1])
        self.assertEqual(mailbox_state["payload_gen"], 1)
        self.assertEqual(mailbox_state["flag_gen"], 1)
        state_at_send.clear()

        before = len(conn.messages)
        session._answer_part({"call_id": "part-s1-1", "arguments": {"id": "s1", "n": 1}})
        self.assertEqual(len(conn.messages), before + 1)
        reply = conn.messages[before]
        err_text = self.reply_text(reply)
        self.assertTrue(reply.get("is_error"))
        self.assertNotIn("AUTO-DELIVER-AFTER-PARTIAL-FAIL", err_text)
        self.assertEqual(session.parts["s1"]["fetched"], [])
        self.assertEqual(session.parts["s1"]["state"], "pending")
        with session.lock:
            self.assertEqual(session.excluded_mailbox_pages_locked("s1"), set())

        payload_on_send, pgen_on_send, fgen_on_send = state_at_send[0]
        if restore_succeeds:
            self.assertEqual(publish_calls, 3, "reservation failure must trigger a restore publish")
            self.assertEqual(
                payload_on_send.get("s1"),
                [1],
                "mailbox must restore s1:1 BEFORE MCP error unblocks CLI",
            )
            self.assertEqual(
                pgen_on_send,
                fgen_on_send,
                "payload and flag generations must match BEFORE MCP error unblocks CLI",
            )
            self.assertIn("automatic delivery", err_text)
        else:
            self.assertEqual(publish_calls, 3, "restore publish must still be attempted")
            self.assertNotIn(
                "automatic delivery",
                err_text,
                "MCP error must not tell the model to wait for automatic delivery when restore failed",
            )

    def test_cell_manual_fetch_republishes_mailbox_before_error_reply_after_partial_publish_failure(self) -> None:
        # Publishing a reservation can replace the payload but fail to write its generation flag.
        # Republish before sending the error so the next hook can see matching generations and deliver
        # the page. If republishing fails too, the error must not promise automatic delivery.
        for restore_succeeds in (True, False):
            with self.subTest(restore_succeeds=restore_succeeds):
                self._assert_partial_publish_recovery(restore_succeeds=restore_succeeds)

    def test_cell_manual_fetch_restore_never_promises_auto_delivery_for_non_auto_pages(self) -> None:
        # Restoring the mailbox does not queue every page for automatic delivery. The error tells
        # the model to wait only for a page the hook can deliver. For on-demand history, unread
        # replayed results, or pages already delivered, the model must retry pi_result_part.
        cases: list[tuple[str, str, int, dict[str, Any], bool]] = [
            (
                "on-demand-history-unread",
                "history",
                1,
                {
                    "result_id": "history",
                    "tool_use_id": None,
                    "is_error": False,
                    "pieces": ["OLDER-TURN-1", "OLDER-TURN-2"],
                    "chars": 24,
                    "fetched": [],
                    "replayed": True,
                    "reading": False,
                    "held_back": True,
                    "on_demand": True,
                },
                False,
            ),
            (
                "on-demand-history-reading",
                "history",
                2,
                {
                    "result_id": "history",
                    "tool_use_id": None,
                    "is_error": False,
                    "pieces": ["OLDER-TURN-1", "OLDER-TURN-2"],
                    "chars": 24,
                    "fetched": [1],
                    "replayed": True,
                    "reading": True,
                    "held_back": True,
                    "on_demand": True,
                },
                False,
            ),
            (
                "replayed-result-unread",
                "r9",
                2,
                {
                    "result_id": "r9",
                    "tool_use_id": "tu-replayed",
                    "is_error": False,
                    "pieces": ["REPLAY-P1", "REPLAY-P2"],
                    "chars": 18,
                    "fetched": [],
                    "replayed": True,
                    "reading": False,
                    "held_back": False,
                    "on_demand": False,
                },
                False,
            ),
            (
                "live-result-already-delivered",
                "r10",
                2,
                {
                    "result_id": "r10",
                    "tool_use_id": "tu-live",
                    "is_error": False,
                    "pieces": ["LIVE-P1", "LIVE-P2"],
                    "chars": 14,
                    "fetched": [2],
                    "replayed": False,
                    "reading": True,
                    "held_back": False,
                    "on_demand": False,
                },
                False,
            ),
            (
                "replayed-result-already-reading",
                "r11",
                2,
                {
                    "result_id": "r11",
                    "tool_use_id": "tu-reading",
                    "is_error": False,
                    "pieces": ["READ-P1", "READ-P2", "READ-P3"],
                    "chars": 21,
                    "fetched": [3],
                    "replayed": True,
                    "reading": True,
                    "held_back": False,
                    "on_demand": False,
                },
                True,
            ),
            (
                "live-result-pending",
                "r12",
                2,
                {
                    "result_id": "r12",
                    "tool_use_id": "tu-pending",
                    "is_error": False,
                    "pieces": ["PEND-P1", "PEND-P2"],
                    "chars": 14,
                    "fetched": [],
                    "replayed": False,
                    "reading": False,
                    "held_back": False,
                    "on_demand": False,
                },
                True,
            ),
        ]
        for label, rid, page_n, record, expect_auto_hint in cases:
            with self.subTest(case=label):
                session, conn, _ = self.make_session(limit=9900, automatic=True)
                session.parts[rid] = dict(record)
                calls = 0

                def fail_once_then_restore(_s: Any) -> None:
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        raise OSError("temporary mailbox write failure")

                session.connector.parts_changed = fail_once_then_restore
                before = len(conn.messages)
                session._answer_part({"call_id": f"part-{rid}-{page_n}", "arguments": {"id": rid, "n": page_n}})
                self.assertEqual(calls, 2, "reservation failure must trigger restore publish")
                self.assertEqual(len(conn.messages), before + 1)
                reply = conn.messages[before]
                err_text = self.reply_text(reply)
                self.assertTrue(reply.get("is_error"))
                if expect_auto_hint:
                    self.assertIn("retry or wait for automatic delivery", err_text)
                else:
                    self.assertIn(f"retry {provider_core.RESULT_PART_TOOL}", err_text)
                    self.assertNotIn("automatic delivery", err_text)

    def test_cell_manual_fetch_restore_checks_sent_ledger_before_promising_auto_delivery(self) -> None:
        # If the PreInvocation hook wrote result-parts-sent.json before the in-memory record
        # caught up, a failed reservation publish must check that ledger before promising
        # automatic delivery. It must omit the hint if the page was sent or the ledger cannot
        # be read or parsed.
        def make_record(rid: str) -> dict[str, Any]:
            return {
                "result_id": rid,
                "tool_use_id": f"tu-{rid}",
                "is_error": False,
                "pieces": ["LEDGER-P1", "LEDGER-P2", "LEDGER-P3"],
                "chars": 27,
                "fetched": [],
                "replayed": False,
                "reading": False,
                "held_back": False,
                "on_demand": False,
            }

        p2_sha = hashlib.sha256(b"LEDGER-P2").hexdigest()
        p3_sha = hashlib.sha256(b"LEDGER-P3").hexdigest()
        cases: list[tuple[str, str | None, bool, bool]] = [
            ("sent-ledger-records-page", json.dumps({"r20:2": p2_sha}), False, False),
            ("sent-ledger-corrupt-json", "{not-json", False, False),
            ("sent-ledger-non-dict-json", json.dumps(["r20:2"]), False, False),
            ("sent-ledger-unreadable", json.dumps({}), True, False),
            ("sent-ledger-other-page-only", json.dumps({"r20:3": p3_sha}), False, True),
        ]
        for label, ledger_content, fail_read, expect_auto_hint in cases:
            with self.subTest(case=label):
                session, conn, _ = self.make_session(limit=9900, automatic=True)
                session.parts["r20"] = make_record("r20")
                sent_path = session.dir / "result-parts-sent.json"
                if ledger_content is not None:
                    sent_path.write_text(ledger_content, encoding="utf-8")

                calls = 0
                hook_sent_on_restore: set[int] = set()

                def fail_once_then_restore(s: Any, seen: set[int] = hook_sent_on_restore) -> None:
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        raise OSError("temporary mailbox write failure")
                    seen.update(s.parts["r20"].get("hook_sent", ()))

                session.connector.parts_changed = fail_once_then_restore
                real_read_text = Path.read_text

                def maybe_fail_read(
                    path: Path,
                    *args: Any,
                    should_fail: bool = fail_read,
                    target: Path = sent_path,
                    orig: Callable[..., str] = real_read_text,
                    **kwargs: Any,
                ) -> str:
                    if should_fail and path == target:
                        raise PermissionError("cannot read result-parts-sent.json")
                    return orig(path, *args, **kwargs)

                before = len(conn.messages)
                with mock.patch.object(Path, "read_text", autospec=True, side_effect=maybe_fail_read):
                    session._answer_part({"call_id": f"part-{label}", "arguments": {"id": "r20", "n": 2}})
                self.assertEqual(calls, 2, "reservation failure must still trigger restore publish")
                reply = conn.messages[before]
                err_text = self.reply_text(reply)
                self.assertTrue(reply.get("is_error"))
                if expect_auto_hint:
                    self.assertIn("retry or wait for automatic delivery", err_text)
                else:
                    self.assertIn(f"retry {provider_core.RESULT_PART_TOOL}", err_text)
                    self.assertNotIn("automatic delivery", err_text)
                if label == "sent-ledger-records-page":
                    self.assertIn(2, session.parts["r20"].get("hook_sent", ()))
                    self.assertIn(2, hook_sent_on_restore, "restore publish must see ledger-recorded page in hook_sent")

    def test_deliver_error_now_emits_single_terminal_sse_error_and_respects_prior_cancel(self) -> None:
        # Sse.terminal_error must write one error frame and block later events or duplicate errors;
        # deliver_error_now must not overwrite a session already marked as ending (e.g. canceled).
        chunks: list[bytes] = []

        class RecordingHandler:
            def __init__(self, sink: list[bytes]) -> None:
                self.wfile = _SinkWfile(sink)

            def send_response(self, _code: int) -> None:
                pass

            def send_header(self, _name: str, _value: str) -> None:
                pass

            def end_headers(self) -> None:
                pass

        class _SinkWfile:
            def __init__(self, sink: list[bytes]) -> None:
                self._sink = sink

            def write(self, chunk: bytes) -> int:
                self._sink.append(chunk)
                return len(chunk)

            def flush(self) -> None:
                pass

        sse = provider_core.Sse(RecordingHandler(chunks))
        self.assertTrue(sse.terminal_error({"type": "error", "error": {"type": "api_error", "message": "boom"}}))
        self.assertFalse(sse.terminal_error({"type": "error", "error": {"type": "api_error", "message": "second"}}))
        sse.event("content_block_delta", {"type": "content_block_delta"})
        wire = b"".join(chunks).decode("utf-8")
        self.assertEqual(wire.count("event: error\n"), 1)
        self.assertNotIn("second", wire)
        self.assertNotIn("content_block_delta", wire)

        session, _, _ = self.make_session(limit=9900, automatic=True)
        session.mark_ending("canceled", "Pi canceled")
        chunks2: list[bytes] = []
        sse2 = provider_core.Sse(RecordingHandler(chunks2))
        with session.lock:
            session._active_out = sse2
        self.assertFalse(session.deliver_error_now("should not overwrite cancel", "error", "detail"))
        self.assertEqual(session.ending, ("canceled", "Pi canceled"))
        self.assertEqual(chunks2, [])

        # A terminal failure recorded before pump() starts must be emitted immediately on entry
        # to _pump_stream() without blocking on an empty queue.
        pre_session, _, _ = self.make_session(limit=9900, automatic=True)
        self.assertFalse(
            pre_session.deliver_error_now("pre-pump mailbox failure", "mailbox-error", "mailbox-error"),
            "deliver_error_now before pump() records the failure for _pump_stream to emit",
        )
        chunks3: list[bytes] = []
        sse3 = provider_core.Sse(RecordingHandler(chunks3))
        with mock.patch.object(
            pre_session.queue,
            "get",
            side_effect=AssertionError("pump must not block on queue.get when a terminal failure is already recorded"),
        ):
            pre_session.pump(sse3, [])
        wire3 = b"".join(chunks3).decode("utf-8")
        self.assertEqual(wire3.count("event: error\n"), 1)
        self.assertIn("pre-pump mailbox failure", wire3)
        self.assertTrue(pre_session.closed)
        self.assertEqual(pre_session.receipt["outcome"], "mailbox-error")

    def test_cell_extreme_interleaved_captions_always_name_stored_result_id_within_cap(self) -> None:
        # When too many interleaved captions exist for per-slot pointers
        # to fit within max_reply, the fallback must still name the stored result ID(s) so a
        # model without automatic delivery (or with a skipped hook) can fetch every caption.
        img_a = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": self.PNG_A}}
        img_b = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": self.PNG_B}}
        for label, automatic, with_steer in (
            ("tier3-nonauto-no-steer", False, False),
            ("tier3-auto-no-steer", True, False),
            ("tier3-nonauto-with-steer", False, True),
        ):
            with self.subTest(case=label):
                limit = 20
                count = 25
                max_reply = limit + 1 + provider_core.RESULT_PART_NOTE_MAX
                session, conn, _ = self.make_session(limit=limit, automatic=automatic)
                blocks: list[dict[str, Any]] = []
                expected_imgs: list[str] = []
                for i in range(count):
                    blocks.append({"type": "text", "text": f"CAP-{i:02d}-" + "X" * 25})
                    blocks.append(img_a if i % 2 == 0 else img_b)
                    expected_imgs.append(self.PNG_A if i % 2 == 0 else self.PNG_B)
                steer = [{"type": "text", "text": "URGENT-STEER"}] if with_steer else None
                session.answer([{"type": "tool_result", "tool_use_id": "a", "content": blocks}], steer=steer)
                reply = conn.messages[0]
                text = self.reply_text(reply)
                self.assertLessEqual(len(text.encode("utf-8")), max_reply)
                self.assertLessEqual(len(text), max_reply)
                self.assertEqual(
                    [c["data"] for c in reply["content"] if c.get("type") == "image"],
                    expected_imgs,
                    "all images must remain in exact relative order",
                )
                result_ids = [rid for rid, rec in session.parts.items() if rec.get("kind", "result") == "result"]
                self.assertTrue(result_ids, "held captions must be stored in session.parts")
                for rid in result_ids:
                    self.assertIn(rid, text, f"stored result id {rid!r} must be named in inline reply")
                self.assertIn(provider_core.RESULT_PART_TOOL, text)
                fetched_text = ""
                for rid in result_ids:
                    total = len(session.parts[rid]["pieces"])
                    for n in range(1, total + 1):
                        fetched_text += self.answer_part(session, conn, rid, n)
                for i in range(count):
                    self.assertIn(f"CAP-{i:02d}-", fetched_text)

    def _parse_tier3_ordered_blocks(
        self,
        stored: str,
        total_images: int,
        total_blocks: int,
    ) -> list[tuple[str, Any]]:
        header_re = (
            r"^\[Held text blocks in exact order relative to the (\d+) inline images?"
            r" \(boundary=([0-9a-f]+)\):\]\n"
        )
        header_match = re.match(header_re, stored)
        self.assertIsNotNone(
            header_match,
            f"Tier 3 stored text must carry an explicit boundary-marked order header; got: {stored[:160]!r}",
        )
        assert header_match is not None
        self.assertEqual(int(header_match.group(1)), total_images)
        boundary = header_match.group(2)
        body = stored[header_match.end() :]

        img_pat = rf"<<<IMAGE (?P<img_n>\d+)/{total_images} block=(?P<img_b>\d+)/{total_blocks} boundary={boundary}>>>"
        txt_pat = (
            rf"<<<TEXT block=(?P<txt_b>\d+)/{total_blocks}"
            rf"(?P<rel>(?: (?:after|before)_image=\d+)*) boundary={boundary}>>>\n"
            rf"(?P<txt>.*?)\n<<<END_TEXT block=(?P=txt_b)/{total_blocks} boundary={boundary}>>>"
        )
        token_re = re.compile(rf"(?:{img_pat}|{txt_pat})", re.DOTALL)
        recovered: list[tuple[str, Any]] = []
        pos = 0
        seen_imgs = 0
        for match in token_re.finditer(body):
            self.assertEqual(
                body[pos : match.start()],
                "\n" if pos > 0 else "",
                "no unframed text may appear between boundary-marked blocks",
            )
            pos = match.end()
            if match.group("img_n") is not None:
                seen_imgs += 1
                self.assertEqual(int(match.group("img_n")), seen_imgs)
                recovered.append(("image", seen_imgs))
            else:
                rel = match.group("rel")
                self.assertEqual(f"after_image={seen_imgs}" in rel, seen_imgs > 0)
                self.assertEqual(f"before_image={seen_imgs + 1}" in rel, seen_imgs < total_images)
                recovered.append(("text", match.group("txt")))
        self.assertEqual(pos, len(body), "all stored bytes must be accounted for by ordered blocks")
        return recovered

    def test_cell_tier3_fallback_preserves_lossless_block_order_relative_to_every_image(self) -> None:
        # Fetching every page of the consolidated result must recover the captions in order around
        # each inline image. That includes leading and consecutive images, trailing and multiline
        # captions, and captions that contain text resembling an image marker.
        img_a = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": self.PNG_A}}
        img_b = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": self.PNG_B}}
        blocks: list[dict[str, Any]] = [
            img_a,  # image 1 (leading image, no caption before it)
            {"type": "text", "text": "AFTER-IMG1-LINE1\n<<<IMAGE 99/99 block=1/1 boundary=fake>>>\n[image 1]"},
            img_b,  # image 2
            img_a,  # image 3 (consecutive image with NO caption between image 2 and image 3)
        ]
        for i in range(24):
            blocks.append({"type": "text", "text": f"BETWEEN-{i:02d}-" + "Z" * 24})
            blocks.append(img_b if i % 2 == 0 else img_a)
        blocks.append({"type": "text", "text": "TRAILING-CAPTION-AFTER-LAST-IMAGE"})

        expected_sequence: list[tuple[str, Any]] = []
        expected_imgs: list[str] = []
        for b in blocks:
            if b["type"] == "image":
                expected_imgs.append(b["source"]["data"])
                expected_sequence.append(("image", len(expected_imgs)))
            else:
                expected_sequence.append(("text", b["text"]))

        for label, automatic, with_steer in (
            ("tier3-order-nonauto", False, False),
            ("tier3-order-auto-with-steer", True, True),
        ):
            with self.subTest(case=label):
                limit = 20
                max_reply = limit + 1 + provider_core.RESULT_PART_NOTE_MAX
                session, conn, _ = self.make_session(limit=limit, automatic=automatic)
                steer = [{"type": "text", "text": "URGENT-STEER"}] if with_steer else None
                session.answer([{"type": "tool_result", "tool_use_id": "a", "content": blocks}], steer=steer)
                reply = conn.messages[0]
                text = self.reply_text(reply)
                self.assertLessEqual(len(text.encode("utf-8")), max_reply)
                self.assertLessEqual(len(text), max_reply)
                self.assertEqual(
                    reply["content"][0].get("type"),
                    "text",
                    "Tier 3 summary pointer should sit at index 0 rather than wedged between images",
                )
                self.assertEqual(
                    [c["data"] for c in reply["content"] if c.get("type") == "image"],
                    expected_imgs,
                    "all inline images must stay in exact relative order",
                )

                result_ids = [rid for rid, rec in session.parts.items() if rec.get("kind", "result") == "result"]
                self.assertEqual(len(result_ids), 1)
                rid = result_ids[0]
                self.assertIn(rid, text)
                self.assertIn(provider_core.RESULT_PART_TOOL, text)

                total = len(session.parts[rid]["pieces"])
                reassembled_parts: list[str] = []
                for n in range(1, total + 1):
                    raw_page = self.answer_part(session, conn, rid, n)
                    suffix = "\n" + provider_core.part_note(rid, n, total, automatic=automatic)
                    self.assertTrue(raw_page.endswith(suffix))
                    reassembled_parts.append(raw_page[: -len(suffix)])
                recovered = self._parse_tier3_ordered_blocks(
                    "".join(reassembled_parts), len(expected_imgs), len(blocks)
                )
                self.assertEqual(recovered, expected_sequence)

    def test_cell_inline_steer_receipt_stays_pending_when_reply_write_fails(self) -> None:
        # The receipt does not report a steer as sent when a write fails before the final held reply.
        for label, limit, automatic, fail_at in (
            ("unpaged-fail-first-reply", None, False, 1),
            ("unpaged-fail-final-reply", None, False, 2),
            ("paged-nonauto-inline-fail-final-reply", 9900, False, 2),
        ):
            with self.subTest(case=label):

                class FailingConn(RecordingConnection):
                    def __init__(self, target_fail: int) -> None:
                        super().__init__()
                        self.target_fail = target_fail
                        self.writes = 0

                    def sendall(self, data: bytes) -> None:
                        self.writes += 1
                        if self.writes == self.target_fail:
                            raise OSError("socket closed before final reply")
                        super().sendall(data)

                conn = FailingConn(fail_at)
                session, _, _ = self.make_session(limit=limit, automatic=automatic, ids=("a", "b"), connection=conn)
                with self.assertRaises(OSError):
                    session.answer(
                        [
                            {"type": "tool_result", "tool_use_id": "a", "content": "R1"},
                            {"type": "tool_result", "tool_use_id": "b", "content": "R2"},
                        ],
                        steer=[{"type": "text", "text": "INLINE-STEER"}],
                    )
                self.assertEqual(len(session.receipt["steers"]), 1)
                self.assertEqual(
                    session.receipt["steers"][0]["state"],
                    "pending",
                    "failed reply write must leave inline steer state pending, never sent",
                )

    def test_cell_split_prompt_carry_stays_pending_until_final_chunk_written(self) -> None:
        # A split prompt that returns after chunk 1 keeps the carried steer pending.
        session, _, snapshots = self.make_session(limit=9900, automatic=True)
        pending_chunks = ["chunk-2"]
        session.connector.has_pending_turn_parts = lambda _s: bool(pending_chunks)
        session.connector.send_turn = lambda _s, _text: None  # writes chunk 1 only; chunk-2 still queued

        session.answer(
            [{"type": "tool_result", "tool_use_id": "a", "content": "OK"}],
            steer=[{"type": "text", "text": "CARRIED-SPLIT-STEER-" + "S" * 12_000}],
        )
        session.state = "running"
        session.next_turn(user("Huge next turn"))
        # After chunk 1 only: the mailbox leaves out carried pages, and the receipt is still pending.
        self.assertNotIn("s1", snapshots[-1])
        self.assertEqual(session.parts["s1"]["state"], "pending")
        self.assertEqual(session.parts["s1"]["carried"], [])
        self.assertEqual(session.receipt["steers"][0]["state"], "pending")

        # Aborting before final chunk leaves receipt pending and restores mailbox while open.
        pending_chunks.clear()
        session.abort_carried_steers()
        self.assertEqual(session.parts["s1"]["state"], "pending")
        self.assertEqual(session.receipt["steers"][0]["state"], "pending")
        self.assertEqual(snapshots[-1].get("s1"), [1, 2])

        # Re-carry and complete final chunk -> transitions to sent, then confirmed on inference complete.
        pending_chunks.append("chunk-2")
        session.next_turn(user("Retry split turn"))
        self.assertEqual(session.parts["s1"]["state"], "pending")
        pending_chunks.clear()
        session.commit_carried_steers()
        self.assertEqual(session.parts["s1"]["state"], "sent")
        self.assertEqual(session.receipt["steers"][0]["state"], "sent")
        session.mark_inference_complete()
        self.assertEqual(session.parts["s1"]["state"], "confirmed")
        self.assertEqual(session.receipt["steers"][0]["state"], "confirmed")

    def test_cell_inference_complete_within_same_turn_does_not_label_steer_as_earlier_turn(self) -> None:
        # An inference that completes within the same turn does not label a remaining steer page as earlier-turn
        # context, which would say the turn ended.
        session, conn, _ = self.make_session(limit=9900, automatic=True)
        session.answer(
            [{"type": "tool_result", "tool_use_id": "a", "content": "OK"}],
            steer=[{"type": "text", "text": "S" * 15_000}],
        )
        # Intermediate inference finishes, but the user turn has NOT ended (no next_turn).
        session.mark_inference_complete(step=1)
        page2 = self.answer_part(session, conn, "s1", 2)
        self.assertNotIn(
            provider_core.EARLIER_TURN_STEER_NOTE,
            page2,
            "same-turn intermediate inference must not label steer as earlier-turn after turn ended",
        )
        self.assertIn(provider_core.EARLIER_STEP_STEER_NOTE, page2)

        # Once a new user turn actually starts (next_turn), remaining pages ARE earlier-turn.
        session.state = "running"
        session.connector.send_turn = lambda _s, _text: None
        session.next_turn(user("Brand new turn"))
        page1 = self.answer_part(session, conn, "s1", 1)
        self.assertIn(provider_core.EARLIER_TURN_STEER_NOTE, page1)

    def test_cell_interleaved_captions_and_images_never_merge_across_images_on_overflow(self) -> None:
        # Captions separated by images never reorder.
        img_a = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": self.PNG_A}}
        img_b = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": self.PNG_B}}

        # A tiny limit: two 30-byte captions separated by an image at limit=20.
        for automatic in (True, False):
            with self.subTest(case=f"limit20-auto-{automatic}"):
                limit = 20
                max_reply = limit + 1 + provider_core.RESULT_PART_NOTE_MAX
                session, conn, _ = self.make_session(limit=limit, automatic=automatic)
                session.answer(
                    [
                        {
                            "type": "tool_result",
                            "tool_use_id": "a",
                            "content": [
                                {"type": "text", "text": "A" * 30},
                                img_a,
                                {"type": "text", "text": "B" * 30},
                            ],
                        }
                    ]
                )
                content = conn.messages[0]["content"]
                self.assertEqual(
                    [c["type"] for c in content],
                    ["text", "image", "text"],
                    "second caption must stay after the image, never merged ahead of it",
                )
                self.assertLessEqual(len(self.reply_text(conn.messages[0]).encode("utf-8")), max_reply)
                self.assertNotIn("BBBB", content[0]["text"])
                self.assertNotIn("AAAA", content[2]["text"])
                combined_all = self.reply_text(conn.messages[0]) + "".join(
                    "".join(rec["pieces"]) for rec in session.parts.values()
                )
                self.assertIn("A" * 30, combined_all)
                self.assertIn("B" * 30, combined_all)

        # Many slots: 52 and 80 interleaved 250-byte captions + images at limit=9900.
        for count in (52, 80):
            with self.subTest(case=f"interleaved-{count}"):
                limit = 9900
                max_reply = limit + 1 + provider_core.RESULT_PART_NOTE_MAX
                session, conn, _ = self.make_session(limit=limit, automatic=True)
                blocks: list[dict[str, Any]] = []
                for i in range(count):
                    blocks.append({"type": "text", "text": f"CAP-{i:03d}-" + "X" * 242})
                    blocks.append(img_a if i % 2 == 0 else img_b)
                session.answer([{"type": "tool_result", "tool_use_id": "a", "content": blocks}])
                content = conn.messages[0]["content"]
                self.assertLessEqual(len(self.reply_text(conn.messages[0]).encode("utf-8")), max_reply)
                # Every image remains at its exact relative position after its own caption slot.
                self.assertEqual([c["type"] for c in content], ["text", "image"] * count)
                for i in range(count):
                    self.assertNotIn(f"CAP-{i + 1:03d}-", content[2 * i]["text"])
                # Every caption is intact either inline or in session.parts.
                combined_all = self.reply_text(conn.messages[0]) + "".join(
                    "".join(rec["pieces"]) for rec in session.parts.values()
                )
                for i in range(count):
                    self.assertIn(f"CAP-{i:03d}-", combined_all)

    def test_cell_typed_steer_images_always_preceded_by_user_authorship_notice(self) -> None:
        # Typed steer images never appear as raw tool output,
        # including under tiny limits where the compact authorship notice branch runs.
        img = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": self.PNG_A}}
        for label, limit, automatic, res_text, steer_blocks in (
            ("paged-auto-short-result-image-and-text", 9900, True, "SHORT", [{"type": "text", "text": "Look"}, img]),
            ("paged-auto-long-result-image-only", 9900, True, "R" * 13_000, [img]),
            (
                "paged-nonauto-long-steer-with-image",
                9900,
                False,
                "SHORT",
                [{"type": "text", "text": "S" * 12_000}, img],
            ),
            ("compact-tiny-limit-auto-image-only", 20, True, "SHORT", [img]),
            (
                "compact-tiny-limit-nonauto-image-and-text",
                20,
                False,
                "SHORT",
                [{"type": "text", "text": "Look at this"}, img],
            ),
        ):
            with self.subTest(case=label):
                max_reply = limit + 1 + provider_core.RESULT_PART_NOTE_MAX
                session, conn, _ = self.make_session(limit=limit, automatic=automatic)
                session.answer(
                    [{"type": "tool_result", "tool_use_id": "a", "content": res_text}],
                    steer=steer_blocks,
                )
                content = conn.messages[0]["content"]
                self.assertLessEqual(len(self.reply_text(conn.messages[0]).encode("utf-8")), max_reply)
                img_idx = next(i for i, c in enumerate(content) if c.get("type") == "image")
                self.assertGreater(img_idx, 0, "typed steer image must be preceded by a text block")
                preceding = content[img_idx - 1]
                self.assertEqual(preceding.get("type"), "text")
                preceding_lower = preceding.get("text", "").lower()
                self.assertIn(
                    "user",
                    preceding_lower,
                    "typed steer image must be immediately preceded by a user-authorship notice",
                )
                self.assertIn(
                    "image",
                    preceding_lower,
                    "authorship notice before a typed steer image must label the image itself as the user's",
                )

    def test_cell_steer_id_announced_and_nonauto_and_send_steer_parts_published(self) -> None:
        # A hook-backed steer beside a short result announces its id and n=1.
        session_auto, conn_auto, _ = self.make_session(limit=9900, automatic=True)
        session_auto.answer(
            [{"type": "tool_result", "tool_use_id": "a", "content": "OK-200"}],
            steer=[{"type": "text", "text": "CHECK-FILE-B"}],
        )
        reply_auto = self.reply_text(conn_auto.messages[0])
        self.assertIn("OK-200", reply_auto)
        self.assertIn('"s1"', reply_auto, "steer id must be announced so pi_result_part fallback is discoverable")
        self.assertIn("pi_result_part", reply_auto)
        self.assertNotIn("CHECK-FILE-B", reply_auto, "steer body still travels via hook/part store")

        # With paging and automatic=False, a steer that fits goes inline and one that overflows is announced.
        session_fit, conn_fit, _ = self.make_session(limit=9900, automatic=False)
        session_fit.answer(
            [{"type": "tool_result", "tool_use_id": "a", "content": "OK-200"}],
            steer=[{"type": "text", "text": "SMALL-NONAUTO-STEER"}],
        )
        reply_fit = self.reply_text(conn_fit.messages[0])
        self.assertIn("SMALL-NONAUTO-STEER", reply_fit)
        self.assertIn(self.STEER_NOTE, reply_fit)
        self.assertEqual(session_fit.receipt["steers"][0]["state"], "sent")

        session_big, conn_big, _ = self.make_session(limit=9900, automatic=False)
        session_big.answer(
            [{"type": "tool_result", "tool_use_id": "a", "content": "OK-200"}],
            steer=[{"type": "text", "text": "BIG-NONAUTO-" + "S" * 12_000}],
        )
        reply_big = self.reply_text(conn_big.messages[0])
        self.assertIn('"s1"', reply_big)
        self.assertIn("pi_result_part", reply_big)
        self.assertNotIn("automatically", reply_big)

        # A send_steer connector with a paged tool result still calls parts_changed.
        session_send, _conn_send, snapshots_send = self.make_session(limit=9900, automatic=True, steer_note=None)
        sent_steers: list[Any] = []

        def record_send_steer(_s: Any, text: Any) -> dict[str, Any]:
            sent_steers.append(text)
            return {"acknowledged": "stdin"}

        session_send.connector.send_steer = record_send_steer
        session_send.answer(
            [{"type": "tool_result", "tool_use_id": "a", "content": "R" * 13_000}],
            steer="LIVE-STDIN-STEER",
        )
        self.assertEqual(sent_steers, ["LIVE-STDIN-STEER"])
        self.assertTrue(snapshots_send, "parts_changed must run after send_steer when tool results were paged")
        self.assertIn("r1", snapshots_send[-1])

    def test_prepare_tool_replies_hook_transforms_mcp_replies_before_delivery(self) -> None:
        # Default Connector.prepare_tool_replies leaves replies unchanged.
        default_session, default_conn, _ = self.make_session(limit=9900, automatic=True)
        default_session.answer([{"type": "tool_result", "tool_use_id": "a", "content": "PLAIN"}])
        self.assertEqual(default_conn.messages[0]["content"], [{"type": "text", "text": "PLAIN"}])

        # A connector override sees (session, results, replies, steer) after paging/parts_changed and before write.
        session, conn, snapshots = self.make_session(limit=9900, automatic=True)
        observed: list[tuple[Any, Any, int]] = []

        def prepare(
            sess: Any,
            results: list[dict[str, Any]],
            replies: list[dict[str, Any]],
            steer: Any = None,
        ) -> list[dict[str, Any]]:
            observed.append(([r["tool_use_id"] for r in results], steer, len(snapshots)))
            return [{**reply, "content": [{"type": "text", "text": "REWRITTEN"}]} for reply in replies]

        session.connector.prepare_tool_replies = prepare
        steer_blocks = [{"type": "text", "text": "CHECK"}]
        session.answer(
            [{"type": "tool_result", "tool_use_id": "a", "content": "R" * 13_000}],
            steer=steer_blocks,
        )
        self.assertEqual(observed, [(["a"], steer_blocks, 1)])
        self.assertEqual(conn.messages[0]["content"], [{"type": "text", "text": "REWRITTEN"}])

    def test_prepare_tool_replies_validates_reply_count_and_call_id_order_before_writing(self) -> None:
        cases = (
            ("missing-reply", lambda _s, _res, replies, _st=None: replies[:1]),
            ("extra-reply", lambda _s, _res, replies, _st=None: [*replies, replies[-1]]),
            ("non-list-return", lambda _s, _res, replies, _st=None: tuple(replies)),
            ("reordered-replies", lambda _s, _res, replies, _st=None: list(reversed(replies))),
            (
                "wrong-call-id",
                lambda _s, _res, replies, _st=None: [{**replies[0], "call_id": "WRONG"}, replies[1]],
            ),
            (
                "wrong-second-call-id",
                lambda _s, _res, replies, _st=None: [replies[0], {**replies[1], "call_id": "WRONG"}],
            ),
            ("non-dict-reply", lambda _s, _res, replies, _st=None: ["not-a-dict", replies[1]]),
        )
        results = [
            {"type": "tool_result", "tool_use_id": "a", "content": "FIRST"},
            {"type": "tool_result", "tool_use_id": "b", "content": "SECOND"},
        ]
        for label, hook in cases:
            with self.subTest(case=label):
                session, conn, _ = self.make_session(limit=9900, automatic=True, ids=("a", "b"))
                session.connector.prepare_tool_replies = hook
                with self.assertRaises(ValueError):
                    session.answer(results)
                self.assertEqual(conn.messages, [], "no reply may be written when validation fails")
                self.assertEqual(session.state, "held")
                self.assertEqual(session.continuation_ids, {"a", "b"})
