# agent-ops-mcp

An [MCP](https://modelcontextprotocol.io) server for coordinating multiple AI
coding agents that share a resource — a console, a deploy target, a shared
git worktree, an API rate limit. It answers three questions an agent should
ask *before* acting, not after: **is this claimed, by whom, and until when.**

It exists because multi-agent demos are easy and multi-agent *operations* are
not. Every rule below was written after a real collision between two live
agent sessions working against the same production system — see
[`docs/DESIGN.md`](docs/DESIGN.md) for the incident each one traces to.

## Quick start

Python 3.11+ on Linux (process checks read `/proc`).

```bash
git clone https://github.com/gunnarsolheim/agent-ops-mcp.git && cd agent-ops-mcp
python3 -m venv .venv && .venv/bin/pip install -e .
.venv/bin/agent-ops claim deploy-prod "shipping v2" --until +20m
.venv/bin/agent-ops status        # who holds what, until when
.venv/bin/agent-ops release deploy-prod
```

Then [add the MCP server](#use-as-an-mcp-server) to each agent's client, so the agents claim, check and release themselves.

## What it does

- **`claim` / `renew` / `release`** — an expiring lock on a named resource.
  A claim carries a deadline (`+45m`, `2h`, `07:30` UTC, or full ISO 8601),
  not just a point-in-time "yes." Concurrent claims for the same resource are
  resolved atomically: exactly one wins, the rest get a clean refusal, never
  a silently overwritten lock.
- **An `EXPIRED` claim is never reported as free.** A passed deadline means
  the holder forgot to release — it is a prompt to ask them, not permission
  to take over. The holder itself may: a running session that claims its own
  claim again, expired or not, takes it over in place with the new deadline
  (journaled as `re-claimed own claim`), instead of being refused by itself.
- **`status`** — read before you touch anything.
- **HOLDER GONE.** If the claiming Claude session has exited (its pid no longer
  runs, or was reused, checked against `~/.claude/sessions/`), status and refusals
  say so. It is still not free: `release(force=True)` once a human agrees.
  Without positive evidence it is shown as a normal claim.
- **A refusal is a tool error.** Already claimed, not your claim, unknown check:
  the call returns `is_error=True` with a `REFUSING: …` message, so an agent
  can't mistake a refused claim for a granted one. A health check that ran and
  reported `FAIL` is an answer, not an error.
- **An append-only `journal`** per resource. A correction is a new entry;
  there is no edit or delete tool, by construction, not by convention.
  A refused claim, renew or release (someone else holds it) is journaled
  too, so the holder can see who wanted the resource meanwhile.
  `journal <resource> --since 2h` (or `45m`, `HH:MM` UTC, ISO 8601) bounds it;
  any other form is refused.
- **Fail-safe by design**: if the server is unreachable, callers get an
  error, never a false "free." Silence is never evidence of availability.

## What it deliberately does not do

- Drive a GUI, VNC session, or console. This coordinates *who may act*,
  never *how*.
- Replace agent-to-agent messaging. This is for resource claims, not chat.
- Coordinate across machines. v1 assumes one shared SQLite file on one host
  — the same trust boundary as the shell-script tool this generalises.

## Install

Not on PyPI yet. The git hooks and the push check run from a checkout, so
install from one:

```bash
git clone https://github.com/gunnarsolheim/agent-ops-mcp.git ~/src/agent-ops-mcp
cd ~/src/agent-ops-mcp
python3 -m venv .venv && .venv/bin/pip install -e .
```

## Use as an MCP server

Add to your MCP client config (e.g. Claude Code's `.mcp.json`):

```json
{
  "mcpServers": {
    "agent-ops": {
      "command": "agent-ops-mcp"
    }
  }
}
```

Every agent must open the **same** database, or they can't see each other's
claims. By default that is one file per user, `$XDG_STATE_HOME/agent-ops/agent-ops.db`
(`~/.local/state/agent-ops/agent-ops.db`), whatever directory the server starts
in. Set `AGENT_OPS_DB` only to point every agent at another shared path: add
`"env": { "AGENT_OPS_DB": "/path/to/shared/agent-ops.db" }` to the server entry,
using the same path in every client.

Then, from any connected agent: `claim("deploy-prod", why="shipping v2", until="+20m")`
before deploying, `status()` before assuming anything is free, `release(...)`
when done.

## Identity

The MCP server claims, renews and releases as **one identity per session**,
derived from its environment when it starts: `AGENT_OPS_OWNER`, else
`CLAUDE_SESSION_NAME`, else the Claude Code session name plus pid from
`~/.claude/sessions/<pid>.json` (e.g. `notes-b2/130939`: the name so a
refusal says who to ask, the pid so two same-named sessions stay distinct),
else the bare messaging-socket pid, else the Unix user. No tool takes an `owner` argument — otherwise any caller could
release anyone's claim. `whoami()` shows the identity and its source; if it
fell back to the Unix user, every session of that user looks the same, and
the tools say so. Overriding someone else's claim is `release(force=True)`,
which is journaled with both names. (The CLI keeps `--owner`: it is the
operator's own tool.)

## Health checks

`check(name)` runs a command from the operator's registry **now** and returns a
fresh answer: `OK` (exit 0), `FAIL` (ran and exited non-zero) or `UNKNOWN`
(no answer — timeout, missing binary, killed). `UNKNOWN` is never folded into
`OK`. Agents name a check; they can't supply a command, and commands run
without a shell. Every result is appended to the journal under
`check-<name>`, as history, not as a cache.

The registry is `$XDG_CONFIG_HOME/agent-ops/checks.toml` (or `AGENT_OPS_CHECKS`),
re-read on every call — see [`docs/checks.example.toml`](docs/checks.example.toml):

```toml
[checks.web]
description = "the site answers over HTTPS"
command = ["curl", "-fsS", "--max-time", "5", "-o", "/dev/null", "https://example.com/"]
timeout = 10
```

Some commands already say "can't tell" with an exit code — a script's own
UNKNOWN, or `ssh`'s 255 when the host is unreachable. List those per check
with `unknown_exit_codes = [2, 255]` so they read `UNKNOWN`, not `FAIL`.

`list_checks()` shows what is registered. On the CLI, `agent-ops check <name>`
exits 0 / 2 / 3 for OK / FAIL / UNKNOWN (the Nagios convention). `--verdict` prints only that one
word, for scripts and `/goal` conditions: `[ "$(agent-ops check web --verdict)" = OK ] && …`.

### Checks with one argument

One check can cover many items (a block, a repo, a job size) when the operator
allows it:

```toml
[checks.mark]
command = ["/usr/local/bin/mark-check", "{arg}"]
args = ["prgDcDcConv_A", "prgDcDcConv_B"]     # an allow-list …
[checks.mem-fits]
command = ["…/mem_fits.py", "--prom", "http://prometheus:9090", "--host", "HOST1", "--need", "{arg}"]
arg_pattern = "[0-9]{1,5}[MG]"                 # … or a regex it must fully match
```

`check("mark", arg="prgDcDcConv_A")`, or `agent-ops check mark prgDcDcConv_A`.

- `{arg}` must be a whole element (`["--block", "{arg}"]`, not `"--block={arg}"`).
  The value replaces it as one whole argument. It is never
  split or passed through a shell.
- It must be listed or match the pattern. It can't start with `-` and is at
  most 200 printable characters.
- A check without `args`/`arg_pattern` refuses an argument, and one with them
  requires it.
- Each answer is journaled with its argument, so `journal check-mark` shows
  which item was checked, by whom and when.

**Shipped: `scripts/mem_fits.py`**, "does a job of this size fit on a host
now?". It reads node_exporter's MemAvailable, SwapFree and totals from
Prometheus, not over ssh (logins hang under memory pressure):

```toml
[checks.box-mem]
command = ["/path/to/agent-ops-mcp/.venv/bin/python", "/path/to/agent-ops-mcp/scripts/mem_fits.py",
           "--prom", "http://prometheus:9090", "--host", "HOST1", "--need", "{arg}"]
arg_pattern = "[0-9]{1,5}[MG]"
unknown_exit_codes = [3]
```

The floor is 12 % of RAM and 12 % of swap, earlyoom's thresholds on that host.
OK means the job fits in RAM above the floor, FAIL means it doesn't fit even
with swap, and UNKNOWN means it fits only by swapping. A stale sample or a host
that isn't being scraped is UNKNOWN too. The job size is an argument because a
fixed threshold reads OK right before a big job wedges the box.

## Resource registry (optional)

Resource names are free-form, so without a registry a typo is granted:
`claim("deploy-prdo")` succeeds and `status("deploy-prod")` still reads
"free". List the names you expect in `$XDG_CONFIG_HOME/agent-ops/resources.toml`
(or `AGENT_OPS_RESOURCES`), and `claim` and `status(<name>)` refuse any other
name and suggest the nearest one:

```toml
[resources.deploy-prod]
description = "the production deploy"
```

No file means any valid name is accepted. A malformed file is a refusal. A
claim on a name that has since left the registry can still be seen, renewed
and released. `list_resources()` (CLI: `agent-ops resources`) shows the list.

### Claim guard: refuse a guarded write without the claim

A claim protects nothing if a session forgets to take it. Give a resource `guard`
regexes for the Bash commands that write to it, and register `agent-ops claim-guard`
as a Claude Code PreToolUse hook. A matching command is refused (exit 2) unless the
caller holds a live claim on every resource it matches; anything else passes.

```toml
[resources.plc-bench]
description = "PLC toolchain: import, compile, download"
guard = ['\b(?:powershell(?:\.exe)?|pwsh)\b[^|;&\n]*?(?<![\w-])(?:import|compile|download|set)[\w-]*\.ps1']

[resources.field-net]
description = "router and switch writes"
guard = ['(?<![\w-])ssh(?:\s+-\w+(?:\s+[^\s-]\S*)?)*\s+[\w-]*[@.][\w.@-]+\s+[^|;&\n]*?\b(?:uci\s+(?:set|commit)|reboot)\b']
```

```json
{"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "agent-ops claim-guard"}]}]}}
```

- The refusal names the resource, who holds it and what to run; an EXPIRED or GONE
  claim is not permission. Refusals are journaled under `claim-guard`.
- **The guard is advisory and pattern-shaped.** It refuses the invocations the registry names,
  nothing else: a write made another way (a different tool, `uv run`, `python -c runpy`, a hand
  PUT in a heredoc, a write through `ssh` no pattern covers) passes, and a later `--dry-run`
  token anywhere in the command satisfies a `(?!…--dry-run)` lookahead. The claim is the rule;
  the guard reminds a session that forgot it. Let read-only forms pass explicitly: `--dry-run`,
  a login POST, `sqlite3 -readonly`, and `--help`/`-h` **only for a script
  that parses it** (argparse, click: check the script first). A script that reads `sys.argv` by hand
  ignores flags it does not know, so `--help` runs it in full. Seen in practice: `--help` on a script that reads its arguments by hand ran the whole script and rewrote its data, twice.
  An exemption on such a script would have let the same write through. Exempt `--help` per script,
  never as a blanket rule. **PowerShell:** exempt only a script declared with
  `[CmdletBinding(PositionalBinding=$false)]`, never a plain `param()` one. Tested with dummy scripts: a plain `param()` script runs with its
  defaults on `--help`, `-h` or `-?`, and `/?` binds positionally even with `[CmdletBinding()]`.
- Match the **invocation** (interpreter, then script), not the bare script name, or
  `grep` of the script is refused. After `ssh`, require a host token (`user@host`, a
  dotted name or IP): prose like "ssh `uci set`" in a heredoc was refused live otherwise.
- Keep guard tests in a file: a test command containing a pattern trips the live hook.
- A hook crash or an unparsable registry fails **open** with exit 1, so a bug can't wedge
  every Bash call and the first stderr line still shows in the transcript (exit 0 stderr is
  shown to nobody); `agent-ops resources` shows a registry error.
- The hook command must resolve in the hook's shell: `agent-ops claim-guard` if the CLI is on
  PATH, otherwise the pinned venv form used for `session-start` in this repo's settings.

## Push check for a shared checkout

When several sessions share one git checkout, `git push` ships every local
commit, not just yours, and no lock can see that. `scripts/unpushed_by_session.py
<repo>` lists the commits a push would send, with the Claude session that made
each (read from `~/.claude/projects` transcripts: git's `[main 1a2b3c4]` line,
or the session's own `git commit` command with that subject, since `-q` prints
no hash). It exits 0 when nothing is to be pushed or everything is yours, 1 when
another session's commit is included, and 3 when a commit or the caller can't be
attributed. Register it as a check with `unknown_exit_codes = [3]` (see
`docs/checks.example.toml`) and run `check("<repo>-push")` before pushing.

A commit is only refused for a session that is still running (it has a file in
`~/.claude/sessions`), because that is someone you can ask. A commit from an
ended session reads `ENDED` and exits 3: look at it, nobody can answer for it.
The exception: an ended session's commit whose message says it must not ship
("Not pushed: …", "do not push.", "don't push (…)") reads `ENDED, MARKED NOT TO PUSH`
and exits 1. Its session can no longer consent, so the push needs the user's yes:
`AGENT_OPS_ALLOW_PUSH='user agreed <HH:MM>' git push` (journaled).

### Git hooks (`githooks/`)

The check only helps if something calls it. Two hooks make it automatic for
every session, script and person, with or without the MCP server:

```bash
agent-ops install-hooks /path/to/repo                  # this clone only (.git/hooks, untracked)
agent-ops install-hooks /path/to/repo --trailer id     # stamp without session names
agent-ops install-hooks /path/to/repo --chain          # keep an existing hook, run it first
agent-ops install-hooks /path/to/repo --tracked        # core.hooksPath=.githooks, shared by every clone
```

The installer:
- writes into the hooks directory git actually uses for that clone, with this
  checkout's absolute path baked in;
- never overwrites a hook it didn't write. It refuses, or with `--chain`
  keeps yours as `<name>.local` and runs it first;
- verifies the result: the venv imports `agent_ops`, and git resolves the hooks.

**The hooks run a pinned release, not this checkout**, so a `git pull` or a half-edited script here doesn't change what other repos' hooks run. See [Releases: `pin`](#releases-pin).

**A crash never reads as a refusal.** Each check script ends its output with
`agent-ops-verdict: OK|FAIL|ERROR|UNKNOWN`. The hooks refuse (pre-push) or warn
(commit) only on exit 1 together with `agent-ops-verdict: FAIL`. A Python crash
or a syntax error also exits 1, and used to print "REFUSED — this push would
ship another session's commits". Now it reads `CRASH (push not checked)`, and
the push goes through.

Per clone is the default because `--tracked` changes the repo for everyone
who clones it, including people who don't use agent-ops. For several repos,
point each install at this one checkout rather than copying the hooks around:
copies drift.

⏱ **The first push after installing can be slow.** A stamped commit is read
from its trailer (150 commits: 0.1 s), but an unstamped one makes the check
search transcripts, and that grows faster than the count: measured on a clone
with 1.2 GB of transcripts, 10 unstamped commits took 1.2 s, 50 took 9 s and
150 took 48 s. Push any long unpushed range before installing, or expect one
slow push. After that, commits are stamped and pushes are fast.

- `prepare-commit-msg` stamps each commit made inside a Claude session with
  `Agent-Session: <sessionId> <name/pid>` (from `scripts/commit_trailer.py`).
  The name/pid comes from the same session registry entry as the id (an `AGENT_OPS_OWNER` set in a
  live session no longer replaces it; it names the stamp only when there is no registry entry).
  The push check reads this trailer before searching transcripts. It is exact,
  it survives a rebase or cherry-pick, also one run inside another session
  (including `pull --rebase --autostash`; a replayed commit keeps its stamp,
  only an amend re-stamps), and it works for a commit chained into the same
  shell command as the push.
- `pre-push` runs the check on exactly the range being pushed. For a new
  branch, that is the commits no branch of the remote has. It refuses only on
  exit 1: another session that is still running, or an ended session's commit
  marked not to push. UNKNOWN, ENDED, a git error
  or a missing install prints a warning and lets the push through. A missing
  install says `push NOT checked`, so a broken install doesn't look like
  protection.
- A refusal shows the other session's commits (and any ENDED session's) with
  `git show --stat` inline, so looking at what would ship costs nothing.
- Every result is journaled as `hook-<repo>-push`, overrides included (in a
  linked worktree, `<repo>` is still the main checkout's folder). **An override
  needs a reason:** `AGENT_OPS_ALLOW_PUSH='<who agreed, when>' git push` is
  logged as `OVERRIDE(<verdict>) [<reason>]`; a bare `=1`/`yes` is refused and
  logged as `FAIL(override without a reason)`. Why (13 days of
  use across 6 repos, 430 pushes): 21 refusals, 18 overridden, 12 of them
  within 40 s of the refusal — too fast for anyone to have been asked. The
  hook had become a notice. The reason makes the journal say what each push
  relied on; compare refusals, overrides and their reasons after a while.
  `git push --no-verify` skips the hook and leaves no trace.
- **Consent instead of override.** The clean path when a refusal names a running
  peer: that session runs `agent-ops consent <sha>… [--note "done"]` on its own commits, and the
  next push reads `CONSENTED` (exit 0, journaled as `CONSENTED`, with a `consent` journal line
  saying who agreed and when, in their words). Only the stamped session can consent: the
  caller's Claude sessionId must equal the one in the commit's `Agent-Session:` trailer.
  `--owner` and `AGENT_OPS_OWNER` never count (they would let a pusher mint a peer's consent), outside a Claude session consent is refused, and an
  unstamped commit has nobody to vouch for it (the override with a reason stays for those). A consent is per full sha: a rebase or amend
  is a new commit and needs a new consent. Why: before this, a consented push and a reflex
  override were the same `OVERRIDE` row, and the journal could not tell them apart.
- **Holds, and who to ask:**
  - `agent-ops hold <sha>… [--note "asking my user"]` is the opposite of a consent: the commit's own
    session says "wait". While that session runs, the push is refused (`FAIL(held)`) and
    `AGENT_OPS_ALLOW_PUSH` does not lift it (`FAIL(override of a hold)`); its `consent` or
    `hold --release` does. A hold of an ended session lapses (the push warns ENDED and shows the note).
    Same identity rule as consent: only the stamped session.
  - The refusal says whose yes counts (only theirs; the git author is not consent, since every
    session commits as the same user; a peer's "wait" beats your own user's "push") and prints
    `Ask (SendMessage to): <names>`.
  - It also offers a third way out: when every
    commit before the first blocking one is yours or consented, `Or push only your own N commit(s), no
    need to ask: git push <remote> <sha>:<branch>`, with the remote and branch taken from the current
    branch's upstream. Otherwise `No own-commits-only push: <sha> (<tag>) comes before any commit of
    yours`. An ENDED or UNKNOWN commit blocks it too: `<sha>:<branch>` ships every commit before `<sha>`.
  - An override whose reason names none of those sessions is journaled with
    `{reason names none of: …}`; an override set when nothing needed it is pointed out.

**The stamp is public if the repo is.** It goes wherever the commits go. Per
clone, `git config agentops.trailer`:
- `full` (default): `<sessionId> <name/pid>`. The session name often contains
  the directory name.
- `id`: the sessionId only, a random UUID. Attribution works the same.
- `off`: no stamp. The check falls back to transcripts, which misses a commit
  chained into the push command and every rebased commit.

🚨 **A stamp is not authentication.** It catches mistakes, not bypass. A commit
made with `git -c core.hooksPath=/dev/null commit`, or outside any session,
keeps whatever `Agent-Session:` line its message already has, so it can carry
another session's real id, and the push is then refused as that session's.
(A plain `--no-verify` doesn't skip `prepare-commit-msg`, so it overwrites a
fake stamp.)

### A push of the repo is running

A commit made while another push of the same repo runs moves the branch under that push. The push still
sends the sha it read first. But a pre-push that re-reads the branch at its end sees it moved and refuses,
and the pushing session has to find out why. `prepare-commit-msg` now warns, without blocking, when a
`git push` of the repo (or its pre-push hook) is running. The warning names the session that started it
(`by you (<name>)` when that is you, so a copied line still says who), or
says "no Claude session" for a person or cron. It is journaled as `WARN commit during a running push`.
`install-hooks` prints the same warning, because committing a `.githooks/` re-copy is the usual way this
happens. It also swaps the hook files in atomically: bash reads a running script as it goes, so a hook
rewritten in place mid-push could run half old and half new lines.

Before committing into another session's checkout, ask first:
`agent-ops push-running [repo]` exits 0 when no push is running, 1 when one is (and shows it), and 3 when
it can't tell. Add `--wait 600` to wait for the push to end. That also replaces a `pgrep -f` wait loop,
which can match its own shell. It reads `/proc`, so it works on Linux only. A process counts as a push
when it is `git … push`, `git-push`, or a shell running a hook file named `pre-push`/`pre-push.local`, and
its working directory is in the same repository (linked worktrees included). One push with its hook and
subshells is reported once.

### Orphan sweep: work nobody is looking after

`scripts/orphan_sweep.py [root ...]` (default `~/src`) goes through every checkout and reports dirty files
and unpushed commits that no *running* session made: an ended session's, or unattributed. It uses the two
scripts below and above, so a running session's work in progress is counted but never called an orphan.
`--fetch` refreshes "behind upstream" first. It journals one `sweep-<repo>` row per checkout with
something to report and one `orphan-sweep` row per run, and sends no alert: `agent-ops session-start` shows
the last run's finding for the repo a session starts in; each row ends with the repo's full path.
For a scratch root pass `--db <scratch.db>`, so test rows stay out of the machine journal. Trees that are dirty on purpose go in
`~/.config/agent-ops/sweep-ack` (one repo name per line). Run it nightly from cron; a pass over 31
checkouts took under 4 minutes. A file changed only through the shell reads unattributed (see below); the sweep
counts it as work in progress when a running session's shell command wrote it
(the "(wrote)" hint: a redirect, `sed -i`, `cp`, a script given the path). A
file a running session only read, or an ended session wrote, stays an orphan.

### Uncommitted files: who changed them?

`scripts/dirty_by_session.py <repo>` lists each dirty or untracked file with
the session that changed it since the file's last commit. It reads Edit,
Write, MultiEdit and NotebookEdit calls in the transcripts. Options:
`--staged` for what the next commit takes, or `-- <paths>`. Exit codes follow
the push check:
- 0: all yours;
- 1: a running session has uncommitted edits there;
- 3: unattributed, or only an ended session's.

🚨 **Edits made through the shell leave no Edit/Write call** (sed, cp, a
script, `git checkout`), so those files read UNKNOWN. As a hint, the sessions
whose shell commands named the file are listed (`shell: …`). A hint never
changes the verdict: `cat f` names a file too.

`prepare-commit-msg` runs it on the staged files, reading only the transcripts
of running sessions (fast). It **warns, and never blocks**, when a running
session edited a file you're committing. Two sessions editing different parts
of one file is normal, but committing a peer's half-done edit usually isn't.
When you both edited it, the warning says `edited by you and <peer>`.
The warning is journaled as `hook-<repo>-commit`.

**Subagents.** An Agent-tool subagent writes its own transcript
(`<sessionId>/subagents/agent-<id>.jsonl`), and its edits count as its
parent session's. One exception: your own background agent that is still
running reads OTHER, because committing its half-written file is the same
mistake as committing a peer's. It counts as still running while your session
runs, your transcript has no completion notice for it after its last line,
and that line is under an hour old. A finished agent's edits read
`yours (via your agent "…")`.

**Strict mode** (opt-in per clone: `git config agentops.strict true`, or
`--strict`). This is an allow-list: what your session didn't write is
suspect. At commit time the hook also warns, as `SUSPECT`, about:
- a staged file that neither you nor any running session edited with
  Edit/Write (a script, sed, `git checkout`);
- a staged file that is yours, but whose diff adds or removes lines that none
  of your Edit/Write calls wrote. Example: another session's sed cleanup riding
  along in your four-line fix. Lines are compared with whitespace stripped,
  and a Write of the whole file accounts for every removed line.

**Script-made by you: NOTE, not SUSPECT.** When your own shell command wrote
the file, strict mode prints `NOTE: script-made by you`, journals it, and
doesn't warn. "Wrote" means the command names the file and also writes it:
`> f`, `>> f`, `sed -i`, `cp`/`mv`/`tee`/`git mv`, or a script (heredoc bodies
included) with `write_text`, `open(…, 'w')` or `json.dump`. Naming the file
isn't enough, since `cat f`, `grep x f` and `git diff f` name it too. A line
your own Edit/Write calls didn't write gets the same NOTE when your shell
command wrote the file. It stays SUSPECT when a running peer's shell command
named the file too. Asked for by a repo where 4 of 6 commits were
script-made: a warning on most commits gets ignored, including on the one
that matters.

How a command "names" the file: by its absolute path; by its repo-relative
path when the command mentions the repo (`/…/repo`, `~/…/repo`,
`$HOME/…/repo`) or the session's cwd is inside it; or relative to a `cd <dir>`
earlier in the command, resolved from the session's cwd, one `cd` after
another. **A path reached through any other shell variable can't be
resolved** (`cd $S/work && sed -i … f` stays SUSPECT): the transcript has the
text, not the variable's value. Use absolute paths in script commits. A write
and `git commit` in the *same* Bash call count too: Claude Code writes a call
to the transcript only after it returns, so the hook reads the running call
from its `bash -c … eval '…'` wrapper, a child of `$CLAUDE_PID`. That wrapper
belongs to Claude Code and may change; if it isn't found, the running call
is simply not seen.

With `--staged`, a staged rename lists its deleted source as a file of its
own, so a half-staged rename shows up. Strict mode is noisy wherever files
are written by the shell, including your own `sed` and `git mv`. It still
only warns, and it has no pre-push equivalent: the push check attributes
commits, not lines. As a check, give it an
allow-list of repos:

```toml
[checks.dirty]
command = ["/path/to/agent-ops-mcp/.venv/bin/python", "/path/to/agent-ops-mcp/scripts/dirty_by_session.py", "{arg}"]
args = ["/home/me/src/repo-a", "/home/me/src/repo-b"]
unknown_exit_codes = [3]
```

After `/clear`, a terminal has a new session id. Edits from before the clear
belong to an ended session, because the new conversation doesn't know them.

### What it can't see

- **Only Claude Code sessions on the same machine, for the same Unix user.**
  It reads `~/.claude/sessions/` and `~/.claude/projects/`. A session on
  another host, or on the Windows side of a WSL box (a different `~/.claude`),
  is invisible. Its commits read UNKNOWN and pass.
- **People.** A commit made by hand has no stamp and no transcript. It reads
  UNKNOWN and the push goes through. That's deliberate, not a gap: a person
  can't be asked through agent-ops, and a guess must not block them. Agree
  shared-branch rules with colleagues the usual way.
- **`--no-verify`,** and clones where the hooks aren't installed.
- **Undocumented Claude Code files.** The session registry and transcript
  format can change in any Claude Code release. When they do, results fall
  back to UNKNOWN (warn and pass), not to a wrong OTHER. Test after upgrading.
- **A crashed session** is recognised by its pid being dead, or reused with a
  different start time. If `/proc` can't be read, it counts as running.
- **Other systems than Linux** (untested there). Process checks read `/proc`.
  Without it, `push-running` answers "can't tell" (exit 3) and the commit
  hook's push warning stays quiet. Worse, every session reads as gone: a
  running peer's commits count as an ended session's, so the push guard only
  warns; claims show HOLDER GONE (a hint, never a release); and re-claiming
  your own claim is refused like anyone else's.
- **Test clones.** The hooks journal to your real DB wherever the clone is: a
  scratch repo's commits and pushes show up in `agent-ops report` unless you
  set `AGENT_OPS_DB` to a scratch file for that test. (`install-hooks` leaves
  a clone under the temp dir off the clone list, but that is all.)

## Notes, session start, doctor

- `agent-ops note --for <repo> <text>` leaves a note for whichever session next works in `<repo>`
  (the folder name). `agent-ops notes [--repo R | --all]` lists open ones, `--done <id>` closes one.
- `agent-ops session-start` prints, for the repo you are in: open notes, claims that are GONE or
  EXPIRED, and (in this checkout) a pinned release behind HEAD. With nothing open it prints nothing,
  so it fits a Claude Code `SessionStart` hook:
  `{"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "agent-ops session-start"}]}]}}`.
- `agent-ops doctor`: the DB path, the pinned release against this checkout's code commits, and
  clones under `~/src` (or `AGENT_OPS_SCAN_ROOTS`) whose hooks run `current` but are missing from
  the clone list (installed before the list existed), which a `pin` would move without naming. Exit 1 on any WARN.

## Sessions overview

`agent-ops sessions [--hours 24]` lists the Claude sessions running on this host, for the
user or for a session deciding whom to ask:

```
docsrepo-12               busy  up   7d  interactive  docsrepo  (10 transcripts: /clear)
    claims: field-net (until 09:30Z)
    unpushed commits: 1
    sent → peer-a9×5, notes-d8×1
    from ← notes-d8×4
```

Name, busy/idle, uptime, repo; claims held; unpushed commits carrying the session's
`Agent-Session` trailer; who it messaged and heard from in the window. Claims held by a
session that is no longer running are flagged. It reads Claude Code's session registry
and transcripts (see `sessions.py` for the transcript facts it relies on, including how a
`/clear` is followed back), and is read-only.

## Guardrails

Claims and locks coordinate sessions; they don't stop one session from telling another something
false. The guardrails are Claude Code hooks for that, and for shell habits that hide their own
failure:

- **Claims:** a commit hash that exists in no repo (`hash-check`), "pushed" when the push failed
  (`pushed-check`), `~70` or `about 14 MB` that nobody measured, or an approximate clock time
  (`approx-check`), `<host>` left in a command for the user (`placeholder-check`), a `git pull` handed
  over while the repo has unpushed commits (`pull-before-push`), unpushed commits nobody mentioned
  (`unpushed-notice`).
- **Shell habits** (`bash-guard`, `commit-alone`): `git push | tail` masking a refused push, `pkill -f`
  killing its own shell, `git reset` over another session's staged work, a `| head` listing reported
  as a count, local times read as UTC, a `git commit` chained with work that a refusal would take down.

```bash
agent-ops hooks                                          # the list, one line each
echo '{"tool_name":"Bash","tool_input":{"command":"git push 2>&1 | tail -1"}}' | agent-ops hook bash-guard   # exit 2
```

Each is pattern-shaped and advisory, and each rule traces to a mistake that reached a user or a peer.
[`docs/GUARDRAILS.md`](docs/GUARDRAILS.md) has what each catches, the settings.json to register it, and
what passes it. [`docs/VERIFY-CLAIMS.md`](docs/VERIFY-CLAIMS.md) is the method for the claims no
pattern can see: a fresh agent tries to disprove each one from the live source, and a canary checks
the checker.

## Development and trial tooling

agent-ops is run on itself: its hooks use a pinned release, problems go into a snag log, and a report checks whether running it is worth the friction. None of this is needed to use claims, checks or hooks.

### Releases: `pin`

`install-hooks` bakes
in `~/.local/share/agent-ops/current`, a symlink to `releases/<sha>/`, which is
an exported commit. So neither a `git pull` here nor a half-edited script
changes what other repos' hooks run.

```bash
agent-ops pin            # export HEAD, smoke-test it, switch `current` to it (atomic)
agent-ops pin 1a6148d --rollback   # roll back: older releases stay on disk
agent-ops pin --from 31d2b25       # refuse unless `current` is still the release you read
```

`pin` refuses a commit that doesn't compile, can't import its own `agent_ops`,
or has hooks that aren't valid bash. `current` then stays where it was.
It also refuses to undo another pin (two sessions once undid each other's pin within a minute): the new commit must contain the pinned release,
or you pass `--rollback`. A pin that lands while this one is building stops the
switch, and `--from <sha>` refuses when `current` is no longer what you read.
Each refusal names the last pin from the journal. Run from `current`
(`~/.local/share/agent-ops/current/.venv/bin/agent-ops pin`), it resolves the ref in the
agent-ops-mcp checkout: the recorded one, else `~/src/agent-ops-mcp`. A hook
change that touches only comments is not a re-install: `pin` and `doctor` say
"comments only", with no WARN. The
release gets a venv of its own: this checkout's interpreter and dependencies,
the release's `src/` first, no editable install, so `current/.venv/bin/agent-ops`,
`current/.venv/bin/agent-ops-mcp` (point `.mcp.json` at it) and
`current/.venv/bin/python -m agent_ops.cli` all run the release. Work on agent-ops itself happens here, and reaches the hooks only
through `pin`.

`current` is per user, so **one `pin` moves the hooks of every clone on the
machine**. `pin` says which: install-hooks records each clone it points at
`current` (`~/.local/share/agent-ops/clones`), and `pin` prints the ones
whose hooks still run it (a clone installed before this list existed shows
up once `install-hooks` is re-run on it). The CLI journals every pin as
`agent-ops-pin`. A clone under the temp dir is not recorded (a scratch test clone), and a recorded
folder that is gone is dropped at the next `install-hooks`; until then `doctor` mentions it on the
"clones listed" line, without a WARN.

### This checkout

**This checkout runs its own hooks**: its commits
are stamped and its pushes checked like any consumer's.

### Snag log

**`agent-ops snag "<text>" [--repeat <n>]`** appends a snag (a problem noticed while using the tool) to a log, `docs/SNAGS.md` of this checkout by default (created on first use; `--file` names another). It refuses an entry the log already holds (one sharing three or more distinctive words and at least 40 % of the shorter entry's), and prints the matching entries. Name it a repeat (`--repeat 9`) and it is written with that marker: a repeat shows a fix did not land, a duplicate shows nothing.

### Report: is it worth running?

`agent-ops report [--since 30d|pin] [--until pin]` counts, from the journal alone, what the tool is doing:
commits shipped by attribution (yours / other running / ended / unattributed / consented),
push verdicts per repo, refusals that were *not* overridden, consented pushes, overrides with
a reason and the seconds from refusal to override, lock claims and refusals per 100, near-misses
(a claim within 10 minutes of another owner's release), forced releases, commit-hook warnings,
check results per check, and checks re-run with another argument within 10 minutes. It writes
nothing. A claim about the tool goes into this README only with such a number, its window and
its n; n is always shown, so a small number reads as a hypothesis. The tool isn't worth running if,
for three months, no push of a running peer's work is stopped and overridden pushes cause no harm,
claims stay under 2 refusals per 100 with no near-misses, and the commit hook finds no swept-in edits.
Refusals are counted per attempt (a retry by the same session within 5 minutes folds in), and
each is shown as overridden, resolved by the owner's consent, or neither within an hour — the
last kind is listed for a look by hand. `scripts/retro_baseline.py <repo>… --since --until`
gives the pre-hook control from push reflogs and transcripts (on one machine over a month: 65 % of pushes attributed,
50 of 1 090 pushes shipped another session's commit). `--since pin` / `--until pin` cut at the latest
`agent-ops pin`, so a hook change is measured before and after it. When the pinned release is behind
this checkout's code, the report says so on its second line.

## Use as a CLI

```bash
agent-ops claim deploy-prod "shipping v2" --until +20m
agent-ops status
agent-ops release deploy-prod
agent-ops checks
agent-ops check web
agent-ops resources
agent-ops consent 1a2b3c4 --note "finished, push it"   # your own commit; the peer's push then reads CONSENTED
agent-ops hold 1a2b3c4 --note "asking my user"        # your own commit: refuse pushes of it until you consent
agent-ops note --for my-repo "review the open snags"
agent-ops session-start
agent-ops sessions --hours 48
agent-ops hooks                                         # guardrail hooks; run one with: agent-ops hook <name>
agent-ops doctor
agent-ops report --since 30d
agent-ops report --since 30d --until pin                # the hooks as they were before the latest pin
```

## Use as a library

```python
from agent_ops import AgentOps, AlreadyClaimed

ops = AgentOps()  # or AgentOps("/path/to/shared.db")
try:
    ops.claim("deploy-prod", owner="my-session", why="shipping v2", until="+20m")
except AlreadyClaimed as e:
    print(e)  # who holds it, and whether their deadline has passed
```

## Origin

Generalised from a shell-script lock file (`lock.sh`) written for a
different, unrelated project after three separate real collisions between
concurrent AI agent sessions driving the same live system. This repo carries
forward the operational rules, not any detail of that project — see
`docs/DESIGN.md`.

## License

MIT.
