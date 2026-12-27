"""#1142: what was forgotten, or is kept from the reader, after Klepa told it in a message of her own is not in what a
later turn is told of that message."""

import json
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from klepa_core.host.recent import Recent
from test_expected_payment import filed
from test_memory_tools import MEMBER, OWNER, call, mem, turn  # noqa: F401  (mem is a fixture)
from test_tools import NOW

HOUR = 3600.0
VISIT = "The visit at the clinic is on 20 January"
ROOM = "The clinic's visit is in room 7"
SAID = "The visit at the clinic is on 20 January. It is in room 7."
TOLD = "Added: visit at the clinic, 20 January, room 7"


def iso(at):
    return datetime.fromtimestamp(at, UTC).isoformat(timespec="milliseconds")


@pytest.fixture
def home(mem):  # noqa: F811
    """Two facts of the owner's, told to the family; the journal goes by the same clock."""
    mem[0].knowledge.journal.clock = lambda: iso(NOW)
    turn(mem, OWNER, "told", SAID, 10)
    for statement, quote in ((VISIT, "The visit at the clinic is on 20 January"), (ROOM, "It is in room 7")):
        assert call(mem, "remember", {"statement": statement, "quote": quote, "about": "the clinic"}, "told")["fact"]
    return mem


def key_of(home, statement):
    row = home[0].conn.execute("SELECT key FROM fact WHERE statement = ? AND space_id = 'shared'", (statement,))
    return row.fetchone()[0]


def sent(home, text, *, key="week_summary:1", chat=MEMBER, ago=HOUR):
    at = iso(NOW - ago)
    home[0].conn.execute(
        "INSERT INTO outbound(idempotency_key, origin, bot, method, chat_id, payload, state, created_at, updated_at) "
        "VALUES (?, 'core', 'family', 'sendMessage', ?, ?, 'CONFIRMED', ?, ?)",
        (key, chat, json.dumps({"chat_id": chat, "text": text}), at, at),
    )


def block(home, chat=MEMBER):
    return Recent(home[0].conn, ZoneInfo("UTC"), clock=lambda: NOW).block(chat)


def forget(home, statement, run="forgets", message=20, who=OWNER, **more):
    turn(home, who, run, "forget it", message)
    return call(home, "forget", {"item": f"fact:{key_of(home, statement)}"} | more, run)


def keep(home, statement=ROOM, quote="It is in room 7", *, out=True):
    turn(home, OWNER, "keeps", f"{quote}, and that is only for me", 21)
    answer = call(
        home, "remember", {"statement": statement, "quote": quote, "about": "the clinic", "private": True}, "keeps"
    )
    assert answer["space"] == "personal"
    if out:  # of the family's memory, as they asked
        assert call(home, "forget", {"item": f"fact:{key_of(home, statement)}"}, "keeps")["status"] == "hidden"


@pytest.mark.parametrize("chat", [MEMBER, OWNER])
def test_what_was_forgotten_since_is_told_to_nobody(home, chat):
    sent(home, TOLD, chat=chat)
    assert "room 7" in block(home, chat)
    assert forget(home, ROOM)["status"] == "hidden"
    assert "room 7" not in block(home, chat)


def test_what_is_taken_back_is_told_again(home):
    sent(home, TOLD)
    forget(home, ROOM)
    forget(home, ROOM, run="undoes", message=22, undo=True)
    assert "room 7" in block(home)


def test_what_is_kept_since_is_told_to_its_keeper_alone(home):
    sent(home, TOLD)
    sent(home, TOLD, key="week_summary:2", chat=OWNER)
    keep(home)
    assert "room 7" not in block(home)
    assert "room 7" in block(home, OWNER)


def test_what_the_family_still_has_by_itself_is_told(home):
    sent(home, TOLD)
    keep(home, out=False)
    assert "room 7" in block(home)


def test_the_other_lines_of_a_message_stay(home):
    sent(home, "The week:\n- take the bins out on Monday\n- visit at the clinic, room 7\n- Felix has football")
    forget(home, ROOM)
    told = block(home)
    assert "bins" in told
    assert "football" in told
    assert "room 7" not in told


def test_a_message_with_nothing_left_makes_room_for_an_older_one(home):
    for n, text in enumerate(("take the bins out", "call the school", "water the plants")):
        sent(home, text, key=f"week_summary:{n}", ago=(9 - n) * HOUR)
    sent(home, "Room 7.", key="week_summary:9")
    forget(home, ROOM)
    told = block(home)
    assert "bins" in told
    assert "not told" not in told


def test_what_was_forgotten_before_a_message_went_out_takes_nothing_from_it(home):
    """It may be of another room 7: what was known by then is the message's own affair."""
    forget(home, ROOM)
    sent(home, "Parents' evening, room 7", ago=-1.0)
    assert "room 7" in block(home)


def a_notice(home, key="filed:member:1-1"):
    conn = home[0].conn
    item = conn.execute(
        "INSERT INTO matter(space_id, title, state, created_by, created_at, updated_at) "
        "VALUES ('shared', 'the bill', 'open', 'owner', 1, 1)"
    ).lastrowid
    item = conn.execute(
        "INSERT INTO item(matter_id, space_id, created_by, text, todo, source, state, created_at, updated_at) "
        "VALUES (?, 'shared', 'owner', 'pay the bill', 1, 'document', 'open', 1, 1)", (item,)
    ).lastrowid  # fmt: skip
    filed(conn, item)
    effect = conn.execute("SELECT id FROM filing_effect").fetchone()[0]
    conn.execute(
        "INSERT INTO filing_notice(person_id, mode, effects, outbound_key, state, created_at, sent_at) "
        "VALUES ('member', 'fresh', ?, ?, 'sent', 1, 1)",
        (json.dumps([effect]), key),
    )
    sent(home, "Added: the electricity company's paper", key=key)


@pytest.mark.parametrize(
    "gone",
    [
        "UPDATE matter SET space_id = 'personal:owner'",
        "UPDATE evidence SET space_id = 'personal:owner'",
        "UPDATE evidence SET state = 'deleted'",
    ],
)
def test_a_notice_goes_with_its_thing_or_its_paper(home, gone):
    a_notice(home)
    assert "electricity" in block(home)
    home[0].conn.execute(gone)
    assert "electricity" not in block(home)


def a_reminder(home, recipients):
    conn = home[0].conn
    conn.execute(
        "INSERT INTO reminder(id, space_id, created_by, recipients, text, rule, start_date, at_time, exact, night_ok, "
        "state, created_at, fired_until) VALUES (5, 'personal:owner', 'owner', ?, 'fetch the parcel', 'once', "
        "'2027-01-15', '08:00', 0, 0, 'done', 1, 1)",
        (json.dumps(recipients),),
    )
    conn.execute(
        "INSERT INTO reminder_firing(id, reminder_id, version, occurrence, due_at, state, created_at) "
        "VALUES (8, 5, 1, '2027-01-15', 1, 'sent', 1)"
    )
    sent(home, "Fetch the parcel", key="reminder:8:member:1")


@pytest.mark.parametrize(("recipients", "told"), [(["owner", "member"], True), (["owner", "-member"], False)])
def test_a_reminder_goes_when_its_reader_was_taken_off_it(home, recipients, told):
    a_reminder(home, recipients)
    assert ("parcel" in block(home)) is told
