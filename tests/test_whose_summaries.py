"""#1241: a thing kept out of one member's summaries alone. It stays the family's: questions, papers, reminders and the
other members' summaries go on as they are. A member decides for themself; for another the one whom the thing is on."""

import dataclasses
from datetime import date

import pytest

from helpers import MEMBER, OWNER
from klepa_core import matters, whose_summaries
from klepa_core.host.tools import ToolRefused
from klepa_core.recurrence import Rule
from test_filing_turn import fb, fcall, filing_run  # noqa: F401  (fb is a fixture)
from test_memory_tools import call, mem, module_said, turn  # noqa: F401  (mem is a fixture)
from test_one_message import WAITS, a_letter, press
from test_plan_tools import box, rows  # noqa: F401  (box is a fixture)
from test_tools import NOW, store
from test_week import make_week

RENT = {"text": "pay the rent", "date": "2027-01-20", "kind": "due"}
MINE, ALL = {"for": "me"}, {"for": "both"}
OUT, IN = {"id": "i1", "in_summary": False}, {"id": "i1", "in_summary": True}


@pytest.fixture
def told(box, core_db):  # noqa: F811
    """Whose summary of the next week, and of the month, tells anything."""
    week = make_week(core_db, clock=lambda: NOW)

    def of():
        monday, sunday, last = date(2027, 1, 18), date(2027, 1, 24), date(2027, 1, 31)
        found = {who for who in box[0].reminders.members if week.items(who, monday, sunday, left=True)}
        month = {who for who in box[0].reminders.members if week.items(who, monday, last, left=True, month=True)}
        assert month == found
        return found

    box[0].week = week
    return of


RUNS = iter(range(10_000))


def says(box, chat, words, **params):  # noqa: F811
    run = f"says-{next(RUNS)}"
    turn(box, chat, run, words, 100 + next(RUNS))
    return call(box, "plan", params, run_id=run)


def a_bill(box, *remind, chat=OWNER, **more):  # noqa: F811
    """In a thing of the family's, so that everybody sees it."""
    more.setdefault("matter", f"m{flat(box[0].conn)}")
    return says(box, chat, "plan the rent for both of us", **RENT | {"remind": list(remind)} | more)


def seen(box, chat):  # noqa: F811
    run = f"seen-{next(RUNS)}"
    turn(box, chat, run, "what is there of the rent?", 100 + next(RUNS))
    [item] = call(box, "matters", {"id": "m1"}, run_id=run)["matter"]["items"]
    return item


# ---- a member's own summaries ------------------------------------------------------------------------------------
@pytest.mark.parametrize("words", [{}, {"summaries_of": "me"}])
def test_a_member_takes_a_thing_out_of_their_own_alone(box, told, words):  # noqa: F811
    a_bill(box, MINE)
    assert told() == {"owner", "member"}
    says(box, MEMBER, "not in my summaries", **OUT, **words)
    assert told() == {"owner"}
    says(box, MEMBER, "show it again", **IN, **words)
    assert told() == {"owner", "member"}


def test_a_question_its_reminders_and_the_thing_stay(box, told):  # noqa: F811
    a_bill(box, ALL)
    before = [tuple(row) for row in box[0].conn.execute("SELECT * FROM reminder")]
    kept = "SELECT space_id, created_by, state, nudge, in_summary, date(on_date) FROM item"
    was = rows(box[0].conn, kept)
    says(box, MEMBER, "not in my summaries", **OUT)
    assert (told(), rows(box[0].conn, kept)) == ({"owner"}, was)
    assert [tuple(row) for row in box[0].conn.execute("SELECT * FROM reminder")] == before
    turn(box, MEMBER, "asks", "what is on until Sunday?", 90)
    box[0].conn.execute("UPDATE item SET on_date = '2027-01-16'")
    assert [one["text"] for one in call(box, "week", {}, run_id="asks")["items"]] == ["pay the rent"]


# ---- another's ---------------------------------------------------------------------------------------------------
def test_the_one_whom_it_reminds_takes_it_out_of_anothers(box, told):  # noqa: F811
    a_bill(box, MINE)
    answer = says(box, OWNER, "I pay it, do not show it to Member", **OUT, summaries_of="Member")
    assert told() == {"owner"}
    assert answer["summaries"] == {"tell_it": ["Owner"], "leave_it_out": ["Member"]}
    says(box, OWNER, "show it to Member again", **IN, summaries_of="Member")
    assert told() == {"owner", "member"}


def test_the_other_gets_it_back_by_asking_and_keeps_it(box, told):  # noqa: F811
    a_bill(box, MINE)
    says(box, OWNER, "do not show it to Member", **OUT, summaries_of="Member")
    says(box, MEMBER, "show me the rent again", **IN)
    assert told() == {"owner", "member"}
    answer = says(box, OWNER, "do not show it to Member", **OUT, summaries_of="Member")
    assert told() == {"owner", "member"}
    assert "Member: not changed" in answer["say"]
    says(box, OWNER, "in nobody's summaries", **OUT, summaries_of="all")
    assert told() == {"member"}


def test_a_members_own_no_is_not_undone_by_another(box, told):  # noqa: F811
    a_bill(box, MINE)
    says(box, MEMBER, "not in mine", **OUT)
    for whose in ("Member", "all"):
        answer = says(box, OWNER, "show it to Member", **IN, summaries_of=whose)
        assert (told(), "Member: not changed" in answer["say"]) == ({"owner"}, True)


@pytest.mark.parametrize("remind", [[MINE], [ALL]])
def test_who_does_not_have_it_to_do_decides_for_themself_alone(box, told, remind):  # noqa: F811
    """The owner's by its reminder, or both have it to do."""
    a_bill(box, *remind)
    answer = says(box, MEMBER, "do not show it to Owner", **OUT, summaries_of="Owner")
    assert (told(), "Owner: not changed" in answer["say"]) == ({"owner", "member"}, True)
    answer = says(box, MEMBER, "in nobody's summaries", **OUT, summaries_of="all")
    assert (told(), "Owner: not changed" in answer["say"]) == ({"owner"}, True)
    assert rows(box[0].conn, "SELECT in_summary FROM item") == [(1,)]
    assert answer["summaries"] == {"their_own": "leave it out"}  # no word of what others keep


def paper_bills(box, *texts, maker):  # noqa: F811
    """Of the household's, out of papers, with no morning line: only their own reminders say whom they are on."""
    conn = box[0].conn
    thing, made = flat(conn), []
    for text in texts:
        item = matters.new_item(conn, space_id="shared", created_by=maker, text=text, on_date=date(2027, 1, 20),
                                rule=Rule("monthly", day=20), todo=True, kind="due", now=NOW - 100,
                                source="document")  # fmt: skip
        matters.update_item(conn, item, NOW - 100, matter_id=thing)
        says(box, OWNER, "remind me of it two days before", id=f"i{item}", remind=[MINE | {"days_before": 2}])
        made.append(item)
    assert rows(conn, "SELECT nudge, source FROM item") == [(0, "document")] * len(texts)
    assert rows(conn, "SELECT recipients FROM reminder WHERE state = 'active'") == [('["owner"]',)] * len(texts)
    return made


@pytest.mark.parametrize("maker", ["owner", "member"])
def test_two_bills_with_reminders_for_the_owner_alone_leave_the_others_summaries(box, told, maker):  # noqa: F811
    """The case out of real use: bills of the other member's business, sent by either; the owner pays them."""
    for item in paper_bills(box, "Pay the internet", "Pay the electricity", maker=maker):
        assert told() == {"owner", "member"}
        answer = says(box, OWNER, "do not show Member the internet and the electricity in the summaries, keep them in "
                      "mine", id=f"i{item}", in_summary=False, summaries_of="Member")  # fmt: skip
        assert answer["summaries"] == {"tell_it": ["Owner"], "leave_it_out": ["Member"]}
        assert "not changed" not in answer["say"]
    assert told() == {"owner"}
    assert rows(box[0].conn, "SELECT item_id, person_id, told, by_person FROM item_summary") == [
        (1, "member", 0, "owner"), (2, "member", 0, "owner")
    ]  # fmt: skip


@pytest.mark.parametrize(("state", "decides"), [("done", True), ("cancelled", True), ("active", False)])
def test_whom_a_repeating_bill_reminded_once_does_not_count_when_it_reminds_another_now(
    box, told, state, decides  # noqa: F811
):  # fmt: skip
    """It reminded both of last month's, and is the owner's alone since."""
    [item] = paper_bills(box, "Pay the internet", maker="member")
    conn = box[0].conn
    columns = ", ".join(row[1] for row in conn.execute("PRAGMA table_info(reminder)") if row[1] not in ("id", "state"))
    listed = columns.replace("recipients", """'["owner", "member"]'""")
    conn.execute(f"INSERT INTO reminder({columns}, state) SELECT {listed}, ? FROM reminder", (state,))
    says(box, OWNER, "not in Member's", id=f"i{item}", in_summary=False, summaries_of="Member")
    assert told() == ({"owner"} if decides else {"owner", "member"})


def test_a_reminder_that_waits_for_the_button_counts_as_set(box, told):  # noqa: F811
    """#1243: after a letter, one for another member waits for the press, and the thing is not its maker's meanwhile."""
    a_bill(box, MINE, chat=MEMBER)
    says(box, MEMBER, "not in mine", **OUT)
    turn(box, OWNER, "run-1", "what does this letter say?", 900)
    a_letter(box)
    answer = call(box, "plan", NEXT | {"remind": [{"for": "Member"}]}, run_id="run-1")
    assert [one["status"] for one in answer["reminders"]] == [WAITS]
    assert "summaries" not in answer  # nor is it told what Member chose
    ident = answer["id"]
    says(box, OWNER, "nor in Member's", id="i1", in_summary=True, summaries_of="Member")
    said = says(box, OWNER, "show it to Member", id=ident, in_summary=True, summaries_of="Member")
    assert ("Member: not changed" in said["say"], said["summaries"]) == (True, {"their_own": "tell it"})
    for beside, decides in (("true", False), ("false", True)):  # right now, beside the thing: none of its set (#832)
        box[0].conn.execute("UPDATE pending_reminder SET payload = json_set(payload, '$.beside', json(?))", (beside,))
        said = says(box, MEMBER, "show it to Owner", id=ident, in_summary=True, summaries_of="Owner")
        assert ("Owner: not changed" not in said.get("say", "")) is decides
    press(box)
    said = says(box, OWNER, "show it to Member", id=ident, in_summary=True, summaries_of="Member")
    assert "Member: not changed" in said["say"]


@pytest.mark.parametrize("over", [False, True])
def test_one_that_still_comes_again_counts_beside_a_repeating_one(box, told, over):  # noqa: F811
    """#1243: Member's extra one has come and comes again each hour until its done: the bill is on both meanwhile."""
    [item] = paper_bills(box, "Pay the internet", maker="member")
    conn = box[0].conn
    made = conn.execute("PRAGMA table_info(reminder)").fetchall()
    columns = ", ".join(row[1] for row in made if row[1] not in ("id", "state", "next_due", "recipients"))
    extra = conn.execute(
        f"INSERT INTO reminder({columns}, recipients, state, next_due) SELECT {columns}, '[\"member\"]', 'done', NULL "
        "FROM reminder"
    ).lastrowid
    conn.execute(
        "INSERT INTO reminder_firing(reminder_id, version, occurrence, due_at, missed, state, created_at, "
        "item_occurrence, next_repeat_at) VALUES (?, 1, 'x', ?, 0, 'sent', ?, '2027-01-20', ?)",
        (extra, NOW - 60, NOW - 60, None if over else NOW + 3000),
    )
    says(box, OWNER, "not in Member's", id=f"i{item}", in_summary=False, summaries_of="Member")
    assert told() == ({"owner"} if over else {"owner", "member"})
    done = "INSERT INTO item_done(item_id, occurrence, done_by, done_at) VALUES (?, '2027-01-20', 'member', 1)"
    conn.execute(done, (item,))  # its day is done: no more of it comes, whatever its next time says
    [thing] = conn.execute("SELECT * FROM item").fetchall()
    assert whose_summaries.on_whom(conn, thing, "owner") == "owner"


def test_with_no_reminder_it_is_theirs_who_planned_it(box, told):  # noqa: F811
    a_bill(box, chat=MEMBER)
    says(box, MEMBER, "do not show it to Owner", **OUT, summaries_of="Owner")
    assert told() == {"member"}


def test_a_reminder_that_came_still_says_whose_it_is(box, told):  # noqa: F811
    a_bill(box, {"for": "Member"})
    box[0].conn.execute("UPDATE reminder SET state = 'done', next_due = NULL")
    says(box, OWNER, "do not show it to Member", **OUT, summaries_of="Member")
    assert told() == {"owner", "member"}
    says(box, MEMBER, "do not show it to Owner", **OUT, summaries_of="Owner")
    assert told() == {"member"}


# ---- everybody's -------------------------------------------------------------------------------------------------
def test_everybodys_as_before(box, told):  # noqa: F811
    a_bill(box, MINE)
    says(box, OWNER, "not in the summaries", **OUT, summaries_of="all")
    assert (told(), rows(box[0].conn, "SELECT in_summary FROM item")) == (set(), [(0,)])
    says(box, OWNER, "in all of them again", **IN, summaries_of="both")
    assert (told(), rows(box[0].conn, "SELECT in_summary FROM item")) == ({"owner", "member"}, [(1,)])


def test_a_new_thing_is_kept_out_of_everybodys_by_who_makes_it(box, told):  # noqa: F811
    a_bill(box, ALL, in_summary=False, summaries_of="all")
    assert (told(), rows(box[0].conn, "SELECT in_summary FROM item")) == (set(), [(0,)])


@pytest.mark.parametrize(("whose", "left"), [("Member", {"owner"}), (None, {"member"}), ("me", {"member"})])
def test_a_new_thing_is_kept_out_of_ones(box, told, whose, left):  # noqa: F811
    a_bill(box, ALL, in_summary=False, **({} if whose is None else {"summaries_of": whose}))
    assert told() == left


@pytest.mark.parametrize(("own", "then"), [(OUT, IN), (IN, OUT)])
def test_the_last_word_about_all_counts_for_the_speaker_too(box, told, own, then):  # noqa: F811
    a_bill(box, MINE)
    if own is IN:
        says(box, OWNER, "in nobody's", **OUT, summaries_of="all")
    says(box, OWNER, "only mine", **own)
    says(box, OWNER, "all of them", **then, summaries_of="all")
    assert told() == ({"owner", "member"} if then is IN else set())


def test_a_word_about_all_takes_the_speakers_word_about_another_back(box, told):  # noqa: F811
    a_bill(box, MINE)
    says(box, OWNER, "not in Member's", **OUT, summaries_of="Member")
    says(box, OWNER, "in all of them", **IN, summaries_of="all")
    assert told() == {"owner", "member"}


def test_one_from_before_with_nobodys_name_comes_back_for_who_asks(box, told):  # noqa: F811
    a_bill(box, ALL)
    box[0].conn.execute("UPDATE item SET in_summary = 0")
    says(box, MEMBER, "show it to me", **IN)
    assert told() == {"member"}


def test_with_three_members(box, told):  # noqa: F811
    members, names = box[0].reminders.members, box[0].names
    members["third"] = dataclasses.replace(members["member"], person_id="third", name="Third", telegram_id=333333)
    names["third"] = "Third"
    a_bill(box, MINE)
    answer = says(box, OWNER, "do not show it to Member", **OUT, summaries_of="Member")
    assert (told(), answer["summaries"]["tell_it"]) == ({"owner", "third"}, ["Owner", "Third"])
    says(box, OWNER, "in nobody's", **OUT, summaries_of="all")
    assert told() == set()


# ---- what is shown -----------------------------------------------------------------------------------------------
def test_the_view_says_it_to_who_is_concerned(box, told):  # noqa: F811
    a_bill(box, MINE)
    says(box, OWNER, "not in Member's", **OUT, summaries_of="Member")
    mine, theirs = seen(box, OWNER), seen(box, MEMBER)
    assert ("in_summary" in mine, mine["not_in_summaries_of"]) == (False, ["Member"])
    assert (theirs["in_summary"], theirs["kept_out_by"]) == (False, "Owner")
    says(box, MEMBER, "leave it out", **OUT)
    assert "kept_out_by" not in seen(box, MEMBER)


def test_anothers_own_choice_is_not_shown_to_who_cannot_change_it(box, told):  # noqa: F811
    a_bill(box, MINE)
    says(box, OWNER, "not in mine", **OUT)
    assert not {"in_summary", "not_in_summaries_of", "kept_out_by"} & seen(box, MEMBER).keys()


@pytest.mark.parametrize("asks", [OUT, IN])
def test_the_answer_does_not_tell_what_another_chose_for_themself(box, told, asks):  # noqa: F811
    """The same whatever that is: else its note, there or not, would say it."""
    a_bill(box, MINE)
    answers = []
    for own in (IN, OUT):
        says(box, OWNER, "mine", **own)
        answer = says(box, MEMBER, "Owner's", **asks, summaries_of="Owner")
        answers.append((answer["say"], answer["summaries"]))
    assert answers[0] == answers[1]
    assert "Owner: not changed" in answers[0][0]


@pytest.mark.parametrize(("asks", "own"), [(IN, "tell it"), (OUT, "leave it out")])
def test_a_word_about_ones_own_does_not_read_as_if_the_others_were_done(box, told, asks, own):  # noqa: F811
    """ "Only in mine", said by one who decides for nobody else: a list with one name alone read as done (the exam)."""
    a_bill(box, MINE)
    answer = says(box, MEMBER, "only in mine", **asks)
    assert answer["summaries"] == {"their_own": own}
    assert "Only the person's own summaries are meant here: nothing is changed in anybody else's" in answer["say"]
    assert "owner" in told()


def test_who_decides_for_the_others_hears_of_all_and_needs_no_such_line(box, told):  # noqa: F811
    a_bill(box, MINE)
    answer = says(box, OWNER, "in mine", **IN)
    assert answer["summaries"] == {"tell_it": ["Owner", "Member"], "leave_it_out": []}
    assert "anybody else's" not in answer["say"]


def test_a_second_thing_for_the_same_bill_is_named_until_it_is_out_too(box, told):  # noqa: F811
    """The exam: a thing beside the bill carried its reminder, and "it is out of theirs" was said of the bill alone."""
    [bill] = paper_bills(box, "Pay the internet", maker="member")
    box[0].conn.execute("UPDATE item SET on_date = '2026-10-20' WHERE id = ?", (bill,))  # it began months ago
    twin = says(box, OWNER, "remind me", text="Pay for the net by the 20th", date="2027-01-20", remind=[MINE],
                matter="m1")["id"]  # fmt: skip
    says(box, OWNER, "another thing", text="Dentist", date="2027-01-20", remind=[ALL], matter=f"m{flat(box[0].conn)}")
    out = {"in_summary": False, "summaries_of": "Member"}
    answer = says(box, OWNER, "not in Member's", id=f"i{bill}", **out)
    assert answer["also_told"] == [{"id": twin, "text": "Pay for the net by the 20th", "to": ["Member"]}]
    assert "if one is the same thing, call for it too; the others stay as they are" in answer["say"]
    answer = says(box, OWNER, "not in Member's", id=twin, **out)
    assert "also_told" not in answer
    assert "the same thing" not in answer["say"]


def test_what_is_named_beside_it_tells_nothing_of_anothers_choice(box, told):  # noqa: F811
    """Only what is on the speaker, and for their own summaries what these tell."""
    [bill] = paper_bills(box, "Pay the internet", maker="member")
    theirs = says(box, MEMBER, "remind me", text="Net for the studio", date="2027-01-20", remind=[MINE], matter="m1")
    out = {"in_summary": False}
    assert "also_told" not in says(box, OWNER, "not in Member's", id=f"i{bill}", **out, summaries_of="Member")
    answer = says(box, OWNER, "nor in mine", id=f"i{bill}", **out)
    assert answer["also_told"] == [{"id": theirs["id"], "text": "Net for the studio", "to": ["Owner"]}]
    assert "also_told" not in says(box, OWNER, "in mine", id=f"i{bill}", in_summary=True)


@pytest.mark.parametrize("whose", ["Owner", "all"])
def test_a_thing_of_ones_own_beside_it_does_not_give_the_others_choice_away(box, told, whose):  # noqa: F811
    [bill] = paper_bills(box, "Pay the internet", maker="member")
    says(box, MEMBER, "remind me", text="Net for the studio", date="2027-01-20", remind=[MINE], matter="m1")
    answers = []
    for own in (True, False):
        says(box, OWNER, "mine", id=f"i{bill}", in_summary=own)
        answers.append(says(box, MEMBER, "not in Owner's", id=f"i{bill}", in_summary=False, summaries_of=whose))
    assert answers[0] == answers[1]


# ---- a call that says nothing of them yet ------------------------------------------------------------------------
def test_a_word_on_a_call_that_changes_nothing_is_said_to_be_lost(box, told):  # noqa: F811
    a_bill(box)
    answer = says(box, OWNER, "not in the summaries", **RENT | {"matter": "m1"}, in_summary=False, summaries_of="all")
    assert (answer["status"], told()) == ("already there", {"owner", "member"})
    assert "Nothing is changed in the summaries" in answer["say"]


def test_a_person_is_told_that_a_new_thing_is_kept_out_as_the_last_one(box, told):  # noqa: F811
    a_bill(box)
    says(box, OWNER, "in nobody's", **OUT, summaries_of="all")
    answer = says(box, OWNER, "the next one", **RENT | {"date": "2027-01-22", "matter": "m1"})
    assert answer["summaries"] == {"tell_it": [], "leave_it_out": ["Owner", "Member"]}
    assert "as the last one of this name" in answer["say"]
    answer = says(box, OWNER, "another", **RENT | {"text": "wash the car", "date": "2027-01-22", "matter": "m1"})
    assert "summaries" not in answer


NEXT = RENT | {"date": "2027-01-22", "matter": "m1"}


@pytest.mark.parametrize("whose", ["me", "Owner", "all"])
@pytest.mark.parametrize("asks", [True, False])
def test_who_plans_the_next_one_for_another_does_not_hear_what_that_one_chose(box, told, asks, whose):  # noqa: F811
    """What was taken over was there before the call: making the next one decides it for nobody else."""
    a_bill(box, MINE)
    answers, last = [], "i1"
    for own, day in ((True, 22), (False, 23)):
        says(box, OWNER, "mine", id=last, in_summary=own)
        answer = says(box, MEMBER, "the next one is the Owner's, too", **NEXT | {"date": f"2027-01-{day}"},
                      remind=[{"for": "Owner"}], in_summary=asks, summaries_of=whose)  # fmt: skip
        assert answer["status"] == "planned"
        last = answer["id"]
        assert whose_summaries.told_to(box[0].conn, int(last[1:]), "owner") is own
        answers.append((answer["say"], answer["summaries"]))
    assert answers[0] == answers[1]
    assert ("Owner: not changed" in answers[0][0]) is (whose != "me")


def test_who_plans_the_next_one_for_themself_decides_for_the_others_too(box, told):  # noqa: F811
    a_bill(box, MINE)
    says(box, OWNER, "in nobody's", **OUT, summaries_of="all")
    answer = says(box, OWNER, "the next one, in all of them", **NEXT, remind=[MINE], in_summary=True,
                  summaries_of="all")  # fmt: skip
    assert answer["summaries"] == {"tell_it": ["Owner", "Member"], "leave_it_out": []}
    assert told() == {"owner", "member"}


def test_a_next_one_for_nobody_we_know_is_not_made(box, told):  # noqa: F811
    a_bill(box)
    with pytest.raises(ToolRefused, match="no such member"):
        says(box, OWNER, "the next one", **NEXT, in_summary=False, summaries_of="Peter")
    assert box[0].conn.execute("SELECT COUNT(*) FROM item").fetchone()[0] == 1


# ---- refused and ignored -----------------------------------------------------------------------------------------
def test_whose_without_what_is_refused(box, told):  # noqa: F811
    a_bill(box, MINE)
    with pytest.raises(ToolRefused, match="summaries_of goes with in_summary"):
        says(box, OWNER, "not in Member's", id="i1", summaries_of="Member")
    with pytest.raises(ToolRefused, match=r"^no such member: summaries_of is me, all or one member .*: Owner, Member$"):
        says(box, OWNER, "not in Peter's", **OUT, summaries_of="Peter")


def test_a_turn_that_read_a_mail_takes_nothing_out(box, told, tmp_path):  # noqa: F811
    """Asked of what the person is told now, not of what holds for everybody."""
    a_bill(box, MINE)
    box[0].conn.execute("UPDATE item SET in_summary = 0")
    says(box, OWNER, "show it to me", **IN)
    turn(box, OWNER, "mail", "what is new in my mail?", 95)
    module_said(box, tmp_path, "read", run="mail")
    with pytest.raises(ToolRefused, match="read their mail, a page or the like"):
        call(box, "plan", OUT, run_id="mail")
    assert told() == {"owner"}
    call(box, "plan", OUT | {"summaries_of": "Member"}, run_id="mail")  # it is so already


def test_a_filing_says_nothing_of_summaries(fb, told):  # noqa: F811
    store(fb[0].conn, "r1", "member", "bill.pdf")
    filing_run(fb[0].conn, "r1")
    fcall(fb, "plan", RENT | {"matter": f"m{flat(fb[0].conn)}", "in_summary": False, "summaries_of": "all"})
    assert told() == {"owner", "member"}
    fcall(fb, "plan", OUT | {"date": "2027-01-21"})
    assert told() == {"owner", "member"}


# ---- a later paper of the same bill ------------------------------------------------------------------------------
def earlier(conn, text="Pay the internet (December)", *, matter, kind="due", state="open"):
    made = matters.new_item(conn, space_id="shared", created_by="owner", text=text, on_date=date(2026, 12, 20),
                            rule=Rule("once"), todo=True, kind=kind, now=NOW - 100, source="document")  # fmt: skip
    matters.update_item(conn, made, NOW - 100, matter_id=matter)
    conn.execute("UPDATE item SET state = ? WHERE id = ?", (state, made))
    return made


def flat(conn):
    return matters.new_matter(conn, space_id="shared", title="Flat", notes="", created_by="owner", now=NOW - 100)


def keep_out(conn, item, person="member", by="owner"):
    conn.execute("INSERT INTO item_summary VALUES (?, ?, 0, ?, 1)", (item, person, by))


def filed(fb, thing, text, **more):  # noqa: F811
    store(fb[0].conn, "r1", "owner", "bill.pdf")
    filing_run(fb[0].conn, "r1")
    params = {"text": text, "date": "2027-01-20", "kind": "due", "matter": f"m{thing}"} | more
    return int(fcall(fb, "plan", params)["id"][1:])


CHOICE = "SELECT person_id, told, by_person FROM item_summary WHERE item_id = ?"


@pytest.mark.parametrize("state", ["open", "done", "cancelled"])
@pytest.mark.parametrize("text", ["Pay the internet (January)", "pay the internet, 01/2027", "Pay the internet"])
def test_a_later_paper_of_the_same_bill_keeps_the_choice(fb, told, text, state):  # noqa: F811
    conn = fb[0].conn
    thing = flat(conn)
    keep_out(conn, earlier(conn, matter=thing, state=state))
    assert rows(conn, CHOICE, filed(fb, thing, text)) == [("member", 0, "owner")]
    assert told() == {"owner"}


def test_an_own_word_stays_their_own_and_a_zero_for_all_is_kept(fb, told):  # noqa: F811
    conn = fb[0].conn
    thing = flat(conn)
    old = earlier(conn, matter=thing)
    conn.execute("UPDATE item SET in_summary = 0 WHERE id = ?", (old,))
    conn.execute("INSERT INTO item_summary VALUES (?, 'member', 1, 'member', 1)", (old,))
    made = filed(fb, thing, "Pay the internet (January)")
    assert (rows(conn, CHOICE, made), told()) == ([("member", 1, "member")], {"member"})


@pytest.mark.parametrize(
    ("was", "text", "kind"),
    [
        ("Pay the insurance", "Pay for the repair", "due"),
        ("December 2026", "January 2027", "due"),  # nothing is left to know it by
        ("Pay the internet", "Pay the internet", "event"),
    ],
)
def test_another_bill_of_the_thing_takes_nothing_over(fb, told, was, text, kind):  # noqa: F811
    conn = fb[0].conn
    thing = flat(conn)
    keep_out(conn, earlier(conn, was, matter=thing, kind=kind))
    assert (rows(conn, CHOICE, filed(fb, thing, text)), told()) == ([], {"owner", "member"})


def test_the_latest_of_them_counts(fb, told):  # noqa: F811
    conn = fb[0].conn
    thing = flat(conn)
    keep_out(conn, earlier(conn, "Pay the internet (November)", matter=thing))
    earlier(conn, matter=thing)
    assert rows(conn, CHOICE, filed(fb, thing, "Pay the internet (January)")) == []


def test_a_bill_that_a_person_splits_keeps_it_too(box, told):  # noqa: F811
    """Seen in the exam: this month's got a reminder of its own, and the next ones became a new thing."""
    thing = flat(box[0].conn)
    a_bill(box, MINE, matter=f"m{thing}")
    says(box, OWNER, "not in Member's", **OUT, summaries_of="Member")
    says(box, OWNER, "the next ones apart", **RENT | {"date": "2027-01-22", "matter": f"m{thing}"})
    assert rows(box[0].conn, CHOICE, 2) == [("member", 0, "owner")]


def test_a_paper_that_moves_the_bill_leaves_the_choice(fb, told):  # noqa: F811
    conn = fb[0].conn
    thing = flat(conn)
    old = earlier(conn, matter=thing)
    keep_out(conn, old)
    store(conn, "r1", "owner", "bill.pdf")
    filing_run(conn, "r1")
    fcall(fb, "plan", {"id": f"i{old}", "date": "2027-01-20"})
    assert told() == {"owner"}
