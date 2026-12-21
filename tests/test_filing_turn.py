"""Bills PR 2a: the filing turn. A background turn on the record's space's reader files one record: its things, items,
bill periods and the payments it shows; Core forces the space, the bill's owner and the reminders' rules."""

from datetime import date

import pytest

from helpers import reader_of
from klepa_core import filing, matters, periods
from klepa_core.host.tools import ToolRefused
from klepa_core.recurrence import Rule
from test_memory_tools import call
from test_plan_tools import ZONE, box, mem  # noqa: F401  (fixtures)
from test_tools import NOW, store

BILL = {"text": "pay heating", "date": "2027-01-20", "repeat": {"kind": "monthly", "day": 20}, "kind": "due",
        "nudge": True}  # fmt: skip


def filing_run(conn, record, *, fresh=True, state="running", run_id="fil-1"):
    """A record's filing, its message in the record's reader chat, and the reader's registered turn for it."""
    space = conn.execute("SELECT space_id FROM evidence WHERE id = ?", (record,)).fetchone()[0]
    peer = reader_of(space)
    extraction = conn.execute(
        "INSERT INTO extraction(evidence_id, text_hash, space_id, state, queued_at) VALUES (?, 'h', ?, 'done', ?)",
        (record, space, NOW),
    ).lastrowid
    message = conn.execute(
        "INSERT INTO host_message(source_update_id, kind, chat_id, message_id, sender_id, date, created_at) "
        "VALUES (NULL, 'reading', ?, (SELECT COALESCE(MAX(message_id), 0) + 1 FROM host_message), ?, 1, ?)",
        (peer, peer, NOW),
    ).lastrowid
    conn.execute(
        "INSERT INTO filing(extraction_id, evidence_id, fresh, state, host_message_id, queued_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (extraction, record, int(fresh), state, message, NOW),
    )
    conn.execute(
        "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at, host_message_id, registered_at, "
        "expires_at) VALUES (?, 'boot', ?, ?, ?, ?, ?, ?)",
        (run_id, peer, peer, NOW, message, NOW, NOW + 600),
    )
    return extraction


@pytest.fixture
def fb(box):  # noqa: F811
    tools = box[0]
    tools.readers = {reader_of(space): space for space in ("shared", "personal:owner", "personal:member")}
    return box


def fcall(fb, tool, params, run_id="fil-1"):
    return call(fb, tool, params, run_id=run_id)


def effects(conn):
    return [tuple(row) for row in conn.execute("SELECT kind, item_id, row_id FROM filing_effect ORDER BY id")]


def test_a_filing_may_only_use_its_tools(fb):
    conn = fb[0].conn
    store(conn, "r1", "owner", "bill.pdf")
    filing_run(conn, "r1")
    for tool, params in (("search", {"query": "x"}), ("drop", {"id": "i1"}), ("week", {})):
        with pytest.raises(ToolRefused, match=r"^a filing may only file its record$"):
            fcall(fb, tool, params)
    conn.execute("UPDATE filing SET state = 'done'")
    with pytest.raises(ToolRefused, match=r"^the filing is over$"):
        fcall(fb, "matters", {})


def test_a_bill_from_a_shared_record_is_the_owners_and_nudged(fb):
    conn = fb[0].conn
    store(conn, "r1", "member", "bill.pdf")
    filing_run(conn, "r1")
    answer = fcall(fb, "plan", BILL | {"period": {"due_on": "2027-01-20", "label": "January"}})
    item = conn.execute("SELECT * FROM item").fetchone()
    assert (item["created_by"], item["nudge"], item["space_id"], item["kind"]) == ("owner", 1, "shared", "due")
    row = int(answer["period"]["row"][1:])
    assert effects(conn) == [("added", item["id"], row)]


def test_a_filing_item_goes_to_the_records_space(fb):
    conn = fb[0].conn
    store(conn, "own", "owner", "mine.pdf", private=True)
    filing_run(conn, "own")
    fcall(fb, "plan", {"text": "renew card", "date": "2027-03-01", "private": False})
    assert conn.execute("SELECT space_id FROM item").fetchone()[0] == "personal:owner"
    shared = matters.new_matter(conn, space_id="shared", title="Flat", notes="", created_by="owner", now=NOW)
    with pytest.raises(ToolRefused, match=r"^a filing's items go in its record's space$"):
        fcall(fb, "plan", {"text": "pay rent", "date": "2027-03-02", "matter": f"m{shared}"})


def test_a_shared_records_private_flag_is_ignored(fb):
    conn = fb[0].conn
    store(conn, "r1", "member", "visit.pdf")
    filing_run(conn, "r1")
    fcall(fb, "plan", {"text": "vet visit", "date": "2027-03-01", "todo": False, "private": True})
    assert conn.execute("SELECT space_id FROM item").fetchone()[0] == "shared"


def test_a_filing_reminder_by_time_is_refused(fb):
    conn = fb[0].conn
    store(conn, "r1", "owner", "visit.pdf")
    filing_run(conn, "r1")
    with pytest.raises(ToolRefused, match=r"^a filing sets reminders by part of the day$"):
        fcall(fb, "plan", {"text": "dentist", "date": "2027-02-01", "todo": False,
                           "remind": [{"days_before": 1, "time": "18:00"}]})  # fmt: skip
    assert conn.execute("SELECT COUNT(*) FROM item").fetchone()[0] == 0


def test_a_passed_moment_is_skipped_and_the_item_made(fb):
    conn = fb[0].conn
    store(conn, "r1", "owner", "visit.pdf")
    filing_run(conn, "r1")
    answer = fcall(fb, "plan", {"text": "dentist", "date": "2027-01-15", "time": "17:00", "todo": False,
                                "remind": [{"days_before": 1, "part": "evening"}]})  # fmt: skip
    assert answer["status"] == "planned"
    assert [entry["status"] for entry in answer["reminders"]] == ["skipped"]
    assert conn.execute("SELECT COUNT(*) FROM item").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM reminder").fetchone()[0] == 0


def test_a_silent_filing_sets_no_soon_moment(fb):
    conn = fb[0].conn
    store(conn, "r1", "owner", "pills.pdf")
    filing_run(conn, "r1", fresh=False)
    answer = fcall(fb, "plan", {"text": "give the dog its pill", "date": "2027-01-15",
                                "repeat": {"kind": "weekly", "weekdays": [4]}, "kind": "task",
                                "remind": [{"days_before": 0, "part": "morning"}]})  # fmt: skip
    assert answer["reminders"][0]["status"] == "set"
    first_at, start = conn.execute("SELECT first_at, start_date FROM reminder").fetchone()
    assert first_at is None
    assert start == "2027-01-15"
    assert "then" not in answer["reminders"][0]


def test_a_fresh_filing_keeps_its_soon_moment(fb):
    conn = fb[0].conn
    store(conn, "r1", "owner", "pills.pdf")
    filing_run(conn, "r1", fresh=True)
    fcall(fb, "plan", {"text": "give the dog its pill", "date": "2027-01-15",
                       "repeat": {"kind": "weekly", "weekdays": [4]}, "kind": "task",
                       "remind": [{"days_before": 0, "part": "morning"}]})  # fmt: skip
    assert conn.execute("SELECT first_at FROM reminder").fetchone()[0] is not None


def test_a_catchup_period_before_this_month_is_not_kept(fb):
    conn = fb[0].conn
    store(conn, "r1", "owner", "bill.pdf")
    filing_run(conn, "r1", fresh=False)
    answer = fcall(fb, "plan", BILL | {"period": {"due_on": "2026-12-20", "label": "December"}})
    assert answer["period"] == {"status": "not kept", "say": "before this month: not kept"}
    assert conn.execute("SELECT COUNT(*) FROM due_period WHERE due_on < '2027-01-01'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM item").fetchone()[0] == 1


def test_filing_done_needs_a_period(fb):
    conn = fb[0].conn
    store(conn, "bill", "owner", "bill.pdf")
    filing_run(conn, "bill")
    fcall(fb, "plan", BILL)
    with pytest.raises(ToolRefused, match=r"^a filing names the period it closes$"):
        fcall(fb, "done", {"id": "i1"})


def test_a_personal_receipt_closes_a_shared_bill(fb):
    conn = fb[0].conn
    item = matters.new_item(conn, space_id="shared", created_by="owner", text="pay heating", on_date=date(2027, 1, 20),
                            rule=Rule("monthly", day=20), todo=True, kind="due", now=NOW)  # fmt: skip
    matters.update_item(conn, item, NOW, nudge=1)  # a household bill: the family's, whoever pays it
    periods.ensure_rows(conn, date(2027, 1, 15), ZONE, NOW)
    row = conn.execute("SELECT id FROM due_period WHERE item_id = ?", (item,)).fetchone()[0]
    store(conn, "receipt", "member", "receipt.pdf", private=True)
    filing_run(conn, "receipt")
    answer = fcall(fb, "done", {"id": f"i{item}", "date": "2027-01-20"})
    assert answer["status"] == "done"
    assert conn.execute("SELECT evidence FROM item_done WHERE item_id = ?", (item,)).fetchone()[0] == "receipt"
    assert effects(conn) == [("closed", item, row)]
    assert conn.execute("SELECT COUNT(*) FROM matter_record").fetchone()[0] == 0


def test_a_personal_record_is_not_linked_to_a_shared_matter(fb):
    conn = fb[0].conn
    shared = matters.new_matter(conn, space_id="shared", title="Heating", notes="", created_by="owner", now=NOW)
    store(conn, "receipt", "member", "receipt.pdf", private=True)
    filing_run(conn, "receipt")
    answer = fcall(fb, "matter", {"id": f"m{shared}", "title": "Heating", "records": ["receipt"]})
    assert answer["status"] == "changed"
    assert conn.execute("SELECT COUNT(*) FROM matter_record").fetchone()[0] == 0


def asked_bill(fb, *, fresh):
    conn = fb[0].conn
    store(conn, "bill", "member", "bill.pdf")
    filing_run(conn, "bill", fresh=fresh)
    answer = fcall(fb, "plan", BILL | {"period": {"due_on": "2027-01-20"}})
    return conn, answer["id"], answer["period"]["row"]


def test_ask_payment_in_a_silent_filing_asks_nothing(fb):
    conn, item, row = asked_bill(fb, fresh=False)
    answer = fcall(fb, "ask_payment", {"item": item, "row": row, "question": "Paid 3 202 RSD: is it January?"})
    assert answer == {"status": "not asked: a silent filing; it stays open"}
    assert conn.execute("SELECT COUNT(*) FROM payment_question").fetchone()[0] == 0


def test_ask_payment_once_per_record(fb):
    conn, item, row = asked_bill(fb, fresh=True)
    answer = fcall(fb, "ask_payment", {"item": item, "row": row, "question": "Paid 3 202 RSD: is it January?"})
    assert answer == {"status": "will ask"}
    question = conn.execute("SELECT person_id, state, question FROM payment_question").fetchone()
    assert tuple(question) == ("owner", "pending", "Paid 3 202 RSD: is it January?")  # a shared bill: the owner's
    assert effects(conn)[-1] == ("asked", int(item[1:]), int(row[1:]))
    with pytest.raises(ToolRefused, match=r"^one question per record$"):
        fcall(fb, "ask_payment", {"item": item, "date": "2027-01-20", "question": "Again?"})


def test_say_filed_keeps_the_last_line(fb):
    conn = fb[0].conn
    store(conn, "r1", "owner", "bill.pdf")
    extraction = filing_run(conn, "r1")
    fcall(fb, "say_filed", {"line": "Added the heating bill."})
    fcall(fb, "say_filed", {"line": "Added the heating bill, due on the 20th."})
    said = conn.execute("SELECT said FROM filing WHERE extraction_id = ?", (extraction,)).fetchone()[0]
    assert said == "Added the heating bill, due on the 20th."
    with pytest.raises(ToolRefused, match=r"^line: one or two sentences, at most 300 characters$"):
        fcall(fb, "say_filed", {"line": "x" * 301})


def test_filing_text_shows_items_rows_and_cancelled(fb):
    tools = fb[0]
    conn = tools.conn
    matter = matters.new_matter(conn, space_id="shared", title="Heating", notes="", created_by="owner", now=NOW)
    bill = matters.new_item(conn, space_id="shared", created_by="owner", text="pay heating", on_date=date(2027, 1, 20),
                            rule=Rule("monthly", day=20), todo=True, kind="due", now=NOW)  # fmt: skip
    matters.update_item(conn, bill, NOW, matter_id=matter)
    gone = matters.new_item(conn, space_id="shared", created_by="owner", text="pay gas", on_date=date(2027, 2, 1),
                            rule=None, todo=True, kind="due", now=NOW)  # fmt: skip
    matters.update_item(conn, gone, NOW, matter_id=matter)
    matters.set_state(conn, gone, "cancelled", NOW)
    matters.new_item(conn, space_id="personal:owner", created_by="owner", text="renew my card",
                     on_date=date(2027, 3, 1), rule=None, todo=True, kind="due", now=NOW)  # fmt: skip
    matters.new_item(conn, space_id="personal:member", created_by="member", text="secret gift",
                     on_date=date(2027, 3, 2), rule=None, todo=True, kind="due", now=NOW)  # fmt: skip
    periods.ensure_rows(conn, date(2027, 1, 15), ZONE, NOW)
    row = conn.execute("SELECT id FROM due_period WHERE item_id = ?", (bill,)).fetchone()[0]
    store(conn, "r1", "owner", "bill.pdf")
    extraction = filing_run(conn, "r1")
    text = filing.filing_text(conn, extraction, tools.names, date(2027, 1, 15))
    assert f"p{row}" in text
    assert "pay gas" in text
    assert "cancelled" in text
    assert "renew my card" in text
    assert "secret gift" not in text
    assert "r1" in text


def test_a_household_bill_is_every_members(fb):
    """A shared nudged bill is the owner's by Core's rule, and the family's to see and close: a loose item of the
    owner's without it stays the owner's."""
    conn = fb[0].conn
    bill = matters.new_item(conn, space_id="shared", created_by="owner", text="pay heating", on_date=date(2027, 1, 20),
                            rule=Rule("monthly", day=20), todo=True, kind="due", now=NOW)  # fmt: skip
    note = matters.new_item(conn, space_id="shared", created_by="owner", text="buy a present",
                            on_date=date(2027, 2, 1), rule=None, todo=True, kind="due", now=NOW)  # fmt: skip
    assert not matters.item_visible(conn, "member", conn.execute("SELECT * FROM item WHERE id = ?", (bill,)).fetchone())
    matters.update_item(conn, bill, NOW, nudge=1)
    assert matters.item_visible(conn, "member", conn.execute("SELECT * FROM item WHERE id = ?", (bill,)).fetchone())
    assert not matters.item_visible(conn, "member", conn.execute("SELECT * FROM item WHERE id = ?", (note,)).fetchone())
