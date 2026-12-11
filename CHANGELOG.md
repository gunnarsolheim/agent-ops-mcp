# Changelog

## Unreleased

- Guardrails: Claude Code hooks for an agent's unverified claims and risky shell habits, in
  `agent_ops.guardrails`. `agent-ops hooks` lists them, `agent-ops hook <name>` runs one from its stdin payload.
  - `bash-guard` (PreToolUse, Bash): blocks `git push | filter`, `&& … nohup`, `pkill -f`, kill by
    `pgrep`/`ps | grep`, `git reset`/`stash` over staged work, an unfixed `Verify-Claims` tuple, commit options
    after `--`; warns on truncated listings read as counts, unquoted git names into filters, `sed -i` on `.py` plus
    Python, local-time reads (`find -printf %T`, `uptime`, `journalctl --since`, `--date=local`, `crontab -l`), a bare
    `%` in a crontab line, `du`/`find` over ssh without sudo, ssh to the host itself.
  - `commit-alone` (PreToolUse, Bash): a `git commit` runs in its own call.
  - `hash-check` (Stop and SendMessage), `pushed-check`, `approx-check` (SendMessage), `placeholder-check`,
    `pull-before-push`, `unpushed-notice` (Stop).
- Docs: `docs/GUARDRAILS.md` (each hook, its settings.json snippet and its limits), `docs/VERIFY-CLAIMS.md` (a fresh
  agent tries to disprove each claim; canary fixtures about this repo's own commits in `docs/verify-claims-canary/`).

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
