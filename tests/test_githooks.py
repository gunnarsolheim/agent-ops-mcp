"""githooks/prepare-commit-msg + githooks/pre-push, run by real git in a temp repo."""
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
pytestmark = pytest.mark.skipif(not (ROOT / ".venv/bin/python").exists(), reason="hooks run the project venv")


def git(cwd, *args, env, check=True):
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=check, capture_output=True, text=True)


@pytest.fixture
def env(tmp_path):
    e = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "AGENT_OPS", "GIT_"))}
    e.update(AGENT_OPS_HOME=str(ROOT), AGENT_OPS_DB=str(tmp_path / "ops.db"),
             AGENT_OPS_CLAUDE_PROJECTS=str(tmp_path / "projects"),
             AGENT_OPS_CLAUDE_SESSIONS=str(tmp_path / "sessions"),
             AGENT_OPS_RESOURCES=str(tmp_path / "no-registry.toml"), AGENT_OPS_LAG_WAIT="0")
    return e


def session(env, sid, owner):
    return dict(env, CLAUDE_CODE_SESSION_ID=sid, AGENT_OPS_OWNER=owner)


@pytest.fixture
def work(tmp_path, env):
    bare, w = tmp_path / "origin.git", tmp_path / "work"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare), env=env)
    git(tmp_path, "clone", "-q", str(bare), str(w), env=env)
    for k, v in [("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false"),
                 ("core.hooksPath", str(ROOT / "githooks"))]:
        git(w, "config", k, v, env=env)
    (w / "a").write_text("a")
    git(w, "add", "a", env=env)
    git(w, "commit", "-q", "-m", "base", env=env)          # no session: no stamp
    git(w, "push", "-q", "origin", "main", env=env)
    return w


def make(w, name, env, msg=None):
    (w / name).write_text(name)
    git(w, "add", name, env=env)
    git(w, "commit", "-q", "-m", msg or f"docs: {name}", env=env)


def last_msg(w, env):
    return git(w, "log", "-1", "--format=%B", env=env).stdout


def remote_head(w, env):
    return git(w, "rev-parse", "origin/main", env=env).stdout.strip()


def test_a_session_commit_is_stamped_before_co_authored_by(work, env):
    """--where start: a convention that ends the message with Co-Authored-By still holds."""
    make(work, "b", session(env, "sess-a", "session-cf/19473"),
         msg="docs: b\n\nCo-Authored-By: Claude <noreply@anthropic.com>")
    msg = last_msg(work, env)
    assert "Agent-Session: sess-a session-cf/19473" in msg
    assert msg.index("Agent-Session") < msg.index("Co-Authored-By"), msg
    assert msg.rstrip().endswith("Co-Authored-By: Claude <noreply@anthropic.com>"), msg


def test_outside_a_session_nothing_is_stamped(work, env):
    make(work, "b", env)
    assert "Agent-Session" not in last_msg(work, env)


def test_an_amend_by_another_session_replaces_the_stamp(work, env):
    make(work, "b", session(env, "sess-a", "a/1"))
    git(work, "commit", "-q", "--amend", "--no-edit", env=session(env, "sess-b", "b/2"))
    msg = last_msg(work, env)
    assert msg.count("Agent-Session") == 1 and "sess-b b/2" in msg, msg


def test_my_own_commits_push_even_chained_in_one_command(work, env):
    """Snag 8: commit && push in one shell command — no transcript exists yet."""
    me = session(env, "sess-a", "a/1")
    (work / "b").write_text("b")
    p = subprocess.run("git add b && git commit -q -m 'docs: b' && git push -q origin main",
                       shell=True, cwd=work, env=me, capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    assert remote_head(work, env) == git(work, "rev-parse", "HEAD", env=env).stdout.strip()


def running(env, sid, name, pid=None):
    """Registry file for a live process (this test run): the hook counts only those."""
    pid = pid or os.getpid()
    start = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[-1].split()[19]
    d = Path(env["AGENT_OPS_CLAUDE_SESSIONS"])
    d.mkdir(exist_ok=True)
    (d / f"{pid}.json").write_text(f'{{"sessionId": "{sid}", "name": "{name}", "procStart": "{start}"}}')


def test_a_push_carrying_a_running_sessions_commit_is_refused(work, env):
    before = remote_head(work, env)
    running(env, "sess-b", "peer-81")
    make(work, "theirs", session(env, "sess-b", "peer-81/16125"))
    make(work, "mine", session(env, "sess-a", "a/1"))
    p = git(work, "push", "origin", "main", env=session(env, "sess-a", "a/1"), check=False)
    assert p.returncode != 0 and "REFUSED" in p.stderr and "OTHER: peer-81" in p.stderr, p.stderr
    git(work, "fetch", "-q", env=env)
    assert remote_head(work, env) == before
    j = subprocess.run([str(ROOT / ".venv/bin/agent-ops"), "journal", "hook-work-push"], env=env,
                       capture_output=True, text=True).stdout
    assert "FAIL refs/heads/main" in j, j


def test_the_override_pushes_anyway(work, env):
    running(env, "sess-b", "b")
    make(work, "theirs", session(env, "sess-b", "b/2"))
    p = git(work, "push", "origin", "main", env=dict(session(env, "sess-a", "a/1"), AGENT_OPS_ALLOW_PUSH="b agreed 10:20"))
    assert "OVERRIDE [b agreed 10:20]" in p.stderr, p.stderr


def test_an_override_without_a_reason_is_refused(work, env):
    """18 of 21 refusals were overridden with a bare =1, 12 within 40 s — nobody was asked."""
    before = remote_head(work, env)
    running(env, "sess-b", "b")
    make(work, "theirs", session(env, "sess-b", "b/2"))
    for v in ("1", "yes", "TRUE"):
        p = git(work, "push", "origin", "main", env=dict(session(env, "sess-a", "a/1"), AGENT_OPS_ALLOW_PUSH=v), check=False)
        assert p.returncode != 0 and "no longer enough" in p.stderr and "REFUSED" in p.stderr, p.stderr
    git(work, "fetch", "-q", env=env)
    assert remote_head(work, env) == before
    j = subprocess.run([str(ROOT / ".venv/bin/agent-ops"), "journal", "hook-work-push"], env=env,
                       capture_output=True, text=True).stdout
    assert "FAIL(override without a reason) refs/heads/main" in j, j


def test_a_refusal_shows_what_would_ship(work, env):
    """The other session's commit is shown with git show --stat inline, so looking costs nothing."""
    running(env, "sess-b", "b")
    make(work, "theirs", session(env, "sess-b", "b/2"))
    p = git(work, "push", "origin", "main", env=session(env, "sess-a", "a/1"), check=False)
    assert p.returncode != 0 and "--- " in p.stderr and " theirs " in p.stderr and "1 file changed" in p.stderr, p.stderr


def test_unknown_warns_but_pushes(work, env):
    """A commit made by hand (no stamp, no transcript) must never block."""
    make(work, "byhand", env)
    p = git(work, "push", "origin", "main", env=session(env, "sess-a", "a/1"))
    assert "UNKNOWN, pushing anyway" in p.stderr, p.stderr


def test_a_person_at_a_terminal_is_never_refused(work, env):
    """No caller session → the script can't say 'another session', only UNKNOWN."""
    make(work, "theirs", session(env, "sess-b", "b/2"))
    git(work, "push", "-q", "origin", "main", env=env)


def test_a_missing_agent_ops_install_is_a_no_op(work, env):
    e = dict(session(env, "sess-a", "a/1"), AGENT_OPS_HOME=str(work / "nowhere"))
    make(work, "b", e)
    assert "Agent-Session" not in last_msg(work, env)
    p = git(work, "push", "-q", "origin", "main", env=e)
    assert "push NOT checked" in p.stderr, p.stderr   # a broken install must not look like protection


def test_an_ended_sessions_commit_warns_but_pushes(work, env):
    make(work, "orphan", session(env, "sess-gone", "repo-a-x/1"))
    p = git(work, "push", "origin", "main", env=session(env, "sess-a", "a/1"))
    assert "ENDED" in p.stderr and "pushing anyway" in p.stderr, p.stderr


def test_an_ended_commit_marked_not_to_push_is_refused_until_the_user_agrees(work, env):
    make(work, "held", session(env, "sess-gone", "repo-a-x/1"), msg="fix: held\n\nNot pushed: a push to main deploys.")
    before = remote_head(work, env)
    p = git(work, "push", "origin", "main", env=session(env, "sess-a", "a/1"), check=False)
    assert p.returncode != 0 and "REFUSED" in p.stderr and "MARKED NOT TO PUSH" in p.stderr, p.stderr
    assert "only THEIR yes counts" not in p.stderr and "no running session to ask" in p.stderr, p.stderr
    assert remote_head(work, env) == before
    p = git(work, "push", "origin", "main",
            env=dict(session(env, "sess-a", "a/1"), AGENT_OPS_ALLOW_PUSH="user agreed 09:10"), check=False)
    assert p.returncode == 0 and "OVERRIDE" in p.stderr, p.stderr


def test_a_repo_name_with_a_dot_is_still_journaled(tmp_path, env):
    """`hook-my.repo-push` is not a valid resource name, and the
    hook hid the refusal. The name is sanitised to [A-Za-z0-9_-]."""
    bare, w = tmp_path / "o.git", tmp_path / "my.repo"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare), env=env)
    git(tmp_path, "clone", "-q", str(bare), str(w), env=env)
    for k, v in [("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false"),
                 ("core.hooksPath", str(ROOT / "githooks"))]:
        git(w, "config", k, v, env=env)
    make(w, "base", env)                                   # an empty remote = new branch, not checked
    git(w, "push", "-q", "origin", "main", env=env)
    make(w, "a", session(env, "sess-a", "a/1"))
    p = git(w, "push", "-q", "origin", "main", env=session(env, "sess-a", "a/1"))
    assert "could not journal" not in p.stderr, p.stderr
    j = subprocess.run([str(ROOT / ".venv/bin/agent-ops"), "journal", "hook-my_repo-push"], env=env,
                       capture_output=True, text=True).stdout
    assert "OK refs/heads/main" in j, j


def test_an_override_is_journaled_with_what_it_overrode(work, env):
    """Overrides used to leave no trace, so 'refusals vs overrides' couldn't be counted."""
    running(env, "sess-b", "peer-81")
    make(work, "theirs", session(env, "sess-b", "b/2"))
    p = git(work, "push", "origin", "main", env=dict(session(env, "sess-a", "a/1"), AGENT_OPS_ALLOW_PUSH="user said push"))
    assert "OVERRIDE" in p.stderr, p.stderr
    j = subprocess.run([str(ROOT / ".venv/bin/agent-ops"), "journal", "hook-work-push"], env=env,
                       capture_output=True, text=True).stdout
    # a reason that names none of the refused sessions is flagged in the row
    assert "OVERRIDE(FAIL) [user said push] {reason names none of: peer-81} refs/heads/main" in j, j


def test_a_new_branch_is_checked_without_origin_head(tmp_path, env):
    """`git init` + `remote add` has no origin/HEAD; a new branch used to go unchecked."""
    bare, w = tmp_path / "o.git", tmp_path / "w"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare), env=env)
    git(tmp_path, "init", "-q", "-b", "main", str(w), env=env)
    for k, v in [("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false"),
                 ("core.hooksPath", str(ROOT / "githooks"))]:
        git(w, "config", k, v, env=env)
    git(w, "remote", "add", "origin", str(bare), env=env)
    make(w, "base", env)
    git(w, "push", "-q", "origin", "main", env=env)
    assert git(w, "rev-parse", "-q", "--verify", "refs/remotes/origin/HEAD", env=env, check=False).returncode != 0
    git(w, "checkout", "-q", "-b", "feature", env=env)
    running(env, "sess-b", "peer-81")
    make(w, "theirs", session(env, "sess-b", "b/2"))
    p = git(w, "push", "origin", "feature", env=session(env, "sess-a", "a/1"), check=False)
    assert p.returncode != 0 and "REFUSED" in p.stderr and "1 commit(s)" in p.stderr, p.stderr


def test_trailer_mode_id_stamps_only_the_uuid(work, env):
    git(work, "config", "agentops.trailer", "id", env=env)
    make(work, "b", session(env, "sess-a", "session-cf/19473"))
    msg = last_msg(work, env)
    assert "Agent-Session: sess-a\n" in msg and "session-cf" not in msg, msg


def test_trailer_mode_off_stamps_nothing(work, env):
    git(work, "config", "agentops.trailer", "off", env=env)
    make(work, "b", session(env, "sess-a", "a/1"))
    assert "Agent-Session" not in last_msg(work, env)


def test_an_id_only_stamp_still_attributes(work, env):
    git(work, "config", "agentops.trailer", "id", env=env)
    running(env, "sess-b", "peer-81")
    make(work, "theirs", session(env, "sess-b", "b/2"))
    p = git(work, "push", "origin", "main", env=session(env, "sess-a", "a/1"), check=False)
    assert p.returncode != 0 and "OTHER: peer-81" in p.stderr, p.stderr


def test_a_new_branch_pushed_to_a_url_is_not_refused_for_already_pushed_history(work, env, tmp_path):
    """`git push <url> newbranch` used --remotes=<url>, which matches nothing, so a
    running peer's commit that was already on the remote made the push refuse."""
    running(env, "sess-b", "peer")
    make(work, "theirs", session(env, "sess-b", "b/2"))
    git(work, "push", "-q", "origin", "main", env=session(env, "sess-b", "b/2"))    # theirs, pushed by them
    git(work, "checkout", "-q", "-b", "feature", env=env)
    make(work, "mine", session(env, "sess-a", "a/1"))
    url = git(work, "remote", "get-url", "origin", env=env).stdout.strip()
    p = git(work, "push", url, "feature", env=session(env, "sess-a", "a/1"), check=False)
    assert p.returncode == 0 and "REFUSED" not in p.stderr, p.stderr


def test_a_url_with_no_matching_remote_compares_with_every_remote(work, env, tmp_path):
    running(env, "sess-b", "peer")
    make(work, "theirs", session(env, "sess-b", "b/2"))
    git(work, "push", "-q", "origin", "main", env=session(env, "sess-b", "b/2"))
    other = tmp_path / "mirror.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(other), env=env)
    git(work, "checkout", "-q", "-b", "feature", env=env)
    make(work, "mine", session(env, "sess-a", "a/1"))
    p = git(work, "push", str(other), "feature", env=session(env, "sess-a", "a/1"), check=False)
    assert p.returncode == 0 and "REFUSED" not in p.stderr, p.stderr


def test_amending_a_running_peers_commit_warns(work, env):
    """B amending A's unpushed commit re-stamps it as B, and the push guard passes."""
    running(env, "sess-b", "peer")
    make(work, "theirs", session(env, "sess-b", "peer/2"))
    p = git(work, "commit", "-q", "--amend", "--no-edit", env=session(env, "sess-a", "a/1"))
    assert "WARNING" in p.stderr and "amending a commit made by a running session" in p.stderr, p.stderr
    assert "sess-a a/1" in last_msg(work, env)
    j = subprocess.run([str(ROOT / ".venv/bin/agent-ops"), "journal", "hook-work-commit"], env=env,
                       capture_output=True, text=True).stdout
    assert "amend over running session: sess-b" in j, j


def test_amending_my_own_or_an_ended_sessions_commit_is_quiet(work, env):
    make(work, "mine", session(env, "sess-a", "a/1"))
    p = git(work, "commit", "-q", "--amend", "--no-edit", env=session(env, "sess-a", "a/1"))
    assert "WARNING" not in p.stderr, p.stderr
    make(work, "old", session(env, "sess-gone", "g/3"))
    p = git(work, "commit", "-q", "--amend", "--no-edit", env=session(env, "sess-a", "a/1"))
    assert "WARNING" not in p.stderr, p.stderr


def test_amend_with_a_new_message_also_warns(work, env):
    """`--amend -m` replaces the message before the hook runs, so the old stamp
    was already gone; the stamp is now read from HEAD."""
    running(env, "sess-b", "peer")
    make(work, "theirs", session(env, "sess-b", "peer/2"))
    p = git(work, "commit", "-q", "--amend", "-m", "docs: reworded", env=session(env, "sess-a", "a/1"))
    assert "amending a commit made by a running session" in p.stderr, p.stderr


def test_a_rebase_inside_a_session_keeps_the_peers_stamp(work, env):
    """B's `git rebase` replayed A's commit through prepare-commit-msg, which
    re-stamped it as B; pre-push then passed A's unpushed work as B's."""
    running(env, "sess-a", "a")
    make(work, "theirs", session(env, "sess-a", "a/1"))
    git(work, "checkout", "-q", "-b", "side", "origin/main", env=env)
    make(work, "mine", session(env, "sess-b", "b/2"))
    assert "sess-b b/2" in last_msg(work, env)                      # a fresh commit by B is B's
    git(work, "checkout", "-q", "main", env=env)
    p = git(work, "rebase", "side", env=session(env, "sess-b", "b/2"))
    msg = last_msg(work, env)
    assert "Agent-Session: sess-a a/1" in msg and "sess-b" not in msg, msg
    assert msg.count("Agent-Session:") == 1, msg
    assert "WARNING" in p.stderr and "replaying a commit made by a running session (sess-a a/1)" in p.stderr, p.stderr
    j = subprocess.run([str(ROOT / ".venv/bin/agent-ops"), "journal", "hook-work-commit"], env=env,
                       capture_output=True, text=True).stdout
    assert "kept stamp of running session through rebase/cherry-pick: sess-a a/1" in j, j
    p = git(work, "push", "origin", "main", env=session(env, "sess-b", "b/2"), check=False)
    assert p.returncode != 0 and "REFUSED" in p.stderr and "OTHER: a" in p.stderr, p.stderr


def test_a_cherry_pick_keeps_the_stamp_and_a_replayed_unstamped_commit_gets_none(work, env):
    make(work, "theirs", session(env, "sess-gone", "g/3"))
    theirs = git(work, "rev-parse", "HEAD", env=env).stdout.strip()
    make(work, "plain", env)                                          # no session: no stamp
    plain = git(work, "rev-parse", "HEAD", env=env).stdout.strip()
    git(work, "checkout", "-q", "-b", "side", "origin/main", env=env)
    p = git(work, "cherry-pick", theirs, env=session(env, "sess-b", "b/2"))
    assert "Agent-Session: sess-gone g/3" in last_msg(work, env) and "sess-b" not in last_msg(work, env)
    assert "WARNING" not in p.stderr, p.stderr                       # the stamped session is not running
    j = subprocess.run([str(ROOT / ".venv/bin/agent-ops"), "journal", "hook-work-commit"], env=env,
                       capture_output=True, text=True).stdout
    assert "NOTE kept stamp through rebase/cherry-pick: sess-gone g/3" in j, j
    git(work, "cherry-pick", plain, env=session(env, "sess-b", "b/2"))
    assert "Agent-Session" not in last_msg(work, env), last_msg(work, env)


def test_reusing_a_peers_message_with_C_is_not_an_amend(work, env):
    running(env, "sess-b", "peer")
    make(work, "theirs", session(env, "sess-b", "peer/2"))
    theirs = git(work, "rev-parse", "HEAD", env=env).stdout.strip()
    (work / "mine").write_text("mine")
    git(work, "add", "mine", env=env)
    p = git(work, "commit", "-q", "-C", theirs, env=session(env, "sess-a", "a/1"))
    assert "WARNING" not in p.stderr, p.stderr
    assert "sess-a a/1" in last_msg(work, env)


def test_a_crashing_check_is_not_a_refusal(work, env, tmp_path):
    """A SyntaxError in the script exited 1 and read "REFUSED — another session's commits"."""
    import shutil
    ao = tmp_path / "ao"
    shutil.copytree(ROOT / "scripts", ao / "scripts")
    shutil.copytree(ROOT / "src", ao / "src")
    (ao / ".venv").symlink_to(ROOT / ".venv")
    with open(ao / "scripts" / "unpushed_by_session.py", "a") as fh:
        fh.write("\ndef (\n")
    make(work, "b", session(env, "sess-a", "a/1"))
    p = git(work, "push", "origin", "main", env=dict(env, AGENT_OPS_HOME=str(ao)), check=False)
    assert p.returncode == 0, p.stderr
    assert "CRASH" in p.stderr and "REFUSED" not in p.stderr, p.stderr


def test_a_remote_ahead_that_was_not_fetched_says_fetch_first(work, env, tmp_path):
    """Git hands pre-push the remote's tip even when this clone never fetched it,
    so `<rsha>..<lsha>` was a raw 'Invalid revision range'. Fail open, but say what it means."""
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(tmp_path / "origin.git"), str(other), env=env)
    for k, v in [("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false")]:
        git(other, "config", k, v, env=env)
    make(other, "peer", env)
    git(other, "push", "-q", "origin", "main", env=env)
    make(work, "mine", env)
    p = git(work, "push", "origin", "main", env=env, check=False)
    assert p.returncode != 0 and "fetch first" in p.stderr, p.stderr    # git itself rejects it
    assert "Invalid revision range" not in p.stderr, p.stderr
    assert "remote has commits this clone has not fetched" in p.stderr, p.stderr


# ── consent v2: hold, refusal wording, reason check, needless overrides ──

def ao(env, *args, cwd=None):
    return subprocess.run([str(ROOT / ".venv/bin/agent-ops"), *args], env=env, cwd=cwd, capture_output=True, text=True)


def test_a_hold_refuses_even_an_override_with_a_reason(work, env):
    """A session pushed over a peer's "wait, I'm asking my user" on its own user's word."""
    before = remote_head(work, env)
    running(env, "sess-b", "b")
    b = session(env, "sess-b", "b/2")
    make(work, "theirs", b)
    h = ao(b, "hold", "HEAD", "--note", "asking my user", cwd=work)
    assert h.returncode == 0 and h.stdout.startswith("held "), h.stderr
    p = git(work, "push", "origin", "main", env=dict(session(env, "sess-a", "a/1"), AGENT_OPS_ALLOW_PUSH="b agreed 10:20"),
            check=False)
    assert p.returncode != 0 and "HELD" in p.stderr and "does not lift a hold" in p.stderr, p.stderr
    git(work, "fetch", "-q", env=env)
    assert remote_head(work, env) == before
    j = ao(env, "journal", "hook-work-push").stdout
    assert "FAIL(override of a hold) [b agreed 10:20]" in j, j


def test_a_held_commit_pushes_after_its_session_consents(work, env):
    running(env, "sess-b", "b")
    b = session(env, "sess-b", "b/2")
    make(work, "theirs", b)
    ao(b, "hold", "HEAD", cwd=work)
    me = session(env, "sess-a", "a/1")
    p = git(work, "push", "origin", "main", env=me, check=False)
    assert p.returncode != 0 and "HELD: b" in p.stderr, p.stderr
    assert "FAIL(held)" in ao(env, "journal", "hook-work-push").stdout
    assert ao(b, "consent", "HEAD", cwd=work).returncode == 0            # the latest word counts
    p = git(work, "push", "origin", "main", env=me)
    assert "CONSENTED" in p.stderr, p.stderr


def test_releasing_a_hold_leaves_the_ordinary_refusal(work, env):
    running(env, "sess-b", "b")
    b = session(env, "sess-b", "b/2")
    make(work, "theirs", b)
    ao(b, "hold", "HEAD", cwd=work)
    r = ao(b, "hold", "--release", "HEAD", cwd=work)
    assert r.returncode == 0 and r.stdout.startswith("released "), r.stderr
    p = git(work, "push", "origin", "main", env=session(env, "sess-a", "a/1"), check=False)
    assert p.returncode != 0 and "OTHER: b" in p.stderr and "HELD" not in p.stderr, p.stderr


def test_only_the_commits_own_session_can_hold_it(work, env):
    running(env, "sess-b", "b")
    make(work, "theirs", session(env, "sess-b", "b/2"))
    r = ao(session(env, "sess-a", "a/1"), "hold", "HEAD", cwd=work)
    assert r.returncode == 1 and "not by this session" in r.stderr, r.stderr


def test_the_refusal_says_whose_yes_counts_and_whom_to_ask(work, env):
    running(env, "sess-b", "peer-81")
    make(work, "theirs", session(env, "sess-b", "peer-81/16125"))
    p = git(work, "push", "origin", "main", env=session(env, "sess-a", "a/1"), check=False)
    assert "Ask (SendMessage to): peer-81" in p.stderr, p.stderr
    assert "The git author is not consent" in p.stderr and "only THEIR yes counts" in p.stderr
    assert "agent-ops consent <sha>" in p.stderr


def test_an_override_reason_naming_no_refused_session_is_flagged(work, env):
    """Seen as a reason: "unpushed commits were all docs by dev" — the git author, which every session shares."""
    running(env, "sess-b", "peer-81")
    make(work, "theirs", session(env, "sess-b", "peer-81/16125"))
    p = git(work, "push", "origin", "main",
            env=dict(session(env, "sess-a", "a/1"), AGENT_OPS_ALLOW_PUSH="unpushed commits were all docs by dev"))
    assert "names none of the sessions" in p.stderr, p.stderr
    j = ao(env, "journal", "hook-work-push").stdout
    assert "{reason names none of: peer-81}" in j, j


def test_an_override_reason_naming_the_refused_session_is_not_flagged(work, env):
    running(env, "sess-b", "peer-81")
    make(work, "theirs", session(env, "sess-b", "peer-81/16125"))
    p = git(work, "push", "origin", "main",
            env=dict(session(env, "sess-a", "a/1"), AGENT_OPS_ALLOW_PUSH="Peer-81 agreed 14:02"))
    assert "names none" not in p.stderr
    assert "reason names none" not in ao(env, "journal", "hook-work-push").stdout


def test_a_needless_override_is_pointed_out(work, env):
    """ALLOW_PUSH set up front, nothing to override."""
    make(work, "mine", session(env, "sess-a", "a/1"))
    p = git(work, "push", "origin", "main", env=dict(session(env, "sess-a", "a/1"), AGENT_OPS_ALLOW_PUSH="just in case"))
    assert "was not needed" in p.stderr, p.stderr
    assert "OVERRIDE(OK) [just in case]" in ao(env, "journal", "hook-work-push").stdout


def test_a_hold_lapses_with_its_session(work, env):
    """Nobody is left to lift it: the push warns (ENDED) and shows the note, it doesn't refuse."""
    b = session(env, "sess-b", "b/2")                      # never registered as running
    make(work, "theirs", b)
    assert ao(b, "hold", "HEAD", "--note", "half done", cwd=work).returncode == 0
    p = git(work, "push", "origin", "main", env=session(env, "sess-a", "a/1"))
    assert "ENDED" in p.stderr and "its hold (half done) lapsed with the session" in p.stderr, p.stderr


def test_stamp_name_comes_from_the_registry_with_the_id(tmp_path, env):
    """The id came from the session registry but the name from AGENT_OPS_OWNER,
    so a live session with it set stamped its real id next to a made-up name."""
    import json
    sessions = tmp_path / "sessions"
    sessions.mkdir(exist_ok=True)
    sock = str(tmp_path / "4242.sock")
    (sessions / "4242.json").write_text(json.dumps({"sessionId": "real-sid", "name": "real-name",
                                                    "messagingSocketPath": sock}))
    e = dict(env, CLAUDE_CODE_MESSAGING_SOCKET=sock, AGENT_OPS_OWNER="made-up")
    def run(e):
        return subprocess.run([str(ROOT / ".venv/bin/python"), str(ROOT / "scripts/commit_trailer.py")],
                              env=e, capture_output=True, text=True).stdout.strip()
    assert run(e) == "real-sid real-name/4242"
    # No registry entry (env id only, as these tests stamp): AGENT_OPS_OWNER still names it.
    assert run(dict(env, CLAUDE_CODE_SESSION_ID="env-sid", AGENT_OPS_OWNER="named")) == "env-sid named"
