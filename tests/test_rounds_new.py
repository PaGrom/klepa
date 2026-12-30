"""What is new since the last look (#638), with an invented module: a ferry company's notices."""

import json
from dataclasses import replace

import pytest

from klepa_core.host.tools import ToolRefused
from klepa_core.modules.process import Answer, ModuleFailed
from klepa_core.modules.several import things_of
from klepa_core.rounds.new import STAYS_SECONDS, New
from test_channel_intake import NOW
from test_channel_intake import intake as intake  # the fixture
from test_module_several import ZoneInfo
from test_module_several import stand as stand  # the fixture

DAY = 86400.0
SECRET = "The ferry to the island is cancelled"


def notices(count, *ids, newest=None, text=SECRET, **more):
    said = "\n".join(f"{one} | {text}" for one in ids) or "Nothing."
    things = tuple({"id": one, "from": "Ferry@Example.org"} for one in ids)
    return Answer(
        said, error=False, items=ids, things=things, new=count, newest=newest or (ids or ("11.1",))[0], **more
    )


@pytest.fixture
async def ferry(stand):
    await stand.link_box("ann")
    stand.conn.execute("INSERT INTO round_pref(person_id, on_since) VALUES ('member', ?)", (NOW - 3600.0,))
    stand.new = New(stand.conn, stand.hub, ZoneInfo("Europe/Berlin"), clock=lambda: stand.time)
    stand.hub.saw = stand.new.saw
    return stand


async def show(stand, number, tool="demo_look", *, marks=None, **args):
    marks = stand.new.marks("member")["demo"] if marks is None else marks
    return await stand.hub.call("member", f"round-{number}", tool, json.dumps(args), marks=marks, round_id=number)


def mark(stand, account=1):
    return stand.new.marks("member")["demo"][account]


def seen(stand):
    return [tuple(row) for row in stand.conn.execute("SELECT number, sender, seen_by, round_id FROM module_seen")]


async def test_the_first_look_counts_from_the_day_it_was_turned_on(ferry):
    ferry.boxes["ann"] = notices(2, "11.40", "11.39", newsletters=1)
    [line] = await ferry.new.look(1, "member")
    assert line.startswith("demo: 2 new since ")
    assert line.endswith(", 1 of them newsletters")
    meta = ferry.made[-1].metas[-1]
    assert "after" not in meta
    assert "asked_at" in meta
    assert SECRET not in line
    assert "example.org" not in line


async def test_the_mark_moves_when_all_of_it_was_shown(ferry):
    ferry.boxes["ann"] = notices(2, "11.40", "11.39")
    await ferry.new.look(1, "member")
    ferry.time += 60
    await show(ferry, 1, new=True)
    ferry.new.ended(1, well=True)
    assert mark(ferry).upto == "11.40"
    assert mark(ferry).at == ferry.time - 60
    assert seen(ferry)[0] == ("11.40", "ferry@example.org", "round", 1)


async def test_a_look_at_the_newest_alone_leaves_the_others_new(ferry):
    ferry.boxes["ann"] = notices(2, "11.40", "11.39")
    await ferry.new.look(1, "member")
    ferry.boxes["ann"] = notices(None, "11.40")
    await show(ferry, 1, place="x")
    ferry.new.ended(1, well=True)
    assert mark(ferry).upto is None


async def test_what_was_seen_in_another_round_does_not_count(ferry):
    ferry.boxes["ann"] = notices(1, "11.40")
    await show(ferry, 1, new=True)
    await ferry.new.look(2, "member")
    ferry.new.ended(2, well=True)
    assert mark(ferry).upto is None


async def test_a_round_that_did_not_end_well_moves_nothing(ferry):
    ferry.boxes["ann"] = notices(1, "11.40")
    await ferry.new.look(1, "member")
    await show(ferry, 1, new=True)
    ferry.new.ended(1, well=False)
    ferry.new.ended(1, well=True)  # it is over
    assert mark(ferry).upto is None


async def test_what_comes_during_the_round_stays_new(ferry):
    ferry.boxes["ann"] = notices(1, "11.40")
    await ferry.new.look(1, "member")
    ferry.boxes["ann"] = notices(2, "11.41", "11.40")
    await show(ferry, 1, new=True)
    ferry.new.ended(1, well=True)
    assert mark(ferry).upto == "11.40"


async def test_of_many_the_newest_twenty_are_enough(ferry):
    ids = [f"11.{at}" for at in range(60, 29, -1)]
    ferry.boxes["ann"] = notices(31, *ids[:20])
    [line] = await ferry.new.look(1, "member")
    assert "31 new" in line
    await show(ferry, 1, new=True)
    ferry.new.ended(1, well=True)
    assert mark(ferry).upto == "11.60"


async def test_it_stays_new_for_three_days_at_most(ferry):
    ferry.boxes["ann"] = notices(1, "11.40")
    for number, wait in ((1, 0.0), (2, STAYS_SECONDS - 60)):
        ferry.time += wait
        assert len(await ferry.new.look(number, "member")) == 1
        ferry.new.ended(number, well=True)
        assert mark(ferry).upto is None
    ferry.time += 120
    await ferry.new.look(3, "member")
    ferry.new.ended(3, well=True)
    assert mark(ferry).upto == "11.40"


async def test_nothing_new_is_no_line(ferry):
    ferry.boxes["ann"] = notices(0, newest="11.40")
    assert await ferry.new.look(1, "member") == []
    ferry.new.ended(1, well=True)
    assert mark(ferry).upto == "11.40"


async def test_an_account_that_fails_has_no_line(ferry):
    await ferry.link_box("work")
    ferry.boxes |= {"ann": notices(1, "11.40"), "work": ModuleFailed("timeout")}
    [line] = await ferry.new.look(1, "member")
    assert line.startswith("demo, ann@example.org: 1 new")
    await show(ferry, 1, new=True)
    ferry.new.ended(1, well=True)
    assert (mark(ferry, 1).upto, mark(ferry, 2).upto) == ("11.40", None)


async def test_each_account_has_a_mark_of_its_own(ferry):
    await ferry.link_box("work")
    ferry.boxes |= {"ann": notices(1, "11.40"), "work": notices(1, "7.9")}
    assert len(await ferry.new.look(1, "member")) == 2
    ferry.boxes["ann"] = notices(None, "11.39")
    await show(ferry, 1, new=True)
    ferry.new.ended(1, well=True)
    assert (mark(ferry, 1).upto, mark(ferry, 2).upto) == (None, "7.9")
    assert ("2-7.9", "ferry@example.org", "round", 1) in seen(ferry)


async def test_what_core_cut_was_not_shown(ferry):
    ferry.boxes["ann"] = notices(1, "11.40", text="a" * 20_000)
    await ferry.new.look(1, "member")
    await show(ferry, 1, new=True)
    ferry.new.ended(1, well=True)
    assert seen(ferry) == []
    assert mark(ferry).upto is None


async def test_what_they_took_out_is_not_even_asked(ferry):
    ferry.conn.execute("UPDATE round_pref SET without = ?", (json.dumps(["demo"]),))
    before = [len(one.calls) for one in ferry.made]
    assert await ferry.new.look(1, "member") == []
    assert [len(one.calls) for one in ferry.made] == before


async def test_the_persons_own_mark_stays_where_it_is(ferry):
    ferry.boxes["ann"] = notices(1, "11.40")
    await ferry.new.look(1, "member")
    await show(ferry, 1, new=True)
    ferry.new.ended(1, well=True)
    ferry.store.told("round-1", ferry.time)
    assert ferry.store.mark("demo", "member", 1).upto is None


async def test_their_own_turn_is_noted_only_while_they_have_the_rounds(ferry):
    ferry.boxes["ann"] = notices(1, "11.40")
    await ferry.look(new=True)
    assert seen(ferry) == [("11.40", "ferry@example.org", "turn", 0)]
    ferry.conn.execute("DELETE FROM module_seen")
    ferry.conn.execute("UPDATE round_pref SET on_since = NULL")
    await ferry.look(run="run-2", new=True)
    assert seen(ferry) == []


async def test_a_mark_of_an_earlier_time_of_the_rounds_holds_no_more(ferry):
    ferry.boxes["ann"] = notices(0, newest="11.40")
    await ferry.new.look(1, "member")
    ferry.new.ended(1, well=True)
    ferry.time += 10 * DAY
    ferry.conn.execute("UPDATE round_pref SET on_since = ?", (ferry.time,))
    assert (mark(ferry).upto, mark(ferry).at) == (None, ferry.time)


@pytest.mark.parametrize(
    ("things", "found"),
    [
        (({"id": "1.2", "from": "Ann <a@example.org>"},), [("1.2", None)]),
        (({"id": "1.2", "from": "a@" + "b" * 260},), [("1.2", None)]),
        (({"id": "1.2", "from": 5}, {"id": "1.3"}), [("1.2", None), ("1.3", None)]),
        (({"id": "one"}, "1.2", {"id": 12}, None), []),
        (tuple({"id": f"1.{n}"} for n in range(30)), [(f"1.{n}", None) for n in range(20)]),
    ],
)
def test_a_thing_is_a_number_and_an_address(things, found):
    assert things_of(Answer("", error=False, things=things)) == found


# ---- a link that the service refuses, and what the module is asked for Core itself (#638) ----------------------------
REFUSED = Answer("no", error=True, link_refused=True)


@pytest.fixture
def gone(ferry):
    ferry.gone = []
    ferry.hub.link_gone = lambda *told: ferry.gone.append(told)
    return ferry


async def test_the_first_refused_link_says_nothing_and_the_second_look_ends_it(gone):
    gone.boxes["ann"] = REFUSED
    assert await gone.new.look(1, "member") == []
    with pytest.raises(ToolRefused) as refusal:
        await show(gone, 1)  # the same look asks again
    assert "Go on without it" in str(refusal.value)
    assert gone.gone == []
    assert gone.store.accounts("demo", "member")
    assert await gone.new.look(2, "member") == []
    assert gone.gone == [("member", "Demo", "2:demo:1")]
    assert not gone.store.accounts("demo", "member")


async def test_a_link_that_worked_between_is_refused_for_the_first_time_again(gone):
    gone.boxes["ann"] = REFUSED
    await gone.new.look(1, "member")
    gone.boxes["ann"] = notices(0)
    await gone.new.look(2, "member")
    gone.boxes["ann"] = REFUSED
    await gone.new.look(3, "member")
    assert gone.gone == []


async def test_in_their_own_turn_a_refused_link_ends_at_once_as_ever(gone):
    gone.boxes["ann"] = REFUSED
    with pytest.raises(ToolRefused) as refusal:
        await gone.look()
    assert "demo_link" in str(refusal.value)
    assert gone.gone == []


async def test_one_of_two_accounts_is_named(gone):
    await gone.link_box("bob")
    gone.boxes |= {"ann": notices(0), "bob": REFUSED}
    for number in (1, 2):
        await show(gone, number)
    assert gone.gone == [("member", "Demo, bob@example.org", "2:demo:2")]


def ended(stand, number, state, why=None):
    stand.conn.execute(
        "INSERT INTO round(id, person_id, slot, state, why, queued_at) VALUES (?, 'member', ?, ?, ?, 0)",
        (number, str(number), state, why),
    )


@pytest.mark.parametrize(("state", "why"), [("failed", "no ending"), ("done", "refused")])
async def test_what_a_look_that_failed_has_seen_is_not_known(ferry, state, why):
    ferry.boxes["ann"] = notices(1, "11.39")
    ferry.new.saw("member", "demo", [("11.39", None)], 1)
    ended(ferry, 1, state, why)
    await show(ferry, 2)
    assert ferry.new.known("member", 2, "demo", "11.39") == ""


def found(stand, number, *told):
    """A look that ended with a find."""
    ended(stand, number, "running")
    stand.conn.execute("UPDATE round SET ending = 'bring' WHERE id = ?", (number,))
    for one in told:
        stand.conn.execute(
            "INSERT INTO round_matter(round_id, key, number, came, at) VALUES (?, ?, ?, 'told', 0)",
            (number, f"module:demo:{one}", one),
        )


async def test_after_a_find_what_she_only_saw_in_the_list_stays_new(ferry):
    ferry.boxes["ann"] = notices(2, "11.40", "11.39")
    await ferry.new.look(1, "member")
    found(ferry, 1, "11.40")
    await show(ferry, 1, new=True)
    ferry.new.ended(1, well=True)
    assert mark(ferry).upto is None
    ferry.conn.execute("UPDATE round SET state = 'done' WHERE id = 1")
    assert len(await ferry.new.look(2, "member")) == 1
    await show(ferry, 2, new=True)
    line = ferry.new.known("member", 2, "demo", "11.40 11.39")
    assert line == (
        "[Klepa: you told them of it already: 11.40; "
        "only passed by in a look that ended with another find, so not weighed yet: 11.39]\n"
    )
    ended(ferry, 2, "running")
    ferry.new.ended(2, well=True)  # this one ended with nothing: all of it was weighed
    assert mark(ferry).upto == "11.40"
    ferry.conn.execute("UPDATE round SET state = 'done' WHERE id = 2")
    await show(ferry, 3, new=True)
    assert ferry.new.known("member", 3, "demo", "11.39") == "[Klepa: seen in an earlier look: 11.39]\n"


async def test_after_a_find_on_all_that_was_new_the_mark_moves(ferry):
    ferry.boxes["ann"] = notices(1, "11.40")
    await ferry.new.look(1, "member")
    found(ferry, 1, "11.40")
    await show(ferry, 1, new=True)
    ferry.new.ended(1, well=True)
    assert mark(ferry).upto == "11.40"


async def test_finds_day_after_day_keep_a_letter_new_for_three_days_at_most(ferry):
    ferry.boxes["ann"] = notices(1, "11.40")
    for number, wait in ((1, 0.0), (2, STAYS_SECONDS - 60)):
        ferry.time += wait
        await ferry.new.look(number, "member")
        found(ferry, number)
        await show(ferry, number, new=True)
        ferry.new.ended(number, well=True)
        assert mark(ferry).upto is None
    ferry.time += 120
    await ferry.new.look(3, "member")
    found(ferry, 3)
    await show(ferry, 3, new=True)
    ferry.new.ended(3, well=True)
    assert mark(ferry).upto == "11.40"


async def test_what_is_known_already_stands_above_it(ferry):
    ended(ferry, 1, "done")
    ferry.boxes["ann"] = notices(2, "11.40", "11.39", "11.38")
    ferry.new.saw("member", "demo", [("11.40", None)], None)
    ferry.new.saw("member", "demo", [("11.40", None), ("11.39", None)], 1)
    await show(ferry, 2)
    line = ferry.new.known("member", 2, "demo", "11.40 11.39 11.38")
    assert line == "[Klepa: read together with them already: 11.40; seen in an earlier look: 11.39]\n"
    assert ferry.new.known("member", 2, "demo", "11.38") == ""


@pytest.mark.parametrize(
    ("things", "before"),
    [
        ([("11.40", "ferry@example.org")], False),
        ([("11.40", "ferry@example.org"), ("9.1", "ferry@example.org")], True),
        ([("11.40", "ferry@example.org"), ("9.1", "ferry@example.org.uk")], False),
        ([("9.1", "other@example.org")], None),  # not even the letter itself: the search finds other things
        ([], None),
    ],
)
async def test_whether_a_sender_wrote_before(ferry, monkeypatch, things, before):
    asked = []
    tool = {**ferry.store.get("demo").tools["look"], "news": True, "name": "look"}
    fields = {"from": {"type": "string"}, "count": {"type": "integer"}}
    tool["schema"] = {**tool["schema"], "properties": fields}
    module = replace(ferry.store.get("demo"), tools={"look": tool})
    monkeypatch.setattr(ferry.hub, "_usable", lambda person: [module])

    def says(process, args):
        asked.append(args)
        return Answer("x", error=False, things=tuple({"id": one, "from": sender} for one, sender in things))

    ferry.boxes["ann"] = says
    assert await ferry.hub.wrote_before("member", "demo", "11.40", "ferry@example.org") is before
    assert asked == [{"from": "ferry@example.org", "count": 20}]


async def test_a_module_that_cannot_look_for_a_sender_is_not_asked(ferry):
    assert await ferry.hub.wrote_before("member", "demo", "11.40", "ferry@example.org") is None
    assert await ferry.hub.wrote_before("owner", "demo", "11.40", "ferry@example.org") is None
