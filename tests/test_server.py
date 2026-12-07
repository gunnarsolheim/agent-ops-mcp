import asyncio
import importlib

import pytest


def _load_server(monkeypatch, tmp_path, **env):
    """Import the server fresh with a given environment — identity is fixed
    at import, the way it is for a real server started by one session."""
    monkeypatch.setenv("AGENT_OPS_DB", str(tmp_path / "srv.db"))
    monkeypatch.setenv("AGENT_OPS_CLAUDE_SESSIONS", str(tmp_path / "no-sessions"))  # never the real registry
    monkeypatch.setenv("AGENT_OPS_PROC", str(tmp_path / "proc"))  # never the real /proc (holder_state)
    for var in ("AGENT_OPS_OWNER", "CLAUDE_SESSION_NAME", "CLAUDE_CODE_MESSAGING_SOCKET"):
        monkeypatch.delenv(var, raising=False)
    for key, val in env.items():
        monkeypatch.setenv(key, val)
    import agent_ops.server as server
    return importlib.reload(server)


def test_no_tool_accepts_an_owner_argument(monkeypatch, tmp_path):
    """Before: every tool took `owner`, so any caller could release or renew
    as any name, and "release only your own claim" meant nothing."""
    server = _load_server(monkeypatch, tmp_path, AGENT_OPS_OWNER="sess-a")
    tools = asyncio.run(server.mcp.list_tools())
    assert tools
    for tool in tools:
        assert "owner" not in tool.input_schema.get("properties", {}), tool.name


def test_identity_comes_from_the_session_environment(monkeypatch, tmp_path):
    server = _load_server(
        monkeypatch, tmp_path, CLAUDE_CODE_MESSAGING_SOCKET="/run/user/1000/cc-socks/4242.sock"
    )
    # the session is running (no registry file, so its liveness is "unknown" → shown as HELD)
    (tmp_path / "proc" / "4242").mkdir(parents=True)
    (tmp_path / "proc" / "4242" / "stat").write_text("4242 (claude) S" + " 0" * 25)
    assert server.whoami() == "4242 (from CLAUDE_CODE_MESSAGING_SOCKET)"
    assert server.claim("box", why="x", until="+5m").startswith("claimed box as 4242 until")
    assert "HELD by 4242" in server.status("box")


def test_other_session_cannot_release_without_force(monkeypatch, tmp_path):
    a = _load_server(monkeypatch, tmp_path, AGENT_OPS_OWNER="sess-a")
    assert a.claim("box", why="driving", until="+5m").startswith("claimed box as sess-a")
    a._ops.close()
    b = _load_server(monkeypatch, tmp_path, AGENT_OPS_OWNER="sess-b")
    from mcp.server.mcpserver.exceptions import ToolError
    with pytest.raises(ToolError, match="REFUSING: box is held by 'sess-a'"):
        b.release("box")
    assert "HELD by sess-a" in b.status("box")
    assert b.release("box", force=True) == "released box"
    assert "FORCE-released by sess-b (was held by sess-a)" in b.journal("box")


def test_unix_user_fallback_is_flagged(monkeypatch, tmp_path):
    server = _load_server(monkeypatch, tmp_path, USER="alice")
    assert "every session of that user looks the same" in server.whoami()
    assert "set AGENT_OPS_OWNER" in server.claim("box", until="+5m")


def _call(server, tool, **args):
    """Call a tool over the real MCP protocol (in-process client), so the
    result carries the is_error flag an agent actually sees."""
    from mcp import Client

    async def go():
        async with Client(server.mcp) as client:
            res = await client.call_tool(tool, args)
            return res.is_error, " ".join(c.text for c in res.content if hasattr(c, "text"))

    return asyncio.run(go())


def test_refusals_are_tool_errors_over_the_protocol(monkeypatch, tmp_path):
    """Before (snag 1, DOGFOOD.md): a REFUSING reply came back with
    is_error=False, so an agent checking only the flag read a refused claim
    as a successful one."""
    a = _load_server(monkeypatch, tmp_path, AGENT_OPS_OWNER="sess-a")
    is_error, text = _call(a, "claim", resource="box", why="driving", until="+5m")
    assert not is_error and text.startswith("claimed box as sess-a"), text
    a._ops.close()
    b = _load_server(monkeypatch, tmp_path, AGENT_OPS_OWNER="sess-b")
    for tool, args in [("claim", {"resource": "box", "until": "+5m"}),
                       ("renew", {"resource": "box", "until": "+10m"}),
                       ("release", {"resource": "box"}),
                       ("check", {"name": "no-such-check"})]:
        is_error, text = _call(b, tool, **args)
        assert is_error, (tool, text)
        assert "REFUSING" in text, (tool, text)
    # The refused calls changed nothing: sess-a still holds it.
    is_error, text = _call(b, "status", resource="box")
    assert not is_error and "HELD by sess-a" in text


def test_a_failing_check_is_an_answer_not_a_tool_error(monkeypatch, tmp_path):
    """Only refusals are tool errors. A check that ran and exited non-zero
    is the answer the caller asked for, so it stays is_error=False."""
    reg = tmp_path / "checks.toml"
    reg.write_text('[checks.down]\ncommand = ["false"]\ntimeout = 5\n')
    monkeypatch.setenv("AGENT_OPS_CHECKS", str(reg))
    server = _load_server(monkeypatch, tmp_path, AGENT_OPS_OWNER="sess-a")
    is_error, text = _call(server, "check", name="down")
    assert not is_error and text.startswith("down: FAIL"), text


def test_check_takes_an_allowed_arg_over_the_protocol(monkeypatch, tmp_path):
    reg = tmp_path / "checks.toml"
    reg.write_text('[checks.mark]\ncommand = ["test", "{arg}", "=", "clear"]\nargs = ["clear", "busy"]\ntimeout = 5\n')
    monkeypatch.setenv("AGENT_OPS_CHECKS", str(reg))
    server = _load_server(monkeypatch, tmp_path, AGENT_OPS_OWNER="sess-a")
    assert _call(server, "check", name="mark", arg="clear")[1].startswith("mark(clear): OK")
    assert _call(server, "check", name="mark", arg="busy")[1].startswith("mark(busy): FAIL")
    is_error, text = _call(server, "check", name="mark", arg="other")
    assert is_error and "REFUSING" in text and "not allowed" in text, text
    assert "takes arg one of: clear, busy" in _call(server, "list_checks")[1]
