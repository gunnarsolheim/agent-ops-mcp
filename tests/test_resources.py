import pytest

from agent_ops.lib import AgentOps, AgentOpsError

REGISTRY = """
[resources.host-b-prometheus]
description = "alert rules, prometheus.yml, alertmanager.yml + restart"

[resources.infra-push]
description = "git push from the shared checkout"
"""


@pytest.fixture
def reg(tmp_path):
    path = tmp_path / "resources.toml"
    path.write_text(REGISTRY)
    return path


@pytest.fixture
def ops(tmp_path, reg):
    o = AgentOps(tmp_path / "t.db", resources_path=reg)
    yield o
    o.close()


def test_a_typo_is_refused_with_the_nearest_name(ops):
    """Before: `host-b-promethus` was granted, and the real name still read free."""
    with pytest.raises(AgentOpsError, match="Did you mean 'host-b-prometheus'"):
        ops.claim("host-b-promethus", "sess-a", why="x", until="+5m")
    assert ops.status() == []


def test_status_of_an_unregistered_name_is_refused_not_free(ops):
    with pytest.raises(AgentOpsError, match="not a registered resource"):
        ops.status("host-b-promethus")
    assert ops.status("host-b-prometheus") == []  # registered and free: an honest "free"


def test_a_registered_name_claims_normally(ops):
    assert ops.claim("host-b-prometheus", "sess-a", why="x", until="+5m").owner == "sess-a"


def test_no_registry_file_accepts_any_name(tmp_path):
    o = AgentOps(tmp_path / "t.db", resources_path=tmp_path / "absent.toml")
    assert o.claim("anything", "sess-a", until="+5m").resource == "anything"
    assert o.list_resources() is None
    o.close()


def test_a_malformed_registry_refuses_rather_than_accepting_everything(tmp_path):
    bad = tmp_path / "bad.toml"
    bad.write_text("[resources\n")
    o = AgentOps(tmp_path / "t.db", resources_path=bad)
    with pytest.raises(AgentOpsError, match="cannot read resource registry"):
        o.claim("host-b-prometheus", "sess-a", until="+5m")
    o.close()


def test_a_claim_on_a_name_that_left_the_registry_can_still_be_seen_and_released(tmp_path, reg):
    o = AgentOps(tmp_path / "t.db", resources_path=tmp_path / "absent.toml")
    o.claim("old-name", "sess-a", until="+5m")
    o.close()
    o = AgentOps(tmp_path / "t.db", resources_path=reg)
    [row] = o.status("old-name")
    assert row.owner == "sess-a"
    o.renew("old-name", "sess-a", until="+10m")
    o.release("old-name", "sess-a")
    o.close()


def test_the_registry_is_reread_on_every_call(ops, reg):
    with pytest.raises(AgentOpsError):
        ops.claim("gpu", "sess-a", until="+5m")
    reg.write_text(REGISTRY + '\n[resources.gpu]\ndescription = "the GPU"\n')
    assert ops.claim("gpu", "sess-a", until="+5m").resource == "gpu"


def test_server_refuses_an_unregistered_status_as_a_tool_error(monkeypatch, tmp_path, reg):
    from test_server import _call, _load_server
    server = _load_server(monkeypatch, tmp_path, AGENT_OPS_OWNER="sess-a", AGENT_OPS_RESOURCES=str(reg))
    from mcp.server.mcpserver.exceptions import ToolError
    with pytest.raises(ToolError, match="REFUSING: 'host-b-promethus' is not a registered resource"):
        server.status("host-b-promethus")
    with pytest.raises(ToolError, match="Did you mean 'host-b-prometheus'"):
        server.claim("host-b-promethus", until="+5m")
    assert "host-b-prometheus: alert rules" in server.list_resources()
    is_error, text = _call(server, "status", resource="host-b-promethus")
    assert is_error and "REFUSING" in text, text
