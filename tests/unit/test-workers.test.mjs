// @ts-check
import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { chmodSync, copyFileSync, mkdirSync, readdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { setTimeout as sleep } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import { tempDir, untilExit } from "../core/temp-dir.mjs";

const repo = fileURLToPath(new URL("../../", import.meta.url));

/** What script/test-workers prints for one value of TEST_LEASE_CORES, or with it unset. @param {string} [cores] */
function workers(cores) {
  const env = { ...process.env };
  delete env.TEST_LEASE_CORES;
  if (cores !== undefined) env.TEST_LEASE_CORES = cores;
  const run = spawnSync(join(repo, "script/test-workers"), [], { env, encoding: "utf8" });
  assert.equal(run.status, 0, run.stderr);
  return run.stdout.trim();
}

/**
 * The cores this test run itself may use: those of the lease it runs under, or undefined without one. A nested pool
 * starts no more workers than that.
 */
function enclosingLease() {
  const cores = workers(process.env.TEST_LEASE_CORES);
  return cores ? Number(cores) : undefined;
}

/**
 * The most of four probe jobs that the test pool, under a lease of `cores`, had running at once. The pool and
 * script/test-workers are copied into a scratch repository whose plan lists the four probes. Each probe marks that it
 * started, waits for a release file, then marks that it is done. Once `cores` probes wait, the test holds a moment,
 * so a probe the lease should keep out has time to start, and then releases them all.
 * @param {import("node:test").TestContext} t @param {number} cores
 */
async function peakUnderLease(t, cores) {
  const dir = tempDir("test-workers-", t);
  const root = join(dir, "repo");
  const marks = join(dir, "marks");
  const release = join(dir, "release");
  mkdirSync(join(root, "script"), { recursive: true });
  mkdirSync(marks);
  for (const name of ["test-pool", "test-workers"]) {
    copyFileSync(join(repo, "script", name), join(root, "script", name));
    chmodSync(join(root, "script", name), 0o755);
  }
  const probe = join(dir, "probe.mjs");
  writeFileSync(
    probe,
    `import { existsSync, writeFileSync } from "node:fs";
const n = process.argv[2];
writeFileSync(${JSON.stringify(marks)} + "/started-" + n, "");
while (!existsSync(${JSON.stringify(release)})) await new Promise((resolve) => setTimeout(resolve, 20));
writeFileSync(${JSON.stringify(marks)} + "/done-" + n, "");
`,
  );
  const jobs = [1, 2, 3, 4].map((n) => ({ name: `probe-${n}`, command: [process.execPath, probe, String(n)] }));
  writeFileSync(join(root, "script", "test-plan.json"), JSON.stringify({ schema: "test-plan.v1", jobs }));
  const runRoot = join(dir, "run");
  mkdirSync(runRoot);
  /** @type {NodeJS.ProcessEnv} */
  const env = { ...process.env, TEST_LEASE_CORES: String(cores) };
  delete env.TEST_FILES_PER_CORE;
  // The pool leads its own process group and stops on the test's signal, so the test's timeout ends it, and the
  // folder's cleanup stops the group, pass or fail.
  const pool = spawn("python3", ["-B", join(root, "script", "test-pool"), "--run-root", runRoot, "--own", runRoot], {
    cwd: root,
    env,
    stdio: ["ignore", "pipe", "pipe"],
    detached: true,
    signal: t.signal,
  });
  pool.on("error", () => {});
  untilExit(t, pool);
  let output = "";
  pool.stdout.on("data", (chunk) => (output += chunk));
  pool.stderr.on("data", (chunk) => (output += chunk));
  const exited = new Promise((resolve) => pool.once("close", (code) => resolve(code)));
  let ended = false;
  exited.then(() => (ended = true));
  let most = 0;
  let reachedAt;
  try {
    while (!ended && !t.signal.aborted) {
      const names = readdirSync(marks);
      const waiting =
        names.filter((n) => n.startsWith("started-")).length - names.filter((n) => n.startsWith("done-")).length;
      most = Math.max(most, waiting);
      if (reachedAt === undefined && waiting >= cores) reachedAt = Date.now();
      if (reachedAt !== undefined && Date.now() - reachedAt >= 500) writeFileSync(release, "");
      await sleep(20);
    }
  } finally {
    // A test that fails or is stopped still lets every probe finish.
    writeFileSync(release, "");
  }
  assert.equal(await exited, 0, output);
  // Every probe ran to its end, so a pool that leaves a job out cannot pass on its peak alone.
  const names = new Set(readdirSync(marks));
  for (const n of [1, 2, 3, 4]) assert.ok(names.has(`started-${n}`) && names.has(`done-${n}`), `probe ${n} ran`);
  return most;
}

test("script/test-workers gives the leased cores as the worker count, and nothing without a valid lease", () => {
  assert.equal(workers("1"), "1");
  assert.equal(workers("2"), "2");
  assert.equal(workers("12"), "12");
  for (const cores of [undefined, "", "0", "02", "-1", "2.5", "two", " 2"])
    assert.equal(workers(cores), "", `${cores}`);
});

test("with a 2-core lease, the test pool has at most 2 jobs running at once", async (t) => {
  const lease = enclosingLease();
  if (lease !== undefined && lease < 2) {
    t.skip(`this run's lease grants ${lease} core, and the case needs 2`);
    return;
  }
  assert.equal(await peakUnderLease(t, 2), 2);
});

test("with a 1-core lease, the test pool runs one job at a time", async (t) => {
  assert.equal(await peakUnderLease(t, 1), 1);
});

test("every Node test file runs as a job of the standard pool, which gives it a 5-minute test timeout", () => {
  const text = readFileSync(join(repo, "script/test"), "utf8");
  const runs = text.split("\n").filter((line) => !/^\s*#/.test(line) && /\bnode --test\b/.test(line));
  assert.deepEqual(runs, [], "script/test starts no node --test of its own");
  const plan = JSON.parse(readFileSync(join(repo, "script/test-plan.json"), "utf8"));
  const nodeJobs = plan.jobs
    .filter((/** @type {any} */ job) => job["node-test"])
    .map((/** @type {any} */ job) => job["node-test"]);
  assert.deepEqual(nodeJobs, ["tests/core/*.test.mjs", "tests/unit/*.test.mjs"]);
  const pool = readFileSync(join(repo, "script/test-pool"), "utf8");
  assert.match(pool, /"--test-timeout=300000"/);
  assert.ok(readdirSync(join(repo, "script")).includes("test-workers"));
});
