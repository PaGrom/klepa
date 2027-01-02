"""While a file is read (spec 6.1 items 4-6, the owner's choices of 2026-10-18): Core's interim answer after two
seconds, its edit when the reading ends, and cancel by button or by word."""

import dataclasses
import json
import re

import pytest

from helpers import MEMBER, OWNER, Clock, host_peers, issue_waiting, job_of, record, told
from klepa_core.buttons import DOUBLE_TAP_SECONDS, button_id, callback_data
from klepa_core.events import EventLog
from klepa_core.gatekeeper.attachments import Attachments
from klepa_core.gatekeeper.intake import Classified
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.host.queue import HostQueue
from klepa_core.locale import load_locale
from klepa_core.processing.jobs import Jobs


@pytest.fixture
def setup(core_db):
    cfg, conn, journal = core_db
    clock = Clock()
    events = EventLog(conn)
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers(), clock=clock)
    outbox = Outbox(conn, None, events, clock=clock)
    jobs = Jobs(conn, events, clock=clock)
    stopped = []
    attachments = Attachments(
        conn, queue, outbox, cfg.locale, events, jobs=jobs, stop_reading=stopped.extend, clock=clock
    )
    return attachments, queue, conn, clock, stopped


def batch(queue, conn, record_id="ev1", *, chat_id=OWNER, message_id=10, kind="voice", reader="voice", state="running"):
    record(conn, record_id, chat_id=chat_id, message_id=message_id, kind=kind)
    job_of(conn, record_id, reader, state)
    return queue.enqueue_attachment(chat_id, [(message_id, message_id, record_id)])


def outbound(conn, key):
    row = conn.execute("SELECT * FROM outbound WHERE idempotency_key=?", (key,)).fetchone()
    return None if row is None else (row["method"], row["state"], json.loads(row["payload"]))


def confirm(conn, key, telegram_message_id):
    """Telegram took the send and gave it this id."""
    conn.execute(
        "UPDATE outbound SET state='CONFIRMED', telegram_message_id=? WHERE idempotency_key=?",
        (telegram_message_id, key),
    )


def press_of(conn, key, telegram_message_id, *, chat_id=OWNER, index=0):
    markup = outbound(conn, key)[2]["reply_markup"]
    data = button_id(markup["inline_keyboard"][index][0]["callback_data"])  # as intake reads it
    return Classified(
        "press", chat_id=chat_id, from_id=chat_id, message_id=telegram_message_id, callback_id="cb", data=data
    )


def test_a_reading_that_ends_within_two_seconds_gets_no_interim_answer(setup):
    attachments, queue, conn, clock, *_ = setup
    message = batch(queue, conn)
    conn.execute("UPDATE job SET state='done', pages=0")
    clock.advance(3)
    attachments.tick()
    assert outbound(conn, f"interim:{message}") is None


def test_a_longer_reading_gets_listening_with_a_cancel_button_as_a_reply_to_the_file(setup):
    attachments, queue, conn, clock, *_ = setup
    message = batch(queue, conn)
    attachments.tick()
    assert outbound(conn, f"interim:{message}") is None  # not yet: two seconds first
    clock.advance(2.5)
    attachments.tick()
    method, state, payload = outbound(conn, f"interim:{message}")
    assert (method, state, payload["text"], payload["reply_to"]) == ("sendMessage", "PENDING", "🎧 listening…", 10)
    [[button]] = payload["reply_markup"]["inline_keyboard"]
    assert button["text"] == "Cancel"
    assert re.fullmatch(r"klepa:[0-9a-f]{32}", button["callback_data"])  # 128 random bits, in Klepa's namespace
    action = conn.execute(
        "SELECT action, chat_id FROM button_action WHERE id=?", (button_id(button["callback_data"]),)
    ).fetchone()
    assert (action["action"], action["chat_id"]) == (f"cancel:{message}", OWNER)
    attachments.tick()
    assert conn.execute("SELECT COUNT(*) FROM outbound").fetchone()[0] == 1  # once


def test_a_document_gets_reading(setup):
    attachments, queue, conn, clock, *_ = setup
    message = batch(queue, conn, kind="file", reader="pdf")
    clock.advance(2.5)
    attachments.tick()
    assert outbound(conn, f"interim:{message}")[2]["text"] == "📄 reading…"


@pytest.mark.parametrize(
    ("end", "said"), [("done", "🎧 listened"), ("failed", "I couldn't read it. The file is saved.")]
)
def test_when_the_reading_ends_core_edits_its_answer_and_the_button_goes(setup, end, said):
    attachments, queue, conn, clock, *_ = setup
    message = batch(queue, conn)
    clock.advance(2.5)
    attachments.tick()
    confirm(conn, f"interim:{message}", 777)
    conn.execute("UPDATE job SET state=?", (end,))
    attachments.tick()
    method, _, payload = outbound(conn, f"interim_edit:{message}")
    assert (method, payload) == ("editMessageText", {"text": said, "message_id": 777})
    assert conn.execute("SELECT used_at FROM button_action").fetchone()[0] is not None  # a late press is refused
    attachments.tick()
    assert conn.execute("SELECT COUNT(*) FROM outbound").fetchone()[0] == 2  # one edit


async def test_cancel_by_the_button_stops_the_reading_and_the_file_never_reaches_the_host(setup):
    attachments, queue, conn, clock, stopped = setup
    message = batch(queue, conn)
    running = conn.execute("SELECT id FROM job").fetchone()[0]
    clock.advance(2.5)
    attachments.tick()
    confirm(conn, f"interim:{message}", 777)
    await attachments.press(press_of(conn, f"interim:{message}", 777))
    assert told(conn) == []
    assert stopped == [running]  # the worker kills its reader
    assert conn.execute("SELECT state FROM job").fetchone()[0] == "cancelled"
    assert issue_waiting(queue) == []
    attachments.tick()
    assert outbound(conn, f"interim_edit:{message}")[2]["text"] == "Cancelled. The file is saved."


@pytest.mark.parametrize(
    "problem", ["other_chat", "used", "expired", "other_message", "unknown", "unknown_prefixed", "prefix_only"]
)
async def test_a_press_that_is_not_good_cancels_nothing_and_says_so(setup, problem):
    attachments, queue, conn, clock, stopped = setup
    message = batch(queue, conn)
    clock.advance(2.5)
    attachments.tick()
    confirm(conn, f"interim:{message}", 777)
    press = press_of(conn, f"interim:{message}", 777)
    if problem == "other_chat":
        press = Classified("press", chat_id=MEMBER, message_id=777, callback_id="cb", data=press.data)
    elif problem == "used":
        conn.execute("UPDATE button_action SET used_at='t'")
    elif problem == "expired":
        clock.advance(25 * 3600)
    elif problem == "other_message":
        press = Classified("press", chat_id=OWNER, message_id=778, callback_id="cb", data=press.data)
    elif problem == "unknown":
        press = Classified("press", chat_id=OWNER, message_id=777, callback_id="cb", data="f" * 32)
    else:  # Klepa's namespace with no such row, or nothing after it (#273), as intake reads it
        wire = "klepa:" + "0" * 32 if problem == "unknown_prefixed" else "klepa:"
        press = Classified("press", chat_id=OWNER, message_id=777, callback_id="cb", data=button_id(wire))
    await attachments.press(press)
    assert told(conn) == ["This button no longer works."]
    assert stopped == []
    assert conn.execute("SELECT state FROM job").fetchone()[0] == "running"


def test_the_word_cancels_the_one_file_being_read_and_core_answers_it(setup):
    attachments, queue, conn, _, stopped = setup
    batch(queue, conn)
    assert attachments.cancel_word(OWNER, 11, "  **Cancel!** ") is True  # bold, as OpenClaw writes it
    assert stopped == [conn.execute("SELECT id FROM job").fetchone()[0]]
    method, _, payload = outbound(conn, f"cancelled:{OWNER}:11")
    # stage 2b-2's deferred minor: the answer names the file, as a file read already may reach the model after it
    assert (method, payload["text"], payload["reply_to"]) == (
        "sendMessage",
        "Cancelled: 🎧 voice message. The file is saved.",
        11,
    )


def held_text(queue, conn, message_id, text, *, forwarded=False, chat_id=OWNER):
    """A text kept for its sender's file, as the channel intake leaves it."""
    message = {"message_id": message_id, "date": 1, "chat": {"id": chat_id}, "from": {"id": chat_id}, "text": text}
    queue.journal.append_batch([{"update_id": message_id, "message": message}], "t")
    queue.enqueue(message_id, chat_id, message_id, chat_id, 1, forwarded=forwarded)
    conn.execute("UPDATE host_message SET spooled_at = 1 WHERE message_id = ?", (message_id,))


def test_a_cancel_word_that_came_before_its_files_batch_was_made_still_cancels(setup):
    """#562: within a second of the voice note it found nothing being read yet, and was held for the file's turn."""
    attachments, queue, conn, _, stopped = setup
    held_text(queue, conn, 11, "Cancel!")
    attachments.tick()
    assert conn.execute("SELECT kind FROM host_message WHERE message_id = 11").fetchone()[0] == "text"  # no file yet
    voice = batch(queue, conn)
    attachments.tick()
    attachments.tick()
    assert len(stopped) == 1
    assert conn.execute("SELECT cancelled_at FROM host_message WHERE id = ?", (voice,)).fetchone()[0] is not None
    word = conn.execute("SELECT kind, answered_at FROM host_message WHERE message_id = 11").fetchone()
    assert (word["kind"], word["answered_at"] is not None) == ("word", True)  # never the model's
    assert outbound(conn, f"cancelled:{OWNER}:11")[2]["reply_to"] == 11


@pytest.mark.parametrize("why", ["another's words", "more words", "sent before the file", "the file is read"])
def test_a_held_text_that_cancels_nothing_stays_the_persons(setup, why):
    attachments, queue, conn, _, stopped = setup
    message_id = 9 if why == "sent before the file" else 11
    held_text(queue, conn, message_id, "Cancel the dentist" if why == "more words" else "Cancel",
              forwarded=why == "another's words")  # fmt: skip
    batch(queue, conn, state="done" if why == "the file is read" else "running")
    attachments.tick()
    assert stopped == []
    assert conn.execute("SELECT kind FROM host_message WHERE message_id = ?", (message_id,)).fetchone()[0] == "text"


def test_a_held_cancel_word_leaves_a_batch_with_a_file_sent_after_it(setup):
    """Both files came within the batcher's two seconds, the word between them: the second may well be the right one."""
    attachments, queue, conn, _, stopped = setup
    held_text(queue, conn, 11, "Cancel")
    for index, message_id in enumerate((10, 12)):
        record(conn, f"ev{index}", chat_id=OWNER, message_id=message_id, kind="voice")
        job_of(conn, f"ev{index}", "voice", "running")
    queue.enqueue_attachment(OWNER, [(10, 10, "ev0"), (12, 12, "ev1")])
    attachments.tick()
    assert stopped == []
    assert conn.execute("SELECT kind FROM host_message WHERE message_id = 11").fetchone()[0] == "text"


def test_a_cancel_word_waits_for_a_file_whose_batch_is_not_made_yet(setup):
    """An older file is still read: the word more likely means the one just sent, so Core asks once it knows both."""
    attachments, queue, conn, _, stopped = setup
    batch(queue, conn, "ev1")
    coming = [True]
    attachments.coming = lambda chat, message_id, thread: coming[0]
    assert attachments.cancel_word(OWNER, 13, "Cancel") is False
    held_text(queue, conn, 13, "Cancel")
    attachments.tick()
    assert stopped == []
    batch(queue, conn, "ev2", message_id=12)
    coming[0] = False
    attachments.tick()
    assert stopped == []
    assert outbound(conn, f"cancel_which:{OWNER}:13") is not None


def test_two_held_cancel_words_each_end_their_own_file(setup):
    attachments, queue, conn, _, stopped = setup
    held_text(queue, conn, 11, "Cancel")
    held_text(queue, conn, 13, "Cancel")
    batch(queue, conn, "ev1")
    batch(queue, conn, "ev2", message_id=12)
    attachments.tick()
    assert len(stopped) == 2
    assert outbound(conn, f"cancel_which:{OWNER}:13") is None


def test_a_held_cancel_word_after_two_files_asks_which(setup):
    attachments, queue, conn, _, stopped = setup
    held_text(queue, conn, 13, "Cancel")
    batch(queue, conn, "ev1")
    batch(queue, conn, "ev2", message_id=12)
    attachments.tick()
    attachments.tick()
    assert stopped == []
    assert outbound(conn, f"cancel_which:{OWNER}:13") is not None
    assert conn.execute("SELECT kind FROM host_message WHERE message_id = 13").fetchone()[0] == "word"


def test_a_cancel_word_right_after_a_file_that_is_read_already_is_the_persons(setup):
    """#201: the batch still waits a moment for words sent after the file, but nothing of it is being read."""
    attachments, queue, conn, _, _ = setup
    queue.burst_seconds = 1.0
    row_id = batch(queue, conn, state="done")
    assert attachments.pending(OWNER) == []
    assert attachments.cancel_word(OWNER, 11, "Cancel!") is False
    assert conn.execute("SELECT cancelled_at FROM host_message WHERE id = ?", (row_id,)).fetchone()[0] is None


def test_the_word_cancels_the_file_being_read_though_another_was_just_read(setup):
    attachments, queue, conn, _, stopped = setup
    queue.burst_seconds = 1.0
    batch(queue, conn, "ev1", state="done")
    batch(queue, conn, "ev2", message_id=12)
    assert attachments.cancel_word(OWNER, 13, "Cancel!") is True  # never "which one?"
    assert len(stopped) == 1


def test_a_batch_that_only_waits_for_words_gets_no_interim_answer(setup):
    attachments, queue, conn, clock, _ = setup
    queue.burst_seconds = 60.0
    message = batch(queue, conn, state="done")
    clock.advance(2.5)
    attachments.tick()
    assert outbound(conn, f"interim:{message}") is None


def test_an_interim_answer_ends_with_the_reading_though_the_batch_waits_for_words(setup):
    attachments, queue, conn, clock, _ = setup
    queue.burst_seconds = 60.0
    message = batch(queue, conn)
    clock.advance(2.5)
    attachments.tick()
    confirm(conn, f"interim:{message}", 777)
    conn.execute("UPDATE job SET state='done'")
    attachments.tick()
    assert outbound(conn, f"interim_edit:{message}")[2]["text"] == "🎧 listened"


def test_the_word_is_the_persons_when_nothing_is_read_or_it_says_more(setup):
    attachments, queue, conn, *_ = setup
    assert attachments.cancel_word(OWNER, 11, "cancel") is False
    batch(queue, conn)
    assert attachments.cancel_word(OWNER, 12, "cancel my insurance") is False
    assert attachments.cancel_word(MEMBER, 13, "cancel") is False  # another chat's files are not this chat's
    assert conn.execute("SELECT state FROM job").fetchone()[0] == "running"


async def test_with_several_files_being_read_the_word_asks_which(setup):
    attachments, queue, conn, _, _ = setup
    assert told(conn) == []
    first = batch(queue, conn)
    second = batch(queue, conn, "ev2", message_id=11, kind="file", reader="pdf")
    conn.execute("UPDATE evidence SET original_name='report.pdf' WHERE id='ev2'")
    assert attachments.cancel_word(OWNER, 12, "cancel") is True
    _, _, payload = outbound(conn, f"cancel_which:{OWNER}:12")
    datas = [row[0]["callback_data"] for row in payload["reply_markup"]["inline_keyboard"]]
    assert all(re.fullmatch(r"klepa:[0-9a-f]{32}", data) for data in datas)  # Klepa's namespace (#274)
    labels = [row[0]["text"] for row in payload["reply_markup"]["inline_keyboard"]]
    assert (payload["text"], labels) == ("What should I cancel?", ["🎧 voice message", "📄 report.pdf", "All"])
    confirm(conn, f"cancel_which:{OWNER}:12", 900)
    await attachments.press(press_of(conn, f"cancel_which:{OWNER}:12", 900, index=2))
    states = {row[0] for row in conn.execute("SELECT state FROM job")}
    assert states == {"cancelled"}
    assert conn.execute("SELECT COUNT(*) FROM host_message WHERE cancelled_at IS NOT NULL").fetchone()[0] == 2
    assert outbound(conn, f"edit:cancel_which:{OWNER}:12")[2] == {
        "text": "Cancelled. The file is saved.",
        "message_id": 900,
    }
    assert (first, second) != (None, None)


def test_an_interim_answer_that_never_left_is_withdrawn_and_a_cancel_is_still_told(setup):
    attachments, queue, conn, clock, *_ = setup
    message = batch(queue, conn)
    clock.advance(2.5)
    attachments.tick()  # PENDING: Telegram has not taken it yet
    assert attachments.cancel_word(OWNER, 11, "cancel") is True
    attachments.tick()
    assert outbound(conn, f"interim:{message}")[1] == "FAILED"  # it never leaves now
    assert outbound(conn, f"cancelled:{message}")[2]["text"] == "Cancelled. The file is saved."


def two_files(queue, conn, second_reader="voice"):
    """One batch of a voice note and a second file, both being read."""
    record(conn, "ev1", chat_id=OWNER, message_id=10, kind="voice")
    job_of(conn, "ev1", "voice", "running")
    record(conn, "ev2", chat_id=OWNER, message_id=11, kind="voice" if second_reader == "voice" else "file")
    job_of(conn, "ev2", second_reader, "running")
    return queue.enqueue_attachment(OWNER, [(10, 10, "ev1"), (11, 11, "ev2")])


@pytest.mark.parametrize(
    ("second", "said"),
    [
        ("cancelled", "I couldn't read it. The file is saved."),  # ended by Core's stop, not by the person
        ("queued", "I'll read it later. The file is saved."),  # its reader waits for what the owner installs
    ],
)
def test_the_edit_says_listened_only_when_every_file_was_read(setup, second, said):
    """Review 1's M3: one file read and one not is not "listened"."""
    attachments, queue, conn, clock, *_ = setup
    message = two_files(queue, conn, "pdf")
    clock.advance(2.5)
    attachments.tick()
    confirm(conn, f"interim:{message}", 777)
    conn.execute("UPDATE job SET state='done', pages=0 WHERE evidence_id='ev1'")
    conn.execute("UPDATE job SET state=? WHERE evidence_id='ev2'", (second,))
    queue.readable = lambda: frozenset({"voice"})  # the PDF reader is missing now
    attachments.tick()
    assert outbound(conn, f"interim_edit:{message}")[2]["text"] == said


def test_every_interim_answer_whose_reading_ended_is_edited_in_one_tick(setup):
    attachments, queue, conn, clock, *_ = setup
    first = batch(queue, conn)
    second = batch(queue, conn, "ev2", chat_id=MEMBER, message_id=20)
    clock.advance(2.5)
    attachments.tick()
    confirm(conn, f"interim:{first}", 777)
    confirm(conn, f"interim:{second}", 778)
    conn.execute("UPDATE job SET state='done', pages=0")
    attachments.tick()
    assert outbound(conn, f"interim_edit:{first}") is not None
    assert outbound(conn, f"interim_edit:{second}") is not None


def test_the_tick_finds_its_messages_by_index_however_many_core_keeps(setup):
    """Review 1's M10: the tick runs twice a second; it never reads every message Core ever kept."""
    attachments, *_ = setup
    conn = attachments.conn
    statements = []
    conn.set_trace_callback(statements.append)
    attachments.tick()
    conn.set_trace_callback(None)
    selects = [statement for statement in statements if statement.lstrip().upper().startswith("SELECT")]
    assert len(selects) == 3  # what is due, what is shown, and a batch a held cancel word may be for (#562)
    for statement in selects:
        plan = " ".join(str(row[3]) for row in conn.execute("EXPLAIN QUERY PLAN " + statement))
        assert "INDEX host_message_" in plan, plan


def test_a_cancel_after_an_interim_answer_whose_fate_is_unknown_is_still_told(setup):
    """Review 1's M5: Core cannot edit a message it does not know arrived; a reply says the cancel was taken."""
    attachments, queue, conn, clock, *_ = setup
    message = batch(queue, conn)
    clock.advance(2.5)
    attachments.tick()
    conn.execute("UPDATE outbound SET state='UNKNOWN' WHERE idempotency_key=?", (f"interim:{message}",))
    assert attachments.cancel_word(OWNER, 11, "cancel") is True
    attachments.tick()
    assert outbound(conn, f"cancelled:{message}")[2]["text"] == "Cancelled. The file is saved."


async def test_the_button_of_an_interim_answer_whose_fate_is_unknown_still_cancels(setup):
    """Review 1's M5: Telegram's id for the message was never learnt, yet the button on it is the person's."""
    attachments, queue, conn, clock, _ = setup
    message = batch(queue, conn)
    clock.advance(2.5)
    attachments.tick()
    conn.execute("UPDATE outbound SET state='UNKNOWN' WHERE idempotency_key=?", (f"interim:{message}",))
    await attachments.press(press_of(conn, f"interim:{message}", 777))
    assert told(conn) == []
    assert conn.execute("SELECT state FROM job").fetchone()[0] == "cancelled"


async def test_a_press_after_the_batch_reached_the_host_cancels_nothing_and_says_so(setup):
    attachments, queue, conn, clock, stopped = setup
    message = batch(queue, conn)
    clock.advance(2.5)
    attachments.tick()
    confirm(conn, f"interim:{message}", 777)
    conn.execute("UPDATE job SET state='done', pages=0")
    assert len(issue_waiting(queue)) == 1  # given to the host before the press came
    await attachments.press(press_of(conn, f"interim:{message}", 777))
    assert told(conn) == ["This button no longer works."]
    assert stopped == []
    assert conn.execute("SELECT cancelled_at FROM host_message WHERE id=?", (message,)).fetchone()[0] is None


def test_the_word_replayed_after_a_crash_is_still_cores_and_answered_once(setup):
    """Review 1's M6: Core took the word, then stopped before the journal marked it; it comes again."""
    attachments, queue, conn, *_ = setup
    batch(queue, conn)
    assert attachments.cancel_word(OWNER, 11, "cancel") is True
    assert attachments.cancel_word(OWNER, 11, "cancel") is True  # not the person's to the model now
    assert [row[0] for row in conn.execute("SELECT idempotency_key FROM outbound")] == [f"cancelled:{OWNER}:11"]


def test_a_cancel_word_of_any_language_klepa_speaks_counts(setup):
    """Review 1's M6: the installation speaks English; a member writes in another of Klepa's languages."""
    attachments, queue, conn, *_ = setup
    batch(queue, conn)
    assert attachments.cancel_word(OWNER, 11, load_locale("ru").cancel_words[0]) is True
    assert conn.execute("SELECT state FROM job").fetchone()[0] == "cancelled"


def test_the_edit_never_says_read_when_a_file_of_the_batch_has_no_reader(setup):
    """The final review's M4: a scan and a ZIP; the scan was read, but the ZIP is not read at all."""
    attachments, queue, conn, clock, *_ = setup
    record(conn, "ev1", chat_id=OWNER, message_id=10, kind="file", name="scan.pdf")
    job_of(conn, "ev1", "pdf", "running")
    record(conn, "ev2", chat_id=OWNER, message_id=11, kind="file", name="photos.zip")  # no reader: no job
    message = queue.enqueue_attachment(OWNER, [(10, 10, "ev1"), (11, 11, "ev2")])
    clock.advance(2.5)
    attachments.tick()
    confirm(conn, f"interim:{message}", 777)
    conn.execute("UPDATE job SET state='done', pages=0")
    attachments.tick()
    assert outbound(conn, f"interim_edit:{message}")[2]["text"] == "I couldn't read it. The file is saved."


async def test_a_button_of_a_drafts_old_sheet_no_longer_works(setup):
    """The sheets of drafts Core sent before 2026-10-27 keep their buttons on the person's screen."""
    attachments, _, conn, clock, _ = setup
    attachments.outbox.enqueue_text("draft_sheet:1:1", OWNER, "a sheet")
    confirm(conn, "draft_sheet:1:1", 500)
    conn.execute(
        "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, ?)",
        ("b" * 32, "draft_done:1:1", OWNER, "draft_sheet:1:1", clock() + 60),
    )
    press = Classified("press", chat_id=OWNER, from_id=OWNER, message_id=500, callback_id="cb", data="b" * 32)
    await attachments.press(press)
    assert told(conn) == ["This button no longer works."]


async def test_cancelling_a_batch_cancels_its_readings_and_none_is_queued_after(setup):
    """Final review I5: a photo cancelled after its picture was drawn never goes to the provider."""
    from klepa_core.host.reader import Reader

    attachments, queue, conn, clock, _ = setup
    message = batch(queue, conn, "ph1", kind="photo", reader="image", state="done")
    batch(queue, conn, "ph2", message_id=11, kind="photo", reader="image", state="done")
    conn.execute(
        "INSERT INTO reading(evidence_id, page, space_id, state, queued_at) VALUES ('ph1', 1, 'shared', 'queued', 0)"
    )
    assert attachments.cancel(message) is True
    assert conn.execute("SELECT state FROM reading WHERE evidence_id = 'ph1'").fetchone()[0] == "cancelled"
    reader = Reader(conn, queue, None, None, None, EventLog(conn), album_quiet=60.0, clock=clock)
    reader.backfill()
    queued = {row[0] for row in conn.execute("SELECT evidence_id FROM reading WHERE state = 'queued'")}
    assert queued == {"ph2"}  # the other batch, not cancelled, is read


# ---- background reading (2026-12-01): the interim answer follows a batch's readings ---------------------------------
@pytest.fixture
def bg(setup, core_db):
    """Attachments where a reader reads photos and scanned pages in the background (stage 2c-2)."""
    cfg, conn, _ = core_db
    _, queue, conn, clock, stopped = setup
    events = EventLog(conn)
    attachments = Attachments(
        conn,
        queue,
        Outbox(conn, None, events, clock=clock),
        cfg.locale,
        events,
        jobs=Jobs(conn, events, clock=clock),
        stop_reading=stopped.extend,
        background=True,
        clock=clock,
    )
    return attachments, queue, conn, clock


def scan(queue, conn, pages, record_id="ev1", *, message_id=10):
    """A PDF whose job is done and whose `pages` scanned pages wait for the reader."""
    record(conn, record_id, chat_id=OWNER, message_id=message_id, kind="file", name="scan.pdf")
    job_of(conn, record_id, "pdf", "done")
    conn.executemany(
        "INSERT INTO scan_page(evidence_id, page) VALUES (?, ?)", [(record_id, n) for n in range(1, pages + 1)]
    )
    queue_readings(conn, [(record_id, n) for n in range(1, pages + 1)])
    return queue.enqueue_attachment(OWNER, [(message_id, message_id, record_id)])


def photos(queue, conn, count, *, first=10, readings=True):
    """An album of photos, drawn, each waiting for the reader."""
    items = []
    for n in range(count):
        record_id = f"ph{first + n}"
        record(conn, record_id, chat_id=OWNER, message_id=first + n, kind="photo")
        job_of(conn, record_id, "image", "done")
        items.append((first + n, first + n, record_id))
        if readings:
            queue_readings(conn, [(record_id, 1)])
    return queue.enqueue_attachment(OWNER, items)


def queue_readings(conn, units):
    conn.executemany(
        "INSERT INTO reading(evidence_id, page, space_id, state, queued_at) VALUES (?, ?, 'shared', 'queued', 0)",
        units,
    )


def read(conn, record_id, pages, state="done"):
    conn.executemany(
        "UPDATE reading SET state=? WHERE evidence_id=? AND page=?", [(state, record_id, n) for n in pages]
    )


def hand_off(queue):
    """The host takes the batch (getUpdates)."""
    assert issue_waiting(queue)


def edits(conn, message):
    rows = conn.execute(
        "SELECT payload FROM outbound WHERE idempotency_key LIKE ? ORDER BY id", (f"interim_%:{message}%",)
    ).fetchall()
    return [json.loads(row[0]) for row in rows]


def test_a_scan_with_many_pages_left_shows_progress_at_the_hand_off(bg):
    attachments, queue, conn, _ = bg
    message = scan(queue, conn, 27)
    hand_off(queue)
    attachments.tick()
    method, _, payload = outbound(conn, f"interim:{message}")
    assert (method, payload["text"], payload["reply_to"]) == ("sendMessage", "📄 reading: 0 of 27 pages…", 10)
    assert payload["reply_markup"]["inline_keyboard"][0][0]["text"] == "Cancel"


def test_two_pages_or_a_single_photo_show_nothing_even_waiting_behind_another_file(bg):
    attachments, queue, conn, clock = bg
    long = scan(queue, conn, 27)
    hand_off(queue)
    attachments.tick()
    assert outbound(conn, f"interim:{long}") is not None
    two = scan(queue, conn, 2, "ev2", message_id=20)
    hand_off(queue)
    one = photos(queue, conn, 1, first=30)
    hand_off(queue)
    clock.advance(600)  # the reader is still on the long scan
    attachments.tick()
    assert outbound(conn, f"interim:{two}") is None
    assert outbound(conn, f"interim:{one}") is None  # the model saw the photo itself: nothing to wait for


def test_a_page_with_a_text_layer_counts_as_read_only_once_the_reader_left_it(bg):
    attachments, queue, conn, clock = bg
    record(conn, "ev1", chat_id=OWNER, message_id=10, kind="file", name="scan.pdf")
    job_of(conn, "ev1", "pdf", "done")
    conn.executemany("INSERT INTO scan_page(evidence_id, page) VALUES (?, ?)", [("ev1", n) for n in range(1, 28)])
    conn.executemany(
        "INSERT INTO evidence_text(evidence_id, page, text, extractor, created_at) VALUES ('ev1', ?, 'x', 'pdf', 0)",
        [(7,), (8,)],
    )
    queue_readings(conn, [("ev1", n) for n in range(1, 28) if n not in (7, 8)])
    message = queue.enqueue_attachment(OWNER, [(10, 10, "ev1")])
    hand_off(queue)
    attachments.tick()
    assert outbound(conn, f"interim:{message}")[2]["text"] == "📄 reading: 0 of 27 pages…"
    confirm(conn, f"interim:{message}", 777)
    queue_readings(conn, [("ev1", 7), ("ev1", 8)])  # the reader takes the thin text layers too
    clock.advance(15)
    attachments.tick()
    assert edits(conn, message) == []  # nothing read yet: the count never goes back
    read(conn, "ev1", range(1, 28))
    attachments.tick()
    assert outbound(conn, f"interim_edit:{message}")[2]["text"] == "📄 read 27 pages"


def test_progress_is_edited_at_most_every_fifteen_seconds_and_keeps_cancel(bg):
    attachments, queue, conn, clock = bg
    message = scan(queue, conn, 27)
    hand_off(queue)
    attachments.tick()
    confirm(conn, f"interim:{message}", 777)
    markup = outbound(conn, f"interim:{message}")[2]["reply_markup"]
    clock.advance(5)
    read(conn, "ev1", [1, 2, 3])
    attachments.tick()
    assert edits(conn, message) == []
    clock.advance(10)
    attachments.tick()
    assert edits(conn, message) == [{"text": "📄 reading: 3 of 27 pages…", "message_id": 777, "reply_markup": markup}]
    clock.advance(30)
    attachments.tick()
    assert len(edits(conn, message)) == 1  # nothing new read: no edit


@pytest.mark.parametrize(
    ("failed", "said"),
    [(0, "📄 read 27 pages"), (2, "📄 read 25 of 27 pages; 2 I couldn't read. The file is saved.")],
)
def test_the_end_says_how_many_were_read(bg, failed, said):
    attachments, queue, conn, clock = bg
    message = scan(queue, conn, 27)
    hand_off(queue)
    attachments.tick()
    confirm(conn, f"interim:{message}", 777)
    read(conn, "ev1", range(1, 28 - failed))
    read(conn, "ev1", range(28 - failed, 28), "failed")
    clock.advance(1)
    attachments.tick()
    assert outbound(conn, f"interim_edit:{message}")[2] == {"text": said, "message_id": 777}
    state = conn.execute("SELECT interim_state FROM host_message WHERE id=?", (message,)).fetchone()[0]
    assert state == ("partly" if failed else "read")


def test_an_album_counts_photos(bg):
    attachments, queue, conn, _ = bg
    message = photos(queue, conn, 6)
    hand_off(queue)
    attachments.tick()
    assert outbound(conn, f"interim:{message}")[2]["text"] == "📄 reading: 0 of 6 photos…"
    confirm(conn, f"interim:{message}", 777)
    for n in range(10, 16):
        read(conn, f"ph{n}", [1])
    attachments.tick()
    assert outbound(conn, f"interim_edit:{message}")[2]["text"] == "📄 read 6 photos"


def test_the_mark_shows_at_the_hand_off_or_not_at_all(bg):
    """A batch handed off a minute ago gets no mark: the reader's backfill of old ones, or readings queued again by a
    restart (#99: a batch whose readings failed fast got a late mark after a restart)."""
    attachments, queue, conn, clock = bg
    late = scan(queue, conn, 27)
    hand_off(queue)
    clock.advance(61)
    attachments.tick()
    assert outbound(conn, f"interim:{late}") is None
    failed = photos(queue, conn, 3, first=20)
    hand_off(queue)
    for n in range(20, 23):
        read(conn, f"ph{n}", [1], "failed")
    attachments.tick()
    assert outbound(conn, f"interim:{failed}") is None  # nothing left to read at the hand-off
    conn.execute("UPDATE reading SET state = 'queued' WHERE state = 'failed'")  # Reader.recover() after a restart
    clock.advance(61)
    attachments.tick()
    assert outbound(conn, f"interim:{failed}") is None


def test_a_stop_a_crash_cut_short_still_ends_as_stopped(bg):
    """#99: Cancel stopped the readings, and Core crashed before it edited the mark; the next tick says it stopped."""
    attachments, queue, conn, _clock = bg
    message = scan(queue, conn, 27)
    hand_off(queue)
    attachments.tick()
    confirm(conn, f"interim:{message}", 777)
    read(conn, "ev1", range(1, 11))

    def crash(*_):
        raise RuntimeError("kill -9")

    attachments._edit = crash
    with pytest.raises(RuntimeError):
        attachments.stop_reading_of(message)
    del attachments._edit
    attachments.tick()
    assert outbound(conn, f"interim_edit:{message}")[2]["text"] == "Stopped: read 10 of 27 pages. The file is saved."


def test_a_mark_the_person_deleted_gets_no_more_progress_edits(bg):
    """#99: Telegram refuses an edit of a deleted message (400); later counts are not sent."""
    attachments, queue, conn, clock = bg
    message = scan(queue, conn, 27)
    hand_off(queue)
    attachments.tick()
    confirm(conn, f"interim:{message}", 777)
    read(conn, "ev1", [1])
    clock.advance(15)
    attachments.tick()
    conn.execute(
        "UPDATE outbound SET state = 'FAILED', last_error = '400' WHERE idempotency_key = ?",
        (f"interim_progress:{message}:1",),
    )
    read(conn, "ev1", [2, 3])
    clock.advance(15)
    attachments.tick()
    assert [edit["text"] for edit in edits(conn, message)] == ["📄 reading: 1 of 27 pages…"]


def test_a_reading_answer_shown_before_the_hand_off_counts_after_it(bg):
    """#99 test gap: the batch's jobs ran over two seconds, so "reading…" showed; after the hand-off the same message
    counts the scanned pages and ends with how many were read."""
    attachments, queue, conn, clock = bg
    record(conn, "ev1", chat_id=OWNER, message_id=10, kind="file", name="scan.pdf")
    job_of(conn, "ev1", "pdf", "running")
    message = queue.enqueue_attachment(OWNER, [(10, 10, "ev1")])
    clock.advance(2.5)
    attachments.tick()
    assert outbound(conn, f"interim:{message}")[2]["text"] == "📄 reading…"
    confirm(conn, f"interim:{message}", 777)
    conn.execute("UPDATE job SET state = 'done' WHERE evidence_id = 'ev1'")
    conn.executemany("INSERT INTO scan_page(evidence_id, page) VALUES ('ev1', ?)", [(n,) for n in range(1, 28)])
    queue_readings(conn, [("ev1", n) for n in range(1, 28)])
    hand_off(queue)
    attachments.tick()
    read(conn, "ev1", range(1, 6))
    clock.advance(15)
    attachments.tick()
    assert [edit["text"] for edit in edits(conn, message)][-1] == "📄 reading: 5 of 27 pages…"
    read(conn, "ev1", range(6, 28))
    attachments.tick()
    assert outbound(conn, f"interim_edit:{message}")[2]["text"] == "📄 read 27 pages"


def test_a_batch_of_a_recording_and_photos_ends_when_both_are_done(bg):
    """#99 test gap: a voice message read by its job, three photos by the reader; the mark ends once both are."""
    attachments, queue, conn, _clock = bg
    record(conn, "voice", chat_id=OWNER, message_id=9, kind="voice")
    job_of(conn, "voice", "voice", "running")
    items = [(9, 9, "voice")]
    for n in range(10, 13):
        record(conn, f"ph{n}", chat_id=OWNER, message_id=n, kind="photo")
        job_of(conn, f"ph{n}", "image", "done")
        queue_readings(conn, [(f"ph{n}", 1)])
        items.append((n, n, f"ph{n}"))
    message = queue.enqueue_attachment(OWNER, items)
    conn.execute("UPDATE job SET state = 'done' WHERE evidence_id = 'voice'")
    hand_off(queue)
    attachments.tick()
    assert outbound(conn, f"interim:{message}")[2]["text"] == "📄 reading: 0 of 3 photos…"
    confirm(conn, f"interim:{message}", 777)
    for n in range(10, 13):
        read(conn, f"ph{n}", [1])
    attachments.tick()
    assert outbound(conn, f"interim_edit:{message}")[2]["text"] == "📄 read 3 photos"


def test_a_restart_resumes_the_same_mark(bg, core_db):
    attachments, queue, conn, clock = bg
    cfg = core_db[0]
    message = scan(queue, conn, 27)
    hand_off(queue)
    attachments.tick()
    confirm(conn, f"interim:{message}", 777)
    read(conn, "ev1", [1, 2])
    events = EventLog(conn)
    again = Attachments(
        conn, queue, Outbox(conn, None, events, clock=clock), cfg.locale, events, background=True, clock=clock
    )
    again.tick()
    assert conn.execute("SELECT COUNT(*) FROM outbound WHERE idempotency_key LIKE 'interim:%'").fetchone()[0] == 1
    assert [edit["text"] for edit in edits(conn, message)] == ["📄 reading: 2 of 27 pages…"]


def test_a_unit_never_queued_ends_as_not_read(bg):
    attachments, queue, conn, clock = bg
    message = photos(queue, conn, 3, readings=False)
    queue_readings(conn, [("ph10", 1), ("ph11", 1)])
    hand_off(queue)
    attachments.tick()
    confirm(conn, f"interim:{message}", 777)
    read(conn, "ph10", [1])
    read(conn, "ph11", [1])
    clock.advance(59)
    attachments.tick()
    assert outbound(conn, f"interim_edit:{message}") is None  # the reader may still queue it
    clock.advance(1)
    attachments.tick()
    assert outbound(conn, f"interim_edit:{message}")[2]["text"] == (
        "📄 read 2 of 3 photos; 1 I couldn't read. The file is saved."
    )


def test_without_a_reader_the_interim_is_as_before(setup):
    attachments, queue, conn, clock, *_ = setup
    message = scan(queue, conn, 27)
    hand_off(queue)
    clock.advance(60)
    attachments.tick()
    assert outbound(conn, f"interim:{message}") is None


async def test_cancel_after_the_hand_off_stops_the_rest_and_keeps_what_was_read(bg):
    attachments, queue, conn, _clock = bg
    message = scan(queue, conn, 27)
    hand_off(queue)
    attachments.tick()
    confirm(conn, f"interim:{message}", 777)
    read(conn, "ev1", range(1, 11))
    conn.execute("UPDATE reading SET state='running' WHERE evidence_id='ev1' AND page=11")
    await attachments.press(press_of(conn, f"interim:{message}", 777))
    assert told(conn) == []
    states = dict(conn.execute("SELECT state, COUNT(*) FROM reading GROUP BY state").fetchall())
    assert states == {"done": 10, "cancelled": 17}
    assert outbound(conn, f"interim_edit:{message}")[2] == {
        "text": "Stopped: read 10 of 27 pages. The file is saved.",
        "message_id": 777,
    }
    row = conn.execute("SELECT interim_state, cancelled_at FROM host_message WHERE id=?", (message,)).fetchone()
    assert (row["interim_state"], row["cancelled_at"]) == ("stopped", None)  # the model's answer stands
    attachments.tick()
    assert outbound(conn, f"interim_edit:{message}")[2]["text"].startswith("Stopped")  # one final edit


def test_the_cancel_word_never_stops_background_reading(bg):
    attachments, queue, conn, _clock = bg
    scan(queue, conn, 27)
    hand_off(queue)
    attachments.tick()
    assert attachments.cancel_word(OWNER, 50, "cancel") is False  # the person's word to the model
    assert conn.execute("SELECT COUNT(*) FROM reading WHERE state='queued'").fetchone()[0] == 27


async def test_cancel_pressed_after_the_end_or_twice_does_nothing(bg):
    attachments, queue, conn, _clock = bg
    message = scan(queue, conn, 27)
    hand_off(queue)
    attachments.tick()
    confirm(conn, f"interim:{message}", 777)
    press = press_of(conn, f"interim:{message}", 777)
    await attachments.press(press)
    await attachments.press(press)
    assert told(conn) == ["This button no longer works."]
    assert conn.execute("SELECT COUNT(*) FROM outbound WHERE idempotency_key LIKE 'interim_edit:%'").fetchone()[0] == 1
    other = scan(queue, conn, 3, "ev2", message_id=20)
    hand_off(queue)
    attachments.tick()
    confirm(conn, f"interim:{other}", 778)
    read(conn, "ev2", [1, 2, 3])
    attachments.tick()
    await attachments.press(press_of(conn, f"interim:{other}", 778))
    assert told(conn) == ["This button no longer works."] * 2
    assert conn.execute("SELECT COUNT(*) FROM reading WHERE evidence_id='ev2' AND state='done'").fetchone()[0] == 3


# ---- the final review's fixes (2026-12-01) ---------------------------------------------------------------------------
def test_a_mixed_batch_whose_other_file_failed_never_says_all_was_read(bg):
    """Review I1: three photos and a voice note whose transcription failed end as not read, not "read 3 photos"."""
    attachments, queue, conn, _clock = bg
    items = []
    for n in range(3):
        record(conn, f"ph{n}", chat_id=OWNER, message_id=10 + n, kind="photo")
        job_of(conn, f"ph{n}", "image", "done")
        queue_readings(conn, [(f"ph{n}", 1)])
        items.append((10 + n, 10 + n, f"ph{n}"))
    record(conn, "vo", chat_id=OWNER, message_id=13, kind="voice")
    job_of(conn, "vo", "voice", "failed")
    items.append((13, 13, "vo"))
    message = queue.enqueue_attachment(OWNER, items)
    hand_off(queue)
    attachments.tick()
    confirm(conn, f"interim:{message}", 777)
    for n in range(3):
        read(conn, f"ph{n}", [1])
    attachments.tick()
    assert outbound(conn, f"interim_edit:{message}")[2]["text"] == "I couldn't read it. The file is saved."


def test_a_late_progress_edit_never_lands_after_the_end(bg):
    """Review I2: a progress edit waiting to retry is withdrawn once a newer edit of the mark is due."""
    attachments, queue, conn, clock = bg
    message = scan(queue, conn, 27)
    hand_off(queue)
    attachments.tick()
    confirm(conn, f"interim:{message}", 777)
    read(conn, "ev1", [1, 2, 3])
    clock.advance(15)
    attachments.tick()
    conn.execute("UPDATE outbound SET state='RETRY_WAIT' WHERE idempotency_key LIKE 'interim_progress:%'")
    read(conn, "ev1", range(4, 28))
    attachments.tick()
    states = dict(conn.execute("SELECT idempotency_key, state FROM outbound WHERE idempotency_key LIKE 'interim_%'"))
    assert states[f"interim_progress:{message}:3"] == "FAILED"  # withdrawn
    assert states[f"interim_edit:{message}"] == "PENDING"


def test_the_tick_with_a_reader_never_scans_every_message(bg):
    """Review I3 (and review 1's M10): with a reader the tick still finds its rows by index."""
    attachments, *_ = bg
    conn = attachments.conn
    statements = []
    conn.set_trace_callback(statements.append)
    attachments.tick()
    conn.set_trace_callback(None)
    for statement in statements:
        if statement.lstrip().upper().startswith("SELECT"):
            plan = [str(row[3]) for row in conn.execute("EXPLAIN QUERY PLAN " + statement)]
            full = [
                step for step in plan if step.startswith(("SCAN m", "SCAN u", "SCAN host_")) and "INDEX" not in step
            ]
            assert not full, plan


async def test_cancel_before_the_reader_queued_anything_still_stops_it(bg):
    """Review I4: the mark shows at the hand-off, perhaps before the reader's backfill queued the pages; Cancel then
    marks them cancelled, so the backfill never reads them."""
    attachments, queue, conn, _clock = bg
    record(conn, "ev1", chat_id=OWNER, message_id=10, kind="file", name="scan.pdf")
    job_of(conn, "ev1", "pdf", "done")
    conn.executemany("INSERT INTO scan_page(evidence_id, page) VALUES ('ev1', ?)", [(n,) for n in range(1, 28)])
    message = queue.enqueue_attachment(OWNER, [(10, 10, "ev1")])
    hand_off(queue)
    attachments.tick()
    confirm(conn, f"interim:{message}", 777)
    await attachments.press(press_of(conn, f"interim:{message}", 777))
    assert told(conn) == []
    assert conn.execute("SELECT COUNT(*) FROM reading WHERE state='cancelled'").fetchone()[0] == 27
    assert outbound(conn, f"interim_edit:{message}")[2]["text"] == "Stopped: read 0 of 27 pages. The file is saved."


async def test_a_press_that_fails_midway_cancels_nothing_and_its_button_still_works(setup, monkeypatch):
    """Stage 2b-2's deferred minor: the press's claim, the batch's cancel and its jobs' cancel are one transaction."""
    attachments, queue, conn, clock, *_ = setup
    message = batch(queue, conn)
    clock.advance(2.5)
    attachments.tick()
    confirm(conn, f"interim:{message}", 777)

    def broken(*_):
        raise RuntimeError("crash")

    monkeypatch.setattr(attachments.jobs, "cancel_rows", broken)
    with pytest.raises(RuntimeError):
        await attachments.press(press_of(conn, f"interim:{message}", 777))
    assert conn.execute("SELECT COUNT(*) FROM button_action WHERE used_at IS NOT NULL").fetchone()[0] == 0
    assert conn.execute("SELECT cancelled_at FROM host_message WHERE id=?", (message,)).fetchone()[0] is None
    assert conn.execute("SELECT state FROM job").fetchone()[0] == "running"
    monkeypatch.undo()
    await attachments.press(press_of(conn, f"interim:{message}", 777))
    assert conn.execute("SELECT state FROM job").fetchone()[0] == "cancelled"


def test_cancel_leaves_a_reading_another_batch_waits_for(setup):
    """#62: two people sent one document; one cancels: their batch stops waiting, the reading goes on for the other."""
    from helpers import arrival

    attachments, queue, conn, _, stopped = setup
    batch(queue, conn)
    arrival(conn, "ev1", chat_id=MEMBER, message_id=30)
    other = queue.enqueue_attachment(MEMBER, [(30, 30, "ev1")])
    assert attachments.cancel_word(OWNER, 11, "cancel") is True
    assert stopped == []
    assert conn.execute("SELECT state FROM job").fetchone()[0] == "running"
    assert conn.execute("SELECT cancelled_at FROM host_message WHERE id = ?", (other,)).fetchone()[0] is None


def test_a_cancel_before_the_hand_off_leaves_a_reading_another_answered_batch_still_shows(bg):
    """The final review's I2a: the owner's batch was answered and its scan is read in the background; the member sent
    the same scan and cancels before the hand-off: the owner's reading goes on."""
    from helpers import arrival

    attachments, queue, conn, _ = bg
    message = scan(queue, conn, 27)
    hand_off(queue)
    attachments.tick()
    conn.execute("UPDATE host_message SET answered_at = 1 WHERE id = ?", (message,))
    arrival(conn, "ev1", chat_id=MEMBER, message_id=30)
    record(conn, "ev5", chat_id=MEMBER, message_id=32, kind="voice")
    job_of(conn, "ev5", "voice", "running")
    queue.enqueue_attachment(MEMBER, [(30, 30, "ev1"), (32, 32, "ev5")])
    assert attachments.cancel_word(MEMBER, 33, "cancel") is True
    assert conn.execute("SELECT COUNT(*) FROM reading WHERE state = 'queued'").fetchone()[0] == 27


def test_a_stop_after_the_hand_off_leaves_a_reading_another_batch_waits_for(bg):
    """The final review's I2b: Cancel pressed under the owner's mark stops nothing the member still waits for."""
    from helpers import arrival

    attachments, queue, conn, _ = bg
    message = scan(queue, conn, 27)
    hand_off(queue)
    attachments.tick()
    confirm(conn, f"interim:{message}", 777)
    arrival(conn, "ev1", chat_id=MEMBER, message_id=30)
    queue.enqueue_attachment(MEMBER, [(30, 30, "ev1")])
    attachments.stop_reading_of(message)
    assert conn.execute("SELECT COUNT(*) FROM reading WHERE state = 'queued'").fetchone()[0] == 27


@pytest.mark.parametrize("action", ["deadline:me:1", "fact_change:keep:1:k:2"])
async def test_old_deadline_and_fact_change_buttons_answer_gone(setup, action):
    """Bills PR 2a: the digest's offers and the fact-change question are gone; a press on an old one says the button
    no longer works, its buttons go, and nothing else changes."""
    attachments, _queue, conn, clock, _ = setup
    attachments.outbox.enqueue_text("deadline_offer:1:owner", OWNER, "line", reply_markup={"inline_keyboard": [[
        {"text": "Remind me", "callback_data": "d" * 32}]]})  # fmt: skip
    conn.execute(
        "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, ?)",
        ("d" * 32, action, OWNER, "deadline_offer:1:owner", clock() + 3600),
    )
    confirm(conn, "deadline_offer:1:owner", 777)
    items = conn.execute("SELECT COUNT(*) FROM item").fetchone()[0]
    await attachments.press(dataclasses.replace(press_of(conn, "deadline_offer:1:owner", 777), person_id="owner"))
    assert told(conn) == [attachments.locale.text("button_expired")]
    assert conn.execute("SELECT used_at IS NOT NULL FROM button_action").fetchone()[0] == 1
    assert (
        conn.execute("SELECT COUNT(*) FROM outbound WHERE method = 'editMessageReplyMarkup'").fetchone()[0] == 1
    )  # its buttons retired
    assert conn.execute("SELECT COUNT(*) FROM item").fetchone()[0] == items


async def test_a_press_of_back_goes_to_the_fact_moves(setup):
    """Bills PR 2a: "Put back" under a moved deadline's message."""
    attachments, _queue, conn, clock, _ = setup
    seen = []

    class Moves:
        def back_pressed(self, row, person):
            seen.append((row["action"], person))
            return True

    attachments.fact_moves = Moves()
    attachments.outbox.enqueue_text("fact_moved:1:k:2", OWNER, "line", reply_markup={"inline_keyboard": [[
        {"text": "Back", "callback_data": "b" * 32}]]})  # fmt: skip
    conn.execute(
        "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, ?)",
        ("b" * 32, "fact_back:1:2027-02-10", OWNER, "fact_moved:1:k:2", clock() + 3600),
    )
    confirm(conn, "fact_moved:1:k:2", 777)
    await attachments.press(dataclasses.replace(press_of(conn, "fact_moved:1:k:2", 777), person_id="owner"))
    assert told(conn) == []
    assert seen == [("fact_back:1:2027-02-10", "owner")]


@pytest.mark.parametrize("action", ["filing_no:1", "pay:yes:1"])
async def test_a_press_under_a_filings_message_goes_to_the_notices(setup, action):
    """Bills PR 2a: "Not needed" under a filing's message, and Yes / No under its question."""
    attachments, _queue, conn, clock, _ = setup
    seen = []

    class Told:
        def no_pressed(self, row, person):
            seen.append((row["action"], person))
            return True

        pay_pressed = no_pressed

    attachments.notices = Told()
    attachments.outbox.enqueue_text("filed:k", OWNER, "line", reply_markup={"inline_keyboard": [[
        {"text": "No", "callback_data": "c" * 32}]]})  # fmt: skip
    conn.execute(
        "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, ?)",
        ("c" * 32, action, OWNER, "filed:k", clock() + 3600),
    )
    confirm(conn, "filed:k", 778)
    await attachments.press(dataclasses.replace(press_of(conn, "filed:k", 778), person_id="owner"))
    assert told(conn) == []
    assert seen == [(action, "owner")]


async def test_a_late_not_needed_says_it_is_gone_already(setup):
    """R5.5: the other person pressed first; this copy's button is spent."""
    attachments, _queue, conn, clock, _ = setup
    attachments.outbox.enqueue_text("filed:k", OWNER, "line", reply_markup={"inline_keyboard": [[
        {"text": "No", "callback_data": "d" * 32}]]})  # fmt: skip
    conn.execute(
        "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at, used_at) VALUES (?, ?, ?, ?, ?, ?)",
        ("d" * 32, "filing_no:1", OWNER, "filed:k", clock() + 3600, str(clock() - 600)),
    )
    confirm(conn, "filed:k", 779)
    await attachments.press(dataclasses.replace(press_of(conn, "filed:k", 779), person_id="owner"))
    assert told(conn) == [attachments.locale.text("filed_already")]


# ---- 1b-7b-3 (#319): in channel mode OpenClaw answered the callback already; Core's word goes in the chat ----
@pytest.mark.parametrize("problem", ["expired", "used", "unknown"])
async def test_a_press_that_is_not_good_is_told_in_the_chat(setup, problem):
    attachments, queue, conn, clock, _ = setup
    message = batch(queue, conn)
    clock.advance(2.5)
    attachments.tick()
    confirm(conn, f"interim:{message}", 777)
    press = press_of(conn, f"interim:{message}", 777)
    if problem == "expired":
        clock.advance(25 * 3600)
    elif problem == "used":
        conn.execute("UPDATE button_action SET used_at='t'")
    else:
        press = Classified("press", chat_id=OWNER, message_id=777, callback_id="cb", data="f" * 32)
    await attachments.press(press)
    notice = outbound(conn, f"expired:{OWNER}:777")
    assert notice is not None
    assert notice[2]["text"] == "This button no longer works."
    assert notice[2]["reply_to"] == 777
    # an expired button's message loses its buttons; a used one keeps its greyed, ticked ones
    unbutton = outbound(conn, f"unbutton:{OWNER}:777")
    assert (unbutton is not None) is (problem == "expired")
    await attachments.press(press)
    assert conn.execute("SELECT COUNT(*) FROM outbound WHERE idempotency_key LIKE 'expired:%'").fetchone()[0] == 1


@pytest.mark.parametrize(("ago", "told"), [(1, False), (DOUBLE_TAP_SECONDS + 5, True)])
async def test_a_double_tap_on_a_used_button_is_told_nothing(setup, ago, told):
    """#377: one tap often lands twice; the second is no press worth a reply."""
    attachments, queue, conn, clock, _ = setup
    message = batch(queue, conn)
    clock.advance(2.5)
    attachments.tick()
    confirm(conn, f"interim:{message}", 777)
    press = press_of(conn, f"interim:{message}", 777)
    conn.execute("UPDATE button_action SET used_at = ?", (str(clock() - ago),))
    await attachments.press(press)
    assert (outbound(conn, f"expired:{OWNER}:777") is not None) is told


async def test_a_good_press_answers_no_callback(setup):
    attachments, queue, conn, clock, _ = setup
    message = batch(queue, conn)
    clock.advance(2.5)
    attachments.tick()
    confirm(conn, f"interim:{message}", 777)
    await attachments.press(press_of(conn, f"interim:{message}", 777))
    assert told(conn) == []
    assert conn.execute("SELECT COUNT(*) FROM outbound WHERE idempotency_key LIKE 'expired:%'").fetchone()[0] == 0


async def test_a_nudge_button_reaches_nudges(setup):
    """Bills PR 2b: a ✅ under the morning's bills."""
    attachments, _queue, conn, clock, _ = setup
    seen = []

    class Bills:
        def pressed(self, row, person):
            seen.append((row["action"], person))
            return True

    attachments.nudges = Bills()
    attachments.outbox.enqueue_text("nudge:owner:2027-01-15", OWNER, "line", reply_markup={"inline_keyboard": [[
        {"text": "Paid", "callback_data": "d" * 32}]]})  # fmt: skip
    conn.execute(
        "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, ?)",
        ("d" * 32, "nudge_paid:1", OWNER, "nudge:owner:2027-01-15", clock() + 3600),
    )
    confirm(conn, "nudge:owner:2027-01-15", 779)
    await attachments.press(dataclasses.replace(press_of(conn, "nudge:owner:2027-01-15", 779), person_id="owner"))
    assert told(conn) == []
    assert seen == [("nudge_paid:1", "owner")]


async def test_a_spent_nudge_button_says_it_is_paid_already(setup):
    attachments, _queue, conn, clock, _ = setup
    attachments.outbox.enqueue_text("nudge:owner:2027-01-15", OWNER, "line", reply_markup={"inline_keyboard": [[
        {"text": "Paid", "callback_data": "e" * 32}]]})  # fmt: skip
    conn.execute(
        "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at, used_at) VALUES (?, ?, ?, ?, ?, ?)",
        ("e" * 32, "nudge_paid:1", OWNER, "nudge:owner:2027-01-15", clock() + 3600, "1"),
    )
    confirm(conn, "nudge:owner:2027-01-15", 780)
    await attachments.press(dataclasses.replace(press_of(conn, "nudge:owner:2027-01-15", 780), person_id="owner"))
    assert told(conn) == [attachments.locale.text("nudge_already")]


async def test_a_press_that_lets_many_lines_go_reaches_the_forgetting(setup):
    """#627: more lines of a forgotten thing in the person's notes than go by themselves."""
    attachments, _queue, conn, clock, _ = setup
    seen = []

    class Notes:
        def pressed(self, row, person):
            seen.append((row["action"], person))
            return True

    attachments.forgetting = Notes()
    key = "forget_many:1:1"
    attachments.outbox.enqueue_text(key, OWNER, "line", reply_markup={"inline_keyboard": [[
        {"text": "All", "callback_data": "f" * 32}]]})  # fmt: skip
    conn.execute(
        "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, ?)",
        ("f" * 32, "forget_many:1", OWNER, key, clock() + 3600),
    )
    confirm(conn, key, 781)
    await attachments.press(dataclasses.replace(press_of(conn, key, 781), person_id="owner"))
    assert (told(conn), seen) == ([], [("forget_many:1", "owner")])


async def test_a_press_under_what_she_wrote_first_goes_to_the_rounds(setup):
    """#638: each kind to its own, on its own message, once."""
    attachments, _, conn, *_ = setup
    taken = []
    attachments.find_pressed = lambda row, person: taken.append((row["action"], person)) or True
    attachments.rounds_pressed = lambda row, person: taken.append((row["action"], person)) or True
    attachments.watch_pressed = lambda row, person: taken.append((row["action"], person)) or True  # #1125
    for number, action in enumerate(("find:1:useful", "rounds:on:owner", "watch:restored:on")):
        button, key = f"{number}" * 32, f"find:{number}"
        markup = {"inline_keyboard": [[{"text": "x", "callback_data": callback_data(button)}]]}
        attachments.outbox.enqueue_text(key, OWNER, "text", reply_markup=markup)
        conn.execute(
            "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, 9e12)",
            (button, action, OWNER, key),
        )
        confirm(conn, key, 700 + number)
        await attachments.press(press_of(conn, key, 700 + number))
    assert [action for action, _ in taken] == ["find:1:useful", "rounds:on:owner", "watch:restored:on"]
