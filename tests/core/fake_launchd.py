#!/usr/bin/env python3
"""A stand-in for launchd and the service's endpoint, for the background service tests. Two commands:

    fake_launchd.py launchctl print|bootout|bootstrap ...
    fake_launchd.py endpoint --port P --root R --state S [--service]

Both keep their state in the world folder FAKE_LAUNCHD_WORLD names:

- `calls`: one line per launchctl call, its arguments joined by spaces.
- `loaded.json`: the loaded job, `{"program", "args", "pid"}`, while one is loaded. `print` shows its program and
  arguments as launchctl print does; `bootout` stops its endpoint and removes the file; `bootstrap` starts an endpoint
  from the plist's arguments and writes it.
- `fail-bootout`, `fail-bootstrap`: while present, that call fails with code 5 and changes nothing.
- `hold-before-bind`: bootstrap registers the supervisor and returns without waiting for it to start the worker.
- `bootout-late`: bootout returns 0 while the job is still loaded. The first `print` after bootout lists the job and
  then removes it. Once `print` reports no job, the old worker stops just after it answers `/status`.
  `bootout-never`: bootout returns 0 and the job stays loaded.
- `replace-on-drain`: the service's endpoint is replaced by a new instance, with a new instance id, right after it
  answers the first request to drain, as launchd restarting it would; the new one is not draining. Once.
- `cut`: one line, port and instance, for each endpoint stopped while it had an open turn.
- `drained-after-unload`: one line, port and instance, for each request to drain a service endpoint that launchd has
  already reported unloaded and has not yet stopped, as in a late bootout.
- `kill-at-<step>`: setup is killed with SIGKILL when `<step>` comes: `after-bootout` (once bootout has unloaded the
  job) or `bootstrap` (before launchctl loads the plist). Once.
- `window-at-<step>`: `{"command": [...], "env": {...}}`, a Pi window to start when `<step>` comes, as for
  `kill-at-<step>`. It runs on its own, its output in `window.out`; setup waits until the window writes its
  `window.ready` marker (or exits), so the window has started before setup goes on. Once.
- `endpoints`: the process id of each endpoint started, so a test can end it.
- `turn`: how an endpoint's open turn behaves, read on each request: `none` (no open turn), `ends` (one open turn,
  which ends 0.3 seconds after the drain request and after any second setup it started), `outlasts` (one open turn
  that never ends). Absent means `none`.
- `second-at-<step>`: `{"command": [...], "env": {...}}`, a second setup to run when `<step>` comes: `bootout` or
  `bootstrap` (before launchctl acts), or `drain` (when an endpoint is first asked to drain). It runs once; its exit
  code and output are appended to `second.jsonl`.
- `stale-code`: while present when the endpoint starts, its trimmed text (or 64 zeroes when empty) is reported as
  `code` on `/status` instead of the checkout's `code_digest()`.
- `already-draining`: when present at startup, the endpoint starts already draining.
- `missing-instance`: when present at startup, `/status` omits `instance` (an endpoint that cannot be identified).
- `swap-to-current-on-drain`: when the service endpoint receives a drain with `release_port: true`, it replaces its
  instance at once and reports the checkout's current `code_digest()` with `draining: false`. Once.
- `drop-port-on-drain`: when the service endpoint receives a drain with `release_port: true`, it replies 200 and closes
  its listening socket at once (simulating the brief handoff gap before the replacement binds). Once.
- `late-on-drain`: like `drop-port-on-drain`, but the replacement comes: it takes the port with a new instance and the
  checkout's current code once setup has asked launchctl about the job twice since the port closed. Once.
- `foreign-on-drain`: when the service endpoint receives a drain with `release_port: true`, it replies 200 and then
  answers `/status` as a foreign server (`{"package": "other-service"}`), simulating another server taking the port
  during handoff. Once.
- `redirect-drain-to`: if present, redirect a verified drain request to the loopback port named in the file.
- `timeout-next-status`: hold the next `/status` request past setup's probe timeout. Once.
- `requests.log`: one line per endpoint request: port, method, path.
- `drains.jsonl`: one JSON line per accepted `/v1/drain` request: `{"port", "instance", "body"}`.

An endpoint that is not the service exits once it is draining with no open turn, as an on-demand endpoint does. The
service's endpoint keeps answering until bootout stops it. Every endpoint ends when the world folder is gone. Ports
18766 and 18767 are refused.
"""

from __future__ import annotations

import json
import os
import plistlib
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
CONFIG = json.loads((ROOT / "bridge.json").read_text())
FORBIDDEN = {18766, 18767, 18780}


def world() -> Path:
    return Path(os.environ["FAKE_LAUNCHD_WORLD"])


def end_with_the_world() -> None:
    """End this process once the world folder is gone. The folder goes with its test, and also with a whole suite that
    is stopped before the test can stop this process. It has a session of its own, so no signal to the suite reaches it.
    """

    def watch() -> None:
        while world().is_dir():
            time.sleep(0.5)
        os._exit(0)

    threading.Thread(target=watch, daemon=True).start()


def second(step: str) -> threading.Thread | None:
    """Start the second setup waiting at `step`, once; returns its thread."""
    hook = world() / f"second-at-{step}"
    taken = hook.with_name(f"{hook.name}.taken")
    try:
        hook.rename(taken)
    except FileNotFoundError:
        return None
    spec = json.loads(taken.read_text())

    def run() -> None:
        done = subprocess.run(  # nosec B603
            spec["command"], env=spec["env"], capture_output=True, text=True, check=False
        )
        with (world() / "second.jsonl").open("a") as log:
            log.write(json.dumps({"step": step, "code": done.returncode, "out": done.stdout + done.stderr}) + "\n")

    thread = threading.Thread(target=run)
    thread.start()
    return thread


def taken(hook: Path) -> bool:
    """Whether this process took the one-time `hook`, which no other process can take after it."""
    try:
        hook.rename(hook.with_name(f"{hook.name}.taken"))
    except FileNotFoundError:
        return False
    return True


def answers(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            return True
    except OSError:
        return False


def start_endpoint(port: int, root: str, state: str, service: bool) -> subprocess.Popen[bytes]:
    args = [sys.executable, "-B", str(Path(__file__).resolve()), "supervise" if service else "endpoint"]
    args += ["--port", str(port), "--root", root, "--state", state] + (["--service"] if service else [])
    with (world() / "endpoint.out").open("a") as out:
        proc = subprocess.Popen(  # nosec B603
            args, stdout=out, stderr=out, stdin=subprocess.DEVNULL, start_new_session=True
        )
    while proc.poll() is None and not (service and (world() / "hold-before-bind").exists()) and not answers(port):
        time.sleep(0.02)
    return proc


def stop(job: dict[str, Any]) -> None:
    args = job["args"]
    port = int(args[args.index("--port") + 1])
    try:
        os.kill(int(job["pid"]), signal.SIGTERM)
    except ProcessLookupError:
        return
    # The test parent reaps its endpoint after setup returns. An exited child no longer listens, but its PID
    # still exists until that reap, so waiting for the PID here holds up every prompt bootout.
    while answers(port):
        time.sleep(0.02)


def show(args: list[str]) -> int:
    """`print`: the loaded job's program and arguments, as launchctl print lays them out."""
    loaded_file = world() / "loaded.json"
    retiring = world() / "bootout-late-job.json"
    if not loaded_file.exists():
        if retiring.exists():
            (world() / "bootout-late-reported").touch()
        sys.stderr.write("Could not find service in domain\n")
        return 113
    move = world() / "move-service-on-print"
    if taken(move):
        spec = json.loads(move.with_name(f"{move.name}.taken").read_text())
        if spec["contents"] is None:
            Path(spec["plist"]).unlink()
        else:
            Path(spec["plist"]).write_text(spec["contents"])
        if "job" in spec:
            loaded_file.write_text(json.dumps(spec["job"]))
    job = json.loads(loaded_file.read_text())
    released = any((world() / f"{step}.taken").exists() for step in ("drop-port-on-drain", "foreign-on-drain"))
    failed = released and (world() / "replacement-exited").exists()
    state = "spawn scheduled" if failed else "running"
    lines = [
        f"{args[1]} = {{",
        f"\tactive count = {int(not failed)}",
        f"\tstate = {state}",
        f"\tprogram = {job['program']}",
    ]
    lines += ["\targuments = {", *(f"\t\t{each}" for each in job["args"]), "\t}"]
    if isinstance(job.get("env"), dict):
        lines += ["\tenvironment = {", *(f"\t\t{k} => {v}" for k, v in sorted(job["env"].items())), "\t}"]
    pid = (world() / "printed-pid").read_text().strip() if (world() / "printed-pid").exists() else job["pid"]
    if failed or job.get("exited"):
        lines += [f"\truns = {job.get('runs', 2)}", "\tlast exit code = 1"]
    else:
        lines += [f"\truns = {job.get('runs', 1)}", f"\tpid = {pid}"]
    if not (world() / "no-keepalive").exists():
        lines += ["\tproperties = keepalive | runatload | inferred program"]
    lines += ["}"]
    sys.stdout.write("\n".join(lines) + "\n")
    if taken(world() / "bootout-late-pending"):
        loaded_file.rename(retiring)
    return 0


def bootout() -> int:
    loaded_file = world() / "loaded.json"
    if not loaded_file.exists():
        sys.stderr.write("Boot-out failed: 3: No such process\n")
        return 3
    if (world() / "bootout-never").exists():
        return 0
    if (world() / "bootout-late").exists():
        (world() / "bootout-late-pending").touch()
        return 0
    stop(json.loads(loaded_file.read_text()))
    loaded_file.unlink()
    return 0


def bootstrap(plist: str) -> int:
    loaded_file = world() / "loaded.json"
    if loaded_file.exists():
        sys.stderr.write("Bootstrap failed: 5: Input/output error\n")
        return 5
    job = plistlib.loads(Path(plist).read_bytes())
    program_args = job["ProgramArguments"]
    port = int(program_args[program_args.index("--port") + 1])
    state = program_args[program_args.index("--state-dir") + 1]
    root = os.path.dirname(os.path.dirname(program_args[1]))
    pid = start_endpoint(port, os.path.realpath(root), os.path.realpath(state), True).pid
    program = job.get("Program", program_args[0])
    env = {str(k): str(v) for k, v in (job.get("EnvironmentVariables") or {}).items()}
    loaded_file.write_text(json.dumps({"program": program, "args": program_args, "pid": pid, "env": env}))
    return 0


def launchctl(args: list[str]) -> int:
    with (world() / "calls").open("a") as log:
        log.write(" ".join(args) + "\n")
    verb = args[0] if args else ""
    if verb == "print":
        return show(args)
    if verb not in ("bootout", "bootstrap"):
        return 97
    thread = second(verb)
    if thread:
        thread.join()
    if (world() / f"fail-{verb}").exists():
        sys.stderr.write(f"{verb} failed: 5: Input/output error\n")
        return 5
    interrupt(verb)
    if verb == "bootstrap":
        return bootstrap(args[2])
    code = bootout()
    interrupt("after-bootout")
    return code


def interrupt(step: str) -> None:
    """At `step`: start a Pi window and let it wait, or kill setup, this program's parent."""
    hook = world() / f"window-at-{step}"
    if taken(hook):
        spec = json.loads(hook.with_name(f"{hook.name}.taken").read_text())
        ready = world() / "window.ready"
        ready.unlink(missing_ok=True)
        env = {**spec["env"], "PI_WINDOW_READY_FILE": str(ready)}
        with (world() / "window.out").open("a") as out:
            proc = subprocess.Popen(  # nosec B603
                spec["command"],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=out,
                start_new_session=True,
            )
        (world() / "window.pid").write_text(f"{proc.pid}\n")
        while not ready.exists() and proc.poll() is None:
            time.sleep(0.02)
    if taken(world() / f"kill-at-{step}"):
        os.kill(os.getppid(), signal.SIGKILL)
        sys.exit(1)


class EndpointServer(ThreadingHTTPServer):
    """Binds as the real endpoint does: without HTTPServer's reverse lookup of the address, which can take longer than
    a test waits when the name service of the Mac does not answer."""

    allow_reuse_address = True

    def server_bind(self) -> None:
        TCPServer.server_bind(self)
        addr = self.socket.getsockname()
        self.server_name = str(addr[0])
        self.server_port = int(addr[1])


def endpoint(args: list[str]) -> int:
    port = int(args[args.index("--port") + 1])
    if port in FORBIDDEN:
        return 2
    root = os.path.realpath(args[args.index("--root") + 1])
    state = os.path.realpath(args[args.index("--state") + 1])
    service = "--service" in args
    with (world() / "endpoints").open("a") as log:
        log.write(f"{os.getpid()}\n")
    end_with_the_world()
    sys.path.insert(0, str(ROOT / "endpoint" / "core"))
    import provider_core  # noqa: PLC0415

    stale_file = world() / "stale-code"
    initial_code = provider_core.code_digest()
    if stale_file.exists():
        text = stale_file.read_text().strip()
        initial_code = text or ("0" * 64)
    missing_instance = (world() / "missing-instance").exists()
    current: dict[str, Any] = {"instance": secrets.token_hex(16), "code": initial_code, "foreign": False}
    lock = threading.Lock()
    prints_at_close: list[int] = []

    def prints() -> int:
        return sum(line.startswith("print ") for line in (world() / "calls").read_text().splitlines())

    drained_at: list[float] = [time.monotonic()] if (world() / "already-draining").exists() else []
    seconds: list[threading.Thread] = []

    def open_turns() -> int:
        try:
            mode = (world() / "turn").read_text().strip()
        except FileNotFoundError:
            mode = "none"
        if mode == "outlasts":
            return 1
        if mode != "ends":
            return 0
        with lock:
            if not drained_at or time.monotonic() - drained_at[0] < 0.3:
                return 1
            return 1 if any(each.is_alive() for each in seconds) else 0

    def status() -> dict[str, Any]:
        draining = bool(drained_at)
        return {
            "package": CONFIG["package"],
            "protocol": 2,
            "service": service,
            # The service never exits when idle. An on-demand endpoint here exits only when drained, and reports no
            # idle exit, so setup treats it as one to replace.
            **({"exit_idle_seconds": 0.0} if service else {}),
            "pid": os.getpid(),
            "pgid": os.getpgid(0),
            "root": root,
            "state_dir": state,
            **({} if missing_instance else {"instance": current["instance"]}),
            "code": current["code"],
            "draining": draining,
            "sessions": [{"conversation": "open"}] * open_turns(),
        }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def reply(self, body: dict[str, Any]) -> None:
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def note(self) -> None:
            with (world() / "requests.log").open("a") as log:
                log.write(f"{port} {self.command} {self.path}\n")

        def do_GET(self) -> None:
            self.note()
            if self.path != "/status":
                self.send_error(404)
                return
            if taken(world() / "timeout-next-status"):
                time.sleep(1.5)
                return
            if current["foreign"]:
                self.reply({"package": "other-service"})
                return
            self.reply(status())
            self.finish_late_bootout()

        def finish_late_bootout(self) -> None:
            """Release this port after a status reply from the old worker, not after a sleep."""
            retiring = world() / "bootout-late-job.json"
            if not service or not (world() / "bootout-late-reported").exists():
                return
            try:
                job = json.loads(retiring.read_text())
            except FileNotFoundError:
                return
            supervisor = os.getppid()
            if job["pid"] == supervisor and taken(retiring):
                self.wfile.flush()
                server.server_close()
                os.kill(supervisor, signal.SIGTERM)

        def publish_handoff(self) -> bool:
            """Expose the requested replacement state before acknowledging the old instance's drain."""
            if taken(world() / "swap-to-current-on-drain"):
                with lock:
                    current["instance"] = secrets.token_hex(16)
                    current["code"] = provider_core.code_digest()
                    drained_at.clear()
            elif taken(world() / "foreign-on-drain"):
                with lock:
                    current["foreign"] = True
            elif taken(world() / "drop-port-on-drain"):
                server.server_close()
                return True
            elif taken(world() / "late-on-drain"):
                server.shutdown()
                server.server_close()
                prints_at_close.append(prints())
            return False

        def do_POST(self) -> None:
            self.note()
            raw = self.rfile.read(int(self.headers.get("content-length") or 0))
            try:
                payload = json.loads(raw) if raw else {}
            except ValueError:
                payload = {}
            instance = current["instance"]
            if self.path != f"/_pi/instance/{instance}/v1/drain":
                self.send_error(404)
                return
            redirect = world() / "redirect-drain-to"
            if redirect.exists():
                self.send_response(307)
                self.send_header("Location", f"http://127.0.0.1:{int(redirect.read_text())}{self.path}")
                self.end_headers()
                return
            with (world() / "drains.jsonl").open("a") as log:
                log.write(json.dumps({"port": port, "instance": instance, "body": payload}) + "\n")
            if (world() / "refuse-drain").exists():
                self.send_error(503)
                return
            with lock:
                first = not drained_at
                if first:
                    drained_at.append(time.monotonic())
            if first:
                thread = second("drain")
                if thread:
                    with lock:
                        seconds.append(thread)
            acknowledgement = {"instance": instance, "draining": True, "sessions": open_turns()}
            drop_port = first and service and payload.get("release_port") is True and self.publish_handoff()
            self.reply(acknowledgement)
            self.wfile.flush()
            if drop_port:
                os._exit(0)
            if service and not (world() / "loaded.json").exists():
                with (world() / "drained-after-unload").open("a") as log:
                    log.write(f"{port} {instance}\n")
            if first and service and taken(world() / "replace-on-drain"):
                with lock:
                    current["instance"] = secrets.token_hex(16)
                    drained_at.clear()

    server = EndpointServer(("127.0.0.1", port), Handler)

    def terminate(*_: Any) -> None:
        if open_turns() > 0:
            with (world() / "cut").open("a") as log:
                log.write(f"{port} {current['instance']}\n")
        os._exit(0)

    signal.signal(signal.SIGTERM, terminate)

    def exit_when_drained() -> None:
        while True:
            time.sleep(0.05)
            if drained_at and open_turns() == 0:
                server.server_close()
                os._exit(0)

    if not service:
        threading.Thread(target=exit_when_drained, daemon=True).start()
    server.serve_forever()
    while not prints_at_close or prints() < prints_at_close[0] + 2:
        time.sleep(0.02)
    current.update(instance=secrets.token_hex(16), code=provider_core.code_digest())
    drained_at.clear()
    EndpointServer(("127.0.0.1", port), Handler).serve_forever()
    return 0


def supervise(args: list[str]) -> int:
    """Give the fake service a real supervisor PID and a different, direct child PID on /status."""
    path = str(Path(__file__).resolve())
    with (world() / "endpoints").open("a") as log:
        log.write(f"{os.getpid()}\n")
    end_with_the_world()
    endpoint = None
    stopping = False

    def stop_worker(signum: int, _frame: Any) -> None:
        nonlocal stopping
        stopping = True
        if endpoint is not None and endpoint.poll() is None:
            endpoint.send_signal(signum)

    signal.signal(signal.SIGTERM, stop_worker)
    while not stopping and (world() / "hold-before-bind").exists():
        time.sleep(0.02)
    if not stopping:
        endpoint = subprocess.Popen([sys.executable, "-B", path, "endpoint", *args])  # nosec B603
        endpoint.wait()
    # The handoff-gap fixture leaves launchd's process running after the worker releases the port.
    while not stopping:
        time.sleep(0.05)
    return 0


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "supervise":
        sys.exit(supervise(sys.argv[2:]))
    sys.exit(launchctl(sys.argv[2:]) if command == "launchctl" else endpoint(sys.argv[2:]))
