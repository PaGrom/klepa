"""One document, many arrivals (#62): the merge of twins, its cleanup, and old ids."""

import json

import pytest

from klepa_core import merge
from klepa_core.documents import DocumentsFolder
from klepa_core.events import EventLog
from klepa_core.search import find, index_names, index_pages

SHA = "b" * 64


@pytest.fixture
def conn(core_db):
    return core_db[1]


def original(
    conn,
    record_id,
    *,
    sha=SHA,
    space="shared",
    at="2026-11-01T10:00:00Z",
    state="stored",
    caption=None,
    message_id=None,
    channel="telegram",
    pages=(),
    job=None,
):
    """A telegram original with its first arrival, its index rows, and optionally its job and text pages."""
    message_id = message_id or abs(hash(record_id)) % 100_000
    key = f"telegram:1:{message_id}"
    conn.execute(
        "INSERT INTO evidence(id, space_id, kind, original_name, disk_name, incoming_path, mime, size, sha256, "
        "received_at, message_date, channel, chat_id, message_id, update_id, authenticated_subject, ingest_key, "
        "state, caption, tags) VALUES (?, ?, 'file', 'a.pdf', ?, ?, 'application/pdf', 3, ?, ?, 1, ?, 1, ?, ?, "
        "'owner', ?, ?, ?, '[]')",
        (
            record_id,
            space,
            f"{record_id}-a.pdf",
            f"2026/11/{record_id}-a.pdf",
            sha,
            at,
            channel,
            message_id,
            message_id,
            key,
            state,
            caption,
        ),
    )
    if channel == "telegram":
        conn.execute(
            "INSERT INTO arrival(ingest_key, evidence_id, update_id, chat_id, message_id, message_date, received_at, "
            "authenticated_subject, caption, tags) VALUES (?, ?, ?, 1, ?, 1, ?, 'owner', ?, '[]')",
            (key, record_id, message_id, message_id, at, caption),
        )
    index_names(conn, record_id, "a.pdf", caption)
    if job is not None:
        conn.execute(
            "INSERT INTO job(evidence_id, kind, state, pages, created_at) VALUES (?, 'pdf', ?, ?, 1)",
            (record_id, job, len(pages)),
        )
    for number, text in enumerate(pages, 1):
        conn.execute(
            "INSERT INTO evidence_text(evidence_id, page, text, extractor, created_at) VALUES (?, ?, ?, 'pdf', 1)",
            (record_id, number, text),
        )
    index_pages(conn, record_id, list(pages))


def ids(conn):
    return sorted(row[0] for row in conn.execute("SELECT id FROM evidence"))


def test_merge_keeps_the_earliest_and_moves_the_best_reading(conn):
    original(conn, "ev-a", at="2026-11-01T10:00:00Z", state="failed", job="failed")
    original(conn, "ev-b", at="2026-11-02T10:00:00Z", state="processed", job="done", pages=("one", "two"))
    original(conn, "ev-c", at="2026-11-03T10:00:00Z", state="stored", job="queued")
    assert merge.merge_records(conn, ["ev-c", "ev-b", "ev-a"]) == "ev-a"
    assert ids(conn) == ["ev-a"]
    kept = conn.execute("SELECT state FROM evidence WHERE id = 'ev-a'").fetchone()
    assert kept["state"] == "processed"
    texts = conn.execute("SELECT page, text FROM evidence_text WHERE evidence_id = 'ev-a' ORDER BY page").fetchall()
    assert [tuple(row) for row in texts] == [(1, "one"), (2, "two")]
    assert [tuple(row) for row in conn.execute("SELECT evidence_id, state FROM job")] == [("ev-a", "done")]
    left = conn.execute("SELECT COUNT(*) FROM evidence_text WHERE evidence_id <> 'ev-a'").fetchone()[0]
    assert left == 0
    assert {row[0] for row in conn.execute("SELECT evidence_id FROM evidence_fts")} == {"ev-a"}


def test_merge_points_every_reference_at_the_kept_record(conn):
    original(conn, "ev-a", at="2026-11-01T10:00:00Z")
    original(conn, "ev-b", at="2026-11-02T10:00:00Z")
    conn.execute(
        "INSERT INTO host_message(source_update_id, kind, chat_id, message_id, sender_id, date, created_at) "
        "VALUES (7, 'batch', 1, 70, 1, 1, 1)"
    )
    conn.execute("INSERT INTO host_message_item(host_message_id, position, evidence_id) VALUES (1, 0, 'ev-b')")
    conn.execute(
        "INSERT INTO draft(id, chat_id, person_id, state, revision, created_at, updated_at) "
        "VALUES (1, 1, 'owner', 'open', 1, 1, 1)"
    )
    conn.execute("INSERT INTO draft_page(draft_id, revision, position, evidence_id) VALUES (1, 1, 0, 'ev-b')")
    conn.execute(
        "INSERT INTO fact(key, version, space_id, statement, source_kind, source_evidence_id, source_page, quote, "
        "status, derived_under_external, created_by, created_at) "
        "VALUES ('k', 1, 'shared', 's', 'record', 'ev-b', 1, 'q', 'extracted', 0, 'owner', 1)"
    )
    conn.execute("INSERT INTO keeping(id, person_id, fact_key, since) VALUES (1, 'owner', 'k', 1)")
    conn.execute("INSERT INTO keeping_said(id, keeping_id, evidence_id, at) VALUES ('k-1', 1, 'ev-b', 1)")
    conn.execute(
        "INSERT INTO disclosure_log(at, person_id, tool, kind, item, space_id) "
        "VALUES (1, 'owner', 'get', 'record', 'ev-b', 'shared')"
    )
    original(conn, "ev-pdf", sha="c" * 64, channel="core")
    conn.execute("UPDATE evidence SET derived_from = ? WHERE id = 'ev-pdf'", (json.dumps(["ev-b", "ev-x"]),))
    merge.merge_records(conn, ["ev-a", "ev-b"])
    assert {row[0] for row in conn.execute("SELECT evidence_id FROM arrival")} == {"ev-a"}
    assert conn.execute("SELECT COUNT(*) FROM arrival").fetchone()[0] == 2
    assert conn.execute("SELECT evidence_id FROM host_message_item").fetchone()[0] == "ev-a"
    assert conn.execute("SELECT evidence_id FROM draft_page").fetchone()[0] == "ev-a"
    assert conn.execute("SELECT source_evidence_id FROM fact").fetchone()[0] == "ev-a"
    assert conn.execute("SELECT evidence_id FROM keeping_said").fetchone()[0] == "ev-a"
    assert conn.execute("SELECT item FROM disclosure_log").fetchone()[0] == "ev-a"
    derived = conn.execute("SELECT derived_from FROM evidence WHERE id = 'ev-pdf'").fetchone()[0]
    assert json.loads(derived) == ["ev-a", "ev-x"]


def test_merge_keeps_the_matters_of_a_twin(conn):
    """#261: the twin's place in a matter is the kept record's, once."""
    original(conn, "ev-a", at="2026-11-01T10:00:00Z")
    original(conn, "ev-b", at="2026-11-02T10:00:00Z")
    conn.execute(
        "INSERT INTO matter(id, space_id, title, state, created_by, created_at, updated_at) "
        "VALUES (1, 'shared', 'house', 'open', 'owner', 1, 1), (2, 'shared', 'car', 'open', 'owner', 1, 1)"
    )
    conn.execute(
        "INSERT INTO matter_record(matter_id, evidence_id, added_by, added_at) "
        "VALUES (1, 'ev-b', 'owner', 1), (2, 'ev-a', 'owner', 1), (2, 'ev-b', 'owner', 2)"
    )
    assert merge.merge_records(conn, ["ev-a", "ev-b"]) == "ev-a"
    rows = conn.execute("SELECT matter_id, evidence_id, added_at FROM matter_record ORDER BY matter_id").fetchall()
    assert [tuple(row) for row in rows] == [(1, "ev-a", 1), (2, "ev-a", 1)]


def test_merge_records_what_it_removed(conn):
    original(conn, "ev-a", at="2026-11-01T10:00:00Z")
    original(conn, "ev-b", at="2026-11-02T10:00:00Z")
    conn.execute("UPDATE evidence SET documents_path = 'Shared/2026/11/ev-b-a.pdf' WHERE id = 'ev-b'")
    merge.merge_records(conn, ["ev-a", "ev-b"])
    row = conn.execute("SELECT * FROM merged_record").fetchone()
    assert (row["old_id"], row["into_id"], row["incoming_path"], row["documents_path"], row["sha256"]) == (
        "ev-b",
        "ev-a",
        "2026/11/ev-b-a.pdf",
        "Shared/2026/11/ev-b-a.pdf",
        SHA,
    )
    assert row["cleaned"] == 0


def test_merge_never_crosses_spaces_or_touches_cores_records(conn):
    original(conn, "ev-shared", at="2026-11-01T10:00:00Z")
    original(conn, "ev-personal", space="personal:owner", at="2026-11-02T10:00:00Z")
    original(conn, "ev-core-1", channel="core", at="2026-11-03T10:00:00Z")
    original(conn, "ev-core-2", channel="core", at="2026-11-04T10:00:00Z")
    original(conn, "ev-big", state="too_large", at="2026-11-05T10:00:00Z")
    assert merge.merge_all(conn) == 0
    assert len(ids(conn)) == 5


def test_merge_all_merges_each_group(conn):
    original(conn, "ev-a", at="2026-11-01T10:00:00Z")
    original(conn, "ev-b", at="2026-11-02T10:00:00Z")
    original(conn, "ev-c", sha="d" * 64, space="personal:owner", at="2026-11-01T10:00:00Z")
    original(conn, "ev-d", sha="d" * 64, space="personal:owner", at="2026-11-02T10:00:00Z")
    assert merge.merge_all(conn) == 2
    assert ids(conn) == ["ev-a", "ev-c"]


def test_the_kept_index_has_every_arrivals_caption(conn):
    original(conn, "ev-a", at="2026-11-01T10:00:00Z", caption="residence")
    original(conn, "ev-b", at="2026-11-02T10:00:00Z", caption="renewal")
    merge.merge_records(conn, ["ev-a", "ev-b"])
    hits = find(conn, ("shared",), ("stored",), ["renewal"], 10)
    assert [hit.evidence_id for hit in hits] == ["ev-a"]


def test_resolve_follows_a_chain(conn):
    conn.execute("INSERT INTO merged_record(old_id, into_id, sha256) VALUES ('ev-1', 'ev-2', ?)", (SHA,))
    conn.execute("INSERT INTO merged_record(old_id, into_id, sha256) VALUES ('ev-2', 'ev-3', ?)", (SHA,))
    assert merge.resolve(conn, "ev-1") == "ev-3"
    assert merge.resolve(conn, "ev-9") == "ev-9"


def stored(tmp_path, conn, record_id, data=b"%PDF same", *, documents=True):
    """The record's file in incoming/ and, when copied, its copy and card in the documents folder."""
    incoming, folder = tmp_path / "incoming", tmp_path / "documents"
    path = conn.execute("SELECT incoming_path FROM evidence WHERE id = ?", (record_id,)).fetchone()[0]
    (incoming / path).parent.mkdir(parents=True, exist_ok=True)
    (incoming / path).write_bytes(data)
    if documents:
        copy = folder / "Shared" / path
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes(data)
        (copy.parent / f"{record_id}.card.json").write_text("{}")
        conn.execute("UPDATE evidence SET documents_path = ? WHERE id = ?", (f"Shared/{path}", record_id))
    return incoming, folder


def twins(tmp_path, conn, kept_data=b"%PDF same"):
    import hashlib

    sha = hashlib.sha256(b"%PDF same").hexdigest()
    original(conn, "ev-a", sha=sha, at="2026-11-01T10:00:00Z")
    original(conn, "ev-b", sha=sha, at="2026-11-02T10:00:00Z")
    incoming, folder = stored(tmp_path, conn, "ev-a", kept_data)
    stored(tmp_path, conn, "ev-b")
    merge.merge_records(conn, ["ev-a", "ev-b"])
    return incoming, folder


async def test_cleanup_removes_a_merged_twins_files_and_card(tmp_path, core_db):
    _, conn, _ = core_db
    incoming, folder = twins(tmp_path, conn)
    conn.execute("UPDATE evidence SET copy_state = 'copied'")
    events = EventLog(conn)
    assert await merge.clean_merged(conn, incoming, DocumentsFolder(folder), events) == 1
    assert not (incoming / "2026/11/ev-b-a.pdf").exists()
    assert not (folder / "Shared/2026/11/ev-b-a.pdf").exists()
    assert not (folder / "Shared/2026/11/ev-b.card.json").exists()
    assert (incoming / "2026/11/ev-a-a.pdf").exists()
    assert (folder / "Shared/2026/11/ev-a.card.json").exists()
    assert conn.execute("SELECT cleaned FROM merged_record").fetchone()[0] == 1


@pytest.mark.parametrize("kept", [None, b"other bytes"])
async def test_cleanup_keeps_a_file_whose_twin_is_gone(tmp_path, core_db, kept):
    _, conn, _ = core_db
    incoming, folder = twins(tmp_path, conn, kept_data=kept or b"%PDF same")
    if kept is None:
        (incoming / "2026/11/ev-a-a.pdf").unlink()
    assert await merge.clean_merged(conn, incoming, DocumentsFolder(folder), EventLog(conn)) == 0
    assert (incoming / "2026/11/ev-b-a.pdf").exists()
    assert (folder / "Shared/2026/11/ev-b-a.pdf").exists()
    assert conn.execute("SELECT cleaned FROM merged_record").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM event_log WHERE kind = 'merged_cleaned'").fetchone()[0] == 1


async def test_cleanup_after_a_crash_finishes_the_rest(tmp_path, core_db):
    _, conn, _ = core_db
    incoming, folder = twins(tmp_path, conn)
    conn.execute("UPDATE evidence SET copy_state = 'copied'")
    (incoming / "2026/11/ev-b-a.pdf").unlink()  # the run before got this far
    assert await merge.clean_merged(conn, incoming, DocumentsFolder(folder), EventLog(conn)) == 1
    assert not (folder / "Shared/2026/11/ev-b-a.pdf").exists()
    assert await merge.clean_merged(conn, incoming, DocumentsFolder(folder), EventLog(conn)) == 0


async def test_a_missing_documents_folder_defers_the_cleanup(tmp_path, core_db):
    import shutil

    _, conn, _ = core_db
    incoming, folder = twins(tmp_path, conn)
    conn.execute("UPDATE evidence SET copy_state = 'copied'")
    shutil.move(folder, tmp_path / "unmounted")
    assert await merge.clean_merged(conn, incoming, DocumentsFolder(folder), EventLog(conn)) == 0
    assert (incoming / "2026/11/ev-b-a.pdf").exists()
    shutil.move(tmp_path / "unmounted", folder)
    assert await merge.clean_merged(conn, incoming, DocumentsFolder(folder), EventLog(conn)) == 1


async def test_cleanup_keeps_a_documents_copy_that_changed(tmp_path, core_db):
    """The final review's I5a: only a copy byte-identical to the kept original is removed; an edited one stays."""
    _, conn, _ = core_db
    incoming, folder = twins(tmp_path, conn)
    conn.execute("UPDATE evidence SET copy_state = 'copied'")
    (folder / "Shared/2026/11/ev-b-a.pdf").write_bytes(b"%PDF annotated by the owner")
    assert await merge.clean_merged(conn, incoming, DocumentsFolder(folder), EventLog(conn)) == 0
    assert (folder / "Shared/2026/11/ev-b-a.pdf").read_bytes() == b"%PDF annotated by the owner"
    assert (incoming / "2026/11/ev-b-a.pdf").exists()


async def test_cleanup_waits_until_the_kept_record_is_copied(tmp_path, core_db):
    """The final review's I5b: the twin's copy may be the folder's only one until the kept record's copy is made."""
    _, conn, _ = core_db
    incoming, folder = twins(tmp_path, conn)
    conn.execute("UPDATE evidence SET copy_state = 'failed'")
    assert await merge.clean_merged(conn, incoming, DocumentsFolder(folder), EventLog(conn)) == 0
    assert (folder / "Shared/2026/11/ev-b-a.pdf").exists()
    conn.execute("UPDATE evidence SET copy_state = 'copied'")
    assert await merge.clean_merged(conn, incoming, DocumentsFolder(folder), EventLog(conn)) == 1


async def test_a_held_back_cleanup_logs_once_and_hashes_once(tmp_path, core_db, monkeypatch):
    """The final review's I4: a pass every few seconds neither fills the event log nor rereads the kept file."""
    import shutil

    _, conn, _ = core_db
    incoming, folder = twins(tmp_path, conn)
    conn.execute("UPDATE evidence SET copy_state = 'copied'")
    shutil.move(folder, tmp_path / "unmounted")
    hashed = []
    real = merge._holds
    monkeypatch.setattr(merge, "_holds", lambda *args: hashed.append(1) or real(*args))
    memo: dict = {}
    for _ in range(3):
        assert await merge.clean_merged(conn, incoming, DocumentsFolder(folder), EventLog(conn), memo) == 0
    assert conn.execute("SELECT COUNT(*) FROM event_log WHERE kind = 'merged_cleaned'").fetchone()[0] == 1
    assert len(hashed) <= 1


def test_merge_points_an_extraction_at_the_kept_record(conn):
    original(conn, "ev-a", at="2026-11-01T10:00:00Z")
    original(conn, "ev-b", at="2026-11-02T10:00:00Z")
    conn.execute(
        "INSERT INTO extraction(evidence_id, text_hash, space_id, state, queued_at) VALUES ('ev-b', 'h', 'shared', "
        "'done', 1)"
    )
    merge.merge_records(conn, ["ev-a", "ev-b"])
    assert conn.execute("SELECT evidence_id FROM extraction").fetchone()[0] == "ev-a"


def test_merging_twins_that_both_have_an_extraction_of_one_text(conn):
    """The final review's C1: an album holding one PDF twice; both twins were queued for extraction with one text
    hash; the merge keeps one row and never breaks on the (record, text) uniqueness."""
    original(conn, "ev-a", at="2026-11-01T10:00:00Z")
    original(conn, "ev-b", at="2026-11-02T10:00:00Z")
    for record_id in ("ev-a", "ev-b"):
        conn.execute(
            "INSERT INTO extraction(evidence_id, text_hash, space_id, state, queued_at) VALUES (?, 'h', 'shared', "
            "'queued', 1)",
            (record_id,),
        )
    merge.merge_records(conn, ["ev-a", "ev-b"])
    assert [tuple(row) for row in conn.execute("SELECT evidence_id, text_hash FROM extraction")] == [("ev-a", "h")]


def test_merge_moves_done_evidence_and_filings(conn):
    """#593.1: a period closed by a receipt, and the receipt's filing, follow the kept record; a twin's own filing goes
    with its twin extraction."""
    from datetime import date as _date

    from klepa_core import matters
    from klepa_core.recurrence import Rule

    original(conn, "ev-a", at="2026-11-01T10:00:00Z")
    original(conn, "ev-b", at="2026-11-02T10:00:00Z")
    item = matters.new_item(conn, space_id="shared", created_by="owner", text="rent", on_date=_date(2027, 1, 20),
                            rule=Rule("monthly", day=20), todo=True, kind="due", now=1.0)  # fmt: skip
    conn.execute(
        "INSERT INTO item_done(item_id, occurrence, done_by, done_at, evidence) VALUES (?, '2027-01-20', 'owner', "
        "1, 'ev-b')",
        (item,),
    )
    for record_id, text in (("ev-a", "h"), ("ev-b", "h"), ("ev-b", "other")):
        extraction = conn.execute(
            "INSERT INTO extraction(evidence_id, text_hash, space_id, state, queued_at) VALUES (?, ?, 'shared', "
            "'done', 1)",
            (record_id, text),
        ).lastrowid
        conn.execute(
            "INSERT INTO filing(extraction_id, evidence_id, fresh, state, queued_at) VALUES (?, ?, 1, 'done', 1)",
            (extraction, record_id),
        )
    merge.merge_records(conn, ["ev-a", "ev-b"])
    assert conn.execute("SELECT evidence FROM item_done").fetchone()[0] == "ev-a"
    assert sorted(row[0] for row in conn.execute("SELECT evidence_id FROM filing")) == ["ev-a", "ev-a"]
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
