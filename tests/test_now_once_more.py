"""#800: "now" about a thing that is there already sends one more, at once, and leaves its other reminders as they are;
a call made twice in one turn sends one message, however it was made."""

import pytest

from helpers import MEMBER, OWNER
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture box needs)
from test_one_message import TODAY, WAITS, a_letter, sent
from test_plan_tools import at, box, remind, rows  # noqa: F401  (box is a fixture)

NOW = TODAY | {"time": "now"}
SET = {key: value for key, value in NOW.items() if key != "for"}  # as plan takes it
HOURLY = {"comes_again": {"every": "hour", "until_done": True}}


def there(box, **more):  # noqa: F811
    """Dinner at 17:00, set by an earlier message; then the person writes again at 9:30."""
    turn(box, OWNER, "run-1", "remind Member at 17:00", 10)
    assert remind(box, TODAY | {"time": "17:00"} | more)["status"] == "set"
    again(box)


def again(box, run_id="run-2", message=11, moment=(9, 30)):  # noqa: F811
    turn(box, OWNER, run_id, "remind Member now", message)
    at(box, 2027, 1, 15, *moment)


def kept(box):  # noqa: F811
    return rows(box[0].conn, "SELECT item_id, at_time FROM reminder WHERE state = 'active' ORDER BY id")


def test_now_in_a_later_message_sends_one_more_and_leaves_the_other(box):  # noqa: F811
    there(box)
    answer = call(box, "plan", SET | {"remind": [{"for": "member"}]}, run_id="run-2")
    assert (answer["status"], answer["id"]) == ("planned", "i1")
    assert "on its way" in answer["reminders"][0]["say_when"]
    assert "stay as they were" in answer["say"]
    assert [chat for chat, _ in sent(box)] == [MEMBER]
    assert kept(box) == [(1, "17:00")]


def test_again_now_after_a_first_now_is_one_thing_with_one_tick(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member now", 10)
    remind(box, NOW | HOURLY)
    assert len(sent(box)) == 1
    again(box)
    assert remind(box, NOW | HOURLY, run_id="run-2")["id"] == "i1"
    assert len(sent(box)) == 2
    call(box, "done", {"id": "i1"}, run_id="run-2")
    at(box, 2027, 1, 15, 12, 0)
    assert len(sent(box)) == 2


@pytest.mark.parametrize("more", [{}, {"again": True}])
def test_called_twice_in_the_turn_it_sends_one_more(box, more):  # noqa: F811
    there(box)
    remind(box, NOW, run_id="run-2")
    assert len(sent(box, 70)) == 1
    second = remind(box, NOW | more, run_id="run-2")
    assert second["status"] == "already there"
    assert "Ask nothing" in second["say"]
    assert "again: true" not in second["say"]
    assert len(sent(box)) == 1


def test_a_first_now_called_twice_with_again_sends_one(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member now", 10)
    remind(box, NOW | {"again": True})
    assert remind(box, NOW | {"again": True})["status"] == "already there"
    assert len(sent(box)) == 1
    assert rows(box[0].conn, "SELECT COUNT(*) FROM item") == [(1,)]


def test_someone_named_only_in_the_second_call_still_gets_it(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind us both now", 10)
    remind(box, NOW)
    both = SET | {"remind": [{"for": "member"}, {"for": "me"}]}
    assert len(call(box, "plan", both)["reminders"]) == 1
    assert sorted(chat for chat, _ in sent(box)) == sorted([MEMBER, OWNER])


def test_a_repeating_thing_keeps_its_repeat_and_now_is_a_thing_of_its_own(box):  # noqa: F811
    there(box, repeat={"kind": "daily"})
    assert remind(box, NOW, run_id="run-2")["id"] == "i2"
    assert len(sent(box)) == 1
    assert (1, "17:00") in kept(box)
    assert rows(box[0].conn, "SELECT json_extract(rule, '$.kind') FROM item WHERE id = 1") == [("daily",)]


def test_another_dose_is_asked_about_as_before(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member at 17:00", 10)
    remind(box, TODAY | {"text": "syrup 1.5 ml", "time": "17:00"})
    again(box)
    assert remind(box, NOW | {"text": "syrup 15 ml"}, run_id="run-2")["status"] == "already there"
    assert sent(box) == []


def test_a_private_thing_stays_private(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind me at 17:00, it is a surprise", 10)
    mine = {"text": "wrap the gift", "date": "2027-01-15", "for": "me"}
    remind(box, mine | {"time": "17:00", "private": True})
    again(box)
    assert remind(box, mine | {"time": "now"}, run_id="run-2")["id"] == "i1"
    assert rows(box[0].conn, "SELECT space_id FROM item") == [("personal:owner",)]


def test_a_shared_thing_asked_for_in_private_is_not_added_to(box):  # noqa: F811
    there(box)
    answer = remind(box, NOW | {"private": True}, run_id="run-2")
    assert answer["status"] == "already there"
    assert sent(box) == []


@pytest.mark.parametrize("more", [{"matter": "m1"}, {"until": "2027-01-20"}])
def test_a_call_that_says_more_of_the_thing_is_asked_about(box, more):  # noqa: F811
    there(box)
    call(box, "matter", {"title": "A party"}, run_id="run-2")
    assert remind(box, NOW | more, run_id="run-2")["status"] == "already there"
    assert sent(box) == []


def test_a_bill_is_asked_about_as_before(box):  # noqa: F811
    turn(box, OWNER, "run-1", "a bill", 10)
    call(
        box,
        "plan",
        {"text": "pay the power", "date": "2027-01-15", "nudge": True, "repeat": {"kind": "monthly", "day": 15}},
    )
    again(box)
    assert remind(box, {"text": "pay the power", "date": "2027-01-15", "time": "now"}, run_id="run-2")["status"] == (
        "already there"
    )


def test_at_night_it_asks_once_and_the_yes_sends_it(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member at 17:00", 10)
    remind(box, TODAY | {"time": "17:00"})
    again(box, moment=(23, 10))
    before = len(sent(box, 0))  # the one of 17:00
    assert remind(box, NOW, run_id="run-2")["status"] == "not_set"
    assert len(sent(box)) == before
    turn(box, OWNER, "run-3", "yes", 12)
    at(box, 2027, 1, 15, 23, 12)
    assert remind(box, NOW | {"night": True}, run_id="run-3")["id"] == "i1"
    assert len(sent(box)) == before + 1


def test_what_a_document_asks_for_waits_for_one_press(box):  # noqa: F811
    there(box)
    turn(box, OWNER, "run-3", "what does the letter say?", 12)
    a_letter(box)
    assert remind(box, NOW, run_id="run-3")["status"] == WAITS
    assert remind(box, NOW, run_id="run-3")["status"] == "already there"
    assert rows(box[0].conn, "SELECT COUNT(*) FROM pending_reminder") == [(1,)]


def test_a_named_time_in_a_later_message_is_still_a_question(box):  # noqa: F811
    there(box)
    assert remind(box, TODAY | {"time": "18:00"}, run_id="run-2")["status"] == "already there"


@pytest.mark.parametrize(("change", "comes"), [
    ({"time": "18:00"}, [("2027-01-15", "18:00")]),
    ({"date": "2027-01-16"}, [("2027-01-16", "17:00")]),
])  # fmt: skip
def test_moved_later_the_thing_reminds_once(box, change, comes):  # noqa: F811
    """The one that went out at once came back with the thing: two at 18:00."""
    there(box)
    remind(box, NOW | HOURLY, run_id="run-2")
    assert len(sent(box)) == 1
    call(box, "plan", {"id": "i1"} | change, run_id="run-2")
    assert rows(box[0].conn, "SELECT start_date, at_time FROM reminder WHERE state = 'active'") == comes
    at(box, 2027, 1, 15, 11, 0)
    assert len(sent(box)) == 1  # nor does it come again by its hour


def test_a_thing_whose_only_reminder_was_now_still_moves(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member now", 10)
    remind(box, NOW)
    sent(box)
    again(box)
    remind(box, NOW, run_id="run-2")
    sent(box)
    call(box, "plan", {"id": "i1", "date": "2027-01-16", "time": "17:00"}, run_id="run-2")
    assert rows(box[0].conn, "SELECT start_date, at_time FROM reminder WHERE state = 'active'") == [
        ("2027-01-16", "17:00")
    ]
