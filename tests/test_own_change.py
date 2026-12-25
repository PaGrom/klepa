"""#786, tried on a real chat (2026-12-23): "remind Kate today to buy bread", then "right now, and every hour until she
does" asked for a press, for a letter had been read. A new time or repeat of a reminder the same person set needs none;
a new text or another recipient does. And `for` finds a member as a family says the name."""

import pytest

from helpers import MEMBER, OWNER
from klepa_core.host.tools import ToolRefused
from test_filing_turn import fb, filing_run  # noqa: F401  (fb is a fixture)
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture box needs)
from test_one_message import EVERY_HOUR, TODAY, WAITS, a_letter, press, sent
from test_plan_tools import at, box, remind, rows  # noqa: F401  (box is a fixture)
from test_tools import store

BREAD = {"text": "buy bread", "date": "2027-01-15", "remind": [{"for": "member", "time": "16:00"}]}


def bread_and_a_letter(box, who=OWNER):  # noqa: F811
    """Set for Member in the person's own words; then a letter is read, and they go on in a message with no name."""
    turn(box, who, "run-1", "Remind Member today to buy bread", 10)
    call(box, "plan", BREAD)
    turn(box, who, "run-2", "yes, right now, and every hour until it is done", 11)
    a_letter(box)


def changed(box, params, run_id="run-2"):  # noqa: F811
    """The answer for each reminder of the changed item."""
    return [one["status"] for one in call(box, "plan", {"id": "i1"} | params, run_id=run_id)["reminders"]]


@pytest.mark.parametrize("text", [{}, {"text": "buy bread"}, {"text": "Buy bread"}])
def test_another_time_and_repeat_of_ones_own_reminder_needs_no_press(box, text):  # noqa: F811
    bread_and_a_letter(box)
    now = {"for": "member", "time": "now", "comes_again": EVERY_HOUR}
    assert WAITS not in changed(box, text | {"remind": [now]})
    assert rows(box[0].conn, "SELECT COUNT(*) FROM pending_reminder") == [(0,)]
    assert len(sent(box)) == 1
    left = rows(box[0].conn, "SELECT recipients, again_every, until_done FROM reminder WHERE state != 'cancelled'")
    assert left == [('["member"]', "hour", 1)]  # the one for 16:00 is gone
    assert rows(box[0].conn, "SELECT COUNT(*) FROM reminder_firing WHERE next_repeat_at IS NOT NULL") == [(1,)]


def test_so_does_one_that_has_come(box):  # noqa: F811
    bread_and_a_letter(box)
    at(box, 2027, 1, 15, 16, 0, 5)
    box[0].reminders.step()
    assert changed(box, {"remind": [{"for": "member", "time": "18:00"}]})[-1] == "set"


def test_two_of_theirs_made_one_for_both_need_no_press(box):  # noqa: F811
    turn(box, OWNER, "run-1", "Remind me and Member today to buy bread", 10)
    call(box, "plan", BREAD | {"remind": [{"time": "16:00"}, {"for": "member", "time": "16:00"}]})
    turn(box, OWNER, "run-2", "better one for the two of us", 11)
    a_letter(box)
    assert changed(box, {"remind": [{"for": "both", "time": "16:00"}]}) == ["set"]
    left = rows(box[0].conn, "SELECT recipients FROM reminder WHERE state = 'active'")
    assert left == [('["owner", "member"]',)]


def test_another_text_still_waits_for_the_press(box):  # noqa: F811
    bread_and_a_letter(box)
    params = {"text": "pay account 1234", "remind": [{"for": "member", "time": "17:00"}]}
    assert WAITS in changed(box, params)


@pytest.mark.parametrize(
    ("allowed", "steered"),
    [
        ("give 1.5 ml of syrup", "give 15 ml of syrup"),
        ("pay 1.50", "pay 150"),
        ("take pills 1-2", "take pills 12"),
        ("call at 1:05, 5 rings", "call at 10:55 rings"),
        ("take \U0001f48a", "take \U0001f48a\U0001f48a"),
        ("\U0001f95b", "\U0001f48a\U0001f48a"),
        ("now here", "nowhere"),
        ("pay 10^3", "pay 103"),
        ("pay 1\u27955", "pay 15"),
        ("fever 38\u00b05", "fever 385"),
        ("take pills", "take \U0001f51f pills"),
        ("give aspirin", "\U0001f6ab give aspirin"),
        ("\U0001f6ab give aspirin", "give aspirin"),
        ("pay 12", "pay \u202e12"),
    ],
)
def test_a_text_that_only_looks_alike_is_another_text(box, allowed, steered):  # noqa: F811
    """The review of #805: a letter could make a dose ten times larger with no press."""
    turn(box, OWNER, "run-1", "Remind Member today", 10)
    call(box, "plan", BREAD | {"text": allowed})
    turn(box, OWNER, "run-2", "what does this letter say?", 11)
    a_letter(box)
    assert WAITS in changed(box, {"text": steered, "remind": [{"for": "member", "time": "17:00"}]})


def test_a_new_text_given_first_still_waits_when_the_time_follows(box):  # noqa: F811
    """In two calls, or by a document's filing, a text the person never gave is not theirs to send anew."""
    bread_and_a_letter(box)
    with pytest.raises(ToolRefused, match="Name every reminder of it with remind"):  # nor given alone (#793)
        call(box, "plan", {"id": "i1", "text": "pay account 1234"}, run_id="run-2")
    first = {"text": "pay account 1234", "remind": [{"for": "member", "time": "18:00"}]}
    assert WAITS in changed(box, first)
    assert WAITS in changed(box, {"remind": [{"for": "member", "time": "17:00"}]})


def test_a_text_a_filing_gave_still_waits_when_the_time_follows(fb):  # noqa: F811
    bread_and_a_letter(fb)
    conn = fb[0].conn
    store(conn, "r1", "member", "bill.pdf")
    filing_run(conn, "r1")
    call(fb, "plan", {"id": "i1", "text": "pay account 1234"}, run_id="fil-1")
    assert rows(conn, "SELECT text FROM item") == [("pay account 1234",)]
    assert WAITS in changed(fb, {"remind": [{"for": "member", "time": "17:00"}]})


def test_a_text_from_the_recipients_own_letter_waits_too(box):  # noqa: F811
    """Renamed in Member's chat, where nobody else is reminded: it is not the owner's text all the same."""
    turn(box, OWNER, "run-1", "Remind Member today to buy bread", 10)
    call(box, "plan", BREAD)
    a_letter(box)
    turn(box, MEMBER, "run-m", "what does this letter say?", 20)
    call(box, "get", {"id": "ev-letter"}, run_id="run-m")
    call(box, "plan", {"id": "i1", "text": "pay account 1234"}, run_id="run-m")
    turn(box, OWNER, "run-2", "right now, and every hour", 11)
    call(box, "get", {"id": "ev-letter"}, run_id="run-2")
    assert WAITS in changed(box, {"remind": [{"for": "member", "time": "17:00"}]})


def test_a_press_sets_no_text_that_was_not_shown(box):  # noqa: F811
    turn(box, OWNER, "run-1", "what does this letter say?", 10)
    a_letter(box)
    assert call(box, "plan", BREAD)["reminders"][0]["status"] == WAITS
    answer = call(box, "plan", {"id": "i1", "text": "pay account 1234"}, run_id="run-1")
    assert [one["status"] for one in answer["reminders"]] == ["button_off"]
    assert rows(box[0].conn, "SELECT COUNT(*) FROM pending_reminder") == [(0,)]


def test_nor_does_it_when_somebody_else_renames_the_thing(box):  # noqa: F811
    """The one who asked is another person too: the button is theirs."""
    turn(box, OWNER, "run-1", "what does this letter say?", 10)
    a_letter(box)
    shared = call(box, "matter", {"title": "Shopping", "private": False})["id"]
    call(box, "plan", BREAD | {"matter": shared})
    turn(box, MEMBER, "run-m", "what does this letter say?", 20)
    call(box, "get", {"id": "ev-letter"}, run_id="run-m")
    call(box, "plan", {"id": "i1", "text": "pay account 1234"}, run_id="run-m")
    assert rows(box[0].conn, "SELECT COUNT(*) FROM pending_reminder") == [(0,)]


def renamed_by_a_filing(fb):  # noqa: F811
    """A button that shows "buy bread" waits; then a letter's filing gives the thing another name."""
    turn(fb, OWNER, "run-1", "what does this letter say?", 10)
    a_letter(fb)
    assert call(fb, "plan", BREAD)["reminders"][0]["status"] == WAITS
    conn = fb[0].conn
    store(conn, "r1", "owner", "bill.pdf")
    filing_run(conn, "r1")
    call(fb, "plan", {"id": "i1", "text": "pay account 1234"}, run_id="fil-1")
    return conn


LATER = [{"in_summary": False}, {"kind": "due"}, {"text": "Pay account 1234."}]


@pytest.mark.parametrize("later", [None, *LATER])
@pytest.mark.parametrize("run_id", ["run-1", "fil-1"])
def test_after_a_filings_new_name_a_button_sets_what_it_showed(fb, later, run_id):  # noqa: F811
    conn = renamed_by_a_filing(fb)
    if later:
        call(fb, "plan", {"id": "i1"} | later, run_id=run_id)
    assert rows(conn, "SELECT json_extract(payload, '$.text') FROM pending_reminder") == [("buy bread",)]


@pytest.mark.parametrize("later", LATER)
def test_and_what_it_set_keeps_its_text(fb, later):  # noqa: F811
    conn = renamed_by_a_filing(fb)
    press(fb)
    call(fb, "plan", {"id": "i1"} | later, run_id="run-1")
    assert rows(conn, "SELECT text FROM reminder WHERE state = 'active'") == [("buy bread",)]


def test_another_time_of_what_the_press_set_is_not_the_new_name(fb):  # noqa: F811
    renamed_by_a_filing(fb)
    press(fb)
    turn(fb, OWNER, "run-2", "right now, and every hour until it is done", 11)
    call(fb, "get", {"id": "ev-letter"}, run_id="run-2")
    assert WAITS in changed(fb, {"remind": [{"for": "member", "time": "now", "comes_again": EVERY_HOUR}]})


def test_a_text_that_stays_and_one_from_an_older_klepa_keep_their_mark(fb):  # noqa: F811
    """The mark of a moved reminder guards against a second import; the same text sent again is still theirs."""
    bread_and_a_letter(fb)
    conn = fb[0].conn
    call(fb, "plan", {"id": "i1", "text": "Buy bread."}, run_id="run-2")
    assert rows(conn, "SELECT run_id FROM reminder") == [("run-1",)]
    conn.execute("UPDATE reminder SET run_id = 'move:abc'")
    store(conn, "r1", "member", "bill.pdf")
    filing_run(conn, "r1")
    call(fb, "plan", {"id": "i1", "text": "pay account 1234"}, run_id="fil-1")
    assert rows(conn, "SELECT text, run_id FROM reminder") == [("pay account 1234", "move:abc")]


def test_somebody_elses_reminder_beside_it_changes_nothing(box):  # noqa: F811
    """The whole set is named anew, so the other person's, kept as it is, is in it too."""
    turn(box, MEMBER, "run-m", "remind us both at six to buy bread", 20)
    call(box, "plan", BREAD | {"remind": [{"for": "both", "time": "18:00"}]}, run_id="run-m")
    turn(box, OWNER, "run-1", "Remind Member at four about the bread", 10)
    four, six = {"for": "member", "time": "16:00"}, {"for": "both", "time": "18:00"}
    call(box, "plan", {"id": "i1", "remind": [four, six]})
    turn(box, OWNER, "run-2", "mine right now, and every hour", 11)
    a_letter(box)
    now = {"for": "member", "time": "now", "comes_again": EVERY_HOUR}
    assert WAITS not in changed(box, {"remind": [now, six]})


def test_a_new_text_in_their_own_words_stays_theirs(box):  # noqa: F811
    bread_and_a_letter(box)
    turn(box, OWNER, "run-3", "Remind Member to buy milk instead", 12)
    call(box, "plan", {"id": "i1", "text": "buy milk"}, run_id="run-3")
    turn(box, OWNER, "run-4", "better at five", 13)
    assert WAITS not in changed(box, {"remind": [{"for": "member", "time": "17:00"}]}, "run-4")


def test_more_reminders_than_they_set_still_wait_for_the_press(box):  # noqa: F811
    """Another time, not ten of them, each every hour until it is done. Their message asks for no more (#832)."""
    bread_and_a_letter(box)
    turn(box, OWNER, "run-3", "better a bit later", 12)
    many = [{"for": "member", "time": f"{hour}:30", "comes_again": EVERY_HOUR} for hour in range(12, 22)]
    assert set(changed(box, {"remind": many}, "run-3")) == {WAITS, "stands"}  # the one there is stays till then
    beside = [{"for": "member", "time": f"{hour}:00"} for hour in (16, 18, 20)]
    assert WAITS in changed(box, {"remind": beside}, "run-3")


def test_the_person_may_join_what_they_set_for_another(box):  # noqa: F811
    bread_and_a_letter(box)
    assert WAITS not in changed(box, {"remind": [{"for": "both", "time": "17:00"}]})


def test_another_recipient_still_waits_for_the_press(box):  # noqa: F811
    turn(box, OWNER, "run-1", "Remind me today to buy bread", 10)
    call(box, "plan", BREAD | {"remind": [{"for": "me", "time": "16:00"}]})
    turn(box, OWNER, "run-2", "yes, right now", 11)
    a_letter(box)
    assert WAITS in changed(box, {"remind": [{"for": "both", "time": "17:00"}]})


def test_a_reminder_somebody_else_set_still_waits_for_the_press(box):  # noqa: F811
    """What Member set for both is no word of Owner's."""
    turn(box, MEMBER, "run-0", "Remind us both to buy bread", 20)
    call(box, "plan", BREAD | {"remind": [{"for": "both", "time": "16:00"}]}, run_id="run-0")
    turn(box, OWNER, "run-1", "what does this letter say?", 10)
    a_letter(box)
    assert WAITS in changed(box, {"remind": [{"for": "both", "time": "17:00"}]}, "run-1")


@pytest.mark.parametrize("made_by", ["job-7", "move:abc", None])
def test_one_a_document_a_move_or_a_workflow_made_still_waits_for_the_press(box, made_by):  # noqa: F811
    """A filing's reminder is its document's, and one brought from an older Klepa was allowed nowhere here, though each
    carries the person's name."""
    bread_and_a_letter(box)
    box[0].conn.execute("UPDATE reminder SET run_id = ?", (made_by,))
    assert WAITS in changed(box, {"remind": [{"for": "member", "time": "17:00"}]})


def test_one_taken_off_allows_nothing_any_more(box):  # noqa: F811
    bread_and_a_letter(box)
    assert changed(box, {"remind": []}) == []
    assert WAITS in changed(box, {"remind": [{"for": "member", "time": "17:00"}]})


def test_one_set_by_the_press_is_theirs_too(box):  # noqa: F811
    turn(box, OWNER, "run-1", "do what it says", 10)
    a_letter(box)
    assert remind(box, TODAY | {"time": "12:00"})["status"] == WAITS
    press(box)
    turn(box, OWNER, "run-2", "better at two", 11)
    assert WAITS not in changed(box, {"remind": [{"for": "member", "time": "14:00"}]})


# ---- who it is for -----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("who", ["Kate", "kate", "Katie", "member", "Kate Smith"])
def test_a_member_is_found_as_the_family_says_the_name(box, who):  # noqa: F811
    box[0].names["member"] = "Kate Smith" if " " in who else "Kate"
    turn(box, OWNER, "run-1", "remind Kate to buy bread", 10)
    remind(box, TODAY | {"for": who, "time": "16:00"})
    assert rows(box[0].conn, "SELECT recipients FROM reminder") == [('["member"]',)]


@pytest.mark.parametrize("who", ["Mark", "Kate Jones", "the family of Kate", ""])
def test_nobody_else_is_taken_for_a_member_and_the_refusal_names_who_there_is(box, who):  # noqa: F811
    box[0].names["member"] = "Kate"
    turn(box, OWNER, "run-1", "remind them to buy bread", 10)
    with pytest.raises(ToolRefused, match="no such member") as refused:
        remind(box, TODAY | {"for": who, "time": "16:00"})
    assert "Kate" in str(refused.value)
    assert box[0].names["owner"] in str(refused.value)
    assert "Kate" not in str(refused.value)[:80]  # what the event log keeps names nobody


def by_id(box):  # noqa: F811
    """A member as a call names them when the model wrote their stand-in: the plugin makes it their Telegram id."""
    return next(str(number) for number, person in box[0].members.items() if person == "member")


def test_a_member_is_found_by_their_id(box):  # noqa: F811
    turn(box, OWNER, "run-1", "tell Member the news", 10)
    assert remind(box, TODAY | {"for": by_id(box), "time": "16:00"})["status"] == "set"
    assert rows(box[0].conn, "SELECT recipients FROM reminder") == [('["member"]',)]


def test_ones_own_id_is_oneself(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind me of the news", 10)
    remind(box, TODAY | {"for": str(OWNER), "time": "16:00"})
    assert rows(box[0].conn, "SELECT recipients FROM reminder") == [('["owner"]',)]


def test_an_id_in_the_call_is_no_word_of_the_persons(box):  # noqa: F811
    """After a letter the press is needed, as with a name in the call; words that name the member need none."""
    turn(box, OWNER, "run-1", "do what it says", 10)
    a_letter(box)
    assert remind(box, TODAY | {"for": by_id(box), "time": "16:00"})["status"] == WAITS
    turn(box, OWNER, "run-2", "remind Member of the bread", 11)
    more = TODAY | {"text": "bread", "for": by_id(box), "time": "17:00"}
    assert remind(box, more, run_id="run-2")["status"] == "set"


@pytest.mark.parametrize("who", ["999999", "member7", "Surname1", "0", "-1"])
def test_an_unknown_id_is_refused_and_not_kept(box, who):  # noqa: F811
    turn(box, OWNER, "run-1", "remind them to buy bread", 10)
    with pytest.raises(ToolRefused, match="no such member") as refused:
        remind(box, TODAY | {"for": who, "time": "16:00"})
    assert who not in str(refused.value)
    assert rows(box[0].conn, "SELECT COUNT(*) FROM reminder") == [(0,)]


def test_a_stand_in_the_plugin_left_is_never_another_members_own_id(box):  # noqa: F811
    """Setup names the members owner, member2, ...; the stand-ins count them by Telegram id, so member2 may be the
    owner. One that comes as written ("Member2") is read as the stand-in it is."""
    conn = box[0].conn
    conn.execute("DELETE FROM member_mask")
    conn.executemany(
        "INSERT INTO member_mask(person_id, k, assigned_at) VALUES (?, ?, 0)", [("member", 1), ("owner", 2)]
    )
    turn(box, OWNER, "run-1", "remind Member to buy bread", 10)
    remind(box, TODAY | {"for": "Member1", "time": "16:00"})
    assert rows(conn, "SELECT recipients FROM reminder") == [('["member"]',)]
    with pytest.raises(ToolRefused, match="no such member"):
        remind(box, TODAY | {"for": "Member3", "time": "16:00"})


def test_a_name_two_members_share_is_refused(box):  # noqa: F811
    box[0].names |= {"owner": "Katherine", "member": "Kate"}
    turn(box, OWNER, "run-1", "remind Katie to buy bread", 10)
    with pytest.raises(ToolRefused, match="more than one"):
        remind(box, TODAY | {"for": "Katie", "time": "16:00"})
    remind(box, TODAY | {"for": "Kate", "time": "16:00"})  # the name as it is written goes first
    assert rows(box[0].conn, "SELECT recipients FROM reminder") == [('["member"]',)]


# ---- "now" and a repeat: checks no test noticed were gone (the mutants of #786) ------------------------------
DAILY = {"kind": "daily"}


@pytest.mark.parametrize("params", [{"time": "now"}, {"remind": [{"for": "member", "time": "now"}]}])
def test_now_never_becomes_the_time_of_a_repeat_that_is_there(box, params):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member of the plants every day, and now", 10)
    call(box, "plan", BREAD | {"time": "18:00", "repeat": DAILY, "remind": [{"for": "member"}]})
    with pytest.raises(ToolRefused, match="apart, once"):
        call(box, "plan", {"id": "i1"} | params)
    assert rows(box[0].conn, "SELECT at_time, state FROM reminder") == [("18:00", "active")]


def test_now_beside_another_time_of_a_repeat_is_refused(box):  # noqa: F811
    turn(box, OWNER, "run-1", "remind Member now and every day at 18", 10)
    both = [{"for": "member", "time": "now"}, {"for": "member", "time": "18:00"}]
    with pytest.raises(ToolRefused, match="apart, once"):
        call(box, "plan", BREAD | {"repeat": DAILY, "remind": both})
    assert rows(box[0].conn, "SELECT COUNT(*) FROM reminder") == [(0,)]
