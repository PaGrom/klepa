"""What a look leaves for a later one (#638): a matter to be looked at again at a time that is known, and the matters
it named beside its find. Both stand at the top of a later picture, once.

Core keeps the matter's key, the time, a reason out of a fixed list and the questions that were asked, which Core let
through then. No word of the run and nothing that was seen waits for weeks.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta
from datetime import time as time_of_day
from zoneinfo import ZoneInfo

from ..host.websearch import WEB_SEARCH
from ..recurrence import in_quiet_hours, place
from .clean import texts
from .mark import Marks
from .near import near
from .picture import Pictures
from .said import Seen
from .still import Still
from .store import FORGOTTEN

STANDS = "a time that stands there"
BECAUSE = (STANDS, "forecast not clear yet", "answer expected", "no answer from the source")
MOST_TIMES, MOST_A_DAY, MOST_A_WEEK, MOST_WAITING = 2, 2, 5, 5
AHEAD_DAYS = 60
AFTER_MINUTES = 60  # how long after a time that stands there one may look


class Unfit(Exception):
    """Why an ending is not taken, as the model reads it."""


def moment_of(text: str, zone: ZoneInfo, end: bool = False) -> datetime:
    """ "YYYY-MM-DD HH:MM", or a day alone: its beginning, or its end."""
    try:
        said = datetime.fromisoformat(text.strip())
        if said.tzinfo is not None:
            raise ValueError
    except ValueError:
        raise Unfit(f"a time is written YYYY-MM-DD HH:MM, not {text[:40]!r}") from None
    whole_day = len(text.strip()) <= 10
    return place(said.date(), time_of_day(23, 59) if whole_day and end else said.time(), zone)


class Again:
    def __init__(self, pictures: Pictures, marks: Marks, still: Still, quiet: tuple[time_of_day, time_of_day]) -> None:
        self.pictures, self.marks, self.still, self.quiet = pictures, marks, still, quiet
        self.conn: sqlite3.Connection = pictures.conn
        self.zone = pictures.zone

    # ---- to set one --------------------------------------------------------------------------------------------------
    def fits(self, person: str, key: str, at: datetime, because: str, seen: Seen) -> None:
        """Refuses a time that rests on nothing, and one more than there may be."""
        now = datetime.fromtimestamp(self.pictures.clock(), self.zone)
        if because not in BECAUSE:
            raise Unfit(f"because is one of: {', '.join(BECAUSE)}")
        if at <= now:
            raise Unfit("at: that is over already")
        if at > now + timedelta(days=AHEAD_DAYS):
            raise Unfit(f"at: {AHEAD_DAYS} days ahead at most")
        if in_quiet_hours(at, self.quiet, self.zone):
            begin, end = self.quiet
            raise Unfit(f"at: not in the quiet hours, {begin:%H:%M} to {end:%H:%M}")
        if (its := self._its_time(person, key)) is not None and at >= its:
            raise Unfit("at: that is not before the matter itself; if it cannot wait, bring it now")
        if because == STANDS:
            if not self._stands(at, now.date(), seen):
                raise Unfit("at: that time stands in nothing you were shown; up to an hour after one that does")
        elif at.strftime("%H:%M") not in (hours := self._regular(person, at.date())):
            raise Unfit(f"at: for this reason one of their own times: {', '.join(hours) or 'none on that day'}")
        self._bounds(person, key, at)

    def _bounds(self, person: str, key: str, at: datetime) -> None:
        rows = self.conn.execute(
            "SELECT about, at, state FROM round_again WHERE person_id = ? AND set_by = 'klepa'", (person,)
        ).fetchall()
        if sum(row["about"] == key for row in rows if row["state"] != "dropped") >= MOST_TIMES:
            raise Unfit(f"this matter was put off {MOST_TIMES} times already: bring what is known, or leave it")
        days = [datetime.fromtimestamp(row["at"], self.zone).date() for row in rows if row["state"] != "dropped"]
        full = (
            sum(day == at.date() for day in days) >= MOST_A_DAY
            or sum(day.isocalendar()[:2] == at.date().isocalendar()[:2] for day in days) >= MOST_A_WEEK
            or sum(row["state"] == "waiting" for row in rows) >= MOST_WAITING
        )
        if full:
            raise Unfit("no more looks can be put off to then: bring what is known, or leave it")

    def _its_time(self, person: str, key: str) -> datetime | None:
        things = near(self.pictures.own, self.pictures.week, person, today := self.pictures.today(), 366)
        one = next((one for one in things if one.seen.key == key and one.how == "" and one.day >= today), None)
        if one is None:
            return None
        return place(one.day, time_of_day.fromisoformat(one.hour) if one.hour else time_of_day(23, 59), self.zone)

    @staticmethod
    def _stands(at: datetime, today: date, seen: Seen) -> bool:
        """The day was named, and the hour within the last one; or a day other than today, at any hour."""
        named = seen.has(at.date())
        minute = at.hour * 60 + at.minute
        hour = any(0 <= minute - (int(one[:2]) * 60 + int(one[3:])) <= AFTER_MINUTES for one in seen.times)
        return (named and at.date() != today) or (hour and (named or at.weekday() in seen.weekdays))

    def _regular(self, person: str, day: date) -> list[str]:
        row = self.conn.execute("SELECT times, days FROM round_pref WHERE person_id = ?", (person,)).fetchone()
        if row is None or day.isoweekday() not in json.loads(row["days"]):
            return []
        return sorted(str(one) for one in json.loads(row["times"]))

    def put(self, look: int, person: str, key: str, at: datetime, because: str, now: float) -> None:
        asked = [
            [row["tool"], row["words"]]
            for row in self.conn.execute(
                "SELECT tool, words FROM round_question WHERE round_id = ? AND state = 'asked' ORDER BY id", (look,)
            )
        ]
        before = self.conn.execute(
            "SELECT COUNT(*) FROM round_again WHERE person_id = ? AND about = ? AND state != 'dropped'", (person, key)
        ).fetchone()[0]
        self.conn.execute(
            "INSERT INTO round_again(person_id, about, set_by, at, because, questions, times, state, made_at) "
            "VALUES (?, ?, 'klepa', ?, ?, ?, ?, 'waiting', ?)",
            (person, key, at.timestamp(), because, json.dumps(asked, ensure_ascii=False), int(before) + 1, now),
        )

    # ---- when it has come --------------------------------------------------------------------------------------------
    def drop_over(self, now: float) -> None:
        """What has come and is not to be looked at any more: done, gone, kept from them or told meanwhile."""
        for row in self.conn.execute(
            "SELECT * FROM round_again WHERE state = 'waiting' AND at <= ?", (now,)
        ).fetchall():
            if self.still.against(str(row["person_id"]), str(row["about"]), float(row["made_at"])) is not None:
                self.conn.execute("UPDATE round_again SET state = 'dropped' WHERE id = ?", (row["id"],))

    def first(self, look: int, person: str) -> list[tuple[str, str]]:
        """What stands at the top of this look's picture, and why. The old questions may be put again as they were."""
        found: dict[str, str] = {}
        for row in self.conn.execute(
            "SELECT * FROM round_again WHERE round_id = ? AND state = 'done' ORDER BY id", (look,)
        ).fetchall():
            if self.still.against(person, str(row["about"]), float(row["made_at"])) is not None:
                continue
            asked = []
            for tool, words in json.loads(row["questions"]):
                parts = [words] if tool == WEB_SEARCH else texts(json.loads(words))
                if self.marks.problem(person, parts, fields=tool != WEB_SEARCH) is None:
                    self.marks.offer(look, str(tool), str(row["about"]), str(words))
                    asked.append(f"{tool}: {words}")
            again = f"; asked then, and may be put once more word for word: {'; '.join(asked)}" if asked else ""
            found[str(row["about"])] = f"you put it off to now: {row['because']}{again}"
        for row in self._named(look, person):
            for key in json.loads(row["also"]):
                if self.still.against(person, str(key), float(row["made_at"])) is None:
                    found.setdefault(str(key), "you named it beside your last find")
        return list(found.items())

    def _named(self, look: int, person: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT id, also, made_at FROM find WHERE person_id = ? AND round_id < ? AND also IS NOT NULL "
            "AND why IS NOT ? ORDER BY id",
            (person, look, FORGOTTEN),
        ).fetchall()

    def ended(self, look: int, person: str, *, well: bool) -> None:
        """What stood at the top has had its once; of a look that failed it waits for the next."""
        if well:
            for row in self._named(look, person):
                self.conn.execute("UPDATE find SET also = NULL WHERE id = ?", (row["id"],))
        else:
            self.conn.execute(
                "UPDATE round_again SET state = 'waiting', round_id = NULL WHERE round_id = ? AND state = 'done'",
                (look,),
            )
