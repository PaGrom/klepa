"""#800: "now" about a thing that is there already sends one more, at once, as a small thing of its own, and leaves the
thing and its reminders as they are; a call made twice for one message sends one."""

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


def items(box):  # noqa: F811
    return rows(box[0].conn, "SELECT id, state FROM item ORDER BY id")


def kept(box):  # noqa: F811
    return rows(box[0].conn, "SELECT item_id, at_time FROM reminder WHERE state = 'active' ORDER BY id")


def test_now_in_a_later_message_sends_one_more_and_leaves_the_other(box):  # noqa: F811
    there(box)
    answer = call(box, "plan", SET | {"remind": [{"for": "member"}]}, run_id="run-2")
    assert (answer["status"], answer["id"]) == ("planned", "i1")  # "drop it", "make it 18:00": the thing, not this
    assert "on its way" in answer["reminders"][0]["say_when"]
    assert "stay as they were" in answer["say"]
    assert [chat for chat, _ in sent(box)] == [MEMBER]
    assert kept(box) == [(1, "17:00")]
    assert items(box) == [(1, "open"), (2, "done")]  # told once, it is over: no list shows the thing twice


def test_a_now_leaves_what_comes_every_hour_as_it_was(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member now and every hour until it is done", 10)
    remind(box, NOW | HOURLY)
    assert len(sent(box)) == 1
    again(box)
    remind(box, NOW, run_id="run-2")
    assert len(sent(box)) == 2
    for hour, count in ((10, 3), (11, 4), (15, 5)):  # one an hour, as before, and none of the second's
        at(box, 2027, 1, 15, hour, 2)
        assert len(sent(box, 0)) == count
    call(box, "done", {"id": "i1"}, run_id="run-2")
    at(box, 2027, 1, 15, 17, 0)
    assert len(sent(box)) == 5


def test_now_and_every_hour_changes_the_thing_so_that_one_tick_ends_it(box):  # noqa: F811
    """Beside it there would be two of the same words to do, and one done would leave the other."""
    there(box)
    answer = remind(box, NOW | HOURLY, run_id="run-2")
    assert (answer["status"], answer["id"]) == ("already there", "i1")
    assert "Ask nothing" in answer["say"]
    assert sent(box) == []
    entries = [{"for": "member", "time": "now"} | HOURLY, {"for": "member", "time": "17:00"}]  # as it says
    call(box, "plan", {"id": "i1", "todo": True, "remind": entries}, run_id="run-2")
    assert len(sent(box)) == 1
    at(box, 2027, 1, 15, 10, 31)
    assert len(sent(box)) == 2
    assert items(box) == [(1, "open")]
    call(box, "done", {"id": "i1"}, run_id="run-2")
    at(box, 2027, 1, 15, 17, 5)
    assert len(sent(box)) == 2


def test_the_same_call_without_how_it_comes_again_sends_one(box):  # noqa: F811
    """The other way that answer names, when the person asked for right now alone."""
    there(box)
    remind(box, NOW | HOURLY, run_id="run-2")
    remind(box, NOW, run_id="run-2")
    assert len(sent(box)) == 1
    assert kept(box) == [(1, "17:00")]


@pytest.mark.parametrize(("change", "times"), [({"time": "18:00"}, ["18:00"]), (None, [])])
def test_changed_or_dropped_right_after_it_is_the_thing(box, change, times):  # noqa: F811
    there(box)
    thing = remind(box, NOW, run_id="run-2")["id"]
    assert len(sent(box)) == 1
    again(box, "run-3", 12, (9, 40))
    call(box, "drop" if change is None else "plan", {"id": thing} | (change or {}), run_id="run-3")
    assert [time for _, time in kept(box)] == times


def test_the_second_calls_answer_names_the_thing_too(box):  # noqa: F811
    there(box)
    remind(box, NOW, run_id="run-2")
    assert len(sent(box)) == 1
    second = remind(box, NOW | HOURLY, run_id="run-2")
    assert (second["status"], second["id"]) == ("already there", "i1")
    assert "without time: now" in second["say"]


@pytest.mark.parametrize(
    ("first", "now"),
    [
        ({"text": "take vitamins", "for": "me"}, {"text": "take vitamins"}),  # the owner's own, and one for the member
        ({"text": "syrup 1.5 ml"}, {"text": "syrup 15 ml", "again": True}),
        ({"for": "me", "private": True}, {"again": True}),
    ],
)
def test_the_second_calls_answer_never_names_another_thing(box, first, now):  # noqa: F811
    """What it names is changed next: the owner's own 17:00 was lost to a reminder for the member."""
    turn(box, OWNER, "run-1", "remind at 17:00", 10)
    remind(box, TODAY | {"time": "17:00"} | first)
    again(box)
    assert remind(box, NOW | now, run_id="run-2")["id"] == "i2"
    assert len(sent(box)) == 1
    assert remind(box, NOW | now | HOURLY, run_id="run-2")["id"] == "i2"


@pytest.mark.parametrize("more", [{"private": True}, {"text": "order dinner!"}, {"matter": "m9"}])
def test_what_the_second_call_says_else_does_not_change_the_thing_it_names(box, more):  # noqa: F811
    there(box)
    assert remind(box, NOW, run_id="run-2")["id"] == "i1"
    assert len(sent(box)) == 1
    if "matter" in more:
        box[0].conn.execute("INSERT INTO matter(id, space_id, title, state, created_by, created_at, updated_at) "
                            "VALUES (9, 'shared', 'an evening', 'open', 'owner', 0, 0)")  # fmt: skip
    assert remind(box, NOW | HOURLY | more, run_id="run-2")["id"] == "i1"


def test_of_two_doses_the_second_calls_answer_names_the_one_meant(box):  # noqa: F811
    turn(box, OWNER, "run-1", "both syrups at 17:00", 10)
    for dose in ("syrup 1.5 ml", "syrup 15 ml"):
        remind(box, TODAY | {"text": dose, "time": "17:00", "again": True})
    again(box)
    for call_again in ({}, HOURLY):
        assert remind(box, NOW | {"text": "syrup 15 ml"} | call_again, run_id="run-2")["id"] == "i2"
        sent(box)


def test_it_says_no_time_of_the_thing_that_is_past(box):  # noqa: F811
    turn(box, OWNER, "run-1", "the parcel came at 9:00, ask Member at 16:00 to fetch it", 10)
    call(box, "plan", {"text": "fetch the parcel", "date": "2027-01-15", "time": "09:00",
                       "remind": [{"for": "member", "time": "16:00"}]})  # fmt: skip
    again(box)
    remind(box, NOW | {"text": "fetch the parcel"}, run_id="run-2")
    [(_, text)] = sent(box)
    assert "09:00" not in text


def test_of_a_repeat_the_second_calls_answer_names_the_same_as_the_first(box):  # noqa: F811
    there(box, repeat={"kind": "daily"})
    assert remind(box, NOW | HOURLY, run_id="run-2")["id"] == "i1"
    assert remind(box, NOW | HOURLY, run_id="run-2")["id"] == "i1"
    assert len(sent(box)) == 1


def test_a_persons_own_task_in_no_summary_is_not_over_before_its_day(box):  # noqa: F811
    turn(box, OWNER, "run-1", "a trip on the 20th, tell me today at 9:10, keep it out of the summaries", 10)
    trip = {"text": "the trip", "date": "2027-01-20", "kind": "task", "todo": False, "in_summary": False}
    call(box, "plan", trip | {"remind": [{"for": "me", "days_before": 5, "time": "09:10"}]})
    at(box, 2027, 1, 15, 9, 11)
    assert len(sent(box)) == 1
    assert items(box) == [(1, "open")]


@pytest.mark.parametrize("time", ["09:10", "17:00"])
def test_it_says_no_time_that_is_past_or_was_only_the_reminders(box, time):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member", 10)
    remind(box, TODAY | {"time": time})
    at(box, 2027, 1, 15, 9, 11)
    before = len(sent(box))
    again(box)
    remind(box, NOW, run_id="run-2")
    texts = [text for _, text in sent(box)]
    assert len(texts) == before + 1
    assert time not in texts[-1]


def test_it_says_when_the_thing_is_and_its_last_day(box):  # noqa: F811
    turn(box, OWNER, "run-1", "the camp from today 17:00 to the 18th", 10)
    camp = {"text": "the camp", "date": "2027-01-15", "time": "17:00", "until": "2027-01-18", "todo": False}
    call(box, "plan", camp | {"remind": [{"for": "member", "time": "16:00"}]})
    again(box)
    now = {"text": "the camp", "date": "2027-01-15", "remind": [{"for": "member", "time": "now"}]}
    call(box, "plan", now, run_id="run-2")
    [(_, text)] = sent(box)
    assert "17:00" in text
    assert "18.01" in text


def test_of_another_day_it_is_over_when_it_went_and_says_the_things_time(box):  # noqa: F811
    turn(box, OWNER, "run-1", "a trip on the 20th at 17:00", 10)
    trip = {"text": "the trip", "date": "2027-01-20"}
    assert remind(box, trip | {"time": "17:00", "for": "member"})["status"] == "set"
    again(box)
    now = {"for": "member", "time": "now", "days_before": 5}
    assert call(box, "plan", trip | {"remind": [now]}, run_id="run-2")["status"] == "planned"
    [(_, text)] = sent(box)
    assert "20.01" in text
    assert "17:00" in text
    assert items(box) == [(1, "open"), (2, "done")]


def test_now_for_one_of_those_it_reminds_is_told_once(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind us both at 17:00", 10)
    remind(box, TODAY | {"time": "17:00", "for": "both"})
    again(box)
    assert remind(box, NOW, run_id="run-2")["id"] == "i1"
    assert [chat for chat, _ in sent(box)] == [MEMBER]
    at(box, 2027, 1, 15, 10, 45)
    assert len(sent(box)) == 1
    assert items(box) == [(1, "open"), (2, "done")]


def test_anothers_private_thing_makes_none_in_their_space(box):  # noqa: F811
    """It reminds the member too, who asks for one more of it, for themselves."""
    conn = box[0].conn
    turn(box, OWNER, "run-1", "remind me at 17:00, it is a surprise", 10)
    remind(box, {"text": "wrap the gift", "date": "2027-01-15", "time": "17:00", "private": True, "for": "me"})
    conn.execute("UPDATE reminder SET recipients = '[\"member\"]'")
    conn.execute("UPDATE item SET space_id = 'personal:member'")
    turn(box, MEMBER, "run-2", "again, now", 11)
    at(box, 2027, 1, 15, 9, 30)
    remind(box, {"text": "wrap the gift", "date": "2027-01-15", "time": "now", "for": "me"}, run_id="run-2")
    assert rows(conn, "SELECT created_by, space_id FROM item WHERE id = 2") == [("member", "personal:member")]


def test_one_dropped_in_the_turn_may_be_asked_for_anew(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member now", 10)
    remind(box, NOW)
    box[0].conn.execute("UPDATE reminder SET state = 'cancelled'")
    box[0].conn.execute("UPDATE item SET state = 'cancelled'")
    assert remind(box, NOW)["status"] == "set"


def test_the_small_thing_is_in_no_summary(box):  # noqa: F811
    there(box)
    remind(box, NOW, run_id="run-2")
    assert rows(box[0].conn, "SELECT todo, in_summary FROM item") == [(1, 1), (0, 0)]


def test_again_now_within_the_same_minute_still_goes(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member now", 10)
    remind(box, NOW)
    assert len(sent(box)) == 1
    turn(box, OWNER, "run-2", "again, now", 11)
    remind(box, NOW, run_id="run-2")
    assert len(sent(box)) == 2


@pytest.mark.parametrize("change", [{"time": "18:00"}, {"date": "2027-01-16"}, {"remind": [{"time": "18:00"}]}])
def test_moved_in_the_same_turn_the_now_still_goes_and_the_thing_comes_once(box, change):  # noqa: F811
    there(box)
    remind(box, NOW, run_id="run-2")
    call(box, "plan", {"id": "i1"} | change, run_id="run-2")
    assert len(sent(box)) == 1
    assert len(kept(box)) == 1


@pytest.mark.parametrize("more", [{}, {"again": True}])
def test_called_twice_in_the_turn_it_sends_one_more(box, more):  # noqa: F811
    there(box)
    remind(box, NOW, run_id="run-2")
    assert len(sent(box, 70)) == 1
    second = remind(box, NOW | more, run_id="run-2")
    assert second["status"] == "already there"
    assert "Ask nothing" in second["say"]
    assert "was not applied" in second["say"]
    assert "again: true" not in second["say"]
    assert len(sent(box)) == 1


def test_a_first_now_called_twice_with_again_sends_one(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member now", 10)
    remind(box, NOW | {"again": True})
    assert remind(box, NOW | {"again": True})["status"] == "already there"
    assert len(sent(box)) == 1
    assert rows(box[0].conn, "SELECT COUNT(*) FROM item") == [(1,)]


@pytest.mark.parametrize("second", [{}, {"again": True}, {"text": "order dinner \U0001f35d", "again": True}])
def test_one_told_once_is_not_sent_again_after_it_went(box, second):  # noqa: F811
    """Its item is over once it went, which hid it from the second call; a run after a crash words it anew."""
    turn(box, OWNER, "run-1", "tell Member now", 10)
    remind(box, NOW | {"until_done": False})
    assert len(sent(box)) == 1
    box[0].conn.execute("UPDATE host_run SET run_id = 'before the crash'")
    box[0].conn.execute("UPDATE reminder SET run_id = 'before the crash'")
    row = box[0].conn.execute("SELECT * FROM host_run").fetchone()
    box[0].conn.execute(
        f"INSERT INTO host_run({', '.join(row.keys())}) VALUES ({', '.join('?' * len(row))})",
        [{"run_id": "run-1", "id": None}.get(key, row[key]) for key in row.keys()],  # noqa: SIM118
    )
    assert remind(box, NOW | second)["status"] == "already there"
    assert len(sent(box)) == 1


def test_another_dose_in_the_same_message_is_another_reminder(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member now: syrup 1.5 ml, and syrup 15 ml", 10)
    remind(box, NOW | {"text": "syrup 1.5 ml"})
    assert remind(box, NOW | {"text": "syrup 15 ml", "again": True})["status"] == "set"
    assert len(sent(box)) == 2


def test_called_again_for_one_more_person_it_goes_to_that_one(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind us both now", 10)
    remind(box, NOW)
    remind(box, NOW | {"for": "both"})
    assert sorted(chat for chat, _ in sent(box)) == sorted([MEMBER, OWNER])


def test_someone_named_only_in_the_second_call_still_gets_it(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind us both now", 10)
    remind(box, NOW)
    both = SET | {"remind": [{"for": "member"}, {"for": "me"}]}
    assert len(call(box, "plan", both)["reminders"]) == 1
    assert sorted(chat for chat, _ in sent(box)) == sorted([MEMBER, OWNER])


def test_a_repeating_thing_keeps_its_repeat_and_now_is_a_thing_of_its_own(box):  # noqa: F811
    there(box, repeat={"kind": "daily"})
    assert remind(box, NOW, run_id="run-2")["id"] == "i1"
    assert len(sent(box)) == 1
    assert (1, "17:00") in kept(box)
    assert rows(box[0].conn, "SELECT json_extract(rule, '$.kind') FROM item WHERE id = 1") == [("daily",)]


def test_a_repeating_thing_and_now_every_hour_are_one(box):  # noqa: F811
    """The repeat keeps its own times, and the one for now is a reminder of today's (#832): one tick ends both."""
    there(box, repeat={"kind": "daily"})
    answer = remind(box, NOW | HOURLY, run_id="run-2")
    assert (answer["status"], answer["id"]) == ("set", "i1")
    assert len(sent(box)) == 1
    assert items(box) == [(1, "open")]
    assert (1, "17:00") in kept(box)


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
    now = {"text": mine["text"], "date": mine["date"], "time": "now", "remind": [{"for": "me"}]}
    answer = call(box, "plan", now, run_id="run-2")
    assert answer["id"] == "i1"
    assert answer["seen_by"].startswith("only the person")
    assert rows(box[0].conn, "SELECT DISTINCT space_id FROM item") == [("personal:owner",)]


@pytest.mark.parametrize("repeat", [{}, {"repeat": {"kind": "daily"}}])
def test_a_private_thing_is_not_told_to_someone_else_unasked(box, repeat):  # noqa: F811
    turn(box, OWNER, "run-1", "remind me at 17:00, it is a surprise", 10)
    gift = {"text": "wrap the gift", "date": "2027-01-15"}
    remind(box, gift | {"time": "17:00", "private": True, "for": "me"} | repeat)
    again(box)
    both = gift | {"time": "now", "remind": [{"for": "me"}, {"for": "member"}]}
    assert call(box, "plan", both, run_id="run-2")["status"] == "already there"
    assert sent(box) == []


def test_in_a_matter_it_stays_in_it(box):  # noqa: F811
    turn(box, OWNER, "run-1", "a party, dinner at 17:00", 10)
    call(box, "matter", {"title": "A party"})
    remind(box, TODAY | {"time": "17:00", "matter": "m1"})
    again(box)
    remind(box, NOW, run_id="run-2")
    assert rows(box[0].conn, "SELECT matter_id FROM item") == [(1,), (1,)]


def test_a_shared_thing_asked_for_in_private_is_not_added_to(box):  # noqa: F811
    there(box)
    answer = remind(box, NOW | {"private": True}, run_id="run-2")
    assert answer["status"] == "already there"
    assert sent(box) == []


@pytest.mark.parametrize(
    "more",
    [
        {"matter": "m1"},
        {"until": "2027-01-20"},
        {"remind": [{"for": "member"}, {"for": "member", "time": "19:00"}], "until": "2027-01-20"},
    ],
)
def test_a_call_that_says_more_of_the_thing_is_asked_about(box, more):  # noqa: F811
    there(box)
    call(box, "matter", {"title": "A party"}, run_id="run-2")
    params = {"remind": [{"for": "member"}]} | SET | more
    assert call(box, "plan", params, run_id="run-2")["status"] == "already there"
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


def test_one_who_had_theirs_is_named_with_how_it_comes_again(box):  # noqa: F811
    """What was said of how it comes again is not dropped with no word."""
    there(box, **{"for": "both"})
    remind(box, NOW, run_id="run-2")
    entries = [{"for": "member", "time": "now"} | HOURLY, {"for": "me", "time": "now"}]
    answer = call(box, "plan", SET | {"remind": entries}, run_id="run-2")
    assert answer["status"] == "already there"
    assert "comes again" in answer["say"]
    assert len(sent(box)) == 1
