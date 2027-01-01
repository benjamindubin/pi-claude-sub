// The bridge's endpoint, as a Pi process or a command sees it: where it listens, the state folder, the identity that
// makes a running endpoint this package's own, the lock files, and the one start path. This file is part of the
// shared core: it is the same in every bridge package, and every value that belongs to one package comes from
// bridge.json. It imports nothing from Pi, so `script/setup --start-endpoint` runs the same start path outside Pi.
//
// Who may own the endpoint (start it, or take its locks): a Pi that can write the state folder and is not a delegated
// run. A delegated run is one a subagent launcher started, marked by PI_DELEGATED_RUN=1 in its environment. A Pi that
// may not own it uses an endpoint that already answers and starts none.
import { type ChildProcess, execFile, spawn, spawnSync } from "node:child_process";
import { createHash, randomBytes } from "node:crypto";
import {
  accessSync,
  closeSync,
  constants,
  existsSync,
  mkdirSync,
  openSync,
  readdirSync,
  readFileSync,
  readlinkSync,
  realpathSync,
  renameSync,
  rmSync,
  statSync,
  unlinkSync,
  writeFileSync,
  writeSync,
} from "node:fs";
import { homedir } from "node:os";
import { basename, delimiter, dirname, isAbsolute, join, resolve } from "node:path";
import { monitorEventLoopDelay } from "node:perf_hooks";
import { fileURLToPath } from "node:url";
import { local } from "./local-request.ts";

type Json = Record<string, any>;

export const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
export const CONFIG: Json = JSON.parse(readFileSync(join(ROOT, "bridge.json"), "utf8"));
export const PACKAGE: string = CONFIG.package;
export const PROVIDER: string = CONFIG.provider;
export const ENV: string = CONFIG.envPrefix;
export const PROTOCOL = 2;
export const env = (name: string): string | undefined => process.env[`${ENV}_${name}`] || undefined;
export const PORT = Number(env("PORT") ?? CONFIG.port);
export const ORIGIN = `http://127.0.0.1:${PORT}`;
/** Pi's agent folder as Pi reads it: PI_CODING_AGENT_DIR, where a leading `~` is the home folder, else ~/.pi/agent. A
 * relative path means that folder from the current folder, resolved here once. */
function agentFolder(environment: Record<string, string | undefined> = process.env): string {
  const given = environment.PI_CODING_AGENT_DIR;
  if (!given) return join(homedir(), ".pi", "agent");
  return resolve(given === "~" || given.startsWith("~/") ? join(homedir(), given.slice(1)) : given);
}

/** The package's state folder: `<ENV>_STATE_DIR`, else `<XDG_STATE_HOME>/<stateDir>` when XDG_STATE_HOME is an absolute
 * path (the XDG base-directory rule ignores a relative one), else `~/.local/state/<stateDir>`, where ~ is HOME. An
 * explicit XDG_STATE_HOME always wins. A relative `<ENV>_STATE_DIR` means that folder from the current folder, resolved
 * here once, and every endpoint command is handed the answer (`endpointEnvironment`). */
export function stateFolder(
  environment: Record<string, string | undefined> = process.env,
  home: string = environment.HOME || homedir(),
): string {
  const own = environment[`${ENV}_STATE_DIR`];
  if (own) return resolve(own);
  const xdg = environment.XDG_STATE_HOME ?? "";
  if (!isAbsolute(xdg)) return join(home, ".local/state", String(CONFIG.stateDir));
  return join(xdg, String(CONFIG.stateDir));
}

/** A path with its existing part resolved through symbolic links, so two spellings of one folder compare equal. */
export function realPath(path: string): string {
  let existing = path;
  const rest: string[] = [];
  while (!existsSync(existing) && dirname(existing) !== existing) {
    rest.unshift(basename(existing));
    existing = dirname(existing);
  }
  try {
    return join(realpathSync(existing), ...rest);
  } catch {
    return path;
  }
}

/** Create a folder this package owns, and its parent when missing, each private (0o700). */
export function makePrivateDir(folder: string): void {
  for (const path of [dirname(folder), folder]) {
    if (!existsSync(path)) mkdirSync(path, { recursive: true, mode: 0o700 });
  }
}

export const STATE_DIR = stateFolder();

/**
 * The environment for every endpoint command (serve, models, usage, setting-paths): `environment` with each path the
 * endpoint and this side both read replaced by the absolute path this side resolved, so the endpoint never reads the
 * value as given and both use the same folders: the state folder (always set, also when it comes from XDG_STATE_HOME
 * or HOME), `<ENV>_CATALOG_DIR` and PI_CODING_AGENT_DIR when they are set.
 */
export function endpointEnvironment(
  environment: Record<string, string | undefined> = process.env,
): Record<string, string | undefined> {
  // The endpoint needs only its own modules and Python's. Python's variables, such as PYTHONPATH, can load others, also
  // from the opened folder.
  const kept = Object.entries(environment).filter(([name]) => !name.startsWith("PYTHON"));
  const decided: Record<string, string | undefined> = {
    ...Object.fromEntries(kept),
    PYTHONDONTWRITEBYTECODE: "1",
    [`${ENV}_STATE_DIR`]: stateFolder(environment),
    // The endpoint hands this on to every program it starts, also to setup after an update. An empty PATH would name the
    // folder such a program starts in.
    PATH: absolutePath(environment.PATH),
  };
  for (const name of ["CATALOG_DIR", ...(CONFIG.endpointPathSettings ?? [])]) {
    const key = `${ENV}_${name}`;
    const given = environment[key];
    if (given) decided[key] = resolve(given);
  }
  const security = environment[`${ENV}_SECURITY`];
  if (security?.includes("/")) decided[`${ENV}_SECURITY`] = resolve(security);
  if (environment[`${ENV}_PYTHON`]) decided[`${ENV}_PYTHON`] = python(environment);
  const signInList = environment[`${ENV}_SIGN_IN_FILES`];
  if (signInList !== undefined) {
    const home = environment.HOME || homedir();
    decided[`${ENV}_SIGN_IN_FILES`] = signInList
      .split(delimiter)
      .filter(Boolean)
      .map((entry) => (entry.startsWith("~/") ? join(home, entry.slice(2)) : resolve(entry)))
      .join(delimiter);
  }
  if (environment.PI_CODING_AGENT_DIR) decided.PI_CODING_AGENT_DIR = agentFolder(environment);
  // The endpoint starts in the package's folder, so a relative path would name another one there.
  if (environment.TMPDIR && !isAbsolute(environment.TMPDIR)) decided.TMPDIR = resolve(environment.TMPDIR);
  return decided;
}

/** The variables that an endpoint keeps when launchd or a delegated run starts it, beside this package's own. */
const KEPT_VARIABLES = ["HOME", "PATH", "LANG", "TMPDIR", "PI_CODING_AGENT_DIR", "PYTHONDONTWRITEBYTECODE"];

/** Whether an endpoint that launchd or a delegated run starts keeps this variable. */
export function keepsVariable(name: string, value: string | undefined): value is string {
  if (value === undefined) return false;
  return (
    name.startsWith(`${ENV}_`) || KEPT_VARIABLES.includes(name) || (name === "XDG_STATE_HOME" && isAbsolute(value))
  );
}

/**
 * Where `path` leads from the real folder `from`, part by part and link by link as the system follows it, or null as soon
 * as a step is one of the real `folders`. `open` holds the links that are being followed: one that leads back to itself
 * leads nowhere, and counts as a plain name.
 */
function followed(path: string, folders: string[], from = "/", open: string[] = []): string | null {
  let here: string | null = isAbsolute(path) ? "/" : from;
  for (const part of path.split("/")) {
    const next = join(here, part);
    if (folders.includes(next)) return null;
    const link = open.includes(next) ? undefined : linkAt(next);
    here = link === undefined ? next : followed(link, folders, here, [...open, next]);
    if (here === null) return null;
  }
  return here;
}

/** What the symbolic link at `path` holds, or undefined when there is no link that can be read. */
function linkAt(path: string): string | undefined {
  try {
    return readlinkSync(path);
  } catch {
    return undefined;
  }
}

/**
 * The environment an endpoint starts with. An ordinary session's is `endpointEnvironment`. In a delegated run, only
 * setup starts one (`notOwner`), and other sessions use it after the run. So it keeps the variables of `keepsVariable`
 * and the account's name and shell, which launchd gives its own jobs, and no place that goes with the folders that the
 * launcher removes after the run: it gets the user's own temporary folder and Pi folder instead. An endpoint whose state
 * folder is in those folders keeps what it is given.
 */
export function startEnvironment(
  environment: Record<string, string | undefined> = process.env,
): Record<string, string | undefined> {
  const decided = endpointEnvironment(environment);
  if (environment[DELEGATED_VARIABLE] !== "1") return decided;
  const folders = (environment.PI_DELEGATED_RUN_OWN_FOLDERS ?? "").split(delimiter).filter(isAbsolute).map(realPath);
  // A link in the run's folders goes with them, wherever it leads, and so does every way that uses it.
  const ofTheRun = (path: string | undefined): boolean =>
    path !== undefined && isAbsolute(path) && followed(path, folders) === null;
  const state = realPath(String(decided[`${ENV}_STATE_DIR`]));
  if (ofTheRun(state)) return decided;
  const kept: Record<string, string | undefined> = Object.fromEntries(
    Object.entries(decided).filter(
      ([name, value]) =>
        (keepsVariable(name, value) || ["USER", "LOGNAME", "SHELL"].includes(name)) && !ofTheRun(value),
    ),
  );
  if (ofTheRun(decided[`${ENV}_STATE_DIR`])) kept[`${ENV}_STATE_DIR`] = state;
  const withoutTheRun = (list: string | undefined): string | undefined =>
    list
      ?.split(delimiter)
      .filter((entry) => !ofTheRun(entry))
      .join(delimiter);
  kept.PATH = absolutePath(withoutTheRun(decided.PATH));
  // An empty list means no file. When every entry went with the run, the variable is left out, and the usual files count.
  const signInList = decided[`${ENV}_SIGN_IN_FILES`];
  kept[`${ENV}_SIGN_IN_FILES`] = signInList && (withoutTheRun(signInList) || undefined);
  if (ofTheRun(decided.TMPDIR)) kept.TMPDIR = userTemporaryFolder();
  if (ofTheRun(decided.PI_CODING_AGENT_DIR)) kept.PI_CODING_AGENT_DIR = environment.PI_DELEGATED_REAL_PI_FOLDER;
  return kept;
}

/** The temporary folder that macOS keeps for this user, or undefined when it names none. */
function userTemporaryFolder(): string | undefined {
  const asked = spawnSync("/usr/bin/getconf", ["DARWIN_USER_TEMP_DIR"], { encoding: "utf8" });
  return asked.status === 0 ? asked.stdout.trim() || undefined : undefined;
}

export const ENDPOINT = join(ROOT, "endpoint", "endpoint.py");
export const SERVICE_LABEL = `${PACKAGE}.endpoint`;
export const GUI_START_LABEL = `${SERVICE_LABEL}.gui.${PORT}`;
export const SERVICE_PLIST = join(
  env("LAUNCH_AGENTS_DIR") ?? join(homedir(), "Library", "LaunchAgents"),
  `${SERVICE_LABEL}.plist`,
);
export type ServiceAddress = { root: string; state: string; port: number };
export type ServiceConfig = ServiceAddress & {
  program: string;
  args: string[];
  keepAlive: boolean;
  xdgStateHome?: string;
  snapshot: string;
};

/** Read the installed job's arguments and addresses from one plist snapshot. A malformed job grants no ownership. */
export function readService(): ServiceConfig | null {
  if (process.platform !== "darwin" || !existsSync(SERVICE_PLIST)) return null;
  const result = spawnSync("/usr/bin/plutil", ["-convert", "json", "-o", "-", "--", SERVICE_PLIST], {
    encoding: "utf8",
  });
  try {
    if (result.status !== 0) return null;
    const job = JSON.parse(result.stdout);
    const args = job.ProgramArguments;
    if (
      job.Label !== SERVICE_LABEL ||
      ("Program" in job && typeof job.Program !== "string") ||
      !Array.isArray(args) ||
      args.length < 3 ||
      !args.every((each) => typeof each === "string") ||
      !isAbsolute(args[1]) ||
      !args[1].endsWith("/endpoint/endpoint.py") ||
      args[2] !== "serve" ||
      !args.includes("--service")
    )
      return null;
    const port = Number(args[args.indexOf("--port", 3) + 1]);
    const state = args[args.indexOf("--state-dir", 3) + 1];
    if (
      args.includes("--port") &&
      args.includes("--state-dir") &&
      Number.isInteger(port) &&
      port > 0 &&
      port <= 65535 &&
      typeof state === "string" &&
      isAbsolute(state)
    ) {
      const envVars = job.EnvironmentVariables;
      const xdgStateHome =
        envVars && typeof envVars === "object" && typeof envVars.XDG_STATE_HOME === "string"
          ? envVars.XDG_STATE_HOME
          : undefined;
      return {
        root: realPath(dirname(dirname(args[1]))),
        state: realPath(state),
        port,
        program: job.Program ?? args[0],
        args,
        keepAlive: job.KeepAlive === true,
        xdgStateHome,
        snapshot: result.stdout,
      };
    }
  } catch {
    // An unreadable job is not ours to change.
  }
  return null;
}
export const EXIT_IDLE_SECONDS = Number(env("EXIT_IDLE") ?? 600);
const STATUS_TIMEOUT_MS = 800;
export const START_TIMEOUT_MS = 15_000;
const STALE_LOCK_MS = 30_000;
const LOCK_WRITE_MS = 2_000;
const CANCEL_TIMEOUT_MS = 3000;
export const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

/** The absolute entries of a PATH. A relative or an empty entry names the folder that Pi is opened in, and that folder
 * must not choose a program. */
function absoluteFolders(path = ""): string[] {
  return path.split(delimiter).filter(isAbsolute);
}

/** The PATH to hand to a program: only the absolute entries of `path`, or the system's folders when it has none, since
 * an empty PATH would name the opened folder again. */
function absolutePath(path?: string): string {
  return absoluteFolders(path).join(delimiter) || "/usr/bin:/bin";
}

/** The program an absolute entry of `path` holds. */
export function programOnPath(name: string, path = process.env.PATH): string | undefined {
  return absoluteFolders(path)
    .map((folder) => join(folder, name))
    .find((file) => {
      try {
        accessSync(file, constants.X_OK);
        return statSync(file).isFile();
      } catch {
        return false;
      }
    });
}

/** macOS's launchctl by its full path, or the one that `<ENV>_LAUNCHCTL` names. */
export const launchctl = () => env("LAUNCHCTL") ?? "/bin/launchctl";

const SYSTEM_PYTHON = "/usr/bin/python3";
const systemPython = existsSync(SYSTEM_PYTHON) ? SYSTEM_PYTHON : (programOnPath("python3") ?? SYSTEM_PYTHON);

/** macOS's own python3 runs the endpoint, so removing another Python leaves the bridge working. A path in
 * `<ENV>_PYTHON` means that path from the folder this session is opened in, and a bare name the program that an absolute
 * entry of PATH holds. Both are settled here, because the endpoint starts in another folder and can get a shorter PATH. */
export function python(environment: Record<string, string | undefined> = process.env): string {
  const named = environment[`${ENV}_PYTHON`];
  if (!named) return systemPython;
  return named.includes("/") ? resolve(named) : (programOnPath(named, absolutePath(environment.PATH)) ?? named);
}

// ── Who may own the endpoint ─────────────────────────────────────────────────────────────────────────────────

/** The variable a subagent launcher sets to 1 on every run it starts. */
export const DELEGATED_VARIABLE = "PI_DELEGATED_RUN";

/** A word for a command a person copies: `text` in single quotes, each single quote in it written as '\'', so the
 * shell reads it as one word whatever it holds, a space or a quote included. */
export function shellQuote(text: string): string {
  return `'${text.replace(/'/g, "'\\''")}'`;
}

/** This package's setup by its full path, so a command that a message names runs from any folder. */
const SETUP = shellQuote(join(ROOT, "script", "setup"));

/** The command that starts the endpoint outside a Pi that may not own it, as an error message names it, with the
 * package folder quoted so it runs as printed from any folder. */
export const START_COMMAND = `${SETUP} --start-endpoint`;

/** Why a Pi may not own the endpoint: a delegated run, or a state folder it cannot write (with the system's code). */
export type NotOwner = { delegated: true } | { delegated: false; code: string };

/** Why this Pi may not own the endpoint, or null when it may. Two facts decide, both known without guessing: the
 * delegated-run marker in `environment`, and whether this Pi can write the state folder `state`. A Pi shows it can by
 * creating the folder when it is missing (makePrivateDir) and then by the system's own answer for the folder
 * (access(2)); a refusal of either, such as an operating-system sandbox that refuses writes there, means it may not.
 * Every step that writes the state folder, takes a lock or starts a process calls this first, so nothing is started
 * before ownership is shown. A delegated run creates nothing. Otherwise, when the state folder is missing,
 * makePrivateDir creates it and every missing folder above it, each private (0o700); never throws. */
export function notOwner(
  environment: Record<string, string | undefined> = process.env,
  state: string = STATE_DIR,
): NotOwner | null {
  if (environment[DELEGATED_VARIABLE] === "1") return { delegated: true };
  try {
    makePrivateDir(state);
    accessSync(state, constants.W_OK);
    return null;
  } catch (error: any) {
    return { delegated: false, code: String(error?.code ?? "unknown") };
  }
}

/** Who a Pi that may not own the endpoint is, in an error message. */
function whoCannot(reason: NotOwner): string {
  return reason.delegated
    ? `a delegated run (${DELEGATED_VARIABLE}=1) never starts or replaces one`
    : `this Pi never starts or replaces one, because its state folder ${STATE_DIR} is not writable (${reason.code})`;
}

// ── The endpoint ─────────────────────────────────────────────────────────────────────────────────────────────

export type Status = {
  package?: string;
  protocol?: number;
  version?: string;
  pid?: number;
  pgid?: number;
  instance?: string;
  draining?: boolean;
  state_dir?: string;
  sandbox_usage_dir?: string;
  root?: string;
  code?: string;
  exit_idle_seconds?: number;
  sessions?: { conversation?: string | null; state?: string }[];
  service?: boolean;
  keychain_locked?: boolean;
};

/** The login Keychain, where the CLI may keep its sign-in: `~/Library/Keychains/login.keychain-db`. */
function loginKeychain(environment: Record<string, string | undefined> = process.env): string {
  return join(environment.HOME || homedir(), "Library", "Keychains", "login.keychain-db");
}

/**
 * Whether this session can use the login Keychain, by endpoint/core/keychain_question.py, which opens no password
 * prompt, or by the program `<ENV>_SECURITY` names, asked as `security show-keychain-info`. "none" when there is
 * no login Keychain file (or not macOS), so it is not asked; "usable" when it answers; "locked" when macOS refuses to
 * ask (errSecInteractionNotAllowed, -25308, "User interaction is not allowed"), as for a locked Keychain over SSH;
 * "unknown" with what it said otherwise.
 */
type KeychainState = { state: "none" | "usable" | "locked" } | { state: "unknown"; said: string };

function keychainAnswer(ok: boolean, stdout: string, stderr: string, fallback: string): KeychainState {
  if (ok) return { state: "usable" };
  const said = `${stderr} ${stdout}`.trim() || fallback;
  if (/User interaction is not allowed|-25308/.test(said)) return { state: "locked" };
  return { state: "unknown", said };
}

/** The program and arguments that ask about the Keychain in `file`. A name without a folder means the program that an
 * absolute entry of PATH holds; undefined when there is none. */
function keychainQuestion(
  file: string,
  environment: Record<string, string | undefined>,
): [string, string[]] | undefined {
  const ask = ["show-keychain-info", file];
  const named = environment[`${ENV}_SECURITY`];
  if (!named) return [systemPython, ["-I", "-B", join(ROOT, "endpoint", "core", "keychain_question.py"), ...ask]];
  const program = named.includes("/") ? named : programOnPath(named, environment.PATH);
  return program ? [program, ask] : undefined;
}

export function keychainState(environment: Record<string, string | undefined> = process.env): KeychainState {
  if (process.platform !== "darwin") return { state: "none" };
  const file = loginKeychain(environment);
  if (!existsSync(file)) return { state: "none" };
  const question = keychainQuestion(file, environment);
  if (!question) return { state: "unknown", said: `${ENV}_SECURITY names no program on PATH` };
  const [program, args] = question;
  const out = spawnSync(program, args, {
    encoding: "utf8",
    env: { ...environment, PATH: absolutePath(environment.PATH) },
    timeout: 5_000,
  });
  return keychainAnswer(
    out.status === 0,
    out.stdout ?? "",
    out.stderr ?? "",
    out.error?.message ?? `exit ${out.status}`,
  );
}

/** Whether an endpoint with this environment can read the CLI's sign-in only in the desktop session. */
async function desktopSignInNeeded(environment: Record<string, string | undefined> = process.env): Promise<boolean> {
  if (process.platform !== "darwin" || signInFile(environment)) return false;
  const file = loginKeychain(environment);
  if (!existsSync(file)) return false;
  const question = keychainQuestion(file, environment);
  if (!question) return false;
  const [program, args] = question;
  return await new Promise((resolve) => {
    try {
      const env = { ...environment, PATH: absolutePath(environment.PATH) };
      execFile(program, args, { env, timeout: 5_000 }, (error, out, err) => {
        resolve(keychainAnswer(!error, out, err, error?.message ?? "").state === "locked");
      });
    } catch {
      resolve(false);
    }
  });
}

/** An answer about the login Keychain, younger than this, holds for the whole Pi process. */
const KEYCHAIN_ANSWER_MS = 10 * 60_000;
// This package's own, kept in the process because Pi loads the extension again for a new conversation.
const KEYCHAIN_ANSWER = Symbol.for(`${PACKAGE}.login-keychain-locked`);

/**
 * Whether only the desktop session can use the CLI's sign-in: it has no sign-in file, and macOS will not open the login
 * Keychain here, as over SSH. There each question of the CLI makes the Keychain service open a password prompt that
 * nobody can answer, and hundreds of them in a minute came before crashes of that service. The answer holds for the Pi
 * process, also in a new conversation, for KEYCHAIN_ANSWER_MS; then this package asks again.
 */
export async function signInOnlyOnDesktop(): Promise<boolean> {
  if (process.platform !== "darwin" || signInFile()) return false;
  const shared = globalThis as Record<symbol, { at: number; locked: Promise<boolean> } | undefined>;
  let known = shared[KEYCHAIN_ANSWER];
  if (!known || Date.now() - known.at >= KEYCHAIN_ANSWER_MS) {
    known = { at: Date.now(), locked: desktopSignInNeeded() };
    shared[KEYCHAIN_ANSWER] = known;
  }
  return await known.locked;
}

/** Where the CLI may keep a sign-in outside the login Keychain and read it without the Keychain: bridge.json
 * `signInFiles`, or the files `<ENV>_SIGN_IN_FILES` lists (separated by the path delimiter, `:`) when it is set, even
 * empty. `~/` means HOME, and a relative path means that path from the current folder. */
export function signInFiles(environment: Record<string, string | undefined> = process.env): string[] {
  const given = environment[`${ENV}_SIGN_IN_FILES`];
  const listed: string[] =
    given !== undefined
      ? given.split(delimiter).filter(Boolean)
      : Array.isArray(CONFIG.signInFiles)
        ? CONFIG.signInFiles.map(String)
        : [];
  const home = environment.HOME || homedir();
  return listed.map((entry) => (entry.startsWith("~/") ? join(home, entry.slice(2)) : resolve(entry)));
}

/** The first of `signInFiles` that is a file this process can read and that is not empty: the CLI has a sign-in there
 * that it reads without the login Keychain. Whether that sign-in still works is not known. A missing, empty or
 * unreadable file is no evidence of anything, and gives undefined. */
export function signInFile(environment: Record<string, string | undefined> = process.env): string | undefined {
  return signInFiles(environment).find((file) => {
    try {
      accessSync(file, constants.R_OK);
      const found = statSync(file);
      return found.isFile() && found.size > 0;
    } catch {
      return false;
    }
  });
}

/** Whether the CLI's sign-in cannot be read in this session: no sign-in file it reads without the Keychain, and a
 * login Keychain macOS will not open here (as over SSH). Asks about the Keychain only when there is no such file. */
export function signInUnreadableHere(environment: Record<string, string | undefined> = process.env): boolean {
  return !signInFile(environment) && keychainState(environment).state === "locked";
}

/** The endpoint a conversation in progress started on, and the conversation whose session it holds. */
export type Bound = { pid: number; instance: string; conversation: string };

/** A route that only the endpoint named by `instance` can act on; null without a usable instance id. */
export function instancePath(instance: unknown, path: string): string | null {
  return typeof instance === "string" && /^[0-9a-f]{32}$/.test(instance) ? `/_pi/instance/${instance}${path}` : null;
}

/** What Pi and setup say about an endpoint whose /status names no usable instance id, or no state folder: they send it no
 * control request, since nothing would show which endpoint acts on it. */
export function unidentifiedEndpointNote(): string {
  return formatMessage("unidentifiedEndpoint");
}

/** The package's endpoint code files, as the endpoint's code_files lists them: bridge.json, package.json,
 * package-lock.json and messages.json, and every file under endpoint/ except Python caches and hidden files, sorted, with "/" separators. */
export function codeFiles(root: string = ROOT): string[] {
  const found = ["bridge.json", "package.json", "package-lock.json", "messages.json"].filter((name) => {
    try {
      return statSync(join(root, name)).isFile();
    } catch {
      return false;
    }
  });
  const walk = (relative: string): void => {
    for (const entry of readdirSync(join(root, relative), { withFileTypes: true })) {
      if (entry.name.startsWith(".") || entry.name === "__pycache__") continue;
      const path = `${relative}/${entry.name}`;
      if (entry.isDirectory()) walk(path);
      else if (entry.isFile() && !entry.name.endsWith(".pyc")) found.push(path);
    }
  };
  try {
    walk("endpoint");
  } catch {
    // No endpoint folder: the identity covers the files above.
  }
  return found.sort();
}

/** SHA-256 over each endpoint code file's relative path and contents, as the endpoint's code_digest computes it, so
 * a running endpoint is reused only when it runs exactly the code now on disk. A test checks that both agree. */
export function codeDigest(root: string = ROOT): string {
  const digest = createHash("sha256");
  for (const relative of codeFiles(root)) {
    digest.update(`${relative}\0`);
    digest.update(readFileSync(join(root, relative)));
    digest.update("\0");
  }
  return digest.digest("hex");
}

/** This file's text on disk, or null when it cannot be read, as while an update replaces it. */
function installedSource(): string | null {
  try {
    return readFileSync(join(ROOT, "extensions", "endpoint.ts"), "utf8");
  } catch {
    return null;
  }
}

const LOADED_SOURCE = installedSource();

/** Whether an update changed this file since this Pi loaded it. Such a Pi may compute the code identity in another way
 * than the installed code, so it cannot tell an old endpoint from the current one. It never asks an endpoint to drain:
 * the replacement would look wrong to it too, and it would drain that one as well, without end. */
function outdated(): boolean {
  return LOADED_SOURCE === null || installedSource() !== LOADED_SOURCE;
}

function reloadNeeded(): Error {
  return new Error(formatMessage("sessionOutdated", { package: PACKAGE }));
}

/** What makes a running endpoint this extension's own, as the endpoint reports it on /status. */
export function endpointIdentity(): { state_dir: string; root: string; code: string } {
  return { state_dir: realPath(STATE_DIR), root: realPath(ROOT), code: codeDigest() };
}

/** Why a running endpoint of this package is not this extension's own, or null when it is. */
export function identityMismatch(
  found: Status,
  mine: { state_dir: string; root: string; code: string } = endpointIdentity(),
): string | null {
  if (found.state_dir !== mine.state_dir)
    return `it writes the state folder ${found.state_dir ?? "(not reported)"}, and this Pi uses ${mine.state_dir}`;
  if (found.root !== mine.root)
    return `it runs from the package folder ${found.root ?? "(not reported)"}, and this Pi loads ${mine.root}`;
  if (found.code !== mine.code)
    return "it runs other endpoint code than this package's files on disk (an update since it started)";
  return null;
}

/** What answers on the endpoint's port: "none" only when nothing listens (the connection is refused); "silent" when
 * something listens but gives no readable answer in time (a busy, starting or exiting endpoint); "foreign" when a
 * program that is not this package's endpoint answers; "ours" with the status of an endpoint of this package. */
type Probe =
  | { kind: "none" }
  | { kind: "silent"; reason: string }
  | { kind: "foreign" }
  | { kind: "ours"; status: Status };

export async function probe(origin = ORIGIN, remainingMs = STATUS_TIMEOUT_MS): Promise<Probe> {
  let response: Response;
  try {
    response = await local.fetch(`${origin}/status`, {
      signal: AbortSignal.timeout(Math.min(STATUS_TIMEOUT_MS, remainingMs)),
    });
    if (!response.ok) return { kind: "foreign" };
  } catch (error: any) {
    return error?.cause?.code === "ECONNREFUSED" ? { kind: "none" } : { kind: "silent", reason: silentReason(error) };
  }
  try {
    const body = (await response.json()) as Status;
    return body?.package === PACKAGE ? { kind: "ours", status: body } : { kind: "foreign" };
  } catch (error: any) {
    if (error?.name === "TimeoutError" || error?.name === "AbortError")
      return { kind: "silent", reason: silentReason(error) };
    return { kind: "foreign" };
  }
}

/** What a status request that got no readable answer met, worded to follow a count ("3 were reset"). */
function silentReason(error: any): string {
  if (error?.name === "TimeoutError") return `got no answer within ${STATUS_TIMEOUT_MS / 1000} s`;
  const code = error?.cause?.code;
  // Node gives both this code. Only a reset the system reported names the system call that met it.
  if (code === "ECONNRESET") return error.cause.syscall ? "were reset" : "were closed without an answer";
  return `failed (${code ?? error?.name ?? "unknown error"})`;
}

/** The status requests one wait for the endpoint made that got no readable answer, by what each got, and the longest
 * this Pi's own event loop was held up meanwhile: a Pi too busy to read an answer in time counts it as unanswered too.
 * The error after the start limit gives both. Evidence only; it changes no decision. Call `stop` when the wait ends. */
class SilentProbes {
  private readonly got = new Map<string, number>();
  private readonly delay = monitorEventLoopDelay();

  constructor() {
    this.delay.enable();
  }

  note(found: Probe): Probe {
    if (found.kind === "silent") this.got.set(found.reason, (this.got.get(found.reason) ?? 0) + 1);
    return found;
  }

  stop(): void {
    this.delay.disable();
  }

  /** For example "16 unanswered status requests: 16 got no answer within 0.8 s; this Pi's event loop was held up for
   * at most 12 ms at a time". */
  toString(): string {
    const total = [...this.got.values()].reduce((sum, count) => sum + count, 0);
    const each = [...this.got].map(([reason, count]) => `${count} ${reason}`).join(", ");
    const held = Math.round(this.delay.max / 1e6);
    return (
      `${total} unanswered status request${total === 1 ? "" : "s"}${each ? `: ${each}` : ""}; ` +
      `this Pi's event loop was held up for at most ${held} ms at a time`
    );
  }
}

/** An endpoint on another state folder belongs to another Pi, including when it reports no folder. */
function differentState(found: Status): boolean {
  return found.state_dir !== realPath(STATE_DIR);
}

function stateConflict(found: Status): Error {
  return new Error(
    `${PACKAGE}'s endpoint on port ${PORT} uses state folder ${found.state_dir ?? "(not reported)"}, ` +
      `and this Pi uses ${realPath(STATE_DIR)}; set ${ENV}_PORT to a different port`,
  );
}

/** A delegated Pi checks the wire identity without reading either checkout's state folder. */
export function whyNotMine(found: Status, bound?: Bound, delegated = false): string | null {
  if (!delegated && differentState(found))
    return `it writes the state folder ${found.state_dir ?? "(not reported)"}, and this Pi uses ${realPath(STATE_DIR)}`;
  if (!instancePath(found.instance, "/v1/hold")) return unidentifiedEndpointNote();
  if (found.protocol !== PROTOCOL)
    return `it speaks protocol ${found.protocol ?? "unknown"}, and this Pi speaks ${PROTOCOL}`;
  // A conversation in progress stays with the endpoint it started on (its pid and instance), even after an update changed the
  // files on disk, but only while that endpoint still holds a live session for the conversation (its /status lists
  // one): that session has the conversation's held tool calls. Once the session has ended, however it ended, the
  // conversation's next request gets the identity check like a new one, and so a new endpoint once that one has
  // finished.
  if (
    bound !== undefined &&
    found.pid === bound.pid &&
    found.instance === bound.instance &&
    (found.sessions ?? []).some(
      (session) => session?.conversation === bound.conversation && (!found.draining || session.state === "held"),
    )
  )
    return null;
  // A draining endpoint starts no new session: it finishes the turns it has admitted, then exits.
  if (found.draining === true) return "it is finishing its open turns before it exits";
  if (delegated) return null;
  // An outdated Pi goes by the protocol, checked above. A newer Pi or setup replaces an endpoint that runs old code.
  const mine = endpointIdentity();
  const mismatch = identityMismatch(found, outdated() && found.code ? { ...mine, code: found.code } : mine);
  if (mismatch) return mismatch;
  if (found.keychain_locked === true) return "it started without access to the login Keychain";
  return null;
}

/** Whether `found` is the endpoint a conversation in progress is on (`bound`: the same process and instance) and still
 * serves it. Such a request reaches it without the start lock, which holds back new starts only: setup holds that lock
 * while it waits for a running endpoint's open turns, and a held tool call's result is one of them. */
function stillServes(found: Status, bound: Bound | undefined, delegated = false): boolean {
  return (
    bound !== undefined &&
    found.pid === bound.pid &&
    found.instance === bound.instance &&
    whyNotMine(found, bound, delegated) === null
  );
}

function alive(pid: number): boolean {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error: any) {
    return error?.code === "EPERM";
  }
}

const PROCESS_TABLE = join(ROOT, "endpoint", "core", "process_table.py");

/** Whether the named process and start time still match. Falls back to the kernel process table when `/bin/ps` cannot
 * run (such as inside a macOS sandbox), and to an answering pid when neither can tell. */
export function processRunning(pid: number, start: number): boolean {
  if (!Number.isInteger(pid) || pid <= 0 || !Number.isFinite(start) || !alive(pid)) return false;
  const listed = spawnSync("/bin/ps", ["-o", "stat=,lstart=", "-p", String(pid)], {
    encoding: "utf8",
    env: { LC_ALL: "C", PATH: "/usr/bin:/bin", TZ: "UTC0" },
  });
  const [state, , month, day, time, year] = String(listed.stdout ?? "")
    .trim()
    .split(/\s+/);
  if (state) {
    if (state.startsWith("Z")) return false;
    const observed = Date.parse(`${month} ${day} ${year} ${time} UTC`) / 1000;
    return Number.isNaN(observed) || Math.abs(observed - start) <= 3;
  }
  if (!listed.error) return false;
  const inspected = spawnSync(systemPython, ["-B", PROCESS_TABLE, "info", String(pid)], {
    encoding: "utf8",
    env: endpointEnvironment(),
  });
  if (inspected.error || inspected.status !== 0) return true;
  const fields = String(inspected.stdout ?? "")
    .trim()
    .split(/\s+/);
  if (fields.length < 3 || !fields[2]) return false;
  if (fields[2].startsWith("Z")) return false;
  const observed = fields[3] ? Number(fields[3]) : Number.NaN;
  return Number.isNaN(observed) || Math.abs(observed - start) <= 3;
}

const PROCESS_STARTED = Math.round(Date.now() / 1000 - process.uptime());
type SupervisorIdentity = { pid: number; start: number };

/** The token of each lock this process holds, by path, so it drops only its own. */
const heldLocks = new Map<string, string>();

/** The held-lock maps of every module instance in this process that holds a lock now, kept on a process-wide key so a
 * /reload, which loads this file again, adds its map instead of another exit listener. */
const LOCKS_AT_EXIT = Symbol.for(`${PACKAGE}.locks-held-at-exit`);

/** Whether a lock record names a supervisor that still runs: such a lock outlives its holder on purpose. */
function guardedBySupervisor(held: any): boolean {
  const supervisors = Array.isArray(held?.supervisors) ? held.supervisors : [];
  return supervisors.some((each: any) => processRunning(Number(each?.pid), Number(each?.start)));
}

/** Add this module's held locks to the exit cleanup, which drops every lock the process still holds when it exits. A
 * Pi that ends in the middle of a job, such as a short run that exits while its usage read is still going, would
 * otherwise leave a lock naming a process that no longer runs. A lock a live supervisor guards stays for the
 * supervisor and the usual recovery. An exit listener runs synchronously, so each lock is checked and removed with
 * synchronous calls. */
function registerHeldLocks(): void {
  const registry = globalThis as Record<symbol, Set<Map<string, string>> | undefined>;
  let maps = registry[LOCKS_AT_EXIT];
  if (!maps) {
    const created = new Set<Map<string, string>>();
    maps = created;
    registry[LOCKS_AT_EXIT] = created;
    process.on("exit", () => {
      for (const held of created) {
        for (const [path, token] of held) {
          try {
            const record = JSON.parse(readFileSync(path, "utf8"));
            if (record.token === token && !guardedBySupervisor(record)) unlinkSync(path);
          } catch {
            // Already gone, or no longer this process's lock.
          }
        }
      }
    });
  }
  maps.add(heldLocks);
}

/** Take this module's held locks out of the exit cleanup once it holds none. */
function unregisterHeldLocks(): void {
  if (heldLocks.size === 0)
    (globalThis as Record<symbol, Set<Map<string, string>> | undefined>)[LOCKS_AT_EXIT]?.delete(heldLocks);
}

/** Take a lock file, or report that another holder has it. A live recorded supervisor keeps the lock even after
 * the holder dies. A live holder whose start time matches the record keeps it regardless of age, and a dead one leaves
 * it stale. A record without a start time names no process for certain, so it is also stale after `STALE_LOCK_MS`. An
 * empty or unreadable lock is stale after `LOCK_WRITE_MS`. */
export function takeLock(path: string): boolean {
  const token = randomBytes(8).toString("hex");
  try {
    const fd = openSync(path, "wx", 0o600);
    writeSync(fd, JSON.stringify({ pid: process.pid, start: PROCESS_STARTED, at: Date.now(), token }));
    closeSync(fd);
    heldLocks.set(path, token);
    registerHeldLocks();
    return true;
  } catch (error: any) {
    if (error?.code !== "EEXIST") throw error;
  }
  try {
    const age = Date.now() - statSync(path).mtimeMs;
    let held: any = null;
    try {
      held = JSON.parse(readFileSync(path, "utf8"));
    } catch {
      // Empty or partly written: its holder may still be writing it.
    }
    const supervisors = Array.isArray(held?.supervisors) ? held.supervisors : [];
    const protectedStart = supervisors.some((each: any) => processRunning(Number(each?.pid), Number(each?.start)));
    const hasStart = Number.isFinite(held?.start);
    const owner = hasStart ? processRunning(Number(held.pid), Number(held.start)) : alive(Number(held?.pid));
    const stale = held ? !protectedStart && (!owner || (!hasStart && age > STALE_LOCK_MS)) : age > LOCK_WRITE_MS;
    if (stale) {
      unlinkSync(path);
      return takeLock(path);
    }
  } catch {
    // Removed meanwhile: try again on the next round.
  }
  return false;
}

/** A read-only look at an endpoint start lock. A caller that cannot own the endpoint never takes or changes it. */
function startLockLive(path: string): boolean {
  try {
    const age = Date.now() - statSync(path).mtimeMs;
    try {
      const held = JSON.parse(readFileSync(path, "utf8"));
      const supervisors = Array.isArray(held?.supervisors) ? held.supervisors : [];
      if (supervisors.some((each: any) => processRunning(Number(each?.pid), Number(each?.start)))) return true;
      return Number.isFinite(held.start)
        ? processRunning(Number(held.pid), Number(held.start))
        : age <= STALE_LOCK_MS && alive(Number(held.pid));
    } catch {
      return age <= LOCK_WRITE_MS;
    }
  } catch {
    return false;
  }
}

/** Keep the start lock while a supervisor cleans up after its caller has gone. The caller has not told it to fork yet. */
function protectStartLock(path: string, identity: SupervisorIdentity): void {
  const held = JSON.parse(readFileSync(path, "utf8"));
  if (held.token !== heldLocks.get(path)) throw new Error("the endpoint start lock changed before the start");
  const supervisors = Array.isArray(held.supervisors) ? held.supervisors : [];
  const record = JSON.stringify({ ...held, supervisors: [...supervisors, identity] });
  for (;;) {
    const temporary = `${path}.${randomBytes(8).toString("hex")}.tmp`;
    let fd: number;
    try {
      fd = openSync(temporary, "wx", 0o600);
    } catch (error: any) {
      if (error?.code === "EEXIST") continue;
      throw error;
    }
    try {
      try {
        writeFileSync(fd, record);
      } finally {
        closeSync(fd);
      }
      if (JSON.parse(readFileSync(path, "utf8")).token !== heldLocks.get(path))
        throw new Error("the endpoint start lock changed before the start");
      renameSync(temporary, path);
      return;
    } finally {
      rmSync(temporary, { force: true });
    }
  }
}

/** Remove a lock this process holds. A lock another holder took since is left alone. */
export function dropLock(path: string): void {
  const token = heldLocks.get(path);
  heldLocks.delete(path);
  unregisterHeldLocks();
  try {
    if (token && JSON.parse(readFileSync(path, "utf8")).token === token) unlinkSync(path);
  } catch {
    // Already gone, or not this process's lock.
  }
}

export async function post(
  path: string,
  body: unknown,
  origin = ORIGIN,
  remainingMs = CANCEL_TIMEOUT_MS,
): Promise<Json | null> {
  try {
    const response = await local.fetch(`${origin}${path}`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(Math.min(CANCEL_TIMEOUT_MS, remainingMs)),
    });
    const answer = (await response.json()) as Json;
    return response.ok || answer?.ignored === true || (response.status === 409 && answer?.draining === true)
      ? answer
      : null;
  } catch {
    // The endpoint is down or slow. Its own backstop ends the session; nothing here retries.
    return null;
  }
}

/** Make sure this Pi's own endpoint runs and name `processId` (the `x-pi-process` form) as a holder of it. A
 * confirmed draining answer or a replacement that ignores the request takes no hold: ensure again and retry. A
 * confirmed hold ends it, including one the endpoint has in memory but has not recorded to disk. An unconfirmed
 * answer throws. `ensure` and `send` are replaced by tests. */
export async function holdEndpointFor(
  processId: string,
  ensure: () => Promise<Status> = () => ensureEndpoint(),
  send: (path: string, body: unknown) => Promise<Json | null> = post,
): Promise<void> {
  for (;;) {
    const endpoint = await ensure();
    const path = instancePath(endpoint.instance, "/v1/hold");
    if (!path) throw new Error(unidentifiedEndpointNote());
    const answer = await send(path, { holders: [processId] });
    if (answer?.ignored === true) continue;
    if (!answer || answer.instance !== endpoint.instance)
      throw new Error(`${PACKAGE}'s endpoint did not confirm the hold`);
    if (answer.draining === true) continue;
    if (!Array.isArray(answer.holders) || typeof answer.recorded !== "boolean")
      throw new Error(`${PACKAGE}'s endpoint did not confirm the hold`);
    return;
  }
}

/** The last line of a log file, for an error message. */
function lastLine(path: string): string {
  try {
    const lines = readFileSync(path, "utf8").trim().split("\n");
    // Without the time stamp and the package name the endpoint puts first.
    return lines[lines.length - 1]
      .replace(/^\d{4}-\d\d-\d\dT\S+ /, "")
      .replace(`${PACKAGE}: `, "")
      .slice(0, 300);
  } catch {
    return "see its log";
  }
}

/** Make sure this package's endpoint answers on the port, starting it when nothing does. A Pi that may not own the
 * endpoint (`notOwner`, read from `environment`) only uses one that answers. A state folder that turns out not to be
 * writable while starting is named as the cause, and nothing is started. */
export async function ensureEndpoint(
  log: (line: string) => void = () => {},
  bound?: Bound,
  environment: Record<string, string | undefined> = process.env,
  registerSupervisor?: (identity: SupervisorIdentity) => () => void,
): Promise<Status> {
  const reason = notOwner(environment);
  if (reason) return await useEndpoint(reason, bound);
  try {
    // The check of the job and the wait for the service share the start's time.
    const deadline = Date.now() + START_TIMEOUT_MS;
    const here = await serviceHere(deadline);
    if (here) return await useService(log, bound, here.unchecked, deadline);
    return await startEndpoint(log, bound, registerSupervisor);
  } catch (error: any) {
    if (error?.code === "EACCES" || error?.code === "EPERM" || error?.code === "EROFS")
      return await useEndpoint({ delegated: false, code: error.code }, bound);
    throw error;
  }
}

/** For a Pi that may not own the endpoint: this Pi's own endpoint when one answers; else one error that says why and
 * names the start command. It takes no lock, creates no folder, starts nothing and asks no endpoint to exit. An
 * endpoint that listens but does not answer yet (one starting) is waited for up to START_TIMEOUT_MS, the start path's
 * own limit. */
async function useEndpoint(reason: NotOwner, bound?: Bound): Promise<Status> {
  const silent = new SilentProbes();
  try {
    return await waitForEndpoint(reason, silent, bound);
  } finally {
    silent.stop();
  }
}

async function waitForEndpoint(reason: NotOwner, silent: SilentProbes, bound?: Bound): Promise<Status> {
  const deadline = Date.now() + START_TIMEOUT_MS;
  let handover = false;
  for (;;) {
    const found = silent.note(await probe());
    if (found.kind === "foreign")
      throw new Error(`port ${PORT} is in use by a program that is not ${PACKAGE}'s endpoint`);
    if (found.kind === "ours") {
      const why = whyNotMine(found.status, bound, reason.delegated);
      if (!why) {
        if (reason.delegated || stillServes(found.status, bound)) return found.status;
        if (!startLockLive(join(STATE_DIR, "endpoint.lock"))) return found.status;
        if (Date.now() < deadline) {
          await sleep(150);
          continue;
        }
        throw new Error(`${PACKAGE}'s endpoint is still starting; retry`);
      }
      if (!reason.delegated && differentState(found.status)) throw stateConflict(found.status);
      if (!instancePath(found.status.instance, "/v1/hold"))
        throw new Error(`${PACKAGE}'s endpoint on port ${PORT}: ${unidentifiedEndpointNote()}`);
      // A draining endpoint is being replaced once its admitted turns end: wait for the replacement within the start
      // limit. A delegated run waits only for an endpoint that speaks this Pi's protocol.
      if (found.status.draining === true && (!reason.delegated || found.status.protocol === PROTOCOL)) {
        handover = true;
      } else {
        throw new Error(
          `${PACKAGE}'s endpoint on port ${PORT} is not this Pi's (${why}), and ${whoCannot(reason)}; ` +
            `run ${START_COMMAND} to replace it`,
        );
      }
    }
    if ((found.kind === "none" && !handover) || Date.now() >= deadline) {
      const what =
        found.kind === "none"
          ? `no ${PACKAGE} endpoint is running${reason.delegated ? " for this delegated run" : ""}`
          : found.kind === "ours" && found.status.draining === true
            ? `${PACKAGE}'s endpoint on port ${PORT} is still finishing its open turns after ${START_TIMEOUT_MS / 1000} s, and no replacement answers yet`
            : `${PACKAGE}'s endpoint on port ${PORT} did not answer within ${START_TIMEOUT_MS / 1000} s (${silent})`;
      throw new Error(`${what}, and ${whoCannot(reason)}; start it with ${START_COMMAND}`);
    }
    await sleep(150);
  }
}

function packageFolderConflict(): Error {
  return new Error(
    `${PACKAGE}'s endpoint on port ${PORT} runs from another package folder. Set ${ENV}_PORT to a different port.`,
  );
}

/** launchctl's exit code when launchd has no such job: `launchctl print` says "Could not find service". */
export const LAUNCHD_NOT_FOUND = 113;

/** What `launchctl print` exiting with `code`, or ended by `signal`, says of the job: loaded (exit 0), not loaded
 * (LAUNCHD_NOT_FOUND), or, as a string, why it tells nothing: it ended by a signal or exited with another code. */
export function launchctlAnswer(code: number | null, signal: string | null): boolean | string {
  if (code === 0) return true;
  if (code === LAUNCHD_NOT_FOUND) return false;
  return signal ? `launchctl ended by ${signal}` : `launchctl exited with ${code}`;
}

const START_SUPERVISOR = join(ROOT, "endpoint", "core", "start_supervisor.py");
const endpointArgs = () => [
  python(),
  ENDPOINT,
  "serve",
  "--port",
  String(PORT),
  "--exit-idle",
  String(EXIT_IDLE_SECONDS),
];

/** Format one person-facing message from the package's messages.json by key. */
export function formatMessage(key: string, fields: Record<string, string> = {}): string {
  const messages: Record<string, string> = JSON.parse(readFileSync(join(ROOT, "messages.json"), "utf8"));
  return String(messages[key]).replace(/\{(\w+)\}/g, (match, name) =>
    Object.hasOwn(fields, name) ? fields[name] : match,
  );
}

function guiMessage(key: string, domain: string, detail = ""): Error {
  return new Error(formatMessage(key, { package: PACKAGE, domain, detail }));
}

/** One launchd job per start. Its wrapper owns the endpoint until exit; the caller-side supervisor can unload
 * exactly this job if the start fails before handoff. Neither process acts on another start’s label. */
async function guiJobPlist(
  args: string[],
  environment: Record<string, string | undefined>,
  label: string,
  deadline: number,
): Promise<string> {
  const envVars: Record<string, string> = {};
  for (const [key, value] of Object.entries(environment)) {
    if (keepsVariable(key, value)) envVars[key] = value;
  }
  if (!envVars.HOME) envVars.HOME = homedir();
  const logPath = join(STATE_DIR, "endpoint.log");
  const job = {
    Label: label,
    ProgramArguments: args,
    WorkingDirectory: realPath(ROOT),
    EnvironmentVariables: envVars,
    RunAtLoad: true,
    KeepAlive: false,
    ProcessType: "Interactive",
    StandardOutPath: logPath,
    StandardErrorPath: logPath,
  };
  return await new Promise((resolve, reject) => {
    const converted = execFile(
      "/usr/bin/plutil",
      ["-convert", "xml1", "-o", "-", "--", "-"],
      { timeout: Math.max(1, deadline - Date.now()) },
      (error, stdout, stderr) => {
        if (error || !stdout) reject(new Error(stderr.trim() || error?.message || "plutil returned no plist"));
        else resolve(stdout);
      },
    );
    converted.stdin?.on("error", () => {}); // The exit callback reports conversion failures.
    converted.stdin?.end(JSON.stringify(job));
  });
}

/** Whether launchd has this package's job loaded, as `launchctl print` tells; a string, why it could not tell. Only a
 * clear answer counts: a launchctl that could not run, ended by a signal or exited with any other code tells nothing.
 * launchctl runs as its own process, so Pi goes on serving while it answers. It has until `deadline`, the end of the
 * caller's START_TIMEOUT_MS: then it is stopped, and that is said. `<ENV>_LAUNCHCTL` names another launchctl, as for
 * setup. */
function serviceLoaded(deadline: number): Promise<boolean | string> {
  return new Promise((resolve) => {
    let timer: ReturnType<typeof setTimeout> | undefined;
    const done = (answer: boolean | string) => {
      clearTimeout(timer);
      resolve(answer);
    };
    let child: ChildProcess;
    try {
      child = spawn(launchctl(), ["print", `gui/${process.getuid?.() ?? 0}/${SERVICE_LABEL}`], {
        stdio: "ignore",
      });
    } catch (error: any) {
      done(`launchctl could not be run (${error?.code ?? error?.message})`);
      return;
    }
    child.once("error", (error: any) => done(`launchctl could not be run (${error?.code ?? error?.message})`));
    child.once("close", (code, signal) => done(launchctlAnswer(code, signal)));
    timer = setTimeout(
      () => {
        child.kill("SIGKILL");
        done(`launchctl did not answer within Pi's ${START_TIMEOUT_MS / 1000}-second start limit`);
      },
      Math.max(0, deadline - Date.now()),
    );
  });
}

/** This checkout's service, when one serves this Pi: its plist names this checkout, and launchd has the job loaded.
 * A plist launchd has not loaded, such as one a setup interrupted between unloading the old job and loading the new
 * one leaves, runs nothing, so Pi starts an endpoint on demand under the start lock, as with no plist. When launchctl
 * could not tell, the plist decides, and `unchecked` says why the job could not be checked. Another checkout's plist
 * on this port is a setting conflict, refused by the plist alone. */
async function serviceHere(deadline: number): Promise<{ unchecked: string | null } | null> {
  const service = readService();
  if (!service) return null;
  if (service.root !== realPath(ROOT)) {
    if (service.port === PORT) throw packageFolderConflict();
    return null;
  }
  const loaded = await serviceLoaded(deadline);
  if (loaded === false) return null;
  if (service.port !== PORT)
    throw new Error(
      `${PACKAGE}'s service uses port ${service.port}. Set ${ENV}_PORT to that port or rerun ${SETUP} --service.`,
    );
  return { unchecked: loaded === true ? null : loaded };
}

/** launchd is the only starter for this checkout when its job is loaded. `unchecked`: why whether it is loaded could
 * not be checked, named in the error when the service does not answer. It waits until `deadline`, the caller's
 * START_TIMEOUT_MS, which the check of the job has used part of, and asks the port at least once. */
async function useService(
  log: (line: string) => void,
  bound: Bound | undefined,
  unchecked: string | null,
  deadline: number,
): Promise<Status> {
  const silent = new SilentProbes();
  try {
    return await waitForService(log, bound, unchecked, deadline, silent);
  } finally {
    silent.stop();
  }
}

async function waitForService(
  log: (line: string) => void,
  bound: Bound | undefined,
  unchecked: string | null,
  deadline: number,
  silent: SilentProbes,
): Promise<Status> {
  let drained: string | undefined;
  for (let first = true; first || Date.now() < deadline; first = false) {
    const found = silent.note(await probe());
    if (found.kind === "foreign")
      throw new Error(`port ${PORT} is in use by a program that is not ${PACKAGE}'s endpoint`);
    if (found.kind === "ours") {
      const status = found.status;
      if (status.root !== realPath(ROOT)) throw packageFolderConflict();
      if (differentState(status)) throw stateConflict(status);
      const why = whyNotMine(status, bound);
      if (!why) return status;
      const path = instancePath(status.instance, "/v1/drain");
      if (!path) throw new Error(unidentifiedEndpointNote());
      if (!status.draining && drained !== status.instance) {
        if (outdated()) throw reloadNeeded();
        log(`${PACKAGE}'s service: asking the endpoint to finish and exit.`);
        const answer = await post(path, { protocol: -1, release_port: true });
        if (answer?.instance === status.instance && answer?.draining === true) drained = status.instance;
      }
    }
    await sleep(150);
  }
  throw new Error(
    unchecked === null
      ? `${PACKAGE}'s service did not answer with this package's code (${silent}). Check it with ${SETUP} --check.`
      : `${PACKAGE}'s service did not answer with this package's code (${silent}), and whether launchd has it loaded could not be checked: ${unchecked}. Check it with ${SETUP} --check.`,
  );
}

/** A supervisor keeps the group leader as its own child until cleanup or a confirmed handoff. */
class Spawned {
  readonly child: ChildProcess;
  readonly ended: Promise<void>;
  pid: number | undefined;
  begun = false;
  release: (() => void) | undefined;
  private pending: { resolve: (answer: Json) => void; reject: (error: Error) => void } | undefined;
  private failure: Error | undefined;
  private output = "";

  constructor(child: ChildProcess) {
    this.child = child;
    const fail = (error: Error) => {
      this.failure ??= error;
      this.pending?.reject(error);
      this.pending = undefined;
    };
    child.stdout?.setEncoding("utf8");
    child.stdout?.on("data", (chunk: string) => {
      this.output += chunk;
      let end = this.output.indexOf("\n");
      while (end >= 0) {
        const line = this.output.slice(0, end);
        this.output = this.output.slice(end + 1);
        try {
          const answer = JSON.parse(line) as Json;
          const pending = this.pending;
          this.pending = undefined;
          pending?.resolve(answer);
        } catch {
          fail(new Error("the endpoint start supervisor sent an unreadable answer"));
        }
        end = this.output.indexOf("\n");
      }
    });
    child.stdin?.on("error", fail);
    child.once("error", fail);
    this.ended = new Promise((resolve) => {
      child.once("close", (code, signal) => {
        fail(new Error(`the endpoint start supervisor exited (${signal ?? code ?? "unknown"})`));
        resolve();
      });
    });
    child.unref();
  }

  async request(command: string): Promise<Json> {
    if (this.failure) throw this.failure;
    if (!this.child.stdin || this.pending) throw new Error("the endpoint start supervisor is unavailable");
    return await new Promise((resolve, reject) => {
      this.pending = { resolve, reject };
      this.child.stdin?.write(`${command}\n`, (error) => {
        if (error && this.pending) {
          this.pending = undefined;
          reject(error);
        }
      });
    });
  }

  async finish(handoff: boolean): Promise<void> {
    this.child.ref();
    try {
      if (this.begun) {
        const result = await this.request(handoff ? "handoff" : "stop");
        if (result.error) throw new Error(String(result.error));
        if (handoff ? result.handed_off !== true : result.stopped !== true)
          throw new Error("the endpoint start supervisor did not confirm its work");
      }
    } finally {
      this.child.stdin?.end();
      await this.ended;
      this.release?.();
    }
  }
}

/** Start this package's endpoint, or find one that is this Pi's own.
 *
 * The rule: when a start returns, by any path, the only process it started that may still be running is the endpoint
 * it returns, with the launcher that runs it when one does (startedBy). Each supervisor retains its group leader until
 * it has stopped the group or handed the endpoint off. Cleanup ends before endpoint.lock is released and before the
 * start returns or throws. */
async function startEndpoint(
  log: (line: string) => void,
  bound?: Bound,
  registerSupervisor?: (identity: SupervisorIdentity) => () => void,
): Promise<Status> {
  const lock = join(STATE_DIR, "endpoint.lock");
  const start: Attempt = { spawned: [], locked: false };
  let returned: Status | undefined;
  let failed = false;
  let failure: unknown;
  const silent = new SilentProbes();
  try {
    returned = await attemptStart(log, bound, lock, start, silent, registerSupervisor);
  } catch (error) {
    failed = true;
    failure = error;
  } finally {
    silent.stop();
  }
  // Each other group is stopped first. The returned endpoint is handed off only when every other cleanup succeeded.
  let cleanup: unknown;
  try {
    const keep = returned && start.spawned.find((each) => startedBy(returned as Status, each));
    for (const each of start.spawned.filter((candidate) => candidate !== keep)) {
      try {
        await each.finish(false);
      } catch (error) {
        cleanup ??= error;
      }
    }
    if (keep) {
      try {
        await keep.finish(!cleanup);
      } catch (error) {
        cleanup ??= error;
      }
    }
  } finally {
    if (start.locked) dropLock(lock);
  }
  if (failed && cleanup && cleanup !== failure) {
    const message = (error: unknown) => (error instanceof Error ? error.message : String(error));
    throw new Error(`${message(failure)}; endpoint cleanup not confirmed: ${message(cleanup)}`, { cause: failure });
  }
  if (failed) throw failure;
  if (cleanup) throw cleanup;
  return returned as Status;
}

/** Whether the supervised leader is the endpoint, or leads its process group. */
function startedBy(status: Status, start: Spawned): boolean {
  return start.pid !== undefined && (status.pid === start.pid || status.pgid === start.pid);
}

/** What a start holds: every endpoint process it spawned, and whether it holds endpoint.lock. */
type Attempt = { spawned: Spawned[]; locked: boolean };

async function attemptStart(
  log: (line: string) => void,
  bound: Bound | undefined,
  lock: string,
  start: Attempt,
  silent: SilentProbes,
  registerSupervisor?: (identity: SupervisorIdentity) => () => void,
): Promise<Status> {
  const deadline = Date.now() + START_TIMEOUT_MS;
  let last: Probe = { kind: "none" };
  mkdirSync(STATE_DIR, { recursive: true, mode: 0o700 });
  while (Date.now() < deadline) {
    const found = silent.note(await probe());
    last = found;
    if (found.kind === "foreign")
      throw new Error(`port ${PORT} is in use by a program that is not ${PACKAGE}'s endpoint`);
    if (found.kind === "ours") {
      if (stillServes(found.status, bound)) return found.status;
      if (!start.locked && existsSync(lock)) {
        start.locked = takeLock(lock);
        if (!start.locked) await sleep(150);
        continue;
      }
      const here = await serviceHere(deadline);
      if (here) return await useService(log, bound, here.unchecked, deadline);
      const why = whyNotMine(found.status, bound);
      if (!why) return found.status;
      if (found.status.root !== realPath(ROOT) && found.status.service) throw packageFolderConflict();
      await makeWay(found.status, why, deadline, log);
      continue;
    }
    // Nothing listens, or something does not answer: try to start this Pi's own. A port another program holds makes
    // the new endpoint exit at once, with the reason in its log. The lock, once taken, is kept until the start ends.
    if (!start.locked) start.locked = takeLock(lock);
    if (!start.locked) {
      await sleep(150);
      continue;
    }
    // Setup can install the job while this Pi is waiting for the start lock.
    const here = await serviceHere(deadline);
    if (here) return await useService(log, bound, here.unchecked, deadline);
    const again = silent.note(await probe());
    last = again;
    if (again.kind === "ours" || again.kind === "foreign") continue;
    // The endpoint reads the sign-in with these variables, so they also decide where it starts.
    const environment = startEnvironment();
    const desktop = await desktopSignInNeeded(environment);
    if (Date.now() >= deadline) break;
    const domain = `gui/${process.getuid?.() ?? 0}`;
    let parameters = endpointArgs();
    let command = "start";
    if (desktop) {
      const label = `${GUI_START_LABEL}.${randomBytes(8).toString("hex")}`;
      const folder = join(STATE_DIR, label);
      const program = launchctl();
      const task = [program.includes("/") ? resolve(program) : program, `${domain}/${label}`, folder];
      try {
        const plist = await guiJobPlist(
          [systemPython, "-B", START_SUPERVISOR, "--desktop-job", ...task, ...parameters],
          environment,
          label,
          deadline,
        );
        command += ` ${JSON.stringify({ plist, deadline })}`;
      } catch (error) {
        throw guiMessage("guiStartFailed", domain, String(error));
      }
      parameters = ["--desktop-start", ...task];
    }
    log(`starting ${PACKAGE}'s endpoint on port ${PORT}${desktop ? ` in ${domain}` : ""}`);
    const out = openSync(join(STATE_DIR, "endpoint.log"), "a", 0o600);
    let child: ChildProcess;
    try {
      child = spawn(systemPython, ["-B", "-u", START_SUPERVISOR, ...parameters], {
        detached: true,
        // As launchd starts it. The folder this session is opened in can be private to the session, or gone before the
        // endpoint is.
        cwd: realPath(ROOT),
        stdio: ["pipe", "pipe", out],
        env: environment,
      });
    } finally {
      closeSync(out);
    }
    const each = new Spawned(child);
    start.spawned.push(each);
    if (child.pid !== undefined) {
      const identity = { pid: child.pid, start: Math.round(Date.now() / 1000) };
      protectStartLock(lock, identity);
      each.release = registerSupervisor?.(identity);
    }
    try {
      each.begun = true;
      const answer = await each.request(command);
      if (answer.error) throw new Error(String(answer.error));
      if (desktop ? answer.started !== true : !Number.isInteger(answer.pid) || answer.pid <= 0)
        throw new Error("the supervisor did not confirm the start");
      if (!desktop) each.pid = answer.pid;
    } catch (error: any) {
      if (desktop) throw guiMessage("guiStartFailed", domain, String(error?.code ?? error?.message ?? error));
      throw new Error(
        `${PACKAGE}'s endpoint did not start: its Python supervisor could not run (${error?.code ?? error?.message})`,
      );
    }
    while (Date.now() < deadline) {
      // Ask before the look: a look begun before the leader exited may have missed an endpoint that took the port.
      const state = await each.request("status");
      if (state.error) throw guiMessage("guiStartFailed", domain, String(state.error));
      if (desktop && Number.isInteger(state.pid) && state.pid > 0) each.pid = state.pid;
      const started = silent.note(await probe());
      last = started;
      if (Date.now() >= deadline) break;
      if (started.kind === "ours" && startedBy(started.status, each)) {
        if (desktop && started.status.keychain_locked === true) throw guiMessage("guiKeychainLocked", domain);
        if (!whyNotMine(started.status, bound)) return started.status;
      }
      // Before the GUI wrapper reports its child, a status reply may already be visible. It is not a handoff yet.
      if (started.kind === "foreign" || (started.kind === "ours" && (!desktop || each.pid !== undefined))) break;
      if (started.kind === "none") {
        if (desktop) {
          if (state.exited === true) {
            if (Number.isSafeInteger(state.exit_signal) && state.exit_signal > 0)
              throw guiMessage("guiEndpointSignaled", domain, String(state.exit_signal));
            if (Number.isSafeInteger(state.exit_status) && state.exit_status >= 0)
              throw guiMessage("guiEndpointExited", domain, String(state.exit_status));
          }
          if (state.disappeared === true) throw guiMessage("guiEndpointDisappeared", domain);
        } else if (state.exited === true) {
          throw new Error(`${PACKAGE}'s endpoint did not start: ${lastLine(join(STATE_DIR, "endpoint.log"))}`);
        }
      }
      await sleep(100);
    }
  }
  if (last.kind === "silent")
    throw new Error(
      `a program listens on port ${PORT} but did not answer ${PACKAGE}'s status request within ` +
        `${START_TIMEOUT_MS / 1000} s (${silent})`,
    );
  throw new Error(`${PACKAGE}'s endpoint did not start within ${START_TIMEOUT_MS / 1000} s`);
}

function replaced(current: Probe, old: Status): boolean {
  return (
    current.kind === "none" ||
    current.kind === "foreign" ||
    (current.kind === "ours" && current.status.instance !== old.instance)
  );
}

/** Ask a same-state endpoint to make way, then use the remaining startup time to wait for it to exit. A different
 * state folder is left alone. An endpoint that stops answering is not gone. */
async function makeWay(found: Status, why: string, deadline: number, log: (line: string) => void): Promise<void> {
  if (differentState(found)) throw stateConflict(found);
  const path = instancePath(found.instance, "/v1/drain");
  if (!path) throw new Error(unidentifiedEndpointNote());
  if (!found.draining) {
    if (outdated()) throw reloadNeeded();
    log(`${PACKAGE}'s endpoint on port ${PORT} is not this Pi's: ${why}; asking it to finish and exit`);
    const answer = await post(path, { protocol: found.protocol === PROTOCOL ? -1 : PROTOCOL, release_port: true });
    if (answer?.ignored === true) throw new Error(`${PACKAGE}'s endpoint changed before the request; retry`);
    if (!answer || answer.instance !== found.instance || answer.draining !== true) {
      const current = await probe();
      if (current.kind === "none") return;
      if (replaced(current, found)) throw new Error(`${PACKAGE}'s endpoint changed before the request; retry`);
      throw new Error(`${PACKAGE}'s endpoint did not confirm that it would exit; check it before retrying`);
    }
  }
  while (Date.now() < deadline) {
    if (replaced(await probe(), found)) return;
    await sleep(100);
  }
  throw new Error(
    `${PACKAGE}'s old endpoint did not exit within ${START_TIMEOUT_MS / 1000} s. ` +
      "It finishes open turns before exiting. Retry after they finish.",
  );
}
