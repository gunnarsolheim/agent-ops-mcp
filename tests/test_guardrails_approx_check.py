"""approx-check: placeholder and unmeasured figures block a peer message; clock times block even with
the escape; absolutes and stale citations only warn."""
import json

import pytest

from agent_ops.guardrails import approx_check
from agent_ops.guardrails._hook import BLOCK, PASS, WARN


def send(text, cwd="."):
    return {"hook_event_name": "PreToolUse", "tool_name": "SendMessage", "cwd": str(cwd),
            "tool_input": {"to": "peer-a", "message": text}}


@pytest.mark.parametrize("text", [
    "the other side committed (5254-ish)",
    "the music set was already ~6.8 MB",
    "All candidates (~70) are in the folder",
    "it is about 14 MB now",
    "roughly 300 files changed",
    "approx. 20 min left",
])
def test_unmeasured_figures_block(text):
    v = approx_check.check(send(text))
    assert v.action == BLOCK and "[approx-ok]" in v.message


@pytest.mark.parametrize("text", [
    "capped since ~16:55 UTC",
    "re-run ≈ 12:35 UTC",
    "it ran around 09:30",
    "started ca. 7:05",
    "capped since ~16:55 UTC [approx-ok]",                 # the escape does not cover a clock time
])
def test_approximate_clock_times_block(text):
    v = approx_check.check(send(text))
    assert v.action == BLOCK and "clock time" in v.message


@pytest.mark.parametrize("text", [
    'Correction: it was not ~70, it is 86 (ls | wc -l).',
    'I wrote "~6.8 MB" earlier; du -cb says 7.91 MB.',
    "the size is 7.91 MB (du -cb)",
    "about 3 of them were stale",                           # no unit: not a measurement
    "the ratio is ≈ 0.4",
    "an estimate, not measured: ~40 files [approx-ok]",
    "it ran at 12:11:48 UTC",
])
def test_measured_quoted_or_excused_pass(text):
    assert approx_check.check(send(text)).action == PASS, text


@pytest.mark.parametrize("text,word", [
    ("every restart flips the switch", "every restart"),
    ("only two scripts restart it", "only two"),
    ("the job never retries", "never retries"),
    ("nothing on the box is named app", "nothing"),
])
def test_absolutes_warn_but_send(text, word):
    v = approx_check.check(send(text))
    assert v.action == WARN and word in v.message


@pytest.mark.parametrize("text", [
    "1 of 4 restarts flipped the switch",
    "not sure whether every restart flips it",
    "nothing is needed from you",
    "never put secrets in chat",                            # an imperative rule
    "every day at 07:40",
])
def test_counted_hedged_or_imperative_absolutes_pass(text):
    assert approx_check.check(send(text)).action == PASS, text


def test_stale_citation_warns_and_a_correct_one_passes(tmp_path):
    lines = ["# State"] + [f"line {i}" for i in range(2, 80)]
    lines[75] = "the retry queue was drained at start"
    (tmp_path / "STATE.md").write_text("\n".join(lines) + "\n")
    ok = 'it still says "the retry queue was drained" (`STATE.md` L76)'
    assert approx_check.check(send(ok, tmp_path)).action == PASS
    far = 'it still says "the retry queue was drained" (`STATE.md` L20)'
    v = approx_check.check(send(far, tmp_path))
    assert v.action == WARN and "not near L20" in v.message
    gone = 'it still says "the cache is always warm" (`STATE.md` L76)'
    v = approx_check.check(send(gone, tmp_path))
    assert v.action == WARN and "is not in STATE.md" in v.message


def test_only_pretooluse_is_checked():
    assert approx_check.check({"hook_event_name": "Stop", "last_assistant_message": "~70"}).action == PASS


def test_cli(run_hook):
    rc, out, err = run_hook("approx-check", send("about 14 MB"))
    assert rc == 2 and "about 14 MB" in err
    rc, out, err = run_hook("approx-check", send("every restart flips it"))
    assert rc == 0 and "every restart" in json.loads(out)["hookSpecificOutput"]["additionalContext"]
    assert run_hook("approx-check", send("7.91 MB measured")) == (0, "", "")
