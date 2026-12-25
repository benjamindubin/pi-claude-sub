# Changelog

## [Unreleased]

- Many open conversations no longer stop new ones. The endpoint kept the number of files that macOS gives a program at first, 256, and about 60 open conversations used them up. It now lets itself open as many as the system allows.
- When a conversation cannot start because no more files can be opened, Pi says so. The folders of a conversation that ends in that state are deleted later. Before, they stayed until the temporary folder was emptied.

## [1.0.0] - 2026-12-24

This is the first public release of pi-claude-sub. See the [README](README.md) for what it does, how to install it and its limits.
