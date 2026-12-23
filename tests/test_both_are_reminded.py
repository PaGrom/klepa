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
    came(box, TUESDAY.replace(hour=9, minute=5))
    assert lit(box, "member") == [1]
    assert came(box, TUESDAY.replace(hour=12, minute=30)) == (1, 4)
    assert rows(box[0].conn, "SELECT state FROM item") == [("open",)]


def test_after_a_restore_it_comes_again_to_both(box):  # noqa: F811
    planned(box, [MINE | HOURLY, THEIRS | HOURLY])
    came(box, TUESDAY.replace(hour=9, minute=30))
    assert restart_repeats(box[0].conn, ZONE, TUESDAY.replace(hour=9, minute=35).timestamp()) == 2
    assert came(box, TUESDAY.replace(hour=11, minute=45)) == (3, 3)


TWICE = {"comes_again": {"every": "hour", "times": 2}}


def lit(box, person):  # noqa: F811
    """The firings under whose messages the person still has a live done button."""
    chat = {"owner": OWNER, "member": MEMBER}[person]
    return [
        int(row[0].split(":")[1])
        for row in rows(
            box[0].conn,
            "SELECT action FROM button_action WHERE action LIKE 'reminder_done:%' AND used_at IS NULL "
            f"AND chat_id = {chat} ORDER BY rowid",
        )
    ]


@pytest.mark.parametrize("first", [BOTH, THEIRS], ids=["for both", "for one"])
def test_one_until_done_goes_on_after_a_counted_one_for_the_same_people(box, first):  # noqa: F811
    """It was over for good when the counted one had come its last time."""
    planned(box, [first | HOURLY, BOTH | TWICE | {"time": "09:30"}])
    _, theirs = came(box, TUESDAY.replace(hour=11, minute=45))
    assert theirs == 4  # 9:00, 9:30, 10:30, 11:30: by one of the two at a time
    _, theirs = came(box, TUESDAY.replace(hour=15, minute=45))
    assert theirs == 8
    press(box, "member")
    before = came(box, TUESDAY.replace(hour=15, minute=50))
    assert came(box, TUESDAY.replace(hour=20)) == before


def test_a_counted_one_is_over_when_a_later_one_takes_over(box):  # noqa: F811
    planned(box, [BOTH | TWICE, BOTH | TWICE | {"time": "09:30"}])
    assert came(box, TUESDAY.replace(hour=18)) == (4, 4)


def test_one_for_both_waits_while_each_hears_from_a_later_one(box):  # noqa: F811
    """It uses up none of its times meanwhile, and goes on when those are over."""
    planned(box, [BOTH, MINE | {"time": "09:30"}, THEIRS | {"time": "09:30"}])
    assert came(box, TUESDAY.replace(hour=20)) == (8, 8)


def test_each_has_one_live_button_where_they_hear_of_it(box):  # noqa: F811
    planned(box, [BOTH | HOURLY, MINE | HOURLY | {"time": "09:30"}])
    came(box, TUESDAY.replace(hour=9, minute=35))
    assert (lit(box, "owner"), lit(box, "member")) == ([2], [1])
    came(box, TUESDAY.replace(hour=11, minute=45))
    assert (lit(box, "owner"), lit(box, "member")) == ([2], [1])


def test_later_under_the_older_of_two_at_one_time_is_seen_and_puts_off_ones_own(box):  # noqa: F811
    """Both went out at once, so the older kept its buttons; a press there moved the other person's next one."""
    planned(box, [BOTH | HOURLY, MINE | HOURLY])
    assert came(box, TUESDAY.replace(hour=9, minute=30)) == (2, 1)
    conn = box[0].conn
    [old] = conn.execute(
        "SELECT * FROM button_action WHERE action = 'reminder_later:1' AND chat_id = ?", (OWNER,)
    ).fetchall()
    assert box[0].reminders.marked(old, "owner")
    edits = "SELECT COUNT(*) FROM outbound WHERE method = 'editMessageReplyMarkup' AND chat_id = ?"
    assert conn.execute(edits, (OWNER,)).fetchone()[0] == 1
    assert came(box, TUESDAY.replace(hour=10, minute=25)) == (2, 2)  # theirs at 10:00 as before, mine at 10:30
    assert came(box, TUESDAY.replace(hour=10, minute=35)) == (3, 2)


def test_what_goes_to_one_of_them_says_so(box):  # noqa: F811
    box[0].reminders.words = True
    planned(box, [BOTH | HOURLY, MINE | HOURLY | {"time": "09:30"}])
    came(box, TUESDAY.replace(hour=10, minute=5))
    facts = rows(box[0].conn, "SELECT repeat_n, json_extract(facts, '$.also_to') FROM reminder_words "
                              "WHERE firing_id = 1 AND person_id = 'member' ORDER BY id")  # fmt: skip
    assert facts == [(0, '["Owner"]'), (1, "[]")]


def test_taken_off_one_of_them_undone_it_comes_from_the_other(box):  # noqa: F811
    planned(box, [BOTH | HOURLY, MINE | HOURLY | {"time": "09:30"}, THEIRS | HOURLY | {"time": "10:10"}])
    came(box, TUESDAY.replace(hour=10, minute=20))
    left = [BOTH | HOURLY, THEIRS | HOURLY | {"time": "10:10"}]
    call(box, "plan", {"id": "i1", "remind": left})
    call(box, "done", {"id": "i1"})
    call(box, "done", {"id": "i1", "undo": True})
    mine, theirs = came(box, TUESDAY.replace(hour=10, minute=25))
    after = came(box, TUESDAY.replace(hour=13, minute=45))
    assert after[0] > mine
    assert after[1] > theirs


def test_the_thing_waits_for_done_while_any_of_its_reminders_comes(box):  # noqa: F811
    planned(box, [MINE | HOURLY, THEIRS | HOURLY])
    came(box, TUESDAY.replace(hour=9, minute=30))
    call(box, "plan", {"id": "i1", "remind": [MINE | HOURLY]})
    [item] = call(box, "matters", {})["loose"]
    assert item["waits_done"] == "2027-01-19"


@pytest.mark.parametrize("later", [BOTH, MINE], ids=["for both", "for one"])
def test_a_mark_taken_back_brings_back_the_one_until_done_too(box, later):  # noqa: F811
    """The counted one came once more, was over, and the other stayed silent for good."""
    planned(box, [BOTH | HOURLY, later | TWICE | {"time": "09:30"}])
    came(box, TUESDAY.replace(hour=12, minute=45))
    call(box, "done", {"id": "i1"})
    call(box, "done", {"id": "i1", "undo": True})
    before = came(box, TUESDAY.replace(hour=12, minute=50))
    mine, theirs = came(box, TUESDAY.replace(hour=18, minute=55))
    assert min(mine - before[0], theirs - before[1]) >= 5
    assert max(mine - before[0], theirs - before[1]) <= 7  # by one of the two at a time


@pytest.mark.parametrize("left", [[BOTH | HOURLY], [BOTH | HOURLY, BOTH | TWICE | {"time": "09:30"}]])
def test_with_the_later_of_two_taken_off_or_counted_the_first_goes_on(box, left):  # noqa: F811
    planned(box, [BOTH | HOURLY, BOTH | HOURLY | {"time": "09:30"}])
    before = came(box, TUESDAY.replace(hour=10, minute=50))
    assert before == (3, 3)
    call(box, "plan", {"id": "i1", "remind": left})
    mine, theirs = came(box, TUESDAY.replace(hour=16, minute=55))
    assert mine == theirs
    assert 5 <= mine - before[0] <= 7


def test_one_taken_off_does_not_hide_the_day_another_waits_for(box):  # noqa: F811
    week = {"kind": "weekly", "weekdays": ["tue"]}
    daily = {"comes_again": {"every": "day", "until_done": True}}
    planned(box, [MINE | daily, THEIRS | daily | {"days_before": 1}], repeat=week)
    came(box, TUESDAY.replace(day=25, hour=9, minute=30))
    call(box, "plan", {"id": "i1", "remind": [MINE | daily]})
    [item] = call(box, "matters", {})["loose"]
    assert item["waits_done"] == "2027-01-19"


EVENING = {"days_before": 1, "time": "19:00"}


@pytest.mark.parametrize("change", [{"time": "15:00"}, {"remind": [BOTH | HOURLY | EVENING, BOTH | HOURLY]}])
def test_a_later_one_moved_to_a_later_time_leaves_it_quiet_until_then(box, change):  # noqa: F811
    """The evening's came every hour again in between, as the one that had taken over was no longer there."""
    planned(box, [BOTH | HOURLY | EVENING, BOTH | HOURLY])
    before = came(box, TUESDAY.replace(hour=10, minute=20))
    call(box, "plan", {"id": "i1"} | {"time": "15:00"} | change)
    assert came(box, TUESDAY.replace(hour=14, minute=55)) == before
    assert came(box, TUESDAY.replace(hour=16, minute=5)) == (before[0] + 2, before[1] + 2)


def test_moved_for_one_of_them_the_other_still_hears_every_hour(box):  # noqa: F811
    planned(box, [BOTH | HOURLY | EVENING, MINE | HOURLY])
    mine, theirs = came(box, TUESDAY.replace(hour=10, minute=20))
    call(box, "plan", {"id": "i1", "time": "15:00"})
    assert came(box, TUESDAY.replace(hour=14, minute=55)) == (mine, theirs + 4)


def test_moved_and_then_taken_off_the_earlier_one_goes_on(box):  # noqa: F811
    planned(box, [BOTH | HOURLY | EVENING, BOTH | HOURLY])
    before = came(box, TUESDAY.replace(hour=10, minute=20))
    call(box, "plan", {"id": "i1", "time": "15:00"})
    call(box, "plan", {"id": "i1", "remind": [BOTH | HOURLY | EVENING]})
    assert came(box, TUESDAY.replace(hour=14, minute=55))[0] >= before[0] + 3


def test_what_goes_on_after_a_change_is_said(box):  # noqa: F811
    planned(box, [BOTH | HOURLY, BOTH | HOURLY | {"time": "09:30"}])
    came(box, TUESDAY.replace(hour=10, minute=20))
    answers = call(box, "plan", {"id": "i1", "remind": [BOTH | HOURLY]})["reminders"]
    [goes_on] = [one for one in answers if one.get("reminder") == 1]
    assert goes_on["status"] == "comes again"
    assert goes_on["when"]["time"] == "11:00"


def test_every_one_until_done_comes_back_with_a_mark_taken_back(box):  # noqa: F811
    counted = BOTH | TWICE | {"time": "09:30"}
    planned(box, [BOTH | HOURLY, BOTH | HOURLY | {"time": "09:15"}, counted])
    came(box, TUESDAY.replace(hour=12, minute=45))
    call(box, "done", {"id": "i1"})
    call(box, "done", {"id": "i1", "undo": True})
    call(box, "plan", {"id": "i1", "remind": [BOTH | HOURLY, counted]})
    before = came(box, TUESDAY.replace(hour=12, minute=50))
    assert came(box, TUESDAY.replace(hour=18, minute=55))[0] >= before[0] + 5


def test_later_under_one_taken_off_puts_off_the_one_that_goes_on(box):  # noqa: F811
    planned(box, [BOTH | HOURLY, BOTH | HOURLY | {"time": "09:30"}])
    before = came(box, TUESDAY.replace(hour=9, minute=40))
    call(box, "plan", {"id": "i1", "remind": [BOTH | HOURLY]})
    came(box, TUESDAY.replace(hour=9, minute=50))
    press(box, "owner", "later")
    assert came(box, TUESDAY.replace(hour=10, minute=45)) == before
    assert came(box, TUESDAY.replace(hour=10, minute=55)) == (before[0] + 1, before[1] + 1)


def goes_on(box, moment, entries, left, **more):  # noqa: F811
    """What `plan` says comes again, when only `left` stays at that moment."""
    planned(box, entries, **more)
    came(box, moment)
    answers = call(box, "plan", {"id": "i1", "remind": left})["reminders"]
    return [(one["when"]["time"], one["for"]) for one in answers if one["status"] == "comes again"]


def test_what_goes_on_names_only_who_hears_of_it(box):  # noqa: F811
    left = [BOTH | HOURLY, MINE | HOURLY | {"time": "09:30"}]
    entries = [*left, THEIRS | HOURLY | {"time": "09:35"}]
    assert goes_on(box, TUESDAY.replace(hour=10, minute=20), entries, left) == [
        ("11:00", ["Member"]),
        ("10:30", ["Owner"]),
    ]


def test_what_goes_on_after_the_night_says_the_morning(box):  # noqa: F811
    left = [BOTH | HOURLY | {"time": "20:00"}]
    entries = [*left, BOTH | HOURLY | {"time": "20:30"}]
    [(time, _)] = goes_on(box, TUESDAY.replace(hour=22, minute=40), entries, left)
    assert time == "08:00"


def test_nothing_is_said_to_go_on_that_a_new_one_takes_over_from_first(box):  # noqa: F811
    entries = [BOTH | HOURLY, BOTH | HOURLY | {"time": "09:30"}]
    left = [BOTH | HOURLY, BOTH | HOURLY | {"time": "10:45"}]
    assert goes_on(box, TUESDAY.replace(hour=10, minute=20), entries, left) == []


def test_of_a_repeating_thing_it_is_said_too(box):  # noqa: F811
    left = [BOTH | HOURLY]
    entries = [*left, BOTH | HOURLY | {"time": "09:30"}]
    week = {"kind": "weekly", "weekdays": ["tue"]}
    assert goes_on(box, TUESDAY.replace(hour=10, minute=20), entries, left, repeat=week) == [
        ("11:00", ["Owner", "Member"])
    ]
