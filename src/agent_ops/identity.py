"""Who is calling — mirrors lock.sh's me(): prefer an explicit
identity, fall back to the Claude session env vars, then to whoami."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path


def resolve_owner() -> tuple[str, str]:
    """(identity, where it came from). The source matters: "USER" means
    every session of that Unix user looks the same, so "release only your
    own claim" cannot tell them apart."""
    for var in ("AGENT_OPS_OWNER", "CLAUDE_SESSION_NAME"):
        val = os.environ.get(var)
        if val:
            return val, var
    sock = os.environ.get("CLAUDE_CODE_MESSAGING_SOCKET")
    if sock:
        pid = os.path.basename(sock).removesuffix(".sock")
        name = _session_name(pid, sock)
        if name:
            # name for people, pid for uniqueness: two sessions can share a
            # name, and a shared identity could release the other's claims
            return f"{name}/{pid}", "CLAUDE_SESSION_REGISTRY"
        return pid, "CLAUDE_CODE_MESSAGING_SOCKET"
    return os.environ.get("USER", "unknown"), "USER"


def _session_name(pid: str, sock: str) -> str | None:
    """The name other sessions see for this one (ListAgents: "notes-b2"),
    from Claude Code's session registry, ~/.claude/sessions/<pid>.json.
    Before, the identity was the bare socket number, so a refusal said
    "held by 130939" and nobody knew who to ask (DOGFOOD.md snag 4).

    Trusted only when the file's messagingSocketPath is exactly this socket
    (a reused pid must not lend its name). Anything unreadable → None, and
    the caller keeps the socket number: a missing name degrades readability,
    never uniqueness."""
    data = _session_file(pid)
    if not data or data.get("messagingSocketPath") != sock:
        return None
    name = data.get("name")
    return name.strip() if isinstance(name, str) and name.strip() else None


def default_owner() -> str:
    return resolve_owner()[0]


def holder_state(owner: str) -> str:
    """Is the session that holds a claim still running? "alive", "gone" or
    "unknown". Before, a claim left by an exited session read HELD (or
    EXPIRED, "ask the holder") with nobody left to ask.

    "gone" needs positive evidence: the holder's pid no longer runs, or it
    runs but started at a different time than the session registered (the
    pid was reused). Anything else, including an owner that isn't a session
    identity (a hand-picked --owner, the Unix user) or a running pid with no
    session file to compare against, is "unknown", which is shown as a
    normal HELD. "gone" never makes a claim free; it only says that force is
    the way out once the user agrees.

    A number that cannot be a pid at all (above /proc/sys/kernel/pid_max, e.g.
    a hand-picked "4242424") is "unknown", not "gone": its absence from /proc
    says nothing (review 2026-09-30). Remaining limit: a hand-picked
    "<word>/<pid>" whose pid has exited still reads "gone"; it is shaped
    exactly like a session identity. GONE never frees a claim, it only
    points at force, so the cost of that is a misleading hint.

    Same host only, like the DB itself (one SQLite file, one trust boundary)."""
    m = re.fullmatch(r"(?:[^/]+/)?(\d+)", owner or "")
    if not m:
        return "unknown"
    pid = m.group(1)
    if not 0 < int(pid) <= _pid_max():
        return "unknown"
    start = _proc_start(pid)
    if start == "unreadable":
        return "unknown"
    if start is None:
        return "gone"
    registered = _session_file(pid)
    reg_start = registered.get("procStart") if registered else None
    if reg_start is None:
        return "unknown"
    return "alive" if str(reg_start) == start else "gone"


def _pid_max() -> int:
    root = Path(os.environ.get("AGENT_OPS_PROC") or "/proc")
    try:
        return int((root / "sys/kernel/pid_max").read_text())
    except (OSError, ValueError):
        return 4194304  # the Linux ceiling (PID_MAX_LIMIT on 64-bit)


def _proc_start(pid: str) -> str | None:
    """Field 22 (starttime) of /proc/<pid>/stat; None = no such process.
    Parsed after the last ')': the comm field may contain spaces and parens."""
    root = Path(os.environ.get("AGENT_OPS_PROC") or "/proc")
    try:
        text = (root / pid / "stat").read_text()
    except FileNotFoundError:
        return None
    except OSError:
        return "unreadable"
    fields = text.rsplit(")", 1)[-1].split()
    return fields[19] if len(fields) > 19 else "unreadable"


def _session_file(pid: str) -> dict | None:
    base = Path(os.environ.get("AGENT_OPS_CLAUDE_SESSIONS") or Path.home() / ".claude/sessions")
    try:
        data = json.loads((base / f"{pid}.json").read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None
