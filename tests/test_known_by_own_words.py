"""#743: a thing Klepa wrote down in words of her own ("Departure" for "my plane") is known by the person's words of the
message it was made with too, so a removal of several by name takes it along. In doubt it is asked about, as before."""

import pytest

from helpers import MEMBER, OWNER
from klepa_core.host.tools import ToolRefused
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture box needs)
from test_plan_tools import box, rows  # noqa: F401  (box is a fixture)

FOUR = "Tomorrow: my plane at 3, the oven at 5, the dentist at 10 and the gas meter in the evening"
TEXTS = ("Departure, 03:00", "Check the oven", "Dentist", "Read the gas meter")
ALL = "No more plane, oven, dentist or gas meter"


def ended(box, run_id):  # noqa: F811
    """The turn is over: its message is answered."""
    conn, now = box[0].conn, box[0].reminders.clock()
    conn.execute(
        "UPDATE host_message SET answered_at = ? WHERE id = (SELECT host_message_id FROM host_run WHERE run_id = ?)",
        (now, run_id),
    )


def made(box, said=FOUR, texts=TEXTS, who=OWNER, **how):  # noqa: F811
    """Things made in one turn; the next message comes an hour later."""
    clock = box[0].reminders.clock
    box[0].conn.execute("DELETE FROM host_message")
    turn(box, who, "run-1", said, 10, **how)
    box[0].conn.execute("UPDATE host_message SET created_at = ?", (clock() - 5,))
    ids = [call(box, "plan", {"text": text, "date": "2027-01-20", "time": "10:00"})["id"] for text in texts]
    ended(box, "run-1")
    return ids


def later(box, said, who=OWNER, **how):  # noqa: F811
    stamp = box[0].reminders.clock() + 3600
    turn(box, who, "run-2", said, 11, **how)
    box[0].conn.execute("UPDATE host_message SET created_at = ? WHERE message_id = 11", (stamp,))


def dropped(box, ids):  # noqa: F811
    done = []
    for item in ids:
        try:
            call(box, "drop", {"id": item}, run_id="run-2")
        except ToolRefused:
            continue
        done.append(item)
    return done


@pytest.mark.parametrize("order", [(0, 1, 2, 3), (1, 0, 2, 3), (3, 2, 1, 0)])
def test_the_four_go_by_the_words_they_were_asked_with(box, order):  # noqa: F811
    ids = made(box)
    later(box, ALL)
    assert len(dropped(box, [ids[nth] for nth in order])) == 4


def test_weeks_later_too(box):  # noqa: F811
    """The runs go after a week, a person's messages stay."""
    ids = made(box)
    later(box, ALL)
    box[0].conn.execute("DELETE FROM host_tool_effect")
    box[0].conn.execute("DELETE FROM host_run WHERE run_id = 'run-1'")
    assert len(dropped(box, [ids[1], ids[0], ids[2], ids[3]])) == 4


@pytest.mark.parametrize("said", ["cancel the oven and all the rest", "no more oven, dentist, gas meter"])
def test_what_no_word_of_theirs_names_is_asked_about(box, said):  # noqa: F811
    ids = made(box)
    later(box, said)
    assert ids[0] not in dropped(box, [ids[1], ids[0]])


@pytest.mark.parametrize("filed", [("Departure",), ("Check the oven", "Dentist", "Read the gas meter")])
def test_what_a_documents_filing_made_meanwhile_has_no_words_of_theirs(box, filed):  # noqa: F811
    """It is no thing of that message, neither as the one asked about nor beside it."""
    ids = made(box)
    marks = ", ".join("?" * len(filed))
    box[0].conn.execute(f"UPDATE item SET source = 'document' WHERE text LIKE 'Dep%' OR text IN ({marks})", filed)
    later(box, ALL)
    assert dropped(box, [ids[1], ids[0]]) == [ids[1]]


def test_nor_does_it_make_the_word_doubtful(box):  # noqa: F811
    ids = made(box, texts=(*TEXTS, "Invoice of the school"))
    box[0].conn.execute("UPDATE item SET source = 'document' WHERE id = 5")
    later(box, ALL)
    assert dropped(box, [ids[1], ids[0]]) == [ids[1], ids[0]]


def test_a_word_of_another_thing_of_that_message_does_not_name_it(box):  # noqa: F811
    """ "The oven" is the oven's, though the message the departure was made with holds it."""
    ids = made(box, FOUR.replace("oven", "ovens and the oven"))
    later(box, "no more oven, no more ovens")
    assert dropped(box, [ids[1], ids[0]]) == [ids[1]]


def test_of_two_with_words_of_klepas_own_neither_is_known(box):  # noqa: F811
    """Which of them "the plane" is, nothing says."""
    ids = made(box, "my plane at 3, the oven at 5, granny at noon", ("Departure", "Check the oven", "Family visit"))
    later(box, "no more plane and oven")
    assert dropped(box, [ids[1], ids[0], ids[2]]) == [ids[1]]


@pytest.mark.parametrize(
    ("said", "today"),
    [
        ("yes, go ahead", "no more oven, I will go ahead of you"),
        ("urgent", "no more oven, it is not urgent"),
        ("my plane is at 3 tomorrow", "forget the plane and the oven"),
    ],
)
def test_a_thing_alone_in_its_message_is_asked_about(box, said, today):  # noqa: F811
    """A bare answer to Klepa's own proposal names nothing; that a message is a list of things, the others show."""
    [departure] = made(box, said, ("Departure",))
    [oven] = made_beside(box, "Check the oven")
    later(box, today)
    assert dropped(box, [oven, departure]) == [oven]


def made_beside(box, *texts):  # noqa: F811
    """Things of another message, some minutes after."""
    stamp = box[0].reminders.clock() + 60
    box[0].reminders.clock = box[0].clock = lambda: stamp
    turn(box, OWNER, "run-b", "and the oven at 5", 12)
    box[0].conn.execute("UPDATE host_message SET created_at = ? WHERE message_id = 12", (stamp - 5,))
    ids = [call(box, "plan", {"text": text, "date": "2027-01-20"}, run_id="run-b")["id"] for text in texts]
    ended(box, "run-b")
    return ids


def test_a_text_that_kept_a_word_of_theirs_is_known_by_its_text_alone(box):  # noqa: F811
    ids = made(box, "print the plane ticket, and the oven at 5", ("Print the ticket", "Check the oven"))
    later(box, "no more oven, and I took the plane")
    assert dropped(box, [ids[1], ids[0]]) == [ids[1]]


def test_words_of_another_member_or_a_forward_do_not_name_it(box):  # noqa: F811
    ids = made(box, forwarded=True)
    later(box, ALL)
    assert dropped(box, [ids[1], ids[0]]) == [ids[1]]


def test_nor_does_it_for_another_person(box):  # noqa: F811
    """What Member called it, only Member's words can say; the owner sees the thing's text."""
    clock = box[0].reminders.clock
    turn(box, MEMBER, "run-1", FOUR, 10)
    box[0].conn.execute("UPDATE host_message SET created_at = ?", (clock() - 5,))
    shared = call(box, "matter", {"title": "Trip", "private": False})["id"]
    thing = {"date": "2027-01-20", "matter": shared}
    ids = [call(box, "plan", {"text": text} | thing)["id"] for text in TEXTS]
    ended(box, "run-1")
    later(box, ALL)
    assert dropped(box, [ids[1], ids[0]]) == [ids[1]]


def test_the_word_must_be_in_todays_message_too(box):  # noqa: F811
    ids = made(box)
    later(box, "cancel everything, please")
    assert dropped(box, ids) == [ids[0]]  # the first one of a message always goes


def test_a_word_in_another_form_is_the_other_things_too(box):  # noqa: F811
    """So "plane" is the one word left for the departure."""
    ids = made(box, "my plane at 3, and the oven at 5", ("Departure", "Check both ovens"))
    later(box, "no more oven, no more plane")
    assert dropped(box, [ids[1], ids[0]]) == [ids[1], ids[0]]


def beside_it(box, message_id, said):  # noqa: F811
    """Another message of the owner's, not answered before the first one's turn was over."""
    stamp = box[0].reminders.clock()
    turn(box, OWNER, f"run-{message_id}", said, message_id)
    box[0].conn.execute(
        "UPDATE host_message SET created_at = ?, answered_at = ? WHERE message_id = ?",
        (stamp - 3, stamp + 9, message_id),
    )


def test_a_message_that_waited_meanwhile_is_not_the_one(box):  # noqa: F811
    ids = made(box, "my plane at 3 and the oven", TEXTS[:2])
    beside_it(box, 12, "and what of the parrot and the oven")
    later(box, "no more parrot, no more oven")
    assert dropped(box, [ids[1], ids[0]]) == [ids[1]]


def test_nor_is_ones_own_of_that_minute_for_what_another_made(box):  # noqa: F811
    test_nor_does_it_for_another_person(box)
    beside_it(box, 12, "my plane, and the parrot")
    parrot = call(box, "plan", {"text": "Feed the parrot", "date": "2027-01-20"}, run_id="run-12")["id"]
    call(box, "drop", {"id": parrot}, run_id="run-12")
    turn(box, OWNER, "run-3", "no plane, no oven", 13)
    ids = [f"i{row[0]}" for row in box[0].conn.execute("SELECT id FROM item WHERE state = 'open' ORDER BY id")]
    assert len(ids) == 3
    call(box, "drop", {"id": ids[1]}, run_id="run-3")
    with pytest.raises(ToolRefused, match="One removal per message"):
        call(box, "drop", {"id": ids[0]}, run_id="run-3")


def test_a_message_in_two_parts_gives_the_words_of_both(box):  # noqa: F811
    ids = made(box, "the oven at 5 too", TEXTS[:2])
    conn = box[0].conn
    turn(box, OWNER, "run-0", "my plane at 3", 9)  # sent just before, and answered with the other
    box[1].journal.conn.execute("UPDATE inbound_update SET raw = json_set(raw, '$.message.as_sent', json('true'))")
    conn.execute("DELETE FROM host_run WHERE run_id = 'run-0'")
    conn.execute(
        "UPDATE host_message SET id = 0, joined_to = (SELECT id FROM host_message WHERE message_id = 10), "
        "created_at = (SELECT created_at FROM host_message WHERE message_id = 10), "
        "answered_at = (SELECT answered_at FROM host_message WHERE message_id = 10) WHERE message_id = 9"
    )
    later(box, "no more plane and oven")
    assert dropped(box, [ids[1], ids[0]]) == [ids[1], ids[0]]


def test_words_an_inline_bot_wrote_are_not_theirs(box):  # noqa: F811
    ids = made(box)
    box[1].journal.conn.execute(
        "UPDATE inbound_update SET raw = json_set(raw, '$.message.via_bot', json('{\"id\": 5}'))"
    )
    later(box, ALL)
    assert dropped(box, [ids[1], ids[0]]) == [ids[1]]


def test_a_members_name_names_no_thing(box):  # noqa: F811
    """ "Remind Member of my plane" makes no word for the plane of their name."""
    ids = made(box, "Remind Member of my plane at 3, and the oven at 5", TEXTS[:2])
    later(box, "no more oven, Member is asleep")
    assert dropped(box, [ids[1], ids[0]]) == [ids[1]]


def test_a_word_in_another_things_text_is_that_things(box):  # noqa: F811
    ids = made(box)
    [tickets] = made_beside(box, "Print the plane tickets")
    later(box, "no more oven and plane tickets")
    assert dropped(box, [ids[1], ids[0]]) == [ids[1]]
    assert dropped(box, [tickets]) == [tickets]


# ---- where a word may mean something else ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("said", "today"),
    [
        ("My plane, the oven, and I must not forget the passport", "the oven is off, and I cannot find my passport"),
        ("My plane, the oven, and I must not forget the passport", "no more oven and no plane"),
        ("yes, write it down, and the oven too", "the oven is off, write to me when it is done"),
        ("Note that, and the oven", "the oven is off, note it"),
    ],
)
def test_only_one_word_that_is_left_names_it(box, said, today):  # noqa: F811
    """Of several, or of a word that only asks to write something down, nothing says that it is the thing."""
    ids = made(box, said, TEXTS[:2])
    later(box, today)
    assert dropped(box, [ids[1], ids[0]]) == [ids[1]]


def test_a_thing_changed_since_is_known_by_its_text_alone(box):  # noqa: F811
    """ "No, it is the train, not a plane": the word was taken back."""
    [departure, oven] = made(box, "my plane at 3, and the oven at 5", TEXTS[:2])
    stamp = box[0].reminders.clock() + 60
    box[0].reminders.clock = box[0].clock = lambda: stamp
    turn(box, OWNER, "run-c", "no, it is the train", 14)
    box[0].conn.execute("UPDATE host_message SET created_at = ? WHERE message_id = 14", (stamp,))
    call(box, "plan", {"id": departure, "text": "Trip to the lake"}, run_id="run-c")
    ended(box, "run-c")
    later(box, "the oven is off. The plane of my brother lands at noon")
    assert dropped(box, [oven, departure]) == [oven]


@pytest.mark.parametrize("over", ["done", "drop"])
def test_a_word_of_a_thing_that_is_over_is_still_that_things(box, over):  # noqa: F811
    [departure, oven] = made(box, "my plane at 3, and the oven at 5", TEXTS[:2])
    [granny] = made_beside(box, "Call granny about the plane")
    turn(box, OWNER, "run-c", "granny knows", 14)
    box[0].conn.execute("UPDATE host_message SET created_at = ? WHERE message_id = 14", (box[0].reminders.clock(),))
    call(box, over, {"id": granny}, run_id="run-c")
    ended(box, "run-c")
    box[0].conn.execute("UPDATE item SET updated_at = updated_at - 60 WHERE state != 'open'")
    later(box, "the oven is off. Granny took her plane")
    assert dropped(box, [oven, departure]) == [oven]


@pytest.mark.parametrize("nth", [0, 99])
def test_of_two_messages_open_at_the_time_nothing_says_which_it_was(box, nth):  # noqa: F811
    """One that waited long for its answer, before it or after it."""
    ids = made(box, "my plane at 3 and the oven", TEXTS[:2])
    beside_it(box, 12, "look at the garden")
    box[0].conn.execute("DELETE FROM host_run WHERE run_id = 'run-12'")
    box[0].conn.execute("UPDATE host_message SET id = ? WHERE message_id = 12", (nth,))
    later(box, "no more oven, no more garden, no more plane")
    assert dropped(box, [ids[1], ids[0]]) == [ids[1]]


def test_that_neither_has_a_word_of_theirs_leaves_it_open(box):  # noqa: F811
    """One word is left, but two things it may mean."""
    ids = made(box, "my plane at 3, the oven at 5", ("Departure", "Check the oven", "Pack a bag"))
    later(box, "no more oven, no more plane")
    assert dropped(box, [ids[1], ids[0], ids[2]]) == [ids[1]]


def test_the_members_name_and_the_asking_leave_the_one_word(box):  # noqa: F811
    ids = made(box, "Do not forget to remind Member of my plane at 3, and the oven at 5", TEXTS[:2])
    later(box, "no more oven, no more plane")
    assert dropped(box, [ids[1], ids[0]]) == [ids[1], ids[0]]


def test_what_another_keeps_to_themselves_takes_no_word(box):  # noqa: F811
    """Its text is not the person's to feel."""
    ids = made(box, "my plane at 3, and the oven at 5", TEXTS[:2])
    turn(box, MEMBER, "run-m", "the plane tickets, for me alone", 21)
    call(box, "plan", {"text": "Print the plane tickets", "date": "2027-01-20", "private": True}, run_id="run-m")
    box[0].conn.execute("UPDATE item SET state = 'done' WHERE text LIKE 'Print%'")
    assert rows(box[0].conn, "SELECT space_id FROM item WHERE state = 'done'") == [("personal:member",)]
    later(box, "no more oven, no more plane")
    assert dropped(box, [ids[1], ids[0]]) == [ids[1], ids[0]]
