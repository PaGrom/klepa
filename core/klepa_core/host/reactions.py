"""What a member's reaction under a message of Klepa's says (#1255).

OpenClaw reads the reactions and the plugin hands each one over (`AdapterServer._reactions`). A reaction starts no turn,
ticks nothing off, answers and confirms nothing, for a tap on a message twice sends one by accident. Under a find alone
it does something, and no more than its two buttons do (`FindButtons.reacted`). Those under an answer are shown to the
model with the person's next message, for a day; those under a reminder or a summary are kept. Each is its person's
alone: nobody else's turn, card or summary has it.

Nothing is taken before the person was told that reactions are seen, nor after they said that they want none heeded.
Kept are ids, the emoji and the time, no words of any message, for 60 days.
"""

from __future__ import annotations

import sqlite3
import time
import unicodedata
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from ..db import transaction
from ..events import EventLog
from ..no_longer import left_of
from ..privacy import REACTIONS, REACTIONS_GONE, PrivacyJournal
from ..rounds.store import FORGOTTEN
from .messages import OwnMessages
from .recent import one_line, text_of

KEEP_SECONDS = 60 * 86400.0
SHOWN_SECONDS = 24 * 3600.0
SHOWN = 3  # reactions a turn is told of
WORDS_MAX = 80  # of the person's message an answer was to
TOLD = "reactions_told:"  # host_setting, by person: when the notice reached them
OFF = "reactions_off:"  # host_setting, by person: they want none heeded

GOOD, BAD, UNCLEAR = "good", "bad", "unclear"
_VARIATION = "\ufe0f"  # some phones add it, and it shows nothing
_SENSES = {
    GOOD: "👍 ❤ ❤‍🔥 🔥 🥰 😍 🤩 👏 🎉 💯 🏆 🤗 😘 🆒",
    BAD: "👎 💩 🤮 🖕 🥱",
}
_SENSE = {emoji: sense for sense, listed in _SENSES.items() for emoji in listed.split()}
POLITE = frozenset(("👌", "🙏", "🫡", "🤝", "👀", "✍"))  # "seen", "thanks": nothing about the message

ANSWER = "answer"  # what the message was; the others by the outbox's key
_KINDS = {"find": "find", "reminder": "reminder", "nudge": "reminder", "week_summary": "summary"}

NOTE = (
    "(Reactions they put on your answers. Take them in silently: no thanks, no apology. A reaction is an answer to "
    "nothing: nothing is done, set or agreed by it.)\n"
)


def plain(emoji: object) -> str | None:
    """The emoji as the lists have it, or None: a custom one comes as a bare number, and only a sign is let into a
    prompt, never words."""
    if not isinstance(emoji, str):
        return None
    sign = emoji.replace(_VARIATION, "")
    if not sign or len(sign) > 8 or not any(unicodedata.category(ch) == "So" for ch in sign):
        return None
    signs = ("So", "Sk", "Mn", "Cf")  # with a colour of skin, a joiner
    return sign if all(unicodedata.category(ch) in signs for ch in sign) else None


class Reactions:
    def __init__(
        self,
        conn: sqlite3.Connection,
        messages: OwnMessages,
        members: Mapping[int, str],
        events: EventLog,
        zone: ZoneInfo,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn, self.messages, self.members, self.events, self.zone = conn, messages, members, events, zone
        self.clock = clock
        self.journal: PrivacyJournal | None = None
        self.notice: Callable[[int, str], object] | None = None  # sends a chat the notice, under this key
        self.on_find: Callable[[str, str, bool, bool], bool] | None = None  # `FindButtons.reacted`
        self._swept: int | None = None  # the last entry of the privacy journal that was looked at

    # ---- who has it ----------------------------------------------------------------------------------------------
    def tell(self) -> None:
        """Whoever was not told yet has the notice sent, and anew when the last one failed."""
        for chat, person in self.members.items():
            if self.notice is None or self._off(person) or self._told(person):
                continue
            if self._notice_of(person, "state NOT IN ('FAILED', 'UNKNOWN')") is None:  # twice is milder than never
                self.notice(chat, f"{TOLD}{person}:{int(self.clock())}")

    async def on_day(self, day: str) -> None:
        self.tell()

    def _notice_of(self, person: str, where: str) -> sqlite3.Row | None:
        key = f"{TOLD}{person}:"
        row: sqlite3.Row | None = self.conn.execute(
            f"SELECT updated_at FROM outbound WHERE substr(idempotency_key, 1, ?) = ? AND {where} ORDER BY id LIMIT 1",
            (len(key), key),
        ).fetchone()
        return row

    def _told(self, person: str) -> bool:
        if self._setting(TOLD + person):
            return True
        sent = self._notice_of(person, "state = 'CONFIRMED'")
        if sent is None:
            return False
        self.conn.execute(
            "INSERT OR IGNORE INTO host_setting(key, value) VALUES (?, ?)", (TOLD + person, str(sent["updated_at"]))
        )
        return True

    def _off(self, person: str) -> bool:
        return self._setting(OFF + person)

    def _setting(self, key: str) -> bool:
        return self.conn.execute("SELECT 1 FROM host_setting WHERE key = ?", (key,)).fetchone() is not None

    def allow(self, person: str, on: bool) -> None:
        """The person's own word on it. A no also erases what is kept."""
        if on == (not self._off(person)):
            return
        with transaction(self.conn):
            if on:
                self.conn.execute("DELETE FROM host_setting WHERE key = ?", (OFF + person,))
            else:
                turn_off(self.conn, person, repr(self.clock()))
            if self.journal is not None:  # a restore of an older snapshot must not undo a no
                self.journal.record("unhide" if on else "hide", REACTIONS + person, "shared", person)
        self.events.log("reactions_allowed" if on else "reactions_refused", {})

    def forget(self, person: str) -> int:
        """All of theirs is erased, for good: a restore of an older snapshot erases it again."""
        with transaction(self.conn):
            gone = erase(self.conn, person)
            if self.journal is not None:
                self.journal.record("hide", REACTIONS_GONE + person, "shared", person)
        self.events.log("reactions_forgotten", {"count": gone})
        return gone

    def kept(self, person: str) -> dict[str, Any]:
        """For "what do you know of me": how many of the last 60 days there are, under what."""
        if self._off(person):
            return {"id": "reactions", "kind": "reactions", "heeded": False}
        if not self._told(person):
            return {"id": "reactions", "kind": "reactions", "heeded": "not yet: they are told first"}
        rows = self.conn.execute(
            "SELECT kind, sense, COUNT(*) AS n FROM reaction WHERE person_id = ? AND at >= ? AND sense != ? "
            "GROUP BY kind, sense ORDER BY kind, sense",
            (person, self.clock() - KEEP_SECONDS, UNCLEAR),
        ).fetchall()
        under: dict[str, dict[str, int]] = {}
        for row in rows:
            under.setdefault(str(row["kind"]), {})[str(row["sense"])] = int(row["n"])
        return {"id": "reactions", "kind": "reactions", "heeded": True, "last_60_days": under}

    # ---- what comes ----------------------------------------------------------------------------------------------
    def answered(self, chat: int, asked: int, sent: int | None, length: object, *, in_parts: bool = False) -> None:
        """OpenClaw sent the model's answer to this message of the person's; of several parts it names the first.
        in_parts: so long that it may have been several."""
        if sent is None or chat not in self.members:
            return
        self.conn.execute(
            "INSERT OR IGNORE INTO sent_answer(chat_id, message_id, asked, length, in_parts, at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (chat, sent, asked, length if isinstance(length, int) and length >= 0 else None, in_parts, self.clock()),
        )

    def take(self, chat: int | None, message: int | None, user: int | None, emoji: object) -> str:
        """One reaction the plugin handed over; what became of it, for the log. The same one again changes nothing."""
        person = None if chat is None or chat != user else self.members.get(chat)
        if chat is None or person is None or message is None:
            return "not a member's own chat"
        if self._off(person):
            return "off"
        if not self._told(person):
            return "not told yet"
        sign = plain(emoji)
        if sign is None:
            return "no plain emoji"
        found = self._what(chat, message)
        if found is None:
            return "no message for it"
        kind, about = found
        if sign in POLITE:  # in place of the one before it, which is gone at Telegram; what that one did stays
            here = (chat, message)
            self.conn.execute("DELETE FROM reaction WHERE chat_id = ? AND message_id = ? AND applied = 0", here)
            self.conn.execute(
                "UPDATE reaction SET emoji = ?, sense = ? WHERE chat_id = ? AND message_id = ?", (sign, UNCLEAR, *here)
            )
            return "polite"
        self.conn.execute(
            "INSERT INTO reaction(chat_id, message_id, person_id, emoji, sense, kind, about, at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(chat_id, message_id) DO UPDATE SET "
            "emoji = excluded.emoji, sense = excluded.sense, at = excluded.at, used = 0 WHERE emoji != excluded.emoji",
            (chat, message, person, sign, _SENSE.get(sign, UNCLEAR), kind, about, self.clock()),
        )
        return "applied" if kind == "find" and self._apply(chat, message) else "kept"

    def _apply(self, chat: int, message: int) -> bool:
        """What a reaction under a find does. The same one again finds it done; a fault costs this one alone."""
        here = (chat, message)
        row = self.conn.execute("SELECT * FROM reaction WHERE chat_id = ? AND message_id = ?", here).fetchone()
        if self.on_find is None or row["sense"] == UNCLEAR:
            return False
        try:
            with transaction(self.conn):
                done = self.on_find(row["about"], row["person_id"], row["sense"] == GOOD, bool(row["applied"]))
                self.conn.execute(
                    "UPDATE reaction SET applied = ? WHERE chat_id = ? AND message_id = ?", (int(done), *here)
                )
        except Exception as error:
            self.events.log("reaction_failed", {"error": type(error).__name__})
            return False
        return done

    def _what(self, chat: int, message: int) -> tuple[str, str] | None:
        """What the message was, and the outbox's key or the id of the person's message that was answered. Only the
        family bot's: a System bot of its own counts the messages of the owner's chat anew, so the numbers meet."""
        row = self.conn.execute(
            "SELECT idempotency_key FROM outbound WHERE bot = 'family' AND chat_id = ? AND telegram_message_id = ? "
            "AND method IN ('sendMessage', 'sendDocument') ORDER BY id LIMIT 1",
            (chat, message),
        ).fetchone()
        if row is not None:
            key = str(row["idempotency_key"])
            kind = _KINDS.get(key.split(":", 1)[0])
            if kind == "find" and self._find_forgotten(key):
                return None
            return None if kind is None else (kind, key)
        answer = self.conn.execute(
            "SELECT message_id, asked, in_parts FROM sent_answer WHERE chat_id = ? AND message_id <= ? "
            "ORDER BY message_id DESC LIMIT 1",
            (chat, message),
        ).fetchone()
        if answer is None:
            return None
        first = int(answer["message_id"])
        # only a long answer has parts: what OpenClaw says for Core has no row anywhere
        if first == message or (answer["in_parts"] and not self._between(chat, first, message)):
            return ANSWER, str(answer["asked"])
        return None

    def _find_forgotten(self, key: str) -> bool:
        sql = "SELECT 1 FROM find WHERE outbox_key = ? AND why = ?"
        return self.conn.execute(sql, (key, FORGOTTEN)).fetchone() is not None

    def _between(self, chat: int, first: int, last: int) -> bool:
        """Whether something else stands behind the answer, up to this message: else it is a later part of it. Any
        bot's row counts: with one bot the System tab's are in the way, with two a reaction is lost at worst."""
        found = self.conn.execute(
            "SELECT 1 FROM outbound WHERE chat_id = ?1 AND telegram_message_id > ?2 AND telegram_message_id <= ?3 "
            "AND method IN ('sendMessage', 'sendDocument') UNION ALL "
            "SELECT 1 FROM host_message WHERE chat_id = ?1 AND message_id > ?2 AND message_id <= ?3 LIMIT 1",
            (chat, first, last),
        ).fetchone()
        return found is not None

    # ---- what a turn is told -------------------------------------------------------------------------------------
    def part(self, chat: int, person: str) -> str:
        """The person's last reactions on answers, for their own turn; a line stays its day, for each change of the
        prompt costs the provider's cache of the conversation. A fault here costs the line, never the answer."""
        try:
            return self._part(chat, person)
        except Exception as error:
            self.events.log("reactions_part_failed", {"error": type(error).__name__})
            return ""

    def _part(self, chat: int, person: str) -> str:
        if self._off(person):
            return ""
        self.sweep()
        rows = self.conn.execute(
            "SELECT r.*, (SELECT MAX(a.at) FROM sent_answer a WHERE a.chat_id = r.chat_id "
            "AND a.message_id <= r.message_id) AS answered FROM reaction r "
            "WHERE r.person_id = ? AND r.chat_id = ? AND r.kind = ? AND r.at >= ? ORDER BY r.at DESC LIMIT ?",
            (person, chat, ANSWER, self.clock() - SHOWN_SECONDS, SHOWN),
        ).fetchall()
        lines = [self._line(row) for row in reversed(rows)]
        return NOTE + "".join(lines) if lines else ""

    def _line(self, row: sqlite3.Row) -> str:
        # the answer's row goes sixty days after the answer, the reaction's after the reaction
        at = None if row["answered"] is None else datetime.fromtimestamp(row["answered"], self.zone)
        of = "" if at is None else f" of {at:%Y-%m-%d %H:%M}"
        words = one_line(self._words(row), WORDS_MAX)
        return f"- {row['emoji']} on your answer{of}{f' to: {words}' if words else ''}\n"

    def _words(self, row: sqlite3.Row) -> str | None:
        return self.messages.text(int(row["chat_id"]), int(row["about"]), int(row["chat_id"]))

    # ---- what goes -----------------------------------------------------------------------------------------------
    def sweep(self) -> None:
        """What a reaction was to may be forgotten, or kept from its person, since: then the reaction goes too."""
        last = int(self.conn.execute("SELECT COALESCE(MAX(seq), 0) FROM privacy_journal").fetchone()[0])
        if last == self._swept:
            return
        gone = [row for row in self.conn.execute("SELECT * FROM reaction").fetchall() if self._gone(row)]
        with transaction(self.conn):
            for row in gone:
                self.conn.execute(
                    "DELETE FROM reaction WHERE chat_id = ? AND message_id = ?", (row["chat_id"], row["message_id"])
                )
        self._swept = last
        if gone:
            self.events.log("reactions_swept", {"count": len(gone)})

    def _gone(self, row: sqlite3.Row) -> bool:
        person, about, now = str(row["person_id"]), str(row["about"]), self.clock()
        if row["kind"] == ANSWER:
            words = self._words(row)
            sent = self.conn.execute(
                "SELECT created_at FROM host_message WHERE chat_id = ? AND message_id = ?", (row["chat_id"], about)
            ).fetchone()
            if not words or sent is None:
                return False
            at = datetime.fromtimestamp(sent[0], UTC).isoformat()
            return left_of(self.conn, person, f"said:{about}", words, at, now) != words
        if row["kind"] == "find":
            find = self.conn.execute("SELECT why FROM find WHERE 'find:' || id = ?", (about,)).fetchone()
            return find is None or find["why"] == FORGOTTEN
        sent = self.conn.execute(
            "SELECT payload, created_at FROM outbound WHERE idempotency_key = ?", (about,)
        ).fetchone()
        if sent is None:
            return False
        text = text_of(str(sent["payload"]))
        return bool(text) and not left_of(self.conn, person, about, text, str(sent["created_at"]), now)


def erase(conn: sqlite3.Connection, person: str) -> int:
    return conn.execute("DELETE FROM reaction WHERE person_id = ?", (person,)).rowcount


def turn_off(conn: sqlite3.Connection, person: str, at: str) -> None:
    """In the caller's transaction."""
    erase(conn, person)
    conn.execute("INSERT OR REPLACE INTO host_setting(key, value) VALUES (?, ?)", (OFF + person, at))


def forget_old(conn: sqlite3.Connection, now: float) -> None:
    """Nothing looks further back."""
    with transaction(conn):
        for table in ("reaction", "sent_answer"):
            conn.execute(f"DELETE FROM {table} WHERE at < ?", (now - KEEP_SECONDS,))
