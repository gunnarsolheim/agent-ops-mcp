"""unpushed-notice: one systemMessage per (repo, HEAD) with unpushed commits; silent otherwise."""
import json

from agent_ops.guardrails import unpushed_notice
from agent_ops.guardrails._hook import NOTIFY, PASS


def stop(cwd):
    return {"hook_event_name": "Stop", "cwd": str(cwd)}


def test_notifies_once_per_head(repo, tmp_path):
    st = tmp_path / "state"
    repo.commit("local")
    v = unpushed_notice.check(stop(repo.path), state=st)
    assert v.action == NOTIFY and "work has 1 commit(s) not on origin/main" in v.message
    assert unpushed_notice.check(stop(repo.path), state=st).action == PASS      # same HEAD: quiet
    repo.commit("another")
    assert "2 commit(s)" in unpushed_notice.check(stop(repo.path), state=st).message


def test_quiet_when_pushed_not_a_repo_or_no_upstream(repo, tmp_path):
    assert unpushed_notice.check(stop(repo.path), state=tmp_path / "s").action == PASS
    plain = tmp_path / "plain"
    plain.mkdir()
    assert unpushed_notice.check(stop(plain), state=tmp_path / "s").action == PASS
    assert unpushed_notice.check({}, state=tmp_path / "s").action == PASS


def test_held_commits_are_not_counted(repo, tmp_path):
    a = repo.commit("held")
    from agent_ops.lib import AgentOps
    ops = AgentOps()
    ops._conn.execute("insert into holds (sha, sid, owner, at) values (?, 's', 'o', 'now')", (a,))
    ops._conn.commit()
    ops.close()
    assert unpushed_notice.check(stop(repo.path), state=tmp_path / "s").action == PASS
    repo.commit("not held")
    v = unpushed_notice.check(stop(repo.path), state=tmp_path / "s")
    assert "1 commit(s)" in v.message and "plus 1 held" in v.message


def test_cli_prints_a_system_message(run_hook, repo):
    repo.commit("local")
    rc, out, err = run_hook("unpushed-notice", stop(repo.path))
    assert rc == 0 and err == ""
    assert "Unpushed: work has 1 commit(s)" in json.loads(out)["systemMessage"]
    assert run_hook("unpushed-notice", stop(repo.path)) == (0, "", "")
