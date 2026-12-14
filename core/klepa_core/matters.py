"""Matters and items (design 2026-12-14-klepa-matters, the owner's words: "I don't want to think about kinds").

A matter is one thing in free words: a trip, the house bill, the car insurance. Its items are the strict part Core
acts on: a date (a day, a time, a span) or something to do. Every reminder hangs on an item and comes `days_before`
its occurrence; done belongs to the item's occurrence (`item_done`), so a receipt closes the thing, not one message.

The functions here run inside the caller's transaction and open none.
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta

from .recurrence import Rule

STATES = ("open", "done", "cancelled")
SOURCES = ("person", "document", "import", "workflow")

# a firing `f` of reminder `r` whose item occurrence nobody marked done
FIRING_OPEN = "NOT EXISTS (SELECT 1 FROM item_done d WHERE d.item_id = r.item_id AND d.occurrence = f.item_occurrence)"


def occurrence_of(moment: datetime, days_before: int) -> str:
    """The item occurrence a reminder moment stands for: its local day plus the reminder's lead time."""
    return (moment.date() + timedelta(days=days_before)).isoformat()


def new_item(
    conn: sqlite3.Connection,
    *,
    space_id: str,
    created_by: str,
    text: str,
    on_date: date,
    rule: Rule,
    todo: bool,
    source: str = "person",
    fact: tuple[str, int] | None = None,
    now: float,
) -> int:
    if source not in SOURCES:
        raise ValueError(f"source must be one of {', '.join(SOURCES)}")
    cursor = conn.execute(
        "INSERT INTO item(space_id, created_by, text, on_date, rule, todo, state, fact_key, fact_version, source, "
        "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?)",
        (
            space_id,
            created_by,
            text.strip(),
            on_date.isoformat(),
            rule.to_json(),
            int(todo),
            None if fact is None else fact[0],
            None if fact is None else fact[1],
            source,
            now,
            now,
        ),
    )
    return int(cursor.lastrowid or 0)


def _once(conn: sqlite3.Connection, item: int) -> bool:
    row = conn.execute("SELECT rule FROM item WHERE id = ?", (item,)).fetchone()
    return row is not None and (row["rule"] is None or Rule.from_json(row["rule"]).kind == "once")


def close(
    conn: sqlite3.Connection, item: int, occurrence: str, by: str, now: float, evidence: str | None = None
) -> None:
    """The occurrence done, by a person or by Klepa for one (`klepa:<person>`); a one-off item is done with it."""
    conn.execute(
        "INSERT OR IGNORE INTO item_done(item_id, occurrence, done_by, done_at, evidence) VALUES (?, ?, ?, ?, ?)",
        (item, occurrence, by, now, evidence),
    )
    if _once(conn, item):
        conn.execute("UPDATE item SET state = 'done', updated_at = ? WHERE id = ? AND state = 'open'", (now, item))


def reopen(conn: sqlite3.Connection, item: int, occurrence: str) -> None:
    conn.execute("DELETE FROM item_done WHERE item_id = ? AND occurrence = ?", (item, occurrence))
    if _once(conn, item):
        conn.execute("UPDATE item SET state = 'open' WHERE id = ? AND state = 'done'", (item,))


def done_row(conn: sqlite3.Connection, item: int, occurrence: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute(
        "SELECT done_by, done_at, evidence FROM item_done WHERE item_id = ? AND occurrence = ?", (item, occurrence)
    ).fetchone()
    return row


def set_state(conn: sqlite3.Connection, item: int, state: str, now: float) -> None:
    if state not in STATES:
        raise ValueError(f"state must be one of {', '.join(STATES)}")
    conn.execute("UPDATE item SET state = ?, updated_at = ? WHERE id = ?", (state, now, item))


def _iso(value: object) -> date | None:
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


def bind_fact(conn: sqlite3.Connection, reminder: int, key: str, version: int) -> None:
    """The reminder's item is about that fact: when the fact holds an ISO date on or after the reminder's day, the item
    is on that date and the reminder comes as many days before it (§5.9 call 6); else the dates stay as they are."""
    row = conn.execute("SELECT item_id, start_date FROM reminder WHERE id = ?", (reminder,)).fetchone()
    if row is None or row["item_id"] is None:
        return
    conn.execute("UPDATE item SET fact_key = ?, fact_version = ? WHERE id = ?", (key, version, row["item_id"]))
    value = conn.execute("SELECT field_value FROM fact WHERE key = ? AND version = ?", (key, version)).fetchone()
    deadline, start = None if value is None else _iso(value[0]), date.fromisoformat(str(row["start_date"]))
    if deadline is not None and deadline >= start:
        conn.execute("UPDATE item SET on_date = ? WHERE id = ?", (deadline.isoformat(), row["item_id"]))
        conn.execute("UPDATE reminder SET days_before = ? WHERE id = ?", ((deadline - start).days, reminder))


def follow_move(conn: sqlite3.Connection, reminder: int) -> None:
    """After the reminder itself moved: its item takes the reminder's rule; an item a document dates keeps its date
    and the lead time becomes the new gap, any other item moves with the reminder."""
    row = conn.execute(
        "SELECT r.item_id, r.start_date, r.rule, r.days_before, i.on_date, i.fact_key FROM reminder r "
        "JOIN item i ON i.id = r.item_id WHERE r.id = ?",
        (reminder,),
    ).fetchone()
    if row is None:
        return
    start = date.fromisoformat(str(row["start_date"]))
    on = _iso(row["on_date"])
    if row["fact_key"] is not None and on is not None and on >= start:
        on_date, days = on, (on - start).days
    else:
        on_date, days = start + timedelta(days=int(row["days_before"])), int(row["days_before"])
    conn.execute(
        "UPDATE item SET on_date = ?, rule = ? WHERE id = ?", (on_date.isoformat(), row["rule"], row["item_id"])
    )
    conn.execute("UPDATE reminder SET days_before = ? WHERE id = ?", (days, reminder))


def migrate_reminders(conn: sqlite3.Connection) -> None:
    """Schema 31: each reminder becomes an item (§5.7, §5.9 call 6). The state follows the firings, not the
    reminder's own: a one-off whose last time came and still waits for ✅ is open; a one-off is done only when its
    latest firing was marked, or when it never waited (not until done) and came. A reminder bound to a dated fact is
    on that date, `days_before` it, in a matter named by the fact's record. Every firing names its item occurrence."""
    matter_of: dict[str, int] = {}
    accepted = {str(row[0]) for row in conn.execute("SELECT fact_key FROM deadline_offer WHERE state = 'accepted'")}
    for r in conn.execute("SELECT * FROM reminder ORDER BY id").fetchall():
        start, rule = date.fromisoformat(str(r["start_date"])), Rule.from_json(str(r["rule"]))
        fact = None
        if r["fact_key"] is not None:
            fact = conn.execute(
                "SELECT * FROM fact WHERE key = ? AND version = ?", (r["fact_key"], r["fact_version"])
            ).fetchone()
        deadline = None if fact is None else _iso(fact["field_value"])
        on_date, days = (deadline, (deadline - start).days) if deadline and deadline >= start else (start, 0)
        latest = conn.execute(
            "SELECT done_at FROM reminder_firing WHERE reminder_id = ? ORDER BY due_at DESC, id DESC LIMIT 1",
            (r["id"],),
        ).fetchone()
        if r["state"] == "cancelled":
            state = "cancelled"
        elif (
            rule.kind == "once"
            and latest is not None
            and (latest["done_at"] is not None or (r["state"] == "done" and not r["until_done"]))
        ):
            state = "done"
        else:
            state = "open"
        matter = None
        if fact is not None and fact["source_evidence_id"] is not None:
            matter = _matter_for(
                conn, matter_of, str(fact["source_evidence_id"]), str(r["created_by"]), float(r["created_at"])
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
            "SELECT id, occurrence, done_by, done_at FROM reminder_firing WHERE reminder_id = ?", (r["id"],)
        ).fetchall():
            occurrence = (date.fromisoformat(str(f["occurrence"])[:10]) + timedelta(days=days)).isoformat()
            conn.execute("UPDATE reminder_firing SET item_occurrence = ? WHERE id = ?", (occurrence, f["id"]))
            if f["done_at"] is not None:
                conn.execute(
                    "INSERT OR IGNORE INTO item_done(item_id, occurrence, done_by, done_at) VALUES (?, ?, ?, ?)",
                    (item, occurrence, f["done_by"] or r["created_by"], f["done_at"]),
                )


def _matter_for(conn: sqlite3.Connection, made: dict[str, int], evidence: str, creator: str, now: float) -> int | None:
    """One matter per record, named by its label or else its file's name, in the record's space."""
    if evidence in made:
        return made[evidence]
    record = conn.execute("SELECT space_id, label, original_name FROM evidence WHERE id = ?", (evidence,)).fetchone()
    if record is None:
        return None
    title = str(record["label"] or record["original_name"] or evidence)
    cursor = conn.execute(
        "INSERT INTO matter(space_id, title, state, created_by, created_at, updated_at) VALUES (?, ?, 'open', ?, ?, ?)",
        (record["space_id"], title, creator, now, now),
    )
    matter = int(cursor.lastrowid or 0)
    conn.execute(
        "INSERT INTO matter_record(matter_id, evidence_id, added_by, added_at) VALUES (?, ?, 'klepa', ?)",
        (matter, evidence, now),
    )
    made[evidence] = matter
    return matter
