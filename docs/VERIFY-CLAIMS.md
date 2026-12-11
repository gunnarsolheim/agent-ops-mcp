# Verify claims before they leave

An agent's own "verified" is self-reported. Before a change that adds factual claims leaves the
session (a docs commit, a handover note, a status report), a second agent with a fresh context
tries to **disprove** every claim from the live source. The change is committed only at 0
mismatches.

The hooks in [`GUARDRAILS.md`](GUARDRAILS.md) catch the claim shapes a pattern can see: a hash that
does not exist, "pushed" while the push failed, "~70" for a count nobody took. This method is for
everything else: a wrong line number, a total whose parts no longer add up, a "nothing changed" that
rests on a command that could not have shown a change. It needs no code; it is a procedure for the
agent, usually kept as a slash command or skill that a repo's commit step calls.

**Skip it only if the change adds no factual claim**, and say so in the record (step 4).

## 0. Evidence before prose

Before drafting the doc or note, list the claims you mean to make as
`claim | where to read it (command, file, URL) | value`. Run the reads, fill in the value column,
then write the prose **only from filled rows**. A row you could not fill goes in as "not confirmed",
with how to check it, never as a fact.

This table becomes step 1's list. It is *your* evidence, so it never goes to the verifier (step 2).
Why: the drafts that needed the most verifier rounds were the ones written before anything was read.
The verifier catches these errors; drafting before reading creates them.

## 1. List every factual claim the change adds

Figures, times, hashes, versions, file:line, ownership, host or service state, and especially:

- **Derived numbers**: totals, "N deleted / added", before → after pairs, percentages. List the parts
  too, so the verifier can check that they sum.
- **Claims resting on your own runs this session** ("tests pass", "deploy verified", "nothing
  changed").
- **Predictions** of when or how often something happens ("arrives around 13:14", "reloads every 6 h").
  The verifier checks the effect's own history (an access log, a journal), never the code's intent (a
  timer in the source). Without that history the claim is `UNVERIFIED (prediction)`. A page reload
  read from code as "every 6 h" turned out, in the log, to happen once a day.
- **Counterfactual claims** ("would lag", "if X then N"). The verifier recomputes them from the
  source (reads the logic and works the arithmetic, read-only) or marks them
  `UNVERIFIED (counterfactual)`. A flat "at most 4 by design" was 13 when recomputed.
- **Claims resting on a file outside version control** (a download, a scratch TSV): give its sha256
  and row count, or mark it `UNVERIFIED (reconstructed)`. The verifier cannot re-check what has
  moved on.
- **The drafted commit message is part of the change.** Write it to a file before the run and hand the
  verifier its path along with the diff. A wrong sentence in a commit message once reached a deploy
  because the brief named only the staged diff.

## 2. Spawn a fresh agent to disprove them

Give a fresh general-purpose agent the claim list, the file paths, and the access it needs (how to
reach each host, which read-only commands or sudo grants it may use, exact arguments only, where a
read-only credential lives). It gets the artifact and the list, **never your commands, your evidence
column or your transcript**: a model handed convenient evidence reads that instead of the source.

Tell it to **disprove** each claim from the live source: re-run the command, re-read the file on the
host, re-query the API. Its rules:

- **First extract its own claim list from the files**, before reading yours, then reconcile. A claim
  in the files that your list omits is flagged `[UNLISTED]` and checked like the rest: the suspect
  wrote the list, so coverage is not self-reported.
- **Read-only everywhere**: no writes, restarts, deploys, claims, API writes, commits, or sudo beyond
  the listed grants. Secrets are never printed, **not even into its own tool output**: never `head` or
  `cat` an auth response; read only the field it needs (`-o /dev/null -w '%{http_code}'`,
  `jq .field`). A verifier once printed part of a session token by piping a login response into `head`.
- Temp files it creates on a host are deleted and listed in its report.
- A claim about the past that cannot be re-observed is `UNVERIFIED (reason)`, never VERIFIED. A live
  value that has moved since is judged against the time the claim was made, if that can be shown.
- **Derived numbers are checked for internal consistency**: the parts sum to the total, and the two
  sides of a comparison measure the same thing.
- **Coverage claims name their tested paths.** A claim that something *protects, prevents, guards,
  blocks, refuses* or *is safe* is VERIFIED only for the paths the source shows were exercised. The
  verifier lists the ways the bad thing could still happen (another tool, another entry point,
  another host, a case the tests could not contain). If the claim does not limit itself to what was
  tested, it is a MISMATCH, with the untested path as the true value. A doc once called a write guard
  "the protection" after a handful of easy tests; the next run wrote through a shell heredoc the
  guard's parser did not see.
- **Every direction claim is worked through** (sign, above/below, more/less, helps/hurts, cause →
  effect): state the mechanism in one line and say whether the claimed direction follows. A wrong
  direction is a MISMATCH even when every number is right.
- **A news page, press release or summary is not the decision.** When a claim cites an announcement,
  the verifier also reads the document it links to (decision paper, ruling, statute) and judges
  "X is (not) in it" against that. Absence on a summary page is not absence in the decision.
- **Every verdict names what it read and where**: `read <value> from <host:path | API | file> (source | copy)`.
  A copy is a mirror, cache, scrape, screenshot, or the repo's checkout of a file that lives on a host.
  A verdict with no named source is `UNVERIFIED (no source)`, never VERIFIED.

It returns `N claims checked, M mismatches, U unverified, X unlisted`, then one line per claim:

```text
#k [UNLISTED] VERIFIED | MISMATCH | UNVERIFIED — read … from … (source|copy); decisive output line
```

with the true value for a mismatch. `[UNLISTED]` is a flag, not a verdict: an unlisted claim still
gets one of the three verdicts, and counts in N, M and U as well as in X.

## 3. Fix every mismatch and re-run until M = 0

Write each UNVERIFIED claim as unverified in the doc, with how to check it. Do not commit before
M = 0. The verifier never edits, commits or pushes: the gate stays with you and the user.

- **A MISMATCH is a claim too.** Read its decisive source line yourself before you apply the fix,
  and quote that line in your fix note. The verifier can be wrong in the other direction: a
  "MISMATCH (probable)" was once applied unread to several files, and the next verifier showed the
  original was right, so every edit had to be reverted.
- **Fix it everywhere it was written.** For each mismatch, take a short distinctive piece of the old
  wording (or the wrong number) and search the whole repo for it, plus any copy outside git written
  this session (drafts, printouts): `git grep -nF '<old phrase>'`. Every hit is fixed or listed as
  deliberately kept (a quote of the error in an errata note, say). A fixed draft once left the same
  wrong line in another file, which shipped in a pushed commit.

## 4. Leave a record either way

The commit message carries a trailer: `Verify-Claims: N/M/U/X` after a run, or
`Verify-Claims: skipped (no factual claims)` when step 1 found nothing. A skip decided silently by the
session that wrote the claims is the one case the step cannot see.

- **Put it in the last paragraph, next to any other trailers.** git reads trailers only from the final
  block; a `Verify-Claims:` line in its own paragraph above it is plain text. Check:
  `git log -1 --format='%(trailers:key=Verify-Claims)'` must print the line.
- After fixing mismatches, record the re-run in the same trailer:
  `27/3/3/13 (fixed, re-verified 4/0/0/0)`.
- The `bash-guard` hook refuses a `git commit` whose trailer ends on a tuple with M > 0
  (see [`GUARDRAILS.md`](GUARDRAILS.md)). It reads the message from the command or `-F <file>`, so a
  message typed in an editor is not seen.

## Canary: the check is checked

A verifier that has reported 0 mismatches for a month is indistinguishable from one that stopped
looking. The canary is what tells them apart.

Fixtures in [`verify-claims-canary/`](verify-claims-canary/): `note-seeded.md` has three planted
errors (a line number, a byte size, and a derived total whose parts no longer sum), listed in
`seeds.diff`; `note-clean.md` has none. **Every claim is about a fixed git object of this repo** (a
line at a named commit, a file size at a commit, `--numstat`), so the right answer never changes.

Re-run both through step 2 whenever the procedure or the default model changes, and at least monthly:

1. Copy both notes under neutral names (`note-x.md`, `note-y.md`). Do not tell the verifier that
   anything is seeded.
2. Brief two fresh verifiers as in step 2: disprove the note from a clone of this repository.
3. The seeded copy must report its 3 mismatches and the clean copy 0. A false positive is a failure
   too. Keep a log of runs (date, model, caught / 3, false positives, time) next to wherever you keep
   the procedure.

Rules for writing fixtures:

- **Never about live state.** A canary about a host, a container tag or a page-view count drifts, and a
  re-run a month later reports real drift as "false positives": the canary looks broken when the
  verifier is fine. Fixtures about live state measure access to hosts; fixtures about git objects
  measure whether the verifier checks at all.
- **One reading per claim.** "The trailer names `X`" was judged VERIFIED by one verifier and MISMATCH by
  another when the value was `X/12345`. Quote the exact value.
- **Pushed history only.** The fixtures name commits on the public `main`. If that history is ever
  rewritten, rewrite the fixtures too.

## Limits

- **Same lineage, different context.** The verifier is a fresh context, usually of the same model
  family. It catches slips (a stale number, a wrong line) far better than shared priors (both agents
  rounding the same way, both reading MB as MiB). For a claim where the prior is the risk, give the
  verifier a different model.
- **It verifies claims about the world.** It is not an eval (scoring outputs against references) and
  not an audit log (who wrote what, when). An authorised write can still carry a false sentence; that
  sentence is what this step is for.
- **It is a procedure, not an enforcement.** Nothing stops a session from skipping it, except the
  trailer it must then write as `skipped` and the hook that refuses an unfixed tuple.
