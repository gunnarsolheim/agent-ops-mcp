"""commit-alone: a git commit chained with work commands is refused; git, filters and heredoc message
bodies are not work."""
import pytest

from agent_ops.guardrails import commit_alone
from agent_ops.guardrails._hook import BLOCK, PASS


def payload(cmd):
    return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": cmd}}


@pytest.mark.parametrize("cmd,named", [
    ("python3 edit.py && git add -- a.md && git commit -m x", "python3 edit.py"),
    ("make render; curl -T out.pdf https://share.example/ && git commit -qm 'x'", "make render"),
    ("git commit -m x && ./deploy.sh", "./deploy.sh"),
    ("sed -i s/a/b/ f.md; git -C /r commit -am x", "sed -i s/a/b/ f.md"),
])
def test_commit_with_work_is_blocked(cmd, named):
    v = commit_alone.check(payload(cmd))
    assert v.action == BLOCK
    assert named in v.message and "WHOLE COMMAND NOT RUN" in v.message


@pytest.mark.parametrize("cmd", [
    "git add -- a.md && git commit -m 'x' && git log -1 --oneline | cat",
    "cd /r && git commit -F - <<'EOF'\nsubject\n\nran python3 build.py and ./deploy.sh before this\nEOF",
    "MSG=done git commit -m \"$MSG\" && echo ok",
    "git commit -m x | tail -1 && git status --short | wc -l",
    "python3 build.py && ./deploy.sh",                         # no commit at all
    'echo "then: python3 x.py && git commit"',                  # prose: echo is allowed, so the line passes
])
def test_commit_alone_or_no_commit_passes(cmd):
    assert commit_alone.check(payload(cmd)).action == PASS, cmd


def test_other_tool_passes():
    assert commit_alone.check({"tool_name": "Edit", "tool_input": {"command": "x && git commit"}}).action == PASS


def test_cli(run_hook):
    rc, out, err = run_hook("commit-alone", payload("pytest -q && git commit -m x"))
    assert rc == 2 and "pytest -q" in err
    assert run_hook("commit-alone", payload("git commit -m x")) == (0, "", "")
