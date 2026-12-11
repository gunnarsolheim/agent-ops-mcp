"""Shared plumbing for the guardrail hooks: the verdict type, the Claude Code hook protocol, and the
small readers (reply text, git, holds) several hooks use.

Each hook module has a pure-ish `check(payload) -> Verdict` (it may run read-only git commands or read
the transcript the payload names) and nothing else to do with stdin, stdout or exit codes. `run()`
turns a verdict into the protocol:

- `block`: the reason on stderr, exit 2. For a PreToolUse hook that refuses the tool call; for a Stop
  hook it keeps the turn going, with the reason shown to the model, so the reply is revised first.
- `warn`: `{"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": …}}` on stdout,
  exit 0. The call runs; the model sees the note.
- `notify`: `{"systemMessage": …}` on stdout, exit 0. Shown to the user; the model is not asked to act.
- `pass`: nothing, exit 0.

A hook never fails the turn on its own error: bad JSON on stdin passes, and an exception prints
`<hook>: skipped (<error>)` on stderr and exits 0.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, TextIO

PASS, BLOCK, WARN, NOTIFY = "pass", "block", "warn", "notify"


@dataclass(frozen=True)
class Verdict:
    action: str = PASS
    message: str = ""

    @property
    def blocked(self) -> bool:
        return self.action == BLOCK


def allow() -> Verdict:
    return Verdict(PASS)


def block(message: str) -> Verdict:
    return Verdict(BLOCK, message)


def warn(message: str) -> Verdict:
    return Verdict(WARN, message)


def notify(message: str) -> Verdict:
    return Verdict(NOTIFY, message)


def emit(verdict: Verdict, stdout: TextIO, stderr: TextIO) -> int:
    """Write a verdict in the hook protocol; return the exit code."""
    if verdict.action == BLOCK:
        print(verdict.message, file=stderr)
        return 2
    if verdict.action == WARN:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                                 "additionalContext": verdict.message}}), file=stdout)
    elif verdict.action == NOTIFY:
        print(json.dumps({"systemMessage": verdict.message}), file=stdout)
    return 0


def run(name: str, check: Callable[[dict], Verdict], stdin: TextIO | None = None,
        stdout: TextIO | None = None, stderr: TextIO | None = None) -> int:
    """Read the hook payload from stdin, run `check`, emit the verdict. Fails open."""
    stdin, stdout, stderr = stdin or sys.stdin, stdout or sys.stdout, stderr or sys.stderr
    try:
        data = json.loads(stdin.read() or "{}")
    except ValueError:
        return 0
    if not isinstance(data, dict):
        return 0
    try:
        return emit(check(data), stdout, stderr)
    except Exception as exc:  # noqa: BLE001 — a broken checker must never break a turn
        print(f"{name}: skipped ({exc})", file=stderr)
        return 0


# --- reading the reply ---------------------------------------------------------------------------

def transcript_reply(transcript_path: str) -> str:
    """Assistant text blocks after the last user message that was typed (not a tool result)."""
    parts: list[str] = []
    with open(transcript_path, encoding="utf-8") as f:
        for line in f:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            msg = e.get("message") or {}
            if e.get("type") == "user":
                c = msg.get("content")
                if isinstance(c, str) or any(isinstance(b, dict) and b.get("type") == "text" for b in (c or [])):
                    parts = []
            elif e.get("type") == "assistant":
                for b in msg.get("content") or []:
                    if isinstance(b, dict) and b.get("type") == "text":
                        parts.append(b.get("text") or "")
    return "\n".join(parts)


def stdin_reply(data: dict) -> str:
    """The final reply as a Stop hook's stdin carries it (`last_assistant_message`): a str, a dict or a
    list of blocks; '' when absent. Read it as well as the transcript: when Stop fires, the transcript
    does not always hold the final reply yet, so a transcript-only hook can check an earlier block."""
    lam = data.get("last_assistant_message")
    if isinstance(lam, dict):
        c = lam.get("content", lam.get("text", ""))
        lam = c if isinstance(c, str) else "\n".join((b.get("text") or "") for b in c or [] if isinstance(b, dict))
    elif isinstance(lam, list):
        lam = "\n".join((b.get("text") or "") if isinstance(b, dict) else str(b) for b in lam)
    return lam if isinstance(lam, str) else ""


def reply_text(data: dict) -> str:
    """The reply a Stop hook should check: the transcript's text since the last typed user message,
    plus `last_assistant_message` when the transcript does not already contain it."""
    path = data.get("transcript_path")
    text = transcript_reply(path) if path and os.path.exists(path) else ""
    lam = stdin_reply(data)
    if lam and lam not in text:
        text = text + "\n" + lam
    return text


# --- tokens, git, holds --------------------------------------------------------------------------

# 7-10 hex (git short hashes; 11-12 are usually a cut sha256) or a full 40, not part of a longer word,
# a UUID (dashes), a path, a colour (#), a `sha256:` or `@` prefix.
HEX_TOKEN = re.compile(r"(?<![0-9A-Za-z_\-/.#:@])([0-9a-f]{7,10}|[0-9a-f]{40})(?![0-9A-Za-z_\-])")


def is_hashlike(tok: str) -> bool:
    """At least one digit and one hex letter: `deadbee` and `1234567` are words or numbers, not hashes."""
    return bool(re.search(r"[0-9]", tok) and re.search(r"[a-f]", tok))


def git(cwd: str | os.PathLike, *args: str, input: str | None = None,
        timeout: float = 10) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                          input=input, timeout=timeout)


def git_out(cwd: str | os.PathLike, *args: str) -> str | None:
    """stdout stripped, or None when git fails."""
    try:
        r = git(cwd, *args, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def scan_roots() -> list[Path]:
    """Folders whose child repos count as "your repos" (same setting as `agent-ops doctor`):
    `AGENT_OPS_SCAN_ROOTS` (colon-separated), else `~/src`."""
    env = os.environ.get("AGENT_OPS_SCAN_ROOTS")
    return [Path(p).expanduser() for p in env.split(":") if p] if env else [Path.home() / "src"]


def held_count(shas: list[str]) -> int:
    """How many of these commits are under `agent-ops hold` (deliberately waiting). Read-only; no DB
    or any error reads as none held."""
    if not shas:
        return 0
    from ..db import default_db_path
    db = default_db_path()
    if not os.access(db, os.R_OK):
        return 0
    try:
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
        try:
            q = ",".join("?" * len(shas))
            return c.execute(f"SELECT count(*) FROM holds WHERE sha IN ({q})", shas).fetchone()[0]
        finally:
            c.close()
    except Exception:  # noqa: BLE001
        return 0
