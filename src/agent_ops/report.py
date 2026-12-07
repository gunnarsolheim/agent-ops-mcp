"""`agent-ops report [--since 30d]`: the trial's measures, counted from the journal.

docs/PLAN-2026-10.md §4 names nine claims (M1–M9) and, for each, a measure
with a denominator and a control. This prints the ones the journal alone can
answer, so a verdict is a query and not a reading session. M4 (did a shipped
foreign commit need a fix within 24 h) needs the repos and stays a manual step;
M9 is the scenario suite.

Everything is read from journal rows; nothing is written. A row's `note`
formats are the ones lib.py, checks.py and the hooks write:
  hook-<repo>-push    "<VERDICT>[(…)] [reason] refs/…: N commit(s) would be pushed — a yours, b other
                       running sessions', c ended sessions', d unattributed[, e consented]; …"
  hook-<repo>-commit  "WARN: …" / "SUSPECT: …" / "NOTE: …"
  <resource>          "claimed (until=…): …" / "released by …" / "FORCE-released by … (was held by …)" / "REFUSED …"
  claim-guard         "REFUSED <resource>…: <command>" — the PreToolUse claim guard (not an M5 refusal)
  check-<name>        "OK, 0.3s — …" / "FAIL, …" / "UNKNOWN, …" / "REFUSED arg=…"
  consent             "consented <sha>… in <repo>: …"
  hold                "held <sha>… in <repo>: …" / "released <sha>… in <repo>"
  note                "#<id> for <repo>: …" / "#<id> for <repo>: done"
`--since pin` / `--until pin` cut at the latest `agent-ops pin`, so a change to the hooks can be
measured before and after (2026-10-12: consent v2 pinned ahead of the trial verdict).
"""
from __future__ import annotations

import re
import statistics
from collections import Counter, defaultdict
from datetime import datetime

from .lib import AgentOps, AgentOpsError
from .timeparse import parse_since

_PUSH_COUNTS = re.compile(
    r"(\d+) commit\(s\) would be pushed — (\d+) yours, (\d+) other running sessions', "
    r"(\d+) ended sessions', (\d+) unattributed(?:, (\d+) consented)?")
_VERDICT = re.compile(r"^(OK|FAIL|OVERRIDE|CONSENTED|UNKNOWN|CRASH|ERROR)(\([^)]*\))?( \[(.*?)\])?")
_REASON_NAMES_SESSION = re.compile(r"[A-Za-z]+-[0-9a-f]{2}\b|/\d+\b|\d{1,2}:\d{2}")


def _rows(ops: AgentOps, since: str | None, until: str | None = None) -> list[tuple[int, str, str, str, str]]:
    """(id, resource, at, owner, note): the id is what `render` prints for the rows to look at by hand."""
    with ops._lock:  # noqa: SLF001 — read-only, same connection discipline as journal()
        cur = ops._conn.execute("SELECT id, resource, at, owner, note FROM journal WHERE at >= ? AND at < ? ORDER BY id",
                                (since or "", until or "9999"))
        return cur.fetchall()


def _last_pin(ops: AgentOps) -> str:
    with ops._lock:  # noqa: SLF001
        row = ops._conn.execute("SELECT at FROM journal WHERE resource = 'agent-ops-pin' ORDER BY id DESC LIMIT 1").fetchone()
    if not row:
        raise AgentOpsError("no `agent-ops pin` in the journal to cut at")
    return row[0]


def _secs(a: str, b: str) -> float:
    return (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds()


def measures(rows: list[tuple]) -> dict:
    """The numbers behind the text, for tests and for later tooling.
    Rows are (id, resource, at, owner, note) from `_rows`; 4-tuples without the id are accepted (id None)."""
    m: dict = {}
    ids = [r[0] if len(r) == 5 else None for r in rows]
    rows = [tuple(r[-4:]) for r in rows]
    # ── pushes (M1, M2, M3, M8) ──────────────────────────────────────────
    pushes = [(i, r, at, o, n) for i, (r, at, o, n) in zip(ids, rows) if r.startswith("hook-") and r.endswith("-push")]
    verdicts: Counter = Counter()
    per_repo: dict[str, Counter] = defaultdict(Counter)
    shipped = Counter()               # commits that actually went out, by attribution
    overrides_with_reason = overrides_naming = overridden_refusals = resolved_by_consent = overrides_naming_none = upfront = 0
    own_push: list = []                 # refusals answered by an OK push from the same owner within the hour (#1092)
    peer_push: list = []                # refusals followed by a push from a session the refusal held commits of (#1833)
    fail_to_override: list[float] = []
    last_fail: dict[tuple[str, str], str] = {}
    last_override: dict[tuple[str, str], str] = {}
    fail_times: dict[tuple[str, str], list[str]] = defaultdict(list)   # every refusal row incl. retries, per repo+owner
    attempts: list[dict] = []                        # one per refusal attempt (retries folded): resolved or not
    open_attempt: dict[tuple[str, str], dict] = {}   # the latest attempt per repo+owner that nothing answered yet
    for i, r, at, o, n in pushes:
        # Key on the session name: the "/<pid>" after it changes when a session restarts or is resumed, and a
        # refusal answered after that looked unanswered (WSL review 2026-12-07, M2 #799 / #1262).
        full_owner, o = o, o.split("/")[0]   # the list to look at by hand still shows the full owner
        v = _VERDICT.match(n)
        if not v:
            verdicts["other"] += 1
            continue
        kind, detail, _, reason = v.groups()
        if kind == "FAIL" and detail == "(override without a reason)":
            kind = "FAIL-no-reason"
        elif kind == "FAIL" and detail == "(held)":
            kind = "FAIL-held"                      # its own session said wait (`agent-ops hold`, 2026-10-12)
        elif kind == "FAIL" and detail == "(override of a hold)":
            kind = "FAIL-override-of-hold"
        # One refusal = one attempt: the same owner refused again on the same repo within 5 min is a
        # retry (seconds apart in 3 of 22 rows on 10-09), not a second refusal. Overridden refusals are
        # counted from the OVERRIDE(FAIL) rows themselves, whatever their distance from the FAIL (one
        # was 75 min later): a pair is only used for the latency (infra-7b review, 2026-10-09).
        if kind in ("FAIL", "FAIL-no-reason"):
            fail_times[(r, o)].append(at)
        if kind in ("FAIL", "FAIL-no-reason") and (r, o) in last_fail and _secs(last_fail[(r, o)], at) <= 300:
            verdicts["FAIL-retry"] += 1
            last_fail[(r, o)] = at
            continue
        if kind == "OVERRIDE" and detail == "(FAIL)" and (r, o) in last_override and _secs(last_override[(r, o)], at) <= 300:
            verdicts["OVERRIDE-retry"] += 1
            last_override[(r, o)] = at
            continue
        verdicts[kind] += 1
        per_repo[r[5:-5]][kind] += 1
        if kind in ("FAIL", "FAIL-no-reason"):
            last_fail[(r, o)] = at
            fc = _PUSH_COUNTS.search(n)
            a = {"id": i, "at": at, "repo": r[5:-5], "owner": full_owner, "resolved": False,
                 "others": int(fc.group(3)) if fc else 0}
            attempts.append(a)
            open_attempt[(r, o)] = a
        pc = _PUSH_COUNTS.search(n)
        consented_push = kind == "CONSENTED" or (kind == "UNKNOWN" and pc is not None and int(pc.group(6) or 0) > 0)
        # An UNKNOWN push that carried consented commits is the same answer: after the consent the range also
        # held an ENDED session's commit, which makes the verdict UNKNOWN (warned, passed) instead of CONSENTED.
        # On host-a that was 3 of the 4 "neither within 1 h" rows on 2026-12-07 (#2671 #3075 #3084).
        if consented_push and (r, o) in last_fail and _secs(last_fail[(r, o)], at) <= 3600:
            # The refusal was resolved the intended way: the commit's own session consented (10-09).
            last_fail.pop((r, o))
            open_attempt.pop((r, o))["resolved"] = True
            resolved_by_consent += 1
        if kind == "OK" and (r, o) in open_attempt and _secs(open_attempt[(r, o)]["at"], at) <= 3600:
            # The third way out (2026-10-20, #1092 looked at): the refused session pushed only its own commits
            # (`git push origin <sha>:main`), and the peer pushed its own 65 s later. Not an override, not a
            # consent, and not "nobody answered": the refusal worked as designed.
            a = open_attempt.pop((r, o)); a["resolved"] = True
            last_fail.pop((r, o), None)
            own_push.append(a["id"])
        if kind in ("OK", "OVERRIDE", "CONSENTED"):
            # The fourth way out (2026-11-03, #1833 looked at; #153 and #380 had the same shape): the refusal held
            # another running session's commits, and that session pushed to the same repo within the hour, here
            # with an override naming the refused session's go. The journal does not say which commits each push
            # carried, so this class is "a peer pushed after", not proof that the same commits went out.
            for key in [k for k, a in open_attempt.items()
                        if k[0] == r and k[1] != o and a["others"] > 0 and _secs(a["at"], at) <= 3600]:
                a = open_attempt.pop(key); a["resolved"] = True
                last_fail.pop(key, None)
                peer_push.append(a["id"])
        if kind == "OVERRIDE":
            if detail == "(FAIL)":
                overridden_refusals += 1
                last_override[(r, o)] = at
                # Set up front = ALLOW_PUSH on the first try: no refusal row from this repo+owner in the hour
                # before, retries included. Counted directly, never as a difference of two populations
                # (2026-10-19: `overridden − pairs` printed −1 when an OVERRIDE(OK) made a pair).
                if not any(0 <= _secs(f, at) <= 3600 for f in fail_times[(r, o)] if f != at):
                    upfront += 1
            if reason:
                overrides_with_reason += 1
                if "{reason names none of:" in n:
                    overrides_naming_none += 1
                if _REASON_NAMES_SESSION.search(reason):
                    overrides_naming += 1
            if (r, o) in last_fail and _secs(last_fail[(r, o)], at) <= 3600:
                fail_to_override.append(_secs(last_fail.pop((r, o)), at))
                open_attempt.pop((r, o))["resolved"] = True
        c = _PUSH_COUNTS.search(n)
        if c and kind in ("OK", "OVERRIDE", "CONSENTED", "UNKNOWN"):
            total, mine, other, ended, unknown, consented = (int(x or 0) for x in c.groups())
            shipped["total"] += total
            shipped["yours"] += mine
            shipped["other running"] += other
            shipped["ended"] += ended
            shipped["unattributed"] += unknown
            shipped["consented"] += consented
    m["pushes"] = dict(verdicts)
    m["pushes_per_repo"] = {k: dict(v) for k, v in per_repo.items()}
    m["shipped"] = dict(shipped)
    refusals = verdicts["FAIL"] + verdicts["FAIL-no-reason"]
    # "Neither within 1 h" is the list of refusal attempts nothing answered inside the hour — no override, no
    # consent — as rows to look at by hand (on 10-09: one overridden 75 min later, one retried 3 h later, one
    # never). A list, not a formula: `attempts − pairs − consented` gave 4 where the rows gave 3 (2026-10-14).
    unpaired = [(a["at"], a["repo"], a["owner"], a["id"]) for a in attempts if not a["resolved"]]
    m["prevention"] = {"refusal_attempts": refusals, "overridden_refusals": overridden_refusals,
                       "overrides_set_up_front": upfront,
                       "resolved_by_consent": resolved_by_consent,
                       "resolved_by_own_push": len(own_push), "own_push_ids": own_push,
                       "resolved_by_peer_push": len(peer_push), "peer_push_ids": peer_push,
                       "not_overridden_within_1h": len(unpaired),
                       "unpaired": unpaired}
    m["overrides"] = {
        "total": verdicts["OVERRIDE"], "with_reason": overrides_with_reason, "reason_names_session_or_time": overrides_naming,
        "fail_to_override_n": len(fail_to_override),
        "fail_to_override_median_s": statistics.median(fail_to_override) if fail_to_override else None,
        "fail_to_override_under_40s": sum(1 for s in fail_to_override if s <= 40),
        "reason_names_none_of_the_refused": overrides_naming_none,
    }
    m["holds"] = {"recorded": sum(1 for r, _, _, n in rows if r == "hold" and n.startswith("held")),
                  "released": sum(1 for r, _, _, n in rows if r == "hold" and n.startswith("released")),
                  "pushes_refused": verdicts["FAIL-held"], "overrides_refused": verdicts["FAIL-override-of-hold"]}
    m["notes"] = {"left": sum(1 for r, _, _, n in rows if r == "note" and not n.endswith(": done")),
                  "done": sum(1 for r, _, _, n in rows if r == "note" and n.endswith(": done"))}
    m["consents_recorded"] = sum(1 for r, _, _, _ in rows if r == "consent")
    # ── locks (M5) ───────────────────────────────────────────────────────
    lock_rows = [(r, at, o, n) for r, at, o, n in rows
                 if not r.startswith(("hook-", "check-")) and r not in ("consent", "hold", "note", "agent-ops-pin", "claim-guard")]
    # claim-guard rows are the PreToolUse hook refusing a guarded write without the claim: a success of the
    # tool, not a lock conflict, so they are counted apart from M5's refused claims (2026-10-13 review)
    guard_refusals = sum(1 for r, _, _, n in rows if r == "claim-guard" and n.startswith("REFUSED"))
    claims = sum(1 for *_, n in lock_rows if n.startswith("claimed"))
    refused = sum(1 for *_, n in lock_rows if n.startswith("REFUSED"))
    # lib.release writes "FORCE-released by X (was held by Y)"; "released (forced)" is the older test-only spelling
    forced = sum(1 for *_, n in lock_rows if n.startswith("FORCE-released") or (n.startswith("released") and "forc" in n))
    near = 0
    by_res: dict[str, list] = defaultdict(list)
    for r, at, o, n in lock_rows:
        if n.startswith(("claimed", "released", "FORCE-released")):
            by_res[r].append((at, o, n))
    for evs in by_res.values():
        for i in range(1, len(evs)):
            at, o, n = evs[i]
            pat, po, pn = evs[i - 1]
            if n.startswith("claimed") and pn.startswith(("released", "FORCE-released")) and po != o and _secs(pat, at) <= 600:
                near += 1
    m["locks"] = {"claims": claims, "refused": refused, "forced_releases": forced, "near_misses_10min": near,
                  "guard_refusals": guard_refusals,
                  "resources": len({r for r, *_ in lock_rows if any(n.startswith("claimed") for *_, n in by_res.get(r, []))})}
    # ── commit hook (M6) ─────────────────────────────────────────────────
    cm = Counter()
    for r, _, _, n in rows:
        if r.startswith("hook-") and r.endswith("-commit"):
            cm[n.split(":", 1)[0].strip()] += 1
    m["commit_warnings"] = dict(cm)
    # ── checks (M7) ──────────────────────────────────────────────────────
    ck: dict[str, Counter] = defaultdict(Counter)
    rerun_smaller = 0
    last_check: dict[tuple[str, str], tuple[str, str]] = {}
    for r, at, o, n in rows:
        if not r.startswith("check-"):
            continue
        state = n.split(",", 1)[0].split(" ", 1)[0]
        ck[r[6:]][state] += 1
        arg = re.search(r"\barg=(\S+)", n)
        if arg and (r, o) in last_check and _secs(last_check[(r, o)][0], at) <= 600 and last_check[(r, o)][1] != arg.group(1):
            rerun_smaller += 1
        if arg:
            last_check[(r, o)] = (at, arg.group(1))
    m["checks"] = {k: dict(v) for k, v in ck.items()}
    m["checks_rerun_other_arg_10min"] = rerun_smaller
    m["rows"] = len(rows)
    m["owners"] = len({o for _, _, o, _ in rows})
    return m


def render(m: dict, since_label: str, window: tuple[str, str] | None) -> str:
    L = []
    w = f"{window[0][:16]}Z → {window[1][:16]}Z" if window else "no rows"
    L.append(f"agent-ops report — since {since_label} ({w}); {m['rows']} journal rows, {m['owners']} identities")
    p, s, o = m["pushes"], m["shipped"], m["overrides"]
    total_push = sum(p.values())
    L.append("")
    L.append(f"M1 attribution — commits shipped: {s.get('total', 0)}: {s.get('yours', 0)} yours, "
             f"{s.get('other running', 0)} other running, {s.get('ended', 0)} ended, {s.get('unattributed', 0)} unattributed, "
             f"{s.get('consented', 0)} consented")
    if s.get("total"):
        attributed = s["total"] - s.get("unattributed", 0)
        L.append(f"    attributed share {attributed}/{s['total']} = {100 * attributed / s['total']:.0f} %")
    L.append(f"M2 prevention — pushes {total_push}: " + ", ".join(f"{k} {v}" for k, v in sorted(p.items())))
    pv = m["prevention"]
    L.append(f"    refusal attempts {pv['refusal_attempts']} (retries within 5 min folded: {p.get('FAIL-retry', 0)}); "
             f"OVERRIDE(FAIL) rows {pv['overridden_refusals']}, of which set up front with no refusal in the hour before {pv['overrides_set_up_front']}; "
             f"resolved by the owner's consent within 1 h: {pv['resolved_by_consent']}; "
             f"resolved by pushing own commits only within 1 h: {pv.get('resolved_by_own_push', 0)}; "
             f"followed by a push from the other session within 1 h: {pv.get('resolved_by_peer_push', 0)}"
             + (" (" + " ".join(f"#{x}" for x in pv.get("peer_push_ids", []) if x is not None) + ")" if any(x is not None for x in pv.get("peer_push_ids", [])) else "")
             + "; "
             f"neither within 1 h: {pv['not_overridden_within_1h']} (look at each by hand"
             + (": " + " ".join(f"#{u[3]}" for u in pv["unpaired"] if u[3] is not None) if any(u[3] is not None for u in pv["unpaired"]) else "")
             + "); "
             f"CONSENTED {p.get('CONSENTED', 0)}; consents recorded {m['consents_recorded']}")
    for repo, c in sorted(m["pushes_per_repo"].items()):
        L.append(f"    {repo:<16} " + ", ".join(f"{k} {v}" for k, v in sorted(c.items())))
    med = o["fail_to_override_median_s"]
    L.append(f"M3 overrides — {o['total']}: with reason {o['with_reason']}, reason names a session or time {o['reason_names_session_or_time']}; "
             f"FAIL→OVERRIDE pairs {o['fail_to_override_n']}, median {med:.0f} s, under 40 s {o['fail_to_override_under_40s']}"
             if med is not None else
             f"M3 overrides — {o['total']}: with reason {o['with_reason']}, reason names a session or time {o['reason_names_session_or_time']}; no FAIL→OVERRIDE pairs")
    L.append(f"    reason names none of the sessions the refusal listed (since 2026-10-12): {o['reason_names_none_of_the_refused']}; "
             f"holds recorded {m['holds']['recorded']}, released {m['holds']['released']}, pushes refused by a hold "
             f"{m['holds']['pushes_refused']}, overrides refused by a hold {m['holds']['overrides_refused']}")
    L.append("M4 harm — manual: for each OVERRIDE/CONSENTED push, a fix or revert on the same files within 24 h? (needs the repos)")
    k = m["locks"]
    per100 = f"{100 * k['refused'] / k['claims']:.1f}" if k["claims"] else "–"
    L.append(f"M5 locks — claims {k['claims']} on {k['resources']} resources, refused {k['refused']} ({per100} per 100), "
             f"forced releases {k['forced_releases']}, near-misses (claim ≤10 min after another owner's release) {k['near_misses_10min']}; "
             f"claim-guard refusals (a guarded write without the claim, not counted above) {k['guard_refusals']}")
    cw = m["commit_warnings"]
    L.append(f"M6 commit hook — " + (", ".join(f"{k} {v}" for k, v in sorted(cw.items())) if cw else "no warnings journaled"))
    ck = m["checks"]
    L.append("M7 checks — " + ("; ".join(f"{n}: " + ", ".join(f"{k} {v}" for k, v in sorted(c.items())) for n, c in sorted(ck.items())) if ck else "none")
             + f"; re-run with another argument within 10 min: {m['checks_rerun_other_arg_10min']}")
    L.append(f"M8 cost — CRASH {p.get('CRASH', 0)}, ERROR {p.get('ERROR', 0)}, UNKNOWN pushes {p.get('UNKNOWN', 0)} (warned, passed)")
    L.append("")
    L.append("Controls and the retroactive baseline are in docs/PLAN-2026-10.md §4. n is the count shown; label claims as hypotheses while it is small.")
    return "\n".join(L)


def report(ops: AgentOps, since: str | None = "30d", until: str | None = None) -> str:
    try:
        bound = _last_pin(ops) if since == "pin" else parse_since(since)
        end = None if until is None else _last_pin(ops) if until == "pin" else parse_since(until)
    except ValueError as exc:
        raise AgentOpsError(str(exc)) from None
    rows = _rows(ops, bound, end)
    window = (rows[0][2], rows[-1][2]) if rows else None       # rows carry the id first since 2026-10-20
    label = (since or "ever") + (f" until {until}" if until else "")
    out = render(measures(rows), label, window)
    try:                                                    # the release the hooks run vs this checkout
        from .install import release_lag
        lag = release_lag()
        if lag:
            out = out.replace("\n", "\n" + lag + "\n", 1)
    except Exception:  # noqa: BLE001 — a report never fails on this
        pass
    return out
