// The Claude worker's checks: billing, start options, the model list, the tool check and user messages.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { closeSync, mkdirSync, openSync, readFileSync, symlinkSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import {
  billingRefusal,
  expectedTools,
  modelRows,
  nativeExitFields,
  noteNativeStderr,
  refusal,
  TOOLS_POLL_MS,
  toolsMissing,
  userMessage,
  watchNativeExit,
} from "../../endpoint/claude_sdk_worker.mjs";
import { tempDir, tempEnv } from "../core/temp-dir.mjs";

test("only the subscription sign-in passes the billing check", () => {
  assert.equal(billingRefusal({ subscriptionType: "Max", apiProvider: "firstParty" }), null);
  assert.match(String(billingRefusal({ apiKeySource: "ANTHROPIC_API_KEY", apiProvider: "firstParty" })), /API key/);
  assert.match(
    String(billingRefusal({ tokenSource: "env", subscriptionType: "Max", apiProvider: "firstParty" })),
    /token/,
  );
  assert.match(String(billingRefusal({ subscriptionType: "Max", apiProvider: "bedrock" })), /bedrock/);
  assert.match(String(billingRefusal({ apiProvider: "firstParty" })), /no Claude subscription/);
  assert.match(String(billingRefusal(null)), /no account/);
  // Signed out: Claude Code reports the token source "none" and no subscription.
  const out = String(billingRefusal({ tokenSource: "none", apiProvider: "firstParty" }));
  assert.match(out, /not signed in/);
  assert.match(out, /\/login/);
  assert.doesNotMatch(out, /token from none/);
});

test("start options that would widen the native's isolation are refused", () => {
  const base = {
    pathToClaudeCodeExecutable: process.execPath,
    tools: [],
    permissionMode: "dontAsk",
    persistSession: false,
    settingSources: [],
    strictMcpConfig: true,
    cwd: "/",
  };
  assert.equal(refusal(base), null);
  assert.match(String(refusal({ ...base, tools: ["Bash"] })), /built-in tools/);
  assert.match(String(refusal({ ...base, permissionMode: "bypassPermissions" })), /dontAsk/);
  assert.match(String(refusal({ ...base, settingSources: ["user"] })), /settingSources/);
  assert.match(String(refusal({ ...base, persistSession: true })), /persistSession/);
  const { persistSession: _kept, ...unset } = base;
  assert.match(String(refusal(unset)), /persistSession/);
  assert.match(String(refusal({ ...base, allowedTools: ["Bash"] })), /not an MCP tool/);
  assert.match(String(refusal({ ...base, extraArgs: { "dangerously-skip-permissions": null } })), /not allowed/);
  assert.match(String(refusal({ ...base, pathToClaudeCodeExecutable: "relative" })), /absolute path/);
  assert.match(String(refusal({ ...base, surprise: 1 })), /not one this worker takes/);
});

test("persistSession true is allowed only for explicit UUID sessions and never in a delegated run", () => {
  const sessionId = "11111111-2222-4333-8444-555555555555";
  const resumeAt = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee";
  const base = {
    pathToClaudeCodeExecutable: process.execPath,
    tools: [],
    permissionMode: "dontAsk",
    persistSession: true,
    settingSources: [],
    strictMcpConfig: true,
    cwd: "/",
  };
  assert.equal(refusal({ ...base, sessionId }, {}), null);
  assert.equal(refusal({ ...base, resume: sessionId }, {}), null);
  assert.equal(refusal({ ...base, resume: sessionId, resumeSessionAt: resumeAt }, {}), null);
  assert.match(String(refusal(base, {})), /persistSession/);
  assert.match(String(refusal({ ...base, sessionId, resume: sessionId }, {})), /sessionId.*resume|resume.*sessionId/);
  assert.match(String(refusal({ ...base, sessionId, resumeSessionAt: resumeAt }, {})), /resumeSessionAt/);
  assert.match(String(refusal({ ...base, sessionId: "not-a-uuid" }, {})), /sessionId/);
  assert.match(String(refusal({ ...base, resume: "not-a-uuid" }, {})), /resume/);
  assert.match(String(refusal({ ...base, resume: sessionId, resumeSessionAt: "bad" }, {})), /resumeSessionAt/);
  assert.match(String(refusal({ ...base, persistSession: false, sessionId }, {})), /persistSession/);
  assert.match(String(refusal({ ...base, persistSession: false, resume: sessionId }, {})), /persistSession/);
  assert.match(String(refusal({ ...base, sessionId }, { PI_DELEGATED_RUN: "1" })), /delegated/);
});

test("the init's model list keeps each row's value, resolved id and effort levels", () => {
  const rows = modelRows(
    /** @type {any} */ ([
      { value: "opus", resolvedModel: "claude-opus-5-5", displayName: "Opus", supportedEffortLevels: ["low", "max"] },
      { value: 7 },
      { value: "sonnet", displayName: "Sonnet" },
    ]),
  );
  assert.deepEqual(
    rows.map((r) => [r.value, r.resolvedModel, r.supportedEffortLevels]),
    [
      ["opus", "claude-opus-5-5", ["low", "max"]],
      ["sonnet", null, null],
    ],
  );
});

test("the tool check expects every allowed tool on its own server", () => {
  const wanted = expectedTools({ mcpServers: { pi: {} }, allowedTools: ["mcp__pi__read", "mcp__pi__bash"] });
  assert.deepEqual([...(wanted.get("pi") ?? [])].sort(), ["bash", "read"]);
  assert.equal(expectedTools({}).size, 0);
});

test("the first message waits until the tool server is connected and lists every tool", () => {
  const wanted = expectedTools({ mcpServers: { pi: {} }, allowedTools: ["mcp__pi__read", "mcp__pi__bash"] });
  const tools = [{ name: "read" }, { name: "bash" }];
  assert.equal(toolsMissing(wanted, [{ name: "pi", status: "connected", tools }]), null);
  assert.deepEqual(toolsMissing(wanted, [{ name: "pi", status: "pending" }]), {
    reason: "server pi is pending",
    failed: false,
  });
  assert.deepEqual(toolsMissing(wanted, [{ name: "pi", status: "connected", tools: [{ name: "read" }] }]), {
    reason: "server pi lists no bash",
    failed: false,
  });
  assert.equal(toolsMissing(wanted, [{ name: "pi", status: "failed", error: "spawn" }])?.failed, true);
  assert.equal(toolsMissing(wanted, [])?.reason, "server pi is not listed");
});

test("a user line needs text or valid image blocks, and keeps its uuid and priority", () => {
  assert.equal(userMessage({ text: "" }), null);
  assert.equal(userMessage({ text: [{ type: "image", source: { type: "base64", data: "" } }] }), null);
  const message = userMessage({ text: "hi", uuid: "u-1", priority: "next" });
  assert.equal(message?.message.content, "hi");
  assert.equal(message?.uuid, "u-1");
  assert.equal(message?.priority, "next");
  assert.equal(userMessage({ text: "hi", priority: "soon" })?.priority, undefined);
});

test("a user line forwards >12 KiB base64 image blocks to the SDK message unchanged", () => {
  const onePixel = Buffer.from(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==",
    "base64",
  );
  const largePng = Buffer.concat([onePixel, Buffer.alloc(16_000)]).toString("base64");
  const blocks = [
    { type: "text", text: "Read the code in this image.\n" },
    { type: "image", source: { type: "base64", media_type: "image/png", data: largePng } },
  ];
  const message = userMessage({ text: blocks });
  assert.deepEqual(message?.message.content, blocks);
});

test("the worker checks for the bridge's tools often, so the first message waits little after they are ready", () => {
  // Each check of the tool servers that comes back too early waits a whole interval before the next. At 250 ms the
  // first message waited about 256 ms after start on every run; at 25 ms, about 56 ms.
  assert.ok(TOOLS_POLL_MS <= 50, `polls every ${TOOLS_POLL_MS} ms`);
});

test("the native's exit event carries only the exit; its standard error went to the endpoint chunk by chunk", () => {
  noteNativeStderr(Buffer.from(`${"x\n".repeat(20000)}MCP server pi: connection timed out after 33s\n`));
  assert.deepEqual(nativeExitFields(42, 1, null), { pid: 42, code: 1, signal: null });
});

// The worker removes no credential, because it cannot know every shape the endpoint's scrubber knows. It sends its error
// text whole and unchanged, so the endpoint can match each secret before it shortens anything.
test("a long error reaches the endpoint whole, so a secret that holds spaces is never cut or changed", async () => {
  const worker = join(dirname(fileURLToPath(import.meta.url)), "../../endpoint/claude_sdk_worker.mjs");
  const secret = "alpha  beta gamma";
  // The first size puts the secret across 16384 characters. The second is larger than a pipe's buffer.
  for (const before of [16384 - 24, 300_000]) {
    const type = `${"x ".repeat(before / 2)}${secret} end`;
    const child = spawn(process.execPath, [worker], { env: tempEnv(), stdio: ["pipe", "pipe", "ignore"] });
    let out = "";
    child.stdout.setEncoding("utf8").on("data", (chunk) => {
      out += chunk;
    });
    child.stdin.on("error", () => {});
    child.stdin.write(`${JSON.stringify({ type })}\n`);
    await new Promise((resolve) => child.once("close", resolve));
    const error = out
      .split("\n")
      .filter(Boolean)
      .map((line) => JSON.parse(line))
      .find((event) => event.event === "error");
    assert.equal(error?.reason, `a ${type} line before start`, `${before} characters before the secret`);
  }
});

test("the native's exit event waits for its standard error, so a line printed while dying is forwarded first, every time", async () => {
  for (let run = 0; run < 40; run++) {
    const child = spawn("/bin/sh", ["-c", `echo "fatal: dying ${run}" >&2; exit 3`], {
      stdio: ["ignore", "pipe", "pipe"],
    });
    let forwarded = "";
    const fields = await new Promise((resolve) =>
      watchNativeExit(child, resolve, (text) => {
        forwarded += text;
      }),
    );
    assert.equal(/** @type {any} */ (fields).code, 3);
    assert.match(forwarded, new RegExp(`fatal: dying ${run}`), `run ${run}`);
  }
});

test("the native inherits the project directory descriptor but not its worker environment variable", async () => {
  const worker = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "endpoint", "claude_sdk_worker.mjs");
  const folder = tempDir("worker-project-");
  const native = join(folder, "native");
  writeFileSync(
    native,
    `#!${process.execPath}
const assert = require("node:assert/strict");
const fs = require("node:fs");
assert.equal(fs.fstatSync(3).ino, fs.statSync(process.cwd()).ino);
assert.equal(process.env.PI_BRIDGE_CLAUDE_PROJECT_FD, undefined);
fs.writeFileSync("holder-ready", "fixture");
`,
    { mode: 0o755 },
  );
  const fd = openSync(folder, "r");
  try {
    const child = spawn(process.execPath, [worker], {
      stdio: ["pipe", "ignore", "ignore", fd],
      env: {
        ...tempEnv(),
        PATH: process.env.PATH,
        HOME: folder,
        PI_BRIDGE_ACCOUNT_CHECK: "0",
        PI_BRIDGE_CLAUDE_PROJECT_FD: "3",
      },
    });
    const options = {
      pathToClaudeCodeExecutable: native,
      tools: [],
      permissionMode: "dontAsk",
      persistSession: false,
      settingSources: [],
      strictMcpConfig: true,
      cwd: folder,
    };
    assert.ok(child.stdin);
    child.stdin.write(`${JSON.stringify({ type: "start", options })}\n`);
    await new Promise((resolve) => child.once("exit", resolve));
    assert.equal(readFileSync(join(folder, "holder-ready"), "utf8"), "fixture");
  } finally {
    closeSync(fd);
  }
});

test("the worker forwards the error a native printed as it died, then its exit, before it closes, every time", async () => {
  // The real worker and the Agent SDK, with a native that writes one line to standard error and exits at once: the
  // SDK fails, the worker finishes, and the line must arrive as stderr events before the native-exit event, which must come before "closed".
  const worker = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "endpoint", "claude_sdk_worker.mjs");
  const folder = tempDir("worker-exit-");
  const native = join(folder, "native");
  writeFileSync(native, `#!/bin/sh\necho "fatal: the native died at once" >&2\nexit 3\n`, { mode: 0o755 });
  const options = {
    pathToClaudeCodeExecutable: native,
    tools: [],
    permissionMode: "dontAsk",
    persistSession: false,
    settingSources: [],
    strictMcpConfig: true,
    cwd: folder,
  };
  for (let run = 0; run < 20; run++) {
    const child = spawn(process.execPath, [worker], {
      stdio: ["pipe", "pipe", "ignore"],
      env: { ...tempEnv(), PATH: process.env.PATH, HOME: folder, PI_BRIDGE_ACCOUNT_CHECK: "0" },
    });
    let out = "";
    child.stdout.on("data", (chunk) => {
      out += chunk;
    });
    child.stdin.write(`${JSON.stringify({ type: "start", options })}\n`);
    await new Promise((resolve) => child.once("exit", resolve));
    const events = out
      .split("\n")
      .filter(Boolean)
      .map((line) => JSON.parse(line))
      .filter((event) => event.type === "worker");
    const exit = events.findIndex((event) => event.event === "native-exit");
    const closed = events.findIndex((event) => event.event === "closed");
    assert.ok(exit >= 0, `run ${run}: no native-exit event (${events.map((e) => e.event).join(" ")})`);
    assert.ok(exit < closed, `run ${run}: native-exit after closed`);
    const stderr = events.slice(0, exit).filter((event) => event.event === "stderr");
    assert.match(stderr.map((event) => event.text).join(""), /fatal: the native died at once/, `run ${run}`);
    assert.equal(events[exit].code, 3);
  }
});

test("the worker starts and handles a request when launched through a symlinked directory", async () => {
  const realRoot = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
  const realWorker = join(realRoot, "endpoint", "claude_sdk_worker.mjs");
  const folder = tempDir("worker-symlink-");
  const linkDir = join(folder, "linked-root");
  symlinkSync(realRoot, linkDir);
  const entryTarget = join(folder, "entry-target");
  mkdirSync(entryTarget);
  symlinkSync(realWorker, join(entryTarget, "worker-entry.mjs"));
  const renamedLinkDir = join(folder, "linked-entry");
  symlinkSync(entryTarget, renamedLinkDir);

  for (const entry of [join(linkDir, "endpoint", "claude_sdk_worker.mjs"), join(renamedLinkDir, "worker-entry.mjs")]) {
    const child = spawn(process.execPath, [entry], {
      stdio: ["pipe", "pipe", "ignore"],
      env: { ...tempEnv(), PATH: process.env.PATH, HOME: folder, PI_BRIDGE_ACCOUNT_CHECK: "0" },
    });
    let out = "";
    child.stdout.on("data", (chunk) => {
      out += chunk;
    });
    child.stdin.write(`${JSON.stringify({ type: "ping" })}\n`);
    const code = await new Promise((resolve) => child.once("exit", resolve));
    const events = out
      .split("\n")
      .filter(Boolean)
      .map((line) => JSON.parse(line))
      .filter((event) => event.type === "worker");
    assert.equal(code, 2, `${entry}: expected worker exit 2, got ${code} (output: ${out})`);
    assert.equal(events[0]?.event, "error", `${entry}: expected error event`);
    assert.equal(events[0]?.class, "input", `${entry}: expected input error class`);
    assert.match(events[0]?.reason ?? "", /ping line before start/, `${entry}: expected handled ping`);
    assert.equal(events[1]?.event, "closed", `${entry}: expected closed event`);
  }
});
