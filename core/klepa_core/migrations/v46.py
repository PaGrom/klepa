"""Schema 46 (bills and summaries): the declined deadline offers kept as cancelled items."""

from __future__ import annotations

import json
import sqlite3
from datetime import date


def carry_declined_offers(conn: sqlite3.Connection) -> int:
    """Each deadline offer someone answered «No need» becomes a cancelled item with its fact, so a later filing of the
    same deadline counts it as there (design R2.9); one any item has already is skipped. How many it made."""
    rows = conn.execute(
        "SELECT * FROM deadline_offer o WHERE o.state = 'declined' "
        "AND NOT EXISTS (SELECT 1 FROM item i WHERE i.fact_key = o.fact_key) ORDER BY o.id"
    ).fetchall()
    made: set[str] = set()
    for row in rows:
        if row["fact_key"] in made:
            continue
        day = date.fromisoformat(str(row["deadline"]))
        of_month: int | None
        month: int | None
        if row["repeat"] == "yearly":  # #429's words for a date that comes back
            kind, of_month, month = "yearly", day.day, day.month
        elif row["repeat"] == "monthly":
            kind, of_month, month = "monthly", day.day, None
        else:
            kind, of_month, month = "once", None, None
        rule = json.dumps({"kind": kind, "every": 1, "weekdays": [], "day": of_month, "month": month})
        conn.execute(
            "INSERT INTO item(space_id, created_by, text, on_date, rule, todo, state, fact_key, fact_version, source, "
            "kind, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 1, 'cancelled', ?, ?, 'document', 'due', ?, ?)",
            (row["space_id"], row["answered_by"] or "core", row["text"], row["deadline"], rule,
             row["fact_key"], row["fact_version"], row["created_at"], row["created_at"]),
        )  # fmt: skip
        made.add(str(row["fact_key"]))
    return len(made)
