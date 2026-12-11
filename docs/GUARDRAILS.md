# Guardrails: hooks for an agent's claims and shell habits

Claude Code hooks that catch two kinds of mistake an AI coding agent makes over and over:

- **Unverified claims leaving the session**: a commit hash typed from memory, "pushed" when the push
  failed, "~70 files" when nobody counted, a command handed to the user with `<host>` still in it.
- **Shell habits that hide their own failure**: a `git push | tail` that reads as success when the push
  was refused, a `pkill -f` that kills the agent's own shell, a truncated listing reported as a count,
  a local time written down as UTC.

Each rule was written after the mistake reached a user or a peer session and cost a correction. A
written instruction ("check before you say it") had usually been in the agent's context at the time,
so these are mechanical. The [verify-claims method](VERIFY-CLAIMS.md) covers the claims a pattern
can't see.

**All of them are pattern-shaped and advisory.** They read text (a command, a reply, a message), not
what the shell will do or what is true. Each section below says what passes. A guardrail reminds a
session that forgot; it is not a sandbox.

## Install and register

The hooks ship with the package (see the [README](../README.md#install)). `agent-ops hooks` lists them:

```text
  bash-guard         PreToolUse [Bash]              risky shell habits: …
  commit-alone       PreToolUse [Bash]              a git commit runs in its own Bash call, …
  hash-check         Stop + PreToolUse [SendMessage] every commit hash in a reply or peer message exists in a git repo
  pushed-check       PreToolUse [SendMessage]       a peer message that says "pushed" is true for its commits
  approx-check       PreToolUse [SendMessage]       no placeholder or unmeasured figures …
  placeholder-check  Stop                           no placeholders … in commands for the user
  pull-before-push   Stop                           no `git pull` handed to the user while the repo has unpushed commits
  unpushed-notice    Stop                           tell the user (never blocks) when the session's repo has unpushed commits
```

`agent-ops hook <name>` runs one: it reads the hook's JSON payload on stdin, as Claude Code sends it.
Register them in `~/.claude/settings.json` (every project) or a project's `.claude/settings.json`.
All of them at once:

```json
{
  "hooks": {
    "PreToolUse": [
      {"matcher": "Bash", "hooks": [
        {"type": "command", "command": "agent-ops hook bash-guard"},
        {"type": "command", "command": "agent-ops hook commit-alone"}
      ]},
      {"matcher": "SendMessage", "hooks": [
        {"type": "command", "command": "agent-ops hook hash-check"},
        {"type": "command", "command": "agent-ops hook pushed-check"},
        {"type": "command", "command": "agent-ops hook approx-check"}
      ]}
    ],
    "Stop": [
      {"hooks": [
        {"type": "command", "command": "agent-ops hook hash-check"},
        {"type": "command", "command": "agent-ops hook placeholder-check"},
        {"type": "command", "command": "agent-ops hook pull-before-push"},
        {"type": "command", "command": "agent-ops hook unpushed-notice"}
      ]}
    ]
  }
}
```

The command must resolve in the hook's shell: `agent-ops` if the CLI is on PATH, otherwise the full
path to the venv's `bin/agent-ops`. `SendMessage` is the tool one session uses to message another; the
peer-message hooks only matter where sessions talk to each other.

### The protocol, as these hooks use it

| verdict | output | exit | effect |
|---|---|---|---|
| block | reason on stderr | 2 | PreToolUse: the tool call is refused and the model sees why. Stop: the turn continues with the reason, so the reply is revised before it stands. |
| warn | `{"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "…"}}` on stdout | 0 | the call runs; the model gets the note |
| notify | `{"systemMessage": "…"}` on stdout | 0 | shown to the user; nothing is asked of the model |
| pass | nothing | 0 | |

- **A Stop hook never blocks twice in a row.** When `stop_hook_active` is set (the turn is already
  continuing because of a Stop hook), the reply checks pass, so a hook that is wrong cannot loop.
- **The reply is read from two places.** The transcript's assistant text since the last typed user
  message, plus `last_assistant_message` from the payload. When Stop fires, the transcript does not
  always hold the final reply yet; a hook that read only the transcript checked an earlier block, on
  every run, without anyone noticing.
- **Fails open.** Bad JSON on stdin passes. A crash in a hook prints `<hook>: skipped (<error>)` on
  stderr and exits 0, so a bug can't wedge every tool call. (The claim guard exits 1 instead, which
  shows the first stderr line in the transcript; these hooks keep the behaviour they were trialled with.)
- **Escape markers.** Several checks accept a marker in the text for the case the pattern gets wrong:
  `[nohash]`, `[nopushcheck]`, `[approx-ok]`, `[placeholder-ok]`, `[pull-ok]`. A PreToolUse hook has no
  `stop_hook_active`, so without a marker a correct but unfindable value would block every retry. The
  marker is visible in the message, so its use can be counted and questioned.
- **Testing a Bash guard.** Keep test commands in a file (as `tests/test_guardrails_bash_guard.py` does).
  A test command typed into a live session is itself a Bash call, and the live guard refuses it.

---

## bash-guard

PreToolUse on Bash. A list of rules over the command text. The first BLOCK rule that matches refuses
the call; all WARN rules that match are joined into one note.

**A refused Bash call runs nothing.** Not the steps before the blocked one, not the steps after. Every
block message says so, because a session that doesn't know this reports the other steps as done.

### BLOCK rules

| rule | catches | the incident shape | passes |
|---|---|---|---|
| push into a pipe | `git push … \| tail` (also after `timeout N`, with `2>&1`) | The pipe's exit code is the filter's. A push refused by its pre-push hook read as exit 0, and the session reported it pushed. | `git push > log 2>&1; echo "git push exit $?" >> log`; `git push \|\| …`; prose: `echo "git push \| tail"` (the push must start a command) |
| nohup after `&&` | `cd X && nohup ./run &` | `&&` before `nohup` backgrounds the whole chain, so `$!` and the PID file hold the subshell, not the program. Repeated with a written note in context. | `cd X; nohup ./run > log 2>&1 < /dev/null & echo $! > pid`, or a launcher script |
| `pkill -f` | `pkill -f <pattern>`, `pkill --full`, also inside `ssh host '…'` | The pattern is in the tool's own `bash -c` command line, so `pkill -f` kills the calling shell (exit 144) and the rest never runs. | `pgrep -af <pattern>` to find the PID, then `kill <PID>` |
| kill by grep | `kill $(pgrep …)`, `ps … \| grep … \| xargs [-r] kill`, `pgrep … \| xargs kill` | Same trap as `pkill -f`: three chained relaunches were lost in one day this way. | killing a recorded PID (`echo $! > x.pid` at launch) |
| reset over staged work | `git reset` (not `--soft`) or `git stash` / `stash push` / `save`, in a repo (`-C <dir>`, the last `cd <dir>`, else the cwd) whose index holds staged changes | In a checkout shared by several sessions the staged files are usually another session's. A sync with `git reset --keep` unstaged a peer's four files; a partly staged file cannot be restored. | `git reset --soft`, `stash list/show/pop`, a clean index, or `ALLOW_RESET_STAGED=1` in the command when the staged work is yours |
| unfixed Verify-Claims | `git commit` whose last `Verify-Claims:` line ends on an `N/M/U/X` tuple with M > 0 (read from the command or `-F <file>`) | A commit was shipped with "16/1/2/1 (fixed, re-verified 6/1/0/0)": the last fix was never re-verified. See [VERIFY-CLAIMS.md](VERIFY-CLAIMS.md). | `… (fixed, re-verified 4/0/0/0)`, `Verify-Claims: skipped (…)`, no trailer |
| options after `--` | `git commit … -- <paths> -m …` | git reads `-m`/`-F` after `--` as pathspecs and the commit fails, costing a retry. | `git commit -F - -- <paths>`; heredoc bodies are not read |

### WARN rules

| rule | catches | the incident shape | passes |
|---|---|---|---|
| range log into head | `git log A..B \| head` | "3 unpushed commits" was reported from `git log origin/main..HEAD \| head -3`; there were 18. | `git rev-list --count A..B` |
| listing into head | `git status\|ls-files\|branch … \| head`, `ls … \| head`, `find … \| head` | A truncated listing showed 2 untracked files where there were 4, and "two" went into three replies. | the same command with `wc -l` or `rev-list --count` in it |
| git names into a filter | `git ls-files\|ls-tree\|status\|diff --name-only … \| grep\|awk\|sed\|comm` | git quotes non-ASCII names (`"gr\303\270nli.jpg"`), so a name filter skips them. A file count came out 46 short. | `-z`, `--null`, `git -c core.quotePath=false …` |
| sed on .py, then Python | `sed -i` on a `.py` file and `python`/`pytest` in one call | A same-size edit restored within the same second left the edited version's `.pyc` trusted; two later runs executed edited code. | `PYTHONDONTWRITEBYTECODE=1`, `python -B` |
| local file times | `find -printf %T…`, `-newermt`, `ls --time-style`, `date -r`, `stat -c %y` | These print and compare local times; one was read as UTC and a correct estimate was called wrong. | `TZ=UTC` in the command |
| uptime | `uptime` | Prints the local wall clock with no zone marker; it went into a draft as UTC. | `uptime -p`, `TZ=UTC uptime` |
| journalctl local window | `journalctl --since/--until "YYYY-MM-DD HH:MM"` | The window is read in local time even with `--utc` (which changes only the output); a window an hour off was read as the intended one. | `TZ=UTC journalctl …`, a zone in the time, `--since today` |
| git date zone | `--date=format:` (each commit's own zone); `--date=local`, `format-local:`, `iso-local` (this host's zone) | A commit's hour was read one off. | `TZ=UTC git … --date=format-local:…` |
| crontab listing | `crontab -l` | Cron hours are in the host's zone; `5-20` went into a plan as UTC hours. | (a reminder only) |
| crontab bare `%` | installing a crontab (`crontab <file>`, or schedule lines echoed into `crontab -`) with an unescaped `%` | cron turns `%` into a newline and cuts the command there (crontab(5)), so the job silently runs a truncated command. | `\%` in the crontab line |
| du/find over ssh | `ssh … du` or `ssh … find` without `sudo` | Directories the remote user can't read are skipped, and with `2>/dev/null` not even the "Permission denied" lines remain. A folder of over a thousand files was called empty. | `sudo du`/`sudo find` on the remote side; keep stderr and count the denials |
| ssh to this host | `ssh <this host's short name or one of its addresses>` | A session ssh'd to the machine it was running on, got a host-key error, and reported that machine unreachable. | another host; running the command locally |

The zone named in the time warnings is read from the host at hook time.

### What it can't see

- **Text, not semantics.** A variable (`$CMD`), an alias, a script file, `eval`, or a different tool
  doing the same thing passes. `ps aux | grep x | awk '{print $2}' | xargs kill` passes: the pattern
  expects `xargs` straight after `grep`.
- **Quotes are mostly not parsed.** The `pkill -f` rule matches inside quotes on purpose (the remote
  shell of `ssh host 'pkill -f …'` holds the pattern too), so prose such as
  `echo "never pkill -f worker"` is refused. The push rule needs `git push` to start a command, so prose about it passes.
- **The reset rule follows only `git -C <dir>`, the last `cd <dir>`, or the cwd.** A `cd` through a
  variable is not resolved.
- **The time warnings fire on a host whose zone is UTC too.** The note then names UTC; it costs a line.

### Rules from the source hook that were not ported

The private hook this generalises also carried rules tied to one machine or project: specific hosts,
addresses and their sudo grants, a shared wiki, terminal-multiplexer and web-server log quirks, named
deploy repos and their test gates, an append-only ledger, a mail login, a GUI automation queue. They
are left out. Two general-sounding ones are left out too: `git add <directory>` in a shared worktree
(scoped by path to particular checkouts) and a rule that a docs commit carry a verify marker (scoped
to particular repos). A repo that wants either can add it in its own hook.

---

## commit-alone

PreToolUse on Bash. When a command runs `git commit`, every other command in it must be one of `git`,
`cd`, `pwd`, `echo`, `printf`, `true`, `test`/`[`, a pure `VAR=value`, or a read-only filter after a
pipe (`grep head tail cut wc sort uniq tr cat`). Anything else blocks, named in the message.

**Incident shape.** One call did a scripted edit, a render, an upload and `git commit`. Another hook
refused the commit, so nothing ran, and the session reported the upload as done. A commit alone in its
call can't take other work down with it.

```json
{"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "agent-ops hook commit-alone"}]}]}}
```

**What passes, what it gets wrong.** Heredoc bodies are skipped, so `git commit -F - <<'EOF' … EOF` can
mention any command. A multi-line `-m "…"` message is split on its newlines like a script, so its
second line is read as a command and refused: write long messages with `-F - <<'EOF'` or `-F <file>`.
Splitting on `;`, `|`, `&&` ignores quotes, so `echo "a; rm x"` next to a commit is read as `rm x`.

---

## hash-check

Stop, and PreToolUse on SendMessage. Every token that looks like a commit hash (7-10 or 40 hex
characters with at least one digit and one letter, not inside a word, a UUID, a path, a colour, after
`sha256:` or `@`) must exist in some repo: the cwd's repo, or a repo directly under the scan roots
(`AGENT_OPS_SCAN_ROOTS`, colon-separated, else `~/src`, the same setting `agent-ops doctor` uses). An
ambiguous short hash counts as present.

**Incident shape.** A reply said "committed as `<hash>`" after the command output had cut off the hash
line; that object never existed. A peer message carried a hash typed from memory, and the peer acted
on it. A hash is the easiest claim to check mechanically.

```json
{"hooks": {
  "Stop": [{"hooks": [{"type": "command", "command": "agent-ops hook hash-check"}]}],
  "PreToolUse": [{"matcher": "SendMessage", "hooks": [{"type": "command", "command": "agent-ops hook hash-check"}]}]
}}
```

**What passes.**
- A file checksum named as such: `sha256 starts 91f79484`, `checksum: …`. Only neutral words (starts,
  with, is, of, the, file, …) may stand between `sha256`/`checksum` and the token; `sha256 ok and
  deployed 8ad8023d` is still checked. An allow-list, because a block-list of git words let most bad
  cases through.
- A hash from a repo outside the scan roots or not fetched yet: add `[nohash]`.
- When no repo could answer (git missing, no repos, every call failed) nothing blocks. A repo whose
  git call fails is skipped, never believed: an empty answer would otherwise clear every token.

**What it can't see.** A hash that exists but is the *wrong* commit. A hash in a different format
(`abc123`, 6 characters). A token with no digit or no letter is not read as a hash: `deadbeef` and
`1234567` pass, and so does a real short hash that happens to be all digits, which is about 4 % of
7-character prefixes ((10/16)^7). The same token rule applies in pushed-check.

---

## pushed-check

PreToolUse on SendMessage. If the message contains the word "pushed" (not "unpushed", "not (yet)
pushed", "n't pushed", "never pushed", "push failed", "push was refused"):

- every hash in it that exists in the cwd's repo must be on a remote-tracking branch
  (`git branch -r --contains`). A successful push updates `origin/*` locally and a failed one doesn't,
  so no fetch is needed;
- with no such hash: the session's own commits between the upstream and HEAD, found by the
  `Agent-Session:` trailer that `agent-ops install-hooks` stamps (matched against the payload's
  `session_id`), must be none.

**Incident shape.** A message said "pushed" while the push had failed (the git server was down); the
peer acted on it. A written rule against announcing work before checking its effect hadn't stopped it.

```json
{"hooks": {"PreToolUse": [{"matcher": "SendMessage", "hooks": [{"type": "command", "command": "agent-ops hook pushed-check"}]}]}}
```

**What passes.** A claim about another repo (its hashes aren't in the cwd's repo, so it falls back to
the session check), or one marked `[nopushcheck]`. Without the commit stamp the session check finds
nothing and passes. "Deployed", "shipped", "it's on main" are not the word "pushed". A stale
remote-tracking ref (someone force-pushed since) still reads as pushed.

---

## approx-check

PreToolUse on SendMessage.

**Blocks:** a number with `-ish` (`5254-ish`); `~N` with or without a unit; `about/roughly/around/approx. N`
before a unit or count noun (MB, files, candidates, s, min, %, px, lines, commits, …); and an
approximate clock time (`~16:55`, `≈ 12:35`, `about 17:25`, `ca. 09:30`) **even with `[approx-ok]`**,
because a time can always be read exactly from a log or `date`.

**Warns (the message is sent):** an absolute with no count in its sentence (`every <noun>`,
`only two <noun>s`, `always/never <verb>s`, `nothing/nowhere …`, `only for/in/on/from …`); and a quoted
phrase followed on the same line by `` `FILE.md` L76 `` when the file doesn't contain the phrase within
5 lines of the cited line.

**Incident shape.** In one session three wrong figures reached a peer and each needed a correction: a
placeholder where a commit hash should have been, a size never measured (~6.8 MB; it was 7.91 MB), a
count read off a glance (~70; it was 86). A peer later built and retracted an analysis split at an
approximate time that was 27 minutes off. Two absolutes ("every restart …", "only two scripts …")
went to a user generalised from a partial read: the record said 1 of 4, and at least five. A peer was
told three files "still said" something another session had rewritten hours before.

```json
{"hooks": {"PreToolUse": [{"matcher": "SendMessage", "hooks": [{"type": "command", "command": "agent-ops hook approx-check"}]}]}}
```

**What passes.** The same figure after "not ", "was ", "than " or inside double quotes (a retraction
quoting the wrong number); `≈` before a plain number (ratios, positions); "about 3 of them" (no unit);
a figure marked `[approx-ok]` as a labelled estimate. For the warnings: a sentence with "N of M" or a
hedge ("whether", "not sure", "inferred", "probably"), an imperative rule ("never put …"),
"every day/hour/…". The citation check skips a file it can't find (cwd, then a unique match in
`git ls-files`).

**What it can't see.** An exact-looking number that was never measured ("70 files") passes. The unit
list is finite. The absolute warnings are English-only and sentence-split on punctuation.

---

## placeholder-check

Stop. In fenced code blocks of the reply whose language is empty or a command language (`bash sh shell
console zsh sql text txt mysql psql shell-session`):

1. `<…>` with a space or hyphen inside, an ALL-CAPS name, or a typical noun (`<password>`, `<host>`,
   `<app-id>`, `<APP_ID>`, `<the token>`, `<...>`);
2. named placeholders: `YOUR_X`, `YOUR-X`, `CHANGEME`, `CHANGE_ME`, `REPLACE_ME`, `PLACEHOLDER`, `XXXX`;
3. a token the prose tells the user to replace ("in place of `APPID`", "replace APPID", "instead of",
   "where APPID is", "substitute") that also appears in a command block.

**Incident shape.** A reply gave two commands with `APPID` in them and "use your application id in
place of APPID" in the prose. They were pasted as written: a key file became `APPID.pem`, a config
line got the literal `APPID`, the service answered 403, and it took a round trip to fix. Ask for the
value first, then send the finished command.

```json
{"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "agent-ops hook placeholder-check"}]}]}}
```

**What passes.** Program code blocks (`python`, `java`, …: `Map<String, Integer>` is not a placeholder);
heredocs (`<<EOF`), redirects, `<stdio.h>`; prose outside blocks; a reply with `[placeholder-ok]` (for a
value that must not travel through chat, such as a password the user generates, when the reply says
so). A placeholder glued to other text (`-pCHANGEME`) is not a whole word and passes; so does a
lower-case word in angle brackets that is not on the noun list (`<thing>`).

---

## pull-before-push

Stop. If a line of the reply contains `git … pull`, the repos it may pull must have no unpushed
commits (`git rev-list @{u}..HEAD`, minus commits under `agent-ops hold`). Candidates: the cwd's repo;
for each `git -C <dir>` or `cd <dir>` on a pull line, `<dir>` if it is a local repo, and the repo of
the same folder name under each scan root. The last is the usual deploy layout: a server's `/srv/app`
pulls what the local `~/src/app` pushed.

**Incident shape.** After committing, a reply handed the user the pull and install lines for a server
"once you say push", with two commits unpushed. A pull of unpushed work does nothing; an earlier
deploy had failed exactly that way, and a written rule against it was in context.

```json
{"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "agent-ops hook pull-before-push"}]}]}}
```

**What passes.** A repo with no upstream, a deploy folder whose name doesn't match a local repo, held
commits, `[pull-ok]` for a pull that deliberately excludes local commits (the reply should say why).
"Update the server" without the literal `git … pull` is not seen.

---

## unpushed-notice

Stop, output `{"systemMessage": …}`; never blocks. When the cwd's repo has commits not on its upstream
(minus held ones), it tells the user once per (repo, HEAD): the last notified HEAD is kept under
`$XDG_CACHE_HOME/agent-ops/unpushed-notice/`.

**Incident shape.** Follow-up commits were left local, and the reply didn't say so. Some repos push only
on request, so this informs rather than blocks.

```json
{"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "agent-ops hook unpushed-notice"}]}]}}
```

**What it can't see.** Only the cwd's repo: a commit made with `git -C <other repo>` is not counted. No
upstream, not a repo, or a git error: silent.

---

## Not ported

One helper of the source set (a check that a launch script's sub-scripts had each been tried alone since
their last edit) was tied to one project's file layout and run log, and is left out.
