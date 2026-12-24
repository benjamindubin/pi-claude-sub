// The saved model list at startup: Pi's refresh gets the list the CLI last reported at once, the CLI is asked in the
// background, and a different answer is offered without a restart. With no saved list, the refresh waits for the CLI.
// Shared core: the same file in every bridge package. A stand-in for the endpoint command answers `models --refresh`
// after a pause, from what "the CLI" reports now, and fails when the CLI reports nothing.
import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { once } from "node:events";
import { chmodSync, existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { local } from "../../extensions/local-request.ts";
import { socketTempDir, tempDir } from "./temp-dir.mjs";

const root = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const CONFIG = JSON.parse(readFileSync(join(root, "bridge.json"), "utf8"));
const served = (/** @type {string} */ id) =>
  Array.isArray(CONFIG.modelFamilies) ? `${CONFIG.modelFamilies[0]}-${id}` : id;
const PAUSE_SECONDS = 1.5;
const home = tempDir("bridge-saved-list-");
const socketRoot = socketTempDir("bct-");
const reported = join(home, "cli-models.json");
const fake = join(home, "endpoint-command");
writeFileSync(
  fake,
  `#!/bin/sh
sleep ${PAUSE_SECONDS}
if [ "$3" = "--refresh" ] && [ -s "${reported}" ]; then
  printf '{"provider":"${CONFIG.provider}","source":"cli","models":%s}\\n' "$(cat "${reported}")"
  exit 0
fi
exit 3
`,
);
chmodSync(fake, 0o755);
const entry = (/** @type {string} */ id) => ({ id, name: id, contextWindow: 100_000, maxTokens: 1000 });
const list = (/** @type {string[]} */ ids) => JSON.stringify(ids.map(entry));
const catalog = join(home, "state", "catalog");
mkdirSync(catalog, { recursive: true });
process.env.PI_CODING_AGENT_DIR = join(home, "agent");
process.env[`${CONFIG.envPrefix}_STATE_DIR`] = join(home, "state");
process.env[`${CONFIG.envPrefix}_PYTHON`] = fake;
process.env[`${CONFIG.envPrefix}_DISCOVERY_SECONDS`] = "3600";
process.env[`${CONFIG.envPrefix}_PORT`] = "9";
mkdirSync(process.env.PI_CODING_AGENT_DIR, { recursive: true });

const ext = await import("../../extensions/index.ts");
const sleep = (/** @type {number} */ ms) => new Promise((resolve) => setTimeout(resolve, ms));

/** Loads one extension instance, with or without a saved list, and gives back its provider and what it registered. */
function load(/** @type {string[] | null} */ savedIds) {
  rmSync(join(catalog, `${CONFIG.provider}.json`), { force: true });
  if (savedIds)
    writeFileSync(
      join(catalog, `${CONFIG.provider}.json`),
      JSON.stringify({
        schema: `${CONFIG.schemaPrefix}.catalog.v1`,
        provider: CONFIG.provider,
        models: savedIds.map(entry),
      }),
    );
  /** @type {string[][]} */
  const registered = [];
  /** @type {any} */
  let provider = null;
  /** @type {Record<string, Function>} */
  const handlers = {};
  ext.default(
    /** @type {any} */ ({
      on: (/** @type {string} */ name, /** @type {Function} */ handler) => {
        handlers[name] = handler;
      },
      registerProvider: (/** @type {string} */ _id, /** @type {any} */ config) => {
        provider = config;
        registered.push(config.models.map((/** @type {any} */ m) => m.id));
      },
      registerCommand: () => {},
      events: { on: () => {}, emit: () => {} },
    }),
  );
  const refresh = async () => {
    const signal = new AbortController().signal;
    const started = Date.now();
    const models = await provider.refreshModels({ signal });
    return { ids: models.map((/** @type {any} */ m) => m.id), ms: Date.now() - started };
  };
  return { registered, refresh, stop: (reason = "quit") => handlers.session_shutdown?.({ reason }) };
}

async function until(/** @type {() => boolean} */ check, ms = 10_000) {
  const end = Date.now() + ms;
  while (Date.now() < end) {
    if (check()) return;
    await sleep(50);
  }
  assert.fail("timed out");
}

test("with a saved list, Pi's refresh gets it at once, and a new model the CLI reports is offered without a restart", async () => {
  writeFileSync(reported, list([served("model-a"), served("model-b"), served("model-new")]));
  const one = load([served("model-a"), served("model-b")]);
  const first = await one.refresh();
  assert.deepEqual(first.ids, [served("model-a"), served("model-b")]);
  assert.ok(first.ms < 500, `the refresh waited ${first.ms} ms for the CLI`);
  const want = JSON.stringify([served("model-a"), served("model-b"), served("model-new")]);
  await until(() => JSON.stringify(one.registered.at(-1)) === want);
  assert.deepEqual((await one.refresh()).ids, JSON.parse(want));
  one.stop();
});

test("with a saved list and a CLI that cannot answer, the saved list stays offered", async () => {
  writeFileSync(reported, "");
  const one = load([served("model-a")]);
  const first = await one.refresh();
  assert.deepEqual(first.ids, [served("model-a")]);
  assert.ok(first.ms < 500, `the refresh waited ${first.ms} ms for the CLI`);
  await sleep(PAUSE_SECONDS * 1000 + 700);
  assert.deepEqual(one.registered.at(-1), [served("model-a")]);
  assert.deepEqual((await one.refresh()).ids, [served("model-a")]);
  one.stop();
});

test("with no saved list, Pi's refresh waits for the CLI's list", async () => {
  writeFileSync(reported, list([served("model-z")]));
  const one = load(null);
  const first = await one.refresh();
  assert.deepEqual(first.ids, [served("model-z")]);
  one.stop();
});

test("a background ask that lands after /reload registers nothing on the old instance", async () => {
  writeFileSync(reported, list([served("model-a"), served("model-new")]));
  const one = load([served("model-a")]);
  await one.refresh();
  const before = one.registered.length;
  await one.stop("reload");
  await sleep(PAUSE_SECONDS * 1000 + 700);
  assert.equal(one.registered.length, before, "the old instance registered the provider again");
});

test("a launcher can save the endpoint's catalog unchanged for delegated Pi", async (t) => {
  const home = tempDir("bridge-copy-list-", t);
  const state = join(home, "state");
  const fixture = join(home, "fixture");
  const endpointCatalog = join(state, "catalog");
  const ready = join(home, "ready.json");
  const argv = ["-B", join(root, "tests/core/fake_endpoint.py")];
  const environment = {
    ...process.env,
    HOME: home,
    PI_CODING_AGENT_DIR: join(home, "agent"),
    [`${CONFIG.envPrefix}_STATE_DIR`]: state,
    [`${CONFIG.envPrefix}_CATALOG_DIR`]: endpointCatalog,
  };
  mkdirSync(fixture);
  writeFileSync(join(fixture, ".fake-cli-fixture"), JSON.stringify({ log: join(home, "prompts") }));
  const refresh = spawnSync("python3", [...argv, "models", "--refresh"], { env: environment, encoding: "utf8" });
  assert.equal(refresh.status, 0, refresh.stderr);
  const child = spawn(
    "python3",
    [
      ...argv,
      "serve",
      "--port",
      "0",
      "--state-dir",
      state,
      "--session-root",
      join(home, "sessions"),
      "--socket-root",
      socketRoot,
      "--ready-file",
      ready,
      "--fixture",
      fixture,
    ],
    { env: environment, stdio: "ignore" },
  );
  const ended = once(child, "close");
  try {
    await until(() => existsSync(ready) || child.exitCode !== null);
    const { port } = JSON.parse(readFileSync(ready, "utf8"));
    const answer = await local.fetch(`http://127.0.0.1:${port}/v1/models`, { signal: AbortSignal.timeout(3000) });
    assert.equal(answer.status, 200);
    const body = await answer.text();
    const delegatedFolder = join(home, "delegated-catalog");
    mkdirSync(delegatedFolder);
    writeFileSync(join(delegatedFolder, `${CONFIG.provider}.json`), body);
    const pi = spawnSync(
      process.execPath,
      [
        "--input-type=module",
        "-e",
        `import { readSavedModels } from './extensions/index.ts'; console.log(JSON.stringify(readSavedModels()));`,
      ],
      {
        env: {
          ...environment,
          PI_DELEGATED_RUN: "1",
          [`${CONFIG.envPrefix}_STATE_DIR`]: join(home, "absent-state"),
          [`${CONFIG.envPrefix}_CATALOG_DIR`]: delegatedFolder,
        },
        cwd: root,
        encoding: "utf8",
      },
    );
    assert.equal(pi.status, 0, pi.stderr);
    assert.deepEqual(
      JSON.parse(pi.stdout).map((/** @type {{id:string}} */ model) => model.id),
      ["fake-model", "fake-model-2"],
    );
    assert.equal(existsSync(join(home, "absent-state")), false);
  } finally {
    child.kill("SIGINT");
    await ended;
  }
});
