"""The rounds' small steps (#638) as the host runs them: one interface for the reader, the queue, the tools and turns.

A step is a unit of the reader like a reading or a day: one run on its person's own reader peer, on the rounds' agent,
with one tool to answer with. What it keeps, and what comes of a run that failed, each step settles itself.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Collection
from dataclasses import dataclass
from typing import Protocol

from . import pick, when
from .pick import Picking
from .when import When

PICK, WHEN = "pick", "when"
KINDS = (PICK, WHEN)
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


class Steps:
    def __init__(self, picking: Picking, words: When) -> None:
        self.conn: sqlite3.Connection = picking.conn
        self.of_kind: dict[str, Step] = {PICK: picking, WHEN: words}
        self.seconds = {PICK: pick.SECONDS, WHEN: WHEN_SECONDS}
        self.tool = {PICK: "pick", WHEN: "when_it_matters"}
        self._told = {PICK: pick.INSTRUCTION, WHEN: when.INSTRUCTION}

    def next(self, served: Collection[str]) -> tuple[str, int, str] | None:
        """The kind, the unit and the person: somebody waits for a look, and nobody for the words. `served`: the people
        who have a reader; another's step waits, and holds nobody up."""
        for kind, step in self.of_kind.items():
            if (found := step.next(served)) is not None:
                return kind, *found
        return None

    def of_message(self, message: int) -> Unit | None:
        """Whose step this background message is."""
        for kind, sql in (
            (PICK, "SELECT id, person_id, state = 'picking' FROM round WHERE host_message_id = ?"),
            (WHEN, "SELECT id, person_id, state = 'running' FROM when_run WHERE host_message_id = ?"),
        ):
            row = self.conn.execute(sql, (message,)).fetchone()
            if row is not None:
                return Unit(kind, int(row[0]), str(row[1]), bool(row[2]))
        return None

    def is_step(self, message: int) -> bool:
        return self.of_message(message) is not None

    def running(self, message: int) -> bool:
        unit = self.of_message(message)
        return unit is not None and unit.running

    def text(self, message: int) -> str | None:
        unit = self.of_message(message)
        return None if unit is None else self.of_kind[unit.kind].prompt(unit.number)

    def turn(self, kind: str) -> tuple[str, list[str]]:
        """What a run of this kind is told, and the tool it may call, by the gateway's name for it."""
        return self._told[kind], [f"klepa__{self.tool[kind]}"]

    def recover(self) -> list[int]:
        """At Core's start: what was cut short begins anew. The messages of those runs, which are nobody's now."""
        cut = [
            int(row[0])
            for row in self.conn.execute(
                "SELECT host_message_id FROM round WHERE state = 'picking' AND host_message_id IS NOT NULL UNION ALL "
                "SELECT host_message_id FROM when_run WHERE state = 'running' AND host_message_id IS NOT NULL"
            )
        ]
        for step in self.of_kind.values():
            step.recover()
        return cut
