"""What a person sets of their own rounds in words (#638): whether, when, where not to look, what to watch for, what
not to write about, and what she looked at. One's own things only, in one's own chat; and in a turn that has read
a stranger's words nothing is changed, for those may ask for anything.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable
from datetime import datetime, timedelta
from datetime import time as time_of_day
from typing import TYPE_CHECKING, Any

from ..db import transaction
from ..host.tools import ToolRefused
from ..host.websearch import WEB_SEARCH
from ..knowledge import quoted_in
from ..links.desk import Said
from ..recurrence import in_quiet_hours
from .people import People
from .picture import said_day
from .sorts import SORTS
from .store import FORGOTTEN, given, on_since, wishes, without

if TYPE_CHECKING:
    from .look import Look

MOST_WISHES, WISH_CHARS = 10, 200
MOST_TIMES = 3
THIS = "this"  # quiet: what the last find was about
SENT_DAYS = 14
QUIET_SORTS = tuple(sort for sort in SORTS if sort not in ("asked for", "other"))
_HOUR = re.compile(r"(\d{1,2})(?::(\d\d))?")
STRANGERS = (
    "This turn has read their mail, a page or the like, and nothing of this is changed in it. Ask them whether to do "
    "it: their next message decides."
)


class Mine:
    """`said`: what the person surely wrote themselves in the message the turn answers, None when that is not known;
    `read`: whether that run has read what a stranger wrote; `sweep`: takes out what was forgotten (forget.py)."""

    def __init__(
        self,
        people: People,
        look: Look,
        said: Callable[[str, int, int], str | None],
        read: Callable[[str], bool],
        sweep: Callable[[], None] = lambda: None,
    ) -> None:
        self.people, self.look, self.said, self.read, self.sweep = people, look, said, read, sweep
        self.conn: sqlite3.Connection = people.conn

    async def ask(self, person: str, chat: int, row_id: int, attempt: str, args: dict[str, Any]) -> Said:
        if self.people.chats.get(person) != chat:
            raise ToolRefused("only in their own chat with you", reason="rounds chat")
        does, value = str(args["does"]), str(args.get("value") or "").strip()
        if does == "show":
            self.sweep()
            return Said(self._show(person))
        if self.read(attempt.rpartition("@")[0]):
            raise ToolRefused(STRANGERS, reason="rounds stranger")
        if does in ("on", "off"):
            if does == "on" and self.said(person, chat, row_id) is None:  # a button's words, or somebody else's
                raise ToolRefused("Only their own written word turns it on: ask them.", reason="rounds word")
            return Said(self._turn(person, on=does == "on"))
        if not value:
            raise ToolRefused(f"{does} needs a value", reason="rounds value")
        if does == "wish":
            return Said(self._wish(person, chat, row_id, value))
        return Said(getattr(self, f"_{does}")(person, value))

    # ---- whether and when --------------------------------------------------------------------------------------------
    def _turn(self, person: str, *, on: bool) -> str:
        if on and not given(self.conn, person):
            raise ToolRefused("The owner has not given it to them.", reason="rounds given")
        if not self.people.by_word(person, on=on):
            return f"It was {'on' if on else 'off'} already."
        if not on:
            return "Off: you write first no more. What they wished to be told is kept, should they turn it on again."
        also, asks = self.people.sees(person)
        looks = ", ".join(["the family's plans and papers", *also])
        return (
            f"On. Tell them, short and in your own words: {self._times_said(person)} you look whether there is "
            f"something they should know, and write first, two messages a day at most, else you stay silent; you look "
            f"at {looks}; {'no name, address or whole day goes into the web; ' if asks else ''}what you find for them "
            "you tell nobody else; all of it can be changed in words, and turned off."
        )

    def _times_said(self, person: str) -> str:
        days = self.people.days(person)
        on = "" if len(days) == 7 else f" on days {', '.join(map(str, days))} of the week (1 is Monday)"
        *most, last = self.people.times(person)
        return f"at {', '.join(most)}{' and ' if most else ''}{last}{on}"

    def _times(self, person: str, value: str) -> str:
        hours = set()
        for one in filter(None, re.split(r"[\s,;]+", value)):
            found = _HOUR.fullmatch(one)
            if found is None or int(found[1]) > 23 or int(found[2] or 0) > 59:
                raise ToolRefused('times: "09:00, 20:00"', reason="rounds times")
            hours.add(time_of_day(int(found[1]), int(found[2] or 0)))
        if not 0 < len(hours) <= MOST_TIMES:
            raise ToolRefused(f"{MOST_TIMES} times a day at most, not more", reason="rounds times")
        zone, quiet = self.people.zone, self.people.quiet
        if any(in_quiet_hours(datetime(2027, 1, 1, one.hour, one.minute, tzinfo=zone), quiet, zone) for one in hours):
            raise ToolRefused(
                f"from {quiet[0]:%H:%M} to {quiet[1]:%H:%M} you write to nobody: ask for another time",
                reason="rounds times",
            )
        self._set(person, "times", [f"{one:%H:%M}" for one in sorted(hours)])
        return f"From now on {self._times_said(person)}."

    def _days(self, person: str, value: str) -> str:
        days = {int(one) for one in re.findall(r"\d+", value)}
        if not days or not days <= set(range(1, 8)):
            raise ToolRefused('days: "1, 2, 3", 1 is Monday and 7 is Sunday', reason="rounds days")
        self._set(person, "days", sorted(days))
        return f"From now on {self._times_said(person)}."

    def _set(self, person: str, what: str, value: object) -> None:
        with transaction(self.conn):
            self.people._pref(person, f"{what} = ?", json.dumps(value))

    # ---- where not to look -------------------------------------------------------------------------------------------
    def _there(self, person: str) -> dict[str, str]:
        """What a look of theirs may have besides the family's own, by its name for a tool, and what they call it."""
        hub = self.look.hub
        found = {} if hub is None else {one.id: one.title for one, _ in hub.for_round(person, ()).values()}
        return found | ({WEB_SEARCH: "the web search"} if self.look.may_search(person) else {})

    @staticmethod
    def _sort(value: str) -> str | None:
        return found if (found := value.casefold()) in QUIET_SORTS else None

    def _is_there(self, person: str, value: str) -> bool:
        return value.casefold() in {one.casefold() for pair in self._there(person).items() for one in pair}

    def _named(self, person: str, value: str) -> str:
        there = self._there(person)
        for name, title in there.items():
            if value.casefold() in (name.casefold(), title.casefold()):
                return name
        these = ", ".join(there) or "nothing"
        raise ToolRefused(
            f"besides the family's own you look at: {these}",
            reason="rounds module",
        )

    def _without(self, person: str, value: str) -> str:
        """The weather is one of these and a sort too: "not the weather" holds with no such module here, and for what
        the web says of it."""
        if sort := self._sort(value):
            with transaction(self.conn):
                mute(self.conn, person, "sort", sort, None, self.people.clock())
            if not self._is_there(person, value):
                return f"You do not write first about it any more: {sort}."
        name = self._named(person, value)
        self._set(person, "without", sorted({*without(self.conn, person), name}))
        return f"You no longer look at {name} by yourself. When they ask, you still do."

    def _with(self, person: str, value: str) -> str:
        if sort := self._sort(value):
            sql = "UPDATE taste SET undone_at = ? WHERE person_id = ? AND kind = 'sort' AND value = ? "
            self.conn.execute(sql + "AND undone_at IS NULL", (self.people.clock(), person, sort))
            if not self._is_there(person, value):
                return f"You may write first about it again: {sort}."
        name = self._named(person, value)
        self._set(person, "without", sorted(without(self.conn, person) - {name}))
        return f"You look at {name} by yourself again."

    # ---- what to watch for, and what not to write about --------------------------------------------------------------
    def _wish(self, person: str, chat: int, row_id: int, value: str) -> str:
        said = self.said(person, chat, row_id)
        if said is None or not quoted_in(value, said):
            raise ToolRefused(
                "a wish is their own sentence, word for word from this message of theirs", reason="rounds wish"
            )
        if len(value) > WISH_CHARS:
            raise ToolRefused(f"a wish has {WISH_CHARS} characters at most", reason="rounds wish")
        there = wishes(self.conn, person)
        if any(one.words.casefold() == value.casefold() for one in there):
            return "That is among their wishes already."
        if len(there) >= MOST_WISHES:
            raise ToolRefused(f"{MOST_WISHES} wishes at most: ask which one goes", reason="rounds wish")
        message = self.conn.execute("SELECT message_id FROM host_message WHERE id = ?", (row_id,)).fetchone()
        self.conn.execute(
            "INSERT INTO round_interest(person_id, words, chat_id, message_id, at) VALUES (?, ?, ?, ?, ?)",
            (person, value, chat, int(message["message_id"]), self.people.clock()),
        )
        if on_since(self.conn, person) is None:
            return "Noted, but writing first is off for them: say so, and ask whether to turn it on."
        return "Noted: you look for it at your times, and write when it has come. No reminder is needed for it."

    def _quiet(self, person: str, value: str) -> str:
        now = self.people.clock()
        if value.casefold() in QUIET_SORTS:
            mutes: list[tuple[str, str, int | None]] = [("sort", value.casefold(), None)]
        elif value.casefold() == THIS:
            row = self.conn.execute(
                "SELECT id, round_id FROM find WHERE person_id = ? AND state = 'sent' AND why IS NOT ? "
                "ORDER BY sent_at DESC LIMIT 1",
                (person, FORGOTTEN),
            ).fetchone()
            keys = [] if row is None else told_keys(self.conn, int(row["round_id"]))
            mutes = [("matter", key, int(row["id"])) for key in keys]
        else:
            raise ToolRefused(f"quiet: {THIS}, or one of {', '.join(QUIET_SORTS)}", reason="rounds quiet")
        if not mutes:
            raise ToolRefused("You wrote them nothing yet that this could be about.", reason="rounds quiet")
        with transaction(self.conn):
            for kind, what, find in mutes:
                mute(self.conn, person, kind, what, find, now)
        return "You do not write first about it any more."

    def _undo(self, person: str, value: str) -> str:
        """A wish or a mute, by the number `show` gives it."""
        kind, number, now = value[:1].lower(), value[1:], self.people.clock()
        if not number.isdigit() or kind not in "wm":
            raise ToolRefused("undo takes a number from show: w3 or m5", reason="rounds undo")
        with transaction(self.conn):
            if kind == "w":  # by a word it goes with its words: nothing is left to undo
                sql = "UPDATE round_interest SET ended_at = ?, words = '' WHERE id = ? AND person_id = ?"
            else:
                sql = "UPDATE taste SET undone_at = ? WHERE id = ? AND person_id = ?"
            done = self.conn.execute(f"{sql} AND {'ended' if kind == 'w' else 'undone'}_at IS NULL",
                                     (now, int(number), person)).rowcount  # fmt: skip
        if not done:
            raise ToolRefused("there is no such number of theirs: see show", reason="rounds undo")
        return "You no longer watch for that." if kind == "w" else "You may write first about that again."

    # ---- show --------------------------------------------------------------------------------------------------------
    def _show(self, person: str) -> str:
        people, now = self.people, self.people.clock()
        on, moment = on_since(self.conn, person), people.next_at(person)
        out = without(self.conn, person)
        lines = [f"Writing first: {'off' if on is None else f'on, {self._times_said(person)}'}."]
        if on is not None and moment is not None:
            lines.append(f"The next look: {moment:%A %Y-%m-%d %H:%M}.")
        lines.append(f"Looked at: the family's plans and papers, {', '.join(set(self._there(person)) - out) or '-'}.")
        lines += [f"Not looked at, as they asked: {', '.join(sorted(out))}."] if out else []
        lines += self._today(person, now) + self._later(person)
        lines += self._listed("Their wishes", [f"w{one.id}: {one.words}" for one in wishes(self.conn, person)])
        lines += self._listed("Not written about, as they asked", self._mutes(person))
        lines += self._listed("Written first lately (forget takes the find:… id)", self._sent(person, now))
        if self.look.searches is not None and WEB_SEARCH in self._there(person):
            left = max(self.look.searches.month - self.look.searches.in_month(), 0)
            lines.append(f"Web searches left this month for the whole family: {left}.")
        return "\n".join(lines)

    @staticmethod
    def _listed(head: str, lines: list[str]) -> list[str]:
        return [f"{head}:", *(f"- {one}" for one in lines)] if lines else []

    def _time(self, at: float) -> datetime:
        return datetime.fromtimestamp(at, self.people.zone)

    def _today(self, person: str, now: float) -> list[str]:
        """What each look of today did: the questions it put outside, in the words that left, and how it ended."""
        since = datetime.combine(self._time(now).date(), time_of_day(), self.people.zone).timestamp()
        lines = []
        for row in self.conn.execute(
            "SELECT * FROM round WHERE person_id = ? AND queued_at >= ? AND state = 'done' ORDER BY id", (person, since)
        ).fetchall():
            asked = [
                f"{one['tool']} “{one['words']}”"
                for one in self.conn.execute(
                    "SELECT tool, words FROM round_question WHERE round_id = ? AND state = 'asked' "
                    "AND words IS NOT NULL AND why IS NOT ? ORDER BY id",
                    (row["id"], FORGOTTEN),
                )
            ]
            ended = {"bring": "found something", "look_again": "will look again later"}.get(
                row["ending"], "nothing new"
            )
            opened = [
                text
                for one in self.conn.execute(
                    "SELECT key FROM round_matter WHERE round_id = ? AND came != 'shown' ORDER BY at", (row["id"],)
                )
                if (text := self._label(person, str(one["key"]))) is not None
            ]
            parts = [f"looked at {'; '.join(opened)}"] if opened else []
            parts += [f"asked outside: {'; '.join(asked)}"] if asked else []
            lines.append(f"{self._time(row['queued_at']):%H:%M}: {'; '.join([*parts, ended])}")
        return self._listed("Looks today", lines) or ["No look today yet."]

    def _later(self, person: str) -> list[str]:
        rows = self.conn.execute(
            "SELECT about, at FROM round_again WHERE person_id = ? AND state = 'waiting' ORDER BY at", (person,)
        ).fetchall()
        lines = [
            f"{self._time(row['at']):%A %Y-%m-%d %H:%M}: {self._label(person, str(row['about'])) or 'a matter'}"
            for row in rows
        ]
        return self._listed("Put off till", lines)

    def _mutes(self, person: str) -> list[str]:
        lines = []
        for row in self.conn.execute(
            "SELECT id, kind, value FROM taste WHERE person_id = ? AND undone_at IS NULL ORDER BY id", (person,)
        ).fetchall():
            what = str(row["value"])
            if row["kind"] == "matter":
                what = self._label(person, what) or "an earlier matter"
            lines.append(
                f"m{row['id']}: {'' if row['kind'] != 'sender' else 'anything from '}{' '.join(what.split())[:120]}"
            )
        return lines

    def _sent(self, person: str, now: float) -> list[str]:
        """By day and by what it was about, not by its words: those may rest on a stranger's."""
        since = now - timedelta(days=SENT_DAYS).total_seconds()
        rows = self.conn.execute(
            "SELECT * FROM find WHERE person_id = ? AND state = 'sent' AND why IS NOT ? AND sent_at > ? ORDER BY id",
            (person, FORGOTTEN, since),
        ).fetchall()
        return [
            f"find:{row['id']}, {said_day(self._time(row['sent_at']).date())}, {row['sort']}, about "
            f"{self._label(person, str(row['about'])) or 'something forgotten'}"
            for row in rows
        ]

    def _label(self, person: str, key: str) -> str | None:
        return self.look.pictures.label(person, key)


def told_keys(conn: sqlite3.Connection, look: int) -> list[str]:
    """What this look told of."""
    rows = conn.execute("SELECT key FROM round_matter WHERE round_id = ? AND came = 'told' ORDER BY at, key", (look,))
    return [str(row["key"]) for row in rows]


def mute(conn: sqlite3.Connection, person: str, kind: str, value: str, find: int | None, now: float) -> None:
    """Inside a transaction; once for each thing."""
    conn.execute(
        "INSERT INTO taste(person_id, kind, value, find_id, at) SELECT ?, ?, ?, ?, ? WHERE NOT EXISTS (SELECT 1 "
        "FROM taste WHERE person_id = ? AND kind = ? AND value = ? AND undone_at IS NULL)",
        (person, kind, value, find, now, person, kind, value),
    )
