"""MCP server: exposes AgentOps as tools over stdio.

Fail-safe rule: if this process is unreachable, every caller
must treat the resource as UNKNOWN, never FREE. That's enforced by the
MCP transport itself (a dead server means the tool call errors, it does
not return a false "free") — nothing extra needed here, but don't add a
try/except that swallows a connection error into a default "free" result.

A refusal (already claimed, not your claim, unknown check …) is raised as a
ToolError, so the caller gets is_error=True with the REFUSING text. Returning
it as ordinary text let an agent that checks only the flag read a refused
claim as a granted one. A check that ran and reported
FAIL or UNKNOWN is an answer, not a tool error, and stays is_error=False.
"""
from __future__ import annotations

from typing import Optional

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .identity import resolve_owner
from .lib import AgentOps, AgentOpsError

mcp = MCPServer(
    "agent-ops",
    instructions=(
        "Coordination primitive for multiple AI agents sharing a resource "
        "(a console, a deploy target, a shared worktree). claim() before "
        "touching something another agent might also touch; status() "
        "before assuming anything is free; an EXPIRED claim is NOT a free "
        "one — ask the holder before proceeding."
    ),
)

_ops = AgentOps()  # AGENT_OPS_DB, else the per-user state file — see db.default_db_path()


# Identity is derived from the server's own environment (inherited from the
# session that started it) and fixed for the process. It is never a tool
# argument: an argument would let any caller claim, renew or release under
# any name, which makes "release only your own claim" meaningless.
_OWNER, _OWNER_SOURCE = resolve_owner()
_SHARED_IDENTITY_NOTE = (
    f" [identity '{_OWNER}' is only the Unix user: every session of that user "
    "looks the same here — set AGENT_OPS_OWNER per session]"
    if _OWNER_SOURCE == "USER" else ""
)


def _owner() -> str:
    return _OWNER


@mcp.tool()
def claim(resource: str, why: str = "", until: Optional[str] = None) -> str:
    """Claim a named resource. Refuses if already held by someone else —
    check the message for who holds it and whether their deadline has
    passed (passed does NOT mean free; ask them). Your own claim, expired
    or not, is taken over in place with the new deadline and reason. `until`: HH:MM (UTC), +45m, +2h, or ISO 8601.
    Prefer always setting `until` — an open-ended claim is a nudge to
    others to ask, nothing more."""
    try:
        row = _ops.claim(resource, _owner(), why=why, until=until)
    except AgentOpsError as exc:
        raise ToolError(f"REFUSING: {exc}") from exc
    return (
        f"claimed {row.resource} as {_OWNER}"
        + (f" until {row.until}" if row.until else " (no deadline — set one if you can)")
        + _SHARED_IDENTITY_NOTE
    )


@mcp.tool()
def renew(resource: str, until: str) -> str:
    """Extend YOUR OWN claim's deadline in place. Refuses if you're not the
    current holder — this avoids the release/reclaim gap where another
    agent could grab the resource in between."""
    try:
        row = _ops.renew(resource, _owner(), until=until)
    except AgentOpsError as exc:
        raise ToolError(f"REFUSING: {exc}") from exc
    return f"renewed {row.resource} until {row.until}"


@mcp.tool()
def release(resource: str, force: bool = False) -> str:
    """Release a claim. Refuses if you're not the holder unless force=True
    — force is for the resource's owner overriding a stuck/abandoned claim,
    logged loudly in the journal, not a routine flag."""
    try:
        _ops.release(resource, _owner(), force=force)
    except AgentOpsError as exc:
        raise ToolError(f"REFUSING: {exc}") from exc
    return f"released {resource}"


@mcp.tool()
def status(resource: Optional[str] = None) -> str:
    """Show current claims (all, or one resource). An EXPIRED entry is
    reported explicitly — it is never collapsed into "free". If the
    operator keeps a resource registry, an unregistered name is refused
    instead of reading "free" (a typo must not look available)."""
    try:
        rows = _ops.status(resource)
    except AgentOpsError as exc:
        raise ToolError(f"REFUSING: {exc}") from exc
    if not rows:
        return "free" if resource else "no resources claimed"
    return "\n".join(f"{row.resource}: {row.describe()}" for row in rows)


@mcp.tool()
def log_event(resource: str, note: str) -> str:
    """Append a dated journal entry for a resource. There is no
    corresponding edit/delete tool — a correction is a new entry, never a
    rewritten one."""
    _ops.log_event(resource, _owner(), note)
    return "logged"


@mcp.tool()
def journal(resource: str, since: Optional[str] = None) -> str:
    """Read a resource's append-only journal, optionally since a lower bound:
    "2h" / "45m" (that long ago), "HH:MM" (UTC) or ISO 8601. Anything else
    is refused rather than silently matching everything or nothing."""
    entries = _ops.journal(resource, since=since)
    if not entries:
        return "(empty)"
    return "\n".join(f"{e['at']}  {e['owner']}: {e['note']}" for e in entries)


@mcp.tool()
def check(name: str, arg: str | None = None) -> str:
    """Run a REGISTERED health check now and return a fresh answer: OK (the
    command succeeded), FAIL (it ran and exited non-zero) or UNKNOWN (no
    answer: timeout, missing binary, killed). UNKNOWN is not OK — treat it
    as "can't tell". You name a check; the command itself comes from the
    operator's registry file, never from the caller. Some checks take one
    `arg` (e.g. a block or a repo); only values the registry allows are
    accepted — list_checks() shows which checks take one and what is allowed."""
    try:
        res = _ops.check(name, _owner(), arg)
    except AgentOpsError as exc:
        raise ToolError(f"REFUSING: {exc}") from exc
    return res.summary() + (f"\n--- output (tail) ---\n{res.output}" if res.output else "")


@mcp.tool()
def list_checks() -> str:
    """List the registered health checks (name, timeout, description). The
    registry is re-read on every call."""
    try:
        specs = _ops.list_checks()
    except AgentOpsError as exc:
        raise ToolError(f"REFUSING: {exc}") from exc
    if not specs:
        return "no checks registered"
    return "\n".join(f"{c.name}: {c.description or ' '.join(c.argv)} (timeout {c.timeout:g}s)"
                     + (f" — takes arg {c.arg_rule()}" if c.takes_arg else "") for c in specs)


@mcp.tool()
def list_resources() -> str:
    """The resource names the operator registered for claims, with what
    each covers. claim() and status(<name>) refuse a name not listed here.
    Re-read on every call."""
    try:
        registry = _ops.list_resources()
    except AgentOpsError as exc:
        raise ToolError(f"REFUSING: {exc}") from exc
    if registry is None:
        return "no resource registry — any valid name can be claimed"
    if not registry:
        return "resource registry is empty"
    return "\n".join(f"{name}: {desc}" if desc else name for name, desc in sorted(registry.items()))


@mcp.tool()
def whoami() -> str:
    """The identity this server claims, renews and releases as, and where it
    came from. It is fixed for the session; there is no way to act as
    someone else except release(force=True), which is journaled."""
    return f"{_OWNER} (from {_OWNER_SOURCE})" + _SHARED_IDENTITY_NOTE


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
