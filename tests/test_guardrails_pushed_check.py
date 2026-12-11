"""pushed-check: "pushed" in a peer message must hold for the named commits, or for this session's own
stamped commits when none is named."""
from conftest import short_hash

from agent_ops.guardrails import pushed_check
from agent_ops.guardrails._hook import BLOCK, PASS

SID = "11111111-2222-3333-4444-555555555555"


def send(text, cwd, sid=SID):
    return {"hook_event_name": "PreToolUse", "tool_name": "SendMessage", "cwd": str(cwd), "session_id": sid,
            "tool_input": {"to": "peer-a", "message": text}}


def test_named_commit_not_on_a_remote_branch_blocks(repo):
    sha = short_hash(repo.commit("local only"))
    v = pushed_check.check(send(f"Pushed {sha}, go ahead.", repo.path))
    assert v.action == BLOCK and sha in v.message


def test_named_commit_on_the_remote_passes(repo):
    sha = short_hash(repo.commit("shipped"))
    repo.git("push", "-q")
    assert pushed_check.check(send(f"Pushed {sha}, go ahead.", repo.path)).action == PASS


def test_without_a_hash_this_sessions_stamped_commits_count(repo):
    repo.git("commit", "-q", "--allow-empty", "-m", f"mine\n\nAgent-Session: {SID} me/1")
    v = pushed_check.check(send("All pushed.", repo.path))
    assert v.action == BLOCK and "1 of this session's commits" in v.message
    # another session's unpushed commit is not this message's claim
    assert pushed_check.check(send("All pushed.", repo.path, sid="99999999-0000-0000-0000-000000000000")).action == PASS
    repo.git("push", "-q")
    assert pushed_check.check(send("All pushed.", repo.path)).action == PASS


def test_negations_and_other_words_pass(repo):
    sha = short_hash(repo.commit("local only"))
    for text in (f"{sha} is committed, not pushed yet.", f"{sha} unpushed", f"the push failed for {sha}",
                 f"{sha}: push was refused", f"{sha} not yet pushed", f"pushing {sha} now",
                 f"Pushed {sha} [nopushcheck]"):
        assert pushed_check.check(send(text, repo.path)).action == PASS, text


def test_not_a_repo_fails_open(git_env, tmp_path):
    d = tmp_path / "plain"
    d.mkdir()
    assert pushed_check.check(send("pushed abc1234", d)).action == PASS


def test_cli(run_hook, repo):
    sha = short_hash(repo.commit("local only"))
    rc, out, err = run_hook("pushed-check", send(f"pushed {sha}", repo.path))
    assert rc == 2 and "remote-tracking" in err
    assert run_hook("pushed-check", send("committed, not pushed", repo.path)) == (0, "", "")
