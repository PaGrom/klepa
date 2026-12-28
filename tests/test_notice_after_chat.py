"""#867: what a filing did is not told to a person who has dealt with the thing in the chat since, and a notice that
does go speaks of the thing as it is now. Its "Not needed" takes no reminder the person set in the chat."""

import json
from types import SimpleNamespace

import pytest

from helpers import MEMBER, OWNER, reader_of
from klepa_core.events import EventLog
from klepa_core.host.tools import ToolRefused
from klepa_core.notices import EFFECT_SECONDS, NO_ACTION, Notices
from test_filing_turn import filing_run
from test_memory_tools import call, turn
from test_plan_tools import box, mem  # noqa: F401  (fixtures)
from test_tools import NOW, store

SAID = "I saved the ticket and added the concert, I will remind you the evening before."
CONCERT = {"text": "Concert at the hall", "date": "2027-01-20", "time": "19:00", "todo": False, "kind": "event"}
EVENING = {"remind": [{"days_before": 1, "part": "evening"}]}
TWO = {"remind": [{"days_before": 1, "time": "10:00"}, {"time": "16:00"}]}


@pytest.fixture
def chat(box, core_db):  # noqa: F811
    tools = box[0]
    tools.readers = {reader_of(space): space for space in ("shared", "personal:owner", "personal:member")}
    clock = SimpleNamespace(now=NOW)
    tools.clock = tools.reminders.clock = lambda: clock.now
    notices = Notices(
        tools.conn, tools.outbox, core_db[0].locale, tools.reminders.members, tools.reminders, EventLog(tools.conn),
        clock=lambda: clock.now,
    )  # fmt: skip
    return SimpleNamespace(box=box, conn=tools.conn, notices=notices, clock=clock, n=0, reminders=tools.reminders)


def filing(chat, *plans, said=SAID, sender="owner"):
    """A document of the sender's, filed at this moment."""
    chat.n += 1
    record, run = f"r{chat.n}", f"job-{chat.n}"
    store(chat.conn, record, sender, f"{record}.pdf")
    extraction = filing_run(chat.conn, record, run_id=run)
    chat.conn.execute("UPDATE filing SET started_at = ? WHERE extraction_id = ?", (chat.clock.now, extraction))
    ids = [call(chat.box, "plan", plan, run_id=run)["id"] for plan in plans]
    if said and plans:
        call(chat.box, "say_filed", {"line": said}, run_id=run)
    chat.clock.now += 1
    chat.conn.execute(
        "UPDATE filing SET state = 'done', ended_at = ? WHERE extraction_id = ?", (chat.clock.now, extraction)
    )
    return ids


def says(chat, words, *calls, who=OWNER):
    """A turn of theirs, seven seconds later."""
    chat.n += 1
    chat.clock.now += 7
    run = f"run-{chat.n}"
    turn(chat.box, who, run, words, 100 + chat.n)
    chat.conn.execute("UPDATE host_run SET expires_at = ? WHERE run_id = ?", (chat.clock.now + 600, run))
    return [call(chat.box, tool, params, run_id=run) for tool, params in calls]


def told(chat, after=200):
    """The notices that go once the filings have settled: chat, text, buttons."""
    chat.clock.now += after
    chat.notices.send_due()
    out = []
    for row in chat.conn.execute(
        "SELECT chat_id, payload FROM outbound WHERE idempotency_key LIKE 'filed:%' ORDER BY id"
    ):
        payload = json.loads(row["payload"])
        keyboard = (payload.get("reply_markup") or {}).get("inline_keyboard") or []
        out.append((row["chat_id"], payload["text"], [one["text"] for line in keyboard for one in line]))
    return out


def active(chat):
    return [row[0] for row in chat.conn.execute("SELECT at_time FROM reminder WHERE state = 'active' ORDER BY id")]


def press(chat, who):
    chat.conn.execute("UPDATE outbound SET state = 'CONFIRMED', telegram_message_id = id")
    button = chat.conn.execute(
        "SELECT * FROM button_action WHERE chat_id = ? AND action LIKE ? AND used_at IS NULL", (who, f"{NO_ACTION}%")
    ).fetchone()
    return chat.notices.no_pressed(button, "owner" if who == OWNER else "member")


# ---- (1) dealt with in the chat ----------------------------------------------------------------------------------
def test_as_it_was(chat):
    [concert] = filing(chat, CONCERT | EVENING)
    says(chat, "remind me the day before at 10 and at 16", ("plan", {"id": concert} | TWO))
    four = {"remind": [*TWO["remind"], {"time": "12:00"}, {"time": "18:00"}]}
    says(chat, "and at 12 and at 18", ("plan", {"id": concert} | four))
    filing(chat)  # the other ticket adds nothing
    assert told(chat) == []
    assert told(chat, 3600) == []
    assert len(active(chat)) == 4


def test_who_says_nothing_of_it_hears_as_before(chat):
    filing(chat, CONCERT | EVENING)
    says(chat, "remind me to call the bank", ("matters", {}),
         ("plan", {"text": "call the bank", "date": "2027-01-16"}))  # fmt: skip
    assert told(chat) == [(OWNER, SAID, ["Not needed — Concert at the hall"])]


@pytest.mark.parametrize(
    ("tool", "params"),
    [
        ("plan", {"time": "20:00"}), ("done", {}), ("drop", {}),
        ("plan", {"remind": []}),
    ],
)  # fmt: skip
def test_changed_ticked_or_dropped(chat, tool, params):
    [concert] = filing(chat, CONCERT | EVENING)
    says(chat, "about the concert", (tool, {"id": concert} | params))
    assert told(chat) == []


def test_a_change_that_only_asks_about_the_night_is_none_yet(chat):
    [concert] = filing(chat, CONCERT | EVENING)
    [answer] = says(chat, "and at 5", ("plan", {"id": concert, "remind": [{"time": "05:00"}]}))
    assert answer["status"] == "not_set"
    assert len(told(chat)) == 1


@pytest.mark.parametrize(("words", "count"), [("when is the concert?", 0), ("what is on this week?", 1)])
def test_shown_in_answer_to_words_about_it(chat, words, count):
    filing(chat, CONCERT | EVENING)
    says(chat, words, ("matters", {}))
    assert len(told(chat)) == count


def test_asked_for_again_and_there_already(chat):
    filing(chat, CONCERT | EVENING)
    [answer] = says(chat, "add the concert on the 20th", ("plan", CONCERT | EVENING))
    assert answer["status"] == "already there"
    assert told(chat) == []


def test_seen_by_the_turn_that_answers_a_document_is_not_yet_told(chat):
    filing(chat, CONCERT | EVENING)
    says(chat, "the concert")
    run, message = chat.conn.execute("SELECT run_id, host_message_id FROM host_run ORDER BY rowid DESC").fetchone()
    chat.conn.execute(
        "INSERT INTO host_message_item(host_message_id, position, evidence_id) VALUES (?, 0, 'r1')", (message,)
    )
    call(chat.box, "matters", {}, run_id=run)
    assert len(told(chat)) == 1


def test_somebody_else_it_reminds_still_hears_and_as_it_is_now(chat):
    [concert] = filing(chat, CONCERT | EVENING)
    both = {"time": "18:30", "remind": [{"days_before": 1, "time": "10:00", "for": "both"}, {"time": "16:00"}]}
    says(chat, "remind us both", ("plan", {"id": concert} | both))
    [(who, text, buttons)] = told(chat)
    assert who == MEMBER
    assert "evening before" not in text
    assert "20.01 18:30" in text
    assert "19.01 10:00" in text
    assert buttons == ["Not needed — Concert at the hall"]


def test_a_members_turn_is_not_the_senders(chat):
    [concert] = filing(chat, CONCERT | {"remind": [{"days_before": 1, "part": "evening", "for": "both"}]})
    says(chat, "make it at 20", ("plan", {"id": concert, "time": "20:00"}), who=MEMBER)
    [(who, text, _)] = told(chat)
    assert who == OWNER
    assert "evening before" not in text
    assert "20.01 20:00" in text


def test_the_first_reminder_brings_no_notice_after_it(chat):
    [concert] = filing(chat, CONCERT | {"date": "2027-01-15"} | {"remind": [{"part": "evening"}]})
    says(chat, "remind me at 9:02", ("plan", {"id": concert, "remind": [{"time": "09:02"}]}))
    chat.clock.now = NOW + 125
    assert chat.reminders.fire_due() == 1
    assert told(chat) == []


def test_a_payment_marked_is_told_though_the_bills_text_changed(chat):
    """The change says nothing of the payment."""
    bill = {"text": "pay heating", "date": "2027-01-20", "repeat": {"kind": "monthly", "day": 20}, "kind": "due",
            "nudge": True}  # fmt: skip
    [heating] = filing(chat, bill)
    says(chat, "call it warm water", ("plan", {"id": heating, "text": "pay warm water"}))
    chat.n += 1
    store(chat.conn, "paid", "owner", "receipt.pdf")
    extraction = filing_run(chat.conn, "paid", run_id="job-paid")
    call(chat.box, "done", {"id": heating, "date": "2027-01-20"}, run_id="job-paid")
    chat.clock.now += 1
    chat.conn.execute(
        "UPDATE filing SET state = 'done', ended_at = ? WHERE extraction_id = ?", (chat.clock.now, extraction)
    )
    says(chat, "call it heating again", ("plan", {"id": heating, "text": "pay heating"}))
    assert [text for _, text, _ in told(chat)] == ["Marked paid: pay heating"]


def test_a_thing_made_private_since_shows_nothing_of_itself(chat):
    """Nor that it was added (#788)."""
    filing(chat, CONCERT | EVENING)
    chat.conn.execute("UPDATE item SET created_by = 'member', updated_at = ?", (NOW + 50,))
    chat.conn.execute("UPDATE reminder SET recipients = '[\"member\"]', created_by = 'member'")
    texts = {who: text for who, text, _ in told(chat)}
    assert OWNER not in texts
    assert "20.01 19:00" in texts[MEMBER]


# ---- (2), (3) what is left of a notice -----------------------------------------------------------------------------
def test_of_several_things_only_the_others_are_told(chat):
    [concert, _] = filing(chat, CONCERT | EVENING, {"text": "Parking", "date": "2027-01-20", "todo": False})
    says(chat, "remind me at 16", ("plan", {"id": concert, "remind": [{"time": "16:00"}]}))
    assert told(chat) == [(OWNER, "Added: Parking", ["Not needed — Parking"])]


def test_a_later_filing_of_the_same_thing_makes_the_line_old_too(chat):
    [concert] = filing(chat, CONCERT | EVENING)
    chat.clock.now += 5
    store(chat.conn, "second", "owner", "second.pdf")
    extraction = filing_run(chat.conn, "second", run_id="job-second")
    call(chat.box, "plan", {"id": concert, "date": "2027-01-21"}, run_id="job-second")
    chat.conn.execute(
        "UPDATE filing SET state = 'done', ended_at = ? WHERE extraction_id = ?", (chat.clock.now, extraction)
    )
    [(_, text, _)] = told(chat)
    assert SAID not in text
    assert "21.01 19:00" in text


# ---- (4) "Not needed" ----------------------------------------------------------------------------------------------
def test_not_needed_leaves_what_was_set_in_the_chat(chat):
    [concert] = filing(chat, CONCERT | EVENING)
    assert len(told(chat)) == 1
    kept = {"remind": [*EVENING["remind"], {"time": "16:00"}]}
    says(chat, "and on the day at 16", ("plan", {"id": concert} | kept))
    assert press(chat, OWNER)
    assert chat.conn.execute("SELECT state FROM item").fetchone()[0] == "open"
    assert active(chat) == ["16:00"]
    [(text,)] = chat.conn.execute(
        "SELECT json_extract(payload, '$.text') FROM outbound WHERE idempotency_key LIKE 'filed_kept:%'"
    ).fetchall()
    assert "Concert at the hall" in text
    assert "on 20 January" in text


def test_not_needed_of_the_other_one_too(chat):
    [concert] = filing(chat, CONCERT | EVENING)
    says(chat, "remind us at 16", ("plan", {"id": concert, "remind": [{"time": "16:00", "for": "both"}]}))
    assert [who for who, _, _ in told(chat)] == [MEMBER]
    press(chat, MEMBER)
    assert active(chat) == ["16:00"]


def test_not_needed_of_a_thing_a_later_filing_named_anew_drops_it(chat):
    """Its reminders lost their run then, and are the filing's all the same."""
    [concert] = filing(chat, CONCERT | EVENING)
    chat.clock.now += 5
    store(chat.conn, "second", "owner", "second.pdf")
    filing_run(chat.conn, "second", run_id="job-second")
    call(chat.box, "plan", {"id": concert, "text": "Concert, two seats"}, run_id="job-second")
    chat.conn.execute("UPDATE filing SET state = 'done', ended_at = ?", (chat.clock.now,))
    assert len(told(chat)) == 1
    press(chat, OWNER)
    assert chat.conn.execute("SELECT state FROM item").fetchone()[0] == "cancelled"
    assert active(chat) == []


def test_an_old_effect_costs_nothing(chat):
    [concert] = filing(chat, CONCERT | EVENING)
    chat.clock.now += EFFECT_SECONDS + 1
    says(chat, "drop the concert", ("drop", {"id": concert}))
    assert chat.conn.execute("SELECT COUNT(*) FROM filing_notice").fetchone()[0] == 0


# ---- the review ----------------------------------------------------------------------------------------------------
def failed(chat):
    """The last turn's answer never came to the person."""
    chat.conn.execute(
        "UPDATE host_run SET ended_at = ?, succeeded = 0 WHERE run_id = ?", (chat.clock.now, f"run-{chat.n}")
    )


def test_a_turn_whose_answer_never_came_told_nothing(chat):
    [concert] = filing(chat, CONCERT | EVENING)
    says(chat, "move everything of the 20th to the 21st", ("plan", {"id": concert, "date": "2027-01-21"}))
    failed(chat)
    [(_, text, _)] = told(chat)
    assert "21.01 19:00" in text
    assert len(told(chat, 3600)) == 1


def test_the_next_turn_that_answers_tells(chat):
    [concert] = filing(chat, CONCERT | EVENING)
    says(chat, "make it at 20", ("plan", {"id": concert, "time": "20:00"}))
    failed(chat)
    says(chat, "well?", ("plan", {"id": concert, "time": "20:30"}))
    assert told(chat) == []


def test_a_bill_dropped_by_another_after_a_failed_turn_waits_for_no_notice(chat):
    """`Reminders._untold` counts as the notices do."""
    [concert] = filing(chat, CONCERT | EVENING)
    item = int(concert[1:])
    assert chat.reminders._untold(item, "owner")
    says(chat, "make it at 20", ("plan", {"id": concert, "time": "20:00"}))
    dealt = chat.reminders._untold(item, "owner")
    failed(chat)
    assert not dealt
    assert chat.reminders._untold(item, "owner")


HEATING = {"text": "pay heating", "date": "2027-01-20", "repeat": {"kind": "monthly", "day": 20}, "kind": "due",
           "nudge": True}  # fmt: skip


@pytest.mark.parametrize(("month", "count"), [({"date": "2027-01-20"}, 1), ({"row": "p2"}, 0)])
def test_a_month_marked_paid_says_nothing_of_another(chat, month, count):
    [heating] = says(chat, "remind me of the heating", ("plan", {k: v for k, v in HEATING.items() if k != "nudge"}))
    february = {"id": heating["id"], "period": {"due_on": "2027-02-20", "label": "February"}}
    filing(chat, february, said=None)
    says(chat, "I paid the heating", ("done", {"id": heating["id"]} | month))
    assert len(told(chat)) == count


def running(chat, *plans):
    """A filing that has not ended: its extraction, its run and its first thing."""
    chat.n += 1
    record, run = f"r{chat.n}", f"job-{chat.n}"
    store(chat.conn, record, "owner", f"{record}.pdf")
    extraction = filing_run(chat.conn, record, run_id=run)
    chat.conn.execute("UPDATE filing SET started_at = ? WHERE extraction_id = ?", (chat.clock.now, extraction))
    chat.conn.execute("UPDATE host_run SET expires_at = ? WHERE run_id = ?", (chat.clock.now + 600, run))
    return extraction, run, [call(chat.box, "plan", plan, run_id=run)["id"] for plan in plans]


def ends(chat, extraction, run, line=SAID):
    call(chat.box, "say_filed", {"line": line}, run_id=run)
    chat.clock.now += 1
    chat.conn.execute(
        "UPDATE filing SET state = 'done', ended_at = ? WHERE extraction_id = ?", (chat.clock.now, extraction)
    )


def test_dealt_with_while_the_filing_still_ran(chat):
    """As it was: seven seconds after its line, the filing had not ended."""
    extraction, run, [concert] = running(chat, CONCERT | EVENING)
    says(chat, "remind me at 16", ("plan", {"id": concert, "remind": [{"time": "16:00"}]}))
    ends(chat, extraction, run)
    assert told(chat) == []


def test_what_the_filing_did_after_the_chat_is_told(chat):
    extraction, run, [concert] = running(chat, CONCERT | {"remind": []})
    says(chat, "what is with the concert?", ("matters", {}))
    chat.clock.now += 5
    call(chat.box, "plan", {"id": concert, "date": "2027-01-25"} | EVENING, run_id=run)
    ends(chat, extraction, run, "The concert is on the 25th.")
    assert [text for _, text, _ in told(chat)] == ["The concert is on the 25th."]


def test_what_a_later_filing_did_after_the_chat_is_told(chat):
    [concert] = filing(chat, CONCERT | EVENING)
    says(chat, "and at 16", ("plan", {"id": concert, "remind": [{"time": "16:00"}]}))
    chat.clock.now += 5
    extraction, run, _ = running(chat, {"id": concert, "date": "2027-01-21", "time": "20:30"})
    ends(chat, extraction, run)
    [(_, text, buttons)] = told(chat)
    assert "is now on 21 January at 20:30" in text
    assert buttons == []  # they know the thing itself


def test_a_later_filing_that_changes_nothing_brings_no_notice(chat):
    [concert] = filing(chat, CONCERT | EVENING)
    says(chat, "make it at 20", ("plan", {"id": concert, "time": "20:00"}))
    chat.clock.now += 5
    extraction, run, _ = running(chat, {"id": concert, "time": "20:00"}, {"id": concert, "text": "Concert, a seat"})
    with pytest.raises(ToolRefused, match="nobody is told"):
        ends(chat, extraction, run)
    chat.conn.execute(
        "UPDATE filing SET state = 'done', ended_at = ? WHERE extraction_id = ?", (chat.clock.now, extraction)
    )
    assert told(chat) == []


def test_a_filing_that_touches_its_thing_twice_keeps_its_line(chat):
    extraction, run, [concert] = running(chat, CONCERT | EVENING)
    chat.clock.now += 2
    matter = call(chat.box, "matter", {"title": "Evenings out"}, run_id=run)["id"]
    call(chat.box, "plan", {"id": concert, "matter": matter}, run_id=run)
    ends(chat, extraction, run)
    assert [text for _, text, _ in told(chat)] == [SAID]


def test_a_members_change_while_the_filing_ran_makes_its_line_old(chat):
    extraction, run, [concert] = running(chat, CONCERT | {"remind": [{"days_before": 1, "part": "evening",
                                                                       "for": "both"}]})  # fmt: skip
    says(chat, "make it at 20", ("plan", {"id": concert, "time": "20:00"}), who=MEMBER)
    ends(chat, extraction, run)
    [(who, text, _)] = told(chat)
    assert (who, "20.01 20:00" in text) == (OWNER, True)


@pytest.mark.parametrize(
    ("thing", "words", "count"),
    [
        ("Shopping for the party", "show me my list", 1), ("Telekom invoice", "tell me the plan", 1),
        ("Party at noon", "when is the party?", 0), ("Concert at the hall", "which concerts are there?", 0),
    ],
)  # fmt: skip
def test_a_short_word_matches_whole(chat, thing, words, count):
    filing(chat, CONCERT | {"text": thing} | EVENING)
    says(chat, words, ("matters", {}))
    assert len(told(chat)) == count
