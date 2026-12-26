"""#1046: "The next payment is scheduled for 30 January", a day no paper gave: Core had worked it out from the repeat,
and told it like a day from a bill. Now what only follows from the repeat is told as expected."""

from datetime import date
from types import SimpleNamespace

import pytest

from klepa_core import periods
from klepa_core.host.instruction import instruction
from klepa_core.host.served import EXPECTED
from klepa_core.host.tools import TOOLS
from klepa_core.nudges import Nudges
from klepa_core.week import Week, WeekItem
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture)
from test_paid_said import OWNER, ZONE, bill, scene  # noqa: F401  (a fixture)
from test_plan_tools import box, rows  # noqa: F401  (a fixture)
from test_tools import NOW, store


def filed(conn, item, quote="Last day to pay: 16.01.2027", *, repeat=None):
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
        "'Pay by the 16th', 'date', '2027-01-16', 'record', 'paper', 1, ?, 'extracted', 1, 'core', ?, ?)",
        (quote, NOW, repeat),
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
    """The bill as `matters` shows it, and what it is told to say of it."""
    turn(scene, OWNER, "run-8", "and the electricity?", 98)
    found = call(scene, "matters", {}, run_id="run-8")
    return next(one for one in found["loose"] if one["id"] == f"i{item}") | {"say": found.get("say")}


def test_the_day_of_the_repeat_is_shown_as_expected(scene):  # noqa: F811
    item, january, _ = paid_bill(scene)
    view = shown(scene, item)
    assert [{key: one[key] for key in one if key != "label"} for one in view["rows"]] == [
        {"row": f"p{january}", "due_on": "2027-01-16", "state": "done"},
        {"row": f"p{january + 1}", "expected": "2027-02-16", "state": "open"},
    ]
    assert view["say"] == EXPECTED
    assert view["next"] != "2027-02-16"


def test_paid_names_no_later_period_as_open(scene):  # noqa: F811
    """ "January's reminders are unchanged", of reminders nobody was told about."""
    _, january, answer = paid_bill(scene)
    assert (answer["closed"], answer["open"]) == (f"p{january}", [])


@pytest.mark.parametrize(
    "given",
    [
        lambda conn, item: conn.execute("UPDATE item SET source = 'person' WHERE id = ?", (item,)),
        lambda conn, item: conn.execute("UPDATE item SET person_at = ? WHERE id = ?", (NOW, item)),
        lambda conn, item: conn.execute("UPDATE due_period SET made_by = 'filing' WHERE item_id = ?", (item,)),
    ],
)
def test_a_day_a_person_or_a_later_paper_gave_is_a_fact(scene, given):  # noqa: F811
    item, _, _ = paid_bill(scene)
    given(scene[0].conn, item)
    view = shown(scene, item)
    assert view["rows"][-1]["due_on"] == "2027-02-16"
    assert view["say"] is None


@pytest.mark.parametrize(
    ("quote", "said"),
    [
        ("Please pay by 16.01.2027, and by the same day of every month after it", True),
        ("Monthly fee, to be paid by the 16th", True),
        ("Last day to pay: 16.01.2027", False),
    ],
)
def test_a_repeat_is_the_papers_only_when_its_words_say_so(scene, quote, said):  # noqa: F811
    """The model marks the day of any bill as repeating, so the mark alone tells nothing."""
    item, _, _ = paid_bill(scene, quote=quote, repeat="monthly")
    assert ("due_on" in shown(scene, item)["rows"][-1]) is said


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


def test_the_mornings_message_does_not_call_it_due(ahead):
    assert ahead.nudges.queue(ahead.today.isoformat()) == 1
    nudge = ahead.conn.execute("SELECT id FROM bill_nudge").fetchone()[0]
    text = ahead.nudges.turn_text(nudge)
    assert "usually comes about 2027-02-16, and no paper for it has come yet" in text
    assert "due 2027" not in text
    assert "due in" not in text


def test_several_periods_are_named_by_the_month_when_nobody_gave_the_day(ahead):
    ahead.conn.execute("UPDATE due_period SET state = 'open'")
    assert ahead.nudges.line("heating", ahead.nudges.due_rows("owner", ahead.today)[ahead.item]) == (
        ahead.locale.text("nudge_periods").format(text="heating", periods="16.01 and February")
    )


def test_the_week_says_it_too(ahead):
    [item] = ahead.week.items("owner", ahead.today, date(2027, 2, 20), left=False)
    assert item.expected
    assert WeekItem.from_data(item.as_data()) == item
    text = ahead.week.template("owner", [item], ahead.today)
    assert ahead.locale.text("week_expected").format(text="heating") in text
    assert ahead.locale.text("week_deadline").format(text="heating") not in text


def test_a_given_day_of_the_week_is_as_it_was(ahead):
    ahead.conn.execute("UPDATE due_period SET made_by = 'filing'")
    [item] = ahead.week.items("owner", ahead.today, date(2027, 2, 20), left=False)
    assert not item.expected
    assert "expected" not in item.as_data()


def test_it_costs_nothing_where_there_is_none():
    texts = [*(str(tool.spec()) for tool in TOOLS), instruction("en")]
    assert not [text for text in texts if "worked out from the repeat" in text]
    assert len(EXPECTED) < 190
    assert periods.expected.__doc__
