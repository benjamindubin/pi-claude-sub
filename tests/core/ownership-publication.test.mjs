// A concurrent lock reader sees complete supervisor records, and a failed start reports a separate cleanup failure.
// The readers run in separate processes at the write boundary. No native CLI or production port is used.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { createServer } from "node:net";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { tempDir } from "./temp-dir.mjs";

const root = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const config = JSON.parse(readFileSync(join(root, "bridge.json"), "utf8"));

async function fixture() {
  const home = tempDir("bridge-publication-");
  const state = join(home, "state");
  const bin = join(home, "bin");
  mkdirSync(bin);
  mkdirSync(join(home, "tmp"));
  writeFileSync(join(bin, "pi"), `#!/bin/sh\ncase "$1" in --version) echo 1.5.0 ;; list) echo "  ${root}" ;; esac\n`, {
    mode: 0o755,
  });
  const python = join(bin, "python");
  writeFileSync(python, '#!/bin/sh\necho "fixture Python stopped" >&2\nexit 3\n', { mode: 0o755 });
  const port = await new Promise((resolve) => {
    const server = createServer();
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      server.close(() => resolve(typeof address === "object" && address ? address.port : 0));
    });
  });
  const env = {
    ...process.env,
    HOME: home,
    XDG_CONFIG_HOME: join(home, "config"),
    XDG_CACHE_HOME: join(home, "cache"),
    XDG_STATE_HOME: join(home, "xdg-state"),
    TMPDIR: join(home, "tmp"),
    PI_CODING_AGENT_DIR: join(home, "agent"),
    PATH: `${bin}:${process.env.PATH}`,
    [`${config.envPrefix}_PORT`]: String(port),
    [`${config.envPrefix}_STATE_DIR`]: state,
    [`${config.envPrefix}_PYTHON`]: python,
    TEST_ROOT: root,
    TEST_HOME: home,
    TEST_STATE: state,
  };
  delete env.PI_DELEGATED_RUN;
  delete env.NODE_OPTIONS;
  return { home, state, env };
}

for (const scenario of ["publication", "write failure", "temporary-name collision"]) {
  test(`an endpoint lock reader sees the previous complete record during ${scenario}`, async () => {
    const { home, env } = await fixture();
    if (scenario === "write failure") env.TEST_FAIL_WRITE = "1";
    if (scenario === "temporary-name collision") env.TEST_COLLISION = "1";
    const runner = join(home, "endpoint-runner.mjs");
    const reader = join(home, "endpoint-reader.mjs");
    writeFileSync(
      reader,
      `
import { readFileSync } from "node:fs";
const ext = await import(process.env.TEST_ROOT + "/extensions/endpoint.ts");
const path = process.env.TEST_STATE + "/endpoint.lock";
let record; try { record = JSON.parse(readFileSync(path, "utf8")); } catch { record = null; }
const took = process.env.TEST_FAIL_WRITE ? false : ext.takeLock(path);
console.log(JSON.stringify({ took, record }));
if (took) ext.dropLock(path);
`,
    );
    writeFileSync(
      runner,
      `
import fs from "node:fs";
import { spawnSync } from "node:child_process";
import { syncBuiltinESMExports } from "node:module";
const originalWrite = fs.writeFileSync;
const originalWriteSync = fs.writeSync;
const originalOpen = fs.openSync;
let read;
let temporaryFd;
let afterFailure;
let collisionPath;
function observe(path) {
  fs.utimesSync(path, 1, 1);
  const result = spawnSync(process.execPath, [process.env.TEST_HOME + "/endpoint-reader.mjs"], { env: process.env, encoding: "utf8" });
  read = { status: result.status, stdout: result.stdout, stderr: result.stderr };
}
fs.openSync = function(path, flags, mode) {
  const temporary = typeof path === "string" && path.startsWith(process.env.TEST_STATE + "/endpoint.lock.") && flags === "wx";
  if (temporary && process.env.TEST_COLLISION && !collisionPath) {
    const existing = originalOpen.call(fs, path, "wx", 0o600);
    originalWriteSync.call(fs, existing, "collision");
    fs.closeSync(existing);
    collisionPath = path;
  }
  const fd = originalOpen.call(fs, path, flags, mode);
  if (temporary) {
    temporaryFd = fd;
    observe(path);
  }
  return fd;
};
fs.writeSync = function(fd, data, ...rest) {
  if (typeof data === "string" && data.includes('"token"') && data.includes('"at"')) {
    const value = JSON.parse(data);
    value.supervisors = [{ pid: process.pid, start: Math.round(Date.now() / 1000 - process.uptime()) }];
    data = JSON.stringify(value);
  }
  return originalWriteSync.call(fs, fd, data, ...rest);
};
fs.writeFileSync = function(path, data, options) {
  if (path === temporaryFd && process.env.TEST_FAIL_WRITE) {
    originalWriteSync.call(fs, path, String(data).slice(0, 5));
    try { afterFailure = JSON.parse(fs.readFileSync(process.env.TEST_STATE + "/endpoint.lock", "utf8")); } catch { afterFailure = null; }
    throw new Error("injected write failure");
  }
  if (typeof path === "string" && typeof data === "string" && data.includes('"supervisors"') && path.startsWith(process.env.TEST_STATE)) {
    const fd = fs.openSync(path, options?.flag ?? "w", options?.mode ?? 0o666);
    try {
      observe(path);
      if (process.env.TEST_FAIL_WRITE) {
        originalWriteSync.call(fs, fd, data.slice(0, 5));
        try { afterFailure = JSON.parse(fs.readFileSync(path, "utf8")); } catch { afterFailure = null; }
        throw new Error("injected write failure");
      }
      originalWriteSync.call(fs, fd, data);
    } finally { fs.closeSync(fd); }
    return;
  }
  return originalWrite.call(fs, path, data, options);
};
syncBuiltinESMExports();
const ext = await import(process.env.TEST_ROOT + "/extensions/endpoint.ts");
try { await ext.ensureEndpoint(); } catch {}
console.log(JSON.stringify({ read, afterFailure, collision: collisionPath && fs.readFileSync(collisionPath, "utf8") }));
`,
    );
    const run = spawnSync(process.execPath, [runner], { env, encoding: "utf8", timeout: 30000 });
    assert.equal(run.status, 0, run.stderr);
    const { read: observed, afterFailure, collision } = JSON.parse(run.stdout.trim());
    assert.equal(observed.status, 0, observed.stderr);
    const reading = JSON.parse(observed.stdout);
    assert.equal(reading.took, false, "the concurrent reader must not take the start lock");
    if (scenario === "write failure")
      assert.equal(afterFailure?.supervisors?.length, 1, "a partial write keeps the previous supervisor");
    assert.equal(reading.record?.supervisors?.length, 1, "the previous supervisor remains visible");
    if (scenario === "write failure")
      assert.deepEqual(afterFailure, reading.record, "a partial write keeps the old record intact");
    if (scenario === "temporary-name collision") assert.equal(collision, "collision", "the other file is untouched");
  });
}

for (const collision of [false, true]) {
  test(`a setup lock reader cannot remove a supervisor ${collision ? "after an owner-name collision" : "while its record is published"}`, async () => {
    const { home, env } = await fixture();
    if (collision) env.TEST_COLLISION = "1";
    const order = join(home, "reader-order.cjs");
    const preload = join(home, "setup-preload.cjs");
    const resultPath = join(home, "result.json");
    writeFileSync(
      order,
      `
const fs = require("node:fs");
const { syncBuiltinESMExports } = require("node:module");
const original = fs.readdirSync;
fs.readdirSync = function(path, ...args) {
  const names = original.call(fs, path, ...args);
  if (path === process.env.TEST_STATE + ".lock" && names.every(name => typeof name === "string")) {
    names.sort((a, b) => fs.statSync(path + "/" + a).size - fs.statSync(path + "/" + b).size);
  }
  return names;
};
syncBuiltinESMExports();
`,
    );
    writeFileSync(
      preload,
      `
const fs = require("node:fs");
const cp = require("node:child_process");
const { syncBuiltinESMExports } = require("node:module");
const original = fs.writeFileSync;
const originalOpen = fs.openSync;
const originalLink = fs.linkSync;
let observed;
let collisionPath;
function contender(path) {
  const result = cp.spawnSync(process.execPath, ["--require", process.env.TEST_HOME + "/reader-order.cjs", process.env.TEST_ROOT + "/script/setup.mjs", "--start-endpoint"], { env: process.env, encoding: "utf8" });
  return { status: result.status, stderr: result.stderr, present: fs.existsSync(path) };
}
fs.openSync = function(path, flags, mode) {
  const fd = originalOpen.call(fs, path, flags, mode);
  if (typeof path === "string" && path.startsWith(process.env.TEST_STATE + ".lock.") && flags === "wx") {
    observed = contender(path);
    original.call(fs, process.env.TEST_HOME + "/result.json", JSON.stringify(observed));
  }
  return fd;
};
fs.linkSync = function(source, target) {
  if (typeof target === "string" && target.startsWith(process.env.TEST_STATE + ".lock/") && process.env.TEST_COLLISION && !collisionPath) {
    const record = { pid: process.pid, start: Math.round(Date.now() / 1000 - process.uptime()), kind: "start", collision: true };
    original.call(fs, target, JSON.stringify(record), { flag: "wx" });
    collisionPath = target;
  }
  originalLink.call(fs, source, target);
  if (typeof target === "string" && target.startsWith(process.env.TEST_STATE + ".lock/")) {
    observed.published = contender(target);
    observed.record = JSON.parse(fs.readFileSync(target, "utf8"));
    if (collisionPath) observed.collision = JSON.parse(fs.readFileSync(collisionPath, "utf8"));
    original.call(fs, process.env.TEST_HOME + "/result.json", JSON.stringify(observed));
  }
};
fs.writeFileSync = function(path, data, options) {
  if (typeof path === "string" && path.startsWith(process.env.TEST_STATE + ".lock") && typeof data === "string" && data.includes('"kind":"start"') && JSON.parse(data).pid !== process.pid) {
    const fd = fs.openSync(path, options?.flag ?? "w", options?.mode ?? 0o666);
    try {
      observed = contender(path);
      fs.writeSync(fd, data);
    } finally { fs.closeSync(fd); }
    original.call(fs, process.env.TEST_HOME + "/result.json", JSON.stringify(observed));
    return;
  }
  return original.call(fs, path, data, options);
};
syncBuiltinESMExports();
`,
    );
    const run = spawnSync(
      process.execPath,
      ["--require", preload, join(root, "script", "setup.mjs"), "--start-endpoint"],
      {
        env,
        encoding: "utf8",
        timeout: 30000,
      },
    );
    assert.notEqual(run.status, null, run.stderr);
    const observed = JSON.parse(readFileSync(resultPath, "utf8"));
    assert.equal(observed.status, 1, observed.stderr);
    assert.match(observed.stderr, /another start/);
    assert.equal(observed.present, true, "the reader must not remove the record being written");
    assert.equal(observed.published?.status, 1, "the published owner also excludes a start");
    assert.equal(observed.published?.present, true);
    assert.equal(observed.record?.kind, "start");
    if (collision) assert.equal(observed.collision?.collision, true, "the other owner is untouched");
  });
}

for (const same of [false, true]) {
  test(
    same ? "one supervisor failure is not repeated" : "a distinct cleanup failure is reported with the start failure",
    async () => {
      const { home, env } = await fixture();
      if (same) env.TEST_SAME_ERROR = "1";
      const runner = join(home, "double-fault.mjs");
      writeFileSync(
        runner,
        `
import cp from "node:child_process";
import { EventEmitter } from "node:events";
import { PassThrough, Writable } from "node:stream";
import { syncBuiltinESMExports } from "node:module";
const { local } = await import(process.env.TEST_ROOT + "/extensions/local-request.ts");
let probes = 0;
local.fetch = async () => {
  if (++probes <= 2) throw Object.assign(new Error("refused"), { cause: { code: "ECONNREFUSED" } });
  return new Response(JSON.stringify({ foreign: true }));
};
cp.spawn = () => {
  const child = new EventEmitter();
  child.pid = process.pid;
  child.ref = child.unref = () => child;
  child.stdout = new PassThrough();
  child.stdin = new Writable({
    write(chunk, _encoding, done) {
      const command = String(chunk).trim();
      const reply = command === "start" ? { pid: process.pid } : command === "status" ? { exited: false } : { stopped: false };
      const answer = command === "status" && process.env.TEST_SAME_ERROR ? "not-json" : JSON.stringify(reply);
      queueMicrotask(() => child.stdout.write(answer + "\\n"));
      done();
    },
    final(done) { queueMicrotask(() => child.emit("close", 0, null)); done(); }
  });
  return child;
};
syncBuiltinESMExports();
const ext = await import(process.env.TEST_ROOT + "/extensions/endpoint.ts");
try { await ext.ensureEndpoint(); } catch (error) { console.log(error.message); }
`,
      );
      const run = spawnSync(process.execPath, [runner], { env, encoding: "utf8", timeout: 30000 });
      assert.equal(run.status, 0, run.stderr);
      if (same) {
        assert.match(run.stdout, /supervisor sent an unreadable answer/);
        assert.doesNotMatch(run.stdout, /cleanup.*not confirmed/i);
        assert.equal(run.stdout.match(/unreadable answer/g)?.length, 1);
      } else {
        assert.match(run.stdout, /port .* is in use/);
        assert.match(run.stdout, /cleanup.*not confirmed/i);
        assert.match(run.stdout, /supervisor did not confirm/);
      }
    },
  );
}
