"""#1032: a person's own voice message is the family's record, as every other. When they keep something out of it to
themselves, it becomes theirs alone, for its transcript says it: transcript, search and quote follow the record's space,
the copy in the documents folder is moved by the next pass, and what the background reading took from it leaves the
family's memory. Nothing is deleted, and it does not move back."""

from __future__ import annotations

import sqlite3
import time
from typing import NamedTuple

from .events import EventLog
from .privacy import PrivacyJournal

_WAITING = "state IN ('queued', 'running')"


class Left(NamedTuple):
    """What the family's memory lost with a recording."""

    back: list[tuple[str, int]]  # facts that have their value of before again: key and new version, for `came_back`
    gone: list[str]  # and the statements of those that are no longer there


def make_theirs(
    conn: sqlite3.Connection, record: str, person: str, events: EventLog, journal: PrivacyJournal | None
) -> Left | None:
    """Give the record of a voice message to its speaker alone, in the caller's transaction; None when it is no open
    voice message of theirs."""
    space = f"personal:{person}"
    changed = conn.execute(
        # a copy that is written, or was refused, goes to the other folder; `copy_one` takes the old one back first
        "UPDATE evidence SET space_id = ?, copy_state = 'pending' "
        "WHERE id = ? AND kind = 'voice' AND space_id = 'shared' AND authenticated_subject = ?",
        (space, record, person),
    ).rowcount
    if not changed:
        return None
    conn.execute("INSERT OR IGNORE INTO no_extract(evidence_id) VALUES (?)", (record,))
    for table in ("reading", "extraction", "filing"):
        conn.execute(  # one that runs is refused its next call
            f"UPDATE {table} SET state = 'cancelled', ended_at = ? WHERE evidence_id = ? AND {_WAITING}",
            (time.time(), record),
        )
    conn.execute(  # no matter of others names a record they cannot open
        "DELETE FROM matter_record WHERE evidence_id = ? AND matter_id IN (SELECT id FROM matter WHERE space_id != ?)",
        (record, space),
    )
    left = _leave_the_familys_memory(conn, record, events)
    if journal is not None:  # a restore does the same again
        journal.record("hide", f"record:{record}", space, person)
    events.log("record_made_private", {"evidence_id": record})
    return left


def _leave_the_familys_memory(conn: sqlite3.Connection, record: str, events: EventLog) -> Left:
    """What the background reading took from it for the family goes. What a person told the family themselves
    stays: it is a fact of their message (`Knowledge.remember`). A value the family had before comes back as a new
    version, for the next change counts on from the last one."""
    left = Left([], [])
    for fact in conn.execute(
        "SELECT * FROM fact WHERE source_kind = 'record' AND source_evidence_id = ? AND space_id = 'shared' "
        "AND superseded_by IS NULL AND status != 'hidden'",
        (record,),
    ).fetchall():
        before = conn.execute(
            # not one that another recording told, which is somebody's alone by now
            "SELECT f.* FROM fact f LEFT JOIN evidence r ON r.id = f.source_evidence_id WHERE f.key = ? "
            "AND f.version < ? AND (r.id IS NULL OR r.space_id = 'shared') ORDER BY f.version DESC LIMIT 1",
            (fact["key"], fact["version"]),
        ).fetchone()
        if before is None or before["status"] == "hidden" or fact["conflict_with"] is not None:
            conn.execute("UPDATE fact SET status = 'hidden' WHERE id = ?", (fact["id"],))
            left.gone.append(str(fact["statement"]))
        else:
            again = {name: before[name] for name in before.keys() if name not in ("id", "superseded_by")}  # noqa: SIM118
            again["version"] = int(fact["version"]) + 1
            row = conn.execute(
                f"INSERT INTO fact({', '.join(again)}) VALUES ({', '.join('?' * len(again))})", tuple(again.values())
            ).lastrowid
            conn.execute("UPDATE fact SET superseded_by = ? WHERE id = ?", (row, fact["id"]))
            left.back.append((str(fact["key"]), int(again["version"])))
        events.log("memory_hidden", {"item": f"fact:{fact['key']}", "reason": "record_made_private"})
    return left
