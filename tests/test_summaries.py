"""Bills PR 3: the month and week summaries list what awaits the person, built from items: events at their times,
what is due by its day, bills by their open periods, what is left over, a frequent item once at the top, and the
open to-dos in one closing line. Never a reminder, never a reminder's time (design §5.3, R2.7, R3.2, R4.6; #585,
#598)."""

import json
from datetime import date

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
    wk.queue_monday("2027-01-11")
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
