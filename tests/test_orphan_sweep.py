"""Orphan sweep."""
import json
import os
import subprocess
import time
from datetime import datetime, timezone
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "orphan_sweep.py"
needs_venv = pytest.mark.skipif(not (ROOT / ".venv/bin/agent-ops").exists(), reason="reads the journal with the project venv's CLI")


def sh(cwd, *args):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout


def checkout(root, name, *, dirty=False):
    bare, w = root.parent / f"{name}.git", root / name
    sh(root.parent, "git", "init", "-q", "--bare", "-b", "main", str(bare))
    sh(root.parent, "git", "clone", "-q", str(bare), str(w))
    for k, v in [("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false"), ("core.hooksPath", "/dev/null")]:
        sh(w, "git", "config", k, v)
    (w / "a").write_text("a")
    sh(w, "git", "add", "a")
    sh(w, "git", "commit", "-q", "-m", "a")
    sh(w, "git", "push", "-q", "-u", "origin", "main")
    if dirty:
        (w / "left-behind.txt").write_text("x")
    return w


def run(tmp_path, *extra):
    env = dict(os.environ, AGENT_OPS_DB=str(tmp_path / "ops.db"),
               AGENT_OPS_CLAUDE_PROJECTS=str(tmp_path / "projects"), AGENT_OPS_CLAUDE_SESSIONS=str(tmp_path / "sessions"))
    env.pop("CLAUDE_CODE_MESSAGING_SOCKET", None)
    p = subprocess.run([sys.executable, str(SCRIPT), str(tmp_path / "src"), "--ack", str(tmp_path / "ack"), *extra],
                       env=env, capture_output=True, text=True)
    return p.returncode, p.stdout, env


@needs_venv
def test_a_dirty_file_no_session_made_is_an_orphan_and_journaled(tmp_path):
    (tmp_path / "src").mkdir()
    checkout(tmp_path / "src", "left", dirty=True)
    checkout(tmp_path / "src", "tidy")
    code, out, env = run(tmp_path)
    assert code == 0, out
    assert "ORPHANS: 1 dirty file(s) no running session made" in out and "tidy" not in out, out
    assert "2 checkout(s) swept, 1 with orphans: left" in out, out
    j = subprocess.run([str(ROOT / ".venv/bin/agent-ops"), "journal", "sweep-left"], env=env,
                       capture_output=True, text=True).stdout
    assert "ORPHANS: 1 dirty" in j, j


def test_an_acknowledged_tree_is_not_reported_for_its_dirty_files(tmp_path):
    (tmp_path / "src").mkdir()
    checkout(tmp_path / "src", "scratch", dirty=True)
    (tmp_path / "ack").write_text("scratch   # dirty on purpose\n")
    code, out, _ = run(tmp_path, "--dry-run")
    assert "0 with orphans" in out and "ORPHANS" not in out, out


def transcript(tmp_path, sid, command):
    d = tmp_path / "projects" / "-proj"
    d.mkdir(parents=True, exist_ok=True)
    at = datetime.fromtimestamp(time.time(), timezone.utc).isoformat().replace("+00:00", "Z")
    with open(d / f"{sid}.jsonl", "a") as fh:
        fh.write(json.dumps({"sessionId": sid, "timestamp": at, "cwd": "/elsewhere", "type": "assistant",
                             "message": {"content": [{"type": "tool_use", "name": "Bash",
                                                      "input": {"command": command}}]}}) + "\n")


def running(tmp_path, sid, name):
    pid = os.getpid()
    start = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[-1].split()[19]
    d = tmp_path / "sessions"
    d.mkdir(exist_ok=True)
    (d / f"{pid}.json").write_text(json.dumps({"sessionId": sid, "name": name, "procStart": start}))


def test_a_file_a_running_sessions_shell_wrote_is_work_in_progress_not_an_orphan(tmp_path):
    """Seen: a running session's own heredoc output read as an orphan."""
    (tmp_path / "src").mkdir()
    w = checkout(tmp_path / "src", "busy", dirty=True)              # left-behind.txt: nobody's
    (w / "out.txt").write_text("y")
    running(tmp_path, "sess-live", "wsl-1b")
    transcript(tmp_path, "sess-live", f"cat > {w}/out.txt <<'EOF'\ny\nEOF")
    code, out, _ = run(tmp_path, "--dry-run")
    line = next(x for x in out.splitlines() if x.startswith("busy"))
    assert "ORPHANS: 1 dirty file(s)" in line and "1 dirty file(s) of a running session (1 written by its shell)" in line, out


def test_an_ended_sessions_shell_write_and_a_running_sessions_read_stay_orphans(tmp_path):
    (tmp_path / "src").mkdir()
    w = checkout(tmp_path / "src", "old")
    (w / "a.txt").write_text("1")
    (w / "b.txt").write_text("2")
    transcript(tmp_path, "sess-gone", f"echo 1 > {w}/a.txt")          # no session file: ended
    running(tmp_path, "sess-live", "wsl-1b")
    transcript(tmp_path, "sess-live", f"cat {w}/b.txt")               # a read, not a write
    code, out, _ = run(tmp_path, "--dry-run")
    assert "ORPHANS: 2 dirty file(s)" in out and "written by its shell" not in out, out


@needs_venv
def test_db_keeps_a_scratch_sweep_out_of_the_machine_journal_and_rows_carry_the_path(tmp_path):
    """Seen: scratch rows landed in the machine journal under a real-looking repo name."""
    (tmp_path / "src").mkdir()
    w = checkout(tmp_path / "src", "left", dirty=True)
    scratch = tmp_path / "scratch.db"
    code, out, env = run(tmp_path, "--db", str(scratch))
    ao = str(ROOT / ".venv/bin/agent-ops")
    j = subprocess.run([ao, "--db", str(scratch), "journal", "sweep-left"], env=env, capture_output=True, text=True).stdout
    assert f"[{w.resolve()}]" in j, j
    main = subprocess.run([ao, "journal", "sweep-left"], env=env, capture_output=True, text=True).stdout
    assert "ORPHANS" not in main, main
