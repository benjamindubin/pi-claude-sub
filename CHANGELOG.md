# Changelog

## [Unreleased]

- When Pi or `script/setup` starts a program to ask about the login Keychain, it passes on only the absolute entries of `PATH`. Before, a relative or empty entry let that program pick up another one from the folder Pi was opened in.
- When `PI_CLAUDE_SUB_SECURITY` names a program without a folder, the bridge looks for it on the `PATH` of the environment it checks. Before, it always used Pi's own `PATH`.
- Model requests now remove their abort listeners from Pi's run signal as soon as the request ends (normal completion, error, abort, or a reader leaving the stream early) and let the request's conversation copy be freed. Before, each turn left listeners on the signal that retained a full copy of the conversation, so long multi-step runs grew V8 heap until Node ran out of memory. An abort while a tool is running between turns still cancels the held conversation on the bridge when the agent settles as aborted.
- New setting `resumeSessions`, off (`false`) by default. With `true`, every bound conversation outside a delegated run (`pi -p` included) lets Claude Code save session transcripts and resumes them in a new worker or after an endpoint restart when the conversation, account, Claude Code version, model, controls, system prompt, tools, and history prefix all match. Delegated runs never save or resume sessions. See [Resuming saved sessions](docs/reference.md#resuming-saved-sessions).
- Claude gets tool results of up to 60,000 characters whole. Before, Claude Code moved a result over 50,000 characters to a file and showed Claude the first 2 KB, also when Pi had just shortened it to 51,200 bytes. Larger results still go to a file. See [Tool results](docs/reference.md#tool-results).
- A Pi started over SSH no longer asks the locked macOS Keychain for the model list and the plan's usage. Many such starts in a short time could crash macOS's Keychain service, and sign-ins on that Mac then waited. Pi now uses the saved list and the saved reading, and says so once. The background service keeps the reading current. The next Pi that can open the Keychain refreshes the list. The new setting `askLockedKeychain` brings the old behavior back.
- `script/check` scans the code with `script/scan-code`, which keeps Semgrep to two files at a time. Before, Semgrep took every processor and slowed the tests that run beside it. `CHECK_SEMGREP_JOBS` sets another number. The rule packs are the same.
- New setting `systemCertificates`. With `false`, Claude Code uses only its own certificate authorities and does not search the macOS Keychain for more when it starts. On a Mac with a smart card or a key in the Secure Enclave, macOS can leave that search unanswered, and the turn then waited for 15 minutes. The default stays `true`.
- Many open conversations no longer stop new ones. The endpoint kept the number of files that macOS gives a program at first, 256, and about 60 open conversations used them up. It now lets itself open as many as the system allows.
- When a conversation cannot start because no more files can be opened, Pi says so. The folders of a conversation that ends in that state are deleted later. Before, they stayed until the temporary folder was emptied.
- An update that changes `package-lock.json` no longer stops when you run `script/setup` from another shell than the one that installed the background service. Setup compared the service's `PATH`, `LANG` and `TMPDIR` too. It now ignores a difference in these three and puts the service back as it was.

## [1.0.0] - 2026-12-24

This is the first public release of pi-claude-sub. See the [README](README.md) for what it does, how to install it and its limits.
