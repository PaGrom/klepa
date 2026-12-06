"""Stage 4c part 4B: restore from a snapshot (restore.py, spec 9.1, acceptance 22)."""

import json

import pytest

from klepa_core.db import transaction
from klepa_core.privacy import MIRROR_SUBDIR, ZERO, PrivacyJournal
from klepa_core.restore import Typed, check_chain, parse_typed, problems

KEY = b"k" * 32


# ---- Task 1: the checks --------------------------------------------------------------------------------------------
@pytest.fixture
def mirrored(core_db, tmp_path):
    """A journal of five entries (hide, hide, hide, hide, unhide), mirrored into a documents root."""
    _, conn, _ = core_db
    journal = PrivacyJournal(conn, KEY)
    for n, action in enumerate(("hide", "hide", "hide", "hide", "unhide"), start=1):
        with transaction(conn):
            journal.record(action, f"fact:k{n}", "shared", "owner")
    root = tmp_path / "docs-root"
    root.mkdir()
    journal.copy_pending(root)
    return journal, root


def head(journal, seq):
    if seq == 0:
        return {"seq": 0, "hash": ZERO}
    return {"seq": seq, "hash": journal.entries_after(seq - 1)[0]["hash"]}


def typed(journal, seq, generation=1):
    return Typed(generation, seq, head(journal, seq)["hash"][:8])


def test_parse_typed_accepts_the_daily_line_forms():
    for line in ("#5 3FA1B2C4", "№5 3fa1b2c4", "br. 5 3fa1b2c4", "5 3fa1b2c4", " 5   3fa1b2c4 "):
        assert parse_typed("12", line) == Typed(12, 5, "3fa1b2c4")
    for generation, line in (("12", "5"), ("12", "x 3fa1b2c4"), ("12", "5 3fa1"), ("0", "5 3fa1b2c4"), ("a", "5 0")):
        with pytest.raises(ValueError, match="number"):
            parse_typed(generation, line)


def test_a_whole_chain_applies_past_the_typed_head(mirrored):
    journal, root = mirrored
    chain = check_chain(KEY, root, head(journal, 1))
    assert [entry["seq"] for entry in chain.apply] == [2, 3, 4, 5]
    assert chain.verified_to == head(journal, 5)
    assert (chain.broken_at, chain.extra_hides, chain.beyond) == (None, [], [])
    assert problems({"generation": 1}, typed(journal, 3), chain, head(journal, 1)) == []


def test_a_null_head_is_the_zero_head(mirrored):
    journal, root = mirrored
    chain = check_chain(KEY, root, None)
    assert [entry["seq"] for entry in chain.apply] == [1, 2, 3, 4, 5]
    assert problems({"generation": 1}, typed(journal, 0), chain, None) == []


def test_a_short_journal_is_a_problem(mirrored):
    journal, root = mirrored
    chain = check_chain(KEY, root, head(journal, 1))
    assert problems({"generation": 1}, Typed(1, 7, "00000000"), chain, head(journal, 1)) == ["journal_short"]


def test_a_swapped_journal_is_a_problem(mirrored):
    journal, root = mirrored
    chain = check_chain(KEY, root, head(journal, 1))
    assert problems({"generation": 1}, Typed(1, 3, "ffffffff"), chain, head(journal, 1)) == ["journal_short"]
    # the typed head is the snapshot's own: its hash must match too
    assert problems({"generation": 1}, Typed(1, 1, "ffffffff"), chain, head(journal, 1)) == ["journal_short"]


def test_a_broken_chain_keeps_the_prefix_and_later_hides(mirrored):
    journal, root = mirrored
    third = root / MIRROR_SUBDIR / "00000003.json"
    obj = json.loads(third.read_text())
    obj["item"] = "fact:swapped"
    third.write_text(json.dumps(obj))
    chain = check_chain(KEY, root, head(journal, 1))
    assert [entry["seq"] for entry in chain.apply] == [2]
    assert chain.verified_to == head(journal, 2)
    assert chain.broken_at == 3
    assert [entry["seq"] for entry in chain.extra_hides] == [4]  # a hide can only add privacy; never the unhide
    assert sorted(path.name for path in chain.beyond) == ["00000003.json", "00000004.json", "00000005.json"]
    assert "journal_broken" in problems({"generation": 1}, typed(journal, 2), chain, head(journal, 1))


def test_a_lower_generation_is_a_problem(mirrored):
    journal, root = mirrored
    chain = check_chain(KEY, root, head(journal, 1))
    assert problems({"generation": 3}, typed(journal, 2, generation=4), chain, head(journal, 1)) == ["generation_lower"]


def test_a_typed_head_older_than_the_snapshot_is_fine(mirrored):
    """The daily line may be older than the snapshot (taken at 03:30, the line comes at 09:00 the day before)."""
    journal, root = mirrored
    chain = check_chain(KEY, root, head(journal, 3))
    assert problems({"generation": 5}, typed(journal, 1, generation=4), chain, head(journal, 3)) == []
