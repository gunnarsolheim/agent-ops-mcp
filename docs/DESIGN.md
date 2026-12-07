# Design rationale

Every rule this tool enforces was written after a real collision between
two concurrent AI agent sessions operating the same live system. The
system itself isn't the point — the pattern is: whenever more than one
agent can act on shared, stateful infrastructure, these are the failure
modes that actually occur, not hypothetical ones.

## The incidents this generalises

**A point-in-time "yes" is not a lock.** One agent held a resource for an
unattended, multi-minute task. A second agent asked "are you using this
right now?", got a truthful "not at this instant," and returned unattended
minutes later without asking again — by which point the first agent's task
was still running. The fix: a claim carries a **deadline**, announced up
front (`until=...`), not a point-in-time handshake that's stale the moment
either side moves on.

**Absence of a visible signal is not absence of activity.** A liveness
check that only sees one channel (e.g. "is there a viewer session open on
this console") can read as "free" while an agent is actively driving
through a different channel that check doesn't cover. This tool doesn't
try to solve that class of problem — it deliberately only answers "is this
resource *claimed*," never "is anyone currently doing something with it
another way." Don't conflate the two: a claim absent is not the same
statement as inactivity confirmed.

**A malformed safety argument must refuse, not degrade.** An early version
of the shell-script ancestor of this tool parsed its deadline flag from a
fixed argument position; a slightly different invocation silently dropped
the deadline instead of erroring, so the safety feature disappeared exactly
when it was being invoked. The rule this tool follows instead: **a
malformed `until` value is a hard refusal**, never a silent fallback to
"no deadline."

**Check-then-write is a race, not a lock.** Two agents can both observe
"not currently claimed" in the same instant and both proceed to claim.
The write has to be atomic with the check — this tool uses SQLite's
`BEGIN IMMEDIATE` plus a primary-key constraint on the resource name, so a
losing claim gets a clean, immediate refusal instead of silently
overwriting the winner's row.
The same holds for `renew` and `release`: the holder check and the write
run in one `BEGIN IMMEDIATE` transaction, and the write names the holder it
checked (`WHERE resource = ? AND owner = ?`). An earlier version checked
first and wrote by resource name alone, so a release could delete a claim
that had changed hands in between, and journal it as the caller's own.

**Every agent must open the same database, or "free" is a lie.** Each MCP
server is a separate process started in its own session's directory. A
cwd-relative default DB would give every repo a private lock table, and
`status` would answer "free" for a resource another agent holds. The
default is therefore one per-user file (`$XDG_STATE_HOME/agent-ops/agent-ops.db`),
never a relative path.

**Only the holder releases their own claim — recovery from a stuck claim is
an explicit, logged, loud action, not a routine one.** A session resuming
from an old transcript can "release" a resource its live twin is still
using, because it believes (from stale context) that it is the holder. This
tool refuses a release from anyone but the current holder unless the caller
explicitly passes `force=True` — and a forced release still gets written to
the append-only journal, naming who forced it and over whom, so it's
visible after the fact even if it wasn't questioned at the time.

**An expired deadline is a question, not an answer.** A deadline that has
passed means the holder either finished and forgot to release, or is still
running late — those two states look identical from outside. This tool
never collapses `EXPIRED` into `free`; it reports the expiry explicitly, so
the caller's next action is "ask," not "assume."

**A correction is a new fact, not a rewritten one.** The journal is
insert-only by construction (no update or delete method exists on the
class, not just "please don't use it that way"), so a corrected
understanding of what happened is always a *later entry*, and the record
of what was believed at the time survives.

## What "fail-safe" means here

If this server (or its database file) is unreachable, every read returns an
error — never a default of "free." An agent that cannot verify a claim must
treat the resource as unsafe to act on. This is the same principle as
"absence of a signal is not evidence" above, applied to the tool's own
availability: its own silence must not be read as permission either.

**A health check answers now, or says it can't.** `check(name)` runs the
registered command on every call — no cache, and the registry itself is
re-read each time. Exit 0 is `OK`, any other exit is `FAIL`, and a check that
gave no answer (timeout, missing binary, killed by a signal) is `UNKNOWN`,
never `OK`: an unanswered probe tells you nothing about the thing probed. A
timeout kills the command's whole process group, because a forked child that
keeps the output pipe open would otherwise hang the caller past its own
timeout. Callers name checks; only the operator's registry file holds
commands, and they run without a shell, so `check()` can't become a way for
an agent to run arbitrary code.

**Identity is derived, never supplied.** Each MCP server takes its identity
from the environment of the session that started it and keeps it for its
lifetime. An earlier version accepted `owner` on every tool, so "release only
your own claim" held only for callers who told the truth. A claim is
per session: forks of one session share its identity. That is a deliberate
choice, and `whoami()` makes it visible.

**"No answer" can be an exit code.** `unknown_exit_codes` maps exits that
mean "can't tell" (a script's own UNKNOWN, `ssh`'s 255) to `UNKNOWN`, so an
unreachable host is not reported as a failing service.
