"""#1153: what somebody had forgotten, or keeps from the reader, since a plan's words were set is in no line of Core's
own about it either: a filing's notice, the bill's line in the morning, the line that its day moved."""

import json
from datetime import UTC, date, datetime

import pytest

from exam.checks import Played, as_told, check
from helpers import MEMBER, OWNER
from klepa_core import periods
from klepa_core.fact_moves import FactMoves
from klepa_core.nudges import Nudges
from test_memory_tools import call
from test_moved_by_a_filing import ends, everything, starts
from test_notice_after_chat import chat, filing, press, says, told  # noqa: F401  (chat is a fixture)
from test_plan_tools import ZONE, box, mem  # noqa: F401  (fixtures)

VISIT = {"text": "Joint appointment at the clinic, room 7. Bring the card", "date": "2027-01-20", "time": "14:20",
         "todo": False, "kind": "event", "remind": [{"for": "both", "days_before": 1, "part": "evening"}]}  # fmt: skip
WITHOUT = "Joint appointment at the clinic. Bring the card"
LINE = "I added your appointment at the clinic on 20 January at 14:20, room 7."
ROOM = {"statement": "The appointment at the clinic is in room 7", "about": "clinic"}
NO_WORDS = "something I can no longer name"


@pytest.fixture
def talk(chat):  # noqa: F811
    """What Klepa remembers has the clock of the talk."""
    knowledge = chat.box[0].knowledge
    knowledge.clock = lambda: chat.clock.now
    knowledge.journal.clock = lambda: datetime.fromtimestamp(chat.clock.now, UTC).isoformat(timespec="milliseconds")
    return chat


@pytest.fixture
def family(talk):
    """The family knows the room."""
    [known] = says(talk, ROOM["statement"], ("remember", ROOM | {"quote": ROOM["statement"]}))
    talk.room = known["fact"]
    return talk


def keeps(family, *more):
    """The owner keeps the room, and takes it out of what the family has: in this order, or the other."""
    words = "the appointment at the clinic is in room 7: only for me, do not show it"
    mine = ROOM | {"quote": "the appointment at the clinic is in room 7", "private": True}
    return says(family, words, ("forget", {"item": family.room}), *more, ("remember", mine))


def lines(family, who):
    return [(text, buttons) for chat_id, text, buttons in told(family) if chat_id == who]


@pytest.mark.parametrize("said", [LINE, None])
@pytest.mark.parametrize("renamed", [False, True])
def test_the_notice_of_a_filing_does_not_say_what_was_kept_since(family, said, renamed):
    [visit] = filing(family, VISIT, said=said)
    keeps(family, *([("plan", {"id": visit, "text": WITHOUT})] if renamed else []))
    [(text, buttons)] = lines(family, MEMBER)
    assert "clinic" in text
    assert ("20.01 14:20" in text) is (said is not None or renamed)  # Core's plain line has the day when it has to
    assert "room" not in text
    assert "room" not in json.dumps(buttons)


def test_nor_what_was_forgotten(family):
    filing(family, VISIT, said=LINE)
    forgets(family)
    for who in (OWNER, MEMBER):
        text = lines(family, who)[0][0]
        assert "clinic" in text
        assert "room" not in text


def test_a_line_that_says_more_than_the_thing_is_not_sent(family):
    """The filing's own line has the room, the plan it made has not."""
    filing(family, VISIT | {"text": WITHOUT}, said=LINE)
    keeps(family)
    [(text, _)] = lines(family, MEMBER)
    assert "clinic" in text
    assert "20.01 14:20" in text
    assert "room" not in text


def forgets(family):
    says(family, "forget the room", ("forget", {"item": family.room}))


def came(family, record, at):
    moment = datetime.fromtimestamp(at, UTC).isoformat()
    family.conn.execute("UPDATE evidence SET received_at = ? WHERE id = ?", (moment, record))


@pytest.mark.parametrize("does", [keeps, forgets])
@pytest.mark.parametrize("when", ["before the plan", "after the plan", "after the line"])
def test_nor_what_was_kept_while_the_paper_was_being_filed(family, does, when):
    """A paper's words are as old as the paper: whoever speaks right after it speaks of it (review of #1153)."""
    family.clock.now += 60
    extraction, run = starts(family)
    came(family, f"r{family.n}", family.clock.now)
    if when == "before the plan":
        does(family)
        family.clock.now += 5
    visit = call(family.box, "plan", VISIT, run_id=run)["id"]
    if when == "after the plan":
        does(family)
    call(family.box, "say_filed", {"line": LINE}, run_id=run)
    if when == "after the line":
        does(family)
    ends(family, extraction, run)
    [(text, buttons)] = lines(family, MEMBER)
    assert "clinic" in text
    assert "20.01 14:20" in text
    assert "room" not in text + json.dumps(buttons)
    row = family.conn.execute("SELECT * FROM reminder WHERE item_id = ?", (int(visit[1:]),)).fetchone()
    assert "room" not in family.reminders._told(row, "member")


def test_a_paper_that_came_after_the_forgetting_says_it_anew(family):
    forgets(family)
    family.clock.now += 60
    extraction, run = starts(family)
    came(family, f"r{family.n}", family.clock.now)
    call(family.box, "plan", VISIT, run_id=run)
    call(family.box, "say_filed", {"line": LINE}, run_id=run)
    ends(family, extraction, run)
    assert [text for text, _ in lines(family, MEMBER)] == [LINE]
    [visit] = family.conn.execute("SELECT id FROM item").fetchone()
    assert as_told(family.conn, visit) == [VISIT["text"]] * 2


def test_a_paper_with_no_time_of_its_own_has_that_of_its_filing(family):
    forgets(family)
    family.clock.now += 60
    extraction, run = starts(family)
    family.conn.execute("UPDATE evidence SET received_at = '' WHERE id = ?", (f"r{family.n}",))
    visit = call(family.box, "plan", VISIT, run_id=run)["id"]
    call(family.box, "say_filed", {"line": LINE}, run_id=run)
    ends(family, extraction, run)
    assert [text for text, _ in lines(family, MEMBER)] == [LINE]
    assert as_told(family.conn, int(visit[1:])) == [VISIT["text"]] * 2


def test_with_nothing_kept_the_filing_speaks_for_itself(family):
    filing(family, VISIT, said=LINE)
    assert [text for text, _ in lines(family, MEMBER)] == [LINE]


def test_a_thing_with_no_words_left_has_a_name_in_the_notice(family):
    filing(family, VISIT | {"text": "room 7"}, said=None)
    forgets(family)
    [(text, buttons)] = lines(family, MEMBER)
    assert NO_WORDS in text
    assert "room" not in text + json.dumps(buttons)


SHORT = {"text": "clinic, room 7"}  # a longer one is cut before its first detail


def test_the_line_of_a_thing_a_document_moved(family):
    [visit] = filing(family, VISIT | SHORT, said=None)
    told(family)
    keeps(family)
    filing(family, {"id": visit, "date": "2027-01-25"}, said=None)
    text = lines(family, MEMBER)[-1][0]
    assert "clinic" in text
    assert "25 January" in text
    assert "room" not in text


def test_the_answer_to_not_needed(family):
    [visit] = filing(family, VISIT | SHORT, said=None)
    says(family, "remind me at 10 too", ("plan", {"id": visit, "remind": [*VISIT["remind"], {"time": "10:00"}]}))
    keeps(family)
    told(family)
    assert press(family, MEMBER)
    [payload] = family.conn.execute("SELECT payload FROM outbound WHERE idempotency_key LIKE 'filed_kept:%'").fetchone()
    text = json.loads(payload)["text"]
    assert "clinic" in text
    assert "room" not in text


def test_the_owners_line_after_a_catch_up(family):
    filing(family, VISIT, said=LINE)
    forgets(family)
    family.conn.execute("UPDATE filing SET fresh = 0")
    family.clock.now += 3600
    assert family.notices.catchup_done()
    [text] = [text for who, text in everything(family) if who == OWNER and "clinic" in text]
    assert "room" not in text


@pytest.fixture
def rent(family):
    """A bill of the household whose text has the code of the rent."""
    code = {"statement": "The code of the rent is 4711", "quote": "The code of the rent is 4711", "about": "rent"}
    [known] = says(family, code["statement"], ("remember", code))
    bill = {"text": "rent, code 4711", "date": "2027-01-15", "repeat": {"kind": "monthly", "day": 15}, "todo": True,
            "kind": "due", "nudge": True}  # fmt: skip
    [made] = says(family, "remind me of the rent each month, code 4711", ("plan", bill))
    family.bill, family.code = int(made["id"][1:]), known["fact"]
    return family


@pytest.mark.parametrize("forgotten", [False, True])
def test_the_morning_line_of_a_bill(rent, forgotten):
    if forgotten:
        says(rent, "forget the code", ("forget", {"item": rent.code}))
    periods.ensure_rows(rent.conn, date(2027, 1, 15), ZONE, rent.clock.now)
    nudges = Nudges(rent.conn, rent.box[0].outbox, rent.reminders.locale, rent.reminders.members, rent.reminders,
                    rent.reminders.events, clock=lambda: rent.clock.now)  # fmt: skip
    assert nudges.queue("2027-01-15") == 1
    kept = [row[0] for row in rent.conn.execute("SELECT text FROM bill_nudge_line")]
    [template] = [row[0] for row in rent.conn.execute("SELECT template FROM bill_nudge")]
    assert ["4711" in one for one in (*kept, template)] == [not forgotten] * 2
    assert all("rent" in one for one in (*kept, template))


def test_who_takes_the_bill_over_hears_nothing_the_one_before_kept(rent):
    """#1250: the owner keeps the code to themself, and then the member pays the rent."""
    rent.conn.execute("UPDATE item SET source = 'document'")  # of a paper, so the family sees it
    words = "the code of the rent is 4711: only for me, do not show it"
    mine = {"statement": "The code of the rent is 4711", "quote": "The code of the rent is 4711", "about": "rent"}
    says(rent, words, ("forget", {"item": rent.code}), ("remember", mine | {"private": True, "quote": words[:28]}))
    [answer] = says(rent, "I pay the rent", ("plan", {"id": f"i{rent.bill}", "payer": "me"}), who=MEMBER)
    [shown] = says(rent, "what do I pay?", ("matters", {}), who=MEMBER)
    periods.ensure_rows(rent.conn, date(2027, 1, 15), ZONE, rent.clock.now)
    nudges = Nudges(rent.conn, rent.box[0].outbox, rent.reminders.locale, rent.reminders.members, rent.reminders,
                    rent.reminders.events, clock=lambda: rent.clock.now)  # fmt: skip
    assert nudges.queue("2027-01-15") == 1
    [(person, line)] = rent.conn.execute(
        "SELECT n.person_id, l.text FROM bill_nudge_line l JOIN bill_nudge n ON n.id = l.nudge_id"
    ).fetchall()
    assert (person, "rent" in line) == ("member", True)
    assert "4711" not in json.dumps([answer, shown, line])
    assert not [text for who, text in everything(rent) if who == MEMBER and "4711" in text]
    [told_owner] = [text for who, text in everything(rent) if who == OWNER and "pays this from now on" in text]
    assert "4711" in told_owner  # who keeps it is told it all


@pytest.mark.parametrize("forgotten", [False, True])
def test_the_line_that_its_day_moved(family, forgotten):
    filing(family, VISIT, said=None)
    family.conn.execute("UPDATE item SET fact_key = 'fact:x', fact_version = 1")
    if forgotten:
        forgets(family)
    else:
        keeps(family)
    moves = FactMoves(family.conn, family.box[0].outbox, family.reminders.locale, family.reminders.members,
                      family.reminders, family.reminders.events, clock=lambda: family.clock.now)  # fmt: skip
    assert moves.changed("fact:x", 1, "fact:x", 2, "2027-01-25") == 1
    told_of = {who: text for who, text in everything(family) if "moved to" in text}
    assert ("room 7" in told_of[OWNER]) is not forgotten
    assert "clinic" in told_of[MEMBER]
    assert "room" not in told_of[MEMBER]


def test_a_thing_no_longer_theirs_is_named_without_it_too(family):
    matter = family.conn.execute(
        "INSERT INTO matter(space_id, title, state, created_by, created_at, updated_at) "
        "VALUES ('personal:owner', 'Clinic', 'open', 'owner', 1, 1)"
    ).lastrowid
    [visit] = filing(family, VISIT | SHORT, said=None)
    told(family)
    keeps(family)
    filing(family, {"id": visit, "date": "2027-01-25", "remind": []}, said=None)
    family.conn.execute("UPDATE item SET matter_id = ?", (matter,))
    text = lines(family, MEMBER)[-1][0]
    assert "you will get no more reminders" in text
    assert "clinic" in text
    assert "room" not in text


def test_what_the_paper_told_all_of_them_stays_when_one_says_it_alone(talk):
    """Nobody but its keeper ever said it, and the paper: that one the family may read."""
    filing(talk, VISIT, said=LINE)
    words = "the appointment at the clinic is in room 7: only for me"
    says(talk, words, ("remember", ROOM | {"quote": "the appointment at the clinic is in room 7", "private": True}))
    assert lines(talk, MEMBER)[0][0] == LINE


@pytest.fixture
def old_bill(family):
    """A bill of an old document, whose text has the room; its owner has that forgotten."""
    bill = {"text": "pay the clinic, room 7", "date": "2027-01-15", "repeat": {"kind": "monthly", "day": 15},
            "todo": True, "kind": "due", "nudge": True}  # fmt: skip
    [made] = filing(family, bill, said=LINE)
    family.bill = int(made[1:])
    periods.ensure_rows(family.conn, date(2027, 1, 15), ZONE, family.clock.now)
    forgets(family)
    family.conn.execute("UPDATE filing SET fresh = 0")
    return family


@pytest.mark.parametrize(
    ("stands", "said"), [("waits", "Waiting to be paid"), ("alone", "No reminder is set"), ("closed", "Marked paid")]
)
def test_the_catch_up_in_counts_names_nothing_of_it(old_bill, stands, said):
    conn = old_bill.conn
    if stands != "waits":
        conn.execute("UPDATE item SET nudge = 0")
        conn.execute("UPDATE due_period SET due_on = '2027-02-15'")
        conn.execute("UPDATE filing_effect SET row_id = (SELECT MIN(id) FROM due_period)")
    if stands == "closed":
        conn.execute("UPDATE filing_effect SET kind = 'closed'")
        conn.execute("UPDATE due_period SET state = 'done'")
    effects = conn.execute(
        "SELECT e.*, ev.authenticated_subject AS sender, f.said, f.ended_at AS ended FROM filing_effect e "
        "JOIN filing f ON f.extraction_id = e.filing_id JOIN evidence ev ON ev.id = f.evidence_id"
    ).fetchall()
    text = old_bill.notices._catchup_text(effects)
    assert said in text
    assert "pay the clinic" in text
    assert "room" not in text


@pytest.mark.parametrize("way", ["nothing", "kept", "forgotten"])
def test_the_exam_asks_what_each_of_them_is_told_of_a_plan(family, way):
    """The words of the plan are stored as they were: the exam's check goes by what is said of them."""
    [visit] = filing(family, VISIT, said=None)
    if way == "kept":
        keeps(family)
    elif way == "forgotten":
        forgets(family)
    wanted = {"kind": "shared", "any": ["room 7"], "count": 0}
    played = Played((0.0,), datetime.fromtimestamp(family.clock.now, ZONE), (), None)
    assert not check(wanted, played, family.conn).ok
    whole, less = VISIT["text"], WITHOUT
    each = {"nothing": [whole, whole], "kept": [less, whole], "forgotten": [less, less]}[way]
    assert sorted(as_told(family.conn, int(visit[1:])), key=len) == each
    assert check(wanted, played, family.conn, as_told).ok is (way != "nothing")
