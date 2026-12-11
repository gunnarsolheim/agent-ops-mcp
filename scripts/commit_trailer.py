#!/usr/bin/env python3
"""Print the value of an `Agent-Session:` commit trailer for the calling
Claude session: "<sessionId> <name/pid>", e.g.
"778900fc-… session-cf/19473". Exit 1 and print nothing outside a session.
--mode=id prints only the sessionId (a random UUID), for repos where the
session name should not travel with the commits (git config agentops.trailer).
--running=<sessionId> prints nothing and exits 0 if that session is running,
1 if not (the amend warning in prepare-commit-msg).

githooks/prepare-commit-msg stamps it on every commit, so
unpushed_by_session.py can read who made a commit from the commit itself
instead of guessing from transcripts. The sessionId is the
one the push check compares against (registry first, so it is right after a
/clear); the name/pid is for people reading `git log`.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from unpushed_by_session import caller_session, live_sessions  # noqa: E402  (also puts src/ on the path)

from agent_ops.identity import _session_file, resolve_owner  # noqa: E402


def main(argv: list[str]) -> int:
    for a in argv:
        if a.startswith("--running="):
            return 0 if a.split("=", 1)[1] in live_sessions() else 1
    sid = caller_session()
    if not sid:
        return 1
    if "--mode=id" in argv:
        print(sid)
        return 0
    print(f"{sid} {stamp_owner(sid)}".rstrip())
    return 0


def stamp_owner(sid: str) -> str:
    """The name/pid half of the stamp, from the same source as the sessionId. When the id
    came from the session registry, the name does too: AGENT_OPS_OWNER (a claim identity)
    used to win here, so a live session with it set stamped its real id next to a made-up
    name. Without a registry entry: resolve_owner() as before."""
    sock = os.environ.get("CLAUDE_CODE_MESSAGING_SOCKET")
    if sock:
        pid = os.path.basename(sock).removesuffix(".sock")
        d = _session_file(pid)
        if d and d.get("messagingSocketPath") == sock and d.get("sessionId") == sid:
            name = (d.get("name") or "").strip()
            owner = f"{name}/{pid}" if name else pid
            return owner if " " not in owner else ""
    owner, _source = resolve_owner()
    return owner if owner and " " not in owner else ""


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
