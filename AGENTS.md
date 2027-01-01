# pi-claude-sub

A Pi extension (`extensions/`) and a local Python endpoint (`endpoint/`) that drives `claude`, through a Node worker on the Claude Agent SDK (`endpoint/claude_sdk_worker.mjs`), as a Pi model provider. `bridge.json` holds the package's values that the [shared core](#shared-core) reads. Its `mcpServer` is for connectors that name their MCP server from it; this connector names it `pi` (`MCP_SERVER` in `endpoint/claude_connector.py`), so Claude Code sees Pi's tools as `mcp__pi__<tool>`. Renaming it changes every tool name Claude Code sees.

## Writing

- README, CHANGELOG and docs are for people: use the `technical-writing` and `unslop` skills when installed.
- AGENTS.md, prompts and skills are for agents: use `writing-for-agents` when installed, and `skill-writing` too for a skill.
- One idea per paragraph, at most 100 words; detail goes on the reference page.
- Match the siblings of anything you add; name nothing that will go out of date.
- When behavior changes, rewrite the sentences that describe it, and check each against the code.

## How it fits together

- `extensions/index.ts` registers the provider, binds requests to Pi conversations, cancels, publishes usage, and writes shared usage files. Its header comment lists each job.
- `extensions/endpoint.ts` holds the endpoint's identity, lock files and one start path, `ensureEndpoint`. It imports nothing from Pi, so `script/setup --start-endpoint` uses the same path. Pi loads only `index.ts` from `extensions/`.
- `notOwner` permits ownership only when `PI_DELEGATED_RUN` is not `1` and the state folder exists and is writable. Call it before any new step that writes the state folder, takes a lock or starts a process.
- Start every endpoint command with `endpointEnvironment()`. It resolves shared configured paths, including the state folder, `PI_CLAUDE_SUB_CATALOG_DIR` and `PI_CODING_AGENT_DIR`, and passes absolute paths to the endpoint. Start the endpoint itself with `startEnvironment()`, which leaves out what goes with a delegated run, unless the state folder goes with it too. Other sessions can use the endpoint after the run.
- At `session_start`, a Pi that may own the endpoint runs `holdEndpointFor` in the background, whatever model is selected. It ensures the endpoint and sends its process identity to `POST /_pi/instance/<instance>/v1/hold`. Keep this fire-and-forget. A delegated Pi or one unable to write the state folder never starts, replaces or holds an endpoint.
- With a LaunchAgent for this checkout, let launchd start the endpoint. A service from another checkout is not ours to drain. A delegated Pi checks only package, protocol, and instance on `/status`; it never takes the start lock. Use `GET /v1/models` for a launcher that cannot read the saved catalog.
- Keep the two usage-file writers in step (`endpoint/core/usage_files.py` and `extensions/index.ts`). `endpoint.py usage --write` and the extension hold the same `usage.lock` when writing, and `tests/core/usage-write.test.mjs` compares the bytes.
- An `ignored: true` hold answer or an instance-confirmed `draining: true` answer takes no hold: ensure and send again. Reject an unconfirmed answer. A successful answer confirms the instance, `holders` and `recorded`; a 202 `recorded: false` needs no retry by Pi because the endpoint keeps the hold in memory and retries writing `holders.json`.
- The endpoint stays up while a holder's process is alive, as `owner_alive` reports at each owner check. `exit_when_idle` exits only after `--exit-idle` seconds with no live holder, no session and no request. During a drain, the endpoint ignores holds and finishes admitted turns, including held tool calls. Idle sessions cannot take new turns on that endpoint. Holders are kept in the state folder's `holders.json`, so a replacing endpoint inherits them.
- `endpoint/core/provider_core.py` is the endpoint: the session rule, held tool calls, receipts, the Pi-process watch, draining, and the `serve`, `models` and `usage` commands. Its docstring is the specification; read it before changing a session or request path.
- `endpoint/claude_connector.py` is everything specific to Claude Code: the worker's options and environment, the stream parse, the model list from Claude Code's init, usage rows and billing.
- `endpoint/claude_resume.py` holds the resume matching rule, atomic `0600` digest-only notes under `resumes/`, the shared `session-cwd/` folder, and per-Claude-session `flock` leases (`SessionLease`) behind the `resumeSessions` setting (off by default, always off for delegated runs and one-shot requests).
- `endpoint/claude_sdk_worker.mjs` refuses options that widen the native's isolation, checks the account and the tool server before the first message, and answers probes for the model list and usage.

- The endpoint reports a digest of its code on `/status` (`code_digest` in `endpoint/core/provider_core.py`, `codeDigest` in `extensions/endpoint.ts`, kept in agreement by `tests/core/endpoint-identity.test.mjs`). `CODE_FILES` in `endpoint/core/provider_core.py` and `codeFiles` in `extensions/endpoint.ts` both hold the same four root files (`bridge.json`, `package.json`, `package-lock.json`, and `messages.json`) plus every file under `endpoint/`. Keep every file the endpoint runs under `endpoint/`, or add it to both lists, so an update replaces a running endpoint.

Rules that keep the bridge safe to change:

- The native never pays with an API key. `native_env` replaces the whole environment, and the worker's `billingRefusal` runs before the first message. Keep both.
- Pi runs every tool. Claude Code's built-in tools stay off, and the only MCP server is the bridge's.
- Reading the model list and usage sends no message, so it makes no model request. Keep the probes message-free.
- Claude Code reads plan usage and its current model list only with nonessential traffic allowed, so the usage and model probes, which send no message, allow it. Model sessions keep it off, so Claude Code's own token counts match the requests Pi sees.

## Layout

- A person reads `README.md` to use the bridge, `docs/settings.md` for what they can change (the settings file and the environment variables), `docs/reference.md` for the detail (formats, ports, timings, paths and limits), and `docs/for-package-authors.md` to make another package work with it.
- Every test makes its temporary folders through `tests/core/temp_folders.py` or `tests/core/temp-dir.mjs`; `tests/core/test_temp_folders.py` fails on a direct call, and `script/test` fails a run that leaves anything in its TMPDIR.

The maintainers use one layout for all their repositories. This table lists where this one differs, and their layout check, which is not in this repository, reads it:

| Entry or check | Reason |
|---|---|
| `bridge.json` | Every value that belongs to this bridge (provider id, CLI, port, folder names, environment-variable prefix), read by the shared core that every bridge carries byte for byte. |
| `endpoint/` | The local Python endpoint that drives `claude` as a Pi model provider. |
| Shared core outside `lib/vendor/` | The maintained source copy stays in its runtime and test locations, listed by `CORE_PATHS` in `script/core-digest`. Each bridge runs without another's checkout. |
| `tests/` | The Python tests import one another as the package `tests` (`from tests.core.support import ...`). The usual folder is `test/`. |
| `tests/core/` | The shared core's tests, byte-identical in every bridge (`script/core-digest`). |

## Checks

Before committing, check the changed behavior with the smallest relevant test. For wording alone, check the edited passage. Run installed tests when the change depends on the installed program. Before merging, verify the required checks on the final commit. Let the standard checks reuse earlier passes where valid instead of repeating a full local suite or separate review solely because the commit ID changed.

The repository ships Python, TypeScript, JavaScript and shell, and supports macOS and Linux. CI runs the credential-free tests on Linux. Tests of launchd, the login Keychain, access control lists and Seatbelt need macOS. They report themselves skipped on Linux and run in the macOS job.

- `script/check` runs every language's tools. `script/test` sets up the run and hands over to the test pool (`script/test-pool`), which runs the jobs `script/test-plan.json` lists: the checks, each Python test class, each test of the slowest classes, and each Node test file. `script/test-pool` and `script/test-workers` are copies of files that the maintainers share between their repositories, so do not edit them here. Open an issue in this repository for a change they need. A failed job prints its output, which names each failed test. Rerun one alone with `script/test --only` and its job name, such as `tests.core.test_endpoint.OneShotTest`.
- After you add, remove or rename a Python test, run `script/test-plan-write`. It writes the plan's Python jobs from unittest's discovery, and `tests/unit/test_test_plan.py` fails until you do.
- Pool jobs run at the same time. Write each test to share nothing with another job: bind port 0, and make every folder through the temporary-folder helper.
- The endpoint runs on Python 3.9, the `python3` macOS provides, and uses only the standard library. Write nothing newer than 3.9: no `match`, no parenthesized `with`, no `X | Y` outside annotations. mypy checks against 3.10 and the macOS CI job runs the tests on the system `python3`.
- Tests come in three groups:
  1. `tests/core/` and `tests/unit/` are credential-free. A fake CLI and a fake connector (`tests/core/fake_cli.py`, `tests/core/fake_endpoint.py`) stand in for Claude Code, accounts and the network. `script/test` and CI run them.
  2. `tests/installed/` runs the installed `claude` with no model request. Run `script/test --installed` when the change affects installed behavior and after each `claude` update.
  3. Live runs use a real account and count against its plan. `script/bench` runs them. Neither `script/test` nor CI does.
- Run anything that needs Pi in a fixture home: set `PI_CODING_AGENT_DIR` to a temporary folder and `PI_CLAUDE_SUB_STATE_DIR` to another. When `script/setup` runs `npm ci --omit=dev`, it removes the development tools from the checkout. `script/test` puts them back.
- CI's jobs and when each runs are in `.github/workflows/check.yml`. Its macOS job runs only on a push to `main` or by hand, so test macOS-specific changes locally with `script/test --tests-only`.

## Shared core

A bridge is a package that lets Pi use one command-line program's subscription, as this one does for Claude Code. The maintainers keep others in separate repositories, and you need none of them to change this one. Every bridge carries the same core: everything under `endpoint/core/`, `extensions/` and `tests/core/`, plus `script/core-digest`, `script/node-check.cjs`, `script/setup` and `script/setup.mjs` (the list is `CORE_PATHS` in `script/core-digest`). `bridge.json` records the core's version and SHA-256 digest, and `tests/core/test_core_digest.py` fails when the files and the record disagree.

- Put a difference between bridges in `bridge.json` or a connector, never in a core file, and only where the program's wiring needs it.
- After you change a core file, raise `core.version` in `bridge.json` and run `script/core-digest --write`.
- In a pull request, say when a change touches the core. Maintainers copy it to the other bridges, so contributors change only this repository.
- This repository builds, tests, installs and runs without another bridge's checkout.

## What this repository depends on

Only the third-party software in `repo.json` `needs`. One relation with another package is not a dependency:

- **pi-subagent-sandbox.** Optional file contract only. When `$XDG_STATE_HOME/pi-subagent-sandbox` (or `~/.local/state/pi-subagent-sandbox`) already exists, the bridge writes `pi-subagent-sandbox.usage.v1` files into its `usage.d` subfolder. The bridge never creates the parent state folder and works the same without it.

## Displays and outputs

- A retry of Claude Code's request shows as a status-line notice about the running turn, not as running work of its own.
- `script/bench` is a maintainer tool, not part of the installed product. Its reports go to a `pi-claude-sub-bench` folder in the current folder, or to the folder `--out` names, so setup asks nothing about it.
