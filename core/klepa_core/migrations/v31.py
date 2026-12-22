"""Schema 31 (matters): each reminder becomes an item.

Known edge, accepted: a one-off pressed ✅ and moved to later the same day, with the upgrade before its new time, comes
over open but keeps that day's `item_done` row, so its next firing comes with spent buttons."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta


def migrate_reminders(conn: sqlite3.Connection) -> None:
    """Schema 31: each reminder becomes an item (§5.7, §5.9 call 6). The state follows the firings, not the
    reminder's own: a one-off whose last time came and still waits for ✅ is open; a one-off is done only when its
    latest firing was marked, or when it never waited (not until done) and came. A reminder bound to a dated fact is
    on that date, `days_before` it, in a matter named by the fact's record. Every firing names its item occurrence."""
    matter_of: dict[tuple[str, str], int] = {}
    accepted = {str(row[0]) for row in conn.execute("SELECT fact_key FROM deadline_offer WHERE state = 'accepted'")}
    for r in conn.execute("SELECT * FROM reminder ORDER BY id").fetchall():
        start, once = date.fromisoformat(str(r["start_date"])), json.loads(str(r["rule"]))["kind"] == "once"
        fact = None
        if r["fact_key"] is not None:
            fact = conn.execute(
                "SELECT * FROM fact WHERE key = ? AND version = ?", (r["fact_key"], r["fact_version"])
            ).fetchone()
        on_date, days = _dated(None if fact is None else fact["field_value"], start, once)
        latest = conn.execute(
            "SELECT done_at FROM reminder_firing WHERE reminder_id = ? ORDER BY due_at DESC, id DESC LIMIT 1",
            (r["id"],),
        ).fetchone()
        if r["state"] == "cancelled":
            state = "cancelled"
        elif r["state"] == "active" and r["next_due"] is not None:  # still to come, a moved one-off too
            state = "open"
        elif (
            once
            and latest is not None
            and (latest["done_at"] is not None or (r["state"] == "done" and not r["until_done"]))
        ):
            state = "done"
        else:
            state = "open"
        matter = None
        if fact is not None and fact["source_evidence_id"] is not None:
            matter = _matter_for(
                conn,
                matter_of,
                str(fact["source_evidence_id"]),
                str(r["space_id"]),
                str(r["created_by"]),
                float(r["created_at"]),
            )
        source = "document" if r["fact_key"] is not None and str(r["fact_key"]) in accepted else "person"
        cursor = conn.execute(
            "INSERT INTO item(matter_id, space_id, created_by, text, on_date, rule, todo, state, fact_key, "
            "fact_version, source, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                matter,
                r["space_id"],
                r["created_by"],
                r["text"],
                on_date.isoformat(),
                r["rule"],
                int(bool(r["until_done"])),
                state,
                r["fact_key"],
                r["fact_version"],
                source,
                r["created_at"],
                r["created_at"],
            ),
        )
        item = int(cursor.lastrowid or 0)
        conn.execute("UPDATE reminder SET item_id = ?, days_before = ? WHERE id = ?", (item, days, r["id"]))
        for f in conn.execute(
            "SELECT id, occurrence, due_at, done_by, done_at FROM reminder_firing WHERE reminder_id = ?", (r["id"],)
        ).fetchall():
            occurrence = (_firing_day(f) + timedelta(days=days)).isoformat()
            conn.execute("UPDATE reminder_firing SET item_occurrence = ? WHERE id = ?", (occurrence, f["id"]))
            if f["done_at"] is not None:
                conn.execute(
                    "INSERT OR IGNORE INTO item_done(item_id, occurrence, done_by, done_at) VALUES (?, ?, ?, ?)",
                    (item, occurrence, f["done_by"] or r["created_by"], f["done_at"]),
                )


def _firing_day(firing: sqlite3.Row) -> date:
    """The local day a firing stood for: its occurrence's date, or, should that not read, its due moment's day on this
    machine, so one odd row cannot stop Core from starting."""
    found = _iso(str(firing["occurrence"])[:10])
    return found if found is not None else datetime.fromtimestamp(float(firing["due_at"])).date()


def _matter_for(
    conn: sqlite3.Connection, made: dict[tuple[str, str], int], evidence: str, space: str, creator: str, now: float
) -> int | None:
    """One matter per record and space, named by the record's label or else its file's name, in the item's space: a
    private reminder about a family record gets a private matter; a family reminder about a private record, none, so
    no matter ever shows one person's things to the other (§5.9 call 1)."""
    if (evidence, space) in made:
        return made[(evidence, space)]
    record = conn.execute("SELECT space_id, label, original_name FROM evidence WHERE id = ?", (evidence,)).fetchone()
    if record is None or str(record["space_id"]) not in (space, "shared"):
        return None
    title = str(record["label"] or record["original_name"] or evidence)
    cursor = conn.execute(
        "INSERT INTO matter(space_id, title, state, created_by, created_at, updated_at) VALUES (?, ?, 'open', ?, ?, ?)",
        (space, title, creator, now, now),
    )
    matter = int(cursor.lastrowid or 0)
    conn.execute(
        "INSERT INTO matter_record(matter_id, evidence_id, added_by, added_at) VALUES (?, ?, 'klepa', ?)",
        (matter, evidence, now),
    )
    made[(evidence, space)] = matter
    return matter


def _dated(value: object, start: date, once: bool) -> tuple[date, int]:
    """Where a reminder's item stands and how many days before it the reminder comes: a one-off about a dated fact on
    or after it is on that date; any other is on its own day (§5.9 call 6)."""
    deadline = None if value is None else _iso(value)
    if once and deadline is not None and deadline >= start:
        return deadline, (deadline - start).days
    return start, 0


def _iso(value: object) -> date | None:
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None
