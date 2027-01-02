"""#1125: of a long page the run gets what stands at its beginning, and what the question is about."""

import time

from klepa_core.links.choose import GAP, chosen

MOST = 12_000


def page(*things, at=800, size=1600):
    """Lines that say nothing, with these in their midst."""
    found = [f"Filler words stand here, number {n} of them" for n in range(size)]
    found[at : at + len(things)] = things
    return found


def told(lines, question, most=MOST):
    found = chosen(lines, question, most)
    assert sum(map(len, found)) <= most
    kept = [line for line in found if line != GAP]
    there = iter(lines)
    assert all(line in there for line in kept)  # in the page's order
    return found


def test_a_short_page_is_given_whole():
    lines = ["a", "b", "c"]
    assert chosen(lines, "what is it?", MOST) == lines


def test_the_beginning_is_always_there():
    lines = page("The museum is closed on Mondays")
    found = told(lines, "is it closed on Mondays?")
    assert found[:60] == lines[:60]


def test_what_is_asked_is_found_far_down_with_what_stands_beside_it():
    lines = page("Opening hours", "Closed on Mondays", "Other days", "10:00 to 18:00")
    found = told(lines, "is it closed on Mondays?")
    at = found.index("Closed on Mondays")
    assert found[at - 1 : at + 3] == ["Opening hours", "Closed on Mondays", "Other days", "10:00 to 18:00"]
    assert GAP in found[:at]


def test_another_form_of_the_word():
    assert "The warranties last five years" in told(page("The warranties last five years"), "how long is the warranty?")


def test_the_line_with_the_most_of_the_question_comes_first():
    """A word that stands everywhere would fill the room."""
    lines = [f"A lamp of ours, number {n}, and words about it that go on and on" for n in range(1500)]
    lines[1400] = "The lamp has a warranty of five years"
    assert lines[1400] in told(lines, "what warranty has the lamp?")


def test_a_question_in_another_language_still_finds_prices_and_days():
    """The word for a price is another one there, its sign is not."""
    lines = page("Eintritt", "14,50 \u20ac", "Am 14. Februar 2027 geschlossen", "2027-03-05")
    found = told(lines, "how much is a ticket, and when is it closed?")
    assert {"Eintritt", "14,50 \u20ac", "Am 14. Februar 2027 geschlossen", "2027-03-05"} <= set(found)


def test_what_is_left_of_the_room_goes_to_the_page_from_its_top():
    lines = page("Closed on Mondays")
    found = told(lines, "is it closed on Mondays?")
    assert sum(map(len, found)) > MOST - 400  # a line costs one more than it has
    assert found.count(GAP) == 2  # before the line, and after it


def test_a_page_of_prices_alone_does_not_take_the_beginning():
    lines = ["A chair", *(f"{n},00 \u20ac" for n in range(1, 3000))]
    assert told(lines, "how much?")[0] == "A chair"


def test_a_long_page_is_chosen_from_in_time():
    lines = [" ".join(f"word{n}x{m}" for m in range(3)) for n in range(3000)]
    began = time.monotonic()
    told(lines, "which of these twelve words that were asked here stands on the page?")
    assert time.monotonic() - began < 1.0
