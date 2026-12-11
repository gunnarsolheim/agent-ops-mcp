# Example claim-guard patterns

Example `guard` patterns for `~/.config/agent-ops/resources.toml`, written for a machine where sessions drive a
PLC-programming bench (`plc-bench`: PowerShell scripts, a `plc.sh` wrapper, `switch_set_*.py` scripts) and a router
over ssh (`uci`). Patterns are TOML single-quoted literals: paste them as written. **Add them next to your existing
`guard` entries; do not replace those.** Nothing here edits a registry.

| case | resource | what it catches |
|---|---|---|
| uci over ssh | the one that guards `uci` | `ssh -oX=y host uci set`, bare alias, `sudo uci`, the remote command in `'…'` or `"…"`, after `--` |
| `switch_set_*.py` | `plc-bench` / the switch one | `./switch_set_x.py` (shebang), `/path/switch_set_x.py`, `python3 -m switch_set_x` |
| powershell | `plc-bench` | `-File` whose **script name** is a variable (`$S`, `"$W"`, `${W}`, `"$W\$S"`, `"$W\$S.ps1"`, `$S.ps1`), `-EncodedCommand` / `-enc` / `-ec` / `-e`; a literal script name in a variable folder (`"$W\plc-sessions.ps1"`) passes here and is judged by the name patterns |
| `plc.sh import\|compile\|download` | `plc-bench` | the three write verbs |

The last three also match after command prefixes: `sudo [-opts]`, `timeout N`, `nohup`, `exec`, `env`, `VAR=value`.
**Copy the patterns from `check_patterns.py` (the `P` dict), not from this table.** Each is pasted as a TOML
single-quoted literal, so none may contain `'`; the uci pattern writes the quote as `\x27` for that reason.
The live guard compiles with `re.I` (`src/agent_ops/resources.py`, `load_guards`), and so does the checker.

Tested by `python3 -I check_patterns.py` (exit 1 on any failure): 41 commands that must match and 27 that must
pass (`cat`/`grep`/`ls`/`vim` of the script, `sudo cat`, `echo sudo …`, `ssh router uci show|get` quoted or not,
prose containing the words, `powershell -Command`, `-ExecutionPolicy Bypass -File check.ps1`, `plc.sh status`).
The cases also pass after a round trip through a `resources.toml` read by the real `load_guards`. An earlier
version missed quoted ssh commands, every `sudo`/`timeout`/`VAR=` prefix and `powershell -e`. Two false positives
(the interpreter or `plc.sh` inside `echo` / `grep '…'`) are prevented by anchoring to the start of a command
(`^` or after `; & | (`).

**The `-File` alternative.** A simpler version, `-File\s+(?![^\s;&|]*\.ps1\b)[^\s;&|]*\$`, avoids refusing the
common read-only `-File "$W\plc-sessions.ps1"` (only the folder is a variable), but it also lets through an
argument whose script NAME is a variable when it ends in `.ps1` (`"$W\$S.ps1"`, `$S.ps1`, `"$D.ps1\$S"`): 3 misses
in `check_patterns.py`. The version here requires the last path segment before `.ps1` to be literal:
`-File\s+(?![^\s;&|]*[\\/][^\s;&|\\/$]*\.ps1\b)[^\s;&|]*\$` — 0 failures.

## Not covered (stated, not tested around)

- A command that starts on a **second line** of a multi-line command is not anchored (no newline in the separator
  class, on purpose: heredoc prose would then match). A write on line 2 is missed.
- A uci write that is not the FIRST remote command (`ssh r 'uci show; uci set …'`, `ssh r 'cd /x && uci set …'`).
- Prefixes other than the listed ones (`stdbuf`, `nice`, `xargs`, `doas`) and `sudo -u user` (the user name is not
  an option).
- Wrapper scripts written with the Write tool, and `bash -c "…"` / `eval`, still pass. The guard stays a reminder,
  not a boundary (README); the claim is the rule.
- Test against your own registry: paste, then `agent-ops resources` must show no registry error, and test one
  command of each kind FROM A FILE (a test command typed inline trips the live hook). The input is the hook's JSON
  and **must carry `"tool_name": "Bash"`** — without it `claim-guard` returns 0 for everything
  (`src/agent_ops/guard.py`, the `tool_name != "Bash"` check), and the guard reads as dead. E.g. a file `t.json`
  holding `{"tool_name": "Bash", "tool_input": {"command": "sudo ./plc.sh import x"}}`, then
  `agent-ops claim-guard < t.json; echo $?` — exit 2 with a refusal while you hold no claim.
