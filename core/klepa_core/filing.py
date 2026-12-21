"""Bills PR 2a: a record's filing. A record whose extraction ended with a current date in it is filed by a background
turn on its space's reader, which makes its items, bill periods and closed payments (the turn's text and tools come in
the host). It is fresh when a person sent the record in their chat less than a day before; else (a re-extraction, the
old Klepa's files, the catch-up) it is silent. The daily catch-up files the documents Klepa already holds, from the
current month on: what is still ahead first, then the rest, the oldest record first within each (R2.2)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime, time, timedelta

from .db import transaction
from .recurrence import next_date

CATCHUP_AT = time(10, 0)
FRESH_SECONDS = 86400
_BACK_DAYS = 62  # before the current month's first day (R3.0.1, the owner's "from the current month")
_AHEAD_DAYS = 365
_KEPT = ("stored", "processing", "processed", "failed")  # a record in another state is never filed (as reader.READABLE)
_DATES = (
    "SELECT field_value, repeat FROM fact WHERE source_evidence_id = ? AND superseded_by IS NULL "
    "AND status != 'hidden' AND field_kind LIKE 'date%'"
)


def _dates(conn: sqlite3.Connection, evidence_id: str) -> list[sqlite3.Row]:
    return list(conn.execute(_DATES, (evidence_id,)))


def _age(received_at: object, now: float) -> float | None:
    try:
        moment = datetime.fromisoformat(str(received_at))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return now - moment.timestamp()


def queue_for(conn: sqlite3.Connection, extraction_id: int, now: float) -> bool:
    """The record's filing, once per extraction, when the record holds a current date: fresh or silent. False when
    the extraction is filed already or its record has no current date fact."""
    row = conn.execute(
        "SELECT x.evidence_id, e.channel, e.received_at, e.state FROM extraction x JOIN evidence e "
        "ON e.id = x.evidence_id WHERE x.id = ?",
        (extraction_id,),
    ).fetchone()
    if row is None or row["state"] not in _KEPT:
        return False
    if conn.execute("SELECT 1 FROM filing WHERE extraction_id = ?", (extraction_id,)).fetchone() is not None:
        return False
    if not _dates(conn, str(row["evidence_id"])):
        return False
    age = _age(row["received_at"], now)
    fresh = row["channel"] == "telegram" and age is not None and age < FRESH_SECONDS
    conn.execute(
        "INSERT INTO filing(extraction_id, evidence_id, fresh, state, queued_at) VALUES (?, ?, ?, 'queued', ?)",
        (extraction_id, row["evidence_id"], int(fresh), now),
    )
    return True


def _days(value: str, repeat: str | None, first: date, today: date) -> set[date]:
    """A date fact's days that matter to the catch-up: a one-off's own; a repeat's next from the window's start and
    from today."""
    if repeat is None:
        day = next_date(value, None, first)
        return set() if day is None else {day}
    return {day for after in (first, today) if (day := next_date(value, repeat, after - timedelta(days=1)))}


def catch_up(conn: sqlite3.Connection, today: date, now: float) -> int:
    """Silent filings for the records Klepa holds: a current date in [the month's first day - 62 days, today + a
    year], in no thing, and its latest done extraction not filed (or its filing failed). In R2.2's order, kept by
    `queued_at`; how many were queued."""
    first = date(today.year, today.month, 1) - timedelta(days=_BACK_DAYS)
    last = today + timedelta(days=_AHEAD_DAYS)
    rows = conn.execute(
        "SELECT e.id, e.received_at, (SELECT MAX(x.id) FROM extraction x WHERE x.evidence_id = e.id "
        "AND x.state = 'done') AS extraction_id FROM evidence e "
        f"WHERE e.state IN ({', '.join('?' * len(_KEPT))}) "
        "AND NOT EXISTS (SELECT 1 FROM matter_record m WHERE m.evidence_id = e.id) "
        "AND EXISTS (SELECT 1 FROM fact f WHERE f.source_evidence_id = e.id AND f.superseded_by IS NULL "
        "AND f.status != 'hidden' AND f.field_kind LIKE 'date%')",
        _KEPT,
    ).fetchall()
    ahead: list[tuple[str, str, int, bool]] = []
    rest: list[tuple[str, str, int, bool]] = []
    for row in rows:
        if row["extraction_id"] is None:
            continue
        filed = conn.execute("SELECT state FROM filing WHERE extraction_id = ?", (row["extraction_id"],)).fetchone()
        if filed is not None and filed["state"] != "failed":
            continue
        days = {
            day
            for fact in _dates(conn, str(row["id"]))
            for day in _days(str(fact["field_value"]), fact["repeat"], first, today)
            if first <= day <= last
        }
        if not days:
            continue
        entry = (str(row["received_at"]), str(row["id"]), int(row["extraction_id"]), filed is not None)
        (ahead if max(days) >= today else rest).append(entry)
    order = sorted(ahead) + sorted(rest)
    with transaction(conn):
        for position, (_, evidence_id, extraction_id, again) in enumerate(order):
            at = now + position / 1000  # the order kept: filings are issued by queued_at
            if again:
                conn.execute(
                    "UPDATE filing SET state = 'queued', fresh = 0, attempts = 0, uncounted = 0, not_before = 0, "
                    "host_message_id = NULL, error = NULL, queued_at = ?, started_at = NULL, ended_at = NULL "
                    "WHERE extraction_id = ?",
                    (at, extraction_id),
                )
            else:
                conn.execute(
                    "INSERT INTO filing(extraction_id, evidence_id, fresh, state, queued_at) "
                    "VALUES (?, ?, 0, 'queued', ?)",
                    (extraction_id, evidence_id, at),
                )
    return len(order)
