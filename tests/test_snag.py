"""agent-ops snag: a snag the log already holds is refused unless named as a repeat."""
from datetime import date
from pathlib import Path

import pytest

from agent_ops.snag import find_similar, snag, words

LOG = """## Snags
9. **2026-09-30 · `claim --until 15m` is refused; only `+15m` works** (notes-cf). The refusal names the accepted
   forms, so it cost one retry, but a bare duration is the obvious thing to type.
10. **2026-10-01 · whoami in a worktree names the worktree folder.** Journal name wrong.
"""


def test_the_same_snag_again_is_refused_and_names_the_line(tmp_path):
    f = tmp_path / "DOGFOOD.md"
    f.write_text(LOG)
    with pytest.raises(LookupError) as e:
        snag("`claim infra-push --until 10m` refused: bare duration not understood", f, "infra-d3")
    assert "DOGFOOD.md:2" in str(e.value) and "--until" in str(e.value)
    assert f.read_text() == LOG                      # nothing appended


def test_named_as_a_repeat_it_is_appended_with_the_marker(tmp_path):
    f = tmp_path / "DOGFOOD.md"
    f.write_text(LOG)
    line = snag("`claim --until 10m` refused again (bare duration)", f, "infra-d3", repeat="9",
                today=date(2026, 10, 8))
    assert line.startswith("- **2026-10-08 (infra-d3).**") and "**repeat of 9**" in line
    assert f.read_text().endswith(line + "\n")


def test_a_new_snag_is_appended(tmp_path):
    f = tmp_path / "DOGFOOD.md"
    f.write_text(LOG)
    line = snag("pin prints the clone list twice on WSL", f, "tia", today=date(2026, 10, 8))
    assert "pin prints the clone list twice" in f.read_text() and "repeat" not in line


def test_words_keep_options_and_drop_noise():
    assert "--until" in words("claim --until 15m refused by the hook")
    assert "hook" not in words("the hook") and "refused" not in words("refused")


def test_find_similar_reads_whole_entries_and_ignores_unrelated_text():
    hits = find_similar("claim --until 15m bare duration", LOG)
    assert [n for n, _ in hits] == [2]                 # entry 9 spans two lines; matched as one
    assert [n for n, _ in hits if "worktree" in _] == []
    assert find_similar("worktree journal folder name", LOG)[0][0] == 4
    assert find_similar("completely unrelated text about printers", LOG) == []


def test_shared_generic_words_in_long_entries_are_not_a_duplicate(tmp_path):
    """10-08: the real DOGFOOD refused a new snag because 'every', 'fixed', 'none' appeared in ten entries."""
    long_entry = ("- **2026-09-27.** Resource registry: any name was granted, so a typo claimed fine and every "
                  "status call said none held; fixed by a registry file the review asked for, with claim refusing "
                  "unknown names and a check that lists every registered resource and none of the stale ones.\n")
    new = ("journal --since compared strings: 1h returned every row, 3h returned none; "
           "fixed: parse_since shares the claim grammar and refuses junk")
    assert find_similar(new, LOG + long_entry) == []
    f = tmp_path / "DOGFOOD.md"; f.write_text(LOG + long_entry)
    snag(new, f, "infra-d3", today=date(2026, 10, 8))        # appends, no refusal
    assert "parse_since" in f.read_text()
    # and the real duplicate is still caught by both bars
    assert [n for n, _ in find_similar("claim --until 10m refused: bare duration not understood", LOG)] == [2]
