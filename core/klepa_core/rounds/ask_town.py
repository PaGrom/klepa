"""The one question about the home town (#638). Without it she cannot look up the weather or a place's hours at home.
She asks only when nothing at all says where they live, only in a look that would need it now, and once for the family:
what is known or believed is never asked, and a wrong town is corrected in words.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable

from .places import Places

SORT = "home town"  # `find.sort` of the question: it is no find, and none of the sorts a look can choose
ASKED = "rounds_town_asked"  # `host_setting`: when the question went out

INSTRUCTION = """

Their home town: nobody has ever said it, and nothing says it. If a matter of theirs on a day at home needs it now \
(the weather out of doors, the hours of a place that stands in many towns), you may ask them for it instead of \
bringing a find: klepa__ask_town, with the matter's number and the question in {language}, short, warm and in your own \
words, which says what you would look up with it. That ends the look. They are asked once and never again, so not out \
of curiosity, not for a matter that goes well without it, and not when anything deserves a message by itself: that \
goes first.\
"""


class AskTown:
    def __init__(self, conn: sqlite3.Connection, places: Places, *, clock: Callable[[], float] = time.time) -> None:
        self.conn, self.places, self.clock = conn, places, clock

    def may(self, person: str) -> bool:
        """Nothing is known, as far as these very lines were read, and nobody of the family was asked."""
        return not self.asked() and self.places.where(person).nothing

    def why_not(self, person: str, key: str) -> str | None:
        """Why this matter is no reason to ask."""
        if not self.may(person):
            return "their town is not to be asked for: go on without it"
        if not self.places.where(person).quiet_day(*self.places.days_of(person, key)):
            return "about: a matter of one day on which they are at home"
        return None

    def asked(self) -> bool:
        return self.conn.execute("SELECT 1 FROM host_setting WHERE key = ?", (ASKED,)).fetchone() is not None

    def sent(self) -> None:
        """Inside the transaction that sends it."""
        self.conn.execute("INSERT OR REPLACE INTO host_setting(key, value) VALUES (?, ?)", (ASKED, str(self.clock())))
