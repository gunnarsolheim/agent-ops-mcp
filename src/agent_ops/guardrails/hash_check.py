"""hash-check: every commit-hash-looking token in a reply, or in a peer message before it is sent,
must exist in a git repo.

Why: a reply said "committed as <hash>" after the command output had cut off the hash line; that
object never existed. A peer message carried a hash that had been typed from memory, not read, and
the peer acted on it. A hash is the easiest claim to check mechanically.

Events:
- Stop: the assistant text since the last typed user message (plus `last_assistant_message`).
  Never blocks twice in a row (`stop_hook_active`).
- PreToolUse on SendMessage: `tool_input.message`. Exit 2 blocks the send.

Tokens of 7-10 or 40 hex characters with at least one digit and one letter, not part of a longer
word, a UUID, a path, a colour or a `sha256:`/`@` prefix, are looked up with `git cat-file
--batch-check` in the cwd's repo and every repo directly under the scan roots
(`AGENT_OPS_SCAN_ROOTS`, else `~/src`). Missing in all of them blocks. An ambiguous short hash counts
as present. A file checksum named as such ("sha256 starts `91f79484`") is skipped: the words between
the last `sha256`/`checksum` on the line and the token must all be neutral (starts, with, is, of, the,
file, …). Anything else between them ("sha256 ok and deployed <hash>") is checked as usual: an
allow-list, because a list of git words to exclude let most bad cases through.

Fails open when no repo could answer (git missing, no repos, every call failed). A repo whose git call
fails is skipped, not believed (an empty answer would clear every token). `[nohash]` in the text skips
the check: a PreToolUse hook has no `stop_hook_active`, so a correct hash from an unfetched repo would
otherwise block every retry.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Iterable

from ._hook import HEX_TOKEN, Verdict, allow, block, is_hashlike, reply_text, scan_roots

NAME = "hash-check"
ESCAPE = "[nohash]"

SUM_WORD = re.compile(r"sha-?256|checksum", re.I)
NEUTRAL = re.compile(r"(\s|[:(`'\"«»]|\b(starts?|starting|with|begins?|is|prefix|of|the|file|pdf)\b)*", re.I)
SUM_WINDOW = 40


def is_checksum(text: str, start: int) -> bool:
    before = text[max(0, start - SUM_WINDOW):start].split("\n")[-1]
    m = None
    for m in SUM_WORD.finditer(before):
        pass
    if m is None:
        return False
    return NEUTRAL.fullmatch(before[m.end():]) is not None


def tokens(text: str) -> list[str]:
    out: list[str] = []
    for mt in HEX_TOKEN.finditer(text):
        t = mt.group(1)
        if is_hashlike(t) and t not in out and not is_checksum(text, mt.start(1)):
            out.append(t)
    return out


def repos(cwd: str) -> list[str]:
    found: list[str] = []
    try:
        top = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"], capture_output=True,
                             text=True, timeout=5).stdout.strip()
        if top:
            found.append(top)
    except (OSError, subprocess.SubprocessError):
        pass
    for root in scan_roots():
        if not root.is_dir():
            continue
        for g in sorted(root.glob("*/.git")):
            r = str(g.parent)
            if r not in found:
                found.append(r)
    return found


def missing(toks: list[str], repo_list: Iterable[str]) -> list[str]:
    """Tokens no repo knows. Fails OPEN: if no repo gave a usable answer, nothing is missing."""
    left = list(toks)
    answered = False
    for r in repo_list:
        if not left:
            break
        try:
            p = subprocess.run(["git", "-C", r, "cat-file", "--batch-check"], input="\n".join(left) + "\n",
                               capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            continue
        out = p.stdout.splitlines()
        # One output line per input line, in order: "<sha> <type> <size>", "<tok> missing" or
        # "<tok> ambiguous". A repo where git fails prints nothing; zip() over that would empty `left`.
        if p.returncode != 0 or len(out) != len(left):
            continue
        answered = True
        left = [t for t, o in zip(left, out) if o.endswith(" missing")]
    return left if answered else []


def check(data: dict, repo_list: Iterable[str] | None = None) -> Verdict:
    if data.get("hook_event_name") == "PreToolUse":
        ti = data.get("tool_input") or {}
        msg = ti.get("message")
        text = msg if isinstance(msg, str) else json.dumps(msg or "")
        where = "the message to " + str(ti.get("to") or "a peer")
    else:
        if data.get("stop_hook_active"):
            return allow()
        text = reply_text(data)
        where = "the reply"
    if not text or ESCAPE in text:
        return allow()
    toks = tokens(text)
    if not toks:
        return allow()
    bad = missing(toks, repo_list if repo_list is not None else repos(data.get("cwd") or os.getcwd()))
    if not bad:
        return allow()
    return block(
        f"{NAME}: {', '.join(bad)} in {where} look like commit hashes but exist in no git repo (this repo or "
        "the scan roots). Re-read each from git output (git log -1 --format=%h, git rev-parse) and correct "
        "it, or say plainly it is not a commit hash. If it IS right but lives outside these repos (not "
        f"fetched yet), add {ESCAPE} to the text.")


def main(stdin=None, stdout=None, stderr=None) -> int:
    from ._hook import run
    return run(NAME, check, stdin, stdout, stderr)
