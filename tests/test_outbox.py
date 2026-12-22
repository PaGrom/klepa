import functools
import json

import pytest

from helpers import OWNER
from klepa_core import db
from klepa_core.events import EventLog
from klepa_core.gatekeeper.outbox import Outbox, tell_failed_original


@pytest.fixture
def outbox_factory(tmp_path):
    def make(api, clock=None):
        conn = db.connect(tmp_path / "core.db")
        db.migrate(conn)
        kwargs = {"clock": clock} if clock else {}
        return Outbox(conn, api, EventLog(conn), **kwargs)

    return make


def state(outbox, key):
    return outbox.conn.execute(
        "SELECT state, attempts, telegram_message_id FROM outbound WHERE idempotency_key=?", (key,)
    ).fetchone()


async def test_confirmed_with_message_id_and_idempotent_key(fake_tg, api, outbox_factory):
    outbox = outbox_factory(api)
    assert outbox.enqueue_text("k1", OWNER, "📄 got it", reply_to=3)
    assert not outbox.enqueue_text("k1", OWNER, "📄 got it", reply_to=3)
    assert await outbox.send_due() == 1
    row = state(outbox, "k1")
    assert row["state"] == "CONFIRMED"
    assert row["telegram_message_id"] == fake_tg.sent[-1]["message"]["message_id"]
    assert len(fake_tg.sent) == 1


async def test_not_sent_waits_and_retries(fake_tg, api, outbox_factory):
    now = [1000.0]
    outbox = outbox_factory(api, clock=lambda: now[0])
    outbox.enqueue_text("k2", OWNER, "x")
    await fake_tg.stop()
    await outbox.send_due()
    assert state(outbox, "k2")["state"] == "RETRY_WAIT"
    assert await outbox.send_due() == 0  # not due yet
    await fake_tg.start()  # same port
    now[0] += 1000
    assert await outbox.send_due() == 1
    assert state(outbox, "k2")["state"] == "CONFIRMED"


async def test_429_waits_retry_after(fake_tg, api, outbox_factory):
    now = [1000.0]
    outbox = outbox_factory(api, clock=lambda: now[0])
    outbox.enqueue_text("k3", OWNER, "x")
    fake_tg.fail("sendMessage", status=429, description="Too Many Requests", retry_after=30)
    await outbox.send_due()
    assert state(outbox, "k3")["state"] == "RETRY_WAIT"
    now[0] += 10
    assert await outbox.send_due() == 0
    now[0] += 25
    assert await outbox.send_due() == 1


async def test_ambiguous_becomes_unknown_and_is_not_retried(fake_tg, api, outbox_factory):
    outbox = outbox_factory(api)
    outbox.enqueue_text("k4", OWNER, "x")
    fake_tg.fail("sendMessage", drop=True)
    await outbox.send_due()
    assert state(outbox, "k4")["state"] == "UNKNOWN"
    await outbox.send_due()
    assert fake_tg.calls.count("sendMessage") == 1


async def test_bad_request_fails(fake_tg, api, outbox_factory):
    outbox = outbox_factory(api)
    outbox.enqueue_text("k5", OWNER, "x")
    fake_tg.fail("sendMessage", status=400, description="Bad Request: chat not found")
    await outbox.send_due()
    assert state(outbox, "k5")["state"] == "FAILED"


def test_recover_marks_sending_unknown(outbox_factory):
    outbox = outbox_factory(api=None)
    outbox.enqueue_text("k6", OWNER, "x")
    outbox.conn.execute("UPDATE outbound SET state='SENDING'")
    assert outbox.recover() == 1
    assert state(outbox, "k6")["state"] == "UNKNOWN"


async def test_each_bot_sends_only_its_own_messages(fake_tg, api, outbox_factory):
    family = outbox_factory(api)
    service = Outbox(family.conn, api, EventLog(family.conn), bot="service")
    markup = {"inline_keyboard": [[{"text": "Status", "callback_data": "x"}]]}
    family.enqueue_text("f1", OWNER, "family text")
    service.enqueue_text("s1", OWNER, "service text", reply_markup=markup)
    assert await service.send_due() == 1
    assert [item["params"]["text"] for item in fake_tg.sent] == ["service text"]
    assert fake_tg.sent[0]["params"]["reply_markup"] == markup
    assert service.message_id("s1") == fake_tg.sent[0]["message"]["message_id"]
    assert service.message_id("missing") is None
    assert await family.send_due() == 1
    assert [item["params"]["text"] for item in fake_tg.sent] == ["service text", "family text"]
    assert service.events.kinds().count("service_sent") == 1  # every service send is logged, family sends are not


def document(path, data, name="Διαβατήριο scan.pdf"):
    import hashlib

    return {
        "path": str(path),
        "sha256": hashlib.sha256(data).hexdigest(),
        "size": len(data),
        "mime": "application/pdf",
        "name": name,
    }


async def test_an_original_goes_out_as_its_stored_bytes_with_its_name(fake_tg, api, outbox_factory, tmp_path):
    original = tmp_path / "x.pdf"
    original.write_bytes(b"%PDF original")
    outbox = outbox_factory(api)
    assert outbox.enqueue_document("original:r:1", OWNER, document(original, b"%PDF original"))
    assert await outbox.send_due() == 1
    [sent] = fake_tg.documents
    assert (sent["name"], sent["data"], int(sent["params"]["chat_id"])) == (
        "Διαβατήριο scan.pdf",
        b"%PDF original",
        OWNER,
    )
    assert state(outbox, "original:r:1")["state"] == "CONFIRMED"


async def test_a_file_changed_after_it_was_stored_is_never_sent(fake_tg, api, outbox_factory, tmp_path):
    """Spec 6.5 and scenario 46: the bytes are read once and checked against the record; another file at the same
    path is refused, never sent."""
    original = tmp_path / "x.pdf"
    original.write_bytes(b"%PDF a swapped file")
    outbox = outbox_factory(api)
    outbox.enqueue_document("original:r:1", OWNER, document(original, b"%PDF original"))
    assert await outbox.send_due() == 0
    assert fake_tg.documents == []
    assert state(outbox, "original:r:1")["state"] == "FAILED"


async def test_a_send_that_breaks_fails_alone_and_the_outbox_goes_on(fake_tg, api, outbox_factory, tmp_path):
    """A name that cannot go into a request, here with a line break, fails that send only: one row never stops
    Core, which would leave it UNKNOWN after the restart and stop again at the next request for it."""
    original = tmp_path / "x.pdf"
    original.write_bytes(b"%PDF original")
    outbox = outbox_factory(api)
    outbox.enqueue_document("original:r:1", OWNER, document(original, b"%PDF original", name="line\nbreak.pdf"))
    outbox.enqueue_text("k", OWNER, "after it")
    assert await outbox.send_due() == 1
    assert state(outbox, "original:r:1")["state"] == "FAILED"
    assert [item["params"]["text"] for item in fake_tg.sent] == ["after it"]
    assert "outbound_failed" in outbox.events.kinds()


async def test_the_person_hears_when_their_original_could_not_be_sent(fake_tg, api, outbox_factory, tmp_path):
    """The model has already said the file is on its way; a send that ends FAILED is told to the person, once, in
    Core's words."""
    original = tmp_path / "x.pdf"
    original.write_bytes(b"%PDF a swapped file")
    outbox = outbox_factory(api)
    outbox.on_failed = functools.partial(tell_failed_original, outbox, "could not send {name}")
    outbox.enqueue_document("original:r:1", OWNER, document(original, b"%PDF original"))
    outbox.enqueue_text("k", OWNER, "a text")
    fake_tg.fail("sendMessage", status=400, description="Bad Request: chat not found")
    await outbox.send_due()
    assert state(outbox, "k")["state"] == "FAILED"  # Core's own text that failed is not told
    notices = outbox.conn.execute("SELECT idempotency_key, chat_id, payload FROM outbound WHERE state='PENDING'")
    assert [(row["idempotency_key"], row["chat_id"], json.loads(row["payload"])["text"]) for row in notices] == [
        ("failed:original:r:1", OWNER, "could not send <code>Διαβατήριο scan.pdf</code>")
    ]


# ---- edits of Core's own messages (stage 2b-2) ---------------------------------------------------------------------


async def test_an_edit_rewrites_cores_message_and_drops_its_buttons(fake_tg, api, outbox_factory):
    outbox = outbox_factory(api)
    assert outbox.enqueue_edit("edit:1", OWNER, 777, "🎧 listened") is True
    assert outbox.enqueue_edit("edit:1", OWNER, 777, "🎧 listened") is False  # the same key twice is one edit
    await outbox.send_due()
    assert fake_tg.edited == [
        {"chat_id": OWNER, "message_id": 777, "text": "🎧 listened", "link_preview_options": {"is_disabled": True}}
    ]  # no reply_markup: Telegram drops the buttons
    assert tuple(state(outbox, "edit:1")) == ("CONFIRMED", 1, 777)


async def test_an_edit_that_changes_nothing_is_done_and_one_telegram_refuses_fails(fake_tg, api, outbox_factory):
    outbox = outbox_factory(api)
    fake_tg.fail("editMessageText", status=400, description="Bad Request: message is not modified")
    fake_tg.fail("editMessageText", status=400, description="Bad Request: message can't be edited")
    outbox.enqueue_edit("edit:same", OWNER, 777, "x")
    outbox.enqueue_edit("edit:old", OWNER, 778, "x")
    await outbox.send_due()
    assert state(outbox, "edit:same")["state"] == "CONFIRMED"
    assert state(outbox, "edit:old")["state"] == "FAILED"  # never retried, never blocks what comes after


async def test_a_send_that_has_not_left_may_be_withdrawn(fake_tg, api, outbox_factory):
    outbox = outbox_factory(api)
    outbox.enqueue_text("interim", OWNER, "🎧 listening…")
    assert outbox.state("interim") == "PENDING"
    assert outbox.withdraw("interim") is True
    await outbox.send_due()
    assert fake_tg.sent == []
    assert outbox.state("interim") == "FAILED"
    assert outbox.withdraw("interim") is False  # only what has not left
    assert outbox.state("missing") is None


async def test_a_picture_core_drew_goes_out_as_those_bytes_or_not_at_all(fake_tg, api, outbox_factory, tmp_path):
    """A draft's sheet: read once and checked against what Core drew, like an original (scenario 46)."""
    sheet, swapped = tmp_path / "sheet.jpg", tmp_path / "swapped.jpg"
    sheet.write_bytes(b"\xff\xd8 the sheet")
    swapped.write_bytes(b"\xff\xd8 another picture")
    picture = {
        key: value for key, value in document(sheet, b"\xff\xd8 the sheet").items() if key in ("path", "sha256", "size")
    }
    markup = {"inline_keyboard": [[{"text": "Done", "callback_data": "abc"}]]}
    outbox = outbox_factory(api)
    assert outbox.enqueue_photo("sheet:1", OWNER, picture, "pages: 2", reply_to=9, reply_markup=markup)
    assert outbox.enqueue_photo("sheet:2", OWNER, picture | {"path": str(swapped)}, "pages: 2")
    await outbox.send_due()
    [sent] = fake_tg.photos
    assert (sent["data"], sent["params"]["caption"], sent["markup"]) == (b"\xff\xd8 the sheet", "pages: 2", markup)
    assert json.loads(sent["params"]["reply_parameters"])["message_id"] == 9
    assert state(outbox, "sheet:1")["state"] == "CONFIRMED"
    assert outbox.message_id("sheet:1") == sent["message"]["message_id"]
    assert state(outbox, "sheet:2")["state"] == "FAILED"


async def test_buttons_come_off_cores_message_even_when_they_were_gone_already(fake_tg, api, outbox_factory):
    outbox = outbox_factory(api)
    fake_tg.fail("editMessageReplyMarkup", status=400, description="Bad Request: message is not modified")
    outbox.enqueue_unbutton("unbutton:1", OWNER, 500)
    outbox.enqueue_unbutton("unbutton:2", OWNER, 501)
    await outbox.send_due()
    assert fake_tg.unbuttoned == [{"chat_id": OWNER, "message_id": 501}]
    assert (state(outbox, "unbutton:1")["state"], state(outbox, "unbutton:2")["state"]) == ("CONFIRMED", "CONFIRMED")


async def test_a_document_core_made_goes_out_with_its_caption(fake_tg, api, outbox_factory, tmp_path):
    made = tmp_path / "document.pdf"
    made.write_bytes(b"%PDF made")
    outbox = outbox_factory(api)
    outbox.enqueue_document("pdf:1", OWNER, document(made, b"%PDF made", "Document.pdf") | {"caption": "pages: 2"})
    await outbox.send_due()
    [sent] = fake_tg.documents
    assert (sent["name"], sent["params"]["caption"]) == ("Document.pdf", "pages: 2")


async def test_an_edit_may_keep_its_buttons(fake_tg, api, outbox_factory):
    """A background reading's progress keeps its Cancel button (2026-12-01)."""
    outbox = outbox_factory(api)
    markup = {"inline_keyboard": [[{"text": "Cancel", "callback_data": "x" * 32}]]}
    assert outbox.enqueue_edit("edit:2", OWNER, 777, "📄 reading: 3 of 27 pages…", reply_markup=markup) is True
    await outbox.send_due()
    assert fake_tg.edited == [
        {
            "chat_id": OWNER,
            "message_id": 777,
            "text": "📄 reading: 3 of 27 pages…",
            "link_preview_options": {"is_disabled": True},
            "reply_markup": markup,
        }
    ]


async def test_a_restarted_send_loop_resolves_a_send_it_left_in_flight(outbox_factory):
    """Stage 1b's deferred minor: keep_running restarts the service outbox after an unexpected error; a row the failed
    loop left SENDING is UNKNOWN then, as after a crash, never stuck."""
    import asyncio

    outbox = outbox_factory(api=None)
    outbox.enqueue_text("k7", OWNER, "x")
    outbox.conn.execute("UPDATE outbound SET state='SENDING'")
    stop = asyncio.Event()
    stop.set()
    await outbox.run(stop)
    assert state(outbox, "k7")["state"] == "UNKNOWN"


async def test_a_file_name_in_cores_notice_is_never_a_link(fake_tg, api, outbox_factory):
    """The final review of 2a's deferred minor: Telegram links a name such as evil.com/x.pdf in plain text; the notice
    goes as HTML with the name, escaped, in a code span."""
    outbox = outbox_factory(api)
    tell_failed_original(outbox, "could not send {name}", "original:r:2", OWNER, {"name": "evil.com/<b>x</b>.pdf"})
    await outbox.send_due()
    params = fake_tg.sent[-1]["params"]
    assert params["parse_mode"] == "HTML"
    assert params["text"] == "could not send <code>evil.com/&lt;b&gt;x&lt;/b&gt;.pdf</code>"


async def test_the_send_loop_stops_at_once_when_asked(api, outbox_factory):
    """#71: the loop waited out its one-second nap before it saw the stop, so every Core stop took a second."""
    import asyncio

    outbox = outbox_factory(api)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.call_later(0.05, stop.set)
    started = loop.time()
    await outbox.run(stop)
    assert loop.time() - started < 0.5


async def test_buttons_can_be_replaced_rather_than_taken_off(fake_tg, api, outbox_factory):
    """Quick answers (the owner, 2026-12-04): the pressed answer stays in sight, its buttons disabled."""
    outbox = outbox_factory(api)
    markup = {"inline_keyboard": [[{"text": "✓ Yes", "disabled": {}, "style": "success"}]]}
    outbox.enqueue_unbutton("answered:1", OWNER, 500, reply_markup=markup)
    await outbox.send_due()
    [sent] = fake_tg.unbuttoned
    assert (sent["message_id"], sent["reply_markup"]) == (500, markup)


# ---- an original sent by its file id (the owner, 2026-12-05) ------------------------------------------------------
BY_ID = {"method": "sendDocument", "field": "document", "file_id": "BQACAgIAAx0"}


async def test_an_original_goes_by_its_file_id_without_an_upload(fake_tg, api, outbox_factory, tmp_path):
    original = tmp_path / "x.pdf"
    original.write_bytes(b"%PDF original")
    outbox = outbox_factory(api)
    outbox.enqueue_document("original:r:1", OWNER, document(original, b"%PDF original") | {"by_id": BY_ID}, reply_to=7)
    assert await outbox.send_due() == 1
    [sent] = fake_tg.by_id
    assert (sent["method"], sent["params"]["document"], int(sent["params"]["chat_id"])) == (
        "sendDocument",
        "BQACAgIAAx0",
        OWNER,
    )
    assert sent["params"]["reply_parameters"] == {"message_id": 7, "allow_sending_without_reply": True}
    assert fake_tg.documents == []
    assert state(outbox, "original:r:1")["state"] == "CONFIRMED"


async def test_an_id_telegram_refuses_falls_back_to_the_upload(fake_tg, api, outbox_factory, tmp_path):
    original = tmp_path / "x.mp4"
    original.write_bytes(b"video bytes")
    outbox = outbox_factory(api)
    by_id = {"method": "sendVideo", "field": "video", "file_id": "DQACAgIAAx0"}
    outbox.enqueue_document("original:r:1", OWNER, document(original, b"video bytes") | {"by_id": by_id})
    fake_tg.fail("sendVideo", status=400, description="Bad Request: wrong file identifier/HTTP URL specified")
    assert await outbox.send_due() == 1
    [sent] = fake_tg.documents
    assert sent["data"] == b"video bytes"
    assert state(outbox, "original:r:1")["state"] == "CONFIRMED"


async def test_a_good_id_needs_no_file_on_disk(fake_tg, api, outbox_factory, tmp_path):
    outbox = outbox_factory(api)
    outbox.enqueue_document("original:r:1", OWNER, document(tmp_path / "gone.pdf", b"%PDF") | {"by_id": BY_ID})
    assert await outbox.send_due() == 1
    assert len(fake_tg.by_id) == 1
    assert state(outbox, "original:r:1")["state"] == "CONFIRMED"


async def test_an_upload_remembers_its_file_id(fake_tg, api, outbox_factory, tmp_path):
    from helpers import record

    original = tmp_path / "x.pdf"
    original.write_bytes(b"%PDF original")
    outbox = outbox_factory(api)
    outbox.conn.execute("PRAGMA foreign_keys = OFF")  # the record alone, no members seeded here
    record(outbox.conn, "ev-1", chat_id=OWNER, message_id=5)
    outbox.enqueue_document("original:r:1", OWNER, document(original, b"%PDF original") | {"evidence_id": "ev-1"})
    assert await outbox.send_due() == 1
    sent_id = fake_tg.documents[0]["message"]["document"]["file_id"]
    assert outbox.conn.execute("SELECT sent_file_id FROM evidence WHERE id = 'ev-1'").fetchone()[0] == sent_id


async def test_a_by_id_send_whose_tab_is_gone_twice_uploads_nothing(fake_tg, api, outbox_factory, tmp_path):
    """#229: the id is good, the tab is not; an upload would go into the same tab, with two more sends."""
    original = tmp_path / "x.pdf"
    original.write_bytes(b"%PDF original")
    outbox = outbox_factory(api)
    outbox.enqueue_document("original:r:1", OWNER, document(original, b"%PDF original") | {"by_id": BY_ID})
    fake_tg.fail("sendDocument", status=400, description="Bad Request: message thread not found")
    await outbox.send_due()
    assert fake_tg.documents == []
    assert state(outbox, "original:r:1")["state"] == "FAILED"


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        ({"drop": True}, "UNKNOWN"),
        ({"status": 429, "retry_after": 5, "description": "Too Many Requests"}, "RETRY_WAIT"),
    ],
)
async def test_a_by_id_send_that_may_have_left_is_never_followed_by_an_upload(
    fake_tg, api, outbox_factory, tmp_path, failure, expected
):
    """The final review: only Telegram's clear no (400) leads to the upload; anything else may have been delivered."""
    original = tmp_path / "x.pdf"
    original.write_bytes(b"%PDF original")
    outbox = outbox_factory(api)
    outbox.enqueue_document("original:r:1", OWNER, document(original, b"%PDF original") | {"by_id": BY_ID})
    fake_tg.fail("sendDocument", **failure)
    await outbox.send_due()
    assert state(outbox, "original:r:1")["state"] == expected
    assert fake_tg.documents == []


async def test_a_by_id_send_to_a_chat_that_blocked_the_bot_uploads_nothing(fake_tg, api, outbox_factory, tmp_path):
    original = tmp_path / "x.pdf"
    original.write_bytes(b"%PDF original")
    outbox = outbox_factory(api)
    outbox.enqueue_document("original:r:1", OWNER, document(original, b"%PDF original") | {"by_id": BY_ID})
    fake_tg.fail("sendDocument", status=403, description="Forbidden: bot was blocked by the user")
    await outbox.send_due()
    assert fake_tg.documents == []
    assert state(outbox, "original:r:1")["state"] == "FAILED"


async def test_a_file_never_downloaded_whose_id_is_refused_is_told_not_uploaded(fake_tg, api, outbox_factory):
    outbox = outbox_factory(api)
    told = []
    outbox.on_failed = lambda key, chat, payload: told.append(key)
    payload = {"path": "", "sha256": None, "size": None, "mime": "application/zip", "name": "photos.zip"}
    outbox.enqueue_document("original:r:1", OWNER, payload | {"by_id": BY_ID})
    fake_tg.fail("sendDocument", status=400, description="Bad Request: wrong file identifier")
    await outbox.send_due()
    assert state(outbox, "original:r:1")["state"] == "FAILED"
    assert fake_tg.documents == []
    assert told == ["original:r:1"]


async def test_an_original_over_the_upload_limit_is_never_read_or_uploaded(
    fake_tg, api, outbox_factory, tmp_path, monkeypatch
):
    """The final review: a 2 GB original goes by its id only; an upload would read it whole and Telegram refuse it."""
    outbox = outbox_factory(api)
    told = []
    outbox.on_failed = lambda key, chat, payload: told.append(key)
    payload = {"path": str(tmp_path / "big.zip"), "sha256": "a" * 64, "size": 60 * 1024 * 1024,
               "mime": "application/zip", "name": "big.zip"}  # fmt: skip
    from klepa_core.gatekeeper import outbox as outbox_module

    read = []
    monkeypatch.setattr(outbox_module, "_checked", lambda payload, method: read.append(payload) or b"")
    outbox.enqueue_document("original:r:1", OWNER, payload)
    await outbox.send_due()
    assert state(outbox, "original:r:1")["state"] == "FAILED"
    assert read == []
    assert fake_tg.documents == []
    assert told == ["original:r:1"]


BLOCKED = "Forbidden: bot was blocked by the user"


@pytest.fixture
def seeded_outbox(make_config, tmp_path):
    def make(api):
        cfg = make_config()
        conn = db.connect(cfg.core_db_path)
        db.migrate(conn)
        db.seed(conn, cfg)
        outbox = Outbox(conn, api, EventLog(conn))
        outbox.told_blocked = []
        outbox.on_blocked = outbox.told_blocked.append
        return outbox

    return make


def kinds(conn, kind):
    return conn.execute("SELECT COUNT(*) FROM event_log WHERE kind = ?", (kind,)).fetchone()[0]


async def test_a_member_who_blocked_the_bot_is_recorded_and_told_once(fake_tg, api, seeded_outbox):
    """Fenced delivery closed (2026-12-06): a 403 in a member's own chat is a blocked bot, not a silent failure."""
    from helpers import MEMBER
    from klepa_core.blocked import blocked_people

    outbox = seeded_outbox(api)
    outbox.enqueue_text("r1", MEMBER, "vitamins")
    outbox.enqueue_text("r2", MEMBER, "bread")
    fake_tg.fail("sendMessage", status=403, description=BLOCKED, times=2)
    await outbox.send_due()
    rows = outbox.conn.execute("SELECT state, last_error, attempts FROM outbound ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [("FAILED", "blocked", 1), ("FAILED", "blocked", 1)]
    assert blocked_people(outbox.conn) == ["member"]
    assert outbox.told_blocked == ["member"]
    assert kinds(outbox.conn, "member_blocked_bot") == 1


async def test_a_send_that_goes_through_clears_the_block(fake_tg, api, seeded_outbox):
    """An unblock in Telegram's settings sends no message: the next send that goes through notices it."""
    from helpers import MEMBER
    from klepa_core.blocked import blocked_people

    outbox = seeded_outbox(api)
    outbox.enqueue_text("r1", MEMBER, "vitamins")
    fake_tg.fail("sendMessage", status=403, description=BLOCKED)
    await outbox.send_due()
    outbox.enqueue_text("r2", MEMBER, "bread")
    await outbox.send_due()
    assert state(outbox, "r2")["state"] == "CONFIRMED"
    assert blocked_people(outbox.conn) == []
    assert kinds(outbox.conn, "member_unblocked_bot") == 1
    assert outbox.told_blocked == ["member"]


async def test_a_403_in_a_chat_of_no_member_is_an_ordinary_failure(fake_tg, api, seeded_outbox):
    from klepa_core.blocked import blocked_people

    outbox = seeded_outbox(api)
    outbox.enqueue_text("g1", -100123, "to a group")
    fake_tg.fail("sendMessage", status=403, description="Forbidden: bot was kicked from the group chat")
    await outbox.send_due()
    assert state(outbox, "g1")["state"] == "FAILED"
    assert blocked_people(outbox.conn) == []
    assert outbox.told_blocked == []


# ---- one way to retire buttons, for every kind (#183) -------------------------------------------------------------
def mixed(outbox):
    """A message with two kinds of Core's buttons: a workflow card's and quick answers, as the model's answer carries
    them."""
    keyboard = [[{"text": "✅ Turn on", "callback_data": "on"}, {"text": "✖️ No", "callback_data": "no"}],
                [{"text": "Yes", "callback_data": "yes"}, {"text": "Later", "callback_data": "later"}]]  # fmt: skip
    outbox.enqueue_text("host:mixed", OWNER, "answer", reply_markup={"inline_keyboard": keyboard})
    outbox.conn.execute("UPDATE outbound SET telegram_message_id = 700 WHERE idempotency_key = 'host:mixed'")
    for data in ("on", "no", "yes", "later"):
        outbox.conn.execute(
            "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, 9e9)",
            (data, data, OWNER, "host:mixed"),
        )


def spend(outbox, *ids):
    marks = ",".join("?" * len(ids))
    outbox.conn.execute(f"UPDATE button_action SET used_at = 'x' WHERE id IN ({marks})", ids)


def last_markup(outbox):
    row = outbox.conn.execute(
        "SELECT payload FROM outbound WHERE method = 'editMessageReplyMarkup' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return json.loads(row[0])["reply_markup"]["inline_keyboard"]


GREY_ON = {"text": "✓ Turn on", "disabled": {}, "style": "success"}
GREY_NO = {"text": "✖️ No", "disabled": {}}


def test_a_press_greys_its_kind_and_leaves_the_others_live(outbox_factory):
    outbox = outbox_factory(None)
    mixed(outbox)
    spend(outbox, "on", "no")
    assert outbox.retire_buttons("host:mixed", OWNER, "on")
    assert last_markup(outbox) == [[GREY_ON, GREY_NO], [{"text": "Yes", "callback_data": "yes"},
                                                         {"text": "Later", "callback_data": "later"}]]  # fmt: skip


def test_a_later_retire_keeps_an_earlier_tick(outbox_factory):
    """The review of #183, I1: two kinds on one message, each retired in turn; the last edit keeps both."""
    outbox = outbox_factory(None)
    mixed(outbox)
    spend(outbox, "on", "no")
    outbox.retire_buttons("host:mixed", OWNER, "on")
    spend(outbox, "yes", "later")
    outbox.retire_buttons("host:mixed", OWNER)  # the person wrote instead: answers grey, none ticked
    assert last_markup(outbox) == [[GREY_ON, GREY_NO], [{"text": "Yes", "disabled": {}},
                                                         {"text": "Later", "disabled": {}}]]  # fmt: skip


def test_another_persons_press_is_marked_with_their_name(outbox_factory):
    outbox = outbox_factory(None)
    mixed(outbox)
    spend(outbox, "yes", "later")
    outbox.retire_buttons("host:mixed", OWNER, "yes", mark="Member")
    assert last_markup(outbox)[1] == [{"text": "✓ Member", "disabled": {}, "style": "success"},
                                      {"text": "Later", "disabled": {}}]  # fmt: skip


def test_two_retires_without_a_tick_both_go_out(outbox_factory):
    """The review of #183, M1: the person writes instead of answering, then a workflow press finds nothing to do."""
    outbox = outbox_factory(None)
    mixed(outbox)
    spend(outbox, "yes", "later")
    assert outbox.retire_buttons("host:mixed", OWNER)
    spend(outbox, "on", "no")
    assert outbox.retire_buttons("host:mixed", OWNER)
    assert last_markup(outbox) == [[{"text": "✅ Turn on", "disabled": {}}, GREY_NO],
                                   [{"text": "Yes", "disabled": {}}, {"text": "Later", "disabled": {}}]]  # fmt: skip


def test_a_message_without_its_keyboard_kept_is_left_as_it_is(outbox_factory):
    """The review of #183: a host answer sent before the upgrade, or restored from a snapshot, kept no keyboard; an
    empty one would take every button away."""
    outbox = outbox_factory(None)
    outbox.enqueue_text("host:old", OWNER, "answer")
    outbox.conn.execute(
        "UPDATE outbound SET payload = '{}', telegram_message_id = 701 WHERE idempotency_key = 'host:old'"
    )
    outbox.conn.execute(
        "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at, used_at) "
        "VALUES ('a', 'answer:Yes', ?, 'host:old', 9e9, 'x')",
        (OWNER,),
    )
    assert not outbox.retire_buttons("host:old", OWNER, "a")
    assert (
        outbox.conn.execute("SELECT COUNT(*) FROM outbound WHERE method = 'editMessageReplyMarkup'").fetchone()[0] == 0
    )
