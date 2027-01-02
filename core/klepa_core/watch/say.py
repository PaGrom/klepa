"""What Core itself says of the watched pages (#1125), in fixed words: that the links were taken away, and after a
restore which sites were watched and whether that goes on. Of a page only its site is named there."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Mapping

from ..buttons import WATCH_ACTION
from ..db import transaction
from ..events import EventLog
from ..gatekeeper.outbox import Outbox
from ..locale import Locale
from ..rounds.buttons import FindButtons
from .store import WORDS_SECONDS, end

GO_ON_SECONDS = 30 * 86400.0


class Saying:
    """`chats`: each member's Telegram id, whose private chat with Klepa it is."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        outbox: Outbox,
        locale: Locale,
        chats: Mapping[str, int],
        events: EventLog,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn, self.outbox, self.locale, self.chats = conn, outbox, locale, chats
        self.events, self.clock = events, clock
        self.buttons = FindButtons(conn, outbox, locale, chats, events, clock=clock)

    def taken(self, person: str, not_before: float | None) -> None:
        """Inside a transaction: who has links no more has nothing watched, and is told so once."""
        on = "SELECT id FROM watch WHERE person_id = ? AND state IN ('on', 'so', 'restored')"
        for row in self.conn.execute(on, (person,)).fetchall():
            end(self.conn, int(row["id"]), "ended", "owner", self.clock())
        if person in self.chats:
            key = f"watch_taken:{person}:{int(self.clock())}"
            text = self.locale.text("watch_taken")
            self.outbox.enqueue_text(key, self.chats[person], text, not_before=not_before)
        self.events.log("watch_taken", {"person": person})

    def restored(self) -> None:
        """One message for each person, with the sites alone: their words may have been forgotten since the snapshot."""
        waits = self.conn.execute(
            "SELECT DISTINCT person_id, restored_at FROM watch WHERE state = 'restored' AND tell = 'restored'"
        ).fetchall()
        for row in waits:
            person, when = str(row["person_id"]), float(row["restored_at"])
            with transaction(self.conn):
                theirs = "person_id = ? AND state = 'restored' AND restored_at = ?"
                hosts = [
                    str(one["host"])
                    for one in self.conn.execute(f"SELECT host FROM watch WHERE {theirs} ORDER BY id", (person, when))
                ]
                self.conn.execute(f"UPDATE watch SET tell = NULL WHERE {theirs}", (person, when))
                if person not in self.chats:
                    continue
                sites = "\n".join(f"• {host}" for host in dict.fromkeys(hosts))
                text = self.locale.text("watch_restored").format(sites=sites)
                choices = [("watch_go_on", "on"), ("watch_no_need", "no")]
                rows = [[(self.locale.text(label), f"{WATCH_ACTION}restored:{choice}") for label, choice in choices]]
                self.buttons.send(f"watch_restored:{person}:{int(when)}", self.chats[person], text, rows, WORDS_SECONDS)
            self.events.log("watch_restored", {"person": person, "pages": len(hosts)})

    def pressed(self, button: sqlite3.Row, person: str | None) -> bool:
        """False: it is no message to them, or it was answered before."""
        _, _, choice = str(button["action"]).removeprefix(WATCH_ACTION).partition(":")
        key = str(button["outbound_key"])
        if person is None or person not in self.chats or key.rpartition(":")[0] != f"watch_restored:{person}":
            return False
        now = self.clock()
        with transaction(self.conn):
            used = "UPDATE button_action SET used_at = ? WHERE outbound_key = ? AND used_at IS NULL"
            if not self.conn.execute(used, (str(now), key)).rowcount:
                return False
            if choice == "on":
                self.conn.execute(
                    "UPDATE watch SET state = 'on', tell = NULL, next_at = ?, ok_at = ?, failed = 0, gone_on = NULL, "
                    "unread_told_at = NULL, until_at = MAX(until_at, ?) WHERE person_id = ? AND state = 'restored'",
                    (now, now, now + GO_ON_SECONDS, person),
                )
            else:
                rows = "SELECT id FROM watch WHERE person_id = ? AND state = 'restored'"
                for row in self.conn.execute(rows, (person,)).fetchall():
                    end(self.conn, int(row["id"]), "stopped", "restore", now)
            said = self.locale.text("watch_goes_on" if choice == "on" else "watch_stopped")
            self.outbox.enqueue_text(f"{key}:{choice}", self.chats[person], said)
        self.outbox.retire_buttons(key, self.chats[person], str(button["id"]))
        self.events.log("watch_pressed", {"choice": choice})
        return True
