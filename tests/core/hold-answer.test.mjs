// What a Pi does with each answer to the hold it sends at session start (`holdEndpointFor`): the endpoint and the
// request are stand-ins the test passes in, so no endpoint runs. Shared core.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createServer } from "node:http";
import { dirname, join } from "node:path";
import { after, test } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";
import { tempDir } from "./temp-dir.mjs";

const root = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const ENV = JSON.parse(readFileSync(join(root, "bridge.json"), "utf8")).envPrefix;
const home = tempDir("bridge-hold-answer-");
const PROCESS = "4242:1700000000";
const INSTANCE = "a".repeat(32);
let httpHolds = 0;
/** @type {string[]} */
const httpPaths = [];
const server = createServer((request, response) => {
  httpPaths.push(request.url ?? "");
  request.resume();
  request.on("end", () => {
    httpHolds += 1;
    response.writeHead(httpHolds === 1 ? 409 : 200, { "content-type": "application/json" });
    response.end(
      JSON.stringify(
        httpHolds === 1
          ? { instance: INSTANCE, draining: true, holders: [] }
          : { instance: INSTANCE, recorded: true, holders: [4242] },
      ),
    );
  });
});
await new Promise((resolve) => server.listen(0, "127.0.0.1", () => resolve(undefined)));
const address = server.address();
process.env[`${ENV}_PORT`] = String(typeof address === "object" && address ? address.port : 0);
process.env[`${ENV}_STATE_DIR`] = join(home, "state");
process.env.PI_CODING_AGENT_DIR = join(home, "agent");
after(() => new Promise((resolve) => server.close(() => resolve(undefined))));
const ext = await import(pathToFileURL(join(root, "extensions", "endpoint.ts")).href);
const HOLD = `/_pi/instance/${INSTANCE}/v1/hold ${PROCESS}`;

/**
 * Runs the hold against scripted answers, one per request, and returns what it asked for.
 * @param {(object | null)[]} answers
 */
async function hold(answers) {
  /** @type {string[]} */
  const asked = [];
  await ext.holdEndpointFor(
    PROCESS,
    async () => {
      asked.push("ensure");
      return { instance: INSTANCE };
    },
    async (/** @type {string} */ path, /** @type {any} */ body) => {
      asked.push(`${path} ${body.holders.join(",")}`);
      const answer = answers.shift() ?? null;
      return answer ? { ...answer, instance: INSTANCE } : null;
    },
  );
  return asked;
}

test("a hold answered as held or not recorded is sent once; no answer is not reported as a hold", async () => {
  for (const answer of [
    { holders: [4242], recorded: true },
    // The endpoint keeps running for this Pi and writes the file again by itself: nothing more to do.
    { holders: [4242], recorded: false },
  ])
    assert.deepEqual(await hold([answer]), ["ensure", HOLD], JSON.stringify(answer));
  await assert.rejects(hold([null]), /did not confirm the hold/);
});

test("a hold answered as draining is sent again to the endpoint that replaces the draining one", async () => {
  assert.deepEqual(
    await hold([
      { holders: [], draining: true },
      { holders: [4242], recorded: true },
    ]),
    ["ensure", HOLD, "ensure", HOLD],
  );
});

test("an HTTP 409 draining answer reaches the hold retry, which then succeeds", async () => {
  httpHolds = 0;
  httpPaths.length = 0;
  let ensured = 0;
  await ext.holdEndpointFor(PROCESS, async () => {
    ensured += 1;
    return { instance: INSTANCE };
  });
  assert.equal(ensured, 2);
  assert.equal(httpHolds, 2);
  assert.deepEqual(httpPaths, [`/_pi/instance/${INSTANCE}/v1/hold`, `/_pi/instance/${INSTANCE}/v1/hold`]);
});

test("an echoed instance without a hold result is not reported as a hold", async () => {
  for (const answer of [{ instance: INSTANCE }, { instance: INSTANCE, holders: [] }]) {
    await assert.rejects(
      ext.holdEndpointFor(
        PROCESS,
        async () => ({ instance: INSTANCE }),
        async () => answer,
      ),
      /did not confirm the hold/,
    );
  }
});

test("an unconfirmed draining answer does not make a hold retry forever", async () => {
  let ensured = 0;
  await assert.rejects(
    ext.holdEndpointFor(
      PROCESS,
      async () => {
        ensured += 1;
        // A hold that retried this answer would never end: stop it, so the test fails instead of hanging.
        if (ensured > 3) throw new Error("the hold retried an unconfirmed answer");
        return { instance: INSTANCE };
      },
      async () => ({ draining: true }),
    ),
    /did not confirm the hold/,
  );
  assert.equal(ensured, 1);
});

test("only a held tool turn can continue on a draining endpoint", () => {
  const mine = {
    protocol: ext.PROTOCOL,
    ...ext.endpointIdentity(),
    pid: 7,
    instance: INSTANCE,
    sessions: [{ conversation: "c1" }],
  };
  assert.equal(ext.whyNotMine(mine), null);
  assert.match(String(ext.whyNotMine({ ...mine, draining: true })), /finishing its open turns/);
  const bound = { pid: 7, instance: INSTANCE, conversation: "c1" };
  assert.equal(
    ext.whyNotMine({ ...mine, draining: true, sessions: [{ conversation: "c1", state: "held" }] }, bound),
    null,
  );
  assert.match(
    String(ext.whyNotMine({ ...mine, draining: true, sessions: [{ conversation: "c1", state: "idle" }] }, bound)),
    /finishing/,
  );
  assert.match(
    String(ext.whyNotMine({ ...mine, draining: true }, { pid: 7, instance: "b".repeat(32), conversation: "c1" })),
    /finishing/,
  );
});
