"""#824: a reminder for right now is of that moment only: one that went does not come back with its moved thing, one
still to go out goes, and a thing nothing else reminds of is reminded of at its new time. #716: a last reminder that
the night holds is shown with the moment it is sent at."""

from datetime import datetime

import pytest

from helpers import MEMBER, OWNER
from klepa_core.fact_moves import FactMoves
from klepa_core.reminders import LATER
from test_filing_turn import fb, filing_run  # noqa: F401  (fb is a fixture)
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture box needs)
from test_now_once_more import again, there
from test_one_message import sent
from test_plan_tools import at, box, rows  # noqa: F401  (box is a fixture)
from test_tools import read_as, store
from test_week import ZONE, make_week

NOW = {"time": "now", "for": "member"}
FIVE = {"time": "17:00", "for": "member"}
DENTIST = {"text": "dentist", "date": "2027-01-17", "time": "10:00", "todo": False}  # a Sunday; today is Friday


def change(box, **params):  # noqa: F811
    return call(box, "plan", {"id": "i1"} | params, run_id="run-2")


def to_come(box):  # noqa: F811
    return rows(
        box[0].conn,
        "SELECT datetime(next_due, 'unixepoch', '+1 hour'), recipients FROM reminder WHERE state = 'active' ORDER BY 1",
    )


def one(moment, *people):
    return [(moment, "[" + ", ".join(f'"{who}"' for who in people or ("member",)) + "]")]


# ---- it went: it does not come back ----------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("move", "moment"),
    [
        ({"time": "18:00"}, "2027-01-15 18:00:00"),
        ({"date": "2027-01-16"}, "2027-01-16 17:00:00"),
        ({"date": "2027-01-16", "time": "18:00"}, "2027-01-16 18:00:00"),
    ],
)
def test_one_that_went_does_not_come_back_with_its_thing(box, move, moment):  # noqa: F811
    there(box)
    change(box, remind=[FIVE, NOW])
    assert len(sent(box)) == 1
    change(box, **move)
    assert to_come(box) == one(moment)
    at(box, 2027, 1, 15, 12, 0)
    assert len(sent(box)) == 1  # nor every hour


def test_nor_when_the_thing_repeated_and_does_no_more(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member every day at 17:00", 10)
    call(box, "plan", {"text": "pills", "date": "2027-01-15", "time": "17:00", "repeat": {"kind": "daily"},
                       "remind": [{"for": "member"}]})  # fmt: skip
    again(box)
    call(box, "plan", {"text": "pills", "time": "now", "remind": [{"for": "member", "comes_again": {"every": "hour"}}]},
         run_id="run-2")  # fmt: skip
    assert len(sent(box)) == 1
    change(box, repeat={"kind": "once"}, date="2027-01-16")
    assert to_come(box) == one("2027-01-16 17:00:00")


def test_its_tick_waits_no_more(box):  # noqa: F811
    there(box)
    change(box, remind=[FIVE, NOW])
    sent(box)
    change(box, date="2027-01-16")
    [thing] = call(box, "matters", {}, run_id="run-2")["loose"]
    assert thing["waits_done"] is None
    assert [each["next"]["date"] for each in thing["reminders"]] == ["2027-01-16"]


def pills(box, day):  # noqa: F811
    """Every day at 17:00 from the 15th, and "now" beside it on that later day."""
    turn(box, OWNER, "run-1", "remind Member of the pills every day at 17:00", 10)
    call(box, "plan", {"text": "pills", "date": "2027-01-15", "time": "17:00", "repeat": {"kind": "daily"},
                       "remind": [{"for": "member"}]})  # fmt: skip
    for earlier in range(15, day):
        at(box, 2027, 1, earlier, 17, 0)
        sent(box)
    turn(box, OWNER, "run-2", "remind Member now", 11)
    at(box, 2027, 1, day, 9, 30)
    call(box, "plan", {"text": "pills", "time": "now", "remind": [{"for": "member", "comes_again": {"every": "hour"}}]},
         run_id="run-2")  # fmt: skip


def test_a_now_of_a_repeat_from_earlier_waits_for_its_tick(box):  # noqa: F811
    """The day the repeat began on is not the day it is on (the re-review's B)."""
    pills(box, 18)
    sent(box)
    [thing] = call(box, "matters", {}, run_id="run-2")["loose"]
    assert "2027-01-18" in str(thing["waits_done"])


def pressed(box, action):  # noqa: F811
    button = box[0].conn.execute("SELECT * FROM button_action WHERE action LIKE ?", (f"{action}%",)).fetchone()
    return box[0].reminders.marked(button, "member")


def test_a_repeats_waits_on_its_later_days(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind me of the pills every day at 19:00", 10)
    call(box, "plan", {"text": "pills", "date": "2027-01-15", "time": "19:00", "repeat": {"kind": "daily"},
                       "remind": [{}]})  # fmt: skip
    for day in (15, 16):
        at(box, 2027, 1, day, 19, 0)
        sent(box)
    [thing] = call(box, "matters", {})["loose"]
    assert "2027-01-16" in str(thing["waits_done"])


def test_its_message_still_being_written_goes(box):  # noqa: F811
    """With words on, a turn writes it in the seconds after it fires: the move took it (the review's 1)."""
    there(box)
    box[0].reminders.words = True
    change(box, remind=[FIVE, NOW])
    assert sent(box) == []
    change(box, time="18:00")
    [(chat, text)] = sent(box)
    assert chat == MEMBER
    assert "18:00" in text
    assert "17:00" not in text
    box[0].reminders.fall_back_due()
    assert len(sent(box)) == 1


def test_put_off_after_the_move_it_comes(box):  # noqa: F811
    """Its button promises that."""
    there(box)
    change(box, remind=[FIVE, NOW])
    sent(box)
    change(box, date="2027-01-16")
    assert pressed(box, LATER)
    at(box, 2027, 1, 15, 10, 31)
    box[0].reminders.repeat_due()
    assert len(sent(box)) == 2


def test_nor_with_another_word_about_what_is_to_do(box):  # noqa: F811
    there(box, todo=False)
    change(box, remind=[FIVE, NOW])
    assert len(sent(box)) == 1
    change(box, date="2027-01-16", todo=True)
    at(box, 2027, 1, 15, 12, 0)
    box[0].reminders.repeat_due()
    assert len(sent(box)) == 1


def test_beside_one_that_went_after_it(box):  # noqa: F811
    """The later reminder, which went too, comes back with the thing, and the now does not come beside it."""
    turn(box, OWNER, "run-1", "remind Member now of dinner at 17:00", 10)
    call(box, "plan", {"text": "order dinner", "date": "2027-01-15", "time": "17:00", "remind": [NOW]})
    assert len(sent(box)) == 1
    again(box)
    change(box, remind=[FIVE])
    at(box, 2027, 1, 15, 17, 1)
    assert len(sent(box)) == 2
    change(box, date="2027-01-16")
    assert to_come(box) == one("2027-01-16 17:00:00")


def test_a_new_set_is_all_there_is(box):  # noqa: F811
    alone(box, True)
    change(box, date="2027-01-16", remind=[{"time": "12:00", "for": "member"}])
    assert to_come(box) == one("2027-01-16 12:00:00")


def test_a_new_set_that_names_the_same_minute_gets_its_reminder(box):  # noqa: F811
    there(box)
    change(box, remind=[FIVE, NOW])
    sent(box)
    change(box, date="2027-01-16", remind=[{"time": "09:30", "for": "member"}])
    assert to_come(box) == one("2027-01-16 09:30:00")


def test_its_buttons_work_when_the_move_asks_for_another(box):  # noqa: F811
    """One that went stays as it was: what it says was so."""
    there(box)
    change(box, remind=[FIVE, NOW])
    sent(box)
    at(box, 2027, 1, 15, 9, 40)
    change(box, date="2027-01-16", remind=[FIVE, NOW | {"days_before": 1}])
    assert len(sent(box)) == 2
    assert rows(box[0].conn, "SELECT state FROM reminder WHERE at_time = '09:30'") == [("done",)]


# ---- it is still to go out: it goes ----------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("move", "moment"),
    [({"time": "18:00"}, "2027-01-15 18:00:00"), ({"date": "2027-01-16"}, "2027-01-16 17:00:00")],
)
def test_one_still_to_go_out_goes(box, move, moment):  # noqa: F811
    there(box)
    change(box, remind=[FIVE, NOW])
    change(box, **move)
    assert [chat for chat, _ in sent(box)] == [MEMBER]
    assert to_come(box) == one(moment)


def test_and_is_about_the_day_the_thing_is_on(box):  # noqa: F811
    """Its tick is of the thing as it is now, not of the day it was moved from."""
    there(box)
    change(box, remind=[FIVE, NOW])
    change(box, date="2027-01-16")
    sent(box)
    assert rows(box[0].conn, "SELECT item_occurrence FROM reminder_firing") == [("2027-01-16",)]


def test_a_set_named_in_the_next_call_does_not_take_it(box):  # noqa: F811
    there(box)
    change(box, remind=[FIVE, NOW])
    change(box, time="18:00", remind=[{"for": "member"}])
    assert len(sent(box)) == 1
    assert to_come(box) == one("2027-01-15 18:00:00")


@pytest.mark.parametrize("move", [{}, {"time": "18:00"}, {"date": "2027-01-16"}])
def test_a_set_with_the_now_in_it_sends_one(box, move):  # noqa: F811
    there(box)
    change(box, remind=[FIVE, NOW])
    at(box, 2027, 1, 15, 9, 31)
    change(box, remind=[FIVE, NOW | ({"days_before": 1} if "date" in move else {})], **move)
    assert len(sent(box)) == 1


@pytest.mark.parametrize("off", [{"remind": []}, {"remind": [FIVE]}, {"remind": [], "date": "2027-01-16"}])
def test_a_set_without_it_takes_it_off(box, off):  # noqa: F811
    """With a move the thing's times are named, and the now is of none of them; without one it was left out."""
    there(box)
    change(box, remind=[FIVE, NOW])
    change(box, **off)
    assert sent(box) == []


def test_a_document_that_moves_the_thing_leaves_it(box):  # noqa: F811
    there(box)
    change(box, remind=[FIVE, NOW])
    tools = box[0]
    moves = FactMoves(tools.conn, tools.outbox, tools.reminders.locale, tools.reminders.members, tools.reminders,
                      tools.reminders.events, clock=tools.reminders.clock)  # fmt: skip
    tools.conn.execute("UPDATE item SET fact_key = 'k', fact_version = 1")
    assert moves.changed("k", 1, "k", 2, "2027-01-16") == 1
    assert len(sent(box)) == 1
    assert to_come(box) == one("2027-01-16 17:00:00")
    assert rows(tools.conn, "SELECT item_occurrence FROM reminder_firing") == [("2027-01-16",)]  # its tick is of it


# ---- nothing else reminds of the thing -------------------------------------------------------------------------------
def alone(box, went, **thing):  # noqa: F811
    """A thing with only a "now", that went or is still to go."""
    turn(box, OWNER, "run-1", "remind Member now", 10)
    call(box, "plan", {"text": "order dinner", "date": "2027-01-15", "time": "now", "remind": [{"for": "member"}]}
         | thing)  # fmt: skip
    if went:
        assert len(sent(box)) == 1
    again(box, moment=(9, 0, 30) if not went else (9, 30))


@pytest.mark.parametrize("went", [True, False])
def test_its_only_reminder_comes_at_the_new_time(box, went):  # noqa: F811
    alone(box, went)
    if not went:
        at(box, 2027, 1, 15, 9, 0, 3)
    change(box, time="18:00")
    if not went:
        assert len(sent(box)) == 1
    assert to_come(box) == one("2027-01-15 18:00:00")


@pytest.mark.parametrize("went", [True, False])
def test_of_a_thing_of_another_day_too(box, went):  # noqa: F811
    """As it was, one that went days ahead stopped the move: "that time has passed"."""
    turn(box, OWNER, "run-1", "remind Member now of the dentist on Sunday", 10)
    call(box, "plan", DENTIST | {"remind": [NOW | {"days_before": 2}]})
    if went:
        assert len(sent(box)) == 1
        again(box, moment=(11, 0))
    else:
        turn(box, OWNER, "run-2", "and it is on Saturday", 11)
    assert change(box, date="2027-01-16")["status"] == "changed"
    assert len(sent(box)) == 1
    assert to_come(box) == one("2027-01-16 10:00:00")


def test_once_more_by_the_things_own_time(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member now of dinner at 17:00", 10)
    call(box, "plan", {"text": "order dinner", "date": "2027-01-15", "time": "17:00", "remind": [NOW]})
    assert len(sent(box)) == 1
    again(box)
    change(box, time="now")
    assert len(sent(box)) == 2


def test_after_two_of_them(box):  # noqa: F811
    """One said by "now" in its set, one by the thing's own time: one comes at the new time (the review's 2)."""
    turn(box, OWNER, "run-1", "remind Member now of dinner at 17:00", 10)
    call(box, "plan", {"text": "order dinner", "date": "2027-01-15", "time": "17:00", "remind": [NOW]})
    sent(box)
    again(box)
    change(box, time="now")
    sent(box)
    at(box, 2027, 1, 15, 9, 40)
    change(box, time="18:00")
    assert to_come(box) == one("2027-01-15 18:00:00")


def test_one_set_before_the_reminder_that_stays(box):  # noqa: F811
    """The others are looked at first, whichever was set first."""
    turn(box, OWNER, "run-1", "remind Member now of dinner at 17:00, and at 12:00", 10)
    call(box, "plan", {"text": "order dinner", "date": "2027-01-15", "time": "17:00",
                       "remind": [NOW, {"time": "12:00", "for": "member"}]})  # fmt: skip
    sent(box)
    again(box)
    change(box, date="2027-01-16")
    assert to_come(box) == one("2027-01-16 12:00:00")


def test_it_needs_no_press_after_a_letter(box):  # noqa: F811
    """Whom the thing reminds was theirs to say, and they said it."""
    alone(box, True)
    store(box[0].conn, "ev-letter", "owner", "letter.pdf")
    read_as(box[0].conn, "ev-letter", "Pay by Friday.")
    call(box, "get", {"id": "ev-letter"}, run_id="run-2")
    turn(box, OWNER, "run-3", "dinner is at six", 12)
    call(box, "plan", {"id": "i1", "time": "18:00"}, run_id="run-3")
    assert to_come(box) == one("2027-01-15 18:00:00")


def test_two_of_a_thing_of_another_day(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member now of the dentist on Sunday", 10)
    call(box, "plan", DENTIST | {"remind": [NOW | {"days_before": 2}]})
    assert len(sent(box)) == 1
    again(box)
    change(box, remind=[NOW | {"days_before": 2}])
    assert len(sent(box)) == 2
    at(box, 2027, 1, 15, 9, 40)
    change(box, date="2027-01-16")
    assert to_come(box) == one("2027-01-16 10:00:00")


def test_still_on_its_way_and_asked_for_now(box):  # noqa: F811
    alone(box, False)
    at(box, 2027, 1, 15, 9, 0, 3)
    change(box, time="now")
    assert len(sent(box)) == 1
    assert to_come(box) == []


def test_and_asked_for_now_a_minute_later(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member now", 10)
    at(box, 2027, 1, 15, 9, 0, 59)
    call(box, "plan", {"text": "order dinner", "date": "2027-01-15", "time": "now", "remind": [{"for": "member"}]})
    turn(box, OWNER, "run-2", "now", 11)
    at(box, 2027, 1, 15, 9, 1, 0)
    change(box, time="now")
    assert to_come(box) == one("2027-01-15 09:01:09")


def test_an_hour_that_is_past_stops_no_move(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member now of the dentist on Sunday", 10)
    call(box, "plan", DENTIST | {"remind": [NOW | {"days_before": 2}]})
    sent(box)
    again(box, moment=(11, 0))
    assert change(box, date="2027-01-15")["status"] == "changed"
    assert to_come(box) == []


def test_a_done_thing_moved_is_open_and_reminds(box):  # noqa: F811
    alone(box, True)
    call(box, "done", {"id": "i1"}, run_id="run-2")
    change(box, date="2027-01-16", time="18:00")
    assert to_come(box) == one("2027-01-16 18:00:00")
    assert rows(box[0].conn, "SELECT state FROM item") == [("open",)]


def test_a_document_that_moves_a_done_thing_opens_it(box, fb):  # noqa: F811
    """As it does with a thing whose reminder was of its time."""
    alone(box, True)
    call(box, "done", {"id": "i1"}, run_id="run-2")
    store(box[0].conn, "ev-letter", "owner", "letter.pdf")
    filing_run(box[0].conn, "ev-letter", run_id="job-1", fresh=True)
    box[0].conn.execute("UPDATE host_run SET expires_at = expires_at + 1e9 WHERE run_id = 'job-1'")
    call(box, "plan", {"id": "i1", "date": "2027-01-16", "time": "18:00"}, run_id="job-1")
    assert to_come(box) == one("2027-01-16 18:00:00")
    assert rows(box[0].conn, "SELECT state FROM item") == [("open",)]


@pytest.mark.parametrize("run", ["run-2", "job-1"])
def test_and_later_the_same_day_too(box, fb, run):  # noqa: F811
    """The tick was of the day it is still on: left there, the promised reminder never came (the re-review's A)."""
    alone(box, True)
    call(box, "done", {"id": "i1"}, run_id="run-2")
    store(box[0].conn, "ev-letter", "owner", "letter.pdf")
    filing_run(box[0].conn, "ev-letter", run_id="job-1", fresh=True)
    box[0].conn.execute("UPDATE host_run SET expires_at = expires_at + 1e9 WHERE run_id = 'job-1'")
    call(box, "plan", {"id": "i1", "time": "18:00"}, run_id=run)
    assert to_come(box) == one("2027-01-15 18:00:00")
    at(box, 2027, 1, 15, 18, 0)
    assert len(sent(box)) == 2


def test_a_document_that_moves_a_repeat_leaves_the_now_to_its_day(box):  # noqa: F811
    """What goes out today, and its tick, are of today and not of the day the repeat begins on anew."""
    pills(box, 15)
    tools = box[0]
    moves = FactMoves(tools.conn, tools.outbox, tools.reminders.locale, tools.reminders.members, tools.reminders,
                      tools.reminders.events, clock=tools.reminders.clock)  # fmt: skip
    tools.conn.execute("UPDATE item SET fact_key = 'k', fact_version = 1")
    assert moves.changed("k", 1, "k", 2, "2027-01-20") == 1
    assert len(sent(box)) == 1
    assert rows(tools.conn, "SELECT item_occurrence FROM reminder_firing") == [("2027-01-15",)]


def test_a_document_that_puts_the_thing_in_the_past(box):  # noqa: F811
    there(box)
    change(box, remind=[FIVE, NOW])
    tools = box[0]
    moves = FactMoves(tools.conn, tools.outbox, tools.reminders.locale, tools.reminders.members, tools.reminders,
                      tools.reminders.events, clock=tools.reminders.clock)  # fmt: skip
    tools.conn.execute("UPDATE item SET fact_key = 'k', fact_version = 1")
    assert moves.changed("k", 1, "k", 2, "2027-01-10") == 1
    assert [chat for chat, _ in sent(box)] == [MEMBER]


# ---- the thing repeats from now on ---------------------------------------------------------------------------------
def test_one_still_to_go_out_goes_and_does_not_repeat(box):  # noqa: F811
    """It became a daily reminder at the minute it was asked in (the review's 3)."""
    there(box)
    change(box, remind=[FIVE, NOW])
    change(box, repeat={"kind": "daily"})
    assert len(sent(box)) == 1
    assert to_come(box) == one("2027-01-15 17:00:00")


def test_and_the_repeat_reminds_whom_only_it_was_for(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member now of the pills at 17:00", 10)
    call(box, "plan", {"text": "pills", "date": "2027-01-15", "time": "17:00", "remind": [NOW]})
    turn(box, OWNER, "run-2", "every day", 11)
    change(box, repeat={"kind": "daily"})
    assert len(sent(box)) == 1
    assert to_come(box) == one("2027-01-15 17:00:00")


def test_a_repeat_that_began_right_now_moves_with_its_thing(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member of the pills every day from now", 10)
    call(box, "plan", {"text": "pills", "date": "2027-01-15", "time": "now", "repeat": {"kind": "daily"},
                       "remind": [{"for": "member"}]})  # fmt: skip
    assert len(sent(box)) == 1
    again(box)
    change(box, time="18:00")
    assert [people for _, people in to_come(box)] == ['["member"]']
    assert to_come(box)[0][0].endswith("18:00:00")


def test_nobody_is_asked_about_the_night_for_it(box):  # noqa: F811
    """A flight at 07:40: nobody asked for a reminder at that hour, and the move goes on."""
    turn(box, OWNER, "run-1", "remind Member now of the flight on Sunday", 10)
    call(box, "plan", DENTIST | {"text": "flight", "time": "07:40", "remind": [NOW | {"days_before": 2}]})
    sent(box)
    again(box, moment=(11, 0))
    assert change(box, date="2027-01-18")["status"] == "changed"
    assert to_come(box) == []


def test_one_of_two_people_has_another_reminder(box):  # noqa: F811
    there(box)
    change(box, remind=[FIVE, NOW | {"for": "both"}])
    assert len(sent(box)) == 2
    change(box, date="2027-01-16", time="18:00")
    assert to_come(box) == [*one("2027-01-16 18:00:00"), *one("2027-01-16 18:00:00", "owner")]


def test_two_that_went_come_once(box):  # noqa: F811
    alone(box, True)
    change(box, remind=[{"time": "09:00", "for": "member"}, NOW])
    assert len(sent(box)) == 2
    change(box, time="18:00")
    assert to_come(box) == one("2027-01-15 18:00:00")


@pytest.mark.parametrize("went", [True, False])
def test_a_time_of_its_own_that_had_just_begun_comes_back_with_another_day(box, went):  # noqa: F811
    """At nine sharp, "at 9:00 and at 17:00": both are times of the thing, not one for right now."""
    turn(box, OWNER, "run-1", "remind Member at 9:00 and at 17:00", 10)
    call(box, "plan", {"text": "drops", "date": "2027-01-15", "time": "09:00", "remind": [{"for": "member"}, FIVE]})
    if went:
        assert len(sent(box)) == 1
        again(box)
    else:
        turn(box, OWNER, "run-2", "from tomorrow", 11)
    change(box, date="2027-01-16")
    assert len(sent(box)) == 1
    assert to_come(box) == [*one("2027-01-16 09:00:00"), *one("2027-01-16 17:00:00")]


# ---- #716 ------------------------------------------------------------------------------------------------------------
def test_a_last_reminder_the_night_holds_is_shown_with_its_morning(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind me of the bins on Monday evenings until the 25th", 10)
    call(box, "plan", {"text": "bins", "date": "2027-01-18", "until": "2027-01-25", "todo": False,
                       "repeat": {"kind": "weekly", "weekdays": ["mon"]}, "remind": [{"part": "evening"}]})  # fmt: skip
    at(box, 2027, 1, 18, 19, 1)
    assert len(sent(box)) == 1
    at(box, 2027, 1, 25, 23, 10)  # Klepa was off that evening
    assert len(sent(box)) == 1
    [thing] = call(box, "matters", {}, run_id="run-1")["loose"]
    [reminder] = thing["reminders"]
    assert (reminder["next"]["date"], reminder["next"]["time"]) == ("2027-01-26", "08:00")
    at(box, 2027, 1, 26, 8, 0)
    assert len(sent(box)) == 2
    [thing] = call(box, "matters", {}, run_id="run-1")["loose"] or [{"reminders": []}]
    assert not any(each["next"] for each in thing["reminders"])


def test_a_day_done_before_its_reminder_is_passed_over(box):  # noqa: F811
    """What is shown is what is sent."""
    turn(box, OWNER, "run-1", "remind me of the pills every day at 19:00", 10)
    call(box, "plan", {"text": "pills", "date": "2027-01-15", "time": "19:00", "repeat": {"kind": "daily"},
                       "remind": [{}]})  # fmt: skip
    call(box, "done", {"id": "i1"})
    [thing] = call(box, "matters", {})["loose"]
    assert thing["reminders"][0]["next"]["date"] == "2027-01-16"
    at(box, 2027, 1, 15, 19, 0)
    assert sent(box) == []


# ---- a habit put off is no news ------------------------------------------------------------------------------------
def test_a_habit_put_off_by_a_week_does_not_begin_in_the_month(box, core_db):  # noqa: F811
    """#1280, by the tool: "not this week" gives the thing a later first day, and its reminder moves with it."""
    turn(box, OWNER, "run-1", "remind me of the gym every Friday at 17:00", 10)
    call(box, "plan", {"text": "gym", "date": "2027-01-15", "time": "17:00", "todo": False,
                       "repeat": {"kind": "weekly", "weekdays": ["fri"]}, "remind": [{}]})  # fmt: skip
    for day in (15, 22):
        at(box, 2027, 1, day, 17, 0)
        sent(box)
    turn(box, OWNER, "run-2", "no gym this week", 11)
    at(box, 2027, 1, 27, 9, 30)
    change(box, date="2027-02-05")
    assert rows(box[0].conn, "SELECT on_date FROM item") == [("2027-02-05",)]
    week = make_week(core_db, clock=lambda: datetime(2027, 2, 1, 9, tzinfo=ZONE).timestamp())
    week.queue_day("2027-02-01")
    [summary] = week.conn.execute("SELECT id FROM week_summary WHERE person_id = 'owner'").fetchone()
    [line] = [line for line in week.turn_text(summary).splitlines() if line.startswith("- ")]
    assert "| every week on Friday | next on Friday 2027-02-05 | at 17:00 | gym" in line
