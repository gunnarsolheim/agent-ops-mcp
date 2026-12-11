"""scripts/dirty_by_session.py and the commit-time warning in githooks/prepare-commit-msg."""
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "dirty_by_session.py"


def sh(cwd, *args, env=None):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True, env=env).stdout


@pytest.fixture
def repo(tmp_path):
    bare, w = tmp_path / "o.git", tmp_path / "work"
    sh(tmp_path, "git", "init", "-q", "--bare", "-b", "main", str(bare))
    sh(tmp_path, "git", "clone", "-q", str(bare), str(w))
    for k, v in [("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false")]:
        sh(w, "git", "config", k, v)
    (w / "shared.md").write_text("v1\n")
    sh(w, "git", "add", "shared.md")
    past = dict(os.environ, GIT_COMMITTER_DATE=f"{int(time.time()) - 60} +0000")
    sh(w, "git", "commit", "-q", "-m", "base", env=past)   # a minute old, so every edit below is after it
    return w


def iso(t=None):
    return datetime.fromtimestamp(t or time.time(), timezone.utc).isoformat().replace("+00:00", "Z")


def tool_call(tmp_path, sid, name, inp, *, at=None, cwd="/elsewhere"):
    d = tmp_path / "projects" / "-proj"
    d.mkdir(parents=True, exist_ok=True)
    with open(d / f"{sid}.jsonl", "a") as fh:
        fh.write(json.dumps({"sessionId": sid, "timestamp": iso(at), "cwd": cwd, "type": "assistant",
                             "message": {"content": [{"type": "tool_use", "name": name, "input": inp}]}}) + "\n")


def running(tmp_path, sid, name):
    pid = os.getpid()
    start = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[-1].split()[19]
    d = tmp_path / "sessions"
    d.mkdir(exist_ok=True)
    (d / f"{pid}.json").write_text(json.dumps({"sessionId": sid, "name": name, "procStart": start}))


def env_for(tmp_path, me="sess-me"):
    e = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "AGENT_OPS", "GIT_"))}
    e.update(AGENT_OPS_CLAUDE_PROJECTS=str(tmp_path / "projects"), AGENT_OPS_CLAUDE_SESSIONS=str(tmp_path / "sessions"),
             AGENT_OPS_LAG_WAIT="0")              # the late-transcript wait has its own tests below
    if me:
        e["CLAUDE_CODE_SESSION_ID"] = me
    return e


def run(repo, tmp_path, *args, me="sess-me"):
    p = subprocess.run([sys.executable, str(SCRIPT), str(repo), *args], env=env_for(tmp_path, me),
                       capture_output=True, text=True)
    return p.returncode, p.stdout


def test_clean_is_ok(repo, tmp_path):
    assert run(repo, tmp_path)[0] == 0


def test_my_own_edit_is_ok(repo, tmp_path):
    (repo / "shared.md").write_text("v2\n")
    tool_call(tmp_path, "sess-me", "Edit", {"file_path": str(repo / "shared.md")})
    code, out = run(repo, tmp_path)
    assert code == 0 and "yours" in out, out


def test_a_running_peers_edit_is_other(repo, tmp_path):
    """The original case: a session starts with modified files nobody can attribute."""
    running(tmp_path, "sess-peer", "peer-47")
    (repo / "shared.md").write_text("v2\n")
    tool_call(tmp_path, "sess-peer", "Write", {"file_path": str(repo / "shared.md"), "content": "v2\n"})
    code, out = run(repo, tmp_path)
    assert code == 1 and "OTHER: peer-47" in out, out


def test_an_ended_sessions_edit_is_ended_not_other(repo, tmp_path):
    (repo / "new.md").write_text("x\n")               # untracked: attributed from any time
    tool_call(tmp_path, "sess-gone", "Write", {"file_path": str(repo / "new.md"), "content": "x\n"})
    code, out = run(repo, tmp_path)
    assert code == 3 and "ENDED: ended session sess-gon" in out, out


def test_an_edit_before_the_last_commit_does_not_count(repo, tmp_path):
    running(tmp_path, "sess-peer", "p")
    tool_call(tmp_path, "sess-peer", "Edit", {"file_path": str(repo / "shared.md")}, at=time.time() - 3600)
    (repo / "shared.md").write_text("v2 by sed\n")
    code, out = run(repo, tmp_path)
    assert code == 3 and "UNKNOWN" in out and "OTHER" not in out, out


def test_a_shell_command_naming_the_file_is_a_hint_not_a_verdict(repo, tmp_path):
    running(tmp_path, "sess-peer", "peer-a1")
    (repo / "shared.md").write_text("v2\n")
    tool_call(tmp_path, "sess-peer", "Bash", {"command": f"sed -i s/v1/v2/ {repo}/shared.md"})
    code, out = run(repo, tmp_path)
    assert code == 3 and "shell: peer-a1 (wrote)" in out, out


def test_a_shell_command_that_only_reads_the_file_is_not_marked_wrote(repo, tmp_path):
    running(tmp_path, "sess-peer", "peer-a1")
    (repo / "shared.md").write_text("v2\n")
    tool_call(tmp_path, "sess-peer", "Bash", {"command": f"cat {repo}/shared.md"})
    code, out = run(repo, tmp_path)
    assert "shell: peer-a1" in out and "(wrote)" not in out, out


def test_staged_only_and_explicit_paths(repo, tmp_path):
    running(tmp_path, "sess-peer", "p")
    (repo / "shared.md").write_text("v2\n")
    (repo / "mine.md").write_text("m\n")
    tool_call(tmp_path, "sess-peer", "Edit", {"file_path": str(repo / "shared.md")})
    tool_call(tmp_path, "sess-me", "Write", {"file_path": str(repo / "mine.md"), "content": "m\n"})
    sh(repo, "git", "add", "mine.md")
    assert run(repo, tmp_path, "--staged")[0] == 0                 # only mine.md is staged
    assert run(repo, tmp_path, "--", "shared.md")[0] == 1


def test_running_only_skips_ended_sessions_transcripts(repo, tmp_path):
    (repo / "shared.md").write_text("v2\n")
    tool_call(tmp_path, "sess-gone", "Edit", {"file_path": str(repo / "shared.md")})
    code, out = run(repo, tmp_path, "--running-only")
    assert code == 3 and "ENDED" not in out and "UNKNOWN" in out, out


# --- the commit-time warning ---------------------------------------------------------------

needs_venv = pytest.mark.skipif(not (ROOT / ".venv/bin/python").exists(), reason="hooks run the project venv")


@needs_venv
def test_committing_a_file_a_running_peer_edited_warns_but_commits(repo, tmp_path):
    sh(repo, "git", "config", "core.hooksPath", str(ROOT / "githooks"))
    running(tmp_path, "sess-peer", "peer-47")
    (repo / "shared.md").write_text("v2\n")
    tool_call(tmp_path, "sess-peer", "Edit", {"file_path": str(repo / "shared.md")})
    e = dict(env_for(tmp_path), AGENT_OPS_HOME=str(ROOT), AGENT_OPS_DB=str(tmp_path / "ops.db"))
    p = subprocess.run(["git", "commit", "-q", "-m", "docs: mine", "--", "shared.md"], cwd=repo, env=e,
                       capture_output=True, text=True)
    assert p.returncode == 0, p.stderr                            # a warning, never a block
    assert "WARNING" in p.stderr and "peer-47" in p.stderr, p.stderr
    j = subprocess.run([str(ROOT / ".venv/bin/agent-ops"), "journal", "hook-work-commit"], env=e,
                       capture_output=True, text=True).stdout
    assert "WARN" in j and "shared.md" in j, j


@needs_venv
def test_no_warning_for_my_own_staged_edit(repo, tmp_path):
    sh(repo, "git", "config", "core.hooksPath", str(ROOT / "githooks"))
    (repo / "shared.md").write_text("v2\n")
    tool_call(tmp_path, "sess-me", "Edit", {"file_path": str(repo / "shared.md")})
    e = dict(env_for(tmp_path), AGENT_OPS_HOME=str(ROOT), AGENT_OPS_DB=str(tmp_path / "ops.db"))
    p = subprocess.run(["git", "commit", "-q", "-am", "docs: mine"], cwd=repo, env=e, capture_output=True, text=True)
    assert p.returncode == 0 and "WARNING" not in p.stderr, p.stderr


# --- subagents, mixed owners, --strict ------------------------------------------------------

def agent_call(tmp_path, parent, aid, name, inp, *, at=None, desc="fix checks"):
    """A tool call in a subagent's own transcript: <parent>/subagents/agent-<aid>.jsonl."""
    d = tmp_path / "projects" / "-proj" / parent / "subagents"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"agent-{aid}.meta.json").write_text(json.dumps({"description": desc, "requestShape": "background"}))
    with open(d / f"agent-{aid}.jsonl", "a") as fh:
        fh.write(json.dumps({"sessionId": parent, "isSidechain": True, "agentId": aid, "timestamp": iso(at),
                             "type": "assistant",
                             "message": {"content": [{"type": "tool_use", "name": name, "input": inp}]}}) + "\n")


def agent_done(tmp_path, parent, aid, at=None):
    """The completion notice Claude Code writes into the parent's transcript."""
    d = tmp_path / "projects" / "-proj"
    d.mkdir(parents=True, exist_ok=True)
    note = f"<task-notification>\n<task-id>{aid}</task-id>\n<status>completed</status>\n</task-notification>"
    with open(d / f"{parent}.jsonl", "a") as fh:
        fh.write(json.dumps({"sessionId": parent, "timestamp": iso(at), "type": "user",
                             "message": {"role": "user", "content": note}}) + "\n")


def test_running_only_reads_a_running_peers_subagent(repo, tmp_path):
    """The bug: --running-only matched transcripts by file name, and a subagent's is agent-<id>."""
    running(tmp_path, "sess-peer", "peer-3")
    (repo / "shared.md").write_text("v2\n")
    agent_call(tmp_path, "sess-peer", "a1", "Edit", {"file_path": str(repo / "shared.md")})
    code, out = run(repo, tmp_path, "--running-only")
    assert code == 1 and "OTHER: peer-3" in out, out


def test_my_running_background_agent_is_other(repo, tmp_path):
    """Seen: the session's own background agent had half-written the file."""
    running(tmp_path, "sess-me", "me")
    (repo / "shared.md").write_text("v2\n")
    agent_call(tmp_path, "sess-me", "a1", "Edit", {"file_path": str(repo / "shared.md")}, desc="add checks")
    code, out = run(repo, tmp_path, "--running-only")
    assert code == 1 and 'your background agent "add checks", still running' in out, out


def test_my_finished_agent_is_mine(repo, tmp_path):
    running(tmp_path, "sess-me", "me")
    (repo / "shared.md").write_text("v2\n")
    agent_call(tmp_path, "sess-me", "a1", "Edit", {"file_path": str(repo / "shared.md")}, at=time.time() - 5)
    agent_done(tmp_path, "sess-me", "a1")
    code, out = run(repo, tmp_path, "--running-only")
    assert code == 0 and 'yours (via your agent "fix checks")' in out, out


def test_an_agent_that_wrote_on_after_its_notice_is_running_again(repo, tmp_path):
    running(tmp_path, "sess-me", "me")
    (repo / "shared.md").write_text("v2\n")
    agent_done(tmp_path, "sess-me", "a1", at=time.time() - 10)
    agent_call(tmp_path, "sess-me", "a1", "Edit", {"file_path": str(repo / "shared.md")})   # resumed
    assert run(repo, tmp_path)[0] == 1


def test_an_idle_agent_is_not_running(repo, tmp_path):
    running(tmp_path, "sess-me", "me")
    (repo / "new.md").write_text("x\n")                    # untracked: an edit from any time counts
    agent_call(tmp_path, "sess-me", "a1", "Write", {"file_path": str(repo / "new.md"), "content": "x\n"},
               at=time.time() - 7200)
    code, out = run(repo, tmp_path)
    assert code == 0 and "yours" in out, out


def test_an_agent_of_an_ended_parent_is_not_running(repo, tmp_path):
    (repo / "shared.md").write_text("v2\n")
    agent_call(tmp_path, "sess-me", "a1", "Edit", {"file_path": str(repo / "shared.md")})
    assert run(repo, tmp_path)[0] == 0                     # caller not in the registry: its parent "ended"


def test_mixed_owners_name_both(repo, tmp_path):
    """Finding 1: both edited the file, but the message said only the peer's."""
    running(tmp_path, "sess-peer", "collection-e7")
    (repo / "shared.md").write_text("v2\n")
    tool_call(tmp_path, "sess-peer", "Edit", {"file_path": str(repo / "shared.md")}, at=time.time() - 5)
    tool_call(tmp_path, "sess-me", "Edit", {"file_path": str(repo / "shared.md")})
    code, out = run(repo, tmp_path, "--running-only")
    assert code == 1 and "OTHER: edited by you and collection-e7" in out, out


def test_strict_unknown_is_suspect(repo, tmp_path):
    (repo / "shared.md").write_text("v2 by a script\n")
    assert run(repo, tmp_path)[0] == 3
    code, out = run(repo, tmp_path, "--strict")
    assert code == 1 and "SUSPECT: no Edit/Write" in out, out


def test_strict_flags_lines_my_edits_did_not_write(repo, tmp_path):
    """Seen: a four-literal fix also carried a peer's shell cleanup."""
    (repo / "shared.md").write_text("v1\nkeep\nold junk\n")
    sh(repo, "git", "commit", "-q", "-am", "more", env=dict(os.environ, GIT_COMMITTER_DATE=f"{int(time.time()) - 30} +0000"))
    (repo / "shared.md").write_text("v2\nkeep\n")          # my v1→v2, plus someone's sed deleting "old junk"
    tool_call(tmp_path, "sess-me", "Edit", {"file_path": str(repo / "shared.md"), "old_string": "v1", "new_string": "v2"})
    sh(repo, "git", "add", "shared.md")
    assert run(repo, tmp_path, "--staged")[0] == 0         # default mode: the file is yours
    code, out = run(repo, tmp_path, "--staged", "--strict")
    assert code == 1 and "0 added and 1 removed line(s)" in out and "old junk" in out, out


def test_strict_passes_my_own_edits(repo, tmp_path):
    (repo / "shared.md").write_text("v2\nnew line\n")
    tool_call(tmp_path, "sess-me", "MultiEdit", {"file_path": str(repo / "shared.md"),
              "edits": [{"old_string": "v1\n", "new_string": "v2\nnew line\n"}]})
    sh(repo, "git", "add", "shared.md")
    code, out = run(repo, tmp_path, "--staged", "--strict")
    assert code == 0 and "yours" in out, out


def test_strict_write_accounts_for_every_removed_line(repo, tmp_path):
    (repo / "shared.md").write_text("all new\n")
    tool_call(tmp_path, "sess-me", "Write", {"file_path": str(repo / "shared.md"), "content": "all new\n"})
    code, out = run(repo, tmp_path, "--strict")
    assert code == 0, out


def test_staged_rename_lists_its_deleted_source(repo, tmp_path):
    """Seen: a peer staged half a rename between the diff and the commit."""
    sh(repo, "git", "mv", "shared.md", "moved.md")
    code, out = run(repo, tmp_path, "--staged")
    assert "shared.md" in out and "moved.md" in out, out


@needs_venv
def test_strict_config_makes_the_commit_hook_warn(repo, tmp_path):
    sh(repo, "git", "config", "core.hooksPath", str(ROOT / "githooks"))
    sh(repo, "git", "config", "agentops.strict", "true")
    (repo / "shared.md").write_text("v2 by a script\n")
    e = dict(env_for(tmp_path), AGENT_OPS_HOME=str(ROOT), AGENT_OPS_DB=str(tmp_path / "ops.db"))
    p = subprocess.run(["git", "commit", "-q", "-m", "x", "--", "shared.md"], cwd=repo, env=e,
                       capture_output=True, text=True)
    assert p.returncode == 0 and "SUSPECT" in p.stderr, p.stderr
    j = subprocess.run([str(ROOT / ".venv/bin/agent-ops"), "journal", "hook-work-commit"], env=e,
                       capture_output=True, text=True).stdout
    assert "SUSPECT" in j, j


@needs_venv
def test_a_linked_worktree_journals_under_the_repo_name(repo, tmp_path):
    """Review finding 3: the journal name came from the worktree folder (hook-wt-commit)."""
    sh(repo, "git", "config", "core.hooksPath", str(ROOT / "githooks"))
    wt = tmp_path / "wt"
    sh(repo, "git", "worktree", "add", "-q", str(wt))
    running(tmp_path, "sess-peer", "p")
    (wt / "shared.md").write_text("v2\n")
    tool_call(tmp_path, "sess-peer", "Edit", {"file_path": str(wt / "shared.md")})
    e = dict(env_for(tmp_path), AGENT_OPS_HOME=str(ROOT), AGENT_OPS_DB=str(tmp_path / "ops.db"))
    p = subprocess.run(["git", "commit", "-q", "-am", "x"], cwd=wt, env=e, capture_output=True, text=True, check=True)
    assert "WARNING" in p.stderr, p.stderr
    journal = lambda n: subprocess.run([str(ROOT / ".venv/bin/agent-ops"), "journal", n], env=e,  # noqa: E731
                                       capture_output=True, text=True).stdout
    assert "WARN" in journal("hook-work-commit") and "WARN" not in journal("hook-wt-commit")


# --- NOTE for your own script-made files, crash ≠ refusal ------------------------------------

def bash(tmp_path, sid, cmd, cwd):
    tool_call(tmp_path, sid, "Bash", {"command": cmd}, cwd=str(cwd))


def test_strict_note_for_a_file_my_heredoc_script_wrote(repo, tmp_path):
    """In one repo 4 of 6 commits were `python3 - <<EOF` rewrites; SUSPECT on each gets ignored."""
    (repo / "gen.md").write_text("generated\n")
    bash(tmp_path, "sess-me", "python3 - <<'EOF'\nfrom pathlib import Path\np = Path(\"gen.md\")\n"
         "p.write_text('generated\\n')\nEOF", repo)
    code, out = run(repo, tmp_path, "--strict")
    assert code == 0 and "NOTE: script-made by you" in out, out


def test_strict_reading_a_file_is_not_writing_it(repo, tmp_path):
    """`cat`/`grep`/`git diff` name a file too; that must not downgrade a peer's change to a NOTE."""
    (repo / "shared.md").write_text("v2 by someone's sed\n")
    bash(tmp_path, "sess-me", "cat shared.md && git diff shared.md 2>&1", repo)
    code, out = run(repo, tmp_path, "--strict")
    assert code == 1 and "SUSPECT" in out, out


def test_strict_note_is_suspect_again_when_a_running_peers_shell_named_it(repo, tmp_path):
    running(tmp_path, "sess-peer", "collection-e7")
    (repo / "gen.md").write_text("mine and theirs\n")
    bash(tmp_path, "sess-me", "echo mine > gen.md", repo)
    bash(tmp_path, "sess-peer", "echo theirs >> gen.md", repo)
    code, out = run(repo, tmp_path, "--strict")
    assert code == 1 and "SUSPECT" in out and "NOTE" not in out.split("\n", 1)[1].split("SUSPECT (strict)")[0], out


def test_strict_extra_lines_from_my_own_sed_are_a_note(repo, tmp_path):
    (repo / "shared.md").write_text("v2\nappended by sed\n")
    tool_call(tmp_path, "sess-me", "Edit", {"file_path": str(repo / "shared.md"), "old_string": "v1", "new_string": "v2"})
    bash(tmp_path, "sess-me", "sed -i '$a appended by sed' shared.md", repo)
    code, out = run(repo, tmp_path, "--strict")
    assert code == 0 and "yours; NOTE: 1 added" in out, out


def test_shell_write_detection():
    import importlib.util
    spec = importlib.util.spec_from_file_location("dbs", SCRIPT)
    m = importlib.util.module_from_spec(spec)
    sys.modules["dbs"] = m                             # dataclasses look the module up
    spec.loader.exec_module(m)
    w = m.shell_writes
    assert w("cat > a.md <<'EOF'\nx\nEOF", "a.md") and w("echo x >> a.md", "a.md")
    assert w("sed -i 's/a/b/' a.md", "a.md") and w("sed -E -i s/a/b/ a.md", "a.md") and w("git mv a.md b.md", "a.md")
    assert w("python3 - <<EOF\nopen('a.md', 'w').write('x')\nEOF", "a.md")
    assert not w("cat a.md", "a.md") and not w("grep -n x a.md 2>/dev/null", "a.md") and not w("git diff a.md", "a.md")
    assert not w("sed -n 1,5p a.md", "a.md")


def test_a_crash_ends_without_a_fail_verdict_line(repo, tmp_path, monkeypatch):
    """The hooks refuse only on exit 1 WITH `agent-ops-verdict: FAIL`; a crash prints UNKNOWN."""
    running(tmp_path, "sess-peer", "p")
    (repo / "shared.md").write_text("v2\n")
    tool_call(tmp_path, "sess-peer", "Edit", {"file_path": str(repo / "shared.md")})
    code, out = run(repo, tmp_path)
    assert code == 1 and out.rstrip().endswith("agent-ops-verdict: FAIL"), out
    (tmp_path / "projects" / "-proj" / "sess-peer.jsonl").write_text('{"sessionId": "x", "timestamp": 5}\n')
    code, out = run(repo, tmp_path)                        # a malformed line must never crash to FAIL
    assert "agent-ops-verdict: FAIL" not in out, out


@needs_venv
def test_the_commit_hook_shows_and_journals_a_note(repo, tmp_path):
    sh(repo, "git", "config", "core.hooksPath", str(ROOT / "githooks"))
    sh(repo, "git", "config", "agentops.strict", "true")
    (repo / "gen.md").write_text("generated\n")
    bash(tmp_path, "sess-me", "python3 gen.py > gen.md", repo)
    e = dict(env_for(tmp_path), AGENT_OPS_HOME=str(ROOT), AGENT_OPS_DB=str(tmp_path / "ops.db"))
    sh(repo, "git", "add", "gen.md")
    p = subprocess.run(["git", "commit", "-q", "-m", "gen"], cwd=repo, env=e, capture_output=True, text=True)
    assert p.returncode == 0 and "note — staged files your own shell command wrote" in p.stderr, p.stderr
    assert "WARNING" not in p.stderr, p.stderr
    j = subprocess.run([sys.executable if False else str(ROOT / ".venv/bin/agent-ops"), "journal", "hook-work-commit"],
                       env=e, capture_output=True, text=True).stdout
    assert "NOTE: " in j and "gen.md" in j, j


def test_strict_note_after_a_relative_cd_into_the_repo(repo, tmp_path):
    """A session started elsewhere, `cd`s in, then uses relative names."""
    (repo / "gen.md").write_text("generated\n")
    bash(tmp_path, "sess-me", f"cd {repo.name} && sed -i 's/x/y/' gen.md", repo.parent)
    code, out = run(repo, tmp_path, "--strict")
    assert code == 0 and "NOTE: script-made by you" in out, out


def test_strict_note_after_a_cd_into_a_subdir(repo, tmp_path):
    (repo / "sub").mkdir()
    (repo / "sub" / "gen.md").write_text("generated\n")
    bash(tmp_path, "sess-me", f"cd {repo}/sub && echo generated > gen.md", "/elsewhere")
    code, out = run(repo, tmp_path, "--strict")
    assert code == 0 and "NOTE: script-made by you" in out, out


def test_a_cd_through_a_variable_is_not_resolved(repo, tmp_path):
    """`cd $S/work`: the transcript has no value for $S, so this stays SUSPECT (README says so)."""
    (repo / "gen.md").write_text("generated\n")
    bash(tmp_path, "sess-me", "cd $S/work && echo generated > gen.md", "/elsewhere")
    code, out = run(repo, tmp_path, "--strict")
    assert code == 1 and "SUSPECT" in out, out


def test_cd_dirs_resolves_in_sequence():
    import importlib.util
    spec = importlib.util.spec_from_file_location("dbs2", SCRIPT)
    m = importlib.util.module_from_spec(spec)
    sys.modules["dbs2"] = m
    spec.loader.exec_module(m)
    assert m.cd_dirs("cd a && cd ../b; ls", "/r") == ["/r/a", "/r/b"]
    assert m.cd_dirs("cd $X && cd b", "/r") == []
    assert m.cd_dirs("cd ~/src/x", "") == [str(Path.home() / "src/x")]
    assert m.cd_dirs("echo abcd x", "/r") == []


def test_strict_note_for_a_write_in_the_same_call_as_the_commit(repo, tmp_path):
    """Claude Code logs a Bash call only after it returns, so a script and the
    commit in one call were SUSPECT. The hook reads the running call from its `bash -c … eval '…'`
    wrapper (a child of $CLAUDE_PID) instead."""
    call = f"echo \"it's generated\" > gen.md && {sys.executable} {SCRIPT} {repo} --strict"
    quoted = "'" + call.replace("'", "'\"'\"'") + "'"
    e = dict(env_for(tmp_path), CLAUDE_PID=str(os.getpid()))
    p = subprocess.run(["bash", "-c", f"true && eval {quoted} && pwd -P >/dev/null"], cwd=repo, env=e,
                       capture_output=True, text=True)
    assert p.returncode == 0 and "NOTE: script-made by you" in p.stdout, p.stdout + p.stderr
    p = subprocess.run(["bash", "-c", f"true && eval {quoted} && true"], cwd=repo, capture_output=True, text=True,
                       env=dict(e, CLAUDE_PID="1"))                    # not Claude's wrapper: no in-flight call
    assert p.returncode == 1 and "SUSPECT" in p.stdout, p.stdout


def test_a_late_transcript_line_for_my_edit_is_waited_for(repo, tmp_path):
    """An Edit 1 s before the commit read SUSPECT, because Claude Code
    writes the call to the transcript ~4 s late. The edit lands in the transcript 1.5 s after the check starts."""
    import threading
    (repo / "shared.md").write_text("v1\nmy line\n")
    sh(repo, "git", "add", "shared.md")
    t = threading.Timer(1.5, tool_call, (tmp_path, "sess-me", "Edit",
                                         {"file_path": str(repo / "shared.md"), "old_string": "v1", "new_string": "v1\nmy line"}))
    t.start()
    try:
        r = subprocess.run([sys.executable, str(SCRIPT), str(repo), "--staged", "--strict"], capture_output=True, text=True,
                           env=dict(env_for(tmp_path), AGENT_OPS_LAG_WAIT="6"))
    finally:
        t.join()
    assert r.returncode == 0, r.stdout
    assert "shared.md" in r.stdout and "yours" in r.stdout and "SUSPECT" not in r.stdout


def test_no_wait_for_an_old_change_or_a_file_my_shell_wrote(repo, tmp_path):
    (repo / "shared.md").write_text("v1\nold change\n")
    old = time.time() - 120
    os.utime(repo / "shared.md", (old, old))
    sh(repo, "git", "add", "shared.md")
    t0 = time.monotonic()
    r = subprocess.run([sys.executable, str(SCRIPT), str(repo), "--staged", "--strict"], capture_output=True, text=True,
                       env=dict(env_for(tmp_path), AGENT_OPS_LAG_WAIT="6"))
    assert time.monotonic() - t0 < 3, "an edit-less file changed 2 min ago must not wait"
    assert "SUSPECT" in r.stdout
    (repo / "shared.md").write_text("v1\nscript line\n")
    sh(repo, "git", "add", "shared.md")
    tool_call(tmp_path, "sess-me", "Bash", {"command": f"python3 - <<EOF\nopen('{repo}/shared.md','w').write('x')\nEOF"},
              cwd=str(repo))
    t0 = time.monotonic()
    r = subprocess.run([sys.executable, str(SCRIPT), str(repo), "--staged", "--strict"], capture_output=True, text=True,
                       env=dict(env_for(tmp_path), AGENT_OPS_LAG_WAIT="6"))
    assert time.monotonic() - t0 < 3, "a file my own shell wrote must not wait for an Edit that never comes"
    assert "NOTE" in r.stdout


def test_strict_passes_an_edit_of_part_of_a_line(repo, tmp_path):
    """One Edit appending a sentence to a long line read SUSPECT."""
    (repo / "shared.md").write_text("v1 step 7: run the check. Then log the result.\n")
    sh(repo, "git", "commit", "-q", "-am", "long", env=dict(os.environ, GIT_COMMITTER_DATE=f"{int(time.time()) - 30} +0000"))
    (repo / "shared.md").write_text("v1 step 7: run the check. Then log the result and the date.\n")
    tool_call(tmp_path, "sess-me", "Edit", {"file_path": str(repo / "shared.md"),
              "old_string": "log the result.", "new_string": "log the result and the date."})
    sh(repo, "git", "add", "shared.md")
    code, out = run(repo, tmp_path, "--staged", "--strict")
    assert code == 0 and "yours" in out and "SUSPECT" not in out, out


def test_strict_passes_a_line_two_stacked_edits_built(repo, tmp_path):
    """Edit 1 replaced a line's start, Edit 2 a phrase inside that new text."""
    (repo / "shared.md").write_text("old start of the line, rest unchanged here\n")
    sh(repo, "git", "commit", "-q", "-am", "base2", env=dict(os.environ, GIT_COMMITTER_DATE=f"{int(time.time()) - 30} +0000"))
    (repo / "shared.md").write_text("brand new beginning text, rest unchanged here\n")
    f = str(repo / "shared.md")
    tool_call(tmp_path, "sess-me", "Edit", {"file_path": f, "old_string": "old start of the line,",
                                             "new_string": "brand new opening words,"})
    tool_call(tmp_path, "sess-me", "Edit", {"file_path": f, "old_string": "new opening words,",
                                             "new_string": "new beginning text,"})
    sh(repo, "git", "add", "shared.md")
    code, out = run(repo, tmp_path, "--staged", "--strict")
    assert code == 0 and "SUSPECT" not in out, out


def test_strict_still_flags_a_foreign_line_beside_a_fragment_edit(repo, tmp_path):
    """A fragment explains only lines that contain it; a short fragment explains nothing."""
    (repo / "shared.md").write_text("v1 alpha line that I edit\nuntouched line\n")
    sh(repo, "git", "commit", "-q", "-am", "base3", env=dict(os.environ, GIT_COMMITTER_DATE=f"{int(time.time()) - 30} +0000"))
    (repo / "shared.md").write_text("v1 alpha line that I edited today\nsomeone else's } change\n")
    tool_call(tmp_path, "sess-me", "Edit", {"file_path": str(repo / "shared.md"),
              "old_string": "line that I edit\nuntouched line", "new_string": "line that I edited today\n}"})
    sh(repo, "git", "add", "shared.md")
    code, out = run(repo, tmp_path, "--staged", "--strict")
    assert code == 1 and "1 added and 0 removed" in out and "someone else" in out, out
