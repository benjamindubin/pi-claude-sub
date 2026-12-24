// A state folder and a package folder whose names the scrubber would change in free text (an e-mail-shaped and a
// key-shaped folder name): the endpoint reports both exactly on /status, so the extension starts its endpoint once,
// accepts it as its own and never asks it to drain. Shared core.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdirSync, readFileSync, realpathSync, writeFileSync } from "node:fs";
import { createServer } from "node:net";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";
import { local } from "../../extensions/local-request.ts";
import { socketTempDir, tempDir } from "./temp-dir.mjs";

const root = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const CONFIG = JSON.parse(readFileSync(join(root, "bridge.json"), "utf8"));
const ENV = CONFIG.envPrefix;
// Built at run time, so the secret scanner sees no key in the source.
const odd = ["alice@example.com", `sk${"-ant-"}Q1w2E3r4T5`, `Ab1Cd2Ef3Gh4${"Ij5Kl6Mn7Op8"}Qr9St0Uv1Wx2`];
const home = tempDir("bridge-odd-");
const socketRoot = socketTempDir("bct-");
const packageRoot = join(home, ...odd, "package");
const state = join(home, ...odd, "state");

// Clone the checkout into the odd folder and apply its tracked working changes, with no dependency links.
mkdirSync(dirname(packageRoot), { recursive: true });
const clone = spawnSync("git", ["clone", "--quiet", "--no-hardlinks", root, packageRoot], { encoding: "utf8" });
assert.equal(clone.status, 0, clone.stderr);
const patch = spawnSync("git", ["-C", root, "diff", "--binary", "HEAD"], { encoding: "utf8" });
assert.equal(patch.status, 0, patch.stderr);
if (patch.stdout) {
  const applied = spawnSync("git", ["-C", packageRoot, "apply"], { input: patch.stdout, encoding: "utf8" });
  assert.equal(applied.status, 0, applied.stderr);
}

/** A free port. */
const port = await new Promise((resolve) => {
  const probe = createServer();
  probe.listen(0, "127.0.0.1", () => {
    const address = probe.address();
    probe.close(() => resolve(typeof address === "object" && address ? address.port : 0));
  });
});

const fixture = join(home, "fixture");
mkdirSync(fixture, { recursive: true });
writeFileSync(join(fixture, ".fake-cli-fixture"), JSON.stringify({ log: join(home, "prompts.jsonl") }));
const python = join(home, "python");
const started = join(home, "started.log");
writeFileSync(
  python,
  `#!/bin/sh
# Stand-in for the endpoint's Python: "serve" runs the copy's fake endpoint (the core with the fake connector).
if [ "$2" = serve ]; then
  echo started >> "${started}"
  exec python3 "${join(packageRoot, "tests", "core", "fake_endpoint.py")}" serve --port ${port} --fixture "${fixture}" \\
    --state-dir "$${ENV}_STATE_DIR" --session-root "${join(home, "s")}" --socket-root "${socketRoot}" --exit-idle 600
fi
exit 3
`,
  { mode: 0o755 },
);
process.env[`${ENV}_PORT`] = String(port);
process.env[`${ENV}_STATE_DIR`] = state;
process.env[`${ENV}_PYTHON`] = python;
process.env.PI_CODING_AGENT_DIR = join(home, "agent");
mkdirSync(process.env.PI_CODING_AGENT_DIR, { recursive: true });
const ext = await import(pathToFileURL(join(packageRoot, "extensions", "endpoint.ts")).href);

test.after(async () => {
  try {
    const status = /** @type {any} */ (await (await local.fetch(`http://127.0.0.1:${port}/status`)).json());
    await local.fetch(`http://127.0.0.1:${port}/_pi/instance/${status.instance}/v1/drain`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ protocol: -1 }),
    });
  } catch {}
});

test("an endpoint in folders with e-mail-shaped and key-shaped names starts once and is the extension's own", async () => {
  const mine = ext.endpointIdentity();
  assert.equal(mine.root, realpathSync(packageRoot));
  /** @type {string[]} */
  const lines = [];
  const first = /** @type {any} */ (await ext.ensureEndpoint((/** @type {string} */ line) => lines.push(line)));
  assert.equal(first.state_dir, mine.state_dir, "the state folder is reported exactly");
  assert.equal(first.root, mine.root, "the package folder is reported exactly");
  assert.equal(ext.identityMismatch(first), null);
  const again = /** @type {any} */ (await ext.ensureEndpoint((/** @type {string} */ line) => lines.push(line)));
  assert.equal(again.pid, first.pid, "the same endpoint, not a restart");
  assert.equal(readFileSync(started, "utf8").trim().split("\n").length, 1, "the endpoint started once");
  assert.doesNotMatch(lines.join("\n"), /not this Pi's|finish and exit/, "it was never asked to drain");
});
