// script/check-package.mjs refuses each kind of package problem, run against small packages in temporary folders.
// Each package gets the repository's own publint and a stand-in gh that reports the repository's visibility.
import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { chmodSync, mkdirSync, realpathSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { delimiter, dirname, join, resolve } from "node:path";
import { test } from "node:test";
import { tempDir } from "../core/temp-dir.mjs";

const script = resolve("script/check-package.mjs");
const publint = resolve("node_modules/.bin/publint");

// A stand-in gh: it prints FAKE_GH_PRIVATE for `gh api repos/<owner>/<name> --jq .private`, or fails with
// FAKE_GH_ERROR when that is set.
const fakeBin = tempDir("check-package-bin-");
writeFileSync(
  join(fakeBin, "gh"),
  '#!/bin/sh\nif [ -n "$FAKE_GH_ERROR" ]; then echo "$FAKE_GH_ERROR" >&2; exit 1; fi\necho "$FAKE_GH_PRIVATE"\n',
);
chmodSync(join(fakeBin, "gh"), 0o755);

// A folder of links to git, npm and node only, so a run can find everything but gh.
const noGhBin = tempDir("check-package-nogh-");
for (const tool of ["git", "npm", "node"]) {
  const found = execFileSync("sh", ["-c", `command -v ${tool}`], { encoding: "utf8" }).trim();
  symlinkSync(realpathSync(found), join(noGhBin, tool));
}

/**
 * A package that passes every check.
 * @param {Record<string, unknown>} [overrides]  package.json fields to replace
 * @param {{ changelog?: string, license?: string | null, files?: Record<string, string> }} [options]
 */
function packageDir(
  overrides = {},
  { changelog = "## [1.0.0] - 2026-01-01\n", license = "MIT License\n\nCopyright (c) 2026 Example\n", files = {} } = {},
) {
  const dir = tempDir("check-package-");
  const pkg = {
    name: "pi-example",
    version: "1.0.0",
    description: "An example Pi package.",
    license: "MIT",
    type: "module",
    keywords: ["pi-package"],
    files: ["index.js"],
    repository: { type: "git", url: "git+https://github.com/example/pi-example.git" },
    pi: { extensions: ["./index.js"] },
    ...overrides,
  };
  writeFileSync(join(dir, "package.json"), JSON.stringify(pkg));
  const name = typeof pkg.name === "string" ? pkg.name : "pi-example";
  writeFileSync(join(dir, "repo.json"), JSON.stringify({ name, version: "1.0.0", license: "MIT" }));
  writeFileSync(join(dir, "CHANGELOG.md"), `# Changelog\n\n${changelog}`);
  writeFileSync(join(dir, "index.js"), "export {};\n");
  if (license !== null) writeFileSync(join(dir, "LICENSE"), license);
  for (const [path, text] of Object.entries(files)) {
    mkdirSync(dirname(join(dir, path)), { recursive: true });
    writeFileSync(join(dir, path), text);
  }
  mkdirSync(join(dir, "node_modules", ".bin"), { recursive: true });
  symlinkSync(realpathSync(publint), join(dir, "node_modules", ".bin", "publint"));
  execFileSync("git", ["init", "-q"], { cwd: dir });
  execFileSync("git", ["remote", "add", "origin", `https://github.com/example/${name}.git`], { cwd: dir });
  return dir;
}

/**
 * The problems the check reports.
 * @param {string} dir
 * @param {string[]} args
 * @param {Record<string, string>} [env]  variables for the run; PATH replaces the one with the stand-in gh
 */
function run(dir, args = [], env = {}) {
  const path = `${fakeBin}${delimiter}${process.env.PATH}`;
  const result = spawnSync(process.execPath, [script, ...args], {
    cwd: dir,
    encoding: "utf8",
    env: { ...process.env, NODE_OPTIONS: "", PATH: path, FAKE_GH_PRIVATE: "false", FAKE_GH_ERROR: "", ...env },
  });
  const problems = result.stderr
    .split("\n")
    .filter((line) => line.startsWith("check-package: "))
    .map((line) => line.slice("check-package: ".length));
  return { status: result.status, problems };
}

/**
 * @param {string} dir
 * @param {string[]} args
 */
const problems = (dir, ...args) => run(dir, args).problems;

test("a package that follows the rules passes, with and without --release", () => {
  assert.deepEqual(run(packageDir()), { status: 0, problems: [] });
  assert.deepEqual(run(packageDir(), ["--release"]), { status: 0, problems: [] });
});

test("the version must agree across package.json, repo.json and the newest versioned changelog heading", () => {
  assert.match(problems(packageDir({ version: "1.0.1" })).join("\n"), /differs from repo\.json/);
  const old = packageDir({}, { changelog: "## [0.9.0] - 2026-01-01\n" });
  assert.match(problems(old).join("\n"), /differs from the newest CHANGELOG\.md heading \(0\.9\.0\)/);
  const plain = packageDir({}, { changelog: "## 1.0.0\n" });
  assert.match(problems(plain).join("\n"), /CHANGELOG\.md heading \(undefined\)/, "Pi reads only ## [x.y.z]");
  const withUnreleased = packageDir(
    {},
    { changelog: "## [Unreleased]\n\n- Pending change.\n\n## [1.0.0] - 2026-01-01\n" },
  );
  assert.deepEqual(problems(withUnreleased), []);
  assert.deepEqual(problems(withUnreleased, "--release"), []);
  const undated = packageDir({}, { changelog: "## [1.0.0] - unreleased\n" });
  assert.deepEqual(problems(undated), [], "undated heading is allowed before release");
  assert.deepEqual(problems(undated, "--release"), [
    "CHANGELOG.md heading for 1.0.0 must carry a YYYY-MM-DD release date",
  ]);
});

test("Pi's packages must be peer dependencies with any version, never dependencies", () => {
  const bundled = packageDir({ dependencies: { "@earendil-works/pi-ai": "1.5.0" } });
  assert.match(problems(bundled).join("\n"), /pi-ai belongs in peerDependencies/);
  const floor = packageDir({ peerDependencies: { typebox: ">=1.0.0" } });
  assert.deepEqual(problems(floor), ['typebox needs peerDependencies "*"']);
  const devOnly = packageDir({ devDependencies: { "@earendil-works/pi-coding-agent": "1.5.0" } });
  assert.deepEqual(problems(devOnly), ['@earendil-works/pi-coding-agent needs peerDependencies "*"']);
  assert.deepEqual(problems(packageDir({ peerDependencies: { typebox: "*" } })), []);
});

test("the required fields are checked", () => {
  assert.deepEqual(problems(packageDir({ keywords: ["pi"] })), ["package.json keywords need pi-package"]);
  // publint also refuses an empty files list.
  assert.equal(problems(packageDir({ files: [] }))[0], "package.json needs a files allowlist");
  const elsewhere = packageDir({ repository: { type: "git", url: "git+https://github.com/example/other.git" } });
  assert.deepEqual(problems(elsewhere), [
    "package.json repository.url must match git+https://github.com/<owner>/pi-example.git",
  ]);
  assert.deepEqual(problems(elsewhere, "--release"), [
    "package.json repository.url must be git+https://github.com/example/pi-example.git",
  ]);
  const fork = packageDir();
  execFileSync("git", ["remote", "set-url", "origin", "https://github.com/contributor/pi-example.git"], { cwd: fork });
  assert.deepEqual(problems(fork), [], "a contributor fork passes without --release");
  assert.deepEqual(problems(fork, "--release"), [
    "package.json repository.url must be git+https://github.com/contributor/pi-example.git",
  ]);
  const noOrigin = packageDir();
  execFileSync("git", ["remote", "remove", "origin"], { cwd: noOrigin });
  assert.deepEqual(problems(noOrigin), [], "a checkout without origin passes without --release");
  assert.deepEqual(problems(noOrigin, "--release"), [
    "--release needs a GitHub origin remote to confirm the repository URL and visibility",
  ]);
  const renamed = packageDir({ name: "pi-other" });
  writeFileSync(join(renamed, "repo.json"), JSON.stringify({ name: "pi-example", version: "1.0.0", license: "MIT" }));
  assert.deepEqual(problems(renamed).slice(0, 1), ["package.json name pi-other is not repo.json name pi-example"]);
});

test("the name starts with pi-", () => {
  const plain = problems(packageDir({ name: "example" }));
  assert.ok(plain.includes("package.json name example must start with pi-"), plain.join("\n"));
});

test("the license matches repo.json and the LICENSE file's text", () => {
  const other = packageDir({ license: "ISC" }, { license: "ISC License\n" });
  assert.deepEqual(problems(other), ["package.json license must match repo.json"]);
  const apache = packageDir({}, { license: "Apache License\n  Version 2.0, January 2004\n" });
  assert.deepEqual(problems(apache), ["LICENSE does not carry the MIT license text"]);
  assert.deepEqual(problems(packageDir({}, { license: null })), ["LICENSE is missing"]);
  const unknown = packageDir({ license: "WTFPL" });
  writeFileSync(join(unknown, "repo.json"), JSON.stringify({ name: "pi-example", version: "1.0.0", license: "WTFPL" }));
  assert.deepEqual(problems(unknown), ["check-package.mjs knows no LICENSE text for WTFPL; add it to LICENSE_TEXT"]);
});

test("the pi field names at least one resource path, and each path exists", () => {
  const none = "package.json pi must name at least one resource path (extensions, skills, prompts, themes)";
  assert.deepEqual(problems(packageDir({ pi: undefined })), [none]);
  assert.deepEqual(problems(packageDir({ pi: { image: "https://example.com/a.png" } })), [none]);
  const missing = packageDir({ pi: { extensions: ["./index.js"], skills: ["./skills"] } });
  assert.deepEqual(problems(missing), ["package.json pi.skills names ./skills, which does not exist"]);
  const loose = packageDir({ pi: { extensions: "./index.js" } });
  assert.deepEqual(problems(loose), ["package.json pi.extensions must be a list of paths", none]);
  const skills = packageDir(
    { files: ["index.js", "skills"], pi: { skills: ["./skills"] } },
    { files: { "skills/a/SKILL.md": "# A\n" } },
  );
  assert.deepEqual(problems(skills), []);
});

test("each resource the pi field names is in the packed files, not only in the checkout", () => {
  const skill = { "skills/a/SKILL.md": "# A\n", "skills/b/SKILL.md": "# B\n" };
  const pi = { extensions: ["./index.js"], skills: ["./skills"] };
  const left = packageDir({ pi }, { files: skill });
  assert.deepEqual(problems(left), [
    "package.json pi.skills names ./skills, but the package would not include skills/a/SKILL.md, skills/b/SKILL.md; add them to files",
  ]);
  const partial = packageDir({ files: ["index.js", "skills/a"], pi }, { files: skill });
  assert.deepEqual(problems(partial), [
    "package.json pi.skills names ./skills, but the package would not include skills/b/SKILL.md; add it to files",
  ]);
  assert.deepEqual(problems(packageDir({ files: ["index.js", "skills"], pi }, { files: skill })), []);
  const file = packageDir(
    { pi: { extensions: ["./index.js", "./extra.js"] } },
    { files: { "extra.js": "export {};\n" } },
  );
  assert.deepEqual(problems(file), [
    "package.json pi.extensions names ./extra.js, but the package would not include extra.js; add it to files",
  ]);
  // A test and a dotfile inside a resource folder never ship, so a package without them is whole.
  const kept = packageDir(
    { files: ["index.js", "skills", "!skills/a/a.test.mjs"], pi },
    { files: { ...skill, "skills/a/a.test.mjs": "export {};\n", "skills/.DS_Store": "" } },
  );
  assert.deepEqual(problems(kept), []);
});

test("the packed files hold no tests, environment files, keys or home folders", () => {
  const tests = packageDir({ files: ["index.js", "test"] }, { files: { "test/a.test.mjs": "export {};\n" } });
  assert.deepEqual(problems(tests), ["the package would include test/a.test.mjs"]);
  const env = packageDir({ files: ["index.js", ".env"] }, { files: { ".env": "A=1\n" } });
  assert.deepEqual(problems(env), ["the package would include .env"]);
  const key = packageDir({ files: ["index.js", "id.pem"] }, { files: { "id.pem": "x\n" } });
  assert.deepEqual(problems(key), ["the package would include id.pem"]);
  const home = ["", "Users", "someone", "notes"].join("/");
  const personal = packageDir({ files: ["index.js", "doc.md"] }, { files: { "doc.md": `See ${home}.\n` } });
  assert.deepEqual(problems(personal), ["doc.md names a home folder"]);
});

test("a publint that cannot run is named as the cause", () => {
  const dir = packageDir();
  rmSync(join(dir, "node_modules", ".bin", "publint"));
  const found = problems(dir);
  assert.equal(found.length, 1, found.join("\n"));
  assert.match(found[0], /^publint could not run: .*ENOENT/);
});

test("publint's refusal fails the check", () => {
  const broken = packageDir({ main: "./missing.js" });
  assert.deepEqual(problems(broken), ["publint found problems (above)"]);
});

test("a release refuses a package still marked private", () => {
  const locked = packageDir({ private: true });
  assert.deepEqual(problems(locked), [], "before a release, private is allowed");
  assert.deepEqual(problems(locked, "--release"), ["package.json private must be removed before a release"]);
});

test("a release refuses a private repository, and says so when gh cannot answer", () => {
  const dir = packageDir();
  assert.deepEqual(run(dir, [], { FAKE_GH_PRIVATE: "true" }).problems, [], "only a release asks GitHub");
  assert.deepEqual(run(dir, ["--release"], { FAKE_GH_PRIVATE: "true" }).problems, [
    "example/pi-example is not public; only a public repository publishes",
  ]);
  assert.deepEqual(run(dir, ["--release"], { FAKE_GH_ERROR: "HTTP 404: Not Found" }).problems, [
    "gh could not read example/pi-example: HTTP 404: Not Found",
  ]);
  assert.deepEqual(run(dir, ["--release"], { PATH: noGhBin }).problems, [
    "--release needs the GitHub CLI (gh) to confirm the repository is public; install gh",
  ]);
});
