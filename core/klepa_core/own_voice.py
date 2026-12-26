"""#1032: a person's own voice message is the family's record, as every other. When they keep something out of it to
themselves, it becomes theirs alone, for its transcript says it: transcript, search and quote follow the record's space,
the copy in the documents folder is moved by the next pass, and what the background reading took from it leaves the
family's memory. Nothing is deleted, and it does not move back."""

from __future__ import annotations

import sqlite3
import time

from .events import EventLog
from .privacy import PrivacyJournal

_WAITING = "state IN ('queued', 'running')"


def make_theirs(
    conn: sqlite3.Connection, record: str, person: str, events: EventLog, journal: PrivacyJournal | None
) -> list[tuple[str, int]] | None:
    """Give the record of a voice message to its speaker alone, in the caller's transaction; None when it is no open
    voice message of theirs. Told are the family's facts that have their value of before again, each by its key and new
    version, for `Knowledge.came_back`."""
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
    conn.execute(  # a family matter names no record the others cannot open
        "DELETE FROM matter_record WHERE evidence_id = ? "
        "AND matter_id IN (SELECT id FROM matter WHERE space_id = 'shared')",
        (record,),
    )
    back = _leave_the_familys_memory(conn, record, person, events)
    if journal is not None:  # a restore does the same again
        journal.record("hide", f"record:{record}", space, person)
    events.log("record_made_private", {"evidence_id": record})
    return back


def _leave_the_familys_memory(
    conn: sqlite3.Connection, record: str, person: str, events: EventLog
) -> list[tuple[str, int]]:
    """What the background reading took from it for the family goes. What their own turn told the family stays, as
    said in their message: it names no record the others cannot open. A value the family had before comes back as a new
    version, for the next change counts on from the last one."""
    back: list[tuple[str, int]] = []
    told = {
        str(row[0]).removeprefix("fact:")
        for row in conn.execute(
            "SELECT json_extract(e.result, '$.fact') FROM host_tool_effect e JOIN host_message m "
            "ON m.id = e.host_message_id JOIN member p ON p.telegram_id = m.sender_id "
            "WHERE e.tool = 'remember' AND p.person_id = ? AND json_extract(e.result, '$.space') = 'shared'",
            (person,),
        )
    }
    for fact in conn.execute(
        "SELECT f.*, r.chat_id, r.message_id FROM fact f JOIN evidence r ON r.id = f.source_evidence_id "
        "WHERE f.source_kind = 'record' AND f.source_evidence_id = ? AND f.space_id = 'shared' "
        "AND f.superseded_by IS NULL AND f.status != 'hidden'",
        (record,),
    ).fetchall():
        if fact["key"] in told:
            conn.execute(
                "UPDATE fact SET source_kind = 'message', source_evidence_id = NULL, source_page = NULL, "
                "source_chat_id = ?, source_message_id = ?, status = 'confirmed', created_by = ? WHERE id = ?",
                (fact["chat_id"], fact["message_id"], person, fact["id"]),
            )
            continue
        before = conn.execute(
            "SELECT * FROM fact WHERE key = ? AND version < ? AND source_evidence_id IS NOT ? "
            "ORDER BY version DESC LIMIT 1",
            (fact["key"], fact["version"], record),
        ).fetchone()
        if before is None or before["status"] == "hidden" or fact["conflict_with"] is not None:
            conn.execute("UPDATE fact SET status = 'hidden' WHERE id = ?", (fact["id"],))
        else:
            again = {name: before[name] for name in before.keys() if name not in ("id", "superseded_by")}  # noqa: SIM118
            again["version"] = int(fact["version"]) + 1
            row = conn.execute(
                f"INSERT INTO fact({', '.join(again)}) VALUES ({', '.join('?' * len(again))})", tuple(again.values())
            ).lastrowid
            conn.execute("UPDATE fact SET superseded_by = ? WHERE id = ?", (row, fact["id"]))
            back.append((str(fact["key"]), int(again["version"])))
        events.log("memory_hidden", {"item": f"fact:{fact['key']}", "reason": "record_made_private"})
    return back
