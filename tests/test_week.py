"""Stage 4b part 3: what's on this week. Core collects a person's items of the week (reminders, deadlines from
documents, what is still open from last week), a background turn writes them in Klepa's words, and Core's own template
goes when it cannot (design 2026-12-06-klepa-stage4b-this-week-design.md)."""

import json
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import pytest

from klepa_core.config import ConfigError
from klepa_core.events import EventLog
from klepa_core.recurrence import Rule
from klepa_core.week import Week, WeekItem

ZONE = ZoneInfo("Europe/Berlin")
QUIET = (time(23), time(8))
MONDAY = date(2027, 1, 11)
AT_NINE = datetime(2027, 1, 11, 9, 0, tzinfo=ZONE).timestamp()


class Clock:
    def __init__(self, now: float = AT_NINE) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def make_week(core_db, *, when_empty=True, quiet=QUIET, clock=None):
    cfg, conn, _ = core_db
    members = {member.person_id: member for member in cfg.members}
    from klepa_core.gatekeeper.outbox import Outbox

    events = EventLog(conn)
    outbox = Outbox(conn, None, events, bot="family")
    return Week(conn, outbox, cfg.locale, members, ZONE, quiet, when_empty, events, clock=clock or Clock())


@pytest.fixture
def wk(core_db):
    return make_week(core_db)


def reminder(conn, text="water the flowers", *, recipients=("owner",), rule=None, start="2027-01-11", at="08:00",
             state="active", until_done=1, space="shared"):  # fmt: skip
    rule = Rule.parse(rule or {"kind": "once"})
    return conn.execute(
        "INSERT INTO reminder(space_id, created_by, recipients, text, rule, start_date, at_time, exact, night_ok, "
        "state, created_at, fired_until, next_due, until_done) VALUES (?, 'owner', ?, ?, ?, ?, ?, 0, 0, ?, 1, 1, 1, ?)",
        (space, json.dumps(list(recipients)), text, rule.to_json(), start, at, state, until_done),
    ).lastrowid


def firing(conn, reminder_id, when: datetime, *, done=False):
    return conn.execute(
        "INSERT INTO reminder_firing(reminder_id, version, occurrence, due_at, state, created_at, done_at) "
        "VALUES (?, 1, ?, ?, 'sent', 1, ?)",
        (reminder_id, when.isoformat(), when.timestamp(), when.timestamp() if done else None),
    ).lastrowid


def record(conn, ident, name, label=None, space="shared"):
    from helpers import OWNER
    from helpers import record as stored

    stored(conn, ident, chat_id=OWNER, message_id=abs(hash(ident)) % 100000, name=name)
    conn.execute("UPDATE evidence SET space_id = ?, label = ? WHERE id = ?", (space, label, ident))


def fact(conn, key, value, *, space="shared", evidence="ev-1", status="extracted", **extra):
    columns = {
        "key": key,
        "version": 1,
        "space_id": space,
        "statement": f"something is due on {value}",
        "field_kind": "date:due",
        "field_value": value,
        "source_kind": "record",
        "source_evidence_id": evidence,
        "source_page": 1,
        "quote": f"due {value}",
        "status": status,
        "derived_under_external": 1,
        "created_by": "owner",
        "created_at": 1,
    } | extra
    return conn.execute(
        f"INSERT INTO fact({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})", tuple(columns.values())
    ).lastrowid


SUNDAY = date(2027, 1, 17)


# ---- the items -------------------------------------------------------------------------------------------------------
def test_reminders_of_the_week_by_day(wk):
    daily = reminder(wk.conn, rule={"kind": "daily"})
    reminder(wk.conn, "next week", start="2027-01-18")
    items = wk.items("owner", MONDAY, SUNDAY, left=False)
    assert [item.id for item in items] == [f"r{daily}@2027-01-{day:02d}" for day in range(11, 18)]
    assert {(item.kind, item.time, item.text) for item in items} == {("reminder", "08:00", "water the flowers")}


def test_shared_reminder_names_the_others(wk):
    reminder(wk.conn, recipients=("owner", "member"))
    (item,) = wk.items("owner", MONDAY, SUNDAY, left=False)
    assert item.others == ("Member",)


def test_cancelled_reminders_are_left_out(wk):
    reminder(wk.conn, state="cancelled")
    assert wk.items("owner", MONDAY, SUNDAY, left=False) == []


def test_deadlines_of_the_week(wk):
    record(wk.conn, "ev-1", "invoice.pdf", label="Electricity bill")
    record(wk.conn, "ev-2", "permit.pdf")
    key = "due-1"
    fact(wk.conn, key, "2027-01-14")
    fact(wk.conn, "due-2", "2027-01-17", evidence="ev-2")
    newer = fact(wk.conn, "moved", "2027-01-30", version=2)
    fact(wk.conn, "moved", "2027-01-12", superseded_by=newer)
    fact(wk.conn, "hidden", "2027-01-13", status="hidden")
    fact(wk.conn, "later", "2027-01-18")
    items = wk.items("owner", MONDAY, SUNDAY, left=False)
    assert [(item.id, item.kind, item.day, item.record) for item in items] == [
        ("ddue-1", "deadline", date(2027, 1, 14), "Electricity bill"),
        ("ddue-2", "deadline", date(2027, 1, 17), "permit.pdf"),
    ]


def test_left_from_last_week(wk):
    open_one = reminder(wk.conn, "pay rent", start="2027-01-05")
    left = firing(wk.conn, open_one, datetime(2027, 1, 6, 9, tzinfo=ZONE))
    done_one = reminder(wk.conn, "call mum", start="2027-01-05")
    firing(wk.conn, done_one, datetime(2027, 1, 6, 9, tzinfo=ZONE), done=True)
    gone = reminder(wk.conn, "old", start="2027-01-05", state="cancelled")
    firing(wk.conn, gone, datetime(2027, 1, 6, 9, tzinfo=ZONE))
    older = reminder(wk.conn, "older", start="2026-12-28")
    firing(wk.conn, older, datetime(2026, 12, 30, 9, tzinfo=ZONE))
    items = wk.items("owner", MONDAY, SUNDAY, left=True)
    assert [(item.id, item.kind, item.text, item.day) for item in items] == [
        (f"l{left}", "left", "pay rent", date(2027, 1, 6))
    ]
    assert wk.items("owner", MONDAY, SUNDAY, left=False) == []


def test_another_persons_private_items_stay_out(wk):
    reminder(wk.conn, "her own", recipients=("member",), space="personal:member")
    record(wk.conn, "ev-1", "hers.pdf", space="personal:member")
    fact(wk.conn, "hers", "2027-01-14", space="personal:member")
    record(wk.conn, "ev-2", "mine.pdf", space="personal:owner")
    fact(wk.conn, "mine", "2027-01-15", space="personal:owner", evidence="ev-2")
    assert [item.id for item in wk.items("owner", MONDAY, SUNDAY, left=True)] == ["dmine"]
    assert [item.id for item in wk.items("member", MONDAY, SUNDAY, left=True)] == ["r1@2027-01-11", "dhers"]


# ---- the template ----------------------------------------------------------------------------------------------------
def test_template_groups_by_day(wk):
    loc = wk.locale
    days = [name.strip() for name in loc.text("week_weekdays").split(",")]
    items = [
        WeekItem("r1@2027-01-11", "reminder", date(2027, 1, 11), "08:00", "water the flowers", ("Member",), None),
        WeekItem("ddue", "deadline", date(2027, 1, 14), None, "something is due", (), "Electricity bill"),
        WeekItem("l5", "left", date(2027, 1, 6), "09:00", "pay rent", (), None),
    ]
    text = wk.template("owner", items, MONDAY)
    lines = text.splitlines()
    assert lines[0] == loc.text("week_head")
    assert text.index(days[0]) < text.index("water the flowers") < text.index(days[3]) < text.index("Electricity bill")
    assert loc.text("week_with").format(names="Member") in text
    assert text.index(loc.text("week_left_head")) < text.index("pay rent")
    assert days[2] not in text  # an empty day has no block


def test_template_of_an_empty_week(wk):
    assert wk.template("owner", [], MONDAY) == wk.locale.text("week_empty")


# ---- the mode --------------------------------------------------------------------------------------------------------
def test_mode_defaults_and_set(core_db):
    assert make_week(core_db).mode("owner") == "on"
    week = make_week(core_db, when_empty=False)
    assert week.mode("owner") == "skip_empty"
    week.set_mode("owner", "off")
    assert week.mode("owner") == "off"
    assert week.mode("member") == "skip_empty"
    with pytest.raises(ValueError, match="mode: one of on, off, skip_empty"):
        week.set_mode("owner", "sometimes")


def test_config_week_summary_when_empty(make_config):
    from helpers import BASE_CONFIG

    assert make_config().week_summary_when_empty is True
    with pytest.raises(ConfigError, match=r"reminders\.week_summary_when_empty must be true or false"):
        make_config(text=BASE_CONFIG + '\n[reminders]\nweek_summary_when_empty = "yes"\n')
