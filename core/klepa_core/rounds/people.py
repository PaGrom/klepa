"""Who has the rounds (#638), and what each is told of it. The owner turns them on for themselves; another member is
only asked, and answers in their own chat. After a restore nobody has them until they say so again.

`round_pref` says how it stands: `given_at` while the owner gives it, `on_since` while it is on, `off_why` why not.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import datetime, timedelta
from datetime import time as time_of_day
from zoneinfo import ZoneInfo

from ..buttons import ROUNDS_ACTION, callback_data
from ..db import transaction
from ..events import EventLog
from ..gatekeeper.outbox import Outbox
from ..locale import Locale
from ..recurrence import in_quiet_hours, place, quiet_end
from .store import given, on_since, wishes

ROUNDS = "rounds"  # the first part of the outbox's keys
BUTTON_SECONDS = 30 * 86400.0
WEEK_SECONDS = 7 * 86400.0
AHEAD_DAYS = 8
USUAL = ("11:00", "15:00", "18:00")
UNTOUCHED = '["11:00","18:00"]'  # the column's default, letter for letter: what a person set has a space in it

Sees = Callable[[str], tuple[Sequence[str], bool]]  # what a look of theirs looks at besides, and whether that asks


class People:
    """`chats`: each member's Telegram id. `sees`: the titles of the modules that a look of theirs has, and whether
    anything of it asks outside."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        outbox: Outbox,
        locale: Locale,
        chats: Mapping[str, int],
        names: Mapping[str, str],
        owner: str,
        zone: ZoneInfo,
        quiet: tuple[time_of_day, time_of_day],
        events: EventLog,
        *,
        sees: Sees = lambda person: ((), False),
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn, self.outbox, self.locale, self.chats, self.names = conn, outbox, locale, chats, names
        self.owner, self.zone, self.quiet, self.events = owner, zone, quiet, events
        self.sees, self.clock = sees, clock

        self._third_look()

    def _third_look(self) -> None:
        """The usual times were two until #1314. Who never set their own gets the third; an offer that waits for its
        answer keeps the two it named, as if they had set them. No row is made with the column's default any more, so
        this finds something once."""
        offered = "given_at IS NOT NULL AND on_since IS NULL AND off_why IS NULL"
        self.conn.execute(
            f"UPDATE round_pref SET times = CASE WHEN {offered} THEN ? ELSE ? END WHERE times = ?",
            (json.dumps(json.loads(UNTOUCHED)), json.dumps(USUAL), UNTOUCHED),
        )

    # ---- how it stands -----------------------------------------------------------------------------------------------
    def standing(self, person: str) -> str:
        """`on`, `offered` or `off`: declined and turned off by themselves are one for the owner."""
        row = self.conn.execute("SELECT * FROM round_pref WHERE person_id = ?", (person,)).fetchone()
        if row is None or row["given_at"] is None:
            return "off" if row is None or row["on_since"] is None else "on"
        if row["on_since"] is not None:
            return "on"
        return "off" if row["off_why"] == "word" else "offered"

    def looked(self, person: str) -> int:
        """How often in the last week: all that the owner sees of another's."""
        sql = "SELECT COUNT(*) FROM round WHERE person_id = ? AND state = 'done' AND ended_at > ?"
        return int(self.conn.execute(sql, (person, self.clock() - WEEK_SECONDS)).fetchone()[0])

    # ---- on the owner's card (modules/desk.py) -----------------------------------------------------------------------
    def is_on(self, person: str) -> bool:
        return self.standing(person) == "on"

    def line(self, person: str) -> str:
        say, name = self.locale.service_text, self.names[person]
        if (stands := self.standing(person)) == "on":
            return self.locale.count("looks", self.looked(person), person=name)
        if stands == "offered" and (goes := self._goes_at(person)) is not None:
            return say("module_rounds_offers", person=name, time=goes)
        return say("module_rounds_offered" if stands == "offered" else "module_own_has_not", person=name)

    def is_asked(self, person: str) -> bool:
        return self.standing(person) == "offered"

    def _goes_at(self, person: str) -> str | None:
        """The hour at which the question to them leaves, while it waits for the end of the quiet hours (#1296): the
        message's own. None once it has left; one that is only tried again is in another state."""
        row = self.conn.execute(
            "SELECT o.next_attempt_at FROM button_action b JOIN outbound o ON o.idempotency_key = b.outbound_key "
            "WHERE b.action = ? AND b.used_at IS NULL AND o.state = 'PENDING' AND o.next_attempt_at > ?",
            (f"{ROUNDS_ACTION}on:{person}", self.clock()),
        ).fetchone()
        return None if row is None else f"{datetime.fromtimestamp(float(row[0]), self.zone):%H:%M}"

    def button(self, person: str) -> tuple[str, str]:
        stands = self.standing(person)
        key = {"on": "module_own_off_button", "offered": "module_rounds_back_button"}.get(
            stands, "module_own_on_button" if person == self.owner else "module_rounds_offer_button"
        )
        return self.locale.service_text(key, person=self.names[person]), "on" if stands == "off" else "off"

    def turned(self, does: str, person: str) -> str:
        was = self.standing(person)
        (self.give if does == "on" else self.take)(person)
        on, off = "on" if self.is_on(person) else "asks", "taken_back" if was == "offered" else "off"
        how = on if does == "on" else off
        if how == "asks" and (goes := self._goes_at(person)) is not None:
            return self.locale.service_text("module_rounds_asks_later", person=self.names[person], time=goes)
        return self.locale.service_text(f"module_rounds_{how}", person=self.names[person])

    # ---- the owner's press -------------------------------------------------------------------------------------------
    def give(self, person: str) -> None:
        """For the owner it is on with that; anybody else is asked."""
        if self.standing(person) == "on" and given(self.conn, person):
            return
        with transaction(self.conn):
            self._pref(person, "given_at = ?, off_why = NULL, told_at = ?", self.clock(), self.clock())
            if person == self.owner:
                self.on(person)
                self._say(person, "on", self._intro("rounds_on") + "\n\n" + self.locale.text("rounds_words"))
            else:
                self._close(person)
                offer = self.locale.text("rounds_offer").format(owner=self.names[self.owner])
                self._ask(person, "offer", f"{offer}\n\n{self._about(person)}", "rounds_ask")
        self.events.log("rounds_given", {"person": person})

    def take(self, person: str) -> None:
        """Who had them is told; an offer that nobody answered goes without a word."""
        with transaction(self.conn):
            was = on_since(self.conn, person) is not None
            self._pref(person, "given_at = NULL")
            self.off(person, "owner")
            self._close(person)
            if was:
                self._say(person, "taken", self.locale.text("rounds_taken"))
        self.events.log("rounds_taken", {"person": person})

    # ---- on and off --------------------------------------------------------------------------------------------------
    def on(self, person: str) -> bool:
        """Inside a transaction. False: it was on. What their wishes were stands as it was."""
        if on_since(self.conn, person) is not None:
            return False
        self._forget_waiting(person)  # a look that was on when they turned it off may have left one
        self._pref(person, "on_since = ?, off_why = NULL, told_at = ?", self.clock(), self.clock())
        self.events.log("rounds_on", {"person": person})
        return True

    def by_word(self, person: str, *, on: bool) -> bool:
        """They said so in their own message. False: so it was already."""
        with transaction(self.conn):
            self._close(person)
            return self.on(person) if on else self.off(person, "word")

    def off(self, person: str, why: str) -> bool:
        """Inside a transaction. What waited to be looked at again goes with it; a find that waits is dropped before it
        is sent (`send.py`). False: it was off."""
        was = on_since(self.conn, person) is not None
        self._pref(person, "on_since = NULL, off_why = ?", why)
        self._forget_waiting(person)
        if was:
            self.events.log("rounds_off", {"person": person, "why": why})
        return was

    def _forget_waiting(self, person: str) -> None:
        self.conn.execute(
            "UPDATE round_again SET state = 'dropped', because = '', questions = '[]' "
            "WHERE person_id = ? AND state = 'waiting'",
            (person,),
        )

    def _pref(self, person: str, what: str, *values: object) -> None:
        self._begin(person)
        self.conn.execute(f"UPDATE round_pref SET {what} WHERE person_id = ?", (*values, person))

    def _begin(self, person: str) -> None:
        sql = "INSERT OR IGNORE INTO round_pref(person_id, times) VALUES (?, ?)"
        self.conn.execute(sql, (person, json.dumps(USUAL)))

    # ---- their own buttons -------------------------------------------------------------------------------------------
    def pressed(self, button: sqlite3.Row, person: str | None) -> bool:
        """Turn on, or not now, under an offer or after a restore. False: it is nobody's to answer any more."""
        choice, _, whose = str(button["action"]).removeprefix(ROUNDS_ACTION).partition(":")
        if person is None or person != whose or not given(self.conn, person) or choice not in ("on", "not"):
            return False
        with transaction(self.conn):
            if not self._spent(str(button["outbound_key"])):
                return False
            if choice == "on":
                self.on(person)
                first = self._first(person)
                self._say(person, "begun", self.locale.text("rounds_begun").format(first=first))
            else:
                if on_since(self.conn, person) is None:
                    self.off(person, "word")
                self._say(person, "not", self.locale.text("rounds_not_now"))
        self.outbox.retire_buttons(str(button["outbound_key"]), self.chats[person], str(button["id"]))
        return True

    def _spent(self, key: str) -> bool:
        sql = "UPDATE button_action SET used_at = ? WHERE outbound_key = ? AND used_at IS NULL"
        return self.conn.execute(sql, (str(self.clock()), key)).rowcount > 0

    def _close(self, person: str) -> None:
        """An older question of this kind takes no press any more, and one that has not left yet never does."""
        for row in self.conn.execute(
            "SELECT DISTINCT outbound_key FROM button_action WHERE action IN (?, ?) AND used_at IS NULL",
            (f"{ROUNDS_ACTION}on:{person}", f"{ROUNDS_ACTION}not:{person}"),
        ).fetchall():
            key = str(row["outbound_key"])
            self._spent(key)
            if not self.outbox.withdraw(key):
                self.outbox.retire_buttons(key, self.chats[person])

    # ---- after a restore ---------------------------------------------------------------------------------------------
    def tell_restored(self) -> None:
        """Whose rounds a restore turned off is told so, once, and asked."""
        for row in self.conn.execute(
            "SELECT person_id FROM round_pref WHERE off_why = 'restore' AND told_at IS NULL AND on_since IS NULL"
        ).fetchall():
            person = str(row["person_id"])
            with transaction(self.conn):
                self._pref(person, "told_at = ?", self.clock())
                if person not in self.chats or not given(self.conn, person):
                    continue
                self._close(person)
                parts = [self.locale.text("rounds_restored")]
                if words := [one.words for one in wishes(self.conn, person)]:  # one of them may have been dropped since
                    parts.append("\n".join([self.locale.text("rounds_wishes"), *(f"• {one}" for one in words)]))
                self._ask(person, "restored", "\n\n".join(parts), "rounds_ask_again")

    # ---- the words ---------------------------------------------------------------------------------------------------
    def _intro(self, head: str) -> str:
        return f"{self.locale.text(head)}\n\n{self._about(self.owner)}"

    def _about(self, person: str) -> str:
        """What she does, and what she looks at: the same before the press and after it."""
        also, asks = self.sees(person)
        say = self.locale.text
        looks = say("rounds_sees_also").format(also=", ".join(also)) if also else say("rounds_sees")
        parts = [looks, *([say("rounds_net")] if asks else []), say("rounds_alone")]
        return f"{say('rounds_about').format(times=self.at(person))}\n\n{' '.join(parts)}"

    def at(self, person: str) -> str:
        hours = self.times(person)
        named = dict(zip(("one", "two", "three"), hours, strict=False))
        return self.locale.text(f"rounds_at_{list(named)[-1]}").format(**named)

    def times(self, person: str) -> list[str]:
        return sorted(json.loads(self._row(person)["times"]))

    def days(self, person: str) -> list[int]:
        return sorted(int(one) for one in json.loads(self._row(person)["days"]))

    def _row(self, person: str) -> sqlite3.Row:
        self._begin(person)
        row: sqlite3.Row = self.conn.execute("SELECT * FROM round_pref WHERE person_id = ?", (person,)).fetchone()
        return row

    def next_at(self, person: str) -> datetime | None:
        """When she looks next, at one of their own times."""
        now, days = datetime.fromtimestamp(self.clock(), self.zone), self.days(person)
        for ahead in range(AHEAD_DAYS):
            day = now.date() + timedelta(days=ahead)
            for hour in self.times(person) if day.isoweekday() in days else []:
                if (moment := place(day, time_of_day.fromisoformat(hour), self.zone)) > now:
                    return moment
        return None

    def _first(self, person: str) -> str:
        moment, today = self.next_at(person), datetime.fromtimestamp(self.clock(), self.zone).date()
        assert moment is not None  # there is always a day, and an hour of it
        ahead = (moment.date() - today).days
        if ahead < 2:
            return self.locale.text("rounds_tomorrow" if ahead else "rounds_today").format(time=f"{moment:%H:%M}")
        return self.locale.text("rounds_later").format(moment=self.locale.moment(moment))

    # ---- sending -----------------------------------------------------------------------------------------------------
    def _ask(self, person: str, what: str, text: str, question: str) -> None:
        buttons = [(secrets.token_hex(16), choice) for choice in ("on", "not")]
        line = [
            {"text": self.locale.text(f"rounds_{choice}_button"), "callback_data": callback_data(button)}
            for button, choice in buttons
        ]
        key = self._say(person, what, f"{text}\n\n{self.locale.text(question)}", [line])
        for button, choice in buttons:
            self.conn.execute(
                "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, ?)",
                (
                    button, f"{ROUNDS_ACTION}{choice}:{person}", self.chats[person], key,
                    self.clock() + BUTTON_SECONDS,
                ),
            )  # fmt: skip

    def _say(self, person: str, what: str, text: str, rows: Collection[list[dict[str, str]]] = ()) -> str:
        """In their own chat; at night only what answers a press of theirs."""
        now, key = datetime.fromtimestamp(self.clock(), self.zone), f"{ROUNDS}:{what}:{person}:{secrets.token_hex(4)}"
        answers = what in ("on", "begun", "not")
        late = not answers and in_quiet_hours(now, self.quiet, self.zone)
        self.outbox.enqueue_text(
            key, self.chats[person], text,
            reply_markup={"inline_keyboard": [*rows]} if rows else None,
            not_before=quiet_end(now, self.quiet, self.zone).timestamp() if late else None,
        )  # fmt: skip
        return key
