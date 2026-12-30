"""The way of a find to its person (#638). It may wait: for the end of the quiet hours, of a talk, for tomorrow when two
went out today. Right before it goes Core looks once more, in the transaction that sends it: what is done, gone,
changed, told or read meanwhile goes nowhere, and nobody hears that there was something.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from datetime import time as time_of_day
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from ..db import transaction
from ..events import EventLog
from ..gatekeeper.outbox import Outbox
from ..knowledge import Knowledge
from ..locale import Locale
from ..no_longer import left_of
from ..recurrence import in_quiet_hours, quiet_end
from .ask_town import SORT as TOWN
from .ask_town import AskTown
from .buttons import FindButtons
from .clock import enough, talks
from .endings import KEPT_SECONDS
from .still import Still
from .store import on_since

if TYPE_CHECKING:
    from ..modules.hub import ModuleHub

FIND, LINK_ENDED = "find", "link_ended"  # the kinds of the outbox's keys


class Sending:
    """`chats`: each member's Telegram id, whose private chat with Klepa it is."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        outbox: Outbox,
        locale: Locale,
        chats: Mapping[str, int],
        zone: ZoneInfo,
        quiet: tuple[time_of_day, time_of_day],
        still: Still,
        town: AskTown,
        knowledge: Knowledge,
        events: EventLog,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn, self.outbox, self.locale, self.chats = conn, outbox, locale, chats
        self.zone, self.quiet, self.still, self.town, self.knowledge = zone, quiet, still, town, knowledge
        self.events, self.clock = events, clock
        self.hub: ModuleHub | None = None
        self.buttons = FindButtons(conn, outbox, locale, chats, events, clock=clock)
        self._failed: set[int] = set()

    def send_pending(self) -> int:
        """Sends or drops what waits; how many went out."""
        rows = self.conn.execute(
            "SELECT f.* FROM find f JOIN round r ON r.id = f.round_id WHERE f.state = 'waiting' "
            "AND r.state != 'running' ORDER BY f.id"
        ).fetchall()
        return sum(self._safely(row) for row in rows)

    def _safely(self, row: sqlite3.Row) -> bool:
        """One that cannot be sent is tried once more at the next tick, then dropped: what the rounds stumble over stops
        nobody's reminders."""
        try:
            return self._one(row)
        except Exception as failed:
            self.events.log("find_failed", {"error": type(failed).__name__})
            if row["id"] in self._failed:
                with transaction(self.conn):
                    self._drop(row, "failed")
            self._failed.add(row["id"])
            return False

    def _one(self, row: sqlite3.Row) -> bool:
        now, person = self.clock(), str(row["person_id"])
        with transaction(self.conn):
            keys = [
                str(one[0])
                for one in self.conn.execute(
                    "SELECT key FROM round_matter WHERE round_id = ? AND came = 'told'", (row["round_id"],)
                )
            ]
            why = self._against(row, person, keys, now)
            if why is not None:
                self._drop(row, why)
            elif self._waits(person, now):
                return False
            else:
                self._send(row, person, keys, now)
        self.events.log("find_sent" if why is None else "find_dropped", {} if why is None else {"why": why})
        return why is None

    # ---- whether -----------------------------------------------------------------------------------------------------
    def _against(self, row: sqlite3.Row, person: str, keys: list[str], now: float) -> str | None:
        """Why it goes nowhere, as one word."""
        made, since = float(row["made_at"]), on_since(self.conn, person)
        if person not in self.chats or since is None or since > made:
            return "off"
        if now >= made + KEPT_SECONDS or (row["until"] is not None and now >= float(row["until"])):
            return "late"
        text = str(row["text"] or "")
        if not text or not keys:
            return "gone"
        if row["sort"] == TOWN and not self.town.may(person):
            return "known"  # they said it meanwhile, or the other was asked
        found = next((why for key in keys if (why := self.still.against(person, key, made)) is not None), None)
        sent = datetime.fromtimestamp(made, UTC).isoformat()
        if found is None and left_of(self.conn, person, f"{FIND}:{row['id']}", text, sent, now) != text:
            found = "forgotten"
        return found

    def _waits(self, person: str, now: float) -> bool:
        if in_quiet_hours(datetime.fromtimestamp(now, self.zone), self.quiet, self.zone):
            return True
        return enough(self.conn, person, now, self.zone) or talks(self.conn, self.chats[person], now)

    # ---- what --------------------------------------------------------------------------------------------------------
    def _drop(self, row: sqlite3.Row, why: str) -> None:
        self.conn.execute("UPDATE find SET state = 'dropped', why = ? WHERE id = ?", (why, row["id"]))
        self.conn.execute(  # nobody was told
            "UPDATE round_matter SET came = 'looked' WHERE round_id = ? AND came = 'told'", (row["round_id"],)
        )

    def _send(self, row: sqlite3.Row, person: str, keys: list[str], now: float) -> None:
        key, source = f"{FIND}:{row['id']}", json.loads(row["source"] or "{}")
        text = "\n\n".join(part for part in (str(row["text"]), self.line(source)) if part)
        self.buttons.send(key, self.chats[person], text, self.buttons.under(row))
        self.conn.execute(
            "UPDATE find SET state = 'sent', sent_at = ?, outbox_key = ? WHERE id = ?", (now, key, row["id"])
        )
        self.conn.execute(
            "UPDATE round_pick SET state = 'told', at = ? WHERE round_id = ? AND state = 'waiting' "
            "AND kind || ':' || ref IN (SELECT value FROM json_each(?))", (now, row["round_id"], json.dumps(keys)),
        )  # fmt: skip
        for one in keys:
            kind, _, ident = one.partition(":")
            if kind in ("fact", "paper"):
                self._disclose(
                    person, key, "fact" if kind == "fact" else "record", ident, self.still.space(person, one)
                )
        if row["sort"] == TOWN:  # of the matter itself nothing was told yet
            self.town.sent()
            self.conn.execute(
                "UPDATE round_matter SET came = 'looked' WHERE round_id = ? AND came = 'told'", (row["round_id"],)
            )
        if source:  # a letter's or a page's words are in it: their next turns are held as after a record
            self._disclose(person, key, "record", key, f"personal:{person}")

    def _disclose(self, person: str, run: str, kind: str, item: str, space: str) -> None:
        self.knowledge.disclose(person=person, run_id=run, tool=FIND, kind=kind, item=item, space=space)

    def line(self, source: Mapping[str, Any]) -> str:
        """Core's own line under the text, which nothing that she read can take away: the bare sites and the modules,
        and that nobody has written to them from this address before."""
        names = [str(site) for site in source.get("sites", ())]
        for one in map(str, source.get("modules", ())):
            module = None if self.hub is None else self.hub.store.get(one)
            names.append(one if module is None else module.title)
        if not names:
            return ""
        line = self.locale.text("find_from").format(source=", ".join(names))
        return f"{line}\n{self.locale.text('find_new_sender')}" if source.get("new") else line

    def link_ended(self, person: str, title: str, key: str) -> None:
        """A service refused at two looks what the person gave to sign in with; the link is gone."""
        if (chat := self.chats.get(person)) is None:
            return
        now = datetime.fromtimestamp(self.clock(), self.zone)
        until = quiet_end(now, self.quiet, self.zone) if in_quiet_hours(now, self.quiet, self.zone) else None
        self.outbox.enqueue_text(
            f"{LINK_ENDED}:{key}", chat, self.locale.text("find_link_ended").format(title=title),
            not_before=None if until is None else until.timestamp(),
        )  # fmt: skip
