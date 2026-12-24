// Model discovery: the provider offers exactly the models the CLI reports, kept current in the background with no
// manual refresh; a CLI that cannot list leaves the saved list in place. Shared core: the same file in every bridge
// package. The saved list is the endpoint's catalog file in the state folder. A stand-in for the endpoint command
// (named as the package's Python) answers `models --refresh` from what "the CLI" reports now, and from the saved
// list when the CLI cannot answer.
import assert from "node:assert/strict";
import { chmodSync, mkdirSync, readFileSync, watch, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { tempDir } from "./temp-dir.mjs";

const root = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const CONFIG = JSON.parse(readFileSync(join(root, "bridge.json"), "utf8"));
// Model ids of a family the package serves (bridge.json `modelFamilies`), so the extension offers them.
const served = (/** @type {string} */ id) =>
  Array.isArray(CONFIG.modelFamilies) ? `${CONFIG.modelFamilies[0]}-${id}` : id;
const home = tempDir("bridge-discovery-");
const reported = join(home, "cli-models.json");
const saved = join(home, "saved-models.json");
const refreshLog = join(home, "refreshes.log");
const fake = join(home, "endpoint-command");
writeFileSync(refreshLog, "");
writeFileSync(
  fake,
  `#!/bin/sh
# $1 is the endpoint script; then "models" and maybe "--refresh".
if [ "$3" = "--refresh" ] && [ -s "${reported}" ]; then
  printf '{"provider":"${CONFIG.provider}","source":"cli","models":%s}\\n' "$(cat "${reported}")"
  printf 'cli\\n' >> "${refreshLog}"
  exit 0
fi
printf '{"provider":"${CONFIG.provider}","source":"saved","models":%s}\\n' "$(cat "${saved}")"
if [ "$3" = "--refresh" ]; then
  printf 'saved\\n' >> "${refreshLog}"
  exit 3
fi
exit 0
`,
);
chmodSync(fake, 0o755);
const entry = (/** @type {string} */ id) => ({ id, name: id, contextWindow: 100_000, maxTokens: 1000 });
const list = (/** @type {string[]} */ ids) => JSON.stringify(ids.map(entry));
writeFileSync(saved, list([served("model-a"), served("model-b")]));
writeFileSync(reported, "");
mkdirSync(join(home, "state", "catalog"), { recursive: true });
writeFileSync(
  join(home, "state", "catalog", `${CONFIG.provider}.json`),
  JSON.stringify({
    schema: `${CONFIG.schemaPrefix}.catalog.v1`,
    provider: CONFIG.provider,
    models: JSON.parse(readFileSync(saved, "utf8")),
  }),
);
process.env.PI_CODING_AGENT_DIR = join(home, "agent");
process.env[`${CONFIG.envPrefix}_STATE_DIR`] = join(home, "state");
process.env[`${CONFIG.envPrefix}_PYTHON`] = fake;
process.env[`${CONFIG.envPrefix}_DISCOVERY_SECONDS`] = "0.2";
process.env[`${CONFIG.envPrefix}_PORT`] = "9";
mkdirSync(process.env.PI_CODING_AGENT_DIR, { recursive: true });

const ext = await import("../../extensions/index.ts");
/** @type {string[][]} */
const registered = [];
/** @type {Set<() => void>} */
const registrationWaiters = new Set();
/** @type {Record<string, Function>} */
const handlers = {};
ext.default(
  /** @type {any} */ ({
    on: (/** @type {string} */ name, /** @type {Function} */ handler) => {
      handlers[name] = handler;
    },
    registerProvider: (/** @type {string} */ _id, /** @type {any} */ config) => {
      registered.push(config.models.map((/** @type {any} */ m) => m.id));
      for (const wake of registrationWaiters) wake();
    },
    registerCommand: () => {},
    events: { on: () => {}, emit: () => {} },
  }),
);
const offered = () => registered[registered.length - 1];
const savedRefreshes = () =>
  readFileSync(refreshLog, "utf8")
    .split("\n")
    .filter((line) => line === "saved").length;

/** Wait for a provider registration matching `check`, bounded only by the test's abort signal.
 * @param {() => boolean} check
 * @param {AbortSignal} signal */
function untilRegistered(check, signal) {
  if (check()) return Promise.resolve();
  return new Promise((resolve, reject) => {
    // Keep Node's event loop alive while waiting for the extension's unref'd discovery timer.
    const keepAlive = setInterval(() => {}, 1000);
    const done = () => {
      clearInterval(keepAlive);
      registrationWaiters.delete(onChange);
      signal.removeEventListener("abort", onAbort);
    };
    const onChange = () => {
      if (!check()) return;
      done();
      resolve(undefined);
    };
    const onAbort = () => {
      done();
      reject(new assert.AssertionError({ message: `aborted; offered ${JSON.stringify(offered())}` }));
    };
    if (signal.aborted) {
      onAbort();
      return;
    }
    registrationWaiters.add(onChange);
    signal.addEventListener("abort", onAbort, { once: true });
  });
}

/** Wait until `refreshLog` records at least `target` failed refreshes, waking on file changes or fallback polls.
 * @param {number} target
 * @param {AbortSignal} signal */
function untilSavedRefreshes(target, signal) {
  if (savedRefreshes() >= target) return Promise.resolve();
  return new Promise((resolve, reject) => {
    /** @type {import("node:fs").FSWatcher | undefined} */
    let watcher;
    const poll = setInterval(() => onChange(), 50);
    const done = () => {
      clearInterval(poll);
      watcher?.close();
      signal.removeEventListener("abort", onAbort);
    };
    const onChange = () => {
      if (savedRefreshes() < target) return;
      done();
      resolve(undefined);
    };
    const onAbort = () => {
      done();
      reject(
        new assert.AssertionError({
          message: `aborted waiting for ${target} failed refreshes (saw ${savedRefreshes()})`,
        }),
      );
    };
    if (signal.aborted) {
      onAbort();
      return;
    }
    try {
      watcher = watch(refreshLog, () => onChange());
    } catch {
      // Fallback interval still observes the file.
    }
    signal.addEventListener("abort", onAbort, { once: true });
    onChange();
  });
}

test("before the CLI answers, the provider offers the saved list", () => {
  assert.deepEqual(offered(), [served("model-a"), served("model-b")]);
});

test("a model the CLI starts reporting mid-session is offered with no manual refresh, and the list equals the CLI's", async (t) => {
  writeFileSync(reported, list([served("model-a"), served("model-b"), served("model-new")]));
  handlers.session_start({}, { sessionManager: { getSessionId: () => "s1" }, model: { provider: "other" }, ui: {} });
  await untilRegistered(
    () => JSON.stringify(offered()) === JSON.stringify([served("model-a"), served("model-b"), served("model-new")]),
    t.signal,
  );
  writeFileSync(reported, list([served("model-new"), served("model-newer")]));
  await untilRegistered(
    () => JSON.stringify(offered()) === JSON.stringify([served("model-new"), served("model-newer")]),
    t.signal,
  );
});

test("a CLI that cannot list leaves the last list offered", async (t) => {
  const before = registered.length;
  const failedBefore = savedRefreshes();
  writeFileSync(reported, "");
  // Wait for two failed refreshes so at least one completed refresh has returned to the extension and started another.
  await untilSavedRefreshes(failedBefore + 2, t.signal);
  assert.deepEqual(offered(), [served("model-new"), served("model-newer")]);
  assert.equal(registered.length, before, "nothing was registered again");
});

test("a model Pi's catalog does not know takes its window, output limit and price from its family's newest entry", async () => {
  const { getBuiltinModels } = await import("@earendil-works/pi-ai/providers/all");
  /** @type {any[]} */
  const known = [];
  for (const provider of CONFIG.priceCatalogs) {
    try {
      known.push(...getBuiltinModels(provider));
    } catch {}
  }
  const point = known.map((m) => [m, /^(.*-\d+)-(\d{1,2})$/.exec(m.id)]).filter(([, match]) => match);
  if (!point.length || !CONFIG.catalogLimits) return; // this package takes limits from its own model list
  const [, match] = point[0];
  const siblings = known
    .filter(
      (m) =>
        m.id === match[1] || (m.id.startsWith(`${match[1]}-`) && /^\d{1,2}$/.test(m.id.slice(match[1].length + 1))),
    )
    .sort((a, b) => a.id.localeCompare(b.id, "en", { numeric: true }));
  const newest = siblings[siblings.length - 1];
  const future = `${match[1]}-${Number(match[2]) + 7}`;
  const [model] = ext.piModels([{ id: future, name: future, contextWindow: 1, maxTokens: 1 }]);
  assert.equal(model.contextWindow, newest.contextWindow, future);
  assert.equal(model.maxTokens, newest.maxTokens, future);
  assert.deepEqual(model.cost, newest.cost, future);
});

test.after(() => handlers.session_shutdown?.({ reason: "quit" }));
