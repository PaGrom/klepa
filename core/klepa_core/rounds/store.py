"""What the rounds keep, and how long (#638). No text of a remark is copied anywhere here."""

from __future__ import annotations

import json
import sqlite3
from typing import NamedTuple

from ..db import transaction

WORDS_SECONDS = 30 * 86400  # a find's own words, the questions asked, the numbers of what was seen
ROWS_SECONDS = 60 * 86400
ENDED = "state IN ('done', 'failed', 'skipped')"
REFUSED = "refused"  # `round.why` of a look whose find Core refused twice


def on_since(conn: sqlite3.Connection, person: str) -> float | None:
    """When this person turned the rounds on; None while they are off."""
    row = conn.execute("SELECT on_since FROM round_pref WHERE person_id = ?", (person,)).fetchone()
    return None if row is None or row["on_since"] is None else float(row["on_since"])


def given(conn: sqlite3.Connection, person: str) -> bool:
    """The owner gives it to them, whether it is on or not."""
    row = conn.execute("SELECT given_at FROM round_pref WHERE person_id = ?", (person,)).fetchone()
    return row is not None and row["given_at"] is not None


class Wish(NamedTuple):
    id: int
    words: str
    at: float


def wishes(conn: sqlite3.Connection, person: str) -> list[Wish]:
    """What they asked to be told, in their own words, the oldest first."""
    rows = conn.execute(
        "SELECT id, words, at FROM round_interest WHERE person_id = ? AND ended_at IS NULL ORDER BY id", (person,)
    )
    return [Wish(int(row["id"]), str(row["words"]), float(row["at"])) for row in rows]


def without(conn: sqlite3.Connection, person: str) -> frozenset[str]:
    """What this person took out of their rounds' box: modules by id, and `web_search`."""
    row = conn.execute("SELECT without FROM round_pref WHERE person_id = ?", (person,)).fetchone()
    return frozenset() if row is None else frozenset(str(one) for one in json.loads(row["without"]))


def clear_sent(conn: sqlite3.Connection, which: str, given: tuple[object, ...] = ()) -> None:
    """Core's own copies of messages: one that has not left yet never does, and of one that has the words go."""
    conn.execute(
        f"UPDATE outbound SET state = 'FAILED', last_error = 'withdrawn' WHERE ({which}) "
        "AND state IN ('PENDING', 'RETRY_WAIT')",
        given,
    )
    conn.execute(
        f"UPDATE outbound SET payload = json_set(payload, '$.text', '') WHERE ({which}) AND state != 'SENDING'", given
    )


def forget_old(conn: sqlite3.Connection, now: float) -> None:
    """The day's tidying."""
    words, rows = now - WORDS_SECONDS, now - ROWS_SECONDS
    with transaction(conn):
        conn.execute(f"UPDATE round SET picture = NULL WHERE picture IS NOT NULL AND {ENDED}")
        conn.execute("UPDATE find SET text = NULL, do = NULL, also = NULL WHERE made_at < ?", (words,))
        conn.execute("UPDATE round_question SET words = NULL WHERE at < ? AND words IS NOT NULL", (words,))
        conn.execute("DELETE FROM module_seen WHERE at < ?", (words,))
        conn.execute("DELETE FROM round_again WHERE state != 'waiting' AND at < ?", (words,))
        conn.execute("DELETE FROM round_interest WHERE ended_at < ?", (words,))
        conn.execute("DELETE FROM taste WHERE undone_at < ?", (words,))
        old = f"(SELECT id FROM round WHERE queued_at < ? AND {ENDED})"
        for table in ("round_matter", "round_question", "round_pick", "find"):
            conn.execute(f"DELETE FROM {table} WHERE round_id IN {old}", (rows,))
        conn.execute(f"DELETE FROM round WHERE queued_at < ? AND {ENDED}", (rows,))
        conn.execute("DELETE FROM when_run WHERE queued_at < ? AND state IN ('done', 'failed')", (rows,))


def after_restore(conn: sqlite3.Connection, now: float) -> None:
    """Inside the restore's transaction. What was said, done or forgotten since the snapshot is not known, so nobody has
    the mode until they turn it on again, nothing that waited goes out, and no words stay that may have been forgotten
    since: what a remark is about can be written anew."""
    conn.execute(
        "UPDATE round_pref SET on_since = NULL, off_why = 'restore', told_at = NULL WHERE on_since IS NOT NULL"
    )
    conn.execute(f"UPDATE round SET state = 'failed', why = 'restore', ended_at = ? WHERE NOT ({ENDED})", (now,))
    conn.execute("UPDATE round SET picture = NULL WHERE picture IS NOT NULL")
    conn.execute(  # nobody was told
        "UPDATE round_matter SET came = 'looked' WHERE came = 'told' "
        "AND round_id IN (SELECT round_id FROM find WHERE state = 'waiting')"
    )
    conn.execute("UPDATE find SET state = 'dropped', why = 'restore' WHERE state = 'waiting'")
    conn.execute("UPDATE find SET text = NULL, do = NULL, also = NULL")
    clear_sent(conn, "idempotency_key LIKE 'find:%' OR idempotency_key LIKE 'find_no:%'")
    conn.execute("UPDATE round_question SET words = NULL")
    conn.execute("UPDATE round_again SET state = 'dropped' WHERE state = 'waiting'")
    conn.execute("UPDATE round_again SET because = '', questions = '[]'")
    conn.execute("DELETE FROM when_words")
    conn.execute(  # whether the question for the home town went out since is not known: it is never asked twice
        "INSERT OR IGNORE INTO host_setting(key, value) SELECT 'rounds_town_asked', ? WHERE EXISTS "
        "(SELECT 1 FROM round_pref WHERE told_at IS NOT NULL OR on_since IS NOT NULL OR off_why IS NOT NULL)",
        (str(now),),
    )
    conn.execute("UPDATE when_run SET state = 'failed', ended_at = ? WHERE state IN ('queued', 'running')", (now,))
