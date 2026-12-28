"""Bills and receipts out of a mail (#986): what a paper of a mail tells is a stranger's word, and a bill is Klepa's to
remind of only when its person pressed that it is theirs."""

import json
import time
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from helpers import OWNER
from klepa_core import filing, merge, papers, payments
from klepa_core.events import EventLog
from klepa_core.evidence import EvidenceStore
from klepa_core.host.tools import Outside, ToolRefused
from klepa_core.modules.bills import Bills
from klepa_core.processing.jobs import Jobs
from klepa_core.search import find
from test_filing_turn import fb, fcall, filing_run  # noqa: F401  (fb is a fixture)
from test_mail_papers import KEY, keep, ready, sending, text
from test_mail_whose import Stand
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


def remembered(conn, record, statement="the landlord has the new account 1234567890", space="personal:owner"):
    conn.execute(
        "INSERT INTO fact(key, version, space_id, statement, quote, source_kind, source_evidence_id, source_page, "
        "status, derived_under_external, created_by, created_at) VALUES ('k1', 1, ?, ?, "
        "'new account is 1234567890', 'record', ?, 1, 'extracted', 0, 'owner', 1)",
        (space, statement, record),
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


@pytest.mark.parametrize("confirmed", [False, True])
async def test_that_the_family_knows_it_already_is_said_without_a_strangers_words(box, store, tmp_path, confirmed):  # noqa: F811
    record = await paper(store, tmp_path, space="shared")
    remembered(store.conn, record, "The landlord is Anna", "shared")
    if confirmed:
        store.conn.execute("INSERT INTO mail_answer VALUES ('owner', ?, 'contract', 1, 1)", (SENDER,))
    turn(box, OWNER, "run-1", "only for me: the landlord is anna", 10)
    said = call(
        box, "remember", {"statement": "the landlord is anna", "quote": "the landlord is anna", "private": True}
    )
    assert "the family's memory has this already (fact:k1" in said["say"]
    assert ("The landlord is Anna" in said["say"]) is confirmed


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
    line = "Your flight is on 28.12.2026. Pay at https://pay.example/x or call +49 30 12345678 " + "now " * 50
    fcall(fb, "plan", {"text": "the flight", "date": "2026-12-28", "todo": False})
    fcall(fb, "say_filed", {"line": line})
    said = conn.execute("SELECT said FROM filing").fetchone()[0]
    assert said.startswith(f"From the mail, {shown}: Your flight is on 28.12.2026")
    assert "pay.example" not in said
    assert "12345678" not in said
    assert said.endswith(("now", "now\u2026"))
    assert len(said) <= len(f"From the mail, {shown}: ") + 300


async def test_no_bill_is_offered_as_paid_by_it(store, tmp_path):
    record = await paper(store, tmp_path)
    assert payments.may_pay(store.conn, record, ("shared", "personal:owner")) == []


# ---- the question about a bill ---------------------------------------------------------------------------------------
OLD, NEW = "DE89370400440532013000", "GB82WEST12345698765432"
WORDS = f"ENERGY. Please pay 42,00 EUR by 28.12.2026 to {OLD}. Your customer number is 1234567890."
ASKED = datetime(2026, 12, 20, 12, 0, tzinfo=ZoneInfo("Europe/Berlin")).timestamp()
HOUR = 3600.0


class Bench(Stand):
    """The question, with a clock of its own and the mail's file on the disk."""

    def __init__(self, store, cfg, tmp_path):
        super().__init__(store, cfg)
        self.time, self.tmp_path, self.jobs = ASKED, tmp_path, Jobs(store.conn, store.events, clock=lambda: self.time)
        self.jobs.pictures_dir = tmp_path / "pictures"
        self.jobs.pictures_dir.mkdir()
        self.whose.bills = Bills(self.whose, self.jobs, store.incoming_dir, ZoneInfo("Europe/Berlin"))

    async def bill(self, words=WORDS, *, sender=SENDER, due="2026-12-28", money="42 EUR", number=1, **more):
        one = papers.Paper(sender, "Energy", "Your bill", "bill", money, due)
        data = f"%PDF bill {number}".encode()
        row, _ = await keep(self.store, self.tmp_path, paper=one, number=number, data=data, **more)
        self.conn.execute("UPDATE mail_paper SET created_at = ? WHERE evidence_id = ?", (self.time, row["id"]))
        if words is not None:
            self.read(row, words)
        return row

    def read(self, row, words):
        text(self.store, row["id"], words)

    def asks(self, message_id=50):
        self.whose.step()
        self.sent(message_id)
        return [payload["text"] for method, _, payload in self.outbound() if method == "sendMessage"]

    def accepted(self):
        rows = self.conn.execute("SELECT account, shared FROM mail_payee ORDER BY account")
        return [tuple(row) for row in rows]

    def buttons(self):
        """What the last message carries."""
        lines = self.outbound()[-1][2].get("reply_markup", {}).get("inline_keyboard", [])
        return [button["text"] for line in lines for button in line]


@pytest.fixture
def bench(core_db, tmp_path):
    cfg, conn, _ = core_db
    cfg.incoming_dir.mkdir(mode=0o700, exist_ok=True)
    one = EvidenceStore(conn, cfg.incoming_dir, cfg.documents_dir, KEY, cfg.timezone, EventLog(conn))
    return Bench(one, cfg, tmp_path)


async def test_a_first_bill_is_asked_about(bench):
    await bench.bill()
    assert bench.asks() == [f"Bill from the mail: 42 EUR by 28 December\nFrom: {SENDER}\n\nAre you expecting it?"]
    assert bench.buttons() == ["Yes, for all", "Yes, only me", "Not mine"]
    assert len(bench.asks()) == 1  # a minute later


@pytest.mark.parametrize(("money", "due", "shown"), [
    ("43 EUR", "2026-12-28", "\u201cTicket\u201d by 28 December"),
    ("42 EUR now www.pay.example", "2026-12-28", "\u201cTicket\u201d by 28 December"),
    ("42", "2026-12-28", "\u201cTicket\u201d by 28 December"),
    ("42 EUR", "2026-12-29", "42 EUR"),
    ("42 EUR", "soon", "42 EUR"),
    (None, None, "\u201cTicket\u201d"),
])  # fmt: skip
async def test_only_what_the_paper_says_is_shown(bench, money, due, shown):
    await bench.bill(money=money, due=due)
    assert bench.asks()[0].startswith(f"Bill from the mail: {shown}\nFrom:")


async def test_a_file_with_no_name(bench):
    row = await bench.bill(money=None, due=None)
    bench.conn.execute("UPDATE evidence SET original_name = '.pdf' WHERE id = ?", (row["id"],))
    assert bench.asks()[0].startswith("Bill from the mail: no name\nFrom:")


async def test_it_waits_until_the_paper_is_read(bench):
    row = await bench.bill(None)
    bench.jobs.add(row["id"], "pdf")
    bench.time += 599
    assert bench.asks() == []
    bench.time += 1
    assert bench.asks()[0].startswith("Bill from the mail: \u201cTicket\u201d\nFrom:")
    bench.conn.execute("UPDATE job SET state = 'done'")
    bench.read(row, WORDS)
    assert len(bench.asks()) == 1  # nothing in it that they would have to know
    assert bench.press("all")
    assert bench.accepted() == [(OLD, 1)]


async def test_an_account_read_only_after_the_question(bench):
    bench.conn.execute("INSERT INTO mail_payee VALUES ('owner', ?, ?, 1, 1)", (SENDER, OLD))
    row = await bench.bill(None)
    bench.time += 600
    assert "account" not in bench.asks()[0]  # nobody knows yet
    bench.read(row, WORDS.replace(OLD, NEW))
    _, second = bench.asks(51)
    assert "not the one from before" in second


@pytest.mark.parametrize("unread", [
    "INSERT INTO scan_page(evidence_id, page) VALUES (?, 2)",  # its reading failed, or is not queued yet
    "UPDATE job SET note = 'cut off' WHERE evidence_id = ?",
    "UPDATE job SET state = 'failed' WHERE evidence_id = ?",
])  # fmt: skip
async def test_one_read_in_part_is_never_of_a_series(bench, unread):
    """What was not read may name another account."""
    bench.conn.execute("INSERT INTO mail_payee VALUES ('owner', ?, ?, 1, 1)", (SENDER, OLD))
    row = await bench.bill()
    bench.jobs.add(row["id"], "pdf")
    bench.conn.execute("UPDATE job SET state = 'done'")
    bench.conn.execute(unread, (row["id"],))
    assert bench.asks() == []
    bench.time += 600
    [asked] = bench.asks()
    assert "Are you expecting it?" in asked
    assert "account" not in asked
    assert bench.conn.execute("SELECT settled_at FROM mail_paper").fetchone()[0] is None


async def test_a_stop_before_the_second_question_loses_no_warning(bench, monkeypatch):
    bench.conn.execute("INSERT INTO mail_payee VALUES ('owner', ?, ?, 1, 1)", (SENDER, OLD))
    row = await bench.bill(None)
    bench.time += 600
    bench.asks()
    bench.read(row, WORDS.replace(OLD, NEW))
    with monkeypatch.context() as patch:
        patch.setattr(bench.whose.bills, "_send", lambda *_: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            bench.whose.bills.step()
    assert "not the one from before" in bench.asks(51)[1]


async def test_one_of_a_series_read_only_after_the_question(bench):
    bench.conn.execute("INSERT INTO mail_payee VALUES ('owner', ?, ?, 1, 1)", (SENDER, OLD))
    row = await bench.bill(None)
    bench.time += 600
    bench.asks()
    bench.read(row, WORDS)
    assert len(bench.asks()) == 1
    assert bench.last().startswith("Kept for all")
    assert bench.record(row)["space_id"] == "shared"


@pytest.mark.parametrize(("choice", "space"), [("all", "shared"), ("mine", "personal:owner")])
async def test_yes(bench, choice, space):
    row = await bench.bill()
    bench.asks()
    assert bench.press(choice)
    assert not bench.press(choice)
    assert not papers.waits(bench.conn, row["id"])
    assert bench.record(row)["space_id"] == space
    assert bench.accepted() == [(OLD, int(choice == "all"))]
    assert not papers.unconfirmed(bench.conn, row["id"])
    assert bench.last().startswith("Kept for")
    assert bench.buttons() == []
    # the next one of the series needs no press
    after = await bench.bill(number=2)
    assert len(bench.asks()) == 1
    assert bench.record(after)["space_id"] == space
    assert not papers.unconfirmed(bench.conn, after["id"])


@pytest.mark.parametrize("person", ["member", None])
async def test_nobody_else_presses(bench, person):
    row = await bench.bill()
    bench.asks()
    for choice in ("all", "mine", "no"):
        assert not bench.press(choice, person)
    assert papers.waits(bench.conn, row["id"])


@pytest.mark.parametrize(
    ("words", "warning"),
    [
        (WORDS.replace(OLD, NEW), "The account to pay to is not the one from before."),
        (WORDS + f" Or to {NEW}", "The account to pay to is not the one from before."),
        (WORDS.replace(OLD, "our account"), "The paper does not say which account to pay to"),
    ],
)
async def test_another_account_is_said(bench, words, warning):
    bench.conn.execute("INSERT INTO mail_payee VALUES ('owner', ?, ?, 1, 1)", (SENDER, OLD))
    row = await bench.bill(words)
    assert f"\n\n{warning}" in bench.asks()[0]
    assert papers.waits(bench.conn, row["id"])


async def test_the_accounts_of_another_sender_say_nothing(bench):
    bench.conn.execute("INSERT INTO mail_payee VALUES ('owner', 'other@energy.example', ?, 1, 1)", (OLD,))
    bench.conn.execute("INSERT INTO mail_payee VALUES ('member', ?, ?, 1, 1)", (SENDER, OLD))
    await bench.bill()
    assert "account" not in bench.asks()[0]


async def test_accounts_for_all_and_for_them_alone_are_asked_about(bench):
    for account, shared in ((OLD, 1), (NEW, 0)):
        bench.conn.execute("INSERT INTO mail_payee VALUES ('owner', ?, ?, ?, 1)", (SENDER, account, shared))
    await bench.bill(f"{WORDS} {NEW}")
    assert "account" not in bench.asks()[0]


async def test_a_sender_nobody_vouches_for_is_asked_about_each_time(bench):
    for number in (1, 2):
        await bench.bill(sender=None, number=number)
        assert len(bench.asks(50 + number)) == number
        assert "(the sender is not confirmed)" in bench.last()
        assert bench.press("all")
    assert bench.accepted() == []


@pytest.mark.parametrize(
    ("due", "early", "late"),
    [("2026-12-28", (27, 9), (27, 10)), (None, (22, 9), (22, 10))],
)
async def test_once_more_and_no_more(bench, due, early, late):
    zone = ZoneInfo("Europe/Berlin")
    row = await bench.bill(due=due)
    bench.asks()
    old = bench.button("all")
    bench.time = datetime(2026, 12, *early, 59, tzinfo=zone).timestamp()
    assert len(bench.asks()) == 1
    bench.time = datetime(2026, 12, *late, 1, tzinfo=zone).timestamp()
    first, second = bench.asks(51)
    assert first == second
    edits = [payload for method, _, payload in bench.outbound() if method == "editMessageText"]
    assert [(one["message_id"], one["text"], "reply_markup" in one) for one in edits] == [(50, first, False)]
    used = bench.conn.execute("SELECT used_at FROM button_action WHERE id = ?", (old["id"],)).fetchone()
    assert used["used_at"] is not None
    bench.time += 30 * 24 * HOUR
    assert len(bench.asks()) == 2
    assert papers.waits(bench.conn, row["id"])
    assert bench.press("mine")
    assert bench.outbound()[-1][2]["message_id"] == 51


@pytest.mark.parametrize("due", ["2026-12-21", "2026-12-20", "2026-11-28"])
async def test_no_second_question_right_behind_the_first(bench, due):
    day = f"{due[8:]}.{due[5:7]}.2026"
    await bench.bill(WORDS.replace("28.12.2026", day), due=due)
    bench.asks()
    for _ in range(20):
        bench.time += 12 * HOUR
        assert len(bench.asks()) == 1


async def test_sent_in_the_chat_it_is_answered(bench):
    row = await bench.bill()
    bench.asks()
    await bench.store.ingest(sending(data=b"%PDF bill 1"), ready(bench.store))
    bench.whose.closed(row["id"])
    assert bench.last().startswith("Kept for all")
    assert not bench.press("no")
    before = bench.outbound()
    bench.whose.step()
    assert bench.outbound() == before


# ---- not mine --------------------------------------------------------------------------------------------------------
async def test_not_mine_and_back(bench):
    row = await bench.bill()
    bench.asks()
    digest = bench.record(row)["sha256"]
    assert bench.press("no")
    assert bench.record(row)["state"] == "deleted"
    assert papers.already(bench.conn, "owner", digest) is None
    assert find(bench.conn, ["personal:owner"], merge.LIVE, ["energy"], 5) == []
    assert bench.last() == "Not kept: bill \u201cTicket\u201d"
    assert bench.buttons() == ["Bring it back"]
    assert bench.whose.muted("owner", SENDER)
    assert not bench.whose.muted("member", SENDER)
    bench.sent()
    assert len(bench.asks()) == 1
    bench.time += 23 * HOUR
    assert not bench.press("back", "member")
    assert bench.press("back")
    assert not bench.press("back")
    assert bench.record(row)["state"] == "stored"
    assert papers.waits(bench.conn, row["id"])
    assert not bench.whose.muted("owner", SENDER)
    method, _, payload = bench.outbound()[-1]
    assert (method, payload["message_id"]) == ("editMessageText", 50)  # the same message asks again
    assert "42 EUR by 28 December" in payload["text"]
    assert bench.buttons() == ["Yes, for all", "Yes, only me", "Not mine"]
    assert len(bench.asks()) == 1
    assert bench.press("no")
    assert bench.last() == "Not kept: bill \u201cTicket\u201d"
    assert bench.press("back")
    assert bench.press("all")
    assert bench.record(row)["space_id"] == "shared"


async def test_one_put_away_while_it_was_read_is_read_when_it_is_back(bench):
    row = await bench.bill(None)
    bench.jobs.add(row["id"], "pdf")
    bench.jobs.claim()
    bench.time += 600
    bench.asks()
    assert bench.press("no")
    assert bench.conn.execute("SELECT state FROM job").fetchone()[0] == "cancelled"
    assert bench.jobs.recover() == 0
    assert bench.press("back")
    assert bench.conn.execute("SELECT state FROM job").fetchone()[0] == "queued"
    assert bench.record(row)["state"] == "stored"
    bench.conn.execute("UPDATE job SET state = 'cancelled'")  # Core stopped right after they brought it back
    bench.whose.bills.step()
    assert bench.conn.execute("SELECT state FROM job").fetchone()[0] == "queued"


async def test_a_day_later_it_is_gone(bench, monkeypatch):
    row = await bench.bill()
    bench.jobs.add(row["id"], "pdf")
    bench.conn.execute("UPDATE job SET state = 'done'")
    bench.asks()
    file = bench.store.incoming_dir / row["incoming_path"]
    drawn = bench.jobs.pictures_dir / "drawn.jpg"
    drawn.write_bytes(b"jpeg")
    bench.conn.execute("INSERT INTO thumb VALUES (?, 1, 'drawn.jpg', 1)", (bench.record(row)["sha256"],))
    bench.press("no")
    bench.time += 24 * HOUR - 1
    bench.whose.step()
    assert file.exists()
    bench.time += 1
    assert not bench.press("back")
    with monkeypatch.context() as stopped:
        stopped.setattr(papers, "erase", lambda conn, record: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            bench.whose.step()
    assert not file.exists()
    bench.whose.step()
    assert not drawn.exists()
    for table in (*papers.ROWS, "thumb"):
        assert bench.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    left = " ".join(str(tuple(one)) for one in bench.conn.execute("SELECT * FROM mail_paper"))
    assert "Energy" not in left
    bench.whose.step()


async def test_kept_again_by_hand_it_is_a_new_record(bench):
    ids = []
    for _ in range(3):
        row = await bench.bill()
        ids.append(row["id"])
        bench.asks()
        assert bench.press("no")
    assert len(set(ids)) == 3
    again = await bench.bill()
    assert again["id"] not in ids
    assert (await bench.bill(None))["id"] == again["id"]
    assert bench.conn.execute("SELECT COUNT(*) FROM evidence WHERE state = 'stored'").fetchone()[0] == 1


async def test_one_that_came_anew_is_not_brought_back_too(bench):
    await bench.bill()
    bench.asks()
    bench.press("no")
    back = bench.button("back")
    await bench.bill()
    assert not bench.whose.pressed(back, "owner")
    assert bench.conn.execute("SELECT COUNT(*) FROM evidence WHERE state = 'stored'").fetchone()[0] == 1


# ---- a bill that was kept as something else --------------------------------------------------------------------------
LEASE = f"The rent of 42,00 EUR is paid each month, first by 28.12.2026, to {OLD}."
RENT = {
    "text": "pay the rent",
    "date": "2026-12-28",
    "repeat": {"kind": "monthly", "day": 28},
    "kind": "due",
    "nudge": True,
}


class Desk(Bench):
    """The filing of a contract out of a mail."""

    def __init__(self, fb, store, cfg, tmp_path):  # noqa: F811
        super().__init__(store, cfg, tmp_path)
        self.fb = fb

    async def contract(self, words=LEASE, *, sender=SENDER, **more):
        row, _ = await keep(
            self.store, self.tmp_path, paper=papers.Paper(sender, "Homes", "Lease", "contract"), waits=False, **more
        )
        self.read(row, words)
        self.extraction = filing_run(self.conn, row["id"])
        self.conn.execute(
            "INSERT INTO fact(key, version, space_id, statement, field_kind, field_value, quote, source_kind, "
            "source_evidence_id, source_page, status, derived_under_external, created_by, created_at) VALUES "
            "('k1', 1, ?, 'the rent', 'date', '2026-12-28', 'by 28.12.2026', 'record', ?, 1, 'extracted', 0, "
            "'owner', 1)",
            (row["space_id"], row["id"]),
        )
        return row

    def does(self, tool, **params):
        return fcall(self.fb, tool, params)

    def held(self, tool, **params):
        with pytest.raises(ToolRefused, match="Klepa asks them first"):
            self.does(tool, **params)

    def ends(self, state="done"):
        self.conn.execute("UPDATE filing SET state = ?, ended_at = ?", (state, self.time))

    def begins(self):
        """It is filed again, in a turn of its own."""
        self.conn.execute(
            "UPDATE filing SET state = 'running', host_message_id = (SELECT host_message_id FROM host_run)"
        )

    def filing(self):
        return tuple(self.conn.execute("SELECT state, fresh, said FROM filing").fetchone())

    def items(self):
        return [row["text"] for row in self.conn.execute("SELECT text FROM item ORDER BY id")]


@pytest.fixture
def desk(fb, core_db, tmp_path):  # noqa: F811
    cfg, conn, _ = core_db
    assert fb[0].conn is conn
    cfg.incoming_dir.mkdir(mode=0o700, exist_ok=True)
    one = EvidenceStore(conn, cfg.incoming_dir, cfg.documents_dir, KEY, cfg.timezone, EventLog(conn))
    return Desk(fb, one, cfg, tmp_path)


HELD_ASKS = (
    "A paper from the mail has something in it to pay or to do by a day: contract \u201cTicket\u201d by 28 December\n"
    f"From: {SENDER}\n\nShall I remind you of it?"
)


async def test_a_contract_that_bills_is_held_and_asked_about_once(desk):
    row = await desk.contract()
    desk.held("plan", **RENT)
    for tool, params in (("plan", {"text": "sign it"}), ("matter", {"title": "Rent"})):
        desk.held(tool, **params)
    assert desk.items() == []
    assert desk.asks() == []  # its filing is not over
    desk.held("say_filed", line="Added the rent")
    desk.ends()
    assert desk.asks() == [HELD_ASKS]
    assert desk.buttons() == ["Yes", "Do not remind"]
    desk.time += 40 * 24 * HOUR
    assert len(desk.asks()) == 1
    assert not desk.press("yes", "member")
    assert desk.press("yes")
    assert not desk.press("stay")
    assert desk.last() == "I will remind you: contract \u201cTicket\u201d"
    assert desk.accepted() == [(OLD, 0)]
    assert desk.filing() == ("queued", 1, None)
    assert "who said that what is to be paid in it is theirs" in filing.filing_text(
        desk.conn, desk.extraction, {}, date(2026, 12, 20), ZoneInfo("Europe/Berlin")
    )
    desk.begins()
    assert desk.does("plan", **RENT)["status"] == "planned"
    assert desk.record(row)["space_id"] == "personal:owner"


async def test_a_thing_to_do_by_a_day_is_held_though_the_model_names_no_kind(desk):
    """What is left out makes it due, as a bill is."""
    await desk.contract()
    desk.held("plan", text="Pay the invoice 499 EUR", date="2026-12-28")
    assert desk.items() == []


async def test_what_a_filing_calls_a_thing_leads_nowhere(desk):
    await desk.contract()
    desk.does("plan", text="Visit, see www.pay.example or call +49 30 1234567", date="2026-12-28", kind="event")
    [text] = desk.items()
    assert text.startswith("Visit")
    assert "pay.example" not in text
    assert "1234567" not in text


async def test_do_not_remind_keeps_the_contract(desk):
    row = await desk.contract()
    desk.held("plan", **RENT)
    desk.ends("failed")
    desk.asks()
    assert desk.press("stay")
    assert not desk.press("yes")
    assert desk.record(row)["state"] == "stored"
    assert not desk.whose.muted("owner", SENDER)
    assert desk.accepted() == []
    desk.time += 40 * 24 * HOUR
    assert len(desk.asks()) == 1
    assert filing.catch_up(desk.conn, date(2026, 12, 20), desk.time) == 0
    desk.conn.execute("DELETE FROM filing")
    assert filing.catch_up(desk.conn, date(2026, 12, 20), desk.time) == 0
    assert not filing.queue_for(desk.conn, desk.extraction, desk.time)


async def test_yes_after_its_text_was_read_again(desk):
    await desk.contract()
    desk.held("plan", **RENT)
    desk.ends()
    desk.asks()
    desk.conn.execute("DELETE FROM filing")
    desk.time += 5 * 24 * HOUR
    assert desk.press("yes")
    assert desk.filing() == ("queued", 1, None)


@pytest.mark.parametrize("words", ["another account", "no account"])
async def test_a_held_one_says_of_another_account_too(desk, words):
    desk.conn.execute("INSERT INTO mail_payee VALUES ('owner', ?, ?, 0, 1)", (SENDER, OLD))
    await desk.contract(LEASE.replace(OLD, NEW if words == "another account" else "us"))
    desk.held("plan", **RENT)
    desk.ends()
    [asked] = desk.asks()
    assert ("not the one from before" in asked, "does not say which account" in asked) == (
        words == "another account", words == "no account",
    )  # fmt: skip


async def test_a_paper_of_a_known_series_is_filed_unasked(desk):
    desk.conn.execute("INSERT INTO mail_payee VALUES ('owner', ?, ?, 0, 1)", (SENDER, OLD))
    await desk.contract()
    assert desk.does("plan", **RENT)["status"] == "planned"
    desk.ends()
    assert desk.asks() == []


async def test_a_flight_needs_no_question(desk):
    await desk.contract("Your flight is on 28.12.2026")
    done = desk.does("plan", text="Flight", date="2026-12-28", todo=False, kind="event")
    assert done["status"] == "planned"
    desk.ends()
    assert desk.asks() == []


async def test_what_was_added_before_the_refusal_is_not_added_twice(desk):
    await desk.contract()
    signing = {"text": "Meet the landlord", "date": "2027-02-02", "todo": False}
    first = desk.does("plan", **signing)
    desk.held("plan", **RENT)
    desk.ends()
    desk.asks()
    assert desk.press("yes")
    desk.begins()
    desk.conn.execute("UPDATE item SET state = 'done' WHERE id = ?", (int(first["id"][1:]),))
    desk.does("plan", **signing)
    assert desk.items() == ["Meet the landlord"]


async def test_a_mail_moves_no_bill_that_is_there(desk):
    turn(desk.fb, OWNER, "run-9", "the rent is monthly", 90)
    bill = call(desk.fb, "plan", RENT | {"date": "2027-02-28"}, run_id="run-9")["id"]
    before = [tuple(row) for row in desk.conn.execute("SELECT * FROM due_period")]
    await desk.contract()
    desk.held("plan", id=bill, date="2027-03-28")
    assert [tuple(row) for row in desk.conn.execute("SELECT * FROM due_period")] == before
    assert desk.conn.execute("SELECT on_date FROM item").fetchone()[0] == "2027-02-28"


async def test_a_paper_sent_in_the_chat_is_never_held(desk):
    row = await desk.contract()
    desk.conn.execute("UPDATE evidence SET channel = 'telegram' WHERE id = ?", (row["id"],))
    assert desk.does("plan", **RENT)["status"] == "planned"
