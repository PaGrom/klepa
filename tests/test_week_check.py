"""#1209: what the text of a week's or month's summary must say, and what it must not. The languages' own forms are in
`test_languages.py`."""

import time
from datetime import date

import pytest

from klepa_core.week_check import has_trace, most_chars, says_day, strange_times, strange_words, times_in

MONDAY, TUESDAY = date(2026, 12, 28), date(2026, 12, 29)


def says(text, day=TUESDAY, *, month=False, today=MONDAY):
    return says_day(text, day, month=month, today=today)


@pytest.mark.parametrize("text", [
    "The dentist is on Tuesday.", "Tue: dentist", "dentist, 29 December", "dentist on the 29th of December",
    "December 29: dentist", "dentist 29.12", "dentist 29.12.2026", "dentist 2026-12-29", "Tuesday's dentist",
    "from Monday to Wednesday the plumber is here", "plumber Mon-Wed", "guests 28\u201330 December",
    "guests from 28 to 30 December", "guests 28, 29 and 30 December", "rent and gas on 29 and 30 December",
    "December 28-30: guests", "guests 28 December \u2013 2 January", "guests 28.12\u201302.01", "tomorrow the dentist",
])  # fmt: skip
def test_a_text_that_says_the_day(text):
    assert says(text)


@pytest.mark.parametrize("text", [
    "on Thursday", "on Monday and Wednesday", "on Monday, on Wednesday", "on 29 January", "29 December 2025",
    "28 and 30 December", "the 29th", "today", "129 December boxes", "room 29", "",
    "from Wednesday to Friday", "30\u201331 December",
])  # fmt: skip
def test_a_text_that_does_not(text):
    assert not says(text)


@pytest.mark.parametrize(("text", "found"), [
    ("The week from 28 December to 3 January is light. Pay the internet.", False),
    ("Guests from Monday to Sunday. Pay the internet.", False),
    ("guests 27 December \u2013 5 January, internet", False),
    ("guests 28\u201331 December, internet", False),
    ("Guests from Monday to Sunday, the internet by Tuesday.", True), ("guests 28.12\u201303.01, internet 29.12", True),
    ("the internet and the rent on 28, 29 and 30 December", True), ("on Monday, Tuesday, Wednesday", True),
    ("pay it from Monday to Wednesday", True), ("pay it 28\u201330 December", True), ("pay it tomorrow", True),
])  # fmt: skip
def test_a_long_span_says_no_bill_s_day(text, found):
    """That guests stay all week does not say when the internet is due; for a trip its own span does."""
    assert says_day(text, TUESDAY, month=False, today=MONDAY, alone=True) is found


def test_nor_do_the_ends_of_a_long_span():
    text = "The week from 28 December to 3 January is light, guests from Monday to Sunday."
    assert not says_day(text, MONDAY, month=False, today=TUESDAY, alone=True)
    assert says_day(text, MONDAY, month=False, today=TUESDAY)


def test_today_and_tomorrow_are_as_of_the_day_it_is_for():
    assert says("today the dentist", today=TUESDAY)
    assert not says("tomorrow the dentist", today=TUESDAY)


@pytest.mark.parametrize(("text", "found"), [
    ("dentist on 14 January", True), ("dentist 14.01", True), ("guests 13\u201315 January", True),
    ("dentist on the 14th", True), ("dentist on the 13th", False), ("the 114th dentist", False), ("room 14", False),
    ("a 14-day trial", False),
    ("dentist on Thursday", False), ("dentist today", False), ("guests from Monday to Friday", False),
])  # fmt: skip
def test_in_a_month_only_a_date_says_the_day(text, found):
    assert says(text, date(2027, 1, 14), month=True, today=date(2027, 1, 14)) is found


@pytest.mark.parametrize(("text", "thing", "found"), [
    ("Olga still has no appointment with the dentist", "book Olga's dentist", True),
    ("two dentists wait", "dentist", True),
    ("take care and call somebody", "take the cat to the vet", False),
    ("somebody has to call back", "call back", True),
    ("a light week", "call back", False),
    ("a light week", "17", True),  # nothing in it to look for
])  # fmt: skip
def test_a_trace_of_a_thing(text, thing, found):
    assert has_trace(text, thing) is found


@pytest.mark.parametrize(("text", "found"), [
    ("at 9:15 and 18:00", {"09:15", "18:00"}), ("at 6 pm", {"18:00"}), ("at 6:30pm, 12 am", {"18:30", "00:00"}),
    ("on 18.01, room 9, score 3:1", set()), ("25:10", set()), ("in 10:20:30", set()),
    ("from 17:00: the hall is full at 7:00:", {"17:00", "07:00"}),
])  # fmt: skip
def test_the_times_in_a_text(text, found):
    assert times_in(text) == found


def test_a_time_that_no_listed_thing_has_is_strange():
    assert strange_times("dentist at 9:15, gym at 18:00", {"09:15"}) == ["18:00"]
    assert strange_times("gym at 6:30", {"18:30"}) == []
    assert strange_times("gym at 6:30 am", {"18:30"}) == ["06:30"]
    assert strange_times("gym at 18:00: bring shoes", {"09:15"}) == ["18:00"]


@pytest.mark.parametrize(("text", "found"), [
    ("see bit.ly/x1", ["bit.ly/x1"]), ("https://example.org/pay now", ["https://example.org/pay"]),
    ("write to pay@example.org", ["pay@example.org"]), ("call +43 660 123 45 67", ["43 660 123 45 67"]),
    ("pay 12 500 now", ["12 500"]), ("code 123456", ["123456"]), ("code 12-34-56", ["12-34-56"]),
    ("in 2026, on 31.12.2026, 2026\u20132027, 14:00\u201318:00, 2026-12-31, 28, 29 and 30 December", []),
    ("a light week. Enjoy it", []), ("room 1204", []),
])  # fmt: skip
def test_a_link_or_a_long_number_that_no_listed_thing_has_is_strange(text, found):
    assert strange_words(text, []) == found


@pytest.mark.parametrize("text", ["a." * 1500, "1, " * 1000, "1 " * 1500, "x@" * 1500, "Mon-" * 700])
def test_an_odd_text_is_read_at_once(text):
    before = time.monotonic()
    says(text), strange_words(text, []), strange_times(text, [])
    assert time.monotonic() - before < 2


def test_what_a_listed_thing_says_may_be_said():
    listed = ["pay 12500 by example.org", "call 0660-1234567"]
    assert strange_words("pay 12 500 on example.org, call 0660 123 45 67", listed) == []


@pytest.mark.parametrize(("month", "musts", "most"), [(False, 0, 700), (False, 5, 700), (False, 7, 860),
                                                      (True, 5, 1200), (True, 6, 1280)])  # fmt: skip
def test_the_length(month, musts, most):
    assert most_chars(month, musts) == most
