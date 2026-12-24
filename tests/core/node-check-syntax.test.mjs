// script/node-check.cjs must load on the oldest Node its header names (Node 6, ES2015), because it is what tells a
// person on an old Node which Node setup needs. No installed parser takes a language version, so this test scans the
// file for syntax newer than ES2015 that is easy to write by accident or that the formatter adds. Shared core.
//
// The scan drops comments and the text of strings and template literals, keeps the code inside `${...}`, and then
// fails on each of these in the code that is left:
//   a comma before `)`: a trailing comma in a call or a parameter list (ES2017)
//   the word `async` or `await` (ES2017; this covers `for await` too), `**` (ES2016, and `**=`), `?.` and `??`
//   (ES2020, and `??=`), `...` after `{` with only spaces between (object spread, ES2018), `catch {` without a binding
//   (ES2019), a digit, `_` and a digit, as in the numeric separator `1_000` (ES2021), `#` before a name (ES2022),
//   and the word `import` or `require(`, which the header rules out.
// It does not parse the file, so it does not catch other syntax newer than ES2015 (a class field, a regular expression
// flag such as `s`, the assignments `||=` and `&&=`), and it does not catch a method or global an old Node lacks, such
// as String.prototype.padStart. It can also fail on valid ES2015 code that holds one of these characters in a row, such
// as `a ?.5 : b` or the name `x1_2`: write such code another way.
// A regular expression literal is not recognized; keep the file free of them so the scan reads it correctly.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const root = join(dirname(fileURLToPath(import.meta.url)), "..", "..");

/** The code of a JavaScript source with comments removed and each string and template literal's text emptied. */
function codeOnly(/** @type {string} */ source) {
  let out = "";
  /** @type {number[]} each open template literal's brace depth at its `${` */
  const templates = [];
  let depth = 0;
  let i = 0;
  /** Skips a template literal's text from i, up to its end or the next `${`. */
  const templateText = () => {
    while (i < source.length) {
      if (source[i] === "\\") i += 2;
      else if (source[i] === "`") {
        i++;
        out += '""';
        return;
      } else if (source[i] === "$" && source[i + 1] === "{") {
        i += 2;
        templates.push(depth);
        depth++;
        out += "(";
        return;
      } else i++;
    }
  };
  while (i < source.length) {
    const c = source[i];
    if (c === "/" && source[i + 1] === "/") {
      while (i < source.length && source[i] !== "\n") i++;
    } else if (c === "/" && source[i + 1] === "*") {
      const end = source.indexOf("*/", i + 2);
      i = end < 0 ? source.length : end + 2;
    } else if (c === '"' || c === "'") {
      i++;
      while (i < source.length && source[i] !== c) i += source[i] === "\\" ? 2 : 1;
      i++;
      out += '""';
    } else if (c === "`") {
      i++;
      templateText();
    } else if (c === "}" && templates.length && templates[templates.length - 1] === depth - 1) {
      templates.pop();
      depth--;
      i++;
      out += ")";
      templateText();
    } else {
      if (c === "{") depth++;
      if (c === "}") depth--;
      out += c;
      i++;
    }
  }
  return out;
}

const NEWER = [
  [/,\s*\)/, "a trailing comma in a call or a parameter list"],
  [/\basync\b|\bawait\b/, "async or await"],
  [/\*\*/, "**"],
  [/\?\./, "?."],
  [/\?\?/, "??"],
  [/\{\s*\.\.\./, "object spread"],
  [/\bcatch\s*\{/, "catch without a binding"],
  [/\d_\d/, "a numeric separator"],
  [/#[A-Za-z_$]/, "a #name"],
  [/\bimport\b|\brequire\s*\(/, "import or require"],
];

test("script/node-check.cjs holds no syntax newer than ES2015 that the scan knows", () => {
  const code = codeOnly(readFileSync(join(root, "script", "node-check.cjs"), "utf8"));
  for (const [pattern, name] of NEWER) assert.doesNotMatch(code, /** @type {RegExp} */ (pattern), String(name));
});

test("the scan finds each syntax it knows, in code but not in comments, strings or template text", () => {
  const samples = [
    "f(a,\n)",
    "function f(a, ) {}",
    "async function f() {}",
    "x ** 2",
    "a?.b",
    "a ?? b",
    "({ ...a })",
    "try {} catch { }",
    "1_000",
    "class A { #x }",
    'require("fs")',
    // A template literal holding code: `${f(a, )}`, written in two parts so it stays a plain string here.
    "`$" + "{f(a, )}`",
  ];
  for (const sample of samples) {
    const code = codeOnly(sample);
    assert.ok(
      NEWER.some(([pattern]) => /** @type {RegExp} */ (pattern).test(code)),
      `${sample} was not found`,
    );
  }
  const quiet = codeOnly(
    '// f(a, )\n/* a ?? b */\nconst s = "f(a, ) ?? async";\nconst t = `x ** $' + "{y} ?.`;\nf([1, 2,], {a: 1,});",
  );
  for (const [pattern, name] of NEWER) assert.doesNotMatch(quiet, /** @type {RegExp} */ (pattern), String(name));
});
