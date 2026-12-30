# Changelog

## [Unreleased]

- Claude now gets long tool results whole, up to 500,000 characters. Before, a result over 50,000 characters was replaced with a file path and a preview of its first 2 KB, so Claude lost results that Pi had already cut to its own limit of 51,200 bytes. [Tool results](docs/reference.md#tool-results) says what happens above 500,000.
- `script/check` scans the code with `script/scan-code`, which keeps Semgrep to two files at a time. Before, Semgrep took every processor and slowed the tests that run beside it. `CHECK_SEMGREP_JOBS` sets another number. The rule packs are the same.
- New setting `systemCertificates`. With `false`, Claude Code uses only its own certificate authorities and does not search the macOS Keychain for more when it starts. On a Mac with a smart card or a key in the Secure Enclave, macOS can leave that search unanswered, and the turn then waited for 15 minutes. The default stays `true`.
- Many open conversations no longer stop new ones. The endpoint kept the number of files that macOS gives a program at first, 256, and about 60 open conversations used them up. It now lets itself open as many as the system allows.
- When a conversation cannot start because no more files can be opened, Pi says so. The folders of a conversation that ends in that state are deleted later. Before, they stayed until the temporary folder was emptied.

## [1.0.0] - 2026-12-24

This is the first public release of pi-claude-sub. See the [README](README.md) for what it does, how to install it and its limits.
