"""unpushed-notice: tell the USER when the session's repo has commits not on its upstream.

Why: follow-up commits were left committed locally but not pushed, and the reply did not say so. Some
repos push only on request, so this only tells the user; it never blocks or pushes.

Stop hook, output `{"systemMessage": …}`. In the cwd's repo, counts `git rev-list @{u}..HEAD`, minus
commits under `agent-ops hold` (deliberately waiting for a go). If any are left it prints one message.
To keep from repeating on every turn it fires once per (repo, HEAD): the last notified HEAD is kept
under `$XDG_CACHE_HOME/agent-ops/unpushed-notice/` (default `~/.cache/…`). No upstream, not a repo, or
any git error: silent.

Limit: only the cwd's repo. A commit made with `git -C <other repo>` is not seen.
"""
from __future__ import annotations

import os
from pathlib import Path

from ._hook import Verdict, allow, git_out, held_count, notify

NAME = "unpushed-notice"


def state_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "agent-ops" / "unpushed-notice"


def check(data: dict, state: Path | None = None) -> Verdict:
    cwd = data.get("cwd")
    if not cwd or not os.path.isdir(cwd):
        return allow()
    top = git_out(cwd, "rev-parse", "--show-toplevel")
    if not top:
        return allow()
    shas = git_out(top, "rev-list", "@{u}..HEAD")
    if shas is None:
        return allow()
    shas_l = [s for s in shas.splitlines() if s]
    if not shas_l:
        return allow()
    held = held_count(shas_l)
    n = len(shas_l) - held
    if n <= 0:
        return allow()
    head = git_out(top, "rev-parse", "--short", "HEAD")
    if not head:
        return allow()
    up = git_out(top, "rev-parse", "--abbrev-ref", "@{u}") or "@{u}"
    st = state or state_dir()
    key = st / top.replace("/", "_")
    try:
        if key.read_text() == head:
            return allow()
    except OSError:
        pass
    try:
        st.mkdir(parents=True, exist_ok=True)
        key.write_text(head)
    except OSError:
        pass
    extra = f", plus {held} held" if held else ""
    return notify(f"Unpushed: {os.path.basename(top)} has {n} commit(s) not on {up} (HEAD {head}){extra}.")


def main(stdin=None, stdout=None, stderr=None) -> int:
    from ._hook import run
    return run(NAME, check, stdin, stdout, stderr)
