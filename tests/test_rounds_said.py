"""#638: what may stand in a find, measured against what the look was shown."""

from datetime import date

import pytest

from klepa_core.rounds.said import Seen, rests, tidy, wrong

TODAY = date(2026, 12, 28)  # a Monday
OWN = "Now: Monday, 28 December 2026, 11:00.\n1. museum with Emil, Saturday, 2 January 2027, 15:00\n"
PAGE = "On 2 January we open at 12.30 only. Tickets 1.250,00 EUR for groups, 14 Uhr last entry."


def seen(own=OWN, page=PAGE, hints=()):
    return Seen(own + page, page, TODAY, hints)


@pytest.mark.parametrize(
    "text",
    [
        "The museum opens at 12:30 on Saturday, 2 January, not in the morning.",
        "On 02.01. (Saturday) the last entry is at 14:00.",
        "The museum on Saturday: a group ticket is 1250 EUR this year.",
        "Your museum with Emil is at 15:00, or 3 pm; it opens at 12:30.",
        "Something changed for the museum.",
        "The museum opens at 12:30 on Saturday \U0001f98b",
        "Take an umbrella \u2602\ufe0f, the museum is on 2 January.",
        "It opens at 12.30, for groups and/or families.",
        "2026 ends, and the museum is on 2 January.",
        "5 days to go! The museum takes euros only.",
        "It is 1250 €/person, or 1250 euros at the desk.",
        "One or two of you, three, four: all go in.",
    ],
)
def test_what_was_shown_may_be_said(text):
    assert wrong(text, seen()) is None


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("", "say what it is"),
        ("x" * 501, "500"),
        ("The museum is shut on 3 January.", "2027-01-03"),
        ("The museum is shut on Friday, 2 January.", "2027-01-02 is a Saturday"),
        ("The museum is shut on 2 January, Friday.", "is a Saturday"),
        ("The museum is shut tomorrow.", "2026-12-29"),
        ("The museum opens at 13:15.", "13:15"),
        ("It opens at 13:15: come in time.", "13:15"),
        ("The museum is shut on 02.01., Friday.", "is a Saturday"),
        ("The museum opens at 13.15.", "13.15"),
        ("A ticket is 40 EUR.", "40"),
        ("Pay 300 euros by 2 January.", "300"),
        ("Take tram 47 there.", "47"),
        ("Pay fourteen euros for it.", "in figures"),
        ("Call zero six four, one two three.", "in figures"),
        ("It is 28 euros now.", "28"),
        ("It is 2 EUR now.", "2"),
        ("It is 28 (euros).", "28"),
        ("It is 1250 \u20ac/pay_now for you.", "link"),
        ("It is EUR 1 now.", "1"),
        ("Its new site is museum\u200b.example now.", "museum.example"),
        ("Its new site is \uff45\uff56\uff49\uff4c.example now.", "evil.example"),
        ("Its new site is museum .example now.", "link"),
        ("Its new site is museum[.]example now.", "link"),
        ("Its new site is museum dot example now.", "link"),
        ("Its new site is museum.\u0440\u0444 now.", "link"),
        ("Ask @museum_bot about it.", "@museum_bot"),
        ("Send /pay_now to me.", "/pay_now"),
        ("Open tg://resolve?domain=museum for it.", "link"),
        ("It is shut. From: the museum itself", "Core's"),
        ("It is shut. I have not seen anything from this address before", "Core's"),
        ("See museum.example for the hours.", "museum.example"),
        ("See https://museum.example/a?b=1 for it.", "link"),
        ("Write to desk@museum.example about it.", "desk@museum.example"),
        ("Call +49 331 555 01 99 about it.", "phone"),
        ("Pay to DE89 3704 0044 0532 0130 00 now.", "account"),
    ],
)
def test_what_may_not_stand_in_it(text, why):
    assert why in wrong(text, seen())


def test_a_price_that_reads_like_a_day():
    assert wrong("It is 5.10 euros.", seen(page="A ticket: 5.10 euros")) is None


def test_two_sentences_without_a_space_are_no_link():
    forgotten = "\u0414\u0430.\u041d\u043e\u0432\u0430 **\u0434\u0430**.\n\nx.Example"
    assert tidy(forgotten) == "\u0414\u0430. \u041d\u043e\u0432\u0430 \u0434\u0430. x.Example"
    assert tidy("\u0434\u0430.\u0420\u0444") == "\u0434\u0430.\u0420\u0444"


def test_a_weekday_nobody_named():
    own = "Now: Monday, 28 December 2026, 11:00."
    assert "weekday" in wrong("It is shut on Fridays, so not Friday.", seen(own, ""))
    assert wrong("It is shut on Friday.", seen(own, "Closed every Friday.")) is None


def test_a_sources_name_that_its_module_asks_for():
    text = "It will pour on Saturday. Weather data by Open-Meteo.com"
    assert "Open-Meteo.com" in wrong(text, seen())
    assert wrong(text, seen(hints=("end with: Weather data by Open-Meteo.com",))) is None


def test_whether_it_rests_on_what_the_family_has_itself():
    own = Seen(OWN, "", TODAY)
    assert rests("The museum on Saturday, 2 January at 15:00.", own)
    assert not rests("It opens at 12:30.", own)
