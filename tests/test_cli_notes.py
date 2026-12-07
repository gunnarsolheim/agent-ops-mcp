"""CLI: notes for the next session, session-start, `claim --reason` (2026-10-12)."""
import subprocess

import pytest

from agent_ops.cli import main


@pytest.fixture
def clean(tmp_path, monkeypatch):
    for k in ("AGENT_OPS_DB", "AGENT_OPS_OWNER", "CLAUDE_CODE_SESSION_ID", "AGENT_OPS_RESOURCES"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AGENT_OPS_DB", str(tmp_path / "ops.db"))
    monkeypatch.setenv("AGENT_OPS_OWNER", "notes-d8/1")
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
    assert main(["note", "--for", "agent-ops-mcp", "WSL", "review:", "open", "items"]) == 0
    assert main(["note", "--for", "notes", "not", "for", "here"]) == 0
    capsys.readouterr()
    main(["session-start"])
    out = capsys.readouterr().out
    assert "note #1 for agent-ops-mcp from notes-d8/1" in out and "WSL review: open items" in out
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
    """infra-6a 2026-10-12: tried `claim infra-push --reason …` from the MCP tool's shape."""
    assert main(["claim", "push-x", "--reason", "deploy 2", "--until", "+10m"]) == 0
    capsys.readouterr()
    main(["status", "push-x"])
    assert "why=deploy 2" in capsys.readouterr().out
