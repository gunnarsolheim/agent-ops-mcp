#!/usr/bin/env python3
"""Orphan sweep: which checkouts hold work nobody is looking after?

    orphan_sweep.py [root ...] [--fetch] [--ack FILE] [--dry-run]

For every git checkout directly under each root (default ~/src), it reports:
  - dirty files that no RUNNING session made: an ended session's, or unattributed
    (scripts/dirty_by_session.py decides, from the transcripts). An unattributed file that a running
    session's shell command wrote (its "(wrote)" hint) counts as that session's work in progress;
  - unpushed commits of an ended session, or unattributed (scripts/unpushed_by_session.py);
  - how far the branch is behind its upstream, as of the last fetch (`--fetch` refreshes it).
A running session's work in progress is not an orphan and is only counted.

Journal, no alert: one row per checkout that has anything to report, resource `sweep-<repo>`, and one
`orphan-sweep` row per run. `agent-ops session-start` shows the last run's row for the repo a session
starts in, so the next session there sees it. Run it from cron (nightly is enough).

The ack file (default ~/.config/agent-ops/sweep-ack: one repo name per line, `#` comments) lists
trees that are dirty on purpose. Their dirty files are not reported; their unpushed commits still are.

Exit 0 always, unless the arguments are wrong (2): a sweep that finds orphans has done its job.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))
from agent_ops.lib import AgentOps  # noqa: E402

SWEEP_SID = "orphan-sweep"          # a session id no transcript has: every real session reads as "another"
DIRTY = re.compile(r"(\d+) file\(s\): (\d+) yours, (\d+) a running session's, (\d+) an ended session's, (\d+) unattributed")
UNPUSHED = re.compile(r"(\d+) commit\(s\) would be pushed — (\d+) yours, (\d+) other running sessions', "
                      r"(\d+) ended sessions', (\d+) unattributed")
NAME_OK = re.compile(r"[^A-Za-z0-9_-]")
FILE_LINE = re.compile(r"^  \S.*?  UNKNOWN: .*; shell: (?P<hint>.+)$")


def shell_written_by_running(out: str) -> int:
    """Unattributed files whose shell hint says a RUNNING session's command wrote them (seen:
    a session's own heredoc/sed output read as orphans). An ended session reads "ended session <id>"; a hint
    that only names the file (a read) does not count, so a peer's `cat` cannot hide a real orphan."""
    n = 0
    for line in out.splitlines():
        m = FILE_LINE.match(line)
        if m and any(e.endswith(" (wrote)") and not e.startswith(("ended session", "you"))
                     for e in (x.strip() for x in m["hint"].split(", "))):
            n += 1
    return n


def git(repo: Path, *args: str, timeout: float = 30) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=timeout)


def script(name: str, *args: str) -> str:
    env = dict(os.environ, CLAUDE_CODE_SESSION_ID=SWEEP_SID)
    env.pop("CLAUDE_CODE_MESSAGING_SOCKET", None)   # else a session running the sweep by hand is the caller
    p = subprocess.run([sys.executable, str(HERE / name), *args], capture_output=True, text=True,
                       timeout=600, env=env, cwd="/")
    return p.stdout


def read_ack(path: Path) -> set[str]:
    if not path.exists():
        return set()
    return {line.split("#", 1)[0].split()[0] for line in path.read_text().splitlines()
            if line.split("#", 1)[0].strip()}


def sweep_repo(repo: Path, *, fetch: bool, acked: bool) -> dict:
    r = {"repo": repo.name, "path": str(repo), "dirty": 0, "dirty_running": 0, "dirty_shell": 0, "dirty_orphan": 0, "dirty_ended": 0,
         "ahead": 0, "unpushed_orphan": 0, "unpushed_ended": 0, "behind": 0, "acked": acked, "error": ""}
    if fetch:
        git(repo, "fetch", "-q", timeout=60)
    status = git(repo, "status", "--porcelain")
    if status.returncode != 0:
        r["error"] = status.stderr.strip()[:120]
        return r
    if status.stdout.strip() and not acked:
        out = script("dirty_by_session.py", str(repo))
        m = DIRTY.search(out)
        if m:
            total, _yours, running, ended, unattributed = map(int, m.groups())
            shelled = shell_written_by_running(out)
            r.update(dirty=total, dirty_running=running + shelled, dirty_shell=shelled,
                     dirty_orphan=ended + unattributed - shelled, dirty_ended=ended)
        else:
            r["dirty"] = len(status.stdout.splitlines())
            r["error"] = "dirty_by_session gave no summary"
    counts = git(repo, "rev-list", "--left-right", "--count", "@{upstream}...HEAD")
    if counts.returncode == 0:
        r["behind"], r["ahead"] = map(int, counts.stdout.split())
    if r["ahead"]:
        m = UNPUSHED.search(script("unpushed_by_session.py", str(repo)))
        if m:
            _n, _yours, _running, ended, unattributed = map(int, m.groups())
            r.update(unpushed_orphan=ended + unattributed, unpushed_ended=ended)
    return r


def describe(r: dict) -> str:
    parts = []
    if r["dirty_orphan"]:
        parts.append(f"{r['dirty_orphan']} dirty file(s) no running session made ({r['dirty_ended']} an ended session's)")
    if r["unpushed_orphan"]:
        parts.append(f"{r['unpushed_orphan']} unpushed commit(s) no running session made ({r['unpushed_ended']} an ended session's)")
    head = ("ORPHANS: " + "; ".join(parts)) if parts else "no orphans"
    info = []
    if r["dirty_running"]:
        info.append(f"{r['dirty_running']} dirty file(s) of a running session"
                    + (f" ({r['dirty_shell']} written by its shell)" if r["dirty_shell"] else ""))
    if r["ahead"]:
        info.append(f"{r['ahead']} unpushed")
    if r["behind"]:
        info.append(f"{r['behind']} behind upstream (last fetch)")
    if r["acked"]:
        info.append("dirty files acknowledged (sweep-ack)")
    if r["error"]:
        info.append(f"error: {r['error']}")
    return head + (" · " + ", ".join(info) if info else "")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("roots", nargs="*", default=[str(Path.home() / "src")])
    ap.add_argument("--fetch", action="store_true", help="git fetch each checkout first (network)")
    ap.add_argument("--ack", default=str(Path.home() / ".config/agent-ops/sweep-ack"))
    ap.add_argument("--dry-run", action="store_true", help="print, journal nothing")
    ap.add_argument("--db", default=None, help="journal DB (default: $AGENT_OPS_DB, else the machine journal); "
                                               "give a scratch DB for a scratch root so test rows stay out")
    args = ap.parse_args(argv)
    ack = read_ack(Path(args.ack))
    repos = sorted({p.parent.resolve() for root in args.roots for p in Path(root).glob("*/.git")})
    results = [sweep_repo(r, fetch=args.fetch, acked=r.name in ack) for r in repos]
    flagged = [r for r in results if r["dirty_orphan"] or r["unpushed_orphan"]]
    noted = [r for r in results if flagged.count(r) or r["dirty"] or r["ahead"] or r["behind"] or r["error"]]
    for r in noted:
        print(f"{r['repo']:<24} {describe(r)}")
    summary = (f"{len(repos)} checkout(s) swept, {len(flagged)} with orphans"
               + (": " + ", ".join(r["repo"] for r in flagged) if flagged else ""))
    print(summary)
    if not args.dry_run:
        ops = AgentOps(args.db)
        try:
            for r in noted:   # the full path: a scratch repo named like a real one stays tellable apart
                ops.log_event("sweep-" + NAME_OK.sub("_", r["repo"])[:58], SWEEP_SID, f"{describe(r)} [{r['path']}]")
            ops.log_event("orphan-sweep", SWEEP_SID, summary)
        finally:
            ops.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
