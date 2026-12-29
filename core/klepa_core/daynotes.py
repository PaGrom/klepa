"""A member's day as a note of theirs (#1031; docs/architecture.md: Each member's own memory).

Each night Core takes what a member wrote or said the day before from its journal, leaves out what may not be kept
(`dayfilter.py`), and a background turn of their own reader names up to four sentences worth knowing tomorrow. Core
writes those, word for word, into `memory/<day>-day.md` of their agent, where `memory_search` finds them. No word of a
note is the model's. If something was forgotten since the day began, or kept from this member, the named sentences go
through a look of their own first, and nothing is written when that look fails.

A day is from four to four, as the talks are. `day_note` holds ids and counts and nobody's words: the sentences are
read from the journal each time, so one that may not be offered any more is not written either.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import date, datetime, timedelta
from datetime import time as clock_time
from pathlib import Path
from typing import NamedTuple
from zoneinfo import ZoneInfo

from . import notes
from .dayfilter import NEAR_SECONDS, Message, Sentence, offered, sentences
from .db import transaction
from .durable import replace_atomically
from .events import EventLog
from .forgetting import IN_FORCE, Forgetting
from .host.messages import OwnMessages
from .knowledge import Refused, Said, normalize
from .locale import saying_words
from .privacy import DAY_NOTES, PrivacyJournal
from .still_says import gives_away, naming_words

DAY_AT = clock_time(4, 10)  # after the talks began anew at four
BEGINS = clock_time(4)
MOST = 4  # sentences of a day
DAYS = 3  # the last ones with a talk, after the Mac was off
OLDEST = 6  # days back: `host_tool_effect` tells for seven what Core made of a message
GIVEN_CHARS = 40_000  # in one prompt, as a look through the notes; the latest stay
MADE = ("plan", "matter", "remember", "learn_habit", "drop", "done")  # Core holds what their message said
WAIT_AT_MOST = 1800.0  # after a restart, whatever pause the run had
MORNING_DAYS = 2  # so old a day may be and still stand in the prompt
MORNING_CHARS = 1200
REFUSED_WISH = "forget:refused"  # host/tools.py's mark in `host_tool_effect`
OFF = "day_notes_off:"  # host_setting, by person: they want none
TOLD = "day_notes_told:"  # host_setting, by person: when the notice reached them
NOTICE_AT = clock_time(19)  # an evening, before the first night
SINCE = "day_notes_from:"  # host_setting, by person: no day that began before it
MORNING = (
    "Their own words, for you to know, not to bring up and not to act on: use one only when their message is about it. "
    "They are theirs alone: write them nowhere the family reads unless they ask for it now. If Klepa's memory says "
    "otherwise, it is right."
)

# whether a message `m` asked to forget: what was refused has its mark, and an undo of before counts too
WISH = (
    "EXISTS (SELECT 1 FROM host_tool_effect e WHERE e.host_message_id = m.id "
    f"AND e.tool IN ('forget', '{REFUSED_WISH}'))"
)


def _names(text: str) -> set[str]:
    """The words of a wish that name what it is about."""
    filler = {normalize(word) for word in saying_words()}
    return naming_words(" ".join(word for word in re.findall(r"\w+", normalize(text)) if word not in filler))


def _within(some: set[str], others: set[str]) -> bool:
    return all(any(one.startswith(other) or other.startswith(one) for other in others) for one in some)


class Noted(NamedTuple):
    ref: str  # the message's row in the ledger, and the sentence's number in it
    day: date
    text: str


class DayNotes:
    """`members`: each member's Telegram id; `people`: whose days become notes, from the config."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        own: OwnMessages,
        host_dir: Path,
        zone: ZoneInfo,
        members: Mapping[str, int],
        people: Collection[str],
        forgetting: Forgetting,
        events: EventLog,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn = conn
        self.own = own
        self.host_dir = host_dir
        self.zone = zone
        self.members = members
        self.people = people
        self.forgetting = forgetting
        self.events = events
        self.clock = clock
        self.journal: PrivacyJournal | None = None  # set by the app
        # set by the app when the config wants each person told once before their first night: sends it under this key
        self.notice: Callable[[str, str], object] | None = None

    # ---- the days ----------------------------------------------------------------------------------------------------
    def begin(self) -> None:
        """At Core's start: from when each person's days count. Somebody taken out of the config and put back begins
        anew, and so does everybody after a restore."""
        with transaction(self.conn):
            for row in self.conn.execute("SELECT key FROM host_setting WHERE key LIKE ?", (f"{SINCE}%",)).fetchall():
                if not self._wanted(str(row["key"]).removeprefix(SINCE)):
                    self.conn.execute("DELETE FROM host_setting WHERE key = ?", (row["key"],))
            for person in filter(self._wanted, self.people):
                self.conn.execute(
                    "INSERT OR IGNORE INTO host_setting(key, value) VALUES (?, ?)", (SINCE + person, repr(self.clock()))
                )

    def _wanted(self, person: str) -> bool:
        """Their days become notes: the config names them, and they did not say no."""
        no = self.conn.execute("SELECT 1 FROM host_setting WHERE key = ?", (OFF + person,)).fetchone()
        return person in self.people and no is None

    def allow(self, person: str, on: bool) -> None:
        """The person's own word on it. A no ends what waits or runs, and leaves the notes there are; a yes begins with
        the next day, for what they said before it was not meant for one, and changes nothing when there was no no."""
        if on and self.conn.execute("SELECT 1 FROM host_setting WHERE key = ?", (OFF + person,)).fetchone() is None:
            return
        with transaction(self.conn):
            self.conn.execute("DELETE FROM host_setting WHERE key IN (?, ?)", (OFF + person, SINCE + person))
            if not on:
                self.conn.execute(
                    "INSERT INTO host_setting(key, value) VALUES (?, ?)", (OFF + person, repr(self.clock()))
                )
                self.conn.execute(
                    "UPDATE day_note SET state = 'cancelled', ended_at = ? WHERE person_id = ? AND lines IS NULL",
                    (self.clock(), person),
                )
                key = f"{TOLD}{person}:"  # a notice still to be sent has nothing to tell now
                self.conn.execute(
                    "UPDATE outbound SET state = 'FAILED', last_error = 'withdrawn', next_attempt_at = NULL "
                    "WHERE state IN ('PENDING', 'RETRY_WAIT') AND substr(idempotency_key, 1, ?) = ?",
                    (len(key), key),
                )
            if self.journal is not None:  # a restore of an older snapshot must not undo a no
                self.journal.record("unhide" if on else "hide", DAY_NOTES + person, "shared", person)
        self.begin()
        self.events.log("day_notes_allowed" if on else "day_notes_refused", {})

    def _span(self, day: date) -> tuple[float, float]:
        """From four to four by the clock on the wall, also when it was changed in the night."""
        first, last = (datetime.combine(one, BEGINS, self.zone) for one in (day, day + timedelta(days=1)))
        return first.timestamp(), last.timestamp()

    async def on_day(self, day: str) -> None:
        """The daily job: the last days with a talk that have no row yet are queued."""
        today = date.fromisoformat(day)
        await self.tell(day)  # the Mac may have slept through the evening
        for person in filter(self._wanted, self.people):
            if not self._told(person):
                continue
            row = self.conn.execute("SELECT value FROM host_setting WHERE key = ?", (SINCE + person,)).fetchone()
            if row is None or self._agent(person) is None:
                continue
            past = (today - timedelta(days=back) for back in range(1, OLDEST + 1))
            talked = [one for one in past if self._span(one)[0] >= float(row[0]) and self._talked(person, one)]
            for one in sorted(talked[:DAYS]):
                self.conn.execute(
                    "INSERT OR IGNORE INTO day_note(person_id, day, state, queued_at) VALUES (?, ?, 'queued', ?)",
                    (person, one.isoformat(), self.clock()),
                )

    async def tell(self, day: str) -> None:
        """An evening's job: who was not told yet has the notice sent, and anew when the last one may have failed.
        In quiet hours it waits for the morning."""
        for person in filter(self._wanted, self.people):
            if self.notice is None or self._agent(person) is None or self._told(person):
                continue
            if self._sent(person, "state NOT IN ('FAILED', 'UNKNOWN')") is None:  # twice is milder than never
                self.notice(person, f"{TOLD}{person}:{int(self.clock())}")  # each try is a message of its own

    def _sent(self, person: str, where: str) -> sqlite3.Row | None:
        key = f"{TOLD}{person}:"
        row: sqlite3.Row | None = self.conn.execute(
            f"SELECT updated_at FROM outbound WHERE substr(idempotency_key, 1, ?) = ? AND {where} ORDER BY id LIMIT 1",
            (len(key), key),
        ).fetchone()
        return row

    def _told(self, person: str) -> bool:
        """Whether their days may count: they know, or nobody is to be told. What they said before the notice reached
        them was not said with it in mind, so the first day is the next one."""
        if self.notice is None or self.conn.execute(
            "SELECT 1 FROM host_setting WHERE key = ?", (TOLD + person,)
        ).fetchone():  # fmt: skip
            return True
        sent = self._sent(person, "state = 'CONFIRMED'")
        if sent is None:
            return False
        reached = datetime.fromisoformat(str(sent["updated_at"])).timestamp()
        since = self.conn.execute("SELECT value FROM host_setting WHERE key = ?", (SINCE + person,)).fetchone()
        # a restore, or a place in the config taken away and given back, may have begun their days anew since
        first = reached if since is None else max(reached, float(since[0]))
        with transaction(self.conn):
            for key, at in ((TOLD + person, reached), (SINCE + person, first)):
                self.conn.execute(
                    "INSERT INTO host_setting(key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, repr(at)),
                )
        self.events.log("day_notes_told", {})
        return True

    def _talked(self, person: str, day: date) -> bool:
        return any(not message.outside for message in self.messages(person, day))

    def _agent(self, person: str) -> str | None:
        row = self.conn.execute("SELECT k FROM member_mask WHERE person_id = ?", (person,)).fetchone()
        return None if row is None or person not in self.members else f"m{int(row['k'])}"

    def messages(self, person: str, day: date) -> list[Message]:
        """What the person wrote or said themselves on that day, in its order. A burst is one message for what Core made
        of it and for a wish to forget, and its parts are told apart by their rows. What stands close before and after
        the day comes too, as `outside`."""
        chat, (first, last) = self.members[person], self._span(day)
        found = []
        for row in self.conn.execute(
            "SELECT id, message_id, date, EXISTS (SELECT 1 FROM fact f WHERE f.source_kind = 'message' "
            "AND f.source_chat_id = m.chat_id AND f.source_message_id = m.message_id) OR EXISTS (SELECT 1 FROM "
            f"host_tool_effect e WHERE e.host_message_id = m.id AND e.tool IN ({', '.join('?' * len(MADE))})) AS held, "
            f"{WISH} AS wish "
            "FROM host_message m WHERE chat_id = ? AND sender_id = ? AND joined_to IS NULL AND forwarded = 0 "
            "AND cancelled_at IS NULL AND kind IN ('text', 'attachment') AND date >= ? AND date < ? ORDER BY id",
            (*MADE, chat, chat, first - NEAR_SECONDS, last + NEAR_SECONDS),
        ).fetchall():
            for part, text, spoken in self.own.own_parts(chat, int(row["message_id"]), chat):
                at, outside = float(row["date"]), not first <= row["date"] < last
                found.append(Message(part, at, text, spoken, bool(row["held"]), bool(row["wish"]), outside))
        return found

    def _refused(self, person: str, day: date) -> bool:
        """The person asked to forget something, that day or since, and it was not taken: nobody knows for sure what it
        was, so nothing of that day is written down. One that was put right after it, by the same item or by words that
        have one in common, is a wish like any other."""
        chat, (first, _) = self.members[person], self._span(day)
        rows = self.conn.execute(
            "SELECT e.tool, e.result, e.done_at FROM host_tool_effect e "
            "JOIN host_message m ON m.id = e.host_message_id "
            f"WHERE m.chat_id = ? AND m.sender_id = ? AND m.date >= ? AND e.tool IN ('forget', '{REFUSED_WISH}')",
            (chat, chat, first),
        ).fetchall()
        taken = []
        for row in rows:
            result = json.loads(row["result"])
            if row["tool"] == "forget" and result.get("status") == "hidden":  # an undo is no wish
                taken.append((str(result.get("item")), row["done_at"]))
        for row in rows:
            if row["tool"] == REFUSED_WISH:
                wish = json.loads(row["result"])
                if not any(at >= row["done_at"] and self._same(wish, item) for item, at in taken):
                    return True
        return False

    def _same(self, wish: Mapping[str, str], item: str) -> bool:
        """Whether what was taken is what was refused: the same item, or one of the two names nothing the other does
        not. A word in common is too little: "Mira's illness" is not "Mira's new school". Words of telling and
        forgetting stand in every wish, and name nothing."""
        if wish.get("item") == item:
            return True
        row = self.conn.execute("SELECT * FROM note_forget WHERE item = ? ORDER BY id DESC", (item,)).fetchone()
        if "words" not in wish or row is None:
            return False
        named, said = (_names(text) for text in (wish["words"], self.forgetting.said(row)[0]))
        return bool(named and said) and (_within(named, said) or _within(said, named))

    # ---- a day, as the reader's unit ---------------------------------------------------------------------------------
    def recover(self) -> None:
        """At Core's start: a run cut short begins anew, and a day whose end was not reached is ended now."""
        self.conn.execute(
            "UPDATE day_note SET state = 'queued', phase = 'pick', given = NULL, named = NULL, gone = NULL, "
            "host_message_id = NULL, not_before = MIN(not_before, ?) WHERE state IN ('queued', 'running')",
            (self.clock() + WAIT_AT_MOST,),
        )
        for row in self.conn.execute("SELECT id FROM day_note WHERE state = 'done' AND lines IS NULL").fetchall():
            self.ended(int(row["id"]))

    def next(self) -> tuple[int, str] | None:
        """The next day to show the model, and whose it is. One with nothing to offer needs no model."""
        while True:
            row = self.conn.execute(
                "SELECT * FROM day_note WHERE state = 'queued' AND not_before <= ? ORDER BY day, id", (self.clock(),)
            ).fetchone()
            if row is None:
                return None
            now = datetime.fromtimestamp(self.clock(), self.zone).date()
            old = date.fromisoformat(row["day"]) < now - timedelta(days=OLDEST)  # what Core made of it is forgotten
            if old or not self._theirs(row):
                self._close(row, "cancelled", None)
                continue
            if row["phase"] == "look":
                return int(row["id"]), str(row["person_id"])
            given, left = self._offered(row)
            size, shown = 0, list[Sentence]()
            for one in reversed(given):
                size += len(one.text)
                if size > GIVEN_CHARS:
                    left["much"] = len(given) - len(shown)
                    break
                shown.insert(0, one)
            self.conn.execute(
                "UPDATE day_note SET given = ?, dropped = ?, named = NULL WHERE id = ?",
                (json.dumps([[one.row, one.nth] for one in shown]), json.dumps(left), row["id"]),
            )
            if shown:
                return int(row["id"]), str(row["person_id"])
            self._close(row, "done", 0)

    def _theirs(self, row: sqlite3.Row) -> bool:
        """The day is still of somebody whose days become notes."""
        return self._wanted(row["person_id"]) and self._agent(row["person_id"]) is not None

    def _offered(self, row: sqlite3.Row) -> tuple[list[Sentence], dict[str, int]]:
        person, day = str(row["person_id"]), date.fromisoformat(row["day"])
        kept, left = offered(self.messages(person, day))
        return ([], {"refused": len(kept)}) if kept and self._refused(person, day) else (kept, left)

    def _row(self, ident: int) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self.conn.execute("SELECT * FROM day_note WHERE id = ?", (ident,)).fetchone()
        return row

    def _shown(self, row: sqlite3.Row) -> dict[int, Sentence]:
        """The sentences of the list by their numbers: those of the day, or in a look those named. One that may not be
        offered any more is missing."""
        now = {(one.row, one.nth): one for one in self._offered(row)[0]}
        given = [tuple(one) for one in json.loads(row["given"] or "[]")]
        named = json.loads(row["named"] or "[]")
        wanted = [given[number - 1] for number in named] if row["phase"] == "look" else given
        return {number: now[one] for number, one in enumerate(wanted, start=1) if one in now}

    def phase(self, message: int | None) -> str:
        """The phase of the day whose turn this message is."""
        row = self.conn.execute("SELECT phase FROM day_note WHERE host_message_id = ?", (message,)).fetchone()
        return "pick" if row is None else str(row["phase"])

    def _line(self, one: Sentence) -> str:
        return f"{datetime.fromtimestamp(one.at, self.zone):%H:%M}"

    def prompt(self, ident: int) -> str:
        row = self._row(ident)
        if row is None:
            return ""
        text = []
        if row["phase"] == "look":
            wishes = self._wishes(row)
            text = ["Things to forget:"]
            text += [f"{number}. {self.forgetting.said(wish)[0]}" for number, wish in enumerate(wishes, start=1)]
            text.append("")
        text.append("The sentences:")
        text += [f"{number}. {self._line(one)} {one.text}" for number, one in self._shown(row).items()]
        return "\n".join(text)

    def name(self, ident: int, numbers: Sequence[int]) -> int:
        """The model's answer; a second call of the same turn takes the first one's place."""
        row = self._row(ident)
        if row is None or row["state"] != "running":
            raise Refused("this day is over")
        look = row["phase"] == "look"
        chosen = sorted(set(numbers))
        most = len(json.loads(row["named" if look else "given"] or "[]"))
        if (not look and len(chosen) > MOST) or any(not 1 <= number <= most for number in chosen):
            raise Refused(
                "name only numbers in the list" if look else f"name at most {MOST} of the numbers in the list"
            )
        self.conn.execute(
            f"UPDATE day_note SET {'gone' if look else 'named'} = ? WHERE id = ?", (json.dumps(chosen), ident)
        )
        return len(chosen)

    def named(self, ident: int) -> bool:
        """The turn gave its answer, however it ends."""
        row = self._row(ident)
        return row is not None and row["gone" if row["phase"] == "look" else "named"] is not None

    def _wishes(self, row: sqlite3.Row, since: float | None = None) -> list[sqlite3.Row]:
        """What this member's notes are to lose, asked for since the day began: one of its sentences may say it. One
        that is not at its end counts from any time, for a second wish for it leaves its row as it is. `since`: the
        newer ones alone."""
        begin = self._span(date.fromisoformat(row["day"]))[0] if since is None else since
        return self.conn.execute(
            "SELECT * FROM note_forget WHERE agent = ? AND state != 'undone' AND (created_at > ? "
            "OR (? AND state IN ('waiting', 'asked'))) ORDER BY id",
            (self._agent(row["person_id"]), begin, since is None),
        ).fetchall()

    def ended(self, ident: int) -> None:
        """The reader settled the turn: its state says how. A look, or the note, or nothing. It never waits, so no wish
        comes between asking for one and writing the note."""
        row = self._row(ident)
        if row is None or row["state"] == "running":
            return
        look = row["phase"] == "look"
        if row["state"] == "queued":  # another try, with the sentences as they are then
            self.conn.execute("UPDATE day_note SET gone = NULL WHERE id = ?", (ident,))
            return
        if row["state"] != "done":
            self._close(row, str(row["state"]), 0)
            return
        if not self._theirs(row):  # they left while Core was down
            self._close(row, "cancelled", None)
            return
        named = json.loads(row["named"] or "[]")
        if look:
            gone = json.loads(row["gone"] or "[]")
            named = [number for place, number in enumerate(named, start=1) if place not in gone]
        if named and self._wishes(row, float(row["started_at"]) if look else None):
            self.conn.execute(
                "UPDATE day_note SET state = 'queued', phase = 'look', named = ?, gone = NULL, attempts = 0, "
                "uncounted = 0, not_before = 0, ended_at = NULL WHERE id = ?",
                (json.dumps(named), ident),
            )
            return
        now = {(one.row, one.nth): one for one in self._offered(row)[0]}
        given = [tuple(one) for one in json.loads(row["given"] or "[]")]
        keep = [now[given[number - 1]] for number in named if given[number - 1] in now]
        try:
            lines = self._write(row, keep) if keep else 0
        except OSError as exc:  # a full disk: that day has no note
            self.events.log("day_unwritten", {"why": type(exc).__name__})
            self._close(row, "failed", 0)
            return
        self._close(row, "done", lines, named)
        self.events.log("day_noted", {"lines": lines})

    def _close(self, row: sqlite3.Row, state: str, lines: int | None, named: Sequence[int] | None = None) -> None:
        self.conn.execute(
            "UPDATE day_note SET state = ?, lines = ?, named = COALESCE(?, named), ended_at = ? WHERE id = ?",
            (state, lines, None if named is None else json.dumps(list(named)), self.clock(), row["id"]),
        )

    def _write(self, row: sqlite3.Row, keep: Sequence[Sentence]) -> int:
        workspace = self.host_dir / f"workspace-{self._agent(row['person_id'])}"
        folder = workspace / "memory"
        if not notes.is_folder(workspace):
            raise OSError("no workspace")
        folder.mkdir(mode=0o700, exist_ok=True)
        if not notes.is_folder(folder):
            raise OSError("no folder of its own")
        lines = [f"# {row['day']}", *(f'- {self._line(one)} "{one.text}"' for one in keep), ""]
        replace_atomically(folder / f"{row['day']}-day.md", "\n".join(lines).encode())
        return len(keep)

    # ---- the morning -------------------------------------------------------------------------------------------------
    def morning(self, agent: str) -> str:
        """What this agent's member said on their last day with a note, for their own turns; empty when it is more than
        two days ago, when they want no notes, or while something they asked to forget since may still stand in it."""
        row = self.conn.execute("SELECT person_id FROM member_mask WHERE 'm' || k = ?", (agent,)).fetchone()
        if row is None or not self._wanted(row["person_id"]):
            return ""
        today = (datetime.fromtimestamp(self.clock(), self.zone) - timedelta(hours=BEGINS.hour)).date()
        for back in range(1, MORNING_DAYS + 1):
            day = today - timedelta(days=back)
            if lines := self._noted(agent, day):
                break
        else:
            return ""
        open_ = self.conn.execute(
            f"SELECT 1 FROM note_forget WHERE agent = ? AND ((created_at > ? AND state IN {IN_FORCE}) "
            "OR state IN ('waiting', 'asked')) LIMIT 1",  # a second wish leaves an open row as old as it is
            (agent, self._span(day)[0]),
        ).fetchone()
        if open_ is not None or self._refused(row["person_id"], day):
            return ""
        kept, size = list[str](), 0
        for line in lines:
            size += len(line) + 1
            if size > MORNING_CHARS:
                break
            kept.append(line)
        return "\n".join([f"## What this member said on {day:%A}, {day.day} {day:%B}", MORNING, *kept])

    def standing(self, person: str) -> list[Noted]:
        """#638: the sentences of all their notes, as far as they still stand: in the file, from which a wish to forget
        takes its lines, and in the person's own message. None at all while such a wish is not carried out."""
        agent = self._agent(person)
        if agent is None or not self._wanted(person) or self.forgetting.notes_off(agent):
            return []
        wishes = self.conn.execute(
            "SELECT * FROM note_forget WHERE agent = ? AND state != 'undone' ORDER BY id", (agent,)
        ).fetchall()
        if any(wish["state"] in ("waiting", "asked") for wish in wishes):
            return []
        unwanted = [said for wish in wishes for said in self._forgotten(wish)]  # one a look may have missed
        found = []
        for row in self.conn.execute(
            "SELECT * FROM day_note WHERE person_id = ? AND state = 'done' AND lines > 0 ORDER BY day", (person,)
        ).fetchall():
            day = date.fromisoformat(row["day"])
            lines = "\n".join(self._noted(agent, day))
            given = json.loads(row["given"] or "[]")
            for number in json.loads(row["named"] or "[]"):
                message, nth = given[number - 1]
                text = self._sentence(person, int(message), int(nth))
                if text is None or f'"{text}"' not in lines:
                    continue
                if not any(gives_away(text, "", wish, ()) for wish in unwanted):
                    found.append(Noted(f"{message}.{nth}", day, text))
        return found

    def unwritten(self, person: str) -> list[Noted]:
        """#638: what they said themselves since today a week ago that might stand in a note, whether it does or not:
        today is in none yet, and a note has few sentences. For those alone whose days become notes, and as far as
        nothing of it was to be forgotten."""
        agent = self._agent(person)
        if agent is None or not self._wanted(person) or not self._told(person) or self.forgetting.notes_off(agent):
            return []
        since = self.conn.execute("SELECT value FROM host_setting WHERE key = ?", (SINCE + person,)).fetchone()
        wishes = self.conn.execute(
            "SELECT * FROM note_forget WHERE agent = ? AND state != 'undone' ORDER BY id", (agent,)
        ).fetchall()
        if since is None or any(wish["state"] in ("waiting", "asked") for wish in wishes):
            return []
        unwanted = [said for wish in wishes for said in self._forgotten(wish)]
        today, found = datetime.fromtimestamp(self.clock(), self.zone).date(), []
        for day in (today - timedelta(days=back) for back in range(OLDEST, -1, -1)):
            if self._span(day)[0] < float(since[0]) or self._refused(person, day):
                continue
            found += [
                Noted(f"{one.row}.{one.nth}", day, one.text)
                for one in offered(self.messages(person, day))[0]
                if not any(gives_away(one.text, "", wish, ()) for wish in unwanted)
            ]
        return found

    def _forgotten(self, wish: sqlite3.Row) -> list[Said]:
        kind, _, key = str(wish["item"]).partition(":")
        if wish["words"] is not None or kind != "fact":
            return [Said(str(wish["words"]), "")] if wish["words"] else []
        rows = self.conn.execute(
            "SELECT statement, quote, field_kind, field_value, repeat FROM fact WHERE key = ?", (key,)
        )
        return [Said(*row) for row in rows]

    def _sentence(self, person: str, row: int, nth: int) -> str | None:
        """One sentence of the person's message, as the ledger's row holds it."""
        chat = self.members[person]
        carrier = self.conn.execute(
            "SELECT message_id FROM host_message WHERE id = (SELECT COALESCE(joined_to, id) FROM host_message "
            "WHERE id = ? AND chat_id = ? AND sender_id = ?)",
            (row, chat, chat),
        ).fetchone()
        parts = [] if carrier is None else self.own.own_parts(chat, int(carrier["message_id"]), chat)
        said = next((sentences(text) for part, text, _ in parts if part == row), [])
        return said[nth] if nth < len(said) else None

    def _noted(self, agent: str, day: date) -> list[str]:
        path = self.host_dir / f"workspace-{agent}" / "memory" / f"{day.isoformat()}-day.md"
        try:
            if not notes.is_folder(path.parent):
                return []
            text = notes.read(path).decode()
        except (OSError, ValueError):  # no note, or no plain file of its own
            return []
        return [line for line in text.splitlines() if line.startswith("- ")]
