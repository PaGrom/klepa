"""#1073: a present is a surprise until it is given, so what its giver tells later of the same thing, where it is hidden
or when it comes, stays theirs too: until the birthday it is for, or for a time."""

from datetime import UTC, date, datetime, timedelta

import pytest

from helpers import MEMBER, OWNER
from klepa_core.host.tools import _next_after
from test_memory_tools import NOW, call, mem, turn  # noqa: F401  (mem is a fixture)
from test_own_words import RING, remember

CELLAR = {"statement": "The ring is in the cellar", "quote": "the ring is in the cellar"}
DAY = 86400


def said_ago(stand, days, key):
    at = (NOW - days * DAY, key)
    stand[0].conn.execute("UPDATE fact SET created_at = ? WHERE key = ?", at)
    stand[0].conn.execute(
        "UPDATE keeping_said SET at = ? WHERE keeping_id = (SELECT id FROM keeping WHERE fact_key = ?)", at
    )


@pytest.fixture
def home(mem):  # noqa: F811
    mem[0].names.update({"owner": "Nora", "member": "Felix"})
    return mem


def given(stand, days=0, words="I am giving Felix a ring", fact=RING):
    """Nora told of the present so many days ago."""
    key = remember(stand, fact, words)["fact"][5:]
    said_ago(stand, days, key)
    return key


def then(stand, fact=CELLAR, chat=OWNER, words=None, **more):
    turn(stand, chat, "run-2", words or fact["quote"], 20)
    return call(stand, "remember", fact | more, run_id="run-2")


def birthday(stand, days, about="Felix", chat=OWNER, year="-"):
    """The family knows a birthday, so many days from now."""
    on = (datetime.fromtimestamp(NOW, UTC) + timedelta(days=days)).strftime(
        "%d %B" + ("" if year == "-" else f" {year}")
    )
    value = (datetime.fromtimestamp(NOW, UTC) + timedelta(days=days)).strftime(f"{year}-%m-%d")
    fact = {"statement": f"The birthday of {about} is on {on}", "quote": f"birthday is on {on}", "about": about,
            "field": "date", "what": "birthday", "value": value, "repeat": "yearly"}  # fmt: skip
    turn(stand, chat, "run-b", fact["quote"], 15)
    assert call(stand, "remember", fact, run_id="run-b")["space"] == "shared"


def test_where_it_is_hidden_is_kept_too(home):
    given(home)
    done = then(home)
    assert done["space"] == "personal"
    assert "as it tells of a present" in done["say"]  # said, with the way to share it


@pytest.mark.parametrize(("days", "space"), [(59, "personal"), (61, "shared")])
def test_with_no_birthday_known_it_ends_by_itself(home, days, space):
    """A bicycle once given is no secret for years."""
    given(home, days)
    assert then(home)["space"] == space


FOR_IT = "I am giving Felix a ring for his birthday"


@pytest.mark.parametrize(
    ("told", "ahead", "space"),
    [
        (100, 5, "personal"),
        (100, 0, "personal"),
        (100, -1, "shared"),
        (10, -1, "shared"),
        (1, -1, "shared"),
        (200, 100, "personal"),
    ],
)
@pytest.mark.parametrize("year", ["-", "1990"])
def test_for_a_birthday_it_ends_when_that_is_over(home, told, ahead, space, year):
    birthday(home, ahead, year=year)
    given(home, told, FOR_IT)
    assert then(home)["space"] == space


def test_the_birthday_of_whom_it_is_for(home):
    birthday(home, 90, about="Otto")
    given(home, 61, FOR_IT)
    assert then(home)["space"] == "shared"


def test_a_birthday_they_told_of_themselves(home):
    birthday(home, 5, about="me", chat=MEMBER)
    given(home, 61, FOR_IT)
    assert then(home)["space"] == "personal"


def test_not_the_birthday_another_member_told_of_themselves(home):
    home[0].names["olga"] = "Olga"
    birthday(home, 5, about="me", chat=MEMBER)
    olgas = {"statement": "Nora is giving Olga a ring", "quote": "I am giving Olga a ring"}
    given(home, 61, "I am giving Olga a ring for her birthday", olgas)
    assert then(home)["space"] == "shared"


def test_not_the_birthday_they_told_of_another(home):
    home[0].names["olga"] = "Olga"
    birthday(home, 5, about="Olga", chat=MEMBER)
    given(home, 61, FOR_IT)
    assert then(home)["space"] == "shared"


def test_for_somebody_not_named_any_birthday_may_be_theirs(home):
    birthday(home, 5)
    his = {"statement": "Nora is giving her husband a ring", "quote": "I am giving my husband a ring"}
    given(home, 61, "I am giving my husband a ring for his birthday", his)
    assert then(home)["space"] == "personal"


@pytest.mark.parametrize(("year", "on"), [(2027, date(2027, 2, 28)), (2028, date(2028, 2, 29))])
def test_a_birthday_on_the_29th_of_february(year, on):
    assert _next_after(date(year, 1, 5), "--02-29") == on


@pytest.mark.parametrize("value", ["5 May", "May", "5.5.", "2028-05", "05-05", "2028", "05/05/1990"])
def test_a_birthday_that_is_no_day_breaks_nothing(home, value):
    """A corrected one keeps that it comes every year, whatever its new value is."""
    birthday(home, 40)
    home[0].conn.execute("UPDATE fact SET field_value = ? WHERE space_id = 'shared'", (value,))
    given(home, 5, FOR_IT)
    assert then(home)["space"] == "personal"


def test_a_corrected_birthday_told_as_it_was_said(home):
    birthday(home, 40)
    given(home, 5, FOR_IT)
    words = "no, my birthday is 5 May"
    turn(home, MEMBER, "run-c", words, 16)
    fact = {"statement": "Felix's birthday is 5 May", "quote": words, "about": "Felix", "field": "date",
            "what": "birthday", "value": "5 May"}  # fmt: skip
    call(home, "remember", fact, run_id="run-c")
    assert then(home)["space"] == "personal"


def test_a_birthday_of_somebody_else_ends_nothing(home):
    """A son who is no member: Felix's birthday was yesterday, and the ring is for another."""
    birthday(home, -1)
    sons = {"statement": "Nora is giving her son a ring", "quote": "I am giving my son a ring"}
    given(home, 2, "I am giving my son a ring for his birthday", sons)
    assert then(home)["space"] == "personal"


@pytest.mark.parametrize(("ago", "space"), [(59, "personal"), (61, "shared")])
def test_told_a_few_days_late_it_is_not_held_for_a_year(home, ago, space):
    birthday(home, -ago - 3)
    given(home, ago, FOR_IT)
    assert then(home)["space"] == space


def test_a_birthday_filed_under_another_name(home):
    birthday(home, 5)
    home[0].conn.execute("UPDATE entity SET name = 'birthday'")
    given(home, 61, FOR_IT)
    assert then(home)["space"] == "personal"


@pytest.mark.parametrize(("known", "space"), [("bike", "shared"), ("car", "personal"), ("bike's colour", "personal")])
def test_a_place_the_family_has_is_corrected_for_the_family(home, known, space):
    """And that they know where the car is, or something else of the bike, says nothing of its place."""
    place = {"about": "bike", "field": "other", "what": "storage location"}
    old = {"statement": f"The {known} is in the garage", "quote": f"the {known} is in the garage", "value": "garage"}
    turn(home, OWNER, "run-0", old["quote"], 9)
    call(home, "remember", place | old | {"about": known}, run_id="run-0")
    if known == "bike's colour":
        home[0].conn.execute("UPDATE entity SET name = 'bike'")
        home[0].conn.execute("UPDATE fact SET field_kind = 'other:colour'")
    bike = {"statement": "Nora is giving Felix a bike", "quote": "I am giving Felix a bike"}
    given(home, 1, "I am giving Felix a bike", bike)
    new = {"statement": "The bike is in the cellar", "quote": "the bike is in the cellar", "value": "cellar"}
    assert then(home, place | new)["space"] == space


def test_a_ring_of_their_own_is_no_present(home):
    given(home)
    own = {"statement": "Nora's ring is in the cellar", "quote": "my ring is in the cellar"}
    assert then(home, own)["space"] == "shared"


def test_what_else_is_told_of_the_thing_is_the_familys(home):
    given(home)
    price = {"statement": "The ring is made of gold", "quote": "the ring is made of gold"}
    assert then(home, price)["space"] == "shared"


def test_a_birthday_nobody_told_the_family_of(home):
    given(home, 59, FOR_IT)
    assert then(home)["space"] == "personal"


def test_no_other_thing_is_held(home):
    given(home)
    tyres = {"statement": "The winter tyres are in the cellar", "quote": "the winter tyres are in the cellar"}
    assert then(home, tyres)["space"] == "shared"


def test_nor_what_somebody_else_tells(home):
    given(home)
    assert then(home, chat=MEMBER)["space"] == "shared"


def test_nor_once_they_opened_or_forgot_the_present(home):
    key = given(home)
    call(home, "forget", {"item": f"fact:{key}"})
    assert then(home)["space"] == "shared"


def test_what_only_the_caution_kept_is_no_present(home):
    key = given(home)
    home[0].conn.execute("UPDATE fact SET by_core = 1 WHERE key = ?", (key,))
    home[0].conn.execute("DELETE FROM keeping_said")
    home[0].conn.execute("DELETE FROM keeping")
    assert then(home)["space"] == "shared"


def test_their_word_opens_the_place(home):
    given(home)
    done = then(home, words="For everyone: the ring is in the cellar", for_everyone=True)
    assert done["space"] == "shared"


def test_a_secret_that_is_no_present_holds_nothing_back(home):
    """That is the caution's, and only after they were given something of their own (#1034)."""
    turn(home, OWNER, "run-1", "Only for me: my ring cost 300", 10)
    call(home, "remember", {"statement": "Nora's ring cost 300", "quote": "my ring cost 300", "private": True})
    assert then(home)["space"] == "shared"


@pytest.mark.parametrize(("since", "space"), [(1, "personal"), (61, "shared")])
def test_told_of_the_present_twice_the_first_words_still_name_it(home, since, space):
    """#1090: the second message is written down with the fact, and says less than the first."""
    key = given(home, 5)
    turn(home, OWNER, "run-1b", "what I give Felix is a secret, only for me", 12)
    again = {"statement": RING["statement"], "quote": "what I give Felix is a secret", "private": True}
    assert call(home, "remember", RING | again, run_id="run-1b")["fact"] == f"fact:{key}"
    said_ago(home, since, key)
    assert then(home)["space"] == space


def test_a_corrected_present_holds_the_new_thing_only(home):
    key = given(home)
    home[0].conn.execute("UPDATE fact SET statement = 'Nora is giving Felix a watch', "
                         "quote = 'I am giving Felix a watch' WHERE key = ?", (key,))  # fmt: skip
    row = dict(home[0].conn.execute("SELECT * FROM fact WHERE key = ?", (key,)).fetchone())
    row |= {"version": 0, "superseded_by": row.pop("id"), "statement": RING["statement"], "quote": RING["quote"]}
    home[0].conn.execute(
        f"INSERT INTO fact({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values())
    )
    assert then(home)["space"] == "shared"
