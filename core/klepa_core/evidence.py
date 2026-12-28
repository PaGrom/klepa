"""Evidence store (docs/architecture.md: Storage): originals are written once and never changed.

Order of writes: the file lands in incoming/ first (a temporary file with F_FULLFSYNC, then a rename that
never replaces), then its row in core.db, then a verified copy and a signed card in the documents folder.
A row never points to a missing file, and a retry after a crash reuses the file under its stable id.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import hashlib
import hmac
import json
import mimetypes
import sqlite3
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from . import cards, keeping, merge, papers
from .db import transaction
from .documents import DocumentsFolder
from .durable import copy_new_atomically, make_dirs_durably, sha256_of, write_new_atomically
from .events import EventLog, utc_now_iso
from .looks import same_picture
from .names import disk_name
from .privacy import PrivacyJournal
from .search import index_names, index_pages


class DerivedRefused(Exception):
    """A record Core would make from others that are no longer the person's to use (stage 2c-2)."""


@dataclass(frozen=True)
class IncomingFile:
    update_id: int
    chat_id: int
    message_id: int
    message_date: int
    person_id: str
    space_id: str
    kind: str
    original_name: str | None
    mime: str | None
    data: bytes
    file_id: str | None
    file_unique_id: str | None
    media_group_id: str | None
    caption: str | None
    tags: tuple[str, ...] = ()
    source: Path | None = None  # a big file on an own Bot API server's disk, copied in chunks; `data` is empty then


class CopyConflict(Exception):
    """The documents folder already holds different content under our name."""


PICTURE_DAYS = 30  # how far back a photo sent again is looked for (the owner, 2026-12-07)
PICTURE_SIZE_GAP = 0.25  # a recompression's bytes stay within a quarter of the first's

_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "audio/ogg": ".ogg",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "application/pdf": ".pdf",
}


def fallback_name(kind: str, mime: str | None) -> str:
    """Telegram gives photos, voice and video notes no name: call them by kind, with an extension."""
    extension = _EXTENSIONS.get(mime or "") or (mimetypes.guess_extension(mime) if mime else None) or ""
    return kind + extension


def ingest_key(chat_id: int, message_id: int) -> str:
    return f"telegram:{chat_id}:{message_id}"


class EvidenceStore:
    def __init__(
        self,
        conn: sqlite3.Connection,
        incoming_dir: Path,
        documents_dir: Path,
        signing_key: bytes,
        timezone: str,
        events: EventLog,
        *,
        documents: DocumentsFolder | None = None,
    ) -> None:
        self.conn = conn
        self.incoming_dir = incoming_dir
        self.documents_dir = documents_dir
        self.key = signing_key
        self.tz = ZoneInfo(timezone)
        self.events = events
        self._deferred: dict[str, int | None] = {}
        self._merge_memo: dict[str, Any] = {}  # #62: the cleanup's memory across copy-loop passes
        self.documents = documents or DocumentsFolder(documents_dir)
        self.last_copy_error: tuple[str, int | None] | None = None  # the documents folder's, in the last pass

    def month(self, unix_seconds: int) -> str:
        return datetime.fromtimestamp(unix_seconds, self.tz).strftime("%Y/%m")

    def evidence_id_for(self, key: str) -> str:
        """Stable per message and installation, so a retry after a crash finds the file it already wrote."""
        mac = hmac.new(self.key, b"evidence-id\x00" + key.encode("utf-8"), hashlib.sha256)
        return "ev" + mac.hexdigest()[:20]

    def by_ingest_key(self, key: str) -> sqlite3.Row | None:
        """The document a sending is an arrival of (#62)."""
        row: sqlite3.Row | None = self.conn.execute(
            "SELECT e.* FROM arrival a JOIN evidence e ON e.id = a.evidence_id WHERE a.ingest_key = ?", (key,)
        ).fetchone()
        if row is None:
            row = self.conn.execute("SELECT * FROM evidence WHERE ingest_key=?", (key,)).fetchone()
        return row

    def arrival(self, key: str) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self.conn.execute("SELECT * FROM arrival WHERE ingest_key = ?", (key,)).fetchone()
        return row

    def _known(self, f: IncomingFile, digest: str, settled: Callable[[sqlite3.Row], bool]) -> sqlite3.Row | None:
        """A settled document of the space with these bytes (#62): an open album's record may still turn personal,
        so it takes no arrival from another sending, and nothing is ever looked for in another space, but for a voice
        message the sender keeps to themselves (#1032): sent again, it makes no open copy. An album's item
        joins nothing for the same reason: its space is final only once its album is quiet, and the sweep merges it."""
        if f.media_group_id is not None:
            return None
        rows: list[sqlite3.Row] = self.conn.execute(
            f"SELECT * FROM evidence WHERE channel IN {merge.IN_ORIGINALS} "
            f"AND (space_id = ? OR (space_id = ? AND kind = 'voice' AND ? = 'voice')) AND sha256 = ? "
            f"AND state IN ({','.join('?' * len(merge.LIVE))}) ORDER BY space_id = 'shared', received_at",
            (f.space_id, f"personal:{f.person_id}", f.kind, digest, *merge.LIVE),
        ).fetchall()
        for row in rows:
            if settled(row):
                return row
        return None

    async def _same_picture(self, f: IncomingFile, settled: Callable[[sqlite3.Row], bool]) -> sqlite3.Row | None:
        """A settled photo of the same person and space from the last PICTURE_DAYS days that shows this one's picture
        (the owner, 2026-12-07): Telegram compresses each sending of a photo anew. Of a size near this one's only, so a
        photo is compared with a few. An album's photo joins nothing and is joined by nothing: its pages make a PDF."""
        if f.kind != "photo" or f.media_group_id is not None or f.source is not None:
            return None
        size = len(f.data)
        rows = [
            row
            for row in self.conn.execute(
                f"SELECT * FROM evidence WHERE channel = 'telegram' AND kind = 'photo' AND space_id = ? "
                f"AND authenticated_subject = ? AND message_date >= ? AND size BETWEEN ? AND ? "
                f"AND media_group_id IS NULL "
                f"AND state IN ({','.join('?' * len(merge.LIVE))}) ORDER BY received_at",
                (
                    f.space_id,
                    f.person_id,
                    f.message_date - PICTURE_DAYS * 86400,
                    size * (1 - PICTURE_SIZE_GAP),
                    size * (1 + PICTURE_SIZE_GAP),
                    *merge.LIVE,
                ),
            ).fetchall()
            if settled(row)
        ]
        for row in rows:
            if await asyncio.to_thread(same_picture, f.data, self.incoming_dir / str(row["incoming_path"])):
                found: sqlite3.Row = row
                return found
        return None

    def _add_arrival(self, f: IncomingFile, key: str, evidence_id: str) -> None:
        self.conn.execute(
            "INSERT INTO arrival(ingest_key, evidence_id, update_id, chat_id, message_id, message_date, received_at, "
            "authenticated_subject, caption, media_group_id, file_id, file_unique_id, tags) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                key,
                evidence_id,
                f.update_id,
                f.chat_id,
                f.message_id,
                f.message_date,
                utc_now_iso(),
                f.person_id,
                f.caption,
                f.media_group_id,
                f.file_id,
                f.file_unique_id,
                json.dumps(list(f.tags)),
            ),
        )

    async def ingest(self, f: IncomingFile, settled: Callable[[sqlite3.Row], bool] = lambda row: False) -> sqlite3.Row:
        """Store an original, or add the sending to the space's settled document with these bytes (#62).
        Idempotent: one Telegram message is stored once."""
        key = ingest_key(f.chat_id, f.message_id)
        existing = self.by_ingest_key(key)
        if existing is not None:
            return existing
        if f.source is not None:
            digest = await asyncio.to_thread(sha256_of, f.source)
            size = f.source.stat().st_size
        else:
            digest, size = hashlib.sha256(f.data).hexdigest(), len(f.data)
        kept = self._out_of_their_mail(f, digest)
        if kept is not None:
            return self._now_sent(f, key, kept)
        known = self._known(f, digest, settled)  # a read: the file of a new record is durable before its row
        if known is None:
            known = await self._same_picture(f, settled)
        if known is not None:
            with transaction(self.conn):
                self._add_arrival(f, key, known["id"])
                tags = sorted(set(json.loads(known["tags"] or "[]")) | set(f.tags))
                self.conn.execute("UPDATE evidence SET tags = ? WHERE id = ?", (json.dumps(tags), known["id"]))
                if f.caption:
                    merge.reindex(self.conn, known["id"])
        if known is not None:
            self.events.log("evidence_arrived", {"evidence_id": known["id"], "kind": f.kind})
            row = self.by_ingest_key(key)
            assert row is not None
            return row
        evidence_id = self.evidence_id_for(key)
        name = disk_name(evidence_id, f.original_name or fallback_name(f.kind, f.mime))
        month = self.month(f.message_date)
        directory = make_dirs_durably(self.incoming_dir, month)
        await asyncio.to_thread(self._write_original, directory, name, f.data, digest, f.source)
        with transaction(self.conn):
            self.conn.execute(
                """INSERT INTO evidence(id, space_id, kind, original_name, disk_name, incoming_path, mime, size,
                       sha256, received_at, message_date, channel, chat_id, message_id, update_id, file_id,
                       file_unique_id, media_group_id, authenticated_subject, ingest_key, state, copy_state,
                       caption, tags)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?, 'telegram', ?,?,?,?,?,?,?,?, 'stored', 'pending', ?, ?)""",
                (
                    evidence_id,
                    f.space_id,
                    f.kind,
                    f.original_name,
                    name,
                    f"{month}/{name}",
                    f.mime,
                    size,
                    digest,
                    utc_now_iso(),
                    f.message_date,
                    f.chat_id,
                    f.message_id,
                    f.update_id,
                    f.file_id,
                    f.file_unique_id,
                    f.media_group_id,
                    f.person_id,
                    key,
                    f.caption,
                    json.dumps(list(f.tags)),
                ),
            )
            self._add_arrival(f, key, evidence_id)
            index_names(self.conn, evidence_id, f.original_name, f.caption)
        self.events.log("evidence_stored", {"evidence_id": evidence_id, "kind": f.kind, "space_id": f.space_id})
        row = self.by_ingest_key(key)
        assert row is not None
        return row

    def _out_of_their_mail(self, f: IncomingFile, digest: str) -> sqlite3.Row | None:
        """#986: the sender's own paper of a mail with these bytes, one that waits for whose it is before one of this
        space. An album's item joins nothing, as in `_known`."""
        if f.media_group_id is not None:
            return None
        waits = papers.waiting("e.id")
        row: sqlite3.Row | None = self.conn.execute(
            "SELECT * FROM evidence e WHERE channel = 'mail' AND authenticated_subject = ? AND sha256 = ? "
            f"AND state IN ({_marks(merge.LIVE)}) AND ({waits} OR space_id = ?) ORDER BY {waits} DESC LIMIT 1",
            (f.person_id, digest, *merge.LIVE, f.space_id),
        ).fetchone()
        return row

    def _now_sent(self, f: IncomingFile, key: str, kept: sqlite3.Row) -> sqlite3.Row:
        """They sent it in the chat too: it is that paper from now on, where that sending goes. One record, read once;
        what was found in one that had its place already stays."""
        tags = sorted(set(json.loads(kept["tags"] or "[]")) | set(f.tags))
        with transaction(self.conn):
            self.conn.execute(
                "UPDATE evidence SET channel = 'telegram', space_id = ?, chat_id = ?, message_id = ?, update_id = ?, "
                "message_date = ?, received_at = ?, file_id = ?, file_unique_id = ?, caption = ?, tags = ? "
                "WHERE id = ?",
                (
                    f.space_id,
                    f.chat_id,
                    f.message_id,
                    f.update_id,
                    f.message_date,
                    utc_now_iso(),
                    f.file_id,
                    f.file_unique_id,
                    f.caption,
                    json.dumps(tags),
                    kept["id"],
                ),
            )
            self.conn.execute("DELETE FROM mail_paper WHERE evidence_id = ?", (kept["id"],))
            self._add_arrival(f, key, kept["id"])
            merge.reindex(self.conn, str(kept["id"]))
        self.events.log("evidence_arrived", {"evidence_id": kept["id"], "kind": f.kind})
        row = self.by_ingest_key(key)
        assert row is not None
        return row

    async def ingest_mail(
        self,
        key: str,
        *,
        person_id: str,
        space_id: str,
        name: str,
        mime: str,
        source: Path,
        paper: papers.Paper,
        waits: bool,
    ) -> tuple[sqlite3.Row, bool]:
        """#986: a file of a person's mail as a record, and whether it is new. `waits`: Core asks them whose it is, and
        until then it is theirs. With these bytes there already, in this space, or the family's, or waiting, it is
        that one, but for one they have for themselves and is to be the family's now."""
        digest = await asyncio.to_thread(sha256_of, source)
        key = papers.free_key(self.conn, key)
        existing = self.by_ingest_key(key) or self._has_it(person_id, digest, space_id)
        if existing is not None:
            return existing, False
        evidence_id = self.evidence_id_for(key)
        now = time.time()
        disk, month = disk_name(evidence_id, name), self.month(int(now))
        directory = make_dirs_durably(self.incoming_dir, month)
        size = source.stat().st_size
        await asyncio.to_thread(self._write_original, directory, disk, b"", digest, source)
        with transaction(self.conn):
            existing = self.by_ingest_key(key) or self._has_it(person_id, digest, space_id)  # while it was written
            if existing is None:
                self.conn.execute(
                    """INSERT INTO evidence(id, space_id, kind, original_name, disk_name, incoming_path, mime, size,
                           sha256, received_at, message_date, channel, chat_id, message_id, update_id,
                           authenticated_subject, ingest_key, state, copy_state)
                       VALUES (?,?, 'file', ?,?,?,?,?,?,?,?, 'mail', 0, 0, 0, ?,?, 'stored', 'pending')""",
                    (
                        evidence_id,
                        space_id,
                        name,
                        disk,
                        f"{month}/{disk}",
                        mime,
                        size,
                        digest,
                        utc_now_iso(),
                        int(now),
                        person_id,
                        key,
                    ),
                )
                self.conn.execute(
                    "INSERT INTO mail_paper(evidence_id, person_id, sender, shown, subject, kind, created_at, "
                    "settled_at, sum, due_on) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        evidence_id,
                        person_id,
                        paper.sender,
                        paper.shown,
                        paper.subject,
                        paper.kind,
                        now,
                        None if waits else now,
                        paper.sum,
                        paper.due_on,
                    ),
                )
                index_names(self.conn, evidence_id, name, None)
        if existing is not None:
            if existing["id"] != evidence_id:
                (directory / disk).unlink(missing_ok=True)
            return existing, False
        self.events.log("evidence_kept_from_mail", {"evidence_id": evidence_id, "waits": waits})
        row = self.by_ingest_key(key)
        assert row is not None
        return row, True

    def _has_it(self, person_id: str, digest: str, space_id: str) -> sqlite3.Row | None:
        found = papers.already(self.conn, person_id, digest)
        if found is None or found["space_id"] in ("shared", space_id) or papers.waits(self.conn, str(found["id"])):
            return found
        return None

    async def ingest_derived(
        self,
        key: str,
        *,
        space_id: str,
        person_id: str,
        chat_id: int,
        message_id: int,
        name: str,
        mime: str,
        data: bytes,
        sources: Sequence[str],
        texts: Sequence[str] | None = None,
        album_quiet: float | None = None,
        sent_at: float | None = None,
    ) -> sqlite3.Row:
        """A record Core made from others (a document from photos): stored and copied like an original, under the
        person whose originals it was made from, with its sources in order on its card and its texts searchable page
        by page. Idempotent by `key`.

        Stage 2c-2: with `album_quiet`, the space comes from the sources as they are inside the insert's transaction:
        every source must be shared or the person's own (else DerivedRefused, nothing stored); the record is the
        person's own if a source is, or while a source's album may still take a late private caption; the copy pass
        (derived_ready) makes it shared later. Without `texts` the sources' texts are read there too."""
        existing = self.by_ingest_key(key)
        if existing is not None:
            return existing
        evidence_id = self.evidence_id_for(key)
        disk = disk_name(evidence_id, name)
        now = int(time.time()) if sent_at is None else int(sent_at)  # #412: an imported document's own date
        month = self.month(now)
        directory = make_dirs_durably(self.incoming_dir, month)
        digest = hashlib.sha256(data).hexdigest()
        await asyncio.to_thread(self._write_original, directory, disk, data, digest)
        with transaction(self.conn):
            if album_quiet is not None:
                try:
                    space_id = self._derived_space(sources, person_id, album_quiet)
                except DerivedRefused:
                    (directory / disk).unlink(missing_ok=True)  # no record is ever made of it (#94 M4)
                    raise
            if texts is None:
                texts = [self._page_text(source) for source in sources]
            self.conn.execute(
                """INSERT INTO evidence(id, space_id, kind, original_name, disk_name, incoming_path, mime, size,
                       sha256, received_at, message_date, channel, chat_id, message_id, update_id,
                       authenticated_subject, ingest_key, state, copy_state, tags, derived_from)
                   VALUES (?,?, 'file', ?,?,?,?,?,?,?,?, 'core', ?,?, 0, ?,?, 'processed', 'pending', ?, ?)""",
                (
                    evidence_id,
                    space_id,
                    name,
                    disk,
                    f"{month}/{disk}",
                    mime,
                    len(data),
                    digest,
                    utc_now_iso()
                    if sent_at is None
                    else datetime.fromtimestamp(now, UTC).isoformat(timespec="milliseconds"),
                    now,
                    chat_id,
                    message_id,
                    person_id,
                    key,
                    json.dumps(["derived"]),
                    json.dumps(list(sources)),
                ),
            )
            self.conn.executemany(
                "INSERT INTO evidence_text(evidence_id, page, text, extractor, created_at) VALUES (?, ?, ?, ?, ?)",
                [(evidence_id, n, text, "core", utc_now_iso()) for n, text in enumerate(texts, 1) if text],
            )
            # Its text is there from the start, as if read: get tells its pages, and no reader ever reads it again.
            self.conn.execute(
                "INSERT INTO job(evidence_id, kind, state, pages, created_at, ended_at) "
                "VALUES (?, 'pdf', 'done', ?, ?, ?)",
                (evidence_id, len(texts), now, now),
            )
            index_names(self.conn, evidence_id, name, None)
            index_pages(self.conn, evidence_id, texts)
        self.events.log("evidence_derived", {"evidence_id": evidence_id, "sources": len(sources)})
        row = self.by_ingest_key(key)
        assert row is not None
        return row

    def record_too_large(self, f: IncomingFile, size: int | None) -> sqlite3.Row:
        """Record a file Telegram will not hand to bots (> 20 MB). No bytes are stored."""
        key = ingest_key(f.chat_id, f.message_id)
        existing = self.by_ingest_key(key)
        if existing is not None:
            return existing
        evidence_id = self.evidence_id_for(key)
        with transaction(self.conn):
            self.conn.execute(
                """INSERT INTO evidence(id, space_id, kind, original_name, mime, size, received_at, message_date,
                       channel, chat_id, message_id, update_id, file_id, file_unique_id, media_group_id,
                       authenticated_subject, ingest_key, state, copy_state, caption)
                   VALUES (?,?,?,?,?,?,?,?, 'telegram', ?,?,?,?,?,?,?,?, 'too_large', 'none', ?)""",
                (
                    evidence_id,
                    f.space_id,
                    f.kind,
                    f.original_name,
                    f.mime,
                    size,
                    utc_now_iso(),
                    f.message_date,
                    f.chat_id,
                    f.message_id,
                    f.update_id,
                    f.file_id,
                    f.file_unique_id,
                    f.media_group_id,
                    f.person_id,
                    key,
                    f.caption,
                ),
            )
            self._add_arrival(f, key, evidence_id)
            index_names(self.conn, evidence_id, f.original_name, f.caption)
        self.events.log("evidence_too_large", {"evidence_id": evidence_id, "size": size})
        row = self.by_ingest_key(key)
        assert row is not None
        return row

    def album_spaces(self, chat_id: int, media_group_id: str) -> set[str]:
        rows = self.conn.execute(
            "SELECT DISTINCT e.space_id FROM arrival a JOIN evidence e ON e.id = a.evidence_id "
            "WHERE a.chat_id=? AND a.media_group_id=?",  # an item merged into a twin (#62) too
            (chat_id, media_group_id),
        )
        return {row["space_id"] for row in rows}

    def albums_sent(self, chat_id: int, since: int, until: int) -> list[str]:
        """The albums with an item sent in that time, one merged into a twin (#62) too."""
        rows = self.conn.execute(
            "SELECT DISTINCT media_group_id FROM arrival WHERE chat_id=? AND media_group_id IS NOT NULL "
            "AND message_date BETWEEN ? AND ? ORDER BY media_group_id",
            (chat_id, since, until),
        )
        return [str(row[0]) for row in rows]

    def albums_left_shared(self, chat_id: int, albums: Sequence[str]) -> int:
        """How many files of these albums the family sees, with the records Core made from them."""
        left = {
            row["id"]
            for album in albums
            for row in self.conn.execute(
                "SELECT e.id FROM arrival a JOIN evidence e ON e.id = a.evidence_id WHERE a.chat_id=? "
                "AND a.media_group_id=? AND e.space_id='shared' AND e.state<>'too_large'",
                (chat_id, album),
            )
        }
        for album in albums:
            left |= {row["id"] for row in self._made_from_album(chat_id, album) if row["space_id"] == "shared"}
        return len(left)

    def move_album(self, chat_id: int, media_group_id: str, space_id: str) -> int:
        """Put the album's items that are not copied yet into one space, and the records Core made from any of them
        with them: a document with a personal page is personal."""
        moved = self.conn.execute(
            "UPDATE evidence SET space_id=? WHERE chat_id=? AND media_group_id=? AND space_id<>? "
            "AND copy_state<>'copied'",
            (space_id, chat_id, media_group_id, space_id),
        ).rowcount
        for row in self._made_from_album(chat_id, media_group_id):
            if row["space_id"] != space_id and row["copy_state"] != "copied":
                self.conn.execute("UPDATE evidence SET space_id=? WHERE id=?", (space_id, row["id"]))
                moved += 1
        return moved

    def _made_from_album(self, chat_id: int, media_group_id: str) -> list[sqlite3.Row]:
        items = {
            row[0]
            for row in self.conn.execute(
                "SELECT id FROM evidence WHERE chat_id=? AND media_group_id=?", (chat_id, media_group_id)
            )
        }
        made = self.conn.execute(
            "SELECT id, space_id, copy_state, derived_from FROM evidence WHERE chat_id=? AND channel='core'",
            (chat_id,),
        ).fetchall()
        return [row for row in made if items & set(json.loads(row["derived_from"] or "[]"))]

    def _page_text(self, evidence_id: str) -> str:
        row = self.conn.execute(
            "SELECT text FROM evidence_text WHERE evidence_id = ? AND page = 1", (evidence_id,)
        ).fetchone()
        return "" if row is None else str(row["text"])

    def _album_open(self, chat_id: int, media_group_id: str | None, quiet: float, now: float) -> bool:
        if media_group_id is None:
            return False
        last = self.album_last_received(chat_id, media_group_id)
        return last is not None and now - last < quiet

    def _derived_space(self, sources: Sequence[str], person_id: str, quiet: float) -> str:
        own = f"personal:{person_id}"
        rows = self.conn.execute(
            f"SELECT id, space_id, chat_id, media_group_id FROM evidence WHERE id IN ({','.join('?' * len(sources))})",
            list(sources),
        ).fetchall()
        if len(rows) != len(set(sources)) or any(row["space_id"] not in ("shared", own) for row in rows):
            raise DerivedRefused("a page is no longer the person's to use")
        now = time.time()
        private = any(row["space_id"] == own for row in rows) or any(
            self._album_open(int(row["chat_id"]), row["media_group_id"], quiet, now) for row in rows
        )
        return own if private else "shared"

    def derived_ready(self, row: sqlite3.Row, quiet: float, *, now: float | None = None) -> bool:
        """A record Core made from others may be copied once no source's album may still take a late private caption
        (#15); it is then the space of its sources: shared when all are, else its person's own (stage 2c-2)."""
        now = time.time() if now is None else now
        sources = json.loads(row["derived_from"] or "[]")
        found = self.conn.execute(
            f"SELECT space_id, chat_id, media_group_id FROM evidence WHERE id IN ({','.join('?' * len(sources))})",
            list(sources),
        ).fetchall()
        if any(self._album_open(int(source["chat_id"]), source["media_group_id"], quiet, now) for source in found):
            return False
        if row["space_id"] != "shared" and found and all(source["space_id"] == "shared" for source in found):
            with transaction(self.conn):
                self.conn.execute(
                    "UPDATE evidence SET space_id = 'shared' WHERE id = ? AND space_id = ?",
                    (row["id"], row["space_id"]),
                )
        return True

    def album_last_received(self, chat_id: int, media_group_id: str) -> float | None:
        """Unix time at which the latest stored item of an album arrived."""
        row = self.conn.execute(
            "SELECT MAX(received_at) AS last FROM evidence WHERE chat_id=? AND media_group_id=?",
            (chat_id, media_group_id),
        ).fetchone()
        return None if row["last"] is None else datetime.fromisoformat(row["last"]).timestamp()

    def album_copied_count(self, chat_id: int, media_group_id: str) -> int:
        """The album's items in the documents folder, and the records Core made from them that are there too."""
        row = self.conn.execute(
            "SELECT COUNT(*) FROM evidence WHERE chat_id=? AND media_group_id=? AND copy_state='copied'",
            (chat_id, media_group_id),
        ).fetchone()
        made = self._made_from_album(chat_id, media_group_id)
        return int(row[0]) + sum(1 for row in made if row["copy_state"] == "copied")

    def merge_settled(self, ready: Callable[[sqlite3.Row], bool]) -> int:
        """Merge twins of one space once each is settled and none is being read (#62): an album's item, or a file
        sent while its twin's album was open. How many records went."""
        merged = 0
        groups = self.conn.execute(
            f"SELECT space_id, sha256 FROM evidence WHERE channel IN {merge.IN_ORIGINALS} "
            f"AND state IN ({_marks(merge.LIVE)}) "
            "GROUP BY space_id, sha256 HAVING COUNT(*) > 1",
            merge.LIVE,
        ).fetchall()
        for group in groups:
            rows = self.conn.execute(
                f"SELECT * FROM evidence e WHERE channel IN {merge.IN_ORIGINALS} AND state IN ({_marks(merge.LIVE)}) "
                "AND space_id = ? AND sha256 = ? AND NOT EXISTS (SELECT 1 FROM job j WHERE j.evidence_id = e.id "
                "AND j.state IN ('queued', 'running')) AND NOT EXISTS (SELECT 1 FROM reading r "
                "WHERE r.evidence_id = e.id AND r.state IN ('queued', 'running')) "
                "AND NOT EXISTS (SELECT 1 FROM extraction x WHERE x.evidence_id = e.id AND x.state = 'running')",
                (*merge.LIVE, group["space_id"], group["sha256"]),
            ).fetchall()
            twins = [str(row["id"]) for row in rows if ready(row)]
            if len(twins) > 1:
                with transaction(self.conn):
                    merge.merge_records(self.conn, twins)
                    keeping.journalled(self.conn, PrivacyJournal(self.conn, self.key))  # #1120: of which paper now
                merged += len(twins) - 1
        if merged:
            self.events.log("twins_merged", {"count": merged})
        return merged

    async def clean_merged(self) -> int:
        """The files of twins merged into another record leave the disk (#62), through the folder's guard."""
        return await merge.clean_merged(self.conn, self.incoming_dir, self.documents, self.events, self._merge_memo)

    async def copy_pending(self, ready: Callable[[sqlite3.Row], bool] | None = None) -> int:
        self.last_copy_error = None
        rows = self.conn.execute("SELECT * FROM evidence WHERE copy_state='pending' ORDER BY received_at").fetchall()
        copied = 0
        for row in rows:
            # `ready` holds back what a batch may still change, and a record Core made from others until its sources'
            # albums are quiet (stage 2c-2: its PDF no longer waits for that); it may change the record's space.
            if ready is not None and not ready(row):
                continue
            row = self.conn.execute("SELECT * FROM evidence WHERE id = ?", (row["id"],)).fetchone()
            if await self.copy_one(row):
                copied += 1
            elif self.last_copy_error is not None and self.last_copy_error[1] != errno.EEXIST:
                break  # the folder itself failed: the rest would fail the same way (stage 1b's deferred minor)
        return copied

    async def copy_one(self, row: sqlite3.Row) -> bool:
        """Copy one original and its signed card into the documents folder, verified by re-reading.

        Where the copy goes is noted before it is written: a private word may come meanwhile, and the folder may hang
        or Core stop before the copy is heard of (#700). A copy noted in another space's folder is taken back first."""
        folder = self.conn.execute("SELECT folder FROM space WHERE space_id=?", (row["space_id"],)).fetchone()["folder"]
        month = row["incoming_path"].rsplit("/", 1)[0]
        relative = Path(folder) / month / row["disk_name"]
        card = cards.card_for(self.conn, row)
        try:
            source = self.incoming_dir / row["incoming_path"]
            gone = row["state"] == "expired"  # the audio of a voice message is kept for some days, its card for good
            if not gone and await asyncio.to_thread(sha256_of, source) != row["sha256"]:
                raise CopyConflict("incoming checksum mismatch")
            try:
                if gone:
                    await self.documents.call(self._move_card, row["documents_path"], relative, card, row["sha256"])
                elif row["documents_path"] not in (None, str(relative)):
                    await self.documents.call(self._take_back, str(row["documents_path"]), row["id"], row["sha256"])
                self.conn.execute("UPDATE evidence SET documents_path=? WHERE id=?", (str(relative), row["id"]))
                if not gone:
                    await self.documents.call(self._write_copy, relative.parent, row["disk_name"], source, card)
            except OSError as exc:
                self.last_copy_error = (type(exc).__name__, exc.errno)
                raise
        except CopyConflict as exc:
            self._set_copy_state(row["id"], "failed")
            self.events.log("documents_copy_conflict", {"evidence_id": row["id"], "reason": str(exc)})
            return False
        except OSError as exc:
            if self._deferred.get(row["id"], -1) != exc.errno:
                self._deferred[row["id"]] = exc.errno
                self.events.log("documents_copy_deferred", {"evidence_id": row["id"], "errno": exc.errno})
            return False
        self._deferred.pop(row["id"], None)
        now = self.conn.execute("SELECT * FROM evidence WHERE id=?", (row["id"],)).fetchone()
        if now is not None and now["space_id"] != row["space_id"]:
            self.events.log("documents_copy_moved", {"evidence_id": row["id"]})
            return await self.copy_one(now)
        self._set_copy_state(row["id"], "copied")
        return True

    def retry_failed_copies(self) -> int:
        """Copies that conflicted are tried again after a restart, once the owner has cleared the conflict."""
        count = self.conn.execute("UPDATE evidence SET copy_state='pending' WHERE copy_state='failed'").rowcount
        if count:
            self.events.log("copy_retry_after_restart", {"count": count})
        return count

    @staticmethod
    def _write_original(directory: Path, name: str, data: bytes, digest: str, source: Path | None = None) -> None:
        """Write the original once, from bytes or copied from a file in chunks. A complete file left by an
        interrupted attempt is adopted; other bytes under our name are refused (FileExistsError) and never
        overwritten."""
        try:
            if source is None:
                write_new_atomically(directory, name, data)
            elif copy_new_atomically(directory, name, source) != digest:  # changed since it was hashed
                (directory / name).unlink()
                raise OSError(errno.EIO, "the file changed while it was copied")
        except FileExistsError:
            if sha256_of(directory / name) != digest:
                raise

    def _take_back(self, documents_path: str, evidence_id: str, sha256: str) -> None:
        try:
            merge.remove_copy(self.documents_dir, documents_path, evidence_id, sha256)
        except merge.CopyChanged:  # no longer the bytes Core wrote: never deleted
            raise CopyConflict("the copy in the other folder was changed") from None

    def _move_card(self, old: str | None, new: Path, card: dict[str, Any], sha256: str) -> None:
        """#1032: the card is all there is of it, transcript and all: the old one goes once the new one is there."""
        cards.rewrite_card(self._directory(new.parent), card, self.key)
        if old not in (None, str(new)):
            self._take_back(str(old), card["evidence_id"], sha256)

    def _directory(self, relative: Path) -> Path:
        if not self.documents_dir.is_dir():
            # Never recreate a missing root: it may live on a volume that is not mounted yet.
            raise FileNotFoundError(errno.ENOENT, "documents folder is missing")
        directory = self.documents_dir
        for part in relative.parts:
            directory = directory / part
            directory.mkdir(exist_ok=True)
        return directory

    def _write_copy(self, relative_dir: Path, name: str, source: Path, card: dict[str, Any]) -> None:
        directory = self._directory(relative_dir)
        with contextlib.suppress(FileExistsError):  # an earlier attempt got this far; the check below decides
            copy_new_atomically(directory, name, source)
        if sha256_of(directory / name) != card["sha256"]:
            raise CopyConflict("documents copy differs from the original")
        try:
            cards.write_card(directory, card, self.key)
        except FileExistsError:
            if cards.read_card(directory / cards.card_file_name(card["evidence_id"]), self.key) != card:
                raise CopyConflict("existing card differs") from None

    def _set_copy_state(self, evidence_id: str, state: str) -> None:
        self.conn.execute("UPDATE evidence SET copy_state=? WHERE id=?", (state, evidence_id))


def _marks(items: Sequence[object]) -> str:
    return ",".join("?" * len(items))
