"""hash-check: hashes in a reply or peer message must exist in a repo; checksums, UUIDs, paths and
words do not count; a repo that cannot answer never blocks."""
import json

from conftest import short_hash

from agent_ops.guardrails import hash_check
from agent_ops.guardrails._hook import BLOCK, PASS

BOGUS = "5d1bdc7"


def stop(text, cwd, **extra):
    return {"hook_event_name": "Stop", "cwd": str(cwd), "last_assistant_message": text, **extra}


def send(text, cwd):
    return {"hook_event_name": "PreToolUse", "tool_name": "SendMessage", "cwd": str(cwd),
            "tool_input": {"to": "peer-a", "message": text}}


def test_tokens_skip_non_hashes():
    text = ("uuid 0e1f2a3b-4c5d-6e7f-8a9b-0c1d2e3f4a5b, colour #a1b2c3d, path /x/abc1234/y, "
            "sha256:abcdef12, deadbee, 1234567, docker@ab12cd34, word cafe123x, real 9f8e7d6")
    assert hash_check.tokens(text) == ["9f8e7d6"]


def test_checksum_named_as_such_is_skipped_but_not_after_other_words():
    assert hash_check.tokens("sha256 starts `91f79484`") == []
    assert hash_check.tokens("sha256 of the PDF: 91f79484") == []
    assert hash_check.tokens("sha256 ok and deployed 8ad8023d") == ["8ad8023d"]


def test_stop_reply_with_unknown_hash_blocks(repo):
    v = hash_check.check(stop(f"Committed as {BOGUS}.", repo.path))
    assert v.action == BLOCK and BOGUS in v.message and "the reply" in v.message


def test_stop_reply_with_real_short_and_full_hash_passes(repo):
    sha = repo.git("rev-parse", "HEAD")
    assert hash_check.check(stop(f"Committed as {short_hash(sha)} ({sha}).", repo.path)).action == PASS


def test_hash_found_in_a_scan_root_repo_passes(repo, git_env, tmp_path_factory):
    other = tmp_path_factory.mktemp("elsewhere")
    from conftest import _Repo
    r2 = _Repo(other)
    sha = short_hash(r2.commit("only in the other repo"))
    assert hash_check.check(stop(f"see {sha}", repo.path)).action == BLOCK
    (git_env / "roots" / "linked").symlink_to(r2.path)
    assert hash_check.check(stop(f"see {sha}", repo.path)).action == PASS


def test_transcript_is_read_after_the_last_typed_user_message(repo, tmp_path):
    t = tmp_path / "t.jsonl"
    rows = [
        {"type": "assistant", "message": {"content": [{"type": "text", "text": f"old {BOGUS}"}]}},
        {"type": "user", "message": {"content": "next question"}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "nothing hashy"}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "content": "x"}]}},
    ]
    t.write_text("\n".join(json.dumps(r) for r in rows))
    d = {"hook_event_name": "Stop", "cwd": str(repo.path), "transcript_path": str(t)}
    assert hash_check.check(d).action == PASS
    rows.append({"type": "assistant", "message": {"content": [{"type": "text", "text": f"made {BOGUS}"}]}})
    t.write_text("\n".join(json.dumps(r) for r in rows))
    assert hash_check.check(d).action == BLOCK


def test_stop_hook_active_and_escape_pass(repo):
    assert hash_check.check(stop(BOGUS, repo.path, stop_hook_active=True)).action == PASS
    assert hash_check.check(stop(f"{BOGUS} is from an unfetched fork [nohash]", repo.path)).action == PASS


def test_peer_message_blocks_before_send(repo):
    v = hash_check.check(send(f"fixed in {BOGUS}", repo.path))
    assert v.action == BLOCK and "the message to peer-a" in v.message


def test_fails_open_when_no_repo_answers(git_env, tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert hash_check.check(stop(f"Committed as {BOGUS}.", plain)).action == PASS


def test_a_broken_repo_is_skipped_not_believed(repo, tmp_path):
    broken = tmp_path / "broken"
    (broken / ".git").mkdir(parents=True)                     # git fails here: prints nothing
    assert hash_check.missing([BOGUS], [str(broken), str(repo.path)]) == [BOGUS]


def test_cli(run_hook, repo):
    rc, out, err = run_hook("hash-check", stop(f"Committed as {BOGUS}.", repo.path))
    assert rc == 2 and BOGUS in err
    assert run_hook("hash-check", stop("no hashes here", repo.path)) == (0, "", "")
