"""#638: the one question about the home town. Only when nothing at all says it, in a look that needs it, and once."""

import json
from datetime import date

import pytest

from helpers import OWNER
from klepa_core.host.recent import Recent
from klepa_core.rounds import store
from klepa_core.rounds.ask_town import ASKED, SORT
from klepa_core.rounds.towns import Place
from rounds_home import ZONE
from rounds_looking import looking as looking_at_home  # noqa: F401 - the fixture

ASK = "You want to grill outside on Saturday. Which town do you live in? Then I will look at the weather there."


@pytest.fixture
def looking(looking_at_home):  # noqa: F811
    """Nothing says where they live."""
    looking_at_home.pictures.places.town = None
    return looking_at_home


@pytest.fixture
async def grill(looking):
    looking.item_id = looking.plan("barbecue in the garden", "2027-01-02", hour="14:00")
    await looking.begin()
    return looking


def asked(looking):
    return looking.conn.execute("SELECT value FROM host_setting WHERE key = ?", (ASKED,)).fetchone()


def may(looking):
    """Whether this look was told that it may ask."""
    instruction, tools, _ = looking.told
    assert ("klepa__ask_town" in tools) == ("klepa__ask_town" in instruction)
    return "klepa__ask_town" in tools


async def sent(looking):
    await looking.call("ask_town", about="1", text=ASK)
    await looking.end()
    assert looking.sending.send_pending() == 1
    looking.arrive()


async def test_she_asks_once_and_the_answer_is_theirs_to_give(grill):
    assert may(grill)
    await sent(grill)
    assert grill.texts("find") == [(ASK, ["I'd rather not say"])]
    row = grill.conn.execute("SELECT * FROM find").fetchone()
    assert (row["sort"], row["about"], row["state"]) == (SORT, f"item:{grill.item_id}", "sent")
    assert asked(grill)[0] == str(grill.now[0])
    came = grill.conn.execute("SELECT came FROM round_matter WHERE key = ?", (f"item:{grill.item_id}",)).fetchone()[0]
    assert came == "looked"  # the plan itself can still be told of
    block = Recent(grill.conn, ZONE, clock=grill.clock).block(OWNER)
    assert "find:1, asks where they live (an answer: remember it for the family in their words" in block
    await grill.begin()
    assert not may(grill)
    assert "not to be asked for" in await grill.refused("ask_town", about="1", text=ASK)


async def test_the_other_is_not_asked_after_that(grill):
    await sent(grill)
    grill.conn.execute("INSERT INTO round_pref(person_id, on_since) VALUES ('member', 1)")
    await grill.begin("member")
    assert not may(grill)


async def test_it_counts_only_when_it_goes_out(grill):
    await grill.call("ask_town", about="1", text=ASK)
    await grill.end()
    assert asked(grill) is None
    grill.fact("We live in Potsdam", "We live in Potsdam", days_ago=0)
    grill.settled()
    grill.pictures.places._known["owner"] = (grill.pictures.places._known["owner"][0], (home_of(grill),))
    assert grill.sending.send_pending() == 0
    assert grill.conn.execute("SELECT state, why FROM find").fetchone()[:] == ("dropped", "known")
    assert asked(grill) is None


def home_of(looking, town="Potsdam"):
    key = next(iter(looking.pictures.places._sources("owner")))
    return Place("home", town, (key,))


@pytest.mark.parametrize("town", ["Potsdam", ""])
async def test_what_is_known_believed_or_unclear_is_not_asked(looking, town):
    looking.plan("barbecue in the garden", "2027-01-02")
    looking.settled()
    digest, _ = looking.pictures.places._known["owner"]
    looking.pictures.places._known["owner"] = (digest, (home_of(looking, town),))
    await looking.begin()
    assert not may(looking)


async def test_a_home_they_keep_to_themselves_is_not_asked_for(looking):
    looking.plan("barbecue in the garden", "2027-01-02")
    looking.fact("Tom lives in Potsdam", "I live in Potsdam", space="personal", kind="address", value="Potsdam")
    await looking.begin()
    assert not may(looking)


async def test_not_when_the_config_says_it(looking):
    looking.plan("barbecue in the garden", "2027-01-02")
    looking.pictures.places.town = "Potsdam"
    await looking.begin()
    assert not may(looking)


async def test_not_when_the_step_that_would_know_did_not_answer(looking):
    looking.plan("barbecue in the garden", "2027-01-02")
    await looking.begin(settled=False)
    assert not may(looking)


@pytest.mark.parametrize(
    ("lines", "offered"), [("-", True), ("home: Potsdam (1)", False), ("home: Atlantis (1)", False)]
)
async def test_by_what_the_step_says(looking, lines, offered):
    """A town that cannot be asked with is still something said."""
    looking.plan("barbecue in the garden in Potsdam", "2027-01-02")
    await looking.placed(lines, whole=False)
    assert looking.pictures.places.where("owner").nothing is offered


async def test_only_for_a_day_at_home(looking):
    looking.plan("sauna evening", "2027-01-03")
    looking.plan("trip with everybody", "2027-01-05", until="2027-01-08")
    looking.settled()
    places = looking.pictures.places
    key = next(iter(places._sources("owner")))
    trip = Place("away", "Lisbon", (key,), date(2027, 1, 2), date(2027, 1, 4))
    places._known["owner"] = (places._known["owner"][0], (trip,))
    await looking.begin()
    for number in ("1", "2"):
        assert "at home" in await looking.refused("ask_town", about=number, text=ASK)


async def test_not_about_what_they_keep_or_a_paper_says(looking):
    looking.plan("surprise party", "2027-01-02", space="personal:owner")
    looking.plan("Invoice due", "2027-01-03", source="document", said=False)
    await looking.begin()
    for number in ("1", "2"):
        assert "own words" in await looking.refused("ask_town", about=number, text=ASK)


@pytest.mark.parametrize(
    ("text", "why"),
    [("Tell me your town.", "question"), ("Which town? See https://town.example", "link"),
     ("Is it 27 degrees where you live?", "27")],
)  # fmt: skip
async def test_the_text_is_a_question_by_the_rules_of_a_find(grill, text, why):
    assert why in await grill.refused("ask_town", about="1", text=text)


async def test_a_restore_does_not_make_her_ask_again(grill):
    store.after_restore(grill.conn, grill.now[0])
    assert asked(grill) is not None


async def test_a_restore_where_nobody_had_it_leaves_the_question(looking):
    looking.conn.execute("DELETE FROM round_pref")
    store.after_restore(looking.conn, looking.now[0])
    assert asked(looking) is None


def test_the_button_is_an_answer_in_words(grill_sent):
    action = grill_sent.conn.execute("SELECT action FROM button_action").fetchall()
    assert [row[0] for row in action] == ["answer:I'd rather not say"]
    assert json.loads(grill_sent.conn.execute("SELECT payload FROM outbound").fetchone()[0])["text"] == ASK


@pytest.fixture
async def grill_sent(grill):
    await sent(grill)
    return grill
