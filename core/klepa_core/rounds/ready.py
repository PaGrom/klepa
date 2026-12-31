"""Before a look or a night's words: every text the person may see is held against what they keep, in pieces (#1260).

Nearly all of a look's work is that, and each later pass finds it done (`Own.kept`). It is asked for within one turn of
the event loop, in which Core answers nobody: with a thousand facts it stood still for seconds, and a person's message
waits five for it.
"""

from __future__ import annotations

import asyncio
import time

from ..daynotes import DayNotes
from .own import Own

PIECE_SECONDS = 0.02


async def ready(own: Own, days: DayNotes, person: str) -> None:
    """What changes meanwhile is minded all the same: the passes after this one judge anew what is not judged."""
    begun = time.perf_counter()
    for row in own.facts(person):
        own.fact(person, row)
        begun = await _let_others(begun)
    unsaid = own.unsaid(person)
    for (number,) in own.conn.execute("SELECT id FROM item WHERE state = 'open' ORDER BY id").fetchall():
        row = own.conn.execute("SELECT * FROM item WHERE id = ?", (number,)).fetchone()  # as it is by then
        if row is not None:
            own.item(person, row, unsaid)
        begun = await _let_others(begun)
    for one in days.standing(person):
        own.kept(person, one.text)
        begun = await _let_others(begun)


async def _let_others(begun: float) -> float:
    if time.perf_counter() - begun < PIECE_SECONDS:
        return begun
    await asyncio.sleep(0)
    return time.perf_counter()
