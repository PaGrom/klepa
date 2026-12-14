"""Stage 4a: the model sets, lists, moves and cancels reminders through Core's signed tools; Core confirms each."""

import json
from datetime import time
from zoneinfo import ZoneInfo

import pytest

from helpers import MEMBER, OWNER, item_for
from klepa_core import matters
from klepa_core.events import EventLog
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


def test_the_reminders_text_is_asked_as_the_whole_message_at_the_field_itself():
    """The owner's re-check (2026-12-04): the model wrote a bare title, with the rule in the tool's
    description; the rule now sits on the field the model fills."""
    from klepa_core.host.tools import TOOLS

    [remind] = [tool for tool in TOOLS if tool.name == "remind"]
    described = remind.spec()["inputSchema"]["properties"]["text"]["description"]
    assert "as an action" in described
    assert "Reminder: <text>" in described


def after_a_letter(box):
    """The session was given a record: a reminder for another person then waits for the creator's press."""
    turn(box, OWNER, "run-1", "remind Member what this letter says", 10)
    store(box[0].conn, "ev-letter", "owner", "letter.pdf")
    read_as(box[0].conn, "ev-letter", "Pay by Friday.")
    call(box, "get", {"id": "ev-letter"})


def test_remind_sets_a_reminder_and_the_model_says_so_in_its_own_words(box):
    """The owner's re-check (2026-12-04): Core's own line read like a robot. As the old Klepa did, the model confirms
    in its own words, with the moment Core gives it; Core adds nothing."""
    turn(box, OWNER, "run-1", "remind us at 18:30 to pay", 10)
    answer = call(box, "remind", {"text": "pay the bill", "date": "2027-01-15", "time": "18:30", "for": "both"})
    assert answer["status"] == "set"
    assert answer["when"] == {"date": "2027-01-15", "weekday": "Friday", "time": "18:30", "days_from_today": 0}
    assert answer["for"] == ["Owner", "Member"]
    assert "own words" in answer["say"]
    reminders = box[0].reminders
    reminders.say_unsaid(older_than=0)
    assert reminders.addendum(OWNER, 10) is None
    conn = box[0].conn
    assert conn.execute("SELECT COUNT(*) FROM outbound").fetchone()[0] == 0
    row = conn.execute("SELECT recipients, exact, created_by FROM reminder").fetchone()
    assert (json.loads(row["recipients"]), row["exact"], row["created_by"]) == (["owner", "member"], 1, "owner")


def test_cancel_and_move_are_told_by_the_model(box):
    turn(box, OWNER, "run-1", "remind", 10)
    call(box, "remind", {"text": "dentist", "date": "2027-01-20", "time": "10:00"})
    reminder = call(box, "reminders", {})["reminders"][0]["id"]
    moved = call(box, "move_reminder", {"id": reminder, "date": "2027-01-21", "time": "11:00"})
    assert moved["status"] == "moved"
    assert moved["when"] == {"date": "2027-01-21", "weekday": "Thursday", "time": "11:00", "days_from_today": 6}
    assert box[0].conn.execute("SELECT start_date, at_time FROM reminder").fetchone()[:] == ("2027-01-21", "11:00")
    assert call(box, "cancel_reminder", {"id": reminder})["status"] == "cancelled"
    assert call(box, "reminders", {})["reminders"] == []
    box[0].reminders.say_unsaid(older_than=0)
    assert box[0].conn.execute("SELECT COUNT(*) FROM outbound").fetchone()[0] == 0


def test_moving_to_a_date_alone_keeps_the_time(box):
    """The final review's I4: only a date keeps the time."""
    turn(box, OWNER, "run-1", "remind", 10)
    call(box, "remind", {"text": "dentist", "date": "2027-01-20", "time": "10:00"})
    reminder = call(box, "reminders", {})["reminders"][0]["id"]
    for day in ("2027-01-21", "2027-01-22", "2027-01-21"):
        assert call(box, "move_reminder", {"id": reminder, "date": day})["when"]["time"] == "10:00"
    assert box[0].conn.execute("SELECT at_time FROM reminder").fetchone()[0] == "10:00"


def test_the_same_thing_asked_again_is_offered_as_a_move(box):
    """The owner's test (2026-12-04): the flowers were set for 9:00, the same was asked for later, and the model set a
    second one ("why twice?"). The same thing for the same people is not set again: the model offers to move it."""
    turn(box, OWNER, "run-1", "remind me tomorrow at 9 to water the flowers", 10)
    first = call(box, "remind", {"text": "water the flowers 🌱", "date": "2027-01-16", "time": "09:00"})
    turn(box, OWNER, "run-2", "remind me tomorrow at 20:00 to water the flowers", 11)
    asked = {"text": "Water the flowers", "date": "2027-01-16", "time": "20:00"}
    answer = call(box, "remind", asked, run_id="run-2")
    assert (answer["status"], answer["reason"], answer["id"]) == ("not_set", "already set", first["id"])
    assert answer["when"]["time"] == "09:00"
    assert "move_reminder" in answer["say"]
    assert "quiet_hours" not in answer
    conn = box[0].conn
    assert conn.execute("SELECT COUNT(*) FROM reminder").fetchone()[0] == 1
    assert call(box, "remind", asked | {"again": True}, run_id="run-2")["status"] == "set"  # both, in their words
    assert conn.execute("SELECT COUNT(*) FROM reminder").fetchone()[0] == 2


def test_the_same_thing_for_someone_else_or_after_a_cancel_is_new(box):
    turn(box, OWNER, "run-1", "remind", 10)
    first = call(box, "remind", {"text": "pills", "date": "2027-01-16", "time": "09:00"})
    assert (
        call(box, "remind", {"text": "pills", "date": "2027-01-16", "time": "10:00", "for": "member"})["status"]
        == "set"
    )
    call(box, "cancel_reminder", {"id": first["id"]})
    assert call(box, "remind", {"text": "pills", "date": "2027-01-16", "time": "11:00"})["status"] == "set"


def test_the_same_thing_moved_into_the_night_is_asked_in_one_question(box):
    """Moving to a time in quiet hours is asked together with the move: one answer of the person's allows both."""
    turn(box, OWNER, "run-1", "remind me tomorrow at 9", 10)
    first = call(box, "remind", {"text": "water the flowers", "date": "2027-01-16", "time": "09:00"})
    turn(box, OWNER, "run-2", "remind me tomorrow at 23:30", 11)
    answer = call(box, "remind", {"text": "water the flowers", "date": "2027-01-16", "time": "23:30"}, run_id="run-2")
    assert (answer["reason"], answer["quiet_hours"]) == ("already set", True)
    turn(box, OWNER, "run-3", "yes, move it", 12)
    moved = call(box, "move_reminder", {"id": first["id"], "date": "2027-01-16", "time": "23:30", "night": True},
                 run_id="run-3")  # fmt: skip
    assert moved["status"] == "moved"
    assert tuple(box[0].conn.execute("SELECT at_time, night_ok FROM reminder").fetchone()) == ("23:30", 1)


def test_a_time_in_quiet_hours_is_asked_in_words_and_not_set(box):
    """The owner's re-check (2026-12-04): no button to explain; the model asks in its own words, as the old Klepa
    did, and nothing is set or sent."""
    turn(box, OWNER, "run-1", "remind me at 23:30", 10)
    answer = call(box, "remind", {"text": "tea", "date": "2027-01-15", "time": "23:30"})
    assert (answer["status"], answer["reason"]) == ("not_set", "quiet hours")
    assert "ask the person" in answer["say"]
    conn = box[0].conn
    assert conn.execute("SELECT COUNT(*) FROM reminder").fetchone()[0] == 0
    box[0].reminders.say_unsaid(older_than=0)
    assert box[0].reminders.addendum(OWNER, 10) is None
    assert conn.execute("SELECT COUNT(*) FROM outbound").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM button_action").fetchone()[0] == 0


def test_the_night_is_set_only_after_the_persons_answer(box):
    """The model never allows the night alone (the owner's test, 2026-12-04): only after Core told it to ask, and only
    in a turn for the person's next message."""
    turn(box, OWNER, "run-1", "remind me at 23:30", 10)
    asked = {"text": "tea", "date": "2027-01-15", "time": "23:30"}
    call(box, "remind", asked)
    with pytest.raises(ToolRefused, match="ask the person"):
        call(box, "remind", asked | {"night": True})  # the same turn: the person has not answered
    turn(box, OWNER, "run-2", "yes, at night", 11)
    assert call(box, "remind", asked | {"night": True}, run_id="run-2")["status"] == "set"
    assert tuple(box[0].conn.execute("SELECT at_time, night_ok FROM reminder").fetchone()) == ("23:30", 1)


def test_the_model_cannot_allow_a_night_nobody_was_asked_about(box):
    turn(box, OWNER, "run-1", "remind me at 23:30", 10)
    with pytest.raises(ToolRefused, match="ask the person"):
        call(box, "remind", {"text": "tea", "date": "2027-01-15", "time": "23:30", "night": True})
    call(box, "remind", {"text": "tea", "date": "2027-01-15", "time": "23:30"})
    turn(box, OWNER, "run-2", "yes", 11)
    with pytest.raises(ToolRefused, match="ask the person"):  # the answer was about 23:30, not 23:45
        call(box, "remind", {"text": "tea", "date": "2027-01-15", "time": "23:45", "night": True}, run_id="run-2")
    turn(box, MEMBER, "run-3", "yes", 12)
    with pytest.raises(ToolRefused, match="ask the person"):  # another person's answer allows nothing
        call(box, "remind", {"text": "tea", "date": "2027-01-15", "time": "23:30", "night": True}, run_id="run-3")


def test_moving_into_the_night_is_asked_too(box):
    turn(box, OWNER, "run-1", "remind", 10)
    call(box, "remind", {"text": "tea", "date": "2027-01-15", "time": "20:00"})
    reminder = call(box, "reminders", {})["reminders"][0]["id"]
    asked = {"id": reminder, "date": "2027-01-15", "time": "23:30"}
    assert call(box, "move_reminder", asked)["status"] == "not_set"
    turn(box, OWNER, "run-2", "yes, at night", 11)
    assert call(box, "move_reminder", asked | {"night": True}, run_id="run-2")["status"] == "moved"
    assert tuple(box[0].conn.execute("SELECT at_time, night_ok FROM reminder").fetchone()) == ("23:30", 1)


def test_cores_question_and_its_button_join_the_models_answer(box):
    """The owner's test (2026-12-04): a question of its own and the model's answer were two messages. The button a
    reminder for another person waits for goes under the model's answer, and the model hears it is not set."""
    after_a_letter(box)
    answer = call(box, "remind", {"text": "pay", "date": "2027-01-15", "time": "18:00", "for": "member"})
    assert "never say it is set" in answer["say"]
    conn = box[0].conn
    assert texts(conn, "reminder_ask:") == []
    extra = box[0].reminders.addendum(OWNER, 10)
    assert extra is not None
    assert extra.text == "⏰ pay · Member · 15.01 18:00"
    assert extra.key.startswith("reminder_ask:")
    assert extra.markup == {
        "inline_keyboard": [[{"text": "Set it", "callback_data": extra.key.removeprefix("reminder_ask:")}]]
    }
    assert box[0].reminders.addendum(OWNER, 10) is None


def test_a_press_under_the_models_answer_greys_the_button_and_says_it_is_set(box):
    """The model's words in that message are not Core's to rewrite (and Core keeps no host text): the press greys and
    ticks the button, as every button of Core's does (#183), and Core says it is set, in reply."""
    after_a_letter(box)
    call(box, "remind", {"text": "pay", "date": "2027-01-15", "time": "18:00", "for": "member"})
    conn = box[0].conn
    extra = box[0].reminders.addendum(OWNER, 10)
    conn.execute(
        "INSERT INTO outbound(idempotency_key, origin, bot, method, chat_id, payload, state, telegram_message_id, "
        "created_at, updated_at) VALUES (?, 'host', 'family', 'sendMessage', ?, ?, 'CONFIRMED', 555, 'x', 'x')",
        (extra.key, OWNER, json.dumps({"text": "answer", "reply_markup": extra.markup})),
    )
    extra.placed(extra.key)  # the host's message is queued: its button is live
    assert box[0].reminders.pressed(conn.execute("SELECT * FROM button_action").fetchone(), "owner")
    rows = conn.execute("SELECT method, payload FROM outbound WHERE origin = 'core' ORDER BY id").fetchall()
    sent = [(row["method"], json.loads(row["payload"])) for row in rows]
    ticked = {"text": "✓ Set it", "disabled": {}, "style": "success"}
    assert sent == [
        ("editMessageReplyMarkup", {"message_id": 555, "reply_markup": {"inline_keyboard": [[ticked]]}}),
        ("sendMessage", {"text": "Done, it is set: 15.01 18:00, Member.", "reply_to": 555}),
    ]


def test_a_cancelled_reminder_can_be_brought_back(box):
    """The owner (2026-12-04): every removal can be undone."""
    turn(box, OWNER, "run-1", "cancel the dentist", 10)
    reminder = call(box, "remind", {"text": "dentist", "date": "2027-01-20", "time": "10:00"})["id"]
    call(box, "cancel_reminder", {"id": reminder})
    back = call(box, "cancel_reminder", {"id": reminder, "undo": True})
    assert (back["status"], back["when"]["date"], back["when"]["time"]) == ("restored", "2027-01-20", "10:00")
    assert [item["id"] for item in call(box, "reminders", {})["reminders"]] == [reminder]


def test_one_whose_time_has_passed_is_not_brought_back(box):
    turn(box, OWNER, "run-1", "remind", 10)
    reminder = call(box, "remind", {"text": "tea", "date": "2027-01-15", "time": "12:00"})["id"]
    call(box, "cancel_reminder", {"id": reminder})
    reminders = box[0].reminders
    reminders.clock = lambda: NOW + 6 * 3600  # 15:00 there
    with pytest.raises(ToolRefused, match="set it anew"):
        call(box, "cancel_reminder", {"id": reminder, "undo": True})


def test_the_author_is_told_when_someone_else_cancels_or_brings_back(box):
    """The owner (2026-12-04): a reminder set for another, cancelled by them, tells its author."""
    turn(box, OWNER, "run-1", "remind Member", 10)
    reminder = call(box, "remind", {"text": "trash", "date": "2027-01-20", "time": "19:00", "for": "member"})["id"]
    turn(box, MEMBER, "run-2", "cancel it", 20)
    call(box, "cancel_reminder", {"id": reminder}, run_id="run-2")
    turn(box, MEMBER, "run-3", "no, bring it back", 21)
    call(box, "cancel_reminder", {"id": reminder, "undo": True}, run_id="run-3")
    assert texts(box[0].conn, "reminder_") == [
        (OWNER, "Member cancelled your reminder: trash"),
        (OWNER, "Member brought back your reminder: trash"),
    ]


def test_the_author_is_not_told_about_their_own_cancel(box):
    turn(box, OWNER, "run-1", "remind Member", 10)
    reminder = call(box, "remind", {"text": "trash", "date": "2027-01-20", "time": "19:00", "for": "member"})["id"]
    call(box, "cancel_reminder", {"id": reminder})
    assert texts(box[0].conn, "reminder_") == []


def test_a_reminder_without_repeats_when_the_persons_habit_says_so(box):
    """Stage 4b (the owner, 2026-12-04): repeats are on unless the person's reminding habit says otherwise."""
    turn(box, OWNER, "run-1", "do not repeat small things", 10)
    habit = call(box, "learn_habit", {"kind": "reminding", "value": "do not repeat small things",
                                      "quote": "do not repeat small things"})  # fmt: skip
    assert habit["status"] == "learned"
    call(box, "remind", {"text": "tea", "date": "2027-01-15", "time": "18:00", "until_done": False})
    call(box, "remind", {"text": "pay the fine", "date": "2027-01-15", "time": "19:00"})
    rows = box[0].conn.execute("SELECT text, until_done FROM reminder ORDER BY id").fetchall()
    assert [tuple(row) for row in rows] == [("tea", 0), ("pay the fine", 1)]


# ---- stage 4b part 2: a reminder bound to its deadline's fact -------------------------------------------------------
PERMIT_SAID = "my residence permit is valid until 07.11.2027"
PERMIT_FACT = {
    "statement": "the residence permit is valid until 2027-11-07",
    "quote": "valid until 07.11.2027",
    "about": "residence permit",
    "about_type": "document",
    "field": "date",
    "what": "expiry",
    "value": "2027-11-07",
}


def test_a_reminder_set_for_a_fact_is_bound_to_its_version(box):
    turn(box, OWNER, "run-1", PERMIT_SAID, 10)
    fact = call(box, "remember", PERMIT_FACT)["fact"]
    call(box, "remind", {"text": "renew the permit", "date": "2027-10-07", "fact": fact})
    row = box[0].conn.execute("SELECT fact_key, fact_version FROM reminder").fetchone()
    assert (row["fact_key"], row["fact_version"]) == (fact.removeprefix("fact:"), 1)


def test_a_fact_the_person_cannot_see_is_refused(box):
    turn(box, MEMBER, "run-1", PERMIT_SAID, 10)
    fact = call(box, "remember", PERMIT_FACT | {"private": True}, run_id="run-1")["fact"]
    turn(box, OWNER, "run-2", "remind me", 11)
    with pytest.raises(ToolRefused, match="no such fact"):
        call(box, "remind", {"text": "renew", "date": "2027-10-07", "fact": fact}, run_id="run-2")
    assert box[0].conn.execute("SELECT COUNT(*) FROM reminder").fetchone()[0] == 0


def test_a_reminder_for_both_after_a_record_keeps_its_fact_through_the_button(box):
    turn(box, OWNER, "run-1", PERMIT_SAID, 10)
    fact = call(box, "remember", PERMIT_FACT)["fact"]
    store(box[0].conn, "ev-letter", "owner", "letter.pdf")
    read_as(box[0].conn, "ev-letter", "Valid until 07.11.2027.")
    call(box, "get", {"id": "ev-letter"})
    answer = call(box, "remind", {"text": "renew", "date": "2027-10-07", "for": "both", "fact": fact})
    assert answer["status"] == "waits_for_the_persons_button"
    box[0].reminders.say_unsaid(older_than=0)
    button = box[0].conn.execute("SELECT * FROM button_action").fetchone()
    assert box[0].reminders.pressed(button, "owner")
    row = box[0].conn.execute("SELECT fact_key, fact_version FROM reminder").fetchone()
    assert (row["fact_key"], row["fact_version"]) == (fact.removeprefix("fact:"), 1)


def test_a_thing_without_a_time_of_its_own_is_asked_by_day():
    """The owner (2026-12-09): "remind me" with forwards about checking a bank account is a when, not an at what
    time. The rule sits on the fields the model fills."""
    from klepa_core.host.tools import TOOLS

    [remind] = [tool for tool in TOOLS if tool.name == "remind"]
    spec = remind.spec()
    fields = spec["inputSchema"]["properties"]
    assert "has a time of its own" in fields["time"]["description"]
    assert "never ask for an hour" in fields["date"]["description"]
    assert "Tonight / Tomorrow / At the weekend" in fields["date"]["description"]


# ---- how a reminder comes again (#200) ------------------------------------------------------------------------------
def again_of(conn):
    return [tuple(row) for row in conn.execute("SELECT until_done, again_every, again_times FROM reminder ORDER BY id")]


def test_remind_takes_how_it_comes_again(box):
    """The owner, 2026-12-11: a thing that is not urgent comes once a day until one of us answers."""
    turn(box, OWNER, "run-1", "remind me to give the dog its pill", 10)
    answer = call(box, "remind", {"text": "dog pill", "date": "2027-01-16",
                                  "comes_again": {"every": "day", "until_done": True}})  # fmt: skip
    assert answer["comes_again"] == {"every": "day", "times": None}
    call(box, "remind", {"text": "oven", "date": "2027-01-15", "time": "18:00",
                         "comes_again": {"every": "hour", "times": 2}})  # fmt: skip
    call(box, "remind", {"text": "bins", "date": "2027-01-15", "time": "19:00"})
    call(box, "remind", {"text": "pay", "date": "2027-01-15", "time": "20:00", "comes_again": {"every": "day"}})
    # no times: three, as without comes_again; until done only when said (the review of #200)
    assert again_of(box[0].conn) == [(1, "day", None), (1, "hour", 2), (1, "hour", 3), (1, "day", 3)]


def test_a_way_of_coming_again_that_makes_no_sense_is_refused(box):
    turn(box, OWNER, "run-1", "remind me", 10)
    with pytest.raises(ToolRefused, match="every"):
        call(box, "remind", {"text": "x", "date": "2027-01-16", "comes_again": {"every": "weekly"}})
    with pytest.raises(ToolRefused, match="times"):
        call(box, "remind", {"text": "x", "date": "2027-01-16", "comes_again": {"every": "day", "times": 0}})
    with pytest.raises(ToolRefused, match="times"):
        call(box, "remind", {"text": "x", "date": "2027-01-16", "comes_again": {"every": "day", "times": True}})


def test_how_a_set_reminder_comes_again_changes_and_the_answer_says_so(box):
    """'The same for the bank ones': Klepa changes reminders already set, and says only what Core changed."""
    turn(box, OWNER, "run-1", "remind", 10)
    call(box, "remind", {"text": "bank", "date": "2027-01-20", "time": "10:00"})
    reminder = call(box, "reminders", {})["reminders"][0]
    assert reminder["again"] == {"every": "hour", "times": 3}
    answer = call(box, "comes_again", {"id": reminder["id"], "every": "day", "until_done": True})
    assert answer["status"] == "changed"
    assert answer["comes_again"] == {"every": "day", "times": None}
    assert answer["applies"] == "from its next time"  # nothing of it came yet: no promise of a repeat now
    assert call(box, "reminders", {})["reminders"][0]["again"] == {"every": "day", "times": None}
    assert call(box, "comes_again", {"id": reminder["id"], "every": "never"})["comes_again"] is None
    assert again_of(box[0].conn)[0][0] == 0


def test_another_persons_reminder_is_not_theirs_to_change(box):
    turn(box, OWNER, "run-1", "remind", 10)
    call(box, "remind", {"text": "mine", "date": "2027-01-20", "time": "10:00"})
    reminder = call(box, "reminders", {})["reminders"][0]["id"]
    turn(box, MEMBER, "run-2", "make it daily", 20)
    with pytest.raises(ToolRefused):
        call(box, "comes_again", {"id": reminder, "every": "day"}, run_id="run-2")


def test_the_button_for_another_keeps_how_it_comes_again(box):
    turn(box, OWNER, "run-1", "remind Member", 10)
    store(box[0].conn, "ev-letter", "owner", "letter.pdf")
    read_as(box[0].conn, "ev-letter", "Pay by Friday.")
    call(box, "get", {"id": "ev-letter"})
    call(box, "remind", {"text": "pay", "date": "2027-01-15", "time": "18:00", "for": "member",
                         "comes_again": {"every": "day", "times": "until_done"}})  # fmt: skip
    box[0].reminders.say_unsaid(older_than=0)
    conn = box[0].conn
    assert box[0].reminders.pressed(conn.execute("SELECT * FROM button_action").fetchone(), "owner")
    assert again_of(conn) == [(1, "day", None)]


def test_the_model_is_told_to_follow_the_habit_and_ask_when_unclear():
    """The owner, 2026-12-11: Klepa must ask when it is unclear; that is what learning is for."""
    from klepa_core.host.tools import TOOLS

    tools = {tool.name: tool for tool in TOOLS}
    remind = json.dumps(tools["remind"].properties)
    assert "reminding habit" in remind
    assert "ask once" in remind
    assert "learn_habit" in remind
    assert "comes_again" in tools
    assert "how often and how long" in tools["learn_habit"].description


def test_a_change_says_when_an_occurrence_waiting_comes_again(box):
    turn(box, OWNER, "run-1", "remind", 10)
    call(box, "remind", {"text": "bank", "date": "2027-01-15", "time": "09:30"})
    reminders = box[0].reminders
    reminders.clock = lambda: NOW + 3600  # 10:00: it came at 09:30
    reminders.fire_due()
    reminder = call(box, "reminders", {})["reminders"]
    assert [(item["when"], "waits_done_since" in item) for item in reminder] == [(None, True)]  # came, not done
    answer = call(box, "comes_again", {"id": 1, "every": "day", "until_done": True})
    assert answer["applies"] == "now: the last one comes again"


def test_times_left_empty_is_three_and_both_at_once_is_refused(box):
    """Re-review of #200: until done only when said; times and until_done together are a contradiction."""
    turn(box, OWNER, "run-1", "remind", 10)
    call(box, "remind", {"text": "a", "date": "2027-01-16", "comes_again": {"every": "day", "times": None}})
    assert again_of(box[0].conn) == [(1, "day", 3)]
    with pytest.raises(ToolRefused, match="not both"):
        call(box, "remind", {"text": "b", "date": "2027-01-16",
                             "comes_again": {"every": "day", "times": 5, "until_done": True}})  # fmt: skip
    with pytest.raises(ToolRefused, match="not both"):
        call(box, "comes_again", {"id": 1, "every": "day", "times": 5, "until_done": True})


def test_never_on_a_repeating_occurrence_answers_that_it_stopped(box):
    turn(box, OWNER, "run-1", "remind", 10)
    call(box, "remind", {"text": "bank", "date": "2027-01-15", "time": "09:30"})
    box[0].reminders.clock = lambda: NOW + 3600
    box[0].reminders.fire_due()
    assert call(box, "comes_again", {"id": 1, "every": "never"})["applies"] == "now: it comes no more"


def at_local(box, hour, minute=0):
    box[0].reminders.clock = lambda: NOW + (hour - 9) * 3600 + minute * 60  # NOW is 09:00 local, a Friday


def rows(box):
    return [tuple(row) for row in box[0].conn.execute(
        "SELECT json_extract(rule, '$.kind'), at_time, exact, night_ok, next_due, first_at FROM reminder ORDER BY id"
    )]  # fmt: skip


def local(hour, minute=0, days=0):
    return NOW + days * 86400 + (hour - 9) * 3600 + minute * 60


def test_today_whose_time_passed_comes_at_the_next_part_of_the_day(box):
    """The owner, 2026-12-11: "today" means today. The day's 09:00 passed at 10:00: it comes at 13:00, never refused."""
    turn(box, OWNER, "run-1", "remind me today", 10)
    at_local(box, 10)
    assert call(box, "remind", {"text": "call the vet", "date": "2027-01-15"})["status"] == "set"
    assert rows(box) == [("once", "13:00", 0, 0, local(13), None)]


def test_today_late_in_the_evening_comes_before_the_quiet_hours(box):
    """Every part of the day passed: within half an hour, on the quarter, but before the quiet hours begin (the
    review's M4: a flexible one there would wait for the morning)."""
    turn(box, OWNER, "run-1", "remind me today", 10)
    at_local(box, 21, 13)
    call(box, "remind", {"text": "lock the door", "date": "2027-01-15"})
    at_local(box, 22, 50)
    call(box, "remind", {"text": "feed the fish", "date": "2027-01-15"})
    assert rows(box) == [("once", "21:45", 0, 0, local(21, 45), None), ("once", "22:55", 0, 0, local(22, 55), None)]


def test_today_in_the_quiet_hours_asks_about_the_night_as_ever(box):
    """The review's I2: Core never allows the night by itself; asked in the quiet hours, the usual question comes."""
    turn(box, OWNER, "run-1", "remind me today", 10)
    at_local(box, 23, 20)
    answer = call(box, "remind", {"text": "lock the door", "date": "2027-01-15"})
    assert (answer["status"], answer["reason"]) == ("not_set", "quiet hours")
    assert rows(box) == []


def test_today_in_the_quiet_hours_is_set_on_the_persons_yes(box):
    """The review's C1 (third round) and I1 (fourth): the yes sets the very moment asked about, by the date and time
    the answer named, though the clock moved on, past midnight too."""
    turn(box, OWNER, "run-1", "remind me today", 10)
    at_local(box, 23, 50)
    answer = call(box, "remind", {"text": "lock the door", "date": "2027-01-15"})
    assert "date and time from when" in answer["say"]
    asked = answer["when"]
    assert (asked["date"], asked["time"]) == ("2027-01-16", "00:30")
    turn(box, OWNER, "run-2", "yes, at night", 11)
    at_local(box, 24, 5)  # 00:05, the next day
    again = {"text": "lock the door", "date": asked["date"], "time": asked["time"], "night": True}
    assert call(box, "remind", again, run_id="run-2")["status"] == "set"
    assert [row[1:4] for row in rows(box)] == [("00:30", 1, 1)]


def test_a_monthly_thing_first_today_comes_today_and_then_monthly_at_its_time(box):
    """Seen live, 2026-12-11: "today" at 21:13 for a monthly pill was refused, since 09:00 had passed. One reminder:
    its first time today within half an hour, then the month's repeats at their own time (the review's I1, I5)."""
    turn(box, OWNER, "run-1", "remind me to give the cat its pill, today, every month", 10)
    at_local(box, 21, 13)
    answer = call(box, "remind", {"text": "cat pill", "date": "2027-01-15", "repeat": {"kind": "monthly", "day": 15},
                                  "comes_again": {"every": "day", "until_done": True}})  # fmt: skip
    assert answer["status"] == "set"
    assert (answer["when"]["date"], answer["when"]["time"]) == ("2027-01-15", "21:45")
    assert (answer["then"]["date"], answer["then"]["time"]) == ("2027-02-15", "09:00")
    assert rows(box) == [("monthly", "09:00", 0, 0, local(21, 45), local(21, 45))]
    again = call(box, "remind", {"text": "cat pill", "date": "2027-01-15", "repeat": {"kind": "monthly", "day": 15}})
    assert (again["status"], again["id"]) == ("not_set", answer["id"])  # one reminder: asked again, the same
    reminders = box[0].reminders
    at_local(box, 21, 45)
    assert reminders.fire_due() == 1
    assert rows(box)[0][4] == local(9, days=31)  # then the 15th of February at 09:00


def test_a_monthly_thing_said_with_a_part_of_the_day_comes_today_too(box):
    """Seen live, 2026-12-11 22:56: the model passed "evening" for a monthly pill said at night, and it started a
    month on: a part of the day says when in the day, never that today is skipped."""
    turn(box, OWNER, "run-1", "remind me to give the cat its pill every month", 10)
    at_local(box, 21, 13)
    call(box, "remind", {"text": "cat pill", "date": "2027-01-15", "part": "evening",
                         "repeat": {"kind": "monthly", "day": 15}})  # fmt: skip
    assert rows(box) == [("monthly", "19:00", 0, 0, local(21, 45), local(21, 45))]


def test_just_before_the_quiet_hours_today_comes_in_a_minute(box):
    """Seen live: at 22:56, five minutes before the quiet hours, the first-today was dropped; it comes in a minute."""
    turn(box, OWNER, "run-1", "remind me today and every month", 10)
    at_local(box, 22, 56)
    call(box, "remind", {"text": "cat pill", "date": "2027-01-15", "repeat": {"kind": "monthly", "day": 15}})
    call(box, "remind", {"text": "lock the door", "date": "2027-01-15"})
    assert rows(box) == [("monthly", "09:00", 0, 0, local(22, 57), local(22, 57)),
                         ("once", "22:57", 0, 0, local(22, 57), None)]  # fmt: skip


def test_in_the_last_minute_before_the_quiet_hours(box):
    """The review's I1 (sixth round): at 22:59:10 a one-off asks about a time still ahead, not 23:00 in 50 seconds,
    and a monthly thing comes at once, before the quiet hours, not a month on."""
    turn(box, OWNER, "run-1", "remind me today and every month", 10)
    box[0].reminders.clock = lambda: local(22, 59) + 10
    answer = call(box, "remind", {"text": "lock the door", "date": "2027-01-15"})
    assert (answer["status"], answer["when"]["time"]) == ("not_set", "23:30")
    call(box, "remind", {"text": "cat pill", "date": "2027-01-15", "repeat": {"kind": "monthly", "day": 15}})
    assert rows(box) == [("monthly", "09:00", 0, 0, local(22, 59) + 20, local(22, 59) + 20)]


def test_the_model_is_told_never_to_promise_a_reminder_core_did_not_set(box):
    """Seen live: "today's date has passed, I remind you now", in words, with no reminder and no buttons."""
    turn(box, OWNER, "run-1", "remind me", 10)
    answer = call(box, "remind", {"text": "x", "date": "2027-01-16"})
    assert "never promise" in answer["say"]


def test_moving_a_repeat_whose_first_is_today_drops_today(box):
    """A new time is a new start: the first-today moment goes with the old one."""
    turn(box, OWNER, "run-1", "remind me today, every month", 10)
    at_local(box, 21, 13)
    answer = call(box, "remind", {"text": "cat pill", "date": "2027-01-15", "repeat": {"kind": "monthly", "day": 15}})
    call(box, "move_reminder", {"id": answer["id"], "date": "2027-02-15", "time": "20:00"})
    assert rows(box) == [("monthly", "20:00", 1, 0, local(20, days=31), None)]


def test_moving_a_repeat_onto_today_after_its_part_comes_today(box):
    """#217, seen live at 09:16: a monthly thing moved to today's morning slipped a whole month, silently."""
    turn(box, OWNER, "run-1", "remind me every month on the 11th", 10)
    answer = call(box, "remind", {"text": "cat pill", "date": "2027-02-11", "time": "19:00",
                                  "repeat": {"kind": "monthly", "day": 11}})  # fmt: skip
    at_local(box, 9, 16)
    moved = call(box, "move_reminder", {"id": answer["id"], "date": "2027-01-15", "part": "morning"})
    assert (moved["status"], moved["when"]["date"], moved["when"]["time"]) == ("moved", "2027-01-15", "13:00")
    assert moved["then"]["date"] == "2027-02-15"
    assert rows(box) == [("monthly", "09:00", 0, 0, local(13), local(13))]


def test_moving_onto_today_at_a_passed_exact_time_is_refused_with_what_to_do(box):
    """#217: an exact time today that has passed is asked about, never slipped a month."""
    turn(box, OWNER, "run-1", "remind me every month on the 11th", 10)
    answer = call(box, "remind", {"text": "cat pill", "date": "2027-02-11", "time": "19:00",
                                  "repeat": {"kind": "monthly", "day": 11}})  # fmt: skip
    at_local(box, 9, 16)
    with pytest.raises(ToolRefused, match="ask the person"):
        call(box, "move_reminder", {"id": answer["id"], "date": "2027-01-15", "time": "08:00"})
    assert rows(box) == [("monthly", "19:00", 1, 0, local(19, days=27), None)]


def test_moving_a_one_off_onto_today_keeping_its_passed_time_comes_today(box):
    """#217: only a date, the one-off's own flexible time passed today: the next part of the day, as remind does."""
    turn(box, OWNER, "run-1", "remind me tomorrow", 10)
    answer = call(box, "remind", {"text": "call the vet", "date": "2027-01-16"})
    at_local(box, 10)
    assert call(box, "move_reminder", {"id": answer["id"], "date": "2027-01-15"})["when"]["time"] == "13:00"
    assert rows(box) == [("once", "13:00", 0, 0, local(13), None)]


def test_the_move_tool_sends_one_extra_time_to_remind(box):
    """#217: "not given this month yet" is one more time besides the repeat, not a new day for it."""
    from klepa_core.host.tools import TOOLS

    description = next(tool for tool in TOOLS if tool.name == "move_reminder").description
    assert "remind" in description
    assert "once" in description


def test_every_three_days_from_today_comes_today_too(box):
    """The review's I7: "every 3 days, starting today" at 21:00 waited three days."""
    turn(box, OWNER, "run-1", "water the cactus every 3 days from today", 10)
    at_local(box, 21)
    call(box, "remind", {"text": "cactus", "date": "2027-01-15", "repeat": {"kind": "days", "every": 3}})
    assert rows(box) == [("days", "09:00", 0, 0, local(21, 30), local(21, 30))]


def test_a_repeat_whose_first_day_is_not_today_starts_as_before(box):
    """The review's I1: "every Monday morning" or "on the 1st" said on Friday evening start on their own day."""
    turn(box, OWNER, "run-1", "remind me every monday morning and on the first", 10)
    at_local(box, 21)
    call(box, "remind", {"text": "trash", "date": "2027-01-15", "part": "morning",
                         "repeat": {"kind": "weekly", "weekdays": [0]}})  # fmt: skip
    call(box, "remind", {"text": "rent", "date": "2027-01-15", "repeat": {"kind": "monthly", "day": 1}})
    assert rows(box) == [("weekly", "09:00", 0, 0, local(9, days=3), None),
                         ("monthly", "09:00", 0, 0, local(9, days=17), None)]  # fmt: skip


def test_a_daily_thing_said_after_its_time_starts_tomorrow(box):
    """The review's I1 (both rounds): a daily thing slips a day, as it always did, exact or not, never asked."""
    turn(box, OWNER, "run-1", "remind me every morning, and every day at 8", 10)
    at_local(box, 21)
    call(box, "remind", {"text": "pill", "date": "2027-01-15", "part": "morning", "repeat": {"kind": "daily"}})
    call(box, "remind", {"text": "walk", "date": "2027-01-15", "time": "08:00", "repeat": {"kind": "daily"}})
    assert rows(box) == [("daily", "09:00", 0, 0, local(9, days=1), None),
                         ("daily", "08:00", 1, 0, local(8, days=1), None)]  # fmt: skip


def test_a_monthly_thing_at_an_exact_time_today_that_passed_is_asked_about(box):
    """The review's I2 (first round): "monthly, today at 08:00" at 10:00 slipped a month unasked."""
    turn(box, OWNER, "run-1", "remind me monthly from today at 8", 10)
    at_local(box, 10)
    with pytest.raises(ToolRefused, match="today's 08:00 has passed"):
        call(box, "remind", {"text": "x", "date": "2027-01-15", "time": "08:00",
                             "repeat": {"kind": "monthly", "day": 15}})  # fmt: skip
    assert rows(box) == []


def test_today_first_is_set_at_the_persons_press(box):
    """The repeat that waits for the person's button brings its first-today with it, and the card says it."""
    turn(box, OWNER, "run-1", "remind Member monthly from today", 10)
    store(box[0].conn, "ev-letter", "owner", "letter.pdf")
    read_as(box[0].conn, "ev-letter", "Pay monthly.")
    call(box, "get", {"id": "ev-letter"})
    at_local(box, 21, 13)
    answer = call(box, "remind", {"text": "pay", "date": "2027-01-15", "for": "member",
                                  "repeat": {"kind": "monthly", "day": 15}})  # fmt: skip
    assert answer["status"] == "waits_for_the_persons_button"
    box[0].reminders.say_unsaid(older_than=0)
    [(_, card)] = texts(box[0].conn, "reminder_ask:")
    assert "21:45" in card
    assert box[0].reminders.pressed(box[0].conn.execute("SELECT * FROM button_action").fetchone(), "owner")
    assert rows(box) == [("monthly", "09:00", 0, 0, local(21, 45), local(21, 45))]


# ---- marked done by Klepa (the owner, 2026-12-14: "she decides, and only tells me") -----------------------------
def waiting(conn, text="pay the house bill", *, recipients=("owner",), state="done", until_done=1):
    """A once-only that fired on 2027-01-10 and nobody marked done: its buttons still wait in the person's chat."""
    reminder = conn.execute(
        "INSERT INTO reminder(space_id, created_by, recipients, text, rule, start_date, at_time, exact, night_ok, "
        "state, created_at, fired_until, next_due, until_done) VALUES ('shared', 'owner', ?, ?, ?, '2027-01-10', "
        "'09:00', 0, 0, ?, 1, 1, NULL, ?)",
        (json.dumps(list(recipients)), text, json.dumps({"kind": "once", "every": 1, "weekdays": [], "day": None,
                                                         "month": None}), state, until_done),
    ).lastrowid  # fmt: skip
    item_for(conn, reminder)
    firing = conn.execute(
        "INSERT INTO reminder_firing(reminder_id, version, occurrence, due_at, state, created_at, repeats, "
        "item_occurrence) VALUES (?, 1, '2027-01-10T09:00:00+01:00', 1799568000.0, 'sent', 1, 3, '2027-01-10')",
        (reminder,),
    ).lastrowid
    return reminder, firing


def with_buttons(box, firing):
    """The last repeat's message in the owner's chat, its two buttons still working."""
    key = f"reminder:{firing}:owner:3"
    box[0].outbox.enqueue_text(key, OWNER, "pay the house bill")
    for action in ("reminder_done:", "reminder_later:"):
        box[0].conn.execute(
            "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, ?)",
            (f"{action}{firing}", f"{action}{firing}", OWNER, key, NOW + 3600),
        )


def test_reminders_shows_what_waits_to_be_marked_done(box):
    reminder, _ = waiting(box[0].conn)
    turn(box, OWNER, "run-1", "here is the receipt", 10)
    (item,) = call(box, "reminders", {})["reminders"]
    assert item["id"] == reminder
    assert item["waits_done_since"] == "2027-01-10T09:00:00+01:00"


def test_klepa_marks_a_thing_done_when_the_person_shows_it(box):
    reminder, firing = waiting(box[0].conn)
    with_buttons(box, firing)
    turn(box, OWNER, "run-1", "here is the receipt", 10)
    answer = call(box, "mark_done", {"id": reminder})
    assert answer["status"] == "done"
    row = box[0].conn.execute("SELECT done_by, done_at FROM item_done").fetchone()
    assert tuple(row) == ("klepa:owner", NOW)
    repeat = box[0].conn.execute("SELECT next_repeat_at FROM reminder_firing WHERE id = ?", (firing,)).fetchone()
    assert repeat[0] is None  # Klepa's mark, so it alone may be undone
    unused = "SELECT COUNT(*) FROM button_action WHERE action LIKE ? AND used_at IS NULL"
    assert box[0].conn.execute(unused, (f"%:{firing}",)).fetchone()[0] == 0  # its buttons no longer work
    assert call(box, "reminders", {})["reminders"] == []  # a once-only with nothing open is no longer listed
    with pytest.raises(ToolRefused, match="nothing of it waits"):
        call(box, "mark_done", {"id": reminder})


def test_a_thing_marked_done_by_mistake_opens_again(box):
    reminder, firing = waiting(box[0].conn)
    turn(box, OWNER, "run-1", "here is the receipt", 10)
    call(box, "mark_done", {"id": reminder})
    assert call(box, "mark_done", {"id": reminder, "undo": True})["status"] == "open"
    assert box[0].conn.execute("SELECT COUNT(*) FROM item_done").fetchone()[0] == 0
    assert call(box, "reminders", {})["reminders"][0]["waits_done_since"] == "2027-01-10T09:00:00+01:00"


def test_only_its_people_mark_it_done(box):
    reminder, _ = waiting(box[0].conn)
    turn(box, MEMBER, "run-2", "paid", 20)
    with pytest.raises(ToolRefused, match="no such reminder"):
        call(box, "mark_done", {"id": reminder}, run_id="run-2")


def test_the_one_who_set_it_for_another_marks_it_done(box):
    """#255 I2: the owner set the bill for the member and sends the receipt."""
    reminder, _ = waiting(box[0].conn, recipients=("member",))
    turn(box, OWNER, "run-1", "here is the receipt", 10)
    assert call(box, "reminders", {})["reminders"][0]["waits_done_since"]
    assert call(box, "mark_done", {"id": reminder})["status"] == "done"
    assert call(box, "mark_done", {"id": reminder, "undo": True})["status"] == "open"


def test_a_reminder_without_buttons_waits_for_nothing(box):
    """#255 I1a: sent without ✅, nobody could ever mark it."""
    waiting(box[0].conn, until_done=0)
    turn(box, OWNER, "run-1", "what is on", 10)
    assert call(box, "reminders", {})["reminders"] == []


def test_only_the_latest_time_of_a_repeat_is_marked(box):
    """#255 I1b: October and November were never pressed; December's receipt closes December alone."""
    conn = box[0].conn
    reminder, october = waiting(conn)
    november = conn.execute(
        "INSERT INTO reminder_firing(reminder_id, version, occurrence, due_at, state, created_at, repeats, "
        "item_occurrence) VALUES (?, 1, '2027-01-12T09:00:00+01:00', 1799740800.0, 'sent', 1, 3, '2027-01-12')",
        (reminder,),
    ).lastrowid
    turn(box, OWNER, "run-1", "here is the receipt", 10)
    assert call(box, "reminders", {})["reminders"][0]["waits_done_since"] == "2027-01-12T09:00:00+01:00"
    answer = call(box, "mark_done", {"id": reminder})
    assert answer["text"] == "pay the house bill"
    assert answer["came"] == "2027-01-12T09:00:00+01:00"
    done = conn.execute("SELECT occurrence FROM item_done").fetchall()
    assert [row[0] for row in done] == ["2027-01-12"]
    assert october != november


def test_undo_never_opens_what_a_person_pressed(box):
    """#255 I3b: the member pressed ✅; Klepa may not take that back."""
    reminder, firing = waiting(box[0].conn, recipients=("owner", "member"))
    item = box[0].conn.execute("SELECT item_id FROM reminder WHERE id = ?", (reminder,)).fetchone()[0]
    matters.close(box[0].conn, item, "2027-01-10", "member", 5.0)
    assert firing
    turn(box, OWNER, "run-1", "I did not pay that", 10)
    with pytest.raises(ToolRefused, match="a person marked it done"):
        call(box, "mark_done", {"id": reminder, "undo": True})


def test_what_klepa_opens_again_comes_again_with_its_button(box):
    """#255 I3c: reopened, it is not a dead end: it comes again in an hour with ✅."""
    reminder, firing = waiting(box[0].conn)
    turn(box, OWNER, "run-1", "here is the receipt", 10)
    call(box, "mark_done", {"id": reminder})
    call(box, "mark_done", {"id": reminder, "undo": True})
    row = box[0].conn.execute("SELECT next_repeat_at FROM reminder_firing WHERE id = ?", (firing,)).fetchone()
    assert row[0] == NOW + 3600
