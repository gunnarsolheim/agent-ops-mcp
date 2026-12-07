"""`agent-ops consent`: a commit's own session says "push it"; the push check reads CONSENTED."""
import os
import subprocess
from pathlib import Path

import pytest

from agent_ops.consent import consent
from agent_ops.lib import AgentOps, AgentOpsError

ROOT = Path(__file__).resolve().parent.parent


def sh(cwd, *args, env=None):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True, env=env).stdout


@pytest.fixture
def repo(tmp_path):
    w = tmp_path / "work"
    w.mkdir()
    sh(w, "git", "init", "-q", "-b", "main")
    for k, v in [("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false")]:
        sh(w, "git", "config", k, v)
    (w / "a").write_text("a")
    sh(w, "git", "add", "a")
    sh(w, "git", "commit", "-q", "-m", "base")
    return w


def stamped(w, name, sid, who):
    (w / name).write_text(name)
    sh(w, "git", "add", name)
    sh(w, "git", "commit", "-q", "-m", f"docs: {name}\n\nAgent-Session: {sid} {who}")
    return sh(w, "git", "rev-parse", "HEAD").strip()


@pytest.fixture
def ops(tmp_path):
    o = AgentOps(tmp_path / "ops.db")
    yield o
    o.close()


def test_the_stamped_session_can_consent_and_it_is_journaled(repo, ops):
    sha = stamped(repo, "b", "sess-b", "infra-81/16125")
    lines = consent(ops, str(repo), [sha[:7]], "infra-81/16125", note="finished, push it", caller_sid="sess-b")
    assert lines == [f"consented {sha[:7]}  docs: b"]
    assert ops.consents_for([sha])[sha]["owner"] == "infra-81/16125"
    [j] = ops.journal("consent")
    assert j["owner"] == "infra-81/16125" and sha[:7] in j["note"] and "finished, push it" in j["note"]


def test_matching_by_session_id_alone_is_enough(repo, ops):
    """The identity string can differ (a rename, AGENT_OPS_OWNER); the sessionId is the exact match."""
    sha = stamped(repo, "b", "sess-b", "old-name/1")
    consent(ops, str(repo), [sha], "new-name/1", caller_sid="sess-b")
    assert sha in ops.consents_for([sha])


def test_the_identity_flag_is_not_proof(repo, ops):
    """infra-7b 2026-10-09 (verified): `--owner <the trailer's name/pid>` minted a consent for a peer's
    commit. The sessionId is the only thing the caller can't choose."""
    sha = stamped(repo, "b", "sess-b", "botrepo-zz/4242")
    with pytest.raises(AgentOpsError, match="not by this session"):
        consent(ops, str(repo), [sha], "botrepo-zz/4242", caller_sid="sess-a")
    with pytest.raises(AgentOpsError, match="no Claude session id"):
        consent(ops, str(repo), [sha], "botrepo-zz/4242", caller_sid=None if False else "")
    assert ops.consents_for([sha]) == {}


def test_another_session_cannot_consent_for_you(repo, ops):
    sha = stamped(repo, "b", "sess-b", "b/2")
    with pytest.raises(AgentOpsError, match="made by session b/2, not by this session"):
        consent(ops, str(repo), [sha], "a/1", caller_sid="sess-a")
    assert ops.consents_for([sha]) == {}
    assert ops.journal("consent") == []


def test_an_unstamped_commit_has_nobody_to_vouch(repo, ops):
    (repo / "b").write_text("b")
    sh(repo, "git", "add", "b")
    sh(repo, "git", "commit", "-q", "-m", "docs: b")
    sha = sh(repo, "git", "rev-parse", "HEAD").strip()
    with pytest.raises(AgentOpsError, match="no Agent-Session trailer"):
        consent(ops, str(repo), [sha], "a/1", caller_sid="sess-a")


def test_one_bad_commit_refuses_the_whole_list(repo, ops):
    ok = stamped(repo, "b", "sess-a", "a/1")
    theirs = stamped(repo, "c", "sess-b", "b/2")
    with pytest.raises(AgentOpsError):
        consent(ops, str(repo), [ok, theirs], "a/1", caller_sid="sess-a")
    assert ops.consents_for([ok, theirs]) == {}


def test_a_ref_that_is_not_a_commit_is_refused(repo, ops):
    with pytest.raises(AgentOpsError, match="not a commit"):
        consent(ops, str(repo), ["deadbeef"], "a/1", caller_sid="sess-a")


def test_a_rebased_commit_needs_a_new_consent(repo, ops):
    """Consent is per full sha: a rebase or amend is a new commit."""
    sha = stamped(repo, "b", "sess-b", "b/2")
    consent(ops, str(repo), [sha], "b/2", caller_sid="sess-b")
    sh(repo, "git", "commit", "-q", "--amend", "-m", "docs: b (amended)\n\nAgent-Session: sess-b b/2")
    new = sh(repo, "git", "rev-parse", "HEAD").strip()
    assert new != sha and ops.consents_for([new]) == {}


# ── through the real pre-push hook ──────────────────────────────────────────

pytestmark_hooks = pytest.mark.skipif(not (ROOT / ".venv/bin/python").exists(), reason="hooks run the project venv")


@pytestmark_hooks
def test_a_consented_push_goes_through_and_reads_consented(tmp_path):
    from tests.test_githooks import env as _env_fixture  # noqa: F401  (reuse the helpers, not the fixture)
    from tests.test_githooks import git, make, remote_head, running, session

    e = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "AGENT_OPS", "GIT_"))}
    e.update(AGENT_OPS_HOME=str(ROOT), AGENT_OPS_DB=str(tmp_path / "ops.db"),
             AGENT_OPS_CLAUDE_PROJECTS=str(tmp_path / "projects"),
             AGENT_OPS_CLAUDE_SESSIONS=str(tmp_path / "sessions"),
             AGENT_OPS_RESOURCES=str(tmp_path / "no-registry.toml"))
    bare, w = tmp_path / "origin.git", tmp_path / "work"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare), env=e)
    git(tmp_path, "clone", "-q", str(bare), str(w), env=e)
    for k, v in [("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false"),
                 ("core.hooksPath", str(ROOT / "githooks"))]:
        git(w, "config", k, v, env=e)
    (w / "a").write_text("a")
    git(w, "add", "a", env=e)
    git(w, "commit", "-q", "-m", "base", env=e)
    git(w, "push", "-q", "origin", "main", env=e)

    running(e, "sess-b", "b")
    make(w, "theirs", session(e, "sess-b", "b/2"))
    theirs = git(w, "rev-parse", "HEAD", env=e).stdout.strip()
    make(w, "mine", session(e, "sess-a", "a/1"))
    # Without consent: refused.
    p = git(w, "push", "origin", "main", env=session(e, "sess-a", "a/1"), check=False)
    assert p.returncode != 0 and "REFUSED" in p.stderr, p.stderr
    # The peer consents (its own identity and session id), then the same push passes.
    c = subprocess.run([str(ROOT / ".venv/bin/agent-ops"), "consent", theirs[:7], "--repo", str(w), "--note", "done"],
                       env=session(e, "sess-b", "b/2"), capture_output=True, text=True)
    assert c.returncode == 0 and "consented" in c.stdout, c.stdout + c.stderr
    p = git(w, "push", "origin", "main", env=session(e, "sess-a", "a/1"))
    assert "CONSENTED" in p.stderr and "CONSENTED: b/2" in p.stderr, p.stderr
    git(w, "fetch", "-q", env=e)
    assert remote_head(w, e) == git(w, "rev-parse", "HEAD", env=e).stdout.strip()
    j = subprocess.run([str(ROOT / ".venv/bin/agent-ops"), "journal", "hook-work-push"], env=e,
                       capture_output=True, text=True).stdout
    assert "CONSENTED refs/heads/main" in j and "1 consented" in j, j


@pytestmark_hooks
def test_the_pusher_cannot_consent_to_a_peers_commit(tmp_path):
    from tests.test_githooks import git, make, running, session
    e = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "AGENT_OPS", "GIT_"))}
    e.update(AGENT_OPS_HOME=str(ROOT), AGENT_OPS_DB=str(tmp_path / "ops.db"),
             AGENT_OPS_CLAUDE_PROJECTS=str(tmp_path / "projects"),
             AGENT_OPS_CLAUDE_SESSIONS=str(tmp_path / "sessions"),
             AGENT_OPS_RESOURCES=str(tmp_path / "no-registry.toml"))
    w = tmp_path / "work"
    w.mkdir()
    git(w, "init", "-q", "-b", "main", env=e)
    for k, v in [("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false"),
                 ("core.hooksPath", str(ROOT / "githooks"))]:
        git(w, "config", k, v, env=e)
    running(e, "sess-b", "b")
    make(w, "theirs", session(e, "sess-b", "b/2"))
    theirs = git(w, "rev-parse", "HEAD", env=e).stdout.strip()
    c = subprocess.run([str(ROOT / ".venv/bin/agent-ops"), "consent", theirs, "--repo", str(w)],
                       env=session(e, "sess-a", "a/1"), capture_output=True, text=True)
    assert c.returncode == 1 and "not by this session" in c.stderr, c.stdout + c.stderr
    # The forgery: the pusher names the peer's identity. Still refused (sessionId mismatch).
    c = subprocess.run([str(ROOT / ".venv/bin/agent-ops"), "--owner", "b/2", "consent", theirs, "--repo", str(w)],
                       env=session(e, "sess-a", "a/1"), capture_output=True, text=True)
    assert c.returncode == 1 and "not by this session" in c.stderr, c.stdout + c.stderr
    # Outside any session (no id at all): refused.
    c = subprocess.run([str(ROOT / ".venv/bin/agent-ops"), "--owner", "b/2", "consent", theirs, "--repo", str(w)],
                       env=e, capture_output=True, text=True)
    assert c.returncode == 1 and "no Claude session id" in c.stderr, c.stdout + c.stderr
