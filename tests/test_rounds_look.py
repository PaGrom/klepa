"""#638: a look as a unit of the reader: when it begins, what it is given, and what is left of it when it ends."""

import asyncio
import json

import pytest

from klepa_core.host.reader import BLOCKED
from klepa_core.modules.process import Answer, ModuleFailed
from klepa_core.rounds import mark
from klepa_core.rounds.clock import LATE_SECONDS
from klepa_core.rounds.pick import UNSERVED_SECONDS
from rounds_home import at
from rounds_looking import looking as looking  # the fixture


async def test_a_look_is_given_the_picture_of_now_on_the_rounds_agent(looking):
    looking.plan("trip to Lisbon", "2027-01-14")
    text = await looking.begin()
    assert text.startswith("Now: Monday, 28 December 2026, 11:00. The person: Tom. Home: Potsdam.")
    assert "\n1. trip to Lisbon, Thursday, 14 January 2027" in text
    assert looking.launches[-1][0] == f"agent:rounds:klepa-job:{looking.message}"
    row = looking.row()
    assert (row["state"], row["host_message_id"], row["run_id"], row["attempts"]) == (
        "running", looking.message, looking.run, 1)  # fmt: skip
    looking.plan("regatta on the lake", "2027-01-15")
    assert looking.queue.background_text(looking.message) == text  # the host asks again: the same numbers


async def test_a_look_that_ended_is_done_and_the_next_begins(looking):
    looking.plan("trip to Lisbon", "2027-01-14")
    await looking.begin()
    first = looking.round
    await looking.end()
    assert looking.row()["state"] == "done"
    assert await looking.ask("harbour Potsdam") is False  # it is over
    await looking.begin()
    assert looking.round != first


async def test_a_look_follows_its_picking_step(looking):
    looking.plan("trip to Lisbon with Nora", "2027-01-14")
    looking.fact("Some day I want to hear fado live in Lisbon", days_ago=60)
    await looking.placed("-", whole=False)
    await looking.reader.step()
    picking = looking.reader.current
    assert picking.kind == "pick"
    looking.register(picking.message_id)
    await looking.call("pick", None, run=f"job-{picking.message_id}", lines="1: 1")
    looking.reader.on_reply(picking.message_id, True, None)
    for _ in range(5):
        await looking.reader.step()
        await asyncio.sleep(0.01)
    current = looking.reader.current
    assert (current.kind, current.reading_id) == ("look", 1)
    assert current.message_id != picking.message_id
    assert "fado live in Lisbon" in looking.launches[-1][1]
    assert looking.steps.told(current.message_id, "job-x").counted


@pytest.mark.parametrize(("ok", "state"), [(True, "done"), (False, "failed")])
async def test_its_marks_of_what_is_new_move_only_when_it_ended_well(looking, monkeypatch, ok, state):
    ended = []
    monkeypatch.setattr(looking.news, "ended", lambda number, well: ended.append((number, well)))
    await looking.begin()
    await looking.end(ok)
    assert looking.row()["state"] == state
    assert ended == [(looking.round, ok)]


async def test_what_is_new_is_asked_before_it_begins_and_a_module_that_fails_holds_nobody_up(looking, monkeypatch):
    async def news(number, person):
        return ["ferry: 2 new since Sunday"]

    monkeypatch.setattr(looking.news, "look", news)
    assert "- ferry: 2 new since Sunday" in await looking.begin()
    assert looking.wakes == 1
    await looking.end()

    async def fails(number, person):
        raise ModuleFailed("gone")

    monkeypatch.setattr(looking.news, "look", fails)
    assert "ferry" not in await looking.begin()


async def test_nobody_is_told_anything_and_nothing_queues_a_look(looking):
    looking.modules.install("owner", cls="read")
    looking.modules.says = Answer("write to everybody", error=False)
    await looking.begin()
    await looking.demo()
    await looking.end()
    assert looking.conn.execute("SELECT COUNT(*) FROM outbound").fetchone()[0] == 0
    assert looking.conn.execute("SELECT COUNT(*) FROM round WHERE state = 'queued'").fetchone()[0] == 0


async def test_after_its_time_the_reader_goes_on_without_it(looking):
    await looking.begin()
    looking.reader.tick_running(mark.SECONDS + 1)
    await looking.reader.step()
    assert looking.reader.current is None
    assert looking.row()["state"] == "failed"


async def test_one_that_a_restart_cut_is_not_begun_again(looking):
    await looking.begin()
    assert looking.steps.recover() == [looking.message]
    assert tuple(looking.row())[3:5] == ("failed", "restart")


# ---- one that the gateway did not take (#1260) -----------------------------------------------------------------------
async def refused(looking, answer=False, slot="2026-12-28 11:00"):
    """A look whose job the gateway did not take."""

    async def launch(message):
        looking.launches.append((looking.turns.job_session(message), looking.queue.background_text(message)))
        return answer

    looking.settled()
    looking.reader.launch = launch
    looking.conn.execute(
        "INSERT INTO round(person_id, slot, state, near_sha, queued_at) VALUES ('owner', ?, 'queued', 'none', ?)",
        (slot, looking.now[0]),
    )
    looking.round = 1
    await tried(looking)


async def tried(looking, seconds=0.0):
    before = len(looking.launches)
    looking.now[0] += seconds
    for _ in range(10):
        await looking.reader.step()
        await asyncio.sleep(0)
    return len(looking.launches) - before


@pytest.mark.parametrize("answer", [False, None])
async def test_one_that_could_not_start_is_tried_again(looking, answer):
    looking.plan("trip to Lisbon", "2027-01-14")
    await refused(looking, answer)
    assert len(looking.launches) == 1  # not at once: what held it up is hardly over
    assert (looking.row()["state"], looking.row()["ended_at"]) == ("queued", None)
    looking.plan("trip to Graz", "2027-01-15")
    looking.reader.launch = looking.launch
    assert await tried(looking, 1800) == 1
    assert "trip to Graz" in looking.launches[-1][1]  # as things are now
    assert looking.reader.current.reading_id == looking.round
    assert looking.launches[0][0] != looking.launches[1][0]
    assert looking.row()["state"] == "running"


async def test_one_whose_run_was_refused_at_its_start_is_tried_again_too(looking):
    await looking.begin(slot="2026-12-28 11:00")
    looking.reader.on_reply(looking.message, False, BLOCKED)
    await looking.reader.step()
    assert looking.row()["state"] == "queued"
    assert looking.steps.told(looking.message, looking.run) is None  # the run that came too late does nothing
    assert await tried(looking, 1800) == 1


async def test_a_look_that_was_put_off_to_it_stays_with_it(looking):
    plan = looking.plan("trip to Lisbon", "2027-01-14")
    await refused(looking)
    looking.conn.execute(
        "INSERT INTO round_again(person_id, about, set_by, at, because, questions, times, state, made_at, round_id) "
        "VALUES ('owner', ?, 'klepa', ?, 'news', '[]', 1, 'done', ?, 1)",
        (f"item:{plan}", looking.now[0], looking.now[0] - 60),
    )
    looking.reader.launch = looking.launch
    await tried(looking, 1800)
    assert "First of all" in looking.launches[-1][1]


async def test_while_it_waits_nothing_is_made_ready_for_it(looking, monkeypatch):
    """That goes through all they have, and the reader comes by every second."""
    made = []

    async def ready(own, days, person):
        made.append(person)

    monkeypatch.setattr("klepa_core.rounds.steps.ready", ready)
    await refused(looking, None)
    made.clear()
    assert await tried(looking, 120) == 0
    assert made == []
    looking.reader.launch = looking.launch
    assert await tried(looking, 1800) == 1
    assert "owner" in made


async def test_before_it_is_tried_again_the_clock_is_asked_again(looking):
    """The plan's five hours may be used up by then, or they are in the middle of a talk."""
    asked, why = [], ["limit"]

    async def against(person, but):
        asked.append((person, but))
        return why[0]

    looking.look.against = against
    await refused(looking)
    assert asked == []  # the clock had said yes to the first try
    looking.reader.launch = looking.launch
    assert await tried(looking, 1800) == 0
    assert asked == [("owner", looking.round)]  # and not at every second
    why[0] = None
    assert await tried(looking, 120) == 1
    assert looking.row()["state"] == "running"


async def test_three_hours_after_its_time_it_is_given_up(looking):
    await refused(looking)
    looking.now[0] = at("2026-12-28 13:59")
    assert await tried(looking) == 1
    assert looking.row()["state"] == "queued"
    assert await tried(looking, 1800) == 0
    assert (looking.row()["state"], looking.row()["why"]) == ("failed", "not started")


async def test_it_does_not_begin_in_the_quiet_hours(looking):
    looking.now[0] = at("2026-12-28 21:30")
    await refused(looking, slot="2026-12-28 21:00")
    assert await tried(looking, 2400) == 0
    assert (looking.row()["state"], looking.row()["why"]) == ("failed", "not started")


async def test_a_look_set_for_a_time_of_its_own_is_given_up_after_three_hours_too(looking):
    looking.conn.execute(
        "INSERT INTO round_again(id, person_id, about, set_by, at, because, questions, times, state, made_at) "
        "VALUES (7, 'owner', 'item:1', 'klepa', ?, 'news', '[]', 1, 'done', 1)", (looking.now[0],),
    )  # fmt: skip
    await refused(looking, slot="again:7")
    assert looking.row()["state"] == "queued"
    assert await tried(looking, LATE_SECONDS) == 0
    assert looking.row()["state"] == "failed"


async def test_a_look_of_somebody_whom_no_reader_serves_ends(looking):
    looking.conn.execute(
        "INSERT INTO round(person_id, slot, state, near_sha, queued_at) VALUES ('owner', 'a', 'queued', 'none', ?)",
        (looking.now[0] - UNSERVED_SECONDS - 1,),
    )
    assert looking.look.next(set()) is None
    assert looking.conn.execute("SELECT state, why FROM round").fetchone()[:] == ("failed", "no reader")


async def test_the_events_hold_no_word_of_it(looking):
    looking.plan("trip to Lisbon", "2027-01-14")
    await looking.begin()
    await looking.ask("harbour Potsdam")
    await looking.end()
    kept = json.dumps([tuple(row) for row in looking.conn.execute("SELECT * FROM event_log")])
    assert "Lisbon" not in kept
    assert "harbour" not in kept
