"""#392: a voice note's audio goes after `[retention] voice_days` (30); its record, transcript and card stay.

A daily pass (docs/architecture.md: Housekeeping). A voice record whose copy is in the documents folder, whose age
(from its import, for one brought from the old Klepa; else from its arrival) has reached the limit, and which has a
transcript, loses both of its audio copies; it is marked `expired` and stays found and read. One with no transcript is
kept, the owner told once, and removed at three times the limit anyway. Each removal goes in an order a stop can cut
anywhere: the card rewritten with the transcript, the documents copy (only while it is the bytes Core wrote: one the
person changed is skipped and logged), the incoming copy, then the row. A pass finishes what an earlier one began.
"""

from __future__ import annotations

import asyncio
import errno
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from . import cards
from .db import VOICE_SUFFIXES, transaction
from .documents import DocumentsFolder, DocumentsTimeout
from .durable import sha256_of
from .events import EventLog

REMOVED_AFTER_NO_TEXT = 3  # times voice_days: a voice note nobody could read still goes, later
_STATES = ("stored", "processed", "failed")  # never one being read


@dataclass(frozen=True)
class Removed:
    count: int
    skipped: int
    alerted: int


class _CopyChanged(Exception):
    """The documents copy is no longer the bytes Core wrote: the person changed it."""


async def remove_expired(
    conn: sqlite3.Connection,
    *,
    incoming_dir: Path,
    documents: DocumentsFolder,
    key: bytes,
    voice_days: int,
    events: EventLog,
    now: float,
    alert: Callable[..., object] | None = None,
) -> Removed:
    count = skipped = alerted = 0
    rows = conn.execute(
        f"SELECT * FROM evidence WHERE kind = 'voice' AND copy_state = 'copied' AND documents_path IS NOT NULL "
        f"AND state IN ({','.join('?' * len(_STATES))}) ORDER BY received_at",
        _STATES,
    ).fetchall()
    for listed in rows:
        row = conn.execute("SELECT * FROM evidence WHERE id = ? AND copy_state = 'copied'", (listed["id"],)).fetchone()
        if row is None:  # it became its speaker's alone meanwhile (#1032), and its copy is on the way
            continue
        if row["channel"] == "vault" and not str(row["original_name"] or "").lower().endswith(VOICE_SUFFIXES):
            continue  # a recording brought from the old Klepa, kept for good
        age = now - _since(row)
        if age < voice_days * 86400:
            continue
        if not _has_transcript(conn, row) and age < REMOVED_AFTER_NO_TEXT * voice_days * 86400:
            if row["voice_alerted_at"] is None:  # marked once the alert is queued: none bound yet, the next pass tries
                told = True if alert is None else bool(alert(days=voice_days, until=REMOVED_AFTER_NO_TEXT * voice_days))
                if told:
                    conn.execute("UPDATE evidence SET voice_alerted_at = ? WHERE id = ?", (now, row["id"]))
                    events.log("voice_kept_no_transcript", {"evidence_id": row["id"]})
                    alerted += 1
            continue
        card = cards.build_card(
            {**dict(row), "state": "expired", "removed_at": now}, cards.texts_of(conn, str(row["id"]))
        )
        try:
            await documents.call(
                _expire_copy, documents.root, str(row["documents_path"]), str(row["sha256"]), card, key
            )
            await asyncio.to_thread((incoming_dir / str(row["incoming_path"])).unlink, missing_ok=True)
        except _CopyChanged:
            skipped += 1
            events.log("voice_copy_changed", {"evidence_id": row["id"]})
            continue
        except (OSError, DocumentsTimeout) as exc:  # the folder away: a later pass goes on
            skipped += 1
            events.log("voice_removal_deferred", {"evidence_id": row["id"], "error": type(exc).__name__})
            continue
        with transaction(conn):
            conn.execute("UPDATE evidence SET state = 'expired', removed_at = ? WHERE id = ?", (now, row["id"]))
            conn.execute(  # an unread note gone at three times the limit: its reading would only fail
                "UPDATE job SET state = 'cancelled' WHERE evidence_id = ? AND state = 'queued'", (row["id"],)
            )
        events.log("voice_removed", {"evidence_id": row["id"]})
        count += 1
    return Removed(count, skipped, alerted)


def _since(row: sqlite3.Row) -> float:
    if row["imported_at"] is not None:
        return float(row["imported_at"])
    return datetime.fromisoformat(str(row["received_at"]).replace("Z", "+00:00")).timestamp()


def _has_transcript(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    """Read to the end: its text, or a done reading with no words in it (a silent note)."""
    if row["state"] != "processed":
        return False
    found = conn.execute(
        "SELECT 1 FROM evidence_text WHERE evidence_id = ? UNION ALL "
        "SELECT 1 FROM job WHERE evidence_id = ? AND state = 'done' LIMIT 1",
        (row["id"], row["id"]),
    ).fetchone()
    return found is not None


def _expire_copy(root: Path, documents_path: str, sha256: str, card: dict[str, Any], key: bytes) -> None:
    """In the documents folder, through its guard: the card first, then the copy, if it is still Core's."""
    if not root.is_dir():  # never touch a root that is not there: it may live on a volume not mounted yet
        raise FileNotFoundError(errno.ENOENT, "documents folder is missing")
    copy = root / documents_path
    try:
        if sha256_of(copy) != sha256:
            raise _CopyChanged(documents_path)
    except FileNotFoundError:
        pass  # removed by a pass a stop cut off
    cards.rewrite_card(copy.parent, card, key)
    copy.unlink(missing_ok=True)
