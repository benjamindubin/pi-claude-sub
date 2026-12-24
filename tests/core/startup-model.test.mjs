// New sessions start on the newest release of the saved default's line, keeping the thinking level and showing a
// one-time plain notice remembered in the state folder.
import assert from "node:assert/strict";
import { existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { tempDir } from "./temp-dir.mjs";

const root = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const CONFIG = JSON.parse(readFileSync(join(root, "bridge.json"), "utf8"));
const home = tempDir("bridge-startup-model-");
const agent = join(home, "agent");
const state = join(home, "state");
mkdirSync(agent, { recursive: true });
mkdirSync(state, { recursive: true });

process.env.HOME = home;
process.env.PI_CODING_AGENT_DIR = agent;
process.env[`${CONFIG.envPrefix}_STATE_DIR`] = state;
process.env[`${CONFIG.envPrefix}_PORT`] = "9";
delete process.env.PI_DELEGATED_RUN;
delete process.env[`${CONFIG.envPrefix}_CATALOG_DIR`];

// A fast stub so background discovery/usage never blocks or invokes the real endpoint.
const fakePython = join(home, "python");
writeFileSync(fakePython, "#!/bin/sh\nexit 0\n", { mode: 0o755 });
process.env[`${CONFIG.envPrefix}_PYTHON`] = fakePython;

const ext = await import("../../extensions/index.ts");
const extension = ext.default;

/**
 * @param {string} id
 * @param {string} [name]
 * @param {string} [provider]
 */
function model(id, name = id, provider = CONFIG.provider) {
  return { provider, id, name, api: `${provider}-api` };
}

/**
 * Create a fake Pi host and invoke `session_start`.
 * @param {{
 *   reason?: string,
 *   selected: any,
 *   registered: any[],
 *   thinkingLevel?: string,
 *   resetThinkingOnSetModel?: string,
 *   setModelResult?: boolean | Promise<boolean>,
 *   entries?: any[],
 *   header?: any,
 *   hasUI?: boolean,
 * }} options
 */
async function startSession(options) {
  /** @type {Map<string, Function[]>} */
  const handlers = new Map();
  /** @type {any[]} */
  const setModelCalls = [];
  /** @type {string[]} */
  const setThinkingCalls = [];
  /** @type {{ message: string, type: string }[]} */
  const notices = [];
  let currentThinking = options.thinkingLevel ?? "high";
  let currentModel = options.selected;
  const api = {
    /** @param {string} name @param {Function} fn */
    on: (name, fn) => handlers.set(name, [...(handlers.get(name) ?? []), fn]),
    events: { on: () => () => {}, emit: () => {} },
    registerProvider() {},
    getThinkingLevel: () => currentThinking,
    /** @param {string} level */
    setThinkingLevel: (level) => {
      currentThinking = level;
      setThinkingCalls.push(level);
    },
    /** @param {any} next */
    setModel: async (next) => {
      setModelCalls.push(next);
      const ok = options.setModelResult !== undefined ? await options.setModelResult : true;
      if (ok) {
        currentModel = next;
        if (options.resetThinkingOnSetModel !== undefined) currentThinking = options.resetThinkingOnSetModel;
      }
      return ok;
    },
  };
  const ctx = {
    get model() {
      return currentModel;
    },
    modelRegistry: {
      getAll: () => options.registered,
      /** @param {string} provider @param {string} id */
      find: (provider, id) => options.registered.find((m) => m.provider === provider && m.id === id),
    },
    sessionManager: {
      getSessionId: () => "s1",
      getBranch: () => [],
      getEntries: () => options.entries ?? [],
      getHeader: () => options.header ?? { type: "session", id: "s1" },
    },
    ...(options.hasUI === undefined ? {} : { hasUI: options.hasUI }),
    ui: {
      setStatus() {},
      /** @param {string} message @param {string} type */
      notify(message, type) {
        notices.push({ message, type });
      },
    },
  };
  extension(/** @type {any} */ (api));
  const event = options.reason === undefined ? {} : { type: "session_start", reason: options.reason };
  for (const fn of handlers.get("session_start") ?? []) await fn(event, ctx);
  for (const fn of handlers.get("session_shutdown") ?? []) await fn({ reason: "quit" });
  return { setModelCalls, setThinkingCalls, currentThinking, currentModel, notices };
}

function clearSwitchMemory() {
  rmSync(join(state, "startup-switches.json"), { force: true });
}

test("switches to the newest release of the same line on startup and new, keeping thinking level", async () => {
  clearSwitchMemory();
  const oldOpus = model("claude-opus-5-5", "Claude Opus 5.5");
  const newOpus = model("claude-opus-5-6", "Claude Opus 5.6");
  const sonnet = model("claude-sonnet-6", "Claude Sonnet 6");

  const startup = await startSession({
    reason: "startup",
    selected: oldOpus,
    registered: [oldOpus, newOpus, sonnet],
    thinkingLevel: "xhigh",
    resetThinkingOnSetModel: "medium",
  });
  assert.equal(startup.setModelCalls.length, 1);
  assert.equal(startup.setModelCalls[0].id, "claude-opus-5-6");
  assert.equal(startup.currentThinking, "xhigh");
  assert.deepEqual(startup.setThinkingCalls, ["xhigh"]);

  const fresh = await startSession({
    reason: "new",
    selected: oldOpus,
    registered: [oldOpus, newOpus],
    thinkingLevel: "low",
    resetThinkingOnSetModel: "high",
  });
  assert.equal(fresh.setModelCalls.length, 1);
  assert.equal(fresh.setModelCalls[0].id, "claude-opus-5-6");
  assert.equal(fresh.currentThinking, "low");
});

test("same-line matching handles numeric ordering (5-9 vs 5-10), mid-id versions, and dotted versions", async () => {
  clearSwitchMemory();
  const opus59 = model("claude-opus-5-9", "Claude Opus 5.9");
  const opus510 = model("claude-opus-5-10", "Claude Opus 5.10");
  const numericUp = await startSession({
    reason: "startup",
    selected: opus59,
    registered: [opus59, opus510],
  });
  assert.equal(numericUp.setModelCalls[0]?.id, "claude-opus-5-10");

  const alreadyNewest = await startSession({
    reason: "startup",
    selected: opus510,
    registered: [opus59, opus510],
  });
  assert.equal(alreadyNewest.setModelCalls.length, 0);

  const gemini4 = model("gemini-4-neon", "Gemini 4 Neon");
  const gemini5 = model("gemini-5-neon", "Gemini 5 Neon");
  const gemini6Flash = model("gemini-6-flash", "Gemini 6 Flash");
  const midVersion = await startSession({
    reason: "startup",
    selected: gemini4,
    registered: [gemini4, gemini5, gemini6Flash],
  });
  assert.equal(midVersion.setModelCalls[0]?.id, "gemini-5-neon");

  const muse10 = model("muse-wonder-full-1.0", "Muse Wonder Full 1.0");
  const muse11 = model("muse-wonder-full-1.1", "Muse Wonder Full 1.1");
  const museOther = model("muse-wonder-2.0", "Muse Wonder 2.0");
  const dotted = await startSession({
    reason: "startup",
    selected: muse10,
    registered: [muse10, muse11, museOther],
  });
  assert.equal(dotted.setModelCalls[0]?.id, "muse-wonder-full-1.1");
});

test("a dated snapshot never replaces its undated id, and an alias never replaces a versioned id", async () => {
  clearSwitchMemory();
  const base = model("claude-opus-5-5", "Claude Opus 5.5");
  const sameDated = model("claude-opus-5-5-20261201", "Claude Opus 5.5");
  const newerDated = model("claude-opus-5-6-20261201", "Claude Opus 5.6");
  const alias = model("opus", "Claude Opus (latest)");
  const unversioned = model("claude-opus", "Claude Opus");

  const withSnapshotsAndAliases = await startSession({
    reason: "startup",
    selected: base,
    registered: [base, sameDated, newerDated, alias, unversioned],
  });
  assert.equal(withSnapshotsAndAliases.setModelCalls.length, 0);

  // When both an undated newer release and a dated snapshot exist, the undated newer release is chosen.
  const newerUndated = model("claude-opus-5-6", "Claude Opus 5.6");
  const prefersUndated = await startSession({
    reason: "startup",
    selected: base,
    registered: [base, newerDated, newerUndated],
  });
  assert.equal(prefersUndated.setModelCalls[0]?.id, "claude-opus-5-6");
});

test("does not switch on resume, fork, reload, delegated run, explicit model flags, setting off, other provider, or no newer release", async () => {
  clearSwitchMemory();
  const oldOpus = model("claude-opus-5-5", "Claude Opus 5.5");
  const newOpus = model("claude-opus-5-6", "Claude Opus 5.6");
  const registered = [oldOpus, newOpus];

  for (const reason of ["resume", "fork", "reload"]) {
    const res = await startSession({ reason, selected: oldOpus, registered });
    assert.equal(res.setModelCalls.length, 0, `must not switch on ${reason}`);
  }

  // Delegated run
  process.env.PI_DELEGATED_RUN = "1";
  try {
    const res = await startSession({ reason: "startup", selected: oldOpus, registered });
    assert.equal(res.setModelCalls.length, 0, "must not switch in a delegated run");
  } finally {
    delete process.env.PI_DELEGATED_RUN;
  }

  // Explicit CLI flags
  const savedArgv = [...process.argv];
  try {
    for (const flags of [
      ["--model", "claude-opus-5-5"],
      ["--model=claude-opus-5-5"],
      ["--models", "claude-opus-*"],
      ["--models=claude-opus-*"],
      ["--provider", CONFIG.provider],
      [`--provider=${CONFIG.provider}`],
    ]) {
      process.argv = [savedArgv[0], savedArgv[1], ...flags];
      const res = await startSession({ reason: "startup", selected: oldOpus, registered });
      assert.equal(res.setModelCalls.length, 0, `must not switch with ${flags.join(" ")}`);
    }
    // Flags after `--` are prompt text, not CLI options.
    process.argv = [savedArgv[0], savedArgv[1], "--", "--model", "claude-opus-5-5"];
    const afterSeparator = await startSession({ reason: "startup", selected: oldOpus, registered });
    assert.equal(
      afterSeparator.setModelCalls[0]?.id,
      "claude-opus-5-6",
      "positional args after -- do not block switch",
    );
  } finally {
    process.argv = savedArgv;
  }

  // Setting off
  writeFileSync(ext.settingsPath(), JSON.stringify({ followNewestRelease: false }));
  try {
    const res = await startSession({ reason: "startup", selected: oldOpus, registered });
    assert.equal(res.setModelCalls.length, 0, "must not switch when followNewestRelease is false");
  } finally {
    rmSync(ext.settingsPath(), { force: true });
  }

  // Other provider
  const otherProvider = model("claude-opus-5-5", "Claude Opus 5.5", "other-provider");
  const otherRes = await startSession({ reason: "startup", selected: otherProvider, registered });
  assert.equal(otherRes.setModelCalls.length, 0, "must not switch another provider's model");

  // No newer release
  const noNewer = await startSession({ reason: "startup", selected: newOpus, registered });
  assert.equal(noNewer.setModelCalls.length, 0, "must not switch when already on newest release");
});

test("shows one plain notice from messages.json the first time a given switch happens and remembers it in the state folder", async () => {
  clearSwitchMemory();
  const v55 = model("claude-opus-5-5", "Claude Opus 5.5");
  const v56 = model("claude-opus-5-6", "Claude Opus 5.6");
  const v57 = model("claude-opus-5-7", "Claude Opus 5.7");

  const first = await startSession({ reason: "startup", selected: v55, registered: [v55, v56] });
  assert.deepEqual(first.notices, [
    { message: "Claude Opus 5.6 replaces Claude Opus 5.5 as the starting model.", type: "info" },
  ]);
  assert.equal(existsSync(join(state, "startup-switches.json")), true);

  // Second session with the same switch still switches, but does not repeat the notice.
  const second = await startSession({ reason: "new", selected: v55, registered: [v55, v56] });
  assert.equal(second.setModelCalls[0]?.id, "claude-opus-5-6");
  assert.deepEqual(second.notices, []);

  // A newer target is a new switch and shows its own notice once.
  const third = await startSession({ reason: "startup", selected: v55, registered: [v55, v56, v57] });
  assert.equal(third.setModelCalls[0]?.id, "claude-opus-5-7");
  assert.deepEqual(third.notices, [
    { message: "Claude Opus 5.7 replaces Claude Opus 5.5 as the starting model.", type: "info" },
  ]);
});

test("a startup model switch that finishes after /reload never touches the stale pi or ctx", async () => {
  clearSwitchMemory();
  const stale = { on: false };
  const STALE = "This extension ctx is stale after session replacement or reload.";
  /** @param {any} target @returns {any} */
  const staleable = (target) =>
    new Proxy(target, {
      get(obj, key, receiver) {
        if (stale.on && typeof key === "string" && key !== "then") throw new Error(STALE);
        const value = Reflect.get(obj, key, receiver);
        return value && typeof value === "object" ? staleable(value) : value;
      },
    });
  /** @type {(value: boolean) => void} */
  let finishSetModel = () => {};
  /** @type {Promise<boolean>} */
  const pendingSetModel = new Promise((resolve) => {
    finishSetModel = resolve;
  });
  /** @type {Map<string, Function[]>} */
  const handlers = new Map();
  /** @type {string[]} */
  const touched = [];
  const oldOpus = model("claude-opus-5-5", "Claude Opus 5.5");
  const newOpus = model("claude-opus-5-6", "Claude Opus 5.6");
  let setModelStarted = false;
  const pi = staleable({
    /** @param {string} name @param {Function} fn */
    on: (name, fn) => handlers.set(name, [...(handlers.get(name) ?? []), fn]),
    events: { on: () => () => {}, emit: () => {} },
    registerProvider() {},
    getThinkingLevel: () => "high",
    setThinkingLevel: () => touched.push("thinking"),
    setModel: () => {
      setModelStarted = true;
      return pendingSetModel;
    },
  });
  const ctx = staleable({
    model: oldOpus,
    modelRegistry: { getAll: () => [oldOpus, newOpus] },
    sessionManager: { getSessionId: () => "s1" },
    ui: { setStatus() {}, notify: () => touched.push("notify") },
  });
  /** @type {string[]} */
  const problems = [];
  /** @param {any} error */
  const onError = (error) => problems.push(String(error?.message ?? error));
  process.on("unhandledRejection", onError);
  process.on("uncaughtException", onError);
  try {
    extension(pi);
    const startPromises = (handlers.get("session_start") ?? []).map((fn) =>
      fn({ type: "session_start", reason: "startup" }, ctx),
    );
    for (const fn of handlers.get("session_shutdown") ?? []) await fn({ reason: "reload" });
    stale.on = true;
    finishSetModel(true);
    await Promise.all(startPromises);
    await new Promise((r) => setTimeout(r, 20));
    assert.equal(setModelStarted, true, "the startup switch began before /reload");
    assert.deepEqual(problems, []);
    assert.deepEqual(touched, []);
  } finally {
    process.off("unhandledRejection", onError);
    process.off("uncaughtException", onError);
  }
});

test("a session resumed, continued or forked from the command line keeps the model its conversation recorded", async () => {
  clearSwitchMemory();
  const oldOpus = model("claude-opus-5-5", "Claude Opus 5.5");
  const newOpus = model("claude-opus-5-6", "Claude Opus 5.6");
  const registered = [oldOpus, newOpus];
  const resumed = await startSession({
    reason: "startup",
    selected: oldOpus,
    registered,
    entries: [{ type: "model_change" }, { type: "message" }],
  });
  assert.equal(resumed.setModelCalls.length, 0, "a session with messages keeps its model");
  const forked = await startSession({
    reason: "startup",
    selected: oldOpus,
    registered,
    header: { type: "session", id: "s2", parentSession: "/sessions/s1.jsonl" },
  });
  assert.equal(forked.setModelCalls.length, 0, "a forked session keeps its model");
  const fresh = await startSession({
    reason: "startup",
    selected: oldOpus,
    registered,
    entries: [{ type: "model_change" }],
  });
  assert.equal(fresh.setModelCalls.length, 1, "a session with only setting entries still starts on the newest release");
});

test("a run with no interface switches but leaves the one-time notice for a session that can show it", async () => {
  clearSwitchMemory();
  const oldOpus = model("claude-opus-5-5", "Claude Opus 5.5");
  const newOpus = model("claude-opus-5-6", "Claude Opus 5.6");
  const headless = await startSession({
    reason: "startup",
    selected: oldOpus,
    registered: [oldOpus, newOpus],
    hasUI: false,
  });
  assert.equal(headless.setModelCalls.length, 1);
  assert.deepEqual(headless.notices, []);
  const interactive = await startSession({ reason: "startup", selected: oldOpus, registered: [oldOpus, newOpus] });
  assert.deepEqual(interactive.notices, [
    { message: "Claude Opus 5.6 replaces Claude Opus 5.5 as the starting model.", type: "info" },
  ]);
});
