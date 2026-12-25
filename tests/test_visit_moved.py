"""#973: a visit moved to another hour drew its earlier reminder of that day to the same moment, and that one was
lost. Only the reminder at the visit's own time goes with it."""

import pytest

from helpers import OWNER
from test_plan_tools import box, call, mem, rows, turn  # noqa: F401  (fixtures)

VISIT = {"text": "dentist", "date": "2027-01-20", "time": "15:00", "todo": False}


def visit(box, *times, **more):  # noqa: F811
    turn(box, OWNER, "run-1", "the dentist", 10)
    return call(box, "plan", VISIT | {"remind": [{"time": time} if time else {} for time in times]} | more)["id"]


def hours(box):  # noqa: F811
    found = rows(box[0].conn, "SELECT at_time FROM reminder WHERE state = 'active' ORDER BY at_time")
    return [row[0] for row in found]


@pytest.mark.parametrize(
    ("reminds", "new", "then"),
    [
        (["12:00", ""], "17:00", ["12:00", "17:00"]),
        (["12:00", ""], "14:00", ["12:00", "14:00"]),
        (["12:00"], "17:00", ["12:00"]),  # alone it would come when the visit is on
        (["12:00", ""], "12:00", ["09:00", "12:00"]),  # too late now: as long before as it was
        (["12:00", ""], "11:30", ["08:30", "11:30"]),
        (["16:00", ""], "17:00", ["17:00", "18:00"]),  # one after it stays after it
        (["16:00", ""], "16:00", ["16:00", "17:00"]),
        (["18:00", ""], "17:00", ["17:00", "18:00"]),
    ],
)
def test_only_the_reminder_at_the_visits_own_time_goes_with_it(box, reminds, new, then):  # noqa: F811
    ident = visit(box, *reminds)
    call(box, "plan", {"id": ident, "time": new})
    assert hours(box) == then


@pytest.mark.parametrize(
    ("own", "at", "new"),
    [
        ("21:00", "09:00", "08:30"),  # twelve hours before it is the day before
        ("09:00", "20:00", "20:30"),  # and eleven after it the next one
        ("15:00", "12:00", "09:00"),  # three before it is at night, and nobody asked for that
    ],
)
def test_one_with_no_good_hour_left_comes_at_the_visits_time(box, own, at, new):  # noqa: F811
    ident = visit(box, at, time=own)
    assert call(box, "plan", {"id": ident, "time": new})["status"] == "changed"
    assert hours(box) == [new]


def test_nor_does_one_whose_hour_is_past_stop_the_move(box):  # noqa: F811
    """It is nine in the morning: an hour before half past nine is no more."""
    ident = visit(box, "14:00", "", date="2027-01-15")
    assert call(box, "plan", {"id": ident, "time": "09:30"})["status"] == "changed"
    assert hours(box) == ["09:30", "09:30"]


def test_one_that_stays_is_not_touched_and_one_that_goes_comes_to_the_minute(box):  # noqa: F811
    ident = visit(box, "12:00", "14:00", "")
    call(box, "plan", {"id": ident, "time": "13:00"})
    found = rows(box[0].conn, "SELECT at_time, version, exact FROM reminder ORDER BY at_time, id")
    assert [tuple(one) for one in found] == [("12:00", 1, 1), ("12:00", 2, 1), ("13:00", 2, 1)]


def test_a_visit_right_now_leaves_what_comes_after_it(box):  # noqa: F811
    ident = visit(box, "18:00", "", date="2027-01-15")
    call(box, "plan", {"id": ident, "time": "now"})
    assert hours(box)[-1] == "18:00"


def test_the_visits_own_time_said_again_moves_nothing(box):  # noqa: F811
    ident = visit(box, "12:00", "")
    call(box, "plan", {"id": ident, "time": "15:00"})
    assert hours(box) == ["12:00", "15:00"]


def test_the_day_before_keeps_its_hour(box):  # noqa: F811
    """As ever: only one at the thing's own time follows from another day."""
    ident = call_two_days(box)
    call(box, "plan", {"id": ident, "time": "17:00"})
    assert rows(box[0].conn, "SELECT days_before, at_time FROM reminder ORDER BY 1") == [(0, "17:00"), (1, "12:00")]


def call_two_days(box):  # noqa: F811
    turn(box, OWNER, "run-1", "the dentist", 10)
    return call(box, "plan", VISIT | {"remind": [{}, {"days_before": 1, "time": "12:00"}]})["id"]


def test_a_thing_with_no_time_yet_gives_its_reminder_the_new_one(box):  # noqa: F811
    turn(box, OWNER, "run-1", "the dentist", 10)
    ident = call(box, "plan", {"text": "dentist", "date": "2027-01-20", "todo": False, "remind": [{}]})["id"]
    call(box, "plan", {"id": ident, "time": "17:00"})
    assert hours(box) == ["17:00"]


def test_so_it_does_when_the_day_moves_too(box):  # noqa: F811
    ident = visit(box, "12:00", "")
    call(box, "plan", {"id": ident, "date": "2027-01-21", "time": "17:00"})
    assert rows(box[0].conn, "SELECT start_date, at_time FROM reminder ORDER BY at_time") == [
        ("2027-01-21", "12:00"), ("2027-01-21", "17:00"),
    ]  # fmt: skip
