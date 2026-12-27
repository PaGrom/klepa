"""#895: a filing that nobody waits for (the catch-up, a record read again) moves a thing. Whom it concerns hears of it,
in a message that goes anyway when there is one."""

import json
from datetime import UTC, datetime

import pytest

from helpers import MEMBER, OWNER
from klepa_core import periods
from klepa_core.notices import MOVES_NAMED
from test_filing_turn import BILL
from test_memory_tools import call
from test_moved_by_a_filing import VISIT, at, ends, everything, other, starts, there
from test_notice_after_chat import CONCERT, EVENING, SAID, chat, says  # noqa: F401  (fixture)
from test_plan_tools import box, mem  # noqa: F401  (fixtures)

MOVED = "Moved, by a document of 16 January: “Dentist” is now on 5 February at 10:00."
YOURS = "I will remind you on 4 February at 19:00."


def paper(chat, sender="owner", *, private=False, came=(2027, 1, 16, 12)):  # noqa: F811
    """A record that came after the things were made, and its silent filing, which runs."""
    extraction, run = starts(chat, sender, fresh=False, private=private)
    moment = datetime(*came, tzinfo=UTC).isoformat()
    chat.conn.execute("UPDATE evidence SET received_at = ? WHERE id = ?", (moment, f"r{chat.n}"))
    return extraction, run


def files(chat, *plans, said=None, **of):  # noqa: F811
    extraction, run = paper(chat, **of)
    answers = [call(chat.box, "plan", plan, run_id=run) for plan in plans]
    ends(chat, extraction, run, said)
    return answers


def ticks(chat, after=30):  # noqa: F811
    """What is sent now: the chat and the text of each."""
    before = len(everything(chat))
    chat.clock.now += after
    chat.notices.tick()
    return everything(chat)[before:]


@pytest.fixture
def visit(chat):  # noqa: F811
    """A visit the owner asked to be reminded of; it is two days later now."""
    made = there(chat)
    at(chat, 2027, 1, 17, 12)
    return made


# ---- who hears of what ---------------------------------------------------------------------------------------------
def test_another_day(chat, visit):  # noqa: F811
    files(chat, {"id": visit, "date": "2027-02-05"})
    assert ticks(chat) == [(OWNER, f"{MOVED} {YOURS}")]
    assert ticks(chat, 3600) == []


def test_another_hour(chat, visit):  # noqa: F811
    files(chat, {"id": visit, "time": "11:30"})
    [(who, text)] = ticks(chat)
    assert who == OWNER
    assert text.startswith("Moved, by a document of 16 January: “Dentist” is now on 3 February at 11:30. ")


def test_a_paper_of_long_ago_has_its_year(chat, visit):  # noqa: F811
    chat.conn.execute("UPDATE item SET person_at = NULL")
    files(chat, {"id": visit, "date": "2027-02-05"}, came=(2025, 12, 3, 12))
    [(_, text)] = ticks(chat)
    assert text.startswith("Moved, by a document of 3 December 2025: ")


def test_only_another_time_of_the_reminder_says_nothing(chat, visit):  # noqa: F811
    """That reminder says it when it comes."""
    [answer] = files(chat, {"id": visit, "remind": [{"days_before": 2, "part": "evening"}]})
    assert answer["status"] == "changed"
    assert ticks(chat) == ticks(chat, 86400) == []


def test_no_reminder_any_more(chat, visit):  # noqa: F811
    files(chat, {"id": visit, "remind": []})
    assert ticks(chat) == [(
        OWNER,
        "Changed the reminders, by a document of 16 January: “Dentist”. There are no more reminders of it.",
    )]  # fmt: skip


def test_whoever_it_reminds_hears_each_of_their_own(chat):  # noqa: F811
    visit = there(chat, **other("both"))
    at(chat, 2027, 1, 17, 12)
    files(chat, {"id": visit, "date": "2027-02-05"}, sender="member")
    assert sorted(ticks(chat)) == [(OWNER, f"{MOVED} {YOURS}"), (MEMBER, f"{MOVED} {YOURS}")]


def test_the_papers_sender_hears_nothing_of_a_thing_that_is_not_theirs(chat):  # noqa: F811
    """Though they see it: they sent the paper long ago, and wait for no answer to it."""
    [matter] = says(chat, "a thing for all", ("matter", {"title": "Health"}))
    visit = there(chat, matter=matter["id"])
    at(chat, 2027, 1, 17, 12)
    files(chat, {"id": visit, "date": "2027-02-05"}, sender="member")
    assert [who for who, _ in ticks(chat)] == [OWNER]


def test_a_thing_that_reminds_nobody_is_told_to_who_made_it(chat):  # noqa: F811
    [matter] = says(chat, "a thing for all", ("matter", {"title": "Health"}))
    visit = there(chat, MEMBER, remind=[], matter=matter["id"])
    at(chat, 2027, 1, 17, 12)
    files(chat, {"id": visit, "date": "2027-02-05"})
    assert ticks(chat) == [(MEMBER, MOVED)]


def test_who_set_it_for_another_hears_that_it_is_off_once(chat):  # noqa: F811
    """In this message, and in none of its own."""
    visit = there(chat, **other("member"))
    at(chat, 2027, 1, 17, 12)
    count = len(everything(chat))
    files(chat, {"id": visit, "remind": []}, sender="member")
    assert len(everything(chat)) == count
    said = dict(ticks(chat))
    assert sorted(said) == [OWNER, MEMBER]
    for text in said.values():
        assert text.startswith("Changed the reminders, by a document of 16 January: “Dentist”.")
        assert text.endswith("There are no more reminders of it.")


def test_who_may_not_see_it_now_hears_only_that_it_reminds_them_no_more(chat):  # noqa: F811
    visit = there(chat, **other("both"))
    at(chat, 2027, 1, 17, 12)
    extraction, run = paper(chat, private=True)
    own = call(chat.box, "matter", {"title": "Results"}, run_id=run)["id"]
    call(chat.box, "plan", {"id": visit, "matter": own, "remind": [{}]}, run_id=run)
    ends(chat, extraction, run)
    assert dict(ticks(chat))[MEMBER] == "By a document of 16 January, you will get no more reminders: “Dentist”."


def test_there_and_back_says_nothing(chat, visit):  # noqa: F811
    files(chat, {"id": visit, "date": "2027-02-05"})
    files(chat, {"id": visit, "date": VISIT["date"]})
    assert ticks(chat) == []


def test_nor_a_thing_dropped_since(chat, visit):  # noqa: F811
    files(chat, {"id": visit, "date": "2027-02-05"})
    says(chat, "forget the dentist", ("drop", {"id": visit}))
    assert ticks(chat) == []


def test_nor_what_they_changed_since(chat, visit):  # noqa: F811
    files(chat, {"id": visit, "date": "2027-02-05"})
    says(chat, "the dentist is on the 8th", ("plan", {"id": visit, "date": "2027-02-08"}))
    assert ticks(chat) == []


def test_nor_what_is_past(chat, visit):  # noqa: F811
    files(chat, {"id": visit, "date": "2027-02-05"})
    chat.conn.execute("UPDATE item SET state = 'open'")
    at(chat, 2027, 2, 6, 12)
    chat.conn.execute("UPDATE filing_effect SET created_at = ?", (chat.clock.now - 60,))
    assert ticks(chat) == []


def test_nor_a_bills_other_due_day(chat):  # noqa: F811
    """Its own message in the morning gives it."""
    [answer] = files(chat, BILL | {"period": {"due_on": "2027-01-20"}})
    periods.ensure_rows(chat.conn, datetime(2027, 1, 15).date(), chat.reminders.zone, chat.clock.now)
    ticks(chat)  # the catch-up told of it
    at(chat, 2027, 1, 17, 12)
    [moved] = files(chat, {"id": answer["id"], "date": "2027-01-25", "repeat": {"kind": "monthly", "day": 25}})
    assert moved["status"] == "changed"
    assert ticks(chat) == []


def test_a_bill_that_is_none_any_more_is_told(chat):  # noqa: F811
    [answer] = files(chat, BILL | {"period": {"due_on": "2027-01-20"}})
    ticks(chat)
    at(chat, 2027, 1, 17, 12)
    files(chat, {"id": answer["id"], "nudge": False})
    [(who, text)] = ticks(chat)
    assert (who, text.split(".")[0]) == (OWNER, "Changed the reminders, by a document of 16 January: “pay heating”")


def test_a_thing_the_catch_up_made_is_told_once_as_it_is_now(chat):  # noqa: F811
    """Two old papers: the first makes the concert, the second moves it before anybody heard of it."""
    [made] = files(chat, CONCERT | EVENING | {"date": "2027-02-20"}, came=(2027, 1, 10, 12))
    files(chat, {"id": made["id"], "date": "2027-02-21"})
    [(_, text)] = ticks(chat)
    assert text.startswith("Added: Concert at the hall, 21.02 19:00.")
    assert ticks(chat, 3600) == []
    files(chat, {"id": made["id"], "date": "2027-02-22"}, came=(2027, 1, 17, 12))
    [(_, text)] = ticks(chat)
    assert text.startswith("Moved, by a document of 17 January: “Concert at the hall” is now on 22 February")


# ---- with no message of its own ------------------------------------------------------------------------------------
def test_first_in_the_catch_ups_message(chat, visit):  # noqa: F811
    files(chat, {"id": visit, "date": "2027-02-05"}, CONCERT | EVENING, said="Moved the dentist, added the concert.")
    assert ticks(chat) == [(OWNER, f"{MOVED} {YOURS}\nAdded: Concert at the hall")]
    assert ticks(chat, 3600) == []


def test_in_the_notice_of_a_paper_sent_just_now(chat, visit):  # noqa: F811
    files(chat, {"id": visit, "date": "2027-02-05"})
    extraction, run = starts(chat)
    call(chat.box, "plan", CONCERT | EVENING, run_id=run)
    ends(chat, extraction, run, SAID)
    assert ticks(chat) == []  # three minutes after the last one
    assert ticks(chat, 200) == [(OWNER, f"{MOVED} {YOURS}\n{SAID}")]
    assert ticks(chat, 3600) == []


def test_moved_by_an_old_paper_and_by_one_sent_just_now(chat, visit):  # noqa: F811
    """One line, of the last."""
    files(chat, {"id": visit, "date": "2027-02-05"})
    extraction, run = starts(chat)
    call(chat.box, "plan", {"id": visit, "date": "2027-02-06"}, run_id=run)
    ends(chat, extraction, run)
    [(_, text)] = ticks(chat, 200)
    assert text.startswith("Moved, by a new document: “Dentist” is now on 6 February at 10:00.")
    assert "\n" not in text
    assert ticks(chat, 3600) == []


def test_one_message_for_all_of_them_and_no_more_than_five_lines(chat):  # noqa: F811
    things = [there(chat, text=f"Visit {n}", date="2027-02-03", time=f"{n + 10}:00") for n in range(MOVES_NAMED + 2)]
    at(chat, 2027, 1, 17, 12)
    for thing in things:
        files(chat, {"id": thing, "date": "2027-02-05"})
    [(_, text)] = ticks(chat)
    assert len(text.split("\n")) == MOVES_NAMED + 1
    assert text.endswith("\nand 2 more")
    assert ticks(chat, 3600) == []


def fresh(chat, *plans, said=None, sender="owner"):  # noqa: F811
    extraction, run = starts(chat, sender)
    for plan in plans:
        call(chat.box, "plan", plan, run_id=run)
    ends(chat, extraction, run, said)


def test_whom_the_old_paper_took_off_hears_of_it_though_one_sent_just_now_follows(chat):  # noqa: F811
    visit = there(chat, **other("both"))
    at(chat, 2027, 1, 17, 12)
    chat.conn.execute("UPDATE item SET person_at = NULL")
    files(chat, {"id": visit, "date": "2027-02-05", "remind": EVENING["remind"]})
    fresh(chat, {"id": visit, "date": "2027-02-06"})
    said = dict(ticks(chat, 200))
    assert said[OWNER].startswith("Moved, by a new document: “Dentist” is now on 6 February at 10:00.")
    assert said[MEMBER].endswith("I will not remind you of it any more.")
    assert ticks(chat, 3600) == []


def test_so_does_who_set_a_reminder_for_another(chat):  # noqa: F811
    evening = EVENING["remind"][0]
    visit = there(chat, MEMBER, remind=[evening | {"for": "owner"}, {"days_before": 3, "for": "owner"}])
    chat.conn.execute("UPDATE reminder SET created_by = 'owner' WHERE days_before = 3")
    chat.conn.execute("UPDATE item SET person_at = NULL")
    at(chat, 2027, 1, 17, 12)
    files(chat, {"id": visit, "remind": [{"days_before": 3}]})
    fresh(chat, {"id": visit, "time": "11:00"})
    assert "is off." in dict(ticks(chat, 200))[MEMBER]


def test_the_new_papers_words_hide_no_loss_of_the_old_one(chat):  # noqa: F811
    """The owner is reminded no more since the old paper, and the new one's filing does not know it."""
    visit = there(chat, **other("both"))
    at(chat, 2027, 1, 17, 12)
    chat.conn.execute("UPDATE item SET person_at = NULL")
    files(chat, {"id": visit, **EVENING}, sender="member")  # a record of the member's: it reminds them alone
    fresh(chat, {"id": visit, "date": "2027-02-06"}, said="The dentist is on 6 February at 10:00 now.")
    assert "I will not remind you of it any more." in dict(ticks(chat, 200))[OWNER]


def test_nor_in_the_notice_of_a_paper_about_something_else(chat):  # noqa: F811
    visit = there(chat, **other("both"))
    at(chat, 2027, 1, 17, 12)
    chat.conn.execute("UPDATE item SET person_at = NULL")
    files(chat, {"id": visit, **EVENING})  # the owner's record: it reminds the member no more
    fresh(chat, {"id": visit, "date": "2027-02-06"}, said="The dentist is on 6 February at 10:00 now.")
    fresh(chat, CONCERT | EVENING, said="I added the concert.", sender="member")
    text = dict(ticks(chat, 200))[MEMBER]
    assert "I will not remind you of it any more." in text
    assert "I added the concert." in text


def test_nor_the_last_day_it_gave(chat, visit):  # noqa: F811
    files(chat, {"id": visit, "until": "2027-02-08"})
    fresh(chat, {"id": visit, "date": "2027-02-06"}, said="The dentist is on 6 February at 10:00 now.")
    [(_, text)] = ticks(chat, 200)
    assert "8 February" in text


def test_nor_another_repeat(chat, visit):  # noqa: F811
    files(chat, {"id": visit, "repeat": {"kind": "days", "every": 3}})
    fresh(chat, {"id": visit, "date": "2027-02-06"}, said="The dentist is on 6 February at 10:00 now.")
    assert ticks(chat, 200)[0][1].startswith("Moved, by a new document")


def test_who_sends_the_new_paper_hears_that_the_old_one_took_theirs_for_another_off(chat):  # noqa: F811
    evening = EVENING["remind"][0]
    visit = there(chat, remind=[evening | {"for": "member"}, {"days_before": 3}])
    at(chat, 2027, 1, 17, 12)
    chat.conn.execute("UPDATE item SET person_at = NULL")
    files(chat, {"id": visit, "remind": [{"days_before": 3}]})
    fresh(chat, {"id": visit, "date": "2027-02-06"}, said="The dentist is on 6 February at 10:00 now.")
    assert "Your reminder for Member is off." in dict(ticks(chat, 200))[OWNER]


def test_an_old_paper_at_work_does_not_hold_the_notice_of_one_sent_just_now(chat, visit):  # noqa: F811
    _, run = paper(chat)
    call(chat.box, "plan", {"id": visit, "remind": [{"days_before": 2, "part": "evening"}]}, run_id=run)
    fresh(chat, {"id": visit, "date": "2027-02-06"})
    assert len(ticks(chat, 200)) == 1


def test_the_new_papers_own_words_stay(chat, visit):  # noqa: F811
    """What the old one did, another time of the reminder, is nothing to tell."""
    files(chat, {"id": visit, "remind": [{"days_before": 2, "part": "evening"}]})
    said = "The dentist is on 6 February at 10:00 now, take the card along."
    fresh(chat, {"id": visit, "date": "2027-02-06"}, said=said)
    assert ticks(chat, 200) == [(OWNER, said)]


def test_the_same_move_is_not_said_twice(chat, visit):  # noqa: F811
    files(chat, {"id": visit, "date": "2027-02-05"})
    said = "The dentist is on 6 February at 10:00 now, and I added the concert."
    fresh(chat, {"id": visit, "date": "2027-02-06"}, CONCERT | EVENING, said=said)
    assert ticks(chat, 200) == [(OWNER, said)]


# ---- when ----------------------------------------------------------------------------------------------------------
def test_when_no_old_paper_waits(chat, visit):  # noqa: F811
    files(chat, {"id": visit, "date": "2027-02-05"})
    extraction, run = paper(chat)
    assert ticks(chat) == []
    ends(chat, extraction, run)
    assert len(ticks(chat)) == 1


@pytest.mark.parametrize("now", [(2027, 2, 2, 12), (2027, 2, 4, 12)])
def test_in_three_minutes_when_the_old_or_the_new_day_is_near(chat, visit, now):  # noqa: F811
    """Also while the paper that moved it is at work: it may take long over the rest."""
    at(chat, *now)
    _, run = paper(chat)
    call(chat.box, "plan", {"id": visit, "date": "2027-02-05"}, run_id=run)
    assert ticks(chat) == []
    assert len(ticks(chat, 180)) == 1


def test_near_ones_moved_one_after_another_come_in_one_message(chat):  # noqa: F811
    things = [there(chat, text=f"Visit {n}", date="2027-02-03", time=f"{n + 10}:00") for n in range(3)]
    at(chat, 2027, 2, 2, 12)
    paper(chat)
    for thing in things:
        files(chat, {"id": thing, "time": "09:00"})
        assert ticks(chat, 60) == []
    [(_, text)] = ticks(chat, 180)
    assert len(text.split("\n")) == 3


def test_a_thing_of_every_week_is_near_on_the_eve_of_any_of_its_days(chat):  # noqa: F811
    course = there(chat, text="Course", date="2027-01-20", repeat={"kind": "weekly", "weekdays": ["wed"]})
    at(chat, 2027, 2, 2, 12)  # a Tuesday
    files(chat, {"id": course, "time": "08:30"})
    paper(chat)
    assert len(ticks(chat, 200)) == 1


def test_a_day_at_most_when_old_papers_go_on_and_on(chat, visit):  # noqa: F811
    files(chat, {"id": visit, "date": "2027-02-05"})
    paper(chat)
    assert ticks(chat, 3600) == []
    assert len(ticks(chat, 86400)) == 1


def test_they_all_go_when_the_first_has_waited_a_day(chat):  # noqa: F811
    things = [there(chat, text=f"Visit {n}", date="2027-02-13", time=f"{n + 10}:00") for n in range(3)]
    at(chat, 2027, 1, 17, 12)
    paper(chat)
    for thing in things:
        files(chat, {"id": thing, "date": "2027-02-15"})
        assert ticks(chat, 600) == []
    [(_, text)] = ticks(chat, 86400 - 1500)
    assert len(text.split("\n")) == 3
    assert ticks(chat, 3600) == []


def test_at_night_only_whom_that_reminder_reminds(chat):  # noqa: F811
    visit = there(chat, **other("both"))
    at(chat, 2027, 1, 17, 12)
    files(chat, {"id": visit, "date": "2027-02-05"})
    chat.conn.execute("UPDATE reminder SET recipients = '[\"owner\"]'")
    at(chat, 2027, 1, 18, 2)
    chat.conn.execute("UPDATE reminder SET next_due = ?, exact = 1, night_ok = 1", (chat.clock.now - 1,))
    count = len(everything(chat))
    chat.reminders.fire_due()
    assert MEMBER not in [who for who, _ in everything(chat)[count:]]
    assert any(text.startswith("Moved") for who, text in everything(chat)[count:] if who == OWNER)
    at(chat, 2027, 1, 18, 9)
    assert [who for who, _ in ticks(chat)] == [MEMBER]


def test_before_a_reminder_of_the_thing(chat, visit):  # noqa: F811
    """Else the reminder names a day nobody was told of."""
    files(chat, {"id": visit, "date": "2027-01-20", "remind": [{"days_before": 2, "part": "evening"}]})
    paper(chat)
    due = chat.conn.execute("SELECT next_due FROM reminder WHERE state = 'active'").fetchone()[0]
    chat.clock.now = due + 1
    count = len(everything(chat))
    assert chat.reminders.fire_due() == 1
    first, second = everything(chat)[count:]
    assert first[1].startswith("Moved, by a document of 16 January: “Dentist” is now")
    assert second[1].startswith("Reminder")
    assert ticks(chat, 3600) == []


def test_never_at_night(chat, visit):  # noqa: F811
    at(chat, 2027, 1, 17, 23, 30)
    files(chat, {"id": visit, "date": "2027-02-05"})
    assert ticks(chat) == []
    at(chat, 2027, 1, 18, 8, 1)
    assert len(ticks(chat)) == 1


# ---- what cannot be told -------------------------------------------------------------------------------------------
def test_one_whose_line_cannot_be_made_keeps_no_other_back(chat, visit):  # noqa: F811
    other_one = there(chat, text="Notary", date="2027-02-10")
    at(chat, 2027, 1, 18, 12)
    for thing in (visit, other_one):
        files(chat, {"id": thing, "date": "2027-02-12"}, came=(2027, 1, 18, 9))
    chat.conn.execute("UPDATE item SET on_date = 'soon' WHERE id = 1")
    [(_, text)] = ticks(chat)
    assert "Notary" in text
    assert chat.conn.execute("SELECT COUNT(*) FROM event_log WHERE kind = 'notice_set_aside'").fetchone()[0] == 1


def test_one_persons_message_that_fails_keeps_no_others_back(chat, monkeypatch):  # noqa: F811
    visit = there(chat, **other("both"))
    at(chat, 2027, 1, 17, 12)
    files(chat, {"id": visit, "date": "2027-02-05"})
    send = chat.notices.outbox.enqueue_text

    def fails(key, chat_id, *rest, **more):
        if chat_id == OWNER:
            raise ValueError("no")
        return send(key, chat_id, *rest, **more)

    monkeypatch.setattr(chat.notices.outbox, "enqueue_text", fails)
    assert [who for who, _ in ticks(chat)] == [MEMBER]


def test_a_paper_with_no_time_has_no_day_of_1970(chat, visit):  # noqa: F811
    chat.conn.execute("UPDATE item SET person_at = NULL")
    files(chat, {"id": visit, "date": "2027-02-05"})
    chat.conn.execute("UPDATE evidence SET received_at = '?'")
    [(_, text)] = ticks(chat)
    assert text.startswith("Moved, by a document of 17 January: ")  # when it was filed


def test_the_key_says_what_kind_of_message_it_is(chat, visit):  # noqa: F811
    """Klepa's own messages of the last day are in the person's next turn (`host/recent.py`), by this kind."""
    files(chat, {"id": visit, "date": "2027-02-05"})
    ticks(chat)
    assert chat.conn.execute("SELECT idempotency_key FROM outbound ORDER BY id DESC").fetchone()[0].startswith("filed:")
    kept = chat.conn.execute("SELECT effects FROM filing_notice ORDER BY id DESC").fetchone()[0]
    assert json.loads(kept) == [row[0] for row in chat.conn.execute("SELECT id FROM filing_effect")]
