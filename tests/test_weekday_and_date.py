"""#902: a weekday the person named goes with the date, and Core holds the two against each other before the change."""

import pytest

from helpers import OWNER
from klepa_core.host.asked import MARK, marked
from klepa_core.host.tools import ToolRefused
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture box needs)
from test_plan_tools import box, rows  # noqa: F401  (box is a fixture)

DENTIST = {"text": "dentist", "time": "10:00", "todo": False, "remind": [{"days_before": 1}]}
DAYS = "SELECT on_date, end_date FROM item"


def plan(box, day, **more):  # noqa: F811
    turn(box, OWNER, "run-1", "the dentist is on Friday at ten", 10)
    return call(box, "plan", DENTIST | {"date": day} | more)


@pytest.mark.parametrize(
    "day",
    [
        "Fri 2027-01-22",
        "2027-01-22 Fri",
        "fri 2027-01-22",
        "Friday, 2027-01-22",
        "2027-01-22 (Friday)",
        "2027-01-22",
        "Fri. 2027-01-22",
        "FRID,2027-01-22 ",
        "2027-01-22, Fri.",
    ],
)
def test_a_date_with_its_weekday_is_that_day(box, day):  # noqa: F811
    assert plan(box, day)["status"] == "planned"
    assert rows(box[0].conn, DAYS) == [("2027-01-22", None)]


@pytest.mark.parametrize("day", ["Fri 2027-01-21", "2027-01-21 Friday"])
def test_a_date_of_another_weekday_changes_nothing(box, day):  # noqa: F811
    with pytest.raises(ToolRefused) as refused:
        plan(box, day)
    assert str(refused.value) == (
        "date: 2027-01-21 is a Thursday, not a Friday. If the date itself was given, by them or in a document, keep it "
        "without the weekday, and say which day it is; if only the weekday was, take the Friday meant: 2027-01-15 or "
        "2027-01-22"
    )
    assert rows(box[0].conn, DAYS) == []


def test_nor_does_a_move(box):  # noqa: F811
    plan(box, "2027-01-20")
    with pytest.raises(ToolRefused, match="2027-01-21 is a Thursday, not a Friday"):
        call(box, "plan", {"id": "i1", "date": "Fri 2027-01-21"})
    assert rows(box[0].conn, DAYS) == [("2027-01-20", None)]
    call(box, "plan", {"id": "i1", "date": "Fri 2027-01-22"})
    assert rows(box[0].conn, DAYS) == [("2027-01-22", None)]


def test_nor_a_last_day(box):  # noqa: F811
    with pytest.raises(ToolRefused, match=r"^until: 2027-01-23 is a Saturday, not a Friday"):
        plan(box, "2027-01-20", until="Fri 2027-01-23")


@pytest.mark.parametrize(
    "day",
    [
        "Fr 2027-01-22",
        "Frisday 2027-01-22",
        "someday 2027-01-22",
        "Fri",
        "Fri 2027-01-22 Fri",
        "2027-01-32",
        "Fri 2027-01-32",
    ],
)
def test_what_is_no_date_is_refused_as_before(box, day):  # noqa: F811
    with pytest.raises(ToolRefused, match=r"^date must be YYYY-MM-DD"):
        plan(box, day)


def test_a_day_closed_by_its_weekday(box):  # noqa: F811
    turn(box, OWNER, "run-1", "water the plants every day", 10)
    call(box, "plan", {"text": "plants", "date": "2027-01-15", "time": "10:00", "repeat": {"kind": "daily"}})
    with pytest.raises(ToolRefused, match="2027-01-15 is a Friday, not a Thursday"):
        call(box, "done", {"id": "i1", "date": "Thu 2027-01-15"})
    assert call(box, "done", {"id": "i1", "date": "Fri 2027-01-15"})["occurrence"] == "2027-01-15"


def test_the_words_of_the_same_step_stand_with_a_weekday_too(box):  # noqa: F811
    """The mark of what was done exactly as asked (#789): today and tomorrow, as without the weekday."""
    asked = {"text": "dentist", "date": "Sat 2027-01-16", "time": "10:00", "remind": [{}]}
    turn(box, OWNER, "run-1", "the dentist is on Saturday at ten", 10)
    assert MARK in marked("plan", asked, call(box, "plan", asked))
    closed = {"id": "i1", "date": "Sat 2027-01-16"}
    assert MARK in marked("done", closed, call(box, "done", closed))
