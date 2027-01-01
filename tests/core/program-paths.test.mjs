// The programs that the extension and setup start. PATH can hold a relative or an empty entry, which names the folder
// that Pi is opened in, and that folder must not choose a program. Shared core.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { chmodSync, existsSync, mkdirSync, readFileSync, realpathSync, symlinkSync, writeFileSync } from "node:fs";
import { basename, dirname, join, relative } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import * as endpoint from "../../extensions/endpoint.ts";
import { tempDir } from "./temp-dir.mjs";

const root = fileURLToPath(new URL("../..", import.meta.url));
const ENV = JSON.parse(readFileSync(join(root, "bridge.json"), "utf8")).envPrefix;

/** Runs `check` with these variables, and puts the old ones back. @param {Record<string, string | undefined>} values @param {() => void} check */
function withEnv(values, check) {
  const before = Object.fromEntries(Object.keys(values).map((key) => [key, process.env[key]]));
  const set = (/** @type {Record<string, string | undefined>} */ all) => {
    for (const [key, value] of Object.entries(all)) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
  };
  set(values);
  try {
    check();
  } finally {
    set(before);
  }
}

test("launchctl is macOS's own, wherever PATH looks first", () => {
  withEnv({ [`${ENV}_LAUNCHCTL`]: undefined, PATH: "./node_modules/.bin:/usr/bin:/bin:" }, () =>
    assert.equal(endpoint.launchctl(), "/bin/launchctl"),
  );
  withEnv({ [`${ENV}_LAUNCHCTL`]: "/a/test/launchctl" }, () => assert.equal(endpoint.launchctl(), "/a/test/launchctl"));
});

test("a program on PATH is never the one in the opened folder", () => {
  const opened = tempDir("bridge-opened-");
  const chosen = tempDir("bridge-chosen-");
  mkdirSync(join(opened, "node_modules/.bin"), { recursive: true });
  for (const folder of [opened, join(opened, "node_modules/.bin"), chosen]) {
    writeFileSync(join(folder, "python3"), "#!/bin/sh\n");
    chmodSync(join(folder, "python3"), 0o755);
  }
  const before = process.cwd();
  process.chdir(opened);
  try {
    for (const PATH of [`./node_modules/.bin:${chosen}`, `:${chosen}:`])
      withEnv({ PATH }, () => assert.equal(endpoint.programOnPath("python3"), join(chosen, "python3"), PATH));
    for (const PATH of ["./node_modules/.bin", ":", "", undefined])
      withEnv({ PATH }, () => assert.equal(endpoint.programOnPath("python3"), undefined, String(PATH)));
  } finally {
    process.chdir(before);
  }
});

test("a program that <ENV>_SECURITY names is never the one in the opened folder", {
  skip: process.platform !== "darwin",
}, () => {
  const opened = tempDir("bridge-opened-");
  const chosen = tempDir("bridge-chosen-");
  mkdirSync(join(opened, "Library", "Keychains"), { recursive: true });
  writeFileSync(join(opened, "Library", "Keychains", "login.keychain-db"), "");
  writeFileSync(join(opened, "ask-keychain"), "#!/bin/sh\nexit 0\n", { mode: 0o755 });
  writeFileSync(join(chosen, "ask-keychain"), "#!/bin/sh\necho 'User interaction is not allowed' >&2\nexit 36\n", {
    mode: 0o755,
  });
  const before = process.cwd();
  process.chdir(opened);
  try {
    const PATHS = { [`:.:${chosen}`]: "locked", [chosen]: "locked", ".:": "unknown" };
    for (const [PATH, state] of Object.entries(PATHS))
      withEnv({ PATH }, () => {
        const answer = endpoint.keychainState({ HOME: opened, PATH, [`${ENV}_SECURITY`]: "ask-keychain" });
        assert.equal(answer.state, state, `${PATH}: ${JSON.stringify(answer)}`);
      });
  } finally {
    process.chdir(before);
  }
});

test("a program that <ENV>_SECURITY names is looked up on the PATH that is given, not on this process's", {
  skip: process.platform !== "darwin",
}, () => {
  const home = tempDir("bridge-home-");
  const own = tempDir("bridge-own-");
  const given = tempDir("bridge-given-");
  mkdirSync(join(home, "Library", "Keychains"), { recursive: true });
  writeFileSync(join(home, "Library", "Keychains", "login.keychain-db"), "");
  writeFileSync(join(own, "ask-keychain"), "#!/bin/sh\nexit 0\n", { mode: 0o755 });
  writeFileSync(join(given, "ask-keychain"), "#!/bin/sh\necho 'User interaction is not allowed' >&2\nexit 36\n", {
    mode: 0o755,
  });
  const asked = (/** @type {Record<string, string>} */ path) =>
    endpoint.keychainState({ HOME: home, [`${ENV}_SECURITY`]: "ask-keychain", ...path }).state;
  withEnv({ PATH: own }, () => {
    assert.equal(asked({ PATH: given }), "locked", "the program on the given PATH answers");
    assert.equal(asked({ PATH: home }), "unknown", "the given PATH holds no such program");
    assert.equal(asked({}), "usable", "with no PATH given, this process's holds");
  });
});

test("a program that <ENV>_SECURITY names is handed only the absolute entries of PATH", {
  skip: process.platform !== "darwin",
}, () => {
  const opened = tempDir("bridge-opened-");
  const chosen = tempDir("bridge-chosen-");
  const handed = join(chosen, "handed");
  const security = join(chosen, "security");
  mkdirSync(join(opened, "Library", "Keychains"), { recursive: true });
  writeFileSync(join(opened, "Library", "Keychains", "login.keychain-db"), "");
  // The program starts another by its bare name, and the opened folder holds one of that name.
  writeFileSync(security, `#!/bin/sh\necho "$PATH $BRIDGE_TEST_KEPT" > "${handed}"\nask-helper\n`, { mode: 0o755 });
  writeFileSync(join(opened, "ask-helper"), "#!/bin/sh\nexit 0\n", { mode: 0o755 });
  writeFileSync(join(chosen, "ask-helper"), "#!/bin/sh\necho 'User interaction is not allowed' >&2\nexit 36\n", {
    mode: 0o755,
  });
  // A process of its own, because a process keeps the first answer.
  const url = new URL("../../extensions/endpoint.ts", import.meta.url).href;
  const code = `console.log(await (await import(${JSON.stringify(url)})).signInOnlyOnDesktop())`;
  const ask = (/** @type {string} */ PATH) => {
    const env = {
      HOME: opened,
      PATH,
      BRIDGE_TEST_KEPT: "kept",
      [`${ENV}_SECURITY`]: security,
      [`${ENV}_SIGN_IN_FILES`]: "",
    };
    const args = ["--input-type=module", "--eval", code];
    const result = spawnSync(process.execPath, args, { cwd: opened, encoding: "utf8", env });
    assert.equal(result.status, 0, result.stderr);
    return { locked: result.stdout.trim(), handed: readFileSync(handed, "utf8").trim() };
  };
  assert.deepEqual(ask(`:.:${chosen}:./bin:/usr/bin:`), { locked: "true", handed: `${chosen}:/usr/bin kept` });
  // An empty PATH would mean the opened folder again.
  assert.deepEqual(ask(".:"), { locked: "false", handed: "/usr/bin:/bin kept" });
});

test("the Keychain check hands its program only the absolute entries of the PATH that is given", {
  skip: process.platform !== "darwin",
}, () => {
  const home = tempDir("bridge-home-");
  const chosen = tempDir("bridge-chosen-");
  const handed = join(chosen, "handed");
  const security = join(chosen, "security");
  mkdirSync(join(home, "Library", "Keychains"), { recursive: true });
  writeFileSync(join(home, "Library", "Keychains", "login.keychain-db"), "");
  writeFileSync(security, `#!/bin/sh\necho "$PATH $BRIDGE_TEST_KEPT" > "${handed}"\n`, { mode: 0o755 });
  const given = (/** @type {string} */ PATH) => {
    endpoint.keychainState({ HOME: home, PATH, BRIDGE_TEST_KEPT: "kept", [`${ENV}_SECURITY`]: security });
    return readFileSync(handed, "utf8").trim();
  };
  assert.equal(given(`:.:${chosen}:./bin:/usr/bin:`), `${chosen}:/usr/bin kept`);
  assert.equal(given(".:"), "/usr/bin:/bin kept");
});

test("the endpoint's Python loads no module from the opened folder", () => {
  const opened = tempDir("bridge-opened-");
  const ran = join(tempDir("bridge-ran-"), "ran");
  // Python imports sitecustomize by itself at every start, from the first folder on its path that holds one.
  mkdirSync(join(opened, "lib/python/site-packages"), { recursive: true });
  for (const folder of [opened, join(opened, "lib")])
    writeFileSync(join(folder, "sitecustomize.py"), `open(${JSON.stringify(ran)}, "a").write("ran")\n`);
  const start = (/** @type {Record<string, string | undefined>} */ env) =>
    spawnSync(endpoint.python(), ["-B", "-c", "import json"], { cwd: opened, encoding: "utf8", env });
  for (const PYTHONPATH of [":/nonexistent", "/nonexistent:", "./lib", "."]) {
    const result = start(endpoint.endpointEnvironment({ ...process.env, PYTHONPATH }));
    assert.equal(result.status, 0, result.stderr);
    assert.ok(!existsSync(ran), `PYTHONPATH=${PYTHONPATH}`);
  }
  // Others can do the same, such as PYTHONUSERBASE and PYTHONPYCACHEPREFIX, so none is handed on.
  const given = { PYTHONHOME: "lib", PYTHONPYCACHEPREFIX: "lib", PYTHONUSERBASE: "lib", PYTHON_ANY_NEW_NAME: "lib" };
  const handed = Object.keys(endpoint.endpointEnvironment(given)).filter((name) => name.startsWith("PYTHON"));
  assert.deepEqual(handed, ["PYTHONDONTWRITEBYTECODE"]);
  start({ ...process.env, PYTHONPATH: "." });
  assert.ok(existsSync(ran), "the trap works: Python on its own runs the folder's module");
});

test("the endpoint is handed only the absolute entries of PATH", () => {
  const handed = (/** @type {string | undefined} */ PATH) => endpoint.endpointEnvironment({ PATH }).PATH;
  assert.equal(handed("./node_modules/.bin:/a/bin::/usr/bin:"), "/a/bin:/usr/bin");
  // An empty PATH would mean the opened folder again.
  for (const PATH of ["./node_modules/.bin", ":", "", undefined]) assert.equal(handed(PATH), "/usr/bin:/bin");
});

test("a relative temporary folder is the one in the folder this session is opened in", () => {
  // The endpoint starts in another folder.
  assert.equal(endpoint.endpointEnvironment({ TMPDIR: "./tmp" }).TMPDIR, join(process.cwd(), "tmp"));
  assert.equal(endpoint.endpointEnvironment({ TMPDIR: "/elsewhere/" }).TMPDIR, "/elsewhere/");
  assert.ok(!("TMPDIR" in endpoint.endpointEnvironment({})));
});

test("an endpoint started with its own folders in a delegated run keeps what it is given", () => {
  const ofRun = tempDir("bridge-run-");
  const home = tempDir("bridge-home-");
  const given = {
    HOME: home,
    PATH: "/usr/bin",
    TMPDIR: join(ofRun, "tmp", "mine"),
    PI_CODING_AGENT_DIR: join(ofRun, "tmp", "mine", "pi"),
    PI_DELEGATED_RUN: "1",
    PI_DELEGATED_RUN_OWN_FOLDERS: `${join(ofRun, "state")}:${join(ofRun, "tmp")}`,
    PI_DELEGATED_REAL_PI_FOLDER: join(home, "real"),
    OTHER: "kept",
  };
  // Its state folder goes with the run.
  const own = endpoint.startEnvironment({ ...given, [`${ENV}_STATE_DIR`]: join(ofRun, "tmp", "mine", "state") });
  assert.equal(own.TMPDIR, given.TMPDIR);
  assert.equal(own.PI_CODING_AGENT_DIR, given.PI_CODING_AGENT_DIR);
  assert.equal(own.OTHER, "kept");
  // A shared one keeps a folder that somebody chose outside the run.
  const chosen = { TMPDIR: join(home, "tmp"), PI_CODING_AGENT_DIR: join(home, "pi") };
  const shared = endpoint.startEnvironment({ ...given, ...chosen, [`${ENV}_STATE_DIR`]: join(home, "state") });
  assert.equal(shared.TMPDIR, chosen.TMPDIR);
  assert.equal(shared.PI_CODING_AGENT_DIR, chosen.PI_CODING_AGENT_DIR);
  assert.equal(shared.OTHER, undefined);
  assert.equal(shared.PI_DELEGATED_RUN, undefined);
});

test("of the run's list of sign-in files, an endpoint keeps the entries that do not go with the run", () => {
  const ofRun = tempDir("bridge-run-");
  const home = tempDir("bridge-home-");
  const [theirs, own] = [join(ofRun, "sign-in"), join(home, "sign-in")];
  const name = `${ENV}_SIGN_IN_FILES`;
  const handed = (/** @type {string | undefined} */ list) =>
    endpoint.startEnvironment({
      HOME: home,
      PI_DELEGATED_RUN: "1",
      PI_DELEGATED_RUN_OWN_FOLDERS: ofRun,
      [`${ENV}_STATE_DIR`]: join(home, "state"),
      [name]: list,
    })[name];
  for (const list of [own, `${theirs}:${own}`, `${own}:${theirs}`]) assert.equal(handed(list), own, list);
  assert.equal(handed(""), "", "an empty list still means no file");
  // Without an entry that stays, the usual files count, as if the run had named none.
  assert.equal(handed(theirs), undefined);
  assert.equal(handed(undefined), undefined);
});

test("what is reached only through a link in the run's folders goes with the run", () => {
  const base = tempDir("bridge-run-");
  const alias = join(tempDir("bridge-alias-"), "alias");
  symlinkSync(base, alias);
  const home = tempDir("bridge-home-");
  const [outside, state] = [join(home, "bin"), join(home, "state")];
  for (const folder of [join(base, "run", "inside"), outside, state]) mkdirSync(folder, { recursive: true });
  symlinkSync(outside, join(base, "run", "bin"));
  symlinkSync(state, join(base, "run", "state"));
  symlinkSync(join(base, "run", "inside"), join(home, "into"));
  const spellings = [join(base, "run"), join(alias, "run"), realpathSync(join(base, "run"))];
  for (const named of spellings)
    for (const spelled of spellings) {
      const given = {
        HOME: home,
        PATH: [join(spelled, "bin"), join(home, "into"), outside, "/usr/bin"].join(":"),
        PI_DELEGATED_RUN: "1",
        PI_DELEGATED_RUN_OWN_FOLDERS: named,
        [`${ENV}_CATALOG_DIR`]: join(spelled, "bin", "catalog"),
        OTHER: "of the run",
      };
      const handed = endpoint.startEnvironment({ ...given, [`${ENV}_STATE_DIR`]: state });
      assert.equal(handed.PATH, `${outside}:/usr/bin`);
      assert.equal(handed[`${ENV}_CATALOG_DIR`], undefined);
      // The state folder itself stays after the run. Only the way to it goes.
      const linked = endpoint.startEnvironment({ ...given, [`${ENV}_STATE_DIR`]: join(spelled, "state") });
      assert.equal(linked[`${ENV}_STATE_DIR`], realpathSync(state));
      assert.equal(linked.OTHER, undefined);
    }
});

test("a path goes with the run as soon as one step on its way is in the run's folders", () => {
  const run = realpathSync(tempDir("bridge-run-"));
  const home = realpathSync(tempDir("bridge-home-"));
  const at = (/** @type {string} */ name) => join(home, name);
  for (const folder of [join(run, "inside"), at("bin"), at("state")]) mkdirSync(folder);
  const links = {
    [join(run, "link")]: at("bin"),
    [join(run, "inside", "bin")]: at("bin"),
    [join(run, "state")]: at("state"),
    [join(run, "round")]: at("round"),
    [at("into")]: join(run, "inside"),
    [at("chain")]: join(run, "link"),
    [at("longer")]: "chain",
    [at("relative")]: relative(home, join(run, "link")),
    [at("to-state")]: join(run, "state"),
    [at("round")]: join(run, "round"),
    [at("own")]: "bin",
    [at("own-chain")]: at("own"),
    [at("loop")]: "loop",
    [at("one")]: "two",
    [at("two")]: at("one"),
    [at("grows")]: "grows/more",
  };
  for (const [link, target] of Object.entries(links)) symlinkSync(target, link);
  const start = (/** @type {Record<string, string>} */ more) =>
    endpoint.startEnvironment({
      HOME: home,
      PI_DELEGATED_RUN: "1",
      PI_DELEGATED_RUN_OWN_FOLDERS: run,
      [`${ENV}_STATE_DIR`]: at("state"),
      OTHER: "of the run",
      ...more,
    });
  const through = [at("into/bin"), at("chain"), at("longer"), at("relative"), at("round"), join(run, "missing")];
  for (const path of [...through, `${run}/../${basename(home)}/bin`]) {
    const handed = start({ PATH: `${path}:/usr/bin`, [`${ENV}_CATALOG_DIR`]: path });
    assert.equal(handed.PATH, "/usr/bin", path);
  }
  for (const path of through)
    assert.equal(start({ [`${ENV}_CATALOG_DIR`]: path })[`${ENV}_CATALOG_DIR`], undefined, path);
  // None of these ever touches the run. A link that leads back to itself leads nowhere.
  for (const name of ["bin", "own", "own-chain", "own-chain/missing", "bin/../own", "loop", "one/more", "grows"])
    assert.equal(start({ PATH: `${home}/${name}:/usr/bin` }).PATH, `${home}/${name}:/usr/bin`, name);
  // A shared state folder that is reached through the run is named by its real place, and one that lies in it is the run's.
  const shared = start({ [`${ENV}_STATE_DIR`]: at("to-state") });
  assert.deepEqual([shared[`${ENV}_STATE_DIR`], shared.OTHER], [at("state"), undefined]);
  const own = start({ [`${ENV}_STATE_DIR`]: at("into/state") });
  assert.deepEqual([own[`${ENV}_STATE_DIR`], own.OTHER], [at("into/state"), "of the run"]);
});

test("the Python that is named is found on the PATH that is given, before the run's folders are left out", () => {
  const opened = tempDir("bridge-opened-");
  const ofRun = tempDir("bridge-run-");
  for (const folder of [opened, ofRun]) writeFileSync(join(folder, "bridge-python"), "#!/bin/sh\n", { mode: 0o755 });
  const name = `${ENV}_PYTHON`;
  const before = process.cwd();
  process.chdir(opened);
  try {
    withEnv({ PATH: `.:${ofRun}:/usr/bin`, [name]: "bridge-python" }, () =>
      assert.equal(endpoint.python(), join(ofRun, "bridge-python")),
    );
    withEnv({ PATH: ".:", [name]: "bridge-python" }, () => assert.equal(endpoint.python(), "bridge-python"));
    // The system's folders are /usr/bin, then /bin. Linux has sh in both, macOS only in /bin.
    const system = ["/usr/bin/sh", "/bin/sh"].find((path) => existsSync(path));
    withEnv({ PATH: ".:", [name]: "sh" }, () => assert.equal(endpoint.python(), system, "the system's folders"));
    withEnv({ [name]: "./bridge-python" }, () => assert.equal(endpoint.python(), join(process.cwd(), "bridge-python")));
    // The endpoint hands the variable on, from another folder and without the run's folders.
    const given = { HOME: opened, PATH: `${ofRun}:/usr/bin`, [`${ENV}_STATE_DIR`]: join(opened, "state") };
    const run = { PI_DELEGATED_RUN: "1", PI_DELEGATED_RUN_OWN_FOLDERS: ofRun };
    assert.equal(endpoint.startEnvironment({ ...given, [name]: "bridge-python" })[name], join(ofRun, "bridge-python"));
    assert.equal(endpoint.startEnvironment({ ...given, ...run, [name]: "bridge-python" })[name], undefined);
    assert.equal(endpoint.startEnvironment({ ...given, ...run, [name]: "./mine" })[name], join(process.cwd(), "mine"));
    assert.ok(!(name in endpoint.endpointEnvironment(given)));
  } finally {
    process.chdir(before);
  }
});

test("a relative entry among the run's folders counts for nothing", () => {
  const home = tempDir("bridge-home-");
  const handed = endpoint.startEnvironment({
    HOME: home,
    PATH: `${process.cwd()}:/usr/bin`,
    PI_DELEGATED_RUN: "1",
    PI_DELEGATED_RUN_OWN_FOLDERS: ".:",
    [`${ENV}_STATE_DIR`]: join(home, "state"),
  });
  assert.equal(handed.PATH, `${process.cwd()}:/usr/bin`);
});

test("an endpoint that an ordinary session starts gets all of its variables, but Python's", () => {
  const given = { HOME: "/elsewhere/home", PATH: "/usr/bin", TMPDIR: "/elsewhere", OTHER: "kept", PYTHONPATH: "lib" };
  assert.deepEqual(endpoint.startEnvironment(given), endpoint.endpointEnvironment(given));
  assert.equal(endpoint.startEnvironment(given).OTHER, "kept");
});

test("setup starts no program from the folder it is started in", () => {
  const opened = tempDir("bridge-opened-");
  const ran = join(tempDir("bridge-ran-"), "ran");
  mkdirSync(join(opened, "node_modules/.bin"), { recursive: true });
  for (const folder of [opened, join(opened, "node_modules/.bin")])
    for (const name of ["node", "dirname", "pi", "python3"]) {
      writeFileSync(join(folder, name), `#!/bin/sh\necho ${name} >> "${ran}"\nexit 1\n`);
      chmodSync(join(folder, name), 0o755);
    }
  const usual = `${dirname(process.execPath)}:/usr/bin:/bin`;
  for (const PATH of [`./node_modules/.bin:${usual}`, `:${usual}`, `${usual}:`]) {
    const env = { ...process.env, PATH };
    const result = spawnSync(join(root, "script/setup"), ["--help"], { cwd: opened, encoding: "utf8", env });
    assert.equal(existsSync(ran) ? readFileSync(ran, "utf8") : "", "", PATH);
    assert.equal(result.status, 0, result.stderr);
  }
});

test("setup hands its programs no variable that loads code from the folder it is started in", () => {
  const opened = tempDir("bridge-opened-");
  const bin = tempDir("bridge-node-");
  // Stands in for Node, which setup starts by name, and prints what every program setup starts is handed.
  writeFileSync(join(bin, "node"), "#!/bin/sh\nenv\n");
  chmodSync(join(bin, "node"), 0o755);
  const env = {
    NODE_OPTIONS: "--use-system-ca",
    NODE_PATH: ".",
    PATH: `.:${bin}::/usr/bin:/bin`,
    PYTHONPATH: ":/nonexistent",
    PYTHONPYCACHEPREFIX: "lib",
    PYTHON_ANY_NEW_NAME: "lib",
    [`${ENV}_PYTHON`]: "/a/chosen/python3",
  };
  const result = spawnSync(join(root, "script/setup"), ["--help"], { cwd: opened, encoding: "utf8", env });
  assert.equal(result.status, 0, result.stderr);
  const handed = result.stdout
    .split("\n")
    .filter((line) => /^(NODE_|PATH=|PYTHON)/.test(line) || line.startsWith(`${ENV}_`));
  assert.deepEqual(handed.sort(), [
    "NODE_OPTIONS=--use-system-ca",
    `PATH=${bin}:/usr/bin:/bin`,
    `${ENV}_PYTHON=/a/chosen/python3`,
  ]);
});

test("setup finds its own package when CDPATH names another folder", () => {
  // `cd` looks a relative path up in CDPATH first, and then prints where it went.
  const other = tempDir("bridge-cdpath-");
  mkdirSync(join(other, "script"));
  const env = { HOME: other, CDPATH: `${other}:.`, PATH: `${dirname(process.execPath)}:/usr/bin:/bin` };
  const result = spawnSync("script/setup", ["--help"], { cwd: root, encoding: "utf8", env });
  assert.equal(result.status, 0, result.stderr);
});
