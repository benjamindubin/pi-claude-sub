// A relative path in an environment variable means that path from the folder the person ran Pi or the command in,
// for the extension and for every setup command alike: script/setup runs where it was started, never in the package
// folder. Run from a folder that is not the package folder, with relative values for the state folder, the saved
// model list's folder, the agent folder and the endpoint's Python, `script/setup --start-endpoint` and
// `script/setup --check` name the same absolute folders as the extension, and a delegated Pi accepts the endpoint the
// command started. Shared core.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, symlinkSync, writeFileSync } from "node:fs";
import { createServer as createNetServer } from "node:net";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { local } from "../../extensions/local-request.ts";
import { beforeFolderRemoval, listMatchingPids, stopProcess, tempDir } from "./temp-dir.mjs";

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

const work = tempDir("bridge-relative-");
const port = await freePort();
const linkPort = await freePort();
const calls = join(work, "calls");
const realPython = existsSync("/usr/bin/python3") ? "/usr/bin/python3" : "python3";
mkdirSync(join(work, "bin"));
// The endpoint's Python, named by a relative path: it records each call and runs the real Python.
writeFileSync(join(work, "bin", "python"), `#!/bin/sh\necho "$2" >> "${calls}"\nexec "${realPython}" "$@"\n`, {
  mode: 0o755,
});
// Stand-ins for Pi and the CLI on PATH, for --check.
// Pi lists the package only where a test names it in LISTED_PACKAGE: the start command starts an endpoint only for an
// installed package, and --check, run without it, reports the package missing and names the agent folder.
writeFileSync(
  join(work, "bin", "pi"),
  '#!/bin/sh\ncase "$1" in --version) echo 1.5.0 ;; list) echo "  $LISTED_PACKAGE" ;; esac\n',
  {
    mode: 0o755,
  },
);
writeFileSync(join(work, "bin", "cli"), `#!/bin/sh\necho "cli $*" >> "${calls}"\nexit 97\n`, { mode: 0o755 });
// A saved model list in the relative catalog folder, so the start command has none to refresh.
mkdirSync(join(work, "saved"));
writeFileSync(
  join(work, "saved", `${CONFIG.provider}.json`),
  JSON.stringify({
    schema: `${CONFIG.schemaPrefix}.catalog.v1`,
    provider: CONFIG.provider,
    models: [{ id: "model-a", name: "model-a", contextWindow: 100_000, maxTokens: 1000 }],
  }),
);
mkdirSync(join(work, "tmp"));
mkdirSync(join(work, "LaunchAgents"));

/** The relative settings, as a person sets them in the folder `work`. */
const relative = {
  [`${ENV}_PORT`]: String(port),
  [`${ENV}_STATE_DIR`]: "state",
  [`${ENV}_CATALOG_DIR`]: "saved",
  [`${ENV}_PYTHON`]: "./bin/python",
  [`${ENV}_${String(CONFIG.cli).toUpperCase()}`]: join(work, "bin", "cli"),
  [`${ENV}_LAUNCH_AGENTS_DIR`]: join(work, "LaunchAgents"),
  PI_CODING_AGENT_DIR: "agent",
  TMPDIR: join(work, "tmp"),
};

/**
 * Runs a program in the folder `work` with the relative settings.
 * @param {string} program @param {string[]} args @param {Record<string, string>} [extra]
 * @returns {Promise<{ status: number | null, stdout: string, stderr: string }>}
 */
function inWork(program, args, extra = {}) {
  return new Promise((resolve) => {
    const child = spawn(program, args, {
      cwd: work,
      env: { ...process.env, PATH: `${join(work, "bin")}:${process.env.PATH}`, ...relative, ...extra },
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
    child.on("exit", (status) => resolve({ status, stdout, stderr }));
  });
}

const runner = join(work, "runner.mjs");
writeFileSync(
  runner,
  `const ext = await import(${JSON.stringify(join(root, "extensions", "index.ts"))});
let endpoint;
try {
  endpoint = (await ext.ensureEndpoint()).pid;
} catch (error) {
  endpoint = String(error?.message ?? error);
}
process.stdout.write(JSON.stringify({ state: ext.stateFolder(), models: ext.readSavedModels().length, endpoint }));
process.exit(0);
`,
);

// The endpoint a test started outlives the command that started it. Stop it, and every process in its group, and wait
// until none runs, before the file's folders are removed.
beforeFolderRemoval(async () => {
  for (const pid of listMatchingPids([`serve --port ${port} `, `serve --port ${linkPort} `])) {
    await stopProcess(pid, "the endpoint");
  }
});

test("the start command and a delegated Pi run from the same folder agree on every relative folder", async () => {
  const started = await inWork(join(root, "script", "setup"), ["--start-endpoint"], { LISTED_PACKAGE: root });
  assert.equal(started.status, 0, started.stdout + started.stderr);
  assert.equal(
    readFileSync(calls, "utf8")
      .split("\n")
      .filter((line) => line === "models").length,
    0,
    "the saved list was found",
  );
  const status = /** @type {any} */ (await (await local.fetch(`http://127.0.0.1:${port}/status`)).json());
  assert.equal(status.state_dir, join(work, "state"));
  assert.equal(existsSync(join(root, "state")), false, "nothing in the package folder");
  const delegated = await inWork(process.execPath, [runner], { PI_DELEGATED_RUN: "1" });
  const seen = JSON.parse(delegated.stdout);
  assert.equal(seen.state, join(work, "state"));
  assert.equal(seen.models, 1);
  assert.equal(seen.endpoint, status.pid, "the delegated Pi uses the endpoint the command started");
});

test("--check names the relative agent folder as the absolute folder in the place it was run", async () => {
  const checked = await inWork(join(root, "script", "setup"), ["--check"]);
  assert.match(
    checked.stdout,
    new RegExp(`agent folder ${join(work, "agent").replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`),
  );
});

// Pi reads a leading `~` in PI_CODING_AGENT_DIR as the home folder. Setup and the endpoint's environment read it so too.
test("a leading ~ in the agent folder is the home folder to setup and to the endpoint", async () => {
  const tilde = { HOME: join(work, "home"), PI_CODING_AGENT_DIR: "~/agent" };
  const checked = await inWork(join(root, "script", "setup"), ["--check"], tilde);
  assert.match(
    checked.stdout,
    new RegExp(`agent folder ${join(work, "home", "agent").replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`),
  );
  const given = await inWork(
    process.execPath,
    [
      "--input-type=module",
      "-e",
      `const ep = await import(${JSON.stringify(join(root, "extensions", "endpoint.ts"))});
process.stdout.write(String(ep.endpointEnvironment().PI_CODING_AGENT_DIR));`,
    ],
    tilde,
  );
  assert.equal(given.stdout, join(work, "home", "agent"), given.stderr);
});

// A folder link followed by `..`: the extension and setup resolve `link/../state2` once, as Node's resolve() does,
// to `state2` beside the link, and hand the endpoint that absolute path. The endpoint the command starts writes the
// folder the delegated Pi expects, and the saved model list is found where the endpoint saves it.
test("a link followed by .. names one folder to the extension, setup and the endpoint", async () => {
  const target = join(work, "elsewhere", "child");
  mkdirSync(target, { recursive: true });
  symlinkSync(target, join(work, "link"));
  mkdirSync(join(work, "saved2"));
  writeFileSync(
    join(work, "saved2", `${CONFIG.provider}.json`),
    readFileSync(join(work, "saved", `${CONFIG.provider}.json`)),
  );
  const linked = {
    [`${ENV}_PORT`]: String(linkPort),
    [`${ENV}_STATE_DIR`]: "link/../state2",
    [`${ENV}_CATALOG_DIR`]: "link/../saved2",
  };
  const refreshes = () =>
    readFileSync(calls, "utf8")
      .split("\n")
      .filter((line) => line === "models").length;
  const before = refreshes();
  const started = await inWork(join(root, "script", "setup"), ["--start-endpoint"], {
    ...linked,
    LISTED_PACKAGE: root,
  });
  assert.equal(started.status, 0, started.stdout + started.stderr);
  assert.equal(refreshes(), before, "the saved list was found beside the link");
  const status = /** @type {any} */ (await (await local.fetch(`http://127.0.0.1:${linkPort}/status`)).json());
  assert.equal(status.state_dir, join(work, "state2"));
  assert.equal(existsSync(join(work, "elsewhere", "state2")), false, "nothing beside the link's target");
  const delegated = await inWork(process.execPath, [runner], { ...linked, PI_DELEGATED_RUN: "1" });
  const seen = JSON.parse(delegated.stdout);
  assert.equal(seen.state, join(work, "state2"));
  assert.equal(seen.models, 1);
  assert.equal(seen.endpoint, status.pid, "the delegated Pi uses the endpoint the command started");
  // The endpoint's own models command, with the environment every endpoint command gets, reads the saved list there.
  const listed = await inWork(
    process.execPath,
    [
      "--input-type=module",
      "-e",
      `const ep = await import(${JSON.stringify(join(root, "extensions", "endpoint.ts"))});
const { spawnSync } = await import("node:child_process");
const done = spawnSync(${JSON.stringify(realPython)}, [ep.ENDPOINT, "models"], { env: ep.endpointEnvironment(), encoding: "utf8" });
process.stdout.write(done.stdout);`,
    ],
    linked,
  );
  const record = JSON.parse(listed.stdout.trim().split("\n").at(-1) ?? "{}");
  assert.equal(record.source, "saved", listed.stdout + listed.stderr);
  assert.deepEqual(
    record.models.map((/** @type {any} */ model) => model.id),
    ["model-a"],
  );
});
