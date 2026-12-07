#!/usr/bin/env python3
"""Retroactive baseline for the push hook (PLAN-2026-10.md §4, M1/M2 control).

Before the hooks (installed 2026-09-30), nothing journaled what a push carried.
But the clone's reflog for the remote-tracking branch records every push
("update by push", old..new, timestamp), and the transcripts of that period
still show which session made each commit (git's "[main 1a2b3c4]" line, or
the `git commit` command with the subject) and which session ran `git push`
when. So for a window we can count, per repo:

  pushes; pushes whose commits came from >1 session; pushes that shipped a
  commit made by a session other than the pusher; commits shipped, by
  attribution (pusher's own / another session's / unattributed).

"Another session" here includes sessions that had ended by push time: the
registry is gone, so running-vs-ended can't be told. Compare with the hook's
"other running + ended" shipped counts, not with FAIL alone.

    retro_baseline.py <repo>… [--since 2026-09-01] [--until 2026-09-30]

Reads only. Pusher = the session whose transcript has a `git push` tool call
within ±3 min of the reflog time with that repo as cwd (or naming it).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECTS = Path(os.environ.get("AGENT_OPS_CLAUDE_PROJECTS") or Path.home() / ".claude/projects")
COMMIT_OUT = re.compile(r"\[[^\]\s]+(?: \(root-commit\))? ([0-9a-f]{7,40})\] ")
PUSH_RE = re.compile(r"\bgit\b[^\n|;&]*\bpush\b")


def git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, text=True).stdout


def pushes(repo, since, until):
    branch = git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
    out = git(repo, "reflog", "show", "--date=iso-strict", f"--format=%H%x09%gd%x09%gs", f"origin/{branch}")
    entries = []
    for line in out.splitlines():
        sha, sel, msg = line.split("\t", 2)
        if not msg.startswith("update by push"):
            continue
        ts = datetime.fromisoformat(re.search(r"\{(.+?)\}", sel).group(1))
        entries.append((ts.astimezone(timezone.utc), sha))
    entries.sort()
    res = []
    for i, (ts, sha) in enumerate(entries):
        if not (since <= ts < until):
            continue
        prev = entries[i - 1][1] if i else None
        if prev is None:
            continue
        try:
            commits = [l.split("\t", 1) for l in git(repo, "log", "--format=%H%x09%s", f"{prev}..{sha}").splitlines()]
        except subprocess.CalledProcessError:
            continue
        res.append((ts, prev, sha, commits))
    return res


def index(since, until, repo_names):
    """One pass over the window's transcripts: commit evidence and push calls per session."""
    strong = defaultdict(set)      # sha7 -> sessions
    weak = defaultdict(set)        # subject -> sessions
    push_calls = []                # (ts, session, cwd, command)
    files = [f for f in PROJECTS.rglob("*.jsonl")
             if since.timestamp() - 86400 <= f.stat().st_mtime]
    for path in files:
        try:
            fh = path.open(errors="replace")
        except OSError:
            continue
        with fh:
            for line in fh:
                if '"tool_use"' not in line and '"tool_result"' not in line:
                    continue
                if "git" not in line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                sid = obj.get("sessionId")
                if not sid:
                    continue
                msg = obj.get("message") or {}
                content = msg.get("content") if isinstance(msg, dict) else None
                if not isinstance(content, list):
                    continue
                for b in content:
                    if not isinstance(b, dict):
                        continue
                    if b.get("type") == "tool_result":
                        c = b.get("content")
                        texts = [c] if isinstance(c, str) else [p.get("text", "") for p in c if isinstance(p, dict)] if isinstance(c, list) else []
                        for t in texts:
                            for m in COMMIT_OUT.finditer(t):
                                strong[m.group(1)[:7]].add(sid)
                    elif b.get("type") == "tool_use":
                        cmd = (b.get("input") or {}).get("command")
                        if not isinstance(cmd, str):
                            continue
                        if "git commit" in cmd:
                            for m in re.finditer(r"-m\s+(?:\"([^\"]{12,80})|'([^']{12,80}))", cmd):
                                weak[(m.group(1) or m.group(2))[:40]].add(sid)
                        if PUSH_RE.search(cmd) and "--dry-run" not in cmd:
                            ts = obj.get("timestamp")
                            try:
                                t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                            except (AttributeError, ValueError):
                                continue
                            push_calls.append((t, sid, obj.get("cwd") or "", cmd))
    return strong, weak, push_calls


def main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument("repos", nargs="+")
    ap.add_argument("--since", default="2026-09-01")
    ap.add_argument("--until", default="2026-09-30")
    a = ap.parse_args(argv)
    since = datetime.fromisoformat(a.since).replace(tzinfo=timezone.utc)
    until = datetime.fromisoformat(a.until).replace(tzinfo=timezone.utc)
    names = [Path(r).resolve().name for r in a.repos]
    strong, weak, push_calls = index(since, until, names)
    print(f"window {a.since} → {a.until}; transcript evidence: {len(strong)} commit hashes, {len(weak)} commit subjects, {len(push_calls)} push calls")
    grand = Counter()
    for repo in a.repos:
        repo = str(Path(repo).resolve())
        name = Path(repo).name
        rows = pushes(repo, since, until)
        c = Counter()
        for ts, prev, sha, commits in rows:
            c["pushes"] += 1
            # pusher: nearest push call within 3 min whose cwd is in the repo or names it
            cands = [(abs((t - ts).total_seconds()), sid) for t, sid, cwd, cmd in push_calls
                     if abs((t - ts).total_seconds()) <= 180 and (cwd.startswith(repo) or name in cmd or name in cwd)]
            pusher = min(cands)[1] if cands else None
            if pusher is None:
                c["pusher unknown"] += 1
            sessions = set()
            own = other = unknown = 0
            for full, subj in commits:
                s = strong.get(full[:7]) or weak.get(subj[:40]) or set()
                if len(s) == 1:
                    sessions |= s
                    if pusher and pusher in s:
                        own += 1
                    elif pusher:
                        other += 1
                    else:
                        unknown += 1
                else:
                    unknown += 1
            c["commits"] += len(commits)
            c["commits own"] += own
            c["commits other"] += other
            c["commits unattributed"] += unknown
            if len(sessions) > 1:
                c["pushes multi-session"] += 1
            if other:
                c["pushes shipping another session's commit"] += 1
        grand.update(c)
        print(f"\n{name}: " + ", ".join(f"{k} {v}" for k, v in c.items()))
    print("\nALL: " + ", ".join(f"{k} {v}" for k, v in grand.items()))
    if grand["commits"]:
        att = grand["commits"] - grand["commits unattributed"]
        print(f"attributed share {att}/{grand['commits']} = {100 * att / grand['commits']:.0f} %; "
              f"pushes shipping another session's commit {grand[chr(112)+'ushes shipping another session'+chr(39)+'s commit']}/{grand['pushes']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
