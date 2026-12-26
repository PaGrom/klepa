"""#1032: a person's own voice message is the family's record, as every other. When they keep something out of it to
themselves, it becomes theirs alone, for its transcript says it: transcript, search and quote follow the record's space,
the copy in the documents folder is moved by the next pass, and what the background reading took from it leaves the
family's memory. Nothing is deleted, and it does not move back."""

from __future__ import annotations

import sqlite3

from .events import EventLog
from .privacy import PrivacyJournal

_WAITING = "state IN ('queued', 'running')"


def make_theirs(
    conn: sqlite3.Connection, record: str, person: str, events: EventLog, journal: PrivacyJournal | None
) -> bool:
    """Give the record of a voice message to its speaker alone, in the caller's transaction; False when it is no open
    voice message of theirs."""
    space = f"personal:{person}"
    changed = conn.execute(
        # a copy that is written, or was refused, goes to the other folder; `copy_one` takes the old one back first
        "UPDATE evidence SET space_id = ?, copy_state = 'pending' "
        "WHERE id = ? AND kind = 'voice' AND space_id = 'shared' AND authenticated_subject = ?",
        (space, record, person),
    ).rowcount
    if not changed:
        return False
    conn.execute("INSERT OR IGNORE INTO no_extract(evidence_id) VALUES (?)", (record,))
    for table in ("reading", "extraction", "filing"):
        conn.execute(f"UPDATE {table} SET state = 'cancelled' WHERE evidence_id = ? AND {_WAITING}", (record,))
    conn.execute(  # a family matter names no record the others cannot open
        "DELETE FROM matter_record WHERE evidence_id = ? "
        "AND matter_id IN (SELECT id FROM matter WHERE space_id = 'shared')",
        (record,),
    )
    if journal is not None:  # a restore does the same again
        journal.record("hide", f"record:{record}", space, person)
    events.log("record_made_private", {"evidence_id": record})
    return True
