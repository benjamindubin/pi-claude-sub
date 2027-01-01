// `script/setup --start-endpoint` starts the endpoint when none runs and returns once it answers, returns at once when
// this package's own endpoint already answers, and exits non-zero with the reason when it cannot start one. It uses
// the port, state folder and settings the extension uses, and ignores the delegated-run marker: it is run where the
// endpoint may be started. With no saved model list, it saves one, so a delegated run has models to offer. The
// endpoint it starts is the real one (endpoint.py serve), which must outlive the command. A stand-in Python records
// each call and answers the model-list refresh; a stand-in CLI stands in for the real one, which nothing here runs.
// Each case has its own port and state folder. Shared core.
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import { copyFileSync, existsSync, mkdirSync, readFileSync, realpathSync, rmSync, writeFileSync } from "node:fs";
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
const serving = join(home, "serving");
const catalog = join(state, "catalog", `${CONFIG.provider}.json`);
const savedList = JSON.stringify({
  schema: `${CONFIG.schemaPrefix}.catalog.v1`,
  provider: CONFIG.provider,
  models: [{ id: "model-a", name: "model-a", contextWindow: 100_000, maxTokens: 1000 }],
});
const realPython = existsSync("/usr/bin/python3") ? "/usr/bin/python3" : "python3";
// The endpoint's Python: each call is recorded; "models --refresh" saves a model list as the CLI's answer would, and
// everything else (serve) runs in the real Python. A serve writes its process id and port to `serving`, and a line for
// each of its variables to `served-<port>`: the name, whether the value names a folder of a run, and only for the few
// that the tests below give, the value. Every other value can be the caller's own, such as a key. Of PATH it is the
// first entry, and `:...` when more follow.
const recorded = String.raw`BEGIN {
  for (name in ENVIRON) {
    value = ENVIRON[name]
    line = name "\t" (index(value, "/bridge-run-") ? 1 : 0)
    if (name == "PATH") sub(/:.+/, ":...", value)
    print line (name ~ /^(PATH|PI_CODING_AGENT_DIR|PWD|TMPDIR)$/ ? "\t" value : "")
  }
}`;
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
if [ "$2" = serve ]; then
  echo "$$ $4" >> "${serving}"
  /usr/bin/awk '${recorded}' > "${home}/served-$4"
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
 * Runs the start command as a person or another program would, in the folder `cwd`.
 * @param {Record<string, string>} extra
 * @param {string} cwd
 * @returns {Promise<{ status: number | null, stdout: string, stderr: string, pid: number | undefined }>}
 */
function startCommand(extra = {}, cwd = home) {
  return new Promise((resolve) => {
    const child = spawn(join(root, "script", "setup"), ["--start-endpoint"], {
      cwd,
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
/**
 * The names of the variables that the endpoint on `port` started with, those that name a folder of a run, and the values
 * that the stand-in Python writes. `PWD` is the folder it started in.
 * @param {number} port
 */
function servedWith(port) {
  const lines = readFileSync(join(home, `served-${port}`), "utf8")
    .trim()
    .split("\n");
  const fields = lines.map((line) => line.split("\t"));
  return {
    names: fields.map(([name]) => name),
    ofRun: fields.filter(([, ofRun]) => ofRun === "1").map(([name]) => name),
    /** @type {Record<string, string>} */
    values: Object.fromEntries(fields.filter((each) => each.length > 2).map(([name, , value]) => [name, value])),
  };
}
/** The parent of process `pid`, or null when it is not running. @param {number} pid */
const parentOf = (pid) => parentPid(pid);

/** The process id and the port of each endpoint that this file started. @returns {number[][]} */
const started = () =>
  (existsSync(serving) ? readFileSync(serving, "utf8").trim().split("\n") : []).map((line) =>
    line.split(" ").map(Number),
  );

// The endpoint a test started outlives the command that started it. Stop it, and every process in its group, and wait
// until none runs, before the file's folders are removed. Another file's endpoint may serve on the same port by now.
beforeFolderRemoval(async () => {
  for (const [pid, each] of started())
    if (listMatchingPids(`serve --port ${each} `).includes(pid)) await stopProcess(pid, "the endpoint");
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
  assert.deepEqual(started(), [[status.pid, port]], "the endpoint that the end of this file stops");
  assert.equal(
    servedWith(port).values.PWD,
    realpathSync(root),
    "it holds the package's folder, not the one it was started from",
  );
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

test("started in a delegated run, it holds nothing of the run, and the next session uses the same endpoint", {
  skip: process.platform !== "darwin",
}, async () => {
  const before = count("serve");
  const portOfRun = await freePort();
  const ofRun = tempDir("bridge-run-");
  const folders = { state: join(ofRun, "state"), temporary: join(ofRun, "tmp") };
  const piOfRun = join(folders.state, "pi");
  mkdirSync(join(piOfRun, "bin"), { recursive: true });
  mkdirSync(folders.temporary);
  const ownState = join(home, "shared-state");
  mkdirSync(join(ownState, "catalog"), { recursive: true, mode: 0o700 });
  writeFileSync(join(ownState, "catalog", `${CONFIG.provider}.json`), savedList);
  const shared = { [`${ENV}_PORT`]: String(portOfRun), [`${ENV}_STATE_DIR`]: ownState };
  const run = await startCommand(
    {
      ...shared,
      PI_DELEGATED_RUN: "1",
      PI_DELEGATED_RUN_ID: "one",
      PI_DELEGATED_RUN_OWN_FOLDERS: `${folders.state}:${folders.temporary}`,
      PI_DELEGATED_REAL_PI_FOLDER: join(home, "agent"),
      PI_CODING_AGENT_DIR: piOfRun,
      TMPDIR: folders.temporary,
      // Without a locale, macOS's python3 adds one of its own to the variables below.
      LANG: "en_US.UTF-8",
      PATH: `${join(piOfRun, "bin")}:${join(home, "bin")}:${process.env.PATH}`,
      [`${ENV}_CATALOG_DIR`]: join(folders.temporary, "catalog"),
      ONLY_FOR_THE_RUN: "1",
    },
    ofRun,
  );
  assert.equal(run.status, 0, run.stderr);
  const url = `http://127.0.0.1:${portOfRun}/status`;
  const status = /** @type {any} */ (await (await local.fetch(url)).json());
  const served = servedWith(portOfRun);
  assert.deepEqual(started().at(-1), [status.pid, portOfRun], "the endpoint that the end of this file stops");
  assert.deepEqual(served.ofRun, [], "no variable names a folder of the run");
  // What the shell of the stand-in Python, macOS and its python3 add by themselves.
  const added = [
    "_",
    "PWD",
    "OLDPWD",
    "SHLVL",
    "__CF_USER_TEXT_ENCODING",
    "CPATH",
    "LIBRARY_PATH",
    "MANPATH",
    "SDKROOT",
  ];
  const names = served.names.filter((name) => !added.includes(name));
  const kept = ["HOME", "LANG", "LOGNAME", "PATH", "PI_CODING_AGENT_DIR", "PYTHONDONTWRITEBYTECODE", "SHELL", "TMPDIR"];
  kept.push("USER", "XDG_STATE_HOME");
  assert.deepEqual(
    names.filter((name) => !name.startsWith(`${ENV}_`) && !kept.includes(name)),
    [],
    "it keeps only what an endpoint uses",
  );
  const { values } = served;
  assert.equal(values.PI_CODING_AGENT_DIR, join(home, "agent"));
  assert.equal(values.TMPDIR, execFileSync("/usr/bin/getconf", ["DARWIN_USER_TEMP_DIR"], { encoding: "utf8" }).trim());
  assert.equal(values.PATH, `${join(home, "bin")}:...`, "only the run's own entry is gone, and the others follow");
  // The run ends, and its folders go with it.
  rmSync(ofRun, { recursive: true });
  const next = await startCommand(shared);
  assert.equal(next.status, 0, next.stderr);
  assert.match(next.stdout, /already/);
  assert.equal(count("serve"), before + 1, "one endpoint for both");
  const again = /** @type {any} */ (await (await local.fetch(url)).json());
  assert.equal(again.pid, status.pid);
});

/** A delegated run that starts an endpoint with a shared state folder, and a stand-in Python that only its PATH holds. */
async function startInRun(/** @type {Record<string, string>} */ extra = {}, ofRun = tempDir("bridge-run-")) {
  const port = await freePort();
  const own = tempDir("bridge-shared-");
  mkdirSync(join(own, "catalog"), { mode: 0o700 });
  writeFileSync(join(own, "catalog", `${CONFIG.provider}.json`), savedList);
  copyFileSync(python, join(ofRun, "bridge-python"));
  const run = await startCommand({
    PI_DELEGATED_RUN: "1",
    PI_DELEGATED_RUN_OWN_FOLDERS: ofRun,
    PATH: `${ofRun}:${join(home, "bin")}:${process.env.PATH}`,
    [`${ENV}_PORT`]: String(port),
    [`${ENV}_STATE_DIR`]: own,
    ...extra,
  });
  return { port, run };
}

test("a Python that only the run's PATH holds, given by its bare name, starts the endpoint", async () => {
  const { port, run } = await startInRun({ [`${ENV}_PYTHON`]: "bridge-python" });
  assert.equal(run.status, 0, run.stderr);
  const status = /** @type {any} */ (await (await local.fetch(`http://127.0.0.1:${port}/status`)).json());
  assert.deepEqual(started().at(-1), [status.pid, port], "the endpoint that the end of this file stops");
  assert.deepEqual(servedWith(port).ofRun, [], "no variable names a folder of the run");
});

test("when the only sign-in file goes with the run and the login Keychain is locked, the desktop session starts it", {
  skip: process.platform !== "darwin",
}, async () => {
  const before = count("serve");
  const person = tempDir("bridge-person-");
  const ofRun = tempDir("bridge-run-");
  mkdirSync(join(person, "Library", "Keychains"), { recursive: true });
  writeFileSync(join(person, "Library", "Keychains", "login.keychain-db"), "");
  writeFileSync(join(ofRun, "sign-in"), "synthetic");
  const security = join(person, "security");
  writeFileSync(security, "#!/bin/sh\necho 'User interaction is not allowed' >&2\nexit 36\n", { mode: 0o755 });
  // Keeps the job that launchd would get, and starts nothing.
  const [launchctl, kept] = [join(person, "launchctl"), join(person, "job.plist")];
  const keeps = `[ "$1" = bootstrap ] && /bin/cp "$3" "${kept}"`;
  writeFileSync(launchctl, `#!/bin/sh\n${keeps}\necho 'no desktop in this test' >&2\nexit 5\n`, { mode: 0o755 });
  // A relative path counts from the folder setup is started in, and launchd starts the job in another one.
  const programs = {
    [python]: python,
    "./python": join(realpathSync(home), "python"),
    "bridge-python": join(ofRun, "bridge-python"),
  };
  for (const [named, program] of Object.entries(programs)) {
    const extra = {
      HOME: person,
      [`${ENV}_PYTHON`]: named,
      [`${ENV}_SIGN_IN_FILES`]: join(ofRun, "sign-in"),
      [`${ENV}_SECURITY`]: security,
      [`${ENV}_LAUNCHCTL`]: launchctl,
    };
    const { run } = await startInRun(extra, ofRun);
    assert.match(run.stderr, /no desktop in this test/, named);
    assert.notEqual(run.status, 0);
    assert.equal(count("serve"), before, "nothing started outside the desktop session");
    const job = JSON.parse(
      execFileSync("/usr/bin/plutil", ["-convert", "json", "-o", "-", kept], { encoding: "utf8" }),
    );
    assert.equal(job.ProgramArguments[job.ProgramArguments.indexOf("serve") - 2], program);
    const names = Object.entries(job.EnvironmentVariables).filter(([, value]) => String(value).includes(ofRun));
    assert.deepEqual(names, [], "no variable names a folder of the run");
    rmSync(kept);
  }
});

test("of the variables a start gets, this file writes down the names, and no value of the caller's", () => {
  const script = join(home, "nothing.py");
  writeFileSync(script, "");
  const env = { PATH: "/usr/bin:/bin", KEY_OF_THE_CALLER: "synthetic-key\nSECOND_LINE=synthetic-too" };
  execFileSync(python, [script, "serve", "--port", "0"], { env });
  assert.doesNotMatch(readFileSync(join(home, "served-0"), "utf8"), /synthetic|SECOND_LINE/);
  assert.ok(servedWith(0).names.includes("KEY_OF_THE_CALLER"));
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
