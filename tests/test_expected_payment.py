"""#1046: "The next payment is scheduled for 30 January", a day no paper gave: Core had worked it out from the repeat,
and told it like a day from a bill. Now what only follows from the repeat is told as expected."""

from dataclasses import replace
from datetime import date
from types import SimpleNamespace

import pytest

from klepa_core import matters
from klepa_core.host.instruction import instruction
from klepa_core.host.served import AWAITED, EXPECTED
from klepa_core.host.tools import TOOLS
from klepa_core.nudges import Nudges
from klepa_core.recurrence import Rule
from klepa_core.week import Week, WeekItem
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture)
from test_paid_said import OWNER, ZONE, bill, scene  # noqa: F401  (a fixture)
from test_plan_tools import box, rows  # noqa: F401  (a fixture)
from test_tools import NOW, store


def filed(conn, item, quote="Last day to pay: 16.01.2027", *, repeat=None, value="2027-01-16"):
    """The paper the bill was filed from, with the fact of its day."""
    store(conn, "paper", "owner", "Electricity.pdf")
    extraction = conn.execute(
        "INSERT INTO extraction(evidence_id, text_hash, space_id, state, queued_at) VALUES ('paper', 'h', 'shared', "
        "'done', ?)", (NOW,)
    ).lastrowid  # fmt: skip
    conn.execute(
        "INSERT INTO filing(extraction_id, evidence_id, fresh, state, queued_at) VALUES (?, 'paper', 1, 'done', ?)",
        (extraction, NOW),
    )
    conn.execute(
        "INSERT INTO filing_effect(filing_id, kind, item_id, created_at) VALUES (?, 'added', ?, ?)",
        (extraction, item, NOW),
    )
    conn.execute(
        "INSERT INTO fact(key, version, space_id, statement, field_kind, field_value, source_kind, source_evidence_id, "
        "source_page, quote, status, derived_under_external, created_by, created_at, repeat) VALUES ('k', 1, 'shared', "
        "'Pay by the 16th', 'date', ?, 'record', 'paper', 1, ?, 'extracted', 1, 'core', ?, ?)",
        (value, quote, NOW, repeat),
    )


def paid_bill(scene, **more):  # noqa: F811
    """January's period, given by the paper and paid; February's comes by the repeat."""
    conn = scene[0].conn
    item, january = bill(conn)
    conn.execute("UPDATE due_period SET made_by = 'filing' WHERE id = ?", (january,))
    filed(conn, item, **more)
    turn(scene, OWNER, "run-9", "paid", 99)
    return item, january, call(scene, "done", {"id": f"i{item}"}, run_id="run-9")


def shown(scene, item):  # noqa: F811
    turn(scene, OWNER, "run-8", "and the electricity?", 98)
    return shown_at(scene, item)


def shown_at(scene, item):  # noqa: F811
    """The bill as `matters` shows it, and what it is told to say of it."""
    found = call(scene, "matters", {}, run_id="run-8")
    return next(one for one in found["loose"] if one["id"] == f"i{item}") | {"say": found.get("say")}


def test_the_day_of_the_repeat_is_shown_as_expected(scene):  # noqa: F811
    item, january, _ = paid_bill(scene)
    view = shown(scene, item)
    assert [{key: one[key] for key in one if key != "label"} for one in view["rows"]] == [
        {"row": f"p{january}", "due_on": "2027-01-16", "state": "done"},
        {"row": f"p{january + 1}", "expected": "2027-02-16", "state": "open", "bill": "not come yet"},
    ]
    assert view["say"] == f"{EXPECTED}. {AWAITED}"
    turn(scene, OWNER, "run-7", "later", 97)
    scene[0].reminders.clock = lambda: NOW + 5 * 86400  # past the 16th: the next one is February's
    assert shown_at(scene, item)["next"] is None


def test_paid_names_no_later_period_as_open(scene):  # noqa: F811
    """ "January's reminders are unchanged", of reminders nobody was told about."""
    _, january, answer = paid_bill(scene)
    assert (answer["closed"], answer["open"]) == (f"p{january}", [])


@pytest.mark.parametrize(
    ("given", "say"),
    [  # a person's day is a fact, and still its paper is to come (#1285)
        (lambda conn, item: conn.execute("UPDATE item SET source = 'person' WHERE id = ?", (item,)), AWAITED),
        (lambda conn, item: conn.execute("UPDATE item SET person_at = ? WHERE id = ?", (NOW, item)), AWAITED),
        (lambda conn, item: conn.execute("UPDATE due_period SET made_by = 'filing' WHERE item_id = ?", (item,)), None),
    ],
)
def test_a_day_a_person_or_a_later_paper_gave_is_a_fact(scene, given, say):  # noqa: F811
    item, _, _ = paid_bill(scene)
    given(scene[0].conn, item)
    view = shown(scene, item)
    assert view["rows"][-1]["due_on"] == "2027-02-16"
    assert view["say"] == say


@pytest.mark.parametrize(
    ("value", "quote", "said"),
    [
        ("2027-01-16", "Please pay by 16.01.2027, and by the same day of every month after it", True),
        ("---16", "to be paid by the 16th", True),  # the value says it: a day of each month
        ("---05", "to be paid by the 5th", False),  # of another day
        ("2027-02-16", "second part by 16.02.2027", True),  # the paper names that very day
        ("2027-01-16", "Last day to pay: 16.01.2027", False),
        ("2027-01-16", "Monthly statement for December. Pay by 16.01.2027", False),
        ("2027-03-01", "Tariffs are reviewed every year on 1 March 2027", False),
    ],
)
def test_a_repeat_is_the_papers_only_when_its_words_say_so(scene, value, quote, said):  # noqa: F811
    """The model marks the day of any bill as repeating, so the mark alone tells nothing."""
    item, _, _ = paid_bill(scene, quote=quote, repeat="monthly", value=value)
    assert ("due_on" in shown(scene, item)["rows"][-1]) is said


def test_the_papers_own_day_is_a_fact_when_the_filing_gave_no_period(scene):  # noqa: F811
    conn = scene[0].conn
    item, january = bill(conn)
    filed(conn, item, value="2027-01-01", quote="Bill of 01.01.2027")
    assert conn.execute("SELECT made_by FROM due_period WHERE id = ?", (january,)).fetchone()[0] == "rule"
    view = shown(scene, item)
    assert view["rows"][0]["due_on"] == view["next"] == "2027-01-16"
    assert "expected" in view["rows"][1]  # and February's is not


def test_a_day_with_no_period_yet_is_a_guess_too(scene):  # noqa: F811
    """A yearly renewal with no morning message, long after its last one: no period is made so far ahead."""
    conn = scene[0].conn
    item = matters.new_item(conn, space_id="shared", created_by="owner", text="insurance", on_date=date(2026, 3, 10),
                            rule=Rule("yearly", month=3, day=10), todo=True, kind="due", now=NOW,
                            source="document")  # fmt: skip
    filed(conn, item, value="2026-03-10", quote="valid until 10.03.2026")
    view = shown(scene, item)
    assert (view["next"], view["expected"], view["say"]) == (None, "2027-03-10", EXPECTED)
    week = Week(conn, scene[0].outbox, scene[0].reminders.locale, scene[0].reminders.members, ZONE,
                scene[0].reminders.quiet, True, scene[0].reminders.events, clock=lambda: NOW)  # fmt: skip
    assert [one.expected for one in week.items("owner", date(2027, 3, 8), date(2027, 3, 14), left=False)] == [True]
    [late] = week.items("owner", date(2027, 3, 15), date(2027, 3, 21), left=True)
    assert (late.kind, late.expected) == ("left", True)
    assert "about 10.03 · insurance" in week.template([late], date(2027, 3, 15))


@pytest.mark.parametrize("paid", [True, False])
def test_a_period_that_is_there_speaks_for_its_day(scene, paid):  # noqa: F811
    """On 5 February: February's bill is paid early, or its paper gave the 18th; March has no period yet. "Do we still
    have to pay?" must not get "usually due about 16 February"."""
    item, january, _ = paid_bill(scene)
    conn = scene[0].conn
    if paid:
        matters.close(conn, item, "2027-02-16", "owner", NOW)
    else:
        conn.execute("UPDATE due_period SET due_on = '2027-02-18', made_by = 'filing' WHERE id = ?", (january + 1,))
    turn(scene, OWNER, "run-8", "do we still have to pay?", 98)
    scene[0].reminders.clock = lambda: NOW + 21 * 86400
    view = shown_at(scene, item)
    assert "expected" not in str(view["rows"])
    assert "expected" not in view
    assert (view["next"], view["say"]) == (None, None)
    assert view["rows"][-1]["state"] == ("done" if paid else "open")


@pytest.fixture
def ahead(scene):  # noqa: F811
    """On 14 February: the bill of the 16th is due in two days by the repeat, and no paper of it has come."""
    item, _, _ = paid_bill(scene)
    conn, reminders = scene[0].conn, scene[0].reminders
    today = date(2027, 2, 14)
    clock = lambda: NOW + 30 * 86400  # noqa: E731
    nudges = Nudges(
        conn, scene[0].outbox, reminders.locale, reminders.members, reminders, reminders.events, clock=clock
    )
    week = Week(conn, scene[0].outbox, reminders.locale, reminders.members, ZONE, reminders.quiet, True,
                reminders.events, clock=clock)  # fmt: skip
    return SimpleNamespace(item=item, conn=conn, today=today, nudges=nudges, week=week, locale=reminders.locale)


@pytest.mark.parametrize(
    ("day", "when"), [("2027-02-14", "due in 2 days"), ("2027-02-16", "due today"), ("2027-03-01", "13 days late")]
)
def test_the_mornings_message_is_as_firm_but_for_the_day(ahead, day, when):
    assert ahead.nudges.queue(day) == 1
    nudge = ahead.conn.execute("SELECT id FROM bill_nudge").fetchone()[0]
    text = ahead.nudges.turn_text(nudge)
    assert "usually due about 2027-02-16: no paper names the day" in text
    assert f"{when}, by the usual day, and not marked paid" in text


def test_core_names_a_guess_as_about_that_day(ahead):
    ahead.conn.execute("UPDATE due_period SET state = 'open'")
    assert ahead.nudges.line("owner", "heating", ahead.nudges.due_rows("owner", ahead.today)[ahead.item]) == (
        ahead.locale.text("nudge_periods").format(text="heating", periods="16.01 and about 16.02")
    )


def test_the_week_says_it_too(ahead):
    [item] = ahead.week.items("owner", ahead.today, date(2027, 2, 20), left=False)
    assert item.expected
    assert WeekItem.from_data(item.as_data(stored=True)) == item
    assert item.awaited  # no paper of it has come: it is in no line of its own (#1285)
    assert ahead.locale.text("week_expected").format(text="heating") not in ahead.week.template([item], ahead.today)
    text = ahead.week.template([replace(item, awaited=False)], ahead.today)
    assert ahead.locale.text("week_expected").format(text="heating") in text
    assert ahead.locale.text("week_deadline").format(text="heating") not in text


def test_what_is_no_bill_is_not_called_a_payment(ahead):
    texts = ahead.locale.texts | {"week_expected_other": "Usually, no payment: {text}"}
    ahead.week.locale = replace(ahead.locale, texts=texts)
    renewal = WeekItem("d7@2027-02-16", "due", date(2027, 2, 16), None, "insurance", expected=True)
    assert "Usually, no payment: insurance" in ahead.week.template([renewal], ahead.today)


def test_a_given_day_of_the_week_is_as_it_was(ahead):
    ahead.conn.execute("UPDATE due_period SET made_by = 'filing'")
    [item] = ahead.week.items("owner", ahead.today, date(2027, 2, 20), left=False)
    assert not item.expected
    assert "expected" not in item.as_data()


def test_it_costs_nothing_where_there_is_none():
    texts = [*(str(tool.spec()) for tool in TOOLS), instruction("en")]
    assert not [text for text in texts if "worked out from the repeat" in text]
    assert len(EXPECTED) < 200
