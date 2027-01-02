"""#638: how a look ends. One find that rests on what was shown, nothing, or a time to look again; and what Core does
not take, one test for each reason."""

import json

import pytest

from hub_stand import LOOK
from klepa_core.modules.process import Answer
from klepa_core.rounds.endings import AGAIN_REFUSED, REFUSED
from klepa_core.rounds.look import NO_ENDING
from rounds_home import at
from rounds_looking import looking as looking  # the fixture

PAGE = json.dumps(
    {
        "query": "museum open 9:15 on 5 January 2027 for 77 EUR",
        "results": [
            {
                "url": "https://www.museum.example/hours",
                "description": "On Saturday 2 January we open at 12.30 only. A ticket is 14,50 EUR.",
            }
        ],
    }
)
FOUND = "On Saturday, 2 January the museum in Potsdam opens only at 12:30, its site says. Shall we go after lunch?"
LETTER = "77.352 | ferry@boats.example | The 15:10 of 14 January is cancelled"
LETTERS = Answer(LETTER, error=False, items=("77.352",), things=({"id": "77.352", "from": "Ferry@boats.example"},))


def finds(looking):
    sql = "SELECT about, sort, state, why, source, also FROM find ORDER BY id"
    return [tuple(row) for row in looking.conn.execute(sql)]


def came(looking, look=None):
    rows = looking.conn.execute(
        "SELECT key, came FROM round_matter WHERE round_id = ? AND came != 'shown'", (look or looking.round,)
    )
    return {str(row[0]): str(row[1]) for row in rows}


@pytest.fixture
async def museum(looking):
    looking.item_id = looking.plan("museum with Emil", "2027-01-02", hour="11:00")
    await looking.begin()
    return looking


@pytest.fixture
async def boat(looking):
    """A module that gives letters, and a look that has read one."""
    looking.item_id = looking.plan("trip to Lisbon", "2027-01-14")
    looking.modules.install("owner", cls="read")
    looking.modules.says = LETTERS
    await looking.begin()
    await looking.demo()
    return looking


async def search(looking, text=PAGE):
    assert await looking.ask("museum Potsdam opening hours") is None
    looking.steps.found(looking.message, looking.run, text)


async def bring(looking, text=FOUND, step=2, about=("1",), sort="will not work", **more):
    return await looking.call("bring", step, about=list(about), sort=sort, text=text, **more)


async def refused(looking, text=FOUND, about=("1",), sort="will not work", **more):
    said = await looking.refused("bring", 2, about=list(about), sort=sort, text=text, **more)
    assert finds(looking) == []
    return said


# ---- a find that passes ----------------------------------------------------------------------------------------------
async def test_a_find_from_a_site(museum):
    await search(museum)
    said = await bring(museum, **{"from": "https://www.museum.example/hours"})
    assert "done" in said["say"]
    assert finds(museum) == [
        (
            f"item:{museum.item_id}",
            "will not work",
            "waiting",
            None,
            '{"sites": ["museum.example"], "modules": []}',
            None,
        )
    ]
    assert came(museum) == {f"item:{museum.item_id}": "told"}
    await museum.end()
    row = museum.row()
    assert (row["state"], row["ending"], row["why"], row["picture"]) == ("done", "bring", None, None)


async def test_a_find_from_a_letter_keeps_the_module_and_that_the_sender_is_new(boat, monkeypatch):
    async def before(person, module, item, sender):
        assert (person, module, item, sender) == ("owner", "demo", "77.352", "ferry@boats.example")
        return False

    monkeypatch.setattr(boat.hub, "wrote_before", before)
    await bring(boat, "Your boat of 14 January at 15:10 does not go.", about=("77.352", "1"), **{"from": "demo_look"})
    [(about, *_, source, _also)] = finds(boat)
    assert about == "module:demo:77.352"
    assert json.loads(source) == {"sites": [], "modules": ["demo"], "new": True}


async def test_when_it_cannot_be_told_whether_a_sender_is_new_nothing_is_said_of_it(boat):
    await bring(boat, "Your boat of 14 January at 15:10 does not go.", about=("77.352",))
    assert json.loads(finds(boat)[0][4]) == {"sites": [], "modules": ["demo"]}


async def test_the_familys_own_needs_no_source(museum):
    await bring(
        museum, "The museum with Emil is on Saturday, 2 January at 11:00. Nothing is booked yet.", sort="missing"
    )
    assert finds(museum)[0][4] is None


async def test_what_was_named_beside_it_waits_for_the_next_look_and_what_was_opened_is_left(museum):
    other = museum.plan("dentist", "2027-01-04")
    await museum.end()
    third = museum.plan("swimming", "2027-01-05")
    await museum.begin()
    for one in ("1", "2", "3"):
        await museum.call("matters", id=one)
    await bring(museum, "The museum is on Saturday.", sort="missing", also=["2", "1"])
    assert json.loads(finds(museum)[0][5]) == [f"item:{other}"]
    assert came(museum) == {f"item:{museum.item_id}": "told", f"item:{other}": "looked", f"item:{third}": "left"}
    await museum.end()
    text = await museum.begin()
    assert "First of all" in text
    assert "- 1 dentist: you named it beside your last find" in text
    await museum.end()
    assert "First of all" not in await museum.begin()


async def test_a_find_that_answers_a_wish(looking):
    looking.conn.execute(
        "INSERT INTO round_interest(person_id, words, chat_id, message_id, at) "
        "VALUES ('owner', 'tell me when the ferry changes', 1, 1, 1)"
    )
    assert "w1, asked for" in await looking.begin()
    assert "no number" in await refused(looking, "The ferry changes.", about=("w1",), sort="other")
    await bring(looking, "The ferry changes.", about=("w1",), sort="asked for")
    assert looking.conn.execute("SELECT about, interest_id FROM find").fetchone()[:] == ("wish:1", 1)


# ---- what is not taken -----------------------------------------------------------------------------------------------
async def test_a_number_nobody_was_shown(museum):
    assert "no number" in await refused(museum, about=("7",))


async def test_no_matter_at_all(museum):
    assert "name the matter" in await refused(museum, about=())


async def test_a_day_of_her_own_question_is_no_proof(museum):
    await search(museum)
    told = await refused(museum, "It opens at 9:15 on 2 January.", **{"from": "museum.example"})
    assert "9:15" in told or "09:15" in told


async def test_a_sum_of_her_own_question_is_no_proof(museum):
    await search(museum)
    assert "77" in await refused(museum, "A ticket is 77 EUR.", **{"from": "museum.example"})


async def test_a_wrong_weekday(museum):
    await search(museum)
    said = await refused(museum, "On Friday, 2 January it opens at 12:30.", **{"from": "museum.example"})
    assert "Saturday" in said


@pytest.mark.parametrize("given", [{}, {"from": "other.example"}, {"from": "family"}])
async def test_a_source_that_is_not_named_or_not_so(museum, given):
    await search(museum)
    assert "museum.example" in await refused(museum, **given)


async def test_a_site_that_a_result_only_speaks_of_is_no_source(museum):
    page = {"results": [{"url": "https://cheap.example/x", "description": "As https://museum.example says: 12:30"}]}
    await search(museum, json.dumps(page))
    said = await refused(museum, "The museum opens only at 12:30.", **{"from": "museum.example"})
    assert "cheap.example" in said


async def test_an_answer_that_is_no_list_of_results_proves_nothing(museum):
    await search(museum, PAGE[:-20])
    assert await refused(museum, **{"from": "museum.example"})


def traces(home):
    rows = home.conn.execute("SELECT data FROM event_log WHERE kind = 'look_found' ORDER BY id")
    return [json.loads(row[0]) for row in rows]


async def test_how_much_a_search_brought_is_noted_and_no_word_of_it(museum):
    """The answer itself is kept nowhere, so a silence after it could not be explained (#1307)."""
    two = json.dumps({"results": [{"url": "https://a.example", "title": "Hours"}, {"url": "https://b.example"}]})
    for text in (two, json.dumps({"results": []}), "no list at all"):
        await search(museum, text)
    number = museum.conn.execute("SELECT MAX(id) FROM round").fetchone()[0]
    assert traces(museum) == [
        {"look": number, "results": 2, "chars": len(two)},
        {"look": number, "results": 0, "chars": 15},
        {"look": number, "results": 0, "chars": 14},
    ]


async def test_a_letter_does_not_answer_for_what_a_site_says(boat):
    boat.steps.found(boat.message, boat.run, PAGE)
    text = "The boat of 14 January is off. On 2 January the museum opens at 12:30."
    assert "from:" in await refused(boat, text, about=("77.352",))
    assert "from:" in await refused(boat, text, about=("77.352",), **{"from": "demo"})


async def test_a_letter_and_a_site_are_named_both(boat):
    boat.steps.found(boat.message, boat.run, PAGE)
    text = "The boat of 14 January is off. On 2 January the museum opens at 12:30."
    await bring(boat, text, about=("77.352",), **{"from": "museum.example"})
    assert json.loads(finds(boat)[0][4]) == {"sites": ["museum.example"], "modules": ["demo"]}


@pytest.mark.parametrize(
    "given", ["demo, museum.example", "museum.example and demo", "demo_look; museum.example, family"]
)
async def test_what_rests_on_two_may_say_so(boat, given):
    """In the exam a find of a letter's day and the forecast's numbers was refused for naming one, then for naming
    both, and was lost."""
    boat.steps.found(boat.message, boat.run, PAGE)
    text = "Your boat of 14 January does not go, and the museum opens at 12:30."
    assert "commas" in await refused(boat, text, about=("77.352",), **{"from": "demo"})
    await bring(boat, text, about=("77.352",), **{"from": given})
    assert json.loads(finds(boat)[0][4]) == {"sites": ["museum.example"], "modules": ["demo"]}


@pytest.mark.parametrize("given", ["family", "demo"])
async def test_a_refusal_says_which_source_it_comes_from(boat, given):
    """In the exam a site's hours were given as the family's own, twice: the refusal read as if they were not the
    site's."""
    boat.steps.found(boat.message, boat.run, PAGE)
    said = await refused(boat, "The museum opens at 12:30.", about=("1",), **{"from": given})
    assert "comes from museum.example, which you did not name" in said


async def test_a_refusal_names_all_the_sites_that_may_be_meant(museum):
    two = json.loads(PAGE)
    two["results"].append({"url": "https://town.example/", "description": "Museums and more"})
    await search(museum, json.dumps(two))
    said = await refused(museum, **{"from": "family"})
    assert "comes from one of museum.example, town.example, which you did not name" in said


async def test_a_page_without_an_address_cannot_be_named(museum):
    await search(museum, json.dumps({"results": [{"description": "On Saturday 2 January we open at 12.30 only."}]}))
    assert "no source you could name" in await refused(museum, **{"from": "family"})


async def test_a_refusal_names_two_when_it_takes_both(boat):
    boat.steps.found(boat.message, boat.run, PAGE)
    text = "The 15:10 boat does not go, and the museum opens at 12:30."
    said = await refused(boat, text, about=("1",), **{"from": "family"})
    assert "comes from museum.example and demo, which you did not name" in said


async def test_of_two_that_are_named_each_was_asked(boat):
    assert "from:" in await refused(
        boat, "Your boat does not go.", about=("77.352",), **{"from": "demo, other.example"}
    )


async def test_its_text_is_one_paragraph(museum):
    await bring(museum, "Nothing is booked yet.\n\nShall we?", sort="missing")
    assert museum.conn.execute("SELECT text FROM find").fetchone()[0] == "Nothing is booked yet. Shall we?"


async def test_without_the_plugins_word_nothing_from_the_web_goes_out(museum):
    await museum.ask("museum Potsdam opening hours")
    assert await refused(museum, **{"from": "museum.example"})


@pytest.mark.parametrize(
    ("kind", "value"), [("matter", "module:demo:77.352"), ("sort", "changed"), ("sender", "ferry@boats.example")]
)
async def test_what_they_do_not_want_to_hear_of(boat, kind, value):
    boat.conn.execute("INSERT INTO taste(person_id, kind, value, at) VALUES ('owner', ?, ?, 1)", (kind, value))
    assert "asked not to hear" in await refused(boat, "The boat does not go.", about=("77.352",), sort="changed")


async def test_a_wish_that_is_none(museum):
    assert "by its number" in await refused(museum, "The museum.", sort="asked for")
    assert "no wish" in await museum.refused("bring", 2, about=["1"], sort="asked for", text="x", interest="w1")


async def test_a_sort_that_does_not_fit(museum):
    assert "old thing" in await refused(museum, "The museum.", sort="needed")


async def test_a_time_by_which_it_is_over_already(museum):
    assert "over already" in await refused(museum, "The museum.", until="2026-12-28 10:00")
    assert "YYYY" in await museum.refused("bring", 2, about=["1"], sort="other", text="The museum.", until="soon")


async def tell(looking, sort="missing", text="Nothing is booked for the museum."):
    await bring(looking, text, sort=sort)
    looking.conn.execute("UPDATE find SET state = 'sent', sent_at = ?", (looking.now[0],))
    await looking.end()
    looking.conn.execute("UPDATE find SET state = 'sent'")
    looking.now[0] += 3600
    await looking.begin()


async def test_the_same_again_of_a_matter_that_did_not_change(museum):
    await tell(museum)
    said = await museum.refused("bring", 2, about=["1"], sort="missing", text="Nothing is booked.")
    assert "told them this before" in said
    await bring(museum, "The museum may be shut.", sort="other")  # another thing about the same plan


async def test_the_same_again_once_the_matter_changed(museum):
    await tell(museum)
    museum.conn.execute("UPDATE item SET updated_at = ? WHERE id = ?", (museum.now[0], museum.item_id))
    await bring(museum, "Nothing is booked.", sort="missing")


async def test_a_letter_from_before_the_first_day(boat):
    boat.conn.execute("UPDATE round_pref SET on_since = ?", (boat.now[0] - 3600,))
    assert "older than" in await refused(boat, "The boat does not go.", about=("77.352",), sort="changed")
    boat.news._of[boat.round][1][:] = []
    boat.conn.execute("UPDATE round_pref SET on_since = ?", (boat.now[0] - 90000,))
    await bring(boat, "The boat does not go.", about=("77.352",), sort="changed")


# ---- refused twice, and no ending ------------------------------------------------------------------------------------
async def test_refused_twice_the_look_is_over_and_the_matter_may_come_once_more(museum):
    for _ in range(2):
        said = await museum.refused("bring", 2, about=["1"], sort="other", text="Pay 900 EUR.")
    assert "done" in said
    assert "ended" in await museum.refused("matters", id="1")
    assert "ended" in await museum.refused("bring", 2, about=["1"], sort="other", text="The museum.")
    assert "ended" in await museum.ask("museum Potsdam")
    await museum.end()
    assert (museum.row()["state"], museum.row()["why"]) == ("done", REFUSED)
    assert came(museum) == {f"item:{museum.item_id}": "waiting"}
    await museum.begin()
    for _ in range(2):
        await museum.refused("bring", 2, about=["1"], sort="other", text="Pay 900 EUR.")
    assert museum.row()["why"] == AGAIN_REFUSED
    assert came(museum) == {f"item:{museum.item_id}": "left"}


async def test_another_matter_that_is_refused_next_has_its_second_time_too(museum):
    other = museum.plan("dentist", "2027-01-04")
    await museum.end()
    await museum.begin()
    for one in ("1", "2"):
        for _ in range(2):
            await museum.refused("bring", 2, about=[one], sort="other", text="Pay 900 EUR.")
        assert museum.row()["why"] == REFUSED
        await museum.end()
        await museum.begin()
    assert "left" not in came(museum, museum.round - 1).values()
    assert "waiting" in came(museum, museum.round - 1).values()
    assert other


async def test_a_run_that_said_nothing_has_failed(museum):
    await museum.call("matters", id="1")
    await museum.end(leave=False)
    assert (museum.row()["state"], museum.row()["why"]) == ("failed", NO_ENDING)
    assert came(museum) == {f"item:{museum.item_id}": "looked"}


@pytest.mark.parametrize("cut", ["fails", "restart"])
async def test_what_it_ended_with_stands_whatever_comes_after(museum, cut):
    await bring(museum, "Nothing is booked for the museum.", sort="missing")
    if cut == "fails":
        await museum.end(ok=False)
    else:
        museum.steps.recover()
    assert (museum.row()["state"], museum.row()["why"]) == ("done", None)
    assert finds(museum)[0][2] == "waiting"


async def test_left(museum):
    await museum.call("matters", id="1")
    await museum.call("leave", why="known already")
    assert (museum.row()["ending"], museum.row()["why"]) == ("leave", "known already")
    assert came(museum) == {f"item:{museum.item_id}": "left"}
    assert "ended" in await museum.refused("leave", why="unsure")


# ---- the nice ones ---------------------------------------------------------------------------------------------------
async def test_a_nice_one_too_many_is_taken_and_goes_nowhere(looking):
    plan = looking.plan("trip to Lisbon", "2027-01-14")
    key = looking.fact("Some day I want to hear fado live in Lisbon", days_ago=60)
    for number in (1, 2):
        looking.conn.execute(
            "INSERT INTO round(person_id, slot, state, queued_at) VALUES ('owner', ?, 'done', 1)", (f"x{number}",)
        )
        looking.conn.execute(
            "INSERT INTO find(round_id, person_id, about, sort, state, made_at, sent_at) "
            "VALUES (?, 'owner', 'item:9', 'nice to have', 'sent', ?, ?)",
            (number, looking.now[0], looking.now[0]),
        )
    await looking.begin()
    looking.box.steps.look.box.shown(looking.round, {"1": f"item:{plan}", "o1": f"fact:{key}"})
    looking.look._old[looking.round] = [f"fact:{key}"]
    said = await looking.call("bring", 2, about=["1", "o1"], sort="nice to have", text="Lisbon: the fado you wanted.")
    assert "held" not in json.dumps(said)  # she is not told
    assert finds(looking)[-1][:4] == (f"fact:{key}", "nice to have", "dropped", "held")
    assert "told" not in came(looking).values()


def test_the_fake_module_has_no_from():
    assert "from" not in LOOK["inputSchema"]["properties"]  # so it cannot say whether a sender is new


# ---- to look again ---------------------------------------------------------------------------------------------------
async def again(looking, when, because="a time that stands there", about="1"):
    return await looking.call("look_again", 2, about=about, at=when, because=because)


async def not_again(looking, when, because="a time that stands there", about="1"):
    return await looking.refused("look_again", 2, about=about, at=when, because=because)


def set_looks(looking):
    return [
        tuple(row)
        for row in looking.conn.execute("SELECT about, at, because, questions, times, state, round_id FROM round_again")
    ]


async def test_it_looks_again_with_the_question_it_asked(looking):
    item = looking.plan("trip to the island", "2027-01-09", hour="09:00")
    await looking.begin()
    assert await looking.ask("ferry island timetable January") is None
    looking.steps.found(looking.message, looking.run, json.dumps({"results": [{"text": "New times on 4 January."}]}))
    await again(looking, "2027-01-04 12:00")
    await looking.end()
    assert (looking.row()["state"], looking.row()["ending"]) == ("done", "look_again")
    [one] = set_looks(looking)
    assert one == (
        f"item:{item}", at("2027-01-04 12:00"), "a time that stands there",
        '[["web_search", "ferry island timetable January"]]', 1, "waiting", None,
    )  # fmt: skip
    assert came(looking) == {f"item:{item}": "waiting"}


async def in_a_later_look(looking, when="2027-01-04 12:01"):
    looking.now[0] = at(when)
    looking.look.again.drop_over(looking.now[0])
    looking.conn.execute(
        "UPDATE round_again SET state = 'done', round_id = ? WHERE state = 'waiting'", (looking.round + 1,)
    )
    return await looking.begin()


async def test_when_it_has_come_the_matter_stands_first_and_the_question_may_be_put_again(looking):
    looking.plan("trip to the island", "2027-01-09", hour="09:00")
    looking.modules.install("owner", cls="read")
    await looking.begin()
    await looking.ask("ferry island timetable January")
    looking.steps.found(looking.message, looking.run, json.dumps({"results": [{"text": "New times on 4 January."}]}))
    await again(looking, "2027-01-04 12:00")
    await looking.end()
    text = await in_a_later_look(looking)
    first = text.index("First of all")
    assert first < text.index("Near (")
    assert "web_search: ferry island timetable January" in text[first : text.index("Near (")]
    await looking.demo()
    assert await looking.ask("ferry island timetable January", 3) is None  # after a stranger's words, as it was
    assert "by ask_outside" in await looking.ask("ferry to the island now", 4)
    await looking.end()
    assert "First of all" not in await looking.begin()


async def test_a_wish_may_be_put_off_to_the_day_its_answer_is_known(looking):
    looking.conn.execute(
        "INSERT INTO round_interest(person_id, words, chat_id, message_id, at) "
        "VALUES ('owner', 'Tell me when the tickets can be bought', 1, 1, 1)"
    )
    await looking.begin()
    await looking.ask("festival tickets")
    looking.steps.found(looking.message, looking.run, json.dumps({"results": [{"text": "On sale from 4 January."}]}))
    await again(looking, "2027-01-04 12:00", about="w1")
    await looking.end()
    assert [one[0] for one in set_looks(looking)] == ["wish:1"]
    text = await in_a_later_look(looking)
    first = text[text.index("First of all") : text.index("Near (")]
    assert "- w1 (a wish): you put it off to now" in first
    assert "web_search: festival tickets" in first


async def test_a_look_that_failed_leaves_it_for_the_next(looking):
    looking.plan("trip to the island on 4 January", "2027-01-09")
    await looking.begin()
    await again(looking, "2027-01-04 12:00")
    await looking.end()
    await in_a_later_look(looking)
    await looking.end(ok=False)
    assert set_looks(looking)[0][-2:] == ("waiting", None)


@pytest.mark.parametrize("over", ["done", "theirs no more", "changed"])
async def test_what_is_over_by_then_goes_without_a_word(looking, over):
    item = looking.plan("trip to the island on 4 January", "2027-01-09")
    await looking.begin()
    await again(looking, "2027-01-04 12:00")
    await looking.end()
    change = {
        "done": "state = 'done'",
        "theirs no more": "space_id = 'personal:member', created_by = 'member'",
        "changed": "updated_at = 1e12",
    }
    looking.conn.execute(f"UPDATE item SET {change[over]} WHERE id = ?", (item,))
    looking.now[0] = at("2027-01-04 12:01")
    looking.look.again.drop_over(looking.now[0])
    assert set_looks(looking)[0][-2] == "dropped"


@pytest.mark.parametrize(
    ("when", "because", "why"),
    [
        ("2026-12-28 10:59", "a time that stands there", "over already"),
        ("2027-03-28 12:00", "a time that stands there", "60 days"),
        ("2027-01-04 23:00", "a time that stands there", "quiet hours"),
        ("2027-01-09 10:00", "a time that stands there", "before the matter"),
        ("2027-01-06 12:00", "a time that stands there", "nothing you were shown"),
        ("2027-01-04 12:00", "answer expected", "their own times"),
        ("tomorrow", "answer expected", "YYYY"),
    ],
)
async def test_a_time_that_does_not_fit(looking, when, because, why):
    looking.plan("trip to the island on 4 January", "2027-01-09", hour="09:00")
    await looking.begin()
    assert why in await not_again(looking, when, because)
    assert set_looks(looking) == []


async def test_the_day_before_at_one_of_their_own_times_for_a_forecast(looking):
    looking.plan("trip to the island", "2027-01-09", hour="09:00")
    await looking.begin()
    [first, *_] = json.loads(looking.conn.execute("SELECT times FROM round_pref").fetchone()[0])
    await again(looking, f"2027-01-07 {first}", "forecast not clear yet")
    assert set_looks(looking)[0][2] == "forecast not clear yet"


async def test_one_matter_twice_two_a_day_and_five_that_wait(looking):
    items = [looking.plan(f"trip {name} on 4 January", "2027-01-09") for name in ("a", "b", "c")]
    for number, when in ((1, "11:30"), (1, "12:30")):
        await looking.begin()
        await again(looking, f"2027-01-04 {when}", about=str(number))
        await looking.end()
    assert [one[4] for one in set_looks(looking)] == [1, 2]
    await looking.begin()
    assert "put off 2 times" in await not_again(looking, "2027-01-04 12:45")
    assert "put off to then" in await not_again(looking, "2027-01-04 13:00", about="2")
    assert items
