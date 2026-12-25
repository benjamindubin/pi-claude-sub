// The programs that the extension and setup start. PATH can hold a relative or an empty entry, which names the folder
// that Pi is opened in, and that folder must not choose a program. Shared core.
import assert from "node:assert/strict";
import { chmodSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import * as endpoint from "../../extensions/endpoint.ts";
import { tempDir } from "./temp-dir.mjs";

const root = fileURLToPath(new URL("../..", import.meta.url));
const ENV = JSON.parse(readFileSync(join(root, "bridge.json"), "utf8")).envPrefix;

/** Runs `check` with these variables, and puts the old ones back. @param {Record<string, string | undefined>} values @param {() => void} check */
function withEnv(values, check) {
  const before = Object.fromEntries(Object.keys(values).map((key) => [key, process.env[key]]));
  const set = (/** @type {Record<string, string | undefined>} */ all) => {
    for (const [key, value] of Object.entries(all)) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
  };
  set(values);
  try {
    check();
  } finally {
    set(before);
  }
}

test("launchctl is macOS's own, wherever PATH looks first", () => {
  withEnv({ [`${ENV}_LAUNCHCTL`]: undefined, PATH: "./node_modules/.bin:/usr/bin:/bin:" }, () =>
    assert.equal(endpoint.launchctl(), "/bin/launchctl"),
  );
  withEnv({ [`${ENV}_LAUNCHCTL`]: "/a/test/launchctl" }, () => assert.equal(endpoint.launchctl(), "/a/test/launchctl"));
});

test("a program on PATH is never the one in the opened folder", () => {
  const opened = tempDir("bridge-opened-");
  const chosen = tempDir("bridge-chosen-");
  mkdirSync(join(opened, "node_modules/.bin"), { recursive: true });
  for (const folder of [opened, join(opened, "node_modules/.bin"), chosen]) {
    writeFileSync(join(folder, "python3"), "#!/bin/sh\n");
    chmodSync(join(folder, "python3"), 0o755);
  }
  const before = process.cwd();
  process.chdir(opened);
  try {
    for (const PATH of [`./node_modules/.bin:${chosen}`, `:${chosen}:`])
      withEnv({ PATH }, () => assert.equal(endpoint.programOnPath("python3"), join(chosen, "python3"), PATH));
    for (const PATH of ["./node_modules/.bin", ":", "", undefined])
      withEnv({ PATH }, () => assert.equal(endpoint.programOnPath("python3"), undefined, String(PATH)));
  } finally {
    process.chdir(before);
  }
});
