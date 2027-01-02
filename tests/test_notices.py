"""Bills PR 2a: what a fresh filing did is told once per sender, three minutes after their last one, to the sender and
to the person reminded; a "Not needed" under each added item, the first answer wins; a payment the filing could not
place is asked once (design 2026-12-21-klepa-bills-and-summaries-design.md, R5.5 and R5.6)."""

import json
from datetime import date, time
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from klepa_core import matters, periods
from klepa_core.events import EventLog
from klepa_core.notices import NO_ACTION, PAY_ACTION, WAIT_SECONDS, Notices
from klepa_core.recurrence import Rule
from klepa_core.reminders import Reminders
from test_tools import NOW, store

ZONE = ZoneInfo("Europe/Berlin")  # NOW is 2027-01-15 09:00 there
QUIET = (time(23), time(8))
OWNER, MEMBER = 111111, 222222


@pytest.fixture
def scene(core_db):
    cfg, conn, _ = core_db
    members = {member.person_id: member for member in cfg.members}
    from klepa_core.gatekeeper.outbox import Outbox

    clock = SimpleNamespace(now=NOW)
    events = EventLog(conn)
    outbox = Outbox(conn, None, events, bot="family")
    reminders = Reminders(conn, outbox, cfg.locale, members, ZONE, QUIET, True, events, clock=lambda: clock.now)
    notices = Notices(conn, outbox, cfg.locale, members, reminders, events, clock=lambda: clock.now)
    return SimpleNamespace(conn=conn, notices=notices, locale=cfg.locale, clock=clock, n=0)


def filed(scene, sender, *, private=False, fresh=True, said=None, ended=NOW - 200, state="done"):
    """A record of the sender's and its finished filing."""
    scene.n += 1
    record = f"r{scene.n}"
    store(scene.conn, record, sender, f"{record}.pdf", private=private)
    extraction = scene.conn.execute(
        "INSERT INTO extraction(evidence_id, text_hash, space_id, state, queued_at) VALUES (?, 'h', ?, 'done', ?)",
        (record, f"personal:{sender}" if private else "shared", NOW),
    ).lastrowid
    scene.conn.execute(
        "INSERT INTO filing(extraction_id, evidence_id, fresh, state, queued_at, ended_at, said) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (extraction, record, int(fresh), state, NOW - 300, ended, said),
    )
    return extraction


def bill(scene, text="pay heating", *, space="shared", creator="owner"):
    item = matters.new_item(scene.conn, space_id=space, created_by=creator, text=text, on_date=date(2027, 1, 20),
                            rule=Rule("monthly", day=20), todo=True, kind="due", now=NOW,
                            source="document")  # fmt: skip
    matters.update_item(scene.conn, item, NOW, nudge=1)
    periods.ensure_rows(scene.conn, date(2027, 1, 15), ZONE, NOW)
    row = scene.conn.execute("SELECT id FROM due_period WHERE item_id = ? ORDER BY cycle", (item,)).fetchone()[0]
    return item, row


def effect(scene, filing, kind, item, row=None, line=None):
    scene.conn.execute(
        "INSERT INTO filing_effect(filing_id, kind, item_id, row_id, line, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (filing, kind, item, row, line, NOW - 250),
    )
    if kind == "closed" and row is not None:  # as `done` leaves it
        scene.conn.execute("UPDATE due_period SET state = 'done' WHERE id = ?", (row,))


def question(scene, filing, item, row, person="owner", text="Paid 3 202: is it January?"):
    effect(scene, filing, "asked", item, row, text)
    return scene.conn.execute(
        "INSERT INTO payment_question(filing_id, item_id, row_id, person_id, question, state, created_at) "
        "VALUES (?, ?, ?, ?, ?, 'pending', ?)",
        (filing, item, row, person, text, NOW - 250),
    ).lastrowid


def messages(scene):
    """(chat, text, button labels) of each message sent."""
    out = []
    for row in scene.conn.execute("SELECT chat_id, payload FROM outbound WHERE method = 'sendMessage' ORDER BY id"):
        payload = json.loads(row[1])
        keyboard = (payload.get("reply_markup") or {}).get("inline_keyboard") or []
        out.append((row[0], payload["text"], [button["text"] for line in keyboard for button in line]))
    return out


def button(scene, chat, action):
    return scene.conn.execute(
        "SELECT * FROM button_action WHERE chat_id = ? AND action LIKE ?", (chat, f"{action}%")
    ).fetchone()


def confirm(scene):
    """Telegram took every message: each has its id, as a press needs."""
    scene.conn.execute(
        "UPDATE outbound SET state = 'CONFIRMED', telegram_message_id = id WHERE telegram_message_id IS NULL"
    )


def test_notices_wait_three_minutes_after_the_last_fresh_filing(scene):
    assert WAIT_SECONDS == 180  # a live test sets less
    item, row = bill(scene)
    effect(scene, filed(scene, "owner", ended=NOW - 100), "added", item, row)
    assert scene.notices.send_due() == 0
    scene.clock.now = NOW + 81
    assert scene.notices.send_due() == 1
    assert scene.notices.send_due() == 0  # told once


def test_a_queued_filing_of_the_sender_holds_the_notice(scene):
    item, row = bill(scene)
    effect(scene, filed(scene, "owner"), "added", item, row)
    filed(scene, "owner", state="queued", ended=None)
    assert scene.notices.send_due() == 0


def second_record(scene, sender="owner", received=NOW - 60):
    """Another document of the sender's that is still being read."""
    from datetime import UTC, datetime

    store(scene.conn, "r-more", sender, "more.pdf", private=False)
    scene.conn.execute(
        "UPDATE evidence SET channel = 'telegram', received_at = ? WHERE id = 'r-more'",
        (datetime.fromtimestamp(received, UTC).isoformat(),),
    )
    return "r-more"


@pytest.mark.parametrize("work", ["job", "reading", "extraction"])
def test_a_notice_waits_for_the_senders_document_still_being_read(scene, work):
    """#602 M6: a second document sent at once got a notice of its own."""
    item, row = bill(scene)
    effect(scene, filed(scene, "owner"), "added", item, row)
    record = second_record(scene)
    if work == "job":
        scene.conn.execute(
            "INSERT INTO job(evidence_id, kind, state, created_at) VALUES (?, 'pdf', 'running', 1)", (record,)
        )
    elif work == "reading":
        scene.conn.execute(
            "INSERT INTO reading(evidence_id, page, space_id, state, queued_at) VALUES (?, 1, 'shared', 'queued', 1)",
            (record,),
        )
    else:
        scene.conn.execute(
            "INSERT INTO extraction(evidence_id, text_hash, space_id, state, queued_at) "
            "VALUES (?, 'h', 'shared', 'queued', 1)",
            (record,),
        )
    assert scene.notices.send_due() == 0
    scene.conn.execute(f"UPDATE {work} SET state = 'done' WHERE evidence_id = ?", (record,))
    assert scene.notices.send_due() == 1


def test_a_notice_waits_for_a_long_reading_half_an_hour_at_most(scene):
    item, row = bill(scene)
    effect(scene, filed(scene, "owner"), "added", item, row)
    record = second_record(scene)
    scene.conn.execute(
        "INSERT INTO reading(evidence_id, page, space_id, state, queued_at) VALUES (?, 1, 'shared', 'queued', 1)",
        (record,),
    )
    scene.clock.now = NOW - 200 + 1801
    assert scene.notices.send_due() == 1


def test_another_persons_document_holds_no_notice(scene):
    item, row = bill(scene)
    effect(scene, filed(scene, "owner"), "added", item, row)
    record = second_record(scene, "member")
    scene.conn.execute(
        "INSERT INTO job(evidence_id, kind, state, created_at) VALUES (?, 'pdf', 'running', 1)", (record,)
    )
    assert scene.notices.send_due() == 1


def test_two_records_in_a_row_make_one_notice(scene):
    gas, gas_row = bill(scene, "pay gas")
    water, water_row = bill(scene, "pay water")
    effect(scene, filed(scene, "owner"), "added", gas, gas_row)
    effect(scene, filed(scene, "owner"), "added", water, water_row)
    assert scene.notices.send_due() == 1
    [(chat, text, buttons)] = messages(scene)
    assert chat == OWNER
    assert "pay gas" in text
    assert "pay water" in text
    no = scene.locale.text("filed_no_button")
    assert buttons == [no.format(text="pay gas"), no.format(text="pay water")]


def test_a_name_too_long_for_its_button_is_not_cut(scene):
    """The owner, 2026-12-22: "Not needed — Pay the bill of ... for home inte…" was cut mid-word. One thing needs no
    name on its button: the message says it."""
    item, row = bill(scene, "pay the bill of the Danube company for home internet")
    effect(scene, filed(scene, "owner"), "added", item, row)
    scene.notices.send_due()
    [(_, text, buttons)] = messages(scene)
    assert buttons == [scene.locale.text("filed_no_alone")]
    assert "pay the bill of the Danube company for home internet" in text


def test_several_names_too_long_are_numbered_in_the_text(scene):
    long, water = "pay the bill of the Danube company for home internet", "pay water"
    for name in (long, water):
        item, row = bill(scene, name)
        effect(scene, filed(scene, "owner", said=f"Added: {name}."), "added", item, row)
    scene.notices.send_due()
    [(_, text, buttons)] = messages(scene)
    no = scene.locale.text("filed_no_button")
    assert buttons == [no.format(text=1), no.format(text=2)]
    assert text.splitlines()[-2:] == [f"1. {long}", f"2. {water}"]


def test_cores_own_lines_take_the_numbers(scene):
    long, water = "pay the bill of the Danube company for home internet", "pay water"
    for name in (long, water):
        item, row = bill(scene, name)
        effect(scene, filed(scene, "owner"), "added", item, row)
    scene.notices.send_due()
    [(_, text, _)] = messages(scene)
    added = scene.locale.text("filed_added")
    assert text.splitlines() == [f"1. {added.format(text=long)}", f"2. {added.format(text=water)}"]


def test_a_notice_of_several_things_says_which_one_its_button_removes(scene):
    """One thing added, another marked paid: a lone "Not needed" would not say of which."""
    long = "pay the bill of the Danube company for home internet"
    paid, paid_row = bill(scene, "pay water")
    item, row = bill(scene, long)
    record = filed(scene, "owner", said="Marked water paid and added the internet.")
    effect(scene, record, "closed", paid, paid_row)
    effect(scene, record, "added", item, row)
    scene.notices.send_due()
    [(_, text, buttons)] = messages(scene)
    assert buttons == [scene.locale.text("filed_no_button").format(text=1)]
    assert text.splitlines()[-1] == f"1. {long}"


def test_the_owner_sends_a_shared_bill_only_the_owner_hears(scene):
    item, row = bill(scene)
    effect(scene, filed(scene, "owner"), "added", item, row)
    scene.notices.send_due()
    assert [chat for chat, _, _ in messages(scene)] == [OWNER]


def test_a_member_sends_a_shared_bill_both_hear(scene):
    item, row = bill(scene)
    effect(scene, filed(scene, "member", said="Added the heating bill."), "added", item, row)
    assert scene.notices.send_due() == 2
    sent = {chat: (text, buttons) for chat, text, buttons in messages(scene)}
    assert set(sent) == {MEMBER, OWNER}
    assert sent[MEMBER][0] == "Added the heating bill."
    assert sent[OWNER][0] == "Added the heating bill."  # all the filing did is the owner's too
    assert sent[OWNER][1] == sent[MEMBER][1]


def test_another_persons_copy_leaves_out_the_senders_own_lines(scene):
    """A personal receipt that also closed a household bill: the owner hears of the bill only, in plain lines."""
    shared, shared_row = bill(scene)
    own, own_row = bill(scene, "pay my phone", space="personal:member", creator="member")
    filing = filed(scene, "member", private=True, said="Closed the heating bill and added my phone.")
    effect(scene, filing, "closed", shared, shared_row)
    effect(scene, filing, "added", own, own_row)
    scene.notices.send_due()
    sent = {chat: text for chat, text, _ in messages(scene)}
    assert sent[MEMBER] == "Closed the heating bill and added my phone."
    assert sent[OWNER] == scene.locale.text("filed_closed").format(text="pay heating")


def test_a_personal_bill_only_its_member_hears(scene):
    item, row = bill(scene, "pay my phone", space="personal:member", creator="member")
    effect(scene, filed(scene, "member", private=True), "added", item, row)
    scene.notices.send_due()
    assert [chat for chat, _, _ in messages(scene)] == [MEMBER]


def test_first_no_wins_and_marks_the_other_copy(scene):
    item, row = bill(scene)
    effect(scene, filed(scene, "member"), "added", item, row)
    scene.notices.send_due()
    confirm(scene)
    first, second = button(scene, MEMBER, NO_ACTION), button(scene, OWNER, NO_ACTION)
    assert scene.notices.no_pressed(first, "member")
    assert scene.conn.execute("SELECT state FROM item WHERE id = ?", (item,)).fetchone()[0] == "cancelled"
    edits = [json.loads(row[0]) for row in scene.conn.execute(
        "SELECT payload FROM outbound WHERE method = 'editMessageReplyMarkup' AND chat_id = ?", (OWNER,))]  # fmt: skip
    mark = scene.locale.text("filed_dropped_by").format(name="Member")
    assert any(mark in json.dumps(edit, ensure_ascii=False) for edit in edits)
    late = scene.conn.execute("SELECT * FROM button_action WHERE id = ?", (second["id"],)).fetchone()
    assert late["used_at"] is not None  # spent: the press that comes after answers it is already gone
    assert not scene.notices.no_pressed(late, "owner")


def test_no_on_an_item_dropped_by_words_says_already_gone(scene):
    item, row = bill(scene)
    effect(scene, filed(scene, "owner"), "added", item, row)
    scene.notices.send_due()
    confirm(scene)
    matters.set_state(scene.conn, item, "cancelled", NOW)
    assert scene.notices.no_pressed(button(scene, OWNER, NO_ACTION), "owner")
    assert messages(scene)[-1][1] == scene.locale.text("filed_already")


def test_more_than_eight_items_say_and_n_more(scene):
    filing = filed(scene, "owner")
    for n in range(10):
        item, row = bill(scene, f"pay bill {n}")
        effect(scene, filing, "added", item, row)
    scene.notices.send_due()
    [(_, text, buttons)] = messages(scene)
    assert len(buttons) == 8
    assert text.endswith(scene.locale.text("filed_more").format(n=2))


def test_a_turn_without_words_gets_the_plain_lines(scene):
    gas, gas_row = bill(scene, "pay gas")
    water, water_row = bill(scene, "pay water")
    filing = filed(scene, "owner")
    effect(scene, filing, "added", gas, gas_row)
    effect(scene, filing, "closed", water, water_row)
    scene.notices.send_due()
    [(_, text, _)] = messages(scene)
    assert text == "\n".join((scene.locale.text("filed_added").format(text="pay gas"),
                              scene.locale.text("filed_closed").format(text="pay water")))  # fmt: skip


def pay(scene, item, row, by="owner"):
    """The person says in the chat that it is paid, before the notice goes (#784)."""
    cycle = scene.conn.execute("SELECT cycle FROM due_period WHERE id = ?", (row,)).fetchone()[0]
    matters.close(scene.conn, item, cycle, by, NOW - 10)
    assert scene.conn.execute("SELECT state FROM due_period WHERE id = ?", (row,)).fetchone()[0] == "done"


@pytest.mark.parametrize("accepted", [None, 1.0])
def test_what_a_paper_of_a_mail_made_is_marked_as_the_letters(scene, accepted):
    """#986: Klepa's own line of it too, until its person said yes."""
    filing = filed(scene, "owner")
    scene.conn.execute(
        "INSERT INTO mail_paper(evidence_id, person_id, sender, shown, subject, kind, created_at, accepted_at) "
        "SELECT evidence_id, 'owner', 'bills@energy.example', 'Energy', 'Papers', 'contract', 1, ? FROM filing",
        (accepted,),
    )
    item = matters.new_item(scene.conn, space_id="shared", created_by="owner", text="visit the notary",
                            on_date=date(2027, 1, 20), rule=None, todo=False, kind="event", now=NOW,
                            source="document")  # fmt: skip
    effect(scene, filing, "added", item)
    scene.notices.send_due()
    said = [text.splitlines()[0] for _, text, _ in messages(scene)]
    added = scene.locale.text("filed_added").format(text="visit the notary")
    assert set(said) == {f"From the mail, bills@energy.example: {added}" if accepted is None else added}


@pytest.mark.parametrize("named", [True, False])
def test_a_new_bill_paid_meanwhile_is_not_asked_for(scene, named):
    """#784: the filing's own words ask for the money. The bill repeats, so it is told of, with its button."""
    item, row = bill(scene, "pay water")
    effect(
        scene, filed(scene, "member", said="Water is to be paid by the 25th."), "added", item, row if named else None
    )
    pay(scene, item, row)
    assert scene.notices.send_due() == 1
    no = scene.locale.text("filed_no_button").format(text="pay water")
    assert messages(scene) == [(MEMBER, "Added, already paid: pay water", [no])]


def test_nobody_else_hears_of_a_bill_its_own_paper_says_is_paid(scene):
    """#1047: a receipt. The bill repeats, or it was for once and is over; the sender's copy is as before."""
    for name in ("pay water", "pay gas"):
        item, row = bill(scene, name)
        record = filed(scene, "member", said=f"{name}: paid on the 5th.")
        effect(scene, record, "added", item, row if name == "pay gas" else None)
        matters.close(scene.conn, item, "2027-01-20", "klepa:member", NOW - 240)
        effect(scene, record, "closed", item, row)
    scene.conn.execute("UPDATE item SET state = 'done' WHERE id = ?", (item,))
    scene.notices.send_due()
    assert {chat for chat, _, _ in messages(scene)} == {MEMBER}
    scene.notices.send_due()
    assert len(messages(scene)) == 1  # told once, and never told to the others after


def test_nobody_else_hears_of_a_new_period_that_is_paid(scene):
    """By the sender, and by a second paper of theirs."""
    for by in ("member", "klepa:member"):
        item, row = bill(scene, f"pay by {by[:5]}")
        effect(scene, filed(scene, "member", said="January: by the 20th."), "period", item, row)
        matters.close(scene.conn, item, "2027-01-20", by, NOW - 10)
        if by != "member":
            effect(scene, filed(scene, "member", said="January is paid."), "closed", item, row)
    scene.notices.send_due()
    assert OWNER not in {chat for chat, _, _ in messages(scene)}


def test_the_others_hear_of_a_paid_bill_beside_one_still_open(scene):
    water, water_row = bill(scene, "pay water")
    gas, gas_row = bill(scene, "pay gas")
    effect(scene, filed(scene, "member"), "added", water, water_row)
    effect(scene, filed(scene, "member"), "added", gas, gas_row)
    pay(scene, water, water_row)
    scene.notices.send_due()
    [text] = [text for chat, text, _ in messages(scene) if chat == OWNER]
    assert text.splitlines() == ["Added, already paid: pay water", "Added: pay gas"]


def test_the_others_hear_that_a_bill_they_knew_of_is_paid(scene):
    """Else the person it reminds may pay it once more."""
    item, row = bill(scene, "pay water")
    effect(scene, filed(scene, "member"), "closed", item, row)
    scene.notices.send_due()
    assert OWNER in {chat for chat, _, _ in messages(scene)}


@pytest.mark.parametrize("by", ["member", "klepa:member"])
def test_who_was_reminded_of_a_period_hears_that_it_is_paid(scene, by):
    """The bill was there before and a morning named this month's; its paper came after, and it was paid at once."""
    item, row = bill(scene, "pay water")
    nudge = scene.conn.execute(
        "INSERT INTO bill_nudge(person_id, day, template, state, queued_at) "
        "VALUES ('owner', '2027-01-15', '', 'sent', 0)"
    ).lastrowid
    scene.conn.execute(
        "INSERT INTO bill_nudge_line(nudge_id, item_id, row_ids, text) VALUES (?, ?, ?, '')",
        (nudge, item, json.dumps([row])),
    )
    effect(scene, filed(scene, "member", said="January: by the 20th."), "period", item, row)
    matters.close(scene.conn, item, "2027-01-20", by, NOW - 10)
    if by != "member":
        effect(scene, filed(scene, "member", said="January is paid."), "closed", item, row)
    scene.notices.send_due()
    [text] = [text for chat, text, _ in messages(scene) if chat == OWNER]
    assert text.startswith("Added, already paid: pay water")


def test_an_older_paid_period_that_came_later_hides_no_open_bill(scene):
    """January's bill filed with no period named, then December's receipt."""
    item, _ = bill(scene, "pay water")
    effect(scene, filed(scene, "member", said="By the 20th."), "added", item, None)
    older = periods.add_row(scene.conn, item, date(2026, 12, 20), date(2026, 12, 20), None, "filing", NOW)
    matters.close(scene.conn, item, "2026-12-20", "klepa:member", NOW - 240)
    effect(scene, filed(scene, "member", said="December is paid."), "closed", item, older)
    scene.notices.send_due()
    assert [text for chat, text, _ in messages(scene) if chat == OWNER] == ["By the 20th.\nDecember is paid."]


def test_a_paid_bill_whose_next_period_is_open_is_told_to_the_others(scene):
    """One paper: January is paid, February is not."""
    item, row = bill(scene, "pay water")
    later = periods.add_row(scene.conn, item, date(2027, 2, 20), date(2027, 2, 20), None, "filing", NOW)
    record = filed(scene, "member", said="January is paid, February by the 20th.")
    effect(scene, record, "added", item, row)
    matters.close(scene.conn, item, "2027-01-20", "klepa:member", NOW - 240)
    effect(scene, record, "closed", item, row)
    effect(scene, record, "period", item, later)
    scene.notices.send_due()
    assert OWNER in {chat for chat, _, _ in messages(scene)}


def test_a_question_about_another_bill_still_goes_beside_a_paid_one(scene):
    water, water_row = bill(scene, "pay water")
    gas, gas_row = bill(scene, "pay gas")
    effect(scene, filed(scene, "member"), "added", water, water_row)
    pay(scene, water, water_row)
    question(scene, filed(scene, "member"), gas, gas_row)
    scene.notices.send_due()
    assert [text for chat, text, _ in messages(scene) if chat == OWNER] == ["Paid 3 202: is it January?"]


def test_the_paid_ones_line_takes_the_number(scene):
    long, gas = "pay the bill of the Danube company for home internet", "pay gas"
    for name in (long, gas):
        item, row = bill(scene, name)
        effect(scene, filed(scene, "owner"), "added", item, row)
        if name == long:
            pay(scene, item, row)
    scene.notices.send_due()
    [(_, text, _)] = messages(scene)
    assert text.splitlines() == [f"1. Added, already paid: {long}", f"2. Added: {gas}"]


def test_a_period_paid_meanwhile_is_left_out(scene):
    water, water_row = bill(scene, "pay water")
    gas, gas_row = bill(scene, "pay gas")
    effect(scene, filed(scene, "owner", said="Water, January: by the 20th."), "period", water, water_row)
    effect(scene, filed(scene, "owner", said="Gas, January: by the 20th."), "period", gas, gas_row)
    pay(scene, water, water_row)
    scene.notices.send_due()
    assert messages(scene) == [(OWNER, "Gas, January: by the 20th.", [])]


def test_who_did_not_pay_hears_that_their_paper_was_filed(scene):
    """The member sent January's bill, the owner paid it: silence would say that it was lost."""
    item, row = bill(scene, "pay water")
    scene.conn.execute("UPDATE due_period SET label = 'January' WHERE id = ?", (row,))
    effect(scene, filed(scene, "member", said="January: by the 20th."), "period", item, row)
    pay(scene, item, row)
    assert scene.notices.send_due() == 1
    assert messages(scene) == [(MEMBER, "Added, already paid: pay water, January", [])]


def test_the_owner_hears_that_a_bill_the_member_paid_was_filed(scene):
    item, row = bill(scene, "pay water")
    scene.conn.execute("UPDATE due_period SET label = 'January' WHERE id = ?", (row,))
    effect(scene, filed(scene, "owner", said="January: by the 20th."), "period", item, row)
    pay(scene, item, row, by="member")
    assert scene.notices.send_due() == 1
    assert messages(scene) == [(OWNER, "Added, already paid: pay water, January", [])]


def test_a_bill_its_sender_may_no_longer_see_is_not_told_as_paid(scene):
    """The member sent the paper, then the bill became the owner's own."""
    item, row = bill(scene, "pay water")
    effect(scene, filed(scene, "member", said="January: by the 20th."), "period", item, row)
    scene.conn.execute("UPDATE item SET space_id = 'personal:owner', created_by = 'owner' WHERE id = ?", (item,))
    pay(scene, item, row)
    scene.notices.send_due()
    assert [text for chat, text, _ in messages(scene) if chat == MEMBER] == []


def test_only_a_period_paid_meanwhile_sends_nothing(scene):
    item, row = bill(scene)
    effect(scene, filed(scene, "owner", said="January: by the 20th."), "period", item, row)
    pay(scene, item, row)
    assert scene.notices.send_due() == 0
    assert messages(scene) == []


@pytest.mark.parametrize(("kind", "named"), [("added", True), ("added", False), ("period", True)])
def test_a_bill_its_own_filing_marked_paid_keeps_the_filings_words(scene, kind, named):
    """A receipt: nothing in them asks for money. The model may add the bill first, with no period."""
    item, row = bill(scene)
    record = filed(scene, "owner", said="Heating for January, paid on the 5th.")
    effect(scene, record, kind, item, row if named else None)
    matters.close(scene.conn, item, "2027-01-20", "klepa:owner", NOW - 240)
    effect(scene, record, "closed", item, row)
    scene.notices.send_due()
    [(_, text, _)] = messages(scene)
    assert text.splitlines()[0] == "Heating for January, paid on the 5th."


def test_a_later_day_paid_makes_a_new_bill_not_paid(scene):
    """Its first period is still open: "already paid" would be untrue."""
    item, _ = bill(scene)
    later = periods.add_row(scene.conn, item, date(2027, 2, 20), date(2027, 2, 20), None, "rule", NOW)
    effect(scene, filed(scene, "owner", said="By the 20th."), "added", item, None)
    pay(scene, item, later)
    scene.notices.send_due()
    assert messages(scene)[0][1] == "By the 20th."


def test_a_new_thing_done_meanwhile_is_not_called_paid(scene):
    """No payment: a filter to change."""
    item, row = bill(scene, "change the water filter")
    matters.update_item(scene.conn, item, NOW, nudge=0)
    effect(scene, filed(scene, "owner", said="The filter, by the 20th."), "added", item, None)
    pay(scene, item, row)
    scene.notices.send_due()
    assert messages(scene)[0][1] == "Added: change the water filter"


def test_an_earlier_payment_of_the_bill_marks_nothing(scene):
    item, _ = bill(scene)
    scene.conn.execute("INSERT INTO item_done VALUES (?, '2026-12-20', 'owner', ?, NULL)", (item, NOW - 5000))
    effect(scene, filed(scene, "owner", said="By the 20th."), "added", item, None)
    scene.notices.send_due()
    assert messages(scene)[0][1] == "By the 20th."


def test_a_payment_from_before_the_filing_marks_a_bill_with_no_periods_nothing(scene):
    item, row = bill(scene)
    scene.conn.execute("DELETE FROM due_period WHERE id = ?", (row,))
    scene.conn.execute("INSERT INTO item_done VALUES (?, '2026-12-20', 'owner', ?, NULL)", (item, NOW - 5000))
    effect(scene, filed(scene, "owner", said="By the 20th."), "added", item, None)
    scene.notices.send_due()
    assert messages(scene)[0][1] == "By the 20th."


def test_a_dropped_first_period_is_not_the_one_paid(scene):
    item, row = bill(scene)
    later = periods.add_row(scene.conn, item, date(2027, 2, 20), date(2027, 2, 20), None, "rule", NOW)
    scene.conn.execute("UPDATE due_period SET state = 'dropped' WHERE id = ?", (row,))
    effect(scene, filed(scene, "owner", said="By the 20th."), "added", item, None)
    pay(scene, item, later)
    scene.notices.send_due()
    assert messages(scene)[0][1] == "Added, already paid: pay heating"


def test_a_period_ones_other_paper_paid_is_left_out_for_them(scene):
    """The bill, then its receipt from the same person: Klepa closed it in their name."""
    item, row = bill(scene, "pay water")
    effect(scene, filed(scene, "owner", said="January: by the 20th."), "period", item, row)
    matters.close(scene.conn, item, "2027-01-20", "klepa:owner", NOW - 10)
    assert scene.notices.send_due() == 0


def test_who_wrote_a_private_letter_is_told_to_nobody_else(scene):
    """The line is still marked as a letter's, for its words are a stranger's."""
    filing = filed(scene, "member", private=True)
    scene.conn.execute(
        "INSERT INTO mail_paper(evidence_id, person_id, sender, shown, subject, kind, created_at) "
        "SELECT evidence_id, 'member', 'office@clinic.example', 'Clinic', 'Papers', 'receipt', 1 FROM filing"
    )
    item, row = bill(scene, "pay the insurance")
    effect(scene, filing, "period", item, row)
    scene.notices.send_due()
    told = {chat: text for chat, text, _ in messages(scene)}
    assert told.keys() == {OWNER, MEMBER}
    assert "clinic" not in told[OWNER].casefold()
    assert told[OWNER].startswith("From the mail, ")
    assert "pay the insurance" in told[OWNER]
    assert told[MEMBER].startswith("From the mail, office@clinic.example: ")


def test_a_bill_nobody_is_reminded_to_pay_is_told_as_paid(scene):
    item, row = bill(scene, "pay water")
    matters.update_item(scene.conn, item, NOW, nudge=0)
    effect(scene, filed(scene, "owner", said="By the 20th."), "added", item, row)
    pay(scene, item, row)
    scene.notices.send_due()
    assert messages(scene)[0][1] == "Added, already paid: pay water"


def test_no_question_about_a_period_paid_meanwhile(scene):
    item, row = bill(scene)
    question(scene, filed(scene, "owner"), item, row)
    pay(scene, item, row)
    assert scene.notices.send_due() == 0
    assert messages(scene) == []


def test_one_question_per_notice_to_the_reminded_person(scene):
    gas, gas_row = bill(scene, "pay gas")
    water, water_row = bill(scene, "pay water")
    first = question(scene, filed(scene, "member"), gas, gas_row, text="Gas, January?")
    second = question(scene, filed(scene, "member"), water, water_row, text="Water, January?")
    scene.notices.send_due()
    [(chat, text, buttons)] = messages(scene)
    assert (chat, text) == (OWNER, "Gas, January?")
    assert buttons == [scene.locale.text("pay_yes_button"), scene.locale.text("pay_no_button")]
    states = dict(scene.conn.execute("SELECT id, state FROM payment_question").fetchall())
    assert states == {first: "asked", second: "pending"}
    scene.clock.now = NOW + 3600
    scene.notices.send_due()
    assert len(messages(scene)) == 1  # the others stay open, never asked


@pytest.mark.parametrize("asked", ["owner", "member"])
def test_nobody_is_asked_about_anothers_private_receipt(scene, asked):
    """One kept for the owner before the rule, too."""
    item, row = bill(scene)
    question(scene, filed(scene, "member", private=True), item, row, person=asked, text="The clinic's 3 202: January?")
    scene.notices.send_due()
    assert [chat for chat, _, _ in messages(scene)] == ([MEMBER] if asked == "member" else [])
    if asked == "member":  # whose receipt it is answers, and the family's bill is paid
        confirm(scene)
        assert scene.notices.pay_pressed(button(scene, MEMBER, f"{PAY_ACTION}yes:"), "member")
        assert scene.conn.execute("SELECT state FROM due_period WHERE id = ?", (row,)).fetchone()[0] == "done"


def test_yes_closes_the_row_with_the_record_as_evidence(scene):
    item, row = bill(scene)
    filing = filed(scene, "owner")
    question(scene, filing, item, row)
    scene.notices.send_due()
    confirm(scene)
    assert scene.notices.pay_pressed(button(scene, OWNER, f"{PAY_ACTION}yes:"), "owner")
    assert scene.conn.execute("SELECT state FROM due_period WHERE id = ?", (row,)).fetchone()[0] == "done"
    done = scene.conn.execute("SELECT done_by, evidence FROM item_done WHERE item_id = ?", (item,)).fetchone()
    assert tuple(done) == ("owner", "r1")
    assert scene.conn.execute("SELECT state FROM payment_question").fetchone()[0] == "yes"


def test_no_leaves_it_open(scene):
    item, row = bill(scene)
    question(scene, filed(scene, "owner"), item, row)
    scene.notices.send_due()
    confirm(scene)
    assert scene.notices.pay_pressed(button(scene, OWNER, f"{PAY_ACTION}no:"), "owner")
    assert scene.conn.execute("SELECT state FROM due_period WHERE id = ?", (row,)).fetchone()[0] == "open"
    assert scene.conn.execute("SELECT state FROM payment_question").fetchone()[0] == "no"
    assert not scene.notices.pay_pressed(button(scene, OWNER, f"{PAY_ACTION}yes:"), "owner")  # answered once


def test_only_the_asked_person_answers(scene):
    item, row = bill(scene)
    question(scene, filed(scene, "owner"), item, row)
    scene.notices.send_due()
    confirm(scene)
    assert not scene.notices.pay_pressed(button(scene, OWNER, f"{PAY_ACTION}yes:"), "member")


def test_a_question_lapses_after_seven_days(scene):
    item, row = bill(scene)
    question(scene, filed(scene, "owner"), item, row)
    scene.notices.send_due()
    confirm(scene)
    scene.clock.now = NOW + 7 * 86400
    assert scene.notices.lapse() == 1
    assert scene.conn.execute("SELECT state FROM payment_question").fetchone()[0] == "lapsed"
    assert scene.conn.execute("SELECT state FROM due_period WHERE id = ?", (row,)).fetchone()[0] == "open"


def test_a_silent_filing_makes_no_notice(scene):
    item, row = bill(scene)
    effect(scene, filed(scene, "member", fresh=False), "added", item, row)
    assert scene.notices.send_due() == 0
    assert messages(scene) == []


def test_the_other_persons_copy_waits_out_their_quiet_hours(scene):
    item, row = bill(scene)
    scene.clock.now = NOW + 14 * 3600 + 200  # 23:03 in Berlin
    effect(scene, filed(scene, "member", ended=scene.clock.now - 200), "added", item, row)
    scene.notices.send_due()
    assert [chat for chat, _, _ in messages(scene)] == [MEMBER]  # the sender's own goes at once
    scene.clock.now = NOW + 23 * 3600  # 08:00 the next day
    scene.notices.send_due()
    assert [chat for chat, _, _ in messages(scene)] == [MEMBER, OWNER]


# ---- the catch-up's one message (R2.0.4; short since #680) ----
def dated(scene, text, *, day=date(2027, 3, 1), rule=None, kind="event", todo=False, space="shared"):
    """An item with a day that is no bill."""
    return matters.new_item(scene.conn, space_id=space, created_by="owner", text=text, on_date=day,
                            rule=rule or Rule("once"), todo=todo, kind=kind, now=NOW, source="document")  # fmt: skip


def birthday(scene, text):
    return dated(scene, text, day=date(2020, 5, 2), rule=Rule("yearly", day=2, month=5))


def silent(scene, kind, item, row=None, **given):
    effect(scene, filed(scene, "owner", fresh=False, **given), kind, item, row)


def label(scene, row, text, *, due="2027-01-10", state="open"):
    scene.conn.execute("UPDATE due_period SET label = ?, due_on = ?, state = ? WHERE id = ?", (text, due, state, row))


def told(scene):
    """The one message of the catch-up, by lines; none sent is an empty list."""
    sent = scene.notices.catchup_done()
    found = messages(scene)
    assert sent == bool(found)
    assert len(found) <= 1
    assert all(chat == OWNER and buttons == [] for chat, _, buttons in found)
    return found[0][1].splitlines() if found else []


def test_the_catchup_tells_the_owner_once_in_counts(scene):
    """#680, the owner's own shape: what it reminds of, what is paid, what waits, what else it added."""
    bills = (("gas", "December", "done"), ("water", "december 2026", "done"),
             ("internet", "January", "open"), ("heating", None, "open"))  # fmt: skip
    for n, (name, period, state) in enumerate(bills):
        item, row = bill(scene, name)
        label(scene, row, period, due=f"2027-01-1{n}", state=state)
        silent(scene, "added", item, row, said="A line of its own.")
        if state == "done":
            silent(scene, "closed", item, row)
    for name in ("passport", "visa"):
        silent(scene, "added", dated(scene, name))
    silent(scene, "added", birthday(scene, "Ann's birthday"))
    filed(scene, "owner", fresh=False)  # a document with nothing to file counts too
    filed(scene, "owner", fresh=False, state="failed")  # one it could not file does not
    filed(scene, "member", fresh=False, private=True)  # nor a member's own
    waiting = filed(scene, "owner", fresh=False, state="queued", ended=None)
    assert told(scene) == []  # one still waits
    scene.conn.execute("UPDATE filing SET state = 'cancelled' WHERE extraction_id = ?", (waiting,))
    assert told(scene) == [
        "I went through the old documents: 10. I will remind of 4 bills, 2 of them are paid for December already.",
        "Waiting to be paid: internet, January; heating, 13.01.",
        'I also added 2 dates and 1 birthday. Say "show what you added" if you want to check.',
    ]
    assert not scene.notices.catchup_done()  # told once
    assert scene.notices.send_due() == 0  # a silent filing is never a fresh notice


def test_the_catchup_counts_the_documents_since_its_last_message(scene):
    silent(scene, "added", dated(scene, "passport"))
    assert told(scene) == ["Added: passport"]
    scene.clock.now = NOW + 3600
    own, own_row = bill(scene, "the member's phone", space="personal:member", creator="member")
    effect(scene, filed(scene, "member", private=True, fresh=False, ended=NOW + 1000), "added", own, own_row)
    filed(scene, "owner", fresh=False, ended=NOW + 1000)
    assert not scene.notices.catchup_done()  # nothing of the owner's: no message, so the count goes on
    scene.clock.now = NOW + 7200
    for name in ("visa", "licence", "policy"):
        silent(scene, "added", dated(scene, name), ended=NOW + 5000)
    assert scene.notices.catchup_done()
    assert messages(scene)[1][1].splitlines() == [
        "I went through the old documents: 4.",
        'I added 3 dates. Say "show what you added" if you want to check.',
    ]


def test_a_small_catchup_keeps_the_filings_own_lines(scene):
    gas, gas_row = bill(scene, "pay gas")
    silent(scene, "added", gas, gas_row, said="Added the gas bill.")
    water, water_row = bill(scene, "pay water")
    effect(scene, filed(scene, "member", fresh=False), "closed", water, water_row)
    assert told(scene) == ["Added the gas bill.", scene.locale.text("filed_closed").format(text="pay water")]


def test_the_catchup_names_five_waiting_periods_at_most(scene):
    for n in range(7):
        item, row = bill(scene, f"bill {n}")
        label(scene, row, "January", due=f"2027-01-0{7 - n}")
        silent(scene, "added", item, row)
    assert told(scene)[1] == (
        "Waiting to be paid: bill 6, January; bill 5, January; bill 4, January; bill 3, January; bill 2, January; "
        "and 2 more."
    )


def test_a_period_still_ahead_is_not_waiting(scene):
    """Its day today is; tomorrow's is not."""
    for n, due in enumerate(("2027-01-15", "2027-01-16", "2027-01-20")):
        item, row = bill(scene, f"bill {n}")
        label(scene, row, "January", due=due)
        silent(scene, "added", item, row)
    assert told(scene)[1] == "Waiting to be paid: bill 0, January."


def test_paid_periods_of_several_months_name_no_month(scene):
    """And a bill with another period waiting is not called paid then."""
    for name, period in (("gas", "December"), ("water", "January"), ("rent", "January")):
        item, row = bill(scene, name)
        label(scene, row, period, state="done")
        silent(scene, "closed", item, row)
    periods.add_row(scene.conn, item, date(2027, 1, 12), date(2027, 1, 12), "extra", "filing", NOW)
    lines = told(scene)
    assert lines[0].endswith("I will remind of 3 bills, 2 of them are paid already.")
    assert lines[1] == "Waiting to be paid: rent, extra."


def test_a_period_with_no_month_in_its_label_names_none(scene):
    for name, period in (("gas", None), ("water", "January"), ("rent", "January")):
        item, row = bill(scene, name)
        label(scene, row, period, state="done")
        silent(scene, "closed", item, row)
    assert told(scene)[0].endswith("I will remind of 3 bills, all paid already.")


def test_a_lone_paid_bill_among_other_things(scene):
    item, row = bill(scene, "gas")
    label(scene, row, "January", state="done")
    silent(scene, "closed", item, row)
    for name in ("Ann's birthday", "Bob's birthday", "Cat's birth date"):
        silent(scene, "added", birthday(scene, name))
    lines = told(scene)
    assert lines[0].endswith("I will remind of 1 bill, paid for January already.")
    assert lines[1].startswith("I also added 3 birthdays.")


def own_bill(scene, name, *, reminder=True, until=None):
    """A repeating payment a person made, with a reminder of its own and no nudge."""
    item, row = bill(scene, name)
    matters.update_item(scene.conn, item, NOW, nudge=0, end_date=until)
    if reminder:
        scene.notices.reminders.create(
            creator="owner", recipients=["owner"], text=f"pay {name}", rule=Rule("monthly", day=20),
            start=date(2027, 1, 20), at=time(10), exact=False, night_ok=False, private=False, run_id=None, item=item,
        )  # fmt: skip
    return item, row


def test_a_period_of_a_bill_with_its_own_reminder_is_told(scene):
    """The review's I1: a bill a person set, given this month's period by a document."""
    for n in range(3):
        item, row = own_bill(scene, f"rent {n}")
        label(scene, row, "January", due="2027-01-14" if n else "2027-01-20")
        silent(scene, "period", item, row)
    assert told(scene) == [
        "I went through the old documents: 3. I will remind of 3 bills.",
        "Waiting to be paid: rent 1, January; rent 2, January.",
        'Say "show what you added" if you want to check.',
    ]


def test_a_bill_nothing_reminds_of_is_not_promised(scene):
    for n in range(3):
        item, row = own_bill(scene, f"rent {n}", reminder=False)
        label(scene, row, "January", due="2027-01-20" if n else "2027-01-14")
        silent(scene, "period", item, row)
    assert told(scene) == [
        "I went through the old documents: 3.",
        "Waiting to be paid: rent 0, January.",
        "No reminder is set for: rent 1, January; rent 2, January.",
        'Say "show what you added" if you want to check.',
    ]


def test_a_task_that_repeats_is_no_payment(scene):
    """The re-review's R1: a repeating to-do has days too, and nobody pays for it."""
    for name in ("the dog's pill", "water the plants", "send the meter reading"):
        item, row = own_bill(scene, name)
        label(scene, row, None, due="2027-01-15")
        silent(scene, "added", item)
    assert told(scene)[1:] == ['I added 3 dates. Say "show what you added" if you want to check.']


@pytest.mark.parametrize(("kind", "state"), [("added", "open"), ("period", "open"), ("period", "dropped")])
def test_a_final_bill_after_the_contracts_end_is_named(scene, kind, state):
    """The re-review's R2: the morning's message never comes for it, so this one says so."""
    for n in range(3):
        item, row = bill(scene, f"gas {n}")
        matters.update_item(scene.conn, item, NOW, end_date="2026-12-31")
        silent(scene, kind, item, row)
    scene.conn.execute("UPDATE due_period SET label = 'final bill', state = ?", (state,))
    assert told(scene) == [
        "I went through the old documents: 3.",
        "No reminder is set for: gas 0, final bill; gas 1, final bill; gas 2, final bill.",
        'Say "show what you added" if you want to check.',
    ]


@pytest.mark.parametrize("kinds", [("closed", "period"), ("period", "closed")])
def test_a_bill_nothing_reminds_of_is_told_paid_and_with_its_new_period(scene, kinds):
    for n in range(3):
        item, row = own_bill(scene, f"rent {n}", reminder=False)
        label(scene, row, "January", state="done")
        new = periods.add_row(scene.conn, item, date(2027, 2, 20), date(2027, 2, 20), "February", "filing", NOW)
        for kind in kinds:
            silent(scene, kind, item, row if kind == "closed" else new)
    assert told(scene)[1:3] == [
        "No reminder is set for: rent 0, February; rent 1, February; rent 2, February.",
        "Marked paid: rent 0; rent 1; rent 2.",
    ]


def test_a_bill_moved_past_a_passed_end_by_its_paper_is_reminded_of(scene):
    """#760: still owed, so the morning's message comes for it, and this one says so."""
    for n in range(3):
        item, row = bill(scene, f"water {n}")
        label(scene, row, "January", due="2027-01-18")
        scene.conn.execute("UPDATE due_period SET cycle = '2027-01-10' WHERE id = ?", (row,))
        matters.update_item(scene.conn, item, NOW, end_date="2027-01-12")
        silent(scene, "period", item, row)
    assert told(scene) == [
        "I went through the old documents: 3. I will remind of 3 bills.",
        'Say "show what you added" if you want to check.',
    ]


def test_a_final_bill_is_named_while_the_contract_still_runs(scene):
    """The third look's T1: its last month is reminded of, its final bill after the end is not."""
    for n in range(3):
        item, row = bill(scene, f"power {n}")
        matters.update_item(scene.conn, item, NOW, end_date="2027-01-31")
        final = periods.add_row(scene.conn, item, date(2027, 2, 20), date(2027, 2, 20), "final bill", "filing", NOW)
        if n:  # one with its January still to come, one with January waiting, one with nothing before its end
            label(scene, row, "January", due="2027-01-20" if n == 1 else "2027-01-14")
        else:
            label(scene, row, "January", state="done")
        silent(scene, "period", item, final)
    assert told(scene) == [
        "I went through the old documents: 3. I will remind of 2 bills.",
        "Waiting to be paid: power 2, January.",
        "No reminder is set for: power 0, final bill; power 1, final bill; power 2, final bill.",
        'Say "show what you added" if you want to check.',
    ]


@pytest.mark.parametrize("due", ["2027-02-03", "2027-01-14"])
def test_a_bills_own_reminder_goes_by_the_rules_day(scene, due):
    """The last check's F1: a document moved the last month's due day past the end; its reminder comes all the same."""
    for n in range(3):
        item, row = own_bill(scene, f"rent {n}", until="2027-01-31" if due > "2027-02" else "2027-01-20")
        label(scene, row, "January", due=due)
        silent(scene, "period", item, row)
    scene.clock.now = NOW + (20 * 86400 if due > "2027-02" else 0)  # 4 February: over, and it waits
    lines = told(scene)
    assert lines[0].endswith("I will remind of 3 bills.")
    assert lines[1] == "Waiting to be paid: rent 0, January; rent 1, January; rent 2, January."


def test_a_moved_last_month_still_ahead_is_promised(scene):
    for n in range(3):
        item, row = own_bill(scene, f"rent {n}", until="2027-01-31")
        label(scene, row, "January", due="2027-02-03")
        silent(scene, "period", item, row)
    assert told(scene) == [
        "I went through the old documents: 3. I will remind of 3 bills.",
        'Say "show what you added" if you want to check.',
    ]


def test_every_new_period_nothing_reminds_of_is_named(scene):
    """T3 and T4: each of them, beside one that waits too."""
    for n in range(2):
        item, row = own_bill(scene, f"rent {n}", reminder=False)
        label(scene, row, "January", due="2027-01-14" if n else "2027-01-20", state="open" if n else "done")
        for month, name in ((2, "February"), (3, "March")):
            day = date(2027, month, 20)
            silent(scene, "period", item, periods.add_row(scene.conn, item, day, day, name, "filing", NOW))
    assert told(scene)[1:3] == [
        "Waiting to be paid: rent 1, January.",
        "No reminder is set for: rent 0, February; rent 0, March; rent 1, February; rent 1, March.",
    ]


def test_a_day_of_a_task_marked_done_makes_it_no_bill(scene):
    """T2: `done` finds the day's own row; no document gave it."""
    for n in range(3):
        item, row = own_bill(scene, f"dog pill {n}")
        silent(scene, "closed", item, row)
        periods.add_row(scene.conn, item, date(2027, 1, 15), date(2027, 1, 15), None, "rule", NOW)
    assert told(scene)[1:] == [
        "Marked paid: dog pill 0; dog pill 1; dog pill 2.",
        'Say "show what you added" if you want to check.',
    ]


def test_a_month_paid_is_told_while_the_next_one_waits(scene):
    """The re-review's R3: a document that shows the last payment and the new bill."""
    for n in range(3):
        item, row = bill(scene, f"bill {n}")
        label(scene, row, "December", due="2026-12-20", state="done")
        silent(scene, "closed", item, row)
        periods.add_row(scene.conn, item, date(2027, 1, 12), date(2027, 1, 12), "January", "filing", NOW)
    lines = told(scene)
    assert lines[0].endswith("I will remind of 3 bills, all paid for December already.")
    assert lines[1] == "Waiting to be paid: bill 0, January; bill 1, January; bill 2, January."


def test_a_last_instalment_unpaid_after_its_end_is_still_a_bill(scene):
    """The review's I2: the morning's message goes on until it is paid, so this one says so too."""
    for n in range(4):
        item, row = bill(scene, f"loan {n}")
        matters.update_item(scene.conn, item, NOW, end_date="2027-01-05")
        label(scene, row, "January", due="2027-01-05", state="done" if n == 3 else "open")
        scene.conn.execute("UPDATE due_period SET cycle = due_on WHERE id = ?", (row,))
        silent(scene, "added", item, row)
    assert told(scene) == [
        "I went through the old documents: 4. I will remind of 3 bills.",
        "Waiting to be paid: loan 0, January; loan 1, January; loan 2, January.",
        'Say "show what you added" if you want to check.',
    ]


def test_a_members_receipts_for_household_bills_count(scene):
    """The review's I3: never "0 documents"."""
    for n in range(3):
        item, row = bill(scene, f"bill {n}")
        label(scene, row, "January", state="done")
        effect(scene, filed(scene, "member", private=True, fresh=False), "closed", item, row)
    assert told(scene)[0].startswith("I went through the old documents: 3.")


def test_what_is_in_a_thing_closed_since_is_left_out(scene):
    for n in range(3):
        item, row = bill(scene, f"bill {n}") if n else (dated(scene, "visa"), None)
        thing = matters.new_matter(scene.conn, space_id="shared", title=f"t{n}", notes="", created_by="owner", now=NOW)
        matters.update_item(scene.conn, item, NOW, matter_id=thing)
        matters.update_matter(scene.conn, thing, title=f"t{n}", notes=None, state="closed", now=NOW)
        silent(scene, "added", item, row)
    assert told(scene) == []


def test_only_a_birthday_is_called_one(scene):
    """The review's M2: by its words, in any language Core knows, on a yearly event; another yearly day is a date."""
    for name in ("Ann's birthday", "car inspection", "wedding day"):
        silent(scene, "added", birthday(scene, name))
    silent(scene, "added", dated(scene, "birth certificate"))
    assert told(scene)[1].startswith("I added 3 dates and 1 birthday.")


def test_a_bill_that_waits_is_not_called_paid(scene):
    """The review's M3: two periods of one month; and one month of two years is not one."""
    for n in range(3):
        item, row = bill(scene, f"bill {n}")
        label(scene, row, f"January {2025 + n}" if n < 2 else "January", state="done")
        silent(scene, "closed", item, row)
    periods.add_row(scene.conn, item, date(2027, 1, 12), date(2027, 1, 12), "January 2027", "filing", NOW)
    lines = told(scene)
    assert lines[0].endswith("I will remind of 3 bills, 2 of them are paid already.")
    assert lines[1] == "Waiting to be paid: bill 2, January 2027."


def test_a_small_catchup_asks_for_no_bill_its_receipt_paid(scene):
    """The bill and its receipt are two records of one archive (#784)."""
    item, row = bill(scene, "pay gas")
    silent(scene, "added", item, row, said="Gas is to be paid by the 20th.")
    matters.close(scene.conn, item, "2027-01-20", "klepa:owner", NOW - 240)
    effect(scene, filed(scene, "owner", fresh=False, said="Paid gas for January."), "closed", item, row)
    assert told(scene) == ["Added, already paid: pay gas", "Paid gas for January."]


def test_a_payment_undone_since_is_not_told(scene):
    """In counts, and in a small one's own lines."""
    for n in range(4):
        item, row = bill(scene, f"bill {n}")
        silent(scene, "closed", item, row)
        label(scene, row, "January", due="2027-01-20", state="done" if n else "open")
    assert told(scene)[0].endswith("I will remind of 3 bills, all paid for January already.")


def test_a_small_catchup_leaves_out_a_payment_undone_since(scene):
    item, row = bill(scene, "gas")
    silent(scene, "closed", item, row, said="Marked the gas bill paid.")
    label(scene, row, "January")  # open again
    assert told(scene) == []


def test_an_unreadable_rule_stops_no_message(scene):
    """The review's M5: it would fail again every half a minute."""
    for n in range(3):
        item = dated(scene, f"thing {n}")
        silent(scene, "added", item)
    matters.update_item(scene.conn, item, NOW, rule="{}")
    assert told(scene)[1].startswith("I added 3 dates.")


def test_a_very_long_name_is_cut_and_the_message_stays_whole(scene):
    for n in range(6):
        item, row = bill(scene, f"{n} " + "x" * 900)
        label(scene, row, "January")
        silent(scene, "added", item, row)
    lines = told(scene)
    assert lines[1].count("…, January; ") == 5
    assert lines[2] == 'Say "show what you added" if you want to check.'


def test_a_closed_one_off_is_named(scene):
    """Nothing reminds of it any more, so the family hears which."""
    for name in ("car tax", "fine", "school fee"):
        item = dated(scene, name, kind="due", todo=True)
        silent(scene, "closed", item)
        matters.set_state(scene.conn, item, "done", NOW)
    assert told(scene) == [
        "I went through the old documents: 3.",
        "Marked paid: car tax; fine; school fee.",
        'Say "show what you added" if you want to check.',
    ]


def test_the_catchup_leaves_out_what_was_dropped_since(scene):
    kept = [dated(scene, name) for name in ("passport", "visa", "licence")]
    gone, row = bill(scene, "gas")
    for item in (*kept, gone):
        silent(scene, "added", item, row if item == gone else None)
    matters.set_state(scene.conn, gone, "cancelled", NOW)
    assert told(scene)[1].startswith("I added 3 dates.")


def test_catchup_leaves_out_a_members_own_things(scene):
    own, own_row = bill(scene, "pay my phone", space="personal:member", creator="member")
    effect(scene, filed(scene, "member", private=True, fresh=False), "added", own, own_row)
    assert not scene.notices.catchup_done()
    assert messages(scene) == []


def test_a_catchup_that_changed_nothing_says_nothing(scene):
    filed(scene, "owner", fresh=False)
    assert not scene.notices.catchup_done()
    assert messages(scene) == []


def test_a_personal_records_own_line_never_reaches_another_person(scene):
    """I7: a member's personal receipt closed a household bill: the owner hears Core's plain line, not the model's
    line about the member's record."""
    item, row = bill(scene)
    effect(scene, filed(scene, "member", private=True, said="Paid from the member's own account."), "closed", item, row)
    scene.notices.send_due()
    sent = {chat: text for chat, text, _ in messages(scene)}
    assert sent[MEMBER] == "Paid from the member's own account."
    assert sent[OWNER] == scene.locale.text("filed_closed").format(text="pay heating")


def test_a_new_period_is_told_without_a_button(scene):
    """I9: next month's bill of a bill already there."""
    item, row = bill(scene)
    effect(scene, filed(scene, "owner"), "period", item, row)
    scene.notices.send_due()
    [(_, text, buttons)] = messages(scene)
    label = scene.conn.execute("SELECT due_on FROM due_period WHERE id = ?", (row,)).fetchone()[0]
    assert text == scene.locale.text("filed_period").format(text="pay heating", period=label)
    assert buttons == []


def test_a_delayed_copy_leaves_out_what_the_other_person_dropped(scene):
    """M2: the owner's copy waited out the night; the member dropped the item meanwhile."""
    item, row = bill(scene)
    effect(scene, filed(scene, "member"), "added", item, row)
    filed_at = scene.conn.execute("SELECT MAX(id) FROM filing_effect").fetchone()[0]
    scene.conn.execute(
        "INSERT INTO filing_notice(person_id, mode, effects, outbound_key, state, created_at, sent_at) "
        "VALUES ('member', 'fresh', ?, 'k', 'sent', ?, ?)",
        (json.dumps([filed_at]), NOW, NOW),
    )
    matters.set_state(scene.conn, item, "cancelled", NOW)
    scene.notices.send_due()
    assert messages(scene) == []


def test_one_bad_row_holds_no_other_step(scene):
    """M8: a question asked of someone no longer in the family lapses all the same, and holds no other step."""
    item, row = bill(scene)
    gone = question(scene, filed(scene, "owner"), item, row, person="member")
    scene.conn.execute("UPDATE payment_question SET state = 'asked', outbound_key = 'pay:x' WHERE id = ?", (gone,))
    scene.notices.members = {person: m for person, m in scene.notices.members.items() if person != "member"}
    scene.clock.now = NOW + 8 * 86400
    scene.notices.tick()
    assert scene.conn.execute("SELECT state FROM payment_question").fetchone()[0] == "lapsed"


def test_a_row_a_question_names_survives_a_new_rule(scene):
    """M5: a rule-made row ahead that a question or a filing names is dropped, never deleted, when the rule moves."""
    item = matters.new_item(scene.conn, space_id="shared", created_by="owner", text="pay rent",
                            on_date=date(2027, 1, 20), rule=Rule("monthly", day=20), todo=True, kind="due",
                            now=NOW)  # fmt: skip
    periods.ensure_rows(scene.conn, date(2027, 1, 15), ZONE, NOW)
    row = scene.conn.execute("SELECT id FROM due_period WHERE item_id = ? ORDER BY cycle", (item,)).fetchone()[0]
    question(scene, filed(scene, "owner"), item, row)
    matters.update_item(scene.conn, item, NOW, rule=Rule("monthly", day=25).to_json(), on_date="2027-01-25")
    periods.reanchored_in(scene.conn, item, date(2027, 1, 15), ZONE, NOW)
    assert scene.conn.execute("SELECT state FROM due_period WHERE id = ?", (row,)).fetchone()[0] == "dropped"


def test_a_members_own_shared_bill_closed_is_theirs_alone(scene):
    """Re-review N2: a person-made nudged item, though shared, is its creator's: the owner hears nothing of it."""
    item = matters.new_item(scene.conn, space_id="shared", created_by="member", text="pay my loan",
                            on_date=date(2027, 1, 20), rule=Rule("monthly", day=20), todo=True, kind="due",
                            now=NOW)  # fmt: skip
    matters.update_item(scene.conn, item, NOW, nudge=1)
    periods.ensure_rows(scene.conn, date(2027, 1, 15), ZONE, NOW)
    row = scene.conn.execute("SELECT id FROM due_period WHERE item_id = ?", (item,)).fetchone()[0]
    effect(scene, filed(scene, "member", private=True), "closed", item, row)
    scene.notices.send_due()
    assert [chat for chat, _, _ in messages(scene)] == [MEMBER]


def test_a_catchup_whose_items_were_all_dropped_says_nothing(scene):
    """Re-review: no header-only message."""
    item, row = bill(scene)
    effect(scene, filed(scene, "owner", fresh=False), "added", item, row)
    matters.set_state(scene.conn, item, "cancelled", NOW)
    assert not scene.notices.catchup_done()
    assert messages(scene) == []


# ---- #602: what the final review of the bills left -------------------------------------------------------------------


def both_told(scene):
    """A household bill the member sent: both have its notice with "Not needed"."""
    item, row = bill(scene)
    effect(scene, filed(scene, "member"), "added", item, row)
    scene.notices.send_due()
    confirm(scene)
    return item


def test_a_bill_brought_back_by_words_is_told_to_the_other_person(scene):
    """M3 (R5.5): "bring it back" said nothing to the other person: a bill has no reminders."""
    item = both_told(scene)
    scene.notices.no_pressed(button(scene, OWNER, NO_ACTION), "owner")
    before = len(messages(scene))
    scene.notices.reminders.drop_item("owner", item, undo=True)
    line = scene.locale.text("bill_restored_by").format(who="Owner", text="pay heating")
    assert messages(scene)[before:] == [(MEMBER, line, [])]


def test_a_bill_dropped_by_words_is_told_to_the_other_person_and_by_the_button_is_not(scene):
    item = both_told(scene)
    before = len(messages(scene))
    scene.notices.no_pressed(button(scene, MEMBER, NO_ACTION), "member")  # the other copy is marked instead
    assert len(messages(scene)) == before
    scene.notices.reminders.drop_item("member", item, undo=True)
    scene.clock.now += 60
    scene.notices.reminders.drop_item("member", item, undo=False)
    keys = ("bill_restored_by", "bill_dropped_by")
    lines = [scene.locale.text(key).format(who="Member", text="pay heating") for key in keys]
    assert messages(scene)[before:] == [(OWNER, line, []) for line in lines]


def test_a_persons_own_bill_dropped_by_words_is_told_to_nobody(scene):
    item, _ = bill(scene, space="personal:member", creator="member")
    scene.notices.reminders.drop_item("member", item, undo=False)
    assert messages(scene) == []


def test_a_bill_made_personal_since_is_told_to_nobody_who_cannot_see_it(scene):
    """The review's I1: whoever once had its button heard its new private name."""
    item = both_told(scene)
    before = len(messages(scene))
    matters.update_item(scene.conn, item, NOW, space_id="personal:owner", text="a private loan")
    scene.notices.reminders.drop_item("owner", item, undo=False)
    scene.notices.reminders.drop_item("owner", item, undo=True)
    assert messages(scene)[before:] == []


def test_a_bill_dropped_before_its_notice_is_told_to_nobody(scene):
    """The review's M1: the owner heard that a bill they had never heard of was gone."""
    item, row = bill(scene)
    effect(scene, filed(scene, "member", ended=NOW - 10), "added", item, row)
    scene.notices.reminders.drop_item("member", item, undo=False)
    assert messages(scene) == []


def test_no_cut_short_after_the_drop_spends_every_copy_on_the_next_press(scene):
    """The review's M2: the item is gone and the buttons still there; the other copy's button goes too."""
    item = both_told(scene)
    scene.notices.reminders.drop_item("owner", item, undo=False, tell_bill=False)  # and Core stopped here
    assert scene.notices.no_pressed(button(scene, OWNER, NO_ACTION), "owner")
    retired = scene.conn.execute("SELECT chat_id FROM outbound WHERE method = 'editMessageReplyMarkup'").fetchall()
    assert {row[0] for row in retired} == {OWNER, MEMBER}
    ticked = {
        chat
        for chat, payload in scene.conn.execute(
            "SELECT chat_id, payload FROM outbound WHERE method = 'editMessageReplyMarkup'"
        )
        if "\u2713" in json.dumps(json.loads(payload), ensure_ascii=False)
    }
    assert ticked == {OWNER}  # the member pressed nothing


def test_no_cut_short_before_the_drop_leaves_a_button_that_still_answers(scene, monkeypatch):
    """M7: the buttons were spent first, so a stop left the bill open and nobody able to refuse it."""
    item = both_told(scene)
    drop = scene.notices.reminders.drop_item

    def stopped(*args, **kwargs):
        raise SystemExit

    monkeypatch.setattr(scene.notices.reminders, "drop_item", stopped)
    with pytest.raises(SystemExit):
        scene.notices.no_pressed(button(scene, OWNER, NO_ACTION), "owner")
    monkeypatch.setattr(scene.notices.reminders, "drop_item", drop)
    assert scene.notices.no_pressed(button(scene, OWNER, NO_ACTION), "owner")
    assert scene.conn.execute("SELECT state FROM item WHERE id = ?", (item,)).fetchone()[0] == "cancelled"


def test_a_step_that_keeps_failing_is_logged_once_and_when_it_is_well_again(scene, monkeypatch):
    def broken():
        raise ValueError

    works = scene.notices.lapse
    broken.__name__ = "lapse"
    monkeypatch.setattr(scene.notices, "lapse", broken)
    for _ in range(3):
        scene.notices.tick()
    monkeypatch.setattr(scene.notices, "lapse", works)
    scene.notices.tick()
    scene.notices.tick()
    kinds = [row[0] for row in scene.conn.execute("SELECT kind FROM event_log WHERE kind LIKE 'notices_%' ORDER BY id")]
    assert kinds == ["notices_failed", "notices_well"]


# ---- #646: what a filing could not finish ----------------------------------------------------------------------------
def failed(scene, sender="owner", *, at="filing", name="bill.pdf", fresh=1, ended=NOW - 200, received=NOW - 3600,
           reader="pdf"):  # fmt: skip
    """A document just sent whose reading, fact finding or filing used up its attempts."""
    from datetime import UTC, datetime

    scene.n += 1
    record = f"u{scene.n}"
    store(scene.conn, record, sender, name, received=datetime.fromtimestamp(received, UTC).isoformat())
    scene.conn.execute("UPDATE evidence SET message_id = ? WHERE id = ?", (500 + scene.n, record))
    scene.conn.execute(
        "INSERT INTO job(evidence_id, kind, state, created_at) VALUES (?, ?, 'done', 1)", (record, reader)
    )
    if at == "reading":
        scene.conn.execute(
            "INSERT INTO reading(evidence_id, page, space_id, state, queued_at, ended_at) "
            "VALUES (?, 1, 'shared', 'failed', 1, ?)", (record, ended))  # fmt: skip
        return record
    extraction = scene.conn.execute(
        "INSERT INTO extraction(evidence_id, text_hash, space_id, state, queued_at, ended_at) "
        "VALUES (?, 'h', 'shared', ?, 1, ?)", (record, "failed" if at == "extraction" else "done", ended),
    ).lastrowid  # fmt: skip
    if at == "filing":
        scene.conn.execute(
            "INSERT INTO filing(extraction_id, evidence_id, fresh, state, queued_at, ended_at) "
            "VALUES (?, ?, ?, 'failed', 1, ?)", (extraction, record, fresh, ended))  # fmt: skip
    return record


def unfiled(scene):
    return [(chat, text) for chat, text, _ in messages(scene)]


@pytest.mark.parametrize("at", ["reading", "extraction", "filing"])
def test_a_document_that_could_not_be_filed_is_told_once(scene, at):
    failed(scene, at=at)
    assert scene.notices.unfiled() == 1
    assert unfiled(scene) == [(OWNER, scene.locale.text("unfiled_named").format(files="«bill.pdf»"))]
    scene.clock.now += 3600
    assert scene.notices.unfiled() == 0


def test_a_paper_out_of_a_mail_that_could_not_be_filed_answers_no_message(scene):
    """#986: none brought it, so there is none to answer."""
    record = failed(scene, at="filing")
    scene.conn.execute("UPDATE evidence SET channel = 'mail', chat_id = 0, message_id = 0 WHERE id = ?", (record,))
    assert scene.notices.unfiled() == 1
    [row] = scene.conn.execute("SELECT payload FROM outbound").fetchall()
    assert json.loads(row["payload"])["reply_to"] is None


def test_an_album_that_failed_together_is_one_line_under_its_first_photo(scene):
    for n in range(10):
        failed(scene, name=None, reader="image", at="reading", ended=NOW - 400 + n * 10)
    assert scene.notices.unfiled() == 1
    assert unfiled(scene) == [(OWNER, scene.locale.text("unfiled"))]
    payload = json.loads(scene.conn.execute("SELECT payload FROM outbound").fetchone()[0])
    assert payload["reply_to"] == 501
    scene.clock.now += 3600
    assert scene.notices.unfiled() == 0


def test_many_failed_files_are_named_up_to_three(scene):
    for name in ("a.pdf", "b.pdf", "c.pdf", "d.pdf", "e.pdf"):
        failed(scene, name=name)
    scene.notices.unfiled()
    more = scene.locale.text("filed_more").format(n=2)
    named = f"«a.pdf», «b.pdf», «c.pdf» {more}"
    assert unfiled(scene) == [(OWNER, scene.locale.text("unfiled_named").format(files=named))]


def test_each_sender_hears_of_their_own(scene):
    failed(scene, "owner")
    failed(scene, "member")
    assert scene.notices.unfiled() == 2
    assert {chat for chat, _ in unfiled(scene)} == {OWNER, MEMBER}


def test_a_failure_is_told_when_the_rest_of_what_was_sent_is_done(scene):
    failed(scene, ended=NOW - 100)
    assert scene.notices.unfiled() == 0  # another may fail in a moment
    record = failed(scene, at="extraction", ended=None)
    scene.conn.execute("UPDATE extraction SET state = 'running' WHERE evidence_id = ?", (record,))
    scene.clock.now = NOW + 300
    assert scene.notices.unfiled() == 0
    scene.clock.now = NOW + 1800  # a long scan holds it no longer
    assert scene.notices.unfiled() == 1
    assert len(unfiled(scene)) == 1


@pytest.mark.parametrize("step", ["reading", "extraction", "filing", "job"])
def test_a_document_tried_again_is_no_failure_yet(scene, step):
    record = failed(scene, at="reading" if step == "job" else step)
    scene.conn.execute(f"UPDATE {step} SET state = 'queued' WHERE evidence_id = ?", (record,))
    scene.clock.now = NOW + 7200
    assert scene.notices.unfiled() == 0


@pytest.mark.parametrize(
    "fields",
    [
        {"fresh": 0},  # the catch-up's, or the weekly retry
        {"received": NOW - 3 * 86400},  # an old file read again
        {"received": NOW - 3 * 86400, "at": "extraction"},
        {"reader": "voice", "at": "extraction"},  # nobody was told that a recording is filed
        {"ended": NOW - 90000, "received": NOW - 93600},  # yesterday's: too late to be of use
    ],
)
def test_a_silent_or_an_old_failure_is_not_told(scene, fields):
    failed(scene, **fields)
    assert scene.notices.unfiled() == 0


def test_a_vaults_file_is_not_told(scene):
    record = failed(scene)
    scene.conn.execute("UPDATE evidence SET channel = 'vault' WHERE id = ?", (record,))
    assert scene.notices.unfiled() == 0


def test_a_deleted_document_is_not_told(scene):
    record = failed(scene)
    scene.conn.execute("UPDATE evidence SET state = 'deleted' WHERE id = ?", (record,))
    assert scene.notices.unfiled() == 0


def test_a_document_filed_though_a_page_failed_is_not_told(scene):
    record = failed(scene, at="reading")
    extraction = scene.conn.execute(
        "INSERT INTO extraction(evidence_id, text_hash, space_id, state, queued_at, ended_at) "
        "VALUES (?, 'h', 'shared', 'done', 1, ?)", (record, NOW - 250)).lastrowid  # fmt: skip
    scene.conn.execute(
        "INSERT INTO filing(extraction_id, evidence_id, fresh, state, queued_at, ended_at) "
        "VALUES (?, ?, 1, 'done', 1, ?)", (extraction, record, NOW - 200))  # fmt: skip
    assert scene.notices.unfiled() == 0


def test_a_failure_in_the_night_is_told_in_the_morning(scene):
    from datetime import datetime

    night = datetime(2027, 1, 15, 23, 30, tzinfo=ZONE).timestamp()
    failed(scene, ended=night, received=datetime(2027, 1, 15, 0, 30, tzinfo=ZONE).timestamp())
    scene.clock.now = night + 600
    assert scene.notices.unfiled() == 0
    scene.clock.now = datetime(2027, 1, 16, 8, 0, 30, tzinfo=ZONE).timestamp()
    assert scene.notices.unfiled() == 1


@pytest.mark.parametrize("link", ["thing", "fact", "turn"])
def test_a_document_the_person_made_an_item_for_is_not_told(scene, link):
    record = failed(scene)
    thing = None
    if link == "thing":
        thing = scene.conn.execute(
            "INSERT INTO matter(space_id, title, state, created_by, created_at, updated_at) "
            "VALUES ('shared', 'flat', 'open', 'owner', ?, 1)", (NOW - 150,)).lastrowid  # fmt: skip
        scene.conn.execute("INSERT INTO matter_record VALUES (?, ?, 'owner', ?)", (thing, record, NOW))
    item = matters.new_item(scene.conn, space_id="shared", created_by="owner", text="pay", on_date=date(2027, 1, 20),
                            rule=Rule("once"), todo=True, kind="due", now=NOW - 100,
                            source="person")  # fmt: skip
    scene.conn.execute("UPDATE item SET matter_id = ? WHERE id = ?", (thing, item))
    if link == "fact":
        scene.conn.execute(
            "INSERT INTO fact(key, version, space_id, statement, status, source_kind, source_evidence_id, quote, "
            "derived_under_external, created_by, created_at) "
            "VALUES ('fact:x', 1, 'shared', 's', 'extracted', 'record', ?, 'q', 0, 'owner', 1)", (record,))  # fmt: skip
        scene.conn.execute("UPDATE item SET fact_key = 'fact:x' WHERE id = ?", (item,))
    if link == "turn":
        message = scene.conn.execute(
            "INSERT INTO host_message(chat_id, sender_id, message_id, kind, date, created_at) "
            "VALUES (?, ?, 501, 'attachment', 1, 1)", (OWNER, OWNER)).lastrowid  # fmt: skip
        scene.conn.execute(
            "INSERT INTO host_message_item(host_message_id, position, evidence_id) VALUES (?, 1, ?)", (message, record)
        )
        scene.conn.execute("INSERT INTO host_run(run_id, boot_id, host_message_id) VALUES ('run', 'b', ?)", (message,))
        scene.notices.reminders.create(creator="owner", recipients=("owner",), text="pay", rule=Rule("once"),
                                       start=date(2027, 1, 20), at=time(9), exact=True, night_ok=False,
                                       private=False, run_id="run", item=item)  # fmt: skip
    assert scene.notices.unfiled() == 0


def answered(scene, record, *, at=NOW - 150, cancelled=None):
    """The person's message with the document, and the turn that answered it."""
    message = scene.conn.execute(
        "INSERT INTO host_message(chat_id, sender_id, message_id, kind, date, created_at, cancelled_at) "
        "VALUES (?, ?, 501, 'attachment', 1, 1, ?)", (OWNER, OWNER, cancelled)).lastrowid  # fmt: skip
    scene.conn.execute(
        "INSERT INTO host_message_item(host_message_id, position, evidence_id) VALUES (?, 1, ?)", (message, record)
    )
    scene.conn.execute(
        "INSERT INTO host_run(run_id, boot_id, host_message_id, registered_at, ended_at) VALUES ('run', 'b', ?, ?, ?)",
        (message, at, at + 60),
    )


@pytest.mark.parametrize(("made", "told"), [(NOW - 120, 0), (NOW - 50, 1)])
def test_an_item_with_no_reminder_made_in_the_answering_turn_counts(scene, made, told):
    """A bill or a plain to-do has none; one waiting for its button, not yet."""
    answered(scene, failed(scene))
    matters.new_item(scene.conn, space_id="shared", created_by="owner", text="pay", on_date=date(2027, 1, 20),
                     rule=Rule("once"), todo=True, kind="due", now=made, source="person")  # fmt: skip
    assert scene.notices.unfiled() == told


def test_a_batch_the_person_cancelled_is_not_told(scene):
    answered(scene, failed(scene, at="reading"), cancelled=NOW - 190)
    assert scene.notices.unfiled() == 0


def test_a_text_still_to_be_looked_at_holds_the_line(scene):
    """One page failed, the last one was read a moment ago: its extraction is queued within seconds."""
    record = failed(scene, at="reading")
    scene.conn.execute("INSERT INTO evidence_text VALUES (?, 2, 'pay by the 20th', 'model', ?, NULL)", (record, NOW))
    assert scene.notices.unfiled() == 0
    scene.clock.now = NOW + 1800  # no extraction came
    assert scene.notices.unfiled() == 1


def test_a_long_scans_last_page_still_holds_the_line(scene):
    """Re-review: the hold is counted from the text, not from the page that failed long before."""
    record = failed(scene, at="reading", ended=NOW - 2000)
    scene.conn.execute("INSERT INTO evidence_text VALUES (?, 2, 'pay by the 20th', 'model', ?, NULL)", (record, NOW))
    assert scene.notices.unfiled() == 0


def test_one_records_odd_date_holds_no_other(scene):
    odd = failed(scene)
    scene.conn.execute("UPDATE evidence SET received_at = 't' WHERE id = ?", (odd,))
    failed(scene, name="b.pdf")
    assert scene.notices.unfiled() == 1


def test_an_old_archive_costs_a_tick_nothing(scene):
    """The look every 30 s is at what came lately, by index: no step over every filing or reading for each record."""
    from klepa_core.notices import _UNFILED

    plan = [row[3] for row in scene.conn.execute("EXPLAIN QUERY PLAN " + _UNFILED, {"since": "2027-01-12"})]
    scans = [step for step in plan if step.startswith("SCAN") and "CONSTANT" not in step]
    assert scans == ["SCAN e", "SCAN recent"], plan  # the records once, then the few of the last days


def test_what_a_failed_filing_added_itself_silences_nothing(scene):
    """It stopped halfway: the person was told nothing of what it added, nor what it left."""
    record = failed(scene)
    thing = scene.conn.execute(
        "INSERT INTO matter(space_id, title, state, created_by, created_at, updated_at) "
        "VALUES ('shared', 'flat', 'open', 'owner', 1, 1)").lastrowid  # fmt: skip
    scene.conn.execute("INSERT INTO matter_record VALUES (?, ?, 'klepa', ?)", (thing, record, NOW))
    item, row = bill(scene)
    scene.conn.execute("UPDATE item SET matter_id = ? WHERE id = ?", (thing, item))
    filing = scene.conn.execute("SELECT extraction_id FROM filing WHERE evidence_id = ?", (record,)).fetchone()[0]
    effect(scene, filing, "added", item, row)
    assert scene.notices.unfiled() == 1


# ---- a reminder never comes before the notice of its filing (#726) --------------------------------------------------
def soon(scene, creator="owner", *, recipients=("owner",), text="vet visit", at=time(9, 2)):
    """A filed thing whose first reminder comes two minutes from now."""
    return scene.notices.reminders.create(
        creator=creator, recipients=list(recipients), text=text, rule=Rule("once"), start=date(2027, 1, 15), at=at,
        exact=False, night_ok=False, private=False, run_id="job-1", source="document",
    )  # fmt: skip


def item_of(scene, created):
    return scene.conn.execute("SELECT item_id FROM reminder WHERE id = ?", (created.id,)).fetchone()[0]


def fire(scene, seconds):
    scene.clock.now = NOW + seconds
    return scene.notices.reminders.fire_due()


def test_the_notice_of_a_filing_goes_at_once_before_its_reminder(scene):
    item = item_of(scene, soon(scene))
    effect(scene, filed(scene, "owner", ended=NOW - 10, said="I added the vet visit."), "added", item)
    assert scene.notices.send_due() == 0  # it would wait three minutes
    assert fire(scene, 121) == 1
    told = messages(scene)
    assert [text.splitlines()[0] for _, text, _ in told] == ["I added the vet visit.", "Reminder: vet visit"]
    assert told[0][2] == ["Not needed — vet visit"]
    assert scene.notices.send_due() == 0  # told once


@pytest.mark.parametrize("state", ["queued", "running"])
def test_the_reminder_waits_while_its_filing_still_works(scene, state):
    item = item_of(scene, soon(scene))
    filing = filed(scene, "owner", state=state, ended=None)
    effect(scene, filing, "added", item)
    soon(scene, text="take the pills", at=time(9, 3))  # another reminder waits for nothing
    assert fire(scene, 181) == 1
    assert [text for _, text, _ in messages(scene)] == ["Reminder: take the pills"]
    scene.conn.execute("UPDATE filing SET state = 'done', ended_at = ? WHERE extraction_id = ?", (NOW + 190, filing))
    assert fire(scene, 200) == 1
    assert len(messages(scene)) == 3


def test_a_filing_that_does_not_end_holds_its_reminder_four_minutes_at_most(scene):
    """Less than makes a reminder late: Klepa was not off."""
    item = item_of(scene, soon(scene))
    effect(scene, filed(scene, "owner", state="running", ended=None), "added", item)
    assert fire(scene, 120 + 239) == 0
    assert fire(scene, 120 + 241) == 1
    assert [text for _, text, _ in messages(scene)] == ["Reminder: vet visit"]


@pytest.mark.parametrize("at", [time(22, 55), time(22, 58), time(22, 59)])
def test_the_wait_never_reaches_into_the_quiet_hours(scene, at):
    """There the reminder would go on waiting until the morning (the review)."""
    midnight = NOW - 9 * 3600
    item = item_of(scene, soon(scene, at=at))
    effect(scene, filed(scene, "owner", state="running", ended=None), "added", item)
    gone = None
    for second in range(22 * 3600 + 55 * 60, 23 * 3600 + 60):
        scene.clock.now = midnight + second
        if scene.notices.reminders.fire_due():
            gone = f"{second // 3600}:{second // 60 % 60:02d}:{second % 60:02d}"
            break
    assert gone == "22:59:00"


def test_two_reminders_of_a_filed_thing_make_one_notice(scene):
    created = soon(scene)
    item = item_of(scene, created)
    scene.notices.reminders.create(
        creator="owner", recipients=["owner"], text="vet visit", rule=Rule("once"), start=date(2027, 1, 15),
        at=time(9, 4), exact=False, night_ok=False, private=False, run_id=None, item=item, days_before=0,
    )  # fmt: skip
    effect(scene, filed(scene, "owner", ended=NOW - 10), "added", item)
    fire(scene, 121)
    fire(scene, 241)
    assert [text.startswith("Reminder") for _, text, _ in messages(scene)] == [False, True, True]


def test_the_other_ones_notice_and_reminder_come_together_after_their_quiet_hours(scene):
    scene.clock.now = NOW - 9 * 3600  # midnight
    item = item_of(scene, soon(scene, "member", recipients=("owner", "member"), at=time(8)))
    effect(scene, filed(scene, "member", ended=scene.clock.now - 200), "added", item)
    assert scene.notices.send_due() == 1  # the sender's, at once
    fire(scene, -3600 + 1)
    assert [(chat, text.startswith("Reminder")) for chat, text, _ in messages(scene) if chat == OWNER] == [
        (OWNER, False), (OWNER, True)]  # fmt: skip
    assert len([chat for chat, _, _ in messages(scene) if chat == MEMBER]) == 2


def test_each_one_reminded_is_told_first(scene):
    item = item_of(scene, soon(scene, "member", recipients=("owner", "member")))
    effect(scene, filed(scene, "member", ended=NOW - 10), "added", item)
    fire(scene, 121)
    for chat in (OWNER, MEMBER):
        texts = [text for to, text, _ in messages(scene) if to == chat]
        assert len(texts) == 2
        assert texts[1].startswith("Reminder: vet visit")


def test_an_early_notice_tells_all_that_filing_did_and_leaves_the_others_to_wait(scene):
    first = filed(scene, "owner", ended=NOW - 10)
    effect(scene, first, "added", item_of(scene, soon(scene)))
    effect(scene, first, "added", item_of(scene, soon(scene, text="buy food", at=time(20))))
    later, row = bill(scene)
    effect(scene, filed(scene, "owner", ended=NOW + 100), "added", later, row)
    fire(scene, 121)
    [(_, notice, _), (_, reminder, _)] = messages(scene)
    assert ("buy food" in notice, "pay heating" in notice) == (True, False)
    assert reminder == "Reminder: vet visit"
    scene.clock.now = NOW + 281
    assert scene.notices.send_due() == 1
    assert "pay heating" in messages(scene)[-1][1]


@pytest.mark.parametrize("fresh", [True, False])
def test_what_nobody_filed_just_now_is_not_held(scene, fresh):
    """An old one told before, and a silent filing, which makes no notice of its own."""
    item = item_of(scene, soon(scene))
    effect(scene, filed(scene, "owner", fresh=fresh), "added", item)
    if fresh:
        assert scene.notices.send_due() == 1
    before = len(messages(scene))
    assert fire(scene, 121) == 1
    assert len(messages(scene)) == before + 1


@pytest.mark.parametrize(("kind", "fresh", "made"), [
    ("period", 1, NOW - 250),  # a thing they knew before
    ("added", 0, NOW - 250),  # the catch-up over old documents has its own message, much later
    ("added", 1, NOW - 8 * 86400),  # what a filing did is not told after a week
])  # fmt: skip
def test_a_reminder_waits_for_no_filing_but_the_one_that_just_made_its_item(scene, kind, fresh, made):
    item = item_of(scene, soon(scene))
    effect(scene, filed(scene, "owner", fresh=bool(fresh), state="running", ended=None), kind, item)
    scene.conn.execute("UPDATE filing_effect SET created_at = ?", (made,))
    assert fire(scene, 121) == 1


def test_the_mornings_bills_come_after_the_notice_of_a_bill_filed_just_now(scene):
    from klepa_core.nudges import Nudges

    members = scene.notices.members
    nudges = Nudges(scene.conn, scene.notices.outbox, scene.locale, members, scene.notices.reminders,
                    scene.notices.events, clock=lambda: scene.clock.now)  # fmt: skip
    item, row = bill(scene)
    scene.conn.execute("UPDATE due_period SET due_on = '2027-01-15' WHERE id = ?", (row,))
    filing = filed(scene, "member", state="running", ended=None)
    effect(scene, filing, "added", item, row)
    assert nudges.queue("2027-01-15") == 1  # the day's only one: it waits for nothing
    assert messages(scene) == []
    scene.conn.execute("DELETE FROM bill_nudge_line")
    scene.conn.execute("DELETE FROM bill_nudge")
    scene.conn.execute("UPDATE filing SET state = 'done', ended_at = ?", (NOW - 10,))
    assert nudges.queue("2027-01-15") == 1
    assert sorted(chat for chat, _, _ in messages(scene)) == [OWNER, MEMBER]


def test_a_reminder_comes_even_when_the_notice_fails(scene, monkeypatch):
    item = item_of(scene, soon(scene))
    effect(scene, filed(scene, "owner", ended=NOW - 10), "added", item)
    monkeypatch.setattr(scene.notices, "_tell", lambda *args: 1 / 0)
    assert fire(scene, 121) == 1
    assert [text for _, text, _ in messages(scene)] == ["Reminder: vet visit"]


def test_a_thing_pressed_away_from_the_early_notice_is_not_reminded(scene):
    """The notice leaves with the reminder, so the press comes after; a second reminder is then gone too."""
    item = item_of(scene, soon(scene))
    effect(scene, filed(scene, "owner", ended=NOW - 10), "added", item)
    fire(scene, 121)
    confirm(scene)
    assert scene.notices.no_pressed(button(scene, OWNER, NO_ACTION), "owner")
    assert scene.conn.execute("SELECT state FROM item WHERE id = ?", (item,)).fetchone()[0] == "cancelled"


# ---- #913: one notice that cannot be made ----------------------------------------------------------------------------
class Told:
    """The alerts raised."""

    def __init__(self):
        self.raised = []

    def raise_(self, name, **fields):
        self.raised.append((name, fields))
        return True


def breaks(scene, monkeypatch, *items, error=ValueError):
    """The line of these things cannot be made."""
    plain, scene.notices.alerts = scene.notices._plain, Told()

    def line(row, item, **more):
        if int(item["id"]) in items:
            raise error("Dentist, 5 February")
        return plain(row, item, **more)

    monkeypatch.setattr(scene.notices, "_plain", line)


def logged(scene, kind):
    return [json.loads(row[0]) for row in scene.conn.execute("SELECT data FROM event_log WHERE kind = ?", (kind,))]


def test_a_notice_that_cannot_be_made_keeps_no_other_back(scene, monkeypatch):
    things = [dated(scene, name) for name in ("play", "dentist", "choir")]
    for thing in things:
        effect(scene, filed(scene, "owner"), "added", thing)
    other = dated(scene, "football")
    scene.conn.execute("UPDATE item SET created_by = 'member' WHERE id = ?", (other,))
    effect(scene, filed(scene, "member"), "added", other)
    breaks(scene, monkeypatch, things[1])
    for _ in range(3):
        scene.notices.tick()
    sent = messages(scene)
    assert [chat for chat, _, _ in sent] == [OWNER, MEMBER]
    [own] = [text for _, text, _ in sent if "play" in text]
    assert "choir" in own
    assert not any("dentist" in text for _, text, _ in sent)
    assert "Dentist" not in str(scene.conn.execute("SELECT group_concat(data) FROM event_log").fetchone()[0])
    assert [(row["person"], row["error"]) for row in logged(scene, "notice_set_aside")] == [("owner", "ValueError")]
    assert scene.notices.alerts.raised == [("notice_set_aside", {"error": "ValueError"})]
    assert logged(scene, "notices_failed") == []


def test_one_set_aside_is_told_once_it_can_be(scene, monkeypatch):
    things = [dated(scene, name) for name in ("play", "dentist")]
    for thing in things:
        effect(scene, filed(scene, "owner"), "added", thing)
    with monkeypatch.context() as broken:
        breaks(scene, broken, things[1])
        scene.notices.tick()
    for _ in range(2):
        scene.notices.tick()
    assert ["play" in text for _, text, _ in messages(scene)] == [True, False]
    assert "dentist" in messages(scene)[1][1]


def test_two_things_of_one_filing_and_one_of_them_broken(scene, monkeypatch):
    """Its own words speak of both, so Core's line tells of the one."""
    good, bad = dated(scene, "play"), dated(scene, "dentist")
    filing = filed(scene, "owner", said=None)
    effect(scene, filing, "added", good)
    effect(scene, filing, "added", bad)
    breaks(scene, monkeypatch, bad)
    scene.notices.tick()
    [(_, text, buttons)] = messages(scene)
    assert "play" in text
    assert len(buttons) == 1


def test_whom_a_thing_concerns_cannot_be_told(scene, monkeypatch):
    things = [dated(scene, name) for name in ("play", "dentist", "choir")]
    for thing in things:
        effect(scene, filed(scene, "owner"), "added", thing)
    breaks(scene, monkeypatch)
    reminded = scene.notices._reminded
    monkeypatch.setattr(scene.notices, "_reminded", lambda item: 1 / 0 if item == things[1] else reminded(item))
    for _ in range(2):
        scene.notices.tick()
    [(_, text, _)] = messages(scene)
    assert "play" in text
    assert "choir" in text
    assert len(logged(scene, "notice_set_aside")) == 1


def test_a_database_that_does_not_answer_sets_nothing_aside(scene, monkeypatch):
    """It is not the notice's fault: the whole step waits, as before."""
    import sqlite3

    thing = dated(scene, "play")
    effect(scene, filed(scene, "owner"), "added", thing)
    breaks(scene, monkeypatch, thing, error=sqlite3.OperationalError)
    scene.notices.tick()
    assert logged(scene, "notice_set_aside") == []
    assert len(logged(scene, "notices_failed")) == 1
    assert scene.notices.alerts.raised == []


def test_a_question_is_asked_beside_a_broken_line(scene, monkeypatch):
    bad = dated(scene, "dentist")
    effect(scene, filed(scene, "owner"), "added", bad)
    for name in ("heating", "water"):
        item, row = bill(scene, name)
        question(scene, filed(scene, "owner"), item, row, text=f"Paid: is it {name}?")
    breaks(scene, monkeypatch, bad)
    scene.notices.tick()
    assert [text for _, text, _ in messages(scene)] == ["Paid: is it heating?"]  # one, as always


def test_the_catch_up_goes_without_a_broken_one(scene, monkeypatch):
    things = [dated(scene, name) for name in ("play", "dentist", "choir")]
    for thing in things:
        silent(scene, "added", thing)
    with monkeypatch.context() as broken:
        breaks(scene, broken, things[1])
        for _ in range(3):
            scene.notices.tick()
        [(_, text, _)] = messages(scene)
        assert "play" in text
        assert "choir" in text
        assert len(logged(scene, "notice_set_aside")) == 1
    scene.notices.tick()
    assert "dentist" in messages(scene)[1][1]
    scene.notices.tick()
    assert len(messages(scene)) == 2


def test_documents_that_could_not_be_filed_one_senders_line_broken(scene, monkeypatch):
    failed(scene, "owner", name="a.pdf")
    failed(scene, "member", name="b.pdf")
    breaks(scene, monkeypatch)
    tell = scene.notices._tell_unfiled
    monkeypatch.setattr(
        scene.notices, "_tell_unfiled", lambda sender, *rest: 1 / 0 if sender == "owner" else tell(sender, *rest)
    )
    for _ in range(2):
        scene.notices.tick()
    assert [chat for chat, _, _ in messages(scene)] == [MEMBER]
    assert len(logged(scene, "notice_set_aside")) == 1


def test_no_reminder_waits_for_a_broken_notice_and_the_good_one_goes_first(scene, monkeypatch):
    item, bad = item_of(scene, soon(scene)), dated(scene, "dentist")
    filing = filed(scene, "owner", ended=NOW - 10)
    effect(scene, filing, "added", bad)
    effect(scene, filing, "added", item)
    breaks(scene, monkeypatch, bad)
    assert fire(scene, 121) == 1
    first, second = (text for _, text, _ in messages(scene))
    assert "vet visit" in first
    assert "dentist" not in first
    assert second == "Reminder: vet visit"


def test_things_that_can_be_told_alone_and_not_together_keep_no_other_person_back(scene, monkeypatch):
    for name in ("play", "choir"):
        effect(scene, filed(scene, "owner"), "added", dated(scene, name))
    other = dated(scene, "football")
    scene.conn.execute("UPDATE item SET created_by = 'member' WHERE id = ?", (other,))
    effect(scene, filed(scene, "member"), "added", other)
    breaks(scene, monkeypatch)
    lines = scene.notices._lines
    monkeypatch.setattr(
        scene.notices, "_lines", lambda who, by, rows, *more: 1 / 0 if len(rows) > 1 else lines(who, by, rows, *more)
    )
    for _ in range(2):
        scene.notices.tick()
    assert [chat for chat, _, _ in messages(scene)] == [MEMBER]
    assert [row["which"] for row in logged(scene, "notice_set_aside")] == [[1, 2]]


@pytest.mark.parametrize("where", ["_catchup_text", "_concerned"])
def test_the_catch_up_goes_without_one_broken_elsewhere(scene, monkeypatch, where):
    """In the counts, or in whom it concerns. One that breaks the counts alone has its own line at the next pass."""
    things = [dated(scene, name) for name in ("play", "dentist", "choir", "football")]
    for thing in things:
        silent(scene, "added", thing)
    breaks(scene, monkeypatch)
    works = getattr(scene.notices, where)

    def broken(rows, *more):
        some = rows if isinstance(rows, list) else [rows]
        return 1 / 0 if any(int(row["item_id"]) == things[1] for row in some) else works(rows, *more)

    monkeypatch.setattr(scene.notices, where, broken)
    for _ in range(3):
        scene.notices.tick()
    first, *later = (text for _, text, _ in messages(scene))
    assert "3 dates" in first
    assert ["dentist" in text for text in later] == ([True] if where == "_catchup_text" else [])
    assert [row["which"] for row in logged(scene, "notice_set_aside")] == [[2]]


def test_an_error_after_the_message_went_is_no_broken_notice(scene, monkeypatch):
    for name in ("play", "choir"):
        effect(scene, filed(scene, "owner"), "added", dated(scene, name))
    breaks(scene, monkeypatch)
    log = scene.notices.events.log
    monkeypatch.setattr(
        scene.notices.events, "log", lambda kind, *data: 1 / 0 if kind == "filing_told" else log(kind, *data)
    )
    for _ in range(2):
        scene.notices.tick()
    assert len(messages(scene)) == 1
    assert logged(scene, "notice_set_aside") == []
    assert scene.notices.alerts.raised == []


def test_the_catch_up_that_cannot_be_made_of_things_that_can(scene, monkeypatch):
    """Set aside like a fresh one, not tried for ever as a failing step."""
    for name in ("play", "choir"):
        silent(scene, "added", dated(scene, name))
    breaks(scene, monkeypatch)
    lines = scene.notices._lines
    monkeypatch.setattr(
        scene.notices, "_lines", lambda who, by, rows, *more: 1 / 0 if len(rows) > 1 else lines(who, by, rows, *more)
    )
    for _ in range(2):
        scene.notices.tick()
    assert messages(scene) == []
    assert [row["which"] for row in logged(scene, "notice_set_aside")] == [[1, 2]]
    assert logged(scene, "notices_failed") == []


def test_the_catch_up_of_one_set_aside_counts_its_documents(scene, monkeypatch):
    things = [dated(scene, f"thing {n}") for n in range(7)]
    for thing in things:
        silent(scene, "added", thing)
    with monkeypatch.context() as broken:
        breaks(scene, broken, *things[4:])
        scene.notices.tick()
    scene.clock.now += 60
    scene.notices.tick()
    _, later = (text for _, text, _ in messages(scene))
    assert later.startswith("I went through the old documents: 3.")


def test_a_thing_of_two_effects_and_one_of_them_broken(scene, monkeypatch):
    """It is told whole or not at all."""
    item, row = bill(scene)
    filing = filed(scene, "owner")
    effect(scene, filing, "added", item)
    effect(scene, filing, "period", item, row)
    effect(scene, filed(scene, "owner"), "added", dated(scene, "play"))
    breaks(scene, monkeypatch)
    plain = scene.notices._plain
    monkeypatch.setattr(
        scene.notices, "_plain", lambda row, *a, **k: 1 / 0 if row["kind"] == "period" else plain(row, *a, **k)
    )
    scene.notices.tick()
    [(_, text, _)] = messages(scene)
    assert "play" in text
    assert "heating" not in text
    assert [row["which"] for row in logged(scene, "notice_set_aside")] == [[1, 2]]


# ---- #983: in the same thing is not about the same paper -------------------------------------------------------------
def thing_with(scene, *records, made=NOW - 150, title="flat"):
    thing = matters.new_matter(scene.conn, space_id="shared", title=title, notes="", created_by="owner", now=made)
    for record in records:
        matters.link_record(scene.conn, thing, record, "owner", NOW - 150)
    return thing


def item_in(scene, thing, text="call the plumber", day=date(2027, 1, 20), made=NOW - 100, **more):
    item = matters.new_item(scene.conn, space_id="shared", created_by="member", text=text, on_date=day,
                            rule=Rule("once"), todo=True, kind="task", now=made, source="person")  # fmt: skip
    matters.update_item(scene.conn, item, made, matter_id=thing, **more)
    return item


@pytest.mark.parametrize("old", ["an older thing", "one that holds another paper"])
@pytest.mark.parametrize("day", [date(2027, 1, 20), None])
def test_an_item_of_another_matter_in_the_same_thing_hides_no_failure(scene, old, day):
    """The paper was put with the flat's others; then somebody planned the plumber there."""
    record = failed(scene)
    if old == "an older thing":
        thing = thing_with(scene, record, made=NOW - 90000)
    else:
        store(scene.conn, "lease", "owner", "lease.pdf")
        thing = thing_with(scene, "lease", record)
    item_in(scene, thing, day=day)
    assert scene.notices.unfiled() == 1


def test_an_item_in_a_new_thing_of_what_came_in_one_message_is_the_papers(scene):
    """Two pages of an album, neither read: the person named the day themselves."""
    first, second = failed(scene, at="reading"), failed(scene, at="reading")
    answered(scene, first, at=NOW - 3000)
    scene.conn.execute("INSERT INTO host_message_item(host_message_id, position, evidence_id) "
                       "SELECT host_message_id, 2, ? FROM host_message_item", (second,))  # fmt: skip
    item_in(scene, thing_with(scene, first, second), "pay heating")
    assert scene.notices.unfiled() == 0


@pytest.mark.parametrize("by", ["fact", "text", "end"])
def test_an_item_there_on_a_day_the_paper_names_is_the_papers(scene, by):
    record = failed(scene)
    thing = thing_with(scene, record, made=NOW - 90000)
    item = item_in(scene, thing, "pay heating", date(2027, 1, 10) if by == "end" else date(2027, 1, 20))
    if by == "end":
        scene.conn.execute("UPDATE item SET end_date = '2027-01-20' WHERE id = ?", (item,))
    if by == "text":
        scene.conn.execute(
            "INSERT INTO evidence_text VALUES (?, 1, 'Heating: 20.01.2027', 'model', 1, NULL)", (record,)
        )
    else:
        names_the_20th(scene, record)
    scene.clock.now += 1800  # past the wait for a text nobody looked at
    assert scene.notices.unfiled() == 0


def names_the_20th(scene, record):
    scene.conn.execute(
        "INSERT INTO fact(key, version, space_id, statement, field_kind, field_value, status, source_kind, "
        "source_evidence_id, quote, derived_under_external, created_by, created_at) VALUES "
        "('fact:x', 1, 'shared', 'Heating is due', 'date.due', '2027-01-20', 'extracted', 'record', ?, 'q', 0, "
        "'owner', 1)",
        (record,),
    )


@pytest.mark.parametrize(
    "why",
    ["it was there before", "the date was put right", "another matter", "its day is no day"],
)
def test_that_day_silences_nothing_when(scene, why):
    record = failed(scene)
    thing = thing_with(scene, record, made=NOW - 90000)
    names_the_20th(scene, record)
    if why == "it was there before":
        item_in(scene, thing, "heating", made=NOW - 80000)
    elif why == "another matter":
        item_in(scene, thing, "call the plumber")
    elif why == "its day is no day":
        item = item_in(scene, thing, "heating")
        scene.conn.execute("UPDATE item SET on_date = 'soon' WHERE id = ?", (item,))
    else:
        item_in(scene, thing, "heating")
        scene.conn.execute("UPDATE fact SET superseded_by = id")
    assert scene.notices.unfiled() == 1
