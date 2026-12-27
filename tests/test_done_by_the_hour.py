"""#964: of a thing with several hours a day "done" closes those that have come; the evening pill still comes."""

from datetime import date, time

import pytest

from helpers import MEMBER
from klepa_core import hours as hours_of
from klepa_core import matters
from klepa_core.host.matter_tools import MEANT
from klepa_core.host.tools import ToolRefused
from klepa_core.recurrence import Rule, often
from test_done_twice import DAILY, MONTHLY, done, marks, said
from test_memory_tools import mem  # noqa: F401  (a fixture box needs)
from test_plan_tools import ZONE, at, box, fired_at, rows  # noqa: F401  (a fixture)

FRI, SAT, SUN = "2027-01-15", "2027-01-16", "2027-01-17"
ALWAYS = {"every": "hour", "times": None}


def pills(box, *hours, repeat=DAILY, **more):  # noqa: F811
    """From Friday 15 January on; an hour is "08:00", or ("08:00", "member"), ("08:00", "both")."""
    entries = [{"time": one} if isinstance(one, str) else {"time": one[0], "for": one[1]} for one in hours]
    said(box, (2027, 1, 15, 7, 0), "plan", {"text": "pill", "date": FRI, "repeat": repeat, "todo": True,
         "remind": [one | more for one in entries]})  # fmt: skip


def comes(box, day, hour, minute=0):  # noqa: F811
    """What is sent at that moment of January, by its hour."""
    before = count(box)
    return [moment for moment, _ in fired_at(box, 2027, 1, day, hour, minute, 1)[before:]]


def once(box, at_time):  # noqa: F811
    """One more reminder of the thing, for Friday alone."""
    box[0].reminders.create(creator="owner", recipients=["owner"], text="pill", rule=Rule("once"), private=False,
                            start=date(2027, 1, 15), at=time.fromisoformat(at_time), exact=True, night_ok=False,
                            run_id=None, item=1)  # fmt: skip


def count(box):  # noqa: F811
    return rows(box[0].conn, "SELECT COUNT(*) FROM reminder_firing WHERE state = 'sent'")[0][0]


def again(box, day, hour, minute=0):  # noqa: F811
    """How many come again at that moment."""
    at(box, 2027, 1, day, hour, minute, 1)
    return box[0].reminders.repeat_due()


def hours(box):  # noqa: F811
    return rows(box[0].conn, "SELECT r.at_time, h.occurrence, h.done_by FROM hour_done h JOIN reminder r "
                "ON r.id = h.reminder_id ORDER BY h.occurrence, r.at_time, r.id")  # fmt: skip


def press(box, person, hour, day=FRI):  # noqa: F811
    conn = box[0].conn
    firing = conn.execute(
        "SELECT f.id FROM reminder_firing f JOIN reminder r ON r.id = f.reminder_id "
        "WHERE r.at_time = ? AND f.item_occurrence = ? AND r.recipients LIKE ?", (hour, day, f'%"{person}"%')
    ).fetchone()[0]  # fmt: skip
    button = conn.execute(
        "SELECT * FROM button_action WHERE action = ? AND outbound_key LIKE ?",
        (f"reminder_done:{firing}", f"%:{person}%"),
    ).fetchone()
    return box[0].reminders.marked(button, person)


def test_done_after_the_morning_pill_leaves_the_evening_one(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    assert comes(box, 15, 8) == ["01-15 08:00"]
    answer = done(box, 2027, 1, 15, 8, 5)
    assert (answer["status"], answer["occurrence"]) == ("done", FRI)
    assert (answer["hours"], answer["still"]) == (["08:00"], ["20:00"])
    assert "still to come" in answer["say"]
    assert not {MEANT, "next_open"} & set(answer)
    assert (marks(box), again(box, 15, 9, 10)) == ([], 0)
    assert comes(box, 15, 20) == ["01-15 20:00"]
    answer = done(box, 2027, 1, 15, 20, 5)
    assert (answer["hours"], "still" in answer, marks(box)) == (["20:00"], False, [FRI])
    assert hours(box) == [("08:00", FRI, "klepa:owner"), ("20:00", FRI, "klepa:owner")]
    assert comes(box, 16, 8) == ["01-16 08:00"]


def test_said_twice_in_the_morning_it_leaves_the_evening_one(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    comes(box, 15, 8)
    done(box, 2027, 1, 15, 8, 5)
    answer = done(box, 2027, 1, 15, 8, 30)
    assert (answer["status"], answer["occurrence"]) == ("already done", FRI)
    assert (answer["marked_at"], answer["by"], answer["next"]) == (f"{FRI} 08:05", "this person", f"{FRI} 20:00")
    assert "hours" in answer["say"]
    assert comes(box, 15, 20) == ["01-15 20:00"]


def test_all_that_have_come_and_no_later_one(box):  # noqa: F811
    pills(box, "08:00", "14:00", "20:00")
    comes(box, 15, 8)
    comes(box, 15, 14)
    answer = done(box, 2027, 1, 15, 14, 5)
    assert (answer["hours"], answer["still"]) == (["08:00", "14:00"], ["20:00"])
    assert comes(box, 15, 20) == ["01-15 20:00"]


def test_before_the_first_hour_it_is_the_first(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    assert done(box, 2027, 1, 15, 7, 40)["hours"] == ["08:00"]
    assert (comes(box, 15, 8), comes(box, 15, 20)) == ([], ["01-15 20:00"])


def test_all_for_today(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    comes(box, 15, 8)
    answer = done(box, 2027, 1, 15, 8, 5, hours="all")
    assert (answer["hours"], {"still", "next_open"} & set(answer), marks(box)) == (["08:00", "20:00"], set(), [FRI])
    assert (comes(box, 15, 20), comes(box, 16, 8)) == ([], ["01-16 08:00"])


def test_after_the_morning_one_all_closes_the_rest(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    comes(box, 15, 8)
    done(box, 2027, 1, 15, 8, 5)
    assert done(box, 2027, 1, 15, 8, 6, hours="all")["hours"] == ["20:00"]
    assert (marks(box), comes(box, 15, 20)) == ([FRI], [])
    assert done(box, 2027, 1, 15, 8, 7, hours="all")["status"] == "already done"
    assert marks(box) == [FRI]


def test_one_ahead_by_its_hour(box):  # noqa: F811
    pills(box, "08:00", "14:00", "20:00")
    comes(box, 15, 8)
    answer = done(box, 2027, 1, 15, 8, 5, hours="20:00")
    assert (answer["hours"], answer["still"]) == (["20:00"], ["08:00", "14:00"])
    assert again(box, 15, 9, 10) == 1  # the morning one nobody marked
    assert (comes(box, 15, 14), comes(box, 15, 20)) == (["01-15 14:00"], [])
    assert done(box, 2027, 1, 15, 20, 5)["hours"] == ["08:00", "14:00"]
    assert marks(box) == [FRI]


def test_an_hour_it_has_not_is_refused_with_those_it_has(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    with pytest.raises(ToolRefused, match="08:00, 20:00"):
        done(box, 2027, 1, 15, 8, 5, hours="09:00")
    with pytest.raises(ToolRefused, match="HH:MM"):
        done(box, 2027, 1, 15, 8, 5, hours="evening")
    assert hours(box) == []


def test_last_evenings_by_its_hour_is_not_this_evenings(box):  # noqa: F811
    """Both came at 08:00: "the evening one I took" is about the one that came."""
    pills(box, "08:00", "20:00", comes_again=ALWAYS)
    comes(box, 15, 8)
    comes(box, 15, 20)
    comes(box, 16, 8)
    answer = done(box, 2027, 1, 16, 8, 5, hours="20:00")
    assert (answer["occurrence"], answer["hours"]) == (FRI, ["20:00"])
    assert comes(box, 16, 20) == ["01-16 20:00"]


def test_the_date_of_today_is_no_more_than_none(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    comes(box, 15, 8)
    assert done(box, 2027, 1, 15, 8, 5, date=FRI)["still"] == ["20:00"]
    again_ = done(box, 2027, 1, 15, 8, 6, date=FRI)
    assert (again_["status"], again_["by"]) == ("already done", "this person")
    comes(box, 15, 20)
    answer = done(box, 2027, 1, 16, 0, 30, date=SAT)
    assert (answer["occurrence"], answer["hours"]) == (FRI, ["20:00"])
    said_again = done(box, 2027, 1, 16, 0, 40, date=SAT)
    assert (said_again["status"], said_again["by"]) == ("already done", "this person")
    assert done(box, 2027, 1, 16, 0, 50, date=SAT, hours="all")["status"] == "already done"
    assert comes(box, 16, 8) == ["01-16 08:00"]


def test_all_of_today_by_its_date_in_the_morning(box):  # noqa: F811
    """Last evening's was not marked and still comes; the day is said and meant."""
    pills(box, "08:00", "20:00", comes_again=ALWAYS)
    comes(box, 15, 20)
    answer = done(box, 2027, 1, 16, 7, 30, date=SAT, hours="all")
    assert (answer["occurrence"], answer["hours"], "earlier" in answer) == (SAT, ["08:00", "20:00"], False)
    assert marks(box) == [SAT]


def test_another_day_by_its_date_is_the_whole_day(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    comes(box, 15, 8)
    comes(box, 15, 20)
    assert done(box, 2027, 1, 16, 8, 5, date=FRI)["hours"] == ["08:00", "20:00"]
    assert done(box, 2027, 1, 16, 8, 6, date=SUN)["hours"] == ["08:00", "20:00"]
    assert marks(box) == [FRI, SUN]


def test_last_evenings_held_by_the_night_goes_with_this_mornings(box):  # noqa: F811
    pills(box, "08:00", "20:00", comes_again=ALWAYS)
    comes(box, 15, 8)
    done(box, 2027, 1, 15, 8, 5)
    comes(box, 15, 20)
    again(box, 15, 21, 0)
    comes(box, 16, 8)
    answer = done(box, 2027, 1, 16, 8, 10)
    assert (answer["occurrence"], answer["hours"], answer["still"]) == (SAT, ["08:00"], ["20:00"])
    assert (answer["earlier"], marks(box)) == ([f"{FRI} 20:00"], [FRI])
    assert not {MEANT, "older_open"} & set(answer)
    assert again(box, 16, 9, 30) == 0
    assert comes(box, 16, 20) == ["01-16 20:00"]


def test_last_evenings_after_midnight_and_then_this_mornings(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    comes(box, 15, 8)
    done(box, 2027, 1, 15, 8, 5)
    comes(box, 15, 20)
    answer = done(box, 2027, 1, 16, 0, 30)
    assert (answer["occurrence"], "next_open" in answer) == (FRI, False)  # in the night nothing else can be meant
    assert done(box, 2027, 1, 16, 0, 40)["status"] == "already done"
    answer = done(box, 2027, 1, 16, 7, 40)
    assert (answer["occurrence"], answer["hours"]) == (SAT, ["08:00"])


def test_ones_own_words_leave_the_others_hour(box):  # noqa: F811
    """It came to the other a moment ago."""
    pills(box, "08:00", ("20:00", "member"))
    comes(box, 15, 8)
    comes(box, 15, 20)
    answer = done(box, 2027, 1, 15, 20, 30)
    assert (answer["hours"], answer["others"]) == (["08:00"], [{"for": "Member", "time": "20:00"}])
    assert MEANT not in answer
    assert (again(box, 15, 21, 0), marks(box)) == (1, [])
    assert done(box, 2027, 1, 15, 21, 5, who=MEMBER)["hours"] == ["20:00"]
    assert marks(box) == [FRI]


def test_taken_early_beside_the_others_that_came(box):  # noqa: F811
    pills(box, ("08:00", "member"), "09:00")
    comes(box, 15, 8)
    done(box, 2027, 1, 15, 8, 5, who=MEMBER)
    assert done(box, 2027, 1, 15, 8, 30)["hours"] == ["09:00"]
    assert (marks(box), comes(box, 15, 9)) == ([FRI], [])


def test_the_others_hour_by_its_time(box):  # noqa: F811
    """The cat's evening pill, given for the other."""
    pills(box, "08:00", ("20:00", "member"))
    comes(box, 15, 20)
    answer = done(box, 2027, 1, 15, 20, 30, hours="20:00")
    assert (answer["hours"], answer["whose"], MEANT in answer) == (["20:00"], ["Member"], False)
    assert "whose" in answer["say"]
    assert again(box, 15, 21, 0) == 1  # the one's own morning one
    assert done(box, 2027, 1, 15, 21, 5, hours="all")["hours"] == ["08:00"]


def test_all_is_ones_own(box):  # noqa: F811
    pills(box, "08:00", ("20:00", "member"))
    comes(box, 15, 8)
    done(box, 2027, 1, 15, 8, 5, hours="all")
    assert (marks(box), comes(box, 15, 20)) == ([], ["01-15 20:00"])


def test_one_hour_for_both_is_done_for_both(box):  # noqa: F811
    pills(box, ("08:00", "both"), ("20:00", "both"))
    comes(box, 15, 8)
    done(box, 2027, 1, 15, 8, 5)
    answer = done(box, 2027, 1, 15, 8, 30, who=MEMBER)
    assert (answer["status"], answer["by"]) == ("already done", "Owner")


def test_the_button_closes_up_to_its_own_hour(box):  # noqa: F811
    pills(box, "08:00", "14:00", "20:00", comes_again=ALWAYS)
    comes(box, 15, 8)
    comes(box, 15, 14)
    assert press(box, "owner", "14:00")
    assert hours(box) == [("08:00", FRI, "owner"), ("14:00", FRI, "owner")]
    assert (again(box, 15, 15, 10), comes(box, 15, 20)) == (0, ["01-15 20:00"])
    assert press(box, "owner", "20:00")
    assert marks(box) == [FRI]


def test_the_mornings_button_pressed_in_the_evening(box):  # noqa: F811
    """The evening one, with another way of coming again, does not end it."""
    pills(box, "08:00", ("20:00", "both"))
    comes(box, 15, 8)
    press(box, "owner", "08:00")
    comes(box, 15, 20)
    assert not press(box, "owner", "08:00")
    assert again(box, 15, 21, 0) == 1


def test_the_buttons_of_another_leave_ones_own(box):  # noqa: F811
    pills(box, "08:00", ("20:00", "member"))
    comes(box, 15, 8)
    comes(box, 15, 20)
    press(box, "member", "20:00")
    assert hours(box) == [("20:00", FRI, "member")]
    assert press(box, "owner", "08:00")
    assert marks(box) == [FRI]


def test_a_mark_stays_whose_it_was(box):  # noqa: F811
    """The evening's done does not say that it did the morning's too."""
    pills(box, ("08:00", "both"), ("20:00", "both"))
    comes(box, 15, 8)
    told = []
    box[0].reminders._mark_message = lambda firing, n, person, pressed: told.append((firing, person, pressed))
    done(box, 2027, 1, 15, 8, 5, who=MEMBER)
    comes(box, 15, 20)
    told.clear()
    done(box, 2027, 1, 15, 20, 5)
    assert {firing for firing, _, _ in told} == {2}


def test_undo_opens_the_last_and_leaves_the_earlier(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    comes(box, 15, 8)
    done(box, 2027, 1, 15, 8, 5)
    comes(box, 15, 20)
    done(box, 2027, 1, 15, 20, 5)
    answer = done(box, 2027, 1, 15, 20, 6, undo=True)
    assert (answer["status"], answer["occurrence"], answer["hours"]) == ("open", FRI, ["20:00"])
    assert (marks(box), hours(box)) == ([], [("08:00", FRI, "klepa:owner")])
    assert again(box, 15, 21, 10) == 1
    assert done(box, 2027, 1, 15, 21, 15)["hours"] == ["20:00"]


def test_undo_of_a_part(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    comes(box, 15, 8)
    done(box, 2027, 1, 15, 8, 5)
    assert done(box, 2027, 1, 15, 8, 6, undo=True)["hours"] == ["08:00"]
    assert (hours(box), again(box, 15, 9, 10)) == ([], 1)
    with pytest.raises(ToolRefused, match="nothing of it was marked"):
        done(box, 2027, 1, 15, 9, 12, undo=True)


def test_undo_of_two_days_closed_by_one_word(box):  # noqa: F811
    pills(box, "08:00", "20:00", comes_again=ALWAYS)
    comes(box, 15, 8)
    done(box, 2027, 1, 15, 8, 5)
    comes(box, 15, 20)
    comes(box, 16, 8)
    done(box, 2027, 1, 16, 8, 10)
    answer = done(box, 2027, 1, 16, 8, 11, undo=True)
    assert (answer["occurrence"], answer["hours"], answer["earlier"]) == (SAT, ["08:00"], [f"{FRI} 20:00"])
    assert (marks(box), hours(box)) == ([], [("08:00", FRI, "klepa:owner")])
    assert again(box, 16, 9, 12) == 2


def test_undo_of_all(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    comes(box, 15, 8)
    done(box, 2027, 1, 15, 8, 5, hours="all")
    done(box, 2027, 1, 15, 8, 6, undo=True)
    assert (marks(box), hours(box), comes(box, 15, 20)) == ([], [], ["01-15 20:00"])


def test_undo_opens_no_press(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    comes(box, 15, 8)
    press(box, "owner", "08:00")
    with pytest.raises(ToolRefused, match="a person marked it"):
        done(box, 2027, 1, 15, 8, 6, undo=True)


def test_undo_under_a_day_closed_by_a_press_is_refused(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    comes(box, 15, 8)
    done(box, 2027, 1, 15, 8, 5)
    comes(box, 15, 20)
    press(box, "owner", "20:00")
    for more in ({}, {"date": FRI}):
        with pytest.raises(ToolRefused, match="a person marked it"):
            done(box, 2027, 1, 15, 20, 6, undo=True, **more)
    assert (marks(box), len(hours(box))) == ([FRI], 2)


def test_a_moved_hour_is_a_new_thing_to_do(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    comes(box, 15, 8)
    done(box, 2027, 1, 15, 8, 5, hours="all")
    box[0].reminders.move("owner", 1, date(2027, 1, 15), time(10))
    assert (comes(box, 15, 10), comes(box, 15, 20)) == (["01-15 10:00"], [])


def test_an_hour_changed_after_a_part_comes(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    comes(box, 15, 8)
    done(box, 2027, 1, 15, 8, 5)
    said(box, (2027, 1, 15, 8, 10), "plan", {"id": "i1", "remind": [{"time": "08:00"}, {"time": "19:00"}]})
    assert (comes(box, 15, 19), comes(box, 15, 20)) == (["01-15 19:00"], [])


def test_an_hour_added_after_its_time_asks_nothing_today(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    comes(box, 15, 8)
    said(box, (2027, 1, 15, 9, 0), "plan",
         {"id": "i1", "remind": [{"time": "08:00"}, {"time": "08:30"}, {"time": "20:00"}]})  # fmt: skip
    assert done(box, 2027, 1, 15, 9, 5)["hours"] == ["08:00"]
    comes(box, 15, 20)
    done(box, 2027, 1, 15, 20, 5)
    assert marks(box) == [FRI]


def test_an_hour_taken_off_is_not_waited_for(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    comes(box, 15, 8)
    said(box, (2027, 1, 15, 9, 0), "plan", {"id": "i1", "remind": [{"time": "08:00"}]})
    done(box, 2027, 1, 15, 9, 5)
    assert (marks(box), hours(box)) == ([FRI], [])


def test_one_dropped_and_brought_back_keeps_its_mark(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    comes(box, 15, 8)
    done(box, 2027, 1, 15, 8, 5)
    said(box, (2027, 1, 15, 8, 6), "drop", {"id": "i1"})
    said(box, (2027, 1, 15, 8, 7), "drop", {"id": "i1", "undo": True})
    assert again(box, 15, 9, 10) == 0
    assert comes(box, 15, 20) == ["01-15 20:00"]


def test_the_last_day_of_a_course(box):  # noqa: F811
    said(box, (2027, 1, 15, 7, 0), "plan", {"text": "pill", "date": FRI, "until": FRI, "repeat": DAILY, "todo": True,
         "remind": [{"time": "08:00"}, {"time": "20:00"}]})  # fmt: skip
    comes(box, 15, 8)
    assert done(box, 2027, 1, 15, 8, 5)["still"] == ["20:00"]
    assert comes(box, 15, 20) == ["01-15 20:00"]
    assert done(box, 2027, 1, 15, 20, 5)["hours"] == ["20:00"]
    assert marks(box) == [FRI]


def test_how_it_comes_again_is_set_for_the_open_hour_alone(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    comes(box, 15, 8)
    done(box, 2027, 1, 15, 8, 5)
    morning = box[0].reminders.on_item(1)[0]["id"]
    assert box[0].reminders.set_again("owner", morning, "hour", None) == "next time"


def test_what_comes_next_is_the_hour_that_is_open(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    done(box, 2027, 1, 15, 7, 40)
    morning, evening = box[0].reminders.on_item(1)
    assert f"{box[0].reminders.to_come(morning):%m-%d %H:%M}" == "01-16 08:00"
    assert f"{box[0].reminders.to_come(evening):%m-%d %H:%M}" == "01-15 20:00"


def test_one_extra_time_is_no_second_hour(box):  # noqa: F811
    """A reminder that comes once beside the daily one is of the same thing; beside two it waits its turn."""
    pills(box, "20:00")
    once(box, "10:00")
    comes(box, 15, 10)
    assert "hours" not in done(box, 2027, 1, 15, 10, 5)
    assert (marks(box), comes(box, 15, 20)) == ([FRI], [])


def test_an_extra_time_beside_two(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    once(box, "18:30")
    comes(box, 15, 8)
    assert done(box, 2027, 1, 15, 8, 5)["still"] == ["18:30", "20:00"]
    comes(box, 15, 18, 30)
    assert done(box, 2027, 1, 15, 18, 35)["hours"] == ["18:30"]
    assert comes(box, 15, 20) == ["01-15 20:00"]


@pytest.mark.parametrize("repeat", [{"kind": "weekly", "weekdays": ["fri"]}, MONTHLY | {"day": 15}, None])
def test_what_comes_seldom_is_done_for_the_day(box, repeat):  # noqa: F811
    params = {} if repeat is None else {"repeat": repeat}
    said(box, (2027, 1, 15, 7, 0), "plan", {"text": "pill", "date": FRI, "todo": True,
         "remind": [{"time": "08:00"}, {"time": "20:00"}]} | params)  # fmt: skip
    comes(box, 15, 8)
    answer = done(box, 2027, 1, 15, 8, 5)
    assert ("hours" in answer, "still" in answer) == (False, False)
    assert (marks(box), hours(box), comes(box, 15, 20)) == ([FRI], [], [])


def test_hours_are_for_what_has_several(box):  # noqa: F811
    pills(box, "08:00")
    comes(box, 15, 8)
    with pytest.raises(ToolRefused, match="one time a day"):
        done(box, 2027, 1, 15, 8, 5, hours="08:00")
    assert done(box, 2027, 1, 15, 8, 5, hours="all")["status"] == "done"
    assert (marks(box), hours(box)) == ([FRI], [])


@pytest.mark.parametrize(
    ("rule", "more_than_weekly"),
    [
        (Rule("daily"), True), (Rule("days", 2), True), (Rule("days", 6), True), (Rule("days", 7), False),
        (Rule("weekly", 1, (0, 3)), True), (Rule("weekly", 1, (0,)), False), (Rule("weekly", 2, (0, 1, 2)), False),
        (Rule("weeks", 1), False), (Rule("monthly", 1, (), 5), False), (Rule("yearly", 1, (), 5, 5), False),
        (Rule("once"), False),
    ],
)  # fmt: skip
def test_which_rules_are_by_the_hour(rule, more_than_weekly):
    assert often(rule) is more_than_weekly


def test_a_bill_is_done_for_the_day(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    box[0].conn.execute("UPDATE item SET nudge = 1")
    comes(box, 15, 8)
    assert press(box, "owner", "08:00")
    assert (marks(box), hours(box)) == ([FRI], [])


def test_an_hour_taken_off_after_it_came_is_what_was_done(box):  # noqa: F811
    """Else the next one ahead was closed."""
    pills(box, "08:00", "14:00", "20:00")
    comes(box, 15, 8)
    said(box, (2027, 1, 15, 8, 10), "plan", {"id": "i1", "remind": [{"time": "14:00"}, {"time": "20:00"}]})
    answer = done(box, 2027, 1, 15, 8, 15)
    assert (answer["hours"], answer["still"]) == (["08:00"], ["14:00", "20:00"])


def test_an_hour_taken_off_unmarked_is_not_waited_for(box):  # noqa: F811
    pills(box, "08:00", "14:00", "20:00")
    comes(box, 15, 8)
    said(box, (2027, 1, 15, 8, 10), "plan", {"id": "i1", "remind": [{"time": "14:00"}, {"time": "20:00"}]})
    assert done(box, 2027, 1, 15, 8, 15, hours="14:00")["still"] == ["20:00"]
    done(box, 2027, 1, 15, 8, 16, hours="20:00")
    assert marks(box) == [FRI]


def twice_a_week(box):  # noqa: F811
    """Saturdays and Tuesdays, asked for the evening before too."""
    said(box, (2027, 1, 15, 7, 0), "plan", {"text": "pill", "date": SAT, "todo": True,
         "repeat": {"kind": "weekly", "weekdays": ["sat", "tue"]},
         "remind": [{"time": "08:00"}, {"time": "20:00"}, {"time": "19:00", "days_before": 1}]})  # fmt: skip
    assert comes(box, 15, 19) == ["01-15 19:00"]


def test_done_after_the_reminder_of_the_evening_before_is_the_whole_day(box):  # noqa: F811
    twice_a_week(box)
    answer = done(box, 2027, 1, 15, 19, 5)
    assert (answer["occurrence"], answer["hours"], marks(box)) == (SAT, ["08:00", "20:00"], [SAT])
    assert (comes(box, 16, 8), comes(box, 16, 20)) == ([], [])


def test_the_button_of_the_evening_before_too(box):  # noqa: F811
    twice_a_week(box)
    assert press(box, "owner", "19:00", SAT)
    assert (marks(box), hours(box)) == ([SAT], [])


def test_one_closed_early_was_the_last_mark(box):  # noqa: F811
    pills(box, "08:00", "14:00", "20:00")
    comes(box, 15, 8)
    done(box, 2027, 1, 15, 8, 5)
    done(box, 2027, 1, 15, 12, 0, hours="14:00")
    comes(box, 15, 14)
    answer = done(box, 2027, 1, 15, 14, 30)
    assert (answer["marked_at"], answer["next"]) == (f"{FRI} 12:00", f"{FRI} 20:00")


def test_one_closed_early_and_nothing_come(box):  # noqa: F811
    pills(box, "08:00", "14:00")
    done(box, 2027, 1, 15, 7, 40, hours="14:00")
    assert done(box, 2027, 1, 15, 7, 45)["status"] == "already done"
    assert comes(box, 15, 8) == ["01-15 08:00"]


def test_those_the_night_holds_have_come(box):  # noqa: F811
    pills(box, "14:00", "20:00")
    box[0].conn.execute("UPDATE reminder SET exact = 0, at_time = CASE id WHEN 1 THEN '07:10' ELSE '07:20' END, "
                        "next_due = next_due - 7 * 3600, fired_until = fired_until - 3600")  # fmt: skip
    assert done(box, 2027, 1, 15, 7, 30)["hours"] == ["07:10", "07:20"]


def test_one_moved_ahead_since_it_came_has_not_come(box):  # noqa: F811
    pills(box, "08:00", "09:00", "20:00")
    comes(box, 15, 8)
    at(box, 2027, 1, 15, 8, 30)
    box[0].reminders.move("owner", 1, date(2027, 1, 15), time(10))
    comes(box, 15, 9)
    assert done(box, 2027, 1, 15, 9, 5)["hours"] == ["09:00"]
    assert comes(box, 15, 10) == ["01-15 10:00"]


def test_a_first_one_that_comes_soon_is_an_hour_of_its_day_alone(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    at(box, 2027, 1, 15, 10, 0)
    reminders, conn = box[0].reminders, box[0].conn
    soon = reminders.clock() + 3600
    conn.execute("UPDATE reminder SET first_at = ?, fired_until = ? WHERE id = 1", (soon, reminders.clock()))
    item = conn.execute("SELECT * FROM item").fetchone()
    today, next_day = (
        [(hour.at, hour.come) for hour in hours_of.of_day(conn, ZONE, item, date(2027, 1, day), reminders.clock())]
        for day in (15, 16)
    )
    assert today == [("11:00", False), ("20:00", False)]
    assert next_day == [("08:00", False), ("20:00", False)]


def test_who_sets_it_for_another_may_say_it_is_done(box):  # noqa: F811
    pills(box, ("08:00", "member"), ("20:00", "member"))
    comes(box, 15, 8)
    answer = done(box, 2027, 1, 15, 8, 5)
    assert (answer["hours"], answer["still"]) == (["08:00"], ["20:00"])


def test_a_day_the_other_left_open_is_done_for_the_one(box):  # noqa: F811
    """Last evening's of one's own is marked, whatever the other left."""
    pills(box, "08:00", ("14:00", "member"), "20:00")
    for hour in (8, 14, 20):
        comes(box, 15, hour)
    assert done(box, 2027, 1, 15, 20, 5)["hours"] == ["08:00", "20:00"]
    answer = done(box, 2027, 1, 15, 20, 6, date=FRI)
    assert (answer["status"], answer["by"]) == ("already done", "this person")
    assert done(box, 2027, 1, 16, 7, 40)["hours"] == ["08:00"]


def test_a_named_past_day_done_for_the_one(box):  # noqa: F811
    pills(box, "08:00", ("14:00", "member"), "20:00")
    comes(box, 15, 8)
    done(box, 2027, 1, 15, 8, 5, hours="all")
    answer = done(box, 2027, 1, 16, 7, 40, date=FRI)
    assert (answer["status"], answer["marked_at"]) == ("already done", f"{FRI} 08:05")
    assert "Nothing was changed" in answer["say"]


def test_ones_own_last_evening_while_only_the_others_came_today(box):  # noqa: F811
    pills(box, ("08:00", "member"), "20:00")
    comes(box, 15, 8)
    comes(box, 15, 20)
    for moment in ((15, 21), (15, 22), (16, 8)):  # its last time
        again(box, *moment, 10)
    comes(box, 16, 8)
    answer = done(box, 2027, 1, 16, 9, 0)
    assert (answer["occurrence"], answer["hours"]) == (FRI, ["20:00"])
    assert comes(box, 16, 20) == ["01-16 20:00"]


def test_said_again_the_others_hour_is_not_what_comes_next(box):  # noqa: F811
    pills(box, ("09:00", "member"), "20:00")
    comes(box, 15, 9)
    comes(box, 15, 20)
    done(box, 2027, 1, 15, 20, 5)
    answer = done(box, 2027, 1, 16, 8, 0)
    assert (answer["status"], answer["next"]) == ("already done", f"{SAT} 20:00")
    assert comes(box, 16, 20)[-1] == "01-16 20:00"


def test_who_is_reminded_no_more_counts_as_nobody(box):  # noqa: F811
    pills(box, "08:00", ("20:00", "both"))
    said(box, (2027, 1, 15, 7, 5), "plan", {"id": "i1", "remind": [{"time": "14:00", "for": "member"},
         {"time": "20:00", "for": "member"}]})  # fmt: skip
    comes(box, 15, 14)
    comes(box, 15, 20)
    assert done(box, 2027, 1, 16, 0, 30)["occurrence"] == FRI


def test_the_others_that_still_comes_from_last_evening_stays(box):  # noqa: F811
    pills(box, "08:00", ("20:00", "member"), comes_again=ALWAYS)
    comes(box, 15, 8)
    comes(box, 15, 20)
    comes(box, 16, 8)
    assert "earlier" not in done(box, 2027, 1, 16, 8, 5)
    assert again(box, 16, 9, 0) == 1


def test_a_day_ahead_by_its_date_leaves_the_one_that_still_comes(box):  # noqa: F811
    pills(box, "08:00", "20:00", comes_again=ALWAYS)
    comes(box, 15, 20)
    done(box, 2027, 1, 16, 7, 40, date=SUN)
    assert marks(box) == [SUN]
    assert again(box, 16, 8, 0) == 1


def test_the_mornings_by_its_hour_leaves_last_evenings(box):  # noqa: F811
    pills(box, "08:00", "20:00", comes_again=ALWAYS)
    comes(box, 15, 20)
    comes(box, 16, 8)
    answer = done(box, 2027, 1, 16, 8, 5, hours="08:00")
    assert (answer["occurrence"], "earlier" in answer) == (SAT, False)
    assert again(box, 16, 9, 0) == 1


def test_this_evenings_by_its_date_and_hour(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    comes(box, 15, 20)
    comes(box, 16, 8)
    answer = done(box, 2027, 1, 16, 8, 5, date=SAT, hours="20:00")
    assert (answer["occurrence"], answer["still"]) == (SAT, ["08:00"])


def test_an_older_evening_is_not_meant_by_the_hour(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    comes(box, 15, 20)
    comes(box, 16, 20)
    done(box, 2027, 1, 16, 20, 5)
    comes(box, 17, 8)
    assert done(box, 2027, 1, 17, 8, 5, hours="20:00")["occurrence"] == SUN


def test_only_one_of_the_day_before_still_comes(box):  # noqa: F811
    """The evening one was marked by its hour, the morning one not: that one is closed, and nothing of today."""
    pills(box, "08:00", ("20:00", "both"), comes_again=ALWAYS)
    comes(box, 15, 8)
    comes(box, 15, 20)
    box[0].conn.execute("UPDATE reminder_firing SET next_repeat_at = 1 WHERE reminder_id = 1")
    done(box, 2027, 1, 15, 20, 5, hours="20:00")
    answer = done(box, 2027, 1, 16, 7, 40)
    assert (answer["occurrence"], answer["hours"], marks(box)) == (FRI, ["08:00"], [FRI])
    assert (answer["next_open"], answer["next_hours"]) == (SAT, ["08:00", "20:00"])
    assert comes(box, 16, 8) == ["01-16 08:00"]


def test_one_and_the_other_at_the_same_hour_apart(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    said(box, (2027, 1, 15, 7, 1), "plan", {"id": "i1", "remind": [{"time": "08:00"}, {"time": "20:00"},
         {"time": "08:00", "for": "member"}]})  # fmt: skip
    comes(box, 15, 8)
    answer = done(box, 2027, 1, 15, 8, 5, hours="08:00")
    assert (answer["hours"], answer["others"]) == (["08:00"], [{"for": "Member", "time": "08:00"}])


def test_undo_by_its_date_leaves_the_other_days(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    comes(box, 15, 20)
    done(box, 2027, 1, 15, 20, 5)
    comes(box, 16, 8)
    done(box, 2027, 1, 16, 8, 5)
    assert done(box, 2027, 1, 16, 8, 6, undo=True, date=FRI)["occurrence"] == FRI
    assert hours(box) == [("08:00", SAT, "klepa:owner")]


def test_undo_after_a_later_press_wants_the_date(box):  # noqa: F811
    pills(box, "08:00", "14:00", "20:00")
    comes(box, 15, 8)
    done(box, 2027, 1, 15, 8, 5)
    comes(box, 15, 14)
    press(box, "owner", "14:00")
    with pytest.raises(ToolRefused, match=f"last mark is of {FRI}"):
        done(box, 2027, 1, 15, 14, 5, undo=True)
    assert done(box, 2027, 1, 15, 14, 6, undo=True, date=FRI)["hours"] == ["08:00"]
    assert hours(box) == [("14:00", FRI, "owner")]
    assert again(box, 15, 15, 10) == 1


def test_undo_brings_back_no_hour_marked_before(box):  # noqa: F811
    pills(box, "08:00", "20:00", comes_again=ALWAYS)
    comes(box, 15, 8)
    done(box, 2027, 1, 15, 8, 5)
    comes(box, 15, 20)
    done(box, 2027, 1, 15, 20, 5)
    done(box, 2027, 1, 15, 20, 6, undo=True)
    assert again(box, 15, 21, 10) == 1


def test_a_press_on_a_thing_of_one_hour_writes_no_part(box):  # noqa: F811
    pills(box, "08:00")
    comes(box, 15, 8)
    press(box, "owner", "08:00")
    assert (marks(box), hours(box)) == ([FRI], [])


def test_the_mornings_button_leaves_the_evening_one_that_came(box):  # noqa: F811
    pills(box, "08:00", "20:00", comes_again=ALWAYS)
    said(box, (2027, 1, 15, 7, 1), "plan", {"id": "i1", "remind": [{"time": "08:00", "comes_again": ALWAYS},
         {"time": "20:00", "for": "member"}, {"time": "19:00", "for": "both"}]})  # fmt: skip
    comes(box, 15, 8)
    comes(box, 15, 19)
    box[0].conn.execute("UPDATE button_action SET used_at = NULL")
    assert press(box, "owner", "08:00")
    assert hours(box) == [("08:00", FRI, "owner")]


def test_whether_its_day_is_done_goes_by_the_hour(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    comes(box, 15, 8)
    done(box, 2027, 1, 15, 8, 5)
    assert [box[0].reminders.day_done(one) for one in box[0].reminders.on_item(1)] == [True, False]


def test_a_course_dropped_and_back_on_its_last_day(box):  # noqa: F811
    said(box, (2027, 1, 15, 7, 0), "plan", {"text": "pill", "date": FRI, "until": FRI, "repeat": DAILY, "todo": True,
         "remind": [{"time": "08:00"}, {"time": "20:00"}]})  # fmt: skip
    comes(box, 15, 8)
    done(box, 2027, 1, 15, 8, 5)
    said(box, (2027, 1, 15, 8, 6), "drop", {"id": "i1"})
    said(box, (2027, 1, 15, 8, 7), "drop", {"id": "i1", "undo": True})
    assert again(box, 15, 9, 10) == 0
    assert box[0].conn.execute("SELECT next_repeat_at FROM reminder_firing").fetchone()[0] is None


def test_a_thing_to_do_again_has_no_hour_done(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    comes(box, 15, 8)
    done(box, 2027, 1, 15, 8, 5)
    matters.not_done(box[0].conn, 1)
    assert hours(box) == []


def test_of_a_thing_done_by_the_day_anybodys_reminder_asks(box):  # noqa: F811
    """As before: this week's came to the other, last week's still comes to the one."""
    said(box, (2027, 1, 15, 7, 0), "plan", {"text": "plants", "date": FRI, "todo": True,
         "repeat": {"kind": "weekly", "weekdays": ["fri"]},
         "remind": [{"time": "08:00", "for": "member"}, {"time": "20:00", "comes_again": ALWAYS}]})  # fmt: skip
    comes(box, 15, 8)
    comes(box, 15, 20)
    comes(box, 22, 8)
    assert done(box, 2027, 1, 22, 8, 5)["occurrence"] == "2027-01-22"


def test_one_time_a_day_changed_after_it_came_is_done_for_the_day(box):  # noqa: F811
    pills(box, "08:00")
    comes(box, 15, 8)
    said(box, (2027, 1, 15, 8, 10), "plan", {"id": "i1", "remind": [{"time": "10:00"}]})
    done(box, 2027, 1, 15, 8, 15)
    assert (marks(box), comes(box, 15, 10)) == ([FRI], [])


def test_an_hour_taken_off_before_it_came_is_none(box):  # noqa: F811
    pills(box, "08:00", "14:00", "20:00")
    said(box, (2027, 1, 15, 7, 5), "plan", {"id": "i1", "remind": [{"time": "14:00"}, {"time": "20:00"}]})
    assert done(box, 2027, 1, 15, 7, 40)["hours"] == ["14:00"]


def test_an_hour_moved_nearer_that_came_is_todays(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    comes(box, 15, 20)
    at(box, 2027, 1, 16, 8, 0)
    box[0].reminders.move("owner", 2, date(2027, 1, 16), time(9))
    comes(box, 16, 9)
    assert done(box, 2027, 1, 16, 9, 5, hours="09:00")["occurrence"] == SAT


def test_all_with_last_evenings_is_read_before_it_is_told(box):  # noqa: F811
    pills(box, "08:00", "20:00", comes_again=ALWAYS)
    comes(box, 15, 20)
    comes(box, 16, 8)
    answer = done(box, 2027, 1, 16, 8, 5, hours="all")
    assert ("still" in answer, answer["earlier"], MEANT in answer) == (False, [f"{FRI} 20:00"], False)


def test_a_day_ahead_closes_no_older_one(box):  # noqa: F811
    """Its reminder of the evening before came: the older day is only named."""
    twice_a_week(box)
    comes(box, 16, 20)
    comes(box, 18, 19)
    answer = done(box, 2027, 1, 18, 19, 5)
    assert (answer["occurrence"], answer["older_open"], marks(box)) == ("2027-01-19", SAT, ["2027-01-19"])
    assert "earlier" not in answer


def test_one_closed_early_leaves_the_others_coming(box):  # noqa: F811
    """At the time of the marked hour nothing is sent, and what the other left open still comes again."""
    pills(box, ("09:00", "member"), "10:00")
    comes(box, 15, 9)
    done(box, 2027, 1, 15, 9, 30)
    assert comes(box, 15, 10) == []
    assert again(box, 15, 10, 5) == 1


def test_the_evening_one_closed_early_leaves_the_mornings_coming(box):  # noqa: F811
    pills(box, "08:00", "20:00", comes_again=ALWAYS)
    comes(box, 15, 8)
    again(box, 15, 19, 0)
    done(box, 2027, 1, 15, 19, 1, hours="20:00")
    comes(box, 15, 20)
    assert again(box, 15, 20, 5) == 1


def test_a_day_done_early_ends_the_day_before(box):  # noqa: F811
    """As before for a whole day: its time came all the same."""
    pills(box, "08:00", "20:00", comes_again=ALWAYS)
    comes(box, 15, 20)
    done(box, 2027, 1, 16, 7, 30, date=SAT, hours="all")
    comes(box, 16, 20)
    assert again(box, 16, 21, 5) == 0


def test_the_morning_one_taken_early_after_last_evenings(box):  # noqa: F811
    """The day before is closed, and the way out names today's times: the one they took, not the one just closed."""
    pills(box, "08:00", "20:00")
    comes(box, 15, 8)
    done(box, 2027, 1, 15, 8, 5)
    comes(box, 15, 20)
    answer = done(box, 2027, 1, 16, 7, 30)
    assert (answer["occurrence"], answer["hours"]) == (FRI, ["20:00"])
    assert (answer["next_open"], answer["next_hours"]) == (SAT, ["08:00", "20:00"])
    assert "of a day before" in answer["say"]
    assert "the time they took" in answer["say"]
    done(box, 2027, 1, 16, 7, 31, undo=True)
    answer = done(box, 2027, 1, 16, 7, 32, date=SAT, hours="08:00")
    assert (answer["occurrence"], answer["still"]) == (SAT, ["20:00"])


def test_this_evenings_taken_early_after_last_evenings(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    comes(box, 15, 20)
    comes(box, 16, 8)
    done(box, 2027, 1, 16, 8, 5, date=SAT, hours="08:00")
    answer = done(box, 2027, 1, 16, 19, 0, hours="20:00")
    assert (answer["occurrence"], answer["next_open"], answer["next_hours"]) == (FRI, SAT, ["20:00"])
    done(box, 2027, 1, 16, 19, 1, undo=True)
    assert done(box, 2027, 1, 16, 19, 2, date=SAT, hours="20:00")["occurrence"] == SAT


def test_a_time_of_ones_own_is_never_the_others(box):  # noqa: F811
    """Said again, or after one's press, it would silently end the other's."""
    pills(box, "08:00", "20:00")
    said(box, (2027, 1, 15, 7, 1), "plan", {"id": "i1", "remind": [{"time": "08:00"}, {"time": "20:00"},
         {"time": "08:00", "for": "member"}]})  # fmt: skip
    comes(box, 15, 8)
    press(box, "owner", "08:00")
    answer = done(box, 2027, 1, 15, 8, 6, hours="08:00")
    assert (answer["status"], answer["others"]) == ("already done", [{"for": "Member", "time": "08:00"}])
    assert "whose" not in answer
    assert again(box, 15, 9, 10) == 1


def test_of_a_past_day_nothing_is_still_to_come(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    comes(box, 15, 8)
    comes(box, 15, 20)
    answer = done(box, 2027, 1, 16, 8, 5, date=FRI, hours="20:00")
    assert (answer["hours"], "still" in answer) == (["20:00"], False)


def test_whose_it_was_when_nothing_else_is_left(box):  # noqa: F811
    pills(box, "08:00", ("20:00", "member"))
    comes(box, 15, 8)
    assert "whose" not in done(box, 2027, 1, 15, 8, 5)
    comes(box, 15, 20)
    answer = done(box, 2027, 1, 15, 20, 5, hours="20:00")
    assert (answer["whose"], MEANT in answer, marks(box)) == (["Member"], False, [FRI])


def test_ones_own_time_is_not_told_as_anothers(box):  # noqa: F811
    pills(box, "08:00", "20:00", ("08:00", "member"))
    comes(box, 15, 8)
    answer = done(box, 2027, 1, 15, 8, 5, hours="08:00")
    assert (answer["hours"], "whose" in answer) == (["08:00"], False)
    assert answer["others"] == [{"for": "Member", "time": "08:00"}]


def test_what_others_have_marked_is_not_named_again(box):  # noqa: F811
    pills(box, "08:00", "20:00", ("08:00", "member"))
    comes(box, 15, 8)
    press(box, "member", "08:00")
    press(box, "owner", "08:00")
    answer = done(box, 2027, 1, 15, 8, 6, hours="08:00")
    assert (answer["status"], "others" in answer) == ("already done", False)


def test_what_others_left_of_a_past_day_is_not_named(box):  # noqa: F811
    pills(box, "08:00", "20:00", ("08:00", "member"))
    comes(box, 15, 8)
    press(box, "owner", "08:00")
    answer = done(box, 2027, 1, 16, 7, 0, date=FRI, hours="08:00")
    assert (answer["status"], "others" in answer) == ("already done", False)


def test_the_way_to_anothers_time_names_that_time(box):  # noqa: F811
    """Not one's own open ones: marked by mistake, one of those would not come."""
    pills(box, "08:00", ("20:00", "member"))
    comes(box, 15, 20)
    answer = done(box, 2027, 1, 16, 8, 30, hours="20:00")
    assert (answer["occurrence"], answer["whose"]) == (FRI, ["Member"])
    assert (answer["next_open"], answer["next_hours"]) == (SAT, ["20:00"])
