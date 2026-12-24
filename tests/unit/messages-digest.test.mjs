// Changing messages.json must move both the Python endpoint code_digest and the Node extension codeDigest.
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { copyFileSync, cpSync, existsSync, lstatSync, readFileSync, symlinkSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { tempDir } from "../core/temp-dir.mjs";

const root = join(import.meta.dirname, "..", "..");
const { codeDigest } = await import("../../extensions/endpoint.ts");

/**
 * Copy the package files hashed into the code identity so one file can be edited safely.
 * @param {string} [sourceRoot]
 */
function copyCodeTree(sourceRoot = root) {
  const copy = tempDir("bridge-messages-digest-");
  for (const name of ["bridge.json", "package.json", "package-lock.json", "messages.json"]) {
    if (existsSync(join(sourceRoot, name))) copyFileSync(join(sourceRoot, name), join(copy, name));
  }
  cpSync(join(sourceRoot, "endpoint"), join(copy, "endpoint"), {
    recursive: true,
    filter: (path) => !path.includes("__pycache__"),
  });
  return copy;
}

/**
 * Compute Python's provider_core.code_digest on a package folder.
 * @param {string} folder
 * @returns {string}
 */
function pythonCodeDigest(folder) {
  const script = [
    "import sys",
    "sys.path.insert(0, sys.argv[1])",
    "import provider_core",
    "from pathlib import Path",
    "print(provider_core.code_digest(Path(sys.argv[2])))",
  ].join("; ");
  return execFileSync("python3", ["-B", "-c", script, join(root, "endpoint", "core"), folder], {
    encoding: "utf8",
  }).trim();
}

test("changing messages.json moves both Python code_digest and Node codeDigest", () => {
  const copy = copyCodeTree();
  const beforeNode = codeDigest(copy);
  const beforePy = pythonCodeDigest(copy);
  assert.equal(beforeNode, beforePy, "Node and Python digests must match before editing messages.json");

  const messagesPath = join(copy, "messages.json");
  const bytes = readFileSync(messagesPath);
  bytes[bytes.length - 1] = bytes[bytes.length - 1] === 10 ? 32 : 10;
  writeFileSync(messagesPath, bytes);

  const afterNode = codeDigest(copy);
  const afterPy = pythonCodeDigest(copy);
  assert.notEqual(afterNode, beforeNode, "Node codeDigest() must change when messages.json changes");
  assert.notEqual(afterPy, beforePy, "Python code_digest() must change when messages.json changes");
  assert.equal(afterNode, afterPy, "Node and Python digests must match after editing messages.json");
});

test("copying a source tree with a symlinked messages.json leaves the original file unchanged", () => {
  const originDir = tempDir("bridge-messages-origin-");
  const originMessages = join(originDir, "messages.json");
  const originalBytes = readFileSync(join(root, "messages.json"));
  writeFileSync(originMessages, originalBytes);

  const sourceTree = tempDir("bridge-messages-source-");
  for (const name of ["bridge.json", "package.json", "package-lock.json"]) {
    if (existsSync(join(root, name))) copyFileSync(join(root, name), join(sourceTree, name));
  }
  cpSync(join(root, "endpoint"), join(sourceTree, "endpoint"), {
    recursive: true,
    filter: (path) => !path.includes("__pycache__"),
  });
  symlinkSync(originMessages, join(sourceTree, "messages.json"));

  const copy = copyCodeTree(sourceTree);
  const copiedMessages = join(copy, "messages.json");
  assert.equal(lstatSync(copiedMessages).isSymbolicLink(), false, "copied messages.json must be a regular file");

  const beforeNode = codeDigest(copy);
  const beforePy = pythonCodeDigest(copy);
  const bytes = readFileSync(copiedMessages);
  bytes[bytes.length - 1] = bytes[bytes.length - 1] === 10 ? 32 : 10;
  writeFileSync(copiedMessages, bytes);

  assert.deepEqual(readFileSync(originMessages), originalBytes, "original symlink target must stay unchanged");
  assert.notEqual(codeDigest(copy), beforeNode, "Node codeDigest() must change on copied messages.json");
  assert.notEqual(pythonCodeDigest(copy), beforePy, "Python code_digest() must change on copied messages.json");
});
