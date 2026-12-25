"""#943: a thing's day and hour are its fields, so a filing leaves them out of its name, and the notice of a move says
the new day once, with the name the person knew."""

from datetime import date

import pytest

from helpers import MEMBER, OWNER
from klepa_core.host.instruction import filing_instruction
from klepa_core.host.tools import ToolRefused
from klepa_core.kept import timeless
from test_memory_tools import call, mem  # noqa: F401  (a fixture box needs)
from test_moved_by_a_filing import MOVED, VISIT, ends, filing, other, says, starts, texts, there
from test_notice_after_chat import chat  # noqa: F401  (fixture)
from test_plan_tools import box  # noqa: F401  (fixture)

DAY = date(2027, 2, 5)


@pytest.mark.parametrize(
    ("text", "left"),
    [
        ("Dentist, 5 February at 10:00, room 12. Bring the card.", "Dentist, room 12. Bring the card."),
        ("Dentist 5 February at 10:00", "Dentist"),
        ("Dentist on Friday, 5 February 2027, 10:00", "Dentist"),
        ("Dentist (05.02.2027, 10:00)", "Dentist"),
        ("Dentist - 05.02. at 10:00", "Dentist"),
        ("Dentist 05.02 at 10:00, room 12", "Dentist, room 12"),
        ("Dentist on Fri, 5 Feb at 10:00 am", "Dentist"),
        ("Dentist, 5 February at 10:00-11:00", "Dentist, at 10:00-11:00"),
        ("Pay by the 5th of February", "Pay"),
        ("Turn the oven on at 10:00", "Turn the oven on"),
        ("February 5th: dentist", "dentist"),
        ("2027-02-05 dentist", "dentist"),
        ("Pay the rent by 5 February", "Pay the rent"),
        ("At 10:00 the dentist", "the dentist"),
    ],
)
def test_the_day_and_the_hour_go_out_of_a_name(text, left):
    assert timeless(text, [DAY], ["10:00"]) == left


@pytest.mark.parametrize(
    "text",
    [
        "Dentist, room 12",
        "Birthday of Ann, 5 February 1990",  # another year is another day
        "Dentist, 15 February at 10:30",
        "Pay 10.00 EUR",
        "Pills 1:10:00",
        "5 February at 10:00",  # nothing would be left
        "Call 05.02.99-17",
        "Contract 105.02.",
        "Parking, pay 5.02 EUR",
        "Pay by 5.02 EUR",
        "Dentist, room 5.02",
        "Flight LH 5.02 to Berlin",
        "Version 5.2 update",
        "Invoice 2027-02-05/3",
        "Train 10:00 - 14:30 Munich",
        "Open from 9:00 to 10:00",
        "Call the 10:00 hotline about the bill",
        "The 5 February agreement",
        "Pay the rent for 5 February - 5 March",
        "Dentist at 10:00 pm",
    ],
)
def test_anything_else_stays(text):
    assert timeless(text, [DAY], ["10:00"]) == text


def test_both_ends_of_a_span_go():
    assert timeless("The fair, 5 February - 8 February", [DAY, date(2027, 2, 8)], []) == "The fair"


@pytest.mark.parametrize("text", ["Dentist (until 5.02: on 05.02.)", "Dentist: on 5 February to 05.02."])
def test_what_is_left_is_left_for_good(text):
    """The review: the text a refusal gives was refused again."""
    assert timeless(text, [DAY], ["10:00"]) == "Dentist"


def test_with_no_hour_of_its_own_one_in_the_text_stays():
    assert timeless("Pills at 10:00", [DAY], []) == "Pills at 10:00"


# ---- the filing ----------------------------------------------------------------------------------------------------
NEW = "Dentist, 5 February at 10:00, room 12. Bring the card."


@pytest.mark.parametrize("there_already", [True, False])
def test_a_filing_gives_no_name_with_the_day_in_it(chat, there_already):  # noqa: F811
    ids = {"id": there(chat)} if there_already else {}
    extraction, run = starts(chat)
    with pytest.raises(ToolRefused, match=r"Dentist, room 12\. Bring the card\.") as refused:
        call(chat.box, "plan", VISIT | ids | {"text": NEW, "date": "2027-02-05"}, run_id=run)
    assert "date and time" in str(refused.value)
    assert chat.conn.execute("SELECT COUNT(*) FROM item WHERE on_date = '2027-02-05'").fetchone()[0] == 0
    done = call(chat.box, "plan", VISIT | ids | {"text": "Dentist, room 12", "date": "2027-02-05"}, run_id=run)
    assert done["status"] == ("changed" if there_already else "planned")
    ends(chat, extraction, run)


def test_a_name_that_was_there_may_be_given_again_as_it_is(chat):  # noqa: F811
    """A personal record may not reword a family thing, so it could go no further."""
    visit = there(chat, text="Dentist, 5 February", date="2027-02-05")
    extraction, run = starts(chat)
    given = {"id": visit, "text": "Dentist, 5 February", "time": "11:00"}
    assert call(chat.box, "plan", given, run_id=run)["status"] == "changed"
    ends(chat, extraction, run)


def test_a_person_calls_a_thing_as_they_like(chat):  # noqa: F811
    [made] = says(chat, "remind me", ("plan", VISIT | {"text": "Dentist 3 February at 10:00"}))
    assert made["status"] == "planned"


def test_the_filing_is_told_so():
    text = filing_instruction("en")
    assert "never its own day or hour" in text
    assert "its time and flight" not in text


# ---- the notice ----------------------------------------------------------------------------------------------------
def test_the_notice_says_the_new_day_once_with_the_name_they_knew(chat):  # noqa: F811
    visit = there(chat)
    filing(chat, {"id": visit, "date": "2027-02-05", "text": "Appointment with the dentist, room 12"}, said=None)
    assert texts(chat) == [(OWNER, f"{MOVED} I will remind you on 4 February at 19:00.")]


def test_an_older_name_with_a_day_in_it_is_told_without_it(chat):  # noqa: F811
    """One filed before this rule: neither the old day nor the new one stands in the name."""
    visit = there(chat, text="Dentist 3 February at 10:00")
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None)
    chat.conn.execute("UPDATE item SET text = 'Dentist 5 February at 10:00'")  # as an older Klepa's filing did
    [(_, text)] = texts(chat)
    assert text.startswith(MOVED)


def test_a_name_a_person_gave_since_is_the_one_told(chat):  # noqa: F811
    visit = there(chat, **other("both"))
    filing(chat, {"id": visit, "date": "2027-02-05", "text": "Appointment, room 12"}, said=None)
    says(chat, "it is the clinic", ("plan", {"id": visit, "text": "Clinic"}), who=MEMBER)
    assert [(who, "“Clinic”" in text) for who, text in texts(chat)] == [(OWNER, True)]


@pytest.mark.parametrize("private", [False, True])
def test_a_move_takes_the_old_day_out_of_an_older_name(chat, private):  # noqa: F811
    """One filed before this rule would say the old day for good; a personal record may move it too, and gives no
    words."""
    visit = there(chat, text="Dentist 3 February at 10:00, room 12")
    chat.conn.execute("UPDATE item SET source = 'document'")
    extraction, run = starts(chat, private=private)
    assert call(chat.box, "plan", {"id": visit, "date": "2027-02-05"}, run_id=run)["status"] == "changed"
    ends(chat, extraction, run)
    assert [tuple(row) for row in chat.conn.execute("SELECT text FROM item UNION SELECT text FROM reminder")] == [
        ("Dentist, room 12",)
    ]


def test_the_last_day_of_a_span_too(chat):  # noqa: F811
    extraction, run = starts(chat)
    span = {"text": "The fair, until 8 February", "date": "2027-02-05", "until": "2027-02-08", "todo": False}
    with pytest.raises(ToolRefused, match="like “The fair”"):
        call(chat.box, "plan", span, run_id=run)
    ends(chat, extraction, run)


@pytest.mark.parametrize(
    ("change", "text"), [({"time": "11:00"}, "Dentist"), (other("both"), "Dentist 3 February at 10:00")]
)
def test_an_older_name_loses_them_only_when_the_thing_moves(chat, change, text):  # noqa: F811
    visit = there(chat, text="Dentist 3 February at 10:00")
    chat.conn.execute("UPDATE item SET source = 'document'")
    extraction, run = starts(chat)
    call(chat.box, "plan", {"id": visit} | change, run_id=run)
    ends(chat, extraction, run)
    assert chat.conn.execute("SELECT text FROM item").fetchone()[0] == text


def test_who_did_not_know_the_thing_hears_its_new_name(chat):  # noqa: F811
    visit = there(chat)
    filing(chat, {"id": visit, "date": "2027-02-05", "text": "Clinic"} | other("both"), said=None)
    named = {who: ("“Dentist”" in text, "“Clinic”" in text) for who, text in texts(chat)}
    assert named == {OWNER: (True, False), MEMBER: (False, True)}


def test_a_name_a_person_gave_stays_as_they_gave_it(chat):  # noqa: F811
    visit = there(chat, text="Dentist 3 February at 10:00")
    filing(chat, {"id": visit, "date": "2027-02-05"}, said=None)
    assert chat.conn.execute("SELECT text FROM item").fetchone()[0] == "Dentist 3 February at 10:00"
