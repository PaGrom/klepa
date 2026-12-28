"""#1126: an annex of December gives the rent from 1 September. On that day, by the family's clock, it takes the place
of the rent that held until then; in anything but the plain case nothing changes."""

import asyncio
import functools
from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

import pytest

from helpers import OWNER, SPACES, reader_of
from klepa_core import next_value, restore
from klepa_core.events import EventLog
from klepa_core.matters import new_item
from klepa_core.schedule import DailyJob, Scheduler
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture)
from test_reader import NOW, extraction_run, read_document
from test_reader import remembered as answered

LEASE = "Lease of the flat. The monthly rent is 550 euro."
ANNEX = "Annex 1 to the lease of the flat. The monthly rent from 01.09.2027 is 600 euro."
SAYS = "The monthly rent from 01.09.2027 is 600 euro"
RENT = {"statement": "The rent is 550 euro", "quote": "The monthly rent is 550 euro", "about": "lease of the flat",
        "field": "number", "what": "monthly rent", "value": "550"}  # fmt: skip
NEXT = {"statement": "From 2027-09-01 the rent is 600 euro", "quote": SAYS, "about": "lease of the flat",
        "field": "number", "what": "next monthly rent", "value": "600"}  # fmt: skip
DAY = {"statement": "The new rent begins on 2027-09-01", "quote": SAYS, "about": "lease of the flat",
       "field": "date", "what": "next monthly rent", "value": "2027-09-01"}  # fmt: skip
BEFORE, ON = date(2027, 8, 31), date(2027, 9, 1)


@pytest.fixture
def home(mem):  # noqa: F811
    mem[0].readers = {reader_of(space): space for space in SPACES}
    turn(mem, OWNER, "run-1", "here is a paper", 10)
    papers = {"lease": (LEASE, "2026-01-01"), "annex": (ANNEX, "2026-12-01")}
    for name, (text, day) in papers.items():
        paper(mem, name, text, day)
    return mem


def paper(mem, name, text, day, **more):  # noqa: F811
    read_document(mem[0], name, text=text, **more)
    mem[0].conn.execute("UPDATE evidence SET received_at = ? WHERE id = ?", (f"{day}T10:00:00Z", name))


def read(mem, record, *facts, space="shared", number=1):  # noqa: F811
    run = f"ext-{record}-{number}"
    reading = extraction_run(mem[0].conn, record, space, run_id=run, text_hash=f"h{number}")
    answers = [answered(mem[0], record, call=f"c{at}", run=run, **fact) for at, fact in enumerate(facts)]
    mem[0].conn.execute("UPDATE extraction SET state = 'done' WHERE id = ?", (reading,))
    return [one["fact"].removeprefix("fact:") for one in answers]


def begin(mem, day=ON):  # noqa: F811
    return next_value.begin(mem[0].knowledge, day)


def now(mem):  # noqa: F811
    return {row[0]: row[1] for row in mem[0].conn.execute(
        "SELECT field_kind, field_value FROM fact WHERE superseded_by IS NULL AND status != 'hidden' "
        "AND conflict_with IS NULL AND field_kind NOT LIKE 'date%'")}  # fmt: skip


def rows(mem):  # noqa: F811
    return [tuple(row) for row in mem[0].conn.execute("SELECT * FROM fact ORDER BY id")]


BOTH = {"number:monthly rent": "550", "number:next monthly rent": "600"}
NEW = {"number:monthly rent": "600"}


def test_on_its_day_it_takes_the_place_of_the_old_one(home):
    [rent] = read(home, "lease", RENT)
    read(home, "annex", NEXT, DAY)
    assert begin(home, BEFORE) == 0
    assert now(home) == BOTH
    assert begin(home) == 1
    assert now(home) == NEW
    row = home[0].knowledge.fact(["shared"], rent)
    assert (row["version"], row["statement"], row["quote"], row["source_evidence_id"], row["status"]) == (
        2, NEXT["statement"], SAYS, "annex", "extracted")  # fmt: skip
    old = home[0].conn.execute("SELECT field_value FROM fact WHERE key = ? AND version = 1", (rent,)).fetchone()
    assert old[0] == "550"  # it stays in the history


def test_the_next_day_changes_nothing_more(home):
    read(home, "lease", RENT)
    read(home, "annex", NEXT, DAY)
    begin(home)
    before = rows(home)
    assert begin(home, date(2027, 9, 2)) == 0
    assert rows(home) == before


def test_a_day_core_did_not_run_is_made_up_for(home):
    read(home, "lease", RENT)
    read(home, "annex", NEXT, DAY)
    assert begin(home, date(2027, 9, 9)) == 1
    assert now(home) == NEW


def test_the_day_is_the_familys(home):
    """Half past midnight in Belgrade is still the day before in UTC."""
    read(home, "lease", RENT)
    read(home, "annex", NEXT, DAY)
    at = [datetime(2027, 8, 31, 21, 59, tzinfo=UTC).timestamp()]
    conn = home[0].conn
    jobs = [DailyJob("next_values", next_value.BEGIN_AT, functools.partial(next_value.on_day, home[0].knowledge))]
    scheduler = Scheduler(conn, "Europe/Belgrade", jobs, EventLog(conn), clock=lambda: at[0])
    asyncio.run(scheduler.run_due())
    assert now(home) == BOTH
    at[0] = datetime(2027, 9, 1, 0, 30, tzinfo=ZoneInfo("Europe/Belgrade")).timestamp()
    asyncio.run(scheduler.run_due())
    assert now(home) == NEW
    assert time(3, 0) > next_value.BEGIN_AT


def test_a_long_name_that_lost_its_end_is_known(home):
    long = {"what": "monthly fee for the garage and the cellar"}  # 41 letters: cut at 40, and with "next" sooner
    read(home, "lease", RENT | long)
    read(home, "annex", NEXT | {"what": f"next {long['what']}"}, DAY | {"what": f"next {long['what']}"})
    assert begin(home) == 1
    assert list(now(home).values()) == ["600"]


def test_a_persons_own_word_is_not_replaced(home):
    turn(home, OWNER, "run-0", "the monthly rent is 550 euro", 9)
    said = {**RENT, "quote": "monthly rent is 550 euro"}
    own = call(home, "remember", said, run_id="run-0")["fact"].removeprefix("fact:")
    read(home, "annex", NEXT, DAY)
    begin(home)
    row = home[0].knowledge.fact(["shared"], own)
    assert (row["field_value"], row["status"]) == ("550", "confirmed")
    beside = home[0].conn.execute("SELECT field_value, field_kind FROM fact WHERE conflict_with = ? "
                                  "AND superseded_by IS NULL", (row["id"],)).fetchall()  # fmt: skip
    assert [tuple(one) for one in beside] == [("600", "number:monthly rent")]
    before = rows(home)
    assert begin(home, date(2027, 9, 2)) == 0
    assert rows(home) == before


def unchanged(home):
    before = rows(home)
    assert begin(home) == 0
    assert rows(home) == before


@pytest.mark.parametrize("gone", [0, 1])
def test_a_forgotten_one_changes_nothing(home, gone):
    """The next value, or its day."""
    read(home, "lease", RENT)
    key = read(home, "annex", NEXT, DAY)[gone]
    call(home, "forget", {"item": f"fact:{key}"})
    unchanged(home)


def test_the_forgotten_old_value_is_not_brought_back(home):
    [rent] = read(home, "lease", RENT)
    read(home, "annex", NEXT, DAY)
    call(home, "forget", {"item": f"fact:{rent}"})
    unchanged(home)


@pytest.mark.parametrize(
    "facts",
    [
        [NEXT],  # no day
        [NEXT, DAY | {"what": "next deposit"}],  # a day of another name
        [NEXT, DAY | {"about": "lease of the garage"}],  # of another thing
        [NEXT | {"about": "lease of the garage"}, DAY | {"about": "lease of the garage"}],
        [NEXT | {"what": "next deposit"}, DAY | {"what": "next deposit"}],  # nothing holds today
        [NEXT | {"field": "id"}, DAY],  # another kind of value
        [DAY],
    ],
)
def test_anything_but_the_plain_case_changes_nothing(home, facts):
    read(home, "lease", RENT)
    read(home, "annex", *facts)
    unchanged(home)


def test_a_day_of_an_older_paper_does_not_begin_a_newer_value(home):
    """The second annex's day was not read: the first one's says nothing of it."""
    read(home, "lease", RENT)
    read(home, "annex", NEXT, DAY)
    paper(home, "second", "Annex 2. The monthly rent will be 650 euro.", "2027-08-01")
    read(home, "second", NEXT | {"statement": "The rent will be 650 euro", "value": "650",
                                 "quote": "The monthly rent will be 650 euro"})  # fmt: skip
    unchanged(home)


def test_a_newer_papers_value_stays(home):
    read(home, "lease", RENT)
    read(home, "annex", NEXT, DAY)
    paper(home, "newer", "The monthly rent is 580 euro.", "2027-08-01")
    read(home, "newer", RENT | {"statement": "The rent is 580", "quote": "The monthly rent is 580 euro",
                                "value": "580"})  # fmt: skip
    unchanged(home)


def test_a_newer_paper_that_says_the_same_leaves_one_value(home):
    """An invoice of August has the new rent already."""
    read(home, "lease", RENT)
    read(home, "annex", NEXT, DAY)
    paper(home, "invoice", "The monthly rent is 600 euro.", "2027-08-28")
    read(home, "invoice", RENT | {"statement": "The rent is 600", "quote": "The monthly rent is 600 euro",
                                  "value": "600"})  # fmt: skip
    begin(home)
    assert now(home) == NEW


def test_a_value_with_an_open_question_beside_it_changes_nothing(home):
    turn(home, OWNER, "run-0", "the monthly rent is 540 euro", 9)
    call(home, "remember", RENT | {"quote": "monthly rent is 540 euro", "statement": "It is 540", "value": "540"},
         run_id="run-0")  # fmt: skip
    read(home, "lease", RENT)
    read(home, "annex", NEXT, DAY)
    unchanged(home)


def test_what_is_held_back_waits(home, monkeypatch):
    read(home, "lease", RENT)
    key = read(home, "annex", NEXT, DAY)[0]
    monkeypatch.setattr("klepa_core.held.back", lambda *_, **__: {key: {"second"}})
    unchanged(home)


def test_reminders_on_either_hold(home):
    [rent] = read(home, "lease", RENT)
    following, day = read(home, "annex", NEXT, DAY)
    items = [
        new_item(home[0].conn, space_id="shared", created_by="owner", text="rent", on_date=ON, rule=None, todo=False,
                 fact=(key, 1), now=NOW)
        for key in (rent, following, day)
    ]  # fmt: skip
    begin(home)
    on = [tuple(home[0].conn.execute("SELECT fact_key, state FROM item WHERE id = ?", (one,)).fetchone())
          for one in items]  # fmt: skip
    assert on == [(rent, "open"), (rent, "open"), (day, "open")]
    for key, _ in on:
        assert home[0].knowledge.fact(["shared"], key) is not None


def test_a_private_paper_stays_private(home):
    paper(home, "my-lease", LEASE, "2026-01-01", private=True)
    paper(home, "my-annex", ANNEX, "2026-12-01", private=True)
    read(home, "my-lease", RENT, space="personal:owner")
    read(home, "my-annex", NEXT, DAY, space="personal:owner")
    assert begin(home) == 1
    spaces = {row[0] for row in home[0].conn.execute("SELECT space_id FROM fact")}
    assert spaces == {"personal:owner"}
    assert now(home) == NEW


def test_the_annex_read_again_after_its_day_leaves_one_value(home):
    read(home, "lease", RENT)
    read(home, "annex", NEXT, DAY)
    begin(home)
    read(home, "annex", NEXT, DAY, number=2)
    begin(home, date(2027, 9, 2))
    assert now(home) == NEW


def test_a_broken_row_stops_no_other(home, monkeypatch):
    read(home, "lease", RENT, RENT | {"about": "lease of the garage"})
    read(home, "annex", NEXT, DAY)
    paper(home, "garage", ANNEX, "2026-12-02")
    read(home, "garage", NEXT | {"about": "lease of the garage"}, DAY | {"about": "lease of the garage"})
    remember = home[0].knowledge.remember

    def broken(**given):
        if given["source"].evidence_id == "annex":
            raise TypeError("the rent is 600")
        return remember(**given)

    monkeypatch.setattr(home[0].knowledge, "remember", broken)
    assert begin(home) == 1
    [failed] = home[0].conn.execute("SELECT data FROM event_log WHERE kind = 'next_value_failed'").fetchall()
    assert "TypeError" in failed[0]
    assert "600" not in failed[0]


def test_what_is_forgotten_after_its_day_is_so_after_a_restore(home):
    """The backup is from before the day: there the value still has its own row."""
    [rent] = read(home, "lease", RENT)
    read(home, "annex", NEXT, DAY)
    conn = home[0].conn
    backup = [dict(row) for row in conn.execute("SELECT * FROM fact")]
    begin(home)
    call(home, "forget", {"item": f"fact:{rent}"})
    entry = dict(conn.execute("SELECT * FROM privacy_journal ORDER BY seq DESC LIMIT 1").fetchone())
    conn.execute("DELETE FROM fact")
    for row in backup:
        conn.execute(f"INSERT INTO fact({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))
    assert now(home) == BOTH
    assert restore._apply(conn, entry) == "applied"
    assert now(home) == {}


def test_to_forget_the_old_value_leaves_the_next_after_a_restore_too(home):
    [rent] = read(home, "lease", RENT)
    read(home, "annex", NEXT, DAY)
    call(home, "forget", {"item": f"fact:{rent}"})
    entry = dict(home[0].conn.execute("SELECT * FROM privacy_journal ORDER BY seq DESC LIMIT 1").fetchone())
    restore._apply(home[0].conn, entry)
    assert now(home) == {"number:next monthly rent": "600"}


def test_a_value_that_waits_for_good_closes_nothing_they_opened(home):
    paper(home, "my-lease", LEASE, "2027-01-01", private=True)  # it came after its annex
    paper(home, "my-annex", ANNEX, "2026-12-01", private=True)
    [rent] = read(home, "my-lease", RENT, space="personal:owner")
    for fact in (NEXT, DAY):
        call(home, "remember", fact | {"record": "my-annex", "private": True})
    home[0].knowledge.asked_to_keep("owner", rent)
    before = [tuple(row) for row in home[0].conn.execute("SELECT * FROM keeping")]
    unchanged(home)
    said = home[0].conn.execute("SELECT COUNT(*) FROM keeping_said s JOIN keeping k ON k.id = s.keeping_id "
                                "WHERE k.fact_key = ?", (rent,)).fetchone()  # fmt: skip
    assert said[0] == 0
    assert [tuple(row) for row in home[0].conn.execute("SELECT * FROM keeping")] == before


def test_a_paper_without_its_text_stops_no_other(home):
    read(home, "lease", RENT, RENT | {"about": "lease of the garage"})
    read(home, "annex", NEXT, DAY)
    paper(home, "garage", ANNEX, "2026-12-02")
    read(home, "garage", NEXT | {"about": "lease of the garage"}, DAY | {"about": "lease of the garage"})
    home[0].conn.execute("DELETE FROM evidence_text WHERE evidence_id = 'annex'")
    assert begin(home) == 1
    assert sorted(row[0] for row in home[0].conn.execute(
        "SELECT field_value FROM fact WHERE superseded_by IS NULL AND field_kind = 'number:monthly rent'"
    )) == ["550", "600"]  # fmt: skip
