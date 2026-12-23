"""#786: one message, one answer. A reminder for another person that the person's own message asks for is set at once;
what only a document or a forwarded text said still waits for their press (spec 6.3). "Right now" goes out at once, and
a time that passed while a button waited is sent at the press."""

from datetime import datetime

import pytest

from helpers import MEMBER, OWNER, record
from klepa_core.called import called, called_all
from klepa_core.host.tools import TOOLS, ToolRefused
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture box needs)
from test_plan_tools import ZONE, at, box, remind, rows, texts  # noqa: F401  (box is a fixture)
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


def sent(box):  # noqa: F811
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
    box[0].messages = type("Pressed", (), {
        "text": lambda self, chat, message, sender, pressed=True: "Yes, remind Member" if pressed else None,
    })()  # fmt: skip
    assert remind(box, TODAY | {"time": "12:00"})["status"] == WAITS


def test_both_waits_unless_the_message_asks_for_both(box):  # noqa: F811
    with_a_letter(box, "remind me to pay this")
    assert remind(box, TODAY | {"for": "both", "time": "12:00"})["status"] == WAITS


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
    assert "at once" in answer["say_when"]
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


def test_now_on_another_day_is_refused(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member now", 10)
    with pytest.raises(ToolRefused, match="now is today"):
        remind(box, TODAY | {"date": "2027-01-16", "time": "now"})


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
    at(box, 2027, 1, 15, 9, 5, 40)
    assert len(sent(box)) == 1


def test_a_time_that_passed_while_the_button_waited_is_sent_at_the_press(box):  # noqa: F811
    with_a_letter(box, "do what it says")
    at(box, 2027, 1, 15, 9, 0, 40)
    assert remind(box, TODAY | {"time": "now", "comes_again": EVERY_HOUR})["status"] == WAITS
    at(box, 2027, 1, 15, 9, 1, 38)
    press(box)
    assert texts(box[0].conn, "reminder_not_set:") == []
    [(chat, _)] = sent(box)
    assert chat == MEMBER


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
    assert len(sent(box)) == 1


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
    ],
)
def test_a_word_that_only_looks_like_a_name_names_nobody(said, name):
    assert not called(said, name)


def test_all_are_called_only_by_words_that_say_so():
    assert called_all("Please remind us at six")
    assert not called_all("tell us what both letters say")
