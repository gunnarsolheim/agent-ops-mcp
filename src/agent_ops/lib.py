"""Core coordination primitive: claim / renew / release / status / journal.

A claim is one row per resource: one holder, an optional deadline, a reason.
An expired claim is never treated as free; a refusal names the holder, the
deadline and the reason; every change is journaled. Each rule here comes
from a real collision between parallel agent sessions. Several of these
choices look over-cautious in isolation and are not: understand the
collision a rule prevents before changing it.
"""
from __future__ import annotations

import re
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .timeparse import parse_since
from .checks import CheckConfigError, CheckResult, CheckSpec, load_registry, run_check
from .db import connect, default_db_path, immediate_transaction
from .identity import holder_state
from .resources import ResourceConfigError, default_resources_path, load_resources, unknown_resource_message
from .timeparse import parse_deadline

RESOURCE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class AgentOpsError(Exception):
    """Base for refusals the caller should show verbatim to the user/agent."""


# Refusals carry the holder's deadline and reason (the same text status()
# shows, via LockRow.describe), so the caller can decide to wait or ask
# without a second call. Naming only the holder made every refused caller ask again.
class AlreadyClaimed(AgentOpsError):
    def __init__(self, resource: str, existing: "LockRow"):
        self.resource, self.holder, self.expired = resource, existing.owner, existing.expired
        self.raw = existing.__dict__
        note = " Its deadline has PASSED — that is not permission, ask before attaching." if existing.expired else ""
        super().__init__(f"{resource} is already claimed: {existing.describe()}.{note}")


class NotHolder(AgentOpsError):
    def __init__(self, resource: str, existing: "LockRow", owner: str):
        self.resource, self.holder = resource, existing.owner
        super().__init__(
            f"{resource} is held by {existing.owner!r}, not you ({owner!r}): {existing.describe()}. "
            "Ask them, or pass force=True only if the user said so."
        )


class NotClaimed(AgentOpsError):
    def __init__(self, resource: str):
        super().__init__(f"{resource} is not claimed — use claim() first.")


def _validate_resource(resource: str) -> None:
    if not RESOURCE_RE.match(resource):
        raise AgentOpsError(
            f"'{resource}' is not a valid resource name — use only "
            "letters, digits, underscore and hyphen, 1-64 chars."
        )


STALE_AFTER_MIN = 60   # an EXPIRED claim older than this is flagged STALE in status/refusals


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_deadline_or_refuse(until: Optional[str]):
    try:
        return parse_deadline(until)
    except ValueError as exc:
        raise AgentOpsError(str(exc)) from exc


@dataclass
class LockRow:
    resource: str
    owner: str
    claimed_at: str
    until: Optional[str]
    until_epoch: Optional[float]
    why: str

    @property
    def expired(self) -> bool:
        return self.until_epoch is not None and self.until_epoch <= _now().timestamp()

    @property
    def overdue_min(self) -> Optional[float]:
        """Minutes past the deadline; None while live or without a deadline."""
        if self.until_epoch is None or not self.expired:
            return None
        return (_now().timestamp() - self.until_epoch) / 60

    @property
    def stale(self) -> bool:
        """Expired for more than STALE_AFTER_MIN: the holder has most likely forgotten it (one claim
        was seen sitting 15.5 h past its deadline). Still NOT free — the flag only says who to ask."""
        return self.overdue_min is not None and self.overdue_min > STALE_AFTER_MIN

    def stale_note(self) -> str:
        if not self.stale:
            return ""
        m = int(self.overdue_min)
        age = f"{m // 60} h {m % 60:02d} m" if m >= 60 else f"{m} m"
        return f" [STALE: {age} overdue — probably forgotten; ask the holder to release or renew]"

    def minutes_left(self) -> Optional[float]:
        if self.until_epoch is None:
            return None
        return (self.until_epoch - _now().timestamp()) / 60

    def describe(self) -> str:
        """Holder, deadline and reason in one line. Shared by status() and
        every refusal, so what a refused caller reads can't drift from what
        status() says. EXPIRED is spelled out, never shown as free."""
        why = self.why or "(no reason given)"
        if holder_state(self.owner) == "gone":
            when = ("no deadline" if self.until_epoch is None
                    else f"deadline was {self.until}" if self.expired else f"until {self.until}")
            return (f"HOLDER GONE: {self.owner}'s session is no longer running ({when}) — {why} — "
                    "not free by itself: release(force=True) once the user agrees")
        if self.until_epoch is None:
            return f"HELD by {self.owner} since {self.claimed_at} (no deadline) — {why}"
        if self.expired:
            return (f"EXPIRED, held by {self.owner}, deadline was {self.until} — ASK before assuming free — {why}"
                    + self.stale_note())
        return f"HELD by {self.owner} until {self.until} ({self.minutes_left():.0f}m left) — {why}"


class AgentOps:
    """One instance per DB file. Thread-safe: a single `sqlite3.Connection`
    is not safe to drive from multiple threads at once even with
    `check_same_thread=False` (that flag only disables the same-thread
    assertion, it adds no locking of its own) — and an MCP tool call runs in
    a worker-thread pool, one thread per call, so this WILL happen in
    practice, not just in theory. An `RLock` serializes every call onto the
    connection; it's reentrant because `claim`/`renew`/`release` call
    `self._get()` and `self.log_event()` internally within the same thread.
    """

    def __init__(self, db_path: str | Path | None = None, checks_path: str | Path | None = None,
                 resources_path: str | Path | None = None):
        self._path = db_path if db_path is not None else default_db_path()
        self._checks_path = checks_path  # None = AGENT_OPS_CHECKS / XDG default, resolved per call
        self._resources_path = resources_path  # None = AGENT_OPS_RESOURCES / XDG default, resolved per call
        self._conn = connect(self._path)
        self._lock = threading.RLock()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ── locks ────────────────────────────────────────────────────────────

    def claim(self, resource: str, owner: str, why: str = "", until: Optional[str] = None) -> LockRow:
        _validate_resource(resource)
        self._require_registered(resource)
        deadline = _parse_deadline_or_refuse(until)
        with self._lock, self._journal_refusal("claim", resource, owner, why):
            existing = self._get(resource)
            if existing is not None and existing.owner == owner and holder_state(owner) == "alive":
                return self._reclaim_own(existing, owner, why, deadline)
            if existing is not None:
                raise AlreadyClaimed(resource, existing)

            claimed_at = _now().isoformat()
            until_iso, until_epoch = (deadline[1], deadline[0]) if deadline else (None, None)
            try:
                with immediate_transaction(self._conn) as conn:
                    conn.execute(
                        "INSERT INTO locks (resource, owner, claimed_at, until, until_epoch, why) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (resource, owner, claimed_at, until_iso, until_epoch, why),
                    )
            except sqlite3.IntegrityError:
                # Lost a race that started between the read above and the insert.
                existing = self._get(resource)
                raise AlreadyClaimed(resource, existing) from None
            self.log_event(resource, owner, f"claimed (until={until_iso or 'open-ended'}): {why}")
            return self._get(resource)

    def _reclaim_own(self, existing: LockRow, owner: str, why: str, deadline) -> LockRow:
        """Your own claim, expired or not, claimed again: take it over in place (new deadline and
        reason) instead of refusing. 3 of the first 10 claim refusals seen in use were a session
        refused by its OWN expired claim; each then renewed or released and re-claimed, and the
        report counted it as contention. Only for a running session identity (holder_state
        "alive"): a shared owner such as the Unix user, or a hand-picked --owner, could be another session, so it is still
        refused. The UPDATE names the owner that was checked, so a claim that changed hands in
        between is never overwritten."""
        was = "EXPIRED" if existing.expired else "held"
        until_iso, until_epoch = (deadline[1], deadline[0]) if deadline else (None, None)
        with immediate_transaction(self._conn) as conn:
            cur = conn.execute(
                "UPDATE locks SET until = ?, until_epoch = ?, why = ? WHERE resource = ? AND owner = ?",
                (until_iso, until_epoch, why, existing.resource, owner),
            )
        if cur.rowcount != 1:                                   # released or taken over in between
            now = self._get(existing.resource)
            if now is None:
                raise AgentOpsError(f"{existing.resource} was released while re-claiming it: claim again")
            raise AlreadyClaimed(existing.resource, now)
        self.log_event(existing.resource, owner,
                       f"re-claimed own claim (was {was}; until={until_iso or 'open-ended'}): {why}")
        return self._get(existing.resource)

    def renew(self, resource: str, owner: str, until: str) -> LockRow:
        _validate_resource(resource)
        deadline = _parse_deadline_or_refuse(until)
        if deadline is None:
            raise AgentOpsError("renew needs an --until value (HH:MM UTC, +45m / +2h, or ISO 8601).")
        until_epoch, until_iso = deadline[0], deadline[1]
        with self._lock, self._journal_refusal("renew", resource, owner):
            # Check and write in ONE immediate transaction: another process
            # (each MCP session runs its own server) cannot release and
            # re-claim between the holder check and the UPDATE.
            with immediate_transaction(self._conn) as conn:
                row = self._get(resource)
                if row is None:
                    raise NotClaimed(resource)
                if row.owner != owner:
                    raise NotHolder(resource, row, owner)
                conn.execute(
                    "UPDATE locks SET until = ?, until_epoch = ? WHERE resource = ? AND owner = ?",
                    (until_iso, until_epoch, resource, owner),
                )
            self.log_event(resource, owner, f"renewed until {until_iso}")
            return self._get(resource)

    def release(self, resource: str, owner: str, force: bool = False) -> None:
        _validate_resource(resource)
        with self._lock, self._journal_refusal("release", resource, owner):
            # Same single-transaction rule as renew(): the DELETE names the
            # holder that was checked, so it can never remove a claim that
            # changed hands in between.
            with immediate_transaction(self._conn) as conn:
                row = self._get(resource)
                if row is None:
                    raise NotClaimed(resource)
                if row.owner != owner and not force:
                    raise NotHolder(resource, row, owner)
                conn.execute("DELETE FROM locks WHERE resource = ? AND owner = ?", (resource, row.owner))
            note = (
                f"released by {owner}" if row.owner == owner
                else f"FORCE-released by {owner} (was held by {row.owner})"
            )
            self.log_event(resource, owner, note)

    @contextmanager
    def _journal_refusal(self, action: str, resource: str, owner: str, why: str = ""):
        """Journal a refusal caused by someone else holding the resource, so
        the holder can later see who wanted it meanwhile. Before, a refused
        attempt would leave no trace. Only this kind: a release
        of a free resource or a bad name is the caller's own mistake, noise.

        Runs after the refusing transaction has rolled back. The journal
        write is best effort and can never replace or swallow the refusal:
        if it fails, the original exception is still what the caller gets."""
        try:
            yield
        except (AlreadyClaimed, NotHolder) as exc:
            wanted = f" (wanted for: {why})" if why else ""
            try:
                self.log_event(resource, owner, f"REFUSED {action} by {owner}{wanted}: {exc}")
            except sqlite3.Error:
                pass
            raise

    def status(self, resource: Optional[str] = None) -> list[LockRow]:
        with self._lock:
            if resource is not None:
                _validate_resource(resource)
                row = self._get(resource)
                if row is None:
                    # Only an unclaimed name is checked: a typo must not read
                    # "free", but a held claim is always shown, registered or not.
                    self._require_registered(resource)
                return [row] if row else []
            cur = self._conn.execute("SELECT resource, owner, claimed_at, until, until_epoch, why FROM locks")
            return [LockRow(*r) for r in cur.fetchall()]

    def _get(self, resource: str) -> Optional[LockRow]:
        # Not lock-guarded itself — only ever called from within a method
        # that already holds self._lock (it's an internal helper, not part
        # of the public surface). Safe inside an open transaction: it only
        # reads on the same connection.
        cur = self._conn.execute(
            "SELECT resource, owner, claimed_at, until, until_epoch, why FROM locks WHERE resource = ?",
            (resource,),
        )
        row = cur.fetchone()
        return LockRow(*row) if row else None

    # ── resource registry (optional; typo guard for claim / status) ──

    def list_resources(self) -> Optional[dict[str, str]]:
        """{name: description}, or None when no registry file exists."""
        try:
            return load_resources(self._resources_path)
        except ResourceConfigError as exc:
            raise AgentOpsError(str(exc)) from exc

    def _require_registered(self, resource: str) -> None:
        registry = self.list_resources()
        if registry is not None and resource not in registry:
            path = Path(self._resources_path) if self._resources_path is not None else default_resources_path()
            raise AgentOpsError(unknown_resource_message(resource, registry, path))

    # ── journal (append-only: insert-only by construction, no update/delete) ──

    def log_event(self, resource: str, owner: str, note: str) -> None:
        _validate_resource(resource)
        with self._lock, immediate_transaction(self._conn) as conn:
            conn.execute(
                "INSERT INTO journal (resource, at, owner, note) VALUES (?, ?, ?, ?)",
                (resource, _now().isoformat(), owner, note),
            )

    # ── consents (a commit's session says "push it") ─────────────────────

    def consent(self, shas: list[str], owner: str, repo: str = "", note: str = "") -> None:
        """Record that `owner` (the session that made these commits) agrees to
        them being pushed by someone else. The push check then reads them
        CONSENTED. Whether `owner` really made the commits is checked by the
        caller (agent_ops.consent) against the commit trailer; this only
        stores the fact and journals it. A second consent on the same sha
        replaces the first (it is the same statement, repeated)."""
        with self._lock, immediate_transaction(self._conn) as conn:
            at = _now().isoformat()
            for sha in shas:
                conn.execute("DELETE FROM holds WHERE sha = ?", (sha,))     # the latest word counts
                conn.execute(
                    "INSERT OR REPLACE INTO consents (sha, owner, at, repo, note) VALUES (?, ?, ?, ?, ?)",
                    (sha, owner, at, repo, note),
                )
            conn.execute(
                "INSERT INTO journal (resource, at, owner, note) VALUES (?, ?, ?, ?)",
                ("consent", at, owner,
                 f"consented {', '.join(s[:7] for s in shas)}" + (f" in {repo}" if repo else "") + (f": {note}" if note else "")),
            )

    def hold(self, shas: list[str], sid: str, owner: str, repo: str = "", note: str = "") -> None:
        """Record that the session `sid` (which made these commits; checked by agent_ops.consent) asks
        others not to push them yet. Replaces any consent on them: the latest word counts."""
        with self._lock, immediate_transaction(self._conn) as conn:
            at = _now().isoformat()
            for sha in shas:
                conn.execute("DELETE FROM consents WHERE sha = ?", (sha,))
                conn.execute("INSERT OR REPLACE INTO holds (sha, sid, owner, at, repo, note) VALUES (?, ?, ?, ?, ?, ?)",
                             (sha, sid, owner, at, repo, note))
            conn.execute("INSERT INTO journal (resource, at, owner, note) VALUES (?, ?, ?, ?)",
                         ("hold", at, owner, f"held {', '.join(s[:7] for s in shas)}"
                          + (f" in {repo}" if repo else "") + (f": {note}" if note else "")))

    def release_hold(self, shas: list[str], owner: str, repo: str = "") -> int:
        """Lift holds (the commit's own session, checked by the caller). Returns how many existed."""
        with self._lock, immediate_transaction(self._conn) as conn:
            q = ",".join("?" * len(shas))
            n = conn.execute(f"DELETE FROM holds WHERE sha IN ({q})", shas).rowcount
            conn.execute("INSERT INTO journal (resource, at, owner, note) VALUES (?, ?, ?, ?)",
                         ("hold", _now().isoformat(), owner,
                          f"released {', '.join(s[:7] for s in shas)}" + (f" in {repo}" if repo else "")))
            return n

    def holds_for(self, shas: list[str]) -> dict[str, dict]:
        """full sha → {sid, owner, at, repo, note} for the shas that are held."""
        if not shas:
            return {}
        with self._lock:
            q = ",".join("?" * len(shas))
            cur = self._conn.execute(f"SELECT sha, sid, owner, at, repo, note FROM holds WHERE sha IN ({q})", shas)
            return {sha: {"sid": sid, "owner": o, "at": at, "repo": r, "note": n} for sha, sid, o, at, r, n in cur.fetchall()}

    # ── notes for the next session in a repo ─────────────────────────────

    def add_note(self, repo: str, owner: str, text: str) -> int:
        with self._lock, immediate_transaction(self._conn) as conn:
            at = _now().isoformat()
            nid = conn.execute("INSERT INTO notes (repo, at, owner, text) VALUES (?, ?, ?, ?)",
                               (repo, at, owner, text)).lastrowid
            conn.execute("INSERT INTO journal (resource, at, owner, note) VALUES (?, ?, ?, ?)",
                         ("note", at, owner, f"#{nid} for {repo}: {text[:200]}"))
            return nid

    def open_notes(self, repo: Optional[str] = None) -> list[dict]:
        with self._lock:
            sql = "SELECT id, repo, at, owner, text FROM notes WHERE done_at IS NULL"
            cur = (self._conn.execute(sql + " AND repo = ? ORDER BY id", (repo,)) if repo
                   else self._conn.execute(sql + " ORDER BY id"))
            return [{"id": i, "repo": r, "at": at, "owner": o, "text": t} for i, r, at, o, t in cur.fetchall()]

    def close_note(self, nid: int, owner: str) -> None:
        with self._lock, immediate_transaction(self._conn) as conn:
            row = conn.execute("SELECT repo, done_at FROM notes WHERE id = ?", (nid,)).fetchone()
            if row is None:
                raise AgentOpsError(f"no note #{nid}")
            if row[1]:
                raise AgentOpsError(f"note #{nid} was already marked done at {row[1]}")
            at = _now().isoformat()
            conn.execute("UPDATE notes SET done_at = ?, done_by = ? WHERE id = ?", (at, owner, nid))
            conn.execute("INSERT INTO journal (resource, at, owner, note) VALUES (?, ?, ?, ?)",
                         ("note", at, owner, f"#{nid} for {row[0]}: done"))

    def consents_for(self, shas: list[str]) -> dict[str, dict]:
        """full sha → {owner, at, repo, note} for the shas that have a consent."""
        if not shas:
            return {}
        with self._lock:
            q = ",".join("?" * len(shas))
            cur = self._conn.execute(f"SELECT sha, owner, at, repo, note FROM consents WHERE sha IN ({q})", shas)
            return {sha: {"owner": o, "at": at, "repo": r, "note": n} for sha, o, at, r, n in cur.fetchall()}

    def journal(self, resource: str, since: Optional[str] = None) -> list[dict]:
        _validate_resource(resource)
        try:
            since = parse_since(since)
        except ValueError as exc:
            raise AgentOpsError(str(exc)) from None
        with self._lock:
            if since:
                cur = self._conn.execute(
                    "SELECT at, owner, note FROM journal WHERE resource = ? AND at >= ? ORDER BY id",
                    (resource, since),
                )
            else:
                cur = self._conn.execute(
                    "SELECT at, owner, note FROM journal WHERE resource = ? ORDER BY id",
                    (resource,),
                )
            return [{"at": at, "owner": owner, "note": note} for at, owner, note in cur.fetchall()]

    # ── health checks (registry-only commands, fresh answer every call) ──

    def _registry(self) -> dict[str, CheckSpec]:
        # Re-read on every call: an edited registry applies at once, and
        # nothing about a check is ever cached.
        try:
            return load_registry(self._checks_path)
        except CheckConfigError as exc:
            raise AgentOpsError(str(exc)) from exc

    def list_checks(self) -> list[CheckSpec]:
        return sorted(self._registry().values(), key=lambda c: c.name)

    def check(self, name: str, owner: str, arg: Optional[str] = None) -> CheckResult:
        """Run the registered check `name` now and journal the answer under
        the resource `check-<name>` (history, not a cache — the next call
        runs the command again). `arg` is allowed only when the registry
        entry lists `args`/`arg_pattern` (see checks.py)."""
        _validate_resource(name)
        registry = self._registry()
        spec = registry.get(name)
        if spec is None:
            known = ", ".join(sorted(registry)) or "none registered"
            raise AgentOpsError(f"no check named '{name}' (known: {known}). Checks come from the registry file, not from the caller.")
        try:
            res = run_check(spec, arg)
        except CheckConfigError as exc:
            # A refused argument is journaled like a refused claim: a probing agent leaves a trace.
            shown = repr(arg)[:80] if arg is not None else "(none)"
            self.log_event(f"check-{name}"[:64], owner, f"REFUSED arg={shown}: {exc}")
            raise AgentOpsError(str(exc)) from exc
        code = "" if res.exit_code is None else f", exit {res.exit_code}"
        on = "" if arg is None else f" arg={arg}"
        self.log_event(f"check-{name}"[:64], owner, f"{res.state}{code}, {res.duration_s:.1f}s{on} — {res.reason}")
        return res
