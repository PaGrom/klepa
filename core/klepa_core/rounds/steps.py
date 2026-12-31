"""The rounds' small steps (#638) as the host runs them: one interface for the reader, the queue, the tools and turns.

A step is a unit of the reader like a reading or a day: one run on its person's own reader peer, on the rounds' agent.
The small ones have one tool to answer with; the look itself has its person's box (look.py). What it keeps, and what
comes of a run that failed, each step settles itself. The run that writes a look's questions (clean.py) is no unit of
the reader, for the look waits for it: it has a lane of its own, and is known here all the same.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any, NamedTuple, Protocol

from ..host.tools import Caller
from . import clean, mark, pick, places, towns, when
from .box import Turn
from .look import LOOK_TOOLS, Look
from .pick import Picking
from .ready import ready
from .when import When

PLACES, PICK, LOOK, WHEN, CLEAN = "places", "pick", "look", "when", "clean"
KINDS = (PLACES, PICK, LOOK, WHEN)  # the units of the reader
WHEN_SECONDS = 900.0


class Step(Protocol):
    def next(self, served: Collection[str], /) -> tuple[int, str] | None: ...
    def started(self, unit: int, message: int, /) -> None: ...
    def prompt(self, unit: int, /) -> str: ...
    def note(self, unit: int, lines: str, /) -> dict[str, object]: ...
    def over(self, unit: int, how: str, /) -> None: ...
    def recover(self) -> None: ...


@dataclass(frozen=True)
class Unit:
    kind: str
    number: int
    person: str
    running: bool


class Told(NamedTuple):
    instruction: str
    tools: list[str]  # by the gateway's names for them
    counted: bool = False  # whether each of its calls says which of the model's steps wrote it


class Steps:
    """`look`: None where only the small steps run."""

    def __init__(self, picking: Picking, words: When, look: Look | None = None) -> None:
        self.conn: sqlite3.Connection = picking.conn
        self.look, self.pictures = look, picking.pictures
        looks: dict[str, Step] = {} if look is None else {LOOK: look}
        self.of_kind: dict[str, Step] = {PLACES: picking.pictures.places, PICK: picking, **looks, WHEN: words}
        self.seconds = {PLACES: places.SECONDS, PICK: pick.SECONDS, LOOK: mark.SECONDS, WHEN: WHEN_SECONDS}
        self.tool = {PLACES: "places", PICK: "pick", WHEN: "when_it_matters", CLEAN: "questions"}
        self._told = {
            PLACES: towns.INSTRUCTION, PICK: pick.INSTRUCTION, WHEN: when.INSTRUCTION, CLEAN: clean.INSTRUCTION,
        }  # fmt: skip

    def next(self, served: Collection[str]) -> tuple[str, int, str] | None:
        """The kind, the unit and the person: somebody waits for a look, and nobody for the words. `served`: the people
        who have a reader; another's step waits, and holds nobody up."""
        for kind, step in self.of_kind.items():
            if (found := step.next(served)) is not None:
                return kind, *found
        return None

    async def ready(self, served: Collection[str]) -> None:
        """The long work of the looks that wait, in pieces, before anything of them begins."""
        waiting = "SELECT id, person_id, attempts FROM round WHERE state = 'queued' ORDER BY queued_at, id"
        people = dict[str, None]()
        for number, person, attempts in self.conn.execute(waiting).fetchall():
            if person not in served or person not in self.pictures.chats:
                continue
            if self.look is None or await self.look.may_begin(int(number), str(person), bool(attempts)):
                people[str(person)] = None
        for person in people:
            await ready(self.pictures.own, self.pictures.days, person)

    def of_message(self, message: int) -> Unit | None:
        """Whose step this background message is."""
        if self.is_clean(message):
            assert self.look is not None
            person = self.look.clean.person_of(message)
            return Unit(CLEAN, message, person or "", person is not None)
        for kind, sql in (
            (
                PLACES,
                "SELECT id, person_id, 1 FROM round WHERE host_message_id = ? AND state = 'picking' "
                "AND json_extract(picture, '$.places')",
            ),
            # a round keeps the message of its picking until its look has one
            (PICK, "SELECT id, person_id, state = 'picking' FROM round WHERE host_message_id = ? AND attempts = 0"),
            (LOOK, "SELECT id, person_id, state = 'running' FROM round WHERE host_message_id = ?"),
            (WHEN, "SELECT id, person_id, state = 'running' FROM when_run WHERE host_message_id = ?"),
        ):
            row = self.conn.execute(sql, (message,)).fetchone()
            if row is not None:
                return Unit(kind, int(row[0]), str(row[1]), bool(row[2]))
        return None

    def is_clean(self, message: int) -> bool:
        return self.look is not None and self.look.clean.is_turn(message)

    def is_step(self, message: int) -> bool:
        """Whether it is a unit of the reader's."""
        return not self.is_clean(message) and self.of_message(message) is not None

    def running(self, message: int) -> bool:
        unit = self.of_message(message)
        return unit is not None and unit.running

    def text(self, message: int) -> str | None:
        unit = self.of_message(message)
        if unit is not None and unit.kind == CLEAN:
            assert self.look is not None
            return self.look.clean.text(message)
        return None if unit is None else self.of_kind[unit.kind].prompt(unit.number)

    def told(self, message: int | None, run_id: str) -> Told | None:
        """What a run of this message is told and may call, while its step is on."""
        unit = None if message is None else self.of_message(message)
        if unit is None or not unit.running:
            return None
        if unit.kind == LOOK:
            assert self.look is not None
            return Told(*self.look.told(unit.number, run_id), counted=True)
        return Told(self._told[unit.kind], [f"klepa__{self.tool[unit.kind]}"])

    def tools(self, kind: str) -> frozenset[str]:
        """What a run of this kind may call of Core's tools."""
        return LOOK_TOOLS if kind == LOOK else frozenset({self.tool[kind]})

    def answer(self, unit: tuple[str, int], lines: str) -> dict[str, object]:
        """The one answer of a small step."""
        if unit[0] == CLEAN:
            assert self.look is not None
            return self.look.clean.note(unit[1], lines)
        return self.of_kind[unit[0]].note(unit[1], lines)

    def called(self, number: int, caller: Caller, name: str, params: dict[str, Any]) -> Any:
        """A call of a look's."""
        assert self.look is not None
        return self.look.called(Turn(number, caller.person_id, caller.run_id, caller.at_step), name, params)

    def search(self, message: int | None, run_id: str, call_id: str, query: object, step: object) -> str | bool | None:
        """Whether a search of this run may leave: None when it may, else what the model reads; False when the run is no
        look, so that it is somebody else's to say."""
        unit = None if message is None else self.of_message(message)
        if self.look is None or unit is None or unit.kind != LOOK or not unit.running:
            return False
        number = step if isinstance(step, int) and not isinstance(step, bool) else None
        return self.look.search(Turn(unit.number, unit.person, run_id, number), call_id, query)

    def found(self, message: int | None, run_id: str, text: str) -> None:
        """What a search of a look's run brought."""
        unit = None if message is None else self.of_message(message)
        if self.look is not None and unit is not None and unit.kind == LOOK and unit.running:
            self.look.found(Turn(unit.number, unit.person, run_id, None), text)

    def recover(self) -> list[int]:
        """At Core's start: what was cut short begins anew. The messages of those runs, which are nobody's now."""
        cut = [
            int(row[0])
            for row in self.conn.execute(
                "SELECT host_message_id FROM round WHERE state IN ('picking', 'running') "
                "AND host_message_id IS NOT NULL UNION ALL "
                "SELECT host_message_id FROM when_run WHERE state = 'running' AND host_message_id IS NOT NULL"
            )
        ]
        for step in self.of_kind.values():
            step.recover()
        return cut
