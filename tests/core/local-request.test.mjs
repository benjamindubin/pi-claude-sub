// The requests this package makes to its own endpoint, met by a listener that resets, drops, delays or redirects them.
// An endpoint that is exiting does the first two to setup during an update or an uninstall.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createServer as createHttpServer } from "node:http";
import { createServer } from "node:net";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { local } from "../../extensions/local-request.ts";

const { post, probe } = await import("../../extensions/endpoint.ts");
const root = join(dirname(fileURLToPath(import.meta.url)), "..", "..");

/** @param {import("node:test").TestContext} t @param {import("node:net").Server} server */
async function listen(t, server) {
  await new Promise((resolve) => server.listen(0, "127.0.0.1", () => resolve(undefined)));
  t.after(() => server.close());
  const address = server.address();
  assert.ok(address && typeof address === "object");
  return `http://127.0.0.1:${address.port}`;
}

test("a connection reset as it opens is an answer, not a crash", async (t) => {
  // Node's own fetch throws where nothing can catch it when this happens on macOS (Node 24.15 to 24.22.2, 25.8 to 25.9
  // and 26.0 to 26.4), so the requests run in a process of their own and its exit is what is tested.
  const origin = await listen(
    t,
    createServer((socket) => {
      socket.on("error", () => {});
      socket.resetAndDestroy();
    }),
  );
  const child = spawn(
    process.execPath,
    [
      "--input-type=module",
      "-e",
      `const { post, probe } = await import(${JSON.stringify(join(root, "extensions", "endpoint.ts"))});
for (let i = 0; i < 300; i++) {
  const found = await probe(${JSON.stringify(origin)});
  if (found.kind !== "silent") throw new Error("probe: " + JSON.stringify(found));
  const answer = await post("/v1/drain", {}, ${JSON.stringify(origin)});
  if (answer !== null) throw new Error("post: " + JSON.stringify(answer));
}
console.log("finished");`,
    ],
    { stdio: ["ignore", "pipe", "pipe"] },
  );
  let output = "";
  child.stdout.on("data", (chunk) => {
    output += chunk;
  });
  child.stderr.on("data", (chunk) => {
    output += chunk;
  });
  const code = await new Promise((resolve) => child.once("close", resolve));
  assert.equal(code, 0, output);
  assert.match(output, /finished/);
});

test("a probe tells a closed port, a reset, a dropped connection and a late answer apart", async (t) => {
  const closed = createServer();
  const nobody = await listen(t, closed);
  await new Promise((resolve) => closed.close(resolve));
  assert.deepEqual(await probe(nobody), { kind: "none" });

  const dropping = createServer((socket) => {
    socket.on("error", () => {});
    socket.once("data", () => socket.end());
  });
  assert.deepEqual(await probe(await listen(t, dropping)), { kind: "silent", reason: "were closed without an answer" });

  const resetting = createServer((socket) => {
    socket.on("error", () => {});
    socket.once("data", () => socket.resetAndDestroy());
  });
  assert.deepEqual(await probe(await listen(t, resetting)), { kind: "silent", reason: "were reset" });

  const late = createServer((socket) => {
    socket.on("error", () => {});
    t.after(() => socket.destroy());
  });
  const found = await probe(await listen(t, late), 200);
  assert.equal(found.kind, "silent");
  assert.match(found.kind === "silent" ? found.reason : "", /got no answer within/);
});

test("a redirect is not followed", async (t) => {
  /** @type {string[]} */
  const asked = [];
  const origin = await listen(
    t,
    createHttpServer((request, response) => {
      asked.push(`${request.method} ${request.url}`);
      response.writeHead(307, { location: "/elsewhere" }).end();
    }),
  );
  assert.deepEqual(await probe(origin), { kind: "foreign" });
  assert.equal(await post("/v1/drain", {}, origin), null);
  assert.deepEqual(asked, ["GET /status", "POST /v1/drain"]);
});

test("an answer can be cancelled while its body is still arriving", async (t) => {
  /** @type {Promise<unknown>[]} */
  const closed = [];
  const origin = await listen(
    t,
    createHttpServer((_request, response) => {
      closed.push(new Promise((resolve) => response.once("close", resolve)));
      response.write("x".repeat(100_000));
      setImmediate(() => response.end("the end"));
    }),
  );
  for (let i = 0; i < 100; i++) {
    const answer = await local.fetch(`${origin}/status`);
    assert.equal(answer.ok, true);
    await answer.body?.cancel();
  }
  await Promise.all(closed);
  await new Promise((resolve) => setTimeout(resolve, 50));
});

// Node's http module reads the proxy settings from 22.21 and 24.5 on.
const [major, minor] = process.versions.node.split(".").map(Number);
const readsProxy = major > 24 || (major === 24 && minor >= 5) || (major === 22 && minor >= 21);

test("a request goes through the proxy Node is told to use", { skip: !readsProxy }, async (t) => {
  // A sandbox can allow only its relay, named this way, and refuse a direct connection to the endpoint.
  /** @type {string[]} */
  const asked = [];
  const proxy = await listen(
    t,
    createHttpServer((request, response) => {
      asked.push(`${request.method} ${request.url}`);
      response.end(JSON.stringify({ ignored: true }));
    }),
  );
  const closed = createServer();
  const nobody = await listen(t, closed);
  await new Promise((resolve) => closed.close(resolve));
  const child = spawn(
    process.execPath,
    [
      "--input-type=module",
      "-e",
      `const { post, probe } = await import(${JSON.stringify(join(root, "extensions", "endpoint.ts"))});
console.log(JSON.stringify([await probe(${JSON.stringify(nobody)}), await post("/v1/drain", {}, ${JSON.stringify(nobody)})]));`,
    ],
    {
      env: {
        ...process.env,
        NODE_USE_ENV_PROXY: "1",
        HTTP_PROXY: proxy,
        http_proxy: proxy,
        NO_PROXY: "",
        no_proxy: "",
      },
      stdio: ["ignore", "pipe", "inherit"],
    },
  );
  let output = "";
  child.stdout.on("data", (chunk) => {
    output += chunk;
  });
  await new Promise((resolve) => child.once("close", resolve));
  assert.deepEqual(JSON.parse(output), [{ kind: "foreign" }, { ignored: true }]);
  assert.deepEqual(asked, [`GET ${nobody}/status`, `POST ${nobody}/v1/drain`]);
});
