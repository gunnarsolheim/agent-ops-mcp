"""pull-before-push: a reply must not hand the user a `git pull` while the repo it pulls has unpushed
commits.

Why: after committing, a reply gave the user `git -C <deploy checkout> pull` plus an install line,
"once you say push", with two commits unpushed. A pull of unpushed work is a no-op: an earlier deploy
had already failed that way, and a written rule ("push before giving a pull command") was loaded in
both sessions. A notice to the user (unpushed-notice) does not stop the reply.

Stop hook. If any line of the reply contains `git … pull`, the candidate repos are the cwd's repo, plus,
for each `git -C <dir>` or `cd <dir>` on a pull line: `<dir>` itself if it is a local repo, and the repo
of the same folder name under each scan root (`AGENT_OPS_SCAN_ROOTS`, else `~/src`). The last one is
the usual layout of a deploy: the server's checkout `/srv/app` pulls what the local `~/src/app` pushed.
For each, `git rev-list @{u}..HEAD` minus commits under `agent-ops hold` must be zero; otherwise exit 2
with the counts: push first, verify 0 unpushed, then reply.

`[pull-ok]` in the reply skips the check, for a pull that deliberately excludes the local commits (say
why in the reply). Never blocks twice in a row (`stop_hook_active`).
"""
from __future__ import annotations

import os
import re

from ._hook import Verdict, allow, block, git_out, held_count, reply_text, scan_roots

NAME = "pull-before-push"
ESCAPE = "[pull-ok]"
PULL = re.compile(r"\bgit\b[^\n]*?\bpull\b")
DIRS = re.compile(r"(?:\bgit\s+-C|(?:^|[;&|(\s])cd)\s+[\"']?([^\s\"';&|)]+)")


def unpushed(path: str) -> tuple[str, str, int] | None:
    """(repo top, upstream, commits not on the upstream and not held), or None."""
    if not os.path.isdir(path):
        return None
    top = git_out(path, "rev-parse", "--show-toplevel")
    if not top:
        return None
    shas = git_out(top, "rev-list", "@{u}..HEAD")
    if shas is None:
        return None
    shas_l = [s for s in shas.splitlines() if s]
    n = len(shas_l) - held_count(shas_l)
    return top, git_out(top, "rev-parse", "--abbrev-ref", "@{u}") or "@{u}", n


def candidates(pull_lines: list[str], cwd: str | None) -> list[str]:
    cands = [cwd] if cwd else []
    for line in pull_lines:
        for d in DIRS.findall(line):
            d = os.path.expanduser(d)
            if not os.path.isabs(d) and cwd:
                d = os.path.join(cwd, d)
            cands.append(d)
            base = os.path.basename(os.path.normpath(d))
            if base and base not in (".", ".."):
                cands += [str(root / base) for root in scan_roots()]
    return cands


def findings(text: str, cwd: str | None) -> list[str]:
    if ESCAPE in text:
        return []
    pull_lines = [ln for ln in text.splitlines() if PULL.search(ln)]
    if not pull_lines:
        return []
    out, seen = [], set()
    for c in candidates(pull_lines, cwd):
        r = unpushed(c)
        if r and r[0] not in seen:
            seen.add(r[0])
            if r[2] > 0:
                out.append(f"{os.path.basename(r[0])} has {r[2]} commit(s) not on {r[1]}")
    return out


def check(data: dict) -> Verdict:
    if data.get("stop_hook_active"):
        return allow()
    text = reply_text(data)
    bad = findings(text, data.get("cwd")) if text else []
    if not bad:
        return allow()
    return block(f"{NAME}: the reply tells the user to git pull, but " + "; ".join(bad)
                 + ". A pull of unpushed work changes nothing. Push now (git show --name-only @{u}..HEAD first; "
                 "record git push's own exit code), verify 0 unpushed, then give the pull lines. If the pull "
                 f"deliberately excludes these commits, say why and add {ESCAPE}.")


def main(stdin=None, stdout=None, stderr=None) -> int:
    from ._hook import run
    return run(NAME, check, stdin, stdout, stderr)
