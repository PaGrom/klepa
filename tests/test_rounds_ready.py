"""#1260: Core answers everybody else while a look is made ready, however much there is to go through."""

import asyncio
import time

import pytest

from klepa_core.rounds import judged as measure
from klepa_core.rounds.ready import PIECE_SECONDS, ready
from rounds_home import Home
from rounds_looking import Looking

THINGS = ["boat", "kettle", "garden", "ladder", "violin", "carpet", "lantern", "bicycle", "window", "cellar", "tyre"]
TOWNS = ["Lisbon", "Graz", "Leipzig", "Porto", "Turin", "Basel", "Ghent", "Bergen", "Vienna", "Krakow", "Trieste"]
SECRETS = ["ring", "necklace", "scarf", "perfume", "watch"]
MANY, KEPT = 1200, 60
STANDSTILL = 2.0  # seconds: a message waits five for Core. It was over seven here, and is half a one


def much(home, many=MANY, kept=KEPT):
    for n in range(many):
        home.fact(f"The {THINGS[n % 11]} {n} from {TOWNS[n % 11]} is beside the {THINGS[(n * 7 + 3) % 11]}",
                  days_ago=n % 200)  # fmt: skip
    for n in range(kept):
        home.fact(f"The {SECRETS[n % 5]} for Nora costs {n + 40} euros and nobody shall hear about it before spring",
                  space="personal", days_ago=n % 90)  # fmt: skip
    for n in range(20):
        home.plan(f"{THINGS[n % 11]} to {TOWNS[n % 11]}", f"2027-01-{n + 1:02}")


class Standstill:
    """The longest time in which the event loop did nothing else."""

    async def __aenter__(self):
        self.longest, self._last = 0.0, time.perf_counter()
        self._task = asyncio.create_task(self._watch())
        await asyncio.sleep(0)
        return self

    async def _watch(self):
        while True:
            now = time.perf_counter()
            self.longest, self._last = max(self.longest, now - self._last), now
            await asyncio.sleep(0.001)

    async def __aexit__(self, *_):
        await asyncio.sleep(0.002)
        self._task.cancel()


@pytest.fixture
def judged(monkeypatch):
    texts, whole = [], measure.gives_away
    monkeypatch.setattr(measure, "gives_away", lambda text, *rest: texts.append(text) or whole(text, *rest))
    return texts


async def test_a_look_over_a_large_store_lets_core_answer(core_db, tmp_path):
    looking = Looking(core_db, tmp_path)
    much(looking)
    async with Standstill() as watch:
        text = await looking.begin(settled=False)
        looking.steps.told(looking.message, looking.run)
    assert "Near (number, matter)" in text
    assert watch.longest < STANDSTILL


async def test_the_words_of_the_night_let_core_answer_too(core_db, tmp_path):
    looking = Looking(core_db, tmp_path)
    much(looking)
    looking.now[0] += 18 * 3600  # five in the morning
    async with Standstill() as watch:
        assert await looking.when.tick() == 1
        await looking.reader.step()
    assert looking.reader.current.kind == "when"
    assert watch.longest < STANDSTILL


async def test_what_was_made_ready_is_not_judged_again(core_db, tmp_path, judged):
    home = Home(core_db, tmp_path)
    much(home, 30, 3)
    note, plan = "The lantern is broken", "Paint the fence"
    home.note(note, "2026-12-20")
    made = home.plan(plan, "2027-01-04")
    await ready(home.own, home.days, "owner")
    assert {note, plan} <= set(judged)
    judged.clear()
    await ready(home.own, home.days, "owner")
    assert not any(home.own.fact("owner", row) is None for row in home.own.facts("owner"))
    assert home.own.kept("owner", note) is False
    assert home.seen(made).text == plan
    assert judged == []


async def test_it_goes_in_pieces(core_db, tmp_path, monkeypatch):
    home = Home(core_db, tmp_path)
    much(home, 30, 1)
    monkeypatch.setattr(measure, "gives_away", lambda *_: time.sleep(PIECE_SECONDS / 2) or [])
    turns, over = [0], asyncio.create_task(ready(home.own, home.days, "owner"))
    while not over.done():
        turns[0] += 1
        await asyncio.sleep(0)
    assert turns[0] >= 10


async def test_what_is_kept_meanwhile_is_minded(core_db, tmp_path):
    """The passes after it judge anew what changed while it let others go on."""
    home = Home(core_db, tmp_path)
    boat = home.fact("The boat leaves at noon")
    home.fact("A kettle for Nora", space="personal")
    await ready(home.own, home.days, "owner")
    home.fact("A boat for Nora", space="personal")
    assert home.seen_fact(boat).kept
