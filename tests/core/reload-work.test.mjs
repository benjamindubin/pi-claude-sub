// /reload while the instance has work in flight: a model request that is still streaming (and reports a retry
// after the reload), and a model-list read whose result lands after the reload. Pi ends the old instance with
// session_shutdown and then makes its `pi` and every `ctx` throw on use; neither late result may touch them, the
// old stream still reaches its end, and the old instance registers nothing. Shared core.
import assert from "node:assert/strict";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { tempDir } from "./temp-dir.mjs";

const root = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const CONFIG = JSON.parse(readFileSync(join(root, "bridge.json"), "utf8"));
const WIRE = CONFIG.envPrefix.toLowerCase();
const INSTANCE = "a".repeat(32);
const home = tempDir("bridge-reload-work-");
const STALE = "This extension ctx is stale after session replacement or reload.";

// The endpoint command: `models` answers at once from a saved list; `models --refresh` answers "the CLI's" list,
// with one more model, only once released; anything else fails.
const fake = join(home, "python");
writeFileSync(
  fake,
  `#!/bin/sh
if [ "$2" = models ] && [ "$3" = --refresh ]; then
  touch "${home}/listing"
  while [ ! -f "${home}/release-list" ]; do sleep 0.02; done
  echo '{"provider": "${CONFIG.provider}", "source": "cli", "models": [{"id": "model-a", "name": "A"}, {"id": "model-new", "name": "N"}]}'
  exit 0
fi
if [ "$2" = models ]; then
  echo '{"provider": "${CONFIG.provider}", "source": "saved", "models": [{"id": "model-a", "name": "A"}]}'
  exit 0
fi
exit 1
`,
  { mode: 0o755 },
);

// A stand-in endpoint: the stream starts, then waits until released, then reports a retry and ends the turn.
let requested = false;
let release = () => {};
/** The identity the stand-in reports: the extension's own, once it is loaded. */
/** @type {Record<string, unknown>} */
let identity = {};
const released = new Promise((resolve) => {
  release = () => resolve(undefined);
});
const server = createServer((request, response) => {
  if (request.method === "GET") {
    response.setHeader("content-type", "application/json");
    response.end(
      JSON.stringify({ package: CONFIG.package, protocol: 2, version: "test", instance: INSTANCE, ...identity }),
    );
    return;
  }
  request.resume();
  request.on("end", async () => {
    const send = (/** @type {string} */ name, /** @type {any} */ data) =>
      response.write(`event: ${name}\ndata: ${JSON.stringify(data)}\n\n`);
    if (!request.url?.startsWith(`/_pi/instance/${INSTANCE}/v1/messages`)) {
      response.setHeader("content-type", "application/json");
      response.end(JSON.stringify({ instance: INSTANCE, holders: [], recorded: true }));
      return;
    }
    response.writeHead(200, { "content-type": "text/event-stream" });
    send("message_start", {
      type: "message_start",
      message: {
        id: "m1",
        type: "message",
        role: "assistant",
        model: "model-a",
        content: [],
        usage: { input_tokens: 1, output_tokens: 0 },
      },
    });
    requested = true;
    await released;
    send("message_delta", {
      type: "message_delta",
      delta: {},
      usage: {},
      [`${WIRE}_progress`]: { info: { attempt: 2, max_retries: 10 } },
    });
    send("content_block_start", { type: "content_block_start", index: 0, content_block: { type: "text", text: "" } });
    send("content_block_delta", { type: "content_block_delta", index: 0, delta: { type: "text_delta", text: "late" } });
    send("content_block_stop", { type: "content_block_stop", index: 0 });
    send("message_delta", { type: "message_delta", delta: { stop_reason: "end_turn" }, usage: { output_tokens: 1 } });
    send("message_stop", { type: "message_stop" });
    response.end();
  });
});
await new Promise((resolve) => server.listen(0, "127.0.0.1", () => resolve(undefined)));
const address = server.address();

process.env.PI_CODING_AGENT_DIR = join(home, "agent");
process.env[`${CONFIG.envPrefix}_STATE_DIR`] = join(home, "state");
process.env[`${CONFIG.envPrefix}_PYTHON`] = fake;
process.env[`${CONFIG.envPrefix}_PORT`] = String(typeof address === "object" && address ? address.port : 0);
mkdirSync(process.env.PI_CODING_AGENT_DIR, { recursive: true });
const loaded = await import("../../extensions/index.ts");
const extension = loaded.default;
identity = loaded.endpointIdentity();

/** Every use of a stale object, even one the extension catches. */
/** @type {string[]} */
const staleUses = [];

/** An object that behaves like `target` until `stale.on` is set, and then throws on any use, as Pi's do. Each such
 * use is recorded, so a throw the extension swallows still counts.
 * @param {any} target @param {{ on: boolean }} stale @returns {any} */
function staleable(target, stale) {
  return new Proxy(target, {
    get(obj, key, receiver) {
      if (stale.on && typeof key === "string" && key !== "then") {
        staleUses.push(key);
        throw new Error(STALE);
      }
      const value = Reflect.get(obj, key, receiver);
      return value && typeof value === "object" ? staleable(value, stale) : value;
    },
  });
}

const until = async (/** @type {() => boolean} */ check) => {
  for (let i = 0; i < 400 && !check(); i++) await new Promise((r) => setTimeout(r, 10));
  return check();
};

test("a model request streaming across /reload, and a model list landing after it, never touch the old instance", async () => {
  const stale = { on: false };
  /** @type {Map<string, Function[]>} */
  const handlers = new Map();
  /** @type {string[]} */
  const touched = [];
  /** @type {any} */
  let provider = null;
  const api = {
    on: (/** @type {string} */ name, /** @type {Function} */ fn) =>
      handlers.set(name, [...(handlers.get(name) ?? []), fn]),
    events: { on: () => () => {}, emit: (/** @type {string} */ name) => touched.push(name) },
    registerProvider: (/** @type {string} */ _id, /** @type {any} */ config) => {
      touched.push(`register:${config.models.map((/** @type {any} */ m) => m.id).join(",")}`);
      provider ??= config;
    },
  };
  const pi = staleable(api, stale);
  const ctx = staleable(
    {
      model: { provider: CONFIG.provider, id: "model-a" },
      sessionManager: { getSessionId: () => "s1" },
      ui: { setStatus: () => touched.push("status") },
    },
    stale,
  );
  /** @type {string[]} */
  const problems = [];
  const onError = (/** @type {any} */ error) => problems.push(String(error?.message ?? error));
  process.on("unhandledRejection", onError);
  process.on("uncaughtException", onError);
  try {
    extension(pi);
    for (const fn of handlers.get("session_start") ?? []) await fn({}, ctx);
    assert.ok(await until(() => existsSync(join(home, "listing"))), "the model-list read started");
    const model = {
      id: "model-a",
      provider: CONFIG.provider,
      api: `${CONFIG.provider}-api`,
      input: ["text"],
      cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
    };
    const stream = provider.streamSimple(
      model,
      { systemPrompt: "", messages: [{ role: "user", content: "hi", timestamp: Date.now() }] },
      { sessionId: "s1" },
    );
    /** @type {any[]} */
    const events = [];
    const drained = (async () => {
      for await (const event of stream) events.push(event);
    })();
    assert.ok(await until(() => requested), "the model request is streaming");
    for (const fn of handlers.get("session_shutdown") ?? []) await fn({ reason: "reload" });
    stale.on = true;
    touched.length = 0;
    // After the reload: the stream reports a retry and ends, and the model list lands.
    release();
    writeFileSync(join(home, "release-list"), "");
    await drained;
    await new Promise((r) => setTimeout(r, 500));
    assert.deepEqual(problems, []);
    assert.deepEqual(staleUses, [], "the old pi and ctx are never used after the reload");
    assert.ok(
      events.some((e) => e.type === "done"),
      `the old stream still reaches its end: ${JSON.stringify(events.map((e) => [e.type, e.error?.errorMessage]))}`,
    );
    assert.deepEqual(touched, [], "nothing is shown, published or registered from the old instance");
  } finally {
    process.off("unhandledRejection", onError);
    process.off("uncaughtException", onError);
    server.close();
  }
});
