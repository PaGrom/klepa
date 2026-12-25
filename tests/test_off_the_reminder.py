"""#740: whom a person takes off a loose item stops seeing it, with its later changes. Who lost a reminder without
anybody's word for it, or whose reminder has come, goes on seeing it."""

import dataclasses
import json
from datetime import date, time

import pytest

from helpers import MEMBER, OWNER
from klepa_core.host.matter_tools import ALONE
from klepa_core.host.tools import ToolRefused
from klepa_core.recurrence import Rule
from test_memory_tools import call, turn
from test_moved_by_a_filing import filing, other, texts, there
from test_notice_after_chat import chat, says  # noqa: F401  (fixture)
from test_plan_tools import at, box, mem, to_send  # noqa: F401  (fixtures)

DAY = {"date": "2027-01-20"}
BOTH = {"remind": [{"for": "both"}]}
ME = {"remind": [{"for": "me"}]}


def says_it(box, params, *, who=OWNER, run="run-1", message=10):  # noqa: F811
    turn(box, who, run, "about the cake", message)
    box[0].conn.execute("UPDATE host_run SET expires_at = ?", (box[0].clock() + 600,))
    return call(box, "plan", params, run_id=run)


def cake(box, **more):  # noqa: F811
    return says_it(box, {"text": "a cake"} | DAY | BOTH | more)["id"]


def sees(box, who=MEMBER, *, n=[100]):  # noqa: F811, B006
    n[0] += 1
    turn(box, who, f"look-{n[0]}", "what is set?", n[0])
    box[0].conn.execute("UPDATE host_run SET expires_at = ?", (box[0].clock() + 600,))
    return [item["text"] for item in call(box, "matters", {}, run_id=f"look-{n[0]}")["loose"]]


def test_whom_a_person_takes_off_sees_it_no_more(box):  # noqa: F811
    item = cake(box)
    assert sees(box) == ["a cake"]
    changed = says_it(box, {"id": item, "text": "a surprise: a kite"} | ME, run="run-2", message=11)
    assert "Member no longer sees it" in changed["say"]
    assert (sees(box), sees(box, OWNER)) == ([], ["a surprise: a kite"])
    turn(box, MEMBER, "run-3", "drop it", 30)
    with pytest.raises(ToolRefused, match="no such item"):
        call(box, "drop", {"id": item}, run_id="run-3")


def test_nor_when_the_text_stays_and_changes_later(box):  # noqa: F811
    item = cake(box)
    says_it(box, {"id": item} | ME, run="run-2", message=11)
    assert sees(box) == []
    says_it(box, {"id": item, "remind": []}, run="run-3", message=12)
    says_it(box, {"id": item, "text": "a kite"}, run="run-4", message=13)
    assert sees(box) == []


def test_asked_to_be_private_the_answer_says_only_they_see_it(box):  # noqa: F811
    item = cake(box, private=True)
    changed = says_it(box, {"id": item, "private": True} | ME, run="run-2", message=11)
    assert changed["seen_by"] == ALONE


def test_reminded_again_they_see_it_again(box):  # noqa: F811
    item = cake(box)
    says_it(box, {"id": item} | ME, run="run-2", message=11)
    turn(box, OWNER, "run-3", "remind Member of the cake too", 12)
    call(box, "plan", {"id": item} | BOTH, run_id="run-3")
    assert sees(box) == ["a cake"]


def test_taken_off_with_a_move_to_a_day_the_old_reminder_cannot_follow(box):  # noqa: F811
    """#897 lets the set go through there: it takes them off as any other."""
    item = cake(box, remind=[{"for": "both", "days_before": 1}])
    changed = says_it(box, {"id": item, "date": "2027-01-15", "remind": [{"for": "me", "time": "20:00"}]}, run="run-2",
                      message=11)  # fmt: skip
    assert changed["status"] == "changed"
    assert "Member no longer sees it" in changed["say"]
    assert sees(box) == []


def test_all_reminders_off_single_nobody_out(box):  # noqa: F811
    item = cake(box)
    says_it(box, {"id": item, "remind": []}, run="run-2", message=11)
    assert sees(box) == ["a cake"]
    says_it(box, {"id": item, "date": "2027-01-22"}, run="run-3", message=12)
    assert sees(box) == ["a cake"]


@pytest.mark.parametrize("together", [True, False])
def test_but_new_words_of_it_are_for_whom_it_reminds(box, together):  # noqa: F811
    item, words = cake(box), {"text": "a surprise: a kite"}
    says_it(box, {"id": item, "remind": []} | (words if together else {}), run="run-2", message=11)
    if not together:
        says_it(box, {"id": item} | words, run="run-3", message=12)
    assert sees(box) == []


def test_the_same_words_written_better_hide_nothing(box):  # noqa: F811
    item = cake(box)
    says_it(box, {"id": item, "remind": []}, run="run-2", message=11)
    says_it(box, {"id": item, "text": "A cake."}, run="run-3", message=12)
    assert sees(box) == ["A cake."]


def test_one_still_reminded_reads_the_new_words(box):  # noqa: F811
    item = cake(box)
    changed = says_it(box, {"id": item, "text": "two cakes"}, run="run-2", message=11)
    assert "no longer sees" not in changed["say"]
    assert sees(box) == ["two cakes"]


def test_at_another_time_for_the_same_people_nobody_is_taken_off(box):  # noqa: F811
    item = cake(box)
    says_it(box, {"id": item, "remind": [{"for": "both", "time": "11:00"}]}, run="run-2", message=11)
    says_it(box, {"id": item, "remind": []}, run="run-3", message=12)
    assert sees(box) == ["a cake"]


def test_one_whose_reminder_has_come_goes_on_seeing_it(box):  # noqa: F811
    """Nobody took them off: "remind me again tomorrow" is the person's own."""
    item = cake(box, todo=False, remind=[{"for": "both", "days_before": 3}])
    at(box, 2027, 1, 17, 9, 1)
    assert box[0].reminders.fire_due() == 1
    assert sees(box) == ["a cake"]
    says_it(box, {"id": item} | ME, run="run-2", message=11)
    assert box[0].conn.execute("SELECT state FROM reminder ORDER BY id").fetchone()[0] == "cancelled"
    assert sees(box) == ["a cake"]


def test_new_words_reach_one_whose_reminder_has_come_unless_it_is_theirs_alone_now(box):  # noqa: F811
    item = cake(box, todo=False, remind=[{"for": "both", "days_before": 3}])
    at(box, 2027, 1, 17, 9, 1)
    box[0].reminders.fire_due()
    says_it(box, {"id": item, "text": "a big cake"}, run="run-2", message=11)
    assert sees(box) == ["a big cake"]
    changed = says_it(box, {"id": item, "text": "a surprise: a kite"} | ME, run="run-3", message=12)
    assert "Member no longer sees it" in changed["say"]
    assert sees(box) == []


def test_taken_off_by_a_set_that_waits_for_a_press_it_is_hidden_with_the_press(box):  # noqa: F811
    """The old reminder stays until then."""
    box[0].reminders.members["third"] = dataclasses.replace(box[0].reminders.members["member"], person_id="third")
    item = cake(box)
    row = box[0].conn.execute("SELECT * FROM reminder").fetchone()
    box[0].reminders.create(
        creator="owner", recipients=["third"], text="a cake", rule=Rule("once"), start=date(2027, 1, 20), at=time(9),
        exact=True, night_ok=False, private=False, run_id=None, item=int(item[1:]), replaces=[int(row["id"])],
    )  # fmt: skip
    assert sees(box) == []


def test_who_takes_themselves_off_still_sees_it(box):  # noqa: F811
    item = cake(box)
    changed = says_it(box, {"id": item, "remind": [{"for": "owner"}]}, who=MEMBER, run="run-2", message=30)
    assert "no longer sees" not in changed["say"]
    assert sees(box) == ["a cake"]


def test_an_author_taken_off_is_told_by_the_name_they_knew(box):  # noqa: F811
    """Member set the owner's reminder for both; the owner makes it their own."""
    item = cake(box)
    says_it(box, {"id": item, "remind": [{"for": "both", "time": "11:00"}]}, who=MEMBER, run="run-2", message=30)
    for button in box[0].conn.execute("SELECT * FROM button_action WHERE used_at IS NULL").fetchall():
        box[0].reminders.pressed(button, "member")
    before = len(to_send(box))
    says_it(box, {"id": item, "text": "a kite"} | ME, run="run-3", message=11)
    assert sees(box) == []
    told = [text for who, text, _ in to_send(box)[before:] if who == MEMBER]
    assert told == ["Owner cancelled your reminder: a cake"]


def test_a_document_hides_nothing(chat):  # noqa: F811
    """Nobody asked for it."""
    visit = there(chat, **other("both"))
    filing(chat, {"id": visit} | other("me"), said=None)
    assert dict(texts(chat))[MEMBER].endswith("I will not remind you of it any more.")
    assert sees(chat.box) == ["Dentist"]


def test_taken_off_after_a_document_moved_it_the_notice_keeps_the_old_name(chat):  # noqa: F811
    """With #908: the reminder and the sight of it lost in the chat before the notice went."""
    visit = there(chat, **other("both"))
    filing(chat, {"id": visit, "date": "2027-02-05"} | other("me"), said=None)
    says(chat, "a surprise, for me alone", ("plan", {"id": visit, "text": "a kite"} | other("me")))
    said = " ".join(text for who, text in texts(chat, 2000) if who == MEMBER)
    assert "Dentist" in said
    assert "kite" not in said
    assert "February" not in said


def test_the_ones_kept_out_are_still_counted_for_the_press(box):  # noqa: F811
    """`_room` counts a turn's reminders for others, taken off again too: the mark leaves whom they were for."""
    item = cake(box)
    says_it(box, {"id": item} | ME, run="run-2", message=11)
    kept = [row[0] for row in box[0].conn.execute("SELECT recipients FROM reminder WHERE state = 'cancelled'")]
    assert [json.loads(one) for one in kept] == [["owner", "member", "-member"]]
