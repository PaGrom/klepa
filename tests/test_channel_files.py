"""Channel mode (v3 phase 1b-5): a member's files. OpenClaw saves each file it read, and the plugin hands their paths at
dispatch. Core moves them into its own folder before OpenClaw stages them for a turn, so no model ever gets the file
itself (OpenClaw sends a photo to the model as an image, and inlines a text file), and takes them through v2's own
gatekeeper. The message is Core's: OpenClaw runs no turn on it."""

import asyncio
import json
import os
import stat

import pytest

from helpers import MEMBER, host_peers
from klepa_core.events import EventLog
from klepa_core.evidence import EvidenceStore
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.gatekeeper.receipts import ReceiptBatcher
from klepa_core.gatekeeper.service import MAX_FILE_ATTEMPTS, Gatekeeper
from klepa_core.host.intake import PART_STRIDE, ChannelIntake, synthetic_update_id
from klepa_core.host.messages import OwnMessages
from klepa_core.host.queue import HostQueue

NOW = 1_800_000_000.0
SESSION = f"agent:main:telegram:direct:{MEMBER}"
ENVELOPE = "[Telegram Test id:222222 +7s Wed 2026-12-16 06:50:10 GMT+1] Test: "


@pytest.fixture
def ch(core_db, tmp_path):
    cfg, conn, journal = core_db
    cfg.incoming_dir.mkdir(mode=0o700, parents=True, exist_ok=True)  # as init_layout makes it
    events = EventLog(conn)
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers())
    outbox = Outbox(conn, None, events)
    batcher = ReceiptBatcher(journal, 0.0, host=queue)
    store = EvidenceStore(conn, cfg.incoming_dir, cfg.documents_dir, b"k" * 32, cfg.timezone, events)
    gatekeeper = Gatekeeper(cfg, None, journal, store, outbox, batcher, events, host=queue)
    inbound = tmp_path / "host" / "state" / "media" / "inbound"
    inbound.mkdir(parents=True)
    kept = tmp_path / "data" / "channel-files"
    gatekeeper.channel_files = kept
    intake = ChannelIntake(gatekeeper, journal, queue, clock=lambda: NOW, inbound=inbound, kept=kept)
    return intake, conn, journal, inbound, kept


def saved(inbound, name, data, *, content_type, kind):
    path = inbound / name
    path.write_bytes(data)
    path.chmod(0o644)  # as OpenClaw leaves them
    return {"path": str(path), "content_type": content_type, "kind": kind}


def facts(files, *, text=ENVELOPE, message_id=10, update_id="5001", thread_id=None):
    return {
        "sender_id": str(MEMBER),
        "chat_id": str(MEMBER),
        "message_id": str(message_id),
        "session_key": SESSION,
        "text": text,
        "date": 1797320655000,
        "update_id": update_id,
        "thread_id": thread_id,
        "media": True,
        "files": files,
    }


async def settled(intake):
    await intake.process_files()  # off the dispatch: the file loop's pass
    for _ in range(5):  # the batch's timer (0 s here) makes the message
        await asyncio.sleep(0)


def evidence(conn):
    return [
        dict(row)
        for row in conn.execute(
            "SELECT kind, original_name, mime, caption, message_id, media_group_id, state FROM evidence ORDER BY rowid"
        )
    ]


def attachment_rows(conn):
    return [tuple(row) for row in conn.execute("SELECT kind, chat_id, message_id FROM host_message")]


async def test_a_photo_with_its_caption_is_kept_by_core_and_openclaw_runs_no_turn(ch):
    intake, conn, _, inbound, kept = ch
    photo = saved(inbound, "file_1---9a10.jpg", b"\xff\xd8 a photo", content_type="image/jpeg", kind="image")
    assert await intake.dispatch(facts([photo], text="the gas meter")) is True  # handled: no turn of OpenClaw's
    await settled(intake)
    assert evidence(conn) == [
        {
            "kind": "photo",
            "original_name": None,
            "mime": "image/jpeg",
            "caption": "the gas meter",
            "message_id": 10,
            "media_group_id": None,
            "state": "stored",
        }
    ]
    assert attachment_rows(conn) == [("attachment", MEMBER, 10)]
    assert not any(inbound.iterdir())  # OpenClaw's copy is gone before it could stage it
    assert not any(kept.iterdir())  # and Core's own one is in its store now
    assert conn.execute("SELECT COUNT(*) FROM outbound").fetchone()[0] == 0  # nothing said: the turn comes later


async def test_a_document_keeps_its_name_and_openclaws_envelope_is_no_caption(ch):
    intake, conn, _, inbound, _ = ch
    pdf = saved(inbound, "scan---65cdf69e.pdf", b"%PDF-1.4", content_type="application/pdf", kind="document")
    await intake.dispatch(facts([pdf]))
    await settled(intake)
    (row,) = evidence(conn)
    assert (row["kind"], row["original_name"], row["mime"], row["caption"]) == (
        "file",
        "scan.pdf",
        "application/pdf",
        None,
    )


async def test_a_voice_note_is_a_voice_note_and_another_sound_an_audio_file(ch):
    intake, conn, _, inbound, _ = ch
    voice = saved(inbound, "file_6---cba3.ogg", b"OggS", content_type="audio/ogg", kind="audio")
    song = saved(inbound, "song---1d2e.mp3", b"ID3", content_type="audio/mpeg", kind="audio")
    await intake.dispatch(facts([voice], message_id=10, update_id="5001"))
    await intake.dispatch(facts([song], message_id=11, update_id="5002"))
    await settled(intake)
    assert [(row["kind"], row["original_name"]) for row in evidence(conn)] == [("voice", None), ("audio", "song.mp3")]


async def test_an_album_is_one_batch_of_its_files_answering_the_real_message(ch):
    intake, conn, journal, inbound, _ = ch
    first = saved(inbound, "file_4---70d1.jpg", b"\xff\xd8 one", content_type="image/jpeg", kind="image")
    second = saved(inbound, "file_5---6873.jpg", b"\xff\xd8 two", content_type="image/jpeg", kind="image")
    assert await intake.dispatch(facts([first, second], message_id=5, update_id="1003")) is True
    await settled(intake)
    rows = evidence(conn)
    assert [row["message_id"] for row in rows] == [5, 5 + PART_STRIDE]  # one item per file; the second is no real id
    assert rows[0]["media_group_id"] == rows[1]["media_group_id"] is not None  # an album, as v2 knows one
    assert attachment_rows(conn) == [("attachment", MEMBER, 5)]  # one message, replying to the real one
    assert journal.get(1003)["message"]["message_id"] == 5
    assert journal.get(synthetic_update_id(MEMBER, 5 + PART_STRIDE)) is not None


async def test_the_same_message_twice_is_one_record(ch):
    intake, conn, _, inbound, _ = ch
    photo = saved(inbound, "file_1---9a10.jpg", b"\xff\xd8", content_type="image/jpeg", kind="image")
    await intake.dispatch(facts([photo]))
    await settled(intake)
    assert await intake.dispatch(facts([photo])) is True  # a spooled copy: its file is gone, its record kept
    await settled(intake)
    assert len(evidence(conn)) == 1
    assert len(attachment_rows(conn)) == 1


async def test_the_journal_names_no_path(ch):
    intake, _, journal, inbound, _ = ch
    photo = saved(inbound, "file_1---9a10.jpg", b"\xff\xd8", content_type="image/jpeg", kind="image")
    await intake.dispatch(facts([photo]))
    raw = str(journal.get(5001))
    assert str(inbound) not in raw
    assert "9a10" not in raw
    assert journal.get(5001)["message"]["photo"][0]["file_id"] == "channel:5001"


@pytest.mark.parametrize("where", ["outside", "symlink", "dotdot", "missing", "folder"])
async def test_a_path_that_is_not_a_file_openclaw_saved_is_refused(ch, tmp_path, where):
    intake, conn, _, inbound, kept = ch
    outside = tmp_path / "secret.txt"
    outside.write_bytes(b"not for Core")
    path = {
        "outside": outside,
        "symlink": inbound / "link---1.jpg",
        "dotdot": inbound / ".." / ".." / ".." / "secret.txt",
        "missing": inbound / "gone---1.jpg",
        "folder": inbound / "sub---1.jpg",
    }[where]
    if where == "symlink":
        path.symlink_to(outside)
    if where == "folder":
        path.mkdir()
    await intake.dispatch(facts([{"path": str(path), "content_type": "image/jpeg", "kind": "image"}]))
    await settled(intake)
    assert evidence(conn) == []
    assert outside.read_bytes() == b"not for Core"  # never moved
    assert not kept.exists() or not any(kept.iterdir())
    assert conn.execute("SELECT kind FROM event_log WHERE kind = 'channel_file_refused'").fetchone() is not None


async def test_a_file_core_moved_before_a_crash_is_ingested_at_the_next_dispatch(ch):
    """Core moved the file, then stopped before journaling it: the spooled copy of the message names a path that is
    gone, and the file waits in Core's own folder."""
    intake, conn, _, inbound, kept = ch
    kept.mkdir(mode=0o700, parents=True)
    (kept / "5001").write_bytes(b"\xff\xd8 moved")
    gone = {"path": str(inbound / "file_1---9a10.jpg"), "content_type": "image/jpeg", "kind": "image"}
    await intake.dispatch(facts([gone]))
    await settled(intake)
    assert len(evidence(conn)) == 1


async def test_cores_copy_is_its_own(ch, monkeypatch):
    intake, _, _, inbound, kept = ch
    photo = saved(inbound, "file_1---9a10.jpg", b"\xff\xd8", content_type="image/jpeg", kind="image")
    seen = {}
    real = intake.gatekeeper.process

    async def look(update_id, update):  # before the store takes it
        target = kept / str(update_id)
        seen["mode"] = stat.S_IMODE(target.stat().st_mode)
        seen["dir"] = stat.S_IMODE(kept.stat().st_mode)
        await real(update_id, update)

    monkeypatch.setattr(intake.gatekeeper, "process", look)
    await intake.dispatch(facts([photo]))
    await settled(intake)
    assert seen == {"mode": 0o600, "dir": 0o700}


async def test_a_file_missing_from_cores_folder_at_ingest_is_given_up(ch):
    intake, conn, journal, inbound, kept = ch
    photo = saved(inbound, "file_1---9a10.jpg", b"\xff\xd8", content_type="image/jpeg", kind="image")
    real = intake.gatekeeper.process

    async def lose(update_id, update):
        os.unlink(kept / str(update_id))
        await real(update_id, update)

    intake.gatekeeper.process = lose
    await intake.dispatch(facts([photo]))
    await settled(intake)
    assert evidence(conn) == []
    assert journal.state(5001) == "failed"


async def test_a_message_whose_files_were_all_refused_is_unsupported_as_before(ch, tmp_path):
    intake, conn, _, _, _ = ch
    outside = tmp_path / "x.jpg"
    outside.write_bytes(b"x")
    assert await intake.dispatch(facts([{"path": str(outside), "kind": "image"}])) is True
    await settled(intake)
    (payload,) = [json.loads(row[0]) for row in conn.execute("SELECT payload FROM outbound")]
    assert payload["text"] == intake.gatekeeper.cfg.locale.text("unsupported")


async def test_settle_sweeps_what_no_new_update_needs(ch):
    intake, _, _, inbound, kept = ch
    photo = saved(inbound, "file_1---9a10.jpg", b"\xff\xd8", content_type="image/jpeg", kind="image")
    await intake.dispatch(facts([photo]))
    await settled(intake)
    kept.mkdir(mode=0o700, exist_ok=True)
    (kept / "5001").write_bytes(b"a copy of a done update")  # its update is done
    (kept / "777").write_bytes(b"left by a crash a day ago")  # no update names it
    os.utime(kept / "777", (NOW - 25 * 3600, NOW - 25 * 3600))
    (kept / "778").write_bytes(b"moved just now")  # its message's spooled copy may still come
    os.utime(kept / "778", (NOW - 60, NOW - 60))
    await intake.settle()
    assert sorted(path.name for path in kept.iterdir()) == ["778"]


async def test_settle_sweeps_the_bot_api_servers_copies_once_openclaw_read_them(ch, tmp_path):
    """OpenClaw reads a file from the own Bot API server's folder and keeps its own copy, which Core takes: the
    server's copy is nobody's after that, and an hour is long past any read."""
    intake, *_ = ch
    botapi = tmp_path / "botapi"
    bot = botapi / "123456:token-folder"
    (bot / "photos").mkdir(parents=True)
    (bot / "temp").mkdir()
    old, fresh, binlog, temp = (
        bot / "photos" / "file_1.jpg",
        bot / "photos" / "file_2.jpg",
        bot / "td.binlog",
        bot / "temp" / "x",
    )
    outside = tmp_path / "elsewhere.jpg"
    for path in (old, fresh, binlog, temp, outside):
        path.write_bytes(b"x")
    link = bot / "photos" / "link.jpg"
    link.symlink_to(outside)
    for path in (old, binlog, temp, outside):
        os.utime(path, (NOW - 7200, NOW - 7200))
    os.utime(link, (NOW - 7200, NOW - 7200), follow_symlinks=False)
    os.utime(fresh, (NOW - 60, NOW - 60))
    intake.botapi = botapi
    await intake.settle()
    assert not old.exists()
    assert not link.is_symlink()  # the link goes, never what it points to
    for path in (fresh, binlog, temp, outside):
        assert path.exists()


async def test_a_file_message_sweeps_the_servers_old_copies_too(ch, tmp_path):
    """Core settles only when it starts: a Klepa that runs for weeks sweeps the server's copies as files come."""
    intake, _, _, inbound, _ = ch
    old = tmp_path / "botapi" / "123456:token-folder" / "documents" / "file_1.pdf"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"x")
    os.utime(old, (NOW - 7200, NOW - 7200))
    intake.botapi = tmp_path / "botapi"
    photo = saved(inbound, "file_2---9a10.jpg", b"\xff\xd8 a photo", content_type="image/jpeg", kind="image")
    assert await intake.dispatch(facts([photo])) is True
    assert not old.exists()


async def test_the_dispatch_only_takes_and_journals_and_the_file_loop_keeps(ch):
    """OpenClaw waits 5 s for a dispatch, and keeping a large file takes longer: the dispatch answers once the files
    are moved and journaled, and the file loop keeps them (final review I1)."""
    intake, conn, journal, inbound, kept = ch
    photo = saved(inbound, "file_1---9a10.jpg", b"\xff\xd8 a photo", content_type="image/jpeg", kind="image")
    assert await intake.dispatch(facts([photo])) is True
    assert journal.state(5001) == "new"
    assert evidence(conn) == []
    assert list(inbound.iterdir()) == []
    assert [p.name for p in kept.iterdir()] == ["5001"]
    await settled(intake)
    assert journal.state(5001) == "done"
    assert len(evidence(conn)) == 1


def slow_keep(intake, monkeypatch):
    """Keeping a file takes a while (its hash runs in a thread): others may run meanwhile."""
    real = intake.gatekeeper._keep

    async def keep(*args, **kwargs):
        intake.keeps = getattr(intake, "keeps", 0) + 1
        await asyncio.sleep(0.01)
        await real(*args, **kwargs)

    monkeypatch.setattr(intake.gatekeeper, "_keep", keep)


async def test_a_file_left_waiting_at_a_restart_is_kept_once_by_settle_and_the_file_loop_together(ch, monkeypatch):
    """At Core's start, settle and the file loop both find the file waiting: one keeps it (re-review N1)."""
    intake, conn, journal, inbound, _ = ch
    slow_keep(intake, monkeypatch)
    photo = saved(inbound, "file_1---9a10.jpg", b"\xff\xd8 a photo", content_type="image/jpeg", kind="image")
    await intake.dispatch(facts([photo]))
    await asyncio.gather(intake.settle(), intake.process_files(), intake.process_files())
    await settled(intake)
    assert intake.keeps == 1
    assert journal.state(5001) == "done"
    assert [row["state"] for row in evidence(conn)] == ["stored"]


async def test_a_file_message_dispatched_again_without_its_files_is_left_to_the_file_loop(ch, monkeypatch):
    """The plugin's memory of the files may be gone at a second dispatch: the journaled part is the file loop's."""
    intake, conn, _, inbound, _ = ch
    slow_keep(intake, monkeypatch)
    photo = saved(inbound, "file_1---9a10.jpg", b"\xff\xd8 a photo", content_type="image/jpeg", kind="image")
    await intake.dispatch(facts([photo]))
    again = facts([]) | {"files": None}
    await asyncio.gather(intake.dispatch(again), intake.process_files())
    await settled(intake)
    assert intake.keeps == 1
    assert [row["state"] for row in evidence(conn)] == ["stored"]


async def test_an_albums_parts_are_kept_together_before_the_chats_next_message(ch):
    """A part's message id is its message's plus its index times PART_STRIDE: the album is one batch, and the photo
    sent after it is the next (re-review N3)."""
    intake, conn, _, inbound, _ = ch
    one = saved(inbound, "file_1---9a10.jpg", b"\xff\xd8 one", content_type="image/jpeg", kind="image")
    two = saved(inbound, "file_2---9a11.jpg", b"\xff\xd8 two", content_type="image/jpeg", kind="image")
    await intake.dispatch(facts([one, two], message_id=5, update_id="5005"))
    three = saved(inbound, "file_3---9a12.jpg", b"\xff\xd8 three", content_type="image/jpeg", kind="image")
    await intake.dispatch(facts([three], message_id=6, update_id="5006"))
    await settled(intake)
    assert [row["message_id"] for row in evidence(conn)] == [5, 5 + PART_STRIDE, 6]


# ---- #353, #364: the raw update OpenClaw keeps until the dispatch ends ----
def raw_updates(message_fields):
    """OpenClaw's raw update, as Core reads it at dispatch (host/ingress.read_update)."""
    asked = []

    async def updates(update_id):
        asked.append(update_id)
        return {"message_id": 10, "chat": {"id": MEMBER}, "from": {"id": MEMBER}, **message_fields}

    return updates, asked


async def test_a_documents_name_is_the_one_the_person_sent(ch):
    """#353: OpenClaw saves "Passport scan.pdf" as Passport_scan---<uuid>.pdf."""
    intake, conn, _, inbound, _ = ch
    intake.updates, asked = raw_updates({"document": {"file_id": "f", "file_name": "Passport scan.pdf"}})
    pdf = saved(inbound, "Passport_scan---65cdf69e.pdf", b"%PDF-1.4", content_type="application/pdf", kind="document")
    await intake.dispatch(facts([pdf]))
    await settled(intake)
    assert [row["original_name"] for row in evidence(conn)] == ["Passport scan.pdf"]
    assert asked == [5001]


@pytest.mark.parametrize("raw", [None, {"photo": [{"file_id": "f"}]}, {"document": {"file_id": "f"}}])
async def test_without_the_persons_name_the_saved_one_stays(ch, raw):
    intake, conn, _, inbound, _ = ch
    if raw is None:

        async def gone(update_id):
            return None  # completed and emptied already: Core was slow

        intake.updates = gone
    else:
        intake.updates, _ = raw_updates(raw)
    pdf = saved(inbound, "scan---65cdf69e.pdf", b"%PDF-1.4", content_type="application/pdf", kind="document")
    await intake.dispatch(facts([pdf]))
    await settled(intake)
    assert [row["original_name"] for row in evidence(conn)] == ["scan.pdf"]


async def test_a_file_over_the_servers_limit_is_answered_too_large(ch):
    """#364: OpenClaw could not take it (over 2000 MB): Core says so, as v2 did, not "unsupported"."""
    intake, conn, _, _, _ = ch
    size = 3 * 1024**3
    intake.updates, _ = raw_updates({"video": {"file_id": "f", "file_size": size, "file_name": "film.mov"}})
    assert await intake.dispatch(facts([])) is True
    await settled(intake)
    texts = [json.loads(row[0])["text"] for row in conn.execute("SELECT payload FROM outbound")]
    assert texts == [intake.gatekeeper.cfg.locale.text("too_large_local")]
    assert [(row["original_name"], row["state"]) for row in evidence(conn)] == [("film.mov", "too_large")]


@pytest.mark.parametrize("size", [None, 5 * 1024**2])
async def test_media_without_a_file_and_not_too_large_stays_unsupported(ch, size):
    intake, conn, _, _, _ = ch
    document = {"file_id": "f"} | ({} if size is None else {"file_size": size})
    intake.updates, _ = raw_updates({"document": document})
    await intake.dispatch(facts([]))
    await settled(intake)
    texts = [json.loads(row[0])["text"] for row in conn.execute("SELECT payload FROM outbound")]
    assert texts == [intake.gatekeeper.cfg.locale.text("unsupported")]


@pytest.mark.parametrize(
    "other",
    [{"message_id": 11}, {"chat": {"id": MEMBER + 1}}, {"media_group_id": "album"}],
)
async def test_a_raw_update_of_another_message_names_nothing(ch, other):
    """Review: the raw update must be the dispatched message's own, never an album's other part."""
    intake, conn, _, inbound, _ = ch
    intake.updates, _ = raw_updates({"document": {"file_id": "f", "file_name": "Other part.pdf"}} | other)
    pdf = saved(inbound, "scan---65cdf69e.pdf", b"%PDF-1.4", content_type="application/pdf", kind="document")
    await intake.dispatch(facts([pdf]))
    await settled(intake)
    assert [row["original_name"] for row in evidence(conn)] == ["scan.pdf"]


# ---- #388, #560: an album's parts, from the raw updates OpenClaw keeps until its dispatch ends ----
def raw_album(intake, *parts, group="77001"):
    """OpenClaw's rows of an album: (update id, message id, the part's own fields) each. The dispatch names one of them,
    the caption's or the first's."""
    rows = {
        update_id: {
            "message_id": message_id,
            "chat": {"id": MEMBER},
            "from": {"id": MEMBER},
            "media_group_id": group,
            **own,
        }
        for update_id, message_id, own in parts
    }

    async def updates(update_id):
        return rows.get(update_id)

    async def album(chat, wanted):
        found = [row for row in rows.values() if row["chat"]["id"] == chat and row["media_group_id"] == wanted]
        return sorted(found, key=lambda row: row["message_id"])

    intake.updates, intake.album = updates, album


def pdf_part(name, size):
    return {"document": {"file_id": "f", "file_name": name, "file_size": size}}


async def test_an_albums_documents_keep_the_names_the_person_sent(ch):
    """#388: each part's name from its own raw update, not only a single file's."""
    intake, conn, _, inbound, _ = ch
    raw_album(intake, (5001, 9, pdf_part("Passport scan.pdf", 8)), (5002, 10, pdf_part("Visa (new).pdf", 9)))
    files = [
        saved(inbound, "Passport_scan---65cdf69e.pdf", b"%PDF-1.4", content_type="application/pdf", kind="document"),
        saved(inbound, "Visa_new---65cdf69f.pdf", b"%PDF-1.4 ", content_type="application/pdf", kind="document"),
    ]
    await intake.dispatch(facts(files))
    await settled(intake)
    assert [row["original_name"] for row in evidence(conn)] == ["Passport scan.pdf", "Visa (new).pdf"]
    assert {row["media_group_id"] for row in evidence(conn)} == {"77001"}  # Telegram's own key of the album


async def test_a_part_openclaw_did_not_fetch_gives_its_name_to_no_other(ch):
    """OpenClaw leaves out a part it could not fetch: the files are matched to the parts, never counted off."""
    intake, conn, _, inbound, _ = ch
    raw_album(
        intake,
        (5001, 8, pdf_part("Lost one.pdf", 8)),
        (5002, 9, pdf_part("My scan.pdf", 999)),  # another size: the same name twice in one album
        (5003, 10, pdf_part("My  scan.pdf", 8)),
    )
    kept = saved(inbound, "My_scan---65cdf69e.pdf", b"%PDF-1.4", content_type="application/pdf", kind="document")
    await intake.dispatch(facts([kept]))
    await settled(intake)
    assert [row["original_name"] for row in evidence(conn)] == ["My  scan.pdf"]


async def test_a_name_openclaw_cut_short_is_still_the_persons(ch):
    intake, conn, _, inbound, _ = ch
    name = "Rental agreement for the flat with all of its annexes and the inventory.pdf"
    raw_album(intake, (5001, 10, pdf_part(name, 8)))
    stem = name.removesuffix(".pdf").replace(" ", "_")[:60]
    cut = saved(inbound, f"{stem}---65cdf69e.pdf", b"%PDF-1.4", content_type="application/pdf", kind="document")
    await intake.dispatch(facts([cut]))
    await settled(intake)
    assert [row["original_name"] for row in evidence(conn)] == [name]


async def test_a_later_part_of_an_album_joins_it(ch):
    """#560: OpenClaw hands a part that came late over by itself; it is the same album all the same."""
    intake, conn, _, inbound, _ = ch
    raw_album(intake, (5001, 5, {"photo": []}), (5002, 6, {"photo": []}))
    pair = [
        saved(inbound, f"file_{n}---9a1{n}.jpg", b"\xff\xd8 %d" % n, content_type="image/jpeg", kind="image")
        for n in (1, 2)
    ]
    await intake.dispatch(facts(pair, message_id=6, update_id="5001"))
    await settled(intake)
    assert {row[0] for row in conn.execute("SELECT space_id FROM evidence")} == {"shared"}
    raw_album(intake, (5003, 7, {"photo": []}))
    late = saved(inbound, "file_3---9a13.jpg", b"\xff\xd8 3", content_type="image/jpeg", kind="image")
    await intake.dispatch(facts([late], text="just for me", message_id=7, update_id="5003"))
    await settled(intake)
    assert {row[0] for row in conn.execute("SELECT space_id FROM evidence")} == {
        f"personal:{intake.gatekeeper.members[MEMBER].person_id}"
    }
    assert {row["media_group_id"] for row in evidence(conn)} == {"77001"}


async def test_an_album_in_reply_to_a_photo_keeps_only_its_own_files(ch):
    """#552: OpenClaw appends the quoted photo's copy to the album's files too."""
    intake, conn, _, inbound, _ = ch
    reply = {"photo": [], "reply_to_message": QUOTED}
    raw_album(intake, (5001, 5, reply), (5002, 6, reply))
    pair = [
        saved(inbound, f"file_{n}---9a1{n}.jpg", b"\xff\xd8 %d" % n, content_type="image/jpeg", kind="image")
        for n in (1, 2)
    ]
    await intake.dispatch(facts([*pair, quoted_photo(inbound)], message_id=6, update_id="5002"))
    await settled(intake)
    assert len(evidence(conn)) == 2
    assert not any(inbound.iterdir())  # the copy is removed, and no model sees it


async def test_an_album_in_klepas_tab_is_no_reply_and_loses_no_photo(ch):
    """Telegram marks every message of a topic as a reply to the topic itself, which has no file to leave out: with one
    of the album's rows gone from OpenClaw's, both photos stay."""
    intake, conn, _, inbound, _ = ch
    mark = {"photo": [], "message_thread_id": 77, "is_topic_message": True, "reply_to_message": {"message_id": 77}}
    raw_album(intake, (5002, 6, mark))
    pair = [
        saved(inbound, f"file_{n}---9a1{n}.jpg", b"\xff\xd8 %d" % n, content_type="image/jpeg", kind="image")
        for n in (1, 2)
    ]
    await intake.dispatch(facts(pair, message_id=6, update_id="5002", thread_id="77"))
    await settled(intake)
    assert len(evidence(conn)) == 2


async def test_a_file_given_up_leaves_no_copy_and_its_note_answers_a_real_message(ch, monkeypatch):
    """#344: a later file of an album is known by an id of Core's own, which no reply may name."""
    intake, conn, _, inbound, kept = ch
    raw_album(intake, (5001, 5, {"photo": []}), (5002, 6, {"photo": []}))
    pair = [
        saved(inbound, f"file_{n}---9a1{n}.jpg", b"\xff\xd8 %d" % n, content_type="image/jpeg", kind="image")
        for n in (1, 2)
    ]
    failing_store(intake, monkeypatch, MAX_FILE_ATTEMPTS * 2)
    await intake.dispatch(facts(pair, message_id=6, update_id="5002"))
    for _ in range(MAX_FILE_ATTEMPTS * 2 + 2):  # the second waits behind the first
        await settled(intake)
    notes = [json.loads(row[0]) for row in conn.execute("SELECT payload FROM outbound")]
    assert [note["reply_to"] for note in notes] == [6, 6]
    assert not any(kept.iterdir())


async def test_an_album_whose_raw_updates_cannot_be_read_is_still_one(ch):
    intake, conn, _, inbound, _ = ch

    async def gone(*_):
        raise OSError("the table is locked")

    intake.updates = intake.album = gone
    pair = [
        saved(inbound, f"file_{n}---9a1{n}.jpg", b"\xff\xd8 %d" % n, content_type="image/jpeg", kind="image")
        for n in (1, 2)
    ]
    await intake.dispatch(facts(pair, message_id=6))
    await settled(intake)
    assert {row["media_group_id"] for row in evidence(conn)} == {f"channel:{MEMBER}:6"}


def picture(inbound, n):
    return saved(inbound, f"file_{n}---9a1{n}.jpg", b"\xff\xd8 %d" % n, content_type="image/jpeg", kind="image")


PRIVATE = "just for me"
SENT = 1797320655  # when every file of `facts` was sent


async def sent(intake, inbound, n, message_id, *, group=None, text=ENVELOPE, seconds=0):
    """A photo in a dispatch of its own: with a group, its raw update is read; without, it is gone."""
    if group is None:
        raw_album(intake)
    else:
        raw_album(intake, (6000 + n, message_id, {"photo": []}), group=group)
    fact = facts([picture(inbound, n)], text=text, message_id=message_id, update_id=str(6000 + n))
    await intake.dispatch(fact | {"date": (SENT + seconds) * 1000})
    await settled(intake)


def spaces(conn):
    return [row[0].partition(":")[0] for row in conn.execute("SELECT space_id FROM evidence ORDER BY message_id")]


def told_left_shared(conn):
    rows = conn.execute("SELECT payload FROM outbound WHERE idempotency_key LIKE 'left_shared:%'").fetchall()
    return [json.loads(row[0]) for row in rows]


@pytest.mark.parametrize("read", [(False, False), (False, True), (True, False)])
@pytest.mark.parametrize("private", [0, 1])
async def test_a_private_caption_moves_an_album_split_over_dispatches_core_could_not_read(ch, read, private):
    """#657: Core was down, or the raw update could not be read, for one part or both; the caption is on either."""
    intake, conn, _, inbound, _ = ch
    for n in (0, 1):
        words = PRIVATE if n == private else ENVELOPE
        await sent(intake, inbound, n, 7 + n, group="77001" if read[n] else None, text=words)
    assert spaces(conn) == ["personal", "personal"]
    assert told_left_shared(conn) == []


async def test_a_private_photo_sent_at_another_time_moves_nothing_else(ch):
    intake, conn, _, inbound, _ = ch
    await sent(intake, inbound, 1, 7)
    await sent(intake, inbound, 2, 8, text=PRIVATE, seconds=5)
    assert spaces(conn) == ["shared", "personal"]
    assert told_left_shared(conn) == []


async def test_a_photo_read_as_one_alone_is_in_no_album(ch):
    intake, conn, _, inbound, _ = ch
    row = {"message_id": 7, "chat": {"id": MEMBER}, "from": {"id": MEMBER}, "photo": []}

    async def updates(_):
        return row

    intake.updates = updates
    await intake.dispatch(facts([picture(inbound, 1)], message_id=7))
    await settled(intake)
    await sent(intake, inbound, 2, 8, text=PRIVATE)
    assert spaces(conn) == ["shared", "personal"]
    assert evidence(conn)[0]["media_group_id"] is None


async def test_what_stays_shared_of_an_album_is_told_to_the_person(ch):
    """Its first part is in the documents folder already: Core cannot take it back."""
    intake, conn, _, inbound, _ = ch
    await sent(intake, inbound, 1, 7)
    conn.execute("UPDATE evidence SET copy_state = 'copied'")
    await sent(intake, inbound, 2, 8, text=PRIVATE)
    assert spaces(conn) == ["shared", "personal"]
    [told] = told_left_shared(conn)
    assert told["text"] == intake.gatekeeper.cfg.locale.text("album_left_shared").format(count=1)
    assert told["reply_to"] == 8


@pytest.mark.parametrize("order", [(1, 2, 3), (2, 1, 3), (3, 1, 2), (1, 3, 2)])
async def test_of_two_albums_sent_at_once_neither_stays_shared_for_a_guess(ch, order):
    """More than ten photos are two albums: which one the unread part is of is not known, so both go private."""
    intake, conn, _, inbound, _ = ch
    parts = {1: (10, "77001", ENVELOPE), 2: (11, None, PRIVATE), 3: (15, "77002", ENVELOPE)}
    for n in order:
        message_id, group, text = parts[n]
        await sent(intake, inbound, n, message_id, group=group, text=text)
    assert spaces(conn) == ["personal"] * 3
    assert told_left_shared(conn) == []


async def test_two_albums_telegram_named_stay_two(ch):
    intake, conn, _, inbound, _ = ch
    await sent(intake, inbound, 1, 8, group="77001", text=PRIVATE)
    await sent(intake, inbound, 2, 10, group="77002")
    assert spaces(conn) == ["personal", "shared"]


async def test_an_unread_part_goes_with_the_private_album_sent_with_it(ch):
    intake, conn, _, inbound, _ = ch
    await sent(intake, inbound, 1, 8, group="77009", text=PRIVATE)
    await sent(intake, inbound, 2, 10, group="77002")
    await sent(intake, inbound, 3, 9)
    assert conn.execute("SELECT space_id FROM evidence WHERE message_id = 9").fetchone()[0].startswith("personal:")


async def test_a_part_merged_into_a_document_the_family_has_is_told(ch):
    intake, conn, _, inbound, _ = ch
    await sent(intake, inbound, 1, 3, group="70000", seconds=-9000)
    await sent(intake, inbound, 1, 7, group="77001")
    assert intake.gatekeeper.store.merge_settled(lambda row: True)
    await sent(intake, inbound, 2, 8, group="77001", text=PRIVATE)
    [told] = told_left_shared(conn)
    assert told["text"] == intake.gatekeeper.cfg.locale.text("album_left_shared").format(count=1)


async def test_a_private_word_on_a_file_that_could_not_be_taken_still_counts(ch):
    intake, conn, _, inbound, _ = ch
    await sent(intake, inbound, 1, 7)
    raw_album(intake)
    await intake.dispatch(facts([], text=PRIVATE, message_id=8, update_id="6002") | {"date": SENT * 1000})
    assert spaces(conn) == ["personal"]


@pytest.mark.parametrize("group", [None, "77001"])
@pytest.mark.parametrize("refused_first", [False, True])
async def test_a_refused_files_private_word_counts_whatever_the_file_loop_has_kept(ch, group, refused_first):
    """The refused part is answered in its dispatch, and the files wait for the file loop: either may come first."""
    intake, conn, _, inbound, _ = ch
    rows = [(6001, 7, {"photo": []}), (6002, 8, {"sticker": {}})] if group is not None else []
    raw_album(intake, *rows, group=group)
    plain = facts([picture(inbound, 1)], message_id=7, update_id="6001") | {"date": SENT * 1000}
    refused = facts([], text=PRIVATE, message_id=8, update_id="6002") | {"date": SENT * 1000}
    for one in (refused, plain) if refused_first else (plain, refused):
        await intake.dispatch(one)
    await settled(intake)
    assert spaces(conn) == ["personal"]


async def test_a_private_word_that_comes_while_a_file_is_written_counts(ch, monkeypatch):
    intake, conn, _, inbound, _ = ch
    raw_album(intake)
    store = intake.gatekeeper.store
    write = store._write_original
    loop = asyncio.get_running_loop()

    def slowly(*args):
        refused = facts([], text=PRIVATE, message_id=8, update_id="6002") | {"date": SENT * 1000}
        asyncio.run_coroutine_threadsafe(intake.dispatch(refused), loop).result(5)
        write(*args)

    monkeypatch.setattr(store, "_write_original", slowly)
    await sent(intake, inbound, 1, 7)
    assert spaces(conn) == ["personal"]


async def test_a_private_part_that_was_lost_still_keeps_its_album_private(ch):
    intake, conn, _, inbound, kept = ch
    raw_album(intake)
    lost = facts([picture(inbound, 1)], text=PRIVATE, message_id=7, update_id="6001") | {"date": SENT * 1000}
    await intake.dispatch(lost)
    for file in kept.iterdir():
        file.unlink()
    await settled(intake)
    await sent(intake, inbound, 2, 8)
    assert spaces(conn) == ["personal"]


async def test_a_private_part_merged_into_an_older_copy_keeps_its_album_private(ch):
    intake, conn, journal, inbound, _ = ch
    await sent(intake, inbound, 1, 3, group="70000", text=PRIVATE, seconds=-9000)
    await sent(intake, inbound, 1, 7, group="77001", text=PRIVATE)
    assert intake.gatekeeper.store.merge_settled(lambda row: True)
    journal.conn.execute("DELETE FROM inbound_update")  # only the store tells it
    await sent(intake, inbound, 2, 8, group="77001")
    assert spaces(conn) == ["personal", "personal"]


async def test_a_refused_first_file_leaves_its_private_word_to_the_next(ch):
    intake, conn, _, inbound, _ = ch
    gone = {"path": str(inbound / "gone---9a19.jpg"), "content_type": "image/jpeg", "kind": "image"}
    await intake.dispatch(facts([gone, picture(inbound, 1), picture(inbound, 2)], text=PRIVATE))
    await settled(intake)
    assert spaces(conn) == ["personal", "personal"]


async def test_an_album_of_files_over_the_servers_limit_is_answered_too_large(ch):
    """#388's comment: two films over 2000 MB sent together were answered "unsupported"."""
    intake, conn, _, _, _ = ch
    size = 3 * 1024**3
    film = {"video": {"file_id": "f", "file_size": size, "file_name": "film.mov"}}
    raw_album(intake, (5001, 9, film), (5002, 10, film | {"caption": "our holiday"}))
    assert await intake.dispatch(facts([], text="our holiday", update_id="5002")) is True
    await settled(intake)
    sent = [json.loads(row[0]) for row in conn.execute("SELECT payload FROM outbound ORDER BY id")]
    assert [item["text"] for item in sent] == [intake.gatekeeper.cfg.locale.text("too_large_local")] * 2
    assert [(row["message_id"], row["state"], row["caption"]) for row in evidence(conn)] == [
        (9, "too_large", None),
        (10, "too_large", "our holiday"),
    ]
    await intake.dispatch(facts([], text="our holiday", update_id="5002"))  # again: nothing twice
    assert conn.execute("SELECT COUNT(*) FROM outbound").fetchone()[0] == 2


@pytest.mark.parametrize("reused", [False, True])  # the update id is another message's in the journal (a restore)
async def test_an_albums_files_are_kept_when_its_last_one_is_too_large(ch, reused):
    """OpenClaw hands the album over under its last part's id, which is the film's."""
    intake, conn, journal, inbound, _ = ch
    if reused:
        other = {"message_id": 3, "chat": {"id": MEMBER}, "from": {"id": MEMBER}, "date": 1, "text": "hello"}
        journal.append_batch([{"update_id": 5001, "message": other}], "2026-10-05T10:00:00Z")
        journal.mark(5001, "done")
    film = {"video": {"file_id": "f", "file_size": 3 * 1024**3, "file_name": "film.mov"}}
    raw_album(intake, (5000, 8, {"photo": []}), (5001, 9, {"photo": []}), (5002, 10, film))
    photos = [
        saved(inbound, f"file_{n}---9a1{n}.jpg", b"\xff\xd8 %d" % n, content_type="image/jpeg", kind="image")
        for n in (1, 2)
    ]
    assert await intake.dispatch(facts(photos, text="our holiday")) is True
    assert [row["state"] for row in evidence(conn)] == ["too_large"]  # the photos are kept off the dispatch
    await settled(intake)
    await intake.dispatch(facts(photos, text="our holiday"))  # again: nothing twice
    await settled(intake)
    kept = sorted((row["message_id"] % PART_STRIDE, row["state"]) for row in evidence(conn))
    assert kept == [(9, "stored"), (9, "stored"), (10, "too_large")]
    assert conn.execute("SELECT COUNT(*) FROM outbound").fetchone()[0] == 1
    assert attachment_rows(conn) == [("attachment", MEMBER, 9)]
    assert len({row[0] for row in conn.execute("SELECT media_group_id FROM evidence")}) == 1


@pytest.mark.parametrize(("film_id", "photo_ids"), [(10, (8, 9)), (8, (9, 10))])
async def test_a_late_part_already_waiting_keeps_its_own_id(ch, film_id, photo_ids):
    """The album's rows hold a part OpenClaw will hand over next: the saved files never take its place."""
    intake, conn, _, inbound, _ = ch
    film = {"video": {"file_id": "f", "file_size": 3 * 1024**3, "file_name": "film.mov"}}
    ids = [*photo_ids, 11]
    raw_album(intake, (5000, film_id, film), *((5000 + n, part, {"photo": []}) for n, part in enumerate(ids, 1)))
    photos = [
        saved(inbound, f"file_{n}---9a1{n}.jpg", b"\xff\xd8 %d" % n, content_type="image/jpeg", kind="image")
        for n in range(3)
    ]
    await intake.dispatch(facts(photos[:2], message_id=film_id))
    await intake.dispatch(facts(photos[2:], message_id=11, update_id="5003"))
    await settled(intake)
    kept = sorted((row["message_id"] % PART_STRIDE, row["state"]) for row in evidence(conn))
    assert kept == sorted([(9, "stored"), (9, "stored"), (film_id, "too_large"), (11, "stored")])
    assert list(inbound.iterdir()) == []


async def test_a_file_too_large_among_an_albums_others_is_told_and_the_others_kept(ch):
    intake, conn, _, inbound, _ = ch
    film = {"video": {"file_id": "f", "file_size": 3 * 1024**3, "file_name": "film.mov"}}
    raw_album(intake, (5001, 9, film), (5002, 10, {"photo": []}))
    photo = saved(inbound, "file_1---9a10.jpg", b"\xff\xd8", content_type="image/jpeg", kind="image")
    await intake.dispatch(facts([photo], text="just for me", update_id="5001"))
    await settled(intake)
    assert [(row["message_id"], row["state"]) for row in evidence(conn)] == [(9, "too_large"), (10, "stored")]
    assert len({row[0] for row in conn.execute("SELECT space_id FROM evidence")}) == 1  # the caption is the album's
    (payload,) = [json.loads(row[0]) for row in conn.execute("SELECT payload FROM outbound")]
    assert payload["text"] == intake.gatekeeper.cfg.locale.text("too_large_local")


# ---- #559 ----
async def test_a_part_the_store_has_already_goes_on_as_kept(ch):
    """Core stopped after the store took the file and before its batch closed: the taken file is gone, its record is
    there."""
    intake, conn, journal, inbound, _ = ch
    photo = saved(inbound, "file_1---9a10.jpg", b"\xff\xd8", content_type="image/jpeg", kind="image")
    await intake.dispatch(facts([photo]))
    await intake.process_files()
    intake.gatekeeper.batcher.cancel_all()  # the stop: the open batch is gone, its update still 'new'
    assert journal.state(5001) == "new"
    await settled(intake)
    assert journal.state(5001) == "done"
    assert len(evidence(conn)) == 1
    assert attachment_rows(conn) == [("attachment", MEMBER, 10)]
    assert conn.execute("SELECT COUNT(*) FROM outbound").fetchone()[0] == 0  # no word of a failed file


async def test_a_too_large_video_keeps_its_kind_type_and_caption(ch):
    intake, conn, _, _, _ = ch
    video = {"file_id": "f", "file_size": 3 * 1024**3, "mime_type": "video/quicktime", "file_name": "film.mov"}
    intake.updates, _ = raw_updates({"video": video, "caption": "our holiday"})
    await intake.dispatch(facts([]))
    await settled(intake)
    (row,) = evidence(conn)
    assert (row["kind"], row["mime"], row["caption"], row["state"]) == (
        "video",
        "video/quicktime",
        "our holiday",
        "too_large",
    )


# ---- #550: OpenClaw 2026.12 appends a quoted message's media to a reply's own, with no mark the plugin sees ----
QUOTED = {"message_id": 9, "from": {"id": MEMBER, "is_bot": False}, "caption": "the gas meter"}


def quoted_photo(inbound):
    """OpenClaw's copy of the photo the message replies to, appended after the message's own media."""
    return saved(inbound, "file_4---a1.jpg", b"\xff\xd8 the photo", content_type="image/jpeg", kind="image")


def runs_now(intake):
    pressed = []

    async def run_now(update_id):
        pressed.append(update_id)

    intake.pressed = run_now
    return pressed


@pytest.mark.parametrize("thread", [{}, {"message_thread_id": 9}], ids=["no thread id", "the photo's as thread id"])
async def test_a_text_in_reply_to_a_photo_is_cores_turn_and_the_quoted_file_is_kept_from_the_model(ch, thread):
    """Seen live, 2026-12-20: the owner's text in reply to a message about a photo came with that photo's file, and
    was answered as unsupported. The raw message has no file of its own: OpenClaw's turn would show the model the
    quoted picture, so Core takes the text, removes the quoted copy, and runs the person's turn itself at once; the
    journal keeps what it replies to, so the turn gets its reply chain. Nothing is stored again, no "unsupported".
    A plain reply may carry a thread id, with no topic (gatekeeper/intake.py)."""
    intake, conn, journal, inbound, _ = ch
    pressed = runs_now(intake)
    intake.updates, _ = raw_updates({"text": "a wrong nickname", "reply_to_message": QUOTED} | thread)
    assert await intake.dispatch(facts([quoted_photo(inbound)], text="a wrong nickname")) is True
    await settled(intake)
    assert evidence(conn) == []
    assert attachment_rows(conn) == [("text", MEMBER, 10)]
    assert not any(inbound.iterdir())
    assert conn.execute("SELECT COUNT(*) FROM outbound").fetchone()[0] == 0  # no "unsupported"
    assert pressed == [5001]
    message = journal.get(5001)["message"]
    assert (message["text"], message["reply_to_message"], message["core_turn"]) == ("a wrong nickname", QUOTED, True)
    assert tuple(conn.execute("SELECT forwarded, spooled_at IS NOT NULL FROM host_message").fetchone()) == (0, 1)


async def test_a_quotes_file_named_by_a_relative_path_is_the_earlier_messages_and_never_touched(ch):
    """Seen live: OpenClaw names the quoted photo by its saved path, relative, the earlier message's own file. Core
    took it, or is taking it: it stays."""
    intake, conn, _, inbound, _ = ch
    runs_now(intake)
    earlier = quoted_photo(inbound)
    intake.updates, _ = raw_updates({"text": "a wrong nickname", "reply_to_message": QUOTED})
    relative = {
        "path": f"{inbound.name}/{os.path.basename(earlier['path'])}",
        "content_type": "image/jpeg",
        "kind": "image",
    }
    assert await intake.dispatch(facts([relative], text="a wrong nickname")) is True
    assert os.path.exists(earlier["path"])
    rows = conn.execute("SELECT data FROM event_log WHERE kind = 'channel_quote_dropped'").fetchall()
    assert [json.loads(row[0]) for row in rows] == [{"files": 1, "removed": 0}]


async def test_a_forwarded_text_core_takes_is_marked_forwarded(ch):
    intake, conn, _, inbound, _ = ch
    runs_now(intake)
    origin = {"type": "user", "date": 1, "sender_user": {"id": 5, "is_bot": False}}
    intake.updates, _ = raw_updates({"text": "their words", "reply_to_message": QUOTED, "forward_origin": origin})
    assert await intake.dispatch(facts([quoted_photo(inbound)], text="their words")) is True
    assert conn.execute("SELECT forwarded FROM host_message").fetchone()[0] == 1


async def test_a_text_core_takes_while_a_file_before_it_is_read_waits_for_that_files_turn(ch):
    """#342: its words go with the file's turn, as any text's do (#550 review I1)."""
    intake, conn, _, inbound, _ = ch
    pressed = runs_now(intake)
    intake.waits_for_files = lambda row: True
    intake.updates, _ = raw_updates({"text": "a wrong nickname", "reply_to_message": QUOTED})
    assert await intake.dispatch(facts([quoted_photo(inbound)], text="a wrong nickname")) is True
    await settled(intake)
    assert pressed == []
    assert conn.execute("SELECT spooled_at IS NOT NULL FROM host_message").fetchone()[0] == 1  # the tick's, if alone


async def test_a_file_openclaw_could_not_take_in_reply_to_a_photo_is_never_the_quoted_one(ch):
    """#550 review I2: the own file is missing (too large), so the one file there is the quote's: it goes, and the
    too-large answer comes."""
    intake, conn, _, inbound, _ = ch
    runs_now(intake)
    video = {"file_id": "f", "file_size": 3 * 1024**3, "file_name": "film.mov"}
    intake.updates, _ = raw_updates({"video": video, "reply_to_message": QUOTED})
    assert await intake.dispatch(facts([quoted_photo(inbound)])) is True
    await settled(intake)
    assert not any(inbound.iterdir())
    texts = [json.loads(row[0])["text"] for row in conn.execute("SELECT payload FROM outbound")]
    assert texts == [intake.gatekeeper.cfg.locale.text("too_large_local")]
    assert [(row["original_name"], row["state"]) for row in evidence(conn)] == [("film.mov", "too_large")]


async def test_a_file_of_another_kind_than_its_own_is_the_quotes(ch):
    """#550 review I2: a voice note OpenClaw did not save, in reply to a photo: the image there is not its own."""
    intake, conn, _, inbound, _ = ch
    runs_now(intake)
    intake.updates, _ = raw_updates({"voice": {"file_id": "v", "file_size": 10}, "reply_to_message": QUOTED})
    await intake.dispatch(facts([quoted_photo(inbound)]))
    await settled(intake)
    assert evidence(conn) == []
    assert not any(inbound.iterdir())


async def test_a_reply_with_no_text_and_no_file_of_its_own_is_not_cores_turn(ch):
    """#550 review M1: a location in reply to a photo has nothing to run a turn with: unsupported, as before 1b-5."""
    intake, conn, _, inbound, _ = ch
    pressed = runs_now(intake)
    intake.updates, _ = raw_updates({"location": {"latitude": 1.0, "longitude": 2.0}, "reply_to_message": QUOTED})
    assert await intake.dispatch(facts([quoted_photo(inbound)])) is True
    await settled(intake)
    assert pressed == []
    assert evidence(conn) == []
    assert not any(inbound.iterdir())
    assert conn.execute("SELECT COUNT(*) FROM outbound").fetchone()[0] == 1  # unsupported


async def test_a_photo_in_reply_to_a_photo_keeps_only_its_own(ch):
    intake, conn, _, inbound, _ = ch
    intake.updates, _ = raw_updates({"photo": [{"file_id": "f"}], "caption": "the new one", "reply_to_message": QUOTED})
    own = saved(inbound, "file_7---b2.jpg", b"\xff\xd8 new", content_type="image/jpeg", kind="image")
    quoted = saved(inbound, "file_4---a1.jpg", b"\xff\xd8 old", content_type="image/jpeg", kind="image")
    assert await intake.dispatch(facts([own, quoted], text="the new one")) is True
    await settled(intake)
    assert [(row["kind"], row["caption"]) for row in evidence(conn)] == [("photo", "the new one")]
    assert not any(inbound.iterdir())


# ---- what a dispatch left waiting (the review of #442 PR 3b, I2) ----


def failing_store(intake, monkeypatch, times):
    """The disk refuses the first `times` saves; the retry waits no time."""
    intake.gatekeeper.retry_seconds = 0.0
    real, tries = intake.gatekeeper.store.ingest, []

    async def ingest(*args, **kwargs):
        tries.append(1)
        if len(tries) <= times:
            raise OSError(28, "no space")
        return await real(*args, **kwargs)

    monkeypatch.setattr(intake.gatekeeper.store, "ingest", ingest)


async def test_a_text_behind_a_file_that_is_tried_again_gets_its_turn(ch, monkeypatch):
    """A file's save failed and waits for its retry, so a text sent after it stays journaled: no other dispatch brings
    it. The file loop takes it once the file is kept, and marks it for the replay, as OpenClaw runs no turn on it."""
    intake, conn, journal, inbound, _ = ch
    failing_store(intake, monkeypatch, 1)
    photo = saved(inbound, "file_1---9a10.jpg", b"\xff\xd8 a photo", content_type="image/jpeg", kind="image")
    await intake.dispatch(facts([photo]))
    await settled(intake)  # the save fails
    text = facts([], text="what is on it?", message_id=11, update_id="5002") | {"media": None, "files": None}
    assert await intake.dispatch(text) is True
    assert journal.state(5002) == "new"  # nothing of the chat overtakes the file
    await settled(intake)
    assert [row["state"] for row in evidence(conn)] == ["stored"]
    await settled(intake)
    assert journal.state(5002) == "done"
    row = conn.execute("SELECT * FROM host_message WHERE kind = 'text'").fetchone()
    assert (row["message_id"], row["spooled_at"]) == (11, NOW)
    assert not [u for u, _ in journal.pending()]


async def test_the_file_loop_leaves_an_update_no_retry_holds_to_its_dispatch(ch):
    intake, _, journal, _, _ = ch
    text = facts([], text="hello", message_id=11, update_id="5002") | {"media": None, "files": None}
    journal.append_batch([intake._update(5002, MEMBER, MEMBER, 11, "hello", text)], "t")
    await settled(intake)
    assert journal.state(5002) == "new"


async def test_a_text_left_new_by_a_stop_or_a_hold_is_the_replays_after_settle(ch):
    """The hold said that it will be answered: no run of OpenClaw's ever brings it (Core polled it itself)."""
    intake, conn, journal, _, _ = ch
    text = facts([], text="hello", message_id=11, update_id="5002") | {"media": None, "files": None}
    journal.append_batch([intake._update(5002, MEMBER, MEMBER, 11, "hello", text)], "t")
    await intake.settle()
    assert journal.state(5002) == "done"
    assert conn.execute("SELECT spooled_at FROM host_message WHERE kind = 'text'").fetchone()[0] == NOW


async def test_a_text_never_overtakes_one_that_still_waits_behind_a_file(ch, monkeypatch):
    """The file is kept, but the text after it waits for the file loop's pass; a newer one goes behind."""
    intake, conn, _journal, inbound, _ = ch
    failing_store(intake, monkeypatch, 1)
    photo = saved(inbound, "file_1---9a10.jpg", b"\xff\xd8 a photo", content_type="image/jpeg", kind="image")
    await intake.dispatch(facts([photo]))
    await settled(intake)  # the save fails
    none = {"media": None, "files": None}
    await intake.dispatch(facts([], text="first", message_id=11, update_id="5002") | none)
    await intake.gatekeeper.process_taken()  # the file is kept, and nothing took the text yet
    assert await intake.dispatch(facts([], text="second", message_id=12, update_id="5003") | none) is True
    await settled(intake)
    rows = conn.execute("SELECT message_id FROM host_message WHERE kind = 'text' ORDER BY id").fetchall()
    assert [row[0] for row in rows] == [11, 12]
    assert intake.gatekeeper.waiting() == []


async def test_an_inline_bots_text_is_kept_as_one_and_is_no_word_of_theirs(ch):
    """#786: "Remind X to pay", which a bot wrote for them, sets no reminder for X alone. Which bot is not kept."""
    intake, conn, _, inbound, _ = ch
    runs_now(intake)
    bot = {"id": 5, "is_bot": True, "username": "some_bot"}
    intake.updates, _ = raw_updates({"text": "Remind Owner to pay", "reply_to_message": QUOTED, "via_bot": bot})
    assert await intake.dispatch(facts([quoted_photo(inbound)], text="Remind Owner to pay")) is True
    [(chat, message, update)] = conn.execute(
        "SELECT chat_id, message_id, source_update_id FROM host_message"
    ).fetchall()
    assert intake.journal.get(update)["message"]["via_bot"] is True
    own = OwnMessages(conn, intake.journal)
    assert own.text(chat, message, MEMBER) == "Remind Owner to pay"
    assert own.text(chat, message, MEMBER, strict=True) is None


async def test_an_inline_bots_plain_text_is_no_word_of_theirs(ch):
    """The usual way in: OpenClaw runs the turn, Core reads Telegram's copy at the dispatch."""
    intake, conn, _, _, _ = ch
    bot = {"id": 5, "is_bot": True, "username": "some_bot"}
    intake.updates, _ = raw_updates({"text": "Remind Owner to pay", "via_bot": bot})
    await intake.dispatch(facts([], text="Remind Owner to pay") | {"media": False})
    [(chat, message)] = conn.execute("SELECT chat_id, message_id FROM host_message").fetchall()
    own = OwnMessages(conn, intake.journal)
    assert own.text(chat, message, MEMBER) == "Remind Owner to pay"
    assert own.text(chat, message, MEMBER, strict=True) is None
