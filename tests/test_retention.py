"""#392: a voice note's audio is removed after 30 days; the record, its transcript and its card stay."""

import hashlib
from datetime import UTC, datetime

import pytest

from klepa_core import retention
from klepa_core.cards import build_card, read_card, write_card
from klepa_core.documents import DocumentsFolder
from klepa_core.events import EventLog
from klepa_core.originals import READABLE
from klepa_core.search import find, index_names, index_pages

KEY = b"k" * 32
NOW = 1_900_000_000.0
DAY = 86400.0


@pytest.fixture
def place(core_db, tmp_path):
    _, conn, _ = core_db
    (tmp_path / "incoming").mkdir(exist_ok=True)
    (tmp_path / "documents").mkdir(exist_ok=True)
    return conn, tmp_path


def voice(place, record_id, *, days_old=31, channel="telegram", name="voice.ogg", kind="voice", text="buy milk",
          state="processed", copied=True, imported_days_ago=None):  # fmt: skip
    conn, root = place
    data = f"OggS {record_id}".encode()
    path = f"2026/01/{record_id}-{name}"
    received = datetime.fromtimestamp(NOW - days_old * DAY, UTC).isoformat(timespec="milliseconds")
    imported = None if imported_days_ago is None else NOW - imported_days_ago * DAY
    conn.execute(
        "INSERT INTO evidence(id, space_id, kind, original_name, disk_name, incoming_path, mime, size, sha256, "
        "received_at, channel, chat_id, message_id, update_id, authenticated_subject, ingest_key, state, copy_state, "
        "documents_path, imported_at) "
        "VALUES (?, 'shared', ?, ?, ?, ?, 'audio/ogg', ?, ?, ?, ?, 1, ?, 1, 'owner', ?, ?, ?, ?, ?)",
        (record_id, kind, name, f"{record_id}-{name}", path, len(data), hashlib.sha256(data).hexdigest(), received,
         channel, abs(hash(record_id)) % 100_000, f"k:{record_id}", state, "copied" if copied else "pending",
         f"Shared/{path}" if copied else None, imported),
    )  # fmt: skip
    index_names(conn, record_id, name, None)
    if text is not None:
        conn.execute(
            "INSERT INTO evidence_text(evidence_id, page, text, extractor, created_at) VALUES (?, 1, ?, 'whisper', 1)",
            (record_id, text),
        )
        index_pages(conn, record_id, [text])
    (root / "incoming" / path).parent.mkdir(parents=True, exist_ok=True)
    (root / "incoming" / path).write_bytes(data)
    if copied:
        copy = root / "documents" / "Shared" / path
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes(data)
        record = conn.execute("SELECT * FROM evidence WHERE id = ?", (record_id,)).fetchone()
        write_card(copy.parent, build_card(record), KEY)
    return root / "incoming" / path, root / "documents" / "Shared" / path


async def run(place, *, now=NOW, alerts=None):
    conn, root = place
    return await retention.remove_expired(
        conn, incoming_dir=root / "incoming", documents=DocumentsFolder(root / "documents"), key=KEY, voice_days=30,
        events=EventLog(conn), now=now,
        alert=None if alerts is None else (lambda **fields: alerts.append(fields) or True),
    )  # fmt: skip


def row(place, record_id):
    return place[0].execute("SELECT * FROM evidence WHERE id = ?", (record_id,)).fetchone()


async def test_voice_is_removed_at_30_days_with_both_copies_and_the_card_rewritten(place):
    incoming, copy = voice(place, "ev-old", days_old=31)
    young = voice(place, "ev-young", days_old=29)
    assert await run(place) == retention.Removed(count=1, skipped=0, alerted=0)
    assert not incoming.exists()
    assert not copy.exists()
    assert row(place, "ev-old")["state"] == "expired"
    assert row(place, "ev-old")["removed_at"] == NOW
    card = read_card(copy.parent / "ev-old.card.json", KEY)
    assert card["expired"] == {"removed_at": NOW}
    assert card["texts"] == [{"page": 1, "text": "buy milk", "extractor": "whisper"}]
    assert all(path.exists() for path in young)
    assert row(place, "ev-young")["state"] == "processed"


async def test_an_expired_record_is_still_found_by_search_and_get(place):
    voice(place, "ev-old")
    await run(place)
    assert "expired" in READABLE
    hits = find(place[0], ["shared"], READABLE, ["milk"], 5)
    assert [hit.evidence_id for hit in hits] == ["ev-old"]


async def test_no_transcript_keeps_it_alerts_once_and_removes_at_three_times(place):
    incoming, _ = voice(place, "ev-mute", days_old=31, text=None, state="failed")
    alerts = []
    assert await run(place, alerts=alerts) == retention.Removed(count=0, skipped=0, alerted=1)
    assert alerts == [{"days": 30, "until": 90}]
    assert await run(place, now=NOW + DAY, alerts=alerts) == retention.Removed(count=0, skipped=0, alerted=0)
    assert len(alerts) == 1
    assert incoming.exists()
    assert await run(place, now=NOW + 60 * DAY, alerts=alerts) == retention.Removed(count=1, skipped=0, alerted=0)
    assert row(place, "ev-mute")["state"] == "expired"


async def test_a_pending_copy_is_not_removed(place):
    incoming, _ = voice(place, "ev-pending", copied=False)
    assert await run(place) == retention.Removed(count=0, skipped=0, alerted=0)
    assert incoming.exists()


async def test_telegram_audio_is_untouched(place):
    incoming, copy = voice(place, "ev-song", kind="audio", name="song.mp3", days_old=400)
    assert await run(place) == retention.Removed(count=0, skipped=0, alerted=0)
    assert incoming.exists()
    assert copy.exists()


async def test_an_imported_ogg_goes_30_days_after_its_import_not_its_recording(place):
    kept = voice(place, "ev-imported", channel="vault", days_old=700, imported_days_ago=10)
    gone = voice(place, "ev-imported-long-ago", channel="vault", days_old=700, imported_days_ago=31)
    mp3 = voice(place, "ev-imported-mp3", channel="vault", name="memo.MP3", days_old=700, imported_days_ago=31)
    assert await run(place) == retention.Removed(count=1, skipped=0, alerted=0)
    assert all(path.exists() for path in kept)
    assert not any(path.exists() for path in gone)
    assert all(path.exists() for path in mp3)


async def test_a_changed_documents_copy_is_skipped_and_logged(place):
    incoming, copy = voice(place, "ev-edited")
    copy.write_bytes(b"the person edited it")
    assert await run(place) == retention.Removed(count=0, skipped=1, alerted=0)
    assert incoming.exists()
    assert copy.read_bytes() == b"the person edited it"
    assert row(place, "ev-edited")["state"] == "processed"
    logged = place[0].execute("SELECT kind FROM event_log WHERE kind = 'voice_copy_changed'").fetchall()
    assert len(logged) == 1


async def test_a_cut_off_removal_finishes_next_pass(place):
    """Stopped after the card and the documents copy: the next pass removes the rest and marks it."""
    incoming, copy = voice(place, "ev-cut")
    copy.unlink()
    assert await run(place) == retention.Removed(count=1, skipped=0, alerted=0)
    assert not incoming.exists()
    assert row(place, "ev-cut")["state"] == "expired"
    assert read_card(copy.parent / "ev-cut.card.json", KEY)["expired"] == {"removed_at": NOW}


async def test_the_owner_is_told_once_the_alert_could_go(place):
    """The review's I2: no service bot yet, so the alert is not queued: the next pass tries again, until it goes."""
    conn, root = place
    voice(place, "ev-mute", text=None, state="failed")
    answers, asked = [False, True], []

    def alert(**fields):
        asked.append(fields)
        return answers.pop(0) if answers else True

    async def once(now):
        return await retention.remove_expired(
            conn, incoming_dir=root / "incoming", documents=DocumentsFolder(root / "documents"), key=KEY,
            voice_days=30, events=EventLog(conn), now=now, alert=alert,
        )  # fmt: skip

    assert (await once(NOW)).alerted == 0
    assert (await once(NOW + DAY)).alerted == 1
    assert (await once(NOW + 2 * DAY)).alerted == 0
    assert len(asked) == 2


async def test_a_silent_voice_note_read_without_words_is_removed_at_30_days(place):
    """A note read to the end with no words in it has its transcript: empty. No alert, no 90 days."""
    voice(place, "ev-quiet", text=None, state="processed")
    place[0].execute(
        "INSERT INTO job(evidence_id, kind, state, pages, created_at) VALUES ('ev-quiet', 'voice', 'done', 0, 1)"
    )
    alerts = []
    assert await run(place, alerts=alerts) == retention.Removed(count=1, skipped=0, alerted=0)
    assert alerts == []


async def test_a_note_removed_unread_has_no_reading_left_waiting(place):
    """At three times the limit an unread note goes; its queued reading would only fail later."""
    voice(place, "ev-unread", days_old=91, text=None, state="stored")
    place[0].execute("INSERT INTO job(evidence_id, kind, state, created_at) VALUES ('ev-unread', 'voice', 'queued', 1)")
    assert (await run(place)).count == 1
    assert place[0].execute("SELECT state FROM job WHERE evidence_id = 'ev-unread'").fetchone()[0] == "cancelled"
