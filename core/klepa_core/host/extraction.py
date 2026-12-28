"""Stage 3b: the archive read for facts in the background (spec of stage 3, section 3b).

Each record with text is extracted once per text version: a turn of its space's reader peer reads it with `get` and
`view_page` and remembers its facts with `remember`, quoting it (tools.py keeps the turn on its own record). Core's
reader loop (reader.py) issues extractions when no reading waits, so people's files are read first. A record is ready
once nothing reads it any more: no job or background reading queued or running, its album quiet, its batch not one its
sender cancelled. A queued extraction whose text changed meanwhile is cancelled as stale, and the next backfill queues
the new version. Core's own records are not extracted (stage 3c brings the migrated ones).
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable
from datetime import datetime

from ..db import transaction
from ..merge import IN_ORIGINALS
from ..papers import SENT, waiting

READY_STATES = ("stored", "processing", "processed", "failed")
STALE = "stale"

_READY = (
    "(e.channel IN {originals} OR (e.channel = 'core' AND e.tags LIKE '%\"migrated\"%')) "
    "AND e.state IN ({states}) "
    "AND EXISTS (SELECT 1 FROM evidence_text t WHERE t.evidence_id = e.id) "
    "AND NOT EXISTS (SELECT 1 FROM job j WHERE j.evidence_id = e.id AND j.state IN ('queued', 'running')) "
    "AND NOT EXISTS (SELECT 1 FROM reading r WHERE r.evidence_id = e.id AND r.state IN ('queued', 'running')) "
    "AND NOT EXISTS (SELECT 1 FROM host_message_item i JOIN host_message m ON m.id = i.host_message_id "
    "WHERE i.evidence_id = e.id AND m.cancelled_at IS NOT NULL) "
    "AND NOT EXISTS (SELECT 1 FROM no_extract n WHERE n.evidence_id = e.id) "
    "AND NOT {waits}"  # #986: a paper of a mail whose person has not said yet whose it is
).format(states=", ".join(repr(state) for state in READY_STATES), originals=IN_ORIGINALS, waits=waiting("e.id"))


def text_hash(conn: sqlite3.Connection, evidence_id: str) -> str | None:
    """The record's text version: the SHA-256 of its pages in order; None when it has no text."""
    pages = conn.execute(
        "SELECT page, text FROM evidence_text WHERE evidence_id = ? ORDER BY page", (evidence_id,)
    ).fetchall()
    if not pages:
        return None
    digest = hashlib.sha256()
    for page in pages:
        digest.update(f"{int(page['page'])}\x00{page['text']}\x01".encode())
    return digest.hexdigest()


def backfill(conn: sqlite3.Connection, clock: Callable[[], float]) -> int:
    """Queue an extraction for each ready record whose current text version has none; how many were queued. A record
    whose text is no newer than an extraction already looked at it is passed over without reading its text (the
    final review's I4: a pass runs every few seconds over the whole archive)."""
    rows = conn.execute(
        "SELECT e.id, e.space_id, "
        "(SELECT MAX(t.created_at) FROM evidence_text t WHERE t.evidence_id = e.id) AS text_at "
        f"FROM evidence e WHERE {_READY} "
        "AND NOT EXISTS (SELECT 1 FROM no_extract n WHERE n.evidence_id = e.id) "  # set aside by a restore (4c part 4B)
        "AND NOT EXISTS (SELECT 1 FROM extraction x WHERE x.evidence_id = e.id "
        "AND x.text_at >= (SELECT MAX(t.created_at) FROM evidence_text t WHERE t.evidence_id = e.id))"
    ).fetchall()
    queued = 0
    with transaction(conn):
        for row in rows:
            version = text_hash(conn, str(row["id"]))
            if version is None:
                continue
            existing = conn.execute(
                "SELECT state, error FROM extraction WHERE evidence_id = ? AND text_hash = ?", (row["id"], version)
            ).fetchone()
            if existing is None:
                conn.execute(
                    "INSERT INTO extraction(evidence_id, text_hash, text_at, space_id, state, queued_at) "
                    "VALUES (?, ?, ?, ?, 'queued', ?)",
                    (row["id"], version, row["text_at"], row["space_id"], clock()),
                )
                queued += 1
            elif existing["state"] == "cancelled" and existing["error"] == STALE:  # its text came back
                conn.execute(
                    "UPDATE extraction SET state = 'queued', text_at = ?, error = NULL, ended_at = NULL, "
                    "not_before = 0 WHERE evidence_id = ? AND text_hash = ?",
                    (row["text_at"], row["id"], version),
                )
                queued += 1
            else:  # this text was looked at already: the next pass passes it over
                conn.execute(
                    "UPDATE extraction SET text_at = MAX(text_at, ?) WHERE evidence_id = ? AND text_hash = ?",
                    (row["text_at"], row["id"], version),
                )
    return queued


def next_ready(
    conn: sqlite3.Connection, now: float, *, album_quiet: float = 60.0, people_only: bool = False
) -> sqlite3.Row | None:
    """The newest queued extraction whose record is ready and whose version is still the record's text. One whose
    text changed is cancelled as stale. `people_only`: what people sent, not the old Klepa's files or notes
    (review of #430)."""
    rows = conn.execute(
        "SELECT x.*, e.space_id AS now_space, e.chat_id, e.media_group_id FROM extraction x "
        f"JOIN evidence e ON e.id = x.evidence_id WHERE x.state = 'queued' AND x.not_before <= ? AND {_READY} "
        + (f"AND e.channel IN {SENT} " if people_only else "")  # not the old Klepa's files or notes
        + "ORDER BY e.received_at DESC, x.id",
        (now,),
    ).fetchall()
    for row in rows:
        if text_hash(conn, str(row["evidence_id"])) != row["text_hash"]:
            conn.execute(
                "UPDATE extraction SET state = 'cancelled', ended_at = ?, error = ? WHERE id = ?",
                (now, STALE, row["id"]),
            )
            continue
        if _album_open(conn, row["chat_id"], row["media_group_id"], now, album_quiet):
            continue
        found: sqlite3.Row = row
        return found
    return None


def _album_open(
    conn: sqlite3.Connection, chat_id: int | None, media_group_id: str | None, now: float, quiet: float
) -> bool:
    if not media_group_id or chat_id is None:
        return False
    row = conn.execute(
        "SELECT MAX(received_at) FROM evidence WHERE chat_id = ? AND media_group_id = ?", (chat_id, media_group_id)
    ).fetchone()
    try:
        last = None if row[0] is None else datetime.fromisoformat(row[0]).timestamp()
    except ValueError:
        return False
    return last is not None and now - last < quiet
