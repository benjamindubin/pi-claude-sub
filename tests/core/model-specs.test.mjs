// The bridge publishes the specs of the models it registered with Pi in its usage readings (modelSpecs), and both
// sandbox usage writers copy them with the same bytes.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { getSupportedThinkingLevels } from "@earendil-works/pi-ai";
import { tempDir } from "./temp-dir.mjs";

const root = new URL("../../", import.meta.url);
const config = JSON.parse(readFileSync(new URL("bridge.json", root), "utf8"));
const home = tempDir("bridge-model-specs-");
const agent = join(home, "agent");
const state = join(home, "state");
const xdgState = join(home, "xdg-state");
const sandbox = join(xdgState, "pi-subagent-sandbox");
const usage = join(sandbox, "usage.d");
process.env.HOME = home;
process.env.PI_CODING_AGENT_DIR = agent;
process.env[`${config.envPrefix}_STATE_DIR`] = state;
process.env[`${config.envPrefix}_PORT`] = "9";
process.env.XDG_STATE_HOME = xdgState;
delete process.env.PI_DELEGATED_RUN;
const ext = await import("../../extensions/index.ts");
const specsFile = join(state, "catalog", `${config.provider}.specs.json`);

// As the extension registers them: the fake connector's two models, one that thinks and one that does not.
const thinking = {
  id: "fake-model",
  name: "Fake model",
  reasoning: true,
  thinkingLevelMap: { xhigh: "xhigh", minimal: null },
  contextWindow: 200000,
  maxTokens: 64000,
};
const plain = { id: "fake-model-2", name: "Fake model 2", reasoning: false, contextWindow: 100000, maxTokens: 1000 };
/** @param {any} model */
const spec = (model) => ({
  id: model.id,
  efforts: getSupportedThinkingLevels(model),
  contextWindow: model.contextWindow,
  maxTokens: model.maxTokens,
});

/** @param {...string} args */
function command(...args) {
  return spawnSync("python3", ["-B", "tests/core/fake_endpoint.py", "usage", ...args], { encoding: "utf8" });
}

test("the extension saves the specs of the models it registered, with Pi's efforts for each", () => {
  ext.writeModelSpecs([thinking, plain]);
  const saved = JSON.parse(readFileSync(specsFile, "utf8"));
  assert.equal(saved.schema, `${config.schemaPrefix}.model-specs.v1`);
  assert.equal(saved.provider, config.provider);
  assert.deepEqual(saved.models, [spec(thinking), spec(plain)]);
  assert.deepEqual(saved.models[1].efforts, ["off"]);
  assert.equal(saved.models[0].efforts.includes("minimal"), false, "a level the model maps to null is left out");
  assert.equal(saved.models[0].efforts.includes("xhigh"), true);
});

test("a scoped pool carries its models' specs and the whole-provider pool every other served model's", () => {
  ext.writeModelSpecs([thinking, plain]);
  const read = command();
  assert.equal(read.status, 0, read.stderr);
  const [main, small] = JSON.parse(read.stdout).pools;
  assert.deepEqual(small.models, ["fake-model"]);
  assert.deepEqual(small.modelSpecs, [spec(thinking)]);
  assert.deepEqual(main.modelSpecs, [spec(plain)]);
});

test("usage --write publishes modelSpecs with the same bytes as the extension", () => {
  ext.writeModelSpecs([thinking, plain]);
  mkdirSync(usage, { recursive: true });
  const read = command("--write");
  assert.equal(read.status, 0, read.stderr);
  const files = () =>
    Object.fromEntries(readdirSync(usage).map((file) => [file, readFileSync(join(usage, file), "utf8")]));
  const python = files();
  const published = Object.fromEntries(
    Object.values(python).map((text) => [JSON.parse(text).pool, JSON.parse(text).modelSpecs]),
  );
  assert.deepEqual(published, {
    [config.provider]: [spec(plain)],
    [`${config.provider}-small`]: [spec(thinking)],
  });
  // The TypeScript writer writes into an empty folder, so the comparison sees only what it wrote.
  for (const file of Object.keys(python)) rmSync(join(usage, file));
  ext.writeUsageFiles(JSON.parse(read.stdout));
  assert.deepEqual(files(), python);
  rmSync(sandbox, { recursive: true, force: true });
});

test("a model the saved list no longer offers is left out, though its spec is still saved", () => {
  ext.writeModelSpecs([thinking, plain]);
  const catalog = join(state, "catalog", `${config.provider}.json`);
  const record = { schema: `${config.schemaPrefix}.catalog.v1`, provider: config.provider, observedAt: Date.now() };
  writeFileSync(catalog, JSON.stringify({ ...record, models: [{ id: "fake-model", name: "Fake model" }] }));
  try {
    const [main, small] = JSON.parse(command().stdout).pools;
    assert.deepEqual(small.modelSpecs, [spec(thinking)]);
    assert.equal(main.modelSpecs, undefined, "the removed model's spec is not published");
  } finally {
    rmSync(catalog, { force: true });
  }
});

test("no specs are published before the models are registered, and an invalid entry is left out", () => {
  rmSync(specsFile, { force: true });
  mkdirSync(join(state, "catalog"), { recursive: true });
  const before = JSON.parse(command().stdout);
  assert.deepEqual(
    before.pools.map((/** @type {any} */ pool) => pool.modelSpecs),
    [undefined, undefined],
  );
  const saved = {
    schema: `${config.schemaPrefix}.model-specs.v1`,
    provider: config.provider,
    observedAt: Date.now(),
    models: [
      { id: "fake-model", efforts: [], contextWindow: 1, maxTokens: 1 },
      { id: "fake-model-2", efforts: ["off"], contextWindow: 0, maxTokens: 1 },
    ],
  };
  writeFileSync(specsFile, JSON.stringify(saved));
  const invalid = JSON.parse(command().stdout);
  assert.deepEqual(
    invalid.pools.map((/** @type {any} */ pool) => pool.modelSpecs),
    [undefined, undefined],
  );
  writeFileSync(specsFile, JSON.stringify({ ...saved, provider: "another-provider" }));
  assert.equal(
    JSON.parse(command().stdout).pools.some((/** @type {any} */ pool) => pool.modelSpecs),
    false,
  );
  assert.equal(existsSync(usage), false);
});

test("a Pi that may not own the endpoint writes no specs", () => {
  rmSync(specsFile, { force: true });
  process.env.PI_DELEGATED_RUN = "1";
  try {
    ext.writeModelSpecs([thinking, plain]);
    assert.equal(existsSync(specsFile), false);
  } finally {
    delete process.env.PI_DELEGATED_RUN;
  }
});
