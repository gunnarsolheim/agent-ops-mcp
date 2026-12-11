"""scripts/unpushed_by_session.py: whose commits would a push ship?"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "unpushed_by_session.py"


def sh(cwd, *args):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path):
    bare, work = tmp_path / "origin.git", tmp_path / "work"
    sh(tmp_path, "git", "init", "-q", "--bare", "-b", "main", str(bare))
    sh(tmp_path, "git", "clone", "-q", str(bare), str(work))
    for k, v in [("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false")]:
        sh(work, "git", "config", k, v)
    (work / "a").write_text("a")
    sh(work, "git", "add", "a")
    sh(work, "git", "commit", "-q", "-m", "base commit already pushed")
    sh(work, "git", "push", "-q", "origin", "main")
    return work


def commit(work, subject):
    f = work / subject.split()[0]
    f.write_text(subject)
    sh(work, "git", "add", f.name)
    sh(work, "git", "commit", "-q", "-m", subject)
    return sh(work, "git", "rev-parse", "HEAD").strip()


def transcript(projects, sid, *, command=None, result=None):
    """One session's transcript: a quiet `git commit` call, and/or git's own output."""
    d = projects / "-proj"
    d.mkdir(parents=True, exist_ok=True)
    lines = []
    if command:
        lines.append({"sessionId": sid, "type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": command}}]}})
    if result:
        lines.append({"sessionId": sid, "type": "user", "message": {"content": [
            {"type": "tool_result", "content": result}]}})
    with open(d / f"{sid}.jsonl", "a") as fh:
        for obj in lines:
            fh.write(json.dumps(obj, ensure_ascii=False) + "\n")


def run(work, tmp_path, me="sess-mine"):
    env = dict(os.environ, AGENT_OPS_CLAUDE_PROJECTS=str(tmp_path / "projects"),
               AGENT_OPS_CLAUDE_SESSIONS=str(tmp_path / "sessions"))
    env.pop("CLAUDE_CODE_MESSAGING_SOCKET", None)
    env.pop("CLAUDE_CODE_SESSION_ID", None)
    if me:
        env["CLAUDE_CODE_SESSION_ID"] = me
    p = subprocess.run([sys.executable, str(SCRIPT), str(work)], env=env, capture_output=True, text=True)
    return p.returncode, p.stdout


def test_nothing_to_push_is_ok(repo, tmp_path):
    code, out = run(repo, tmp_path)
    assert code == 0 and "nothing to push" in out


def test_only_my_quiet_commits_is_ok(repo, tmp_path):
    """-q prints no hash: the subject in my own `git commit` call attributes it."""
    commit(repo, "docs: my change — with a dash")
    transcript(tmp_path / "projects", "sess-mine",
               command="git commit -q -m 'docs: my change — with a dash' -- docs")
    code, out = run(repo, tmp_path)
    assert code == 0, out
    assert "1 yours" in out


def test_another_sessions_commit_fails(repo, tmp_path):
    """The original case: my push would have shipped someone else's work."""
    theirs = commit(repo, "app: their flapping review")
    commit(repo, "alerting: my own fix here")
    transcript(tmp_path / "projects", "sess-other", result=f"[main {theirs[:7]}] app: their flapping review\n 1 file changed")
    transcript(tmp_path / "projects", "sess-mine", command="git commit -q -m 'alerting: my own fix here'")
    live(tmp_path, "sess-other", "peer-81")
    code, out = run(repo, tmp_path)
    assert code == 1, out
    assert "OTHER: peer-81" in out and "1 yours" in out


def test_an_ended_sessions_commit_is_unknown_not_a_veto(repo, tmp_path):
    """Nobody is left to ask: refusing would block every later push."""
    theirs = commit(repo, "bot: their orphaned commit")
    transcript(tmp_path / "projects", "sess-gone", result=f"[main {theirs[:7]}] bot: their orphaned commit")
    code, out = run(repo, tmp_path)
    assert code == 3, out
    assert "ENDED: ended session sess-gon" in out and "finished work" in out


def test_an_ended_sessions_commit_marked_not_to_push_is_refused(repo, tmp_path):
    """Seen: a commit whose own message said "Not pushed: a push to main deploys" reached prod."""
    f = repo / "email"
    f.write_text("x")
    sh(repo, "git", "add", f.name)
    sh(repo, "git", "commit", "-q", "-m", "fix(email): one header\n\nNot pushed: a push to main deploys.")
    theirs = sh(repo, "git", "rev-parse", "HEAD").strip()
    transcript(tmp_path / "projects", "sess-gone", result=f"[main {theirs[:7]}] fix(email): one header")
    code, out = run(repo, tmp_path)
    assert code == 1, out
    assert "ENDED, MARKED NOT TO PUSH" in out and "1 marked not to push" in out and "Ask your user" in out, out
    # It is an ended session's commit, and there is no session to ask
    assert "0 other running sessions', 1 ended sessions'" in out and "Ask (SendMessage" not in out, out
    assert "Ask (SendMessage to)" not in out, out                # nobody left to message


def test_prose_saying_not_pushed_is_not_a_mark(repo, tmp_path):
    theirs = commit(repo, "docs: explain why commits that were not pushed by anyone stay local")
    transcript(tmp_path / "projects", "sess-gone", result=f"[main {theirs[:7]}] docs: explain")
    code, out = run(repo, tmp_path)
    assert code == 3 and "MARKED" not in out, out


def proc_start(pid):
    return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[-1].split()[19]


def live(tmp_path, sid, name, pid=None, **extra):
    """A registry file for a process that really runs (this test process), so
    live_sessions() counts it: a file whose pid is dead is an ended session."""
    pid = pid or os.getpid()
    (tmp_path / "sessions").mkdir(exist_ok=True)
    (tmp_path / "sessions" / f"{pid}.json").write_text(json.dumps(
        {"sessionId": sid, "name": name, "procStart": proc_start(pid), **extra}))


def test_a_live_other_session_is_named(repo, tmp_path):
    commit(repo, "zigbee: their plug change")
    transcript(tmp_path / "projects", "sess-other", command='git commit -m "zigbee: their plug change"')
    live(tmp_path, "sess-other", "peer-81")
    code, out = run(repo, tmp_path)
    assert code == 1 and "OTHER: peer-81" in out, out


def test_a_commit_nobody_made_is_unknown_not_mine(repo, tmp_path):
    commit(repo, "made by hand outside any session")
    code, out = run(repo, tmp_path)
    assert code == 3 and "UNKNOWN" in out, out


def test_an_unknown_caller_cannot_be_ok(repo, tmp_path):
    commit(repo, "docs: somebody's change")
    transcript(tmp_path / "projects", "sess-mine", command="git commit -m \"docs: somebody's change\"")
    code, out = run(repo, tmp_path, me=None)
    assert code == 3 and "caller session UNKNOWN" in out, out


def test_the_registry_beats_a_stale_session_id_after_clear(repo, tmp_path):
    """An MCP server started before /clear keeps the old CLAUDE_CODE_SESSION_ID;
    the registry file for our socket has the current one (seen in practice)."""
    commit(repo, "docs: made after the clear")
    transcript(tmp_path / "projects", "sess-now", command="git commit -q -m 'docs: made after the clear'")
    sock = f"/tmp/cc-socks/{os.getpid()}.sock"
    live(tmp_path, "sess-now", "peer-a1", messagingSocketPath=sock)
    env = dict(os.environ, AGENT_OPS_CLAUDE_PROJECTS=str(tmp_path / "projects"),
               AGENT_OPS_CLAUDE_SESSIONS=str(tmp_path / "sessions"),
               CLAUDE_CODE_SESSION_ID="sess-before-clear", CLAUDE_CODE_MESSAGING_SOCKET=sock)
    p = subprocess.run([sys.executable, str(SCRIPT), str(repo)], env=env, capture_output=True, text=True)
    assert p.returncode == 0 and "you = peer-a1" in p.stdout, p.stdout


def commit_stamped(work, subject, trailer):
    f = work / subject.split()[0]
    f.write_text(subject)
    sh(work, "git", "add", f.name)
    sh(work, "git", "commit", "-q", "-m", f"{subject}\n\nAgent-Session: {trailer}")
    return sh(work, "git", "rev-parse", "HEAD").strip()


def test_my_trailer_is_enough_without_any_transcript(repo, tmp_path):
    """Snag 8: a commit chained into the same command as the check has no transcript yet."""
    commit_stamped(repo, "docs: chained commit", "sess-mine session-cf/19473")
    code, out = run(repo, tmp_path)
    assert code == 0 and "1 yours" in out, out


def test_another_sessions_trailer_fails_and_names_it(repo, tmp_path):
    commit_stamped(repo, "alerting: their rule", "sess-other peer-81/16125")
    live(tmp_path, "sess-other", "peer-81")
    code, out = run(repo, tmp_path)
    assert code == 1 and "OTHER: peer-81" in out, out


def test_an_ended_sessions_trailer_names_it(repo, tmp_path):
    commit_stamped(repo, "alerting: their old rule", "sess-gone peer-81/16125")
    code, out = run(repo, tmp_path)
    assert code == 3 and "ENDED: ended session peer-81/16125" in out, out


def test_the_trailer_beats_a_transcript_match(repo, tmp_path):
    """A rebased commit keeps its trailer; another session's transcript may hold a
    `git commit` with the same subject, but the stamp is the exact answer."""
    commit_stamped(repo, "docs: same subject twice", "sess-mine session-cf/19473")
    transcript(tmp_path / "projects", "sess-other", command="git commit -m 'docs: same subject twice'")
    code, out = run(repo, tmp_path)
    assert code == 0, out


def test_a_tip_argument_limits_the_range(repo, tmp_path):
    """The pre-push hook passes <remote sha> <local sha>, not @{upstream}..HEAD."""
    mine = commit_stamped(repo, "docs: pushed part", "sess-mine x/1")
    commit_stamped(repo, "docs: not in this push", "sess-other y/2")
    env = dict(os.environ, AGENT_OPS_CLAUDE_PROJECTS=str(tmp_path / "projects"),
               AGENT_OPS_CLAUDE_SESSIONS=str(tmp_path / "sessions"), CLAUDE_CODE_SESSION_ID="sess-mine")
    env.pop("CLAUDE_CODE_MESSAGING_SOCKET", None)
    p = subprocess.run([sys.executable, str(SCRIPT), str(repo), "origin/main", mine], env=env, capture_output=True, text=True)
    assert p.returncode == 0 and "1 commit(s)" in p.stdout, p.stdout


def test_a_crashed_sessions_leftover_file_is_ended_not_running(repo, tmp_path):
    """Every registry file used to count as running, so a session
    that died without cleaning up turned its commits into OTHER (a refusal
    with nobody to ask). Its pid no longer runs → ENDED, exit 3."""
    commit_stamped(repo, "docs: left by a crashed session", "sess-crashed crashed-1/4194000")
    (tmp_path / "sessions").mkdir(exist_ok=True)
    (tmp_path / "sessions" / "4194000.json").write_text(json.dumps(
        {"sessionId": "sess-crashed", "name": "crashed-1", "procStart": "123"}))
    code, out = run(repo, tmp_path)
    assert code == 3 and "ENDED" in out and "OTHER" not in out, out


def test_plain_python_without_the_package_works(repo, tmp_path):
    """Under plain python3 the import used to fail with exit 1 = FAIL.
    -S skips site-packages (where the editable install lives); the script finds src/ itself."""
    env = dict(os.environ, AGENT_OPS_CLAUDE_PROJECTS=str(tmp_path / "p"), AGENT_OPS_CLAUDE_SESSIONS=str(tmp_path / "s"))
    p = subprocess.run([sys.executable, "-S", str(SCRIPT), str(repo)], env=env, capture_output=True, text=True)
    assert p.returncode == 0 and "nothing to push" in p.stdout, p.stdout + p.stderr


def test_an_import_failure_is_unknown_never_fail(repo, tmp_path):
    lone = tmp_path / "lone" / "scripts"
    lone.mkdir(parents=True)
    (lone / "unpushed_by_session.py").write_text(SCRIPT.read_text())
    # a PYTHONPATH naming src/ (how the suite is often run) would hand the lone copy the package
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    p = subprocess.run([sys.executable, "-S", str(lone / "unpushed_by_session.py"), str(repo)],
                       env=env, capture_output=True, text=True)
    assert p.returncode == 3 and "cannot import agent_ops" in p.stdout, p.stdout + p.stderr


def test_a_refusal_offers_pushing_only_my_earlier_commits(repo, tmp_path):
    """The refusal used to offer only SendMessage/consent/override."""
    sh(repo, "git", "branch", "-q", "-u", "origin/main")
    commit_stamped(repo, "docs: mine one", "sess-mine x/1")
    mine2 = commit_stamped(repo, "docs: mine two", "sess-mine x/1")
    commit_stamped(repo, "alerting: theirs", "sess-other peer-81/16125")
    commit_stamped(repo, "docs: mine three", "sess-mine x/1")
    live(tmp_path, "sess-other", "peer-81")
    code, out = run(repo, tmp_path)
    assert code == 1, out
    assert f"Or push only your own 2 commit(s), no need to ask: git push origin {mine2[:12]}:main" in out, out
    assert "OTHER: peer-81" in out.split("stops before", 1)[1], out
    assert "1 later commit(s) of yours come after it and wait" in out, out


def test_no_own_only_push_when_a_peer_commit_comes_first(repo, tmp_path):
    commit_stamped(repo, "alerting: theirs first", "sess-other peer-81/16125")
    commit_stamped(repo, "docs: mine after", "sess-mine x/1")
    live(tmp_path, "sess-other", "peer-81")
    code, out = run(repo, tmp_path)
    assert code == 1 and "No own-commits-only push:" in out and "git push origin" not in out, out


def test_an_ended_commit_before_mine_rules_the_own_only_push_out(repo, tmp_path):
    """`git push <sha>:<ref>` ships every commit before <sha>: an ENDED one would ship too."""
    commit_stamped(repo, "docs: from a gone session", "sess-gone peer-7a/1")
    commit_stamped(repo, "docs: mine", "sess-mine x/1")
    commit_stamped(repo, "alerting: theirs", "sess-other peer-81/16125")
    live(tmp_path, "sess-other", "peer-81")
    code, out = run(repo, tmp_path)
    assert code == 1 and "No own-commits-only push:" in out and "ENDED" in out.split("No own-commits-only push:")[1], out


def test_the_hint_uses_the_upstream_branch_not_main(repo, tmp_path):
    sh(repo, "git", "checkout", "-q", "-b", "master")
    sh(repo, "git", "push", "-q", "-u", "origin", "master")
    mine = commit_stamped(repo, "docs: mine", "sess-mine x/1")
    commit_stamped(repo, "alerting: theirs", "sess-other peer-81/16125")
    live(tmp_path, "sess-other", "peer-81")
    code, out = run(repo, tmp_path)
    assert code == 1 and f"git push origin {mine[:12]}:master" in out, out
