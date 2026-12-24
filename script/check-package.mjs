#!/usr/bin/env node
// Checks the npm package: the packed files, the package.json fields, the pi resources, the LICENSE text, one version
// across package.json, repo.json and CHANGELOG.md, and Pi's host packages as peer dependencies. With --release, the
// package must not be private and the GitHub repository must be public.
import { execFileSync, spawnSync } from "node:child_process";
import { existsSync, readdirSync, readFileSync, statSync } from "node:fs";
import { join, relative, sep } from "node:path";

const HOST = [
  "@earendil-works/pi-ai",
  "@earendil-works/pi-agent-core",
  "@earendil-works/pi-coding-agent",
  "@earendil-works/pi-tui",
  "typebox",
];
const RESOURCES = ["extensions", "skills", "prompts", "themes"];
/** The well-known text each SPDX id's LICENSE file carries. @type {Record<string, RegExp>} */
const LICENSE_TEXT = {
  MIT: /\bMIT License\b/,
  ISC: /\bISC License\b/,
  "Apache-2.0": /\bApache License\s+Version 2\.0\b/,
  "BSD-2-Clause": /\bBSD 2-Clause License\b/,
  "BSD-3-Clause": /\bBSD 3-Clause License\b/,
  "MPL-2.0": /\bMozilla Public License Version 2\.0\b/,
  "GPL-3.0-only": /\bGNU GENERAL PUBLIC LICENSE\s+Version 3\b/,
  "GPL-3.0-or-later": /\bGNU GENERAL PUBLIC LICENSE\s+Version 3\b/,
};
const release = process.argv.includes("--release");
/** @type {string[]} */
const problems = [];
/** @param {string} file */
const read = (file) => readFileSync(file, "utf8");
const pkg = JSON.parse(read("package.json"));
const repo = JSON.parse(read("repo.json"));

if (pkg.name !== repo.name) problems.push(`package.json name ${pkg.name} is not repo.json name ${repo.name}`);
if (!String(pkg.name).startsWith("pi-")) problems.push(`package.json name ${pkg.name} must start with pi-`);
const heading = read("CHANGELOG.md").match(/^## \[(\d+\.\d+\.\d+)\](?: - (\S+))?/m);
for (const [where, version] of [
  ["repo.json", repo.version],
  ["the newest CHANGELOG.md heading", heading?.[1]],
]) {
  if (version !== pkg.version) problems.push(`package.json version ${pkg.version} differs from ${where} (${version})`);
}
if (release && heading && !/^\d{4}-\d{2}-\d{2}$/.test(heading[2] ?? "")) {
  problems.push(`CHANGELOG.md heading for ${heading[1]} must carry a YYYY-MM-DD release date`);
}
if (!Array.isArray(pkg.files) || pkg.files.length === 0) problems.push("package.json needs a files allowlist");
if (!pkg.keywords?.includes("pi-package")) problems.push("package.json keywords need pi-package");
if (!pkg.license || (repo.license && pkg.license !== repo.license))
  problems.push("package.json license must match repo.json");
const licenseText = LICENSE_TEXT[pkg.license];
if (!existsSync("LICENSE")) problems.push("LICENSE is missing");
else if (!licenseText)
  problems.push(`check-package.mjs knows no LICENSE text for ${pkg.license}; add it to LICENSE_TEXT`);
else if (!licenseText.test(read("LICENSE"))) problems.push(`LICENSE does not carry the ${pkg.license} license text`);

// The resources that exist in the checkout. Whether each is in the package is checked below, from the packed files.
/** @type {{ kind: string, path: string }[]} */
const resources = [];
let named = 0;
for (const kind of RESOURCES) {
  const paths = pkg.pi?.[kind];
  if (paths === undefined) continue;
  if (!Array.isArray(paths)) {
    problems.push(`package.json pi.${kind} must be a list of paths`);
    continue;
  }
  for (const path of paths) {
    named += 1;
    if (typeof path !== "string" || !existsSync(path))
      problems.push(`package.json pi.${kind} names ${path}, which does not exist`);
    else resources.push({ kind, path });
  }
}
if (named === 0) problems.push(`package.json pi must name at least one resource path (${RESOURCES.join(", ")})`);

const escapedName = String(pkg.name).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
const repoUrlPattern = new RegExp(`^git\\+https://github\\.com/[^/]+/${escapedName}\\.git$`);
if (!release) {
  if (typeof pkg.repository?.url !== "string" || !repoUrlPattern.test(pkg.repository.url)) {
    problems.push(`package.json repository.url must match git+https://github.com/<owner>/${pkg.name}.git`);
  }
} else {
  if (pkg.private !== undefined) problems.push("package.json private must be removed before a release");
  const origin = spawnSync("git", ["remote", "get-url", "origin"], { encoding: "utf8" });
  const owner = origin.status === 0 ? origin.stdout.trim().match(/github\.com[:/]([^/]+)\//)?.[1] : undefined;
  if (!owner) {
    problems.push("--release needs a GitHub origin remote to confirm the repository URL and visibility");
  } else {
    const url = `git+https://github.com/${owner}/${pkg.name}.git`;
    if (pkg.repository?.url !== url) problems.push(`package.json repository.url must be ${url}`);
    const gh = spawnSync("gh", ["api", `repos/${owner}/${pkg.name}`, "--jq", ".private"], { encoding: "utf8" });
    if (gh.error) problems.push("--release needs the GitHub CLI (gh) to confirm the repository is public; install gh");
    else if (gh.status !== 0) problems.push(`gh could not read ${owner}/${pkg.name}: ${gh.stderr.trim()}`);
    else if (gh.stdout.trim() !== "false")
      problems.push(`${owner}/${pkg.name} is not public; only a public repository publishes`);
  }
}
for (const name of HOST) {
  if (pkg.dependencies?.[name]) problems.push(`${name} belongs in peerDependencies, not dependencies`);
  const listed = pkg.devDependencies?.[name] || pkg.peerDependencies?.[name];
  if (listed && pkg.peerDependencies?.[name] !== "*") problems.push(`${name} needs peerDependencies "*"`);
}

// npm 11 prints a list with one entry; npm 12 prints an object keyed by the package name.
const report = JSON.parse(execFileSync("npm", ["pack", "--dry-run", "--json"], { encoding: "utf8" }));
const packed = Array.isArray(report) ? report[0] : Object.values(report)[0];
const banned = /(^|\/)(tests?|__tests__|fixtures?|node_modules)\/|\.test\.|(^|\/)\.env|\.(pem|key|p12)$/;
const home = /\/(Users|home)\/[A-Za-z0-9._-]+\//;
for (const { path } of packed.files) {
  if (banned.test(path)) problems.push(`the package would include ${path}`);
  else if (home.test(read(path))) problems.push(`${path} names a home folder`);
}

// Pi loads each resource from the installed package, so each one the manifest names must be in the packed files:
// a file itself, and every file below a folder. A test, a fixture and a dotfile never ship, so they are not counted.
const packedPaths = new Set(packed.files.map((/** @type {{ path: string }} */ file) => file.path));
/** @param {string} path  a path in the checkout, as npm's file list writes it */
const asPacked = (path) => relative(".", path).split(sep).join("/");
for (const { kind, path } of resources) {
  const wanted = statSync(path).isDirectory()
    ? readdirSync(path, { recursive: true, withFileTypes: true })
        .filter((entry) => entry.isFile())
        .map((entry) => asPacked(join(entry.parentPath, entry.name)))
        .filter((file) => !banned.test(file) && !file.split("/").some((part) => part.startsWith(".")))
        .sort()
    : [asPacked(path)];
  const missing = wanted.filter((file) => !packedPaths.has(file));
  if (wanted.length === 0) problems.push(`package.json pi.${kind} names ${path}, which holds no file to publish`);
  else if (missing.length > 0)
    problems.push(
      `package.json pi.${kind} names ${path}, but the package would not include ${missing.join(", ")}; ` +
        `add ${missing.length === 1 ? "it" : "them"} to files`,
    );
}

const lint = spawnSync("node_modules/.bin/publint", ["--strict"], { stdio: "inherit" });
if (lint.error) problems.push(`publint could not run: ${lint.error.message}`);
else if (lint.status !== 0) problems.push("publint found problems (above)");

for (const problem of problems) console.error(`check-package: ${problem}`);
process.exit(problems.length ? 1 : 0);
