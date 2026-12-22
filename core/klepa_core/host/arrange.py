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

import json
import sqlite3
from bisect import bisect_left, insort
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Sequence

from ..db import transaction
from ..gatekeeper.drafts import MAX_PAGES, MIN_PAGES, USABLE, _image

GROUP_SECONDS = 60  # photos one person sent this close to the one before are one group
PAGE_CHARS = 1500  # of each photo's text the turn is given: enough to tell what it is and how it runs on
MESSAGE_CHARS = 40_000  # of all the photos' texts together: a hundred photos get less each


def group(conn: sqlite3.Connection, clock: Callable[[], float]) -> int:
    """Group the imported photos no group holds yet: one person's, in one space, each sent at most GROUP_SECONDS after
    the one before, two at least. A photo that came next to a group no document was made of (#420: a page that failed
    the first import) makes that group anew, with it. Returns how many groups it made; run again, it makes nothing
    twice."""
    made: set[int] = set()
    ungrouped = "e.channel = 'vault' AND NOT EXISTS (SELECT 1 FROM import_group_page p WHERE p.evidence_id = e.id)"
    with transaction(conn):
        conn.execute(  # a record an earlier version's restore brought back from its card has no date of its own
            "UPDATE evidence SET message_date = CAST(strftime('%s', received_at) AS INTEGER) "
            "WHERE channel = 'vault' AND message_date IS NULL"
        )
        dates = _grouped_dates(conn)
        for run in _runs(_photos(conn, ungrouped)):
            space, person = str(run[0]["space_id"]), str(run[0]["person"])
            pages, old = run, set[int]()
            while near := _groups_near(dates[space, person], pages) - old:
                old |= near
                pages = _photos(  # a group's page may be a chat's record by now: its photo was merged into its twin
                    conn,
                    f"e.space_id = ? AND (e.id IN ({_marks(run)}) OR e.id IN "
                    f"(SELECT p.evidence_id FROM import_group_page p WHERE p.group_id IN ({_marks(old)})))",
                    (space, *(row["id"] for row in run), *old),
                )
                pages = _in_order(conn, pages, old)
            chunks = [
                [str(row["id"]) for row in pages[start : start + MAX_PAGES]]  # a run longer than a document takes
                for start in range(0, len(pages), MAX_PAGES)
            ]
            chunks = [chunk for chunk in chunks if len(chunk) >= MIN_PAGES]
            before = [records(conn, group_id) for group_id in old]
            if all(chunk in before for chunk in chunks):
                continue  # one photo alone, or the odd one of a long run: nothing new to arrange
            if any(_made_document(conn, photos) for photos in before):
                continue  # its document stands, made without this photo
            if old:
                _dissolve(conn, old, clock())
                made -= old
                dates[space, person] = [entry for entry in dates[space, person] if entry[1] not in old]
            sent = {str(row["id"]): int(row["message_date"]) for row in pages if row["channel"] == "vault"}
            for chunk in chunks:
                cursor = conn.execute(
                    "INSERT INTO import_group(space_id, person_id, state, queued_at) VALUES (?, ?, 'queued', ?)",
                    (space, person, clock()),
                )
                group_id = int(cursor.lastrowid or 0)
                conn.executemany(
                    "INSERT INTO import_group_page(group_id, position, evidence_id) VALUES (?, ?, ?)",
                    [(group_id, n, record) for n, record in enumerate(chunk, 1)],
                )
                made.add(group_id)
                for record in sent.keys() & set(chunk):
                    insort(dates[space, person], (sent[record], group_id))
    return len(made)


def _photos(conn: sqlite3.Connection, where: str, params: Sequence[object] = ()) -> list[sqlite3.Row]:
    """The imported pages a draft takes: photos, and files of an image type its renderer draws, in the order sent."""
    rows = conn.execute(
        "SELECT e.*, e.authenticated_subject AS person FROM evidence e "
        f"WHERE e.message_date IS NOT NULL AND e.state IN ({_marks(USABLE)}) AND {where} "
        # within a second, the order of the old Klepa's messages: names sort "page 10" before "page 2"
        "ORDER BY e.space_id, e.authenticated_subject, e.message_date, "
        "(SELECT MIN(a.message_id) FROM arrival a WHERE a.evidence_id = e.id), e.original_name, e.id",
        (*USABLE, *params),
    ).fetchall()
    return [row for row in rows if _image(row)]


def _runs(rows: list[sqlite3.Row]) -> list[list[sqlite3.Row]]:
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
    return runs


def _grouped_dates(conn: sqlite3.Connection) -> defaultdict[tuple[str, str], list[tuple[int, int]]]:
    """When each grouped photo was sent, and its group, in order, by the space it is in and its group's person: read
    once, for an archive has thousands of photos, and each run asks for its neighbours. A chat's record a photo was
    merged into has its own date, which says nothing of the group."""
    dates: defaultdict[tuple[str, str], list[tuple[int, int]]] = defaultdict(list)
    for row in conn.execute(
        "SELECT e.space_id, g.person_id, e.message_date, p.group_id FROM import_group_page p "
        "JOIN import_group g ON g.id = p.group_id JOIN evidence e ON e.id = p.evidence_id "
        "WHERE e.channel = 'vault' AND e.message_date IS NOT NULL ORDER BY e.message_date, p.group_id"
    ):
        dates[str(row[0]), str(row[1])].append((int(row[2]), int(row[3])))
    return dates


def _groups_near(dates: list[tuple[int, int]], pages: list[sqlite3.Row]) -> set[int]:
    """The groups with a photo sent within GROUP_SECONDS of one of these (a later import)."""
    near: set[int] = set()
    for sent in {int(row["message_date"]) for row in pages if row["channel"] == "vault"}:
        start = bisect_left(dates, (sent - GROUP_SECONDS, 0))
        near |= {group_id for _, group_id in dates[start : bisect_left(dates, (sent + GROUP_SECONDS + 1, 0))]}
    return near


def _in_order(conn: sqlite3.Connection, pages: list[sqlite3.Row], groups: Collection[int]) -> list[sqlite3.Row]:
    """The pages in the order sent; a chat's record a photo was merged into stays after the page it followed."""
    sent = {str(row["id"]): int(row["message_date"]) for row in pages if row["channel"] == "vault"}
    place = {record: (at, 0) for record, at in sent.items()}
    for group_id in groups:
        held = records(conn, group_id)
        at = next((sent[record] - 1 for record in held if record in sent), 0)
        for n, record in enumerate(held, 1):
            if record in sent:
                at = sent[record]
            else:
                place[record] = (at, n)
    return sorted(pages, key=lambda row: place[str(row["id"])])


def _made_document(conn: sqlite3.Connection, photos: list[str]) -> bool:
    """A document was made of a group's photos: its draft stands, or, after a restore, its PDF alone."""
    draft = conn.execute(
        "SELECT 1 FROM draft_page p JOIN draft d ON d.id = p.draft_id AND d.revision = p.revision "
        f"WHERE d.imported = 1 AND d.state NOT IN ('failed', 'declined') AND p.evidence_id IN ({_marks(photos)})",
        photos,
    ).fetchone()
    if draft is not None:
        return True
    made = conn.execute(
        f"SELECT derived_from FROM evidence WHERE channel = 'core' AND state IN ({_marks(USABLE)}) "
        "AND derived_from IS NOT NULL",
        USABLE,
    )
    return any(_made_of(row[0], photos) for row in made)


def _made_of(derived_from: str | None, photos: Collection[str]) -> bool:
    """The derived record is a document of these photos: two of them at least, and nothing else."""
    sources = set(json.loads(derived_from or "[]"))
    return len(sources) >= MIN_PAGES and sources <= set(photos)


def _dissolve(conn: sqlite3.Connection, groups: Collection[int], now: float) -> None:
    ids = tuple(groups)
    conn.execute(  # a turn a stop cut off: no reader looks for it any more
        "UPDATE host_message SET answered_at = ? WHERE answered_at IS NULL AND id IN "
        f"(SELECT host_message_id FROM import_group WHERE id IN ({_marks(ids)}))",
        (now, *ids),
    )
    conn.execute(f"DELETE FROM import_group_page WHERE group_id IN ({_marks(ids)})", ids)
    conn.execute(f"DELETE FROM import_group WHERE id IN ({_marks(ids)})", ids)


def end_made(conn: sqlite3.Connection, recreated: Collection[str], now: float) -> None:
    """#421, after a restore: a group the snapshot had still to arrange, whose document was made after it and came back
    from its card, is done: its turn would make the same PDF again."""
    documents = [
        row["derived_from"]
        for row in conn.execute("SELECT id, derived_from FROM evidence WHERE channel = 'core'")
        if row["id"] in recreated
    ]
    for row in conn.execute("SELECT id FROM import_group WHERE state IN ('queued', 'running')").fetchall():
        photos = records(conn, int(row["id"]))
        if any(_made_of(sources, photos) for sources in documents):
            conn.execute("UPDATE import_group SET state = 'done', ended_at = ? WHERE id = ?", (now, row["id"]))


def settle_space(conn: sqlite3.Connection, group_id: int, now: float) -> bool:
    """#422: a photo may have moved to another space since it was grouped, and the turn sees one space only. The group
    stays with the photos left in its space, two at least; else it goes where most of them went. The others are out of
    it. False: no two are in one space, and the group is over."""
    spaces = {
        str(row["evidence_id"]): str(row["space_id"])
        for row in conn.execute(
            "SELECT p.evidence_id, e.space_id FROM import_group_page p JOIN evidence e ON e.id = p.evidence_id "
            "WHERE p.group_id = ?",
            (group_id,),
        )
    }
    space = str(conn.execute("SELECT space_id FROM import_group WHERE id = ?", (group_id,)).fetchone()[0])
    held = Counter(spaces.values())
    if held and held[space] < MIN_PAGES:  # with no page at all (each merged into another group's) it is over
        space = max(held, key=lambda name: (held[name], name))
    left = [record for record, now_in in spaces.items() if now_in == space]
    with transaction(conn):
        if len(left) < MIN_PAGES:
            conn.execute(
                "UPDATE import_group SET state = 'cancelled', ended_at = ?, error = 'its photos moved to other spaces' "
                "WHERE id = ?",
                (now, group_id),
            )
            return False
        conn.execute("UPDATE import_group SET space_id = ? WHERE id = ?", (space, group_id))
        conn.executemany(
            "DELETE FROM import_group_page WHERE evidence_id = ?",
            [(record,) for record in spaces if record not in left],
        )
    return True


def _marks(items: Collection[object]) -> str:
    return ", ".join("?" * len(items))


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
