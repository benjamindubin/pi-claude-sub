// A Pi that may own the endpoint starts it at session start, whatever model is selected, without waiting for it, and
// holds it: the endpoint stays up past its idle time while that Pi's process is alive, so a delegated run finds it,
// and exits after the idle time once the process has gone. An endpoint that replaces an older one keeps the holds of
// the Pi processes still open. Each Pi runs in a process of its own; the endpoint is the core with the fake connector,
// on a port of its own, with a 1 s idle time and the owner check every 0.3 s. Shared core.
import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { createServer } from "node:net";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { local } from "../../extensions/local-request.ts";
import { beforeFolderRemoval, listMatchingPids, socketTempDir, stopProcess, tempDir } from "./temp-dir.mjs";

const root = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const CONFIG = JSON.parse(readFileSync(join(root, "bridge.json"), "utf8"));
const ENV = CONFIG.envPrefix;

/** A free port. @returns {Promise<number>} */
const freePort = () =>
  new Promise((resolve) => {
    const probe = createServer();
    probe.listen(0, "127.0.0.1", () => {
      const address = probe.address();
      probe.close(() => resolve(typeof address === "object" && address ? address.port : 0));
    });
  });

const home = tempDir("bridge-hold-");
const socketRoot = socketTempDir("bct-");
const port = await freePort();
const state = join(home, "state");
const fixture = join(home, "fixture");
const go = join(home, "go");
mkdirSync(fixture, { recursive: true });
writeFileSync(join(fixture, ".fake-cli-fixture"), JSON.stringify({ log: join(home, "prompts.jsonl") }));
// The endpoint's Python: it starts the fake endpoint, with the idle time the extension passes, once the go file
// exists, so a test decides when the endpoint can first answer. The shell stays the endpoint's parent, so the fixture
// endpoint, which stops when its parent goes, outlives the Pi that started it, as a real endpoint does.
const python = join(home, "python");
writeFileSync(
  python,
  `#!/bin/sh
if [ "$2" = serve ]; then
  while [ ! -e "${go}" ]; do sleep 0.01; done
  python3 "${join(root, "tests", "core", "fake_endpoint.py")}" serve --port "$4" --fixture "${fixture}" \\
    --state-dir "$${ENV}_STATE_DIR" --session-root "$${ENV}_STATE_DIR/s" --socket-root "${socketRoot}" --exit-idle "$6" &
  wait
  exit $?
fi
exit 3
`,
  { mode: 0o755 },
);

const environment = {
  ...process.env,
  [`${ENV}_PORT`]: String(port),
  [`${ENV}_STATE_DIR`]: state,
  [`${ENV}_PYTHON`]: python,
  [`${ENV}_EXIT_IDLE`]: "1",
  [`${ENV}_OWNER_WATCH_SECONDS`]: "0.3",
  PI_CODING_AGENT_DIR: join(home, "agent"),
  PYTHONDONTWRITEBYTECODE: "1",
};
delete environment.PI_DELEGATED_RUN;

/** The processes whose command line names this test's port as an endpoint's: the fake endpoint and its shell. */
const endpointProcesses = () => listMatchingPids(`serve --port ${port}`);
const stopEndpoints = async () => {
  for (const pid of endpointProcesses()) await stopProcess(pid, "the endpoint");
};
beforeFolderRemoval(stopEndpoints);

// A Pi window: it loads the extension, starts a session with another provider's model selected, reports at once
// whether the handler returned and whether the endpoint already answered, and stays open until it is killed.
const window = join(home, "window.mjs");
writeFileSync(
  window,
  `const ext = await import(${JSON.stringify(join(root, "extensions", "index.ts"))});
const { local } = await import(${JSON.stringify(join(root, "extensions", "local-request.ts"))});
const handlers = {};
ext.default({
  on: (name, handler) => { handlers[name] = handler; },
  registerProvider: () => {},
  registerCommand: () => {},
  events: { on: () => () => {}, emit: () => {} },
});
const ctx = {
  sessionManager: { getSessionId: () => "window", getBranch: () => [], getEntries: () => [] },
  model: { provider: "another-provider", id: "another-model" },
  ui: { setStatus: () => {} },
};
const returned = handlers.session_start({}, ctx);
let answered = true;
try {
  await local.fetch("http://127.0.0.1:${port}/status", { signal: AbortSignal.timeout(500) });
} catch {
  answered = false;
}
process.stdout.write(JSON.stringify({ returned: returned === undefined, answered }) + "\\n");
setInterval(() => {}, 1000);
`,
);

// A delegated run: it asks for the endpoint the way a request does and prints what it found.
const delegated = join(home, "delegated.mjs");
writeFileSync(
  delegated,
  `const ext = await import(${JSON.stringify(join(root, "extensions", "index.ts"))});
try {
  const found = await ext.ensureEndpoint();
  process.stdout.write(JSON.stringify({ pid: found.pid }));
} catch (error) {
  process.stdout.write(JSON.stringify({ error: String(error?.message ?? error) }));
}
process.exit(0);
`,
);

/**
 * Opens a Pi window and waits for its first report.
 * @param {import("node:test").TestContext} t
 * @returns {Promise<{ child: import("node:child_process").ChildProcess, report: any }>}
 */
function openWindow(t) {
  const child = spawn(process.execPath, [window], { env: environment, stdio: ["ignore", "pipe", "inherit"] });
  t.after(() => {
    if (child.exitCode === null) child.kill("SIGKILL");
  });
  return new Promise((resolve) => {
    let out = "";
    child.stdout?.on("data", (chunk) => {
      out += chunk;
      if (out.includes("\n")) resolve({ child, report: JSON.parse(out.split("\n")[0]) });
    });
  });
}

/** The endpoint's status, or null when it does not answer. */
async function status() {
  try {
    const response = await local.fetch(`http://127.0.0.1:${port}/status`, { signal: AbortSignal.timeout(1000) });
    return /** @type {any} */ (await response.json());
  } catch {
    return null;
  }
}

/** Waits until `check` returns a true value, and returns it. @param {() => Promise<any>} check @param {string} what */
async function until(check, what, ms = 15_000) {
  const deadline = Date.now() + ms;
  for (;;) {
    const value = await check();
    if (value) return value;
    if (Date.now() > deadline) assert.fail(`timed out waiting: ${what}`);
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
}

/** Kills a Pi window as a crash would: it sends nothing. @param {import("node:child_process").ChildProcess} child */
async function crash(child) {
  child.kill("SIGKILL");
  await new Promise((resolve) =>
    child.exitCode !== null || child.signalCode !== null ? resolve(undefined) : child.once("exit", resolve),
  );
}

test("a Pi on another provider's model starts the endpoint at session start without waiting, and holds it", async (t) => {
  t.after(stopEndpoints);
  const { child, report } = await openWindow(t);
  // Pi was ready while its endpoint could not yet answer: the start runs in the background.
  assert.deepEqual(report, { returned: true, answered: false });
  writeFileSync(go, "");
  const held = await until(async () => {
    const found = await status();
    return found?.holders?.includes(child.pid) ? found : null;
  }, "the window holds the endpoint");
  // Past the endpoint's idle time with no request, a delegated run still finds it.
  await new Promise((resolve) => setTimeout(resolve, 2500));
  const run = spawnSync(process.execPath, [delegated], {
    env: { ...environment, PI_DELEGATED_RUN: "1" },
    encoding: "utf8",
  });
  assert.deepEqual(JSON.parse(run.stdout), { pid: held.pid }, run.stderr);
  // The window ends without a word: the endpoint exits after the idle time.
  await crash(child);
  await until(async () => (await status()) === null, "the endpoint exits once its holder has gone");
  await until(async () => endpointProcesses().length === 0, "no endpoint process is left");
});

test("an endpoint that replaces an older one keeps the hold of a Pi window still open", async (t) => {
  t.after(stopEndpoints);
  writeFileSync(go, "");
  // The older endpoint: the same package and state folder, running other endpoint code, as after an update.
  const older = spawn(
    "python3",
    [
      join(root, "tests", "core", "fake_endpoint.py"),
      "serve",
      "--port",
      String(port),
      "--fixture",
      fixture,
      "--state-dir",
      state,
      "--session-root",
      join(state, "s"),
      "--socket-root",
      socketRoot,
      "--exit-idle",
      "0",
    ],
    { env: { ...environment, FAKE_CODE_DIGEST: "older" }, stdio: "ignore" },
  );
  t.after(() => {
    if (older.exitCode === null) older.kill("SIGKILL");
  });
  const oldStatus = await until(async () => {
    const found = await status();
    return found?.code === "older" ? found : null;
  }, "the older endpoint answers");
  // A window that is open and holds it: a process that names itself as Pi does.
  const open = spawn(
    process.execPath,
    ["-e", "console.log(Math.round(Date.now() / 1000 - process.uptime())); setInterval(() => {}, 1000)"],
    {
      stdio: ["ignore", "pipe", "ignore"],
    },
  );
  t.after(() => open.kill("SIGKILL"));
  const started = await new Promise((resolve) => open.stdout?.once("data", (chunk) => resolve(String(chunk).trim())));
  const answer = await local
    .fetch(`http://127.0.0.1:${port}/_pi/instance/${oldStatus.instance}/v1/hold`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ holders: [`${open.pid}:${started}`] }),
    })
    .then((response) => response.json());
  assert.deepEqual(answer, { holders: [open.pid], recorded: true, instance: oldStatus.instance });
  // A new window starts: it replaces the older endpoint with its own, which still has the open window's hold.
  const { child } = await openWindow(t);
  const found = await until(async () => {
    const now = await status();
    return now && now.code !== "older" && now.holders?.includes(child.pid) ? now : null;
  }, "the new window's endpoint answers and is held by it");
  assert.ok(found.holders.includes(open.pid), JSON.stringify(found.holders));
  assert.equal(older.exitCode ?? (await new Promise((resolve) => older.once("exit", resolve))), 0);
  assert.equal(existsSync(join(state, "holders.json")), true);
});
