# pi-claude-sub reference

Details about pi-claude-sub, called the bridge here, behind the README's "What to expect", for anyone who reads the bridge's figures from another program or wants to know exactly what it does. Paths under "the state folder" are relative to `$XDG_STATE_HOME/pi-claude-sub`, or `~/.local/state/pi-claude-sub`, or the folder `PI_CLAUDE_SUB_STATE_DIR` names.

## Usage figures

The bridge asks Claude Code for your plan's usage without sending a message, so the reading makes no model request. It publishes the figures in three places: the usage record, Pi's `subscription-usage` event, and the shared usage files.

The usage record and event include each limit your plan reports with a figure. When provider files already exist, a reading without a finite weekly percentage does not replace them. [For package authors](for-package-authors.md#shared-usage-files) describes the files.

The limits Claude Code reports and the bridge reads are checked against the code by `tests/unit/test_reference_tables.py`:

| Limit | Applies to | Claude Code's field |
|---|---|---|
| 5-hour window | Every model | `rate_limits.five_hour` |
| Weekly window | Every model | `rate_limits.seven_day` |
| Weekly Opus window | The Opus models | `rate_limits.seven_day_opus` |
| Weekly Sonnet window | The Sonnet models | `rate_limits.seven_day_sonnet` |
| A model's own weekly bucket | The models whose id names the bucket, such as an `Example` bucket for `claude-example-…` models | `rate_limits.model_scoped` |

Each limit carries its figure in `utilization` and its reset time in `resets_at`. A limit reported without a figure is left out everywhere, never shown blank. The 5-hour figure follows the shape Claude Code's Agent SDK declares for its usage answer. It has not yet been checked against an account whose plan has a 5-hour limit.

### The usage record

`endpoint/endpoint.py usage` prints the record as one JSON line. The bridge saves the latest one in `usage.json` in the state folder and reuses it while it is less than 3 minutes old. When a reading fails, the bridge keeps the last good figures, however old they are. The `subscription-usage` event marks figures more than 6 hours old as `stale`, and the status line still shows them.

| Field | Value |
|---|---|
| `schema` | `pi-claude-sub.usage.v1` |
| `provider` | `claude-sub` |
| `status` | `available`, or `unavailable` when the reading failed |
| `reason` | Why the reading is unavailable. Only with `unavailable` |
| `signIn` | `failed` when the reading is unavailable because of the sign-in. Absent otherwise |
| `loginEnded` | Claude Code's code for why the sign-in ended, such as `time_limit`. Only with `unavailable`, and only when Claude Code gives one |
| `observedAt` | When the reading was taken, in milliseconds since the epoch |
| `account` | The signed-in account's opaque hash, when identified. Omitted otherwise |
| `plan` | The plan Claude Code reports for the sign-in |
| `signInExpiresAt` | When the sign-in expires, as an ISO 8601 time in UTC. Omitted when the bridge cannot read the date, as on Linux |
| `extraUsage` | `true` when a request ran on usage credits, `false` when Claude Code refused them, until that limit resets. Absent when the bridge does not know |
| `rows` | One row per limit with a figure. See the next table |
| `pools` | The pools behind the [shared usage files](for-package-authors.md#shared-usage-files). See the pool table there |

Each row has these fields. The ids and scopes of the model families' own limits are checked against the code by `tests/unit/test_reference_tables.py`:

| Field | Value |
|---|---|
| `id` | `five-hour`, `weekly`, `weekly-opus`, `weekly-sonnet`, or `weekly-` and the bucket's name in lower case, with hyphens for spaces |
| `group` | `Claude` |
| `label` | `5 hours`, `Weekly`, or `Weekly (` and the scope `)` |
| `kind` | `allowance` |
| `windowMinutes` | `300` or `10080` |
| `usedPercent` | The share used, from 0 to 100 |
| `resetState` | `known` when Claude Code gave a reset time, else `unreported` |
| `resetAt` | Claude Code's reset time, or `null` |
| `models` | The model ids the limit applies to, or `null` for every model |
| `scope` | `Opus`, `Sonnet` or the bucket's name. Only on a model's own limit |

`extraUsage` comes from the rate-limit reports Claude Code sends during a session. A report that a request ran on usage credits sets it to `true`. A report that Claude Code refused usage credits sets it to `false`, whatever the reason, except `fetch_error`, which means Claude Code could not check. Refused does not mean turned off: Claude Code also refuses credits that are on, such as at a spend limit. Other reports say nothing about credits.

When a limit is first used up, `extraUsage` is absent until a request runs on credits or Claude Code refuses them. What a report showed holds until that limit's reset time, or for one hour when Claude Code gave none. The bridge saves it in `extra-usage.json` in the state folder.

### Account and reserve fields

The usage command adds `account` to the usage record and adds the fields below to each pool where it has a valid value. The TypeScript and Python writers copy the pool fields into `pi-subagent-sandbox.usage.v1` without changing the schema.

| Field | Format |
|---|---|
| `account` | A namespace of 1 to 32 lowercase letters, digits, or hyphens, a colon, and 32 lowercase hex digits |
| `scope` | The id of a model-scoped pool with `within`, in 1 to 64 letters, digits, periods, underscores, or hyphens |
| `plan` | The vendor's plan name, 1 to 64 characters |
| `computer` | The operating system's hostname, 1 to 128 characters |
| `reserve` | A valid [`usageReserve` table](settings.md#the-settings-file) |
| `signInExpiresAt` | When the sign-in expires, as an ISO 8601 time in UTC |

The account suffix is the first 32 hex digits of SHA-256. The input is UTF-8: `account.v1`, the namespace, and the vendor identifiers in order, joined by line feeds with no final line feed. The usage record and files carry only the resulting hash, not the identifiers.

Claude Code's local `~/.claude.json` provides `oauthAccount.accountUuid`, followed by `oauthAccount.organizationUuid` when present and valid. The bridge requires the member UUID and checks that the identifiers have not changed across the usage probe. It hashes them under `anthropic`. It does not hash the email address, display name, or token.

### Write usage files without Pi

`python3 endpoint/endpoint.py usage --write` reads and prints usage just as `usage` does, without a model request. It takes `usage.lock` in the state folder and also writes the shared usage files. The parent state folder is `$XDG_STATE_HOME/pi-subagent-sandbox` when `XDG_STATE_HOME` is an absolute path, else `~/.local/state/pi-subagent-sandbox`.

Neither writer creates the parent state folder. Both replace pool files atomically in `usage.d`. A reading with a weekly figure replaces the provider's old pools. A failed reading keeps those files. If there are none, the writer can publish a placeholder that names the subscription without a figure. A delegated `usage --write` prints one line and exits without probing usage, taking the lock, or writing files.

### Events and files for other packages

The `subscription-usage` event and the shared usage files are contracts with other packages: [For package authors](for-package-authors.md) describes both.

## Tool results

Claude Code saves a long tool result to a file and gives Claude the file's path and a preview of the first 2 KB. Claude then reads the file with a tool that Pi offers. On its own, Claude Code does this above 50,000 characters. Pi shortens the output of its shell and read tools to 51,200 bytes, so a result that Pi had just shortened could be cut a second time.

The bridge declares 60,000 characters for every tool, in the tool's `anthropic/maxResultSizeChars` metadata. What Pi has shortened reaches Claude whole, and a larger result still goes to a file. With session persistence off, the endpoint removes the file when the conversation's Claude Code process ends. When [`resumeSessions`](settings.md#the-settings-file) is `true`, large tool results stay on disk with the saved session under `~/.claude/projects/`.

## Calls that run together

Claude Code runs the tool calls of one step together only when each tool carries the annotation `readOnlyHint`. It runs every other call alone. The endpoint sets this annotation on Pi's `read`, `grep`, `find` and `ls`, and on the tools that [`parallelTools`](settings.md#the-settings-file) names, which is the shell by default. Here, the annotation decides only what runs together. Claude Code may call every tool that Pi offers and no other, with or without it.

The annotation is not part of what a saved session must match, so a change to `parallelTools` still lets Claude Code resume it.

## At a limit

When Claude Code refuses a request because a limit of your plan is used up, the bridge ends the turn with an error. Pi does not retry it. The message says which limit, when it resets if Claude Code says, what became of usage credits, and then Claude Code's own words with credentials removed. For example:

```text
Claude Code refused the request at the plan's 5-hour limit (quota exceeded); it resets Wednesday, November 11 at 5:00 PM EST. Usage credits were refused: no usage credits are left. Claude Code said: ...
```

When Claude Code would continue on paid usage credits instead, the bridge stops the request unless [`allowPaidCredits`](settings.md#the-settings-file) is `true`. It refuses a new request before Claude Code sees it, and it ends a running turn when Claude Code reports that a request ran on credits. The message names the limit, its reset time when known, and the setting. That error carries none of the fields below.

The error for a request that Claude Code refused also carries these fields:

| Field | Value |
|---|---|
| `limit` | Claude Code's code for the limit, or `null` when it named none |
| `limitName` | The limit in words. See the next table |
| `resetAt` | The reset time as an ISO 8601 UTC time, or `null` |
| `extraUsage` | `used` when the request was already running on usage credits, `refused` when credits were refused, `not-offered` when Claude Code reported neither |
| `extraUsageReason` | Claude Code's code for why credits were refused, or `null` |
| `extraUsageWords` | The bridge's description of that refusal reason, or `null` |

The next two tables give each code's words. They are the bridge's own tables, checked against the code by `tests/unit/test_reference_tables.py`.

| `limit` | `limitName` |
|---|---|
| `five_hour` | 5-hour limit |
| `seven_day` | weekly limit |
| `seven_day_opus` | weekly Opus limit |
| `seven_day_sonnet` | weekly Sonnet limit |
| `seven_day_overage_included` | weekly limit, usage credits included |
| `overage` | usage-credit limit |

| `extraUsageReason` | The message says |
|---|---|
| `overage_not_provisioned` | usage credits are not set up |
| `org_level_disabled` | the organization has turned usage credits off |
| `org_level_disabled_until` | usage credits stay refused until a reset time |
| `out_of_credits` | no usage credits are left |
| `seat_tier_level_disabled` | usage credits are turned off for this seat's tier |
| `member_level_disabled` | usage credits are turned off for this member |
| `seat_tier_zero_credit_limit` | this seat's tier has a usage-credit limit of zero |
| `group_zero_credit_limit` | this group has a usage-credit limit of zero |
| `member_zero_credit_limit` | this member has a usage-credit limit of zero |
| `org_service_level_disabled` | usage credits are turned off for the organization's service level |
| `no_limits_configured` | no usage-credit limit is set up |
| `fetch_error` | Claude Code could not fetch the usage-credit status |
| `unknown` | Claude Code gave no specific reason |

Each code's words say only what the code itself says. Claude Code sends `org_level_disabled_until` at an organization's, a group's or the person's own spend limit, and while usage is paused, so its words name no cause. The message then quotes Claude Code's own sentence, which does. A code that is not in these tables is quoted as Claude Code gave it, such as `a limit Claude Code calls "example_code"`. A field of Claude Code's report with the wrong JSON type is ignored.

## The model list

Pi lists each model by its id, under the provider `claude-sub`. In `/login`, the provider's name is Anthropic, and a status-line package can show that name beside the model. Pi's thinking levels map to Claude Code's effort levels. The bridge offers only the levels Claude Code reports for that model.

The bridge asks Claude Code for the model list when a session starts and every 1,800 seconds (30 minutes) after that, with no model request. `PI_CLAUDE_SUB_DISCOVERY_SECONDS` sets the interval in seconds. The bridge saves each list in the state folder. A Pi that [cannot open the login Keychain](#a-locked-login-keychain) skips these questions while it has a saved list.

When Pi refreshes its model list, as `/model` does, the bridge answers at once with the saved list and asks Claude Code again in the background. A list that differs replaces the saved one without a restart. When Claude Code cannot be asked, the saved list stays. Before a valid list is saved, Pi offers none of this bridge's models until a refresh saves one, while `endpoint/endpoint.py models` falls back to the line aliases Claude Code resolves to the newest release of each line.

Pi's catalog supplies prices and capabilities for models it knows. When a model is absent from the catalog, the bridge prices the model from the newest release of its line, at or below its version, that the catalog lists, and takes its context window and output limit from that same entry.

When `followNewestRelease` is on, a session starting with reason `startup` or `new` on one of this bridge's models switches to the newest undated release of the same line that this provider currently registers, keeping the session's thinking level. Two ids belong to the same line when their words match in the same order and only their numeric version segments differ. A dated snapshot never replaces an undated id, and an alias never replaces a versioned id.

Delegated runs, command lines with `--model`, `--models`, or `--provider`, `resume`, `fork`, or `reload` starts, and sessions that already hold a conversation or a parent session never switch. Pi starts a session resumed or continued from the command line with reason `startup`, so the conversation check covers those. Each change from one release to another shows a one-time notice, recorded in `startup-switches.json` in the state folder, and only a session with an interface shows and records it.

## The endpoint

The endpoint is a local server between Pi and Claude Code. It listens on `127.0.0.1:18766` and serves every Pi window.

It accepts connections only from this computer. It refuses model requests and commands that come from a web page, and a web page cannot read its other answers. It has no password. Any program or user account on the computer can read its status and send model requests that use your Claude plan.

### When it starts and stops

When a session starts, each Pi window that may own the endpoint starts it in the background, whatever model is selected, and asks it to keep running while that window's Pi process runs. Pi does not wait for the endpoint, and a start that fails shows nothing until a request fails. So a delegated run finds the endpoint while a Pi window is open, also one that uses another provider's model.

Without the background service, the endpoint exits after 10 minutes in which no Pi window held it, it held no conversation and it served no request. It holds a conversation while that conversation's Pi session is open. Every 30 seconds it checks that each holding window's Pi process still runs, so a window that crashes or is killed stops holding it without sending anything.

The windows that hold it are listed in `holders.json` in the state folder. If the endpoint cannot write that file, it still keeps running for the window, and it writes the file again at the next hold or the next check. An endpoint that replaces another, after an update, reads that file when it starts, so every window still open holds the new endpoint.

`script/setup --help` prints usage without contacting the endpoint or running npm. Invalid arguments print usage and exit with code 2 before setup makes changes.

Setup leaves a running endpoint alone when its protocol, state folder, package folder, code and idle-exit timeout match. This checkout's background service never exits when idle, so it matches with an idle-exit timeout of 0. Without a background service that launchd has loaded, setup asks an endpoint to exit only if it writes the current state folder or the old `~/.local/state` folder after an `XDG_STATE_HOME` change. It leaves other homes alone. If the endpoint names no state folder, or is this home's and has no usable instance id, setup reports that it cannot be identified safely and changes nothing.

In a clone, setup runs `npm ci` only when `node_modules` does not hold what `package-lock.json` pins for run time. It reads npm's own record of what it installed, `node_modules/.package-lock.json`, and each runtime package's `package.json`, and compares them with the lock. A package in npm's record that the lock does not pin is a difference too. Packages that only development needs may stay.

npm leaves `package-lock.json` out of an npm install, so setup never runs `npm ci` there. It compares the installed packages with the exact versions in `package.json` instead. When a package is missing or has another version, setup stops and says to install pi-claude-sub again.

`npm ci` empties `node_modules` before it fills it again, and the endpoint loads its packages from there. So before it runs, setup asks this checkout's endpoint on the port to finish its open turns and exit, without starting anything, and waits as long as the turns take. It holds the endpoint's start lock until `npm ci` ends, so no Pi window starts an endpoint meanwhile.

When this checkout's background service is loaded as setup would write it, setup removes it first, as `--revert-service` does, and loads it again after `npm ci`, even when `npm ci` fails. The service's file holds `PATH`, `LANG` and `TMPDIR` of the shell that installed it. Setup ignores a difference in these three and puts the same file back.

Setup stops instead, and changes nothing, when that service was loaded with any other difference, such as another port. It also stops when this checkout's endpoint on the port says it runs as a background service that setup did not find, when the program on the port does not answer, or when another process runs a file from this checkout's `endpoint/` folder. Its message says what to do.

When that compatible endpoint exits within the 10 seconds setup waits, and Pi windows held it, setup starts the new version through the extension's own start path, as `script/setup --start-endpoint` does. Setup reads the old endpoint's `holders.json` after it exits and holds the new endpoint for each window listed there, as the window does when its session starts. A window that uses another provider sends no request, and a delegated run never starts an endpoint, so without this step neither would find one.

When the old endpoint is still finishing open turns after those 10 seconds, and runs from the package folder setup updates on the state folder setup uses, setup asks it once more to exit, marked as an update. When Pi windows held it, setup says that it starts the new version when its turns end. When its last open turn ends and windows still hold it, the old endpoint writes them to `holders.json`, runs `script/setup --start-endpoint` and exits. What the start prints, including why it failed, goes to `endpoint.log` in the state folder.

Each endpoint creates a random instance id at startup and reports it on `/status`. Pi and setup put that id in the path of each drain, hold, conversation-control and Pi model request. An endpoint rejects a request naming another instance before acting. Direct Anthropic-format clients can still send unmarked requests to `/v1/messages`. The endpoint cannot tell when such a client is done, so it closes their conversations after 30 minutes without a request.

Each open conversation holds a few files. At its start, the endpoint lets itself open as many as the system allows, up to 1,048,575, and its log names that number. The programs that the endpoint starts inherit it, and some of them fail or never finish when the number has no end.

Setup reads the endpoint again before a marked drain. After the old instance confirms its drain, setup can finish if the replacement already runs the intended code and options. It sends the replacement no drain or mark. If another endpoint takes over or the old instance does not confirm its drain, setup stops. During uninstall it keeps the state folder, though earlier uninstall steps may have completed.

An endpoint that only a Pi window asked to exit starts nothing. `script/setup --uninstall` takes back an update's mark. An endpoint from another package folder or on another state folder is not marked: if it exits after setup's wait, the next request starts the new version.

A start that setup makes and an uninstall never overlap. Each start takes the lock of its state folder before it checks that the package is installed in Pi, and keeps it until the endpoint answers. Uninstall takes the lock of each state folder it removes before its first change, and keeps them to its last. When uninstall finds a lock held, it changes nothing and says that the endpoint is starting. Each lock is the folder `<state folder>.lock`.

In a clone, uninstall removes the package from Pi before it deletes any files. In an npm install, uninstall removes the package from Pi last, because that deletes the folder setup runs from. A start that runs after uninstall finds no installed package, so it starts nothing and leaves nothing behind.

When no endpoint answers and `holders.json` still lists windows, as after a start that failed, `script/setup` starts the new version and holds it for those windows in the same way. When those windows still run, `script/setup --check` reports that no endpoint runs for them and names the endpoint's log.

The bridge ends a conversation's Claude Code process when you switch to a model outside this bridge, compact, close the session, or quit Pi. A switch counts when the model you leave is one of this bridge's or a router's model that sent the conversation to this bridge. When you switch between this bridge's models, the next request replaces the process. When Pi ends without saying so, for example after Ctrl-C in a headless run, the endpoint ends the process within about a minute.

The endpoint reserves a private directory under `~/.claude/projects/` for each non-persisted bridge session that offers tools. Claude Code writes [tool results that are too long](#tool-results) there even when session persistence is off. After Claude Code stops, the endpoint removes the directory it created, even if the worker and Claude Code were killed.

If Claude Code still holds the directory open when the session closes, cleanup waits for it in the background. At startup, an endpoint removes abandoned directories that carry the bridge's marker. It skips directories still held open by a running endpoint, worker, or Claude Code process. A later startup can remove a skipped directory after those processes stop. The endpoint does not remove unmarked project directories or change Claude Code's settings or sign-in.

A Pi window uses a running endpoint only when the endpoint writes the same state folder, runs from the same package folder, and started from the same `bridge.json`, `package.json`, `package-lock.json`, `messages.json` and `endpoint/` files as are on disk now. A window makes this check when a session starts and before each request.

An endpoint also records at startup whether it started in a session with a locked login Keychain. On `/status`, `keychain_locked` is `true` when macOS would not open the login Keychain in that session, as over SSH, and no sign-in file was usable. A `false` reading does not show that Claude Code is signed in or that the Keychain was open. An endpoint with a usable sign-in file, or on a Mac with no login Keychain, reports `false` too.

A Pi starting a new conversation does not use an endpoint that reports `true`. It asks that endpoint to drain, as it does an endpoint with older code. A conversation in progress stays on the endpoint that holds its session, and a delegated run uses the endpoint it finds, even when that endpoint reports `true`. [Start the endpoint](#start-the-endpoint) says which session a new endpoint runs in.

An endpoint on a different state folder, or one that reports no state folder, is left running. The error names the port setting. For a compatible endpoint with older code on the same state folder, the window asks it to finish its open turns and exit, then starts its own.

An endpoint without a usable instance id cannot be controlled safely. Pi and setup leave it alone rather than sending an unguarded request. Close the Pi windows using it, wait for it to stop, then try again. With the default idle time, it exits after 10 minutes without a window, conversation or request. An endpoint started with idle exit disabled does not exit on its own.

A conversation can keep its native session through an update that changes files. During a drain with `release_port: true`, the old endpoint moves its open turns to a private loopback port, records the private port in a `0600` file under `draining/` in the state folder, and frees the bridge's port at once. The new endpoint serves new turns on the bridge's port and forwards open conversations' tool results, cancels, heartbeats, and instance-bound requests to the old endpoint.

The old endpoint exits after its last turn, with no time limit. If it cannot open or record the private port, it keeps the bridge's port until its open turns finish.

Pi asks the endpoint's `/status` before each use and gives each request 0.8 seconds. When no answer comes within Pi's 15-second start limit, the error counts the unanswered requests by what each got: no answer in time, a reset or a closed connection. It also gives the longest time Pi's own event loop was held up meanwhile. A long hold-up points at the Pi, which could not read an answer in time; short hold-ups point at the endpoint.

The log line that says what the endpoint is `listening on` ends with its scheduling priority, as `ps` reports it at that moment. macOS moves a process's priority with load, so a later reading can differ. On macOS an endpoint a Pi window started runs at 31. One started under a launchd job with no `ProcessType` runs at 20, and under load it can leave `/status` unanswered for many seconds. When a `/status` answer comes after its client gave up, the log gets one line with how long the answer took and how many sessions and threads the endpoint had.

### Resuming saved sessions

When `resumeSessions` is `true` in `pi-claude-sub.json`, every bound conversation outside a delegated run (`pi -p` included) runs Claude Code with `persistSession: true`, an explicit UUID `sessionId`, and the shared private working folder `session-cwd/` in the state folder. Claude Code writes its transcript and large tool results under `~/.claude/projects/` and the endpoint leaves that directory intact. Delegated runs (`PI_DELEGATED_RUN=1` or `x-pi-delegated: 1`) and one-shot requests never persist or resume sessions.

After each turn finishes cleanly (`end_turn`), the bridge writes an atomic `0600` note in `resumes/` under the state folder. The note holds only digests and identifiers: the Pi conversation id, Claude session id, last finished assistant message UUID (`resume_at`), normalized message count, SHA-256 digest of that prefix, model, selector, effort, thinking setting, system prompt digest, tool list digest, opaque Claude account id, Claude Code version, and working folder. No conversation text, system prompt, or tool schema is stored. Held tool calls and interrupted answers never update the note.

When a new Claude Code process starts for a bound conversation, it passes `resume` and `resumeSessionAt` with only the new user messages if every field in the note matches and Pi's history extends the noted prefix with user messages carrying no tool results. Any mismatch starts a fresh session without an error, including compaction, `/tree` branch changes, edited history, or a changed model, effort, thinking setting, system prompt, tool list, account, or Claude Code version. When the fresh turn finishes, it replaces the note with the new session.

Each Claude session id takes a non-blocking exclusive `flock` on `resumes/claude-<id>.lock` (`0600`) for the session's life. If two Pi windows open the same conversation at once, the second window cannot take that lock and starts its own fresh Claude session. If a process is killed and leaves the lock file behind, the operating system releases the `flock`, so the next process acquires it and resumes cleanly. At startup, the endpoint removes unlocked lock files that no current note names.

If a resumed Claude Code process fails or exits before sending any output to Pi, such as when `~/.claude/projects/` was deleted, the bridge falls back to a fresh session with Pi's full history in the same response without an error. Billing, authentication, usage-limit, thinking-required, cancellation, and post-output errors never fall back.

### Uninstall

`script/setup --uninstall` waits for the on-demand endpoint to exit before it deletes the state folder. If a turn is still running, or the endpoint changes or does not confirm the request, setup keeps the folder and reports what remains. Some earlier steps may already be done. Run it again when the turn ends.

If setup is starting the endpoint at that moment, uninstall changes nothing, says so and exits with an error. Run it again once the endpoint has started.

Uninstall leaves a background service that another copy of the package installed. If that service uses the same state folder, uninstall keeps the folder. To remove both, first run `script/setup --revert-service` in that other copy.

### The LaunchAgent

`script/setup --service` writes `~/Library/LaunchAgents/pi-claude-sub.endpoint.plist` with the label `pi-claude-sub.endpoint`. It runs `/usr/bin/python3` with the absolute path to `endpoint/endpoint.py`, then `serve --port <port> --state-dir <folder> --service`. The job's working directory is the package folder. It keeps the bridge's configured environment and sends stdout and stderr to `endpoint.log` in the state folder.

The plist sets `RunAtLoad` and `KeepAlive` to true, and `ProcessType` to `Interactive`. Without a `ProcessType`, launchd runs a job and every process it starts at a lower priority than a Pi window's, and a process cannot raise it. Under load, such an endpoint can stop answering for tens of seconds. `ExitTimeOut` comes from [`serviceExitTimeoutSeconds`](settings.md#background-service) and defaults to 86,400 seconds. An unchanged, loaded job stays as it is.

`--service`, `--revert-service` and `--uninstall` change the job one at a time. Each holds a lock, the folder `pi-claude-sub.endpoint.plist.lock` beside the plist, together with setup's lock beside the state folder, from before it reads anything until it ends. A second setup stops at once and changes nothing.

Before it changes anything, setup checks that the plist names this package folder, that the loaded job runs the program and arguments the plist names, and that only this package's endpoint holds the new port. Setup does not change a service that another checkout installed. A setup that refuses, or finds the service already as asked, leaves the disk as it was. It creates the state folder only once it starts to change the service. Then setup works in this order:

1. It asks the worker serving the old public address to drain, including any worker that takes its place. It also checks private workers it can verify belong to the loaded job. Setup reports the number of open turns it finds and waits up to `serviceExitTimeoutSeconds` for both public and private workers to finish their turns.
2. It unloads the old job with `launchctl bootout gui/<uid>/pi-claude-sub.endpoint`. That command can return before launchd has finished. So setup then waits until `launchctl print` no longer finds the job and the old endpoint stops answering on its port. This wait lasts up to `serviceExitTimeoutSeconds`. Setup counts only a clear answer from `launchctl print`: exit 0 means loaded, and launchd's code 113, "Could not find service", means not loaded. A launchctl that cannot run, is ended by a signal or exits with another code tells setup nothing, so setup stops and says so.
3. It waits, up to `serviceExitTimeoutSeconds` again, for any endpoint on the new port to give it up.
4. It writes the plist and loads it with `launchctl bootstrap gui/<uid> <plist>`.

`--service` succeeds when the requested plist is installed and `launchctl print` confirms the matching program and arguments with `KeepAlive` enabled. The worker might not be answering yet. Setup reports whether it verified readiness in the same check, without waiting for the worker. Run `script/setup --check` to check readiness again.

If the first wait ends with turns still open, or the second wait ends with the old job still loaded, setup leaves the old job loaded. If setup cannot load the replacement after unloading the old job, it removes the plist when no job is loaded. Pi then starts the endpoint on demand. Setup can leave an unloaded plist if it is killed before loading the new job. Run `script/setup --service` to load it.

While setup changes the service, it holds the endpoint's start lock. A Pi window that starts meanwhile waits for that lock, up to 15 seconds, and then uses the service setup loaded. `--revert-service` takes no start lock, because it leaves no service: a Pi window that starts during a removal starts its own endpoint.

The service does not exit when it is idle. Under `--service`, a supervisor process runs the endpoint as a worker. Every 60 seconds, the worker checks the digest of the endpoint code in this package folder. When the digest changes, or a drain request sets `release_port: true`, the worker moves its open turns to a private loopback port and frees the bridge's port. The supervisor starts a new worker at once, and the old worker exits after its last turn.

SIGTERM drains every worker and stops the service after the last worker exits. SIGINT or a second SIGTERM stops the service at once, without waiting for open turns.

While the service runs, it also refreshes plan usage every `usageRefreshSeconds` seconds (default 900, disabled with `0`). Each refresh takes `usage.lock` without blocking a reader already holding it, skips the probe when `usage.json` is still fresh, updates `usage.json` while keeping the last available reading on failure, and writes the shared usage files when the sandbox state folder exists. A service that started without login Keychain access skips background refreshes.

When a Pi process exits normally while it holds `usage.lock`, for example in the middle of its own usage read, it removes the lock. A lock left by a holder that no longer runs, such as a Pi that was killed, is stale: the next background refresh removes it and takes the lock on its first attempt.

The background refresh writes one line to `endpoint.log` in the state folder for each attempt. The line names one of these results:

- The reading it wrote.
- An unavailable reading, and whether the last available one was kept.
- A skip because `usage.json` is still fresh.
- A skip because another process holds `usage.lock`.
- A failure, with the exception's type.

A skip for a held lock names the process that holds it: its pid, its start time when the lock file records one, and its executable, never its arguments. When the bridge cannot read the executable, the line says whether the process has exited. When the lock file names no process, the line says its holder could not be read.

To see where each thread of a stuck endpoint waits, first check `endpoint.log`. Every start writes to the same log, so find the lines from the start of the endpoint that is running now. If they do not say `stack dumps on SIGUSR1 are on`, do not send the signal, because it stops the process.

When dumps are on, send SIGUSR1 to the endpoint's process. It appends the Python stacks of up to 100 threads, with up to 100 frames each, to `stacks.log` in the state folder and keeps running. `endpoint.log` then gets a line that names the file.

Dumps are on only when `stacks.log` is a regular file of this account with one name, opened without following a link. On macOS, its access control list must also allow no other account. The endpoint makes the file owner-only (`0600`).

The process's main thread writes the stacks. If that thread itself is stuck, nothing is written.

Uninstall leaves another checkout's service as it is. When that service writes the same state folder as this checkout, uninstall keeps the folder and says so, because the service keeps its log, holds, saved model list and usage there.

Unless it must reinstall `node_modules`, `script/setup` leaves a loaded LaunchAgent in place. It asks an outdated worker to drain only after it verifies the worker belongs to that job. The instance-specific request asks the worker to move its open turns to a private port. If the move fails, the worker keeps the public port until those turns finish. When this checkout's loaded LaunchAgent does not match the current shell's `XDG_STATE_HOME`, `script/setup` and `script/setup --check` print a note to rerun `script/setup --service`.

Setup reports current code only when the loaded program and arguments match this checkout's service configuration, the plist and `launchctl print` both show `KeepAlive` enabled, and the supervisor is running. A worker on the configured port must answer `/status` with this checkout, state folder, and code digest. The worker must be a child of that supervisor and must not be draining.

Ordinary setup makes this check again after sign-in. When the old worker has agreed to leave and nothing answers on the port yet, setup looks again for up to 15 seconds, the limit for a start. If readiness is unconfirmed, setup names the failed check and exits nonzero. Run `script/setup --check` to read the state again without asking a worker to drain. If the loaded job belongs to another checkout and uses a different port, ordinary setup uses the on-demand path for this checkout.

Another checkout's plist reserves its port, even if launchd has not loaded the job. Ordinary setup leaves the endpoint on that port alone and reports the conflict.

If launchd has not loaded this checkout's plist, setup reports that the job is not loaded and uses the on-demand path. If setup cannot read load status, it uses the on-demand path only when no plist is installed and the first status check does not identify a service worker. Before sending a drain on that path, setup checks what answers now. If a service worker answers, setup leaves it running and reports what it can verify about the service.

When the plist names this package folder and `launchctl print` shows the job loaded, Pi waits up to 15 seconds for the service instead of starting a second endpoint. A plist that launchd has not loaded runs nothing, so Pi starts an endpoint on demand. Pi runs `launchctl` in the background, so the window keeps working while it answers.

Pi counts only a clear answer, as setup does. If `launchctl` cannot run, is ended by a signal or exits with another code, Pi goes by the plist alone, and its error after the wait says that it could not check the job and why.

The check and the wait share Pi's 15-second start limit: a `launchctl` that has not answered when the limit runs out is stopped, and Pi asks the port once more. Pi can ask its own older endpoint to drain. A service running from another package folder is left alone. Set `PI_CLAUDE_SUB_PORT` to a different port for the other checkout.

### Endpoint messages

| Message | Meaning |
|---|---|
| `cannot be identified safely` | The endpoint has no usable instance id, or names no state folder. Close the Pi windows using it, wait for it to stop, then try again. |
| `did not answer ... (... unanswered status requests ...)` | No answer came within the startup wait. The counts say what the requests got, and the hold-up says whether Pi itself was too busy to read an answer. |
| `old endpoint did not exit within 15 s` | The startup wait ended before the old endpoint exited. Retry after its open turns finish. |
| `did not confirm that it would exit; check it before retrying` | The bridge could not confirm the drain; it does not know whether the endpoint acted on it. |
| `the endpoint did not confirm the request or changed during setup` | Setup stopped rather than controlling a replacement or claiming the drain succeeded. |
| `did not confirm that it would exit, so its state folder ... stays` | Uninstall could not confirm the drain and kept the state folder. |
| `could not open a private drain port` or `could not write the drain record` | During a drain with `release_port: true`, the old endpoint could not open a private loopback port or write its `0600` drain record under `draining/`. It keeps the bridge's port until its open turns finish. New turns wait until it frees the bridge's port. |

### Delegated runs

A Pi may own the endpoint, which means it may start it and take the lock files in the state folder, only when both of these hold:

- Its environment does not set `PI_DELEGATED_RUN=1`. A subagent launcher sets this variable on every run it starts.
- It can create the state folder, and every missing folder above it, when the folder is missing, and the system then reports the folder writable. The bridge asks the system with `access(2)`, which also reports a write that a sandbox refuses.

A delegated Pi checks only the package name, endpoint protocol, and instance id reported by `/status`. The state folder, checkout, and code digest can differ. A bound conversation keeps using a draining endpoint while it still holds that conversation's live session. Other requests wait up to 15 seconds for the replacement. A non-delegated Pi that cannot write the state folder still checks the full endpoint identity.

Neither kind of Pi takes a lock, starts a process, asks an endpoint to exit, holds the endpoint, or writes files:

- It offers the saved model list and never asks Claude Code for a new one.
- It shows the usage reading in `usage.json`, however old, and never takes a new reading.
- It writes no shared usage files.
- A delegated Pi also sends `x-pi-delegated: 1` on model requests, so the endpoint never saves or resumes a Claude session for it.

When no endpoint answers within 15 seconds, the request fails with one error, such as:

```text
no pi-claude-sub endpoint is running for this delegated run, and a delegated run (PI_DELEGATED_RUN=1) never starts or replaces one; start it with '/path/to/pi-claude-sub/script/setup' --start-endpoint
```

A Pi with an unwritable state folder gets an error naming that folder and the system's code, such as `EACCES`. If the endpoint writes another state folder, the error names the port setting. Both kinds of Pi wait up to 15 seconds for an endpoint that does not answer yet, also when nothing listens on the port. During an update, the port is closed for a moment between the old endpoint and the new one. A launcher can [fetch and copy the saved model list](for-package-authors.md#model-lists-for-delegated-runs) without access to the state folder.

### What the endpoint keeps of its start

Every session uses the same endpoint, and it can outlive the one that started it. So it starts in the package's folder, not in the folder Pi is opened in. A relative path in `PI_CLAUDE_SUB_PYTHON` or `TMPDIR` means that path from the folder you start Pi or `script/setup` in, also when the endpoint starts in the desktop session. A Python named without a `/` is looked up on the `PATH` of Pi or setup.

On macOS, the endpoint is its own responsible process. macOS otherwise counts a program as a part of the program that started it. When macOS cannot separate them, the endpoint starts anyway and writes this line to `endpoint.log`, with the reason:

```text
the endpoint counts as a part of the program that started it: <reason>
```

A Pi in a delegated run never starts an endpoint, but `script/setup` can start one there. That endpoint keeps only these variables: `HOME`, `PATH`, `LANG`, `USER`, `LOGNAME`, `SHELL`, `TMPDIR`, `PYTHONDONTWRITEBYTECODE`, `PI_CODING_AGENT_DIR`, an absolute `XDG_STATE_HOME`, and those that start with `PI_CLAUDE_SUB_`.

A launcher can name the folders that it removes after the run in `PI_DELEGATED_RUN_OWN_FOLDERS`, separated by `:`. Only absolute paths count there. A variable that names a place in them is left out. So is one whose path only leads through them, for example by a link. `PATH` and `PI_CLAUDE_SUB_SIGN_IN_FILES` lose just those entries. When every sign-in file went with the run, that variable is left out too, and the usual files count. A list that was given empty stays empty, and means no file.

Two variables get another value instead: `TMPDIR` becomes the temporary folder that macOS keeps for your account, and `PI_CODING_AGENT_DIR` becomes the folder in `PI_DELEGATED_REAL_PI_FOLDER`.

When `PI_CLAUDE_SUB_PYTHON` holds a bare name, the bridge looks for that program in the absolute entries of the run's `PATH`, also in those that lie in the run's folders. It does this before it takes those entries out of the endpoint's environment, so a Python in the run's folders still starts the endpoint. A sign-in file in those folders does not count when the bridge decides whether the endpoint has to start in the desktop session.

An endpoint whose state folder lies in the run's folders gets the same variables as in an ordinary session, also those of the run.

### Start the endpoint

`script/setup --start-endpoint` starts the endpoint through the extension's own start path, with the same port, state folder and settings: `PI_CLAUDE_SUB_PORT`, `PI_CLAUDE_SUB_STATE_DIR`, `XDG_STATE_HOME` and `PI_CLAUDE_SUB_PYTHON`. It ignores `PI_DELEGATED_RUN`. In a delegated run, the endpoint [keeps only some of the variables](#what-the-endpoint-keeps-of-its-start), unless its state folder goes with the run. It installs nothing. When the state folder holds no saved model list, it first asks Claude Code for one, with no model request, and saves it, because a delegated run offers only the saved list. If that fails, it prints a `note:` line and still starts the endpoint.

| Case | What it does | Exit code |
|---|---|---|
| The package is not installed in Pi, or `pi list` fails | Prints `stop:` and the reason to standard error. Starts nothing and leaves nothing behind | 1 |
| An uninstall or another start is running | Prints `stop:` and which one, with its process id, to standard error. Starts nothing and leaves nothing behind | 1 |
| This package's own endpoint answers | Prints `ok: ... was already running on port ... (process ...)` and returns at once | 0 |
| No endpoint runs, or a same-protocol endpoint with older code on the same state folder has no open sessions | Asks that endpoint to exit if needed, starts the endpoint, waits up to 15 seconds for it to answer, and prints `ok: ... answers on port ... (process ...)` | 0 |
| The running endpoint has no instance id | Leaves it alone and says to close the Pi windows using it, wait for it to stop and try again | 1 |
| It cannot start one | Prints `stop:` and the reason to standard error, for example a port another program holds, a state folder it cannot write, an endpoint still finishing its sessions, or a Python that cannot run | 1 |

A listener that does not answer may be a starting endpoint or another program. The start waits up to 15 seconds, then names the port without claiming which it is.

When a start ends, the only processes it started that may still run are the endpoint it returns and its launcher, when it has one. A small Python program, `endpoint/core/start_supervisor.py`, run with the system's `python3`, starts each endpoint process in a new process group and keeps that process as its own child until the start ends.

Until the program collects that child, the system cannot give its process id or group id to another process, so the start signals only the group it created. A failed start ends the group, waits until no member runs, and only then collects the child. A start that returns its endpoint lets the child go without signaling it. If the start and its cleanup fail separately, the error reports both and says that cleanup was not confirmed.

If the Pi or setup process running a start exits, the program still ends the group, and the start's lock stays held until it has. A process stuck in the kernel can delay this, and the lock stays held while it does. A Pi window's start works the same way.

An on-demand endpoint runs after the command returns. By default, it exits after 10 minutes without a holder, conversation, or request. If a LaunchAgent for this checkout is installed and loaded, the command waits for the service instead.

On macOS, an on-demand start runs the endpoint in your desktop session, launchd's `gui/<uid>` domain, only when all of these hold:

- Nothing answers on the port. An endpoint this Pi may not use has first been asked to drain and has stopped answering there. It can still be finishing held turns.
- This checkout's LaunchAgent is not loaded. When it is, the start waits for the service and loads no desktop job.
- No sign-in file is usable. [The sign-in check](#the-sign-in-check) says which files count, and one counts only when it is readable and not empty.
- macOS says the login Keychain is locked in the calling session, as over SSH.

In any other case, a start that has to launch a new endpoint launches it in the calling session. A Pi window's start and `script/setup --start-endpoint` choose the same way. A delegated Pi never starts an endpoint. `script/setup --start-endpoint` ignores the delegated-run marker, so it chooses this way in a delegated run too.

Each desktop start loads its own one-time launchd job, labeled `pi-claude-sub.endpoint.gui.<port>.` and a random suffix. Because each start has a new label, it never touches an earlier start's job, so an endpoint that is still finishing its turns is left to finish. The job removes itself when its endpoint exits. The endpoint logs to `endpoint.log` in the state folder and exits when idle, as any on-demand endpoint does.

The start never unlocks the Keychain and never falls back to running the endpoint in the locked session. When the desktop start fails, the start tries to remove the job it loaded, and no other. If it cannot confirm the removal, the error says so. The command prints `stop:` and the reason to standard error, and exits with code 1. In Pi, the reason is the error of the model turn that needed the endpoint. The reasons are these:

- launchd could not load the job or report on it. The message gives the reported cause and asks you to check that you are logged in at the Mac's desktop.
- The new endpoint reports that the login Keychain is locked in the desktop session too. The message asks you to unlock it there, and repeats no `launchctl` error.
- The endpoint exited before it answered. The message gives its exit status or the number of the signal that ended it. It does not quote `endpoint.log`, which is shared by all starts.
- The desktop job disappeared before the endpoint answered. No exit status was available.
- The endpoint did not answer within the start's 15-second limit. A reply that arrives later is not accepted.

When no model list is saved, the command runs the refresh described above in the calling session, before it starts the endpoint. That refresh can fail because Claude Code cannot read its sign-in there. The command then prints the `note:` line that [The sign-in check](#the-sign-in-check) describes and goes on to the start. The refresh's result does not decide where the endpoint runs. Only the conditions above do.

## The names it sends

The bridge starts Claude Code with two environment variables that say which program started it. Both always hold the bridge's own name, and nothing in your environment changes them.

| Variable | Value | What it is |
|---|---|---|
| `CLAUDE_AGENT_SDK_CLIENT_APP` | `pi-claude-sub/` and the version | The Agent SDK's documented way for an app to name itself. Claude Code adds it to its User-Agent |
| `CLAUDE_CODE_ENTRYPOINT` | `pi-claude-sub` | Claude Code's label for what started it. The Agent SDK sets `sdk-ts` when it is empty. Anthropic's list of environment variables does not include it |

[Other people have measured](https://github.com/anthropics/claude-code/issues/97074) the 5-hour limit filling faster with the label `sdk-ts` than in Claude Code itself. Some of them report that a tool's own name avoids this. Neither has been checked for this bridge.

## A locked login Keychain

A Pi that cannot open the login Keychain, as over SSH, uses the saved model list and the saved usage reading. It does not ask Claude Code for new ones, because Claude Code would ask the Keychain. macOS opens a password prompt that nobody can answer for each refused request, and bursts of them came before crashes of its Keychain service.

The background service refreshes the usage reading, by default every 15 minutes. The model list is refreshed by the next Pi that can open the Keychain, and by `script/setup` in such a session. The Pi window says once that it shows saved figures, also when the Keychain locks while Pi runs.

To find out, the bridge asks macOS for the Keychain's state, which opens no prompt. A Pi process keeps the answer for 10 minutes, also in a new conversation, and then asks again without a restart. So it can notice an unlocked Keychain up to 10 minutes late. The bridge asks Claude Code as usual when a sign-in file is usable, when nothing is saved yet, or when the setting [`askLockedKeychain`](settings.md#the-settings-file) is `true`.

## The sign-in check

On macOS, the bridge reads Claude Code's sign-in item in the login Keychain to learn when the sign-in expires and whether it has ended. That item also holds the sign-in's tokens. The bridge keeps only the date and the reason, and never saves, logs or sends a token.

`script/setup --check` reads your plan's usage through Claude Code, with no model request, to check the sign-in. When that reading fails, setup looks at the files `PI_CLAUDE_SUB_SIGN_IN_FILES` lists, if it is set. This bridge lists none by default. A file there that setup can read and that is not empty holds a sign-in Claude Code reads without the Keychain, so `--check` does not ask about the Keychain.

It says Claude Code is not signed in to a subscription the bridge can use, or the sign-in in that file could not be used. It gives Claude Code's reason and says the Keychain is not needed for that sign-in. Setup cannot tell whether the sign-in in the file still works.

A missing, empty or unreadable file tells setup nothing. Then, when `~/Library/Keychains/login.keychain-db` exists, setup asks macOS for the Keychain's state to learn whether this session can open it:

| macOS answers | `--check` says |
|---|---|
| The Keychain is open | Claude Code is not signed in to a subscription the bridge can use, with Claude Code's reason |
| The Keychain is locked | The sign-in could not be read because the login Keychain is locked in this session, as over SSH. It does not mean Claude Code is signed out |
| Anything else | Claude Code is not signed in, or its sign-in could not be read from the login Keychain, with the answer |

The last two also say that a check run in a desktop session of the signed-in user will tell. Without a login Keychain file, setup does not ask.

Without a terminal, as when an install runs setup over SSH, the locked case is a note and fails nothing, since it says nothing about the sign-in. Every other check still decides the result. In a terminal it still fails the check.

When `script/setup` or `script/setup --start-endpoint` cannot refresh the model list, the note gives the error the refresh reported. When the same steps find no such file and a locked Keychain, the note adds that Claude Code's sign-in could not be read in this session, so that may be the cause, and names `script/setup --check`.

## Files

### The state folder

The state folder holds these files:

| Name | What it holds |
|---|---|
| `endpoint.log` | The endpoint's log |
| `stacks.log` | Python stacks, for finding out why an endpoint is stuck |
| `receipts/` | One record for each session |
| `catalog/` | The saved model list, and the details of each model that Pi registered |
| `usage.json` | The latest usage reading |
| `extra-usage.json`, `overage.json` | What Claude Code last reported about usage credits |
| `paid-use.json` | The used-up plan limits that would make requests run on usage credits, and when each resets |
| `thinking-required.json` | The models that refuse to run without thinking |
| `holders.json` | The Pi windows that keep the endpoint running |
| `startup-switches.json` | The model changes already announced |
| `draining/` | The private ports of endpoints that are finishing their last turns |
| `resumes/` | Digest-only resume notes and per-session `flock` locks when `resumeSessions` is on |
| `session-cwd/` | Shared private working folder (`0700`) for persisted Claude Code sessions |
| `endpoint.lock`, `usage.lock`, `paid-use.lock` | Locks that stop two processes from doing the same work |

If you set `XDG_STATE_HOME` after the bridge has used `~/.local/state/pi-claude-sub`, the bridge uses the new folder and leaves the old one as it was. It fills the new folder with a fresh model list and usage reading. `script/setup --uninstall` removes both folders.

### The scratch folder

Each conversation has a private scratch folder under `$TMPDIR/pi-claude-sub/`. It holds Claude Code's working folder when session persistence is off. Persisted sessions (`resumeSessions: true`) use `session-cwd/` in the state folder instead. The bridge deletes the scratch folder when the conversation's Claude Code process ends, and keeps nothing from it.

The tool server's socket sits in a private `bcs-*` folder under `/tmp`, such as `/tmp/bcs-1a2b3c4d/s`, or under the folder that `--socket-root` names. That keeps the socket path within the 104 bytes macOS allows, however long `TMPDIR` is. Each folder holds an `owner.json` file at mode `0600` with the endpoint's process ID, start time and package name. The bridge removes the folder with its scratch folder.

At startup, an endpoint also removes your leftover `bcs-*` folders whose endpoint has exited. It leaves the folder of an endpoint that is still running, and a folder without `owner.json` that still holds the socket `s`. A folder with neither `owner.json` nor the socket `s` goes only once it is at least 60 seconds old, so a folder that another endpoint is still setting up stays.

## Settings

[Settings](settings.md) lists the settings file's keys and the environment variables.

## Compare the bridge with Claude Code

`script/bench` is a maintainer tool, not part of the installed bridge. It runs one task twice, once in Claude Code on its own and once through Pi with the bridge, and reports tokens, time and tool calls for each. It makes real model requests, which count against your plan. It writes its reports to a `pi-claude-sub-bench` folder in the current folder, or to the folder `--out` names. Run `script/bench --help` for the tasks and options.
