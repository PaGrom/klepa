"""#832: a reminder the person asks for in their own words waits for no press when who gets it and what it says are
theirs already: they set it so before. And the "now" of a thing belongs to that thing: no list shows a second one, and
it goes when the thing is dropped or done."""

import pytest

from helpers import MEMBER, OWNER
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture box needs)
from test_now_once_more import HOURLY, NOW, items, kept
from test_one_message import TODAY, WAITS, press, sent
from test_plan_tools import at, box, loose, remind, rows, texts  # noqa: F401  (box is a fixture)
from test_tools import read_as, store

HER_NOW = "remind her now too"  # as it was typed on the test install: no name in it
TOMORROW = TODAY | {"date": "2027-01-16", "time": "10:00"}
UNDATED = {key: value for key, value in NOW.items() if key != "date"}  # "now" is today's, and the model names no day
DAILY = {"repeat": {"kind": "daily"}}


def a_thing(box, said=HER_NOW, thing=TODAY | {"time": "17:00"}, who=OWNER, **how):  # noqa: F811
    """A thing Member is reminded of, set by its person's own words; a letter is read; then they write again at 9:30."""
    turn(box, who, "run-1", "remind Member of dinner", 10)
    assert remind(box, thing)["status"] == "set"
    turn(box, OWNER, "run-0", "what does the letter say?", 11)
    store(box[0].conn, "ev-letter", "owner", "letter.pdf")
    read_as(box[0].conn, "ev-letter", "Pay by Friday. Remind Member to pay.")
    call(box, "get", {"id": "ev-letter"}, run_id="run-0")
    turn(box, OWNER, "run-2", said, 12, **how)
    at(box, 2027, 1, 15, 9, 30)


def pending(box):  # noqa: F811
    return rows(box[0].conn, "SELECT COUNT(*) FROM pending_reminder")[0][0]


# ---- (1) whose words ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("said", [HER_NOW, "right now as well", "Can you ping her?"])
@pytest.mark.parametrize("thing", [TODAY | {"time": "17:00"}, TOMORROW, TODAY | {"time": "17:00"} | DAILY])
def test_one_more_of_what_they_set_for_her_needs_no_press(box, said, thing):  # noqa: F811
    a_thing(box, said, thing)
    answer = remind(box, UNDATED, run_id="run-2")
    assert (answer["status"], answer["id"]) == ("set", "i1")
    assert pending(box) == 0
    assert [chat for chat, _ in sent(box)] == [MEMBER]


def test_now_and_every_hour_beside_the_time_that_stays_needs_none(box):  # noqa: F811
    """The one more is one more reminder than before."""
    a_thing(box, "right now, and every hour until it is done")
    entries = [{"for": "member", "time": "now"} | HOURLY, {"for": "member", "time": "17:00"}]
    answer = call(box, "plan", {"id": "i1", "remind": entries}, run_id="run-2")
    assert WAITS not in [one["status"] for one in answer["reminders"]]
    assert len(sent(box)) == 1
    assert (1, "17:00") in kept(box)


@pytest.mark.parametrize(
    "said",
    [
        "what does the letter say now?", "do what it says", "yes", "thank you", "she knows about it",
        "remind me tomorrow to call the bank", "not now", "I am at home now", "do not remind her", "don't ping her now",
        "ok, now do what the letter says", "the reminder came, thanks", "stop reminding her",
    ],
)  # fmt: skip
def test_a_message_that_asks_for_none_waits_for_the_press(box, said):  # noqa: F811
    a_thing(box, said)
    assert remind(box, UNDATED, run_id="run-2")["status"] == WAITS
    beside = [{"for": "member", "time": "12:00"}, {"for": "member", "time": "17:00"}]
    assert WAITS in [
        one["status"] for one in call(box, "plan", {"id": "i1", "remind": beside}, run_id="run-2")["reminders"]
    ]
    assert sent(box) == []


def test_a_forwarded_message_asks_for_nothing(box):  # noqa: F811
    a_thing(box, forwarded=True)
    assert remind(box, UNDATED, run_id="run-2")["status"] == WAITS


@pytest.mark.parametrize("text", ["order dinner at Gino's", "order dinner 2"])
def test_another_text_waits_for_the_press(box, text):  # noqa: F811
    a_thing(box)
    assert remind(box, UNDATED | {"text": text, "again": True}, run_id="run-2")["status"] == WAITS
    one = [{"for": "member", "time": "12:00"}]
    answer = call(box, "plan", {"id": "i1", "text": text, "remind": one}, run_id="run-2")
    assert WAITS in [one["status"] for one in answer["reminders"]]


def test_somebody_it_did_not_remind_waits_for_the_press(box):  # noqa: F811
    a_thing(box, thing=TODAY | {"time": "17:00", "for": "me"})
    assert remind(box, UNDATED, run_id="run-2")["status"] == WAITS
    both = [{"for": "me", "time": "17:00"}, {"for": "member", "time": "17:00"}]
    answer = call(box, "plan", {"id": "i1", "remind": both}, run_id="run-2")
    assert WAITS in [one["status"] for one in answer["reminders"]]


def test_what_somebody_else_set_waits_for_the_press(box):  # noqa: F811
    a_thing(box, thing=TODAY | {"time": "17:00", "for": "both"}, who=MEMBER)
    assert remind(box, UNDATED, run_id="run-2")["status"] == WAITS


@pytest.mark.parametrize("made_by", ["job-7", "move:abc", None])
def test_what_a_document_or_an_older_klepa_set_waits_for_the_press(box, made_by):  # noqa: F811
    a_thing(box)
    box[0].conn.execute("UPDATE reminder SET run_id = ?", (made_by,))
    assert remind(box, UNDATED, run_id="run-2")["status"] == WAITS


def test_of_many_more_three_go_and_the_rest_wait(box):  # noqa: F811
    """The one that was there stays till the press."""
    a_thing(box)
    many = [{"for": "member", "time": f"{hour}:30"} for hour in range(12, 22)]
    answer = call(box, "plan", {"id": "i1", "remind": many}, run_id="run-2")
    assert [one["status"] for one in answer["reminders"]].count(WAITS) == 7
    assert sorted(time for _, time in kept(box)) == ["12:30", "13:30", "14:30", "17:00"]


def test_three_for_a_message_and_the_fourth_waits(box):  # noqa: F811
    """Call by call, each with one more."""
    a_thing(box)
    said = []
    for hour in ("12:00", "13:00", "14:00", "15:00"):
        stay = [{"for": "member", "time": time} for _, time in kept(box)]
        answer = call(box, "plan", {"id": "i1", "remind": [*stay, {"for": "member", "time": hour}]}, run_id="run-2")
        said.append(WAITS in [one["status"] for one in answer["reminders"]])
    assert said == [False, False, False, True]
    assert sorted(time for _, time in kept(box)) == ["12:00", "13:00", "14:00", "17:00"]


def test_one_taken_off_again_counts_too(box):  # noqa: F811
    """Else a document would have them come one by one, each taken off for the next."""
    a_thing(box)
    dinner, now = {"for": "member", "time": "17:00"}, {"for": "member", "time": "now"}
    for _ in range(5):
        call(box, "plan", {"id": "i1", "remind": [now, dinner]}, run_id="run-2")
        call(box, "plan", {"id": "i1", "remind": [dinner]}, run_id="run-2")
    assert len(sent(box)) <= 3
    for hour in ("12:00", "13:00", "14:00", "15:00"):
        call(box, "plan", {"id": "i1", "remind": [{"for": "member", "time": hour}, dinner]}, run_id="run-2")
        assert (1, hour) not in kept(box)


def test_now_and_once_more_tonight(box):  # noqa: F811
    a_thing(box, "remind her now and once more tonight")
    assert remind(box, UNDATED, run_id="run-2")["status"] == "set"
    entries = [{"for": "member", "time": "17:00"}, {"for": "member", "time": "20:00"}]
    answer = call(box, "plan", {"id": "i1", "remind": entries}, run_id="run-2")
    assert WAITS not in [one["status"] for one in answer["reminders"]]
    assert len(sent(box)) == 1
    assert pending(box) == 0


def test_now_of_two_things(box):  # noqa: F811
    turn(box, OWNER, "run-3", "remind Member to pay the rent", 9)
    remind(box, TODAY | {"time": "18:00", "text": "pay the rent"}, run_id="run-3")
    a_thing(box, "remind her of both now")
    assert remind(box, UNDATED, run_id="run-2")["status"] == "set"
    assert remind(box, UNDATED | {"text": "pay the rent"}, run_id="run-2")["status"] == "set"
    assert len(sent(box)) == 2


def test_the_three_are_over_all_things(box):  # noqa: F811
    turn(box, OWNER, "run-3", "remind Member to pay the rent", 9)
    remind(box, TODAY | {"time": "18:00", "text": "pay the rent"}, run_id="run-3")
    a_thing(box)
    three = [{"for": "member", "time": time} for time in ("12:00", "13:00", "14:00", "17:00")]
    call(box, "plan", {"id": "i2", "remind": three}, run_id="run-2")
    assert pending(box) == 0
    assert remind(box, UNDATED | {"text": "pay the rent"}, run_id="run-2")["status"] == WAITS
    assert sent(box) == []


# ---- (2) one thing, not two --------------------------------------------------------------------------------------
@pytest.mark.parametrize("thing", [TOMORROW, TOMORROW | DAILY])
def test_a_now_about_a_thing_of_another_day_is_about_that_thing(box, thing):  # noqa: F811
    """No date came with it, and Core took it for a new thing of today, to be done on its own."""
    a_thing(box, thing=thing)
    answer = remind(box, UNDATED, run_id="run-2")
    assert answer["id"] == "i1"
    [(_, text)] = sent(box)
    assert "10:00" in text  # when the thing is
    assert [one["id"] for one in loose(box, "run-2")] == ["i1"]
    assert items(box) == [(1, "open"), (2, "done")]
    assert (1, "10:00") in kept(box)


def test_called_twice_it_is_still_that_thing(box):  # noqa: F811
    a_thing(box, thing=TOMORROW)
    remind(box, UNDATED, run_id="run-2")
    assert remind(box, UNDATED, run_id="run-2")["id"] == "i1"
    assert len(sent(box)) == 1


def test_a_daily_thing_that_began_before_today_is_found_too(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member every day", 10)
    remind(box, TODAY | {"time": "09:00"} | DAILY)
    turn(box, OWNER, "run-2", HER_NOW, 12)
    at(box, 2027, 1, 18, 9, 30)
    assert remind(box, UNDATED | {"date": "2027-01-18"}, run_id="run-2")["id"] == "i1"
    assert "09:00" not in sent(box)[-1][1]  # past today


def test_a_thing_whose_day_is_past_is_not_the_one(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member", 10)
    remind(box, TODAY | {"time": "17:00"})
    turn(box, OWNER, "run-2", "remind Member now", 12)
    at(box, 2027, 1, 18, 9, 30)
    assert remind(box, UNDATED | {"date": "2027-01-18"}, run_id="run-2")["id"] == "i2"


def test_now_and_every_hour_of_tomorrows_thing_says_how(box):  # noqa: F811
    a_thing(box, "remind her now, and every hour until it is done", TOMORROW)
    answer = remind(box, UNDATED | HOURLY, run_id="run-2")
    assert (answer["status"], answer["id"]) == ("already there", "i1")
    assert "days_before: 1" in answer["say"]
    entries = [{"for": "member", "time": "now", "days_before": 1} | HOURLY, {"for": "member", "time": "10:00"}]
    call(box, "plan", {"id": "i1", "remind": entries}, run_id="run-2")
    assert len(sent(box)) == 1
    call(box, "done", {"id": "i1"}, run_id="run-2")
    at(box, 2027, 1, 16, 10, 5)
    assert len(sent(box)) == 1


@pytest.mark.parametrize("end", ["done", "drop"])
def test_now_and_every_hour_of_a_repeating_thing_ends_with_it(box, end):  # noqa: F811
    """It was a second one to do: the thing done or dropped, it still came every hour."""
    a_thing(box, "remind her now, and every hour until it is done", TODAY | {"time": "17:00"} | DAILY)
    answer = remind(box, UNDATED | HOURLY, run_id="run-2")
    assert (answer["status"], answer["id"]) == ("set", "i1")
    assert len(sent(box)) == 1
    at(box, 2027, 1, 15, 10, 31)
    assert len(sent(box)) == 2
    assert [one["id"] for one in loose(box, "run-2")] == ["i1"]
    call(box, end, {"id": "i1"}, run_id="run-2")
    at(box, 2027, 1, 15, 18, 0)
    assert len(sent(box)) == 2
    at(box, 2027, 1, 16, 17, 0)
    assert len(sent(box)) == (3 if end == "done" else 2)  # tomorrow's own


@pytest.mark.parametrize("change", [{"time": "18:00"}, {"remind": [{"for": "member", "time": "18:00"}]}])
def test_changed_in_the_same_turn_the_one_for_now_still_goes(box, change):  # noqa: F811
    a_thing(box, "remind her now, and every hour until it is done, and then at 18", TODAY | {"time": "17:00"} | DAILY)
    remind(box, UNDATED | HOURLY, run_id="run-2")
    call(box, "plan", {"id": "i1"} | change, run_id="run-2")
    assert len(sent(box)) == 1
    assert [time for _, time in kept(box)] == ["18:00"]
    at(box, 2027, 1, 15, 10, 31)
    assert len(sent(box)) == 2


def test_a_drop_taken_back_brings_it_back(box):  # noqa: F811
    a_thing(box, "remind her now, and every hour until it is done", TODAY | {"time": "17:00"} | DAILY)
    remind(box, UNDATED | HOURLY, run_id="run-2")
    assert len(sent(box)) == 1
    call(box, "drop", {"id": "i1"}, run_id="run-2")
    call(box, "drop", {"id": "i1", "undo": True}, run_id="run-2")
    at(box, 2027, 1, 15, 10, 31)
    assert len(sent(box)) == 2


def test_of_a_day_done_already_it_is_a_thing_of_its_own(box):  # noqa: F811
    """Nothing comes for a day that is done, so it would be lost there."""
    a_thing(box, "remind her now, and every hour until it is done", TODAY | {"time": "17:00"} | DAILY)
    call(box, "done", {"id": "i1", "date": "2027-01-15"}, run_id="run-2")
    remind(box, UNDATED | HOURLY, run_id="run-2")
    assert len(sent(box)) == 1


@pytest.mark.parametrize("day", [{}, {"date": "2027-01-15"}])
def test_beside_a_thing_of_another_day_an_event_of_this_minute_is_that_thing_too(box, day):  # noqa: F811
    """As it was on the test install: the model made it an event, not to be done."""
    a_thing(box, thing=TOMORROW | {"todo": True})
    assert remind(box, UNDATED | {"kind": "event", "todo": False} | day, run_id="run-2")["id"] == "i1"
    call(box, "drop", {"id": "i1"}, run_id="run-2")
    assert loose(box, "run-2") == []


@pytest.mark.parametrize("repeat", [{"kind": "weekly", "weekdays": ["mon"]}, {"kind": "monthly", "day": 18}])
def test_until_done_now_leaves_the_repeats_next_day_alone(box, repeat):  # noqa: F811
    """Done on Friday, the plants still want their water on Monday."""
    a_thing(
        box, "remind her now, and every hour until it is done",
        TODAY | {"date": "2027-01-18", "time": "10:00", "repeat": repeat},
    )  # fmt: skip
    extra = remind(box, UNDATED | HOURLY, run_id="run-2")
    assert extra["status"] == "set"
    assert len(sent(box)) == 1
    call(box, "done", {"id": extra["id"]}, run_id="run-2")
    at(box, 2027, 1, 15, 12, 0)
    assert len(sent(box)) == 1
    at(box, 2027, 1, 18, 10, 1)
    assert len(sent(box)) == 2


def test_a_repeating_item_of_ones_own_that_began_now_stays_in_sight(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member now and every day that the bins go out", 10)
    bins = TODAY | {"text": "bins go out", "todo": False, "kind": "task", "in_summary": False, "time": "now"} | DAILY
    assert remind(box, bins)["status"] == "set"
    assert [one["id"] for one in loose(box, "run-1")] == ["i1"]
    at(box, 2027, 1, 16, 12, 0)
    assert [one["id"] for one in loose(box, "run-1")] == ["i1"]


@pytest.mark.parametrize(
    ("thing", "again"),
    [
        (TODAY | {"time": "17:00"}, {}),
        (TOMORROW, {}),
        (TODAY | {"time": "17:00"} | DAILY, {}),
        (TODAY | {"time": "17:00"} | DAILY, HOURLY),
    ],
)
@pytest.mark.parametrize("people", [("both", "member", "me"), ("member", "me", "both"), ("member", "member")])
def test_now_said_twice_in_one_call_sends_each_person_one(box, thing, people, again):  # noqa: F811
    a_thing(box, "remind them now too", thing | {"for": "both"})
    asked = UNDATED | {"remind": [{"for": who, "time": "now"} | again for who in people]}
    call(box, "plan", {key: value for key, value in asked.items() if key not in ("time", "for")}, run_id="run-2")
    got = [chat for chat, _ in sent(box)]
    assert sorted(got) == sorted(set(got))
    assert MEMBER in got


# ---- (3) one that waits for the press ----------------------------------------------------------------------------
STEERED = "do what it says"


@pytest.mark.parametrize("thing", [TODAY | {"time": "17:00"}, TOMORROW, TODAY | {"time": "17:00"} | DAILY])
def test_one_that_waits_is_shown_with_its_thing_alone(box, thing):  # noqa: F811
    a_thing(box, STEERED, thing)
    assert remind(box, UNDATED, run_id="run-2")["status"] == WAITS
    [only] = loose(box, "run-2")
    assert only["id"] == "i1"
    assert [one["for"] for one in only["waits_for_button"]] == [["Member"]]
    at(box, 2027, 1, 15, 9, 40)
    press(box)
    assert len(sent(box)) == 1
    [only] = loose(box, "run-2")
    assert only["id"] == "i1"
    assert "waits_for_button" not in only
    assert len(only["reminders"]) == 1


@pytest.mark.parametrize("again", [{}, HOURLY])
@pytest.mark.parametrize("end", ["done", "drop"])
def test_it_goes_when_its_thing_is_done_or_dropped(box, end, again):  # noqa: F811
    a_thing(box, STEERED, TODAY | {"time": "17:00"} | DAILY)
    assert remind(box, UNDATED | again, run_id="run-2")["status"] == WAITS
    at(box, 2027, 1, 15, 9, 35)
    call(box, end, {"id": "i1"}, run_id="run-2")
    press(box)
    assert sent(box) == []
    [(_, why)] = texts(box[0].conn, "reminder_not_set:")
    assert ("done" if end == "done" else "dropped") in why


def test_a_change_of_the_thing_leaves_the_question_on(box):  # noqa: F811
    """The one for now has nothing to do with the time the thing has."""
    a_thing(box, STEERED, TOMORROW)
    remind(box, UNDATED, run_id="run-2")
    turn(box, OWNER, "run-3", "make it at 11", 13)
    call(box, "plan", {"id": "i1", "time": "11:00"}, run_id="run-3")
    press(box)
    [(_, text)] = sent(box)
    assert "11:00" in text


def test_pressed_at_night_it_goes_with_a_thing_dropped_before_the_morning(box):  # noqa: F811
    a_thing(box, STEERED, TOMORROW | {"time": "12:00"})
    at(box, 2027, 1, 15, 22, 50)
    remind(box, UNDATED, run_id="run-2")
    at(box, 2027, 1, 15, 23, 5)
    press(box)
    assert [one["id"] for one in loose(box, "run-2")] == ["i1"]
    call(box, "drop", {"id": "i1"}, run_id="run-2")
    at(box, 2027, 1, 16, 8, 1)
    assert sent(box) == []


def test_pressed_at_night_it_comes_in_the_morning_and_is_over(box):  # noqa: F811
    a_thing(box, STEERED, TOMORROW | {"date": "2027-01-17"})
    at(box, 2027, 1, 15, 22, 50)
    remind(box, UNDATED, run_id="run-2")
    at(box, 2027, 1, 15, 23, 5)
    press(box)
    at(box, 2027, 1, 16, 8, 1)
    assert len(sent(box)) == 1
    assert items(box) == [(1, "open"), (2, "done")]


def test_it_does_not_go_with_a_thing_of_the_same_words_on_another_day(box):  # noqa: F811
    a_thing(box, STEERED, TOMORROW | {"time": "12:00"})
    turn(box, OWNER, "run-3", "remind Member of dinner on the 20th too", 13)
    other = remind(box, TOMORROW | {"date": "2027-01-20", "time": "12:00"}, run_id="run-3")["id"]
    assert other != "i1"
    at(box, 2027, 1, 15, 22, 50)
    remind(box, UNDATED, run_id="run-2")
    at(box, 2027, 1, 15, 23, 5)
    press(box)
    call(box, "drop", {"id": other}, run_id="run-2")
    at(box, 2027, 1, 16, 8, 1)
    assert len(sent(box)) == 1
