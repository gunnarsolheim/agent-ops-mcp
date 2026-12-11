#!/usr/bin/env python3
"""Which Claude session made each commit a push would ship?

In a checkout that several sessions share, `git push` sends every local
commit, not just yours: one push in a shared repo shipped two other
sessions' commits. A lock can't see that, so this is a check to run
before pushing (register it in checks.toml; see docs/checks.example.toml).

    unpushed_by_session.py <repo> [<upstream> [<tip>]]   (defaults: @{upstream}, HEAD)

The pre-push hook (githooks/pre-push) passes the range git is about to push.
<upstream> may be `--remotes=<name>` (or `--remotes`, every remote): the
commits in <tip> that no branch of that remote has (a new branch, where there
is no remote sha to compare with).
Runs with any python3 ≥ 3.11: it puts this repo's src/ on the path itself.

Attribution, strongest first: the commit's own `Agent-Session: <sessionId>
<name/pid>` trailer, stamped by githooks/prepare-commit-msg (exact, survives
rebase, and works for a commit chained into the same shell command as this
check). Without one, a commit belongs to the session whose transcript
(~/.claude/projects/**/*.jsonl) shows git's own commit output for it,
"[main 1a2b3c4] subject", inside a tool result — or, since sessions often
commit with -q, a `git commit` command containing the commit's subject.
The caller is the session registered for the messaging socket we inherited
(~/.claude/sessions/<pid>.json), else CLAUDE_CODE_SESSION_ID. A session
from before a /clear in the same terminal counts as another session: the
current conversation doesn't know its commits.

Exit codes (so the check reads right with unknown_exit_codes = [3]):
  0  nothing to push, or every commit is the caller's, or the
     rest were consented by their own session (`agent-ops consent`) → OK
  1  at least one commit is another RUNNING session's, or an
     ENDED session's whose message says "Not pushed:" / "do not push." → FAIL
  3  some commit (or the caller) can't be attributed, or is an
     ENDED session's — nobody left to ask, so look and decide → UNKNOWN
  2  git itself failed (not a repo, no upstream)              → FAIL
A commit made by hand, amended or rebased has no matching output and is
UNKNOWN, never assumed to be yours.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
try:
    from agent_ops.identity import holder_state  # noqa: E402
except ImportError as exc:  # an install problem must read UNKNOWN (3), never FAIL (1)
    print(f"cannot import agent_ops ({exc}); run from an agent-ops-mcp checkout")
    raise SystemExit(3)

HOME = Path.home()
PROJECTS = Path(os.environ.get("AGENT_OPS_CLAUDE_PROJECTS") or HOME / ".claude/projects")
SESSIONS = Path(os.environ.get("AGENT_OPS_CLAUDE_SESSIONS") or HOME / ".claude/sessions")
TRAILER_KEY = "Agent-Session"
COMMIT_OUT = re.compile(r"\[[^\]\s]+(?: \(root-commit\))? ([0-9a-f]{7,40})\] ")


def git(repo: str, *args: str) -> str:
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, text=True).stdout


def live_sessions() -> dict[str, str]:
    """sessionId → name, for sessions registered in ~/.claude/sessions whose
    process still runs. A file left by a crashed or killed session used to
    count as running, so its commits read OTHER and pre-push refused with
    nobody to ask. Now its pid must be alive with the
    registered start time (identity.holder_state); "unknown" (e.g. /proc
    unreadable) still counts as running, which errs on the refusing side."""
    out = {}
    for f in SESSIONS.glob("*.json"):
        if f.stem.isdigit() and holder_state(f.stem) == "gone":
            continue
        try:
            d = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(d, dict) and d.get("sessionId"):
            out[d["sessionId"]] = d.get("name") or f.stem
    return out


def caller_session() -> str | None:
    """The calling session, from the registry first: after /clear a Claude
    process starts a new session, and its registry file follows, but an MCP
    server started before keeps the old CLAUDE_CODE_SESSION_ID in its env
    (seen in practice). The env var is only the fallback."""
    sock = os.environ.get("CLAUDE_CODE_MESSAGING_SOCKET")
    if sock:
        pid = os.path.basename(sock).removesuffix(".sock")
        try:
            d = json.loads((SESSIONS / f"{pid}.json").read_text())
        except (OSError, ValueError):
            d = None
        if isinstance(d, dict) and d.get("messagingSocketPath") == sock and d.get("sessionId"):
            return d["sessionId"]
    return os.environ.get("CLAUDE_CODE_SESSION_ID") or None


def _blocks(obj, kind: str):
    msg = obj.get("message") if isinstance(obj, dict) else None
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == kind:
                yield block


def _result_texts(obj):
    """The text of every tool_result block in one transcript line."""
    for block in _blocks(obj, "tool_result"):
        c = block.get("content")
        if isinstance(c, str):
            yield c
        elif isinstance(c, list):
            for part in c:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    yield part["text"]


def _commit_commands(obj):
    """Shell commands in this line that run `git commit`."""
    for block in _blocks(obj, "tool_use"):
        cmd = (block.get("input") or {}).get("command")
        if isinstance(cmd, str) and "git commit" in cmd:
            yield cmd


def attribute(commits: list[tuple[str, str]], since: float) -> dict[str, set[str]]:
    """full hash → sessionIds that made it. Two kinds of evidence:
    git's own "[main 1a2b3c4] …" line in a tool result (strong), else a
    `git commit` command whose text contains the commit's subject — needed
    because sessions commit with -q, which prints no hash. Strong evidence
    wins when both exist. Only transcripts written since the oldest commit
    are read: an older file cannot have recorded it."""
    strong: dict[str, set[str]] = {h: set() for h, _ in commits}
    weak: dict[str, set[str]] = {h: set() for h, _ in commits}
    needles = [h[:7] for h, _ in commits] + [json.dumps(subj[:40], ensure_ascii=False)[1:-1] for _, subj in commits if len(subj) >= 12]
    files = [f for f in PROJECTS.rglob("*.jsonl") if f.stat().st_mtime >= since] if PROJECTS.is_dir() else []
    for path in files:
        try:
            lines = path.read_text(errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            if not any(n in line for n in needles):
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            sid = obj.get("sessionId")
            if not sid:
                continue
            for text in _result_texts(obj):
                for m in COMMIT_OUT.finditer(text):
                    for h, _ in commits:
                        if h.startswith(m.group(1)):
                            strong[h].add(sid)
            for cmd in _commit_commands(obj):
                for h, subj in commits:
                    if len(subj) >= 12 and subj in cmd:
                        weak[h].add(sid)
    return {h: strong[h] or weak[h] for h, _ in commits}


def consented_for(shas: list[str]) -> dict[str, dict]:
    """Consents recorded by the commits' own sessions (`agent-ops consent`).
    Read from the shared agent-ops DB; any failure reads as "no consent",
    which errs on the refusing side."""
    try:
        from agent_ops.lib import AgentOps
        ops = AgentOps()
        try:
            return ops.consents_for(shas)
        finally:
            ops.close()
    except Exception as exc:  # noqa: BLE001 — a DB problem must not turn into a pass
        print(f"(consents not readable, treated as none: {exc})", file=sys.stderr)
        return {}


def held_for(shas: list[str]) -> dict[str, dict]:
    """Holds recorded by the commits' own sessions (`agent-ops hold`). A DB failure reads as
    "no hold": the hold is a courtesy on top of the running-session refusal, which still applies."""
    try:
        from agent_ops.lib import AgentOps
        ops = AgentOps()
        try:
            return ops.holds_for(shas)
        finally:
            ops.close()
    except Exception as exc:  # noqa: BLE001
        print(f"(holds not readable, treated as none: {exc})", file=sys.stderr)
        return {}


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__.strip().splitlines()[0], file=sys.stderr)
        return 2
    repo = argv[1]
    upstream = argv[2] if len(argv) > 2 else "@{upstream}"
    tip = argv[3] if len(argv) > 3 else "HEAD"
    fmt = f"--format=%H%x09%ct%x09%ad%x09%(trailers:key={TRAILER_KEY},valueonly,separator=%x1f)%x09%s"
    by_remotes = upstream == "--remotes" or upstream.startswith("--remotes=")
    # pre-push hands us the remote's tip even when this clone never fetched it:
    # say so instead of git's "Invalid revision range". Still ERROR: git rejects the push itself.
    if not by_remotes and subprocess.run(["git", "-C", repo, "cat-file", "-e", f"{upstream}^{{commit}}"],
                                         capture_output=True).returncode != 0:
        print(f"the remote has commits this clone has not fetched (its tip {upstream[:12]} is not here): "
              "fetch first; git will reject this push")
        return 2
    try:
        revs = [tip, "--not", upstream] if by_remotes else [f"{upstream}..{tip}"]
        log = git(repo, "log", "--reverse", fmt, "--date=format:%m-%d %H:%M", *revs)
    except subprocess.CalledProcessError as exc:
        print(f"git failed: {exc.stderr.strip()}")
        return 2
    commits = [line.split("\t", 4) for line in log.splitlines() if line]
    if not commits:
        print(f"nothing to push ({upstream} is at HEAD)")
        return 0

    me = caller_session()
    names = live_sessions()
    live = set(names)
    # The trailer names its session exactly; transcripts are searched only for commits without one.
    stamped: dict[str, str] = {}
    for full, _ct, _date, trailer, _subj in commits:
        value = trailer.split("\x1f")[-1].split()
        if value:
            stamped[full] = value[0]
            if value[0] not in names and len(value) > 1:
                names[value[0]] = f"ended session {value[1]}"
    rest = [c for c in commits if c[0] not in stamped]
    owners = {h: {sid} for h, sid in stamped.items()}
    if rest:
        owners.update(attribute([(c[0], c[4]) for c in rest], min(int(c[1]) for c in rest) - 60))

    def who(sid: str) -> str:
        return names.get(sid) or f"ended session {sid[:8]}"

    consents = consented_for([c[0] for c in commits])
    holds = held_for([c[0] for c in commits])
    mine = others = ended = unknown = consented = held = marked = 0
    ask: list[str] = []                                   # sessions to ask, in commit order
    lines, tags = [], []
    for full, _ct, date, _trailer, subject in commits:
        sids = owners[full]
        h = holds.get(full)
        if len(sids) == 1 and me in sids:
            tag, mine = "yours", mine + 1
        elif h and h["sid"] in live:
            # Its own session asked to wait (`agent-ops hold`): refused, and an
            # override doesn't lift it (pre-push reads ", N held"). Its consent or release does.
            tag, held, others = (f"HELD: {who(h['sid'])} at {h['at'][11:16]}Z" + (f" ({h['note'][:40]})" if h["note"] else ""),
                                 held + 1, others + 1)
            ask.append(who(h["sid"]))
        elif len(sids) == 1 and me and full in consents:
            # The commit's own session recorded a yes (`agent-ops consent`): not a veto,
            # and the journal says who agreed and when, in their words.
            c = consents[full]
            tag, consented = f"CONSENTED: {c['owner']} at {c['at'][11:16]}Z", consented + 1
        elif len(sids) == 1 and not me:
            # Without knowing the caller, "someone else's" can't be told from "yours".
            tag, unknown = f"by {who(next(iter(sids)))} (you?)", unknown + 1
        elif len(sids) == 1 and next(iter(sids)) in live:
            tag, others = f"OTHER: {who(next(iter(sids)))}", others + 1
            ask.append(who(next(iter(sids))))
        elif len(sids) == 1 and marked_not_to_push(repo, full):
            # A web app's commit whose own message said "Not pushed: a push to main deploys"
            # reached prod with a later push (that clone had no hooks then). An ended session's
            # written "don't push" is the only word left from it: refuse, and the override must say
            # who agreed (normally the user).
            # Counted with the ended sessions' commits (it is one), refused all the same.
            tag, marked, ended = f"ENDED, MARKED NOT TO PUSH: {who(next(iter(sids)))}", marked + 1, ended + 1
        elif len(sids) == 1:
            # One repo held 4 such commits a day old. Refusing on them would
            # block every later push with nobody to ask; they need a look, not a veto.
            tag, ended = f"ENDED: {who(next(iter(sids)))}", ended + 1
            if h:
                tag += f"; its hold ({h['note'][:40] or 'no note'}) lapsed with the session"
        elif sids:
            tag, unknown = "AMBIGUOUS: " + ", ".join(sorted(who(s) for s in sids)), unknown + 1
        else:
            tag, unknown = "UNKNOWN: no session shows making it (by hand, amended or rebased?)", unknown + 1
        lines.append(f"  {full[:7]} {date}  {tag:<28}  {subject[:70]}")
        tags.append(tag)

    caller = f"you = {who(me)}" if me else "caller session UNKNOWN (no CLAUDE_CODE_SESSION_ID / socket)"
    print(f"{len(commits)} commit(s) would be pushed — {mine} yours, {others} other running sessions', "
          f"{ended} ended sessions', {unknown} unattributed"
          + (f", {consented} consented" if consented else "") + (f", {held} held" if held else "")
          + (f", {marked} marked not to push" if marked else "") + f"; {caller}")
    print("\n".join(lines))
    if others or marked:
        if others:
            print("A push ships them all. Ask their session first (a pushed <hash>:main also ships every commit before it).")
        if ask:
            print("Ask (SendMessage to): " + ", ".join(dict.fromkeys(ask)))
        if marked:
            print("MARKED NOT TO PUSH = its message says it must not ship yet, and its session is gone: nobody "
                  "can consent for it. Ask your user; if they agree: AGENT_OPS_ALLOW_PUSH='user agreed <HH:MM>' git push")
        print(own_only_hint(repo, commits, tags))
        if held:
            print("HELD = its session asked to wait (`agent-ops hold`). An override does not lift it: "
                  "it runs `agent-ops consent <sha>` or `agent-ops hold --release <sha>` when ready.")
        return 1
    if ended:
        print("ENDED = its session is gone: check the commit is finished work before it ships.")
    if unknown or ended or not me:
        return 3
    return 0


# "Not pushed: …", "do not push.", "don't push (…)": the phrase followed by punctuation, so prose like
# "commits that were not pushed by" does not count.
NOT_TO_PUSH = re.compile(r"(?i)\b(?:do not push|don'?t push|not pushed(?: yet)?)\s*[:.;(—–-]")


def marked_not_to_push(repo: str, sha: str) -> bool:
    try:
        return bool(NOT_TO_PUSH.search(git(repo, "log", "-1", "--format=%B", sha)))
    except subprocess.CalledProcessError:
        return False


def upstream_of(repo: str) -> tuple[str, str]:
    """(remote, branch) of the current branch's upstream, e.g. ("origin", "master"); placeholders without one.
    pre-push does not pass its remote ref here, so the tracked hook copies need no change; a push to a
    branch other than the upstream gets the upstream's name (the hint says to check it)."""
    try:
        up = git(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}").strip()
        remote = git(repo, "config", f"branch.{git(repo, 'rev-parse', '--abbrev-ref', 'HEAD').strip()}.remote").strip()
    except subprocess.CalledProcessError:
        return "<remote>", "<branch>"
    return remote, up.removeprefix(remote + "/") or "<branch>"


def own_only_hint(repo: str, commits, tags: list[str]) -> str:
    """The third way out of a refusal (report.py counts it): push only the commits that
    are yours or consented, when they all come BEFORE the first one that is not. `git push <sha>:<ref>`
    ships every commit up to <sha>, so an ENDED or UNKNOWN commit before yours rules it out as much as a
    peer's (the refusal used to not offer it). The remote and branch come from the current
    branch's upstream, never a hard-coded `main`: some repos push to master."""
    ok = [t == "yours" or t.startswith("CONSENTED") for t in tags]
    n = ok.index(False)                                    # called only with a peer's commit in the range
    blocker = f"{commits[n][0][:7]} ({tags[n]})"
    if "yours" not in tags[:n]:
        return (f"No own-commits-only push: {blocker} comes before any commit of yours, "
                "and a push ships every commit before the one it names.")
    remote, ref = upstream_of(repo)
    later = tags[n + 1:].count("yours")
    return (f"Or push only your own {n} commit(s), no need to ask: git push {remote} {commits[n - 1][0][:12]}:{ref}"
            f"  (stops before {blocker})"
            + (f"; {later} later commit(s) of yours come after it and wait" if later else ""))


VERDICT_PREFIX = "agent-ops-verdict: "
VERDICTS = {0: "OK", 1: "FAIL", 2: "ERROR", 3: "UNKNOWN"}


def run_checked(fn, argv) -> int:
    """Run a check's main and end its output with one machine-readable line,
    `agent-ops-verdict: OK|FAIL|ERROR|UNKNOWN`. The hooks refuse or warn only on
    exit 1 *with* `agent-ops-verdict: FAIL`: an uncaught exception or a syntax
    error also exits 1, and was reported as "another session's commits".
    A syntax error never reaches this code,
    so the missing line is what the hooks rely on. A runtime crash here reads
    UNKNOWN (3)."""
    try:
        rc = fn(argv)
    except Exception:  # noqa: BLE001 — any crash must read UNKNOWN, never FAIL
        import traceback
        traceback.print_exc(file=sys.stdout)
        print("check crashed: result UNKNOWN")
        rc = 3
    print(VERDICT_PREFIX + VERDICTS.get(rc, "UNKNOWN"))
    return rc


if __name__ == "__main__":
    raise SystemExit(run_checked(main, sys.argv))
