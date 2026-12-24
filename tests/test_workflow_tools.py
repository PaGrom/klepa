"""Stage 5: the workflows tool, its approval cards and the run button, as the model and the family use them."""

import json
import re
from collections import namedtuple
from zoneinfo import ZoneInfo

import pytest

from helpers import MEMBER, OWNER, host_peers
from klepa_core.buttons import button_id
from klepa_core.events import EventLog
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.host.messages import OwnMessages
from klepa_core.host.queue import HostQueue
from klepa_core.host.tools import ToolBox, ToolRefused
from klepa_core.knowledge import Knowledge
from klepa_core.workflow_buttons import WorkflowButtons
from klepa_core.workflows import Runner, Workflows
from test_memory_tools import call, turn
from test_tools import KEY, NOW
from test_workflows import add

ZONE = ZoneInfo("Europe/Berlin")


@pytest.fixture
def wf(core_db, tmp_path):
    cfg, conn, journal = core_db
    events = EventLog(conn)
    persons = {member.telegram_id: member.person_id for member in cfg.members}
    names = {member.person_id: member.name for member in cfg.members}
    members = {member.person_id: member for member in cfg.members}
    outbox = Outbox(conn, None, events, bot="family")
    box = ToolBox(conn, KEY, persons, names, outbox, tmp_path, clock=lambda: NOW)
    box.knowledge = Knowledge(conn, events, clock=lambda: NOW)
    box.messages = OwnMessages(conn, journal)
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers())
    flows = Workflows(conn, events, owner="owner", members=names, clock=lambda: NOW)
    runner = Runner(conn, flows, outbox, None, box.knowledge, tmp_path, members, cfg.locale, tz=ZONE,
                    clock=lambda: NOW)  # fmt: skip
    buttons = WorkflowButtons(conn, outbox, flows, runner, cfg.locale, members=members, owner="owner",
                              clock=lambda: NOW)  # fmt: skip
    box.workflows, box.workflow_buttons = flows, buttons
    return box, queue, journal


STEPS = [{"kind": "label", "text": "Bills {date}"}, {"kind": "send", "to": "member"}]


def propose(wf, chat=OWNER, run_id="run-1", text="remember how to do bills: name them and forward", message_id=10,
            **extra):  # fmt: skip
    turn(wf, chat, run_id, text, message_id, forwarded=extra.pop("forwarded", False))
    params = {"action": "propose", "name": "bills", "trigger": "document", "steps": STEPS} | extra
    return call(wf, "workflows", params, run_id=run_id)


def buttons_of(conn, chat):
    """The buttons Core sent alone to a chat, by their text: their row ids."""
    found = {}
    for row in conn.execute("SELECT payload FROM outbound WHERE chat_id = ? ORDER BY id", (chat,)):
        markup = json.loads(row[0]).get("reply_markup") or {}
        for line in markup.get("inline_keyboard", []):
            for button in line:
                assert re.fullmatch(r"klepa:[0-9a-f]{32}", button["callback_data"])  # Klepa's namespace (#274)
                found[button["text"]] = button_id(button["callback_data"])
    return found


def press(wf, data, person):
    box = wf[0]
    row = box.conn.execute("SELECT * FROM button_action WHERE id = ?", (button_id(data),)).fetchone()
    return box.workflow_buttons.pressed(row, person)


Said = namedtuple("Said", "text markup")


def placed(wf, chat, reply_to):
    """OpenClaw sent the model's answer to the message: Core's lines and cards for it go under the message. The last
    one, as sent; None when there is nothing to say."""
    box = wf[0]
    before = box.conn.execute("SELECT COALESCE(MAX(id), 0) FROM outbound").fetchone()[0]
    box.workflow_buttons.say_now(chat, reply_to, 501)
    row = box.conn.execute("SELECT payload FROM outbound WHERE id > ? ORDER BY id DESC", (before,)).fetchone()
    if row is None:
        return None
    payload = json.loads(row[0])
    assert payload["reply_to"] == reply_to
    return Said(payload["text"], payload.get("reply_markup"))


def test_a_proposal_needs_the_persons_own_words(wf):
    with pytest.raises(ToolRefused):
        propose(wf, forwarded=True)
    with pytest.raises(ToolRefused):
        propose(wf, run_id="run-2", text="please do the thing", message_id=11)
    assert propose(wf, run_id="run-3", message_id=12)["status"] == "proposed"


@pytest.mark.parametrize("to", [str(MEMBER), "Member", "member"])
def test_a_step_takes_a_member_by_id_or_by_name(wf, to):
    """#872: the model knows a member by name and by their stand-in, which the plugin makes their Telegram id."""
    steps = [{"kind": "send", "to": to}, {"kind": "remind", "to": to, "before_days": 2}]
    assert propose(wf, steps=steps)["status"] == "proposed"
    [(kept,)] = wf[0].conn.execute("SELECT steps FROM workflow_version").fetchall()
    assert [step["to"] for step in json.loads(kept)] == ["member", "member"]


def test_a_step_for_the_person_themself(wf):
    propose(wf, chat=MEMBER, message_id=20, private=True, steps=[{"kind": "remind", "to": "me", "before_days": 2}])
    [(kept,)] = wf[0].conn.execute("SELECT steps FROM workflow_version").fetchall()
    assert json.loads(kept)[0]["to"] == "member"


@pytest.mark.parametrize("to", ["999999", "Nobody", "both", "", None, 5])
def test_a_step_for_nobody_known_is_refused(wf, to):
    with pytest.raises(ToolRefused, match="member"):
        propose(wf, steps=[{"kind": "send", "to": to}])
    assert wf[0].conn.execute("SELECT COUNT(*) FROM workflow").fetchone()[0] == 0


def test_an_id_steers_no_personal_workflow_at_another(wf):
    with pytest.raises(ToolRefused, match="only its own person"):
        propose(wf, private=True, steps=[{"kind": "send", "to": str(MEMBER)}])


def test_a_shared_proposal_goes_to_the_owner_and_a_personal_one_to_its_person(wf):
    conn = wf[0].conn
    assert propose(wf, chat=MEMBER, message_id=20)["status"] == "proposed"
    assert set(buttons_of(conn, OWNER)) == {"✅ Turn on", "✖️ No"}
    extra = placed(wf, MEMBER, 20)
    assert extra is not None
    assert extra.markup is None  # the asker hears it went to the owner
    turn(wf, MEMBER, "run-5", "remember how to do mine: name them", 21)
    done = call(wf, "workflows", {"action": "propose", "name": "mine", "trigger": "document", "private": True,
                                  "steps": [{"kind": "label", "text": "Mine"}]}, run_id="run-5")  # fmt: skip
    assert done["status"] == "proposed"
    extra = placed(wf, MEMBER, 21)
    assert extra is not None
    assert extra.markup is not None  # the person approves their own, under the answer
    texts = [json.loads(row[0])["text"] for row in conn.execute("SELECT payload FROM outbound WHERE chat_id = ?",
                                                                (OWNER,))]  # fmt: skip
    assert not any("mine" in text for text in texts)


def test_approve_reject_and_rollback_buttons_work_once_and_only_for_the_approver(wf):
    box = wf[0]
    propose(wf, chat=MEMBER, message_id=20)
    on = buttons_of(box.conn, OWNER)["✅ Turn on"]
    assert press(wf, on, "member") is False
    assert press(wf, on, "owner") is True
    assert press(wf, on, "owner") is False
    assert box.workflows.active(1)[0] == 1
    propose(wf, run_id="run-2", message_id=30, steps=[{"kind": "label", "text": "Utility {date}"}])
    second = placed(wf, OWNER, 30)
    assert second is not None
    on2 = next(b["callback_data"] for line in second.markup["inline_keyboard"] for b in line if "Turn on" in b["text"])
    assert press(wf, on2, "owner") is True
    assert box.workflows.active(1)[0] == 2
    turn(wf, OWNER, "run-3", "roll bills back", 31)
    assert call(wf, "workflows", {"action": "rollback", "workflow": 1}, run_id="run-3")["status"] == "asked"
    back = placed(wf, OWNER, 31)
    data = next(b["callback_data"] for line in back.markup["inline_keyboard"] for b in line)
    assert press(wf, data, "member") is False
    assert press(wf, data, "owner") is True
    assert box.workflows.active(1)[0] == 1


def approve(wf, steps=STEPS, name="bills", trigger="document", text=None):
    box = wf[0]
    wid, version = box.workflows.propose("owner", "shared", name, trigger, "a utility bill", steps)
    box.workflows.decide(wid, version, "owner", True)
    return wid


def test_an_offer_joins_the_answer_and_its_press_runs_the_pinned_version(wf):
    box = wf[0]
    wid = approve(wf)
    add(box.conn, "r1")
    turn(wf, OWNER, "run-1", "here is the bill", 40)
    assert call(wf, "workflows", {"action": "offer", "workflow": wid, "record": "r1"})["status"] == "offered"
    with pytest.raises(ToolRefused):  # one offer per record
        call(wf, "workflows", {"action": "offer", "workflow": wid, "record": "r1"})
    extra = placed(wf, OWNER, 40)
    assert "bills" in extra.text
    data = extra.markup["inline_keyboard"][0][0]["callback_data"]
    assert press(wf, data, "member") is False
    assert press(wf, data, "owner") is True
    assert box.conn.execute("SELECT label FROM evidence WHERE id = 'r1'").fetchone()[0].startswith("Bills ")
    assert press(wf, data, "owner") is False


def test_a_press_after_a_newer_version_is_told_and_runs_nothing(wf):
    box = wf[0]
    wid = approve(wf)
    add(box.conn, "r1")
    turn(wf, OWNER, "run-1", "here is the bill", 40)
    call(wf, "workflows", {"action": "offer", "workflow": wid, "record": "r1"})
    extra = placed(wf, OWNER, 40)
    _, v2 = box.workflows.propose("owner", "shared", "bills", "document", None, [{"kind": "label", "text": "New"}])
    box.workflows.decide(wid, v2, "owner", True)
    data = extra.markup["inline_keyboard"][0][0]["callback_data"]
    assert press(wf, data, "owner") is True  # answered: told it changed
    assert box.conn.execute("SELECT label FROM evidence WHERE id = 'r1'").fetchone()[0] is None
    assert box.conn.execute("SELECT COUNT(*) FROM workflow_run").fetchone()[0] == 0


def test_an_offer_with_fill_ins_shows_the_filled_name(wf):
    box = wf[0]
    wid = approve(wf, steps=[{"kind": "label", "text": "Note {child} {date}"}], name="school")
    add(box.conn, "r1")
    turn(wf, OWNER, "run-1", "a note from school", 40)
    with pytest.raises(ToolRefused):
        call(wf, "workflows", {"action": "offer", "workflow": wid, "record": "r1"})
    call(wf, "workflows", {"action": "offer", "workflow": wid, "record": "r1", "fills": {"child": "Kim"}},
         run_id="run-1")  # fmt: skip
    extra = placed(wf, OWNER, 40)
    assert "Note Kim 2027-01-15" in extra.text


def test_a_request_workflow_runs_when_the_persons_message_names_it(wf):
    box = wf[0]
    wid = approve(wf, steps=[{"kind": "pack", "queries": ["passport"]}], name="trip papers", trigger="request")
    add(box.conn, "p1", name="passport.pdf")
    turn(wf, MEMBER, "run-1", "send me the papers please", 50)
    with pytest.raises(ToolRefused):
        call(wf, "workflows", {"action": "run", "workflow": wid})
    turn(wf, MEMBER, "run-2", "send me the trip papers", 51)
    done = call(wf, "workflows", {"action": "run", "workflow": wid}, run_id="run-2")
    assert done["status"] == "done"
    assert box.conn.execute("SELECT COUNT(*) FROM outbound WHERE chat_id = ? AND method = 'sendDocument'",
                            (MEMBER,)).fetchone()[0] == 1  # fmt: skip


def test_list_shows_the_shared_and_the_persons_own(wf):
    approve(wf)
    turn(wf, MEMBER, "run-1", "what procedures do you know?", 60)
    items = call(wf, "workflows", {"action": "list"})["items"]
    assert [(item["name"], item["trigger"], item["active"]) for item in items] == [("bills", "document", 1)]


def test_the_mark_of_an_attachment_lists_its_spaces_document_workflows(wf):
    box = wf[0]
    approve(wf)
    approve(wf, steps=[{"kind": "pack", "queries": ["passport"]}], name="trip papers", trigger="request")
    mark = box.workflows.mark("member")
    assert "workflow 1 «bills»: a utility bill" in mark
    assert "trip papers" not in mark
    from klepa_core.host.served import attachment_text

    assert mark in attachment_text([], [], workflows=mark)


# ---- an offer after a background extraction (Task 4) --------------------------------------------------------------
def extracting(wf, record, run_id):
    from helpers import reader_of
    from test_reader import extraction_run

    box = wf[0]
    box.readers = {reader_of("shared"): "shared"}
    extraction_run(box.conn, record, "shared", run_id=run_id)


def offered(wf, wid, run_id, call_id="c1"):
    from test_tools import signed

    return wf[0].call("offer_workflow", signed("offer_workflow", {"workflow": wid}, run_id, call_id))


def test_an_extraction_may_offer_a_workflow_for_its_own_new_record_once(wf):
    box = wf[0]
    wid = approve(wf)
    for ident in ("r1", "old", "core"):
        add(box.conn, ident)
    box.conn.execute("UPDATE evidence SET received_at = '2027-01-13T08:00:00Z', message_date = NULL WHERE id = 'old'")
    box.conn.execute("UPDATE evidence SET channel = 'core' WHERE id = 'core'")
    extracting(wf, "r1", "ext-1")
    assert offered(wf, wid, "ext-1")["status"] == "offered"
    with pytest.raises(ToolRefused):
        offered(wf, wid, "ext-1", "c2")  # one offer per record
    for ident in ("old", "core"):
        extracting(wf, ident, f"ext-{ident}")
        with pytest.raises(ToolRefused):
            offered(wf, wid, f"ext-{ident}")


def test_the_offer_after_extraction_comes_alone_to_the_sender(wf):
    box = wf[0]
    wid = approve(wf)
    add(box.conn, "r1", sender="member")
    extracting(wf, "r1", "ext-1")
    offered(wf, wid, "ext-1")
    data = buttons_of(box.conn, MEMBER)
    assert list(data) == ["▶️ Do it"]
    row = box.conn.execute("SELECT payload FROM outbound WHERE chat_id = ?", (MEMBER,)).fetchone()
    assert "bills" in json.loads(row[0])["text"]
    assert press(wf, data["▶️ Do it"], "owner") is False
    assert press(wf, data["▶️ Do it"], "member") is True
    assert box.conn.execute("SELECT COUNT(*) FROM workflow_run").fetchone()[0] == 1


def test_an_extractions_text_lists_the_senders_document_workflows(wf):
    from klepa_core.host.queue import extraction_text

    approve(wf)
    listing = wf[0].workflows.listing("member")
    assert "workflow 1 «bills»" in listing
    assert "offer_workflow" in extraction_text("r1", listing)
    assert "offer_workflow" not in extraction_text("r1")


def test_the_offer_shows_what_the_run_applies(wf):
    """The final review's M1: a fill-in the model gives never replaces Core's own date in the shown text."""
    box = wf[0]
    wid = approve(wf, steps=[{"kind": "label", "text": "Note {child} {date}"}], name="school")
    add(box.conn, "r1")
    turn(wf, OWNER, "run-1", "a note from school", 40)
    call(wf, "workflows", {"action": "offer", "workflow": wid, "record": "r1",
                           "fills": {"child": "Kim", "date": "1999-01-01"}})  # fmt: skip
    extra = placed(wf, OWNER, 40)
    assert "Note Kim 2027-01-15" in extra.text
    assert "1999" not in extra.text


def test_a_quick_answer_keeps_the_workflow_button_on_its_message(wf):
    """The final review's I3: answering the question on the same message leaves «Do it» in sight and working."""
    from klepa_core.host.answers import QuickAnswers

    box, queue, _ = wf
    wid = approve(wf)
    add(box.conn, "r1")
    turn(wf, OWNER, "run-1", "here is the bill", 40)
    answers = QuickAnswers(box.conn, box.outbox, queue, clock=lambda: NOW)
    answers.offer(OWNER, 40, ["Yes", "No"])
    call(wf, "workflows", {"action": "offer", "workflow": wid, "record": "r1"})
    answers.attach(OWNER, 40, 99)  # OpenClaw's answer takes the quick answers, Core's card goes under the message
    card = placed(wf, OWNER, 40)
    assert "Do it" in json.dumps(card.markup, ensure_ascii=False)
    answers.withdraw(OWNER)
    spent = [row[0] for row in box.conn.execute("SELECT action FROM button_action WHERE used_at IS NOT NULL")]
    assert spent
    assert all(action.startswith("answer:") for action in spent)  # the card's button works still


def test_a_pressed_card_greys_its_buttons_and_ticks_the_choice(wf):
    """#183: workflow buttons spent by a press stay in sight, greyed, the choice ticked without its own emoji."""
    box = wf[0]
    propose(wf, chat=MEMBER, message_id=20)
    on = buttons_of(box.conn, OWNER)["✅ Turn on"]
    card = box.conn.execute("SELECT outbound_key FROM button_action WHERE id = ?", (on,)).fetchone()[0]
    box.conn.execute("UPDATE outbound SET telegram_message_id = 700 WHERE idempotency_key = ?", (card,))
    assert press(wf, on, "owner") is True
    [edit] = [json.loads(row[0]) for row in box.conn.execute(
        "SELECT payload FROM outbound WHERE method = 'editMessageReplyMarkup'")]  # fmt: skip
    assert edit == {"message_id": 700, "reply_markup": {"inline_keyboard": [
        [{"text": "✓ Turn on", "disabled": {}, "style": "success"}], [{"text": "✖️ No", "disabled": {}}]]}}  # fmt: skip


def test_a_press_that_found_the_workflow_changed_greys_without_a_tick(wf):
    """The review of #183, M1: nothing ran, so nothing is ticked."""
    box = wf[0]
    wid = approve(wf)
    add(box.conn, "r1")
    turn(wf, OWNER, "run-1", "here is the bill", 40)
    call(wf, "workflows", {"action": "offer", "workflow": wid, "record": "r1"})
    extra = placed(wf, OWNER, 40)
    box.conn.execute("UPDATE outbound SET telegram_message_id = 701 WHERE id = (SELECT MAX(id) FROM outbound)")
    _, v2 = box.workflows.propose("owner", "shared", "bills", "document", None, [{"kind": "label", "text": "New"}])
    box.workflows.decide(wid, v2, "owner", True)
    button = extra.markup["inline_keyboard"][0][0]
    assert press(wf, button["callback_data"], "owner") is True
    [edit] = [json.loads(row[0]) for row in box.conn.execute(
        "SELECT payload FROM outbound WHERE method = 'editMessageReplyMarkup'")]  # fmt: skip
    assert edit["reply_markup"] == {"inline_keyboard": [[{"text": button["text"], "disabled": {}}]]}


def test_channel_the_card_goes_as_soon_as_openclaw_sent_the_answer(wf):
    """#541: in channel mode OpenClaw sends the model's answer, which takes no addendum: once it is sent, the asker's
    card goes alone at once, under the person's message, not two minutes later."""
    box = wf[0]
    propose(wf, message_id=10)
    assert buttons_of(box.conn, OWNER) == {}  # it waits for the answer
    box.workflow_buttons.say_now(OWNER, 10, 501)
    assert set(buttons_of(box.conn, OWNER)) == {"✅ Turn on", "✖️ No"}
    payload = json.loads(box.conn.execute("SELECT payload FROM outbound ORDER BY id DESC").fetchone()[0])
    assert payload["reply_to"] == 10
    assert placed(wf, OWNER, 10) is None  # said once
    on = buttons_of(box.conn, OWNER)["✅ Turn on"]
    assert press(wf, on, "owner") is True


def test_channel_a_run_without_an_answer_brings_its_card_soon(wf):
    """#548: the card waited two minutes for an answer that was never to come."""
    box = wf[0]
    propose(wf, message_id=10)
    cards, start = box.workflow_buttons, box.workflow_buttons.clock()
    cards.run_ended(OWNER, 10)
    assert cards.say_unsaid() == 0
    cards.clock = lambda: start + 30
    assert cards.say_unsaid() == 1
    assert set(buttons_of(box.conn, OWNER)) == {"✅ Turn on", "✖️ No"}


def test_channel_another_turns_card_still_waits(wf):
    box = wf[0]
    propose(wf, message_id=10)
    box.workflow_buttons.say_now(OWNER, 11, 501)
    assert buttons_of(box.conn, OWNER) == {}
    assert placed(wf, OWNER, 10) is not None
