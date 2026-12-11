"""pull-before-push: a reply that hands over `git pull` while the pulled repo has unpushed commits
blocks; pushed, held or escaped work passes."""
from agent_ops.guardrails import pull_before_push
from agent_ops.guardrails._hook import BLOCK, PASS


def stop(text, cwd, **extra):
    return {"hook_event_name": "Stop", "cwd": str(cwd), "last_assistant_message": text, **extra}


PULL = "On the server:\n\n    sudo git -C /srv/app pull\n    sudo systemctl restart app\n"


def test_pull_with_unpushed_commits_blocks(repo):
    repo.commit("not pushed yet")
    v = pull_before_push.check(stop(PULL, repo.path))
    assert v.action == BLOCK and "work has 1 commit(s) not on origin/main" in v.message


def test_pull_after_push_passes(repo):
    repo.commit("pushed")
    repo.git("push", "-q")
    assert pull_before_push.check(stop(PULL, repo.path)).action == PASS


def test_deploy_dir_on_the_pull_line_maps_to_the_repo_of_that_name(repo, git_env, tmp_path):
    repo.commit("not pushed yet")
    (git_env / "roots" / "app").symlink_to(repo.path)            # ~/src/app is the local repo of /srv/app
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    v = pull_before_push.check(stop("    cd /srv/app && git pull\n", elsewhere))
    assert v.action == BLOCK and "1 commit(s)" in v.message


def test_held_commits_do_not_count(repo):
    sha = repo.commit("waiting for a go")
    from agent_ops.lib import AgentOps
    ops = AgentOps()
    ops._conn.execute("insert into holds (sha, sid, owner, at) values (?, 's', 'o', 'now')", (sha,))
    ops._conn.commit()
    ops.close()
    assert pull_before_push.check(stop(PULL, repo.path)).action == PASS


def test_no_pull_line_escape_and_stop_hook_active_pass(repo):
    repo.commit("not pushed yet")
    assert pull_before_push.check(stop("Committed; say push when ready.", repo.path)).action == PASS
    assert pull_before_push.check(stop(PULL + "\n[pull-ok] the local commit is an experiment", repo.path)).action == PASS
    assert pull_before_push.check(stop(PULL, repo.path, stop_hook_active=True)).action == PASS


def test_no_upstream_fails_open(git_env, tmp_path):
    import subprocess
    d = tmp_path / "solo"
    subprocess.run(["git", "init", "-q", str(d)], check=True)
    assert pull_before_push.check(stop(PULL, d)).action == PASS


def test_cli(run_hook, repo):
    repo.commit("not pushed yet")
    rc, out, err = run_hook("pull-before-push", stop(PULL, repo.path))
    assert rc == 2 and "git pull" in err
    assert run_hook("pull-before-push", stop("nothing to pull", repo.path)) == (0, "", "")
