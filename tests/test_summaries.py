"""Bills PR 3: the month and week summaries list what awaits the person, built from items: events at their times,
what is due by its day, bills by their open periods, what is left over, a frequent item once, and the open to-dos,
each with its weight (#1209). Never a reminder, never a reminder's time (design §5.3, R2.7, R3.2, R4.6; #585,
#598)."""

import json
from datetime import date, datetime, time

import pytest

from klepa_core import matters, periods
from klepa_core.recurrence import Rule
from test_reader import box  # noqa: F401  (fixtures)
from test_week import AT_NINE, MONDAY, make_week, tbox  # noqa: F401  (fixtures)

SUNDAY = date(2027, 1, 17)


@pytest.fixture
def wk(core_db):
    return make_week(core_db)


def item(conn, text, *, kind="event", day="2027-01-13", at=None, rule=None, todo=False, space="shared",
         creator="owner", end=None, nudge=0, matter=None, source="person"):  # fmt: skip
    made = matters.new_item(conn, space_id=space, created_by=creator, text=text,
                            on_date=None if day is None else date.fromisoformat(day),
                            rule=None if rule is None else Rule.parse(rule), todo=todo, kind=kind, now=AT_NINE,
                            source=source)  # fmt: skip
    matters.update_item(conn, made, AT_NINE, at_time=at, end_date=end, nudge=nudge, matter_id=matter)
    return made


def remind(conn, made, at, *, recipients=("owner",)):
    conn.execute(
        "INSERT INTO reminder(space_id, created_by, recipients, text, rule, start_date, at_time, exact, night_ok, "
        "state, created_at, fired_until, next_due, until_done, item_id) "
        "VALUES ('shared', 'owner', ?, 'x', ?, '2027-01-01', ?, 0, 0, 'active', 1, 1, 1, 0, ?)",
        (json.dumps(list(recipients)), Rule("daily").to_json(), at, made),
    )


def week_of(wk, person="owner", *, left=True):
    return [(each.id, each.kind, each.time) for each in wk.items(person, MONDAY, SUNDAY, left=left)]


def test_an_event_shows_on_its_day_with_its_time(wk):
    made = item(wk.conn, "dentist", at="14:30")
    assert week_of(wk) == [(f"e{made}@2027-01-13", "event", "14:30")]


def test_a_due_item_shows_without_a_time(wk):
    made = item(wk.conn, "renew the permit", kind="due", at="10:30", todo=True)
    assert week_of(wk) == [(f"d{made}@2027-01-13", "due", None)]


def test_a_done_occurrence_never_shows(wk):
    made = item(wk.conn, "dog's pill", rule={"kind": "weeks", "every": 1}, day="2027-01-06")
    matters.close(wk.conn, made, "2027-01-13", "owner", AT_NINE)
    assert week_of(wk) == []


def test_a_paid_bill_period_never_shows_and_an_unpaid_one_is_left_over_without_a_cut(wk):
    bill = item(wk.conn, "pay rent", kind="due", day="2026-11-14", rule={"kind": "monthly", "day": 14}, todo=True,
                nudge=1, source="document")  # fmt: skip
    old = periods.add_row(wk.conn, bill, date(2026, 12, 1), date(2026, 12, 1), "December", "filing", AT_NINE)
    paid = periods.add_row(wk.conn, bill, date(2026, 11, 14), date(2026, 11, 14), "November", "filing", AT_NINE)
    wk.conn.execute("UPDATE due_period SET state = 'done' WHERE id = ?", (paid,))
    now = periods.add_row(wk.conn, bill, date(2027, 1, 14), date(2027, 1, 14), "January", "filing", AT_NINE)
    assert week_of(wk) == [(f"p{now}", "due", None), (f"lp{old}", "left", None)]
    texts = [each.text for each in wk.items("owner", MONDAY, SUNDAY, left=True)]
    assert all("November" not in text for text in texts)


def test_a_todo_left_over_only_within_14_days_once_per_item(wk):
    recent = item(wk.conn, "water the plants", kind="due", day="2026-12-28", rule={"kind": "weeks", "every": 1},
                  todo=True)  # fmt: skip
    item(wk.conn, "call the bank", kind="due", day="2026-12-20", todo=True)  # 22 days ago: past the cut
    assert week_of(wk) == [(f"d{recent}@2027-01-11", "due", None), (f"l{recent}@2027-01-04", "left", None)]


def test_a_daily_course_shows_once_with_its_reminders_times_and_its_end(wk):
    course = item(wk.conn, "acyclovir", day="2027-01-09", rule={"kind": "daily"}, end="2027-01-14")
    for at in ("23:00", "07:00", "15:00", "11:00", "19:00"):
        remind(wk.conn, course, at)
    [only] = wk.items("owner", MONDAY, SUNDAY, left=True)
    assert (only.id, only.kind, only.until, only.times) == (
        f"f{course}", "often", date(2027, 1, 14), ("07:00", "11:00", "15:00", "19:00", "23:00"))  # fmt: skip
    assert only.daily


def test_a_course_that_ended_before_the_week_is_not_shown(wk):
    item(wk.conn, "acyclovir", day="2027-01-01", rule={"kind": "daily"}, end="2027-01-08")
    assert week_of(wk) == []


def test_a_daily_task_goes_to_the_open_line_once(wk):
    made = item(wk.conn, "stretch", kind="task", day="2027-01-01", rule={"kind": "daily"}, todo=True)
    assert week_of(wk) == [(f"o{made}", "open", None)]


def test_an_undated_todo_is_open(wk):
    made = item(wk.conn, "find a vet", kind="due", day=None, todo=True)
    assert week_of(wk) == [(f"o{made}", "open", None)]


def test_another_members_personal_item_never_shows(wk):
    item(wk.conn, "her own visit", space="personal:member", creator="member")
    assert week_of(wk, "owner") == []
    assert len(week_of(wk, "member")) == 1


def test_a_household_bill_shows_to_both_members(wk):
    bill = item(wk.conn, "pay heating", kind="due", day="2026-12-14", rule={"kind": "monthly", "day": 14},
                todo=True, nudge=1, source="document")  # fmt: skip
    row = periods.add_row(wk.conn, bill, date(2027, 1, 14), date(2027, 1, 14), None, "filing", AT_NINE)
    assert week_of(wk, "owner") == week_of(wk, "member") == [(f"p{row}", "due", None)]


def test_an_item_kept_out_of_summaries_never_shows(wk):
    made = item(wk.conn, "gym")
    remind(wk.conn, made, "18:00")
    wk.conn.execute("UPDATE item SET in_summary = 0")
    assert week_of(wk) == []


def test_asked_what_is_on_a_thing_kept_out_of_the_summaries_is_told_but_no_message_of_core_s(wk):
    """#1209: "not in my summary" is no "do not tell me when I ask"; what Core sent about a thing there is no thing."""
    made = item(wk.conn, "gym")
    item(wk.conn, "the trip, once more", kind="task")
    wk.conn.execute("UPDATE item SET in_summary = 0")
    assert [each.id for each in wk.items("owner", MONDAY, SUNDAY, left=False, asked=True)] == [f"e{made}@2027-01-13"]


# ---- a one-time errand with a day (#1209, from real use: "remind me on the 28th to buy X") --------------------------


ONCE = {"kind": "once"}


@pytest.mark.parametrize("rule", [None, ONCE])
def test_a_one_time_task_stands_on_its_day_and_is_free(wk, rule):
    made = item(wk.conn, "buy the cough syrup", kind="task", at="10:00", rule=rule, todo=True)
    [only] = wk.items("owner", MONDAY, SUNDAY, left=True)
    assert (only.id, only.kind, only.day, only.time) == (f"d{made}@2027-01-13", "due", date(2027, 1, 13), None)
    assert (only.weight, only.say_day, only.note) == ("free", None, "one time, on its day")


def test_a_one_time_task_of_another_week_is_not_in_this_one(wk):
    item(wk.conn, "buy the cough syrup", kind="task", day="2027-01-20", rule=ONCE, todo=True)
    assert week_of(wk) == []


def test_a_one_time_task_not_done_is_left_over_and_free(wk):
    made = item(wk.conn, "buy the cough syrup", kind="task", day="2027-01-08", rule=ONCE, todo=True)
    [only] = wk.items("owner", MONDAY, SUNDAY, left=True)
    assert (only.id, only.weight, only.note) == (f"l{made}@2027-01-08", "free", "one time, not done on its day")


@pytest.mark.parametrize(("day", "left"), [("2026-12-20", True), ("2027-01-08", False)])
def test_a_one_time_task_long_past_or_asked_for_is_open_like_any_to_do(wk, day, left):
    """No list may lose what is still to be done: past the 14 days, or in an answer, which has nothing left over."""
    made = item(wk.conn, "buy the cough syrup", kind="task", day=day, rule=ONCE, todo=True)
    assert week_of(wk, left=left) == [(f"o{made}", "open", None)]
    matters.close(wk.conn, made, day, "owner", AT_NINE)
    assert week_of(wk, left=left) == []


def test_one_only_told_once_is_not_left_over(wk):
    item(wk.conn, "the bins go out", kind="task", day="2027-01-08", rule=ONCE)
    assert week_of(wk) == []


@pytest.mark.parametrize("day", ["2027-01-13", "2027-01-08"])
def test_when_no_text_comes_a_one_time_errand_is_in_core_s_template(wk, day):
    """Which of them matter only the writer can tell; without one it is better told than lost."""
    item(wk.conn, "buy the cough syrup", kind="task", day=day, rule=ONCE, todo=True)
    wk.queue_day(MONDAY.isoformat())
    row = wk.conn.execute("SELECT * FROM week_summary WHERE person_id = 'owner'").fetchone()
    assert "buy the cough syrup" in row["template"]
    assert "buy the cough syrup" in wk._plain(row, "skip_empty")


def test_a_weekly_thing_that_ends_later_says_no_end(wk):
    item(wk.conn, "gym", day="2027-01-06", rule={"kind": "weekly", "weekdays": [2]}, end="2027-04-28")
    [only] = wk.items("owner", MONDAY, SUNDAY, left=True)
    assert (only.weight, only.until) == ("free", None)


@pytest.mark.parametrize(("period", "key"), [("week", "week_empty"), ("month", "month_empty")])
def test_an_empty_period_is_said_in_its_own_words(wk, period, key):
    wk.conn.execute(
        "INSERT INTO week_summary(person_id, period, week_start, items, template, state, queued_at) "
        "VALUES ('owner', ?, '2027-02-01', '[]', '', 'failed', 1)",
        (period,),
    )
    row = wk.conn.execute("SELECT * FROM week_summary").fetchone()
    assert wk._plain(row, "on") == wk.locale.text(key)


def test_an_item_of_a_closed_matter_never_shows(wk):
    matter = matters.new_matter(wk.conn, space_id="shared", title="trip", notes="", created_by="owner", now=AT_NINE)
    item(wk.conn, "flight", matter=matter)
    wk.conn.execute("UPDATE matter SET state = 'closed'")
    assert week_of(wk) == []


def test_no_reminder_time_reaches_the_items(wk):
    made = item(wk.conn, "renew the permit", kind="due", todo=True)
    remind(wk.conn, made, "10:30")
    wk.set_mode("member", "off")
    wk.queue_day("2027-01-11")
    summary = wk.conn.execute("SELECT id, template FROM week_summary").fetchone()
    assert "10:30" not in wk.turn_text(summary[0])
    assert "10:30" not in summary[1]


def test_the_template_caps_at_40_lines(wk):
    for n in range(60):
        item(wk.conn, f"visit {n}", at=f"{8 + n % 12:02d}:00")
    items = wk.items("owner", MONDAY, SUNDAY, left=False)
    lines = wk.template(items, MONDAY).splitlines()
    assert len(lines) <= 41
    shown = sum(1 for line in lines if "visit" in line)
    assert lines[-1] == wk.locale.text("summary_more").format(n=60 - shown)


def test_the_template_shows_often_first(wk):
    item(wk.conn, "acyclovir", day="2027-01-09", rule={"kind": "daily"}, end="2027-01-14")
    item(wk.conn, "dentist", at="14:30")
    lines = [line for line in wk.template(wk.items("owner", MONDAY, SUNDAY, left=True), MONDAY).splitlines()
             if line]  # fmt: skip
    assert lines[0] == wk.locale.text("week_head")
    assert lines[1].startswith(wk.locale.text("summary_every_day_until").format(end="14.01", text="acyclovir"))
    assert lines[-1] == "14:30 · dentist"


def test_the_week_tool_lists_no_reminder_time(tbox):  # noqa: F811
    from helpers import OWNER
    from test_tools import issue, signed

    made = item(tbox.conn, "renew the permit", kind="due", day="2027-01-16", todo=True)
    remind(tbox.conn, made, "10:30")
    issue(tbox.conn, OWNER, "talk-1")
    answer = tbox.call("week", signed("week", {}, "talk-1", "c1"))
    assert [each["id"] for each in answer["items"]] == [f"d{made}@2027-01-16"]
    assert "10:30" not in json.dumps(answer)
    assert answer["other_reminders"] == 1


# ---- the month (Task 3) ----------------------------------------------------------------------------------------------
def nine(day):
    from test_week import ZONE, Clock

    return Clock(datetime.combine(date.fromisoformat(day), time(9), tzinfo=ZONE).timestamp())


def rows_of(conn):
    return [
        tuple(row) for row in conn.execute("SELECT person_id, period, week_start, state FROM week_summary ORDER BY id")
    ]


def test_the_month_is_queued_on_the_first(core_db):
    week = make_week(core_db, clock=nine("2027-04-01"))
    item(week.conn, "Nexgard", day="2027-04-11")
    assert week.queue_day("2027-04-01") == 2
    assert rows_of(week.conn) == [
        ("owner", "month", "2027-04-01", "queued"),
        ("member", "month", "2027-04-01", "queued"),
    ]
    template = week.conn.execute("SELECT template FROM week_summary").fetchone()[0]
    assert template.splitlines()[0] == week.locale.text("month_head")
    assert "11.04 · Nexgard" in template


def test_a_monday_the_first_gets_the_month_only(core_db):
    week = make_week(core_db, clock=nine("2027-02-01"))
    assert week.queue_day("2027-02-01") == 2
    assert {row[1] for row in rows_of(week.conn)} == {"month"}


def test_a_monday_not_the_first_gets_the_week(core_db):
    week = make_week(core_db, clock=nine("2027-01-11"))
    assert week.queue_day("2027-01-11") == 2
    assert {row[1] for row in rows_of(week.conn)} == {"week"}


def test_a_month_missed_on_the_first_goes_on_the_second_once(core_db):
    week = make_week(core_db, clock=nine("2027-04-02"))
    assert week.queue_day("2027-04-02") == 2
    assert {row[2] for row in rows_of(week.conn)} == {"2027-04-01"}
    assert week.queue_day("2027-04-03") == 0


def test_a_skipped_empty_month_is_not_queued_again(core_db):
    week = make_week(core_db, clock=nine("2027-04-01"))
    week.set_mode("owner", "off")
    week.set_mode("member", "skip_empty")
    item(week.conn, "find a vet", kind="due", day=None, todo=True, creator="member", space="personal:member")
    assert week.queue_day("2027-04-01") == 0  # only an open line: empty
    assert rows_of(week.conn) == [("member", "month", "2027-04-01", "dropped")]
    assert week.queue_day("2027-04-02") == 0
    assert len(rows_of(week.conn)) == 1


def test_no_month_after_the_third(core_db):
    week = make_week(core_db, clock=nine("2027-04-04"))
    assert week.queue_day("2027-04-04") == 0
    assert rows_of(week.conn) == []


def test_an_unsent_month_is_dropped_after_the_third(core_db):
    clock = nine("2027-04-01")
    week = make_week(core_db, clock=clock)
    week.set_mode("member", "off")
    week.queue_day("2027-04-01")
    week.conn.execute("UPDATE week_summary SET state = 'failed'")
    clock.now = nine("2027-04-04").now
    assert week.send_pending() == 0
    assert rows_of(week.conn)[0][3] == "dropped"


def test_an_unsent_month_still_goes_on_the_third(core_db):
    clock = nine("2027-04-01")
    week = make_week(core_db, clock=clock)
    week.set_mode("member", "off")
    week.queue_day("2027-04-01")
    week.conn.execute("UPDATE week_summary SET state = 'failed'")
    clock.now = nine("2027-04-03").now
    assert week.send_pending() == 1


def test_the_month_template_on_a_monday_the_first_shows_its_first_week_by_day(core_db):
    week = make_week(core_db, clock=nine("2027-02-01"))
    item(week.conn, "dentist", day="2027-02-03", at="14:30")
    item(week.conn, "Nexgard", day="2027-02-20")
    items = week.items("owner", date(2027, 2, 1), date(2027, 2, 28), left=True)
    lines = week.template(items, date(2027, 2, 1), period="month").splitlines()
    weekdays = [name.strip() for name in week.locale.text("week_weekdays").split(",")]
    assert f"{weekdays[2]}, 03.02" in lines
    assert "14:30 · dentist" in lines
    assert "20.02 · Nexgard" in lines


def test_the_month_turn_text_names_the_month(core_db):
    week = make_week(core_db, clock=nine("2027-04-02"))
    week.set_mode("member", "off")
    week.queue_day("2027-04-02")
    summary = week.conn.execute("SELECT id FROM week_summary").fetchone()[0]
    head = week.turn_text(summary).splitlines()[0]
    assert "The month of" in head
    assert "2027-04-01 to 2027-04-30" in head
    assert "Sent late, on 2027-04-02" in head


# ---- the final review's fixes ----------------------------------------------------------------------------------------
def test_a_todo_whose_latest_time_was_done_is_not_left_over(wk):
    made = item(wk.conn, "water the plants", kind="due", day="2026-12-28", rule={"kind": "weeks", "every": 1},
                todo=True)  # fmt: skip
    matters.close(wk.conn, made, "2027-01-04", "owner", AT_NINE)  # 28.12 missed, 04.01 done
    assert [each[1] for each in week_of(wk)] == ["due"]


def test_a_span_that_began_before_the_period_shows_on_its_first_day_in_it_with_its_end(wk):
    trip = item(wk.conn, "trip", day="2027-01-08", end="2027-01-15")
    [only] = wk.items("owner", MONDAY, SUNDAY, left=True)
    assert (only.id, only.day, only.until) == (f"e{trip}@2027-01-11", MONDAY, date(2027, 1, 15))
    assert "trip — 15.01" in wk.template([only], MONDAY)
    item(wk.conn, "old trip", day="2027-01-01", end="2027-01-10")
    assert len(wk.items("owner", MONDAY, SUNDAY, left=True)) == 1


def test_a_late_month_and_a_week_on_one_morning_send_only_the_month(core_db):
    week = make_week(core_db, clock=nine("2027-08-02"))  # the 1st was a Sunday, the Mac asleep
    assert week.queue_day("2027-08-02") == 2
    assert {row[1] for row in rows_of(week.conn)} == {"month"}


def test_one_broken_rule_leaves_the_rest_of_the_summary(wk):
    broken = item(wk.conn, "broken", rule={"kind": "weeks", "every": 1})
    wk.conn.execute('UPDATE item SET rule = \'{"kind": "nonsense"}\' WHERE id = ?', (broken,))
    made = item(wk.conn, "dentist", at="14:30")
    assert week_of(wk) == [(f"e{made}@2027-01-13", "event", "14:30")]


def test_a_task_past_its_end_is_not_open(wk):
    item(wk.conn, "stretch", kind="task", day="2026-12-01", rule={"kind": "daily"}, todo=True, end="2027-01-05")
    assert week_of(wk) == []


def test_the_rest_of_a_month_stands_apart_from_its_first_week(core_db):
    week = make_week(core_db, clock=nine("2027-02-01"))
    item(week.conn, "dentist", day="2027-02-03", at="14:30")
    item(week.conn, "Nexgard", day="2027-02-20")
    lines = week.template(week.items("owner", date(2027, 2, 1), date(2027, 2, 28), left=True),
                          date(2027, 2, 1), period="month").splitlines()  # fmt: skip
    assert lines[lines.index("20.02 · Nexgard") - 1] == ""
    week2 = make_week(core_db, clock=nine("2027-04-01"))
    item(week2.conn, "vet", day="2027-04-11")
    lines = week2.template(week2.items("owner", date(2027, 4, 1), date(2027, 4, 30), left=True),
                           date(2027, 4, 1), period="month").splitlines()  # fmt: skip
    assert lines[1] == ""


def test_a_month_on_time_on_sunday_leaves_mondays_week(core_db):
    clock = nine("2027-08-01")
    week = make_week(core_db, clock=clock)
    assert week.queue_day("2027-08-01") == 2
    clock.now = nine("2027-08-02").now - 20  # the next morning, a little earlier than 24 hours on
    assert week.queue_day("2027-08-02") == 2
    assert sorted(row[1] for row in rows_of(week.conn)) == ["month", "month", "week", "week"]


def test_a_due_span_that_ended_unfinished_is_left_over(wk):
    made = item(wk.conn, "fill in the forms", kind="due", day="2027-01-05", end="2027-01-08", todo=True)
    assert week_of(wk) == [(f"l{made}@2027-01-08", "left", None)]


# ---- a weekly item in a month (#608) ---------------------------------------------------------------------------------
def test_a_weekly_item_is_once_at_the_top_of_a_month(core_db):
    week = make_week(core_db, clock=nine("2027-04-01"))
    made = item(week.conn, "protein shake", day="2027-03-01", rule={"kind": "weekly", "weekdays": [0]}, at="16:30")
    assert week.queue_day("2027-04-01") == 2
    [summary] = week.conn.execute("SELECT id FROM week_summary WHERE person_id = 'owner'").fetchone()
    [only] = week.summary_items(summary)
    assert (only.id, only.kind, only.weekdays, only.times, only.daily) == (f"f{made}", "often", (0,), ("16:30",), False)
    assert f"- f{made} | free | often | every week on Monday | at 16:30 | protein shake" in week.turn_text(summary)


def test_a_one_day_weekly_item_stays_by_its_day_in_a_week(wk):
    made = item(wk.conn, "protein shake", day="2027-01-04", rule={"kind": "weekly", "weekdays": [2]}, at="16:30")
    assert week_of(wk) == [(f"e{made}@2027-01-13", "event", "16:30")]


def test_a_weekly_item_on_two_days_names_its_days_in_a_week(wk):
    item(wk.conn, "gym", day="2027-01-04", rule={"kind": "weekly", "weekdays": [4, 0]}, at="18:00", end="2027-01-17")
    [only] = wk.items("owner", MONDAY, SUNDAY, left=True)
    assert only.weekdays == (0, 4)
    names = [name.strip().lower() for name in wk.locale.text("week_weekdays").split(",")]
    assert wk.template([only], MONDAY).splitlines()[2].endswith(f" — {names[0]}, {names[4]} 18:00")


def test_a_weeks_rule_in_a_month_names_its_own_day_not_a_stray_weekday(core_db):
    week = make_week(core_db, clock=nine("2027-04-01"))
    item(week.conn, "pool", day="2027-03-01", rule={"kind": "weeks", "every": 1, "weekdays": [2]}, at="10:00")
    [only] = week.items("owner", date(2027, 4, 1), date(2027, 4, 30), left=True, month=True)
    assert only.weekdays == (0,)  # 2027-03-01 is a Monday: a weeks rule steps 7 days from its start


def test_every_seven_days_is_weekly_in_a_month(core_db):
    week = make_week(core_db, clock=nine("2027-04-01"))
    item(week.conn, "pool", day="2027-03-03", rule={"kind": "days", "every": 7}, at="10:00")
    [only] = week.items("owner", date(2027, 4, 1), date(2027, 4, 30), left=True, month=True)
    assert (only.kind, only.weekdays) == ("often", (2,))


def test_a_weekly_todo_missed_is_still_left_over_in_a_month(core_db):
    week = make_week(core_db, clock=nine("2027-04-01"))
    made = item(week.conn, "water the plants", kind="due", day="2027-03-01", rule={"kind": "weekly", "weekdays": [0]},
                todo=True)  # fmt: skip
    found = [(each.id, each.kind) for each in week.items("owner", date(2027, 4, 1), date(2027, 4, 30), left=True,
                                                          month=True)]  # fmt: skip
    assert found == [(f"f{made}", "often"), (f"l{made}@2027-03-29", "left")]


def test_a_weekly_items_days_are_stored_by_name():
    from klepa_core.week import WeekItem

    made = WeekItem("f1", "often", date(2027, 4, 5), None, "gym", weekdays=(0, 4))
    assert made.as_data()["weekdays"] == ["Monday", "Friday"]
    assert WeekItem.from_data(made.as_data()) == made


def test_an_often_todo_adds_no_left_over_line_in_a_week(wk):
    made = item(wk.conn, "feed the fish", kind="due", day="2026-12-20", rule={"kind": "days", "every": 3}, todo=True)
    assert [(each.id, each.kind) for each in wk.items("owner", MONDAY, SUNDAY, left=True)] == [(f"f{made}", "often")]


# ---- the review's minors (#605) ----


def test_a_month_sent_late_says_so_in_the_template(core_db):
    week = make_week(core_db, clock=nine("2027-02-02"))
    item(week.conn, "dentist", day="2027-02-10")
    week.queue_day("2027-02-02")
    template = week.conn.execute("SELECT template FROM week_summary WHERE person_id = 'owner'").fetchone()[0]
    assert template.splitlines()[0] == week.locale.text("month_head_late")


def test_the_cap_never_ends_on_a_heading(wk):
    for number in range(35):
        item(wk.conn, f"visit {number}", day="2027-01-12")
    item(wk.conn, "dentist", day="2027-01-13")  # its heading would be the 40th line
    items = wk.items("owner", MONDAY, SUNDAY, left=True)
    lines = wk.template(items, MONDAY).splitlines()
    assert lines[-1] == wk.locale.text("summary_more").format(n=1)
    assert lines[-2] == "visit 34"


def test_a_long_template_is_cut_by_whole_lines(wk):
    for number in range(20):
        item(wk.conn, f"{number} " + "x" * 400, day="2027-01-12")
    text = wk.template(wk.items("owner", MONDAY, SUNDAY, left=True), MONDAY)
    lines = text.splitlines()
    assert len(text) <= 4000
    assert all(len(line) > 400 for line in lines[3:-1])
    assert lines[-1] == wk.locale.text("summary_more").format(n=20 - len(lines[3:-1]))


def test_a_weekly_rule_on_all_seven_days_is_every_day(wk):
    item(wk.conn, "walk the dog", day="2027-01-11", rule={"kind": "weekly", "weekdays": [0, 1, 2, 3, 4, 5, 6]})
    [only] = wk.items("owner", MONDAY, SUNDAY, left=True)
    assert (only.daily, only.weekdays) == (True, ())


def test_a_frequent_item_with_an_end_names_it(wk):
    item(wk.conn, "drops", day="2027-01-11", rule={"kind": "days", "every": 2}, end="2027-01-20")
    [only] = wk.items("owner", MONDAY, SUNDAY, left=True)
    expected = wk.locale.text("summary_often_until").format(end="20.01", text="drops")
    assert expected in wk.template([only], MONDAY)


def test_items_of_one_moment_stand_in_the_order_they_were_made(wk):
    for number in range(11):
        item(wk.conn, f"visit {number}")
    assert [each.text for each in wk.items("owner", MONDAY, SUNDAY, left=True)] == [f"visit {n}" for n in range(11)]


def test_one_very_long_thing_leaves_room_for_the_others(wk):
    item(wk.conn, "x" * 4100, day="2027-01-11")
    item(wk.conn, "dentist", day="2027-01-13")
    text = wk.template(wk.items("owner", MONDAY, SUNDAY, left=True), MONDAY)
    assert "dentist" in text
    assert "xxx" in text


# ---- #1209: a repeat names its rhythm and its days, and asked for the week it stands on them -------------------------
EVERY_THREE = {"kind": "days", "every": 3}
EVERY_TWO = {"kind": "days", "every": 2}


def told(week, day):
    """The things the owner's summary queued that day gives its writer."""
    week.queue_day(day)
    summary = week.conn.execute("SELECT id FROM week_summary WHERE person_id = 'owner'").fetchone()[0]
    return [line for line in week.turn_text(summary).splitlines() if line.startswith("- ")]


def asked(week, start=MONDAY):
    """What "what is on this week?" gives, asked on that day."""
    return [(each.id, each.time) for each in week.items("owner", start, SUNDAY, left=False, by_day=True)]


def test_every_few_days_gives_the_writer_its_rhythm_and_this_weeks_days(wk):
    made = item(wk.conn, "water the ferns", day="2026-12-30", rule=EVERY_THREE, at="10:30")
    assert told(wk, "2027-01-11") == [
        f"- f{made} | free | often | every 3 days | this week: Monday 2027-01-11, Thursday 2027-01-14, "
        "Sunday 2027-01-17 | at 10:30 | water the ferns"
    ]


def test_a_month_gives_the_rhythm_and_the_next_day_alone(core_db):
    week = make_week(core_db, clock=nine("2027-04-01"))
    made = item(week.conn, "water the ferns", day="2027-03-01", rule=EVERY_THREE, at="10:30")
    assert told(week, "2027-04-01") == [
        f"- f{made} | free | often | every 3 days | next on Saturday 2027-04-03 | at 10:30 | water the ferns"
    ]
    [only] = week.items("owner", date(2027, 4, 1), date(2027, 4, 30), left=True, month=True)
    assert only.days == (date(2027, 4, 3),)


def test_a_month_sent_late_names_no_day_that_is_past(core_db):
    week = make_week(core_db, clock=nine("2027-04-03"))
    item(week.conn, "water the ferns", day="2027-04-01", rule=EVERY_THREE)
    assert "| next on Sunday 2027-04-04 |" in told(week, "2027-04-03")[0]


def test_a_repeat_that_begins_or_ends_within_the_week_names_the_days_that_come(wk):
    item(wk.conn, "gym", day="2027-01-13", rule={"kind": "weekly", "weekdays": [0, 2, 4]}, at="18:00")
    item(wk.conn, "choir", day="2027-01-04", rule={"kind": "weekly", "weekdays": [0, 4]}, end="2027-01-13")
    item(wk.conn, "syrup", day="2027-01-05", rule={"kind": "daily"}, end="2027-01-13")
    item(wk.conn, "walk the dog", day="2027-01-01", rule={"kind": "daily"})
    by_text = {line.rsplit(" | ", 1)[1]: line for line in told(wk, "2027-01-11")}
    assert (
        "| every week on Monday, Wednesday, Friday | this week: Wednesday 2027-01-13, Friday 2027-01-15 |"
        in (by_text["gym"])
    )
    assert (
        "| every week on Monday, Friday | this week: Monday 2027-01-11 | until Wednesday 2027-01-13 |"
        in by_text["choir"]
    )
    assert (
        "| every day | this week: Monday 2027-01-11, Tuesday 2027-01-12, Wednesday 2027-01-13 | until"
        in (by_text["syrup"])
    )
    assert "| every day | walk the dog" in by_text["walk the dog"]


def test_what_has_not_begun_says_in_a_month_when_it_begins(core_db):
    week = make_week(core_db, clock=nine("2027-04-01"))
    item(week.conn, "gym", day="2027-04-12", rule={"kind": "weekly", "weekdays": [0]}, at="18:00")
    assert "| every week on Monday | begins on Monday 2027-04-12 | at 18:00 |" in told(week, "2027-04-01")[0]


def came(conn, made, day, *, state="sent", reminder="active"):
    """A reminder of the thing had its time for that day."""
    remind(conn, made, "18:00")
    [number] = conn.execute("SELECT MAX(id) FROM reminder").fetchone()
    conn.execute("UPDATE reminder SET state = ? WHERE id = ?", (reminder, number))
    conn.execute(
        "INSERT INTO reminder_firing(reminder_id, version, occurrence, due_at, state, created_at, item_occurrence) "
        "VALUES (?, 1, ?, 1, ?, 1, ?)",
        (number, day, state, day),
    )


def was_reminded_of(conn, made, day):
    came(conn, made, day)


def was_reminded_of_by_one_taken_off_since(conn, made, day):
    came(conn, made, day, reminder="cancelled")


def had_a_time_the_mac_slept_through(conn, made, day):
    came(conn, made, day, state="missed")


def was_done(conn, made, day):
    matters.close(conn, made, day, "owner", AT_NINE)


BEFORE = [was_reminded_of, was_reminded_of_by_one_taken_off_since, had_a_time_the_mac_slept_through, was_done]


@pytest.mark.parametrize("history", BEFORE)
def test_a_habit_only_put_off_does_not_begin_in_a_month(core_db, history):
    """#1280: three old habits, each put off by a week, were told as if they began."""
    week = make_week(core_db, clock=nine("2027-04-01"))
    made = item(week.conn, "gym", day="2027-03-29", rule={"kind": "weekly", "weekdays": [0]})
    history(week.conn, made, "2027-03-29")
    matters.update_item(week.conn, made, AT_NINE, on_date="2027-04-12")
    [line] = told(week, "2027-04-01")
    assert line.startswith(f"- f{made} | free | often | every week on Monday | next on Monday 2027-04-12 | ")
    assert "begin" not in line


@pytest.mark.parametrize("history", BEFORE)
def test_a_habit_only_put_off_does_not_begin_in_a_week(wk, history):
    weekly = item(wk.conn, "swimming", day="2027-01-06", rule=WEEKLY, at="17:00")
    often = item(wk.conn, "gym", day="2027-01-04", rule={"kind": "weekly", "weekdays": [0, 2, 4]})
    history(wk.conn, weekly, "2027-01-06")
    history(wk.conn, often, "2027-01-08")
    matters.update_item(wk.conn, weekly, AT_NINE, on_date="2027-01-13")
    matters.update_item(wk.conn, often, AT_NINE, on_date="2027-01-13")
    found = lines_of(wk)
    assert found["swimming"] == "free | event | Wednesday 2027-01-13 | 17:00 | every week"
    assert "| this week: Wednesday 2027-01-13, Friday 2027-01-15" in found["gym"]
    assert "begin" not in found["gym"]


def test_a_new_habit_begins_though_another_was_there_before_and_its_own_first_day_is_marked(core_db):
    week = make_week(core_db, clock=nine("2027-04-01"))
    monday = {"kind": "weekly", "weekdays": [0]}
    old = item(week.conn, "gym", day="2027-03-29", rule=monday)
    new = item(week.conn, "choir", day="2027-04-12", rule=monday)
    came(week.conn, old, "2027-03-29")
    came(week.conn, new, "2027-04-12")
    was_done(week.conn, old, "2027-03-29")
    was_done(week.conn, item(week.conn, "pills", day="2027-04-10", rule={"kind": "daily"}), "2027-04-10")
    found = lines_of(week, "2027-04-01")
    assert "| begins on Monday 2027-04-12" in found["choir"]
    assert "| begins on Sunday 2027-04-11" in found["pills"]


@pytest.mark.parametrize("history", [was_reminded_of, was_done])
@pytest.mark.parametrize(("last", "word"), [("2027-03-12", "next"), ("2027-03-11", "begins")])
def test_what_stood_still_for_over_a_month_begins_anew(core_db, history, last, word):
    """A course after the summer is news again."""
    week = make_week(core_db, clock=nine("2027-04-01"))
    made = item(week.conn, "choir", day="2027-04-12", rule={"kind": "weekly", "weekdays": [0]})
    history(week.conn, made, last)
    assert f"| {word} on Monday 2027-04-12" in lines_of(week, "2027-04-01")["choir"]


def test_a_habit_put_off_that_ends_in_the_month_still_says_its_end(core_db):
    week = make_week(core_db, clock=nine("2027-04-01"))
    made = item(week.conn, "gym", day="2027-04-12", rule={"kind": "weekly", "weekdays": [0]}, end="2027-04-26")
    came(week.conn, made, "2027-03-29")
    assert lines_of(week, "2027-04-01")["gym"].startswith(
        "free | often | every week on Monday | next on Monday 2027-04-12 | until Monday 2027-04-26"
    )


def test_what_the_chat_asks_for_still_has_the_day_a_habit_goes_on(core_db):
    week = make_week(core_db, clock=nine("2027-04-01"))
    made = item(week.conn, "gym", day="2027-04-12", rule={"kind": "weekly", "weekdays": [0]})
    came(week.conn, made, "2027-03-29")
    [only] = week.items("owner", date(2027, 4, 1), date(2027, 4, 30), left=True, month=True)
    assert only.as_data()["days"] == ["2027-04-12"]
    assert "before" not in only.as_data()


def test_a_month_sent_late_does_not_say_that_what_has_begun_begins(core_db):
    week = make_week(core_db, clock=nine("2027-04-03"))
    made = item(week.conn, "pills", day="2027-04-02", rule={"kind": "daily"})
    assert told(week, "2027-04-03") == [f"- f{made} | free | often | every day | pills"]


@pytest.mark.parametrize("by_day", [False, True])
@pytest.mark.parametrize(
    ("rule", "done"),
    [
        (EVERY_THREE, (11, 14, 17)),
        ({"kind": "weekly", "weekdays": [0, 2]}, (11, 13)),
        ({"kind": "daily"}, range(11, 18)),
    ],
)
def test_a_day_done_is_not_told_and_with_none_left_nothing_is(wk, rule, done, by_day):
    made = item(wk.conn, "water the ferns", day="2027-01-11", rule=rule, todo=True)
    for day in done[:-1]:
        matters.close(wk.conn, made, f"2027-01-{day}", "owner", AT_NINE)
    [only] = wk.items("owner", MONDAY, SUNDAY, left=True, by_day=by_day)
    assert only.day == date(2027, 1, done[-1])
    matters.close(wk.conn, made, f"2027-01-{done[-1]}", "owner", AT_NINE)
    assert wk.items("owner", MONDAY, SUNDAY, left=True, by_day=by_day) == []


def test_asked_for_the_week_a_repeat_on_three_days_stands_on_each_of_them(wk):
    """The owner's syrup: every day until Wednesday, told at the top, was thought to be missing."""
    course = item(wk.conn, "syrup", day="2027-01-05", rule={"kind": "daily"}, end="2027-01-13")
    ferns = item(wk.conn, "water the ferns", day="2026-12-30", rule=EVERY_THREE, at="10:30", todo=True, kind="due")
    dentist = item(wk.conn, "dentist", day="2027-01-11", at="09:15")
    for at in ("20:00", "09:00"):
        remind(wk.conn, course, at)
    assert asked(wk) == [
        (f"e{course}@2027-01-11", "09:00"),
        (f"e{dentist}@2027-01-11", "09:15"),
        (f"e{ferns}@2027-01-11", "10:30"),
        (f"e{course}@2027-01-12", "09:00"),
        (f"e{course}@2027-01-13", "09:00"),
        (f"e{ferns}@2027-01-14", "10:30"),
        (f"e{ferns}@2027-01-17", "10:30"),
    ]
    first = wk.items("owner", MONDAY, SUNDAY, left=False, by_day=True)[0]
    assert (first.kind, first.times) == ("event", ("09:00", "20:00"))


def test_asked_for_the_week_what_comes_on_four_days_stands_once_and_names_them(wk):
    made = item(wk.conn, "water the ferns", day="2027-01-11", rule=EVERY_TWO)
    [only] = wk.items("owner", MONDAY, SUNDAY, left=False, by_day=True)
    assert (only.id, only.every, [day.day for day in only.days]) == (f"f{made}", 2, [11, 13, 15, 17])


def test_a_thing_keeps_its_place_to_the_end_of_the_week(core_db):
    """Asked on Friday: three days are left of what comes every day, and it is still told once."""
    week = make_week(core_db, clock=nine("2027-01-15"))
    dog = item(week.conn, "walk the dog", day="2027-01-01", rule={"kind": "daily"})
    ferns = item(week.conn, "water the ferns", day="2027-01-11", rule=EVERY_THREE)
    assert [ident for ident, _ in asked(week, date(2027, 1, 15))] == [f"f{dog}", f"e{ferns}@2027-01-17"]


@pytest.mark.parametrize("reminders", [("16:00",), ("16:00", "18:00")])
def test_a_repeat_stands_at_its_own_time_not_at_an_earlier_reminders(wk, reminders):
    made = item(wk.conn, "gym", day="2027-01-11", rule={"kind": "weekly", "weekdays": [0, 4]}, at="18:00")
    for at in reminders:
        remind(wk.conn, made, at)
    assert [at for _, at in asked(wk)] == ["18:00", "18:00"]


def test_a_reminder_of_the_day_before_gives_a_repeat_no_time(wk):
    made = item(wk.conn, "take out the bins", day="2027-01-11", rule={"kind": "weekly", "weekdays": [0, 4]})
    remind(wk.conn, made, "19:00")
    wk.conn.execute("UPDATE reminder SET days_before = 1")
    assert [at for _, at in asked(wk)] == [None, None]


def test_the_days_of_a_repeat_are_stored_and_read_again(wk):
    from klepa_core.week import WeekItem

    item(wk.conn, "water the ferns", day="2026-12-30", rule=EVERY_THREE)
    [only] = wk.items("owner", MONDAY, SUNDAY, left=True)
    data = only.as_data(stored=True)
    assert (data["every_days"], data["days"]) == (3, ["2027-01-11", "2027-01-14", "2027-01-17"])
    assert WeekItem.from_data(json.loads(json.dumps(data))) == only


def test_a_summary_queued_before_the_days_were_kept_says_no_vague_rhythm(wk):
    made = item(wk.conn, "water the ferns", day="2026-12-30", rule=EVERY_THREE)
    wk.queue_day("2027-01-11")
    summary, items = wk.conn.execute("SELECT id, items FROM week_summary WHERE person_id = 'owner'").fetchone()
    [data] = json.loads(items)
    del data["every_days"], data["days"]
    wk.conn.execute("UPDATE week_summary SET items = ? WHERE id = ?", (json.dumps([data]), summary))
    assert f"- f{made} | free | often | repeats | water the ferns" in wk.turn_text(summary)


# ---- the weights (#1209, the design's rules 1 to 10) -----------------------------------------------------------------
WEEKLY = {"kind": "weekly", "weekdays": [2]}
MONTHLY = {"kind": "monthly", "day": 13}


def weighed(week, start=MONDAY, end=SUNDAY, *, month=False):
    return [
        (each.weight, None if each.say_day is None else each.say_day.isoformat())
        for each in week.items("owner", start, end, left=True, month=month)
    ]


@pytest.mark.parametrize(("made", "weight", "said"), [
    # 2: what repeats every week or more often is a habit, a to-do and one left over too
    ({"rule": {"kind": "daily"}, "day": "2027-01-01"}, "free", None),
    ({"rule": EVERY_THREE, "day": "2027-01-11", "kind": "due", "todo": True}, "free", None),
    ({"rule": WEEKLY, "at": "10:00"}, "free", None),
    ({"rule": {"kind": "weeks", "every": 1}, "kind": "due", "todo": True}, "free", None),
    # 3 to 5: an event over several days, by its first day, else by its last, else only around it
    ({"day": "2027-01-12", "end": "2027-01-14"}, "must", "2027-01-12"),
    ({"day": "2027-01-12", "end": "2027-01-20"}, "must", "2027-01-12"),
    ({"day": "2027-01-05", "end": "2027-01-13"}, "must", "2027-01-13"),
    ({"day": "2027-01-05", "end": "2027-01-20"}, "around", None),
    # 6 and 7: what must be done within some days, in their last week and before
    ({"day": "2027-01-01", "end": "2027-01-15", "kind": "due", "todo": True}, "must", "2027-01-15"),
    ({"day": "2027-01-12", "end": "2027-01-31", "kind": "due", "todo": True}, "free", None),
    # 8: anything else with a day
    ({"at": "14:30"}, "must", "2027-01-13"),
    ({"kind": "due", "todo": True}, "must", "2027-01-13"),
    ({"rule": {"kind": "weeks", "every": 2}}, "must", "2027-01-13"),
    ({"rule": MONTHLY}, "must", "2027-01-13"),
    ({"rule": {"kind": "yearly", "month": 1, "day": 13}}, "must", "2027-01-13"),
    # 9: left over from before
    ({"day": "2027-01-06", "kind": "due", "todo": True}, "must", None),
    ({"day": "2027-01-01", "end": "2027-01-08", "kind": "due", "todo": True}, "must", None),
    # 10: no day of its own
    ({"day": None, "kind": "due", "todo": True}, "free", None),
    ({"kind": "task", "todo": True}, "free", None),
])  # fmt: skip
def test_the_weight_and_the_day_of_each_kind(wk, made, weight, said):
    item(wk.conn, "a thing", **made)
    assert weighed(wk) == [(weight, said)]


def test_a_bill_must_be_told_with_its_day_and_an_old_one_without(wk):
    bill = item(wk.conn, "pay rent", kind="due", day="2026-12-14", rule={"kind": "monthly", "day": 14}, todo=True,
                nudge=1, source="document")  # fmt: skip
    for day in (date(2027, 1, 14), date(2026, 12, 14)):
        periods.add_row(wk.conn, bill, day, day, "one", "filing", AT_NINE)
    assert weighed(wk) == [("must", "2027-01-14"), ("must", None)]


def test_a_bills_day_that_only_the_repeat_gives_is_not_asked_for(wk, monkeypatch):
    bill = item(wk.conn, "pay rent", kind="due", day="2026-12-14", rule={"kind": "monthly", "day": 14}, todo=True,
                nudge=1, source="document")  # fmt: skip
    periods.add_row(wk.conn, bill, date(2027, 1, 14), date(2027, 1, 14), "one", "filing", AT_NINE)
    monkeypatch.setattr("klepa_core.week.expected", lambda conn, row: True)
    assert weighed(wk) == [("must", None)]


@pytest.mark.parametrize("rule", [WEEKLY, {"kind": "weeks", "every": 1}])
def test_a_weekly_to_do_left_over_is_still_a_habit(wk, rule):
    item(wk.conn, "water the plants", day="2027-01-06", rule=rule, kind="due", todo=True, end="2027-01-08")
    assert weighed(wk) == [("free", None)]


def test_in_a_month_a_weekly_thing_is_a_habit_and_a_monthly_one_is_not(core_db):
    week = make_week(core_db, clock=nine("2027-01-01"))
    item(week.conn, "gym", day="2027-01-06", rule=WEEKLY)
    item(week.conn, "rent", day="2026-12-13", rule=MONTHLY)
    assert weighed(week, date(2027, 1, 1), date(2027, 1, 31), month=True) == [("free", None), ("must", "2027-01-13")]


def test_a_day_already_past_is_not_asked_for(core_db):
    """A month sent on the 3rd: what was due on the 1st is still to do, and its day helps nobody."""
    week = make_week(core_db, clock=nine("2027-01-03"))
    item(week.conn, "renew the permit", day="2027-01-01", kind="due", todo=True)
    item(week.conn, "conference", day="2026-12-30", end="2027-01-02")
    assert weighed(week, date(2027, 1, 1), date(2027, 1, 31), month=True) == [("must", None), ("must", None)]


def test_the_weights_are_stored_and_the_chats_answer_knows_none(wk):
    from klepa_core.week import WeekItem

    item(wk.conn, "dentist", at="14:30")
    [only] = wk.items("owner", MONDAY, SUNDAY, left=True)
    assert WeekItem.from_data(json.loads(json.dumps(only.as_data(stored=True)))) == only
    assert not {"weight", "say_day"} & only.as_data().keys()
    assert WeekItem.from_data(only.as_data()).weight == ""  # as a row of the version before


# ---- what is checked, and what is sent (#1209) -----------------------------------------------------------------------
def turn(week, start="2027-01-11"):
    """The owner's summary of that day, its turn running."""
    week.turns = True
    week.set_mode("member", "off")
    week.queue_day(start)
    row = week.conn.execute("SELECT id FROM week_summary WHERE person_id = 'owner' AND state = 'queued'").fetchone()
    if row is None:
        return None
    week.conn.execute("UPDATE week_summary SET state = 'running', started_at = 1 WHERE id = ?", (row["id"],))
    return int(row["id"])


def write(week, summary, text, *, left_out=()):
    told = [each.id for each in week.summary_items(summary) if each.id not in left_out]
    week.write(summary, text, told, list(left_out))


def refused(week, summary, text, **more):
    from klepa_core.week import WeekRefused

    with pytest.raises(WeekRefused) as found:
        write(week, summary, text, **more)
    return str(found.value)


def sent_text(week):
    row = week.conn.execute("SELECT json_extract(payload, '$.text') FROM outbound").fetchone()
    return None if row is None else row[0]


CONTENT = {
    "must": {"text": "dentist", "at": "14:30"},
    "free": {"text": "walk the dog", "day": "2027-01-01", "rule": {"kind": "daily"}},
    "ending": {"text": "drops", "day": "2027-01-01", "rule": {"kind": "daily"}, "end": "2027-01-13"},
    "around": {"text": "guests", "day": "2027-01-05", "end": "2027-01-25"},
    "open": {"text": "find a vet", "day": None, "kind": "due", "todo": True},
    "nothing": None,
}
# by mode and content: what goes after a text, after an empty one, and when no text came. "template" and "empty" are
# Core's own words, None is nothing; an empty text that is refused ends as one that did not come
ON = {"must": ("text", "template", "template"), "free": ("text", "empty", "empty"),
      "ending": ("text", "template", "template"), "around": ("text", "empty", "empty"),
      "open": ("text", "empty", "empty"), "nothing": ("text", "empty", "empty")}  # fmt: skip
UNSAID = {**dict.fromkeys(CONTENT, ("text", None, None)), "must": ("text", "template", "template")}
SKIPPED = UNSAID | dict.fromkeys(("open", "nothing"), (None, None, None))
OFF = dict.fromkeys(CONTENT, (None, None, None))


@pytest.mark.parametrize("end", ["text", "empty text", "failed", "no reader"])
@pytest.mark.parametrize("content", CONTENT)
@pytest.mark.parametrize(("mode", "when_empty", "wanted"), [
    ("on", False, ON), (None, True, ON), (None, False, UNSAID), ("skip_empty", True, SKIPPED), ("off", True, OFF),
])  # fmt: skip
def test_what_is_sent(core_db, mode, when_empty, wanted, content, end):
    from klepa_core.week import WeekRefused

    week = make_week(core_db, when_empty=when_empty)
    if mode is not None:
        week.set_mode("owner", mode)
    if CONTENT[content] is not None:
        item(week.conn, **CONTENT[content])
    summary = turn(week)
    assert (summary is None) is (wanted[content] == (None, None, None))  # no turn for nothing
    if summary is not None and end in ("text", "empty text"):
        try:
            if end == "text":
                write(week, summary, "A light week. The dentist is on Wednesday; drops, guests, a vet, a walk.")
            else:
                everything = [each.id for each in week.summary_items(summary)]
                week.write(summary, " ", [], everything)
        except WeekRefused:
            assert end == "empty text"
    if end == "no reader":
        week.turns = False
    week.conn.execute("UPDATE week_summary SET state = 'failed' WHERE state = 'running'")
    week.send_pending()
    week.send_pending()
    found = {"text": 0, "empty text": 1}.get(end, 2)
    texts = {"text": "A light week.", None: None}
    texts |= {"empty": week.locale.text("week_empty"), "template": week.locale.text("week_head")}
    said, expected = sent_text(week), texts[wanted[content][found]]
    assert said == expected if expected is None else said is not None and said.startswith(expected)
    if summary is not None:
        state, error = week.conn.execute("SELECT state, error FROM week_summary WHERE id = ?", (summary,)).fetchone()
        assert (state, error) == ("dropped", "empty") if expected is None else state == "sent"


def test_the_newest_word_of_the_person_holds(core_db):
    week = make_week(core_db, when_empty=False)
    summary = turn(week)
    week.set_mode("owner", "on")
    assert "wants to hear it" in refused(week, summary, "")
    write(week, summary, "A light week.")
    week.set_mode("owner", "off")
    assert week.send_pending() == 0
    assert sent_text(week) is None
    assert tuple(week.conn.execute("SELECT state, error FROM week_summary WHERE id = ?", (summary,)).fetchone()) == (
        "dropped", "off")  # fmt: skip


def test_an_empty_text_that_tells_a_thing_is_refused(core_db):
    week = make_week(core_db, when_empty=False)
    item(week.conn, "walk the dog", day="2027-01-01", rule={"kind": "daily"})
    assert "text" in refused(week, turn(week), "")


def test_one_refusal_names_all_that_is_wrong(wk):
    bill = item(wk.conn, "pay rent", kind="due", day="2026-12-14", rule={"kind": "monthly", "day": 14}, todo=True,
                nudge=1, source="document")  # fmt: skip
    row = periods.add_row(wk.conn, bill, date(2027, 1, 14), date(2027, 1, 14), "one", "filing", AT_NINE)
    visit = item(wk.conn, "dentist", at="14:30")
    left = item(wk.conn, "renew the permit", kind="due", day="2027-01-06", todo=True)
    said = refused(wk, turn(wk), "Rent, at 9:00. Pay on pay.example.org, 0660 1234567. " + "x" * 700,
                   left_out=[f"l{left}@2027-01-06"])  # fmt: skip
    for part in ("at most 700 characters", "09:00", "pay.example.org", "0660 1234567", f"p{row}",
                 f"e{visit}@2027-01-13", f"never left out: l{left}@2027-01-06"):  # fmt: skip
        assert part in said


def test_a_bills_day_is_asked_for_every_time(wk):
    bill = item(wk.conn, "pay rent", kind="due", day="2026-12-14", rule={"kind": "monthly", "day": 14}, todo=True,
                nudge=1, source="document")  # fmt: skip
    other = item(wk.conn, "pay gas", kind="due", day="2026-12-15", rule={"kind": "monthly", "day": 15}, todo=True,
                 nudge=1, source="document")  # fmt: skip
    for made, day in ((bill, 14), (other, 15)):
        periods.add_row(wk.conn, made, date(2027, 1, day), date(2027, 1, day), "one", "filing", AT_NINE)
    summary = turn(wk)
    for _ in range(3):
        assert "weekday or its date" in refused(wk, summary, "Pay the rent and the gas soon.")
    assert "p2" in refused(wk, summary, "Pay the rent on Thursday, the gas soon.")
    write(wk, summary, "Pay the rent and the gas on 14-15 January.")


def test_that_guests_stay_all_week_is_no_bill_s_day(wk):
    bill = item(wk.conn, "pay rent", kind="due", day="2026-12-14", rule={"kind": "monthly", "day": 14}, todo=True,
                nudge=1, source="document")  # fmt: skip
    periods.add_row(wk.conn, bill, date(2027, 1, 14), date(2027, 1, 14), "one", "filing", AT_NINE)
    summary = turn(wk)
    for _ in range(2):
        assert "a bill needs its day" in refused(wk, summary, "Guests from Monday to Sunday. Do pay the rent.")
    write(wk, summary, "Guests from Monday to Sunday. The rent is due on Thursday.")


def test_a_bill_due_today_goes_through_as_today(wk):
    bill = item(wk.conn, "pay rent", kind="due", day="2026-12-11", rule={"kind": "monthly", "day": 11}, todo=True,
                nudge=1, source="document")  # fmt: skip
    periods.add_row(wk.conn, bill, MONDAY, MONDAY, "one", "filing", AT_NINE)
    write(wk, turn(wk), "The rent is due today.")


def test_in_a_month_a_bill_needs_its_date(core_db):
    week = make_week(core_db, clock=nine("2027-01-01"))
    bill = item(week.conn, "pay rent", kind="due", day="2026-12-14", rule={"kind": "monthly", "day": 14}, todo=True,
                nudge=1, source="document")  # fmt: skip
    periods.add_row(week.conn, bill, date(2027, 1, 14), date(2027, 1, 14), "one", "filing", AT_NINE)
    summary = turn(week, "2027-01-01")
    assert "its date" in refused(week, summary, "Pay the rent on Thursday.")
    write(week, summary, "Pay the rent on 14 January. " + "x" * 700)  # a month may be longer


def test_a_guessed_day_of_a_bill_is_not_asked_for(wk, monkeypatch):
    bill = item(wk.conn, "pay rent", kind="due", day="2026-12-14", rule={"kind": "monthly", "day": 14}, todo=True,
                nudge=1, source="document")  # fmt: skip
    periods.add_row(wk.conn, bill, date(2027, 1, 14), date(2027, 1, 14), "one", "filing", AT_NINE)
    monkeypatch.setattr("klepa_core.week.expected", lambda conn, row: True)
    write(wk, turn(wk), "The rent usually comes about the middle of the month.")


def test_another_thing_not_found_in_the_text_is_asked_about_once(wk):
    visit = item(wk.conn, "take the cat to the clinic", day="2027-01-14")
    forms = item(wk.conn, "fill in the forms", kind="due", day="2027-01-06", todo=True)
    summary = turn(wk)
    said = refused(wk, summary, "The vet sees the cat.")  # no day, and no word of the forms
    assert f"e{visit}@2027-01-14" in said
    assert f"l{forms}@2027-01-06" in said
    assert "once more" in said
    write(wk, summary, "The vet sees the cat.")
    assert wk.conn.execute("SELECT state FROM week_summary WHERE id = ?", (summary,)).fetchone()[0] == "written"


def test_what_was_asked_about_once_is_asked_of_each_thing(wk):
    visit = item(wk.conn, "clinic", day="2027-01-14")
    party = item(wk.conn, "party", day="2027-01-15")
    summary = turn(wk)
    assert f"e{party}@2027-01-15" not in refused(wk, summary, "The party is on Friday.")
    said = refused(wk, summary, "The clinic is on Thursday.")
    assert (f"e{party}@2027-01-15" in said, f"e{visit}@2027-01-14" in said) == (True, False)


def test_the_times_that_may_be_said_are_those_of_the_listed_things(wk):
    item(wk.conn, "dentist", at="14:30", day="2027-01-12")
    course = item(wk.conn, "drops", day="2027-01-01", rule={"kind": "daily"})
    remind(wk.conn, course, "08:00")
    item(wk.conn, "concert, doors at 19:00", day="2027-01-12")
    write(wk, turn(wk), "On Tuesday the dentist at 14:30, the concert at 19:00, drops at 8:00.")


def test_the_plain_template_holds_what_must_be_told_and_what_ends(wk):
    item(wk.conn, "walk the dog", day="2027-01-01", rule={"kind": "daily"})
    item(wk.conn, "syrup", day="2027-01-01", rule={"kind": "daily"}, end="2027-01-13")
    item(wk.conn, "tablets", day="2027-01-01", rule={"kind": "daily"}, end="2027-01-30")
    item(wk.conn, "find a vet", kind="due", day=None, todo=True)
    item(wk.conn, "guests", day="2027-01-05", end="2027-01-25")
    item(wk.conn, "dentist", at="14:30")
    item(wk.conn, "choir", day="2027-01-06", rule=WEEKLY, at="18:00")
    item(wk.conn, "last lesson", day="2027-01-06", rule=WEEKLY, at="17:00", end="2027-01-14")
    item(wk.conn, "renew the permit", kind="due", day="2027-01-06", todo=True)
    turn(wk)
    [text] = wk.conn.execute("SELECT template FROM week_summary WHERE person_id = 'owner'").fetchone()
    for there in ("syrup", "dentist", "last lesson", "renew the permit"):
        assert there in text
    for away in ("walk the dog", "tablets", "find a vet", "guests", "choir"):
        assert away not in text


def test_what_lies_over_the_whole_week_is_no_line(wk):
    item(wk.conn, "guests", day="2027-01-05", end="2027-01-25")
    made = item(wk.conn, "dentist", at="14:30")
    assert [each.id for each in wk.summary_items(turn(wk))] == [f"e{made}@2027-01-13"]


def test_a_row_of_the_version_before_goes_as_it_was_made(core_db):
    """Its things have no weights, so no text could be judged: its own template goes."""
    week = make_week(core_db, when_empty=False)
    items = [{"id": "f1", "kind": "often", "day": "2027-01-11", "text": "walk the dog"}]
    week.conn.execute(
        "INSERT INTO week_summary(person_id, week_start, items, template, state, queued_at) "
        "VALUES ('owner', '2027-01-11', ?, 'as it was', 'cancelled', ?)", (json.dumps(items), AT_NINE)
    )  # fmt: skip
    assert week.old(1)
    assert week.send_pending() == 1
    assert sent_text(week) == "as it was"


# ---- what the writer is given (#1209) --------------------------------------------------------------------------------
def lines_of(week, day="2027-01-11"):
    """By each thing's words, what stands before them."""
    return {line.rsplit(" | ", 1)[1]: line.rsplit(" | ", 1)[0].split(" | ", 1)[1] for line in told(week, day)}


def test_each_thing_has_its_weight_and_what_helps_to_weigh_it(wk):
    item(wk.conn, "dentist", at="14:30")
    item(wk.conn, "choir", day="2027-01-06", rule=WEEKLY, at="18:00")
    item(wk.conn, "swimming", day="2027-01-13", rule=WEEKLY, at="17:00")
    item(wk.conn, "last lesson", day="2027-01-06", rule=WEEKLY, end="2027-01-14")
    item(wk.conn, "find a vet", kind="due", day=None, todo=True)
    item(wk.conn, "hand in the forms", kind="due", day="2027-01-08", end="2027-01-30", todo=True)
    assert lines_of(wk) == {
        "dentist": "must | event | Wednesday 2027-01-13 | 14:30",
        "choir": "free | event | Wednesday 2027-01-13 | 18:00 | every week",
        "swimming": "free | event | Wednesday 2027-01-13 | 17:00 | every week, begins now",
        "last lesson": "free | event | Wednesday 2027-01-13 | until Thursday 2027-01-14 | every week",
        "find a vet": "free | open | open since Monday 2027-01-11",
        "hand in the forms": "free | due | Monday 2027-01-11 | until Saturday 2027-01-30",
    }


def test_a_habit_missed_several_times_says_how_many(wk):
    fish = item(wk.conn, "feed the fish", kind="due", day="2026-12-20", rule=EVERY_THREE, todo=True)
    item(wk.conn, "syrup", kind="due", day="2027-01-01", rule={"kind": "daily"}, todo=True)
    once = item(wk.conn, "stretch", kind="due", day="2027-01-01", rule={"kind": "daily"}, todo=True)
    item(wk.conn, "walk the dog", day="2027-01-01", rule={"kind": "daily"})  # an event: nobody marks it
    matters.close(wk.conn, fish, "2027-01-01", "owner", AT_NINE)  # of 29.12, 1, 4, 7 and 10 January
    matters.close(wk.conn, once, "2027-01-09", "owner", AT_NINE)
    found = lines_of(wk)
    assert "not done the last 3 times" in found["feed the fish"]
    assert "not done the last 10 times" in found["syrup"]
    assert "not done" not in found["stretch"]
    assert "not done" not in found["walk the dog"]


def test_the_head_says_how_long_and_whether_it_may_be_empty(core_db):
    def head(week, start):
        return week.turn_text(turn(week, start)).splitlines()[0]

    light = make_week(core_db, when_empty=False)
    assert "At most 700 characters" in head(light, "2027-01-11")
    assert "the text may be empty" in head(light, "2027-01-18")
    light.set_mode("owner", "on")
    said = head(light, "2027-01-25")
    assert "the text may be empty" not in said
    assert "Write also when nothing is planned" in said
    for number in range(6):
        item(light.conn, f"visit {number}", day="2027-03-10")
    said = head(light, "2027-03-08")
    assert "At most 780 characters" in said
    assert "empty" not in said
    assert "Write also when" not in said


def test_the_head_of_a_month_names_its_length(core_db):
    week = make_week(core_db, clock=nine("2027-04-01"))
    assert "At most 1200 characters" in week.turn_text(turn(week, "2027-04-01")).splitlines()[0]
