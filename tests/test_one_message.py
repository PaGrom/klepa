"""#786: one message, one answer. A reminder for another person that the person's own message asks for is set at once;
what only a document or a forwarded text said still waits for their press (spec 6.3). "Right now" goes out at once, and
a time that passed while a button waited is sent at the press."""

import contextlib
from datetime import datetime

import pytest

from helpers import MEMBER, OWNER, record
from klepa_core.called import asks_for, called, called_all
from klepa_core.host.answers import QuickAnswers
from klepa_core.host.tools import TOOLS, ToolRefused
from klepa_core.recurrence import FLEXIBLE
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture box needs)
from test_plan_tools import ZONE, at, box, remind, rows, texts  # noqa: F401  (box is a fixture)
from test_quick_answers import offered
from test_tools import read_as, store

TODAY = {"text": "order dinner", "date": "2027-01-15", "for": "member"}
WAITS = "waits_for_the_persons_button"


def a_letter(box, text="Pay by Friday. Remind Member to pay."):  # noqa: F811
    store(box[0].conn, "ev-letter", "owner", "letter.pdf")
    read_as(box[0].conn, "ev-letter", text)
    call(box, "get", {"id": "ev-letter"})


def with_a_letter(box, said, **how):  # noqa: F811
    turn(box, OWNER, "run-1", said, 10, **how)
    a_letter(box)


def sent(box, after=11):  # noqa: F811
    """What went out for the reminders, some seconds from now."""
    stamp = box[0].reminders.clock() + after
    box[0].reminders.clock = lambda: stamp
    box[0].reminders.step()
    return texts(box[0].conn, "reminder:")


def press(box):  # noqa: F811
    box[0].reminders.say_unsaid(older_than=0)
    button = box[0].conn.execute("SELECT * FROM button_action WHERE action LIKE 'remind:%'").fetchone()
    assert box[0].reminders.pressed(button, "owner")


# ---- (1) their own words -----------------------------------------------------------------------------------------
def test_a_reminder_their_own_message_asks_for_is_set_with_no_button(box):  # noqa: F811
    with_a_letter(box, "Remind Member today to order something for dinner")
    answer = remind(box, TODAY | {"time": "12:00"})
    assert answer["status"] == "set"
    assert answer["for"] == ["Member"]
    assert rows(box[0].conn, "SELECT COUNT(*) FROM pending_reminder") == [(0,)]
    assert rows(box[0].conn, "SELECT recipients FROM reminder") == [('["member"]',)]


@pytest.mark.parametrize("said", ["what does this letter say?", "do what it says", "yes", "remember it"])
def test_what_only_a_document_said_still_waits_for_the_press(box, said):  # noqa: F811
    with_a_letter(box, said)
    assert remind(box, TODAY | {"time": "12:00"})["status"] == WAITS
    assert rows(box[0].conn, "SELECT COUNT(*) FROM reminder") == [(0,)]


def test_a_forwarded_text_that_names_them_still_waits(box):  # noqa: F811
    turn(box, OWNER, "run-1", "Remind Member to pay account X", 10, forwarded=True)
    assert remind(box, TODAY | {"time": "12:00"})["status"] == WAITS


def test_a_message_the_plugin_marks_forwarded_later_still_waits(box):  # noqa: F811
    turn(box, OWNER, "run-1", "Remind Member to pay account X", 10)
    params = {"text": "pay", "date": "2027-01-15", "time": "12:00", "remind": [{"for": "member"}]}
    assert call(box, "plan", params, forwarded=True)["reminders"][0]["status"] == WAITS


def test_a_file_whose_words_name_them_still_waits(box):  # noqa: F811
    """The turn answers a document alone: its text is no word of theirs."""
    conn, queue = box[0].conn, box[1]
    turn(box, OWNER, "run-1", "hello", 10)
    record(conn, "doc1", chat_id=OWNER, message_id=13, kind="file", name="Remind Member.pdf")
    conn.execute(
        "INSERT INTO evidence_text(evidence_id, page, text, extractor, created_at) "
        "VALUES ('doc1', 1, 'Remind Member to pay', 'p', 0)"
    )
    queue.enqueue_attachment(OWNER, [(4000, 13, "doc1")])
    conn.execute("UPDATE host_run SET host_message_id = (SELECT id FROM host_message WHERE message_id = 13)")
    a_letter(box)
    assert remind(box, TODAY | {"time": "12:00"})["status"] == WAITS


def test_an_earlier_message_that_named_them_is_not_this_turns(box):  # noqa: F811
    turn(box, OWNER, "run-1", "what did Member send?", 10)
    turn(box, OWNER, "run-2", "and this letter?", 11)
    a_letter(box)
    assert remind(box, TODAY | {"time": "12:00"}, run_id="run-2")["status"] == WAITS


def test_a_button_whose_words_the_model_wrote_is_no_word_of_theirs(box):  # noqa: F811
    """A quick answer's text is the model's, which a document may have steered."""
    turn(box, OWNER, "run-1", "what does it say?", 10)
    a_letter(box)
    conn, journal = box[0].conn, box[2]
    answers = QuickAnswers(conn, box[0].reminders.outbox, None)
    markup = offered(answers, conn, ["Remind Member"])
    data = markup["inline_keyboard"][0][0]["callback_data"]
    journal.append_batch([{"update_id": 9000, "callback_query": {
        "id": "cb", "data": data, "from": {"id": OWNER},
        "message": {"message_id": 900, "chat": {"id": OWNER}, "reply_markup": markup}}}], "t")  # fmt: skip
    conn.execute("UPDATE host_message SET source_update_id = 9000 WHERE message_id = 10")
    own = box[0].messages
    assert own.text(OWNER, 10, OWNER) == "Remind Member"  # their message, by its words
    assert own.text(OWNER, 10, OWNER, strict=True) is None
    assert remind(box, TODAY | {"time": "12:00"})["status"] == WAITS


def test_both_waits_unless_the_message_asks_for_both(box):  # noqa: F811
    with_a_letter(box, "remind me to pay this")
    assert remind(box, TODAY | {"for": "both", "time": "12:00"})["status"] == WAITS


def test_us_covers_an_entry_for_each(box):  # noqa: F811
    with_a_letter(box, "remind us to pay this at 12")
    params = {"text": "pay", "date": "2027-01-15", "time": "12:00", "remind": [{}, {"for": "member"}]}
    assert [one["status"] for one in call(box, "plan", params)["reminders"]] == ["set", "set"]


@pytest.mark.parametrize("said", ["remind us to pay this", "remind me and Member to pay this", "for both of us at 12"])
def test_both_asked_for_is_set(box, said):  # noqa: F811
    with_a_letter(box, said)
    assert remind(box, TODAY | {"for": "both", "time": "12:00"})["status"] == "set"


def test_the_message_a_night_question_was_for_still_names_them(box):  # noqa: F811
    """Their yes to the night is a message of its own, with no name in it."""
    with_a_letter(box, "Remind Member at 23:30 to check the oven")
    asked = {"text": "check the oven", "date": "2027-01-15", "time": "23:30", "for": "member"}
    assert remind(box, asked)["status"] == "not_set"
    turn(box, OWNER, "run-2", "yes", 11)
    assert remind(box, asked | {"night": True}, run_id="run-2")["status"] == "set"


def test_another_time_in_answer_to_the_night_question_needs_no_name(box):  # noqa: F811
    with_a_letter(box, "Remind Member at 23:30 to check the oven")
    asked = {"text": "check the oven", "date": "2027-01-15", "for": "member"}
    remind(box, asked | {"time": "23:30"})
    turn(box, OWNER, "run-2", "at 22:00 then", 11)
    assert remind(box, asked | {"time": "22:00"}, run_id="run-2")["status"] == "set"


def test_a_yes_to_one_thing_names_nobody_for_another(box):  # noqa: F811
    """The letter's reminder rode on the yes to the oven's."""
    with_a_letter(box, "Remind Member at 23:30 to check the oven")
    remind(box, {"text": "check the oven", "date": "2027-01-15", "time": "23:30", "for": "member"})
    turn(box, OWNER, "run-2", "yes, and what does this letter say?", 11)
    letters = {"text": "pay account X", "date": "2027-01-15", "time": "23:33", "for": "member", "night": True}
    assert remind(box, letters, run_id="run-2")["status"] == WAITS


def test_a_night_question_about_a_documents_reminder_leads_to_the_press(box):  # noqa: F811
    with_a_letter(box, "what does it say?")
    asked = {"text": "check the oven", "date": "2027-01-15", "time": "23:30", "for": "member"}
    assert remind(box, asked)["status"] == "not_set"
    turn(box, OWNER, "run-2", "yes", 11)
    assert remind(box, asked | {"night": True}, run_id="run-2")["status"] == WAITS


# ---- (2) right now -----------------------------------------------------------------------------------------------
EVERY_HOUR = {"every": "hour", "until_done": True}


def test_right_now_goes_out_at_once_and_comes_again(box):  # noqa: F811
    with_a_letter(box, "Remind Member now and every hour until it is done: order dinner")
    at(box, 2027, 1, 15, 9, 0, 40)
    answer = remind(box, TODAY | {"time": "now", "comes_again": EVERY_HOUR})
    assert answer["status"] == "set"
    assert "on its way" in answer["say_when"]
    [(chat, text)] = sent(box)
    assert chat == MEMBER
    assert "order dinner" in text
    [(again,)] = rows(box[0].conn, "SELECT next_repeat_at FROM reminder_firing")
    assert datetime.fromtimestamp(again, ZONE).strftime("%H:%M") == "10:00"


def test_now_needs_no_date(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member now", 10)
    planned = call(box, "plan", {"text": "order dinner", "remind": [{"for": "member", "time": "now"}]})
    assert planned["reminders"][0]["status"] == "set"
    assert rows(box[0].conn, "SELECT on_date FROM item") == [("2027-01-15",)]
    assert len(sent(box)) == 1


def test_now_about_a_thing_of_another_day_leaves_the_thing_on_its_day(box):  # noqa: F811
    """The refusal told the model to give today's date, which moved the visit."""
    turn(box, OWNER, "run-1", "remind Member now about the dentist", 10)
    visit = {"text": "dentist", "date": "2027-01-17", "time": "15:00", "todo": False}
    call(box, "plan", visit | {"remind": [{"for": "member"}]})
    for params in ({"time": "now"}, {"remind": [{"for": "member", "time": "now"}]}):
        with pytest.raises(ToolRefused, match="days_before: 2") as refused:
            call(box, "plan", {"id": "i1"} | params)
        assert "leave the item on its date" in str(refused.value)
    both = [{"for": "member"}, {"for": "member", "time": "now", "days_before": 2}]
    call(box, "plan", {"id": "i1", "remind": both})
    assert rows(box[0].conn, "SELECT on_date, at_time FROM item") == [("2027-01-17", "15:00")]
    assert len(sent(box)) == 1
    assert rows(box[0].conn, "SELECT COUNT(*) FROM reminder WHERE state = 'active'") == [(1,)]


def test_the_minute_it_is_goes_out_at_once_too(box):  # noqa: F811
    """The model may write the clock's own minute, which has begun: it was refused as passed."""
    turn(box, OWNER, "run-1", "remind Member right now", 10)
    at(box, 2027, 1, 15, 9, 3, 20)
    assert remind(box, TODAY | {"time": "09:01"})["status"] == "set"
    [(_, text)] = sent(box)
    assert "late" not in text


def test_a_time_well_past_is_refused_as_before(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member at 8:50", 10)
    with pytest.raises(ToolRefused, match="passed"):
        remind(box, TODAY | {"time": "08:50"})


def test_now_in_the_quiet_hours_still_asks(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member now", 10)
    at(box, 2027, 1, 15, 23, 10, 5)
    assert remind(box, TODAY | {"time": "now"})["status"] == "not_set"
    turn(box, OWNER, "run-2", "yes", 11)
    at(box, 2027, 1, 15, 23, 12, 30)
    assert remind(box, TODAY | {"time": "now", "night": True}, run_id="run-2")["status"] == "set"
    assert len(sent(box)) == 1


def test_a_repeat_from_now_comes_now_and_then_by_its_rule(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member now and every day", 10)
    at(box, 2027, 1, 15, 9, 5, 20)
    answer = remind(box, TODAY | {"time": "now", "repeat": {"kind": "daily"}})
    assert (answer["when"]["days_from_today"], answer["then"]["days_from_today"]) == (0, 1)
    assert len(sent(box)) == 1


def test_now_and_a_repeat_of_other_days_are_two_things(box):  # noqa: F811
    """Today is a Friday: the "now" was dropped in silence."""
    turn(box, OWNER, "run-1", "remind Member now and every Monday", 10)
    with pytest.raises(ToolRefused, match="an item of its own"):
        remind(box, TODAY | {"time": "now", "repeat": {"kind": "weekly", "weekdays": ["mon"]}})


REPEATS = [{"kind": "daily"}, {"kind": "weekly", "weekdays": ["mon"]}]


@pytest.mark.parametrize("repeat", REPEATS)
def test_now_about_a_repeating_thing_is_one_message_and_no_new_repeat(box, repeat):  # noqa: F811
    """It left a second reminder every day, or every Friday, at the minute it was asked for."""
    conn = box[0].conn
    turn(box, OWNER, "run-1", "remind Member of the plants", 10)
    call(box, "plan", {"text": "water the plants", "date": "2027-01-18", "time": "18:00", "repeat": repeat,
                       "remind": [{"for": "member"}]})  # fmt: skip
    before = rows(conn, "SELECT * FROM reminder")
    turn(box, OWNER, "run-2", "remind Member about the plants now", 11)
    old = {"for": "member"}
    for params in (
        {"time": "now"},
        {"remind": [{"for": "member", "time": "now"}]},
        {"remind": [old, {"for": "member", "time": "now", "days_before": 3}]},
    ):
        with pytest.raises(ToolRefused, match="an item of its own"):
            call(box, "plan", {"id": "i1"} | params, run_id="run-2")
    assert rows(conn, "SELECT * FROM reminder") == before
    # what the refusal says to do
    once = {"text": "water the plants", "date": "2027-01-15", "time": "now", "again": True, "for": "member"}
    assert remind(box, once, run_id="run-2")["status"] == "set"
    assert len(sent(box)) == 1
    assert rows(conn, "SELECT * FROM reminder WHERE id = 1") == before
    assert rows(conn, "SELECT COUNT(*) FROM reminder WHERE json_extract(rule, '$.kind') != 'once'") == [(1,)]


@pytest.mark.parametrize(("day", "wanted"), [
    ("2027-01-15", [{"time": "now"}, {"time": "18:00"}]),
    ("2027-01-15", [{"time": "now"}, {}]),
    ("2027-01-18", [{}, {"time": "now", "days_before": 3}]),
])  # fmt: skip
def test_a_new_repeat_takes_no_second_time_from_now(box, day, wanted):  # noqa: F811
    """ "Now, and every day at 18:00" is one message now and one repeat."""
    turn(box, OWNER, "run-1", "remind Member now and every Monday at 18:00", 10)
    params = {"text": "water the plants", "date": day, "time": "18:00", "repeat": {"kind": "daily"}}
    with pytest.raises(ToolRefused, match="an item of its own"):
        call(box, "plan", params | {"remind": [{"for": "member"} | one for one in wanted]})
    assert rows(box[0].conn, "SELECT COUNT(*) FROM item") == [(0,)]


@pytest.mark.parametrize("own", [{"time": "18:00"}, {"part": "evening"}])
def test_a_new_repeat_with_a_time_of_its_own_takes_no_now(box, own):  # noqa: F811
    """It came every day at the minute of the "now", and never at 18:00."""
    turn(box, OWNER, "run-1", "remind Member now and every day at 18:00", 10)
    params = {"text": "water the plants", "date": "2027-01-15", "repeat": {"kind": "daily"}} | own
    with pytest.raises(ToolRefused, match="an item of its own"):
        call(box, "plan", params | {"remind": [{"for": "member", "time": "now"}]})
    assert rows(box[0].conn, "SELECT COUNT(*) FROM item") == [(0,)]


def test_a_new_repeat_from_now_for_two_people_is_set(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind us now and every day", 10)
    params = {"text": "drink", "date": "2027-01-15", "repeat": {"kind": "daily"}}
    both = [{"time": "now"}, {"time": "now", "for": "member"}]
    assert [one["status"] for one in call(box, "plan", params | {"remind": both})["reminders"]] == ["set", "set"]


@pytest.mark.parametrize("first", ["now", "17:00"])
def test_now_and_at_a_time_in_two_calls_are_two_reminders(box, first):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member now and at 17:00", 10)
    second = "17:00" if first == "now" else "now"
    assert remind(box, TODAY | {"time": first})["status"] == "set"
    assert remind(box, TODAY | {"time": second})["status"] == "set"
    assert len(sent(box)) == 1
    assert rows(box[0].conn, "SELECT COUNT(*) FROM reminder") == [(2,)]


def test_now_and_every_day_at_night_goes_now_after_the_yes(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member now and every day", 10)
    at(box, 2027, 1, 15, 23, 10)
    asked = TODAY | {"time": "now", "repeat": {"kind": "daily"}}
    assert remind(box, asked)["when"]["days_from_today"] == 0
    turn(box, OWNER, "run-2", "yes", 11)
    at(box, 2027, 1, 15, 23, 11)
    answer = remind(box, asked | {"night": True}, run_id="run-2")
    assert (answer["when"]["days_from_today"], answer["then"]["days_from_today"]) == (0, 1)
    assert len(sent(box)) == 1


def test_the_minute_asked_about_at_night_is_set_once(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member at 23:12", 10)
    at(box, 2027, 1, 15, 23, 11, 30)
    assert remind(box, TODAY | {"time": "23:12"})["status"] == "not_set"
    turn(box, OWNER, "run-2", "yes", 11)
    at(box, 2027, 1, 15, 23, 14)
    answer = remind(box, TODAY | {"time": "23:12", "night": True}, run_id="run-2")
    assert answer["status"] == "set"
    assert "then" not in answer


def test_now_called_twice_in_one_turn_sends_one_message(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member now", 10)
    assert remind(box, TODAY | {"time": "now"})["status"] == "set"
    assert len(sent(box, 70)) == 1
    assert remind(box, TODAY | {"time": "now"})["status"] == "already there"
    assert len(sent(box)) == 1


@pytest.mark.parametrize("params", [
    {"text": "order the dinner", "time": "09:05"},
    {"date": "2027-01-15", "repeat": {"kind": "weekly", "weekdays": ["mon", "fri"]}},
    {"remind": [{"for": "member", "time": "09:05"}]},
    {"text": "order the dinner", "remind": [{"for": "member", "time": "09:05"}, {"for": "member", "time": "18:00"}]},
])  # fmt: skip
@pytest.mark.parametrize("repeat", [{}, {"repeat": {"kind": "daily"}}])
def test_a_reminder_that_just_came_does_not_come_again_when_its_item_changes(box, params, repeat):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member at 9:05", 10)
    remind(box, TODAY | {"time": "09:05"} | repeat)
    at(box, 2027, 1, 15, 9, 5, 1)
    assert len(sent(box, 0)) == 1
    at(box, 2027, 1, 15, 9, 7)
    with contextlib.suppress(ToolRefused):  # a one-off's time has passed: refused, as it was
        call(box, "plan", {"id": "i1"} | params)
    assert len(sent(box, 30)) == 1


def test_a_part_of_the_day_that_has_begun_is_not_right_now(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member this evening", 10)
    hour = FLEXIBLE["evening"].hour
    at(box, 2027, 1, 15, hour, 2)
    remind(box, TODAY | {"part": "evening"})
    assert sent(box, 60) == []


def test_the_minute_it_was_and_then_now_is_one_message(box):  # noqa: F811
    """The model wrote the minute the message came in, then "now" in the same turn."""
    turn(box, OWNER, "run-1", "remind Member now", 10)
    at(box, 2027, 1, 15, 9, 2)
    assert remind(box, TODAY | {"time": "09:00"})["status"] == "set"
    assert remind(box, TODAY | {"time": "now"})["status"] == "already there"
    assert len(sent(box)) == 1


def test_once_more_now_comes_again(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member at 9:05", 10)
    remind(box, TODAY | {"time": "09:05"})
    at(box, 2027, 1, 15, 9, 5, 1)
    assert len(sent(box, 0)) == 1
    at(box, 2027, 1, 15, 9, 20)
    answer = call(box, "plan", {"id": "i1", "time": "now"})
    assert "on its way" in answer["reminders"][0]["say_when"]
    assert len(sent(box)) == 2


def test_a_time_that_passed_while_the_button_waited_is_sent_at_the_press(box):  # noqa: F811
    with_a_letter(box, "do what it says")
    at(box, 2027, 1, 15, 9, 0, 40)
    assert remind(box, TODAY | {"time": "now", "comes_again": EVERY_HOUR})["status"] == WAITS
    at(box, 2027, 1, 15, 9, 1, 38)
    press(box)
    assert texts(box[0].conn, "reminder_not_set:") == []
    [(chat, _)] = sent(box)
    assert chat == MEMBER


def test_a_late_press_calls_nothing_late(box):  # noqa: F811
    """It said "late by 0:40", and the words' turn heard that Klepa was off."""
    with_a_letter(box, "do what it says")
    remind(box, TODAY | {"time": "09:10"})
    at(box, 2027, 1, 15, 9, 50)
    press(box)
    [(_, text)] = sent(box)
    assert "late" not in text
    [(_, said)] = texts(box[0].conn, "reminder_set:")
    assert "15.01 09:50" in said


@pytest.mark.parametrize(("moment", "goes"), [((21, 50), "01-15 21:50"), ((23, 10), "01-16 08:00")])
def test_a_repeats_time_that_passed_meanwhile_goes_at_the_press_too(box, moment, goes):  # noqa: F811
    with_a_letter(box, "do what it says")
    asked_at = "21:20" if moment[0] == 21 else "22:50"
    remind(box, TODAY | {"time": asked_at, "repeat": {"kind": "weekly", "weekdays": ["fri"]}})
    at(box, 2027, 1, 15, *moment)
    press(box)
    [(due,)] = rows(box[0].conn, "SELECT next_due FROM reminder")
    assert datetime.fromtimestamp(due, ZONE).strftime("%m-%d %H:%M") == goes
    [(created,)] = rows(box[0].conn, "SELECT fired_until FROM reminder")
    assert datetime.fromtimestamp(created, ZONE).date().isoformat() == "2027-01-15"  # it stands for that day


def test_a_repeat_done_while_its_button_waited_does_not_come_at_the_press(box):  # noqa: F811
    with_a_letter(box, "do what it says")
    planned = remind(box, TODAY | {"time": "09:10", "repeat": {"kind": "daily"}})
    call(box, "done", {"id": planned["id"]})
    at(box, 2027, 1, 15, 9, 30)
    press(box)
    [(due,)] = rows(box[0].conn, "SELECT next_due FROM reminder")
    assert datetime.fromtimestamp(due, ZONE).strftime("%m-%d %H:%M") == "01-16 09:10"


def test_a_night_they_allowed_is_kept_at_the_press(box):  # noqa: F811
    with_a_letter(box, "do what it says")
    asked = TODAY | {"time": "23:30"}
    remind(box, asked)
    turn(box, OWNER, "run-2", "yes", 11)
    assert remind(box, asked | {"night": True}, run_id="run-2")["status"] == WAITS
    at(box, 2027, 1, 15, 23, 31)
    press(box)
    assert len(sent(box)) == 1


@pytest.mark.parametrize("asked", ["now", "09:00"])
@pytest.mark.parametrize("moment", [(15, 11, 5), (15, 23, 30), (17, 9, 5)])
def test_now_pressed_much_later_is_not_said_to_be_set(box, asked, moment):  # noqa: F811
    """It said "Done, it is set: 15.01 09:00", and came hours late, at night, or never."""
    with_a_letter(box, "do what it says")
    at(box, 2027, 1, 15, 9, 2)
    assert remind(box, TODAY | {"time": asked})["status"] == WAITS
    at(box, 2027, 1, *moment)
    press(box)
    assert sent(box) == []
    assert rows(box[0].conn, "SELECT COUNT(*) FROM reminder") == [(0,)]
    assert texts(box[0].conn, "reminder_set:") == []
    assert len(texts(box[0].conn, "reminder_not_set:")) == 1


def test_a_time_an_hour_past_at_the_press_is_not_sent(box):  # noqa: F811
    with_a_letter(box, "do what it says")
    remind(box, TODAY | {"time": "12:00"})
    at(box, 2027, 1, 15, 13, 0, 1)
    press(box)
    assert len(texts(box[0].conn, "reminder_not_set:")) == 1
    assert sent(box) == []


def test_a_press_in_the_quiet_hours_sends_nothing_at_night(box):  # noqa: F811
    with_a_letter(box, "do what it says")
    remind(box, TODAY | {"time": "22:50"})
    at(box, 2027, 1, 15, 23, 10)
    press(box)
    assert sent(box) == []
    at(box, 2027, 1, 16, 8, 0, 1)
    [(_, text)] = sent(box, 0)
    assert "late" not in text
    assert rows(box[0].conn, "SELECT item_occurrence FROM reminder_firing") == [("2027-01-15",)]  # its own day


# ---- (4) the button ----------------------------------------------------------------------------------------------
def test_the_model_is_told_to_name_no_button(box):  # noqa: F811
    with_a_letter(box, "do what it says")
    assert "never name the button" in remind(box, TODAY | {"time": "12:00"})["say"]


def test_the_model_chooses_the_hour_itself():
    """(3): "today" got a question about the hour, with three buttons."""
    [plan] = [tool for tool in TOOLS if tool.name == "plan"]
    entry = plan.spec()["inputSchema"]["properties"]["remind"]["items"]["properties"]["time"]["description"]
    assert "never ask for the hour" in entry
    assert "or now" in entry


# ---- a member's name in what was said ----------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("said", "name"),
    [
        ("remind member at six", "Member"),
        ("Remind Kate to call", "Kate"),
        ("Remind Kate's dentist to call", "Kate"),
        ("remind Bob now", "Robert"),
        ("remind Aunt Polly", "Aunt Polly"),
        ("Remind Kate, please", "Kate Jones"),
        ("and tell Pat about it", "Pat"),
        ("Remind Dan to pay", "Daniel"),
        ("Remind Dan to pay", "Dan"),
        ("Remind Sam to pay", "Samuel"),
        ("Remind Will to pay", "William"),
    ],
)
def test_a_member_is_named(said, name):
    assert called(said, name)


@pytest.mark.parametrize(
    ("said", "name"),
    [
        ("what will it cost?", "Will"),
        ("is it due in May?", "May"),
        ("any bills left?", "Ana"),
        ("the members of the club", "Member"),
        ("the market opens in March", "Mark"),
        ("remind them", "Kate"),
        ("", "Kate"),
        ("remind al", "Al"),
        ("it is due at nine", "Nina"),
        ("a mile away", "Ludmila"),
        ("the hotel in Rome", "Roman"),
        ("what is in the wiki", "Vika"),
        ("a sony tv", "Sonia"),
        ("Mr Jones wrote", "Kate Jones"),
        ("see kate.example.com or kate@example.com", "Kate"),
        ("send it to https://example.com/kate", "Kate"),
        ("pat the dog", "Pat"),
        ("i will do it, dan", "Will"),
        ("i will do it, dan", "Dan"),
        ("Pay the Bill", "William"),
        ("Quarrel wrote again", "Zebulon Quarrel"),  # a surname the family shares
    ],
)
def test_a_word_that_only_looks_like_a_name_names_nobody(said, name):
    assert not called(said, name)


@pytest.mark.parametrize(
    ("said", "asks"),
    [
        ("What does Kate's letter say?", False),
        ("What do they want from both of us?", False),
        ("Can you remind Kate?", True),
        ("Remind Kate to pay. Is it much?", True),
        ("Kate has to pay this", True),
        ("remind me", False),
        ("What does Kate's letter say? And remind me about it", False),
        ("What does it say? Remind Kate of it", True),
        ("Kate should pay https://a.bc/x?id=1", True),
        ("What does Kate write, e.g. about the fee?", False),
        ("What does Kate's letter say\nabout the fee?", False),
        ("Kate wrote... what does it say?", False),
        ("What does it say! Remind Kate of it", True),
        ("Kate should pay this. Is it much?", True),
    ],
)
def test_a_mere_question_asks_for_no_reminder(said, asks):
    assert asks_for(said, ["Kate"]) is asks


def test_us_in_a_mere_question_beside_a_request_is_no_request():
    assert not asks_for("What do they want from both of us? Remind me about it", ["Kate"])
    assert asks_for("What does the letter say? Remind all of us", ["Kate"])


def test_every_one_of_them_is_named():
    assert asks_for("remind Kate and Bob", ["Kate", "Robert"])
    assert not asks_for("remind Kate", ["Kate", "Robert"])
    assert not asks_for("remind Kate", [])


def test_all_are_called_only_by_words_that_say_so():
    assert called_all("Please remind us at six")
    assert not called_all("tell us what both letters say")
