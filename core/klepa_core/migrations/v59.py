"""Schema 59 (#981): the matters a filing made before Core kept that, and the doubles among them."""

from __future__ import annotations

import sqlite3

# made and last changed while the filing of its record ran, which nothing but the times tells
_FILED = """UPDATE matter SET filed_in = (
    SELECT f.extraction_id FROM filing f JOIN matter_record r ON r.evidence_id = f.evidence_id
    WHERE r.matter_id = matter.id AND f.state = 'done'
      AND matter.created_at BETWEEN f.started_at AND f.ended_at AND matter.updated_at <= f.ended_at
      AND r.added_at BETWEEN f.started_at AND f.ended_at
    ORDER BY f.extraction_id LIMIT 1)
WHERE state = 'open'"""
# a filing's, with one record and nothing else, and the open one of the same space, no filing's, that has the record too
_DOUBLES = """SELECT m.id, (
        SELECT o.id FROM matter o JOIN matter_record s ON s.matter_id = o.id
        WHERE s.evidence_id = r.evidence_id AND o.id != m.id AND o.state = 'open' AND o.space_id = m.space_id
          AND o.filed_in IS NULL
        ORDER BY s.added_at DESC, o.id DESC LIMIT 1) AS other
    FROM matter m JOIN matter_record r ON r.matter_id = m.id
    WHERE m.state = 'open' AND m.filed_in IS NOT NULL AND m.notes = ''
      AND NOT EXISTS (SELECT 1 FROM item i WHERE i.matter_id = m.id)
      AND (SELECT COUNT(*) FROM matter_record n WHERE n.matter_id = m.id) = 1"""


def join_doubles(conn: sqlite3.Connection) -> None:
    """An empty double goes into the other one, as it would have when the person spoke. Its row and its record stay, so
    it can be opened again."""
    conn.execute(_FILED)
    for double, other in conn.execute(_DOUBLES).fetchall():
        if other is not None:
            conn.execute("UPDATE matter SET state = 'removed', joined_to = ? WHERE id = ?", (other, double))
