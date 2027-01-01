// The bridge's Pi extension. It registers one provider whose requests go to the package's local endpoint, which
// drives the CLI. This file is part of the shared core: it is the same in every bridge package, and every value
// that belongs to one package comes from bridge.json.
//
//   1. Models. The provider offers the models the CLI offers. At session start, in the background, and every
//      DISCOVERY_MS, the extension asks the CLI (`endpoint.py models --refresh`, no model request) and registers
//      the provider again when the list has changed. Pi's own refresh (`refreshModels`) gets the list already offered
//      at once and starts the same background ask; only with no list at all does it wait for the CLI. Until the CLI
//      first answers, and whenever it cannot, the provider offers the list the CLI last reported, read from the file
//      the endpoint saved (no child process: Pi is still starting while extensions load), or no models before the CLI
//      ever answered.
//      Pi's own catalog adds prices and capabilities, and the window and output limit of a model it does not know
//      yet come from that model's family.
//   2. Binding. The provider's own streamSimple receives the physical model, Pi's session id and the abort signal,
//      also when a router such as a virtual model picks this provider, and also for a compaction summary. A request
//      carries `x-pi-conversation` and a rising `x-pi-generation` only when its session id is a Pi session this
//      instance has seen start; any other request (a summary gets a fresh id) carries only `x-pi-extension: 1` and
//      is a one-shot request at the endpoint. Every request names this Pi process (`x-pi-process`), so the
//      endpoint ends its sessions soon after the process has gone.
//   3. Cancel. An abort while the endpoint starts ends the request at once in Pi's aborted form, sends it nowhere,
//      and lets the start finish in the background. An abort posts the conversation and generation to the endpoint,
//      which ends only that conversation's sessions of that age or older. A model change away from this provider, a
//      compaction, a branch change or the end of the Pi session does the same. A heartbeat keeps a bound native alive
//      while Pi runs.
//   4. The endpoint (extensions/endpoint.ts). At session start, whatever model is selected, a Pi that may own the
//      endpoint makes sure, in the background, that its own endpoint runs, and names its process to it as a holder
//      (`POST /_pi/instance/<instance>/v1/hold`): the endpoint keeps running while a holder's process is alive, so a delegated run finds it.
//      A request does the same check: it finds the endpoint by its /status identity, or starts it detached under a
//      lock file. If this checkout has a service, launchd starts it instead. An update drains the old endpoint
//      before its replacement starts. Another service's checkout, another state folder or a foreign program is left
//      alone. A delegated Pi checks package, protocol and instance only, and waits out a drain unless it still has a
//      live session there. A Pi with an unwritable state folder checks the full identity. Neither starts a process,
//      takes a lock, holds the endpoint or writes usage files. Both use saved models and cached usage.
//   5. Usage. The totalTokens on each message stay the last model request's context size, which Pi's compaction reads.
//      The response's total consumed over every model request goes into the message's diagnostics. A request that
//      began in the last message counts there, and this one adds only the rest.
//   6. Subscription usage. The extension publishes `subscription-usage` snapshots for this provider's model in use:
//      the selected model, or, with a router's virtual model selected, the physical model that wrote the latest
//      answer. It shows a short status line until a reader asks for snapshots, and keeps usage files fresh in the
//      sandbox launcher's state folder when that folder exists.
//   7. Compaction guidance. A package whose CLI takes no message while its tool calls are held (bridge.json
//      `contextNotice`) gets a `self-compact-guidance` message marked in the request, so the endpoint can deliver it
//      through the CLI's own hook instead of the history.
//   8. Docs trim. With the `docsTrim` preference on (the default), Pi's generated documentation section of the
//      system prompt is left empty for this provider's models.
//   9. Startup release. With `followNewestRelease` on (the default), a new session whose model belongs to this provider
//      switches to the newest undated release of the same line that this provider currently registers, keeping the
//      thinking level. A session with an interface shows a one-time notice, remembered in the state folder.
import { execFile } from "node:child_process";
import { createHash, randomBytes } from "node:crypto";
import { existsSync, mkdirSync, readdirSync, readFileSync, renameSync, rmSync, statSync, writeFileSync } from "node:fs";
import { readFile } from "node:fs/promises";
import { homedir } from "node:os";
import { dirname, isAbsolute, join, resolve } from "node:path";
import { getSupportedThinkingLevels } from "@earendil-works/pi-ai";
import {
  type AssistantMessageEventStream,
  anthropicMessagesApi,
  calculateCost,
  createAssistantMessageEventStream,
} from "@earendil-works/pi-ai/compat";
import { getBuiltinModels } from "@earendil-works/pi-ai/providers/all";
import { type ExtensionAPI, getAgentDir } from "@earendil-works/pi-coding-agent";
import {
  CONFIG,
  DELEGATED_VARIABLE,
  dropLock,
  ENDPOINT,
  ENV,
  endpointEnvironment,
  ensureEndpoint,
  env,
  formatMessage,
  holdEndpointFor,
  instancePath,
  notOwner,
  ORIGIN,
  PACKAGE,
  PROVIDER,
  post,
  python,
  STATE_DIR,
  signInOnlyOnDesktop,
  takeLock,
  unidentifiedEndpointNote,
} from "./endpoint.ts";
import {
  DEFAULT_LOGIN_EXPIRY_WARN_DAYS,
  hasFigure,
  modelSpecs,
  usageFields,
  validAccount,
  validSignInExpiresAt,
  wholeSetting,
} from "./usage-fields.ts";

export {
  codeDigest,
  dropLock,
  endpointIdentity,
  ensureEndpoint,
  identityMismatch,
  python,
  START_COMMAND,
  shellQuote,
  stateFolder,
  takeLock,
} from "./endpoint.ts";

type Json = Record<string, any>;

const WIRE = ENV.toLowerCase();

const HEARTBEAT_MS = 15 * 60 * 1000;
const REFRESH_TIMEOUT_MS = 120_000;
/** A model-list answer, or a failure to get one, younger than this is reused when Pi asks for a refresh. */
const REFRESH_REUSE_MS = 30_000;
// How often the extension asks the CLI for its models while Pi runs, besides once at session start. The provider then
// offers exactly what the CLI reports, so a new model appears without a manual refresh.
const DISCOVERY_MS = Number(env("DISCOVERY_SECONDS") ?? 1800) * 1000;
const USAGE_TIMEOUT_MS = 90_000;
// A usage reading stays current this long; the extension reads again at most this often, shared across Pi
// processes through the cached file. Three minutes keeps every reading well inside a status-line reader's
// five-minute stale limit, at a third of the readings a one-minute window costs during steady work.
const USAGE_FRESH_MS = 3 * 60_000;
// A status-line reader may count a reading older than five minutes as stale, so a selected model's figures are
// read again before that.
const USAGE_REFRESH_MS = 4 * 60 * 1000;
// Usage readers count a reading older than this as stale.
const USAGE_STALE_MS = 6 * 60 * 60 * 1000;
const MARKER = { "x-pi-extension": "1" };
const GUIDANCE = "self-compact-guidance";

/** This Pi process as `<pid>:<start>`, start in whole seconds since the epoch. */
export const PROCESS = `${process.pid}:${Math.round(Date.now() / 1000 - process.uptime())}`;

/** Write a file whole: a reader sees the old contents or the new, never part. */
function writeAtomic(path: string, text: string, createParents = true): void {
  if (createParents) mkdirSync(dirname(path), { recursive: true, mode: 0o700 });
  const temporary = `${path}.${process.pid}.${randomBytes(4).toString("hex")}.tmp`;
  writeFileSync(temporary, text, { mode: 0o600, flag: "wx" });
  try {
    renameSync(temporary, path);
  } finally {
    rmSync(temporary, { force: true });
  }
}

/** A readable error line from the text Pi's Anthropic client makes of an endpoint error: the endpoint's own message,
 * not the JSON around it, with the HTTP status when there was one (Pi reads a 503 as worth retrying). */
function readableError(text: string): string {
  const match = /^(\d{3})?\s*(\{[\s\S]*\})\s*$/.exec(text);
  if (!match) return text;
  try {
    const message = JSON.parse(match[2])?.error?.message;
    if (typeof message !== "string" || !message) return text;
    return match[1] ? `${message} (HTTP ${match[1]})` : message;
  } catch {
    return text;
  }
}

// ── Models ───────────────────────────────────────────────────────────────────────────────────────────────────

/** The newest entry of a model's line in Pi's catalog, for a model the catalog does not know yet: the catalog entry
 * of the same line (the same words in the same order, only the version numbers differing) with the highest version
 * not above the model's, an undated id before a dated snapshot of the same version (`claude-fable-5-3` takes
 * `claude-fable-5-2`, `muse-wonder-1.1` takes `muse-wonder-1.0`, `gemini-5-neon` takes `gemini-4-neon`). Undefined
 * when the id has no version or the line has no entry. */
function familyEntry(known: Json[], id: string): Json | undefined {
  const target = parseModelLine(id);
  if (!target) return undefined;
  let best: { model: Json; parsed: ParsedRelease } | undefined;
  for (const model of known) {
    const parsed = typeof model?.id === "string" ? parseModelLine(model.id) : null;
    if (!parsed || parsed.line !== target.line || compareVersionSlots(parsed.versions, target.versions) > 0) continue;
    const order = best ? compareVersionSlots(parsed.versions, best.parsed.versions) : 1;
    if (order > 0 || (order === 0 && best?.parsed.dated && !parsed.dated)) best = { model, parsed };
  }
  return best?.model;
}

/** The catalog model id that `priceOverrides` maps `id` to, or undefined. Exact keys win over patterns. A pattern
 * key and value accept one `*` that stands for the same non-empty text on both sides (for example,
 * `"prefix-full-*": "prefix-*"`). */
function priceOverrideTarget(overrides: Record<string, string>, id: string): string | undefined {
  if (!id.includes("*") && Object.hasOwn(overrides, id)) {
    const exact = overrides[id];
    return typeof exact === "string" ? exact : undefined;
  }
  let best: { literal: number; target: string } | undefined;
  for (const [pattern, value] of Object.entries(overrides)) {
    if (typeof value !== "string") continue;
    const keyParts = pattern.split("*");
    if (keyParts.length !== 2) continue;
    const valueParts = value.split("*");
    if (valueParts.length > 2) continue;
    const [prefix, suffix] = keyParts;
    if (!id.startsWith(prefix) || !id.endsWith(suffix) || id.length <= prefix.length + suffix.length) continue;
    const captured = id.slice(prefix.length, id.length - suffix.length);
    const literal = prefix.length + suffix.length;
    if (!best || literal > best.literal) {
      best = {
        literal,
        target: valueParts.length === 2 ? `${valueParts[0]}${captured}${valueParts[1]}` : value,
      };
    }
  }
  return best?.target;
}

const DATE_SNAPSHOT = /(?:-\d{8}|-\d{4}-\d{2}-\d{2})$/;
const VERSION_TOKEN = /^\d+(?:\.\d+)*$/;
const EXPLICIT_MODEL_FLAGS = new Set(["--model", "--models", "--provider"]);
const STARTUP_SWITCHES_FILE = "startup-switches.json";

type ParsedRelease = {
  line: string;
  versions: number[][];
  dated: boolean;
};

/** Parse a model id into its line (words in order with `#` for each version slot), its numeric version slots, and
 * whether it carries a trailing release-date snapshot suffix. Returns null for aliases and ids with no version. */
function parseModelLine(id: string): ParsedRelease | null {
  const dated = DATE_SNAPSHOT.test(id);
  const base = dated ? id.replace(DATE_SNAPSHOT, "") : id;
  const tokens = base.split("-");
  if (!tokens.length || tokens.some((token) => !token)) return null;
  const lineTokens: string[] = [];
  const versions: number[][] = [];
  for (const token of tokens) {
    if (VERSION_TOKEN.test(token)) {
      const parts = token.split(".").map(Number);
      if (lineTokens.at(-1) === "#") versions[versions.length - 1].push(...parts);
      else {
        lineTokens.push("#");
        versions.push(parts);
      }
    } else {
      lineTokens.push(token);
    }
  }
  if (!versions.length) return null;
  return { line: lineTokens.join("-"), versions, dated };
}

function compareVersionArrays(a: number[], b: number[]): number {
  const length = Math.max(a.length, b.length);
  for (let i = 0; i < length; i++) {
    const diff = (a[i] ?? 0) - (b[i] ?? 0);
    if (diff !== 0) return diff;
  }
  return 0;
}

function compareVersionSlots(a: number[][], b: number[][]): number {
  const length = Math.max(a.length, b.length);
  for (let i = 0; i < length; i++) {
    const diff = compareVersionArrays(a[i] ?? [], b[i] ?? []);
    if (diff !== 0) return diff;
  }
  return 0;
}

/** The newest undated release in `candidates` that shares `currentId`'s line and has a strictly higher numeric
 * version, or undefined. Dated snapshots and aliases never replace a versioned id. */
function newestInLine(currentId: string, candidates: Json[]): Json | undefined {
  const current = parseModelLine(currentId);
  if (!current) return undefined;
  let best: { model: Json; versions: number[][] } | undefined;
  for (const candidate of candidates) {
    if (typeof candidate?.id !== "string" || candidate.id === currentId) continue;
    const parsed = parseModelLine(candidate.id);
    if (!parsed || parsed.dated || parsed.line !== current.line) continue;
    if (compareVersionSlots(parsed.versions, current.versions) <= 0) continue;
    if (!best || compareVersionSlots(parsed.versions, best.versions) > 0) {
      best = { model: candidate, versions: parsed.versions };
    }
  }
  return best?.model;
}

/** Whether Pi's command line named an explicit model or provider (`--model`, `--models`, or `--provider`, before
 * `--`). */
function hasExplicitModelFlag(argv: readonly string[] = process.argv.slice(2)): boolean {
  for (const arg of argv) {
    if (arg === "--") return false;
    const eq = arg.indexOf("=");
    const flag = eq === -1 ? arg : arg.slice(0, eq);
    if (EXPLICIT_MODEL_FLAGS.has(flag)) return true;
  }
  return false;
}

/** Entry types a session holds once it has a conversation; a new session holds none of them. */
const CONVERSATION_ENTRIES = new Set(["message", "compaction", "branch_summary", "custom_message"]);

/** Whether the session already has a conversation or was forked from another session. */
function hasConversation(manager: any): boolean {
  try {
    if (manager?.getHeader?.()?.parentSession) return true;
    const entries = manager?.getEntries?.();
    return Array.isArray(entries) && entries.some((entry: any) => CONVERSATION_ENTRIES.has(entry?.type));
  } catch {
    return true;
  }
}

function modelLabel(model: Json): string {
  return typeof model?.name === "string" && model.name.trim() ? model.name.trim() : String(model?.id ?? "");
}

function readShownSwitches(): Set<string> {
  try {
    const data = JSON.parse(readFileSync(join(STATE_DIR, STARTUP_SWITCHES_FILE), "utf8"));
    return Array.isArray(data?.shown) ? new Set(data.shown.filter((x: unknown) => typeof x === "string")) : new Set();
  } catch {
    return new Set();
  }
}

/** The endpoint's model entries (`endpoint.py models`), with Pi's prices and capabilities where Pi's own catalog
 * knows the model. `priceOverrides` prices a model at the catalog price of the model it names; a key and value may
 * contain one `*` standing for the same text on both sides, with exact keys winning over patterns. A model neither the
 * catalog nor a `priceOverrides` target knows takes its price from the newest catalog entry of its line, at or below
 * its version; with `catalogLimits`, its context window and output limit come from that same entry. */
/** The model families this package serves (bridge.json `modelFamilies`, by the id's first word), or every family. */
const FAMILIES: string[] | null = Array.isArray(CONFIG.modelFamilies) ? CONFIG.modelFamilies.map(String) : null;
const served = (entry: Json): boolean =>
  !FAMILIES || (typeof entry?.id === "string" && FAMILIES.includes(entry.id.split("-")[0]));

export function piModels(entries: Json[]): Json[] {
  const known: Json[] = [];
  for (const provider of (CONFIG.priceCatalogs as string[]) ?? []) {
    try {
      known.push(...(getBuiltinModels(provider as any) as Json[]));
    } catch {
      // A catalog this Pi does not have prices nothing.
    }
  }
  const overrides = (CONFIG.priceOverrides as Record<string, string>) ?? {};
  return entries.filter(served).map((entry) => {
    const own = known.find((model) => model.id === entry.id);
    const family = own ? undefined : familyEntry(known, String(entry.id));
    const target = priceOverrideTarget(overrides, String(entry.id));
    const priced =
      (target ? known.find((model) => model.id === target) : undefined) ??
      own ??
      (target ? familyEntry(known, target) : undefined) ??
      family;
    const limits = CONFIG.catalogLimits && (own ?? family);
    return {
      id: entry.id,
      name: entry.name,
      reasoning: entry.reasoning ?? true,
      thinkingLevelMap: entry.thinkingLevelMap,
      input: entry.input ?? ["text", "image"],
      cost: priced?.cost ?? { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
      contextWindow: limits ? limits.contextWindow : entry.contextWindow,
      maxTokens: limits ? limits.maxTokens : entry.maxTokens,
      // Pi sends output_config.effort only for adaptive-thinking models. Some models stream thinking with
      // no signature, and Pi would replay it as assistant text, which the endpoint's session rule rejects.
      compat: { forceAdaptiveThinking: true, allowEmptySignature: true },
    };
  });
}

/** The endpoint's models record: `source` is `cli` when the CLI answered now, `saved` or `seed` otherwise. */
function modelsRecord(output: string): Json | null {
  for (const line of output.split("\n")) {
    try {
      const record = JSON.parse(line);
      if (record?.provider === PROVIDER && Array.isArray(record.models)) return record;
    } catch {
      // Not the record.
    }
  }
  return null;
}

/** The folder of the endpoint's saved model lists: `<ENV>_CATALOG_DIR`, else `catalog` in the state folder. Resolved
 * here and handed to the endpoint (endpointEnvironment), so both use the same folder. */
const CATALOG_DIR = resolve(env("CATALOG_DIR") ?? join(STATE_DIR, "catalog"));

/** The model list the CLI last reported, as the endpoint saved it, read straight from its file: Pi is still starting
 * while extensions load, so this runs no child process. A missing, unreadable or invalid file gives no models, as the
 * endpoint's read_catalog rejects it; the background refresh fills the list. Never throws. */
export function readSavedModels(folder: string = CATALOG_DIR): Json[] {
  try {
    const data = JSON.parse(readFileSync(join(folder, `${PROVIDER}.json`), "utf8"));
    const valid =
      data !== null &&
      typeof data === "object" &&
      !Array.isArray(data) &&
      data.schema === `${CONFIG.schemaPrefix}.catalog.v1` &&
      data.provider === PROVIDER &&
      Array.isArray(data.models) &&
      data.models.length > 0;
    return valid ? (data.models as Json[]) : [];
  } catch {
    return [];
  }
}

/** Save the specs of the models this Pi registered (`piModels` entries) beside the model list, as
 * `<provider>.specs.json`, for the endpoint's usage readings to publish as `modelSpecs`: each model's id, the thinking
 * levels Pi accepts for it, and its context window and output limit as registered. Only a Pi that may own the endpoint
 * writes it. Never throws; the next registration writes it again. */
export function writeModelSpecs(models: Json[], folder: string = CATALOG_DIR): void {
  if (notOwner()) return;
  const specs = modelSpecs(
    models.map((model) => ({
      id: model?.id,
      efforts: getSupportedThinkingLevels(model as any),
      contextWindow: model?.contextWindow,
      maxTokens: model?.maxTokens,
    })),
  );
  if (!specs) return;
  const record = {
    schema: `${CONFIG.schemaPrefix}.model-specs.v1`,
    provider: PROVIDER,
    observedAt: Date.now(),
    models: specs,
  };
  try {
    writeAtomic(join(folder, `${PROVIDER}.specs.json`), `${JSON.stringify(record, null, 2)}\n`);
  } catch {
    // The next registration writes it again.
  }
}

/** The saved models as Pi registers them. */
function savedModels(): Json[] {
  try {
    return piModels(readSavedModels());
  } catch {
    return [];
  }
}

/** `promise`'s value, or null as soon as `signal` aborts. Removes its abort listener when settled. */
function untilAborted<T>(promise: Promise<T>, signal?: AbortSignal): Promise<T | null> {
  if (!signal) return promise;
  if (signal.aborted) return Promise.resolve(null);
  let onAbort: (() => void) | undefined;
  const aborted = new Promise<null>((resolve) => {
    onAbort = () => resolve(null);
    signal.addEventListener("abort", onAbort, { once: true });
  });
  return Promise.race([promise, aborted]).finally(() => {
    if (onAbort) signal.removeEventListener("abort", onAbort);
  });
}

/** Forward aborts from `outer` to a per-request controller and callback; returns an idempotent detach function. */
function forwardAbort(outer: AbortSignal | undefined, controller: AbortController, onAbort: () => void): () => void {
  if (!outer) return () => {};
  if (outer.aborted) {
    controller.abort(outer.reason);
    return () => {};
  }
  let listener: (() => void) | undefined = () => {
    listener = undefined;
    onAbort();
    controller.abort(outer.reason);
  };
  outer.addEventListener("abort", listener, { once: true });
  return () => {
    if (listener) {
      outer.removeEventListener("abort", listener);
      listener = undefined;
    }
  };
}

/** Wrap a stream's iterator so leaving the loop early detaches the caller's signal and aborts the inner request. A
 * reader can also close it while its own read still waits. The request ends first then, because the inner iterator
 * closes only after that read has settled. */
function wrapStreamIterator(stream: AssistantMessageEventStream, onLeave: () => void): void {
  const raw = stream[Symbol.asyncIterator].bind(stream);
  stream[Symbol.asyncIterator] = () => {
    const inner = raw();
    let left = false;
    const leave = () => {
      if (!left) onLeave();
      left = true;
    };
    const over = { done: true as const, value: undefined };
    return {
      async next() {
        if (left) return over;
        try {
          const step = await inner.next();
          if (!left && !step.done) return step;
        } catch (error) {
          leave();
          throw error;
        }
        leave();
        return over;
      },
      async return() {
        leave();
        await inner.return?.();
        return over;
      },
    };
  };
}

/** Run an endpoint command and return its standard output. */
function endpointCommand(args: string[], timeout: number, signal?: AbortSignal): Promise<string> {
  return new Promise((resolve) => {
    execFile(
      python(),
      [ENDPOINT, ...args],
      { encoding: "utf8", timeout, signal, env: endpointEnvironment() },
      (_error, stdout) => resolve(String(stdout ?? "")),
    );
  });
}

// ── Subscription usage ───────────────────────────────────────────────────────────────────────────────────────

const USAGE_FILE = join(STATE_DIR, "usage.json");
const USAGE_LOCK = join(STATE_DIR, "usage.lock");

function readCachedUsage(): Json | null {
  try {
    const record = JSON.parse(readFileSync(USAGE_FILE, "utf8"));
    return record?.provider === PROVIDER ? record : null;
  } catch {
    return null;
  }
}

/** Clocks may disagree by this much and a cached reading still counts as fresh. */
const CLOCK_SKEW_MS = 5_000;

/** Whether another process checked recently enough to skip a probe. A cache that does not say when is stale.
 * The figures themselves still age from observedAt, even when a probe confirms the plan. */
export function usageFresh(cached: Json | null): boolean {
  const age = Date.now() - Number(cached?.checkedAt);
  return Number.isFinite(age) && age > -CLOCK_SKEW_MS && age < USAGE_FRESH_MS;
}

/** The subscription's usage: the cached reading when it is fresh, else a new one (`endpoint.py usage`). One Pi
 * process reads at a time; the others use its result. A Pi that may not own the endpoint (`notOwner`) uses the cached
 * reading however old: a new one takes a lock in the state folder and runs the CLI, which signs in. So does a Pi that
 * cannot open the login Keychain (`keepsSaved`), when there is a cached reading and `force` is off: the background
 * service in the desktop session keeps it current. */
export async function readUsage(force = false): Promise<Json | null> {
  let cached = readCachedUsage();
  if (!force && cached && usageFresh(cached)) return cached;
  if (notOwner()) return cached;
  if (!force && cached) {
    const saved = await keepsSaved();
    // Another process can have saved a newer reading while the Keychain was asked about.
    cached = readCachedUsage() ?? cached;
    if (saved || usageFresh(cached)) return cached;
  }
  mkdirSync(STATE_DIR, { recursive: true, mode: 0o700 });
  if (!takeLock(USAGE_LOCK)) return cached;
  try {
    const out = await endpointCommand(["usage"], USAGE_TIMEOUT_MS);
    const record = out
      .split("\n")
      .map((line) => {
        try {
          return JSON.parse(line);
        } catch {
          return null;
        }
      })
      .find((value) => value?.provider === PROVIDER);
    if (!record) return cached;
    // A failed reading keeps the last good figures, even after they become stale.
    if (record.status !== "available" && cached?.status === "available") return cached;
    writeAtomic(USAGE_FILE, JSON.stringify({ ...record, checkedAt: Date.now() }));
    return record;
  } finally {
    dropLock(USAGE_LOCK);
  }
}

/** A pool's `windows` for usage files: each window the pool reports with a figure, as `{minutes, usedPercent, resetAt}`.
 * Null when the pool gives no list, so the file carries none. */
function poolWindows(value: unknown): Json[] | null {
  if (!Array.isArray(value)) return null;
  return value
    .filter(
      (w) => w && typeof w === "object" && Number.isSafeInteger(w.minutes) && w.minutes > 0 && hasFigure(w.usedPercent),
    )
    .map((w) => ({
      minutes: w.minutes,
      usedPercent: w.usedPercent,
      resetAt: typeof w.resetAt === "string" ? w.resetAt : null,
    }));
}

/** The rows and quota group that apply to one model. A row's `models` names the models it applies to; null means
 * every model. A model in a group's list gets that group's rows only; a model in no group's list gets every row that
 * applies to it, provider-wide rows included, with no group selected. */
export function rowsFor(usage: Json | null, modelId: string): { rows: Json[]; group: string | undefined } {
  // A reading of another shape (a damaged or foreign cache file) applies no row rather than throwing.
  const list = (value: unknown): Json[] =>
    Array.isArray(value) ? value.filter((item) => item && typeof item === "object") : [];
  const names = (value: unknown, id: string): boolean => Array.isArray(value) && value.includes(id);
  // A row is published only with its figure: one without a finite percentage from 0 to 100 (a cached reading of an
  // older or damaged shape) would show a blank or a made-up reading, so it is left out.
  const rows = list(usage?.rows).filter(
    (row) =>
      hasFigure(row.usedPercent) && (row.models === null || row.models === undefined || names(row.models, modelId)),
  );
  const groups = list(usage?.groups);
  const group = groups.find((g) => names(g.models, modelId))?.group;
  const published = rows.map(({ models: _models, ...row }) => row);
  return { rows: group ? published.filter((row) => row.group === group) : published, group };
}

/** The one opaque subscription account a reading names for `modelId`: the reading's own `account` and that of each
 * pool covering `modelId`. Undefined when none is named, when any named value or pool list is malformed, or when
 * two sources disagree. */
function snapshotAccount(usage: Json, modelId: string): string | undefined {
  const named = new Set<string>();
  if (usage.account !== undefined && usage.account !== null) {
    if (!validAccount(usage.account)) return undefined;
    named.add(usage.account);
  }
  if (usage.pools !== undefined && usage.pools !== null) {
    if (!Array.isArray(usage.pools)) return undefined;
    for (const pool of usage.pools) {
      if (!pool || typeof pool !== "object" || Array.isArray(pool)) return undefined;
      const id = (pool as Json).pool;
      if (typeof id !== "string" || !id) return undefined;
      const models = (pool as Json).models;
      let covers: boolean;
      if (models === undefined || models === null) {
        covers = true;
      } else if (Array.isArray(models) && models.every((id) => typeof id === "string" && id.length > 0)) {
        covers = models.includes(modelId);
      } else {
        return undefined;
      }
      if (!covers) continue;
      const poolAccount = (pool as Json).account;
      if (poolAccount !== undefined && poolAccount !== null) {
        if (!validAccount(poolAccount)) return undefined;
        named.add(poolAccount);
      }
    }
  }
  return named.size === 1 ? [...named][0] : undefined;
}

/** A `subscription-usage.v1` snapshot for one conversation and model. */
export function snapshot(usage: Json | null, conversation: string, modelId: string, generation: number): Json {
  const base = { schema: "subscription-usage.v1", conversation, provider: PROVIDER, model: modelId, generation };
  if (!usage) return { ...base, status: "loading" };
  const observedAt = Number(usage.observedAt);
  if (usage.status !== "available")
    return { ...base, status: "unavailable", observedAt, reason: String(usage.reason ?? "") };
  const { rows, group } = rowsFor(usage, modelId);
  const account = snapshotAccount(usage, modelId);
  const stale = Date.now() - observedAt > USAGE_STALE_MS;
  return {
    ...base,
    status: stale ? "stale" : "available",
    observedAt,
    ...(account ? { account } : {}),
    ...(usage.plan ? { plan: usage.plan } : {}),
    // What the last report showed of the credits, used (true) or refused (false), when the connector knows; left out
    // when it does not.
    ...(typeof usage.extraUsage === "boolean" ? { extraUsage: usage.extraUsage } : {}),
    ...(validSignInExpiresAt(usage.signInExpiresAt) ? { signInExpiresAt: usage.signInExpiresAt } : {}),
    ...(group ? { selectedQuotaGroup: group } : {}),
    rows,
  };
}

// ── Routed models ────────────────────────────────────────────────────────────────────────────────────────────
// A router registers virtual models with Pi (Pi's API id `pi-virtual`) and sends each request to a physical model.
// Each answer names the physical model that wrote it, so the usage follows that model, whichever router chose it.

const VIRTUAL_API = "pi-virtual";
const text = (value: unknown): string | undefined =>
  typeof value === "string" && value.trim() ? value.trim() : undefined;
const physical = (value: any): { provider: string; id: string } | undefined => {
  const provider = text(value?.provider);
  const id = text(value?.id);
  return provider && id ? { provider, id } : undefined;
};

/** Whether a Pi model is a virtual model, by Pi's API id for virtual catalog entries. */
const isVirtual = (model: any): boolean => model?.api === VIRTUAL_API;

/** The physical model that wrote an assistant message. After a failed routing, the message names none. */
function answerModel(message: any): { provider: string; id: string } | undefined {
  if (message?.role !== "assistant" || message.api === VIRTUAL_API) return undefined;
  return physical({ provider: message.provider, id: message.model });
}

const USAGE_FILE_SCHEMA = "pi-subagent-sandbox.usage.v1";
const SANDBOX_DIR_NAME = "pi-subagent-sandbox";

/** The sandbox launcher's usage folder: `usage.d` inside `$XDG_STATE_HOME/pi-subagent-sandbox` when `XDG_STATE_HOME`
 * is an absolute path, else `~/.local/state/pi-subagent-sandbox`, when that state folder exists; null otherwise. The
 * parent folder is never created; `usage.d` is created when a file is written there. */
export function sandboxUsageDir(): string | null {
  const xdg = process.env.XDG_STATE_HOME ?? "";
  const stateBase = isAbsolute(xdg) ? xdg : join(process.env.HOME || homedir(), ".local", "state");
  const sandbox = join(stateBase, SANDBOX_DIR_NAME);
  try {
    return statSync(sandbox).isDirectory() ? join(sandbox, "usage.d") : null;
  } catch {
    return null;
  }
}

/** The pools this package's usage files describe, as the connector computed them (`pools` in the usage reading):
 * each with its id, label, the models that draw on it (none for the whole provider), the pool of the wider allowance
 * it is part of (`within`, when there is one), its weekly figure and its `windows` (every window it reports with a
 * figure, `{minutes, usedPercent, resetAt}` each). Before the first reading there is one pool for
 * the whole provider, with no figure. */
function usagePools(usage: Json | null): Json[] {
  const pools: Json[] = usage?.status === "available" && Array.isArray(usage.pools) ? usage.pools : [];
  const valid = pools.filter((p) => typeof p?.pool === "string" && p.pool);
  return valid.length ? valid : [{ pool: PROVIDER, label: CONFIG.label ?? PROVIDER, models: null, weekly: null }];
}

/** Write shared subscription usage files (`pi-subagent-sandbox.usage.v1`, one per pool) when the sandbox launcher's
 * state folder exists. A pool without a figure says only that the provider is a subscription, so placement does not
 * treat it as pay-per-use. A Pi that may not own the endpoint (`notOwner`) writes none: its readings are the cached
 * ones a Pi that owns it already wrote. */
export function writeUsageFiles(usage: Json | null): string[] {
  if (notOwner()) return [];
  const dir = sandboxUsageDir();
  if (!dir || !takeLock(USAGE_LOCK)) return [];
  try {
    return writeUsageFilesLocked(dir, usage);
  } catch {
    return [];
  } finally {
    dropLock(USAGE_LOCK);
  }
}

function writeUsageFilesLocked(dir: string, usage: Json | null): string[] {
  // Only a real reading (one with a pool's usage figure) replaces this provider's files. Without one (no cached reading,
  // or a failed one), the whole-provider placeholder is written only when this provider has no file there yet, so
  // the last known figures are never lost to a missing or failed reading.
  const reading =
    usage?.status === "available" &&
    Array.isArray(usage.pools) &&
    usage.pools.some(
      (pool: Json) =>
        typeof pool?.pool === "string" &&
        /^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(pool.pool) &&
        hasFigure(pool.weekly?.usedPercent),
    );
  if (!reading && providerFiles(dir).length) return [];
  try {
    mkdirSync(dir, { mode: 0o700 }); // No recursive mkdir: the parent belongs to the sandbox launcher.
  } catch (error: any) {
    if (error?.code !== "EEXIST") throw error;
  }
  const written: string[] = [];
  for (const pool of usagePools(usage)) {
    // The pool id names the file: only a plain file name, so no reading can write outside the usage folder.
    if (!/^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(pool.pool)) continue;
    const weekly = hasFigure(pool.weekly?.usedPercent) ? pool.weekly : null;
    const windows = poolWindows(pool.windows);
    const specs = modelSpecs(pool.modelSpecs);
    const record: Json = {
      schema: USAGE_FILE_SCHEMA,
      pool: pool.pool,
      label: typeof pool.label === "string" ? pool.label : pool.pool,
      providers: [PROVIDER],
      observedAt: new Date(Number(usage?.observedAt) || Date.now()).toISOString(),
      ...(Array.isArray(pool.models) && pool.models.every((id) => typeof id === "string")
        ? { models: pool.models }
        : {}),
      ...(typeof pool.within === "string" && pool.within && pool.within !== pool.pool ? { within: pool.within } : {}),
      // The percent of the wider allowance (`within`) to leave alone: a reader that honors it sends nothing to this
      // pool's models once that allowance has less left.
      ...(typeof pool.floor === "number" && pool.floor >= 0 && pool.floor <= 100 ? { floor: pool.floor } : {}),
      ...(weekly
        ? {
            weekly: {
              usedPercent: weekly.usedPercent,
              resetAt: typeof weekly.resetAt === "string" ? weekly.resetAt : null,
            },
          }
        : {}),
      // Every window the pool reports with a figure, the weekly one included, shortest first. A reader that knows only
      // `weekly` ignores it; `weekly` keeps its meaning.
      ...(windows ? { windows } : {}),
      // What the last report showed of this pool's credits, used (true) or refused (false), when the connector knows;
      // left out when it does not. An older reader ignores it.
      ...(typeof pool.extraUsage === "boolean" ? { extraUsage: pool.extraUsage } : {}),
      // The specs of the models this pool serves, as the bridge registered them with Pi. An older reader ignores it.
      ...(specs ? { modelSpecs: specs } : {}),
      ...usageFields(pool),
    };
    const path = join(dir, `${pool.pool}.json`);
    writeAtomic(path, `${JSON.stringify(record, null, 2)}\n`, false);
    written.push(path);
  }
  // A pool this provider no longer reports, such as the whole-provider placeholder written before the first
  // reading, would leave a second, figureless pool for the same models.
  if (reading && written.length) removeUsageFiles((path) => !written.includes(path));
  return written;
}

/** The usage files in `dir` that name this provider. */
function providerFiles(dir: string): string[] {
  let entries: string[];
  try {
    entries = readdirSync(dir);
  } catch (error: any) {
    if (error?.code === "ENOENT") return [];
    throw error;
  }
  return entries
    .filter((name) => name.endsWith(".json"))
    .map((name) => join(dir, name))
    .filter((path) => {
      try {
        const record = JSON.parse(readFileSync(path, "utf8"));
        return (
          record?.schema === USAGE_FILE_SCHEMA && Array.isArray(record.providers) && record.providers.includes(PROVIDER)
        );
      } catch {
        return false;
      }
    });
}

/**
 * The company whose subscription the bridge draws on, by its official name (bridge.json `providerName`, the name the
 * bridge registers with Pi): the prefix of every status text about the subscription. Never the provider id, which is
 * an identifier, nor a product or bridge label.
 */
export const COMPANY = String(CONFIG.providerName);

/** The short status line shown until a reader such as pi-midnight asks for snapshots. */
export function statusText(usage: Json | null, modelId: string): string {
  if (!usage) return `${COMPANY}: subscription`;
  if (usage.status !== "available") return `${COMPANY}: subscription, usage unavailable`;
  const left = rowsFor(usage, modelId)
    .rows.filter((row) => row.kind === "allowance")
    .map((row) => {
      // A model's own allowance carries its scope's name, such as "Opus"; a window is named for its length.
      const scope = typeof row.scope === "string" ? row.scope.trim() : "";
      const name = scope || (row.windowMinutes === 300 ? "5 Hour" : "Week");
      return `${name} ${Math.round(100 - Number(row.usedPercent))}%`;
    });
  const warnDays = loginExpiryLeadDays();
  if (warnDays > 0 && validSignInExpiresAt(usage.signInExpiresAt)) {
    const msLeft = Date.parse(usage.signInExpiresAt) - Date.now();
    if (msLeft <= warnDays * 86_400_000) {
      const days = Math.floor(msLeft / 86_400_000);
      left.push(
        msLeft <= 0
          ? formatMessage("statusLoginExpired")
          : days === 0
            ? formatMessage("statusLoginExpiresUnderDay")
            : formatMessage("statusLoginExpiresDays", { days: String(days) }),
      );
    }
  }
  return `${COMPANY}: ${left.length ? left.join(" · ") : "subscription"}`;
}

// ── Compaction guidance ──────────────────────────────────────────────────────────────────────────────────────

const tag = (text: string, nonce: string) =>
  `<pi-self-compact-guidance id="${nonce}">\n${text}\n</pi-self-compact-guidance>`;

/** The one `self-compact-guidance` message in a context, or undefined when there is none or more than one. */
export function guidanceText(messages: Json[]): string | undefined {
  const found = messages.filter((m) => m?.role === "custom" && m?.customType === GUIDANCE);
  if (found.length !== 1 || typeof found[0].content !== "string" || !found[0].content.trim()) return undefined;
  return found[0].content;
}

/** Mark the guidance in a request payload: the one user message whose text is exactly the guidance is tagged, and
 * the payload names it in `<wire>_context_notice`, so the endpoint delivers it through the CLI's hook. Any other
 * payload is returned unchanged. */
export function markGuidance(payload: unknown, text: string | undefined): unknown {
  if (!text || !payload || typeof payload !== "object") return payload;
  const body = payload as Json;
  if (!Array.isArray(body.messages)) return payload;
  const textOf = (message: Json) => {
    const content = message?.content;
    if (typeof content === "string") return content;
    return Array.isArray(content) && content.length === 1 && content[0]?.type === "text" ? content[0].text : undefined;
  };
  const matches = body.messages.flatMap((m: Json, i: number) => (m?.role === "user" && textOf(m) === text ? [i] : []));
  if (matches.length !== 1) return payload;
  const nonce = randomBytes(16).toString("hex");
  const tagged = tag(text, nonce);
  const messages = body.messages.map((m: Json, i: number) => (i === matches[0] ? { ...m, content: tagged } : m));
  return {
    ...body,
    messages,
    [`${WIRE}_context_notice`]: {
      schema: "pi.self-compact-guidance.v1",
      message_index: matches[0],
      nonce,
      text,
      sha256: createHash("sha256").update(tagged).digest("hex"),
    },
  };
}

// ── Settings ─────────────────────────────────────────────────────────────────────────────────────────────────

/** The package's settings file in Pi's agent folder, written by script/setup. */
export function settingsPath(): string {
  return join(getAgentDir(), `${PACKAGE}.json`);
}

/** Days before login expiry to warn, from the settings file, else DEFAULT_LOGIN_EXPIRY_WARN_DAYS. 0 disables it. */
function loginExpiryLeadDays(): number {
  try {
    const settings = JSON.parse(readFileSync(settingsPath(), "utf8"));
    const parsed = wholeSetting(settings?.loginExpiryWarnDays);
    if (parsed !== null) return parsed;
  } catch {
    // No settings file: the default.
  }
  return DEFAULT_LOGIN_EXPIRY_WARN_DAYS;
}

/** Whether a Pi that cannot open the login Keychain asks the CLI for models and usage all the same: the settings file's
 * `askLockedKeychain`, else no. */
async function asksLockedKeychain(): Promise<boolean> {
  try {
    return JSON.parse(await readFile(settingsPath(), "utf8"))?.askLockedKeychain === true;
  } catch {
    return false; // No settings file: the default.
  }
}

/** Whether this Pi keeps the saved model list and usage instead of asking the CLI, which would ask a Keychain that
 * cannot be opened here. */
const keepsSaved = async (): Promise<boolean> => !(await asksLockedKeychain()) && (await signInOnlyOnDesktop());
const TOLD_KEEPS_SAVED = Symbol.for(`${PACKAGE}.told-keeps-saved`);

/** Whether the docs trim is on: `<ENV>_DOCS_TRIM` (1 or 0), else the settings file, else on. */
export function docsTrim(): boolean {
  const forced = env("DOCS_TRIM");
  if (forced === "0" || forced === "1") return forced === "1";
  try {
    const settings = JSON.parse(readFileSync(settingsPath(), "utf8"));
    if (typeof settings?.docsTrim === "boolean") return settings.docsTrim;
  } catch {
    // No settings file: the default.
  }
  return true;
}

/** Whether new sessions switch to the newest release of the saved starting model's line: from the settings file,
 * else on. */
export function followNewestRelease(): boolean {
  try {
    const settings = JSON.parse(readFileSync(settingsPath(), "utf8"));
    if (typeof settings?.followNewestRelease === "boolean") return settings.followNewestRelease;
  } catch {
    // No settings file: the default.
  }
  return true;
}

// ── The extension ────────────────────────────────────────────────────────────────────────────────────────────

/** Take out of `usage` what the last message holds of the same model request, so that Pi's sums count it once.
 * totalTokens stays, because Pi reads the size of the context from it. */
const countOnce = (model: any, usage: any, repeated: any) => {
  const before = {
    input: repeated.input_tokens,
    output: repeated.output_tokens,
    cacheRead: repeated.cache_read_input_tokens,
    cacheWrite: repeated.cache_creation_input_tokens,
    cacheWrite1h: Math.min(usage.cacheWrite1h ?? 0, repeated.cache_creation_input_tokens),
    totalTokens: 0,
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 },
  };
  // Both costs are those of the whole prompt, because its length can decide the price.
  calculateCost(model, before);
  for (const key of ["input", "output", "cacheRead", "cacheWrite", "cacheWrite1h"] as const)
    if (typeof usage[key] === "number") usage[key] = Math.max(0, usage[key] - before[key]);
  for (const key of ["input", "output", "cacheRead", "cacheWrite", "total"] as const)
    usage.cost[key] = Math.max(0, usage.cost[key] - before.cost[key]);
};

export default function (pi: ExtensionAPI): void {
  const sessions = new Set<string>(); // Pi session ids this instance has seen start
  let generation = Date.now();
  let binding: { conversation: string; generation: number; instance: string } | null = null;
  let abortedGeneration: number | null = null;
  let heartbeat: ReturnType<typeof setInterval> | null = null;
  let usageTimer: ReturnType<typeof setInterval> | null = null;
  let snapshotGeneration = 0;
  let readerAsked = false;
  let guidance: string | undefined;
  let current: { ctx: any; conversation: string } | null = null;
  // The endpoint each conversation started on; it is kept while it still holds the conversation's session.
  const conversationEndpoint = new Map<string, { pid: number; instance: string }>();
  /** The conversation's session at its endpoint has ended: canceled (a compaction, a branch or model change, the end
   * of the Pi session), aborted, ended by an error reply, or its endpoint exited or could not be reached. Its next
   * request goes through the identity check again. */
  const sessionEnded = (conversation: string) => {
    conversationEndpoint.delete(conversation);
  };
  // Set at session_shutdown; nothing from this instance touches pi or a ctx afterward.
  let stopped = false;

  const cancel = async (reason: string) => {
    if (!binding) return;
    sessionEnded(binding.conversation);
    const { instance, ...conversation } = binding;
    const path = instancePath(instance, "/v1/conversation/cancel");
    if (path) await post(path, { ...conversation, reason });
  };
  // Pi awaits what an event handler returns. A compaction, a branch change or a model change sends its cancel
  // without waiting for the endpoint's answer, so a slow endpoint never holds Pi's next turn; `post` already ends
  // quietly when the endpoint is down. Only the session's end waits, so its cancel leaves before Pi exits.
  const cancelLater = (reason: string) => {
    void cancel(reason);
  };

  /** The stream's last event for a failed request, or in Pi's aborted form when `aborted`. */
  function errorEvent(model: any, error: unknown, aborted = false): any {
    const reason = aborted ? "aborted" : "error";
    return {
      type: "error",
      reason,
      error: {
        role: "assistant",
        content: [],
        api: model.api,
        provider: model.provider,
        model: model.id,
        usage: {
          input: 0,
          output: 0,
          cacheRead: 0,
          cacheWrite: 0,
          totalTokens: 0,
          cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 },
        },
        stopReason: reason,
        errorMessage: error instanceof Error ? error.message : String(error),
        timestamp: Date.now(),
      },
    };
  }

  function streamSimple(model: any, context: any, options: any): AssistantMessageEventStream {
    const stream = createAssistantMessageEventStream();
    const outerSignal: AbortSignal | undefined = options?.signal;
    const requestController = new AbortController();
    const state: {
      sent: { conversation: string; generation: number; instance: string } | null;
      ended: boolean;
    } = { sent: null, ended: false };
    const sendAbortCancel = () => {
      const active = state.sent;
      if (!active) return;
      state.sent = null;
      abortedGeneration = active.generation;
      sessionEnded(active.conversation);
      const path = instancePath(active.instance, "/v1/conversation/cancel");
      if (path)
        void post(path, {
          conversation: active.conversation,
          generation: active.generation,
          reason: "abort",
        });
    };
    const detachOuter = forwardAbort(outerSignal, requestController, sendAbortCancel);
    wrapStreamIterator(stream, () => {
      detachOuter();
      if (!state.ended) {
        state.sent = null;
        requestController.abort();
      }
    });
    let requestContext: any = context;
    context = undefined;
    (async () => {
      let consumed: Json | null = null;
      let retrying = false;
      /** This request's Pi conversation, when it is bound to one. */
      let bound: string | undefined;
      try {
        const sessionId = options?.sessionId;
        const known = typeof sessionId === "string" && sessions.has(sessionId);
        if (known) bound = sessionId;
        const previous = known ? conversationEndpoint.get(sessionId) : undefined;
        // Escape ends the wait for the endpoint at once. A signal that fired before the call starts nothing; a start
        // in progress goes on in the background, so the next request finds the endpoint up. Nothing is sent for this
        // request.
        const endpoint = requestController.signal.aborted
          ? null
          : await untilAborted(
              ensureEndpoint(() => {}, known && previous ? { ...previous, conversation: sessionId } : undefined),
              requestController.signal,
            );
        if (!endpoint || requestController.signal.aborted) {
          // As after an aborted request, the conversation's next request does not count on its native session.
          if (bound !== undefined) sessionEnded(bound);
          state.ended = true;
          detachOuter();
          stream.push(errorEvent(model, new Error("Request was aborted"), true));
          stream.end();
          return;
        }
        const prefix = instancePath(endpoint.instance, "");
        if (!prefix || typeof endpoint.instance !== "string") throw new Error(unidentifiedEndpointNote());
        const instance = endpoint.instance;
        // Another endpoint than the one remembered: that one has exited, and this request starts afresh on this one.
        if (known && typeof endpoint.pid === "number")
          conversationEndpoint.set(sessionId, { pid: endpoint.pid, instance });
        const headers: Record<string, string> = {
          ...(options?.headers ?? {}),
          ...MARKER,
          "x-pi-process": PROCESS,
        };
        if (process.env[DELEGATED_VARIABLE] === "1") headers["x-pi-delegated"] = "1";
        if (CONFIG.contextNotice) headers["x-pi-context-notice"] = "1";
        const conversation = options?.sessionId;
        if (typeof conversation === "string" && sessions.has(conversation)) {
          generation = Math.max(generation + 1, Date.now());
          binding = { conversation, generation, instance };
          headers["x-pi-conversation"] = conversation;
          headers["x-pi-generation"] = String(generation);
          state.sent = binding;
        }
        const onEvent = options?.onProviderStreamEvent;
        const onPayload = options?.onPayload;
        const notice = CONFIG.contextNotice && sessions.has(conversation) ? guidance : undefined;
        const innerContext = requestContext;
        requestContext = undefined;
        const inner = anthropicMessagesApi().streamSimple(
          { ...model, api: "anthropic-messages", baseUrl: `${ORIGIN}${prefix}` },
          innerContext,
          {
            ...options,
            signal: requestController.signal,
            apiKey: "local",
            headers,
            onPayload: async (payload: unknown, m: any) => {
              const replaced = onPayload ? ((await onPayload(payload, m)) ?? payload) : payload;
              return markGuidance(replaced, notice);
            },
            onProviderStreamEvent: async (event: any, m: any) => {
              const total = event?.[`${WIRE}_consumed`];
              if (total && typeof total === "object") consumed = total;
              const progress = event?.[`${WIRE}_progress`]?.info;
              if (progress && typeof progress.attempt === "number") {
                retrying = true;
                const of = typeof progress.max_retries === "number" ? `/${progress.max_retries}` : "";
                current?.ctx?.ui?.setStatus?.(PACKAGE, `${COMPANY}: retrying ${progress.attempt}${of}`);
              }
              await onEvent?.(event, m);
            },
          },
        );
        for await (const event of inner) {
          // An error reply or an aborted stream ends the native session at the endpoint.
          if (event.type === "error" && bound !== undefined) sessionEnded(bound);
          if (event.type === "error" && typeof event.error?.errorMessage === "string") {
            event.error.errorMessage = readableError(event.error.errorMessage);
            // The CLI does not know the model: read its list again now, so Pi offers what it does know.
            if (event.error.errorMessage.includes("does not offer the model")) void discover();
          }
          if ((event.type === "done" || event.type === "error") && consumed) {
            const message: any = event.type === "done" ? event.message : event.error;
            const { repeated, ...details } = consumed as Json;
            if (repeated && message.usage) countOnce(model, message.usage, repeated);
            message.diagnostics = [
              ...(message.diagnostics ?? []),
              { type: `${PACKAGE}-consumed`, timestamp: Date.now(), details },
            ];
          }
          if (event.type === "done" || event.type === "error") {
            state.ended = true;
            state.sent = null;
            detachOuter();
          }
          stream.push(event);
        }
        state.ended = true;
        detachOuter();
        stream.end();
      } catch (error) {
        // The endpoint could not be reached or started: whatever session it held is gone with it.
        if (bound !== undefined) sessionEnded(bound);
        state.ended = true;
        state.sent = null;
        detachOuter();
        stream.push(errorEvent(model, error, requestController.signal.aborted === true));
        stream.end();
      } finally {
        state.ended = true;
        state.sent = null;
        requestContext = undefined;
        detachOuter();
        if (retrying) restoreStatus();
      }
    })();
    return stream;
  }

  // The models offered: the saved list (the last the CLI reported) until the CLI answers, then exactly the CLI's list.
  // A list the CLI could not give leaves the last one in place.
  let offered: Json[] = savedModels();

  // Asking the CLI for its list runs `endpoint.py models --refresh` as an asynchronous child process. Pi asks every
  // provider to refresh each time any package registers a provider, often many times in a row while it starts, so
  // calls share the one running, and `refreshModels` reuses an answer (or a failure) younger than REFRESH_REUSE_MS.
  // Discovery asks afresh, sharing only a running call. A Pi that may not own the endpoint (`notOwner`) never asks:
  // the command runs the CLI, which signs in and writes the saved list, so that Pi offers the saved list. Neither does
  // a Pi that cannot open the login Keychain (`keepsSaved`), while it has a list to offer.
  let refreshing: Promise<Json | null> | null = null;
  let lastRefresh: { at: number; record: Json | null } | null = null;
  const refreshList = (reuse: boolean): Promise<Json | null> => {
    if (notOwner()) return Promise.resolve(null);
    if (reuse && lastRefresh && Date.now() - lastRefresh.at < REFRESH_REUSE_MS)
      return Promise.resolve(lastRefresh.record);
    const ask = async () => {
      if (offered.length && (await keepsSaved())) return null;
      return modelsRecord(await endpointCommand(["models", "--refresh"], REFRESH_TIMEOUT_MS));
    };
    refreshing ??= ask()
      .catch(() => null)
      .then((record) => {
        lastRefresh = { at: Date.now(), record };
        refreshing = null;
        return record;
      });
    return refreshing;
  };
  /** The CLI's list from a refresh record, as Pi registers it; empty when the CLI did not answer. */
  const cliList = (record: Json | null): Json[] =>
    record?.source === "cli" ? piModels((record.models as Json[]) ?? []) : [];

  // Pi can publish a refresh result without updating getRegisteredProviderConfig(). Keep the registered defaults
  // current on the cold path too, separately from Pi's effective models with user overrides applied.
  const publishModels = (reported: Json[]) => {
    if (!stopped && reported.length && JSON.stringify(reported) !== JSON.stringify(offered)) {
      offered = reported;
      pi.registerProvider(PROVIDER, { ...provider, models: offered } as any);
      writeModelSpecs(offered);
    }
  };

  // Discovery: ask the CLI in the background (never delaying Pi), and register again when its list has changed. With
  // `reuse`, as for Pi's refresh, an answer younger than REFRESH_REUSE_MS stands in for asking again.
  let discovering = false;
  const discover = async (reuse = false) => {
    if (discovering || stopped) return;
    discovering = true;
    try {
      publishModels(cliList(await refreshList(reuse)));
      await tellKeepsSaved(current?.ctx);
    } catch {
      // The next round tries again.
    } finally {
      discovering = false;
    }
  };

  const provider: Json = {
    // The vendor's name, as Pi's own providers show it; the provider id stays this package's own.
    name: COMPANY,
    baseUrl: ORIGIN,
    apiKey: "local",
    api: `${PROVIDER}-api`,
    headers: MARKER,
    streamSimple,
    // Pi waits for this answer before its model list is usable, so the one rule for what it gets lives here:
    // - A saved list (the last the CLI reported), however old, is answered at once, and the CLI is asked in the
    //   background (discover). When the CLI's list differs, the provider is registered again with exactly that
    //   list, so a new model is usable without a restart and with no table to edit.
    // - When the CLI cannot answer, the list already offered stays.
    // - With no list ever saved, there is nothing to offer yet, so Pi waits for the CLI's answer.
    // Never a synchronous child process or file read.
    async refreshModels({ signal }: { signal: AbortSignal }) {
      if (offered.length) {
        void discover(true);
        return offered;
      }
      const record = await untilAborted(refreshList(true), signal);
      if (!signal.aborted) publishModels(cliList(record));
      return offered;
    },
  };
  pi.registerProvider(PROVIDER, { ...provider, models: offered } as any);

  let discoveryTimer: ReturnType<typeof setInterval> | null = null;

  // The model in use, which the usage belongs to: the selected model, or, with a router's virtual model selected, the
  // physical model that wrote the latest answer since that virtual model was selected.
  let answeredBy: { provider: string; id: string } | null = null;
  let inUseKey: string | null = null;
  /** This provider's model now in use, or null when the model in use is another provider's or not known yet. */
  const modelInUse = (ctx: any): { provider: string; id: string } | null => {
    const selected = ctx?.model;
    if (!selected) return null;
    if (!isVirtual(selected)) return selected.provider === PROVIDER ? selected : null;
    return answeredBy?.provider === PROVIDER ? answeredBy : null;
  };
  const keyOf = (model: { provider: string; id: string } | null) => (model ? `${model.provider}/${model.id}` : null);
  /** With a virtual model selected and no answer seen from it yet, the model that wrote the latest answer since the
   * latest model change on the branch, as in a resumed session. */
  const routeFromBranch = (ctx: any) => {
    const selected = ctx?.model;
    if (!isVirtual(selected) || answeredBy) return;
    let entries: Json[] = [];
    try {
      entries = ctx.sessionManager.getBranch?.() ?? ctx.sessionManager.getEntries?.() ?? [];
    } catch {
      return;
    }
    for (let i = entries.length - 1; i >= 0; i--) {
      if (entries[i]?.type === "model_change") return;
      const model = entries[i]?.type === "message" ? answerModel(entries[i].message) : undefined;
      if (model) {
        answeredBy = model;
        return;
      }
    }
  };

  // Usage: publish for this provider's model in use, and keep the sandbox usage files fresh.
  const publish = (usage: Json | null) => {
    // After session_shutdown (a /reload or a session switch) Pi's pi and ctx throw on use. A read that finishes
    // afterward still refreshes the sandbox usage files, which need neither. Optional file output must never
    // interrupt Pi's own snapshot, status line, endpoint hold, or timers.
    try {
      writeUsageFiles(usage);
    } catch {
      // Ignored: sandbox usage files are optional.
    }
    if (stopped) return;
    const ctx = current?.ctx;
    const model = modelInUse(ctx);
    if (!ctx || !current || !model) return;
    snapshotGeneration += 1;
    pi.events.emit("subscription-usage", snapshot(usage, current.conversation, model.id, snapshotGeneration));
    if (!readerAsked) ctx.ui?.setStatus?.(PACKAGE, statusText(usage, model.id));
  };
  /** The status line as it was before a retry notice: the usage line, or nothing once a reader has asked. */
  const restoreStatus = () => {
    const ctx = current?.ctx;
    const model = modelInUse(ctx);
    if (readerAsked || !model) ctx?.ui?.setStatus?.(PACKAGE, undefined);
    else ctx?.ui?.setStatus?.(PACKAGE, statusText(readCachedUsage(), model.id));
  };
  const refreshUsage = async (force = false) => {
    try {
      publish(await readUsage(force));
      await tellKeepsSaved(current?.ctx);
    } catch {
      // The next tick tries again.
    }
  };
  const announce = (ctx: any) => {
    current = { ctx, conversation: ctx.sessionManager.getSessionId() };
    routeFromBranch(ctx);
    inUseKey = keyOf(modelInUse(ctx));
    if (inUseKey || sandboxUsageDir()) {
      publish(readCachedUsage());
      void refreshUsage();
    } else if (!readerAsked) {
      ctx.ui?.setStatus?.(PACKAGE, undefined);
    }
  };
  /** After another model answered: publish for it when it is this provider's, and stop when it is not. */
  const followRoute = () => {
    const ctx = current?.ctx;
    if (stopped || !ctx) return;
    const key = keyOf(modelInUse(ctx));
    if (key === inUseKey) return;
    inUseKey = key;
    if (key) {
      publish(readCachedUsage());
      void refreshUsage();
    } else if (!readerAsked) {
      ctx.ui?.setStatus?.(PACKAGE, undefined);
    }
  };

  const unsubscribeRequest = pi.events.on("subscription-usage-request", () => {
    if (stopped) return;
    readerAsked = true;
    current?.ctx?.ui?.setStatus?.(PACKAGE, undefined);
    publish(readCachedUsage());
  });

  // With this provider's model selected, the endpoint starts while Pi waits for the first prompt, so that prompt
  // does not wait for it. A failed start is ignored here; the request starts it again and reports the failure.
  const warmEndpoint = (model: any) => {
    if (model?.provider === PROVIDER) void ensureEndpoint().catch(() => {});
  };
  // At session start, whatever model is selected, a Pi that may own the endpoint makes sure its own endpoint runs
  // (starting it, or replacing one that is not its own, as a request would) and names its process as a holder, so the
  // endpoint stays up while this Pi is open and a delegated run this Pi starts finds it. A draining endpoint is replaced
  // and the new one held (holdEndpointFor). Nothing waits for it and a failure is ignored, as for warmEndpoint. A
  // delegated run, or a Pi that cannot write the state folder, does none of it: no start, no replacement and no hold.
  const holdEndpoint = () => {
    if (notOwner()) return;
    void holdEndpointFor(PROCESS).catch(() => {});
  };
  const localShownSwitches = new Set<string>();
  const recordSwitchNotice = (fromId: string, toId: string): boolean => {
    const key = `${fromId}->${toId}`;
    if (notOwner()) {
      if (localShownSwitches.has(key) || readShownSwitches().has(key)) return false;
      localShownSwitches.add(key);
      return true;
    }
    const shown = readShownSwitches();
    if (shown.has(key)) return false;
    shown.add(key);
    try {
      writeAtomic(join(STATE_DIR, STARTUP_SWITCHES_FILE), `${JSON.stringify({ shown: [...shown].sort() }, null, 2)}\n`);
    } catch {
      if (localShownSwitches.has(key)) return false;
      localShownSwitches.add(key);
    }
    return true;
  };
  const maybeSwitchToNewest = (event: any, ctx: any): Promise<void> | undefined => {
    if (event?.reason !== "startup" && event?.reason !== "new") return;
    if (process.env[DELEGATED_VARIABLE] === "1") return;
    // A session resumed, continued or forked from the command line also starts with reason "startup": it keeps the
    // model its conversation recorded.
    if (hasConversation(ctx?.sessionManager)) return;
    if (hasExplicitModelFlag()) return;
    if (!followNewestRelease()) return;
    const selected = ctx?.model;
    if (!selected || selected.provider !== PROVIDER || typeof selected.id !== "string") return;
    if (typeof pi.setModel !== "function") return;
    const registered = ctx?.modelRegistry?.getAll?.();
    const candidates = Array.isArray(registered)
      ? registered.filter((m: any) => m?.provider === PROVIDER)
      : offered.map(
          (m) => ctx?.modelRegistry?.find?.(PROVIDER, m.id) ?? { ...m, provider: PROVIDER, api: `${PROVIDER}-api` },
        );
    const target = newestInLine(selected.id, candidates);
    if (!target) return;
    const thinking = typeof pi.getThinkingLevel === "function" ? pi.getThinkingLevel() : undefined;
    const previousId = selected.id;
    const previousLabel = modelLabel(selected);
    const nextId = String(target.id);
    const nextLabel = modelLabel(target);
    return (async () => {
      try {
        const switched = await pi.setModel(target as any);
        if (stopped || !switched) return;
        if (thinking !== undefined && typeof pi.setThinkingLevel === "function") {
          const after = typeof pi.getThinkingLevel === "function" ? pi.getThinkingLevel() : undefined;
          if (after !== thinking) pi.setThinkingLevel(thinking);
        }
        // A run with no interface switches too, but its notice is left for a session that can show it.
        if (stopped || ctx?.hasUI === false || typeof ctx?.ui?.notify !== "function") return;
        if (recordSwitchNotice(previousId, nextId)) {
          ctx.ui.notify(formatMessage("startupModelReplaced", { next: nextLabel, previous: previousLabel }), "info");
        }
      } catch {
        // A stale context after /reload or a refused model switch must not interrupt session startup.
      }
    })();
  };
  /** Says once in a Pi process, where a person can see it, that saved figures are shown, and which setting changes it.
   * The Keychain can lock while Pi runs, so each background refresh looks too. */
  const tellKeepsSaved = async (ctx: any) => {
    if (ctx?.hasUI === false || typeof ctx?.ui?.notify !== "function" || notOwner()) return;
    if (!offered.length && !readCachedUsage()) return;
    const told = globalThis as Record<symbol, boolean | undefined>;
    if (told[TOLD_KEEPS_SAVED] || !(await keepsSaved()) || told[TOLD_KEEPS_SAVED] || stopped) return;
    told[TOLD_KEEPS_SAVED] = true;
    ctx.ui.notify(formatMessage("keepsSavedKeychainLocked", { package: PACKAGE, file: settingsPath() }), "info");
  };
  pi.on("session_start", (event: any, ctx: any) => {
    stopped = false;
    void tellKeepsSaved(ctx).catch(() => {});
    sessions.add(ctx.sessionManager.getSessionId());
    if (!discoveryTimer) {
      void discover();
      discoveryTimer = setInterval(() => void discover(), DISCOVERY_MS);
      discoveryTimer.unref();
    }
    announce(ctx);
    holdEndpoint();
    // The registered list's specs, for the usage readings (writeModelSpecs checks ownership).
    if (offered.length) writeModelSpecs(offered);
    if (!heartbeat) {
      heartbeat = setInterval(() => {
        if (binding) {
          const { instance, ...conversation } = binding;
          const path = instancePath(instance, "/v1/conversation/heartbeat");
          if (path) void post(path, conversation);
        }
      }, HEARTBEAT_MS);
      heartbeat.unref();
    }
    if (!usageTimer) {
      usageTimer = setInterval(() => {
        if (modelInUse(current?.ctx) || sandboxUsageDir()) void refreshUsage();
      }, USAGE_REFRESH_MS);
      usageTimer.unref();
    }
    return maybeSwitchToNewest(event, ctx);
  });
  pi.on("model_select", (event: any, ctx: any) => {
    // This provider's model in use before the change: the selected model, or the model a router chose for it.
    const before = event.previousModel?.provider === PROVIDER || inUseKey !== null;
    answeredBy = null;
    announce(ctx);
    warmEndpoint(event.model);
    // Leaving this provider's model in use, also one a router chose, ends the conversation's session.
    if (before && inUseKey === null) cancelLater("model change");
  });
  // Each answer for a virtual model names the physical model that wrote it, the model in use from then on. A failed
  // routing's answer names none and changes nothing.
  pi.on("message_end", (event: any, ctx: any) => {
    if (stopped || !current || !isVirtual(ctx.model)) return;
    const model = answerModel(event?.message);
    if (!model) return;
    current.ctx = ctx;
    answeredBy = model;
    followRoute();
  });
  pi.on("turn_end", (_event: any, ctx: any) => {
    if (modelInUse(ctx)) void refreshUsage();
  });
  pi.on("context", (event: any) => {
    guidance = CONFIG.contextNotice ? guidanceText(event.messages ?? []) : undefined;
  });
  pi.on("before_agent_start", (event: any, ctx: any) => {
    if (ctx.model?.provider !== PROVIDER || !docsTrim()) return;
    const options = event.systemPromptOptions;
    if (!options || options.customPrompt || options.forceSystemPrompt !== undefined) return;
    // `sections` holds only overrides, so it is empty until a handler sets one. An empty override is ignored; a
    // newline leaves the section empty through Pi's structured prompt.
    options.sections = { ...(options.sections ?? {}), docs: "\n" };
  });
  pi.on("agent_settled", (event: any) => {
    if (event?.aborted && binding && binding.generation !== abortedGeneration) {
      abortedGeneration = binding.generation;
      cancelLater("abort");
    }
  });
  pi.on("session_compact", () => cancelLater("compaction"));
  pi.on("session_tree", () => cancelLater("branch change"));
  pi.on("session_shutdown", async (event: any) => {
    if (heartbeat) clearInterval(heartbeat);
    if (usageTimer) clearInterval(usageTimer);
    if (discoveryTimer) clearInterval(discoveryTimer);
    discoveryTimer = null;
    heartbeat = null;
    usageTimer = null;
    stopped = true;
    current = null;
    answeredBy = null;
    inUseKey = null;
    if (event?.reason === "reload") (unsubscribeRequest as (() => void) | undefined)?.();
    if (event?.reason !== "reload") await cancel("session end");
  });
}

/** Remove this package's sandbox usage files: every file in the sandbox usage folder that names this provider (and
 * that `selected` accepts). */
export function removeUsageFiles(selected: (path: string) => boolean = () => true): string[] {
  const dir = sandboxUsageDir();
  if (!dir || !existsSync(dir)) return [];
  let entries: string[];
  try {
    entries = readdirSync(dir);
  } catch {
    return [];
  }
  const removed: string[] = [];
  for (const name of entries.filter((n) => n.endsWith(".json"))) {
    const path = join(dir, name);
    try {
      const record = JSON.parse(readFileSync(path, "utf8"));
      if (
        record?.schema === USAGE_FILE_SCHEMA &&
        Array.isArray(record.providers) &&
        record.providers.includes(PROVIDER) &&
        selected(path)
      ) {
        rmSync(path);
        removed.push(path);
      }
    } catch {
      // Not a usage file this package wrote.
    }
  }
  return removed;
}
