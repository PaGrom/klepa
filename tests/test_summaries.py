"""Bills PR 3: the month and week summaries list what awaits the person, built from items: events at their times,
what is due by its day, bills by their open periods, what is left over, a frequent item once at the top, and the
open to-dos in one closing line. Never a reminder, never a reminder's time (design §5.3, R2.7, R3.2, R4.6; #585,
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
    lines = wk.template("owner", items, MONDAY).splitlines()
    assert len(lines) <= 41
    shown = sum(1 for line in lines if "visit" in line)
    assert lines[-1] == wk.locale.text("summary_more").format(n=60 - shown)


def test_the_template_shows_often_first_and_open_last(wk):
    item(wk.conn, "acyclovir", day="2027-01-09", rule={"kind": "daily"}, end="2027-01-14")
    item(wk.conn, "dentist", at="14:30")
    item(wk.conn, "find a vet", kind="due", day=None, todo=True)
    lines = [line for line in wk.template("owner", wk.items("owner", MONDAY, SUNDAY, left=True), MONDAY).splitlines()
             if line]  # fmt: skip
    assert lines[0] == wk.locale.text("week_head")
    assert lines[1].startswith(wk.locale.text("summary_every_day_until").format(end="14.01", text="acyclovir"))
    assert lines[-1] == wk.locale.text("summary_open").format(items="find a vet")
    assert "14:30 · dentist" in lines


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
    lines = week.template("owner", items, date(2027, 2, 1), period="month").splitlines()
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
    assert "trip — 15.01" in wk.template("owner", [only], MONDAY)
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
    lines = week.template("owner", week.items("owner", date(2027, 2, 1), date(2027, 2, 28), left=True),
                          date(2027, 2, 1), period="month").splitlines()  # fmt: skip
    assert lines[lines.index("20.02 · Nexgard") - 1] == ""
    week2 = make_week(core_db, clock=nine("2027-04-01"))
    item(week2.conn, "vet", day="2027-04-11")
    lines = week2.template("owner", week2.items("owner", date(2027, 4, 1), date(2027, 4, 30), left=True),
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
    summary, template = week.conn.execute(
        "SELECT id, template FROM week_summary WHERE person_id = 'owner'").fetchone()  # fmt: skip
    [only] = week.summary_items(summary)
    assert (only.id, only.kind, only.weekdays, only.times, only.daily) == (f"f{made}", "often", (0,), ("16:30",), False)
    monday = week.locale.text("week_weekdays").split(",")[0].strip().lower()
    line = week.locale.text("summary_often").format(text="protein shake") + f" — {monday} 16:30"
    assert template.splitlines().count(line) == 1
    assert "05.04" not in template
    assert f"- f{made} | often | every week on Monday | at 16:30 | protein shake" in week.turn_text(summary)


def test_a_one_day_weekly_item_stays_by_its_day_in_a_week(wk):
    made = item(wk.conn, "protein shake", day="2027-01-04", rule={"kind": "weekly", "weekdays": [2]}, at="16:30")
    assert week_of(wk) == [(f"e{made}@2027-01-13", "event", "16:30")]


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
    assert week_of(wk) == [(f"e{made}@2027-01-13", "event", None), (f"e{made}@2027-01-16", "event", None)]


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
    lines = wk.template("owner", items, MONDAY).splitlines()
    assert lines[-1] == wk.locale.text("summary_more").format(n=1)
    assert lines[-2] == "visit 34"


def test_a_hidden_open_line_counts_each_of_its_todos(wk):
    for number in range(39):
        item(wk.conn, f"visit {number}", day="2027-01-12")
    for name in ("find a vet", "call the bank", "buy a lamp"):
        item(wk.conn, name, kind="due", day=None, todo=True)
    lines = wk.template("owner", wk.items("owner", MONDAY, SUNDAY, left=True), MONDAY).splitlines()
    shown = sum(line.startswith("visit") for line in lines)
    assert lines[-1] == wk.locale.text("summary_more").format(n=39 - shown + 3)


def test_a_long_template_is_cut_by_whole_lines(wk):
    for number in range(20):
        item(wk.conn, f"{number} " + "x" * 400, day="2027-01-12")
    text = wk.template("owner", wk.items("owner", MONDAY, SUNDAY, left=True), MONDAY)
    lines = text.splitlines()
    assert len(text) <= 4000
    assert all(len(line) > 400 for line in lines[3:-1])
    assert lines[-1] == wk.locale.text("summary_more").format(n=20 - len(lines[3:-1]))


def test_a_weekly_rule_on_all_seven_days_is_every_day(wk):
    item(wk.conn, "walk the dog", day="2027-01-11", rule={"kind": "weekly", "weekdays": [0, 1, 2, 3, 4, 5, 6]})
    [only] = wk.items("owner", MONDAY, SUNDAY, left=True)
    assert (only.daily, only.weekdays) == (True, ())
    assert wk.locale.text("summary_every_day").format(text="walk the dog") in wk.template("owner", [only], MONDAY)


def test_a_frequent_item_with_an_end_names_it(wk):
    item(wk.conn, "drops", day="2027-01-11", rule={"kind": "days", "every": 2}, end="2027-01-20")
    [only] = wk.items("owner", MONDAY, SUNDAY, left=True)
    expected = wk.locale.text("summary_every_until").format(
        every=wk.locale.count("every_days", 2), end="20.01", text="drops")  # fmt: skip
    assert expected in wk.template("owner", [only], MONDAY)


def test_items_of_one_moment_stand_in_the_order_they_were_made(wk):
    for number in range(11):
        item(wk.conn, f"visit {number}")
    assert [each.text for each in wk.items("owner", MONDAY, SUNDAY, left=True)] == [f"visit {n}" for n in range(11)]


def test_one_very_long_thing_leaves_room_for_the_others(wk):
    item(wk.conn, "x" * 4100, day="2027-01-11")
    item(wk.conn, "dentist", day="2027-01-13")
    text = wk.template("owner", wk.items("owner", MONDAY, SUNDAY, left=True), MONDAY)
    assert "dentist" in text
    assert "xxx" in text


def test_the_open_line_names_every_todo(wk):
    for number in range(30):
        item(wk.conn, f"a rather long to-do number {number}", kind="due", day=None, todo=True)
    text = wk.template("owner", wk.items("owner", MONDAY, SUNDAY, left=True), MONDAY)
    assert len(text) > 600
    assert text.endswith("number 29")


# ---- #1209: what repeats stands on its days in a week, or names them -------------------------------------------------
EVERY_THREE = {"kind": "days", "every": 3}
EVERY_TWO = {"kind": "days", "every": 2}


def names_of(week):
    return [name.strip().lower() for name in week.locale.text("week_weekdays").split(",")]


def heads(week, *days):
    """The template's heading of each of the week's days, 0 for Monday the 11th."""
    names = [name.strip() for name in week.locale.text("week_weekdays").split(",")]
    return [f"{names[day]}, {11 + day}.01" for day in days]


def queued(week, day):
    """The summary queued for the owner that day: its number and Core's template."""
    week.queue_day(day)
    return tuple(week.conn.execute("SELECT id, template FROM week_summary WHERE person_id = 'owner'").fetchone())


def told(week, summary):
    return [line for line in week.turn_text(summary).splitlines() if line.startswith("- ")]


def test_a_repeat_on_three_days_of_the_week_stands_on_each_of_them(wk):
    made = item(wk.conn, "water the ferns", day="2026-12-30", rule=EVERY_THREE, at="10:30")
    summary, template = queued(wk, "2027-01-11")
    assert told(wk, summary) == [
        f"- e{made}@2027-01-11 | event | 2027-01-11 Monday | 10:30 | water the ferns",
        f"- e{made}@2027-01-14 | event | 2027-01-14 Thursday | 10:30 | water the ferns",
        f"- e{made}@2027-01-17 | event | 2027-01-17 Sunday | 10:30 | water the ferns",
    ]
    monday, thursday, sunday = heads(wk, 0, 3, 6)
    line = "10:30 · water the ferns"
    assert template.splitlines()[1:] == ["", monday, line, "", thursday, line, "", sunday, line]


def test_a_course_that_ends_within_three_days_stands_on_its_days_in_their_order(wk):
    """The owner's syrup: every day until Wednesday, told at the top, was thought to be missing."""
    course = item(wk.conn, "syrup", day="2027-01-05", rule={"kind": "daily"}, end="2027-01-13")
    remind(wk.conn, course, "09:00")
    remind(wk.conn, course, "20:00")
    item(wk.conn, "dentist", at="08:15")
    item(wk.conn, "haircut", at="09:30")
    summary, template = queued(wk, "2027-01-11")
    assert told(wk, summary)[0] == f"- e{course}@2027-01-11 | event | 2027-01-11 Monday | 09:00, 20:00 | syrup"
    monday, tuesday, wednesday = heads(wk, 0, 1, 2)
    syrup = "09:00, 20:00 · syrup"
    assert template.splitlines()[1:] == ["", monday, syrup, "", tuesday, syrup, "", wednesday, "08:15 · dentist", syrup,
                                         "09:30 · haircut"]  # fmt: skip


def test_a_repeat_on_two_weekdays_stands_on_them_in_a_week(wk):
    made = item(wk.conn, "gym", day="2027-01-04", rule={"kind": "weekly", "weekdays": [4, 0]}, at="18:00")
    assert week_of(wk) == [(f"e{made}@2027-01-11", "event", "18:00"), (f"e{made}@2027-01-15", "event", "18:00")]


def test_a_repeat_on_more_than_three_days_stays_at_the_top_and_names_them(wk):
    made = item(wk.conn, "water the ferns", day="2027-01-11", rule=EVERY_TWO, at="10:30")
    summary, template = queued(wk, "2027-01-11")
    assert told(wk, summary) == [
        f"- f{made} | often | every 2 days | this week: Monday 2027-01-11, Wednesday 2027-01-13, Friday 2027-01-15, "
        "Sunday 2027-01-17 | at 10:30 | water the ferns"
    ]
    names = names_of(wk)
    line = wk.locale.text("summary_every").format(every=wk.locale.count("every_days", 2), text="water the ferns")
    days = f"{names[0]} 11.01, {names[2]} 13.01, {names[4]} 15.01, {names[6]} 17.01"
    assert template.splitlines()[1:] == ["", f"{line} — {days} (10:30)"]


def test_every_day_until_the_fourth_day_of_the_week_names_its_days_at_the_top(wk):
    item(wk.conn, "syrup", day="2027-01-05", rule={"kind": "daily"}, end="2027-01-14")
    summary, template = queued(wk, "2027-01-11")
    assert (
        "| every day | this week: Monday 2027-01-11, Tuesday 2027-01-12, Wednesday 2027-01-13, Thursday 2027-01-14 | "
        "until 2027-01-14 | syrup"
    ) in told(wk, summary)[0]
    names = names_of(wk)
    line = wk.locale.text("summary_every_day_until").format(end="14.01", text="syrup")
    days = f"{names[0]} 11.01, {names[1]} 12.01, {names[2]} 13.01, {names[3]} 14.01"
    assert template.splitlines()[2] == f"{line} — {days}"


def test_a_repeat_on_most_weekdays_names_only_the_days_that_come(wk):
    item(wk.conn, "school", day="2027-01-12", rule={"kind": "weekly", "weekdays": [0, 1, 2, 3, 4]}, at="08:00")
    summary, template = queued(wk, "2027-01-11")
    assert "| every week on Monday, Tuesday, Wednesday, Thursday, Friday | this week: Tuesday 2027-01-12, " in told(
        wk, summary)[0]  # fmt: skip
    assert template.splitlines()[2].endswith(f" — {', '.join(names_of(wk)[1:5])} 08:00")


def test_a_thing_of_every_day_of_the_week_names_no_day(wk):
    made = item(wk.conn, "walk the dog", day="2027-01-01", rule={"kind": "daily"}, at="07:00")
    summary, template = queued(wk, "2027-01-11")
    assert told(wk, summary) == [f"- f{made} | often | every day | at 07:00 | walk the dog"]
    assert template.splitlines()[2] == wk.locale.text("summary_every_day").format(text="walk the dog") + " — 07:00"


def test_a_thing_keeps_its_place_to_the_end_of_the_week(core_db):
    """Asked on Friday: three days are left of what comes every day, and it is still told once."""
    week = make_week(core_db, clock=nine("2027-01-15"))
    dog = item(week.conn, "walk the dog", day="2027-01-01", rule={"kind": "daily"})
    ferns = item(week.conn, "water the ferns", day="2027-01-11", rule=EVERY_THREE)
    found = week.items("owner", date(2027, 1, 15), SUNDAY, left=False)
    assert [each.id for each in found] == [f"f{dog}", f"e{ferns}@2027-01-17"]


def test_a_day_already_done_is_not_told(wk):
    ferns = item(wk.conn, "water the ferns", day="2026-12-30", rule=EVERY_THREE, todo=True)
    dog = item(wk.conn, "walk the dog", day="2027-01-01", rule=EVERY_TWO, todo=True)  # 11, 13, 15, 17
    for made in (ferns, dog):
        matters.close(wk.conn, made, "2027-01-11", "owner", AT_NINE)
    first, *rest = wk.items("owner", MONDAY, SUNDAY, left=True)
    assert (first.id, first.day, first.days) == (
        f"f{dog}", date(2027, 1, 13), (date(2027, 1, 13), date(2027, 1, 15), date(2027, 1, 17)))  # fmt: skip
    assert [each.id for each in rest] == [f"e{ferns}@2027-01-14", f"e{ferns}@2027-01-17"]


@pytest.mark.parametrize(
    ("rule", "done"),
    [
        (EVERY_THREE, (11, 14, 17)),
        ({"kind": "weekly", "weekdays": [0, 2]}, (11, 13)),
        ({"kind": "daily"}, range(11, 18)),
    ],
)
def test_a_repeat_with_every_day_of_the_week_done_is_not_in_it(wk, rule, done):
    made = item(wk.conn, "water the ferns", day="2027-01-11", rule=rule, todo=True)
    for day in done[:-1]:
        matters.close(wk.conn, made, f"2027-01-{day}", "owner", AT_NINE)
    [only] = wk.items("owner", MONDAY, SUNDAY, left=True)
    assert only.day == date(2027, 1, done[-1])  # never a day that is done
    matters.close(wk.conn, made, f"2027-01-{done[-1]}", "owner", AT_NINE)
    assert wk.items("owner", MONDAY, SUNDAY, left=True) == []


def test_a_repeat_stands_at_its_own_time_not_at_an_earlier_reminders(wk):
    made = item(wk.conn, "gym", day="2027-01-11", rule={"kind": "weekly", "weekdays": [0, 4]}, at="18:00")
    remind(wk.conn, made, "16:00")
    assert [each[2] for each in week_of(wk)] == ["18:00", "18:00"]


def test_a_reminder_of_the_day_before_gives_a_repeat_no_time(wk):
    made = item(wk.conn, "take out the bins", day="2027-01-11", rule={"kind": "weekly", "weekdays": [0, 4]})
    remind(wk.conn, made, "19:00")
    wk.conn.execute("UPDATE reminder SET days_before = 1")
    assert [each[2] for each in week_of(wk)] == [None, None]


def test_a_month_names_the_rhythm_and_the_next_day_alone(core_db):
    week = make_week(core_db, clock=nine("2027-04-01"))
    made = item(week.conn, "water the ferns", day="2027-03-01", rule=EVERY_THREE, at="10:30")
    summary, template = queued(week, "2027-04-01")
    assert told(week, summary) == [
        f"- f{made} | often | every 3 days | next on Saturday 2027-04-03 | at 10:30 | water the ferns"
    ]
    following = week.locale.text("summary_next").format(day=f"{names_of(week)[5]} 03.04")
    line = week.locale.text("summary_every").format(every=week.locale.count("every_days", 3), text="water the ferns")
    assert template.splitlines()[2] == f"{line} — {following} (10:30)"
    assert "06.04" not in template


def test_a_month_sent_late_names_no_day_that_is_past(core_db):
    week = make_week(core_db, clock=nine("2027-04-03"))
    item(week.conn, "water the ferns", day="2027-04-01", rule=EVERY_THREE)
    summary, template = queued(week, "2027-04-03")
    assert "next on Sunday 2027-04-04" in told(week, summary)[0]
    assert "01.04" not in template


def test_a_weekly_thing_that_has_not_begun_names_its_first_day_in_a_month(core_db):
    week = make_week(core_db, clock=nine("2027-04-01"))
    item(week.conn, "gym", day="2027-04-12", rule={"kind": "weekly", "weekdays": [0]}, at="18:00")
    summary, template = queued(week, "2027-04-01")
    assert "| every week on Monday | begins on Monday 2027-04-12 | at 18:00 |" in told(week, summary)[0]
    begins = week.locale.text("summary_from").format(day="12.04")
    assert template.splitlines()[2].endswith(f" — {names_of(week)[0]}, {begins} (18:00)")


def test_a_month_sent_late_does_not_say_that_what_has_begun_begins(core_db):
    week = make_week(core_db, clock=nine("2027-04-03"))
    made = item(week.conn, "pills", day="2027-04-02", rule={"kind": "daily"})
    summary, _ = queued(week, "2027-04-03")
    assert told(week, summary) == [f"- f{made} | often | every day | pills"]


def test_the_days_of_a_repeat_are_stored_and_read_again(wk):
    from klepa_core.week import WeekItem

    item(wk.conn, "water the ferns", day="2027-01-11", rule=EVERY_TWO)
    [only] = wk.items("owner", MONDAY, SUNDAY, left=True)
    data = only.as_data()
    assert (data["every_days"], data["days"]) == (2, ["2027-01-11", "2027-01-13", "2027-01-15", "2027-01-17"])
    assert WeekItem.from_data(json.loads(json.dumps(data))) == only


def test_a_summary_queued_before_the_days_were_kept_says_no_vague_rhythm(wk):
    made = item(wk.conn, "water the ferns", day="2027-01-11", rule=EVERY_TWO)
    summary, _ = queued(wk, "2027-01-11")
    [data] = json.loads(wk.conn.execute("SELECT items FROM week_summary WHERE id = ?", (summary,)).fetchone()[0])
    del data["every_days"], data["days"]
    wk.conn.execute("UPDATE week_summary SET items = ? WHERE id = ?", (json.dumps([data]), summary))
    assert told(wk, summary) == [f"- f{made} | often | repeats | water the ferns"]
