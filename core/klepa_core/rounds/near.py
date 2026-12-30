"""What is near for one person, what Core notices about it by rules, and what was looked at or told lately (#638).

The days come from the week's summary (`Week.items`), which knows what is done, taken off, unpaid or left over. No
word of a stranger's is in here: `own.Own` decides how each thing may be shown.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from datetime import time as time_of_day
from zoneinfo import ZoneInfo

from .. import matters, payments
from ..host.recent import STARTED
from ..set_before import Unsaid
from ..week import Week, WeekItem
from .own import Own, Seen
from .store import FORGOTTEN

NEAR_DAYS = 30
EXPIRY_DAYS = 60
TRIP_AHEAD = (14, 2)  # days before one begins
TOGETHER_MINUTES = 60
MORE = 1.2  # a bill a fifth above the last one of its sender
LATELY_DAYS = 14
HINTS = 8
_ITEM = re.compile(r"(lp|[pedlfo])(\d+)")
EXPIRY = re.compile(r"date:.*(expir|valid until)")  # of `fact.field_kind`


@dataclass(frozen=True)
class Near:
    """`how`: "" for a day of its own, else "left" (over since then), "open" (no day) or "often"."""

    seen: Seen
    item: int
    kind: str
    day: date
    hour: str | None = None
    until: date | None = None
    how: str = ""
    times: tuple[str, ...] = ()
    guessed: bool = False  # only the repeat gives the day
    reminders: tuple[str, ...] = ()  # when this person is reminded: "18:00 the day before"

    @property
    def trip(self) -> bool:
        return self.kind == "event" and self.until is not None and self.until > self.day


@dataclass(frozen=True)
class Hint:
    """`words` with a place for the number of each of `keys`."""

    keys: tuple[str, ...]
    words: str


@dataclass(frozen=True)
class Lately:
    key: str | None  # None: a message that is about no one thing
    came: str
    day: date


def near(
    own: Own, week: Week, person: str, today: date, days: int = NEAR_DAYS, *, unsaid: Unsaid | None = None
) -> list[Near]:
    """The things of the next days, each once at its next time; what is left over and the open to-dos after them."""
    found: dict[int, Near] = {}
    unsaid = own.unsaid(person) if unsaid is None else unsaid
    for one in week.items(person, today, today + timedelta(days=days), left=True, month=True, for_all=True):
        row = _row_of(own.conn, one.id)
        if row is None or int(row["id"]) in found or (seen := own.item(person, row, unsaid)) is None:
            continue
        found[int(row["id"])] = _near(own.conn, person, row, one, seen)
    return list(found.values())


def _near(conn: sqlite3.Connection, person: str, row: sqlite3.Row, one: WeekItem, seen: Seen) -> Near:
    how = one.kind if one.kind in ("left", "open", "often") else ""
    day = one.day
    if how == "" and row["on_date"] and one.until is not None:
        day = min(day, date.fromisoformat(str(row["on_date"])))  # a trip that has begun
    return Near(seen, int(row["id"]), str(row["kind"]), day, one.time, one.until, how, one.times, one.expected,
                _reminders(conn, person, int(row["id"])))  # fmt: skip


def _row_of(conn: sqlite3.Connection, ident: str) -> sqlite3.Row | None:
    found = _ITEM.match(ident)
    if found is None:
        return None
    number = int(found[2])
    if found[1] in ("p", "lp"):
        row = conn.execute("SELECT item_id FROM due_period WHERE id = ?", (number,)).fetchone()
        number = -1 if row is None else int(row[0])
    item: sqlite3.Row | None = conn.execute("SELECT * FROM item WHERE id = ?", (number,)).fetchone()
    return item


def _reminders(conn: sqlite3.Connection, person: str, item: int) -> tuple[str, ...]:
    said = []
    for row in conn.execute(
        "SELECT at_time, days_before, recipients FROM reminder WHERE item_id = ? AND state = 'active' "
        "ORDER BY days_before DESC, at_time",
        (item,),
    ):
        if person in json.loads(row["recipients"]):
            ahead = int(row["days_before"])
            when = "" if ahead == 0 else " the day before" if ahead == 1 else f" {ahead} days before"
            said.append(f"{str(row['at_time'])[:5]}{when}")
    return tuple(dict.fromkeys(said))


# ---- hints -----------------------------------------------------------------------------------------------------------
def hints(own: Own, person: str, things: Sequence[Near], today: date) -> list[Hint]:
    """What rules can find. None of what the person keeps: a hint would tell more of it than that it is there."""
    shown = [one for one in things if not one.seen.kept and one.how == ""]
    found = [*_together(shown), *_trips(shown, today), *_expiries(own, person, shown, today)]
    found += _dearer(own, person, things)
    return found[:HINTS]


def _together(things: Sequence[Near]) -> list[Hint]:
    timed = [one for one in things if one.kind == "event" and one.hour is not None and not one.trip]
    found = [
        Hint((one.seen.key, other.seen.key), "{} and {} are at about the same time")
        for at, one in enumerate(timed)
        for other in timed[at + 1 :]
        if one.day == other.day and abs(_minutes(one.hour) - _minutes(other.hour)) < TOGETHER_MINUTES
    ]
    return found + [
        Hint((one.seen.key, trip.seen.key), "{} falls into the days of {}")
        for trip in things if trip.trip
        for one in things
        if one.item != trip.item and not one.trip and trip.until is not None and trip.day <= one.day <= trip.until
    ]  # fmt: skip


def _minutes(hour: str | None) -> int:
    at = time_of_day.fromisoformat(hour or "00:00")
    return at.hour * 60 + at.minute


def _trips(things: Sequence[Near], today: date) -> list[Hint]:
    return [
        Hint((one.seen.key,), f"{{}} begins in {(one.day - today).days} days")
        for one in things if one.trip and (one.day - today).days in TRIP_AHEAD
    ]  # fmt: skip


def _expiries(own: Own, person: str, things: Sequence[Near], today: date) -> list[Hint]:
    trips = [one for one in things if one.trip and one.until is not None]
    found = []
    for row in own.facts(person, "f.field_kind LIKE 'date:%'"):
        name = own.name(row)
        if name is None or not EXPIRY.match(str(row["field_kind"])):
            continue
        try:
            day = date.fromisoformat(str(row["field_value"]))
        except ValueError:  # a day of every year: nothing runs out then
            continue
        on = next((one for one in trips if one.day <= day <= (one.until or one.day)), None)
        if on is not None:
            found.append(Hint((f"fact:{row['key']}", on.seen.key), f"{{}}: {name} runs out on {day}, during {{}}"))
        elif today <= day <= today + timedelta(days=EXPIRY_DAYS):
            found.append(Hint((f"fact:{row['key']}",), f"{{}}: {name} runs out on {day}"))
    return found


def _dearer(own: Own, person: str, things: Sequence[Near]) -> list[Hint]:
    """A bill whose newest paper gives a sum a fifth above the one before. Only where each paper gives one sum: which of
    several is the bill's nobody knows."""
    found = []
    for one in things:
        papers = [] if one.seen.kept else _papers(own, person, one.item)
        given = payments.sums(own.conn, papers)
        known = [float(next(iter(given[paper]))) for paper in papers if len(given.get(paper, ())) == 1]
        if len(known) >= 2 and len(given.get(papers[-1], ())) == 1 and known[-1] >= MORE * known[-2]:
            found.append(Hint((one.seen.key,), f"{{}} is {known[-1]:g} this time, the one before was {known[-2]:g}"))
    return found


def _papers(own: Own, person: str, item: int) -> list[str]:
    """The papers that gave the bill's periods, by their days, that this person may open, and nobody keeps a part of
    or may be about to (#1039)."""
    rows = own.conn.execute(
        "SELECT f.evidence_id FROM due_period d JOIN filing_effect e ON e.row_id = d.id AND e.kind IN "
        "('added', 'period') JOIN filing f ON f.extraction_id = e.filing_id JOIN evidence v ON v.id = f.evidence_id "
        "WHERE d.item_id = ? AND v.space_id IN (?, ?) ORDER BY d.due_on, e.id",
        (item, *matters.visible_spaces(person)),
    ).fetchall()
    held_back = own.papers_held(person)
    papers = dict.fromkeys(str(row[0]) for row in rows)
    return [paper for paper in papers if paper not in held_back and not own.paper_kept(paper)]


# ---- lately ----------------------------------------------------------------------------------------------------------
def lately(conn: sqlite3.Connection, person: str, chat: int, now: float, zone: ZoneInfo) -> list[Lately]:
    """What the rounds of the last days did with each matter, the newest word of each, and what Klepa told this person
    by another way, by kind and day, never in words."""
    since = now - LATELY_DAYS * 86400
    found: dict[str, Lately] = {}
    for row in conn.execute(
        "SELECT m.key, m.came, m.at FROM round_matter m JOIN round r ON r.id = m.round_id WHERE r.person_id = ? "
        "AND m.at >= ? AND m.came IN ('told', 'left', 'waiting') AND NOT (m.came = 'told' AND EXISTS "
        "(SELECT 1 FROM find f WHERE f.round_id = m.round_id AND f.why = ?)) ORDER BY m.at",
        (person, since, FORGOTTEN),
    ):
        found.pop(row["key"], None)
        found[row["key"]] = Lately(str(row["key"]), str(row["came"]), datetime.fromtimestamp(row["at"], zone).date())
    return [*found.values(), *_sent(conn, chat, since, zone)]


def _sent(conn: sqlite3.Connection, chat: int, since: float, zone: ZoneInfo) -> list[Lately]:
    found = []
    for key, at in conn.execute(
        "SELECT idempotency_key, created_at FROM outbound WHERE bot = 'family' AND origin = 'core' "
        "AND state = 'CONFIRMED' AND chat_id = ? AND created_at >= ? ORDER BY id",
        (chat, datetime.fromtimestamp(since, UTC).isoformat()),
    ):
        kind, _, rest = str(key).partition(":")
        if kind in STARTED and kind != "find":  # which stands there by its matters
            day = datetime.fromisoformat(at).astimezone(zone).date()
            found.append(Lately(reminded(conn, rest) if kind == "reminder" else None, kind, day))
    newest = {(one.key, one.came): one for one in found}  # a course's reminders are one line
    return sorted(newest.values(), key=lambda one: one.day)


def reminded(conn: sqlite3.Connection, firing: str) -> str | None:
    row = conn.execute(
        "SELECT r.item_id FROM reminder_firing f JOIN reminder r ON r.id = f.reminder_id WHERE f.id = ?",
        (firing.partition(":")[0],),
    ).fetchone()
    return None if row is None or row[0] is None else f"item:{row[0]}"
