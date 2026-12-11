"""commit-alone: a `git commit` runs in its own Bash call, not together with work commands.

Why: one Bash call did a scripted edit, a render, an upload AND `git commit`. Another hook refused the
commit, so nothing in the call ran, and the session then reported the upload as done. A commit kept
alone in its call cannot silently take other work down with it when it is refused.

PreToolUse on Bash. When the command runs `git commit`, every other command in it must be one of:
git, cd, pwd, echo/printf, true, test/[, a pure `VAR=value` assignment, or a read-only filter after a
pipe (grep, head, tail, cut, wc, sort, uniq, tr, cat). Heredoc bodies are ignored, so a commit message
written through `-F - <<EOF` can say anything. Anything else blocks (exit 2) and is named.
"""
from __future__ import annotations

import re

from ._hook import Verdict, allow, block

NAME = "commit-alone"
ALLOWED = {"git", "cd", "echo", "printf", "true", "test", "[", "grep", "head", "tail", "cut", "wc", "sort",
           "uniq", "tr", "cat", "pwd"}
COMMIT = re.compile(r"(^|[;&|(\s])git(\s+-[A-Za-z]+\s+\S+)*\s+commit\b")


def strip_heredocs(cmd: str) -> str:
    out, lines, i = [], cmd.split("\n"), 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        tags = re.findall(r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?", line)
        i += 1
        for tag in tags:
            while i < len(lines) and lines[i].strip() != tag:
                i += 1
            i += 1  # skip the terminator line
    return "\n".join(out)


def first_words(cmd: str):
    for seg in re.split(r"&&|\|\||[;|\n]", cmd):
        seg = seg.strip().lstrip("({").strip()
        if not seg:
            continue
        words = seg.split()
        while words and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0]):
            words = words[1:]  # VAR=value prefix or pure assignment
        if words:
            yield words[0], seg


def offenders(command: str) -> list[str]:
    """The non-git work commands chained with a `git commit` ([] when there is no commit or none)."""
    cmd = strip_heredocs(command)
    if not COMMIT.search(cmd):
        return []
    return [seg[:60] for w, seg in first_words(cmd) if w.split("/")[-1] not in ALLOWED]


def check(data: dict) -> Verdict:
    if data.get("tool_name") not in (None, "Bash"):
        return allow()
    command = (data.get("tool_input") or {}).get("command") or ""
    bad = offenders(command) if isinstance(command, str) else []
    if not bad:
        return allow()
    return block(f"{NAME}: WHOLE COMMAND NOT RUN (nothing in this Bash call executed). A git commit must run in "
                 "its own Bash call (git/cd/echo and read-only filters only); this call also runs: "
                 + "; ".join(bad) + ". Run the work first, check its effect, then commit separately.")


def main(stdin=None, stdout=None, stderr=None) -> int:
    from ._hook import run
    return run(NAME, check, stdin, stdout, stderr)
