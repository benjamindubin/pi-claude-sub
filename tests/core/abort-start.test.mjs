// Escape while the endpoint starts: a request whose abort signal fires before the call, or during a slow start, ends
// at once in Pi's aborted form and sends nothing to the endpoint. A start in progress goes on in the background, and
// the next request works. Driven through the provider adapter (streamSimple), as Pi drives it. The stand-in for
// Python stays alive as a starting endpoint does; the stand-in endpoint listens only when the test lets it. Shared
// core.
import assert from "node:assert/strict";
import { existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { createServer as createNetServer } from "node:net";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { tempDir } from "./temp-dir.mjs";

const root = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const CONFIG = JSON.parse(readFileSync(join(root, "bridge.json"), "utf8"));
const ENV = CONFIG.envPrefix;
const INSTANCE = "a".repeat(32);

/** A free port. */
const port = await new Promise((resolve) => {
  const probe = createNetServer();
  probe.listen(0, "127.0.0.1", () => {
    const address = probe.address();
    probe.close(() => resolve(typeof address === "object" && address ? address.port : 0));
  });
});

const home = tempDir("bridge-abort-start-");
const startRequested = join(home, "start-requested");
const python = join(home, "python");
writeFileSync(python, `#!/bin/sh\n[ "$2" = serve ] && touch "${startRequested}" && sleep 3\nexit 3\n`, { mode: 0o755 });
process.env[`${ENV}_PORT`] = String(port);
process.env[`${ENV}_STATE_DIR`] = join(home, "state");
process.env[`${ENV}_PYTHON`] = python;
process.env.PI_CODING_AGENT_DIR = join(home, "agent");
mkdirSync(process.env.PI_CODING_AGENT_DIR, { recursive: true });

const ext = await import("../../extensions/index.ts");
const mine = ext.endpointIdentity();

/** Each /v1/messages request the stand-in endpoint received. */
const served = /** @type {string[]} */ ([]);
/** @type {import("node:http").Server | null} */
let server = null;

function handle(/** @type {any} */ request, /** @type {any} */ response) {
  let text = "";
  request.on("data", (/** @type {string} */ chunk) => {
    text += chunk;
  });
  request.on("end", () => {
    const path = new URL(request.url ?? "/", "http://127.0.0.1").pathname;
    response.setHeader("content-type", "application/json");
    if (path === "/status") {
      response.end(
        JSON.stringify({
          package: CONFIG.package,
          protocol: 2,
          version: "test",
          ...mine,
          pid: 100,
          instance: INSTANCE,
        }),
      );
      return;
    }
    if (path !== `/_pi/instance/${INSTANCE}/v1/messages`) {
      response.end(JSON.stringify({ instance: INSTANCE, holders: [], recorded: true }));
      return;
    }
    const body = text ? JSON.parse(text) : {};
    served.push(JSON.stringify(body.messages));
    response.writeHead(200, { "content-type": "text/event-stream" });
    const send = (/** @type {string} */ name, /** @type {any} */ data) =>
      response.write(`event: ${name}\ndata: ${JSON.stringify(data)}\n\n`);
    send("message_start", {
      type: "message_start",
      message: { id: "m1", type: "message", role: "assistant", model: body.model, content: [], usage: {} },
    });
    send("content_block_start", { type: "content_block_start", index: 0, content_block: { type: "text", text: "" } });
    send("content_block_delta", { type: "content_block_delta", index: 0, delta: { type: "text_delta", text: "hi" } });
    send("content_block_stop", { type: "content_block_stop", index: 0 });
    send("message_delta", { type: "message_delta", delta: { stop_reason: "end_turn" }, usage: { output_tokens: 1 } });
    send("message_stop", { type: "message_stop" });
    response.end();
  });
}

/** The stand-in endpoint starts answering on the port. */
async function listen() {
  server = createServer(handle);
  const current = server;
  await new Promise((resolve) => current.listen(port, "127.0.0.1", () => resolve(undefined)));
}

/** @type {any} */
let provider = null;
ext.default(
  /** @type {any} */ ({
    on: () => {},
    registerProvider: (/** @type {string} */ _id, /** @type {any} */ config) => {
      provider = config;
    },
    registerCommand: () => {},
    events: { on: () => {}, emit: () => {} },
  }),
);

const model = {
  id: "model-a",
  provider: CONFIG.provider,
  api: `${CONFIG.provider}-api`,
  input: ["text"],
  cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
};

/** One request, read to its end. @param {string} text @param {AbortSignal} [signal] */
async function request(text, signal) {
  const events = [];
  const context = { systemPrompt: "", messages: [{ role: "user", content: text, timestamp: Date.now() }] };
  for await (const event of provider.streamSimple(model, context, { signal })) events.push(event);
  return events;
}

/** Waits for `check` to hold, for at most `ms`. @param {() => boolean} check */
async function until(check, ms = 5000) {
  const deadline = Date.now() + ms;
  while (!check() && Date.now() < deadline) await new Promise((r) => setTimeout(r, 20));
  return check();
}

/** Asserts Pi's aborted form: one error event whose reason and stop reason are "aborted". @param {any[]} events */
function assertAborted(events) {
  assert.equal(events.length, 1, JSON.stringify(events));
  assert.equal(events[0].type, "error");
  assert.equal(events[0].reason, "aborted");
  assert.equal(events[0].error.stopReason, "aborted");
}

test.after(() => {
  server?.closeAllConnections?.();
  server?.close();
  rmSync(home, { recursive: true, force: true });
});

test("a signal fired before the call ends the request at once, starts nothing, and sends nothing", async () => {
  const controller = new AbortController();
  controller.abort();
  const started = Date.now();
  assertAborted(await request("ABORTED-BEFORE", controller.signal));
  assert.ok(Date.now() - started < 1000, `took ${Date.now() - started} ms`);
  await new Promise((r) => setTimeout(r, 1000));
  assert.equal(existsSync(startRequested), false, "no endpoint was started");
  assert.deepEqual(served, []);
});

test("a signal fired during a slow start ends the request at once and sends nothing afterwards", async () => {
  const controller = new AbortController();
  const pending = request("ABORTED-DURING", controller.signal);
  assert.ok(await until(() => existsSync(startRequested)), "the start began");
  const fired = Date.now();
  controller.abort();
  assertAborted(await pending);
  assert.ok(Date.now() - fired < 1000, `took ${Date.now() - fired} ms after the abort`);
  // The start finishes in the background; the aborted request is never sent to it.
  await listen();
  await new Promise((r) => setTimeout(r, 500));
  assert.equal(served.filter((messages) => messages.includes("ABORTED")).length, 0);
});

test("the next request after each abort is served", async () => {
  const events = await request("NEXT");
  assert.equal(events.at(-1)?.type, "done", JSON.stringify(events.at(-1)));
  assert.equal(served.length, 1);
  assert.ok(served[0].includes("NEXT"));
});
