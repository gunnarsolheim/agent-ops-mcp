"""CLI with lock.sh-compatible flag grammar, so a repo that adopts
this tool doesn't need to relearn a command shape:

    agent-ops status [resource]
    agent-ops claim <resource> [why...] [--until HH:MM|+45m|+2h]
    agent-ops renew <resource> --until HH:MM|+45m|+2h
    agent-ops release <resource> [--force]
    agent-ops log <resource> <note...>
    agent-ops journal <resource> [--since 2h|HH:MM|ISO8601]
    agent-ops consent <sha>... [--repo DIR] [--note ...]   your own commits: let others push them (CONSENTED)
    agent-ops hold <sha>... [--note ...] [--release]        your own commits: "wait" (refuses, even overridden)
    agent-ops note --for <repo> <text...>                   leave a note for the next session in <repo>
    agent-ops notes [--repo R | --all] [--done ID]          open notes (default: this repo); mark one done
    agent-ops session-start                                 notes, held/expired/gone claims, release lag (quiet if none)
    agent-ops sessions [--hours 24] [--json]                running Claude sessions: repo, busy/idle, claims, unpushed, messages
    agent-ops claim-guard                                   PreToolUse hook: refuse a guarded Bash write without your claim
    agent-ops hook <name>                                   run a guardrail hook (Claude Code hook JSON on stdin)
    agent-ops hooks                                         list the guardrail hooks, one line each
    agent-ops doctor                                        DB, pinned release vs checkout, clones not on the list
    agent-ops report [--since 30d|pin] [--until pin]        usage measures, from the journal
    agent-ops check <name> [arg]  exit 0 OK, 2 FAIL, 3 UNKNOWN (Nagios convention); 64 = usage error
    agent-ops checks              list the registry
    agent-ops resources           list the registered resource names
    agent-ops install-hooks <repo> [--tracked] [--chain] [--trailer full|id|off]
    agent-ops pin [ref]                         (the release the hooks run; default HEAD)
                                  push guard + session stamp into one clone
    agent-ops push-running [repo] [--wait S]    is a git push of that repo running? exit 0 none, 1 yes, 3 can't tell
"""
from __future__ import annotations

import argparse
import json
import sys

from .identity import default_owner, holder_state
from .lib import AgentOps, AgentOpsError, LockRow


def _fmt_row(row: LockRow) -> str:
    if holder_state(row.owner) == "gone":
        return (f"  {row.resource:<20} GONE     owner={row.owner} until={row.until or '-'} "
                f"— holder's session has exited; not free: release --force once the user agrees, why={row.why}")
    if row.until_epoch is None:
        return f"  {row.resource:<20} HELD     owner={row.owner} since={row.claimed_at} (no deadline) why={row.why}"
    if row.expired:
        return (
            f"  {row.resource:<20} EXPIRED  owner={row.owner} until={row.until} "
            f"— deadline passed, ASK before assuming free, why={row.why}{row.stale_note()}"
        )
    mins = row.minutes_left()
    return f"  {row.resource:<20} HELD     owner={row.owner} until={row.until} ({mins:.0f}m left) why={row.why}"


EX_USAGE = 64  # BSD sysexits. argparse's default 2 would collide with this CLI's FAIL exit code


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):
        self.print_usage(sys.stderr)
        self.exit(EX_USAGE, f"{self.prog}: error: {message}\n"
                            "(an argument starting with '-' needs '--' before it)\n")


def _repo_name(path: str) -> str | None:
    """The repo's folder name, as the hooks name it in the journal (hook-<name>-push)."""
    import subprocess
    p = subprocess.run(["git", "-C", path, "rev-parse", "--path-format=absolute", "--git-common-dir"],
                       capture_output=True, text=True)
    if p.returncode != 0:
        return None
    c = p.stdout.strip()
    c = c[:-5] if c.endswith("/.git") else c
    return c.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git") or None


def _sweep_lines(ops: AgentOps, repo: str | None) -> list[str]:
    """The last orphan sweep's row for this repo (scripts/orphan_sweep.py), when it found
    orphans. Only a row from the latest run counts (after the previous run's summary row and at most 15 min
    before its own): a repo cleaned up since then has no row in a later run, so an old finding never lingers."""
    import re as _re
    from datetime import datetime, timedelta
    if not repo:
        return []
    try:
        runs = ops.journal("orphan-sweep", since="3d")
        if not runs:
            return []
        last = datetime.fromisoformat(runs[-1]["at"])
        start = last - timedelta(minutes=15)
        if len(runs) > 1:                                   # never a row from before the previous run ended
            start = max(start, datetime.fromisoformat(runs[-2]["at"]))
        name = "sweep-" + _re.sub(r"[^A-Za-z0-9_-]", "_", repo)[:58]
        rows = [r for r in ops.journal(name, since=start.isoformat())
                if start < datetime.fromisoformat(r["at"]) <= last]
    except Exception:  # noqa: BLE001 — a start hook must never fail the session
        return []
    if rows and rows[-1]["note"].startswith("ORPHANS"):
        return [f"orphan sweep {rows[-1]['at'][:16]}Z: {rows[-1]['note']}"
                "  — check them before you commit or push (scripts/dirty_by_session.py shows each file)"]
    return []


def _session_start(ops: AgentOps) -> list[str]:
    """For a SessionStart hook: open notes for this repo, claims that are GONE or EXPIRED,
    and, in the agent-ops checkout, a pinned release behind HEAD. Nothing open → no output, so the
    hook costs nothing in context on a quiet day."""
    out = []
    repo = _repo_name(".")
    for n in ops.open_notes(repo) if repo else []:
        out.append(f"note #{n['id']} for {repo} from {n['owner']} ({n['at'][:16]}Z): {n['text']}"
                   f"  — `agent-ops notes --done {n['id']}` when handled")
    for row in ops.status(None):
        if holder_state(row.owner) == "gone" or row.expired:
            out.append(_fmt_row(row).strip())
    out.extend(_sweep_lines(ops, repo))
    try:
        from pathlib import Path
        from .install import checkout_or_recorded_clone, release_lag
        here = Path(".").resolve()
        root = checkout_or_recorded_clone()
        if here == root or root in here.parents:
            lag = release_lag()
            if lag:
                out.append(lag)
    except Exception:  # noqa: BLE001 — a start hook must never fail the session
        pass
    return (["agent-ops:"] + ["  " + line for line in out]) if out else []


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(prog="agent-ops")
    parser.add_argument("--db", default=None, help="DB file (default: $AGENT_OPS_DB, else $XDG_STATE_HOME/agent-ops/agent-ops.db)")
    parser.add_argument("--owner", default=None, help="defaults to AGENT_OPS_OWNER / CLAUDE_SESSION_NAME / the Claude session name + pid (e.g. session-b2/130939) / the socket pid / $USER (same as the MCP server)")
    sub = parser.add_subparsers(dest="cmd", required=True, parser_class=_Parser)

    p_status = sub.add_parser("status")
    p_status.add_argument("resource", nargs="?")

    p_claim = sub.add_parser("claim")
    p_claim.add_argument("resource")
    p_claim.add_argument("why", nargs="*", default=[])
    p_claim.add_argument("--until")
    p_claim.add_argument("--reason", default=None, help="same as the positional why (the MCP tool calls it `why`)")

    p_renew = sub.add_parser("renew")
    p_renew.add_argument("resource")
    p_renew.add_argument("--until", required=True)

    p_release = sub.add_parser("release")
    p_release.add_argument("resource")
    p_release.add_argument("--force", action="store_true")

    p_log = sub.add_parser("log")
    p_log.add_argument("resource")
    p_log.add_argument("note", nargs="+")

    p_snag = sub.add_parser("snag", help="append a snag (a problem noted while using the tool) to a log file; "
                                           "refuses one the log already holds unless --repeat <n>")
    p_snag.add_argument("text", nargs="+")
    p_snag.add_argument("--repeat", default=None, help="snag number or date this repeats (written into the entry)")
    p_snag.add_argument("--file", default=None, help="log file (default: docs/SNAGS.md of this checkout)")

    p_journal = sub.add_parser("journal")
    p_journal.add_argument("resource")
    p_journal.add_argument("--since", help="45m / 2h ago, HH:MM (UTC) or ISO 8601; anything else is refused")

    p_consent = sub.add_parser("consent", help="record that your session agrees to others pushing these commits of yours")
    p_consent.add_argument("sha", nargs="+")
    p_consent.add_argument("--repo", default=".")
    p_consent.add_argument("--note", default="")

    p_hold = sub.add_parser("hold", help="ask others not to push these commits of yours yet (lifted by consent or --release)")
    p_hold.add_argument("sha", nargs="+")
    p_hold.add_argument("--repo", default=".")
    p_hold.add_argument("--note", default="")
    p_hold.add_argument("--release", action="store_true", help="lift your hold")

    p_note = sub.add_parser("note", help="leave a note for the next session that works in a repo")
    p_note.add_argument("--for", dest="for_repo", required=True, help="repo folder name, e.g. agent-ops-mcp")
    p_note.add_argument("text", nargs="+")
    p_notes = sub.add_parser("notes", help="open notes for this repo (or --repo / --all); --done <id> closes one")
    p_notes.add_argument("--repo", default=None)
    p_notes.add_argument("--all", action="store_true")
    p_notes.add_argument("--done", type=int, default=None)
    sub.add_parser("session-start", help="what a session should know at start; prints nothing when nothing is open")
    sub.add_parser("doctor", help="what works here: DB, pinned release vs checkout, clones missing from the list")
    p_sessions = sub.add_parser("sessions", help="running Claude sessions: repo, busy/idle, claims, unpushed commits, messages")
    p_sessions.add_argument("--hours", type=float, default=24, help="message window (default 24)")
    p_sessions.add_argument("--json", action="store_true", help="machine-readable (for a dashboard card)")
    sub.add_parser("claim-guard", help="Claude Code PreToolUse hook (stdin JSON): refuse a guarded Bash write without your claim")
    from .guardrails import HOOKS
    p_hook = sub.add_parser("hook", help="run a guardrail hook: Claude Code hook JSON on stdin (docs/GUARDRAILS.md)")
    p_hook.add_argument("name", choices=sorted(HOOKS))
    sub.add_parser("hooks", help="list the guardrail hooks with their event and one line each")

    p_report = sub.add_parser("report", help="counts usage measures (claims, refusals, pushes) from the journal")
    p_report.add_argument("--since", default="30d", help="45m, 2h, 30d, HH:MM (UTC), ISO 8601, or pin (the latest pin); default 30d")
    p_report.add_argument("--until", default=None, help="same forms; `pin` = rows before the latest pin")

    p_check = sub.add_parser("check")
    p_check.add_argument("name")
    p_check.add_argument("arg", nargs="?", help="only for checks whose registry entry allows one")
    p_check.add_argument("--verdict", action="store_true",
                         help="print only OK, FAIL or UNKNOWN (one word), for scripts and /goal conditions; same exit codes")

    sub.add_parser("checks")
    sub.add_parser("resources")

    p_pin = sub.add_parser("pin", help="export a commit as the release the hooks run (smoke-tested, atomic switch)")
    p_pin.add_argument("ref", nargs="?", default="HEAD")
    p_pin.add_argument("--from", dest="expect", metavar="SHA",
                       help="refuse unless `current` is this release (the one you last read)")
    p_pin.add_argument("--rollback", action="store_true",
                       help="allow a commit that does not contain the pinned release (roll back, or sideways)")
    p_pr = sub.add_parser("push-running", help="is a git push (or its pre-push) of this repo running now? "
                                               "Check before committing into another session's checkout")
    p_pr.add_argument("repo", nargs="?", default=".")
    p_pr.add_argument("--wait", type=float, default=0, metavar="S",
                      help="wait up to S seconds for it to end (instead of a pgrep loop, which can match itself)")
    p_install = sub.add_parser("install-hooks", help="install pre-push + prepare-commit-msg into one clone")
    p_install.add_argument("repo", nargs="?", default=".")
    p_install.add_argument("--tracked", action="store_true",
                           help="set core.hooksPath=.githooks (shared by every clone) instead of this clone's hooks dir")
    p_install.add_argument("--chain", action="store_true",
                           help="keep an existing non-agent-ops hook as <name>.local and run it first")
    p_install.add_argument("--trailer", choices=["full", "id", "off"],
                           help="commit stamp for this clone: full (session name/pid), id (UUID only), off")

    args = parser.parse_args(argv)
    if args.cmd == "claim-guard":
        from .guard import run
        return run()
    if args.cmd == "hook":
        return HOOKS[args.name].load().main()
    if args.cmd == "hooks":
        for h in HOOKS.values():
            where = f"{h.event}" + (f" [{h.matcher}]" if h.matcher else "")
            print(f"  {h.name:<18} {where:<30} {h.summary}")
        return 0
    if args.cmd == "pin":
        from .install import InstallError, PinRaceError, pin
        try:
            lines = pin(args.ref, expect=args.expect, rollback=args.rollback)
        except InstallError as exc:
            print(f"REFUSING: {exc}", file=sys.stderr)
            if isinstance(exc, PinRaceError):
                try:
                    last = AgentOps(args.db).journal("agent-ops-pin")[-1:]
                    for r in last:
                        print(f"  last pin: {r['at'][:19]}Z {r['owner']}: {r['note'][:160]}", file=sys.stderr)
                except Exception:  # noqa: BLE001 — context only
                    pass
            return 1
        for line in lines:
            print(line)
        try:                                                  # a move of every clone's hooks leaves a trace
            AgentOps(args.db).log_event("agent-ops-pin", args.owner or default_owner(), "; ".join(lines))
        except Exception as exc:                              # noqa: BLE001 — journaling never fails a pin
            print(f"(could not journal agent-ops-pin: {exc})", file=sys.stderr)
        return 0
    if args.cmd == "doctor":
        from .install import doctor
        lines = doctor()
        for line in lines:
            print(line)
        return 1 if any(line.startswith("WARN") for line in lines) else 0
    if args.cmd == "push-running":
        from .pushes import describe, running_pushes, until_done, wait_hint
        rows = until_done(args.repo, args.wait) if args.wait > 0 else running_pushes(args.repo)
        if rows is None:
            print("UNKNOWN: cannot read processes here (no /proc) or not a git repo")
            return 3
        if not rows:
            print("none: no push of this repo is running")
            return 0
        import os
        me = os.environ.get("CLAUDE_CODE_SESSION_ID")
        for r in rows:
            print("PUSH RUNNING: " + describe(r, me))
        print(wait_hint())
        return 1
    if args.cmd == "install-hooks":
        from .install import InstallError, install_hooks
        try:
            for line in install_hooks(args.repo, tracked=args.tracked, chain=args.chain, trailer=args.trailer):
                print(line)
        except InstallError as exc:
            print(f"REFUSING: {exc}", file=sys.stderr)
            return 1
        return 0
    owner = args.owner or default_owner()
    ops = AgentOps(args.db)

    try:
        if args.cmd == "status":
            rows = ops.status(args.resource)
            if not rows:
                print("free" if args.resource else "no resources claimed")
            else:
                for row in rows:
                    print(_fmt_row(row))
        elif args.cmd == "claim":
            row = ops.claim(args.resource, owner, why=" ".join([*args.why, *([args.reason] if args.reason else [])]),
                            until=args.until)
            print(f"claimed {row.resource}" + (f" until {row.until}" if row.until else " (no deadline)"))
        elif args.cmd == "renew":
            row = ops.renew(args.resource, owner, until=args.until)
            print(f"renewed {row.resource} until {row.until}")
        elif args.cmd == "release":
            ops.release(args.resource, owner, force=args.force)
            print(f"released {args.resource}")
        elif args.cmd == "log":
            ops.log_event(args.resource, owner, " ".join(args.note))
            print("logged")
        elif args.cmd == "snag":
            from pathlib import Path as _P
            from .snag import snag as _snag
            path = _P(args.file) if args.file else _P(__file__).resolve().parents[2] / "docs/SNAGS.md"
            try:
                print(_snag(" ".join(args.text), path, owner, repeat=args.repeat))
            except LookupError as exc:
                print(exc)
                return 1
        elif args.cmd == "consent":
            from .consent import consent as _consent
            for line in _consent(ops, args.repo, args.sha, owner, note=args.note):
                print(line)
        elif args.cmd == "hold":
            from .consent import hold as _hold
            for line in _hold(ops, args.repo, args.sha, owner, note=args.note, release=args.release):
                print(line)
        elif args.cmd == "note":
            nid = ops.add_note(args.for_repo, owner, " ".join(args.text))
            print(f"note #{nid} left for {args.for_repo} (shown by `agent-ops session-start` there)")
        elif args.cmd == "notes":
            if args.done is not None:
                ops.close_note(args.done, owner)
                print(f"note #{args.done} done")
            else:
                repo = None if args.all else (args.repo or _repo_name("."))
                notes = ops.open_notes(repo)
                if not notes:
                    print("no open notes" + (f" for {repo}" if repo else ""))
                for n in notes:
                    print(f"  #{n['id']} {n['at'][:16]}Z {n['owner']} → {n['repo']}: {n['text']}")
        elif args.cmd == "session-start":
            for line in _session_start(ops):
                print(line)
        elif args.cmd == "sessions":
            from .sessions import collect, overview
            if args.json:
                print(json.dumps(collect(ops, hours=args.hours), ensure_ascii=False))
            else:
                for line in overview(ops, hours=args.hours):
                    print(line)
        elif args.cmd == "report":
            from .report import report as _report
            print(_report(ops, since=args.since, until=args.until))
        elif args.cmd == "journal":
            for entry in ops.journal(args.resource, since=args.since):
                print(f"  {entry['at']}  {entry['owner']:<20} {entry['note']}")
        elif args.cmd == "check":
            res = ops.check(args.name, owner, args.arg)
            if args.verdict:
                print(res.state if res.state in ("OK", "FAIL") else "UNKNOWN")
            else:
                print(res.summary())
                if res.output:
                    print(res.output)
            return {"OK": 0, "FAIL": 2}.get(res.state, 3)
        elif args.cmd == "checks":
            specs = ops.list_checks()
            if not specs:
                print("no checks registered")
            for c in specs:
                print(f"  {c.name:<20} timeout={c.timeout:g}s  {c.description or ' '.join(c.argv)}"
                      + (f"  [arg {c.arg_rule()}]" if c.takes_arg else ""))
        elif args.cmd == "resources":
            registry = ops.list_resources()
            if registry is None:
                print("no resource registry — any valid name can be claimed")
            for name, desc in sorted((registry or {}).items()):
                print(f"  {name:<20} {desc}")
    except AgentOpsError as exc:
        print(f"REFUSING: {exc}", file=sys.stderr)
        return 1
    finally:
        ops.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
