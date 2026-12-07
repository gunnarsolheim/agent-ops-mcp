"""`agent-ops sessions` (2026-10-13): running sessions from Claude Code's registry, messages from
transcripts. The cases are the ones the WSL prototype got wrong first: messages quoted in tool
output counted as received, one message counted three times (queued, attachment, user turn), a
socket address instead of a name, and a /clear that hid the earlier transcript."""
import json
import os
import re
import time

import pytest

from agent_ops.lib import AgentOps
from agent_ops.sessions import collect, last_said, messages, overview, registry, running, transcripts

NOW = time.time()


def iso(sec_ago):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(NOW - sec_ago))


def incoming(sender, body, sec_ago, kind):
    msg = f'<cross-session-message from="uds:/tmp/s/9.sock" from-name="{sender}" from-mode="x">\n{body}'
    if kind == "queue":
        return {"type": "queue-operation", "operation": "enqueue", "timestamp": iso(sec_ago), "content": msg}
    if kind == "attachment":
        return {"type": "attachment", "timestamp": iso(sec_ago), "attachment": {"type": "queued_command", "prompt": msg}}
    return {"type": "user", "timestamp": iso(sec_ago), "message": {"content": [{"type": "text", "text": msg}]}}


def send(to, sec_ago):
    return {"type": "assistant", "timestamp": iso(sec_ago), "message": {"content": [
        {"type": "tool_use", "name": "SendMessage", "input": {"to": to, "message": "hi"}}]}}


def write(path, rows, head=()):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in [*head, *rows]))
    return path


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A fake host: /proc with pids 100 and 200 running, a registry, a projects dir."""
    proc, sess, proj = tmp_path / "proc", tmp_path / "sessions", tmp_path / "projects"
    for pid, start in (("100", "5000"), ("200", "6000")):
        (proc / pid).mkdir(parents=True)
        (proc / pid / "stat").write_text(f"{pid} (claude) S " + " ".join(["0"] * 18) + f" {start} 0\n")
    sess.mkdir()
    monkeypatch.setenv("AGENT_OPS_PROC", str(proc))
    monkeypatch.setenv("AGENT_OPS_CLAUDE_SESSIONS", str(sess))
    monkeypatch.setenv("AGENT_OPS_CLAUDE_PROJECTS", str(proj))
    monkeypatch.setenv("AGENT_OPS_DB", str(tmp_path / "ops.db"))

    def register(pid, name, sid, cwd, start, started_ago=7200, sock=None, **extra):
        (sess / f"{pid}.json").write_text(json.dumps({**extra, 
            "pid": int(pid), "name": name, "sessionId": sid, "cwd": cwd, "procStart": start,
            "startedAt": (NOW - started_ago) * 1000, "kind": "interactive", "status": extra.get("status", "idle"),
            "messagingSocketPath": sock or f"/tmp/s/{pid}.sock"}))
    return tmp_path, proj, register


def test_only_running_sessions_with_matching_start_are_listed(box):
    _, _, register = box
    register("100", "repo-a1", "s1", "/w/a", "5000")
    register("200", "repo-b2", "s2", "/w/b", "9999")      # pid reused: start differs
    register("300", "repo-c3", "s3", "/w/c", "1")         # not running
    assert [d["name"] for d in running(registry())] == ["repo-a1"]


def test_a_message_seen_three_ways_counts_once_and_tool_output_never(box):
    tmp, proj, _ = box
    rows = [incoming("peer-x", "push ok?", 60, k) for k in ("queue", "attachment", "user")]
    rows.append({"type": "user", "timestamp": iso(50), "message": {"content": [{"type": "tool_result", "content":
                 '<cross-session-message from="u" from-name="quoted-z" from-mode="x">old'}]}})
    rows += [send("peer-x", 40), send("uds:/tmp/s/200.sock", 30), send("old-one", 999999)]
    f = write(proj / "-w-a" / "s1.jsonl", rows)
    sent, got = messages([f], NOW - 3600, {"/tmp/s/200.sock": "repo-b2"})
    assert got == {"peer-x": 1}
    assert sent == {"peer-x": 1, "repo-b2": 1}


def test_clear_chain_is_followed_back_but_not_into_a_running_peer(box):
    tmp, proj, register = box
    register("100", "repo-a1", "new", "/w/a", "5000", started_ago=7200)
    register("200", "repo-a2", "peer", "/w/a", "6000", started_ago=7000)
    d = proj / "-w-a"
    write(d / "old.jsonl", [send("x", 6000), send("y", 3000)])                      # before /clear
    write(d / "peer.jsonl", [send("z", 2000)])                                     # running peer's file, ends later
    write(d / "new.jsonl", [send("w", 1000)],
          head=[{"type": "attachment", "attachment": {"hookName": "SessionStart:clear"}}])
    write(d / "ancient.jsonl", [send("q", 90000)])                                 # before the pid started
    os.utime(d / "ancient.jsonl", (NOW - 90000, NOW - 90000))
    regs = running(registry())
    me = next(r for r in regs if r["name"] == "repo-a1")
    chain = transcripts(me, {"peer"})
    assert [p.stem for p in chain] == ["new", "old"]


def test_overview_lists_claims_and_flags_ones_held_by_gone_sessions(box, capsys):
    tmp, proj, register = box
    register("100", "repo-a1", "s1", str(tmp), "5000")
    write(proj / ("-" + str(tmp).strip("/").replace("/", "-").replace("_", "-")) / "s1.jsonl", [])
    ops = AgentOps()
    ops.claim("tia-bench", "repo-a1/100", why="compile", until="+10m")
    ops.claim("net", "ghost-9/4242", why="left", until="+10m")
    ops.claim("tv", "dev", why="pinned")
    out = "\n".join(overview(ops, hours=1))
    ops.close()
    assert "repo-a1" in out and "claims: tia-bench (until" in out
    assert "not running (pid 4242): net" in out
    assert "claims held by dev (not a session): tv" in out


def test_clear_chain_reaches_a_resumed_transcript_with_a_late_marker(box):
    """Live miss on 2026-10-13: the SessionStart:clear marker sat at line 46 (after mode, snapshots and
    the /clear command record) and the previous transcript had begun the day before the pid started
    (a resumed session). Both must still chain."""
    tmp, proj, register = box
    register("100", "repo-a1", "new", "/w/a", "5000", started_ago=7200)
    d = proj / "-w-a"
    write(d / "old.jsonl", [send("x", 90000), send("y", 60)])          # began before the pid, ended just before /clear
    filler = [{"type": "file-history-snapshot", "snapshot": {}} for _ in range(40)]
    write(d / "new.jsonl", [send("w", 30)],
          head=[*filler, {"type": "attachment", "attachment": {"hookName": "SessionStart:clear"}}])
    me = next(r for r in running(registry()) if r["name"] == "repo-a1")
    assert [p.stem for p in transcripts(me, set())] == ["new", "old"]


def said(text, sec_ago, sidechain=False, kinds=("text",)):
    blocks = [{"type": "thinking", "thinking": "hidden"} if k == "thinking" else
              {"type": "tool_use", "name": "Bash", "input": {}} if k == "tool_use" else
              {"type": "text", "text": text} for k in kinds]
    return {"type": "assistant", "timestamp": iso(sec_ago), "isSidechain": sidechain,
            "message": {"content": blocks}}


def test_last_said_is_the_first_line_of_the_last_main_thread_reply(tmp_path):
    """Thinking and tool calls after the reply are skipped, a subagent's (sidechain) text never wins,
    and a user turn quoting "assistant"/"text" is not a reply."""
    f = write(tmp_path / "t.jsonl", [
        said("old reply", 300),
        said("\n\n  Pushed both commits.\nDetails follow.", 200),
        said("", 150, kinds=("thinking", "tool_use")),
        said("subagent chatter", 100, sidechain=True),
        {"type": "user", "timestamp": iso(50), "message": {"content": '"assistant" "text" quoted'}},
    ])
    text, at = last_said(f)
    assert text == "Pushed both commits."
    assert abs(at - (NOW - 200)) < 2
    assert last_said(tmp_path / "missing.jsonl") == (None, None)
    assert last_said(write(tmp_path / "none.jsonl", [send("x", 10)])) == (None, None)


def test_waiting_session_shows_what_it_waits_for_and_counts_as_waiting_on_you(box):
    tmp, proj, register = box
    register("100", "repo-a1", "s1", str(tmp), "5000", status="waiting", waitingFor="input needed",
             statusUpdatedAt=(NOW - 120) * 1000)
    register("200", "repo-b2", "s2", str(tmp), "6000", status="busy")
    d = proj / ("-" + str(tmp).strip("/").replace("/", "-").replace("_", "-"))
    write(d / "s1.jsonl", [said("Which host should I deploy to?", 130)])
    write(d / "s2.jsonl", [])
    ops = AgentOps()
    out = "\n".join(overview(ops, hours=1))
    data = collect(ops, hours=1)
    ops.close()
    assert "waiting on you: 1 of 2 (repo-a1)" in out
    # ages are relative to NOW (module import), which the full suite leaves a minute or more behind
    assert re.search(r"WAITING: input needed \d+m", out)
    assert re.search(r"last: Which host should I deploy to\? \(\d+m ago\)", out)
    a1 = next(s for s in data["sessions"] if s["name"] == "repo-a1")
    assert a1["waitingFor"] == "input needed" and a1["lastSaid"] == "Which host should I deploy to?"
    json.dumps(data)        # the --json output must serialise


def test_a_send_refused_by_a_hook_is_not_counted(tmp_path):
    """Live miss on 2026-11-13: infra-d4's 3 SendMessage calls refused by approx_check (PreToolUse) were
    counted as sent (dash-aa×11 for 10 delivered). The refusal is a tool_result with is_error: true."""
    def call(tid, to, sec_ago):
        return {"type": "assistant", "timestamp": iso(sec_ago), "message": {"content": [
            {"type": "tool_use", "id": tid, "name": "SendMessage", "input": {"to": to, "message": "x"}}]}}

    def result(tid, err, sec_ago):
        return {"type": "user", "timestamp": iso(sec_ago), "message": {"content": [
            {"type": "tool_result", "tool_use_id": tid, "is_error": err,
             "content": "PreToolUse:SendMessage hook error: refused" if err else '{"success":true}'}]}}
    f = write(tmp_path / "t.jsonl", [call("t1", "peer-x", 50), result("t1", True, 49),
                                     call("t2", "peer-x", 40), result("t2", False, 39),
                                     call("t3", "peer-y", 30), result("t3", False, 29)])
    sent, _ = messages([f], NOW - 3600, {})
    assert sent == {"peer-x": 1, "peer-y": 1}
