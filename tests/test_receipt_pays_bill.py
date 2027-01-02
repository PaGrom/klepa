"""#851: a receipt that pays a bill. The filing is told which open periods have a sum of its record; a doubt of a silent
filing is kept and asked with the bill's first reminder; and a document read in the chat says which open bill it may
pay, so that Klepa closes it or asks."""

import json
from datetime import UTC
from types import SimpleNamespace

import pytest

from helpers import MEMBER, OWNER
from klepa_core import filing, payments
from klepa_core.host.instruction import filing_instruction, nudge_instruction
from klepa_core.nudges import Nudges
from test_filing_turn import BILL, fb, fcall, filing_run  # noqa: F401  (fb is a fixture)
from test_memory_tools import turn
from test_nudges import TODAY
from test_plan_tools import box, call, mem  # noqa: F401  (fixtures)
from test_tools import NOW, read_as, store

QUESTION = "A receipt for 3 202 RSD came: is January paid?"
DAY = 86400.0


def amount(conn, record, value, *, kind="other:total due", quote=None, space="shared"):
    """A sum as the extractor leaves it: `remember` has no field for money, so it is an "other" or a "number"."""
    conn.execute(
        "INSERT INTO fact(key, version, space_id, statement, field_kind, field_value, source_kind, source_evidence_id, "
        "source_page, quote, status, derived_under_external, created_by, created_at) "
        "VALUES (?, 1, ?, ?, ?, ?, 'record', ?, 1, ?, 'extracted', 1, 'core', ?)",
        (f"k-{record}-{value}-{kind}", space, f"Heating Ltd: {value}", kind, value, record, quote or value, NOW),
    )


def the_bill(fb, *periods, total="3.202,00 RSD", record="bill", text="pay heating"):  # noqa: F811
    """A household bill, each period of it by a record of its own with that total: (item, its periods)."""
    conn, item, rows = fb[0].conn, None, []
    for nth, due in enumerate(periods or ("2027-01-20",)):
        paper = f"{record}{nth}"
        store(conn, paper, "owner", f"{paper}.pdf")
        amount(conn, paper, total)
        run = f"fil-{paper}"
        filing_run(conn, paper, run_id=run)
        what = BILL | {"text": text} if item is None else {"id": item}
        answer = fcall(fb, "plan", what | {"period": {"due_on": due}}, run_id=run)
        item = answer["id"]
        rows.append(answer["period"]["row"])
    return item, rows


def a_receipt(fb, value="3202 RSD", *, fresh=False, who="owner", private=False, record="receipt"):  # noqa: F811
    conn = fb[0].conn
    store(conn, record, who, f"{record}.pdf", private=private)
    amount(conn, record, value, space=f"personal:{who}" if private else "shared")
    return filing_run(conn, record, fresh=fresh, run_id=f"run-{record}")


def told(fb, extraction):  # noqa: F811
    return filing.filing_text(fb[0].conn, extraction, {"owner": "Owner", "member": "Member"}, TODAY, UTC)


def questions(conn):
    return [tuple(row) for row in conn.execute("SELECT row_id, state FROM payment_question ORDER BY id")]


# ---- (1) the same sum --------------------------------------------------------------------------------------------
@pytest.mark.parametrize("fresh", [True, False])
@pytest.mark.parametrize("value", ["3202 RSD", "3 202,00 RSD", "RSD 3,202.00"])
def test_the_filing_is_told_the_one_open_period_with_its_sum(fb, fresh, value):  # noqa: F811
    _, [row] = the_bill(fb)
    text = told(fb, a_receipt(fb, value, fresh=fresh))
    assert f"Open periods whose bill has a sum of this record: {row} (3202, by record bill0)" in text
    assert "3.202,00 RSD" in text


def test_a_sum_someone_kept_private_is_not_told_to_the_familys_filing(fb):  # noqa: F811
    """#739"""
    the_bill(fb)
    conn = fb[0].conn
    store(conn, "receipt", "owner", "receipt.pdf")
    amount(conn, "receipt", "3202 RSD", space="personal:owner")
    text = told(fb, filing_run(conn, "receipt", fresh=True, run_id="run-receipt"))
    assert "a sum of this record" not in text
    assert "3202 RSD" not in text


def test_what_someone_kept_private_of_a_bill_is_told_with_no_record(fb):  # noqa: F811
    """Neither beside the thing it is linked to nor beside the period of its sum."""
    the_bill(fb)
    conn = fb[0].conn
    amount(conn, "bill0", "a present for Member", kind="other:note", space="personal:owner")
    thing = conn.execute(
        "INSERT INTO matter(space_id, title, notes, state, created_by, created_at, updated_at) "
        "VALUES ('shared', 'Heating', '', 'open', 'owner', ?, ?)",
        (NOW, NOW),
    ).lastrowid
    noon = filing._now_of(TODAY)
    conn.execute("INSERT INTO matter_record VALUES (?, 'bill0', 'owner', ?)", (thing, noon))
    text = told(fb, a_receipt(fb))
    assert text.count("  record bill0: Heating Ltd: 3.202,00 RSD") == 2
    assert "a present" not in text


def test_it_closes_it_silently_or_not(fb):  # noqa: F811
    item, [row] = the_bill(fb)
    a_receipt(fb)
    assert fcall(fb, "done", {"id": item, "row": row}, run_id="run-receipt")["status"] == "done"
    assert fb[0].conn.execute("SELECT evidence FROM item_done").fetchone()[0] == "receipt"


def test_two_open_periods_with_that_sum_are_both_named(fb):  # noqa: F811
    _, rows = the_bill(fb, "2027-01-20", "2027-02-20")
    text = told(fb, a_receipt(fb))
    assert f"a sum of this record: {rows[0]} (3202, by record bill0)" in text
    assert f"{rows[1]} (3202, by record bill1)" in text


def december_paid(fb):  # noqa: F811
    """The same sum every month: January's bill is open, December's was marked paid on the day of NOW."""
    item, [january, december] = the_bill(fb, "2027-02-20", "2027-01-20")
    fcall(fb, "done", {"id": item, "row": december}, run_id="fil-bill1")
    return item, january, december


def test_a_period_of_that_sum_paid_already_is_named_with_its_day(fb):  # noqa: F811
    """A second copy of last month's receipt has the sum of the month that is open, and pays nothing."""
    _, january, december = december_paid(fb)
    text = told(fb, a_receipt(fb))
    assert f"a sum of this record: {january} (3202, by record bill0)" in text
    assert f"marked paid already: {december} (3202) on 2027-01-15" in text


def test_one_paid_with_another_sum_is_not_named(fb):  # noqa: F811
    _, _, december = december_paid(fb)
    fb[0].conn.execute("UPDATE fact SET field_value = '99,00 RSD', quote = '' WHERE source_evidence_id = 'bill1'")
    assert f"already: {december}" not in told(fb, a_receipt(fb))


def test_and_so_the_chat_is_told(fb):  # noqa: F811
    december_paid(fb)
    a_receipt(fb)
    answer = asked_about(fb)
    [one] = answer["may_be_paid"]
    assert one["also_paid"] == [{"due_on": "2027-01-20", "on": "2027-01-15"}]
    assert "also_paid" in answer["say"]


def test_the_rule_needs_no_issue_date():
    """The bill the issue came from gives a due day and no issue date: that alone is no doubt."""
    text = " ".join(filing_instruction("en").split())
    assert "no issue date" in text
    assert "marked paid already" in text
    assert "before that bill was issued" in text  # it pays another month: no question every morning


def test_an_earlier_period_with_no_sum_known_is_named_beside_it(fb):  # noqa: F811
    """A fixed monthly fee: the receipt may be for the month whose bill never came."""
    item, _ = the_bill(fb, "2027-02-20")
    conn = fb[0].conn
    january = conn.execute(
        "SELECT id FROM due_period WHERE item_id = ? AND due_on = '2027-01-20'", (int(item[1:]),)
    ).fetchone()[0]
    assert f"with no sum known: p{january}" in told(fb, a_receipt(fb))


@pytest.mark.parametrize("value", ["3202.45 RSD", "320 RSD", "0 RSD", "no sum"])
def test_another_sum_names_none(fb, value):  # noqa: F811
    the_bill(fb)
    assert "a sum of this record" not in told(fb, a_receipt(fb, value))


def test_a_bill_is_no_receipt_of_its_own_period(fb):  # noqa: F811
    the_bill(fb)
    extraction = fb[0].conn.execute("SELECT extraction_id FROM filing WHERE evidence_id = 'bill0'").fetchone()[0]
    assert "a sum of this record" not in told(fb, extraction)


def test_a_paid_period_is_not_named(fb):  # noqa: F811
    item, [row] = the_bill(fb)
    extraction = a_receipt(fb)
    fcall(fb, "done", {"id": item, "row": row}, run_id="run-receipt")
    assert "a sum of this record" not in told(fb, extraction)


def test_nor_one_the_sender_does_not_see(fb):  # noqa: F811
    conn = fb[0].conn
    item, _ = the_bill(fb)
    conn.execute("UPDATE item SET space_id = 'personal:member', created_by = 'member' WHERE id = ?", (int(item[1:]),))
    assert "a sum of this record" not in told(fb, a_receipt(fb, private=True))


def test_the_rule_says_what_is_clear():
    text = filing_instruction("en")
    assert "names no month" in text
    assert "only open period" in " ".join(text.split())
    assert "never close" in text


# ---- (2) a doubt is kept -----------------------------------------------------------------------------------------
def doubted(fb, **how):  # noqa: F811
    item, rows = the_bill(fb, "2027-01-20", "2027-02-20")
    a_receipt(fb, **how)
    asked = {"item": item, "row": rows[0], "question": QUESTION}
    return item, rows, fcall(fb, "ask_payment", asked, run_id="run-receipt")


def test_a_silent_filings_doubt_is_kept_and_closes_nothing(fb):  # noqa: F811
    _, rows, answer = doubted(fb)
    conn = fb[0].conn
    assert answer["status"].startswith("kept")
    assert questions(conn) == [(int(rows[0][1:]), "pending")]
    assert conn.execute("SELECT COUNT(*) FROM due_period WHERE state = 'open'").fetchone()[0] == 2
    assert conn.execute("SELECT person_id FROM payment_question").fetchone()[0] == "owner"


def test_the_same_doubt_of_the_record_taken_again_is_not_kept_twice(fb):  # noqa: F811
    item, rows, _ = doubted(fb)
    conn = fb[0].conn
    conn.execute("UPDATE extraction SET text_hash = 'before' WHERE evidence_id = 'receipt'")
    filing_run(conn, "receipt", fresh=False, run_id="run-again")
    asked = {"item": item, "row": rows[0], "question": QUESTION}
    assert "asked already" in fcall(fb, "ask_payment", asked, run_id="run-again")["status"]
    assert len(questions(conn)) == 1


def test_a_doubt_about_a_paid_period_is_none(fb):  # noqa: F811
    item, [row] = the_bill(fb)
    a_receipt(fb)
    fcall(fb, "done", {"id": item, "row": row}, run_id="run-receipt")
    asked = {"item": item, "row": row, "question": QUESTION}
    assert "paid" in fcall(fb, "ask_payment", asked, run_id="run-receipt")["status"]
    assert questions(fb[0].conn) == []


@pytest.fixture
def morning(fb, core_db):  # noqa: F811
    """The bill reminders over the same database, their clock set by day."""
    cfg, conn, _ = core_db
    reminders = fb[0].reminders
    members = {member.person_id: member for member in cfg.members}
    clock = SimpleNamespace(now=NOW)
    from klepa_core.notices import Notices

    nudges = Nudges(conn, reminders.outbox, cfg.locale, members, reminders, reminders.events, clock=lambda: clock.now)
    notices = Notices(
        conn, reminders.outbox, cfg.locale, members, reminders, reminders.events, clock=lambda: clock.now
    )  # fmt: skip
    return SimpleNamespace(conn=conn, nudges=nudges, notices=notices, clock=clock, locale=cfg.locale)


def sent(conn):
    return [
        (row[0], json.loads(row[1])["text"])
        for row in conn.execute("SELECT chat_id, payload FROM outbound WHERE method = 'sendMessage' ORDER BY id")
    ]


def on(morning, day):
    morning.clock.now = NOW + (day - 15) * DAY + 600
    morning.nudges.queue(f"2027-01-{day}")
    morning.nudges.send_pending()


def test_no_message_of_its_own(fb, morning):  # noqa: F811
    doubted(fb)
    morning.conn.execute("UPDATE filing SET state = 'done', ended_at = ?", (NOW,))
    morning.clock.now = NOW + 3600
    morning.notices.tick()
    assert QUESTION not in " ".join(text for _, text in sent(morning.conn))


def test_the_first_reminder_asks_and_the_next_does_not(fb, morning):  # noqa: F811
    _, rows, _ = doubted(fb)
    on(morning, 18)
    [(chat, text)] = sent(morning.conn)
    assert chat == OWNER
    assert QUESTION in text
    assert questions(morning.conn) == [(int(rows[0][1:]), "asked")]
    on(morning, 20)
    assert QUESTION not in sent(morning.conn)[-1][1]
    assert len(sent(morning.conn)) == 2


def test_it_waits_for_that_reminder_however_long(fb, morning):  # noqa: F811
    doubted(fb)
    morning.conn.execute("UPDATE payment_question SET created_at = ?", (NOW - 30 * DAY,))
    morning.notices.lapse()
    on(morning, 18)
    assert QUESTION in sent(morning.conn)[-1][1]


def test_paid_meanwhile_it_goes(fb, morning):  # noqa: F811
    item, rows, _ = doubted(fb)
    fcall(fb, "done", {"id": item, "row": rows[0]}, run_id="run-receipt")
    morning.notices.lapse()
    assert questions(morning.conn) == [(int(rows[0][1:]), "lapsed")]


@pytest.mark.parametrize(("who", "told"), [("member", False), ("owner", True)])
def test_the_question_about_a_private_receipt_goes_to_its_person_alone(fb, morning, who, told):  # noqa: F811
    """A member sent a receipt for themself, and the bill reminds the owner."""
    _, rows, _ = doubted(fb, who=who, private=True)
    on(morning, 18)
    [(chat, text)] = sent(morning.conn)
    assert (chat, QUESTION in text) == (OWNER, told)
    assert questions(morning.conn) == [(int(rows[0][1:]), "asked" if told else "pending")]


def test_nor_is_klepa_given_it_for_her_own_words(fb, morning):  # noqa: F811
    doubted(fb, who="member", private=True)
    morning.nudges.turns = True
    morning.clock.now = NOW + 3 * DAY + 600
    morning.nudges.queue("2027-01-18")
    nudge = morning.conn.execute("SELECT id FROM bill_nudge").fetchone()[0]
    assert "maybe paid" not in morning.nudges.turn_text(nudge)


def test_the_button_then_stands_for_all_of_the_line(fb, morning):  # noqa: F811
    """A question that is not in the message leaves no trace in its button either."""
    _, rows, _ = doubted(fb, who="member", private=True)
    on(morning, 20)
    morning.conn.execute("UPDATE bill_nudge_line SET row_ids = ?", (json.dumps([int(one[1:]) for one in rows]),))
    button = morning.conn.execute("SELECT * FROM button_action").fetchone()
    assert morning.nudges.pressed(button, "owner") is True
    assert questions(morning.conn) == [(int(rows[0][1:]), "pending")]
    assert [row[0] for row in morning.conn.execute("SELECT evidence FROM item_done")] == [None, None]


@pytest.mark.parametrize("fresh", [True, False])
@pytest.mark.parametrize(("who", "private", "asked"),
                         [("member", True, "member"), ("owner", True, "owner"), ("member", False, "owner")])  # fmt: skip
def test_who_is_asked_about_a_receipt(fb, who, private, asked, fresh):  # noqa: F811
    """Of the family's the person the bill reminds, of a private one whose it is."""
    _, _, answer = doubted(fb, who=who, private=private, fresh=fresh)
    assert answer["status"].startswith("will ask" if fresh else "kept")
    assert fb[0].conn.execute("SELECT person_id FROM payment_question").fetchone()[0] == asked


def test_klepas_own_words_are_given_the_question(fb, morning):  # noqa: F811
    doubted(fb)
    morning.nudges.turns = True
    morning.clock.now = NOW + 3 * DAY + 600
    morning.nudges.queue("2027-01-18")
    nudge = morning.conn.execute("SELECT id FROM bill_nudge").fetchone()[0]
    [line] = [one for one in morning.nudges.turn_text(nudge).splitlines() if one.startswith("- n")]
    assert QUESTION in line
    assert "maybe paid" in line
    assert "maybe paid" in nudge_instruction("en")


@pytest.mark.parametrize(("kept_after", "state"), [(False, "asked"), (True, "pending")])
def test_a_doubt_kept_after_the_words_were_written_waits_for_the_next_one(fb, morning, kept_after, state):  # noqa: F811
    doubted(fb)
    conn = morning.conn
    morning.nudges.turns = True
    morning.clock.now = NOW + 3 * DAY + 600
    morning.nudges.queue("2027-01-18")
    conn.execute(
        "UPDATE bill_nudge SET state = 'written', text = 'Is January paid?', started_at = ?", (morning.clock.now,)
    )
    if kept_after:
        conn.execute("UPDATE payment_question SET created_at = ?", (morning.clock.now + 5,))
    morning.nudges.send_pending()
    assert sent(conn) == [(OWNER, "Is January paid?")]
    assert [one[1] for one in questions(conn)] == [state]


def test_the_button_under_it_closes_with_the_receipt_as_its_evidence(fb, morning):  # noqa: F811
    _, rows, _ = doubted(fb)
    on(morning, 18)
    button = morning.conn.execute("SELECT * FROM button_action WHERE action LIKE 'nudge_paid:%'").fetchone()
    assert morning.nudges.pressed(button, "owner")
    done = morning.conn.execute("SELECT done_by, evidence FROM item_done").fetchone()
    assert tuple(done) == ("owner", "receipt")
    assert questions(morning.conn) == [(int(rows[0][1:]), "yes")]


def two_months(fb, morning):  # noqa: F811
    """January late and February due today in one bill, the doubt about January."""
    _, rows, _ = doubted(fb)
    conn = morning.conn
    conn.execute("UPDATE due_period SET due_on = '2027-01-18' WHERE id = ?", (int(rows[1][1:]),))
    conn.execute("UPDATE due_period SET due_on = '2027-01-16' WHERE id = ?", (int(rows[0][1:]),))
    return [int(row[1:]) for row in rows]


@pytest.mark.parametrize("words", [None, "Pay February's heating. Is January's paid?"])
def test_the_button_of_a_question_closes_only_what_it_asks_about(fb, morning, words):  # noqa: F811
    asked, other = two_months(fb, morning)
    conn = morning.conn
    morning.nudges.turns = words is not None
    morning.clock.now = NOW + 3 * DAY + 600
    morning.nudges.queue("2027-01-18")
    if words is not None:
        conn.execute("UPDATE bill_nudge SET state = 'written', text = ?, started_at = ?", (words, morning.clock.now))
    morning.nudges.send_pending()
    [(_, text)] = sent(conn)
    listed = [line for line in text.splitlines() if line.startswith("1. ")]
    assert len(listed) == 1
    assert "2027" not in listed[0]
    assert "16" in listed[0]
    assert "18" not in listed[0]  # the button's number names the one month
    button = conn.execute("SELECT * FROM button_action WHERE action LIKE 'nudge_paid:%'").fetchone()
    assert morning.nudges.pressed(button, "owner")
    states = dict(conn.execute("SELECT id, state FROM due_period").fetchall())
    assert (states[asked], states[other]) == ("done", "open")


def test_a_plain_reminders_button_is_no_yes_to_an_earlier_question(fb, morning):  # noqa: F811
    """No press under the question; paid since, they press under a plain reminder: that receipt is no proof."""
    doubted(fb)
    on(morning, 18)
    on(morning, 20)
    button = morning.conn.execute(
        "SELECT * FROM button_action WHERE action LIKE 'nudge_paid:%' ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    assert morning.nudges.pressed(button, "owner")
    assert morning.conn.execute("SELECT evidence FROM item_done").fetchone()[0] is None
    morning.notices.lapse()
    assert [state for _, state in questions(morning.conn)] == ["lapsed"]


def test_a_question_cut_from_a_long_message_waits(fb, morning, monkeypatch):  # noqa: F811
    from klepa_core import nudges

    doubted(fb)
    monkeypatch.setattr(nudges, "TEMPLATE_CHARS", 30)
    on(morning, 18)
    assert QUESTION not in sent(morning.conn)[-1][1]
    assert [state for _, state in questions(morning.conn)] == ["pending"]


def test_one_question_a_bill_and_the_other_the_next_morning(fb, morning):  # noqa: F811
    _, other = two_months(fb, morning)
    a_receipt(fb, record="second")
    item = f"i{morning.conn.execute('SELECT item_id FROM due_period LIMIT 1').fetchone()[0]}"
    fcall(fb, "ask_payment", {"item": item, "row": f"p{other}", "question": "And February?"}, run_id="run-second")
    on(morning, 18)
    assert "And February?" not in sent(morning.conn)[-1][1]
    on(morning, 19)
    assert "And February?" in sent(morning.conn)[-1][1]
    assert QUESTION not in sent(morning.conn)[-1][1]


# ---- (3) in the chat ---------------------------------------------------------------------------------------------
def asked_about(fb, record="receipt", who=OWNER):  # noqa: F811
    turn(fb, who, "run-chat", "is the heating paid?", 30)
    return call(fb, "get", {"id": record}, run_id="run-chat")


def test_a_receipt_read_in_the_chat_names_the_open_bill_it_may_pay(fb):  # noqa: F811
    item, [row] = the_bill(fb)
    a_receipt(fb)
    answer = asked_about(fb)
    assert answer["may_be_paid"] == [
        {"id": item, "row": row, "text": "pay heating", "due_on": "2027-01-20", "record": "receipt", "sum": "3202"}
    ]
    assert "done" in answer["say"]
    assert call(fb, "done", {"id": item, "row": row, "evidence": "receipt"}, run_id="run-chat")["status"] == "done"
    assert "may_be_paid" not in call(fb, "get", {"id": "receipt"}, run_id="run-chat")


def test_the_bill_itself_names_the_receipt_of_a_kept_doubt(fb):  # noqa: F811
    item, rows, _ = doubted(fb)
    [one] = asked_about(fb, "bill0")["may_be_paid"]
    assert (one["id"], one["row"], one["record"]) == (item, rows[0], "receipt")


def test_and_so_does_the_plan(fb):  # noqa: F811
    item, rows, _ = doubted(fb)
    turn(fb, OWNER, "run-chat", "what is to pay?", 30)
    [shown] = [one for one in call(fb, "matters", {}, run_id="run-chat")["loose"] if one["id"] == item]
    by_row = {one["row"]: one for one in shown["rows"]}
    maybe = by_row[rows[0]]["maybe_paid_by"]
    assert (maybe["record"], maybe["question"]) == ("receipt", QUESTION)
    assert "done" in maybe["say"]
    assert "maybe_paid_by" not in by_row[rows[1]]


def test_a_bill_of_the_same_sum_is_not_taken_for_a_receipt(fb):  # noqa: F811
    the_bill(fb, "2027-01-20", "2027-02-20")
    assert "may_be_paid" not in asked_about(fb, "bill1")


def test_another_members_own_receipt_is_not_named(fb):  # noqa: F811
    item, _, _ = doubted(fb, private=True)
    assert "may_be_paid" not in asked_about(fb, "bill0", MEMBER)
    [shown] = [one for one in call(fb, "matters", {}, run_id="run-chat")["loose"] if one["id"] == item]
    assert all("maybe_paid_by" not in one for one in shown["rows"])


def test_a_paper_with_another_sum_names_no_bill(fb):  # noqa: F811
    the_bill(fb)
    a_receipt(fb, "99 RSD")
    assert "may_be_paid" not in asked_about(fb)


@pytest.mark.parametrize(
    ("value", "found"),
    [
        ("3.202,50 RSD", {"3202.50"}),
        ("3202.5 RSD", {"3202.50"}),
        ("3,202.00", {"3202"}),
        ("3 202,00 RSD; ref 2027-01-15", {"3202"}),
        ("3.202 RSD", {"3202"}),
        ("RSD 12.345.678,90", {"12345678.90"}),
        ("3202 RSD (EUR 27,30)", {"3202", "27.30"}),
        ("-3.202,00 RSD", {"3202"}),
        ("\u20ac15", {"15"}),
        ("0,00 RSD", set()),
        ("3202", set()),  # not written like money: a number may be anything
        ("160-0000000123456-78", set()),
        ("97 1234-5678-90", set()),
        ("2027-01-15", set()),
        ("15.01.2027", set()),
        ("120 kWh", set()),
        ("EUR3202", {"3202"}),
        ("PIB 101234567", set()),  # three capitals are no currency by themselves
        ("TID 12345678 RRN 123456789012", set()),
        ("20.01.", set()),
        ("9.30", set()),
        ("9.30 EUR", {"9.30"}),
        ("20,00 %", set()),
    ],
)
def test_a_sum_is_a_number_written_like_money(fb, value, found):  # noqa: F811
    conn = fb[0].conn
    store(conn, "r", "owner", "r.pdf")
    amount(conn, "r", value)
    assert payments.sums(conn, ["r"]).get("r", set()) == found


def test_a_bare_value_is_a_sum_when_its_quote_writes_it_so(fb):  # noqa: F811
    conn = fb[0].conn
    store(conn, "r", "owner", "r.pdf")
    amount(conn, "r", "3202", kind="number:amount paid", quote="Paid: 3.202,00 RSD, fee 45,00 RSD")
    assert payments.sums(conn, ["r"]) == {"r": {"3202"}}  # the fee is no value of this fact


def test_every_sum_both_papers_have_is_named(fb):  # noqa: F811
    """The total is not always the largest: an account's balance stands on both papers too."""
    the_bill(fb)
    extraction = a_receipt(fb)
    for record in ("bill0", "receipt"):
        amount(fb[0].conn, record, "50.000,00 RSD", kind="other:balance")
    assert "(50000 and 3202, by record bill0)" in told(fb, extraction)


def test_an_account_on_both_papers_is_no_sum(fb):  # noqa: F811
    the_bill(fb)
    conn = fb[0].conn
    for record in ("bill0", "receipt"):
        if record == "receipt":
            extraction = a_receipt(fb, "99,00 RSD")
        amount(conn, record, "160-0000000123456-78", kind="number:account")
        amount(conn, record, "4412345", kind="number:contract")
    assert "a sum of this record" not in told(fb, extraction)


def test_the_sums_as_the_extractor_remembers_them(fb):  # noqa: F811
    """Through the tool itself: no test may invent a kind of fact that `remember` refuses."""
    tools, conn = fb[0], fb[0].conn
    the_bill(fb, total="none yet")
    a_receipt(fb, "nothing")
    for record, field, value, quote in (
        ("bill0", "other", "3.202,00 RSD", "Total due: 3.202,00 RSD"),
        ("receipt", "number", "3202", "Amount 3202.00 RSD"),
    ):
        read_as(conn, record, quote)
        turn(fb, OWNER, f"run-{field}", "remember it", 40 if field == "other" else 41)
        call(fb, "remember", {"statement": quote, "quote": quote, "record": record, "page": 1, "about": record,
                              "about_type": "document", "field": field, "what": "total", "value": value},
             run_id=f"run-{field}")  # fmt: skip
    assert tools is not None
    assert [paper for _, paper, _ in payments.same_sum(conn, "receipt")] == ["bill0"]
