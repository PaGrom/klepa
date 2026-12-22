"""#729: a bill that is paid is said to be paid wherever its day can still be read: the week, a fact, its document."""

from datetime import date
from zoneinfo import ZoneInfo

import pytest

from klepa_core import matters, periods
from klepa_core.recurrence import Rule
from klepa_core.week import Week
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture)
from test_plan_tools import box  # noqa: F401  (a fixture)
from test_tools import NOW, store

ZONE = ZoneInfo("Europe/Berlin")  # NOW is Friday 2027-01-15, 09:00 there
OWNER, MEMBER = 111111, 222222


@pytest.fixture
def scene(box, core_db):  # noqa: F811
    cfg, conn, _ = core_db
    tools = box[0]
    members = {member.person_id: member for member in cfg.members}
    tools.week = Week(conn, tools.reminders.outbox, cfg.locale, members, ZONE, tools.reminders.quiet, True,
                      tools.reminders.events, clock=lambda: NOW)  # fmt: skip
    turn(box, OWNER, "run-1", "what is on this week?", 10)
    turn(box, MEMBER, "run-2", "what is on this week?", 20)
    return box


def bill(conn, text="heating", *, day="2027-01-16", space="shared", creator="owner"):
    """A bill due that day, as a filing leaves it: (item, its period)."""
    due = date.fromisoformat(day)
    item = matters.new_item(conn, space_id=space, created_by=creator, text=text, on_date=due,
                            rule=Rule("monthly", day=due.day), todo=True, kind="due", now=NOW,
                            source="document")  # fmt: skip
    matters.update_item(conn, item, NOW, nudge=1)
    periods.ensure_rows(conn, date(2027, 1, 15), ZONE, NOW)
    row = conn.execute("SELECT id FROM due_period WHERE item_id = ? AND due_on = ?", (item, day)).fetchone()
    return item, periods.add_row(conn, item, due, due, None, "rule", NOW) if row is None else int(row[0])


def fact(conn, record="bill", *, key="k1", day="2027-01-16", space="shared", kind="date.payment_due"):
    conn.execute(
        "INSERT INTO fact(key, version, space_id, statement, field_kind, field_value, source_kind, source_evidence_id, "
        "source_page, quote, status, derived_under_external, created_by, created_at) "
        "VALUES (?, 1, ?, 'Heating: pay by the 16th', ?, ?, 'record', ?, 1, 'by the 16th', 'extracted', 1, 'core', ?)",
        (key, space, kind, day, record, NOW),
    )


def filed(conn, record, *effects):
    """The record's filing, which made or found these (item, period)."""
    extraction = conn.execute(
        "INSERT INTO extraction(evidence_id, text_hash, space_id, state, queued_at) "
        "VALUES (?, 'h', 'shared', 'done', ?)",
        (record, NOW),
    ).lastrowid
    conn.execute("INSERT INTO filing(extraction_id, evidence_id, fresh, state, queued_at, ended_at) "
                 "VALUES (?, ?, 1, 'done', ?, ?)", (extraction, record, NOW, NOW))  # fmt: skip
    for item, row in effects:
        conn.execute("INSERT INTO filing_effect(filing_id, kind, item_id, row_id, created_at) "
                     "VALUES (?, 'added', ?, ?, ?)", (extraction, item, row, NOW))  # fmt: skip


def pay(scene, item, row):
    assert call(scene, "done", {"id": f"i{item}", "row": f"p{row}"})["status"]


def recalled(scene, run_id="run-1"):
    [item] = call(scene, "recall", {"about": "heating"}, run_id=run_id)["items"]
    return item


def recall_say(scene):
    return call(scene, "recall", {"about": "heating"})["say"]


PAID = [{"text": "heating", "due_on": "2027-01-16", "paid_on": "2027-01-15"}]


def test_the_week_says_what_of_it_is_paid(scene):
    conn = scene[0].conn
    item, row = bill(conn)
    assert "paid" not in call(scene, "week", {})
    pay(scene, item, row)
    week = call(scene, "week", {})
    assert week["paid"] == PAID
    assert not any(each["text"] == "heating" for each in week["items"])
    assert "paid" in week["say"]


def test_the_week_names_a_bill_paid_earlier_in_it_and_no_other_weeks(scene):
    conn = scene[0].conn
    for text, day in (("water", "2027-01-11"), ("phone", "2027-01-10"), ("internet", "2027-01-18")):
        item, row = bill(conn, text, day=day)
        pay(scene, item, row)
    assert [each["text"] for each in call(scene, "week", {})["paid"]] == ["water"]


def test_another_members_own_bill_is_not_told_as_paid(scene):
    conn = scene[0].conn
    item, row = bill(conn, "gift", space="personal:owner")
    pay(scene, item, row)
    assert "paid" in call(scene, "week", {})
    assert "paid" not in call(scene, "week", {}, run_id="run-2")


@pytest.mark.parametrize("by_fact", [True, False])
def test_a_deadline_that_is_paid_is_recalled_as_paid(scene, by_fact):
    conn = scene[0].conn
    store(conn, "bill", "owner", "heating.pdf")
    fact(conn)
    item, row = bill(conn)
    if by_fact:
        matters.update_item(conn, item, NOW, fact_key="k1", fact_version=1)
    else:
        filed(conn, "bill", (item, row))
    assert "paid" not in recalled(scene)
    pay(scene, item, row)
    assert recalled(scene)["paid"] == PAID
    found = call(scene, "search", {"query": "heating"})
    assert found["facts"][0]["paid"] == PAID
    call(scene, "done", {"id": f"i{item}", "row": f"p{row}", "undo": True})
    assert "paid" not in recalled(scene)


def test_the_document_of_a_paid_bill_says_so(scene):
    conn = scene[0].conn
    store(conn, "bill", "owner", "heating.pdf")
    item, row = bill(conn)
    filed(conn, "bill", (item, row))
    assert "paid" not in call(scene, "get", {"id": "bill"})
    pay(scene, item, row)
    assert call(scene, "get", {"id": "bill"})["paid"] == PAID
    assert call(scene, "search", {"query": "heating"})["results"][0]["paid"] == PAID


def test_nothing_is_called_paid_while_a_bill_of_that_day_is_open(scene):
    """One paper with two bills: one paid is not both."""
    conn = scene[0].conn
    store(conn, "bill", "owner", "heating.pdf")
    fact(conn)
    first, second = bill(conn), bill(conn, "water")
    filed(conn, "bill", first, second)
    pay(scene, *first)
    assert "paid" not in recalled(scene)
    assert "paid" not in call(scene, "get", {"id": "bill"})
    pay(scene, *second)
    assert [each["text"] for each in recalled(scene)["paid"]] == ["heating", "water"]


def test_another_bill_of_the_same_day_or_another_day_of_the_bill_does_not_count(scene):
    conn = scene[0].conn
    store(conn, "bill", "owner", "heating.pdf")
    fact(conn, day="2027-02-16")  # the next period, still open
    item, row = bill(conn)
    filed(conn, "bill", (item, row))
    other = bill(conn, "water")
    pay(scene, item, row)
    pay(scene, *other)
    assert "paid" not in recalled(scene)


def test_a_fact_of_the_familys_does_not_tell_of_anothers_own_bill(scene):
    conn = scene[0].conn
    store(conn, "bill", "owner", "heating.pdf")
    fact(conn)
    item, row = bill(conn, "a surprise", space="personal:owner")
    matters.update_item(conn, item, NOW, fact_key="k1", fact_version=1)
    pay(scene, item, row)
    assert "paid" in recalled(scene)
    assert "paid" not in recalled(scene, run_id="run-2")


def one_off(conn, text="invoice", *, day="2027-01-16", kind="due"):
    return matters.new_item(conn, space_id="shared", created_by="owner", text=text, on_date=date.fromisoformat(day),
                            rule=Rule("once"), todo=True, kind=kind, now=NOW, source="document")  # fmt: skip


def test_a_one_off_invoice_that_is_done_is_said_to_be_done(scene):
    """It has no period and no mark of a bill, so Core says done, not paid: it guesses nothing from the text."""
    conn = scene[0].conn
    store(conn, "bill", "owner", "heating.pdf")
    fact(conn)
    item = one_off(conn)
    filed(conn, "bill", (item, None))
    for given in (recalled(scene), call(scene, "get", {"id": "bill"}), call(scene, "week", {})):
        assert not {"done", "paid"} & set(given)
    call(scene, "done", {"id": f"i{item}"})
    done = [{"text": "invoice", "due_on": "2027-01-16", "done_on": "2027-01-15"}]
    for given in (recalled(scene), call(scene, "get", {"id": "bill"}), call(scene, "week", {})):
        assert given["done"] == done
        assert "paid" not in given
    assert "never that it is still to" in recall_say(scene)
    call(scene, "done", {"id": f"i{item}", "undo": True})
    assert "done" not in recalled(scene)


def test_a_bill_that_became_an_event_is_not_called_paid(scene):
    conn = scene[0].conn
    item, row = bill(conn)
    pay(scene, item, row)
    matters.update_item(conn, item, NOW, kind="event")
    assert "paid" not in call(scene, "week", {})


def test_a_fact_without_a_day_is_as_its_document(scene):
    conn = scene[0].conn
    store(conn, "bill", "owner", "heating.pdf")
    fact(conn, kind="amount", day="120 EUR")
    item, row = bill(conn)
    filed(conn, "bill", (item, row))
    assert "paid" not in recalled(scene)
    pay(scene, item, row)
    assert recalled(scene)["paid"] == PAID


def test_an_extraction_reads_the_document_as_it_is(scene):
    conn = scene[0].conn
    store(conn, "bill", "owner", "heating.pdf")
    item, row = bill(conn)
    filed(conn, "bill", (item, row))
    pay(scene, item, row)
    turn(scene, OWNER, "run-3", "", 30)
    message = conn.execute("SELECT host_message_id FROM host_run WHERE run_id = 'run-3'").fetchone()[0]
    conn.execute("UPDATE extraction SET state = 'running', host_message_id = ?", (message,))
    assert "paid" in call(scene, "get", {"id": "bill"})
    conn.execute("UPDATE host_run SET sender_id = 999 WHERE run_id = 'run-3'")
    scene[0].readers = frozenset({999})
    assert "paid" not in call(scene, "get", {"id": "bill"}, run_id="run-3")


@pytest.mark.parametrize("state", ["cancelled", "event"])
def test_a_dropped_thing_or_an_event_is_not_called_done(scene, state):
    conn = scene[0].conn
    store(conn, "bill", "owner", "heating.pdf")
    fact(conn)
    item = one_off(conn, kind="event" if state == "event" else "due")
    filed(conn, "bill", (item, None))
    if state == "event":
        matters.close(conn, item, "2027-01-16", "owner", NOW)
    else:
        matters.set_state(conn, item, "cancelled", NOW)
    assert "done" not in recalled(scene)
    assert "done" not in call(scene, "get", {"id": "bill"})


def test_a_bill_filed_without_its_period_stands_for_its_first(scene):
    """A filing names the period only when the model gives one."""
    conn = scene[0].conn
    store(conn, "bill", "owner", "heating.pdf")
    fact(conn)
    fact(conn, key="k2", day="2027-02-16")
    item, first = bill(conn)
    filed(conn, "bill", (item, None))
    second = conn.execute("SELECT id FROM due_period WHERE item_id = ? AND due_on = '2027-02-16'", (item,)).fetchone()
    pay(scene, item, first)
    assert call(scene, "get", {"id": "bill"})["paid"] == PAID  # the next month's period is not this paper's
    assert [each.get("paid") for each in call(scene, "recall", {"about": "heating"})["items"]] == [None, PAID]
    pay(scene, item, int(second[0]))
    days = [each["paid"][0]["due_on"] for each in call(scene, "recall", {"about": "heating"})["items"]]
    assert days == ["2027-02-16", "2027-01-16"]


def test_the_model_is_told_that_what_is_paid_wins_and_only_then(scene):
    conn = scene[0].conn
    store(conn, "bill", "owner", "heating.pdf")
    fact(conn)
    item, row = bill(conn)
    filed(conn, "bill", (item, row))
    asked = [("recall", {"about": "heating"}), ("search", {"query": "heating"}), ("get", {"id": "bill"})]
    assert not any("say" in call(scene, tool, params) for tool, params in asked)
    pay(scene, item, row)
    assert all("never that it is still to" in call(scene, tool, params)["say"] for tool, params in asked)
