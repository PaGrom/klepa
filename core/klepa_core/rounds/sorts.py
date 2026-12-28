"""What sort a find is (#638). What rests on an old remark is one of two: needed, or nice to have.

In the trials seven looks of ten in which nothing old mattered told something small that fitted a plan. So the look has
to say which of the two it is, and Core alone holds how many nice ones a week brings. The look is told neither that
there is a limit nor that it is reached: it could only learn to call a nice thing needed.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Collection

NEEDED, NICE = "needed", "nice to have"
SORTS = (
    "changed", "will not work", "weather", "deadline", "runs out", "missing", "awaited", "bill", "delivery",
    "two at once", "asked for", NEEDED, NICE, "other",
)  # fmt: skip
NICE_A_WEEK = 2
WEEK_SECONDS = 7 * 86400
HELD = "held"  # `find.why` of a nice one that Core took and sent to nobody


def unsorted(about: Collection[str], old: Collection[str], sort: str) -> str | None:
    """Why this sort does not fit. `about`: what the find rests on; `old`: the remarks laid into its picture."""
    if sort not in SORTS:
        return f"sort is one of: {', '.join(SORTS)}"
    if set(about) & set(old):
        return None if sort in (NEEDED, NICE) else f"it rests on an old thing: sort is {NEEDED} or {NICE}"
    return f"{NEEDED} and {NICE} are for what rests on an old thing" if sort in (NEEDED, NICE) else None


def holds(conn: sqlite3.Connection, person: str, sort: str, now: float) -> bool:
    """This person's week has had its nice ones: Core takes the find, and sends it to nobody."""
    if sort != NICE:
        return False
    had = conn.execute(
        "SELECT COUNT(*) FROM find WHERE person_id = ? AND sort = ? AND state IN ('waiting', 'sent') "
        "AND COALESCE(sent_at, made_at) > ?",
        (person, NICE, now - WEEK_SECONDS),
    ).fetchone()[0]
    return int(had) >= NICE_A_WEEK


def held(conn: sqlite3.Connection, person: str, now: float) -> set[str]:
    """The old things (`find.about`) that Core held back lately, while the week still has no place for them. They stay
    out of the picture: a look that is told nothing would bring the same one each time, and so say nothing else."""
    if not holds(conn, person, NICE, now):
        return set()
    rows = conn.execute(
        "SELECT about FROM find WHERE person_id = ? AND state = 'dropped' AND why = ? AND made_at > ?",
        (person, HELD, now - WEEK_SECONDS),
    )
    return {str(row[0]) for row in rows}
