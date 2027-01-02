import dataclasses
import re
import sqlite3
import time
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from helpers import schemas_from
from klepa_core import db, matters, periods, whose_summaries
from klepa_core.recurrence import Rule


def item_before(conn, text, day, rule, now):
    """A thing as a version before schema 61 made it: `matters.new_item` writes columns of today."""
    return conn.execute(
        "INSERT INTO item(space_id, created_by, text, on_date, rule, todo, state, source, created_at, updated_at, "
        "kind) VALUES ('shared', 'owner', ?, ?, ?, 1, 'open', 'person', ?, ?, 'due')",
        (text, day.isoformat(), rule.to_json(), now, now),
    ).lastrowid


@pytest.mark.flushes
def test_connect_sets_durability_pragmas(tmp_path):
    conn = db.connect(tmp_path / "core.db")
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL
    assert conn.execute("PRAGMA fullfsync").fetchone()[0] == 1
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_migrate_is_idempotent(tmp_path):
    conn = db.connect(tmp_path / "core.db")
    assert db.migrate(conn) == 75
    assert db.migrate(conn) == 75
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    expected = {"member", "space", "evidence", "outbound", "event_log", "schema_version", "service_binding"}
    assert expected | {"button_action", "alert_state", "snapshot", "job_run"} <= tables
    assert {"host_message", "host_update", "host_run", "host_notice", "host_setting"} <= tables
    assert {"host_tool_call", "job", "evidence_text", "evidence_fts", "host_message_item"} <= tables
    columns = {row[1] for row in conn.execute("PRAGMA table_info(host_message)")}
    assert {"cancelled_at", "interim_key", "interim_state"} <= columns


def test_seed_creates_members_and_spaces(tmp_path, make_config):
    cfg = make_config()
    conn = db.connect(tmp_path / "core.db")
    db.migrate(conn)
    db.seed(conn, cfg)
    db.seed(conn, cfg)
    spaces = {row["space_id"]: row["folder"] for row in conn.execute("SELECT * FROM space")}
    assert spaces == {"shared": "Shared", "personal:owner": "Owner", "personal:member": "Member", "test": "_test"}


def test_transaction_rolls_back_on_error(tmp_path):
    conn = db.connect(tmp_path / "core.db")
    db.migrate(conn)

    def insert_then_fail():
        with db.transaction(conn):
            conn.execute("INSERT INTO event_log(at, kind, data) VALUES ('t', 'k', '{}')")
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        insert_then_fail()
    assert conn.execute("SELECT COUNT(*) FROM event_log").fetchone()[0] == 0


def test_no_step_is_left_out(tmp_path):
    """A database past a number never gets it later, so one that is missing in between is missing for good."""
    conn = db.connect(tmp_path / "core.db")
    latest = db.migrate(conn)
    steps = [int(name[2:]) for name in vars(db) if re.fullmatch(r"_v\d+", name)]
    assert latest == max(steps)
    kept = {row[0] for row in conn.execute("SELECT version FROM schema_version")}
    assert kept == set(range(1, latest + 1))


def test_v1_database_is_upgraded_in_place(tmp_path):
    conn = db.connect(tmp_path / "core.db")
    conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
    with db.transaction(conn):
        for statement in db.SCHEMA_V1:
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (1)")
    conn.execute(
        "INSERT INTO outbound(idempotency_key, origin, method, chat_id, payload, state, created_at, updated_at) "
        "VALUES ('k', 'core', 'sendMessage', 1, '{}', 'PENDING', 't', 't')"
    )
    assert db.migrate(conn) == 75
    assert conn.execute("SELECT bot FROM outbound").fetchone()[0] == "family"


def test_snapshot_generations_are_never_reused(tmp_path):
    conn = db.connect(tmp_path / "core.db")
    db.migrate(conn)
    insert = "INSERT INTO snapshot(day, created_at) VALUES ('2026-10-05', 't')"
    first = conn.execute(insert).lastrowid
    conn.execute("DELETE FROM snapshot WHERE generation=?", (first,))
    assert conn.execute(insert).lastrowid == first + 1


def test_owner_service_chat(tmp_path, make_config):
    cfg = make_config()
    conn = db.connect(tmp_path / "core.db")
    db.migrate(conn)
    db.seed(conn, cfg)
    assert db.owner_service_chat(conn, cfg) is None
    conn.execute("INSERT INTO service_binding(person_id, chat_id, bound_at) VALUES ('owner', 111111, 't')")
    assert db.owner_service_chat(conn, cfg) == 111111


@pytest.mark.parametrize("same_name", [False, True])
def test_a_former_owner_gets_nothing_of_the_new_ones(tmp_path, make_config, same_name):
    """#710: a member who left the config keeps the row with the role `owner`, and the binding. `same_name`: setup calls
    every owner's person_id "owner", so the new one may have the old one's."""
    cfg = make_config()
    conn = db.connect(tmp_path / "core.db")
    db.migrate(conn)
    db.seed(conn, cfg)
    conn.execute("INSERT INTO service_binding(person_id, chat_id, bound_at) VALUES ('owner', 111111, 't')")
    owner = next(member for member in cfg.members if member.role == "owner")
    new = dataclasses.replace(owner, telegram_id=999, name="New", person_id="owner" if same_name else "new")
    cfg = dataclasses.replace(cfg, members=(new, *(member for member in cfg.members if member is not owner)))
    db.seed(conn, cfg)
    assert db.owner_service_chat(conn, cfg) is None
    conn.execute(
        "INSERT INTO service_binding(person_id, chat_id, bound_at) VALUES (?, 999, 't') "
        "ON CONFLICT(person_id) DO UPDATE SET chat_id = excluded.chat_id",
        (new.person_id,),
    )
    assert db.owner_service_chat(conn, cfg) == 999


def test_host_messages_take_kinds_that_later_stages_add(tmp_path):
    conn = db.connect(tmp_path / "core.db")
    db.migrate(conn)
    conn.execute(
        "INSERT INTO host_message(kind, chat_id, message_id, sender_id, date, created_at) "
        "VALUES ('attachment_text', 1, 1, 1, 1, 0)"
    )


def test_records_stored_before_stage_2b_are_found_by_name_and_caption(tmp_path):
    """The search index covers every record: those of earlier stages get theirs when the database is upgraded."""
    conn = db.connect(tmp_path / "core.db")
    conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
    with db.transaction(conn):
        for schema in (db.SCHEMA_V1, db.SCHEMA_V2, db.SCHEMA_V3, db.SCHEMA_V4):
            for statement in schema:
                conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (4)")
    conn.execute("INSERT INTO member(person_id, telegram_id, name, role) VALUES ('owner', 1, 'Owner', 'owner')")
    conn.execute("INSERT INTO space(space_id, kind, owner_person_id, folder) VALUES ('shared', 'shared', NULL, 'S')")
    conn.execute(
        "INSERT INTO evidence(id, space_id, kind, original_name, disk_name, incoming_path, mime, size, sha256, "
        "received_at, channel, chat_id, message_id, update_id, authenticated_subject, ingest_key, state, caption) "
        "VALUES ('ev1', 'shared', 'file', 'Insurance_policy.pdf', 'd', 'p', 'application/pdf', 1, 'h', 't', "
        "'telegram', 1, 1, 1, 'owner', 'k1', 'stored', 'for the car of the \u0111ak')"
    )
    assert db.migrate(conn) == 75
    rows = conn.execute("SELECT evidence_id, page FROM evidence_fts WHERE evidence_fts MATCH 'insur* car'").fetchall()
    assert [(row[0], row[1]) for row in rows] == [("ev1", 0)]
    # folded as the index folds what it is given later: d with stroke as "dj"
    rows = conn.execute("SELECT evidence_id FROM evidence_fts WHERE evidence_fts MATCH 'djak*'").fetchall()
    assert [row[0] for row in rows] == ["ev1"]


def test_a_job_takes_every_kind_a_reader_reads_and_keeps_a_note(tmp_path):
    """The note says what a limit left out of the text ("OCR read the first 50 of 70 scanned pages")."""
    conn = db.connect(tmp_path / "core.db")
    db.migrate(conn)
    conn.execute("INSERT INTO member(person_id, telegram_id, name, role) VALUES ('owner', 1, 'Owner', 'owner')")
    conn.execute("INSERT INTO space(space_id, kind, owner_person_id, folder) VALUES ('shared', 'shared', NULL, 'S')")
    kinds = ("voice", "video", "pdf", "image", "document", "sheet", "text", "zip")
    for n in range(len(kinds)):
        conn.execute(
            "INSERT INTO evidence(id, space_id, kind, received_at, channel, chat_id, message_id, update_id, "
            "authenticated_subject, ingest_key, state) VALUES (?, 'shared', 'file', 't', 'telegram', 1, ?, 1, "
            "'owner', ?, 'stored')",
            (f"ev{n}", n, f"k{n}"),
        )
    for n, kind in enumerate(kinds[:-1]):
        conn.execute(
            "INSERT INTO job(evidence_id, kind, state, created_at, note) VALUES (?, ?, 'done', 0, 'cut')",
            (f"ev{n}", kind),
        )
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        conn.execute("INSERT INTO job(evidence_id, kind, state, created_at) VALUES ('ev7', 'zip', 'queued', 0)")


def test_batches_closed_before_stage_2c1_are_never_looked_at_for_a_draft(tmp_path):
    """A batch the host was given, or skipped, before drafts existed must not make one when Core starts with them."""
    conn = db.connect(tmp_path / "core.db")
    conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
    with db.transaction(conn):
        for schema in (db.SCHEMA_V1, db.SCHEMA_V2, db.SCHEMA_V3, db.SCHEMA_V4, db.SCHEMA_V5, db.SCHEMA_V6):
            for statement in schema:
                conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (6)")
    conn.execute(
        "INSERT INTO host_message(kind, chat_id, message_id, sender_id, date, created_at) "
        "VALUES ('attachment', 1, 1, 1, 1, 0)"
    )
    assert db.migrate(conn) == 75
    assert conn.execute("SELECT draft_checked, draft_id FROM host_message").fetchone()[:] == (1, None)
    conn.execute(
        "INSERT INTO host_message(kind, chat_id, message_id, sender_id, date, created_at) "
        "VALUES ('attachment', 1, 2, 1, 1, 0)"
    )
    assert conn.execute("SELECT draft_checked FROM host_message WHERE message_id = 2").fetchone()[0] == 0


def test_schema_9_holds_pictures_readings_and_draft_titles(tmp_path):
    """Stage 2c-2: titles and closed reasons of drafts, the pictures the model was shown and which records they showed,
    cached thumbnails, background readings by the model, the PDF pages a reading may write, and the reader peers'
    reset marks."""
    conn = db.connect(tmp_path / "core.db")
    conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
    with db.transaction(conn):  # an installation at schema 8, with a draft the model declined
        for schema in (db.SCHEMA_V1, db.SCHEMA_V2, db.SCHEMA_V3, db.SCHEMA_V4, db.SCHEMA_V5, db.SCHEMA_V6):
            for statement in schema:
                conn.execute(statement)
        for schema in (db.SCHEMA_V7, db.SCHEMA_V8):
            for statement in schema:
                conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (8)")
    conn.execute("INSERT INTO member(person_id, telegram_id, name, role) VALUES ('owner', 1, 'Owner', 'owner')")
    conn.execute(
        "INSERT INTO draft(id, chat_id, person_id, state, revision, reply_to, created_at, updated_at) "
        "VALUES (1, 1, 'owner', 'declined', 1, NULL, 0, 0)"
    )
    assert db.migrate(conn) == 75  # and on to the latest
    assert tuple(conn.execute("SELECT closed_reason, title FROM draft WHERE id = 1").fetchone()) == ("model", None)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE draft SET closed_reason = 'other' WHERE id = 1")
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"host_picture", "host_picture_record", "thumb", "reading", "scan_page", "reader_peer"} <= tables
    assert "saved_by_reading" in {row[1] for row in conn.execute("PRAGMA table_info(evidence_text)")}
    reading = {row[1] for row in conn.execute("PRAGMA table_info(reading)")}
    assert {"evidence_id", "page", "space_id", "state", "attempts", "host_message_id", "not_before"} <= reading
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO reading(evidence_id, page, space_id, state, attempts, queued_at) "
            "VALUES ('e', 1, 's', 'x', 0, 0)"
        )


def test_schema_10_adds_memory_and_seeds_member_entities(tmp_path, make_config):
    """Stage 3a: entities, facts with their sources and versions, each person's habits, and the disclosure log; each
    member is an entity of the shared space."""
    cfg = make_config()
    conn = db.connect(tmp_path / "core.db")
    assert db.migrate(conn) == 75
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"entity", "fact", "habit", "disclosure_log"} <= tables
    db.seed(conn, cfg)
    db.seed(conn, cfg)
    rows = sorted(tuple(row) for row in conn.execute("SELECT id, type, space_id FROM entity"))
    assert rows == sorted((f"person:{m.person_id}", "person", "shared") for m in cfg.members)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO habit(person_id, kind, value, quote, source_chat_id, source_message_id, created_at) "
            "VALUES ('owner', 'mood', 'x', 'x', 1, 1, 0)"
        )


def test_v11_fills_the_latin_copy_of_old_rows(tmp_path):
    """Item 53.5 of #53: records indexed before the Latin copy are found in the other script after the upgrade."""
    conn = db.connect(tmp_path / "core.db")
    conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
    with db.transaction(conn):
        for schema in (getattr(db, f"SCHEMA_V{n}") for n in range(1, 11)):
            for statement in schema:
                conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (10)")
    conn.execute(
        "INSERT INTO evidence_fts(body, name, caption, evidence_id, page) VALUES (?, '', '', 'ev1', 1)",
        ("\u041f\u0430\u0440\u043a\u0438\u043d\u0433 \u0441\u0435\u0440\u0432\u0438\u0441",),
    )
    assert db.migrate(conn) == 75
    rows = conn.execute("SELECT evidence_id FROM evidence_fts WHERE evidence_fts MATCH 'latin : parking*'").fetchall()
    assert [row[0] for row in rows] == ["ev1"]


def test_v12_gives_every_original_an_arrival_and_merges_twins(tmp_path):
    """#62: one document per space and content; each sending of an original is an arrival of it."""
    from klepa_core.search import latin_copy

    conn = db.connect(tmp_path / "core.db")
    conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
    conn.create_function("klepa_latin_copy", 3, latin_copy, deterministic=True)
    with db.transaction(conn):
        for schema in (getattr(db, f"SCHEMA_V{n}") for n in range(1, 12)):
            for statement in schema:
                conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (11)")
        conn.execute("INSERT INTO member(person_id, telegram_id, name, role) VALUES ('owner', 1, 'Owner', 'owner')")
        conn.execute(
            "INSERT INTO space(space_id, kind, owner_person_id, folder) VALUES ('shared', 'shared', NULL, 'S')"
        )
    for record_id, sha, message_id, at in (
        ("ev-a", "a" * 64, 10, "2026-11-01T10:00:00Z"),
        ("ev-b", "a" * 64, 11, "2026-11-02T10:00:00Z"),
        ("ev-c", "c" * 64, 12, "2026-11-03T10:00:00Z"),
    ):
        conn.execute(
            "INSERT INTO evidence(id, space_id, kind, original_name, disk_name, incoming_path, mime, size, sha256, "
            "received_at, message_date, channel, chat_id, message_id, update_id, authenticated_subject, ingest_key, "
            "state, caption, tags) VALUES (?, 'shared', 'file', 'a.pdf', ?, ?, 'application/pdf', 3, ?, ?, 1, "
            "'telegram', 1, ?, ?, 'owner', ?, 'stored', NULL, '[]')",
            (
                record_id,
                f"{record_id}-a.pdf",
                f"2026/11/{record_id}-a.pdf",
                sha,
                at,
                message_id,
                message_id,
                f"telegram:1:{message_id}",
            ),
        )
    assert db.migrate(conn) == 75
    assert [row[0] for row in conn.execute("SELECT id FROM evidence ORDER BY id")] == ["ev-a", "ev-c"]
    arrivals = conn.execute("SELECT ingest_key, evidence_id FROM arrival ORDER BY ingest_key").fetchall()
    assert [tuple(row) for row in arrivals] == [
        ("telegram:1:10", "ev-a"),
        ("telegram:1:11", "ev-a"),
        ("telegram:1:12", "ev-c"),
    ]
    assert [tuple(row) for row in conn.execute("SELECT old_id, into_id FROM merged_record")] == [("ev-b", "ev-a")]


def test_v13_has_the_extraction_tables(core_db):
    """Stage 3b: each record's extraction per text version, and the facts each one touched."""
    _, conn, _ = core_db
    assert db.migrate(conn) == 75
    columns = {row[1] for row in conn.execute("PRAGMA table_info(extraction)")}
    assert {"evidence_id", "text_hash", "state", "attempts", "host_message_id"} <= columns
    assert {row[1] for row in conn.execute("PRAGMA table_info(extraction_fact)")} == {
        "extraction_id",
        "fact_key",
        "created",
    }


def test_v14_has_the_reminder_tables(core_db):
    _, conn, _ = core_db
    assert db.migrate(conn) == 75
    names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"reminder", "reminder_firing", "pending_reminder"} <= names


def test_v15_marks_removals_and_drops_the_forget_button_table(core_db):
    """One removal per message (the owner, 2026-12-04): the call that took something off a list is marked; the old
    button for forgetting many is gone."""
    conn = core_db[1]
    columns = [row[1] for row in conn.execute("PRAGMA table_info(host_tool_call)")]
    assert "removed" in columns
    assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'pending_forget'").fetchone() is None


def test_v16_keeps_habits_and_takes_a_reminding_one(tmp_path):
    """Stage 4b: the habit table is built anew for the reminding kind; the habits kept before stay."""
    from klepa_core.search import latin_copy

    conn = db.connect(tmp_path / "core.db")
    conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
    conn.create_function("klepa_latin_copy", 3, latin_copy, deterministic=True)
    with db.transaction(conn):
        for schema in (getattr(db, f"SCHEMA_V{n}") for n in range(1, 16)):
            for statement in schema:
                conn.execute(statement)
        conn.execute("INSERT INTO schema_version(version) VALUES (15)")
    habit = (
        "INSERT INTO habit(person_id, kind, value, quote, source_chat_id, source_message_id, created_at) "
        "VALUES ('owner', ?, 'short', 'short', 1, 1, 1)"
    )
    conn.execute(habit, ("length",))
    assert db.migrate(conn) == 75
    conn.execute(habit, ("reminding",))
    assert [tuple(row) for row in conn.execute("SELECT id, kind FROM habit ORDER BY id")] == [
        (1, "length"),
        (2, "reminding"),
    ]
    columns = [row[1] for row in conn.execute("PRAGMA table_info(reminder_firing)")]
    assert {"repeats", "next_repeat_at"} <= set(columns)  # done moved to item_done in schema 31
    assert {"done_by", "done_at"} <= {row[1] for row in conn.execute("PRAGMA table_info(item_done)")}


def test_v17_binds_reminders_to_facts(core_db):
    """Stage 4b part 2: a reminder knows its deadline's fact (on its item since schema 31; the digest went in 47)."""
    _, conn, _ = core_db
    columns = {row[1] for row in conn.execute("PRAGMA table_info(item)")}
    assert {"fact_key", "fact_version"} <= columns


def test_v18_keeps_the_file_id_of_an_upload(core_db):
    """An original Core uploaded once goes by its file id after that (the owner, 2026-12-05)."""
    _, conn, _ = core_db
    assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] >= 18
    assert "sent_file_id" in {row[1] for row in conn.execute("PRAGMA table_info(evidence)")}


def test_v19_takes_archive_jobs_and_a_records_label(core_db):
    """Part c of #137: the job table is built anew for the archive kind; a record keeps the name a person gave it."""
    _, conn, _ = core_db
    assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] >= 19
    assert "label" in {row[1] for row in conn.execute("PRAGMA table_info(evidence)")}
    assert "'archive'" in conn.execute("SELECT sql FROM sqlite_master WHERE name = 'job'").fetchone()[0]


def test_schema_23_adds_the_test_space(tmp_path, make_config):
    """Stage 4c: the daily full path's own space. `space` is rebuilt for its kind; the records of the other spaces
    keep pointing at their space."""
    cfg = make_config()
    conn = db.connect(tmp_path / "core.db")
    db.migrate(conn)
    db.seed(conn, cfg)
    row = conn.execute("SELECT kind, owner_person_id, folder FROM space WHERE space_id = 'test'").fetchone()
    assert tuple(row) == ("test", None, "_test")
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    kinds = {row[0] for row in conn.execute("SELECT kind FROM space")}
    assert kinds == {"shared", "personal", "test"}


def at_schema_22(path):
    """A db migrated up to 22, as an install or a snapshot from before stage 4c's full path."""
    from unittest import mock

    import klepa_core.db as module

    conn = db.connect(path)
    names = [*schemas_from(module, 23), "SCHEMA_V31_DROP"]
    saved = [getattr(module, name) for name in names]
    for name in names:
        setattr(module, name, ())
    try:
        with (
            mock.patch("klepa_core.migrations.v31.migrate_reminders", return_value=None),
            mock.patch("klepa_core.db._v46_data", return_value=None),
        ):
            db.migrate(conn)
    finally:
        for name, statements in zip(names, saved, strict=True):
            setattr(module, name, statements)
    conn.execute("DELETE FROM schema_version WHERE version >= 23")
    return conn


def test_schema_23_keeps_a_populated_space_and_its_records(tmp_path):
    """I5: an old db (or snapshot) with spaces and records: the rebuild keeps them and their references."""
    conn = at_schema_22(tmp_path / "core.db")
    conn.execute("DELETE FROM schema_version WHERE version = 23")
    conn.execute("INSERT INTO member(person_id, telegram_id, name, role) VALUES ('owner', 1, 'O', 'owner')")
    conn.execute("INSERT INTO space(space_id, kind, owner_person_id, folder) VALUES ('shared', 'shared', NULL, 'S')")
    conn.execute(
        "INSERT INTO evidence(id, space_id, kind, original_name, disk_name, incoming_path, mime, size, sha256, "
        "received_at, channel, chat_id, message_id, update_id, authenticated_subject, ingest_key, state) "
        "VALUES ('ev1', 'shared', 'file', 'a', 'a', 'a', 'x', 1, 'x', 't', 'telegram', 1, 1, 1, 'owner', 'k', 'stored')"
    )
    conn.execute("INSERT INTO job(evidence_id, kind, state, created_at) VALUES ('ev1', 'pdf', 'queued', 1)")
    assert db.migrate(conn) == 75
    assert conn.execute("SELECT space_id FROM evidence").fetchone()[0] == "shared"
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert "'test'" in conn.execute("SELECT sql FROM sqlite_master WHERE name = 'space'").fetchone()[0]
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM space WHERE space_id = 'shared'")  # still referenced, still enforced


def test_schema_23_ignores_a_violation_elsewhere(tmp_path):
    """M2 (graded up): an unrelated old violation must not stop the rebuild, or Core would not start."""
    conn = at_schema_22(tmp_path / "core.db")
    conn.execute("DELETE FROM schema_version WHERE version = 23")
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute("INSERT INTO job(evidence_id, kind, state, created_at) VALUES ('gone', 'pdf', 'queued', 1)")
    conn.execute("PRAGMA foreign_keys=ON")
    assert db.migrate(conn) == 75


def test_schema_26_adds_the_workflow_tables(tmp_path):
    conn = db.connect(tmp_path / "core.db")
    assert db.migrate(conn) == 75
    for table in ("workflow", "workflow_version", "workflow_run", "workflow_offer"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    assert "label_by" in {row[1] for row in conn.execute("PRAGMA table_info(evidence)")}


def test_schema_32_adds_dropped(core_db):
    """Matters PR 2/4: an item's drop marks the reminders it took, so its undo brings back those only."""
    _, conn, _ = core_db
    assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 75
    assert "dropped" in {row[1] for row in conn.execute("PRAGMA table_info(reminder)")}


def test_v34_gives_a_ledger_row_its_miss(tmp_path):
    conn = db.connect(tmp_path / "core.db")
    db.migrate(conn)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(host_message)")}
    assert "missed_at" in columns


def test_v35_marks_a_ledger_row_spooled_and_replayed(tmp_path):
    conn = db.connect(tmp_path / "core.db")
    assert db.migrate(conn) == 75
    columns = {row[1] for row in conn.execute("PRAGMA table_info(host_message)")}
    assert {"spooled_at", "replayed_at"} <= columns


def test_schema_37_marks_when_a_runs_reply_left(core_db):
    """1b-7a (F3): a draft's PDF follows the answer the person reads, not the run's end."""
    _, conn, _ = core_db
    assert "reply_sent_at" in {row[1] for row in conn.execute("PRAGMA table_info(host_run)")}


def test_v38_marks_migrated_habits_and_facts_and_records_what_a_move_made(tmp_path):
    """Stage 6: habits and facts moved from the old Klepa carry where they came from; a move's applied items."""
    conn = db.connect(tmp_path / "core.db")
    assert db.migrate(conn) == 75
    for table in ("habit", "fact"):
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        assert "migrated_from" in columns
    assert {row[1] for row in conn.execute("PRAGMA table_info(move_applied)")} == {"kind", "ref", "made", "at"}


def test_v42_adds_repeat_columns(tmp_path):
    conn = db.connect(tmp_path / "core.db")
    assert db.migrate(conn) == 75
    assert "repeat" in {row[1] for row in conn.execute("PRAGMA table_info(fact)")}


def test_schema_53_a_second_bill_from_before_gives_the_next_month_its_place_back(tmp_path, monkeypatch, make_config):
    """#750: an older Klepa put January's second bill in February's place. It has no mark after the upgrade, its row
    and whoever paid it stay as they were, and the first daily work after judges it by its days."""
    conn = db.connect(tmp_path / "core.db")
    monkeypatch.setattr(db, "_v53", lambda conn: None)
    monkeypatch.setattr(db, "_v54", lambda conn: None)
    monkeypatch.setattr(db, "_v55", lambda conn: None)
    monkeypatch.setattr(db, "_v56", lambda conn: None)
    monkeypatch.setattr(db, "_v57", lambda conn: None)
    monkeypatch.setattr(db, "_v58", lambda conn: None)
    monkeypatch.setattr(db, "_v59", lambda conn: None)
    monkeypatch.setattr(db, "_v60", lambda conn: None)
    monkeypatch.setattr(db, "_v61", lambda conn: None)
    monkeypatch.setattr(db, "_v62", lambda conn: None)
    monkeypatch.setattr(db, "_v63", lambda conn: None)
    monkeypatch.setattr(db, "_v64", lambda conn: None)
    monkeypatch.setattr(db, "_v65", lambda conn: None)
    monkeypatch.setattr(db, "_v66", lambda conn: None)
    monkeypatch.setattr(db, "_v67", lambda conn: None)
    monkeypatch.setattr(db, "_v68", lambda conn: None)
    monkeypatch.setattr(db, "_v69", lambda conn: None)
    monkeypatch.setattr(db, "_v70", lambda conn: None)
    monkeypatch.setattr(db, "_v71", lambda conn: None)
    monkeypatch.setattr(db, "_v72", lambda conn: None)
    monkeypatch.setattr(db, "_v73", lambda conn: None)
    monkeypatch.setattr(db, "_v74", lambda conn: None)
    monkeypatch.setattr(db, "_v75", lambda conn: None)
    db.migrate(conn)
    monkeypatch.undo()
    assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 52
    db.seed(conn, make_config())
    zone, now = ZoneInfo("Europe/Berlin"), datetime(2027, 1, 13, 9, tzinfo=UTC).timestamp()
    item = item_before(conn, "pay water", date(2027, 1, 10), Rule("monthly", day=10), now - 9 * 86400)
    matters.update_item(conn, item, now, nudge=1)
    for cycle, due_on, made_by in (("2027-01-10", "2027-01-10", "rule"), ("2027-02-10", "2027-01-12", "filing")):
        conn.execute(
            "INSERT INTO due_period(item_id, cycle, due_on, state, made_by, created_at, updated_at) "
            "VALUES (?, ?, ?, 'open', ?, ?, ?)",
            (item, cycle, due_on, made_by, now, now),
        )
        matters.close(conn, item, cycle, "owner", now)
    assert db.migrate(conn) == 75
    shown = "SELECT cycle, due_on, state, extra FROM due_period ORDER BY cycle, id"
    before = [("2027-01-10", "2027-01-10", "done", None), ("2027-02-10", "2027-01-12", "done", None)]
    assert [tuple(row) for row in conn.execute(shown)] == before
    periods.ensure_rows(conn, date(2027, 1, 13), zone, now)
    assert [tuple(row) for row in conn.execute(shown)] == [
        ("2027-01-10", "2027-01-10", "done", 0),
        ("2027-01-12", "2027-01-12", "done", 1),
        ("2027-02-10", "2027-02-10", "open", 0),
    ]
    paid = conn.execute("SELECT occurrence, done_by FROM item_done ORDER BY occurrence").fetchall()
    assert [tuple(row) for row in paid] == [("2027-01-10", "owner"), ("2027-01-12", "owner")]


# ---- #392: voice retention -------------------------------------------------------------------------------------------
def _at_v42(tmp_path, monkeypatch, make_config):
    """A database left at V42 with its members: the V43 step held back, then let go for the test's own migrate."""
    conn = db.connect(tmp_path / "core.db")
    monkeypatch.setattr(db, "_v43", lambda conn: None)
    monkeypatch.setattr(db, "_v44", lambda conn: None)
    monkeypatch.setattr(db, "_v45", lambda conn: None)
    monkeypatch.setattr(db, "_v46", lambda conn: None)
    monkeypatch.setattr(db, "_v47", lambda conn: None)
    monkeypatch.setattr(db, "_v48", lambda conn: None)
    monkeypatch.setattr(db, "_v49", lambda conn: None)
    monkeypatch.setattr(db, "_v50", lambda conn: None)
    monkeypatch.setattr(db, "_v51", lambda conn: None)
    monkeypatch.setattr(db, "_v52", lambda conn: None)
    monkeypatch.setattr(db, "_v53", lambda conn: None)
    monkeypatch.setattr(db, "_v54", lambda conn: None)
    monkeypatch.setattr(db, "_v55", lambda conn: None)
    monkeypatch.setattr(db, "_v56", lambda conn: None)
    monkeypatch.setattr(db, "_v57", lambda conn: None)
    monkeypatch.setattr(db, "_v58", lambda conn: None)
    monkeypatch.setattr(db, "_v59", lambda conn: None)
    monkeypatch.setattr(db, "_v60", lambda conn: None)
    monkeypatch.setattr(db, "_v61", lambda conn: None)
    monkeypatch.setattr(db, "_v62", lambda conn: None)
    monkeypatch.setattr(db, "_v63", lambda conn: None)
    monkeypatch.setattr(db, "_v64", lambda conn: None)
    monkeypatch.setattr(db, "_v65", lambda conn: None)
    monkeypatch.setattr(db, "_v66", lambda conn: None)
    monkeypatch.setattr(db, "_v67", lambda conn: None)
    monkeypatch.setattr(db, "_v68", lambda conn: None)
    monkeypatch.setattr(db, "_v69", lambda conn: None)
    monkeypatch.setattr(db, "_v70", lambda conn: None)
    monkeypatch.setattr(db, "_v71", lambda conn: None)
    monkeypatch.setattr(db, "_v72", lambda conn: None)
    monkeypatch.setattr(db, "_v73", lambda conn: None)
    monkeypatch.setattr(db, "_v74", lambda conn: None)
    monkeypatch.setattr(db, "_v75", lambda conn: None)
    db.migrate(conn)
    monkeypatch.undo()
    db.seed(conn, make_config())
    assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 42
    return conn


def _record(conn, record_id, kind, name, channel):
    conn.execute(
        "INSERT INTO evidence(id, space_id, kind, original_name, disk_name, incoming_path, mime, size, sha256, "
        "received_at, message_date, channel, chat_id, message_id, update_id, authenticated_subject, ingest_key, state, "
        "copy_state) VALUES (?, 'shared', ?, ?, ?, ?, 'audio/mpeg', 1, 'x', '2020-01-01T00:00:00Z', 0, ?, 0, 0, 0, "
        "'owner', ?, 'stored', 'pending')",
        (record_id, kind, name, name, name, channel, f"key:{record_id}"),
    )


def test_migration_dates_vault_rows_from_the_upgrade(tmp_path, monkeypatch, make_config):
    """#392: a record imported before the upgrade counts its 30 days from the upgrade, never from its recording."""
    conn = _at_v42(tmp_path, monkeypatch, make_config)
    _record(conn, "v1", "voice", "old.ogg", "vault")
    _record(conn, "t1", "voice", "voice.ogg", "telegram")
    before = time.time()
    assert db.migrate(conn) == 75
    dated = dict(conn.execute("SELECT id, imported_at FROM evidence").fetchall())
    assert dated["t1"] is None
    assert before - 1 <= dated["v1"] <= time.time() + 1  # SQLite's clock, to the millisecond
    columns = {row[1] for row in conn.execute("PRAGMA table_info(evidence)")}
    assert {"imported_at", "removed_at", "voice_alerted_at"} <= columns


def test_migration_turns_imported_mp3_voice_into_audio(tmp_path, monkeypatch, make_config):
    """#392: only an imported .ogg, .oga or .opus is a voice note; other imported audio is a recording kept for good."""
    conn = _at_v42(tmp_path, monkeypatch, make_config)
    _record(conn, "v1", "voice", "song.mp3", "vault")
    _record(conn, "v2", "voice", "Note.OGG", "vault")
    _record(conn, "v3", "voice", "memo.m4a", "vault")
    _record(conn, "t1", "voice", "voice.mp3", "telegram")
    assert db.migrate(conn) == 75
    kinds = dict(conn.execute("SELECT id, kind FROM evidence").fetchall())
    assert kinds == {"v1": "audio", "v2": "voice", "v3": "audio", "t1": "voice"}


def test_no_core_table_has_a_place_for_a_session_key():
    """#494 (spec 7): the upgrade into members' agents re-keys nothing in core.db, because no table stores OpenClaw's
    session keys: they are built from a chat and an agent each time. A new column for one must come with its re-key."""
    conn = sqlite3.connect(":memory:")
    db.migrate(conn)
    tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    columns = {(table, row[1]) for table in tables for row in conn.execute(f"PRAGMA table_info({table})")}
    assert {(t, c) for t, c in columns if "session" in c.lower()} == {("reminder_words", "session_gone")}


def test_v45_keeps_the_night_questions_with_when_they_were_asked(tmp_path):
    """#576: the night questions Core asked live in the database, so a restart forgets none."""
    conn = db.connect(tmp_path / "core.db")
    assert db.migrate(conn) == 75
    columns = [row[1] for row in conn.execute("PRAGMA table_info(night_question)")]
    assert columns == ["person_id", "chat_id", "moment", "message_id", "asked_at"]


def test_v46_adds_kind_nudge_periods_filing_and_summary_period(tmp_path):
    conn = db.connect(tmp_path / "core.db")
    assert db.migrate(conn) == 75
    columns = {row[1] for row in conn.execute("PRAGMA table_info(item)")}
    assert {"kind", "nudge"} <= columns
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"due_period", "filing"} <= tables
    summary = {row[1] for row in conn.execute("PRAGMA table_info(week_summary)")}
    assert "period" in summary


def test_v47_drops_the_deadline_tables(tmp_path):
    """Bills PR 2a: the digest, its offers and what it considered are gone."""
    conn = db.connect(tmp_path / "core.db")
    assert db.migrate(conn) == 75
    names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert not {"deadline_digest", "deadline_offer", "deadline_considered"} & names
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("left", [3, 0])
def test_v57_keeps_the_effects_and_never_gives_an_id_again(tmp_path, monkeypatch, make_config, left):
    """#874: a notice names effects by id, and a merge may have deleted the last ones."""
    conn = db.connect(tmp_path / "core.db")
    with monkeypatch.context() as older:
        older.setattr(db, "_v57", lambda conn: None)
        older.setattr(db, "_v58", lambda conn: None)
        older.setattr(db, "_v59", lambda conn: None)
        older.setattr(db, "_v60", lambda conn: None)
        older.setattr(db, "_v61", lambda conn: None)
        older.setattr(db, "_v62", lambda conn: None)
        older.setattr(db, "_v63", lambda conn: None)
        older.setattr(db, "_v64", lambda conn: None)
        older.setattr(db, "_v65", lambda conn: None)
        older.setattr(db, "_v66", lambda conn: None)
        older.setattr(db, "_v67", lambda conn: None)
        older.setattr(db, "_v68", lambda conn: None)
        older.setattr(db, "_v69", lambda conn: None)
        older.setattr(db, "_v70", lambda conn: None)
        older.setattr(db, "_v71", lambda conn: None)
        older.setattr(db, "_v72", lambda conn: None)
        older.setattr(db, "_v73", lambda conn: None)
        older.setattr(db, "_v74", lambda conn: None)
        older.setattr(db, "_v75", lambda conn: None)
        db.migrate(conn)
    db.seed(conn, make_config())
    item_before(conn, "t", date(2027, 1, 10), Rule("once"), 1.0)
    conn.execute("PRAGMA foreign_keys = OFF")
    for n in range(1, 6):
        conn.execute(
            "INSERT INTO filing(extraction_id, evidence_id, fresh, state, queued_at) VALUES (?, 'e', 1, 'done', 1)",
            (n,),
        )
        conn.execute(
            "INSERT INTO filing_effect(filing_id, kind, item_id, line, created_at) VALUES (?, 'added', 1, 'a line', 2)",
            (n,),
        )
    conn.execute("DELETE FROM filing_effect WHERE id > ?", (left,))
    assert db.migrate(conn) == 75
    kept = [tuple(row) for row in conn.execute("SELECT id, filing_id, kind, item_id, line, change FROM filing_effect")]
    assert kept == [(n, n, "added", 1, "a line", None) for n in range(1, left + 1)]
    insert = "INSERT INTO filing_effect(filing_id, kind, item_id, change, created_at) VALUES (1, ?, 1, ?, 2)"
    assert conn.execute(insert, ("changed", "{}")).lastrowid == 6
    for kind, change in (("changed", None), ("added", "{}"), ("other", None)):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert, (kind, change))
    indexes = {row[1] for row in conn.execute("PRAGMA index_list(filing_effect)")}
    assert {"filing_effect_filing", "filing_effect_item"} <= indexes


def test_v57_starts_with_a_row_that_points_at_nothing(tmp_path, monkeypatch, make_config):
    """Nothing can be told of it, and Klepa must start."""
    conn = db.connect(tmp_path / "core.db")
    with monkeypatch.context() as older:
        older.setattr(db, "_v57", lambda conn: None)
        older.setattr(db, "_v58", lambda conn: None)
        older.setattr(db, "_v59", lambda conn: None)
        older.setattr(db, "_v60", lambda conn: None)
        older.setattr(db, "_v61", lambda conn: None)
        older.setattr(db, "_v62", lambda conn: None)
        older.setattr(db, "_v63", lambda conn: None)
        older.setattr(db, "_v64", lambda conn: None)
        older.setattr(db, "_v65", lambda conn: None)
        older.setattr(db, "_v66", lambda conn: None)
        older.setattr(db, "_v67", lambda conn: None)
        older.setattr(db, "_v68", lambda conn: None)
        older.setattr(db, "_v69", lambda conn: None)
        older.setattr(db, "_v70", lambda conn: None)
        older.setattr(db, "_v71", lambda conn: None)
        older.setattr(db, "_v72", lambda conn: None)
        older.setattr(db, "_v73", lambda conn: None)
        older.setattr(db, "_v74", lambda conn: None)
        older.setattr(db, "_v75", lambda conn: None)
        db.migrate(conn)
    db.seed(conn, make_config())
    item = item_before(conn, "t", date(2027, 1, 10), Rule("once"), 1.0)
    there = conn.execute(
        "INSERT INTO due_period(item_id, cycle, due_on, state, made_by, created_at, updated_at) "
        "VALUES (?, '2027-01', '2027-01-10', 'open', 'filing', 1, 1)",
        (item,),
    ).lastrowid
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute(
        "INSERT INTO filing(extraction_id, evidence_id, fresh, state, queued_at) VALUES (1, 'e', 1, 'done', 1)"
    )
    for filing, thing, period in ((1, item, there), (1, item, 99), (2, item, None), (1, 99, None)):
        conn.execute(
            "INSERT INTO filing_effect(filing_id, kind, item_id, row_id, created_at) VALUES (?, 'added', ?, ?, 2)",
            (filing, thing, period),
        )
    conn.execute("PRAGMA foreign_keys = ON")
    assert db.migrate(conn) == 75
    assert [tuple(row) for row in conn.execute("SELECT id, row_id FROM filing_effect")] == [(1, there), (2, None)]
    assert conn.execute("PRAGMA foreign_key_check(filing_effect)").fetchall() == []


def test_v48_adds_filing_effects_notices_questions(tmp_path):
    """Bills PR 2a: what a filing did, the notices that tell it, and the payment questions it asks."""
    conn = db.connect(tmp_path / "core.db")
    assert db.migrate(conn) == 75

    def columns(table):
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}

    assert {"filing_id", "kind", "item_id", "row_id", "line", "created_at"} <= columns("filing_effect")
    assert "said" in columns("filing")
    assert {"person_id", "mode", "effects", "outbound_key", "state", "created_at", "sent_at"} <= columns(
        "filing_notice"
    )
    assert {"filing_id", "item_id", "row_id", "person_id", "question", "outbound_key", "state", "created_at",
            "asked_at", "answered_at"} <= columns("payment_question")  # fmt: skip
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_schema_50_adds_in_summary(tmp_path):
    """Bills PR 3 (#598): an item kept out of the week and month summaries."""
    conn = db.connect(tmp_path / "core.db")
    assert db.migrate(conn) == 75
    columns = {row[1]: row for row in conn.execute("PRAGMA table_info(item)")}
    assert columns["in_summary"][4] == "1"


def test_schema_49_holds_the_nudges(tmp_path):
    """Bills PR 2b: a person's nudge of a morning, and the rows each of its lines stands for."""
    conn = db.connect(tmp_path / "core.db")
    assert db.migrate(conn) == 75
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"bill_nudge", "bill_nudge_line"} <= tables


def test_a_migrations_data_steps_import_nothing_of_klepas_own():
    """#262: an edit elsewhere would silently change what an install that upgrades late gets."""
    import ast
    from pathlib import Path

    folder = Path(db.__file__).parent / "migrations"
    modules = sorted(folder.glob("v*.py"))
    assert [path.name for path in modules] == ["v31.py", "v46.py"]
    for path in modules:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = [alias.name for alias in node.names] if isinstance(node, ast.Import) else []
            if isinstance(node, ast.ImportFrom):
                assert node.level == 0, path.name
                names = [str(node.module)]
            assert not [name for name in names if name.split(".")[0] == "klepa_core"], path.name


def test_v58_leaves_every_mark_of_a_day(tmp_path, monkeypatch, make_config):
    """#964: a table for a part of a day, empty; a day marked before stays done for all its hours."""
    conn = db.connect(tmp_path / "core.db")
    with monkeypatch.context() as older:
        older.setattr(db, "_v58", lambda conn: None)
        older.setattr(db, "_v59", lambda conn: None)
        older.setattr(db, "_v60", lambda conn: None)
        older.setattr(db, "_v61", lambda conn: None)
        older.setattr(db, "_v62", lambda conn: None)
        older.setattr(db, "_v63", lambda conn: None)
        older.setattr(db, "_v64", lambda conn: None)
        older.setattr(db, "_v65", lambda conn: None)
        older.setattr(db, "_v66", lambda conn: None)
        older.setattr(db, "_v67", lambda conn: None)
        older.setattr(db, "_v68", lambda conn: None)
        older.setattr(db, "_v69", lambda conn: None)
        older.setattr(db, "_v70", lambda conn: None)
        older.setattr(db, "_v71", lambda conn: None)
        older.setattr(db, "_v72", lambda conn: None)
        older.setattr(db, "_v73", lambda conn: None)
        older.setattr(db, "_v74", lambda conn: None)
        older.setattr(db, "_v75", lambda conn: None)
        assert db.migrate(conn) == 75
    db.seed(conn, make_config())
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("SELECT * FROM hour_done")
    item = item_before(conn, "pill", date(2027, 1, 15), Rule("daily"), 1.0)
    matters.close(conn, item, "2027-01-15", "owner", 2.0)
    before = [tuple(row) for row in conn.execute("SELECT * FROM item_done")]

    assert db.migrate(conn) == 75

    assert [tuple(row) for row in conn.execute("SELECT * FROM item_done")] == before
    assert conn.execute("SELECT COUNT(*) FROM hour_done").fetchone()[0] == 0
    assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 75


def test_v59_joins_nothing_from_before(tmp_path, monkeypatch, make_config):
    """#981: an old imported note told of two things, and the catch-up filed it into both, seconds apart. Neither is an
    empty double of the other, and nothing in the rows tells them from two that are one."""
    conn = db.connect(tmp_path / "core.db")
    with monkeypatch.context() as older:
        older.setattr(db, "_v59", lambda conn: None)
        older.setattr(db, "_v60", lambda conn: None)
        older.setattr(db, "_v61", lambda conn: None)
        older.setattr(db, "_v62", lambda conn: None)
        older.setattr(db, "_v63", lambda conn: None)
        older.setattr(db, "_v64", lambda conn: None)
        older.setattr(db, "_v65", lambda conn: None)
        older.setattr(db, "_v66", lambda conn: None)
        older.setattr(db, "_v67", lambda conn: None)
        older.setattr(db, "_v68", lambda conn: None)
        older.setattr(db, "_v69", lambda conn: None)
        older.setattr(db, "_v70", lambda conn: None)
        older.setattr(db, "_v71", lambda conn: None)
        older.setattr(db, "_v72", lambda conn: None)
        older.setattr(db, "_v73", lambda conn: None)
        older.setattr(db, "_v74", lambda conn: None)
        older.setattr(db, "_v75", lambda conn: None)
        db.migrate(conn)
    db.seed(conn, make_config())
    conn.execute(
        "INSERT INTO evidence(id, space_id, kind, original_name, disk_name, incoming_path, mime, size, sha256, "
        "received_at, channel, chat_id, message_id, update_id, authenticated_subject, ingest_key, state) VALUES "
        "('r1', 'shared', 'file', 'a', 'a', 'a', 'x', 1, 'x', 't', 'vault', 1, 1, 1, 'owner', 'k', 'stored')"
    )
    for ident, title in enumerate(("Boiler", "Garden fence"), 1):
        conn.execute(
            "INSERT INTO matter(id, space_id, title, state, created_by, created_at, updated_at) "
            "VALUES (?, 'shared', ?, 'open', 'owner', ?, ?)",
            (ident, title, 100.0 + ident, 100.0 + ident),
        )
        conn.execute("INSERT INTO matter_record VALUES (?, 'r1', 'owner', ?)", (ident, 100.0 + ident))
    assert db.migrate(conn) == 75
    rows = [
        tuple(row) for row in conn.execute("SELECT title, state, filed_in, touched, joined_to FROM matter ORDER BY id")
    ]
    assert rows == [("Boiler", "open", None, 0, None), ("Garden fence", "open", None, 0, None)]


def test_v60_brings_the_tables_of_links_and_one_look_a_message_and_link(tmp_path, make_config):
    conn = db.connect(tmp_path / "core.db")
    with pytest.MonkeyPatch.context() as older:
        older.setattr(db, "_v60", lambda conn: None)
        older.setattr(db, "_v61", lambda conn: None)
        older.setattr(db, "_v62", lambda conn: None)
        older.setattr(db, "_v63", lambda conn: None)
        older.setattr(db, "_v64", lambda conn: None)
        older.setattr(db, "_v65", lambda conn: None)
        older.setattr(db, "_v66", lambda conn: None)
        older.setattr(db, "_v67", lambda conn: None)
        older.setattr(db, "_v68", lambda conn: None)
        older.setattr(db, "_v69", lambda conn: None)
        older.setattr(db, "_v70", lambda conn: None)
        older.setattr(db, "_v71", lambda conn: None)
        older.setattr(db, "_v72", lambda conn: None)
        older.setattr(db, "_v73", lambda conn: None)
        older.setattr(db, "_v74", lambda conn: None)
        older.setattr(db, "_v75", lambda conn: None)
        db.migrate(conn)
    db.seed(conn, make_config())
    conn.execute(
        "INSERT INTO host_message(id, kind, chat_id, message_id, sender_id, date, created_at) "
        "VALUES (1, 'text', 1, 1, 1, 1, 1)"
    )
    assert db.migrate(conn) == 75
    assert conn.execute("SELECT COUNT(*) FROM module_builtin_person").fetchone()[0] == 0
    look = "INSERT INTO link_look(person_id, chat_id, host_message_id, link, created_at) VALUES ('owner', 1, 1, ?, 1)"
    conn.execute(look, (1,))
    conn.execute(look, (3,))
    for link in (1, 0, 4):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(look, (link,))


def test_v62_counts_a_fact_from_before_as_asked_for(tmp_path, make_config):
    conn = db.connect(tmp_path / "core.db")
    with pytest.MonkeyPatch.context() as older:
        older.setattr(db, "_v62", lambda conn: None)
        older.setattr(db, "_v63", lambda conn: None)
        older.setattr(db, "_v64", lambda conn: None)
        older.setattr(db, "_v65", lambda conn: None)
        older.setattr(db, "_v66", lambda conn: None)
        older.setattr(db, "_v67", lambda conn: None)
        older.setattr(db, "_v68", lambda conn: None)
        older.setattr(db, "_v69", lambda conn: None)
        older.setattr(db, "_v70", lambda conn: None)
        older.setattr(db, "_v71", lambda conn: None)
        older.setattr(db, "_v72", lambda conn: None)
        older.setattr(db, "_v73", lambda conn: None)
        older.setattr(db, "_v74", lambda conn: None)
        older.setattr(db, "_v75", lambda conn: None)
        db.migrate(conn)
    db.seed(conn, make_config())
    conn.execute(
        "INSERT INTO fact(key, version, space_id, statement, source_kind, quote, status, derived_under_external, "
        "created_by, created_at) VALUES ('k', 1, 'personal:owner', 'x', 'message', 'x', 'confirmed', 0, 'owner', 1)"
    )
    assert db.migrate(conn) == 75
    assert conn.execute("SELECT by_core FROM fact").fetchone()[0] == 0


def test_v63_brings_the_days_that_become_notes(tmp_path):
    conn = db.connect(tmp_path / "core.db")
    db.migrate(conn)
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(day_note)")}
    assert columns >= {"person_id", "day", "phase", "state", "given", "named", "gone", "dropped", "lines"}


def test_v70_keeps_every_habit_and_takes_a_wish_for_the_summary(tmp_path, monkeypatch):
    """#1209: a wish for the week's summary is a habit of a kind of its own; those there stay as they are."""
    conn = db.connect(tmp_path / "core.db")
    v70 = db._v70
    monkeypatch.setattr(db, "_v69", lambda conn: None)
    monkeypatch.setattr(db, "_v70", lambda conn: None)
    monkeypatch.setattr(db, "_v71", lambda conn: None)
    monkeypatch.setattr(db, "_v72", lambda conn: None)
    monkeypatch.setattr(db, "_v73", lambda conn: None)
    monkeypatch.setattr(db, "_v74", lambda conn: None)
    monkeypatch.setattr(db, "_v75", lambda conn: None)
    db.migrate(conn)
    conn.execute(
        "INSERT INTO habit(id, person_id, kind, value, quote, source_chat_id, source_message_id, status, "
        "superseded_by, created_at, migrated_from) VALUES (7, 'owner', 'tone', 'warm', 'be warm', 0, 0, 'hidden', 9, "
        "5.0, 'USER.md')"
    )
    before = tuple(conn.execute("SELECT * FROM habit").fetchone())
    v70(conn)
    assert tuple(conn.execute("SELECT * FROM habit").fetchone()) == before
    assert conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'habit_person'").fetchone()
    wish = "INSERT INTO habit(person_id, kind, value, quote, source_chat_id, source_message_id, created_at) VALUES "
    made = conn.execute(wish + "('owner', 'summary', 'no training', 'no training', 1, 1, 1)").lastrowid
    assert made == 8
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(wish + "('owner', 'mood', 'x', 'x', 1, 1, 1)")


def test_v70_puts_the_one_time_errands_back_that_nobody_kept_out(tmp_path, monkeypatch):
    """#1209: the tool did not say when `in_summary` is for, and lone reminders were made with it off, unasked."""
    conn = db.connect(tmp_path / "core.db")
    v70 = db._v70
    monkeypatch.setattr(db, "_v69", lambda conn: None)
    monkeypatch.setattr(db, "_v70", lambda conn: None)
    monkeypatch.setattr(db, "_v71", lambda conn: None)
    monkeypatch.setattr(db, "_v72", lambda conn: None)
    monkeypatch.setattr(db, "_v73", lambda conn: None)
    monkeypatch.setattr(db, "_v74", lambda conn: None)
    monkeypatch.setattr(db, "_v75", lambda conn: None)
    db.migrate(conn)
    conn.execute("INSERT INTO member(person_id, telegram_id, name, role) VALUES ('owner', 1, 'O', 'owner')")
    conn.execute("INSERT INTO space(space_id, kind, folder) VALUES ('shared', 'shared', 'shared')")

    once = Rule("once")

    def made(text, *, kind="task", rule=once, todo=True, day=date(2027, 1, 13), source="person"):
        return matters.new_item(conn, space_id="shared", created_by="owner", text=text, on_date=day, rule=rule,
                                todo=todo, kind=kind, source=source, now=1)  # fmt: skip

    back = [made("syrup"), made("stamps", rule=None)]
    made("the trip, once more", todo=False)  # a message of Core's about a thing
    made("gym", kind="event")
    made("stretch", rule=Rule("daily"))
    made("some day", day=None)
    made("from a paper", source="document")
    over = made("over")
    conn.execute("UPDATE item SET in_summary = 0")
    conn.execute("UPDATE item SET state = 'done' WHERE id = ?", (over,))
    v70(conn)
    assert [row[0] for row in conn.execute("SELECT id FROM item WHERE in_summary = 1 ORDER BY id")] == back


def test_v71_leaves_what_is_kept_out_of_everybodys_summaries(tmp_path, monkeypatch):
    """#1241: a word about one member is a row of its own, and there is none before somebody says one."""
    conn = db.connect(tmp_path / "core.db")
    v71 = db._v71
    monkeypatch.setattr(db, "_v71", lambda conn: None)
    db.migrate(conn)
    conn.execute("INSERT INTO member(person_id, telegram_id, name, role) VALUES ('owner', 1, 'O', 'owner')")
    conn.execute("INSERT INTO space(space_id, kind, folder) VALUES ('shared', 'shared', 'shared')")
    for text in ("rent", "gym"):
        matters.new_item(conn, space_id="shared", created_by="owner", text=text, on_date=date(2027, 1, 13), rule=None,
                         todo=False, now=1)  # fmt: skip
    conn.execute("UPDATE item SET in_summary = 0 WHERE text = 'gym'")
    v71(conn)
    assert [whose_summaries.told_to(conn, item, "owner") for item in (1, 2)] == [True, False]
    assert conn.execute("SELECT COUNT(*) FROM item_summary").fetchone()[0] == 0
