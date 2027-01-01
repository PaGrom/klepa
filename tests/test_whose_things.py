"""#1282: a thing whose reminders go to another member alone is not this person's to do, and their summary's writer is
told so. That member is named nowhere in what goes to the model: {who1} stands there, and Core puts the name in as it
sends the text."""

import json
from datetime import datetime

import pytest

from helpers import OWNER
from klepa_core import periods
from klepa_core.host.recent import Recent
from klepa_core.host.replies import ReplyChain
from klepa_core.week import WeekRefused
from test_summaries import MONDAY, SUNDAY, item, lines_of, nine, remind, turn, weighed, write
from test_week import AT_NINE, ZONE, make_week

TO_DO = {"kind": "due", "day": "2027-01-13", "todo": True}


@pytest.fixture
def wk(core_db):
    return make_week(core_db)


def theirs(conn, text, **more):
    made = item(conn, text, **more)
    remind(conn, made, "10:00", recipients=("member",))
    return made


def sent(week):
    return [json.loads(row[0])["text"] for row in week.conn.execute("SELECT payload FROM outbound ORDER BY id")]


def test_the_writer_is_told_what_another_member_does(wk):
    theirs(wk.conn, "order the cake", **TO_DO)
    theirs(wk.conn, "find a plumber", kind="due", day=None, todo=True)
    theirs(wk.conn, "haircut", at="15:00")
    theirs(wk.conn, "choir", day="2027-01-06", rule={"kind": "weekly", "weekdays": [2]})
    assert lines_of(wk) == {
        "order the cake": "free | due | Wednesday 2027-01-13 | {who1} does this",
        "find a plumber": "free | open | {who1} does this | open since Monday 2027-01-11",
        "haircut": "must | event | Wednesday 2027-01-13 | 15:00 | only {who1} is reminded",
        "choir": "free | event | Wednesday 2027-01-13 | only {who1} is reminded | every week",
    }


@pytest.mark.parametrize("reminded", [(), (("owner",),), (("owner", "member"),), (("member",), ("owner",))])
def test_a_thing_for_both_or_that_reminds_nobody_or_them_stays_as_it_is(wk, reminded):
    made = item(wk.conn, "order the cake", **TO_DO)
    for people in reminded:
        remind(wk.conn, made, "10:00", recipients=people)
    assert lines_of(wk) == {"order the cake": "must | due | Wednesday 2027-01-13"}


def test_a_reminder_taken_off_or_of_who_left_says_nothing(wk):
    off = theirs(wk.conn, "order the cake", **TO_DO)
    wk.conn.execute("UPDATE reminder SET state = 'cancelled' WHERE item_id = ?", (off,))
    remind(wk.conn, item(wk.conn, "wash the car", **TO_DO), "10:00", recipients=("gone",))
    assert set(lines_of(wk).values()) == {"must | due | Wednesday 2027-01-13"}


def test_of_a_repeat_only_the_reminders_that_still_come_count(wk):
    made = theirs(wk.conn, "water the ferns", kind="due", day="2027-01-06", todo=True,
                  rule={"kind": "weekly", "weekdays": [2]})  # fmt: skip
    wk.conn.execute("UPDATE reminder SET state = 'done' WHERE item_id = ?", (made,))
    remind(wk.conn, made, "10:00", recipients=("owner",))
    assert "who1" not in lines_of(wk)["water the ferns"]


def bill(conn):
    made = item(conn, "internet", kind="due", day="2027-01-13", rule={"kind": "monthly", "day": 13}, todo=True,
                nudge=1, source="document")  # fmt: skip
    periods.add_row(conn, made, MONDAY.replace(day=13), MONDAY.replace(day=13), None, "filing", AT_NINE)
    return made


def test_a_bill_is_who_its_morning_line_asks_and_must_be_told_all_the_same(wk):
    bill(wk.conn)
    [owners] = wk.items("owner", MONDAY, SUNDAY, left=True)
    [members] = wk.items("member", MONDAY, SUNDAY, left=True)
    assert (owners.others, owners.weight) == ((), "must")
    assert (members.others, members.weight, members.say_day) == (("owner",), "must", MONDAY.replace(day=13))


def test_what_is_left_over_or_a_span_of_another_s_may_be_left_out(wk):
    theirs(wk.conn, "return the drill", kind="due", day="2027-01-06", end="2027-01-08", todo=True)
    theirs(wk.conn, "hand in the forms", kind="due", day="2027-01-04", end="2027-01-15", todo=True)
    assert weighed(wk) == [("free", None), ("free", None)]


def test_no_name_goes_to_the_model_and_none_is_kept(wk):
    theirs(wk.conn, "haircut", at="15:00")
    summary = turn(wk)
    write(wk, summary, "A light week. {who1} has a haircut on Wednesday at 15:00.")
    row = wk.conn.execute("SELECT * FROM week_summary WHERE id = ?", (summary,)).fetchone()
    said = wk.turn_text(summary) + "".join(str(row[key]) for key in ("text", "template"))
    assert "Member" not in said
    wk.send_pending()
    assert sent(wk) == ["A light week. Member has a haircut on Wednesday at 15:00."]


def test_told_as_if_it_were_the_readers_it_is_asked_about_once(wk):
    made = theirs(wk.conn, "order the cake", **TO_DO)
    summary = turn(wk)
    with pytest.raises(
        WeekRefused, match=f"another member does these, and the text does not say so: d{made}@2027-01-13"
    ):
        write(wk, summary, "On Wednesday order the cake.")
    write(wk, summary, "On Wednesday order the cake.")


def test_an_appointment_is_not_asked_about(wk):
    """The family may go together though one of them is reminded."""
    theirs(wk.conn, "dinner with the neighbours", at="19:00")
    write(wk, turn(wk), "On Wednesday at 19:00 dinner with the neighbours.")


def test_it_may_be_left_out(wk):
    made = theirs(wk.conn, "order the cake", **TO_DO)
    item(wk.conn, "dentist", at="14:30")
    write(wk, turn(wk), "The dentist is on Wednesday at 14:30.", left_out=(f"d{made}@2027-01-13",))


@pytest.mark.parametrize(
    "text",
    [
        "Wednesday: the cake is on {who1}a.",
        "{who2} orders the cake.",
        "{who} orders the cake.",
        "{Who1} orders the cake.",
        "who1 orders the cake.",
        "{who1}-s cake.",
        "{who1}{who1} orders the cake.",
    ],
)
def test_a_name_s_place_is_written_as_it_stands(wk, text):
    theirs(wk.conn, "order the cake", **TO_DO)
    summary = turn(wk)
    for _ in range(2):
        with pytest.raises(WeekRefused, match="exactly as it stands"):
            write(wk, summary, text)


def test_who_has_no_place_to_write_is_told_to_write_none(wk):
    item(wk.conn, "dentist", at="14:30")
    with pytest.raises(WeekRefused, match="so write none"):
        write(wk, turn(wk), "On Wednesday at 14:30 {who1} goes to the dentist.")


def test_two_others_have_a_place_each(wk):
    wk.members = {**wk.members, "third": wk.members["member"]}
    wk.conn.execute("INSERT INTO member(person_id, telegram_id, name, role) VALUES ('third', 333, 'Third', 'member')")
    remind(wk.conn, item(wk.conn, "order the cake", **TO_DO), "10:00", recipients=("third", "member"))
    summary = turn(wk)
    assert "| {who1} and {who2} do this |" in wk.turn_text(summary)
    write(wk, summary, "{who1} and {who2} order the cake on Wednesday.")
    wk.send_pending()
    assert sent(wk) == ["Member and Third order the cake on Wednesday."]


def test_a_long_appointment_is_cut_before_the_name(wk):
    theirs(wk.conn, "haircut " + "d" * 700, at="15:00")
    wk.queue_day("2027-01-11")
    wk.send_pending()  # no turn ran
    assert "d… (Member)" in sent(wk)[0]


def test_core_s_own_text_has_no_errand_of_another_and_says_whose_the_rest_is(core_db):
    week = make_week(core_db, when_empty=False)
    bill(week.conn)
    theirs(week.conn, "order the cake", kind="task", day="2027-01-13", todo=True)
    theirs(week.conn, "haircut", at="15:00")
    remind(week.conn, item(week.conn, "buy eye drops", kind="task", day="2027-01-13", todo=True), "09:00")
    week.queue_day("2027-01-11")
    week.send_pending()  # no turn ran
    owners, members = sent(week)
    assert ("internet" in owners, "buy eye drops" in owners, "cake" in owners, "Owner" in owners) == (
        True, True, False, False,
    )  # fmt: skip
    assert "15:00 · haircut (Member)" in owners
    assert "15:00 · haircut\n" in members + "\n"
    assert "internet (Owner)" in members
    assert "cake" in members
    assert "drops" not in members


def test_who_wants_to_hear_of_an_empty_week_hears_that_when_only_another_has_an_errand(wk):
    theirs(wk.conn, "order the cake", kind="task", day="2027-01-13", todo=True)
    wk.queue_day("2027-01-11")
    wk.send_pending()
    assert sent(wk)[0] == wk.locale.text("week_empty")


def test_a_later_turn_reads_no_name_either(wk):
    theirs(wk.conn, "haircut", at="15:00")
    write(wk, turn(wk), "{who1} has a haircut on Wednesday at 15:00.")
    wk.send_pending()
    wk.conn.execute("UPDATE outbound SET state = 'CONFIRMED', telegram_message_id = 77")
    created = datetime.fromisoformat(wk.conn.execute("SELECT created_at FROM outbound").fetchone()[0]).timestamp()
    block = Recent(wk.conn, ZONE, clock=lambda: created + 60).block(OWNER)
    assert "another member has a haircut on Wednesday at 15:00." in block
    [link], _ = ReplyChain(wk.conn, None, {})._klepa(OWNER, 77)
    assert link.text == "another member has a haircut on Wednesday at 15:00."


def test_what_the_chat_asks_for_and_what_the_rounds_read_is_as_it_was(wk):
    theirs(wk.conn, "order the cake", **TO_DO)
    for more in ({"asked": True}, {"for_all": True}):
        [only] = wk.items("owner", MONDAY, SUNDAY, left=False, **more)
        assert (only.others, only.weight) == ((), "must")
    [listed] = wk.items("owner", MONDAY, SUNDAY, left=True)
    assert "others" not in listed.as_data()


def test_a_month_says_it_too(core_db):
    week = make_week(core_db, clock=nine("2027-04-01"))
    theirs(week.conn, "order the cake", kind="due", day="2027-04-11", todo=True)
    theirs(week.conn, "gym", day="2027-04-12", rule={"kind": "weekly", "weekdays": [0]})
    found = lines_of(week, "2027-04-01")
    assert found["order the cake"] == "free | due | Sunday 2027-04-11 | {who1} does this"
    assert "| only {who1} is reminded" in found["gym"]
