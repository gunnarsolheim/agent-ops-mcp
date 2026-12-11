#!/usr/bin/env python3
"""Print the pushes of a repo that run right now (agent_ops.pushes).

    push_running.py <repo>

Exit 0: none. Exit 1: one line per push, "PUSH RUNNING: pid … by <session>, for N s".
Exit 3: cannot tell here (no /proc, not a repo, or a crash): prints nothing on
stdout, so githooks/prepare-commit-msg stays quiet; it only ever warns.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from unpushed_by_session import caller_session  # noqa: E402  (also puts src/ on the path)

from agent_ops.pushes import describe, running_pushes  # noqa: E402


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        rows = running_pushes(argv[0])
    except Exception as e:  # noqa: BLE001 — a warning helper must never break a commit
        print(f"push_running: crashed ({e.__class__.__name__}: {e}); not checked", file=sys.stderr)
        return 3
    if rows is None:
        return 3
    me = caller_session()
    for r in rows:
        print("PUSH RUNNING: " + describe(r, me))
    return 1 if rows else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
