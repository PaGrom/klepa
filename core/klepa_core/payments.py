"""#851: which open bill a document may pay. Core only finds the periods whose own paper has a sum of this one, and
keeps a silent filing's doubt; whether it is that supplier's, and paid, the model says from the papers. A sum alone
closes nothing."""

from __future__ import annotations

import sqlite3
from collections.abc import Collection, Sequence

from .knowledge import sum_of

# an open period of a bill Klepa reminds of (`nudge`), its thing not closed
_OPEN = (
    "SELECT d.id AS period, d.due_on, d.label, i.* FROM due_period d JOIN item i ON i.id = d.item_id "
    "WHERE d.state = 'open' AND i.state = 'open' AND i.nudge = 1 AND i.kind = 'due' "
    "AND (i.matter_id IS NULL OR EXISTS (SELECT 1 FROM matter m WHERE m.id = i.matter_id AND m.state = 'open'))"
)
# a silent filing's doubt: its question goes with the bill's reminder, never as a message of its own (R2.5)
_DOUBT = (
    "SELECT q.*, f.evidence_id AS record, e.space_id AS record_space FROM payment_question q "
    "JOIN filing f ON f.extraction_id = q.filing_id JOIN evidence e ON e.id = f.evidence_id "
    "JOIN due_period d ON d.id = q.row_id WHERE f.fresh = 0 AND d.state = 'open' "
)


def sums(conn: sqlite3.Connection, record: str) -> frozenset[str]:
    """The sums the record gives, by what is known of it: each one number, however it is written; no zero."""
    found = {
        sum_of(str(row[0]))
        for row in conn.execute(
            "SELECT field_value FROM fact WHERE source_evidence_id = ? AND superseded_by IS NULL "
            "AND status != 'hidden' AND field_kind LIKE 'amount%' AND field_value IS NOT NULL",
            (record,),
        )
    }
    return frozenset(one for one in found if one is not None)


def papers(conn: sqlite3.Connection, period: int) -> list[str]:
    """The records whose filing gave the period: the bill itself, not what was linked later."""
    return [
        str(row[0])
        for row in conn.execute(
            "SELECT DISTINCT f.evidence_id FROM filing_effect e JOIN filing f ON f.extraction_id = e.filing_id "
            "WHERE e.row_id = ? AND e.kind IN ('added', 'period') ORDER BY e.id",
            (period,),
        )
    ]


def same_sum(conn: sqlite3.Connection, record: str) -> list[tuple[sqlite3.Row, str]]:
    """The open periods whose own paper has a sum of this record, each with that paper; not the record's own."""
    here = sums(conn, record)
    found = []
    for row in conn.execute(f"{_OPEN} ORDER BY d.due_on, d.id").fetchall() if here else ():
        given = papers(conn, int(row["period"]))
        if record not in given:
            found += [(row, paper) for paper in given if here & sums(conn, paper)][:1]
    return found


def open_period(conn: sqlite3.Connection, period: int) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute(f"{_OPEN} AND d.id = ?", (period,)).fetchone()
    return row


def doubts(
    conn: sqlite3.Connection, periods: Collection[int], states: Sequence[str] = ("pending", "asked")
) -> list[sqlite3.Row]:
    """The doubts silent filings had about these periods, still open, the oldest first."""
    marks, wanted = ", ".join("?" * len(periods)), ", ".join("?" * len(states))
    return conn.execute(
        f"{_DOUBT} AND q.row_id IN ({marks}) AND q.state IN ({wanted}) ORDER BY q.id", (*periods, *states)
    ).fetchall()


def doubts_of(conn: sqlite3.Connection, record: str) -> list[sqlite3.Row]:
    """The same, of this record's filing."""
    return conn.execute(
        f"{_DOUBT} AND f.evidence_id = ? AND q.state IN ('pending', 'asked') ORDER BY q.id", (record,)
    ).fetchall()


def asked_before(conn: sqlite3.Connection, record: str, period: int) -> bool:
    """Whether a filing of this record had a question about this period already, whatever came of it."""
    found = conn.execute(
        "SELECT 1 FROM payment_question q JOIN filing f ON f.extraction_id = q.filing_id "
        "WHERE f.evidence_id = ? AND q.row_id = ?",
        (record, period),
    ).fetchone()
    return found is not None


def may_pay(conn: sqlite3.Connection, record: str, spaces: Collection[str]) -> list[tuple[sqlite3.Row, str]]:
    """The open periods this record may have to do with a payment of, each with the record that may show it: those of
    its sum, those its filing doubted, and, of a bill, those another record's filing did. Only records of these
    spaces are named."""
    bill = conn.execute(  # a paper that gave a period is a bill: next month's of the same sum pays nothing
        "SELECT 1 FROM filing_effect e JOIN filing f ON f.extraction_id = e.filing_id "
        "WHERE f.evidence_id = ? AND e.row_id IS NOT NULL AND e.kind IN ('added', 'period')",
        (record,),
    ).fetchone()
    found = {} if bill else {int(row["period"]): (row, record) for row, _ in same_sum(conn, record)}
    own = [int(row["period"]) for row in conn.execute(_OPEN).fetchall() if record in papers(conn, int(row["period"]))]
    for doubt in (*doubts_of(conn, record), *(doubts(conn, own) if own else ())):
        row = open_period(conn, int(doubt["row_id"]))
        if row is not None and doubt["record_space"] in spaces:
            found.setdefault(int(row["period"]), (row, str(doubt["record"])))
    return [found[period] for period in sorted(found, key=lambda one: (str(found[one][0]["due_on"]), one))]
