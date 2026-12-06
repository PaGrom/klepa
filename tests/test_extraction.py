"""Stage 3b: the archive's records, each extracted for facts once per text version, in the background."""

import pytest

from helpers import OWNER, job_of, record
from klepa_core.host import extraction

NOW = 1_800_000_000.0


@pytest.fixture
def conn(core_db):
    return core_db[1]


_WRITTEN = [0.0]  # when a reader wrote a text: each later text is newer, as in Core


def text(conn, record_id, *pages):
    _WRITTEN[0] += 1
    for number, page in enumerate(pages, 1):
        conn.execute(
            "INSERT OR REPLACE INTO evidence_text(evidence_id, page, text, extractor, created_at) "
            "VALUES (?, ?, ?, 'pdf', ?)",
            (record_id, number, page, _WRITTEN[0]),
        )


def read_record(conn, record_id, message_id, *pages, received="2026-11-01T10:00:00Z"):
    record(conn, record_id, chat_id=OWNER, message_id=message_id, kind="file", name="a.pdf")
    conn.execute("UPDATE evidence SET received_at = ? WHERE id = ?", (received, record_id))
    job_of(conn, record_id, "pdf", "done")
    text(conn, record_id, *pages)


def queued(conn):
    return [tuple(row) for row in conn.execute("SELECT evidence_id, state FROM extraction ORDER BY id")]


def test_a_record_with_text_is_queued_once_per_text_version(conn):
    read_record(conn, "ev1", 10, "policy 4512")
    assert extraction.backfill(conn, lambda: NOW) == 1
    assert extraction.backfill(conn, lambda: NOW) == 0
    assert queued(conn) == [("ev1", "queued")]
    assert extraction.text_hash(conn, "ev1") is not None


def test_a_record_still_being_read_waits_and_is_extracted_once(conn):
    read_record(conn, "ev1", 10, "page one")
    conn.execute("UPDATE job SET state = 'running'")
    assert extraction.backfill(conn, lambda: NOW) == 0
    conn.execute("UPDATE job SET state = 'done'")
    conn.execute(
        "INSERT INTO reading(evidence_id, page, space_id, state, queued_at) VALUES ('ev1', 2, 'shared', 'queued', 0)"
    )
    assert extraction.backfill(conn, lambda: NOW) == 0
    conn.execute("UPDATE reading SET state = 'done'")
    text(conn, "ev1", "page one", "page two")
    assert extraction.backfill(conn, lambda: NOW) == 1
    assert extraction.backfill(conn, lambda: NOW) == 0


def test_records_without_text_cores_own_and_cancelled_batches_are_not_queued(conn):
    record(conn, "ev-none", chat_id=OWNER, message_id=10, kind="file", name="a.zip")
    read_record(conn, "ev-core", 11, "made by core")
    conn.execute("UPDATE evidence SET channel = 'core' WHERE id = 'ev-core'")
    read_record(conn, "ev-cancel", 12, "cancelled")
    conn.execute(
        "INSERT INTO host_message(source_update_id, kind, chat_id, message_id, sender_id, date, created_at, "
        "cancelled_at) VALUES (1, 'attachment', ?, 12, ?, 1, 1, 1)",
        (OWNER, OWNER),
    )
    conn.execute("INSERT INTO host_message_item(host_message_id, position, evidence_id) VALUES (1, 0, 'ev-cancel')")
    assert extraction.backfill(conn, lambda: NOW) == 0


def test_a_changed_text_queues_a_new_version_and_a_stale_one_is_cancelled(conn):
    read_record(conn, "ev1", 10, "first reading")
    extraction.backfill(conn, lambda: NOW)
    text(conn, "ev1", "a better reading")
    assert extraction.next_ready(conn, NOW) is None  # the queued version is not the record's text any more
    assert queued(conn) == [("ev1", "cancelled")]
    assert extraction.backfill(conn, lambda: NOW) == 1
    assert extraction.next_ready(conn, NOW)["evidence_id"] == "ev1"


def test_next_ready_is_the_newest_and_waits_for_a_quiet_album(conn):
    read_record(conn, "ev-old", 10, "old", received="2026-10-01T10:00:00Z")
    read_record(conn, "ev-new", 11, "new", received="2026-11-30T10:00:00Z")
    extraction.backfill(conn, lambda: NOW)
    assert extraction.next_ready(conn, NOW)["evidence_id"] == "ev-new"
    conn.execute(
        "UPDATE evidence SET media_group_id = 'g', received_at = ? WHERE id = 'ev-new'",
        ("2027-01-15T08:00:00+00:00",),
    )
    assert extraction.next_ready(conn, NOW, album_quiet=60.0)["evidence_id"] == "ev-old"


def test_a_settled_archive_costs_no_hashing_on_the_next_pass(conn, monkeypatch):
    """The final review's I4: a pass over records whose text has an extraction already reads no text."""
    read_record(conn, "ev1", 10, "policy 4512")
    extraction.backfill(conn, lambda: NOW)
    hashed = []
    real = extraction.text_hash
    monkeypatch.setattr(extraction, "text_hash", lambda *args: hashed.append(1) or real(*args))
    assert extraction.backfill(conn, lambda: NOW + 5) == 0
    assert hashed == []


def test_imported_originals_and_notes_are_extracted(conn):
    """Stage 3c: the old Klepa's originals and its migrated notes are read for facts; Core's other records are not."""
    read_record(conn, "ev-vault", 10, "a vault original")
    conn.execute("UPDATE evidence SET channel = 'vault', tags = '[\"migrated\"]' WHERE id = 'ev-vault'")
    read_record(conn, "ev-note", 11, "a migrated note")
    conn.execute("UPDATE evidence SET channel = 'core', tags = '[\"migrated\"]' WHERE id = 'ev-note'")
    read_record(conn, "ev-pdf", 12, "a pdf core made")
    conn.execute("UPDATE evidence SET channel = 'core', tags = '[]' WHERE id = 'ev-pdf'")
    extraction.backfill(conn, lambda: NOW)
    assert sorted(row[0] for row in queued(conn)) == ["ev-note", "ev-vault"]


def test_a_record_a_restore_set_aside_is_not_extracted(conn):
    """Stage 4c part 4B (builder ruling 1): a fact hidden after the snapshot was read from a record the snapshot never
    had; the recreated record is read, but its facts are not remembered again."""
    read_record(conn, "ev1", 10, "policy 4512")
    conn.execute("INSERT INTO no_extract(evidence_id) VALUES ('ev1')")
    assert extraction.backfill(conn, lambda: NOW) == 0
    assert queued(conn) == []


def test_a_queued_extraction_of_a_set_aside_record_is_not_taken(conn):
    """The final review's C1: an extraction the snapshot had queued already is not taken once restore sets its record
    aside from extraction."""
    read_record(conn, "ev1", 10, "policy 4512")
    assert extraction.backfill(conn, lambda: NOW) == 1
    conn.execute("INSERT INTO no_extract(evidence_id) VALUES ('ev1')")
    assert extraction.next_ready(conn, NOW + 10**6) is None
