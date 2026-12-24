// A listener that never answers cannot be distinguished from a slow-starting endpoint. The start waits its existing
// limit, then reports the port and what might hold it. Shared core.
import assert from "node:assert/strict";
import { chmodSync, mkdirSync, readFileSync } from "node:fs";
import { createServer } from "node:net";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { tempDir } from "./temp-dir.mjs";

const root = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const CONFIG = JSON.parse(readFileSync(join(root, "bridge.json"), "utf8"));
const home = tempDir("bridge-start-");

/** A listener that takes connections and never answers. */
const held = new Set();
const silent = createServer((socket) => {
  held.add(socket);
  socket.on("error", () => {});
});
await new Promise((resolve) => silent.listen(0, "127.0.0.1", () => resolve(undefined)));
const address = silent.address();
const port = typeof address === "object" && address ? address.port : 0;
process.env[`${CONFIG.envPrefix}_PORT`] = String(port);
process.env[`${CONFIG.envPrefix}_STATE_DIR`] = join(home, "state");
process.env.PI_CODING_AGENT_DIR = join(home, "agent");
// The endpoint the extension starts keeps its sessions under TMPDIR; here, under the test's own folder.
process.env.TMPDIR = join(home, "tmp");
mkdirSync(process.env.TMPDIR);
const ext = await import("../../extensions/index.ts");
const endpoint = await import("../../extensions/endpoint.ts");

test("a port that never answers is named after the start limit without claiming what holds it", async () => {
  const started = Date.now();
  // This Pi is itself held up once, for over a second: the error says so, as a Pi too busy to read an answer in time.
  // It is held longer than the test requires, because the two clocks can differ by a millisecond.
  const busy = setTimeout(() => {
    const until = Date.now() + 1100;
    while (Date.now() < until);
  }, 3000);
  try {
    await assert.rejects(ext.ensureEndpoint(), (/** @type {any} */ error) => {
      const message = String(error?.message);
      assert.match(message, new RegExp(`port ${port}`));
      assert.match(message, /did not answer/);
      assert.match(message, /listens on port \d+ but did not answer pi-[a-z]+-sub's status request within 15 s/);
      // What each status request got, and the longest this Pi's own event loop was held up.
      const asked = message.match(/\((\d+) unanswered status requests: (\d+) got no answer within 0\.8 s;/);
      assert.ok(asked, message);
      assert.ok(Number(asked[1]) >= 10 && asked[1] === asked[2], message);
      const held = message.match(/this Pi's event loop was held up for at most (\d+) ms at a time\)$/);
      assert.ok(held && Number(held[1]) >= 1000, message);
      return true;
    });
    assert.ok(Date.now() - started >= 15_000, `returned before the start limit: ${Date.now() - started} ms`);
  } finally {
    clearTimeout(busy);
    for (const socket of held) socket.destroy();
    silent.close();
  }
});

test("a status request that gets no answer says what it got", async () => {
  /** A listener that reads the request, then does what `act` does with the connection. */
  const listener = async (/** @type {(socket: import("node:net").Socket) => void} */ act) => {
    const sockets = new Set();
    const server = createServer((socket) => {
      sockets.add(socket);
      socket.on("error", () => {});
      socket.once("data", () => act(socket));
    });
    await new Promise((resolve) => server.listen(0, "127.0.0.1", () => resolve(undefined)));
    const address = server.address();
    const origin = `http://127.0.0.1:${typeof address === "object" && address ? address.port : 0}`;
    const close = () => {
      for (const socket of sockets) /** @type {any} */ (socket).destroy();
      server.close();
    };
    return { origin, close };
  };
  const cases = [
    [() => {}, { kind: "silent", reason: "got no answer within 0.8 s" }],
    [(/** @type {any} */ socket) => socket.end(), { kind: "silent", reason: "were closed without an answer" }],
    [(/** @type {any} */ socket) => socket.resetAndDestroy(), { kind: "silent", reason: "were reset" }],
  ];
  for (const [act, expected] of cases) {
    const { origin, close } = await listener(/** @type {any} */ (act));
    try {
      assert.deepEqual(await endpoint.probe(origin), expected);
    } finally {
      close();
    }
  }
});

test("a state folder the bridge cannot write is named as the cause", async () => {
  const state = join(home, "state");
  mkdirSync(state, { recursive: true });
  chmodSync(state, 0o500);
  try {
    await assert.rejects(ext.ensureEndpoint(), (/** @type {any} */ error) => {
      assert.match(String(error?.message), /state folder/);
      assert.match(String(error?.message), /not writable/);
      assert.ok(String(error?.message).includes(state));
      return true;
    });
  } finally {
    chmodSync(state, 0o700);
  }
});
