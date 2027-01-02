"""#1250: whoever says that they pay a bill of the family's has it: its morning line, the question whether it is paid,
and the word about the others' summaries. Everybody says so for themself alone, and who paid it until now is told."""

import json
from datetime import date

import pytest

from helpers import MEMBER, OWNER
from klepa_core import matters, periods, whose_summaries
from klepa_core.host.tools import ToolRefused
from klepa_core.recurrence import Rule
from test_filing_turn import fb, fcall, filing_run  # noqa: F401  (fb is a fixture)
from test_memory_tools import mem, module_said  # noqa: F401  (mem is a fixture)
from test_nudges import (  # noqa: F401  (scene is a fixture)
    QUIET,
    TODAY,
    ZONE,
    confirm,
    lines,
    messages,
    row,
    scene,
    written,
)
from test_plan_tools import box, texts  # noqa: F401  (box is a fixture)
from test_receipt_pays_bill import QUESTION, a_receipt, doubted, morning, on, questions, sent  # noqa: F401
from test_tools import NOW, store
from test_whose_summaries import RUNS, says, seen, told  # noqa: F401  (told is a fixture)

PAID_BY_ME = {"id": "i1", "payer": "me"}


def internet(conn, *, source="document", creator="owner", space="shared", nudge=1, matter=True):
    item = matters.new_item(conn, space_id=space, created_by=creator, text="Internet", on_date=date(2027, 1, 20),
                            rule=Rule("monthly", day=20), todo=True, kind="due", now=NOW - 100,
                            source=source)  # fmt: skip
    thing = None
    if matter:
        thing = matters.new_matter(conn, space_id=space, title="Flat", notes="", created_by=creator, now=NOW - 100)
    matters.update_item(conn, item, NOW - 100, nudge=nudge, matter_id=thing)
    if matter:
        periods.ensure_rows(conn, TODAY, ZONE, NOW - 100)
    return item


def payer(conn, item=1):
    return matters.bill_person(conn.execute("SELECT * FROM item WHERE id = ?", (item,)).fetchone(), "owner")


# ---- who has it ----------------------------------------------------------------------------------------------------
def test_who_says_that_they_pay_it_has_it(box):  # noqa: F811
    conn = box[0].conn
    internet(conn)
    assert payer(conn) == "owner"
    answer = says(box, MEMBER, "I pay the internet myself", **PAID_BY_ME)
    assert (payer(conn), answer["status"]) == ("member", "changed")
    says(box, OWNER, "I pay the internet again", **PAID_BY_ME)
    assert payer(conn) == "owner"
    assert conn.execute("SELECT payer FROM item").fetchone()[0] is None  # by Core's own rule, as before


def test_ones_own_name_is_me(box):  # noqa: F811
    internet(box[0].conn)
    says(box, MEMBER, "I pay the internet", id="i1", payer="Member")
    assert payer(box[0].conn) == "member"


@pytest.mark.parametrize(("chat", "name"), [(OWNER, "Member"), (MEMBER, "Owner")])
def test_nobody_puts_it_on_another(box, chat, name):  # noqa: F811
    internet(box[0].conn)
    if chat == MEMBER:
        says(box, MEMBER, "I pay the internet", **PAID_BY_ME)
    had = payer(box[0].conn)
    with pytest.raises(ToolRefused, match=f"only {name} can .* do not say or note that {name} pays it"):
        says(box, chat, f"{name} pays the internet", id="i1", payer=name, text="Internet and phone")
    assert payer(box[0].conn) == had
    assert box[0].conn.execute("SELECT text FROM item").fetchone()[0] == "Internet"


def refused_and_noted(box, *facts, item="i1", words="Member pays the internet now, not me"):  # noqa: F811
    """The model asks for the bill to be another's and notes it in one step, so it cannot have read the refusal."""
    from test_memory_tools import call, turn

    run = f"notes-{next(RUNS)}"
    turn(box, OWNER, run, words, 500 + next(RUNS))
    with pytest.raises(ToolRefused, match="only Member can"):
        call(box, "plan", {"id": item, "payer": "Member"}, run)
    return [lambda fact=fact: call(box, "remember", fact, run) for fact in facts]


NOTED = {"statement": "Member pays the internet bill now", "quote": "Member pays the internet now", "about": "internet"}


def noted(box):  # noqa: F811
    return [row[0] for row in box[0].conn.execute("SELECT statement FROM fact ORDER BY rowid")]


@pytest.mark.parametrize("more", [{}, {"private": True}, {"for_everyone": True}])
def test_nor_is_it_noted_of_them_in_the_same_turn(box, more):  # noqa: F811
    """Played on the real model: the bill stayed the owner's, and she "remembered" that the other pays it."""
    internet(box[0].conn)
    [note] = refused_and_noted(box, NOTED | more)
    with pytest.raises(ToolRefused, match=r"only Member can .* do not say or note that Member pays it"):
        note()
    assert noted(box) == []


def test_what_else_they_said_is_noted(box):  # noqa: F811
    internet(box[0].conn)
    size = {"statement": "Member's shoe size is 38", "quote": "Member's shoe size is 38"}
    mine = {"statement": "Owner pays the internet until spring", "quote": "I pay the internet until spring"}
    room = {"statement": "Member's room in the flat is blue", "quote": "Member's room in the flat is blue"}
    words = ". ".join(["Member pays the internet now", *(fact["quote"] for fact in (size, mine, room))])
    for note in refused_and_noted(box, size, mine, room, words=words):
        assert note()["status"] == "remembered"
    assert noted(box) == [size["statement"], mine["statement"], room["statement"]]


def test_their_name_is_no_word_of_the_bill(box):  # noqa: F811
    """Words are held against each other by their beginnings, and a provider's name may begin as a member's."""
    internet(box[0].conn)
    box[0].conn.execute("UPDATE item SET text = 'Membranet internet'")
    other = {"statement": "Member pays the kindergarten", "quote": "Member pays the kindergarten"}
    [note] = refused_and_noted(box, other, words="Member pays the internet now. Member pays the kindergarten")
    assert note()["status"] == "remembered"


def test_a_later_turn_may_note_it(box):  # noqa: F811
    from test_memory_tools import call, turn

    internet(box[0].conn)
    refused_and_noted(box)
    says(box, MEMBER, "I pay the internet", **PAID_BY_ME)
    turn(box, MEMBER, "later", "Member pays the internet now", 900)
    assert call(box, "remember", NOTED, "later")["status"] == "remembered"


def test_a_bill_they_may_not_see_is_not_told_by_a_refused_note(box):  # noqa: F811
    """The note is taken as if there were no such bill: a refusal would tell of it."""
    internet(box[0].conn, space="personal:member", creator="member", matter=False)
    [note] = refused_and_noted(box, NOTED)
    assert note()["status"] == "remembered"


@pytest.mark.parametrize("nudge", [0, 1])
def test_only_a_bill_has_one(box, nudge):  # noqa: F811
    internet(box[0].conn, nudge=0)
    if nudge:  # it becomes one in this very call
        says(box, MEMBER, "I pay it, remind me till I have", **PAID_BY_ME, nudge=True)
        assert payer(box[0].conn) == "member"
        return
    with pytest.raises(ToolRefused, match="payer: "):
        says(box, MEMBER, "I pay it", **PAID_BY_ME)


def test_a_private_bill_stays_its_persons(box):  # noqa: F811
    conn = box[0].conn
    item = internet(conn, space="personal:owner", matter=False)
    with pytest.raises(ToolRefused):
        says(box, MEMBER, "I pay it", **PAID_BY_ME)
    conn.execute("UPDATE item SET payer = 'member' WHERE id = ?", (item,))  # one that was the family's before
    assert payer(conn) == "owner"
    [bill] = conn.execute("SELECT * FROM item").fetchall()
    assert not matters.item_visible(conn, "member", bill)


def test_one_that_another_planned_is_taken_over_too(box):  # noqa: F811
    conn = box[0].conn
    internet(conn, source="person")
    says(box, MEMBER, "I pay it", **PAID_BY_ME)
    assert payer(conn) == "member"
    conn.execute("UPDATE item SET matter_id = NULL")  # and it does not go out of their sight with its thing
    [item] = conn.execute("SELECT * FROM item").fetchall()
    assert matters.item_visible(conn, "member", item)


def test_a_bill_made_by_who_pays_it(box):  # noqa: F811
    made = says(box, MEMBER, "remind me of the rent, I pay it", text="Rent", date="2027-01-20", kind="due",
                repeat={"kind": "monthly", "day": 20}, nudge=True, payer="me")  # fmt: skip
    assert (made["status"], payer(box[0].conn), texts(box[0].conn, "bill_taken")) == ("planned", "member", [])


# ---- not by a paper or a letter ------------------------------------------------------------------------------------
def test_a_filing_says_nothing_of_it(fb):  # noqa: F811
    conn = fb[0].conn
    internet(conn)
    store(conn, "r1", "member", "bill.pdf")
    filing_run(conn, "r1")
    fcall(fb, "plan", PAID_BY_ME | {"date": "2027-01-21"})
    assert conn.execute("SELECT payer FROM item").fetchone()[0] is None


def test_nor_does_the_turn_that_read_a_letter(box, tmp_path):  # noqa: F811
    from test_memory_tools import call, turn

    internet(box[0].conn)
    turn(box, MEMBER, "mail", "what does the letter say?", 100 + next(RUNS))
    module_said(box, tmp_path, "read", run="mail")
    with pytest.raises(ToolRefused, match="a stranger's words"):
        call(box, "plan", PAID_BY_ME, run_id="mail")
    assert payer(box[0].conn) == "owner"


# ---- who paid it until now -----------------------------------------------------------------------------------------
def test_who_paid_it_until_now_is_told_once(box):  # noqa: F811
    conn, locale = box[0].conn, box[0].reminders.locale
    internet(conn)
    answer = says(box, MEMBER, "I pay the internet", **PAID_BY_ME)
    line = locale.text("bill_taken_by").format(who="Member", text="Internet")
    assert texts(conn, "bill_taken") == [(OWNER, line)]
    assert "Owner" in answer["say"]
    assert "2 days before its day, on it, then each morning till paid" in answer["say"]  # not every morning before it
    again = says(box, MEMBER, "I pay the internet", **PAID_BY_ME)  # it is theirs already
    assert len(texts(conn, "bill_taken")) == 1
    assert "Owner" not in again["say"]


def test_at_night_it_waits_for_the_morning(box):  # noqa: F811
    from datetime import datetime

    conn, reminders = box[0].conn, box[0].reminders
    internet(conn)
    night = datetime(2027, 1, 15, 23, 30, tzinfo=ZONE).timestamp()
    reminders.clock = lambda: night
    says(box, MEMBER, "I pay the internet", **PAID_BY_ME)
    [held] = conn.execute("SELECT next_attempt_at FROM outbound WHERE idempotency_key LIKE 'bill_taken%'").fetchone()
    assert datetime.fromtimestamp(held, ZONE) == datetime(2027, 1, 16, QUIET[1].hour, tzinfo=ZONE)
    says(box, OWNER, "no, I pay it", **PAID_BY_ME)  # what waited for them is true no more
    waits = "SELECT chat_id FROM outbound WHERE idempotency_key LIKE 'bill_taken%' AND state = 'PENDING'"
    assert [tuple(one) for one in conn.execute(waits)] == [(MEMBER,)]


# ---- the morning's line --------------------------------------------------------------------------------------------
def test_the_morning_line_goes_to_who_pays(scene):  # noqa: F811
    item = internet(scene.conn, matter=False)
    due = row(scene, item, "2027-01-15")
    matters.update_item(scene.conn, item, NOW, payer="member")
    assert scene.nudges.queue(TODAY.isoformat()) == 1
    assert (lines(scene, "owner"), lines(scene, "member")) == ([], [(item, [due])])


def test_a_line_that_waits_to_go_leaves_it_out(scene):  # noqa: F811
    taken, other = internet(scene.conn, matter=False), internet(scene.conn, matter=False)
    matters.update_item(scene.conn, other, NOW, text="Water")
    for item in (taken, other):
        row(scene, item, "2027-01-15")
    scene.nudges.turns = True
    scene.nudges.queue(TODAY.isoformat())
    written(scene, "Internet and water are due today")
    matters.update_item(scene.conn, taken, NOW, payer="member")
    scene.nudges.send_pending()
    [(chat, text, buttons)] = messages(scene)
    assert (chat, "Water" in text, "nternet" in text, len(buttons)) == (OWNER, True, False, 1)


def test_nor_does_one_go_with_nothing_else_in_it(scene):  # noqa: F811
    item = internet(scene.conn, matter=False)
    row(scene, item, "2027-01-15")
    scene.nudges.queue(TODAY.isoformat())
    matters.update_item(scene.conn, item, NOW, payer="member")
    scene.nudges.send_pending()
    assert messages(scene) == []


def test_the_button_of_a_line_that_went_still_closes_it(scene):  # noqa: F811
    """Who paid it until now may have paid this one already."""
    item = internet(scene.conn, matter=False)
    due = row(scene, item, "2027-01-15")
    scene.nudges.queue(TODAY.isoformat())
    scene.nudges.send_pending()
    confirm(scene)
    matters.update_item(scene.conn, item, NOW, payer="member")
    assert scene.nudges.settle_lines() == 0
    button = scene.conn.execute("SELECT * FROM button_action").fetchone()
    assert scene.nudges.pressed(button, "owner") is True
    assert scene.conn.execute("SELECT state FROM due_period WHERE id = ?", (due,)).fetchone()[0] == "done"


# ---- the summaries -------------------------------------------------------------------------------------------------
def test_who_pays_says_it_for_the_others(box, told):  # noqa: F811
    internet(box[0].conn)
    says(box, MEMBER, "I pay the internet", **PAID_BY_ME)
    assert told() == {"owner", "member"}
    says(box, OWNER, "not in Member's", id="i1", in_summary=False, summaries_of="Member")
    assert told() == {"owner", "member"}  # it is the owner's to say no more
    says(box, MEMBER, "not in Owner's", id="i1", in_summary=False, summaries_of="Owner")
    assert told() == {"member"}


def test_both_in_one_call(box, told):  # noqa: F811
    internet(box[0].conn)
    says(box, MEMBER, "I pay it, leave it out of Owner's", **PAID_BY_ME, in_summary=False, summaries_of="Owner")
    assert told() == {"member"}


@pytest.mark.parametrize("whose", ["Member", "all"])
def test_what_another_left_out_of_theirs_is_told_to_who_pays(box, told, whose):  # noqa: F811
    internet(box[0].conn)
    says(box, OWNER, "leave it out", id="i1", in_summary=False, summaries_of=whose)
    assert "member" not in told()
    says(box, MEMBER, "I pay the internet", **PAID_BY_ME)
    assert told() == ({"owner", "member"} if whose == "Member" else {"member"})


def test_their_own_word_about_their_own_stays(box, told):  # noqa: F811
    internet(box[0].conn)
    says(box, MEMBER, "not in my summaries", id="i1", in_summary=False)
    says(box, MEMBER, "I pay the internet", **PAID_BY_ME)
    assert told() == {"owner"}


def test_the_others_summary_says_whose_it_is(box):  # noqa: F811
    conn = box[0].conn
    internet(conn)
    says(box, MEMBER, "I pay the internet", **PAID_BY_ME)
    [item] = conn.execute("SELECT * FROM item").fetchall()
    people = ("owner", "member")
    assert whose_summaries.others_alone(conn, item, "owner", "owner", people) == ("member",)
    assert whose_summaries.others_alone(conn, item, "member", "owner", people) == ()


# ---- what is shown, and a later paper ------------------------------------------------------------------------------
def test_matters_says_who_pays_it(box):  # noqa: F811
    internet(box[0].conn)
    assert (seen(box, OWNER)["payer"], seen(box, MEMBER)["payer"]) == ("Owner", "Owner")
    says(box, MEMBER, "I pay the internet", **PAID_BY_ME)
    assert (seen(box, OWNER)["payer"], seen(box, MEMBER)["payer"]) == ("Member", "Member")


def test_a_later_paper_of_the_same_bill_keeps_who_pays_it(fb):  # noqa: F811
    conn = fb[0].conn
    old = internet(conn)
    matters.update_item(conn, old, NOW - 50, payer="member")
    thing = conn.execute("SELECT matter_id FROM item").fetchone()[0]
    store(conn, "r1", "member", "bill.pdf")
    filing_run(conn, "r1")
    new = {"text": "Internet (February)", "date": "2027-02-20", "kind": "due", "repeat": {"kind": "monthly", "day": 20},
           "nudge": True, "matter": f"m{thing}"}  # fmt: skip
    made = int(fcall(fb, "plan", new)["id"][1:])
    assert made != old
    assert payer(conn, made) == "member"
    sent = [json.loads(one[0]) for one in conn.execute("SELECT payload FROM outbound")]
    assert not [one for one in sent if "Internet" in one.get("text", "")]


# ---- what the one before kept to themself --------------------------------------------------------------------------
@pytest.mark.parametrize("private", [True, False])
def test_a_question_about_a_private_receipt_does_not_go_to_who_pays_now(fb, morning, private):  # noqa: F811
    """A filing was not sure of a receipt (#851); its question waits for the bill's next morning line."""
    item, rows, _ = doubted(fb, private=private)
    period = int(rows[0][1:])
    matters.update_item(morning.conn, int(item[1:]), NOW, payer="member")
    on(morning, 18)
    [(chat, text)] = sent(morning.conn)
    assert (chat, QUESTION in text) == (MEMBER, not private)
    assert questions(morning.conn) == [(period, "pending" if private else "asked")]
    matters.update_item(morning.conn, int(item[1:]), NOW, payer=None)
    on(morning, 20)  # it was theirs all the time
    assert (sent(morning.conn)[-1][0], QUESTION in sent(morning.conn)[-1][1]) == (OWNER, private)


def test_nor_is_klepa_given_it_for_their_line(fb, morning):  # noqa: F811
    item, _, _ = doubted(fb, private=True)
    matters.update_item(morning.conn, int(item[1:]), NOW, payer="member")
    morning.nudges.turns = True
    morning.clock.now = NOW + 3 * 86400 + 600
    morning.nudges.queue("2027-01-18")
    nudge = morning.conn.execute("SELECT id FROM bill_nudge").fetchone()[0]
    assert "maybe paid" not in morning.nudges.turn_text(nudge)


@pytest.mark.parametrize("private", [True, False])
def test_nor_does_the_bill_name_the_receipt(fb, private):  # noqa: F811
    from test_memory_tools import call, turn

    item, _, _ = doubted(fb, private=private)
    matters.update_item(fb[0].conn, int(item[1:]), NOW, payer="member")
    turn(fb, MEMBER, "asks", "what is to pay?", 300)
    [shown] = [one for one in call(fb, "matters", {}, run_id="asks")["loose"] if one["id"] == item]
    assert shown["payer"] == "Member"
    assert ("maybe_paid_by" in json.dumps(shown)) is not private


# ---- a private bill ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("who", ["me", "none", "Owner"])
def test_the_answer_about_a_private_bill_is_that_of_none_at_all(box, who):  # noqa: F811
    conn = box[0].conn
    internet(conn, space="personal:owner", matter=False)
    answers = []
    for ident in ("i1", "i999"):
        with pytest.raises(ToolRefused) as refused:
            says(box, MEMBER, "I pay the internet", id=ident, payer=who)
        answers.append(str(refused.value))
    assert answers[0] == answers[1]
    assert (payer(conn), texts(conn, "bill_taken")) == ("owner", [])


def test_nor_does_one_of_the_same_name_tell_of_it(box):  # noqa: F811
    conn = box[0].conn
    internet(conn, space="personal:owner", matter=False)
    bill = {"text": "Internet", "date": "2027-01-20", "kind": "due", "repeat": {"kind": "monthly", "day": 20}}
    made = says(box, MEMBER, "I pay the internet, remind me", **bill, nudge=True, payer="me")
    assert (made["status"], made["id"]) == ("planned", "i2")
    assert "Owner" not in json.dumps(made)
    assert "i1" not in json.dumps(made)
    assert (payer(conn, 1), payer(conn, 2), texts(conn, "bill_taken")) == ("owner", "member", [])


# ---- it is never nobody's ------------------------------------------------------------------------------------------
def test_their_word_taken_back_gives_it_to_whose_it_was(box, told):  # noqa: F811
    conn = box[0].conn
    internet(conn)
    says(box, MEMBER, "I pay it, leave it out of Owner's", **PAID_BY_ME, in_summary=False, summaries_of="Owner")
    assert told() == {"member"}
    answer = says(box, MEMBER, "forget that I pay the internet", id="i1", payer="none")
    assert (payer(conn), conn.execute("SELECT payer FROM item").fetchone()[0]) == ("owner", None)
    assert "Owner" in answer["say"]
    assert told() == {"owner", "member"}  # what the other had said of the owner's summaries went with it
    waits = "SELECT COUNT(*) FROM outbound WHERE idempotency_key LIKE 'bill_taken%' AND state = 'PENDING'"
    assert conn.execute(waits).fetchone()[0] == 0  # "another pays it now" is true no more


@pytest.mark.parametrize("chat", [OWNER, MEMBER])
def test_only_ones_own_word_is_taken_back(box, chat):  # noqa: F811
    conn = box[0].conn
    internet(conn)
    if chat == OWNER:
        says(box, MEMBER, "I pay it", **PAID_BY_ME)
    had = payer(conn)
    with pytest.raises(ToolRefused, match="Nothing was changed"):
        says(box, chat, "nobody pays it", id="i1", payer="none", text="Phone")
    assert (payer(conn), conn.execute("SELECT text FROM item").fetchone()[0]) == (had, "Internet")


def test_a_forgotten_word_asks_about_the_bills_they_took(box):  # noqa: F811
    """What Klepa remembered of it is one thing and the bill another: with the first gone, the second is named."""
    from test_memory_tools import call, turn

    conn = box[0].conn
    internet(conn)
    facts = []
    for chat, who in ((MEMBER, "Member"), (OWNER, "Owner")):
        run = f"told-{who}"
        turn(box, chat, run, "I pay the internet", 300 + next(RUNS))
        known = {"statement": f"{who} pays the internet", "quote": "I pay the internet", "about": "the internet"}
        facts.append(call(box, "remember", known, run)["fact"])
    says(box, MEMBER, "I pay the internet", **PAID_BY_ME)
    for chat, fact, named in ((MEMBER, facts[0], True), (OWNER, facts[1], False)):
        run = f"forgets-{fact}"
        turn(box, chat, run, "forget that I pay the internet", 400 + next(RUNS))
        gone = call(box, "forget", {"item": fact}, run)
        assert gone["status"] == "hidden"
        assert ("i1" in gone.get("say", "")) is named
    assert payer(conn) == "member"  # until they say which they meant


def left(conn, *members):
    whose_summaries.left_behind(conn, members, "owner", NOW)


def test_when_they_leave_the_household_it_is_the_owners_again(box, told):  # noqa: F811
    conn = box[0].conn
    internet(conn)
    says(box, MEMBER, "I pay it, leave it out of Owner's", **PAID_BY_ME, in_summary=False, summaries_of="Owner")
    left(conn, "owner", "member")
    assert payer(conn) == "member"
    left(conn, "owner")
    assert payer(conn) == "owner"
    assert "owner" in told()


@pytest.mark.parametrize("matter", [True, False])
def test_one_that_a_member_planned_and_left_behind(box, matter):  # noqa: F811
    """In a thing of the family's the owner sees it, and has it now. A loose one is that member's own: what the owner
    could not see does not come to them by this."""
    conn = box[0].conn
    internet(conn, source="person", creator="gone", matter=matter)
    left(conn, "owner", "member")
    assert payer(conn) == ("owner" if matter else "gone")


def test_it_falls_back_when_core_starts(make_config):
    """Not at the next morning's line: a summary may come first."""
    from klepa_core import app, db

    cfg = make_config()
    app.init_layout(cfg)
    conn = db.connect(cfg.core_db_path)
    item = internet(conn, matter=False)
    matters.update_item(conn, item, NOW, payer="gone")
    app.init_layout(cfg)
    assert payer(conn) == "owner"
    conn.close()
