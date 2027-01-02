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
    with pytest.raises(ToolRefused, match=f"only {name} can"):
        says(box, chat, f"{name} pays the internet", id="i1", payer=name, text="Internet and phone")
    assert payer(box[0].conn) == had
    assert box[0].conn.execute("SELECT text FROM item").fetchone()[0] == "Internet"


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


def test_who_is_a_member_no_more_pays_nothing(scene):  # noqa: F811
    item = internet(scene.conn, matter=False)
    row(scene, item, "2027-01-15")
    matters.update_item(scene.conn, item, NOW, payer="gone")
    assert scene.nudges.queue(TODAY.isoformat()) == 1
    assert (payer(scene.conn), len(lines(scene, "owner"))) == ("owner", 1)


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
