"""pushed-check: a peer message that says "pushed" must be true for the commits it is about.

Why: a message to a peer said "pushed" while the push had failed (the git server was down at the
time); the peer acted on it. A written rule against announcing work before checking its effect had
not stopped it, so this is mechanical.

PreToolUse on SendMessage. If `tool_input.message` contains the word "pushed" (not "unpushed",
"not pushed", "not yet pushed", "never pushed", "push failed", "push was refused"):
- every commit-hash token in the message that exists in the cwd's repo must be contained in a
  remote-tracking branch (`git branch -r --contains`). A successful push updates `origin/*` locally
  and a failed one does not, so no fetch is needed;
- with no such hash in the message: this session's own commits (an `Agent-Session:` trailer holding
  the payload's `session_id`, as the agent-ops commit hook stamps them) between the upstream and HEAD
  must be none.
Otherwise exit 2: the send is blocked with the list. `[nopushcheck]` in the message skips the check.
Fails open on any error of its own: no repo, no upstream, git missing, bad input.
"""
from __future__ import annotations

import re

from ._hook import HEX_TOKEN, Verdict, allow, block, git, is_hashlike

NAME = "pushed-check"
ESCAPE = "[nopushcheck]"
PUSHED = re.compile(r"(?<![A-Za-z])pushed(?![A-Za-z])", re.I)
NEGATED = re.compile(r"(un|not\s+(yet\s+)?|n't\s+(yet\s+)?|never\s+)pushed|push(\s+\w+)?\s+(failed|was\s+refused|refused)",
                     re.I)


def check(data: dict) -> Verdict:
    msg = (data.get("tool_input") or {}).get("message") or ""
    if not isinstance(msg, str) or ESCAPE in msg:
        return allow()
    if not PUSHED.search(NEGATED.sub(" ", msg)):
        return allow()
    cwd = data.get("cwd") or "."
    if git(cwd, "rev-parse", "--git-dir").returncode != 0:
        return allow()
    bad = []
    toks = [t for t in dict.fromkeys(HEX_TOKEN.findall(msg)) if is_hashlike(t)]
    known = [t for t in toks if git(cwd, "cat-file", "-e", t + "^{commit}").returncode == 0]
    for t in known:
        if not git(cwd, "branch", "-r", "--contains", t).stdout.strip():
            bad.append(f"{t} is on no remote-tracking branch (not pushed, or the push failed)")
    if not known:
        sid = data.get("session_id") or ""
        up = git(cwd, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
        if sid and up.returncode == 0:
            upstream = up.stdout.strip()
            out = git(cwd, "log", "--format=%h %(trailers:key=Agent-Session,valueonly)", f"{upstream}..HEAD").stdout
            mine = [ln.split()[0] for ln in out.splitlines() if sid in ln]
            if mine:
                bad.append(f"{len(mine)} of this session's commits are not on {upstream}: {' '.join(mine)}")
    if not bad:
        return allow()
    return block(f'{NAME}: the message says "pushed", but: ' + "; ".join(bad)
                 + '. Push first and check `git log @{u}..HEAD` (or say "committed, not pushed"). '
                 + f"If the claim is about another repo or is correct, add {ESCAPE}.")


def main(stdin=None, stdout=None, stderr=None) -> int:
    from ._hook import run
    return run(NAME, check, stdin, stdout, stderr)
