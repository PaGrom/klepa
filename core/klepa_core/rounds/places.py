"""Where one person is on which day (#638): at home, or in another town for some days.

A museum's hours are asked for with a town, and which one depends on the day: that of the trip, for a day of the trip.
So before a look a small step reads what this person said lately, their plans, and the lines of papers with a day in
the next weeks (a ticket, a stay) with what else such a paper says of whose it is, and answers with towns and days. It
runs only when any of that has changed.

Core holds the answer in memory alone, and uses it only while these lines are as they were: when one has changed, was
forgotten or is kept since, no town is known until the step has read them anew. What somebody keeps to themselves is
never among the lines: on the days of a trip that this person keeps, no town is known. A find names its
town, and a wrong one is corrected in words; the home is asked for once, when nothing at all says it (`ask_town.py`).
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import re
import sqlite3
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from ..dayfilter import says_secret
from ..daynotes import DayNotes
from ..host.recent import one_line
from ..host.served import clean
from ..knowledge import Refused
from ..set_before import Unsaid
from ..week import Week
from .near import Near, near
from .old import OLD_DAYS, PLACE, kind_beside
from .own import Own
from .question import named_in
from .towns import Place, Source, Where, contradicting, read, same, the_one

SECONDS = 60.0
AHEAD_DAYS, BACK_DAYS = 60, 30  # of a paper's days: a ticket there may lie behind, and the one back ahead
MOST_SAID, MOST_PLANS, MOST_PAPERS, MOST_HOMES = 60, 40, 40, 30
LINE_CHARS = 200
MOST_NAMING, MOST_NUMBERS, WHOSE_CHARS = 6, 4, 100  # of what else one paper says, by the kinds below
# The facts of a paper that may name its people (#1253). A reading mostly gives a passenger no field, but the name may
# stand with the number of a ticket alone: "Nora's e-ticket number is ...". So these have places of their own.
_FIELD = "substr(f.field_kind, 1, instr(f.field_kind || ':', ':') - 1)"
NAMING = f"(f.field_kind IS NULL OR {_FIELD} IN ('name', 'relation', 'other', 'number', 'id'))"
_LONG = re.compile(r"\d(?:[\s./-]?\d){4,}")  # digits to pay to, to call or to book with: the step needs none
DATED = (  # a fact with one whole day
    "f.repeat IS NULL AND (f.field_kind = 'date' OR f.field_kind LIKE 'date:%') "
    "AND f.field_value GLOB '[0-9][0-9][0-9][0-9]-[01][0-9]-[0-3][0-9]*'"
)


class Places:
    """`town`: what the config says of the family's home; `words`: beside the remarks, by their keys (`When.words`)."""

    def __init__(
        self,
        own: Own,
        days: DayNotes,
        week: Week,
        zone: ZoneInfo,
        *,
        town: str | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.own, self.days, self.week, self.zone, self.town, self.clock = own, days, week, zone, town, clock
        self.conn: sqlite3.Connection = own.conn
        self.words: Callable[[str], Mapping[str, str]] = lambda person: {}
        # whether a town may not leave, for this person: a name of somebody, a street; set by the clean step
        self.held: Callable[[str, str], bool] = lambda person, town: False
        self._known: dict[str, tuple[str, tuple[Place, ...]]] = {}  # by person: of which lines, and what they say
        self._given: dict[int, tuple[str, list[str]]] = {}  # by look: those lines, and their keys in their order
        self._answers: dict[int, tuple[Place, ...]] = {}
        self._tried: set[int] = set()
        self._refused: set[int] = set()

    # ---- the lines ---------------------------------------------------------------------------------------------------
    def today(self) -> date:
        return datetime.fromtimestamp(self.clock(), self.zone).date()

    def _sources(self, person: str, plans: Sequence[Near] | None = None) -> dict[str, Source]:
        unsaid, today = self.own.unsaid(person), self.today()
        if plans is None:
            plans = near(self.own, self.week, person, today, AHEAD_DAYS, unsaid=unsaid)
        papers, made = self._papers(person, unsaid, today), self._plans(person, unsaid, plans)
        whose = self._whose(person, unsaid, {one.paper for one in (*papers.values(), *made.values()) if one.paper})
        dated = {key: replace(one, whose=whose.get(one.paper, ())) for key, one in {**papers, **made}.items()}
        return {**self._homes(person, unsaid), **dated, **self._said(person, today)}

    def _said(self, person: str, today: date) -> dict[str, Source]:
        """Their own words of the last days, those that are no note too, and older ones that say where somebody is."""
        places = {key for key, words in self.words(person).items() if kind_beside(words) == PLACE}
        since = today - timedelta(days=OLD_DAYS)
        found = [
            (one.day, f"note:{one.ref}", one.text, "")
            for one in {one.ref: one for one in [*self.days.standing(person), *self.days.unwritten(person)]}.values()
            if (one.day >= since or f"note:{one.ref}" in places) and not self.own.kept(person, one.text)
        ]
        for row in self.own.facts(person):
            day = datetime.fromtimestamp(float(row["created_at"]), self.zone).date()
            if day < since and f"fact:{row['key']}" not in places:
                continue
            if (seen := self.own.fact(person, row)) is not None and seen.own:
                found.append((day, seen.key, seen.text, self._other(person, row["created_by"])))
        found.sort()
        marked = [one for one in found if one[1] in places][-MOST_HOMES:]
        lately = [one for one in found if one[1] not in places][-MOST_SAID:]
        return {
            key: Source(text, True, f"said {f'by {who} ' if who else ''}on {_day(day)}")
            for day, key, text, who in sorted([*marked, *lately])
        }

    def _keeps_home(self, person: str) -> bool:
        """They said where they live and keep it to themselves: no town to ask with, and nothing to ask them for."""
        for row in self.own.facts(person, "f.field_kind LIKE 'address%'"):
            if (seen := self.own.fact(person, row)) is not None and seen.kept:
                return True
        places = {key for key, words in self.words(person).items() if kind_beside(words) == PLACE}
        rows = (row for row in self.own.facts(person) if f"fact:{row['key']}" in places)
        return any((seen := self.own.fact(person, row)) is not None and seen.kept for row in rows)

    def _other(self, person: str, by: object) -> str:
        """Who said it, when it was not they."""
        return "" if by == person or by not in self.own.names else one_line(self.own.names[str(by)], 40)

    def _homes(self, person: str, unsaid: Unsaid) -> dict[str, Source]:
        found = {}
        for row in self.own.facts(person, "f.field_kind LIKE 'address%'")[-MOST_HOMES:]:
            seen = self.own.fact(person, row)
            text = self._of_paper(person, row, unsaid) if seen is not None and not seen.own and not seen.kept else ""
            if seen is not None and (seen.own or text):
                found[seen.key] = Source(seen.text if seen.own else text, seen.own, "an address")
        return found

    def _papers(self, person: str, unsaid: Unsaid, today: date) -> dict[str, Source]:
        first, last = today - timedelta(days=BACK_DAYS), today + timedelta(days=AHEAD_DAYS)
        found = []
        for row in self.own.facts(
            person,
            f"f.source_kind = 'record' AND {DATED} AND substr(f.field_value, 1, 10) BETWEEN ? AND ?",
            first.isoformat(),
            last.isoformat(),
        ):
            if text := self._of_paper(person, row, unsaid):
                found.append((str(row["field_value"])[:10], f"fact:{row['key']}", text, str(row["source_evidence_id"])))
        return {
            key: Source(text, False, f"from a paper, {day}", paper)
            for day, key, text, paper in sorted(found)[:MOST_PAPERS]
        }

    def _whose(self, person: str, unsaid: Unsaid, papers: Collection[str]) -> dict[str, tuple[str, ...]]:
        """What else these papers say that may name whose they are, by the same rules as their lines."""
        found: dict[str, list[str]] = {}
        where = f"f.source_kind = 'record' AND {NAMING} AND f.source_evidence_id IN (SELECT value FROM json_each(?))"
        rows = self.own.facts(person, where, json.dumps(sorted(papers))) if papers else []
        numbers: dict[str, list[str]] = {}
        for row in sorted(rows, key=lambda row: not str(row["field_kind"]).startswith("name")):
            paper, number = str(row["source_evidence_id"]), str(row["field_kind"]).startswith(("number", "id"))
            said = (numbers if number else found).setdefault(paper, [])
            if len(said) < (MOST_NUMBERS if number else MOST_NAMING) and (text := self._of_paper(person, row, unsaid)):
                bare = text.replace(str(row["field_value"]), "\u2026") if number else text
                said.append(one_line(_LONG.sub("\u2026", bare), WHOSE_CHARS))
        return {paper: (*found.get(paper, ()), *numbers.get(paper, ())) for paper in {**found, **numbers}}

    def _of_paper(self, person: str, row: sqlite3.Row, unsaid: Unsaid) -> str:
        """What a paper says there, for the step alone; "" when anybody keeps something of it."""
        record, text = row["source_evidence_id"], clean(str(row["statement"]))
        if row["space_id"] != "shared" or (record is not None and self.own.paper_kept(str(record))):
            return ""
        left = unsaid.left(text, float(row["created_at"]), paper=record is not None)
        return "" if says_secret(left) or self.own.kept(person, left) else left.strip()

    def _plans(self, person: str, unsaid: Unsaid, plans: Sequence[Near]) -> dict[str, Source]:
        found = {}
        for one in [one for one in plans if one.how in ("", "often") and not one.seen.kept][:MOST_PLANS]:
            text, paper = one.seen.text, ""
            row = self.conn.execute("SELECT * FROM item WHERE id = ?", (one.item,)).fetchone()
            if not one.seen.own:
                record = self.conn.execute(
                    "SELECT source_evidence_id FROM fact WHERE key = ? AND source_evidence_id IS NOT NULL",
                    (row["fact_key"],),
                ).fetchone()
                paper = "" if record is None else str(record[0])
                text = "" if paper and self.own.paper_kept(paper) else clean(unsaid.item(row))
            if text.strip() and not says_secret(text):
                by = f" of {who}" if one.seen.own and (who := self._other(person, row["created_by"])) else ""
                until = f" to {_day(one.until)}" if one.until is not None and one.until > one.day else ""
                beside = f"a plan{by} for {_day(one.day)}{until}"
                found[one.seen.key] = Source(text.strip(), one.seen.own, beside, paper)
        return found

    @staticmethod
    def _digest(sources: Mapping[str, Source]) -> str:
        said = sorted([key, one.beside, one.text, *one.whose] for key, one in sources.items())
        return hashlib.sha256(json.dumps(said, ensure_ascii=False).encode()).hexdigest()

    # ---- what is known -----------------------------------------------------------------------------------------------
    def where(self, person: str) -> Where:
        """As the step said it of these very lines. When one of them has changed, was forgotten or is kept since, or no
        step has answered yet, nothing is known: a trip may have moved. What they said themselves goes before the
        config, and that before a paper."""
        today = self.today()
        plans = near(self.own, self.week, person, today, AHEAD_DAYS)
        sources, (digest, said) = self._sources(person, plans), self._known.get(person, (None, ()))
        if digest != self._digest(sources) and (sources or digest is not None):
            return Where(last=date.min)
        homes: dict[bool, list[str]] = {True: [], False: []}
        for one in said:
            if one.what == "home" and one.town:
                homes[any(sources[key].own and named_in(sources[key].text, one.town) for key in one.keys)].append(
                    one.town
                )
        home = the_one(homes[True] or ([self.town] if self.town else homes[False]))
        away = [one for one in said if one.what == "away" and one.until >= today]
        away = [one for one in away if home is None or not same(one.town, home)]
        unclear = [(one.since, one.until) for one in said if one.what == "unclear" and one.until >= today]
        unclear += contradicting(away)
        unclear += [  # what they keep to themselves: the days alone, and only for them
            (one.day, one.until)
            for one in plans
            if one.seen.kept and one.how == "" and one.until is not None and one.until > one.day
        ]
        ordered = sorted(away, key=lambda one: (one.since, one.until, one.town))
        nothing = not (self.town or any(one.what == "home" for one in said) or self._keeps_home(person))
        last = today + timedelta(days=AHEAD_DAYS)
        return Where(home, tuple(ordered), tuple(sorted(set(unclear))), last, nothing)

    def at(self, look: int, person: str, key: str) -> tuple[str | None, list[str]]:
        """The home town and those they are in on the days of a look's matter; for a remark, of the plan it was laid
        beside."""
        row = self.conn.execute(
            "SELECT plan FROM round_pick WHERE round_id = ? AND kind || ':' || ref = ?", (look, key)
        ).fetchone()
        return self.where(person).at(*self.days_of(person, key if row is None else str(row["plan"])))

    def days_of(self, person: str, key: str) -> tuple[date, date]:
        """Today for what has no day, or one that is over."""
        today, (kind, _, ident) = self.today(), key.partition(":")
        first = last = today
        if kind == "item":
            for one in near(self.own, self.week, person, today, AHEAD_DAYS):
                if one.seen.key == key and one.how in ("", "often"):
                    return one.day, max(one.day, one.until or one.day)
            row = self.conn.execute("SELECT on_date, end_date FROM item WHERE id = ?", (ident,)).fetchone()
            if row is not None and row["on_date"]:
                first = date.fromisoformat(str(row["on_date"]))
                last = date.fromisoformat(str(row["end_date"] or row["on_date"]))
        elif kind == "fact":
            for row in self.own.facts(person, f"f.key = ? AND {DATED}", ident):
                with contextlib.suppress(ValueError):  # the 31st of a month that has none
                    first = last = date.fromisoformat(str(row["field_value"])[:10])
        return (today, today) if last < today else (first, last)

    # ---- as a step of the reader: a phase of the round, before the picking -------------------------------------------
    def next(self, served: Collection[str]) -> tuple[int, str] | None:
        rows = self.conn.execute(
            "SELECT id, person_id FROM round WHERE state = 'queued' AND near_sha IS NULL ORDER BY queued_at, id"
        ).fetchall()
        self._tried &= {int(row["id"]) for row in rows}
        for row in rows:
            number, person = int(row["id"]), str(row["person_id"])
            if number in self._tried or person not in served or person not in self.own.members:
                continue
            sources = self._sources(person)
            digest = self._digest(sources)
            if self._known.get(person, ("", ()))[0] == digest:
                continue
            if not sources:
                self._known[person] = (digest, ())
                continue
            self._given[number] = digest, list(sources)
            return number, person
        return None

    def started(self, number: int, message: int) -> None:
        self.conn.execute(
            "UPDATE round SET state = 'picking', picture = '{\"places\": true}', host_message_id = ?, started_at = ? "
            "WHERE id = ?",
            (message, self.clock(), number),
        )

    def _person(self, number: int) -> str | None:
        """Whose step this is, while it is on."""
        row = self.conn.execute(
            "SELECT person_id FROM round WHERE id = ? AND state = 'picking' AND json_extract(picture, '$.places')",
            (number,),
        ).fetchone()
        return None if row is None or number not in self._given else str(row[0])

    def prompt(self, number: int) -> str:
        if (person := self._person(number)) is None:
            return ""
        sources, keys, today = self._sources(person), self._given[number][1], self.today()
        others = ", ".join(one_line(name, 40) for who, name in self.own.names.items() if who != person)
        head = f"The person: {one_line(self.own.names[person], 40)}. Others of the family: {others or 'none'}."
        lines = [
            f"{place}. ({sources[key].beside}) {one_line(sources[key].text, LINE_CHARS)}"
            for place, key in enumerate(keys, start=1)
            if key in sources
        ]
        papers: dict[str, list[int]] = {}
        for place, key in enumerate(keys, start=1):
            if key in sources and sources[key].paper:
                papers.setdefault(sources[key].paper, []).append(place)
        whose = [_of_one(places, sources[keys[places[0] - 1]].whose) for places in papers.values()]
        return "\n".join([head, f"Today: {_day(today)}", "", *lines, *([""] if whose else []), *whose])

    def note(self, number: int, lines: str) -> dict[str, object]:
        """A second answer takes the first one's place."""
        if (person := self._person(number)) is None:
            raise Refused("this step is over")
        sources, keys = self._sources(person), self._given[number][1]
        found, wrong = list[Place](), False
        for line in filter(str.strip, lines.splitlines()):
            if not line.strip(" -"):
                continue
            place = read(line, keys, sources, functools.partial(self.held, person))
            wrong = wrong or place is None
            found += [] if place is None else [place]
        if wrong and number not in self._refused:
            self._refused.add(number)
            raise Refused('each line is "home: Town (3)", "away: Town, 2027-05-04 to 2027-05-09 (7, 12)" or '
                          '"unclear: 2027-06-01 to 2027-06-03 (9)", with numbers of the lines above')  # fmt: skip
        # a home without a town stays: something says it, though not what could be asked with, so nobody is asked for it
        self._answers[number] = tuple(found)
        return {"status": "noted", "places": len(self._answers[number])}

    def over(self, number: int, how: str) -> None:
        """One try a look; without an answer no town is known in it."""
        person, answer = self._person(number), self._answers.pop(number, None)
        digest, _ = self._given.pop(number, ("", []))
        self._refused.discard(number)
        if person is None:
            return
        self._tried.add(number)
        if answer is not None:
            self._known[person] = digest, answer
        self.conn.execute("UPDATE round SET state = 'queued', picture = NULL WHERE id = ?", (number,))
        self.week.events.log("places_failed" if answer is None else "places_done", {"how": how})

    def recover(self) -> None:
        """What was cut short is a round that waits for its picking (`Picking.recover`), and nothing is known yet."""


def _of_one(places: Sequence[int], whose: Sequence[str]) -> str:
    """The lines of one paper, and what else it says."""
    lines = ", ".join(map(str, places))
    one = f"Lines {lines} are of one paper" if len(places) > 1 else f"Line {lines} is of a paper"
    more = "; ".join(f'"{said}"' for said in whose)
    return f"{one}, which also says: {more}" if more else f"{one}, which says no more"


def _day(day: date) -> str:
    return f"{day:%A} {day.isoformat()}"
