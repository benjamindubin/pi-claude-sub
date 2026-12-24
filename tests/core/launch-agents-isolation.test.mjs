// Shared bridge tests must stay isolated from the host user's ~/Library/LaunchAgents plist even when running inside
// the checkout that the installed launchd job serves. Shared core.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { mkdirSync, readFileSync, realpathSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { delimiter, dirname, join, resolve } from "node:path";
import { test } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";
import { tempDir, tempEnv, untilExit } from "./temp-dir.mjs";

const root = realpathSync(join(dirname(fileURLToPath(import.meta.url)), "..", ".."));
const CONFIG = JSON.parse(readFileSync(join(root, "bridge.json"), "utf8"));
const ENV = CONFIG.envPrefix;
const PACKAGE = CONFIG.package;
const SERVICE_LABEL = `${PACKAGE}.endpoint`;
const tempDirUrl = pathToFileURL(join(root, "tests", "core", "temp-dir.mjs")).href;
const endpointUrl = pathToFileURL(join(root, "extensions", "endpoint.ts")).href;
const indexUrl = pathToFileURL(join(root, "extensions", "index.ts")).href;

/** Minimal XML-safe string escape for plist values. @param {string} value */
const escapeXml = (value) =>
  value.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");

/**
 * Write a valid launchd service plist naming this checkout under `<fakeHome>/Library/LaunchAgents`.
 * @param {string} fakeHome
 * @param {number} port
 * @param {string} stateDir
 */
function writeServicePlist(fakeHome, port, stateDir) {
  const dir = join(fakeHome, "Library", "LaunchAgents");
  mkdirSync(dir, { recursive: true });
  const plistPath = join(dir, `${SERVICE_LABEL}.plist`);
  const args = [
    "/usr/bin/python3",
    join(root, "endpoint", "endpoint.py"),
    "serve",
    "--port",
    String(port),
    "--state-dir",
    stateDir,
    "--service",
  ];
  const xml = [
    '<?xml version="1.0" encoding="UTF-8"?>',
    '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">',
    '<plist version="1.0">',
    "<dict>",
    "  <key>Label</key>",
    `  <string>${escapeXml(SERVICE_LABEL)}</string>`,
    "  <key>ProgramArguments</key>",
    "  <array>",
    ...args.map((arg) => `    <string>${escapeXml(arg)}</string>`),
    "  </array>",
    "</dict>",
    "</plist>",
    "",
  ].join("\n");
  writeFileSync(plistPath, xml, "utf8");
  return plistPath;
}

/**
 * Child environment pointing HOME at `fakeHome` with no inherited LaunchAgents or launchctl overrides,
 * so the shared test helper itself must isolate the child.
 * @param {string} fakeHome
 * @param {string} [extraBin]
 */
function unisolatedEnv(fakeHome, extraBin = "") {
  /** @type {Record<string, string | undefined>} */
  const env = { ...process.env, ...tempEnv(), HOME: fakeHome };
  if (extraBin) env.PATH = `${extraBin}${delimiter}${process.env.PATH ?? ""}`;
  delete env.NODE_TEST_CONTEXT;
  delete env[`${ENV}_LAUNCH_AGENTS_DIR`];
  delete env[`${ENV}_LAUNCHCTL`];
  delete env[`${ENV}_SECURITY`];
  delete env[`${ENV}_SIGN_IN_FILES`];
  delete env.XDG_STATE_HOME;
  // A delegated session marks its children, and a marked child may not replace its stand-in endpoint.
  delete env.PI_DELEGATED_RUN;
  return env;
}

/**
 * Ends a child's process group: SIGTERM first, then SIGKILL for a group that is still running 2 seconds later.
 * @param {import("node:child_process").ChildProcess} child
 */
function endGroup(child) {
  const { pid } = child;
  if (!pid) return;
  /** @param {NodeJS.Signals} signal */
  const send = (signal) => {
    try {
      process.kill(-pid, signal);
    } catch {
      child.kill(signal);
    }
  };
  send("SIGTERM");
  const kill = setTimeout(() => send("SIGKILL"), 2_000);
  child.once("close", () => clearTimeout(kill));
}

/**
 * Spawn Node in its own process group and collect exit code, stdout, and stderr.
 * @param {import("node:test").TestContext} t
 * @param {string[]} args
 * @param {Record<string, string | undefined>} env
 * @param {(text: string, child: import("node:child_process").ChildProcess) => void} [onOutput]
 */
async function runNode(t, args, env, onOutput = undefined) {
  const child = spawn(process.execPath, args, {
    cwd: root,
    env,
    detached: true,
    stdio: ["ignore", "pipe", "pipe"],
  });
  untilExit(t, child);
  let stdout = "";
  let stderr = "";
  child.stdout.setEncoding("utf8");
  child.stderr.setEncoding("utf8");
  child.stdout.on("data", (chunk) => {
    stdout += chunk;
    onOutput?.(stdout + stderr, child);
  });
  child.stderr.on("data", (chunk) => {
    stderr += chunk;
    onOutput?.(stdout + stderr, child);
  });
  const code = await new Promise((resolvePromise) => {
    child.once("close", (status) => resolvePromise(status ?? 1));
  });
  return { code, stdout, stderr };
}

test("importing temp-dir isolates SERVICE_PLIST and readService from HOME/Library/LaunchAgents", async (t) => {
  const fakeHome = tempDir("bridge-launch-iso-home-", t);
  const serviceState = join(fakeHome, "service-state");
  const resultFile = join(fakeHome, "result.json");
  mkdirSync(serviceState, { recursive: true });
  const plistPath = writeServicePlist(fakeHome, 59_999, serviceState);

  const script = [
    'import { writeFileSync } from "node:fs";',
    `await import(${JSON.stringify(tempDirUrl)});`,
    `const ep = await import(${JSON.stringify(endpointUrl)});`,
    `writeFileSync(${JSON.stringify(resultFile)}, JSON.stringify({ plist: ep.SERVICE_PLIST, service: ep.readService(), launchctl: ep.env("LAUNCHCTL"), security: ep.env("SECURITY"), xdgStateHome: process.env.XDG_STATE_HOME ?? null }));`,
  ].join("\n");

  const result = await runNode(t, ["--input-type=module", "-e", script], unisolatedEnv(fakeHome));
  assert.equal(result.code, 0, result.stderr || result.stdout);
  const parsed = JSON.parse(readFileSync(resultFile, "utf8"));
  assert.notEqual(
    resolve(parsed.plist),
    resolve(plistPath),
    `SERVICE_PLIST (${parsed.plist}) must not resolve to HOME/Library/LaunchAgents (${plistPath})`,
  );
  assert.equal(parsed.service, null, `readService() must ignore host plist in HOME: ${JSON.stringify(parsed.service)}`);
  assert.ok(
    typeof parsed.plist === "string" && parsed.plist.startsWith("/dev/null/"),
    `SERVICE_PLIST (${parsed.plist}) must live beneath /dev/null/ so another local user cannot pre-create it`,
  );
  assert.ok(
    typeof parsed.launchctl === "string" && parsed.launchctl.startsWith("/dev/null/"),
    `${ENV}_LAUNCHCTL (${JSON.stringify(parsed.launchctl)}) must live beneath /dev/null/ so another local user cannot pre-create it`,
  );
  assert.ok(
    typeof parsed.security === "string" && parsed.security.startsWith("/dev/null/"),
    `${ENV}_SECURITY (${JSON.stringify(parsed.security)}) must live beneath /dev/null/ so tests never query the host login Keychain`,
  );
  assert.ok(
    typeof parsed.xdgStateHome === "string" && parsed.xdgStateHome.startsWith("/dev/null/"),
    `XDG_STATE_HOME (${JSON.stringify(parsed.xdgStateHome)}) must live beneath /dev/null/ so direct Node test runs never write to HOME/.local/state/pi-subagent-sandbox`,
  );
});

test("importing temp-dir overrides inherited absolute and relative XDG_STATE_HOME so tests never write live sandbox usage", async (t) => {
  const fakeHome = tempDir("bridge-xdg-iso-home-", t);
  const inheritedXdg = join(fakeHome, "live-xdg");
  const liveUsage = join(inheritedXdg, "pi-subagent-sandbox", "usage.d");
  const homeUsage = join(fakeHome, ".local", "state", "pi-subagent-sandbox", "usage.d");
  const stateDir = join(fakeHome, "state");
  const agentDir = join(fakeHome, "agent");
  mkdirSync(liveUsage, { recursive: true });
  mkdirSync(homeUsage, { recursive: true });
  mkdirSync(stateDir, { recursive: true });
  mkdirSync(agentDir, { recursive: true });
  const provider = CONFIG.provider;
  const sentinel = `${JSON.stringify({ schema: "pi-subagent-sandbox.usage.v1", providers: [provider], sentinel: "live" })}\n`;
  const liveFile = join(liveUsage, `${provider}.json`);
  const homeFile = join(homeUsage, `${provider}.json`);
  writeFileSync(liveFile, sentinel, "utf8");
  writeFileSync(homeFile, sentinel, "utf8");

  const reading = {
    provider,
    status: "available",
    observedAt: Date.now(),
    pools: [{ pool: provider, label: "Test", models: null, weekly: { usedPercent: 55, resetAt: null } }],
  };

  for (const [label, inherited] of [
    ["unset", undefined],
    ["inherited-absolute", inheritedXdg],
    ["inherited-relative", "relative/xdg-state"],
  ]) {
    const resultFile = join(fakeHome, `result-${label}.json`);
    const script = [
      'import { writeFileSync } from "node:fs";',
      `await import(${JSON.stringify(tempDirUrl)});`,
      `const ext = await import(${JSON.stringify(indexUrl)});`,
      `const written = ext.writeUsageFiles(${JSON.stringify(reading)});`,
      `writeFileSync(${JSON.stringify(resultFile)}, JSON.stringify({ xdgStateHome: process.env.XDG_STATE_HOME ?? null, usageDir: ext.sandboxUsageDir(), written }));`,
    ].join("\n");
    const env = {
      ...unisolatedEnv(fakeHome),
      PI_CODING_AGENT_DIR: agentDir,
      [`${ENV}_STATE_DIR`]: stateDir,
      [`${ENV}_PORT`]: "9",
    };
    if (inherited !== undefined) env.XDG_STATE_HOME = inherited;
    const result = await runNode(t, ["--input-type=module", "-e", script], env);
    assert.equal(result.code, 0, `${label}: ${result.stderr || result.stdout}`);
    const parsed = JSON.parse(readFileSync(resultFile, "utf8"));
    assert.ok(
      typeof parsed.xdgStateHome === "string" && parsed.xdgStateHome.startsWith("/dev/null/"),
      `${label}: XDG_STATE_HOME (${JSON.stringify(parsed.xdgStateHome)}) must live beneath /dev/null/`,
    );
    assert.equal(parsed.usageDir, null, `${label}: sandboxUsageDir() must be null`);
    assert.deepEqual(parsed.written, [], `${label}: writeUsageFiles() must write nothing`);
    assert.equal(readFileSync(liveFile, "utf8"), sentinel, `${label}: inherited live sentinel was modified`);
    assert.equal(readFileSync(homeFile, "utf8"), sentinel, `${label}: HOME fallback sentinel was modified`);
  }
});

test("reload-work.test.mjs reaches its own stand-in server when HOME holds a launchd plist for this checkout", async (t) => {
  const fakeHome = tempDir("bridge-launch-iso-run-", t);
  const serviceState = join(fakeHome, "service-state");
  const fakeBin = join(fakeHome, "bin");
  mkdirSync(serviceState, { recursive: true });
  mkdirSync(fakeBin, { recursive: true });
  // Stand-in launchctl reporting the fake job as loaded, so this check does not depend on host launchd state.
  writeFileSync(join(fakeBin, "launchctl"), "#!/bin/sh\necho 'state = running'\nexit 0\n", { mode: 0o755 });

  /** @type {string[]} */
  const trapHits = [];
  const trapServer = createServer((req, res) => {
    trapHits.push(`${req.method} ${req.url}`);
    res.writeHead(503, { "content-type": "application/json" });
    res.end(JSON.stringify({ error: "trap launchd service hit by test" }));
  });
  await new Promise((resolvePromise) => trapServer.listen(0, "127.0.0.1", () => resolvePromise(undefined)));
  t.after(() => new Promise((resolvePromise) => trapServer.close(() => resolvePromise(undefined))));
  const addr = trapServer.address();
  const trapPort = typeof addr === "object" && addr ? addr.port : 0;

  writeServicePlist(fakeHome, trapPort, serviceState);

  let abortedEarly = false;
  const result = await runNode(
    t,
    ["--test", join(root, "tests", "core", "reload-work.test.mjs")],
    unisolatedEnv(fakeHome, fakeBin),
    (combined, child) => {
      if (!abortedEarly && combined.includes("the model request is streaming")) {
        abortedEarly = true;
        endGroup(child);
      }
    },
  );
  assert.deepEqual(
    trapHits,
    [],
    `test contacted fake launchd service on port ${trapPort}: ${JSON.stringify(trapHits)}`,
  );
  assert.equal(
    abortedEarly,
    false,
    `reload-work.test.mjs failed to reach its stand-in server:\n${result.stdout}\n${result.stderr}`,
  );
  assert.equal(result.code, 0, `${result.stdout}\n${result.stderr}`);
});

/**
 * Spawn Node in its own process group with a bounded watch so a hang bug fails instead of blocking the suite.
 * @param {import("node:test").TestContext} t
 * @param {string[]} args
 * @param {Record<string, string | undefined>} env
 * @param {number} timeoutMs
 */
async function runBoundedNode(t, args, env, timeoutMs) {
  const child = spawn(process.execPath, args, {
    cwd: root,
    env,
    detached: true,
    stdio: ["ignore", "pipe", "pipe"],
  });
  untilExit(t, child);
  let stdout = "";
  let stderr = "";
  child.stdout.setEncoding("utf8");
  child.stderr.setEncoding("utf8");
  child.stdout.on("data", (chunk) => {
    stdout += chunk;
  });
  child.stderr.on("data", (chunk) => {
    stderr += chunk;
  });
  let hung = false;
  const watch = setTimeout(() => {
    hung = true;
    endGroup(child);
  }, timeoutMs);
  const code = await new Promise((resolvePromise) => {
    child.once("close", (status) => {
      clearTimeout(watch);
      resolvePromise(status ?? 1);
    });
  });
  return { code, stdout, stderr, hung };
}

test("the watch ends a child that ignores SIGTERM", async (t) => {
  const script = 'process.on("SIGTERM", () => console.log("ignored SIGTERM")); setInterval(() => {}, 1000);';
  const result = await runBoundedNode(
    t,
    ["--input-type=module", "-e", script],
    unisolatedEnv(tempDir("bridge-watch-", t)),
    3_000,
  );
  assert.equal(result.hung, true);
  assert.match(result.stdout, /ignored SIGTERM/);
});

test("desktopSignInNeeded handles an unspawnable ENOTDIR SECURITY path without failing endpoint startup", {
  skip: process.platform !== "darwin",
}, async (t) => {
  const fakeHome = tempDir("bridge-security-enotdir-", t);
  mkdirSync(join(fakeHome, "Library", "Keychains"), { recursive: true });
  writeFileSync(join(fakeHome, "Library", "Keychains", "login.keychain-db"), "", "utf8");
  const env = {
    ...unisolatedEnv(fakeHome),
    [`${ENV}_SIGN_IN_FILES`]: "",
    [`${ENV}_SECURITY`]: "/dev/null/bridge-test-no-security",
  };
  const result = await runBoundedNode(
    t,
    [
      "--test",
      "--test-name-pattern",
      "keeps its endpoint|after a cancel",
      join(root, "tests", "core", "conversation-endpoint.test.mjs"),
    ],
    env,
    10_000,
  );
  assert.equal(result.hung, false, `conversation-endpoint.test.mjs hung:\n${result.stdout}\n${result.stderr}`);
  assert.equal(result.code, 0, `${result.stdout}\n${result.stderr}`);
});

test("conversation-endpoint.test.mjs exits instead of hanging when endpoint startup fails on a locked login Keychain", {
  skip: process.platform !== "darwin",
}, async (t) => {
  const fakeHome = tempDir("bridge-conv-hang-", t);
  mkdirSync(join(fakeHome, "Library", "Keychains"), { recursive: true });
  writeFileSync(join(fakeHome, "Library", "Keychains", "login.keychain-db"), "", "utf8");
  const lockedSecurity = join(fakeHome, "locked-security");
  writeFileSync(
    lockedSecurity,
    '#!/bin/sh\necho "security: SecKeychainCopySettings: User interaction is not allowed." >&2\nexit 36\n',
    { mode: 0o755 },
  );
  const env = {
    ...unisolatedEnv(fakeHome),
    [`${ENV}_SIGN_IN_FILES`]: "",
    [`${ENV}_SECURITY`]: lockedSecurity,
  };
  const result = await runBoundedNode(
    t,
    [
      "--test",
      "--test-name-pattern",
      "keeps its endpoint|after a cancel",
      join(root, "tests", "core", "conversation-endpoint.test.mjs"),
    ],
    env,
    10_000,
  );
  assert.equal(
    result.hung,
    false,
    `conversation-endpoint.test.mjs hung after startup failure instead of exiting:\n${result.stdout}\n${result.stderr}`,
  );
  assert.notEqual(
    result.code,
    0,
    `expected locked-Keychain startup failure, got exit 0:\n${result.stdout}\n${result.stderr}`,
  );
  assert.match(result.stdout + result.stderr, /served by a new endpoint/i);
});
