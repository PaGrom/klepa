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


YEARLY = Said("Nora has surgery on 14 March", "Come to surgery on 14 March", "date:surgery", "--03-14")


@pytest.mark.parametrize(
    "line", ["on 14 March at 9:00", "14 March, 9:00.", "14.03.2027, 9:00", "14.03.27", "2027-03-14"]
)
def test_a_day_without_a_year_is_a_day_too(line):
    assert told(f"Hello.\nCome to surgery\n{line}\nBye.", YEARLY) == f"Hello.\n{NOT_TOLD}\nBye."
    assert told("On 21 March, 9:00", YEARLY) == "On 21 March, 9:00"


@pytest.mark.parametrize("text", [
    "Your opera-\ntion is on 14 March", "Your opera\u00adtion is on 14 March", "Your operation\nis on 14 March",
    "YOUR OPERATION, is on 14 March",
])  # fmt: skip
def test_the_quote_is_found_however_the_page_writes_it(text):
    """As `remember` takes it."""
    fact = Said("Nora will be operated", "Your operation is on 14 March")
    assert told(f"Hello.\n{text}\nBye.", fact, its_page=True) == f"Hello.\n{NOT_TOLD}\nBye."


def test_a_ligature_is_its_letters():
    fact = Said("Nora leaves her work", "You leave the office")
    page = "Hello.\nYou leave the o\ufb03ce\nBye. \u00c4\u00df"
    assert told(page, fact, its_page=True) == f"Hello.\n{NOT_TOLD}\nBye. \u00c4\u00df"


def test_what_is_left_of_the_quote_goes_with_it():
    fact = Said("Nora has an operation", "Your operation is on 14 March")
    assert told("Hello.\nYour operation is on\n14 March\nBye.", fact, its_page=True) == f"Hello.\n{NOT_TOLD}\nBye."


def test_another_sentence_of_the_quote_stays_when_the_family_knows_it():
    fact = Said("Nora has an operation", "The guests come on 14 March. Your operation is\non 14 March")
    page = "The guests come on 14 March. Your operation is\non 14 March\nBye."
    known = "The guests come on 14 March"
    assert told(page, fact, known=known, its_page=True) == f"The guests come on 14 March. {NOT_TOLD}\nBye."
    assert told(page, fact, its_page=True) == f"{NOT_TOLD}\nBye."


def test_the_kept_sentence_goes_though_its_statement_names_only_the_other_one():
    fact = Said("Nora wird im Euromedic operiert", "Euromedic is open till five. Your surgery is near")
    assert "surgery" not in told("Euromedic is open till five. Your surgery is near. Bye", fact, its_page=True)


def test_a_statement_in_another_language_leaves_none_of_the_quote():
    fact = Said("Nora wird operiert", "Your operation is near. Bring the blue form")
    page = "Your operation is near. Bring the blue form. Lunch is at noon."
    assert told(page, fact, its_page=True) == f"{NOT_TOLD} Lunch is at noon."
    assert told("Forms are blue.\nLunch is at noon.", fact) == f"{NOT_TOLD}\nLunch is at noon."


def test_a_page_with_nothing_to_leave_out_stays_as_it_is_written():
    assert told("The hea-\nting is ser\u00adviced", OPERATION) == "The hea-\nting is ser\u00adviced"


@pytest.mark.parametrize(("quote", "text", "left"), [
    ("4.3.", "The guests come on 14.3. at noon. You come in on 4.3. at nine.",
     f"The guests come on 14.3. at noon. {NOT_TOLD}"),
    ("4.3", "The table is 4.35 wide. Be here on 4.3 at nine.", f"The table is 4.35 wide. {NOT_TOLD}"),
    ("9:00", "Open from 19:00 daily. Be here 9:00 sharp.", f"Open from 19:00 daily. {NOT_TOLD}"),
    ("on 4.3.", "The bill came on 4.3. by post. Lunch is at noon. Please be here on 4.3. at nine.",
     f"{NOT_TOLD} Lunch is at noon. {NOT_TOLD}"),
    ("pera", "Lunch is at noon. The operation is near.", f"Lunch is at noon. {NOT_TOLD}"),  # `quoted_in` takes it
])  # fmt: skip
def test_the_quote_goes_wherever_it_stands_and_not_inside_another_number(quote, text, left):
    assert told(text, Said("Nora wird operiert", quote), its_page=True) == left
