"""What is new since the last look (#638): for each account of each module that can say so, how many, and nothing else:
no subject and no sender, for those are a stranger's words.

How far a look has gone is the round's own; the person's own mark ("since you last asked") it neither uses nor moves.
It moves only when a round ended well and what the line was made of was shown in it. What was not looked at stays new in
the next line, three days at most. Nor does it move over what a look with a find passed by: she stops at the first find,
and the other letters of that list were not weighed.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from ..db import transaction
from ..modules.accounts import Mark
from ..modules.budget import short_name
from ..modules.hub import ModuleHub
from ..modules.several import joined
from .picture import said_day
from .still import MODULE
from .store import REFUSED, on_since, without

STAYS_SECONDS = 3 * 86400
PASSED = "only passed by in a look that ended with another find, so not weighed yet"


@dataclass(frozen=True)
class Line:
    module: str
    number: int  # of the account
    account: str | None  # what it is called, when the person has several
    new: int
    newsletters: int | None
    newest: str | None
    things: tuple[str, ...]  # the ids a list of what is new shows
    before: Mark  # from where it was counted
    at: float

    def text(self, zone: ZoneInfo) -> str:
        since = datetime.fromtimestamp(self.before.at or self.at, zone)
        where = self.module if self.account is None else f"{self.module}, {self.account}"
        letters = f", {self.newsletters} of them newsletters" if self.newsletters else ""
        return f"{where}: {self.new} new since {said_day(since.date())}, {since:%H:%M}{letters}"


class New:
    def __init__(
        self, conn: sqlite3.Connection, hub: ModuleHub, zone: ZoneInfo, *, clock: Callable[[], float] = time.time
    ) -> None:
        self.conn, self.hub, self.zone, self.clock = conn, hub, zone, clock
        # of each round that is on; one that Core's stop cut off moves no mark
        self._of: dict[int, tuple[str, list[Line]]] = {}

    def marks(self, person: str) -> dict[str, dict[int, Mark]]:
        """From where each account's new things count: where the last look ended, else when the rounds were turned on,
        three days ago at the earliest."""
        now, since = self.clock(), on_since(self.conn, person)
        first = Mark(None, max(now if since is None else since, now - STAYS_SECONDS))
        rows = self.conn.execute("SELECT * FROM round_mark WHERE person_id = ?", (person,)).fetchall()
        kept = {
            (row["module_id"], row["account"]): Mark(row["newest"], float(row["at"]))
            for row in rows
            if since is None or row["at"] >= since  # one of an earlier time of the rounds holds no more
        }
        store = self.hub.store
        return {
            module.id: {
                number: kept.get((module.id, str(number)), first) for number in store.accounts(module.id, person)
            }
            for module in store.of(person)
        }

    async def look(self, number: int, person: str) -> list[str]:
        """The lines of this round's picture. An account that does not answer has none: that is not "0 new"."""
        marks, at = self.marks(person), self.clock()
        found = await self.hub.news(person, marks, without=without(self.conn, person), round_id=number)
        lines = []
        for module, accounts in found.items():
            names = self.hub.store.names(module, person)
            for account, news in accounts.items():
                if account not in marks.get(module, {}):  # linked while Core asked
                    continue
                name = short_name(names[account]) if len(names) > 1 and account in names else None
                things = tuple(joined(account, one) for one in news.items)
                before = marks[module][account]
                lines.append(Line(module, account, name, news.new, news.newsletters, news.newest, things, before, at))
        self._of[number] = (person, lines)
        return [line.text(self.zone) for line in lines if line.new]

    def saw(self, person: str, module: str, things: Sequence[tuple[str, str | None]], round_id: int | None) -> None:
        """What a module returned, whole, in a round or in the person's own turn. Of nobody without the mode."""
        if round_id is None and on_since(self.conn, person) is None:
            return
        by, now = "turn" if round_id is None else "round", self.clock()
        with transaction(self.conn):
            self.conn.executemany(
                "INSERT INTO module_seen(person_id, module_id, number, sender, seen_by, round_id, at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO UPDATE "
                "SET at = excluded.at, sender = COALESCE(excluded.sender, sender)",
                [(person, module, number, sender, by, round_id or 0, now) for number, sender in things],
            )

    def fresh(self, number: int) -> set[tuple[str, str]]:
        """What this look's lines on what is new are made of: the module and the number of each thing."""
        return {(line.module, one) for line in self._of.get(number, ("", []))[1] for one in line.things}

    def known(self, person: str, number: int, module: str, text: str) -> str:
        """Core's line above what a module returned: which of it is not new to them, or to her."""
        found: dict[str, set[str]] = {"turn": set(), "told": set(), "round": set(), "passed": set()}
        for row in self.conn.execute(  # of a look that failed nothing counts as looked at
            "SELECT s.number, CASE WHEN EXISTS (SELECT 1 FROM round_matter m WHERE m.round_id = r.id "
            "AND m.came = 'told' AND m.key = ? || ':' || s.module_id || ':' || s.number) THEN 'told' "
            "WHEN r.ending = 'bring' THEN 'passed' ELSE s.seen_by END AS how "
            "FROM module_seen s JOIN module_seen now ON now.person_id = s.person_id "
            "AND now.module_id = s.module_id AND now.number = s.number AND now.round_id = ? "
            "LEFT JOIN round r ON r.id = s.round_id WHERE s.person_id = ? AND s.module_id = ? AND s.round_id != ? "
            "AND (s.seen_by = 'turn' OR (r.state = 'done' AND r.why IS NOT ?))",
            (MODULE, number, person, module, number, REFUSED),
        ):
            if str(row["number"]) in text:
                found[str(row["how"])].add(str(row["number"]))
        said = [f"read together with them already: {', '.join(sorted(found['turn']))}"] if found["turn"] else []
        if told := sorted(found["told"] - found["turn"]):
            said.append(f"you told them of it already: {', '.join(told)}")
        if earlier := sorted(found["round"] - found["told"] - found["turn"]):
            said.append(f"seen in an earlier look: {', '.join(earlier)}")
        if passed := sorted(found["passed"] - found["round"] - found["told"] - found["turn"]):
            said.append(f"{PASSED}: {', '.join(passed)}")
        return f"[Klepa: {'; '.join(said)}]\n" if said else ""

    def ended(self, number: int, *, well: bool) -> None:
        """The round is over. Its marks move where all that was new was weighed, or has waited long enough."""
        person, lines = self._of.pop(number, ("", []))
        if not well:
            return
        now, row = self.clock(), self.conn.execute("SELECT ending FROM round WHERE id = ?", (number,)).fetchone()
        weighed = self._shown if row is None or row["ending"] != "bring" else self._told
        with transaction(self.conn):
            for line in lines:
                key = (person, line.module, str(line.number))
                row = self.conn.execute(
                    "SELECT since FROM round_mark WHERE person_id = ? AND module_id = ? AND account = ?", key
                ).fetchone()
                since = now if row is None or row["since"] is None else float(row["since"])
                if not line.new or weighed(number, person, line) or now - since >= STAYS_SECONDS:
                    values: tuple[str | None, float, float | None] = (line.newest, line.at, None)
                else:
                    values = (line.before.upto, line.before.at or line.at, since)
                self.conn.execute("INSERT OR REPLACE INTO round_mark VALUES (?, ?, ?, ?, ?, ?)", (*key, *values))

    def _shown(self, number: int, person: str, line: Line) -> bool:
        seen: Collection[str] = {
            str(row[0])
            for row in self.conn.execute(
                "SELECT number FROM module_seen WHERE person_id = ? AND module_id = ? AND round_id = ?",
                (person, line.module, number),
            )
        }
        return bool(line.things) and all(one in seen for one in line.things)

    def _told(self, number: int, person: str, line: Line) -> bool:
        told = self.conn.execute("SELECT key FROM round_matter WHERE round_id = ? AND came = 'told'", (number,))
        keys = {str(row[0]) for row in told}
        return bool(line.things) and all(f"{MODULE}:{line.module}:{one}" in keys for one in line.things)
