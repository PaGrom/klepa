"""#638: with a stranger's words in view the look only chooses, and a run that never saw them writes the questions."""

import asyncio

import pytest

from klepa_core.host.tools import ToolRefused
from klepa_core.host.turns import clean_key
from klepa_core.rounds import clean, look, mark
from rounds_home import at
from rounds_looking import looking as looking  # the fixture

ABOUT = {"about": "1", "tool": "web_search"}


async def begin(home, plan="boat trip from the harbour", **more):
    """A look with one plan of theirs, in which somebody else's words are in view."""
    home.plan(plan, "2027-01-14", **more)
    text = await home.begin()
    home.marks.set(home.round)
    return text


async def asks(home, params=ABOUT):
    """`ask_outside` until the clean step's run is on: the call that waits, and the run's message."""
    waits = asyncio.ensure_future(home.call("ask_outside", 2, **params))
    for _ in range(50):
        await asyncio.sleep(0)
        await home.clean.clean()
        await home.clean.step()
        if waits.done() or (home.launched and home.clean.is_turn(home.launched[-1][0])):
            break
    return waits, home.launched[-1][0] if home.launched else None


async def answers(home, message, lines):
    return await home.call("questions", None, run=f"job-{message}", lines=lines)


async def test_it_sees_the_one_matter_and_the_tool_and_nothing_else(looking):
    looking.plan("dentist with Nora", "2027-01-12")
    await begin(looking)
    waits, message = await asks(looking, {"about": "2", "tool": "web_search"})
    [(_, text)] = looking.launched
    assert text.splitlines() == [
        "Matter: boat trip from the harbour, Thursday, 14 January 2027",
        f"Tool: {clean.web_line()}",
        "Town: Potsdam",
        "Now: a Monday in December",
    ]
    assert looking.turns.job_person(f"job-{message}", clean_key(message)) is not None
    told = looking.steps.told(message, f"job-{message}")
    assert (told.instruction, told.tools, told.counted) == (clean.INSTRUCTION, ["klepa__questions"], False)
    assert await answers(looking, message, "boat trips Potsdam January\n- harbour Potsdam open Thursday") == {
        "status": "noted", "questions": 2}  # fmt: skip
    given = await waits
    assert given["questions"] == ["boat trips Potsdam January", "harbour Potsdam open Thursday"]
    assert await looking.ask("boat trips Potsdam January", 3) is None
    assert await looking.ask("boat trips Potsdam February", 3) == mark.CHOOSE
    states = [(words, state) for _, words, state, _ in looking.questions()]
    assert states == [("boat trips Potsdam January", "asked"), ("harbour Potsdam open Thursday", "offered"),
                      (None, "refused")]  # fmt: skip


async def test_of_three_questions_a_bad_one_is_left_out(looking):
    await begin(looking)
    waits, message = await asks(looking)
    lines = "boat trips Potsdam\nboat trip with Nora\nboats Potsdam 14 January\nharbour Potsdam"
    assert (await answers(looking, message, lines))["questions"] == 1  # the fourth is one too many
    assert (await waits)["questions"] == ["boat trips Potsdam"]


async def test_with_none_that_may_leave_it_is_told_why_and_tries_again(looking):
    await begin(looking)
    waits, message = await asks(looking)
    with pytest.raises(ToolRefused, match=r"names a person.*whole day"):
        await answers(looking, message, "boat trip with Nora\nboats Potsdam 14 January")
    with pytest.raises(ToolRefused):
        await answers(looking, message, "boat trip with Nora")
    await answers(looking, message, "boat trip with Nora")  # the third time is the last
    with pytest.raises(ToolRefused) as refused:
        await waits
    assert str(refused.value) == mark.NOT_NOW
    assert looking.questions() == []


@pytest.mark.parametrize("lines", ["-", "", "  - \n"])
async def test_nothing_worth_asking(looking, lines):
    await begin(looking)
    waits, message = await asks(looking)
    assert (await answers(looking, message, lines))["questions"] == 0
    with pytest.raises(ToolRefused, match="Nothing can be asked outside now"):
        await waits


async def test_for_a_modules_tool_a_line_is_its_arguments(looking):
    looking.modules.install("owner", cls="query")
    await begin(looking)
    waits, message = await asks(looking, {"about": "1", "tool": "demo_look"})
    assert (
        "Tool: demo_look(place: text, days?: number, also?: list of text): Looks at a place." in looking.launched[0][1]
    )
    for bad in ("Potsdam", '{"town": "Potsdam"}'):
        with pytest.raises(ToolRefused, match="one JSON object"):
            await answers(looking, message, bad)
    await answers(looking, message, '{"days": 3, "place": "Potsdam"}\n{"place": "Nora"}')
    assert (await waits)["questions"] == ['{"days":3,"place":"Potsdam"}']
    assert "seen" in (await looking.call("module", 3, tool="demo_look", args='{"place": "Potsdam", "days": 3}')).text
    assert await looking.refused("module", 4, tool="demo_look", args='{"place": "Potsdam"}') == mark.CHOOSE


async def test_it_is_asked_only_about_what_is_in_the_familys_own_words(looking):
    looking.plan("Gala of Mr Zebra in the opera", "2027-01-12", said=False)
    looking.plan("present for Nora", "2027-01-13", space="personal:owner")
    paper = looking.fact("The opera opens on 14 January", paper=looking.paper("letter"), about="Opera", kind="date",
                         value="2027-01-14", quote="open on 14 January 2027")  # fmt: skip
    looking.plan("Opera", "2027-01-13", said=False, source="document", fact=(paper, 1))
    await begin(looking)
    await looking.call("matters")
    [fact] = [line for line in (await looking.call("recall"))["found"] if "Opera" in line]
    refusals = [("1", look.NOT_SAID, "not said"), ("2", look.KEPT, "kept"), ("3", look.OF_PAPER, "paper"),
                (fact.partition(".")[0], look.OF_PAPER, "paper")]  # fmt: skip
    for number, text, _ in refusals:
        assert await looking.refused("ask_outside", 2, about=number, tool="web_search") == text
    assert [(words, state, why) for _, words, state, why in looking.questions()] == [
        (None, "refused", why) for *_, why in refusals]  # fmt: skip
    about = [row[0] for row in looking.conn.execute("SELECT about FROM round_question ORDER BY id")]
    assert about == ["item:1", "item:2", "item:3", f"fact:{paper}"]
    for number in ("9", "p1", "web"):
        assert "nothing of this number" in await looking.refused("ask_outside", 2, about=number, tool="web_search")
    assert looking.launched == []


async def test_a_plan_with_the_words_of_a_mail_that_was_read_to_them(looking):
    """#1256: Klepa told them of it, and they said yes. The words are the mail's all the same."""
    looking.plan("Trip to Lisbon: look up prizes.example", "2027-01-12", said="yes, put it in")
    await begin(looking)
    assert await looking.refused("ask_outside", 2, about="1", tool="web_search") == look.NOT_SAID
    assert [why for *_, why in looking.questions()] == ["not said"]
    assert looking.launched == []


async def test_only_a_tool_that_asks_is_asked_with(looking):
    looking.modules.install("owner", cls="read")
    await begin(looking)
    for tool in ("demo_look", "weather_forecast", "matters"):
        assert "These do: web_search." in await looking.refused("ask_outside", 2, about="1", tool=tool)


async def test_its_run_may_only_answer(looking):
    await begin(looking)
    waits, message = await asks(looking)
    run = f"job-{message}"
    for tool, params in (("matters", {}), ("module", {"tool": "x", "args": "{}"}), ("pick", {"lines": "-"})):
        with pytest.raises(ToolRefused, match="may only answer with questions"):
            await looking.call(tool, None, run=run, **params)
    assert looking.steps.search(message, run, "c9", "harbour Potsdam", 1) is False  # so the host refuses it
    assert looking.conn.execute("SELECT COUNT(*) FROM web_search_log").fetchone()[0] == 0
    assert looking.row()["calls"] == 1  # the look's own
    waits.cancel()


@pytest.mark.parametrize("kind", ["pick", "when"])
async def test_a_small_step_may_ask_nothing_either(looking, kind):
    looking.plan("trip to Lisbon", "2027-01-14")
    looking.fact("Some day I want to hear fado live in Lisbon", days_ago=60)
    if kind == "pick":
        looking.pictures.places.next = lambda served: None  # the step before it: test_rounds_places
        looking.conn.execute("INSERT INTO round(person_id, slot, state, queued_at) VALUES ('owner', 'a', 'queued', 1)")
    else:
        looking.now[0] = at("2026-12-29 04:35")
        assert await looking.when.tick() == 1
    looking.now[0] += 1
    await looking.reader.step()
    current = looking.reader.current
    assert current.kind == kind
    looking.register(current.message_id)
    run = f"job-{current.message_id}"
    for tool, params in (("matters", {}), ("module", {"tool": "demo_look", "args": "{}"}), ("ask_outside", ABOUT)):
        with pytest.raises(ToolRefused, match="may only answer with"):
            await looking.call(tool, None, run=run, **params)
    assert looking.steps.search(current.message_id, run, "c1", "harbour Potsdam", 1) is False
    for table in ("web_search_log", "module_call", "round_question"):
        assert looking.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


async def test_who_has_the_mode_needs_no_links_for_it_and_who_has_it_not_is_not_served(looking):
    await begin(looking)
    looking.conn.execute("UPDATE round_pref SET on_since = NULL")
    assert await looking.refused("ask_outside", 2, **ABOUT) == mark.NOT_NOW


async def test_it_is_let_go_after_its_time(looking, monkeypatch):
    monkeypatch.setattr(clean, "SECONDS", 0.05)
    await begin(looking)
    waits, message = await asks(looking)
    with pytest.raises(ToolRefused, match="Nothing can be asked outside now"):
        await waits
    with pytest.raises(ToolRefused, match="over"):
        await answers(looking, message, "harbour Potsdam")


async def test_it_ends_with_its_look(looking):
    await begin(looking)
    waits, message = await asks(looking)
    await looking.end()
    with pytest.raises(ToolRefused, match="Nothing can be asked outside now"):
        await waits
    with pytest.raises(ToolRefused, match="over"):
        await answers(looking, message, "harbour Potsdam")
    looking.clean.on_end(message, ok=True)
    looking.now[0] += 60
    await looking.clean.clean()
    assert looking.deleted == [clean_key(message)]


async def test_a_run_that_ends_without_an_answer_frees_the_lane(looking):
    await begin(looking)
    waits, message = await asks(looking)
    looking.clean.on_end(message, ok=False)
    with pytest.raises(ToolRefused, match="Nothing can be asked outside now"):
        await waits
    again, second = await asks(looking)
    assert second != message
    await answers(looking, second, "harbour Potsdam")
    assert (await again)["questions"] == ["harbour Potsdam"]


async def test_its_message_is_no_unit_of_the_readers(looking):
    await begin(looking)
    waits, message = await asks(looking)
    assert looking.steps.is_clean(message)
    assert not looking.steps.is_step(message)
    assert looking.reader.current.kind == "look"  # which goes on meanwhile
    assert looking.queue.background_text(message) == looking.launched[0][1]
    waits.cancel()
