"""#412: the old Klepa's photos of one document, brought over by the importer, become its PDF.

In a chat, two or more photos sent at once are a draft, and the model orders them into a PDF (gatekeeper/drafts.py).
The old Klepa's archive keeps no albums: only who sent each photo and when. So the photos one person sent within a
minute, in one space, are a group (`group`, after an import); once each is read (reader.py's readings), a background
turn of the space's reader is given their names and texts (`arrange_text`) and calls make_pdf once per document among
them, its photos in their order. A group may hold several documents (an act and its back, and a notice), or none
(photos of a flat): the turn decides, Core only groups. Such a draft is `imported`: its PDF is kept in the archive, as
a derived record, and sent to nobody.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable

from ..db import transaction
from ..gatekeeper.drafts import MAX_PAGES, MIN_PAGES, USABLE, _image

GROUP_SECONDS = 60  # photos one person sent this close to the one before are one group
PAGE_CHARS = 1500  # of each photo's text the turn is given: enough to tell what it is and how it runs on
MESSAGE_CHARS = 40_000  # of all the photos' texts together: a hundred photos get less each


def group(conn: sqlite3.Connection, clock: Callable[[], float]) -> int:
    """Group the imported photos no group holds yet: one person's, in one space, each sent at most GROUP_SECONDS after
    the one before, two at least. Returns how many groups it made; run again, it makes nothing twice."""
    rows = [  # the pages a draft takes: photos, and files of an image type its renderer draws
        row
        for row in conn.execute(
            "SELECT e.*, e.authenticated_subject AS person FROM evidence e "
            f"WHERE e.channel = 'vault' AND e.state IN ({', '.join('?' * len(USABLE))}) "
            "AND NOT EXISTS (SELECT 1 FROM import_group_page p WHERE p.evidence_id = e.id) "
            # within a second, the order of the old Klepa's messages: names sort "page 10" before "page 2"
            "ORDER BY e.space_id, e.authenticated_subject, e.message_date, "
            "(SELECT MIN(a.message_id) FROM arrival a WHERE a.evidence_id = e.id), e.original_name, e.id",
            USABLE,
        ).fetchall()
        if _image(row)
    ]
    runs: list[list[sqlite3.Row]] = []
    for row in rows:
        last = runs[-1][-1] if runs else None
        if (
            last is not None
            and (last["space_id"], last["person"]) == (row["space_id"], row["person"])
            and int(row["message_date"]) - int(last["message_date"]) <= GROUP_SECONDS
        ):
            runs[-1].append(row)
        else:
            runs.append([row])
    made = 0
    with transaction(conn):
        for run in runs:
            if len(run) < MIN_PAGES:
                continue
            if _touches_a_group(conn, run):  # a photo next to one grouped earlier: that group was made without it
                continue
            for start in range(0, len(run), MAX_PAGES):  # a run longer than a document takes: several groups
                chunk = run[start : start + MAX_PAGES]
                if len(chunk) < MIN_PAGES:
                    continue
                cursor = conn.execute(
                    "INSERT INTO import_group(space_id, person_id, state, queued_at) VALUES (?, ?, 'queued', ?)",
                    (chunk[0]["space_id"], chunk[0]["person"], clock()),
                )
                conn.executemany(
                    "INSERT INTO import_group_page(group_id, position, evidence_id) VALUES (?, ?, ?)",
                    [(cursor.lastrowid, n, row["id"]) for n, row in enumerate(chunk, 1)],
                )
                made += 1
    return made


def _touches_a_group(conn: sqlite3.Connection, run: list[sqlite3.Row]) -> bool:
    """A grouped photo of the same person and space was sent within GROUP_SECONDS of this run (a later import)."""
    first, last = int(run[0]["message_date"]), int(run[-1]["message_date"])
    row = conn.execute(
        "SELECT 1 FROM import_group_page p JOIN evidence e ON e.id = p.evidence_id JOIN import_group g ON g.id = "
        "p.group_id WHERE g.space_id = ? AND g.person_id = ? AND e.message_date BETWEEN ? AND ? LIMIT 1",
        (run[0]["space_id"], run[0]["person"], first - GROUP_SECONDS, last + GROUP_SECONDS),
    ).fetchone()
    return row is not None


def records(conn: sqlite3.Connection, group_id: int) -> list[str]:
    return [
        str(row[0])
        for row in conn.execute(
            "SELECT evidence_id FROM import_group_page WHERE group_id = ? ORDER BY position", (group_id,)
        )
    ]


def next_ready(conn: sqlite3.Connection, now: float) -> sqlite3.Row | None:
    """The oldest queued group each of whose photos is read: it has a text, or its reading is over (failed too), or its
    picture could not be drawn for a reading. A photo whose reading is not queued yet is waited for (the reader's
    backfill queues it a few seconds after its job)."""
    return conn.execute(  # type: ignore[no-any-return]
        "SELECT g.* FROM import_group g WHERE g.state = 'queued' AND g.not_before <= ? AND NOT EXISTS ("
        "SELECT 1 FROM import_group_page p WHERE p.group_id = g.id "
        "AND NOT EXISTS (SELECT 1 FROM evidence_text t WHERE t.evidence_id = p.evidence_id) "
        "AND NOT EXISTS (SELECT 1 FROM reading r WHERE r.evidence_id = p.evidence_id "
        "AND r.state IN ('done', 'failed', 'cancelled')) "
        "AND NOT EXISTS (SELECT 1 FROM job j WHERE j.evidence_id = p.evidence_id "
        "AND j.state IN ('failed', 'cancelled'))) "
        "ORDER BY g.id LIMIT 1",
        (now,),
    ).fetchone()


def arrange_text(conn: sqlite3.Connection, group_id: int) -> str:
    """The turn's task: the group's photos in the order they were sent, each with its record, name and text."""
    lines = []
    photos = records(conn, group_id)
    each = max(200, min(PAGE_CHARS, MESSAGE_CHARS // max(len(photos), 1) - 60))  # less its record and name
    for number, record in enumerate(photos, 1):
        row = conn.execute("SELECT original_name FROM evidence WHERE id = ?", (record,)).fetchone()
        text = " ".join(
            str(page[0]) for page in conn.execute(
                "SELECT text FROM evidence_text WHERE evidence_id = ? ORDER BY page", (record,)
            )
        )  # fmt: skip
        text = " ".join(text.split())  # one line: a page's own lines never pass for another photo's
        if len(text) > each:
            text = text[:each] + " […]"
        name = "" if row is None or not row[0] else f", file {' '.join(str(row[0]).split())}"
        lines.append(f"{number}. record {record}{name}: {text or '(no text read)'}")
    return (
        "These photos were sent to the family's old assistant one after another, within a minute each. Find each "
        "document photographed in two or more of them and call klepa__make_pdf once for it, with add: its records in "
        "page order, and title. Leave alone a photo that is a document by itself or no document.\n" + "\n".join(lines)
    )
