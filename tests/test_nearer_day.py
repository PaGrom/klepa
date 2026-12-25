"""#897: a thing moved to a nearer day with a new set of reminders is not held by the old one, which goes. #916: a
reminder that already went is not told to its author as cancelled. #917: a word when a moved thing has none left."""

import pytest

from helpers import MEMBER, OWNER
from klepa_core.host.tools import ToolRefused
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture box needs)
from test_moved_by_a_filing import MOVED, SAYS_IT, VISIT, everything, filing, texts, there
from test_notice_after_chat import chat, says  # noqa: F401  (chat is a fixture)
from test_now_and_a_move import to_come
from test_now_once_more import again
from test_plan_tools import box, rows  # noqa: F401  (box is a fixture)
from test_tools import read_as, store

EVENING = {"days_before": 1, "part": "evening"}
DENTIST = {"text": "dentist", "date": "2027-02-05", "time": "10:00", "todo": False, "remind": [EVENING]}
TODAY = {"date": "2027-01-15", "time": "20:00"}  # it is about 9:00 of that day


def set_there(box, **more):  # noqa: F811
    turn(box, OWNER, "run-1", "remind me of the dentist the evening before", 10)
    call(box, "plan", DENTIST | more)
    again(box)


def change(box, **params):  # noqa: F811
    return call(box, "plan", {"id": "i1"} | params, run_id="run-2")


# ---- #897 ------------------------------------------------------------------------------------------------------------
def test_the_old_reminder_does_not_hold_a_move_that_takes_it_off(box):  # noqa: F811
    set_there(box)
    assert change(box, **TODAY, remind=[{"part": "evening"}])["status"] == "changed"
    assert to_come(box) == [("2027-01-15 19:00:00", '["owner"]')]
    assert rows(box[0].conn, "SELECT on_date, at_time FROM item") == [("2027-01-15", "20:00")]


def test_nor_when_all_go(box):  # noqa: F811
    set_there(box)
    assert change(box, **TODAY, remind=[])["status"] == "changed"
    assert to_come(box) == []


@pytest.mark.parametrize("named", [{}, {"remind": [EVENING]}, {"remind": [{"part": "evening"}, EVENING]}])
def test_one_that_stays_must_still_have_a_time_ahead(box, named):  # noqa: F811
    set_there(box)
    with pytest.raises(ToolRefused, match="that time has passed"):
        change(box, **TODAY, **named)
    assert rows(box[0].conn, "SELECT on_date FROM item") == [("2027-02-05",)]
    assert to_come(box) == [("2027-02-04 19:00:00", '["owner"]')]


def test_the_refusal_says_the_way_out(box):  # noqa: F811
    set_there(box)
    with pytest.raises(ToolRefused, match=r"^its reminder cannot go with it: that time has passed\. Name its"):
        change(box, **TODAY)


def test_the_old_time_named_anew_is_good_when_it_is_ahead(box):  # noqa: F811
    """The old one would follow the thing to its new hour, which is past."""
    turn(box, OWNER, "run-1", "remind me of the dentist at 10:00", 10)
    call(box, "plan", DENTIST | {"date": "2027-01-15", "remind": [{}]})
    again(box)
    assert change(box, time="09:10", remind=[{"time": "10:00"}])["status"] == "changed"
    assert to_come(box) == [("2027-01-15 10:00:00", '["owner"]')]


@pytest.mark.parametrize("allowed", [0, 1])
def test_no_night_is_asked_about_for_one_that_goes(box, allowed):  # noqa: F811
    """At the thing's time, which is at night now, whether it was allowed another night before or not."""
    set_there(box, remind=[{}])
    box[0].conn.execute("UPDATE reminder SET night_ok = ?", (allowed,))
    answer = change(box, time="07:00", remind=[EVENING])
    assert answer["status"] == "changed"
    assert to_come(box) == [("2027-02-04 19:00:00", '["owner"]')]


def test_a_night_is_asked_about_for_one_that_stays(box):  # noqa: F811
    set_there(box, remind=[{}])
    assert change(box, time="07:00")["status"] == "not_set"


def test_one_whose_new_one_waits_for_the_press_goes_all_the_same(box):  # noqa: F811
    """On the old day it would remind of a day the thing is not on."""
    set_there(box)
    turn(box, OWNER, "run-3", "the dentist is today at eight", 12)
    store(box[0].conn, "ev-letter", "owner", "letter.pdf")
    read_as(box[0].conn, "ev-letter", "The visit is on 15 January.")
    call(box, "get", {"id": "ev-letter"}, run_id="run-3")
    answer = call(box, "plan", {"id": "i1", "remind": [{"part": "evening", "for": "member"}]} | TODAY, run_id="run-3")
    [waits] = [one for one in answer["reminders"] if one["status"] == "waits_for_the_persons_button"]
    assert "stays as it was" not in waits["say"]
    assert [one["for"] for one in answer["reminders"] if one["status"] == "taken off"] == [["Owner"]]
    assert to_come(box) == []


def test_at_night_it_stays_till_the_press_and_is_asked_about(box):  # noqa: F811
    """It could follow the thing, so it is there until its new one is set (#612): the night is asked about first."""
    set_there(box, remind=[{}])
    turn(box, OWNER, "run-3", "the dentist is at seven", 12)
    store(box[0].conn, "ev-letter", "owner", "letter.pdf")
    read_as(box[0].conn, "ev-letter", "The visit is at 07:00.")
    call(box, "get", {"id": "ev-letter"}, run_id="run-3")
    new = {"id": "i1", "time": "07:00", "remind": [EVENING | {"for": "member"}]}
    assert call(box, "plan", new, run_id="run-3")["status"] == "not_set"
    assert to_come(box) == [("2027-02-05 10:00:00", '["owner"]')]


def test_a_document_moves_it_nearer(chat):  # noqa: F811
    visit = there(chat)
    filing(chat, {"id": visit} | TODAY | {"remind": [{"part": "evening"}]}, said=None)
    assert texts(chat) == [
        (OWNER, "Moved, by a new document: “Dentist” is now today at 20:00. I will remind you today at 19:00.")
    ]


def test_a_done_thing_a_document_moves_nearer_is_open_again(chat):  # noqa: F811
    visit = there(chat)
    says(chat, "it is done", ("done", {"id": visit}))
    chat.clock.now += 1000
    filing(chat, {"id": visit} | TODAY | {"remind": [{"part": "evening"}]}, said=None)
    assert chat.conn.execute("SELECT state FROM item").fetchone()[0] == "open"
    assert chat.conn.execute("SELECT COUNT(*) FROM item_done").fetchone()[0] == 0
    assert len(texts(chat)) == 1


@pytest.mark.parametrize("remind", [[], [{"part": "evening"}]])
def test_a_done_thing_moved_nearer_by_a_person_too(box, remind):  # noqa: F811
    """As it is when its old reminder can follow it."""
    set_there(box)
    call(box, "done", {"id": "i1"}, run_id="run-2")
    change(box, **TODAY, remind=remind)
    assert rows(box[0].conn, "SELECT state FROM item") == [("open",)]


def test_what_a_done_thing_has_besides_is_named(box):  # noqa: F811
    set_there(box, remind=[EVENING, {}])
    call(box, "done", {"id": "i1"}, run_id="run-2")
    answer = change(box, time="07:30", remind=[EVENING])
    assert [one["status"] for one in answer["reminders"]] == ["kept"]
    assert to_come(box) == [("2027-02-04 19:00:00", '["owner"]')]


# ---- #916 ------------------------------------------------------------------------------------------------------------
NOW = {"time": "now", "days_before": 19, "for": "member"}


def went(chat, **more):  # noqa: F811
    """The owner's "now" for the member, of a visit in February; it went."""
    [made] = says(chat, "remind Member now of the dentist", ("plan", VISIT | {"remind": [NOW]} | more))
    chat.clock.now += 30
    assert chat.reminders.fire_due() == 1
    chat.conn.execute("UPDATE outbound SET state = 'CONFIRMED', telegram_message_id = id")
    chat.clock.now += 1000
    return made["id"]


NEW_SET = {"remind": [{"days_before": 1, "part": "evening"}]}


def test_a_reminder_that_went_is_not_told_as_cancelled_by_a_document(chat):  # noqa: F811
    visit = went(chat)
    count = len(everything(chat))
    filing(chat, {"id": visit} | NEW_SET, said=None, sender="member")
    texts(chat)
    assert [text for who, text in everything(chat)[count:] if who == OWNER] == []


@pytest.mark.parametrize("words", [True, False])
def test_nor_by_a_person(chat, words):  # noqa: F811
    """Whether a turn wrote its words, as it does in a family, or Core's template went."""
    chat.reminders.words = words
    visit = went(chat)
    chat.conn.execute("UPDATE reminder_words SET state = 'said'")
    count = len(everything(chat))
    says(chat, "remind me the evening before", ("plan", {"id": visit} | NEW_SET), who=MEMBER)
    assert [text for who, text in everything(chat)[count:] if who == OWNER] == []


@pytest.mark.parametrize("by", ["document", "person"])
@pytest.mark.parametrize("waits", ["words", "send"])
def test_one_whose_message_is_not_out_yet_is(chat, waits, by):  # noqa: F811
    """A turn writes its words still, or its send waits for Telegram: it is taken back, and its author knows."""
    chat.reminders.words = waits == "words"
    [made] = says(chat, "remind Member now of the dentist", ("plan", VISIT | {"remind": [NOW]}))
    chat.clock.now += 30
    chat.reminders.fire_due()
    chat.conn.execute("UPDATE outbound SET state = 'RETRY_WAIT' WHERE idempotency_key LIKE 'reminder:%'")
    count = len(everything(chat))
    if by == "document":
        filing(chat, {"id": made["id"]} | NEW_SET, said=None, sender="member")
    else:
        says(chat, "remind me the evening before", ("plan", {"id": made["id"]} | NEW_SET), who=MEMBER)
    if by == "document":  # by its notice, a few minutes later (#921)
        assert [text for who, text in everything(chat)[count:] if who == OWNER] == []
        texts(chat)
    told = [text for who, text in everything(chat)[count:] if who == OWNER]
    assert len(told) == 1
    assert ("Your reminder for Member is off." if by == "document" else "cancelled your reminder") in told[0]


@pytest.mark.parametrize("by", ["document", "person"])
def test_one_still_to_come_is(chat, by):  # noqa: F811
    visit = there(chat, remind=[{"days_before": 1, "part": "evening", "for": "member"}])
    count = len(everything(chat))
    new = {"id": visit, "remind": [{"days_before": 2, "part": "evening"}]}
    if by == "document":
        filing(chat, new, said=None, sender="member")
    else:
        says(chat, "remind me two days before", ("plan", new), who=MEMBER)
    texts(chat)
    [text] = [text for who, text in everything(chat)[count:] if who == OWNER]
    assert ("Your reminder for Member is off." if by == "document" else "cancelled your reminder") in text


# ---- #917 ------------------------------------------------------------------------------------------------------------
NOTHING = "There are no more reminders of it."


@pytest.mark.parametrize("said", [None, "The dentist is on 5 February at 07:30."])
def test_a_document_moves_it_into_the_night_and_nothing_reminds_of_it(chat, said):  # noqa: F811
    visit = went(chat)
    filing(chat, {"id": visit, "date": "2027-02-05", "time": "07:30"}, said=said)
    assert sorted(texts(chat)) == [(who, f"{MOVED[:-6]}07:30. {NOTHING}") for who in (OWNER, MEMBER)]


def test_there_and_back_into_the_night_too(chat):  # noqa: F811
    """What the first document set goes with the second: nothing reminds, on the day it was on before."""
    visit = went(chat)
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None)
    filing(chat, {"id": visit, "date": "2027-02-03", "time": "07:30", "remind": []}, said=None)
    line = f"Moved, by a new document: “Dentist” is now on 3 February at 07:30. {NOTHING}"
    assert sorted(texts(chat)) == [(OWNER, line), (MEMBER, line)]


def test_by_day_it_is_reminded_of_at_its_time(chat):  # noqa: F811
    visit = went(chat)
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None)
    assert all(text.startswith(MOVED) and "no more reminders" not in text for _, text in texts(chat))


def test_another_hour_of_the_same_day_is_told_to_whom_it_had_reminded(chat):  # noqa: F811
    """No word that nothing more reminds of it: the reminder of that day may well have come."""
    visit = went(chat)
    filing(chat, {"id": visit, "time": "11:00"}, said=None)
    assert sorted(texts(chat)) == [
        (who, "Moved, by a new document: “Dentist” is now on 3 February at 11:00.") for who in (OWNER, MEMBER)
    ]


def test_whom_a_person_reminded_since_is_not_told_of_the_move(chat):  # noqa: F811
    visit = there(chat, remind=[])
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None)
    chat.clock.now += 1
    says(chat, "remind Member now", ("plan", {"id": visit, "remind": [NOW | {"days_before": 21}]}))
    chat.clock.now += 30
    assert chat.reminders.fire_due() == 1
    assert MEMBER not in dict(texts(chat))


def test_nor_whose_reminder_was_taken_off_before(chat):  # noqa: F811
    visit = there(chat, remind=[{"days_before": 1, "part": "evening", "for": "member"}])
    says(chat, "no reminders of it", ("plan", {"id": visit, "remind": []}))
    chat.clock.now += 1000
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None)
    assert texts(chat) == [(OWNER, MOVED)]


def test_of_a_thing_nobody_was_ever_reminded_of_it_is_not_said(chat):  # noqa: F811
    visit = there(chat, remind=[])
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None)
    assert texts(chat) == [(OWNER, MOVED)]


def test_nor_when_its_own_words_say_all(chat):  # noqa: F811
    visit = there(chat, remind=[])
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=SAYS_IT)
    assert texts(chat) == [(OWNER, SAYS_IT)]


@pytest.mark.parametrize("gone_out", [True, False])
def test_a_person_who_moves_it_into_the_night_is_offered_one(chat, gone_out):  # noqa: F811
    visit = went(chat) if gone_out else there(chat, remind=[NOW])
    moved = {"id": visit, "date": "2027-02-05", "time": "07:30"}
    [answer] = says(chat, "the dentist is on the fifth at 7:30", ("plan", moved))
    assert "it has no reminder now" in answer["say"]
