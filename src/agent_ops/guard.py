"""Claim guard: a Claude Code PreToolUse hook that refuses a Bash command writing to a registered
resource unless this session holds the claim on it.

A claim only protects anything if every session takes it before acting, and agents forget. The
registry says which commands write to which resource (`guard` regexes in resources.toml, see
resources.py); this hook refuses a matching command until `status(resource)` shows the caller's
own live claim. Read-only commands match no guard and pass untouched.

    {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command",
        "command": "agent-ops claim-guard"}]}]}}

Exit 2 blocks the call and shows stderr to the model. A command that matches no guard, or that the
caller holds the claims for, exits 0. A crash of the hook itself fails OPEN: a bug here must not wedge
every Bash call of every session. A malformed registry also fails open (it can no longer tell which
commands are writes). Both fail-open paths exit 1, not 0: Claude Code shows nobody the stderr of a
hook that exits 0, while exit 1 lets the command run and puts the first stderr line in the transcript
(hooks docs, checked 2026-10-13). `agent-ops resources` shows a registry error. Refusals are
journaled under `claim-guard`.

Writing guard patterns (lessons from the WSL trial, 2026-10-13):
- Match the **invocation**, interpreter then script (`powershell … compile-*.ps1`,
  `python3 … switch_set_*.py`), not the bare name, or `grep`/`cat` of the script is refused.
- After `ssh`, require a host token (`user@host` or a dotted name/IP) before the remote write
  (`uci set`, `reboot`): prose in a heredoc ("ssh `uci set`") was refused live otherwise.
- Keep test commands in a file. A test command that contains a pattern trips the live hook.
"""
from __future__ import annotations

import json
import sys

from .identity import holder_state, resolve_owner
from .lib import AgentOps
from .resources import ResourceConfigError, load_guards


def needed(command: str, guards: dict) -> list[str]:
    """The resources whose guard matches the command, sorted."""
    return sorted(name for name, pats in guards.items() if any(p.search(command) for p in pats))


def matched(command: str, guards: dict) -> list[str]:
    """For the journal: each guard that matched, as `<resource>#<pattern index> «<matched span>»`.

    The refused command is journaled cut at 120 chars, which can land before the part that matched,
    so a refusal could not be classified from the journal alone (WSL review 2026-12-07, snag 11-13).
    The first match per pattern; a span over 80 chars is cut in the middle."""
    out = []
    for name in sorted(guards):
        for i, p in enumerate(guards[name]):
            m = p.search(command)
            if m:
                span = m.group(0)
                if len(span) > 80:
                    span = span[:38] + "…" + span[-38:]
                out.append(f"{name}#{i} «{span}»")
    return out


def verdict(command: str, ops: AgentOps, guards: dict, me: str, source: str) -> list[str]:
    """Problems that block the command; [] = let it run."""
    problems = []
    for res in needed(command, guards):
        rows = ops.status(res)
        row = rows[0] if rows else None
        if row and row.owner == me and not row.expired:
            continue
        if source == "USER":
            problems.append(f"{res}: this session has no agent-ops identity (fell back to the Unix user), "
                            "so a claim can't be tied to it")
        elif row is None:
            problems.append(f'{res}: not claimed. Claim it first: claim("{res}", why="<what>", until="+45m") '
                            f'or `agent-ops claim {res} "<what>" --until +45m`; release when done')
        elif row.owner == me:
            problems.append(f"{res}: your claim has expired; `agent-ops renew {res} --until +30m`")
        else:
            gone = " (its session has exited: release --force only once the user agrees)" \
                if holder_state(row.owner) == "gone" else ""
            state = "EXPIRED" if row.expired else "HELD"
            problems.append(f"{res}: {state} by {row.owner}{gone}. Ask that session and wait for its release; "
                            "an expired or gone claim is not permission")
    return problems


def main(stdin=None, db: str | None = None) -> int:
    try:
        payload = json.load(stdin or sys.stdin)
    except ValueError:
        return 0
    if payload.get("tool_name") != "Bash":
        return 0
    command = (payload.get("tool_input") or {}).get("command") or ""
    try:
        guards = load_guards()
    except ResourceConfigError as exc:
        print(f"agent-ops claim guard: registry unusable, command NOT checked: {exc}", file=sys.stderr)
        return 1
    if not needed(command, guards):
        return 0
    me, source = resolve_owner()
    ops = AgentOps(db)
    try:
        problems = verdict(command, ops, guards, me, source)
        if problems:
            ops.log_event("claim-guard", me, "REFUSED " + "; ".join(p.split(":")[0] for p in problems)
                          + f" [match {'; '.join(matched(command, guards))}]: {command[:120]}")
    finally:
        ops.close()
    if not problems:
        return 0
    print("agent-ops claim guard: REFUSED, this command writes to a shared resource.\n- "
          + "\n- ".join(problems) + f"\n(you = {me})"
          + "\nNothing in this command ran, including heredoc file writes and every command chained before it:"
            " re-check the files it was meant to create before saying anything was started.", file=sys.stderr)
    return 2


def run() -> int:
    try:
        return main()
    except Exception as exc:  # noqa: BLE001 — never wedge every Bash call on a hook bug; say so
        print(f"agent-ops claim guard crashed (command NOT checked): {exc!r}", file=sys.stderr)
        return 1
