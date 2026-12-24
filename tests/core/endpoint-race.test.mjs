// One rule decides whether an endpoint is this extension's own, on every path that hands one back: reuse, start,
// after a drain and after a lost race for the port. A port that does not answer is not a port that is free. Shared core.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { randomInt } from "node:crypto";
import { EventEmitter } from "node:events";
import { existsSync, mkdirSync, readdirSync, readFileSync, writeFileSync } from "node:fs";
import { createServer as createHttpServer } from "node:http";
import { createServer } from "node:net";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { local } from "../../extensions/local-request.ts";
import { beforeFolderRemoval, pidAlive, socketTempDir, tempDir } from "./temp-dir.mjs";

const root = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const CONFIG = JSON.parse(readFileSync(join(root, "bridge.json"), "utf8"));
const ENV = CONFIG.envPrefix;
const INSTANCE = "a".repeat(32);
const home = tempDir("bridge-race-");
const socketRoot = socketTempDir("bct-");
// A losing start can be killed before Python removes its TMPDIR probe. The test owns and removes this folder.
const childTmp = join(home, "tmp");
mkdirSync(childTmp);

/** Ports already handed out in this file, so consecutive rounds do not reuse a just-closed port. */
const usedPorts = new Set();

/** Try binding `candidate` on 127.0.0.1 and release it, returning the bound port or 0 on EADDRINUSE.
 * Any other bind error rejects immediately rather than masquerading as a port collision.
 * @param {number} candidate
 * @param {() => any} [makeServer]
 * @returns {Promise<number>}
 */
const tryBindPort = (candidate, makeServer = createServer) =>
  new Promise((resolve, reject) => {
    const probe = makeServer();
    probe.once("error", (/** @type {NodeJS.ErrnoException} */ error) => {
      if (error?.code === "EADDRINUSE") resolve(0);
      else reject(error);
    });
    probe.listen(candidate, "127.0.0.1", () => {
      const address = probe.address();
      probe.close(() => resolve(typeof address === "object" && address ? address.port : 0));
    });
  });

/** A free port outside the Linux (32768..60999) and macOS (49152..65535) ephemeral ranges, so parallel
 * tests' `listen(0)` and `fetch()` client sockets do not steal the port during endpoint startup.
 * @param {() => any} [makeServer]
 * @returns {Promise<number>}
 */
const NON_EPHEMERAL_START = 20_000;
const NON_EPHEMERAL_COUNT = 12_000;

async function freePort(makeServer = createServer) {
  const start = randomInt(0, NON_EPHEMERAL_COUNT);
  for (let offset = 0; offset < NON_EPHEMERAL_COUNT; offset++) {
    const candidate = NON_EPHEMERAL_START + ((start + offset) % NON_EPHEMERAL_COUNT);
    if (usedPorts.has(candidate)) continue;
    const port = await tryBindPort(candidate, makeServer);
    if (port > 0) {
      usedPorts.add(port);
      return port;
    }
  }
  const fallback = await tryBindPort(0, makeServer);
  if (fallback > 0) {
    usedPorts.add(fallback);
    return fallback;
  }
  throw new Error("no free loopback port available");
}

// The extension starts the fake endpoint (the core with the fake connector) in place of the real one.
const fixture = join(home, "fixture");
mkdirSync(fixture, { recursive: true });
writeFileSync(join(fixture, ".fake-cli-fixture"), JSON.stringify({ log: join(home, "prompts.jsonl") }));
const python = join(home, "python");
writeFileSync(
  python,
  `#!/bin/sh
if [ "$2" = serve ]; then
  exec python3 "${join(root, "tests", "core", "fake_endpoint.py")}" serve --port "$${ENV}_PORT" --fixture "${fixture}" \\
    --state-dir "$${ENV}_STATE_DIR" --session-root "$${ENV}_STATE_DIR/s" --socket-root "${socketRoot}" --exit-idle 600
fi
exit 3
`,
  { mode: 0o755 },
);
// The same, after it writes its process id next to the state folder, so a test can tell when it has exited, and
// waits for a go file there before it starts, so the test decides when it may try the port and exit.
const pidPython = join(home, "pid-python");
writeFileSync(
  pidPython,
  readFileSync(python, "utf8").replace(
    "then\n",
    () =>
      `then\n  echo $$ > "$${ENV}_STATE_DIR/../endpoint.pid"\n` +
      `  while [ ! -e "$${ENV}_STATE_DIR/../go" ]; do sleep 0.01; done\n`,
  ),
  { mode: 0o755 },
);

// Each extension process owns its fake endpoint until the test closes the window. The short-lived start supervisor
// hands off the endpoint before the other window is done checking the port.
const runner = join(home, "runner.mjs");
writeFileSync(
  runner,
  `process.env.FAKE_OWNER_PID = String(process.pid);
const ext = await import(${JSON.stringify(join(root, "extensions", "index.ts"))});
try {
  const found = await ext.ensureEndpoint();
  console.log(JSON.stringify({ state_dir: found.state_dir }));
} catch (error) {
  console.log(JSON.stringify({ error: String(error?.message ?? error) }));
}
setInterval(() => {}, 1000);
`,
);

/** The extension processes still open. @type {Set<import("node:child_process").ChildProcess>} */
const open = new Set();

/** Closes every open extension process and returns once each has exited. */
async function closeExtensions() {
  for (const child of open) {
    if (child.exitCode === null && child.signalCode === null) {
      const exited = new Promise((resolve) => child.once("exit", resolve));
      child.kill("SIGKILL");
      await exited;
    }
    open.delete(child);
  }
}
beforeFolderRemoval(closeExtensions);

/**
 * Run one extension against `port` with its own state folder, and return what it printed. It stays open until
 * `closeExtensions`.
 * @param {number} port @param {string} state @param {string} [wrapper] the program it starts its endpoint with
 */
function extensionProcess(port, state, wrapper = python) {
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [runner], {
      env: {
        ...process.env,
        HOME: home,
        TMPDIR: childTmp,
        // The child exercises owner behavior in this fixture, not the caller’s delegated mode.
        PI_DELEGATED_RUN: "0",
        [`${ENV}_PORT`]: String(port),
        [`${ENV}_STATE_DIR`]: state,
        [`${ENV}_PYTHON`]: wrapper,
        PI_CODING_AGENT_DIR: join(dirname(state), "agent"),
      },
      stdio: ["ignore", "pipe", "inherit"],
    });
    open.add(child);
    let out = "";
    child.stdout.on("data", (chunk) => {
      out += chunk;
      if (out.includes("\n")) resolve(JSON.parse(out.split("\n")[0]));
    });
    child.on("exit", () => resolve(JSON.parse(out.trim().split("\n")[0] || "{}")));
  });
}

async function stop(/** @type {number} */ port) {
  try {
    const status = /** @type {any} */ (await (await local.fetch(`http://127.0.0.1:${port}/status`)).json());
    await local.fetch(`http://127.0.0.1:${port}/_pi/instance/${status.instance}/v1/drain`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ protocol: -1 }),
    });
  } catch {}
}

test("two extensions with different state folders started at once never use each other's endpoint", async () => {
  const fake = join(root, "tests", "core", "fake_endpoint.py");
  const shim = join(home, "pause-before-listen.py");
  const bound = join(home, "socket-bound");
  const listen = join(home, "begin-listening");
  const slowPython = join(home, "pause-listen-python");
  writeFileSync(
    shim,
    `import runpy, sys, time
from pathlib import Path
sys.dont_write_bytecode = True
sys.path.insert(0, ${JSON.stringify(join(root, "endpoint", "core"))})
from provider_core import Server

activate = Server.server_activate
Server.allow_reuse_address = False

def wait_to_listen(self):
    Path(${JSON.stringify(bound)}).touch()
    while not Path(${JSON.stringify(listen)}).exists():
        time.sleep(0.01)
    activate(self)

Server.server_activate = wait_to_listen
runpy.run_path(${JSON.stringify(fake)}, run_name="__main__")
`,
  );
  writeFileSync(slowPython, readFileSync(python, "utf8").replace(`"${fake}"`, `"${shim}"`), { mode: 0o755 });
  for (let round = 0; round < 3; round++) {
    const port = await freePort();
    const a = join(home, `a-${round}`, "state");
    const b = join(home, `b-${round}`, "state");
    const portTaken = `could not listen on port ${port} (Address already in use)`;
    const pending = extensionProcess(port, a, round === 0 ? slowPython : python);
    try {
      if (round === 0) {
        const deadline = Date.now() + 15_000;
        while (!existsSync(bound) && Date.now() < deadline) await new Promise((resolve) => setTimeout(resolve, 10));
        assert.ok(existsSync(bound), "the slow endpoint bound its port");
      }
      const contender = extensionProcess(port, b);
      if (round === 0) {
        // Prove the contender lost the bind before the first endpoint could answer a status request.
        const log = join(b, "endpoint.log");
        const collided = () => existsSync(log) && readFileSync(log, "utf8").includes(portTaken);
        const deadline = Date.now() + 15_000;
        while (!collided() && Date.now() < deadline) await new Promise((resolve) => setTimeout(resolve, 10));
        assert.ok(collided(), "the contender lost the bind before the winner listened");
        writeFileSync(listen, "");
      }
      const [first, second] = /** @type {any[]} */ (await Promise.all([pending, contender]));
      let started = 0;
      for (const [result, mine, other] of [
        [first, a, b],
        [second, b, a],
      ]) {
        const value = /** @type {any} */ (result);
        if (value.state_dir !== undefined) {
          assert.equal(value.state_dir, mine, `round ${round}: ${JSON.stringify(value)}`);
          started++;
        } else {
          // A bound socket can refuse the probe until it begins listening. The loser cannot name its owner yet.
          assert.ok(
            value.error?.includes(portTaken) || /state folder/.test(value.error),
            `round ${round}: ${value.error}`,
          );
        }
        assert.notEqual(value.state_dir, other);
      }
      assert.equal(
        started,
        1,
        `round ${round}: exactly one window starts its own endpoint (${JSON.stringify({ first, second })})`,
      );
      const winner = first.state_dir === a ? a : b;
      const status = async () => {
        const response = await local.fetch(`http://127.0.0.1:${port}/status`);
        assert.ok(response.ok);
        return /** @type {{ state_dir: string, instance: string }} */ (await response.json());
      };
      const before = await status();
      assert.equal(before.state_dir, winner);
      assert.match(before.instance, /^[0-9a-f]{32}$/);
      const again = /** @type {any} */ (await extensionProcess(port, winner === a ? b : a));
      assert.equal(again.state_dir, undefined);
      assert.ok(
        again.error?.includes(`uses state folder ${winner}`),
        "once the winner answers, the loser names its folder",
      );
      assert.equal((await status()).instance, before.instance, "the losing start left the winner in place");
    } finally {
      if (round === 0) writeFileSync(listen, "");
      await stop(port);
      await closeExtensions();
    }
  }
});

test("a start killed while probing TMPDIR leaves nothing in the suite's temporary folder", async (t) => {
  const port = await freePort();
  const winner = join(home, "temp-winner", "state");
  const loser = join(home, "temp-loser", "state");
  const suiteTemp = tempDir("bridge-suite-tmp-", t);
  const fake = join(root, "tests", "core", "fake_endpoint.py");
  const shim = join(home, "pause-temp-probe.py");
  const paused = join(home, "temp-probe-started");
  const slowPython = join(home, "pause-temp-python");
  writeFileSync(
    shim,
    `import runpy, signal, tempfile
from pathlib import Path

def pause(path, *_args, **_kwargs):
    # CPython has closed the probe file but not removed it. SIGKILL cannot run its cleanup.
    marker = Path(${JSON.stringify(paused)})
    report = marker.with_suffix(".part")
    report.write_text(path)
    report.replace(marker)
    while True:
        signal.pause()

tempfile._os.unlink = pause
runpy.run_path(${JSON.stringify(fake)}, run_name="__main__")
`,
  );
  writeFileSync(slowPython, readFileSync(python, "utf8").replace(`"${fake}"`, `"${shim}"`), { mode: 0o755 });
  const previous = process.env.TMPDIR;
  process.env.TMPDIR = suiteTemp;
  const pending = extensionProcess(port, loser, slowPython);
  try {
    const deadline = Date.now() + 15_000;
    while (!existsSync(paused) && Date.now() < deadline) await new Promise((resolve) => setTimeout(resolve, 10));
    assert.ok(existsSync(paused), "the losing endpoint reached CPython's TMPDIR probe");
    const probePath = readFileSync(paused, "utf8");
    assert.equal(readFileSync(probePath, "utf8"), "blat");
    const [win, lose] = /** @type {any[]} */ (await Promise.all([extensionProcess(port, winner), pending]));
    assert.equal(win.state_dir, winner);
    assert.match(lose.error, /state folder/);
    assert.deepEqual(readdirSync(suiteTemp), [], "a killed child's probe file escaped its own test folder");
  } finally {
    if (previous === undefined) delete process.env.TMPDIR;
    else process.env.TMPDIR = previous;
    await stop(port);
    await closeExtensions();
  }
});

test("an endpoint that is not this Pi's and stops answering during the drain wait is never reused", async () => {
  const port = await freePort();
  const state = join(home, "slow", "state");
  let drained = false;
  let silentUntil = 0;
  const identity = { state_dir: state, root: "/elsewhere", code: "0", instance: INSTANCE };
  const answer = (/** @type {import("node:http").ServerResponse} */ response) =>
    response.end(JSON.stringify({ package: CONFIG.package, protocol: 2, pid: 1, sessions: [], ...identity }));
  /** @type {Set<import("node:http").ServerResponse>} */
  const held = new Set();
  const server = createHttpServer((request, response) => {
    request.resume();
    request.on("end", () => {
      response.setHeader("content-type", "application/json");
      if (request.url === `/_pi/instance/${INSTANCE}/v1/drain`) {
        drained = true;
        // Busy for a while: requests wait, longer than the extension's status limit, then all get an answer.
        silentUntil = Date.now() + 2600;
        setTimeout(() => {
          for (const waiting of held) if (!waiting.writableEnded && !waiting.destroyed) answer(waiting);
          held.clear();
        }, 2600);
        response.end(JSON.stringify({ draining: true, protocol: 2, sessions: 0, instance: INSTANCE }));
        return;
      }
      if (drained && Date.now() < silentUntil) held.add(response);
      else answer(response);
    });
  });
  await new Promise((resolve) => server.listen(port, "127.0.0.1", () => resolve(undefined)));
  try {
    const result = /** @type {any} */ (await extensionProcess(port, state));
    assert.equal(drained, true, "the stand-in was asked to make way");
    assert.equal(result.state_dir, undefined, JSON.stringify(result));
    assert.ok(result.error, JSON.stringify(result));
  } finally {
    await closeExtensions();
    for (const response of held) response.destroy();
    server.closeAllConnections?.();
    server.close();
  }
});

test("an endpoint that exits while this Pi looks at the port is judged by a look taken after it exited", async () => {
  // Another Pi's endpoint takes the port while this Pi looks, so this Pi's endpoint cannot bind and exits. The look
  // that found no endpoint began before that exit and says nothing about the port since: the next look finds the
  // other Pi's endpoint, which goes through the one rule and makes way.
  const port = await freePort();
  const state = join(home, "lost", "state");
  const pidFile = join(home, "lost", "endpoint.pid");
  const go = join(home, "lost", "go");
  const other = { state_dir: state, root: "/elsewhere", code: "0", instance: INSTANCE };
  let held = false;
  let drained = false;
  const server = createHttpServer((request, response) => {
    request.resume();
    request.on("end", async () => {
      // Before this Pi's endpoint has written its process id, the port does not answer. The endpoint waits for the
      // go file, so it cannot exit before a look is held.
      const written = existsSync(pidFile) ? /^(\d+)\n$/.exec(readFileSync(pidFile, "utf8")) : null;
      if (!written) return request.socket.destroy();
      if (!held) {
        // The first look after the endpoint's process exists is held. Only then may the endpoint try the port: it
        // fails to bind and exits. Once its process is gone, the look gets an answer cut short, a look that began
        // before the exit and found no endpoint of ours.
        held = true;
        writeFileSync(go, "");
        while (pidAlive(Number(written[1]))) await new Promise((resolve) => setTimeout(resolve, 10));
        response.writeHead(200, { "content-type": "application/json" });
        response.write("{", () => request.socket.destroy());
        return;
      }
      response.setHeader("content-type", "application/json");
      if (request.url === `/_pi/instance/${INSTANCE}/v1/drain`) {
        drained = true;
        response.end(JSON.stringify({ draining: true, protocol: 2, sessions: 0, instance: INSTANCE }));
        server.close();
        return;
      }
      response.end(JSON.stringify({ package: CONFIG.package, protocol: 2, pid: 1, sessions: [], ...other }));
    });
  });
  await new Promise((resolve) => server.listen(port, "127.0.0.1", () => resolve(undefined)));
  try {
    const result = /** @type {any} */ (await extensionProcess(port, state, pidPython));
    assert.equal(drained, true, `the other Pi's endpoint was asked to make way: ${JSON.stringify(result)}`);
    assert.equal(result.state_dir, state, JSON.stringify(result));
  } finally {
    server.closeAllConnections?.();
    server.close();
    await stop(port);
    await closeExtensions();
  }
});

test("freePort treats only EADDRINUSE as a collision and throws other bind errors immediately", async () => {
  // A denied loopback bind must report the original error on the first attempt,
  // not probe the remaining candidates and return 0.
  for (const code of ["EACCES", "EPERM"]) {
    let attempts = 0;
    const denied = Object.assign(new Error(`loopback bind ${code}`), { code });
    const makeDeniedServer = () => {
      const emitter = /** @type {any} */ (new EventEmitter());
      emitter.listen = () => {
        attempts += 1;
        queueMicrotask(() => emitter.emit("error", denied));
      };
      return emitter;
    };
    await assert.rejects(
      () => freePort(makeDeniedServer),
      (err) => err === denied,
    );
    assert.equal(attempts, 1, `expected ${code} to abort on first attempt, got ${attempts}`);
  }

  // EADDRINUSE on the first candidate still advances to the next candidate and succeeds.
  let collisionAttempts = 0;
  let chosenPort = 0;
  const makeCollisionThenOkServer = () => {
    const emitter = /** @type {any} */ (new EventEmitter());
    emitter.listen = (
      /** @type {number} */ candidate,
      /** @type {string} */ _host,
      /** @type {() => void} */ onListening,
    ) => {
      collisionAttempts += 1;
      if (collisionAttempts === 1) {
        const busy = Object.assign(new Error("address in use"), { code: "EADDRINUSE" });
        queueMicrotask(() => emitter.emit("error", busy));
        return;
      }
      chosenPort = candidate;
      emitter.address = () => ({ port: candidate });
      emitter.close = (/** @type {() => void} */ cb) => queueMicrotask(cb);
      queueMicrotask(onListening);
    };
    return emitter;
  };
  const port = await freePort(makeCollisionThenOkServer);
  assert.equal(collisionAttempts, 2);
  assert.equal(port, chosenPort);
  usedPorts.delete(port);

  // If every candidate and fallback(0) report EADDRINUSE, freePort throws rather than returning 0.
  const makeAllBusyServer = () => {
    const emitter = /** @type {any} */ (new EventEmitter());
    emitter.listen = () => {
      const busy = Object.assign(new Error("address in use"), { code: "EADDRINUSE" });
      queueMicrotask(() => emitter.emit("error", busy));
    };
    return emitter;
  };
  await assert.rejects(() => freePort(makeAllBusyServer), /no free loopback port available/);
});
