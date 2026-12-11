"""`agent-ops hooks` lists every guardrail; `agent-ops hook` fails open on bad input and on its own
crash, and refuses an unknown name as a usage error."""
import pytest

from agent_ops import cli
from agent_ops.guardrails import HOOKS


def test_hooks_lists_each_hook_on_one_line(capsys):
    assert cli.main(["hooks"]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == len(HOOKS)
    for name, line in zip(HOOKS, lines):
        assert line.split()[0] == name


def test_every_registered_hook_loads_and_has_check_and_main():
    for h in HOOKS.values():
        mod = h.load()
        assert callable(mod.check) and callable(mod.main) and mod.NAME == h.name


@pytest.mark.parametrize("name", sorted(HOOKS))
def test_bad_json_and_empty_input_fail_open(run_hook, name):
    assert run_hook(name, "not json") == (0, "", "")
    assert run_hook(name, "") == (0, "", "")
    assert run_hook(name, "[1, 2]") == (0, "", "")


def test_a_crash_fails_open_and_says_skipped(run_hook, monkeypatch):
    from agent_ops.guardrails import bash_guard

    def boom(cmd, data):
        raise RuntimeError("bug")

    monkeypatch.setattr(bash_guard, "BLOCK_RULES", [boom])
    rc, out, err = run_hook("bash-guard", {"tool_name": "Bash", "tool_input": {"command": "ls"}})
    assert rc == 0 and out == "" and "bash-guard: skipped (bug)" in err


def test_unknown_hook_is_a_usage_error(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["hook", "no-such-hook"])
    assert e.value.code == cli.EX_USAGE
