"""Stage 4b, part 1: a reminder comes with Done / In an hour and comes again until someone marks it done (the owner,
2026-12-04)."""

import json
import re
from datetime import date, datetime, time

import pytest

from helpers import MEMBER, OWNER
from klepa_core import matters
from klepa_core.recurrence import Rule
from klepa_core.reminders import ReminderRefused
from test_reminders import ZONE, at, make, setup  # noqa: F401  (setup is a fixture)


def messages(conn):
    """The reminder sends, in order: (key, chat, text, button texts)."""
    rows = conn.execute(
        "SELECT idempotency_key, chat_id, payload FROM outbound WHERE idempotency_key LIKE 'reminder:%' ORDER BY id"
    ).fetchall()
    out = []
    for row in rows:
        payload = json.loads(row["payload"])
        buttons = [b["text"] for line in payload.get("reply_markup", {}).get("inline_keyboard", []) for b in line]
        out.append((row["idempotency_key"], row["chat_id"], payload["text"], buttons))
    return out


def delivered(conn, key, telegram_id):
    conn.execute(
        "UPDATE outbound SET state = 'CONFIRMED', telegram_message_id = ? WHERE idempotency_key = ?", (telegram_id, key)
    )


def button(conn, key, prefix):
    return conn.execute(
        "SELECT * FROM button_action WHERE outbound_key = ? AND action LIKE ?", (key, prefix + "%")
    ).fetchone()


def edits(conn):
    rows = conn.execute(
        "SELECT idempotency_key, chat_id, payload FROM outbound WHERE method = 'editMessageReplyMarkup' ORDER BY id"
    ).fetchall()
    return [(row["chat_id"], json.loads(row["payload"])["reply_markup"]["inline_keyboard"]) for row in rows]


def test_a_reminder_comes_with_done_and_later(setup):  # noqa: F811
    reminders, conn, clock, _ = setup
    make(reminders)
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    [(key, chat, text, buttons)] = messages(conn)
    assert (key, chat, text, buttons) == (
        "reminder:1:owner",
        OWNER,
        "Reminder: pay the bill",
        ["✅ Done", "⏰ In an hour"],
    )
    assert conn.execute("SELECT COUNT(*) FROM button_action WHERE outbound_key = ?", (key,)).fetchone()[0] == 2
    payload = json.loads(conn.execute("SELECT payload FROM outbound WHERE idempotency_key = ?", (key,)).fetchone()[0])
    datas = [b["callback_data"] for row in payload["reply_markup"]["inline_keyboard"] for b in row]
    assert all(re.fullmatch(r"klepa:[0-9a-f]{32}", data) for data in datas)


def test_one_set_without_repeats_comes_once_without_buttons(setup):  # noqa: F811
    reminders, conn, clock, _ = setup
    make(reminders, until_done=False)
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    at(clock, 2027, 1, 15, 12, 0, 1)
    reminders.repeat_due()
    assert [buttons for *_, buttons in messages(conn)] == [[]]


def test_not_pressed_it_comes_again_hourly_three_times_at_most(setup):  # noqa: F811
    reminders, conn, clock, _ = setup
    make(reminders)
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    delivered(conn, "reminder:1:owner", 500)
    at(clock, 2027, 1, 15, 10, 30)
    assert reminders.repeat_due() == 0
    for hour, message in ((11, 501), (12, 502), (13, 503)):
        at(clock, 2027, 1, 15, hour, 0, 2)
        assert reminders.repeat_due() == 1
        delivered(conn, messages(conn)[-1][0], message)
    at(clock, 2027, 1, 15, 18)
    assert reminders.repeat_due() == 0
    sends = messages(conn)
    assert [key for key, *_ in sends] == [
        "reminder:1:owner",
        "reminder:1:owner:1",
        "reminder:1:owner:2",
        "reminder:1:owner:3",
    ]
    assert sends[-1][3] == ["✅ Done"]  # the last one: nothing later to put it off to
    # each repeat leaves the message before it in sight, its buttons disabled, none marked
    assert [line for _, keyboard in edits(conn) for line in keyboard] == [
        [{"text": "✅ Done", "disabled": {}}, {"text": "⏰ In an hour", "disabled": {}}]
    ] * 3


def test_a_repeat_due_in_quiet_hours_waits_for_their_end(setup):  # noqa: F811
    reminders, _conn, clock, _ = setup
    make(reminders, when=time(22, 30))
    at(clock, 2027, 1, 15, 22, 30, 1)
    reminders.fire_due()
    at(clock, 2027, 1, 15, 23, 30, 1)
    assert reminders.repeat_due() == 0
    at(clock, 2027, 1, 16, 8, 0, 1)
    assert reminders.repeat_due() == 1


def test_done_by_one_closes_it_for_both(setup):  # noqa: F811
    reminders, conn, clock, _ = setup
    make(reminders, recipients=("owner", "member"))
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    delivered(conn, "reminder:1:owner", 500)
    delivered(conn, "reminder:1:member", 600)
    assert reminders.marked(button(conn, "reminder:1:member", "reminder_done:"), "member") is True
    assert edits(conn) == [
        (
            OWNER,
            [[{"text": "✓ Member", "disabled": {}, "style": "success"}, {"text": "⏰ In an hour", "disabled": {}}]],
        ),
        (MEMBER, [[{"text": "✓ Done", "disabled": {}, "style": "success"}, {"text": "⏰ In an hour", "disabled": {}}]]),
    ]
    assert conn.execute("SELECT done_by FROM item_done").fetchone()[0] == "member"
    at(clock, 2027, 1, 15, 12)
    assert reminders.repeat_due() == 0
    assert reminders.marked(button(conn, "reminder:1:owner", "reminder_done:"), "owner") is False  # spent


def test_later_puts_it_off_an_hour_from_the_press(setup):  # noqa: F811
    reminders, conn, clock, _ = setup
    make(reminders)
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    delivered(conn, "reminder:1:owner", 500)
    at(clock, 2027, 1, 15, 10, 40)
    assert reminders.marked(button(conn, "reminder:1:owner", "reminder_later:"), "owner") is True
    assert edits(conn) == [
        (OWNER, [[{"text": "✅ Done", "disabled": {}}, {"text": "✓ In an hour", "disabled": {}, "style": "success"}]])
    ]
    at(clock, 2027, 1, 15, 11, 30)
    assert reminders.repeat_due() == 0
    at(clock, 2027, 1, 15, 11, 40, 1)
    assert reminders.repeat_due() == 1


def test_only_a_recipient_may_press(setup):  # noqa: F811
    reminders, conn, clock, _ = setup
    make(reminders)
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    assert reminders.marked(button(conn, "reminder:1:owner", "reminder_done:"), "member") is False
    assert conn.execute("SELECT COUNT(*) FROM item_done").fetchone()[0] == 0


def test_a_cancel_stops_the_repeats(setup):  # noqa: F811
    reminders, _conn, clock, _ = setup
    created = make(reminders)
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    reminders.cancel("owner", created.id)
    at(clock, 2027, 1, 15, 11, 0, 1)
    assert reminders.repeat_due() == 0


def test_a_new_occurrence_ends_the_repeats_of_the_one_before(setup):  # noqa: F811
    reminders, conn, clock, _ = setup
    make(reminders, rule=Rule("daily"), when=time(10), start=date(2027, 1, 15))
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    at(clock, 2027, 1, 16, 10, 0, 1)  # not pressed, its repeats missed while the Mac slept; the next day's comes
    reminders.fire_due()
    assert reminders.repeat_due() == 0  # the day before's is over, never repeated now
    rows = conn.execute("SELECT id, next_repeat_at FROM reminder_firing ORDER BY id").fetchall()
    assert rows[0]["next_repeat_at"] is None
    assert rows[1]["next_repeat_at"] is not None


# ---- the cadence the person chose (#200) ----------------------------------------------------------------------------
def cadenced(reminders, *, every, times, when=time(10), rule=None):
    return reminders.create(
        creator="owner",
        recipients=["owner"],
        text="give the dog its pill",
        rule=rule or Rule("once"),
        start=date(2027, 1, 15),
        at=when,
        exact=False,
        night_ok=False,
        private=False,
        run_id=None,
        again_every=every,
        again_times=times,
    )


def repeats_at(reminders, conn, clock, moments):
    """Step through local moments; the ones at which a repeat came."""
    came = []
    for moment in moments:
        at(clock, *moment)
        if reminders.repeat_due():
            came.append(moment)
            key = messages(conn)[-1][0]
            delivered(conn, key, 600 + len(came))
    return came


def test_daily_comes_again_at_its_time_each_day_until_done(setup):  # noqa: F811
    """The owner, 2026-12-11: a thing that is not urgent comes once a day until one of us answers."""
    reminders, conn, clock, _ = setup
    cadenced(reminders, every="day", times=None)
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    delivered(conn, "reminder:1:owner", 500)
    hours = [(2027, 1, 15, h, 0, 2) for h in (11, 12, 13, 18)]
    assert repeats_at(reminders, conn, clock, hours) == []
    days = [(2027, 1, d, 9, 59) for d in range(16, 21)] + [(2027, 1, d, 10, 0, 2) for d in range(16, 21)]
    days.sort()
    assert repeats_at(reminders, conn, clock, days) == [(2027, 1, d, 10, 0, 2) for d in range(16, 21)]
    assert all(buttons == ["✅ Done", "⏰ In an hour"] for *_, buttons in messages(conn))


def test_daily_three_times_then_stops(setup):  # noqa: F811
    reminders, conn, clock, _ = setup
    cadenced(reminders, every="day", times=3)
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    days = [(2027, 1, d, 10, 0, 2) for d in range(16, 21)]
    assert repeats_at(reminders, conn, clock, days) == days[:3]
    assert messages(conn)[-1][3] == ["✅ Done"]


def test_a_daily_repeat_held_by_quiet_hours_comes_at_their_end(setup):  # noqa: F811
    """Quiet hours 23:00-08:00: a flexible 07:30 thing comes at 08:00, and so do its daily repeats."""
    reminders, conn, clock, _ = setup
    at(clock, 2027, 1, 14, 12, 0)
    cadenced(reminders, every="day", times=None, when=time(7, 30))
    at(clock, 2027, 1, 15, 8, 0, 1)
    reminders.fire_due()
    moments = [(2027, 1, 16, 7, 30, 2), (2027, 1, 16, 8, 0, 2), (2027, 1, 17, 7, 59), (2027, 1, 17, 8, 0, 2)]
    assert repeats_at(reminders, conn, clock, moments) == [(2027, 1, 16, 8, 0, 2), (2027, 1, 17, 8, 0, 2)]


def test_a_daily_repeat_keeps_its_time_after_a_late_occurrence(setup):  # noqa: F811
    """The Mac slept: the 10:00 occurrence went at 10:20; its repeats still come at 10:00, never later each day."""
    reminders, conn, clock, _ = setup
    cadenced(reminders, every="day", times=None)
    at(clock, 2027, 1, 15, 10, 20)
    reminders.fire_due()
    moments = [(2027, 1, 16, 10, 0, 2), (2027, 1, 17, 10, 0, 2)]
    assert repeats_at(reminders, conn, clock, moments) == moments


def test_a_daily_repeat_keeps_its_time_across_the_clock_change(setup):  # noqa: F811
    reminders, conn, clock, _ = setup
    created = reminders.create(
        creator="owner", recipients=["owner"], text="water the flowers", rule=Rule("once"), start=date(2027, 3, 27),
        at=time(10), exact=False, night_ok=False, private=False, run_id=None, again_every="day", again_times=None,
    )  # fmt: skip
    assert created.id == 1
    at(clock, 2027, 3, 27, 10, 0, 1)
    reminders.fire_due()
    moments = [(2027, 3, 28, 9, 59), (2027, 3, 28, 10, 0, 2)]
    assert repeats_at(reminders, conn, clock, moments) == moments[1:]


def test_until_done_hourly_never_stops_by_count(setup):  # noqa: F811
    reminders, conn, clock, _ = setup
    cadenced(reminders, every="hour", times=None)
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    hours = [(2027, 1, 15, h, 0, 2) for h in range(11, 18)]
    assert repeats_at(reminders, conn, clock, hours) == hours


def test_the_cadence_of_a_set_reminder_changes(setup):  # noqa: F811
    """'The same for the bank ones': an hourly reminder already fired becomes daily, its open repeat with it."""
    reminders, conn, clock, _ = setup
    created = make(reminders)
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    at(clock, 2027, 1, 15, 10, 30)
    reminders.set_again("owner", created.id, "day", None)
    hours = [(2027, 1, 15, h, 0, 2) for h in (11, 12, 13, 14)] + [(2027, 1, 16, 10, 0, 2)]
    assert repeats_at(reminders, conn, clock, hours) == [(2027, 1, 16, 10, 0, 2)]
    reminders.set_again("owner", created.id, "never", None)
    assert repeats_at(reminders, conn, clock, [(2027, 1, 17, 10, 0, 2)]) == []
    assert conn.execute("SELECT until_done FROM reminder").fetchone()[0] == 0


def test_a_cadence_is_refused_when_it_makes_no_sense(setup):  # noqa: F811
    import pytest

    from klepa_core.reminders import ReminderRefused

    reminders, *_ = setup
    created = make(reminders)
    with pytest.raises(ReminderRefused):
        reminders.set_again("owner", created.id, "weekly", None)
    with pytest.raises(ReminderRefused):
        reminders.set_again("owner", created.id, "day", 0)
    with pytest.raises(ReminderRefused):
        reminders.set_again("member", created.id, "day", None)  # not theirs to see


# ---- review of #200 --------------------------------------------------------------------------------------------------
def test_later_on_a_daily_reminder_does_not_skip_a_day(setup):  # noqa: F811
    reminders, conn, clock, _ = setup
    cadenced(reminders, every="day", times=None)
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    delivered(conn, "reminder:1:owner", 500)
    at(clock, 2027, 1, 15, 10, 5)
    assert reminders.marked(button(conn, "reminder:1:owner", "reminder_later:"), "owner")
    moments = [(2027, 1, 15, 11, 5, 2), (2027, 1, 16, 10, 0, 2), (2027, 1, 17, 10, 0, 2)]
    assert repeats_at(reminders, conn, clock, moments) == moments


def test_after_never_a_later_press_comes_once_and_stops(setup):  # noqa: F811
    reminders, conn, clock, _ = setup
    created = cadenced(reminders, every="day", times=None)
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    delivered(conn, "reminder:1:owner", 500)
    reminders.set_again("owner", created.id, "never", None)
    at(clock, 2027, 1, 15, 10, 5)
    assert reminders.marked(button(conn, "reminder:1:owner", "reminder_later:"), "owner")
    moments = [(2027, 1, 15, 11, 5, 2), (2027, 1, 16, 10, 0, 2), (2027, 1, 17, 10, 0, 2)]
    assert repeats_at(reminders, conn, clock, moments) == moments[:1]
    assert messages(conn)[-1][3] == ["✅ Done"]


def test_a_daily_change_brings_back_an_occurrence_whose_repeats_ran_out(setup):  # noqa: F811
    """The pill's three hourly repeats went unanswered; 'make it daily until done' must not be an empty promise."""
    reminders, conn, clock, _ = setup
    created = make(reminders)
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    hours = [(2027, 1, 15, h, 0, 2) for h in (11, 12, 13)]
    assert repeats_at(reminders, conn, clock, hours) == hours
    at(clock, 2027, 1, 15, 15, 0)
    assert reminders.set_again("owner", created.id, "day", None) == "now"
    moments = [(2027, 1, 16, 10, 0, 2), (2027, 1, 17, 10, 0, 2)]
    assert repeats_at(reminders, conn, clock, moments) == moments


def test_a_change_for_a_one_off_marked_done_is_refused(setup):  # noqa: F811
    import pytest

    from klepa_core.reminders import ReminderRefused

    reminders, conn, clock, _ = setup
    created = make(reminders)
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    delivered(conn, "reminder:1:owner", 500)
    assert reminders.marked(button(conn, "reminder:1:owner", "reminder_done:"), "owner")
    with pytest.raises(ReminderRefused, match="done"):
        reminders.set_again("owner", created.id, "day", None)


def test_a_change_for_a_reminder_with_nothing_open_applies_from_its_next_time(setup):  # noqa: F811
    reminders, *_ = setup
    created = make(reminders, rule=Rule("daily"))
    assert reminders.set_again("owner", created.id, "day", None) == "next time"


def test_a_late_first_send_is_not_followed_by_a_repeat_minutes_later(setup):  # noqa: F811
    """The Mac slept through 10:00 and woke at 09:40 the next day: the repeat waits for the day after."""
    reminders, conn, clock, _ = setup
    cadenced(reminders, every="day", times=None)
    at(clock, 2027, 1, 16, 9, 40)
    reminders.fire_due()
    moments = [(2027, 1, 16, 10, 0, 2), (2027, 1, 17, 10, 0, 2)]
    assert repeats_at(reminders, conn, clock, moments) == moments[1:]


def test_times_must_be_a_number_not_a_yes(setup):  # noqa: F811
    import pytest

    from klepa_core.reminders import ReminderRefused

    reminders, *_ = setup
    with pytest.raises(ReminderRefused):
        cadenced(reminders, every="day", times=True)


def test_fewer_times_while_it_repeats_stops_it_and_says_so(setup):  # noqa: F811
    """Re-review of #200: 'only twice' after two repeats of a one-off stops it, never refused as done."""
    reminders, conn, clock, _ = setup
    created = make(reminders)
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    hours = [(2027, 1, 15, h, 0, 2) for h in (11, 12)]
    assert repeats_at(reminders, conn, clock, hours) == hours
    at(clock, 2027, 1, 15, 12, 30)
    assert reminders.set_again("owner", created.id, "hour", 2) == "stopped"
    assert repeats_at(reminders, conn, clock, [(2027, 1, 15, 13, 0, 2)]) == []
    assert conn.execute("SELECT again_times FROM reminder").fetchone()[0] == 2


def test_never_while_it_repeats_says_it_stopped(setup):  # noqa: F811
    reminders, _conn, clock, _ = setup
    created = make(reminders)
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    assert reminders.set_again("owner", created.id, "never", None) == "stopped"


def test_a_missed_one_off_is_refused_as_missed(setup):  # noqa: F811
    import pytest

    from klepa_core.reminders import ReminderRefused

    reminders, _conn, clock, _ = setup
    created = make(reminders)
    at(clock, 2027, 1, 17, 10, 0)  # the Mac slept two days: it was missed
    reminders.fire_due()
    with pytest.raises(ReminderRefused, match="missed"):
        reminders.set_again("owner", created.id, "day", None)


def on_message(conn, key):
    """The buttons of the message sent under `key` as they stand after every edit of it."""
    [message] = conn.execute("SELECT telegram_message_id FROM outbound WHERE idempotency_key = ?", (key,)).fetchone()
    lines = [
        json.loads(row[0])
        for row in conn.execute(
            "SELECT payload FROM outbound WHERE method = 'editMessageReplyMarkup' ORDER BY id"
        ).fetchall()
    ]
    [*_, last] = [line for line in lines if line["message_id"] == message]
    return [b["text"] for row in last["reply_markup"]["inline_keyboard"] for b in row]


def test_an_undo_after_a_move_still_comes_again(setup):  # noqa: F811
    """#257: pills at 10:00 marked by Klepa, then moved to 11:00 from tomorrow; the mark was wrong, so today's comes
    again in an hour, as Klepa says it will."""
    reminders, conn, clock, _ = setup
    made = make(reminders, "take the pills", rule=Rule("daily"))
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    reminders.done_item("owner", 1, None, undo=False)
    reminders.move("owner", made.id, date(2027, 1, 16), time(11))
    reminders.done_item("owner", 1, date(2027, 1, 15), undo=True)
    at(clock, 2027, 1, 15, 11, 0, 2)
    assert reminders.repeat_due() == 1
    assert messages(conn)[-1][0] == "reminder:1:owner:1"


def test_an_undo_of_a_moved_one_off_does_not_bring_its_old_time_again(setup):  # noqa: F811
    reminders, _, clock, _ = setup
    made = make(reminders)
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    reminders.done_item("owner", 1, None, undo=False)
    reminders.move("owner", made.id, date(2027, 1, 20), time(10))
    with pytest.raises(ReminderRefused, match="nothing of it was marked done"):  # the move opened it already (#828)
        reminders.done_item("owner", 1, date(2027, 1, 15), undo=True)
    at(clock, 2027, 1, 15, 11, 0, 2)
    assert reminders.repeat_due() == 0


def test_an_undo_refused_for_a_persons_mark_names_klepas_own_last_one(setup):  # noqa: F811
    """#267 M7: the day to undo is named, so the next call can name it."""
    reminders, conn, clock, _ = setup
    make(reminders, rule=Rule("daily"))
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    reminders.done_item("owner", 1, None, undo=False)
    at(clock, 2027, 1, 16, 10, 0, 1)
    reminders.fire_due()
    delivered(conn, "reminder:2:owner", 500)
    reminders.marked(button(conn, "reminder:2:owner", "reminder_done:"), "owner")
    with pytest.raises(ReminderRefused, match=r"a person marked it done.*2027-01-15"):
        reminders.done_item("owner", 1, None, undo=True)


def test_an_older_day_opened_again_stays_quiet_while_a_newer_one_comes(setup):  # noqa: F811
    """The review of #257's fix: two days of one reminder came each hour, side by side."""
    reminders, conn, clock, _ = setup
    make(reminders, rule=Rule("daily"))
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    reminders.done_item("owner", 1, None, undo=False)
    at(clock, 2027, 1, 16, 10, 0, 1)
    reminders.fire_due()
    reminders.done_item("owner", 1, date(2027, 1, 15), undo=True)
    coming = [row[0] for row in conn.execute("SELECT id FROM reminder_firing WHERE next_repeat_at IS NOT NULL")]
    assert coming == [2]


def test_a_second_mark_after_an_undo_names_the_right_person(setup):  # noqa: F811
    """#257: Klepa marked it for one of them, opened it again, and the other had done it."""
    reminders, conn, clock, _ = setup
    make(reminders, recipients=("owner", "member"))
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    delivered(conn, "reminder:1:owner", 500)
    delivered(conn, "reminder:1:member", 600)
    reminders.done_item("owner", 1, None, undo=False)
    assert on_message(conn, "reminder:1:member")[0] == "✓ Owner"
    reminders.done_item("owner", 1, None, undo=True)
    reminders.done_item("member", 1, None, undo=False)
    assert on_message(conn, "reminder:1:member")[0] == "✓ Done"
    assert on_message(conn, "reminder:1:owner")[0] == "✓ Member"


def test_a_done_after_in_an_hour_shows_who_did_it(setup):  # noqa: F811
    """The one put it off, the other did it: the first one's message says so."""
    reminders, conn, clock, _ = setup
    make(reminders, recipients=("owner", "member"))
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    delivered(conn, "reminder:1:owner", 500)
    delivered(conn, "reminder:1:member", 600)
    reminders.marked(button(conn, "reminder:1:owner", "reminder_later:"), "owner")
    reminders.marked(button(conn, "reminder:1:member", "reminder_done:"), "member")
    assert on_message(conn, "reminder:1:owner") == ["✓ Member", "⏰ In an hour"]


def test_a_pass_that_fails_halfway_leaves_the_reminder_as_it_was(setup, monkeypatch):  # noqa: F811
    """#259: the reminder done and its item open would never be mended."""
    reminders, conn, clock, _ = setup
    made = make(reminders, until_done=False)
    conn.execute("UPDATE reminder SET fired_until = ?, next_due = 1 WHERE id = ?",
                 (datetime(2027, 1, 15, 10, tzinfo=ZONE).timestamp(), made.id))  # fmt: skip
    at(clock, 2027, 1, 15, 10, 0, 1)

    def cut(*args):
        raise RuntimeError("cut")

    monkeypatch.setattr(matters, "came_last", cut)
    with pytest.raises(RuntimeError):
        reminders.fire_due()
    assert conn.execute("SELECT state FROM reminder").fetchone()[0] == "active"
