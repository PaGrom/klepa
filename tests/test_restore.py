"""Stage 4c part 4B: restore from a snapshot (restore.py, spec 9.1, acceptance 22)."""

import contextlib
import json
import os
from datetime import datetime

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


# ---- Task 2: prepare ------------------------------------------------------------------------------------------------
import hashlib  # noqa: E402
import shutil  # noqa: E402
import sqlite3  # noqa: E402
import time  # noqa: E402
from dataclasses import dataclass  # noqa: E402
from datetime import UTC, date  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

from helpers import MEMBER, OWNER, item_for  # noqa: E402
from klepa_core import cards, db, keeping  # noqa: E402
from klepa_core.events import EventLog  # noqa: E402
from klepa_core.journal import InboundJournal  # noqa: E402
from klepa_core.keys import ensure_private_dir  # noqa: E402
from klepa_core.knowledge import Knowledge, RecordSource  # noqa: E402
from klepa_core.recurrence import Rule  # noqa: E402
from klepa_core.restore import prepare  # noqa: E402
from klepa_core.snapshot import Snapshotter, verify_snapshot  # noqa: E402

T0 = 1_800_000_000.0  # the snapshot's moment


@dataclass
class Scene:
    cfg: object
    conn: sqlite3.Connection
    knowledge: Knowledge
    snapshots: Snapshotter
    clock: list


@pytest.fixture
def scene(make_config):
    cfg = make_config()
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    db.seed(conn, cfg)
    knowledge = Knowledge(conn, EventLog(conn))
    knowledge.journal = PrivacyJournal(conn, KEY)
    clock = [T0]
    return Scene(cfg, conn, knowledge, Snapshotter(cfg, KEY, clock=lambda: clock[0]), clock)


def fact(scene, record_id, value):
    text = f"Valid until {value}."
    return scene.knowledge.remember(
        person="owner",
        space="shared",
        statement="valid until " + value,
        source=RecordSource(record_id, 1, text),
        quote=text,
        entity=f"document {record_id}",
        entity_type="document",
        field_kind="date",
        field_value=value,
        external=True,
    ).key


def status(conn, key):
    return conn.execute("SELECT status FROM fact WHERE key = ? AND superseded_by IS NULL", (key,)).fetchone()[0]


def snapshot(scene):
    info = scene.snapshots.take()
    return scene.snapshots.root / info.name


def restore(scene, folder, *, typed=None, rollback=False, now=None):
    """Mirror the journal, stop 'Core', restore; the restored db's connection."""
    PrivacyJournal(scene.conn, KEY).copy_pending(scene.cfg.documents_dir)
    scene.conn.close()
    manifest = verify_snapshot(folder, KEY)
    chain = check_chain(KEY, scene.cfg.documents_dir, manifest["privacy_journal_head"])
    typed = typed or Typed(manifest["generation"], chain.verified_to["seq"], chain.verified_to["hash"][:8])
    report = prepare(scene.cfg, KEY, folder, typed, chain, rollback=rollback, now=now or T0 + 3600)
    return db.connect(scene.cfg.core_db_path), report


def test_the_old_db_is_kept_and_the_snapshot_loaded(scene):
    folder = snapshot(scene)
    EventLog(scene.conn).log("after_snapshot")
    conn, report = restore(scene, folder)
    assert conn.execute("SELECT COUNT(*) FROM event_log WHERE kind = 'after_snapshot'").fetchone()[0] == 0
    [kept] = list(scene.cfg.core_db_path.parent.glob("before-restore-*/core.db"))
    old = sqlite3.connect(kept)
    assert old.execute("SELECT COUNT(*) FROM event_log WHERE kind = 'after_snapshot'").fetchone()[0] == 1
    old.close()
    row = conn.execute("SELECT epoch, generation, state FROM restore").fetchone()
    assert tuple(row) == (1, 1, "hold")
    assert report.epoch == 1


def test_a_bill_taken_over_after_the_snapshot_is_the_owners_again(scene):
    """#1250: and one that was taken over before it stays so."""
    from klepa_core import matters

    def bill(text):
        made = matters.new_item(
            scene.conn, space_id="shared", created_by="owner", text=text, on_date=date(2027, 1, 20),
            rule=Rule("monthly", day=20), todo=True, kind="due", now=T0, source="document",
        )  # fmt: skip
        matters.update_item(scene.conn, made, T0, nudge=1)
        return made

    before, since = bill("Water"), bill("Internet")
    matters.update_item(scene.conn, before, T0, payer="member")
    folder = snapshot(scene)
    matters.update_item(scene.conn, since, T0 + 60, payer="member")
    conn, _ = restore(scene, folder)
    rows = conn.execute("SELECT * FROM item ORDER BY id").fetchall()
    assert [matters.bill_person(row, "owner") for row in rows] == ["member", "owner"]


def test_a_new_epoch_ends_runs_buttons_and_open_messages(scene):
    conn = scene.conn
    conn.execute(
        "INSERT INTO outbound(idempotency_key, origin, method, chat_id, payload, state, created_at, updated_at) "
        "VALUES ('k1', 'core', 'sendMessage', 1, '{}', 'CONFIRMED', 't', 't')"
    )
    conn.execute(
        "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES ('b1', 'x', 1, 'k1', ?)",
        (T0 + 10**6,),
    )
    conn.execute(
        "INSERT INTO host_message(kind, chat_id, message_id, sender_id, date, created_at) "
        "VALUES ('text', ?, 5, ?, 1, ?)",
        (OWNER, OWNER, T0),
    )
    conn.execute(
        "INSERT INTO host_run(run_id, boot_id, chat_id, host_message_id, registered_at, expires_at) "
        "VALUES ('r1', 'b', ?, 1, ?, ?)",
        (OWNER, T0, T0 + 10**6),
    )
    conn.execute(  # review of #579, M4: a night question of before allows nothing after a restore
        "INSERT INTO night_question(person_id, chat_id, moment, message_id, asked_at) VALUES (?, ?, ?, 5, ?)",
        (OWNER, OWNER, "2027-01-15T23:30:00+01:00", T0),
    )
    conn, _ = restore(scene, snapshot(scene))
    assert conn.execute("SELECT COUNT(*) FROM night_question").fetchone()[0] == 0
    assert conn.execute("SELECT used_at IS NOT NULL FROM button_action").fetchone()[0] == 1
    run = conn.execute("SELECT ended_at, succeeded, expires_at FROM host_run").fetchone()
    assert run["ended_at"] is not None
    assert run["succeeded"] == 0
    assert run["expires_at"] <= T0 + 3600
    assert conn.execute("SELECT cancelled_at IS NOT NULL FROM host_message").fetchone()[0] == 1


def test_the_gateway_sessions_are_marked_for_a_forget(scene):
    """Turns after the snapshot live on in the gateway's sessions: the restore marks people's and readers' sessions
    to be forgotten before anything is served."""
    from klepa_core.host.sessions import RESTORE_MARK

    scene.conn.execute("INSERT INTO reader_peer(peer_id, needs_reset) VALUES (5, 0)")
    conn, _ = restore(scene, snapshot(scene))
    assert conn.execute("SELECT value FROM host_setting WHERE key = ?", (RESTORE_MARK,)).fetchone() is not None
    assert conn.execute("SELECT needs_reset FROM reader_peer").fetchone()[0] == 1


def test_the_snapshots_status_card_is_not_edited_any_more(scene):
    """#858: it may have been replaced since the snapshot, and its buttons are void: a new one comes after the hold."""
    from klepa_core import statuscard

    statuscard.save(scene.conn, statuscard.StatusCard("456", OWNER, "card:1", message_id=7, tab=3, pin="card:pin:1"))
    conn, _ = restore(scene, snapshot(scene))
    assert statuscard.load(conn, "456", OWNER) == statuscard.StatusCard("456", OWNER, None, old=7)


def test_generations_are_not_reused_after_restore(scene):
    folder = snapshot(scene)
    restore(scene, folder, typed=Typed(7, 0, "00000000"), rollback=False)
    assert scene.snapshots.take().generation == 8


def test_a_generation_on_disk_is_never_handed_out_again(scene):
    """A snapshot folder newer than both the typed number and the restored one (the owner typed an older line) keeps
    its number: the next snapshot goes above it."""
    folder = snapshot(scene)
    (scene.snapshots.root / "2027-01-15-g000009").mkdir()
    restore(scene, folder, typed=Typed(1, 0, "00000000"))
    assert scene.snapshots.take().generation == 10


def test_an_epoch_goes_on_from_the_replaced_db(scene):
    """A restore after an earlier one: the snapshot never saw the first restore, its epoch comes from the db it
    replaces."""
    folder = snapshot(scene)
    scene.conn.execute(
        "INSERT INTO restore(epoch, at, generation, typed_generation, typed_seq, rollback, state, report) "
        "VALUES (1, 't', 1, 1, 0, 0, 'done', '{}')"
    )
    conn, report = restore(scene, folder)
    assert report.epoch == 2
    assert conn.execute("SELECT epoch FROM restore").fetchone()[0] == 2


def test_the_report_names_the_members_of_the_config(scene):
    """A member the snapshot knew but the config no longer has is not in the report's list to confirm."""
    scene.conn.execute(
        "INSERT INTO member(person_id, telegram_id, name, role) VALUES ('ghost', 777, 'Ghost', 'member')"
    )
    _, report = restore(scene, snapshot(scene))
    assert "Ghost" not in [item["name"] for item in report.members]
    assert report.members


def test_a_hide_after_the_snapshot_stays_hidden(scene):
    kept, shown = fact(scene, "ev1", "07.11.2026"), fact(scene, "ev2", "08.11.2026")
    scene.knowledge.forget(["shared"], "owner", f"fact:{shown}")
    folder = snapshot(scene)
    scene.knowledge.forget(["shared"], "owner", f"fact:{kept}")
    scene.knowledge.restore(["shared"], "owner", f"fact:{shown}")
    conn, report = restore(scene, folder)
    assert (status(conn, kept), status(conn, shown)) == ("hidden", "extracted")
    assert (report.hides_applied, report.unhides_applied) == (1, 1)
    # the chain goes on from the applied entries
    assert PrivacyJournal(conn, KEY).head()["seq"] == 3


def habit(conn, kind, value):
    return conn.execute(
        "INSERT INTO habit(person_id, kind, value, quote, source_chat_id, source_message_id, created_at) "
        "VALUES ('owner', ?, ?, ?, 1, 1, 1)",
        (kind, value, value),
    ).lastrowid


def test_a_hidden_habit_newer_than_the_snapshot_hides_its_older_version(scene):
    """#161: the person hid a habit that replaced the snapshot's; the snapshot's version of it must not come back."""
    old = habit(scene.conn, "language", "answer in English")
    folder = snapshot(scene)
    new = habit(scene.conn, "language", "answer in Serbian")
    scene.conn.execute("UPDATE habit SET superseded_by = ? WHERE id = ?", (new, old))
    scene.knowledge.forget(["personal:owner"], "owner", f"habit:{new}")
    conn, report = restore(scene, folder)
    assert conn.execute("SELECT status FROM habit WHERE id = ?", (old,)).fetchone()[0] == "hidden"
    assert report.hides_applied == 1


def test_only_daily_jobs_already_due_today_count_as_done(scene):
    """#161: after a restore at 02:00 the snapshot (03:30) and the line (09:00) still run today; a job due before now
    counts as done, so it does not run twice."""
    import dataclasses
    from datetime import UTC, datetime
    from datetime import time as time_of_day
    from zoneinfo import ZoneInfo

    zone = ZoneInfo(scene.cfg.timezone)
    scene.cfg = dataclasses.replace(
        scene.cfg, snapshot_at=time_of_day(3, 30), daily_line_at=time_of_day(9, 0), full_path_at=time_of_day(1, 0)
    )
    scene.conn.execute("INSERT INTO job_run(name, last_day) VALUES ('snapshot', '2020-01-01')")
    scene.conn.execute("INSERT INTO job_run(name, last_day) VALUES ('daily_line', '2020-01-01')")
    folder = snapshot(scene)
    day = datetime.fromtimestamp(T0, UTC).astimezone(zone).date()
    two_am = datetime(day.year, day.month, day.day, 2, 0, tzinfo=zone).timestamp()
    conn, _ = restore(scene, folder, now=two_am)
    runs = dict(conn.execute("SELECT name, last_day FROM job_run").fetchall())
    assert runs["snapshot"] == "2020-01-01"
    assert runs["daily_line"] == "2020-01-01"
    assert runs["full_path"] == day.isoformat()  # due at 01:00: may have run since the snapshot


def place_card(cfg, record_id, data=b"%PDF-1", *, signed=True, **extra):
    folder = cfg.documents_dir / "Shared" / "2026" / "11"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{record_id}.pdf").write_bytes(data)
    card = {
        "card_version": 1,
        "evidence_id": record_id,
        "space_id": "shared",
        "kind": "file",
        "original_name": "a.pdf",
        "disk_name": f"{record_id}.pdf",
        "mime": "application/pdf",
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "received_at": "2027-01-15T10:00:00.000+00:00",
        "channel": "telegram",
        "chat_id": OWNER,
        "message_id": 77,
        "authenticated_subject": "owner",
        "caption": None,
        "tags": [],
    } | extra
    if signed:
        cards.write_card(folder, card, KEY)
    else:
        (folder / cards.card_file_name(record_id)).write_text(json.dumps(card))
    return folder


def test_a_record_brought_back_from_its_card_is_found_by_its_name(scene):
    """#473: before it is read again."""
    from klepa_core.search import find

    folder = snapshot(scene)
    place_card(scene.cfg, "ev9", original_name="insurance policy.pdf", caption="for the car")
    conn, _ = restore(scene, folder)
    for word in ("insurance", "car"):
        assert [hit.evidence_id for hit in find(conn, ("shared",), ("stored",), [word], 5)] == ["ev9"]
    assert conn.execute("SELECT COUNT(*) FROM evidence_fts WHERE evidence_id = 'ev9'").fetchone()[0] == 1


@pytest.mark.parametrize(("sources", "state"), [(("a", "b"), "done"), (("a",), "queued"), (("a", "x"), "queued")])
def test_a_group_whose_document_came_back_is_not_arranged_again(scene, sources, state):
    """#421: the snapshot has the imported group queued; its PDF was made after it."""
    from klepa_core.host import arrange
    from test_arrange import vault_photo

    vault_photo(scene.conn, "a", 1000)
    vault_photo(scene.conn, "b", 1001)
    vault_photo(scene.conn, "c", 2000)
    vault_photo(scene.conn, "d", 2001)
    arrange.group(scene.conn, lambda: T0)
    folder = snapshot(scene)
    place_card(scene.cfg, "pdf", channel="core", derived_from=list(sources))
    conn, _ = restore(scene, folder)
    assert [row[0] for row in conn.execute("SELECT state FROM import_group ORDER BY id")] == [state, "queued"]


def test_a_record_with_a_hidden_fact_is_not_extracted_again(scene):
    folder = snapshot(scene)
    place_card(scene.cfg, "ev9")
    key = fact(scene, "ev9", "09.11.2026")
    scene.knowledge.forget(["shared"], "owner", f"fact:{key}")
    conn, report = restore(scene, folder)
    row = conn.execute("SELECT state, ingest_key, sha256, incoming_path FROM evidence WHERE id = 'ev9'").fetchone()
    assert (row["state"], row["ingest_key"]) == ("stored", f"telegram:{OWNER}:77")
    assert (scene.cfg.incoming_dir / row["incoming_path"]).read_bytes() == b"%PDF-1"  # to be read again
    assert conn.execute("SELECT evidence_id FROM no_extract").fetchall()[0][0] == "ev9"
    assert conn.execute("SELECT COUNT(*) FROM arrival WHERE evidence_id = 'ev9'").fetchone()[0] == 1
    assert (report.records_recreated, report.unmatched_hides, report.records_not_extracted) == (1, 1, 1)


def test_an_extraction_the_snapshot_queued_is_cancelled_for_a_hidden_fact(scene):
    """The final review's C1: the snapshot queued the record's extraction; after it, the extraction ran and its fact
    was hidden. The restored db must not run the extraction again and bring the fact back."""
    from helpers import job_of, record
    from klepa_core.host import extraction

    record(scene.conn, "ev5", chat_id=OWNER, message_id=5)
    job_of(scene.conn, "ev5", "text", "done", "Valid until 10.11.2026.")
    assert extraction.backfill(scene.conn, lambda: T0) == 1
    folder = snapshot(scene)
    key = fact(scene, "ev5", "10.11.2026")
    scene.knowledge.forget(["shared"], "owner", f"fact:{key}")
    conn, _ = restore(scene, folder)
    row = conn.execute("SELECT state, error FROM extraction WHERE evidence_id = 'ev5'").fetchone()
    assert (row["state"], row["error"]) == ("cancelled", "restore")
    assert extraction.next_ready(conn, T0 + 10**7) is None


def test_a_failed_restore_puts_the_old_db_back(scene, monkeypatch):
    """The final review's I1: a restore that breaks after the swap leaves the db as it was, and nothing set aside."""
    from klepa_core import restore as module

    folder = snapshot(scene)
    EventLog(scene.conn).log("after_snapshot")
    place = place_card(scene.cfg, "ev8", signed=False)

    def broken(conn, cfg, key, report, quarantine, moves, now):
        raise RuntimeError("boom")

    monkeypatch.setattr(module, "_recreate", broken)
    with pytest.raises(RuntimeError, match="boom"):
        restore(scene, folder)
    conn = db.connect(scene.cfg.core_db_path)
    assert conn.execute("SELECT COUNT(*) FROM event_log WHERE kind = 'after_snapshot'").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM restore").fetchone()[0] == 0
    conn.close()
    assert (place / "ev8.pdf").exists()
    assert not list(scene.cfg.data_dir.glob("before-restore-*/*"))


def test_quarantine_moves_wait_for_the_commit(scene, monkeypatch):
    """The final review's I1: files are set aside only once the restored db is committed."""
    from klepa_core import restore as module

    folder = snapshot(scene)
    place = place_card(scene.cfg, "ev8", signed=False)

    def broken(cfg):
        raise RuntimeError("boom")

    monkeypatch.setattr(module, "_window_messages", lambda cfg, since: broken(cfg))
    with pytest.raises(RuntimeError, match="boom"):
        restore(scene, folder)
    assert (place / "ev8.pdf").exists()
    assert (place / cards.card_file_name("ev8")).exists()


def test_unsigned_cards_go_to_quarantine(scene):
    folder = snapshot(scene)
    place = place_card(scene.cfg, "ev8", signed=False)
    conn, report = restore(scene, folder)
    assert conn.execute("SELECT COUNT(*) FROM evidence WHERE id = 'ev8'").fetchone()[0] == 0
    assert not (place / "ev8.pdf").exists()
    moved = list((scene.cfg.documents_dir / "_klepa" / "quarantine").rglob("ev8*"))
    assert sorted(path.name for path in moved) == ["ev8.card.json", "ev8.pdf"]
    assert report.records_quarantined == 1


def test_a_broken_chain_quarantines_the_tail_and_keeps_hides(scene):
    one, two = fact(scene, "ev1", "07.11.2026"), fact(scene, "ev2", "08.11.2026")
    folder = snapshot(scene)
    scene.knowledge.forget(["shared"], "owner", f"fact:{one}")
    scene.knowledge.forget(["shared"], "owner", f"fact:{two}")
    PrivacyJournal(scene.conn, KEY).copy_pending(scene.cfg.documents_dir)
    first = scene.cfg.documents_dir / MIRROR_SUBDIR / "00000001.json"
    obj = json.loads(first.read_text())
    obj["at"] = "forged"
    first.write_text(json.dumps(obj))
    conn, _ = restore(scene, folder, typed=Typed(1, 0, "00000000"), rollback=True)
    assert status(conn, two) == "hidden"  # a signed hide after the break still counts
    assert status(conn, one) == "extracted"  # the forged one is not trusted
    moved = list((scene.cfg.documents_dir / "_klepa" / "quarantine").rglob("0000000*.json"))
    assert sorted(path.name for path in moved) == ["00000001.json", "00000002.json"]
    assert PrivacyJournal(conn, KEY).head()["seq"] == 1  # the kept hide, journalled anew


def test_nothing_due_in_the_window_is_sent(scene):
    conn = scene.conn
    for n, state in enumerate(("PENDING", "SENDING", "RETRY_WAIT", "UNKNOWN", "CONFIRMED")):
        conn.execute(
            "INSERT INTO outbound(idempotency_key, origin, method, chat_id, payload, state, created_at, updated_at) "
            "VALUES (?, 'core', 'sendMessage', 1, '{}', ?, 't', 't')",
            (f"k{n}", state),
        )
    conn.execute("INSERT INTO job_run(name, last_day) VALUES ('week_summary', '2027-01-01')")
    conn, report = restore(scene, snapshot(scene))
    states = [row[0] for row in conn.execute("SELECT state FROM outbound ORDER BY id")]
    assert states == ["FAILED", "FAILED", "FAILED", "FAILED", "CONFIRMED"]
    assert conn.execute("SELECT COUNT(*) FROM outbound WHERE last_error = 'restore'").fetchone()[0] == 4
    today = time.strftime("%Y-%m-%d", time.gmtime(T0 + 3600))
    assert conn.execute("SELECT last_day FROM job_run").fetchone()[0] == today
    assert report.sends_failed == 4


def test_window_messages_are_counted_per_member(scene):
    folder = snapshot(scene)
    journal = InboundJournal(scene.cfg.journal_path)

    def update(n, who):
        return {"update_id": n, "message": {"message_id": n, "from": {"id": who}, "chat": {"id": who}, "text": "x"}}

    journal.append_batch([update(1, OWNER)], "2020-01-01T00:00:00.000+00:00")  # before the snapshot
    journal.append_batch([update(2, OWNER), update(3, MEMBER), update(4, MEMBER), update(5, 999)], "2099-01-01")
    journal.close()
    _, report = restore(scene, folder)
    assert report.window_messages == {"owner": 1, "member": 2}


# ---- Task 3: the command ---------------------------------------------------------------------------------------------
from klepa_core.app import acquire_lock  # noqa: E402
from klepa_core.restore import run_cli  # noqa: E402


def dialogue(answers):
    said, queue = [], list(answers)

    def ask(prompt):
        said.append(prompt)
        return queue.pop(0)

    return ask, said


def cli(scene, folder, answers, *, loaded=False):
    PrivacyJournal(scene.conn, KEY).copy_pending(scene.cfg.documents_dir)
    scene.conn.close()
    ask, said = dialogue(answers)
    code = run_cli(scene.cfg, KEY, folder, ask=ask, say=said.append, agent_loaded=lambda: loaded, now=T0 + 3600)
    return code, said


def generation_of(cfg):
    conn = db.connect(cfg.core_db_path)
    try:
        return conn.execute("SELECT COUNT(*) FROM restore").fetchone()[0]
    finally:
        conn.close()


def test_the_command_refuses_while_core_runs(scene):
    folder = snapshot(scene)
    code, said = cli(scene, folder, [], loaded=True)
    assert code == 2
    assert any("service uninstall" in line for line in said)
    lock = acquire_lock(scene.cfg.data_dir / "core.lock")
    try:
        ask, said = dialogue([])
        assert run_cli(scene.cfg, KEY, folder, ask=ask, say=said.append, agent_loaded=lambda: False) == 2
        assert any("still stopping" in line for line in said)  # launchd has let go, the process not yet
    finally:
        os.close(lock)


def test_the_command_restores_with_the_right_numbers(scene):
    folder = snapshot(scene)
    code, said = cli(scene, folder, ["x", "#0 00000000", "1", "#0 00000000", "yes"])  # a bad number is asked again
    assert code == 0
    assert generation_of(scene.cfg) == 1
    assert any("service install" in line for line in said)
    assert any("the pinned status card" in line for line in said)


def test_a_rollback_needs_the_word(scene):
    folder = snapshot(scene)
    code, said = cli(scene, folder, ["5", "#0 00000000", "rollback"])
    assert code == 1
    assert any("older" in line for line in said)
    assert generation_of(scene.cfg) == 0  # the db is untouched
    assert not list(scene.cfg.data_dir.glob("before-restore-*"))


def test_a_rollback_goes_on_with_the_word(scene):
    folder = snapshot(scene)
    code, _ = cli(scene, folder, ["5", "#0 00000000", "ROLLBACK"])
    assert code == 0
    assert generation_of(scene.cfg) == 1


def test_a_tampered_snapshot_is_refused(scene):
    folder = snapshot(scene)
    with open(folder / "core.db", "ab") as file:
        file.write(b"x")
    code, said = cli(scene, folder, [])
    assert code == 3
    assert any("does not verify" in line or "does not match" in line for line in said)


def test_without_a_service_bot_the_command_says_how_to_leave(scene):
    """The final review's I3: with no service bot bound the report's button never comes; the command says so."""
    folder = snapshot(scene)
    code, said = cli(scene, folder, ["1", "#0 00000000", "yes"])
    assert code == 0
    assert any("--done" in line for line in said)


def test_the_hold_is_left_from_the_terminal(scene):
    """The final review's I3: `restore --done` ends the hold while Core is stopped."""
    from klepa_core.restore import leave_hold

    folder = snapshot(scene)
    cli(scene, folder, ["1", "#0 00000000", "yes"])
    said = []
    assert leave_hold(scene.cfg, say=said.append, agent_loaded=lambda: True) == 2
    assert leave_hold(scene.cfg, say=said.append, agent_loaded=lambda: False) == 0
    conn = db.connect(scene.cfg.core_db_path)
    assert conn.execute("SELECT state FROM restore").fetchone()[0] == "done"
    conn.close()
    assert leave_hold(scene.cfg, say=said.append, agent_loaded=lambda: False) == 1  # nothing holds now


def test_the_cli_runs_the_restore_command(make_config, install, monkeypatch):
    """`klepa_core restore --config … --snapshot …` reaches the dialogue, with Core's agent checked through launchd."""
    from klepa_core import __main__, keys
    from klepa_core import restore as module

    cfg = make_config()
    keys.load_or_create_key(cfg.signing_key_path)
    seen = {}

    def fake(cfg, key, folder, *, agent_loaded):
        seen.update(folder=folder, loaded=agent_loaded())
        return 0

    monkeypatch.setattr(module, "run_cli", fake)
    monkeypatch.setattr(__main__.macos, "status", lambda instance: "not installed")
    config = str(install["tmp"] / "config.toml")
    assert __main__.main(["restore", "--config", config, "--snapshot", "/x/2027-01-15-g000003"]) == 0
    assert seen == {"folder": __main__.Path("/x/2027-01-15-g000003"), "loaded": False}


def test_the_cli_leaves_the_hold_with_done(make_config, install, monkeypatch):
    from klepa_core import __main__
    from klepa_core import restore as module

    make_config()
    seen = {}

    def fake(cfg, *, agent_loaded):
        seen["loaded"] = agent_loaded()
        return 0

    monkeypatch.setattr(module, "leave_hold", fake)
    monkeypatch.setattr(__main__.macos, "status", lambda instance: "not installed")
    config = str(install["tmp"] / "config.toml")
    assert __main__.main(["restore", "--config", config, "--done"]) == 0
    assert seen == {"loaded": False}


def test_in_one_bot_mode_the_command_names_the_system_tab_and_no_leave_hint(scene):
    """The review's I4 (one-bot setup): the report comes to the System tab, and Core binds itself at start."""
    import dataclasses

    folder = snapshot(scene)
    scene.cfg = dataclasses.replace(scene.cfg, service_in_family=True)
    code, said = cli(scene, folder, ["1", "#0 00000000", "yes"])
    assert code == 0
    assert not any("--done" in line for line in said)
    assert any("System tab" in line for line in said)


# ---- #392: an expired voice record -----------------------------------------------------------------------------------
def voice_card(cfg, record_id, *, expired=True, texts=(("buy milk",)), name="v.ogg", channel="telegram", **extra):
    """The card in the documents folder; an expired one with no audio beside it, a live one with its file."""
    folder = cfg.documents_dir / "Shared" / "2026" / "11"
    folder.mkdir(parents=True, exist_ok=True)
    data = f"OggS {record_id}".encode()
    row = {
        "id": record_id, "space_id": "shared", "kind": "voice", "original_name": name,
        "disk_name": f"{record_id}-{name}",
        "mime": "audio/ogg", "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
        "received_at": "2026-11-01T10:00:00.000+00:00", "channel": channel,
        "chat_id": 0 if channel == "vault" else OWNER,
        "message_id": 0 if channel == "vault" else 78, "authenticated_subject": "owner", "caption": None, "tags": "[]",
        "state": "expired" if expired else "processed", "removed_at": T0 + 100, "imported_at": None,
    } | extra  # fmt: skip
    pages = [{"page": n, "text": text, "extractor": "whisper"} for n, text in enumerate(texts, 1)]
    if not expired:
        (folder / row["disk_name"]).write_bytes(data)
    cards.write_card(folder, cards.build_card(row, pages if expired else None), KEY)
    return row


def pages_of(conn, record_id):
    texts = conn.execute("SELECT page, text FROM evidence_text WHERE evidence_id = ? ORDER BY page", (record_id,))
    indexed = conn.execute("SELECT COUNT(*) FROM evidence_fts WHERE evidence_id = ? AND page > 0", (record_id,))
    return [tuple(text) for text in texts], indexed.fetchone()[0]


def test_restore_brings_back_an_expired_record_with_its_transcript_search_and_import_date(scene):
    from klepa_core.originals import READABLE
    from klepa_core.search import find

    folder = snapshot(scene)
    voice_card(scene.cfg, "ev-v", channel="vault", name="v.ogg", imported_at=T0 - 40 * 86400)
    conn, report = restore(scene, folder)
    row = conn.execute("SELECT * FROM evidence WHERE id = 'ev-v'").fetchone()
    assert (row["state"], row["removed_at"], row["imported_at"]) == ("expired", T0 + 100, T0 - 40 * 86400)
    assert pages_of(conn, "ev-v") == ([(1, "buy milk")], 1)
    job = conn.execute("SELECT kind, state, pages FROM job WHERE evidence_id = 'ev-v'").fetchone()
    assert tuple(job) == ("voice", "done", 1)  # the review's I1: get reads a done job's pages
    assert [hit.evidence_id for hit in find(conn, ["shared"], READABLE, ["milk"], 5)] == ["ev-v"]
    assert (report.records_recreated, report.records_quarantined) == (1, 0)


def test_restore_from_a_snapshot_older_than_the_removal_ends_expired(scene):
    """The snapshot has the record with its audio and the first page read; the card, written at the removal, has
    both pages: the row ends expired, with only the missing page added and the search index built once."""
    from klepa_core.search import index_names, index_pages

    row = voice_card(scene.cfg, "ev-w", texts=("buy milk", "and bread"))
    with transaction(scene.conn):
        scene.conn.execute(
            "INSERT INTO evidence(id, space_id, kind, original_name, disk_name, incoming_path, documents_path, mime, "
            "size, sha256, received_at, channel, chat_id, message_id, update_id, authenticated_subject, ingest_key, "
            "state, copy_state) VALUES ('ev-w', 'shared', 'voice', 'v.ogg', ?, ?, ?, 'audio/ogg', ?, ?, ?, 'telegram', "
            "?, 78, 1, 'owner', 'k:ev-w', 'processed', 'copied')",
            (row["disk_name"], f"2026/11/{row['disk_name']}", f"Shared/2026/11/{row['disk_name']}", row["size"],
             row["sha256"], row["received_at"], OWNER),
        )  # fmt: skip
        scene.conn.execute(
            "INSERT INTO evidence_text(evidence_id, page, text, extractor, created_at) "
            "VALUES ('ev-w', 1, 'buy milk', 'whisper', 1)"
        )
        index_names(scene.conn, "ev-w", "v.ogg", None)
        index_pages(scene.conn, "ev-w", ["buy milk"])
        scene.conn.execute(  # the snapshot caught it still being read
            "INSERT INTO job(evidence_id, kind, state, created_at, error) VALUES ('ev-w', 'voice', 'queued', 1, 'x')"
        )
    folder = snapshot(scene)
    conn, _ = restore(scene, folder)
    row = conn.execute("SELECT state, removed_at FROM evidence WHERE id = 'ev-w'").fetchone()
    assert tuple(row) == ("expired", T0 + 100)
    assert pages_of(conn, "ev-w") == ([(1, "buy milk"), (2, "and bread")], 2)
    job = conn.execute("SELECT state, pages, error FROM job WHERE evidence_id = 'ev-w'").fetchone()
    assert tuple(job) == ("done", 2, None)


def test_a_restored_mp3_whose_old_card_says_voice_is_not_removed(scene):
    folder = snapshot(scene)
    voice_card(scene.cfg, "ev-m", expired=False, channel="vault", name="memo.mp3")
    conn, _ = restore(scene, folder)
    row = conn.execute("SELECT kind, received_at, message_date FROM evidence WHERE id = 'ev-m'").fetchone()
    assert row["kind"] == "audio"
    assert row["message_date"] == int(datetime.fromisoformat(row["received_at"]).timestamp())  # as at its import


def test_an_old_vault_card_counts_from_the_restore(scene):
    folder = snapshot(scene)
    voice_card(scene.cfg, "ev-o", expired=False, channel="vault", name="old.ogg")
    conn, _ = restore(scene, folder, now=T0 + 7200)
    assert conn.execute("SELECT imported_at FROM evidence WHERE id = 'ev-o'").fetchone()[0] == T0 + 7200


# ---- #494 part E: the members' notes ----


def noted(scene, *ks):
    """Agents Core numbered, each with a note, in a snapshot."""
    for k, person in zip(ks, ("owner", "member"), strict=False):
        scene.conn.execute("INSERT INTO member_mask(person_id, k, assigned_at) VALUES (?, ?, 1)", (person, k))
    ensure_private_dir(scene.cfg.host_dir)  # as Core has it, whatever umask an earlier test left
    for k in ks:
        folder = scene.cfg.host_dir / f"workspace-m{k}" / "memory"
        folder.mkdir(mode=0o700, parents=True)
        (folder / "2026-10-04.md").write_text(f"note of m{k}")
    return snapshot(scene)


def counts(report):
    return report.notes.done, report.notes.stayed, report.notes.failed


def test_on_a_new_mac_the_notes_come_back(scene):
    from klepa_core.restore import Report, describe

    folder = noted(scene, 1, 2)
    shutil.rmtree(scene.cfg.host_dir)
    conn, report = restore(scene, folder)
    assert counts(report) == (2, 0, 0)
    for k in (1, 2):
        path = scene.cfg.host_dir / f"workspace-m{k}" / "memory" / "2026-10-04.md"
        assert path.read_text() == f"note of m{k}"
        assert path.stat().st_mode & 0o777 == 0o600
        assert path.parent.parent.stat().st_mode & 0o777 == 0o700
    assert "2 put back" in describe(report)
    # the live db keeps no notes, and the kept report has no field an older Klepa does not know
    assert conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name = 'agent_note'").fetchone()[0] == 0
    kept = conn.execute("SELECT report FROM restore").fetchone()[0]
    assert "notes" not in json.loads(kept)
    assert Report.from_json(kept).generation == report.generation


def test_a_note_that_is_there_stays_as_it_is(scene):
    """It is at least as new as the snapshot's: a restore for core.db's sake takes nothing Klepa noted since."""
    folder = noted(scene, 1)
    note = scene.cfg.host_dir / "workspace-m1" / "memory" / "2026-10-04.md"
    note.write_text("newer")
    _, report = restore(scene, folder)
    assert counts(report) == (0, 1, 0)
    assert note.read_text() == "newer"


def test_a_note_never_goes_through_a_link(scene, tmp_path):
    from klepa_core.restore import describe

    folder = noted(scene, 1, 2)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    shutil.rmtree(scene.cfg.host_dir / "workspace-m1" / "memory")
    (scene.cfg.host_dir / "workspace-m1" / "memory").symlink_to(elsewhere)
    shutil.rmtree(scene.cfg.host_dir / "workspace-m2")
    _, report = restore(scene, folder)
    assert counts(report) == (1, 0, 1)  # the other member's still comes back
    assert list(elsewhere.iterdir()) == []
    assert "1 failed (OSError)" in describe(report)


def test_a_snapshot_from_before_the_notes_restores_as_ever(scene):
    folder = snapshot(scene)
    with contextlib.closing(sqlite3.connect(folder / "core.db", isolation_level=None)) as old:
        old.execute("DROP TABLE agent_note")
    from klepa_core import notes

    assert notes.bring_back(scene.cfg.host_dir, folder / "core.db") == notes.Taken()


def came(conn, text, *, rule, every, times, until_done=1, next_due=None, state="active", version=1):
    """A reminder that came on 2027-01-14 at 10:00 and nobody marked done, to come again when the snapshot was taken."""
    reminder = conn.execute(
        "INSERT INTO reminder(space_id, created_by, recipients, text, rule, start_date, at_time, exact, night_ok, "
        "state, created_at, fired_until, next_due, until_done, again_every, again_times, version) "
        "VALUES ('shared', 'owner', '[\"owner\"]', ?, ?, '2027-01-14', '10:00', 1, 0, ?, 1, 1, ?, ?, ?, ?, ?)",
        (text, rule.to_json(), state, next_due, until_done, every, times, version),
    ).lastrowid
    item_for(conn, reminder)
    due = datetime(2027, 1, 14, 10, tzinfo=UTC).timestamp()
    conn.execute(
        "INSERT INTO reminder_firing(reminder_id, version, occurrence, due_at, state, created_at, repeats, "
        "next_repeat_at, item_occurrence) VALUES (?, 1, '2027-01-14T10:00:00+00:00', ?, 'sent', 1, 0, ?, '2027-01-14')",
        (reminder, due, T0 + 600),
    )
    return reminder


def test_what_comes_until_done_comes_again_after_a_restore(scene):
    """#204: a bill that comes every day until paid would stop for good; one counted by the hour stays over."""
    conn = scene.conn
    once, daily = Rule("once"), Rule("daily")
    later = T0 + 9 * 86400
    bill = came(conn, "bill", rule=once, every="day", times=None, state="done")
    counted = came(conn, "counted", rule=once, every="hour", times=3, state="done")
    moved = came(conn, "moved", rule=once, every="day", times=None, version=2, next_due=later)
    dropped = came(conn, "dropped", rule=once, every="day", times=None, state="cancelled")
    pills = came(conn, "pills", rule=daily, every="day", times=None, next_due=T0 + 7200)
    # the restore passes over its next occurrence: the open one is over, as when that one comes
    hourly = came(conn, "hourly", rule=daily, every="hour", times=None, next_due=T0)
    # and one whose last day it passed over has no next: the open one still waits for its mark
    course = came(conn, "course", rule=daily, every="day", times=None, next_due=T0)
    conn.execute("UPDATE item SET end_date = '2027-01-15' WHERE id = (SELECT item_id FROM reminder WHERE id = ?)",
                 (course,))  # fmt: skip
    paid = came(conn, "paid", rule=once, every="day", times=None, state="done")
    conn.execute(
        "INSERT INTO item_done(item_id, occurrence, done_by, done_at) SELECT item_id, '2027-01-14', 'owner', 1 "
        "FROM reminder WHERE id = ?", (paid,),
    )  # fmt: skip
    conn, _ = restore(scene, snapshot(scene))
    again = dict(conn.execute("SELECT reminder_id, next_repeat_at FROM reminder_firing").fetchall())
    zone = ZoneInfo(scene.cfg.timezone)
    assert again.pop(course) is not None
    moment = datetime.fromtimestamp(again.pop(bill), zone)
    assert moment.timestamp() > T0 + 3600
    assert moment.timestamp() <= T0 + 3600 + 1.5 * 86400
    assert moment.hour == datetime(2027, 1, 14, 10, tzinfo=UTC).astimezone(zone).hour
    assert again == dict.fromkeys((counted, moved, dropped, pills, hourly, paid))


# ---- #627: what was to be forgotten --------------------------------------------------------------------------------
from helpers import topic_table  # noqa: E402
from klepa_core.forgetting import CAP, NIGHT_SECONDS, Forgetting  # noqa: E402


def forgetting_of(scene, conn):
    """Core's, at its first start after the restore."""
    found = Forgetting(conn, scene.cfg.host_dir, [m.person_id for m in scene.cfg.members], clock=lambda: scene.clock[0])
    found.recover()
    return found


def look(conn, forgetting, text):
    """One look, in which the model names each line with the text for every thing."""
    unit = forgetting.next_look()
    assert unit is not None
    conn.execute("UPDATE note_look SET state = 'running' WHERE id = ?", (unit,))
    things = [line.split(".")[0] for line in forgetting.prompt(unit).split("\n\n")[0].splitlines()[1:]]
    given = json.loads(conn.execute("SELECT given FROM note_look WHERE id = ?", (unit,)).fetchone()[0])
    named = [[line[0], line[1], int(thing)] for line in given["lines"] if text in line[3] for thing in things]
    forgetting.name(unit, named)
    conn.execute("UPDATE note_look SET state = 'done' WHERE id = ?", (unit,))
    forgetting.ended(unit)


def memory(scene, k=1):
    return scene.cfg.host_dir / f"workspace-m{k}" / "MEMORY.md"


def rows(conn, item):
    found = conn.execute("SELECT agent, state FROM note_forget WHERE item = ? ORDER BY id", (item,))
    return {row["agent"]: row["state"] for row in found}


def test_a_note_a_restore_puts_back_loses_what_was_to_be_forgotten(scene):
    """The thing was hidden before the snapshot, and its look was still to come. The notes are off until it is over."""
    key = fact(scene, "ev1", "07.11.2026")
    noted(scene, 1, 2)
    memory(scene).write_text("valid until 07.11.2026\nthe plumber comes on Friday\n")
    scene.knowledge.forgetting = Forgetting(scene.conn, scene.cfg.host_dir, ["owner", "member"], clock=lambda: T0)
    scene.knowledge.forget(["shared"], "owner", f"fact:{key}")
    folder = snapshot(scene)
    shutil.rmtree(scene.cfg.host_dir)
    conn, _ = restore(scene, folder)
    forgetting = forgetting_of(scene, conn)
    assert (forgetting.notes_off("m1"), forgetting.notes_off("m2")) == (True, True)
    look(conn, forgetting, "07.11.2026")
    assert memory(scene).read_text() == "the plumber comes on Friday\n"
    assert (forgetting.notes_off("m1"), forgetting.notes_off("m2")) == (False, True)
    look(conn, forgetting, "07.11.2026")
    # the restore begins every talk anew before the first look: neither another reset nor a second look
    assert rows(conn, f"fact:{key}") == {"m1": "done", "m2": "done"}
    assert forgetting.next_look() is None


def test_a_hide_after_the_snapshot_is_looked_for_in_the_notes(scene):
    kept = fact(scene, "ev1", "07.11.2026")
    folder = noted(scene, 1, 2)
    newer = fact(scene, "ev2", "08.11.2026")
    scene.knowledge.forget(["shared"], "member", f"fact:{kept}")
    scene.knowledge.forget(["shared"], "member", f"fact:{newer}")
    at = datetime.fromisoformat(scene.knowledge.journal.entries_after(0)[0]["at"]).timestamp()
    conn, report = restore(scene, folder)
    assert rows(conn, f"fact:{kept}") == {"m1": "waiting", "m2": "waiting"}
    row = conn.execute("SELECT asker, created_at, told_at FROM note_forget").fetchone()
    assert tuple(row) == ("member", at, None)  # a question about it says when they asked
    assert (rows(conn, f"fact:{newer}"), report.unmatched_hides) == ({}, 1)  # nothing says what it was


def test_what_was_kept_from_the_others_stays_in_the_notes_of_who_keeps_it(scene):
    """#1039: a restore looks only through the notes of the others, as the hide itself did."""
    kept = fact(scene, "ev1", "07.11.2026")
    folder = noted(scene, 1, 2)
    scene.knowledge.keep_from_others("owner", [kept])
    conn, _ = restore(scene, folder)
    assert conn.execute("SELECT status FROM fact WHERE key = ?", (kept,)).fetchone()[0] == "hidden"
    assert rows(conn, f"fact:{kept}") == {"m2": "waiting"}


def test_a_habits_hide_after_the_snapshot_is_looked_for_by_its_older_version(scene):
    old = habit(scene.conn, "language", "answer in English")
    folder = noted(scene, 1, 2)
    new = habit(scene.conn, "language", "answer in Serbian")
    scene.conn.execute("UPDATE habit SET superseded_by = ? WHERE id = ?", (new, old))
    scene.knowledge.forget(["personal:owner"], "owner", f"habit:{new}")
    conn, _ = restore(scene, folder)
    assert rows(conn, f"habit:{old}") == {"m1": "waiting"}
    assert rows(conn, f"habit:{new}") == {}


@pytest.mark.parametrize("there", [False, True], ids=["a new Mac", "the same Mac"])
def test_an_unhide_after_the_snapshot_puts_the_lines_back(scene, there):
    """Also of a forget that was done, whose lines the snapshot's note no longer has."""
    key = fact(scene, "ev1", "07.11.2026")
    noted(scene, 1)
    memory(scene).write_text("valid until 07.11.2026\nthe plumber comes on Friday\n")
    scene.knowledge.forgetting = Forgetting(scene.conn, scene.cfg.host_dir, ["owner", "member"], clock=lambda: T0)
    scene.knowledge.forget(["shared"], "owner", f"fact:{key}")
    look(scene.conn, scene.knowledge.forgetting, "07.11.2026")
    scene.conn.execute("UPDATE note_forget SET state = 'done', reset_at = ?", (T0,))
    folder = snapshot(scene)
    scene.knowledge.restore(["shared"], "owner", f"fact:{key}")
    assert memory(scene).read_text() == "the plumber comes on Friday\nvalid until 07.11.2026\n"
    if not there:
        shutil.rmtree(scene.cfg.host_dir)
    conn, _ = restore(scene, folder)
    assert memory(scene).read_text() == "the plumber comes on Friday\nvalid until 07.11.2026\n"
    assert rows(conn, f"fact:{key}") == {"m1": "undone"}
    assert not forgetting_of(scene, conn).notes_off("m1")


def test_only_the_last_word_after_the_snapshot_counts(scene):
    key = fact(scene, "ev1", "07.11.2026")
    folder = noted(scene, 1)
    for _ in range(2):
        scene.knowledge.forget(["shared"], "owner", f"fact:{key}")
        scene.knowledge.restore(["shared"], "owner", f"fact:{key}")
    scene.knowledge.forget(["shared"], "owner", f"fact:{key}")
    conn, _ = restore(scene, folder)
    assert rows(conn, f"fact:{key}") == {"m1": "waiting"}


def test_an_unhide_whose_lines_cannot_be_written_is_no_forget_any_more(scene, monkeypatch):
    key = fact(scene, "ev1", "07.11.2026")
    noted(scene, 1)
    memory(scene).write_text("valid until 07.11.2026\n")
    scene.knowledge.forgetting = Forgetting(scene.conn, scene.cfg.host_dir, ["owner", "member"], clock=lambda: T0)
    scene.knowledge.forget(["shared"], "owner", f"fact:{key}")
    look(scene.conn, scene.knowledge.forgetting, "07.11.2026")
    folder = snapshot(scene)
    scene.knowledge.forgetting = None
    scene.knowledge.restore(["shared"], "owner", f"fact:{key}")

    def full(*args, **kwargs):
        raise OSError("no space")

    monkeypatch.setattr("klepa_core.forgetting.replace_atomically", full)
    conn, report = restore(scene, folder)
    assert (rows(conn, f"fact:{key}"), report.notes.failed) == ({"m1": "undone"}, 1)
    assert forgetting_of(scene, conn).next_look() is None


@pytest.mark.parametrize(
    ("state", "reason", "after", "off"),
    [
        ("waiting", None, "waiting", True),
        ("cleaned", None, "waiting", True),
        ("reset", None, "waiting", True),
        ("asked", None, "waiting", True),
        ("asked", "pressed", "waiting", True),
        ("failed", "tries", "waiting", True),
        ("failed", "many", "failed", False),  # the asker was told, and the notes would stay off for good
        ("done", None, "done", False),
        ("undone", None, "undone", False),
    ],
)
def test_what_each_state_becomes(scene, state, reason, after, off):
    noted(scene, 1)
    memory(scene).write_text("- tea\n")
    scene.conn.execute(
        "INSERT INTO note_forget(item, words, asker, agent, state, reason, not_before, created_at, changed_at) "
        "VALUES ('words:1', 'tea', 'owner', 'm1', ?, ?, ?, 1, 1)",
        (state, reason, T0 + NIGHT_SECONDS),
    )
    scene.conn.execute("INSERT INTO note_look(look_no, agent, start_path, start_line, state, queued_at) "
                       "VALUES (1, 'm1', '', 1, 'running', 1)")  # fmt: skip
    scene.conn.execute(
        "INSERT INTO note_line(forget_id, look_id, path, line, nth) VALUES (1, 1, 'MEMORY.md', '- tea', 1)"
    )
    conn, _ = restore(scene, snapshot(scene))
    forgetting = forgetting_of(scene, conn)
    assert (rows(conn, "words:1"), forgetting.notes_off("m1")) == ({"m1": after}, off)
    assert conn.execute("SELECT COUNT(*) FROM note_line").fetchone()[0] == 0
    assert (forgetting.next_look() is not None) == off
    assert not forgetting.owes_reset("m1")


def test_a_members_look_that_asks_or_finds_too_much_does_not_keep_the_notes_off(scene):
    noted(scene, 1)
    memory(scene).write_text("".join(f"- tea {n}\n" for n in range(CAP + 1)))
    scene.conn.execute("INSERT INTO note_forget(item, words, asker, agent, state, created_at, changed_at) "
                       "VALUES ('words:1', 'tea', 'owner', 'm1', 'waiting', 1, 1)")  # fmt: skip
    conn, _ = restore(scene, snapshot(scene))
    forgetting = forgetting_of(scene, conn)
    look(conn, forgetting, "tea")
    assert (rows(conn, "words:1"), forgetting.notes_off("m1")) == ({"m1": "failed"}, False)


def talk_of(scene, person, thread=None):
    chat = next(m.telegram_id for m in scene.cfg.members if m.person_id == person)
    base = f"agent:m{1 if person == 'owner' else 2}:telegram:direct:{chat}"
    return base if thread is None else f"{base}:thread:{chat}:{thread}"


def absent(conn):
    found = conn.execute("SELECT 'agent:' || agent || ':' || talk, since FROM talk_absent").fetchall()
    return {row[0]: row[1] for row in found}


def to_forget(scene, state, reset_at=None):
    noted(scene, 1, 2)
    memory(scene).write_text("- tea\n")
    scene.conn.execute(
        "INSERT INTO note_forget(item, words, asker, agent, state, reset_at, created_at, changed_at) "
        "VALUES ('words:1', 'tea', 'owner', 'm1', ?, ?, 1, 1)",
        (state, reset_at),
    )


def test_every_talk_that_could_be_missing_after_a_restore_is_written_down(scene):
    """The restore's reset finds only those the gateway has. One that comes back later has earlier messages in it."""
    to_forget(scene, "waiting")
    folder = snapshot(scene)
    owner = next(m.telegram_id for m in scene.cfg.members if m.person_id == "owner")
    journal = InboundJournal(scene.cfg.journal_path)
    topic_table(journal.conn, (owner, "chat", 7), (owner, "service", 9))
    journal.close()
    conn, _ = restore(scene, folder)
    since = conn.execute("SELECT reset_at FROM note_forget").fetchone()[0]
    talks = [talk_of(scene, "owner"), talk_of(scene, "owner", 9), talk_of(scene, "member")]  # Klepa's tab is the chat
    assert absent(conn) == dict.fromkeys(talks, since)


def test_after_a_restore_a_talk_that_is_there_needs_one_look_and_one_that_comes_later_a_second(scene):
    to_forget(scene, "waiting")
    conn, _ = restore(scene, snapshot(scene))
    forgetting, mine = forgetting_of(scene, conn), talk_of(scene, "owner")
    look(conn, forgetting, "tea")
    assert rows(conn, "words:1") == {"m1": "done"}
    assert forgetting.appeared("m1", [mine]) == [mine]  # the restore's own reset did not find it
    assert forgetting.struck("m1", [mine]) is True
    assert rows(conn, "words:1") == {"m1": "reset"}


def test_the_restores_own_reset_strikes_a_talk_off_and_reopens_nothing(scene):
    to_forget(scene, "waiting")
    conn, _ = restore(scene, snapshot(scene))
    forgetting, mine = forgetting_of(scene, conn), talk_of(scene, "owner")
    assert forgetting.struck("m1", [mine]) is False
    assert mine not in absent(conn)
    look(conn, forgetting, "tea")
    assert rows(conn, "words:1") == {"m1": "done"}
    assert forgetting.appeared("m1", [mine]) == []


@pytest.mark.parametrize("missing", [False, True])
def test_a_forget_at_its_end_before_the_snapshot_is_looked_for_again_only_if_the_talk_was_missing_then(scene, missing):
    to_forget(scene, "done", reset_at=T0)
    if missing:
        scene.conn.execute(
            "INSERT INTO talk_absent(agent, talk, since) VALUES ('m1', ?, ?)",
            (talk_of(scene, "owner").removeprefix("agent:m1:"), T0 - 1),
        )
    conn, _ = restore(scene, snapshot(scene))
    forgetting, mine = forgetting_of(scene, conn), talk_of(scene, "owner")
    assert (forgetting.appeared("m1", [mine]) == [mine]) == missing
    assert forgetting.struck("m1", [mine]) is missing
    assert rows(conn, "words:1") == {"m1": "reset" if missing else "done"}


@pytest.mark.parametrize(("person", "away"), [("member", 1), ("gone", 1), ("gone", 0)],
                         ids=["came back", "is still away", "left after the snapshot"])  # fmt: skip
def test_somebody_who_was_away_keeps_their_reset_and_second_look(scene, person, away):
    """The restore begins the talks of the current members anew, and theirs may be older than that."""
    noted(scene, 1)
    scene.conn.execute("INSERT INTO member_mask(person_id, k, assigned_at) VALUES (?, 2, 1)", (person,))
    scene.conn.execute(
        "INSERT INTO note_forget(item, words, asker, agent, state, away, created_at, changed_at) "
        "VALUES ('fact:1', 'tea', 'owner', 'm2', 'cleaned', ?, 1, 1)",
        (away,),
    )
    conn, _ = restore(scene, snapshot(scene))
    forgetting = forgetting_of(scene, conn)
    assert forgetting.away("m2")
    assert forgetting.next_look() is None  # no notes: the look is over at once
    assert rows(conn, "fact:1") == {"m2": "cleaned"}
    assert forgetting.owes_reset("m2")


def test_a_hide_behind_a_break_of_the_journal_is_looked_for_too(scene):
    first, second = fact(scene, "ev1", "07.11.2026"), fact(scene, "ev2", "08.11.2026")
    folder = noted(scene, 1)
    scene.knowledge.forget(["shared"], "owner", f"fact:{first}")
    scene.knowledge.forget(["shared"], "owner", f"fact:{second}")
    PrivacyJournal(scene.conn, KEY).copy_pending(scene.cfg.documents_dir)
    broken = scene.cfg.documents_dir / MIRROR_SUBDIR / "00000001.json"
    broken.write_text(json.dumps(json.loads(broken.read_text()) | {"item": "fact:swapped"}))
    conn, _ = restore(scene, folder)
    assert rows(conn, f"fact:{second}") == {"m1": "waiting"}


def test_a_newer_habit_hidden_and_shown_again_is_no_forget(scene):
    """The person's last word was to show it, whatever the restore makes of the older version."""
    old = habit(scene.conn, "language", "answer in English")
    folder = noted(scene, 1)
    new = habit(scene.conn, "language", "answer in Serbian")
    scene.conn.execute("UPDATE habit SET superseded_by = ? WHERE id = ?", (new, old))
    scene.knowledge.forget(["personal:owner"], "owner", f"habit:{new}")
    scene.knowledge.restore(["personal:owner"], "owner", f"habit:{new}")
    conn, _ = restore(scene, folder)
    assert (rows(conn, f"habit:{old}"), forgetting_of(scene, conn).notes_off("m1")) == ({}, False)


def shown_again(scene):
    """A done forget whose line is out of the note, in the snapshot; after it the person wanted the thing back."""
    key = fact(scene, "ev1", "07.11.2026")
    noted(scene, 1)
    memory(scene).write_text("valid until 07.11.2026\nthe plumber comes on Friday\n")
    scene.knowledge.forgetting = Forgetting(scene.conn, scene.cfg.host_dir, ["owner", "member"], clock=lambda: T0)
    scene.knowledge.forget(["shared"], "owner", f"fact:{key}")
    look(scene.conn, scene.knowledge.forgetting, "07.11.2026")
    folder = snapshot(scene)
    scene.knowledge.forgetting = None
    scene.knowledge.restore(["shared"], "owner", f"fact:{key}")
    return key, folder


def test_a_note_that_did_not_come_back_is_not_made_of_the_returned_line_alone(scene, monkeypatch):
    """Else a second restore would find it there and leave the rest of it out for good."""
    key, folder = shown_again(scene)
    memory(scene).unlink()

    def broken(*args, **kwargs):
        raise OSError("not now")

    with monkeypatch.context() as patched:
        patched.setattr("klepa_core.notes.bring_back", broken)
        conn, report = restore(scene, folder)
    assert not memory(scene).exists()
    assert (rows(conn, f"fact:{key}"), report.notes.failed) == ({"m1": "undone"}, 2)


def test_a_line_that_cannot_go_back_into_its_note_is_counted(scene):
    key, folder = shown_again(scene)
    memory(scene).write_bytes(b"\xff\xfe not text")
    conn, report = restore(scene, folder)
    assert (rows(conn, f"fact:{key}"), report.notes.failed) == ({"m1": "undone"}, 1)
    assert memory(scene).read_bytes() == b"\xff\xfe not text"


@pytest.mark.parametrize("when", ["before", "after"])
def test_showing_a_newer_habit_again_takes_no_forget_of_the_older_one_back(scene, when):
    """The person forgot the older one by itself, and never asked for it again."""
    old = habit(scene.conn, "language", "answer in English")
    noted(scene, 1)
    memory(scene).write_text("wants to answer in English\nthe plumber comes on Friday\n")
    folder = snapshot(scene)
    scene.knowledge.forgetting = Forgetting(scene.conn, scene.cfg.host_dir, ["owner", "member"], clock=lambda: T0)
    scene.knowledge.forget(["personal:owner"], "owner", f"habit:{old}")
    look(scene.conn, scene.knowledge.forgetting, "English")
    if when == "before":
        scene.conn.execute("UPDATE note_forget SET state = 'done', reset_at = ?", (T0,))
        folder = snapshot(scene)
    new = habit(scene.conn, "language", "answer in Serbian")
    scene.conn.execute("UPDATE habit SET superseded_by = ? WHERE id = ?", (new, old))
    scene.knowledge.forget(["personal:owner"], "owner", f"habit:{new}")
    scene.knowledge.restore(["personal:owner"], "owner", f"habit:{new}")
    if when == "after":
        shutil.rmtree(scene.cfg.host_dir)  # a new Mac: the note comes back from the snapshot, with the line
    conn, _ = restore(scene, folder)
    assert rows(conn, f"habit:{old}") == {"m1": "done" if when == "before" else "waiting"}
    assert ("English" in memory(scene).read_text()) == (when == "after")
    assert forgetting_of(scene, conn).notes_off("m1") == (when == "after")


def test_one_bad_note_keeps_no_other_line_out(scene):
    """A shared thing is in the notes of several members, and in several files of each."""
    key = fact(scene, "ev1", "07.11.2026")
    noted(scene, 1, 2)
    day = memory(scene).parent / "memory" / "2026-10-04.md"
    for path in (memory(scene), day, memory(scene, 2)):
        path.write_text("valid until 07.11.2026\n")
    scene.knowledge.forgetting = Forgetting(scene.conn, scene.cfg.host_dir, ["owner", "member"], clock=lambda: T0)
    scene.knowledge.forget(["shared"], "owner", f"fact:{key}")
    for _ in range(2):
        look(scene.conn, scene.knowledge.forgetting, "07.11.2026")
    folder = snapshot(scene)
    scene.knowledge.forgetting = None
    scene.knowledge.restore(["shared"], "owner", f"fact:{key}")
    memory(scene).write_bytes(b"\xff\xfe not text")
    day_text, other_text = day.read_text(), memory(scene, 2).read_text()
    assert (day_text, other_text) == ("", "")
    conn, report = restore(scene, folder)
    assert day.read_text() == memory(scene, 2).read_text() == "valid until 07.11.2026\n"
    assert report.notes.failed == 1
    back = conn.execute("SELECT path, returned_at IS NOT NULL FROM note_line ORDER BY id").fetchall()
    assert sorted(tuple(row) for row in back) == [("MEMORY.md", 0), ("MEMORY.md", 1), ("memory/2026-10-04.md", 1)]


def test_a_db_error_while_a_line_goes_back_does_not_fail_the_restore(scene, monkeypatch):
    """core.db is restored by then: the report says it, and Core can start."""
    _, folder = shown_again(scene)

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(Forgetting, "undo", broken)
    _, report = restore(scene, folder)
    assert (report.notes.failed, report.notes.why) == (1, "OperationalError")


# ---- #1032: a voice message that became its speaker's alone ----------------------------------------------------------
def spoken(scene, record_id="ev-s"):
    from helpers import record
    from klepa_core.search import index_pages

    record(scene.conn, record_id, chat_id=OWNER, message_id=79, kind="voice")
    scene.conn.execute(
        "INSERT INTO evidence_text(evidence_id, page, text, extractor, created_at) VALUES (?, 1, 'a ring', 'w', 1)",
        (record_id,),
    )
    index_pages(scene.conn, record_id, ["a ring"])


def theirs(scene, record_id="ev-s"):
    from klepa_core.own_voice import make_theirs

    with transaction(scene.conn):
        make_theirs(scene.conn, record_id, "owner", EventLog(scene.conn), PrivacyJournal(scene.conn, KEY))


def test_a_recording_made_private_after_the_snapshot_is_private_again(scene):
    """And what the snapshot had from it for the family, read before the turn, is not the family's again."""
    spoken(scene)
    key = scene.knowledge.remember(
        person="owner", space="shared", statement="there is a ring", source=RecordSource("ev-s", 1, "a ring"),
        quote="a ring", external=True,
    ).key  # fmt: skip
    folder = snapshot(scene)
    theirs(scene)
    conn, report = restore(scene, folder)
    row = conn.execute("SELECT space_id, copy_state FROM evidence WHERE id = 'ev-s'").fetchone()
    assert tuple(row) == ("personal:owner", "pending")
    assert status(conn, key) == "hidden"
    assert conn.execute("SELECT evidence_id FROM no_extract").fetchone()[0] == "ev-s"
    assert (report.hides_applied, report.unmatched_hides) == (1, 0)
    assert conn.execute("SELECT COUNT(*) FROM privacy_journal").fetchone()[0] == 1  # not written again


def test_a_recording_newer_than_the_snapshot_comes_back_private_from_its_old_card(scene):
    """The folder still had the family's card when the Mac was lost."""
    folder = snapshot(scene)
    spoken(scene, "ev-n")
    theirs(scene, "ev-n")
    voice_card(scene.cfg, "ev-n", texts=("a ring",))
    conn, report = restore(scene, folder)
    assert conn.execute("SELECT space_id FROM evidence WHERE id = 'ev-n'").fetchone()[0] == "personal:owner"
    assert (report.records_recreated, report.hides_applied, report.unmatched_hides) == (1, 1, 0)


def test_a_recording_that_came_back_private_already_is_not_read_for_the_family(scene):
    folder = snapshot(scene)
    spoken(scene, "ev-p")
    theirs(scene, "ev-p")
    voice_card(scene.cfg, "ev-p", texts=("a ring",), space_id="personal:owner")
    conn, report = restore(scene, folder)
    assert conn.execute("SELECT evidence_id FROM no_extract").fetchone()[0] == "ev-p"
    assert (report.hides_applied, report.unmatched_hides) == (1, 0)


def test_a_recording_that_is_nowhere_is_counted(scene):
    folder = snapshot(scene)
    spoken(scene, "ev-x")
    theirs(scene, "ev-x")
    _, report = restore(scene, folder)
    assert (report.hides_applied, report.unmatched_hides) == (0, 1)


def test_a_recording_is_private_again_past_a_break_of_the_journal(scene):
    spoken(scene)
    folder = snapshot(scene)
    for record_id, day in (("ev1", "07.11.2026"), ("ev2", "08.11.2026")):
        scene.knowledge.forget(["shared"], "owner", f"fact:{fact(scene, record_id, day)}")
    theirs(scene)
    PrivacyJournal(scene.conn, KEY).copy_pending(scene.cfg.documents_dir)
    from klepa_core.privacy import MIRROR_SUBDIR, mirror_name

    (scene.cfg.documents_dir / MIRROR_SUBDIR / mirror_name(2)).write_text("{}")
    conn, _ = restore(scene, folder, rollback=True)
    assert conn.execute("SELECT space_id FROM evidence WHERE id = 'ev-s'").fetchone()[0] == "personal:owner"


# ---- #1031: what had left the notes, and who wants none -------------------------------------------------------------
def written(scene, text, agent="m1", name="memory/2026-12-25-day.md"):
    ensure_private_dir(scene.cfg.host_dir)
    path = scene.cfg.host_dir / f"workspace-{agent}" / name
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(text)
    return path


def forgotten(scene, forgetting, words):
    """The person's wish, and a look whose model names every line with the words."""
    with db.transaction(scene.conn):
        item = forgetting.open_words(words, "owner")
    look = forgetting.next_look()
    scene.conn.execute("UPDATE note_look SET state = 'running' WHERE id = ?", (look,))
    given = json.loads(scene.conn.execute("SELECT given FROM note_look WHERE id = ?", (look,)).fetchone()[0])
    forgetting.name(look, [[file, line, 1] for file, line, _, text, _ in given["lines"] if words in text])
    scene.conn.execute("UPDATE note_look SET state = 'done' WHERE id = ?", (look,))
    forgetting.ended(look)
    return item


@pytest.fixture
def kept(scene):
    """Two notes in the snapshot, one of each member, with the same line about the tiles."""
    from klepa_core.forgetting import Forgetting

    for k, person in ((1, "owner"), (2, "member")):
        scene.conn.execute("INSERT INTO member_mask(person_id, k, assigned_at) VALUES (?, ?, 0)", (person, k))
    text = '# 2026-12-25\n- 14:10 "We take the green tiles."\n- 14:12 "The sofa is broken."\n'
    paths = [written(scene, text, agent) for agent in ("m1", "m2")]
    forgetting = Forgetting(scene.conn, scene.cfg.host_dir, ["owner", "member"], clock=lambda: T0 + 60)
    forgetting.journal = scene.knowledge.journal
    return paths, text, forgetting


def lost(paths):
    for path in paths:
        path.unlink()  # a new Mac: the notes come from the snapshot


def test_a_line_forgotten_by_words_after_the_snapshot_stays_out(scene, kept):
    paths, text, forgetting = kept
    folder = snapshot(scene)
    forgotten(scene, forgetting, "green tiles")
    assert paths[0].read_text() == '# 2026-12-25\n- 14:12 "The sofa is broken."\n'
    lost(paths)
    _, report = restore(scene, folder)
    assert [path.read_text() for path in paths] == ['# 2026-12-25\n- 14:12 "The sofa is broken."\n', text]
    assert (report.notes.done, report.notes.failed) == (2, 0)
    assert (report.hides_applied, report.unmatched_hides) == (0, 0)  # it is no thing the snapshot never had


def test_one_that_was_wanted_back_is_there(scene, kept):
    paths, text, forgetting = kept
    folder = snapshot(scene)
    item = forgotten(scene, forgetting, "green tiles")
    with db.transaction(scene.conn):
        forgetting.undo(item)
    lost(paths)
    restore(scene, folder)
    assert paths[0].read_text() == text


def test_one_that_stands_there_already_when_it_is_wanted_back_stays(scene, kept):
    paths, text, forgetting = kept
    folder = snapshot(scene)
    item = forgotten(scene, forgetting, "green tiles")
    paths[0].write_text(text)  # somebody wrote it down again
    with db.transaction(scene.conn):
        forgetting.undo(item)
    restore(scene, folder)
    assert paths[0].read_text() == text


@pytest.mark.parametrize("again", [False, True])
def test_a_line_whose_entry_a_crash_lost_has_it_at_the_next_start(scene, kept, again):
    paths, text, forgetting = kept
    folder = snapshot(scene)
    forgetting.journal = None  # Core died after the note was written, or was older
    forgotten(scene, forgetting, "green tiles")
    forgetting.journal = scene.knowledge.journal
    if again:  # it stands there anew: no entry against what was said since
        paths[0].write_text(text)
    forgetting.recover()
    forgetting.recover()
    entries = scene.knowledge.journal.entries_after(0)
    assert [entry["action"] for entry in entries] == ([] if again else ["hide"])
    lost(paths)
    restore(scene, folder)
    assert ("tiles" in paths[0].read_text()) == again


def test_a_note_that_cannot_be_read_stops_no_other(scene, kept):
    paths, _, forgetting = kept
    folder = snapshot(scene)
    forgotten(scene, forgetting, "green tiles")
    lost(paths)
    broken = written(scene, "x", name="memory/2026-01-01.md")
    broken.write_bytes(b"\xff\xfe")
    _, report = restore(scene, folder)
    assert "tiles" not in paths[0].read_text()
    assert (report.notes.failed, report.notes.why) == (1, "OSError")


def test_the_journal_tells_neither_the_line_nor_whose_it_was(scene, kept):
    _, _, forgetting = kept
    forgotten(scene, forgetting, "green tiles")
    [entry] = scene.knowledge.journal.entries_after(0)
    assert (entry["action"], entry["space_id"], entry["detail"]) == ("hide", "shared", None)
    assert entry["item"].startswith("line:")
    assert not [word for word in ("tiles", "14:10", "m1") if word in entry["item"]]
    from klepa_core.privacy import line_print

    line = '- 14:10 "We take the green tiles."'
    assert entry["item"] == f"line:{line_print(KEY, 'm1', line)}" != f"line:{line_print(KEY, 'm2', line)}"


def test_a_broken_journal_still_takes_the_line_out(scene, kept):
    paths, _, forgetting = kept
    folder = snapshot(scene)
    scene.knowledge.forget(["shared"], "owner", f"fact:{fact(scene, 'ev1', '07.11.2026')}")
    forgotten(scene, forgetting, "green tiles")
    PrivacyJournal(scene.conn, KEY).copy_pending(scene.cfg.documents_dir)
    (scene.cfg.documents_dir / "_klepa" / "privacy" / "00000001.json").write_text("{}")
    lost(paths)
    restore(scene, folder, typed=Typed(1, 0, "0" * 8), rollback=True)
    assert "tiles" not in paths[0].read_text()


@pytest.mark.parametrize("last", [False, True])
def test_a_no_said_after_the_snapshot_is_still_a_no(scene, last):
    from klepa_core.daynotes import OFF, DayNotes
    from klepa_core.forgetting import Forgetting
    from klepa_core.host.messages import OwnMessages

    journal = InboundJournal(scene.cfg.journal_path)
    days = DayNotes(
        scene.conn, OwnMessages(scene.conn, journal), scene.cfg.host_dir, ZoneInfo("Europe/Berlin"),
        {"owner": OWNER}, ["owner"], Forgetting(scene.conn, scene.cfg.host_dir, ["owner"]), EventLog(scene.conn),
    )  # fmt: skip
    days.journal = scene.knowledge.journal
    folder = snapshot(scene)
    days.allow("owner", False)
    if last:
        days.allow("owner", True)
    journal.close()
    conn, report = restore(scene, folder)
    assert (conn.execute("SELECT 1 FROM host_setting WHERE key = ?", (f"{OFF}owner",)).fetchone() is None) == last
    assert report.unmatched_hides == 0
    # and no day from before the restore becomes a note
    assert conn.execute("SELECT 1 FROM host_setting WHERE key LIKE 'day_notes_from:%'").fetchone() is None


@pytest.mark.parametrize("last", ["off", "on", "forgotten"])
def test_what_was_said_of_reactions_after_the_snapshot_stands(scene, last):
    """#1255: a no is still a no, and erased ones do not come back; an older yes takes nothing away."""
    from klepa_core.host.messages import OwnMessages
    from klepa_core.host.reactions import OFF, Reactions

    journal = InboundJournal(scene.cfg.journal_path)
    reactions = Reactions(
        scene.conn, OwnMessages(scene.conn, journal), {OWNER: "owner"}, EventLog(scene.conn), ZoneInfo("Europe/Berlin")
    )
    reactions.journal = scene.knowledge.journal
    for message, person in enumerate(("owner", "member")):
        scene.conn.execute(
            "INSERT INTO reaction(chat_id, message_id, person_id, emoji, sense, kind, about, at) "
            "VALUES (1, ?, ?, 'x', 'good', 'answer', '1', ?)",
            (message, person, time.time()),
        )
    folder = snapshot(scene)
    if last == "forgotten":
        reactions.forget("owner")
    else:
        reactions.allow("owner", False)
    if last == "on":
        reactions.allow("owner", True)
    journal.close()
    conn, report = restore(scene, folder)
    off = conn.execute("SELECT 1 FROM host_setting WHERE key = ?", (f"{OFF}owner",)).fetchone()
    assert (off is not None) == (last == "off")
    assert [row[0] for row in conn.execute("SELECT person_id FROM reaction")] == ["member"]
    assert report.unmatched_hides == 0


def test_after_a_restore_no_page_is_looked_at(scene):
    """#1125: it may have been stopped since the snapshot, so its person is asked first."""
    scene.conn.execute(
        "INSERT INTO watch(person_id, message_id, words, address, title, host, what, place, seen, state, next_at, "
        "until_at, ok_at, made_at) VALUES ('owner', 1, 'w', 'https://example.org/', 'T', 'example.org', 'words', "
        "'{}', '{}', 'on', 1, 9e9, 1, 1)"
    )
    conn, _ = restore(scene, snapshot(scene))
    assert tuple(conn.execute("SELECT state, tell, next_at FROM watch").fetchone()) == ("restored", "restored", None)


def test_a_restore_turns_the_rounds_off(scene):
    """#638: what was said or forgotten since the snapshot is not known, so nobody is written to by themselves."""
    scene.conn.execute("INSERT INTO round_pref(person_id, given_at, on_since) VALUES ('owner', 1, 2)")
    conn, _ = restore(scene, snapshot(scene))
    assert tuple(conn.execute("SELECT given_at, on_since, off_why FROM round_pref").fetchone()) == (1, None, "restore")


# ---- #1120: what somebody kept of a family letter after the snapshot -------------------------------------------------
def kept_of(scene, record_id):
    from klepa_core.knowledge import Said

    said = Said("there is a ring", "a ring")
    with transaction(scene.conn):
        scene.knowledge._keep("owner", f"k-{record_id}", said, RecordSource(record_id, 1, "a ring"))


def not_told(conn, record_id):
    """Of whom something is kept there without its words: nothing of it is told to the others."""
    return [tuple(row) for row in conn.execute(
        "SELECT k.person_id, s.statement, s.quote, k.until FROM keeping_said s JOIN keeping k ON k.id = s.keeping_id "
        "WHERE s.evidence_id = ?", (record_id,)
    )]  # fmt: skip


def test_what_was_kept_of_a_letter_after_the_snapshot_is_kept_again(scene):
    spoken(scene)
    folder = snapshot(scene)
    kept_of(scene, "ev-s")
    conn, report = restore(scene, folder)
    assert not_told(conn, "ev-s") == [("owner", None, None, None)]
    assert (report.hides_applied, report.unmatched_hides) == (1, 0)
    keeping.journalled(conn, PrivacyJournal(conn, KEY))  # Core starts: nothing new to say
    assert conn.execute("SELECT COUNT(*) FROM privacy_journal").fetchone()[0] == 1


def test_also_of_a_letter_newer_than_the_snapshot(scene):
    folder = snapshot(scene)
    spoken(scene, "ev-n")
    kept_of(scene, "ev-n")
    voice_card(scene.cfg, "ev-n", texts=("a ring",))
    conn, report = restore(scene, folder)
    assert report.records_recreated == 1
    assert not_told(conn, "ev-n") == [("owner", None, None, None)]


def test_and_past_a_break_of_the_journal(scene):
    from klepa_core.privacy import MIRROR_SUBDIR, mirror_name

    spoken(scene)
    folder = snapshot(scene)
    for record_id, day in (("ev1", "07.11.2026"), ("ev2", "08.11.2026")):
        scene.knowledge.forget(["shared"], "owner", f"fact:{fact(scene, record_id, day)}")
    kept_of(scene, "ev-s")
    PrivacyJournal(scene.conn, KEY).copy_pending(scene.cfg.documents_dir)
    (scene.cfg.documents_dir / MIRROR_SUBDIR / mirror_name(2)).write_text("{}")
    conn, _ = restore(scene, folder, rollback=True)
    assert not_told(conn, "ev-s") == [("owner", None, None, None)]


@pytest.mark.parametrize("survivor_in_the_snapshot", [True, False])
def test_kept_of_a_record_that_was_merged_since_it_is_of_the_one_that_stayed(scene, survivor_in_the_snapshot):
    from helpers import record
    from klepa_core import merge

    if survivor_in_the_snapshot:
        record(scene.conn, "ev-a", chat_id=OWNER, message_id=70)
    folder = snapshot(scene)
    if not survivor_in_the_snapshot:
        record(scene.conn, "ev-a", chat_id=OWNER, message_id=70)
        voice_card(scene.cfg, "ev-a", texts=("a ring",))
    record(scene.conn, "ev-b", chat_id=OWNER, message_id=71)
    kept_of(scene, "ev-b")
    with transaction(scene.conn):
        assert merge.merge_records(scene.conn, ["ev-a", "ev-b"]) == "ev-a"
        keeping.journalled(scene.conn, PrivacyJournal(scene.conn, KEY))  # as the store does after a merge
    conn, _ = restore(scene, folder)
    assert not_told(conn, "ev-a") == [("owner", None, None, None)]


def test_a_hidden_wish_newer_than_the_snapshot_hides_no_other(scene):
    """#1209: a person has several wishes for the summary; one of them is no older version of another."""
    old = habit(scene.conn, "summary", "no training")
    folder = noted(scene, 1, 2)
    new = habit(scene.conn, "summary", "we do not keep Halloween")
    scene.knowledge.forget(["personal:owner"], "owner", f"habit:{new}")
    conn, report = restore(scene, folder)
    assert conn.execute("SELECT status FROM habit WHERE id = ?", (old,)).fetchone()[0] == "active"
    assert report.hides_applied == 0
    assert rows(conn, f"habit:{old}") == {}
