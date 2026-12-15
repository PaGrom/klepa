"""Channel mode (v3 phase 1b-2): a person's text that no run answered is told to the person, once."""

import json

import pytest

from helpers import MEMBER, Clock, host_peers
from klepa_core.events import EventLog
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.host.ledger import MISS_SECONDS, Ledger
from klepa_core.host.queue import HostQueue

QUOTE = "please renew the insurance before the end of the month, thanks"


@pytest.fixture
def ledger(core_db):
    cfg, conn, journal = core_db
    clock, mono = Clock(), Clock(5_000.0)
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers(cfg, 2**51 + 7), clock=clock)
    events = EventLog(conn)
    running = {"on": True}
    book = Ledger(conn, journal, Outbox(conn, None, events), cfg.locale, events, lambda: running["on"],
                  clock=clock, mono=mono)  # fmt: skip
    return book, queue, journal, conn, (clock, mono), running, cfg


def row(queue, journal, update_id=1, message_id=10, text=QUOTE, thread=None):
    message = {"message_id": message_id, "date": 1, "chat": {"id": MEMBER}, "from": {"id": MEMBER}, "text": text}
    if thread is not None:
        message |= {"message_thread_id": thread, "is_topic_message": True}
    journal.append_batch([{"update_id": update_id, "message": message}], "t")
    queue.enqueue(update_id, MEMBER, message_id, MEMBER, 1)
    row_id = queue.conn.execute("SELECT id FROM host_message WHERE message_id = ?", (message_id,)).fetchone()[0]
    queue.handed_over(row_id, text)
    return row_id


def later(clocks, seconds):
    for clock in clocks:
        clock.advance(seconds)


def told(conn):
    return [
        (row[0], json.loads(row[1]))
        for row in conn.execute("SELECT idempotency_key, payload FROM outbound WHERE idempotency_key LIKE 'lost:%'")
    ]


def test_a_ten_minute_old_unanswered_text_with_no_live_run_is_a_miss_once(ledger):
    book, queue, journal, conn, clocks, _, cfg = ledger
    row_id = row(queue, journal, thread=77)
    assert book.sweep() == 0  # first seen now
    later(clocks, MISS_SECONDS - 1)
    assert book.sweep() == 0
    later(clocks, 1)
    assert book.sweep() == 1
    assert book.sweep() == 0
    ((key, payload),) = told(conn)
    assert key == f"lost:{MEMBER}:10"
    assert payload["text"] == cfg.locale.text("message_lost")  # replies to it: no word of it kept in core.db
    assert (payload["reply_to"], payload["thread"]) == (10, 77)
    assert conn.execute("SELECT missed_at FROM host_message WHERE id = ?", (row_id,)).fetchone()[0] is not None
    logged = conn.execute("SELECT kind, data FROM event_log WHERE kind = 'message_lost'").fetchall()
    assert len(logged) == 1
    assert "insurance" not in (logged[0][1] or "")  # the event carries no text


def test_a_running_turns_row_is_not_a_miss(ledger):
    book, queue, journal, conn, clocks, _, _ = ledger
    row_id = row(queue, journal)
    book.sweep()
    conn.execute(
        "INSERT INTO host_run(run_id, boot_id, host_message_id, expires_at) VALUES ('r', 'b', ?, ?)",
        (row_id, clocks[0].now + 2 * MISS_SECONDS),
    )
    later(clocks, MISS_SECONDS)
    assert book.sweep() == 0
    assert told(conn) == []


def test_an_answered_row_is_never_a_miss(ledger):
    book, queue, journal, conn, clocks, _, _ = ledger
    row_id = row(queue, journal)
    book.sweep()
    conn.execute("UPDATE host_message SET answered_at = 1 WHERE id = ?", (row_id,))
    later(clocks, MISS_SECONDS)
    assert book.sweep() == 0


def test_the_time_the_gateway_is_down_or_the_mac_sleeps_does_not_count(ledger):
    book, queue, journal, _, clocks, running, _ = ledger
    clock = clocks[0]
    row(queue, journal)
    book.sweep()
    clock.advance(MISS_SECONDS)  # asleep: the wall clock ran, the monotonic one did not
    assert book.sweep() == 0
    running["on"] = False
    later(clocks, MISS_SECONDS)
    assert book.sweep() == 0
    running["on"] = True
    assert book.sweep() == 0  # counted again from now
    later(clocks, MISS_SECONDS)
    assert book.sweep() == 1


def test_an_old_row_or_one_whose_run_finished_is_never_a_miss(ledger):
    book, queue, journal, conn, clocks, _, _ = ledger
    old = row(queue, journal, 1, 10)
    finished = row(queue, journal, 2, 11)
    conn.execute("UPDATE host_message SET created_at = created_at - 30 * 86400 WHERE id = ?", (old,))  # from v2 days
    conn.execute(
        "INSERT INTO host_run(run_id, boot_id, host_message_id, expires_at, ended_at, succeeded) "
        "VALUES ('r', 'b', ?, 0, 1, 1)",
        (finished,),
    )
    book.sweep()
    later(clocks, MISS_SECONDS)
    assert book.sweep() == 0
    assert told(conn) == []
