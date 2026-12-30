"""#638: what is near for one person, what rules notice about it, and what came lately."""

import json
from datetime import date

import pytest

from klepa_core import matters, periods
from klepa_core.held import WAS, hold
from klepa_core.recurrence import Rule
from klepa_core.rounds.near import hints, lately, near
from rounds_home import CHATS, NAMES, ZONE, Home, at

DAY = date(2026, 12, 28)


class Near(Home):
    def near(self, person="owner"):
        return near(self.own, self.week, person, DAY)

    def hints(self, person="owner"):
        return [(one.words.format(*(self.text(key) for key in one.keys))) for one in self.all_hints(person)]

    def all_hints(self, person="owner"):
        return hints(self.own, person, self.near(person), DAY)

    def text(self, key):
        kind, _, rest = key.partition(":")
        return self.item(int(rest))["text"] if kind == "item" else "memory"


@pytest.fixture
def home(core_db, tmp_path):
    return Near(core_db, tmp_path)


def days(found):
    return {one.seen.text: (one.day.isoformat(), one.hour, one.how) for one in found}


# ---- near ------------------------------------------------------------------------------------------------------------
def test_what_the_next_thirty_days_hold(home):
    home.plan("Dentist", "2027-01-04", hour="10:00")
    home.plan("Theatre", "2027-01-27")  # the 30th day
    home.plan("Concert", "2027-01-28")
    home.plan("Return the library books", "2026-12-26", kind="due")
    home.plan("Repair the lamp", None, kind="task")
    assert days(home.near()) == {
        "Dentist": ("2027-01-04", "10:00", ""),
        "Theatre": ("2027-01-27", None, ""),
        "Return the library books": ("2026-12-26", None, "left"),
        "Repair the lamp": ("2026-12-28", None, "open"),
    }


def test_a_thing_that_repeats_stands_once_at_its_next_time(home):
    home.plan("Choir", "2026-12-01", rule=Rule("days", every=10))
    assert days(home.near()) == {"Choir": ("2026-12-31", None, "")}


def test_a_trip_that_has_begun_keeps_its_days(home):
    home.plan("Oslo", "2026-12-26", until="2027-01-02")
    (one,) = home.near()
    assert (one.day, one.until, one.trip) == (date(2026, 12, 26), date(2027, 1, 2), True)


def test_a_plan_done_today_is_gone(home):
    made = home.plan("Water the flowers", "2026-12-28", kind="due")
    assert len(home.near()) == 1
    home.conn.execute("INSERT INTO item_done(item_id, occurrence, done_by, done_at) VALUES (?, ?, 'owner', 1)",
                      (made, "2026-12-28"))  # fmt: skip
    assert home.near() == []


def test_what_is_kept_out_of_ones_summaries_alone_is_near_all_the_same(home):
    """#1241: a round is no summary. Kept out of everybody's, it is out here too, as before."""
    made = home.plan("Pay the rent", "2026-12-30", kind="due")
    home.conn.execute("INSERT INTO item_summary VALUES (?, 'owner', 0, 'owner', 1)", (made,))
    assert list(days(home.near())) == ["Pay the rent"]
    home.conn.execute("UPDATE item SET in_summary = 0")
    assert home.near() == []


def test_another_members_own_plan_is_absent_and_leaves_no_count(home):
    home.plan("Pick up the ring", "2027-01-04", space="personal:owner")
    home.plan("Haircut", "2027-01-05", "member")
    assert days(home.near()) == {"an event, kept": ("2027-01-04", None, "")}
    assert days(home.near("member")) == {"Haircut": ("2027-01-05", None, "")}


def test_when_this_person_is_reminded(home):
    made = home.plan("Dentist", "2027-01-04", hour="10:00")
    home.reminder(made, "18:00", before=1)
    home.reminder(made, "08:00")
    home.reminder(made, "07:30", person="member")
    assert home.near()[0].reminders == ("18:00 the day before", "08:00")


# ---- hints -----------------------------------------------------------------------------------------------------------
def test_two_things_at_one_time(home):
    home.plan("Dentist", "2027-01-04", hour="10:00")
    home.plan("Plumber", "2027-01-04", hour="10:59")
    home.plan("Haircut", "2027-01-04", hour="12:00")
    home.plan("Choir", "2027-01-05", hour="10:00")
    assert home.hints() == ["Dentist and Plumber are at about the same time"]


def test_a_thing_on_a_day_of_a_trip(home):
    home.plan("Oslo", "2027-01-05", until="2027-01-08")
    home.plan("Haircut", "2027-01-08")
    home.plan("Choir", "2027-01-09")
    assert home.hints() == ["Haircut falls into the days of Oslo"]


def test_a_trip_two_weeks_and_two_days_ahead(home):
    home.plan("Oslo", "2027-01-11", until="2027-01-14")
    home.plan("Bergen", "2026-12-30", until="2027-01-02")
    home.plan("Lisbon", "2027-01-15", until="2027-01-20")
    assert home.hints() == ["Bergen begins in 2 days", "Oslo begins in 14 days"]


def expiry(home, name, day, **more):
    home.fact(f"{name} is valid until {day}", about=name, kind="date:expiry", value=day, **more)


def test_a_paper_that_runs_out(home):
    expiry(home, "Tom passport", "2027-02-26")  # the 60th day
    expiry(home, "Bus pass", "2027-02-27")
    expiry(home, "Old card", "2026-12-27")
    home.fact("Issued on 2027-01-10", about="Lease", kind="date:issue", value="2027-01-10")
    assert home.hints() == ["memory: Tom passport runs out on 2027-02-26"]


def test_a_paper_that_runs_out_on_a_trip(home):
    home.plan("Oslo", "2027-01-05", until="2027-01-08")
    expiry(home, "Tom passport", "2027-01-08")
    assert home.hints() == ["memory: Tom passport runs out on 2027-01-08, during Oslo"]


def test_nothing_kept_gives_a_hint(home):
    home.plan("Pick up the ring", "2027-01-04", space="personal:owner", hour="10:00")
    home.plan("Dentist", "2027-01-04", hour="10:00")
    expiry(home, "Tom passport", "2027-01-20", space="personal")
    paper = home.paper("letter")
    expiry(home, "Lease", "2027-01-20", paper=paper)
    home.fact("The key is with Otto", paper=paper, person="member", space="personal")
    assert home.hints() == []


def bill(home, *sums, space="shared"):
    """A bill of every month whose papers gave these sums, the last one for the next days."""
    made = home.plan("Electricity", "2026-11-05", rule=Rule("monthly"), kind="due", source="document", said=False,
                     nudge=1)  # fmt: skip
    for number, (day, total) in enumerate(zip(("2026-11-05", "2026-12-05", "2027-01-05"), sums, strict=False), 1):
        paper = home.paper(f"bill{number}", space=space)
        home.fact(f"The bill is {total}", f"Total {total}", paper=paper, about=f"Bill {number}", kind="other:total",
                  value=total)  # fmt: skip
        home.conn.execute(
            "INSERT INTO extraction(id, evidence_id, text_hash, space_id, state, queued_at) "
            "VALUES (?, ?, 'h', ?, 'done', 1)",
            (number, paper, space),
        )
        home.conn.execute(
            "INSERT INTO filing(extraction_id, evidence_id, fresh, state, queued_at) VALUES (?, ?, 1, 'done', 1)",
            (number, paper),
        )
        home.conn.execute(
            "INSERT OR IGNORE INTO due_period(item_id, cycle, due_on, state, made_by, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'filing', 1, 1)",
            (made, day, day, "open" if number == len(sums) else "done"),
        )
        row = home.conn.execute("SELECT id FROM due_period WHERE item_id = ? AND cycle = ?", (made, day)).fetchone()[0]
        home.conn.execute(
            "INSERT INTO filing_effect(filing_id, kind, item_id, row_id, created_at) VALUES (?, 'period', ?, ?, 1)",
            (number, made, row),
        )
    return made


@pytest.mark.parametrize(
    ("sums", "told"),
    [
        (("80.00 EUR", "100.00 EUR", "120.00 EUR"), ["Electricity is 120 this time, the one before was 100"]),
        (("80.00 EUR", "100.00 EUR", "119.00 EUR"), []),
        (("80.00 EUR", "50.00 EUR", "40.00 EUR"), []),
    ],
)
def test_a_bill_a_fifth_above_the_last(home, sums, told):
    bill(home, *sums)
    assert home.hints() == told


def test_a_bill_on_a_paper_of_somebodys_own_gives_the_other_no_hint(home):
    bill(home, "80.00 EUR", "100.00 EUR", "150.00 EUR", space="personal:member")
    assert home.hints() == []


def test_a_sum_held_back_from_them_gives_no_hint(home):
    """While its keeper is asked, the others are told nothing of it (#1039)."""
    bill(home, "80.00 EUR", "100.00 EUR")
    key = home.conn.execute("SELECT key FROM fact ORDER BY id DESC LIMIT 1").fetchone()[0]
    home.says("that sum only for me", "member")
    row, now = home.conn.execute("SELECT MAX(id) FROM host_message").fetchone()[0], home.now[0]
    home.conn.execute(
        "INSERT INTO host_tool_effect(host_message_id, tool, arguments_sha256, result, run_id, done_at) "
        "VALUES (?, 'remember', 'x', ?, 'r', ?)", (row, json.dumps({WAS: hold("member", now, [key])}), now),
    )  # fmt: skip
    assert home.hints() == []
    assert len(home.hints("member")) == 1


# ---- lately ----------------------------------------------------------------------------------------------------------
def test_what_came_lately(home):
    made = home.plan("Dentist", "2027-01-04")
    reminder = home.reminder(made, "08:00")
    for person, slot, came, when in (
        ("owner", "a", "left", "2026-12-20 11:00"), ("owner", "b", "told", "2026-12-21 11:00"),
        ("owner", "c", "shown", "2026-12-22 11:00"), ("member", "a", "waiting", "2026-12-22 11:00"),
        ("owner", "old", "told", "2026-12-13 11:00"),
    ):  # fmt: skip
        one = home.conn.execute("INSERT INTO round(person_id, slot, state, queued_at) VALUES (?, ?, 'done', 1)",
                                (person, slot)).lastrowid  # fmt: skip
        key = "item:99" if slot == "old" else f"item:{made}"
        home.conn.execute("INSERT INTO round_matter VALUES (?, ?, '1', ?, ?)", (one, key, came, at(when)))
    firing = home.conn.execute(
        "INSERT INTO reminder_firing(reminder_id, version, occurrence, due_at, state, created_at) "
        "VALUES (?, 1, 'x', 1, 'sent', 1)", (reminder,)
    ).lastrowid  # fmt: skip
    for key, chat, day in (
        (f"reminder:{firing}:owner", CHATS["owner"], "2026-12-26"), (f"reminder:{firing}:owner:1", CHATS["owner"],
        "2026-12-27"), ("week_summary:1", CHATS["owner"], "2026-12-21"), ("week_summary:2", CHATS["member"],
        "2026-12-21"), ("reply:1", CHATS["owner"], "2026-12-21"), ("nudge:owner:x", CHATS["owner"], "2026-12-01"),
    ):  # fmt: skip
        home.conn.execute(
            "INSERT INTO outbound(idempotency_key, origin, method, chat_id, payload, state, created_at, updated_at, "
            "bot) VALUES (?, 'core', 'sendMessage', ?, '{}', 'CONFIRMED', ?, 't', 'family')",
            (key, chat, f"{day}T08:00:00+00:00"),
        )
    found = lately(home.conn, "owner", CHATS["owner"], home.clock(), ZONE)
    assert [(one.key, one.came, one.day.isoformat()) for one in found] == [
        (f"item:{made}", "told", "2026-12-21"),
        (None, "week_summary", "2026-12-21"),
        (f"item:{made}", "reminder", "2026-12-27"),
    ]


def test_the_names_are_those_of_the_config(home):
    assert set(NAMES) == {member.person_id for member in home.cfg.members}
    assert matters.visible_spaces("owner") == ("shared", "personal:owner")
    assert periods.HORIZON_DAYS >= 30  # a bill's rows stand as far ahead as the picture looks
