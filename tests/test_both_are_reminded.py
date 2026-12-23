"""#825: of a thing that reminds several people, each is reminded again until somebody marks it done; ✅ by any of them
ends it for all, and nothing else does."""

from datetime import datetime, timedelta

import pytest

from helpers import MEMBER, OWNER
from klepa_core.reminders import restart_repeats
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture box needs)
from test_plan_tools import ZONE, box, rows, texts  # noqa: F401  (box is a fixture)

MINE, THEIRS, BOTH = {"for": "me"}, {"for": "member"}, {"for": "both"}
WAYS = {
    "one entry": [BOTH],
    "an entry each": [MINE, THEIRS],
    "the other first": [THEIRS, MINE],
    "one later": [MINE, THEIRS | {"time": "09:35"}],
    "one the evening before": [MINE | {"days_before": 1, "time": "19:00"}, THEIRS],
}
KINDS = {
    "hour, three times": ({}, 4),
    "hour, twice": ({"every": "hour", "times": 2}, 3),
    "hour until done": ({"every": "hour", "until_done": True}, 20),
    "day, three times": ({"every": "day", "times": 3}, 4),
    "day until done": ({"every": "day", "until_done": True}, 5),
}


def came(box, until, step=5):  # noqa: F811
    """Every message for the reminders until that moment, Core's loop running every `step` minutes."""
    reminders = box[0].reminders
    now = datetime.fromtimestamp(reminders.clock(), ZONE)
    while now < until:
        now += timedelta(minutes=step)
        stamp = now.timestamp()
        reminders.clock = lambda stamp=stamp: stamp
        reminders.step()
        delivered(box)
    counts = [chat for chat, _ in texts(box[0].conn, "reminder:")]
    return counts.count(OWNER), counts.count(MEMBER)


def planned(box, entries, **more):  # noqa: F811
    turn(box, OWNER, "run-1", "remind us both", 10)
    stamp = datetime(2027, 1, 18, 8, 0, tzinfo=ZONE).timestamp()
    box[0].reminders.clock = lambda: stamp
    params = {"text": "pay the school", "date": "2027-01-19", "time": "09:00", "remind": entries} | more
    assert call(box, "plan", params)["status"] == "planned"


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("kind", KINDS)
def test_each_of_two_is_reminded_again_until_done(box, way, kind):  # noqa: F811
    again, least = KINDS[kind]
    planned(box, [entry | ({"comes_again": again} if again else {}) for entry in WAYS[way]])
    mine, theirs = came(box, datetime(2027, 1, 23, 12, 0, tzinfo=ZONE))
    assert min(mine, theirs) >= least, (mine, theirs)
    if kind.endswith("until done"):  # as many for each, but for what the first got before the second's began
        assert abs(mine - theirs) <= (2 if "day" in kind else 5), (mine, theirs)
    else:
        assert (mine, theirs) == (least, least)


HOURLY = {"comes_again": {"every": "hour", "until_done": True}}
TUESDAY = datetime(2027, 1, 19, tzinfo=ZONE)


def press(box, person, action="done"):  # noqa: F811
    """The person presses a button of their latest reminder that still has one."""
    conn = box[0].conn
    row = conn.execute(
        "SELECT * FROM button_action WHERE action LIKE ? AND chat_id = ? AND used_at IS NULL "
        "ORDER BY rowid DESC LIMIT 1",
        (f"reminder_{action}:%", {"owner": OWNER, "member": MEMBER}[person]),
    ).fetchone()
    assert row is not None
    assert box[0].reminders.marked(row, person)


def delivered(box):  # noqa: F811
    """The outbox sends what waits, so that each message is there to be marked."""
    conn = box[0].conn
    conn.execute("UPDATE outbound SET state = 'CONFIRMED', telegram_message_id = id + 9000 WHERE state = 'PENDING'")


@pytest.mark.parametrize("way", ["one entry", "an entry each", "one later"])
@pytest.mark.parametrize("who", ["owner", "member"])
def test_a_tick_by_either_ends_it_for_both(box, way, who):  # noqa: F811
    planned(box, [entry | HOURLY for entry in WAYS[way]])
    before = came(box, TUESDAY.replace(hour=11, minute=50))
    assert min(before) >= 3
    press(box, who)
    assert came(box, TUESDAY.replace(hour=20)) == before


@pytest.mark.parametrize("who", ["owner", "member"])
def test_later_by_one_does_not_end_it_for_the_other(box, who):  # noqa: F811
    planned(box, [MINE | HOURLY, THEIRS | HOURLY])
    came(box, TUESDAY.replace(hour=9, minute=30))
    press(box, who, "later")
    assert came(box, TUESDAY.replace(hour=12, minute=45)) == (4, 4)


def test_a_mark_taken_back_brings_it_back_to_both(box):  # noqa: F811
    planned(box, [MINE | HOURLY, THEIRS | HOURLY])
    came(box, TUESDAY.replace(hour=9, minute=30))
    call(box, "done", {"id": "i1"})
    assert came(box, TUESDAY.replace(hour=11, minute=30)) == (1, 1)
    call(box, "done", {"id": "i1", "undo": True})
    mine, theirs = came(box, TUESDAY.replace(hour=14, minute=35))
    assert mine == theirs >= 3


def test_one_for_both_and_a_later_one_for_one_of_them(box):  # noqa: F811
    """The one it is for twice hears from the later alone while that comes again; the other goes on as before."""
    planned(box, [BOTH | HOURLY, MINE | HOURLY | {"time": "09:30"}])
    assert came(box, TUESDAY.replace(hour=12, minute=45)) == (5, 4)


def test_when_the_later_one_is_over_the_one_until_done_goes_on(box):  # noqa: F811
    planned(box, [BOTH | HOURLY, MINE | {"time": "09:30", "comes_again": {"every": "hour", "times": 1}}])
    mine, theirs = came(box, TUESDAY.replace(hour=15, minute=45))
    assert theirs == 7
    assert mine >= 7


def test_for_the_same_people_the_later_one_takes_over_as_before(box):  # noqa: F811
    planned(box, [BOTH | HOURLY, BOTH | HOURLY | {"time": "09:30"}])
    assert came(box, TUESDAY.replace(hour=12, minute=45)) == (5, 5)


def test_every_day_of_a_repeat_reaches_both(box):  # noqa: F811
    planned(box, [MINE, THEIRS], repeat={"kind": "daily"})
    assert came(box, TUESDAY.replace(day=21, hour=8, minute=30)) == (8, 8)


def test_a_thing_one_is_told_of_once_stays_open_for_the_other(box):  # noqa: F811
    planned(box, [THEIRS | HOURLY, MINE | HOURLY])
    box[0].conn.execute("UPDATE reminder SET until_done = 0 WHERE recipients = '[\"owner\"]'")
    assert came(box, TUESDAY.replace(hour=12, minute=30)) == (1, 4)
    assert rows(box[0].conn, "SELECT state FROM item") == [("open",)]


def test_after_a_restore_it_comes_again_to_both(box):  # noqa: F811
    planned(box, [MINE | HOURLY, THEIRS | HOURLY])
    came(box, TUESDAY.replace(hour=9, minute=30))
    assert restart_repeats(box[0].conn, ZONE, TUESDAY.replace(hour=9, minute=35).timestamp()) == 2
    assert came(box, TUESDAY.replace(hour=11, minute=45)) == (3, 3)
