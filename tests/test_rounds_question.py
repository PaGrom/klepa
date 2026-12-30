"""What a question of a round may say on its way out (#638)."""

import pytest

from klepa_core.rounds.question import REASONS, reason, refused

PEOPLE = ["Tom", "Nora Lindt", "Aunt Olga"]


@pytest.mark.parametrize(
    "text",
    [
        "science museum Leipzig opening hours January",
        "24/7 pharmacy Leipzig",
        "ferry Friday evening delays",
        "opening hours 10:00 to 18:00 zoo",
        "Leipzig tram strike 2027",
        "street food market Leipzig January 2027",
        "top 10 museums for children",
        "birthday present ideas for grown-ups",
        "tomato soup",
        "python 3.13 release",
        "best route 66 stops",
        "visa on arrival May 2027",
    ],
)
def test_a_question_that_may_leave(text):
    assert refused(text, PEOPLE) is None


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("museum open 14 January", "date"),
        ("museum open on the 14th of January", "date"),
        ("museum open January 14th", "date"),
        ("museum open Jan. 14, 2027", "date"),
        ("museum open 14.01.2027", "date"),
        ("museum open 14.1.", "date"),
        ("museum open 1/14", "date"),
        ("museum open 2027-01-14", "date"),
        ("ferry 14-01-2027", "date"),
        ("present for Nora", "name"),
        ("Nora's school trip", "name"),
        ("LINDT chocolate", "name"),
        ("Olga hotel", "name"),
        ("aunt birthday present ideas", "name"),
        ("hotel under 120 euros", "sum"),
        ("hotel \u20ac120", "sum"),
        ("invoice 45.50 what is it", "sum"),
        ("parking near Hauptstra\u00dfe 12", "street"),
        ("parking near Karl Marx Str. 12a", "street"),
        ("parking near Baker Street 221b", "street"),
        ("parking 12 Green Lane", "street"),
        ("parking ulica Knez Mihailova 5", "street"),
        ("", "empty"),
        ("a" * 201, "long"),
        ("call 0341 5551234", "digits"),
        ("mail tom@example.org", "email"),
        ("present for member2", "stand_in"),
        (None, "empty"),
    ],
)
def test_a_question_that_may_not(text, why):
    assert refused(text, PEOPLE) == why
    assert reason(why)


def test_a_field_of_its_own_may_be_a_day_and_nothing_else():
    assert refused("2027-01-14", PEOPLE, field=True) is None
    assert refused("on 2027-01-14", PEOPLE, field=True) == "date"
    assert refused("2027-01-14", PEOPLE) == "date"


def test_what_hides_a_letter_or_a_digit_hides_nothing():
    assert refused("present for No\u200bra", PEOPLE) == "name"
    assert refused("open \uff11\uff14 January", PEOPLE) == "date"


HOME = ["Zmaj Jovina 4, stan 12, 21000 Novi Sad"]


@pytest.mark.parametrize("text", ["parking Zmaj Jovina 4", "taxi jovine 4 station"])
def test_an_address_the_family_has_is_known_without_the_word_street(text):
    assert refused(text, PEOPLE) is None
    assert refused(text, PEOPLE, HOME) == "street"


@pytest.mark.parametrize(
    "text",
    [
        "parking Novi Sad",
        "concert Novi Sad January 2027",
        "parking Zmaj Jovina",
        "bus 4 Novi Sad timetable",
        "tram 12 Novi Sad",
        "weather Novi Sad 12 days",
        "21000 Novi Sad post office",
    ],
)
def test_a_word_or_the_number_of_it_alone_is_no_address(text):
    assert refused(text, PEOPLE, HOME) is None


@pytest.mark.parametrize(
    ("home", "text"),
    [
        ("21000 Novi Sad, Jovina 4", "parking Jovina 4"),
        ("Jovina, 4", "parking Jovina 4"),
        ("Novi Sad Zmaj Jovina 4", "parking Jovina 4"),
        ("12a Fernhill, Dover", "taxi Fernhill 12"),
        ("Jovina 4/12", "parking 4 Jovina"),
    ],
)
def test_the_house_is_found_however_the_address_is_written(home, text):
    assert refused(text, PEOPLE, [home]) == "street"


def test_the_town_before_a_street_of_one_word_is_no_part_of_it():
    home = ["21000 Novi Sad, Bulevar Kestenova 12/3"]
    assert refused("bus 12 Novi Sad", PEOPLE, home) is None
    assert refused("parking Kestenova 12", PEOPLE, home) == "street"


def test_each_reason_says_what_to_do_instead():
    assert all("Ask" in text for text in REASONS.values())
