# Changelog

## 0.1.0

First public release.

- MCP server and CLI: expiring claims (`claim`, `renew`, `release`, `status`), an append-only journal per
  resource, health checks from an operator registry, an optional resource registry with a claim guard
  (a Claude Code PreToolUse hook).
- Git hooks for a checkout shared by several Claude Code sessions: commits are stamped with their session,
  and `pre-push` refuses a push that would ship a running peer's commits, unless that session consents.
  `hold` lets a session ask for a wait.
- Scripts: who made each unpushed commit and each uncommitted change, a push-in-progress check, an orphan
  sweep for work no running session owns.
- Development tooling: pinned releases for the hooks, a snag log, and a report of what the tool did.
