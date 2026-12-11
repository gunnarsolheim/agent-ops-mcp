"""Guardrails: Claude Code hooks that catch an AI agent's unverified claims and risky shell habits.

Each module has a `check(payload) -> Verdict` and a `main()` that speaks the hook protocol (see
`_hook.py`). `agent-ops hook <name>` runs one; `agent-ops hooks` lists them. docs/GUARDRAILS.md has
what each catches, how to register it, and what passes it.
"""
from __future__ import annotations

import importlib
from dataclasses import dataclass

from ._hook import Verdict


@dataclass(frozen=True)
class HookInfo:
    name: str
    module: str
    event: str          # "PreToolUse" or "Stop"
    matcher: str        # tool matcher for PreToolUse ("" for Stop)
    summary: str

    def load(self):
        return importlib.import_module(f"{__name__}.{self.module}")


HOOKS: dict[str, HookInfo] = {h.name: h for h in [
    HookInfo("bash-guard", "bash_guard", "PreToolUse", "Bash",
             "risky shell habits: masked push exit codes, self-killing pkill, reset over staged work, "
             "truncated listings read as counts, local times read as UTC"),
    HookInfo("commit-alone", "commit_alone", "PreToolUse", "Bash",
             "a git commit runs in its own Bash call, not chained with work commands"),
    HookInfo("hash-check", "hash_check", "Stop + PreToolUse", "SendMessage",
             "every commit hash in a reply or peer message exists in a git repo"),
    HookInfo("pushed-check", "pushed_check", "PreToolUse", "SendMessage",
             "a peer message that says \"pushed\" is true for its commits"),
    HookInfo("approx-check", "approx_check", "PreToolUse", "SendMessage",
             "no placeholder or unmeasured figures (~70, 5254-ish, about 14 MB, ~16:55) in a peer message"),
    HookInfo("placeholder-check", "placeholder_check", "Stop", "",
             "no placeholders (<host>, YOUR_TOKEN, a word the prose says to replace) in commands for the user"),
    HookInfo("pull-before-push", "pull_before_push", "Stop", "",
             "no `git pull` handed to the user while the repo has unpushed commits"),
    HookInfo("unpushed-notice", "unpushed_notice", "Stop", "",
             "tell the user (never blocks) when the session's repo has unpushed commits"),
]}

__all__ = ["HOOKS", "HookInfo", "Verdict"]
