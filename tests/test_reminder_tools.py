"""Stage 4a: the model sets, lists, moves and cancels reminders through Core's signed tools; Core confirms each."""

import json
from datetime import time
from zoneinfo import ZoneInfo

import pytest

from helpers import MEMBER, OWNER
from klepa_core.events import EventLog
from klepa_core.host.outbox import Addendum
from klepa_core.host.tools import ToolRefused
from klepa_core.reminders import Reminders
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture)
from test_tools import NOW, read_as, store

ZONE = ZoneInfo("Europe/Berlin")  # NOW is 2027-01-15 09:00 there


@pytest.fixture
def box(mem, core_db):  # noqa: F811
    cfg = core_db[0]
    tools = mem[0]
    members = {member.person_id: member for member in cfg.members}
    tools.reminders = Reminders(
        tools.conn, tools.outbox, cfg.locale, members, ZONE, (time(23), time(8)), True, EventLog(tools.conn),
        clock=lambda: NOW,
    )  # fmt: skip
    return mem


def texts(conn, prefix):
    rows = conn.execute(
        "SELECT chat_id, payload FROM outbound WHERE idempotency_key LIKE ? ORDER BY id", (f"{prefix}%",)
    ).fetchall()
    return [(row["chat_id"], json.loads(row["payload"])["text"]) for row in rows]


def test_remind_sets_a_reminder_and_core_confirms_it(box):
    turn(box, OWNER, "run-1", "remind us at 18:30 to pay", 10)
    answer = call(box, "remind", {"text": "pay the bill", "date": "2027-01-15", "time": "18:30", "for": "both"})
    assert answer["status"] == "set"
    box[0].reminders.say_unsaid(older_than=0)
    conn = box[0].conn
    assert texts(conn, "reminder_set:") == [(OWNER, "⏰ 15.01 18:30 · for you both")]
    row = conn.execute("SELECT recipients, exact, created_by FROM reminder").fetchone()
    assert (json.loads(row["recipients"]), row["exact"], row["created_by"]) == (["owner", "member"], 1, "owner")


def test_the_model_confirms_a_reminder_in_its_own_words_without_the_time(box):
    # the old Klepa confirmed warmly, what and why; Core's footer carries the date (the owner, 2026-12-04)
    turn(box, OWNER, "run-1", "remind me at 18:30 to pay", 10)
    answer = call(box, "remind", {"text": "pay the bill", "date": "2027-01-15", "time": "18:30"})
    assert "own words" in answer["say"]
    assert "without the date or time" in answer["say"]


def test_a_part_of_the_day_and_a_bare_date_get_the_owners_times(box):
    turn(box, OWNER, "run-1", "remind me tomorrow evening", 10)
    call(box, "remind", {"text": "call mum", "date": "2027-01-16", "part": "evening"})
    call(box, "remind", {"text": "pills", "date": "2027-01-17"})
    rows = box[0].conn.execute("SELECT at_time, exact FROM reminder ORDER BY id").fetchall()
    assert [tuple(row) for row in rows] == [("19:00", 0), ("09:00", 0)]


def test_a_repeated_reminder_for_another_member_by_name(box):
    turn(box, OWNER, "run-1", "remind Member every monday", 10)
    call(box, "remind", {"text": "trash", "date": "2027-01-18", "time": "19:00", "for": "member",
                         "repeat": {"kind": "weekly", "weekdays": [0]}})  # fmt: skip
    row = box[0].conn.execute("SELECT recipients, rule FROM reminder").fetchone()
    assert json.loads(row["recipients"]) == ["member"]
    assert json.loads(row["rule"])["weekdays"] == [0]


def test_a_time_core_cannot_keep_is_refused_with_why(box):
    turn(box, OWNER, "run-1", "remind me", 10)
    with pytest.raises(ToolRefused, match="passed"):
        call(box, "remind", {"text": "x", "date": "2027-01-14", "time": "10:00"})
    with pytest.raises(ToolRefused, match="no such member"):
        call(box, "remind", {"text": "x", "date": "2027-01-15", "time": "10:00", "for": "Nobody"})


def test_after_a_record_a_reminder_for_another_waits_for_the_button(box):
    turn(box, OWNER, "run-1", "remind Member what this letter says", 10)
    store(box[0].conn, "ev-letter", "owner", "letter.pdf")
    read_as(box[0].conn, "ev-letter", "Pay by Friday.")
    call(box, "get", {"id": "ev-letter"})
    answer = call(box, "remind", {"text": "pay", "date": "2027-01-15", "time": "18:00", "for": "member"})
    assert answer["status"] == "waits_for_the_persons_button"
    conn = box[0].conn
    assert conn.execute("SELECT COUNT(*) FROM reminder").fetchone()[0] == 0
    box[0].reminders.say_unsaid(older_than=0)
    [(chat, text)] = texts(conn, "reminder_ask:")
    assert chat == OWNER
    assert "pay" in text
    assert conn.execute("SELECT action FROM button_action").fetchone()[0].startswith("remind:")


def test_only_the_creators_press_sets_it(box):
    turn(box, OWNER, "run-1", "remind Member", 10)
    store(box[0].conn, "ev-letter", "owner", "letter.pdf")
    read_as(box[0].conn, "ev-letter", "Pay by Friday.")
    call(box, "get", {"id": "ev-letter"})
    call(box, "remind", {"text": "pay", "date": "2027-01-15", "time": "18:00", "for": "member"})
    box[0].reminders.say_unsaid(older_than=0)  # no answer came: the question went alone
    conn = box[0].conn
    button = conn.execute("SELECT * FROM button_action").fetchone()
    reminders = box[0].reminders
    assert not reminders.pressed(button, "member")
    assert conn.execute("SELECT COUNT(*) FROM reminder").fetchone()[0] == 0
    assert reminders.pressed(button, "owner")
    assert not reminders.pressed(conn.execute("SELECT * FROM button_action").fetchone(), "owner")  # once
    assert conn.execute("SELECT COUNT(*) FROM reminder").fetchone()[0] == 1


def test_reminders_lists_only_the_persons_own_and_those_for_them(box):
    turn(box, OWNER, "run-1", "remind", 10)
    call(box, "remind", {"text": "mine", "date": "2027-01-15", "time": "18:00"})
    turn(box, MEMBER, "run-2", "remind", 20)
    call(box, "remind", {"text": "theirs", "date": "2027-01-15", "time": "18:00"}, run_id="run-2")
    listed = call(box, "reminders", {})["reminders"]
    assert [item["text"] for item in listed] == ["mine"]


def test_cancel_and_move_by_the_tools(box):
    turn(box, OWNER, "run-1", "remind", 10)
    call(box, "remind", {"text": "dentist", "date": "2027-01-20", "time": "10:00"})
    reminder = call(box, "reminders", {})["reminders"][0]["id"]
    assert call(box, "move_reminder", {"id": reminder, "date": "2027-01-21", "time": "11:00"})["status"] == "moved"
    assert box[0].conn.execute("SELECT start_date, at_time FROM reminder").fetchone()[:] == ("2027-01-21", "11:00")
    assert call(box, "cancel_reminder", {"id": reminder})["status"] == "cancelled"
    assert call(box, "reminders", {})["reminders"] == []
    box[0].reminders.say_unsaid(older_than=0)
    assert [text for _, text in texts(box[0].conn, "reminder_done:")] == [
        "Moved the reminder: 21.01 11:00.",
        "Cancelled the reminder.",
    ]


def test_a_forwarded_message_counts_as_external_for_the_button(box):
    """The final review's I6: a forwarded text is someone else's words, as a document is."""
    turn(box, OWNER, "run-1", "remind Member tomorrow to pay account X", 10, forwarded=True)
    answer = call(box, "remind", {"text": "pay", "date": "2027-01-16", "time": "09:00", "for": "member"})
    assert answer["status"] == "waits_for_the_persons_button"


def test_the_ask_is_checked_before_it_is_sent(box):
    """The final review's I5: what Core would refuse at the press is refused at once."""
    turn(box, OWNER, "run-1", "remind Member", 10)
    store(box[0].conn, "ev-letter", "owner", "letter.pdf")
    read_as(box[0].conn, "ev-letter", "Pay by Friday.")
    call(box, "get", {"id": "ev-letter"})
    with pytest.raises(ToolRefused, match="passed"):
        call(box, "remind", {"text": "pay", "date": "2027-01-14", "time": "10:00", "for": "member"})
    assert box[0].conn.execute("SELECT COUNT(*) FROM pending_reminder").fetchone()[0] == 0


def test_a_press_too_late_says_it_could_not_set_it(box):
    """The final review's I5: a refusal at the press is told, not silent."""
    turn(box, OWNER, "run-1", "remind Member", 10)
    store(box[0].conn, "ev-letter", "owner", "letter.pdf")
    read_as(box[0].conn, "ev-letter", "Pay by Friday.")
    call(box, "get", {"id": "ev-letter"})
    call(box, "remind", {"text": "pay", "date": "2027-01-15", "time": "18:00", "for": "member"})
    box[0].reminders.say_unsaid(older_than=0)
    conn = box[0].conn
    conn.execute("UPDATE pending_reminder SET payload = json_set(payload, '$.start', '2027-01-14')")
    assert box[0].reminders.pressed(conn.execute("SELECT * FROM button_action").fetchone(), "owner")
    assert conn.execute("SELECT COUNT(*) FROM reminder").fetchone()[0] == 0
    assert [text for _, text in texts(conn, "reminder_not_set:")] == [
        "Couldn't set the reminder: that time has passed."
    ]


def test_moving_back_and_forth_is_told_each_time(box):
    """The final review's M11, and I4's "only a date keeps the time"."""
    turn(box, OWNER, "run-1", "remind", 10)
    call(box, "remind", {"text": "dentist", "date": "2027-01-20", "time": "10:00"})
    reminder = call(box, "reminders", {})["reminders"][0]["id"]
    for day in ("2027-01-21", "2027-01-22", "2027-01-21"):
        call(box, "move_reminder", {"id": reminder, "date": day})
    box[0].reminders.say_unsaid(older_than=0)
    assert len(texts(box[0].conn, "reminder_done:")) == 3
    assert box[0].conn.execute("SELECT at_time FROM reminder").fetchone()[0] == "10:00"


def test_a_time_in_quiet_hours_gets_cores_question_with_a_button(box):
    """The owner's test (2026-12-04): Klepa set 23:30 without asking. Core asks the person itself (spec 6.3), and only
    their press allows the night."""
    turn(box, OWNER, "run-1", "remind me at 23:30", 10)
    answer = call(box, "remind", {"text": "tea", "date": "2027-01-15", "time": "23:30"})
    assert answer["status"] == "waits_for_the_persons_button"
    conn = box[0].conn
    assert conn.execute("SELECT COUNT(*) FROM reminder").fetchone()[0] == 0
    box[0].reminders.say_unsaid(older_than=0)
    [(chat, text)] = texts(conn, "reminder_ask:")
    assert (chat, text) == (OWNER, "That time is in quiet hours. Set it all the same? tea · for you · 15.01 23:30")
    assert box[0].reminders.pressed(conn.execute("SELECT * FROM button_action").fetchone(), "owner")
    assert tuple(conn.execute("SELECT at_time, night_ok FROM reminder").fetchone()) == ("23:30", 1)


def test_the_model_cannot_allow_the_night_itself(box):
    turn(box, OWNER, "run-1", "remind me at 23:30", 10)
    with pytest.raises(ToolRefused, match="unknown parameters: night_ok"):
        call(box, "remind", {"text": "tea", "date": "2027-01-15", "time": "23:30", "night_ok": True})


def test_core_adds_its_confirmation_to_the_models_answer_or_says_it_alone(box):
    turn(box, OWNER, "run-1", "remind me at 18:30", 10)
    call(box, "remind", {"text": "pay", "date": "2027-01-15", "time": "18:30"})
    reminders = box[0].reminders
    assert texts(box[0].conn, "reminder_set:") == []
    assert reminders.addendum(OWNER, 10) == Addendum("⏰ 15.01 18:30 · for you")
    assert reminders.addendum(OWNER, 10) is None
    call(box, "remind", {"text": "call", "date": "2027-01-15", "time": "19:00"})
    reminders.say_unsaid(older_than=0)  # no answer came: Core says it alone
    assert texts(box[0].conn, "reminder_set:") == [(OWNER, "⏰ 15.01 19:00 · for you")]


def test_cores_question_and_its_button_join_the_models_answer(box):
    """The owner's test (2026-12-04): the question about the night came as a message of its own, and the model's answer
    under it said the reminder was set. Now the question and its button go under the model's answer, in one message,
    and the model hears it is not set."""
    turn(box, OWNER, "run-1", "remind me at 23:30", 10)
    answer = call(box, "remind", {"text": "tea", "date": "2027-01-15", "time": "23:30"})
    assert "never say it is set" in answer["say"]
    conn = box[0].conn
    assert texts(conn, "reminder_ask:") == []
    extra = box[0].reminders.addendum(OWNER, 10)
    assert extra is not None
    # the model's words say why it asks: under them Core's line is short (the owner's re-check, 2026-12-04)
    assert extra.text == "🌙 tea · for you · 15.01 23:30"
    assert extra.key.startswith("reminder_ask:")
    assert extra.markup == {
        "inline_keyboard": [[{"text": "Allow at night", "callback_data": extra.key.removeprefix("reminder_ask:")}]]
    }
    assert box[0].reminders.addendum(OWNER, 10) is None


def test_a_press_under_the_models_answer_takes_the_button_away_and_confirms_in_reply(box):
    """The model's words in that message are not Core's to rewrite (and Core keeps no host text): the press takes the
    button away and Core's footer answers it."""
    turn(box, OWNER, "run-1", "remind me at 23:30", 10)
    call(box, "remind", {"text": "tea", "date": "2027-01-15", "time": "23:30"})
    conn = box[0].conn
    extra = box[0].reminders.addendum(OWNER, 10)
    conn.execute(
        "INSERT INTO outbound(idempotency_key, origin, bot, method, chat_id, payload, state, telegram_message_id, "
        "created_at, updated_at) VALUES (?, 'host', 'family', 'sendMessage', ?, '{}', 'CONFIRMED', 555, 'x', 'x')",
        (extra.key, OWNER),
    )
    extra.placed()  # the host's message is queued: its button is live
    assert box[0].reminders.pressed(conn.execute("SELECT * FROM button_action").fetchone(), "owner")
    rows = conn.execute("SELECT method, payload FROM outbound WHERE origin = 'core' ORDER BY id").fetchall()
    sent = [(row["method"], json.loads(row["payload"])) for row in rows]
    assert sent == [
        ("editMessageReplyMarkup", {"message_id": 555}),
        ("sendMessage", {"text": "⏰ 15.01 23:30 · for you", "reply_to": 555}),
    ]


def test_the_reminders_text_is_asked_as_the_whole_message_at_the_field_itself():
    """The owner's re-check (2026-12-04): the model wrote a bare title, with the rule in the tool's
    description; the rule now sits on the field the model fills."""
    from klepa_core.host.tools import TOOLS

    [remind] = [tool for tool in TOOLS if tool.name == "remind"]
    described = remind.spec()["inputSchema"]["properties"]["text"]["description"]
    assert "never a bare title" in described
