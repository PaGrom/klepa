"""#638: what may leave the Mac in a look, and when a stranger's words are in view of it."""

import pytest

from klepa_core.modules.store import SEARCH_BYTES
from klepa_core.rounds import mark
from rounds_looking import looking as looking  # the fixture

HARBOUR = "is the harbour of Potsdam open in January"


async def test_a_question_in_her_own_words_leaves_while_only_own_things_are_in_view(looking):
    looking.plan("boat trip from the harbour", "2027-01-14")
    await looking.begin()
    await looking.call("matters")
    assert not looking.marked
    assert await looking.ask(HARBOUR, step=2) is None
    assert looking.questions() == [("web_search", HARBOUR, "asked", None)]


@pytest.mark.parametrize(("words", "said"), [
    ("birthday present for Nora", "names a person"),
    ("concert Quaxley Potsdam", "names a person"),
    ("Potsdam harbour 14 January", "whole day"),
    ("Potsdam harbour 14.01.2027", "whole day"),
    ("boat trips under 40 euro Potsdam", "sum of money"),
    ("opening hours Harbour Street 12 Potsdam", "street with a number"),
    ("who is anna@example.org", "address"),
    ("x " * 120, ""),
])  # fmt: skip
async def test_what_may_not_leave_is_refused_with_its_reason_and_counted(looking, words, said):
    await looking.begin()
    answer = await looking.ask(words)
    assert answer is not None
    assert said in answer
    [(tool, kept, state, why)] = looking.questions()
    assert (tool, kept, state) == ("web_search", None, "refused")  # its words are not kept
    assert why
    assert not looking.marked
    assert looking.conn.execute("SELECT COUNT(*) FROM web_search_log").fetchone()[0] == 0
    assert await looking.ask(HARBOUR, step=2) is None  # and she may ask again in other words


async def test_a_person_klepa_knows_is_a_name_too(looking):
    looking.fact("Ingeborg waters the plants while we are away", about="Ingeborg", paper=None)
    looking.conn.execute("UPDATE entity SET type = 'person'")
    await looking.begin()
    assert "names a person" in await looking.ask("flowers for Ingeborg Potsdam")


async def test_nothing_leaves_while_the_names_are_not_known(looking):
    looking.people = None
    await looking.begin()
    assert await looking.ask(HARBOUR) == mark.NOT_NOW


async def test_the_questions_of_one_step_leave_together_and_the_next_steps_do_not(looking):
    await looking.begin()
    for n in range(5):
        assert await looking.ask(f"{HARBOUR} {'x' * (n + 1)}", step=1) is None
    assert looking.marked
    assert await looking.ask(f"{HARBOUR} later", step=2) == mark.CHOOSE  # nobody ever told Core of an answer


async def test_a_reading_marks_at_once(looking):
    looking.modules.install("owner", cls="read")
    await looking.begin()
    assert "seen" in (await looking.demo(step=1)).text
    assert await looking.ask(HARBOUR, step=1) == mark.CHOOSE


async def test_a_question_that_came_first_has_gone_already(looking):
    looking.modules.install("owner", cls="read")
    await looking.begin()
    assert await looking.ask(HARBOUR, step=1) is None
    await looking.demo(step=1)
    assert await looking.ask(f"{HARBOUR} too", step=1) == mark.CHOOSE


@pytest.mark.parametrize("step", [None, 0, 2])
async def test_a_call_without_its_step_or_with_an_earlier_one_counts_as_after_the_mark(looking, step):
    await looking.begin()
    await looking.call("matters", 3)
    assert not looking.marked
    assert await looking.ask(HARBOUR, step=step) == mark.CHOOSE


async def test_a_module_that_asks_goes_by_the_same_rules(looking):
    looking.modules.install("owner", cls="query")
    await looking.begin()
    assert "names a person" in await looking.refused("module", tool="demo_look", args='{"place": "Nora"}')
    assert "seen" in (await looking.demo("Potsdam")).text
    assert looking.marked
    assert looking.questions()[-1] == ("demo_look", '{"place":"Potsdam"}', "asked", None)
    assert await looking.refused("module", 2, tool="demo_look", args='{"place": "Berlin"}') == mark.CHOOSE
    assert [args for _, args in looking.modules.made[-1].calls] == [{"place": "Potsdam"}]


async def test_a_day_may_stand_in_a_field_of_its_own(looking):
    looking.modules.install("owner", cls="query")
    await looking.begin()
    assert "seen" in (await looking.demo("2027-01-14")).text
    assert "whole day" in await looking.refused("module", tool="demo_look", args='{"place": "ferry 2027-01-14"}')


async def test_every_text_of_the_arguments_is_checked(looking):
    looking.modules.install("owner", cls="query")
    await looking.begin()
    args = '{"place": "Potsdam", "also": ["museum", "Nora"]}'
    assert "names a person" in await looking.refused("module", tool="demo_look", args=args)


async def test_the_mark_holds_for_a_later_attempt(looking):
    await looking.begin()
    assert await looking.ask(HARBOUR, step=7) is None
    looking.again()
    assert await looking.ask(f"{HARBOUR} too", step=1) == mark.CHOOSE


async def test_an_attempt_that_was_cut_before_the_mark_leaves_the_next_one_free(looking):
    await looking.begin()
    await looking.call("matters", 7)
    looking.again()
    assert await looking.ask(HARBOUR, step=1) is None


async def test_with_the_mark_only_the_very_words_that_were_offered_leave_once(looking):
    await looking.begin()
    looking.marks.set(looking.round)
    looking.marks.offer(looking.round, "web_search", "item:1", HARBOUR)
    assert await looking.ask(f"{HARBOUR} now", step=2) == mark.CHOOSE
    looking.modules.install("owner", cls="query")
    assert await looking.refused("module", 2, tool="demo_look", args='{"place": "x"}') == mark.CHOOSE
    assert await looking.ask(HARBOUR, step=2) is None
    assert await looking.ask(HARBOUR, step=3) == mark.CHOOSE


async def test_a_search_asked_for_twice_under_one_call_counts_once(looking):
    await looking.begin()
    assert await looking.ask(HARBOUR, call="c1") is None
    assert await looking.ask(HARBOUR, call="c1") is None
    assert len(looking.questions()) == 1
    assert looking.row()["calls"] == 1


async def test_ten_questions_and_twenty_five_calls_are_the_most(looking, monkeypatch):
    await looking.begin()
    monkeypatch.setattr("klepa_core.host.websearch.ROUND_RUN_LIMIT", 100)
    for n in range(mark.QUESTIONS):
        assert await looking.ask(f"{HARBOUR} {'x' * (n + 1)}") is None
    assert await looking.ask(HARBOUR) == mark.ENOUGH_QUESTIONS
    for _ in range(mark.CALLS - mark.QUESTIONS - 1):
        await looking.call("matters")
    assert await looking.refused("matters") == mark.ENOUGH_CALLS
    assert await looking.ask(HARBOUR) == mark.ENOUGH_CALLS


async def test_outside_text_has_its_most(looking):
    looking.modules.install("owner", cls="read")
    await looking.begin()
    looking.conn.execute("UPDATE round SET bytes = ?", (mark.BYTES,))
    assert await looking.refused("module", tool="demo_look", args='{"place": "x"}') == mark.ENOUGH_TEXT
    assert await looking.ask(HARBOUR) == mark.ENOUGH_TEXT


async def test_a_gateway_that_counts_no_steps_leaves_no_question_open(looking):
    """Every call is signed with 0 when the host names the model's requests in another way."""
    await looking.begin()
    assert await looking.ask(HARBOUR, step=0) == mark.CHOOSE
    assert looking.questions() == [("web_search", None, "refused", "mark")]


async def test_what_searches_found_counts_as_outside_text(looking):
    await looking.begin()
    before = looking.marks.left(looking.round)
    assert await looking.ask(HARBOUR) is None
    assert before - looking.marks.left(looking.round) == SEARCH_BYTES


async def test_an_address_the_family_has_stays_at_home_without_the_word_street(looking):
    looking.fact("Our flat is at Zmaj Jovina 4", kind="address", value="Zmaj Jovina 4")
    await looking.begin()
    assert "street with a number" in await looking.ask("parking Jovina 4")
    assert await looking.ask("parking Jovina market") is None


async def test_a_refusal_tells_of_no_address_that_another_keeps_or_the_family_forgot(looking):
    kept = looking.fact("Tom's flat is at Dunavska 7", person="member", kind="address", value="Dunavska 7", days_ago=20)
    looking.keep(kept, "member")
    gone = looking.fact("The garage is at Futoska 9", kind="address", value="Futoska 9", days_ago=15)
    looking.forget(gone)
    await looking.begin()
    assert await looking.ask("parking Dunavska 7") is None
    assert await looking.ask("parking Futoska 9") is None


async def test_a_refusal_tells_of_nobody_whom_only_a_kept_or_a_forgotten_fact_names(looking):
    def of(name, person="owner"):
        key = looking.fact(f"{name} teaches the cello", person=person, about=name, days_ago=20)
        looking.conn.execute("UPDATE entity SET type = 'person' WHERE name = ?", (name,))
        return key

    looking.keep(of("Wilhelmina", "member"), "member")
    looking.forget(of("Bartholomew"))
    of("Ferdinand")
    await looking.begin()
    assert await looking.ask("cello lessons Wilhelmina") is None
    assert await looking.ask("cello lessons Bartholomew") is None
    assert "somebody's name" in await looking.ask("cello lessons Ferdinand")


async def test_after_its_five_minutes_a_look_may_do_nothing(looking):
    await looking.begin()
    looking.now[0] += mark.SECONDS
    assert await looking.refused("matters") == mark.OVER
    assert await looking.ask(HARBOUR) == mark.OVER


async def test_the_looks_leave_the_last_part_of_the_month_to_the_people(looking):
    looking.searches.month = 10
    looking.conn.executemany(
        "INSERT INTO web_search_log(person_id, run_id, tool_call_id, query, day, at) VALUES ('member', ?, 'c', 'x', "
        "'2026-12-20', ?)", [(f"run-{n}", looking.now[0] - 86400) for n in range(8)],
    )  # fmt: skip
    await looking.begin()
    assert "web_search" not in looking.told.tools
    assert "cannot be searched" in await looking.ask(HARBOUR)
    assert looking.searches.ask("owner", "run-own", "c1", "museum in Potsdam") is None


async def test_a_looks_searches_are_not_the_persons_own(looking):
    await looking.begin()
    assert await looking.ask(HARBOUR) is None
    assert looking.searches.today("owner") == 0
    assert looking.searches.in_month() == 1


async def test_who_has_no_search_has_none_in_a_look(looking):
    looking.look.searchers = ()
    await looking.begin()
    assert "web_search" not in looking.told.tools
    assert "cannot be searched" in await looking.ask(HARBOUR)
