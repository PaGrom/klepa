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
from klepa_core.notices import NO_ACTION, PAY_ACTION, Notices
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


def test_one_question_per_notice_to_the_reminded_person(scene):
    gas, gas_row = bill(scene, "pay gas")
    water, water_row = bill(scene, "pay water")
    first = question(scene, filed(scene, "member", private=True), gas, gas_row, text="Gas, January?")
    second = question(scene, filed(scene, "member", private=True), water, water_row, text="Water, January?")
    scene.notices.send_due()
    [(chat, text, buttons)] = messages(scene)
    assert (chat, text) == (OWNER, "Gas, January?")
    assert buttons == [scene.locale.text("pay_yes_button"), scene.locale.text("pay_no_button")]
    states = dict(scene.conn.execute("SELECT id, state FROM payment_question").fetchall())
    assert states == {first: "asked", second: "pending"}
    scene.clock.now = NOW + 3600
    scene.notices.send_due()
    assert len(messages(scene)) == 1  # the others stay open, never asked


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


# ---- the catch-up's one message (R2.0.4, R2.7) ----
def test_catchup_ends_with_one_message_to_the_owner(scene):
    gas, gas_row = bill(scene, "pay gas")
    water, water_row = bill(scene, "pay water")
    effect(scene, filed(scene, "owner", fresh=False, said="Added the gas bill."), "added", gas, gas_row)
    effect(scene, filed(scene, "member", fresh=False), "closed", water, water_row)
    filed(scene, "owner", fresh=False, state="queued", ended=None)
    assert not scene.notices.catchup_done()  # one still waits
    scene.conn.execute("UPDATE filing SET state = 'done' WHERE state = 'queued'")
    assert scene.notices.catchup_done()
    [(chat, text, buttons)] = messages(scene)
    assert chat == OWNER
    assert buttons == []
    assert text.splitlines() == [scene.locale.text("catchup_header"), "Added the gas bill.",
                                 scene.locale.text("filed_closed").format(text="pay water")]  # fmt: skip
    assert not scene.notices.catchup_done()  # told once
    assert scene.notices.send_due() == 0  # a silent filing is never a fresh notice


def test_catchup_leaves_out_a_members_own_things(scene):
    own, own_row = bill(scene, "pay my phone", space="personal:member", creator="member")
    effect(scene, filed(scene, "member", private=True, fresh=False), "added", own, own_row)
    assert not scene.notices.catchup_done()
    assert messages(scene) == []


def test_catchup_message_is_capped_at_40_lines(scene):
    filing = filed(scene, "owner", fresh=False)
    for n in range(45):
        item, row = bill(scene, f"pay bill {n}")
        effect(scene, filing, "added", item, row)
    scene.notices.catchup_done()
    [(_, text, _)] = messages(scene)
    lines = text.splitlines()
    assert len(lines) == 1 + 40 + 1
    assert lines[-1] == scene.locale.text("filed_more").format(n=5)


def test_catchup_message_names_likely_doubles(scene):
    """I8: things the catch-up touched, by words of letters only (a year is no shared word)."""
    first = None
    for title in ("Electricity bills", "Bills for electricity", "Car insurance 2026", "Tax 2026"):
        made = matters.new_matter(scene.conn, space_id="shared", title=title, notes="", created_by="owner", now=NOW)
        first = first or made
    matters.new_matter(scene.conn, space_id="personal:member", title="Electricity at the cottage", notes="",
                       created_by="member", now=NOW)  # fmt: skip
    item, row = bill(scene)
    matters.update_item(scene.conn, item, NOW, matter_id=first)
    effect(scene, filed(scene, "owner", fresh=False), "added", item, row)
    scene.notices.catchup_done()
    [(_, text, _)] = messages(scene)
    pairs = scene.locale.text("catchup_doubles").format(pairs="Electricity bills / Bills for electricity")
    assert text.splitlines()[-1] == pairs


def test_a_catchup_that_changed_nothing_says_nothing(scene):
    filed(scene, "owner", fresh=False)
    assert not scene.notices.catchup_done()
    assert messages(scene) == []


def test_catchup_doubles_are_capped_and_only_of_things_it_touched(scene):
    """I8: an untouched pair is left out; at most five pairs, then "and N more"."""
    matters.new_matter(scene.conn, space_id="shared", title="Garden fence", notes="", created_by="owner", now=NOW)
    matters.new_matter(scene.conn, space_id="shared", title="Fence repair", notes="", created_by="owner", now=NOW)
    filing = filed(scene, "owner", fresh=False)
    for n in range(4):
        one = matters.new_matter(scene.conn, space_id="shared", title=f"Water bill {n}", notes="", created_by="owner",
                                 now=NOW)  # fmt: skip
        item, row = bill(scene, f"pay water {n}")
        matters.update_item(scene.conn, item, NOW, matter_id=one)
        effect(scene, filing, "added", item, row)
    scene.notices.catchup_done()
    [(_, text, _)] = messages(scene)
    last = text.splitlines()[-1]
    assert "Fence" not in last
    assert last.count(" / ") == 5
    assert last.endswith(scene.locale.text("filed_more").format(n=1))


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


def test_a_long_catchup_message_keeps_whole_lines_under_the_limit(scene):
    """Re-review: lines are kept whole; the ones left out are counted in "and N more"."""
    for n in range(30):
        item, row = bill(scene, f"pay bill {n}")
        effect(scene, filed(scene, "owner", fresh=False, said=f"{n:02d} " + "x" * 250), "added", item, row)
    scene.notices.catchup_done()
    [(_, text, _)] = messages(scene)
    assert len(text) <= 4000
    lines = text.splitlines()
    shown = [line for line in lines if line.endswith("x" * 250)]
    assert lines[-1] == scene.locale.text("filed_more").format(n=30 - len(shown))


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
            "VALUES ('shared', 'flat', 'open', 'owner', 1, 1)").lastrowid  # fmt: skip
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
