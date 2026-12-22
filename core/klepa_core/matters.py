"""Matters and items (design 2026-12-14-klepa-matters, the owner's words: "I don't want to think about kinds").

A matter is one thing in free words: a trip, the house bill, the car insurance. Its items are the strict part Core
acts on: a date (a day, a time, a span) or something to do. Every reminder hangs on an item and comes `days_before`
its occurrence; done belongs to the item's occurrence (`item_done`), so a receipt closes the thing, not one message.

The functions here run inside the caller's transaction and open none.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, datetime, timedelta

from .recurrence import Rule

STATES = ("open", "done", "cancelled")
SOURCES = ("person", "document", "import", "workflow")
KINDS = ("event", "due", "task")  # what happens, what must be done by a day, a to-do with no real day (schema 46)

# a firing `f` of reminder `r` whose item occurrence nobody marked done
FIRING_OPEN = "NOT EXISTS (SELECT 1 FROM item_done d WHERE d.item_id = r.item_id AND d.occurrence = f.item_occurrence)"


def default_kind(todo: bool, source: str) -> str:
    """An item's kind when none was given: a workflow's lone reminder is a task, a to-do is due, else an event."""
    if source == "workflow":
        return "task"
    return "due" if todo else "event"


def new_item(
    conn: sqlite3.Connection,
    *,
    space_id: str,
    created_by: str,
    text: str,
    on_date: date | None,
    rule: Rule | None,
    todo: bool,
    source: str = "person",
    fact: tuple[str, int] | None = None,
    kind: str | None = None,
    now: float,
) -> int:
    if source not in SOURCES:
        raise ValueError(f"source must be one of {', '.join(SOURCES)}")
    kind = default_kind(todo, source) if kind is None else kind
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    cursor = conn.execute(
        "INSERT INTO item(space_id, created_by, text, on_date, rule, todo, state, fact_key, fact_version, source, "
        "created_at, updated_at, kind) VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, ?)",
        (
            space_id,
            created_by,
            text.strip(),
            None if on_date is None else on_date.isoformat(),
            None if rule is None else rule.to_json(),
            int(todo),
            None if fact is None else fact[0],
            None if fact is None else fact[1],
            source,
            now,
            now,
            kind,
        ),
    )
    return int(cursor.lastrowid or 0)


def carry_declined_offers(conn: sqlite3.Connection) -> int:
    """Each deadline offer someone answered «No need» becomes a cancelled item with its fact, so a later filing of the
    same deadline counts it as there (design R2.9); one any item has already is skipped. How many it made."""
    rows = conn.execute(
        "SELECT * FROM deadline_offer o WHERE o.state = 'declined' "
        "AND NOT EXISTS (SELECT 1 FROM item i WHERE i.fact_key = o.fact_key) ORDER BY o.id"
    ).fetchall()
    made: set[str] = set()
    for row in rows:
        if row["fact_key"] in made:
            continue
        day = date.fromisoformat(str(row["deadline"]))
        if row["repeat"] == "yearly":  # #429's words for a date that comes back
            rule = Rule("yearly", day=day.day, month=day.month)
        elif row["repeat"] == "monthly":
            rule = Rule("monthly", day=day.day)
        else:
            rule = Rule("once")
        conn.execute(
            "INSERT INTO item(space_id, created_by, text, on_date, rule, todo, state, fact_key, fact_version, source, "
            "kind, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 1, 'cancelled', ?, ?, 'document', 'due', ?, ?)",
            (row["space_id"], row["answered_by"] or "core", row["text"], row["deadline"], rule.to_json(),
             row["fact_key"], row["fact_version"], row["created_at"], row["created_at"]),
        )  # fmt: skip
        made.add(str(row["fact_key"]))
    return len(made)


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
    conn.execute(  # its period, when it has one, is done with it (schema 46)
        "UPDATE due_period SET state = 'done', updated_at = ? WHERE item_id = ? AND cycle = ? "
        "AND state IN ('open', 'lapsed')",
        (now, item, occurrence),
    )


def reopen(conn: sqlite3.Connection, item: int, occurrence: str, now: float | None = None) -> None:
    conn.execute("DELETE FROM item_done WHERE item_id = ? AND occurrence = ?", (item, occurrence))
    conn.execute(
        "UPDATE due_period SET state = 'open', updated_at = COALESCE(?, updated_at) WHERE item_id = ? AND cycle = ? "
        "AND state = 'done'",
        (now, item, occurrence),
    )
    if _once(conn, item):
        conn.execute("UPDATE item SET state = 'open' WHERE id = ? AND state = 'done'", (item,))
    if now is not None:  # #260
        conn.execute("UPDATE item SET updated_at = ? WHERE id = ?", (now, item))


def done_row(conn: sqlite3.Connection, item: int, occurrence: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute(
        "SELECT done_by, done_at, evidence FROM item_done WHERE item_id = ? AND occurrence = ?", (item, occurrence)
    ).fetchone()
    return row


def set_state(conn: sqlite3.Connection, item: int, state: str, now: float) -> None:
    if state not in STATES:
        raise ValueError(f"state must be one of {', '.join(STATES)}")
    conn.execute("UPDATE item SET state = ?, updated_at = ? WHERE id = ?", (state, now, item))
    if state == "cancelled":  # its periods go with it, and come back with its undo (schema 46)
        conn.execute(
            "UPDATE due_period SET state = 'dropped', updated_at = ? WHERE item_id = ? AND state = 'open'", (now, item)
        )
    elif state == "open":
        conn.execute(
            "UPDATE due_period SET state = 'open', updated_at = ? WHERE item_id = ? AND state = 'dropped'", (now, item)
        )


def _iso(value: object) -> date | None:
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


def bind_fact(conn: sqlite3.Connection, reminder: int, key: str, version: int) -> None:
    """The reminder's item is about that fact: when the fact holds an ISO date on or after the reminder's day, the item
    is on that date and the reminder comes as many days before it; a repeat keeps its lead time (#265's final review
    I1); any other one-off is on the reminder's own day with no lead time (§5.9 call 6)."""
    row = conn.execute(
        "SELECT item_id, start_date, rule, days_before FROM reminder WHERE id = ?", (reminder,)
    ).fetchone()
    if row is None or row["item_id"] is None:
        return
    conn.execute("UPDATE item SET fact_key = ?, fact_version = ? WHERE id = ?", (key, version, row["item_id"]))
    value = conn.execute("SELECT field_value FROM fact WHERE key = ? AND version = ?", (key, version)).fetchone()
    start = date.fromisoformat(str(row["start_date"]))
    on_date, days = _dated(
        None if value is None else value[0], start, Rule.from_json(str(row["rule"])), int(row["days_before"])
    )
    conn.execute("UPDATE item SET on_date = ? WHERE id = ?", (on_date.isoformat(), row["item_id"]))
    conn.execute("UPDATE reminder SET days_before = ? WHERE id = ?", (days, reminder))


def _dated(value: object, start: date, rule: Rule, lead: int) -> tuple[date, int]:
    """Where a reminder's item stands and how many days before it the reminder comes: a one-off about a dated fact on
    or after it is on that date; a repeat keeps its lead (#265); another one-off is on its own day (§5.9 call 6)."""
    deadline = None if value is None else _iso(value)
    if rule.kind == "once" and deadline is not None and deadline >= start:
        return deadline, (deadline - start).days
    if rule.kind != "once":
        return start + timedelta(days=lead), lead
    return start, 0


def came_last(conn: sqlite3.Connection, reminder: int, now: datetime) -> None:
    """The reminder came its last time: a one-off that never waits for ✅ has nothing left to do, once no other
    reminder of its item is still to come and its day has come (the final review's C1: a flight reminded two evenings
    before stays open for the second and until its day). An event with a time of its own, or of several days, is not
    over before it (#267 N1): `close_past` closes it."""
    row = conn.execute(
        "SELECT r.item_id, r.rule, r.until_done, i.on_date, i.end_date, i.at_time, i.kind FROM reminder r "
        "JOIN item i ON i.id = r.item_id WHERE r.id = ?",
        (reminder,),
    ).fetchone()
    if row is None or row["until_done"] or Rule.from_json(str(row["rule"])).kind != "once":
        return
    first = _iso(row["on_date"])
    if first is not None and first > now.date():
        return
    if first is not None and row["kind"] == "event":
        last = _iso(row["end_date"]) or first
        clock = str(row["at_time"] or "") if last == first else "24:00"
        if last > now.date() or (last == now.date() and clock > now.strftime("%H:%M")):
            return
    others = conn.execute(
        "SELECT 1 FROM reminder WHERE item_id = ? AND id <> ? AND state = 'active'", (row["item_id"], reminder)
    ).fetchone()
    if others is None:
        set_state(conn, int(row["item_id"]), "done", now.timestamp())


def close_past(conn: sqlite3.Connection, today: date, now: float) -> int:
    """The one-off events whose last day is before today and that have no reminder still to come are over (#267): no
    firing closes one reminded only before its day, or brought back after it. Never a to-do, nor one that waits for
    ✅. How many."""
    rows = conn.execute(
        "SELECT i.id, i.rule FROM item i WHERE i.state = 'open' AND i.kind = 'event' AND i.todo = 0 "
        "AND i.on_date IS NOT NULL AND COALESCE(i.end_date, i.on_date) < ? AND NOT EXISTS (SELECT 1 FROM reminder r "
        "WHERE r.item_id = i.id AND (r.state = 'active' OR (r.state = 'done' AND r.until_done = 1)))",
        (today.isoformat(),),
    ).fetchall()
    over = [int(row["id"]) for row in rows if row["rule"] is None or Rule.from_json(str(row["rule"])).kind == "once"]
    for item in over:
        set_state(conn, item, "done", now)
    return len(over)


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
    if (
        row["fact_key"] is not None
        and on is not None
        and on >= start
        and Rule.from_json(str(row["rule"])).kind == "once"
    ):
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
    matter_of: dict[tuple[str, str], int] = {}
    accepted = {str(row[0]) for row in conn.execute("SELECT fact_key FROM deadline_offer WHERE state = 'accepted'")}
    for r in conn.execute("SELECT * FROM reminder ORDER BY id").fetchall():
        start, rule = date.fromisoformat(str(r["start_date"])), Rule.from_json(str(r["rule"]))
        fact = None
        if r["fact_key"] is not None:
            fact = conn.execute(
                "SELECT * FROM fact WHERE key = ? AND version = ?", (r["fact_key"], r["fact_version"])
            ).fetchone()
        on_date, days = _dated(None if fact is None else fact["field_value"], start, rule, 0)  # before any lead
        latest = conn.execute(
            "SELECT done_at FROM reminder_firing WHERE reminder_id = ? ORDER BY due_at DESC, id DESC LIMIT 1",
            (r["id"],),
        ).fetchone()
        if r["state"] == "cancelled":
            state = "cancelled"
        elif r["state"] == "active" and r["next_due"] is not None:  # still to come, a moved one-off too
            state = "open"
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


# ---- matters for the model (matters PR 2/4) ----------------------------------------------------------------------
TITLE_CHARS = 100
NOTES_CHARS = 1000
_WORD = re.compile(r"\w{2,}")


def gist(text: str) -> str:
    """What a title or a line is of, its case, spaces, punctuation and emoji aside."""
    return "".join(ch for ch in text.casefold() if ch.isalnum())


def visible_spaces(person: str) -> tuple[str, str]:
    return ("shared", f"personal:{person}")


def matter_visible(row: sqlite3.Row | None, person: str) -> bool:
    return row is not None and str(row["space_id"]) in visible_spaces(person)


def household_bill(item: sqlite3.Row) -> bool:
    """A bill of the household's: shared, nudged and made from a document; it is the owner's, every member sees it, and
    the owner is the one it reminds and asks (bills PR 2a). A person's own nudged item, though shared, stays theirs."""
    return bool(item["space_id"] == "shared" and item["nudge"] and item["source"] == "document")


def bill_person(item: sqlite3.Row, owner: str) -> str:
    """The person a nudged bill reminds and asks (R2.0.1): the owner for the household's, its space's person for a
    personal one, its creator for a person's own shared one (bills PR 2b)."""
    if household_bill(item):
        return owner
    space = str(item["space_id"])
    return space.removeprefix("personal:") if space.startswith("personal:") else str(item["created_by"])


def item_visible(conn: sqlite3.Connection, person: str, item: sqlite3.Row) -> bool:
    """§5.9 call 1: a shared matter's items are the family's; a personal matter's are its owner's; a loose item is its
    creator's and its reminders' recipients'; a household bill (shared and nudged, the owner's by Core's rule) is the
    family's, whoever pays it (bills PR 2a: one a document made; a person's own stays theirs)."""
    if item["matter_id"] is not None:
        matter = conn.execute("SELECT space_id FROM matter WHERE id = ?", (item["matter_id"],)).fetchone()
        return matter_visible(matter, person)
    if item["created_by"] == person or household_bill(item):
        return True
    return any(
        person in json.loads(row[0])
        for row in conn.execute("SELECT recipients FROM reminder WHERE item_id = ?", (item["id"],))
    )


def new_matter(conn: sqlite3.Connection, *, space_id: str, title: str, notes: str, created_by: str, now: float) -> int:
    cursor = conn.execute(
        "INSERT INTO matter(space_id, title, notes, state, created_by, created_at, updated_at) "
        "VALUES (?, ?, ?, 'open', ?, ?, ?)",
        (space_id, title.strip(), notes.strip(), created_by, now, now),
    )
    return int(cursor.lastrowid or 0)


def same_title(conn: sqlite3.Connection, space_id: str, title: str) -> int | None:
    wanted = gist(title)
    for row in conn.execute("SELECT id, title FROM matter WHERE space_id = ? AND state = 'open'", (space_id,)):
        if gist(str(row["title"])) == wanted:
            return int(row["id"])
    return None


def update_matter(
    conn: sqlite3.Connection,
    matter: int,
    *,
    title: str | None = None,
    notes: str | None = None,
    state: str | None = None,
    now: float,
) -> None:
    for column, value in (("title", title), ("notes", notes), ("state", state)):
        if value is not None:
            conn.execute(f"UPDATE matter SET {column} = ? WHERE id = ?", (value.strip(), matter))
    conn.execute("UPDATE matter SET updated_at = ? WHERE id = ?", (now, matter))


def link_record(conn: sqlite3.Connection, matter: int, evidence_id: str, added_by: str, now: float) -> bool:
    cursor = conn.execute(
        "INSERT OR IGNORE INTO matter_record(matter_id, evidence_id, added_by, added_at) VALUES (?, ?, ?, ?)",
        (matter, evidence_id, added_by, now),
    )
    return cursor.rowcount == 1


def records_of(conn: sqlite3.Connection, matter: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT e.id, COALESCE(e.label, e.original_name, e.id) AS label FROM matter_record m "
        "JOIN evidence e ON e.id = m.evidence_id WHERE m.matter_id = ? ORDER BY m.added_at, e.id",
        (matter,),
    ).fetchall()


def title_of(conn: sqlite3.Connection, matter: sqlite3.Row) -> str:
    """Its title, or, for one the v31 migration named by a record's id, that record's name now (#260)."""
    for record in records_of(conn, int(matter["id"])):
        if record["id"] == matter["title"]:
            return str(record["label"])
    return str(matter["title"])


def open_matters(conn: sqlite3.Connection, person: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM matter WHERE state = 'open' AND space_id IN (?, ?) ORDER BY updated_at DESC, id DESC",
        visible_spaces(person),
    ).fetchall()


def find(conn: sqlite3.Connection, person: str, query: str, limit: int = 20) -> list[sqlite3.Row]:
    """Open matters the person sees, by how many of the query's words their title, notes, records' names and open
    items hold; the most recently touched first among equals. A search for the model, never a decision."""
    words = {word.casefold() for word in _WORD.findall(query)}
    scored = []
    for matter in open_matters(conn, person):
        parts = [str(matter["title"]), str(matter["notes"])]
        parts += [str(record["label"]) for record in records_of(conn, int(matter["id"]))]
        parts += [
            str(row[0])
            for row in conn.execute("SELECT text FROM item WHERE matter_id = ? AND state = 'open'", (matter["id"],))
        ]
        haystack = " ".join(parts).casefold()
        score = sum(word in haystack for word in words)
        if score:
            scored.append((-score, -float(matter["updated_at"]), -int(matter["id"]), matter))
    return [entry[3] for entry in sorted(scored, key=lambda entry: entry[:3])][:limit]


def items_of(conn: sqlite3.Connection, matter: int | None, person: str) -> list[sqlite3.Row]:
    """Open items of a matter, or the loose open items the person sees."""
    if matter is not None:
        return conn.execute(
            "SELECT * FROM item WHERE matter_id = ? AND state = 'open' ORDER BY on_date, id", (matter,)
        ).fetchall()
    rows = conn.execute("SELECT * FROM item WHERE matter_id IS NULL AND state = 'open' ORDER BY on_date, id").fetchall()
    return [row for row in rows if item_visible(conn, person, row)]


_UNSET = object()


def update_item(conn: sqlite3.Connection, item: int, now: float, **fields: object) -> None:
    """Columns of the item, as given: text, on_date, at_time, end_date, rule, todo, matter_id, space_id, fact_key,
    fact_version, kind, nudge, in_summary."""
    allowed = {"text", "on_date", "at_time", "end_date", "rule", "todo", "matter_id", "space_id", "fact_key",
               "fact_version", "kind", "nudge", "in_summary"}  # fmt: skip
    for column, value in fields.items():
        if column not in allowed:
            raise ValueError(f"no such item column: {column}")
        conn.execute(f"UPDATE item SET {column} = ? WHERE id = ?", (value, item))
    conn.execute("UPDATE item SET updated_at = ? WHERE id = ?", (now, item))


def same_items(conn: sqlite3.Connection, person: str, text: str, on_date: date | None) -> list[int]:
    """The open items the person sees, of the same thing on the same day, the oldest first: asked again, most likely a
    change. There may be one for each person (#267 M5)."""
    wanted, day = gist(text), None if on_date is None else on_date.isoformat()
    rows = conn.execute("SELECT * FROM item WHERE state = 'open' AND on_date IS ? ORDER BY id", (day,)).fetchall()
    return [int(row["id"]) for row in rows if gist(str(row["text"])) == wanted and item_visible(conn, person, row)]
