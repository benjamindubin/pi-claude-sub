// tests/core/temp-dir.mjs, the one way a Node test makes a temporary folder: a test's folder is removed when the test
// ends, pass or fail, after the processes it registered have exited; a file's folder when the file's tests end.
import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { existsSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { pathToFileURL } from "node:url";
import { pidAlive, processState, TEMP_VARIABLES, tempDir, tempEnv, untilExit } from "./temp-dir.mjs";

const helper = pathToFileURL(join(import.meta.dirname, "temp-dir.mjs")).href;

/** Runs a test file that uses the helper, in a folder of its own, and returns what it printed. @param {string} body */
function runFile(body) {
  const folder = tempDir("temp-dir-case-");
  const file = join(folder, "case.test.mjs");
  writeFileSync(
    file,
    [
      'import { appendFileSync } from "node:fs";',
      'import { test } from "node:test";',
      `import { tempDir } from ${JSON.stringify(helper)};`,
      'const made = (/** @type {string} */ dir) => appendFileSync(process.env.MADE ?? "", dir.concat("\\n"));',
      body,
    ].join("\n"),
  );
  const list = join(folder, "made");
  writeFileSync(list, "");
  // The runner marks its own test processes with NODE_TEST_CONTEXT; a nested run must not inherit it.
  const { NODE_TEST_CONTEXT: _, ...env } = process.env;
  const r = spawnSync(process.execPath, ["--test", file], { encoding: "utf8", env: { ...env, MADE: list } });
  return { status: r.status, out: r.stdout, made: readFileSync(list, "utf8").split("\n").filter(Boolean) };
}

test("a test's folder is removed when the test ends, pass or fail", () => {
  const r = runFile(
    [
      'test("pass", (t) => { made(tempDir("case-", t)); });',
      'test("fail", (t) => { made(tempDir("case-", t)); throw new Error("on purpose"); });',
    ].join("\n"),
  );
  assert.equal(r.status, 1, r.out);
  assert.equal(r.made.length, 2, r.out);
  for (const dir of r.made) assert.equal(existsSync(dir), false, dir);
});

test("a test's folder goes only once the process the test registered has stopped", async (t) => {
  /** @type {{ own: string, child: import("node:child_process").ChildProcess | null }} */
  const seen = { own: "", child: null };
  await t.test("inner", (inner) => {
    seen.own = tempDir("temp-dir-own-", inner);
    // A process that keeps writing into the folder: a folder removed while it still ran would come back.
    const script =
      "const fs = require('node:fs'); setInterval(() => fs.mkdirSync(process.argv[1] + '/w', { recursive: true }), 5);";
    seen.child = spawn(process.execPath, ["-e", script, seen.own], { stdio: "ignore" });
    untilExit(inner, seen.child);
  });
  await new Promise((resolve) => setTimeout(resolve, 100));
  assert.equal(existsSync(seen.own), false, "the folder was removed after the process stopped, and stayed removed");
  const pid = Number(seen.child?.pid);
  const state = processState(pid);
  assert.ok(state === "" || state.startsWith("Z"), `the process was stopped (state ${state})`);
});

test("a file's folder is removed when the file's tests end, and at exit", () => {
  const r = runFile('made(tempDir("case-"));\ntest("one", () => {});');
  assert.equal(r.status, 0, r.out);
  assert.equal(r.made.length, 1, r.out);
  assert.equal(existsSync(r.made[0]), false);
  const plain = spawnSync(
    process.execPath,
    [
      "--input-type=module",
      "-e",
      `const { tempDir } = await import(${JSON.stringify(helper)}); console.log(tempDir("plain-"));`,
    ],
    { encoding: "utf8" },
  );
  assert.equal(plain.status, 0, plain.stderr);
  assert.equal(existsSync(plain.stdout.trim()), false, "a plain program's folder is removed at exit");
});

test("work registered with beforeFolderRemoval runs while the file's folders exist; a file's own after hook does not", () => {
  const r = runFile(
    [
      'import { existsSync } from "node:fs";',
      `import { beforeFolderRemoval } from ${JSON.stringify(helper)};`,
      'const dir = tempDir("case-");',
      "made(dir);",
      'beforeFolderRemoval(() => made(existsSync(dir) ? "before removal: present" : "before removal: gone"));',
      'test.after(() => made(existsSync(dir) ? "own after hook: present" : "own after hook: gone"));',
      'test("one", () => {});',
    ].join("\n"),
  );
  assert.equal(r.status, 0, r.out);
  assert.deepEqual(r.made.slice(1), ["before removal: present", "own after hook: gone"], r.out);
  assert.equal(existsSync(r.made[0]), false);
});

test("a child given an environment of its own keeps the run's temporary folder and caches", () => {
  const values = { TMPDIR: tempDir("temp-dir-env-"), NODE_COMPILE_CACHE: "/run/cache/node", JITI_FS_CACHE: "false" };
  const saved = Object.fromEntries(TEMP_VARIABLES.map((name) => [name, process.env[name]]));
  try {
    Object.assign(process.env, values);
    delete process.env.BRIDGE_TEST_CACHE;
    const printed = spawnSync(
      process.execPath,
      ["-e", "const os = require('node:os'); console.log(JSON.stringify({ tmp: os.tmpdir(), env: process.env }))"],
      { encoding: "utf8", env: { PATH: process.env.PATH, ...tempEnv() } },
    );
    const seen = JSON.parse(printed.stdout);
    assert.equal(seen.tmp, values.TMPDIR);
    for (const [name, value] of Object.entries(values)) assert.equal(seen.env[name], value, name);
    assert.equal("BRIDGE_TEST_CACHE" in seen.env, false, "a variable this process lacks is not invented");
  } finally {
    for (const [name, value] of Object.entries(saved)) {
      if (value === undefined) delete process.env[name];
      else process.env[name] = value;
    }
  }
});

test("a process still running when its test ends is stopped, with its group, before the folder goes", async (t) => {
  /** @type {{ dir: string, pids: number[] }} */
  const seen = { dir: "", pids: [] };
  await t.test("inner", async (inner) => {
    seen.dir = tempDir("temp-dir-group-", inner);
    // A group leader with a child of its own, both of which would run for a minute.
    const child = spawn("/bin/sh", ["-c", "sleep 60 & echo $!; wait"], {
      detached: true,
      stdio: ["ignore", "pipe", "ignore"],
    });
    untilExit(inner, child);
    const grandchild = await new Promise((resolve) =>
      child.stdout.once("data", (chunk) => resolve(Number(String(chunk).trim()))),
    );
    seen.pids = [/** @type {number} */ (child.pid), /** @type {number} */ (grandchild)];
  });
  // Running, as the kernel process table sees it: a stopped process is gone, or a zombie its new parent has not yet collected.
  assert.deepEqual(seen.pids.map(pidAlive), [false, false], "the process and its child were stopped");
  assert.equal(existsSync(seen.dir), false, "then the folder was removed");
});

test("a group whose leader has exited is still stopped, member by member, before the folder goes", async (t) => {
  /** @type {{ dir: string, survivor: number }} */
  const seen = { dir: "", survivor: 0 };
  await t.test("inner", async (inner) => {
    seen.dir = tempDir("temp-dir-orphan-", inner);
    // The leader starts work in its group, prints its id, and exits; the work runs on.
    const child = spawn("/bin/sh", ["-c", "sleep 60 & echo $!; sleep 0.3"], {
      detached: true,
      stdio: ["ignore", "pipe", "ignore"],
    });
    untilExit(inner, child);
    seen.survivor = await new Promise((resolve) =>
      child.stdout.once("data", (chunk) => resolve(Number(String(chunk).trim()))),
    );
    await new Promise((resolve) => child.once("exit", resolve));
  });
  const state = processState(seen.survivor);
  assert.ok(state === "" || state.startsWith("Z"), `the leader's work was stopped (state ${state})`);
  assert.equal(existsSync(seen.dir), false, "then the folder was removed");
});

test("a group that holds only a zombie counts as stopped", async (t) => {
  // A parent outside the group makes a child that leads its own group and exits at once. The parent never collects
  // it, so the group holds only a zombie until the parent ends.
  const parent = spawn(
    "python3",
    [
      "-c",
      "import os,sys,time\npid=os.fork()\nif pid==0:\n os.setpgid(0,0)\n os._exit(0)\nprint(pid,flush=True)\ntime.sleep(60)",
    ],
    { stdio: ["ignore", "pipe", "ignore"] },
  );
  t.after(() => parent.kill("SIGKILL"));
  const zombie = await new Promise((resolve) =>
    parent.stdout.once("data", (chunk) => resolve(Number(String(chunk).trim()))),
  );
  for (;;) {
    const state = processState(zombie);
    if (state.startsWith("Z")) break;
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
  /** @type {{ dir: string }} */
  const seen = { dir: "" };
  await t.test("inner", (inner) => {
    seen.dir = tempDir("temp-dir-zombie-", inner);
    // The zombie, registered as a process the test started.
    const registered = /** @type {any} */ ({
      pid: zombie,
      exitCode: null,
      signalCode: null,
      spawnfile: "python3",
      once() {},
    });
    untilExit(inner, registered);
  });
  assert.equal(existsSync(seen.dir), false, "the folder was removed: a zombie is a stopped process");
});

test("process-group cleanup succeeds without ps on PATH", async (t) => {
  const denyBin = tempDir("temp-dir-no-ps-", t);
  writeFileSync(join(denyBin, "ps"), "#!/bin/sh\nexit 126\n", { mode: 0o755 });
  const savedPath = process.env.PATH ?? "";
  process.env.PATH = `${denyBin}:${savedPath}`;
  t.after(() => {
    process.env.PATH = savedPath;
  });
  /** @type {{ dir: string, pids: number[] }} */
  const seen = { dir: "", pids: [] };
  await t.test("inner", async (inner) => {
    seen.dir = tempDir("temp-dir-no-ps-group-", inner);
    const child = spawn("/bin/sh", ["-c", "sleep 60 & echo $!; wait"], {
      detached: true,
      stdio: ["ignore", "pipe", "ignore"],
    });
    untilExit(inner, child);
    const grandchild = await new Promise((resolve) =>
      child.stdout.once("data", (chunk) => resolve(Number(String(chunk).trim()))),
    );
    seen.pids = [/** @type {number} */ (child.pid), /** @type {number} */ (grandchild)];
  });
  assert.deepEqual(seen.pids.map(pidAlive), [false, false], "the process and its child were stopped without ps");
  assert.equal(existsSync(seen.dir), false, "then the folder was removed");
});
