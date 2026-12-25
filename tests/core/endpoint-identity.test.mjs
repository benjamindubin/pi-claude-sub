// The extension reuses a running endpoint only when it is its own: the same state folder, the same core and the same
// package folder. An endpoint on another state folder is left alone. An older endpoint on the same state folder is
// asked to finish and exit, and the extension starts its own. Shared core.
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import { cpSync, existsSync, mkdirSync, readdirSync, readFileSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import { createServer as createHttpServer } from "node:http";
import { createServer } from "node:net";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";
import { local } from "../../extensions/local-request.ts";
import { beforeFolderRemoval, socketTempDir, tempDir } from "./temp-dir.mjs";

const root = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const CONFIG = JSON.parse(readFileSync(join(root, "bridge.json"), "utf8"));
const ENV = CONFIG.envPrefix;
const INSTANCE = "a".repeat(32);
const home = tempDir("bridge-identity-");
const socketRoot = socketTempDir("bct-");
const stateNew = join(home, "state-new");
const stateOld = join(home, "state-old");

/** A free port. */
const port = await new Promise((resolve) => {
  const probe = createServer();
  probe.listen(0, "127.0.0.1", () => {
    const address = probe.address();
    probe.close(() => resolve(typeof address === "object" && address ? address.port : 0));
  });
});

// The extension starts the fake endpoint (the core with the fake connector) in place of the real one.
const fixture = join(home, "fixture");
mkdirSync(fixture, { recursive: true });
writeFileSync(join(fixture, ".fake-cli-fixture"), JSON.stringify({ log: join(home, "prompts.jsonl") }));
const python = join(home, "python");
writeFileSync(
  python,
  `#!/bin/sh
# Stand-in for the endpoint's Python: "serve" runs the fake endpoint on the same port and state folder.
if [ "$2" = serve ]; then
  FAKE_OWNER_PID=${process.pid} exec python3 "${join(root, "tests", "core", "fake_endpoint.py")}" serve --port ${port} --fixture "${fixture}" \\
    --state-dir "$${ENV}_STATE_DIR" --session-root "${join(home, "s")}" --socket-root "${socketRoot}" --exit-idle 600
fi
exit 3
`,
  { mode: 0o755 },
);
const launchAgents = join(home, "LaunchAgents");
process.env[`${ENV}_LAUNCH_AGENTS_DIR`] = launchAgents;
// A stand-in for launchctl: `print` reports the service loaded while the file `loaded` exists, as launchd does while a
// job is loaded, and not loaded otherwise.
const loadedMark = join(home, "loaded");
const launchctl = join(home, "launchctl");
writeFileSync(
  launchctl,
  `#!/bin/sh
[ "$1" = print ] || exit 97
[ -f "${loadedMark}" ] && echo "$2 = {" && echo "}" && exit 0
echo "Could not find service "$2" in domain" >&2
exit 113
`,
  { mode: 0o755 },
);
process.env[`${ENV}_LAUNCHCTL`] = launchctl;
// This file exercises an owner in a throwaway home, even when invoked from a delegated session.
process.env.HOME = home;
delete process.env.PI_DELEGATED_RUN;
process.env[`${ENV}_PORT`] = String(port);
process.env[`${ENV}_STATE_DIR`] = stateNew;
process.env[`${ENV}_PYTHON`] = python;
process.env.PI_CODING_AGENT_DIR = join(home, "agent");
mkdirSync(process.env.PI_CODING_AGENT_DIR, { recursive: true });
const ext = await import("../../extensions/index.ts");
const { endpointEnvironment, GUI_START_LABEL, probe, START_TIMEOUT_MS, STATE_DIR } = await import(
  "../../extensions/endpoint.ts"
);

/** @type {import("node:http").Server[]} */
const standIns = [];

/** A stand-in endpoint of this package on the port, with the given identity; it records drains and then exits.
 * @param {Record<string, unknown>} identity */
async function standIn(identity) {
  /** @type {any[]} */
  const drains = [];
  const server = createHttpServer((request, response) => {
    let body = "";
    request.on("data", (chunk) => {
      body += chunk;
    });
    request.on("end", () => {
      response.setHeader("content-type", "application/json");
      if (request.url === "/status") {
        response.end(
          JSON.stringify({
            package: CONFIG.package,
            protocol: 2,
            pid: 1,
            instance: INSTANCE,
            sessions: [],
            ...identity,
          }),
        );
      } else if (request.url === `/_pi/instance/${INSTANCE}/v1/drain`) {
        drains.push(JSON.parse(body || "{}"));
        response.end(JSON.stringify({ draining: true, protocol: 2, sessions: 0, instance: INSTANCE }), () =>
          server.close(),
        );
        server.closeAllConnections?.();
      } else {
        response.statusCode = 404;
        response.end("{}");
      }
    });
  });
  await new Promise((resolve) => server.listen(port, "127.0.0.1", () => resolve(undefined)));
  standIns.push(server);
  return { drains, server };
}

const mine = { state_dir: stateNew, root: realpathSync(root), code: ext.codeDigest() };

async function stopEndpoint() {
  const initial = await probe();
  if (initial.kind === "ours") {
    try {
      await local.fetch(`http://127.0.0.1:${port}/_pi/instance/${initial.status.instance}/v1/drain`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ protocol: -1 }),
      });
    } catch {}
  }
  while ((await probe()).kind !== "none") {
    await new Promise((r) => setTimeout(r, 50));
  }
}

test("an endpoint using another state folder is left running", async () => {
  const { drains, server } = await standIn({ ...mine, state_dir: stateOld });
  try {
    await assert.rejects(ext.ensureEndpoint(), /state folder/);
    assert.equal(drains.length, 0, "the other endpoint was not asked to exit");
    const status = /** @type {any} */ (await (await local.fetch(`http://127.0.0.1:${port}/status`)).json());
    assert.equal(status.state_dir, stateOld);
    assert.equal(existsSync(stateOld), false, "nothing was written to the other state folder");
  } finally {
    server.closeAllConnections?.();
    server.close();
  }
});

test("the extension's own endpoint is reused without a restart", async () => {
  const first = /** @type {any} */ (await ext.ensureEndpoint());
  const again = /** @type {any} */ (await ext.ensureEndpoint());
  assert.equal(again.pid, first.pid);
  assert.equal(again.instance, first.instance);
});

test("an endpoint of this package run from another package folder is not reused", async () => {
  await stopEndpoint();
  const { drains } = await standIn({ ...mine, root: "/elsewhere/pi-package" });
  /** @type {string[]} */
  const lines = [];
  const started = /** @type {any} */ (await ext.ensureEndpoint((/** @type {string} */ line) => lines.push(line)));
  assert.equal(drains.length, 1);
  assert.match(lines.join("\n"), /package folder/);
  assert.equal(started.root, mine.root);
  await stopEndpoint();
});

test("a service from another checkout is not asked to drain", async () => {
  const { drains, server } = await standIn({ ...mine, root: join(home, "other-checkout"), service: true });
  try {
    await assert.rejects(ext.ensureEndpoint(), /another package folder/);
    assert.deepEqual(drains, []);
  } finally {
    server.closeAllConnections();
    server.close();
  }
});

/** A checkout's service plist, as setup writes it, on the test's port and state folder. Returns its path. */
function servicePlist(checkout = mine.root) {
  mkdirSync(launchAgents, { recursive: true });
  const label = `${CONFIG.package}.endpoint`;
  const plist = join(launchAgents, `${label}.plist`);
  execFileSync("/usr/bin/plutil", ["-convert", "xml1", "-o", plist, "--", "-"], {
    input: JSON.stringify({
      Label: label,
      ProgramArguments: [
        "/usr/bin/python3",
        join(checkout, "endpoint", "endpoint.py"),
        "serve",
        "--port",
        String(port),
        "--state-dir",
        stateNew,
        "--service",
      ],
    }),
  });
  return plist;
}

test("Pi waits for its installed service without taking the start lock", {
  skip: process.platform !== "darwin",
}, async () => {
  const plist = servicePlist();
  writeFileSync(loadedMark, "");
  const lock = join(stateNew, "endpoint.lock");
  writeFileSync(lock, JSON.stringify({ pid: process.pid, start: Math.round(Date.now() / 1000 - process.uptime()) }));
  try {
    const waiting = ext.ensureEndpoint();
    const { server } = await standIn({ ...mine, service: true });
    try {
      assert.equal((await waiting).service, true);
      assert.equal(existsSync(lock), true);
    } finally {
      server.closeAllConnections();
      server.close();
    }
  } finally {
    rmSync(plist);
    rmSync(loadedMark);
    rmSync(lock, { force: true });
  }
});

test("when launchctl cannot be run, Pi waits for the service its plist names and says the job could not be checked", {
  skip: process.platform !== "darwin",
}, async () => {
  await stopEndpoint();
  const plist = servicePlist();
  process.env[`${ENV}_LAUNCHCTL`] = join(home, "no-launchctl");
  try {
    await assert.rejects(
      ext.ensureEndpoint(),
      /service did not answer with this package's code \(0 unanswered status requests; this Pi's event loop was held up for at most \d+ ms at a time\), and whether launchd has it loaded could not be checked: launchctl could not be run \(ENOENT\)/,
    );
  } finally {
    process.env[`${ENV}_LAUNCHCTL`] = launchctl;
    rmSync(plist);
  }
});

test("a loaded service that never answers is named with what each status request got", {
  skip: process.platform !== "darwin",
}, async () => {
  await stopEndpoint();
  const plist = servicePlist();
  writeFileSync(loadedMark, "");
  /** The service's port takes connections and never answers. */
  const held = new Set();
  const silent = createServer((socket) => {
    held.add(socket);
    socket.on("error", () => {});
  });
  await new Promise((resolve) => silent.listen(port, "127.0.0.1", () => resolve(undefined)));
  try {
    await assert.rejects(ext.ensureEndpoint(), (/** @type {any} */ error) => {
      assert.match(
        String(error?.message),
        /service did not answer with this package's code \((\d+) unanswered status requests: \1 got no answer within 0\.8 s; this Pi's event loop was held up for at most \d+ ms at a time\)\. Check it with '?\/.*\/script\/setup'? --check\./,
      );
      return true;
    });
  } finally {
    for (const socket of held) /** @type {any} */ (socket).destroy();
    silent.close();
    rmSync(plist);
    rmSync(loadedMark);
  }
});

test("a launchctl ended by a signal or exiting with another code tells Pi nothing, so Pi starts no endpoint of its own", {
  skip: process.platform !== "darwin",
}, async () => {
  await stopEndpoint();
  const plist = servicePlist();
  const killed = join(home, "killed-launchctl");
  writeFileSync(killed, "#!/bin/sh\nkill -9 $$\n", { mode: 0o755 });
  const failing = join(home, "failing-launchctl");
  writeFileSync(failing, "#!/bin/sh\nexit 1\n", { mode: 0o755 });
  /** Each launchctl is named only while its check starts: Pi reads the variable as it runs launchctl. */
  const attempt = (/** @type {string} */ program) => {
    process.env[`${ENV}_LAUNCHCTL`] = program;
    const message = ext.ensureEndpoint().then(
      (/** @type {any} */ status) => `got an endpoint: service ${status.service}`,
      (/** @type {Error} */ error) => error.message,
    );
    process.env[`${ENV}_LAUNCHCTL`] = launchctl;
    return message;
  };
  try {
    const [byKill, byCode] = await Promise.all([attempt(killed), attempt(failing)]);
    assert.match(byKill, /whether launchd has it loaded could not be checked: launchctl ended by SIGKILL/);
    assert.match(byCode, /whether launchd has it loaded could not be checked: launchctl exited with 1/);
    await assert.rejects(local.fetch(`http://127.0.0.1:${port}/status`), "no endpoint was started beside the service");
  } finally {
    process.env[`${ENV}_LAUNCHCTL`] = launchctl;
    rmSync(plist);
  }
});

test("a launchctl that never answers is stopped at the start limit, and Pi goes by the plist", {
  skip: process.platform !== "darwin",
}, async (t) => {
  await stopEndpoint();
  const plist = servicePlist();
  const hung = join(home, "hung-launchctl");
  const pidFile = join(home, "hung-launchctl.pid");
  writeFileSync(hung, `#!/bin/sh\necho $$ > "${pidFile}"\nexec sleep 600\n`, { mode: 0o755 });
  process.env[`${ENV}_LAUNCHCTL`] = hung;
  try {
    // No service answers: the error names the check that could not finish, stopped at the start limit well before 600 s.
    let started = Date.now();
    await assert.rejects(
      ext.ensureEndpoint(),
      /whether launchd has it loaded could not be checked: launchctl did not answer within Pi's 15-second start limit/,
    );
    const pid = Number(readFileSync(pidFile, "utf8"));
    while (!t.signal.aborted) {
      try {
        process.kill(pid, 0);
      } catch (error) {
        assert.equal(/** @type {{ code?: string }} */ (error).code, "ESRCH");
        break;
      }
      await new Promise((resolve) => setTimeout(resolve, 20));
    }
    assert.ok(!t.signal.aborted, "the launchctl that did not answer was stopped");
    assert.ok(Date.now() - started < START_TIMEOUT_MS + 3000, `took ${Date.now() - started} ms`);
    // The service answers: once the check has run out, Pi uses the service the plist names.
    const { server } = await standIn({ ...mine, service: true });
    try {
      started = Date.now();
      const status = /** @type {any} */ (await ext.ensureEndpoint());
      assert.equal(status.service, true);
      assert.ok(Date.now() - started < START_TIMEOUT_MS + 3000, `took ${Date.now() - started} ms`);
    } finally {
      server.closeAllConnections();
      server.close();
    }
  } finally {
    process.env[`${ENV}_LAUNCHCTL`] = launchctl;
    rmSync(plist);
  }
});

test("Pi keeps running while launchctl answers", { skip: process.platform !== "darwin" }, async () => {
  await stopEndpoint();
  const plist = servicePlist();
  const slow = join(home, "slow-launchctl");
  const ready = join(home, "slow-launchctl-ready");
  const tick = join(home, "slow-launchctl-tick");
  const result = join(home, "slow-launchctl-result");
  // Wait for Pi's event loop to answer the handshake before reporting that launchd has no such job.
  writeFileSync(
    slow,
    `#!/bin/sh
if [ ! -e ${ext.shellQuote(result)} ]; then
  : > ${ext.shellQuote(ready)}
  n=0
  while [ "$n" -lt 100 ]; do
    if [ -e ${ext.shellQuote(tick)} ]; then break; fi
    sleep 0.05
    n=$((n + 1))
  done
  if [ -e ${ext.shellQuote(tick)} ]; then echo async; else echo blocked; fi > ${ext.shellQuote(result)}
fi
exit 113
`,
    { mode: 0o755 },
  );
  process.env[`${ENV}_LAUNCHCTL`] = slow;
  const beat = setInterval(() => {
    if (existsSync(ready)) writeFileSync(tick, "");
  }, 10);
  try {
    const status = /** @type {any} */ (await ext.ensureEndpoint());
    assert.notEqual(status.service, true, "launchd has no job, so Pi started its own endpoint");
    assert.equal(readFileSync(result, "utf8").trim(), "async", "Pi's event loop kept running while launchctl answered");
  } finally {
    clearInterval(beat);
    process.env[`${ENV}_LAUNCHCTL`] = launchctl;
    for (const file of [plist, ready, tick, result]) rmSync(file, { force: true });
    await stopEndpoint();
  }
});

test("Pi starts its endpoint on demand when its service's plist is installed but launchd has not loaded it", {
  skip: process.platform !== "darwin",
}, async () => {
  // What a setup killed between unloading the old job and loading the new one leaves: the plist, and no job.
  await stopEndpoint();
  const plist = servicePlist();
  try {
    const status = /** @type {any} */ (await ext.ensureEndpoint());
    assert.notEqual(status.service, true, "an on-demand endpoint, not the service");
    assert.equal(status.code, mine.code);
  } finally {
    rmSync(plist);
    await stopEndpoint();
  }
});

beforeFolderRemoval(async () => {
  for (const server of standIns) {
    server.closeAllConnections?.();
    server.close();
  }
  await stopEndpoint();
});

/** A copy of the package's endpoint code in a folder of its own, to change one file in. */
function codeCopy() {
  const copy = tempDir("bridge-identity-code-");
  cpSync(join(root, "bridge.json"), join(copy, "bridge.json"));
  for (const name of ["package.json", "package-lock.json", "messages.json"])
    if (existsSync(join(root, name))) cpSync(join(root, name), join(copy, name));
  cpSync(join(root, "endpoint"), join(copy, "endpoint"), {
    recursive: true,
    filter: (path) => !path.includes("__pycache__"),
  });
  writeFileSync(join(copy, "README.md"), "not endpoint code");
  return copy;
}

/** Change one byte of a file. @param {string} path */
function touchByte(path) {
  const bytes = readFileSync(path);
  bytes[bytes.length - 1] = bytes[bytes.length - 1] === 10 ? 32 : 10;
  writeFileSync(path, bytes);
}

test("the code identity covers the connector, the worker and the core, and nothing the endpoint does not run", () => {
  const files = readdirSync(join(root, "endpoint"));
  const changed = [
    ...files.filter((f) => /_connector\.py$/.test(f)).map((f) => join("endpoint", f)),
    ...files.filter((f) => /worker.*\.mjs$/.test(f)).map((f) => join("endpoint", f)),
    join("endpoint", "core", "provider_core.py"),
    "bridge.json",
    "messages.json",
  ];
  assert.ok(changed.length >= 3, changed.join(", "));
  for (const name of changed) {
    const copy = codeCopy();
    const before = ext.codeDigest(copy);
    touchByte(join(copy, name));
    const after = ext.codeDigest(copy);
    assert.notEqual(after, before, name);
    // An endpoint that started from the code before the change is not this Pi's.
    assert.match(String(ext.identityMismatch({ ...mine, code: before }, { ...mine, code: after })), /code/, name);
  }
  const copy = codeCopy();
  const before = ext.codeDigest(copy);
  touchByte(join(copy, "README.md"));
  assert.equal(ext.codeDigest(copy), before, "a file the endpoint does not run");
});

test("the extension and the endpoint compute the same code identity from the same files", () => {
  const script =
    "import sys; sys.path.insert(0, sys.argv[1]); import provider_core; from pathlib import Path;" +
    " print(provider_core.code_digest(Path(sys.argv[2])))";
  const pythonDigest = (/** @type {string} */ folder) =>
    execFileSync("python3", ["-B", "-c", script, join(root, "endpoint", "core"), folder], {
      encoding: "utf8",
    }).trim();
  const copy = codeCopy();
  for (const folder of [root, copy]) {
    assert.equal(ext.codeDigest(folder), pythonDigest(folder), folder);
  }
  const beforeNode = ext.codeDigest(copy);
  const beforePy = pythonDigest(copy);
  touchByte(join(copy, "messages.json"));
  const afterNode = ext.codeDigest(copy);
  const afterPy = pythonDigest(copy);
  assert.notEqual(afterNode, beforeNode, "messages.json moves codeDigest");
  assert.notEqual(afterPy, beforePy, "messages.json moves code_digest");
  assert.equal(afterNode, afterPy, "messages.json digest parity");
});

/** A copy of the package whose extension is loaded, and then changed on disk as an update changes it under an open Pi.
 * @param {string} name */
async function outdatedSession(name) {
  const copy = realpathSync(tempDir(`bridge-${name}-`));
  for (const file of [
    "bridge.json",
    "package.json",
    "package-lock.json",
    "messages.json",
    "extensions/endpoint.ts",
    "extensions/local-request.ts",
  ])
    cpSync(join(root, file), join(copy, file));
  const session = await import(pathToFileURL(join(copy, "extensions", "endpoint.ts")).href);
  const source = join(copy, "extensions", "endpoint.ts");
  writeFileSync(
    source,
    `${readFileSync(source, "utf8")}\n// The updated extension computes the code identity in another way.\n`,
  );
  return { session, identity: { state_dir: stateNew, root: copy, code: "an identity this session cannot compute" } };
}

test("a session older than the installed extension uses the running endpoint and never asks it to drain", async () => {
  await stopEndpoint();
  const { session, identity } = await outdatedSession("outdated");
  const { drains, server } = await standIn(identity);
  try {
    for (let request = 0; request < 3; request++) assert.equal((await session.ensureEndpoint()).code, identity.code);
    assert.deepEqual(drains, []);
  } finally {
    server.closeAllConnections();
    server.close();
  }
});

test("a session older than the installed extension asks for a reload when the endpoint speaks another protocol", async () => {
  await stopEndpoint();
  const { session, identity } = await outdatedSession("protocol");
  const { drains, server } = await standIn({ ...identity, protocol: 3 });
  try {
    await assert.rejects(session.ensureEndpoint(), /\/reload/);
    assert.deepEqual(drains, []);
  } finally {
    server.closeAllConnections();
    server.close();
  }
});

test("a session older than the installed extension never asks its service to drain", {
  skip: process.platform !== "darwin",
}, async () => {
  await stopEndpoint();
  const { session, identity } = await outdatedSession("service");
  const plist = servicePlist(identity.root);
  writeFileSync(loadedMark, "");
  const { drains, server } = await standIn({ ...identity, protocol: 3, service: true });
  try {
    await assert.rejects(session.ensureEndpoint(), /\/reload/);
    assert.deepEqual(drains, []);
  } finally {
    server.closeAllConnections();
    server.close();
    rmSync(plist);
    rmSync(loadedMark);
  }
});

test("a conversation in progress keeps the endpoint it started on after an update; a new one waits for it to finish", async () => {
  await stopEndpoint();
  let drains = 0;
  const requested = Symbol("drain request");
  let drained = () => {};
  const drainSeen = new Promise((resolve) => {
    drained = () => resolve(requested);
  });
  const server = createHttpServer((request, response) => {
    request.resume();
    request.on("end", () => {
      response.setHeader("content-type", "application/json");
      if (request.url === `/_pi/instance/${INSTANCE}/v1/drain`) {
        drains++;
        response.end(JSON.stringify({ draining: true, protocol: 2, sessions: 3, instance: INSTANCE }), drained);
        return;
      }
      response.end(
        JSON.stringify({
          package: CONFIG.package,
          protocol: 2,
          pid: 4242,
          instance: INSTANCE,
          draining: drains !== 0,
          sessions: [
            { conversation: "tool", state: "held" },
            { conversation: "idle-one", state: "idle" },
            { conversation: "idle-two", state: "idle" },
          ],
          ...mine,
          code: "old",
        }),
      );
    });
  });
  standIns.push(server);
  await new Promise((resolve) => server.listen(port, "127.0.0.1", () => resolve(undefined)));
  try {
    const bound = { pid: 4242, instance: INSTANCE, conversation: "tool" };
    const fresh = ext.ensureEndpoint();
    // If startup finishes first, report its error or unexpected status instead of waiting for an absent drain.
    const first = await Promise.race([drainSeen, fresh]);
    assert.equal(first, requested, `startup returned before the drain request: ${JSON.stringify(first)}`);
    assert.equal(await ext.ensureEndpoint(() => {}, bound).then((status) => status.pid), 4242);
    const oldWindows = ["idle-one", "idle-two"].map((conversation) =>
      ext.ensureEndpoint(() => {}, { ...bound, conversation }).catch((error) => error),
    );
    // Finish the held tool turn without closing either window. Its old endpoint exits, not the windows.
    server.close();
    server.closeAllConnections();
    const targets = await Promise.all([fresh, ...oldWindows]);
    for (const target of targets) {
      assert.ok(!(target instanceof Error), String(target));
      assert.notEqual(target.pid, 4242);
      assert.equal(target.code, mine.code);
    }
    assert.equal(new Set(targets.map((status) => status.pid)).size, 1);
    assert.equal(drains, 1);
  } finally {
    if (server.listening) server.close();
    server.closeAllConnections();
  }
});

test("a real drain finishes held work and serves new and idle windows on the same replacement", async () => {
  await stopEndpoint();
  const old = await ext.ensureEndpoint();
  const origin = `http://127.0.0.1:${port}`;
  const tools = [{ name: "read", input_schema: { type: "object", properties: { path: { type: "string" } } } }];
  const user = (/** @type {string} */ content) => ({ role: "user", content });
  const post = (
    /** @type {typeof old} */ target,
    /** @type {string} */ path,
    /** @type {object} */ body,
    /** @type {Record<string, string>} */ headers = {},
  ) =>
    local.fetch(`${origin}/_pi/instance/${target.instance}${path}`, {
      method: "POST",
      headers: { "content-type": "application/json", ...headers },
      body: JSON.stringify(body),
    });
  const send = async (
    /** @type {typeof old} */ target,
    /** @type {string} */ conversation,
    /** @type {number} */ generation,
    /** @type {object[]} */ messages,
  ) => {
    const response = await post(
      target,
      "/v1/messages",
      { model: "fake-model", stream: true, messages, tools },
      {
        "x-pi-extension": "1",
        "x-pi-conversation": conversation,
        "x-pi-generation": String(generation),
      },
    );
    const text = await response.text();
    assert.equal(response.status, 200, text);
    return text
      .split("\n")
      .filter((line) => line.startsWith("data: "))
      .map((line) => JSON.parse(line.slice(6)));
  };
  const idle = ["first-window", "second-window"];
  for (const window of idle) await send(old, window, 1, [user("CMD:ECHO")]);
  const command = user('CMD:TOOL read {"path":"test"}');
  const offered = await send(old, "held", 1, [command]);
  const tool = offered.find((event) => event.content_block?.type === "tool_use").content_block;
  const response = /** @type {{draining?: boolean}} */ (await (await post(old, "/v1/drain", { protocol: -1 })).json());
  assert.equal(response.draining, true);
  assert.ok(old.instance && old.pid);
  const prior = { pid: old.pid, instance: old.instance };
  const pending = Promise.all([
    ext.ensureEndpoint(),
    ...idle.map((conversation) => ext.ensureEndpoint(() => {}, { ...prior, conversation })),
  ]);
  // Attach a rejection handler while finishing the original tool call so the red case cannot leak a promise.
  void pending.catch(() => {});
  const kept = await ext.ensureEndpoint(() => {}, { ...prior, conversation: "held" });
  assert.equal(kept.instance, old.instance);
  const reply = await send(kept, "held", 2, [
    command,
    { role: "assistant", content: [{ ...tool, input: { path: "test" } }] },
    { role: "user", content: [{ type: "tool_result", tool_use_id: tool.id, content: "saved result" }] },
  ]);
  assert.ok(reply.some((event) => event.delta?.text === "GOT:saved result"));
  const [fresh, ...rejoined] = await pending;
  assert.notEqual(fresh.instance, old.instance);
  const latest = user("CMD:ECHO");
  const hasEcho = (/** @type {any[]} */ events) => events.some((event) => event.delta?.text === "ECHO");
  assert.ok(hasEcho(await send(fresh, "new-window", 1, [latest])));
  for (const [index, window] of idle.entries()) {
    assert.equal(rejoined[index].instance, fresh.instance);
    assert.ok(
      hasEcho(
        await send(rejoined[index], window, 2, [
          latest,
          { role: "assistant", content: [{ type: "text", text: "ECHO" }] },
          latest,
        ]),
      ),
    );
  }
});

test("a locked-Keychain session launches in gui/<uid> and replaces locked endpoints without falling back", async (t) => {
  if (process.platform !== "darwin") return;
  await stopEndpoint();
  const keychain = join(home, "Library", "Keychains", "login.keychain-db");
  mkdirSync(dirname(keychain), { recursive: true });
  writeFileSync(keychain, "");
  const openSecurity = join(home, "security-open");
  writeFileSync(openSecurity, '#!/bin/sh\necho "Keychain no-timeout"\nexit 0\n', { mode: 0o755 });
  const lockedSecurity = join(home, "security-locked");
  const probeReady = join(home, "security-ready");
  const probeTick = join(home, "security-tick");
  const probeResult = join(home, "security-result");
  writeFileSync(
    lockedSecurity,
    `#!/bin/sh
if [ ! -e '${probeResult}' ]; then
  touch '${probeReady}'
  n=0
  while [ "$n" -lt 100 ]; do
    if [ -e '${probeTick}' ]; then break; fi
    sleep 0.05
    n=$((n + 1))
  done
  if [ -e '${probeTick}' ]; then echo async; else echo blocked; fi > '${probeResult}'
fi
echo "security: SecKeychainCopySettings: User interaction is not allowed." >&2
exit 36
`,
    { mode: 0o755 },
  );
  const launchLog = join(home, "launchctl.log");
  const savedPlist = join(home, "saved-gui.json");
  const modeFile = join(home, "launchctl-mode");
  const jobs = join(home, "gui-jobs");
  mkdirSync(jobs);
  const fakeLaunchctl = join(home, "fake-launchctl");
  writeFileSync(
    fakeLaunchctl,
    `#!/bin/sh
# The supervisor times launchctl itself. For a job query or unload, read the fixture's
# published pid directly instead of paying for another Python startup under load.
printf '%s\\n' "$*" >> ${ext.shellQuote(launchLog)}
case "$1" in
  print|bootout)
    marker=${ext.shellQuote(jobs)}/"\${2##*/}"
    [ -f "$marker" ] || exit 113
    read -r pid < "$marker" || exit 113
    if [ "$1" = print ]; then
      printf '\\tstate = running\\n\\tpid = %s\\n' "$pid"
      exit 0
    fi
    mode=$(/bin/cat ${ext.shellQuote(modeFile)})
    if [ "$mode" = bootout-fail ]; then
      echo 'Bootout refused by fixture' >&2
      exit 5
    fi
    /bin/rm "$marker" || exit 113
    kill -KILL -- "-$pid" 2>/dev/null || :
    exit 0 ;;
  bootstrap) ;;
  *) exit 113 ;;
esac
exec /usr/bin/python3 - "$@" <<'PY'
import json, os, subprocess, sys, time
saved_path = ${JSON.stringify(savedPlist)}
mode_path = ${JSON.stringify(modeFile)}
jobs = ${JSON.stringify(jobs)}
open_sec = ${JSON.stringify(openSecurity)}
locked_sec = ${JSON.stringify(lockedSecurity)}
env_sec_key = ${JSON.stringify(`${ENV}_SECURITY`)}
mode = open(mode_path, encoding="utf-8").read().strip()
plist_path = sys.argv[3]
out = subprocess.check_output(["/usr/bin/plutil", "-convert", "json", "-o", "-", "--", plist_path], text=True)
with open(saved_path, "w", encoding="utf-8") as fh:
    fh.write(out)
if mode == "fail":
    sys.stderr.write("Bootstrap failed: 5: Input/output error\\n")
    sys.exit(5)
job = json.loads(out)
if mode == "vanished":
    sys.exit(0)
argv = job["ProgramArguments"]
if mode in ("child-exit", "child-signal"):
    # Run the real desktop wrapper with an endpoint that stops before it can log or listen.
    child = "raise SystemExit(37)" if mode == "child-exit" else "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"
    argv = argv[:argv.index("--desktop-job") + 4] + [sys.executable, "-B", "-c", child]
child_env = dict(os.environ)
child_env.update(job.get("EnvironmentVariables", {}))
child_env[env_sec_key] = locked_sec if mode in ("still-locked", "bootout-fail") else open_sec
log_out = open(job["StandardErrorPath"], "ab")
proc = subprocess.Popen(
    argv,
    cwd=job.get("WorkingDirectory"),
    env=child_env,
    stdin=subprocess.DEVNULL,
    stdout=log_out,
    stderr=log_out,
    start_new_session=True,
)
marker = os.path.join(jobs, job["Label"])
staged = os.path.join(os.path.dirname(jobs), job["Label"] + ".tmp")
with open(staged, "w", encoding="utf-8") as fh:
    fh.write(str(proc.pid) + "\\n")
os.replace(staged, marker)
if mode == "break-plist":
    os.unlink(plist_path)
    os.mkdir(plist_path)
if mode == "delay":
    # The test releases bootstrap after the caller exits, not after an assumed scheduling delay.
    while open(mode_path, encoding="utf-8").read().strip() == "delay":
        time.sleep(0.02)
if mode == "timeout":
    time.sleep(${(START_TIMEOUT_MS + 1000) / 1000})
PY
`,
    { mode: 0o755 },
  );

  const prevSecurity = process.env[`${ENV}_SECURITY`];
  const prevSignIn = process.env[`${ENV}_SIGN_IN_FILES`];
  const prevLaunchctl = process.env[`${ENV}_LAUNCHCTL`];
  const guiDomain = `gui/${process.getuid?.() ?? 0}`;
  const lastJob = () => JSON.parse(readFileSync(savedPlist, "utf8"));
  const waitFor = async (/** @type {() => boolean | Promise<boolean>} */ reached) => {
    while (!(await reached())) {
      assert.ok(!t.signal.aborted, "fixture did not reach the expected desktop job state");
      await new Promise((resolve) => setTimeout(resolve, 20));
    }
  };
  const unloadFixtureJobs = () => {
    writeFileSync(modeFile, "start");
    for (const label of readdirSync(jobs)) {
      try {
        execFileSync(fakeLaunchctl, ["bootout", `${guiDomain}/${label}`]);
      } catch (error) {
        if (/** @type {{ status?: number }} */ (error).status !== 113) throw error;
      }
    }
  };
  try {
    process.env[`${ENV}_SIGN_IN_FILES`] = "";
    process.env[`${ENV}_LAUNCHCTL`] = fakeLaunchctl;
    process.env[`${ENV}_SECURITY`] = lockedSecurity;

    // 1. Locked session (SSH) with no running endpoint launches in gui/<uid> and gets keychain_locked: false.
    writeFileSync(modeFile, "start");
    writeFileSync(launchLog, "");
    const tick = setInterval(() => {
      if (existsSync(probeReady)) writeFileSync(probeTick, "");
    }, 10);
    try {
      const started = await ext.ensureEndpoint();
      await t.test("a Keychain probe does not block Pi's event loop", () => {
        assert.equal(readFileSync(probeResult, "utf8").trim(), "async");
      });
      assert.equal(started.keychain_locked, false);
      const calls = readFileSync(launchLog, "utf8").trim().split("\n");
      const job = JSON.parse(readFileSync(savedPlist, "utf8"));
      await t.test("bootstrap does not unload a job from a previous start", () => {
        assert.ok(calls.some((line) => line.startsWith(`bootstrap gui/${process.getuid?.() ?? 0} `)));
        assert.ok(!calls.some((line) => line.startsWith("bootout ")), calls.join("\n"));
        assert.ok(job.Label.startsWith(`${GUI_START_LABEL}.`), job.Label);
      });
      assert.equal(job.RunAtLoad, true);
      assert.equal(job.KeepAlive, false);
      assert.equal(job.ProcessType, "Interactive");
      assert.ok(Array.isArray(job.ProgramArguments) && job.ProgramArguments.includes("--exit-idle"));
      assert.equal(existsSync(join(STATE_DIR, `${job.Label}.plist`)), false);
      assert.equal(existsSync(join(STATE_DIR, job.Label)), false);
    } finally {
      clearInterval(tick);
      await stopEndpoint();
      await waitFor(() => readdirSync(jobs).length === 0);
    }

    // 2. Locked session (SSH) reuses a desktop endpoint (keychain_locked: false) without draining or calling launchctl.
    writeFileSync(launchLog, "");
    const desktop = await standIn({ ...mine, keychain_locked: false });
    try {
      const reused = await ext.ensureEndpoint();
      assert.equal(reused.instance, INSTANCE);
      assert.equal(desktop.drains.length, 0);
      assert.equal(readFileSync(launchLog, "utf8"), "");
    } finally {
      desktop.server.closeAllConnections?.();
      desktop.server.close();
    }

    // 3. Locked session (SSH) drains a stale keychain_locked: true endpoint and replaces it in gui/<uid>.
    writeFileSync(modeFile, "start");
    writeFileSync(launchLog, "");
    const staleLocked = await standIn({ ...mine, keychain_locked: true });
    try {
      const replaced = await ext.ensureEndpoint();
      assert.equal(staleLocked.drains.length, 1);
      assert.equal(staleLocked.drains[0].protocol, -1);
      assert.notEqual(replaced.instance, INSTANCE);
      assert.equal(replaced.keychain_locked, false);
    } finally {
      staleLocked.server.closeAllConnections?.();
      staleLocked.server.close();
      await stopEndpoint();
    }

    // 4. Locked session fails cleanly without spawning in the SSH session when launchctl bootstrap fails.
    writeFileSync(modeFile, "fail");
    await assert.rejects(() => ext.ensureEndpoint(), /Bootstrap failed: 5: Input\/output error/);
    assert.equal((await probe()).kind, "none");

    for (const [mode, diagnostic] of /** @type {const} */ ([
      ["child-exit", /exit status\D+37/i],
      ["child-signal", /signal\D+15/i],
      ["vanished", /without an exit status|no exit status/i],
    ])) {
      await t.test(`a desktop start reports ${mode} without using the shared log`, async () => {
        const log = join(STATE_DIR, "endpoint.log");
        writeFileSync(log, "");
        writeFileSync(modeFile, mode);
        try {
          await assert.rejects(() => ext.ensureEndpoint(), diagnostic);
          assert.equal(readFileSync(log, "utf8"), "");
          assert.equal((await probe()).kind, "none");
        } finally {
          unloadFixtureJobs();
        }
      });
    }

    // 5. Locked session boots out and fails cleanly when the gui/<uid> endpoint still reports keychain_locked: true.
    writeFileSync(modeFile, "still-locked");
    writeFileSync(launchLog, "");
    await assert.rejects(() => ext.ensureEndpoint());
    await t.test("a failed start unloads its own job after bootstrap", async () => {
      const calls = readFileSync(launchLog, "utf8").trim().split("\n");
      const job = JSON.parse(readFileSync(savedPlist, "utf8"));
      const mounted = calls.findIndex((line) => line.startsWith("bootstrap "));
      assert.ok(
        mounted >= 0 && calls.slice(mounted + 1).includes(`bootout gui/${process.getuid?.() ?? 0}/${job.Label}`),
        calls.join("\n"),
      );
      assert.equal(existsSync(join(jobs, job.Label)), false);
      assert.equal((await probe()).kind, "none");
    });
    await stopEndpoint();

    await t.test("failed bootstrap unloads the job launchd already created", async () => {
      writeFileSync(modeFile, "timeout");
      try {
        await assert.rejects(() => ext.ensureEndpoint(), /timed out|did not answer/);
        assert.equal(existsSync(join(jobs, lastJob().Label)), false);
        assert.equal((await probe()).kind, "none");
      } finally {
        unloadFixtureJobs();
        await stopEndpoint();
      }
    });

    await t.test("plist cleanup cannot leave an unowned job", async () => {
      writeFileSync(modeFile, "break-plist");
      try {
        const started = await ext.ensureEndpoint();
        const job = lastJob();
        assert.ok(started.pid);
        assert.equal(existsSync(join(STATE_DIR, job.Label)), false);
        assert.equal(existsSync(join(STATE_DIR, `${job.Label}.plist`)), false);
      } finally {
        unloadFixtureJobs();
        await stopEndpoint();
        rmSync(join(STATE_DIR, `${lastJob().Label}.plist`), { force: true, recursive: true });
      }
    });

    await t.test("a desktop readiness reply after the deadline is not accepted", async () => {
      writeFileSync(modeFile, "start");
      const fetchNow = local.fetch;
      const now = Date.now;
      let expired = false;
      local.fetch = async (...args) => {
        const response = await fetchNow(...args);
        if (response.ok && String(args[0]).endsWith("/status") && readdirSync(jobs).length) {
          expired = true;
          Date.now = () => now() + START_TIMEOUT_MS * 2;
        }
        return response;
      };
      try {
        await assert.rejects(() => ext.ensureEndpoint(), /did not start within/);
        assert.equal(expired, true);
        assert.equal(existsSync(join(jobs, lastJob().Label)), false);
      } finally {
        local.fetch = fetchNow;
        Date.now = now;
        unloadFixtureJobs();
        await stopEndpoint();
      }
    });

    await t.test("an unconfirmed unload is reported instead of silently leaving a job", async () => {
      writeFileSync(modeFile, "bootout-fail");
      try {
        await assert.rejects(() => ext.ensureEndpoint(), /cleanup not confirmed: Bootout refused by fixture/);
      } finally {
        unloadFixtureJobs();
        await stopEndpoint();
      }
    });

    await t.test("the start lock protects cleanup after the caller exits before handoff", async () => {
      writeFileSync(modeFile, "delay");
      const code = `const { ensureEndpoint } = await import(${JSON.stringify(join(root, "extensions", "endpoint.ts"))}); await ensureEndpoint();`;
      const caller = spawn(process.execPath, ["--experimental-strip-types", "--input-type=module", "-e", code], {
        env: process.env,
        stdio: "ignore",
      });
      const done = new Promise((resolve) => caller.once("exit", resolve));
      try {
        await waitFor(() => readdirSync(jobs).length > 0);
        const name = readdirSync(jobs)[0];
        const lock = join(STATE_DIR, "endpoint.lock");
        const held = JSON.parse(readFileSync(lock, "utf8"));
        caller.kill("SIGKILL");
        await done;
        writeFileSync(modeFile, "start");
        assert.equal(held.pid, caller.pid);
        assert.ok(held.supervisors?.length > 0, "the start lock has no cleanup supervisor");
        await waitFor(() => !existsSync(join(jobs, name)));
        // The fixture removes the job entry before the killed endpoint has released its socket.
        await waitFor(async () => (await probe()).kind === "none");
        const replacement = await ext.ensureEndpoint();
        assert.ok(replacement.pid);
      } finally {
        caller.kill("SIGKILL");
        await done;
        unloadFixtureJobs();
        await stopEndpoint();
      }
    });

    await t.test("a desktop replacement leaves the prior job alive to finish a held turn", async () => {
      writeFileSync(modeFile, "start");
      try {
        const old = await ext.ensureEndpoint();
        const firstJob = lastJob().Label;
        const post = (/** @type {string} */ path, /** @type {object} */ body, headers = {}) =>
          local.fetch(`http://127.0.0.1:${port}/_pi/instance/${old.instance}${path}`, {
            method: "POST",
            headers: { "content-type": "application/json", ...headers },
            body: JSON.stringify(body),
          });
        const tools = [{ name: "read", input_schema: { type: "object", properties: { path: { type: "string" } } } }];
        const send = async (/** @type {number} */ generation, /** @type {object[]} */ messages) => {
          const response = await post(
            "/v1/messages",
            { model: "fake-model", stream: true, messages, tools },
            {
              "x-pi-extension": "1",
              "x-pi-conversation": "gui-held",
              "x-pi-generation": String(generation),
            },
          );
          const text = await response.text();
          assert.equal(response.status, 200, text);
          return text
            .split("\n")
            .filter((line) => line.startsWith("data: "))
            .map((line) => JSON.parse(line.slice(6)));
        };
        const command = { role: "user", content: 'CMD:TOOL read {"path":"test"}' };
        const offered = await send(1, [command]);
        const tool = offered.find((event) => event.content_block?.type === "tool_use")?.content_block;
        assert.ok(tool, "the first endpoint is holding a tool result");
        const drained = await post("/v1/drain", { protocol: -1, release_port: true });
        assert.equal(/** @type {{ draining: boolean }} */ (await drained.json()).draining, true);
        const fresh = await ext.ensureEndpoint();
        assert.notEqual(fresh.instance, old.instance);
        assert.notEqual(lastJob().Label, firstJob);
        assert.ok(existsSync(join(jobs, firstJob)), "replacement unloaded the old job before its turn finished");
        const finished = await send(2, [
          command,
          { role: "assistant", content: [{ ...tool, input: { path: "test" } }] },
          { role: "user", content: [{ type: "tool_result", tool_use_id: tool.id, content: "desktop result" }] },
        ]);
        assert.ok(finished.some((event) => event.delta?.text === "GOT:desktop result"));
        await waitFor(() => !existsSync(join(jobs, firstJob)));
      } finally {
        unloadFixtureJobs();
        await stopEndpoint();
      }
    });

    // 6. Desktop session (unlocked Keychain) drains and replaces an endpoint started with keychain_locked: true directly.
    process.env[`${ENV}_SECURITY`] = openSecurity;
    writeFileSync(launchLog, "");
    const sshEndpoint = await standIn({ ...mine, keychain_locked: true });
    try {
      const replaced = await ext.ensureEndpoint();
      assert.equal(sshEndpoint.drains.length, 1);
      assert.equal(sshEndpoint.drains[0].protocol, -1);
      assert.notEqual(replaced.instance, INSTANCE);
      assert.equal(replaced.keychain_locked, false);
      assert.equal(readFileSync(launchLog, "utf8"), "");
    } finally {
      sshEndpoint.server.closeAllConnections?.();
      sshEndpoint.server.close();
      await stopEndpoint();
    }

    // 7. Relative SECURITY and SIGN_IN_FILES paths are resolved once in endpointEnvironment.
    const resolved = endpointEnvironment({
      ...process.env,
      [`${ENV}_SECURITY`]: "./bin/security-check",
      [`${ENV}_SIGN_IN_FILES`]: "~/auth.json:./local.json",
    });
    assert.equal(resolved[`${ENV}_SECURITY`], join(process.cwd(), "bin", "security-check"));
    assert.equal(resolved[`${ENV}_SIGN_IN_FILES`], `${join(home, "auth.json")}:${join(process.cwd(), "local.json")}`);
  } finally {
    unloadFixtureJobs();
    if (prevSecurity === undefined) delete process.env[`${ENV}_SECURITY`];
    else process.env[`${ENV}_SECURITY`] = prevSecurity;
    if (prevSignIn === undefined) delete process.env[`${ENV}_SIGN_IN_FILES`];
    else process.env[`${ENV}_SIGN_IN_FILES`] = prevSignIn;
    if (prevLaunchctl === undefined) delete process.env[`${ENV}_LAUNCHCTL`];
    else process.env[`${ENV}_LAUNCHCTL`] = prevLaunchctl;
    for (const f of [keychain, launchLog, savedPlist, modeFile, fakeLaunchctl, openSecurity, lockedSecurity])
      rmSync(f, { force: true });
  }
});
