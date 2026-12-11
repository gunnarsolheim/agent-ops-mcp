"""A push of the repo running now: found from /proc, named by session; the commit hook and
install-hooks warn (seen: a commit landed in a repo during a peer's push)."""
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agent_ops import install as inst
from agent_ops import pushes

ROOT = Path(__file__).resolve().parent.parent
pytestmark = [pytest.mark.skipif(not Path("/proc/self").exists(), reason="reads /proc"),
              pytest.mark.skipif(not (ROOT / ".venv/bin/python").exists(), reason="hooks run the project venv")]

SLOW_PRE_PUSH = "#!/bin/sh\n# agent-ops-hook pre-push (test stand-in: a slow suite)\nsleep 30\n"


@pytest.mark.parametrize("argv,want", [
    (["git", "push", "origin", "main"], True),
    (["/usr/bin/git", "-C", "/x", "-c", "a=b", "push"], True),
    (["/usr/lib/git-core/git-push", "origin"], True),
    (["/bin/bash", ".githooks/pre-push", "origin", "url"], True),
    (["/bin/bash", "/r/.git/hooks/pre-push.local", "origin"], True),
    (["git", "commit", "-m", "push"], False),
    (["git", "log", "--grep", "push"], False),
    (["pgrep", "-af", "pre-push"], False),          # only a shell's script, or the hook itself, counts
    (["vim", ".githooks/pre-push"], False),
    (["/home/x/r/.git/hooks/pre-push", "origin"], True),
    (["python", "-m", "pytest"], False),
    ([], False),
])
def test_is_push_argv(argv, want):
    assert pushes.is_push_argv(argv) is want


def git(cwd, *args, env, check=True):
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=check, capture_output=True, text=True)


@pytest.fixture
def env(tmp_path, monkeypatch):
    for k in list(os.environ):
        if k.startswith(("CLAUDE", "AGENT_OPS", "GIT_")):
            monkeypatch.delenv(k, raising=False)
    for k, v in dict(AGENT_OPS_HOME=str(ROOT), AGENT_OPS_DB=str(tmp_path / "ops.db"),
                     AGENT_OPS_CLAUDE_PROJECTS=str(tmp_path / "projects"),
                     AGENT_OPS_CLAUDE_SESSIONS=str(tmp_path / "sessions"),
                     AGENT_OPS_RESOURCES=str(tmp_path / "no-registry.toml")).items():
        monkeypatch.setenv(k, v)
    (tmp_path / "sessions").mkdir()
    return dict(os.environ)


@pytest.fixture
def repo(tmp_path, env):
    bare, w, hooks = tmp_path / "origin.git", tmp_path / "work", tmp_path / "hooks"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare), env=env)
    git(tmp_path, "clone", "-q", str(bare), str(w), env=env)
    hooks.mkdir()
    shutil.copy(ROOT / "githooks/prepare-commit-msg", hooks / "prepare-commit-msg")
    for k, v in [("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false"),
                 ("core.hooksPath", str(hooks))]:
        git(w, "config", k, v, env=env)
    (w / "a").write_text("a")
    git(w, "add", "a", env=env)
    git(w, "commit", "-q", "-m", "base", env=env)
    git(w, "push", "-q", "origin", "main", env=env)          # no pre-push yet: fast
    (hooks / "pre-push").write_text(SLOW_PRE_PUSH)
    (hooks / "pre-push").chmod(0o755)
    return w


@pytest.fixture
def pushing(repo, env, tmp_path):
    """A `git push` of `repo` stuck in its pre-push, started by a 'session' whose pid is this
    test process (the registry file is how the push is named)."""
    (tmp_path / "sessions" / f"{os.getpid()}.json").write_text(
        json.dumps({"sessionId": "peer-sid", "name": "peer-48", "pid": os.getpid()}))
    (repo / "b").write_text("b")
    git(repo, "add", "b", env=env)
    git(repo, "commit", "-q", "-m", "b", env=env)
    p = subprocess.Popen(["git", "push", "-q", "origin", "main"], cwd=repo, env=env,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        for _ in range(100):
            if pushes.running_pushes(repo):
                break
            time.sleep(0.1)
        yield p
    finally:
        if p.poll() is None:
            os.killpg(p.pid, 9)
        p.wait()


def test_no_push_running(repo):
    assert pushes.running_pushes(repo) == []


def test_running_push_found_once_and_named(repo, pushing):
    rows = pushes.running_pushes(repo)
    assert len(rows) == 1, rows                               # git push + its hook + sh: one push
    r = rows[0]
    assert r["pid"] == str(pushing.pid) and r["argv"][1:3] == ["push", "-q"]
    assert r["session"] == "peer-48" and r["session_id"] == "peer-sid"
    assert "by peer-48" in pushes.describe(r) and "by you" in pushes.describe(r, "peer-sid")


def test_push_of_another_repo_not_reported(tmp_path, repo, pushing, env):
    other = tmp_path / "other"
    git(tmp_path, "init", "-q", str(other), env=env)
    assert pushes.running_pushes(other) == []
    assert pushes.running_pushes(tmp_path / "not-a-repo") is None


def test_linked_worktree_sees_the_push(tmp_path, repo, pushing, env):
    git(repo, "worktree", "add", "-q", str(tmp_path / "wt"), env=env)
    assert len(pushes.running_pushes(tmp_path / "wt")) == 1


def test_commit_during_push_warns_and_journals(repo, pushing, env):
    (repo / "c").write_text("c")
    git(repo, "add", "c", env=env)
    p = git(repo, "commit", "-q", "-m", "c", env=env)          # never blocks
    assert p.returncode == 0
    assert "WARNING — a push of this repo is running" in p.stderr and "by peer-48" in p.stderr
    j = subprocess.run([sys.executable, "-m", "agent_ops.cli", "journal", "hook-work-commit"],
                       capture_output=True, text=True, env=env, cwd=ROOT)
    assert "WARN commit during a running push" in j.stdout


def test_commit_without_push_is_quiet(repo, env):
    (repo / "c").write_text("c")
    git(repo, "add", "c", env=env)
    assert "push of this repo" not in git(repo, "commit", "-q", "-m", "c", env=env).stderr


def test_install_hooks_warns_and_swaps_atomically(repo, pushing):
    hook = Path(git(repo, "rev-parse", "--git-path", "hooks", env=os.environ).stdout.strip())
    old_inode = (hook / "pre-push").stat().st_ino
    out = inst.install_hooks(repo, home=ROOT)
    assert any(line.startswith("WARNING: a push of this repo is running") and "peer-48" in line for line in out)
    assert any("don't commit into this checkout until it ends" in line for line in out)
    assert (hook / "pre-push").stat().st_ino != old_inode     # a new file; the running hook keeps the old one
    assert not list(hook.glob(".*agent-ops-tmp"))


def test_cli_push_running(repo, pushing, env):
    p = subprocess.run([sys.executable, "-m", "agent_ops.cli", "push-running", str(repo)],
                       capture_output=True, text=True, env=env, cwd=ROOT)
    assert p.returncode == 1 and "PUSH RUNNING: pid" in p.stdout and "Wait until it ends" in p.stdout
    os.killpg(pushing.pid, 9)
    pushing.wait()
    p = subprocess.run([sys.executable, "-m", "agent_ops.cli", "push-running", str(repo), "--wait", "5"],
                       capture_output=True, text=True, env=env, cwd=ROOT)
    assert p.returncode == 0 and p.stdout.startswith("none")


def test_describe_by_you_keeps_the_session_name():
    """A bare "by you" loses who pushed once the line is copied elsewhere."""
    r = {"pid": "1", "argv": ["git", "push"], "age_s": 3, "session_id": "s1", "session": "peer-48"}
    assert "by you (peer-48)" in pushes.describe(r, "s1")
    assert "by peer-48" in pushes.describe(r, "other")
    assert "by you," in pushes.describe(dict(r, session=None), "s1")
