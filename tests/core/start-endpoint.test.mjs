// `script/setup --start-endpoint` starts the endpoint when none runs and returns once it answers, returns at once when
// this package's own endpoint already answers, and exits non-zero with the reason when it cannot start one. It uses
// the port, state folder and settings the extension uses, and ignores the delegated-run marker: it is run where the
// endpoint may be started. With no saved model list, it saves one, so a delegated run has models to offer. The
// endpoint it starts is the real one (endpoint.py serve), which must outlive the command. A stand-in Python records
// each call and answers the model-list refresh; a stand-in CLI stands in for the real one, which nothing here runs.
// Each case has its own port and state folder. Shared core.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { createServer as createNetServer } from "node:net";
import { homedir } from "node:os";
import { dirname, join, resolve as resolvePath } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { local } from "../../extensions/local-request.ts";
import { beforeFolderRemoval, listMatchingPids, parentPid, stopProcess, tempDir } from "./temp-dir.mjs";

const root = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const CONFIG = JSON.parse(readFileSync(join(root, "bridge.json"), "utf8"));
const ENV = CONFIG.envPrefix;

/** A free port. @returns {Promise<number>} */
const freePort = () =>
  new Promise((resolve) => {
    const probe = createNetServer();
    probe.listen(0, "127.0.0.1", () => {
      const address = probe.address();
      probe.close(() => resolve(typeof address === "object" && address ? address.port : 0));
    });
  });

const home = tempDir("bridge-start-command-");
const state = join(home, "state");
const calls = join(home, "calls");
const catalog = join(state, "catalog", `${CONFIG.provider}.json`);
const savedList = JSON.stringify({
  schema: `${CONFIG.schemaPrefix}.catalog.v1`,
  provider: CONFIG.provider,
  models: [{ id: "model-a", name: "model-a", contextWindow: 100_000, maxTokens: 1000 }],
});
const realPython = existsSync("/usr/bin/python3") ? "/usr/bin/python3" : "python3";
// The endpoint's Python: each call is recorded; "models --refresh" saves a model list as the CLI's answer would, and
// everything else (serve) runs in the real Python.
const python = join(home, "python");
writeFileSync(
  python,
  `#!/bin/sh
echo "$2" >> "${calls}"
if [ "$2" = models ]; then
  mkdir -p "${dirname(catalog)}"
  printf '%s' '${savedList}' > "${catalog}"
  exit 0
fi
exec "${realPython}" "$@"
`,
  { mode: 0o755 },
);
const cli = join(home, "cli");
writeFileSync(
  cli,
  `#!/bin/sh
echo "cli $*" >> "${calls}"
exit 97
`,
  { mode: 0o755 },
);
const endpointTemp = join(home, "tmp");
mkdirSync(endpointTemp);
const launchAgents = join(home, "LaunchAgents");
mkdirSync(launchAgents);
// Pi lists this checkout as installed: the start command starts an endpoint only for an installed package.
mkdirSync(join(home, "bin"));
writeFileSync(
  join(home, "bin", "pi"),
  `#!/bin/sh\ncase "$1" in --version) echo 1.5.0 ;; list) echo "  ${root}" ;; esac\n`,
  {
    mode: 0o755,
  },
);
const port = await freePort();
/**
 * Environment for a start command run, isolated from the host's LaunchAgents folder.
 * @param {Record<string, string>} [extra]
 * @returns {NodeJS.ProcessEnv}
 */
function startCommandEnv(extra = {}) {
  return {
    ...process.env,
    PATH: `${join(home, "bin")}:${process.env.PATH}`,
    [`${ENV}_PORT`]: String(port),
    [`${ENV}_STATE_DIR`]: state,
    [`${ENV}_PYTHON`]: python,
    [`${ENV}_${String(CONFIG.cli).toUpperCase()}`]: cli,
    [`${ENV}_LAUNCH_AGENTS_DIR`]: launchAgents,
    PI_CODING_AGENT_DIR: join(home, "agent"),
    TMPDIR: endpointTemp,
    ...extra,
  };
}

/**
 * Runs the start command as a person or another program would.
 * @param {Record<string, string>} extra
 * @returns {Promise<{ status: number | null, stdout: string, stderr: string, pid: number | undefined }>}
 */
function startCommand(extra = {}) {
  return new Promise((resolve) => {
    const child = spawn(join(root, "script", "setup"), ["--start-endpoint"], {
      env: startCommandEnv(extra),
      stdio: ["ignore", "pipe", "pipe"],
    });
    let stdout = "";
    let stderr = "";
    child.stdout.on("data", (chunk) => {
      stdout += chunk;
    });
    child.stderr.on("data", (chunk) => {
      stderr += chunk;
    });
    child.on("exit", (status) => resolve({ status, stdout, stderr, pid: child.pid }));
  });
}

/** How many times the stand-in Python was asked for `command` (serve, models). @param {string} command */
const count = (command) =>
  (existsSync(calls) ? readFileSync(calls, "utf8").split("\n") : []).filter((line) => line === command).length;
/** The parent of process `pid`, or null when it is not running. @param {number} pid */
const parentOf = (pid) => parentPid(pid);

// The endpoint a test started outlives the command that started it. Stop it, and every process in its group, and wait
// until none runs, before the file's folders are removed.
beforeFolderRemoval(async () => {
  for (const pid of listMatchingPids(`serve --port ${port} `)) {
    await stopProcess(pid, "the endpoint");
  }
});

test("with none running, it starts the real endpoint, saves a model list, and the endpoint outlives the command", async () => {
  const run = await startCommand({ PI_DELEGATED_RUN: "1" });
  assert.equal(run.status, 0, run.stderr);
  assert.equal(count("serve"), 1);
  assert.equal(count("models"), 1, "the missing model list was refreshed");
  assert.equal(readFileSync(catalog, "utf8"), savedList);
  assert.ok(run.stdout.includes(String(port)), run.stdout);
  const status = /** @type {any} */ (await (await local.fetch(`http://127.0.0.1:${port}/status`)).json());
  assert.equal(status.package, CONFIG.package);
  // The command has exited. Wait until the system has handed the endpoint to a new parent, the moment an endpoint
  // that followed its starter would stop, then ask it again: the same process answers.
  for (let parent = parentOf(status.pid); parent === run.pid; parent = parentOf(status.pid)) {
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  assert.notEqual(parentOf(status.pid), null, "the endpoint is still running");
  const again = /** @type {any} */ (await (await local.fetch(`http://127.0.0.1:${port}/status`)).json());
  assert.equal(again.pid, status.pid);
  // It runs as the real endpoint, not a test fixture: only a fixture endpoint follows the process that started it.
  const log = readFileSync(join(state, "endpoint.log"), "utf8");
  assert.match(log, /listening on 127\.0\.0\.1:\d+ \(subscription\)/);
  assert.doesNotMatch(log, /has gone/);
});

test("with this package's endpoint already running, it returns at once and starts nothing", async () => {
  const run = await startCommand();
  assert.equal(run.status, 0, run.stderr);
  assert.equal(count("serve"), 1, "no second endpoint");
  assert.equal(count("models"), 1, "a saved model list is not refreshed again");
  assert.match(run.stdout, /already/);
});

test("when it cannot start one, it exits non-zero with the reason", async (t) => {
  const busy = await freePort();
  const foreign = createServer((_request, response) => response.end(JSON.stringify({ hello: "world" })));
  await new Promise((resolve) => foreign.listen(busy, "127.0.0.1", () => resolve(undefined)));
  t.after(() => {
    foreign.closeAllConnections?.();
    foreign.close();
  });
  const run = await startCommand({ [`${ENV}_PORT`]: String(busy) });
  assert.notEqual(run.status, 0);
  assert.match(run.stderr, new RegExp(`port ${busy} is in use`));
  assert.equal(count("serve"), 1, "nothing started");
});

test("startCommand isolates LAUNCH_AGENTS_DIR from the host LaunchAgents folder", () => {
  const configured = startCommandEnv()[`${ENV}_LAUNCH_AGENTS_DIR`];
  assert.ok(configured && configured.trim().length > 0, `${ENV}_LAUNCH_AGENTS_DIR must be set`);
  assert.equal(resolvePath(configured), resolvePath(launchAgents));
  assert.notEqual(resolvePath(configured), resolvePath(join(homedir(), "Library", "LaunchAgents")));
});

test("nothing here ran the CLI", () => {
  assert.deepEqual(
    (existsSync(calls) ? readFileSync(calls, "utf8") : "").split("\n").filter((line) => line.startsWith("cli ")),
    [],
  );
});
