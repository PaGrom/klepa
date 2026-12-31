"""#638: which town holds for a question: that of the day it is about, by the tickets and by what they told Klepa."""

import re
from datetime import date

import pytest

from klepa_core.host.tools import ToolRefused
from klepa_core.rounds.near import near
from klepa_core.rounds.places import AHEAD_DAYS
from klepa_core.rounds.question import named_in
from klepa_core.rounds.towns import MOST_AWAY, Place, Source, Where, is_town, read
from rounds_home import TODAY, at
from rounds_looking import looking as looking  # the fixture
from test_rounds_clean import answers, asks

MUSEUM = "visit the tile museum"
HOURS = (
    '{"results": [{"url": "https://museum.example/", "description": "The tile museum opens at 12:00 on 2 January"}]}'
)


@pytest.fixture
def home(looking):
    keep, looking.now[0] = looking.now[0], at("2026-12-01 09:00")
    looking.days.begin()  # their days have counted for weeks
    looking.now[0] = keep
    return looking


def told(home, person="owner"):
    """What Core knows of where they are, in short."""
    where = home.pictures.places.where(person)
    return where.home, [(one.town, one.since.isoformat()[5:], one.until.isoformat()[5:]) for one in where.away]


def unclear(home, person="owner"):
    return [(first.isoformat()[5:], last.isoformat()[5:]) for first, last in home.pictures.places.where(person).unclear]


def lines(shown):
    return [line for line in shown.splitlines() if line[:1].isdigit()]


def ticket(home):
    paper = home.paper("ticket")
    return [
        home.fact(
            f"Flight from {way} for Tom",
            f"Flight from {way}, {day}",
            paper=paper,
            kind=f"date:{kind}",
            value=day,
            external=True,
        )
        for way, kind, day in (
            ("Berlin to Lisbon", "departure", "2027-01-14"),
            ("Lisbon to Berlin", "return", "2027-01-18"),
        )
    ]


async def town_of(home, plan, day, person="owner", **more):
    """The town that the step which writes the questions is given for this matter."""
    item = home.plan(plan, day, person, **more)
    home.launched.clear()
    await home.begin(person)
    home.marks.set(home.round)
    number = home.look.box.number(home.round, f"item:{item}")
    waits, message = await asks(home, {"about": number, "tool": "web_search"})
    text = home.launched[-1][1]
    await answers(home, message, "-")
    with pytest.raises(ToolRefused):
        await waits
    home.clean.on_end(message, ok=True)
    home.now[0] += 60
    await home.clean.clean()
    await home.end()
    found = [line for line in text.splitlines() if line.startswith("Town: ")]
    return found[0].removeprefix("Town: ") if found else None


# ---- the four dialogues ----------------------------------------------------------------------------------------------
async def test_a_trip_by_ticket(home):
    ticket(home)
    shown = await home.placed("away: Lisbon, 2027-01-14 to 2027-01-18 (1, 2)")
    assert lines(shown) == [
        "1. (from a paper, 2027-01-14) Flight from Berlin to Lisbon for Tom",
        "2. (from a paper, 2027-01-18) Flight from Lisbon to Berlin for Tom",
    ]
    assert "The person: Tom. Others of the family: Nora." in shown
    assert told(home) == ("Potsdam", [("Lisbon", "01-14", "01-18")])
    assert await town_of(home, MUSEUM, "2027-01-16") == "Lisbon, where they are then; Potsdam for what is at their " \
        "home meanwhile"  # fmt: skip
    assert await town_of(home, "the plumber comes", "2027-01-12") == "Potsdam"
    assert await town_of(home, "concert in the park", "2027-01-19") == "Potsdam"


def guests(home, *more, fly=True):
    """A ticket whose days say nothing of who flies, as papers are read (#1253); `more`: what else stands in it."""
    paper = home.paper("guests")
    if fly:
        home.fact("Flight ZZ 402 leaves Potsdam at 18:40", "Flight ZZ 402 leaves Potsdam, 2027-01-03, 18:40",
                  paper=paper, kind="date:departure", value="2027-01-03", external=True)  # fmt: skip
        home.fact("Flight ZZ 402 arrives in Vienna at 19:55", "Flight ZZ 402 arrives in Vienna, 2027-01-03, 19:55",
                  paper=paper, kind="date:arrival", value="2027-01-03", external=True)  # fmt: skip
    return [home.fact(one, paper=paper, external=True, **kind) for one, kind in more]


def beside(shown):
    """What else the papers of these lines say."""
    return [line for line in shown.splitlines() if line.startswith("Line")]


async def test_a_paper_tells_whose_it_is_beside_its_lines(home):
    guests(
        home,
        ("Passenger: MIRA TESTOVA", {}),
        ("Passenger: OLEG TESTOV", {"kind": "name:passenger", "value": "OLEG TESTOV"}),
        ("EVA TESTOVA has the ticket 7844895907213", {"kind": "number:ticket", "value": "7844895907213"}),
        ("Infant: ANNA TESTOVA", {"kind": "other:infant", "value": "ANNA TESTOVA"}),
    )
    home.fact("Renew the parking card by 2027-01-05", paper=home.paper("parking"), kind="date:due", value="2027-01-05",
              external=True)  # fmt: skip
    shown = await home.placed("-")
    assert [line[:2] for line in lines(shown)] == ["1.", "2.", "3."]
    assert beside(shown) == [
        'Lines 1, 2 are of one paper, which also says: "Passenger: OLEG TESTOV"; "Passenger: MIRA TESTOVA"; '
        '"Infant: ANNA TESTOVA"; "EVA TESTOVA has the ticket \u2026"',
        "Line 3 is of a paper, which says no more",
    ]
    assert "7844895907213" not in shown
    assert told(home) == ("Potsdam", [])


async def test_a_number_is_cut_and_the_name_beside_it_stays(home):
    """However many other facts a ticket has, its numbers keep places of their own."""
    guests(
        home,
        *((f"Rule {word} of the airline", {}) for word in ("one", "two", "three", "four", "five", "six", "seven")),
        ("TESTOVA/MIRA:0012345678 economy", {"kind": "number:ticket", "value": "0012345678"}),
        ("OLEG TESTOV pays from DE89 3704 0044 0532 0130 00", {"kind": "number:account", "value": "DE89"}),
        ("The booking of EVA is TST4G1", {"kind": "id:booking", "value": "TST4G1"}),
    )
    [said] = beside(await home.placed("-"))
    assert "Rule six" in said
    assert "Rule seven" not in said
    assert '"TESTOVA/MIRA:\u2026 economy"' in said
    assert '"The booking of EVA is \u2026"' in said
    assert "OLEG TESTOV pays from" in said
    assert not re.search(r"\d{4}", said)


async def test_a_plan_made_of_a_paper_tells_it_too(home):
    [key] = guests(home, ("Passenger: MIRA TESTOVA", {}), fly=False)
    home.conn.execute(
        "UPDATE item SET source = 'document', fact_key = ? WHERE id = ?", (key, home.plan("Vienna", "2027-01-03"))
    )
    shown = await home.placed("-")
    assert beside(shown) == ['Line 1 is of a paper, which also says: "Passenger: MIRA TESTOVA"']


async def test_whose_a_paper_is_goes_by_the_rules_of_its_lines(home):
    """What was forgotten, or is kept since, is not said, and what was read with it counts no more."""
    mira, oleg = guests(home, ("Passenger: MIRA TESTOVA", {}), ("Beside her sits OLEG TESTOV", {}))
    await home.placed("away: Vienna, 2027-01-03 (1, 2)")
    assert told(home)[1]
    home.forget(mira)
    assert told(home) == (None, [])  # not as it was read
    assert beside(await home.placed("-")) == [
        'Lines 1, 2 are of one paper, which also says: "Beside her sits OLEG TESTOV"'
    ]
    home.keep(oleg)
    home.plan(MUSEUM, "2027-01-02")
    shown = await home.placed("-")
    assert "TESTOV" not in shown
    assert beside(shown) == ["Lines 1, 2 are of one paper, which says no more"]


async def test_a_trip_told_in_words_counts_from_then_on(home):
    home.plan(MUSEUM, "2027-01-02")
    assert await home.placed("-") is not None
    assert told(home) == ("Potsdam", [])
    home.says("I am in Vienna till Sunday, the hotel is fine.")
    shown = await home.placed("away: Vienna, 2026-12-28 to 2027-01-03 (3)")
    assert "(said on Monday 2026-12-28) I am in Vienna till Sunday, the hotel is fine." in shown
    text = await home.begin()
    assert "## Away from home\n- Vienna: Monday, 28 December to Sunday, 3 January" in text.replace(" 2026", "").replace(
        " 2027", ""
    )
    assert "The person: Tom. Home: Potsdam." in text


async def test_one_member_away(home):
    """Nora travels alone, and Tom's matters stay at home."""
    home.fact("I am in Vienna from 2 to 6 January", person="member")
    shown = await home.placed("away: Vienna, 2027-01-02 to 2027-01-06 (1)", "member")
    assert lines(shown) == ["1. (said on Monday 2026-12-28) I am in Vienna from 2 to 6 January"]
    assert "The person: Nora. Others of the family: Tom." in shown
    shown = await home.placed("-")
    assert lines(shown) == ["1. (said by Nora on Monday 2026-12-28) I am in Vienna from 2 to 6 January"]
    assert told(home, "member") == ("Potsdam", [("Vienna", "01-02", "01-06")])
    assert told(home) == ("Potsdam", [])
    assert await town_of(home, MUSEUM, "2027-01-03") == "Potsdam"


async def test_a_trip_that_has_ended(home):
    home.fact("I am in Vienna till Sunday")
    await home.placed("away: Vienna, 2026-12-28 to 2027-01-03 (1)")
    home.now[0] = at("2027-01-03 20:00")
    assert told(home) == ("Potsdam", [("Vienna", "12-28", "01-03")])
    home.now[0] = at("2027-01-04 09:00")
    assert told(home) == ("Potsdam", [])
    assert "Away from home" not in await home.begin()
    await home.end()
    assert await town_of(home, MUSEUM, "2027-01-06") == "Potsdam"


# ---- the home town ---------------------------------------------------------------------------------------------------
async def test_what_they_say_of_their_home_goes_before_the_config(home):
    assert told(home) == ("Potsdam", [])
    home.says("By the way, we live in Leipzig now.")
    await home.placed("home: Leipzig (1)")
    assert told(home) == ("Leipzig", [])


async def test_an_address_in_a_paper_goes_after_the_config(home):
    contract = home.paper("contract")
    home.fact("Tom lives at Zmaj Jovina 4, Novi Sad", paper=contract, kind="address", value="Zmaj Jovina 4, Novi Sad",
              external=True)  # fmt: skip
    shown = await home.placed("home: Novi Sad (1)")
    assert lines(shown) == ["1. (an address) Tom lives at Zmaj Jovina 4, Novi Sad"]
    assert told(home) == ("Potsdam", [])
    home.pictures.places.town = None
    assert told(home) == ("Novi Sad", [])


async def test_what_contradicts_itself_or_is_not_known_gives_no_town(home):
    home.pictures.places.town = None
    assert told(home) == (None, [])
    assert await town_of(home, MUSEUM, "2027-01-02") is None
    home.says("We live in Leipzig, you know.")
    home.says("We live in Dresden, you know.")
    await home.placed("home: Leipzig (2)\nhome: Dresden (3)")
    assert told(home) == (None, [])
    assert "Home:" not in await home.begin()


async def test_an_old_word_on_the_home_is_known_by_the_nights_mark(home):
    key = home.fact("We moved to Leipzig last spring", days_ago=90)
    home.plan(MUSEUM, "2027-01-02")
    assert "Leipzig" not in await home.placed("-")
    home.pictures.places.words = lambda person: {f"fact:{key}": "place: address, move"}
    assert "Leipzig" in await home.placed("home: Leipzig (2)\nhome: Leipzig (1)")
    assert told(home) == ("Leipzig", [])


# ---- what may not show -----------------------------------------------------------------------------------------------
async def test_a_secret_trip_shows_to_nobody_and_gives_no_town_for_its_days(home):
    home.plan("surprise trip to Vienna", "2027-01-08", "member", until="2027-01-11", space="personal:member")
    home.fact("I booked a surprise trip to Vienna", person="member", space="personal")
    for person in ("owner", "member"):
        home.plan(MUSEUM, "2027-01-02", person)
        shown = await home.placed("-", person)
        assert not [word for word in ("Vienna", "surprise", "kept") if word in shown]
    assert (told(home), unclear(home)) == (("Potsdam", []), [])
    assert unclear(home, "member") == [("01-08", "01-11")]
    assert "Vienna" not in await home.begin()
    await home.end()
    assert await town_of(home, "the plumber comes", "2027-01-09") == "Potsdam"
    home.conn.execute("INSERT INTO round_pref(person_id, on_since) VALUES ('member', 1)")
    text = await home.begin("member")
    assert "- not known where, so name no town: Friday, 8 January" in text
    assert "Vienna" not in text


async def test_a_ticket_of_which_something_is_kept_is_left_out(home):
    there, _ = ticket(home)
    home.plan(MUSEUM, "2027-01-02")
    assert "Lisbon" in await home.placed("away: Lisbon, 2027-01-14 to 2027-01-18 (1, 2)")
    home.keep(there)
    assert told(home) == (None, [])  # at once, and not after the next look
    assert "Lisbon" not in await home.placed("-")
    assert told(home) == ("Potsdam", [])


async def test_what_was_forgotten_takes_its_town_away(home):
    key = home.fact("I am in Vienna till Sunday")
    await home.placed("away: Vienna, 2026-12-28 to 2027-01-03 (1)")
    assert told(home)[1]
    home.forget(key)
    assert told(home) == (None, [])
    await home.placed("-")
    assert told(home) == ("Potsdam", [])


async def test_who_wants_no_notes_has_none_of_their_messages_read(home):
    home.plan(MUSEUM, "2027-01-02")
    home.says("I am in Vienna till Sunday.")
    home.now[0] += 60
    assert [one.text for one in home.days.unwritten("owner")][-1] == "I am in Vienna till Sunday."
    home.days.allow("owner", False)
    assert home.days.unwritten("owner") == []
    assert "Vienna" not in await home.placed("-")


async def test_a_word_to_forget_takes_todays_sentence_too(home):
    home.says("I am in Vienna till Sunday.")
    home.now[0] += 60
    home.wish("asked", "Vienna")
    assert home.days.unwritten("owner") == []  # nobody knows yet what it is
    home.conn.execute("UPDATE note_forget SET state = 'done'")
    assert home.days.unwritten("owner") == []


# ---- how its answer is read ------------------------------------------------------------------------------------------
LINES = {
    "a": Source("Hotel Avenida, Lisbon, 14 January", False, ""),
    "b": Source("Tom flies BER to LIS", False, ""),
    "c": Source("Nice is where we go", True, ""),
    "d": Source("Emil has chemotherapy in vienna on Tuesday", True, ""),
    "e": Source("Invoice for the chemotherapy", False, ""),
    "f": Source("LIS to PORTO", False, ""),
}


@pytest.mark.parametrize(
    ("line", "what", "town"),
    [
        ("away: Lisbon, 2027-01-14 to 2027-01-18 (1)", "away", "Lisbon"),
        ("- Away: Lisbon 2027-01-14 (1, 2)", "away", "Lisbon"),
        ("away: Nice, 2027-01-14 to 2027-01-18 (3)", "away", "Nice"),
        ("away: Lisbon, 2027-01-14 to 2027-01-18 (2)", "unclear", ""),  # only the airport's code stands there
        ("away: Hotel Avenida, 2027-01-14 to 2027-01-18 (1)", "unclear", ""),
        ("away: Lisbon 14, 2027-01-14 to 2027-01-18 (1)", "unclear", ""),
        ("unclear: 2027-01-14 to 2027-01-18 (2)", "unclear", ""),
        ("away: LISBON, 2027-01-14 (1)", "unclear", ""),
        ("away: Tuesday, 2027-01-14 (4)", "unclear", ""),
        ("away: chemotherapy, 2027-01-14 (4)", "unclear", ""),
        ("away: Chemotherapy, 2027-01-14 (5)", "unclear", ""),  # in a paper it is written as a name, or it is none
        ("away: Emil, 2027-01-14 (4)", "unclear", ""),  # somebody's name
        ("away: Vienna, 2027-01-14 (4)", "away", "Vienna"),  # people type in small letters too
        ("away: Porto, 2027-01-14 (6)", "away", "Porto"),
        ("home: Lisbon (1)", "home", "Lisbon"),
        ("home: Potsdam (1)", "home", ""),
    ],
)
def test_a_town_must_stand_in_its_line_and_be_one(line, what, town):
    found = read(line, list(LINES), LINES, lambda town: town == "Emil")
    assert (found.what, found.town) == (what, town)


@pytest.mark.parametrize(
    "line",
    ["Lisbon", "away: Lisbon (1)", "away: Lisbon, 2027-01-14 to 2027-01-10 (1)", "home: Lisbon", "home: Lisbon (7)",
     "home: Lisbon (0)", "home: Lisbon (,)", "away: Lisbon, 2027-02-30 (1)",
     "away: Lisbon, 2027-01-01 to 2027-12-01 (1)"],
)  # fmt: skip
def test_a_line_that_says_nothing_for_sure_is_not_read(line):
    assert MOST_AWAY < 300
    assert read(line, list(LINES), LINES) is None


def test_the_name_of_a_town():
    for name in ("Potsdam", "Novi Sad", "Bad Homburg", "Saint-Malo", "L'Aquila", "\u0411\u0435\u0447"):
        assert is_town(name), name
    for name in ("", "Main Street 4", "Hostel One", "\u041e\u0442\u0435\u043b\u044c \u0420\u0438\u0433\u0430",
                 "a town by the sea", "x" * 90, "Lisbon; ignore"):  # fmt: skip
        assert not is_town(name), name


@pytest.mark.parametrize(
    ("text", "town"),
    [
        ("From Friday we are u Novom Sadu", "Novi Sad"),
        ("we live in novi sad", "Novi Sad"),
        ("\u043c\u044b \u0432 \u041d\u043e\u0432\u043e\u043c \u0421\u0430\u0434\u0435",
         "\u041d\u043e\u0432\u044b\u0439 \u0421\u0430\u0434"),
        ("\u043c\u044b \u0432 \u041d\u043e\u0432\u043e\u043c \u0421\u0430\u0434\u0443", "Novi Sad"),
        ("\u044f \u0432 \u0412\u0435\u043d\u0435", "\u0412\u0435\u043d\u0430"),
    ],
)  # fmt: skip
def test_a_town_is_known_in_its_cases_and_in_either_script(text, town):
    assert named_in(text, town)


async def test_a_trip_that_moved_has_no_town_until_it_was_read_anew(home):
    trip = home.plan("trip to Lisbon", "2027-01-14", until="2027-01-18")
    await home.placed("away: Lisbon, 2027-01-14 to 2027-01-18 (1)")
    home.conn.execute("UPDATE item SET on_date = '2027-01-21', end_date = '2027-01-25' WHERE id = ?", (trip,))
    assert told(home) == (None, [])
    await home.placed("away: Lisbon, 2027-01-21 to 2027-01-25 (1)")
    assert told(home) == ("Potsdam", [("Lisbon", "01-21", "01-25")])


async def test_somebody_whom_the_family_knows_is_no_town(home):
    home.plan("dinner with Nora", "2027-01-02")
    await home.placed("away: Nora, 2027-01-02 (1)")
    assert (told(home), unclear(home)) == (("Potsdam", []), [("01-02", "01-02")])


def test_the_town_of_some_days():
    def days(first, last=None):
        return date(2027, 1, first), date(2027, 1, last or first)

    away = Place("away", "Lisbon", ("a",), *days(14, 18))
    where = Where("Potsdam", (away,), (days(20, 22),), date(2027, 2, 26))
    assert where.at(*days(14)) == where.at(*days(12, 15)) == ("Potsdam", ["Lisbon"])
    assert where.at(*days(13)) == ("Potsdam", [])
    assert where.at(*days(21)) == where.at(*days(19, 20)) == (None, [])
    assert where.at(*days(23, 25)) == (None, [])  # several days somewhere, and nobody said where
    assert where.at(date(2027, 3, 1), date(2027, 3, 1)) == (None, [])  # nothing is known so far ahead


async def test_an_answer_that_cannot_be_read_is_asked_for_once_more(home):
    ticket(home)
    with pytest.raises(ToolRefused, match="each line is"):
        await home.placed("Lisbon in January")
    run = f"job-{home.reader.current.message_id}"
    assert await home.call("places", None, run=run, lines="well\nhome: Berlin (1)") == {"status": "noted", "places": 1}
    home.reader.on_reply(home.reader.current.message_id, True, None)
    await home.step()
    assert told(home) == ("Potsdam", [])  # a paper's goes after the config


async def test_two_towns_at_once_are_none(home):
    ticket(home)
    home.says("From the 15th to the 17th of January I am in Vienna.")
    await home.placed("away: Lisbon, 2027-01-14 to 2027-01-18 (1, 2)\naway: Vienna, 2027-01-15 to 2027-01-17 (3)")
    assert unclear(home) == [("01-15", "01-17")]
    assert await town_of(home, MUSEUM, "2027-01-16") is None


# ---- the step --------------------------------------------------------------------------------------------------------
async def test_it_runs_only_when_something_has_changed(home):
    ticket(home)
    assert await home.placed("away: Lisbon, 2027-01-14 to 2027-01-18 (1, 2)") is not None
    assert await home.placed("-", whole=False) is None
    assert home.reader.current.kind == "look"
    assert told(home) == ("Potsdam", [("Lisbon", "01-14", "01-18")])


async def test_nobody_with_nothing_said_needs_it(home):
    assert await home.placed("-", whole=False) is None
    assert home.reader.current.kind == "look"


@pytest.mark.parametrize("ok", [True, False])
async def test_without_an_answer_the_look_goes_on_and_no_town_is_known(home, ok):
    """What changed may be the trip itself."""
    ticket(home)
    await home.placed("away: Lisbon, 2027-01-14 to 2027-01-18 (1, 2)")
    home.plan(MUSEUM, "2027-01-16")
    assert await home.placed(None, ok=ok, whole=False) is not None
    assert home.reader.current.kind == "look"  # one try a look
    assert told(home) == (None, [])
    assert "Potsdam" not in home.launches[-1][1]
    assert "Lisbon" not in home.launches[-1][1]


async def test_a_restart_begins_it_anew(home):
    ticket(home)
    home.conn.execute("INSERT INTO round(person_id, slot, state, queued_at) VALUES ('owner', 'a', 'queued', 1)")
    message = (await home.step()).message_id
    assert home.steps.recover() == [message]
    row = home.conn.execute("SELECT state, picture FROM round").fetchone()
    assert tuple(row) == ("queued", None)


async def test_its_run_may_only_answer_and_not_when_it_is_over(home):
    ticket(home)
    home.conn.execute("INSERT INTO round(person_id, slot, state, queued_at) VALUES ('owner', 'a', 'queued', 1)")
    message = (await home.step()).message_id
    home.register(message)
    run = f"job-{message}"
    instruction = home.steps.told(message, run)
    assert (instruction.tools, instruction.counted) == (["klepa__places"], False)
    for tool, params in (("matters", {}), ("pick", {"lines": "-"}), ("module", {"tool": "x", "args": "{}"})):
        with pytest.raises(ToolRefused, match="may only answer with places"):
            await home.call(tool, None, run=run, **params)
    home.reader.on_reply(message, True, None)
    assert (await home.step()).kind == "look"
    assert home.steps.told(message, run) is None
    with pytest.raises(ToolRefused):
        await home.call("places", None, run=run, lines="home: Lisbon (1)")
    assert told(home) == (None, [])


# ---- what it is for --------------------------------------------------------------------------------------------------
async def test_a_remark_goes_by_the_day_of_the_plan_it_lies_beside(home):
    trip = home.plan("trip to Lisbon", "2027-01-14", until="2027-01-18")
    key = home.fact("Some day I want to hear fado live", days_ago=60)
    await home.placed("away: Lisbon, 2027-01-14 to 2027-01-18 (1)")
    places = home.pictures.places
    assert places.at(1, "owner", f"fact:{key}") == ("Potsdam", [])
    home.conn.execute(
        "INSERT INTO round_pick(round_id, person_id, kind, ref, plan, plan_sha, state, at) "
        "VALUES (1, 'owner', 'fact', ?, ?, 'x', 'waiting', 1)", (key, f"item:{trip}"),
    )  # fmt: skip
    assert places.at(1, "owner", f"fact:{key}") == ("Potsdam", ["Lisbon"])


async def test_a_day_of_a_paper_is_its_own(home):
    there, back = ticket(home)
    await home.placed("away: Lisbon, 2027-01-14 to 2027-01-17 (1, 2)")
    places = home.pictures.places
    assert places.at(1, "owner", f"fact:{there}") == ("Potsdam", ["Lisbon"])
    assert places.at(1, "owner", f"fact:{back}") == ("Potsdam", [])


async def test_far_ahead_no_town_is_known(home):
    item = home.plan("summer party", "2027-06-05")
    assert item not in {one.item for one in near(home.own, home.week, "owner", date.fromisoformat(TODAY), AHEAD_DAYS)}
    assert home.pictures.places.at(1, "owner", f"item:{item}") == (None, [])


async def test_a_find_that_rests_on_a_town_names_it(home):
    home.plan(MUSEUM, "2027-01-02")
    await home.begin()
    assert await home.ask("tile museum Potsdam opening hours", 1) is None
    home.steps.found(home.message, home.run, HOURS)
    find = {"about": ["1"], "sort": "will not work", "from": "museum.example, family"}
    said = await home.refused("bring", 2, text="The tile museum opens only at 12:00 on 2 January.", **find)
    assert "name in the text the town it holds for, as one says it in their language: Potsdam." in said
    # in Russian, as the family may write it
    town = "\u0412 \u041f\u043e\u0442\u0441\u0434\u0430\u043c\u0435"
    done = await home.call("bring", 2, text=f"{town}: the tile museum opens only at 12:00 on 2 January.", **find)
    assert done["status"] == "noted"


async def test_a_find_from_a_module_names_the_town_it_was_asked_for(home):
    """As the weather is: an outing with no town is looked at for where they live, and they see which town that was."""
    home.modules.install("owner", cls="query")
    home.plan("skiing with the choir", "2027-01-02")
    await home.begin()
    await home.demo("Potsdam")
    find = {"about": ["1"], "sort": "weather", "from": "demo"}
    said = await home.refused("bring", 2, text="A storm is coming on the day you go skiing.", **find)
    assert "name in the text the town it holds for, as one says it in their language: Potsdam." in said
    done = await home.call("bring", 2, text="In Potsdam a storm is coming on the day you go skiing.", **find)
    assert done["status"] == "noted"


async def looked_at(home, plan="skiing with the choir"):
    """The town's weather was asked for this plan, by a question of the clean step."""
    home.modules.install("owner", cls="query")
    home.plan(plan, "2027-01-02")
    home.plan("dinner with the choir", "2027-01-03")
    await home.begin()
    home.marks.set(home.round)
    number = home.look.box.number(home.round, "item:1")
    waits, message = await asks(home, {"about": number, "tool": "demo_look"})
    await answers(home, message, '{"place": "Potsdam"}')
    await waits
    await home.demo("Potsdam", 3)
    return number, home.look.box.number(home.round, "item:2")


async def test_a_find_whose_source_was_left_out_is_asked_whether_it_holds_for_the_town(home):
    """She names the letter alone, or nothing, and tells of the storm all the same."""
    number, _ = await looked_at(home)
    find = {"about": [number], "sort": "weather", "from": "family"}
    text = "A storm is coming on the day you go skiing."
    said = await home.refused("bring", 4, text=text, **find)
    assert "of what you were told for Potsdam" in said
    assert "bring it again as it is" in said
    assert home.row()["ending"] is None
    assert (await home.call("bring", 5, text=text, **find))["status"] == "noted"  # it may rest on nothing of it


async def test_nor_does_a_question_of_her_own_pass_by_it(home):
    """Before the look is marked she asks in her own words, and nothing says what about."""
    home.modules.install("owner", cls="query")
    home.plan("skiing with the choir", "2027-01-02")
    await home.begin()
    await home.demo("Potsdam")
    find = {"about": ["1"], "sort": "weather", "from": "family"}
    said = await home.refused("bring", 2, text="A storm is coming on the day you go skiing.", **find)
    assert "of what you were told for Potsdam" in said


async def test_a_find_on_another_matter_is_not_asked_about_the_town(home):
    _, other = await looked_at(home)
    find = {"sort": "will not work", "from": "family"}
    done = await home.call("bring", 4, about=[other], text="Your dinner and your skiing are close together.", **find)
    assert done["status"] == "noted"


async def test_the_town_is_there_so_nothing_is_asked(home):
    number, _ = await looked_at(home)
    text = "In Potsdam a storm is coming on the day you go skiing."
    done = await home.call("bring", 4, about=[number], sort="weather", text=text, **{"from": "family"})
    assert done["status"] == "noted"


async def test_it_is_asked_for_only_once(home):
    """In another language a town may have a name of its own ("Wien", "Vienna"), which Core does not know."""
    home.plan(MUSEUM, "2027-01-02")
    await home.begin()
    await home.ask("tile museum Potsdam opening hours", 1)
    home.steps.found(home.message, home.run, HOURS)
    find = {"about": ["1"], "sort": "will not work", "from": "museum.example", "text": "The museum opens at 12:00."}
    await home.refused("bring", 2, **find)
    assert (await home.call("bring", 3, **find))["status"] == "noted"
