"""Storage: one SQLite file, five tables (locks, journal, consents, holds, notes). See docs/AGENT-OPS-MCP-PLAN.md §4.1
(in the botrepo repo — the design rationale lives with the dogfood target)
for why this shape and why it deliberately does NOT reuse lock.sh's
filename-per-resource approach.
"""
from __future__ import annotations

import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS locks (
    resource   TEXT PRIMARY KEY,
    owner      TEXT NOT NULL,
    claimed_at TEXT NOT NULL,
    until      TEXT,
    until_epoch REAL,
    why        TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS journal (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    resource TEXT NOT NULL,
    at       TEXT NOT NULL,
    owner    TEXT NOT NULL,
    note     TEXT NOT NULL
);

-- A commit's own session saying "yes, push it": read by the push check, so a
-- consented push reads CONSENTED instead of needing an override (2026-10-09).
CREATE TABLE IF NOT EXISTS consents (
    sha      TEXT PRIMARY KEY,
    owner    TEXT NOT NULL,
    at       TEXT NOT NULL,
    repo     TEXT NOT NULL DEFAULT '',
    note     TEXT NOT NULL DEFAULT ''
);

-- The opposite of a consent: a commit's own session saying "wait, don't push this yet" (2026-10-12, WSL
-- review: winbox-a9 pushed over a peer's "wait, I'm asking my user"). The push check refuses while
-- the holding session runs, and an override can't lift it; `consent` or `hold --release` does.
CREATE TABLE IF NOT EXISTS holds (
    sha      TEXT PRIMARY KEY,
    sid      TEXT NOT NULL,
    owner    TEXT NOT NULL,
    at       TEXT NOT NULL,
    repo     TEXT NOT NULL DEFAULT '',
    note     TEXT NOT NULL DEFAULT ''
);

-- A note left for whichever session next works in a repo (2026-10-12: a review had to reach the
-- agent-ops work while no session for it was running). Shown by `agent-ops session-start`.
CREATE TABLE IF NOT EXISTS notes (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    repo     TEXT NOT NULL,
    at       TEXT NOT NULL,
    owner    TEXT NOT NULL,
    text     TEXT NOT NULL,
    done_at  TEXT,
    done_by  TEXT
);
"""


def default_db_path() -> Path:
    """One shared DB per user, whatever directory the caller runs in.

    `AGENT_OPS_DB` wins if set. Otherwise `$XDG_STATE_HOME/agent-ops/agent-ops.db`
    (default `~/.local/state/...`). Never a cwd-relative path: each MCP
    server process starts in its own session's repo, so a relative default
    would give every repo a private DB, and `status` would answer "free" for
    a resource another session holds — the silent UNKNOWN-as-FREE failure
    this tool exists to prevent.
    """
    env = os.environ.get("AGENT_OPS_DB")
    if env:
        return Path(env).expanduser()
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state) / "agent-ops" / "agent-ops.db"


BUSY_TIMEOUT_S = 5.0


def _enable_wal(conn: sqlite3.Connection) -> None:
    """Switch to WAL once. SQLite can answer "database is locked" at once for
    a journal-mode change while other connections open the same new file —
    the busy timeout does not cover it — so several servers starting
    together crashed one of them (seen ~1 in 15 runs of the 8-way claim
    race test). Skip when already WAL; otherwise retry within the timeout."""
    deadline = time.monotonic() + BUSY_TIMEOUT_S
    while True:
        if conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal":
            return
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) or time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


def connect(path: str | Path) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    # check_same_thread=False: an MCP tool call runs in a worker-thread pool
    # (see AgentOps' own lock below for the actual thread-safety guarantee —
    # this flag alone only disables sqlite3's same-thread assertion, it does
    # not make a bare connection safe to use from multiple threads at once).
    conn = sqlite3.connect(path, isolation_level=None, timeout=BUSY_TIMEOUT_S, check_same_thread=False)
    _enable_wal(conn)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    return conn


@contextmanager
def immediate_transaction(conn: sqlite3.Connection):
    """BEGIN IMMEDIATE: takes the write lock up front, so two callers racing
    to insert the same PRIMARY KEY fail cleanly with IntegrityError rather
    than both believing they hold it (the 2026-09-18 check-then-write race
    lock.sh fixed with `set -C`)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
