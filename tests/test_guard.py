"""Claim guard: a PreToolUse hook refusing guarded Bash writes without the caller's claim (2026-10-13).

The cases are the ones that went wrong or mattered in the WSL trial: grep of a writer script,
read-only probes, prose about `ssh … uci set` inside a heredoc, a peer's claim, an expired own
claim, and a registry that no longer parses."""
import io
import json

import pytest

from agent_ops import guard
from agent_ops.lib import AgentOps

REGISTRY = r"""
[resources.tia-bench]
description = "TIA writes"
guard = ['\b(?:powershell(?:\.exe)?|pwsh)\b[^|;&\n]*?(?<![\w-])(?:(?:docsrepo|ugrid)-)?(?:import|compile|download|set)[\w-]*\.ps1']

[resources.net]
description = "network writes"
guard = [
  '\bpython3?\b[^|;&\n]*?(?<![\w-])switch_set_\w+\.py',
  '(?<![\w-])ssh(?:\s+-\w+(?:\s+[^\s-]\S*)?)*\s+[\w-]*[@.][\w.@-]+\s+[^|;&\n]*?\b(?:uci\s+(?:set|commit)|reboot)\b',
]

[resources.plain]
description = "no guard: claims only"
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    reg = tmp_path / "resources.toml"
    reg.write_text(REGISTRY)
    monkeypatch.setenv("AGENT_OPS_RESOURCES", str(reg))
    monkeypatch.setenv("AGENT_OPS_DB", str(tmp_path / "ops.db"))
    monkeypatch.setenv("AGENT_OPS_OWNER", "me-1/111")
    return tmp_path


def run(cmd, tool="Bash"):
    return guard.main(io.StringIO(json.dumps({"tool_name": tool, "tool_input": {"command": cmd}})))


@pytest.mark.parametrize("cmd", [
    "powershell.exe -File tools/compile-plc.ps1 -x",
    "pwsh -File docsrepo/scripts/docsrepo-set-pnname.ps1",
    "python3 bench/switch_set_ring.py --port 1",
    'ssh root@10.99.99.2 "uci set network.lan1.disabled=0; uci commit"',
    "ssh -i ~/.ssh/key -o ConnectTimeout=5 root@10.99.99.2 uci commit network",
    "ssh -o BatchMode=yes router.example reboot",
])
def test_guarded_writes_are_refused_without_a_claim(env, cmd, capsys):
    assert run(cmd) == 2
    assert "not claimed" in capsys.readouterr().err


@pytest.mark.parametrize("cmd", [
    "grep -n foo tools/compile-plc.ps1",                       # names the script, doesn't run it
    "powershell.exe -File tools/plc-inventory.ps1",            # read-only probe
    "powershell.exe -File tools/plcsim-download-probe.ps1",    # "download" inside a probe's name
    "python3 bench/switch_ring_probe.py",
    'ssh root@10.99.99.2 "uci show network"',
    "writer .py, ssh `uci set/commit`/`reboot`, unless",       # prose, refused live before the host rule
    "python3 - <<EOF\nnote: ssh with uci set is a write\nEOF",
])
def test_reads_and_prose_pass(env, cmd):
    assert run(cmd) == 0


def test_other_tools_pass(env):
    assert run("powershell.exe -File compile-plc.ps1", tool="Edit") == 0


def test_own_claim_lets_it_run_and_a_peer_claim_refuses(env, capsys):
    ops = AgentOps()
    ops.claim("tia-bench", "me-1/111", why="compile", until="+10m")
    assert run("powershell.exe -File compile-plc.ps1") == 0
    ops.release("tia-bench", "me-1/111")
    ops.claim("tia-bench", "peer-2/222", why="download", until="+10m")
    assert run("powershell.exe -File compile-plc.ps1") == 2
    err = capsys.readouterr().err
    assert "HELD by peer-2/222" in err and "not permission" in err
    assert any("REFUSED tia-bench" in e["note"] for e in ops.journal("claim-guard"))
    ops.close()


def test_refusal_journals_which_pattern_matched_and_the_span(env):
    # WSL review 2026-12-07: the command is cut at 120 chars, often before the script name; the journal
    # row must say which pattern matched and what, so a refusal can be classified without the transcript.
    ops = AgentOps()
    ops.claim("tia-bench", "peer-2/222", why="download", until="+10m")
    long_prefix = "cd /some/very/long/path && " * 6
    assert run(long_prefix + "powershell.exe -File compile-plc.ps1") == 2
    note = ops.journal("claim-guard")[-1]["note"]
    assert note.startswith("REFUSED tia-bench [match tia-bench#")
    assert "«" in note and "compile-plc.ps1" in note.split("]:")[0]
    ops.close()


def test_an_expired_own_claim_refuses_with_renew(env, capsys, monkeypatch):
    ops = AgentOps()
    ops.claim("tia-bench", "me-1/111", until="+1m")
    ops._conn.execute("update locks set until_epoch = 1 where resource = 'tia-bench'")
    ops._conn.commit()
    ops.close()
    assert run("powershell.exe -File compile-plc.ps1") == 2
    assert "renew" in capsys.readouterr().err


def test_two_resources_in_one_command_need_both(env, capsys):
    ops = AgentOps()
    ops.claim("tia-bench", "me-1/111", until="+10m")
    ops.close()
    assert run("powershell.exe -File compile-plc.ps1 && python3 bench/switch_set_ring.py") == 2
    err = capsys.readouterr().err
    assert "net: not claimed" in err and "tia-bench" not in err.split("\n", 1)[1].split("(you")[0]


def test_unix_user_identity_is_refused(env, monkeypatch, capsys):
    monkeypatch.delenv("AGENT_OPS_OWNER")
    for k in ("CLAUDE_SESSION_NAME", "CLAUDE_CODE_MESSAGING_SOCKET"):
        monkeypatch.delenv(k, raising=False)
    assert run("powershell.exe -File compile-plc.ps1") == 2
    assert "no agent-ops identity" in capsys.readouterr().err


def test_bad_registry_fails_open_and_says_so(env, capsys):
    # exit 1, not 0: Claude Code shows nobody a hook's stderr on exit 0; exit 1 runs the command and
    # shows the first stderr line
    (env / "resources.toml").write_text('[resources.x]\nguard = ["(unclosed"]\n')
    assert run("powershell.exe -File compile-plc.ps1") == 1
    assert "registry unusable" in capsys.readouterr().err


def test_no_registry_guards_nothing(env, monkeypatch):
    monkeypatch.setenv("AGENT_OPS_RESOURCES", str(env / "missing.toml"))
    assert run("powershell.exe -File compile-plc.ps1") == 0


def test_garbage_stdin_passes():
    assert guard.main(io.StringIO("not json")) == 0
