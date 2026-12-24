// Usage for a model a router chose. With a virtual model selected, the model in use is the physical model that wrote
// the latest answer. When that model is one of this provider's, the bridge publishes its `subscription-usage` snapshot
// for it, as it does for a selected model; otherwise it publishes nothing. Shared core: the same file in every bridge
// package, reading the package's own bridge.json.
import assert from "node:assert/strict";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { tempDir } from "./temp-dir.mjs";

const root = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const CONFIG = JSON.parse(readFileSync(join(root, "bridge.json"), "utf8"));
const home = tempDir("bridge-routed-");
process.env.PI_CODING_AGENT_DIR = join(home, "agent");
process.env[`${CONFIG.envPrefix}_STATE_DIR`] = join(home, "state");
// A port of its own, where nothing listens, so the extension never reaches an installed endpoint on the package's
// default port and asks it to exit.
process.env[`${CONFIG.envPrefix}_PORT`] = "9";
mkdirSync(process.env.PI_CODING_AGENT_DIR, { recursive: true });
mkdirSync(join(home, "state"), { recursive: true });
// No usage command runs: the cached reading below is fresh, and a stand-in fails if anything asks anyway.
const fake = join(home, "python");
writeFileSync(fake, "#!/bin/sh\nexit 1\n", { mode: 0o755 });
process.env[`${CONFIG.envPrefix}_PYTHON`] = fake;

const PROVIDER = CONFIG.provider;
const usage = {
  provider: PROVIDER,
  status: "available",
  observedAt: Date.now(),
  checkedAt: Date.now(),
  plan: "Example plan",
  groups: [
    { group: "Big", models: ["model-a"] },
    { group: "Small", models: ["model-b"] },
  ],
  rows: [
    { id: "big-week", group: "Big", kind: "allowance", windowMinutes: 10080, usedPercent: 10, models: ["model-a"] },
    { id: "small-week", group: "Small", kind: "allowance", windowMinutes: 10080, usedPercent: 90, models: ["model-b"] },
  ],
};
writeFileSync(join(home, "state", "usage.json"), JSON.stringify(usage));

const ext = await import("../../extensions/index.ts");
const { default: extension } = ext;

const ROUTER = { provider: "example-router", id: "coder-auto", api: "pi-virtual" };
const OTHER_ROUTER = { provider: "example-router", id: "reviewer-auto", api: "pi-virtual" };
const OWN_A = { provider: PROVIDER, id: "model-a", api: `${PROVIDER}-api` };
const OTHER = { provider: "example-provider", id: "example-model" };

/** An answer written by `model`. */
const answer = (/** @type {any} */ model) => ({
  role: "assistant",
  api: model.api ?? "example-api",
  provider: model.provider,
  model: model.id,
  content: [],
});

/** One Pi session with this extension loaded, `selected` as its model and `branch` as its stored entries. */
async function session(/** @type {any} */ selected, /** @type {any[]} */ branch = []) {
  /** @type {Map<string, Function[]>} */
  const handlers = new Map();
  /** @type {Map<string, Function[]>} */
  const listeners = new Map();
  /** @type {any[]} */
  const published = [];
  /** @type {{ model: any, status: string | undefined }} */
  const state = { model: selected, status: undefined };
  const pi = {
    on: (/** @type {string} */ name, /** @type {Function} */ fn) =>
      handlers.set(name, [...(handlers.get(name) ?? []), fn]),
    events: {
      on: (/** @type {string} */ name, /** @type {Function} */ fn) => {
        listeners.set(name, [...(listeners.get(name) ?? []), fn]);
        return () =>
          listeners.set(
            name,
            (listeners.get(name) ?? []).filter((f) => f !== fn),
          );
      },
      emit: (/** @type {string} */ name, /** @type {any} */ data) => {
        if (name === "subscription-usage") published.push(data);
        for (const fn of listeners.get(name) ?? []) fn(data);
      },
    },
    registerProvider() {},
  };
  const ctx = {
    get model() {
      return state.model;
    },
    sessionManager: { getSessionId: () => "s1", getBranch: () => branch, getEntries: () => branch },
    ui: {
      setStatus(/** @type {string} */ _key, /** @type {string | undefined} */ text) {
        state.status = text;
      },
    },
  };
  const fire = async (/** @type {string} */ name, /** @type {any} */ event) => {
    for (const fn of handlers.get(name) ?? []) await fn(event, ctx);
  };
  extension(/** @type {any} */ (pi));
  await fire("session_start", {});
  return {
    published,
    /** The bridge's status line as it now reads. */
    status: () => state.status,
    /** The snapshots published since the last call, once background usage reads have finished. */
    async take() {
      await new Promise((resolve) => setTimeout(resolve, 20));
      return published.splice(0);
    },
    /** A reader's request for snapshots. */
    request: () => pi.events.emit("subscription-usage-request", {}),
    answer: (/** @type {any} */ model) => fire("message_end", { message: answer(model) }),
    select: async (/** @type {any} */ model) => {
      const previousModel = state.model;
      state.model = model;
      await fire("model_select", { model, previousModel, source: "set" });
    },
    stop: () => fire("session_shutdown", { reason: "reload" }),
  };
}

/** The snapshot this provider would publish were `modelId` selected, without its generation. */
const expected = (/** @type {string} */ modelId) => {
  const { generation: _generation, ...rest } = ext.snapshot(usage, "s1", modelId, 0);
  return rest;
};
const shape = (/** @type {any} */ snap) => {
  const { generation: _generation, ...rest } = snap;
  return rest;
};

test("with a virtual model selected and no answer yet, nothing is published", async () => {
  const s = await session(ROUTER);
  s.request();
  assert.deepEqual(await s.take(), []);
  await s.stop();
});

test("the snapshot follows the chosen model to another of this provider's models, and stops when it leaves", async () => {
  const s = await session(ROUTER);
  await s.answer(OWN_A);
  assert.ok((await s.take()).every((snap) => snap.model === "model-a"));
  await s.answer({ provider: PROVIDER, id: "model-b" });
  const toB = await s.take();
  assert.ok(toB.length >= 1, "a snapshot for model-b was published");
  for (const snap of toB) assert.deepEqual(shape(snap), expected("model-b"));
  await s.answer(OTHER);
  s.request();
  assert.deepEqual(await s.take(), [], "nothing is published once the chosen model is another provider's");
  await s.stop();
});

test("an answer from one of this provider's models publishes that model's snapshot, and one from another stops it", async () => {
  const s = await session(ROUTER);
  await s.answer(OWN_A);
  const snaps = await s.take();
  assert.ok(snaps.length >= 1, "a snapshot was published");
  for (const snap of snaps) assert.deepEqual(shape(snap), expected("model-a"));
  assert.equal(snaps[0].conversation, "s1");
  assert.equal(snaps[0].plan, "Example plan");
  assert.ok(s.status(), "the status line shows the answering model's usage");
  await s.answer(OTHER);
  assert.equal(s.status(), undefined, "the status line is cleared");
  s.request();
  assert.deepEqual(await s.take(), []);
  await s.stop();
});

test("a failed routing's answer, which names the virtual model, changes nothing", async () => {
  const s = await session(ROUTER);
  await s.answer(OWN_A);
  await s.take();
  await s.answer(ROUTER);
  s.request();
  const snaps = await s.take();
  assert.equal(snaps.length, 1);
  assert.equal(snaps[0].model, "model-a");
  await s.stop();
});

test("a usage request while a routed model of this provider is current is answered for that model", async () => {
  const s = await session(ROUTER);
  await s.answer({ provider: PROVIDER, id: "model-b" });
  await s.take();
  s.request();
  const snaps = await s.take();
  assert.equal(snaps.length, 1);
  assert.deepEqual(shape(snaps[0]), expected("model-b"));
  await s.stop();
});

test("a resumed session takes the routed model from the latest answer on the branch", async () => {
  const branch = [
    { type: "model_change", provider: ROUTER.provider, modelId: ROUTER.id },
    { type: "message", message: answer(OWN_A) },
  ];
  const s = await session(ROUTER, branch);
  const snaps = await s.take();
  assert.ok(snaps.length >= 1, "a snapshot was published at session start");
  for (const snap of snaps) assert.deepEqual(shape(snap), expected("model-a"));
  await s.stop();
});

test("selecting another model forgets the model that answered, also when the new one is virtual", async () => {
  const s = await session(ROUTER);
  await s.answer(OWN_A);
  await s.take();
  await s.select(OTHER);
  s.request();
  assert.deepEqual(await s.take(), [], "nothing is published with another provider's model selected");
  await s.select(OTHER_ROUTER);
  s.request();
  assert.deepEqual(await s.take(), [], "the first router's answer says nothing about the second router's choice");
  await s.answer(OWN_A);
  await s.take();
  s.request();
  const snaps = await s.take();
  assert.equal(snaps.length, 1);
  assert.equal(snaps[0].model, "model-a");
  await s.stop();
});

test("a selected model of this provider publishes for itself, whatever model an answer names", async () => {
  const s = await session(OWN_A);
  const atStart = await s.take();
  assert.ok(atStart.length >= 1);
  assert.equal(atStart[0].model, "model-a");
  await s.answer({ provider: PROVIDER, id: "model-b" });
  await s.take();
  s.request();
  const snaps = await s.take();
  assert.equal(snaps.length, 1);
  assert.deepEqual(shape(snaps[0]), expected("model-a"));
  await s.stop();
});
