"""#1142: what was forgotten, or is kept from the reader, after Klepa told it in a message of her own is not in what a
later turn is told of that message."""

import json
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from klepa_core.host.recent import Recent
from test_expected_payment import filed
from test_filing_turn import fb  # noqa: F401  (a fixture)
from test_held_back import OTHER_WORDS, PHOTOS
from test_kept_out_of_sight import FACT, MINE, letter
from test_memory_tools import MEMBER, OWNER, call, mem, turn  # noqa: F401  (mem is a fixture)
from test_plan_tools import box  # noqa: F401  (a fixture fb needs)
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


def test_a_line_with_its_number_in_other_words_goes(home):
    sent(home, "This week:\n- 20.01. hospital, Zimmer 7\n- 7:30 swimming\n- 27 rolls for the party")
    forget(home, ROOM)
    told = block(home)
    assert "Zimmer" not in told
    assert "swimming" in told
    assert "rolls" in told


def test_a_line_with_its_day_in_other_words_goes(home):
    turn(home, OWNER, "dated", "Nora's operation is on 14.03.2027", 11)
    said = {"statement": "Nora's operation is on 2027-03-14", "quote": "operation is on 14.03.2027", "about": "Nora",
            "field": "date", "value": "2027-03-14"}  # fmt: skip
    call(home, "remember", said, "dated")
    sent(home, "Coming up:\n- 14 March: hospital, bring slippers\n- 14.03. surgery\n- 15 March: football")
    assert "slippers" in block(home)
    forget(home, said["statement"])
    told = block(home)
    assert "slippers" not in told
    assert "surgery" not in told
    assert "football" in told


@pytest.mark.parametrize(
    ("said", "field", "value", "gone", "stays"),
    [
        ("Ann's birthday is on 5 May", "date", "--05-05", ["5 May: cake for A.", "05.05. party"], "6 May: football"),
        ("The gym costs 89,90 a month", "number", "89,90", ["sport: 89,90 EUR", "sport 89.90"], "bread 9,90"),
        ("The dentist is at 15:30", None, None, ["Zahnarzt 15:30", "tooth, 15.30"], "football 15:00"),
        ("The rent is 1200 euro", "number", "1200", ["flat 1.200,00", "flat 1200"], "school 200"),
    ],
)
def test_a_sum_an_hour_or_a_birthday_goes_however_it_is_written(home, said, field, value, gone, stays):
    turn(home, OWNER, "says", said, 12)
    fact = {"statement": said, "quote": said, "about": "it"} | ({"field": field, "value": value} if field else {})
    call(home, "remember", fact, "says")
    sent(home, "\n".join(["This week:", *gone, stays]))
    assert all(line in block(home) for line in gone)
    forget(home, said)
    told = block(home)
    assert not [line for line in gone if line in told]
    assert stays in told


@pytest.mark.parametrize("fact", [OTHER_WORDS, PHOTOS])
def test_what_is_held_back_while_its_keeper_is_asked_is_not_told_meanwhile(fb, fact):  # noqa: F811
    """#1039: the fact stands, and no door gives it to the others for a day."""
    letter(fb, fact)
    text = f"This week:\n- dentist: {fact['statement']}\n- cabinet 12\n- water the plants"
    sent(fb, text)
    sent(fb, text, key="week_summary:2", chat=OWNER)
    assert "12" in block(fb)
    assert "holds that back from the others" in call(fb, "remember", MINE)["say"]
    fb[0].conn.execute("DELETE FROM keeping_said")  # what is held is asked for itself
    told = block(fb).partition("plants")[0]
    assert "- dentist" not in told
    assert "cabinet" not in told
    assert "water the" in told
    assert "cabinet 12" in block(fb, OWNER)


def test_who_sent_the_letter_in_is_kept_from_nothing_of_it(fb):  # noqa: F811
    """As in the letter itself (#1108)."""
    fb[0].knowledge.journal.clock = lambda: iso(NOW)
    letter(fb, sender="member")
    for chat in (MEMBER, OWNER):
        sent(fb, "This week: cabinet 12", chat=chat, key=f"week_summary:{chat}")
    assert "cabinet 12" in block(fb)
    call(fb, "remember", MINE | {"private": True})
    assert "cabinet 12" in block(fb)


def test_a_keeper_is_told_it_though_they_called_it_otherwise(fb):  # noqa: F811
    fb[0].knowledge.journal.clock = lambda: iso(NOW)
    letter(fb, FACT)
    sent(fb, "This week: cabinet 12")
    sent(fb, "This week: cabinet 12", key="week_summary:2", chat=OWNER)
    other = {"statement": "The dentist waits upstairs, door 12", "quote": "in room 12"}
    call(fb, "remember", MINE | other)
    assert "cabinet" not in block(fb)
    assert "cabinet 12" in block(fb, OWNER)


def test_what_was_kept_long_ago_and_is_forgotten_since_goes(home):
    """It was opened to the family meanwhile, and the forgetting ended that."""
    sent(home, "Visit at the notary, room 31")
    conn = home[0].conn
    conn.execute("INSERT INTO keeping(id, person_id, since, forgotten_at) VALUES (9, 'owner', 1, ?)", (NOW,))
    conn.execute(
        "INSERT INTO keeping_said(id, keeping_id, statement, quote, at) "
        "VALUES ('x', 9, 'The notary is in room 31', 'The notary is in room 31', 1)"
    )
    assert "31" not in block(home)


def test_a_notice_of_a_thing_that_rests_on_a_forgotten_fact_goes(home):
    a_notice(home)
    home[0].conn.execute("UPDATE item SET fact_key = ?", (key_of(home, ROOM),))
    assert "electricity" in block(home)
    forget(home, ROOM)
    assert "electricity" not in block(home)


def test_a_private_note_that_was_never_told_takes_nothing(home):
    sent(home, "Take Felix to the dentist at 15:00", key="reminder:8:member")
    turn(home, OWNER, "notes", "My dentist is Dr. Brown, that is only for me", 23)
    note = {"statement": "The owner's dentist is Dr. Brown", "quote": "My dentist is Dr. Brown", "about": "dentist"}
    assert call(home, "remember", note | {"private": True}, "notes")["space"] == "personal"
    assert "Take Felix to the dentist" in block(home)


def test_a_private_number_that_a_message_of_hers_does_tell_goes(home):
    """Klepa put it in a plan by hand: no fact of the family's says it."""
    sent(home, "Visit at the notary, room 31")
    turn(home, OWNER, "notes", "The notary is in room 31, that is only for me", 23)
    note = {"statement": "The notary is in room 31", "quote": "The notary is in room 31", "about": "notary"}
    call(home, "remember", note | {"private": True}, "notes")
    assert "31" not in block(home)
    assert "31" not in block(home, MEMBER)


def test_a_private_note_its_owner_has_forgotten_takes_nothing_either(home):
    test_a_private_note_that_was_never_told_takes_nothing(home)
    key = home[0].conn.execute("SELECT key FROM fact WHERE statement LIKE '%Brown'").fetchone()[0]
    turn(home, OWNER, "drops", "forget my dentist", 24)
    call(home, "forget", {"item": f"fact:{key}"}, "drops")
    assert "Take Felix to the dentist" in block(home)


def test_what_another_kept_before_the_message_went_out_takes_nothing(home):
    turn(home, OWNER, "notes", "The notary is in room 31, that is only for me", 23)
    note = {"statement": "The notary is in room 31", "quote": "The notary is in room 31", "about": "notary"}
    call(home, "remember", note | {"private": True}, "notes")
    sent(home, "Parents' evening, room 31", ago=-1.0)
    assert "31" in block(home)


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
    effect, filing = conn.execute("SELECT id, filing_id FROM filing_effect").fetchone()
    if key.startswith("filed:"):
        conn.execute(
            "INSERT INTO filing_notice(person_id, mode, effects, outbound_key, state, created_at, sent_at) "
            "VALUES ('member', 'fresh', ?, ?, 'sent', 1, 1)",
            (json.dumps([effect]), key),
        )
    else:
        period = conn.execute(
            "INSERT INTO due_period(item_id, cycle, due_on, state, made_by, created_at, updated_at) "
            "VALUES (?, '2027-01', '2027-01-16', 'open', 'filing', 1, 1)", (item,)
        ).lastrowid  # fmt: skip
        conn.execute(
            "INSERT INTO payment_question(filing_id, item_id, row_id, person_id, question, outbound_key, state, "
            "created_at) VALUES (?, ?, ?, 'member', 'paid?', ?, 'asked', 1)",
            (filing, item, period, key),
        )
    sent(home, "Added: the electricity company's paper", key=key)


@pytest.mark.parametrize(
    "gone",
    [
        "UPDATE matter SET space_id = 'personal:owner'",
        "UPDATE evidence SET space_id = 'personal:owner'",
        "UPDATE evidence SET state = 'deleted'",
        "INSERT INTO keeping(id, person_id, since) VALUES (9, 'owner', 1); "
        "INSERT INTO keeping_said(id, keeping_id, evidence_id, at) VALUES ('lost', 9, 'paper', 1)",
    ],
)
@pytest.mark.parametrize("key", ["filed:member:1-1", "pay:3"])
def test_a_notice_goes_with_its_thing_or_its_paper(home, gone, key):
    a_notice(home, key)
    assert "electricity" in block(home)
    for one in gone.split("; "):
        home[0].conn.execute(one)
    assert "electricity" not in block(home)


def test_a_moved_thing_goes_when_it_is_no_longer_theirs(home):
    a_notice(home)
    item = home[0].conn.execute("SELECT id FROM item").fetchone()[0]
    sent(home, "Pack the bag: moved to 21 January", key=f"fact_moved:{item}:k:2")
    assert "bag" in block(home)
    home[0].conn.execute("UPDATE matter SET space_id = 'personal:owner'")
    assert "bag" not in block(home)


def test_who_was_taken_off_and_sees_the_thing_again_keeps_the_message(home):
    a_reminder(home, ["owner", "-member"])
    conn = home[0].conn
    item = conn.execute(
        "INSERT INTO item(space_id, created_by, text, todo, source, state, created_at, updated_at) "
        "VALUES ('personal:owner', 'member', 'parcel', 1, 'person', 'open', 1, 1)"
    ).lastrowid
    assert "parcel" not in block(home)
    conn.execute("UPDATE reminder SET item_id = ?", (item,))
    assert "parcel" in block(home)


def test_a_message_of_a_thing_that_rests_on_a_forgotten_fact_goes(home):
    a_reminder(home, ["owner", "member"])
    conn = home[0].conn
    item = conn.execute(
        "INSERT INTO item(space_id, created_by, text, todo, source, state, fact_key, created_at, updated_at) "
        "VALUES ('personal:owner', 'owner', 'parcel', 1, 'person', 'open', ?, 1, 1)", (key_of(home, ROOM),)
    ).lastrowid  # fmt: skip
    conn.execute("UPDATE reminder SET item_id = ?", (item,))
    assert "parcel" in block(home)
    forget(home, ROOM)
    assert "parcel" not in block(home)


def test_a_recording_made_private_takes_what_was_read_from_it(home):
    a_notice(home, "filed:member:1-1")
    home[0].conn.execute("UPDATE fact SET statement = 'The boiler has code Q4417' WHERE key = 'k'")
    sent(home, "The boiler: Q4417", key="week_summary:4")
    assert "Q4417" in block(home)
    home[0].conn.execute("UPDATE fact SET status = 'hidden' WHERE key = 'k'")  # as own_voice.py does
    home[0].knowledge.journal.record("hide", "record:paper", "personal:owner", "owner")
    assert "Q4417" not in block(home)
    sent(home, "The boiler: Q4417", key="week_summary:5", chat=OWNER)
    assert "Q4417" in block(home, OWNER)  # who made it private


def test_a_nudge_goes_with_its_bill(home):
    a_notice(home)
    conn = home[0].conn
    nudge = conn.execute(
        "INSERT INTO bill_nudge(person_id, day, template, state, queued_at) VALUES ('member', '2027-01-15', '', "
        "'sent', 1)"
    ).lastrowid
    conn.execute(
        "INSERT INTO bill_nudge_line(nudge_id, item_id, row_ids, text) SELECT ?, id, '[]', '' FROM item", (nudge,)
    )
    sent(home, "Water is to be paid today", key="nudge:member:2027-01-15")
    assert "Water" in block(home)
    conn.execute("UPDATE matter SET space_id = 'personal:owner'")
    assert "Water" not in block(home)


@pytest.mark.parametrize("about", ["the fact", "the plan"])
def test_a_find_of_the_rounds_goes_with_what_it_was_about(home, about):
    conn = home[0].conn
    a_notice(home)
    item = conn.execute("SELECT id FROM item").fetchone()[0]
    key = f"fact:{key_of(home, ROOM)}" if about == "the fact" else f"item:{item}"
    conn.execute("INSERT INTO round(id, person_id, slot, state, queued_at) VALUES (3, 'member', 'a', 'done', 1)")
    conn.execute("INSERT INTO round_matter(round_id, key, number, came, at) VALUES (3, ?, '1', 'told', 1)", (key,))
    conn.execute("INSERT INTO find(id, round_id, person_id, about, sort, state, made_at) "
                 "VALUES (4, 3, 'member', ?, 'other', 'sent', 1)", (key,))  # fmt: skip
    sent(home, "Bring slippers, the floor there is cold. " + "And one more warm thing. " * 18, key="find:4")
    assert "slippers" in block(home)
    assert "warm thing. And one more warm thing. And" in block(home)[-200:]  # a find is told whole
    if about == "the fact":
        forget(home, ROOM)
    else:
        conn.execute("UPDATE matter SET space_id = 'personal:owner'")
    assert "slippers" not in block(home)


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
