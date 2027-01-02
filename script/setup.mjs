#!/usr/bin/env node
// Install, check, reconfigure or uninstall this package for Pi. Safe to run more than once. Shared core: the same
// file in every bridge package; bridge.json names the package, its CLI and its labels.
//
//   script/setup                  install; with no settings file, save the shipped settings (docs trim on)
//   script/setup --check          change nothing, and report what is missing
//   script/setup --node-check     change nothing; exit 0 when this Node can run setup, else name the Node it needs
//   script/setup --reconfigure    save the shipped settings again, or those from --answers
//   script/setup --answers FILE   save the settings in a JSON file ({"docsTrim": false})
//   script/setup <restoreFlag>    put back what setup changed in the CLI's own settings file (bridge.json
//                                 `otherSetting`, for a package that has one)
//
// Setup asks nothing about the package's own settings: a person changes them in the settings file, and the
// package's documents say how. The one question it may ask is consent to change a setting in the CLI's own settings
// file, for a package whose bridge.json names one.
//   script/setup --uninstall      remove what setup installed (add --keep-settings to keep the settings file)
//   script/setup --start-endpoint start the endpoint unless this package's own already answers, and return once it
//                                 answers; exit 1 with the reason when it cannot, or when the package is not
//                                 installed in Pi, and then create nothing. It runs the extension's own start
//                                 path (extensions/endpoint.ts) with the same port, state folder and settings, and
//                                 ignores the delegated-run marker: whoever runs it means the endpoint to start here.
//
// Pi's agent folder is ~/.pi/agent, or PI_CODING_AGENT_DIR when it is set.

// Whether this Node can run setup is decided first, by script/node-check.cjs, which exits with the reason when it
// cannot. Every other module is imported after it, so an old Node that lacks one reaches that message.
await import("./node-check.cjs");
const { spawnSync } = await import("node:child_process");
const { randomBytes } = await import("node:crypto");
const {
  chmodSync,
  closeSync,
  existsSync,
  linkSync,
  lstatSync,
  mkdirSync,
  openSync,
  opendirSync,
  readdirSync,
  readFileSync,
  readlinkSync,
  realpathSync,
  renameSync,
  rmdirSync,
  rmSync,
  statSync,
  writeFileSync,
} = await import("node:fs");
const { homedir, platform } = await import("node:os");
const { basename, dirname, isAbsolute, join, resolve, sep } = await import("node:path");
const { createInterface } = await import("node:readline/promises");
const { fileURLToPath, pathToFileURL } = await import("node:url");
const { parseArgs, stripVTControlCharacters } = await import("node:util");

const repo = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const CONFIG = JSON.parse(readFileSync(join(repo, "bridge.json"), "utf8"));
const MESSAGES = JSON.parse(readFileSync(join(repo, "messages.json"), "utf8"));
/** @param {string} key @param {Record<string, string>} fields */
function formatMessage(key, fields) {
  return String(MESSAGES[key]).replace(/\{(\w+)\}/g, (match, name) =>
    Object.hasOwn(fields, name) ? fields[name] : match,
  );
}
const PACKAGE = String(CONFIG.package);
// npm keeps a package in a node_modules folder and never packs package-lock.json, so this tells an npm install, whose
// packages npm looks after, from a clone, whose packages setup installs.
const FROM_NPM = basename(dirname(repo)) === "node_modules" && !existsSync(join(repo, "package-lock.json"));
const PROVIDER = String(CONFIG.provider);
const CLI = String(CONFIG.cli);
const ENV = String(CONFIG.envPrefix);
// The CLI program: the configured path, then the name on PATH, then ~/.local/bin, as the endpoint finds it.
const cliProgram = () => {
  const configured = process.env[`${ENV}_${CLI.toUpperCase()}`];
  if (configured) return configured;
  if (run(CLI, ["--version"], 30_000).status === 0) return CLI;
  const local = join(homedir(), ".local", "bin", CLI);
  return existsSync(local) ? local : CLI;
};
// The shipped docs trim: Pi's documentation section stays out of the system prompt for this package's models.
const SHIPPED_DOCS_TRIM = true;
const MIN_PI = [1, 5, 0];
const MIN_PYTHON = [3, 9, 0];
// How long setup lets the endpoint's model-list refresh (`endpoint.py models --refresh`) run.
const MODELS_REFRESH_MS = 180_000;
const OTHER = CONFIG.otherSetting && typeof CONFIG.otherSetting === "object" ? CONFIG.otherSetting : null;
const actions = [
  ["check", "check the installation without changing it"],
  ["node-check", "check whether this Node can run setup"],
  ["start-endpoint", "start the installed endpoint if needed"],
  ["service", "install or update the background service"],
  ["revert-service", "remove the background service"],
  ["uninstall", "remove the installation"],
  ...(OTHER ? [[String(OTHER.restoreFlag).slice(2), `restore ${OTHER.app}'s setting`]] : []),
];
const usage = [
  "Usage: script/setup [--reconfigure] [--answers FILE]",
  ...actions.map(
    ([flag, description]) =>
      `       script/setup --${flag}${flag === "uninstall" ? " [--keep-settings]" : ""}  ${description}`,
  ),
  "       script/setup --help  print this help",
].join("\n");

function argumentsForSetup() {
  try {
    const { values, tokens } = parseArgs({
      tokens: true,
      options: {
        ...Object.fromEntries(actions.map(([flag]) => [flag, { type: "boolean" }])),
        help: { type: "boolean" },
        reconfigure: { type: "boolean" },
        answers: { type: "string" },
        "keep-settings": { type: "boolean" },
      },
    });
    if (tokens.some((token) => token.kind === "option-terminator"))
      throw new Error("Setup does not take -- by itself.");
    /** @type {string[]} */
    const names = tokens.filter((token) => token.kind === "option").map((token) => token.name);
    const modes = actions.map(([flag]) => flag).filter((flag) => names.includes(flag));
    const mode = modes[0] ?? "install";
    if (new Set(names).size !== names.length) throw new Error("Give each option only once.");
    if (values.help) {
      process.stdout.write(`${usage}\n`);
      process.exit(0);
    }
    if (modes.length > 1) throw new Error("Give only one setup command.");
    if (values["keep-settings"] && mode !== "uninstall") throw new Error("Use --keep-settings with --uninstall.");
    if (mode !== "install" && (values.answers !== undefined || values.reconfigure))
      throw new Error("Use --answers and --reconfigure only when installing.");
    if (values.answers === "") throw new Error("Give --answers a file.");
    return { values, mode };
  } catch (error) {
    process.stderr.write(`${error instanceof Error ? error.message : String(error)}\n${usage}\n`);
    process.exit(2);
  }
}

const { values, mode } = argumentsForSetup();
if (mode === "node-check") process.exit(0);
const answersFile = values.answers;

/**
 * Lets Node load this package's TypeScript files from an npm install. Node strips the types itself, but refuses to for
 * a file under node_modules, so there a load hook strips them. Node calls its own function for that experimental and
 * would warn about it on every command, so that one warning is left out.
 */
async function loadOwnTypeScript() {
  if (!repo.split(sep).includes("node_modules")) return;
  const { registerHooks, stripTypeScriptTypes } = await import("node:module");
  const own = pathToFileURL(join(repo, "extensions", "/")).href;
  const warn = process.emitWarning;
  process.emitWarning = /** @type {typeof process.emitWarning} */ (
    (/** @type {any} */ warning, /** @type {any[]} */ ...rest) => {
      if (!String(warning).startsWith("stripTypeScriptTypes")) Reflect.apply(warn, process, [warning, ...rest]);
    }
  );
  registerHooks({
    load(url, context, next) {
      if (!url.startsWith(own) || !url.endsWith(".ts")) return next(url, context);
      const source = stripTypeScriptTypes(readFileSync(fileURLToPath(url), "utf8"));
      return { format: "module", shortCircuit: true, source };
    },
  });
}

/** @param {string} [line] */
function say(line = "") {
  process.stdout.write(`${line}\n`);
}

// A relative path in an environment variable means that path from the folder setup was started in, as for a Pi started
// there: script/setup never changes folder, and each reader below resolves it once against that folder. Every endpoint
// command gets the extension's endpointEnvironment, which hands the endpoint those absolute paths, so setup and the
// endpoint use the same folders.
await loadOwnTypeScript();
const shared = await import("../extensions/endpoint.ts");
const { local } = await import("../extensions/local-request.ts");
const { endpointEnvironment, keychainState, python, shellQuote, signInFile, signInUnreadableHere } = shared;
const { DEFAULT_LOGIN_EXPIRY_WARN_DAYS, reserveTable, validSignInExpiresAt, wholeSetting } = await import(
  "../extensions/usage-fields.ts"
);
/** Pi's agent folder as Pi reads it: PI_CODING_AGENT_DIR, where a leading `~` is the home folder, else ~/.pi/agent. */
function agentDir() {
  const given = process.env.PI_CODING_AGENT_DIR;
  if (!given) return join(homedir(), ".pi", "agent");
  return resolve(given === "~" || given.startsWith("~/") ? join(homedir(), given.slice(1)) : given);
}
const settingsPath = () => join(agentDir(), `${PACKAGE}.json`);
/** The package's state folder: `<ENV>_STATE_DIR`, else `<XDG_STATE_HOME>/<stateDir>` when XDG_STATE_HOME is an absolute
 * path, else `~/.local/state/<stateDir>` (~ is HOME), as the endpoint and the extension find it. */
const stateDir = () => stateDirs()[0];
/** `~/.local/state/<stateDir>`, the state folder when XDG_STATE_HOME is not set. */
const legacyStateDir = () => join(process.env.HOME || homedir(), ".local", "state", String(CONFIG.stateDir));

/**
 * A path with its existing part resolved through symbolic links, so two spellings of one folder compare equal.
 * @param {string} path
 */
function realPath(path) {
  let existing = path;
  /** @type {string[]} */
  const rest = [];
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

/** Every state folder this package may have: the one in use first, then `~/.local/state/<stateDir>` when an explicit
 * XDG_STATE_HOME moved it to another real folder: a user who sets XDG_STATE_HOME after the bridge has run still has the
 * first folder. The bridge reads only the one in use. Uninstall removes both. */
function stateDirs() {
  const own = process.env[`${ENV}_STATE_DIR`];
  if (own) return [resolve(own)];
  const xdg = process.env.XDG_STATE_HOME || "";
  if (!isAbsolute(xdg)) return [legacyStateDir()];
  const current = join(xdg, String(CONFIG.stateDir));
  return realPath(current) === realPath(legacyStateDir()) ? [current] : [current, legacyStateDir()];
}

/** The endpoint's port: `<ENV>_PORT`, else the package's own. */
const endpointPort = () => Number(process.env[`${ENV}_PORT`] || CONFIG.port);

/**
 * The symbolic links a path goes through to reach its target, in order, starting with the path itself when it is one.
 * @param {string} path
 */
function linkChain(path) {
  /** @type {string[]} */
  const links = [];
  let current = path;
  for (let hop = 0; hop < 40; hop++) {
    let info;
    try {
      info = lstatSync(current);
    } catch {
      break;
    }
    if (!info.isSymbolicLink()) break;
    links.push(current);
    current = resolve(dirname(current), readlinkSync(current));
  }
  return links;
}

/**
 * Remove one state folder spelling: the real folder it names, and each symbolic link on the way, then check that
 * nothing is left. A link that leads to no folder is removed alone. A link that leads to a folder not named as this
 * package's state folder is kept with its folder, because it may hold something else. Returns failures.
 * @param {string} spelling
 */
function removeStateFolder(spelling) {
  /** @type {string[]} */
  const failures = [];
  const links = linkChain(spelling);
  if (!links.length && !existsSync(spelling)) return failures;
  let real = "";
  try {
    real = realpathSync(spelling);
  } catch {
    real = "";
  }
  if (!real) {
    for (const link of links) rmSync(link, { force: true });
    say(`Removed ${spelling}, a link to a state folder that no longer exists.`);
    return failures;
  }
  if (links.length && basename(real) !== String(CONFIG.stateDir)) {
    say(
      `note: kept ${real}: ${spelling} links to it, and it is not a folder named ${CONFIG.stateDir}, so it may hold something else. Remove it yourself if it only held this package's state.`,
    );
    return failures;
  }
  rmSync(real, { recursive: true, force: true });
  for (const link of links) rmSync(link, { force: true });
  const left = [real, ...links].filter((path) => {
    try {
      lstatSync(path);
      return true;
    } catch {
      return false;
    }
  });
  if (left.length) failures.push(`could not remove ${left.join(" and ")}; it is still there.`);
  else say(`Removed the endpoint's state folder ${real}${links.length ? ` (and the link ${spelling})` : ""}.`);
  return failures;
}

const endpoint = join(repo, "endpoint", "endpoint.py");

/**
 * @param {string} command
 * @param {string[]} commandArgs
 * @param {number} [timeout]
 * @param {NodeJS.ProcessEnv} [env]
 */
function run(command, commandArgs, timeout = 120_000, env = process.env) {
  return spawnSync(command, commandArgs, { encoding: "utf8", env, timeout });
}

/**
 * @param {string} text
 * @param {number[]} min
 */
function versionAtLeast(text, min) {
  const parts = String(text).match(/(\d+)\.(\d+)(?:\.(\d+))?/);
  if (!parts) return false;
  const v = [Number(parts[1]), Number(parts[2]), Number(parts[3] ?? 0)];
  for (let i = 0; i < 3; i++) if (v[i] !== min[i]) return v[i] > min[i];
  return true;
}

/** Each prerequisite that is missing, as a sentence. */
function prerequisites() {
  const problems = [];
  if (!["darwin", "linux"].includes(platform()))
    problems.push(`${PACKAGE} supports macOS and Linux only (this is ${platform()}).`);
  const pi = run("pi", ["--version"]);
  if (pi.status !== 0) problems.push("Pi is not on PATH. Install Pi 1.5.0 or later first: https://pi.dev");
  else if (!versionAtLeast(pi.stdout, MIN_PI))
    problems.push(`Pi 1.5.0 or later is needed (found ${pi.stdout.trim()}).`);
  const py = run(python(), ["--version"]);
  if (py.status !== 0) problems.push("python3 is not installed. On a Mac, run xcode-select --install.");
  else if (!versionAtLeast(py.stdout || py.stderr, MIN_PYTHON)) problems.push("python3 3.9 or later is needed.");
  const cli = run(cliProgram(), ["--version"], 30_000);
  if (cli.status !== 0) problems.push(`${CLI} is not on PATH. Install it, sign in, then run setup again.`);
  for (const name of runtimeDependencies())
    if (!packageFolder(name))
      problems.push(
        FROM_NPM
          ? formatMessage("setupNpmDependency", { problem: `${name} is not installed`, package: PACKAGE })
          : `${name} is not installed. script/setup installs it (npm ci --omit=dev --omit=optional).`,
      );
  return problems;
}

/** The packages the package needs at run time: the names in package.json `dependencies`, which script/setup installs. */
function runtimeDependencies() {
  const dependencies = readObject(join(repo, "package.json"))?.dependencies;
  return dependencies && typeof dependencies === "object" ? Object.keys(dependencies) : [];
}

/** The folder of a runtime package, or null when it is missing. A clone keeps its own packages. npm may put them beside
 * this package or in any node_modules folder above it, so there this looks where Node does. @param {string} name */
function packageFolder(name) {
  for (let at = repo; ; at = dirname(at)) {
    const folder = join(at, "node_modules", name);
    if (existsSync(folder)) return folder;
    if (!FROM_NPM || dirname(at) === at) return null;
  }
}

/** Why a runtime package of an npm install is not the exact version package.json names, or null. A missing one is a
 * missing prerequisite. */
function npmMismatch() {
  const wanted = readObject(join(repo, "package.json"))?.dependencies ?? {};
  for (const [name, version] of Object.entries(wanted)) {
    const folder = packageFolder(name);
    const found = folder && readObject(join(folder, "package.json"))?.version;
    if (folder && found !== version) return `${name} is not on disk at version ${version}`;
  }
  return null;
}

/** Each installed runtime package that Node cannot load from this checkout, as a sentence. A package can carry the pinned
 * version and still lack its files, and the endpoint would find that out only at its first call. */
function unloadableDependencies() {
  return runtimeDependencies().flatMap((name) => {
    const folder = packageFolder(name);
    if (!folder) return [];
    const load = spawnSync(process.execPath, ["--input-type=module", "-e", `await import(${JSON.stringify(name)});`], {
      cwd: repo,
      encoding: "utf8",
    });
    if (load.status === 0) return [];
    const reason = failure(load).match(/^\w*Error.*$/m)?.[0] ?? failure(load).split("\n")[0];
    if (FROM_NPM)
      return [formatMessage("setupNpmDependency", { problem: `${name} does not load (${reason})`, package: PACKAGE })];
    return [formatMessage("setupDependencyUnloadable", { name, folder, reason })];
  });
}

/** What a command that failed printed, for a message: its error output, else its output, else its exit. */
function failure(/** @type {ReturnType<typeof run>} */ result) {
  const said = String(result.stderr || result.stdout || "").trim();
  return said || (result.error ? String(result.error.message) : `it exited with status ${result.status}`);
}

/**
 * Whether Pi lists this package. ok is false when Pi's list could not be read, which is not "not installed"; then
 * `error` holds what pi said. `sources` are the names Pi lists it by: the npm name above the folder, or the folder.
 * @returns {{ok: boolean, installed: boolean, sources: string[], error: string}}
 */
function listed() {
  const list = run("pi", ["list"]);
  if (list.status !== 0) return { ok: false, installed: false, sources: [], error: failure(list) };
  const lines = stripVTControlCharacters(list.stdout)
    .split("\n")
    .map((line) => line.trim());
  // Only this package's own npm name counts: the line above can belong to another package.
  const own = (/** @type {string | undefined} */ line) =>
    line === `npm:${PACKAGE}` || line?.startsWith(`npm:${PACKAGE}@`) ? line : undefined;
  // Pi names the folder by the path it uses, which can go through a link.
  const here = lines.map((line) => isAbsolute(line) && samePath(line, repo));
  const names = lines.filter((line, at) => here[at + 1] && own(line));
  const folder = lines.find((_line, at) => here[at] && !own(lines[at - 1]));
  const sources = [...new Set(names), ...(folder ? [folder] : [])];
  return { ok: true, installed: sources.length > 0, sources, error: "" };
}

/** @param {string} path */
function readObject(path) {
  try {
    const value = JSON.parse(readFileSync(path, "utf8"));
    return value && typeof value === "object" && !Array.isArray(value) ? value : null;
  } catch {
    return null;
  }
}

/**
 * Write `text` to `path` as a whole: into a new file in the same folder, then renamed over `path`, so a write that
 * fails or is cut off leaves the file as it was. A link is followed, so the file it points to is the one replaced.
 * An existing file keeps its mode; a new one gets `mode`. Throws when the write fails, after removing the new file.
 * @param {string} path
 * @param {string} text
 * @param {number} [mode]
 */
function writeTextAtomic(path, text, mode = 0o600) {
  let target = path;
  let keep = mode;
  try {
    target = realpathSync(path);
    keep = statSync(target).mode & 0o7777;
  } catch {
    // No such file yet: it is created with `mode`.
  }
  mkdirSync(dirname(target), { recursive: true });
  const temporary = join(dirname(target), `.${basename(target)}.${process.pid}.${randomBytes(6).toString("hex")}.tmp`);
  try {
    writeFileSync(temporary, text, { mode: keep, flag: "wx" });
    chmodSync(temporary, keep);
    renameSync(temporary, target);
  } catch (error) {
    rmSync(temporary, { force: true });
    throw error;
  }
}

/**
 * @param {string} path
 * @param {unknown} value
 */
function writeJsonAtomic(path, value) {
  writeTextAtomic(path, `${JSON.stringify(value, null, 2)}\n`);
}

/** The code of a failed file operation, such as EACCES, for a message. @param {unknown} error */
const errorCode = (error) => /** @type {any} */ (error)?.code ?? String(error);

// ── Another program's setting ────────────────────────────────────────────────────────────────────────────────
// A package may name one setting of its CLI's own settings file that setup offers to turn on (bridge.json
// `otherSetting`). Setup says that it changes another program's file and names the file, asks before it changes
// anything, changes only that key and leaves every other byte as it was, and records what was there before.
// `script/setup <restoreFlag>` and `script/setup --uninstall` put back what it changed: the file exactly as it was
// when nothing else changed it since, else only that key, and never a value the person set since.

/** @type {null | {app: string, name: string, key: string, answer: string, restoreFlag: string, offer: string[],
 *   inherit?: {path: string[]}[]}} */

/**
 * Where the other program's settings file is, and each file it inherits the setting from, in `inherit`'s order. The
 * endpoint's `setting-paths` command says, so setup and the endpoint read the same files whatever variables are set.
 * Throws when the command fails or answers something else.
 * @returns {{file: string, inherit: string[]}}
 */
function otherSettingPaths() {
  const result = run(python(), [endpoint, "setting-paths"], 60_000, endpointEnvironment());
  /** @type {any} */
  let paths;
  try {
    paths = JSON.parse(result.stdout);
  } catch {
    paths = null;
  }
  const strings = (/** @type {unknown} */ list) =>
    Array.isArray(list) && list.every((item) => typeof item === "string");
  if (result.status !== 0 || typeof paths?.file !== "string" || !strings(paths.inherit))
    throw new Error(
      `endpoint.py setting-paths failed: ${(result.stderr || result.stdout || "").trim() || "no answer"}`,
    );
  return paths;
}

/** The text of a file, or null when there is none. Other failures throw. */
function readText(/** @type {string} */ path) {
  try {
    return readFileSync(path, "utf8");
  } catch (error) {
    if (/** @type {any} */ (error)?.code === "ENOENT") return null;
    throw error;
  }
}

/**
 * The top-level members of a JSON object's text, each with its key and the offsets of its key's opening quote, its
 * value's start and its value's end. Null when the text is not one JSON object.
 * @param {string} text
 */
function jsonMembers(text) {
  let value;
  try {
    value = JSON.parse(text);
  } catch {
    return null;
  }
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  /** @type {{key: string, start: number, valueStart: number, valueEnd: number}[]} */
  const found = [];
  let at = text.indexOf("{") + 1;
  const space = () => {
    while (at < text.length && /\s/.test(text[at])) at++;
  };
  const string = () => {
    at++;
    while (text[at] !== '"') at += text[at] === "\\" ? 2 : 1;
    at++;
  };
  const skipValue = () => {
    if (text[at] === '"') return string();
    if (text[at] !== "{" && text[at] !== "[") {
      while (at < text.length && !/[\s,}\]]/.test(text[at])) at++;
      return;
    }
    let depth = 0;
    while (at < text.length) {
      const c = text[at];
      if (c === '"') {
        string();
        continue;
      }
      if (c === "{" || c === "[") depth++;
      else if (c === "}" || c === "]") {
        depth--;
        if (depth === 0) {
          at++;
          return;
        }
      }
      at++;
    }
  };
  space();
  while (text[at] !== "}") {
    const start = at;
    string();
    const key = JSON.parse(text.slice(start, at));
    space();
    at++;
    space();
    const valueStart = at;
    skipValue();
    found.push({ key, start, valueStart, valueEnd: at });
    space();
    if (text[at] === ",") {
      at++;
      space();
    }
  }
  return found;
}

/** The last member named `key` (the one a JSON reader keeps), or undefined. */
function memberOf(/** @type {string} */ text, /** @type {string} */ key) {
  return jsonMembers(text)?.findLast((member) => member.key === key);
}

/**
 * The text with `key` set to true, every other byte kept. A new key goes first, written like its neighbors.
 * @param {string | null} text
 * @param {string} key
 */
function withKeyOn(text, key) {
  if (text === null) return `{\n  ${JSON.stringify(key)}: true\n}\n`;
  const members = /** @type {NonNullable<ReturnType<typeof jsonMembers>>} */ (jsonMembers(text));
  const own = members.findLast((member) => member.key === key);
  if (own) return `${text.slice(0, own.valueStart)}true${text.slice(own.valueEnd)}`;
  const entry = `${JSON.stringify(key)}: true`;
  if (!members.length) {
    // An empty object, in whatever form: the entry goes right after the brace, and every byte of the text stays.
    const open = text.indexOf("{") + 1;
    return `${text.slice(0, open)}\n  ${entry}${text[open] === "\n" ? "" : "\n"}${text.slice(open)}`;
  }
  const first = members[0].start;
  const lead = text.slice(text.lastIndexOf("\n", first - 1) + 1, first);
  const between = /^[ \t]*$/.test(lead) && text.lastIndexOf("\n", first - 1) > text.indexOf("{") ? `,\n${lead}` : ", ";
  return `${text.slice(0, first)}${entry}${between}${text.slice(first)}`;
}

/**
 * Whether the other program's setting is on: `key` is true in its file, or a file it inherits from turns it on.
 * @param {{file: string, inherit: string[]}} paths
 */
function otherSettingState(paths) {
  const setting = /** @type {NonNullable<typeof OTHER>} */ (OTHER);
  const path = paths.file;
  const text = readText(path);
  if (text !== null && !jsonMembers(text)) return { path, text, readable: false, on: false, from: "" };
  const own = text === null ? undefined : memberOf(text, setting.key);
  if (own && text?.slice(own.valueStart, own.valueEnd) === "true")
    return { path, text, readable: true, on: true, from: path };
  for (const [index, source] of (setting.inherit ?? []).entries()) {
    const from = paths.inherit[index];
    if (!from) continue;
    try {
      /** @type {any} */
      let value = JSON.parse(readFileSync(from, "utf8"));
      for (const step of source.path) value = value && typeof value === "object" ? value[step] : undefined;
      if (value === true) return { path, text, readable: true, on: true, from };
    } catch {
      // No such file, or not JSON: it turns nothing on.
    }
  }
  return { path, text, readable: true, on: false, from: "" };
}

/** Offer to turn the other program's setting on: the one question setup may ask, since it changes another program's
 * file. --answers gives the answer instead; without a terminal and without an answer, setup changes nothing. */
async function offerOtherSetting() {
  if (!OTHER) return true;
  const setting = OTHER;
  /** @type {{file: string, inherit: string[]}} */
  let paths;
  try {
    paths = otherSettingPaths();
  } catch (error) {
    say(`note: setup could not find ${setting.app}'s settings file (${/** @type {any} */ (error)?.message ?? error}),`);
    say(`so it leaves ${setting.name} as they are.`);
    return true;
  }
  const setText = `"${setting.key}": true`;
  /** The state now, or null after saying why setup changes nothing. */
  const current = () => {
    let found;
    try {
      found = otherSettingState(paths);
    } catch (error) {
      say(`note: ${setting.app}'s settings file could not be read (${errorCode(error)}).`);
      return null;
    }
    if (!found.readable) {
      say(
        `note: ${found.path} does not hold a JSON object, so setup leaves it unchanged and ${setting.name} as they are.`,
      );
      return null;
    }
    if (found.on) {
      say(
        found.from === found.path
          ? `${setting.name} are on in ${setting.app} (${found.path}).`
          : `${setting.name} are on in ${setting.app}: it takes the setting from ${found.from}.`,
      );
      return null;
    }
    return found;
  };
  let state = current();
  if (!state) return true;
  let yes;
  const answers = answersFile ? readObject(answersFile) : null;
  if (typeof answers?.[OTHER.answer] === "boolean") yes = answers[OTHER.answer];
  else if (!(process.stdin.isTTY && process.stdout.isTTY)) {
    // Without a terminal and without an answer, the question is answered no: setup says how, changes nothing, and
    // the install still succeeds.
    say(`${OTHER.name} are off in ${OTHER.app}. To turn them on, set ${setText} in ${state.path}.`);
    return true;
  } else {
    say("");
    say(
      `Setup has one question. To change the answer later, set ${setText} in ${state.path} yourself, or run script/setup ${OTHER.restoreFlag} to undo a yes.`,
    );
    for (const line of OTHER.offer) say(line);
    say(`Setup changes ${OTHER.app}'s own settings file to do it: it sets ${setText} in ${state.path},`);
    say(`changes nothing else there, and script/setup ${OTHER.restoreFlag} puts the file back.`);
    const lines = createInterface({ input: process.stdin, output: process.stdout });
    try {
      const answer = await lines.question(`Turn on ${OTHER.name} in ${OTHER.app}? [y/N] (Enter: no) `);
      yes = ["y", "yes"].includes(answer.trim().toLowerCase());
    } finally {
      lines.close();
    }
  }
  if (!yes) {
    say(`Left ${OTHER.name} off in ${OTHER.app}. To turn them on later, set ${setText} in ${state.path}.`);
    return true;
  }
  // The file as it is now: the other program may have changed it while the question was open. The one key is set in
  // that text, and that text is recorded as the original.
  state = current();
  if (!state) return true;
  const own = state.text === null ? undefined : memberOf(state.text, OTHER.key);
  const written = withKeyOn(state.text, OTHER.key);
  const record = {
    file: state.path,
    key: OTHER.key,
    original: state.text,
    written,
    before: own && state.text !== null ? state.text.slice(own.valueStart, own.valueEnd) : null,
  };
  const before = readObject(settingsPath());
  try {
    // The record first, so a change setup made can always be put back.
    writeJsonAtomic(settingsPath(), { ...(before ?? {}), changedSetting: record });
    writeTextAtomic(state.path, written);
  } catch (error) {
    // The other program's file is as it was: a write goes to a new file and is renamed only when whole.
    try {
      if (readObject(settingsPath())?.changedSetting) writeJsonAtomic(settingsPath(), before ?? {});
    } catch {
      // The record then stays; a restore finds the file unchanged and leaves it.
    }
    say(
      `not done: ${state.path} could not be written (${errorCode(error)}), so it is unchanged and ${OTHER.name} stay off.`,
    );
    return false;
  }
  say(`Turned on ${OTHER.name} in ${OTHER.app}: set ${setText} in ${state.path}, and changed nothing else there.`);
  say(`To put that file back as it was, run script/setup ${OTHER.restoreFlag}.`);
  return true;
}

/** Put back what setup changed in the other program's file. Returns failures. */
function restoreOtherSetting() {
  /** @type {string[]} */
  const failures = [];
  const settings = readObject(settingsPath());
  const record = settings?.changedSetting;
  if (!OTHER || !record || typeof record !== "object" || typeof record.file !== "string") {
    if (OTHER && `--${mode}` === OTHER.restoreFlag) say(`Setup has changed nothing in ${OTHER.app}'s settings file.`);
    return failures;
  }
  const forget = () => {
    const { changedSetting: _, ...rest } = settings;
    writeJsonAtomic(settingsPath(), rest);
  };
  // A restore that fails keeps the record, the only copy of the original, and says how to try again.
  const keep = (/** @type {string} */ what) => {
    failures.push(
      `${what}, so it stays as it is. Setup keeps what it changed there in ${settingsPath()}; to try again, run script/setup ${OTHER.restoreFlag}.`,
    );
    return failures;
  };
  let current;
  try {
    current = readText(record.file);
  } catch (error) {
    return keep(`${record.file} could not be read (${errorCode(error)})`);
  }
  if (current === record.written) {
    try {
      if (record.original === null) rmSync(record.file, { force: true });
      else writeTextAtomic(record.file, record.original);
    } catch (error) {
      return keep(`${record.file} could not be written (${errorCode(error)})`);
    }
    say(`Put ${record.file} back exactly as it was before setup changed it.`);
    forget();
    return failures;
  }
  const own = current === null ? undefined : memberOf(current, record.key);
  if (current === null || !own || current.slice(own.valueStart, own.valueEnd) !== "true") {
    say(`Left ${record.file} as it is: "${record.key}" is no longer the value true that setup wrote.`);
    forget();
    return failures;
  }
  let text;
  if (record.before !== null)
    text = `${current.slice(0, own.valueStart)}${record.before}${current.slice(own.valueEnd)}`;
  else {
    const members = /** @type {NonNullable<ReturnType<typeof jsonMembers>>} */ (jsonMembers(current));
    const index = members.indexOf(/** @type {any} */ (members.find((member) => member.start === own.start)));
    const next = members[index + 1];
    const previous = members[index - 1];
    if (next) text = current.slice(0, own.start) + current.slice(next.start);
    else if (previous) text = current.slice(0, previous.valueEnd) + current.slice(own.valueEnd);
    else text = current.slice(0, own.start) + current.slice(own.valueEnd);
  }
  try {
    writeTextAtomic(record.file, text);
  } catch (error) {
    return keep(`${record.file} could not be written (${errorCode(error)})`);
  }
  say(`Put "${record.key}" in ${record.file} back as it was; your other changes there stay.`);
  forget();
  return failures;
}

/** The note for a model-list refresh that failed. It always gives what the refresh said. When the sign-in cannot be
 * read in this session, it adds that this may be the cause and names the check, since the failure may have another
 * cause too. @param {ReturnType<typeof run>} result */
function refreshNote(result) {
  const reason = result.status === 0 ? "no list was saved" : failure(result);
  const said = `note: the model list refresh from ${CLI} was not confirmed: ${reason}`;
  if (result.status === 0 || reason.includes("login ended (") || !signInUnreadableHere()) return said;
  return `${said} ${CLI}'s sign-in could not be read in this session, because the login Keychain is locked (as over SSH), so that may be the cause. ${shellQuote(join(repo, "script", "setup"))} --check says more.`;
}

/** What --check says when the CLI's sign-in could not be read: a missing sign-in, or a login Keychain this session
 * cannot open, or both possibilities when `security` cannot tell. With a sign-in file the CLI reads without the
 * Keychain (`signInFile`), the Keychain is not needed for that sign-in, so `security` is not asked, and the message
 * names both a missing sign-in and that file's sign-in failing, since which one is not known. `rerun` is this check's
 * command, quoted for the shell, for a person to run in a desktop session. `locked` is true when the reason is a
 * locked Keychain, which says nothing about the sign-in. When `loginEnded` is set, the connector already read the real
 * cause and setup reports it directly without blaming a locked Keychain. @param {string} detail @param {string} rerun
 * @param {string | undefined} [loginEnded]
 * @returns {{ text: string, locked: boolean }} */
function signInFailure(detail, rerun, loginEnded) {
  const said = (/** @type {string} */ text) => ({ text, locked: false });
  if (loginEnded) {
    return said(formatMessage("setupLoginEnded", { detail, cli: CLI }));
  }
  const file = signInFile();
  if (file)
    return said(
      `${CLI} is not signed in to a subscription the bridge can use, or the sign-in it keeps in ${file} could not be used: ${detail}. ${CLI} reads that file without the login Keychain, so the Keychain is not needed for it.`,
    );
  const where = `Run ${rerun} in a desktop session of the signed-in user to tell.`;
  const keychain = keychainState();
  if (keychain.state === "locked")
    return {
      text: `${CLI}'s sign-in could not be read, because the login Keychain is locked in this session (macOS says "User interaction is not allowed"), as over SSH. That does not mean ${CLI} is signed out. ${where}`,
      locked: true,
    };
  if (keychain.state === "unknown")
    return said(
      formatMessage("setupKeychainUnknown", { cli: CLI, answer: keychain.said.slice(0, 300), detail, where }),
    );
  return said(`${CLI} is not signed in to a subscription the bridge can use: ${detail}`);
}

/** The CLI's sign-in, read through the usage command, which makes no model call. */
function signIn() {
  // Read only, so a check changes no file: a connector that saves anything while reading usage (such as a plan
  // name) honors this marker and only reads what is saved; a connector that saves nothing ignores it.
  const out = run(python(), [endpoint, "usage"], 120_000, {
    ...endpointEnvironment(),
    [`${ENV}_USAGE_READ_ONLY`]: "1",
  });
  const parsed = String(out.stdout ?? "")
    .split("\n")
    .filter((line) => line.trim())
    .map((line) => {
      try {
        return { value: JSON.parse(line) };
      } catch {
        return null;
      }
    });
  const record = parsed.find((line) => line?.value?.provider === PROVIDER)?.value;
  const said = String(out.stderr ?? "")
    .trim()
    .slice(0, 300);
  const ended = out.error ? String(out.error.message) : `exit status ${out.status ?? out.signal}`;
  // `answered`: the usage command ran cleanly, printed only JSON and reported the sign-in failed (`signIn: "failed"`),
  // so a failure is the sign-in's. Otherwise it is the command's own, and the check reports it as that.
  const hasNonJson = parsed.some((line) => line === null);
  const clean = !out.error && out.status === 0 && !hasNonJson;
  if (!record || (record.status !== "available" && (!clean || typeof record.reason !== "string"))) {
    const reason = said ? `${ended}: ${said}` : ended;
    return {
      ok: false,
      answered: false,
      detail: formatMessage(hasNonJson ? "setupUsageUnreadableNonJson" : "setupUsageUnreadable", { reason }),
    };
  }
  // Only a reading the connector marks as a failed sign-in is the sign-in's; any other reason is the command's own.
  if (record.status !== "available") {
    const loginEnded = typeof record.loginEnded === "string" && record.loginEnded ? record.loginEnded : undefined;
    return {
      ok: false,
      answered: record.signIn === "failed" || Boolean(loginEnded),
      loginEnded,
      detail: String(record.reason),
    };
  }
  const plan = record.plan ? ` (${record.plan})` : "";
  const signInExpiresAt = validSignInExpiresAt(record.signInExpiresAt) ? record.signInExpiresAt : undefined;
  return { ok: true, detail: `signed in${plan}`, signInExpiresAt };
}

/** Plain-English login-expiry clause for --check's ok line and an optional warning note within `warnDays`.
 * @param {string | undefined} expiresAt
 * @param {number} warnDays
 * @returns {{ clause: string, note: string | null }} */
function loginExpirySummary(expiresAt, warnDays) {
  if (!expiresAt) return { clause: "", note: null };
  const date = expiresAt.slice(0, 10);
  const msLeft = Date.parse(expiresAt) - Date.now();
  if (msLeft <= 0) {
    const note = warnDays > 0 ? formatMessage("setupLoginExpired", { cli: CLI, date }) : null;
    return { clause: `, sign-in expired on ${date}`, note };
  }
  const days = Math.floor(msLeft / 86_400_000);
  const when = days === 0 ? "in less than 1 day" : days === 1 ? "in 1 day" : `in ${days} days`;
  const note =
    warnDays > 0 && msLeft <= warnDays * 86_400_000
      ? formatMessage("setupLoginExpiring", { cli: CLI, when, date })
      : null;
  return { clause: `, sign-in expires ${when} (${date})`, note };
}

/** @param {{serviceHandoff?: "accepted" | "unconfirmed" | "delegated", requireService?: boolean,
 *   onDemandHandoff?: string}} [update] */
async function check(update) {
  const report = [];
  let ok = true;
  /** @param {string} line */
  const bad = (line) => {
    ok = false;
    report.push(`missing: ${line}`);
  };
  const problems = prerequisites();
  for (const problem of problems) bad(problem);
  // Only for --check: a package folder can be there and still not be what package-lock.json pins, as after an npm ci
  // that stopped partway or left another version. The endpoint then fails at its first call, so the check fails too.
  // An npm ci that stopped partway may not have written npm's record of the install, so without one the check reads
  // the pinned versions on disk. A missing package is named above.
  const why =
    !update && runtimeDependencies().every((name) => packageFolder(name))
      ? FROM_NPM
        ? npmMismatch()
        : dependencyMismatch({ requireRecord: false })
      : null;
  if (why !== null)
    bad(
      FROM_NPM
        ? formatMessage("setupNpmDependency", { problem: why, package: PACKAGE })
        : formatMessage("setupDependencyMismatch", { reason: why }),
    );
  else if (!update) for (const line of unloadableDependencies()) bad(line);
  const state = listed();
  if (!state.ok) bad(`Pi's package list could not be read (pi list failed): ${state.error}`);
  else if (!state.installed) bad(`the package is not installed in Pi (agent folder ${agentDir()}).`);
  const settings = readObject(settingsPath());
  if (!settings && existsSync(settingsPath()))
    bad(
      `the settings file ${settingsPath()} is not a JSON object setup can read; script/setup writes a new one with the shipped settings.`,
    );
  else if (settings && typeof settings.docsTrim !== "boolean")
    bad(
      `the settings file ${settingsPath()} has no "docsTrim" of true or false; script/setup adds the default and keeps the other keys.`,
    );
  else if (!settings)
    report.push(`note: no settings file yet (${settingsPath()}); shorter prompts are on, the default.`);
  if (settings && "usageReserve" in settings && !reserveTable(settings.usageReserve))
    bad(`"usageReserve" is invalid in ${settingsPath()}. See docs/settings.md.`);
  if (settings && "usageRefreshSeconds" in settings && wholeSetting(settings.usageRefreshSeconds) === null)
    bad(`"usageRefreshSeconds" must be a non-negative integer in ${settingsPath()}.`);
  if (settings && "allowPaidCredits" in settings && typeof settings.allowPaidCredits !== "boolean")
    bad(formatMessage("setupAllowPaidCreditsInvalid", { path: settingsPath() }));
  const together = settings?.parallelTools;
  if (together !== undefined && !(Array.isArray(together) && together.every((name) => typeof name === "string")))
    bad(formatMessage("setupParallelToolsInvalid", { path: settingsPath() }));
  if (settings && "loginExpiryWarnDays" in settings && wholeSetting(settings.loginExpiryWarnDays) === null)
    report.push(
      `note: ${formatMessage("setupLoginExpiryWarnDaysInvalid", { path: settingsPath(), defaultDays: String(DEFAULT_LOGIN_EXPIRY_WARN_DAYS) })}`,
    );
  if (serviceExitTimeout(settings) === null) bad(invalidServiceExitTimeout());
  if (ok) {
    const signed = signIn();
    if (!signed.ok && !signed.answered) bad(formatMessage("setupSignInUnchecked", { cli: CLI, detail: signed.detail }));
    else if (!signed.ok) {
      const failure = signInFailure(
        signed.detail,
        `${shellQuote(join(repo, "script", "setup"))} --check`,
        signed.loginEnded,
      );
      // Without a terminal, as in an unattended install over SSH, a locked Keychain says nothing about the sign-in. It
      // is a note there, so every other check still decides. A person at a terminal still sees it fail.
      if (failure.locked && !(process.stdin.isTTY && process.stdout.isTTY)) report.push(`note: ${failure.text}`);
      else bad(failure.text);
    } else {
      const configuredLead =
        settings && "loginExpiryWarnDays" in settings ? wholeSetting(settings.loginExpiryWarnDays) : null;
      const expiry = loginExpirySummary(signed.signInExpiresAt, configuredLead ?? DEFAULT_LOGIN_EXPIRY_WARN_DAYS);
      report.push(
        `ok: installed in ${agentDir()}; ${CLI} ${signed.detail}${expiry.clause}; shorter prompts ${docsTrimText(settings)}.`,
      );
      if (expiry.note) report.push(`note: ${expiry.note}`);
    }
  }
  // Sign-in can outlast the swap. Read the port and job again after it finishes.
  const observed = platform() === "darwin" ? await observeReplacement(update?.serviceHandoff) : null;
  if (observed) {
    report.push(serviceLine(observed, update?.requireService, update?.serviceHandoff));
    if (observed.result !== "current" && (observed.result !== "onDemand" || update?.requireService)) ok = false;
    const xdgNote = serviceXdgNote(observed);
    if (xdgNote) report.push(`note: ${xdgNote}`);
  }
  if (
    holds("none", undefined).some(running) &&
    !canServeHolders(
      observed?.probe ?? (await shared.probe(`http://127.0.0.1:${endpointPort()}`)),
      update?.onDemandHandoff,
    )
  )
    bad(
      `no endpoint runs for the open Pi windows that held it, so their delegated runs fail. Run ${shellQuote(join(repo, "script", "setup"))} to start it. Its log is ${join(stateDir(), "endpoint.log")}.`,
    );
  for (const line of report) say(line);
  return ok;
}

/** @param {any} settings */
function docsTrimText(settings) {
  return settings?.docsTrim === false ? "off" : "on";
}

/** The docs trim in --answers, or undefined when there is no answers file or it leaves the docs trim out. */
function docsTrimAnswer() {
  if (!answersFile) return undefined;
  const answers = readObject(answersFile);
  if (!answers) throw new Error(`${answersFile} does not hold a JSON object`);
  if (answers.docsTrim === undefined) return undefined;
  if (typeof answers.docsTrim !== "boolean") throw new Error(`${answersFile} needs "docsTrim": true or false`);
  return answers.docsTrim;
}

/**
 * Why node_modules does not hold what `npm ci --omit=dev --omit=optional` installs from package-lock.json, or null
 * when it does. npm records what it installed in node_modules/.package-lock.json. Each package the lock pins for run
 * time (one not marked dev, optional or devOptional) must be in that record with the lock's version, source and
 * checksum, and its package.json on disk must carry that version. Each package the record names must be pinned the
 * same way in the lock, so nothing an older lock installed is left for the endpoint to load. Packages the lock pins
 * for development only, which script/test installs, may stay.
 *
 * Without npm's record, setup installs again. With `requireRecord: false`, as --check passes, the runtime packages'
 * versions on disk decide alone. A record that is there but cannot be read is a mismatch either way.
 * @param {{ requireRecord?: boolean }} [options]
 */
function dependencyMismatch({ requireRecord = true } = {}) {
  const pinned = readObject(join(repo, "package-lock.json"))?.packages;
  if (!pinned || typeof pinned !== "object") return "package-lock.json lists no packages";
  const name = (/** @type {string} */ path) => path.slice(path.lastIndexOf("node_modules/") + "node_modules/".length);
  const runtime = Object.entries(pinned).filter(
    ([path, entry]) => path.startsWith("node_modules/") && !entry?.dev && !entry?.optional && !entry?.devOptional,
  );
  const onDisk = () => {
    for (const [path, entry] of runtime) {
      if (entry.version !== undefined && readObject(join(repo, path, "package.json"))?.version !== entry.version)
        return `${name(path)} is not on disk at version ${entry.version}`;
    }
    return null;
  };
  const recordFile = join(repo, "node_modules", ".package-lock.json");
  if (!existsSync(recordFile)) {
    if (!requireRecord) return onDisk();
    return runtime.length ? "npm has no record of an install there" : null;
  }
  const record = readObject(recordFile)?.packages;
  if (!record || typeof record !== "object") return formatMessage("setupDependencyRecordUnreadable", {});
  const same = (/** @type {any} */ one, /** @type {any} */ other) =>
    ["version", "resolved", "integrity", "link"].every((key) => one?.[key] === other?.[key]);
  for (const [path, entry] of Object.entries(record)) {
    if (path.startsWith("node_modules/") && (!pinned[path] || !same(entry, pinned[path])))
      return `${name(path)} ${pinned[path] ? "is not the version package-lock.json pins" : "is not in package-lock.json"}`;
  }
  for (const [path] of runtime) {
    if (!record[path]) return `${name(path)} is not installed`;
  }
  return onDisk();
}

/** Process IDs running a file from this checkout's endpoint folder, by ps (or the kernel process table when
 * `/bin/ps` is denied by a sandbox); null when neither can be run or the fallback scan is incomplete. Returns IDs only
 * so command-line arguments never reach user-facing output. Endpoints on any port, and the commands that read the model
 * list or usage, run from there.
 * @returns {number[] | null}
 */
function checkoutProcesses() {
  const folders = [...new Set([repo, realPath(repo)])].map((root) => `${join(root, "endpoint")}/`);
  const listed = spawnSync("/bin/ps", ["-axww", "-o", "pid=,command="], {
    encoding: "utf8",
    env: { LC_ALL: "C", PATH: "/usr/bin:/bin" },
    maxBuffer: Number.POSITIVE_INFINITY,
  });
  if (!listed.error && listed.status === 0) {
    return String(listed.stdout)
      .split("\n")
      .flatMap((line) => {
        const found = /^\s*(\d+)\s+(.*)$/.exec(line);
        return found &&
          Number(found[1]) !== process.pid &&
          Number(found[1]) !== listed.pid &&
          folders.some((folder) => found[2].includes(folder))
          ? [Number(found[1])]
          : [];
      });
  }
  const py = existsSync("/usr/bin/python3") ? "/usr/bin/python3" : "python3";
  const matched = spawnSync(py, ["-B", join(repo, "endpoint", "core", "process_table.py"), "match", ...folders], {
    encoding: "utf8",
    maxBuffer: Number.POSITIVE_INFINITY,
  });
  if (matched.error || matched.status !== 0) return null;
  /** @type {number[]} */
  const found = [];
  for (const line of String(matched.stdout ?? "").split("\n")) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    if (!/^\d+$/.test(trimmed)) return null;
    const pid = Number(trimmed);
    if (pid !== process.pid && pid !== matched.pid) found.push(pid);
  }
  return found;
}

/** Whether process `pid` still runs: answers signal 0 and is not a zombie, which has exited and only waits for its
 * parent to collect it. Uses the kernel process table when `/bin/ps` cannot run, and falls back to signal 0 when
 * neither can tell. */
function alive(/** @type {number} */ pid) {
  try {
    process.kill(pid, 0);
  } catch (error) {
    if (/** @type {any} */ (error)?.code !== "EPERM") return false;
  }
  const listed = spawnSync("/bin/ps", ["-o", "stat=", "-p", String(pid)], {
    encoding: "utf8",
    env: { LC_ALL: "C", PATH: "/usr/bin:/bin" },
  });
  if (!listed.error && listed.status === 0) {
    const state = String(listed.stdout).trim();
    return state !== "" && !state.startsWith("Z");
  }
  const py = existsSync("/usr/bin/python3") ? "/usr/bin/python3" : "python3";
  const inspected = spawnSync(py, ["-B", join(repo, "endpoint", "core", "process_table.py"), "info", String(pid)], {
    encoding: "utf8",
  });
  if (!inspected.error && inspected.status === 0) {
    const fields = String(inspected.stdout).trim().split(/\s+/);
    const state = fields[2] ?? "";
    return state !== "" && !state.startsWith("Z");
  }
  return true;
}

/**
 * Install the dependencies with npm ci, which empties node_modules before it fills it again, while nothing runs this
 * checkout's endpoint code, which loads its runtime packages from there. When this checkout's background service is
 * loaded as setup writes it, apart from SHELL_VARIABLES, setup removes it first and loads it again afterwards. Setup stops at once, and says what
 * to do, when the loaded service differs from what setup writes, when the program on the port does not answer, or when
 * this checkout's endpoint there writes another home's state folder. It asks this checkout's endpoint
 * on the port to finish its open turns and exit, without the update mark, so that endpoint starts nothing, and waits
 * as long as the turns take. Then it stops if any other process runs a file from this checkout's endpoint folder. It
 * holds the endpoint's start lock from before it looks until npm ci ends, so no Pi window starts an endpoint
 * meanwhile. True when npm ci ran and succeeded.
 * @param {string} why what node_modules lacks
 */
async function installDependencies(why) {
  const reason = `node_modules does not hold what package-lock.json pins (${why}), so setup must reinstall it with npm ci, which empties it first`;
  const service = shared.readService();
  if (otherCheckoutClaimsPort(service, endpointPort())) {
    say(`stop: ${MESSAGES.setupServicePortConflict}`);
    return false;
  }
  if (service?.root === realPath(repo)) {
    const job = printService();
    if (job.unclear) {
      say(
        `stop: ${reason}. Setup could not check whether launchd has this checkout's background service loaded (${job.unclear}). Nothing changed; run script/setup --check.`,
      );
      return false;
    }
    const contents = job.loaded ? serviceToPutBack() : null;
    if (contents !== null) return installUnderService(why, reason, contents);
    if (job.loaded) {
      say(
        `stop: ${reason}, and this checkout's background service is loaded with other settings than setup would write, so its endpoint would run while node_modules is replaced. Nothing changed. Run script/setup --revert-service, which waits for its open turns, then script/setup, then script/setup --service.`,
      );
      return false;
    }
  }
  return replacePackages(reason);
}

/** What the service's plist takes from the shell that installed it. These differ from shell to shell, so they do not
 * tell whether someone set the service up differently. */
const SHELL_VARIABLES = ["PATH", "LANG", "TMPDIR"];

/** The installed service's plist, when it is the one setup would write now apart from SHELL_VARIABLES, so setup can
 * remove the service and put the same plist back; otherwise null. */
function serviceToPutBack() {
  try {
    const installed = readFileSync(SERVICE_PLIST, "utf8");
    return withoutShellVariables(installed) === withoutShellVariables(serviceContents()) ? installed : null;
  } catch {
    return null;
  }
}

/** A plist's job as JSON with sorted keys, without SHELL_VARIABLES. @param {string} plist */
function withoutShellVariables(plist) {
  const read = spawnSync("/usr/bin/plutil", ["-convert", "json", "-o", "-", "--", "-"], {
    input: plist,
    encoding: "utf8",
  });
  const job = JSON.parse(read.stdout);
  for (const name of SHELL_VARIABLES) delete job.EnvironmentVariables?.[name];
  return JSON.stringify(job, sortKeys);
}

/**
 * Remove this checkout's loaded service, replace the packages, and load the service again. Removing it waits for its
 * open turns, as --revert-service does. The service is loaded again even when npm ci fails, so a later setup finds it.
 * @param {string} why @param {string} reason @param {string} contents the service's plist, put back as it was
 */
async function installUnderService(why, reason, contents) {
  // Checked before the service goes: without the state folder, setup could neither reinstall nor load it again.
  if (cannotReplace(reason)) return false;
  say(formatMessage("setupServiceReinstall", { reason: why }));
  if (!(await serviceCommand(false))) return false;
  const replaced = await replacePackages(reason);
  return (await serviceCommand(true, false, contents)) && replaced;
}

/** Whether this run may not replace the packages, with the reason printed. @param {string} reason */
function cannotReplace(reason) {
  const cannot = shared.notOwner();
  if (cannot)
    say(
      `stop: ${reason}. ${cannot.delegated ? `A delegated run (${shared.DELEGATED_VARIABLE}=1) may not take the endpoint's start lock, which keeps Pi windows from starting an endpoint meanwhile. Run setup from a terminal.` : `The state folder ${stateDir()} is not writable (${cannot.code}). Check its permissions, then run setup again.`}`,
    );
  return cannot !== null && cannot !== undefined;
}

/** installDependencies' work once no loaded service of this checkout is left. @param {string} reason */
async function replacePackages(reason) {
  if (cannotReplace(reason)) return false;
  const lock = join(stateDir(), "endpoint.lock");
  if (!shared.takeLock(lock)) {
    say(`stop: ${reason}, and a Pi window is starting the endpoint. Nothing changed; run setup again once it answers.`);
    return false;
  }
  try {
    if (!(await stopCheckoutEndpoint(reason))) return false;
    const others = checkoutProcesses();
    if (others === null) {
      say(
        `stop: ${reason}. Setup could not list the running processes (ps failed), so it cannot tell whether one runs this checkout's endpoint code. Run setup again.`,
      );
      return false;
    }
    if (others.length) {
      say(
        `stop: ${reason}, and ${others.length === 1 ? "this process runs" : "these processes run"} this checkout's endpoint code: ${others.map((pid) => `process ${pid}`).join("; ")}. Close the Pi windows that use ${others.length === 1 ? "it" : "them"}, or wait for ${others.length === 1 ? "it" : "them"} to end, then run setup again.`,
      );
      return false;
    }
    const npm = spawnSync(
      "npm",
      ["ci", "--omit=dev", "--omit=optional", "--ignore-scripts", "--no-audit", "--no-fund", "--loglevel=error"],
      { cwd: repo, encoding: "utf8" },
    );
    if (npm.error || npm.status !== 0) {
      const detail = npm.error?.message ?? `${npm.stdout}${npm.stderr}`.trimEnd();
      process.stderr.write(
        `stop: setup could not install the package's dependencies (npm ci failed). npm said:\n${detail}\n`,
      );
      return false;
    }
    return true;
  } finally {
    shared.dropLock(lock);
  }
}

/**
 * Make sure this checkout's endpoint does not run on the port: ask it to finish its open turns and exit, and wait,
 * with no limit, until its process has ended. An endpoint of another checkout loads its own node_modules and stays.
 * False, with the reason printed, when setup cannot tell or may not stop it.
 * @param {string} reason
 */
async function stopCheckoutEndpoint(reason) {
  const port = endpointPort();
  const home = await endpointHome();
  if (home.kind === "unconfirmed") {
    say(
      `stop: ${reason}, and a program on port ${port} did not answer setup's status request, so setup cannot tell whether this checkout's endpoint runs there. Nothing changed; run setup again. If the port keeps not answering, read ${join(stateDir(), "endpoint.log")}.`,
    );
    return false;
  }
  if (home.kind === "unknown") {
    say(`stop: ${shared.unidentifiedEndpointNote()}.`);
    return false;
  }
  if (home.kind === "none" || !home.root || realPath(home.root) !== realPath(repo)) return true;
  // A service's endpoint, even one whose plist setup cannot find: launchd starts it again when it exits.
  if (home.status?.service === true) {
    say(
      `stop: ${reason}, and this checkout's endpoint on port ${port} runs as a background service, which launchd starts again when it exits, so it would run while node_modules is replaced. Nothing changed. Unload the service first, with script/setup --revert-service, or with launchctl bootout ${target()} when setup cannot read its plist, then run setup again.`,
    );
    return false;
  }
  if (home.kind === "other") {
    say(
      `stop: ${reason}, and this checkout's endpoint on port ${port} writes another state folder (${home.folder}), which setup leaves alone. Nothing changed. Close the Pi windows that use it and wait for it to exit, then run setup again.`,
    );
    return false;
  }
  const path = shared.instancePath(home.instance, "/v1/drain");
  if (!path) {
    say(`stop: ${shared.unidentifiedEndpointNote()}.`);
    return false;
  }
  try {
    const answer = await local.fetch(`http://127.0.0.1:${port}${path}`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ protocol: -1, update: false }),
      signal: AbortSignal.timeout(3000),
    });
    const said = /** @type {{draining?: unknown, instance?: unknown}} */ (await answer.json());
    if (!answer.ok || said?.instance !== home.instance || said.draining !== true) {
      say(`stop: ${reason}, and the endpoint on port ${port} did not confirm that it would exit. Run setup again.`);
      return false;
    }
  } catch (error) {
    if (!nothingListens(error)) {
      say(`stop: ${reason}, and the endpoint on port ${port} did not confirm that it would exit. Run setup again.`);
      return false;
    }
  }
  // No limit: a drained endpoint admits no new turn and exits once its open turns end.
  let said = false;
  for (;;) {
    const now = await endpointHome();
    if (now.kind === "none") break;
    if (now.kind !== "unconfirmed" && now.instance !== home.instance) {
      say(`stop: ${reason}, and another endpoint took port ${port} while setup waited. Run setup again.`);
      return false;
    }
    if (!said) {
      said = true;
      say(
        `Waiting for the running endpoint (process ${home.pid}) to finish its open turns and exit, so npm ci does not empty node_modules under it. Setup waits as long as the turns take.`,
      );
    }
    await shared.sleep(200);
  }
  // The port is free; the process ends once it has stopped its CLI processes.
  while (typeof home.pid === "number" && alive(home.pid)) await shared.sleep(200);
  return true;
}

async function install() {
  const why = FROM_NPM ? npmMismatch() : dependencyMismatch();
  if (why !== null && FROM_NPM) {
    say(`stop: ${formatMessage("setupNpmDependency", { problem: why, package: PACKAGE })}`);
    return false;
  }
  if (why !== null && !(await installDependencies(why))) return false;
  const problems = prerequisites();
  if (problems.length) {
    for (const problem of problems) say(`stop: ${problem}`);
    return false;
  }
  // 1. The settings: saved when none exist, or with --reconfigure or --answers; otherwise the person's are kept.
  const existing = readObject(settingsPath());
  const answered = docsTrimAnswer();
  if (!existing || typeof existing.docsTrim !== "boolean" || values.reconfigure || answered !== undefined) {
    const docsTrim = answered ?? SHIPPED_DOCS_TRIM;
    // Setup changes only the key it documents: any other key in the file, such as a switch the person added, stays.
    writeJsonAtomic(settingsPath(), { ...(existing ?? {}), docsTrim });
    say(
      `Saved: shorter prompts ${docsTrim ? "on" : "off"} (${settingsPath()}). ${docsTrim ? "Pi's list of its own documentation files is left out for these models" : "Pi's list of its own documentation files is sent to these models"}. To change this, set "docsTrim" to ${!docsTrim} in that file.`,
    );
  } else {
    say(`Keeping your settings in ${settingsPath()}. Change a setting in that file.`);
  }
  // 2. The one question setup may ask: whether to turn on a setting in the CLI's own settings file (bridge.json
  // `otherSetting`). A package without one asks nothing.
  const offered = await offerOtherSetting();
  // 3. Install into Pi.
  const state = listed();
  if (!state.ok) {
    say(`stop: Pi's package list could not be read (pi list failed): ${state.error}`);
    return false;
  }
  if (!state.installed) {
    const result = run("pi", ["install", repo]);
    if (result.status !== 0) {
      say(`stop: pi install failed:\n${failure(result)}`);
      return false;
    }
    say(`Installed in Pi (agent folder ${agentDir()}).`);
  }
  // 4. Refresh the saved model list. On failure the extension uses the previous saved list, or offers none.
  const models = run(python(), [endpoint, "models", "--refresh"], MODELS_REFRESH_MS, endpointEnvironment());
  say(models.status === 0 ? `Read the model list from ${CLI}.` : refreshNote(models));
  // 5. Keep a matching endpoint. An endpoint that needs replacing keeps the code it started with, so ask it to
  // finish its work and exit. Draining never cuts off a turn in progress. When it exits while setup waits and Pi windows held it, setup starts the new version and
  // passes it each window's hold, as the window itself does at session start: a window that uses another provider
  // sends no request that would start it, and a delegated run may not start one. When it is still finishing turns
  // after the wait, the endpoint does the same itself as it exits (stopEndpoint's mark). Otherwise the next request
  // starts it.
  if (platform() === "darwin") {
    const before = await observeService();
    if (before.result !== "onDemand") {
      /** @type {"accepted" | "unconfirmed" | "delegated" | undefined} */
      let handoff;
      if (before.result === "outdated" && before.path && before.probe?.kind === "ours") {
        if (process.env[shared.DELEGATED_VARIABLE] === "1") handoff = "delegated";
        else {
          const answer = await shared.post(before.path, { protocol: -1, release_port: true }, before.origin);
          handoff =
            answer?.draining === true && answer.instance === before.probe.status.instance ? "accepted" : "unconfirmed";
        }
      } else if (before.result === "draining") handoff = "accepted";
      if (before.job.loaded === true) say(`Background service: ${MESSAGES.setupServiceLeavesLoaded}`);
      return (await check({ requireService: true, serviceHandoff: handoff })) && offered;
    }
    if (before.installed && !before.elsewhere) say(`Background service: ${MESSAGES.setupServiceUnloaded}`);
  }
  const { state: endpointState, folder: otherFolder, root: otherRoot, holders, handover } = await stopEndpoint(true);
  if (endpointState === "service") return (await check({ requireService: true })) && offered;
  const onDemandHandoff = endpointState === "busy" && holders?.length ? handover : undefined;
  if (endpointState === "unknown") {
    say(`stop: ${shared.unidentifiedEndpointNote()}.`);
    return false;
  }
  if (endpointState === "other") say(otherEndpointNote(/** @type {string} */ (otherFolder), otherRoot));
  else if ((endpointState === "exited" || endpointState === "none") && holds(endpointState, holders).length) {
    // The one rule: when no endpoint of this home answers and its holders.json lists holds, start the new version and
    // send it those holds. It covers an endpoint that just exited and a start that failed on an earlier run.
    const started = await startForHolders(holds(endpointState, holders));
    if (started !== true) {
      say(`stop: setup could not start the new version for the open Pi windows: ${started}. Run script/setup again.`);
      return false;
    }
    say(
      `${endpointState === "exited" ? "Stopped the running endpoint and started" : "Started"} the new version for the open Pi windows.`,
    );
  } else if (endpointState === "exited") say("Stopped the running endpoint; the next request starts the new version.");
  else if (onDemandHandoff)
    say("The running endpoint starts the new version for the open Pi windows when its open turns end.");
  else if (endpointState === "busy")
    say("The running endpoint exits when its open turns end; the next request after that starts the new version.");
  else if (endpointState === "unconfirmed") {
    say("stop: the endpoint did not confirm the request or changed during setup. Run script/setup again.");
    return false;
  }
  // 6. Read back.
  say("");
  const ok = await check({ onDemandHandoff });
  if (ok && offered) say("Done. Start Pi, or run /reload in a running Pi, then pick a model with /model.");
  return ok && offered;
}

/** Whether a request failed because nothing listens on the port. */
const nothingListens = (/** @type {any} */ error) => error?.cause?.code === "ECONNREFUSED";

/**
 * Whose endpoint answers on the port. `kind` "none": no endpoint of this package. "own": it writes one of this home's
 * state folders, the one in use or the default one (stateDirs), named in `folder`. "other": it writes another state
 * folder, named in `folder`, so it is another home's. "unknown": it says it is this package's endpoint but names no
 * state folder, or it is this home's and has no usable instance id, so it cannot be controlled safely. "unconfirmed": something
 * answered that setup could not read.
 * `status` identifies the endpoint that answered.
 * @returns {Promise<{kind: "none" | "own" | "other" | "unknown" | "unconfirmed", folder?: string, root?: string,
 *   pid?: number, instance?: string, status?: import("../extensions/endpoint.ts").Status}>}
 */
async function endpointHome() {
  try {
    const response = await local.fetch(`http://127.0.0.1:${endpointPort()}/status`, {
      signal: AbortSignal.timeout(800),
    });
    const status = /** @type {import("../extensions/endpoint.ts").Status} */ (await response.json());
    if (status?.package !== PACKAGE) return { kind: "none" };
    if (typeof status.state_dir !== "string" || !status.state_dir) return { kind: "unknown" };
    const folder = status.state_dir;
    const own =
      !(status.service && status.root !== realPath(repo)) &&
      stateDirs().some((each) => realPath(each) === realPath(folder));
    if (own && !shared.instancePath(status.instance, "")) return { kind: "unknown" };
    return {
      kind: own ? "own" : "other",
      folder,
      root: typeof status.root === "string" ? status.root : undefined,
      pid: typeof status.pid === "number" ? status.pid : undefined,
      instance: status.instance,
      status,
    };
  } catch (error) {
    return { kind: nothingListens(error) ? "none" : "unconfirmed" };
  }
}

/** Why setup leaves the endpoint on the port running: it writes another home's state folder, or it is another
 * checkout's background service writing one of this home's. @param {string} folder @param {string} [root] */
const otherEndpointNote = (folder, root) =>
  stateDirs().some((each) => realPath(each) === realPath(folder))
    ? `note: the endpoint on port ${endpointPort()} is the background service of another checkout${root ? `, ${root}` : ""}, so setup leaves it running.`
    : `note: the endpoint on port ${endpointPort()} writes another state folder (${folder}), so it belongs to another home; setup leaves it running.`;

/** Does this endpoint already run the intended code and startup options? An endpoint started on demand exits after
 * EXIT_IDLE_SECONDS without work; this checkout's background service never exits when idle, so it reports 0. */
function matchesInstall(/** @type {Awaited<ReturnType<typeof endpointHome>>} */ home) {
  const idle = home.status?.service === true ? 0 : Math.max(0, shared.EXIT_IDLE_SECONDS);
  return (
    home.kind === "own" &&
    home.status &&
    shared.whyNotMine(home.status) === null &&
    home.status.exit_idle_seconds === idle
  );
}

/**
 * Ask this home's endpoint to finish and exit using its instance-bound route. `none`, `other`, `unknown` and
 * `unconfirmed` come from endpointHome without a request. `exited` means it is gone; `busy` means it confirmed the
 * drain but still runs after 10 s. A changed endpoint or an unconfirmed answer returns `unconfirmed`, not success. Setup
 * reads `holders.json` after exit. The handover path also reads the file while the endpoint still runs, once the
 * instance confirms draining.
 *
 * With `update`, an endpoint still running from this package and state folder is asked to start the new version for
 * its holders after its turns end. `handover` names the on-demand instance that confirmed the mark. Without `update`, the request
 * takes an earlier mark back.
 * An on-demand update leaves service workers to the service path, even if one first answered here. It also leaves
 * a matching on-demand endpoint running, including one that takes over after the old instance confirms its drain.
 * Uninstall always asks this home's endpoint to exit.
 * @returns {Promise<{state: "none" | "other" | "unknown" | "unchanged" | "exited" | "busy" | "unconfirmed" | "service",
 *   folder?: string, root?: string, usageDir?: string, holders?: string[], handover?: string}>}
 */
async function stopEndpoint(update = false) {
  const port = endpointPort();
  const home = await endpointHome();
  if (home.kind !== "own")
    return {
      state: home.kind,
      folder: home.folder,
      root: home.root,
      usageDir: typeof home.status?.sandbox_usage_dir === "string" ? home.status.sandbox_usage_dir : undefined,
    };
  if (update && home.status?.service === true) return { state: "service" };
  const path = shared.instancePath(home.instance, "/v1/drain");
  if (!path) return { state: "unknown" };
  if (update && matchesInstall(home)) return { state: "unchanged" };
  // After exit, the file contains every hold the endpoint recorded. The busy handover path reads it before exit.
  // A window that asks for a hold after draining begins ensures an endpoint and tries the hold again.
  const holders = () => savedHolders(/** @type {string} */ (home.folder));
  /** @param {object} body */
  const drain = (body) =>
    local.fetch(`http://127.0.0.1:${port}${path}`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(3000),
    });
  try {
    const answer = await drain(update ? { protocol: -1, release_port: true } : { protocol: -1, update: false });
    const said = /** @type {{draining?: unknown, instance?: unknown}} */ (await answer.json());
    if (!answer.ok || said?.instance !== home.instance || said.draining !== true) return { state: "unconfirmed" };
  } catch (error) {
    return nothingListens(error) ? { state: "exited", holders: holders() } : { state: "unconfirmed" };
  }
  // An open Pi window can start the matching endpoint as soon as the old instance releases the port. Once the
  // old instance has confirmed its drain, keep that replacement without sending it a drain or a mark.
  /** @param {Awaited<ReturnType<typeof endpointHome>>} current */
  const matchingReplacement = (current) =>
    update && current.instance !== home.instance && current.status?.service !== true && matchesInstall(current);
  for (let i = 0; i < 50; i++) {
    await new Promise((r) => setTimeout(r, 200));
    const current = await endpointHome();
    if (current.kind === "none") return { state: "exited", holders: holders() };
    if (matchingReplacement(current)) return { state: "unchanged" };
    if (current.kind !== "unconfirmed" && (current.kind !== "own" || current.instance !== home.instance))
      return { state: "unconfirmed" };
  }
  if (!update) return { state: "busy" };
  // Do not mark a replacement that took the port after the last poll. A silent endpoint is still named by the
  // original instance in the request.
  const now = await endpointHome();
  if (matchingReplacement(now)) return { state: "unchanged" };
  if (now.kind !== "unconfirmed" && (now.kind !== "own" || now.instance !== home.instance))
    return { state: "unconfirmed" };
  // The endpoint starts its own package folder's code on its own state folder, so it gets the mark only when those are
  // the ones setup just installed and uses: then it starts what setup would start.
  const same =
    home.root &&
    realPath(home.root) === realPath(repo) &&
    realPath(/** @type {string} */ (home.folder)) === realPath(stateDir());
  if (!same) return { state: "busy" };
  // Marked only now, so exactly one program starts the new version: setup when the endpoint exits within the wait,
  // the endpoint itself when it exits later. An endpoint that does not say it took the mark starts nothing.
  try {
    const answer = await drain({ protocol: -1, update: true });
    const said = answer.ok
      ? /** @type {{draining?: unknown, update?: unknown, instance?: unknown}} */ (await answer.json())
      : null;
    if (said?.instance !== home.instance || said?.draining !== true) return { state: "unconfirmed" };
    return {
      state: "busy",
      holders: holders(),
      handover: said.update === true ? home.instance : undefined,
    };
  } catch (error) {
    if (nothingListens(error)) return { state: "exited", holders: holders() };
  }
  // A lost answer may mean the endpoint exited after taking the request. Only a refused connection establishes that
  // nothing listens now. A status response, even from the same instance, cannot confirm that the mark was taken.
  try {
    const answer = await local.fetch(`http://127.0.0.1:${port}/status`, { signal: AbortSignal.timeout(500) });
    await answer.body?.cancel();
  } catch (error) {
    if (nothingListens(error)) return { state: "exited", holders: holders() };
  }
  return { state: "unconfirmed" };
}

// ── The lock between a start and an uninstall ─────────────────────────────────────────────────────────────────
// A start that setup makes (--start-endpoint, and an update's start for the open windows) takes the lock of its state
// folder before it checks that the package is installed in Pi, and keeps it until the endpoint it started answers or
// the start has failed. Uninstall takes the lock of every state folder it removes (stateDirs) before its first change
// and keeps them to its last. So no start that setup makes can find the package installed and then start an endpoint,
// or write a state folder, after an uninstall has begun to remove them. Whoever finds a lock held does nothing and
// says so. A state folder's lock is the folder `<state folder>.lock` beside it, so uninstall never removes it, and
// taking it never creates the state folder.

/** This process's start, in seconds since the epoch, as a hold names a Pi process. */
const STARTED = Math.round(Date.now() / 1000 - process.uptime());
/** The locks this process holds: each lock folder and its owner file, and the folder above it that taking it created.
 * @type {{folder: string, owner: string, created: string | undefined}[]} */
const heldLocks = [];

/**
 * Take the lock of each state folder in `states` as `kind`, or none of them. A lock is a folder holding one owner
 * file, made under another name and renamed into place, which fails while another lock is there. A lock whose owner
 * process has ended (by its process id and start, as `running` decides) is free: only that owner file is removed, then
 * the folder only when it is empty, so a lock taken meanwhile stays. Returns null once all are taken, else the owner
 * that holds one.
 * @param {"start" | "uninstall" | "service"} kind
 * @param {string[]} states
 * @returns {{pid: number, kind: string} | null}
 */
function takeSetupLock(kind, states) {
  for (const state of [...new Set(states.map((each) => realPath(each)))].sort()) {
    const holder = takeOneLock(kind, `${state}.lock`);
    if (holder) {
      releaseSetupLock();
      return holder;
    }
  }
  return null;
}

/** @param {"start" | "uninstall" | "service"} kind @param {string} folder @returns {{pid: number, kind: string} | null} */
function takeOneLock(kind, folder) {
  const token = randomBytes(8).toString("hex");
  /** @type {string | undefined} */
  let created;
  for (;;) {
    // Made again each round: another process that created it may have removed it, empty, as it let go of its lock.
    created = mkdirSync(dirname(folder), { recursive: true, mode: 0o700 }) ?? created;
    const temporary = `${folder}.${token}.tmp`;
    try {
      mkdirSync(temporary, { mode: 0o700 });
      writeFileSync(join(temporary, `${token}.json`), JSON.stringify({ pid: process.pid, start: STARTED, kind }), {
        mode: 0o600,
      });
      renameSync(temporary, folder);
      heldLocks.push({ folder, owner: join(folder, `${token}.json`), created });
      return null;
    } catch (error) {
      rmSync(temporary, { recursive: true, force: true });
      const code = /** @type {any} */ (error)?.code;
      if (code === "ENOENT") continue;
      if (code !== "ENOTEMPTY" && code !== "EEXIST") throw error;
    }
    /** @type {string[]} */
    let owners = [];
    try {
      owners = readdirSync(folder).filter((name) => name.endsWith(".json"));
    } catch (error) {
      // Released meanwhile: take it again. A lock folder that cannot be read ends the attempt.
      if (/** @type {any} */ (error)?.code !== "ENOENT") throw error;
    }
    for (const name of owners) {
      const owner = readObject(join(folder, name));
      if (owner && running(`${owner.pid}:${owner.start}`)) {
        removeCreated(folder, created);
        return { pid: Number(owner.pid), kind: String(owner.kind) };
      }
      rmSync(join(folder, name), { force: true });
    }
    try {
      rmdirSync(folder);
    } catch (error) {
      // Not empty: another process took the lock meanwhile, and the next round finds its owner. Anything in it that is
      // no owner file keeps it full for good, so that ends the attempt, as does any other failure.
      const code = /** @type {any} */ (error)?.code;
      if (code === "ENOENT") continue;
      if (code !== "ENOTEMPTY" && code !== "EEXIST") throw error;
      /** @type {string[]} */
      let names;
      try {
        names = readdirSync(folder);
      } catch (inner) {
        // Released and removed since: take it again.
        if (/** @type {any} */ (inner)?.code === "ENOENT") continue;
        throw inner;
      }
      if (names.some((name) => !name.endsWith(".json"))) throw error;
    }
  }
}

/** Keep the start lock for a supervisor that must finish cleanup if this setup process goes away.
 * @param {{pid: number, start: number}} identity
 * @returns {() => void}
 */
function registerStartSupervisor(identity) {
  const folder = `${realPath(stateDir())}.lock`;
  if (!heldLocks.some((lock) => lock.folder === folder)) throw new Error("setup's start lock is not held");
  const record = JSON.stringify({ ...identity, kind: "start" });
  for (;;) {
    const token = randomBytes(8).toString("hex");
    const temporary = `${folder}.${token}.tmp`;
    const owner = join(folder, `${token}.json`);
    let fd;
    try {
      fd = openSync(temporary, "wx", 0o600);
    } catch (error) {
      if (/** @type {any} */ (error)?.code === "EEXIST") continue;
      throw error;
    }
    try {
      try {
        writeFileSync(fd, record);
      } finally {
        closeSync(fd);
      }
      // A hard link publishes the complete file without replacing an existing owner on a token collision.
      try {
        linkSync(temporary, owner);
        return () => rmSync(owner, { force: true });
      } catch (error) {
        if (/** @type {any} */ (error)?.code !== "EEXIST") throw error;
      }
    } finally {
      rmSync(temporary, { force: true });
    }
  }
}

/** Remove the empty folders that taking the lock `folder` created, from the deepest up to `created`. */
function removeCreated(/** @type {string} */ folder, /** @type {string | undefined} */ created) {
  if (!created) return;
  for (let path = dirname(folder); path.startsWith(created); path = dirname(path)) {
    try {
      rmdirSync(path);
    } catch {
      return;
    }
    if (path === created) return;
  }
}

/** Let go of every lock this process holds: its owner file, then the folder when it is empty, then the empty folders
 * taking it created. */
function releaseSetupLock() {
  releaseLocks([...heldLocks]);
}

/** Let go of the locks in `locks` that this process holds, as releaseSetupLock does. @param {typeof heldLocks} locks */
function releaseLocks(locks) {
  for (const lock of locks) {
    const at = heldLocks.indexOf(lock);
    if (at < 0) continue;
    heldLocks.splice(at, 1);
    rmSync(lock.owner, { force: true });
    try {
      rmdirSync(lock.folder);
    } catch {
      // Another process took it meanwhile.
      continue;
    }
    removeCreated(lock.folder, lock.created);
  }
}

/** Why a start does not run while `holder` has the lock. @param {{pid: number, kind: string}} holder */
const startRefused = (holder) =>
  holder.kind === "uninstall"
    ? `an uninstall of ${PACKAGE} is running (process ${holder.pid}), so no endpoint starts.`
    : holder.kind === "service"
      ? `setup is changing ${PACKAGE}'s background service (process ${holder.pid}), so no endpoint starts.`
      : `another start of ${PACKAGE}'s endpoint is running (process ${holder.pid}), so this one starts nothing.`;

/** Who holds a lock a change of the background service needs. @param {{pid: number, kind: string}} holder */
const lockRefused = (holder) =>
  holder.kind === "uninstall"
    ? `An uninstall of ${PACKAGE} is running (process ${holder.pid}).`
    : holder.kind === "service"
      ? `Another setup is changing the background service (process ${holder.pid}).`
      : `${PACKAGE}'s endpoint is starting (process ${holder.pid}).`;

/** Whether two paths name the same existing directory (including case-only spellings on macOS APFS),
 * falling back to resolved path equality when either path does not exist.
 * @param {string} a @param {string} b */
function samePath(a, b) {
  try {
    const sa = statSync(a);
    const sb = statSync(b);
    return sa.dev === sb.dev && sa.ino === sb.ino;
  } catch {
    return realPath(a) === realPath(b);
  }
}

/** Verified live draining peers still finishing turns in `folder/draining/*.json`.
 * When `canonicalPort` is given, considers only peers whose recorded canonical port matches it.
 * @param {string} folder @param {() => number} remaining @param {number} [canonicalPort] */
async function liveDrainingPeers(folder, remaining, canonicalPort) {
  const dir = join(folder, "draining");
  let records;
  try {
    records = opendirSync(dir);
  } catch {
    return [];
  }
  const expectedState = realPath(folder);
  /** @type {{instance: string, pid: number, port: number}[]} */
  const peers = [];
  try {
    for (;;) {
      const file = records.readSync();
      if (!file) break;
      if (!file.isFile() || !/^[0-9a-f]{32}\.json$/.test(file.name)) continue;
      if (remaining() <= 0) {
        peers.push({ instance: file.name, pid: 0, port: 0 });
        break;
      }
      const record = readObject(join(dir, file.name));
      if (!record || file.name !== `${record.instance}.json`) continue;
      if (canonicalPort !== undefined && record.canonical_port !== canonicalPort) continue;
      const { pid, started, port, instance } = record;
      if (
        !Number.isSafeInteger(pid) ||
        pid <= 1 ||
        !Number.isSafeInteger(started) ||
        started < 0 ||
        !Number.isInteger(port) ||
        port < 1 ||
        port > 65535
      )
        continue;
      const alive = () => (started > 0 ? shared.processRunning(pid, started) : Boolean(liveProcess(pid)));
      if (!alive()) continue;
      const left = remaining();
      if (left <= 0) {
        peers.push({ instance, pid, port });
        break;
      }
      const found = await shared.probe(`http://127.0.0.1:${port}`, Math.min(800, left));
      if (!alive()) continue;
      if (found.kind === "silent") {
        peers.push({ instance, pid, port });
        continue;
      }
      if (found.kind !== "ours") continue;
      const status = found.status;
      if (
        status.pid === pid &&
        status.instance === instance &&
        status.draining === true &&
        typeof status.state_dir === "string" &&
        samePath(status.state_dir, expectedState)
      )
        peers.push({ instance, pid, port });
    }
    return peers;
  } finally {
    records.closeSync();
  }
}

/** Wait up to 10 s total (scans, probes, and sleeps) for verified draining peers in `targets` to exit.
 * Returns the folders that still have a live draining peer when the deadline expires.
 * @param {{folder: string, canonicalPort?: number}[]} targets */
async function waitDrainingPeers(targets) {
  const deadline = Date.now() + 10_000;
  const remaining = () => deadline - Date.now();
  /** @type {Set<string>} */
  let busy = new Set();
  for (let i = 0; i <= 50; i++) {
    busy = new Set();
    for (const target of targets) {
      if ((await liveDrainingPeers(target.folder, remaining, target.canonicalPort)).length) busy.add(target.folder);
    }
    const left = remaining();
    if (!busy.size || i === 50 || left <= 0) return busy;
    await new Promise((r) => setTimeout(r, Math.min(200, left)));
  }
  return busy;
}

/** Remove this package's usage files from the sandbox usage folder: those whose providers name this package's provider. */
function removeUsageFiles() {
  const xdg = process.env.XDG_STATE_HOME || "";
  const stateBase = isAbsolute(xdg) ? xdg : join(process.env.HOME || homedir(), ".local", "state");
  const dir = join(stateBase, "pi-subagent-sandbox", "usage.d");
  try {
    if (!statSync(dir).isDirectory()) return 0;
  } catch {
    return 0;
  }
  let removed = 0;
  for (const name of readdirSync(dir).filter((n) => n.endsWith(".json"))) {
    const record = readObject(join(dir, name));
    if (
      record?.schema === "pi-subagent-sandbox.usage.v1" &&
      Array.isArray(record.providers) &&
      record.providers.includes(PROVIDER)
    ) {
      rmSync(join(dir, name));
      removed += 1;
    }
  }
  return removed;
}

async function uninstall() {
  let holder;
  try {
    holder = takeSetupLock("uninstall", stateDirs());
  } catch (error) {
    say(`not done: setup could not take its lock beside ${stateDir()} (${errorCode(error)}), so it changed nothing.`);
    return false;
  }
  if (holder) {
    say(
      holder.kind === "uninstall"
        ? `not done: another uninstall is running (process ${holder.pid}), so this one changed nothing.`
        : holder.kind === "service"
          ? `not done: setup is changing the background service (process ${holder.pid}), so uninstall changed nothing. Run uninstall again once it ends.`
          : `not done: ${PACKAGE}'s endpoint is starting (process ${holder.pid}), so uninstall changed nothing. Run uninstall again once it has started.`,
    );
    return false;
  }
  try {
    return await uninstallLocked();
  } finally {
    releaseSetupLock();
  }
}

async function uninstallLocked() {
  /** @type {string[]} */
  const failures = [];
  if (platform() === "darwin" && !(await serviceCommand(false, true))) return false;
  // Whose endpoint runs decides what may be deleted: when that cannot be told, nothing is.
  const before = await endpointHome();
  if (before.kind === "unknown") {
    say(`not done: ${shared.unidentifiedEndpointNote()}.`);
    return false;
  }
  const state = listed();
  if (!state.ok)
    failures.push(
      `Pi's package list could not be read (pi list failed: ${state.error}), so the package may still be installed.`,
    );
  // Removing an npm install deletes this folder, so that waits until everything else is done.
  else if (!FROM_NPM) removeFromPi(state.sources, failures);
  // Before the settings file goes, since it records what setup changed in the CLI's own settings file. A restore that
  // fails keeps that file, which holds the only record of what was there before.
  const unrestored = restoreOtherSetting();
  failures.push(...unrestored);
  if (unrestored.length) say(`Kept ${settingsPath()}: it records what setup changed in ${OTHER?.app}'s settings file.`);
  else if (!values["keep-settings"] && existsSync(settingsPath())) {
    rmSync(settingsPath());
    say(`Removed ${settingsPath()}.`);
  }
  // Keep the public endpoint serving while any private draining peer finishes its turns so Pi can forward held tool
  // results through the public port, matching drainService's order.
  const serviceBefore = shared.readService();
  /** @type {string[]} */
  const beforeInUseDirs = [];
  if (serviceBefore && !samePath(serviceBefore.root, repo)) beforeInUseDirs.push(serviceBefore.state);
  if (before.kind === "other" && before.folder) beforeInUseDirs.push(before.folder);
  // Check peers bound to this public port even in a state folder retained for another checkout's service, but only when
  // uninstall will stop this port's endpoint.
  /** @type {{folder: string, canonicalPort?: number}[]} */
  const preTargets = stateDirs().flatMap((folder) => {
    if (!beforeInUseDirs.some((used) => samePath(used, folder))) return [{ folder }];
    return before.kind === "own" ? [{ folder, canonicalPort: endpointPort() }] : [];
  });
  const preBusyDraining = await waitDrainingPeers(preTargets);
  if (preBusyDraining.size) {
    for (const target of preTargets) {
      if (preBusyDraining.has(target.folder))
        failures.push(formatMessage("setupUninstallDrainingPeer", { folder: target.folder }));
    }
    for (const failure of failures) say(`not done: ${failure}`);
    return false;
  }
  const { state: stopped, folder: otherFolder, root: otherRoot, usageDir: otherUsageDir } = await stopEndpoint();
  if (stopped === "other") say(otherEndpointNote(/** @type {string} */ (otherFolder), otherRoot));
  if (stopped === "unknown") failures.push(shared.unidentifiedEndpointNote());
  else if (stopped === "none" || stopped === "exited" || stopped === "other") {
    // An endpoint that writes any of these folders, the one in use or the default one, is this home's and was asked to
    // exit first ("exited"). "other" means the running endpoint is another home's, or another checkout's background
    // service. Another checkout's service, installed or running, keeps the folder it writes: its log, holds, saved
    // model list and usage are there, and it would write the folder again.
    /** @type {{folder: string, root: string}[]} */
    const inUse = [];
    const service = shared.readService();
    if (service && !samePath(service.root, repo)) inUse.push({ folder: service.state, root: service.root });
    if (stopped === "other") inUse.push({ folder: /** @type {string} */ (otherFolder), root: otherRoot ?? "" });
    /** @type {string[]} */
    const removable = [];
    for (const folder of stateDirs()) {
      const match = inUse.find((entry) => samePath(entry.folder, folder));
      if (match === undefined) removable.push(folder);
      else if (existsSync(folder))
        say(
          `Kept ${folder}: the background service of another checkout${match.root ? `, ${match.root},` : ""} writes it. To remove the folder, run script/setup --revert-service in that checkout, then uninstall here again.`,
        );
    }
    const busyDraining = await waitDrainingPeers(removable.map((folder) => ({ folder })));
    for (const folder of removable) {
      if (busyDraining.has(folder)) failures.push(formatMessage("setupUninstallDrainingPeer", { folder }));
      else failures.push(...removeStateFolder(folder));
    }
    // Remove shared sandbox usage files once no endpoint using this installation's state or usage folder is still
    // running or draining. Compare existing usage directories by device and inode (via samePath) so case-differing
    // spellings on macOS APFS still match.
    const stateInUse = stateDirs().some((folder) => inUse.some((entry) => samePath(entry.folder, folder)));
    const xdg = process.env.XDG_STATE_HOME || "";
    const defaultBase = join(process.env.HOME || homedir(), ".local", "state");
    const myUsageDir = join(isAbsolute(xdg) ? xdg : defaultBase, "pi-subagent-sandbox", "usage.d");
    const serviceUsageDir =
      service && !samePath(service.root, repo)
        ? join(
            isAbsolute(service.xdgStateHome || "") ? /** @type {string} */ (service.xdgStateHome) : defaultBase,
            "pi-subagent-sandbox",
            "usage.d",
          )
        : null;
    const otherSharesUsage =
      stopped === "other" && typeof otherUsageDir === "string" && otherUsageDir !== ""
        ? samePath(otherUsageDir, myUsageDir)
        : false;
    const usageInUse =
      stateInUse || (serviceUsageDir !== null && samePath(serviceUsageDir, myUsageDir)) || otherSharesUsage;
    if (!busyDraining.size && !usageInUse) {
      const files = removeUsageFiles();
      if (files) say(`Removed ${files} usage file${files === 1 ? "" : "s"} from the sandbox usage folder.`);
    }
  } else if (stopped === "busy") {
    failures.push(
      `the running endpoint is still finishing its sessions, so its state folder ${stateDir()} stays. Run uninstall again later.`,
    );
  } else {
    failures.push(
      `the running endpoint did not confirm that it would exit, so its state folder ${stateDir()} stays. Run uninstall again later.`,
    );
  }
  if (FROM_NPM && !failures.length) removeFromPi(state.sources, failures);
  for (const failure of failures) say(`not done: ${failure}`);
  if (!failures.length) say("Done.");
  return failures.length === 0;
}

/** @param {string[]} sources as Pi names them @param {string[]} failures */
function removeFromPi(sources, failures) {
  if (!sources.length) return;
  const failed = sources.map((source) => run("pi", ["remove", source])).filter((result) => result.status !== 0);
  for (const result of failed) failures.push(`pi remove failed: ${failure(result)}`);
  if (!failed.length) say("Removed the package from Pi.");
}

/** Whether the endpoint has saved a model list the extension can offer: `catalog/<provider>.json` in the state folder
 * (or `<ENV>_CATALOG_DIR`), of the catalog schema, with at least one model, as the extension's readSavedModels checks.
 * @param {string} folder the state folder */
function savedModelList(folder) {
  const file = join(resolve(process.env[`${ENV}_CATALOG_DIR`] || join(folder, "catalog")), `${PROVIDER}.json`);
  const data = readObject(file);
  return (
    data?.schema === `${CONFIG.schemaPrefix}.catalog.v1` &&
    data.provider === PROVIDER &&
    Array.isArray(data.models) &&
    data.models.length > 0
  );
}

/** Start the endpoint through the extension's own start path, unless this package's own endpoint already answers.
 * With no saved model list, save one first: a Pi that may not own the endpoint offers only the saved list, and this
 * command runs where the CLI's sign-in can be read. A failed refresh is a note; the endpoint still starts. */
/** The holds to pass to a new endpoint: those of the endpoint that just exited, or, when none was running, those
 * the state folders setup works on still list. */
const holds = (/** @type {string} */ state, /** @type {string[] | undefined} */ exited) =>
  state === "exited" ? (exited ?? []) : [...new Set(stateDirs().flatMap((folder) => savedHolders(folder)))];

/** Whether the Pi process a hold names (`<pid>:<start>`, the start in seconds since the epoch) still runs, as the
 * endpoint's owner_alive decides: ps lists the process, not as a zombie, with a start within 3 s of the one named.
 * When ps cannot tell, a process id that answers counts as running. */
function running(/** @type {string} */ hold) {
  const [pid, start] = hold.split(":").map(Number);
  return shared.processRunning(pid, start);
}

/** The holds an endpoint kept in `folder`'s holders.json; none when the file is missing or unreadable. */
function savedHolders(/** @type {string} */ folder) {
  try {
    const saved = JSON.parse(readFileSync(join(folder, "holders.json"), "utf8"));
    return Array.isArray(saved?.holders)
      ? saved.holders.filter((/** @type {unknown} */ h) => typeof h === "string")
      : [];
  } catch {
    return [];
  }
}

/** Start the endpoint from the code just installed, through the extension's own start path, and hold it for the Pi
 * windows in `holders`, as each window does at session start. True when the new endpoint recorded the holds, else
 * the reason it did not. */
async function startForHolders(/** @type {string[]} */ holders) {
  const bridge = shared;
  let holder;
  try {
    holder = takeSetupLock("start", [stateDir()]);
  } catch (error) {
    return `setup could not take its lock beside ${stateDir()} (${errorCode(error)})`;
  }
  if (holder) return startRefused(holder).replace(/\.$/, "");
  try {
    // Checked under the lock, as --start-endpoint does: an uninstall may have run since setup installed the package.
    const state = listed();
    if (!state.ok) return `Pi's package list could not be read (pi list failed): ${state.error}`;
    if (!state.installed) return `${PACKAGE} is not installed in Pi`;
    const environment = { ...process.env };
    delete environment[bridge.DELEGATED_VARIABLE];
    for (;;) {
      let endpoint;
      try {
        endpoint = await bridge.ensureEndpoint(() => {}, undefined, environment, registerStartSupervisor);
      } catch (error) {
        return String(/** @type {any} */ (error)?.message ?? error);
      }
      const path = bridge.instancePath(endpoint.instance, "/v1/hold");
      if (!path) return bridge.unidentifiedEndpointNote();
      const answer = await bridge.post(path, { holders });
      if (answer?.ignored === true) continue;
      if (!answer || answer.instance !== endpoint.instance) return "it did not take the holds";
      if (answer.draining === true) continue;
      if (!Array.isArray(answer.holders) || typeof answer.recorded !== "boolean") return "it did not take the holds";
      return true;
    }
  } finally {
    releaseSetupLock();
  }
}

async function startEndpointCommand() {
  // Under the lock between a start and an uninstall, from before the check that the package is installed until the
  // endpoint answers: an endpoint starts only while the package is installed in Pi, as --check reads it, and the
  // first thing uninstall takes away is that. So a start that runs after an uninstall, such as the one an exiting
  // endpoint runs at a handover, creates and writes nothing, and one that runs while an uninstall is under way starts
  // nothing.
  let holder;
  try {
    holder = takeSetupLock("start", [stateDir()]);
  } catch (error) {
    process.stderr.write(`stop: setup could not take its lock beside ${stateDir()} (${errorCode(error)}).\n`);
    return false;
  }
  if (holder) {
    process.stderr.write(`stop: ${startRefused(holder)}\n`);
    return false;
  }
  try {
    return await startLocked();
  } finally {
    releaseSetupLock();
  }
}

async function startLocked() {
  const bridge = shared;
  const state = listed();
  if (!state.ok || !state.installed) {
    process.stderr.write(
      state.ok
        ? `stop: ${PACKAGE} is not installed in Pi (agent folder ${agentDir()}), so no endpoint starts. Run ${shellQuote(join(repo, "script", "setup"))} to install it.\n`
        : `stop: Pi's package list could not be read (pi list failed): ${state.error}\n`,
    );
    return false;
  }
  if (!savedModelList(bridge.STATE_DIR)) {
    const models = run(python(), [endpoint, "models", "--refresh"], MODELS_REFRESH_MS, endpointEnvironment());
    say(
      models.status === 0 && savedModelList(bridge.STATE_DIR)
        ? `Saved the model list from ${CLI}.`
        : refreshNote(models),
    );
  }
  /** @type {string[]} */
  const steps = [];
  try {
    const environment = { ...process.env };
    delete environment[bridge.DELEGATED_VARIABLE];
    const status = await bridge.ensureEndpoint(
      (line) => steps.push(line),
      undefined,
      environment,
      registerStartSupervisor,
    );
    for (const line of steps) say(line);
    say(
      steps.length
        ? `ok: ${PACKAGE}'s endpoint answers on port ${bridge.PORT} (process ${status.pid}).`
        : `ok: ${PACKAGE}'s endpoint was already running on port ${bridge.PORT} (process ${status.pid}).`,
    );
    return true;
  } catch (error) {
    for (const line of steps) say(line);
    process.stderr.write(`stop: ${/** @type {any} */ (error)?.message ?? error}\n`);
    return false;
  }
}

// ── The background service ─────────────────────────────────────────────────────────────────────────────────

const { SERVICE_PLIST, SERVICE_LABEL } = shared;
const DEFAULT_SERVICE_EXIT_SECONDS = 86_400;
const gui = () => `gui/${process.getuid?.()}`;
const target = () => `${gui()}/${SERVICE_LABEL}`;

/** @param {ReturnType<typeof readObject>} settings */
function serviceExitTimeout(settings) {
  if (!settings || !("serviceExitTimeoutSeconds" in settings)) return DEFAULT_SERVICE_EXIT_SECONDS;
  const seconds = settings.serviceExitTimeoutSeconds;
  return Number.isInteger(seconds) && seconds >= 1 && seconds <= 2_147_483_647 ? Number(seconds) : null;
}

const invalidServiceExitTimeout = () =>
  `"serviceExitTimeoutSeconds" must be an integer from 1 to 2147483647 in ${settingsPath()}.`;

/** @param {string[]} args */
function launchctl(args) {
  // launchd enforces the installed job's ExitTimeOut on bootout, not the value for a replacement job.
  return run(shared.launchctl(), args, args[0] === "bootout" ? 0 : 30_000);
}

/** @param {import('../extensions/endpoint.ts').ServiceAddress} service */
const serviceOrigin = (service) => `http://127.0.0.1:${service.port}`;

/** @param {import('../extensions/endpoint.ts').Status} status
 * @param {import('../extensions/endpoint.ts').ServiceAddress} service */
const serves = (status, service) => status.root === service.root && status.state_dir === service.state;

/** What `launchctl print` says of the job: `loaded` true or false, with what it printed; or `unclear`, why it tells
 * nothing: launchctl could not run or finish, ended by a signal, or exited with any code but 0 and launchd's
 * not-found code. Only a clear answer is ever read as loaded or not loaded. */
function printService() {
  const printed = launchctl(["print", target()]);
  if (printed.error)
    return { loaded: null, stdout: "", unclear: `launchctl could not be run (${errorCode(printed.error)})` };
  const answer = shared.launchctlAnswer(printed.status, printed.signal);
  return typeof answer === "string"
    ? { loaded: null, stdout: "", unclear: answer }
    : { loaded: answer, stdout: String(printed.stdout ?? ""), unclear: null };
}

/** @param {unknown} pid */
function liveProcess(pid) {
  if (typeof pid !== "number" || !Number.isSafeInteger(pid) || pid <= 1) return null;
  const result = spawnSync("/bin/ps", ["-p", String(pid), "-o", "ppid=", "-o", "stat="], { encoding: "utf8" });
  const row = result.status === 0 && /^\s*(\d+)\s+([^\s]+)\s*$/.exec(result.stdout);
  return row && !row[2].startsWith("Z") ? { parent: Number(row[1]) } : null;
}

/** @param {Awaited<ReturnType<typeof shared.probe>>} probe @param {string} [handover] */
function canServeHolders(probe, handover) {
  if (probe.kind !== "ours") return false;
  const worker = probe.status;
  if (worker.draining !== true) return shared.whyNotMine(worker, undefined, true) === null;
  return (
    handover === worker.instance &&
    worker.protocol === shared.PROTOCOL &&
    shared.instancePath(worker.instance, "/v1/hold") !== null &&
    worker.service === false &&
    worker.root === realPath(repo) &&
    worker.state_dir === realPath(stateDir())
  );
}

/** @param {ReturnType<typeof shared.readService>} service @param {number} port */
function otherCheckoutClaimsPort(service, port) {
  return service !== null && service.port === port && service.root !== realPath(repo);
}

/** Prove the live job and its endpoint against the checkout's install configuration, not the plist's port. */
async function observeService() {
  const expected = serviceProgram();
  const address = { root: realPath(repo), state: realPath(stateDir()), port: endpointPort() };
  const origin = serviceOrigin(address);
  const job = printService();
  const service = shared.readService();
  const installed = service !== null || existsSync(SERVICE_PLIST);
  const program = loadedProgram(job.stdout);
  const matchesLoaded = job.loaded === true && sameProgram(expected, program);
  const keepAlive =
    service?.keepAlive === true &&
    /^\tproperties = (.+)$/m.exec(job.stdout)?.[1].split(" | ").includes("keepalive") === true;
  const otherCheckout = service !== null && service.root !== address.root;
  const portConflict = otherCheckoutClaimsPort(service, address.port);
  const elsewhere = otherCheckout && !portConflict && job.loaded === true && sameProgram(service, program);
  // Without a plist, an inconclusive launchctl response does not identify a service. Check the port before using
  // the on-demand path: a worker that identifies itself as a service is not safe to restart that way.
  const probe =
    (job.loaded || (job.unclear && !installed)) && !elsewhere && !portConflict ? await shared.probe(origin) : null;
  const status = probe?.kind === "ours" ? probe.status : null;
  const path = status && shared.instancePath(status.instance, "/v1/drain");
  const pid = Number(/^\tpid = ([1-9]\d*)$/m.exec(job.stdout)?.[1]);
  /** @type {keyof typeof serviceProofMessages | "current" | "onDemand"} */
  let result;
  if (job.unclear && (installed || status?.service === true)) result = "loadUnknown";
  else if (portConflict) result = "portConflict";
  else if (!job.loaded || elsewhere) result = "onDemand";
  else if (!matchesLoaded) result = "program";
  else if (!sameProgram(expected, service)) result = "plist";
  else if (!keepAlive) result = "keepAlive";
  else if (!liveProcess(pid)) result = "supervisor";
  else if (probe?.kind === "foreign") result = "foreign";
  else if (!status) result = "noStatus";
  else if (
    status.service !== true ||
    !serves(status, address) ||
    !path ||
    status.protocol !== shared.PROTOCOL ||
    typeof status.draining !== "boolean" ||
    typeof status.code !== "string" ||
    !/^[0-9a-f]{64}$/.test(status.code)
  )
    result = "identity";
  else if (status.pid === pid || liveProcess(status.pid)?.parent !== pid) result = "worker";
  else if (status.draining) result = "draining";
  else if (status.code !== shared.codeDigest()) result = "outdated";
  else result = "current";
  return { job, service, installed, probe, origin, path, result, registered: matchesLoaded && keepAlive, elsewhere };
}

/** A note when this checkout's loaded LaunchAgent does not match the current shell's XDG_STATE_HOME, or "".
 * @param {Awaited<ReturnType<typeof observeService>>} now */
function serviceXdgNote(now) {
  if (
    !now.service ||
    now.job.loaded !== true ||
    now.elsewhere ||
    now.service.root !== realPath(repo) ||
    !sameProgram(now.service, loadedProgram(now.job.stdout))
  )
    return "";
  const expected = isAbsolute(process.env.XDG_STATE_HOME || "") ? process.env.XDG_STATE_HOME : undefined;
  const loadedEnv = loadedEnvironment(now.job.stdout);
  const actual = loadedEnv !== null ? loadedEnv.XDG_STATE_HOME : now.service.xdgStateHome;
  const plistActual = now.service.xdgStateHome;
  const sameXdg = (/** @type {string | undefined} */ a, /** @type {string | undefined} */ b) =>
    a === b || (a !== undefined && b !== undefined && samePath(a, b));
  if (sameXdg(actual, expected) && sameXdg(plistActual, expected)) return "";
  const command = `${shellQuote(join(repo, "script", "setup"))} --service`;
  if (expected !== undefined) return formatMessage("setupServiceXdgMismatch", { xdg: expected, command });
  return formatMessage("setupServiceXdgExtra", { xdg: /** @type {string} */ (actual ?? plistActual), command });
}

const serviceProofMessages = {
  loadUnknown: MESSAGES.setupServiceLoadUnknown,
  program: MESSAGES.setupServiceProgram,
  portConflict: MESSAGES.setupServicePortConflict,
  plist: MESSAGES.setupServicePlist,
  keepAlive: MESSAGES.setupServiceNoKeepAlive,
  supervisor: MESSAGES.setupServiceJobStopped,
  foreign: MESSAGES.setupServiceForeign,
  noStatus: MESSAGES.setupServiceUnavailable,
  identity: MESSAGES.setupServiceIdentity,
  worker: MESSAGES.setupServiceUnowned,
  draining: MESSAGES.setupServiceDraining,
  outdated: MESSAGES.setupServiceNeedsRestart,
};

/** The service as it is now. Once a worker has agreed to leave, nothing answers on the port until its replacement
 * listens. That takes a moment, so setup looks again until then, within the start path's own limit.
 * @param {"accepted" | "unconfirmed" | "delegated"} [handoff] */
async function observeReplacement(handoff) {
  const deadline = Date.now() + shared.START_TIMEOUT_MS;
  for (;;) {
    const now = await observeService();
    if (handoff !== "accepted" || now.result !== "noStatus" || Date.now() >= deadline) return now;
    await shared.sleep(200);
  }
}

/** @param {Awaited<ReturnType<typeof observeService>>} now
 * @param {"accepted" | "unconfirmed" | "delegated"} [handoff] */
function serviceLine(now, required = false, handoff) {
  const prefix = `Background service: ${now.installed ? "installed" : "not installed"}, ${now.job.unclear ? "load status unknown" : now.job.loaded ? "loaded" : "not loaded"}.`;
  if (now.elsewhere)
    return required
      ? `${prefix} ${MESSAGES.setupServiceNotConfirmed} ${MESSAGES.setupServiceElsewhere}`
      : `${prefix} ${MESSAGES.setupServiceElsewhere}`;
  if (now.result === "onDemand" && !required) return prefix;
  if (now.result === "current") return `${prefix} ${MESSAGES.setupServiceCurrent}`;
  const message =
    now.result === "onDemand"
      ? MESSAGES.setupServiceNoJob
      : now.result === "noStatus" && handoff === "accepted"
        ? MESSAGES.setupServiceRestartPending
        : now.result === "outdated" && handoff === "unconfirmed"
          ? MESSAGES.setupServiceDrainUnconfirmed
          : now.result === "outdated" && handoff === "delegated"
            ? MESSAGES.setupServiceDelegated
            : serviceProofMessages[now.result];
  return `${prefix} ${MESSAGES.setupServiceNotConfirmed} ${message}`;
}

/** How long setup waits for open turns: the same serviceExitTimeoutSeconds that launchd waits on bootout. */
function drainSeconds() {
  const seconds = serviceExitTimeout(readObject(settingsPath()));
  if (seconds === null) throw new Error(invalidServiceExitTimeout());
  return seconds;
}

/** The turn counts of this launchd supervisor's private workers, not those of another job or an on-demand start.
 * A verified worker still has work to finish while its drain record and private listener remain, even when its last
 * response is closing and it no longer lists a session.
 * @param {import('../extensions/endpoint.ts').ServiceAddress} service @param {number} supervisor
 * @param {(origin: string) => ReturnType<typeof shared.probe>} probe
 * @param {() => number} remaining */
async function privateServiceTurns(service, supervisor, probe, remaining) {
  const folder = join(service.state, "draining");
  let records;
  try {
    records = opendirSync(folder);
  } catch {
    return [];
  }
  const python = existsSync("/usr/bin/python3") ? "/usr/bin/python3" : "python3";
  const table = join(repo, "endpoint", "core", "process_table.py");
  /** @param {number} pid @param {number} started */
  const belongs = (pid, started) => {
    const inspected = spawnSync(python, ["-B", table, "info", String(pid)], {
      encoding: "utf8",
      timeout: remaining(),
      // Stop only the process-table reader if the wait ends while it is running.
      killSignal: "SIGKILL",
    });
    remaining();
    if (inspected.status !== 0) return false;
    const [parent, , state, start] = inspected.stdout.trim().split(/\s+/);
    return Number(parent) === supervisor && !!state && !state.startsWith("Z") && Number(start) === started;
  };
  const counts = [];
  try {
    for (;;) {
      remaining();
      const file = records.readSync();
      if (!file) break;
      if (!file.isFile() || !/^[0-9a-f]{32}\.json$/.test(file.name)) continue;
      const record = readObject(join(folder, file.name));
      if (!record || file.name !== `${record.instance}.json` || record.canonical_port !== service.port) continue;
      const { pid, started, port, instance } = record;
      if (
        !Number.isSafeInteger(pid) ||
        pid <= 1 ||
        !Number.isSafeInteger(started) ||
        started <= 0 ||
        !Number.isInteger(port) ||
        port < 1 ||
        port > 65535 ||
        port === service.port
      )
        continue;
      if (!belongs(pid, started)) continue;
      const found = await probe(serviceOrigin({ ...service, port }));
      if (!belongs(pid, started)) continue;
      if (found.kind === "silent") counts.push(0);
      if (found.kind !== "ours") continue;
      const status = found.status;
      if (
        status.pid === pid &&
        status.instance === instance &&
        status.service === true &&
        status.draining === true &&
        serves(status, service) &&
        Array.isArray(status.sessions)
      )
        counts.push(status.sessions.length);
    }
    return counts;
  } finally {
    records.closeSync();
  }
}

/** Before unload, leave the public worker serving while private workers finish: Pi uses it to forward held tool
 * results. Read private records after sampling the public port, because workers publish them before releasing it.
 * Recheck the public port before returning; a replacement can bind while setup checks its private peers.
 * A replacement that binds after the final empty check is not part of this wait. It has the installed job's
 * launchd grace period to finish. When clearing an on-demand endpoint for a new job (`waitForExit`), the public
 * port must stop listening.
 * @param {import('../extensions/endpoint.ts').ServiceAddress} service
 * @param {{waitForExit?: boolean, supervisor?: number}} [options] */
async function drainService(service, { waitForExit = false, supervisor } = {}) {
  const origin = serviceOrigin(service);
  const seconds = drainSeconds();
  const deadline = Date.now() + seconds * 1000;
  function remaining() {
    const time = deadline - Date.now();
    if (time > 0) return time;
    throw new Error(
      `The endpoint is still finishing its turns after serviceExitTimeoutSeconds (${seconds} second${seconds === 1 ? "" : "s"}).`,
    );
  }
  const poll = () => shared.sleep(Math.min(200, remaining()));
  /** @param {string} address */
  const probe = async (address) => {
    const found = await shared.probe(address, remaining());
    remaining();
    return found;
  };
  /** @type {Set<string>} */
  const asked = new Set();
  let said = false;
  /** @param {number} open */
  function noteWait(open) {
    if (said || open <= 0) return;
    said = true;
    say(
      `Background service: waiting up to ${seconds} second${seconds === 1 ? "" : "s"} for ${open} open turn${open === 1 ? "" : "s"} to finish.`,
    );
  }
  async function privateBusy() {
    if (!supervisor) return false;
    const counts = await privateServiceTurns(service, supervisor, probe, remaining);
    remaining();
    noteWait(counts.reduce((sum, count) => sum + count, 0));
    return counts.length !== 0;
  }
  for (;;) {
    const found = await probe(origin);
    if (await privateBusy()) {
      await poll();
      continue;
    }
    if (found.kind === "none") {
      if (!supervisor || (await probe(origin)).kind === "none") return;
      // Check for new private records before asking the replacement to drain.
      continue;
    }
    // An endpoint asked to drain may stop answering for a moment as it exits.
    if (found.kind === "silent" && asked.size) {
      await poll();
      continue;
    }
    if (found.kind !== "ours" || !serves(found.status, service))
      throw new Error(`Cannot confirm the endpoint on port ${service.port}.`);
    const status = found.status;
    const instance = String(status.instance);
    const path = shared.instancePath(status.instance, "/v1/drain");
    if (!path) throw new Error(shared.unidentifiedEndpointNote());
    let open = Array.isArray(status.sessions) && status.draining === true ? status.sessions.length : null;
    if (!asked.has(instance)) {
      const answer = await shared.post(path, { protocol: -1, update: false }, origin, remaining());
      remaining();
      if (answer?.draining !== true || answer.instance !== status.instance) {
        // It may have exited or moved to a private port between the status and the request.
        const after = await probe(origin);
        if (after.kind === "none") {
          if (!supervisor) return;
          continue;
        }
        if (after.kind === "ours" && after.status.instance !== status.instance) continue;
        throw new Error("The endpoint did not confirm the drain.");
      }
      asked.add(instance);
      open = Number.isInteger(answer.sessions) ? Number(answer.sessions) : 0;
    }
    noteWait(open ?? 0);
    if (!waitForExit && open === 0 && !(await privateBusy())) {
      if (!supervisor) return;
      const last = await probe(origin);
      if (last.kind === "none" || (last.kind === "ours" && last.status.instance === status.instance)) return;
    }
    await poll();
  }
}

function serviceProgram() {
  const program = "/usr/bin/python3";
  return {
    program,
    args: [
      program,
      join(realPath(repo), "endpoint", "endpoint.py"),
      "serve",
      "--port",
      String(endpointPort()),
      "--state-dir",
      stateDir(),
      "--service",
    ],
  };
}

/** A JSON.stringify replacer that gives every object's keys in sorted order.
 * @param {string} _key @param {any} value */
function sortKeys(_key, value) {
  return value && typeof value === "object" && !Array.isArray(value)
    ? Object.fromEntries(
        Object.keys(value)
          .sort()
          .map((key) => [key, value[key]]),
      )
    : value;
}

function serviceContents() {
  const exitTimeout = serviceExitTimeout(readObject(settingsPath()));
  if (exitTimeout === null) throw new Error(invalidServiceExitTimeout());
  const environment = Object.fromEntries(
    Object.entries(endpointEnvironment()).filter(([key, value]) => shared.keepsVariable(key, value)),
  );
  const log = join(stateDir(), "endpoint.log");
  const job = {
    Label: SERVICE_LABEL,
    ProgramArguments: serviceProgram().args,
    WorkingDirectory: realPath(repo),
    EnvironmentVariables: { ...environment, HOME: homedir() },
    RunAtLoad: true,
    KeepAlive: true,
    // With no ProcessType, launchd runs the job and every process it starts at utility priority, below a Pi window's,
    // and under load the endpoint stops answering. A process cannot lift that itself; Interactive runs it as an app.
    ProcessType: "Interactive",
    ExitTimeOut: exitTimeout,
    StandardOutPath: log,
    StandardErrorPath: log,
  };
  // A stable key order keeps repeated setup runs byte-identical. The plist uses no code digest or sign-in.
  const plist = spawnSync("/usr/bin/plutil", ["-convert", "xml1", "-o", "-", "--", "-"], {
    input: JSON.stringify(job, sortKeys),
    encoding: "utf8",
  });
  if (plist.status !== 0) throw new Error("Could not make the background service's plist.");
  return plist.stdout;
}

/** The lock every change of the background service holds, from before it reads anything to its last step: a folder
 * beside the plist, taken as setup's state-folder locks are. */
const SERVICE_LOCK = `${SERVICE_PLIST}.lock`;

/** Take the background service's lock, then the setup lock of each state folder that this process does not hold yet,
 * or none of them. Returns the locks taken, or the owner that holds one. */
function takeServiceLock() {
  const folders = [SERVICE_LOCK, ...[...new Set(stateDirs().map((each) => `${realPath(each)}.lock`))].sort()];
  /** @type {typeof heldLocks} */
  const taken = [];
  for (const folder of folders) {
    if (heldLocks.some((lock) => lock.folder === folder)) continue;
    let holder;
    try {
      holder = takeOneLock("service", folder);
    } catch (error) {
      releaseLocks(taken);
      throw error;
    }
    if (holder) {
      releaseLocks(taken);
      return { holder, taken: [] };
    }
    taken.push(heldLocks[heldLocks.length - 1]);
  }
  return { holder: null, taken };
}

/** The program and arguments that launchctl print shows for the loaded job, or null when it shows none. */
function loadedProgram(/** @type {string} */ printed) {
  const lines = String(printed).split("\n");
  const program = lines.find((line) => line.startsWith("\tprogram = "));
  const start = lines.indexOf("\targuments = {");
  const end = start < 0 ? -1 : lines.indexOf("\t}", start + 1);
  if (program === undefined || end < 0) return null;
  const args = lines.slice(start + 1, end);
  if (!args.every((line) => line.startsWith("\t\t"))) return null;
  return { program: program.slice("\tprogram = ".length), args: args.map((line) => line.slice(2)) };
}

/** The environment variables that launchctl print shows for the loaded job, or null when it shows none. */
function loadedEnvironment(/** @type {string} */ printed) {
  const lines = String(printed).split("\n");
  const start = lines.indexOf("\tenvironment = {");
  const end = start < 0 ? -1 : lines.indexOf("\t}", start + 1);
  if (start < 0 || end < 0) return null;
  /** @type {Record<string, string>} */
  const env = {};
  for (const line of lines.slice(start + 1, end)) {
    if (!line.startsWith("\t\t")) return null;
    const sep = line.indexOf(" => ", 2);
    if (sep < 0) return null;
    env[line.slice(2, sep)] = line.slice(sep + 4);
  }
  return env;
}

/** @typedef {{program: string, args: string[]}} ServiceProgram */
/** @param {ServiceProgram | null} one @param {ServiceProgram | null} two */
function sameProgram(one, two) {
  return !!one && !!two && one.program === two.program && JSON.stringify(one.args) === JSON.stringify(two.args);
}

/** What is left after a failure from the first change on, said in the message: the old service still loaded, or no
 * service and no plist, so Pi starts the endpoint on demand. Never a plist that is not loaded. */
function afterFailure(/** @type {string} */ message) {
  const still = printService();
  if (still.unclear)
    return `${message} Setup could not check the service with launchctl afterwards (${still.unclear}). Run script/setup --check.`;
  if (still.loaded) return `${message} The service stays loaded.`;
  rmSync(SERVICE_PLIST, { force: true });
  return `${message} No service is loaded and no plist is installed, so Pi starts the endpoint on demand.`;
}

/** After a bootout that returned 0, wait until launchd reports the job gone and the old job's endpoint no longer answers
 * on its port: launchctl bootout can return before either. Loading the new job meanwhile fails or finds the old
 * endpoint on the port, and a removal that went on would find it still shutting down and keep the state folder. The
 * wait lasts up to serviceExitTimeoutSeconds, as launchd's own wait for the job to exit does.
 * @param {import('../extensions/endpoint.ts').ServiceAddress} old */
async function waitUnloaded(old) {
  const seconds = drainSeconds();
  const deadline = Date.now() + seconds * 1000;
  for (;;) {
    const printed = printService();
    if (printed.unclear)
      throw new Error(`Could not check the background service with launchctl after unloading it (${printed.unclear}).`);
    if (!printed.loaded) {
      const found = await shared.probe(serviceOrigin(old));
      // The old job's endpoint, a service endpoint of the old address, still answering, or silent as it exits, is waited
      // for. An on-demand endpoint a Pi window started meanwhile, or anything else on the port, is the next step's to
      // judge.
      const oldJob = found.kind === "ours" && found.status.service === true && serves(found.status, old);
      if (found.kind !== "silent" && !oldJob) return;
    }
    if (Date.now() >= deadline)
      throw new Error(
        `The old service had not stopped after serviceExitTimeoutSeconds (${seconds} second${seconds === 1 ? "" : "s"}).`,
      );
    await shared.sleep(200);
  }
}

/** Install the background service, with `installJob`, or remove it. Under one lock from before it reads anything to
 * its last step, it checks everything that can refuse before it changes anything. Then it waits for open turns,
 * unloads the old job, waits for an on-demand endpoint to give up the port, writes the plist and loads it, in that
 * order. A failure from the first change on leaves the old service loaded, or no service and no plist. With `quiet`,
 * for uninstall, another checkout's service is left as it is. `contents` is the plist to install, when it is not the
 * one setup would write now.
 * @param {boolean} installJob @param {boolean} [quiet] @param {string} [contents] */
async function serviceCommand(installJob, quiet = false, contents = undefined) {
  try {
    if (platform() !== "darwin") throw new Error("The background service requires macOS.");
    if (process.env.PI_DELEGATED_RUN === "1") throw new Error("A delegated run cannot change the background service.");
    const port = endpointPort();
    if (installJob && (!Number.isInteger(port) || port < 1 || port > 65535))
      throw new Error(`Set ${ENV}_PORT to a port between 1 and 65535.`);
    let lock;
    try {
      lock = takeServiceLock();
    } catch (error) {
      throw new Error(`Setup could not take the service's lock (${errorCode(error)}). Nothing changed.`);
    }
    if (lock.holder) throw new Error(`${lockRefused(lock.holder)} Nothing changed; retry once it ends.`);
    try {
      return await changeService(installJob, quiet, port, contents);
    } finally {
      releaseLocks(lock.taken);
    }
  } catch (error) {
    say(`Background service: ${/** @type {Error} */ (error).message}`);
    return false;
  }
}

/** serviceCommand's work, under its lock.
 * @param {boolean} installJob @param {boolean} quiet @param {number} port @param {string} [contents] */
async function changeService(installJob, quiet, port, contents) {
  // 1. Read what is installed and loaded, and refuse before changing anything.
  const installed = existsSync(SERVICE_PLIST);
  const old = shared.readService();
  const unchanged = () => (old ? shared.readService()?.snapshot === old.snapshot : !existsSync(SERVICE_PLIST));
  const printed = printService();
  if (printed.unclear)
    throw new Error(`Could not check the background service with launchctl (${printed.unclear}). Nothing changed.`);
  const loaded = printed.loaded === true;
  if ((loaded || installed) && !old)
    throw new Error("Cannot read the installed background service. It stays as it is.");
  if (old && !samePath(old.root, repo)) {
    if (!quiet)
      throw new Error("The service belongs to another checkout. Run script/setup --revert-service there first.");
    say("Background service: it belongs to another checkout, so uninstall leaves it.");
    return true;
  }
  if (!unchanged()) throw new Error(MESSAGES.setupServicePlistChanged);
  if (loaded && !sameProgram(old, loadedProgram(printed.stdout)))
    throw new Error(
      `The loaded service runs other arguments than its plist, which changed after it was loaded, so setup cannot tell which endpoint to drain. Nothing changed. Put back the plist it was loaded from, or unload it with launchctl bootout ${target()}, then retry.`,
    );
  const desired = installJob ? (contents ?? serviceContents()) : null;
  const same = installed && desired !== null && desired === readFileSync(SERVICE_PLIST, "utf8");
  const loadedEnv = loaded ? loadedEnvironment(printed.stdout) : null;
  const desiredXdg = isAbsolute(process.env.XDG_STATE_HOME || "") ? process.env.XDG_STATE_HOME : undefined;
  const sameLoadedXdg = loadedEnv === null || loadedEnv.XDG_STATE_HOME === desiredXdg;
  if (loaded && same && sameLoadedXdg && desired !== null) return reportServiceRegistration(desired);
  if (!installJob && !loaded && !installed) {
    if (!quiet) say("Background service: removed.");
    return true;
  }
  if (!installJob && loaded) drainSeconds();
  const address = { root: realPath(repo), state: realPath(stateDir()), port };
  let endpointLock = null;
  if (installJob) {
    // Only this package's endpoint for this checkout and state folder, or the old service's, may hold the port.
    const found = await shared.probe(serviceOrigin(address));
    const oldHolds = !!old && loaded && old.port === port && found.kind === "ours" && serves(found.status, old);
    if (
      found.kind === "foreign" ||
      found.kind === "silent" ||
      (found.kind === "ours" && !serves(found.status, address) && !oldHolds)
    )
      throw new Error(`Cannot confirm the endpoint on port ${port}. Nothing changed.`);
    // The first step that writes: notOwner creates the state folder when it is missing. A refusal above, or a lock that
    // another setup or an uninstall holds, leaves the disk as it was.
    if (shared.notOwner())
      throw new Error("The state folder is not writable. Nothing changed; check its permissions and retry.");
    // No Pi starts an endpoint from here until the service is loaded.
    const path = join(stateDir(), "endpoint.lock");
    if (!shared.takeLock(path)) throw new Error("The endpoint is starting. Nothing changed; retry once it answers.");
    endpointLock = path;
  }
  // 2. Change, in this order. A failure from here on leaves the old service loaded, or no service and no plist.
  try {
    if (!unchanged()) throw new Error(MESSAGES.setupServicePlistChanged);
    if (loaded && old) {
      const supervisor = Number(/^\tpid = ([1-9]\d*)$/m.exec(printed.stdout)?.[1]);
      await drainService(old, { supervisor });
      if (!unchanged()) throw new Error(MESSAGES.setupServicePlistChanged);
      if (launchctl(["bootout", target()]).status !== 0) throw new Error("Could not unload the background service.");
      await waitUnloaded(old);
    }
    if (installJob && desired !== null) {
      await drainService(address, { waitForExit: true });
      if (!unchanged()) throw new Error(MESSAGES.setupServicePlistChanged);
      if (!same) writeTextAtomic(SERVICE_PLIST, desired);
      if (launchctl(["bootstrap", gui(), SERVICE_PLIST]).status !== 0)
        throw new Error("Could not load the background service. Check the macOS login session and retry.");
    } else {
      if (!unchanged()) throw new Error(MESSAGES.setupServicePlistChanged);
      rmSync(SERVICE_PLIST, { force: true });
    }
  } catch (error) {
    const message = /** @type {Error} */ (error).message;
    if (message === MESSAGES.setupServicePlistChanged) throw error;
    throw new Error(afterFailure(message));
  } finally {
    if (endpointLock) shared.dropLock(endpointLock);
  }
  if (desired !== null) return reportServiceRegistration(desired);
  say("Background service: removed.");
  return true;
}

/** @param {string} desired The exact plist setup was asked to install. */
async function reportServiceRegistration(desired) {
  const observed = await observeService();
  // Registration has two parts. A matching job in launchd does not establish what's still on disk.
  let matches = false;
  try {
    matches = readFileSync(SERVICE_PLIST, "utf8") === desired;
  } catch {
    // No readable plist to confirm.
  }
  if (!matches) {
    say(`Background service: ${MESSAGES.setupServicePlist}`);
    return false;
  }
  if (observed.registered && observed.result !== "current") say(MESSAGES.setupServiceRegistered);
  say(serviceLine(observed, true));
  return observed.registered;
}

/** Put back only what setup changed in the CLI's own settings file. */
function restore() {
  const failures = restoreOtherSetting();
  for (const failure of failures) say(`not done: ${failure}`);
  return failures.length === 0;
}

const restoring = OTHER !== null && `--${mode}` === OTHER.restoreFlag;
const done = restoring
  ? restore()
  : mode === "check"
    ? await check()
    : mode === "uninstall"
      ? await uninstall()
      : mode === "start-endpoint"
        ? await startEndpointCommand()
        : mode === "revert-service"
          ? await serviceCommand(false)
          : mode === "service"
            ? await serviceCommand(true)
            : await install();
process.exit(done ? 0 : 1);
