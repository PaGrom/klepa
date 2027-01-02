"""What is kept of the watched pages (#1125), and how long. A page is its person's alone: their sentence, its
address and what it said are in no other table and told to nobody else. When one ends by their word, all of that goes
at once."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime

from ..db import transaction
from ..knowledge import normalize
from ..rounds.store import withdraw
from .place import Place, What, mark

MOST = 10  # pages one person has watched at a time
WORDS_SECONDS = 30 * 86400
ROWS_SECONDS = 60 * 86400
OVER = "state IN ('told', 'ended', 'stopped')"
_ERASED = (
    "words = NULL, address = NULL, title = NULL, host = NULL, place = NULL, seen = NULL, wall = NULL, so = NULL, "
    "tell = NULL"
)


def add(
    conn: sqlite3.Connection,
    *,
    person: str,
    message: int,
    words: str,
    address: str,
    title: str,
    host: str,
    what: What,
    below: float | None,
    place: Place,
    lines: Iterable[str],
    until: float,
    next_at: float,
    now: float,
) -> int | None:
    """One more page, in the place of an older watch of the same one; None when they have as many as one may have.
    `lines`: of the page as the run that set it was shown it."""
    with transaction(conn):
        on = conn.execute(
            "SELECT id, address FROM watch WHERE person_id = ? AND state IN ('on', 'so', 'restored')", (person,)
        ).fetchall()
        older = [int(row["id"]) for row in on if row["address"] == address]
        if len(on) - len(older) >= MOST:
            return None
        for one in older:
            end(conn, one, "stopped", "again", now)
        today = datetime.fromtimestamp(now, UTC).date().isoformat()
        made = conn.execute(
            "INSERT INTO watch(person_id, message_id, words, address, title, host, what, below, place, seen, state, "
            "next_at, until_at, ok_at, made_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'on', ?, ?, ?, ?)",
            (person, message, words, address, title, host, what, below, place.kept(),
             json.dumps(dict.fromkeys(map(mark, lines), today)), next_at, until, now, now),
        )  # fmt: skip
    return int(made.lastrowid or 0)


def end(conn: sqlite3.Connection, watch: int, state: str, why: str | None, now: float) -> None:
    """Over, and its words erased. What of it has not left yet never does."""
    conn.execute(
        f"UPDATE watch SET {_ERASED}, state = ?, why = ?, next_at = NULL, ended_at = COALESCE(ended_at, ?) "
        "WHERE id = ?",
        (state, why, now, watch),
    )
    withdraw(conn, "idempotency_key GLOB ? OR idempotency_key GLOB ?", (f"watch:{watch}:*", f"watch_*:{watch}:*"))


def forget_words(conn: sqlite3.Connection, person: str, words: str, now: float) -> None:
    """Inside a transaction: what they have forgotten is watched no more, by their own sentence or by the name of the
    thing, of which the whole words count: it is a stranger's text."""
    wanted = normalize(words)
    named = re.compile(rf"(?<!\w){re.escape(wanted)}(?!\w)")
    for row in conn.execute(
        "SELECT id, words, title FROM watch WHERE person_id = ? AND words IS NOT NULL", (person,)
    ).fetchall():
        if wanted in normalize(str(row["words"])) or named.search(normalize(str(row["title"] or ""))):
            end(conn, int(row["id"]), "ended", "forgotten", now)


def forget_old(conn: sqlite3.Connection, now: float) -> None:
    """The day's tidying."""
    with transaction(conn):
        unanswered = "SELECT id FROM watch WHERE state = 'restored' AND restored_at < ?"
        for row in conn.execute(unanswered, (now - WORDS_SECONDS,)).fetchall():
            end(conn, int(row["id"]), "ended", "restore", now)
        conn.execute(f"UPDATE watch SET {_ERASED} WHERE {OVER} AND ended_at < ?", (now - WORDS_SECONDS,))
        conn.execute(f"DELETE FROM watch WHERE {OVER} AND ended_at < ?", (now - ROWS_SECONDS,))


def after_restore(conn: sqlite3.Connection, now: float) -> None:
    """Inside the restore's transaction. Some may have been stopped since the snapshot, so all stand still until their
    person says that they go on; what was over keeps no words, for these may have been forgotten since."""
    conn.execute(f"UPDATE watch SET {_ERASED} WHERE {OVER}")
    conn.execute(
        "UPDATE watch SET state = 'restored', tell = 'restored', restored_at = ?, next_at = NULL, asks_at = NULL, "
        "so_at = NULL, so = NULL, wall = NULL WHERE state IN ('on', 'so', 'restored')",
        (now,),
    )
