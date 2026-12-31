# pi-claude-sub

Use your Claude subscription in Pi. pi-claude-sub sends your requests through Claude Code, so they use the plan you already pay for.

Your plan's Claude models appear in Pi's model list. Pick one and work as usual, with the same tools, extensions and sessions.

Pi also has its own Claude sign-in, but Pi warns that using it is billed separately from your plan.

![Stock Pi with a Claude model. Claude has fixed a bug with Pi's edit tool and run the test, which prints ok. The status line at the bottom reads Anthropic: Week 93%.](docs/pi-on-a-claude-plan.png)

This is an independent project. Anthropic didn't make it and doesn't endorse it.

## What it needs

- macOS or Linux. Windows is not supported.
- [Pi](https://pi.dev) 1.5.0 or later.
- Node 22.19 or later. On Node 23, use 23.6 or later.
- Claude Code 2.1.319 or later, signed in with a Claude plan rather than an API key. Setup checks the sign-in but not the version, so run `claude --version` if you haven't updated lately.
- `python3` 3.9 or later. If your Mac has none, run `xcode-select --install`.
- Git, to clone the repository.

## Install

```sh
git clone https://github.com/benjamindubin/pi-claude-sub.git
cd pi-claude-sub
script/setup
```

Pi loads the package from this folder, so clone it somewhere you'll keep it. Setup asks no questions. It downloads what the package needs, adds it to Pi, reads your plan's model list and checks your sign-in. None of this uses your allowance. [Settings](docs/settings.md) lists what you can change.

When it works, setup ends with `Done. Start Pi, or run /reload in a running Pi, then pick a model with /model.` If something is missing, it names the problem and what to do.

To update, run `git pull` and then `script/setup` in the same folder. You can leave Pi open.

### Install from npm instead

```sh
pi install npm:pi-claude-sub
pi list
```

Then go to the folder that `pi list` shows under `npm:pi-claude-sub` and run `script/setup` there. To update, run `pi update npm:pi-claude-sub` and then `script/setup` again.

The npm install is a much larger download, because it includes a copy of Claude Code that the package never runs. A clone leaves that out.

## Use

Start `pi`, or run `/reload` if it's already open. Type `/model` and pick a model listed under `claude-sub`. From there, work the way you always do in Pi.

The status line at the bottom shows that you're on your plan and how much of it is left:

```text
Anthropic: Week 53%
```

The package adds this line to stock Pi. If another package draws the usage figures, you'll see them there instead.

If the models are missing or a request fails, run `script/setup --check` in the package folder. It says what's wrong and changes nothing.

### What to expect

- **New models.** Models that Claude Code adds to your plan appear in `/model` without an update. A new session also moves from an older release to the newest one in the same line. You can [turn that off](docs/settings.md).
- **Costs.** Pi shows what each answer would have cost through the API. That's only an estimate for comparison, because your requests use your plan. pi-claude-sub never gives Claude Code an API key. If Claude Code isn't signed in to a Claude plan, the request stops with an error.
- **At a limit.** The error names the limit and when it resets, if Claude Code reports them. If your account has usage credits, which Anthropic bills on top of your plan, pi-claude-sub stops before spending them. Claude Code reports credit use only after a request, so one request can still be charged. You can [choose to continue on credits](docs/settings.md).
- **What runs in the background.** Pi windows share a small local server, called the endpoint, that talks to Claude Code. Pi starts it when a window opens, and it stops [soon after the last one closes](docs/reference.md#when-it-starts-and-stops). On macOS you can [keep it running](docs/settings.md#background-service).
- **Resuming after restarts.** By default, Claude Code saves no conversation transcripts, and a restarted endpoint or Pi window replays Pi's history into a new Claude Code process. You can [turn on `resumeSessions`](docs/settings.md) so restarts reuse Claude's saved session instead.
- **Who can use it.** The endpoint accepts connections only from this computer, but it doesn't ask for a password. Any program or user account on the computer can send requests that use your plan, so don't run it on a computer you share with people you don't trust.
- **Shorter prompts.** By default, pi-claude-sub leaves Pi's list of its own documentation files out of the prompt for these models, which saves tokens. You can [turn that off](docs/settings.md) too.

### Setup commands

Run these in the package folder. pi-claude-sub adds no commands to Pi.

| Command or key | What it does |
|---|---|
| `script/setup` | Installs or updates the package |
| `script/setup --check` | Reports what works and what doesn't, without changing anything |
| `script/setup --uninstall` | Removes what setup installed |
| `script/setup --uninstall --keep-settings` | Removes what setup installed, and keeps your settings file |
| `script/setup --reconfigure` | Turns [shorter prompts](docs/settings.md#the-settings-file) back on, and leaves your other settings alone |
| `script/setup --answers FILE` | Turns shorter prompts on or off, as a JSON file says |
| `script/setup --service` | On macOS, keeps the endpoint running when Pi is closed |
| `script/setup --revert-service` | On macOS, undoes `--service` and [waits for open replies](docs/settings.md#background-service) |
| `script/setup --start-endpoint` | Starts the endpoint without opening Pi |
| `script/setup --node-check` | Says whether your Node version can run setup |
| `script/setup --help` | Lists these options |
| `python3 endpoint/endpoint.py models` | Prints the models your plan offers, as JSON |
| `python3 endpoint/endpoint.py usage` | Prints your plan usage, as JSON |
| `python3 endpoint/endpoint.py usage --write` | Prints your plan usage, and saves it for [other packages that read it](docs/for-package-authors.md#shared-usage-files) |
| `python3 endpoint/endpoint.py serve --service` | Runs the endpoint in the foreground, as the macOS service does |

## Limits

- Claude Code's own tools and slash commands are off. Pi's take their place.
- When your plan's limit is used up, requests fail until it resets, unless you choose to continue on usage credits.
- On Linux there is no background service, and no warning before your sign-in expires.
- The cost estimate for a very new model can be approximate or zero.
- pi-claude-sub hasn't been tested on a plan with a 5-hour limit. Other people report that this limit can fill faster through tools like this one than in Claude Code itself. The [reference page](docs/reference.md#the-names-it-sends) says what they found and what pi-claude-sub does about it.

## Run the tests

Run the tests from a clone. The npm package leaves them out.

```sh
script/test
script/test --installed
```

The first command uses stand-ins for Claude Code and your account. The second also runs the Claude Code on your computer. Neither uses your allowance. `script/test` installs the development tools if they're missing, and skips any checker you don't have. To limit how many tests run at once, set `TEST_LEASE_CORES` to the number of processor cores they may use.

## Uninstall

```sh
script/setup --uninstall
```

Run this before you delete the folder. It removes the package from Pi, its settings and saved data, and the background service if you installed it. Add `--keep-settings` to keep your settings. If you cloned the repository, the folder stays, and you can then delete it. If you installed from npm, run the command in the folder that `pi list` shows.

Any transcripts Claude Code saved under `~/.claude/projects/` while `resumeSessions` was on stay after an uninstall. If a reply is still running, setup says what it kept. Run the command again when the reply ends. The reference page covers [what else can hold it up](docs/reference.md#uninstall).

## Works well with

These packages work beside pi-claude-sub. Each is optional: pi-claude-sub needs none of them, and none of them needs pi-claude-sub.

- [pi-midnight](https://github.com/benjamindubin/pi-midnight) gives Pi dark and light themes with a model line and a status line: the model line shows how much of your Claude plan is left.
