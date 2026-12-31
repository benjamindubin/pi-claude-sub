#!/usr/bin/env node
// The Claude Agent SDK worker for the Claude connector.
//
// One worker drives one native Claude Code session through the Agent SDK's `query` with
// streaming input, so later Pi user turns reach the same native process and the same
// conversation, not a replay. The endpoint (claude_connector.py) starts it as
//
//     node claude_sdk_worker.mjs
//
// with the environment the native should have. The worker passes that environment to the native
// whole and reads no credential itself.
//
// Tools. Before the first user message, the worker also waits until Claude Code reports the bridge's MCP server
// connected and listing every allowed tool. A native that started without them would write tool calls as text,
// so the worker stops with an error of class `tools` instead, and no model request is made.
//
// Billing safety. Before it sends the first user message, the worker reads the SDK's
// initialization result and continues only when the account is the user's subscription sign-in:
// no API key source, a subscription type, the first-party API and no token source. Anything else
// is an error of class `billing`, and the worker exits without sending a message, so no model
// request is made. PI_BRIDGE_ACCOUNT_CHECK=0 turns the check off for the endpoint's test fixture.
//
// Local protocol: one JSON object per line.
//
//   stdin  {"type":"start","options":{...}}       the first line; see ALLOWED_OPTIONS
//          {"type":"user","text":T[,"uuid":U][,"priority":P]}   text string or typed text/image blocks
//          {"type":"probe","what":"models"|"usage"}   report the model list or the plan's usage from
//                                          the native's own sign-in, then exit; no message is sent,
//                                          so no model request is made
//          {"type":"interrupt"}                    ask the native to stop its running turn
//          {"type":"close"}                        end the session and exit (EOF does too)
//   stdout every message the SDK yields, unchanged (system, assistant, stream_event, user,
//          result, ...), and worker events {"type":"worker","event":E,...}:
//            ready       {worker_pid, sdk_version, executable}
//            account     {subscription, api_provider, api_key_source, token_source, models}
//            native      {pid, pgid, executable}     the native process the SDK started (it
//                                          can come before ready)
//            stderr      {text}            each chunk of the native's standard error, as it arrives; the
//                                          endpoint keeps the end of it, scrubbed, for the receipt
//            native-exit {pid, code, signal}   sent once the native's standard error has ended
//            tools       {waited_ms, servers}   the bridge's tool server is connected with every tool; only
//                                          now does the first user message go to the native
//            models      {models}          the probe's answer: the init's model list
//            usage       {subscription_type, rate_limits_available, rate_limits}   the probe's answer
//            error       {class, reason}   class: startup, input, auth, billing, tools, probe, native-exit or
//                                          sdk; reason: the whole error text; the endpoint removes
//                                          credentials, then shortens it
//            closed      {reason}          the last line before the worker exits, after native-exit
//
// The SDK is given `pathToClaudeCodeExecutable` and nothing else may stand in for it: the
// worker refuses to start without an absolute, executable, regular file outside the SDK's
// own packages, so the SDK's bundled native binary can never be a fallback. The worker also
// refuses options that would widen the connector's isolation: built-in tools, untracked or
// delegated persisted sessions, setting sources, a permission mode other than dontAsk, a loose
// MCP config.
//
// Lifecycle. The native runs in its own process group, which the worker ends (SIGTERM, then
// SIGKILL) on close, on input EOF, on SIGTERM, SIGINT and SIGHUP, and on every failure, so
// nothing the native started outlives the worker. The worker's exit status is 0 after a close,
// a probe or an input EOF, 143 after a signal and 1 or 2 after a failure.
import { spawn } from "node:child_process";
import { accessSync, constants, readFileSync, realpathSync, statSync } from "node:fs";
import { isAbsolute } from "node:path";
import { createInterface } from "node:readline";
import { fileURLToPath } from "node:url";

/**
 * @typedef {import("@anthropic-ai/claude-agent-sdk").Query} Query
 * @typedef {import("@anthropic-ai/claude-agent-sdk").Options} Options
 * @typedef {import("@anthropic-ai/claude-agent-sdk").SDKUserMessage} SDKUserMessage
 * @typedef {import("@anthropic-ai/claude-agent-sdk").SpawnOptions} SpawnOptions
 * @typedef {import("@anthropic-ai/claude-agent-sdk").SpawnedProcess} SpawnedProcess
 * @typedef {import("@anthropic-ai/claude-agent-sdk").AccountInfo} AccountInfo
 * @typedef {import("@anthropic-ai/claude-agent-sdk").ModelInfo} ModelInfo
 * @typedef {typeof import("@anthropic-ai/claude-agent-sdk").query} QueryFunction
 * @typedef {import("node:child_process").ChildProcessWithoutNullStreams} Child
 * @typedef {Record<string, unknown>} Json
 */

// The worker cannot know every credential shape (the endpoint's one scrubber, provider_core.scrub_text, does), so it
// removes none and changes nothing: it sends its error text whole, and the endpoint scrubs first and shortens after.
// The native's standard error goes to the endpoint whole too, chunk by chunk ("stderr" events). The worker keeps only
// the last STDERR_TAIL_CHARS of it, to tell an auth error from others, and never sends that.
const STDERR_TAIL_CHARS = 16384;
const NATIVE_EXIT_WAIT_MS = 2000;
// The options the endpoint may set. Everything else is refused, so a change to what the
// native is allowed to do is a change to this file, with its test.
const ALLOWED_OPTIONS = new Set([
  "pathToClaudeCodeExecutable",
  "model",
  "effort",
  "thinking",
  "systemPrompt",
  "tools",
  "allowedTools",
  "mcpServers",
  "strictMcpConfig",
  "permissionMode",
  "persistSession",
  "sessionId",
  "resume",
  "resumeSessionAt",
  "settingSources",
  "cwd",
  "includePartialMessages",
  "extraArgs",
]);
const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
// The flags the connector adds beyond the SDK's own, both off switches.
const ALLOWED_EXTRA_ARGS = new Set(["no-chrome", "disable-slash-commands"]);
const AUTH_PATTERN =
  /authenticat|unauthori[sz]ed|\b401\b|invalid (x-)?api[ -]?key|invalid .{0,20}token|oauth token|not logged in|\/login|credential/i;
const SDK_PACKAGES = "/node_modules/@anthropic-ai/claude-agent-sdk";
const PRIORITIES = ["now", "next", "later"];
// How long the first message waits for Claude Code to connect the bridge's tool server and list every tool the
// endpoint asked for, and how often it looks. Claude Code can report its init before that server is ready, or give
// up on it; a native that starts without its tools can only write tool calls as text.
const TOOLS_WAIT_MS = Number(process.env.PI_BRIDGE_TOOLS_WAIT_MS || 60_000);
const projectFd = process.env.PI_BRIDGE_CLAUDE_PROJECT_FD;
export const TOOLS_POLL_MS = 25;

/** @type {QueryFunction | null} */
let query = null;
/** @type {Query | null} */
let handle = null;
/** @type {Child | null} */
let native = null;
/** @type {Promise<void> | null} resolves when the native has exited */
let nativeExit = null;
/** @type {Promise<unknown> | null} resolves once the native-exit event has been sent */
let nativeExitSent = null;
let finishing = false;
// User messages wait here until the account and tool checks pass; then they go to the inbox in order.
let accountChecked = false;
/** @type {Json} the start line's options, for the tool check */
let startOptions = {};
/** @type {SDKUserMessage[]} */
const held = [];
/** The end of the native's standard error, kept only to tell an auth error from others (errorClass); never sent. */
const stderrTail = { text: "" };

/** The SDK's prompt: an async queue of user messages that ends when the session closes. */
class Inbox {
  constructor() {
    /** @type {SDKUserMessage[]} */
    this.items = [];
    /** @type {((result: IteratorResult<SDKUserMessage>) => void)[]} */
    this.waiters = [];
    this.closed = false;
  }

  /** @param {SDKUserMessage} message */
  push(message) {
    if (this.closed) return;
    const waiter = this.waiters.shift();
    if (waiter) waiter({ value: message, done: false });
    else this.items.push(message);
  }

  close() {
    this.closed = true;
    for (const waiter of this.waiters.splice(0)) waiter({ value: undefined, done: true });
  }

  /** @returns {AsyncIterator<SDKUserMessage>} */
  [Symbol.asyncIterator]() {
    return {
      next: () => {
        const item = this.items.shift();
        if (item) return Promise.resolve({ value: item, done: false });
        if (this.closed) return Promise.resolve({ value: undefined, done: true });
        return new Promise((resolve) => this.waiters.push(resolve));
      },
      return: () => {
        this.close();
        return Promise.resolve({ value: undefined, done: true });
      },
    };
  }
}

const inbox = new Inbox();

/** @param {unknown} object */
function emit(object) {
  try {
    process.stdout.write(`${JSON.stringify(object)}\n`);
  } catch {
    // The endpoint is gone; the input EOF or the broken pipe ends the worker.
  }
}

/**
 * @param {string} event
 * @param {Json} [fields]
 */
function worker(event, fields = {}) {
  emit({ type: "worker", event, ...fields });
}

/** @param {unknown} error */
function messageOf(error) {
  return error instanceof Error ? error.message : String(error);
}

/**
 * @param {string} errorClass
 * @param {unknown} reason
 * @param {number} code
 */
function fail(errorClass, reason, code) {
  worker("error", { class: errorClass, reason: String(reason ?? "") });
  void finish(code, errorClass);
}

/** The version of the Agent SDK that Node finds for this file, or null. */
export function sdkVersion() {
  try {
    const url = new URL("./package.json", import.meta.resolve("@anthropic-ai/claude-agent-sdk"));
    return /** @type {{version?: string}} */ (JSON.parse(readFileSync(url, "utf8"))).version ?? null;
  } catch {
    return null;
  }
}

/**
 * The refusal reason for a start line's options, or null.
 * @param {unknown} value
 * @param {NodeJS.ProcessEnv} [env]
 * @returns {string | null}
 */
export function refusal(value, env = process.env) {
  if (value === null || typeof value !== "object" || Array.isArray(value)) {
    return "the start line has no options";
  }
  const options = /** @type {Json} */ (value);
  for (const key of Object.keys(options)) {
    if (!ALLOWED_OPTIONS.has(key)) return `option ${key} is not one this worker takes`;
  }
  const exe = options.pathToClaudeCodeExecutable;
  if (typeof exe !== "string" || !isAbsolute(exe)) {
    return "pathToClaudeCodeExecutable must be the absolute path of the checked executable";
  }
  let real;
  try {
    real = realpathSync(exe);
    if (!statSync(real).isFile()) return "the native executable is not a file";
    accessSync(real, constants.X_OK);
  } catch {
    return "the native executable is missing or not executable";
  }
  if (exe.includes(SDK_PACKAGES) || real.includes(SDK_PACKAGES)) {
    return "the SDK's own bundled executable is never used";
  }
  if (!Array.isArray(options.tools) || options.tools.length !== 0) return "built-in tools must stay off";
  if (options.permissionMode !== "dontAsk") return "permissionMode must be dontAsk";
  if (typeof options.persistSession !== "boolean") return "persistSession must be true or false";
  const hasSessionId = options.sessionId !== undefined;
  const hasResume = options.resume !== undefined;
  const hasResumeAt = options.resumeSessionAt !== undefined;
  if (options.persistSession) {
    if (env.PI_DELEGATED_RUN === "1") return "persistSession must be false in a delegated run";
    if (!hasSessionId && !hasResume) return "persistSession true requires sessionId or resume";
    if (hasSessionId && hasResume) return "sessionId and resume cannot both be set";
    if (hasSessionId && (typeof options.sessionId !== "string" || !UUID_PATTERN.test(options.sessionId))) {
      return "sessionId must be a UUID";
    }
    if (hasResume && (typeof options.resume !== "string" || !UUID_PATTERN.test(options.resume))) {
      return "resume must be a UUID";
    }
    if (hasResumeAt && !hasResume) return "resumeSessionAt requires resume";
    if (hasResumeAt && (typeof options.resumeSessionAt !== "string" || !UUID_PATTERN.test(options.resumeSessionAt))) {
      return "resumeSessionAt must be a UUID";
    }
  } else if (hasSessionId || hasResume || hasResumeAt) {
    return "sessionId, resume and resumeSessionAt require persistSession true";
  }
  if (!Array.isArray(options.settingSources) || options.settingSources.length !== 0) {
    return "settingSources must stay empty";
  }
  if (options.strictMcpConfig !== true) return "strictMcpConfig must be true";
  // The only other way to change what the native may do is its extra arguments, its MCP
  // servers and the tools it is told to allow. Extra arguments must be on the allowed list; MCP
  // servers must be stdio servers and allowed tools must be MCP tools. These check the shape of
  // what the connector sends, not the exact server and tool names.
  for (const [name, flag] of Object.entries(/** @type {Json} */ (options.extraArgs ?? {}))) {
    if (!ALLOWED_EXTRA_ARGS.has(name) || flag !== null) return `extra argument ${name} is not allowed`;
  }
  for (const [name, server] of Object.entries(/** @type {Json} */ (options.mcpServers ?? {}))) {
    const entry = /** @type {Json | null} */ (server);
    if (entry?.type !== "stdio" || typeof entry.command !== "string") {
      return `MCP server ${name} must be a stdio server`;
    }
  }
  const allowed = options.allowedTools ?? [];
  if (!Array.isArray(allowed)) return "allowedTools must be a list";
  for (const tool of allowed) {
    if (typeof tool !== "string" || !tool.startsWith("mcp__")) return `allowed tool ${tool} is not an MCP tool`;
  }
  if (typeof options.cwd !== "string" || !isAbsolute(options.cwd)) return "cwd must be an absolute path";
  return null;
}

/** @param {NodeJS.Signals} signal */
function killNativeGroup(signal) {
  if (!native || native.pid === undefined) return false;
  try {
    process.kill(-native.pid, signal);
    return true;
  } catch {
    try {
      return native.kill(signal);
    } catch {
      return false;
    }
  }
}

/**
 * One of the child's listener methods, in the shape the SDK's process interface declares.
 * @param {"on" | "once" | "off"} method
 * @returns {SpawnedProcess["on"]}
 */
function listen(method) {
  return /** @type {SpawnedProcess["on"]} */ (
    (/** @type {string} */ event, /** @type {(...args: any[]) => void} */ listener) => {
      const child =
        /** @type {Record<string, (event: string, listener: (...args: any[]) => void) => unknown> | null} */ (
          /** @type {unknown} */ (native)
        );
      child?.[method]?.(event, listener);
    }
  );
}

/**
 * Keep the end of the native's standard error, only to tell an auth error from others.
 * @param {Buffer} chunk
 */
export function noteNativeStderr(chunk) {
  stderrTail.text = (stderrTail.text + chunk.toString("utf8")).slice(-STDERR_TAIL_CHARS);
}

/**
 * The native-exit event's fields.
 * @param {number | undefined} pid
 * @param {number | null} code
 * @param {string | null} signal
 */
export function nativeExitFields(pid, code, signal) {
  return { pid, code, signal };
}

/** How long the native-exit event waits for the native's standard error to end once the native has exited. */
const STDERR_END_WAIT_MS = 2000;

/**
 * Forward each chunk of the native's standard error (`forward`), and send its exit once that stream has ended, so a
 * line it printed as it died reaches the endpoint first. Node can report the exit before the last data; `close` comes after the streams end. A stream held open
 * by a descendant cannot hold the event back for more than STDERR_END_WAIT_MS.
 * @param {import("node:child_process").ChildProcess} child
 * @param {(fields: Json) => void} send
 * @param {(text: string) => void} [forward]
 */
export function watchNativeExit(child, send, forward = (/** @type {string} */ _text) => {}) {
  child.stderr?.on("data", (/** @type {Buffer} */ chunk) => {
    noteNativeStderr(chunk);
    forward(chunk.toString("utf8"));
  });
  let sent = false;
  /** @type {[number | null, string | null] | null} */
  let exited = null;
  const finish = () => {
    if (sent || !exited) return;
    sent = true;
    send(nativeExitFields(child.pid, exited[0], exited[1]));
  };
  child.once("exit", (code, signal) => {
    exited = [code, signal];
    setTimeout(finish, STDERR_END_WAIT_MS).unref?.();
  });
  child.once("close", (code, signal) => {
    exited = exited ?? [code, signal];
    finish();
  });
}

/**
 * The SDK's way to start the native: our own spawn, so the pid and the group are known.
 * @param {SpawnOptions} spawnOptions
 * @returns {SpawnedProcess}
 */
function spawnNative(spawnOptions) {
  // The first three descriptors are pipes even when there is a fourth for the project lock.
  const child = /** @type {Child} */ (
    spawn(spawnOptions.command, spawnOptions.args, {
      cwd: spawnOptions.cwd,
      env: spawnOptions.env ?? {},
      stdio: ["pipe", "pipe", "pipe", ...(projectFd === undefined ? [] : [Number(projectFd)])],
      detached: true,
    })
  );
  native = child;
  nativeExit = new Promise((resolve) => child.once("exit", () => resolve()));
  /** @type {() => void} */
  let reported = () => {};
  nativeExitSent = new Promise((resolve) => {
    reported = () => resolve(undefined);
  });
  child.on("error", () => {});
  watchNativeExit(
    child,
    (fields) => {
      worker("native-exit", fields);
      reported();
    },
    (text) => worker("stderr", { text }),
  );
  worker("native", { pid: child.pid, pgid: child.pid, executable: spawnOptions.command });
  spawnOptions.signal?.addEventListener("abort", () => killNativeGroup("SIGKILL"), { once: true });
  return {
    stdin: child.stdin,
    stdout: child.stdout,
    get killed() {
      return child.killed;
    },
    get exitCode() {
      return child.exitCode;
    },
    get signalCode() {
      return child.signalCode;
    },
    kill: (signal) => killNativeGroup(signal),
    on: listen("on"),
    once: listen("once"),
    off: listen("off"),
  };
}

/**
 * @param {number} code
 * @param {string} [reason]
 */
async function finish(code, reason) {
  if (finishing) return;
  finishing = true;
  inbox.close();
  try {
    handle?.close();
  } catch {
    // The native is ended below either way.
  }
  if (native && native.exitCode === null && native.signalCode === null) {
    killNativeGroup("SIGTERM");
    await Promise.race([nativeExit, new Promise((resolve) => setTimeout(resolve, NATIVE_EXIT_WAIT_MS))]);
  }
  // Whatever the native started in its group goes too.
  killNativeGroup("SIGKILL");
  // The native-exit event, with the error the native printed as it died, goes before "closed": the worker exits right
  // after "closed", and the event waits for the native's standard error to end (watchNativeExit), which a native that
  // has already exited may not have reached yet.
  if (nativeExitSent) {
    await Promise.race([nativeExitSent, new Promise((resolve) => setTimeout(resolve, STDERR_END_WAIT_MS + 500))]);
  }
  worker("closed", { reason: reason ?? "closed" });
  process.stdout.write("", () => process.exit(code));
  setTimeout(() => process.exit(code), 1000).unref();
}

/** @param {unknown} options */
function start(options) {
  const reason = refusal(options);
  if (reason || !query) {
    fail("startup", reason ?? "the Agent SDK is not loaded", 2);
    return;
  }
  const checked = /** @type {Options & {pathToClaudeCodeExecutable: string}} */ (options);
  const env = { ...process.env };
  delete env.PI_BRIDGE_CLAUDE_PROJECT_FD;
  handle = query({
    prompt: inbox,
    options: {
      ...checked,
      // This process's environment, which the endpoint built for the native.
      env,
      spawnClaudeCodeProcess: spawnNative,
    },
  });
  startOptions = /** @type {Json} */ (options);
  worker("ready", {
    worker_pid: process.pid,
    sdk_version: sdkVersion(),
    executable: checked.pathToClaudeCodeExecutable,
  });
  void pump(handle);
  void checkSession(handle);
}

/**
 * The reason the account is not the user's subscription sign-in, or null.
 * @param {AccountInfo | null | undefined} account
 * @returns {string | null}
 */
export function billingRefusal(account) {
  if (!account || typeof account !== "object") return "Claude Code reported no account";
  if (account.apiKeySource && account.apiKeySource !== "none")
    return `Claude Code would use an API key (${account.apiKeySource}), not the subscription sign-in`;
  // A signed-out Claude Code reports the token source "none"; that is no token, not someone else's.
  const tokenSource = account.tokenSource === "none" ? null : account.tokenSource;
  if (tokenSource) return `Claude Code would use a token from ${tokenSource}, not its own sign-in`;
  if (account.tokenSource === "none" && !account.apiKeySource && !account.subscriptionType)
    return "Claude Code is not signed in: run `claude` in a terminal and use /login, then send again";
  if (account.apiProvider !== "firstParty")
    return `Claude Code would use the ${account.apiProvider ?? "unknown"} API, not the Claude subscription`;
  if (!account.subscriptionType) return "Claude Code reports no Claude subscription for this sign-in";
  return null;
}

/**
 * The init's model list, as the endpoint reads it.
 * @param {ModelInfo[] | undefined} models
 */
export function modelRows(models) {
  return (models ?? [])
    .filter((model) => model && typeof model.value === "string")
    .map((model) => ({
      value: model.value,
      resolvedModel: typeof model.resolvedModel === "string" ? model.resolvedModel : null,
      displayName: typeof model.displayName === "string" ? model.displayName : null,
      supportedEffortLevels: Array.isArray(model.supportedEffortLevels) ? model.supportedEffortLevels : null,
      supportsAdaptiveThinking: model.supportsAdaptiveThinking ?? null,
    }));
}

/**
 * Wait for the init, report the account, and stop (class billing) unless it is the subscription.
 * @param {Query} query
 * @returns {Promise<boolean>} whether the account passed
 */
async function readAccount(query) {
  let init;
  try {
    init = await query.initializationResult();
  } catch (error) {
    if (!finishing) fail("auth", `Claude Code did not report its account: ${messageOf(error)}`, 1);
    return false;
  }
  const account = init?.account ?? {};
  worker("account", {
    subscription: account.subscriptionType ?? null,
    api_provider: account.apiProvider ?? null,
    api_key_source: account.apiKeySource ?? null,
    token_source: account.tokenSource ?? null,
    models: modelRows(init?.models),
  });
  if (process.env.PI_BRIDGE_ACCOUNT_CHECK === "0") return true;
  const refused = billingRefusal(account);
  if (refused) {
    fail("billing", `${refused}. The bridge sent no message.`, 2);
    return false;
  }
  return true;
}

/**
 * The tools each configured MCP server must list: the allowed tools named `mcp__<server>__<tool>`.
 * @param {Json} options
 * @returns {Map<string, Set<string>>}
 */
export function expectedTools(options) {
  /** @type {Map<string, Set<string>>} */
  const wanted = new Map();
  for (const server of Object.keys(/** @type {Json} */ (options.mcpServers ?? {}))) wanted.set(server, new Set());
  const allowed = Array.isArray(options.allowedTools) ? options.allowedTools : [];
  for (const tool of allowed) {
    if (typeof tool !== "string") continue;
    for (const [server, names] of wanted) {
      const prefix = `mcp__${server}__`;
      if (tool.startsWith(prefix)) names.add(tool.slice(prefix.length));
    }
  }
  return wanted;
}

/**
 * Why the servers are not ready yet, or null when every configured server is connected and lists every
 * expected tool. `failed` is true when waiting longer cannot help.
 * @param {Map<string, Set<string>>} wanted
 * @param {{name: string, status: string, error?: string, tools?: {name: string}[]}[]} statuses
 * @returns {{reason: string, failed: boolean} | null}
 */
export function toolsMissing(wanted, statuses) {
  for (const [server, names] of wanted) {
    const found = statuses.find((row) => row.name === server);
    if (!found) return { reason: `server ${server} is not listed`, failed: false };
    if (found.status === "failed" || found.status === "disabled" || found.status === "needs-auth") {
      return { reason: `server ${server} is ${found.status}${found.error ? `: ${found.error}` : ""}`, failed: true };
    }
    if (found.status !== "connected") return { reason: `server ${server} is ${found.status}`, failed: false };
    const listed = new Set((found.tools ?? []).map((tool) => tool.name));
    const missing = [...names].filter((name) => !listed.has(name));
    if (missing.length) return { reason: `server ${server} lists no ${missing.slice(0, 5).join(", ")}`, failed: false };
  }
  return null;
}

/**
 * Wait until Claude Code has connected every MCP server the endpoint configured, each listing every allowed tool.
 * Otherwise stop (class tools) before any message is sent: no model request is made.
 * @param {Query} query
 * @returns {Promise<boolean>} whether the tools are ready
 */
async function waitForTools(query) {
  const wanted = expectedTools(startOptions);
  if (wanted.size === 0) return true;
  const started = Date.now();
  let missing = /** @type {{reason: string, failed: boolean} | null} */ ({ reason: "not checked", failed: false });
  while (!finishing) {
    try {
      const statuses = /** @type {{name: string, status: string, error?: string, tools?: {name: string}[]}[]} */ (
        await query.mcpServerStatus()
      );
      missing = toolsMissing(wanted, statuses);
      if (!missing) {
        worker("tools", {
          waited_ms: Date.now() - started,
          servers: statuses.map((row) => ({ name: row.name, status: row.status, tools: row.tools?.length ?? 0 })),
        });
        return true;
      }
    } catch (error) {
      missing = { reason: `Claude Code did not report its tool servers: ${messageOf(error)}`, failed: false };
    }
    if (missing.failed || Date.now() - started >= TOOLS_WAIT_MS) break;
    await new Promise((resolve) => setTimeout(resolve, TOOLS_POLL_MS));
  }
  if (!finishing) {
    const waited = Math.round((Date.now() - started) / 1000);
    fail(
      "tools",
      `Claude Code started without Pi's tools (${missing?.reason}, after ${waited} s). The bridge sent no message.`,
      1,
    );
  }
  return false;
}

/**
 * The account check, then the tool check; only then do held user messages go to the native.
 * @param {Query} query
 */
async function checkSession(query) {
  if (!(await readAccount(query))) return;
  if (!(await waitForTools(query))) return;
  accountChecked = true;
  for (const message of held.splice(0)) inbox.push(message);
}

/**
 * Report the model list or the plan's usage, then exit. No user message is sent.
 * @param {Query} query
 * @param {unknown} what
 */
async function probe(query, what) {
  if (!(await readAccount(query))) return;
  try {
    if (what === "models") {
      const init = await query.initializationResult();
      worker("models", { models: modelRows(init?.models) });
    } else if (what === "usage") {
      const usage = await query.usage_EXPERIMENTAL_MAY_CHANGE_DO_NOT_RELY_ON_THIS_API_YET({ skipBehaviors: true });
      worker("usage", {
        subscription_type: usage.subscription_type ?? null,
        rate_limits_available: usage.rate_limits_available === true,
        rate_limits: usage.rate_limits ?? null,
      });
    } else {
      fail("input", `an unknown probe ${String(what)}`, 2);
      return;
    }
  } catch (error) {
    if (!finishing) fail("probe", messageOf(error), 1);
    return;
  }
  void finish(0, "probe");
}

/** @param {Query} query */
async function pump(query) {
  try {
    for await (const message of query) emit(message);
    if (!finishing) {
      const exit = native ? `native exit ${native.exitCode ?? native.signalCode}` : "no native";
      fail(classify(exit), `the SDK's message stream ended (${exit})`, 1);
    }
  } catch (error) {
    if (finishing) return;
    const text = messageOf(error);
    fail(classify(text), text, 1);
  }
}

/** @param {string} text */
function classify(text) {
  return AUTH_PATTERN.test(`${text} ${stderrTail.text}`) ? "auth" : "sdk";
}

/**
 * The SDK message for a user line, or null when its content is not valid.
 * @param {Json} line
 * @returns {SDKUserMessage | null}
 */
export function userMessage(line) {
  const content = line.text;
  const valid =
    typeof content === "string"
      ? content !== ""
      : Array.isArray(content) &&
        content.length > 0 &&
        content.every((block) => {
          if (!block || typeof block !== "object") return false;
          const typed = /** @type {Json} */ (block);
          const source = /** @type {Json | undefined} */ (typed.source);
          return (
            (typed.type === "text" && typeof typed.text === "string") ||
            (typed.type === "image" &&
              source?.type === "base64" &&
              typeof source.data === "string" &&
              source.data.length > 0)
          );
        });
  if (!valid) return null;
  /** @type {SDKUserMessage} */
  const message = /** @type {SDKUserMessage} */ ({
    type: "user",
    message: { role: "user", content },
    parent_tool_use_id: null,
  });
  if (typeof line.uuid === "string") message.uuid = /** @type {SDKUserMessage["uuid"]} */ (line.uuid);
  if (typeof line.priority === "string" && PRIORITIES.includes(line.priority)) {
    message.priority = /** @type {SDKUserMessage["priority"]} */ (line.priority);
  }
  return message;
}

/** @param {string} raw */
async function handleLine(raw) {
  /** @type {unknown} */
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return;
  }
  if (parsed === null || typeof parsed !== "object") return;
  const line = /** @type {Json} */ (parsed);
  if (line.type === "start") {
    if (handle) {
      fail("input", "a second start line", 2);
      return;
    }
    start(line.options);
    return;
  }
  if (!handle) {
    fail("input", `a ${String(line.type)} line before start`, 2);
    return;
  }
  if (line.type === "user") {
    const message = userMessage(line);
    if (message && accountChecked) inbox.push(message);
    else if (message) held.push(message);
    else fail("input", "a user line without text or valid image content", 2);
  } else if (line.type === "probe") {
    void probe(handle, line.what);
  } else if (line.type === "interrupt") {
    try {
      await handle.interrupt();
    } catch {
      // The turn had already ended.
    }
  } else if (line.type === "close") {
    void finish(0, "close");
  }
}

async function main() {
  try {
    ({ query } = await import("@anthropic-ai/claude-agent-sdk"));
  } catch (error) {
    fail("startup", `the Agent SDK is not installed (script/setup installs it): ${messageOf(error)}`, 2);
    return;
  }
  const lines = createInterface({ input: process.stdin, crlfDelay: Number.POSITIVE_INFINITY });
  lines.on("line", (raw) => void handleLine(raw));
  // The endpoint closing our input is its way of saying it has gone or is done.
  lines.on("close", () => void finish(0, "input closed"));
}

/** @returns {boolean} */
function isMainModule() {
  if (!process.argv[1]) return false;
  try {
    return realpathSync(process.argv[1]) === realpathSync(fileURLToPath(import.meta.url));
  } catch {
    return false;
  }
}

// Imported by a test: only the pure functions above are used.
if (isMainModule()) {
  for (const signal of /** @type {NodeJS.Signals[]} */ (["SIGTERM", "SIGINT", "SIGHUP"])) {
    process.on(signal, () => void finish(143, signal));
  }
  process.on("uncaughtException", (error) => fail(classify(error.message), error.message, 1));
  process.on("unhandledRejection", (error) => {
    const text = messageOf(error);
    fail(classify(text), text, 1);
  });
  process.stdout.on("error", () => void finish(1, "stdout closed"));
  await main();
}
