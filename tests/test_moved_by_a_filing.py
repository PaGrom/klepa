"""#874: a document that moves a thing, or changes when it reminds, is told to whom it concerns, once, with the thing as
it is now (design of 2026-12-24, schema 57)."""

import dataclasses
import json
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from helpers import MEMBER, OWNER
from klepa_core import periods
from klepa_core.host.tools import ToolRefused
from test_filing_turn import filing_run
from test_memory_tools import call
from test_notice_after_chat import CONCERT, EVENING, SAID, chat, says, told  # noqa: F401  (fixture)
from test_plan_tools import box, mem  # noqa: F401  (fixtures)
from test_tools import store

VISIT = {"text": "Dentist", "date": "2027-02-03", "time": "10:00", "todo": False, "kind": "event"}
MOVED = "Moved, by a new document: “Dentist” is now on 5 February at 10:00."


def there(chat, who=OWNER, **more):  # noqa: F811
    """A visit a person asked to be reminded of, some time ago."""
    [answer] = says(chat, "remind me of the dentist the evening before", ("plan", VISIT | EVENING | more), who=who)
    chat.conn.execute("UPDATE host_run SET ended_at = ?, succeeded = 1", (chat.clock.now,))
    chat.clock.now += 1000
    return answer["id"]


def other(who):
    return {"remind": [{"days_before": 1, "part": "evening", "for": who}]}


def starts(chat, sender="owner", *, fresh=True, private=False):  # noqa: F811
    """A document of the sender's whose filing runs."""
    chat.n += 1
    record, run = f"r{chat.n}", f"job-{chat.n}"
    store(chat.conn, record, sender, f"{record}.pdf", private=private)
    extraction = filing_run(chat.conn, record, run_id=run, fresh=fresh)
    chat.conn.execute("UPDATE filing SET started_at = ? WHERE extraction_id = ?", (chat.clock.now, extraction))
    chat.conn.execute("UPDATE host_run SET expires_at = ? WHERE run_id = ?", (chat.clock.now + 90000, run))
    return extraction, run


def ends(chat, extraction, run, said=None):  # noqa: F811
    if said:
        call(chat.box, "say_filed", {"line": said}, run_id=run)
    chat.clock.now += 1
    chat.conn.execute(
        "UPDATE filing SET state = 'done', ended_at = ? WHERE extraction_id = ?", (chat.clock.now, extraction)
    )


def filing(chat, *plans, said=SAID, **of):  # noqa: F811
    extraction, run = starts(chat, **of)
    ids = [call(chat.box, "plan", plan, run_id=run)["id"] for plan in plans]
    ends(chat, extraction, run, said)
    return ids


def texts(chat, after=200):  # noqa: F811
    return [(who, text) for who, text, _ in told(chat, after)]


def everything(chat):  # noqa: F811
    """All that was sent, by any way."""
    return [(row[0], json.loads(row[1])["text"]) for row in chat.conn.execute("SELECT chat_id, payload FROM outbound")]


def at(chat, *moment):  # noqa: F811
    chat.clock.now = datetime(*moment, tzinfo=ZoneInfo("Europe/Berlin")).timestamp()


# ---- told, in Core's words -----------------------------------------------------------------------------------------
def test_another_day(chat):  # noqa: F811
    visit = there(chat)
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None)
    assert told(chat) == [(OWNER, f"{MOVED} I will remind you on 4 February at 19:00.", [])]
    assert len(told(chat, 3600)) == 1


def test_another_hour(chat):  # noqa: F811
    visit = there(chat)
    filing(chat, {"id": visit, "time": "11:30"}, said=None)
    [(who, text)] = texts(chat)
    assert (who, text.split(". ")[0]) == (OWNER, "Moved, by a new document: “Dentist” is now on 3 February at 11:30")


def test_other_reminders_alone(chat):  # noqa: F811
    visit = there(chat)
    filing(chat, {"id": visit, "remind": [{"days_before": 2, "part": "evening"}]}, said=None)
    line = (
        "New reminders, by a new document: “Dentist”, on 3 February at 10:00. I will remind you on 1 February at 19:00."
    )
    assert texts(chat) == [(OWNER, line)]


def test_how_often_it_comes_again_alone(chat):  # noqa: F811
    task = there(chat, todo=True, kind="due")
    filing(chat, {"id": task, "todo": False}, said=None)
    [(_, text)] = texts(chat)
    assert text.startswith("New reminders, by a new document: “Dentist”")


def test_none_of_its_reminders_left(chat):  # noqa: F811
    visit = there(chat)
    filing(chat, {"id": visit, "remind": []}, said=None)
    [(_, text)] = texts(chat)
    assert text.endswith("There are no more reminders of it.")


def test_another_text_alone_is_no_move(chat):  # noqa: F811
    visit = there(chat)
    filing(chat, {"id": visit, "text": "Dentist, room 4"}, said=None)
    assert chat.conn.execute("SELECT COUNT(*) FROM filing_effect").fetchone()[0] == 0
    assert texts(chat) == []


def test_a_span_that_ends_later(chat):  # noqa: F811
    [made] = says(chat, "a trip", ("plan", {k: v for k, v in VISIT.items() if k != "time"}
                                   | {"until": "2027-02-06"} | EVENING))  # fmt: skip
    filing(chat, {"id": made["id"], "until": "2027-02-08"}, said=None)
    [(_, text)] = texts(chat)
    assert "is now from 3 to 8 February. I will remind you" in text


# ---- to whom -------------------------------------------------------------------------------------------------------
def test_the_next_time_of_one_that_comes_every_hour(chat):  # noqa: F811
    task = there(chat, todo=True, kind="due", date="2027-01-15", time="10:00", remind=[{}])
    chat.clock.now = chat.conn.execute("SELECT next_due FROM reminder").fetchone()[0] + 1
    assert chat.reminders.fire_due() == 1
    filing(chat, {"id": task, "until": "2027-01-16"}, said=None)
    [(_, text)] = texts(chat)
    assert "is now from 15 January at 10:00 to 16 January. I will remind you today at 11:00" in text


def test_whom_it_reminds_is_told_too(chat):  # noqa: F811
    visit = there(chat, **other("member"))
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None)
    said = dict(texts(chat))
    assert said[MEMBER] == f"{MOVED} I will remind you on 4 February at 19:00."
    assert said[OWNER] == f"{MOVED} Member will get a reminder on 4 February at 19:00."


def test_a_members_document_tells_the_one_it_reminds(chat):  # noqa: F811
    visit = there(chat, **other("both"))
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None, sender="member")
    assert dict(texts(chat))[OWNER] == f"{MOVED} I will remind you on 4 February at 19:00."


def test_the_other_one_waits_out_the_night(chat):  # noqa: F811
    visit = there(chat, **other("both"))
    at(chat, 2027, 1, 15, 23, 30)
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None)
    assert [who for who, _ in texts(chat)] == [OWNER]
    at(chat, 2027, 1, 16, 8, 5)
    assert [who for who, _ in texts(chat, 0)] == [OWNER, MEMBER]


def test_who_is_reminded_as_before_hears_nothing_of_the_others(chat):  # noqa: F811
    visit = there(chat, remind=[{"days_before": 1, "part": "evening", "for": "member"}, {"days_before": 2}])
    extraction, run = starts(chat)
    keep = {"days_before": 1, "part": "evening", "for": "member"}
    call(chat.box, "plan", {"id": visit, "remind": [keep, {"days_before": 3}]}, run_id=run)
    ends(chat, extraction, run)
    assert [who for who, _ in texts(chat)] == [OWNER]


def test_nor_of_what_a_person_moved_later(chat):  # noqa: F811
    """The document changed the owner's reminder; that the owner then moved the thing is no document's doing."""
    keep = {"days_before": 1, "part": "evening", "for": "member"}
    visit = there(chat, remind=[keep, {"days_before": 2}])
    filing(chat, {"id": visit, "remind": [keep, {"days_before": 3}]}, said=None)
    says(chat, "the dentist is on the 6th", ("plan", {"id": visit, "date": "2027-02-06"}))
    assert texts(chat) == []


def test_the_sender_hears_whom_else_it_reminds_otherwise(chat):  # noqa: F811
    visit = there(chat, **other("member"))
    filing(chat, {"id": visit, "remind": [{"days_before": 2, "part": "evening", "for": "member"}]}, said=None)
    got = dict(texts(chat))
    assert got[OWNER].endswith("Member will get a reminder on 1 February at 19:00.")
    assert got[MEMBER].endswith("I will remind you on 1 February at 19:00.")


def test_the_sender_hears_of_several_it_reminds(chat):  # noqa: F811
    visit = there(chat, **other("member"))
    members = chat.reminders.members
    third = dataclasses.replace(members["member"], person_id="third", name="Third")
    chat.reminders.members = members | {"third": third}
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None)
    chat.conn.execute('UPDATE reminder SET recipients = \'["member", "third"]\'')
    said = dict(texts(chat))
    assert said[OWNER] == f"{MOVED} Member and Third will get reminders on 4 February at 19:00."


def test_a_thing_that_reminds_nobody_is_told_to_who_made_it(chat):  # noqa: F811
    [matter] = says(chat, "a thing for all", ("matter", {"title": "Health"}))
    visit = there(chat, remind=[], matter=matter["id"])
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None, sender="member")
    assert sorted(texts(chat)) == [(OWNER, MOVED), (MEMBER, MOVED)]


def test_one_added_in_the_chat_later_is_not_told_of_a_move(chat):  # noqa: F811
    visit = there(chat)
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None)
    texts(chat)
    says(chat, "remind us both", ("plan", {"id": visit} | other("both")))
    assert [who for who, _ in texts(chat)] == [OWNER]


def test_a_reminder_taken_off_is_told_once_and_by_the_notice(chat):  # noqa: F811
    visit = there(chat, MEMBER, **other("both"))
    at(chat, 2027, 1, 15, 23, 30)
    before = len(everything(chat))
    filing(chat, {"id": visit, "remind": []}, said=None)
    texts(chat)
    assert [who for who, _ in everything(chat)[before:]] == [OWNER]
    at(chat, 2027, 1, 16, 8, 5)
    texts(chat, 0)
    to_member = [text for who, text in everything(chat)[before:] if who == MEMBER]
    assert len(to_member) == 1
    assert to_member[0].endswith("There are no more reminders of it.")


def test_made_the_senders_own_under_another_name(chat):  # noqa: F811
    """The other one loses the reminder and the sight of it: that alone is told, by the name they knew."""
    visit = there(chat, **other("both"))
    extraction, run = starts(chat, private=True)
    own = call(chat.box, "matter", {"title": "Health"}, run_id=run)["id"]
    call(chat.box, "plan", {"id": visit, "matter": own, "remind": [{}]}, run_id=run)
    ends(chat, extraction, run)
    says(chat, "call it as it is", ("plan", {"id": visit, "text": "Clinic, results of the test"}))
    said = [text for who, text in texts(chat) if who == MEMBER]
    assert said == ["By a new document, you will get no more reminders: “Dentist”."]


def test_who_may_not_see_it_hears_nothing(chat):  # noqa: F811
    """#788, of an added thing as well."""
    [concert] = filing(chat, CONCERT | {"remind": [{"days_before": 1, "part": "evening", "for": "both"}]}, said=None)
    chat.conn.execute("UPDATE item SET created_by = 'member'")
    chat.conn.execute("UPDATE reminder SET recipients = '[\"member\"]', created_by = 'member'")
    assert concert
    assert [who for who, _ in texts(chat)] == [MEMBER]


def test_who_never_saw_it_hears_nothing_when_it_reminds_them_no_more(chat):  # noqa: F811
    """A thing of the owner's own that reminded the other one too."""
    visit = there(chat, **other("both"))
    own = says(chat, "it is my own", ("matter", {"title": "Health", "private": True}))[0]["id"]
    chat.conn.execute("UPDATE item SET matter_id = ?", (int(own[1:]),))
    filing(chat, {"id": visit, "remind": [{"days_before": 2}]}, said=None)
    assert [who for who, _ in texts(chat)] == [OWNER]


def test_nor_who_saw_it_and_was_not_reminded(chat):  # noqa: F811
    [matter] = says(chat, "a thing for all", ("matter", {"title": "Evenings out"}))
    visit = there(chat, matter=matter["id"])
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None, sender="member")
    chat.conn.execute("UPDATE item SET matter_id = NULL")
    assert [who for who, _ in texts(chat)] == [OWNER]


def test_nor_who_is_reminded_of_it_still(chat):  # noqa: F811
    """ "You will get no more reminders" would be wrong."""
    visit = there(chat, **other("both"))
    own = says(chat, "it is my own", ("matter", {"title": "Health", "private": True}))[0]["id"]
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None)
    chat.conn.execute("UPDATE item SET matter_id = ?", (int(own[1:]),))
    assert [who for who, _ in texts(chat)] == [OWNER]


def not_the_owners(chat, which="1"):  # noqa: F811
    chat.conn.execute(f"UPDATE item SET created_by = 'member', nudge = 0 WHERE {which}")
    chat.conn.execute(
        "UPDATE reminder SET recipients = '[\"member\"]', created_by = 'member' "
        f"WHERE item_id IN (SELECT id FROM item WHERE {which})"
    )


@pytest.mark.parametrize("seen", [True, False])
def test_nor_that_something_was_closed(chat, seen):  # noqa: F811
    task = there(chat, todo=True, kind="due", **other("both"))
    extraction, run = starts(chat)
    call(chat.box, "done", {"id": task, "date": VISIT["date"]}, run_id=run)
    ends(chat, extraction, run)
    if not seen:
        not_the_owners(chat)
    assert [who for who, _ in texts(chat) if who == OWNER] == [OWNER] * seen


def test_nor_in_the_owners_catch_up(chat):  # noqa: F811
    """Neither in its lines nor in its counts."""
    for n in range(4):
        filing(chat, CONCERT | EVENING | {"text": f"Concert {n}", "date": f"2027-02-{n + 10}"}, said=None, fresh=False)
    not_the_owners(chat, "id = 1")
    assert chat.notices.catchup_done()
    [(who, text)] = everything(chat)
    assert who == OWNER
    assert "3 dates" in text


def test_nor_a_catch_up_of_nothing_else(chat):  # noqa: F811
    filing(chat, CONCERT | EVENING, said=None, fresh=False)
    not_the_owners(chat)
    assert not chat.notices.catchup_done()
    assert everything(chat) == []


# ---- once ----------------------------------------------------------------------------------------------------------
def test_one_that_still_comes_again_is_a_reminder_too(chat):  # noqa: F811
    """It came, nobody ticked it, and the document takes it off before its next time."""
    task = there(chat, todo=True, kind="due", date="2027-01-15", time="10:00", remind=[{}])
    chat.clock.now = chat.conn.execute("SELECT next_due FROM reminder").fetchone()[0] + 1
    assert chat.reminders.fire_due() == 1
    filing(chat, {"id": task, "remind": []}, said=None)
    [(_, text)] = texts(chat)
    assert text.endswith("There are no more reminders of it.")


def test_moved_and_back(chat):  # noqa: F811
    visit = there(chat)
    filing(chat, {"id": visit, "date": "2027-02-05"}, {"id": visit, "date": "2027-02-03"}, said=None)
    assert texts(chat) == []


def test_put_back_by_the_other_one(chat):  # noqa: F811
    visit = there(chat, **other("both"))
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None)
    says(chat, "no, the dentist is on the 3rd", ("plan", {"id": visit, "date": "2027-02-03"}), who=MEMBER)
    assert texts(chat) == []


def test_two_calls_are_one_line(chat):  # noqa: F811
    visit = there(chat)
    filing(chat, {"id": visit, "date": "2027-02-05"}, {"id": visit, "time": "12:00"}, said=None)
    [(_, text)] = texts(chat)
    assert text.count("Dentist") == 1
    assert "on 5 February at 12:00" in text


def test_two_documents_are_one_line(chat):  # noqa: F811
    visit = there(chat)
    filing(chat, {"id": visit, "date": "2027-02-05"}, said="Moved to 5 February at 10:00.")
    filing(chat, {"id": visit, "date": "2027-02-06"}, said="Moved to 6 February at 10:00.")
    [(_, text)] = texts(chat)
    assert text == "Moved, by a new document: “Dentist” is now on 6 February at 10:00. " \
        "I will remind you on 5 February at 19:00."  # fmt: skip


def test_two_senders_documents_are_one_line_for_each(chat):  # noqa: F811
    visit = there(chat, **other("both"))
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None)
    filing(chat, {"id": visit, "date": "2027-02-06"}, said=None, sender="member")
    said = texts(chat)
    assert sorted(who for who, _ in said) == sorted([OWNER, MEMBER])
    assert all("6 February" in text for _, text in said)
    assert len(texts(chat, 3600)) == 2


def test_another_document_still_at_work_holds_the_line(chat):  # noqa: F811
    visit = there(chat, **other("both"))
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None)
    extraction, run = starts(chat, "member")
    call(chat.box, "plan", {"id": visit, "date": "2027-02-06"}, run_id=run)
    assert texts(chat) == []
    ends(chat, extraction, run)
    assert ["6 February" in text for who, text in texts(chat) if who == OWNER] == [True]


def test_one_that_does_not_end_holds_it_half_an_hour_at_most(chat):  # noqa: F811
    visit = there(chat, **other("both"))
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None)
    extraction, run = starts(chat, "member")
    call(chat.box, "plan", {"id": visit, "date": "2027-02-06"}, run_id=run)
    assert texts(chat, 1000) == []
    said = texts(chat, 1000)
    assert sorted(who for who, _ in said) == [OWNER, MEMBER]
    assert all("6 February" in text for _, text in said)
    ends(chat, extraction, run)
    assert len(texts(chat, 3600)) == 2  # nothing it did is news now


def test_half_an_hour_from_the_first_move(chat):  # noqa: F811
    """A filing that goes on touching the thing does not put the line off."""
    visit = there(chat)
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None)
    extraction, _ = starts(chat, "member")
    chat.conn.execute(
        "INSERT INTO filing_effect(filing_id, kind, item_id, change, created_at) "
        "SELECT ?, kind, item_id, change, ? FROM filing_effect",
        (extraction, chat.clock.now + 1700),
    )
    assert texts(chat, 1000) == []
    assert [who for who, _ in texts(chat, 1000)] == [OWNER]


def test_nor_what_it_moves_after_that_is_lost(chat):  # noqa: F811
    visit = there(chat, **other("both"))
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None)
    extraction, run = starts(chat, "member")
    call(chat.box, "plan", {"id": visit, "date": "2027-02-06"}, run_id=run)
    texts(chat, 2000)
    call(chat.box, "plan", {"id": visit, "date": "2027-02-07"}, run_id=run)
    ends(chat, extraction, run)
    assert ["7 February" in text for _, text in texts(chat)] == [False, False, True, True]


def test_an_added_thing_not_told_yet_is_told_as_it_is_now(chat):  # noqa: F811
    [concert] = filing(chat, CONCERT | EVENING)
    filing(chat, {"id": concert, "date": "2027-01-21"}, said="Moved to 21 January, 19:00.")
    [(_, text, buttons)] = told(chat)
    assert text.startswith("Added: Concert at the hall, 21.01 19:00")
    assert len(buttons) == 1
    assert len(told(chat, 3600)) == 1


def test_added_by_the_other_ones_document_and_not_told_yet(chat):  # noqa: F811
    [concert] = filing(chat, CONCERT | {"remind": [{"days_before": 1, "part": "evening", "for": "both"}]})
    chat.clock.now += 100
    filing(chat, {"id": concert, "date": "2027-01-21"}, said=None, sender="member")
    said = texts(chat) and texts(chat, 3600)
    assert sorted(who for who, _ in said) == sorted([OWNER, MEMBER])
    assert all(text.startswith("Added") and "21.01" in text for _, text in said)


def test_of_a_thing_whose_adding_was_never_theirs_to_hear(chat):  # noqa: F811
    """A member's document moves what the owner's added for the owner alone (the design review's A)."""
    [matter] = says(chat, "a thing for all", ("matter", {"title": "Evenings out"}))
    [concert] = filing(chat, CONCERT | EVENING | {"matter": matter["id"]}, said=None)
    assert [who for who, _ in texts(chat)] == [OWNER]
    filing(chat, {"id": concert, "date": "2027-01-21"}, said=None, sender="member")
    first, *others = texts(chat)
    assert first[1].startswith("Added")
    assert sorted(who for who, _ in others) == [OWNER, MEMBER]
    assert all(text.startswith("Moved, by a new document") for _, text in others)


@pytest.mark.parametrize("gone", ["state = 'failed'", "fresh = 0"])
def test_of_a_thing_whose_adding_nobody_will_hear(chat, gone):  # noqa: F811
    [concert] = filing(chat, CONCERT | EVENING, said=None)
    chat.conn.execute(f"UPDATE filing SET {gone}")
    filing(chat, {"id": concert, "date": "2027-01-21"}, said=None)
    [(_, text)] = texts(chat)
    assert text.startswith("Moved, by a new document")


def test_added_by_a_document_that_has_not_settled_yet(chat):  # noqa: F811
    """The other one's notice is due first: it leaves the thing to the notice that tells it was added."""
    [concert] = filing(chat, CONCERT | {"remind": [{"days_before": 1, "part": "evening", "for": "both"}]}, said=None)
    extraction, run = starts(chat)
    filing(chat, {"id": concert, "date": "2027-01-21"}, said=None, sender="member")
    assert texts(chat) == []
    ends(chat, extraction, run)
    said = texts(chat)
    assert sorted(who for who, _ in said) == [OWNER, MEMBER]
    assert all(text.startswith("Added") and "21.01" in text and "Moved" not in text for _, text in said)


def test_of_a_thing_added_by_who_is_no_member_now(chat):  # noqa: F811
    """No notice of theirs is to come."""
    [concert] = filing(chat, CONCERT | {"remind": [{"days_before": 1, "part": "evening", "for": "both"}]},
                       said=None, sender="member")  # fmt: skip
    chat.notices.members = {"owner": chat.notices.members["owner"]}
    filing(chat, {"id": concert, "date": "2027-01-21"}, said=None)
    [(who, text)] = texts(chat)
    assert who == OWNER
    assert text.startswith("Moved, by a new document")


def test_beside_an_added_thing_with_a_long_name(chat):  # noqa: F811
    """Its button is numbered, for a plain "Not needed" would be of both lines."""
    visit = there(chat)
    long = "Concert of the philharmonic orchestra at the great hall of the old town by the river"
    filing(chat, {"id": visit, "date": "2027-02-05"}, CONCERT | EVENING | {"text": long}, said=None)
    [(_, text, buttons)] = told(chat)
    assert "Moved, by a new document" in text
    assert buttons != ["Not needed"]


def test_beside_an_added_thing(chat):  # noqa: F811
    visit = there(chat)
    filing(chat, CONCERT | EVENING, {"id": visit, "date": "2027-02-05"}, said=None)
    [(_, text, buttons)] = told(chat)
    assert text.splitlines() == ["Added: Concert at the hall", f"{MOVED} I will remind you on 4 February at 19:00."]
    assert buttons == ["Not needed — Concert at the hall"]


# ---- dealt with in the chat ----------------------------------------------------------------------------------------
def test_moved_by_the_person_after_it(chat):  # noqa: F811
    visit = there(chat)
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None)
    says(chat, "make the dentist 9:00", ("plan", {"id": visit, "time": "09:00"}))
    assert texts(chat) == []


def test_asked_about_after_it(chat):  # noqa: F811
    visit = there(chat)
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None)
    says(chat, "when is the dentist?", ("matters", {}))
    assert texts(chat) == []


def test_between_two_calls_of_which_the_second_moves_nothing(chat):  # noqa: F811
    extraction, run = starts(chat)
    concert = call(chat.box, "plan", CONCERT | EVENING, run_id=run)["id"]
    says(chat, "the concert is at eight", ("plan", {"id": concert, "time": "20:00"}))
    call(chat.box, "plan", {"id": concert, "text": "Concert at the great hall"}, run_id=run)
    ends(chat, extraction, run)
    assert texts(chat) == []


def test_between_two_calls_of_the_filing(chat):  # noqa: F811
    visit = there(chat)
    extraction, run = starts(chat)
    call(chat.box, "plan", {"id": visit, "date": "2027-02-05"}, run_id=run)
    says(chat, "when is the dentist?", ("matters", {}))
    chat.clock.now += 5
    call(chat.box, "plan", {"id": visit, "date": "2027-02-06"}, run_id=run)
    ends(chat, extraction, run)
    [(_, text)] = texts(chat)
    assert "6 February" in text


def test_before_it(chat):  # noqa: F811
    visit = there(chat)
    says(chat, "when is the dentist?", ("matters", {}))
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None)
    assert len(texts(chat)) == 1


def test_a_day_ticked_off_says_nothing_of_the_move(chat):  # noqa: F811
    [made] = says(chat, "pills every day", ("plan", {"text": "Pills", "date": "2027-01-15", "time": "20:00",
                                                     "repeat": {"kind": "daily"}, "remind": [{}]}))  # fmt: skip
    chat.clock.now += 1000
    filing(chat, {"id": made["id"], "time": "21:00"}, said=None)
    says(chat, "took the pills", ("done", {"id": made["id"], "date": "2027-01-15"}))
    [(_, text)] = texts(chat)
    assert "21:00" in text


def test_dropped_since(chat):  # noqa: F811
    visit = there(chat)
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None)
    says(chat, "drop it", ("drop", {"id": visit}))
    assert texts(chat) == []


def test_dropped_and_brought_back(chat):  # noqa: F811
    """A pass made meanwhile counts as nothing told."""
    visit = there(chat, **other("both"))
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None)
    chat.conn.execute("UPDATE item SET state = 'cancelled'")
    assert texts(chat) == []
    chat.conn.execute("UPDATE item SET state = 'open'")
    assert sorted(who for who, _ in texts(chat)) == [OWNER, MEMBER]


# ---- the model's own line ------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "said",
    ["The dentist is on 5 February at 10:00 now, I will remind you the evening before.", "Dentist: 05.02, 10:00."],
)
def test_the_filings_words_when_they_say_it(chat, said):  # noqa: F811
    visit = there(chat)
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=said)
    assert texts(chat) == [(OWNER, said)]


@pytest.mark.parametrize(
    "said",
    ["I saved the letter.", "The dentist has moved to 15:00, 10:00 no more.", "On 5 February.", "15 February, 10:00."],
)
def test_not_when_they_do_not(chat, said):  # noqa: F811
    visit = there(chat)
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=said)
    assert texts(chat) == [(OWNER, f"{MOVED} I will remind you on 4 February at 19:00.")]


def test_not_when_it_changed_since(chat):  # noqa: F811
    visit = there(chat, **other("both"))
    filing(chat, {"id": visit, "date": "2027-02-05"}, said="The dentist is on 5 February at 10:00.")
    says(chat, "make it the 6th", ("plan", {"id": visit, "date": "2027-02-06"}), who=MEMBER)
    [(who, text)] = texts(chat)
    assert who == OWNER
    assert "6 February" in text


SAYS_IT = "The dentist is on 5 February at 10:00."


def test_not_when_another_document_changed_it_too(chat):  # noqa: F811
    visit = there(chat)
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=SAYS_IT)
    filing(chat, {"id": visit, "remind": [{"days_before": 2, "part": "evening"}]}, said=None)
    assert texts(chat) == [(OWNER, f"{MOVED} I will remind you on 3 February at 19:00.")]


def test_not_when_only_its_reminders_are_other_ones(chat):  # noqa: F811
    visit = there(chat)
    filing(chat, {"id": visit, "remind": [{"days_before": 2, "part": "evening"}]},
           said="The dentist is on 3 February at 10:00.")  # fmt: skip
    [(_, text)] = texts(chat)
    assert text.startswith("New reminders, by a new document")


def test_not_when_it_has_another_name_since(chat):  # noqa: F811
    visit = there(chat, **other("both"))
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=SAYS_IT)
    says(chat, "it is the clinic", ("plan", {"id": visit, "text": "Clinic"}), who=MEMBER)
    assert [(who, "Clinic" in text) for who, text in texts(chat)] == [(OWNER, True)]


def test_not_when_a_reminder_of_it_came_since(chat):  # noqa: F811
    """Its words may still promise that one."""
    visit = there(chat, remind=[{"days_before": 1}, {"days_before": 2}])
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=SAYS_IT)
    chat.conn.execute("UPDATE reminder SET state = 'done', next_due = NULL WHERE days_before = 2")
    [(_, text)] = texts(chat)
    assert text.startswith(f"{MOVED} I will remind you on 4 February")


def test_not_while_another_thing_it_moved_waits(chat):  # noqa: F811
    """The words are of both, and another document is still at work on one of them."""
    first, second = there(chat), there(chat, text="Concert at the hall", **other("both"))
    filing(chat, {"id": first, "date": "2027-02-05"}, {"id": second, "date": "2027-02-06"}, said=SAYS_IT)
    _, run = starts(chat, "member")
    call(chat.box, "plan", {"id": second, "date": "2027-02-07"}, run_id=run)
    assert texts(chat) == [(OWNER, f"{MOVED} I will remind you on 4 February at 19:00.")]


def test_the_filings_words_of_what_it_closed(chat):  # noqa: F811
    task = there(chat, todo=True, kind="due")
    extraction, run = starts(chat)
    call(chat.box, "done", {"id": task, "date": VISIT["date"]}, run_id=run)
    ends(chat, extraction, run, "The dentist is paid, I closed it.")
    assert texts(chat) == [(OWNER, "The dentist is paid, I closed it.")]


def test_not_when_its_reminders_changed_since(chat):  # noqa: F811
    visit = there(chat, **other("both"))
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=SAYS_IT)
    says(chat, "two days before", ("plan", {"id": visit, "remind": [{"days_before": 2, "for": "both"}]}), who=MEMBER)
    [(who, text)] = texts(chat)
    assert who == OWNER
    assert text.startswith(f"{MOVED} I will remind you on 3 February")


def test_not_when_their_reminder_is_gone(chat):  # noqa: F811
    visit = there(chat)
    filing(chat, {"id": visit, "date": "2027-02-05", "remind": []}, said=SAYS_IT)
    assert texts(chat) == [(OWNER, f"{MOVED} There are no more reminders of it.")]


def test_a_personal_documents_words_stay_its_senders(chat):  # noqa: F811
    visit = there(chat, **other("both"))
    said = "By your blood test, the dentist is on 5 February at 10:00."
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=said, private=True)
    got = dict(texts(chat))
    assert got[OWNER] == said
    assert got[MEMBER] == f"{MOVED} I will remind you on 4 February at 19:00."


# ---- a bill --------------------------------------------------------------------------------------------------------
HEATING = {"text": "Heating", "date": "2027-01-20", "repeat": {"kind": "monthly", "day": 20}, "kind": "due",
           "nudge": True}  # fmt: skip


def test_a_bills_other_day(chat):  # noqa: F811
    [made] = says(chat, "the heating bill", ("plan", HEATING))
    chat.clock.now += 1000
    filing(chat, {"id": made["id"], "date": "2027-01-25", "repeat": {"kind": "monthly", "day": 25}}, said=None)
    [(who, text)] = texts(chat)
    assert who == OWNER
    assert text.startswith("New due day, by a new document: “Heating”, on 25 January")


def test_a_bill_moved_by_a_members_document_is_told_to_who_pays_it(chat):  # noqa: F811
    [heating] = filing(chat, HEATING, said=None, sender="member")
    texts(chat)
    count = len(texts(chat))
    filing(chat, {"id": heating, "date": "2027-01-25", "repeat": {"kind": "monthly", "day": 25}}, said=None,
           sender="member")  # fmt: skip
    said = texts(chat)[count:]
    assert sorted(who for who, _ in said) == [OWNER, MEMBER]
    assert all(text.startswith("New due day, by a new document") for _, text in said)


def test_a_thing_made_a_bill(chat):  # noqa: F811
    """It reminded nobody, and now its day is asked about."""
    bill = {key: value for key, value in HEATING.items() if key != "nudge"}
    [made] = says(chat, "write down the heating bill", ("plan", bill | {"remind": []}))
    chat.clock.now += 1000
    filing(chat, {"id": made["id"], "nudge": True}, said=None)
    [(_, text)] = texts(chat)
    assert text.startswith("New reminders, by a new document: “Heating”, on 20 January")


def test_a_thing_of_the_other_ones_made_a_bill(chat):  # noqa: F811
    """The bill asks who made it from now on."""
    bill = {key: value for key, value in HEATING.items() if key != "nudge"}
    [made] = says(chat, "remind Member to pay the heating", ("plan", bill | {"remind": [{"for": "member"}]}))
    chat.clock.now += 1000
    filing(chat, {"id": made["id"], "nudge": True}, said=None, sender="member")
    assert sorted(who for who, _ in texts(chat)) == [OWNER, MEMBER]


def test_a_bill_given_a_period_has_one_line(chat):  # noqa: F811
    [made] = says(chat, "the heating bill", ("plan", HEATING))
    chat.clock.now += 1000
    filing(chat, {"id": made["id"], "date": "2027-01-25", "repeat": {"kind": "monthly", "day": 25},
                  "period": {"due_on": "2027-01-25", "label": "January"}}, said=None)  # fmt: skip
    [(_, text)] = texts(chat)
    assert text == "Added the bill: Heating, January"


# ---- a reminder that comes first -----------------------------------------------------------------------------------
def test_the_move_is_told_before_the_reminder(chat):  # noqa: F811
    old = there(chat)
    filing(chat, {"id": old, "date": "2027-02-05"}, said=None)
    texts(chat)
    filing(chat, {"id": old, "date": "2027-01-16"}, said=None)
    due = chat.conn.execute("SELECT next_due FROM reminder WHERE state = 'active'").fetchone()[0]
    count = len(everything(chat))
    chat.clock.now = due + 1
    assert chat.reminders.fire_due() == 1
    first, second = everything(chat)[count:]
    assert first[1].startswith("Moved, by a new document")
    assert second[1].startswith("Reminder")


def today_of_tomorrow(chat):  # noqa: F811
    """A thing of tomorrow, reminded of today at ten; its reminder is due a second later."""
    visit = there(chat, date="2027-01-16", time="12:00", remind=[{"days_before": 1, "time": "10:00"}])
    due = chat.conn.execute("SELECT next_due FROM reminder").fetchone()[0]
    chat.clock.now = due - 20
    return visit, due


def test_the_reminder_waits_while_the_document_moves_it(chat):  # noqa: F811
    visit, due = today_of_tomorrow(chat)
    extraction, run = starts(chat)
    call(chat.box, "plan", {"id": visit, "time": "13:00"}, run_id=run)
    chat.clock.now = due + 1
    assert chat.reminders.fire_due() == 0
    ends(chat, extraction, run)
    count = len(everything(chat))
    assert chat.reminders.fire_due() == 1
    assert [text.split(":")[0].split(",")[0] for _, text in everything(chat)[count:]] == ["Moved", "Reminder"]


def test_nor_does_it_go_while_the_call_itself_is_on(chat):  # noqa: F811
    """What the document makes of the thing is not known yet."""
    visit, due = today_of_tomorrow(chat)
    _, run = starts(chat)
    call(chat.box, "plan", {"id": visit, "time": "13:00"}, run_id=run)
    chat.conn.execute("UPDATE filing_effect SET change = json_remove(change, '$.after')")
    chat.clock.now = due + 1
    assert chat.reminders.fire_due() == 0


def test_four_minutes_at_most_and_goes_untold_then(chat):  # noqa: F811
    visit, due = today_of_tomorrow(chat)
    _, run = starts(chat)
    call(chat.box, "plan", {"id": visit, "time": "13:00"}, run_id=run)
    chat.clock.now = due + 241
    count = len(everything(chat))
    assert chat.reminders.fire_due() == 1
    assert len(everything(chat)) == count + 1


def test_a_failed_filings_move_is_told_before_the_reminder_too(chat):  # noqa: F811
    visit, due = today_of_tomorrow(chat)
    extraction, run = starts(chat)
    call(chat.box, "plan", {"id": visit, "time": "13:00"}, run_id=run)
    chat.conn.execute("UPDATE filing SET state = 'failed', ended_at = ? WHERE extraction_id = ?", (due, extraction))
    chat.clock.now = due + 1
    count = len(everything(chat))
    assert chat.reminders.fire_due() == 1
    assert len(everything(chat)) == count + 2


def test_a_later_last_day_holds_no_reminder(chat):  # noqa: F811
    visit = there(chat, date="2027-01-16", time="12:00", until="2027-01-18",
                  remind=[{"days_before": 1, "time": "10:00"}])  # fmt: skip
    due = chat.conn.execute("SELECT next_due FROM reminder").fetchone()[0]
    chat.clock.now = due - 20
    _, run = starts(chat)
    call(chat.box, "plan", {"id": visit, "until": "2027-01-19"}, run_id=run)
    chat.clock.now = due + 1
    assert chat.reminders.fire_due() == 1


# ---- what goes wrong -----------------------------------------------------------------------------------------------
def test_a_filing_that_failed_after_it(chat):  # noqa: F811
    visit = there(chat)
    extraction, run = starts(chat)
    call(chat.box, "plan", {"id": visit, "date": "2027-02-05"}, run_id=run)
    call(chat.box, "plan", CONCERT | EVENING, run_id=run)
    chat.conn.execute(
        "UPDATE filing SET state = 'failed', ended_at = ? WHERE extraction_id = ?", (chat.clock.now, extraction)
    )
    assert texts(chat) == [(OWNER, f"{MOVED} I will remind you on 4 February at 19:00.")]


def test_a_call_that_is_refused_after_it_kept_the_day(chat, monkeypatch):  # noqa: F811
    from klepa_core.reminders import ReminderRefused

    visit = there(chat)
    extraction, run = starts(chat)

    def refuse(*args, **kwargs):
        raise ReminderRefused("no")

    monkeypatch.setattr(chat.reminders, "move", refuse)
    with pytest.raises(ToolRefused):
        call(chat.box, "plan", {"id": visit, "date": "2027-02-05"}, run_id=run)
    ends(chat, extraction, run, "Nothing.")
    [(_, text)] = texts(chat)
    assert "5 February" in text


def test_core_stopped_in_the_middle(chat):  # noqa: F811
    visit = there(chat)
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None)
    chat.conn.execute("UPDATE filing_effect SET change = json_remove(change, '$.after')")
    assert texts(chat) == [(OWNER, f"{MOVED} I will remind you on 4 February at 19:00.")]


def test_a_silent_filings_reminder_taken_off_is_told_as_before(chat):  # noqa: F811
    """Nothing else tells its author."""
    visit = there(chat, who=MEMBER, **other("both"))
    count = len(everything(chat))
    chat.conn.execute("UPDATE item SET person_at = NULL")  # the paper came after they set it (#1010)
    filing(chat, {"id": visit, "remind": []}, said=None, fresh=False)
    said = everything(chat)[count:]
    assert [who for who, _ in said] == [MEMBER]


def test_the_document_is_of_the_thing_it_moved(chat):  # noqa: F811
    """Asked about the document later, Klepa knows that what it is about is done."""
    visit = there(chat, todo=True, kind="due")
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None)
    record = f"r{chat.n}"
    today, zone = date(2027, 2, 6), ZoneInfo("Europe/Berlin")
    assert not periods.settled_of_record(chat.conn, "owner", record, today, zone)
    says(chat, "I was at the dentist", ("done", {"id": visit}))
    assert "Dentist" in str(periods.settled_of_record(chat.conn, "owner", record, today, zone))


def test_a_silent_filing_records_none(chat):  # noqa: F811
    visit = there(chat)
    _, run = starts(chat, fresh=False)
    call(chat.box, "plan", {"id": visit, "date": "2027-02-05"}, run_id=run)
    assert chat.conn.execute("SELECT COUNT(*) FROM filing_effect").fetchone()[0] == 0


def test_the_filings_words_are_not_lost_for_what_it_added(chat):  # noqa: F811
    filing(chat, CONCERT | EVENING)
    assert texts(chat) == [(OWNER, SAID)]


# ---- the review of the code ----------------------------------------------------------------------------------------
@pytest.mark.parametrize(("author", "reminded", "sender"), [(OWNER, "member", "member"), (MEMBER, "owner", "owner")])
def test_who_set_it_for_another_hears_that_it_is_taken_off(chat, author, reminded, sender):  # noqa: F811
    """The notice is not for them, so they hear as when a person does it (the review's 1)."""
    visit = there(chat, who=author, **other(reminded))
    count = len(everything(chat))
    filing(chat, {"id": visit, "remind": []}, said=None, sender=sender)
    texts(chat)
    said = everything(chat)[count:]
    assert sorted(who for who, _ in said) == [OWNER, MEMBER]


BOTH_OF_US = [{"days_before": 1, "part": "evening"}, {"days_before": 1, "part": "evening", "for": "member"}]
OFF = "Your reminder for Member is off."


def of_the_members_document(chat, *plans, remind=BOTH_OF_US, **more):  # noqa: F811
    """What the owner, who set the reminders, is sent for a document of the member's."""
    visit = there(chat, remind=remind)
    count = len(everything(chat))
    filing(chat, *({"id": visit} | plan for plan in plans), said=more.get("said"), sender="member")
    texts(chat, 3600)
    return [text for who, text in everything(chat)[count:] if who == OWNER]


@pytest.mark.parametrize("remind", [BOTH_OF_US, BOTH_OF_US[::-1], BOTH_OF_US[1:]])
def test_an_author_hears_once_of_all_that_a_document_took_off(chat, remind):  # noqa: F811
    """#921: "Member cancelled your reminder" at once, and minutes later the notice."""
    [text] = of_the_members_document(chat, {"remind": [{"days_before": 2, "part": "evening"}]}, remind=remind)
    mine = "I will not remind you of it any more. " if len(remind) == 2 else ""
    assert text == f"New reminders, by a new document: “Dentist”, on 3 February at 10:00. {mine}{OFF}"


def test_also_with_the_thing_moved_and_their_own_put_back(chat):  # noqa: F811
    plan = {"date": "2027-02-05", "remind": [{"days_before": 1, "part": "evening", "for": "owner"}]}
    assert of_the_members_document(chat, plan) == [f"{MOVED} I will remind you on 4 February at 19:00. {OFF}"]


def test_of_two_calls_too(chat):  # noqa: F811
    """The first takes off the one for the member, the second moves the thing."""
    first = {"remind": [{"days_before": 1, "part": "evening", "for": "owner"}]}
    said = of_the_members_document(chat, first, {"date": "2027-02-05"})
    assert said == [f"{MOVED} I will remind you on 4 February at 19:00. {OFF}"]


def test_the_filings_own_words_do_not_know_of_it(chat):  # noqa: F811
    plan = {"date": "2027-02-05", "remind": [{"days_before": 1, "part": "evening", "for": "owner"}]}
    [text] = of_the_members_document(chat, plan, said="The dentist is on 5 February at 10:00 now.")
    assert text.endswith(OFF)


def test_with_none_left_one_sentence_says_it_all(chat):  # noqa: F811
    [text] = of_the_members_document(chat, {"remind": []})
    assert text.endswith("There are no more reminders of it.")
    assert OFF not in text


def test_the_sender_is_not_told_of_anothers(chat):  # noqa: F811
    visit = there(chat, remind=BOTH_OF_US)
    filing(chat, {"id": visit, "remind": [{"days_before": 2, "part": "evening"}]}, said=None, sender="member")
    assert OFF not in dict(texts(chat))[MEMBER]


def test_one_that_is_over_is_not_said_to_go(chat):  # noqa: F811
    """#916: nothing more of it was to come."""
    soon = {"date": "2027-01-16", "remind": [{"days_before": 1, "time": "18:00", "for": "member"}, {"time": "08:00"}]}
    visit = there(chat, **soon)
    chat.clock.now = chat.conn.execute("SELECT MIN(next_due) FROM reminder").fetchone()[0] + 1
    assert chat.reminders.fire_due() == 1
    chat.conn.execute("UPDATE outbound SET state = 'CONFIRMED', telegram_message_id = 7")
    count = len(everything(chat))
    plan = {"id": visit, "date": "2027-01-20", "remind": [{"days_before": 1, "part": "evening", "for": "owner"}]}
    filing(chat, plan, said=None, sender="member")
    texts(chat, 24 * 3600)
    said = [text for who, text in everything(chat)[count:] if who == OWNER and "Reminder" not in text]
    assert len(said) == 1
    assert OFF not in said[0]


def test_one_whose_message_has_not_left_is_said_to_go(chat):  # noqa: F811
    """It came, and its message waits: the filing withdraws it. The thing stands as before but for that."""
    visit = there(chat, date="2027-01-16", remind=[{"days_before": 1, "time": "18:00", "for": "member"}])
    chat.clock.now = chat.conn.execute("SELECT next_due FROM reminder").fetchone()[0] + 1
    assert chat.reminders.fire_due() == 1
    count = len(everything(chat))
    filing(chat, {"id": visit, "remind": []}, said=None, sender="member")
    texts(chat, 3600)
    assert [who for who, _ in everything(chat)[count:]].count(OWNER) == 1


def test_one_that_still_comes_again_is_said_to_go(chat):  # noqa: F811
    task = there(chat, todo=True, kind="due", date="2027-01-15", time="10:00", remind=[{"for": "member"}])
    chat.clock.now = chat.conn.execute("SELECT next_due FROM reminder").fetchone()[0] + 1
    assert chat.reminders.fire_due() == 1
    chat.conn.execute("UPDATE outbound SET state = 'CONFIRMED', telegram_message_id = 7")
    count = len(everything(chat))
    plan = {"id": task, "remind": [{"part": "evening", "for": "owner"}]}
    filing(chat, plan, said=None, sender="member")
    [text] = [text for who, text in texts(chat) if who == OWNER]
    assert text.endswith(OFF)
    assert len([who for who, _ in everything(chat)[count:] if who == OWNER]) == 1


def test_core_stopped_in_the_middle_of_the_call(chat, monkeypatch):  # noqa: F811
    monkeypatch.setattr("klepa_core.host.matter_tools.moved", lambda conn, effect: None)
    [text] = of_the_members_document(chat, {"remind": [{"days_before": 2, "part": "evening"}]})
    assert text.endswith(OFF)


def test_what_somebody_took_off_since_is_not_the_documents(chat):  # noqa: F811
    """The owner is told of that at once, as ever."""
    visit = there(chat, remind=BOTH_OF_US)
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None, sender="member")
    theirs = chat.conn.execute("SELECT id FROM reminder WHERE recipients = '[\"member\"]'").fetchone()[0]
    chat.reminders.cancel("owner", theirs, item_too=False, by="member")
    assert (OWNER, "Member cancelled your reminder: Dentist") in everything(chat)
    assert OFF not in dict(texts(chat))[OWNER]


def test_nor_is_one_brought_back_since(chat):  # noqa: F811
    visit = there(chat, remind=BOTH_OF_US)
    filing(chat, {"id": visit, "remind": [{"days_before": 2, "part": "evening"}]}, said=None, sender="member")
    theirs = chat.conn.execute("SELECT id FROM reminder WHERE recipients = '[\"member\"]' ORDER BY id").fetchone()[0]
    chat.reminders.restore("owner", theirs, item_too=False)
    assert OFF not in dict(texts(chat))[OWNER]


def test_a_bill_made_of_it_says_it_too(chat):  # noqa: F811
    bill = {key: value for key, value in HEATING.items() if key != "nudge"}
    [made] = says(chat, "remind Member to pay the heating", ("plan", bill | {"remind": [{"for": "member"}]}))
    chat.clock.now += 1000
    count = len(everything(chat))
    filing(chat, {"id": made["id"], "nudge": True}, said=None, sender="member")
    texts(chat, 3600)
    [text] = [text for who, text in everything(chat)[count:] if who == OWNER]
    assert text.endswith(OFF)


def test_of_a_thing_the_same_document_added_they_hear_at_once(chat):  # noqa: F811
    """Its line says that it was added: no line of a move would say it."""
    extraction, run = starts(chat, "member")
    concert = call(chat.box, "plan", CONCERT | other("both"), run_id=run)["id"]
    [_] = says(chat, "remind Member of the concert in the morning too",
               ("plan", {"id": concert, "remind": [{"days_before": 1, "part": "evening", "for": "both"},
                                                    {"time": "09:00", "for": "member"}]}))  # fmt: skip
    count = len(everything(chat))
    call(chat.box, "plan", {"id": concert} | other("both"), run_id=run)
    assert [text for who, text in everything(chat)[count:] if who == OWNER] == [
        f"Member cancelled your reminder: {CONCERT['text']}"
    ]
    ends(chat, extraction, run)


def test_what_the_author_changed_since_does_not_hide_it(chat):  # noqa: F811
    """The review of #921: their own change in the chat counts as having seen the move, and says nothing of this."""
    visit = there(chat, remind=BOTH_OF_US)
    filing(chat, {"id": visit, "remind": [{"days_before": 2, "part": "evening"}]}, said=None, sender="member")
    says(chat, "the dentist is at eleven", ("plan", {"id": visit, "time": "11:00"}))
    line = "New reminders, by a new document: “Dentist”, on 3 February at 11:00."
    assert dict(texts(chat))[OWNER] == f"{line} I will not remind you of it any more. {OFF}"


def test_nor_say_it_of_one_they_set_again(chat):  # noqa: F811
    visit = there(chat, remind=BOTH_OF_US)
    filing(chat, {"id": visit, "remind": [{"days_before": 2, "part": "evening"}]}, said=None, sender="member")
    says(chat, "remind us both of the dentist the evening before", ("plan", {"id": visit, "remind": BOTH_OF_US}))
    assert OWNER not in dict(texts(chat))


def test_it_is_said_once(chat):  # noqa: F811
    keep = [{"days_before": 1, "part": "evening", "for": "owner"}]
    [_] = of_the_members_document(chat, {"remind": keep})
    visit = chat.conn.execute("SELECT id FROM item").fetchone()[0]
    filing(chat, {"id": f"i{visit}", "date": "2027-02-05"}, said=None, sender="member")
    assert dict(texts(chat))[OWNER] == f"{MOVED} I will remind you on 4 February at 19:00."


def test_nor_the_author_of_their_own_document(chat):  # noqa: F811
    """They read whom it reminds now."""
    visit = there(chat, remind=BOTH_OF_US)
    filing(chat, {"id": visit, "remind": [{"days_before": 2, "part": "evening"}]}, said=None)
    assert OFF not in dict(texts(chat))[OWNER]


def test_whom_a_bill_made_of_it_reminds_no_more(chat):  # noqa: F811
    """The review's 2."""
    bill = {key: value for key, value in HEATING.items() if key != "nudge"}
    [made] = says(chat, "remind Member to pay the heating", ("plan", bill | {"remind": [{"for": "member"}]}))
    chat.clock.now += 1000
    filing(chat, {"id": made["id"], "nudge": True}, said=None)
    said = dict(texts(chat))
    assert said[OWNER].startswith("New reminders, by a new document: “Heating”, on 20 January")
    assert "remind you" not in said[OWNER]
    assert said[MEMBER].endswith("I will not remind you of it any more.")


def test_whom_the_bill_asks_is_not_told_so(chat):  # noqa: F811
    """The bill's own message reminds them."""
    bill = {key: value for key, value in HEATING.items() if key != "nudge"}
    [made] = says(chat, "remind me to pay the heating", ("plan", bill | {"remind": [{}]}))
    chat.clock.now += 1000
    filing(chat, {"id": made["id"], "nudge": True}, said=None)
    [(_, text)] = texts(chat)
    assert "remind you" not in text


def test_who_loses_theirs_and_sees_the_thing(chat):  # noqa: F811
    """The review's 3."""
    visit = there(chat, **other("both"))
    filing(chat, {"id": visit, "remind": [{"days_before": 1, "part": "evening"}]}, said=None)
    said = dict(texts(chat))
    assert said[MEMBER] == (
        "New reminders, by a new document: “Dentist”, on 3 February at 10:00. I will not remind you of it any more."
    )


def test_whom_it_begins_to_remind(chat):  # noqa: F811
    visit = there(chat)
    filing(chat, {"id": visit} | other("both"), said=None)
    assert dict(texts(chat))[MEMBER].endswith("I will remind you on 2 February at 19:00.")


def test_each_reads_of_their_own_reminder_and_the_sender_of_all(chat):  # noqa: F811
    keep = [{"days_before": 1, "part": "evening"}, {"days_before": 2, "part": "evening", "for": "member"}]
    visit = there(chat, remind=keep)
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None)
    said = dict(texts(chat))
    mine, theirs = "I will remind you on 4 February at 19:00.", "Member will get a reminder on 3 February at 19:00."
    assert said == {OWNER: f"{MOVED} {mine} {theirs}", MEMBER: f"{MOVED} I will remind you on 3 February at 19:00."}


def test_added_by_a_document_still_at_work(chat):  # noqa: F811
    """No "Moved" of a thing they never heard of."""
    extraction, run = starts(chat)
    concert = call(chat.box, "plan", CONCERT | {"remind": [{"days_before": 1, "part": "evening", "for": "both"}]},
                   run_id=run)["id"]  # fmt: skip
    filing(chat, {"id": concert, "date": "2027-01-21"}, said=None, sender="member")
    assert texts(chat) == []
    ends(chat, extraction, run)
    said = texts(chat)
    assert sorted(who for who, _ in said) == [OWNER, MEMBER]
    assert all(text.startswith("Added") and "21.01" in text for _, text in said)


def test_a_cancelled_filings_move(chat):  # noqa: F811
    """Its record is gone, and the thing is moved."""
    visit = there(chat)
    extraction, run = starts(chat)
    call(chat.box, "plan", {"id": visit, "date": "2027-02-05"}, run_id=run)
    call(chat.box, "say_filed", {"line": SAYS_IT}, run_id=run)
    chat.conn.execute("UPDATE filing SET state = 'cancelled' WHERE extraction_id = ?", (extraction,))
    assert [who for who, _ in texts(chat)] == [OWNER]


def test_before_a_reminder_no_other_document_keeps_the_line_back(chat):  # noqa: F811
    visit = there(chat, date="2027-01-16", time="12:00", until="2027-01-18",
                  remind=[{"days_before": 1, "time": "10:00"}])  # fmt: skip
    due = chat.conn.execute("SELECT next_due FROM reminder").fetchone()[0]
    chat.clock.now = due - 20
    filing(chat, {"id": visit, "time": "13:00"}, said=None)
    _, run = starts(chat)
    call(chat.box, "plan", {"id": visit, "until": "2027-01-19"}, run_id=run)
    chat.clock.now = due + 1
    count = len(everything(chat))
    assert chat.reminders.fire_due() == 1
    assert [text.split(",")[0].split(":")[0] for _, text in everything(chat)[count:]] == ["Moved", "Reminder"]


def test_a_repeat_with_another_last_day(chat):  # noqa: F811
    drops = there(chat, repeat={"kind": "daily"}, until="2027-02-10", remind=[{}])
    filing(chat, {"id": drops, "until": "2027-02-12"}, said=None)
    [(_, text)] = texts(chat)
    assert "is now on 3 February at 10:00, and then as it repeats until 12 February." in text


def test_a_repeat_begun_long_ago_is_told_by_its_next_day(chat):  # noqa: F811
    drops = there(chat, date="2027-01-15", repeat={"kind": "daily"}, remind=[{}])
    chat.clock.now += 5 * 86400
    filing(chat, {"id": drops, "time": "21:00"}, said=None)
    [(_, text)] = texts(chat)
    assert "is now today at 21:00, and then as it repeats." in text
    assert text.endswith("I will remind you today at 21:00 and more after that.")


@pytest.mark.parametrize(
    ("said", "own"),
    [
        ("From 20 January the drops are at 10:00, until 12 February.", True),
        ("From 20 January the drops are at 10:00.", False),
        ("From 15 January the drops are at 10:00, until 12 February.", False),
    ],
)
def test_words_that_name_the_next_day_of_a_repeat_and_its_last(chat, said, own):  # noqa: F811
    drops = there(chat, date="2027-01-15", repeat={"kind": "daily"}, until="2027-02-10", remind=[{}])
    at(chat, 2027, 1, 20, 8, 0)
    filing(chat, {"id": drops, "until": "2027-02-12"}, said=said)
    [(_, text)] = texts(chat)
    assert (text == said) == own


@pytest.mark.parametrize(("said", "own"), [(SAYS_IT, False), ("Both are on 5 February, at 10:00 and at 19:00.", True)])
def test_words_of_one_of_two_things(chat, said, own):  # noqa: F811
    """Things of the same day and time cannot be told apart in them; of two hours both must be named."""
    first = there(chat)
    second = there(chat, text="Concert at the hall", time="19:00" if own else "10:00")
    filing(chat, {"id": first, "date": "2027-02-05"}, {"id": second, "date": "2027-02-05"}, said=said)
    [(_, text)] = texts(chat)
    assert (text == said) == own
    assert own or ("“Dentist”" in text and "“Concert at the hall”" in text)


def test_not_when_the_readers_reminder_is_another_one(chat):  # noqa: F811
    """The words may still promise the old one."""
    visit = there(chat)
    filing(chat, {"id": visit, "date": "2027-02-05", "remind": [{"days_before": 3}]},
           said="The dentist is on 5 February at 10:00, I will remind you the evening before.")  # fmt: skip
    [(_, text)] = texts(chat)
    assert text.startswith(MOVED)


@pytest.mark.parametrize("said", ["In February 5:30 or 10:00.", "On 5 February for 110:00 points.", "5.20 EUR, 10:00."])
def test_nor_do_these_name_the_day_and_the_time(chat, said):  # noqa: F811
    visit = there(chat)
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=said)
    [(_, text)] = texts(chat)
    assert text.startswith(MOVED)


def test_a_refused_call_that_changed_nothing_leaves_nothing(chat):  # noqa: F811
    visit = there(chat)
    _, run = starts(chat)
    with pytest.raises(ToolRefused):
        call(chat.box, "plan", {"id": visit, "date": "2020-02-05"}, run_id=run)
    assert chat.conn.execute("SELECT COUNT(*) FROM filing_effect").fetchone()[0] == 0


# ---- the second review ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("said", [None, "The call is at 10:00."])
def test_a_thing_with_no_day_keeps_nobodys_notice_back(chat, said):  # noqa: F811
    visit = there(chat)
    [bank] = says(chat, "I have to call the bank", ("plan", {"text": "Call the bank"}))
    chat.clock.now += 1000
    filing(chat, {"id": bank["id"], "time": "10:00"}, said=said)
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None)
    lines = [text for who, text in texts(chat) if who == OWNER]
    assert any("Call the bank" in text for text in lines)
    assert any(MOVED in text for text in lines)


def test_words_of_an_added_thing_of_the_same_moment(chat):  # noqa: F811
    visit = there(chat)
    filing(chat, {"id": visit, "date": "2027-02-05"}, CONCERT | EVENING | {"date": "2027-02-05", "time": "10:00"},
           said="I added the concert on 5 February at 10:00.")  # fmt: skip
    said = "\n".join(text for _, text in texts(chat))
    assert MOVED in said
    assert "Added" in said


def test_words_need_not_name_a_last_day_that_stayed(chat):  # noqa: F811
    trip = there(chat, until="2027-02-10")
    said = "The trip begins on 5 February at 10:00."
    filing(chat, {"id": trip, "date": "2027-02-05", "until": "2027-02-10"}, said=said)
    assert texts(chat) == [(OWNER, said)]


def test_a_repeat_nobody_can_read_keeps_nobodys_notice_back(chat):  # noqa: F811
    visit = there(chat)
    drops = there(chat, text="Drops", repeat={"kind": "daily"}, remind=[{}])
    filing(chat, {"id": drops, "time": "21:00"}, said="The drops are on 3 February at 21:00.")
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None)
    chat.conn.execute("UPDATE item SET rule = '{}' WHERE id = ?", (int(drops[1:]),))
    said = "\n".join(text for _, text in texts(chat))
    assert MOVED in said
    assert "“Drops” is now on 3 February at 21:00" in said


def test_a_reminder_nobody_can_read_keeps_nobodys_notice_back(chat):  # noqa: F811
    """#913."""
    visit = there(chat)
    drops = there(chat, text="Drops", repeat={"kind": "daily"}, remind=[{}])
    filing(chat, {"id": drops, "time": "21:00"}, said=None)
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None)
    chat.conn.execute("UPDATE reminder SET rule = '{}' WHERE item_id = ?", (int(drops[1:]),))
    assert [text for _, text in texts(chat)] == [f"{MOVED} I will remind you on 4 February at 19:00."]


def test_words_of_a_filing_that_paid_a_day_and_moved_the_thing(chat):  # noqa: F811
    """One thing is not two of the same moment."""
    drops = there(chat, repeat={"kind": "daily"}, until="2027-02-10", remind=[{}])
    said = "The drops of 3 February at 10:00 are paid, and they go on until 12 February."
    filing(chat, {"id": drops, "until": "2027-02-12"}, said=said)
    chat.conn.execute(
        "INSERT INTO filing_effect(filing_id, kind, item_id, line, created_at) "
        "SELECT filing_id, 'closed', item_id, 'paid', created_at FROM filing_effect"
    )
    assert texts(chat) == [(OWNER, said)]


def test_a_thing_that_only_a_now_reminded_of(chat):  # noqa: F811
    """With #824: the "now" went and stays gone, and the line names the reminder set in its place."""
    now = [{"time": "now", "days_before": 19, "for": "member"}]
    [made] = says(chat, "remind Member now of the dentist", ("plan", VISIT | {"remind": now}))
    chat.clock.now += 30
    assert chat.reminders.fire_due() == 1
    chat.clock.now += 1000
    filing(chat, {"id": made["id"], "date": "2027-02-05"}, said=None)
    said = dict(texts(chat))
    assert said[MEMBER] == f"{MOVED} I will remind you on 5 February at 10:00."
    assert said[OWNER] == f"{MOVED} Member will get a reminder on 5 February at 10:00."


def test_whose_thing_it_is_when_the_move_gives_it_its_first_reminder(chat):  # noqa: F811
    """The "now" for the other one went, so it reminded nobody; its maker hears of the move by the other's document."""
    now = [{"time": "now", "days_before": 19, "for": "member"}]
    [made] = says(chat, "remind Member now of the dentist", ("plan", VISIT | {"remind": now}))
    chat.clock.now += 30
    assert chat.reminders.fire_due() == 1
    chat.clock.now += 1000
    filing(chat, {"id": made["id"], "date": "2027-02-05"}, said=None, sender="member")
    said = dict(texts(chat))
    assert said[OWNER] == MOVED
    assert said[MEMBER] == f"{MOVED} I will remind you on 5 February at 10:00."
