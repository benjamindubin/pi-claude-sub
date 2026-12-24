// A Python that cannot run never takes Pi down: starting the endpoint rejects with a clear error, and the process that
// loaded the extension keeps running. Shared core.
import assert from "node:assert/strict";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { createServer } from "node:net";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { tempDir } from "./temp-dir.mjs";

const root = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const CONFIG = JSON.parse(readFileSync(join(root, "bridge.json"), "utf8"));
const ENV = CONFIG.envPrefix;
const home = tempDir("bridge-spawn-");
const port = await new Promise((resolve) => {
  const probe = createServer();
  probe.listen(0, "127.0.0.1", () => {
    const address = probe.address();
    probe.close(() => resolve(typeof address === "object" && address ? address.port : 0));
  });
});
process.env[`${ENV}_PORT`] = String(port);
process.env[`${ENV}_STATE_DIR`] = join(home, "state");
process.env.PI_CODING_AGENT_DIR = join(home, "agent");
mkdirSync(process.env.PI_CODING_AGENT_DIR, { recursive: true });
const ext = await import("../../extensions/index.ts");

/** @type {unknown[]} */
const uncaught = [];
process.on("uncaughtException", (error) => uncaught.push(error));

for (const [name, make] of [
  ["missing", () => join(home, "no-such-python")],
  [
    "not executable",
    () => {
      const path = join(home, "python-not-executable");
      writeFileSync(path, "#!/bin/sh\nexit 0\n", { mode: 0o644 });
      return path;
    },
  ],
]) {
  test(`a configured Python that is ${name} makes the start reject clearly, and the process stays up`, async () => {
    process.env[`${ENV}_PYTHON`] = /** @type {() => string} */ (make)();
    await assert.rejects(ext.ensureEndpoint(), (/** @type {any} */ error) => {
      assert.match(String(error?.message), /endpoint did not start/);
      assert.match(String(error?.message), /Python|python/);
      return true;
    });
    await new Promise((resolve) => setTimeout(resolve, 200));
    assert.deepEqual(uncaught, []);
  });
}
