// Controlled starts on one port: a listening endpoint can still be starting, and another state folder is not ours.
import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { createServer as createHttpServer } from "node:http";
import { createServer } from "node:net";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { local } from "../../extensions/local-request.ts";
import { beforeFolderRemoval, processState, socketTempDir, stopProcess, tempDir } from "./temp-dir.mjs";

const root = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const CONFIG = JSON.parse(readFileSync(join(root, "bridge.json"), "utf8"));
const ENV = CONFIG.envPrefix;
const home = tempDir("bridge-concurrent-");
const socketRoot = socketTempDir("bct-");
const fixture = join(home, "fixture");
mkdirSync(fixture);
writeFileSync(join(fixture, ".fake-cli-fixture"), JSON.stringify({ log: join(home, "prompts") }));

/** @returns {Promise<number>} */
async function freePort() {
  return await new Promise((resolve) => {
    const server = createServer();
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      server.close(() => resolve(typeof address === "object" && address ? address.port : 0));
    });
  });
}

/** Which processes listen on a port, with their command lines, for a failure to name. @param {number} port */
function portHolder(port) {
  const tools = [
    { command: "lsof", args: ["-nP", `-iTCP:${port}`, "-sTCP:LISTEN", "-Fp"], pid: /^p(\d+)$/gm },
    { command: "ss", args: ["-Hltnp", `sport = :${port}`], pid: /pid=(\d+)/g },
  ];
  for (const { command, args, pid } of tools) {
    const listed = spawnSync(command, args, { encoding: "utf8" });
    if (listed.error) continue;
    const pids = [...new Set([...listed.stdout.matchAll(pid)].map((match) => match[1]))];
    if (!pids.length) return `${command} names no process that listens on port ${port}`;
    const processes = spawnSync("ps", ["-o", "pid=,ppid=,args=", "-p", pids.join(",")], { encoding: "utf8" });
    return `port ${port} is held by (pid, parent, command): ${processes.stdout?.trim() || pids.join(", ")}`;
  }
  return `neither lsof nor ss is installed, so the process that listens on port ${port} is unknown`;
}

/** Wait for a condition, not a particular start time. @param {string} path @param {AbortSignal} signal */
async function fileAppears(path, signal) {
  while (!existsSync(path) && !signal.aborted) await new Promise((resolve) => setTimeout(resolve, 10));
}

// A runner can report its third look after its child exited. The test waits for the winner to answer before that look.
const runner = join(home, "runner.mjs");
writeFileSync(
  runner,
  `import { existsSync, readFileSync } from "node:fs";
import { processState } from ${JSON.stringify(join(root, "tests", "core", "temp-dir.mjs"))};
import { local } from ${JSON.stringify(join(root, "extensions", "local-request.ts"))};
const realFetch = local.fetch;
let goneLooks = 0;
if (process.env.TRACE_PID) local.fetch = async (...args) => {
  const file = process.env.TRACE_PID;
  const pid = existsSync(file) ? Number(readFileSync(file, "utf8").trim()) : 0;
  const state = pid ? processState(pid) : "";
  if (pid && (!state || state.startsWith("Z"))) {
    if (++goneLooks === 3) await realFetch(process.env.TRACE_CONTROL, { method: "POST" });
  }
  return realFetch(...args);
};
const ext = await import(${JSON.stringify(join(root, "extensions", "endpoint.ts"))});
try {
  const bound = process.env.BOUND ? JSON.parse(process.env.BOUND) : undefined;
  const value = await ext.ensureEndpoint(() => {}, bound);
  console.log(JSON.stringify({ state_dir: value.state_dir, pid: value.pid }));
} catch (error) {
  console.log(JSON.stringify({ error: String(error?.message ?? error) }));
}
setInterval(() => {}, 1000);
`,
);

/** @type {import("node:child_process").ChildProcess[]} */
const runners = [];
/** @type {number[]} */
const endpoints = [];
beforeFolderRemoval(async () => {
  for (const child of runners) if (child.pid !== undefined) await stopProcess(child.pid, "extension runner");
  for (const pid of endpoints) await stopProcess(pid, "fixture endpoint");
});

/** @param {number} port @param {string} state @param {string} python @param {Record<string, string>} extra */
function start(port, state, python, extra = {}) {
  const environment = {
    ...process.env,
    [`${ENV}_PORT`]: String(port),
    [`${ENV}_STATE_DIR`]: state,
    [`${ENV}_PYTHON`]: python,
    PI_CODING_AGENT_DIR: join(dirname(state), "agent"),
    ...extra,
  };
  delete environment.PI_DELEGATED_RUN;
  const child = spawn(process.execPath, [runner], { env: environment, stdio: ["ignore", "pipe", "inherit"] });
  runners.push(child);
  const result = new Promise((resolve, reject) => {
    let out = "";
    child.stdout.on("data", (chunk) => {
      out += chunk;
      if (out.includes("\n")) resolve(JSON.parse(out.split("\n")[0]));
    });
    child.once("error", reject);
    child.once("exit", () => reject(new Error(`runner exited before its answer: ${out}`)));
  });
  return { child, result };
}

/** A shell launcher that waits before it attempts to bind. @param {string} path @param {string} program */
function launcher(path, program) {
  writeFileSync(
    path,
    `#!/bin/sh
echo $$ > "$${ENV}_STATE_DIR/../endpoint.pid"
while [ ! -e "$${ENV}_STATE_DIR/../go" ]; do sleep 0.01; done
exec python3 "${program}" serve --port "$${ENV}_PORT" --fixture "${fixture}" \\
  --state-dir "$${ENV}_STATE_DIR" --session-root "$${ENV}_STATE_DIR/s" --socket-root "${socketRoot}" --exit-idle 600
`,
    { mode: 0o755 },
  );
}

test("a port bound by a starting endpoint is not classified before it can answer", async (t) => {
  const a = join(home, "winner", "state");
  const b = join(home, "loser", "state");
  mkdirSync(dirname(a), { recursive: true });
  mkdirSync(dirname(b), { recursive: true });
  const pidA = join(dirname(a), "endpoint.pid");
  const pidB = join(dirname(b), "endpoint.pid");
  const bound = join(home, "bound");
  const release = join(home, "release");
  const fake = join(root, "tests", "core", "fake_endpoint.py");
  const shim = join(home, "paused-endpoint.py");
  writeFileSync(
    shim,
    `import os, sys, time
sys.path.insert(0, ${JSON.stringify(join(root, "tests", "core"))})
import fake_endpoint
core = fake_endpoint.provider_core
# The test stops this endpoint after its final status assertion, even if the start supervisor has exited.
core.watch_parent = lambda *_args: None
serve = core.Server.serve_forever
def paused(server):
    open(${JSON.stringify(bound)}, "w").write(str(os.getpid()))
    while not os.path.exists(${JSON.stringify(release)}): time.sleep(0.01)
    return serve(server)
core.Server.serve_forever = paused
raise SystemExit(core.main(sys.argv[1:], [fake_endpoint.connector_from_env()]))
`,
  );
  const firstPython = join(home, "winner-python");
  const secondPython = join(home, "loser-python");
  launcher(firstPython, shim);
  launcher(secondPython, fake);
  /** @type {(value: undefined) => void} */
  let lookedAgain = () => {};
  const ready = new Promise((resolve) => {
    lookedAgain = resolve;
  });
  const control = createHttpServer((request, response) => {
    request.resume();
    request.on("end", () => {
      writeFileSync(release, "");
      const unblock = () => {
        response.end("ok");
        lookedAgain(undefined);
      };
      first.result.then(unblock, unblock);
    });
  });
  await new Promise((resolve) => control.listen(0, "127.0.0.1", () => resolve(undefined)));
  const address = control.address();
  assert.ok(address && typeof address === "object");
  // Chosen only now: a free port is released again, and the control server could be given the same one.
  const port = await freePort();
  const waits = new AbortController();
  const first = start(port, a, firstPython);
  const second = start(port, b, secondPython, {
    TRACE_PID: pidB,
    TRACE_CONTROL: `http://127.0.0.1:${address.port}`,
  });
  try {
    await Promise.race([
      Promise.all([fileAppears(pidA, waits.signal), fileAppears(pidB, waits.signal)]),
      first.result.then((value) => {
        throw new Error(`winner returned before both starts: ${JSON.stringify(value)}`);
      }),
      second.result.then((value) => {
        throw new Error(`loser returned before both starts: ${JSON.stringify(value)}`);
      }),
    ]);
    endpoints.push(Number(readFileSync(pidA, "utf8")), Number(readFileSync(pidB, "utf8")));
    writeFileSync(join(dirname(a), "go"), "");
    await Promise.race([
      fileAppears(bound, waits.signal),
      first.result.then((value) => {
        throw new Error(`winner returned before binding: ${JSON.stringify(value)}`);
      }),
    ]);
    writeFileSync(join(dirname(b), "go"), "");
    const outcome = await Promise.race([
      ready.then(() => ({ waited: true })),
      second.result.then((value) => ({ waited: false, value })),
    ]);
    writeFileSync(release, "");
    const winner = /** @type {any} */ (await first.result);
    const loser = /** @type {any} */ (await second.result);
    assert.equal(
      outcome.waited,
      true,
      `the loser gave up while the winner was bound but not answering: ${JSON.stringify(loser)}`,
    );
    assert.equal(winner.state_dir, a);
    assert.match(loser.error, /state folder/);
    const status = /** @type {any} */ (await (await local.fetch(`http://127.0.0.1:${port}/status`)).json());
    assert.equal(status.pid, winner.pid);
    assert.equal(status.state_dir, a);
    assert.equal(status.draining, false);
    assert.equal(processState(Number(readFileSync(pidB, "utf8").trim())), "");
  } catch (error) {
    t.diagnostic(`this test is process ${process.pid}; ${portHolder(port)}`);
    throw error;
  } finally {
    waits.abort();
    writeFileSync(release, "");
    control.closeAllConnections?.();
    control.close();
    for (const child of [first.child, second.child])
      if (child.pid !== undefined) await stopProcess(child.pid, "extension runner");
    for (const file of [pidA, pidB])
      if (existsSync(file)) await stopProcess(Number(readFileSync(file, "utf8")), "fixture endpoint");
    runners.splice(0);
    endpoints.splice(0);
  }
});

test("a failure names the process that listens on the port", async (t) => {
  const server = createServer();
  await new Promise((resolve) => server.listen(0, "127.0.0.1", () => resolve(undefined)));
  const address = server.address();
  assert.ok(address && typeof address === "object");
  const holder = portHolder(address.port);
  await new Promise((resolve) => server.close(resolve));
  if (holder.startsWith("neither")) return t.skip(holder);
  assert.match(holder, new RegExp(`: ${process.pid} +${process.ppid} .*node`));
  // Another test may take the released port at once, so only this process is known not to hold it.
  assert.doesNotMatch(portHolder(address.port), new RegExp(`: ${process.pid} `));
});

test("a start ends its process group even when its launcher exits first", async () => {
  const port = await freePort();
  const state = join(home, "orphan", "state");
  const descendant = join(home, "descendant.pid");
  const python = join(home, "exiting-python");
  writeFileSync(
    python,
    `#!/bin/sh
python3 -c 'import threading; threading.Event().wait()' &
echo $! > "${descendant}"
exit 17
`,
    { mode: 0o755 },
  );
  const run = start(port, state, python);
  try {
    const result = /** @type {any} */ (await run.result);
    assert.ok(result.error, JSON.stringify(result));
    assert.ok(existsSync(descendant));
    const pid = Number(readFileSync(descendant, "utf8"));
    const stat = processState(pid);
    assert.ok(!stat || stat.startsWith("Z"), `process ${pid} is still running after the start returned: ${stat}`);
  } finally {
    if (run.child.pid !== undefined) await stopProcess(run.child.pid, "extension runner");
    if (existsSync(descendant)) await stopProcess(Number(readFileSync(descendant, "utf8")), "launcher descendant");
    runners.splice(0);
  }
});

test("a drain cannot reach an endpoint that took the port after the status check", async () => {
  const port = await freePort();
  const state = join(home, "replaced", "state");
  const other = join(home, "replacement", "state");
  let changed = false;
  const instance = "a".repeat(32);
  /** @type {any[]} */
  const requests = [];
  const server = createHttpServer((request, response) => {
    let body = "";
    request.on("data", (chunk) => {
      body += chunk;
    });
    request.on("end", () => {
      response.setHeader("content-type", "application/json");
      if (request.url === `/_pi/instance/${instance}/v1/drain`) {
        requests.push({ path: request.url, body: JSON.parse(body) });
        changed = true;
        response.end(JSON.stringify({ ignored: true }));
      } else {
        response.end(
          JSON.stringify({
            package: CONFIG.package,
            protocol: 2,
            pid: changed ? 42 : 41,
            instance: changed ? "b".repeat(32) : instance,
            state_dir: changed ? other : state,
            root,
            code: "old",
            sessions: [],
          }),
        );
      }
    });
  });
  await new Promise((resolve) => server.listen(port, "127.0.0.1", () => resolve(undefined)));
  const python = join(home, "replacement-python");
  launcher(python, join(root, "tests", "core", "fake_endpoint.py"));
  const run = start(port, state, python);
  try {
    const result = /** @type {any} */ (await run.result);
    assert.deepEqual(requests, [
      { path: `/_pi/instance/${instance}/v1/drain`, body: { protocol: -1, release_port: true } },
    ]);
    assert.match(result.error, /changed before the request/);
  } finally {
    server.closeAllConnections?.();
    server.close();
    if (run.child.pid !== undefined) await stopProcess(run.child.pid, "extension runner");
    runners.splice(0);
  }
});

test("an endpoint on another state folder is never drained, even for a bound conversation", async () => {
  const port = await freePort();
  const state = join(home, "mine", "state");
  const other = join(home, "other", "state");
  let drains = 0;
  let protocol = 2;
  const server = createHttpServer((request, response) => {
    request.resume();
    request.on("end", () => {
      response.setHeader("content-type", "application/json");
      if (request.url?.endsWith("/v1/drain")) {
        drains++;
        response.end(JSON.stringify({ draining: true, sessions: 1 }));
      } else {
        response.end(
          JSON.stringify({
            package: CONFIG.package,
            protocol,
            pid: 42,
            // The instance the bound case names, so only the state folder tells this endpoint from that conversation's.
            instance: "b".repeat(32),
            state_dir: other,
            root,
            code: "old",
            sessions: [{ conversation: "c1" }],
          }),
        );
      }
    });
  });
  await new Promise((resolve) => server.listen(port, "127.0.0.1", () => resolve(undefined)));
  const python = join(home, "unused-python");
  launcher(python, join(root, "tests", "core", "fake_endpoint.py"));
  try {
    /** @type {Record<string, string>[]} */
    const cases = [
      {},
      { BOUND: JSON.stringify({ pid: 42, instance: "b".repeat(32), conversation: "c1" }) },
      { OTHER_PROTOCOL: "1" },
    ];
    for (const options of cases) {
      protocol = options.OTHER_PROTOCOL ? 3 : 2;
      const run = start(port, state, python, options);
      const result = /** @type {any} */ (await run.result);
      assert.match(result.error, /state folder/, JSON.stringify(options));
      assert.equal(drains, 0, JSON.stringify(options));
    }
  } finally {
    server.closeAllConnections?.();
    server.close();
    for (const child of runners) if (child.pid !== undefined) await stopProcess(child.pid, "extension runner");
    runners.splice(0);
  }
});
