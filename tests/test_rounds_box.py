"""#638: what a look of one person may read, how it is shown, and what of it marks the look."""

import json
import re

import pytest

from helpers import OWNER, job_of
from klepa_core import keeping, rounds, search
from klepa_core.host.matter_tools import _saw_a_record
from klepa_core.host.tools import LINK_TOOLS, TOOLS, Caller, ToolRefused
from klepa_core.modules.process import Answer
from klepa_core.not_told import NOT_TOLD
from klepa_core.rounds import box, look, mark
from klepa_core.rounds.instruction import look_instruction
from klepa_core.rounds.store import on_since
from rounds_looking import looking as looking  # the fixture
from test_tools import issue, signed

OWN = [f"klepa__{name}" for name in look.OWN]
ENDS = ["klepa__bring", "klepa__leave", "klepa__look_again"]


def linked(home, *, without=()):
    home.conn.execute("UPDATE round_pref SET without = ?", (json.dumps(list(without)),))


def paper(home, name, text, person="owner", *, space="shared"):
    """A paper whose text was read."""
    home.paper(name, person, space=space)
    job_of(home.conn, name, "pdf", "done", text)
    search.index_names(home.conn, name, f"{name}.pdf", None)
    search.index_pages(home.conn, name, [text])
    return name


# ---- what is in the box ----------------------------------------------------------------------------------------------
async def test_a_look_has_its_own_tools_and_what_its_person_has_turned_on(looking):
    looking.modules.install("owner", cls="read")
    looking.modules.install("member", id="other", cls="query")
    await looking.begin()
    assert looking.told.tools == [*OWN, "klepa__module", "web_search", "klepa__ask_outside", *ENDS]
    assert looking.told.counted is True
    assert "demo_look(place: text" in looking.told.instruction
    assert "other_look" not in looking.told.instruction
    await looking.end()
    looking.conn.execute("INSERT INTO round_pref(person_id, on_since) VALUES ('member', 1)")
    await looking.begin("member")
    assert looking.told.tools == [*OWN, "klepa__module", "klepa__ask_outside", *ENDS]  # the search is not on for them
    assert "other_look(place: text" in looking.told.instruction
    assert "no such tool in this look" in await looking.refused("module", tool="demo_look", args='{"place": "x"}')
    assert "cannot be searched" in await looking.ask("harbour Potsdam")


async def test_without_modules_or_search_only_the_familys_own_things_are_left(looking):
    looking.look.searchers = ()
    await looking.begin()
    assert looking.told.tools == [*OWN, *ENDS]
    assert looking.told.instruction == look_instruction("English")
    assert "no modules" in await looking.refused("module", tool="demo_look", args="{}")


def test_what_is_worth_a_message_speaks_of_the_weather_of_a_trip():
    """She is told to look the weather up. Where no reason for a message named it, snow on a trip was left as not
    important (#1307)."""
    worth = look_instruction("English").partition("Worth a message, in this order:")[2].partition("\n\n")[0]
    first = worth.partition("2. ")[0]
    assert {"trip", "weather", "snow"} <= set(re.findall(r"\w+", first))
    assert "When unsure: silence." in worth


@pytest.mark.parametrize("out", ["demo", "web_search"])
async def test_what_they_took_out_is_not_in_it(looking, out):
    looking.modules.install("owner", cls="read")
    linked(looking, without=[out])
    await looking.begin()
    named = {"demo": "klepa__module", "web_search": "web_search"}
    assert set(named.values()) - set(looking.told.tools) == {named[out]}
    if out == "demo":
        assert "no such tool" in await looking.refused("module", tool="demo_look", args='{"place": "x"}')
        assert looking.modules.made == [] or not looking.modules.made[-1].calls
    else:
        assert "cannot be searched" in await looking.ask("harbour Potsdam")


async def test_what_changes_something_is_never_in_it(looking):
    looking.modules.install("owner", cls="read")
    await looking.begin()
    row = json.loads(looking.conn.execute("SELECT tools FROM module").fetchone()[0])
    for cls in ("write", "send", "anything"):
        row["look"]["class"] = cls
        looking.conn.execute("UPDATE module SET tools = ?", (json.dumps(row),))
        assert looking.hub.for_round("owner", ()) == {}
    for tool in ("demo_link", "demo_unlink", "links_look"):
        assert "no such tool" in await looking.refused("module", tool=tool, args="{}")


async def test_no_other_tool_of_cores_answers_a_look(looking):
    await looking.begin()
    others = {tool.name for tool in TOOLS} - look.LOOK_TOOLS - {*LINK_TOOLS}
    assert {"remember", "forget", "remind", "new_matter"} & others
    for name in [*sorted(others), "places", "pick", "when_it_matters", "questions"]:
        assert "this step may only call" in await looking.refused(name)
    assert looking.row()["calls"] == 0


@pytest.mark.parametrize("tool", ["remembered", "ask_outside"])
async def test_a_persons_turn_has_none_of_the_looks_own(looking, tool):
    issue(looking.conn, OWNER, "run-1", expires=looking.now[0] + 600)
    with pytest.raises(ToolRefused, match="only a step of the rounds"):
        looking.box.call(tool, signed(tool, {"words": "x"}, "run-1", "call_1"))


async def test_a_modules_answer_and_what_it_showed_are_the_rounds(looking):
    looking.modules.install("owner", cls="read")
    looking.modules.says = Answer(
        "a letter", error=False, items=("7.1",), things=({"id": "7.1", "from": "a@example.org"},)
    )
    await looking.begin()
    assert "a letter" in (await looking.demo()).text
    row = looking.conn.execute("SELECT seen_by, round_id FROM module_seen").fetchone()
    assert tuple(row) == ("round", looking.round)


# ---- plans -----------------------------------------------------------------------------------------------------------
async def test_matters_keep_the_numbers_of_the_picture_and_go_on_with_them(looking):
    near = looking.plan("trip to Lisbon", "2027-01-14")
    far = looking.plan("regatta on the lake", "2027-08-20")
    text = await looking.begin()
    assert "\n1. trip to Lisbon" in text
    assert "regatta" not in text
    found = (await looking.call("matters"))["found"]
    assert [line.partition(",")[0] for line in found] == ["1. trip to Lisbon", "2. regatta on the lake"]
    assert (await looking.call("matters", query="regatta"))["found"] == found[1:]
    keys = dict(looking.conn.execute("SELECT number, key FROM round_matter"))
    assert keys == {"1": f"item:{near}", "2": f"item:{far}"}
    assert not looking.marked


async def test_a_plan_that_is_not_in_their_words_is_a_field_until_it_is_opened(looking):
    looking.plan("Gala of Mr Zebra in the opera", "2027-01-14", said=False)
    text = await looking.begin()
    assert "Zebra" not in text
    [line] = (await looking.call("matters"))["found"]
    assert "Zebra" not in line
    assert not looking.marked
    opened = await looking.call("matters", id="1")
    assert "Gala of Mr Zebra in the opera" in opened["matter"]
    assert looking.marked
    came = looking.conn.execute("SELECT came FROM round_matter WHERE number = '1'").fetchone()[0]
    assert came == "looked"


async def test_a_word_that_only_stands_in_what_is_hidden_marks_the_look(looking):
    looking.plan("Gala of Mr Zebra in the opera", "2027-01-14", said=False)
    await looking.begin()
    assert (await looking.call("matters", query="giraffe"))["found"] == []
    assert not looking.marked
    [line] = (await looking.call("matters", query="zebra"))["found"]
    assert "Zebra" in line
    assert looking.marked


async def test_what_the_person_keeps_marks_and_what_another_keeps_is_not_there(looking):
    looking.plan("telescope for Tom", "2027-01-14", "member", space="personal:member")
    mine = looking.plan("present for Nora", "2027-01-15", space="personal:owner")
    await looking.begin()
    told = await looking.call("matters")
    assert "telescope" not in json.dumps(told)
    assert "more" not in told
    keys = [row[0] for row in looking.conn.execute("SELECT key FROM round_matter")]
    assert keys == [f"item:{mine}"]


@pytest.mark.parametrize("params", [{"added": True}, {"id": "9"}, {"id": "f1"}])
async def test_a_look_opens_only_what_it_was_shown(looking, params):
    looking.plan("trip to Lisbon", "2027-01-14")
    await looking.begin()
    await looking.refused("matters", **params)
    assert not looking.marked


async def test_a_plan_that_went_meanwhile_is_gone(looking):
    item = looking.plan("trip to Lisbon", "2027-01-14")
    await looking.begin()
    looking.conn.execute("UPDATE item SET created_by = 'member' WHERE id = ?", (item,))
    assert await looking.refused("matters", id="1") == box.GONE


# ---- facts and what was said -----------------------------------------------------------------------------------------
async def test_recall_gives_the_familys_words_and_does_not_mark(looking):
    looking.fact("The boat needs a new rope", days_ago=40)
    looking.fact("Nora likes green tiles", person="member", days_ago=3)
    await looking.begin()
    found = (await looking.call("recall"))["found"]
    assert [line.split(". ")[1].split(" (")[0] for line in found] == ["Nora likes green tiles",
                                                                      "The boat needs a new rope"]  # fmt: skip
    assert "(Nora, " in found[0]
    assert (await looking.call("recall", about="rope"))["found"] == found[1:]
    assert not looking.marked


async def test_a_fact_of_a_paper_is_a_field_until_it_is_opened(looking):
    paper(looking, "contract", "The Zebra contract ends in June")
    looking.fact("The Zebra contract ends in June", paper="contract")
    await looking.begin()
    found = (await looking.call("recall"))["found"]
    assert "Zebra" not in json.dumps(found)
    assert not looking.marked
    if found:
        opened = await looking.call("matters", id=found[0].partition(".")[0])
        assert "Zebra" in opened["matter"]
        assert looking.marked


@pytest.mark.parametrize("tool", ["recall", "remembered"])
async def test_a_password_is_in_none_of_it(looking, tool):
    looking.fact("The password of the router is Zebra-77-lamp", days_ago=30)
    await looking.begin()
    words = {"about": "router"} if tool == "recall" else {"words": "router"}
    assert (await looking.call(tool, **words))["found"] == []


async def test_remembered_finds_their_days_and_what_the_family_told(looking):
    note = looking.note("One day I want to hear fado live. What a day!", "2026-11-02")
    looking.note("Nora wants to hear fado too", "2026-11-03", "member")
    looking.fact("The fado bar is near the river", days_ago=10)
    await looking.begin()
    found = (await looking.call("remembered", words="fado"))["found"]
    assert len(found) == 2  # the note of another member's agent is not this person's
    assert "fado bar" in found[0]
    assert "One day I want to hear fado live." in found[1]
    number = found[1].partition(".")[0]
    assert looking.conn.execute("SELECT key FROM round_matter WHERE number = ?", (number,)).fetchone()[0] == note
    assert not looking.marked
    assert "word or two" in await looking.refused("remembered", words=" ")


async def test_what_they_keep_from_the_others_marks_when_it_is_said(looking):
    key = looking.fact("Nora gets a telescope for her birthday", days_ago=20)
    looking.keep(key, "owner")
    looking.note("Nora gets a telescope for her birthday", "2026-11-02")
    await looking.begin()
    found = await looking.call("remembered", words="telescope")
    assert found["found"]
    assert looking.marked


async def test_what_another_member_keeps_or_the_family_forgot_leaves_no_trace(looking):
    kept = looking.fact("Tom gets a telescope for his birthday", person="member", days_ago=20)
    looking.keep(kept, "member")
    gone = looking.fact("The telescope club meets on Mondays", days_ago=15)
    looking.forget(gone)
    await looking.begin()
    for tool, words in (("recall", {"about": "telescope"}), ("remembered", {"words": "telescope"}),
                        ("matters", {"query": "telescope"}), ("search", {"query": "telescope"})):  # fmt: skip
        assert await looking.call(tool, **words) == {"found": []}
    assert not looking.marked


# ---- papers ----------------------------------------------------------------------------------------------------------
async def test_a_paper_that_is_found_marks_and_is_read_by_its_number(looking):
    paper(looking, "contract", "The Zebra contract ends in June")
    await looking.begin()
    assert (await looking.call("search", query="giraffe")) == {"found": []}
    assert not looking.marked
    [found] = (await looking.call("search", query="zebra"))["found"]
    assert (found["id"], found["name"]) == ("p1", "contract.pdf")
    assert looking.marked
    page = await looking.call("get", id="p1")
    assert page["text"] == "The Zebra contract ends in June"
    assert looking.row()["bytes"] == len("The Zebra contract ends in June")
    assert looking.marks.left(looking.round) == mark.BYTES - looking.row()["bytes"]


@pytest.mark.parametrize("ident", ["contract", "p9", "1"])
async def test_a_paper_is_read_only_after_it_was_found(looking, ident):
    paper(looking, "contract", "The Zebra contract ends in June")
    looking.plan("trip to Lisbon", "2027-01-14")
    await looking.begin()
    assert await looking.refused("get", id=ident) == box.NO_PAPER


async def test_a_paper_of_another_member_is_not_there(looking):
    paper(looking, "contract", "The Zebra contract ends in June", "member", space="personal:member")
    await looking.begin()
    assert await looking.call("search", query="zebra") == {"found": []}


async def test_what_another_keeps_out_of_a_paper_is_left_out_without_a_word(looking):
    paper(looking, "list", "Bread and milk for Monday\nTelescope for Tom, a surprise\nEggs for the cake", "member")
    quote = "Telescope for Tom, a surprise"
    key = looking.fact(quote, person="member", paper="list", space="personal")
    kept = keeping.keep(looking.conn, "member", key, looking.now[0])
    keeping.said(looking.conn, kept, (quote, quote, None, None, None), looking.now[0], record="list", page=1)
    await looking.begin()
    assert await looking.call("search", query="telescope") == {"found": []}
    found = (await looking.call("search", query="milk"))["found"]
    said = json.dumps([found, [await looking.call("get", id=one["id"]) for one in found]])
    assert "Bread and milk for Monday" in said
    assert "elescope" not in said
    assert NOT_TOLD not in said
    assert "not_told" not in said


async def test_nothing_of_a_looks_reading_is_the_persons_own_session(looking):
    """What a look saw was not shown to the person: a later question whether they know it must not say yes."""
    looking.modules.install("owner", cls="read")
    paper(looking, "contract", "The Zebra contract ends in June")
    await looking.begin()
    await looking.demo()
    await looking.call("search", query="zebra")
    await looking.call("get", id="p1")
    assert looking.conn.execute("SELECT COUNT(*) FROM module_call").fetchone()[0] == 1
    assert _saw_a_record(looking.box, Caller("run-9", "owner", OWNER, ("shared", "personal:owner"))) is False


def test_the_two_lists_of_tools_are_what_a_look_may_call():
    assert set(look.LOOK_TOOLS) <= {*rounds.TOOLS, *rounds.BOX}
    assert set(rounds.TOOLS) - set(look.LOOK_TOOLS) == {"places", "pick", "when_it_matters", "questions"}


async def test_the_mode_is_on_for_who_turned_it_on(looking):
    assert on_since(looking.conn, "owner") == 1
    assert on_since(looking.conn, "member") is None
