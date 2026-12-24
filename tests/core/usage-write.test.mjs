// Both writers consume the same reading, preserve other providers' files, and publish the same bytes.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, readdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { tempDir } from "./temp-dir.mjs";

const root = new URL("../../", import.meta.url);
const config = JSON.parse(readFileSync(new URL("bridge.json", root), "utf8"));
const home = tempDir("bridge-usage-write-");
const agent = join(home, "agent");
const state = join(home, "state");
const xdg = join(home, "xdg-state");
const sandbox = join(xdg, "pi-subagent-sandbox");
const usage = join(sandbox, "usage.d");
const otherTool = join(agent, "other-tool");
const reserve = [
  { seconds: 18000, percent: 67.5 },
  { seconds: 60, percent: 1e-7 },
];
process.env.HOME = home;
process.env.PI_CODING_AGENT_DIR = agent;
process.env[`${config.envPrefix}_STATE_DIR`] = state;
process.env[`${config.envPrefix}_PORT`] = "9";
process.env.XDG_STATE_HOME = xdg;
process.env.OTHER_TOOL_DIR = otherTool;
delete process.env.PI_DELEGATED_RUN;
const ext = await import("../../extensions/index.ts");
const fields = await import("../../extensions/usage-fields.ts");
const account = "example:4f07a69a6c0bea194b64728e01f99d40";
const computer = "usage-fixture.local";

/** @param {...string} args */
function command(...args) {
  return spawnSync("python3", ["-B", "tests/core/fake_endpoint.py", "usage", ...args], {
    encoding: "utf8",
    env: { ...process.env, FAKE_USAGE_COMPUTER: computer },
  });
}

test("usage --write copies all the fields with the same bytes as the extension", () => {
  mkdirSync(agent);
  mkdirSync(otherTool, { recursive: true });
  writeFileSync(join(agent, `${config.package}.json`), JSON.stringify({ docsTrim: true, usageReserve: reserve }));
  const missing = command("--write");
  assert.equal(missing.status, 0, missing.stderr);
  assert.equal(existsSync(sandbox), false);
  assert.equal(existsSync(join(otherTool, "usage.d")), false, "another tool's folder is never written");
  assert.equal(existsSync(join(state, "usage.lock")), false);

  mkdirSync(usage, { recursive: true });
  const old = JSON.stringify({ schema: "pi-subagent-sandbox.usage.v1", providers: [config.provider] });
  const other = JSON.stringify({ schema: "pi-subagent-sandbox.usage.v1", providers: ["example-other"] });
  writeFileSync(join(usage, "old.json"), old);
  writeFileSync(join(usage, "other.json"), other);
  const read = command("--write");
  assert.equal(read.status, 0, read.stderr);
  assert.doesNotMatch(read.stdout, /member-é|organization-a|accountIdentity/);
  const record = JSON.parse(read.stdout);
  const [main, small] = record.pools;
  assert.equal(record.account, account);
  assert.equal(main.account, account);
  assert.equal(ext.snapshot(record, "conv-1", "model-a", 1).account, account);
  assert.equal(main.scope, undefined);
  assert.equal(main.computer, computer);
  assert.equal(small.scope, `${config.provider}-small`);
  assert.equal(small.plan, "Example plan");
  assert.deepEqual(small.reserve, reserve);
  assert.equal(existsSync(join(usage, "old.json")), false);
  assert.equal(existsSync(join(otherTool, "usage.d")), false, "another tool's folder stays untouched");
  assert.equal(existsSync(join(state, "usage.lock")), false);
  const files = () =>
    Object.fromEntries(readdirSync(usage).map((file) => [file, readFileSync(join(usage, file), "utf8")]));
  const python = files();
  assert.equal(JSON.parse(python[`${config.provider}.json`]).schema, "pi-subagent-sandbox.usage.v1");
  assert.equal(python["other.json"], other);
  writeFileSync(join(usage, "old.json"), old);
  ext.writeUsageFiles(record);
  assert.deepEqual(files(), python);
  assert.deepEqual(ext.writeUsageFiles(null), [], "a failed reading leaves the last files alone");
  assert.deepEqual(files(), python);
});

test("sandbox usage folder falls back to ~/.local/state/pi-subagent-sandbox/usage.d when XDG_STATE_HOME is unset or relative", (t) => {
  const savedHome = process.env.HOME;
  const savedXdg = process.env.XDG_STATE_HOME;
  try {
    for (const value of [undefined, "", "relative/state"]) {
      const caseHome = tempDir("bridge-usage-fallback-", t);
      const defaultSandbox = join(caseHome, ".local", "state", "pi-subagent-sandbox");
      const defaultUsage = join(defaultSandbox, "usage.d");
      mkdirSync(defaultSandbox, { recursive: true });
      process.env.HOME = caseHome;
      if (value === undefined) delete process.env.XDG_STATE_HOME;
      else process.env.XDG_STATE_HOME = value;
      assert.equal(existsSync(defaultUsage), false);
      assert.equal(ext.sandboxUsageDir(), defaultUsage);
      const written = command("--write");
      assert.equal(written.status, 0, written.stderr);
      const saved = JSON.parse(readFileSync(join(defaultUsage, `${config.provider}.json`), "utf8"));
      assert.equal(saved.schema, "pi-subagent-sandbox.usage.v1");
    }
  } finally {
    if (savedHome === undefined) delete process.env.HOME;
    else process.env.HOME = savedHome;
    if (savedXdg === undefined) delete process.env.XDG_STATE_HOME;
    else process.env.XDG_STATE_HOME = savedXdg;
  }
});

test("invalid optional fields are omitted and a delegated writer neither reads usage nor writes files", () => {
  writeFileSync(join(agent, `${config.package}.json`), JSON.stringify({ usageReserve: [{ seconds: 0, percent: 3 }] }));
  const invalid = command();
  assert.equal(invalid.status, 0, invalid.stderr);
  assert.equal(JSON.parse(invalid.stdout).pools[0].reserve, undefined);
  assert.deepEqual(
    fields.usageFields({
      account: "bad",
      scope: "this has spaces",
      plan: "x".repeat(65),
      computer: 42,
      reserve: [],
      signInExpiresAt: "2027-02-30T00:00:00Z",
    }),
    {},
  );
  assert.deepEqual(fields.usageFields({ signInExpiresAt: "2027-01-15T18:56:01Z" }), {
    signInExpiresAt: "2027-01-15T18:56:01Z",
  });
  assert.deepEqual(fields.usageFields({ signInExpiresAt: "0001-01-01T00:00:00Z" }), {
    signInExpiresAt: "0001-01-01T00:00:00Z",
  });
  assert.deepEqual(fields.usageFields({ signInExpiresAt: "0000-01-01T00:00:00Z" }), {});
  assert.equal(fields.wholeSetting(0), 0);
  assert.equal(fields.wholeSetting(7), 7);
  for (const bad of [-1, 1.5, "7", true, null]) assert.equal(fields.wholeSetting(bad), null);
  const missingState = join(home, "delegated-state");
  const previously = process.env[`${config.envPrefix}_STATE_DIR`];
  process.env[`${config.envPrefix}_STATE_DIR`] = missingState;
  process.env.PI_DELEGATED_RUN = "1";
  try {
    const delegated = command("--write");
    assert.equal(delegated.status, 0, delegated.stderr);
    assert.equal(delegated.stdout, "");
    assert.equal(delegated.stderr, `${config.package}: A delegated run writes no usage files.\n`);
    assert.equal(existsSync(missingState), false);
  } finally {
    process.env[`${config.envPrefix}_STATE_DIR`] = previously;
    delete process.env.PI_DELEGATED_RUN;
  }
});

test("extension readUsage caches a first unavailable reading with its cause", async () => {
  const freshState = join(home, "fresh-cache-state");
  mkdirSync(freshState, { recursive: true });
  const fakePython = join(home, "fake-python-ended");
  const ended = JSON.stringify({
    provider: config.provider,
    status: "unavailable",
    signIn: "failed",
    loginEnded: "time_limit",
    reason: "Example login ended (time_limit).",
    rows: [],
  });
  writeFileSync(fakePython, `#!/bin/sh\nprintf '%s\\n' '${ended}'\n`, { mode: 0o755 });
  const check = spawnSync(
    process.execPath,
    [
      "--experimental-strip-types",
      "--input-type=module",
      "-e",
      `const ext = await import(${JSON.stringify(new URL("extensions/index.ts", root).href)});\nconst rec = await ext.readUsage(true);\nprocess.stdout.write(JSON.stringify(rec));`,
    ],
    {
      encoding: "utf8",
      env: {
        ...process.env,
        [`${config.envPrefix}_STATE_DIR`]: freshState,
        [`${config.envPrefix}_PYTHON`]: fakePython,
      },
    },
  );
  assert.equal(check.status, 0, check.stderr);
  const returned = JSON.parse(check.stdout);
  assert.equal(returned.loginEnded, "time_limit");
  const cacheFile = join(freshState, "usage.json");
  assert.equal(existsSync(cacheFile), true);
  assert.equal(JSON.parse(readFileSync(cacheFile, "utf8")).loginEnded, "time_limit");
});
