// Loading the extension never blocks Pi. Pi is still starting while extensions load: a synchronous child process
// there (or in a handler Pi calls) holds Pi before it takes the terminal, and keys typed meanwhile reach it as a
// newline instead of Enter. The saved model list is read from its file, and the list Pi asks for later falls back
// to that file, not to a child process. The file's reader agrees with `endpoint.py models` for every kind of file.
// Shared core.
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { createRequire, syncBuiltinESMExports } from "node:module";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { tempDir } from "./temp-dir.mjs";

const root = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const CONFIG = JSON.parse(readFileSync(join(root, "bridge.json"), "utf8"));
// Model ids of a family the package serves (bridge.json `modelFamilies`), so the extension offers them.
const served = (/** @type {string} */ id) =>
  Array.isArray(CONFIG.modelFamilies) ? `${CONFIG.modelFamilies[0]}-${id}` : id;
const ENV = CONFIG.envPrefix;
const home = tempDir("bridge-load-");
const state = join(home, "state");
process.env.PI_CODING_AGENT_DIR = join(home, "agent");
process.env[`${ENV}_STATE_DIR`] = state;
process.env[`${ENV}_PORT`] = "9";
// The endpoint command fails at once, so a refresh Pi asks for falls back to the saved list.
const failing = join(home, "python");
const starts = join(home, "starts");
writeFileSync(failing, `#!/bin/sh\necho "$*" >> "${starts}"\nexit 3\n`, { mode: 0o755 });
process.env[`${ENV}_PYTHON`] = failing;
mkdirSync(process.env.PI_CODING_AGENT_DIR, { recursive: true });

const SCHEMA = `${CONFIG.schemaPrefix}.catalog.v1`;
const entry = (/** @type {string} */ id) => ({ id, name: id, contextWindow: 100_000, maxTokens: 1000 });
/** @param {string} folder @param {unknown} data */
function writeCatalog(folder, data) {
  mkdirSync(join(folder, "catalog"), { recursive: true });
  writeFileSync(
    join(folder, "catalog", `${CONFIG.provider}.json`),
    typeof data === "string" ? data : JSON.stringify(data),
  );
}
writeCatalog(state, {
  schema: SCHEMA,
  provider: CONFIG.provider,
  models: [entry(served("model-a")), entry(served("model-b"))],
  observedAt: 1,
});

// Every synchronous child-process call made while the extension loads and answers Pi.
const childProcess = createRequire(import.meta.url)("node:child_process");
/** @type {string[]} */
const syncCalls = [];
/** @type {Record<string, Function>} */
const originals = {};
for (const name of ["execFileSync", "execSync", "spawnSync"]) {
  originals[name] = childProcess[name];
  childProcess[name] = (/** @type {any[]} */ ...args) => {
    syncCalls.push(`${name} ${args[0]} ${JSON.stringify(args[1] ?? [])}`);
    return originals[name](...args);
  };
}
syncBuiltinESMExports();
const ext = await import("../../extensions/index.ts");

/** @type {any} */
let provider;
ext.default(
  /** @type {any} */ ({
    on: () => {},
    registerProvider: (/** @type {string} */ _id, /** @type {any} */ config) => {
      provider = config;
    },
    registerCommand: () => {},
    events: { on: () => () => {}, emit: () => {} },
  }),
);

test("loading the extension starts no synchronous child process and offers the saved list", () => {
  assert.deepEqual(syncCalls, []);
  assert.deepEqual(
    provider.models.map((/** @type {any} */ m) => m.id),
    [served("model-a"), served("model-b")],
  );
});

test("a model refresh Pi asks for, when the CLI cannot answer, falls back to the saved list with no synchronous child process", async () => {
  const refreshed = await provider.refreshModels({ signal: new AbortController().signal });
  assert.deepEqual(syncCalls, []);
  assert.deepEqual(
    refreshed.map((/** @type {any} */ m) => m.id),
    [served("model-a"), served("model-b")],
  );
});

test("ten refreshes in a row with no CLI list start no synchronous child process, share one endpoint call and finish fast", async () => {
  const started = Date.now();
  for (let i = 0; i < 10; i++) {
    const refreshed = await provider.refreshModels({ signal: new AbortController().signal });
    assert.deepEqual(
      refreshed.map((/** @type {any} */ m) => m.id),
      [served("model-a"), served("model-b")],
    );
  }
  assert.deepEqual(syncCalls, []);
  assert.ok(Date.now() - started < 1000, `took ${Date.now() - started} ms`);
  // With a saved list the endpoint call runs in the background, so it may start after the last refresh returns.
  for (let waited = 0; !existsSync(starts) && waited < 5000; waited += 50) await new Promise((r) => setTimeout(r, 50));
  await new Promise((r) => setTimeout(r, 500));
  const calls = readFileSync(starts, "utf8").trim().split("\n");
  assert.equal(calls.length, 1, calls.join(" | "));
});

test("a refresh whose signal aborts returns at once with the list already offered", async () => {
  const controller = new AbortController();
  controller.abort();
  const refreshed = await provider.refreshModels({ signal: controller.signal });
  assert.deepEqual(
    refreshed.map((/** @type {any} */ m) => m.id),
    [served("model-a"), served("model-b")],
  );
});

test.after(() => {
  for (const [name, fn] of Object.entries(originals)) childProcess[name] = fn;
  syncBuiltinESMExports();
});

/** `endpoint.py models` for a state folder, as its JSON record.
 * @param {string} folder @returns {Promise<any>} */
function endpointModels(folder) {
  return new Promise((resolve, reject) => {
    execFile(
      "python3",
      [join(root, "endpoint", "endpoint.py"), "models"],
      { env: { ...process.env, [`${ENV}_STATE_DIR`]: folder, PYTHONDONTWRITEBYTECODE: "1" }, encoding: "utf8" },
      (error, stdout, stderr) => (error ? reject(new Error(stderr || String(error))) : resolve(JSON.parse(stdout))),
    );
  });
}

const CASES = {
  "a missing file": undefined,
  "an empty file": "",
  "a truncated file": `{"schema": "${SCHEMA}", "provider": "${CONFIG.provider}", "models": [{"id": "mod`,
  "a file that is not an object": "[1, 2]",
  "another provider's file": { schema: SCHEMA, provider: "another-provider", models: [entry("x")] },
  "a file with no models": { schema: SCHEMA, provider: CONFIG.provider, models: [] },
  "a file whose models are not a list": { schema: SCHEMA, provider: CONFIG.provider, models: { id: "x" } },
  "a file under another schema name": {
    schema: `${CONFIG.schemaPrefix}.catalogue.v1`,
    provider: CONFIG.provider,
    models: [entry("old-model")],
  },
  "a current file": { schema: SCHEMA, provider: CONFIG.provider, models: [entry(served("model-c"))], observedAt: 2 },
};

for (const [name, data] of Object.entries(CASES)) {
  test(`the saved-list reader agrees with endpoint.py models for ${name}`, async () => {
    const folder = tempDir("bridge-load-case-");
    if (data !== undefined) writeCatalog(folder, data);
    const record = await endpointModels(folder);
    const read = ext.readSavedModels(join(folder, "catalog"));
    // The endpoint offers its built-in starting list when no saved list is usable; the extension offers nothing
    // until its background refresh lands, so a bad file never throws while Pi loads.
    assert.deepEqual(read, record.source === "saved" ? record.models : []);
    if (name === "a current file") assert.equal(record.source, "saved");
  });
}
