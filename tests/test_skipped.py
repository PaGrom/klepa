"""#323, the owner, 2026-12-22: after a pause of more than a day, what waited longer than a day is not answered, and
each person concerned gets one line."""

import json
from datetime import UTC, datetime, time
from zoneinfo import ZoneInfo

import pytest

from gatefakes import FakeChannel, FakeControl
from helpers import MEMBER, OWNER, Clock, host_peers
from klepa_core.db import transaction
from klepa_core.events import EventLog
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.host.queue import HostQueue
from klepa_core.host.skipped import RUN_SECONDS, Skipped
from klepa_core.host.supervisor import Supervisor

DAY = 86_400
NOON = datetime(2027, 1, 15, 12, tzinfo=UTC).timestamp()
NIGHT = datetime(2027, 1, 15, 2, tzinfo=UTC).timestamp()
WORDS = "please renew the insurance"


@pytest.fixture
def paused(core_db):
    """A pause that began four days before noon, and what people wrote in it."""
    cfg, conn, journal = core_db
    clock = Clock(NOON - 4 * DAY)
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers(), clock=clock)
    events = EventLog(conn)
    outbox = Outbox(conn, None, events)
    skipped = Skipped(conn, journal, outbox, cfg.locale, events, (time(23), time(8)), ZoneInfo("UTC"))

    def wrote(message_id, at, chat=MEMBER, thread=None, held=True):
        clock.now = at
        message = {"message_id": message_id, "date": int(at), "chat": {"id": chat}, "from": {"id": chat}, "text": WORDS}
        if thread is not None:
            message |= {"message_thread_id": thread, "is_topic_message": True}
        journal.append_batch([{"update_id": message_id, "message": message}], "t")
        queue.enqueue(message_id, chat, message_id, chat, int(at))
        if held:  # as the intake marks what comes in a pause
            conn.execute("UPDATE host_message SET spooled_at = ? WHERE message_id = ?", (at, message_id))
        return conn.execute("SELECT id FROM host_message WHERE message_id = ?", (message_id,)).fetchone()[0]

    return skipped, wrote, conn, cfg


def run(conn, row, *, ended=None, expires=2):
    conn.execute(
        "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, host_message_id, registered_at, expires_at, "
        "ended_at, succeeded) VALUES ('r', 'gone', ?, ?, ?, 1, ?, ?, ?)",
        (MEMBER, MEMBER, row, expires, ended, None if ended is None else 0),
    )


def lines(conn):
    return [
        (row["chat_id"], json.loads(row["payload"]), row["next_attempt_at"])
        for row in conn.execute("SELECT * FROM outbound WHERE idempotency_key LIKE 'skipped:%' ORDER BY chat_id")
    ]


def open_rows(conn):
    return [row[0] for row in conn.execute("SELECT message_id FROM host_message WHERE missed_at IS NULL ORDER BY 1")]


def test_what_waited_longer_than_a_day_is_skipped_and_each_person_told_once(paused):
    skipped, wrote, conn, cfg = paused
    wrote(10, NOON - 3 * DAY)
    wrote(11, NOON - 2 * DAY, thread=77)
    wrote(12, NOON - DAY - 1, chat=OWNER)
    wrote(13, NOON - DAY + 1, chat=OWNER)
    with transaction(conn):
        assert skipped.at_resume(NOON, NOON) == 3
    assert open_rows(conn) == [13]  # written in the last day: answered as ever
    told = {chat: payload for chat, payload, _ in lines(conn)}
    assert set(told) == {MEMBER, OWNER}
    assert told[MEMBER]["text"] == cfg.locale.text("skipped")
    assert "thread" not in told[MEMBER]  # Klepa's own tab: the last message's may be gone by now
    assert told[MEMBER]["reply_to"] is None
    assert WORDS not in json.dumps(told)
    with transaction(conn):
        assert skipped.at_resume(NOON, NOON) == 0  # nothing is left to skip, and nobody is told twice
    assert len(lines(conn)) == 2


def test_nothing_is_skipped_when_all_of_it_is_of_the_last_day(paused):
    skipped, wrote, conn, _ = paused
    wrote(10, NOON - DAY + 300)
    assert skipped.at_resume(NOON, NOON) == 0
    assert (open_rows(conn), lines(conn)) == ([10], [])


@pytest.mark.parametrize("how", ["waits for its replay", "had a run in vain"])
def test_what_the_gateway_left_open_long_before_is_skipped_too(paused, how):
    """It broke, and days later the owner pressed Resume, or Pause and Resume: that brought the old message back."""
    skipped, wrote, conn, _ = paused
    row = wrote(10, NOON - 6 * DAY, held=how == "waits for its replay")
    if how == "had a run in vain":
        run(conn, row, ended=1)
    assert skipped.at_resume(NOON, NOON) == 1
    assert len(lines(conn)) == 1


def test_a_text_from_before_channel_mode_is_none_of_its(paused):
    """It had no answer and no mark: given up long ago, by a Core that kept neither."""
    skipped, wrote, conn, _ = paused
    wrote(10, NOON - 9 * DAY, held=False)
    assert skipped.at_resume(NOON - 4 * DAY, NOON) == 0
    assert lines(conn) == []


def test_a_text_openclaw_still_held_when_the_pause_began_is_skipped(paused):
    skipped, wrote, conn, _ = paused
    wrote(10, NOON - 4 * DAY - 3600, held=False)
    assert skipped.at_resume(NOON - 4 * DAY, NOON) == 1
    assert len(lines(conn)) == 1


def test_one_line_stands_for_what_grows_old_the_same_day(paused):
    """The gateway does not come up, and the owner presses Resume again and again."""
    skipped, wrote, conn, _ = paused
    for hour in range(4):
        wrote(10 + hour, NOON - 2 * DAY + 3600 * hour)
    for hour in range(4):
        assert skipped.at_resume(NOON, NOON - DAY + 3600 * hour + 1) == 1
    assert len(lines(conn)) == 1
    wrote(20, NOON)
    assert skipped.at_resume(NOON + 2 * DAY, NOON + 2 * DAY) == 1
    assert len(lines(conn)) == 2


def test_a_message_a_turn_answers_right_now_is_left_to_it(paused):
    skipped, wrote, conn, _ = paused
    run(conn, wrote(10, NOON - 2 * DAY), expires=NOON + 60)
    assert skipped.at_resume(NOON, NOON) == 0
    assert (open_rows(conn), lines(conn)) == ([10], [])


def test_a_file_that_is_still_read_has_its_turn_when_it_is(paused):
    skipped, wrote, conn, _ = paused
    row = wrote(10, NOON - 2 * DAY)
    conn.execute("UPDATE host_message SET kind = 'attachment' WHERE id = ?", (row,))
    skipped.read = lambda batch: False
    assert skipped.at_resume(NOON, NOON) == 0
    assert lines(conn) == []
    skipped.read = lambda batch: batch["id"] == row
    assert skipped.at_resume(NOON, NOON) == 1


def test_a_person_who_writes_in_the_night_reads_the_line_before_the_answer(paused):
    skipped, wrote, conn, cfg = paused
    wrote(10, NIGHT - 2 * DAY)
    wrote(11, NIGHT - 2 * DAY, chat=OWNER)
    skipped.at_resume(NIGHT, NIGHT)
    queue = HostQueue(conn, skipped.journal, cfg.members_by_telegram_id(), host_peers())
    queue.wrote = skipped.wrote
    queue.enqueue(10, MEMBER, 10, MEMBER, int(NIGHT))  # an old one OpenClaw hands over again: nobody wrote
    assert all(when is not None for _, _, when in lines(conn))
    queue.enqueue(12, MEMBER, 12, MEMBER, int(NIGHT + 3600))
    at = {chat: when for chat, _, when in lines(conn)}
    assert at == {MEMBER: None, OWNER: datetime(2027, 1, 15, 8, tzinfo=UTC).timestamp()}


def test_at_night_the_line_goes_before_the_answer_to_a_file_still_being_read(paused):
    skipped, wrote, conn, _ = paused
    wrote(10, NIGHT - 2 * DAY)
    row = wrote(11, NIGHT - 2 * DAY)
    conn.execute("UPDATE host_message SET kind = 'attachment' WHERE id = ?", (row,))
    skipped.read = lambda batch: False
    assert skipped.at_resume(NIGHT - 3 * DAY, NIGHT) == 1
    assert [when for _, _, when in lines(conn)] == [None]


def test_a_skipped_turn_that_died_with_its_gateway_resets_its_session(paused):
    skipped, wrote, conn, _ = paused
    row = wrote(10, NOON - 2 * DAY, thread=77)
    run(conn, row)
    skipped.at_resume(NOON, NOON)
    [key] = conn.execute("SELECT key FROM host_setting WHERE key LIKE 'reset_session:%'").fetchone()
    assert key.endswith(f":{MEMBER}:thread:{MEMBER}:77")


def test_a_conversation_that_went_on_since_is_not_reset(paused):
    skipped, wrote, conn, _ = paused
    run(conn, wrote(10, NOON - 2 * DAY))
    conn.execute(
        "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, registered_at, expires_at, ended_at, succeeded) "
        "VALUES ('later', 'now', ?, ?, 5, 6, 6, 1)",
        (MEMBER, MEMBER),
    )
    assert skipped.at_resume(NOON - 4 * DAY, NOON) == 1
    assert conn.execute("SELECT 1 FROM host_setting WHERE key LIKE 'reset_session:%'").fetchone() is None


def test_at_night_the_line_waits_for_the_morning_unless_an_answer_comes_anyway(paused):
    skipped, wrote, conn, _ = paused
    wrote(10, NIGHT - 2 * DAY)
    wrote(11, NIGHT - 2 * DAY, chat=OWNER)
    wrote(12, NIGHT - 600, chat=OWNER)
    skipped.at_resume(NIGHT, NIGHT)
    at = {chat: when for chat, _, when in lines(conn)}
    assert at == {MEMBER: datetime(2027, 1, 15, 8, tzinfo=UTC).timestamp(), OWNER: None}


def test_a_files_answer_is_left_out_with_the_words_that_go_with_it(paused):
    skipped, wrote, conn, _ = paused
    files, words = wrote(10, NOON - 2 * DAY), wrote(11, NOON - 2 * DAY + 5)
    conn.execute("UPDATE host_message SET kind = 'attachment' WHERE id = ?", (files,))
    conn.execute("UPDATE host_message SET joined_to = ? WHERE id = ?", (files, words))
    assert skipped.at_resume(NOON, NOON) == 1
    assert open_rows(conn) == []
    assert len(lines(conn)) == 1


@pytest.mark.parametrize("pause", [True, False], ids=["after a pause", "after the gateway broke"])
def test_resume_skips_before_it_gives_the_rest_new_time(paused, monkeypatch, pause):
    skipped, wrote, conn, cfg = paused
    wrote(10, NOON - 2 * DAY)
    wrote(11, NOON - 600)
    queue = HostQueue(conn, skipped.journal, cfg.members_by_telegram_id(), host_peers())
    supervisor = Supervisor(conn, queue, EventLog(conn), control=FakeControl(), channel=FakeChannel())
    supervisor.skip_old = skipped.at_resume
    monkeypatch.setattr("klepa_core.host.supervisor.time.time", lambda: NOON)
    if pause:
        supervisor.pause()
        conn.execute("UPDATE host_setting SET value = ? WHERE key = 'paused_at'", (str(NOON - 3 * DAY),))
    supervisor.resume()
    supervisor.resume()
    assert open_rows(conn) == [11]
    spooled = dict(conn.execute("SELECT message_id, spooled_at FROM host_message").fetchall())
    assert spooled == {10: NOON - 2 * DAY, 11: NOON}
    assert len(lines(conn)) == 1


def test_every_language_says_it_without_a_name():
    from klepa_core.locale import available_locales, load_locale

    for code in available_locales():
        text = load_locale(code).text("skipped")
        assert "{" not in text
        assert 40 < len(text) < 200


@pytest.mark.parametrize(("boot", "skipped_now"), [("gone", 0), ("boot-newer-1", 1)], ids=["lives", "died"])
def test_an_old_message_is_left_only_to_a_turn_that_still_runs(paused, boot, skipped_now):
    """The run's registration outlasts its gateway: the turn of a dead one answers nothing."""
    skipped, wrote, conn, _ = paused
    row = wrote(10, NOON - 3 * DAY)
    run(conn, row, expires=NOON + 300)
    skipped.boot = lambda: boot
    with transaction(conn):
        assert skipped.at_resume(NOON, NOON) == skipped_now
    assert len(lines(conn)) == skipped_now


# ---- #714: the gateway is back by itself, and nobody pressed Resume ----
def test_the_first_look_passes_over_what_was_given_up_before(paused):
    """At the update to it, the database may hold rows of weeks ago: their people heard nothing then, and hear nothing
    now."""
    skipped, wrote, conn, _ = paused
    wrote(10, NOON - 3 * DAY)
    assert skipped.sweep(NOON) == 0
    assert skipped.sweep(NOON + 5) == 0
    assert (lines(conn), open_rows(conn)) == ([], [10])


def test_what_is_open_for_over_a_day_is_told_without_anybodys_press(paused):
    skipped, wrote, conn, cfg = paused
    skipped.sweep(NOON - 4 * DAY)
    wrote(10, NOON - 3 * DAY)
    wrote(11, NOON - DAY + 60)
    assert skipped.sweep(NOON) == 1
    assert skipped.sweep(NOON + 5) == 0
    [(chat, payload, held)] = lines(conn)
    assert (chat, payload["text"], held) == (MEMBER, cfg.locale.text("skipped"), None)
    assert open_rows(conn) == [11]
    assert skipped.sweep(NOON + 120) == 1  # the other is a day old now: the line stands for it too
    assert len(lines(conn)) == 1


def test_a_turn_a_dead_gateway_left_has_its_time_before_the_line(paused):
    """OpenClaw may still deliver its answer (#759)."""
    skipped, wrote, conn, _ = paused
    skipped.sweep(NOON - 4 * DAY)
    run(conn, wrote(10, NOON - 3 * DAY))
    over = [False]
    skipped.settled = lambda: over[0]
    assert skipped.sweep(NOON) == 0
    over[0] = True
    assert skipped.sweep(NOON + 120) == 1


def test_an_old_text_openclaw_was_just_given_is_left_to_its_turn(paused):
    """Telegram keeps a message for a day: one written then may come only now, and OpenClaw starts its turn next."""
    skipped, wrote, conn, _ = paused
    skipped.sweep(NOON - 4 * DAY)
    row = wrote(10, NOON - DAY - 60, held=False)
    conn.execute("UPDATE host_message SET created_at = ? WHERE id = ?", (NOON - 1, row))
    assert skipped.sweep(NOON) == 0
    run(conn, row, ended=NOON + 3)  # it was in vain: nothing answers one of days ago any more
    assert skipped.sweep(NOON + 5) == 1


def test_the_line_waits_for_the_morning_when_only_a_dead_turn_is_left(paused):
    """Its answer may come and mostly does not: that is no reason to wake anybody."""
    skipped, wrote, conn, _ = paused
    skipped.sweep(NIGHT - 5 * DAY)
    wrote(10, NIGHT - 3 * DAY)
    run(conn, wrote(11, NIGHT - 3 * DAY + 5))
    skipped.settled = lambda: False
    assert skipped.sweep(NIGHT) == 1
    [(_, _, held)] = lines(conn)
    assert held is not None


def test_a_turn_that_slept_with_the_mac_has_some_minutes_to_end(paused):
    """The same gateway, days later: by the clock its registration is over, and it may still answer."""
    skipped, wrote, conn, _ = paused
    skipped.mono, skipped.boot = Clock(0.0), lambda: "gone"  # the boot of `run`
    skipped.sweep(NOON - 4 * DAY)
    run(conn, wrote(10, NOON - 3 * DAY))
    assert skipped.sweep(NOON) == 0
    skipped.mono.advance(RUN_SECONDS - 1)
    assert skipped.sweep(NOON + RUN_SECONDS - 1) == 0
    skipped.mono.advance(1)
    assert skipped.sweep(NOON + RUN_SECONDS) == 1


@pytest.mark.parametrize("kind", ["text", "attachment", "attachment whose turn died"])
def test_what_the_gateway_was_given_and_never_ran_is_told_after_a_day(paused, kind):
    """Files whose turn died with its gateway passed the ledger's day with no word to their sender (#762)."""
    skipped, wrote, conn, _ = paused
    skipped.sweep(NOON - 4 * DAY)
    row = wrote(10, NOON - 2 * DAY, held=False)
    if kind != "text":  # issued, and its start was cut
        conn.execute("UPDATE host_message SET kind = 'attachment' WHERE id = ?", (row,))
        conn.execute("INSERT INTO host_update(host_message_id, issued_at) VALUES (?, ?)", (row, NOON - 2 * DAY))
    if kind == "attachment whose turn died":
        run(conn, row, expires=NOON - DAY)
    assert skipped.sweep(NOON - DAY - 60) == 0
    assert skipped.sweep(NOON) == 1
