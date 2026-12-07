import sys
import time

import pytest

from agent_ops.checks import OUTPUT_TAIL_CHARS, load_registry
from agent_ops.lib import AgentOps, AgentOpsError

PY = sys.executable


def _registry(tmp_path, body: str):
    path = tmp_path / "checks.toml"
    path.write_text(body)
    return path


@pytest.fixture
def make_ops(tmp_path):
    opened = []

    def make(body: str):
        ops = AgentOps(tmp_path / "test.db", checks_path=_registry(tmp_path, body))
        opened.append(ops)
        return ops

    yield make
    for ops in opened:
        ops.close()


def test_ok_and_fail_are_the_command_exit_status(make_ops):
    ops = make_ops(f'''
[checks.up]
command = ["{PY}", "-c", "print('alive')"]
[checks.down]
command = ["{PY}", "-c", "import sys; print('nope'); sys.exit(4)"]
''')
    up = ops.check("up", "sess-a")
    assert (up.state, up.exit_code, up.output) == ("OK", 0, "alive")
    down = ops.check("down", "sess-a")
    assert (down.state, down.exit_code, down.output) == ("FAIL", 4, "nope")


def test_timeout_is_unknown_and_kills_grandchildren(make_ops):
    """A hung check must come back UNKNOWN within its timeout — including
    when the command forked a child that holds the output pipe open."""
    ops = make_ops('''
[checks.hang]
command = ["sh", "-c", "sleep 30 & sleep 30"]
timeout = 0.5
''')
    t0 = time.monotonic()
    res = ops.check("hang", "sess-a")
    assert res.state == "UNKNOWN"
    assert res.exit_code is None
    assert "no answer within 0.5s" in res.reason
    assert time.monotonic() - t0 < 5


def test_missing_binary_is_unknown_not_fail(make_ops):
    ops = make_ops('''
[checks.ghost]
command = ["/nonexistent/agent-ops-probe"]
''')
    res = ops.check("ghost", "sess-a")
    assert res.state == "UNKNOWN"
    assert "could not start" in res.reason


def test_killed_by_signal_is_unknown(make_ops):
    ops = make_ops('''
[checks.selfkill]
command = ["sh", "-c", "kill -9 $$"]
''')
    assert ops.check("selfkill", "sess-a").state == "UNKNOWN"


def test_every_call_runs_the_command_again(make_ops, tmp_path):
    """Nothing is cached: flip what the command sees between two calls and
    the second answer must follow it."""
    flag = tmp_path / "healthy"
    flag.write_text("")
    ops = make_ops(f'''
[checks.flag]
command = ["test", "-e", "{flag}"]
''')
    first = ops.check("flag", "sess-a")
    flag.unlink()
    second = ops.check("flag", "sess-a")
    assert (first.state, second.state) == ("OK", "FAIL")
    assert second.checked_at > first.checked_at


def test_registry_edit_applies_without_restart(make_ops, tmp_path):
    ops = make_ops('[checks.a]\ncommand = ["true"]\n')
    assert [c.name for c in ops.list_checks()] == ["a"]
    (tmp_path / "checks.toml").write_text('[checks.b]\ncommand = ["true"]\n')
    assert [c.name for c in ops.list_checks()] == ["b"]


def test_unknown_check_refuses_and_names_the_known_ones(make_ops):
    ops = make_ops('[checks.real]\ncommand = ["true"]\n')
    with pytest.raises(AgentOpsError, match="no check named 'nope'.*known: real"):
        ops.check("nope", "sess-a")


def test_caller_cannot_supply_a_command(make_ops):
    """The API takes a name only; a name that looks like a command is just
    an invalid name."""
    ops = make_ops('[checks.real]\ncommand = ["true"]\n')
    with pytest.raises(AgentOpsError):
        ops.check("true; rm -rf /", "sess-a")


def test_string_command_runs_without_a_shell(make_ops, tmp_path):
    marker = tmp_path / "should-not-exist"
    ops = make_ops(f'''
[checks.nosh]
command = "echo hi; touch {marker}"
''')
    res = ops.check("nosh", "sess-a")
    assert res.state == "OK"
    assert res.output == f"hi; touch {marker}"  # echo got the rest as arguments
    assert not marker.exists()


@pytest.mark.parametrize("body, msg", [
    ('[checks.x]\n', "command must be"),
    ('[checks.x]\ncommand = []\n', "command is empty"),
    ('[checks.x]\ncommand = ["true"]\ntimeout = 0\n', "timeout"),
    ('[checks.x]\ncommand = ["true"]\ntimeout = true\n', "timeout"),
    ('[checks."bad name"]\ncommand = ["true"]\n', "name must be"),
    ('[checks.x\n', "cannot read"),
])
def test_malformed_registry_refuses_whole(make_ops, body, msg):
    ops = make_ops(body)
    with pytest.raises(AgentOpsError, match=msg):
        ops.list_checks()


def test_missing_registry_is_empty(tmp_path):
    assert load_registry(tmp_path / "absent.toml") == {}


def test_result_is_journaled_as_history(make_ops):
    ops = make_ops(f'[checks.up]\ncommand = ["{PY}", "-c", "pass"]\n')
    ops.check("up", "sess-a")
    ops.check("up", "sess-b")
    entries = ops.journal("check-up")
    assert [e["owner"] for e in entries] == ["sess-a", "sess-b"]
    assert all(e["note"].startswith("OK, exit 0") for e in entries)


def test_output_is_tail_truncated(make_ops):
    ops = make_ops(f'''
[checks.chatty]
command = ["{PY}", "-c", "print('x' * 10000 + 'END')"]
''')
    res = ops.check("chatty", "sess-a")
    assert res.output.endswith("END")
    assert len(res.output) == OUTPUT_TAIL_CHARS + 1  # plus the leading ellipsis


def test_unknown_exit_codes_read_as_unknown_not_fail(make_ops):
    """A script's own "can't tell" exit (here 2) and ssh's 255 for an
    unreachable host are no answer, not a failure."""
    ops = make_ops(f'''
[checks.script]
command = ["{PY}", "-c", "import sys; print('no decision log'); sys.exit(2)"]
unknown_exit_codes = [2, 255]
[checks.unreachable]
command = ["{PY}", "-c", "import sys; sys.exit(255)"]
unknown_exit_codes = [2, 255]
[checks.real-fail]
command = ["{PY}", "-c", "import sys; sys.exit(1)"]
unknown_exit_codes = [2, 255]
''')
    script = ops.check("script", "sess-a")
    assert (script.state, script.exit_code, script.output) == ("UNKNOWN", 2, "no decision log")
    assert "listed as no-answer" in script.reason
    assert ops.check("unreachable", "sess-a").state == "UNKNOWN"
    assert ops.check("real-fail", "sess-a").state == "FAIL"


@pytest.mark.parametrize("codes", ["[0]", "[256]", '["2"]', "[true]", "2"])
def test_unknown_exit_codes_validated(make_ops, codes):
    ops = make_ops(f'[checks.x]\ncommand = ["true"]\nunknown_exit_codes = {codes}\n')
    with pytest.raises(AgentOpsError, match="unknown_exit_codes"):
        ops.list_checks()


# --- checks with one argument (2026-09-30, WSL suggestion 4) ---------------------------------

ECHO = f'["{PY}", "-c", "import sys; print(repr(sys.argv[1:])); sys.exit(sys.argv[1] == \'marked\')", "{{arg}}"]'


def test_an_allow_listed_argument_fills_arg_as_one_argv_element(make_ops):
    ops = make_ops(f'''
[checks.mark]
command = {ECHO}
args = ["prgDcDcConv_A", "marked", "a b; rm -rf /"]
''')
    ok = ops.check("mark", "sess-a", "prgDcDcConv_A")
    assert ok.state == "OK" and ok.output == "['prgDcDcConv_A']" and ok.name == "mark(prgDcDcConv_A)"
    assert ops.check("mark", "sess-a", "marked").state == "FAIL"
    odd = ops.check("mark", "sess-a", "a b; rm -rf /")          # listed by the operator: passed whole, no shell
    assert odd.output == "['a b; rm -rf /']"
    assert "arg=prgDcDcConv_A" in "\n".join(e["note"] for e in ops.journal("check-mark"))


def test_an_argument_outside_the_allow_list_is_refused_before_running(make_ops, tmp_path):
    marker = tmp_path / "ran"
    ops = make_ops(f'''
[checks.mark]
command = ["{PY}", "-c", "open(r'{marker}', 'w')", "{{arg}}"]
args = ["a"]
''')
    for bad in ("b", "-a", "", "a\\n"):
        with pytest.raises(AgentOpsError):
            ops.check("mark", "sess-a", bad)
    assert not marker.exists()


def test_a_pattern_must_match_fully(make_ops):
    ops = make_ops(f'''
[checks.fits]
command = {ECHO}
arg_pattern = "[0-9]{{1,5}}[MG]"
''')
    assert ops.check("fits", "sess-a", "1200M").state == "OK"
    for bad in ("1200M; x", "M", "99999999G"):
        with pytest.raises(AgentOpsError, match="not allowed"):
            ops.check("fits", "sess-a", bad)


def test_argument_required_when_declared_and_refused_when_not(make_ops):
    ops = make_ops(f'''
[checks.mark]
command = {ECHO}
args = ["a"]
[checks.plain]
command = ["{PY}", "-c", "pass"]
''')
    with pytest.raises(AgentOpsError, match="needs an argument, one of: a"):
        ops.check("mark", "sess-a")
    with pytest.raises(AgentOpsError, match="takes no argument"):
        ops.check("plain", "sess-a", "a")


@pytest.mark.parametrize("entry, err", [
    ('command = ["x"]\nargs = ["a"]', "no {arg} element"),
    ('command = ["x", "{arg}"]', "no args/arg_pattern"),
    ('command = ["x", "{arg}"]\narg_pattern = "("', "not a valid regex"),
    ('command = ["x", "{arg}"]\nargs = []', "non-empty list"),
])
def test_a_bad_arg_entry_is_a_config_error(tmp_path, entry, err):
    from agent_ops.checks import CheckConfigError
    with pytest.raises(CheckConfigError, match=err):
        load_registry(_registry(tmp_path, f"[checks.c]\n{entry}\n"))


def test_an_embedded_placeholder_gets_a_clear_message(tmp_path):
    """WSL test: '--block={arg}' was refused with 'the command has no {arg} element'."""
    from agent_ops.checks import CheckConfigError
    with pytest.raises(CheckConfigError, match=r"whole argv element.*--block=\{arg\}"):
        load_registry(_registry(tmp_path, '[checks.c]\ncommand = ["x", "--block={arg}"]\nargs = ["a"]\n'))


def test_a_refused_argument_is_journaled(make_ops):
    """A probing agent leaves a trace, like a refused claim does."""
    ops = make_ops(f'''
[checks.mark]
command = ["{PY}", "-c", "pass", "{{arg}}"]
args = ["a"]
''')
    with pytest.raises(AgentOpsError):
        ops.check("mark", "sess-probe", "$(id)")
    [entry] = ops.journal("check-mark")
    assert entry["owner"] == "sess-probe" and "REFUSED arg='$(id)'" in entry["note"]


def test_a_cli_usage_error_is_not_the_fail_code(tmp_path):
    """argparse exits 2, which is this CLI's FAIL; a usage error now exits 64."""
    import subprocess
    from pathlib import Path
    cli = Path(sys.executable).parent / "agent-ops"
    p = subprocess.run([str(cli), "check", "x", "-rf"], capture_output=True, text=True,
                       env={"AGENT_OPS_DB": str(tmp_path / "db"), "PATH": "/usr/bin:/bin"})
    assert p.returncode == 64 and "needs '--'" in p.stderr, (p.returncode, p.stderr)
