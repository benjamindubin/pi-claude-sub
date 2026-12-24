// The one way a Node test makes a temporary folder. No test calls mkdtemp or mkdtempSync itself;
// tests/core/test_temp_folders.py fails when one does.
import { spawnSync } from "node:child_process";
import { randomBytes } from "node:crypto";
import { accessSync, constants, existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, sep } from "node:path";
import { after } from "node:test";
import { fileURLToPath } from "node:url";

const REPO_ROOT = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const PROCESS_TABLE = join(REPO_ROOT, "endpoint", "core", "process_table.py");
const TABLE_PYTHON = existsSync("/usr/bin/python3") ? "/usr/bin/python3" : "python3";
const BRIDGE_ENV = JSON.parse(readFileSync(join(REPO_ROOT, "bridge.json"), "utf8")).envPrefix;
const ISOLATED_LAUNCH_AGENTS = `${BRIDGE_ENV}_LAUNCH_AGENTS_DIR`;
const ISOLATED_LAUNCHCTL = `${BRIDGE_ENV}_LAUNCHCTL`;
const ISOLATED_SECURITY = `${BRIDGE_ENV}_SECURITY`;

// Isolate every Node test from the host user's ~/Library/LaunchAgents plist, real launchctl, real
// /usr/bin/security, and inherited or default XDG_STATE_HOME (~/.local/state/pi-subagent-sandbox) unless a test sets
// its own override after importing this helper. Paths beneath /dev/null cannot exist or be created by another local
// user (ENOTDIR), and create no temporary folders for script/check-leftovers.
if (!process.env[ISOLATED_LAUNCH_AGENTS]) {
  process.env[ISOLATED_LAUNCH_AGENTS] = "/dev/null/bridge-test-no-launch-agents";
}
if (!process.env[ISOLATED_LAUNCHCTL]) {
  process.env[ISOLATED_LAUNCHCTL] = "/dev/null/bridge-test-no-launchctl";
}
if (!process.env[ISOLATED_SECURITY]) {
  process.env[ISOLATED_SECURITY] = "/dev/null/bridge-test-no-security";
}
process.env.XDG_STATE_HOME = "/dev/null/bridge-test-no-xdg-state";

/** Folders made for a whole test file, removed when the file's tests end and again when the process exits. @type {string[]} */
const made = [];
/** The processes each test registered with `untilExit`, with the group each leads, stopped before its folders go. @type {WeakMap<object, { child: import("node:child_process").ChildProcess, group: number | null }[]>} */
const running = new WeakMap();

const remove = (/** @type {string} */ dir) =>
  rmSync(dir, { recursive: true, force: true, maxRetries: 5, retryDelay: 20 });

/** Work a test file registered with `beforeFolderRemoval`, run in order when the file's tests end, before its folders
 * go. @type {(() => unknown)[]} */
const beforeRemoval = [];

// Registered when this module loads, before any test file's own hooks, so it is the hook that removes the file's
// folders; the work registered with beforeFolderRemoval runs first, inside it.
after(async () => {
  for (const work of beforeRemoval) await work();
  for (const dir of made) remove(dir);
});
// A process a file started (an endpoint, a stand-in program) can write into the file's folder after its last test
// ended. Once the test process exits, each file folder is removed for good.
process.on("exit", () => {
  for (const dir of made) {
    try {
      remove(dir);
    } catch {
      // script/test's leftover check names it
    }
  }
});

/** Whether `pid` answers `process.kill(pid, 0)` (success or EPERM). @param {number} pid */
function killAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return /** @type {any} */ (error)?.code === "EPERM";
  }
}

/** @param {string[]} args */
function runProcessTable(args) {
  return spawnSync(TABLE_PYTHON, ["-B", PROCESS_TABLE, ...args], {
    encoding: "utf8",
    maxBuffer: Number.POSITIVE_INFINITY,
  });
}

/**
 * Parent pid, process group id, and state letters for `pid`, read from the kernel process table (falling back to `ps`,
 * then `process.kill(pid, 0)` when neither can run). Null when the process does not exist.
 * @param {number} pid
 * @returns {{ ppid: number, pgid: number, state: string } | null}
 */
export function processInfo(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return null;
  const fromTable = runProcessTable(["info", String(pid)]);
  if (!fromTable.error && fromTable.status === 0) {
    const trimmed = String(fromTable.stdout ?? "").trim();
    if (!trimmed) return null;
    const [ppid, pgid, state] = trimmed.split(/\s+/);
    if (state) return { ppid: Number(ppid), pgid: Number(pgid), state };
    return null;
  }
  const fromPs = spawnSync("ps", ["-o", "ppid=,pgid=,stat=", "-p", String(pid)], { encoding: "utf8" });
  if (!fromPs.error && fromPs.status === 0) {
    const trimmed = String(fromPs.stdout ?? "").trim();
    if (!trimmed) return null;
    const [ppid, pgid, state] = trimmed.split(/\s+/);
    if (state) return { ppid: Number(ppid), pgid: Number(pgid), state };
    return null;
  }
  return killAlive(pid) ? { ppid: 0, pgid: pid, state: "R" } : null;
}

/** Process `pid`'s state letters, empty when gone. A state starting with Z is a zombie. @param {number} pid */
export function processState(pid) {
  return processInfo(pid)?.state ?? "";
}

/** Whether process `pid` still runs: answers signal 0 and is not a zombie. @param {number} pid */
export function pidAlive(pid) {
  if (!killAlive(pid)) return false;
  const state = processState(pid);
  return state !== "" && !state.startsWith("Z");
}

/** Parent pid of process `pid`, or null when not running or unavailable. @param {number} pid */
export function parentPid(pid) {
  const info = processInfo(pid);
  return info && info.ppid > 0 ? info.ppid : null;
}

/**
 * Process IDs of live readable processes whose command line contains at least one of `needles`, read from the kernel
 * process table via `process_table.py match` (falling back to `ps`). Returns IDs only and throws when neither source
 * can be read so endpoint-absence assertions and cleanup loops never mistake a failed scan for zero matching processes.
 * @param {string | string[]} needles
 * @returns {number[]}
 */
export function listMatchingPids(needles) {
  const patterns = (Array.isArray(needles) ? needles : [needles]).filter(Boolean);
  if (!patterns.length) throw new Error("listMatchingPids requires at least one substring needle");
  const fromTable = runProcessTable(["match", ...patterns]);
  if (!fromTable.error && fromTable.status === 0) {
    /** @type {number[]} */
    const found = [];
    for (const line of String(fromTable.stdout ?? "").split("\n")) {
      const trimmed = line.trim();
      if (!trimmed) continue;
      if (!/^\d+$/.test(trimmed)) {
        throw new Error(`unexpected process_table match output: ${JSON.stringify(trimmed)}`);
      }
      const pid = Number(trimmed);
      if (pid !== process.pid && pid !== fromTable.pid) found.push(pid);
    }
    return found;
  }
  const fromPs = spawnSync("ps", ["-A", "-o", "pid=,command="], {
    encoding: "utf8",
    maxBuffer: Number.POSITIVE_INFINITY,
  });
  if (fromPs.error || fromPs.status !== 0) {
    throw new Error(
      `could not list running processes (process_table status=${fromTable.status}, ps status=${fromPs.status})`,
    );
  }
  /** @type {number[]} */
  const found = [];
  for (const line of String(fromPs.stdout ?? "").split("\n")) {
    const match = /^\s*(\d+)\s+(.*)$/.exec(line);
    if (
      match &&
      Number(match[1]) !== process.pid &&
      Number(match[1]) !== fromPs.pid &&
      patterns.some((needle) => match[2].includes(needle))
    ) {
      found.push(Number(match[1]));
    }
  }
  return found;
}

/**
 * The processes still running among those `match` picks by process id and group: a zombie has stopped, it
 * only waits for its parent to collect it, so it does not count. Null when neither the kernel table nor `ps` can run.
 * @param {(pid: number, pgid: number) => boolean} match
 * @returns {number[] | null}
 */
function runningProcesses(match) {
  let listed = runProcessTable(["rows"]);
  if (listed.error || listed.status !== 0) {
    listed = spawnSync("ps", ["-A", "-o", "pid=,pgid=,stat="], {
      encoding: "utf8",
      maxBuffer: Number.POSITIVE_INFINITY,
    });
  }
  if (listed.error || listed.status !== 0) return null;
  /** @type {number[]} */
  const found = [];
  for (const line of String(listed.stdout ?? "").split("\n")) {
    const [pid, pgid, stat] = line.trim().split(/\s+/);
    if (stat && !stat.startsWith("Z") && match(Number(pid), Number(pgid))) found.push(Number(pid));
  }
  return found;
}

/** The group a process leads, read when it is registered: its process id when it leads one, else null. @param {number} pid */
function ledGroup(pid) {
  const info = processInfo(pid);
  return info && info.pgid === pid ? pid : null;
}

/**
 * Stops a process the test started and, when it leads a process group, every running member of that group, also
 * when the process itself has already exited. Each one gets SIGKILL, which cannot be caught, and the wait ends when
 * none of them is listed in a state other than zombie. A process that has exited but that its parent has not collected
 * (a zombie, state Z) is not waited for: it runs no code and writes nothing, and its parent, which may be PID 1 or
 * a parent outside the test, can leave it uncollected for as long as it likes. A process that cannot be signalled, or
 * whose exit cannot be confirmed because neither the kernel process table nor `ps` can run, fails the test with its id
 * and the test's folders stay.
 * @param {{ child: import("node:child_process").ChildProcess, group: number | null }} entry
 */
async function stop({ child, group }) {
  const pid = child.pid;
  if (pid === undefined) return;
  const members = () => runningProcesses((each, pgid) => (group === null ? each === pid : pgid === group));
  // Each pass checks the kernel process table (or ps) again. SIGKILL ends a running process, after which it is gone
  // or a zombie, and runningProcesses leaves zombies out, so the loop ends once every member has stopped running.
  for (let left = members(); ; left = members()) {
    if (left === null) {
      if (group !== null) {
        try {
          process.kill(-group, "SIGKILL");
        } catch (error) {
          const code = /** @type {any} */ (error)?.code;
          if (code !== "ESRCH" && code !== "EPERM")
            throw new Error(`could not stop process group ${group}, started by ${child.spawnfile}: ${error}`);
        }
      }
      try {
        process.kill(pid, "SIGKILL");
      } catch (error) {
        if (/** @type {any} */ (error)?.code !== "ESRCH")
          throw new Error(`could not stop process ${pid}, started by ${child.spawnfile}: ${error}`);
      }
      throw new Error(
        `could not read the process table to confirm process ${pid} (started by ${child.spawnfile}) stopped`,
      );
    }
    if (!left.length) return;
    for (const each of left) {
      try {
        process.kill(each, "SIGKILL");
      } catch (error) {
        if (/** @type {any} */ (error)?.code !== "ESRCH")
          throw new Error(`could not stop process ${each}, started by ${child.spawnfile}: ${error}`);
      }
    }
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
}

/**
 * A new folder in TMPDIR, with its real path. Given a test context `t`, it is removed when that test ends, pass or
 * fail, after every process registered with `untilExit` is stopped and has exited; without one, when the file's tests
 * end.
 * @param {string} prefix
 * @param {import("node:test").TestContext} [t]
 */
export function tempDir(prefix, t = undefined) {
  const dir = realpathSync(mkdtempSync(join(tmpdir(), prefix)));
  if (!t) {
    made.push(dir);
    return dir;
  }
  t.after(async () => {
    for (const entry of running.get(t) ?? []) await stop(entry);
    remove(dir);
  });
  return dir;
}

const SOCKET_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789";

function tmpWritable() {
  try {
    accessSync("/tmp", constants.W_OK);
    return true;
  } catch {
    return false;
  }
}

/**
 * Short base folder for `--socket-root`: uses `BRIDGE_TEST_SOCKET_ROOT` when set (checked by
 * `script/check-leftovers`), else `tmpdir()` when a nested `bcs-*` socket fits in macOS's 103-byte limit
 * or when `/tmp` is not writable, else `/tmp`.
 * @param {string} prefix
 */
function socketBase(prefix) {
  const configured = process.env.BRIDGE_TEST_SOCKET_ROOT;
  if (configured) return realpathSync(configured);
  const tmp = realpathSync(tmpdir());
  if (Buffer.byteLength(`${tmp}/${prefix}12345678/bcs-12345678/s`, "utf8") <= 103) return tmp;
  if (!tmpWritable()) return tmp;
  return realpathSync("/tmp");
}

const SOCKET_PATH_LIMIT = 103;
const SOCKET_TAIL = "/bcs-12345678/s";

/**
 * Make a private folder under `base`, shortening its name when needed so `.../bcs-XXXXXXXX/s` stays within
 * macOS's 103-byte Unix socket limit (for example inside an isolated run's TMPDIR). Refuses bases too long to
 * fit even a 1-byte subdirectory within 103 bytes.
 * @param {string} base
 * @param {string} prefix
 */
function makeSocketDir(base, prefix) {
  const maxNameLen = SOCKET_PATH_LIMIT - Buffer.byteLength(`${base}/${SOCKET_TAIL.slice(1)}`, "utf8") - 1;
  if (maxNameLen < 1) {
    throw new Error(
      `socket root ${base} (${Buffer.byteLength(base, "utf8")} bytes) exceeds the ${SOCKET_PATH_LIMIT}-byte Unix socket path limit`,
    );
  }
  if (Buffer.byteLength(`${prefix}12345678`, "utf8") <= maxNameLen) {
    return realpathSync(mkdtempSync(join(base, prefix)));
  }
  const compactLen = Math.min(3, maxNameLen);
  if (compactLen === 1) {
    const start = randomBytes(1)[0] % SOCKET_ALPHABET.length;
    for (let offset = 0; offset < SOCKET_ALPHABET.length; offset++) {
      const candidate = join(base, SOCKET_ALPHABET[(start + offset) % SOCKET_ALPHABET.length]);
      try {
        mkdirSync(candidate, { mode: 0o700 });
        return realpathSync(candidate);
      } catch (error) {
        if (/** @type {NodeJS.ErrnoException} */ (error)?.code === "EEXIST") continue;
        throw error;
      }
    }
  } else {
    for (let i = 0; i < 64; i++) {
      const bytes = randomBytes(compactLen);
      let name = "";
      for (let j = 0; j < compactLen; j++) name += SOCKET_ALPHABET[bytes[j] % SOCKET_ALPHABET.length];
      const candidate = join(base, name);
      try {
        mkdirSync(candidate, { mode: 0o700 });
        return realpathSync(candidate);
      } catch (error) {
        if (/** @type {NodeJS.ErrnoException} */ (error)?.code === "EEXIST") continue;
        throw error;
      }
    }
  }
  if (maxNameLen >= 6) {
    const fallback = realpathSync(mkdtempSync(`${base}${sep}`));
    if (Buffer.byteLength(`${fallback}${SOCKET_TAIL}`, "utf8") <= SOCKET_PATH_LIMIT) return fallback;
    remove(fallback);
  }
  throw new Error(`could not allocate a private socket folder under ${base} within ${SOCKET_PATH_LIMIT} bytes`);
}

/**
 * A short temporary folder for `--socket-root` so Unix socket paths stay well under the 103-byte macOS limit
 * even when TMPDIR is deep, removed with the same cleanup guarantees as `tempDir`.
 * @param {string} [prefix]
 * @param {import("node:test").TestContext} [t]
 */
export function socketTempDir(prefix = "bct-", t = undefined) {
  const dir = makeSocketDir(socketBase(prefix), prefix);
  if (!t) {
    made.push(dir);
    return dir;
  }
  t.after(async () => {
    for (const entry of running.get(t) ?? []) await stop(entry);
    remove(dir);
  });
  return dir;
}

/**
 * Registers a process the test started. When the test ends, the process, and every member of its group when it leads
 * one, is stopped, and none of them is running before the test's folders are removed.
 * @param {import("node:test").TestContext} t
 * @param {import("node:child_process").ChildProcess} child
 */
export function untilExit(t, child) {
  const group = child.pid === undefined ? null : ledGroup(child.pid);
  running.set(t, [...(running.get(t) ?? []), { child, group }]);
}

/**
 * Registers work to run when the file's tests end, before the file's folders are removed, such as stopping an endpoint
 * a test started that outlives the process that started it. A hook of the file's own (`test.after`) runs after the
 * folders are gone, because this module registered its hook first.
 * @param {() => unknown} work
 */
export function beforeFolderRemoval(work) {
  beforeRemoval.push(work);
}

/**
 * Stops a process the test did not start itself, such as a detached endpoint a command it ran started, by its process
 * id: the process and, when it leads a process group, every member of that group, as `untilExit` stops a registered
 * one. It returns once none of them is running.
 * @param {number} pid
 * @param {string} name what the process is, for an error
 */
export async function stopProcess(pid, name) {
  await stop({ child: /** @type {any} */ ({ pid, spawnfile: name }), group: ledGroup(pid) });
}

/** The variables that keep a child's temporary files, caches, and service lookups isolated inside the run. */
export const TEMP_VARIABLES = [
  "TMPDIR",
  "XDG_STATE_HOME",
  "NODE_COMPILE_CACHE",
  "JITI_FS_CACHE",
  "BRIDGE_TEST_CACHE",
  "BRIDGE_TEST_SOCKET_ROOT",
  ISOLATED_LAUNCH_AGENTS,
  ISOLATED_LAUNCHCTL,
  ISOLATED_SECURITY,
];

/**
 * Those of TEMP_VARIABLES this process has, for a child given an environment of its own instead of this one's, so its
 * files stay where the run looks for them.
 */
export function tempEnv() {
  /** @type {Record<string, string>} */
  const env = {};
  for (const name of TEMP_VARIABLES) {
    const value = process.env[name];
    if (value !== undefined) env[name] = value;
  }
  return env;
}
