"""Stage 4c part 4A: the signed privacy journal (privacy.py, docs/architecture.md: Storage, D24). Every hide and
unhide a person asks for is a hash-chained, signed entry, mirrored into the documents folder."""

import pytest

from klepa_core.db import transaction
from klepa_core.privacy import (
    MIRROR_SUBDIR,
    ZERO,
    PrivacyJournal,
    PrivacyJournalError,
    read_mirror,
    verify_entry,
)

KEY = b"k" * 32


@pytest.fixture
def journal(core_db):
    _, conn, _ = core_db
    return PrivacyJournal(conn, KEY), conn


def record(journal, action="hide", item="fact:a", source=None):
    j, conn = journal
    with transaction(conn):
        return j.record(action, item, "shared", "owner", source)


def test_an_empty_journal_has_the_zero_head(journal):
    assert journal[0].head() == {"seq": 0, "hash": ZERO}


def test_entries_chain(journal):
    assert record(journal, source="ev1") == 1
    assert record(journal, "unhide") == 2
    first, second = journal[0].entries_after(0)
    assert (first["prev"], first["source"], second["source"]) == (ZERO, "ev1", None)
    assert second["prev"] == first["hash"]
    assert verify_entry(KEY, first, ZERO)
    assert verify_entry(KEY, second, first["hash"])
    assert journal[0].head() == {"seq": 2, "hash": second["hash"]}
    assert [entry["seq"] for entry in journal[0].entries_after(1)] == [2]


def test_a_tampered_entry_does_not_verify(journal):
    record(journal)
    [entry] = journal[0].entries_after(0)
    assert not verify_entry(KEY, dict(entry, item="fact:b"), ZERO)
    assert not verify_entry(KEY, entry, "1" * 64)
    assert not verify_entry(b"x" * 32, entry, ZERO)


def test_an_entry_holds_no_text(journal):
    record(journal)
    [entry] = journal[0].entries_after(0)
    assert set(entry) == {
        "seq", "at", "action", "item", "space_id", "person_id", "source", "prev", "v", "detail", "hash", "signature"
    }  # fmt: skip


def test_mirror_writes_signed_files(journal, tmp_path):
    record(journal)
    record(journal, "unhide")
    documents = tmp_path / "docs-root"
    documents.mkdir()
    assert journal[0].copy_pending(documents) == 2
    folder = documents / MIRROR_SUBDIR
    assert sorted(path.name for path in folder.iterdir()) == ["00000001.json", "00000002.json"]
    mirrored = read_mirror(documents)
    assert mirrored == journal[0].entries_after(0)
    assert journal[1].execute("SELECT COUNT(*) FROM privacy_journal WHERE copied_at IS NULL").fetchone()[0] == 0
    assert journal[0].copy_pending(documents) == 0


def test_mirror_waits_for_the_documents_folder(journal, tmp_path):
    record(journal)
    documents = tmp_path / "docs-root"
    with pytest.raises(FileNotFoundError):
        journal[0].copy_pending(documents)
    assert not documents.exists()  # never recreated: it may live on a volume not mounted yet
    assert journal[1].execute("SELECT COUNT(*) FROM privacy_journal WHERE copied_at IS NULL").fetchone()[0] == 1
    documents.mkdir()
    assert journal[0].copy_pending(documents) == 1


def test_a_copy_already_there_counts_as_copied(journal, tmp_path):
    record(journal)
    documents = tmp_path / "docs-root"
    documents.mkdir()
    journal[0].copy_pending(documents)
    journal[1].execute("UPDATE privacy_journal SET copied_at = NULL")  # Core stopped before marking it
    assert journal[0].copy_pending(documents) == 1


def test_a_different_mirror_file_is_a_conflict(journal, tmp_path):
    record(journal)
    documents = tmp_path / "docs-root"
    folder = documents / MIRROR_SUBDIR
    folder.mkdir(parents=True)
    (folder / "00000001.json").write_bytes(b"{}")
    with pytest.raises(PrivacyJournalError):
        journal[0].copy_pending(documents)
    assert (folder / "00000001.json").read_bytes() == b"{}"


def test_read_mirror_skips_partial_files(journal, tmp_path):
    record(journal)
    documents = tmp_path / "docs-root"
    documents.mkdir()
    journal[0].copy_pending(documents)
    (documents / MIRROR_SUBDIR / ".partial-00000002.json").write_bytes(b"{")
    assert [entry["seq"] for entry in read_mirror(documents)] == [1]
    assert read_mirror(tmp_path / "nowhere") == []


# ---- the entry format (#161) ----------------------------------------------------------------------------------------
def test_an_entry_carries_its_format(journal):
    """New entries say their format, so a later action (private, delete) can never be read as an older one."""
    j, conn = journal
    with transaction(conn):
        j.record("hide", "habit:7", "personal:owner", "owner", detail="language")
    [entry] = j.entries_after(0)
    assert (entry["v"], entry["detail"]) == (1, "language")
    assert verify_entry(KEY, entry, ZERO)


def test_an_entry_from_before_the_format_still_verifies(journal):
    """Entries written before the format (no `v`) keep verifying: their hash and signature never had it."""
    from klepa_core.privacy import entry_hash
    from klepa_core.signing import sign

    old = {"seq": 1, "at": "t", "action": "hide", "item": "fact:a", "space_id": "shared", "person_id": "owner",
           "source": None, "prev": ZERO}  # fmt: skip
    old["hash"] = entry_hash(old)
    old["signature"] = sign(KEY, old)
    assert verify_entry(KEY, old, ZERO)


def test_an_entry_of_an_unknown_format_does_not_verify(journal):
    """A journal a newer Klepa wrote is not applied by an older one as if it understood it."""
    from klepa_core.privacy import entry_hash
    from klepa_core.signing import sign

    new = {"seq": 1, "at": "t", "action": "hide", "item": "fact:a", "space_id": "shared", "person_id": "owner",
           "source": None, "prev": ZERO, "v": 2, "detail": None}  # fmt: skip
    new["hash"] = entry_hash(new)
    new["signature"] = sign(KEY, new)
    assert not verify_entry(KEY, new, ZERO)
