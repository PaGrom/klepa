"""Klepa's memory (stage 3a): entities, facts with a checked source, each person's habits, the disclosure log.

Everything Klepa remembers lives here, in core.db, with its source, its quote, its versions and who changed it: the
model's tools call this module, and so may a dashboard later. A fact is kept only when its quote is found in its
source (a record's page, or a person's own message) and holds the fact's values. A person's word ("confirmed")
outranks what was read in a record ("extracted"): a newer record updates an extracted fact, but against a person's
word it is kept beside it as a conflict, for the person to settle (the owner, 2026-12-02). Habits of answering are
each person's own and come only from their own words.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from .db import transaction
from .events import EventLog
from .search import fold

QUOTE_MAX = 300
HABIT_MAX = 120
HABIT_KINDS = ("language", "length", "format", "naming", "tone")
ENTITY_TYPES = ("person", "pet", "vehicle", "place", "document", "organization", "other")
_DIGITS = re.compile(r"\d+")
_ISO_DATE = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})")
_WORD = re.compile(r"\w+")


class Refused(Exception):
    """A write Core does not make; its text is safe to show the model."""


@dataclass(frozen=True)
class RecordSource:
    evidence_id: str
    page: int
    text: str  # the page's text, which the caller looked up


@dataclass(frozen=True)
class MessageSource:
    chat_id: int
    message_id: int
    text: str  # the person's own message, which the caller looked up


Source = RecordSource | MessageSource


Status = Literal["remembered", "updated", "same", "conflict"]


@dataclass(frozen=True)
class Remembered:
    status: Status
    key: str
    version: int


def normalize(text: str) -> str:
    return " ".join(fold(text).casefold().split())


def _numbers(text: str) -> set[str]:
    return {run.lstrip("0") or "0" for run in _DIGITS.findall(text)}


def _backs(quote: str, kind: str | None, value: str) -> bool:
    """The quote holds the value: each of its numbers (a date's day and year), or the words of a value without any."""
    date = _ISO_DATE.fullmatch(value.strip()) if kind == "date" else None
    if date is not None:
        year, _, day = date.groups()
        return {year.lstrip("0"), day.lstrip("0")} <= _numbers(quote)
    numbers = _numbers(value)
    if numbers:
        return numbers <= _numbers(quote)
    return normalize(value) in normalize(quote)


class Knowledge:
    def __init__(self, conn: sqlite3.Connection, events: EventLog, *, clock: Callable[[], float] = time.time) -> None:
        self.conn = conn
        self.events = events
        self.clock = clock

    # ---- facts ------------------------------------------------------------------------------------------------------
    def remember(
        self,
        *,
        person: str,
        space: str,
        statement: str,
        source: Source,
        quote: str,
        entity: str | None = None,
        entity_type: str = "other",
        field_kind: str | None = None,
        field_value: str | None = None,
        external: bool,
        run_id: str | None = None,
        call_id: str | None = None,
    ) -> Remembered:
        self._check_quote(quote, source)
        if field_value is not None and not _backs(quote, field_kind, field_value):
            raise Refused("the value is not in the quote")
        status = "confirmed" if isinstance(source, MessageSource) else "extracted"
        with transaction(self.conn):
            entity_id = None if entity is None else self._entity_id(entity, entity_type, space)
            current = None
            if entity_id is not None and field_kind is not None:
                current = self.conn.execute(
                    # in the same space only: a private word never replaces what the family shares (stage 3a)
                    "SELECT * FROM fact WHERE entity_id = ? AND field_kind = ? AND space_id = ? "
                    "AND superseded_by IS NULL AND status != 'hidden' AND conflict_with IS NULL "
                    "ORDER BY id DESC LIMIT 1",
                    (entity_id, field_kind, space),
                ).fetchone()
            if current is not None and normalize(current["field_value"] or "") == normalize(field_value or ""):
                return Remembered("same", str(current["key"]), int(current["version"]))
            result: Status = "remembered"
            key, version, conflict = uuid.uuid4().hex[:16], 1, None
            if current is not None:
                if status == "extracted" and current["status"] == "confirmed":
                    conflict, result = int(current["id"]), "conflict"
                else:
                    key, version, result = str(current["key"]), int(current["version"]) + 1, "updated"
            row = self._insert_fact(
                key,
                version,
                space,
                entity_id,
                statement,
                field_kind,
                field_value,
                source,
                quote,
                status,
                conflict,
                external,
                person,
                run_id,
                call_id,
            )
            if result == "updated":
                assert current is not None
                self.conn.execute("UPDATE fact SET superseded_by = ? WHERE id = ?", (row, current["id"]))
            self.events.log("memory_fact", {"key": key, "version": version, "status": result})
        return Remembered(result, key, version)

    def _insert_fact(
        self,
        key: str,
        version: int,
        space: str,
        entity_id: str | None,
        statement: str,
        field_kind: str | None,
        field_value: str | None,
        source: Source,
        quote: str,
        status: str,
        conflict: int | None,
        external: bool,
        person: str,
        run_id: str | None,
        call_id: str | None,
    ) -> int:
        record = source if isinstance(source, RecordSource) else None
        message = source if isinstance(source, MessageSource) else None
        cursor = self.conn.execute(
            "INSERT INTO fact(key, version, space_id, entity_id, statement, field_kind, field_value, source_kind, "
            "source_evidence_id, source_page, source_chat_id, source_message_id, quote, status, conflict_with, "
            "derived_under_external, created_by, run_id, call_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                key,
                version,
                space,
                entity_id,
                statement,
                field_kind,
                field_value,
                "record" if record is not None else "message",
                None if record is None else record.evidence_id,
                None if record is None else record.page,
                None if message is None else message.chat_id,
                None if message is None else message.message_id,
                quote,
                status,
                conflict,
                int(external),
                person,
                run_id,
                call_id,
                self.clock(),
            ),
        )
        return int(cursor.lastrowid or 0)

    @staticmethod
    def _check_quote(quote: str, source: Source) -> None:
        if len(quote) > QUOTE_MAX:
            raise Refused(f"the quote is longer than {QUOTE_MAX} characters")
        if not normalize(quote) or normalize(quote) not in normalize(source.text):
            raise Refused("the quote is not in the source")

    # ---- entities ---------------------------------------------------------------------------------------------------
    def entity_id(self, name: str, type: str, space: str) -> str:
        with transaction(self.conn):
            return self._entity_id(name, type, space)

    def _entity_id(self, name: str, type: str, space: str) -> str:
        wanted = normalize(name)
        for row in self.conn.execute(
            "SELECT id, name, aliases FROM entity WHERE status = 'active' AND space_id IN (?, 'shared') ORDER BY id",
            (space,),
        ):
            names = [str(row["name"]), *json.loads(row["aliases"] or "[]")]
            if any(normalize(candidate) == wanted for candidate in names):
                return str(row["id"])
        kind = type if type in ENTITY_TYPES else "other"
        entity_id = f"{kind}:{uuid.uuid4().hex[:12]}"
        now = self.clock()
        self.conn.execute(
            "INSERT INTO entity(id, space_id, type, name, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (entity_id, space, kind, name.strip(), now, now),
        )
        return entity_id

    # ---- reading ----------------------------------------------------------------------------------------------------
    def recall(
        self, spaces: Sequence[str], *, about: str | None = None, person: str | None = None, limit: int = 30
    ) -> list[dict[str, Any]]:
        rows = self._current(spaces)
        if about is not None:
            stems = [normalize(word) for word in _WORD.findall(about)]
            rows = [row for row in rows if self._matches(row, stems)]
        items = [self._fact_item(row) for row in rows[:limit]]
        if person is not None:
            items += [self._habit_item(row) for row in self.habits(person)]
        return items

    def facts_matching(self, spaces: Sequence[str], stems: Sequence[str], limit: int) -> list[dict[str, Any]]:
        wanted = [normalize(stem) for stem in stems if stem.strip()]
        if not wanted:
            return []
        return [self._fact_item(row) for row in self._current(spaces) if self._matches(row, wanted, prefix=True)][
            :limit
        ]

    def _current(self, spaces: Sequence[str]) -> list[sqlite3.Row]:
        marks = ", ".join("?" * len(spaces))
        return self.conn.execute(
            "SELECT f.*, e.name AS entity_name, e.aliases AS entity_aliases, c.key AS conflict_key FROM fact f "
            "LEFT JOIN entity e ON e.id = f.entity_id LEFT JOIN fact c ON c.id = f.conflict_with "
            f"WHERE f.superseded_by IS NULL AND f.status != 'hidden' AND f.space_id IN ({marks}) "
            "ORDER BY f.created_at DESC, f.id DESC",
            tuple(spaces),
        ).fetchall()

    @staticmethod
    def _matches(row: sqlite3.Row, stems: Sequence[str], *, prefix: bool = False) -> bool:
        names = [row["entity_name"] or "", *json.loads(row["entity_aliases"] or "[]")]
        words = _WORD.findall(normalize(" ".join([row["statement"], row["field_value"] or "", *names])))
        if prefix:
            return any(word.startswith(stem) for stem in stems for word in words)
        text = " ".join(words)
        return all(stem in text for stem in stems)

    @staticmethod
    def _fact_item(row: sqlite3.Row) -> dict[str, Any]:
        source: dict[str, Any]
        if row["source_kind"] == "record":
            source = {"record": row["source_evidence_id"], "page": row["source_page"]}
        else:
            source = {"chat": row["source_chat_id"], "message": row["source_message_id"]}
        conflict = None if row["conflict_key"] is None else f"fact:{row['conflict_key']}"
        return {
            "kind": "fact",
            "id": f"fact:{row['key']}",
            "statement": row["statement"],
            "about": row["entity_name"],
            "source": source,
            "quote": row["quote"],
            "status": row["status"],
            "since": row["created_at"],
            "conflict": conflict,
        }

    @staticmethod
    def _habit_item(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "kind": "habit",
            "id": f"habit:{row['id']}",
            "value": row["value"],
            "about": row["kind"],
            "source": {"chat": row["source_chat_id"], "message": row["source_message_id"]},
            "quote": row["quote"],
            "status": row["status"],
            "since": row["created_at"],
            "conflict": None,
        }

    # ---- forgetting -------------------------------------------------------------------------------------------------
    def forget(self, spaces: Sequence[str], person: str, item: str) -> None:
        self._set_hidden(spaces, person, item, hidden=True)

    def restore(self, spaces: Sequence[str], person: str, item: str) -> None:
        self._set_hidden(spaces, person, item, hidden=False)

    def _set_hidden(self, spaces: Sequence[str], person: str, item: str, *, hidden: bool) -> None:
        kind, _, ident = item.partition(":")
        with transaction(self.conn):
            if kind == "fact":
                marks = ", ".join("?" * len(spaces))
                row = self.conn.execute(
                    f"SELECT id, status, source_kind FROM fact WHERE key = ? AND superseded_by IS NULL "
                    f"AND space_id IN ({marks})",
                    (ident, *spaces),
                ).fetchone()
                if row is None:
                    raise Refused("no such fact")
                restored = "confirmed" if row["source_kind"] == "message" else "extracted"
                self.conn.execute(
                    "UPDATE fact SET status = ? WHERE id = ?", ("hidden" if hidden else restored, row["id"])
                )
            elif kind == "habit" and ident.isdigit():
                changed = self.conn.execute(
                    "UPDATE habit SET status = ? WHERE id = ? AND person_id = ? AND superseded_by IS NULL",
                    ("hidden" if hidden else "active", int(ident), person),
                ).rowcount
                if changed != 1:
                    raise Refused("no such habit of this person")
            else:
                raise Refused("name a fact or a habit by its id")
            self.events.log("memory_hidden" if hidden else "memory_restored", {"item": item})

    # ---- habits -----------------------------------------------------------------------------------------------------
    def learn_habit(self, *, person: str, kind: str, value: str, quote: str, source: MessageSource) -> int:
        if kind not in HABIT_KINDS:
            raise Refused("a habit is about language, length, format, naming or tone")
        if len(value) > HABIT_MAX:
            raise Refused(f"a habit is at most {HABIT_MAX} characters")
        self._check_quote(quote, source)
        with transaction(self.conn):
            cursor = self.conn.execute(
                "INSERT INTO habit(person_id, kind, value, quote, source_chat_id, source_message_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (person, kind, value.strip(), quote, source.chat_id, source.message_id, self.clock()),
            )
            habit = int(cursor.lastrowid or 0)
            self.conn.execute(
                "UPDATE habit SET superseded_by = ? WHERE person_id = ? AND kind = ? AND id != ? "
                "AND superseded_by IS NULL",
                (habit, person, kind, habit),
            )
            self.events.log("memory_habit", {"habit": habit, "kind": kind})
        return habit

    def habits(self, person: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM habit WHERE person_id = ? AND status = 'active' AND superseded_by IS NULL "
            "ORDER BY created_at DESC, id DESC",
            (person,),
        ).fetchall()

    # ---- disclosure -------------------------------------------------------------------------------------------------
    def disclose(self, *, person: str, run_id: str | None, tool: str, kind: str, item: str, space: str) -> None:
        self.conn.execute(
            "INSERT INTO disclosure_log(at, person_id, run_id, tool, kind, item, space_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (self.clock(), person, run_id, tool, kind, item, space),
        )

    def saw_own_personal(self, person: str, since: float) -> bool:
        return (
            self.conn.execute(
                "SELECT 1 FROM disclosure_log WHERE person_id = ? AND space_id = ? AND at >= ? LIMIT 1",
                (person, f"personal:{person}", since),
            ).fetchone()
            is not None
        )
