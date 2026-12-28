"""Bills and receipts out of a mail (#986): what a paper of a mail tells is a stranger's word, and a bill is Klepa's to
remind of only when its person pressed that it is theirs."""

import json
import time

import pytest

from helpers import OWNER
from klepa_core import merge, papers, payments
from klepa_core.events import EventLog
from klepa_core.evidence import EvidenceStore
from klepa_core.host.tools import Outside, ToolRefused
from test_filing_turn import fb, fcall, filing_run  # noqa: F401  (fb is a fixture)
from test_mail_papers import KEY, keep, text
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture)
from test_plan_tools import box  # noqa: F401  (box is a fixture)

NOW = time.time()
SENDER = "bills@energy.example"
BILL = papers.Paper(SENDER, f"Energy <{SENDER}>", "Your bill", "bill")
LETTER = "ENERGY. The bill for December is paid: 42,00 EUR. Our new account is 1234567890."


@pytest.fixture
def store(box, tmp_path):  # noqa: F811
    conn = box[0].conn
    (tmp_path / "in").mkdir()
    return EvidenceStore(conn, tmp_path / "in", tmp_path / "docs", KEY, "Europe/Berlin", EventLog(conn))


async def paper(store, tmp_path, *, words=LETTER, waits=False, one=BILL, space="personal:owner", data=b"%PDF a bill"):
    row, _ = await keep(store, tmp_path, waits=waits, paper=one, space=space, data=data)
    text(store, row["id"], words)
    merge.reindex(store.conn, row["id"])
    store.conn.execute(
        "INSERT INTO job(evidence_id, kind, state, pages, created_at) VALUES (?, 'pdf', 'done', 1, 1)", (row["id"],)
    )
    return str(row["id"])


def remembered(conn, record, statement="the landlord has the new account 1234567890"):
    conn.execute(
        "INSERT INTO fact(key, version, space_id, statement, quote, source_kind, source_evidence_id, source_page, "
        "status, derived_under_external, created_by, created_at) VALUES ('k1', 1, 'personal:owner', ?, "
        "'new account is 1234567890', 'record', ?, 1, 'extracted', 0, 'owner', 1)",
        (statement, record),
    )


# ---- what a paper of a mail tells is read mail -----------------------------------------------------------------------
async def test_its_text_is_read_once_and_guards_the_turn(box, store, tmp_path):  # noqa: F811
    record = await paper(store, tmp_path)
    turn(box, OWNER, "run-1", "what does the bill say?", 10)
    todo = call(box, "plan", {"text": "pay the power", "private": True})["id"]
    assert not papers.told_of_a_mail(store.conn, "run-1")
    found = call(box, "search", {"query": "december"})["results"][0]
    assert found["id"] == record
    assert "42,00" not in json.dumps(found)
    assert "get" in found["snippet"]
    shown = call(box, "get", {"id": record})
    assert isinstance(shown, Outside)
    assert shown.stub == "[klepa module] mail_get"
    assert json.loads(shown.text)["text"] == LETTER
    assert papers.told_of_a_mail(store.conn, "run-1")
    for tool, params in (("done", {"id": todo}), ("drop", {"id": todo})):
        with pytest.raises(ToolRefused, match="stranger's words"):
            call(box, tool, params)
    turn(box, OWNER, "run-2", "I paid", 11)
    call(box, "search", {"query": "december"}, run_id="run-2")
    assert call(box, "done", {"id": todo}, run_id="run-2")["status"] == "done"


async def test_a_paper_sent_in_the_chat_is_theirs(box, store, tmp_path):  # noqa: F811
    record = await paper(store, tmp_path)
    store.conn.execute("UPDATE evidence SET channel = 'telegram' WHERE id = ?", (record,))
    store.conn.execute("DELETE FROM mail_paper")
    turn(box, OWNER, "run-1", "what does the bill say?", 10)
    assert call(box, "get", {"id": record})["text"] == LETTER
    assert "42,00" in call(box, "search", {"query": "december"})["results"][0]["snippet"]
    assert not papers.told_of_a_mail(store.conn, "run-1")


async def test_what_was_cut_out_of_it_is_of_a_mail_too(store, tmp_path):
    record = await paper(store, tmp_path)
    store.conn.execute(
        "INSERT INTO evidence(id, space_id, kind, received_at, channel, chat_id, message_id, update_id, "
        "authenticated_subject, ingest_key, state, derived_from) VALUES ('cut', 'personal:owner', 'file', 't', 'core', "
        "0, 0, 0, 'owner', 'cut', 'stored', ?)",
        (json.dumps([record]),),
    )
    assert papers.of_a_mail(store.conn, "cut")
    assert papers.of_a_mail(store.conn, record)
    assert not papers.of_a_mail(store.conn, "nothing")


async def test_a_fact_of_an_unknown_sender_is_named_and_not_said(box, store, tmp_path):  # noqa: F811
    record = await paper(store, tmp_path)
    remembered(store.conn, record)
    turn(box, OWNER, "run-1", "the landlord's account?", 10)
    for tool, params, where in (("search", {"query": "landlord"}, "facts"), ("recall", {}, "items")):
        fact = next(one for one in call(box, tool, params)[where] if one["id"] == "fact:k1")
        assert "1234567890" not in json.dumps(fact)
        assert fact["from"] == "a mail, not confirmed"
        assert record in fact["statement"]
    store.conn.execute("INSERT INTO mail_answer VALUES ('owner', ?, 'contract', 0, 1)", (SENDER,))
    said = call(box, "search", {"query": "landlord"})["facts"][0]
    assert "1234567890" in said["statement"]
    assert "from" not in said


@pytest.mark.parametrize("known", ["mail_payee", "accepted"])
async def test_a_press_confirms_what_a_paper_says(store, tmp_path, known):
    record = await paper(store, tmp_path)
    assert papers.unconfirmed(store.conn, record)
    if known == "accepted":
        store.conn.execute("UPDATE mail_paper SET accepted_at = 1")
    else:
        store.conn.execute("INSERT INTO mail_payee VALUES ('owner', ?, 'DE1', 0, 1)", (SENDER,))
    assert not papers.unconfirmed(store.conn, record)


# ---- a filing of such a paper ----------------------------------------------------------------------------------------
async def test_a_receipt_closes_nothing_and_opens_nothing(fb, tmp_path):  # noqa: F811
    conn = fb[0].conn
    (tmp_path / "in").mkdir(exist_ok=True)
    kept = EvidenceStore(conn, tmp_path / "in", tmp_path / "docs", KEY, "Europe/Berlin", EventLog(conn))
    record = await paper(kept, tmp_path, one=papers.Paper(SENDER, "", "", "receipt"))
    turn(fb, OWNER, "run-9", "the power bill comes monthly", 90)
    day = "2027-02-10"
    monthly = {"text": "pay the power", "date": day, "repeat": {"kind": "monthly", "day": 10}}
    bill = call(fb, "plan", monthly | {"kind": "due", "nudge": True}, run_id="run-9")["id"]
    filing_run(conn, record)
    for params in ({"id": bill, "date": day}, {"id": bill, "date": day, "undo": True}):
        with pytest.raises(ToolRefused, match="ask_payment"):
            fcall(fb, "done", params)
    assert fcall(fb, "ask_payment", {"item": bill, "date": day, "question": "Is it paid?"})["status"] == "will ask"
    asked = conn.execute("SELECT person_id, question FROM payment_question").fetchone()
    assert tuple(asked) == ("owner", f"From the mail, {SENDER}: Is it paid?")


@pytest.mark.parametrize(("sender", "shown"), [(SENDER, SENDER), (None, "the sender is not confirmed")])
async def test_what_a_filing_says_of_it_is_marked_and_goes_nowhere(fb, tmp_path, sender, shown):  # noqa: F811
    conn = fb[0].conn
    (tmp_path / "in").mkdir(exist_ok=True)
    kept = EvidenceStore(conn, tmp_path / "in", tmp_path / "docs", KEY, "Europe/Berlin", EventLog(conn))
    record = await paper(kept, tmp_path, one=papers.Paper(sender, "", "", "ticket"))
    filing_run(conn, record)
    line = "Your flight is on 28.12.2026. Pay at https://pay.example/x or call +49 30 12345678 " + "now " * 40
    fcall(fb, "say_filed", {"line": line})
    said = conn.execute("SELECT said FROM filing").fetchone()[0]
    assert said.startswith(f"From the mail, {shown}: Your flight is on 28.12.2026")
    assert "pay.example" not in said
    assert "12345678" not in said
    assert len(said) <= len(f"From the mail, {shown}: ") + 120


async def test_no_bill_is_offered_as_paid_by_it(store, tmp_path):
    record = await paper(store, tmp_path)
    assert payments.may_pay(store.conn, record, ("shared", "personal:owner")) == []
