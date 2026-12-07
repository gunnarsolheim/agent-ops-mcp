"""`agent-ops consent <sha>…`: the session that made a commit says "yes, push it".

Why (DOGFOOD 2026-09-30, winbox review 3, the 2026-10-08 review): when a push
carries a running peer's commit, the hook refuses, the pusher asks the peer over
SendMessage, the peer says yes in writing — and the hook can't see any of it, so
the push still needs AGENT_OPS_ALLOW_PUSH with a typed reason. A consented push
and a reflex override then look the same in the journal, which is the one
distinction the trial verdict needs. Here the *owner* of the commit records the
yes; the push check reads it and reports CONSENTED (exit 0), and the journal
says who agreed and when, in their own words, not the pusher's.

Only the stamped session can consent. The commit's `Agent-Session:` trailer
names a sessionId; the caller's own sessionId (from the session registry for
its messaging socket, else CLAUDE_CODE_SESSION_ID) must equal it. The identity
string (`--owner`, AGENT_OPS_OWNER) is never enough: it is caller-supplied, so
accepting it let the pusher mint the consent (infra-7b review,
2026-10-09, verified). Outside a Claude session there is no sessionId and
consent is refused. An unstamped commit has nobody to vouch for it, so it is
refused too: the override with a reason remains for both.
A consent is per full sha: a rebase or amend makes a new commit, which needs a
new consent.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from .lib import AgentOps, AgentOpsError

TRAILER_KEY = "Agent-Session"


def _sessions_dir() -> Path:
    return Path(os.environ.get("AGENT_OPS_CLAUDE_SESSIONS") or Path.home() / ".claude/sessions")


def caller_session_id() -> str | None:
    """The calling session's id: the registry file for our messaging socket first
    (an MCP server started before a /clear keeps the old env id), else the env."""
    sock = os.environ.get("CLAUDE_CODE_MESSAGING_SOCKET")
    if sock:
        pid = os.path.basename(sock).removesuffix(".sock")
        try:
            d = json.loads((_sessions_dir() / f"{pid}.json").read_text())
        except (OSError, ValueError):
            d = None
        if isinstance(d, dict) and d.get("messagingSocketPath") == sock and d.get("sessionId"):
            return d["sessionId"]
    return os.environ.get("CLAUDE_CODE_SESSION_ID") or None


def _git(repo: str, *args: str) -> str:
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, text=True).stdout


def resolve(repo: str, ref: str) -> tuple[str, str, list[str]]:
    """(full sha, subject, trailer words) for one commit ref."""
    try:
        full = _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").strip()
    except subprocess.CalledProcessError:
        raise AgentOpsError(f"{ref}: not a commit in {repo}") from None
    out = _git(repo, "log", "-1", f"--format=%s%x09%(trailers:key={TRAILER_KEY},valueonly,separator=%x1f)", full)
    subject, _, trailer = out.rstrip("\n").partition("\t")
    words = trailer.split("\x1f")[-1].split()
    return full, subject, words


def _own_commits(repo: str, refs: list[str], caller_sid: str | None, what: str) -> tuple[str, str, list[tuple[str, str]]]:
    """(caller sid, repo name, [(full sha, subject)]) — refusing, with nothing recorded, when any
    commit is unstamped or stamped by a different session. Shared by consent and hold: only a
    commit's own session can speak for it, either way."""
    repo = str(Path(repo).resolve())
    sid = caller_sid if caller_sid is not None else caller_session_id()
    if not sid:
        raise AgentOpsError(f"no Claude session id for this caller (not inside a Claude Code session); "
                            f"{what} needs the commit's own session, and --owner is not proof of it")
    name = str(_git(repo, "rev-parse", "--show-toplevel").strip()).rsplit("/", 1)[-1]
    todo: list[tuple[str, str]] = []
    for ref in refs:
        full, subject, words = resolve(repo, ref)
        if not words:
            raise AgentOpsError(f"{full[:7]} ({subject[:40]}) has no {TRAILER_KEY} trailer: nobody can vouch for it; "
                                "the pusher can still override with a reason")
        stamped_sid, stamped_who = words[0], (words[1] if len(words) > 1 else "")
        if stamped_sid != sid:
            raise AgentOpsError(f"{full[:7]} ({subject[:40]}) was made by session {stamped_who or stamped_sid[:8]}, "
                                f"not by this session; only its own session can {what} (identity flags don't count)")
        todo.append((full, subject))
    return sid, name, todo


def consent(ops: AgentOps, repo: str, refs: list[str], owner: str, note: str = "",
            caller_sid: str | None = None) -> list[str]:
    """Record consent for `refs` by `owner`. Refuses, with nothing recorded,
    when any commit is unstamped or stamped by a different session. Returns
    one line per commit for the CLI. Lifts a hold on the same commits."""
    _sid, name, todo = _own_commits(repo, refs, caller_sid, "consent")
    ops.consent([f for f, _ in todo], owner, repo=name, note=note)
    return [f"consented {full[:7]}  {subject[:60]}" for full, subject in todo]


def hold(ops: AgentOps, repo: str, refs: list[str], owner: str, note: str = "",
         caller_sid: str | None = None, release: bool = False) -> list[str]:
    """`agent-ops hold <sha>…`: the commit's own session says "wait, don't push this yet"
    (WSL review 2026-10-12: a peer's "wait, I'm asking my user" was pushed over on the pusher's
    own user's word). While the holding session runs, the push check refuses and an override
    can't lift it; `consent` or `hold --release` does. A hold of an ended session no longer
    blocks: there is nobody left to ask, so the push check reads it UNKNOWN and shows the note."""
    sid, name, todo = _own_commits(repo, refs, caller_sid, "release a hold" if release else "hold")
    shas = [f for f, _ in todo]
    if release:
        n = ops.release_hold(shas, owner, repo=name)
        return [f"released {full[:7]}  {subject[:60]}" for full, subject in todo] + ([] if n else ["(none of them was held)"])
    ops.hold(shas, sid, owner, repo=name, note=note)
    return [f"held {full[:7]}  {subject[:60]}" for full, subject in todo]
