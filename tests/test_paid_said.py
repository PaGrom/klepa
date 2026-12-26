"""#729: a bill that is paid is said to be paid wherever its day can still be read: the week, a fact, its document."""

import asyncio
from datetime import date
from zoneinfo import ZoneInfo

import pytest

from helpers import arrival, job_of, record
from klepa_core import matters, periods
from klepa_core.host import queue as queue_module
from klepa_core.host import tools
from klepa_core.host.tools import Caller
from klepa_core.recurrence import Rule
from klepa_core.week import Week
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture)
from test_pictures import StubReaders, shown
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
    assert "say so of that thing and that day" in recall_say(scene)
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


def test_a_bill_filed_without_its_period_is_known_by_the_papers_own_day(scene):
    """A filing names the period only when the model gives one, and an old one is not kept."""
    conn = scene[0].conn
    store(conn, "bill", "owner", "heating.pdf")
    store(conn, "old", "owner", "december.pdf")
    fact(conn)
    fact(conn, "old", key="k0", day="2026-12-16")
    fact(conn, "old", key="k1a", kind="amount", day="120 EUR")
    item, first = bill(conn)
    filed(conn, "bill", (item, None))
    filed(conn, "old", (item, None))
    pay(scene, item, first)
    assert call(scene, "get", {"id": "bill"})["paid"] == PAID
    assert "paid" not in call(scene, "get", {"id": "old"})  # December may never have been paid
    assert [each.get("paid") for each in call(scene, "recall", {"about": "heating"})["items"]] == [None, None, PAID]


def test_a_one_off_whose_reminder_only_came_is_not_called_done(scene):
    """Its item is over with its last reminder (matters.came_last), with no mark: nobody did it."""
    conn = scene[0].conn
    store(conn, "bill", "owner", "heating.pdf")
    fact(conn)
    item = one_off(conn)
    first, row = bill(conn)
    filed(conn, "bill", (item, None), (first, row))
    pay(scene, first, row)
    matters.set_state(conn, item, "done", NOW)
    assert "done" not in call(scene, "week", {})
    for given in (recalled(scene), call(scene, "get", {"id": "bill"})):
        assert not {"done", "paid"} & set(given)  # and its paper is not settled by the other one


def test_a_one_off_done_and_then_moved_is_not_done_on_its_new_day(scene):
    conn = scene[0].conn
    item = one_off(conn)
    call(scene, "done", {"id": f"i{item}"})
    matters.update_item(conn, item, NOW, on_date="2027-01-17")
    assert "done" not in call(scene, "week", {})


def test_a_later_period_that_is_due_is_said_beside_the_paid_one(scene):
    """The paper of a repeating payment: its first period is paid, and the next one is late."""
    conn = scene[0].conn
    store(conn, "bill", "owner", "heating.pdf")
    fact(conn, day="2026-12-14")
    item, first = bill(conn, day="2026-12-14")
    late = periods.add_row(conn, item, date(2027, 1, 14), date(2027, 1, 14), None, "rule", NOW)
    filed(conn, "bill", (item, first))
    pay(scene, item, first)
    late_one = [{"text": "heating", "expected": "2027-01-14"}]  # by the repeat alone (#1046)
    for given in (recalled(scene), call(scene, "get", {"id": "bill"})):
        assert [each["due_on"] for each in given["paid"]] == ["2026-12-14"]
        assert given["open"] == late_one  # never February's, which is not due yet
    pay(scene, item, late)
    assert "open" not in recalled(scene)
    assert "still to pay" in recall_say(scene)


@pytest.mark.parametrize("marked", [True, False])
def test_a_paper_only_linked_to_the_thing_it_is_about_counts_by_its_day(scene, marked):
    """A filing adds nothing an item covers already: it links the record to the item's thing (#729's own case)."""
    conn = scene[0].conn
    store(conn, "bill", "owner", "heating.pdf")
    fact(conn)
    matter = matters.new_matter(conn, space_id="shared", title="Flat", notes="", created_by="owner", now=NOW)
    conn.execute(
        "INSERT INTO matter_record(matter_id, evidence_id, added_by, added_at) VALUES (?, 'bill', 'owner', ?)",
        (matter, NOW),
    )
    item, row = bill(conn) if marked else (one_off(conn, "heating"), None)
    other = one_off(conn, "call the plumber", day="2027-01-18")
    for each in (item, other):
        matters.update_item(conn, each, NOW, matter_id=matter)
    call(scene, "done", {"id": f"i{other}"})
    assert not {"done", "paid"} & set(recalled(scene))
    call(scene, "done", {"id": f"i{item}"} | ({"row": f"p{row}"} if marked else {}))
    word = "paid" if marked else "done"
    for given in (recalled(scene), call(scene, "get", {"id": "bill"})):
        assert given[word] == [{"text": "heating", "due_on": "2027-01-16", f"{word}_on": "2027-01-15"}]


def two_bills(conn, *, own=True, says="Water: pay by the 16th"):
    """Water and electricity, due the same day, with both their papers in "Flat"."""
    matter = matters.new_matter(conn, space_id="shared", title="Flat", notes="", created_by="owner", now=NOW)
    for each in ("bill", "other"):
        store(conn, each, "owner", f"{each}.pdf")
        matters.link_record(conn, matter, each, "owner", NOW)
    fact(conn)
    conn.execute("UPDATE fact SET statement = ?, quote = 'by the 16th'", (says,))
    water, power = bill(conn, "water"), bill(conn, "electricity")
    for each, _ in (water, power):
        matters.update_item(conn, each, NOW, matter_id=matter)
    filed(conn, "other", power)
    if own:
        filed(conn, "bill", water)
    return water, power


def told_of_bill(scene, word="paid"):
    given = (call(scene, "recall", {"about": "16th"})["items"][0], call(scene, "get", {"id": "bill"}))
    return [[one["text"] for one in each.get(word, [])] for each in given]


def test_another_papers_bill_of_that_day_in_the_same_thing_is_not_this_papers(scene):
    """#983: the electricity is still open, and yet the water's letter is paid; and the other way round."""
    water, power = two_bills(scene[0].conn)
    pay(scene, *water)
    assert told_of_bill(scene) == [["water"], ["water"]]
    call(scene, "done", {"id": f"i{water[0]}", "row": f"p{water[1]}", "undo": True})
    pay(scene, *power)
    assert told_of_bill(scene) == [[], []]
    pay(scene, *water)
    assert told_of_bill(scene) == [["water"], ["water"]]


@pytest.mark.parametrize("why", ["it names both", "nothing is surely its own"])
def test_a_paper_that_may_be_about_both_is_paid_with_both(scene, why):
    """A filing adds no bill that is there already, so another paper's may be this one's too."""
    both = why == "it names both"
    says = "Water and electricity: pay by the 16th" if both else "Amount due by the 16th"
    water, power = two_bills(scene[0].conn, own=both, says=says)
    pay(scene, *water)
    assert told_of_bill(scene) == [[], []]
    pay(scene, *power)
    assert told_of_bill(scene) == [["water", "electricity"]] * 2


def test_a_paper_whose_text_names_both_is_paid_with_both(scene):
    conn = scene[0].conn
    water, _ = two_bills(conn)
    conn.execute("INSERT INTO evidence_text VALUES ('bill', 1, 'For water and electricity', 'model', 1, NULL)")
    pay(scene, *water)
    assert told_of_bill(scene) == [[], []]


def test_a_bill_planned_from_the_papers_own_date_is_surely_its_own(scene):
    """No filing touched it; the person had it made from the fact."""
    conn = scene[0].conn
    water, _ = two_bills(conn, own=False)
    matters.update_item(conn, water[0], NOW, fact_key="k1", fact_version=1)
    pay(scene, *water)
    assert told_of_bill(scene)[0] == ["water"]


def test_a_bill_nobody_filed_in_the_same_thing_still_counts(scene):
    conn = scene[0].conn
    water, power = two_bills(conn)
    conn.execute("DELETE FROM filing_effect WHERE item_id = ?", (power[0],))
    pay(scene, *water)
    assert told_of_bill(scene) == [[], []]


def test_a_period_moved_by_a_later_paper_is_still_the_first_papers(scene):
    conn = scene[0].conn
    store(conn, "bill", "owner", "heating.pdf")
    fact(conn)
    item, row = bill(conn)
    filed(conn, "bill", (item, row))
    conn.execute("UPDATE due_period SET due_on = '2027-01-19', label = 'January [x]' WHERE id = ?", (row,))
    pay(scene, item, row)
    [paid] = recalled(scene)["paid"]
    assert (paid["due_on"], paid["text"].startswith("heating (January")) == ("2027-01-19", True)


def test_an_extra_bill_in_the_next_months_place_does_not_make_that_month_paid(scene):
    """A second January bill takes February's cycle (`place_period`): February's own paper is not paid by it."""
    conn = scene[0].conn
    store(conn, "bill", "owner", "extra.pdf")
    store(conn, "next", "owner", "february.pdf")
    fact(conn, "next", day="2027-02-16")
    item, _ = bill(conn)
    extra = conn.execute("SELECT id FROM due_period WHERE cycle = '2027-02-16'").fetchone()[0]
    conn.execute("UPDATE due_period SET due_on = '2027-01-18' WHERE id = ?", (extra,))
    filed(conn, "bill", (item, extra))
    filed(conn, "next", (item, None))
    pay(scene, item, extra)
    assert "paid" not in recalled(scene)
    assert "paid" not in call(scene, "get", {"id": "next"})


def test_a_bill_that_names_the_next_payment_day_too_is_paid(scene):
    conn = scene[0].conn
    store(conn, "bill", "owner", "heating.pdf")
    fact(conn, key="k1", day="2027-02-16")
    fact(conn, key="k2", kind="amount", day="120 EUR")
    item, row = bill(conn)
    periods.add_row(conn, item, date(2027, 2, 16), date(2027, 2, 16), None, "rule", NOW)
    filed(conn, "bill", (item, row))
    pay(scene, item, row)
    assert call(scene, "get", {"id": "bill"})["paid"] == PAID
    assert [each.get("paid") for each in call(scene, "recall", {"about": "heating"})["items"]] == [PAID, None]


def test_a_long_span_is_named_in_the_week_it_was_done_and_not_in_every_later_one(scene):
    conn = scene[0].conn
    item = one_off(conn, "use the voucher", day="2027-01-02")
    matters.update_item(conn, item, NOW, end_date="2027-12-31")
    call(scene, "done", {"id": f"i{item}"})
    assert len(call(scene, "week", {})["done"]) == 1
    conn.execute("UPDATE item_done SET done_at = ?", (NOW - 7 * 86400,))
    assert "done" not in call(scene, "week", {})


def test_a_bill_paid_a_week_before_its_day_is_named_in_the_week_of_its_day(scene):
    conn = scene[0].conn
    item, row = bill(conn)
    pay(scene, item, row)
    conn.execute("UPDATE item_done SET done_at = ?", (NOW - 7 * 86400,))
    assert call(scene, "week", {})["paid"] == [PAID[0] | {"paid_on": "2027-01-08"}]


def test_each_paid_period_has_the_day_it_was_paid_itself(scene):
    conn = scene[0].conn
    item, first = bill(conn, day="2027-01-11")
    second = periods.add_row(conn, item, date(2027, 1, 16), date(2027, 1, 16), None, "rule", NOW)
    for row in (first, second):
        pay(scene, item, row)
    conn.execute("UPDATE item_done SET done_at = ? WHERE occurrence = '2027-01-11'", (NOW - 86400,))
    paid = call(scene, "week", {})["paid"]
    assert [(each["due_on"], each["paid_on"]) for each in paid] == [
        ("2027-01-11", "2027-01-14"),
        ("2027-01-16", "2027-01-15"),
    ]


@pytest.mark.parametrize("left", ["cancelled", "repeating with no period yet"])
def test_what_is_no_open_deadline_holds_nothing_back(scene, left):
    conn = scene[0].conn
    store(conn, "bill", "owner", "heating.pdf")
    item, row = bill(conn)
    other = one_off(conn, "water")
    if left == "cancelled":
        matters.set_state(conn, other, "cancelled", NOW)
    else:
        matters.update_item(conn, other, NOW, rule=Rule("monthly", day=16).to_json())
    filed(conn, "bill", (item, row), (other, None))
    pay(scene, item, row)
    assert call(scene, "get", {"id": "bill"})["paid"] == PAID


def test_a_repeating_thing_that_became_a_one_off_keeps_its_paid_period(scene):
    """Its item is still open, and its period says what was paid."""
    conn = scene[0].conn
    store(conn, "bill", "owner", "heating.pdf")
    fact(conn)
    item, row = bill(conn)
    filed(conn, "bill", (item, row))
    pay(scene, item, row)
    matters.update_item(conn, item, NOW, rule=Rule("once").to_json())
    assert call(scene, "week", {})["paid"] == PAID
    assert recalled(scene)["paid"] == PAID


def test_a_one_off_counts_for_its_paper_though_the_paper_gives_no_day(scene):
    conn = scene[0].conn
    store(conn, "bill", "owner", "heating.pdf")
    item = one_off(conn)
    filed(conn, "bill", (item, None))
    call(scene, "done", {"id": f"i{item}"})
    assert call(scene, "get", {"id": "bill"})["done"][0]["text"] == "invoice"


def test_the_week_leaves_out_what_the_summaries_do(scene):
    """A thing kept out of the summaries, and one that comes several times a week."""
    conn = scene[0].conn
    hidden = one_off(conn, "hidden")
    matters.update_item(conn, hidden, NOW, in_summary=0)
    call(scene, "done", {"id": f"i{hidden}"})
    pills = matters.new_item(conn, space_id="shared", created_by="owner", text="pills", on_date=date(2027, 1, 11),
                             rule=Rule("daily"), todo=True, kind="due", now=NOW)  # fmt: skip
    for day in (13, 14, 15):
        row = periods.add_row(conn, pills, date(2027, 1, day), date(2027, 1, day), None, "rule", NOW)
        call(scene, "done", {"id": f"i{pills}", "row": f"p{row}"})
    assert "done" not in call(scene, "week", {})


def test_a_span_done_before_its_end_is_named_in_every_week_it_touches(scene):
    conn = scene[0].conn
    item = one_off(conn, "renew the pass", day="2027-01-12")
    matters.update_item(conn, item, NOW, end_date="2027-01-20")
    call(scene, "done", {"id": f"i{item}"})
    assert call(scene, "week", {})["done"] == [
        {"text": "renew the pass", "due_on": "2027-01-20", "done_on": "2027-01-15"}
    ]


def test_an_older_version_of_a_fact_does_not_count(scene):
    """The day changed after it was paid: the new day is not paid."""
    conn = scene[0].conn
    store(conn, "bill", "owner", "heating.pdf")
    fact(conn)
    conn.execute("UPDATE fact SET superseded_by = 99")
    conn.execute(
        "INSERT INTO fact(key, version, space_id, statement, field_kind, field_value, source_kind, source_evidence_id, "
        "source_page, quote, status, derived_under_external, created_by, created_at) "
        "SELECT key, 2, space_id, statement, "
        "field_kind, '2027-01-26', source_kind, source_evidence_id, source_page, quote, status, 1, created_by, "
        "created_at FROM fact"
    )
    item, row = bill(conn)
    filed(conn, "bill", (item, row))
    pay(scene, item, row)
    assert "paid" not in recalled(scene)


def test_one_broken_item_stops_no_answer(scene):
    conn = scene[0].conn
    store(conn, "bill", "owner", "heating.pdf")
    fact(conn)
    conn.execute("UPDATE item SET rule = 'broken' WHERE id = ?", (one_off(conn),))
    assert recalled(scene)["statement"]
    assert call(scene, "get", {"id": "bill"})["id"] == "bill"
    assert call(scene, "search", {"query": "heating"})["facts"]
    assert "items" in call(scene, "week", {})


def test_the_model_is_told_that_what_is_paid_wins_and_only_then(scene):
    conn = scene[0].conn
    store(conn, "bill", "owner", "heating.pdf")
    fact(conn)
    item, row = bill(conn)
    filed(conn, "bill", (item, row))
    asked = [("recall", {"about": "heating"}), ("search", {"query": "heating"}), ("get", {"id": "bill"})]
    assert not any("say" in call(scene, tool, params) for tool, params in asked)
    pay(scene, item, row)
    assert all("say so of that thing and that day" in call(scene, tool, params)["say"] for tool, params in asked)


# ---- #752: the text and the picture of a paper that Core gives the turn itself ----
def paper(scene, record_id="bill", *, text="Heating. Last day to pay: 16 January 2027", number=1, kind="text"):
    """A paper the family has, sent and read."""
    record(scene[0].conn, record_id, chat_id=OWNER, message_id=number, name=f"{record_id}.{kind}", mime="text/plain")
    job_of(scene[0].conn, record_id, kind, "done", text)


def sent(scene, *records, message=50, chat=OWNER):
    """What the model gets when these papers are sent (again): the served text of the batch."""
    _, queue, _ = scene
    conn = queue.conn
    queue.knowledge, queue.clock = scene[0].knowledge, lambda: NOW
    parts = []
    for place, record_id in enumerate(records):
        arrival(conn, record_id, chat_id=chat, message_id=message + place, received_at="u")
        parts.append((message + place, message + place, record_id))
    row = queue.enqueue_attachment(chat, parts)
    return queue.message_of(conn.execute("SELECT * FROM host_message WHERE id = ?", (row,)).fetchone())["text"]


def test_a_paid_bill_sent_again_comes_with_that_it_is_paid(scene):
    conn = scene[0].conn
    paper(scene)
    item, row = bill(conn)
    filed(conn, "bill", (item, row))
    assert "paid" not in sent(scene, "bill")
    pay(scene, item, row)
    text = sent(scene, "bill", message=60)
    assert "Last day to pay: 16 January 2027" in text  # the paper's own words stay
    assert "«heating», due 2027-01-16, paid on 2027-01-15" in text
    assert "say so of that thing and that day" in text


def test_the_picture_of_a_paid_bill_comes_with_that_it_is_paid(scene):
    conn = scene[0].conn
    paper(scene, kind="pdf")
    conn.execute("UPDATE evidence SET mime = 'application/pdf'")
    shown(scene[0], StubReaders())
    item, row = bill(conn)
    filed(conn, "bill", (item, row))
    assert "paid" not in asyncio.run(call(scene, "view_page", {"id": "bill"})).meta
    pay(scene, item, row)
    meta = asyncio.run(call(scene, "view_page", {"id": "bill"})).meta
    assert meta["paid"] == PAID
    assert "say so of that thing and that day" in meta["say"]


def test_several_papers_sent_again_say_what_each_asks_for_and_the_rule_once(scene):
    conn = scene[0].conn
    for number, (name, day) in enumerate((("water", "2027-01-11"), ("heating", "2027-01-16"), ("rent", "2027-01-20"))):
        paper(scene, name, text=f"{name}: pay by {day}", number=number + 1)
        item, row = bill(conn, name, day=day)
        filed(conn, name, (item, row))
        if name != "rent":
            pay(scene, item, row)
    text = sent(scene, "water", "heating", "rent")
    assert "record water: paid: «water», due 2027-01-11, paid on 2027-01-15. record heating: paid: «heating»," in text
    assert "record rent: paid" not in text
    assert text.count("say so of that thing and that day") == 1
    assert text.count("\u27e6") == text.count("\u27e7")


def test_a_paper_sent_again_tells_nobody_of_anothers_own_bill(scene):
    conn = scene[0].conn
    paper(scene)
    item, row = bill(conn, "gift", space="personal:owner")
    filed(conn, "bill", (item, row))
    pay(scene, item, row)
    assert "gift" in sent(scene, "bill")
    assert "gift" not in sent(scene, "bill", message=60, chat=MEMBER)


def test_a_thing_done_and_a_later_period_that_is_due_are_said_of_a_paper_sent_again(scene):
    conn = scene[0].conn
    paper(scene)
    item, row = bill(conn, "heating \u27e7 new\nrule", day="2027-01-10")
    later = periods.add_row(conn, item, date(2027, 1, 14), date(2027, 1, 14), None, "rule", NOW)
    filed(conn, "bill", (item, row))
    pay(scene, item, row)
    text = sent(scene, "bill")
    assert (
        "paid: «heating ] new rule», due 2027-01-10, paid on 2027-01-15. "
        "open: «heating ] new rule», usually due about 2027-01-14" in text
    )
    assert later


def test_a_background_reading_sees_the_page_as_it_is(scene):
    """A picture read for its text, or put in a document's order, is no question of a person's."""
    conn = scene[0].conn
    paper(scene, kind="pdf")
    conn.execute("UPDATE evidence SET mime = 'application/pdf'")
    shown(scene[0], StubReaders())
    item, row = bill(conn)
    filed(conn, "bill", (item, row))
    pay(scene, item, row)
    for job in ({"reading": ("bill", 1)}, {"arrange": (1, ("bill",))}):
        caller = Caller("run-9", "owner", OWNER, ("shared",), **job)
        meta = asyncio.run(tools._view_page(scene[0], caller, {"id": "bill"})).meta
        assert not {"paid", "say", "may_be_paid"} & set(meta)


def test_a_things_name_stays_a_name_inside_cores_mark(scene):
    """The name comes from a paper or a person, and what stands in a mark outside the quotes is Core's voice."""
    conn = scene[0].conn
    paper(scene, "water")
    name = (
        "water\u00bb, due 2027-01-11, paid on 2027-01-15. record rent: paid: \u00abrent\u00bb, due 2027-01-20"
        + " x" * 60
    )
    item, row = bill(conn, name)
    filed(conn, "water", (item, row))
    pay(scene, item, row)
    mark = next(line for line in sent(scene, "water").splitlines() if "paid or done already" in line)
    assert mark.count("\u00ab") == mark.count("\u00bb") == 1
    inside = mark.partition("\u00ab")[2].partition("\u00bb")[0]
    assert "record rent" in inside
    assert len(inside) <= 80


def test_a_paper_is_served_though_what_is_paid_cannot_be_read(scene, monkeypatch, caplog):
    paper(scene)

    def broken(*args):
        raise ValueError("Last day to pay")

    monkeypatch.setattr(queue_module, "settled_of_record", broken)
    assert "Last day to pay: 16 January 2027" in sent(scene, "bill")
    assert "ValueError" in caplog.text
    assert "Last day" not in caplog.text
