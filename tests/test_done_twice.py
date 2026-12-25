"""#958: "done" said a second time of a thing that repeats marks no other day: that day's reminder would not come."""

import itertools
from datetime import date

import pytest

from helpers import MEMBER, OWNER
from klepa_core import matters
from klepa_core.host.matter_tools import MEANT
from klepa_core.host.tools import ToolRefused
from klepa_core.recurrence import Rule
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture)
from test_plan_tools import at, box, fired_at, rows  # noqa: F401  (a fixture)
from test_tools import NOW, store

DAY = 24 * 3600
DAILY, FRIDAYS, MONTHLY = {"kind": "daily"}, {"kind": "weekly", "weekdays": [4]}, {"kind": "monthly", "day": 10}
NUMBERS = itertools.count(100)


def said(box, moment, tool, params, who=OWNER):  # noqa: F811
    """A message of its own, at that local moment."""
    number = next(NUMBERS)
    at(box, *moment)
    turn(box, who, f"run-{number}", "done", number)
    return call(box, tool, params, run_id=f"run-{number}")


def done(box, *moment, who=OWNER, **more):  # noqa: F811
    return said(box, moment, "done", {"id": "i1"} | more, who)


def pill(box, *hours, repeat=DAILY, day="2027-01-15", lead=0):  # noqa: F811
    """A thing from today on (a Friday), reminded at these hours."""
    said(box, (2027, 1, 15, 7, 0), "plan", {"text": "pill", "date": day, "repeat": repeat, "todo": True,
         "remind": [{"time": hour, "days_before": lead} for hour in hours]})  # fmt: skip


def older(box, repeat, day):  # noqa: F811
    """A thing kept for two months, with no reminder."""
    matters.new_item(box[0].conn, space_id="shared", created_by="owner", text="plants", on_date=date.fromisoformat(day),
                     rule=Rule.parse(repeat), todo=True, now=NOW - 60 * DAY)  # fmt: skip


def marks(box):  # noqa: F811
    return [row[0] for row in rows(box[0].conn, "SELECT occurrence FROM item_done ORDER BY occurrence")]


@pytest.mark.parametrize(
    "again", [(2027, 1, 15, 21, 6), (2027, 1, 15, 23, 0), (2027, 1, 16, 0, 30), (2027, 1, 16, 8, 30)]
)
def test_said_twice_it_marks_no_other_day(box, again):  # noqa: F811
    """After midnight too: the new day's pill nobody has asked for yet."""
    pill(box, "21:00")
    fired_at(box, 2027, 1, 15, 21, 0, 1)
    assert done(box, 2027, 1, 15, 21, 5)["occurrence"] == "2027-01-15"
    answer = done(box, *again)
    assert (answer["status"], answer["occurrence"], answer["next"]) == ("already done", "2027-01-15", "2027-01-16")
    assert (answer["marked_at"], answer["by"]) == ("2027-01-15 21:05", "this person")
    assert "Nothing was changed" in answer["say"]
    assert marks(box) == ["2027-01-15"]
    assert fired_at(box, 2027, 1, 16, 21, 0, 1)[-1] == ("01-16 21:00", "2027-01-16")


def test_a_late_mark_said_again_after_midnight(box):  # noqa: F811
    """The day's hour is long past, its mark is not."""
    pill(box, "09:00")
    fired_at(box, 2027, 1, 15, 9, 0, 1)
    done(box, 2027, 1, 15, 23, 30)
    assert done(box, 2027, 1, 16, 1, 0)["status"] == "already done"
    assert marks(box) == ["2027-01-15"]


def test_the_hour_of_a_reminder_that_is_over_does_not_count(box):  # noqa: F811
    pill(box, "08:45", "21:00")
    fired_at(box, 2027, 1, 15, 21, 0, 1)
    done(box, 2027, 1, 15, 21, 5)
    box[0].conn.execute("UPDATE reminder SET state = 'done' WHERE at_time = '08:45'")
    assert done(box, 2027, 1, 16, 8, 30)["status"] == "already done"


def test_todays_is_marked_after_an_older_one_by_its_date(box):  # noqa: F811
    pill(box, "09:00")
    fired_at(box, 2027, 1, 16, 9, 0, 1)
    done(box, 2027, 1, 16, 9, 5, date="2027-01-15")
    assert done(box, 2027, 1, 16, 9, 6)["occurrence"] == "2027-01-16"


def test_todays_marked_early_and_said_again_closes_no_older_one(box):  # noqa: F811
    pill(box, "21:00")
    fired_at(box, 2027, 1, 15, 21, 0, 1)
    done(box, 2027, 1, 16, 8, 0, date="2027-01-16")
    answer = done(box, 2027, 1, 16, 8, 5)
    assert (answer["status"], marks(box)) == ("already done", ["2027-01-16"])


def test_a_day_named_that_is_marked_answers_as_before(box):  # noqa: F811
    pill(box, "09:00")
    done(box, 2027, 1, 15, 9, 5)
    answer = done(box, 2027, 1, 15, 9, 6, date="2027-01-15")
    assert (answer["status"], answer["done_by"]) == ("already done", "klepa:owner")


def test_after_another_members_press_it_says_whose(box):  # noqa: F811
    pill(box, "09:00")
    fired_at(box, 2027, 1, 15, 9, 0, 1)
    box[0].reminders.close_occurrence(1, "2027-01-15", "member", box[0].reminders.clock(), by_klepa=False)
    assert done(box, 2027, 1, 15, 9, 30)["by"] == "Member"
    assert marks(box) == ["2027-01-15"]


def test_the_next_day_by_its_date_is_marked(box):  # noqa: F811
    pill(box, "09:00")
    done(box, 2027, 1, 15, 9, 5)
    assert done(box, 2027, 1, 15, 9, 30, date="2027-01-16")["status"] == "done"
    assert marks(box) == ["2027-01-15", "2027-01-16"]
    assert done(box, 2027, 1, 15, 9, 40)["status"] == "already done"
    assert marks(box) == ["2027-01-15", "2027-01-16"]


@pytest.mark.parametrize("moment", [(2027, 1, 16, 7, 0), (2027, 1, 16, 9, 5), (2027, 1, 16, 23, 0)])
def test_the_new_day_is_marked_as_before(box, moment):  # noqa: F811
    """Before its hour too, once that is nearer than the last mark."""
    pill(box, "09:00")
    fired_at(box, 2027, 1, 15, 9, 0, 1)
    done(box, 2027, 1, 15, 9, 5)
    if moment[3] >= 9:
        fired_at(box, 2027, 1, 16, 9, 0, 1)
    assert done(box, *moment)["occurrence"] == "2027-01-16"


def test_the_new_day_asked_for_already_is_marked_though_the_last_mark_is_near(box):  # noqa: F811
    """Its hour is a later one since it came."""
    pill(box, "09:00")
    done(box, 2027, 1, 16, 8, 50, date="2027-01-15")
    assert fired_at(box, 2027, 1, 16, 9, 0, 1)[-1][1] == "2027-01-16"
    box[0].conn.execute("UPDATE reminder SET at_time = '21:00'")
    assert done(box, 2027, 1, 16, 9, 5)["occurrence"] == "2027-01-16"


def test_in_the_morning_the_one_that_still_comes_again_is_meant(box):  # noqa: F811
    """Yesterday's, though today's hour is nearer: nothing has asked for today's yet."""
    pill(box, "09:00")
    fired_at(box, 2027, 1, 15, 9, 0, 1)
    assert done(box, 2027, 1, 16, 8, 30)["occurrence"] == "2027-01-15"


def test_late_in_the_night_the_evening_just_asked_for_is_marked(box):  # noqa: F811
    """Not the new day, which took its own evening's pill away and left this one's coming every hour."""
    pill(box, "21:00")
    fired_at(box, 2027, 1, 15, 21, 0, 1)
    answer = done(box, 2027, 1, 16, 0, 30)
    assert (answer["occurrence"], answer["next_open"]) == ("2027-01-15", "2027-01-16")
    assert marks(box) == ["2027-01-15"]


@pytest.mark.parametrize("hour", [19, 21])
def test_in_the_morning_the_evening_nobody_marked_is_meant(box, hour):  # noqa: F811
    """Its repeats are over; it marked today's, and tonight's did not come."""
    pill(box, f"{hour}:00")
    fired_at(box, 2027, 1, 15, hour, 0, 1)
    box[0].conn.execute("UPDATE reminder_firing SET next_repeat_at = NULL")
    answer = done(box, 2027, 1, 16, 10, 15)
    assert (answer["occurrence"], answer["next_open"]) == ("2027-01-15", "2027-01-16")
    assert fired_at(box, 2027, 1, 16, hour, 0, 1)[-1][1] == "2027-01-16"


def test_an_evening_pill_taken_early_the_next_day_is_todays(box):  # noqa: F811
    pill(box, "21:00")
    fired_at(box, 2027, 1, 15, 21, 0, 1)
    done(box, 2027, 1, 15, 21, 5)
    assert done(box, 2027, 1, 16, 14, 0)["occurrence"] == "2027-01-16"


@pytest.mark.parametrize(("again", "meant"), [(None, "2027-03-10"), (NOW, "2027-02-10")])
def test_a_day_asked_for_long_ago_is_meant_only_while_it_comes_again(box, again, meant):  # noqa: F811
    older(box, MONTHLY, "2026-12-10")
    said(box, (2027, 1, 15, 9, 0), "plan", {"id": "i1", "remind": [{"time": "09:00"}]})
    fired_at(box, 2027, 2, 10, 9, 0, 1)
    box[0].conn.execute("UPDATE reminder_firing SET next_repeat_at = ?", (again,))
    assert done(box, 2027, 3, 10, 8, 0)["occurrence"] == meant


@pytest.mark.parametrize("who", [OWNER, MEMBER])
def test_a_morning_pill_said_again_in_the_night_is_yesterdays(box, who):  # noqa: F811
    pill(box, "09:00")
    box[0].conn.execute("""UPDATE reminder SET recipients = '["owner", "member"]'""")
    fired_at(box, 2027, 1, 15, 9, 0, 1)
    done(box, 2027, 1, 15, 9, 5)
    assert done(box, 2027, 1, 16, 0, 10, who=who)["status"] == "already done"
    assert marks(box) == ["2027-01-15"]
    assert fired_at(box, 2027, 1, 16, 9, 0, 1)[-1][1] == "2027-01-16"


def test_plants_watered_in_the_night_of_their_day(box):  # noqa: F811
    """Last week's mark is no reason to ask."""
    older(box, FRIDAYS, "2026-12-18")
    done(box, 2027, 1, 8, 10, 0)
    assert done(box, 2027, 1, 15, 0, 30)["occurrence"] == "2027-01-15"


def test_the_day_before_closed_leaves_the_model_its_say(box):  # noqa: F811
    """Today's may have been meant, so the answer is not taken as done just as asked."""
    pill(box, "09:00")
    fired_at(box, 2027, 1, 15, 9, 0, 1)
    answer = done(box, 2027, 1, 16, 8, 55)
    assert (answer["occurrence"], answer["next_open"], MEANT in answer) == ("2027-01-15", "2027-01-16", False)


def test_a_thing_with_no_reminder_marked_late_each_night(box):  # noqa: F811
    """A little earlier than the night before: its day is nearly over, so it is today's."""
    older(box, DAILY, "2026-12-18")
    done(box, 2027, 1, 15, 23, 40)
    assert done(box, 2027, 1, 16, 23, 35)["occurrence"] == "2027-01-16"


def test_a_thing_of_the_night_is_marked_a_little_early(box):  # noqa: F811
    pill(box, "09:00")
    box[0].conn.execute("UPDATE reminder SET at_time = '23:30'")
    done(box, 2027, 1, 15, 23, 35)
    assert done(box, 2027, 1, 16, 23, 10)["occurrence"] == "2027-01-16"


def test_the_later_of_two_marked_days_is_named(box):  # noqa: F811
    pill(box, "09:00")
    done(box, 2027, 1, 16, 9, 5)
    done(box, 2027, 1, 16, 9, 10, date="2027-01-15")
    answer = done(box, 2027, 1, 16, 9, 15)
    assert (answer["occurrence"], answer["marked_at"]) == ("2027-01-16", "2027-01-16 09:05")


def test_a_course_has_no_day_after_its_end(box):  # noqa: F811
    said(box, (2027, 1, 15, 7, 0), "plan", {"text": "pill", "date": "2027-01-15", "until": "2027-01-17", "todo": True,
         "repeat": DAILY, "remind": [{"time": "09:00"}]})  # fmt: skip
    done(box, 2027, 1, 17, 9, 5)
    assert "next" not in done(box, 2027, 1, 17, 9, 10)
    assert done(box, 2027, 1, 18, 9, 10)["status"] == "already done"
    assert marks(box) == ["2027-01-17"]


def test_plants_watered_twice_in_a_week(box):  # noqa: F811
    older(box, FRIDAYS, "2026-12-18")
    done(box, 2027, 1, 15, 10, 0)
    answer = done(box, 2027, 1, 17, 10, 0)
    assert (answer["status"], answer["occurrence"], answer["next"]) == ("already done", "2027-01-15", "2027-01-22")
    assert done(box, 2027, 1, 21, 10, 0, date="2027-01-22")["status"] == "done"
    assert done(box, 2027, 1, 21, 10, 5)["occurrence"] == "2027-01-22"
    assert marks(box) == ["2027-01-15", "2027-01-22"]


def test_an_early_day_marked_leaves_the_one_that_came_since_open(box):  # noqa: F811
    """The week after next is marked on Thursday: Friday's own day came after that, and is marked."""
    older(box, FRIDAYS, "2026-12-18")
    done(box, 2027, 1, 14, 10, 0, date="2027-01-22")
    answer = done(box, 2027, 1, 14, 10, 5)
    assert (answer["status"], answer["older_open"]) == ("already done", "2027-01-08")
    assert done(box, 2027, 1, 15, 10, 0)["occurrence"] == "2027-01-15"


def test_one_asked_for_since_an_early_mark_is_open(box):  # noqa: F811
    pill(box, "09:00", "20:00")
    fired_at(box, 2027, 1, 15, 9, 0, 1)
    done(box, 2027, 1, 15, 9, 5, date="2027-01-16")
    assert done(box, 2027, 1, 15, 9, 6)["status"] == "already done"
    fired_at(box, 2027, 1, 15, 20, 0, 1)
    assert done(box, 2027, 1, 15, 20, 5)["occurrence"] == "2027-01-15"


def test_a_day_ahead_asked_for_and_marked_is_not_followed_by_an_older_one(box):  # noqa: F811
    """The rent, reminded three days before: the second "paid" closed last month's, never marked."""
    older(box, MONTHLY, "2026-12-10")
    said(box, (2027, 1, 15, 9, 0), "plan", {"id": "i1", "remind": [{"days_before": 3}]})
    fired_at(box, 2027, 2, 7, 9, 0, 1)
    assert done(box, 2027, 2, 7, 9, 5)["occurrence"] == "2027-02-10"
    answer = done(box, 2027, 2, 7, 9, 10)
    assert (answer["status"], answer["occurrence"]) == ("already done", "2027-02-10")
    assert marks(box) == ["2027-02-10"]


def test_before_its_first_day_one_is_marked_and_no_second(box):  # noqa: F811
    pill(box, "09:00", day="2027-01-18")
    assert done(box, 2027, 1, 15, 9, 5)["occurrence"] == "2027-01-18"
    assert done(box, 2027, 1, 15, 9, 10)["status"] == "already done"
    assert marks(box) == ["2027-01-18"]


def test_a_mark_taken_back_can_be_made_again(box):  # noqa: F811
    pill(box, "09:00")
    done(box, 2027, 1, 15, 9, 5)
    done(box, 2027, 1, 15, 9, 6, undo=True)
    assert done(box, 2027, 1, 15, 9, 7)["status"] == "done"
    assert marks(box) == ["2027-01-15"]


def test_a_receipt_with_no_day_marks_nothing_more(box):  # noqa: F811
    store(box[0].conn, "receipt", "owner", "receipt.pdf", private=False)
    older(box, MONTHLY, "2026-12-10")
    done(box, 2027, 1, 10, 9, 5)
    assert done(box, 2027, 1, 15, 9, 6, evidence="receipt")["status"] == "already done"
    assert marks(box) == ["2027-01-10"]


def test_the_last_day_done_leaves_no_next(box):  # noqa: F811
    older(box, {"kind": "yearly", "day": 10, "month": 1}, "2026-12-10")
    done(box, 2027, 1, 10, 9, 5)
    answer = done(box, 2027, 1, 15, 9, 6)
    assert (answer["status"], "next" in answer) == ("already done", False)


def test_a_day_with_none_to_mark_is_refused_as_before(box):  # noqa: F811
    pill(box, day="2027-03-10", repeat=MONTHLY)
    with pytest.raises(ToolRefused, match="nothing of it waits"):
        done(box, 2027, 1, 15, 9, 5)


def test_the_others_done_of_the_same_day_is_already_done(box):  # noqa: F811
    pill(box, "09:00")
    box[0].conn.execute("""UPDATE reminder SET recipients = '["owner", "member"]'""")
    done(box, 2027, 1, 15, 9, 5)
    assert done(box, 2027, 1, 15, 9, 6, who=MEMBER)["by"] == "Owner"
    assert marks(box) == ["2027-01-15"]
