# pi-claude-sub settings

pi-claude-sub, called the bridge here, works without any changes to its settings. This page lists what you can change: the settings file's keys and the environment variables.

## The settings file

The settings file is `pi-claude-sub.json` in Pi's agent folder: `~/.pi/agent`, or the folder `PI_CODING_AGENT_DIR` names. It holds one JSON object:

| Key | Default | What it changes |
|---|---|---|
| `docsTrim` | `true` | Shorter prompts. With `true`, Pi's system prompt for this bridge's models leaves out the section that lists Pi's own documentation files. With `false`, Pi sends that section |
| `followNewestRelease` | `true` | With `true`, a new session whose starting model belongs to this bridge switches to the newest undated release of the same line that this bridge currently offers, keeping your thinking level. With `false`, the session stays on the saved model |
| `allowPaidCredits` | `false` | With `false`, requests stop when your plan is used up and Claude Code would continue on paid usage credits. With `true`, they continue, and Anthropic bills the credits on top of your plan |
| `usageReserve` | absent | Reserve percentages to include with each usage pool |
| `usageRefreshSeconds` | `900` | Seconds between background usage refreshes while the background service runs. Accepts non-negative integers; `0` disables background refresh |
| `loginExpiryWarnDays` | `7` | Days before your sign-in expires to warn in `script/setup --check` and the status line. Accepts non-negative integers; `0` disables the warning |
| `systemCertificates` | `true` | With `true`, Claude Code trusts its own list of certificate authorities and the ones your system trusts. With `false`, it uses only its own list and does not search the macOS Keychain for certificates when it starts |
| `askLockedKeychain` | `false` | With `false`, a Pi that cannot open the macOS login Keychain, as over SSH, uses the saved model list and plan usage and does not ask Claude Code for new ones. With `true`, it asks each time, and macOS opens a password prompt that nobody can answer for each refused request |
| `parallelTools` | `["bash"]` | Pi's tools whose calls Claude may run at the same time, besides `read`, `grep`, `find` and `ls`, which always can. Calls to every other tool, such as `edit`, run one at a time |
| `resumeSessions` | `false` | With `false`, Claude Code saves no transcripts and each new process starts fresh from Pi's history. With `true`, the bridge lets Claude Code save every bound conversation outside a delegated run (`pi -p` included) and resumes a saved session in a new process when the conversation, account, Claude Code version, model, controls, system prompt, tools, and history prefix all match |
| `serviceExitTimeoutSeconds` | `86400` | Seconds setup waits for the job's turns before unload, including turns on verified private workers. Also the grace period launchd gives all the job's workers during unload. Accepts integers from 1 to 2,147,483,647 |

Setup asks nothing. When the file is missing or its `docsTrim` is not `true` or `false`, setup saves the default, and on later runs it keeps the value in the file. Setup changes only `docsTrim` and keeps every other key. Two options change what it saves:

- `script/setup --answers FILE` saves the `docsTrim` value in `FILE`, a JSON object such as `{"docsTrim": false}`.
- `script/setup --reconfigure` saves the default again, or the value in `FILE` when `--answers FILE` is also given.

A change to the file takes effect at these times:

- `docsTrim`: with the next prompt you send. `PI_CLAUDE_SUB_DOCS_TRIM` overrides it.
- `followNewestRelease`: when the next session starts.
- `allowPaidCredits`: with the next request.
- `askLockedKeychain`: with the next model list or usage reading.
- `systemCertificates`: with the next conversation. A running one keeps what it started with.
- `parallelTools`: with the next conversation. A running one keeps what it started with.
- `resumeSessions`: when the next new Claude Code process starts, and when the next turn finishes.
- `usageReserve` and `loginExpiryWarnDays`: with the next usage reading.
- `usageRefreshSeconds`: at the background service's next refresh.
- `serviceExitTimeoutSeconds`: when you run `script/setup --service` again.

`allowPaidCredits` decides what happens after a plan limit is used up on an account that has usage credits turned on. Having credits turned on changes nothing while your plan has allowance left. The stop covers only the models that the used-up limit covers. It ends when the limit resets, or earlier when a usage reading shows allowance left. Any value other than `true` counts as `false`, and `script/setup --check` reports a value that is neither.

Claude Code reports credit use only after a request, so one request can be charged before the bridge stops. Requests that are already running at that moment can be charged too. To rule out every charge, turn usage credits off in your Claude account.

`systemCertificates` can stop a rare hang on a Mac. When Claude Code starts, it asks macOS for the system's certificates. If the Keychain holds a smart card or a key in the Secure Enclave, macOS can leave that question unanswered, and Claude Code then waits until `PI_CLAUDE_SUB_SILENCE_SECONDS` ends the turn. We saw this when many runs started at the same moment. Set the value to `false` to avoid it. Keep `true` when your company or a proxy adds its own certificate to your system, because requests would fail without it. Any value other than `false` counts as `true`.

`parallelTools` lets Claude start several independent calls in one step and wait only for the slowest. Your list replaces the default, so keep `bash` in it when you add a tool: `{"parallelTools": ["bash", "web_search"]}`. Add only tools whose calls don't get in each other's way, such as searches. With `[]`, shell commands run one at a time again. When one of several commands fails, the others still finish. If the value is not a list of names, the default applies and `script/setup --check` reports it.

`resumeSessions` keeps Claude's prompt cache warm across worker and endpoint restarts. Any value other than `true` counts as `false`. With `true`, every bound conversation outside a delegated run (`pi -p` included) lets Claude Code save session transcripts under `~/.claude/projects/` and saves a digest-only note under `resumes/` in the state folder. Delegated runs (`PI_DELEGATED_RUN=1`) and one-shot requests never save or resume sessions. See [Resuming saved sessions](reference.md#resuming-saved-sessions) for the matching rule and fallback behavior.

`usageReserve` tells other packages how much of your plan to leave unused. The bridge passes it on with each usage reading and does not enforce it. The value is a non-empty list of rows. Each row has a unique positive integer `seconds` and a `percent` from 0 to 100. For example, `{"usageReserve": [{"seconds": 3600, "percent": 20}]}` asks other packages to leave 20 percent for the last hour. The bridge omits an invalid table, and `script/setup --check` reports it.

`usageRefreshSeconds` sets how often the background service reads plan usage while idle, so `usage.json` and the shared usage files stay current when no Pi window is open. Set it to `0` to turn off background refreshes. If the value is not a non-negative integer, the service uses the default of 900 seconds and `script/setup --check` reports the error.

`loginExpiryWarnDays` sets how many days before your sign-in expires `script/setup --check` and the bridge's own status line warn you to sign in again. The bridge reads that date from the macOS Keychain, so there is no warning on Linux. Set it to `0` to turn off the warning. If the value is not a non-negative integer, the bridge uses the default of 7 days and `script/setup --check` prints a note without blocking setup.

`followNewestRelease` switches a new session to the newest undated release of the same model line that this bridge currently registers, keeping your thinking level. It skips delegated runs (`PI_DELEGATED_RUN=1`), sessions started with `--model`, `--models`, or `--provider`, `resume`, `fork`, and `reload` starts, and sessions that already hold a conversation or come from a parent session, which covers sessions resumed or continued from the command line. Each change from one release to another shows a one-time notice, remembered in `startup-switches.json` in the state folder. A run with no interface switches without showing or recording the notice.

## Background service

The background service needs macOS. On Linux, Pi starts the endpoint when it needs it.

The service is off by default. After installing the bridge, run `script/setup --service` in the same checkout to keep the endpoint up when no Pi window is open. Run it again to apply new port, state folder, or environment settings. This command succeeds even if the worker has not answered yet. Setup verifies the requested plist, the job in launchd, and `KeepAlive` in both.

`script/setup --check` reports whether the background job is installed and loaded and whether its worker is answering with this checkout's code. It exits nonzero if it cannot confirm readiness for this checkout's loaded job. The check does not ask a worker to drain or wait for a replacement.

To change the stop timeout, edit `serviceExitTimeoutSeconds` and run `script/setup --service` again. Before unloading a job, setup waits for turns on the public port and on private ports it can verify belong to that job. Both share the same wait. If they do not finish in time, setup leaves the job loaded.

During unload, including `script/setup --revert-service`, launchd gives all the job's workers the stop timeout set when the job was installed. Launchd cuts off any turn still running when that grace period ends. Setup uses the current setting to wait for launchd to finish the unload and for the old endpoint to leave its public port.

Only one setup changes the service at a time; a second one stops at once and changes nothing. If setup fails after it has unloaded the old service, it also removes the plist, so the next Pi window starts an on-demand endpoint. If setup is killed at that point, the plist stays without a loaded service, and Pi starts on-demand endpoints too. Run `script/setup --service` again once the cause is fixed.

When an update changes `package-lock.json`, `script/setup` reinstalls `node_modules`. The service's endpoint loads its packages from there, so setup lets its open turns finish, removes the service, reinstalls, and loads the service again. The service keeps the `PATH`, `LANG` and `TMPDIR` it was installed with. When the loaded service differs in anything else from what setup would write, setup stops instead. Then run `script/setup --revert-service`, `script/setup`, and `script/setup --service`.

Run `script/setup --revert-service` to remove the service without changing the rest of the install. The next Pi window can start an on-demand endpoint again. To move the service to another checkout, remove it from the old checkout first. See the [LaunchAgent reference](reference.md#the-launchagent) for paths and timing.

## Environment variables

`PI_CLAUDE_SUB_STATE_DIR`, `PI_CLAUDE_SUB_CATALOG_DIR`, `PI_CLAUDE_SUB_PYTHON`, `PI_CLAUDE_SUB_SECURITY` and `PI_CLAUDE_SUB_SIGN_IN_FILES` accept a relative path, which means that path from the folder you start Pi or `script/setup` in. A program name without a `/`, such as `python3`, is looked up on `PATH` instead. `PI_CLAUDE_SUB_CLAUDE` must be an absolute path, as its row says, and the bridge ignores a relative `XDG_STATE_HOME`.

The bridge looks for `claude`, `node` and `python3` only in the absolute entries of `PATH`. A relative or an empty entry leads into the folder you open in Pi, which must not choose the program. For the same reason, the bridge and `script/setup` ignore `PYTHONPATH` and every other variable whose name begins with `PYTHON`, and setup ignores `NODE_PATH`. `NODE_OPTIONS` applies to setup, as it does to Pi.

The bridge does not use `CLAUDE_CONFIG_DIR`. It always uses the Claude Code sign-in of your home folder.

| Variable | Default | What it changes |
|---|---|---|
| `PI_CLAUDE_SUB_CLAUDE` | `claude` on `PATH`, then `~/.local/bin/claude` | The Claude Code program. When set, even to an empty value, it must be an absolute path to an executable file. Otherwise requests are refused with that reason, and no other Claude Code answers them |
| `PI_CLAUDE_SUB_PORT` | `18766` | The endpoint's port |
| `PI_CLAUDE_SUB_STATE_DIR` | `$XDG_STATE_HOME/pi-claude-sub` when `XDG_STATE_HOME` is an absolute path, else `~/.local/state/pi-claude-sub` | The state folder |
| `PI_CLAUDE_SUB_CATALOG_DIR` | `catalog` in the state folder | The folder for saved model lists |
| `PI_CLAUDE_SUB_EXIT_IDLE` | `600` | Seconds without a live holder, session or request before an endpoint started by Pi or setup exits. `0` disables idle exit |
| `PI_CLAUDE_SUB_SILENCE_SECONDS` | `900` | Seconds without CLI output during a running turn before the endpoint reports an error. `0` disables the check. Held tool calls and idle sessions are unaffected |
| `PI_CLAUDE_SUB_OWNER_WATCH_SECONDS` | `30` | Seconds between process-owner checks. This override is for tests; values below `0.1` use `0.1` |
| `PI_CLAUDE_SUB_USAGE_REFRESH_SECONDS` | `usageRefreshSeconds`, else `900` | Seconds between background service usage refreshes. This override is for tests; `0` disables background refresh |
| `PI_CLAUDE_SUB_PYTHON` | `/usr/bin/python3`, else `python3` on `PATH` | The Python that runs the on-demand endpoint and probes. The service always uses the system Python |
| `PI_CLAUDE_SUB_LAUNCH_AGENTS_DIR` | `~/Library/LaunchAgents` | LaunchAgent folder override for tests |
| `PI_CLAUDE_SUB_LAUNCHCTL` | `/bin/launchctl` | LaunchAgent command override for tests |
| `PI_CLAUDE_SUB_SECURITY` | unset | A program that replaces the bridge's own question whether this session can open the login Keychain, in `script/setup --check`, the endpoint, and the extension. It is called like `security show-keychain-info`. A name without a folder is looked up in the absolute folders of `PATH` only. It also replaces `/usr/bin/security`, which reads Claude Code's sign-in item there, to learn when the sign-in expires. The [reference page](reference.md#the-sign-in-check) says when |
| `PI_CLAUDE_SUB_SIGN_IN_FILES` | unset | The files, separated by `:`, where Claude Code keeps a sign-in it reads without the login Keychain. When set, it replaces the list under the `signInFiles` key of `bridge.json`. This package's `bridge.json` has no such key, so its list is empty. This variable is meant for tests. `script/setup --check`, the endpoint, and the extension read it. The [reference page](reference.md#the-sign-in-check) says how |
| `PI_CLAUDE_SUB_DISCOVERY_SECONDS` | `1800` | How often, in seconds, Pi asks Claude Code for the model list again while it runs |
| `PI_CLAUDE_SUB_DOCS_TRIM` | the settings file's `docsTrim`, else on | `1` or `0` turns shorter prompts on or off |
| `PI_DELEGATED_RUN` | unset | `1` marks a run a subagent launcher started: Pi uses a running endpoint and never starts one. The [reference page](reference.md#delegated-runs) says what else changes |
