"""#1126: a value that begins on a later day takes the place of today's on that day.

A paper may say what holds from a day to come. The reading keeps it beside today's value, under the same field with
"next" before it, and the day as a date fact of that very name (`instruction.EXTRACTOR`)."""

from __future__ import annotations

import sqlite3
from datetime import date, time

from . import held
from .db import transaction
from .knowledge import Knowledge, RecordSource, Refused, _value_key

BEGIN_AT = time(0, 0)  # local
NEXT = "next "
NAME_AT_MOST = 40  # letters of a field's name (`host.tools._field`)


async def on_day(knowledge: Knowledge, day: str) -> None:
    begin(knowledge, date.fromisoformat(day))


def begin(knowledge: Knowledge, today: date) -> int:
    """The values whose day has come are the current ones from here, with the source and quote of the paper that
    announced them. Only in the plain case: one value and one day of that name from one page, and one current value of
    the field. How many began."""
    conn, begun = knowledge.conn, 0
    away = held.back(conn, knowledge.clock())
    for coming in conn.execute(
        f"SELECT * FROM fact f WHERE {_PLAIN} AND field_kind LIKE '%:{NEXT}%' AND field_kind NOT LIKE 'date:%' "
        "AND source_kind = 'record' AND status = 'extracted' ORDER BY id"
    ).fetchall():
        try:
            if coming["key"] in away or not _day_has_come(conn, coming, today):
                continue
            current = _current(conn, coming)
            if current is not None and current["key"] not in away:
                begun += _takes_its_place(knowledge, coming, current)
        except Exception as exc:  # it stops no other
            knowledge.events.log("next_value_failed", {"key": coming["key"], "error": type(exc).__name__})
    return begun


def forgotten(conn: sqlite3.Connection, fact: sqlite3.Row, record: str) -> None:
    """After a restore to a day before it began: who forgot this fact as that record gave it forgot the value that waits
    there still as "next"."""
    for row in conn.execute(
        "SELECT * FROM fact WHERE entity_id = ? AND space_id = ? AND source_evidence_id = ? AND superseded_by IS NULL "
        "AND status = 'extracted'",
        (fact["entity_id"], fact["space_id"], record),
    ).fetchall():
        if fact["source_evidence_id"] != record and _is_next(row, fact):
            conn.execute("UPDATE fact SET status = 'hidden' WHERE id = ?", (row["id"],))


# current, seen, and nothing said against it
_PLAIN = (
    "superseded_by IS NULL AND status != 'hidden' AND conflict_with IS NULL AND entity_id IS NOT NULL AND NOT EXISTS "
    "(SELECT 1 FROM fact c WHERE c.conflict_with = f.id AND c.superseded_by IS NULL AND c.status != 'hidden')"
)


def _day_has_come(conn: sqlite3.Connection, coming: sqlite3.Row, today: date) -> bool:
    name = str(coming["field_kind"]).partition(":")[2]
    days = conn.execute(
        f"SELECT * FROM fact f WHERE {_PLAIN} AND entity_id = ? AND space_id = ? AND field_kind = ?",
        (coming["entity_id"], coming["space_id"], f"date:{name}"),
    ).fetchall()
    if len(days) != 1 or days[0]["repeat"] is not None:
        return False
    of_one_page = all(days[0][name] == coming[name] for name in ("source_evidence_id", "source_page"))
    try:
        return of_one_page and date.fromisoformat(str(days[0]["field_value"])) <= today
    except ValueError:  # a day without its year
        return False


def _current(conn: sqlite3.Connection, coming: sqlite3.Row) -> sqlite3.Row | None:
    """The one value it would take the place of: its field's name is the same without "next", as far as names go."""
    rows = conn.execute(
        f"SELECT * FROM fact f WHERE {_PLAIN} AND entity_id = ? AND space_id = ? AND field_kind IS NOT NULL",
        (coming["entity_id"], coming["space_id"]),
    ).fetchall()
    found = [row for row in rows if _is_next(coming, row)]
    return found[0] if len(found) == 1 else None


def _is_next(coming: sqlite3.Row, current: sqlite3.Row) -> bool:
    kind, _, name = str(current["field_kind"]).partition(":")
    return bool(coming["field_kind"] == f"{kind}:{(NEXT + name)[:NAME_AT_MOST]}")


def _takes_its_place(knowledge: Knowledge, coming: sqlite3.Row, current: sqlite3.Row) -> bool:
    """Remembered once more, as the current value: so a person's own word, a newer paper and what was forgotten count
    as they always do."""
    conn = knowledge.conn
    text = conn.execute(
        "SELECT text FROM evidence_text WHERE evidence_id = ? AND page = ?",
        (coming["source_evidence_id"], coming["source_page"]),
    ).fetchone()
    thing = conn.execute("SELECT name, type FROM entity WHERE id = ?", (coming["entity_id"],)).fetchone()
    if text is None or thing is None:
        return False
    source = RecordSource(str(coming["source_evidence_id"]), int(coming["source_page"]), str(text[0]))
    equal = _value_key(current["field_value"], None) == _value_key(coming["field_value"], None)
    if not equal and knowledge._older(source, current):  # it waits for good: nothing is written of it each night
        return False
    try:
        done = knowledge.remember(
            person=str(coming["created_by"]),
            space=str(coming["space_id"]),
            statement=str(coming["statement"]),
            source=source,
            quote=str(coming["quote"]),
            entity=str(thing["name"]),
            entity_type=str(thing["type"]),
            field_kind=str(current["field_kind"]),
            field_value=str(coming["field_value"]),
            external=bool(coming["derived_under_external"]),
            repeat=coming["repeat"],
            by_core=bool(coming["by_core"]),
        )
    except Refused:  # the page's text is another one now
        knowledge.events.log("next_value_refused", {"key": coming["key"]})
        return False
    if done.status not in ("updated", "same", "conflict"):
        return False
    with transaction(conn):
        conn.execute(
            "UPDATE fact SET superseded_by = (SELECT id FROM fact WHERE key = ? AND version = ?) WHERE id = ?",
            (done.key, done.version, coming["id"]),
        )
        conn.execute(
            "UPDATE item SET fact_key = ?, fact_version = ? WHERE fact_key = ?",
            (done.key, done.version, coming["key"]),
        )
    knowledge.events.log("next_value", {"key": done.key, "version": done.version, "status": done.status})
    return True
