import assert from "node:assert/strict";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { tempDir } from "../core/temp-dir.mjs";

const manifest = JSON.parse(readFileSync(new URL("../../repo.json", import.meta.url), "utf8"));
const pkg = JSON.parse(readFileSync(new URL("../../package.json", import.meta.url), "utf8"));
const bridge = JSON.parse(readFileSync(new URL("../../bridge.json", import.meta.url), "utf8"));

/**
 * @param {any} doc
 * @returns {string[]}
 */
function deriveManifestKeys(doc) {
  const repo = doc.name;
  /** @type {string[]} */
  const keys = [];
  const seen = new Set();
  /** @param {unknown[]} tuple */
  const record = (tuple) => {
    const key = JSON.stringify(tuple);
    assert.ok(!seen.has(key), `duplicate structured capability key: ${key}`);
    seen.add(key);
    keys.push(key);
  };
  for (const cmd of doc.commands ?? []) {
    record(["cli", repo, cmd.name]);
    for (const opt of cmd.options ?? []) {
      record(["cli-option", repo, cmd.name, [], opt]);
    }
    /** @type {{ path: string[], node: any }[]} */
    const stack = [...(cmd.subcommands ?? [])].reverse().map((sub) => ({ path: [sub.name], node: sub }));
    while (stack.length > 0) {
      const current = stack.pop();
      if (!current) break;
      const { path, node } = current;
      record(["cli-subcommand", repo, cmd.name, path]);
      for (const opt of node.options ?? []) {
        record(["cli-option", repo, cmd.name, path, opt]);
      }
      for (const child of [...(node.subcommands ?? [])].reverse()) {
        stack.push({ path: [...path, child.name], node: child });
      }
    }
  }
  for (const tool of doc.pi_tools ?? []) {
    record(["pi-tool", repo, tool.name]);
  }
  for (const slash of doc.slash_commands ?? []) {
    record(["slash-command", repo, slash.name]);
  }
  return keys.sort();
}

/**
 * @param {any} doc
 * @param {string[]} expectedKeys
 */
function assertManifestMatchesCode(doc, expectedKeys) {
  const actualKeys = deriveManifestKeys(doc);
  const actualSet = new Set(actualKeys);
  const expectedSet = new Set(expectedKeys);
  const missing = expectedKeys.filter((k) => !actualSet.has(k));
  const extra = actualKeys.filter((k) => !expectedSet.has(k));
  assert.equal(
    missing.length === 0 && extra.length === 0,
    true,
    `repo.json structured keys drifted from code: missing=[${missing.join(", ")}] extra=[${extra.join(", ")}]`,
  );
}

async function deriveCodeKeys() {
  /** @type {string[]} */
  const keys = [];
  for (const binName of Object.keys(pkg.bin ?? {})) {
    keys.push(JSON.stringify(["cli", manifest.name, binName]));
  }
  const home = tempDir("pi-claude-sub-manifest-");
  const envPrefix = bridge.envPrefix;
  const saved = {
    PI_CODING_AGENT_DIR: process.env.PI_CODING_AGENT_DIR,
    state: process.env[`${envPrefix}_STATE_DIR`],
    port: process.env[`${envPrefix}_PORT`],
    python: process.env[`${envPrefix}_PYTHON`],
  };
  try {
    const agentDir = join(home, "agent");
    const stateDir = join(home, "state");
    mkdirSync(agentDir, { recursive: true });
    mkdirSync(join(stateDir, "catalog"), { recursive: true });
    writeFileSync(
      join(stateDir, "catalog", `${bridge.provider}.json`),
      JSON.stringify({
        schema: `${bridge.schemaPrefix}.catalog.v1`,
        provider: bridge.provider,
        models: [],
        observedAt: 1,
      }),
    );
    const stubPython = join(home, "python");
    writeFileSync(stubPython, "#!/bin/sh\nexit 3\n", { mode: 0o755 });
    process.env.PI_CODING_AGENT_DIR = agentDir;
    process.env[`${envPrefix}_STATE_DIR`] = stateDir;
    process.env[`${envPrefix}_PORT`] = "9";
    process.env[`${envPrefix}_PYTHON`] = stubPython;

    const ext = await import("../../extensions/index.ts");
    const fakePi = /** @type {any} */ ({
      on() {},
      registerProvider() {},
      events: { on: () => () => {}, emit() {} },
      registerTool: (/** @type {any} */ tool) => {
        keys.push(JSON.stringify(["pi-tool", manifest.name, tool.name]));
      },
      registerCommand: (/** @type {string} */ name) => {
        keys.push(JSON.stringify(["slash-command", manifest.name, `/${name}`]));
      },
    });
    ext.default(fakePi);
  } finally {
    if (saved.PI_CODING_AGENT_DIR === undefined) delete process.env.PI_CODING_AGENT_DIR;
    else process.env.PI_CODING_AGENT_DIR = saved.PI_CODING_AGENT_DIR;
    if (saved.state === undefined) delete process.env[`${envPrefix}_STATE_DIR`];
    else process.env[`${envPrefix}_STATE_DIR`] = saved.state;
    if (saved.port === undefined) delete process.env[`${envPrefix}_PORT`];
    else process.env[`${envPrefix}_PORT`] = saved.port;
    if (saved.python === undefined) delete process.env[`${envPrefix}_PYTHON`];
    else process.env[`${envPrefix}_PYTHON`] = saved.python;
  }
  return keys.sort();
}

test("repo.json structured capability keys match pi-claude-sub package and extension", async () => {
  assert.deepEqual(manifest.commands, []);
  assert.deepEqual(manifest.pi_tools, []);
  assert.deepEqual(manifest.slash_commands, []);
  const expected = await deriveCodeKeys();
  assertManifestMatchesCode(manifest, expected);
});

test("manifest drift check fails on both undeclared code registrations and extra manifest declarations", async () => {
  const expected = await deriveCodeKeys();
  const undeclaredTool = [...expected, JSON.stringify(["pi-tool", "pi-claude-sub", "undeclared_tool"])];
  assert.throws(
    () => assertManifestMatchesCode(manifest, undeclaredTool),
    (err) =>
      err instanceof Error &&
      err.message.includes("missing=[") &&
      err.message.includes('["pi-tool","pi-claude-sub","undeclared_tool"]'),
  );
  const undeclaredSlash = [...expected, JSON.stringify(["slash-command", "pi-claude-sub", "/undeclared"])];
  assert.throws(
    () => assertManifestMatchesCode(manifest, undeclaredSlash),
    (err) =>
      err instanceof Error &&
      err.message.includes("missing=[") &&
      err.message.includes('["slash-command","pi-claude-sub","/undeclared"]'),
  );
  const extraTool = structuredClone(manifest);
  extraTool.pi_tools = [{ name: "phantom_tool", does: "Extra manifest tool" }];
  assert.throws(
    () => assertManifestMatchesCode(extraTool, expected),
    (err) =>
      err instanceof Error &&
      err.message.includes("extra=[") &&
      err.message.includes('["pi-tool","pi-claude-sub","phantom_tool"]'),
  );
  const extraSlash = structuredClone(manifest);
  extraSlash.slash_commands = [{ name: "/phantom", does: "Extra manifest command" }];
  assert.throws(
    () => assertManifestMatchesCode(extraSlash, expected),
    (err) =>
      err instanceof Error &&
      err.message.includes("extra=[") &&
      err.message.includes('["slash-command","pi-claude-sub","/phantom"]'),
  );
});
