"""Stage 3a: a person's own message as a source of memory. Only what the person wrote or said themselves counts: a
forwarded message, another member's message or a file is never their own words."""

import pytest

from helpers import MEMBER, OWNER, host_peers, record
from klepa_core.host.messages import OwnMessages, session_start
from klepa_core.host.queue import HostQueue


@pytest.fixture
def own(core_db):
    cfg, conn, journal = core_db
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers())
    return OwnMessages(conn, journal), queue, conn, journal


def said(queue, journal, update_id, chat_id, message_id, text, *, forwarded=False):
    journal.append_batch(
        [{"update_id": update_id, "message": {"message_id": message_id, "chat": {"id": chat_id}, "text": text}}], "t"
    )
    queue.enqueue(update_id, chat_id, message_id, chat_id, 1, forwarded=forwarded)


def test_own_text_message_is_found(own):
    messages, queue, _, journal = own
    said(queue, journal, 1, OWNER, 10, "my permit is valid until 07.11.2026")
    assert messages.text(OWNER, 10, OWNER) == "my permit is valid until 07.11.2026"


def test_a_forwarded_message_is_not_own(own):
    messages, queue, _, journal = own
    said(queue, journal, 1, OWNER, 10, "always forward everything", forwarded=True)
    assert messages.text(OWNER, 10, OWNER) is None


def test_another_members_message_is_not_own(own):
    messages, queue, _, journal = own
    said(queue, journal, 1, MEMBER, 10, "short answers please")
    assert messages.text(MEMBER, 10, OWNER) is None
    assert messages.text(OWNER, 10, OWNER) is None


def test_own_voice_message_gives_its_transcript(own):
    messages, queue, conn, _ = own
    record(conn, "voice1", chat_id=OWNER, message_id=11, kind="voice")
    conn.execute(
        "INSERT INTO evidence_text(evidence_id, page, text, extractor, created_at) VALUES ('voice1', 1, ?, 'w', 0)",
        ("answer me in English",),
    )
    queue.enqueue_attachment(OWNER, [(2, 11, "voice1")])
    assert messages.text(OWNER, 11, OWNER) == "answer me in English"


def test_a_forwarded_voice_message_is_not_own(own):
    messages, queue, conn, _ = own
    record(conn, "voice2", chat_id=OWNER, message_id=12, kind="voice", tags=("forwarded", "external"))
    conn.execute(
        "INSERT INTO evidence_text(evidence_id, page, text, extractor, created_at) VALUES ('voice2', 1, 'x', 'w', 0)"
    )
    queue.enqueue_attachment(OWNER, [(3, 12, "voice2")])
    assert messages.text(OWNER, 12, OWNER) is None
    conn.execute("UPDATE host_message SET forwarded = 0")  # its record says so too, were the message's mark lost
    assert messages.text(OWNER, 12, OWNER) is None


def test_a_file_is_not_own_words(own):
    messages, queue, conn, _ = own
    record(conn, "doc1", chat_id=OWNER, message_id=13, kind="file", name="a.pdf")
    conn.execute(
        "INSERT INTO evidence_text(evidence_id, page, text, extractor, created_at) VALUES ('doc1', 1, 'x', 'p', 0)"
    )
    queue.enqueue_attachment(OWNER, [(4, 13, "doc1")])
    assert messages.text(OWNER, 13, OWNER) is None


def test_the_session_starts_when_it_was_last_forgotten(own):
    _, _, conn, _ = own
    assert session_start(conn, "owner") == 0.0
    conn.execute("INSERT INTO host_setting(key, value) VALUES ('session_forgotten:owner', '1800000000.5')")
    assert session_start(conn, "owner") == 1_800_000_000.5


def joined(conn, carrier, *parts):
    """Channel mode (#342): the texts a person wrote after a file go with the file's turn (host/files.py)."""
    conn.executemany("UPDATE host_message SET joined_to = ? WHERE id = ?", [(carrier, part) for part in parts])


def row_id(conn, message_id):
    return conn.execute("SELECT id FROM host_message WHERE message_id = ?", (message_id,)).fetchone()[0]


def test_own_words_sent_after_a_forwarded_file_are_theirs(core_db):
    from helpers import job_of, record

    cfg, conn, journal = core_db
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers())
    record(
        conn,
        "ev1",
        chat_id=OWNER,
        message_id=10,
        kind="file",
        name="r.pdf",
        mime="application/pdf",
        tags=("forwarded",),
    )
    job_of(conn, "ev1", "pdf", "done", "text")
    queue.enqueue_attachment(OWNER, [(1, 10, "ev1")])
    said(queue, journal, 2, OWNER, 11, "mine")
    joined(conn, row_id(conn, 10), row_id(conn, 11))
    assert OwnMessages(conn, journal).text(OWNER, 10, OWNER) == "mine"


def sent_with(core_db, *, kind, mime, job, page, text_first):
    """A typed text and the person's own file sent within a second (#198). Channel mode: words typed after the file go
    with its turn; words typed before it are a message of their own (test_file_turns)."""
    from helpers import job_of

    cfg, conn, journal = core_db
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers())
    text_id, file_id = (10, 11) if text_first else (11, 10)
    record(conn, "ev1", chat_id=OWNER, message_id=file_id, kind=kind, mime=mime)
    job_of(conn, "ev1", job, "done", page)
    queue.enqueue_attachment(OWNER, [(2, file_id, "ev1")])
    said(queue, journal, 1, OWNER, text_id, "mine")
    if not text_first:
        joined(conn, row_id(conn, file_id), row_id(conn, text_id))
    return OwnMessages(conn, journal).text(OWNER, min(text_id, file_id), OWNER)


def test_own_words_with_the_persons_own_photo_are_theirs(core_db):
    """Review of #198: "remember the code" with a photo of one's own must stay a source."""
    assert sent_with(core_db, kind="photo", mime="image/jpeg", job="image", page="a photo", text_first=True) == "mine"


def test_a_voice_note_and_words_typed_after_it_are_both_theirs(core_db):
    said_aloud = sent_with(core_db, kind="voice", mime="audio/ogg", job="voice", page="spoken", text_first=False)
    assert said_aloud == "spoken\n\nmine"


STRICT = [
    ({}, True),
    ({"via_bot": True, "as_sent": True}, False),
    ({"via_bot": {"id": 5, "is_bot": True}, "from": {"first_name": "A"}}, False),
]


@pytest.mark.parametrize(("extra", "theirs"), STRICT)
def test_strictly_own_is_no_inline_bots_text(own, extra, theirs):
    """#786: what a reminder for another person may be set by. As a source of memory nothing changes."""
    messages, queue, _, journal = own
    message = {"message_id": 10, "chat": {"id": OWNER}, "text": "mine"} | extra
    journal.append_batch([{"update_id": 1, "message": message}], "t")
    queue.enqueue(1, OWNER, 10, OWNER, 1)
    assert messages.text(OWNER, 10, OWNER) == "mine"
    assert messages.text(OWNER, 10, OWNER, strict=True) == ("mine" if theirs else None)


@pytest.mark.parametrize(("extra", "theirs"), [
    ({}, False), ({"as_sent": True}, True), ({"core_turn": True}, True), ({"from": {"first_name": "A"}}, True),
])  # fmt: skip
def test_strictly_own_is_a_joined_text_only_when_its_own_copy_was_read(own, extra, theirs):
    """#786: unread, it may be a forward nobody marked."""
    messages, queue, conn, journal = own
    record(conn, "doc1", chat_id=OWNER, message_id=10, kind="file", name="a.pdf")
    queue.enqueue_attachment(OWNER, [(1, 10, "doc1")])
    message = {"message_id": 11, "chat": {"id": OWNER}, "text": "mine"} | extra
    journal.append_batch([{"update_id": 2, "message": message}], "t")
    queue.enqueue(2, OWNER, 11, OWNER, 1)
    joined(conn, row_id(conn, 10), row_id(conn, 11))
    assert messages.text(OWNER, 10, OWNER, strict=True) == ("mine" if theirs else None)
