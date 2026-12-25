"""Channel mode (v3 phase 1b-2): a person's text that no run answered is told to the person, once."""

import json
import sqlite3
from zoneinfo import ZoneInfo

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
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers(), clock=clock)
    events = EventLog(conn)
    running = {"on": True}
    book = Ledger(conn, journal, Outbox(conn, None, events), cfg.locale, events, lambda: running["on"],
                  clock=clock, mono=mono, boot=lambda: "boot-now-1",
                  quiet=cfg.quiet_hours, zone=ZoneInfo("Europe/Berlin"))  # fmt: skip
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


@pytest.mark.parametrize(("boot", "misses"), [("boot-now-1", 0), ("boot-dead-0", 1)], ids=["running", "dead"])
def test_a_running_turns_row_is_not_a_miss(ledger, boot, misses):
    """A run of a gateway that died runs no more, however long its registration lasts."""
    book, queue, journal, conn, clocks, _, _ = ledger
    row_id = row(queue, journal)
    book.sweep()
    conn.execute(
        "INSERT INTO host_run(run_id, boot_id, host_message_id, expires_at) VALUES ('r', ?, ?, ?)",
        (boot, row_id, clocks[0].now + 2 * MISS_SECONDS),
    )
    later(clocks, MISS_SECONDS)
    assert book.sweep() == misses
    assert len(told(conn)) == misses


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


def test_a_replayed_row_is_not_a_miss_while_its_replay_can_still_answer(ledger):
    book, queue, journal, conn, clocks, _, _ = ledger
    row_id = row(queue, journal)
    book.sweep()
    later(clocks, MISS_SECONDS - 60)
    conn.execute("UPDATE host_message SET replayed_at = ? WHERE id = ?", (clocks[0].now, row_id))
    later(clocks, 60)
    assert book.sweep() == 0
    later(clocks, MISS_SECONDS - 60)
    assert book.sweep() == 1


async def test_a_miss_whose_run_died_with_the_gateway_starts_the_persons_conversation_afresh(ledger):
    book, queue, journal, conn, clocks, _, cfg = ledger
    resets = []

    async def reset(key):
        resets.append(key)
        return True

    book.reset = reset
    row_id = row(queue, journal, thread=77)
    conn.execute(
        "INSERT INTO host_run(run_id, boot_id, host_message_id, expires_at) VALUES ('r', 'boot-dead-0', ?, 0)",
        (row_id,),
    )  # OpenClaw gave up resuming it: the session may be tombstoned
    book.sweep()
    later(clocks, MISS_SECONDS)
    assert book.sweep() == 1
    ((_, payload),) = told(conn)
    assert payload["text"] == cfg.locale.text("conversation_reset")
    await book.reset_sessions()
    assert resets == [f"agent:main:telegram:direct:{MEMBER}:thread:{MEMBER}:77"]
    await book.reset_sessions()
    assert len(resets) == 1
    assert "session_reset" in EventLog(conn).kinds()


async def test_a_session_reset_that_fails_is_tried_again(ledger):
    book, queue, journal, conn, clocks, _, _ = ledger
    outcomes = [False, True]
    resets = []

    async def reset(key):
        resets.append(key)
        return outcomes.pop(0)

    book.reset = reset
    row_id = row(queue, journal)
    conn.execute(
        "INSERT INTO host_run(run_id, boot_id, host_message_id, expires_at) VALUES ('r', 'boot-dead-0', ?, 0)",
        (row_id,),
    )
    book.sweep()
    later(clocks, MISS_SECONDS)
    book.sweep()
    await book.reset_sessions()
    await book.reset_sessions()
    await book.reset_sessions()
    assert resets == [f"agent:main:telegram:direct:{MEMBER}"] * 2


async def test_a_reset_the_person_was_told_of_outlives_a_restart_of_core(ledger):
    """#298: they read that the conversation starts afresh, and Core stopped before the gateway did it."""
    book, queue, journal, conn, clocks, running, cfg = ledger
    resets = []

    async def reset(key):
        resets.append(key)
        return True

    book.reset = reset
    row_id = row(queue, journal)
    conn.execute(
        "INSERT INTO host_run(run_id, boot_id, host_message_id, expires_at) VALUES ('r', 'boot-dead-0', ?, 0)",
        (row_id,),
    )
    book.sweep()
    later(clocks, MISS_SECONDS)
    book.sweep()
    again = Ledger(conn, journal, book.outbox, cfg.locale, book.events, lambda: running["on"], clock=clocks[0],
                   mono=clocks[1], boot=lambda: "boot-now-1", reset=reset,
                   quiet=cfg.quiet_hours, zone=ZoneInfo("Europe/Berlin"))  # fmt: skip
    running["on"] = False
    await again.reset_sessions()
    assert resets == []  # no gateway to ask
    running["on"] = True
    conn.execute(  # the person wrote again, and their turn runs on that session
        "INSERT INTO host_run(run_id, boot_id, chat_id, expires_at) VALUES ('live', 'boot-now-1', ?, ?)",
        (MEMBER, clocks[0].now + 60),
    )
    await again.reset_sessions()
    assert resets == []
    conn.execute("UPDATE host_run SET ended_at = 1 WHERE run_id = 'live'")
    await again.reset_sessions()
    await again.reset_sessions()
    assert resets == [f"agent:main:telegram:direct:{MEMBER}"]


def test_a_lost_press_is_told_in_the_topic_of_its_button(ledger):
    """#384: the topic of a pressed quick answer is in the message that carries the button."""
    book, queue, journal, conn, clocks, _, _ = ledger
    button = {"message_id": 10, "chat": {"id": MEMBER}, "message_thread_id": 77, "is_topic_message": True}
    press = {"id": "cb", "from": {"id": MEMBER}, "message": button, "data": "klepa:x"}
    journal.append_batch([{"update_id": 1, "callback_query": press}], "t")
    queue.enqueue(1, MEMBER, 10, MEMBER, 1)
    book.sweep()
    later(clocks, MISS_SECONDS)
    assert book.sweep() == 1
    ((_, payload),) = told(conn)
    assert payload["thread"] == 77


def test_a_miss_is_marked_only_with_its_note(ledger, monkeypatch):
    book, queue, journal, conn, clocks, _, _ = ledger
    row_id = row(queue, journal)
    book.sweep()
    later(clocks, MISS_SECONDS)

    def full(*args, **kwargs):
        raise sqlite3.OperationalError("database or disk is full")

    with monkeypatch.context() as failing:
        failing.setattr(book.outbox, "enqueue_text", full)
        with pytest.raises(sqlite3.OperationalError):
            book.sweep()
    assert conn.execute("SELECT missed_at FROM host_message WHERE id = ?", (row_id,)).fetchone()[0] is None
    assert book.sweep() == 1
    assert len(told(conn)) == 1


async def test_a_died_run_resets_the_members_own_session(ledger):
    from klepa_core.host.agents import Agents

    book, queue, journal, conn, clocks, _, _ = ledger
    resets = []

    async def reset(key):
        resets.append(key)
        return True

    book.reset, book.agents = reset, Agents({MEMBER: "m1"})
    row_id = row(queue, journal)
    conn.execute(
        "INSERT INTO host_run(run_id, boot_id, host_message_id, expires_at) VALUES ('r', 'boot-dead-0', ?, 0)",
        (row_id,),
    )
    book.sweep()
    later(clocks, MISS_SECONDS)
    assert book.sweep() == 1
    await book.reset_sessions()
    assert resets == [f"agent:m1:telegram:direct:{MEMBER}"]


async def test_the_workspaces_are_looked_after_before_anybody_is_told_lost_and_only_while_the_gateway_runs(ledger):
    """#969: before the gateway runs a new member's workspace is not made yet."""
    import asyncio

    book, queue, journal, conn, clocks, running, _ = ledger
    row_id = row(queue, journal)
    book.sweep()
    later(clocks, MISS_SECONDS)
    looks = []

    def mend():
        looks.append(told(conn))
        conn.execute("UPDATE host_message SET answered_at = 1 WHERE id = ?", (row_id,))

    async def once():
        stop = asyncio.Event()
        loop = asyncio.create_task(book.run(stop))
        await asyncio.sleep(0)
        stop.set()
        await loop

    book.mend = mend
    running["on"] = False
    await once()
    assert looks == []
    running["on"] = True
    book._first_seen[row_id] = clocks[1]() - MISS_SECONDS
    await once()
    assert (looks, told(conn)) == ([[]], [])
