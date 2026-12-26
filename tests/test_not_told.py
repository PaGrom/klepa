"""#1108: the text of a family letter for the others, without what one of them keeps to themselves."""

import pytest

from klepa_core.knowledge import Said
from klepa_core.not_told import NOT_TOLD, without

NAMES = ["Nora", "Felix", "Olga"]
OPERATION = Said("Nora has an operation on 14 March", "your operation on 14 March at 9", "date:operation", "2027-03-14")
ROOM = Said("The dentist is in room 12", "The dentist sees you in room 12", "other:room", "12")
RESULT = Said("Nora's blood test shows a lack of iron", "Your blood test shows a lack of iron")


def told(text, *facts, known="", its_page=False):
    return without(text, facts, known, NAMES, its_page=its_page)


@pytest.mark.parametrize(("fact", "known", "line"), [
    (OPERATION, "", "Subject: operation, 14 March"),
    (OPERATION, "", "Date of the operation: 14.03.2027"),
    (OPERATION, "", "We confirm your operation on 14 March at 9."),
    (OPERATION, "", "Please come to your operation fasting."),
    (OPERATION, "", "14.03.2027, 9:00"),
    (OPERATION, "", "on 14 March at 9"),
    (OPERATION, "The guests come on 14 March", "Operations are on the second floor."),
    (ROOM, "", "The dentist sees you in room 12."),
    (ROOM, "The visit to the dentist is on 3 May", "Room 12, second floor"),
    (ROOM, "The visit to the dentist is on 3 May", "Room: 12"),
    (RESULT, "", "Your blood test shows a lack of iron."),
    (RESULT, "", "Take the iron with a meal."),
])  # fmt: skip
def test_a_line_that_gives_it_away_is_not_told(fact, known, line):
    assert told(f"Dear Nora,\n{line}\nKind regards", fact, known=known) == f"Dear Nora,\n{NOT_TOLD}\nKind regards"


@pytest.mark.parametrize(("fact", "known", "line"), [
    (OPERATION, "", "The guests come on 14 March."),
    (OPERATION, "", "The heating is serviced in May."),
    (OPERATION, "", "Please bring your insurance card."),
    (OPERATION, "", "Main Street clinic, 12 Main Street"),
    (OPERATION, "", "21.03.2027, 9:00"),
    (ROOM, "The visit to the dentist is on 3 May", "Your appointment with the dentist is on 3 May at 10."),
    (ROOM, "The visit to the dentist is on 3 May", "Bring your insurance card to the dentist."),
    (RESULT, "", "Your next appointment is on 3 May."),
])  # fmt: skip
def test_the_rest_of_the_letter_is_told(fact, known, line):
    text = f"Dear Nora,\n{line}\nKind regards"
    assert told(text, fact, known=known) == text


def test_sentences_of_one_line_go_one_by_one():
    text = "The guests come on 14 March. You have an operation then! Bring your card; the operation is short. Regards"
    assert told(text, OPERATION) == f"The guests come on 14 March. {NOT_TOLD} Bring your card; {NOT_TOLD} Regards"


def test_two_in_a_row_leave_one_mark():
    assert told("Hello.\nYour operation:\n14 March at 9.\nBye.", OPERATION) == f"Hello.\n{NOT_TOLD}\nBye."


def test_a_number_ends_no_sentence():
    """In doubt both go: "14. March" is a day."""
    assert told("You are in room 12. Bring your card. Bye", ROOM) == f"{NOT_TOLD} Bye"


def test_a_quote_that_nothing_gives_away_goes_as_a_whole():
    """The statement says it in words of its own."""
    fact = Said("Nora is pregnant", "Congratulations! The heartbeat is strong")
    text = "Dear Nora,\nCongratulations! The heartbeat\nis strong. See you in May."
    assert told(text, fact, its_page=True) == f"Dear Nora,\n{NOT_TOLD} See you in May."


def test_where_the_quote_stands_no_more_the_page_is_not_given():
    assert told("Something else was read here", OPERATION, its_page=True) is None
    assert told("Something else was read here", OPERATION) == "Something else was read here"


def test_of_two_facts_each_is_left_out():
    text = "Your operation is on 14 March.\nThe dentist sees you in room 12.\nBye"
    assert told(text, OPERATION, ROOM) == f"{NOT_TOLD}\nBye"
    assert told(text) == text
