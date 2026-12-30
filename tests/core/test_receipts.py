"""Receipts on disk hold no credential: every string in a receipt, in any field at any depth, passes through one
scrubber inside the receipt writer. The credential shapes below are built at run time, so the repository's secret
scanner sees none of them in the source."""

from __future__ import annotations

import io
import json
import os
import random
import re
import subprocess  # nosec B404
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "endpoint" / "core"))

import provider_core  # noqa: E402

from tests.core.credential_shapes import (  # noqa: E402
    ENV,
    ENV_VALUE,
    MARK,
    PLANTED,
    leak_corpus,
    planted_samples,
    positions,
    shapes,
    survivors,
    tail_cases,
)
from tests.core.temp_folders import scratch_folder, temp_folder  # noqa: E402


class ReceiptScrubTest(unittest.TestCase):
    def write_and_read(self, receipt: dict[str, Any]) -> str:
        with scratch_folder("receipts-") as folder:
            writer = types.SimpleNamespace(state_dir=folder)
            failed = provider_core.Provider.write_receipt(writer, receipt, quiet=True)  # type: ignore[arg-type]
            self.assertIsNone(failed)
            return (folder / "receipts" / f"{receipt['session_id']}.json").read_text(encoding="utf-8")

    def setUp(self) -> None:
        patcher = mock.patch.dict(os.environ, ENV)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_no_credential_shape_survives_in_any_string_field_of_a_written_receipt(self) -> None:
        for name, (text, mark) in shapes().items():
            for position in positions(text):
                with self.subTest(shape=name, position=position):
                    receipt = {
                        "session_id": "s-test",
                        "error": position,
                        "outcome": "error",
                        "tools_missing": {"reason": position, "stderr": position},
                        "stderr_denial": position,
                        "native_stderr": position,
                        "results": [{"text": position, "parts": [position]}],
                        "cleanup_errors": [position],
                    }
                    on_disk = self.write_and_read(receipt)
                    self.assertNotIn(mark, on_disk)
                    self.assertEqual(json.loads(on_disk)["session_id"], "s-test")

    def test_the_value_of_a_credential_environment_variable_never_reaches_a_receipt(self) -> None:
        with mock.patch.dict(os.environ, ENV):
            on_disk = self.write_and_read({"session_id": "s-env", "error": f"failed with {ENV_VALUE} in it"})
        self.assertNotIn(ENV_VALUE, on_disk)

    def test_a_credential_across_the_500_character_cut_of_the_stderr_tail_leaves_no_part(self) -> None:
        for name, (text, mark) in shapes().items():
            with self.subTest(shape=name):
                for offset in (5, len(text) // 2, len(text) - 3):
                    raw = "x" * 2000 + text + "y" * (500 - offset)
                    tail = provider_core.redact_stderr(raw) or ""
                    on_disk = self.write_and_read({"session_id": "s-cut", "native_stderr": tail})
                    self.assertNotIn(mark, on_disk, f"{name} at {offset}")

    def test_digests_identifiers_and_plain_words_are_left_as_they_are(self) -> None:
        receipt = {
            "session_id": "csp-0123456789abcdef",
            "sha256": "a" * 64,
            "requested_model": "claude-haiku-4-5-20251001",
            "state_dir": "/private/tmp/bridges-work/20261111T114225-19105/tmp/bc-o15zh9qz/state",
            "error": "max_tokens: 4096 and input_tokens=10 reached",
        }
        self.assertEqual(json.loads(self.write_and_read(receipt)), receipt)


class EndpointStateFolderTest(unittest.TestCase):
    """An endpoint run with --state-dir keeps every file it reads or writes there, never under HOME."""

    def test_the_active_state_folder_is_the_one_serve_was_given_and_the_catalog_follows_it(self) -> None:
        folder = str(temp_folder(self, "state-folder-"))
        home, given = Path(folder) / "home", Path(folder) / "given"
        environment = {"HOME": str(home)}
        with mock.patch.dict(os.environ, environment, clear=False):
            for name in (f"{provider_core.ENV_PREFIX}_STATE_DIR", "XDG_STATE_HOME", provider_core.CATALOG_DIR_ENV):
                os.environ.pop(name, None)
            with mock.patch.dict(provider_core.ACTIVE, {"state_dir": given}):
                self.assertEqual(provider_core.state_dir(), given)
                provider_core.write_catalog(str(provider_core.CONFIG["provider"]), {"models": [{"id": "m"}]})
        self.assertTrue((given / "catalog").is_dir())
        self.assertFalse(home.exists(), "nothing under HOME")


def capture_json(value: dict[str, Any]) -> str:
    """What Handler._json, the writer of every JSON reply (errors and /status), puts on the wire for `value`."""
    written: list[bytes] = []
    handler = types.SimpleNamespace(
        send_response=lambda *_: None,
        send_header=lambda *_: None,
        end_headers=lambda: None,
        wfile=types.SimpleNamespace(write=written.append),
    )
    provider_core.Handler._json(handler, 200, value)  # type: ignore[arg-type]
    return b"".join(written).decode()


def capture_event(name: str, data: dict[str, Any]) -> str:
    """What Sse.event, the writer of every streamed event, puts on the wire."""
    events: list[bytes] = []
    sse = provider_core.Sse(
        types.SimpleNamespace(
            send_response=lambda *_: None,
            send_header=lambda *_: None,
            end_headers=lambda: None,
            wfile=types.SimpleNamespace(write=events.append, flush=lambda: None),
        )
    )
    sse.event(name, data)
    return b"".join(events).decode()


def capture_stream(write: Any, *args: Any) -> str:
    """What a command writer (log, command_line, command_record) writes to standard error and standard output."""
    with mock.patch.object(sys, "stderr", io.StringIO()) as err, mock.patch.object(sys, "stdout", io.StringIO()) as out:
        write(*args)
    return err.getvalue() + out.getvalue()


class FailureFieldsTest(unittest.TestCase):
    """A connector's failure facts (such as the limit a refusal hit) reach the streamed error beside its type and
    message, which they never replace, and the receipt; like every output, scrubbed."""

    def setUp(self) -> None:
        patcher = mock.patch.dict(os.environ, ENV)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_fields_ride_on_the_error_and_in_the_receipt(self) -> None:
        from tests.core.support import Endpoint, user  # noqa: PLC0415

        text, mark = next(iter(shapes().values()))
        fields = {
            "limit": "five_hour",
            "resetAt": "2026-11-11T22:00:00Z",
            "extraUsage": "refused",
            "extraUsageReason": "out_of_credits",
            "type": "not-the-type",
            "message": "not-the-message",
            "note": f"quoted {text}",
        }
        given = {"message": "refused at a limit (quota exceeded)", "fields": fields}
        with Endpoint(env=ENV) as endpoint:
            failed = endpoint.messages([user("CMD:FAILFIELDS " + json.dumps(given))], headers={"x-pi-extension": "1"})
            receipts = endpoint.wait_for(endpoint.receipts)
        error = failed.data("error")[0]["error"]
        self.assertEqual((error["type"], error["message"]), ("api_error", "refused at a limit (quota exceeded)"))
        self.assertEqual(
            {k: error[k] for k in ("limit", "resetAt", "extraUsage", "extraUsageReason")},
            {k: fields[k] for k in ("limit", "resetAt", "extraUsage", "extraUsageReason")},
        )
        self.assertNotIn(mark, json.dumps(failed.events))
        recorded = receipts[-1]["failure_fields"]
        self.assertEqual(recorded["extraUsageReason"], "out_of_credits")
        self.assertNotIn(mark, json.dumps(receipts))


class EveryOutputPathTest(unittest.TestCase):
    """The one table of credential shapes (tests/core/credential_shapes.py), each embedded in longer text, through
    every way text leaves the endpoint: an error reply over HTTP, a streamed error event, a status reply, the log
    file, a command's standard error and standard output, and the receipt file with its standard-error tail."""

    def setUp(self) -> None:
        patcher = mock.patch.dict(os.environ, ENV)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_every_shape_is_removed_on_every_path_of_a_running_endpoint(self) -> None:
        from tests.core.support import Endpoint, user  # noqa: PLC0415

        with Endpoint(env=ENV) as endpoint:
            for name, (text, mark) in shapes().items():
                with self.subTest(shape=name):
                    message = f"The CLI failed: {text} and stopped. " + "padding " * 60
                    # An error reply over HTTP: a connector's refusal quoting the request.
                    refused = endpoint.messages([user("hi")], model="refuse:" + message)
                    self.assertEqual(refused.status, 400)
                    self.assertNotIn(mark, json.dumps(refused.body), "error reply over HTTP")
                    # A streamed error event: the CLI ends the turn with this error.
                    failed = endpoint.messages(
                        [user("CMD:FAILWITH " + json.dumps(message))], headers={"x-pi-extension": "1"}
                    )
                    self.assertTrue(failed.data("error"), "the failure arrives as a streamed error event")
                    self.assertNotIn(mark, json.dumps(failed.events), "streamed error event")
                    # The CLI's standard error, kept for the receipt.
                    endpoint.messages(
                        [user("CMD:STDERR " + json.dumps(f"warning: {text}\n"))], headers={"x-pi-extension": "1"}
                    )
            receipts = endpoint.wait_for(lambda: len(endpoint.receipts()) >= 2 * len(shapes()) and endpoint.receipts())
            status = json.dumps(endpoint.status())
            log = (endpoint.root / "endpoint.log").read_text(encoding="utf-8")
        tails = [r.get("native_stderr") for r in receipts if r.get("native_stderr")]
        self.assertGreaterEqual(len(tails), len(shapes()), "every standard-error line reached a receipt")
        errors = [r.get("error") for r in receipts if r.get("error")]
        self.assertTrue(errors)
        on_disk = json.dumps(receipts)
        for name, (_text, mark) in shapes().items():
            self.assertNotIn(mark, log, f"log file: {name}")
            self.assertNotIn(mark, status, f"status reply: {name}")
            self.assertNotIn(mark, on_disk, f"receipt file: {name}")

    def test_every_shape_is_removed_by_each_writer(self) -> None:
        for name, (text, mark) in shapes().items():
            for position in positions(text):
                with self.subTest(shape=name, position=position):
                    error = {"type": "error", "error": {"type": "api_error", "message": position}}
                    self.assertNotIn(mark, capture_json(error), "error reply")
                    self.assertNotIn(mark, capture_event("error", error), "streamed error event")
                    status = {"package": "p", "sessions": [{"id": "s1", "model": position, "note": position}]}
                    self.assertNotIn(mark, capture_json(status), "status reply")
                    self.assertNotIn(mark, capture_stream(provider_core.log, position), "log")
                    self.assertNotIn(mark, capture_stream(provider_core.command_line, position), "command stderr")
                    record = {"status": "unavailable", "reason": position, "rows": [{"note": position}]}
                    self.assertNotIn(mark, capture_stream(provider_core.command_record, record), "command stdout")


def odd_folder_names() -> list[str]:
    """Folder names a user may have that the scrubber would change in free text: e-mail-shaped and key-shaped."""
    return ["alice@example.com", "sk" + "-ant-" + "Q1w2E3r4T5", "Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8Qr9St0Uv1Wx2"]


class IdentityFieldsTest(unittest.TestCase):
    """The fields the extension compares on /status pass exactly as the endpoint has them; free text is scrubbed."""

    def test_identity_fields_pass_unaltered_and_every_other_string_is_scrubbed(self) -> None:
        odd = "/home/" + "/".join(odd_folder_names())
        text, mark = shapes()["anthropic key"]
        identity = {
            "schema": "x.status.v1",
            "package": "pkg",
            "version": "1.0.0",
            "protocol": 1,
            "pid": 4242,
            "instance": "e" * 32,
            "state_dir": odd + "/state",
            "sandbox_usage_dir": odd + "/usage.d",
            "root": odd + "/package",
            "code": "d" * 64,
        }
        self.assertEqual(set(identity), set(provider_core.IDENTITY_FIELDS))
        sent = json.loads(capture_json({**identity, "sessions": [{"model": text, "note": odd}], "note": text}))
        self.assertEqual({key: sent[key] for key in identity}, identity)
        self.assertNotIn(mark, json.dumps(sent))
        self.assertNotIn("alice@example.com", json.dumps(sent["sessions"]))

    def test_a_state_folder_with_odd_folder_names_is_reported_exactly_on_status(self) -> None:
        from tests.core.support import Endpoint  # noqa: PLC0415

        with Endpoint(state="/".join([*odd_folder_names(), "state"])) as endpoint:
            status = endpoint.status()
            self.assertEqual(status["state_dir"], os.path.realpath(endpoint.state))
            self.assertEqual(status["root"], os.path.realpath(ROOT))


class BoundTest(unittest.TestCase):
    """Credentials come out before any cut: a credential straddling a bound leaves no part on either side."""

    def setUp(self) -> None:
        patcher = mock.patch.dict(os.environ, ENV)
        patcher.start()
        self.addCleanup(patcher.stop)

    def offsets(self, text: str) -> tuple[int, ...]:
        return (1, 5, len(text) // 2, len(text) - 3, len(text) - 1)

    def test_a_credential_across_a_bound_from_the_start_leaves_no_part(self) -> None:
        for name, (text, mark) in shapes().items():
            for limit in (40, 300, 500):
                for offset in self.offsets(text):
                    with self.subTest(shape=name, limit=limit, offset=offset):
                        raw = "x" * (limit - offset) + text + " and more after it"
                        self.assertNotIn(mark, provider_core.bound_text(raw, limit))
                        self.assertNotIn(mark, provider_core.bound_text(raw, limit, one_line=True))

    def test_a_credential_across_a_bound_from_the_end_leaves_no_part(self) -> None:
        for name, (text, mark) in shapes().items():
            for limit in (provider_core.NATIVE_STDERR_CHARS, 300):
                for offset in self.offsets(text):
                    with self.subTest(shape=name, limit=limit, offset=offset):
                        raw = "before it " + text + "y" * (limit - offset)
                        self.assertNotIn(mark, provider_core.bound_text(raw, limit, end=True))
                        self.assertNotIn(mark, provider_core.redact_stderr("x" * 2000 + raw) or "")

    def test_standard_error_kept_in_memory_is_scrubbed_before_it_is_cut(self) -> None:
        """A CLI's standard error is kept in a Tail (keep_stderr, the connectors' readers): only scrubbed lines are
        ever cut, so no credential loses its context to a cut."""
        keep = provider_core.NATIVE_STDERR_KEEP_BYTES
        for name, (text, mark) in shapes().items():
            line = f"warning: {text} at startup\n"
            for offset in (1, 9, len(line) // 2, len(line) - 2):
                with self.subTest(shape=name, offset=offset):
                    raw = "earlier line\n" * 2000 + line[:offset] + line[offset:] + "z" * (keep - (len(line) - offset))
                    session = types.SimpleNamespace(lock=threading.Lock(), extra={})
                    for at in range(0, len(raw), 997):
                        provider_core.keep_stderr(session, raw[at : at + 997].encode())  # type: ignore[arg-type]
                    kept = session.extra[provider_core.NATIVE_STDERR_KEY]
                    self.assertLessEqual(len(kept), keep)
                    self.assertNotIn(mark, kept)
        for text, limit, end in (("one\ntwo\nthree", 20, "one\ntwo\nthree"), ("one\ntwo\nthree", 9, "three")):
            tail = provider_core.Tail(limit)
            tail.add(text)
            self.assertEqual(tail.text, end)
        dropped = provider_core.Tail(4)
        dropped.add("one long line")
        self.assertEqual(dropped.text, "")

    def test_standard_error_arriving_in_chunks_keeps_exactly_the_tail_the_shared_table_gives(self) -> None:
        """tests/core/tail_cases.json: what the tail keeps from each chunk sequence, and that no credential's end is
        kept without its context."""
        for row in tail_cases():
            with self.subTest(case=row["name"]):
                session = types.SimpleNamespace(lock=threading.Lock(), extra={})
                with mock.patch.object(provider_core, "NATIVE_STDERR_KEEP_BYTES", row["cap"]):
                    for chunk in row["chunks"]:
                        provider_core.keep_stderr(session, chunk.encode())  # type: ignore[arg-type]
                kept = session.extra[provider_core.NATIVE_STDERR_KEY]
                self.assertEqual(kept, row["kept"])
                for text in row["neverKept"]:
                    self.assertNotIn(text, kept)
                self.assertNotIn(MARK, provider_core.redact_stderr(kept) or "")
                tail = provider_core.Tail(row["cap"])
                for chunk in row["chunks"]:
                    tail.add(chunk)
                self.assertEqual((tail.text, tail.dropping, tail.sealed), (row["kept"], row["dropping"], row["sealed"]))

    def test_the_endpoint_cuts_a_cancel_reason_and_a_usage_failure_after_scrubbing(self) -> None:
        source = (ROOT / "endpoint" / "core" / "provider_core.py").read_text(encoding="utf-8")
        self.assertIn('bound_text(reason or "canceled", CANCEL_REASON_CHARS)', source)
        for name, (text, mark) in shapes().items():
            with self.subTest(shape=name):
                failing = types.SimpleNamespace(
                    provider_id="p",
                    usage=mock.Mock(side_effect=provider_core.ProviderError(503, "api_error", "x" * 290 + text)),
                )
                written = capture_stream(provider_core.print_usage, [failing])
                self.assertNotIn(mark, written)
                self.assertIn('"status": "unavailable"', written)

    def test_no_code_under_endpoint_cuts_text_by_slicing_a_message(self) -> None:
        """Every cut of text that leaves the endpoint goes through bound_text (or a Tail for raw text kept in
        memory): no `[:N]` or `[-N:]` slice with a fixed bound, except one marked "not a text cut" (a list, a digest,
        the bridge's own constant text)."""
        bound = r"(?:\d+|[A-Z][A-Z0-9_.]*)"
        pattern = re.compile(rf"[\w)\]]\s*\[\s*(?::\s*{bound}|-\s*{bound}\s*:)\s*\]")
        offenders = []
        for path in sorted((ROOT / "endpoint").rglob("*.py")):
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                code = line.split("#", 1)[0]
                if pattern.search(code) and "# not a text cut" not in line:
                    offenders.append(f"{path.relative_to(ROOT)}:{number}: {line.strip()}")
        self.assertEqual(offenders, [])


def repeated(unit: str) -> Any:
    return lambda size: (unit * (size // len(unit) + 1))[:size]


# Adversarial texts for LinearTimeTest, each a function of its length: repeated keywords, repeated prefixes of each
# shape, long runs without a delimiter, and nested quotes.
ADVERSARIAL: dict[str, Any] = {
    **{f"repeated keyword {word}": repeated(word) for word in provider_core._CREDENTIAL_WORD.pattern.split("|")},
    "repeated keyword in capitals": repeated("TOKEN"),
    "repeated bearer": repeated("bearer"),
    "repeated bearer and a space": repeated("Bearer "),
    "repeated basic and a tab": repeated("basic\t"),
    "bearer before a long run of spaces": lambda size: "Bearer" + " " * (size - 7) + ",",
    "repeated bearer and an open quote": repeated('Bearer "'),
    "repeated anthropic key prefix": repeated("sk-"),
    "repeated google key prefix": repeated("AIza"),
    "repeated google token prefix": repeated("ya29."),
    "repeated jwt prefix": repeated("eyJ"),
    "repeated jwt segments": repeated("eyJa."),
    "repeated url scheme": repeated("a://"),
    "repeated url user information without @": repeated("a://b:"),
    "a url user information run without @": lambda size: "a://" + "b" * (size - 4),
    "repeated e-mail start": repeated("x@"),
    "repeated domain without a top-level name": repeated("a@b."),
    "a domain run without a top-level name": lambda size: "a@" + "b." * (size // 2 - 2) + "b1",
    "repeated operating system command start": repeated("\x1b]"),
    "repeated control sequence start": repeated("\x1b["),
    "repeated quoted name": repeated('"token"'),
    "repeated name and delimiter": repeated("token="),
    "repeated name, delimiter and open quote": repeated('token="'),
    "repeated name, delimiter and single quote": repeated("token:'"),
    "repeated name, delimiter and angle bracket": repeated("key=<"),
    "repeated name and spaces": repeated("token    "),
    "repeated name, delimiter and space": repeated("token: "),
    "repeated name, delimiter and quoted name": repeated('token: "key": '),
    "a name before a long run of spaces": lambda size: "token" + " " * (size - 5),
    "repeated spaces and a delimiter": repeated("    ="),
    "repeated delimiters": repeated(":="),
    "repeated token count": repeated("max_tokens: 1 "),
    "repeated escaped quote": repeated('\\"'),
    "nested quotes": repeated("\"'"),
    "nested quotes after a name": repeated("token=\"'"),
    "nested escaped quotes after a name": repeated('token=\\"\'\\"'),
    "a long run of letters": repeated("a"),
    "a long run of key-like characters": repeated("aB3"),
    "a long run of name characters": repeated("a-"),
    "a long run of dots": repeated("a."),
    "a long run of colons": repeated("ab:"),
    "a long run of spaces": repeated(" "),
    "a name before a long run of whitespace and a delimiter": lambda size: (
        "password" + " \t" * ((size - 10) // 2) + "=x"
    ),
    "repeated long whitespace before a delimiter": repeated("password" + " " * 200 + "="),
    "repeated long names before a delimiter": repeated("key" + "a" * 600 + "="),
    "a name longer than the read-back bound before each delimiter": repeated("a" * 2000 + "=v "),
    "repeated control sequences inside a name": repeated("pass\x1b[0mword="),
}


class LinearTimeTest(unittest.TestCase):
    """Every scrubbing rule, and the whole scrubber, costs time that grows linearly with the text's length, on texts
    built to make a backtracking pattern slow. The test compares growth, never a wall-clock limit: the time at 64k
    characters divided by the time at 16k is 4 when linear and 16 when quadratic, and must stay under FACTOR. Each time
    is the best of ROUNDS runs of enough calls to take a few milliseconds, in process time. The sizes are measured in
    the same rounds, one after the other, so a machine that becomes busy partway, or moves the test to a slower core,
    slows the samples of every size alike and leaves each size a sample from before. Other work can still slow the
    samples of one size more than the others, so a ratio at or above FACTOR is measured again, up to ATTEMPTS times in
    all; a rule that really grows faster than linearly reaches FACTOR every time."""

    SIZES = (16000, 32000, 64000)
    FACTOR = 8.0
    ROUNDS = 3
    ATTEMPTS = 3
    # The process's own CPU time; a test of the measurement replaces it.
    clock = staticmethod(time.process_time)

    def rules(self) -> list[tuple[str, Any]]:
        return [
            *provider_core._SCRUB_RULES,
            ("open credential finder", provider_core.open_credential_at),
            ("control characters", provider_core.strip_control),
            ("the whole scrubber", provider_core.scrub_text),
        ]

    def cost(self, rule: Any, text: str, calls: int) -> float:
        begun = self.clock()
        for _ in range(calls):
            rule(text)
        return self.clock() - begun

    def best(self, rule: Any, texts: tuple[str, ...], calls: int) -> list[float]:
        """The best time of each text over ROUNDS rounds, each round running every text once, in turn."""
        best = [float("inf")] * len(texts)
        for _ in range(self.ROUNDS):
            for at, text in enumerate(texts):
                best[at] = min(best[at], self.cost(rule, text, calls))
        return best

    def ratios(self, rule: Any, make: Any) -> tuple[float, float]:
        """t(32k)/t(16k) and t(64k)/t(16k). When the first already shows quadratic growth (at least FACTOR / 2, where
        linear is 2), the 64k text is not run and the second is reported as twice the first."""
        small, middle, large = (make(size) for size in self.SIZES)
        calls = 1
        while self.cost(rule, small, calls) < 0.002 and calls < 4096:
            calls *= 2
        base, middle_time = self.best(rule, (small, middle), calls)
        middle_ratio = middle_time / base
        if middle_ratio >= self.FACTOR / 2:
            return middle_ratio, 2 * middle_ratio
        base, large_time = self.best(rule, (small, large), calls)
        return middle_ratio, large_time / base

    def grows_linearly(self, rule: Any, make: Any) -> None:
        """Fail unless t(64k)/t(16k) stays under FACTOR in one of ATTEMPTS measurements."""
        seen = []
        for _ in range(self.ATTEMPTS):
            middle, large = self.ratios(rule, make)
            seen.append(f"t(32k)/t(16k) {middle:.1f}, t(64k)/t(16k) {large:.1f}")
            if large < self.FACTOR:
                return
        self.fail("; ".join(seen))

    def test_each_rule_and_the_whole_scrubber_grow_linearly_on_adversarial_text(self) -> None:
        for rule_name, rule in self.rules():
            for text_name, make in ADVERSARIAL.items():
                with self.subTest(rule=rule_name, text=text_name):
                    self.grows_linearly(rule, make)

    def test_a_rule_that_grows_quadratically_fails_every_attempt(self) -> None:
        """Measuring again never lets faster-than-linear growth pass: on a clock of its own, each call of this rule
        costs the square of its text's length."""
        spent = [0.0]

        def rule(text: str) -> None:
            spent[0] += len(text) ** 2 / 128_000_000_000

        self.clock = lambda: spent[0]
        with self.assertRaises(AssertionError) as failed:
            self.grows_linearly(rule, lambda size: "x" * size)
        ratios = [float(each) for each in re.findall(r"t\(64k\)/t\(16k\) ([0-9.]+)", str(failed.exception))]
        self.assertEqual(len(ratios), self.ATTEMPTS)
        self.assertTrue(all(ratio >= self.FACTOR for ratio in ratios), ratios)

    def test_a_machine_that_becomes_busy_partway_leaves_a_linear_rule_linear(self) -> None:
        """A linear rule on a clock of its own: each call costs its text's length. After the first 20 calls, every call
        costs three times as much, as when other work slows the machine or moves the test to a slower core."""
        spent = [0.0]
        made = [0]

        def rule(text: str) -> None:
            made[0] += 1
            spent[0] += len(text) * (1 if made[0] <= 20 else 3) / 32_000_000

        self.clock = lambda: spent[0]
        middle, large = self.ratios(rule, lambda size: "x" * size)
        self.assertLess(middle, 3.0)
        self.assertLess(large, 6.0)

    def test_the_inputs_have_the_lengths_the_ratios_assume(self) -> None:
        for name, make in ADVERSARIAL.items():
            with self.subTest(text=name):
                self.assertEqual([len(make(size)) for size in self.SIZES], list(self.SIZES))


def feed_tail(text: str, limit: int = 4096, size: int = 61) -> str:
    """`text` through a Tail of `limit` in chunks of `size` characters; what the tail keeps."""
    tail = provider_core.Tail(limit)
    for at in range(0, len(text), size):
        tail.add(text[at : at + size])
    return tail.text


# Adversarial standard error for the tail: long lines it drops while control sequences arrive cut by chunk ends.
TAIL_ADVERSARIAL: dict[str, Any] = {
    "control sequences inside names on a dropped line": repeated("pass\x1b[0mword "),
    "repeated operating system command start": repeated("\x1b]0;"),
    "commands inside control sequences": repeated("\x1b[\x1b]a\x07"),
    "repeated escape characters": repeated("\x1b"),
    "an unfinished control sequence": lambda size: "\x1b[" + "1" * (size - 2),
    "operating system commands across line breaks": repeated("\x1b]0;t\n"),
    "names and padding before each delimiter, colored": repeated("pass\x1b[0mword" + " " * 40 + "\x1b[1m=\n"),
}


class TailLinearTimeTest(LinearTimeTest):
    """The standard-error tail's work grows linearly too, on input that cuts control sequences at chunk ends."""

    def test_each_rule_and_the_whole_scrubber_grow_linearly_on_adversarial_text(self) -> None:
        for text_name, make in TAIL_ADVERSARIAL.items():
            with self.subTest(text=text_name):
                self.grows_linearly(feed_tail, make)

    def test_the_inputs_have_the_lengths_the_ratios_assume(self) -> None:
        for name, make in TAIL_ADVERSARIAL.items():
            with self.subTest(text=name):
                self.assertEqual([len(make(size)) for size in self.SIZES], list(self.SIZES))


# Control sequences a terminal program writes: a color, and a window title ended by BEL and by ESC backslash.
TAIL_SEQUENCES = ("\x1b[0m", "\x1b]0;title\x07", "\x1b]0;title\x1b\\")


def control_sequence_sweep(limit: int, wide: bool) -> list[tuple[str, list[str]]]:
    """(case, chunks) for a long line the tail drops, ending in a credential name, its padding and its delimiter with
    a control sequence at each position inside them, then the value's first line and, on the next line, MARK. The
    line's first chunk ends at the drop boundary, at every offset across that region. `wide` also puts the next chunk
    boundary just after it and at the region's end, for every sequence and two paddings; otherwise the next chunk
    starts at the drop boundary, for the color and the title ended by BEL after the longer padding (a quicker sweep
    for a large tail)."""
    cases = []
    sequences = TAIL_SEQUENCES if wide else TAIL_SEQUENCES[:2]
    for sequence, padding in ((s, p) for s in sequences for p in ((3, 25) if wide else (25,))):
        region = "password" + " " * padding + '="'
        for at in range(len(region) + 1):
            name = region[:at] + sequence + region[at:]
            line = "x" * limit + " " + name + "first\n"
            start = limit + 1
            for drop in range(len(name) + 1):
                cuts = sorted({drop, min(drop + 1, len(name)), len(name)}) if wide else [drop]
                for cut in cuts:
                    chunks = [line[: start + drop], line[start + drop : start + cut], line[start + cut :]]
                    case = f"{sequence!r} at {at} of {region!r}, drop at {drop}, chunk end at {cut}"
                    cases.append((case, [*chunks, f'second-{MARK}"\n']))
    return cases


class TailControlSequenceTest(unittest.TestCase):
    """A control sequence that a chunk's end cuts inside a credential's name, padding or delimiter, on a line the tail
    drops, never hides the credential: the secret on the following line never reaches the scrubbed tail."""

    def test_the_secret_after_a_cut_control_sequence_never_survives(self) -> None:
        count = 0
        for limit, wide in ((64, True), (8192, False)):
            for case, chunks in control_sequence_sweep(limit, wide):
                tail = provider_core.Tail(limit)
                for chunk in chunks:
                    tail.add(chunk)
                count += 1
                if MARK in (provider_core.redact_stderr(tail.text) or ""):
                    self.fail(f"limit {limit}, {case}: {tail.text[-120:]!r}")
        self.assertGreater(count, 10000)

    def test_a_split_before_the_first_cut_sequence_normalizes_as_the_whole(self) -> None:
        # Random short texts over the characters control sequences are made of, with random short continuations.
        alphabet = ["\x1b", "[", "]", "\x07", "\\", "0", "m", ";", "a", " ", "\n"]
        rng = random.Random(20261111)  # noqa: S311  # nosec B311: test data from a fixed seed, not a secret
        for _ in range(20000):
            text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 10)))
            more = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 6)))
            at = provider_core.unsettled_at(text)
            whole = provider_core.normalized(text + more)[0]
            parts = provider_core.normalized(text[:at])[0] + provider_core.normalized(text[at:] + more)[0]
            self.assertEqual(whole, parts, f"{text!r} + {more!r}, split at {at}")


def quoted_value_rows() -> list[tuple[str, str, str]]:
    """(case, text, the scrubbed text) for credential values in quotes that span lines, lose their closing quote or
    hold an escaped quote. QUOTED_VALUE_CHARS is the furthest a closing quote may be."""
    mark, bound = MARK, getattr(provider_core, "QUOTED_VALUE_CHARS", 4096)  # 4096 on a scrubber without it
    return [
        ("two lines in double quotes", f'password="first-line\nsecond-{mark}" after', "password=[redacted] after"),
        ("two lines in single quotes", f"password='first-line\nsecond-{mark}' after", "password=[redacted] after"),
        ("two lines in angle brackets", f"password=<first-line\nsecond-{mark}> after", "password=[redacted] after"),
        (
            "two lines in escaped quotes",
            f'\\"password\\": \\"first-line\nsecond-{mark}\\" after',
            '\\"password\\": [redacted] after',
        ),
        ("three lines in double quotes", f'token="a\nb\nc-{mark}" after', "token=[redacted] after"),
        ("a bearer value on two lines", f'Bearer "first-line\nsecond-{mark}" after', "Bearer [redacted] after"),
        ("a basic value on two lines", f"Basic 'first\nsecond-{mark}' after", "Basic [redacted] after"),
        (
            "an unterminated quote runs to the end",
            f'password="first-line\nsecond-{mark}\nthird line',
            "password=[redacted]",
        ),
        ("an escaped double quote inside", f'password="first\\"still-{mark}" after', "password=[redacted] after"),
        ("an escaped single quote inside", f"password='it\\'s-{mark}' after", "password=[redacted] after"),
        ("a closing quote at the bound", 'password="' + "a" * bound + '" after', "password=[redacted] after"),
        ("a closing quote past the bound", 'password="' + "a" * bound + mark + '" after', "password=[redacted]"),
        ("a token count stays", "max_tokens: 4096 and input_tokens=10", "max_tokens: 4096 and input_tokens=10"),
        (
            "a quoted value that is the next assignment's name",
            f'keyboard: "token": "{mark}" after',
            "keyboard: [redacted]: [redacted] after",
        ),
        (
            "a bare name and delimiter as the value",
            f"tokenizer: client_secret: {mark} after",
            "tokenizer: [redacted] after",
        ),
        (
            "a single-quoted value that is the next assignment's name",
            f"monkey='password'='{mark}' after",
            "monkey=[redacted]=[redacted] after",
        ),
    ]


class QuotedValueTest(unittest.TestCase):
    """A quoted credential value is removed through its closing quote, across line breaks; with no closing quote
    within QUOTED_VALUE_CHARS it is removed to the end of the text."""

    def test_each_quoted_value_is_removed_whole(self) -> None:
        for case, text, scrubbed in quoted_value_rows():
            with self.subTest(case=case):
                self.assertEqual(provider_core.scrub_text(text), scrubbed)
                self.assertNotIn(MARK, provider_core.redact_stderr("before\n" + text) or "")
                self.assertNotIn(MARK, provider_core.bound_text(text, 300, one_line=True))
                self.assertNotIn(MARK, capture_stream(provider_core.log, text))
                self.assertNotIn(MARK, capture_event("error", {"type": "error", "error": {"message": text}}))

    def test_the_reported_case(self) -> None:
        self.assertEqual(provider_core.scrub_text('password="first-line\nsecond-secret"'), "password=[redacted]")


class KnownSecretTest(unittest.TestCase):
    """A known secret value comes out of the text exactly as given, before anything trims, joins or cuts it, and also
    where the text holds it without its own surrounding whitespace."""

    def values(self) -> list[str]:
        return [
            f"{MARK}opaq ",
            f" {MARK}opaq",
            f"{MARK[:4]} {MARK[4:]}opaq",
            f" {MARK[:4]}\t{MARK[4:]}opaq  ",
            f"\n{MARK}opaq\n",
        ]

    def texts(self, value: str) -> list[str]:
        return [
            value,
            f"failed: {value}",
            f"{value} failed",
            f"failed: {value}\n",
            f"  {value.strip()}  ",
            value.strip(),
        ]

    def assert_gone(self, out: str, where: str) -> None:
        self.assertNotIn(MARK[:4], out, where)
        self.assertNotIn(MARK[4:], out, where)

    def test_a_known_secret_with_whitespace_around_or_inside_it_leaves_no_part_on_any_path(self) -> None:
        for value in self.values():
            for text in self.texts(value):
                with self.subTest(value=value, text=text):
                    self.assert_gone(provider_core.scrub_text(text, [value]), "scrub_text")
                    self.assert_gone(provider_core.redact_stderr(text, [value]) or "", "redact_stderr")
                    self.assert_gone(provider_core.bound_text(text, 40, [value], end=True), "bound_text end")
                    self.assert_gone(provider_core.bound_text(text, 40, [value], one_line=True), "bound_text one line")
                    with mock.patch.dict(os.environ, {"SOME_SERVICE_API_TOKEN": value}):
                        self.assert_gone(provider_core.redact_stderr(text) or "", "environment value")
                        self.assert_gone(capture_stream(provider_core.log, text), "log")
                    with mock.patch.object(provider_core, "_SECRET_VALUES", set()):
                        provider_core.register_secrets([value])
                        self.assert_gone(provider_core.redact_stderr(text) or "", "registered value")
                        error = {"type": "error", "error": {"type": "api_error", "message": text}}
                        self.assert_gone(capture_json(error), "error reply")

    def test_the_reported_case_keeps_nothing_of_the_value(self) -> None:
        self.assertEqual(provider_core.redact_stderr("failed: opaquevalue ", ["opaquevalue "]), "failed: [redacted]")


def write_receipt(receipt: dict[str, Any]) -> str:
    with scratch_folder("receipts-") as folder:
        writer = types.SimpleNamespace(state_dir=folder)
        failed = provider_core.Provider.write_receipt(writer, receipt, quiet=True)  # type: ignore[arg-type]
        assert failed is None
        return (folder / "receipts" / f"{receipt['session_id']}.json").read_text(encoding="utf-8")


def every_output_path(text: str, secrets: list[str], chunks: list[str], cap: int) -> dict[str, str]:
    """What each way text leaves the endpoint makes of `text`: an error reply over HTTP (Handler._json), a streamed
    error event (Sse.event), a status reply, the log, a command's standard error and standard output, the receipt
    with its standard-error tail (kept from `chunks` arriving in a tail of `cap`), and the bounding helpers.
    `secrets` are known to the endpoint, as a connector registers them."""
    error = {"type": "error", "error": {"type": "api_error", "message": text}}
    outputs: dict[str, str] = {}
    with mock.patch.object(provider_core, "_SECRET_VALUES", set()):
        provider_core.register_secrets(secrets)
        outputs["error reply over HTTP"] = capture_json(error)
        outputs["streamed error event"] = capture_event("error", error)
        outputs["status reply"] = capture_json({"package": "p", "sessions": [{"id": "s1", "note": text}]})
        outputs["log"] = capture_stream(provider_core.log, text)
        outputs["command standard error"] = capture_stream(provider_core.command_line, text)
        outputs["command standard output"] = capture_stream(
            provider_core.command_record, {"status": "unavailable", "reason": text}
        )
        session = types.SimpleNamespace(lock=threading.Lock(), extra={})
        with (
            mock.patch.object(provider_core, "NATIVE_STDERR_KEEP_BYTES", cap),
        ):
            for chunk in chunks:
                provider_core.keep_stderr(session, chunk.encode())  # type: ignore[arg-type]
        tail = provider_core.redact_stderr(session.extra.get(provider_core.NATIVE_STDERR_KEY) or "") or ""
        outputs["receipt with its standard-error tail"] = write_receipt(
            {
                "session_id": "s-corpus",
                "error": text,
                "native_stderr": tail,
                "whole_tail": provider_core.redact_stderr(text),
            }
        )
    outputs["scrubber"] = provider_core.scrub_text(text, secrets)
    outputs["standard-error tail"] = provider_core.redact_stderr(text, secrets) or ""
    for limit in (40, 300, 500):
        outputs[f"cut to {limit} from the start"] = provider_core.bound_text(text, limit, secrets)
        outputs[f"cut to {limit} from the end"] = provider_core.bound_text(text, limit, secrets, end=True)
        outputs[f"cut to {limit} on one line"] = provider_core.bound_text(text, limit, secrets, one_line=True)
    return outputs


class NeverRegressTest(unittest.TestCase):
    """tests/core/leak_corpus.json: every input any review round found leaking, through every output path."""

    def setUp(self) -> None:
        patcher = mock.patch.dict(os.environ, ENV)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_corpus_holds_every_kind_and_each_shape(self) -> None:
        rows = leak_corpus()
        self.assertEqual({row["kind"] for row in rows}, {"text", "known", "chunks", "identity"})
        names = {row["name"] for row in rows}
        self.assertEqual(len(names), len(rows), "row names are unique")
        self.assertLessEqual({f"shape: {name}" for name in shapes()}, names)

    def test_each_text_row_scrubs_to_its_expected_text_and_leaves_nothing_on_any_path(self) -> None:
        for row in leak_corpus():
            if row["kind"] not in ("text", "known"):
                continue
            with self.subTest(row=row["name"]):
                secrets = row.get("secrets", [])
                self.assertEqual(provider_core.scrub_text(row["input"], secrets), row["expected"])
                lines = row["input"].split("\n")
                for path, out in every_output_path(
                    row["input"], secrets, [line + "\n" for line in lines], 8192
                ).items():
                    for gone in row["gone"]:
                        self.assertNotIn(gone, out, path)

    def test_each_chunk_row_keeps_its_tail_and_leaves_nothing(self) -> None:
        for row in leak_corpus():
            if row["kind"] != "chunks":
                continue
            with self.subTest(row=row["name"]):
                outputs = every_output_path("", [], row["chunks"], row["cap"])
                session = types.SimpleNamespace(lock=threading.Lock(), extra={})
                with (
                    mock.patch.object(provider_core, "NATIVE_STDERR_KEEP_BYTES", row["cap"]),
                ):
                    for chunk in row["chunks"]:
                        provider_core.keep_stderr(session, chunk.encode())  # type: ignore[arg-type]
                self.assertEqual(session.extra[provider_core.NATIVE_STDERR_KEY], row["kept"])
                for gone in row["gone"]:
                    self.assertNotIn(gone, outputs["receipt with its standard-error tail"])

    def test_each_identity_row_passes_exactly_as_an_identity_field_and_is_scrubbed_in_free_text(self) -> None:
        for row in leak_corpus():
            if row["kind"] != "identity":
                continue
            with self.subTest(row=row["name"]):
                sent = json.loads(capture_json({"state_dir": row["input"], "root": row["input"], "note": row["input"]}))
                self.assertEqual((sent["state_dir"], sent["root"]), (row["input"], row["input"]))
                for gone in row["gone"]:
                    self.assertNotIn(gone, sent["note"])


class DifferentialTest(unittest.TestCase):
    """Generated texts, each with a credential planted in one of the shapes (credential_shapes.PLANTED) at a random
    position and split into random chunks, from a fixed seed: no planted secret, nor more than 4 characters of it in
    a row, survives any output path. Every shape must get samples."""

    SAMPLES = 720

    def test_no_planted_secret_survives_any_output_path(self) -> None:
        counts = dict.fromkeys(PLANTED, 0)
        for number, sample in enumerate(planted_samples(self.SAMPLES)):
            counts[sample["shape"]] += 1
            # Small tails cut often.
            cap = (64, 200, 400, provider_core.NATIVE_STDERR_KEEP_BYTES)[number % 4]
            with mock.patch.dict(os.environ, sample["env"]):
                outputs = every_output_path(sample["text"], [], sample["chunks"], cap)
            for path, out in outputs.items():
                left = survivors(sample["secret"], out)
                self.assertEqual(left, [], f"{sample['shape']} on {path}: {sample['text']!r}")
        self.assertEqual([name for name, count in counts.items() if count == 0], [], "shapes with no samples")


# Every function under endpoint/ that writes to standard output, standard error or an HTTP response, and why what it
# writes holds no credential. A write anywhere else fails OneSinkTest.
WRITERS = {
    # The endpoint's sinks: each scrubs what it writes.
    ("provider_core.py", "log"): "scrubs (scrub_text)",
    ("provider_core.py", "command_line"): "scrubs (scrub_text)",
    ("provider_core.py", "command_record"): "scrubs (scrub_receipt)",
    # Paths a program opens, which scrubbing would turn into other paths: endpoint.py setting-paths alone.
    ("provider_core.py", "command_paths"): "paths only, never scrubbed (print_setting_paths)",
    ("provider_core.py", "_json"): "scrubs (scrub_reply)",
    ("provider_core.py", "event"): "scrubs an error event (scrub_event)",
    (
        "provider_core.py",
        "_stream_proxy_response",
    ): "forwards HTTP bytes from a draining local peer's already-scrubbed sinks",
    ("provider_core.py", "_signal_port_fd"): "writes a single readiness byte to the --service supervisor pipe",
    # The tool server the CLI runs: its standard error carries only its own words and an errno's text.
    ("provider_mcp.py", "diagnostic"): "the usage line or an errno's text",
    # Channels that carry the model's input to the CLI, as Pi sent it: never diagnostics.
    ("provider_mcp.py", "send"): "JSON-RPC to the CLI: Pi's tool results",
    ("context_notice.py", "hook"): "the hook's reply to the CLI: Pi's notice text and Pi's tool results",
    # The start supervisor: answers to the start path, and its child's report before it runs the endpoint.
    ("start_supervisor.py", "answer"): "JSON to the start path: a process id or a true flag",
    ("start_supervisor.py", "launch"): "the group marker byte, or the configured Python's path and the error",
    # The question about the Keychain: its standard error carries fixed words, a call's name and macOS's error code.
    ("keychain_question.py", "say"): "the usage line, a call's name and error code, or the framework's load error",
    # Process-table CLI helper: prints OS process rows, matching pids, or one process's fields when /bin/ps is denied.
    ("process_table.py", "main"): "process ids, states, or timestamps for setup and test helpers",
}


class UsageSignInTest(unittest.TestCase):
    """A usage reading that failed marks a sign-in failure only when the connector said so, so setup can tell it from
    a usage command that failed for another reason."""

    def test_only_an_authentication_error_marks_the_sign_in_as_failed(self) -> None:
        for error, marked in (
            (provider_core.ProviderError(401, "authentication_error", "not signed in"), True),
            (provider_core.ProviderError(503, "api_error", "the usage command exited 2"), False),
            (provider_core.ProviderError(424, "api_error", "the CLI printed malformed JSON"), False),
        ):
            connector = types.SimpleNamespace(provider_id="fake-sub", usage=mock.Mock(side_effect=error))
            with self.subTest(error=str(error)):
                record = provider_core.collect_usage_record(connector)  # type: ignore[arg-type]
                self.assertEqual(record["status"], "unavailable")
                self.assertEqual(record.get("signIn") == "failed", marked, record)


class OneSinkTest(unittest.TestCase):
    def test_only_the_listed_writers_write_to_standard_output_standard_error_or_a_response(self) -> None:
        offenders = []
        for path in sorted((ROOT / "endpoint").rglob("*.py")):
            current = ""
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                found = re.match(r"\s*def (\w+)\(", line)
                if found:
                    current = found.group(1)
                writes = re.search(r"wfile\.write|sys\.stderr\.write|sys\.stdout\.write|\bprint\(|os\.write\(", line)
                if writes and (path.name, current) not in WRITERS:
                    offenders.append(f"{path.relative_to(ROOT)}:{number} in {current or 'module level'}")
        self.assertEqual(offenders, [])

    def test_each_endpoint_sink_scrubs_what_it_writes(self) -> None:
        source = (ROOT / "endpoint" / "core" / "provider_core.py").read_text(encoding="utf-8")
        for name in ("def log(", "def _json(", "def command_line(", "def command_record("):
            body = source[source.index(name) :]
            body = body[: body.index("\n    def ", 10) if "\n    def " in body[10:200] else 600]
            self.assertRegex(body, r"scrub_(text|receipt|reply)\(", name)
        event = source[source.index("    def event(") :][:900]
        self.assertIn("scrub_event(", event)
        reply = source[source.index("def scrub_reply(") :][:600]
        self.assertIn("scrub_receipt(item)", reply)

    def test_the_tool_servers_standard_error_holds_only_its_own_words(self) -> None:
        """provider_mcp.py's standard error, which the CLI keeps: the usage line, or the errno's text when the socket
        cannot be reached; never the socket path, an argument or the environment."""
        folder = temp_folder(self, "mcp-")
        tools = folder / "tools.json"
        tools.write_text("[]")
        server = ROOT / "endpoint" / "core" / "provider_mcp.py"
        for name, (text, mark) in shapes().items():
            with self.subTest(shape=name):
                socket_path = str(folder / text.replace("/", "_")[:60] / "endpoint.sock")
                done = subprocess.run(  # nosec B603
                    [sys.executable, "-B", str(server), str(tools), socket_path, "--label", text],
                    input="",
                    capture_output=True,
                    text=True,
                    env={**os.environ, **ENV},
                    timeout=30,
                    check=False,
                )
                self.assertRegex(done.stderr, r"\Aprovider_mcp: endpoint socket: [A-Za-z ,.']+\n\Z")
                self.assertNotIn(mark, done.stderr + done.stdout)
        usage = subprocess.run(  # nosec B603
            [sys.executable, "-B", str(server)], capture_output=True, text=True, timeout=30, check=False
        )
        self.assertEqual(usage.returncode, 2)
        self.assertRegex(usage.stderr, r"\Aprovider_mcp: usage: provider_mcp\.py TOOLS\.json SOCKET [^\n]*\n\Z")


class OneWriterTest(unittest.TestCase):
    def test_only_the_receipt_writer_writes_receipt_files_and_it_scrubs_what_it_writes(self) -> None:
        """No code under endpoint/ names the receipts folder except Provider.write_receipt, and that method serializes
        only the scrubbed receipt."""
        hits = []
        for path in (ROOT / "endpoint").rglob("*.py"):
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if re.search(r"""["']receipts["']""", line):
                    hits.append(f"{path.relative_to(ROOT)}:{number}")
        self.assertEqual(len(hits), 1, hits)
        source = (ROOT / "endpoint" / "core" / "provider_core.py").read_text(encoding="utf-8")
        method = source[source.index("    def write_receipt(") :]
        method = method[: method.index("\n    def ", 10)]
        self.assertIn("scrub_receipt(receipt)", method)
        self.assertNotRegex(method, r"json\.dump\(receipt\b")


if __name__ == "__main__":
    unittest.main()
