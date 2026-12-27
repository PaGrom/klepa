import dataclasses
import errno
import hashlib
import json
import threading
from datetime import UTC, datetime

import pytest

from helpers import wait_until
from klepa_core import db, keeping
from klepa_core.cards import card_file_name, read_card
from klepa_core.documents import DocumentsFolder, DocumentsTimeout
from klepa_core.durable import partial_name
from klepa_core.events import EventLog
from klepa_core.evidence import EvidenceStore, IncomingFile, ingest_key
from klepa_core.names import disk_name
from klepa_core.privacy import PrivacyJournal

KEY = b"k" * 32
SEPT30_2230_UTC = int(datetime(2026, 9, 30, 22, 30, tzinfo=UTC).timestamp())


@pytest.fixture
def store(make_config):
    cfg = make_config()
    cfg.incoming_dir.mkdir(mode=0o700)  # init_layout creates it before Core runs
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    db.seed(conn, cfg)
    return EvidenceStore(conn, cfg.incoming_dir, cfg.documents_dir, KEY, cfg.timezone, EventLog(conn))


def incoming(message_id=7, data=b"%PDF test", name="Contract.pdf", date=SEPT30_2230_UTC):
    return IncomingFile(
        update_id=1000 + message_id,
        chat_id=111111,
        message_id=message_id,
        message_date=date,
        person_id="owner",
        space_id="shared",
        kind="file",
        original_name=name,
        mime="application/pdf",
        data=data,
        file_id="F",
        file_unique_id="U",
        media_group_id=None,
        caption=None,
    )


async def test_ingest_writes_original_once_in_local_month(store):
    row = await store.ingest(incoming())
    assert row["incoming_path"].startswith("2026/10/")  # 00:30 on 1 October in Berlin
    assert (store.incoming_dir / row["incoming_path"]).read_bytes() == b"%PDF test"
    assert row["sha256"] == hashlib.sha256(b"%PDF test").hexdigest()
    assert (row["state"], row["copy_state"], row["authenticated_subject"]) == ("stored", "pending", "owner")
    again = await store.ingest(incoming())
    assert again["id"] == row["id"]
    assert len([p for p in store.incoming_dir.rglob("*") if p.is_file()]) == 1


async def test_copy_to_documents_with_signed_card(store):
    row = await store.ingest(incoming())
    assert await store.copy_pending() == 1
    copied = store.conn.execute("SELECT * FROM evidence WHERE id=?", (row["id"],)).fetchone()
    assert copied["copy_state"] == "copied"
    assert copied["documents_path"].startswith("Shared/2026/10/")
    target = store.documents_dir / copied["documents_path"]
    assert target.read_bytes() == b"%PDF test"
    card = read_card(target.parent / card_file_name(row["id"]), KEY)
    assert card["sha256"] == row["sha256"]
    assert card["authenticated_subject"] == "owner"
    assert await store.copy_pending() == 0


async def test_documents_unavailable_defers_copy(store):
    row = await store.ingest(incoming())
    store.documents_dir.chmod(0o500)
    try:
        assert await store.copy_pending() == 0
        assert await store.copy_pending() == 0
        state = store.conn.execute("SELECT copy_state FROM evidence WHERE id=?", (row["id"],)).fetchone()[0]
        assert state == "pending"
        assert store.events.kinds().count("documents_copy_deferred") == 1  # logged once, not every retry
    finally:
        store.documents_dir.chmod(0o700)
    assert await store.copy_pending() == 1


async def test_stale_partial_from_a_crash_does_not_block_copy(store):
    row = await store.ingest(incoming())
    target_dir = store.documents_dir / "Shared" / "2026" / "10"
    target_dir.mkdir(parents=True)
    (target_dir / partial_name(row["disk_name"])).write_bytes(b"half")
    assert await store.copy_pending() == 1
    assert (target_dir / row["disk_name"]).read_bytes() == b"%PDF test"


async def test_too_large_is_recorded_without_a_file(store):
    row = store.record_too_large(incoming(message_id=8, data=b""), 25 * 1024 * 1024)
    assert (row["state"], row["copy_state"], row["size"]) == ("too_large", "none", 25 * 1024 * 1024)
    assert not [p for p in store.incoming_dir.rglob("*") if p.is_file()]


async def test_missing_documents_root_is_not_recreated(store):
    await store.ingest(incoming())
    store.documents_dir.rmdir()
    assert await store.copy_pending() == 0
    assert not store.documents_dir.exists()
    store.documents_dir.mkdir()
    assert await store.copy_pending() == 1


async def test_leftovers_of_an_interrupted_save_are_reused(store):
    f = incoming()
    evidence_id = store.evidence_id_for(ingest_key(f.chat_id, f.message_id))
    month_dir = store.incoming_dir / "2026" / "10"
    month_dir.mkdir(parents=True)
    name = disk_name(evidence_id, f.original_name)
    (month_dir / partial_name(name)).write_bytes(b"half")  # died while writing
    (month_dir / name).write_bytes(f.data)  # an earlier attempt finished the file but not the row
    row = await store.ingest(f)
    assert row["id"] == evidence_id
    assert sorted(p.name for p in month_dir.iterdir()) == [name]


async def test_different_bytes_under_our_name_are_refused(store):
    f = incoming()
    month_dir = store.incoming_dir / "2026" / "10"
    month_dir.mkdir(parents=True)
    name = disk_name(store.evidence_id_for(ingest_key(f.chat_id, f.message_id)), f.original_name)
    (month_dir / name).write_bytes(b"something else")
    with pytest.raises(FileExistsError):
        await store.ingest(f)
    assert (month_dir / name).read_bytes() == b"something else"


@pytest.mark.parametrize(
    ("kind", "mime", "suffix"),
    [
        ("photo", "image/jpeg", "-photo.jpg"),
        ("voice", "audio/ogg", "-voice.ogg"),
        ("video", "video/mp4", "-video.mp4"),
        ("audio", "audio/mpeg", "-audio.mp3"),
        ("file", "application/pdf", "-file.pdf"),
        ("file", None, "-file"),
    ],
)
async def test_unnamed_files_get_their_kind_and_an_extension(store, kind, mime, suffix):
    row = await store.ingest(dataclasses.replace(incoming(), kind=kind, mime=mime, original_name=None))
    assert row["disk_name"].endswith(suffix)
    assert row["original_name"] is None


async def test_a_hanging_documents_folder_defers_the_copy_and_reports_it(store, monkeypatch):
    store.documents = DocumentsFolder(store.documents_dir, timeout=0.2)
    release = threading.Event()
    write_copy = store._write_copy

    def hanging(*args):
        release.wait()
        write_copy(*args)

    monkeypatch.setattr(store, "_write_copy", hanging)
    await store.ingest(incoming())
    assert await store.copy_pending() == 0
    assert store.last_copy_error == ("DocumentsTimeout", errno.ETIMEDOUT)
    release.set()  # the folder answers again, and the stuck call finishes its copy
    await wait_until(lambda: not store.documents.stuck)
    store.documents.timeout = 10.0  # the folder answers: a loaded test machine must not time out the real copy
    assert await store.copy_pending() == 1  # the finished copy is recognised, not written twice
    assert store.last_copy_error is None


async def test_a_copy_conflict_is_tried_again_after_a_restart(store):
    row = await store.ingest(incoming())
    target_dir = store.documents_dir / "Shared" / "2026" / "10"
    target_dir.mkdir(parents=True)
    (target_dir / row["disk_name"]).write_bytes(b"someone else's file")
    assert await store.copy_pending() == 0
    assert store.conn.execute("SELECT copy_state FROM evidence").fetchone()[0] == "failed"
    (target_dir / row["disk_name"]).unlink()  # the owner clears the conflict
    assert store.retry_failed_copies() == 1
    assert await store.copy_pending() == 1


def indexed(store, record_id):
    rows = store.conn.execute("SELECT page, body, name, caption FROM evidence_fts WHERE evidence_id=?", (record_id,))
    return [tuple(row) for row in rows]


async def test_a_stored_original_is_found_by_its_name_and_caption(store):
    """Search reads one index: an original is in it from the moment it is stored, by its name and caption (page 0);
    its text joins later, page by page, once a reader has read it."""
    row = await store.ingest(dataclasses.replace(incoming(), caption="policy for the car"))
    assert indexed(store, row["id"]) == [(0, "", "Contract.pdf", "policy for the car")]
    big = store.record_too_large(incoming(message_id=8, name="Scan.pdf"), 30_000_000)
    assert indexed(store, big["id"]) == [(0, "", "Scan.pdf", "")]
    await store.ingest(incoming())  # the same message again: still one row
    assert len(indexed(store, row["id"])) == 1


async def test_a_record_core_made_is_kept_like_an_original_with_its_sources_and_its_pages_texts(store):
    """A document from photos (stage 2c-1): stored once under the person, its sources in order, found by its text."""
    made = await store.ingest_derived(
        "draft:1:1",
        space_id="shared",
        person_id="owner",
        chat_id=111111,
        message_id=0,
        name="Document 2026-10-19.pdf",
        mime="application/pdf",
        data=b"%PDF made",
        sources=["ev2", "ev1"],
        texts=["the lease, page one", ""],
    )
    assert (made["channel"], made["kind"], made["state"], made["copy_state"]) == (
        "core",
        "file",
        "processed",
        "pending",
    )
    assert (made["authenticated_subject"], made["update_id"]) == ("owner", 0)
    assert (json.loads(made["tags"]), json.loads(made["derived_from"])) == (["derived"], ["ev2", "ev1"])
    assert (store.incoming_dir / made["incoming_path"]).read_bytes() == b"%PDF made"
    assert made["sha256"] == hashlib.sha256(b"%PDF made").hexdigest()
    texts = store.conn.execute("SELECT page, text FROM evidence_text WHERE evidence_id=?", (made["id"],)).fetchall()
    assert [tuple(row) for row in texts] == [(1, "the lease, page one")]  # a page without text keeps no row
    job = store.conn.execute("SELECT kind, state, pages FROM job WHERE evidence_id=?", (made["id"],)).fetchone()
    assert tuple(job) == ("pdf", "done", 2)  # read from the start: no reader ever reads it
    found = store.conn.execute("SELECT evidence_id, page FROM evidence_fts WHERE evidence_fts MATCH 'lease'")
    assert [tuple(row) for row in found] == [(made["id"], 1)]
    again = await store.ingest_derived(
        "draft:1:1",
        space_id="shared",
        person_id="owner",
        chat_id=111111,
        message_id=0,
        name="Document 2026-10-19.pdf",
        mime="application/pdf",
        data=b"%PDF made",
        sources=["ev2", "ev1"],
        texts=["the lease, page one", ""],
    )
    assert again["id"] == made["id"]
    assert store.conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == 1


async def test_a_record_core_made_is_copied_once_its_sources_albums_are_quiet_with_its_sources_on_its_card(store):
    """It came in no batch; since stage 2c-2 its PDF goes out at once, and its copy waits for its sources' albums
    (none here: copied at once)."""
    made = await store.ingest_derived(
        "draft:1:1",
        space_id="shared",
        person_id="owner",
        chat_id=111111,
        message_id=0,
        name="Document 2026-10-19.pdf",
        mime="application/pdf",
        data=b"%PDF made",
        sources=["ev2", "ev1"],
        texts=["page one"],
    )
    assert await store.copy_pending(ready=lambda row: row["channel"] == "core" and store.derived_ready(row, 60.0)) == 1
    row = store.conn.execute("SELECT copy_state, documents_path FROM evidence WHERE id=?", (made["id"],)).fetchone()
    copy = store.documents_dir / row["documents_path"]
    assert (row["copy_state"], copy.read_bytes()) == ("copied", b"%PDF made")
    card = read_card(copy.parent / card_file_name(made["id"]), KEY)
    assert card["derived_from"] == ["ev2", "ev1"]


async def test_a_record_made_from_an_album_moves_with_it_until_it_is_copied_and_then_counts(store):
    """Review 1's I4: a late private caption makes the album personal; what Core made of its photos goes with it."""
    for message_id in (1, 2):
        await store.ingest(dataclasses.replace(incoming(message_id), kind="photo", media_group_id="a"))
    album = [row["id"] for row in store.conn.execute("SELECT id FROM evidence ORDER BY message_id")]
    made = await store.ingest_derived(
        "draft:1:1",
        space_id="shared",
        person_id="owner",
        chat_id=111111,
        message_id=0,
        name="Document.pdf",
        mime="application/pdf",
        data=b"%PDF made",
        sources=[album[1]],
        texts=["page"],
    )
    store.move_album(111111, "a", "personal:owner")
    assert store.conn.execute("SELECT space_id FROM evidence WHERE id=?", (made["id"],)).fetchone()[0] == (
        "personal:owner"
    )
    store.conn.execute("UPDATE evidence SET space_id='shared', copy_state='copied'")
    assert store.album_copied_count(111111, "a") == 3  # the two photos and the document made of one
    store.move_album(111111, "a", "personal:owner")
    assert store.conn.execute("SELECT space_id FROM evidence WHERE id=?", (made["id"],)).fetchone()[0] == "shared"


async def test_a_pass_stops_at_the_first_documents_error(store):
    """Stage 1b's deferred minor: with the folder gone, a pass must not read and hash every pending original again
    before each one fails the same way."""
    for message_id in (7, 8, 9):
        await store.ingest(incoming(message_id=message_id, data=b"%PDF " + bytes([message_id])))
    calls = []
    real = store.documents.call

    async def counted(function, *args, **kwargs):
        calls.append(function)
        return await real(function, *args, **kwargs)

    store.documents.call = counted
    store.documents_dir.chmod(0o500)
    try:
        assert await store.copy_pending() == 0
    finally:
        store.documents_dir.chmod(0o700)
    assert len(calls) == 1
    assert store.last_copy_error is not None
    assert await store.copy_pending() == 3


# ---- #700: a private word while a file is being copied to the shared folder ----------------------------------------
def files_in(store):
    """The files of the documents folder by their space's folder, a card as "card"."""
    names = dict(store.conn.execute("SELECT folder, space_id FROM space"))
    found = sorted(
        (names[path.relative_to(store.documents_dir).parts[0]], "card" if path.suffix == ".json" else "file")
        for path in store.documents_dir.rglob("*")
        if path.is_file()
    )
    return found


OWN = [("personal:owner", "card"), ("personal:owner", "file")]
SHARED = [("shared", "card"), ("shared", "file")]


def during_the_copy(store, act, *, fail=None):
    """`act` runs once, when the first copy is written and Core has not heard of it yet; then `fail` is raised."""
    real, done = store.documents.call, []

    async def call(function, *args, **kwargs):
        result = await real(function, *args, **kwargs)
        if function == store._write_copy and not done:
            done.append(True)
            act()
            if fail is not None:
                raise fail
        return result

    store.documents.call = call


async def test_a_private_word_during_the_copy_takes_it_back_from_the_shared_folder(store):
    """#700: the record went private and its copy stayed in the shared folder."""
    row = await store.ingest(dataclasses.replace(incoming(), media_group_id="a"))
    during_the_copy(store, lambda: store.move_album(111111, "a", "personal:owner"))
    assert await store.copy_pending() == 1
    assert files_in(store) == OWN
    row = store.conn.execute("SELECT * FROM evidence WHERE id=?", (row["id"],)).fetchone()
    assert (row["space_id"], row["copy_state"]) == ("personal:owner", "copied")
    copy = store.documents_dir / row["documents_path"]
    assert copy.read_bytes() == b"%PDF test"
    assert read_card(copy.with_name(card_file_name(row["id"])), KEY)["space_id"] == "personal:owner"


async def test_a_copy_core_never_heard_of_is_taken_back_once_the_record_is_private(store):
    """#700: the folder hung, or Core stopped, once the copy was written; the private word came before the next pass."""
    await store.ingest(dataclasses.replace(incoming(), media_group_id="a"))
    during_the_copy(store, lambda: None, fail=DocumentsTimeout())
    assert await store.copy_pending() == 0
    assert files_in(store) == SHARED
    store.move_album(111111, "a", "personal:owner")
    assert await store.copy_pending() == 1
    assert files_in(store) == OWN


async def test_a_copy_core_never_heard_of_stays_when_the_record_does(store):
    await store.ingest(incoming())
    during_the_copy(store, lambda: None, fail=DocumentsTimeout())
    assert await store.copy_pending() == 0
    assert await store.copy_pending() == 1
    assert files_in(store) == SHARED


async def test_a_file_somebody_changed_in_the_shared_folder_is_never_deleted(store):
    """#700: what lies there is no longer the bytes Core wrote."""
    row = await store.ingest(dataclasses.replace(incoming(), media_group_id="a"))

    def changed_and_private():
        [copy] = store.documents_dir.rglob("*.pdf")
        copy.write_bytes(b"somebody's own words")
        store.move_album(111111, "a", "personal:owner")

    during_the_copy(store, changed_and_private)
    assert await store.copy_pending() == 0
    [copy] = store.documents_dir.rglob("*.pdf")
    assert copy.read_bytes() == b"somebody's own words"
    state = store.conn.execute("SELECT copy_state FROM evidence WHERE id=?", (row["id"],)).fetchone()[0]
    assert state == "failed"
    kinds = [event[0] for event in store.conn.execute("SELECT kind FROM event_log")]
    assert "documents_copy_conflict" in kinds


async def test_the_shared_copy_of_a_record_merged_into_a_private_twin_goes_too(store):
    """#700 with #62: the record went private with its copy unheard of, and merged into its person's own twin."""
    await store.ingest(dataclasses.replace(incoming(7), space_id="personal:owner"))
    assert await store.copy_pending() == 1
    await store.ingest(dataclasses.replace(incoming(8), media_group_id="a"))
    during_the_copy(store, lambda: None, fail=DocumentsTimeout())
    assert await store.copy_pending() == 0
    assert files_in(store) == OWN + SHARED
    store.move_album(111111, "a", "personal:owner")
    assert store.merge_settled(settled) == 1
    assert await store.clean_merged() == 1
    assert files_in(store) == OWN


# ---- #62: one document, many arrivals -----------------------------------------------------------------------------
def settled(row):
    return True


def files(store):
    return [p for p in store.incoming_dir.rglob("*") if p.is_file()]


async def test_a_known_document_takes_an_arrival_and_no_file(store):
    first = await store.ingest(incoming(7), settled)
    again = await store.ingest(dataclasses.replace(incoming(8), caption="the renewal"), settled)
    assert again["id"] == first["id"]
    assert len(files(store)) == 1
    keys = [row[0] for row in store.conn.execute("SELECT ingest_key FROM arrival ORDER BY message_id")]
    assert keys == [ingest_key(111111, 7), ingest_key(111111, 8)]
    assert store.arrival(ingest_key(111111, 8))["caption"] == "the renewal"


async def test_a_redelivered_arrival_is_kept_once(store):
    await store.ingest(incoming(7), settled)
    await store.ingest(incoming(8), settled)
    await store.ingest(dataclasses.replace(incoming(8), update_id=5555), settled)
    assert store.conn.execute("SELECT COUNT(*) FROM arrival").fetchone()[0] == 2
    assert store.conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == 1


async def test_a_known_file_sent_privately_is_a_document_of_the_personal_space(store):
    shared = await store.ingest(incoming(7), settled)
    personal = await store.ingest(dataclasses.replace(incoming(8), space_id="personal:owner"), settled)
    assert personal["id"] != shared["id"]
    assert personal["space_id"] == "personal:owner"
    assert len(files(store)) == 2


async def test_an_open_albums_record_takes_no_arrival(store):
    first = await store.ingest(incoming(7), lambda row: False)
    again = await store.ingest(incoming(8), lambda row: False)
    assert again["id"] != first["id"]


async def test_a_forwarded_arrival_makes_the_document_external(store):
    first = await store.ingest(incoming(7), settled)
    await store.ingest(dataclasses.replace(incoming(8), tags=("forwarded", "external")), settled)
    tags = store.conn.execute("SELECT tags FROM evidence WHERE id = ?", (first["id"],)).fetchone()[0]
    assert set(json.loads(tags)) == {"forwarded", "external"}


async def test_every_arrivals_caption_is_searchable(store):
    from klepa_core.search import find

    first = await store.ingest(dataclasses.replace(incoming(7), caption="residence"), settled)
    await store.ingest(dataclasses.replace(incoming(8), caption="renewal"), settled)
    assert [hit.evidence_id for hit in find(store.conn, ("shared",), ("stored",), ["renewal"], 10)] == [first["id"]]


async def test_a_too_large_file_has_its_arrival(store):
    row = store.record_too_large(incoming(9, data=b""), 10**10)
    assert store.arrival(ingest_key(111111, 9))["evidence_id"] == row["id"]


async def test_an_album_item_never_joins_a_document_while_its_album_is_open(store):
    """Its album may still turn personal: the item stays a record of its own until the sweep, once the album
    settled in its final space."""
    first = await store.ingest(incoming(7), settled)
    item = await store.ingest(dataclasses.replace(incoming(8), media_group_id="album"), settled)
    assert item["id"] != first["id"]


async def test_the_sweep_merges_twins_only_within_a_space(store):
    album = dataclasses.replace(incoming(8), media_group_id="album")
    first = await store.ingest(incoming(7), settled)
    await store.ingest(album, settled)
    await store.ingest(dataclasses.replace(incoming(9), space_id="personal:owner"), settled)
    assert store.merge_settled(lambda row: False) == 0  # the album is still open
    assert store.merge_settled(settled) == 1
    rows = store.conn.execute("SELECT id, space_id FROM evidence ORDER BY space_id").fetchall()
    assert [row["space_id"] for row in rows] == ["personal:owner", "shared"]
    assert rows[1]["id"] == first["id"]
    assert store.conn.execute("SELECT COUNT(*) FROM arrival WHERE evidence_id = ?", (first["id"],)).fetchone()[0] == 2


async def test_what_is_kept_of_a_merged_twin_is_signed_for_the_record_that_stayed(store):
    """#1120: a restore has only that one."""
    album = dataclasses.replace(incoming(8), media_group_id="album")
    first, twin = await store.ingest(incoming(7), settled), await store.ingest(album, settled)
    journal = PrivacyJournal(store.conn, store.key)
    with db.transaction(store.conn):
        kept = keeping.keep(store.conn, "owner", "k1", 1.0)
        keeping.said(store.conn, kept, ("it is a ring", "a ring", None, None, None), 1.0, record=twin["id"], page=1)
        keeping.journalled(store.conn, journal)
    assert store.merge_settled(settled) == 1
    rows = store.conn.execute("SELECT action, source FROM privacy_journal ORDER BY seq").fetchall()
    assert [tuple(row) for row in rows] == [("hide", twin["id"]), ("hide", first["id"])]


@pytest.mark.parametrize("state", ["queued", "running"])
async def test_the_sweep_waits_while_a_twin_is_being_read(store, state):
    await store.ingest(incoming(7), settled)
    twin = await store.ingest(dataclasses.replace(incoming(8), media_group_id="album"), settled)
    store.conn.execute(
        "INSERT INTO job(evidence_id, kind, state, created_at) VALUES (?, 'pdf', ?, 1)", (twin["id"], state)
    )
    assert store.merge_settled(settled) == 0
    store.conn.execute("UPDATE job SET state = 'done'")
    assert store.merge_settled(settled) == 1


async def test_a_migrated_original_sent_again_is_an_arrival(store):
    """Stage 3c: a file the old Klepa kept, imported, then sent again through Telegram is an arrival of it."""
    digest = hashlib.sha256(b"%PDF test").hexdigest()
    store.conn.execute(
        "INSERT INTO evidence(id, space_id, kind, original_name, disk_name, incoming_path, mime, size, sha256, "
        "received_at, message_date, channel, chat_id, message_id, update_id, authenticated_subject, ingest_key, "
        "state, tags) VALUES ('ev-old', 'shared', 'file', 'a.pdf', 'a.pdf', '2026/10/a.pdf', 'application/pdf', 9, ?, "
        "'2026-10-01T10:00:00.000+00:00', 1, 'vault', 0, 0, 0, 'owner', 'vault:raw/a.pdf', 'stored', '[\"migrated\"]')",
        (digest,),
    )
    again = await store.ingest(incoming(7), settled)
    assert again["id"] == "ev-old"


async def test_an_original_from_a_path_is_stored_and_hashed(store, tmp_path):
    """Own Bot API server (2026-12-05): a big file comes as a path on the server's disk, not as bytes."""
    data = b"%PDF big" * 1000
    source = tmp_path / "server" / "documents" / "file_1.pdf"
    source.parent.mkdir(parents=True)
    source.write_bytes(data)
    row = await store.ingest(dataclasses.replace(incoming(), data=b"", source=source))
    assert (store.incoming_dir / row["incoming_path"]).read_bytes() == data
    assert (row["sha256"], row["size"]) == (hashlib.sha256(data).hexdigest(), len(data))


async def test_copy_to_documents_never_reads_a_whole_file(store, monkeypatch):
    from pathlib import Path

    row = await store.ingest(incoming())
    monkeypatch.setattr(Path, "read_bytes", lambda self: (_ for _ in ()).throw(AssertionError("read whole")))
    assert await store.copy_pending() == 1
    copied = store.conn.execute("SELECT documents_path FROM evidence WHERE id=?", (row["id"],)).fetchone()[0]
    assert durable_digest(store.documents_dir / copied) == row["sha256"]


def durable_digest(path):
    from klepa_core.durable import sha256_of

    return sha256_of(path)
