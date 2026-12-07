#!/usr/bin/env python3
"""Print the value of an `Agent-Session:` commit trailer for the calling
Claude session: "<sessionId> <name/pid>", e.g.
"778900fc-… notes-cf/19473". Exit 1 and print nothing outside a session.
--mode=id prints only the sessionId (a random UUID), for repos where the
session name should not travel with the commits (git config agentops.trailer).
--running=<sessionId> prints nothing and exits 0 if that session is running,
1 if not (the amend warning in prepare-commit-msg).

githooks/prepare-commit-msg stamps it on every commit, so
unpushed_by_session.py can read who made a commit from the commit itself
instead of guessing from transcripts (DOGFOOD idea 2). The sessionId is the
one the push check compares against (registry first, so it is right after a
/clear); the name/pid is for people reading `git log`.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from unpushed_by_session import caller_session, live_sessions  # noqa: E402  (also puts src/ on the path)

from agent_ops.identity import resolve_owner  # noqa: E402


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
    owner, _source = resolve_owner()
    print(f"{sid} {owner}" if owner and " " not in owner else sid)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
