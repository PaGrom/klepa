"""#966: a new time for a thing with several hours a day moves only the one that is meant; if that is not said, Core
changes nothing, and the model asks."""

import json
from datetime import date, time

import pytest

from klepa_core import matters
from klepa_core.host.tools import ToolRefused
from klepa_core.recurrence import Rule
from test_done_by_the_hour import FRI, ZONE, again, box, comes, hours, mem, once, pills  # noqa: F401  (fixtures)
from test_done_twice import DAILY, done, said
from test_filing_turn import fb, fcall, filing_run  # noqa: F401  (a fixture)
from test_plan_tools import rows
from test_tools import NOW, store

SET = "as they are: "


def plan(box, minute=1, hour=7, **params):  # noqa: F811
    return said(box, (2027, 1, 15, hour, minute), "plan", {"id": "i1", **params})


def there(box):  # noqa: F811
    return rows(box[0].conn, "SELECT id, at_time FROM reminder WHERE state = 'active' ORDER BY at_time, id")


def own(box):  # noqa: F811
    return box[0].conn.execute("SELECT at_time FROM item WHERE id = 1").fetchone()[0]


def pill(box, *entries, **more):  # noqa: F811
    """One with a time of its own, 08:00."""
    said(box, (2027, 1, 15, 7, 0), "plan", {"text": "pill", "date": FRI, "time": "08:00", "repeat": DAILY,
         "todo": True, "remind": list(entries), **more})  # fmt: skip


def refusal(box, **params):  # noqa: F811
    with pytest.raises(ToolRefused) as refused:
        plan(box, **params)
    return str(refused.value)


def the_set(text):
    return json.loads(text.split(SET, 1)[1].split("]", 1)[0] + "]")


@pytest.mark.parametrize("new", [{"time": "10:00"}, {"part": "evening"}, {"time": "10:00", "date": "2027-01-16"}])
def test_a_time_alone_moves_none_of_several(box, new):  # noqa: F811
    pill(box, {}, {"time": "20:00"})
    text = refusal(box, **new)
    assert "which" in text
    assert "offer_answers" in text
    assert (there(box), own(box)) == ([(1, "08:00"), (2, "20:00")], "08:00")


def test_the_set_it_names_changes_the_one_meant(box):  # noqa: F811
    """The model changes one entry of it and gives the rest back: those are not touched."""
    pill(box, {}, {"time": "20:00", "for": "member", "comes_again": {"every": "day", "until_done": True}})
    text = refusal(box, time="21:00")
    named = the_set(text)
    assert [one["time"] for one in named] == ["08:00", "20:00"]
    assert "for" not in named[0]
    assert named[1]["for"] == "Member"
    named[0]["time"] = "10:00"
    plan(box, 2, time="10:00", remind=named)
    assert (there(box), own(box)) == ([(1, "10:00"), (2, "20:00")], "10:00")
    again = box[0].conn.execute("SELECT again_every, again_times FROM reminder WHERE id = 2").fetchone()
    assert tuple(again) == ("day", None)


def test_the_evening_one_moves_by_the_set(box):  # noqa: F811
    pill(box, {}, {"time": "20:00"})
    named = the_set(refusal(box, time="21:00"))
    named[1]["time"] = "21:00"
    plan(box, 2, remind=named)
    assert ([at for _, at in there(box)], there(box)[0][0], own(box)) == (["08:00", "21:00"], 1, "08:00")


def test_it_says_when_the_time_goes_with_the_set(box):  # noqa: F811
    pill(box, {}, {"time": "20:00"})
    assert "time only for the one at 08:00" in refusal(box, time="21:00")


def test_and_when_it_does_not(box):  # noqa: F811
    pills(box, "08:00", "20:00")  # no time of its own
    assert "leave time out" in refusal(box, time="21:00")


def test_the_whole_set_as_given_back_changes_nothing(box):  # noqa: F811
    """A day before, a part of the day, both of them and another member: each is named so that it is that one."""
    pill(box, {}, {"part": "evening"}, {"time": "12:00", "for": "both"}, {"time": "13:00", "for": "member"},
         {"time": "14:00", "comes_again": {"every": "hour", "times": 5}},
         repeat={"kind": "weekly", "weekdays": ["fri"]})  # fmt: skip
    said(box, (2027, 1, 15, 7, 0), "plan", {"id": "i1", "remind": [*the_set(refusal(box, time="21:00")),
         {"days_before": 1, "time": "18:00"}]})  # fmt: skip
    before = rows(box[0].conn, "SELECT id, state, at_time, exact, recipients, again_every, again_times FROM reminder")
    assert [(at, exact) for _, state, at, exact, *_ in before if state == "active"][1] == ("19:00", 0)
    assert len(before) == 6  # the first round kept them too
    named = the_set(refusal(box, time="21:00"))
    assert len(named) == 6
    plan(box, 2, remind=named)
    after = rows(box[0].conn, "SELECT id, state, at_time, exact, recipients, again_every, again_times FROM reminder")
    assert after == before


def test_its_own_time_said_again_moves_nothing(box):  # noqa: F811
    """A new name, with the time as it was: the evening one came in the morning."""
    pill(box, {}, {"time": "20:00"})
    comes(box, 15, 8)
    done(box, 2027, 1, 15, 8, 5)
    plan(box, 10, 8, text="big pill", time="08:00")
    assert there(box) == [(1, "08:00"), (2, "20:00")]
    assert len(hours(box)) == 1  # and what was marked stays so
    assert comes(box, 15, 20) == ["01-15 20:00"]


def test_with_a_set_the_others_keep_their_marks(box):  # noqa: F811
    pill(box, {}, {"time": "20:00"})
    comes(box, 15, 8)
    done(box, 2027, 1, 15, 8, 5, hours="20:00")
    plan(box, 10, 8, time="10:00", remind=[{}, {"time": "20:00"}])
    assert there(box) == [(1, "10:00"), (2, "20:00")]
    assert [at for at, _, _ in hours(box)] == ["20:00"]


def test_one_hour_a_day_moves_as_before(box):  # noqa: F811
    pill(box, {})
    plan(box, time="10:00")
    assert there(box) == [(1, "10:00")]


def test_so_do_two_people_at_one_hour(box):  # noqa: F811
    pill(box, {}, {"for": "member"})
    plan(box, time="10:00")
    assert there(box) == [(1, "10:00"), (2, "10:00")]


def test_and_one_with_a_day_before(box):  # noqa: F811
    """One hour a day: the one of the day before is at an hour of its own."""
    pill(box, {}, {"days_before": 1, "time": "18:00"}, repeat={"kind": "weekly", "weekdays": ["fri"]})
    plan(box, time="10:00")
    assert there(box) == [(1, "10:00"), (2, "18:00")]


def test_a_new_day_moves_them_all(box):  # noqa: F811
    pill(box, {}, {"time": "20:00"})
    plan(box, date="2027-01-16")
    assert comes(box, 15, 8) == []
    assert comes(box, 16, 8) == ["01-16 08:00"]
    assert comes(box, 16, 20) == ["01-16 20:00"]


def test_an_empty_set_with_a_time_takes_them_off(box):  # noqa: F811
    pill(box, {}, {"time": "20:00"})
    plan(box, time="10:00", remind=[])
    assert (there(box), own(box)) == ([], "10:00")


def test_one_taken_off_is_no_second_hour(box):  # noqa: F811
    pill(box, {}, {"time": "20:00"})
    plan(box, remind=[{}])
    plan(box, 2, time="10:00")
    assert there(box) == [(1, "10:00")]


def test_one_that_comes_once_is_no_second_hour(box):  # noqa: F811
    pill(box, {})
    once(box, "18:30")
    plan(box, time="10:00")
    assert there(box)[0] == (1, "10:00")


def test_a_visit_with_two_reminders_moves_as_before(box):  # noqa: F811
    """It happens once: its time is the thing's own."""
    said(box, (2027, 1, 15, 7, 0), "plan", {"text": "visit", "date": "2027-01-20", "time": "15:00", "todo": False,
         "remind": [{"time": "12:00"}, {}]})  # fmt: skip
    plan(box, time="17:00")
    assert own(box) == "17:00"


def test_one_not_to_be_done_names_no_cadence(box):  # noqa: F811
    said(box, (2027, 1, 15, 7, 0), "plan", {"text": "drops", "date": FRI, "repeat": DAILY, "todo": False,
         "remind": [{"time": "08:00"}, {"time": "20:00"}]})  # fmt: skip
    named = the_set(refusal(box, time="10:00"))
    assert named == [{"time": "08:00"}, {"time": "20:00"}]
    named[0]["time"] = "10:00"
    plan(box, 2, remind=named)
    assert [at for _, at in there(box)] == ["10:00", "20:00"]


def test_with_a_set_the_day_before_at_its_time_goes_along(box):  # noqa: F811
    """As with one hour a day: it was at the thing's time."""
    pill(box, {}, {"time": "20:00"}, {"days_before": 1}, repeat={"kind": "weekly", "weekdays": ["fri"]})
    plan(box, time="10:00", remind=[{}, {"time": "20:00"}, {"days_before": 1}])
    assert there(box) == [(1, "10:00"), (3, "10:00"), (2, "20:00")]


def test_a_document_changes_no_time_of_several(fb):  # noqa: F811
    """Nobody to ask in the reader's chat."""
    conn, reminders = fb[0].conn, fb[0].reminders
    item = matters.new_item(conn, space_id="shared", created_by="owner", text="pill", on_date=date(2027, 1, 15),
                            rule=Rule("daily"), todo=True, now=NOW)  # fmt: skip
    for hour in (10, 20):
        reminders.create(creator="owner", recipients=["owner"], text="pill", rule=Rule("daily"), private=False,
                         start=date(2027, 1, 15), at=time(hour), exact=True, night_ok=False, run_id=None,
                         item=item)  # fmt: skip
    store(conn, "leaflet", "owner", "leaflet.pdf")
    filing_run(conn, "leaflet")
    with pytest.raises(ToolRefused, match="a document does not say which"):
        fcall(fb, "plan", {"id": f"i{item}", "time": "12:00"})
    assert [at for _, at in rows(conn, "SELECT id, at_time FROM reminder ORDER BY id")] == ["10:00", "20:00"]


def test_a_course_that_ended_and_goes_on_keeps_its_hours(box):  # noqa: F811
    """A later last day brings both back (#586); with a new time they came back at one hour."""
    pill(box, {}, {"time": "20:00"}, until="2027-01-16")
    for day in (15, 16):
        comes(box, day, 8)
        comes(box, day, 20)
    with pytest.raises(ToolRefused, match="several times a day"):
        said(box, (2027, 1, 17, 9, 0), "plan", {"id": "i1", "until": "2027-01-20", "time": "10:00"})
    said(box, (2027, 1, 17, 9, 1), "plan", {"id": "i1", "until": "2027-01-20"})
    assert there(box) == [(1, "08:00"), (2, "20:00")]


def test_its_own_time_said_again_stops_no_repeat(box):  # noqa: F811
    pill(box, {}, {"time": "20:00"})
    comes(box, 15, 8)
    plan(box, 10, 8, text="big pill", time="08:00")
    assert again(box, 15, 9, 1) == 1


def test_a_part_of_the_day_is_not_the_same_hour(box):  # noqa: F811
    said(box, (2027, 1, 15, 7, 0), "plan", {"text": "pill", "date": FRI, "time": "09:00", "repeat": DAILY,
         "todo": True, "remind": [{}, {"time": "20:00"}]})  # fmt: skip
    refusal(box, part="morning")
    assert own(box) == "09:00"


def test_one_of_the_day_before_is_not_the_things_own(box):  # noqa: F811
    pill(box, {"time": "10:00"}, {"time": "20:00"}, {"days_before": 1},
         repeat={"kind": "weekly", "weekdays": ["fri"]})  # fmt: skip
    assert "leave time out" in refusal(box, time="21:00")


@pytest.mark.parametrize("first", [{"time": "08:00"}, {"days_before": 0, "time": "08:00", "for": "me"}])
def test_a_time_beside_a_set_that_keeps_the_things_own_is_refused(box, first):  # noqa: F811
    """The evening one was meant and the time left in: the morning one was moved to 21:00, and lost its mark."""
    pill(box, {}, {"time": "20:00"})
    comes(box, 15, 8)
    done(box, 2027, 1, 15, 8, 5)
    with pytest.raises(ToolRefused, match="still has one at 08:00"):
        plan(box, 10, 8, time="21:00", remind=[first, {"time": "21:00"}])
    assert (there(box), len(hours(box))) == ([(1, "08:00"), (2, "20:00")], 1)
    plan(box, 11, 8, remind=[first, {"time": "21:00"}])
    assert [at for _, at in there(box)] == ["08:00", "21:00"]
    assert len(hours(box)) == 1


def test_one_of_the_day_before_at_that_time_is_no_such_one(box):  # noqa: F811
    pill(box, {}, {"time": "20:00"}, repeat={"kind": "weekly", "weekdays": ["fri"]})
    plan(box, time="10:00", remind=[{}, {"time": "20:00"}, {"days_before": 1, "time": "08:00"}])
    assert own(box) == "10:00"


def test_its_own_time_beside_the_set_is_fine(box):  # noqa: F811
    pill(box, {}, {"time": "20:00"})
    plan(box, time="08:00", remind=[{"time": "08:00"}, {"time": "21:00"}])
    assert ([at for _, at in there(box)], own(box)) == (["08:00", "21:00"], "08:00")


def test_one_hour_a_day_with_a_set_is_as_before(box):  # noqa: F811
    pill(box, {})
    plan(box, time="10:00", remind=[{"time": "08:00"}, {"time": "10:00"}])
    assert [at for _, at in there(box)] == ["08:00", "10:00"]


def test_a_thing_without_a_time_of_its_own_may_be_given_one(box):  # noqa: F811
    pills(box, "08:00", "20:00")
    plan(box, time="10:00", remind=[{}, {"time": "20:00"}])
    assert ([at for _, at in there(box)], own(box)) == (["10:00", "20:00"], "10:00")
