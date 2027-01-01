// A Pi that cannot own the endpoint, because it is a delegated run (PI_DELEGATED_RUN=1) or because it cannot write
// the state folder, uses a running endpoint and never starts one. It takes no lock, starts no process (no endpoint,
// no model-list refresh, no usage reading), writes no usage file for a router and prints nothing for what it skips.
// With no endpoint running until the start wait ends, its request fails with one error that names the start command. Each case runs the
// extension in a process of its own, with its own port and state folder, and a stand-in for the endpoint's Python
// that records every call. Shared core.
import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { chmodSync, existsSync, mkdirSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { connect, createServer as createNetServer } from "node:net";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";
import { listMatchingPids, tempDir } from "./temp-dir.mjs";

const root = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const CONFIG = JSON.parse(readFileSync(join(root, "bridge.json"), "utf8"));
const ENV = CONFIG.envPrefix;
const PROVIDER = CONFIG.provider;
const INSTANCE = "a".repeat(32);
const PREFIX = `/_pi/instance/${INSTANCE}`;

/** A free port. @returns {Promise<number>} */
const freePort = () =>
  new Promise((resolve) => {
    const probe = createNetServer();
    probe.listen(0, "127.0.0.1", () => {
      const address = probe.address();
      probe.close(() => resolve(typeof address === "object" && address ? address.port : 0));
    });
  });

const home = tempDir("bridge-delegated-");
const port = await freePort();
const state = join(home, "state");
const agent = join(home, "agent");
const xdgState = join(home, "xdg-state");
const sandboxState = join(xdgState, "pi-subagent-sandbox");
const calls = join(home, "calls");
// Every process the extension would start runs through this stand-in, which records the call and fails.
const python = join(home, "python");
writeFileSync(python, `#!/bin/sh\necho "$*" >> "${calls}"\nexit 3\n`, { mode: 0o755 });
process.env.HOME = home;
process.env.XDG_STATE_HOME = xdgState;
process.env[`${ENV}_PORT`] = String(port);
process.env[`${ENV}_STATE_DIR`] = state;
process.env[`${ENV}_PYTHON`] = python;
process.env.PI_CODING_AGENT_DIR = agent;
delete process.env.PI_DELEGATED_RUN;

// A saved model list and a usage reading, as an endpoint outside the run left them; and a sandbox state folder, so an
// extension that writes usage files would write them.
mkdirSync(join(state, "catalog"), { recursive: true });
// A saved model this package serves: one of a family that bridge.json does not name counts as nothing saved.
const SAVED_MODEL = `${CONFIG.modelFamilies?.[0] ?? "model"}-a`;
writeFileSync(
  join(state, "catalog", `${PROVIDER}.json`),
  JSON.stringify({
    schema: `${CONFIG.schemaPrefix}.catalog.v1`,
    provider: PROVIDER,
    models: [{ id: SAVED_MODEL, name: SAVED_MODEL, contextWindow: 100_000, maxTokens: 1000 }],
  }),
);
const reading = { provider: PROVIDER, status: "available", observedAt: Date.now() - 3_600_000, rows: [] };
writeFileSync(join(state, "usage.json"), JSON.stringify(reading));
mkdirSync(sandboxState, { recursive: true });

const ext = await import("../../extensions/index.ts");
const mine = ext.endpointIdentity();

/** The paths every stand-in endpoint was asked for, such as a drain. @type {string[]} */
const asked = [];

/**
 * A stand-in for this Pi's own endpoint, running outside the run: it answers /status with the extension's identity,
 * or with `identity` in its place.
 * @param {Record<string, unknown>} [identity]
 * @param {Record<string, unknown>} [status]
 * @param {() => void} [afterStatus]
 */
async function runningEndpoint(identity = mine, status = {}, afterStatus = () => {}) {
  const server = createServer((request, response) => {
    const path = new URL(request.url ?? "/", "http://127.0.0.1").pathname;
    asked.push(path.startsWith(`${PREFIX}/`) ? path.slice(PREFIX.length) : path);
    request.resume();
    request.on("end", () => {
      response.setHeader("content-type", "application/json");
      response.end(
        JSON.stringify({
          package: CONFIG.package,
          protocol: 2,
          version: "test",
          pid: 4242,
          instance: INSTANCE,
          holders: [],
          recorded: true,
          sessions: [],
          ...identity,
          ...status,
        }),
        afterStatus,
      );
    });
  });
  await new Promise((resolve) => server.listen(port, "127.0.0.1", () => resolve(undefined)));
  return {
    close: () =>
      new Promise((resolve) => {
        server.closeAllConnections?.();
        server.close(() => resolve(undefined));
      }),
  };
}

// The extension in a process of its own: a session starts with one of this provider's models selected (which starts
// the model-list refresh, the usage reading and the endpoint's warm start), then a request asks for the endpoint and
// a forced usage reading follows.
const runner = join(home, "runner.mjs");
writeFileSync(
  runner,
  `import { copyFileSync, rmSync, writeFileSync } from "node:fs";
import { registerHooks } from "node:module";
import { Socket } from "node:net";
// As Pi does for a new conversation, "fresh" loads every file of the extension again.
registerHooks({
  resolve(specifier, context, next) {
    const found = next(specifier, context);
    const again = context.parentURL?.endsWith("?fresh") && found.url.includes("/extensions/");
    return again && !found.url.includes("?") ? { ...found, url: found.url + "?fresh" } : found;
  },
});
const keptAnswer = Symbol.for(${JSON.stringify(`${CONFIG.package}.login-keychain-locked`)});
const file = ${JSON.stringify(pathToFileURL(join(root, "extensions", "index.ts")).href)};
let ext = await import(file);
let handlers = {};
let models = [];
const notices = [];
const load = () => {
  handlers = {};
  ext.default({
    on: (name, handler) => { handlers[name] = handler; },
    registerProvider: (_name, provider) => { models = provider.models.map(({ id }) => id); },
    registerCommand: () => {},
    events: { on: () => () => {}, emit: () => {} },
  });
};
load();
const ctx = {
  sessionManager: { getSessionId: () => "s1", getBranch: () => [], getEntries: () => [] },
  model: { provider: ${JSON.stringify(PROVIDER)}, id: ${JSON.stringify(SAVED_MODEL)} },
  ui: { setStatus: () => {}, notify: (text) => { notices.push(text); } },
};
handlers.session_start({}, ctx);
// The first conversation's questions have time to end. Then a new conversation in the same process.
await new Promise((resolve) => setTimeout(resolve, 300));
await handlers.session_shutdown({ reason: "new" });
ext = await import(file + "?fresh");
load();
handlers.session_start({ reason: "new" }, ctx);
let result;
if (process.env.BRIDGE_TEST_REFUSED) {
  // Says when the request below finds the port closed.
  const connect = Socket.prototype.connect;
  Socket.prototype.connect = function (...args) {
    this.once("error", (error) => {
      if (error.code === "ECONNREFUSED") writeFileSync(process.env.BRIDGE_TEST_REFUSED, "");
    });
    return connect.apply(this, args);
  };
}
if (process.env.BRIDGE_TEST_QUICK_CLOCK) {
  // The start wait ends after a thirtieth of its time.
  const now = Date.now;
  const began = now();
  Date.now = () => began + (now() - began) * 30;
}
try {
  const found = await ext.ensureEndpoint();
  result = { pid: found.pid };
} catch (error) {
  result = { error: String(error?.message ?? error) };
}
if (process.env.BRIDGE_TEST_OLD_READING) {
  // The session start's question has ended. The saved reading is old again and the kept answer has expired, so the
  // reading below asks the Keychain itself.
  await globalThis[keptAnswer]?.locked;
  copyFileSync(process.env.BRIDGE_TEST_OLD_READING, process.env.${ENV}_STATE_DIR + "/usage.json");
  delete globalThis[keptAnswer];
}
const usage = await ext.readUsage(process.env.BRIDGE_TEST_UNFORCED !== "1");
result.usageObservedAt = usage?.observedAt ?? null;
if (process.env.BRIDGE_TEST_LOCKS_LATER) {
  result.noticesWhileOpen = notices.length;
  rmSync(process.env.BRIDGE_TEST_LOCKS_LATER);
  // The kept answer has expired.
  delete globalThis[keptAnswer];
  handlers.turn_end({}, ctx);
}
// Background work the session start began (a refresh, a usage reading) has time to run.
await new Promise((resolve) => setTimeout(resolve, 1500));
await handlers.session_shutdown({ reason: "quit" });
Object.assign(result, { models, notices });
process.stdout.write(JSON.stringify(result));
process.exit(0);
`,
);

/**
 * Runs the extension's process, without blocking this one, which serves the stand-in endpoint.
 * @param {Record<string, string>} extra @param {string[]} [prefix] a program to run the extension's process under
 * @returns {Promise<{ status: number | null, stdout: string, stderr: string, parsed: any }>}
 */
function runExtension(extra, prefix = []) {
  const program = prefix.length ? prefix[0] : process.execPath;
  const args = prefix.length ? [...prefix.slice(1), process.execPath, runner] : [runner];
  return new Promise((resolve) => {
    const child = spawn(program, args, {
      env: { ...process.env, [`${ENV}_PORT`]: String(port), ...extra },
      stdio: ["ignore", "pipe", "pipe"],
    });
    let stdout = "";
    let stderr = "";
    child.stdout.on("data", (chunk) => {
      stdout += chunk;
    });
    child.stderr.on("data", (chunk) => {
      stderr += chunk;
    });
    child.on("exit", (status) => resolve({ status, stdout, stderr, parsed: JSON.parse(stdout || "{}") }));
  });
}

/** The state folder's modification time: creating or removing any file in it (a lock, a log) changes it. */
const stamp = () => statSync(state, { bigint: true }).mtimeNs;
const callsMade = () => (existsSync(calls) ? readFileSync(calls, "utf8") : "");
const portRefuses = () =>
  new Promise((resolve) => {
    const socket = connect(port, "127.0.0.1");
    socket.once("connect", () => {
      socket.destroy();
      resolve(false);
    });
    socket.once("error", () => resolve(true));
  });
/** The processes whose command line names this test's port as an endpoint's. */
const endpointProcesses = () => listMatchingPids(`serve --port ${port}`).map((pid) => String(pid));

/** @param {import("node:test").TestContext} t */
function fresh(t) {
  writeFileSync(calls, "");
  rmSync(join(sandboxState, "usage.d"), { recursive: true, force: true });
  t.after(() => {
    chmodSync(state, 0o700);
  });
}

/** Asserts that the run started nothing, wrote nothing and printed nothing. @param {any} run @param {bigint} before */
function assertNothingTouched(run, before) {
  assert.equal(run.status, 0, run.stderr);
  assert.equal(run.stderr, "", "nothing on standard error");
  assert.equal(callsMade(), "", "no process started (no endpoint, no model-list refresh, no usage reading)");
  assert.equal(stamp(), before, "nothing created or removed in the state folder (no lock file)");
  assert.equal(existsSync(join(sandboxState, "usage.d")), false, "no sandbox usage file written");
  assert.equal(JSON.parse(readFileSync(join(state, "usage.json"), "utf8")).observedAt, reading.observedAt);
}

test("a delegated run uses the running endpoint and starts, locks and writes nothing", async (t) => {
  fresh(t);
  const endpoint = await runningEndpoint();
  t.after(() => endpoint.close());
  asked.length = 0;
  const before = stamp();
  const run = await runExtension({ PI_DELEGATED_RUN: "1" });
  assert.equal(run.parsed.pid, 4242, JSON.stringify(run.parsed));
  assert.equal(run.parsed.usageObservedAt, reading.observedAt, "the saved usage reading is used");
  assertNothingTouched(run, before);
  assert.equal(asked.includes("/v1/hold"), false, "a delegated run never holds the endpoint");
});

test("a delegated run waits through an endpoint handover without touching it", async (t) => {
  fresh(t);
  asked.length = 0;
  const before = stamp();
  let replies = 0;
  let allowExit = () => {};
  const polled = new Promise((resolve) => {
    allowExit = () => resolve(undefined);
  });
  const draining = await runningEndpoint(mine, { draining: true }, () => {
    if (++replies === 2) allowExit();
  });
  const running = runExtension({ PI_DELEGATED_RUN: "1" });
  try {
    await Promise.race([polled, running]);
    assert.ok(replies >= 2, "the delegated run polled the draining endpoint again");
  } finally {
    await draining.close();
  }
  assert.ok(await portRefuses(), "the old endpoint no longer listens");
  await new Promise((resolve) => setTimeout(resolve, 400));
  const replacement = await runningEndpoint(mine, { pid: 4343, instance: "b".repeat(32) });
  t.after(() => replacement.close());
  const run = await running;
  assert.equal(run.parsed.pid, 4343, JSON.stringify(run.parsed));
  assertNothingTouched(run, before);
  assert.ok(
    asked.every((path) => path === "/status"),
    JSON.stringify(asked),
  );
});

test("a delegated run whose first look finds the port closed between two endpoints is answered by the new one", async (t) => {
  fresh(t);
  asked.length = 0;
  const before = stamp();
  const refused = join(home, "refused");
  t.after(() => rmSync(refused, { force: true }));
  let ended = false;
  const running = runExtension({ PI_DELEGATED_RUN: "1", BRIDGE_TEST_REFUSED: refused }).finally(() => {
    ended = true;
  });
  while (!existsSync(refused) && !ended) await new Promise((resolve) => setTimeout(resolve, 20));
  assert.ok(existsSync(refused), "the request found the port closed");
  const replacement = await runningEndpoint(mine, { pid: 4343, instance: "b".repeat(32) });
  t.after(() => replacement.close());
  const run = await running;
  assert.equal(run.parsed.pid, 4343, JSON.stringify(run.parsed));
  assertNothingTouched(run, before);
  assert.ok(
    asked.every((path) => path === "/status"),
    JSON.stringify(asked),
  );
});

test("a delegated run with no endpoint running fails with one error that names the start command", async (t) => {
  fresh(t);
  const before = stamp();
  const run = await runExtension({ PI_DELEGATED_RUN: "1", BRIDGE_TEST_QUICK_CLOCK: "1" });
  const message = String(run.parsed.error);
  assert.match(message, /no .*endpoint is running for this delegated run/);
  assert.ok(message.includes(ext.START_COMMAND), message);
  assert.doesNotMatch(message, /permissions/);
  assertNothingTouched(run, before);
  assert.equal(await portRefuses(), true, "nothing listens on the port");
  assert.deepEqual(endpointProcesses(), []);
});

test("delegated Pi accepts another state folder, checkout and code, but read-only Pi requires its own", async (t) => {
  fresh(t);
  const endpoint = await runningEndpoint({
    state_dir: join(home, "other-state"),
    root: join(home, "other-root"),
    code: "old",
  });
  t.after(() => endpoint.close());
  asked.length = 0;
  const before = stamp();
  const delegated = await runExtension({ PI_DELEGATED_RUN: "1" });
  assert.equal(delegated.parsed.pid, 4242);
  assertNothingTouched(delegated, before);
  chmodSync(state, 0o500);
  const readOnly = await runExtension({});
  assert.match(readOnly.parsed.error, new RegExp(`${ENV}_PORT`));
  assertNothingTouched(readOnly, before);
  assert.ok(asked.every((path) => path === "/status"));
});

/** @type {[Record<string, unknown>, RegExp][]} */
const refusedIdentities = [
  [{ protocol: 1 }, /speaks protocol 1/],
  [{ package: "example-foreign" }, /program that is not/],
  [{ instance: "bad" }, /cannot be identified safely/],
];
for (const [identity, error] of refusedIdentities) {
  test(`delegated Pi refuses a different ${Object.keys(identity)[0]}`, async (t) => {
    fresh(t);
    const endpoint = await runningEndpoint({ ...mine, ...identity });
    t.after(() => endpoint.close());
    const before = stamp();
    const run = await runExtension({ PI_DELEGATED_RUN: "1" });
    assert.match(run.parsed.error, error);
    assertNothingTouched(run, before);
  });
}

test("delegated Pi waits for the replacement but sends a bound turn back to a draining endpoint", async (t) => {
  fresh(t);
  // The bound conversation's session holds tool calls, so the draining endpoint still takes its turn.
  const identity = {
    ...mine,
    draining: true,
    sessions: [{ conversation: "bound", state: "held" }],
    instance: INSTANCE,
  };
  const endpoint = await runningEndpoint(identity);
  t.after(() => endpoint.close());
  asked.length = 0;
  const environment = { PI_DELEGATED_RUN: "1" };
  const bound = { conversation: "bound", instance: INSTANCE, pid: 4242 };
  const active = await ext.ensureEndpoint(undefined, bound, environment);
  assert.equal(active.draining, true);
  const waiting = ext.ensureEndpoint(undefined, undefined, environment);
  while (asked.length < 2) await new Promise((resolve) => setTimeout(resolve, 10));
  await endpoint.close();
  // The first endpoint may be gone before the replacement takes the port.
  await new Promise((resolve) => setTimeout(resolve, 300));
  const replacement = await runningEndpoint({ ...mine, instance: "b".repeat(32) });
  t.after(() => replacement.close());
  assert.equal((await waiting).instance, "b".repeat(32));
  assert.ok(asked.every((path) => path === "/status"));
});

test("a Pi that cannot write the state folder uses the running endpoint and starts, locks and writes nothing", async (t) => {
  fresh(t);
  const endpoint = await runningEndpoint();
  t.after(() => endpoint.close());
  chmodSync(state, 0o500);
  asked.length = 0;
  const before = stamp();
  const run = await runExtension({});
  assert.equal(run.parsed.pid, 4242, JSON.stringify(run.parsed));
  assertNothingTouched(run, before);
  assert.equal(asked.includes("/v1/hold"), false, "a Pi that cannot write the state folder never holds the endpoint");
});

test("a Pi that cannot write the state folder, with no endpoint running, names the folder and the start command", async (t) => {
  fresh(t);
  chmodSync(state, 0o500);
  const before = stamp();
  const run = await runExtension({ BRIDGE_TEST_QUICK_CLOCK: "1" });
  const message = String(run.parsed.error);
  assert.match(message, /no .*endpoint is running/);
  assert.ok(message.includes(state), message);
  assert.match(message, /not writable/);
  assert.ok(message.includes(ext.START_COMMAND), message);
  assert.doesNotMatch(message, /permissions/);
  assertNothingTouched(run, before);
  assert.equal(await portRefuses(), true, "nothing listens on the port");
  assert.deepEqual(endpointProcesses(), []);
});

test("an ordinary Pi still refreshes the model list, reads usage itself and holds the endpoint", async (t) => {
  fresh(t);
  const endpoint = await runningEndpoint();
  t.after(() => endpoint.close());
  asked.length = 0;
  const run = await runExtension({});
  assert.equal(run.parsed.pid, 4242, JSON.stringify(run.parsed));
  assert.ok(asked.includes("/v1/hold"), "an ordinary Pi holds the endpoint");
  assert.match(callsMade(), /models --refresh/);
  assert.match(callsMade(), /usage/);
  assert.equal(existsSync(join(sandboxState, "usage.d")), true, "the sandbox usage file is written");
});

/**
 * The settings of a Mac session that cannot open the login Keychain, as over SSH, and the number of times it was asked.
 * `first` is what the program that is asked does before it answers.
 * @param {import("node:test").TestContext} t @param {string} [first]
 */
function lockedKeychain(t, first = "") {
  const folder = tempDir("bridge-locked-keychain-", t);
  const log = join(folder, "asked");
  const security = join(folder, "security");
  writeFileSync(log, "");
  writeFileSync(
    security,
    `#!/bin/sh\necho "$1" >> "${log}"\n${first}\necho "security: SecKeychainCopySettings: User interaction is not allowed." >&2\nexit 36\n`,
    { mode: 0o755 },
  );
  mkdirSync(join(folder, "Library", "Keychains"), { recursive: true });
  writeFileSync(join(folder, "Library", "Keychains", "login.keychain-db"), "");
  return {
    env: { HOME: folder, [`${ENV}_SECURITY`]: security, [`${ENV}_SIGN_IN_FILES`]: "" },
    asked: () => readFileSync(log, "utf8").split("\n").filter(Boolean).length,
  };
}

test("a Pi that cannot open the login Keychain keeps the saved list and usage, and asks the Keychain once", {
  skip: process.platform !== "darwin",
}, async (t) => {
  fresh(t);
  const endpoint = await runningEndpoint();
  t.after(() => endpoint.close());
  asked.length = 0;
  const keychain = lockedKeychain(t);
  const run = await runExtension({ ...keychain.env, BRIDGE_TEST_UNFORCED: "1" });
  assert.equal(run.parsed.pid, 4242, JSON.stringify(run.parsed));
  assert.equal(callsMade(), "", "no model-list refresh and no usage reading, which would ask the Keychain again");
  assert.equal(run.parsed.usageObservedAt, reading.observedAt, "the saved reading is used");
  assert.deepEqual(run.parsed.models, [SAVED_MODEL], "the saved model stays offered in the new conversation");
  assert.equal(run.parsed.notices.length, 1, "one notice for the whole process");
  assert.match(run.parsed.notices[0], /askLockedKeychain/, "it names the setting");
  assert.doesNotMatch(run.parsed.notices[0], /\{\w+\}/, "every field is filled in");
  assert.ok(asked.includes("/v1/hold"), "it still holds the endpoint, unlike a Pi that may not own it");
  assert.equal(keychain.asked(), 1, "one question for the whole process, over two conversations");
});

test("with askLockedKeychain on, a Pi that cannot open the login Keychain asks as any other does", {
  skip: process.platform !== "darwin",
}, async (t) => {
  fresh(t);
  const endpoint = await runningEndpoint();
  t.after(() => endpoint.close());
  const folder = tempDir("bridge-ask-locked-", t);
  writeFileSync(join(folder, `${CONFIG.package}.json`), JSON.stringify({ askLockedKeychain: true }));
  const run = await runExtension({ ...lockedKeychain(t).env, PI_CODING_AGENT_DIR: folder, BRIDGE_TEST_UNFORCED: "1" });
  assert.match(callsMade(), /models --refresh/);
  assert.match(callsMade(), /usage/);
  assert.deepEqual(run.parsed.notices, []);
});

test("a forced usage reading is asked for although the login Keychain cannot be opened", {
  skip: process.platform !== "darwin",
}, async (t) => {
  fresh(t);
  const endpoint = await runningEndpoint();
  t.after(() => endpoint.close());
  await runExtension(lockedKeychain(t).env);
  assert.match(callsMade(), /usage/);
  assert.doesNotMatch(callsMade(), /models --refresh/);
});

test("a Pi that cannot open the login Keychain still asks for a list and a reading when none was ever saved", {
  skip: process.platform !== "darwin",
}, async (t) => {
  fresh(t);
  const endpoint = await runningEndpoint();
  t.after(() => endpoint.close());
  const empty = join(tempDir("bridge-no-saved-", t), "state");
  mkdirSync(empty, { recursive: true });
  await runExtension({ ...lockedKeychain(t).env, [`${ENV}_STATE_DIR`]: empty, BRIDGE_TEST_UNFORCED: "1" });
  assert.match(callsMade(), /models --refresh/);
  assert.match(callsMade(), /usage/);
});

test("with a saved usage reading and no saved list, a Pi that cannot open the login Keychain says so too", {
  skip: process.platform !== "darwin",
}, async (t) => {
  fresh(t);
  const endpoint = await runningEndpoint();
  t.after(() => endpoint.close());
  const partial = join(tempDir("bridge-usage-only-", t), "state");
  mkdirSync(partial, { recursive: true });
  writeFileSync(join(partial, "usage.json"), JSON.stringify(reading));
  const run = await runExtension({
    ...lockedKeychain(t).env,
    [`${ENV}_STATE_DIR`]: partial,
    BRIDGE_TEST_UNFORCED: "1",
  });
  assert.doesNotMatch(callsMade(), /usage/);
  assert.equal(run.parsed.notices.length, 1, JSON.stringify(run.parsed));
});

test("a Pi whose login Keychain locks later says so then", { skip: process.platform !== "darwin" }, async (t) => {
  fresh(t);
  const endpoint = await runningEndpoint();
  t.after(() => endpoint.close());
  const open = join(tempDir("bridge-open-keychain-", t), "open");
  writeFileSync(open, "");
  const { env } = lockedKeychain(t, `[ -f "${open}" ] && exit 0`);
  const run = await runExtension({ ...env, BRIDGE_TEST_UNFORCED: "1", BRIDGE_TEST_LOCKS_LATER: open });
  assert.equal(run.parsed.noticesWhileOpen, 0, JSON.stringify(run.parsed));
  assert.equal(run.parsed.notices.length, 1, JSON.stringify(run.parsed));
});

test("a usage reading that arrives while the Keychain is asked about is used and not read again", {
  skip: process.platform !== "darwin",
}, async (t) => {
  fresh(t);
  const endpoint = await runningEndpoint();
  t.after(() => endpoint.close());
  const own = join(tempDir("bridge-newer-usage-", t), "state");
  mkdirSync(own, { recursive: true });
  const file = join(own, "usage.json");
  writeFileSync(file, JSON.stringify(reading));
  const now = Date.now();
  const old = `${file}.old`;
  writeFileSync(old, JSON.stringify(reading));
  const newer = `${file}.newer`;
  writeFileSync(newer, JSON.stringify({ ...reading, observedAt: now, checkedAt: now }));
  // The keychain is open, and the background service saves a reading before that answer comes.
  const keychain = lockedKeychain(t, `cp "${newer}" "${file}"; exit 0`);
  const run = await runExtension({
    ...keychain.env,
    [`${ENV}_STATE_DIR`]: own,
    BRIDGE_TEST_UNFORCED: "1",
    BRIDGE_TEST_OLD_READING: old,
  });
  assert.equal(keychain.asked(), 2, "the session start asks, and so does the reading the runner asks for");
  assert.equal(run.parsed.usageObservedAt, now, JSON.stringify(run.parsed));
  assert.doesNotMatch(callsMade(), /usage/);
});

test("without a program of its own to ask, the bridge asks through its own question and never runs security", {
  skip: process.platform !== "darwin",
}, async (t) => {
  // An empty file is no Keychain, so macOS answers with an error code, and nothing real is asked.
  const { env } = lockedKeychain(t);
  const state = await import(`../../extensions/endpoint.ts`).then(({ keychainState }) =>
    keychainState({ HOME: env.HOME, PATH: "/usr/bin:/bin" }),
  );
  assert.equal(state.state, "unknown", JSON.stringify(state));
  assert.match(state.said, /SecKeychainGetStatus/);
});

// A sandbox that refuses writes to the state folder, as an operating-system sandbox around a delegated run does,
// with no marker set: the extension finds the folder not writable and starts nothing.
const sandbox = "/usr/bin/sandbox-exec";
const sandboxWorks =
  existsSync(sandbox) && spawnSync(sandbox, ["-p", "(version 1)(allow default)", "/usr/bin/true"]).status === 0;
test("inside a sandbox that refuses writes to the state folder, the start path spawns nothing", {
  skip: sandboxWorks ? false : "no working /usr/bin/sandbox-exec here",
}, async (t) => {
  fresh(t);
  const profile = `(version 1)(allow default)(deny file-write* (subpath ${JSON.stringify(state)}))`;
  const before = stamp();
  const run = await runExtension({ BRIDGE_TEST_QUICK_CLOCK: "1" }, [sandbox, "-p", profile]);
  const message = String(run.parsed.error);
  assert.match(message, /no .*endpoint is running/);
  assert.match(message, /not writable/);
  assertNothingTouched(run, before);
  assert.equal(await portRefuses(), true, "nothing listens on the port");
  assert.deepEqual(endpointProcesses(), []);
});

test("inside a sandbox that refuses writes where the state folder would be, with no folder yet, nothing is spawned", {
  skip: sandboxWorks ? false : "no working /usr/bin/sandbox-exec here",
}, async (t) => {
  fresh(t);
  // The folder and its parent do not exist; the folder above them is writable, and the sandbox refuses only the
  // subtree where the state folder would be created.
  const absent = join(home, "absent", "state");
  const profile = `(version 1)(allow default)(deny file-write* (subpath ${JSON.stringify(join(home, "absent"))}))`;
  const run = await runExtension({ [`${ENV}_STATE_DIR`]: absent, BRIDGE_TEST_QUICK_CLOCK: "1" }, [
    sandbox,
    "-p",
    profile,
  ]);
  const message = String(run.parsed.error);
  assert.match(message, /no .*endpoint is running/);
  assert.match(message, /not writable/);
  assert.equal(run.stderr, "", "nothing on standard error");
  assert.equal(callsMade(), "", "no process started (no endpoint, no model-list refresh, no usage reading)");
  assert.equal(existsSync(join(home, "absent")), false, "nothing created");
  assert.equal(existsSync(join(sandboxState, "usage.d")), false, "no sandbox usage file written");
  assert.equal(await portRefuses(), true, "nothing listens on the port");
});

/**
 * A stand-in endpoint that accepts connections and holds every request unanswered until the test calls `answer`;
 * from then on it answers /status with the extension's identity. `abandoned` counts the held requests the asker gave
 * up on and closed, each one a look that found the endpoint silent.
 */
async function silentEndpoint() {
  /** @type {import("node:http").ServerResponse[]} */
  const waiting = [];
  let answering = false;
  const reply = (/** @type {import("node:http").ServerResponse} */ response) => {
    if (response.writableEnded || response.destroyed) return;
    response.setHeader("content-type", "application/json");
    response.end(
      JSON.stringify({
        package: CONFIG.package,
        protocol: 2,
        version: "test",
        ...mine,
        pid: 4343,
        instance: INSTANCE,
        holders: [],
        recorded: true,
        sessions: [],
      }),
    );
  };
  let abandoned = 0;
  const server = createServer((request, response) => {
    request.resume();
    request.on("end", () => {
      if (answering) return reply(response);
      waiting.push(response);
      response.on("close", () => {
        if (!response.writableEnded) abandoned += 1;
      });
    });
  });
  await new Promise((resolve) => server.listen(port, "127.0.0.1", () => resolve(undefined)));
  return {
    abandoned: () => abandoned,
    answer: () => {
      answering = true;
      for (const response of waiting.splice(0)) reply(response);
    },
    close: () =>
      new Promise((resolve) => {
        server.closeAllConnections?.();
        server.close(() => resolve(undefined));
      }),
  };
}

test("a delegated run waits for an endpoint that listens but does not answer yet, then uses it", async (t) => {
  fresh(t);
  const endpoint = await silentEndpoint();
  t.after(() => endpoint.close());
  const running = runExtension({ PI_DELEGATED_RUN: "1" });
  // The run has found the endpoint silent at least once (it gave up on a request) and asks again: only now does the
  // endpoint begin to answer.
  while (endpoint.abandoned() < 1) await new Promise((resolve) => setTimeout(resolve, 20));
  endpoint.answer();
  const run = await running;
  assert.equal(run.parsed.pid, 4343, JSON.stringify(run.parsed));
  assert.equal(callsMade(), "", "nothing started");
});

test("a delegated run gives up on an endpoint that never answers when the start wait ends", async (t) => {
  fresh(t);
  const endpoint = await silentEndpoint();
  t.after(() => endpoint.close());
  const begun = Date.now();
  const run = await runExtension({ PI_DELEGATED_RUN: "1" });
  const message = String(run.parsed.error);
  // It gave up only when the start path's own wait ended: START_TIMEOUT_MS, 15 s, in extensions/endpoint.ts.
  assert.ok(Date.now() - begun >= 15_000, `gave up after ${Date.now() - begun} ms`);
  assert.match(message, new RegExp(`endpoint on port ${port} did not answer within 15 s`));
  // What each status request got, and the longest this Pi's own event loop was held up.
  assert.match(
    message,
    /did not answer within 15 s \((\d+) unanswered status requests: \1 got no answer within 0\.8 s; this Pi's event loop was held up for at most \d+ ms at a time\), and /,
  );
  assert.ok(message.includes(ext.START_COMMAND), message);
  assert.ok(endpoint.abandoned() >= 2, "it kept asking while it waited");
  assert.equal(callsMade(), "", "nothing started");
});
