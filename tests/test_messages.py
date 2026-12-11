"""Stage 3a: a person's own message as a source of memory. Only what the person wrote or said themselves counts: a
forwarded message, another member's message or a file is never their own words."""

import pytest

from helpers import MEMBER, OWNER, host_peers, record
from klepa_core.host.messages import OwnMessages, session_start
from klepa_core.host.queue import HostQueue


@pytest.fixture
def own(core_db):
    cfg, conn, journal = core_db
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers(cfg, 2**51 + 7))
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


def burst_of(core_db, parts):
    """A burst served as one message: its turn names the first part's message id."""
    from helpers import Clock

    cfg, conn, journal = core_db
    clock = Clock()
    queue = HostQueue(
        conn, journal, cfg.members_by_telegram_id(), host_peers(cfg, 2**51 + 7), clock=clock, burst_seconds=1.0
    )
    for update_id, (message_id, text, forwarded) in enumerate(parts, start=1):
        said(queue, journal, update_id, OWNER, message_id, text, forwarded=forwarded)
    clock.advance(1.1)
    [update] = queue.serve(None, 100, lambda *_: True)
    return OwnMessages(conn, journal), update["message"]["message_id"]


def test_a_burst_gives_only_the_persons_own_words(core_db):
    messages, turn = burst_of(core_db, [(10, "remind me", False), (11, "can I pay there?", True)])
    assert messages.text(OWNER, turn, OWNER) == "remind me"


def test_own_words_joined_after_forwards_are_still_theirs(core_db):
    messages, turn = burst_of(core_db, [(10, "can I pay there?", True), (11, "remind me", False)])
    assert turn == 10
    assert messages.text(OWNER, turn, OWNER) == "remind me"


def test_own_words_sent_with_a_file_are_theirs(core_db):
    from helpers import Clock, job_of, record

    cfg, conn, journal = core_db
    clock = Clock()
    queue = HostQueue(
        conn, journal, cfg.members_by_telegram_id(), host_peers(cfg, 2**51 + 7), clock=clock, burst_seconds=1.0
    )
    journal.append_batch(
        [{"update_id": 1, "message": {"message_id": 10, "chat": {"id": OWNER}, "date": 1_700_000_000, "text": "mine"}}],
        "t",
    )
    queue.enqueue(1, OWNER, 10, OWNER, 1_700_000_000)
    record(
        conn,
        "ev1",
        chat_id=OWNER,
        message_id=11,
        kind="file",
        name="r.pdf",
        mime="application/pdf",
        tags=("forwarded",),
    )
    job_of(conn, "ev1", "pdf", "done", "text")
    queue.enqueue_attachment(OWNER, [(2, 11, "ev1")])
    clock.advance(1.1)
    [update] = queue.serve(None, 100, lambda *_: True)
    assert OwnMessages(conn, journal).text(OWNER, update["message"]["message_id"], OWNER) == "mine"


def sent_with(core_db, *, kind, mime, job, page, text_first):
    """A typed text and the person's own file sent within a second, served as one message (#198)."""
    from helpers import Clock, job_of

    cfg, conn, journal = core_db
    clock = Clock()
    queue = HostQueue(
        conn, journal, cfg.members_by_telegram_id(), host_peers(cfg, 2**51 + 7), clock=clock, burst_seconds=1.0
    )
    text_id, file_id = (10, 11) if text_first else (11, 10)
    if not text_first:
        record(conn, "ev1", chat_id=OWNER, message_id=file_id, kind=kind, mime=mime)
        job_of(conn, "ev1", job, "done", page)
        queue.enqueue_attachment(OWNER, [(2, file_id, "ev1")])
    journal.append_batch(
        [
            {
                "update_id": 1,
                "message": {"message_id": text_id, "chat": {"id": OWNER}, "date": 1_700_000_000, "text": "mine"},
            }
        ],
        "t",
    )
    queue.enqueue(1, OWNER, text_id, OWNER, 1_700_000_000)
    if text_first:
        record(conn, "ev1", chat_id=OWNER, message_id=file_id, kind=kind, mime=mime)
        job_of(conn, "ev1", job, "done", page)
        queue.enqueue_attachment(OWNER, [(2, file_id, "ev1")])
    clock.advance(1.1)
    [update] = queue.serve(None, 100, lambda *_: True)
    return OwnMessages(conn, journal).text(OWNER, update["message"]["message_id"], OWNER)


def test_own_words_with_the_persons_own_photo_are_theirs(core_db):
    """Review of #198: "remember the code" with a photo of one's own must stay a source."""
    assert sent_with(core_db, kind="photo", mime="image/jpeg", job="image", page="a photo", text_first=True) == "mine"


def test_a_voice_note_and_words_typed_after_it_are_both_theirs(core_db):
    said_aloud = sent_with(core_db, kind="voice", mime="audio/ogg", job="voice", page="spoken", text_first=False)
    assert said_aloud == "spoken\n\nmine"
