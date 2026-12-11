"""CLI: notes for the next session, session-start, `claim --reason`."""
import subprocess

import pytest

from agent_ops.cli import main


@pytest.fixture
def clean(tmp_path, monkeypatch):
    for k in ("AGENT_OPS_DB", "AGENT_OPS_OWNER", "CLAUDE_CODE_SESSION_ID", "AGENT_OPS_RESOURCES"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AGENT_OPS_DB", str(tmp_path / "ops.db"))
    monkeypatch.setenv("AGENT_OPS_OWNER", "session-d8/1")
    monkeypatch.setenv("AGENT_OPS_RESOURCES", str(tmp_path / "no-registry.toml"))
    repo = tmp_path / "agent-ops-mcp"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.chdir(repo)
    return repo


def test_session_start_is_quiet_when_nothing_is_open(clean, capsys):
    assert main(["session-start"]) == 0
    assert capsys.readouterr().out == ""


def test_a_note_shows_at_session_start_in_that_repo_until_done(clean, capsys):
    assert main(["note", "--for", "agent-ops-mcp", "follow-up:", "open", "items"]) == 0
    assert main(["note", "--for", "notes", "not", "for", "here"]) == 0
    capsys.readouterr()
    main(["session-start"])
    out = capsys.readouterr().out
    assert "note #1 for agent-ops-mcp from session-d8/1" in out and "follow-up: open items" in out
    assert "not for here" not in out
    main(["notes"])
    assert "#1" in capsys.readouterr().out
    assert main(["notes", "--done", "1"]) == 0
    capsys.readouterr()
    main(["session-start"])
    assert capsys.readouterr().out == ""
    main(["notes", "--all"])
    assert "not for here" in capsys.readouterr().out


def test_claim_accepts_reason_as_the_why(clean, capsys):
    """A session tried `claim infra-push --reason …`, the MCP tool's shape."""
    assert main(["claim", "push-x", "--reason", "deploy 2", "--until", "+10m"]) == 0
    capsys.readouterr()
    main(["status", "push-x"])
    assert "why=deploy 2" in capsys.readouterr().out


def test_check_verdict_prints_one_word_with_the_usual_exit_code(clean, capsys, monkeypatch, tmp_path):
    """`check --verdict` for /goal conditions and `&&`."""
    import sys
    reg = tmp_path / "checks.toml"
    reg.write_text(f'[checks.up]\ncommand = ["{sys.executable}", "-c", "print(1)"]\n'
                   f'[checks.down]\ncommand = ["{sys.executable}", "-c", "import sys; sys.exit(4)"]\n'
                   f'[checks.slow]\ncommand = ["{sys.executable}", "-c", "import time; time.sleep(5)"]\ntimeout = 0.2\n')
    monkeypatch.setenv("AGENT_OPS_CHECKS", str(reg))
    for name, word, code in (("up", "OK", 0), ("down", "FAIL", 2), ("slow", "UNKNOWN", 3)):
        assert main(["check", name, "--verdict"]) == code
        assert capsys.readouterr().out == word + "\n"


def test_session_start_shows_the_last_sweeps_orphans_for_this_repo(clean, capsys):
    """The orphan sweep journals, the next session in that repo sees it."""
    assert main(["log", "sweep-agent-ops-mcp", "ORPHANS: 2 dirty file(s) no running session made (1 an ended session's)"]) == 0
    assert main(["log", "sweep-notes", "ORPHANS: 9 dirty file(s) no running session made (0 an ended session's)"]) == 0
    assert main(["log", "orphan-sweep", "31 checkout(s) swept, 2 with orphans: agent-ops-mcp, notes"]) == 0
    capsys.readouterr()
    assert main(["session-start"]) == 0
    out = capsys.readouterr().out
    assert "orphan sweep" in out and "ORPHANS: 2 dirty" in out and "9 dirty" not in out, out


def test_a_sweep_finding_from_an_earlier_run_does_not_linger(clean, capsys):
    assert main(["log", "sweep-agent-ops-mcp", "ORPHANS: 2 dirty file(s) no running session made (1 an ended session's)"]) == 0
    assert main(["log", "orphan-sweep", "run 1: 1 with orphans: agent-ops-mcp"]) == 0
    assert main(["log", "orphan-sweep", "run 2: 0 with orphans"]) == 0   # cleaned up: no row for it in run 2
    capsys.readouterr()
    assert main(["session-start"]) == 0
    assert "ORPHANS" not in capsys.readouterr().out
