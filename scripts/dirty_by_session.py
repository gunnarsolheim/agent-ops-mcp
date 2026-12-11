#!/usr/bin/env python3
"""Which Claude session changed each uncommitted file?

In a checkout that several sessions share, a dirty file may be yours, a
running peer's work in progress, or left behind by a session that has ended.
`git status` can't tell them apart. Asked for after a session started with
two modified files nobody could attribute. The same
engine serves the commit-time warning in githooks/prepare-commit-msg.

    dirty_by_session.py <repo>                 every dirty or untracked file
    dirty_by_session.py <repo> --staged        only what the next commit takes
    dirty_by_session.py <repo> -- <path>...    these paths
    … --running-only                           read only running sessions' transcripts
                                               (fast; what the commit hook uses)
    … --strict                                 allow-list mode, see below
                                               (hook: `git config agentops.strict true`)

A file is attributed to the sessions whose transcripts show an Edit, Write,
MultiEdit or NotebookEdit call on it since the file's last commit (for a
file never committed: ever). 🚨 Changes made through the shell — sed, cp, a
script, `git checkout` — leave no such call, so those files read UNKNOWN,
never "nobody's". For those, the sessions whose shell commands NAME the file
since its last commit are listed as a hint ("shell: …"), marked "(wrote)" when
the command writes it (redirect, sed -i, cp, a script given the path). That is
a guess (`cat f` names it too), so it never changes the verdict or the exit code.

Subagents (Agent tool) write their own transcripts under
<sessionId>/subagents/agent-<id>.jsonl. Their edits count as their parent
session's, except that the caller's own background agent that is still
running reads OTHER: committing its half-written file is the same mistake as
committing a peer's. "Still running" = the parent is
running, the parent's transcript has no completion notice for the agent after
the agent's last line, and that line is under AGENT_IDLE old.

--strict (an allow-list): what this session did
not write is suspect, not quiet. A file no session edited (UNKNOWN) reads
SUSPECT, and so does a file that is yours but whose diff has added or removed
lines that none of your Edit/Write calls wrote (a peer's sed cleanup riding
along in your four-line fix). Lines are compared
stripped; a Write of the whole file accounts for every removed line. Both
exit 1. Opt-in per repo.
A file your OWN shell command wrote (sed -i, > f, cp/mv/tee, a heredoc script with write_text/open(..,'w'),
…) reads NOTE instead of SUSPECT, and doesn't fail: in one repo 4 of 6 commits were
script-made and a warning on most commits gets ignored. It stays SUSPECT when a running peer's shell
named the file too (the peer may have written lines into it), or when a peer edited it (OTHER).

Exit codes (as unpushed_by_session.py; register with unknown_exit_codes = [3]):
  0  nothing dirty, or every dirty file is only the caller's        → OK
  1  a RUNNING other session (or the caller's running background
     agent) edited at least one of them; with --strict, also SUSPECT → FAIL
  3  some file is unattributed or only an ENDED session's, or the
     caller is unknown                                               → UNKNOWN
  2  git itself failed                                               → FAIL
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from unpushed_by_session import PROJECTS, _blocks, caller_session, live_sessions, run_checked  # noqa: E402

EDIT_TOOLS = {"Edit": "file_path", "Write": "file_path", "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}
AGENT_IDLE = 3600   # s. 2 of 245 agents here wrote on after their completion notice (resumed); without
                    # this they would read running for as long as the parent lives.


def git(repo: str, *args: str) -> str:
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, text=True).stdout


def target_files(repo: str, argv: list[str]) -> list[str]:
    """Repo-relative paths to attribute."""
    if "--" in argv:
        return [p for p in argv[argv.index("--") + 1:] if p]
    if "--staged" in argv:
        # --no-renames: a staged rename lists its deleted source too (half a rename)
        return [p for p in git(repo, "diff", "--cached", "--name-only", "--no-renames", "-z").split("\0") if p]
    out, entries = [], git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all").split("\0")
    i = 0
    while i < len(entries):
        e = entries[i]
        if len(e) > 3:
            out.append(e[3:])
            if e[0] in "RC":            # a rename/copy is followed by its source path
                i += 1
        i += 1
    return out


def last_commit_time(repo: str, path: str) -> float:
    t = git(repo, "log", "-1", "--format=%ct", "--", path).strip()
    return float(t) if t else 0.0


def _lines(text) -> set[str]:
    return {s.strip() for s in text.splitlines() if s.strip()} if isinstance(text, str) else set()


# An Edit often replaces part of a line, so its new_string is a fragment of the line git shows. Matching
# whole lines only flagged those as SUSPECT (five reports in one week; one Edit appending a
# sentence to a long line, and a line built by two stacked Edits). A diff line is also explained when it
# CONTAINS one of the session's fragments — at least FRAGMENT_MIN chars, so a `}` or `)` cannot explain
# an unrelated line.
FRAGMENT_MIN = 12


def unexplained(diff: set[str], mine: set[str]) -> set[str]:
    """The diff lines that neither equal nor contain a line/fragment from the session's Edit/Write calls."""
    frags = [f for f in mine if len(f) >= FRAGMENT_MIN]
    return {line for line in diff if line not in mine and not any(f in line for f in frags)}


@dataclass
class Seen:
    """What the transcripts show for one file since its last commit."""
    by: dict[str, float] = field(default_factory=dict)                  # sessionId → last edit (own thread)
    agents: dict[tuple[str, str], float] = field(default_factory=dict)  # (sessionId, agentId) → last edit
    shell: set[str] = field(default_factory=set)                        # sessionIds whose shell named it
    shell_writes: set[str] = field(default_factory=set)                 # … and that command wrote it
    added: dict[str, set[str]] = field(default_factory=dict)            # sessionId → lines it wrote
    removed: dict[str, set[str]] = field(default_factory=dict)          # sessionId → lines it replaced
    whole: set[str] = field(default_factory=set)                        # sessionIds that Wrote the file

    def editors(self) -> dict[str, float]:
        """sessionId → last edit, a subagent's counted as its parent's."""
        out = dict(self.by)
        for (sid, _), t in self.agents.items():
            out[sid] = max(t, out.get(sid, 0.0))
        return out


# A shell command that names a file AND writes it (strict-mode NOTE). Naming alone is not enough:
# `cat f`, `grep x f` and `git diff f` name it too, and counting those would hide a peer's shell edit
# in any file the committer merely looked at. Heredoc bodies are part of the
# Bash command text, so `python3 - <<EOF … Path("gen.md").write_text(…)` is seen.
_SCRIPT_WRITE = re.compile(r"write_text|write_bytes|\.write\(|open\([^)]*['\"][wax]\+?['\"]|json\.dump\("
                           r"|os\.replace\(|shutil\.(copy|move)|\.rename\(|\.unlink\(")


def shell_writes(cmd: str, name: str) -> bool:
    n = re.escape(name)
    return bool(re.search(rf">>?\s*['\"]?{n}", cmd)                                   # > f, >> f, cat > f <<EOF
                or re.search(rf"\b(sed|perl)\s+[^\n;&|]*(-i\b|-[a-hj-zA-Z]*i|--in-place)[^\n;&|]*{n}", cmd)
                or re.search(rf"\b(cp|mv|tee|install|rsync|patch|truncate|touch|rm|git\s+(mv|rm|checkout|restore))\b"
                             rf"[^\n;&|]*{n}", cmd)
                or _SCRIPT_WRITE.search(cmd))


def transcript_session(f: Path) -> str:
    """The sessionId a transcript belongs to. A subagent's is <sessionId>/subagents/agent-<id>.jsonl:
    filtering on the file name missed every subagent in --running-only."""
    return f.parent.parent.name if f.parent.name == "subagents" else f.stem


def _record(seen: Seen, name: str, inp: dict, sid: str) -> None:
    if name == "Write":
        seen.whole.add(sid)
        seen.added.setdefault(sid, set()).update(_lines(inp.get("content")))
        return
    pairs = inp.get("edits") if name == "MultiEdit" else [inp]
    for e in pairs if isinstance(pairs, list) else []:
        if isinstance(e, dict):
            seen.added.setdefault(sid, set()).update(_lines(e.get("new_string") or e.get("new_source")))
            seen.removed.setdefault(sid, set()).update(_lines(e.get("old_string")))


# `cd <dir>` in a command: relative names after it are under <dir>. Resolved
# from the transcript's cwd, one cd after another; ~ and $HOME expand. Any other variable
# (`cd $S/work`) can't be resolved from the transcript, so it is skipped: use absolute paths there.
_CD = re.compile(r"(?:^|[;&|(]|\n)\s*cd\s+(['\"]?)([^\s;&|'\")]+)\1")


def cd_dirs(cmd: str, cwd: str) -> list[str]:
    out, here = [], cwd
    for m in _CD.finditer(cmd):
        d = m.group(2)
        for h in ("${HOME}", "$HOME"):
            if d == h or d.startswith(h + "/"):
                d = str(Path.home()) + d[len(h):]
        d = os.path.expanduser(d)
        if "$" in d or "`" in d or not (os.path.isabs(d) or here):
            here = ""                                      # unknown from here on
            continue
        here = os.path.normpath(os.path.join(here, d))
        out.append(here)
    return out


def edits(paths: dict[str, float], top: str, only: set[str] | None = None
          ) -> tuple[dict[str, Seen], dict[tuple[str, str], Path]]:
    """(abs path → Seen, for edit calls after `paths[p]`; (sessionId, agentId) → its transcript).
    `only`: read just these sessions' transcripts, their subagents' included. The
    commit hook needs only running sessions, and ~/.claude/projects runs to
    gigabytes (4.9 GB on one machine)."""
    found = {p: Seen() for p in paths}
    agent_files: dict[tuple[str, str], Path] = {}
    if not paths or not PROJECTS.is_dir():
        return found, agent_files
    oldest = min(paths.values())
    rel = {p: str(Path(p).relative_to(top)) for p in paths}
    # A basename too: after `cd <subdir>` the command names the file relative to that subdir.
    needles = sorted({json.dumps(n)[1:-1] for r in rel.values() for n in (r, Path(r).name)})
    raw = [n.encode() for n in needles]
    for f in PROJECTS.rglob("*.jsonl"):
        if only is not None and transcript_session(f) not in only:
            continue
        try:
            if f.stat().st_mtime < oldest:
                continue
            data = f.read_bytes()
        except OSError:
            continue
        if not any(n in data for n in raw):     # cheap: most transcripts never name these files
            continue
        agent = f.stem.removeprefix("agent-") if f.parent.name == "subagents" else None   # its lines say isSidechain
        for line in data.decode(errors="replace").splitlines():
            if not any(n in line for n in needles):
                continue
            try:
                obj = json.loads(line)
                at = datetime.fromisoformat(obj["timestamp"].replace("Z", "+00:00")).timestamp()
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            sid = obj.get("sessionId")
            if not sid:
                continue
            for block in _blocks(obj, "tool_use"):
                inp = block.get("input") or {}
                key = EDIT_TOOLS.get(block.get("name"))
                target = inp.get(key) if key else None
                if target in found and at >= paths[target]:
                    seen = found[target]
                    if agent:
                        seen.agents[(sid, agent)] = max(at, seen.agents.get((sid, agent), 0.0))
                        agent_files[(sid, agent)] = f
                    else:
                        seen.by[sid] = max(at, seen.by.get(sid, 0.0))
                    _record(seen, block["name"], inp, sid)
                cmd = inp.get("command") if block.get("name") == "Bash" else None
                if isinstance(cmd, str):
                    for p, writes in shell_hits(cmd, obj.get("cwd", ""), top,
                                                {q: r for q, r in rel.items() if at >= paths[q]}):
                        found[p].shell.add(sid)
                        if writes:
                            found[p].shell_writes.add(sid)
    return found, agent_files


def shell_hits(cmd: str, cwd: str, top: str, rel: dict[str, str]) -> list[tuple[str, bool]]:
    """(abs path, does the command write it?) for each file of `rel` (abs → repo-relative) it names."""
    home = str(Path.home())
    tops = (top, top.replace(home, "~", 1), top.replace(home, "$HOME", 1))   # `cd ~/src/x && …`
    in_repo = any(t in cmd for t in tops) or _under(cwd, top)
    dirs = [d for d in (cwd, *cd_dirs(cmd, cwd)) if _under(d, top)]
    out = []
    for p, r in rel.items():
        names = [p, *([r] if in_repo else []), *(os.path.relpath(p, d) for d in dirs if _under(p, d) and p != d)]
        named = [n for n in dict.fromkeys(names) if n in cmd]
        if named:
            out.append((p, any(shell_writes(cmd, n) for n in named)))
    return out


def inflight_command() -> tuple[str, str] | None:
    """(command text, its shell's cwd) of the Bash call running this hook, if any. Claude Code writes a
    call to the transcript only after it returns, so `write … && git commit` in ONE call was invisible
    (confirmed by test). Its `bash -c` wrapper, a child of $CLAUDE_PID, has
    the text in `eval '…'`. That wrapper is Claude Code's, not a contract: anything missing → None."""
    claude = os.environ.get("CLAUDE_PID")
    pid = os.getppid()
    try:
        for _ in range(12):
            stat = Path(f"/proc/{pid}/stat").read_text()
            ppid = stat.rsplit(")", 1)[1].split()[1]
            if ppid == claude:
                argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
                text = argv[2].decode(errors="replace") if len(argv) > 2 and argv[1] == b"-c" else ""
                m = re.search(r"\beval ('(?:[^']|'\"'\"')*')", text)
                if not m:
                    return None
                return m.group(1)[1:-1].replace("'\"'\"'", "'"), os.readlink(f"/proc/{pid}/cwd")
            if ppid in ("0", "1"):
                return None
            pid = int(ppid)
    except (OSError, ValueError, IndexError):
        return None
    return None


def _under(p: str, d: str) -> bool:
    return bool(p) and (p == d or p.startswith(d.rstrip("/") + "/"))


def _last_ts(lines, needle: str | None = None) -> float | None:
    best = None
    for line in lines:
        if needle and needle not in line:
            continue
        try:
            t = datetime.fromisoformat(json.loads(line)["timestamp"].replace("Z", "+00:00")).timestamp()
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        best = t if best is None else max(best, t)
    return best


def agent_info(f: Path, parent_running: bool) -> tuple[bool, str]:
    """(still running?, a label) for a subagent transcript. See the module docstring."""
    try:
        desc = json.loads(f.with_name(f.stem + ".meta.json").read_text()).get("description") or ""
    except (OSError, ValueError, AttributeError):
        desc = ""
    label = f'agent "{desc}"' if desc else f"agent {f.stem.removeprefix('agent-')[:8]}"
    if not parent_running:
        return False, label
    try:
        last = _last_ts(f.read_text(errors="replace").splitlines())
    except OSError:
        return False, label
    if last is None or time.time() - last > AGENT_IDLE:
        return False, label
    aid = f.stem.removeprefix("agent-")
    try:
        parent = f.parent.parent.with_suffix(".jsonl").read_text(errors="replace").splitlines()
    except OSError:
        return True, label
    done = _last_ts((line for line in parent if "task-notification" in line), f"<task-id>{aid}</task-id>")
    return not (done is not None and done >= last), label


def diff_lines(top: str, path: str, staged: bool) -> tuple[set[str], set[str]] | None:
    """(added, removed) lines, stripped and without blanks, of what would be committed
    (--staged) or of the working tree against HEAD. None if git can't say."""
    try:
        if staged:
            out = git(top, "diff", "--cached", "-U0", "--no-renames", "--no-color", "--", path)
        else:
            if not git(top, "ls-files", "--", path).strip():          # untracked: all of it is new
                return _lines((Path(top) / path).read_text(errors="replace")), set()
            out = git(top, "diff", "HEAD", "-U0", "--no-renames", "--no-color", "--", path)
    except (subprocess.CalledProcessError, OSError):
        return None
    added, removed, hunk = set(), set(), False
    for line in out.splitlines():
        if line.startswith("diff --git"):
            hunk = False
        elif line.startswith("@@"):
            hunk = True
        elif hunk and line[:1] in "+-" and line[1:].strip():
            (added if line[0] == "+" else removed).add(line[1:].strip())
    return added, removed


# Claude Code writes a finished Edit/Write call to its transcript a few seconds late: in a probe,
# an Edit's lines appeared ~4 s after the edit, while a Bash call of the same response was still running.
# A commit read SUSPECT ("no Edit/Write by you") for an Edit made 1 s before it. So a file changed in the last LAG_WINDOW s that shows no edit of the caller's yet is read
# again for up to LAG_WAIT s. A file the caller's own shell wrote is skipped: no Edit will ever come
# (the `python3 - <<EOF … && git commit` pattern), and it must not cost a wait on every commit.
LAG_WINDOW = float(os.environ.get("AGENT_OPS_LAG_WINDOW", "20"))
LAG_WAIT = float(os.environ.get("AGENT_OPS_LAG_WAIT", "8"))


def wait_for_late_edits(found: dict, agent_files: dict, since: dict[str, float], top: str,
                        only: set[str] | None, me: str) -> None:
    now = time.time()

    def fresh_file(q: str) -> bool:
        try:
            return os.stat(q).st_mtime > now - LAG_WINDOW
        except OSError:
            return False

    todo = {q: t for q, t in since.items()
            if me not in found[q].editors() and me not in found[q].shell_writes and fresh_file(q)}
    deadline = time.monotonic() + LAG_WAIT
    while todo and time.monotonic() < deadline:
        time.sleep(0.5)
        again, more = edits(todo, top, only=only)
        for q in list(todo):
            if me in again[q].editors():
                again[q].shell |= found[q].shell                 # keep this call's own shell hits
                again[q].shell_writes |= found[q].shell_writes
                found[q] = again[q]
                agent_files.update(more)
                del todo[q]


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__.strip().splitlines()[0], file=sys.stderr)
        return 2
    repo = argv[1]
    opts = argv[2:argv.index("--")] if "--" in argv else argv[2:]
    strict, staged = "--strict" in opts, "--staged" in opts
    try:
        top = git(repo, "rev-parse", "--show-toplevel").strip()
        rel = target_files(top, argv[2:])
        since = {str(Path(top) / p): last_commit_time(top, p) for p in rel}
    except subprocess.CalledProcessError as exc:
        print(f"git failed: {exc.stderr.strip()}")
        return 2
    if not rel:
        print("nothing to attribute (clean)" if not staged else "nothing staged")
        return 0

    me, names = caller_session(), live_sessions()
    live = set(names)
    only = (live | ({me} if me else set())) if "--running-only" in opts else None
    found, agent_files = edits(since, top, only=only)
    live_call = inflight_command() if me else None
    if live_call:                                            # this very call: not in the transcript yet
        for q, writes in shell_hits(*live_call, top, {q: str(Path(q).relative_to(top)) for q in found}):
            found[q].shell.add(me)
            if writes:
                found[q].shell_writes.add(me)
    if me:
        wait_for_late_edits(found, agent_files, since, top, only, me)
    agents = {k: agent_info(f, k[0] in live) for k, f in agent_files.items()}

    def who(sid: str) -> str:
        return names.get(sid) or f"ended session {sid[:8]}"

    def when(t: float) -> str:
        return datetime.fromtimestamp(t).strftime("%m-%d %H:%M")

    counts = {"yours": 0, "other": 0, "ended": 0, "unknown": 0, "suspect": 0, "note": 0}
    lines = []
    for p in rel:
        seen = found[str(Path(top) / p)]
        by = seen.editors()
        others = sorted((s for s in by if s != me), key=lambda s: -by[s])
        mine = bool(me) and me in by
        my_running = [(a, t) for (s, a), t in seen.agents.items() if s == me and agents[(s, a)][0]]
        running_peers = [s for s in others if s in live]
        # strict NOTE: only this session's own shell wrote it, and no running peer's shell touched it
        script_mine = bool(me) and me in seen.shell_writes and not any(s != me and s in live for s in seen.shell)
        if running_peers or my_running:
            parts = [f"{who(s)} {when(by[s])}" for s in running_peers]
            parts += [f"your background {agents[(me, a)][1]}, still running, {when(t)}" for a, t in my_running]
            if me in seen.by or (mine and running_peers):
                parts.insert(0, "you")
            tag, k = ("OTHER: edited by " if len(parts) > 1 else "OTHER: ") + " and ".join(parts), "other"
        elif not by:
            if strict and script_mine:
                tag, k = "NOTE: script-made by you (no Edit/Write; your own shell command wrote it)", "note"
            elif strict:
                tag, k = "SUSPECT: no Edit/Write by you or any session since its last commit", "suspect"
            else:
                tag, k = "UNKNOWN: no Edit/Write since its last commit (shell, by hand, another host?)", "unknown"
        elif not others and me:
            done = sorted({agents[(s, a)][1] for (s, a) in seen.agents if s == me})
            tag, k = "yours" + (f" (via your {', '.join(done)})" if done else ""), "yours"
            d = diff_lines(top, p, staged) if strict else None
            if d:
                extra_add = unexplained(d[0], seen.added.get(me, set()))
                extra_del = set() if me in seen.whole else unexplained(d[1], seen.removed.get(me, set()))
                if extra_add or extra_del:
                    what = (f"{len(extra_add)} added and {len(extra_del)} removed line(s) aren't from your Edit/Write "
                            f"calls (e.g. {next(iter(extra_add or extra_del))[:40]!r})")
                    if script_mine:
                        tag, k = f"yours; NOTE: {what}, but your own shell command wrote the file", "note"
                    else:
                        tag, k = f"SUSPECT: yours, but {what}", "suspect"
        elif others and not me:
            tag, k = "by " + ", ".join(who(s) for s in others) + " (you?)", "unknown"
        else:
            tag, k = "ENDED: " + ", ".join(f"{who(s)} {when(by[s])}" for s in others), "ended"
        counts[k] += 1
        if k in ("unknown", "suspect") and seen.shell:
            # "(wrote)": the command writes the file (redirect, sed -i, cp …), not just names it; the orphan
            # sweep counts such a file as that session's work in progress when the session is running.
            tag += "; shell: " + ", ".join(sorted(("you" if s == me else who(s))
                                                 + (" (wrote)" if s in seen.shell_writes else "") for s in seen.shell))
        lines.append(f"  {p:<48}  {tag}")

    caller = f"you = {who(me)}" if me else "caller session UNKNOWN"
    print(f"{len(rel)} file(s): {counts['yours']} yours, {counts['other']} a running session's, "
          f"{counts['ended']} an ended session's, {counts['unknown']} unattributed"
          + (f", {counts['suspect']} suspect, {counts['note']} script-made by you (note)" if strict else "")
          + f"; {caller}")
    print("\n".join(lines))
    if counts["other"]:
        print("A running session has uncommitted edits in these files: ask it before committing or changing them.")
    if counts["suspect"]:
        print("SUSPECT (strict): changes no Edit/Write of yours made. Look at the staged diff before committing.")
    if counts["note"]:
        print("NOTE (strict): script-made by your own shell command; counted as yours, still worth a glance.")
    if counts["other"] or counts["suspect"]:
        return 1
    return 3 if (counts["unknown"] or counts["ended"] or not me) else 0


if __name__ == "__main__":
    raise SystemExit(run_checked(main, sys.argv))
