"""Stage 3c: the old Klepa's originals and notes in Core: one re-runnable command, never writing to the vault."""

import json

import pytest

from helpers import OWNER
from klepa_core import db, importer
from klepa_core.app import AlreadyRunning, acquire_lock, init_layout
from klepa_core.search import find
from test_vault import note, original


@pytest.fixture
def setup(make_config, tmp_path):
    cfg = make_config()
    init_layout(cfg)
    root = tmp_path / "Family Brain"
    return cfg, root


def rows(cfg, sql, *params):
    conn = db.connect(cfg.core_db_path)
    try:
        return [dict(row) for row in conn.execute(sql, params)]
    finally:
        conn.close()


def test_an_original_becomes_a_stored_record_with_its_arrival(setup):
    cfg, root = setup
    original(root, "raw/pasha/2026/11/Invoice.pdf", data=b"%PDF invoice", telegram_user_id=str(OWNER))
    original(root, "raw/dasha/2026/11/Card.pdf", data=b"%PDF card", telegram_user_id="999", submitted_by="Dasha")
    report = importer.run(cfg, root)
    assert (report.originals_new, report.problems) == (2, [])
    records = {row["original_name"]: row for row in rows(cfg, "SELECT * FROM evidence")}
    invoice, card = records["Invoice.pdf"], records["Card.pdf"]
    assert (invoice["channel"], invoice["state"], invoice["copy_state"], invoice["space_id"]) == (
        "vault",
        "stored",
        "pending",
        "shared",
    )
    assert json.loads(invoice["tags"]) == ["migrated"]
    assert invoice["authenticated_subject"] == "owner"
    assert card["authenticated_subject"] == "owner"  # Dasha is no member here: the owner, and her name claimed
    assert card["claimed_subject"] == cfg.locale.text("migrated_by").format(name="Dasha")
    assert (cfg.incoming_dir / invoice["incoming_path"]).read_bytes() == b"%PDF invoice"
    [arrival] = rows(cfg, "SELECT * FROM arrival WHERE evidence_id = ?", invoice["id"])
    assert (arrival["ingest_key"], arrival["chat_id"], arrival["message_id"]) == (
        "vault:raw/pasha/2026/11/Invoice.pdf",
        0,
        42,
    )


def test_a_note_is_a_read_text_record_that_is_never_copied(setup):
    cfg, root = setup
    note(root, "wiki/documents/Permit.md")
    report = importer.run(cfg, root)
    assert report.notes_new == 1
    [record] = rows(cfg, "SELECT * FROM evidence")
    assert (record["kind"], record["channel"], record["state"], record["copy_state"]) == (
        "text",
        "core",
        "processed",
        "none",
    )
    assert json.loads(record["tags"]) == ["migrated"]
    assert rows(cfg, "SELECT kind, state, pages FROM job") == [{"kind": "text", "state": "done", "pages": 1}]
    [page] = rows(cfg, "SELECT page, text FROM evidence_text")
    assert "Valid until 07.11.2027." in page["text"]
    conn = db.connect(cfg.core_db_path)
    try:
        assert [hit.evidence_id for hit in find(conn, ("shared",), ("processed",), ["valid"], 10)] == [record["id"]]
    finally:
        conn.close()


def test_a_second_run_adds_only_what_changed(setup):
    cfg, root = setup
    original(root, "raw/pasha/2026/11/Invoice.pdf")
    permit = note(root, "wiki/documents/Permit.md")
    note(root, "memory/2026-11-10.md", text="# Session\nPaid the bill.\n")
    importer.run(cfg, root)
    permit.write_text("# Permit\nValid until 07.11.2028.\n", encoding="utf-8")
    report = importer.run(cfg, root)
    assert (report.originals_new, report.originals_same, report.notes_new, report.notes_changed, report.notes_same) == (
        0,
        1,
        0,
        1,
        1,
    )
    assert len(rows(cfg, "SELECT id FROM evidence")) == 3
    texts = rows(cfg, "SELECT text FROM evidence_text t JOIN evidence e ON e.id = t.evidence_id WHERE e.kind='text'")
    assert any("07.11.2028" in row["text"] for row in texts)
    assert not any("07.11.2027" in row["text"] for row in texts)


def test_the_same_original_twice_is_one_record_with_two_arrivals(setup):
    cfg, root = setup
    original(root, "raw/pasha/2026/11/Invoice.pdf", data=b"%PDF same")
    original(root, "raw/pasha/2026/11/Invoice (1).pdf", data=b"%PDF same", telegram_message_id="43")
    report = importer.run(cfg, root)
    assert (report.originals_new, report.originals_known) == (1, 1)
    assert len(rows(cfg, "SELECT id FROM evidence")) == 1
    assert len(rows(cfg, "SELECT ingest_key FROM arrival")) == 2


def test_a_dry_run_writes_nothing(setup):
    cfg, root = setup
    original(root, "raw/pasha/2026/11/Invoice.pdf")
    note(root, "wiki/documents/Permit.md")
    report = importer.run(cfg, root, dry_run=True)
    assert (report.originals_new, report.notes_new) == (1, 1)
    assert rows(cfg, "SELECT id FROM evidence") == []
    assert not [path for path in cfg.incoming_dir.rglob("*") if path.is_file()]


def test_the_import_refuses_while_core_runs(setup):
    cfg, root = setup
    lock = acquire_lock(cfg.data_dir / "core.lock")
    try:
        with pytest.raises(AlreadyRunning):
            importer.run(cfg, root)
    finally:
        import os

        os.close(lock)


def test_the_vault_is_never_written(setup):
    cfg, root = setup
    original(root, "raw/pasha/2026/11/Invoice.pdf")
    note(root, "wiki/documents/Permit.md")
    before = {path: path.stat().st_mtime_ns for path in root.rglob("*")}
    importer.run(cfg, root)
    assert {path: path.stat().st_mtime_ns for path in root.rglob("*")} == before


def test_the_command_prints_counts_and_problems_but_never_a_notes_text(setup, capsys, make_config, tmp_path):
    from klepa_core.__main__ import main

    _, root = setup
    note(root, "wiki/documents/Permit.md")
    (root / "raw/pasha/2026/11").mkdir(parents=True)
    (root / "raw/pasha/2026/11/lonely.pdf").write_bytes(b"%PDF")
    config = tmp_path / "config.toml"
    assert config.exists()
    assert main(["import-vault", "--config", str(config), "--vault", str(root), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "notes 1 new" in out
    assert "raw/pasha/2026/11/lonely.pdf: no sidecar" in out
    assert "Valid until" not in out


def test_a_dry_run_needs_an_initialized_install_and_changes_nothing(make_config, tmp_path):
    """The final review's M1: a dry run on a fresh data folder neither makes core.db nor a key."""
    cfg = make_config()
    root = tmp_path / "Family Brain"
    note(root, "wiki/documents/Permit.md")
    with pytest.raises(importer.NotInitialized):
        importer.run(cfg, root, dry_run=True)
    assert not cfg.core_db_path.exists()
    assert not cfg.signing_key_path.exists()


def test_a_changed_note_forgets_the_id_of_its_old_upload(setup):
    """The final review of the send-by-id change: an id Telegram gave the old text would send the old text."""
    import sqlite3

    cfg, root = setup
    permit = note(root, "wiki/documents/Permit.md")
    importer.run(cfg, root)
    conn = sqlite3.connect(cfg.data_dir / "core.db")
    conn.execute("UPDATE evidence SET sent_file_id = 'old-upload' WHERE kind = 'text'")
    conn.commit()
    conn.close()
    permit.write_text("# Permit\nValid until 07.11.2028.\n", encoding="utf-8")
    importer.run(cfg, root)
    assert [row["sent_file_id"] for row in rows(cfg, "SELECT sent_file_id FROM evidence WHERE kind = 'text'")] == [None]


def test_one_picture_kept_twice_as_photos_is_one_record(setup):
    """The owner, 2026-12-07: a photo sent again was compressed anew; the move keeps one record of it, too."""
    pytest.importorskip("PIL")
    from test_photo_twins import bill, jpeg, recompressed

    cfg, root = setup
    first = jpeg(bill(), 87)
    original(root, "raw/pasha/2026/12/photo.jpg", data=first)
    original(root, "raw/pasha/2026/12/photo (1).jpg", data=recompressed(first), telegram_message_id="43")
    original(root, "raw/pasha/2026/12/other.jpg", data=jpeg(bill("9 120,00"), 87), telegram_message_id="44")
    report = importer.run(cfg, root)
    assert (report.originals_new, report.originals_known) == (2, 1)
    assert len(rows(cfg, "SELECT ingest_key FROM arrival")) == 3


def test_photos_sent_within_a_minute_are_grouped_for_their_pdf(setup):
    """#412: the old Klepa kept a document photographed page by page as separate photos; the import groups them."""
    cfg, root = setup
    photo = {"mime_type": "image/jpeg", "telegram_user_id": str(OWNER)}
    original(root, "raw/pasha/2026/12/report 1.jpg", data=b"jpeg one", received_at="2026-12-01T10:00:00+01:00",
             telegram_message_id="50", **photo)  # fmt: skip
    original(root, "raw/pasha/2026/12/report 2.jpg", data=b"jpeg two", received_at="2026-12-01T10:00:20+01:00",
             telegram_message_id="51", **photo)  # fmt: skip
    original(root, "raw/pasha/2026/12/Invoice.pdf", data=b"%PDF invoice", received_at="2026-12-01T10:00:30+01:00")
    assert importer.run(cfg, root, dry_run=True).groups == 0
    report = importer.run(cfg, root)
    assert report.groups == 1
    pages = rows(cfg, "SELECT e.original_name FROM import_group_page p JOIN evidence e ON e.id = p.evidence_id "
                 "ORDER BY p.position")  # fmt: skip
    assert [row["original_name"] for row in pages] == ["report 1.jpg", "report 2.jpg"]
    assert importer.run(cfg, root).groups == 0  # run again: nothing twice


def test_the_importer_sets_imported_at(setup):
    """#392: a voice note's 30 days count from its import, not from when it was recorded."""
    import time

    cfg, root = setup
    original(root, "raw/pasha/2026/11/voice.ogg", data=b"OggS", mime_type="audio/ogg")
    before = time.time()
    importer.run(cfg, root)
    [record] = rows(cfg, "SELECT kind, imported_at FROM evidence WHERE channel = 'vault'")
    assert record["kind"] == "voice"
    assert before <= record["imported_at"] <= time.time()
