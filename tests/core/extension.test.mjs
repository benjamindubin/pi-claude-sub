// The extension's pure parts: usage snapshots, sandbox usage files, guidance marking, the docs-trim setting and
// the process name. Shared core: the same file in every bridge package, reading the package's own bridge.json.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import {
  chmodSync,
  existsSync,
  mkdirSync,
  readdirSync,
  readFileSync,
  rmSync,
  utimesSync,
  writeFileSync,
} from "node:fs";
import { createServer } from "node:http";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";
import { tempDir, untilExit } from "./temp-dir.mjs";

const root = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const CONFIG = JSON.parse(readFileSync(join(root, "bridge.json"), "utf8"));
const home = tempDir("bridge-ext-");
process.env.PI_CODING_AGENT_DIR = join(home, "agent");
process.env[`${CONFIG.envPrefix}_STATE_DIR`] = join(home, "state");
// A port of its own, where nothing listens, so the extension never reaches an installed endpoint on the package's
// default port and asks it to exit.
process.env[`${CONFIG.envPrefix}_PORT`] = "9";
mkdirSync(process.env.PI_CODING_AGENT_DIR, { recursive: true });

const ext = await import("../../extensions/index.ts");
const PROVIDER = CONFIG.provider;
const now = Date.now();

const usage = {
  provider: PROVIDER,
  status: "available",
  observedAt: now,
  plan: "Max",
  groups: [
    { group: "Big", pool: `${PROVIDER}-big`, models: ["model-a"] },
    { group: "Small", pool: `${PROVIDER}-small`, models: ["model-b"] },
  ],
  pools: [
    { pool: `${PROVIDER}-big`, label: "Big", models: ["model-a"], weekly: { usedPercent: 10, resetAt: null } },
    { pool: `${PROVIDER}-small`, label: "Small", models: ["model-b"], weekly: { usedPercent: 90, resetAt: null } },
  ],
  rows: [
    { id: "big-week", group: "Big", kind: "allowance", windowMinutes: 10080, usedPercent: 10, models: ["model-a"] },
    { id: "big-5h", group: "Big", kind: "allowance", windowMinutes: 300, usedPercent: 40, models: ["model-a"] },
    { id: "small-week", group: "Small", kind: "allowance", windowMinutes: 10080, usedPercent: 90, models: ["model-b"] },
  ],
};
const account = {
  provider: PROVIDER,
  status: "available",
  observedAt: now,
  rows: [{ id: "weekly", group: "Claude", kind: "allowance", windowMinutes: 10080, usedPercent: 47, models: null }],
};

test("a snapshot carries only the selected model's group, without the internal model lists", () => {
  const snap = ext.snapshot(usage, "conv-1", "model-b", 3);
  assert.equal(snap.schema, "subscription-usage.v1");
  assert.deepEqual([snap.conversation, snap.provider, snap.model, snap.generation], ["conv-1", PROVIDER, "model-b", 3]);
  assert.equal(snap.status, "available");
  assert.equal(snap.selectedQuotaGroup, "Small");
  assert.deepEqual(
    snap.rows.map((/** @type {any} */ r) => r.id),
    ["small-week"],
  );
  assert.ok(snap.rows.every((/** @type {any} */ r) => !("models" in r)));
});

test("a row that applies to every model reaches every model, with no group selected", () => {
  const snap = ext.snapshot(account, "conv-1", "claude-opus-5-5", 1);
  assert.equal(snap.selectedQuotaGroup, undefined);
  assert.deepEqual(
    snap.rows.map((/** @type {any} */ r) => r.usedPercent),
    [47],
  );
});

// The official name of the company whose subscription each bridge draws on.
const COMPANIES = { "claude-sub": "Anthropic", "gemini-sub": "Google", "muse-sub": "Meta" };

test("status text about the subscription names its company officially, never the provider id or a product label", () => {
  const company = /** @type {Record<string, string>} */ (COMPANIES)[PROVIDER];
  assert.equal(CONFIG.providerName, company);
  const unavailable = { provider: PROVIDER, status: "unavailable", observedAt: now };
  for (const text of [
    ext.statusText(null, "model-a"),
    ext.statusText(usage, "model-a"),
    ext.statusText(unavailable, "m"),
  ]) {
    assert.ok(text.startsWith(`${company}: `), text);
    assert.ok(!text.includes(PROVIDER), text);
    assert.doesNotMatch(text, /\bsub\b/i);
  }
});

test("no text the extension shows a person names a provider as a subscription bridge", () => {
  const source = readFileSync(new URL("../../extensions/index.ts", import.meta.url), "utf8");
  // Every string and template literal: none says "Claude sub", "Gemini Sub", "Google Sub" or the like.
  const literals = source.match(/"(?:[^"\\\n]|\\.)*"|`(?:[^`\\]|\\.)*`|'(?:[^'\\\n]|\\.)*'/g) ?? [];
  assert.ok(literals.length > 100);
  const named = literals.filter((text) => /\b(?:claude|gemini|google|anthropic|openai|xai)[\s_-]*sub\b/i.test(text));
  assert.deepEqual(named, []);
  // A status text is prefixed by the company, never by the provider id or the bridge's label.
  assert.doesNotMatch(source, /`\$\{(?:PROVIDER|CONFIG\.label)[^}]*\}: /);
  assert.equal(ext.COMPANY, CONFIG.providerName);
});

test("a snapshot is loading before a reading, unavailable after a failed one, and stale after six hours", () => {
  assert.equal(ext.snapshot(null, "c", "m", 1).status, "loading");
  assert.equal(
    ext.snapshot({ provider: PROVIDER, status: "unavailable", observedAt: now }, "c", "m", 1).status,
    "unavailable",
  );
  assert.equal(ext.snapshot({ ...account, observedAt: now - 7 * 3600 * 1000 }, "c", "m", 1).status, "stale");
});

test("the status line shows what is left of each window, and nothing to guess before a reading", () => {
  assert.equal(ext.statusText(usage, "model-a"), `${CONFIG.providerName}: Week 90% · 5 Hour 60%`);
  assert.equal(ext.statusText(null, "model-a"), `${CONFIG.providerName}: subscription`);
  // A model's own allowance is named for its scope, not as a second week.
  const scoped = {
    ...account,
    rows: [
      ...account.rows,
      {
        id: "weekly-opus",
        group: "Claude",
        kind: "allowance",
        windowMinutes: 10080,
        usedPercent: 20,
        scope: "Opus",
        models: null,
      },
    ],
  };
  assert.equal(ext.statusText(scoped, "claude-opus-5-5"), `${CONFIG.providerName}: Week 53% · Opus 80%`);
});

// The status line and snapshots show only the limits the plan reports, each with its figure: never a blank reading.
const BLANK = /--|\?|\bn\/a\b|undefined|NaN|null|\(\s*\)|: $|:\s*·|·\s*$|[A-Za-z] (?:·|$)/i;
const plan = (/** @type {any[]} */ rows) => ({ provider: PROVIDER, status: "available", observedAt: now, rows });
const week = { id: "weekly", group: "G", kind: "allowance", windowMinutes: 10080, usedPercent: 47, models: null };
const five = { id: "five-hour", group: "G", kind: "allowance", windowMinutes: 300, usedPercent: 12.5, models: null };
const bucket = {
  id: "weekly-fable",
  group: "G",
  kind: "allowance",
  windowMinutes: 10080,
  usedPercent: 30,
  scope: "Fable",
  models: ["claude-fable-5-1"],
};

test("the status line shows each limit the plan reports, and only those, each with its figure", () => {
  const company = CONFIG.providerName;
  /** @type {[any, string, string][]} */
  const cases = [
    [plan([week]), "model-a", `${company}: Week 53%`],
    [plan([five, week]), "model-a", `${company}: 5 Hour 88% · Week 53%`],
    [plan([five, week, bucket]), "claude-fable-5-1", `${company}: 5 Hour 88% · Week 53% · Fable 70%`],
    [plan([five, week, bucket]), "model-a", `${company}: 5 Hour 88% · Week 53%`],
    [plan([]), "model-a", `${company}: subscription`],
    [null, "model-a", `${company}: subscription`],
    [
      { provider: PROVIDER, status: "unavailable", observedAt: now },
      "m",
      `${company}: subscription, usage unavailable`,
    ],
  ];
  for (const [reading, model, expected] of cases) {
    const text = ext.statusText(reading, model);
    assert.equal(text, expected);
    assert.doesNotMatch(text, BLANK, text);
  }
});

test("a row without a figure is neither shown nor published, whatever a cached reading holds", () => {
  for (const figure of [null, undefined, "40", Number.NaN, Number.POSITIVE_INFINITY, -1, 101, true]) {
    const reading = plan([{ ...five, usedPercent: figure }, week]);
    const text = ext.statusText(reading, "model-a");
    assert.equal(text, `${CONFIG.providerName}: Week 53%`, String(figure));
    assert.doesNotMatch(text, BLANK, text);
    const snap = ext.snapshot(reading, "c", "model-a", 1);
    assert.deepEqual(
      snap.rows.map((/** @type {any} */ r) => r.id),
      ["weekly"],
    );
  }
  const none = ext.statusText(plan([{ ...week, usedPercent: null }]), "model-a");
  assert.equal(none, `${CONFIG.providerName}: subscription`);
});

test("each sandbox usage file carries its pool's windows beside an unchanged weekly figure", () => {
  const xdg = join(home, "xdg-windows");
  const sandbox = join(xdg, "pi-subagent-sandbox");
  const previous = process.env.XDG_STATE_HOME;
  process.env.XDG_STATE_HOME = xdg;
  try {
    mkdirSync(sandbox, { recursive: true });
    const weekly = { usedPercent: 47, resetAt: "2026-11-12T19:00:00Z" };
    const windows = [
      { minutes: 300, usedPercent: 12.5, resetAt: "2026-11-11T22:00:00Z" },
      { minutes: 10080, ...weekly },
    ];
    const reading = {
      ...usage,
      pools: [
        { pool: `${PROVIDER}-big`, label: "Big", models: ["model-a"], weekly, windows },
        {
          pool: `${PROVIDER}-small`,
          label: "Small",
          models: ["model-b"],
          weekly: null,
          windows: [{ minutes: 300, usedPercent: null, resetAt: null }, "x", { minutes: "300", usedPercent: 4 }],
        },
        { pool: `${PROVIDER}-old`, label: "Old", models: ["model-c"], weekly },
      ],
    };
    ext.writeUsageFiles(reading);
    const read = (/** @type {string} */ name) =>
      JSON.parse(readFileSync(join(sandbox, "usage.d", `${PROVIDER}-${name}.json`), "utf8"));
    assert.deepEqual(read("big").windows, windows);
    assert.deepEqual(read("big").weekly, weekly);
    // A window without a figure is never listed, and no weekly figure is made up for a pool without one.
    assert.deepEqual(read("small").windows, []);
    assert.equal(read("small").weekly, undefined);
    // A pool that gives no list carries none.
    assert.equal(read("old").windows, undefined);
  } finally {
    rmSync(xdg, { recursive: true, force: true });
    if (previous === undefined) delete process.env.XDG_STATE_HOME;
    else process.env.XDG_STATE_HOME = previous;
  }
});

test("whether credits are on is published on the snapshot and on each sandbox usage file, only when known", () => {
  const xdg = join(home, "xdg-credits");
  const sandbox = join(xdg, "pi-subagent-sandbox");
  const previous = process.env.XDG_STATE_HOME;
  process.env.XDG_STATE_HOME = xdg;
  try {
    mkdirSync(sandbox, { recursive: true });
    const weekly = { usedPercent: 100, resetAt: null };
    const reading = {
      ...plan([{ ...week, usedPercent: 100 }]),
      extraUsage: true,
      pools: [
        { pool: `${PROVIDER}-on`, label: "On", models: ["model-a"], weekly, extraUsage: true },
        { pool: `${PROVIDER}-off`, label: "Off", models: ["model-b"], weekly, extraUsage: false },
        { pool: `${PROVIDER}-old`, label: "Old", models: ["model-c"], weekly, extraUsage: "yes" },
      ],
    };
    assert.equal(ext.snapshot(reading, "c", "model-a", 1).extraUsage, true);
    assert.equal("extraUsage" in ext.snapshot(plan([week]), "c", "model-a", 1), false, "not said: not published");
    ext.writeUsageFiles(reading);
    const read = (/** @type {string} */ name) =>
      JSON.parse(readFileSync(join(sandbox, "usage.d", `${PROVIDER}-${name}.json`), "utf8"));
    assert.equal(read("on").extraUsage, true);
    assert.equal(read("off").extraUsage, false);
    assert.equal(read("old").extraUsage, undefined, "only a boolean is published");
    assert.deepEqual(read("on").weekly, weekly, "the weekly figure keeps its meaning");
  } finally {
    rmSync(xdg, { recursive: true, force: true });
    if (previous === undefined) delete process.env.XDG_STATE_HOME;
    else process.env.XDG_STATE_HOME = previous;
  }
});

test("sandbox usage files are written only when the sandbox state folder exists, one per pool with its models", () => {
  const xdg = join(home, "xdg-basic");
  const sandbox = join(xdg, "pi-subagent-sandbox");
  const previous = process.env.XDG_STATE_HOME;
  process.env.XDG_STATE_HOME = xdg;
  try {
    assert.deepEqual(ext.writeUsageFiles(usage), [], "no sandbox state folder: nothing is written or created");
    assert.equal(existsSync(sandbox), false, "parent state folder is never created");
    mkdirSync(sandbox, { recursive: true });
    const written = ext.writeUsageFiles(usage);
    assert.equal(written.length, 2);
    const small = JSON.parse(readFileSync(join(sandbox, "usage.d", `${PROVIDER}-small.json`), "utf8"));
    assert.equal(small.schema, "pi-subagent-sandbox.usage.v1");
    assert.deepEqual(small.providers, [PROVIDER]);
    assert.deepEqual(small.models, ["model-b"]);
    assert.deepEqual(small.weekly, { usedPercent: 90, resetAt: null });
  } finally {
    rmSync(xdg, { recursive: true, force: true });
    if (previous === undefined) delete process.env.XDG_STATE_HOME;
    else process.env.XDG_STATE_HOME = previous;
  }
});

test("a pool's declared floor reaches its sandbox usage file with the allowance it is within", () => {
  const xdg = join(home, "xdg-floor");
  const sandbox = join(xdg, "pi-subagent-sandbox");
  const previous = process.env.XDG_STATE_HOME;
  process.env.XDG_STATE_HOME = xdg;
  try {
    mkdirSync(sandbox, { recursive: true });
    const withFloor = {
      ...usage,
      pools: [
        { pool: `${PROVIDER}-big`, label: "Big", models: ["model-a"], weekly: { usedPercent: 10, resetAt: null } },
        {
          pool: `${PROVIDER}-small`,
          label: "Small",
          models: ["model-b"],
          within: `${PROVIDER}-big`,
          floor: 20,
          weekly: { usedPercent: 90, resetAt: null },
        },
      ],
    };
    ext.writeUsageFiles(withFloor);
    const small = JSON.parse(readFileSync(join(sandbox, "usage.d", `${PROVIDER}-small.json`), "utf8"));
    assert.equal(small.floor, 20);
    assert.equal(small.within, `${PROVIDER}-big`);
    const big = JSON.parse(readFileSync(join(sandbox, "usage.d", `${PROVIDER}-big.json`), "utf8"));
    assert.equal(big.floor, undefined);
  } finally {
    rmSync(xdg, { recursive: true, force: true });
    if (previous === undefined) delete process.env.XDG_STATE_HOME;
    else process.env.XDG_STATE_HOME = previous;
  }
});

test("a pool id that is not a plain file name writes nothing outside the sandbox usage folder", () => {
  const xdg = join(home, "xdg-unsafe");
  const sandbox = join(xdg, "pi-subagent-sandbox");
  const previous = process.env.XDG_STATE_HOME;
  process.env.XDG_STATE_HOME = xdg;
  try {
    mkdirSync(sandbox, { recursive: true });
    const unsafe = {
      ...usage,
      pools: [
        { pool: `${PROVIDER}-x/../../../escaped`, label: "X", models: null, weekly: null },
        { pool: "..", label: "Y", models: null, weekly: null },
        { pool: `${PROVIDER}-ok`, label: "Ok", models: null, weekly: null },
      ],
    };
    const written = ext.writeUsageFiles(unsafe);
    assert.deepEqual(written, [join(sandbox, "usage.d", `${PROVIDER}-ok.json`)]);
    assert.deepEqual(readdirSync(sandbox), ["usage.d"]);
    assert.deepEqual(readdirSync(join(sandbox, "usage.d")), [`${PROVIDER}-ok.json`]);
  } finally {
    rmSync(xdg, { recursive: true, force: true });
    if (previous === undefined) delete process.env.XDG_STATE_HOME;
    else process.env.XDG_STATE_HOME = previous;
  }
});

test("a usage reading of the wrong shape publishes no rows instead of throwing", () => {
  for (const broken of [
    { ...usage, rows: "x", groups: 3 },
    { ...usage, rows: [null, 7, { id: "w", models: 5, usedPercent: 1, kind: "allowance" }], groups: [null] },
  ]) {
    assert.doesNotThrow(() => ext.rowsFor(broken, "model-a"));
    assert.doesNotThrow(() => ext.statusText(broken, "model-a"));
    assert.doesNotThrow(() => ext.snapshot(broken, "c", "model-a", 1));
  }
  assert.deepEqual(ext.rowsFor({ ...usage, rows: "x" }, "model-a").rows, []);
});

test("a cached reading is fresh for three minutes after it was checked, never when stamped in the future or not at all", () => {
  assert.equal(ext.usageFresh({ checkedAt: Date.now() - 1000 }), true);
  assert.equal(ext.usageFresh({ checkedAt: Date.now() - 120_000 }), true);
  assert.equal(ext.usageFresh({ checkedAt: Date.now() - 200_000 }), false);
  assert.equal(ext.usageFresh({ checkedAt: Date.now() + 3_600_000 }), false);
  assert.equal(ext.usageFresh({ checkedAt: "soon" }), false);
  assert.equal(ext.usageFresh({ observedAt: Date.now() - 1000 }), false, "a cache without checkedAt is stale");
  assert.equal(ext.usageFresh(null), false);
});

test("sandbox usage files carry each pool's figure and wider allowance as the connector computed them, and a provider-wide pool lists no models", () => {
  const xdg = join(home, "xdg-pools");
  const sandbox = join(xdg, "pi-subagent-sandbox");
  const previous = process.env.XDG_STATE_HOME;
  mkdirSync(sandbox, { recursive: true });
  process.env.XDG_STATE_HOME = xdg;
  try {
    const reading = {
      ...account,
      pools: [
        { pool: PROVIDER, label: "All", models: null, within: PROVIDER, weekly: { usedPercent: 49, resetAt: "R" } },
        {
          pool: `${PROVIDER}-scoped`,
          label: "Scoped",
          models: ["model-s"],
          within: PROVIDER,
          weekly: { usedPercent: 49, resetAt: "R" },
        },
      ],
    };
    ext.writeUsageFiles(reading);
    const all = JSON.parse(readFileSync(join(sandbox, "usage.d", `${PROVIDER}.json`), "utf8"));
    const scoped = JSON.parse(readFileSync(join(sandbox, "usage.d", `${PROVIDER}-scoped.json`), "utf8"));
    assert.equal(all.models, undefined);
    assert.deepEqual(scoped.models, ["model-s"]);
    assert.deepEqual(scoped.weekly, { usedPercent: 49, resetAt: "R" });
    assert.equal(scoped.within, PROVIDER, "a pool inside a wider allowance names it");
    assert.equal(all.within, undefined, "a pool is never within itself, which readers refuse");
  } finally {
    rmSync(xdg, { recursive: true, force: true });
    if (previous === undefined) delete process.env.XDG_STATE_HOME;
    else process.env.XDG_STATE_HOME = previous;
  }
});

test("after a reading, the sandbox usage folder holds this provider's current pools only, not the first-reading placeholder", () => {
  const xdg = join(home, "xdg-replace");
  const sandbox = join(xdg, "pi-subagent-sandbox");
  const previous = process.env.XDG_STATE_HOME;
  mkdirSync(sandbox, { recursive: true });
  process.env.XDG_STATE_HOME = xdg;
  try {
    ext.writeUsageFiles(null);
    writeFileSync(
      join(sandbox, "usage.d", "other.json"),
      JSON.stringify({ schema: "pi-subagent-sandbox.usage.v1", providers: ["x"] }),
    );
    ext.writeUsageFiles(usage);
    assert.deepEqual(readdirSync(join(sandbox, "usage.d")).sort(), [
      `${PROVIDER}-big.json`,
      `${PROVIDER}-small.json`,
      "other.json",
    ]);
  } finally {
    rmSync(xdg, { recursive: true, force: true });
    if (previous === undefined) delete process.env.XDG_STATE_HOME;
    else process.env.XDG_STATE_HOME = previous;
  }
});

test("a reading with no figures never removes or overwrites this provider's figured pool files", () => {
  const xdg = join(home, "xdg-keep");
  const sandbox = join(xdg, "pi-subagent-sandbox");
  const previous = process.env.XDG_STATE_HOME;
  mkdirSync(sandbox, { recursive: true });
  process.env.XDG_STATE_HOME = xdg;
  try {
    ext.writeUsageFiles(usage);
    const files = () => readdirSync(join(sandbox, "usage.d")).sort();
    const figured = files();
    assert.deepEqual(figured, [`${PROVIDER}-big.json`, `${PROVIDER}-small.json`]);
    const before = figured.map((name) => readFileSync(join(sandbox, "usage.d", name), "utf8"));
    for (const missing of [
      null,
      { provider: PROVIDER, status: "unavailable", observedAt: now, reason: "probe failed" },
      { ...usage, pools: [{ pool: PROVIDER, weekly: null }] },
      { ...usage, pools: usage.pools.map((pool) => ({ ...pool, weekly: null })) },
      { ...usage, pools: [] },
    ]) {
      assert.deepEqual(ext.writeUsageFiles(missing), [], JSON.stringify(missing));
      assert.deepEqual(files(), figured, "no placeholder joins them and none is removed");
      assert.deepEqual(
        figured.map((name) => readFileSync(join(sandbox, "usage.d", name), "utf8")),
        before,
        "the last known figures stay",
      );
    }
  } finally {
    rmSync(xdg, { recursive: true, force: true });
    if (previous === undefined) delete process.env.XDG_STATE_HOME;
    else process.env.XDG_STATE_HOME = previous;
  }
});

test("a later figured reading replaces and prunes only this provider's pools", () => {
  const xdg = join(home, "xdg-next");
  const sandbox = join(xdg, "pi-subagent-sandbox");
  const previous = process.env.XDG_STATE_HOME;
  mkdirSync(sandbox, { recursive: true });
  process.env.XDG_STATE_HOME = xdg;
  try {
    ext.writeUsageFiles(usage);
    const dir = join(sandbox, "usage.d");
    const other = '{"schema":"pi-subagent-sandbox.usage.v1","providers":["another-provider"]}\n';
    writeFileSync(join(dir, "another-provider.json"), other);
    const next = { ...usage, pools: [{ ...usage.pools[0], weekly: { usedPercent: 0, resetAt: "later" } }] };
    assert.deepEqual(ext.writeUsageFiles(next), [join(dir, `${PROVIDER}-big.json`)]);
    assert.deepEqual(readdirSync(dir).sort(), [`${PROVIDER}-big.json`, "another-provider.json"].sort());
    assert.deepEqual(JSON.parse(readFileSync(join(dir, `${PROVIDER}-big.json`), "utf8")).weekly, {
      usedPercent: 0,
      resetAt: "later",
    });
    assert.equal(readFileSync(join(dir, "another-provider.json"), "utf8"), other);
  } finally {
    rmSync(xdg, { recursive: true, force: true });
    if (previous === undefined) delete process.env.XDG_STATE_HOME;
    else process.env.XDG_STATE_HOME = previous;
  }
});

test("before the first reading, the sandbox usage file says the provider is a subscription with unknown usage", () => {
  const xdg = join(home, "xdg-first");
  const sandbox = join(xdg, "pi-subagent-sandbox");
  const previous = process.env.XDG_STATE_HOME;
  mkdirSync(sandbox, { recursive: true });
  process.env.XDG_STATE_HOME = xdg;
  try {
    ext.writeUsageFiles(null);
    const file = JSON.parse(readFileSync(join(sandbox, "usage.d", `${PROVIDER}.json`), "utf8"));
    assert.deepEqual(file.providers, [PROVIDER]);
    assert.equal(file.weekly, undefined);
    // Uninstall removes only this package's files.
    writeFileSync(
      join(sandbox, "usage.d", "other.json"),
      JSON.stringify({ schema: "pi-subagent-sandbox.usage.v1", providers: ["x"] }),
    );
    assert.equal(ext.removeUsageFiles().length, 1);
    assert.deepEqual(readdirSync(join(sandbox, "usage.d")), ["other.json"]);
  } finally {
    rmSync(xdg, { recursive: true, force: true });
    if (previous === undefined) delete process.env.XDG_STATE_HOME;
    else process.env.XDG_STATE_HOME = previous;
  }
});

test("the state folder is under an absolute XDG_STATE_HOME, else ~/.local/state, unless the package names its own", () => {
  const name = String(CONFIG.stateDir);
  const own = `${CONFIG.envPrefix}_STATE_DIR`;
  const emptyHome = join(home, "empty-home");
  assert.equal(ext.stateFolder({ XDG_STATE_HOME: "/srv/state" }, emptyHome), join("/srv/state", name));
  assert.equal(ext.stateFolder({ XDG_STATE_HOME: "relative" }, emptyHome), join(emptyHome, ".local/state", name));
  assert.equal(ext.stateFolder({}, emptyHome), join(emptyHome, ".local/state", name));
  assert.equal(ext.stateFolder({ XDG_STATE_HOME: "/srv/state", [own]: "/x/own" }), "/x/own");
});

test("an explicit XDG_STATE_HOME wins even while only the old folder exists, and the old folder is under HOME", () => {
  const name = String(CONFIG.stateDir);
  const base = tempDir("bridge-legacy-");
  const oldHome = join(base, "home");
  const xdg = join(base, "xdg");
  try {
    mkdirSync(join(oldHome, ".local/state", name), { recursive: true });
    assert.equal(ext.stateFolder({ XDG_STATE_HOME: xdg }, oldHome), join(xdg, name));
    assert.equal(ext.stateFolder({ HOME: oldHome }), join(oldHome, ".local/state", name));
  } finally {
    rmSync(base, { recursive: true, force: true });
  }
});

test("the extension and the endpoint pick the same state folder when HOME is not the account's home", async () => {
  const { execFileSync } = await import("node:child_process");
  const base = tempDir("bridge-same-");
  try {
    for (const xdg of ["", join(base, "xdg")]) {
      /** @type {Record<string, string>} */
      const environment = { HOME: join(base, "elsewhere"), ...(xdg ? { XDG_STATE_HOME: xdg } : {}) };
      /** @type {Record<string, string | undefined>} */
      const env = { ...process.env, ...environment };
      delete env[`${CONFIG.envPrefix}_STATE_DIR`];
      if (!xdg) delete env.XDG_STATE_HOME;
      const script =
        "import sys; sys.path.insert(0, sys.argv[1]); import provider_core; print(provider_core.state_home())";
      const endpoint = execFileSync("python3", ["-c", script, join(root, "endpoint", "core")], {
        env,
        encoding: "utf8",
      }).trim();
      assert.equal(ext.stateFolder(environment), endpoint);
    }
  } finally {
    rmSync(base, { recursive: true, force: true });
  }
});

test("a model of a family the package does not serve (bridge.json modelFamilies) is never offered", () => {
  const families = CONFIG.modelFamilies;
  const served = `${Array.isArray(families) ? families[0] : "any"}-model-1`;
  const offered = ext
    .piModels([
      { id: served, name: served, contextWindow: 100_000, maxTokens: 1000 },
      { id: "other-model-1", name: "Other Model 1", contextWindow: 100_000, maxTokens: 1000 },
    ])
    .map((/** @type {any} */ m) => m.id);
  assert.deepEqual(offered, Array.isArray(families) ? [served] : [served, "other-model-1"]);
});

test("guidance is marked only in the one user message whose text is exactly the guidance", () => {
  const text = "Context is high. Save a note.";
  const messages = [{ role: "custom", customType: "self-compact-guidance", content: text }];
  assert.equal(ext.guidanceText(messages), text);
  assert.equal(ext.guidanceText([...messages, ...messages]), undefined);
  const payload = {
    messages: [
      { role: "user", content: "hi" },
      { role: "user", content: [{ type: "text", text }] },
    ],
  };
  const marked = /** @type {any} */ (ext.markGuidance(payload, text));
  const field = marked[`${CONFIG.envPrefix.toLowerCase()}_context_notice`];
  assert.equal(field.schema, "pi.self-compact-guidance.v1");
  assert.equal(field.message_index, 1);
  assert.match(marked.messages[1].content, new RegExp(`^<pi-self-compact-guidance id="${field.nonce}">`));
  assert.equal(ext.markGuidance(payload, undefined), payload);
  const untouched = /** @type {any} */ (ext.markGuidance({ messages: [{ role: "user", content: "other" }] }, text));
  assert.equal(untouched.messages[0].content, "other");
});

test("the docs trim is on unless the setting or the environment turns it off", () => {
  const variable = `${CONFIG.envPrefix}_DOCS_TRIM`;
  assert.equal(ext.docsTrim(), true);
  writeFileSync(ext.settingsPath(), JSON.stringify({ docsTrim: false }));
  assert.equal(ext.docsTrim(), false);
  process.env[variable] = "1";
  assert.equal(ext.docsTrim(), true);
  delete process.env[variable];
  rmSync(ext.settingsPath());
});

test("the endpoint runs on macOS's own python3, so removing another Python leaves the bridge working", () => {
  const configured = process.env[`${CONFIG.envPrefix}_PYTHON`];
  delete process.env[`${CONFIG.envPrefix}_PYTHON`];
  try {
    assert.equal(ext.python(), existsSync("/usr/bin/python3") ? "/usr/bin/python3" : "python3");
    process.env[`${CONFIG.envPrefix}_PYTHON`] = "/opt/other/python3";
    assert.equal(ext.python(), "/opt/other/python3");
  } finally {
    if (configured === undefined) delete process.env[`${CONFIG.envPrefix}_PYTHON`];
    else process.env[`${CONFIG.envPrefix}_PYTHON`] = configured;
  }
});

test("every request names this Pi process by pid and start time", () => {
  const [pid, started] = ext.PROCESS.split(":").map(Number);
  assert.equal(pid, process.pid);
  assert.ok(Math.abs(started - (Date.now() / 1000 - process.uptime())) <= 2);
});

test("a price override prices a model at the catalog price of the model it names", async () => {
  const { getBuiltinModels } = await import("@earendil-works/pi-ai/providers/all");
  const { CONFIG: live } = await import("../../extensions/endpoint.ts");
  const [reference] = getBuiltinModels("anthropic");
  const id = Array.isArray(CONFIG.modelFamilies)
    ? `${CONFIG.modelFamilies[0]}-without-a-price-1.0`
    : "model-without-a-price-1.0";
  const beforeCatalogs = live.priceCatalogs;
  const beforeOverrides = live.priceOverrides;
  const beforeLimits = live.catalogLimits;
  try {
    live.priceCatalogs = ["anthropic"];
    live.priceOverrides = { [id]: reference.id };
    live.catalogLimits = true;
    const [model] = ext.piModels([
      {
        id,
        name: "X",
        contextWindow: 1000,
        maxTokens: 10,
        thinkingLevelMap: {},
      },
    ]);
    assert.deepEqual(model.cost, reference.cost);
    assert.equal(model.id, id);
    assert.equal(model.contextWindow, 1000);
    assert.equal(model.maxTokens, 10);
  } finally {
    live.priceCatalogs = beforeCatalogs;
    if (beforeOverrides === undefined) delete live.priceOverrides;
    else live.priceOverrides = beforeOverrides;
    live.catalogLimits = beforeLimits;
  }
});

test("a release the catalog does not list yet takes the price of the newest entry of its line, not above its version", async () => {
  const { getBuiltinModels } = await import("@earendil-works/pi-ai/providers/all");
  const { CONFIG: live } = await import("../../extensions/endpoint.ts");
  /** @param {string} provider @param {string} id */
  const priced = (provider, id) => getBuiltinModels(/** @type {any} */ (provider)).find((m) => m.id === id)?.cost;
  // Each synthetic release, the provider whose catalog holds its line, and the catalog entry whose price it takes. The
  // first four cover each family's way of writing a version. The last two also name the releases just below and above
  // that entry, whose prices differ from its price, so only the newest entry not above the version gives it.
  const cases = /** @type {[string, string, string, string[]][]} */ ([
    ["muse-wonder-1.0.5", "meta", "muse-wonder-1.0", []],
    ["muse-spark-1.2.5", "meta", "muse-spark-1.2", []],
    ["gemini-4.0.5-argon", "google", "gemini-4-argon", []],
    ["claude-opus-4-8-5", "anthropic", "claude-opus-4-8", []],
    ["gemini-3.2-flash-lite", "google", "gemini-3.1-flash-lite", ["gemini-2.5-flash-lite", "gemini-3.5-flash-lite"]],
    ["gemini-3.5.5-flash", "google", "gemini-3.5-flash", ["gemini-2.5-flash", "gemini-3.6-flash"]],
  ]).filter(([id]) => !Array.isArray(CONFIG.modelFamilies) || CONFIG.modelFamilies.includes(id.split("-")[0]));
  assert.ok(cases.length > 0, "every bridge's model families include a case");
  const beforeCatalogs = live.priceCatalogs;
  const beforeOverrides = live.priceOverrides;
  try {
    live.priceCatalogs = ["meta", "google", "anthropic"];
    live.priceOverrides = {};
    const models = ext.piModels(
      cases.map(([id]) => ({ id, name: id, contextWindow: 1000, maxTokens: 10, thinkingLevelMap: {} })),
    );
    for (const [index, [id, provider, expected, neighbors]] of cases.entries()) {
      const listed = [expected, ...neighbors];
      const prices = listed.map((ref) => priced(provider, ref));
      assert.ok(prices.every(Boolean), `Pi's ${provider} catalog lists ${listed.join(", ")}`);
      assert.equal(
        new Set(prices.map((p) => JSON.stringify(p))).size,
        listed.length,
        `${listed.join(", ")} differ in price`,
      );
      assert.equal(priced(provider, id), undefined, `Pi's ${provider} catalog does not list ${id}`);
      assert.deepEqual(models[index].cost, priced(provider, expected), `${id} takes ${expected}'s price`);
    }
  } finally {
    live.priceCatalogs = beforeCatalogs;
    if (beforeOverrides === undefined) delete live.priceOverrides;
    else live.priceOverrides = beforeOverrides;
  }
});

test("a price override pattern covers future releases and an exact override wins over it", async () => {
  const { getBuiltinModels } = await import("@earendil-works/pi-ai/providers/all");
  const { CONFIG: live } = await import("../../extensions/endpoint.ts");
  const catalog = getBuiltinModels("anthropic").filter((m) => m.id.startsWith("claude-"));
  const first = catalog[0];
  const second = catalog.find((m) => m.cost.input !== first.cost.input);
  assert.ok(first, "anthropic catalog has a claude model");
  assert.ok(second, "anthropic catalog has a second model with a distinct cost");
  const prefix = Array.isArray(CONFIG.modelFamilies) ? `${CONFIG.modelFamilies[0]}-full-` : "custom-full-";
  const firstSuffix = first.id.slice("claude-".length);
  const secondSuffix = second.id.slice("claude-".length);
  const patternMatchedId = `${prefix}${secondSuffix}`;
  const exactOverrideId = `${prefix}${firstSuffix}`;
  const emptyStarId = prefix;
  const beforeCatalogs = live.priceCatalogs;
  const beforeOverrides = live.priceOverrides;
  const beforeLimits = live.catalogLimits;
  try {
    live.priceCatalogs = ["anthropic"];
    live.priceOverrides = {
      [`${prefix}*`]: "claude-*",
      [exactOverrideId]: second.id,
      [`${prefix}*-*`]: "claude-*-*",
    };
    live.catalogLimits = true;
    // A future release whose pattern target the catalog does not list yet: priced from that target's family.
    const pointRelease = catalog.find((m) => /^claude-[a-z]+-\d+-\d{1,2}$/.test(m.id));
    assert.ok(pointRelease, "anthropic catalog has a point release");
    const familyBase = pointRelease.id.replace(/-\d{1,2}$/, "");
    const familyNewest = catalog
      .filter((m) => m.id === familyBase || new RegExp(`^${familyBase}-\\d{1,2}$`).test(m.id))
      .sort((a, b) => a.id.localeCompare(b.id, "en", { numeric: true }))
      .at(-1);
    const futureId = `${prefix}${familyBase.slice("claude-".length)}-99`;
    const [patternModel, exactModel, emptyStarModel, futureModel] = ext.piModels([
      { id: patternMatchedId, name: "Pattern", contextWindow: 1000, maxTokens: 10, thinkingLevelMap: {} },
      { id: exactOverrideId, name: "Exact", contextWindow: 1000, maxTokens: 10, thinkingLevelMap: {} },
      { id: emptyStarId, name: "Empty", contextWindow: 1000, maxTokens: 10, thinkingLevelMap: {} },
      { id: futureId, name: "Future", contextWindow: 1000, maxTokens: 10, thinkingLevelMap: {} },
    ]);
    assert.deepEqual(futureModel.cost, familyNewest?.cost, "an uncataloged target takes its family's newest price");
    assert.deepEqual(patternModel.cost, second.cost, "pattern substitutes * on both sides");
    assert.deepEqual(exactModel.cost, second.cost, "exact key wins over matching pattern");
    assert.notDeepEqual(exactModel.cost, first.cost);
    assert.deepEqual(
      emptyStarModel.cost,
      { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
      "* matches non-empty text only",
    );
  } finally {
    live.priceCatalogs = beforeCatalogs;
    if (beforeOverrides === undefined) delete live.priceOverrides;
    else live.priceOverrides = beforeOverrides;
    live.catalogLimits = beforeLimits;
  }
});

test("Pi's catalog prices a model it knows, and a model it does not know costs nothing", () => {
  const [unknown] = ext.piModels([
    {
      id: Array.isArray(CONFIG.modelFamilies) ? `${CONFIG.modelFamilies[0]}-no-such-model` : "no-such-model",
      name: "X",
      contextWindow: 1000,
      maxTokens: 10,
      thinkingLevelMap: {},
    },
  ]);
  assert.deepEqual(unknown.cost, { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 });
  assert.equal(unknown.contextWindow, 1000);
  assert.deepEqual(unknown.compat, { forceAdaptiveThinking: true, allowEmptySignature: true });
});

test("a reply's thinking block with an empty signature goes back to the provider as thinking, not text", async () => {
  const { anthropicMessagesApi } = await import("@earendil-works/pi-ai/compat");
  const [model] = ext.piModels([
    {
      id: Array.isArray(CONFIG.modelFamilies) ? `${CONFIG.modelFamilies[0]}-no-such-model` : "no-such-model",
      name: "X",
      contextWindow: 1000,
      maxTokens: 10,
      thinkingLevelMap: {},
    },
  ]);
  /** @type {any} */
  let sent;
  const server = createServer((req, res) => {
    let body = "";
    req.setEncoding("utf8");
    req.on("data", (chunk) => {
      body += chunk;
    });
    req.on("end", () => {
      sent = JSON.parse(body);
      const events = [
        [
          "message_start",
          {
            type: "message_start",
            message: {
              id: "msg_replay",
              type: "message",
              role: "assistant",
              model: model.id,
              content: [],
              stop_reason: null,
              stop_sequence: null,
              usage: { input_tokens: 10, output_tokens: 1 },
            },
          },
        ],
        ["content_block_start", { type: "content_block_start", index: 0, content_block: { type: "text", text: "" } }],
        ["content_block_delta", { type: "content_block_delta", index: 0, delta: { type: "text_delta", text: "ok" } }],
        ["content_block_stop", { type: "content_block_stop", index: 0 }],
        [
          "message_delta",
          {
            type: "message_delta",
            delta: { stop_reason: "end_turn", stop_sequence: null },
            usage: { output_tokens: 1 },
          },
        ],
        ["message_stop", { type: "message_stop" }],
      ];
      res.writeHead(200, { "content-type": "text/event-stream" });
      res.end(events.map(([name, data]) => `event: ${name}\ndata: ${JSON.stringify(data)}\n\n`).join(""));
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", () => resolve(undefined)));
  const events = [];
  try {
    const addr = server.address();
    const port = typeof addr === "object" && addr ? addr.port : 0;
    const inner = /** @type {any} */ ({
      ...model,
      provider: PROVIDER,
      api: "anthropic-messages",
      baseUrl: `http://127.0.0.1:${port}`,
      apiKey: "local",
    });
    const stream = anthropicMessagesApi().streamSimple(
      inner,
      /** @type {any} */ ({
        messages: [
          { role: "user", content: "first", timestamp: now },
          {
            role: "assistant",
            provider: PROVIDER,
            api: "anthropic-messages",
            model: model.id,
            content: [
              { type: "thinking", thinking: "the reason", thinkingSignature: "" },
              { type: "text", text: "the reply" },
            ],
            usage: {
              input: 10,
              output: 1,
              cacheRead: 0,
              cacheWrite: 0,
              totalTokens: 11,
              cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 },
            },
            stopReason: "stop",
            timestamp: now,
          },
          { role: "user", content: "second", timestamp: now },
        ],
      }),
      { sessionId: "replay-test", apiKey: "local" },
    );
    for await (const event of stream) {
      events.push(event);
    }
  } finally {
    server.closeAllConnections();
    await new Promise((resolve) => server.close(() => resolve(undefined)));
  }
  assert.ok(sent, `the request reached the provider, got ${JSON.stringify(events).slice(0, 600)}`);
  const replayed = sent.messages[1].content;
  const thinking = replayed.find((/** @type {any} */ block) => block.type === "thinking");
  assert.ok(thinking, `the thinking block stays thinking, got ${JSON.stringify(replayed)}`);
  assert.equal(thinking.thinking, "the reason");
  assert.equal(thinking.signature, "");
  assert.ok(
    !replayed.some((/** @type {any} */ block) => block.type === "text" && block.text === "the reason"),
    "the thinking text is not sent as assistant text",
  );
});

test("a lock is kept while its holder runs, however old, and taken when only a process id names the holder", () => {
  const path = join(home, "live.lock");
  const start = Math.round(Date.now() / 1000 - process.uptime());
  const past = new Date(Date.now() - 60_000);
  writeFileSync(path, JSON.stringify({ pid: process.pid, start, at: 0, token: "theirs" }));
  utimesSync(path, past, past);
  assert.equal(ext.takeLock(path), false);
  assert.equal(JSON.parse(readFileSync(path, "utf8")).token, "theirs");
  // The process id now names another process than the one that took the lock.
  writeFileSync(path, JSON.stringify({ pid: process.pid, start: start - 600, at: 0, token: "theirs" }));
  assert.equal(ext.takeLock(path), true);
  ext.dropLock(path);
  // A record without a start time holds the lock only while the lock is new.
  writeFileSync(path, JSON.stringify({ pid: process.pid, at: 0, token: "theirs" }));
  assert.equal(ext.takeLock(path), false);
  utimesSync(path, past, past);
  assert.equal(ext.takeLock(path), true);
  ext.dropLock(path);
});

test("a lock left empty by a holder that died while writing it is recovered", () => {
  const path = join(home, "empty.lock");
  writeFileSync(path, "");
  const past = new Date(Date.now() - 5_000);
  utimesSync(path, past, past);
  assert.equal(ext.takeLock(path), true);
  ext.dropLock(path);
});

test("a process that exits in the middle of a job removes only its own unguarded locks", async () => {
  const held = join(home, "exit-held.lock");
  const other = join(home, "exit-other.lock");
  const taken = join(home, "exit-taken-over.lock");
  const start = join(home, "exit-start.lock");
  // This test process stands in for an endpoint start supervisor that still guards the start lock.
  const supervisor = { pid: process.pid, start: Math.round(Date.now() / 1000 - process.uptime()) };
  // Another holder's lock in the same folder stays: the process drops only the locks it took.
  writeFileSync(other, JSON.stringify({ pid: process.pid, at: Date.now(), token: "someone-else" }));
  const script = [
    `const ext = await import(${JSON.stringify(pathToFileURL(join(root, "extensions", "endpoint.ts")).href)});`,
    `if (!ext.takeLock(${JSON.stringify(held)})) process.exit(3);`,
    `if (!ext.takeLock(${JSON.stringify(taken)})) process.exit(3);`,
    // Another holder takes over the second lock before the exit: it is no longer this process's to drop.
    `(await import("node:fs")).writeFileSync(${JSON.stringify(taken)}, JSON.stringify({ pid: 1, at: 0, token: "new-holder" }));`,
    // A start lock a live supervisor guards keeps its token, so only the supervisor record says it must stay.
    `if (!ext.takeLock(${JSON.stringify(start)})) process.exit(3);`,
    `{ const fs = await import("node:fs"); const lock = JSON.parse(fs.readFileSync(${JSON.stringify(start)}, "utf8")); fs.writeFileSync(${JSON.stringify(start)}, JSON.stringify({ ...lock, supervisors: [${JSON.stringify(supervisor)}] })); }`,
    // A job that never finishes, like a usage read still running when Pi ends, then the exit.
    "new Promise(() => {});",
    "setTimeout(() => process.exit(0), 50);",
  ].join("\n");
  const child = spawn(process.execPath, ["--input-type=module", "-e", script], { stdio: ["ignore", "ignore", "pipe"] });
  let stderr = "";
  child.stderr.on("data", (chunk) => {
    stderr += chunk;
  });
  const code = await new Promise((done) => child.on("exit", done));
  assert.equal(code, 0, stderr);
  assert.equal(existsSync(held), false, "the exiting process's lock is gone");
  assert.equal(JSON.parse(readFileSync(other, "utf8")).token, "someone-else");
  assert.equal(JSON.parse(readFileSync(taken, "utf8")).token, "new-holder", "a lock taken over since stays");
  assert.deepEqual(
    JSON.parse(readFileSync(start, "utf8")).supervisors,
    [supervisor],
    "a lock a live supervisor guards stays",
  );
  rmSync(other);
  rmSync(taken);
  rmSync(start);
});

test("a module adds its locks to the exit cleanup only while it holds one", async () => {
  const path = join(home, "exit-registry.lock");
  const url = pathToFileURL(join(root, "extensions", "endpoint.ts")).href;
  const script = [
    // Two copies of the module, as a /reload loads it again: the second never takes a lock.
    `const first = await import(${JSON.stringify(`${url}?first`)});`,
    `await import(${JSON.stringify(`${url}?second`)});`,
    `const maps = () => globalThis[Symbol.for(\`\${first.PACKAGE}.locks-held-at-exit\`)]?.size ?? 0;`,
    "const sizes = [maps()];",
    `first.takeLock(${JSON.stringify(path)});`,
    "sizes.push(maps());",
    `first.dropLock(${JSON.stringify(path)});`,
    "sizes.push(maps());",
    "process.stdout.write(JSON.stringify(sizes));",
  ].join("\n");
  const child = spawn(process.execPath, ["--input-type=module", "-e", script], { stdio: ["ignore", "pipe", "pipe"] });
  let stdout = "";
  let stderr = "";
  child.stdout.on("data", (chunk) => {
    stdout += chunk;
  });
  child.stderr.on("data", (chunk) => {
    stderr += chunk;
  });
  // close, not exit: exit can come before the last stdout data, so the output could still be incomplete.
  const code = await new Promise((done) => child.on("close", done));
  assert.equal(code, 0, stderr);
  assert.deepEqual(JSON.parse(stdout), [0, 1, 0], "no map before a lock, one while held, none after the last drop");
});

test("dropping a lock removes only the caller's own lock", () => {
  const path = join(home, "own.lock");
  assert.equal(ext.takeLock(path), true);
  writeFileSync(path, JSON.stringify({ pid: process.pid, at: Date.now(), token: "someone-else" }));
  ext.dropLock(path);
  assert.equal(JSON.parse(readFileSync(path, "utf8")).token, "someone-else");
  rmSync(path);
});

test("one probe serves two reads without making old figures fresh", async () => {
  const state = process.env[`${CONFIG.envPrefix}_STATE_DIR`] ?? "";
  const marker = join(home, "held-probes");
  const stub = join(home, "held-python");
  const held = { ...usage, observedAt: Date.now() - 7 * 3600 * 1000 };
  mkdirSync(state, { recursive: true });
  writeFileSync(stub, `#!/bin/sh\necho probe >> "${marker}"\necho '${JSON.stringify(held)}'\n`, { mode: 0o755 });
  const key = `${CONFIG.envPrefix}_PYTHON`;
  const before = process.env[key];
  process.env[key] = stub;
  try {
    await ext.readUsage(true);
    const reading = await ext.readUsage();
    assert.equal(readFileSync(marker, "utf8"), "probe\n");
    assert.equal(reading?.observedAt, held.observedAt);
    assert.equal(ext.snapshot(reading, "c", "m", 1).status, "stale");
  } finally {
    if (before === undefined) delete process.env[key];
    else process.env[key] = before;
  }
});

test("a usage reading two minutes old is still current, so no new reading starts", async () => {
  // Each reading starts the CLI's usage probe; while a reading is current, Pi processes share it instead. The
  // window is three minutes, inside a status-line reader's five-minute stale limit, at a third of the readings a
  // one-minute window takes during steady work.
  const state = process.env[`${CONFIG.envPrefix}_STATE_DIR`] ?? "";
  const marker = join(home, "usage-probe-ran");
  const stub = join(home, "fake-python");
  writeFileSync(stub, `#!/bin/sh\ntouch "${marker}"\n`, { mode: 0o755 });
  const checkedAt = Date.now() - 120_000;
  const cached = { provider: PROVIDER, status: "available", observedAt: checkedAt, checkedAt, rows: [] };
  mkdirSync(state, { recursive: true });
  writeFileSync(join(state, "usage.json"), JSON.stringify(cached));
  const before = process.env[`${CONFIG.envPrefix}_PYTHON`];
  process.env[`${CONFIG.envPrefix}_PYTHON`] = stub;
  try {
    const reading = await ext.readUsage();
    assert.equal(reading?.observedAt, cached.observedAt, "the current reading is used");
    assert.throws(() => readFileSync(marker), "no usage probe started");
  } finally {
    if (before === undefined) delete process.env[`${CONFIG.envPrefix}_PYTHON`];
    else process.env[`${CONFIG.envPrefix}_PYTHON`] = before;
  }
});

test("a snapshot carries the single opaque account agreed by the reading and covering pools, and fails closed otherwise", () => {
  const acctA = "example:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
  const acctB = "example:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";

  // Top-level account without pools carries into available and stale snapshots, never loading or unavailable.
  const topOnly = { ...account, account: acctA };
  assert.equal(ext.snapshot(topOnly, "c", "m", 1).account, acctA);
  assert.equal(ext.snapshot({ ...topOnly, observedAt: now - 7 * 3600 * 1000 }, "c", "m", 1).account, acctA);
  assert.equal("account" in ext.snapshot(null, "c", "m", 1), false);
  assert.equal(
    "account" in
      ext.snapshot({ provider: PROVIDER, status: "unavailable", observedAt: now, account: acctA }, "c", "m", 1),
    false,
  );

  // A covering pool's account carries through without a top-level account.
  const poolOnly = {
    ...usage,
    pools: [
      { pool: `${PROVIDER}-big`, label: "Big", models: ["model-a"], account: acctA },
      { pool: `${PROVIDER}-small`, label: "Small", models: ["model-b"], account: acctB },
    ],
  };
  assert.equal(ext.snapshot(poolOnly, "c", "model-a", 1).account, acctA);
  assert.equal(ext.snapshot(poolOnly, "c", "model-b", 1).account, acctB);

  // Top-level account plus agreeing covering pools (whole-provider and model-scoped) succeeds.
  const agreed = {
    ...account,
    account: acctA,
    pools: [
      { pool: PROVIDER, label: "All", models: null, account: acctA },
      { pool: `${PROVIDER}-opus`, label: "Opus", models: ["claude-opus-5-5"], account: acctA },
    ],
  };
  assert.equal(ext.snapshot(agreed, "c", "claude-opus-5-5", 1).account, acctA);

  // Conflicting top-level vs covering pool or conflicting covering pools fail closed (omitted).
  assert.equal(
    "account" in
      ext.snapshot(
        {
          ...account,
          account: acctA,
          pools: [{ pool: PROVIDER, label: "All", models: null, account: acctB }],
        },
        "c",
        "m",
        1,
      ),
    false,
  );
  assert.equal(
    "account" in
      ext.snapshot(
        {
          ...account,
          pools: [
            { pool: PROVIDER, label: "All", models: null, account: acctA },
            { pool: `${PROVIDER}-m`, label: "M", models: ["m"], account: acctB },
          ],
        },
        "c",
        "m",
        1,
      ),
    false,
  );

  // Malformed account, pools list, or pool.models fail closed (omitted), and missing account is omitted.
  for (const broken of [
    account,
    { ...account, account: "not-an-opaque-account" },
    { ...account, account: acctA, pools: "not-an-array" },
    { ...account, account: acctA, pools: [{ pool: PROVIDER, models: null, account: "bad" }] },
    { ...account, account: acctA, pools: [{ pool: PROVIDER, models: "model-a", account: acctA }] },
    // Without a pool ID, a cached entry's account says nothing about which pool it belongs to.
    { ...account, pools: [{ models: null, account: acctA }] },
    { ...account, pools: [{ pool: "", models: null, account: acctA }] },
    { ...account, pools: [{ pool: 7, models: ["model-a"], account: acctA }] },
  ]) {
    assert.equal("account" in ext.snapshot(broken, "c", "model-a", 1), false);
  }
});

test("non-listable usage.d keeps an existing provider reading instead of writing a placeholder", (t) => {
  const xdg = tempDir("bridge-nolist-sandbox-", t);
  const sandbox = join(xdg, "pi-subagent-sandbox");
  const usageDir = join(sandbox, "usage.d");
  mkdirSync(usageDir, { recursive: true });
  const previous = process.env.XDG_STATE_HOME;
  process.env.XDG_STATE_HOME = xdg;
  t.after(() => {
    try {
      chmodSync(usageDir, 0o700);
    } catch {
      // Already cleaned up.
    }
    if (previous === undefined) delete process.env.XDG_STATE_HOME;
    else process.env.XDG_STATE_HOME = previous;
  });

  const providerWide = {
    status: "available",
    observedAt: 1_700_000_000_000,
    pools: [{ pool: PROVIDER, label: PROVIDER, weekly: { usedPercent: 42, resetAt: null } }],
  };
  const written = ext.writeUsageFiles(providerWide);
  const target = join(usageDir, `${PROVIDER}.json`);
  assert.deepEqual(written, [target]);
  const before = readFileSync(target, "utf8");

  // Write + traverse without read: readdirSync fails with EACCES, but replacing files would still succeed.
  chmodSync(usageDir, 0o300);
  assert.deepEqual(ext.writeUsageFiles(null), []);
  assert.deepEqual(ext.writeUsageFiles({ status: "unavailable" }), []);
  assert.equal(existsSync(join(process.env[`${CONFIG.envPrefix}_STATE_DIR`] ?? "", "usage.lock")), false);

  chmodSync(usageDir, 0o700);
  assert.equal(readFileSync(target, "utf8"), before);
});

test("unwritable sandbox state directory does not throw from writeUsageFiles or interrupt session_start", async (t) => {
  const xdg = tempDir("bridge-ro-sandbox-", t);
  const sandbox = join(xdg, "pi-subagent-sandbox");
  mkdirSync(sandbox, { recursive: true });
  const previous = process.env.XDG_STATE_HOME;
  process.env.XDG_STATE_HOME = xdg;
  chmodSync(sandbox, 0o500);
  t.after(() => {
    try {
      chmodSync(sandbox, 0o700);
    } catch {
      // Already cleaned up.
    }
    if (previous === undefined) delete process.env.XDG_STATE_HOME;
    else process.env.XDG_STATE_HOME = previous;
  });

  // 1. Direct writeUsageFiles returns [] without throwing and releases its lock.
  assert.deepEqual(ext.writeUsageFiles(usage), []);
  assert.equal(existsSync(join(process.env[`${CONFIG.envPrefix}_STATE_DIR`] ?? "", "usage.lock")), false);

  // 2. Also when usage.d itself exists and is read-only.
  chmodSync(sandbox, 0o700);
  const usageDir = join(sandbox, "usage.d");
  mkdirSync(usageDir, { recursive: true });
  chmodSync(usageDir, 0o500);
  t.after(() => {
    try {
      chmodSync(usageDir, 0o700);
    } catch {
      // Already cleaned up.
    }
  });
  assert.deepEqual(ext.writeUsageFiles(usage), []);
  assert.equal(existsSync(join(process.env[`${CONFIG.envPrefix}_STATE_DIR`] ?? "", "usage.lock")), false);

  // 3. During session_start, unwritable sandbox usage.d must not block subscription-usage, status, holdEndpoint, or timers.
  const childHome = tempDir("bridge-ro-session-", t);
  const childState = join(childHome, "state");
  const childAgent = join(childHome, "agent");
  const stubPython = join(childHome, "fake-python");
  const resultFile = join(childHome, "result.json");
  mkdirSync(join(childState, "catalog"), { recursive: true });
  mkdirSync(childAgent, { recursive: true });
  writeFileSync(stubPython, "#!/bin/sh\nexit 1\n", { mode: 0o755 });
  writeFileSync(
    join(childState, "catalog", `${PROVIDER}.json`),
    JSON.stringify({
      schema: `${CONFIG.schemaPrefix}.catalog.v1`,
      provider: PROVIDER,
      models: [{ id: "model-a", name: "model-a", contextWindow: 100_000, maxTokens: 1000 }],
    }),
  );
  writeFileSync(join(childState, "usage.json"), JSON.stringify(usage));
  const instance = "b".repeat(32);
  const held = [];
  const identity = { ...ext.endpointIdentity(), state_dir: childState };
  const server = createServer((req, res) => {
    const pathname = new URL(req.url ?? "/", "http://127.0.0.1").pathname;
    req.resume();
    req.on("end", () => {
      res.setHeader("content-type", "application/json");
      if (pathname === `/_pi/instance/${instance}/v1/hold`) {
        held.push(pathname);
        res.end(JSON.stringify({ held: true, instance, holders: ["1:1"] }));
        return;
      }
      res.end(
        JSON.stringify({
          package: CONFIG.package,
          protocol: 2,
          version: "test",
          pid: 4242,
          instance,
          holders: [],
          recorded: true,
          sessions: [],
          ...identity,
        }),
      );
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", () => resolve(undefined)));
  t.after(() => new Promise((resolve) => server.close(() => resolve(undefined))));
  const addr = server.address();
  const childPort = typeof addr === "object" && addr ? addr.port : 0;

  const indexUrl = pathToFileURL(join(root, "extensions", "index.ts")).href;
  const script = [
    'import { writeFileSync } from "node:fs";',
    `const ext = await import(${JSON.stringify(indexUrl)});`,
    "const handlers = {};",
    "const emitted = [];",
    "const statuses = [];",
    "let intervalCount = 0;",
    "const realSetInterval = globalThis.setInterval;",
    "globalThis.setInterval = (...args) => { intervalCount += 1; return realSetInterval(...args); };",
    "ext.default({",
    "  on: (name, fn) => { handlers[name] = fn; },",
    "  registerProvider: () => {},",
    "  registerCommand: () => {},",
    "  events: { on: () => () => {}, emit: (name, payload) => { emitted.push({ name, payload }); } },",
    "});",
    "const ctx = {",
    '  sessionManager: { getSessionId: () => "s-ro", getBranch: () => [], getEntries: () => [] },',
    `  model: { provider: ${JSON.stringify(PROVIDER)}, id: "model-a" },`,
    "  ui: { setStatus: (pkg, text) => { statuses.push({ pkg, text }); } },",
    "};",
    "handlers.session_start({}, ctx);",
    "await new Promise((r) => setTimeout(r, 300));",
    'await handlers.session_shutdown({ reason: "quit" });',
    `writeFileSync(${JSON.stringify(resultFile)}, JSON.stringify({ emitted, statuses, intervalCount }));`,
  ].join("\n");

  const child = spawn(process.execPath, ["--input-type=module", "-e", script], {
    cwd: root,
    env: {
      ...process.env,
      HOME: childHome,
      XDG_STATE_HOME: xdg,
      PI_CODING_AGENT_DIR: childAgent,
      [`${CONFIG.envPrefix}_STATE_DIR`]: childState,
      [`${CONFIG.envPrefix}_PORT`]: String(childPort),
      [`${CONFIG.envPrefix}_PYTHON`]: stubPython,
    },
    detached: true,
    stdio: ["ignore", "pipe", "pipe"],
  });
  untilExit(t, child);
  let stderr = "";
  child.stderr.setEncoding("utf8");
  child.stderr.on("data", (chunk) => {
    stderr += chunk;
  });
  const code = await new Promise((resolve) => child.once("close", (status) => resolve(status ?? 1)));
  assert.equal(code, 0, stderr);
  const parsed = JSON.parse(readFileSync(resultFile, "utf8"));
  assert.ok(
    parsed.emitted.some((/** @type {any} */ entry) => entry.name === "subscription-usage"),
    `expected subscription-usage event, got ${JSON.stringify(parsed.emitted)}`,
  );
  assert.ok(parsed.statuses.length > 0, "expected status line update");
  assert.ok(parsed.intervalCount >= 2, `expected background timers installed, got ${parsed.intervalCount}`);
  assert.ok(held.length > 0, "expected holdEndpoint() to send /v1/hold to the endpoint");
});

test("probe classifies a status body timeout as silent rather than foreign", async () => {
  const { createServer } = await import("node:http");
  const { probe } = await import("../../extensions/endpoint.ts");
  const { local } = await import("../../extensions/local-request.ts");
  const server = createServer((_req, res) => {
    res.writeHead(200, { "content-type": "application/json" });
    res.flushHeaders();
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", () => resolve(undefined)));
  const addr = server.address();
  assert.ok(addr && typeof addr === "object");
  const realFetch = local.fetch;
  let reachedJson = false;
  local.fetch = async (...args) => {
    const response = await realFetch(...args);
    const realJson = response.json.bind(response);
    Object.defineProperty(response, "json", {
      value: () => {
        reachedJson = true;
        return realJson();
      },
    });
    return response;
  };
  try {
    const found = await probe(`http://127.0.0.1:${addr.port}`, 500);
    assert.equal(reachedJson, true, "probe must receive headers and enter response.json() before timing out");
    assert.equal(found.kind, "silent");
  } finally {
    local.fetch = realFetch;
    server.closeAllConnections();
    await new Promise((resolve) => server.close(() => resolve(undefined)));
  }
});
