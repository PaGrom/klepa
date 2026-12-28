"""One document, many arrivals (#62): twins in one space are merged into the earliest record.

A space keeps one record per content. A sending of a file the space already holds is an arrival of that record
(`arrival`), and twins stored before that rule, or while an album was open, are merged here: the earliest record is
kept, the best reading moves to it, every reference points at it, and the others' files are named in
`merged_record` for the cleanup, which removes them only when the kept file has the same bytes. Core's own records
(`channel = 'core'`) are never merged, and nothing is ever merged across spaces.
"""

from __future__ import annotations

import asyncio
import errno
import json
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .documents import DocumentsFolder, DocumentsTimeout
from .durable import sha256_of
from .events import EventLog
from .search import index_names, index_pages

LIVE = ("stored", "processing", "processed", "failed")
# a person's originals: sent to Klepa, kept by the old Klepa (stage 3c), or kept out of their mail (#986)
ORIGINALS = ("telegram", "vault", "mail")
IN_ORIGINALS = "(" + ", ".join(repr(channel) for channel in ORIGINALS) + ")"
_STATE_RANK = {"processed": 3, "processing": 2, "stored": 1, "failed": 0}
_REFERENCES = (
    ("arrival", "evidence_id"),
    ("host_message_item", "evidence_id"),
    ("draft_page", "evidence_id"),
    ("document_version", "evidence_id"),
    ("fact", "source_evidence_id"),
    ("keeping_said", "evidence_id"),  # #1104: what somebody keeps to themselves out of it
    ("extraction", "evidence_id"),
    ("filing", "evidence_id"),  # bills PR 2a (#593.1): a document's filing, and the period its receipt closed
    ("item_done", "evidence"),
)
_DERIVED = ("reading", "evidence_text", "scan_page", "job")


def _drop_filings(conn: sqlite3.Connection, extractions: str, params: tuple[str, str]) -> None:
    """A twin extraction's filing goes with it, and what it left (#593.1): the kept record's own was filed the same."""
    for table, column in (("filing_effect", "filing_id"), ("payment_question", "filing_id")):
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone():
            conn.execute(f"DELETE FROM {table} WHERE {column} IN ({extractions})", params)
    conn.execute(f"DELETE FROM filing WHERE extraction_id IN ({extractions})", params)


def resolve(conn: sqlite3.Connection, record_id: str) -> str:
    """The record an id stands for now: a merged id leads to the record it was merged into."""
    seen = {record_id}
    while True:
        row = conn.execute("SELECT into_id FROM merged_record WHERE old_id = ?", (record_id,)).fetchone()
        if row is None or row[0] in seen:
            return record_id
        record_id = str(row[0])
        seen.add(record_id)


def merge_all(conn: sqlite3.Connection) -> int:
    """Merge every group of live telegram originals with one space and content; how many records went."""
    groups = conn.execute(
        f"SELECT space_id, sha256 FROM evidence WHERE channel IN {IN_ORIGINALS} AND state IN ({_marks(LIVE)}) "
        "GROUP BY space_id, sha256 HAVING COUNT(*) > 1",
        LIVE,
    ).fetchall()
    merged = 0
    for group in groups:
        records = [
            str(row[0])
            for row in conn.execute(
                f"SELECT id FROM evidence WHERE channel IN {IN_ORIGINALS} AND state IN ({_marks(LIVE)}) "
                "AND space_id = ? AND sha256 = ?",
                (*LIVE, group["space_id"], group["sha256"]),
            )
        ]
        merge_records(conn, records)
        merged += len(records) - 1
    return merged


def merge_records(conn: sqlite3.Connection, records: Sequence[str], *, same_picture: bool = False) -> str | None:
    """Merge twins (one space, one content) into the earliest; the kept id. In the caller's transaction. With
    `same_picture` the twins are photos of one picture the caller compared, whose bytes differ (the owner,
    2026-12-07)."""
    rows = conn.execute(
        f"SELECT *, rowid AS position, (SELECT COUNT(*) FROM evidence_text t WHERE t.evidence_id = e.id) AS pages "
        f"FROM evidence e WHERE id IN ({_marks(records)}) AND channel IN {IN_ORIGINALS}",
        tuple(records),
    ).fetchall()
    if not rows:
        return None
    if len({(row["space_id"], None if same_picture else row["sha256"]) for row in rows}) != 1:
        raise ValueError("only twins of one space are merged")
    kept = min(rows, key=lambda row: (row["received_at"], row["position"]))
    best = max(rows, key=lambda row: (row["pages"], _STATE_RANK.get(row["state"], -1)))
    keep = str(kept["id"])
    if best["pages"] > kept["pages"] or _STATE_RANK.get(best["state"], -1) > _STATE_RANK.get(kept["state"], -1):
        _take_reading(conn, keep, str(best["id"]), str(best["state"]))
    tags = set(json.loads(kept["tags"] or "[]"))
    for row in rows:
        if row["id"] == keep:
            continue
        old = str(row["id"])
        tags |= set(json.loads(row["tags"] or "[]"))
        _point_at(conn, old, keep)
        for table in _DERIVED:
            conn.execute(f"DELETE FROM {table} WHERE evidence_id = ?", (old,))
        if row["channel"] == "mail":
            conn.execute("DELETE FROM mail_paper WHERE evidence_id = ?", (old,))
        conn.execute("DELETE FROM evidence_fts WHERE evidence_id = ?", (old,))
        conn.execute(
            "INSERT INTO merged_record(old_id, into_id, incoming_path, documents_path, sha256) VALUES (?, ?, ?, ?, ?)",
            (old, keep, row["incoming_path"], row["documents_path"], row["sha256"]),
        )
        if same_picture and row["sha256"] != kept["sha256"]:  # schema 27 on: older migrations merge the same bytes
            conn.execute("UPDATE merged_record SET kept_sha256 = ? WHERE old_id = ?", (kept["sha256"], old))
        conn.execute("DELETE FROM evidence WHERE id = ?", (old,))
    conn.execute("UPDATE evidence SET tags = ? WHERE id = ?", (json.dumps(sorted(tags)), keep))
    _from_the_chat(conn, kept, rows)
    reindex(conn, keep)
    return keep


def _from_the_chat(conn: sqlite3.Connection, kept: sqlite3.Row, rows: Sequence[sqlite3.Row]) -> None:
    """#986: a paper of a mail that was sent in the chat too is one they sent, with the place of that sending: the copy
    asks the journal by its update."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'mail_paper'").fetchone() is None:
        return  # an older migration merges
    sent = min((row for row in rows if row["channel"] == "telegram"), key=lambda row: row["received_at"], default=None)
    if kept["channel"] != "mail" or sent is None:
        return
    place = ("channel", "chat_id", "message_id", "update_id", "message_date")
    conn.execute(
        f"UPDATE evidence SET {', '.join(f'{name} = ?' for name in place)} WHERE id = ?",
        (*(sent[name] for name in place), kept["id"]),
    )
    conn.execute("DELETE FROM mail_paper WHERE evidence_id = ?", (kept["id"],))


def reindex(conn: sqlite3.Connection, record_id: str) -> None:
    """The record's index rows anew: its name, every arrival's caption, and its pages."""
    row = conn.execute("SELECT * FROM evidence WHERE id = ?", (record_id,)).fetchone()
    # the name a person gave it (part c of #137); a migration before schema 19 has no such column yet
    label = row["label"] if "label" in row.keys() else None  # noqa: SIM118 (a Row is no dict)
    captions = [str(label)] if label else []
    if row["caption"]:
        captions.append(str(row["caption"]))
    for arrival in conn.execute(
        "SELECT caption FROM arrival WHERE evidence_id = ? AND caption IS NOT NULL ORDER BY received_at", (record_id,)
    ):
        if arrival[0] not in captions:
            captions.append(str(arrival[0]))
    pages: list[str] = []
    for page in conn.execute("SELECT page, text FROM evidence_text WHERE evidence_id = ? ORDER BY page", (record_id,)):
        pages += [""] * (int(page["page"]) - 1 - len(pages))
        pages.append(str(page["text"]))
    conn.execute("DELETE FROM evidence_fts WHERE evidence_id = ?", (record_id,))
    index_names(conn, record_id, row["original_name"], "\n".join(captions) or None)
    index_pages(conn, record_id, pages)


class CopyChanged(Exception):
    """The twin's documents copy is no longer the bytes Core wrote: the owner's, and kept."""


async def clean_merged(
    conn: sqlite3.Connection,
    incoming_dir: Path,
    documents: DocumentsFolder,
    events: EventLog,
    memo: dict[str, Any] | None = None,
) -> int:
    """Remove the files of merged twins; how many rows were cleaned. A twin's files go only when the record it went
    into still has the same bytes (for a photo of the same picture, the bytes it had when merged), its documents copy
    only once that record's own copy is made and only when the
    twin's copy is still the bytes Core wrote. A file already gone counts as removed, so a run cut short is finished
    by the next. The documents folder is reached only through its guard. `memo`, kept by the caller across passes,
    keeps a pass every few seconds from rereading kept files and from logging the same counts again."""
    memo = {} if memo is None else memo
    verified: set[str] = memo.setdefault("verified", set())
    rows = conn.execute("SELECT * FROM merged_record WHERE cleaned = 0").fetchall()
    if not rows:
        return 0
    folder: bool | None = None
    cleaned = kept_back = 0
    for row in rows:
        kept = conn.execute(
            "SELECT incoming_path, sha256, copy_state FROM evidence WHERE id = ?",
            (resolve(conn, str(row["into_id"])),),
        ).fetchone()
        expected = str(row["kept_sha256"] or row["sha256"])  # a photo of the same picture: the kept one's own bytes
        if kept is None or kept["sha256"] != expected:
            kept_back += 1
            continue
        if row["documents_path"]:
            if kept["copy_state"] != "copied":  # the twin's copy may be the folder's only one until then
                kept_back += 1
                continue
            if folder is None:
                try:
                    folder = await documents.call(documents.root.is_dir)
                except DocumentsTimeout:
                    folder = False
            if not folder:  # not mounted or hanging: a later pass goes on, with nothing reread
                kept_back += 1
                continue
        if row["old_id"] not in verified:
            if not await asyncio.to_thread(_holds, incoming_dir, kept["incoming_path"], expected):
                kept_back += 1
                continue
            verified.add(str(row["old_id"]))
        try:
            if row["documents_path"]:
                await documents.call(
                    remove_copy, documents.root, str(row["documents_path"]), str(row["old_id"]), str(row["sha256"])
                )
            if row["incoming_path"]:
                (incoming_dir / row["incoming_path"]).unlink(missing_ok=True)
        except (OSError, DocumentsTimeout, CopyChanged):
            kept_back += 1
            continue
        conn.execute("UPDATE merged_record SET cleaned = 1 WHERE old_id = ?", (row["old_id"],))
        cleaned += 1
    if (cleaned or kept_back) and memo.get("last") != (cleaned, kept_back):
        memo["last"] = (cleaned, kept_back)
        events.log("merged_cleaned", {"cleaned": cleaned, "kept_back": kept_back})
    return cleaned


def remove_copy(root: Path, documents_path: str, old_id: str, sha256: str) -> None:
    """In the documents folder, through its guard: a record's copy and its card, if the copy is still Core's bytes."""
    if not root.is_dir():  # never touch a root that is not there: it may live on a volume not mounted yet
        raise FileNotFoundError(errno.ENOENT, "documents folder is missing")
    copy = root / documents_path
    try:
        if sha256_of(copy) != sha256:
            raise CopyChanged(old_id)
    except FileNotFoundError:
        pass
    copy.unlink(missing_ok=True)
    copy.with_name(f"{old_id}.card.json").unlink(missing_ok=True)


def _holds(incoming_dir: Path, path: str | None, sha256: str) -> bool:
    """The kept record's file is there with the merged twin's bytes."""
    if not path:
        return False
    try:
        return sha256_of(incoming_dir / path) == sha256
    except OSError:
        return False


def _take_reading(conn: sqlite3.Connection, keep: str, best: str, state: str) -> None:
    """The best reading of the group, its job and pages, becomes the kept record's."""
    for table in _DERIVED:
        conn.execute(f"DELETE FROM {table} WHERE evidence_id = ?", (keep,))
        conn.execute(f"UPDATE {table} SET evidence_id = ? WHERE evidence_id = ?", (keep, best))
    conn.execute("UPDATE evidence SET state = ? WHERE id = ?", (state, keep))


def _point_at(conn: sqlite3.Connection, old: str, keep: str) -> None:
    for table, column in _REFERENCES:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone() is None:
            continue  # schema 12 merges before schema 13 adds the extractions
        if table == "extraction":  # one row per record and text: the kept record's own wins (the final review's C1)
            twins = (
                "SELECT id FROM extraction WHERE evidence_id = ? "
                "AND text_hash IN (SELECT text_hash FROM extraction WHERE evidence_id = ?)"
            )
            conn.execute(f"DELETE FROM extraction_fact WHERE extraction_id IN ({twins})", (old, keep))
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'filing'").fetchone():
                _drop_filings(conn, twins, (old, keep))
            conn.execute(f"DELETE FROM extraction WHERE id IN ({twins})", (old, keep))
        conn.execute(f"UPDATE {table} SET {column} = ? WHERE {column} = ?", (keep, old))
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'import_group_page'").fetchone():
        # #412: a photo is in one group at most: the kept record takes the page unless it is in a group already
        conn.execute("UPDATE OR IGNORE import_group_page SET evidence_id = ? WHERE evidence_id = ?", (keep, old))
        conn.execute("DELETE FROM import_group_page WHERE evidence_id = ?", (old,))
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'matter_record'").fetchone():
        # #261: a record is in a matter once: the kept one takes the twin's place unless it is in that matter already
        conn.execute("UPDATE OR IGNORE matter_record SET evidence_id = ? WHERE evidence_id = ?", (keep, old))
        conn.execute("DELETE FROM matter_record WHERE evidence_id = ?", (old,))
    conn.execute("UPDATE OR IGNORE host_picture_record SET evidence_id = ? WHERE evidence_id = ?", (keep, old))
    conn.execute("DELETE FROM host_picture_record WHERE evidence_id = ?", (old,))
    conn.execute("UPDATE disclosure_log SET item = ? WHERE kind = 'record' AND item = ?", (keep, old))
    for row in conn.execute(
        "SELECT id, derived_from FROM evidence WHERE derived_from LIKE ?", (f'%"{old}"%',)
    ).fetchall():
        sources = [keep if source == old else source for source in json.loads(row["derived_from"])]
        conn.execute("UPDATE evidence SET derived_from = ? WHERE id = ?", (json.dumps(sources), row["id"]))
    # #470: the same pages asked of the kept record are the cut made of the twin, unless it has its own already
    conn.execute(
        "UPDATE OR IGNORE evidence SET ingest_key = ? || substr(ingest_key, ?) "
        "WHERE channel = 'core' AND substr(ingest_key, 1, ?) = ?",
        (f"cut:{keep}:", len(f"cut:{old}:") + 1, len(f"cut:{old}:"), f"cut:{old}:"),
    )


def _marks(items: Sequence[object]) -> str:
    return ",".join("?" * len(items))
