"""A status read never grants control over the next program on that port."""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from itertools import product
from pathlib import Path
from typing import Any
from unittest import mock

from tests.core.support import CONFIG, ENV_PREFIX, ROOT, TOOLS, Endpoint, bound, user
from tests.core.temp_folders import temp_folder
from tests.core.test_setup import SetupFixture

sys.path.insert(0, str(ROOT / "endpoint" / "core"))

import provider_core

INSTANCE_A = "a" * 32
INSTANCE_B = "b" * 32


class FixtureProvider:
    def __init__(self, state: str | None, instance: str | None, active: bool = True) -> None:
        self.state = state
        self.instance = instance
        self.protocol = provider_core.PROTOCOL_VERSION
        self.root = "/fixture/previous-package"
        self.code = "previous-code"
        self.lock = threading.RLock()
        self.sessions = {"current-turn": object()} if active else {}
        self.draining = threading.Event()
        self.update = False
        self.drain_port: int | None = None
        self.drain_server: Any = None
        self.drain_calls: list[tuple[int, bool | None]] = []
        self.hold_calls: list[Any] = []
        self.message_calls: list[Any] = []
        self.control_calls: list[tuple[str, str, int]] = []

    def answering(self) -> Any:
        return contextlib.nullcontext()

    def connector_for(self, _model_id: Any, _provider_id: Any = None) -> provider_core.Connector:
        return provider_core.Connector()

    def status(self) -> dict[str, Any]:
        return {
            "package": CONFIG["package"],
            "protocol": self.protocol,
            "pid": os.getpid(),
            "state_dir": self.state,
            "root": self.root,
            "code": self.code,
            "instance": self.instance,
            "sessions": [{"conversation": "current-turn"}] if self.sessions else [],
        }

    def messages_route(self, path: str) -> str | None:
        return "" if path == "/v1/messages" else None

    def drain(
        self,
        protocol: int,
        update: bool | None = None,
        *,
        release_port: bool = False,
        in_drain_request: bool = False,
    ) -> bool:
        del release_port, in_drain_request
        self.drain_calls.append((protocol, update))
        self.draining.set()
        if update is not None:
            self.update = update
        return True

    def draining_peer(self, _instance: str) -> dict[str, Any] | None:
        return None

    def draining_peers(self) -> list[dict[str, Any]]:
        return []

    def hold(self, owners: Any) -> tuple[str, list[Any]]:
        self.hold_calls.append(owners)
        return "held", []

    def handle(self, body: Any, handler: Any) -> None:
        self.message_calls.append(body)
        handler._error(400, "invalid_request_error", "fixture received the request")

    def cancel(self, conversation: str, generation: int, _reason: str) -> list[str]:
        self.control_calls.append(("cancel", conversation, generation))
        return ["current-turn"]

    def heartbeat(self, conversation: str, generation: int) -> list[str]:
        self.control_calls.append(("heartbeat", conversation, generation))
        return ["current-turn"]


class TestServer:
    def __init__(self, port: int, provider: FixtureProvider, handler: type[Any] = provider_core.Handler) -> None:
        self.server = provider_core.Server(("127.0.0.1", port), handler)
        self.server.provider = provider  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def port(self) -> int:
        return int(self.server.server_address[1])

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


def post(
    port: int, path: str, body: dict[str, Any], headers: dict[str, str] | None = None
) -> tuple[int, dict[str, Any]]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("POST", path, json.dumps(body), {"content-type": "application/json", **(headers or {})})
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def wait_for(check: Any, child: subprocess.Popen[str] | None = None) -> None:
    deadline = time.monotonic() + 15
    while not check():
        if child is not None and child.poll() is not None:
            out, err = child.communicate()
            raise AssertionError(f"child exited before the barrier: {out}\n{err}")
        if time.monotonic() >= deadline:
            raise AssertionError("fixture barrier did not arrive")
        time.sleep(0.01)


class HandlerIdentityTest(unittest.TestCase):
    def test_real_endpoints_report_distinct_instance_ids(self) -> None:
        with Endpoint() as first, Endpoint() as second:
            self.assertRegex(first.status()["instance"], r"^[0-9a-f]{32}$")
            self.assertNotEqual(first.status()["instance"], second.status()["instance"])

    def test_instance_identity_is_not_scrubbed_as_a_secret_substring(self) -> None:
        instance = "abc123" + "0" * 26
        provider = FixtureProvider("/fixture/state", instance)
        server = TestServer(0, provider)
        self.addCleanup(server.close)
        with mock.patch.object(provider_core, "_SECRET_VALUES", {"abc123"}):
            connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
            try:
                connection.request("GET", "/status")
                status = json.loads(connection.getresponse().read())
            finally:
                connection.close()
            self.assertEqual(status["instance"], instance)
            code, answer = post(server.port, f"/_pi/instance/{instance}/v1/drain", {"protocol": -1})
            self.assertEqual(code, 200)
            self.assertEqual(answer["instance"], instance)

    def test_wrong_instance_cannot_end_a_real_held_turn(self) -> None:
        with Endpoint() as endpoint:
            first = endpoint.messages([user('CMD:TOOL read {"path": "a"}')], tools=TOOLS, headers=bound("c1", 1))
            call = first.tool_uses[0]
            status, _ = post(endpoint.port, "/v1/drain", {"protocol": -1})
            self.assertNotEqual(status, 200, "an unguarded request must not drain the held turn")
            for path, body in (
                ("/v1/drain", {"protocol": -1}),
                ("/v1/conversation/cancel", {"conversation": "c1", "generation": 1}),
            ):
                status, _ = endpoint.post(f"/_pi/instance/{'f' * 32}{path}", body)
                self.assertNotEqual(status, 200)
            self.assertFalse(endpoint.status()["draining"])
            self.assertEqual(endpoint.status()["sessions"][0]["conversation"], "c1")
            history = [
                user('CMD:TOOL read {"path": "a"}'),
                {"role": "assistant", "content": [{**call, "input": {"path": "a"}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call["id"], "content": "B"}]},
            ]
            self.assertEqual(endpoint.messages(history, tools=TOOLS, headers=bound("c1", 2)).text, "GOT:B")

    def test_each_control_requires_the_receivers_instance(self) -> None:
        provider = FixtureProvider("/fixture/other", INSTANCE_B)
        server = TestServer(0, provider)
        self.addCleanup(server.close)
        controls = (
            ("/v1/hold", {"holders": [f"{os.getpid()}:1"]}),
            ("/v1/conversation/cancel", {"conversation": "c1", "generation": 1}),
            ("/v1/conversation/heartbeat", {"conversation": "c1", "generation": 1}),
        )
        for path, body in controls:
            with self.subTest(path=path):
                self.assertNotEqual(post(server.port, path, body)[0], 200)
                self.assertNotEqual(post(server.port, f"/_pi/instance/{INSTANCE_A}{path}", body)[0], 200)
                self.assertEqual(provider.hold_calls, [])
                self.assertEqual(provider.control_calls, [])
                code, answer = post(server.port, f"/_pi/instance/{INSTANCE_B}{path}", body)
                self.assertEqual(code, 200)
                self.assertEqual(answer["instance"], INSTANCE_B)
                if path.endswith("/hold"):
                    self.assertEqual(len(provider.hold_calls), 1)
                else:
                    self.assertEqual(provider.control_calls, [(path.rsplit("/", 1)[1], "c1", 1)])
                provider.hold_calls.clear()
                provider.control_calls.clear()

    def test_an_extension_model_request_requires_the_receivers_instance(self) -> None:
        provider = FixtureProvider("/fixture/other", INSTANCE_B)
        server = TestServer(0, provider)
        self.addCleanup(server.close)
        body = {"model": "fake-model", "messages": []}
        marked = {"x-pi-extension": "1"}
        # Pi's extension names the endpoint it checked. Its request that names none, or another, is not served.
        self.assertEqual(post(server.port, "/v1/messages", body, marked)[0], 409)
        status, answer = post(server.port, f"/_pi/instance/{INSTANCE_A}/v1/messages", body, marked)
        self.assertEqual(
            (status, answer),
            (
                409,
                {
                    "ignored": True,
                    "type": "error",
                    "error": {"type": "invalid_request_error", "message": "this request names another endpoint"},
                },
            ),
        )
        self.assertEqual(provider.message_calls, [])
        post(server.port, f"/_pi/instance/{INSTANCE_B}/v1/messages", body, marked)
        self.assertEqual(provider.message_calls, [body])
        # A direct client is not Pi's extension: it has no instance to name and is still served.
        post(server.port, "/v1/messages", body)
        self.assertEqual(provider.message_calls, [body, body])

    def test_drain_requires_the_receivers_instance_and_never_an_unguarded_route(self) -> None:
        provider = FixtureProvider("/fixture/other", INSTANCE_B)
        server = TestServer(0, provider)
        self.addCleanup(server.close)
        status, _ = post(server.port, "/v1/drain", {"protocol": -1})
        self.assertNotEqual(status, 200, "an unguarded request must not drain the endpoint")
        self.assertEqual(provider.drain_calls, [])
        status, answer = post(server.port, f"/_pi/instance/{INSTANCE_A}/v1/drain", {"protocol": -1})
        self.assertNotEqual(status, 200)
        self.assertTrue(answer.get("ignored"))
        self.assertEqual(provider.drain_calls, [])
        self.assertIn("current-turn", provider.sessions)
        status, answer = post(server.port, f"/_pi/instance/{INSTANCE_B}/v1/drain", {"protocol": -1})
        self.assertEqual(status, 200)
        self.assertTrue(answer["draining"])
        self.assertEqual(provider.drain_calls, [(-1, None)])


def recording_handler(posted: list[str]) -> type[provider_core.Handler]:
    """The endpoint's own handler, which first notes in `posted` the path of every POST it receives."""

    class Recording(provider_core.Handler):
        def do_POST(self) -> None:
            posted.append(self.path)
            super().do_POST()

    return Recording


class ControlRaceFixture(unittest.TestCase):
    def assert_only_named(self, posted: list[str], said: str) -> None:
        """The replacement was reached, and only by requests that name the endpoint they were meant for. An endpoint
        that acts on any request would otherwise have obeyed one meant for another."""
        self.assertTrue(posted, said)
        self.assertEqual([p for p in posted if not p.startswith(f"/_pi/instance/{INSTANCE_A}/")], [], said)

    home: Path
    env: dict[str, str]

    def set_up_race(self) -> None:
        self.state = self.home / "state"
        self.state.mkdir(exist_ok=True)
        self.other = self.home / "other"
        self.other.mkdir(exist_ok=True)
        (self.state / "own-sentinel").write_text("own")
        (self.other / "other-sentinel").write_text("other")
        self.gate = self.home / "before-post"
        self.release = self.home / "release-post"
        preload = self.home / "fetch-gate.mjs"
        preload.write_text(
            'import fs from "node:fs";\n'
            f"import {{ local }} from {json.dumps(str(ROOT / 'extensions/local-request.ts'))};\n"
            "let finishGate;\n"
            "globalThis.__gateDone = new Promise(r => { finishGate = r; });\n"
            "globalThis.__waitForGate = async () => {\n"
            "  const keep = intervalReal(() => {}, 1000);\n"
            "  try { await globalThis.__gateDone; } finally { clearInterval(keep); }\n"
            "};\n"
            # Pi's provider sends the model request with the global fetch; everything else goes through local.fetch.
            "const pausing = send => async (url, options) => {\n"
            '  const gated = options?.method === "POST"\n'
            '    && String(url).includes(process.env.GATE_PATH || "/v1/drain");\n'
            "  if (gated) {\n"
            "    const gate = process.env.BARRIER;\n"
            "    fs.writeFileSync(gate + '.tmp', JSON.stringify({url: String(url), body: options.body}));\n"
            "    fs.renameSync(gate + '.tmp', gate);\n"
            "    while (!fs.existsSync(process.env.RELEASE)) await new Promise(r => setTimeout(r, 10));\n"
            "  }\n"
            "  try {\n"
            "    return await send(url, options);\n"
            "  } finally {\n"
            "    if (gated) finishGate();\n"
            "  }\n"
            "};\n"
            "globalThis.fetch = pausing(globalThis.fetch);\n"
            "local.fetch = pausing(local.fetch);\n"
            "const intervalReal = globalThis.setInterval, timeoutReal = globalThis.setTimeout;\n"
            "globalThis.setInterval = (fn, ms, ...args) => "
            "intervalReal(fn, process.env.FAST_HEARTBEAT && ms === 900000 ? 100 : ms, ...args);\n"
            "globalThis.setTimeout = (fn, ms, ...args) => "
            "timeoutReal(fn, process.env.FAST_DEADLINE && ms === 200 && fs.existsSync(process.env.RELEASE) "
            "? 1 : ms, ...args);\n"
            "const nowReal = Date.now;\n"
            "Date.now = () => nowReal() + "
            "(process.env.FAST_DEADLINE && fs.existsSync(process.env.RELEASE) ? 20000 : 0);\n"
        )
        # Disable Node's on-exit compile-cache flush in throwaway race runners: flushing ~1,600 files during
        # process.exit(0) inside child.communicate(timeout=20) stalls under concurrent filesystem load.
        self.env.update(
            {
                "NODE_OPTIONS": f"--import={preload.as_uri()}",
                "NODE_DISABLE_COMPILE_CACHE": "1",
                "BARRIER": str(self.gate),
                "RELEASE": str(self.release),
            }
        )
        self.addCleanup(self.release.touch)

    def race(self, action: str, state: str | None, active: bool) -> tuple[FixtureProvider, str, int]:
        initial = FixtureProvider(str(self.state), INSTANCE_A)
        first = TestServer(0, initial)
        replacement = FixtureProvider(state, INSTANCE_B, active)
        runner = self.home / "runner.mjs"
        runner.write_text(
            f"import {{ ensureEndpoint }} from {json.dumps(str(ROOT / 'extensions/endpoint.ts'))};\n"
            "try { console.log(JSON.stringify({result: await ensureEndpoint()})); }\n"
            "catch (error) { console.log(JSON.stringify({error: String(error?.message ?? error)})); }\n"
        )
        env = {**self.env, f"{ENV_PREFIX}_PORT": str(first.port), "FAST_DEADLINE": "1"}
        command = (
            ["node", str(runner)] if action == "start" else ["node", str(ROOT / "script/setup.mjs"), "--uninstall"]
        )
        child = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        second: TestServer | None = None
        try:
            wait_for(self.gate.exists, child)
            first.close()
            posted: list[str] = []
            second = TestServer(first.port, replacement, recording_handler(posted))
            self.release.touch()
            stdout, stderr = child.communicate(timeout=25)
            self.assert_only_named(posted, stdout + stderr)
            return replacement, stdout + stderr, child.returncode
        finally:
            self.release.touch()
            if child.poll() is None:
                child.kill()
            child.communicate()
            if second is not None:
                second.close()
            else:
                first.close()

    def assert_unidentified_endpoint_is_left_running(self, actions: tuple[str, ...]) -> None:
        """An endpoint whose /status gives no instance id, or a malformed one, gets no request but /status reads."""
        settings = self.home / "agent" / f"{CONFIG['package']}.json"
        for action, instance in product(actions, (None, "bad")):
            with self.subTest(action=action, instance=instance):
                posted: list[str] = []
                provider = FixtureProvider(str(self.state), instance)
                server = TestServer(0, provider, recording_handler(posted))
                runner = self.home / "unidentified-runner.mjs"
                runner.write_text(
                    f"import {{ ensureEndpoint }} from {json.dumps(str(ROOT / 'extensions/endpoint.ts'))};\n"
                    "try { console.log(JSON.stringify({result: await ensureEndpoint()})); }\n"
                    "catch (error) { console.log(JSON.stringify({error: String(error?.message ?? error)})); }\n"
                )
                env = {**self.env, f"{ENV_PREFIX}_PORT": str(server.port)}
                env.pop("NODE_OPTIONS")
                command = {
                    "start": ["node", str(runner)],
                    "update": ["node", str(ROOT / "script/setup.mjs")],
                    "uninstall": ["node", str(ROOT / "script/setup.mjs"), "--uninstall"],
                }[action]
                try:
                    child = subprocess.run(command, env=env, capture_output=True, text=True, timeout=25, check=False)
                finally:
                    server.close()
                output = child.stdout + child.stderr
                self.assertEqual(posted, [], output)
                self.assertTrue((self.state / "own-sentinel").exists(), output)
                self.assertIn("cannot be identified safely", output)
                if action != "start":
                    self.assertNotEqual(child.returncode, 0, output)
                # Uninstall refuses at its first look, before it removes anything: the package's settings stay.
                self.assertTrue(settings.exists(), output)


class ControlRaceTest(ControlRaceFixture):
    def setUp(self) -> None:
        self.home = temp_folder(self, "bc-control-")
        agent = self.home / "agent"
        agent.mkdir()
        (agent / f"{CONFIG['package']}.json").write_text(json.dumps({"docsTrim": True}))
        self.env = {
            **os.environ,
            "HOME": str(self.home / "user-home"),
            "PI_CODING_AGENT_DIR": str(agent),
            f"{ENV_PREFIX}_STATE_DIR": str(self.home / "state"),
            f"{ENV_PREFIX}_LAUNCH_AGENTS_DIR": str(self.home / "launch-agents"),
            f"{ENV_PREFIX}_LAUNCHCTL": str(self.home / "no-launchctl"),
            # An extension test must never start the installed native or endpoint if its stand-in fails.
            f"{ENV_PREFIX}_PYTHON": "/bin/false",
        }
        self.env.pop("XDG_STATE_HOME", None)
        self.set_up_race()

    def test_an_endpoint_without_a_usable_instance_id_is_left_running(self) -> None:
        self.assert_unidentified_endpoint_is_left_running(("start",))

    def test_a_delegated_run_says_how_to_retry_without_promising_replacement(self) -> None:
        provider = FixtureProvider(str(self.state), None)
        server = TestServer(0, provider)
        self.addCleanup(server.close)
        runner = self.home / "delegated-unidentified-runner.mjs"
        runner.write_text(
            f"import {{ ensureEndpoint }} from {json.dumps(str(ROOT / 'extensions/endpoint.ts'))};\n"
            "try { await ensureEndpoint(); } catch (error) { console.log(String(error?.message ?? error)); }\n"
        )
        env = {**self.env, f"{ENV_PREFIX}_PORT": str(server.port), "PI_DELEGATED_RUN": "1"}
        env.pop("NODE_OPTIONS")
        child = subprocess.run(["node", str(runner)], env=env, capture_output=True, text=True, timeout=15, check=False)
        output = child.stdout + child.stderr
        self.assertIn("Close the Pi windows using it, wait for it to stop, then try again", output)
        self.assertNotIn("to replace it", output)
        self.assertEqual(provider.drain_calls, [])

    def test_unsupported_drain_answer_is_not_reported_as_draining(self) -> None:
        provider = FixtureProvider(str(self.state), INSTANCE_A)

        class Unsupported(provider_core.Handler):
            def do_POST(self) -> None:
                self._json(200, {"draining": True, "sessions": 1})

        server = provider_core.Server(("127.0.0.1", 0), Unsupported)
        server.provider = provider  # type: ignore[attr-defined]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        runner = self.home / "unsupported-runner.mjs"
        runner.write_text(
            f"import {{ ensureEndpoint }} from {json.dumps(str(ROOT / 'extensions/endpoint.ts'))};\n"
            "try { console.log(JSON.stringify({result: await ensureEndpoint()})); }\n"
            "catch (error) { console.log(JSON.stringify({error: String(error?.message ?? error)})); }\n"
        )
        env = {**self.env, f"{ENV_PREFIX}_PORT": str(server.server_address[1])}
        env.pop("NODE_OPTIONS")
        try:
            for protocol in (provider_core.PROTOCOL_VERSION, provider_core.PROTOCOL_VERSION + 1):
                with self.subTest(protocol=protocol):
                    provider.protocol = protocol
                    child = subprocess.run(
                        ["node", str(runner)], env=env, capture_output=True, text=True, timeout=15, check=False
                    )
                    self.assertIn("did not confirm", child.stdout + child.stderr)
                    self.assertNotIn("it was left running", child.stdout + child.stderr)
                    self.assertEqual(provider.drain_calls, [])
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_hold_never_reaches_a_replacement(self) -> None:
        initial = FixtureProvider(str(self.state), INSTANCE_A)
        initial.root = str(ROOT)
        initial.code = provider_core.code_digest()
        first = TestServer(0, initial)
        replacement = FixtureProvider(str(self.other), INSTANCE_B)
        runner = self.home / "hold-runner.mjs"
        runner.write_text(
            f"import {{ holdEndpointFor }} from {json.dumps(str(ROOT / 'extensions/endpoint.ts'))};\n"
            'try { await holdEndpointFor("1:1"); console.log("held"); }\n'
            "catch (error) { console.log(`error: ${error?.message ?? error}`); }\n"
        )
        env = {**self.env, f"{ENV_PREFIX}_PORT": str(first.port), "GATE_PATH": "/v1/hold"}
        child = subprocess.Popen(
            ["node", str(runner)], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        second: TestServer | None = None
        try:
            wait_for(self.gate.exists, child)
            first.close()
            posted: list[str] = []
            second = TestServer(first.port, replacement, recording_handler(posted))
            self.release.touch()
            stdout, stderr = child.communicate(timeout=20)
            self.assert_only_named(posted, stdout + stderr)
            self.assertEqual(replacement.hold_calls, [], stdout + stderr)
            self.assertNotIn("held", stdout, stdout + stderr)
        finally:
            self.release.touch()
            if child.poll() is None:
                child.kill()
            child.communicate()
            if second is not None:
                second.close()
            else:
                first.close()

    def test_model_request_never_reaches_a_replacement(self) -> None:
        initial = FixtureProvider(str(self.state), INSTANCE_A)
        initial.root = str(ROOT)
        initial.code = provider_core.code_digest()
        first = TestServer(0, initial)
        replacement = FixtureProvider(str(self.other), INSTANCE_B)
        runner = self.home / "model-runner.mjs"
        runner.write_text(
            f"import extension from {json.dumps(str(ROOT / 'extensions/index.ts'))};\n"
            "const handlers = {}; let provider;\n"
            "extension({ on: (name, fn) => { handlers[name] = fn; }, "
            "registerProvider: (_name, value) => { provider = value; }, registerCommand: () => {}, "
            "events: { on: () => {}, emit: () => {} } });\n"
            'await handlers.session_start({}, {sessionManager: {getSessionId: () => "c1"}, '
            'model: {provider: "other"}, ui: {}});\n'
            f'const model = {{id: "fake-model", provider: {json.dumps(CONFIG["provider"])}, '
            'api: "fixture-api", input: ["text"], cost: {input: 0, output: 0, cacheRead: 0, cacheWrite: 0}};\n'
            'const context = {systemPrompt: "", messages: [{role: "user", '
            'content: "test", timestamp: Date.now()}]};\n'
            'for await (const event of provider.streamSimple(model, context, {sessionId: "c1"})) '
            'if (event.type === "error") console.log("error:", event.error?.errorMessage);\n'
            "process.exit(0);\n"
        )
        env = {
            **self.env,
            f"{ENV_PREFIX}_PORT": str(first.port),
            "GATE_PATH": "/v1/messages",
            "PI_DELEGATED_RUN": "1",
        }
        child = subprocess.Popen(
            ["node", str(runner)], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        second: TestServer | None = None
        try:
            wait_for(self.gate.exists, child)
            requested = json.loads(self.gate.read_text())
            first.close()
            posted: list[str] = []
            second = TestServer(first.port, replacement, recording_handler(posted))
            self.release.touch()
            stdout, stderr = child.communicate(timeout=20)
            self.assert_only_named(posted, stdout + stderr)
            self.assertEqual(replacement.message_calls, [], stdout + stderr)
            self.assertIn(f"/_pi/instance/{INSTANCE_A}/v1/messages", requested["url"])
            self.assertIn("error", stdout, stdout + stderr)
            self.assertIn("this request names another endpoint (HTTP 409)", stdout)
            self.assertNotIn('{"ignored"', stdout)
        finally:
            self.release.touch()
            if child.poll() is None:
                child.kill()
            child.communicate()
            if second is not None:
                second.close()
            else:
                first.close()

    def test_conversation_control_never_reaches_a_replacement(self) -> None:
        for action in ("cancel", "abort", "heartbeat"):
            with self.subTest(action=action):
                self.gate.unlink(missing_ok=True)
                self.release.unlink(missing_ok=True)
                initial = FixtureProvider(str(self.state), INSTANCE_A)
                initial.root = str(ROOT)
                initial.code = provider_core.code_digest()
                first = TestServer(0, initial)
                replacement = FixtureProvider(str(self.other), INSTANCE_B)
                runner = self.home / "conversation-runner.mjs"
                runner.write_text(
                    f"import extension from {json.dumps(str(ROOT / 'extensions/index.ts'))};\n"
                    "const handlers = {}; let provider;\n"
                    "extension({ on: (name, fn) => { handlers[name] = fn; }, "
                    "registerProvider: (_name, value) => { provider = value; }, registerCommand: () => {}, "
                    "events: { on: () => {}, emit: () => {} } });\n"
                    'await handlers.session_start({}, {sessionManager: {getSessionId: () => "c1"}, '
                    'model: {provider: "other"}, ui: {}});\n'
                    f'const model = {{id: "fake-model", provider: {json.dumps(CONFIG["provider"])}, '
                    'api: "fixture-api", input: ["text"], '
                    "cost: {input: 0, output: 0, cacheRead: 0, cacheWrite: 0}};\n"
                    'const context = {systemPrompt: "", messages: [{role: "user", '
                    'content: "test", timestamp: Date.now()}]};\n'
                    "const controller = new AbortController();\n"
                    "for await (const _ of provider.streamSimple(model, context, "
                    + (
                        '{sessionId: "c1", signal: controller.signal, '
                        "onPayload: (payload) => { controller.abort(); return payload; }})) {}\n"
                        if action == "abort"
                        else '{sessionId: "c1", signal: controller.signal})) {}\n'
                    )
                    + (
                        'await handlers.session_shutdown({reason: "quit"});\n'
                        if action == "cancel"
                        else "await globalThis.__waitForGate(); "
                        + 'await handlers.session_shutdown({reason: "reload"});\n'
                    )
                    + "process.exit(0);\n"
                )
                env = {
                    **self.env,
                    f"{ENV_PREFIX}_PORT": str(first.port),
                    "GATE_PATH": f"/v1/conversation/{'cancel' if action == 'abort' else action}",
                    "PI_DELEGATED_RUN": "1",
                    "FAST_HEARTBEAT": "1" if action == "heartbeat" else "",
                }
                child = subprocess.Popen(
                    ["node", str(runner)], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
                )
                second: TestServer | None = None
                try:
                    wait_for(self.gate.exists, child)
                    requested = json.loads(self.gate.read_text())
                    first.close()
                    posted: list[str] = []
                    second = TestServer(first.port, replacement, recording_handler(posted))
                    self.release.touch()
                    stdout, stderr = child.communicate(timeout=20)
                    self.assert_only_named(posted, stdout + stderr)
                    self.assertEqual(replacement.control_calls, [], stdout + stderr)
                    path = "cancel" if action == "abort" else action
                    self.assertIn(f"/_pi/instance/{INSTANCE_A}/v1/conversation/{path}", requested["url"])
                    if action == "abort":
                        self.assertEqual(json.loads(requested["body"])["reason"], "abort")
                finally:
                    self.release.touch()
                    if child.poll() is None:
                        child.kill()
                    child.communicate()
                    if second is not None:
                        second.close()
                    else:
                        first.close()

    def test_start_never_drains_a_replacement(self) -> None:
        for folder, active in product(("other", "same", "unknown"), (True, False)):
            with self.subTest(folder=folder, active=active):
                self.gate.unlink(missing_ok=True)
                self.release.unlink(missing_ok=True)
                state = {"other": str(self.other), "same": str(self.state), "unknown": None}[folder]
                replacement, output, _ = self.race("start", state, active)
                self.assertEqual(replacement.drain_calls, [], output)
                self.assertEqual(bool(replacement.sessions), active, output)
                self.assertFalse(replacement.draining.is_set(), output)
                self.assertIn("error", output)


class SetupControlRaceTest(ControlRaceFixture, SetupFixture):
    def setUp(self) -> None:
        super().setUp()
        self.set_up_race()

    def test_an_endpoint_without_a_usable_instance_id_is_left_running(self) -> None:
        self.assert_unidentified_endpoint_is_left_running(("update", "uninstall"))

    def test_setup_rejects_unconfirmed_drain_answers(self) -> None:
        # Check both the first drain and the later handover mark. A responder that returns 200 without naming its
        # instance is not evidence that either request was accepted by the endpoint setup checked.
        provider = FixtureProvider(str(self.state), INSTANCE_A)
        provider.root = str(ROOT)
        calls: list[str] = []
        missing = [1]

        class Unsupported(provider_core.Handler):
            def do_POST(self) -> None:
                calls.append(self.path)
                answer: dict[str, Any] = {"draining": True, "sessions": 1, "update": True}
                if len(calls) != missing[0]:
                    answer["instance"] = INSTANCE_A
                self._json(200, answer)

        server = provider_core.Server(("127.0.0.1", 0), Unsupported)
        server.provider = provider  # type: ignore[attr-defined]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.release.touch()
        self.env["FAST_DEADLINE"] = "1"
        try:
            for action, unconfirmed in (("update", 1), ("uninstall", 1), ("update", 2)):
                with self.subTest(action=action, unconfirmed=unconfirmed):
                    calls.clear()
                    missing[0] = unconfirmed
                    args = ("--uninstall",) if action == "uninstall" else ()
                    done = self.setup(int(server.server_address[1]), *args)
                    output = done.stdout + done.stderr
                    self.assertNotEqual(done.returncode, 0, output)
                    self.assertIn("did not confirm", output)
                    self.assertEqual(len(calls), unconfirmed, output)
                    self.assertTrue((self.state / "own-sentinel").exists(), output)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_handover_rejects_unconfirmed_hold_answers(self) -> None:
        # The old endpoint is gone. Setup finds a new one for the saved holds, but its answer is missing either the
        # instance or the hold result. Setup must not spin or report success.
        (self.state / "holders.json").write_text(json.dumps({"holders": ["1:1"]}))
        calls = self.home / "handover-holds"
        preload = self.home / "handover-unsupported.mjs"
        preload.write_text(
            'import fs from "node:fs";\n'
            f"import {{ local }} from {json.dumps(str(ROOT / 'extensions/local-request.ts'))};\n"
            "let statusReads = 0, holds = 0;\n"
            "local.fetch = async (url, options) => {\n"
            '  if (String(url).endsWith("/status")) {\n'
            '    if (++statusReads <= 2) { const e = new Error("refused"); '
            'e.cause = {code: "ECONNREFUSED"}; throw e; }\n'
            "    return new Response(process.env.FIXTURE_STATUS, {status: 200});\n"
            "  }\n"
            '  if (options?.method === "POST" && String(url).endsWith("/v1/hold")) {\n'
            '    fs.appendFileSync(process.env.HOLD_CALLS, String(url) + "\\n");\n'
            "    if (++holds > 2) process.exit(98);\n"
            "    return new Response(process.env.HOLD_REPLY, {status: Number(process.env.HOLD_STATUS)});\n"
            "  }\n"
            '  throw new Error("unexpected request: " + url);\n'
            "};\n"
        )
        status = {
            "package": CONFIG["package"],
            "protocol": provider_core.PROTOCOL_VERSION,
            "pid": os.getpid(),
            "state_dir": str(self.state.resolve()),
            "root": str(ROOT.resolve()),
            "code": provider_core.code_digest(),
            "instance": INSTANCE_A,
            "sessions": [],
        }
        self.env.update(
            {
                "NODE_OPTIONS": f"--import={preload.as_uri()}",
                "FIXTURE_STATUS": json.dumps(status),
                "HOLD_CALLS": str(calls),
            }
        )
        for reply, code in (({"draining": True}, 409), ({"instance": INSTANCE_A, "holders": []}, 200)):
            with self.subTest(reply=reply):
                calls.unlink(missing_ok=True)
                self.env.update({"HOLD_REPLY": json.dumps(reply), "HOLD_STATUS": str(code)})
                done = self.setup(self.free_port())
                output = done.stdout + done.stderr
                self.assertNotEqual(done.returncode, 0, output)
                self.assertIn("did not take the holds", output)
                self.assertEqual(len(calls.read_text().splitlines()), 1)
                self.assertIn(f"/_pi/instance/{INSTANCE_A}/v1/hold", calls.read_text())

    def test_uninstall_never_drains_a_replacement_or_deletes_its_state(self) -> None:
        for folder, active in product(("other", "same", "unknown"), (True, False)):
            with self.subTest(folder=folder, active=active):
                self.gate.unlink(missing_ok=True)
                self.release.unlink(missing_ok=True)
                self.state.mkdir(exist_ok=True)
                (self.state / "own-sentinel").write_text("own")
                state = {"other": str(self.other), "same": str(self.state), "unknown": None}[folder]
                replacement, output, _ = self.race("uninstall", state, active)
                self.assertEqual(replacement.drain_calls, [], output)
                self.assertEqual(bool(replacement.sessions), active, output)
                self.assertTrue((self.other / "other-sentinel").exists(), output)
                self.assertTrue((self.state / "own-sentinel").exists(), output)
