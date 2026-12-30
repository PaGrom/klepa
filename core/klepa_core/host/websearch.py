"""Web search (#63): what a query may say, and the log of every one.

OpenClaw's own `web_search` runs the search; the adapter asks Core about each query before it leaves. Core refuses one
that holds a stand-in, an e-mail address or a long number, and keeps to the limits. This stops identifiers that slip
in, not meaning: a query can still say something private in plain words (docs/architecture.md: Web search).
"""

from __future__ import annotations

import math
import re
import sqlite3
import time
import unicodedata
from collections.abc import Callable
from datetime import datetime
from zoneinfo import ZoneInfo

from ..db import transaction
from ..events import EventLog
from ..rounds import NOT_A_ROUND
from .messages import session_start

WEB_SEARCH = "web_search"
MAX_QUERY = 200  # characters
MAX_RESULTS = 5  # of one search
MONTH = 1000  # allowed searches the household has in MONTH_DAYS, unless the config says another number (#638)
MONTH_DAYS = 31  # the last ones, at each query: so no month of the provider's holds more, wherever it begins
DAY_LIMIT = 100  # and one person in a day of the family's time zone: no talk empties the month for the others
RUN_LIMIT = 5  # and in one run: what they bring stays within the outside text one turn may read
ROUND_RUN_LIMIT = 10  # in one look of the rounds (#638), which has a small share of what a person's turn has
ROUND_PART = 0.8  # of the household's month, after which looks may search no more: the rest is always the people's
ROUND_DAYS = 3  # daily parts of that: what all the looks of one day may take, evenly for each person with the mode
WORDS_DAYS = 30  # a query is kept, words and all
LOG_DAYS = 32  # and that there was one: longer than MONTH_DAYS, which are counted from the log
MAX_DIGITS = 6  # of one number

# Why a search was refused, as the model reads it.
REASONS = {
    "empty": "The query is empty. Write what to look up.",
    "long": f"The query is longer than {MAX_QUERY} characters. Say it shorter.",
    "stand_in": "The query names a member of the family. Search in general words, without the person.",
    "email": "The query holds an e-mail address, which may not leave. Search without it.",
    "digits": "The query holds a long number (7 digits or more), which may not leave. Search without it.",
    "changed": "This call was already answered for other words. Search again in a new call.",
    "day_limit": "This person has used up today's searches. Say you can search again tomorrow.",
    "month_limit": "The household has used up its searches. Say so, and that you can search again from {when}.",
    "run_limit": "That is enough searches for one answer. Answer from what you found, or say what is missing.",
    "off": "Web search is not available in this turn.",
}

_STAND_IN = re.compile(r"(?<![^\W_])(?:member|surname|user)\d+(?![^\W_])", re.IGNORECASE)  # standins.py's three forms
_EMAIL = re.compile(r"\S@\S")
_BETWEEN = r"(?:[\s.\-\u2010-\u2015\u2212()/+_:'\u2019\u00b7]|,(?=\d))"  # what may stand between a number's digits
_NUMBER = re.compile(rf"\d(?:{_BETWEEN}*\d)*")
_PLUS = re.compile(r"(?<![\w+])\+[\s(]*$")  # a phone number's, not the one of "c++"
_YEAR = r"(?:19|20)\d\d"
_MONTH = r"(?:0?[1-9]|1[0-2])"
_MONTHDAY = r"(?:0?[1-9]|[12]\d|3[01])"
_DATE = re.compile(
    rf"(?<!\d)(?:{_MONTHDAY}[.\-/ ]{_MONTH}[.\-/ ]{_YEAR}|{_YEAR}[.\-/ ]{_MONTH}(?:[.\-/ ]{_MONTHDAY})?)(?!\d)"
)
_CLOCK = re.compile(r"(?<![\d:])(?:[01]?\d|2[0-3]):[0-5]\d(?![\d:])")
_YEARS = re.compile(rf"(?<!\d){_YEAR}(?!\d)")


def _digits(text: str) -> int:
    return sum(char.isdigit() for char in text)


def _long_number(text: str) -> bool:
    """A number of 7 digits or more, however it is spaced. Dates, times of day and years beside it are not counted,
    unless it starts like a phone number (+, or a 0 of no date or time): there a group like a year is part of it."""
    for found in _NUMBER.finditer(text):
        number = found.group()
        undated = _CLOCK.sub(" ", _DATE.sub(" ", number)).strip()
        left = _digits(_YEARS.sub(" ", undated))
        if left and (undated.startswith("0") or _PLUS.search(text[: found.start()])):
            left = _digits(number)
        if left > MAX_DIGITS:
            return True
    return False


# what Unicode says to show nothing for, and does not count as Cf: joiners, fillers, and selectors of a letter's look
_UNSEEN = {0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x3164, 0xFFA0, *range(0x180B, 0x1810), *range(0xFE00, 0xFE10),
           *range(0xE0100, 0xE01F0)}  # fmt: skip


def unhidden(text: str) -> str:
    """Full-width letters and digits as plain ones, and no invisible characters: they must not hide a number or a
    name."""
    plain = unicodedata.normalize("NFKC", text)
    return "".join(char for char in plain if unicodedata.category(char) != "Cf" and ord(char) not in _UNSEEN)


def problem(query: object) -> str | None:
    """Why this query may not leave, as a key of REASONS; None when it may."""
    if not isinstance(query, str):
        return "empty"
    if len(query) > MAX_QUERY:
        return "long"
    text = unhidden(query)
    if not text.strip():
        return "empty"
    if _STAND_IN.search(text):
        return "stand_in"
    if _EMAIL.search(text):
        return "email"
    return "digits" if _long_number(text) else None


class WebSearches:
    def __init__(
        self,
        conn: sqlite3.Connection,
        events: EventLog,
        *,
        zone: ZoneInfo,
        month: int = MONTH,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn, self.events, self.zone, self.month, self.clock = conn, events, zone, month, clock

    def ask(
        self, person_id: str, run_id: str, tool_call_id: str, query: object, *, a_round: bool = False
    ) -> str | None:
        """Whether this query may leave: None, or a key of REASONS. A yes is for these words only: the same call asked
        again gets the same answer and counts once, and other words under its id get none. `a_round`: a look of the
        rounds asks (#638)."""
        with transaction(self.conn):
            known = self.conn.execute(
                "SELECT query, refused FROM web_search_log WHERE run_id = ? AND tool_call_id = ?",
                (run_id, tool_call_id),
            ).fetchone()
            if known is not None:
                if known["refused"] is not None:
                    return str(known["refused"])
                return None if known["query"] == query else "changed"
            over = self.over_round_limit if a_round else self._over_limit
            refused = problem(query) or over(person_id, run_id)
            self.conn.execute(
                "INSERT INTO web_search_log(person_id, at, day, run_id, tool_call_id, query, refused) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (person_id, self.clock(), self._day(), run_id, tool_call_id, None if refused else query, refused),
            )
            self.events.log(WEB_SEARCH, {"person": person_id, "refused": refused})
        return refused

    def reason(self, refused: str) -> str:
        """What the model reads of a refusal `ask` gave."""
        return REASONS[refused].format(when=self._again()) if refused == "month_limit" else REASONS[refused]

    def in_month(self) -> int:
        """The searches the household was allowed in the last MONTH_DAYS. One that failed counts too: the provider bills
        only those it answered, so this is never too low."""
        row = self.conn.execute(
            "SELECT COUNT(*) FROM web_search_log WHERE at > ? AND refused IS NULL", (self._month_start(),)
        ).fetchone()
        return int(row[0])

    def today(self, person_id: str) -> int:
        """The searches this person's own turns were allowed today."""
        row = self.conn.execute(
            "SELECT COUNT(*) FROM web_search_log WHERE person_id = ? AND day = ? AND refused IS NULL "
            f"AND run_id {NOT_A_ROUND}",
            (person_id, self._day()),
        ).fetchone()
        return int(row[0])

    def forget_old(self) -> int:
        """Take the words of what is older than WORDS_DAYS, and drop what is older than LOG_DAYS; how many rows went.
        But a person's last search stays, without its words, as long as the session it was made in, which still holds
        what came of it (#802)."""
        now = self.clock()
        oldest = now - LOG_DAYS * 86400
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE web_search_log SET query = NULL WHERE at < ? AND query IS NOT NULL", (now - WORDS_DAYS * 86400,)
            )
            last = [
                int(row["id"])
                for row in self.conn.execute(
                    "SELECT MAX(id) AS id, person_id, MAX(at) AS at FROM web_search_log WHERE refused IS NULL "
                    "GROUP BY person_id"
                ).fetchall()
                if float(row["at"]) < oldest and float(row["at"]) >= session_start(self.conn, str(row["person_id"]))
            ]
            marks = ", ".join("?" * len(last))
            return self.conn.execute(
                f"DELETE FROM web_search_log WHERE at < ? AND id NOT IN ({marks})", (oldest, *last)
            ).rowcount

    def _day(self) -> str:
        return datetime.fromtimestamp(self.clock(), self.zone).date().isoformat()

    def _over_limit(self, person_id: str, run_id: str) -> str | None:
        in_run = self.conn.execute(
            "SELECT COUNT(*) FROM web_search_log WHERE run_id = ? AND refused IS NULL", (run_id,)
        ).fetchone()
        if int(in_run[0]) >= RUN_LIMIT:
            return "run_limit"
        if self.in_month() >= self.month:
            return "month_limit"
        return "day_limit" if self.today(person_id) >= DAY_LIMIT else None

    def over_round_limit(self, person_id: str, run_id: str) -> str | None:
        """Why a look of this person's rounds may not search now. People come first: the last part of the month is
        theirs, and what a fault could take in a day is little."""
        most = int(self.month * ROUND_PART)
        row = self.conn.execute(
            "SELECT (SELECT COUNT(*) FROM web_search_log WHERE run_id = :run AND refused IS NULL), "
            "(SELECT COUNT(*) FROM web_search_log WHERE person_id = :person AND day = :day AND refused IS NULL "
            "AND run_id IN (SELECT run_id FROM round WHERE run_id IS NOT NULL)), "
            "(SELECT COUNT(*) FROM round_pref WHERE on_since IS NOT NULL)",
            {"run": run_id, "person": person_id, "day": self._day()},
        ).fetchone()
        if int(row[0]) >= ROUND_RUN_LIMIT:
            return "run_limit"
        if self.in_month() >= most:
            return "month_limit"
        return "day_limit" if int(row[1]) >= ROUND_DAYS * most / MONTH_DAYS / max(int(row[2]), 1) else None

    def _month_start(self) -> float:
        return self.clock() - MONTH_DAYS * 86400

    def _again(self) -> str:
        """The minute from which the household may search again: when so many of its searches are MONTH_DAYS old that
        one is free."""
        row = self.conn.execute(
            "SELECT at FROM web_search_log WHERE at > ? AND refused IS NULL ORDER BY at DESC LIMIT 1 OFFSET ?",
            (self._month_start(), self.month - 1),
        ).fetchone()
        at = self.clock() if row is None else float(row["at"]) + MONTH_DAYS * 86400
        return f"{datetime.fromtimestamp(math.ceil(at / 60) * 60, self.zone):%Y-%m-%d %H:%M}"
