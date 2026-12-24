// The repository has one description sentence: repo.json's `description`, and the same sentence in every manifest
// that carries one (package.json, and package-lock.json's copy of it when npm writes one).
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";

const root = join(import.meta.dirname, "..", "..");
const read = (/** @type {string} */ name) => JSON.parse(readFileSync(join(root, name), "utf8"));

test("every manifest's description is repo.json's, word for word", () => {
  const sentence = read("repo.json").description;
  assert.equal(typeof sentence, "string");
  assert.match(sentence, /^[A-Z].*\.$/, "one sentence");
  assert.equal(read("package.json").description, sentence, "package.json");
  const locked = read("package-lock.json").packages?.[""]?.description;
  if (locked !== undefined) assert.equal(locked, sentence, "package-lock.json");
});
