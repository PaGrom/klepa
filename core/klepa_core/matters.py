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
from collections.abc import Collection
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import NamedTuple

from .originals import stems
from .papers import SENT
from .recurrence import Rule, anchored, occurrence_for

STATES = ("open", "done", "cancelled")
SOURCES = ("person", "document", "import", "workflow")
BY_KLEPA = "klepa:"  # item_done.done_by of a thing Klepa marked done for this person (#255)
KINDS = ("event", "due", "task")  # what happens, what must be done by a day, a to-do with no real day (schema 46)

# a firing `f` of reminder `r` whose item occurrence nobody marked done, nor its own hour of it (#964)
FIRING_OPEN = (
    "(NOT EXISTS (SELECT 1 FROM item_done d WHERE d.item_id = r.item_id AND d.occurrence = f.item_occurrence) "
    "AND NOT EXISTS (SELECT 1 FROM hour_done h WHERE h.reminder_id = f.reminder_id "
    "AND h.occurrence = f.item_occurrence))"
)
# a reminder (r) of an item (i) asks whether it is done, with its buttons: every one that comes again, and one told once
# of a to-do (#1240), unless another of that thing, still to come or to come again, asks everybody it goes to (#866:
# "once more at 18:30")
ASKS = (
    "(r.until_done = 1 OR (i.todo = 1 AND NOT EXISTS (SELECT 1 FROM reminder w WHERE w.item_id = r.item_id "
    "AND w.until_done = 1 AND (w.state = 'active' OR (w.state = 'done' AND EXISTS (SELECT 1 FROM reminder_firing g "
    "WHERE g.reminder_id = w.id AND g.next_repeat_at IS NOT NULL))) "
    "AND NOT EXISTS (SELECT 1 FROM json_each(r.recipients) p "
    "WHERE p.value NOT IN (SELECT value FROM json_each(w.recipients))))))"
)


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
        "created_at, updated_at, kind, person_at, named_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, ?, ?, ?)",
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
            None if source == "document" else now,
            None if source == "document" else now,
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
        if not by.startswith(BY_KLEPA):
            by_person(conn, item, now)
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


def open_again(conn: sqlite3.Connection, item: int, now: float) -> bool:
    """A one-off that was over is to do again, for a reminder of it was asked for since (#828): on no day of it is it
    done any more, or the undo of a drop would find it done. One that was dropped stays so. Whether it was over."""
    row = conn.execute("SELECT state FROM item WHERE id = ?", (item,)).fetchone()
    if row is None or row["state"] != "done":
        return False
    set_state(conn, item, "open", now)
    not_done(conn, item, now)
    return True


def is_over(conn: sqlite3.Connection, item: int) -> bool:
    return bool(conn.execute("SELECT state <> 'open' FROM item WHERE id = ?", (item,)).fetchone()[0])


def not_done(conn: sqlite3.Connection, item: int, now: float | None = None) -> None:
    for (occurrence,) in conn.execute("SELECT occurrence FROM item_done WHERE item_id = ?", (item,)).fetchall():
        reopen(conn, item, str(occurrence), now)
    conn.execute("DELETE FROM hour_done WHERE reminder_id IN (SELECT id FROM reminder WHERE item_id = ?)", (item,))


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
        conn.execute(  # one paid meanwhile comes back paid
            "UPDATE due_period SET state = CASE WHEN EXISTS (SELECT 1 FROM item_done d WHERE d.item_id = "
            "due_period.item_id AND d.occurrence = due_period.cycle) THEN 'done' ELSE 'open' END, updated_at = ? "
            "WHERE item_id = ? AND state = 'dropped'",
            (now, item),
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
    _moves(conn, int(row["item_id"]), "on_date", on_date.isoformat())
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


# "now", once more, of a thing that is there already (#800): a message about that thing, which keeps its day and time,
# and nothing to do or to see in a list
AT_ONCE = "(i.kind = 'task' AND i.todo = 0 AND i.in_summary = 0)"
# one that has not gone out yet, for seconds or till the morning: it belongs to that thing, so no list shows it (#832)
STILL_AT_ONCE = (
    f"({AT_ONCE} AND (i.rule IS NULL OR json_extract(i.rule, '$.kind') = 'once') "
    "AND EXISTS (SELECT 1 FROM reminder n WHERE n.item_id = i.id AND n.first_at IS NOT NULL "
    "AND n.state = 'active'))"
)

# a `filing_notice` row (n) of a chat turn that dealt with the thing (#867, `notices.dealt_with`) whose answer never
# came to the person: nothing is told by it
IN_CHAT = "in_chat:"
IN_VAIN = (
    f"(n.outbound_key LIKE '{IN_CHAT}%' AND EXISTS (SELECT 1 FROM host_run h WHERE h.succeeded = 0 AND h.run_id = "
    f"substr(n.outbound_key, length('{IN_CHAT}' || n.person_id || ':' || json_extract(n.effects, '$[0]') || ':') + 1)))"
)


def came_last(conn: sqlite3.Connection, reminder: int, now: datetime) -> None:
    """The reminder came its last time: a one-off that never waits for ✅ has nothing left to do, once no other
    reminder of its item is still to come and its day has come (the final review's C1: a flight reminded two evenings
    before stays open for the second and until its day). A to-do is over when somebody says so, also one told once
    (#866, #1240). An event with a time of its own, or of several days, is not over before it
    (#267 N1): `close_past` closes it. "Now", once more, of a thing that is there (#800, `AT_ONCE`) is over as it went,
    whenever that thing is."""
    row = conn.execute(
        "SELECT r.item_id, r.rule, r.until_done, i.on_date, i.end_date, i.at_time, i.kind, i.todo, i.in_summary, "
        "r.first_at "
        "FROM reminder r JOIN item i ON i.id = r.item_id WHERE r.id = ?",
        (reminder,),
    ).fetchone()
    if row is None or row["until_done"] or row["todo"] or Rule.from_json(str(row["rule"])).kind != "once":
        return
    first = _iso(row["on_date"])
    small = row["kind"] == "task" and not row["in_summary"]
    at_once = small and row["first_at"] is not None  # one may ask for such a task
    if first is not None and first > now.date() and not at_once:
        return
    if first is not None and row["kind"] == "event":
        last = _iso(row["end_date"]) or first
        clock = str(row["at_time"] or "") if last == first else "24:00"
        if last > now.date() or (last == now.date() and clock > now.strftime("%H:%M")):
            return
    others = conn.execute(
        "SELECT 1 FROM reminder r WHERE r.item_id = ? AND r.id <> ? AND (r.state = 'active' "
        "OR (r.state = 'done' "
        "AND EXISTS (SELECT 1 FROM reminder_firing f WHERE f.reminder_id = r.id AND f.next_repeat_at IS NOT NULL "
        f"AND {FIRING_OPEN})))",  # one that still comes again to somebody else (#825)
        (row["item_id"], reminder),
    ).fetchone()
    if others is None:
        set_state(conn, int(row["item_id"]), "done", now.timestamp())


def close_past(conn: sqlite3.Connection, today: date, now: float) -> int:
    """The one-off events whose last day is before today and that have no reminder still to come are over (#267): no
    firing closes one reminded only before its day, or brought back after it. Never a to-do, nor one that waits for
    ✅. How many."""
    rows = conn.execute(
        f"SELECT i.id, i.rule FROM item i WHERE i.state = 'open' AND (i.kind = 'event' OR {AT_ONCE}) AND i.todo = 0 "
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
    _moves(conn, int(row["item_id"]), "on_date", on_date.isoformat())
    conn.execute(
        "UPDATE item SET on_date = ?, rule = ? WHERE id = ?", (on_date.isoformat(), row["rule"], row["item_id"])
    )
    conn.execute("UPDATE reminder SET days_before = ? WHERE id = ?", (days, reminder))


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
    """The person a nudged bill reminds and asks (R2.0.1): its space's person for a personal one; of a shared one who
    said that they pay it (#1250), else the owner for the household's, its creator for a person's own (bills PR 2b)."""
    space = str(item["space_id"])
    if space.startswith("personal:"):
        return space.removeprefix("personal:")
    return str(item["payer"]) if item["payer"] is not None else _by_rule(item, owner)


def _by_rule(item: sqlite3.Row, owner: str) -> str:
    return owner if household_bill(item) else str(item["created_by"])


def take_over(conn: sqlite3.Connection, item: int, person: str, owner: str, now: float) -> str | None:
    """A person says that they pay this bill (#1250). Who paid it until now, if that was another."""
    row = conn.execute("SELECT * FROM item WHERE id = ?", (item,)).fetchone()
    before = bill_person(row, owner)
    if before == person:
        return None
    update_item(conn, item, now, payer=None if _by_rule(row, owner) == person else person)
    return before


def give_back(conn: sqlite3.Connection, item: int, owner: str, members: Collection[str], now: float) -> str:
    """Nobody's word has this bill any more (#1250): it is whose it was by rule, and the owner's when that one is a
    member no more, unless it is a loose one of theirs that the owner never saw. Whose it is now."""
    update_item(conn, item, now, payer=None)
    row = conn.execute("SELECT * FROM item WHERE id = ?", (item,)).fetchone()
    if bill_person(row, owner) not in members and item_visible(conn, owner, row):
        update_item(conn, item, now, payer=owner)
        return owner
    return bill_person(row, owner)


KEPT_OUT = "-"  # before a person's id in a cancelled reminder's recipients (#740)


def keep_out(conn: sqlite3.Connection, item: int, people: Collection[str]) -> None:
    """A person took these people off the item (#740): it is theirs to see no more, until a reminder of it is for them
    again. Said beside their names in its cancelled reminders, so whom those were for stays known."""
    for row in conn.execute(
        "SELECT id, recipients FROM reminder WHERE item_id = ? AND state = 'cancelled'", (item,)
    ).fetchall():
        there = json.loads(row["recipients"])
        marks = [KEPT_OUT + who for who in there if who in people and KEPT_OUT + who not in there]
        if marks:
            conn.execute("UPDATE reminder SET recipients = ? WHERE id = ?", (json.dumps([*there, *marks]), row["id"]))


def item_visible(conn: sqlite3.Connection, person: str, item: sqlite3.Row) -> bool:
    """§5.9 call 1: a shared matter's items are the family's; a personal matter's are its owner's; a loose item is its
    creator's, its reminders' recipients', but for whom a person took off it (`keep_out`), and theirs who took it over
    while it is shared (#1250); a household bill (shared and nudged, the owner's by Core's rule) is the family's,
    whoever pays it (bills PR 2a: one a document made; a person's own stays theirs)."""
    if item["matter_id"] is not None:
        matter = conn.execute("SELECT space_id FROM matter WHERE id = ?", (item["matter_id"],)).fetchone()
        return matter_visible(matter, person)
    if item["created_by"] == person or household_bill(item) or (item["space_id"], item["payer"]) == ("shared", person):
        return True
    return any(
        person in people and KEPT_OUT + person not in people
        for (recipients,) in conn.execute("SELECT recipients FROM reminder WHERE item_id = ?", (item["id"],))
        for people in (json.loads(recipients),)
    )


def new_matter(
    conn: sqlite3.Connection,
    *,
    space_id: str,
    title: str,
    notes: str,
    created_by: str,
    now: float,
    filed_in: int | None = None,
) -> int:
    cursor = conn.execute(
        "INSERT INTO matter(space_id, title, notes, state, created_by, created_at, updated_at, filed_in) "
        "VALUES (?, ?, ?, 'open', ?, ?, ?, ?)",
        (space_id, title.strip(), notes.strip(), created_by, now, now, filed_in),
    )
    return int(cursor.lastrowid or 0)


JUST_SENT_SECONDS = 3600.0  # as long as the turn's prompt names a file the person sent (host/recent.py)


def filed_alone(
    conn: sqlite3.Connection, space_id: str, record: str, person: str, now: float, into: float
) -> int | None:
    """The thing of the space that is plainly what this person now speaks of when they put this record, and no other,
    into a thing made at `into` that holds no other (#981). One paper may tell of two things, so every sign has to be
    there:
    - the person sent it just now, and the thing they put it in is no older: an older one may only gather papers, and
      the filing had it to choose;
    - a fresh filing of it is over, made this one thing and did nothing else, and no other filing of it is to come;
    - the record lies nowhere else;
    - the thing is open and holds nothing more, no notes, no other record, no item, a dropped one neither (its undo
      brings it back), and no person changed it."""
    row = conn.execute(
        "SELECT m.id, e.received_at FROM matter m JOIN filing f ON f.extraction_id = m.filed_in "
        "JOIN matter_record r ON r.matter_id = m.id AND r.evidence_id = f.evidence_id "
        "JOIN evidence e ON e.id = f.evidence_id "
        "WHERE m.state = 'open' AND m.space_id = ? AND m.notes = '' AND m.touched = 0 "
        f"AND r.evidence_id = ? AND e.channel IN {SENT} AND e.authenticated_subject = ? "
        "AND f.fresh = 1 AND f.state = 'done' "
        "AND NOT EXISTS (SELECT 1 FROM matter o WHERE o.filed_in = m.filed_in AND o.id != m.id) "
        "AND NOT EXISTS (SELECT 1 FROM filing_effect x WHERE x.filing_id = f.extraction_id) "
        "AND NOT EXISTS (SELECT 1 FROM filing g WHERE g.evidence_id = f.evidence_id AND g.state IN "
        "('queued', 'running')) "
        "AND NOT EXISTS (SELECT 1 FROM item i WHERE i.matter_id = m.id) "
        "AND (SELECT COUNT(*) FROM matter_record n WHERE n.matter_id = m.id) = 1 "
        "AND (SELECT COUNT(*) FROM matter_record n WHERE n.evidence_id = f.evidence_id) = 1",
        (space_id, record, person),
    ).fetchone()
    sent = None if row is None else moment(row["received_at"])
    return int(row["id"]) if sent is not None and now - JUST_SENT_SECONDS <= sent <= into else None


def moment(received_at: object) -> float | None:
    """When a record came, of its `received_at`; None when that is no time."""
    try:
        at = datetime.fromisoformat(str(received_at))
    except ValueError:
        return None
    return (at if at.tzinfo else at.replace(tzinfo=UTC)).timestamp()


def day_of(received_at: object, zone: tzinfo) -> str:
    """The day a record came, by the family's clock: `received_at` is in UTC (#1040)."""
    at = moment(received_at)
    return str(received_at)[:10] if at is None else datetime.fromtimestamp(at, zone).date().isoformat()


def join(conn: sqlite3.Connection, matter: int, into: int, now: float) -> None:
    """The matter goes, for what it holds lies in the other; its id leads there (#981)."""
    conn.execute("UPDATE matter SET state = 'removed', joined_to = ?, updated_at = ? WHERE id = ?", (into, now, matter))


def by_a_person(conn: sqlite3.Connection, matter: int) -> None:
    """A person changed it. Which filing made it stays: it may have made another of that paper (#981)."""
    conn.execute("UPDATE matter SET touched = 1 WHERE id = ?", (matter,))


def persons_with(conn: sqlite3.Connection, space_id: str, evidence_id: str) -> int | None:
    """The open matter of the space that a person made or changed and that holds the record, the last linked (#981)."""
    row = conn.execute(
        "SELECT m.id FROM matter m JOIN matter_record r ON r.matter_id = m.id WHERE r.evidence_id = ? "
        "AND m.space_id = ? AND m.state = 'open' AND (m.filed_in IS NULL OR m.touched = 1) "
        "ORDER BY r.added_at DESC, m.id DESC LIMIT 1",
        (evidence_id, space_id),
    ).fetchone()
    return None if row is None else int(row[0])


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
    items hold in some form (`stems`: "for Anna" and "Anna's" are one list, #736), then by how many as they are; the
    most recently touched first among equals. A search for the model, never a decision."""
    scored = []
    for matter in open_matters(conn, person):
        parts = [str(matter["title"]), str(matter["notes"])]
        parts += [str(record["label"]) for record in records_of(conn, int(matter["id"]))]
        parts += [
            str(row[0])
            for row in conn.execute("SELECT text FROM item WHERE matter_id = ? AND state = 'open'", (matter["id"],))
        ]
        if fit := _fit(query, " ".join(parts)):
            scored.append((*fit, -float(matter["updated_at"]), -int(matter["id"]), matter))
    return [entry[4] for entry in sorted(scored, key=lambda entry: entry[:4])][:limit]


def _fit(query: str, text: str, before: str = "") -> tuple[int, int] | None:
    """How well the text holds the query's words, the least first: in some form, then as they are. None: not one.
    `before` is what must stand before a word there."""
    words = {word.casefold(): word if word.isdigit() else stems(word)[0] for word in _WORD.findall(query)}
    haystack = text.casefold()
    score = sum(before + stem in haystack for stem in words.values())
    return (-score, -sum(before + word in haystack for word in words)) if score else None


def find_loose(conn: sqlite3.Connection, person: str, query: str) -> list[sqlite3.Row]:
    """The loose open items the person sees, found as `find` finds a matter; by their day among equals (#789).
    By the beginnings of words: there are many, and "the dentist" is not in "Call mother"."""
    rows = items_of(conn, None, person)
    fits = [(_fit(query, " " + " ".join(_WORD.findall(str(row["text"]))), " "), row) for row in rows]
    return [row for _, row in sorted(((fit, row) for fit, row in fits if fit), key=lambda entry: entry[0])]


def items_of(conn: sqlite3.Connection, matter: int | None, person: str) -> list[sqlite3.Row]:
    """Open items of a matter, or the loose open items the person sees."""
    if matter is not None:
        return conn.execute(
            f"SELECT * FROM item i WHERE matter_id = ? AND state = 'open' AND NOT {STILL_AT_ONCE} ORDER BY on_date, id",
            (matter,),
        ).fetchall()
    rows = conn.execute(
        f"SELECT * FROM item i WHERE matter_id IS NULL AND state = 'open' AND NOT {STILL_AT_ONCE} ORDER BY on_date, id"
    ).fetchall()
    return [row for row in rows if item_visible(conn, person, row)]


_UNSET = object()


def update_item(conn: sqlite3.Connection, item: int, now: float, **fields: object) -> None:
    """Columns of the item, as given: text, on_date, at_time, end_date, rule, todo, matter_id, space_id, fact_key,
    fact_version, kind, nudge, in_summary, payer."""
    allowed = {"text", "on_date", "at_time", "end_date", "rule", "todo", "matter_id", "space_id", "fact_key",
               "fact_version", "kind", "nudge", "in_summary", "payer"}  # fmt: skip
    for column, value in fields.items():
        if column not in allowed:
            raise ValueError(f"no such item column: {column}")
        if column in ("on_date", "at_time"):
            _moves(conn, item, column, value)
        conn.execute(f"UPDATE item SET {column} = ? WHERE id = ?", (value, item))
    conn.execute("UPDATE item SET updated_at = ? WHERE id = ?", (now, item))


def _moves(conn: sqlite3.Connection, item: int, column: str, to: object) -> None:
    """Before the thing's day or hour changes: those the paper that made it gave are kept with that paper's `added`
    effect (`filing_effect.line`, "day hour", either may be empty), once (#1013). Until then the thing has them."""
    row = conn.execute("SELECT on_date, at_time FROM item WHERE id = ?", (item,)).fetchone()
    if row is not None and row[column] != to:
        conn.execute(
            "UPDATE filing_effect SET line = ? WHERE kind = 'added' AND line IS NULL AND item_id = ?",
            (f"{row['on_date'] or ''} {row['at_time'] or ''}", item),
        )


def moved_by_filing(conn: sqlite3.Connection, filing: int, item: int, columns: Collection[str]) -> None:
    """The filing that made the thing gave it another day or hour (`columns`): that is its paper's now."""
    row = conn.execute(
        "SELECT e.id, e.line, i.on_date, i.at_time FROM filing_effect e JOIN item i ON i.id = e.item_id "
        "WHERE e.kind = 'added' AND e.line IS NOT NULL AND e.filing_id = ? AND e.item_id = ?",
        (filing, item),
    ).fetchone()
    if row is not None:
        day, hour = str(row["line"]).split(" ")
        day = (row["on_date"] or "") if "on_date" in columns else day
        hour = (row["at_time"] or "") if "at_time" in columns else hour
        conn.execute("UPDATE filing_effect SET line = ? WHERE id = ?", (f"{day} {hour}", row["id"]))


class Given(NamedTuple):
    """A thing a paper gave, and the day and hour it gave (#1013), empty for none."""

    row: sqlite3.Row
    day: str
    hour: str

    def on(self, day: str, rule: Rule) -> bool:
        """Whether a call for that day may mean this one: the paper gave the day, or the thing is on it by now, for
        the paper may be read better this time, or it is a later day of the same kind of repeat, until that ends."""
        if day in (self.day, self.row["on_date"] or ""):
            return True
        if not self.day or not day or rule.kind == "once" or self.row["rule"] is None:
            return False
        if self.row["end_date"] is not None and day > self.row["end_date"]:  # the next term
            return False
        its, first, wanted = (
            Rule.from_json(str(self.row["rule"])),
            date.fromisoformat(self.day),
            date.fromisoformat(day),
        )
        return its.kind == rule.kind and occurrence_for(anchored(its, first), first, 0, wanted) == wanted

    def at(self, day: str, hour: str) -> bool:
        """Whether the hour is its own too: the paper's, or on the day the thing is on by now, the one it has."""
        now = (self.row["on_date"] or "", self.row["at_time"] or "")
        return (day, hour) == now or (hour == self.hour and (day != now[0] or day == self.day))


def given_by(conn: sqlite3.Connection, record: str, text: str) -> list[Given]:
    """The things of the same words, open or not, that this paper made or moved to another day, the newest first."""
    wanted, found = gist(text), []
    for row in conn.execute(
        "SELECT i.*, e.kind AS did, e.line AS gave, e.change AS moved FROM filing_effect e "
        "JOIN filing f ON f.extraction_id = e.filing_id JOIN item i ON i.id = e.item_id "
        "WHERE f.evidence_id = ? AND e.kind IN ('added', 'changed') ORDER BY i.id DESC, e.id DESC",
        (record,),
    ):
        if gist(str(row["text"])) != wanted:
            continue
        if row["did"] == "added":
            now = f"{row['on_date'] or ''} {row['at_time'] or ''}"
            day, hour = (now if row["gave"] is None else str(row["gave"])).split(" ")
            found.append(Given(row, day, hour))
        else:
            change = json.loads(row["moved"])
            before, after = change["before"], change.get("after", change["before"])
            if before.get("day") != after.get("day"):
                found.append(Given(row, after.get("day") or "", after.get("time") or ""))
    return found


def by_person(conn: sqlite3.Connection, item: int, now: float) -> None:
    """A person changed when the thing is, when or whom it reminds, or whether it is done or dropped, by their words or
    a press (#1010)."""
    conn.execute("UPDATE item SET person_at = ? WHERE id = ?", (now, item))


def named_by_person(conn: sqlite3.Connection, item: int, now: float) -> None:
    """A person gave the thing another name or put it into another matter (#1010): this holds back no receipt."""
    conn.execute("UPDATE item SET named_at = ? WHERE id = ?", (now, item))


def by_paper(conn: sqlite3.Connection, item: int, record: str) -> None:
    """This record gave the thing's day, time or reminders: of several, the one that came last counts (#1010)."""
    conn.execute("UPDATE item SET paper_at = MAX(COALESCE(paper_at, 0), ?) WHERE id = ?", (came_at(conn, record), item))


def came_at(conn: sqlite3.Connection, record: str) -> float:
    """When the record came; one with no time is older than any other."""
    row = conn.execute("SELECT received_at FROM evidence WHERE id = ?", (record,)).fetchone()
    return (None if row is None else moment(row["received_at"])) or 0.0


def same_items(conn: sqlite3.Connection, person: str, text: str, on_date: date | None) -> list[int]:
    """The open items the person sees, of the same thing on the same day, the oldest first: asked again, most likely a
    change. There may be one for each person (#267 M5)."""
    wanted, day = gist(text), None if on_date is None else on_date.isoformat()
    rows = conn.execute(
        f"SELECT * FROM item i WHERE state = 'open' AND on_date IS ? AND NOT {STILL_AT_ONCE} ORDER BY id", (day,)
    ).fetchall()
    return [int(row["id"]) for row in rows if gist(str(row["text"])) == wanted and item_visible(conn, person, row)]
