"""#793: a change of a thing that reminds another member follows the rule of a new reminder once a record or a forward
was seen: new words, or the same ones sooner, need that member's name in the person's own words, or the press. What
sends nothing new stays free, and so does a simple order of the person's own. #811: a further removal by name does not
reach a thing that reminds somebody else only."""

from datetime import date
from datetime import time as time_of_day

import pytest

from helpers import MEMBER, OWNER
from klepa_core import matters
from klepa_core.called import only_says
from klepa_core.host.tools import ToolRefused
from test_filing_turn import fb, filing_run  # noqa: F401  (fb is a fixture)
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture box needs)
from test_one_message import EVERY_HOUR, WAITS, a_letter, press, sent
from test_own_change import BREAD
from test_plan_tools import at, box, rows, texts  # noqa: F401  (box is a fixture)
from test_tools import store

STEERED = "what does this letter say?"
ANEW = "Name every reminder of it with remind"


def bread(box, said=STEERED, who=OWNER, thing=BREAD, letter=True):  # noqa: F811
    """`who` set it for Member in their own words; then the owner reads a letter and says this."""
    turn(box, who, "run-1", "Remind Member about it", 10 if who == OWNER else 20)
    call(box, "plan", thing)
    turn(box, OWNER, "run-2", said, 30)
    if letter:
        a_letter(box)
        call(box, "get", {"id": "ev-letter"}, run_id="run-2")


def change(box, params, run_id="run-2"):  # noqa: F811
    return call(box, "plan", {"id": "i1"} | params, run_id=run_id)


def kept(box):  # noqa: F811
    return rows(box[0].conn, "SELECT text, start_date, at_time FROM reminder WHERE state != 'cancelled' ORDER BY id")


AS_IT_WAS = [("buy bread", "2027-01-15", "16:00")]


# ---- new words ------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("more", [{}, {"time": "now"}, {"date": "2027-01-16"}, {"todo": True}])
def test_a_letters_words_do_not_reach_another_member(box, more):  # noqa: F811
    bread(box)
    with pytest.raises(ToolRefused, match=ANEW):
        change(box, {"text": "pay account 1234"} | more)
    assert kept(box) == AS_IT_WAS
    assert rows(box[0].conn, "SELECT text FROM item") == [("buy bread",)]
    assert sent(box) == []


@pytest.mark.parametrize("time", ["16:00", "17:00", "now"])
def test_named_anew_they_wait_for_the_press_and_the_old_words_stay_till_then(box, time):  # noqa: F811
    bread(box)
    answer = change(box, {"text": "pay account 1234", "remind": [{"for": "member", "time": time}]})
    assert [one["status"] for one in answer["reminders"]] == [WAITS, "stands"]
    assert kept(box) == AS_IT_WAS
    assert sent(box) == []
    press(box)
    assert [one[0] for one in kept(box)] == ["pay account 1234"]


def test_a_reminder_for_the_person_beside_it_takes_the_words(box):  # noqa: F811
    bread(box, thing=BREAD | {"remind": [{"time": "15:00"}, {"for": "member", "time": "16:00"}]})
    change(box, {"text": "pay account 1234", "remind": [{"time": "15:00"}, {"for": "member", "time": "16:00"}]})
    assert [one[0] for one in kept(box)] == ["pay account 1234", "buy bread"]


@pytest.mark.parametrize(
    ("said", "text"),
    [
        ("and milk too", "buy bread and milk"),
        ("Add the milk.", "buy milk, bread"),
        ("not bread, milk", "buy milk"),
        ("better 2 loaves", "buy 2 loaves"),
        ("remind Member to pay account 1234 instead", "pay account 1234"),
        ("Can you add milk?", "buy bread, milk"),
    ],
)
def test_words_of_the_persons_own_need_no_press(box, said, text):  # noqa: F811
    bread(box, said)
    assert change(box, {"text": text})["status"] == "changed"
    assert [one[0] for one in kept(box)] == [text]
    turn(box, OWNER, "run-3", "better at five", 31)  # and it stays theirs: another time needs none either
    answer = change(box, {"remind": [{"for": "member", "time": "17:00"}]}, "run-3")
    assert [one["status"] for one in answer["reminders"]] == ["set"]


def test_nor_do_they_with_a_time_of_ones_own_beside_them(box):  # noqa: F811
    bread(box, "and milk too, right now")
    answer = change(box, {"text": "buy bread and milk", "remind": [{"for": "member", "time": "now"}]})
    assert [one["status"] for one in answer["reminders"]] == ["set"]


@pytest.mark.parametrize(
    ("said", "old", "new"),
    [
        ("give 1.5 ml", "give 1 ml", "give 15 ml"),
        ("add the milk", "do not buy bread", "buy bread, milk"),
        ("do not pay account 1234", "buy bread", "pay account 1234"),
        ("should she pay 1234?", "buy bread", "pay 1234"),
        ("what of the milk", "buy bread", "buy bread, milk 1234"),
        ("add milk", "buy bread", "buy bread, milk \U0001f6ab"),
        ("call Ann, then Bob", "call Kim before Lee", "call Lee before Kim"),
        ("", "buy bread", "buy bread now"),
        ("add milk-free cream", "buy bread", "buy bread, milk"),
        ("yes, do it", "give half a pill", "give a pill"),
        ("add milk", "buy \U0001f6ab bread", "buy milk bread"),
        ("add milk", "buy no bread", "buy milk bread"),
    ],
)
def test_words_they_did_not_say_are_not_theirs(said, old, new):
    assert not only_says(said, old, new)


@pytest.mark.parametrize(
    ("said", "old", "new"),
    [
        ("do not forget the milk", "buy bread", "buy bread and milk"),
        ("give 1.5 ml", "give 1 ml", "give 1.5 ml"),
        ("drop the milk from it", "buy bread and milk", "buy bread"),
        ("add tomatoes", "buy bread", "Buy bread, tomato."),
    ],
)
def test_words_they_said_are(said, old, new):
    assert only_says(said, old, new)


def test_a_forwarded_text_gives_no_words(box):  # noqa: F811
    bread(box, letter=False)
    turn(box, OWNER, "run-3", "add milk", 31, forwarded=True)
    with pytest.raises(ToolRefused, match=ANEW):
        change(box, {"text": "buy bread, milk"}, "run-3")


def test_with_nothing_read_a_change_is_free(box):  # noqa: F811
    bread(box, letter=False)
    assert change(box, {"text": "pay account 1234", "time": "15:00"})["status"] == "changed"
    assert kept(box) == [("pay account 1234", "2027-01-15", "15:00")]


def test_nor_does_a_thing_that_becomes_a_bill_ask(box):  # noqa: F811
    """Its reminders go; the bill's own come each morning."""
    bread(box)
    change(box, {"text": "pay account 1234", "kind": "due", "nudge": True, "repeat": {"kind": "monthly", "day": 15}})
    assert kept(box) == []


def test_a_now_of_another_member_moved_says_nothing_new(box):  # noqa: F811
    """A thing only a "now" reminded of comes at its new time (#824), but not with a letter's words."""
    bread(box, thing=BREAD | {"todo": False, "time": "16:00", "remind": [{"for": "member", "time": "now"}]})
    assert len(sent(box)) == 1
    with pytest.raises(ToolRefused, match=ANEW):
        change(box, {"text": "pay account 1234", "time": "18:00"})
    assert change(box, {"time": "18:00"})["status"] == "changed"


def test_new_words_of_a_thing_that_came_wait_till_they_are_asked_for(box):  # noqa: F811
    """It is over, so its new name sends nothing; brought back on a later day it says what it said."""
    bread(box, thing=BREAD | {"todo": False})
    at(box, 2027, 1, 15, 16, 0, 5)
    box[0].reminders.step()
    turn(box, OWNER, "run-3", STEERED, 31)
    call(box, "get", {"id": "ev-letter"}, run_id="run-3")
    new = {"text": "pay account 1234", "remind": [{"for": "member", "time": "16:00"}]}
    with pytest.raises(ToolRefused, match=ANEW):  # both at once would say the new ones
        change(box, {"text": "pay account 1234", "date": "2027-01-16"}, "run-3")
    answer = change(box, new, "run-3")  # the one that came is all of it
    assert (answer["status"], WAITS in [one["status"] for one in answer["reminders"]]) == ("changed", False)
    change(box, {"date": "2027-01-16"}, "run-3")
    assert kept(box) == [("buy bread", "2027-01-16", "16:00")]


def test_brought_back_with_them_it_waits(box):  # noqa: F811
    bread(box, thing=BREAD | {"todo": False})
    at(box, 2027, 1, 15, 16, 0, 5)
    box[0].reminders.step()
    new = {"text": "pay account 1234", "remind": [{"for": "member", "time": "16:00"}]}
    answer = change(box, new | {"date": "2027-01-16"})
    assert WAITS in [one["status"] for one in answer["reminders"]]
    assert [one[0] for one in kept(box)] == ["buy bread"]


def test_what_comes_every_hour_till_it_is_done_takes_no_letters_words(box):  # noqa: F811
    bread(box, thing=BREAD | {"todo": True, "remind": [{"for": "member", "time": "16:00", "comes_again": EVERY_HOUR}]})
    at(box, 2027, 1, 15, 16, 0, 5)
    box[0].reminders.step()
    with pytest.raises(ToolRefused, match=ANEW):
        change(box, {"text": "pay account 1234"})
    with pytest.raises(ToolRefused, match="that time has passed"):  # never "changed" while the old words go on
        change(box, {"text": "pay account 1234", "remind": [{"for": "member", "time": "16:00"}]})
    change(box, {"text": "pay account 1234", "remind": [{"for": "member", "time": "18:00"}]})
    assert [one[0] for one in kept(box)] == ["buy bread"]


# ---- the same words, sooner -----------------------------------------------------------------------------------------
BOTH = BREAD | {"remind": [{"for": "both", "time": "16:00"}], "time": "16:00"}


@pytest.mark.parametrize("sooner", [{"time": "now"}, {"time": "13:00"}])
def test_what_another_set_does_not_come_sooner_by_a_letter(box, sooner):  # noqa: F811
    bread(box, who=MEMBER, thing=BOTH)
    with pytest.raises(ToolRefused, match=ANEW):
        change(box, sooner)
    assert kept(box) == AS_IT_WAS


@pytest.mark.parametrize("again", [{"time": "now"}, {"time": "18:00"}])
def test_nor_is_what_came_already_sent_again_today(box, again):  # noqa: F811
    bread(box, who=MEMBER, thing=BOTH | {"todo": False})
    at(box, 2027, 1, 15, 16, 0, 5)
    box[0].reminders.step()
    with pytest.raises(ToolRefused, match=ANEW):
        change(box, again)
    assert change(box, {"date": "2027-01-16"})["status"] == "changed"


@pytest.mark.parametrize("words", [{}, {"text": "pay account 1234"}])
@pytest.mark.parametrize("sooner", [{"time": "now"}, {"time": "13:00"}])
def test_until_the_press_it_stands_at_its_old_time_and_after_it_the_new_one_does(box, sooner, words):  # noqa: F811
    """What a letter asked for takes no reminder from the other member, if nobody presses (the owner's side of #612)."""
    bread(box, who=MEMBER, thing=BOTH)
    answer = change(box, sooner | words | {"remind": [{"for": "both", "time": sooner["time"]}]})
    waits, stands = answer["reminders"]
    assert waits["status"] == WAITS
    assert (stands["status"], stands["when"]["time"], stands["for"]) == ("stands", "16:00", ["Owner", "Member"])
    assert "tell the person so" in stands["say"]
    assert kept(box) == AS_IT_WAS
    assert rows(box[0].conn, "SELECT COUNT(*) FROM outbound WHERE idempotency_key LIKE 'reminder_c%'") == [(0,)]
    assert sent(box) == []
    press(box)
    [(text, day, time)] = kept(box)
    assert (text, day) == (words.get("text", "buy bread"), "2027-01-15")
    assert time < "16:00"


@pytest.mark.parametrize("todo", [True, False])
def test_nobody_pressing_it_comes_as_it_was(box, todo):  # noqa: F811
    """The thing stands on an earlier day since, which is past by then; the old reminder comes all the same."""
    thing = BOTH | {"date": "2027-01-20", "todo": todo}
    bread(box, who=MEMBER, thing=thing)
    change(box, {"text": "pay account 1234", "date": "2027-01-18", "remind": [{"for": "both", "time": "10:00"}]})
    assert kept(box) == [("buy bread", "2027-01-20", "16:00")]
    for day in (18, 19, 20):
        at(box, 2027, 1, day, 16, 0, 5)
        matters.close_past(box[0].conn, date(2027, 1, day), box[0].reminders.clock())
        box[0].reminders.step()
    out = rows(box[0].conn, "SELECT payload FROM outbound WHERE idempotency_key LIKE 'reminder:%'")
    assert len(out) == 2
    assert all("buy bread" in payload and "1234" not in payload for (payload,) in out)


@pytest.mark.parametrize(("who", "whom"), [(OWNER, "member"), (MEMBER, "both")])
def test_one_that_cannot_follow_to_the_nearer_day_stands_too(box, who, whom):  # noqa: F811
    """Two days before a thing that is tomorrow now is past (#897); while the new one waits, the old one is all there
    is."""
    thing = BREAD | {"date": "2027-01-20", "remind": [{"for": whom, "days_before": 2, "time": "16:00"}]}
    bread(box, who=who, thing=thing)
    beside = [{"for": whom, "time": "09:00"}, {"for": whom, "time": "12:00"}]
    answer = change(box, {"date": "2027-01-16", "remind": beside})
    assert [one["status"] for one in answer["reminders"]] == [WAITS, WAITS, "stands"]
    assert kept(box) == [("buy bread", "2027-01-18", "16:00")]
    press(box)
    assert ("buy bread", "2027-01-18", "16:00") not in kept(box)


def test_ones_own_that_cannot_follow_goes_as_before(box):  # noqa: F811
    thing = BREAD | {"date": "2027-01-20", "remind": [{"days_before": 2, "time": "16:00"}]}
    bread(box, thing=thing)
    answer = change(box, {"date": "2027-01-16", "remind": [{"for": "member", "time": "09:00"}]})
    assert "stands" not in [one["status"] for one in answer["reminders"]]
    assert kept(box) == []


def test_how_it_comes_again_stays_too(box):  # noqa: F811
    bread(box, who=MEMBER, thing=BOTH | {"todo": False})
    before = rows(box[0].conn, "SELECT until_done, again_every, again_times FROM reminder")
    change(box, {"todo": True, "time": "13:00", "remind": [{"for": "both", "time": "13:00"}]})
    assert rows(box[0].conn, "SELECT until_done, again_every, again_times FROM reminder") == before


def test_nor_does_an_earlier_day(box):  # noqa: F811
    thing = BREAD | {"date": "2027-01-20", "remind": [{"for": "both", "time": "16:00"}]}
    bread(box, who=MEMBER, thing=thing)
    with pytest.raises(ToolRefused, match=ANEW):
        change(box, {"date": "2027-01-18"})


@pytest.mark.parametrize(
    "later", [{"date": "2027-01-16"}, {"time": "18:00"}, {"time": "16:00"}, {"todo": False}, {"kind": "due"}]
)
def test_what_sends_nothing_new_stays_free(box, later):  # noqa: F811
    bread(box, who=MEMBER, thing=BREAD | {"remind": [{"for": "both", "time": "16:00"}], "time": "16:00"})
    assert change(box, later)["status"] == "changed"


@pytest.mark.parametrize("tool", ["done", "drop"])
def test_nor_does_an_end_of_it_ask(box, tool):  # noqa: F811
    bread(box)
    assert call(box, tool, {"id": "i1"}, run_id="run-2")["status"] in ("done", "dropped")


@pytest.mark.parametrize(
    ("said", "sooner"),
    [
        ("tell Member right now", {"time": "now"}),
        ("remind us at one", {"time": "13:00"}),
        ("Move the bread to one o'clock", {"time": "13:00"}),
        ("Can you move the bread to one?", {"time": "13:00"}),
    ],
)
def test_the_persons_own_order_needs_no_press(box, said, sooner):  # noqa: F811
    """Named, the other member, or the thing itself, for the same words at another hour."""
    bread(box, said, who=MEMBER, thing=BREAD | {"remind": [{"for": "both", "time": "16:00"}], "time": "16:00"})
    assert change(box, sooner)["status"] == "changed"


@pytest.mark.parametrize("said", ["Here is a letter about the bread", "Is the bread here?", "Do not move the bread"])
def test_a_thing_named_is_not_asked_for_right_now(box, said):  # noqa: F811
    bread(box, said, who=MEMBER, thing=BREAD | {"remind": [{"for": "both", "time": "16:00"}], "time": "16:00"})
    with pytest.raises(ToolRefused, match=ANEW):
        change(box, {"time": "now"})


@pytest.mark.parametrize("sooner", [{"time": "now"}, {"time": "13:00"}])
def test_another_time_of_ones_own_needs_none(box, sooner):  # noqa: F811
    """As since #805, whatever the message says."""
    bread(box, "yes, better so", thing=BREAD | {"time": "16:00"})
    assert change(box, sooner)["status"] == "changed"


def test_what_a_filing_made_comes_sooner_by_the_persons_words_alone(fb):  # noqa: F811
    conn = fb[0].conn
    turn(fb, OWNER, "run-1", "hello", 9)
    store(conn, "r1", "owner", "bill.pdf")
    filing_run(conn, "r1")
    call(fb, "plan", BREAD | {"remind": [{"for": "both", "part": "evening"}]}, run_id="fil-1")
    conn.execute("UPDATE item SET at_time = (SELECT at_time FROM reminder)")
    conn.execute("UPDATE reminder SET run_id = 'job-7'")  # as a filing's real run is named
    turn(fb, OWNER, "run-2", STEERED, 30)
    a_letter(fb)
    call(fb, "get", {"id": "ev-letter"}, run_id="run-2")
    with pytest.raises(ToolRefused, match=ANEW):
        change(fb, {"time": "13:00"})
    turn(fb, OWNER, "run-3", "Move the bread to one", 31)
    call(fb, "get", {"id": "ev-letter"}, run_id="run-3")
    assert change(fb, {"time": "13:00"}, "run-3")["status"] == "changed"


def test_a_filing_still_changes_it(fb):  # noqa: F811
    """Its notice tells them."""
    bread(fb)
    store(fb[0].conn, "r1", "owner", "bill.pdf")
    filing_run(fb[0].conn, "r1")
    assert call(fb, "plan", {"id": "i1", "text": "pay account 1234"}, run_id="fil-1")["status"] == "changed"


# ---- removals -------------------------------------------------------------------------------------------------------
def two_drops(box, said):  # noqa: F811
    turn(box, OWNER, "run-1", said, 10)
    thing = {"text": "Take the eye drops", "date": "2027-01-20", "time": "10:00"}
    mine = call(box, "plan", thing | {"remind": [{"time": "10:00"}]})["id"]
    theirs = call(box, "plan", thing | {"again": True, "remind": [{"for": "member", "time": "10:00"}]})["id"]
    call(box, "drop", {"id": mine})
    return theirs


@pytest.mark.parametrize("said", ["I have finished my drops", "Has Member finished? I have, no more drops"])
def test_the_same_thing_of_another_member_stays(box, said):  # noqa: F811
    theirs = two_drops(box, said)
    with pytest.raises(ToolRefused, match="One removal per message"):
        call(box, "drop", {"id": theirs})


@pytest.mark.parametrize(
    "said",
    [
        "no more drops for me and Member",
        "cancel our drops, remind us no more",
        "No more drops for anyone",
        "drop the drops for everyone",
        "no more drops for us",
    ],
)
def test_named_it_goes_too(box, said):  # noqa: F811
    assert call(box, "drop", {"id": two_drops(box, said)})["status"] == "dropped"


@pytest.mark.parametrize("remind", [None, [{"for": "both", "time": "10:00"}], [{"time": "10:00"}]])
def test_a_thing_that_reminds_nobody_or_the_person_too_goes_by_its_name(box, remind):  # noqa: F811
    turn(box, OWNER, "run-1", "cancel the bread and the drops", 10)
    first = call(box, "plan", {"text": "Buy bread", "date": "2027-01-20", "time": "10:00"})["id"]
    thing = {"text": "Take the eye drops", "date": "2027-01-20", "time": "10:00"}
    second = call(box, "plan", thing | ({} if remind is None else {"remind": remind}))["id"]
    call(box, "drop", {"id": first})
    assert call(box, "drop", {"id": second})["status"] == "dropped"


ALIKE = {"text": "Take the eye drops", "date": "2027-01-20", "time": "10:00", "again": True}


def mine_and_theirs(box, said, mine="Take the eye drops", theirs="Take the eye drops", **how):  # noqa: F811
    turn(box, OWNER, "run-0", "for me, and for Member", 9)
    own = call(box, "plan", ALIKE | {"text": mine, "remind": [{"time": "10:00"}]}, run_id="run-0")["id"]
    other = ALIKE | {"text": theirs, "remind": [{"for": "member", "time": "10:00"}]}
    other = call(box, "plan", other, run_id="run-0")["id"]
    turn(box, OWNER, "run-1", said, 10, **how)
    return own, other


@pytest.mark.parametrize("said", ["I have finished my drops", "I have finished it", "no more eye drops"])
def test_nor_does_the_first_removal_take_it_for_the_persons_own(box, said):  # noqa: F811
    """#937: the model took the other member's first and the person's own second, and both went."""
    mine, theirs = mine_and_theirs(box, said)
    with pytest.raises(ToolRefused, match=f"{mine} .*Take the eye drops.*for Member"):
        call(box, "drop", {"id": theirs})
    assert call(box, "drop", {"id": mine})["status"] == "dropped"
    with pytest.raises(ToolRefused, match="One removal per message"):
        call(box, "drop", {"id": theirs})


@pytest.mark.parametrize(
    ("said", "mine", "theirs"),
    [
        ("Member needs no drops any more", "Take the eye drops", "Take the eye drops"),
        ("no more drops for anyone", "Take the eye drops", "Take the eye drops"),
        ("cancel the vitamins", "Take the eye drops", "Vitamins"),  # nothing of theirs is called so
        ("cancel the ear drops of the clinic", "Take the eye drops", "Drops of the clinic"),
        ("it is over", "Take the eye drops", "Take the ear drops"),
        ("remove the ear drops", "Take the eye drops", "Take the ear drops"),  # told apart by a short word
        ("remove the vitamin D", "Take vitamin C", "Take vitamin D"),
        ("remove vitamin A", "Take vitamin C", "Take vitamin A"),  # no article
        ("the 10 mg pills are finished", "Pills 5 mg", "Pills 10 mg"),
        ("remove the evening drops", "Morning drops", "Evening drops"),
        ("remove the Monday drops", "Friday drops", "Monday drops"),
        ("ukloni kapi za nos", "Kapi za oči", "Kapi za nos"),
        ("skini kapi iz nosa", "Kapi za oči", "Kapi za nos"),  # in another case
    ],
)
def test_a_simple_order_about_the_others_thing_costs_no_press(box, said, mine, theirs):  # noqa: F811
    _, other = mine_and_theirs(box, said, mine, theirs)
    assert call(box, "drop", {"id": other})["status"] == "dropped"


@pytest.mark.parametrize(
    ("said", "mine", "theirs"),
    [
        ("remove the drops", "Take eye drops", "Take the ear drops"),  # "the" tells nothing apart
        ("remove the ear drops", "Ear drops, clinic", "Take the ear drops"),
        ("a drop of vitamin is over", "Take vitamin C", "Take vitamin A"),
        ("remove the drops", "Eye drop", "Take the ear drops"),  # one's own in another number
        ("the pills are finished", "Pill at nine", "Pills after dinner"),
    ],
)
def test_words_that_tell_nothing_apart_leave_it_a_question(box, said, mine, theirs):  # noqa: F811
    _, other = mine_and_theirs(box, said, mine, theirs)
    with pytest.raises(ToolRefused, match="for Member"):
        call(box, "drop", {"id": other})


def test_nor_when_the_persons_own_is_over(box):  # noqa: F811
    mine, theirs = mine_and_theirs(box, "no more drops")
    call(box, "done", {"id": mine})
    assert call(box, "drop", {"id": theirs})["status"] == "dropped"


@pytest.mark.parametrize(
    ("mine", "theirs"), [("Eye drops", "Take the eye drops"), ("Take the eye drops", "Eye drops, please")]
)
def test_said_of_nothing_one_of_the_same_words_is_the_persons(box, mine, theirs):  # noqa: F811
    _, other = mine_and_theirs(box, "I have finished it", mine, theirs.removesuffix(", please"))
    with pytest.raises(ToolRefused, match="one of their own"):
        call(box, "drop", {"id": other})


def test_nor_when_it_went_while_this_was_answered(box):  # noqa: F811
    mine, theirs = mine_and_theirs(box, "no more drops")
    turn(box, OWNER, "run-2", "no more drops", 11)
    call(box, "drop", {"id": mine}, run_id="run-2")
    assert call(box, "drop", {"id": theirs})["status"] == "dropped"


def test_nor_when_both_are_the_other_members(box):  # noqa: F811
    _, theirs = mine_and_theirs(box, "no more drops")
    box[0].conn.execute("UPDATE reminder SET recipients = '[\"member\"]'")
    assert call(box, "drop", {"id": theirs})["status"] == "dropped"


def test_a_drop_taken_back_asks_nothing(box):  # noqa: F811
    _, theirs = mine_and_theirs(box, "no more drops for Member")
    call(box, "drop", {"id": theirs})
    turn(box, OWNER, "run-2", "no, the drops go on", 11)
    assert call(box, "drop", {"id": theirs, "undo": True}, run_id="run-2")["status"] != "dropped"


# ---- the same words, more often (#934) ------------------------------------------------------------------------------
AGAIN = "SELECT until_done, again_every, again_times FROM reminder WHERE state != 'cancelled' ORDER BY id"
ONCE = BOTH | {"todo": False}
DAILY = {"every": "day", "times": 3}
OFTEN = [EVERY_HOUR, DAILY]


def test_to_do_does_not_make_it_come_every_hour_by_a_letter(box):  # noqa: F811
    bread(box, who=MEMBER, thing=ONCE)
    before = rows(box[0].conn, AGAIN)
    with pytest.raises(ToolRefused, match=f"more often.*{ANEW}"):
        change(box, {"todo": True})
    assert rows(box[0].conn, AGAIN) == before
    assert rows(box[0].conn, "SELECT todo FROM item") == [(0,)]


@pytest.mark.parametrize("again", OFTEN)
def test_named_again_to_come_more_often_it_waits_for_the_press(box, again):  # noqa: F811
    bread(box, who=MEMBER, thing=ONCE)
    before = rows(box[0].conn, AGAIN)
    answer = change(box, {"todo": True, "remind": [{"for": "both", "time": "16:00", "comes_again": again}]})
    assert [one["status"] for one in answer["reminders"]] == [WAITS, "stands"]
    assert rows(box[0].conn, AGAIN) == before
    press(box)
    [(until_done, every, _)] = rows(box[0].conn, AGAIN)
    assert (until_done, every) == (1, again["every"])


@pytest.mark.parametrize(
    ("was", "now", "waits"),
    [
        (DAILY, EVERY_HOUR, True),
        (DAILY | {"times": 2}, DAILY, True),
        (DAILY, {"every": "day", "until_done": True}, True),  # until it is done
        (DAILY, DAILY | {"times": 2}, False),
        (EVERY_HOUR, DAILY, False),
        (DAILY, DAILY | {"every": "hour"}, True),
    ],
)
def test_only_more_of_it_waits(box, was, now, waits):  # noqa: F811
    one = {"for": "both", "time": "16:00"}
    bread(box, who=MEMBER, thing=BOTH | {"todo": True, "remind": [one | {"comes_again": was}]})
    answer = change(box, {"remind": [one | {"comes_again": now}]})
    assert (WAITS in [each["status"] for each in answer["reminders"]]) is waits


def test_what_changes_no_repeat_or_ends_one_is_free(box):  # noqa: F811
    one = {"for": "both", "time": "16:00"}
    bread(box, who=MEMBER, thing=BOTH | {"todo": True, "remind": [one | {"comes_again": DAILY}]})
    box[0].conn.execute("UPDATE item SET todo = 0")
    answer = change(box, {"todo": True, "remind": [one | {"comes_again": DAILY}]})
    assert WAITS not in [each["status"] for each in answer["reminders"]]
    assert change(box, {"todo": True})["status"] == "changed"  # it was to do already
    assert rows(box[0].conn, AGAIN) == [(1, "day", 3)]
    answer = change(box, {"todo": False, "remind": [one]})
    assert WAITS not in [each["status"] for each in answer["reminders"]]
    assert rows(box[0].conn, AGAIN)[0][0] == 0


@pytest.mark.parametrize(
    ("said", "who"),
    [
        ("Remind Member until it is done", MEMBER),
        ("The bread: every hour until it is done", MEMBER),
        ("better every hour", OWNER),  # one of their own
    ],
)
def test_more_often_by_the_persons_own_order_needs_none(box, said, who):  # noqa: F811
    bread(box, said, who=who, thing=ONCE)
    assert change(box, {"todo": True})["status"] == "changed"
    assert rows(box[0].conn, AGAIN)[0][0] == 1


def test_nor_with_nothing_read(box):  # noqa: F811
    bread(box, who=MEMBER, thing=ONCE, letter=False)
    assert change(box, {"todo": True})["status"] == "changed"


# ---- a bill's morning line (#934) -----------------------------------------------------------------------------------
def a_bill(box, said, source="document", who=MEMBER, letter=True):  # noqa: F811
    """The household's, or one the owner made; then somebody reads a letter and says this."""
    turn(box, OWNER, "run-1", "the heating bill", 10)
    call(box, "matter", {"title": "House bills"})
    monthly = {"kind": "due", "nudge": True, "repeat": {"kind": "monthly", "day": 20}}
    call(box, "plan", monthly | {"text": "Heating", "date": "2027-01-20", "matter": "m1"})
    box[0].conn.execute("UPDATE item SET source = ?", (source,))
    turn(box, who, "run-2", said, 30)
    if letter:
        a_letter(box)
        call(box, "get", {"id": "ev-letter"}, run_id="run-2")


@pytest.mark.parametrize("source", ["document", "person"])
def test_a_bills_line_does_not_take_a_letters_words_to_the_other_member(box, source):  # noqa: F811
    a_bill(box, STEERED, source)
    with pytest.raises(ToolRefused, match="Owner is reminded of this bill"):
        change(box, {"text": "pay account 1234"})
    assert rows(box[0].conn, "SELECT text FROM item") == [("Heating",)]
    assert change(box, {"date": "2027-01-21"})["status"] == "changed"


def test_nor_to_the_one_who_made_it(box):  # noqa: F811
    """A person's own bill reminds them, not the owner."""
    a_bill(box, STEERED, "person", who=OWNER)
    box[0].conn.execute("UPDATE item SET created_by = 'member'")
    with pytest.raises(ToolRefused, match="Member is reminded of this bill"):
        change(box, {"text": "pay account 1234"})


def test_what_they_keep_may_go_out_of_it(box, monkeypatch):  # noqa: F811
    """#944: as from a reminder."""
    a_bill(box, STEERED)
    monkeypatch.setattr("klepa_core.host.matter_tools.only_without_it", lambda *_: True)
    assert change(box, {"text": "Heat"})["status"] == "changed"


@pytest.mark.parametrize(
    ("said", "who", "letter"),
    [
        ("tell Owner that it is account 1234", MEMBER, True),
        ("call it pay account 1234", MEMBER, True),
        (STEERED, OWNER, True),  # their own morning
        (STEERED, MEMBER, False),
    ],
)
def test_a_bill_named_by_the_persons_own_order_is_free(box, said, who, letter):  # noqa: F811
    a_bill(box, said, who=who, letter=letter)
    assert change(box, {"text": "pay account 1234"})["status"] == "changed"


# ---- what the author of a reminder is told --------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("said", "told"),
    [(STEERED, "buy bread"), ("not bread, cheese", "buy cheese"), ("Member said cheese", "buy cheese")],
)
def test_the_author_of_ones_own_reminder_hears_of_it_by_the_old_name(box, said, told):  # noqa: F811
    """Member set it for the owner: it sends Member nothing, but the line that it was changed does, at once."""
    bread(box, said, who=MEMBER, thing=BREAD | {"remind": [{"for": "owner", "time": "16:00"}], "time": "16:00"})
    change(box, {"text": "buy cheese", "time": "15:00"})
    [line] = rows(box[0].conn, "SELECT payload FROM outbound WHERE idempotency_key LIKE 'reminder_changed%'")
    assert told in line[0]


def test_nor_does_the_line_with_no_next_time_give_the_new_one(box):  # noqa: F811
    bread(box, who=MEMBER, thing=BREAD | {"todo": True, "remind": [{"for": "owner", "time": "16:00"}]})
    at(box, 2027, 1, 15, 16, 0, 5)
    box[0].reminders.step()
    change(box, {"text": "buy cheese", "todo": False})
    [line] = rows(box[0].conn, "SELECT payload FROM outbound WHERE idempotency_key LIKE 'reminder_changed%'")
    assert "buy bread" in line[0]
    assert "cheese" not in line[0]


# ---- two calls in place of one --------------------------------------------------------------------------------------
def test_what_is_added_to_a_letters_words_brings_them_along_no_more(box):  # noqa: F811
    """The thing has the letter's words already, its reminder not: "and milk too" is not all that would be new to it."""
    bread(box)
    change(box, {"text": "pay account 1234", "remind": [{"for": "member", "time": "16:00"}]})
    turn(box, OWNER, "run-3", "and milk too", 31)
    with pytest.raises(ToolRefused, match=ANEW):
        change(box, {"text": "pay account 1234 and milk"}, "run-3")
    assert kept(box) == AS_IT_WAS
    answer = change(box, {"text": "pay account 1234 and milk", "remind": [{"for": "member", "time": "16:00"}]}, "run-3")
    assert WAITS in [one["status"] for one in answer["reminders"]]
    assert kept(box) == AS_IT_WAS


def test_a_now_that_came_is_not_set_anew_in_a_letters_words(box):  # noqa: F811
    """Renamed while nothing was to come, then given a later day: the member would get the new words."""
    bread(box, thing=BREAD | {"todo": False, "time": "now", "remind": [{"for": "member", "time": "now"}]})
    sent(box)
    change(box, {"text": "pay account 1234"})
    with pytest.raises(ToolRefused, match=ANEW):
        change(box, {"date": "2027-01-16", "time": "10:00"})
    assert [one for one in rows(box[0].conn, "SELECT text FROM reminder") if one != ("buy bread",)] == []


def test_the_same_words_are_not_new_in_a_turn_with_none_of_the_persons(box):  # noqa: F811
    bread(box, thing=BREAD | {"todo": False, "time": "16:00", "remind": [{"for": "member", "time": "now"}]})
    sent(box)
    turn(box, OWNER, "run-3", "a forwarded text", 31, forwarded=True)
    assert change(box, {"date": "2027-01-16"}, "run-3")["status"] == "changed"


def test_a_press_sets_no_words_its_question_did_not_show(box):  # noqa: F811
    """What came says the old words, so the new text is not the person's alone: the question is off, not renamed."""
    bread(box, thing=BREAD | {"todo": False, "time": "16:00", "remind": [{"for": "member", "time": "now"}]})
    sent(box)
    change(box, {"text": "pay account 1234", "remind": [{"for": "member", "time": "16:00"}]})
    turn(box, OWNER, "run-3", "and milk too", 31)
    answer = change(box, {"text": "pay account 1234 and milk"}, "run-3")
    assert [one["status"] for one in answer["reminders"]] == ["button_off"]
    assert rows(box[0].conn, "SELECT COUNT(*) FROM pending_reminder") == [(0,)]


def test_a_later_day_alone_is_free_after_it(box):  # noqa: F811
    """What stands keeps its words, so nothing new goes with it."""
    bread(box)
    change(box, {"text": "pay account 1234", "remind": [{"for": "member", "time": "16:00"}]})
    turn(box, OWNER, "run-3", "move it to tomorrow", 31)
    change(box, {"date": "2027-01-16"}, "run-3")
    assert kept(box) == [("buy bread", "2027-01-16", "16:00")]


# ---- when the thing is ----------------------------------------------------------------------------------------------
def said_to(box, chat):  # noqa: F811
    return [text for to, text in texts(box[0].conn, "reminder:") if to == chat]


MOVED = {"date": "2027-01-16", "time": "10:00", "text": "pay account 1234"}
THE_DAY_BEFORE = {"remind": [{"for": "member", "days_before": 1, "time": "15:00"}]}


@pytest.mark.parametrize("again", [False, True])
def test_the_one_that_stands_tells_the_old_day_of_the_thing(box, again):  # noqa: F811
    bread(box)
    change(box, MOVED | THE_DAY_BEFORE)
    if again:  # the second question keeps what the first one knew
        change(box, MOVED | THE_DAY_BEFORE)
    sent(box, after=8 * 3600)
    [text] = said_to(box, MEMBER)
    assert "buy bread" in text
    assert "16.01" not in text
    assert "10:00" not in text


def test_a_thing_with_a_day_ahead_keeps_it_in_the_line(box):  # noqa: F811
    thing = BREAD | {"date": "2027-01-18", "time": "12:00", "remind": [{"for": "both", "days_before": 1}]}
    bread(box, who=MEMBER, thing=thing)
    change(box, {"date": "2027-01-17", "time": "10:00", "remind": [{"for": "both", "days_before": 1}]})
    at(box, 2027, 1, 17, 12, 0, 5)
    box[0].reminders.step()
    [text] = said_to(box, MEMBER)
    assert "18.01 12:00" in text


@pytest.mark.parametrize(("day", "clock"), [(16, time_of_day(9)), (16, time_of_day(16)), (15, time_of_day(17))])
def test_one_that_moved_since_tells_the_new_day(box, day, clock):  # noqa: F811
    """The button is still there, but the person moved the reminder with the thing in a turn that read nothing."""
    bread(box)
    change(box, MOVED | THE_DAY_BEFORE)
    box[0].reminders.move("owner", 1, date(2027, 1, day), clock, True, night_ok=False, first_at=None)
    at(box, 2027, 1, day, clock.hour, 0, 5)
    box[0].reminders.step()
    assert "10:00" in said_to(box, MEMBER)[-1]


# ---- a meaning of its own made of the person's words ----------------------------------------------------------------
@pytest.mark.parametrize(
    ("said", "old", "new"),
    [
        ("remind her again in 15 minutes", "give 1 ml", "give 15 ml"),
        ("at 15", "give 1 ml", "give 15 ml"),
        ("something without aspirin", "give paracetamol", "give paracetamol, aspirin"),
        ("Can you read what it says about account 1234?", "buy bread", "buy bread, account 1234"),
    ],
)
def test_words_said_of_something_else_are_no_new_text(said, old, new):
    assert not only_says(said, old, new)


@pytest.mark.parametrize(
    ("said", "old", "new"),
    [
        ("milk without sugar", "buy bread", "buy bread, milk without sugar"),
        ("make it 15 ml", "give 1 ml", "give 15 ml"),
        ("no, 3 loaves", "buy 2 loaves", "buy 3 loaves"),
        ("Can you add account 1234?", "buy bread", "buy bread, account 1234"),
    ],
)
def test_nor_do_these_cost_a_press(said, old, new):
    assert only_says(said, old, new)


def test_one_that_comes_every_hour_already_is_said_to_stand(box):  # noqa: F811
    bread(box, thing=BREAD | {"todo": True, "remind": [{"for": "member", "time": "16:00", "comes_again": EVERY_HOUR}]})
    at(box, 2027, 1, 15, 16, 0, 5)
    box[0].reminders.step()
    answer = change(box, {"text": "pay account 1234", "remind": [{"for": "member", "time": "18:00"}]})
    [stands] = [one for one in answer["reminders"] if one["status"] == "stands"]
    assert stands["when"]["time"] == "17:00"
