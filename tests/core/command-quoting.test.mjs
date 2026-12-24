// A command the bridge prints for a person to copy runs as printed from any folder: the package folder is quoted for
// the shell, so a space or a single quote in it does not split the program's path. Shared core.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { createServer } from "node:net";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { tempDir } from "./temp-dir.mjs";

const root = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const CONFIG = JSON.parse(readFileSync(join(root, "bridge.json"), "utf8"));
process.env[`${CONFIG.envPrefix}_PORT`] = String(
  await new Promise((resolve) => {
    const probe = createServer();
    probe.listen(0, "127.0.0.1", () => {
      const address = probe.address();
      probe.close(() => resolve(typeof address === "object" && address ? address.port : 0));
    });
  }),
);
const home = tempDir("bridge-quoting-");
process.env[`${CONFIG.envPrefix}_STATE_DIR`] = join(home, "state");
process.env.PI_CODING_AGENT_DIR = join(home, "agent");
const ext = await import("../../extensions/index.ts");

for (const folder of ["with a space", "it's here", "both 'kinds' here"]) {
  test(`a printed command for a package folder named ${JSON.stringify(folder)} reaches its script through sh -c`, () => {
    const script = join(home, folder, "script", "setup");
    mkdirSync(dirname(script), { recursive: true });
    writeFileSync(script, '#!/bin/sh\necho "reached $*"\n', { mode: 0o755 });
    const printed = `${ext.shellQuote(script)} --start-endpoint`;
    const ran = spawnSync("/bin/sh", ["-c", printed], { encoding: "utf8", cwd: "/" });
    assert.equal(ran.status, 0, ran.stderr);
    assert.equal(ran.stdout, "reached --start-endpoint\n");
  });
}

test("the start command the errors print is the package's own setup, quoted", () => {
  assert.equal(ext.START_COMMAND, `${ext.shellQuote(join(root, "script", "setup"))} --start-endpoint`);
});
