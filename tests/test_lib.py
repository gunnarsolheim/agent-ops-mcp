import sqlite3
import threading

import pytest

from agent_ops.lib import AgentOps, AgentOpsError, AlreadyClaimed, NotClaimed, NotHolder


def expire(tmp_path, resource):
    """Move a claim's deadline an hour back. A claim can no longer be made
    with a past deadline ("+0m" is refused), so tests expire a real one."""
    import sqlite3
    with sqlite3.connect(tmp_path / "test.db") as c:
        c.execute("UPDATE locks SET until_epoch = until_epoch - 3600 WHERE resource = ?", (resource,))


@pytest.fixture
def ops(tmp_path):
    o = AgentOps(tmp_path / "test.db")
    yield o
    o.close()


def test_claim_then_status(ops):
    row = ops.claim("console-a", "sess-a", why="R7 driver", until="+45m")
    assert row.owner == "sess-a"
    [status_row] = ops.status("console-a")
    assert status_row.owner == "sess-a"
    assert not status_row.expired


def test_claim_refuses_when_held(ops):
    ops.claim("console-a", "sess-a", why="driving", until="+45m")
    with pytest.raises(AlreadyClaimed):
        ops.claim("console-a", "sess-b", why="also driving", until="+45m")


def test_claim_open_ended_allowed_but_not_default(ops):
    row = ops.claim("hbvm", "sess-a", why="reading logs")
    assert row.until is None


def test_malformed_until_refuses_not_degrades(ops):
    with pytest.raises(AgentOpsError):
        ops.claim("hbvm", "sess-a", why="x", until="not-a-time")
    # and it must NOT have silently claimed with no deadline
    assert ops.status("hbvm") == []


def test_expired_is_reported_not_free(ops, tmp_path):
    ops.claim("millvm", "sess-a", why="build", until="+1m")
    expire(tmp_path, "millvm")
    [status_row] = ops.status("millvm")
    assert status_row.expired
    # Still "claimed" from a second claimer's point of view:
    with pytest.raises(AlreadyClaimed) as exc_info:
        ops.claim("millvm", "sess-b", why="taking it", until="+45m")
    assert exc_info.value.expired is True


def test_renew_requires_holder(ops):
    ops.claim("hbvm", "sess-a", why="x", until="+10m")
    with pytest.raises(NotHolder):
        ops.renew("hbvm", "sess-b", until="+20m")
    row = ops.renew("hbvm", "sess-a", until="+20m")
    assert row.owner == "sess-a"


def test_release_requires_holder_unless_forced(ops):
    ops.claim("hbvm", "sess-a", why="x", until="+10m")
    with pytest.raises(NotHolder):
        ops.release("hbvm", "sess-b")
    ops.release("hbvm", "sess-b", force=True)
    assert ops.status("hbvm") == []


def test_release_not_claimed_refuses(ops):
    with pytest.raises(NotClaimed):
        ops.release("nothing-here", "sess-a")


def test_resource_name_validation(ops):
    with pytest.raises(AgentOpsError):
        ops.claim("../../etc/passwd", "sess-a")
    with pytest.raises(AgentOpsError):
        ops.claim("has spaces", "sess-a")


def test_journal_is_append_only_and_records_claim_and_force_release(ops):
    ops.claim("hbvm", "sess-a", why="reading Test Manager", until="+10m")
    ops.release("hbvm", "sess-a")
    entries = ops.journal("hbvm")
    assert len(entries) == 2
    assert "claimed" in entries[0]["note"]
    assert "released" in entries[1]["note"]
    # journal has no update/delete API at all — nothing to assert beyond
    # "the class exposes no such method":
    assert not hasattr(ops, "edit_journal")
    assert not hasattr(ops, "delete_journal")


def test_concurrent_claim_only_one_winner(tmp_path):
    """The check-then-write race: two callers pass the "is it claimed" check in
    the same instant. Exactly one must win; the loser must get a clean
    refusal, never a silently overwritten claim."""
    db_path = tmp_path / "race.db"
    winners = []
    errors = []

    def attempt(name):
        ops = AgentOps(db_path)
        try:
            ops.claim("console-a", name, why="race", until="+10m")
            winners.append(name)
        except AlreadyClaimed:
            errors.append(name)
        finally:
            ops.close()

    threads = [threading.Thread(target=attempt, args=(f"sess-{i}",)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(winners) == 1
    assert len(errors) == 7


def _hold_open_transaction_between_check_and_write(ops, other):
    """Wrap `ops._get` so that, at the moment `ops` has read the holder and
    not yet written, `other` (a second connection = another MCP server
    process) tries to force-release and re-claim. Returns what `other` saw."""
    seen = []
    orig = ops._get

    def racing_get(resource):
        row = orig(resource)
        ops._get = orig  # fire once
        try:
            other.release(resource, "owner", force=True)
            other.claim(resource, "sess-c", why="grabbed it", until="+45m")
            seen.append("interleaved")
        except sqlite3.OperationalError as exc:  # "database is locked"
            seen.append(f"blocked: {exc}")
        return row

    ops._get = racing_get
    return seen


@pytest.mark.parametrize("action", ["release", "renew"])
def test_holder_check_and_write_are_one_transaction(tmp_path, action):
    """A release/renew must not act on a claim that changed hands between
    its holder check and its write. Before the fix, A's release deleted
    C's fresh claim and journaled it as A's own release."""
    db = tmp_path / "race.db"
    a, other = AgentOps(db), AgentOps(db)
    other._conn.execute("PRAGMA busy_timeout = 100")
    try:
        a.claim("box", "sess-a", why="driving", until="+45m")
        seen = _hold_open_transaction_between_check_and_write(a, other)
        if action == "release":
            a.release("box", "sess-a")
            assert a.status("box") == []
        else:
            a.renew("box", "sess-a", until="+90m")
            [row] = a.status("box")
            assert row.owner == "sess-a"
        assert len(seen) == 1 and seen[0].startswith("blocked"), seen
        # the other writer never got in, so nobody else's claim was touched
        assert not any(e["owner"] == "sess-c" for e in a.journal("box"))
    finally:
        a.close()
        other.close()


def test_default_db_is_shared_across_working_directories(tmp_path, monkeypatch):
    """Each MCP server starts in its own session's repo. A cwd-relative
    default gave every repo a private DB, so status() said "free" for a
    resource another session held."""
    monkeypatch.delenv("AGENT_OPS_DB", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    repo1, repo2 = tmp_path / "repo1", tmp_path / "repo2"
    repo1.mkdir()
    repo2.mkdir()

    monkeypatch.chdir(repo1)
    first = AgentOps()
    first.claim("deploy", "sess-a", why="shipping", until="+20m")

    monkeypatch.chdir(repo2)
    second = AgentOps()
    try:
        [row] = second.status("deploy")
        assert row.owner == "sess-a"
        assert (tmp_path / "state" / "agent-ops" / "agent-ops.db").exists()
        assert not (repo1 / "agent-ops.db").exists()
    finally:
        first.close()
        second.close()


def test_agent_ops_db_env_overrides_default(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_OPS_DB", str(tmp_path / "custom" / "x.db"))
    ops = AgentOps()
    try:
        ops.claim("deploy", "sess-a", until="+5m")
        assert (tmp_path / "custom" / "x.db").exists()
    finally:
        ops.close()


def test_refusal_carries_deadline_and_reason(ops):
    """Before: the refusal said only "already claimed by
    sess-a.", so the agent needed a separate status() call to decide whether
    to wait or ask. It now carries what status() shows."""
    ops.claim("box", "sess-a", why="driving the console", until="+30m")
    with pytest.raises(AlreadyClaimed) as exc_info:
        ops.claim("box", "sess-b", why="x", until="+5m")
    msg = str(exc_info.value)
    assert "sess-a" in msg and "until" in msg and "m left" in msg and "driving the console" in msg, msg
    # the text matches status(), so the two can't drift apart
    [row] = ops.status("box")
    assert row.describe() in msg


def test_refusal_open_ended_and_expired(ops, tmp_path):
    ops.claim("open", "sess-a", why="reading logs")
    with pytest.raises(AlreadyClaimed, match=r"no deadline.*reading logs"):
        ops.claim("open", "sess-b", until="+5m")
    ops.claim("late", "sess-a", why="build", until="+1m")
    expire(tmp_path, "late")
    with pytest.raises(AlreadyClaimed, match=r"EXPIRED.*deadline was .*build.*ask before"):
        ops.claim("late", "sess-b", until="+5m")


def test_not_holder_refusal_carries_deadline_and_reason(ops):
    ops.claim("box", "sess-a", why="deploying v2", until="+20m")
    for call in (lambda: ops.renew("box", "sess-b", until="+30m"), lambda: ops.release("box", "sess-b")):
        with pytest.raises(NotHolder) as exc_info:
            call()
        msg = str(exc_info.value)
        assert "held by 'sess-a'" in msg and "deploying v2" in msg and "m left" in msg, msg


def _notes(ops, resource):
    return [e["note"] for e in ops.journal(resource)]


def test_refused_attempts_are_journaled(ops):
    """Before: a refused claim/renew/release left no
    trace, so the holder could not see who wanted the resource meanwhile."""
    ops.claim("box", "sess-a", why="deploying v2", until="+20m")
    with pytest.raises(AlreadyClaimed):
        ops.claim("box", "sess-b", why="need to reboot", until="+5m")
    with pytest.raises(NotHolder):
        ops.renew("box", "sess-b", until="+30m")
    with pytest.raises(NotHolder):
        ops.release("box", "sess-c")
    refused = [n for n in _notes(ops, "box") if n.startswith("REFUSED")]
    assert len(refused) == 3, refused
    assert refused[0].startswith("REFUSED claim by sess-b") and "need to reboot" in refused[0]
    assert "HELD by sess-a" in refused[0] and "deploying v2" in refused[0]
    assert refused[1].startswith("REFUSED renew by sess-b")
    assert refused[2].startswith("REFUSED release by sess-c")
    # who made the entry: the one who was refused
    entries = [e for e in ops.journal("box") if e["note"].startswith("REFUSED")]
    assert [e["owner"] for e in entries] == ["sess-b", "sess-b", "sess-c"]


def test_noise_is_not_journaled(ops):
    """Only 'someone else holds it' is worth recording: a release of a free
    resource or a malformed name is the caller's own mistake."""
    with pytest.raises(NotClaimed):
        ops.release("free-box", "sess-a")
    with pytest.raises(AgentOpsError):
        ops.claim("bad name!", "sess-a", until="+5m")
    assert _notes(ops, "free-box") == []


def test_a_failing_journal_never_swallows_the_refusal(ops, monkeypatch):
    import sqlite3
    ops.claim("box", "sess-a", why="x", until="+20m")

    def broken(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(ops, "log_event", broken)
    with pytest.raises(AlreadyClaimed):
        ops.claim("box", "sess-b", until="+5m")
    with pytest.raises(NotHolder):
        ops.release("box", "sess-b")
    monkeypatch.undo()
    [row] = ops.status("box")
    assert row.owner == "sess-a"


def test_holder_gone_is_shown_but_never_free(ops, monkeypatch):
    """A claim left by a session that has exited: before, it read HELD (or
    EXPIRED, 'ask the holder') with nobody left to ask. It still refuses a
    new claim; the text says the session is gone and force is the way."""
    import agent_ops.lib as lib
    monkeypatch.setattr(lib, "holder_state", lambda owner: "gone" if owner == "ghost/4242" else "alive")
    ops.claim("box", "ghost/4242", why="was deploying", until="+30m")
    [row] = ops.status("box")
    assert row.describe().startswith("HOLDER GONE"), row.describe()
    assert "was deploying" in row.describe() and "force" in row.describe()
    with pytest.raises(AlreadyClaimed, match="HOLDER GONE"):
        ops.claim("box", "sess-b", until="+5m")
    ops.release("box", "sess-b", force=True)   # the documented way out
    assert ops.status("box") == []


def test_a_deadline_in_the_past_is_refused_not_born_expired(ops):
    """A past ISO deadline once was accepted and the claim started EXPIRED."""
    for until in ("2020-01-01T00:00:00+00:00", "+0m"):
        with pytest.raises(AgentOpsError, match="not in the future"):
            ops.claim("past", "sess-a", why="x", until=until)
    assert ops.status("past") == [] or not ops.status("past")[0].owner


def test_an_absurd_deadline_is_a_refusal_not_a_crash(ops):
    """'+99999999999h' once raised OverflowError past the ValueError handling."""
    with pytest.raises(AgentOpsError, match="too far"):
        ops.claim("far", "sess-a", why="x", until="+99999999999h")


def test_notes_open_close_and_journal(tmp_path):
    from agent_ops.lib import AgentOps, AgentOpsError
    ops = AgentOps(tmp_path / "n.db")
    try:
        nid = ops.add_note("agent-ops-mcp", "session-d8/1", "peer notes: open items")
        ops.add_note("notes", "x/1", "other repo")
        assert [n["id"] for n in ops.open_notes("agent-ops-mcp")] == [nid]
        assert len(ops.open_notes()) == 2
        ops.close_note(nid, "session-6a/2")
        assert ops.open_notes("agent-ops-mcp") == []
        with pytest.raises(AgentOpsError, match="already marked done"):
            ops.close_note(nid, "y/1")
        with pytest.raises(AgentOpsError, match="no note #99"):
            ops.close_note(99, "y/1")
        notes = [j["note"] for j in ops.journal("note")]
        assert notes[0].startswith(f"#{nid} for agent-ops-mcp: peer notes") and notes[-1] == f"#{nid} for agent-ops-mcp: done"
    finally:
        ops.close()


def test_a_hold_and_a_consent_replace_each_other(tmp_path):
    from agent_ops.lib import AgentOps
    ops = AgentOps(tmp_path / "h.db")
    try:
        ops.consent(["a" * 40], "b/2", repo="r")
        ops.hold(["a" * 40], "sess-b", "b/2", repo="r", note="wait")
        assert ops.consents_for(["a" * 40]) == {} and ops.holds_for(["a" * 40])["a" * 40]["note"] == "wait"
        ops.consent(["a" * 40], "b/2", repo="r")
        assert ops.holds_for(["a" * 40]) == {} and "a" * 40 in ops.consents_for(["a" * 40])
        ops.hold(["a" * 40], "sess-b", "b/2")
        assert ops.release_hold(["a" * 40], "b/2") == 1 and ops.holds_for(["a" * 40]) == {}
    finally:
        ops.close()


def test_expired_claim_is_flagged_stale_after_an_hour(ops, tmp_path):
    """A claim was seen sitting 15.5 h past its deadline unnoticed. Expired is never free;
    STALE (> 1 h overdue) additionally says to ask the holder."""
    ops.claim("late", "sess-a", why="build", until="+1m")
    expire(tmp_path, "late")                       # ~59 min overdue: expired, not yet stale
    [row] = ops.status("late")
    assert row.expired and not row.stale and "STALE" not in row.describe()
    expire(tmp_path, "late")                       # ~1 h 59 m overdue
    [row] = ops.status("late")
    assert row.stale and "1 h 59 m overdue" in row.describe()
    assert row.describe().startswith("EXPIRED, held by sess-a")   # still never reads as free
    with pytest.raises(AlreadyClaimed, match=r"EXPIRED.*STALE.*ask the holder"):
        ops.claim("late", "sess-b", until="+5m")


def test_live_and_open_ended_claims_are_never_stale(ops):
    ops.claim("live", "sess-a", until="+30m")
    ops.claim("open", "sess-a")
    for r in ("live", "open"):
        [row] = ops.status(r)
        assert not row.stale and row.overdue_min is None


# ── a running session refused by its OWN expired claim (3 of the first 10 claim refusals seen) ──
def test_own_claim_reclaimed_in_place_expired_or_not(ops, monkeypatch):
    import agent_ops.lib as lib
    monkeypatch.setattr(lib, "holder_state", lambda owner: "alive")
    ops.claim("console-a", "session-b2/4242", why="first", until="+45m")
    ops._conn.execute("UPDATE locks SET until_epoch = until_epoch - 7200 WHERE resource = 'console-a'")
    assert ops.status("console-a")[0].expired
    row = ops.claim("console-a", "session-b2/4242", why="second", until="+30m")
    assert row.owner == "session-b2/4242" and row.why == "second" and not row.expired
    notes = [r["note"] for r in ops.journal("console-a")]
    assert any(n.startswith("re-claimed own claim (was EXPIRED") for n in notes), notes
    assert not any(n.startswith("REFUSED") for n in notes), notes
    row = ops.claim("console-a", "session-b2/4242", why="third", until="+10m")   # not expired: same path
    assert row.why == "third" and any("re-claimed own claim (was held" in r["note"] for r in ops.journal("console-a"))
    with pytest.raises(AlreadyClaimed):                                        # another owner: still refused
        ops.claim("console-a", "sess-b/9999", why="mine?", until="+45m")


def test_shared_or_handpicked_owner_is_still_refused_by_its_own_claim(ops, monkeypatch):
    """The Unix user, or an --owner name, may be a different session: no silent take-over."""
    import agent_ops.lib as lib
    monkeypatch.setattr(lib, "holder_state", lambda owner: "unknown")
    ops.claim("console-a", "claude", why="first", until="+45m")
    with pytest.raises(AlreadyClaimed):
        ops.claim("console-a", "claude", why="second", until="+45m")
