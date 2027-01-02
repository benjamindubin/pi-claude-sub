"""The Claude connector's model list, usage rows, effort and environment, without starting Claude Code."""

from __future__ import annotations

import base64
import contextlib
import fcntl
import io
import json
import os
import queue
import subprocess
import sys
import threading
import time
import types
import unittest
from collections.abc import Callable
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any, ClassVar
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "endpoint"), str(ROOT / "endpoint" / "core")]

import claude_connector  # noqa: E402
import provider_core  # noqa: E402
from provider_core import ProviderError  # noqa: E402
from usage_files import account_id  # noqa: E402

from tests.core.support import ENV_PREFIX, TOOLS, process_state  # noqa: E402
from tests.core.temp_folders import temp_folder  # noqa: E402
from tests.core.test_setup import SetupFixture, script  # noqa: E402

INIT_MODELS = [
    {"value": "opus", "resolvedModel": "claude-opus-5-5", "supportedEffortLevels": ["low", "medium", "high", "max"]},
    {"value": "claude-fable-5-1[1m]", "resolvedModel": None, "supportedEffortLevels": ["low", "high"]},
    {"value": "sonnet", "resolvedModel": "claude-sonnet-5-5"},
    {"value": "default", "resolvedModel": "claude-opus-5-5"},
    {"value": "unknown-alias"},
]


class ModelListTest(unittest.TestCase):
    def test_models_come_from_the_init_list_once_each_with_their_effort_levels(self) -> None:
        models = claude_connector.models_from_init(INIT_MODELS)
        self.assertEqual([m["id"] for m in models], ["claude-opus-5-5", "claude-fable-5-1", "claude-sonnet-5-5"])
        opus = models[0]
        self.assertEqual(opus["name"], "Claude Opus 5.5")
        self.assertEqual(
            opus["thinkingLevelMap"],
            {
                "off": None,
                "minimal": None,
                "low": "low",
                "medium": "medium",
                "high": "high",
                "xhigh": None,
                "max": "max",
            },
        )
        # A model without a reported level list gets low, medium and high.
        self.assertEqual(models[2]["thinkingLevelMap"]["high"], "high")
        self.assertIsNone(models[2]["thinkingLevelMap"]["max"])

    def test_an_alias_claude_code_has_not_resolved_is_not_offered(self) -> None:
        ids = [m["id"] for m in claude_connector.models_from_init(INIT_MODELS)]
        self.assertNotIn("unknown-alias", ids)
        self.assertEqual(claude_connector.models_from_init("not a list"), [])

    def test_the_seed_list_is_used_before_claude_code_is_asked(self) -> None:
        connector = claude_connector.ClaudeConnector()
        seed = connector.seed_models()
        self.assertEqual([m["id"] for m in seed], ["fable", "opus", "sonnet", "haiku"])
        self.assertEqual(
            [m["name"] for m in seed],
            [
                "Claude Fable (latest)",
                "Claude Opus (latest)",
                "Claude Sonnet (latest)",
                "Claude Haiku (latest)",
            ],
        )
        self.assertFalse(hasattr(claude_connector, "SEED_MODELS"))
        for alias in ("fable", "opus", "sonnet", "haiku"):
            resolved = connector.resolve_model({"model": alias})
            self.assertEqual(resolved["selector"], alias)
            identity = claude_connector.expected_identity(alias, None)
            self.assertTrue(connector.identity_matches(f"claude-{alias}-6-1", identity), alias)
            self.assertTrue(connector.identity_matches(f"claude-{alias}-6-1-20261201", identity), alias)
            self.assertFalse(connector.identity_matches("claude-other-6-1", identity), alias)


class ProgramOnPathTest(unittest.TestCase):
    """Which node and which claude are used. PATH can hold a relative or an empty entry, which names the folder that Pi
    is opened in, and that folder must not choose a program."""

    def program(self, prefix: str, name: str) -> Path:
        program = temp_folder(self, prefix) / name
        program.write_text("#!/bin/sh\n")
        program.chmod(0o755)
        return program

    def opened(self, name: str) -> None:
        """Work in a folder that holds a program of this name, also in node_modules/.bin."""
        planted = self.program("opened-", name)
        (planted.parent / "node_modules/.bin").mkdir(parents=True)
        os.link(planted, planted.parent / "node_modules/.bin" / name)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(planted.parent)

    def test_the_node_on_path_comes_before_the_fixed_places(self) -> None:
        # Setup checks the version of the Node on PATH. An older one can be left in a fixed place.
        chosen, left = self.program("path-", "node"), self.program("fixed-", "node")
        self.opened("node")
        with mock.patch.object(claude_connector, "NODE_CANDIDATES", (str(left),)):
            for path in (f"{chosen.parent}", f"./node_modules/.bin:{chosen.parent}", f":{chosen.parent}:"):
                with self.subTest(path=path), mock.patch.dict(os.environ, {"PATH": path}):
                    self.assertEqual(claude_connector.node_executable(), chosen)
            for path in (str(temp_folder(self, "none-")), "./node_modules/.bin", ".", ":", ""):
                with self.subTest(path=path), mock.patch.dict(os.environ, {"PATH": path}):
                    self.assertEqual(claude_connector.node_executable(), left, "as in a job with a minimal PATH")

    def test_the_claude_of_the_opened_folder_is_passed_over(self) -> None:
        chosen = self.program("path-", "claude")
        self.opened("claude")
        with mock.patch.object(Path, "home", return_value=temp_folder(self, "home-")):
            for path in (f"./node_modules/.bin:{chosen.parent}", f":{chosen.parent}:"):
                with self.subTest(path=path), mock.patch.dict(os.environ, {"PATH": path}):
                    os.environ.pop(claude_connector.CLAUDE_ENV, None)
                    self.assertEqual(claude_connector.find_claude(), chosen)
            with mock.patch.dict(os.environ, {"PATH": "./node_modules/.bin:"}):
                os.environ.pop(claude_connector.CLAUDE_ENV, None)
                self.assertRaisesRegex(ProviderError, "was not found", claude_connector.find_claude)


class UsageIdentityTest(unittest.TestCase):
    def test_claude_names_the_member_before_the_organization_without_using_the_email(self) -> None:
        home = temp_folder(self, "claude-account-")
        path = home / ".claude.json"
        member = "00000000-0000-4000-8000-000000000001"
        org = "00000000-0000-4000-8000-000000000002"
        path.write_text(
            json.dumps(
                {
                    "oauthAccount": {
                        "accountUuid": member,
                        "organizationUuid": org,
                        "emailAddress": "example@example.invalid",
                    }
                }
            )
        )
        connector = claude_connector.ClaudeConnector()
        with (
            mock.patch.object(provider_core, "account_home", return_value=home),
            mock.patch.object(
                connector, "probe", return_value={"rate_limits_available": True, "account": {"subscription": "Example"}}
            ),
            mock.patch.object(connector, "models", return_value={}),
            mock.patch.object(claude_connector, "extra_usage_now", return_value=None),
        ):
            reading = connector.usage()
            self.assertEqual(reading["plan"], "Example")
            self.assertEqual(reading["accountIdentity"], {"namespace": "anthropic", "identifiers": (member, org)})
            path.write_text(
                json.dumps({"oauthAccount": {"organizationUuid": org, "emailAddress": "example@example.invalid"}})
            )
            self.assertNotIn("accountIdentity", connector.usage())

    def test_subscription_proof_uses_the_usage_tag_only_after_a_fresh_stable_sign_in(self) -> None:
        home = temp_folder(self, "claude-proof-")
        path = home / ".claude.json"
        member = "00000000-0000-4000-8000-000000000001"
        org = "00000000-0000-4000-8000-000000000002"
        signed_in = {"oauthAccount": {"accountUuid": member, "organizationUuid": org}}
        path.write_text(json.dumps(signed_in))
        connector = claude_connector.ClaudeConnector()
        answer = {"rate_limits_available": True}

        def switch_account(_what: str) -> dict[str, Any]:
            path.write_text(json.dumps({"oauthAccount": {"accountUuid": org}}))
            return answer

        with (
            mock.patch.object(provider_core, "account_home", return_value=home),
            mock.patch.object(connector, "probe", return_value=answer) as probe,
        ):
            self.assertEqual(connector.subscription_account(), account_id("anthropic", (member, org)))
            probe.assert_called_once_with("usage")
            probe.side_effect = switch_account
            self.assertIsNone(connector.subscription_account())
            path.write_text(json.dumps(signed_in))
            probe.side_effect = None
            probe.return_value = {"rate_limits_available": False}
            self.assertIsNone(connector.subscription_account())
            path.unlink()
            probe.reset_mock()
            self.assertIsNone(connector.subscription_account())
            probe.assert_not_called()
            path.write_text(json.dumps(signed_in))
            connector.fixture_mode = True
            self.assertIsNone(connector.subscription_account())
            probe.assert_not_called()


class ProbeSignInTest(unittest.TestCase):
    """A worker error classed as "auth", or a "billing" refusal for a missing sign-in (token_source "none", no API key
    or subscription), is an authentication error so usage marks signIn="failed" and setup can check the login Keychain.
    Other billing refusals (API key, env token, third-party API) and SDK errors remain api_error."""

    def test_only_auth_and_missing_sign_in_errors_from_the_worker_are_authentication_errors(self) -> None:
        not_signed_in = (
            "Claude Code is not signed in: run `claude` in a terminal and use /login, then send again. "
            "The bridge sent no message."
        )
        api_key_refusal = (
            "Claude Code would use an API key (ANTHROPIC_API_KEY), not the subscription sign-in. "
            "The bridge sent no message."
        )

        def acct(
            subscription: str | None,
            api_provider: str,
            api_key_source: str | None,
            token_source: str | None,
        ) -> dict[str, Any]:
            return {
                "subscription": subscription,
                "api_provider": api_provider,
                "api_key_source": api_key_source,
                "token_source": token_source,  # nosec B105
            }

        cases = (
            ("auth", None, "Not logged in", "authentication_error", 401),
            ("sdk", None, "Not logged in", "api_error", 503),
            ("billing", acct(None, "firstParty", None, "none"), not_signed_in, "authentication_error", 401),
            ("billing", acct(None, "firstParty", "ANTHROPIC_API_KEY", "none"), api_key_refusal, "api_error", 503),
            (
                "billing",
                acct("Max", "bedrock", None, None),
                "Claude Code would use the bedrock API, not the Claude subscription. The bridge sent no message.",
                "api_error",
                503,
            ),
        )
        for error_class, account, reason, kind, status in cases:
            events: list[dict[str, Any]] = []
            if account is not None:
                events.append({"type": "worker", "event": "account", **account})
            events.append({"type": "worker", "event": "error", "class": error_class, "reason": reason})
            stream = [json.dumps(e).encode() + b"\n" for e in events]
            proc = types.SimpleNamespace(stdin=io.BytesIO(), stdout=iter(stream))
            with self.subTest(error_class=error_class), self.assertRaises(provider_core.ProviderError) as caught:
                claude_connector.read_probe(proc, {}, "usage", ())  # type: ignore[arg-type]
            self.assertEqual((caught.exception.kind, caught.exception.status), (kind, status))

    def test_usage_record_marks_sign_in_failed_for_missing_sign_in_and_omits_it_for_api_key_refusal(self) -> None:
        connector = claude_connector.ClaudeConnector()
        not_signed_in = (
            "Claude Code is not signed in: run `claude` in a terminal and use /login, then send again. "
            "The bridge sent no message."
        )
        api_key_refusal = (
            "Claude Code would use an API key (ANTHROPIC_API_KEY), not the subscription sign-in. "
            "The bridge sent no message."
        )

        def acct(api_key_source: str | None) -> dict[str, Any]:
            return {
                "subscription": None,
                "api_provider": "firstParty",
                "api_key_source": api_key_source,
                "token_source": "none",  # nosec B105
            }

        for account, reason, marked in (
            (acct(None), not_signed_in, True),
            (acct("ANTHROPIC_API_KEY"), api_key_refusal, False),
        ):
            events = [
                {"type": "worker", "event": "account", **account},
                {"type": "worker", "event": "error", "class": "billing", "reason": reason},
            ]
            proc = types.SimpleNamespace(
                stdin=io.BytesIO(), stdout=iter([json.dumps(e).encode() + b"\n" for e in events])
            )

            def run_probe(what: str, p: Any = proc) -> dict[str, Any]:
                return claude_connector.read_probe(p, {}, what, ())

            with self.subTest(marked=marked), mock.patch.object(connector, "probe", side_effect=run_probe):
                record = provider_core.collect_usage_record(connector)
            self.assertEqual(record.get("status"), "unavailable", record)
            if marked:
                self.assertEqual(record.get("signIn"), "failed", record)
            else:
                self.assertNotIn("signIn", record)


@unittest.skipUnless(sys.platform == "darwin", "only macOS has a login Keychain")
class SetupSignInKeychainTest(SetupFixture):
    """End-to-end check: real endpoint.py usage with the worker reporting Claude Code not signed in
    (billing refusal with token_source 'none') produces a locked-Keychain note and exit 0 without a TTY,
    while still failing when the login Keychain is open."""

    def setUp(self) -> None:
        super().setUp()
        runner = self.home / "bin" / "usage-stub.py"
        runner.write_text(
            "import io, json, sys, types\n"
            "from pathlib import Path\n"
            "from unittest import mock\n"
            f"root = Path({str(ROOT)!r})\n"
            "sys.path[:0] = [str(root / 'endpoint'), str(root / 'endpoint' / 'core')]\n"
            "import claude_connector, endpoint\n"
            "events = [\n"
            "    {'type': 'worker', 'event': 'account', 'subscription': None, 'api_provider': 'firstParty',\n"
            "     'api_key_source': None, 'token_source': 'none'},\n"
            "    {'type': 'worker', 'event': 'error', 'class': 'billing',\n"
            "     'reason': 'Claude Code is not signed in: run `claude` in a terminal and use /login, '\n"
            "     'then send again. The bridge sent no message.'},\n"
            "]\n"
            "def fake_probe(self, what):\n"
            "    lines = [json.dumps(e).encode() + b'\\n' for e in events]\n"
            "    proc = types.SimpleNamespace(stdin=io.BytesIO(), stdout=iter(lines))\n"
            "    return claude_connector.read_probe(proc, {}, what, ())\n"
            "with mock.patch.object(claude_connector.ClaudeConnector, 'probe', fake_probe):\n"
            "    raise SystemExit(endpoint.main(sys.argv[1:]))\n",
            encoding="utf-8",
        )
        script(
            self.home / "bin" / "python",
            '[ "$1" = --version ] && echo "Python 3.9.6" && exit 0\n'
            f'[ "$2" = setting-paths ] && exec "{sys.executable}" -B "$@"\n'
            f'[ "$2" = usage ] && exec "{sys.executable}" -B "{runner}" usage\n'
            "exit 1",
        )
        self.keychain = Path(self.env["HOME"]) / "Library" / "Keychains" / "login.keychain-db"
        self.keychain.parent.mkdir(parents=True, exist_ok=True)
        self.keychain.write_bytes(b"")
        self.env[f"{ENV_PREFIX}_SECURITY"] = str(self.home / "bin" / "security-stand-in")

    def test_locked_keychain_with_worker_not_signed_in_prints_note_and_exits_zero(self) -> None:
        script(
            self.home / "bin" / "security-stand-in",
            f'echo "security: SecKeychainCopySettings {self.keychain}: User interaction is not allowed." >&2\nexit 36',
        )
        done = self.setup(self.free_port(), "--check")
        out = done.stdout + done.stderr
        self.assertEqual(done.returncode, 0, out)
        self.assertIn("note: claude's sign-in could not be read, because the login Keychain is locked", out)
        self.assertNotIn("missing:", out)

    def test_open_keychain_with_worker_not_signed_in_still_fails(self) -> None:
        script(
            self.home / "bin" / "security-stand-in",
            f'echo "Keychain \\"{self.keychain}\\" no-timeout"\nexit 0',
        )
        done = self.setup(self.free_port(), "--check")
        out = done.stdout + done.stderr
        self.assertNotEqual(done.returncode, 0, out)
        self.assertIn("missing: claude is not signed in to a subscription the bridge can use:", out)
        self.assertNotIn("Keychain is locked", out)


class UsageRowsTest(unittest.TestCase):
    MODELS = ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"]  # noqa: RUF012

    def test_the_five_hour_and_weekly_windows_are_published_each_scoped_to_its_models(self) -> None:
        usage = {
            "rate_limits": {
                "five_hour": {"utilization": 90, "resets_at": "2026-11-09T00:00:00Z"},
                "seven_day": {"utilization": 47, "resets_at": "2026-11-12T19:00:00Z"},
                "seven_day_opus": {"utilization": 60, "resets_at": None},
                "seven_day_sonnet": None,
            }
        }
        rows = {r["id"]: r for r in claude_connector.usage_rows(usage, self.MODELS)}
        self.assertEqual(set(rows), {"five-hour", "weekly", "weekly-opus"})
        self.assertEqual((rows["weekly"]["windowMinutes"], rows["weekly"]["usedPercent"]), (10080, 47.0))
        self.assertIsNone(rows["weekly"]["models"])
        self.assertEqual(rows["weekly-opus"]["models"], ["claude-opus-5-5"])
        self.assertEqual(rows["weekly-opus"]["resetState"], "unreported")
        five = rows["five-hour"]
        self.assertEqual((five["windowMinutes"], five["usedPercent"], five["label"]), (300, 90.0, "5 hours"))
        self.assertEqual((five["resetState"], five["resetAt"]), ("known", "2026-11-09T00:00:00Z"))
        self.assertIsNone(five["models"])
        self.assertNotIn("scope", five)

    def test_a_window_without_a_figure_is_left_out(self) -> None:
        usage = {"rate_limits": {"seven_day": {"utilization": None, "resets_at": None}}}
        self.assertEqual(claude_connector.usage_rows(usage, self.MODELS), [])
        self.assertEqual(claude_connector.usage_rows({"rate_limits": None}, self.MODELS), [])


class PlanLimitsTest(unittest.TestCase):
    """A row for every limit the plan reports with a figure, and none for a limit it does not. The five-hour shape
    follows Claude Code's declared usage type (`rate_limits.five_hour`: `utilization`, `resets_at`)."""

    MODELS = ["claude-opus-5-5", "claude-fable-5-1", "claude-sonnet-5-5"]  # noqa: RUF012
    WEEK = {"utilization": 47, "resets_at": "2026-11-12T19:00:00Z"}  # noqa: RUF012
    FIVE = {"utilization": 12.5, "resets_at": "2026-11-11T22:00:00Z"}  # noqa: RUF012
    FABLE = [{"display_name": "Fable", "utilization": 30, "resets_at": "2026-11-12T19:00:00Z"}]  # noqa: RUF012

    def rows(self, limits: dict[str, Any]) -> dict[str, dict[str, Any]]:
        return {str(r["id"]): r for r in claude_connector.usage_rows({"rate_limits": limits}, self.MODELS)}

    def test_a_plan_with_a_weekly_limit_only_gets_no_five_hour_row(self) -> None:
        self.assertEqual(set(self.rows({"seven_day": self.WEEK})), {"weekly"})
        self.assertEqual(set(self.rows({"seven_day": self.WEEK, "five_hour": None})), {"weekly"})

    def test_a_plan_with_five_hour_and_weekly_limits_gets_both_rows(self) -> None:
        rows = self.rows({"five_hour": self.FIVE, "seven_day": self.WEEK})
        self.assertEqual(list(rows), ["five-hour", "weekly"])
        self.assertEqual((rows["five-hour"]["windowMinutes"], rows["five-hour"]["usedPercent"]), (300, 12.5))

    def test_a_plan_with_five_hour_weekly_and_a_model_bucket_gets_three_rows(self) -> None:
        rows = self.rows({"five_hour": self.FIVE, "seven_day": self.WEEK, "model_scoped": self.FABLE})
        self.assertEqual(list(rows), ["five-hour", "weekly", "weekly-fable"])
        self.assertEqual(rows["weekly-fable"]["models"], ["claude-fable-5-1"])

    def test_a_window_reported_without_a_figure_gets_no_row(self) -> None:
        for figure in (None, "12", True, float("nan"), float("inf")):
            rows = self.rows({"five_hour": {"utilization": figure, "resets_at": "R"}, "seven_day": self.WEEK})
            self.assertEqual(set(rows), {"weekly"}, figure)
        self.assertEqual(self.rows({"five_hour": {"resets_at": "R"}}), {})

    def test_a_reset_time_is_included_when_reported_and_never_invented(self) -> None:
        rows = self.rows({"five_hour": {"utilization": 5, "resets_at": None}})
        self.assertEqual((rows["five-hour"]["resetState"], rows["five-hour"]["resetAt"]), ("unreported", None))

    def test_every_row_has_a_figure(self) -> None:
        rows = self.rows({"five_hour": self.FIVE, "seven_day": self.WEEK, "model_scoped": self.FABLE})
        for row in rows.values():
            self.assertIsInstance(row["usedPercent"], float)


class PoolWindowsTest(unittest.TestCase):
    """Each usage pool lists every window it reports with a figure, `{minutes, usedPercent, resetAt}`, shortest
    first; its weekly entry is the pool's `weekly` figure exactly."""

    MODELS = PlanLimitsTest.MODELS

    def pools(self, limits: dict[str, Any]) -> dict[str, dict[str, Any]]:
        return {str(p["pool"]): p for p in claude_connector.usage_pools({"rate_limits": limits}, self.MODELS)}

    def test_a_weekly_only_plan_lists_the_weekly_window_alone(self) -> None:
        pool = self.pools({"seven_day": PlanLimitsTest.WEEK})["claude-sub"]
        self.assertEqual(pool["windows"], [{"minutes": 10080, "usedPercent": 47.0, "resetAt": "2026-11-12T19:00:00Z"}])
        self.assertEqual(pool["weekly"], {"usedPercent": 47.0, "resetAt": "2026-11-12T19:00:00Z"})

    def test_every_pool_lists_the_five_hour_window_and_its_own_weekly_figure(self) -> None:
        limits = {
            "five_hour": PlanLimitsTest.FIVE,
            "seven_day": PlanLimitsTest.WEEK,
            "model_scoped": [{"display_name": "Fable", "utilization": 100, "resets_at": "2026-11-13T00:00:00Z"}],
        }
        pools = self.pools(limits)
        five = {"minutes": 300, "usedPercent": 12.5, "resetAt": "2026-11-11T22:00:00Z"}
        self.assertEqual(pools["claude-sub"]["windows"], [five, {"minutes": 10080, **pools["claude-sub"]["weekly"]}])
        fable = pools["claude-sub-fable"]
        self.assertEqual(fable["weekly"], {"usedPercent": 100.0, "resetAt": "2026-11-13T00:00:00Z"})
        self.assertEqual(fable["windows"], [five, {"minutes": 10080, **fable["weekly"]}])

    def test_a_window_without_a_figure_is_not_listed(self) -> None:
        pool = self.pools({"five_hour": {"utilization": None, "resets_at": "R"}, "seven_day": None})["claude-sub"]
        self.assertEqual(pool["windows"], [])
        self.assertIsNone(pool["weekly"])


class ModelBucketTest(unittest.TestCase):
    MODELS = ["claude-opus-5-5", "claude-fable-5-1", "claude-sonnet-5-5"]  # noqa: RUF012

    @staticmethod
    def usage(overall: float, fable: float) -> dict[str, object]:
        return {
            "rate_limits": {
                "seven_day": {"utilization": overall, "resets_at": "2026-11-12T19:00:00Z"},
                "model_scoped": [{"display_name": "Fable", "utilization": fable, "resets_at": "2026-11-12T19:00:00Z"}],
            }
        }

    def test_a_model_bucket_gets_its_own_row_for_its_models(self) -> None:
        rows = {r["id"]: r for r in claude_connector.usage_rows(self.usage(49, 30), self.MODELS)}
        self.assertEqual(rows["weekly-fable"]["models"], ["claude-fable-5-1"])
        self.assertEqual((rows["weekly-fable"]["usedPercent"], rows["weekly-fable"]["label"]), (30.0, "Weekly (Fable)"))
        self.assertIsNone(rows["weekly"]["models"])

    def test_a_model_bucket_row_is_marked_with_its_scope_and_the_overall_row_is_not(self) -> None:
        rows = {r["id"]: r for r in claude_connector.usage_rows(self.usage(49, 30), self.MODELS)}
        self.assertEqual(rows["weekly-fable"]["scope"], "Fable")
        self.assertNotIn("scope", rows["weekly"])

    def test_a_bucket_that_names_no_offered_model_is_left_out(self) -> None:
        usage = {"rate_limits": {"model_scoped": [{"display_name": "Nonesuch", "utilization": 5, "resets_at": None}]}}
        self.assertEqual(claude_connector.usage_rows(usage, self.MODELS), [])

    def test_bucket_model_routes_on_the_overall_allowance_while_its_bucket_has_room(self) -> None:
        pools = {p["pool"]: p for p in claude_connector.usage_pools(self.usage(49, 95), self.MODELS)}
        self.assertEqual(set(pools), {"claude-sub", "claude-sub-fable"})
        self.assertIsNone(pools["claude-sub"]["models"])
        self.assertEqual(pools["claude-sub-fable"]["models"], ["claude-fable-5-1"])
        # 95% of Fable's own bucket used: Fable still routes on the overall figure, and nothing opens paid models.
        self.assertEqual(pools["claude-sub-fable"]["weekly"]["usedPercent"], 49.0)
        self.assertEqual(pools["claude-sub"]["weekly"]["usedPercent"], 49.0)

    def test_a_used_up_bucket_makes_its_models_paid_and_leaves_the_other_models_on_the_overall_figure(self) -> None:
        pools = {p["pool"]: p for p in claude_connector.usage_pools(self.usage(49, 100), self.MODELS)}
        self.assertEqual(pools["claude-sub-fable"]["weekly"]["usedPercent"], 100.0)
        self.assertEqual(pools["claude-sub"]["weekly"]["usedPercent"], 49.0)

    def test_a_used_up_overall_allowance_makes_every_model_paid(self) -> None:
        pools = {p["pool"]: p for p in claude_connector.usage_pools(self.usage(100, 10), self.MODELS)}
        self.assertEqual(pools["claude-sub-fable"]["weekly"]["usedPercent"], 100.0)
        self.assertEqual(pools["claude-sub"]["weekly"]["usedPercent"], 100.0)

    def test_a_bucket_pool_names_the_overall_pool_as_the_allowance_it_is_within(self) -> None:
        pools = {p["pool"]: p for p in claude_connector.usage_pools(self.usage(49, 100), self.MODELS)}
        # A reader's paid gate then reads the overall share for Fable, so a used-up Fable bucket alone opens nothing.
        self.assertEqual(pools["claude-sub-fable"]["within"], "claude-sub")
        self.assertNotIn("within", pools["claude-sub"])

    def test_without_model_buckets_there_is_one_pool_for_the_whole_provider(self) -> None:
        usage = {"rate_limits": {"seven_day": {"utilization": 12, "resets_at": None}}}
        pools = claude_connector.usage_pools(usage, self.MODELS)
        self.assertEqual(
            [(p["pool"], p["models"], p["weekly"]["usedPercent"]) for p in pools], [("claude-sub", None, 12.0)]
        )


class FamilyLimitPoolTest(unittest.TestCase):
    """The Opus and Sonnet weekly limits reach the shared usage files as pools for their own models, in the same shape
    as a model-scoped bucket's pool, so a reader can price those models at that limit."""

    MODELS = ["claude-opus-5-5", "claude-fable-5-1", "claude-sonnet-5-5", "claude-haiku-5-5"]  # noqa: RUF012
    RESET = "2026-11-12T19:00:00Z"

    def usage(self, opus: object = 60, sonnet: object = 30) -> dict[str, object]:
        limits: dict[str, object] = {
            "five_hour": {"utilization": 20, "resets_at": "2026-11-11T22:00:00Z"},
            "seven_day": {"utilization": 47, "resets_at": self.RESET},
            "model_scoped": [{"display_name": "Fable", "utilization": 10, "resets_at": self.RESET}],
        }
        if opus is not None:
            limits["seven_day_opus"] = {"utilization": opus, "resets_at": self.RESET}
        if sonnet is not None:
            limits["seven_day_sonnet"] = {"utilization": sonnet, "resets_at": None}
        return {"rate_limits": limits}

    def pools(self, usage: dict[str, object]) -> dict[str, dict[str, Any]]:
        return {p["pool"]: p for p in claude_connector.usage_pools(usage, self.MODELS)}

    def test_all_five_limits_give_a_pool_for_each_model_scoped_limit(self) -> None:
        pools = self.pools(self.usage())
        self.assertEqual(set(pools), {"claude-sub", "claude-sub-opus", "claude-sub-sonnet", "claude-sub-fable"})
        self.assertEqual(
            pools["claude-sub-opus"],
            {
                "pool": "claude-sub-opus",
                "label": "Claude Opus",
                "models": ["claude-opus-5-5"],
                "within": "claude-sub",
                "weekly": {"usedPercent": 47.0, "resetAt": self.RESET},
                "windows": [
                    {"minutes": 300, "usedPercent": 20.0, "resetAt": "2026-11-11T22:00:00Z"},
                    {"minutes": 10080, "usedPercent": 47.0, "resetAt": self.RESET},
                ],
            },
        )
        self.assertEqual(pools["claude-sub-sonnet"]["models"], ["claude-sonnet-5-5"])
        self.assertEqual(set(pools["claude-sub-sonnet"]), set(pools["claude-sub-fable"]))

    def test_a_reply_without_opus_or_sonnet_figures_gives_no_pool_for_them(self) -> None:
        for opus, sonnet in ((None, None), ({"x": 1}, None), (None, float("nan"))):
            with self.subTest(opus=opus, sonnet=sonnet):
                usage = self.usage(opus=None, sonnet=None)
                limits = usage["rate_limits"]
                assert isinstance(limits, dict)
                if opus is not None:
                    limits["seven_day_opus"] = opus
                if sonnet is not None:
                    limits["seven_day_sonnet"] = {"utilization": sonnet, "resets_at": None}
                self.assertEqual(set(self.pools(usage)), {"claude-sub", "claude-sub-fable"})

    def test_a_used_up_opus_weekly_limit_is_100_in_the_opus_pool_only(self) -> None:
        pools = self.pools(self.usage(opus=100))
        self.assertEqual(pools["claude-sub-opus"]["weekly"]["usedPercent"], 100.0)
        self.assertEqual(pools["claude-sub-opus"]["windows"][-1]["usedPercent"], 100.0)
        for other in ("claude-sub", "claude-sub-sonnet", "claude-sub-fable"):
            self.assertEqual(pools[other]["weekly"]["usedPercent"], 47.0)


class FamilyAndBucketTest(unittest.TestCase):
    """A family's weekly limit (seven_day_opus, seven_day_sonnet) and a model-scoped bucket of the same name make one
    pool, never two, and it shows the limit as used up when either is, so the stricter limit is never hidden."""

    MODELS = ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"]  # noqa: RUF012
    FAMILY_RESET = "2026-11-12T19:00:00Z"
    BUCKET_RESET = "2026-11-14T08:00:00Z"

    def pools(self, family: float, bucket: float) -> list[dict[str, Any]]:
        limits: dict[str, object] = {"seven_day": {"utilization": 47, "resets_at": "2026-11-13T00:00:00Z"}}
        buckets = []
        for name, key in (("Opus", "seven_day_opus"), ("Sonnet", "seven_day_sonnet")):
            limits[key] = {"utilization": family, "resets_at": self.FAMILY_RESET}
            buckets.append({"display_name": name, "utilization": bucket, "resets_at": self.BUCKET_RESET})
        limits["model_scoped"] = buckets
        return claude_connector.usage_pools({"rate_limits": limits}, self.MODELS)

    def test_each_pool_id_appears_once(self) -> None:
        for family, bucket in ((60, 30), (100, 30), (60, 100), (100, 100)):
            with self.subTest(family=family, bucket=bucket):
                ids = [pool["pool"] for pool in self.pools(family, bucket)]
                self.assertEqual(sorted(ids), ["claude-sub", "claude-sub-opus", "claude-sub-sonnet"])

    def test_with_room_in_both_the_pool_routes_on_the_overall_figure(self) -> None:
        for pool in self.pools(60, 30)[1:]:
            self.assertEqual(pool["weekly"], {"usedPercent": 47.0, "resetAt": "2026-11-13T00:00:00Z"})

    def test_a_used_up_limit_shows_as_used_up_whichever_of_the_two_it_is(self) -> None:
        for family, bucket, reset in (
            (100, 30, self.FAMILY_RESET),
            (60, 100, self.BUCKET_RESET),
            (100, 100, self.BUCKET_RESET),  # the later reset: the models wait for both
        ):
            with self.subTest(family=family, bucket=bucket):
                pools = {pool["pool"]: pool for pool in self.pools(family, bucket)}
                for name in ("claude-sub-opus", "claude-sub-sonnet"):
                    self.assertEqual(pools[name]["weekly"], {"usedPercent": 100.0, "resetAt": reset})
                    self.assertEqual(pools[name]["windows"][-1]["usedPercent"], 100.0)
                self.assertEqual(pools["claude-sub"]["weekly"]["usedPercent"], 47.0)


class MergedResetTest(unittest.TestCase):
    """When both a family limit and its same-named bucket are used up, the pool shows the later reset as an instant,
    in that limit's own text; an unreadable time never wins and never makes the pool look free earlier."""

    MODELS = ["claude-opus-5-5"]  # noqa: RUF012

    def reset(self, family: object, bucket: object) -> object:
        limits = {
            "seven_day": {"utilization": 47, "resets_at": "2026-11-13T00:00:00Z"},
            "seven_day_opus": {"utilization": 100, "resets_at": family},
            "model_scoped": [{"display_name": "Opus", "utilization": 100, "resets_at": bucket}],
        }
        pools = {p["pool"]: p for p in claude_connector.usage_pools({"rate_limits": limits}, self.MODELS)}
        pool = pools["claude-sub-opus"]
        self.assertEqual(pool["windows"][-1]["resetAt"], pool["weekly"]["resetAt"])
        return pool["weekly"]["resetAt"]

    def test_the_later_instant_wins_in_its_own_text(self) -> None:
        for family, bucket, later in (
            # +02:00 at 09:00 is 07:00 UTC, an hour before 08:00Z, though it sorts after it as text.
            ("2026-11-14T09:00:00+02:00", "2026-11-14T08:00:00Z", "2026-11-14T08:00:00Z"),
            ("2026-11-14T08:00:00Z", "2026-11-14T09:00:00+02:00", "2026-11-14T08:00:00Z"),
            # -05:00 at 04:00 is 09:00 UTC, after 08:00Z, though it sorts before it as text.
            ("2026-11-14T04:00:00-05:00", "2026-11-14T08:00:00Z", "2026-11-14T04:00:00-05:00"),
            ("2026-11-14T08:00:00Z", "2026-11-14T04:00:00-05:00", "2026-11-14T04:00:00-05:00"),
            # Fractional seconds: .9 is later than the whole second.
            ("2026-11-14T08:00:00.900000+00:00", "2026-11-14T08:00:01Z", "2026-11-14T08:00:01Z"),
            ("2026-11-14T08:00:02.5Z", "2026-11-14T08:00:01Z", "2026-11-14T08:00:02.5Z"),
            ("2026-11-14T08:00:00.5Z", "2026-11-14T08:00:00Z", "2026-11-14T08:00:00.5Z"),
            ("2026-11-14T08:00:00Z", "2026-11-14T08:00:00.000001+00:00", "2026-11-14T08:00:00.000001+00:00"),
            # Z and +00:00 name the same offset.
            ("2026-11-14T08:00:00+00:00", "2026-11-14T07:59:59Z", "2026-11-14T08:00:00+00:00"),
        ):
            with self.subTest(family=family, bucket=bucket):
                self.assertEqual(self.reset(family, bucket), later)

    def test_an_unreadable_reset_never_wins_and_never_makes_the_pool_look_free_earlier(self) -> None:
        for family, bucket in (("next Tuesday", "2026-11-14T08:00:00Z"), ("2026-11-14T08:00:00Z", "9999-99-99T")):
            with self.subTest(family=family, bucket=bucket):
                self.assertIsNone(self.reset(family, bucket))

    def test_the_reset_reader_covers_each_reported_form(self) -> None:
        for text in ("2026-11-14T08:00:00Z", "2026-11-14T08:00:00+00:00", "2026-11-14T10:00:00.000+0200"):
            with self.subTest(text=text):
                instant = claude_connector.reset_instant(text)
                self.assertEqual(instant, (datetime(2026, 11, 14, 8, tzinfo=timezone.utc), Fraction(0)))
        for other in (None, 1794434400, "", "2026-11-14", "2026-13-40T08:00:00Z"):
            with self.subTest(text=other):
                self.assertIsNone(claude_connector.reset_instant(other))

    def test_a_time_that_cannot_be_represented_reads_as_not_known(self) -> None:
        for text in (
            "9999-12-31T23:00:00-02:00",  # past year 9999 once the offset is applied
            "0001-01-01T00:00:00+02:00",  # before year 1 once the offset is applied
        ):
            with self.subTest(text=text[:40]):
                self.assertIsNone(claude_connector.reset_instant(text))
                self.assertIsNone(self.reset(text, "2026-11-14T08:00:00Z"))
                self.assertIsNone(self.reset("2026-11-14T08:00:00Z", text))
        self.assertEqual(
            claude_connector.reset_instant("9999-12-31T23:00:00+02:00"),
            (datetime(9999, 12, 31, 21, tzinfo=timezone.utc), Fraction(0)),
        )

    def test_a_fraction_longer_than_the_stated_digits_reads_as_not_known_on_every_interpreter(self) -> None:
        bound = claude_connector.RESET_FRACTION_DIGITS
        self.assertEqual(bound, 9)
        at_bound = "2026-11-14T08:00:00." + "1" * bound + "Z"
        self.assertEqual(
            claude_connector.reset_instant(at_bound),
            (datetime(2026, 11, 14, 8, tzinfo=timezone.utc), Fraction(111_111_111, 10**9)),
        )
        for digits in (bound + 1, 5000):
            text = "2026-11-14T08:00:00." + "1" * digits + "Z"
            with self.subTest(digits=digits):
                self.assertIsNone(claude_connector.reset_instant(text))
                self.assertIsNone(self.reset(text, "2026-11-14T08:00:00Z"))

    def test_the_usage_reading_keeps_its_figures_when_a_reset_cannot_be_represented(self) -> None:
        answer = {
            "rate_limits_available": True,
            "subscription_type": "max",
            "rate_limits": {
                "seven_day": {"utilization": 47, "resets_at": "2026-11-13T00:00:00Z"},
                "seven_day_opus": {"utilization": 100, "resets_at": "9999-12-31T23:00:00-02:00"},
                "model_scoped": [{"display_name": "Opus", "utilization": 100, "resets_at": "2026-11-14T08:00:00Z"}],
            },
        }
        connector = claude_connector.ClaudeConnector()
        with (
            mock.patch.object(connector, "probe", return_value=answer),
            mock.patch.object(connector, "models", return_value={m: {} for m in self.MODELS}),
            mock.patch.object(claude_connector, "extra_usage_now", return_value=None),
        ):
            reading = connector.usage()
        pools = {p["pool"]: p for p in reading["pools"]}
        self.assertEqual(pools["claude-sub"]["weekly"], {"usedPercent": 47.0, "resetAt": "2026-11-13T00:00:00Z"})
        self.assertEqual(pools["claude-sub-opus"]["weekly"], {"usedPercent": 100.0, "resetAt": None})
        self.assertTrue(reading["rows"])

    def test_times_that_differ_below_a_microsecond_compare_exactly(self) -> None:
        for earlier, later in (
            ("2026-11-14T08:00:00Z", "2026-11-14T08:00:00.0000001Z"),
            ("2026-11-14T08:00:00.0000001Z", "2026-11-14T08:00:00.00000011Z"),
            ("2026-11-14T08:00:00.999999999Z", "2026-11-14T08:00:01Z"),
        ):
            for family, bucket in ((earlier, later), (later, earlier)):
                with self.subTest(family=family, bucket=bucket):
                    self.assertEqual(self.reset(family, bucket), later)


class EnvironmentTest(unittest.TestCase):
    def test_no_caller_credential_or_provider_switch_reaches_the_native(self) -> None:
        fake = "caller-value"
        caller = {
            "ANTHROPIC_API_KEY": fake,
            "ANTHROPIC_AUTH_TOKEN": fake,
            "ANTHROPIC_BASE_URL": "http://127.0.0.1:1",
            "CLAUDE_CODE_USE_BEDROCK": "1",
            "CLAUDE_CONFIG_DIR": "/elsewhere",
        }
        with mock.patch.dict(os.environ, caller):
            env = claude_connector.native_env({"env": {}}, False, tool_wait=60)
        for name in caller:
            self.assertNotIn(name, env)

    def test_the_native_keeps_compaction_and_tool_search_off_and_waits_for_its_tool_server(self) -> None:
        env = claude_connector.native_env({"env": {}}, False, tool_wait=60)
        self.assertEqual(env["DISABLE_AUTO_COMPACT"], "1")
        self.assertEqual(env["ENABLE_TOOL_SEARCH"], "false")
        self.assertEqual(env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"], "1")
        self.assertEqual(env["MCP_TIMEOUT"], env["PI_BRIDGE_TOOLS_WAIT_MS"])
        self.assertGreaterEqual(int(env["MCP_TIMEOUT"]), 30_000)
        self.assertEqual(env["PI_BRIDGE_ACCOUNT_CHECK"], "1")

    def test_the_native_reads_the_systems_certificates_unless_the_settings_file_says_false(self) -> None:
        folder = temp_folder(self, "certificates-")
        caller = {"PI_CODING_AGENT_DIR": str(folder), "CLAUDE_CODE_CERT_STORE": "system"}
        with mock.patch.dict(os.environ, caller):
            settings = folder / f"{provider_core.PACKAGE}.json"
            for saved, store in (
                (None, None),
                ({"docsTrim": True}, None),
                ({"systemCertificates": True}, None),
                ({"systemCertificates": "false"}, None),
                ({"systemCertificates": False}, "bundled"),
            ):
                with self.subTest(saved=saved):
                    if saved is not None:
                        settings.write_text(json.dumps(saved))
                    env = claude_connector.native_env({"env": {}}, False, tool_wait=60)
                    self.assertEqual(env.get("CLAUDE_CODE_CERT_STORE"), store)


class EffortTest(unittest.TestCase):
    def test_pi_effort_reaches_the_native_unchanged_including_xhigh(self) -> None:
        connector = claude_connector.ClaudeConnector()
        for effort in ("low", "medium", "high", "xhigh", "max"):
            body = {"model": "claude-opus-5-5", "output_config": {"effort": effort}, "messages": []}
            self.assertEqual(connector.request_controls(body)["effort"], effort)

    def test_thinking_off_is_sent_as_disabled_except_where_the_model_cannot_disable_it(self) -> None:
        controls = claude_connector.ClaudeConnector().request_controls({"model": "claude-haiku-5-5"})
        self.assertEqual(controls["thinking"], {"type": "disabled"})
        self.assertEqual(
            claude_connector.effective_thinking(controls["thinking"], "claude-haiku-5-5"), {"type": "disabled"}
        )
        self.assertEqual(
            claude_connector.effective_thinking(controls["thinking"], "claude-opus-5-5"), {"type": "adaptive"}
        )


class PointReleaseTest(unittest.TestCase):
    """A new point release of a model family needs no code change: thinking rules, the ids the bridge accepts, the
    names it shows and the usage bucket follow the family."""

    def test_a_model_that_cannot_disable_thinking_is_known_by_its_family_with_any_point_release_or_date(self) -> None:
        off = {"type": "disabled"}
        for model in (
            "claude-fable-5",
            "claude-fable-5-1",
            "claude-fable-5-2",
            "claude-fable-5-3",
            "claude-fable-5-2-20261109",
            "claude-fable-6",
            "claude-mythos-5",
            "claude-mythos-5-4",
            "claude-mythos-6",
            "claude-opus-5-5",
            "claude-opus-5-6",
            "claude-opus-5-10",
            "claude-opus-6",
            "claude-opus-6-1",
            "claude-opus-5-6-20261201",
            "claude-sonnet-5-5",
            "claude-sonnet-5-6",
            "claude-sonnet-6",
            "claude-sonnet-6-1",
            "claude-sonnet-5-5-20260301",
        ):
            self.assertEqual(claude_connector.effective_thinking(off, model), {"type": "adaptive"}, model)
        for model in (
            "claude-haiku-5-5",
            "claude-haiku-6",
            "claude-haiku-5-5-20260301",
            "claude-opus-5",
            "claude-opus-5-4",
            "claude-opus-5-4-20260101",
            "claude-sonnet-5",
            "claude-sonnet-5-4",
            "claude-fable-4",
            "claude-fable-4-9",
            "claude-mythos-4-5",
            "claude-fable-5-2x",
            "fable-5-2",
        ):
            self.assertEqual(claude_connector.effective_thinking(off, model), off, model)

    def test_every_claude_family_and_point_release_is_accepted_and_named(self) -> None:
        for model, name in (
            ("claude-fable-5-2", "Claude Fable 5.2"),
            ("claude-fable-5-3-20270101", "Claude Fable 5.3"),
            ("claude-mythos-5-1", "Claude Mythos 5.1"),
        ):
            self.assertTrue(claude_connector.accepts_model(model), model)
            self.assertEqual(claude_connector.display_name(model), name)
        rows = [{"value": "claude-fable-5-2[1m]", "resolvedModel": "claude-fable-5-2"}, {"value": "claude-mythos-5"}]
        self.assertEqual(
            [m["id"] for m in claude_connector.models_from_init(rows)], ["claude-fable-5-2", "claude-mythos-5"]
        )
        self.assertFalse(claude_connector.accepts_model("gpt-5"))

    def test_the_fable_bucket_applies_to_a_new_point_release(self) -> None:
        usage = {"rate_limits": {"model_scoped": [{"display_name": "Fable", "utilization": 12, "resets_at": None}]}}
        rows = claude_connector.usage_rows(usage, ["claude-fable-5-1", "claude-fable-5-2", "claude-opus-5-5"])
        self.assertEqual(rows[0]["models"], ["claude-fable-5-1", "claude-fable-5-2"])
        self.assertEqual(rows[0]["scope"], "Fable")


class ProbeEnvironmentTest(unittest.TestCase):
    """Claude Code names its current models (such as the newest Fable behind the `fable` alias) only after it reads
    its remote configuration, which it skips with nonessential traffic off. The model and usage probes send no
    message, so they allow it; a model session keeps it off."""

    def probe_env(self, what: str) -> dict[str, str]:
        seen: dict[str, str] = {}

        def popen(*_args: object, env: dict[str, str], **_kwargs: object) -> object:
            seen.update(env)
            raise OSError("stop after the environment is known")

        connector = claude_connector.ClaudeConnector()
        with contextlib.ExitStack() as stack:
            stack.enter_context(
                mock.patch.object(connector, "launch", return_value={"exe": Path("/bin/true"), "env": {}})
            )
            stack.enter_context(mock.patch.object(claude_connector, "check_worker", return_value=Path("/bin/true")))
            stack.enter_context(mock.patch("subprocess.Popen", side_effect=popen))
            stack.enter_context(contextlib.suppress(OSError))
            connector.probe(what)
        return seen

    def test_the_model_and_usage_probes_let_claude_code_read_its_current_model_list(self) -> None:
        for what in ("models", "usage"):
            env = self.probe_env(what)
            self.assertTrue(env, what)
            self.assertNotIn("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", env, what)
        session = claude_connector.native_env({"env": {}}, False, tool_wait=60)
        self.assertEqual(session["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"], "1")


class ThinkingRefusalTest(unittest.TestCase):
    """Claude Code reports no "cannot turn thinking off" flag. A model whose refusal comes back once is remembered in
    the state folder, so the bridge sends adaptive thinking for it from then on; the family rule is the fallback."""

    def test_a_refused_thinking_off_is_remembered_for_that_model(self) -> None:
        model = "claude-nova-7"
        off = {"type": "disabled"}
        state = str(temp_folder(self, "connector-"))
        with mock.patch.dict(os.environ, {"PI_CLAUDE_SUB_STATE_DIR": state}):
            self.assertEqual(claude_connector.effective_thinking(off, model), off)
            session = TurnSession(None)
            session.receipt["selector"] = model
            session.receipt["thinking"] = off
            event = {
                "type": "result",
                "subtype": "success",
                "is_error": True,
                "result": 'API Error: 400 thinking.type "disabled" is not supported for this model',
            }
            claude_connector.ClaudeConnector().result(session, event, ())  # type: ignore[arg-type]
            item = session.queue.get_nowait()
            assert isinstance(item, tuple)
            self.assertEqual(item[1]["outcome"], "thinking-required")
            self.assertIn("send again", str(item[1]["message"]))
            self.assertEqual(claude_connector.effective_thinking(off, model), {"type": "adaptive"})
            self.assertEqual(claude_connector.effective_thinking(off, "claude-haiku-5-5"), off)

    def test_an_unrelated_error_remembers_nothing(self) -> None:
        state = str(temp_folder(self, "connector-"))
        with mock.patch.dict(os.environ, {"PI_CLAUDE_SUB_STATE_DIR": state}):
            session = TurnSession(None)
            session.receipt["selector"] = "claude-nova-7"
            session.receipt["thinking"] = {"type": "disabled"}
            event = {"type": "result", "subtype": "success", "is_error": True, "result": "API Error: 500 overloaded"}
            claude_connector.ClaudeConnector().result(session, event, ())  # type: ignore[arg-type]
            off = {"type": "disabled"}
            self.assertEqual(claude_connector.effective_thinking(off, "claude-nova-7"), off)


class ThinkingRememberRaceTest(unittest.TestCase):
    """The endpoint serves every Pi window from threads, so two models refused at once are both remembered, and a
    model the bridge could not remember is never reported as remembered."""

    def test_models_remembered_at_once_from_several_threads_are_all_kept(self) -> None:
        models = [f"claude-nova-{n}" for n in range(8)]
        read = claude_connector.thinking_required

        def slow_read() -> set[str]:
            found = read()
            time.sleep(0.02)  # widen the gap between reading and replacing the file
            return found

        state = str(temp_folder(self, "connector-"))
        with mock.patch.dict(os.environ, {"PI_CLAUDE_SUB_STATE_DIR": state}):
            stack = contextlib.ExitStack()
            self.addCleanup(stack.close)
            stack.enter_context(mock.patch.object(claude_connector, "thinking_required", slow_read))
            start = threading.Barrier(len(models))

            def remember(model: str) -> None:
                start.wait()
                claude_connector.remember_thinking_required(model)

            threads = [threading.Thread(target=remember, args=(m,)) for m in models]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(read(), set(models))

    def test_a_model_that_could_not_be_remembered_is_not_reported_as_remembered(self) -> None:
        off = {"type": "disabled"}
        root = str(temp_folder(self, "connector-"))
        state = Path(root) / "state"
        state.write_text("not a folder", "utf-8")
        with mock.patch.dict(os.environ, {"PI_CLAUDE_SUB_STATE_DIR": str(state)}):
            session = TurnSession(None)
            session.receipt["selector"] = "claude-nova-7"
            session.receipt["thinking"] = off
            event = {
                "type": "result",
                "subtype": "success",
                "is_error": True,
                "result": 'API Error: 400 thinking.type "disabled" is not supported for this model',
            }
            claude_connector.ClaudeConnector().result(session, event, ())  # type: ignore[arg-type]
            item = session.queue.get_nowait()
            assert isinstance(item, tuple)
            self.assertEqual(item[1]["outcome"], "thinking-required")
            message = str(item[1]["message"])
            self.assertNotIn("now sends adaptive", message)
            self.assertIn("thinking level above off", message)


class DisplayNameTest(unittest.TestCase):
    """The decided names: Pi shows the provider as Anthropic, and each model by its own name with no suffix."""

    def test_the_provider_is_shown_as_anthropic_and_model_names_carry_no_suffix(self) -> None:
        config = json.loads((ROOT / "bridge.json").read_text())
        self.assertEqual(config["providerName"], "Anthropic")
        rows = [{"value": m, "resolvedModel": m} for m in ("claude-opus-5-5", "claude-fable-5-2", "claude-haiku-4-5")]
        names = [m["name"] for m in claude_connector.models_from_init(rows)]
        self.assertEqual(names, ["Claude Opus 5.5", "Claude Fable 5.2", "Claude Haiku 4.5"])


class ReplayNameTest(unittest.TestCase):
    def test_a_replayed_call_names_the_tool_as_claude_code_calls_it(self) -> None:
        self.assertEqual(claude_connector.ClaudeConnector().replay_tool_name("read"), "the tool mcp__pi__read")


class TurnSession:
    """The parts of a running session that the connector's result handling touches."""

    def __init__(self, rate_limit_status: str | None, rate_limit: dict[str, object] | None = None) -> None:
        self.lock = threading.RLock()
        self.receipt: dict[str, object] = {}
        self.extra: dict[str, object] = {"rate_limit_status": rate_limit_status}
        if rate_limit is not None:
            self.extra["rate_limit"] = rate_limit
        self.state = "running"
        self.requested = "claude-opus-5-5"
        self.queue: queue.Queue[object] = queue.Queue()

    def paid_use_shown(self, _spent: dict[str, object]) -> bool:
        return False


def pi_retries(error: str) -> bool:
    """Whether Pi's own retry rule, from the installed Pi package, would retry this error text."""
    retry = ROOT / "node_modules/@earendil-works/pi-ai/dist/utils/retry.js"
    script = (
        f"import({json.dumps(retry.as_uri())}).then(m => process.stdout.write(String("
        "m.isRetryableAssistantError({stopReason: 'error', errorMessage: process.argv[1]}))))"
    )
    done = subprocess.run(["node", "-e", script, error], capture_output=True, text=True, check=True)
    return done.stdout == "true"


class UsageLimitTest(unittest.TestCase):
    """A used-up plan allowance reaches Pi as an error Pi does not retry."""

    TEXT = "API Error: 429 You've hit your weekly limit, resets Nov 14, 3pm"

    def failure(self, rate_limit_status: str | None) -> dict[str, object]:
        session = TurnSession(rate_limit_status)
        event = {"type": "result", "subtype": "success", "is_error": True, "result": self.TEXT}
        claude_connector.ClaudeConnector().result(session, event, ())  # type: ignore[arg-type]
        item = session.queue.get_nowait()
        assert isinstance(item, tuple)
        self.assertEqual(item[0], "fail")
        return dict(item[1])

    def test_a_rejected_allowance_is_quota_exceeded_and_pi_does_not_retry_it(self) -> None:
        failure = self.failure("rejected")
        self.assertEqual(failure["outcome"], "usage-limit")
        self.assertIn("You've hit your weekly limit", str(failure["message"]))
        self.assertFalse(pi_retries(str(failure["message"])))

    def test_a_long_error_text_reaches_the_core_whole_so_the_log_keeps_it(self) -> None:
        session = TurnSession(None)
        long = "API Error: overloaded. " + "detail " * 200 + "LAST-WORD"
        event = {"type": "result", "subtype": "success", "is_error": True, "result": long}
        claude_connector.ClaudeConnector().result(session, event, ())  # type: ignore[arg-type]
        item = session.queue.get_nowait()
        assert isinstance(item, tuple)
        self.assertIn("LAST-WORD", str(item[1]["message"]))

    def test_an_error_without_a_rejected_allowance_keeps_its_own_text(self) -> None:
        failure = self.failure("allowed")
        self.assertEqual(failure["message"], f"Claude Code ended the turn with an error: {self.TEXT}")
        self.assertTrue(pi_retries(str(failure["message"])), "a passing 429 stays retryable")


class LimitRefusalTest(unittest.TestCase):
    """A refusal at a limit says which limit, when it resets, and whether usage credits were tried and why they were
    refused, each code in the one table (REFUSAL_WORDS); an unlisted code is quoted, never called unknown. The same
    facts ride on the error as fields."""

    TEXT = "API Error: 429 You've hit your limit"
    RESET = 1_794_434_400  # 2026-11-11T22:00:00Z

    def failure(self, info: dict[str, object] | None, status: str | None = "rejected") -> dict[str, Any]:
        session = TurnSession(status, info)
        event = {"type": "result", "subtype": "success", "is_error": True, "result": self.TEXT}
        claude_connector.ClaudeConnector().result(session, event, ())  # type: ignore[arg-type]
        item = session.queue.get_nowait()
        assert isinstance(item, tuple)
        self.assertEqual(item[0], "fail")
        return dict(item[1])

    def info(self, **extra: object) -> dict[str, Any]:
        raw = {"status": "rejected", "rateLimitType": "five_hour", "resetsAt": self.RESET, **extra}
        info = claude_connector.rate_limit_info(raw)
        assert info is not None
        return info

    def test_the_message_names_the_limit_its_reset_and_why_credits_were_refused(self) -> None:
        self.addCleanup(time.tzset)
        zone = mock.patch.dict(os.environ, {"TZ": "America/New_York"})
        zone.start()
        self.addCleanup(zone.stop)
        time.tzset()
        failure = self.failure(self.info(overageStatus="rejected", overageDisabledReason="out_of_credits"))
        self.assertEqual(
            failure["message"],
            "Claude Code refused the request at the plan's 5-hour limit (quota exceeded); it resets"
            " Wednesday, November 11 at 5:00 PM EST. Usage credits were refused: no usage credits are left. Claude Code"
            " said: API Error: 429 You've hit your limit",
        )
        self.assertEqual(failure["outcome"], "usage-limit")
        self.assertEqual(
            failure["fields"],
            {
                "limit": "five_hour",
                "limitName": "5-hour limit",
                "resetAt": "2026-11-11T22:00:00Z",
                "extraUsage": "refused",
                "extraUsageReason": "out_of_credits",
                "extraUsageWords": "no usage credits are left",
            },
        )
        self.assertFalse(pi_retries(failure["message"]))

    def test_a_code_that_covers_several_causes_names_none_and_quotes_claude_code(self) -> None:
        """org_level_disabled_until comes at the organization's, a group's or the person's own spend limit, and while
        usage is paused: the words say only that credits are refused, and Claude Code's sentence gives the cause. As
        seen live, with the person's own monthly limit and credits turned on."""
        text = "You've hit your monthly spend limit · raise it at https://claude.ai/settings/usage"
        session = TurnSession(
            "rejected", self.info(overageStatus="rejected", overageDisabledReason="org_level_disabled_until")
        )
        event = {"type": "result", "subtype": "success", "is_error": True, "result": text}
        claude_connector.ClaudeConnector().result(session, event, ())  # type: ignore[arg-type]
        item = session.queue.get_nowait()
        assert isinstance(item, tuple)
        message = dict(item[1])["message"]
        self.assertIn(
            f"Usage credits were refused: usage credits stay refused until a reset time. Claude Code said: {text}",
            message,
        )
        self.assertNotIn("organization", message)
        self.assertNotIn("turned", message)

    def test_every_credit_refusal_reason_in_the_table_has_its_own_words(self) -> None:
        for code, words in claude_connector.REFUSAL_WORDS["overageDisabledReason"].items():
            with self.subTest(code=code):
                failure = self.failure(self.info(overageStatus="rejected", overageDisabledReason=code))
                self.assertIn(f"Usage credits were refused: {words}.", failure["message"])
                self.assertEqual(failure["fields"]["extraUsageReason"], code)
                self.assertNotIn("unknown", failure["message"].lower())

    def test_every_limit_in_the_table_is_named(self) -> None:
        for code, name in claude_connector.REFUSAL_WORDS["rateLimitType"].items():
            with self.subTest(code=code):
                failure = self.failure(self.info(rateLimitType=code))
                self.assertIn(f"at the plan's {name} (quota exceeded)", failure["message"])
                self.assertEqual(failure["fields"]["limit"], code)

    def test_an_unlisted_code_is_quoted_as_claude_code_gave_it(self) -> None:
        info = self.info(rateLimitType="ten_day", overageStatus="rejected", overageDisabledReason="brand_new_reason")
        failure = self.failure(info)
        self.assertIn('refused the request at a limit Claude Code calls "ten_day" (quota exceeded)', failure["message"])
        self.assertIn('Usage credits were refused: Claude Code gave the reason "brand_new_reason".', failure["message"])
        self.assertEqual(failure["fields"]["extraUsageReason"], "brand_new_reason")
        self.assertNotIn("unknown", failure["message"].lower())

    def test_text_that_is_not_a_code_is_never_kept_as_one(self) -> None:
        info = claude_connector.rate_limit_info({"status": "rejected", "overageDisabledReason": "Out of credits! call"})
        self.assertEqual(info, {"status": "rejected"})

    def test_a_request_already_on_credits_and_a_refusal_with_no_credit_report(self) -> None:
        used = self.failure(self.info(isUsingOverage=True))
        self.assertIn("The request was already running on usage credits.", used["message"])
        self.assertEqual(used["fields"]["extraUsage"], "used")
        plain = self.failure(self.info())
        self.assertIn("Claude Code offered no usage credits for this request.", plain["message"])
        self.assertEqual((plain["fields"]["extraUsage"], plain["fields"]["extraUsageReason"]), ("not-offered", None))
        refused = self.failure(self.info(overageStatus="rejected"))
        self.assertIn("Usage credits were refused, with no reason given.", refused["message"])

    def test_a_rejection_with_no_limit_or_reset_reported_says_so(self) -> None:
        failure = self.failure({"status": "rejected"})
        self.assertEqual(
            failure["message"],
            "Claude Code refused the request at a plan limit (Claude Code did not say which) (quota exceeded); Claude"
            " Code did not say when it resets. Claude Code offered no usage credits for this request. Claude Code"
            " said: API Error: 429 You've hit your limit",
        )
        self.assertEqual((failure["fields"]["limit"], failure["fields"]["resetAt"]), (None, None))

    def test_a_refusal_with_no_rate_limit_information_keeps_its_own_text_and_no_fields(self) -> None:
        failure = self.failure(None, status=None)
        self.assertEqual(failure["message"], f"Claude Code ended the turn with an error: {self.TEXT}")
        self.assertNotIn("fields", failure)

    def test_a_retry_at_a_used_up_limit_says_which_limit(self) -> None:
        session = TurnSession("rejected", self.info(rateLimitType="seven_day"))
        event = {"type": "system", "subtype": "api_retry", "attempt": 1, "error_status": 429, "error": "rate_limit"}
        claude_connector.ClaudeConnector().api_retry(session, event)  # type: ignore[arg-type]
        item = session.queue.get_nowait()
        assert isinstance(item, tuple)
        self.assertIn("at the plan's weekly limit (quota exceeded)", item[1]["message"])
        self.assertEqual(item[1]["fields"]["limit"], "seven_day")


class MalformedRateLimitTest(unittest.TestCase):
    """A rate-limit field of the wrong JSON type is ignored, never an error, so one malformed event cannot end the
    stream reader before later events reach Pi."""

    WRONG: ClassVar[list[object]] = [[], {}, 1, 1.5, True, None, "text", float("nan")]
    FIELDS: ClassVar[list[str]] = [
        "isUsingOverage",
        "overageInUse",
        "status",
        "overageStatus",
        "rateLimitType",
        "overageDisabledReason",
        "resetsAt",
        "overageResetsAt",
        "utilization",
    ]

    def expected(self, field: str, value: object) -> bool:
        """Whether a value is the field's own type, so it is kept rather than ignored."""
        if field in ("isUsingOverage", "overageInUse"):
            return isinstance(value, bool)
        if field in ("resetsAt", "overageResetsAt", "utilization"):
            return not isinstance(value, bool) and value in (1, 1.5)
        if field in ("rateLimitType", "overageDisabledReason"):
            return value == "text"
        return False

    def test_every_field_with_every_wrong_type_is_ignored_and_the_refusal_still_reads(self) -> None:
        for field in self.FIELDS:
            for value in self.WRONG:
                with self.subTest(field=field, value=value):
                    info = claude_connector.rate_limit_info({field: value})
                    assert info is not None
                    self.assertEqual(field in info, self.expected(field, value))
                    fields = claude_connector.limit_refusal(info)
                    message = claude_connector.limit_refusal_message(fields, "limit reached")
                    self.assertIn("quota exceeded", message)

    def test_events_after_a_malformed_rate_limit_event_still_reach_pi(self) -> None:
        lines = [
            {"type": "rate_limit_event", "rate_limit_info": {"status": []}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "first"}]}},
            {"type": "rate_limit_event", "rate_limit_info": {"overageStatus": {}, "rateLimitType": ["x"]}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "second"}]}},
        ]
        session = TurnSession(None)
        session.proc = types.SimpleNamespace(  # type: ignore[attr-defined]
            stdout=[json.dumps(line).encode() + b"\n" for line in lines], wait=lambda: 0
        )
        with mock.patch.object(claude_connector, "note_extra_usage"):
            claude_connector.ClaudeConnector().read_stream(session)  # type: ignore[arg-type]
        items = []
        while not session.queue.empty():
            items.append(session.queue.get_nowait())
        texts = [item[1] for item in items if item[0] == "text"]  # type: ignore[index]
        self.assertEqual(texts, ["first", "second"])
        self.assertEqual(items[-1], ("exit", 0))


class OverageTest(unittest.TestCase):
    """The no-overage check: a request that forbids billable overage runs only while the latest reading
    shows usage credits cannot cover it. The usage probe's `extra_usage.is_enabled` sets the reading, and a turn's
    report that credits may cover a request, or do, sets it to True and ends a turn that forbids them."""

    MEMBER = "00000000-0000-4000-8000-000000000001"
    OTHER = "00000000-0000-4000-8000-000000000009"

    def setUp(self) -> None:
        folder = temp_folder(self, "overage-")
        self.home = temp_folder(self, "overage-home-")
        self.sign_in(self.MEMBER)
        for target, value in (("state_dir", folder), ("account_home", self.home)):
            patcher = mock.patch.object(provider_core, target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.connector = claude_connector.ClaudeConnector()

    def sign_in(self, member: str | None) -> None:
        account = {"oauthAccount": {"accountUuid": member}} if member else {}
        (self.home / ".claude.json").write_text(json.dumps(account))

    def test_a_reading_holds_only_for_the_account_it_was_read_for(self) -> None:
        self.read_usage({"is_enabled": False})
        self.assertIs(self.connector.overage()[0], False)  # type: ignore[index]
        self.sign_in(self.OTHER)
        self.assertIsNone(self.connector.overage(), "another account's reading says nothing")
        self.sign_in(None)
        self.assertIsNone(self.connector.overage(), "no verifiable account, no reading")
        self.sign_in(self.MEMBER)
        self.assertIs(self.connector.overage()[0], False)  # type: ignore[index]

    def test_a_read_only_usage_reading_saves_nothing(self) -> None:
        # script/setup --check reads usage with the read-only marker and must change no file.
        with mock.patch.dict(os.environ, {f"{provider_core.ENV_PREFIX}_USAGE_READ_ONLY": "1"}):
            self.read_usage({"is_enabled": True})
        self.assertIsNone(self.connector.overage())
        self.assertFalse((provider_core.state_dir() / claude_connector.OVERAGE_FILE).exists())

    def probe_answer(self, extra_usage: object) -> dict[str, Any]:
        limits: dict[str, Any] = {"five_hour": {"utilization": 10, "resets_at": "2026-11-12T22:00:00Z"}}
        if extra_usage is not None:
            limits["extra_usage"] = extra_usage
        return {"rate_limits_available": True, "subscription_type": "max", "rate_limits": limits}

    def read_usage(self, extra_usage: object) -> None:
        with (
            mock.patch.object(self.connector, "probe", return_value=self.probe_answer(extra_usage)),
            mock.patch.object(self.connector, "models", return_value=("claude-opus-5-5",)),
        ):
            self.connector.usage()

    def test_the_usage_probe_says_whether_credits_could_cover_a_request(self) -> None:
        self.assertIsNone(self.connector.overage())
        before = time.time()
        self.read_usage({"is_enabled": False, "monthly_limit": None, "used_credits": 0, "utilization": None})
        reading = self.connector.overage()
        assert reading is not None
        self.assertIs(reading[0], False)
        self.assertGreaterEqual(reading[1], before)
        self.read_usage({"is_enabled": True, "monthly_limit": 5000, "used_credits": 0, "utilization": 0})
        self.assertIs(self.connector.overage()[0], True)  # type: ignore[index]

    def test_a_probe_that_does_not_say_leaves_the_reading_alone(self) -> None:
        self.read_usage({"is_enabled": False})
        for answer in (None, {}, {"is_enabled": "no"}, ["is_enabled"]):
            with self.subTest(answer=answer):
                self.read_usage(answer)
                self.assertIs(self.connector.overage()[0], False)  # type: ignore[index]

    def test_the_proof_probe_refreshes_the_reading(self) -> None:
        with mock.patch.object(self.connector, "probe", return_value=self.probe_answer({"is_enabled": False})):
            self.assertIsNotNone(self.connector.subscription_account())
        self.assertIs(self.connector.overage()[0], False)  # type: ignore[index]

    def test_a_probe_during_which_the_account_changed_saves_nothing(self) -> None:
        for read in ("usage", "proof"):
            with self.subTest(read=read):
                (provider_core.state_dir() / claude_connector.OVERAGE_FILE).unlink(missing_ok=True)
                self.sign_in(self.MEMBER)

                def switching_probe(_what: str) -> dict[str, Any]:
                    self.sign_in(self.OTHER)
                    return self.probe_answer({"is_enabled": False})

                with (
                    mock.patch.object(self.connector, "probe", side_effect=switching_probe),
                    mock.patch.object(self.connector, "models", return_value=("claude-opus-5-5",)),
                ):
                    if read == "usage":
                        self.connector.usage()
                    else:
                        self.connector.subscription_account()
                self.assertIsNone(self.connector.overage(), "the reading may belong to either account")
                self.sign_in(self.MEMBER)
                self.assertIsNone(self.connector.overage())

    def stream(self, info: dict[str, Any], no_overage: bool) -> mock.Mock:
        session = TurnSession(None)
        session.no_overage = no_overage  # type: ignore[attr-defined]
        session.overage_shown = mock.Mock(return_value=no_overage)  # type: ignore[attr-defined]
        lines = [{"type": "rate_limit_event", "rate_limit_info": info}]
        session.proc = types.SimpleNamespace(  # type: ignore[attr-defined]
            stdout=[json.dumps(line).encode() + b"\n" for line in lines], wait=lambda: 0
        )
        self.connector.read_stream(session)  # type: ignore[arg-type]
        return session.overage_shown  # type: ignore[attr-defined,no-any-return]

    def test_a_turn_report_that_credits_may_cover_a_request_ends_a_no_overage_turn(self) -> None:
        for info in (
            {"status": "allowed", "overageStatus": "allowed"},
            {"status": "allowed_warning", "overageStatus": "allowed_warning"},
            {"status": "rejected", "isUsingOverage": True},
            {"status": "allowed", "overageInUse": True},
        ):
            with self.subTest(info=info):
                self.read_usage({"is_enabled": False})
                shown = self.stream(info, no_overage=True)
                shown.assert_called_once_with()
                self.assertIs(self.connector.overage()[0], True)  # type: ignore[index]

    def test_a_turn_report_that_credits_are_refused_changes_nothing(self) -> None:
        self.read_usage({"is_enabled": False})
        for info in (
            {"status": "allowed"},
            {"status": "rejected", "overageStatus": "rejected", "overageDisabledReason": "out_of_credits"},
            {"status": "allowed", "isUsingOverage": False},
        ):
            with self.subTest(info=info):
                self.stream(info, no_overage=True).assert_not_called()
                self.assertIs(self.connector.overage()[0], False)  # type: ignore[index]


def setUpModule() -> None:
    """A usage reading also reads the sign-in's expiry with the system's `security`. Here a program that knows no
    sign-in stands in for it, so no test reads the real one."""
    patcher = mock.patch.dict(os.environ, {f"{provider_core.ENV_PREFIX}_SECURITY": "/usr/bin/false"})
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


class SignInGuardTest(unittest.TestCase):
    def test_no_test_here_asks_the_systems_security_program(self) -> None:
        self.assertEqual(str(provider_core.security_program()), "/usr/bin/false")


class ClientNameTest(unittest.TestCase):
    def test_claude_code_gets_the_bridges_own_name_and_version_the_way_the_sdk_documents(self) -> None:
        version = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))["version"]
        with mock.patch.dict(os.environ, {"CLAUDE_AGENT_SDK_CLIENT_APP": "another-app/9"}):
            env = claude_connector.native_env({"env": {}}, False, tool_wait=60)
        self.assertEqual(env.get("CLAUDE_AGENT_SDK_CLIENT_APP"), f"pi-claude-sub/{version}")

    def test_the_entrypoint_is_the_bridges_own_name_and_never_another_clients(self) -> None:
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "cli"}):
            env = claude_connector.native_env({"env": {}}, False, tool_wait=60)
        self.assertEqual(env.get("CLAUDE_CODE_ENTRYPOINT"), "pi-claude-sub")


class PaidUseTest(unittest.TestCase):
    """Which models would run on paid credits now, from the reports and readings Claude Code gives."""

    MODELS = ("claude-fable-5-2", "claude-opus-5-5", "claude-haiku-5-5")
    MEMBER = "00000000-0000-4000-8000-000000000001"
    OTHER = "00000000-0000-4000-8000-000000000009"

    def setUp(self) -> None:
        folder = temp_folder(self, "paid-use-")
        self.home = temp_folder(self, "paid-use-home-")
        self.sign_in(self.MEMBER)
        for target, value in (("state_dir", folder), ("account_home", self.home)):
            patcher = mock.patch.object(provider_core, target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.connector = claude_connector.ClaudeConnector()
        self.reset = int(time.time()) + 3600
        self.reset_text = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.reset))

    def sign_in(self, member: str) -> None:
        (self.home / ".claude.json").write_text(json.dumps({"oauthAccount": {"accountUuid": member}}))

    def report(self, model: str, **changes: Any) -> mock.Mock:
        """Claude Code's report that a request for `model` ran on credits past the weekly limit, with `changes`."""
        info = {
            "status": "rejected",
            "rateLimitType": "seven_day",
            "resetsAt": self.reset,
            "overageStatus": "allowed",
            "isUsingOverage": True,
            "overageInUse": True,
            **changes,
        }
        session = TurnSession(None)
        session.requested = model
        session.overage_shown = mock.Mock()  # type: ignore[attr-defined]
        shown = mock.Mock()
        session.paid_use_shown = shown  # type: ignore[method-assign]
        line = json.dumps({"type": "rate_limit_event", "rate_limit_info": info}).encode() + b"\n"
        session.proc = types.SimpleNamespace(stdout=[line], wait=lambda: 0)  # type: ignore[attr-defined]
        self.connector.read_stream(session)  # type: ignore[arg-type]
        return shown

    def answer(self, weekly: float, fable: float = 10, credits: bool | None = True) -> dict[str, Any]:
        """A usage probe's answer; with `credits` None it says nothing of credits."""
        reset = self.reset_text
        answer: dict[str, Any] = {
            "rate_limits_available": True,
            "subscription_type": "max",
            "rate_limits": {
                "five_hour": {"utilization": 10, "resets_at": reset},
                "seven_day": {"utilization": weekly, "resets_at": reset},
                "model_scoped": [{"display_name": "Fable", "utilization": fable, "resets_at": reset}],
                "extra_usage": {"is_enabled": credits},
            },
        }
        if credits is None:
            del answer["rate_limits"]["extra_usage"]
        return answer

    def read_usage(
        self,
        weekly: float,
        *,
        fable: float = 10,
        credits: bool | None = True,
        models: tuple[str, ...] = MODELS,
        during: Callable[[], object] = lambda: None,
        proof: bool = False,
    ) -> None:
        """One usage reading, or the account proof's own, with `during` run after the probe has answered."""

        def probe(_what: str) -> dict[str, Any]:
            answer = self.answer(weekly, fable, credits)
            during()
            return answer

        with (
            mock.patch.object(self.connector, "probe", side_effect=probe),
            mock.patch.object(self.connector, "models", return_value=models),
        ):
            if proof:
                self.connector.subscription_account()
            else:
                self.connector.usage()

    def stopped(self) -> list[str]:
        return [model for model in self.MODELS if self.connector.paid_use(model) is not None]

    def test_a_turn_that_ran_on_credits_past_the_weekly_limit_stops_every_model(self) -> None:
        spent = {"limit": "weekly limit", "resetAt": self.reset_text}
        self.report("claude-opus-5-5").assert_called_once_with(spent)
        self.assertEqual(self.connector.paid_use("claude-haiku-5-5"), spent)
        self.assertEqual(self.stopped(), list(self.MODELS))

    def test_a_limit_of_one_model_family_stops_only_that_family(self) -> None:
        self.report("claude-fable-5-2", rateLimitType="seven_day_overage_included")
        self.assertEqual(self.stopped(), ["claude-fable-5-2"])
        self.assertEqual(self.connector.paid_use("fable"), {"limit": "weekly Fable limit", "resetAt": self.reset_text})

    def test_a_turn_within_the_plan_stops_nothing(self) -> None:
        self.report("claude-opus-5-5", status="allowed", isUsingOverage=False, overageInUse=False).assert_not_called()
        self.assertEqual(self.stopped(), [])

    def test_the_stop_ends_when_the_limit_resets(self) -> None:
        self.report("claude-opus-5-5")
        with mock.patch.object(time, "time", return_value=self.reset + 1.0):
            self.assertEqual(self.stopped(), [])

    def test_the_stop_holds_only_for_the_account_that_ran_out(self) -> None:
        self.report("claude-opus-5-5")
        self.sign_in(self.OTHER)
        self.assertEqual(self.stopped(), [])

    def test_a_reading_with_plan_left_ends_the_stop(self) -> None:
        self.report("claude-opus-5-5")
        self.assertEqual(self.stopped(), list(self.MODELS))
        self.read_usage(weekly=5)
        self.assertEqual(self.stopped(), [])

    def test_a_reading_of_a_used_up_plan_with_credits_on_stops_before_anything_is_charged(self) -> None:
        self.read_usage(weekly=100)
        self.assertEqual(self.stopped(), list(self.MODELS))
        self.read_usage(weekly=40, fable=100)
        self.assertEqual(self.stopped(), ["claude-fable-5-2"])

    def test_a_reading_that_says_nothing_of_credits_keeps_the_stop(self) -> None:
        self.report("claude-opus-5-5")
        self.read_usage(weekly=100, credits=None)
        self.assertEqual(self.stopped(), list(self.MODELS))
        self.read_usage(weekly=5, credits=None)
        self.assertEqual(self.stopped(), [], "allowance left ends it, whatever is said of credits")

    def test_two_used_up_limits_each_hold_until_their_own_reset(self) -> None:
        self.report("claude-opus-5-5", resetsAt=self.reset + 86_400)
        self.report("claude-opus-5-5", rateLimitType="five_hour")
        self.assertEqual(self.stopped(), list(self.MODELS))
        with mock.patch.object(time, "time", return_value=self.reset + 1.0):
            spent = self.connector.paid_use("claude-opus-5-5")
            self.assertEqual(
                (spent or {}).get("limit"), "weekly limit", "the 5-hour limit is free again, the week is not"
            )

    def test_a_used_up_limit_stops_requests_while_the_account_cannot_be_read(self) -> None:
        account = self.home / ".claude.json"
        account.unlink()
        self.report("claude-opus-5-5")
        self.assertEqual(self.stopped(), list(self.MODELS), "saved without an account")
        self.sign_in(self.MEMBER)
        self.assertEqual(self.stopped(), list(self.MODELS), "it may be this account's")
        self.read_usage(weekly=40)
        self.assertEqual(self.stopped(), [], "a reading with allowance left ends it")
        self.report("claude-opus-5-5")
        account.write_text("{")
        self.assertEqual(self.stopped(), list(self.MODELS), "saved for an account, which cannot be read now")

    def test_a_reading_ends_the_stop_while_the_account_cannot_be_read(self) -> None:
        self.report("claude-opus-5-5")
        (self.home / ".claude.json").unlink()
        self.assertEqual(self.stopped(), list(self.MODELS))
        self.read_usage(weekly=40)
        self.assertEqual(self.stopped(), [], "the reading is of the account that answers now")

    def test_a_limit_saved_without_an_account_does_not_stay_with_the_next_one(self) -> None:
        (self.home / ".claude.json").unlink()
        self.report("claude-opus-5-5")
        self.sign_in(self.OTHER)
        self.read_usage(weekly=40)
        self.assertEqual(self.stopped(), [])

    def test_a_limit_without_an_account_or_a_reset_time_holds_an_hour(self) -> None:
        (self.home / ".claude.json").unlink()
        self.report("claude-opus-5-5", resetsAt=None)
        self.assertEqual(self.stopped(), list(self.MODELS))
        with mock.patch.object(time, "time", return_value=time.time() + 3601):
            self.assertEqual(self.stopped(), [])

    def test_a_used_up_bucket_stops_its_family_before_the_model_list_is_known(self) -> None:
        self.read_usage(weekly=40, fable=100, models=("fable", "opus", "sonnet", "haiku"))
        self.assertIsNotNone(self.connector.paid_use("fable"))
        self.assertEqual(self.stopped(), ["claude-fable-5-2"])

    def test_the_account_proofs_own_reading_sets_and_ends_the_stop(self) -> None:
        self.read_usage(weekly=100, proof=True)
        self.assertEqual(self.stopped(), list(self.MODELS))
        self.read_usage(weekly=5, proof=True)
        self.assertEqual(self.stopped(), [])

    def test_a_reading_that_began_before_a_paid_turn_does_not_end_its_stop(self) -> None:
        self.read_usage(weekly=5, during=lambda: self.report("claude-opus-5-5"))
        self.assertEqual(self.stopped(), list(self.MODELS))

    def test_a_reading_that_began_before_the_latest_one_changes_nothing(self) -> None:
        self.read_usage(weekly=100, during=lambda: self.read_usage(weekly=5))
        self.assertEqual(self.stopped(), [])

    def test_a_report_that_names_no_limit_holds_until_a_reading_shows_room_in_every_limit(self) -> None:
        self.report("claude-fable-5-2", rateLimitType="overage")
        self.read_usage(weekly=5, credits=None)
        self.assertEqual(self.stopped(), ["claude-fable-5-2"], "a partial reading leaves the unnamed limit open")
        self.read_usage(weekly=5)
        self.assertEqual(self.stopped(), [])

    def test_a_reading_that_shows_which_limit_is_used_up_replaces_a_report_that_named_none(self) -> None:
        self.report("claude-fable-5-2", rateLimitType="overage")
        self.read_usage(weekly=100)
        self.assertEqual(
            self.connector.paid_use("claude-fable-5-2"), {"limit": "weekly limit", "resetAt": self.reset_text}
        )
        with mock.patch.object(time, "time", return_value=self.reset + 0.001):
            self.assertEqual(self.stopped(), [], "nothing holds a request once that limit has reset")

    def test_a_report_waits_for_another_process_that_holds_the_record(self) -> None:
        with (provider_core.state_dir() / claude_connector.PAID_USE_LOCK_FILE).open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            turn = threading.Thread(target=self.report, args=("claude-opus-5-5",), daemon=True)
            turn.start()
            turn.join(0.3)
            self.assertEqual(self.stopped(), [], "nothing is written while another process holds it")
            fcntl.flock(held, fcntl.LOCK_UN)
            turn.join(10)
        self.assertEqual(self.stopped(), list(self.MODELS))

    def test_the_receipt_holds_the_report_that_stopped_the_turn(self) -> None:
        seen: list[object] = []
        session = TurnSession(None)
        session.overage_shown = mock.Mock()  # type: ignore[attr-defined]

        def shown(_spent: dict[str, Any]) -> bool:
            seen.append(session.receipt.get("rate_limit"))
            return False

        session.paid_use_shown = shown  # type: ignore[method-assign]
        info = {"status": "rejected", "rateLimitType": "seven_day", "isUsingOverage": True}
        line = json.dumps({"type": "rate_limit_event", "rate_limit_info": info}).encode() + b"\n"
        session.proc = types.SimpleNamespace(stdout=[line], wait=lambda: 0)  # type: ignore[attr-defined]
        self.connector.read_stream(session)  # type: ignore[arg-type]
        self.assertEqual(seen, [info], "recorded before the stop is reserved")

    def test_a_used_up_plan_with_credits_off_is_left_to_claude_codes_own_refusal(self) -> None:
        self.read_usage(weekly=100, credits=False)
        self.assertEqual(self.stopped(), [])


class ExtraUsageTest(unittest.TestCase):
    """`extraUsage` says what the last report showed of the account's usage credits: True when a request ran on them,
    False when Claude Code refused them, and absent when the bridge does not know."""

    MODELS = ("claude-opus-5-5", "claude-sonnet-5-5")

    def setUp(self) -> None:
        folder = temp_folder(self, "extra-usage-")
        patcher = mock.patch.object(provider_core, "state_dir", return_value=folder)
        patcher.start()
        self.addCleanup(patcher.stop)

    def reading(self, five_hour: float = 100) -> dict[str, Any]:
        """The usage reading for an answer whose 5-hour window is at `five_hour` percent."""
        answer = {
            "rate_limits_available": True,
            "subscription_type": "max",
            "rate_limits": {
                "five_hour": {"utilization": five_hour, "resets_at": "2026-11-12T22:00:00Z"},
                "seven_day": {"utilization": 40, "resets_at": "2026-11-16T00:00:00Z"},
            },
        }
        connector = claude_connector.ClaudeConnector()
        with (
            mock.patch.object(connector, "probe", return_value=answer),
            mock.patch.object(connector, "models", return_value=self.MODELS),
        ):
            return connector.usage()

    def test_a_request_that_ran_on_credits_says_they_are_on(self) -> None:
        claude_connector.note_extra_usage({"status": "allowed", "isUsingOverage": True})
        reading = self.reading()
        self.assertIs(reading["extraUsage"], True)
        self.assertTrue(all(pool["extraUsage"] is True for pool in reading["pools"]))
        claude_connector.note_extra_usage({"status": "allowed", "overageInUse": True}, now=5000.0)
        self.assertIs(claude_connector.extra_usage_now(now=5001.0), True)

    def test_a_refusal_of_credits_says_they_are_off(self) -> None:
        for reason in ("out_of_credits", "org_level_disabled", "overage_not_provisioned", None):
            with self.subTest(reason=reason):
                info = {"status": "rejected", "rateLimitType": "five_hour", "overageStatus": "rejected"}
                if reason:
                    info["overageDisabledReason"] = reason
                claude_connector.note_extra_usage(info)
                reading = self.reading()
                self.assertIs(reading["extraUsage"], False)
                self.assertTrue(all(pool["extraUsage"] is False for pool in reading["pools"]))

    def test_nothing_known_leaves_the_field_out(self) -> None:
        reading = self.reading(five_hour=20)
        self.assertNotIn("extraUsage", reading)
        self.assertTrue(all("extraUsage" not in pool for pool in reading["pools"]))

    def test_a_limit_just_reached_with_nothing_known_leaves_the_field_out(self) -> None:
        # The report that the 5-hour limit is used up says nothing of credits: the bridge does not know yet.
        claude_connector.note_extra_usage({"status": "rejected", "rateLimitType": "five_hour", "isUsingOverage": False})
        reading = self.reading(five_hour=100)
        self.assertEqual(reading["pools"][0]["windows"][0]["usedPercent"], 100.0)
        self.assertNotIn("extraUsage", reading)
        self.assertTrue(all("extraUsage" not in pool for pool in reading["pools"]))

    def test_a_failed_check_of_credits_says_nothing(self) -> None:
        claude_connector.note_extra_usage({"isUsingOverage": True}, now=1000.0)
        claude_connector.note_extra_usage(
            {"status": "rejected", "overageStatus": "rejected", "overageDisabledReason": "fetch_error"}, now=1001.0
        )
        self.assertIs(claude_connector.extra_usage_now(now=1002.0), True)

    def test_a_report_that_says_nothing_of_credits_changes_nothing(self) -> None:
        claude_connector.note_extra_usage({"overageStatus": "rejected"}, now=1000.0)
        claude_connector.note_extra_usage({"status": "allowed", "isUsingOverage": False}, now=1001.0)
        claude_connector.note_extra_usage({"status": "allowed"}, now=1002.0)
        self.assertIs(claude_connector.extra_usage_now(now=1003.0), False)

    def test_what_is_known_holds_until_the_limit_resets(self) -> None:
        self.assertIsNone(claude_connector.extra_usage_now())
        reset = 1_794_434_400
        claude_connector.note_extra_usage({"status": "allowed", "isUsingOverage": True, "resetsAt": reset})
        self.assertIs(claude_connector.extra_usage_now(now=reset - 60), True)
        self.assertIsNone(claude_connector.extra_usage_now(now=reset + 1))
        claude_connector.note_extra_usage({"status": "rejected", "overageStatus": "rejected", "resetsAt": reset})
        self.assertIs(claude_connector.extra_usage_now(now=reset - 60), False)
        self.assertIsNone(claude_connector.extra_usage_now(now=reset + 1))

    def test_without_a_reset_time_what_is_known_holds_an_hour(self) -> None:
        claude_connector.note_extra_usage({"isUsingOverage": True}, now=1000.0)
        self.assertIs(claude_connector.extra_usage_now(now=1000.0 + 3500), True)
        self.assertIsNone(claude_connector.extra_usage_now(now=1000.0 + 3700))

    def test_marking_copies_the_reading(self) -> None:
        usage = {"rate_limits": {"seven_day": {"utilization": 100, "resets_at": None}}}
        reading = {"rows": [], "pools": claude_connector.usage_pools(usage, ["claude-opus-5-5"])}
        for credits in (True, False):
            marked = claude_connector.mark_extra_usage(reading, credits)
            self.assertIs(marked["extraUsage"], credits)
            self.assertTrue(all(pool["extraUsage"] is credits for pool in marked["pools"]))
        unknown = claude_connector.mark_extra_usage(reading, None)
        self.assertNotIn("extraUsage", unknown)
        self.assertTrue(all("extraUsage" not in pool for pool in unknown["pools"]))
        self.assertTrue(all("extraUsage" not in pool for pool in reading["pools"]), "the input is not changed")


class MissingClaudeTest(unittest.TestCase):
    def test_a_missing_claude_code_is_an_error_neither_pi_nor_its_client_retries(self) -> None:
        folder = str(temp_folder(self, "connector-"))
        with contextlib.ExitStack() as stack:
            stack.enter_context(
                mock.patch.dict(os.environ, {claude_connector.CLAUDE_ENV: f"{folder}/none", "HOME": folder})
            )
            stack.enter_context(mock.patch("shutil.which", return_value=None))
            caught = stack.enter_context(self.assertRaises(provider_core.ProviderError))
            claude_connector.find_claude()
        self.assertEqual(caught.exception.status, 424)
        self.assertFalse(pi_retries(f"{caught.exception.status} {caught.exception}"))


class ConfiguredClaudeTest(unittest.TestCase):
    def test_a_configured_path_that_is_not_an_executable_is_an_error_not_a_fall_back_to_path(self) -> None:
        folder = str(temp_folder(self, "connector-"))
        on_path = Path(folder) / "claude"
        on_path.write_text("#!/bin/sh\n")
        on_path.chmod(0o755)
        plain = Path(folder) / "plain"
        plain.write_text("#!/bin/sh\n")
        plain.chmod(0o644)
        for configured in ("", "   ", f"{folder}/none", "relative/claude", folder, str(plain)):
            with self.subTest(configured=configured), contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.dict(os.environ, {claude_connector.CLAUDE_ENV: configured}))
                stack.enter_context(mock.patch("shutil.which", return_value=str(on_path)))
                caught = stack.enter_context(self.assertRaises(provider_core.ProviderError))
                claude_connector.find_claude()
            self.assertIn(claude_connector.CLAUDE_ENV, str(caught.exception))
            self.assertEqual(caught.exception.status, 424)
        with mock.patch.dict(os.environ, {claude_connector.CLAUDE_ENV: str(on_path)}):
            self.assertEqual(claude_connector.find_claude(), on_path)

    def test_an_absent_variable_finds_claude_code_on_path(self) -> None:
        folder = str(temp_folder(self, "connector-"))
        on_path = Path(folder) / "claude"
        on_path.write_text("#!/bin/sh\nexit 1\n")
        on_path.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": folder}), mock.patch.dict(os.environ):
            os.environ.pop(claude_connector.CLAUDE_ENV, None)
            self.assertEqual(claude_connector.find_claude(), on_path)


class VersionTest(unittest.TestCase):
    def test_claude_codes_version_is_asked_once_per_installed_file_not_per_request(self) -> None:
        folder = str(temp_folder(self, "connector-"))
        exe = Path(folder) / "claude"
        calls = Path(folder) / "calls"
        exe.write_text(f"#!/bin/sh\necho x >> {calls}\necho '2.1.0 (Claude Code)'\n")
        exe.chmod(0o755)
        self.assertEqual([claude_connector.claude_version(exe) for _ in range(3)], ["2.1.0"] * 3)
        self.assertEqual(len(calls.read_text().splitlines()), 1)
        exe.write_text(f"#!/bin/sh\necho x >> {calls}\necho '2.2.0 (Claude Code)'\n")
        os.utime(exe, (time.time() + 5, time.time() + 5))
        self.assertEqual(claude_connector.claude_version(exe), "2.2.0", "an update is asked again")


class RetryTest(unittest.TestCase):
    """Claude Code retries a refused request up to ten times over minutes, and Pi shows each retry as a notice. A
    refused sign-in or a used-up allowance cannot pass by waiting, so the turn ends at once instead."""

    @staticmethod
    def failure(session: TurnSession) -> tuple[str, dict[str, str]]:
        item = session.queue.get_nowait()
        assert isinstance(item, tuple)
        return str(item[0]), dict(item[1])

    def retry(self, session: TurnSession, attempt: int, error: str, status: int) -> None:
        event = {
            "type": "system",
            "subtype": "api_retry",
            "attempt": attempt,
            "max_retries": 10,
            "retry_delay_ms": 1000,
            "error_status": status,
            "error": error,
        }
        claude_connector.ClaudeConnector().api_retry(session, event)  # type: ignore[arg-type]

    def test_a_sign_in_refused_again_after_claude_codes_own_renewal_ends_the_turn(self) -> None:
        session = TurnSession(None)
        self.retry(session, 1, "authentication_failed", 401)
        kind, _progress = self.failure(session)
        self.assertEqual(kind, "progress", "the first retry follows Claude Code's own sign-in renewal")
        self.retry(session, 2, "authentication_failed", 401)
        kind, failure = self.failure(session)
        self.assertEqual(kind, "fail")
        self.assertEqual(failure["outcome"], "auth-failed")
        self.assertIn("/login", failure["message"])
        self.assertFalse(pi_retries(failure["message"]))

    def test_a_retry_of_a_used_up_allowance_ends_the_turn_as_quota_exceeded(self) -> None:
        session = TurnSession("rejected")
        self.retry(session, 1, "rate_limit", 429)
        _kind, failure = self.failure(session)
        self.assertEqual(failure["outcome"], "usage-limit")
        self.assertFalse(pi_retries(failure["message"]))

    def test_a_passing_overload_is_left_to_claude_codes_retries_and_recorded(self) -> None:
        session = TurnSession("allowed")
        for attempt in (1, 2, 3):
            self.retry(session, attempt, "server_error", 529)
        items = []
        while not session.queue.empty():
            items.append(session.queue.get_nowait())
        self.assertEqual([i[0] for i in items], ["progress"] * 3)  # type: ignore[index]
        self.assertEqual(items[2][1]["attempt"], 3)  # type: ignore[index]
        self.assertEqual(items[2][1]["max_retries"], 10)  # type: ignore[index]
        self.assertEqual(len(session.receipt["api_retries"]), 3)  # type: ignore[arg-type]


# A stand-in for the Node worker: it logs every line it is sent and answers a queued user message with the
# command_lifecycle state named in FAKE_ACK ("" for no answer), after FAKE_ACK_DELAY seconds.
FAKE_WORKER = """
import json, os, sys, time
log = open(os.environ["FAKE_LOG"], "a")
for line in sys.stdin:
    log.write(line); log.flush()
    message = json.loads(line)
    if message.get("type") == "user" and message.get("priority") == "next" and os.environ.get("FAKE_ACK"):
        time.sleep(float(os.environ.get("FAKE_ACK_DELAY", "0")))
        print(json.dumps({"type": "command_lifecycle", "command_uuid": message["uuid"],
                          "state": os.environ["FAKE_ACK"]}), flush=True)
"""


class WorkerSession:
    """The parts of a live session that steering and stopping touch, with the fake worker as its process."""

    def __init__(self, folder: Path, ack: str, delay: float = 0.0) -> None:
        self.lock = threading.RLock()
        self.stdin_lock = threading.Lock()
        self.receipt: dict[str, object] = {}
        self.extra: dict[str, object] = {}
        self.queue: queue.Queue[object] = queue.Queue()
        self.log = folder / "worker.log"
        script = folder / "fake_worker.py"
        script.write_text(FAKE_WORKER)
        env = {**os.environ, "FAKE_LOG": str(self.log), "FAKE_ACK": ack, "FAKE_ACK_DELAY": str(delay)}
        self.proc = subprocess.Popen(
            [sys.executable, str(script)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env
        )

    def sent(self) -> list[dict[str, object]]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]


class WorkerTestCase(unittest.TestCase):
    def folder(self) -> Path:
        path = temp_folder(self, "cw-")
        return path


class SteeringTest(WorkerTestCase):
    """A steering message is queued on the native, and the held calls are answered only once Claude Code says
    it took the message in. Anything else fails the request and sends nothing again."""

    def session(self, ack: str, delay: float = 0.0) -> tuple[claude_connector.ClaudeConnector, WorkerSession]:
        folder = self.folder()
        session = WorkerSession(folder, ack, delay)
        self.addCleanup(session.proc.wait)
        self.addCleanup(session.proc.kill)
        connector = claude_connector.ClaudeConnector()
        threading.Thread(target=connector.read_stream, args=(session,), daemon=True).start()
        return connector, session

    def test_a_taken_steering_message_returns_only_after_the_acknowledgement_and_goes_first_in_line(self) -> None:
        connector, session = self.session("queued", delay=0.5)
        started = time.monotonic()
        answer = connector.send_steer(session, "also check the tests")  # type: ignore[arg-type]
        self.assertGreaterEqual(time.monotonic() - started, 0.5)
        self.assertEqual(answer["acknowledged"], "queued")
        (sent,) = session.sent()
        self.assertEqual(
            (sent["type"], sent["text"], sent["priority"], sent["uuid"]),
            ("user", "also check the tests", "next", answer["uuid"]),
        )

    def test_no_acknowledgement_fails_the_request_once_and_sends_nothing_again(self) -> None:
        connector, session = self.session("")
        with mock.patch.object(claude_connector, "STEER_ACK_SECONDS", 0.3), self.assertRaises(ProviderError) as raised:
            connector.send_steer(session, "late")  # type: ignore[arg-type]
        self.assertEqual(raised.exception.status, 409)
        self.assertIn("no answer", str(raised.exception))
        self.assertEqual(len(session.sent()), 1)

    def test_a_refused_steering_message_fails_the_request(self) -> None:
        connector, session = self.session("rejected")
        with self.assertRaises(ProviderError) as raised:
            connector.send_steer(session, "refused")  # type: ignore[arg-type]
        self.assertEqual(raised.exception.status, 409)
        self.assertIn("rejected", str(raised.exception))

    def test_a_failed_steering_message_stops_claude_code_before_the_held_calls_are_released(self) -> None:
        self.assertIn("steering-failed", claude_connector.ClaudeConnector.stop_before_release)
        connector, session = self.session("")
        connector.stop_process(session, "steering-failed")  # type: ignore[arg-type]
        self.assertEqual([m["type"] for m in session.sent()], ["interrupt", "close"])


class AnsweringSession(WorkerSession):
    """A held session for the core's `Session.answer`: one held call, the fake worker as Claude Code, and the
    bridge connection replaced by a list of what reached it, each with the time it arrived."""

    def __init__(self, folder: Path, connector: claude_connector.ClaudeConnector, ack: str, delay: float) -> None:
        super().__init__(folder, ack, delay)
        self.connector = connector
        self.turns = 0
        self.state = "held"
        self.ending = None
        self.bridge_error = None
        self.continuation_ids = {"toolu_1"}
        self.last_activity = 0.0
        self.calls: dict[str, object] = {"toolu_1": {"call_id": "call-1"}}
        self.emitted = ["toolu_1"]
        self.call_ids = {"toolu_1"}
        self.seen = {"toolu_1"}
        self.released: list[tuple[float, dict[str, object]]] = []
        self.closed = False
        self.closed_outcomes: list[str] = []
        self.answer = types.MethodType(provider_core.Session.answer, self)
        self._require_answering = types.MethodType(provider_core.Session._require_answering, self)
        self._close_request_error = types.MethodType(provider_core.Session._close_request_error, self)
        self._result_content = types.MethodType(provider_core.Session._result_content, self)

    def image_text(self, _block: object) -> Any:
        return ""

    def _send_answer(self, message: dict[str, object], tool_id: str) -> None:
        self.released.append((time.monotonic(), message))
        with self.lock:
            self.calls.pop(tool_id, None)
            self.emitted.remove(tool_id)
            self.call_ids.discard(tool_id)
            self.seen.discard(tool_id)

    def close(self, outcome: str, _error: object = None) -> bool:
        first = not self.closed
        self.closed = True
        self.closed_outcomes.append(outcome)
        if outcome in self.connector.stop_before_release:
            self.connector.stop_process(self, outcome)  # type: ignore[arg-type]
        return first


class SteeringAnswerTest(WorkerTestCase):
    """Steering through the core's `Session.answer`, the path a request with Pi's tool results and a steering
    message takes: the message reaches Claude Code and is confirmed before the results are released, and an
    unconfirmed message leaves the held call unanswered and stops Claude Code."""

    RESULT: ClassVar[list[dict[str, object]]] = [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "B"}]

    def session(self, ack: str, delay: float = 0.0) -> AnsweringSession:
        connector = claude_connector.ClaudeConnector()
        session = AnsweringSession(self.folder(), connector, ack, delay)
        self.addCleanup(session.proc.wait)
        self.addCleanup(session.proc.kill)
        threading.Thread(target=connector.read_stream, args=(session,), daemon=True).start()
        return session

    def test_the_results_are_released_only_after_claude_code_confirms_the_steering_message(self) -> None:
        session = self.session("queued", delay=0.5)
        started = time.monotonic()
        session.answer(self.RESULT, "also check the tests")
        (steer,) = session.sent()
        self.assertEqual((steer["type"], steer["priority"]), ("user", "next"))
        (released_at, reply) = session.released[0]
        self.assertGreaterEqual(released_at - started, 0.5, "the result waited for the confirmation")
        self.assertEqual((reply["type"], reply["call_id"]), ("result", "call-1"))
        self.assertEqual((session.state, session.calls, session.closed_outcomes), ("running", {}, []))

    def test_an_unconfirmed_steering_message_leaves_the_held_call_unanswered_and_stops_claude_code(self) -> None:
        for ack in ("", "rejected"):
            with self.subTest(ack=ack or "no answer"):
                session = self.session(ack)
                waits = mock.patch.object(claude_connector, "STEER_ACK_SECONDS", 0.3)
                with waits, self.assertRaises(ProviderError) as raised:
                    session.answer(self.RESULT, "late")
                self.assertEqual(session.released, [])
                # The request that answers ends the session with the failure's outcome.
                session._close_request_error(raised.exception.outcome, str(raised.exception))
                self.assertEqual(session.closed_outcomes, ["steering-failed"])
                self.assertEqual([m["type"] for m in session.sent()], ["user", "interrupt", "close"])
                self.assertIn("toolu_1", session.calls)


class ShutdownTest(WorkerTestCase):
    def test_stopping_the_endpoint_interrupts_claude_code_before_the_held_calls_are_released(self) -> None:
        self.assertIn("endpoint-stopped", claude_connector.ClaudeConnector.stop_before_release)
        folder = self.folder()
        session = WorkerSession(folder, "")
        self.addCleanup(session.proc.wait)
        self.addCleanup(session.proc.kill)
        claude_connector.ClaudeConnector().stop_process(session, "endpoint-stopped")  # type: ignore[arg-type]
        self.assertEqual([m["type"] for m in session.sent()], ["interrupt", "close"])
        self.assertIsNotNone(session.proc.poll(), "the worker is stopped before the calls are released")


class NativeGroupTest(unittest.TestCase):
    """Ending the native's group waits until none of its members runs. A member that has exited and only waits to be
    collected still answers signal 0, but it is not running."""

    def test_a_group_that_holds_only_a_zombie_is_not_running_and_a_running_one_is(self) -> None:
        # A parent outside the group makes a child that leads its own group and exits at once. The parent never
        # collects it, so the group holds only a zombie until the parent ends.
        parent = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import os,time\npid=os.fork()\nif pid==0:\n os.setpgid(0,0)\n os._exit(0)\nprint(pid,flush=True)\n"
                "time.sleep(60)",
            ],
            stdout=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(parent.wait)
        self.addCleanup(parent.kill)
        assert parent.stdout is not None
        self.addCleanup(parent.stdout.close)
        zombie = int(parent.stdout.readline())
        while not process_state(zombie).startswith("Z"):
            time.sleep(0.01)
        self.assertFalse(claude_connector.pid_alive(zombie), "a zombie is not running")
        self.assertFalse(claude_connector.group_alive(zombie), "a group of zombies is not running")
        self.assertTrue(claude_connector.end_group(zombie), "a group of zombies counts as ended")
        running = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
        self.addCleanup(running.wait)
        self.addCleanup(running.kill)
        self.assertTrue(claude_connector.pid_alive(running.pid))
        self.assertTrue(claude_connector.group_alive(running.pid))


class ClaudeProjectTest(unittest.TestCase):
    def setUp(self) -> None:
        self.home = temp_folder(self, "claude-home-")
        self.cwd = temp_folder(self, "claude-cwd-")

    def test_a_preexisting_project_is_neither_claimed_nor_removed(self) -> None:
        projects = self.home / ".claude" / "projects"
        prior = projects / claude_connector.claude_project_name(self.cwd)
        prior.mkdir(parents=True)
        transcript = prior / "existing.jsonl"
        transcript.write_text("record")
        with self.assertRaises(FileExistsError):
            claude_connector.ClaudeProject.reserve(self.home, self.cwd)
        self.assertEqual(transcript.read_text(), "record")

    def test_cleanup_never_follows_links_or_removes_a_replacement_project(self) -> None:
        project = claude_connector.ClaudeProject.reserve(self.home, self.cwd)
        outside = self.home / "outside"
        outside.mkdir()
        sentinel = outside / "saved.jsonl"
        sentinel.write_text("record")
        original = project.path.with_name("moved-project")
        try:
            (project.path / "link").symlink_to(outside, target_is_directory=True)
            (project.path / "result").write_text("dummy")
            project.path.rename(original)
            project.path.mkdir()
            replacement = project.path / "existing.jsonl"
            replacement.write_text("replacement")
        finally:
            project.finish()
        self.assertEqual(list(original.iterdir()), [])
        self.assertEqual(replacement.read_text(), "replacement")
        self.assertEqual(sentinel.read_text(), "record")

    def test_a_refused_cleanup_thread_leaves_a_marked_project_for_startup(self) -> None:
        project = claude_connector.ClaudeProject.reserve(self.home, self.cwd)
        mark = project.path / claude_connector.PROJECT_MARKER
        spill = project.path / "result.txt"
        spill.write_text("dummy")
        holder = os.dup(project.fd)
        # A second open file description contends with the holder even in this process.
        waiter = os.open(project.path, claude_connector.PROJECT_FLAGS)
        try:
            with (
                mock.patch.object(os, "open", return_value=waiter),
                mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("fixture thread refusal")),
                mock.patch.object(claude_connector, "log") as log,
            ):
                project.release()
            log.assert_called_once()
            self.assertIn("fixture thread refusal", log.call_args.args[0])
            with self.assertRaises(OSError):
                os.fstat(waiter)
            self.assertTrue(mark.is_file())
            self.assertEqual(spill.read_text(), "dummy")
        finally:
            os.close(holder)
            with contextlib.suppress(OSError):
                os.close(waiter)
        claude_connector.ClaudeProject.sweep(self.home)
        self.assertFalse(project.path.exists())

    def test_sweep_keeps_live_and_unmarked_projects_and_rejects_copied_markers(self) -> None:
        project = claude_connector.ClaudeProject.reserve(self.home, self.cwd)
        self.addCleanup(os.close, project.fd)
        marked = project.path / claude_connector.PROJECT_MARKER
        projects = project.path.parent
        unmarked = projects / "unmarked"
        copied = projects / "copied-marker"
        symbolic = projects / "symlink-marker"
        for folder in (unmarked, copied, symbolic):
            folder.mkdir()
            (folder / "saved.jsonl").write_text("record")
        (copied / marked.name).write_bytes(marked.read_bytes())
        (symbolic / marked.name).symlink_to(marked)
        claude_connector.ClaudeProject.sweep(self.home)
        self.assertTrue(marked.is_file(), "a held project is still live")
        for folder in (unmarked, copied, symbolic):
            self.assertEqual((folder / "saved.jsonl").read_text(), "record")


class IsolationReceiptTest(unittest.TestCase):
    def test_the_receipt_says_the_native_keeps_the_users_home_and_config_folder(self) -> None:
        session = mock.Mock(controls={"thinking": {"type": "adaptive"}})
        launch = {"exe": Path("/bin/true"), "env": {}}
        isolation = claude_connector.ClaudeConnector().receipt_fields(session, {}, {}, launch)["isolation"]
        env = claude_connector.native_env(launch, False, tool_wait=60)
        self.assertEqual(env["HOME"], os.path.expanduser("~" + env["USER"]))
        self.assertNotIn("CLAUDE_CONFIG_DIR", env)
        self.assertFalse(isolation["private_home"])
        self.assertFalse(isolation["private_config_dir"])
        self.assertTrue(isolation["private_cwd"])


if __name__ == "__main__":
    unittest.main()


class NativeStderrReceiptTest(unittest.TestCase):
    def test_the_workers_stderr_events_reach_the_receipt(self) -> None:
        connector = claude_connector.ClaudeConnector()
        session = types.SimpleNamespace(extra={}, lock=threading.RLock(), receipt={})
        for text in ("MCP server pi: ", "timed out\n"):
            connector.worker_event(session, {"event": "stderr", "text": text})  # type: ignore[arg-type]
        connector.worker_event(session, {"event": "native-exit", "code": 1, "signal": None})  # type: ignore[arg-type]
        self.assertIn("MCP server pi: timed out", connector.native_stderr(session))  # type: ignore[arg-type]
        self.assertEqual(session.receipt["native_exit"], {"code": 1, "signal": None})


class ThinkingRequiredFolderTest(unittest.TestCase):
    def test_the_remembered_models_live_in_the_endpoints_own_state_folder(self) -> None:
        folder = str(temp_folder(self, "connector-"))
        home, given = Path(folder) / "home", Path(folder) / "given"
        with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=False):
            for name in ("PI_CLAUDE_SUB_STATE_DIR", "XDG_STATE_HOME"):
                os.environ.pop(name, None)
            with mock.patch.dict(provider_core.ACTIVE, {"state_dir": given}):
                self.assertTrue(claude_connector.remember_thinking_required("model-x"))
                self.assertIn("model-x", claude_connector.thinking_required())
        self.assertTrue((given / claude_connector.THINKING_REQUIRED_FILE).exists())
        self.assertFalse(home.exists(), "nothing under HOME")


class OneScrubberTest(unittest.TestCase):
    def setUp(self) -> None:
        from tests.core.credential_shapes import ENV  # noqa: PLC0415

        patcher = mock.patch.dict(os.environ, ENV)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_connectors_error_text_for_pi_and_the_log_removes_every_credential_shape(self) -> None:
        from tests.core.credential_shapes import positions, shapes  # noqa: PLC0415

        for name, (text, mark) in shapes().items():
            for position in positions(text):
                with self.subTest(shape=name, position=position):
                    self.assertNotIn(mark, claude_connector.scrub(f"Claude Code failed: {position}"))

    def test_a_credential_across_each_of_the_connectors_bounds_leaves_no_part(self) -> None:
        """The worker sends its error text whole (up to a large cap); the connector removes credentials first and only
        then cuts to each bound (the reason, the retry note, the error text for Pi)."""
        from tests.core.credential_shapes import shapes  # noqa: PLC0415

        known = "kn0wnOpaque" + "Secret" + "Value"
        for name, (text, mark) in [*shapes().items(), ("a known secret of the launch", (known, known[:8]))]:
            for limit in (20, 40, claude_connector.REASON_CHARS, claude_connector.ERROR_TEXT_CHARS):
                for offset in (1, len(text) // 2, len(text) - 1):
                    with self.subTest(shape=name, limit=limit, offset=offset):
                        raw = "x" * (limit - offset) + text + " then more"
                        self.assertNotIn(mark, claude_connector.scrub(raw, [known], limit=limit))

    def connector_paths(self, text: str, secrets: list[str], chunks: list[str]) -> dict[str, str]:
        """What the connector makes of `text`: its error text at each bound, and the receipt's standard-error tail from
        the worker's stderr events carrying `chunks`."""
        outputs = {
            f"error text cut to {limit}": claude_connector.scrub(text, secrets, limit=limit)
            for limit in (40, claude_connector.REASON_CHARS, claude_connector.ERROR_TEXT_CHARS)
        }
        # A refusal at a limit quotes Claude Code's text after its own words.
        info = {"status": "rejected", "rateLimitType": "five_hour", "overageDisabledReason": "out_of_credits"}
        fields = claude_connector.limit_refusal(claude_connector.rate_limit_info(info))
        refusal = claude_connector.limit_refusal_message(fields, text, secrets)
        outputs["limit refusal as Pi shows it"] = provider_core.one_line(refusal)
        outputs["limit refusal in full"] = refusal
        session = types.SimpleNamespace(extra={"secrets": secrets}, lock=threading.RLock(), receipt={})
        connector = claude_connector.ClaudeConnector()
        with mock.patch.object(provider_core, "_SECRET_VALUES", set()):
            provider_core.register_secrets(secrets)
            for chunk in chunks:
                connector.worker_event(session, {"event": "stderr", "text": chunk})  # type: ignore[arg-type]
            kept = connector.native_stderr(session)  # type: ignore[arg-type]
            outputs["receipt's standard-error tail"] = provider_core.redact_stderr(kept) or ""
        return outputs

    def test_every_corpus_row_leaves_nothing_on_the_connectors_paths(self) -> None:
        from tests.core.credential_shapes import leak_corpus  # noqa: PLC0415

        for row in leak_corpus():
            if row["kind"] == "identity":
                continue
            with self.subTest(row=row["name"]):
                text = row.get("input", "")
                chunks = row.get("chunks") or [line + "\n" for line in text.split("\n")]
                for path, out in self.connector_paths(text, row.get("secrets", []), chunks).items():
                    for gone in row["gone"]:
                        self.assertNotIn(gone, out, path)

    def test_no_planted_secret_survives_the_connectors_paths(self) -> None:
        from tests.core.credential_shapes import PLANTED, planted_samples, survivors  # noqa: PLC0415

        counts = dict.fromkeys(PLANTED, 0)
        for sample in planted_samples(360, seed=7):
            counts[sample["shape"]] += 1
            with mock.patch.dict(os.environ, sample["env"]):
                outputs = self.connector_paths(sample["text"], [], sample["chunks"])
            for path, out in outputs.items():
                self.assertEqual(survivors(sample["secret"], out), [], f"{sample['shape']} on {path}")
        self.assertEqual([name for name, count in counts.items() if count == 0], [], "shapes with no samples")

    def test_the_workers_stderr_in_chunks_keeps_no_credential_without_its_context(self) -> None:
        from tests.core.credential_shapes import shapes  # noqa: PLC0415

        keep = provider_core.NATIVE_STDERR_KEEP_BYTES
        for name, (text, mark) in shapes().items():
            line = f"fatal: {text}\n"
            for offset in (1, len(line) // 2, len(line) - 2):
                with self.subTest(shape=name, offset=offset):
                    whole = "noise\n" * 3000 + line + "z" * (keep - (len(line) - offset))
                    session = types.SimpleNamespace(extra={}, lock=threading.RLock(), receipt={})
                    connector = claude_connector.ClaudeConnector()
                    for at in range(0, len(whole), 1500):
                        event = {"event": "stderr", "text": whole[at : at + 1500]}
                        connector.worker_event(session, event)  # type: ignore[arg-type]
                    kept = session.extra[provider_core.NATIVE_STDERR_KEY]
                    self.assertLessEqual(len(kept), keep)
                    self.assertNotIn(mark, provider_core.redact_stderr(kept) or "")


class ConcurrentCallsTest(unittest.TestCase):
    def test_after_a_call_that_is_not_read_only_claude_code_sends_nothing_more_so_the_response_ends_at_once(
        self,
    ) -> None:
        connector = claude_connector.ClaudeConnector()
        self.assertEqual(provider_core.settle_seconds(["edit"], connector), 0.0)
        self.assertEqual(provider_core.settle_seconds(["read"], connector), provider_core.SETTLE_SECONDS)

    def test_shell_calls_may_run_together_and_the_settings_file_names_the_tools(self) -> None:
        folder = temp_folder(self, "parallel-")
        settings = folder / f"{provider_core.PACKAGE}.json"
        connector = claude_connector.ClaudeConnector()
        with mock.patch.dict(os.environ, {"PI_CODING_AGENT_DIR": str(folder)}):
            self.assertEqual(connector.more_parallel_tools(), {"bash"}, "no settings file")
            for saved, tools in (
                ({"docsTrim": True}, {"bash"}),
                ({"parallelTools": []}, set()),
                ({"parallelTools": ["bash", "web_search"]}, {"bash", "web_search"}),
                ({"parallelTools": "web_search"}, {"bash"}),
                ({"parallelTools": ["web_search", 1]}, {"bash"}),
                ({"parallelTools": None}, {"bash"}),
            ):
                with self.subTest(saved=saved):
                    settings.write_text(json.dumps(saved))
                    self.assertEqual(connector.more_parallel_tools(), tools)

    def test_a_changed_parallel_tools_setting_keeps_what_a_conversation_is_bound_to(self) -> None:
        folder = temp_folder(self, "parallel-")
        settings = folder / f"{provider_core.PACKAGE}.json"
        body = {"model": "claude-haiku-5-5", "tools": TOOLS}
        with mock.patch.dict(os.environ, {"PI_CODING_AGENT_DIR": str(folder)}):
            controls = []
            for tools in ([], ["bash", "edit"]):
                settings.write_text(json.dumps({"parallelTools": tools}))
                controls.append(claude_connector.ClaudeConnector().request_controls(body))
            self.assertEqual(controls[0], controls[1])
            marked = [t["name"] for t in controls[1]["tools"] if "annotations" in t]
            self.assertEqual(marked, ["read", "grep", "find", "ls"], "the marks saved sessions were matched with")


class ImageDeliveryParityTest(WorkerTestCase):
    """Connector payload checks: >12 KiB user-attached and tool-result images serialize inline without truncation."""

    LARGE_PNG: ClassVar[str] = base64.b64encode(
        base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
        )
        + b"\x00" * 16_000
    ).decode("ascii")

    def test_large_user_attached_image_reaches_worker_inline_unchanged(self) -> None:
        connector = claude_connector.ClaudeConnector()
        session = WorkerSession(self.folder(), "")
        self.addCleanup(session.proc.wait)
        self.addCleanup(session.proc.kill)
        message = {
            "role": "user",
            "content": [
                {"type": "text", "text": "Read the code in this image."},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": self.LARGE_PNG}},
            ],
        }
        connector.check_request({"messages": [message]})
        rendered = provider_core.render_prompt(
            [message],
            lambda block: connector.image_text(session, block),  # type: ignore[arg-type]
            connector.replay_tool_name,
        )
        connector.send_turn(session, rendered)  # type: ignore[arg-type]
        deadline = time.monotonic() + 5.0
        while not session.sent() and time.monotonic() < deadline:
            time.sleep(0.01)
        (sent,) = session.sent()
        self.assertEqual(sent["type"], "user")
        self.assertEqual(
            sent["text"],
            [
                {"type": "text", "text": "Read the code in this image.\n"},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": self.LARGE_PNG}},
            ],
        )

    def test_large_tool_result_image_reaches_mcp_reply_inline_unchanged(self) -> None:
        connector = claude_connector.ClaudeConnector()

        class InlineImageAnsweringSession(AnsweringSession):
            def image_text(self, block: object) -> Any:
                return self.connector.image_text(self, block)  # type: ignore[arg-type]

        session = InlineImageAnsweringSession(self.folder(), connector, "", 0.0)
        self.addCleanup(session.proc.wait)
        self.addCleanup(session.proc.kill)
        result_block = {
            "type": "tool_result",
            "tool_use_id": "toolu_1",
            "content": [
                {"type": "text", "text": "Read image file [image/png]"},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": self.LARGE_PNG}},
            ],
        }
        session.answer([result_block])
        self.assertEqual(len(session.released), 1)
        reply = session.released[0][1]
        self.assertEqual(
            reply["content"],
            [
                {"type": "text", "text": "Read image file [image/png]"},
                {"type": "image", "data": self.LARGE_PNG, "mimeType": "image/png"},
            ],
        )


class LoginExpiryAndEndedTest(unittest.TestCase):
    """Claude Code refresh-token expiry and ended-login reporting from macOS Keychain metadata."""

    def fake_security(self, payload: dict[str, Any] | None, *, exit_code: int = 0) -> Path:
        folder = temp_folder(self, "security-")
        program = folder / "security"
        if exit_code != 0:
            body = f"#!/bin/sh\necho 'security: User interaction is not allowed.' >&2\nexit {exit_code}\n"
        else:
            raw = json.dumps(payload)
            body = (
                "#!/bin/sh\n"
                'if [ "$1" = find-generic-password ] && [ "$2" = -s ] && [ "$3" = "Claude Code-credentials" ]; then\n'
                f"  printf '%s\\n' {json.dumps(raw)}\n"
                "  exit 0\n"
                "fi\n"
                "exit 44\n"
            )
        program.write_text(body, encoding="utf-8")
        program.chmod(0o755)
        return program

    def test_read_sign_in_metadata_extracts_expiry_and_login_ended_without_tokens(self) -> None:
        sec = self.fake_security(
            {
                "claudeAiOauth": {
                    "accessToken": "secret-access-token-value",
                    "refreshToken": "secret-refresh-token-value",
                    "refreshTokenExpiresAt": 1800039361464,
                    "loginEnded": "time_limit",
                }
            }
        )
        with mock.patch.dict(os.environ, {"PI_CLAUDE_SUB_SECURITY": str(sec)}):
            meta = claude_connector.read_sign_in_metadata()
        self.assertEqual(meta, {"signInExpiresAt": "2027-01-15T18:56:01Z", "loginEnded": "time_limit"})
        self.assertNotIn("secret", json.dumps(meta))

        locked = self.fake_security(None, exit_code=36)
        with mock.patch.dict(os.environ, {"PI_CLAUDE_SUB_SECURITY": str(locked)}):
            self.assertEqual(claude_connector.read_sign_in_metadata(), {})

    def test_usage_includes_sign_in_expires_at_on_reading_and_pools(self) -> None:
        sec = self.fake_security({"claudeAiOauth": {"refreshTokenExpiresAt": 1800039361464}})
        connector = claude_connector.ClaudeConnector()
        answer = {
            "rate_limits_available": True,
            "subscription_type": "max",
            "account": {"subscription": "max"},
            "rate_limits": {"seven_day": {"utilization": 12.0, "resets_at": "2027-01-01T00:00:00Z"}},
        }
        state = str(temp_folder(self, "state-"))
        with contextlib.ExitStack() as stack:
            stack.enter_context(
                mock.patch.dict(os.environ, {"PI_CLAUDE_SUB_SECURITY": str(sec), "PI_CLAUDE_SUB_STATE_DIR": state})
            )
            stack.enter_context(mock.patch.object(connector, "probe", return_value=answer))
            record = provider_core.collect_usage_record(connector)
        self.assertEqual(record["status"], "available")
        self.assertEqual(record["signInExpiresAt"], "2027-01-15T18:56:01Z")
        self.assertEqual(record["pools"][0]["signInExpiresAt"], "2027-01-15T18:56:01Z")

    def test_probe_with_login_ended_reports_the_real_cause_and_a_command_that_works(self) -> None:
        home = temp_folder(self, "claude-home-")
        (home / ".claude.json").write_text(
            json.dumps(
                {
                    "oauthAccount": {
                        "accountUuid": "11111111-1111-1111-1111-111111111111",
                        "emailAddress": "owner@example.com",
                    }
                }
            ),
            encoding="utf-8",
        )
        sec = self.fake_security(
            {
                "claudeAiOauth": {
                    "refreshTokenExpiresAt": 1797678801000,
                    "loginEnded": "time_limit",
                }
            }
        )
        connector = claude_connector.ClaudeConnector()
        fake_proc = mock.MagicMock()
        fake_proc.poll.return_value = 0
        real_popen = subprocess.Popen

        def selective_popen(argv: list[str], *args: Any, **kwargs: Any) -> Any:
            if argv and argv[0] == "/bin/true":
                return fake_proc
            return real_popen(argv, *args, **kwargs)

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, {"PI_CLAUDE_SUB_SECURITY": str(sec)}))
            stack.enter_context(mock.patch.object(provider_core, "account_home", return_value=home))
            stack.enter_context(
                mock.patch.object(connector, "launch", return_value={"exe": Path("/bin/true"), "env": {}})
            )
            stack.enter_context(mock.patch.object(claude_connector, "check_worker", return_value=Path("/bin/true")))
            stack.enter_context(mock.patch("subprocess.Popen", side_effect=selective_popen))
            stack.enter_context(
                mock.patch.object(
                    claude_connector,
                    "read_probe",
                    side_effect=provider_core.ProviderError(
                        401, "authentication_error", "Claude Code: refusing to run without subscription"
                    ),
                )
            )
            record = provider_core.collect_usage_record(connector)
            with self.assertRaises(provider_core.ProviderError) as models_err:
                connector.probe("models")
        self.assertEqual(record["status"], "unavailable")
        self.assertEqual(record["signIn"], "failed")
        self.assertEqual(record["loginEnded"], "time_limit")
        self.assertNotIn("Sign in again", record["reason"], "setup adds the command itself")
        self.assertIn("time_limit", record["reason"])
        self.assertIn("2026-12-19", record["reason"])
        self.assertNotIn("[redacted]", record["reason"])
        said = str(models_err.exception)
        self.assertIn("Sign in again with: claude auth login --claudeai.", said)
        self.assertEqual(provider_core.scrub_text(said), said, "the command a person reads is whole")
        self.assertNotIn("owner@example.com", json.dumps(record) + said)
