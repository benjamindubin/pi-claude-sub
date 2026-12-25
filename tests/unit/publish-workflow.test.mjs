// The publish workflow's verify step, run with a stand-in git and gh: it passes only a commit on main whose tag
// names the package.json version and whose check run passed. The publish job requires verify, the GitHub release
// environment (for owner review), and id-token: write for npm Trusted Publishing.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { chmodSync, readFileSync, writeFileSync } from "node:fs";
import { delimiter, join } from "node:path";
import { test } from "node:test";
import { tempDir } from "../core/temp-dir.mjs";

const workflow = readFileSync(".github/workflows/publish.yml", "utf8");
const SHA = "1111111111111111111111111111111111111111";
const REPO = "example/pi-example";

/**
 * The lines of one job, without comments, so a word in a comment never counts.
 * @param {string} name
 */
function job(name) {
  const lines = workflow.split("\n").filter((line) => !line.trim().startsWith("#"));
  const start = lines.indexOf(`  ${name}:`);
  assert.ok(start >= 0, `the workflow has the job "${name}"`);
  const end = lines.findIndex((line, i) => i > start && /^ {0,2}\S/.test(line));
  return lines.slice(start + 1, end < 0 ? undefined : end).join("\n");
}

/**
 * The shell script of the step with this name, without its YAML indentation.
 * @param {string} name
 */
function stepScript(name) {
  const lines = workflow.split("\n");
  const start = lines.findIndex((line) => line.trim() === `- name: ${name}`);
  assert.ok(start >= 0, `the workflow has the step "${name}"`);
  const run = lines.findIndex((line, i) => i > start && line.trim() === "run: |");
  const indent = (lines[run + 1].match(/^ */) ?? [""])[0].length;
  const body = [];
  for (const line of lines.slice(run + 1)) {
    if (line.trim() !== "" && line.length - line.trimStart().length < indent) break;
    body.push(line.slice(indent));
  }
  return body.join("\n");
}

const guard = stepScript("Verify the tag names a checked commit on main");

/**
 * GitHub's answers for a release whose every condition holds; a test changes one of them.
 * @returns {{ onMain: boolean, tag: string, checkRuns: object[] }}
 */
function world() {
  return {
    onMain: true,
    tag: "v1.0.0",
    checkRuns: [{ status: "completed", conclusion: "success" }],
  };
}

/**
 * Runs the verify step in a folder with package.json at version 1.0.0, with git and gh replaced.
 * @param {ReturnType<typeof world>} w
 */
function runGuard(w) {
  const dir = tempDir("publish-workflow-");
  writeFileSync(join(dir, "package.json"), JSON.stringify({ name: "pi-example", version: "1.0.0" }));
  writeFileSync(join(dir, "guard.sh"), guard);
  const answers = {
    [`repos/${REPO}/commits/${SHA}/check-runs?check_name=check`]: { check_runs: w.checkRuns },
  };
  writeFileSync(join(dir, "answers.json"), JSON.stringify(answers));
  // gh api <path> --jq <query>: answers from answers.json, filtered with jq the way gh prints it.
  writeFileSync(
    join(dir, "gh"),
    [
      "#!/bin/sh",
      '[ "$1" = api ] && [ "$3" = --jq ] || { echo "unexpected gh call: $*" >&2; exit 2; }',
      'jq -c --arg p "$2" \'.[$p] // error("no answer for \\($p)")\' "$FAKE_ANSWERS" | jq -r "$4"',
      "",
    ].join("\n"),
  );
  // git answers only the question whether the tagged commit is on main.
  writeFileSync(
    join(dir, "git"),
    [
      "#!/bin/sh",
      `[ "$*" = "merge-base --is-ancestor ${SHA} origin/main" ] || { echo "unexpected git call: $*" >&2; exit 2; }`,
      `exit ${w.onMain ? 0 : 1}`,
      "",
    ].join("\n"),
  );
  chmodSync(join(dir, "gh"), 0o755);
  chmodSync(join(dir, "git"), 0o755);
  const result = spawnSync("bash", ["guard.sh"], {
    cwd: dir,
    encoding: "utf8",
    env: {
      ...process.env,
      PATH: `${dir}${delimiter}${process.env.PATH}`,
      FAKE_ANSWERS: join(dir, "answers.json"),
      GITHUB_SHA: SHA,
      GITHUB_REF_NAME: w.tag,
      GITHUB_REPOSITORY: REPO,
    },
  });
  return { ok: result.status === 0, output: result.stdout + result.stderr };
}

test("the workflow verifies first and gates publish behind the release environment and Trusted Publishing", () => {
  assert.match(workflow, /tags: \["v\*"\]/);
  assert.match(
    job("verify"),
    /node script\/check-package\.mjs --release\n\s+env:\n\s+GH_TOKEN: \$\{\{ github\.token \}\}/,
  );
  assert.match(job("publish"), /^ {4}needs: verify\n {4}environment: release\n/);
  assert.match(job("publish"), /^ {6}- run: npm publish --access public$/m);
  // Only the publish job, behind the approval, may ask npm to trust it.
  assert.match(job("publish"), /^ {4}permissions:\n {6}contents: read\n {6}id-token: write$/m);
  const granted = workflow.split("\n").filter((line) => line.trim() === "id-token: write");
  assert.equal(granted.length, 1, "one job alone gets id-token: write");
  assert.doesNotMatch(workflow, /owner\/install/);
});

test("the verify step passes a checked commit on main tagged with its version", (t) => {
  if (spawnSync("jq", ["--version"]).status !== 0) return t.skip("jq is not installed");
  assert.equal(runGuard(world()).ok, true);
  const going = world();
  going.checkRuns.push({ status: "in_progress", conclusion: null });
  assert.equal(runGuard(going).ok, true, "the tag's own check run may still be going");
});

test("the verify step stops a tag off main, a tag that is not v<version>, and a commit without a passing check", (t) => {
  if (spawnSync("jq", ["--version"]).status !== 0) return t.skip("jq is not installed");
  const offMain = world();
  offMain.onMain = false;
  assert.equal(runGuard(offMain).ok, false);
  const wrongTag = world();
  wrongTag.tag = "v1.0.1";
  assert.equal(runGuard(wrongTag).ok, false);
  for (const runs of [
    [],
    [{ status: "in_progress", conclusion: null }],
    [{ status: "completed", conclusion: "failure" }],
  ]) {
    const w = world();
    w.checkRuns = runs;
    assert.equal(runGuard(w).ok, false, JSON.stringify(runs));
  }
});
