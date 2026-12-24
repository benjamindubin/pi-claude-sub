// A conversation in progress keeps the endpoint it started on across an update of the code on disk, but only while
// that endpoint holds the conversation's session. Driven through the provider adapter (streamSimple), as Pi drives
// it: after a cancel, an abort or an error reply ends the session, the conversation's next request gets a new
// endpoint with the new code. The stand-in endpoint answers /status, tracks its sessions, and on a drain exits and
// is replaced by a new endpoint (a new pid, the extension's own code) once the extension starts one. Shared core.
import assert from "node:assert/strict";
import { chmodSync, existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { createServer as createNetServer } from "node:net";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { tempDir } from "./temp-dir.mjs";

const root = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const CONFIG = JSON.parse(readFileSync(join(root, "bridge.json"), "utf8"));
const ENV = CONFIG.envPrefix;

/** A free port. */
const port = await new Promise((resolve) => {
  const probe = createNetServer();
  probe.listen(0, "127.0.0.1", () => {
    const address = probe.address();
    probe.close(() => resolve(typeof address === "object" && address ? address.port : 0));
  });
});

const home = tempDir("bridge-conversation-");
const startRequested = join(home, "start-requested");
// The extension starts "its own endpoint" through this stand-in for Python: it asks the test for a new endpoint and
// stays alive meanwhile, as a starting endpoint does.
const python = join(home, "python");
writeFileSync(python, `#!/bin/sh\n[ "$2" = serve ] && touch "${startRequested}" && sleep 3\nexit 3\n`, { mode: 0o755 });
process.env[`${ENV}_PORT`] = String(port);
process.env[`${ENV}_STATE_DIR`] = join(home, "state");
process.env[`${ENV}_PYTHON`] = python;
process.env.PI_CODING_AGENT_DIR = join(home, "agent");
mkdirSync(process.env.PI_CODING_AGENT_DIR, { recursive: true });

const ext = await import("../../extensions/index.ts");
const mine = ext.endpointIdentity();

/** The running stand-in: its pid, the code it started from, the conversations it holds a session for, whether it is
 * draining, and the conversations whose session waits for a held tool call's result. */
const endpoint = { pid: 100, code: mine.code, sessions: new Set(), draining: false, held: new Set() };
const instance = () => endpoint.pid.toString(16).padStart(32, "0");
/** Each /v1/messages request: the pid that served it. Each drain asked. */
const served = /** @type {number[]} */ ([]);
const drains = /** @type {number[]} */ ([]);
/** @type {import("node:http").Server | null} */
let server = null;
/** @type {Set<ReturnType<typeof setInterval>>} */
const replaceTimers = new Set();
let closed = false;

function handle(/** @type {any} */ request, /** @type {any} */ response) {
  let text = "";
  request.on("data", (/** @type {string} */ chunk) => {
    text += chunk;
  });
  request.on("end", () => {
    let path = new URL(request.url ?? "/", "http://127.0.0.1").pathname;
    response.setHeader("content-type", "application/json");
    if (path === "/status") {
      response.end(
        JSON.stringify({
          package: CONFIG.package,
          protocol: 2,
          version: "test",
          ...mine,
          pid: endpoint.pid,
          instance: instance(),
          code: endpoint.code,
          draining: endpoint.draining,
          sessions: [...endpoint.sessions].map((conversation) => ({
            conversation,
            state: endpoint.held.has(conversation) ? "held" : "running",
          })),
        }),
      );
      return;
    }
    const prefix = `/_pi/instance/${instance()}`;
    if (!path.startsWith(`${prefix}/`)) {
      response.writeHead(409);
      response.end(JSON.stringify({ ignored: true }));
      return;
    }
    path = path.slice(prefix.length);
    if (path === "/v1/drain") {
      drains.push(endpoint.pid);
      response.end(JSON.stringify({ draining: true, protocol: 2, sessions: 0, instance: instance() }), () => replace());
      return;
    }
    const body = text ? JSON.parse(text) : {};
    if (path === "/v1/hold") {
      // The hold a Pi sends at session start.
      response.end(JSON.stringify({ holders: [], recorded: true, instance: instance() }));
      return;
    }
    if (path === "/v1/conversation/cancel") {
      endpoint.sessions.delete(body.conversation);
      response.end(JSON.stringify({ instance: instance() }));
      return;
    }
    const conversation = request.headers["x-pi-conversation"];
    served.push(endpoint.pid);
    if (conversation) endpoint.sessions.add(conversation);
    const prompt = JSON.stringify(body.messages);
    response.writeHead(200, { "content-type": "text/event-stream" });
    const send = (/** @type {string} */ name, /** @type {any} */ data) =>
      response.write(`event: ${name}\ndata: ${JSON.stringify(data)}\n\n`);
    send("message_start", {
      type: "message_start",
      message: { id: "m1", type: "message", role: "assistant", model: body.model, content: [], usage: {} },
    });
    if (prompt.includes("HOLD")) {
      // Held until Pi goes away; the endpoint then ends the session.
      response.on("close", () => endpoint.sessions.delete(conversation));
      return;
    }
    if (prompt.includes("SSEERROR")) {
      // An error reply ends the native session at the endpoint.
      endpoint.sessions.delete(conversation);
      send("error", { type: "error", error: { type: "api_error", message: "The CLI failed." } });
      response.end();
      return;
    }
    send("content_block_start", { type: "content_block_start", index: 0, content_block: { type: "text", text: "" } });
    send("content_block_delta", { type: "content_block_delta", index: 0, delta: { type: "text_delta", text: "hi" } });
    send("content_block_stop", { type: "content_block_stop", index: 0 });
    send("message_delta", { type: "message_delta", delta: { stop_reason: "end_turn" }, usage: { output_tokens: 1 } });
    send("message_stop", { type: "message_stop" });
    response.end();
  });
}

async function listen() {
  server = createServer(handle);
  const current = server;
  await new Promise((resolve) => current.listen(port, "127.0.0.1", () => resolve(undefined)));
}

/** The drained endpoint exits; once the extension starts its own, a new endpoint with the extension's code answers. */
function replace() {
  const old = server;
  old?.close();
  old?.closeAllConnections?.();
  if (closed) return;
  const timer = setInterval(() => {
    if (closed) {
      clearInterval(timer);
      replaceTimers.delete(timer);
      return;
    }
    if (!existsSync(startRequested)) return;
    clearInterval(timer);
    replaceTimers.delete(timer);
    rmSync(startRequested, { force: true });
    endpoint.pid += 1;
    endpoint.code = mine.code;
    endpoint.sessions = new Set();
    endpoint.draining = false;
    endpoint.held = new Set();
    void listen();
  }, 20);
  replaceTimers.add(timer);
}

await listen();

/** @type {any} */
let provider = null;
/** @type {Record<string, Function>} */
const handlers = {};
ext.default(
  /** @type {any} */ ({
    on: (/** @type {string} */ name, /** @type {Function} */ handler) => {
      handlers[name] = handler;
    },
    registerProvider: (/** @type {string} */ _id, /** @type {any} */ config) => {
      provider = config;
    },
    registerCommand: () => {},
    events: { on: () => {}, emit: () => {} },
  }),
);
const ctx = { sessionManager: { getSessionId: () => "conversation-1" }, model: { provider: "other" }, ui: {} };
await handlers.session_start({}, ctx);

const model = {
  id: "model-a",
  provider: CONFIG.provider,
  api: `${CONFIG.provider}-api`,
  input: ["text"],
  cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
};
const context = (/** @type {string} */ text) => ({
  systemPrompt: "",
  messages: [{ role: "user", content: text, timestamp: Date.now() }],
});

/** One request of the conversation, read to its end. @param {string} text @param {AbortSignal} [signal] */
async function request(text, signal) {
  const events = [];
  for await (const event of provider.streamSimple(model, context(text), { sessionId: "conversation-1", signal }))
    events.push(event);
  return events;
}

/** The code on disk changes: the running endpoint now runs other code than the extension's. */
function update() {
  endpoint.code = "old";
}

test.after(async () => {
  closed = true;
  for (const timer of replaceTimers) clearInterval(timer);
  replaceTimers.clear();
  await handlers.session_shutdown?.({ reason: "quit" });
  server?.closeAllConnections?.();
  server?.close();
});

test("a conversation keeps its endpoint across an update while that endpoint holds its session", async () => {
  await request("first");
  const first = served.at(-1);
  assert.equal(first, 100, "the first request reached the fixture endpoint");
  update();
  await request("a tool result");
  assert.equal(served.at(-1), first, "kept on the endpoint it started on");
  assert.deepEqual(drains, [], "its own endpoint is never asked to drain");
});

test("after a cancel, the conversation's next request gets a new endpoint with the new code", async () => {
  const before = endpoint.pid;
  await handlers.session_compact({}, ctx); // sends the cancel
  const deadline = Date.now() + 5000;
  while (endpoint.sessions.size && Date.now() < deadline) await new Promise((r) => setTimeout(r, 20));
  await request("after the cancel");
  assert.equal(drains.at(-1), before, "the old endpoint was asked to drain");
  assert.equal(served.at(-1), before + 1, "served by a new endpoint");
  assert.equal(endpoint.code, mine.code);
});

test("after an abort, the conversation's next request gets a new endpoint with the new code", async () => {
  await request("on the new endpoint");
  const before = endpoint.pid;
  update();
  await request("a tool result");
  assert.equal(served.at(-1), before, "kept while its session lives");
  const controller = new AbortController();
  const held = request("HOLD", controller.signal);
  const deadline = Date.now() + 5000;
  while (!endpoint.sessions.size && Date.now() < deadline) await new Promise((r) => setTimeout(r, 20));
  controller.abort();
  await held;
  await request("after the abort");
  assert.equal(drains.at(-1), before, "the old endpoint was asked to drain");
  assert.equal(served.at(-1), before + 1, "served by a new endpoint, not the old code");
});

test("after an error reply, the conversation's next request gets a new endpoint with the new code", async () => {
  await request("on the new endpoint");
  const before = endpoint.pid;
  update();
  const failed = await request("SSEERROR");
  assert.equal(failed.at(-1)?.type, "error");
  assert.equal(served.at(-1), before);
  await request("after the error");
  assert.equal(drains.at(-1), before, "the old endpoint was asked to drain");
  assert.equal(served.at(-1), before + 1, "served by a new endpoint, not the old code");
});

test("a conversation's held tool call reaches its draining endpoint while another process holds the start lock", async () => {
  // Setup holds endpoint.lock while it waits for a running endpoint's open turns, and a held tool call's result is
  // one of them. The lock holds back new starts only, so the result reaches the endpoint, for a Pi that may own the
  // endpoint and for one whose state folder is not writable.
  await request("on the new endpoint");
  const pid = endpoint.pid;
  const state = join(home, "state");
  const lock = join(state, "endpoint.lock");
  // A live holder: this test process, named as takeLock names one.
  const start = Math.round(Date.now() / 1000 - process.uptime());
  writeFileSync(lock, JSON.stringify({ pid: process.pid, start, at: Date.now(), token: "held-by-setup" }));
  endpoint.draining = true;
  endpoint.held.add("conversation-1");
  try {
    for (const writable of [true, false]) {
      if (!writable) chmodSync(state, 0o500);
      try {
        const began = Date.now();
        const events = await request("a tool result");
        assert.notEqual(events.at(-1)?.type, "error", JSON.stringify(events.at(-1)));
        assert.equal(served.at(-1), pid, "the result reached the endpoint the conversation is on");
        assert.ok(Date.now() - began < 5000, `took ${Date.now() - began} ms`);
      } finally {
        chmodSync(state, 0o700);
      }
    }
    assert.ok(existsSync(lock), "the start lock was left to its holder");
    assert.deepEqual(
      drains.filter((each) => each === pid),
      [],
      "the endpoint was not asked to drain again",
    );
  } finally {
    rmSync(lock, { force: true });
    endpoint.draining = false;
    endpoint.held.clear();
  }
});
