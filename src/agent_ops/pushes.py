"""Is a `git push` of this repo running right now?

A commit made while another push of the same repo runs moves the branch under
that push. The push still sends the sha it resolved first, but a pre-push hook
that re-reads the branch at its end sees it moved and refuses. That happened
when one session's commit landed in a repo while a peer session was pushing
it, and nothing in agent-ops looked.

Read from /proc (Linux only; elsewhere the answer is "unknown"): a process
counts as a push when its argv is `git … push …` / `git-push`, or runs a hook
file named pre-push or pre-push.local, and its working directory belongs to the
same repository (the same git common dir, so a linked worktree counts too).
The subshells of one hook and the hook under its own `git push` are one push:
only the outermost matching process is reported. The caller's own ancestors are
skipped (a hook that commits from inside its own push is not a second push).
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

HOOK_NAMES = {"pre-push", "pre-push.local"}
SHELLS = {"sh", "bash", "dash", "zsh", "ksh"}


def _proc() -> Path:
    return Path(os.environ.get("AGENT_OPS_PROC") or "/proc")


def _sessions_dir() -> Path:
    return Path(os.environ.get("AGENT_OPS_CLAUDE_SESSIONS") or Path.home() / ".claude/sessions")


def _common_dir(path: str | Path) -> str | None:
    p = subprocess.run(["git", "-C", str(path), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                       capture_output=True, text=True)
    return os.path.realpath(p.stdout.strip()) if p.returncode == 0 and p.stdout.strip() else None


def _stat(pid: str) -> tuple[str, int] | None:
    """(ppid, starttime in clock ticks) from /proc/<pid>/stat, or None."""
    try:
        text = (_proc() / pid / "stat").read_text()
    except OSError:
        return None
    f = text.rsplit(")", 1)[-1].split()
    try:
        return f[1], int(f[19])
    except (IndexError, ValueError):
        return None


def _argv(pid: str) -> list[str]:
    try:
        raw = (_proc() / pid / "cmdline").read_bytes()
    except OSError:
        return []
    return [a.decode(errors="replace") for a in raw.split(b"\0") if a]


def is_push_argv(argv: list[str]) -> bool:
    if not argv:
        return False
    # git runs a hook through its shebang: argv is [/bin/bash, <hooks>/pre-push, remote, url]. Only the
    # interpreter's script counts, so `pgrep -af pre-push` or `vim pre-push` is no push.
    if os.path.basename(argv[0]) in HOOK_NAMES:
        return True
    if os.path.basename(argv[0]) in SHELLS and len(argv) > 1 and os.path.basename(argv[1]) in HOOK_NAMES:
        return True
    exe = os.path.basename(argv[0])
    if exe == "git-push":
        return True
    if exe != "git":
        return False
    i = 1
    while i < len(argv):                                           # skip git's own options: git -C dir -c k=v push
        a = argv[i]
        if a in ("-C", "-c", "--git-dir", "--work-tree", "--namespace"):
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        return a == "push"
    return False


def _git_C(argv: list[str]) -> str | None:
    if argv and os.path.basename(argv[0]) == "git":
        for i, a in enumerate(argv[1:-1], 1):
            if a == "-C":
                return argv[i + 1]
    return None


def _ancestors(pid: str) -> list[str]:
    out, seen = [], set()
    while pid and pid not in ("0", "1") and pid not in seen:
        seen.add(pid)
        out.append(pid)
        st = _stat(pid)
        if not st:
            break
        pid = st[0]
    return out


def _session_of(chain: list[str]) -> tuple[str | None, str | None]:
    """(sessionId, name) of the nearest Claude session among these pids
    (~/.claude/sessions/<pid>.json), or (None, None): a person or cron."""
    for pid in chain:
        try:
            d = json.loads((_sessions_dir() / f"{pid}.json").read_text())
        except (OSError, ValueError):
            continue
        if isinstance(d, dict):
            return d.get("sessionId"), (d.get("name") or pid)
    return None, None


def _age_s(start_ticks: int) -> int | None:
    try:
        uptime = float((_proc() / "uptime").read_text().split()[0])
        return max(0, int(uptime - start_ticks / os.sysconf("SC_CLK_TCK")))
    except (OSError, ValueError, IndexError):
        return None


def running_pushes(repo: str | Path) -> list[dict] | None:
    """The pushes of `repo` running now, outermost process each; None when it
    cannot be read here (no /proc, or `repo` is no git repo)."""
    proc = _proc()
    if not (proc / "self").exists() and not os.environ.get("AGENT_OPS_PROC"):
        return None
    want = _common_dir(repo)
    if not want:
        return None
    mine = set(_ancestors(str(os.getpid())))
    cand: dict[str, list[str]] = {}
    for d in proc.iterdir():
        if d.name.isdigit() and d.name not in mine:
            argv = _argv(d.name)
            if is_push_argv(argv):
                cand[d.name] = argv
    hits = {}
    for pid, argv in cand.items():
        try:
            cwd = os.readlink(proc / pid / "cwd")
        except OSError:
            continue
        c = _git_C(argv)
        where = os.path.join(cwd, c) if c else cwd
        if _common_dir(where) == want:
            hits[pid] = argv
    out = []
    for pid, argv in hits.items():
        chain = _ancestors(pid)
        if any(p in hits for p in chain[1:]):                      # a subshell or the hook under a reported push
            continue
        st = _stat(pid)
        sid, name = _session_of(chain)
        out.append({"pid": pid, "argv": argv, "age_s": _age_s(st[1]) if st else None,
                    "session_id": sid, "session": name})
    return sorted(out, key=lambda r: int(r["pid"]))


def describe(r: dict, me: str | None = None) -> str:
    who = r["session"] or "no Claude session (a person or cron)"
    if me and r["session_id"] == me:                        # keep the name: a copied line must still say who
        who = f"you ({r['session']})" if r["session"] else "you"
    cmd = " ".join(os.path.basename(a) if i == 0 else a for i, a in enumerate(r["argv"][:6]))
    age = f", for {r['age_s']} s" if r["age_s"] is not None else ""
    return f"pid {r['pid']} ({cmd}) by {who}{age}"


def wait_hint() -> str:
    return ("a commit now moves the branch under that push; a pre-push that re-reads the branch may refuse it. "
            "Wait until it ends (agent-ops push-running <repo>), or ask that session.")


def until_done(repo: str | Path, timeout: float, poll: float = 2.0) -> list[dict] | None:
    """Wait up to `timeout` s for the repo's pushes to end; returns what still runs."""
    end = time.monotonic() + timeout
    while True:
        r = running_pushes(repo)
        if not r or time.monotonic() >= end:
            return r
        time.sleep(poll)
