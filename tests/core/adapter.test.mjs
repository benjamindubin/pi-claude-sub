// The extension's provider adapter against a stand-in endpoint: which headers each request carries, what an abort
// sends, and how the total consumed reaches Pi. The stand-in answers /status as this package's endpoint, so the
// extension uses it instead of starting the real one.

import assert from "node:assert/strict";
import { getEventListeners } from "node:events";
import { chmodSync, existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { Session } from "node:inspector/promises";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { local } from "../../extensions/local-request.ts";
import { tempDir } from "./temp-dir.mjs";

const root = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const CONFIG = JSON.parse(readFileSync(join(root, "bridge.json"), "utf8"));
const WIRE = CONFIG.envPrefix.toLowerCase();
const INSTANCE = "a".repeat(32);
const PREFIX = `/_pi/instance/${INSTANCE}`;

/** @type {{path: string, headers: Record<string, any>, body: any}[]} */
const seen = [];
/** The identity the stand-in reports: the extension's own, once it is loaded. */
/** @type {Record<string, unknown>} */
let identity = {};
/** How many times the extension asked the stand-in for its status. */
let statusAsked = 0;
/** How long the stand-in waits before it answers a cancel, as a slow or busy endpoint would. */
let cancelDelayMs = 0;
const server = createServer((request, response) => {
  if (request.method === "GET" && request.url === "/status") {
    statusAsked += 1;
    response.setHeader("content-type", "application/json");
    // This package's endpoint, run as this extension's own (its state folder, package folder and core).
    response.end(
      JSON.stringify({ package: CONFIG.package, protocol: 2, version: "test", instance: INSTANCE, ...identity }),
    );
    return;
  }
  let text = "";
  request.on("data", (chunk) => {
    text += chunk;
  });
  request.on("end", () => {
    const body = text ? JSON.parse(text) : null;
    const rawPath = new URL(request.url ?? "/", "http://127.0.0.1").pathname;
    if (!rawPath.startsWith(`${PREFIX}/`)) {
      response.writeHead(409);
      response.end(JSON.stringify({ ignored: true }));
      return;
    }
    const path = rawPath.slice(PREFIX.length);
    seen.push({ path, headers: request.headers, body });
    if (path === "/v1/messages" && JSON.stringify(body.messages).includes("HTTP503")) {
      response.writeHead(503, { "content-type": "application/json" });
      response.end(JSON.stringify({ type: "error", error: { type: "api_error", message: "the endpoint is busy" } }));
      return;
    }
    if (path !== "/v1/messages") {
      response.setHeader("content-type", "application/json");
      const delay = path === "/v1/conversation/cancel" ? cancelDelayMs : 0;
      setTimeout(() => response.end(JSON.stringify({ instance: INSTANCE, holders: [], recorded: true })), delay);
      return;
    }
    response.writeHead(200, { "content-type": "text/event-stream" });
    const send = (/** @type {string} */ name, /** @type {any} */ data) =>
      response.write(`event: ${name}\ndata: ${JSON.stringify(data)}\n\n`);
    send("message_start", {
      type: "message_start",
      message: {
        id: "m1",
        type: "message",
        role: "assistant",
        model: body.model,
        content: [],
        usage: { input_tokens: 5, output_tokens: 0 },
      },
    });
    const prompt = JSON.stringify(body.messages);
    if (prompt.includes("HOLD")) return; // the stream stays open until the client goes away
    if (prompt.includes("NOMODEL")) {
      send("error", {
        type: "error",
        error: {
          type: "api_error",
          message:
            "The CLI does not offer the model x; the provider reads the model list again. Choose a model in /model.",
        },
      });
      response.end();
      return;
    }
    if (prompt.includes("SSEERROR")) {
      // As the endpoint writes it (Python's JSON spacing), with the cause first.
      response.write(
        `event: error\ndata: ${JSON.stringify({
          type: "error",
          error: { type: "api_error", message: "The CLI failed: overloaded." },
        })
          .replace(/":/g, '": ')
          .replace(/,"/g, ', "')}\n\n`,
      );
      response.end();
      return;
    }
    if (prompt.includes("RETRYING")) {
      for (const attempt of [1, 2, 3]) {
        send("message_delta", {
          type: "message_delta",
          delta: {},
          usage: {},
          [`${WIRE}_progress`]: { info: { attempt, max_retries: 10, retry_delay_ms: 5 } },
        });
      }
    }
    const repeated = { input_tokens: 5, output_tokens: 1, cache_read_input_tokens: 90, cache_creation_input_tokens: 3 };
    send("content_block_start", { type: "content_block_start", index: 0, content_block: { type: "text", text: "" } });
    send("content_block_delta", { type: "content_block_delta", index: 0, delta: { type: "text_delta", text: "hi" } });
    send("content_block_stop", { type: "content_block_stop", index: 0 });
    send("message_delta", {
      type: "message_delta",
      delta: { stop_reason: "end_turn" },
      usage: prompt.includes("SPLIT") ? { ...repeated, output_tokens: 9 } : { output_tokens: 1 },
      [`${WIRE}_consumed`]: prompt.includes("SPLIT")
        ? { input_tokens: 0, output_tokens: 8, requests: 0, repeated }
        : { input_tokens: 50, output_tokens: 7, requests: 3 },
    });
    send("message_stop", { type: "message_stop" });
    response.end();
  });
});
await new Promise((resolve) => server.listen(0, "127.0.0.1", () => resolve(undefined)));
const address = server.address();
const port = typeof address === "object" && address ? address.port : 0;

const home = tempDir("bridge-adapter-");
process.env.PI_CODING_AGENT_DIR = join(home, "agent");
process.env[`${CONFIG.envPrefix}_STATE_DIR`] = join(home, "state");
process.env[`${CONFIG.envPrefix}_PORT`] = String(port);
// A stand-in for the endpoint command: it logs its arguments and fails, so no real CLI is asked.
const calls = join(home, "endpoint-calls.log");
const fakePython = join(home, "endpoint-command");
writeFileSync(fakePython, `#!/bin/sh\necho "$*" >> "${calls}"\nexit 1\n`);
chmodSync(fakePython, 0o755);
process.env[`${CONFIG.envPrefix}_PYTHON`] = fakePython;
mkdirSync(process.env.PI_CODING_AGENT_DIR, { recursive: true });

const ext = await import("../../extensions/index.ts");
identity = ext.endpointIdentity();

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
/** @type {(string | undefined)[]} */
const statuses = [];
const ctx = {
  sessionManager: { getSessionId: () => "conversation-1" },
  model: { provider: "other" },
  ui: { setStatus: (/** @type {string} */ _key, /** @type {string | undefined} */ text) => statuses.push(text) },
};
handlers.session_start({}, ctx);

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

/** @param {any} stream */
async function drain(stream) {
  const events = [];
  for await (const event of stream) events.push(event);
  return events;
}

const lastMessage = () => [...seen].reverse().find((r) => r.path === "/v1/messages");

test("the provider shows the vendor's name, as Pi's own providers do", () => {
  assert.equal(typeof CONFIG.providerName, "string");
  assert.ok(CONFIG.providerName.length > 0);
  assert.equal(provider.name, CONFIG.providerName);
  assert.ok(provider.models.every((/** @type {any} */ m) => !/subscription/i.test(m.name)));
});

test("a request of a Pi session this instance saw start is bound to its conversation", async () => {
  await drain(provider.streamSimple(model, context("bound"), { sessionId: "conversation-1" }));
  const request = lastMessage();
  assert.equal(request?.headers["x-pi-conversation"], "conversation-1");
  assert.match(String(request?.headers["x-pi-generation"]), /^\d+$/);
  assert.equal(request?.headers["x-pi-extension"], "1");
  assert.match(String(request?.headers["x-pi-process"]), /^\d+:\d+$/);
  assert.equal(request?.headers["x-pi-delegated"], undefined);
});

test("a delegated run marks every request with x-pi-delegated: 1", async () => {
  const previous = process.env.PI_DELEGATED_RUN;
  process.env.PI_DELEGATED_RUN = "1";
  try {
    await drain(provider.streamSimple(model, context("delegated"), { sessionId: "conversation-1" }));
    const request = lastMessage();
    assert.equal(request?.headers["x-pi-delegated"], "1");
  } finally {
    if (previous === undefined) delete process.env.PI_DELEGATED_RUN;
    else process.env.PI_DELEGATED_RUN = previous;
  }
});

test("a request with a session id this instance never saw start is a one-shot request", async () => {
  await drain(provider.streamSimple(model, context("summary"), { sessionId: "a-fresh-summary-id" }));
  const request = lastMessage();
  assert.equal(request?.headers["x-pi-conversation"], undefined);
  assert.equal(request?.headers["x-pi-generation"], undefined);
  assert.equal(request?.headers["x-pi-extension"], "1");
});

test("an abort cancels the conversation at the generation the request carried", async () => {
  const controller = new AbortController();
  const stream = provider.streamSimple(model, context("HOLD"), {
    sessionId: "conversation-1",
    signal: controller.signal,
  });
  const finished = drain(stream);
  const deadline = Date.now() + 5000;
  while (!lastMessage()?.body?.messages?.some((/** @type {any} */ m) => JSON.stringify(m).includes("HOLD"))) {
    if (Date.now() > deadline) assert.fail("the held request never arrived");
    await new Promise((r) => setTimeout(r, 20));
  }
  const generation = Number(lastMessage()?.headers["x-pi-generation"]);
  controller.abort();
  await finished;
  while (!seen.some((r) => r.path === "/v1/conversation/cancel")) {
    if (Date.now() > deadline) assert.fail("no cancel was sent");
    await new Promise((r) => setTimeout(r, 20));
  }
  const cancel = seen.find((r) => r.path === "/v1/conversation/cancel");
  assert.deepEqual(cancel?.body, { conversation: "conversation-1", generation, reason: "abort" });
});

test("a compaction, a branch change or a model change never holds Pi while the cancel reaches a slow endpoint", async () => {
  // Pi awaits what a handler returns. A handler that waited for the endpoint's answer kept Pi busy after a
  // compaction, so the next turn did not start until the cancel came back.
  await drain(provider.streamSimple(model, context("bound again"), { sessionId: "conversation-1" }));
  cancelDelayMs = 2500;
  try {
    const events = /** @type {[string, any][]} */ ([
      ["session_compact", {}],
      ["session_tree", {}],
      ["model_select", { previousModel: { provider: CONFIG.provider }, model: { provider: "other" } }],
    ]);
    for (const [name, event] of events) {
      const before = seen.filter((r) => r.path === "/v1/conversation/cancel").length;
      const started = Date.now();
      await handlers[name](event, ctx);
      const took = Date.now() - started;
      assert.ok(took < 300, `${name} held Pi for ${took} ms`);
      const deadline = Date.now() + 2000;
      while (seen.filter((r) => r.path === "/v1/conversation/cancel").length === before) {
        if (Date.now() > deadline) assert.fail(`${name} sent no cancel`);
        await new Promise((r) => setTimeout(r, 20));
      }
    }
  } finally {
    cancelDelayMs = 0;
  }
});

test("with this provider's model selected, the endpoint is started before the first prompt", async () => {
  // The first prompt then finds the endpoint running instead of waiting for it to start.
  for (const [name, event, context] of /** @type {[string, any, any][]} */ ([
    ["session_start", {}, { ...ctx, model: { provider: CONFIG.provider, id: "model-a" } }],
    ["model_select", { model: { provider: CONFIG.provider, id: "model-a" } }, ctx],
  ])) {
    const before = statusAsked;
    handlers[name](event, context);
    const deadline = Date.now() + 2000;
    while (statusAsked === before) {
      if (Date.now() > deadline) assert.fail(`${name} did not start the endpoint`);
      await new Promise((r) => setTimeout(r, 20));
    }
  }
});

test("leaving a model a router chose from this provider ends the conversation's session", async () => {
  // A router's virtual model, routed to this provider by its answer, then another provider's model selected: the
  // previous model's provider is the router's, and the model in use was this provider's.
  await drain(provider.streamSimple(model, context("routed"), { sessionId: "conversation-1" }));
  const router = { provider: "example-router", id: "coder-auto", api: "pi-virtual" };
  const routed = { ...ctx, model: router };
  const other = { provider: "other", id: "other-model" };
  await handlers.model_select({ model: router, previousModel: ctx.model }, routed);
  await handlers.message_end(
    { message: { role: "assistant", api: model.api, provider: CONFIG.provider, model: model.id, content: [] } },
    routed,
  );
  const cancels = () => seen.filter((r) => r.path === "/v1/conversation/cancel").length;
  await new Promise((r) => setTimeout(r, 200));
  const before = cancels();
  await handlers.model_select({ model: other, previousModel: router }, { ...ctx, model: other });
  const deadline = Date.now() + 2000;
  while (cancels() === before) {
    if (Date.now() > deadline) assert.fail("leaving the routed model sent no cancel");
    await new Promise((r) => setTimeout(r, 20));
  }
  const cancel = [...seen].reverse().find((r) => r.path === "/v1/conversation/cancel");
  assert.equal(cancel?.body?.reason, "model change");
});

test("the docs trim empties Pi's documentation section when no section is overridden yet", () => {
  // Pi hands before_agent_start the prompt options it normalized: `sections` holds only overrides, so it is empty
  // until a handler sets one. The trim must not wait for a docs override that never comes.
  const mine = { ...ctx, model: { provider: CONFIG.provider, id: "model-a" } };
  const options = { selectedTools: ["read"], sections: {}, appendSystemPrompt: "" };
  handlers.before_agent_start({ systemPromptOptions: options }, mine);
  assert.equal(/** @type {any} */ (options.sections).docs, "\n");
  const custom = { customPrompt: "a prompt of the user's own", sections: {} };
  handlers.before_agent_start({ systemPromptOptions: custom }, mine);
  assert.deepEqual(custom.sections, {}, "a custom prompt is left as it is");
  const other = { selectedTools: ["read"], sections: {} };
  handlers.before_agent_start({ systemPromptOptions: other }, ctx);
  assert.deepEqual(other.sections, {}, "another provider's prompt is left as it is");
});

test("the total consumed reaches Pi as a diagnostic on the finished message", async () => {
  const events = await drain(provider.streamSimple(model, context("count"), { sessionId: "conversation-1" }));
  const done = events.find((e) => e.type === "done");
  const diagnostic = done?.message?.diagnostics?.find(
    (/** @type {any} */ d) => d.type === `${CONFIG.package}-consumed`,
  );
  assert.deepEqual(diagnostic?.details, { input_tokens: 50, output_tokens: 7, requests: 3 });
});

test("an answer that goes on with a counted request adds only the rest, and keeps the size of the context", async () => {
  // The output costs 3 each, because the whole prompt is longer than 50 tokens.
  const cost = { input: 1, output: 1, cacheRead: 1, cacheWrite: 1 };
  const priced = { ...model, cost: { ...cost, tiers: [{ ...cost, output: 3, inputTokensAbove: 50 }] } };
  const events = await drain(provider.streamSimple(priced, context("SPLIT"), { sessionId: "conversation-1" }));
  const { usage, diagnostics } = events.find((e) => e.type === "done").message;
  assert.deepEqual([usage.input, usage.output, usage.cacheRead, usage.cacheWrite], [0, 8, 0, 0]);
  assert.equal(usage.totalTokens, 107);
  assert.ok(Math.abs(usage.cost.total - 24 / 1e6) < 1e-12, `${usage.cost.total}`);
  const told = diagnostics.find((/** @type {any} */ d) => d.type === `${CONFIG.package}-consumed`);
  assert.deepEqual(told.details, { input_tokens: 0, output_tokens: 8, requests: 0 });
});

test("a CLI error reaches Pi as its own readable line, not as JSON", async () => {
  for (const [prompt, expected] of [
    ["SSEERROR", "The CLI failed: overloaded."],
    ["HTTP503", "the endpoint is busy (HTTP 503)"],
  ]) {
    const events = await drain(provider.streamSimple(model, context(prompt), { sessionId: "conversation-1" }));
    const failure = events.find((e) => e.type === "error");
    assert.equal(failure?.error?.errorMessage, expected);
  }
});

test("while the CLI retries, the status line says so, and the line is restored after the turn", async () => {
  statuses.length = 0;
  const events = await drain(provider.streamSimple(model, context("RETRYING"), { sessionId: "conversation-1" }));
  assert.ok(events.some((e) => e.type === "done"));
  assert.ok(statuses.includes(`${CONFIG.providerName}: retrying 3/10`), JSON.stringify(statuses));
  assert.ok(!statuses.some((text) => String(text).includes(CONFIG.provider)), JSON.stringify(statuses));
  assert.ok(!String(statuses[statuses.length - 1]).includes("retrying"), JSON.stringify(statuses));
});

test("an error that says the CLI does not offer the model has the model list read again, once", async () => {
  const refreshes = () =>
    existsSync(calls)
      ? readFileSync(calls, "utf8")
          .split("\n")
          .filter((l) => l.endsWith("models --refresh")).length
      : 0;
  await new Promise((resolve) => setTimeout(resolve, 300));
  const before = refreshes();
  const events = await drain(provider.streamSimple(model, context("NOMODEL"), { sessionId: "conversation-1" }));
  assert.ok(events.some((e) => e.type === "error"));
  const end = Date.now() + 5000;
  while (refreshes() === before && Date.now() < end) await new Promise((resolve) => setTimeout(resolve, 50));
  assert.equal(refreshes(), before + 1);
});

/** Wait for `check` to hold while `signal` is not aborted (no private test deadline).
 * @param {() => boolean} check
 * @param {AbortSignal} [signal]
 */
async function waitUntil(check, signal) {
  while (!check()) {
    if (signal?.aborted) assert.fail("test aborted before condition held");
    await new Promise((r) => setTimeout(r, 10));
  }
}

/** The body of each cancel, noted when the extension sends it and not when it arrives, so a slow computer hides none.
 * @type {any[]} */
const cancelsSent = [];
/** The cancels whose answer has not come yet. @type {Set<Promise<unknown>>} */
const cancelsOpen = new Set();
const sendLocal = local.fetch;
local.fetch = (url, options) => {
  const answer = sendLocal(url, options);
  if (url.endsWith("/v1/conversation/cancel")) {
    cancelsSent.push(JSON.parse(options?.body ?? "null"));
    /** @type {Promise<unknown>} */
    const done = answer
      .then(
        () => {},
        () => {},
      )
      .finally(() => cancelsOpen.delete(done));
    cancelsOpen.add(done);
  }
  return answer;
};

/** Wait until every cancel has its answer, and what the extension does with an answer has run. A cancel that follows
 * from another one is waited for too. */
async function cancelsAnswered() {
  do {
    await Promise.all(cancelsOpen);
    await new Promise((resolve) => setImmediate(resolve));
  } while (cancelsOpen.size > 0);
}

/** The body of each cancel the endpoint took: the stand-in refuses one for another instance. */
const cancelsReceived = () => seen.filter((r) => r.path === "/v1/conversation/cancel").map((r) => r.body);

/** Where both lists stand once no earlier cancel is on its way. */
async function cancelsSoFar() {
  await cancelsAnswered();
  return { sent: cancelsSent.length, received: cancelsReceived().length };
}

/** The cancels sent after `start`, each of which must also have reached the endpoint with its body.
 * @param {{ sent: number, received: number }} start
 */
async function cancelsSince(start) {
  await cancelsAnswered();
  const sent = cancelsSent.slice(start.sent);
  assert.deepEqual(cancelsReceived().slice(start.received), sent, "the endpoint must receive each cancel that is sent");
  return sent;
}

test("an abort between endpoint readiness and the model request still cancels the conversation on the bridge", async (t) => {
  const beforeCancels = await cancelsSoFar();
  const controller = new AbortController();
  const events = await drain(
    provider.streamSimple(model, context("BETWEEN-STEPS"), {
      sessionId: "conversation-1",
      signal: controller.signal,
      onPayload: async (/** @type {unknown} */ payload) => {
        controller.abort();
        return payload;
      },
    }),
  );
  assert.ok(events.some((e) => e.type === "error"));
  await waitUntil(() => cancelsSent.length > beforeCancels.sent, t.signal);
  const sent = await cancelsSince(beforeCancels);
  assert.equal(sent.length, 1);
  const [cancel] = sent;
  assert.equal(cancel?.conversation, "conversation-1");
  assert.equal(cancel?.reason, "abort");
  assert.equal(typeof cancel?.generation, "number");
});

const inspector = new Session();
inspector.connect();

/** Build one context payload of the tracked shape.
 * @param {string} text
 */
function makeTrackedPayload(text) {
  return {
    systemPrompt: "",
    messages: [{ role: "user", content: `${text}-${"x".repeat(4096)}`, timestamp: Date.now() }],
  };
}

/** Build a control payload held by an abort listener on a live AbortSignal until `release()` detaches it.
 * Kept in its own function so its closure shares no lexical scope with the tracked request's payload.
 * @param {string} text
 */
function makeTrackedControl(text) {
  /** @type {ReturnType<typeof makeTrackedPayload> | undefined} */
  let control = makeTrackedPayload(`${text}-CONTROL`);
  JSON.stringify(control);
  const controlAc = new AbortController();
  /** @type {(() => void) | undefined} */
  let onControlAbort = () => {
    void control?.messages.length;
  };
  controlAc.signal.addEventListener("abort", onControlAbort, { once: true });
  const controlRef = new WeakRef(control);
  return {
    controlRef,
    release() {
      if (onControlAbort) {
        controlAc.signal.removeEventListener("abort", onControlAbort);
        onControlAbort = undefined;
      }
      control = undefined;
      return controlAc;
    },
  };
}

/** Promote `control` across a full GC while still retained, release it, collect until it is gone, then check `ref` once.
 * @param {WeakRef<object>} ref
 * @param {ReturnType<typeof makeTrackedControl>} control
 * @param {AbortSignal} [signal]
 */
async function collectContext(ref, control, signal) {
  // Run one full GC while the control object is still held by its abort listener so it is promoted to old space
  // and cannot be collected earlier than the real context for being younger.
  await new Promise((r) => setImmediate(r));
  await inspector.post("HeapProfiler.collectGarbage");
  const keepSignalAlive = control.release();
  while (control.controlRef.deref() !== undefined) {
    if (signal?.aborted) return false;
    await new Promise((r) => setImmediate(r));
    await inspector.post("HeapProfiler.collectGarbage");
  }
  // Keep control's AbortController alive past collection so only listener detachment freed control.
  void keepSignalAlive.signal.aborted;
  return ref.deref() === undefined;
}

/** Start one streamSimple request whose context object is held only via WeakRef in the caller, paired with an
 * equally lived control object.
 * @param {string} text
 * @param {Record<string, unknown>} options
 */
function startTracked(text, options) {
  const control = makeTrackedControl(text);
  const payload = makeTrackedPayload(text);
  return {
    ref: new WeakRef(payload),
    control,
    stream: provider.streamSimple(model, payload, options),
  };
}

test("normal, error, aborted, and early-abandoned requests leave no abort listeners and let context be freed", async (t) => {
  const shared = new AbortController();
  const baseListeners = getEventListeners(shared.signal, "abort").length;

  // 1. Normal completion
  {
    const { ref, control, stream } = startTracked("CLEANUP-NORMAL", {
      sessionId: "conversation-1",
      signal: shared.signal,
    });
    const events = await drain(stream);
    assert.ok(events.some((e) => e.type === "done"));
    assert.equal(getEventListeners(shared.signal, "abort").length, baseListeners, "normal completion leaked listeners");
    assert.equal(await collectContext(ref, control, t.signal), true, "normal completion retained context");
  }

  // 2. Error completions (SSE error and HTTP 503)
  for (const kind of ["SSEERROR", "HTTP503"]) {
    const { ref, control, stream } = startTracked(`CLEANUP-${kind}`, {
      sessionId: "conversation-1",
      signal: shared.signal,
    });
    const events = await drain(stream);
    assert.ok(events.some((e) => e.type === "error"));
    assert.equal(getEventListeners(shared.signal, "abort").length, baseListeners, `${kind} leaked listeners`);
    assert.equal(await collectContext(ref, control, t.signal), true, `${kind} retained context`);
  }

  // 3. Abort during a held request (confirms cleanup before agent_settled, and no second cancel after it)
  {
    const controller = new AbortController();
    const before = getEventListeners(controller.signal, "abort").length;
    const beforeCancels = await cancelsSoFar();
    const { ref, control, stream } = startTracked("HOLD-CLEANUP-ABORT", {
      sessionId: "conversation-1",
      signal: controller.signal,
    });
    const finished = drain(stream);
    await waitUntil(
      () =>
        Boolean(
          lastMessage()?.body?.messages?.some((/** @type {any} */ m) =>
            JSON.stringify(m).includes("HOLD-CLEANUP-ABORT"),
          ),
        ),
      t.signal,
    );
    controller.abort();
    await finished;
    await waitUntil(() => cancelsSent.length > beforeCancels.sent, t.signal);
    const generation = Number(lastMessage()?.headers["x-pi-generation"]);
    const expected = [{ conversation: "conversation-1", generation, reason: "abort" }];
    assert.deepEqual(await cancelsSince(beforeCancels), expected, "abort during a request must send one cancel");
    assert.equal(getEventListeners(controller.signal, "abort").length, before, "aborted request leaked listeners");
    assert.equal(await collectContext(ref, control, t.signal), true, "aborted request retained context");
    handlers.agent_settled({ type: "agent_settled", aborted: true }, ctx);
    assert.deepEqual(
      await cancelsSince(beforeCancels),
      expected,
      "aborted settlement after an in-flight abort must not send a second cancel",
    );
  }

  // 4. Reader leaves a held stream early (breaks out after the first event)
  {
    const { ref, control, stream } = startTracked("HOLD-CLEANUP-EARLY", {
      sessionId: "conversation-1",
      signal: shared.signal,
    });
    let sawEvent = false;
    for await (const _event of stream) {
      sawEvent = true;
      break;
    }
    assert.equal(sawEvent, true, "expected at least one event before leaving early");
    assert.equal(getEventListeners(shared.signal, "abort").length, baseListeners, "early exit leaked listeners");
    assert.equal(await collectContext(ref, control, t.signal), true, "early exit retained context");
  }

  // 5. Reader closes a held stream while it still waits for the next event
  {
    const { ref, control, stream } = startTracked("HOLD-CLEANUP-PENDING", {
      sessionId: "conversation-1",
      signal: shared.signal,
    });
    const reader = stream[Symbol.asyncIterator]();
    await reader.next();
    /** @type {string[]} */
    const settled = [];
    const waiting = reader.next().then((/** @type {any} */ step) => settled.push(`next ${step.done}`));
    const closing = reader.return?.().then((/** @type {any} */ step) => settled.push(`return ${step.done}`));
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(
      getEventListeners(shared.signal, "abort").length,
      baseListeners,
      "closing during a pending read kept the listeners",
    );
    await Promise.all([waiting, closing]);
    assert.deepEqual(settled.sort(), ["next true", "return true"]);
    assert.equal(await collectContext(ref, control, t.signal), true, "closing during a pending read retained context");
  }
  await provider.refreshModels({ signal: shared.signal });
  assert.equal(getEventListeners(shared.signal, "abort").length, baseListeners, "refreshModels leaked listeners");
});

test("an aborted agent settlement after a completed turn cancels the held conversation once", async (t) => {
  await drain(provider.streamSimple(model, context("HELD-TOOL-TURN"), { sessionId: "conversation-1" }));
  const generation = Number(lastMessage()?.headers["x-pi-generation"]);
  const beforeCancels = await cancelsSoFar();
  assert.equal(typeof handlers.agent_settled, "function", "agent_settled handler must be registered");
  handlers.agent_settled({ type: "agent_settled", aborted: false }, ctx);
  assert.deepEqual(await cancelsSince(beforeCancels), []);
  handlers.agent_settled({ type: "agent_settled", aborted: true }, ctx);
  await waitUntil(() => cancelsSent.length > beforeCancels.sent, t.signal);
  const expected = [{ conversation: "conversation-1", generation, reason: "abort" }];
  assert.deepEqual(await cancelsSince(beforeCancels), expected, "aborted settlement must send one cancel");
  handlers.agent_settled({ type: "agent_settled", aborted: true }, ctx);
  assert.deepEqual(await cancelsSince(beforeCancels), expected, "repeated aborted settlement must not cancel again");
});

test.after(() => {
  inspector.disconnect();
  server.closeAllConnections?.();
  server.close();
});
