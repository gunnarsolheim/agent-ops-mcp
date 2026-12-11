"""`agent-ops sessions`: the Claude sessions running on this host, for the user (and for a session
deciding whom to ask). Per session: name, busy/idle/waiting (+ what it waits for), uptime, kind and repo;
the first line of its last reply; agent-ops claims held;
unpushed commits carrying its Agent-Session trailer; who it messaged and heard from in a window.
Claims held by sessions that are no longer running are flagged. Read-only.

Sources: Claude Code's registry (`~/.claude/sessions/<pid>.json`, the one ListAgents reads; env
AGENT_OPS_CLAUDE_SESSIONS), the transcripts (`~/.claude/projects`; AGENT_OPS_CLAUDE_PROJECTS), the
DB, and `git log @{u}..HEAD` in each session's cwd.

Transcript facts this relies on (checked against Claude Code 2.1.x):
- An incoming message appears up to three times: a `queue-operation` enqueue (`content`), an
  `attachment` (`attachment.prompt`) and the user turn. Counted once, by (sender, first 120 chars).
  Tool output is never read: it can quote other sessions' messages.
- An outgoing `SendMessage` may address a socket (`uds:/tmp/cc-socks-1000/<pid>.sock`); it is
  mapped to a name through the registry's messagingSocketPath.
- `/clear` starts a new transcript (new sessionId, same pid) whose early lines carry
  `SessionStart:clear` (seen as late as line 46, after mode, file-history snapshots and the
  /clear command record, so the first 100 lines are scanned), and nothing links it to the old file.
  The walk back picks the file in the same project dir, modified since the pid started, that ended
  last before the new one began, excluding other running sessions' current files. The old file may
  have BEGUN before the pid started (a resumed session), so its first timestamp is not a filter.
  Heuristic: another session that ended in that dir just before the /clear could be picked instead.
"""
from __future__ import annotations

import calendar
import json
import os
import re
import subprocess
import time
from collections import Counter
from pathlib import Path

from .identity import _proc_start

MSG = re.compile(r'<cross-session-message from="[^"]*" from-name="([^"]+)"[^>]*>(.{0,120})', re.S)


def _sessions_dir() -> Path:
    return Path(os.environ.get("AGENT_OPS_CLAUDE_SESSIONS") or Path.home() / ".claude/sessions")


def _projects_dir() -> Path:
    return Path(os.environ.get("AGENT_OPS_CLAUDE_PROJECTS") or Path.home() / ".claude/projects")


def registry() -> list[dict]:
    """Every readable session file, running or not."""
    out = []
    for f in sorted(_sessions_dir().glob("*.json")):
        try:
            d = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(d, dict) and d.get("pid") and d.get("name"):
            out.append(d)
    return out


def running(reg: list[dict]) -> list[dict]:
    """Sessions whose pid runs and started when the session registered (a reused pid is not it)."""
    live = [d for d in reg if _proc_start(str(d["pid"])) not in (None, "unreadable")
            and (d.get("procStart") is None or _proc_start(str(d["pid"])) == str(d["procStart"]))]
    return sorted(live, key=lambda d: d.get("startedAt", 0))


def _ts(o: dict) -> int | None:
    t = o.get("timestamp")
    try:
        return calendar.timegm(time.strptime(t[:19], "%Y-%m-%dT%H:%M:%S")) if t else None
    except ValueError:
        return None


def _span(path: Path) -> tuple[int | None, int | None, bool]:
    """(first ts, last ts, began with /clear)."""
    first = last = None
    cleared = False
    with open(path, errors="replace") as fh:
        for i, line in enumerate(fh):
            if i < 100 and "SessionStart:clear" in line:
                cleared = True
            if '"timestamp"' in line:
                try:
                    t = _ts(json.loads(line))
                except ValueError:
                    continue
                if t:
                    first = first or t
                    last = max(last or t, t)
    return first, last, cleared


def transcripts(d: dict, others: set[str]) -> list[Path]:
    """The session's transcripts, newest first (see the module doc on /clear)."""
    proj = _projects_dir() / re.sub(r"[^A-Za-z0-9]", "-", d.get("cwd", ""))
    cur = proj / f"{d.get('sessionId')}.jsonl"
    if not cur.exists():
        return []
    start = d.get("startedAt", 0) / 1000
    spans = {f: _span(f) for f in proj.glob("*.jsonl")
             if f.stem not in others and f.stat().st_mtime >= start - 60}
    chain = [cur]
    while spans.get(cur, (None, None, False))[2] and spans[cur][0]:
        began = spans[cur][0]
        cands = [(began - v[1], f) for f, v in spans.items()
                 if f not in chain and v[0] and v[1] and v[1] <= began]
        if not cands:
            break
        cur = min(cands)[1]
        chain.append(cur)
    return chain


def _incoming_text(o: dict) -> str:
    t = o.get("type")
    if t == "queue-operation" and o.get("operation") == "enqueue":
        txt = o.get("content")
    elif t == "attachment":
        txt = (o.get("attachment") or {}).get("prompt")
    elif t == "user":
        c = (o.get("message") or {}).get("content")
        txt = c if isinstance(c, str) else " ".join(
            b.get("text", "") for b in c or [] if isinstance(b, dict) and b.get("type") == "text")
    else:
        txt = None
    return txt if isinstance(txt, str) else ""


def messages(files: list[Path], since: float, sock_names: dict[str, str]) -> tuple[Counter, Counter]:
    """(sent-to, received-from) counters for messages at or after `since` (epoch seconds).
    A SendMessage whose tool_result is an error (a PreToolUse hook refused it, a denied call) was never
    delivered and is not counted (otherwise a session with 3 hook-refused sends reads as 20 sent, not 17)."""
    sends: dict[str, str] = {}
    failed: set[str] = set()
    got, seen = Counter(), set()
    for f in files:
        with open(f, errors="replace") as fh:
            for line in fh:
                is_err = '"is_error":true' in line or '"is_error": true' in line
                if '"SendMessage"' not in line and "cross-session-message" not in line and not is_err:
                    continue
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                c = (o.get("message") or {}).get("content")
                if is_err and isinstance(c, list):
                    failed.update(b.get("tool_use_id") for b in c
                                  if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("is_error"))
                t = _ts(o)
                if t is not None and t < since:
                    continue
                if o.get("type") == "assistant" and isinstance(c, list):
                    for b in c:
                        if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == "SendMessage":
                            to = str((b.get("input") or {}).get("to", "?")).split(" [")[0]
                            sends[b.get("id") or f"noid-{len(sends)}"] = sock_names.get(to.removeprefix("uds:"), to)
                for m in MSG.finditer(_incoming_text(o)):
                    if m.groups() not in seen:
                        seen.add(m.groups())
                        got[m.group(1)] += 1
    sent = Counter(to for tid, to in sends.items() if tid not in failed)
    return sent, got


def _unpushed(cwd: str, sid: str) -> tuple[str | None, int | None]:
    top = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if top.returncode:
        return None, None
    repo = top.stdout.strip().rsplit("/", 1)[-1]
    log = subprocess.run(["git", "-C", cwd, "log", "@{u}..HEAD",
                          "--format=%h%x09%(trailers:key=Agent-Session,valueonly)"], capture_output=True, text=True)
    if log.returncode:
        return repo, None
    return repo, sum(1 for line in log.stdout.splitlines() if sid and sid in line)


def _ago(ms: float) -> str:
    s = max(0.0, time.time() - ms / 1000)
    return f"{s / 86400:.0f}d" if s >= 86400 else f"{s / 3600:.0f}h" if s >= 3600 else f"{s / 60:.0f}m"


def _fmt(cnt: Counter) -> str:
    return ", ".join(f"{k}×{v}" for k, v in cnt.most_common()) or "-"


def last_said(path: Path, tail: int = 512 * 1024) -> tuple[str | None, int | None]:
    """(first line of the session's last assistant text, its epoch ts) from the transcript's tail.
    Thinking, tool calls and sidechain (subagent) turns are skipped; None when the tail has none."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - tail))
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None, None
    for line in reversed(lines):
        if '"assistant"' not in line or '"text"' not in line:
            continue
        try:
            o = json.loads(line)
        except ValueError:
            continue
        c = (o.get("message") or {}).get("content")
        if o.get("type") != "assistant" or o.get("isSidechain") or not isinstance(c, list):
            continue
        for b in reversed(c):
            txt = b.get("text", "") if isinstance(b, dict) and b.get("type") == "text" else ""
            first = next((line.strip() for line in txt.splitlines() if line.strip()), "")
            if first:
                return first, _ts(o)
    return None, None


def collect(ops, hours: float = 24) -> dict:
    """The data behind `sessions`, as plain dicts (also the `--json` output)."""
    reg = registry()
    rows = running(reg)
    sock_names = {d["messagingSocketPath"]: d["name"] for d in reg if d.get("messagingSocketPath")}
    sock_names.update({d["messagingSocketPath"]: d["name"] for d in rows if d.get("messagingSocketPath")})
    claims: dict[str, list[str]] = {}
    for row in ops.status(None):
        claims.setdefault(row.owner.rsplit("/", 1)[-1], []).append(
            f"{row.resource} ({'EXPIRED' if row.expired else 'until ' + (row.until or '-')[11:16] + 'Z'})")
    since = time.time() - hours * 3600
    out = []
    for d in rows:
        others = {r.get("sessionId") for r in rows if r is not d}
        files = transcripts(d, others)
        sent, got = messages(files, since, sock_names)
        repo, mine = _unpushed(d.get("cwd", "."), d.get("sessionId", ""))
        said, said_at = last_said(files[0]) if files else (None, None)
        out.append({
            "name": d["name"], "pid": d["pid"], "status": d.get("status", "?"),
            "waitingFor": d.get("waitingFor"), "statusSince": (d.get("statusUpdatedAt") or 0) / 1000 or None,
            "startedAt": d.get("startedAt", 0) / 1000, "kind": d.get("kind", ""), "repo": repo,
            "cwd": d.get("cwd"), "tmux": d.get("tmux"), "transcripts": len(files),
            "claims": claims.get(str(d["pid"]), []), "unpushed": mine or 0,
            "lastSaid": said, "lastSaidAt": said_at, "sent": dict(sent), "from": dict(got)})
    live = {str(d["pid"]) for d in rows}
    orphan = {pid: held for pid, held in claims.items() if pid not in live}
    return {"at": time.time(), "hours": hours, "sessions": out, "orphanClaims": orphan}


def _state(s: dict) -> str:
    if s["status"] == "waiting":
        return f"WAITING: {s.get('waitingFor') or '?'}"
    return s["status"]


def overview(ops, hours: float = 24) -> list[str]:
    data = collect(ops, hours)
    ss = data["sessions"]
    you = [s["name"] for s in ss if s["status"] in ("waiting", "idle")]
    out = [f"{len(ss)} Claude session(s) running · messages over the last {hours:g} h",
           f"waiting on you: {len(you)} of {len(ss)}" + (f" ({', '.join(you)})" if you else ""), ""]
    for s in ss:
        since = f" {_ago(s['statusSince'] * 1000)}" if s["statusSince"] else ""
        out.append(f"{s['name']:<24} {_state(s) + since:<10} up {_ago(s['startedAt'] * 1000):>4}  "
                   f"{s['kind']}  {s['repo'] or s['cwd']}"
                   + (f"  ({s['transcripts']} transcripts: /clear)" if s["transcripts"] > 1 else ""))
        if s["lastSaid"]:
            said = s["lastSaid"] if len(s["lastSaid"]) <= 110 else s["lastSaid"][:109] + "…"
            age = f" ({_ago(s['lastSaidAt'] * 1000)} ago)" if s["lastSaidAt"] else ""
            out.append(f"    last: {said}{age}")
        if s["claims"]:
            out.append("    claims: " + "; ".join(s["claims"]))
        if s["unpushed"]:
            out.append(f"    unpushed commits: {s['unpushed']}")
        out.append(f"    sent → {_fmt(Counter(s['sent']))}")
        out.append(f"    from ← {_fmt(Counter(s['from']))}")
    for pid, held in data["orphanClaims"].items():
        if pid.isdigit():
            out.append(f"⚠ claims held by a session that is not running (pid {pid}): {'; '.join(held)}")
        else:
            out.append(f"claims held by {pid} (not a session): {'; '.join(held)}")
    return out
