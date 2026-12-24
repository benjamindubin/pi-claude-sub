"""Setup's revert drain with real fixture workers and a stand-in for launchctl."""

from __future__ import annotations

import errno
import json
import plistlib
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from tests.core.support import CONFIG, ENV_PREFIX, ROOT, TOOLS, Endpoint, bound, pid_alive, user
from tests.core.test_setup import SetupFixture, needs_launchd, script


@needs_launchd
class ServicePrivateDrainTest(SetupFixture):
    def setUp(self) -> None:
        super().setUp()
        self.python_reads_usage()
        self.state = Path(self.env[f"{ENV_PREFIX}_STATE_DIR"])
        self.world = self.home / "launchd"
        self.world.mkdir()
        self.env["FAKE_LAUNCHD_WORLD"] = str(self.world)
        script(
            self.home / "bin" / "launchctl",
            f'exec "{sys.executable}" -B "{ROOT / "tests/core/fake_launchd.py"}" launchctl "$@"',
        )
        label = f"{CONFIG['package']}.endpoint"
        self.plist = Path(self.env[f"{ENV_PREFIX}_LAUNCH_AGENTS_DIR"]) / f"{label}.plist"
        self.plist.parent.mkdir()
        self.settings = Path(self.env["PI_CODING_AGENT_DIR"]) / f"{CONFIG['package']}.json"
        self.wait_seconds(3600)

    def wait_seconds(self, seconds: int) -> None:
        self.settings.write_text(json.dumps({"docsTrim": True, "serviceExitTimeoutSeconds": seconds}))

    def register(self, service: Endpoint) -> None:
        label = f"{CONFIG['package']}.endpoint"
        argv = [
            "/usr/bin/python3",
            str(ROOT / "endpoint/endpoint.py"),
            "serve",
            "--port",
            str(service.port),
            "--state-dir",
            str(self.state),
            "--service",
        ]
        self.plist.write_bytes(plistlib.dumps({"Label": label, "ProgramArguments": argv}))
        loaded = {"program": argv[0], "args": argv, "pid": service.proc.pid}
        (self.world / "loaded.json").write_text(json.dumps(loaded))

    def bootout_called(self) -> bool:
        calls = self.world / "calls"
        return calls.exists() and any(line.startswith("bootout ") for line in calls.read_text().splitlines())

    @staticmethod
    def hold(service: Endpoint, conversation: str = "held") -> list[dict[str, Any]]:
        first = user('CMD:TOOL read {"path":"a"}')
        call = service.messages([first], tools=TOOLS, headers=bound(conversation, 1)).tool_uses[0]
        return [
            first,
            {"role": "assistant", "content": [{**call, "input": {"path": "a"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call["id"], "content": "RESUMED"}]},
        ]

    def move_private(self, service: Endpoint) -> tuple[Path, int]:
        instance = service.status()["instance"]
        status, answer = service.post("/v1/drain", {"protocol": -1, "release_port": True})
        self.assertEqual((status, answer["draining"]), (200, True))
        record = self.state / "draining" / f"{instance}.json"
        self.assertEqual(json.loads(record.read_text())["port"], answer["drain_port"])
        return record, int(answer["drain_port"])

    def wait_for_replacement(self, service: Endpoint, record: Path) -> None:
        def replaced() -> bool:
            try:
                current = service.status()
            except OSError:
                return False
            return not current["draining"] and current["instance"] != record.stem

        self.assertTrue(service.wait_for(replaced), "the replacement worker did not answer")

    def private_client(self, port: int) -> Endpoint:
        client = Endpoint.__new__(Endpoint)
        client.port = port
        return client

    @staticmethod
    def public_released(service: Endpoint) -> bool:
        with socket.socket() as conn:
            return conn.connect_ex(("127.0.0.1", service.port)) == errno.ECONNREFUSED

    def finish(self, client: Endpoint, history: list[dict[str, Any]], conversation: str = "held") -> None:
        result = client.messages(history, tools=TOOLS, headers=bound(conversation, 2))
        self.assertEqual(result.text, "GOT:RESUMED", str(result.error))

    @contextmanager
    def reverting(self, port: int, preload: Path) -> Iterator[subprocess.Popen[str]]:
        with subprocess.Popen(
            ["node", "--import", preload.as_uri(), str(ROOT / "script/setup.mjs"), "--revert-service"],
            env={**self.env, f"{ENV_PREFIX}_PORT": str(port)},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as revert:
            try:
                yield revert
            finally:
                if revert.poll() is None:
                    revert.kill()

    def observe_probe(
        self, public_port: int, *, pause: str = "", expire: bool = False, pause_empty: bool = False
    ) -> Path:
        """A fixture can pause after either real status reply, or advance setup's clock during that pause."""
        preload = self.home / "observe-probe.mjs"
        preload.write_text(f"""
import fs from 'node:fs';
import {{ local }} from {json.dumps(str(ROOT / "extensions/local-request.ts"))};
const root = {json.dumps(str(self.home))};
const publicURL = 'http://127.0.0.1:{public_port}/status';
const transport = local.fetch;
const phase = {json.dumps(pause)};
let paused = false;
let refused = 0;
function record(file, text) {{
  fs.writeFileSync(`${{root}}/${{file}}.tmp`, text);
  fs.renameSync(`${{root}}/${{file}}.tmp`, `${{root}}/${{file}}`);
}}
async function awaitRelease(side) {{
  while (!fs.existsSync(`${{root}}/${{side}}-release`)) {{
    await new Promise(resolve => setTimeout(resolve, 10));
  }}
}}
local.fetch = async (url, options) => {{
  let response;
  try {{
    response = await transport(url, options);
  }} catch (error) {{
    if ({json.dumps(pause_empty)} && url === publicURL && error.cause?.code === 'ECONNREFUSED' && ++refused === 2) {{
      record('last-empty-snapshot', 'refused');
      await awaitRelease('last-empty');
    }}
    throw error;
  }}
  if (url.endsWith('/v1/drain') && response.ok && (await response.clone().json()).sessions > 0) {{
    record('public-drained', 'held');
  }}
  if (!url.endsWith('/status') || !response.ok) return response;
  const side = url === publicURL ? 'public' : 'private';
  const snapshot = await response.clone().text();
  const status = JSON.parse(snapshot);
  if (side === 'private' && status.draining && status.sessions.some(s => s.state === 'held')) {{
    record('private-seen', String(status.pid));
  }}
  if (side === phase && !paused) {{
    paused = true;
    record(`${{side}}-snapshot`, snapshot);
    await awaitRelease(side);
    if ({json.dumps(expire)}) {{
      const now = Date.now;
      Date.now = () => now() + 3_660_000;
    }}
    return Response.json(status);
  }}
  return response;
}};
""")
        return preload

    def await_revert(self, revert: subprocess.Popen[str], condition: Callable[[], bool]) -> None:
        while not condition():
            if revert.poll() is not None:
                stdout, stderr = revert.communicate()
                self.fail(f"revert completed before observing the turn: exit {revert.returncode}\n{stdout}{stderr}")
            time.sleep(0.02)

    def before_bootout(
        self, revert: subprocess.Popen[str], public: Endpoint, private: Endpoint, history: list[dict[str, Any]]
    ) -> None:
        seen = self.home / "private-seen"
        self.await_revert(revert, lambda: seen.exists() or self.bootout_called())
        self.assertFalse(self.bootout_called(), "bootout ran before the held private turn finished")
        self.assertEqual(seen.read_text(), str(private.status()["pid"]))
        self.assertFalse(public.status()["draining"], "setup stopped the public worker needed to forward the result")
        self.finish(public, history)
        stdout, stderr = revert.communicate()
        self.assertEqual(revert.returncode, 0, stdout + stderr)
        self.assertTrue(self.bootout_called())

    def test_revert_waits_for_held_turn_on_private_worker(self) -> None:
        with Endpoint(service=True, state=self.state) as service:
            self.register(service)
            history = self.hold(service)
            record, private_port = self.move_private(service)
            self.wait_for_replacement(service, record)
            client = self.private_client(private_port)
            with self.reverting(service.port, self.observe_probe(service.port)) as revert:
                self.before_bootout(revert, service, client, history)

    def test_revert_counts_a_turn_that_moves_after_the_public_status_sample(self) -> None:
        with Endpoint(service=True, state=self.state) as service:
            self.register(service)
            with self.reverting(service.port, self.observe_probe(service.port, pause="public")) as revert:
                snapshot = self.home / "public-snapshot"
                self.await_revert(revert, snapshot.exists)
                self.assertEqual(json.loads(snapshot.read_text())["sessions"], [])
                history = self.hold(service)
                # Keep the supervisor from binding a replacement until setup has to check the private worker.
                service.proc.send_signal(signal.SIGSTOP)
                try:
                    record, private_port = self.move_private(service)
                    client = self.private_client(private_port)
                    self.assertTrue(service.wait_for(lambda: self.public_released(service)))
                    (self.home / "public-release").touch()
                    # The fixture launchctl expects its supervisor to run during bootout.
                    seen = self.home / "private-seen"
                    self.await_revert(revert, lambda: seen.exists() or self.bootout_called())
                    self.assertFalse(self.bootout_called(), "bootout ran during the public-to-private handoff")
                finally:
                    service.proc.send_signal(signal.SIGCONT)
                self.wait_for_replacement(service, record)
                self.before_bootout(revert, service, client, history)

    def after_private_sample(self, *, expire: bool, late_replacement: bool = False) -> None:
        with Endpoint(service=True, state=self.state) as service:
            self.register(service)
            history = self.hold(service)
            service.proc.send_signal(signal.SIGSTOP)
            paused = True
            try:
                record, private_port = self.move_private(service)
                sender = self.private_client(private_port)
                worker = int(sender.status()["pid"])
                self.assertTrue(service.wait_for(lambda: self.public_released(service)))
                with self.reverting(
                    service.port,
                    self.observe_probe(service.port, pause="private", expire=expire, pause_empty=late_replacement),
                ) as revert:
                    self.await_revert(revert, (self.home / "private-snapshot").exists)
                    new_history = None
                    if not expire and not late_replacement:
                        service.proc.send_signal(signal.SIGCONT)
                        paused = False
                        self.wait_for_replacement(service, record)
                        new_history = self.hold(service, "replacement")
                    self.finish(sender, history)
                    # The supervisor is paused in the expiry case, so the exited worker can still be a zombie.
                    self.assertTrue(service.wait_for(lambda: not pid_alive(worker)))
                    (self.home / "private-release").touch()
                    if late_replacement:
                        self.await_revert(revert, (self.home / "last-empty-snapshot").exists)
                        # Simulate launchd's KeepAlive restart while setup finishes reading the last empty reply.
                        with Endpoint(port=service.port, service=True, state=self.state) as replacement:
                            loaded = self.world / "loaded.json"
                            job = json.loads(loaded.read_text())
                            loaded.write_text(json.dumps({**job, "pid": replacement.proc.pid}))
                            new_history = self.hold(replacement, "replacement")
                            (self.home / "last-empty-release").touch()
                            self.await_revert(revert, self.bootout_called)
                            # Setup made its final check. This turn runs under the job's shutdown grace.
                            self.assertFalse((self.home / "public-drained").exists())
                            self.finish(replacement, new_history, "replacement")
                    elif new_history is not None:
                        ack = self.home / "public-drained"
                        self.await_revert(revert, lambda: ack.exists() or self.bootout_called())
                        self.assertFalse(self.bootout_called(), "bootout skipped the replacement's open turn")
                        self.finish(service, new_history, "replacement")
                    stdout, stderr = revert.communicate()
                    if expire:
                        self.assertFalse(self.bootout_called(), "bootout accepted an empty scan after the deadline")
                        self.assertNotEqual(revert.returncode, 0, stdout + stderr)
                        self.assertIn("still finishing its turns after serviceExitTimeoutSeconds", stdout)
                        self.assertTrue(self.plist.exists())
                    else:
                        self.assertEqual(revert.returncode, 0, stdout + stderr)
                        self.assertTrue(self.bootout_called())
            finally:
                if paused:
                    service.proc.send_signal(signal.SIGCONT)

    def test_revert_rechecks_public_listener_after_private_turn_finishes(self) -> None:
        self.after_private_sample(expire=False)

    def test_revert_does_not_boot_out_if_scan_finishes_after_the_wait(self) -> None:
        self.after_private_sample(expire=True)

    def test_replacement_binding_after_the_final_empty_check_uses_the_jobs_grace(self) -> None:
        self.after_private_sample(expire=False, late_replacement=True)

    def test_private_worker_process_inspection_uses_the_remaining_wait(self) -> None:
        self.wait_seconds(1)
        with Endpoint(service=True, state=self.state) as service:
            self.register(service)
            history = self.hold(service)
            record, private_port = self.move_private(service)
            self.wait_for_replacement(service, record)
            client = self.private_client(private_port)
            pid = str(client.status()["pid"])
            observed = self.home / "observed-process-timeout.json"
            preload = self.home / "slow-private-process.cjs"
            preload.write_text(f"""
const fs = require('node:fs');
const cp = require('node:child_process');
const spawn = cp.spawnSync;
const worker = {json.dumps(pid)};
cp.spawnSync = (command, args, options) => {{
  const inspects = command === '/bin/ps' || args.some(arg => arg.endsWith('/process_table.py'));
  if (inspects && args.includes(worker)) {{
    fs.writeFileSync({json.dumps(str(observed))}, JSON.stringify(options.timeout ?? null));
    return spawn(process.execPath, ['-e', 'process.on("SIGTERM", () => {{}}); setTimeout(() => {{}}, 2500);'], options);
  }}
  return spawn(command, args, options);
}};
require('node:module').syncBuiltinESMExports();
""")
            result = self.setup(service.port, "--revert-service", preload=preload)
            timeout = json.loads(observed.read_text())
            self.assertIsInstance(timeout, int, "private process inspection was allowed to block without a deadline")
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, 1000)
            self.assertIn("still finishing its turns after serviceExitTimeoutSeconds (1 second)", result.stdout)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(self.bootout_called())
            self.finish(client, history)

    def test_revert_does_not_count_a_worker_from_another_job(self) -> None:
        with Endpoint(service=True, state=self.state) as service, Endpoint(service=True, state=self.state) as other:
            self.register(service)
            history = self.hold(other)
            file, private_port = self.move_private(other)
            record = json.loads(file.read_text())
            # Make everything except parentage look like the loaded job's private worker.
            file.write_text(json.dumps({**record, "canonical_port": service.port}))
            client = self.private_client(private_port)
            result = self.setup(service.port, "--revert-service")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(self.bootout_called())
            self.finish(client, history)

    def test_revert_leaves_job_loaded_when_private_turn_outlasts_the_existing_wait(self) -> None:
        self.wait_seconds(1)
        with Endpoint(service=True, state=self.state) as service:
            self.register(service)
            history = self.hold(service)
            record, private_port = self.move_private(service)
            self.wait_for_replacement(service, record)
            result = self.setup(service.port, "--revert-service")
            self.assertIn("still finishing its turns after serviceExitTimeoutSeconds (1 second)", result.stdout)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(self.bootout_called())
            self.assertTrue(self.plist.exists())
            self.finish(self.private_client(private_port), history)
