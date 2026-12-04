"""Stage 4b, part 1: a reminder comes with Done / In an hour and comes again until someone marks it done (the owner,
2026-12-04)."""

import json
from datetime import date, time

from helpers import MEMBER, OWNER
from klepa_core.recurrence import Rule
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
    assert conn.execute("SELECT done_by FROM reminder_firing").fetchone()[0] == "member"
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
    assert conn.execute("SELECT done_by FROM reminder_firing").fetchone()[0] is None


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
