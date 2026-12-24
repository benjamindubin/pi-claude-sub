// /reload while a usage read is in flight. Pi ends the old instance with session_shutdown and then makes its `pi`
// and every `ctx` it handed out throw on use. A read that finishes afterward, a timer, or a usage request from
// another package on the shared event bus must never touch them again: one throw there ends Pi.
import assert from "node:assert/strict";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { beforeFolderRemoval, listMatchingPids, stopProcess, tempDir } from "./temp-dir.mjs";

const root = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const CONFIG = JSON.parse(readFileSync(join(root, "bridge.json"), "utf8"));
const home = tempDir("bridge-reload-");
process.env.PI_CODING_AGENT_DIR = join(home, "agent");
process.env[`${CONFIG.envPrefix}_STATE_DIR`] = join(home, "state");
// A port of its own, where nothing listens, so the extension never reaches an installed endpoint on the package's
// default port and asks it to exit.
process.env[`${CONFIG.envPrefix}_PORT`] = "9";
mkdirSync(process.env.PI_CODING_AGENT_DIR, { recursive: true });
// A stand-in for the endpoint's usage command: it answers only once released.
const fake = join(home, "python");
writeFileSync(
  fake,
  `#!/bin/sh\ntouch "${home}/reading"\nwhile [ -d "${home}" ] && [ ! -f "${home}/release" ]; do sleep 0.02; done\necho '{"provider": "${CONFIG.provider}", "status": "available", "observedAt": 1, "rows": []}'\n`,
  { mode: 0o755 },
);
process.env[`${CONFIG.envPrefix}_PYTHON`] = fake;
// An instance asks for its models as it starts, so a stand-in can still be starting when the last test ends. It would
// wait for a file that went with the folder, or write into the folder while it is removed.
beforeFolderRemoval(async () => {
  for (const pid of listMatchingPids(fake)) await stopProcess(pid, "the stand-in");
});

const { default: extension } = await import("../../extensions/index.ts");
const STALE = "This extension ctx is stale after session replacement or reload.";

/** An object that behaves like `target` until `stale.on` is set, and then throws on any use, as Pi's do.
 * @param {any} target @param {{ on: boolean }} stale @returns {any} */
function staleable(target, stale) {
  return new Proxy(target, {
    get(obj, key, receiver) {
      if (stale.on && typeof key === "string" && key !== "then") throw new Error(STALE);
      const value = Reflect.get(obj, key, receiver);
      return value && typeof value === "object" ? staleable(value, stale) : value;
    },
  });
}

test("a usage read that finishes after /reload, and a usage request after it, never touch the stale pi or ctx", async () => {
  const stale = { on: false };
  /** @type {Map<string, Function[]>} */
  const handlers = new Map();
  /** @type {Map<string, Function[]>} */
  const listeners = new Map();
  /** @type {string[]} */
  const touched = [];
  const api = {
    on: (/** @type {string} */ name, /** @type {Function} */ fn) =>
      handlers.set(name, [...(handlers.get(name) ?? []), fn]),
    // The shared bus outlives the instance, so a listener the old instance leaves behind still runs.
    events: {
      on: (/** @type {string} */ name, /** @type {Function} */ fn) =>
        listeners.set(name, [...(listeners.get(name) ?? []), fn]) &&
        (() =>
          listeners.set(
            name,
            (listeners.get(name) ?? []).filter((f) => f !== fn),
          )),
      emit: (/** @type {string} */ name) => touched.push(name),
    },
    registerProvider() {},
  };
  const pi = staleable(api, stale);
  const ctx = staleable(
    {
      model: { provider: CONFIG.provider, id: "model-a" },
      sessionManager: { getSessionId: () => "s1" },
      ui: { setStatus: () => touched.push("status") },
    },
    stale,
  );
  /** @type {string[]} */
  const problems = [];
  const onError = (/** @type {any} */ error) => problems.push(String(error?.message ?? error));
  process.on("unhandledRejection", onError);
  process.on("uncaughtException", onError);
  try {
    extension(pi);
    for (const fn of handlers.get("session_start") ?? []) await fn({}, ctx);
    for (let i = 0; i < 300 && !existsSync(join(home, "reading")); i++) await new Promise((r) => setTimeout(r, 10));
    assert.ok(existsSync(join(home, "reading")), "the usage read started");
    for (const fn of handlers.get("session_shutdown") ?? []) await fn({ reason: "reload" });
    stale.on = true;
    touched.length = 0;
    // The read finishes after the reload, and another package asks for usage on the shared bus.
    writeFileSync(join(home, "release"), "");
    await new Promise((r) => setTimeout(r, 500));
    for (const fn of listeners.get("subscription-usage-request") ?? []) fn({});
    await new Promise((r) => setTimeout(r, 50));
    assert.deepEqual(problems, []);
    assert.deepEqual(touched, [], "nothing is published or shown from the old instance");
  } finally {
    process.off("unhandledRejection", onError);
    process.off("uncaughtException", onError);
  }
});

test("after /reload, only the new instance answers a usage request", async () => {
  writeFileSync(join(home, "release"), "");
  /** @type {Map<string, Function[]>} */
  const listeners = new Map();
  /** @type {string[]} */
  const published = [];
  /** Start one instance on the shared bus, which outlives it; its snapshots are recorded as `from`. */
  const start = async (/** @type {string} */ from) => {
    /** @type {Map<string, Function[]>} */
    const handlers = new Map();
    extension(
      /** @type {any} */ ({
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
          emit: (/** @type {string} */ name) => name === "subscription-usage" && published.push(from),
        },
        registerProvider() {},
      }),
    );
    const ctx = {
      model: { provider: CONFIG.provider, id: "model-a" },
      sessionManager: { getSessionId: () => "s1" },
      ui: { setStatus() {} },
    };
    for (const fn of handlers.get("session_start") ?? []) await fn({}, ctx);
    return async () => {
      for (const fn of handlers.get("session_shutdown") ?? []) await fn({ reason: "reload" });
    };
  };
  const reloadOld = await start("old");
  await reloadOld();
  const reloadNew = await start("new");
  assert.equal(listeners.get("subscription-usage-request")?.length, 1, "the old instance no longer listens");
  published.length = 0;
  for (const fn of listeners.get("subscription-usage-request") ?? []) fn({});
  assert.deepEqual(published, ["new"]);
  await reloadNew();
});
