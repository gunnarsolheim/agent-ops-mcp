import json

import pytest

from agent_ops.identity import resolve_owner


@pytest.fixture
def env(monkeypatch, tmp_path):
    for var in ("AGENT_OPS_OWNER", "CLAUDE_SESSION_NAME", "CLAUDE_CODE_MESSAGING_SOCKET"):
        monkeypatch.delenv(var, raising=False)
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    monkeypatch.setenv("AGENT_OPS_CLAUDE_SESSIONS", str(sessions))
    monkeypatch.setenv("USER", "alice")
    return monkeypatch, sessions


SOCK = "/run/user/1000/cc-socks/4242.sock"


def _session_file(sessions, pid=4242, **fields):
    data = {"pid": pid, "messagingSocketPath": SOCK, "name": "notes-b2", **fields}
    (sessions / f"{pid}.json").write_text(json.dumps(data))


def test_session_name_from_the_claude_registry(env):
    """Before (DOGFOOD.md snag 4): the identity was the bare socket number,
    "4242", so a refusal said "held by 4242" and nobody knew who to ask.
    The name makes it readable; the pid keeps it unique, because two
    sessions can share a name (ListAgents disambiguates them with [ref])."""
    mp, sessions = env
    mp.setenv("CLAUDE_CODE_MESSAGING_SOCKET", SOCK)
    _session_file(sessions)
    assert resolve_owner() == ("notes-b2/4242", "CLAUDE_SESSION_REGISTRY")


@pytest.mark.parametrize("write", [
    lambda s: None,                                                    # no session file
    lambda s: (s / "4242.json").write_text("{not json"),               # malformed
    lambda s: _session_file(s, name=""),                               # no name
    lambda s: _session_file(s, messagingSocketPath="/tmp/cc-socks/4242.sock"),  # pid reused by another socket
])
def test_falls_back_to_the_socket_number(env, write):
    mp, sessions = env
    mp.setenv("CLAUDE_CODE_MESSAGING_SOCKET", SOCK)
    write(sessions)
    assert resolve_owner() == ("4242", "CLAUDE_CODE_MESSAGING_SOCKET")


def test_explicit_identity_still_wins(env):
    mp, sessions = env
    mp.setenv("CLAUDE_CODE_MESSAGING_SOCKET", SOCK)
    _session_file(sessions)
    mp.setenv("AGENT_OPS_OWNER", "deploy-bot")
    assert resolve_owner() == ("deploy-bot", "AGENT_OPS_OWNER")


def test_no_session_at_all_is_the_unix_user(env):
    assert resolve_owner() == ("alice", "USER")


# ── holder liveness (HOLDER GONE) ────────────────────────────────────────

from agent_ops.identity import holder_state  # noqa: E402


@pytest.fixture
def proc(monkeypatch, tmp_path, env):
    """A fake /proc: holder_state reads <proc>/<pid>/stat field 22."""
    root = tmp_path / "proc"
    root.mkdir()
    monkeypatch.setenv("AGENT_OPS_PROC", str(root))
    return root


def _running(proc, pid, start):
    (proc / str(pid)).mkdir()
    # comm with a space and a paren, to prove parsing after the LAST ')'
    fields = ["S"] + ["0"] * 18 + [str(start)] + ["0"] * 5
    (proc / str(pid) / "stat").write_text(f"{pid} (claude (x) y) " + " ".join(fields))


def _registered(env, pid, start, name="notes-b2"):
    _, sessions = env
    (sessions / f"{pid}.json").write_text(json.dumps(
        {"pid": pid, "name": name, "procStart": str(start),
         "messagingSocketPath": f"/run/user/1000/cc-socks/{pid}.sock"}))


def test_alive_when_pid_and_start_time_match(env, proc):
    _registered(env, 4242, 777)
    _running(proc, 4242, 777)
    assert holder_state("notes-b2/4242") == "alive"


def test_gone_when_the_process_has_exited(env, proc):
    _registered(env, 4242, 777)
    assert holder_state("notes-b2/4242") == "gone"
    assert holder_state("4242") == "gone"  # the bare-pid identity from the socket fallback


def test_gone_when_the_pid_was_reused(env, proc):
    _registered(env, 4242, 777)
    _running(proc, 4242, 999)  # same pid, different process
    assert holder_state("notes-b2/4242") == "gone"


def test_gone_when_no_session_file_and_no_process(env, proc):
    assert holder_state("notes-b2/4242") == "gone"


def test_unknown_is_never_gone(env, proc):
    """No positive evidence → 'unknown', which shows as a normal HELD."""
    _running(proc, 4242, 777)                       # running, but no session file to compare
    assert holder_state("notes-b2/4242") == "unknown"
    for owner in ("sess-a", "alice", "deploy-bot", "a/b", ""):  # not a session identity
        assert holder_state(owner) == "unknown", owner


def test_a_number_that_cannot_be_a_pid_is_unknown_not_gone(proc):
    """Review 2026-09-30: '4242424' and 'claude/99999999' read GONE, though no
    such pid can exist (pid_max): its absence from /proc is no evidence."""
    for owner in ("4242424", "claude/99999999", "0"):
        assert holder_state(owner) == "unknown", owner
