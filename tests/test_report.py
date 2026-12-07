"""`agent-ops report`: the trial's measures from seeded journal rows."""
import pytest

from agent_ops.lib import AgentOps, AgentOpsError
from agent_ops.report import measures, report


def seed(ops, rows):
    """rows: (resource, at, owner, note) written straight in, so timestamps are ours."""
    with ops._lock:  # noqa: SLF001
        ops._conn.executemany("INSERT INTO journal (resource, at, owner, note) VALUES (?, ?, ?, ?)", rows)


PUSH = "refs/heads/main: {n} commit(s) would be pushed — {y} yours, {o} other running sessions', {e} ended sessions', {u} unattributed{c}; you = x"


def push(n=1, y=1, o=0, e=0, u=0, c=0):
    return PUSH.format(n=n, y=y, o=o, e=e, u=u, c=f", {c} consented" if c else "")


@pytest.fixture
def ops(tmp_path):
    o = AgentOps(tmp_path / "t.db")
    yield o
    o.close()


def test_pushes_overrides_and_latency(ops):
    seed(ops, [
        ("hook-r-push", "2026-10-01T10:00:00+00:00", "a/1", "OK " + push(2, 2)),
        ("hook-r-push", "2026-10-01T10:05:00+00:00", "a/1", "FAIL " + push(2, 1, 1)),
        ("hook-r-push", "2026-10-01T10:05:20+00:00", "a/1", "OVERRIDE(FAIL) " + push(2, 1, 1)),
        ("hook-r-push", "2026-10-01T11:00:00+00:00", "b/2", "FAIL " + push(1, 0, 1)),
        ("hook-r-push", "2026-10-01T11:10:00+00:00", "b/2", "OVERRIDE(FAIL) [a/1 agreed 11:09] " + push(1, 0, 1)),
        ("hook-s-push", "2026-10-02T09:00:00+00:00", "c/3", "FAIL " + push(1, 0, 1)),            # resolved by consent at 09:30
        ("hook-s-push", "2026-10-02T09:30:00+00:00", "c/3", "CONSENTED " + push(2, 1, 0, 0, 0, 1)),
        ("hook-s-push", "2026-10-02T09:40:00+00:00", "c/3", "UNKNOWN " + push(1, 0, 0, 0, 1)),
        ("hook-s-push", "2026-10-02T09:50:00+00:00", "c/3", "FAIL(override without a reason) " + push(1, 0, 1)),
        ("hook-s-push", "2026-10-02T09:50:05+00:00", "c/3", "FAIL " + push(1, 0, 1)),              # retry 5 s later
        ("hook-r-push", "2026-10-03T08:00:00+00:00", "a/1", "FAIL " + push(1, 0, 1)),
        ("hook-r-push", "2026-10-03T09:15:00+00:00", "a/1", "OVERRIDE(FAIL) " + push(1, 0, 1)),   # 75 min: no pair, still overridden
        ("consent", "2026-10-02T09:20:00+00:00", "d/4", "consented abc1234 in s: done"),
    ])
    m = measures(ops._conn.execute("SELECT resource, at, owner, note FROM journal ORDER BY id").fetchall())
    assert m["pushes"] == {"OK": 1, "FAIL": 4, "OVERRIDE": 3, "CONSENTED": 1, "UNKNOWN": 1, "FAIL-no-reason": 1, "FAIL-retry": 1}
    # attempts 5 (FAIL 4 + no-reason 1), overridden 3 (the OVERRIDE(FAIL) rows, incl. the 75-min one), never 2
    pv = m["prevention"]
    assert (pv["refusal_attempts"], pv["overridden_refusals"], pv["overrides_set_up_front"],
            pv["resolved_by_consent"], pv["not_overridden_within_1h"]) == (5, 3, 1, 1, 2)
    # shipped = OK + OVERRIDE + CONSENTED + UNKNOWN rows, never the FAIL rows (they didn't ship)
    assert m["shipped"] == {"total": 9, "yours": 4, "other running": 3, "ended": 0, "unattributed": 1, "consented": 1}
    o = m["overrides"]
    assert o["total"] == 3 and o["with_reason"] == 1 and o["reason_names_session_or_time"] == 1
    assert o["fail_to_override_n"] == 2 and o["fail_to_override_median_s"] == (20 + 600) / 2 and o["fail_to_override_under_40s"] == 1
    assert m["consents_recorded"] == 1
    text = report(ops, since=None)
    assert "refusal attempts 5 (retries within 5 min folded: 1); OVERRIDE(FAIL) rows 3, of which set up front" in text and "resolved by the owner's consent within 1 h: 1" in text and "neither within 1 h: 2" in text
    assert "attributed share 8/9 = 89 %" in text
    assert "r                FAIL 3, OK 1, OVERRIDE 3" in text


def test_locks_checks_and_commit_warnings(ops):
    seed(ops, [
        ("deploy", "2026-10-01T10:00:00+00:00", "a/1", "claimed (until=…): x"),
        ("deploy", "2026-10-01T10:30:00+00:00", "a/1", "released by a/1"),
        ("deploy", "2026-10-01T10:35:00+00:00", "b/2", "claimed (until=…): y"),       # near-miss: 5 min after a/1
        ("deploy", "2026-10-01T10:40:00+00:00", "c/3", "REFUSED claim by c/3 (wanted for: z): held"),
        ("deploy", "2026-10-01T12:00:00+00:00", "c/3", "FORCE-released by c/3 (was held by b/2)"),
        ("gpu", "2026-10-01T13:00:00+00:00", "a/1", "claimed (until=…): job"),
        ("hook-r-commit", "2026-10-01T13:01:00+00:00", "a/1", "WARN:  f OTHER: b/2"),
        ("hook-r-commit", "2026-10-01T13:02:00+00:00", "a/1", "SUSPECT: g"),
        ("check-box-mem", "2026-10-01T14:00:00+00:00", "a/1", "UNKNOWN, 0.3s on arg=1G — fits only by swapping"),
        ("check-box-mem", "2026-10-01T14:03:00+00:00", "a/1", "OK, 0.3s on arg=600M — fits"),       # re-run smaller
        ("check-web", "2026-10-01T14:05:00+00:00", "a/1", "FAIL, 1.0s — 503"),
    ])
    m = measures(ops._conn.execute("SELECT resource, at, owner, note FROM journal ORDER BY id").fetchall())
    assert m["locks"] == {"claims": 3, "refused": 1, "forced_releases": 1, "near_misses_10min": 1, "guard_refusals": 0, "resources": 2}
    assert m["commit_warnings"] == {"WARN": 1, "SUSPECT": 1}
    assert m["checks"] == {"box-mem": {"UNKNOWN": 1, "OK": 1}, "web": {"FAIL": 1}}
    assert m["checks_rerun_other_arg_10min"] == 1
    text = report(ops, since=None)
    assert "refused 1 (33.3 per 100)" in text and "near-misses" in text


def test_forced_release_written_by_lib_is_counted(ops):
    """2026-11-20: report counted 0 forced releases while the journal held FORCE-released rows (WSL 11-11,
    host-a box-deploy 11-09 + gpu 11-19) - the counter matched only notes starting "released"."""
    ops.claim("bench", "a/1", "x")
    ops.release("bench", "b/2", force=True)
    ops.claim("bench", "c/3", "y")                    # another owner, within 10 min of the forced release
    m = measures(ops._conn.execute("SELECT resource, at, owner, note FROM journal ORDER BY id").fetchall())
    assert m["locks"]["forced_releases"] == 1
    assert m["locks"]["near_misses_10min"] == 1


def test_since_takes_days_and_refuses_nonsense(ops):
    seed(ops, [("x", "2020-01-01T00:00:00+00:00", "a", "claimed (until=…): old")])
    assert "claims 0" in report(ops, since="30d")
    assert "claims 1" in report(ops, since=None)
    with pytest.raises(AgentOpsError):
        report(ops, since="lately")


def test_an_empty_journal_reports_zeros(ops):
    text = report(ops, since="1d")
    assert "no rows" in text and "pushes 0" in text


def test_holds_flagged_reasons_and_notes_are_counted(ops):
    seed(ops, [
        ("hold", "2026-10-12T10:00:00+00:00", "b/2", "held abc1234 in r: asking my user"),
        ("hook-r-push", "2026-10-12T10:01:00+00:00", "a/1", "FAIL(held) " + push(1, 0, 1)),
        ("hook-r-push", "2026-10-12T10:02:00+00:00", "a/1", "FAIL(override of a hold) [user said push] " + push(1, 0, 1)),
        ("hook-r-push", "2026-10-12T11:00:00+00:00", "c/3", "OVERRIDE(FAIL) [docs by dev] {reason names none of: b} " + push(1, 0, 1)),
        ("hold", "2026-10-12T11:05:00+00:00", "b/2", "released abc1234 in r"),
        ("note", "2026-10-12T11:06:00+00:00", "d/4", "#1 for agent-ops-mcp: review items"),
        ("note", "2026-10-12T11:07:00+00:00", "e/5", "#1 for agent-ops-mcp: done"),
    ])
    from agent_ops.report import _rows
    m = measures(_rows(ops, None))
    assert m["holds"] == {"recorded": 1, "released": 1, "pushes_refused": 1, "overrides_refused": 1}
    assert m["overrides"]["reason_names_none_of_the_refused"] == 1
    assert m["notes"] == {"left": 1, "done": 1}
    assert m["locks"]["claims"] == 0                       # hold/note rows are not lock rows
    assert m["prevention"]["refusal_attempts"] == 0        # the old measure keeps its meaning


def test_since_and_until_pin_cut_at_the_latest_pin(ops):
    seed(ops, [
        ("hook-r-push", "2026-10-12T09:00:00+00:00", "a/1", "OK " + push()),
        ("agent-ops-pin", "2026-10-12T10:00:00+00:00", "a/1", "pinned …"),
        ("hook-r-push", "2026-10-12T11:00:00+00:00", "a/1", "OK " + push()),
        ("hook-r-push", "2026-10-12T12:00:00+00:00", "a/1", "OK " + push()),
    ])
    before = report(ops, since=None, until="pin")
    after = report(ops, since="pin")
    assert "M2 prevention — pushes 1:" in before and "M2 prevention — pushes 2:" in after, (before, after)


def test_pin_cut_without_a_pin_is_refused(ops):
    with pytest.raises(AgentOpsError, match="no `agent-ops pin`"):
        report(ops, since="pin")


def test_claim_guard_refusals_are_not_m5_refused_claims(tmp_path, monkeypatch):
    """A guard refusal is the hook working, not a lock conflict (review 2026-10-13)."""
    from agent_ops.lib import AgentOps
    from agent_ops.report import report
    monkeypatch.setenv("AGENT_OPS_DB", str(tmp_path / "ops.db"))
    ops = AgentOps()
    ops.log_event("claim-guard", "me-1/1", "REFUSED tia-bench: powershell -File compile.ps1")
    out = report(ops, since="1h")
    ops.close()
    m5 = next(l for l in out.splitlines() if l.startswith("M5"))
    assert "refused 0 (" in m5 and "claim-guard refusals" in m5 and m5.rstrip().endswith("1")


# ── 2026-10-20: up-front overrides counted directly; unpaired refusals listed by row id ──

def rows_with_ids(ops):
    return ops._conn.execute("SELECT id, resource, at, owner, note FROM journal ORDER BY id").fetchall()  # noqa: SLF001


def test_up_front_override_is_counted_directly_not_by_subtraction(ops):
    """2026-10-19 (host-a): `overridden − pairs` printed −1 because M3's pairs also take an OVERRIDE(OK).
    One OVERRIDE(FAIL) with no refusal before it, plus a FAIL answered by an OVERRIDE(OK): up front = 1."""
    seed(ops, [
        ("hook-r-push", "2026-10-01T10:00:00+00:00", "a/1", "OVERRIDE(FAIL) [b/2 agreed 09:58] " + push(2, 1, 1)),
        ("hook-r-push", "2026-10-01T11:00:00+00:00", "b/2", "FAIL " + push(1, 0, 1)),
        ("hook-r-push", "2026-10-01T11:05:00+00:00", "b/2", "OVERRIDE(OK) [a/1 agreed 11:04] " + push(1, 0, 1)),
    ])
    m = measures(rows_with_ids(ops))
    pv, o = m["prevention"], m["overrides"]
    assert pv["overridden_refusals"] == 1 and pv["overrides_set_up_front"] == 1
    assert o["fail_to_override_n"] == 1 and o["fail_to_override_median_s"] == 300
    assert pv["not_overridden_within_1h"] == 0 and pv["unpaired"] == []


def test_two_pairs_and_one_overridden_refusal_give_zero_up_front_never_minus_one(ops):
    """The exact host-a shape of 2026-10-19: 1 OVERRIDE(FAIL) row (paired) + 1 FAIL→OVERRIDE(OK) pair → 1 − 2 = −1 before."""
    seed(ops, [
        ("hook-r-push", "2026-10-01T09:00:00+00:00", "a/1", "FAIL " + push(1, 0, 1)),
        ("hook-r-push", "2026-10-01T09:01:00+00:00", "a/1", "OVERRIDE(FAIL) [b/2 agreed] " + push(1, 0, 1)),
        ("hook-r-push", "2026-10-01T11:00:00+00:00", "b/2", "FAIL " + push(1, 0, 1)),
        ("hook-r-push", "2026-10-01T11:05:00+00:00", "b/2", "OVERRIDE(OK) [a/1 agreed] " + push(1, 0, 1)),
    ])
    m = measures(rows_with_ids(ops))
    assert m["prevention"]["overrides_set_up_front"] == 0
    assert m["overrides"]["fail_to_override_n"] == 2
    assert "set up front with no refusal in the hour before 0;" in report(ops, since=None)


def test_a_retry_counts_as_a_refusal_before_the_override(ops):
    """The retry is folded as an attempt but it is still a refusal row: an override 2 min after it is not up front."""
    seed(ops, [
        ("hook-r-push", "2026-10-01T09:00:00+00:00", "a/1", "FAIL " + push(1, 0, 1)),
        ("hook-r-push", "2026-10-01T10:02:00+00:00", "a/1", "FAIL " + push(1, 0, 1)),     # > 5 min: a new attempt
        ("hook-r-push", "2026-10-01T10:03:00+00:00", "a/1", "FAIL " + push(1, 0, 1)),     # retry
        ("hook-r-push", "2026-10-01T10:05:00+00:00", "a/1", "OVERRIDE(FAIL) " + push(1, 0, 1)),
    ])
    pv = measures(rows_with_ids(ops))["prevention"]
    assert pv["refusal_attempts"] == 2 and pv["overrides_set_up_front"] == 0
    # 09:00 was never answered inside its hour; 10:02 was (the pair uses the retry's time, 2 min)
    assert pv["not_overridden_within_1h"] == 1 and [u[3] for u in pv["unpaired"]] == [1]


def test_unpaired_refusals_are_listed_by_journal_id(ops):
    """2026-10-14: the formula said 4 where the rows gave 3; now the rows themselves are listed, so
    'look at each by hand' needs no SQL. 75-min override and never-answered are listed; consented is not."""
    seed(ops, [
        ("hook-r-push", "2026-10-03T08:00:00+00:00", "a/1", "FAIL " + push(1, 0, 1)),            # id 1: overridden 75 min later
        ("hook-r-push", "2026-10-03T09:15:00+00:00", "a/1", "OVERRIDE(FAIL) " + push(1, 0, 1)),  # id 2
        ("hook-s-push", "2026-10-03T10:00:00+00:00", "b/2", "FAIL " + push(1, 0, 1)),            # id 3: never answered
        ("hook-t-push", "2026-10-03T12:00:00+00:00", "c/3", "FAIL " + push(1, 0, 1)),            # id 4: consented 20 min later
        ("hook-t-push", "2026-10-03T12:20:00+00:00", "c/3", "CONSENTED " + push(1, 0, 0, 0, 0, 1)),
    ])
    m = measures(rows_with_ids(ops))
    pv = m["prevention"]
    assert pv["refusal_attempts"] == 3 and pv["resolved_by_consent"] == 1
    assert pv["not_overridden_within_1h"] == 2
    assert pv["unpaired"] == [("2026-10-03T08:00:00+00:00", "r", "a/1", 1), ("2026-10-03T10:00:00+00:00", "s", "b/2", 3)]
    assert pv["overrides_set_up_front"] == 1          # the 75-min override had no refusal inside its hour
    text = report(ops, since=None)
    assert "neither within 1 h: 2 (look at each by hand: #1 #3);" in text


def test_rows_without_ids_still_work_and_print_no_ids(ops):
    seed(ops, [
        ("hook-r-push", "2026-10-03T10:00:00+00:00", "b/2", "FAIL " + push(1, 0, 1)),
    ])
    m = measures(ops._conn.execute("SELECT resource, at, owner, note FROM journal ORDER BY id").fetchall())  # noqa: SLF001
    assert m["prevention"]["not_overridden_within_1h"] == 1 and m["prevention"]["unpaired"][0][3] is None
    from agent_ops.report import render
    assert "neither within 1 h: 1 (look at each by hand);" in render(m, "ever", None)


def test_a_refusal_answered_by_pushing_own_commits_only_is_its_own_class(ops):
    """2026-10-20, #1092 looked at: refused with a peer's 4-second-old commit, pushed its own sha alone 12 s later
    (OK, fewer commits), the peer pushed its own 65 s after. Not 'neither within 1 h': the refusal worked."""
    seed(ops, [
        ("hook-r-push", "2026-10-13T13:19:23+00:00", "a/1", "FAIL " + push(2, 1, 1)),          # id 1
        ("hook-r-push", "2026-10-13T13:19:30+00:00", "a/1", "FAIL " + push(2, 1, 1)),          # id 2: retry, folded
        ("hook-r-push", "2026-10-13T13:19:35+00:00", "a/1", "OK " + push(1, 1, 0)),            # id 3: own commit only
        ("hook-r-push", "2026-10-13T13:20:43+00:00", "b/2", "OK " + push(1, 1, 0)),            # id 4: the peer's own
        ("hook-s-push", "2026-10-13T15:00:00+00:00", "c/3", "FAIL " + push(1, 0, 1)),          # id 5: nobody answered
    ])
    m = measures(rows_with_ids(ops))
    pv = m["prevention"]
    assert pv["refusal_attempts"] == 2 and m["pushes"]["FAIL-retry"] == 1
    assert pv["resolved_by_own_push"] == 1 and pv["own_push_ids"] == [1]
    assert pv["not_overridden_within_1h"] == 1 and pv["unpaired"][0][3] == 5
    text = report(ops, since=None)
    assert "resolved by pushing own commits only within 1 h: 1; followed by a push from the other session within 1 h: 0; neither within 1 h: 1 (look at each by hand: #5)" in text


def test_a_refusal_followed_by_the_held_peer_pushing_is_its_own_class(ops):
    """2026-11-03, #1833 looked at: botrepo-83 refused (its 1 commit + 2 of infra-34's); 86 s later infra-34
    was refused too and overrode with a reason naming botrepo-83's go. Not 'neither within 1 h'. A refusal that held
    no other running session's commits, or a peer push after the hour, stays on the by-hand list."""
    seed(ops, [
        ("hook-r-push", "2026-10-26T14:53:57+00:00", "a/1", "FAIL " + push(3, 1, 2)),                       # id 1
        ("hook-r-push", "2026-10-26T14:55:19+00:00", "b/2", "FAIL " + push(4, 3, 1)),                       # id 2
        ("hook-r-push", "2026-10-26T14:55:24+00:00", "b/2", "OVERRIDE(FAIL) [a/1 agreed ~15:55] " + push(4, 3, 1)),  # id 3
        ("hook-s-push", "2026-10-26T15:00:00+00:00", "c/3", "FAIL " + push(1, 0, 0, 1)),                    # id 4: no running peer held
        ("hook-s-push", "2026-10-26T15:01:00+00:00", "d/4", "OK " + push(1, 1, 0)),                         # id 5: does not settle id 4
        ("hook-t-push", "2026-10-26T15:00:00+00:00", "e/5", "FAIL " + push(2, 1, 1)),                       # id 6
        ("hook-t-push", "2026-10-26T16:30:00+00:00", "f/6", "OK " + push(1, 1, 0)),                         # id 7: after the hour
    ])
    pv = measures(rows_with_ids(ops))["prevention"]
    assert pv["resolved_by_peer_push"] == 1 and pv["peer_push_ids"] == [1]
    assert sorted(u[3] for u in pv["unpaired"]) == [4, 6]
    assert "followed by a push from the other session within 1 h: 1 (#1); neither within 1 h: 2" in report(ops, since=None)


def test_a_refusal_answered_after_the_session_restarted_counts_as_consented(ops):
    """WSL review 2026-12-07 (M2 #799 / #1262): the owner's pid changes when a session restarts or is
    resumed; the consented push from the same session must still answer its refusal."""
    seed(ops, [
        ("hook-r-push", "2026-12-01T10:00:00+00:00", "a-1/111", "FAIL " + push(2, 1, 1)),
        ("hook-r-push", "2026-12-01T10:26:00+00:00", "a-1/222", "CONSENTED " + push(2, 1, 0, 0, 0, 1)),
    ])
    pv = measures(rows_with_ids(ops))["prevention"]
    assert pv["resolved_by_consent"] == 1 and pv["not_overridden_within_1h"] == 0


def test_an_unknown_push_carrying_consented_commits_answers_the_refusal(ops):
    """host-a 2026-12-07 (#2671 #3075 #3084): after the consent the range also held an ENDED session's commit,
    so the push was journaled UNKNOWN, not CONSENTED. An UNKNOWN without consented commits answers nothing."""
    seed(ops, [
        ("hook-r-push", "2026-12-01T10:00:00+00:00", "a-1/111", "FAIL " + push(3, 1, 1, 1)),
        ("hook-r-push", "2026-12-01T10:00:30+00:00", "a-1/111", "UNKNOWN " + push(3, 1, 0, 1, 0, 1)),
        ("hook-s-push", "2026-12-01T11:00:00+00:00", "b-2/333", "FAIL " + push(3, 1, 1, 1)),
        ("hook-s-push", "2026-12-01T11:00:30+00:00", "b-2/333", "UNKNOWN " + push(3, 1, 0, 1)),
    ])
    pv = measures(rows_with_ids(ops))["prevention"]
    assert pv["resolved_by_consent"] == 1
    assert pv["not_overridden_within_1h"] == 1 and [u[3] for u in pv["unpaired"]] == [3]
