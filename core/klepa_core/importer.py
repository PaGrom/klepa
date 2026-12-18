"""Stage 3c: the old Klepa's originals and notes come into Core (spec 13.3; design of stage 3, section 3c).

One command, re-runnable, read-only on the vault (`vault.read`). It holds Core's lock, so Core is stopped while it
runs; Core's next start queues the readings of the new originals, and stage 3b then reads every one for its facts.
- An original becomes a record of channel `vault`, tagged `migrated`: its sender the member with its Telegram id (the
  owner when none is), the name the old Klepa wrote kept as claimed; the same bytes in the space already make an
  arrival of that record (#62). Its arrival's chat is 0: an old bot's message ids never name a message of this chat.
- A note becomes a text record of channel `core`, tagged `migrated`, read already, never copied to the documents
  folder (it stays in the vault); a note that changed since is a new text version of the same record.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from . import db, merge, vault
from .app import acquire_lock
from .config import Config
from .db import transaction
from .durable import make_dirs_durably
from .events import EventLog
from .evidence import PICTURE_SIZE_GAP, EvidenceStore
from .keys import load_or_create_key
from .looks import same_picture
from .names import disk_name
from .search import index_names, index_pages

TAGS = json.dumps(["migrated"])


@dataclass
class Report:
    originals_new: int = 0
    originals_known: int = 0  # the same bytes were in the space: an arrival of that record
    originals_same: int = 0  # imported before
    notes_new: int = 0
    notes_changed: int = 0
    notes_same: int = 0
    groups: int = 0  # #412: photos one person sent within a minute, to be looked at for their PDF
    problems: list[vault.Problem] = field(default_factory=list)


class NotInitialized(Exception):
    """The installation has no core.db or key yet: `klepa init` first."""


def run(cfg: Config, root: Path, *, dry_run: bool = False) -> Report:
    if not cfg.core_db_path.exists() or not cfg.signing_key_path.exists():
        raise NotInitialized(str(cfg.data_dir))  # a dry run makes nothing (the final review's M1)
    lock = acquire_lock(cfg.data_dir / "core.lock")
    try:
        originals, notes, problems = vault.read(root)
        report = Report(problems=problems)
        conn = db.connect(cfg.core_db_path)
        try:
            if not dry_run:
                db.migrate(conn)
                db.seed(conn, cfg)
            events = EventLog(conn)
            key = load_or_create_key(cfg.signing_key_path)
            store = EvidenceStore(conn, cfg.incoming_dir, cfg.documents_dir, key, cfg.timezone, events)
            importer = _Importer(cfg, conn, store, dry_run)
            for original in originals:
                importer.original(original, report)
            for note in notes:
                importer.note(note, report)
            if not dry_run:
                from .host import arrange

                report.groups = arrange.group(conn, _now)
                events.log(
                    "vault_imported",
                    {
                        "originals": report.originals_new,
                        "known": report.originals_known,
                        "notes": report.notes_new,
                        "changed": report.notes_changed,
                        "problems": len(report.problems),
                        "groups": report.groups,
                    },
                )
        finally:
            conn.close()
    finally:
        os.close(lock)
    return report


class _Importer:
    def __init__(self, cfg: Config, conn: sqlite3.Connection, store: EvidenceStore, dry_run: bool) -> None:
        self.cfg, self.conn, self.store, self.dry_run = cfg, conn, store, dry_run
        self.members = {member.telegram_id: member.person_id for member in cfg.members}
        self.owner = next(member.person_id for member in cfg.members if member.role == "owner")

    def _same_picture(self, item: vault.Original, space: str) -> sqlite3.Row | None:
        """A photo of the space that shows this one's picture with other bytes (the owner, 2026-12-07)."""
        size = item.file.stat().st_size
        for row in self.conn.execute(
            f"SELECT id, incoming_path FROM evidence WHERE space_id = ? AND kind = 'photo' AND size BETWEEN ? AND ? "
            f"AND channel IN ({_marks(merge.ORIGINALS)}) AND state IN ({_marks(merge.LIVE)}) ORDER BY received_at",
            (space, size * (1 - PICTURE_SIZE_GAP), size * (1 + PICTURE_SIZE_GAP), *merge.ORIGINALS, *merge.LIVE),
        ).fetchall():
            if same_picture(item.file, self.cfg.incoming_dir / str(row["incoming_path"])):
                found: sqlite3.Row = row
                return found
        return None

    def original(self, item: vault.Original, report: Report) -> None:
        key = f"vault:{item.path}"
        if self._arrival(key) is not None:
            report.originals_same += 1
            return
        person = self.members.get(item.telegram_user_id or 0, self.owner)
        space = "shared" if item.scope == "shared" else f"personal:{person}"
        received = _utc(item.received_at)
        known = self.conn.execute(
            f"SELECT id FROM evidence WHERE space_id = ? AND sha256 = ? AND channel IN ({_marks(merge.ORIGINALS)}) "
            f"AND state IN ({_marks(merge.LIVE)}) ORDER BY received_at LIMIT 1",
            (space, item.sha256, *merge.ORIGINALS, *merge.LIVE),
        ).fetchone()
        if known is None and item.kind == "photo":
            known = self._same_picture(item, space)
        if known is not None:
            report.originals_known += 1
            if not self.dry_run:
                with transaction(self.conn):
                    self._add_arrival(key, str(known["id"]), item, person, received)
            return
        report.originals_new += 1
        if self.dry_run:
            return
        evidence_id = self.store.evidence_id_for(key)
        name = disk_name(evidence_id, item.name)
        path = self._write(name, item.file.read_bytes(), item.sha256, received)
        claimed = self.cfg.locale.text("migrated_by").format(name=item.submitted_by or "?")
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO evidence(id, space_id, kind, original_name, disk_name, incoming_path, mime, size, sha256, "
                "received_at, message_date, channel, chat_id, message_id, update_id, authenticated_subject, "
                "claimed_subject, ingest_key, state, copy_state, tags, imported_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'vault', 0, 0, 0, ?, ?, ?, 'stored', 'pending', ?, ?)",
                (
                    evidence_id,
                    space,
                    item.kind,
                    item.name,
                    name,
                    path,
                    item.mime,
                    item.size,
                    item.sha256,
                    received,
                    int(datetime.fromisoformat(received).timestamp()),
                    person,
                    claimed,
                    key,
                    TAGS,
                    time.time(),  # #392: a voice note's days count from here, not from its recording
                ),
            )
            self._add_arrival(key, evidence_id, item, person, received)
            index_names(self.conn, evidence_id, item.name, None)

    def note(self, item: vault.Note, report: Report) -> None:
        key = f"vault:{item.path}"
        row = self.conn.execute("SELECT * FROM evidence WHERE ingest_key = ?", (key,)).fetchone()
        if row is not None and row["sha256"] == item.sha256:
            report.notes_same += 1
            return
        if row is None:
            report.notes_new += 1
        else:
            report.notes_changed += 1
        if self.dry_run:
            return
        received = datetime.fromtimestamp(item.file.stat().st_mtime, UTC).isoformat(timespec="milliseconds")
        evidence_id = self.store.evidence_id_for(key) if row is None else str(row["id"])
        name = disk_name(evidence_id, f"{item.sha256[:8]}-{Path(item.path).name}")
        data = item.file.read_bytes()
        path = self._write(name, data, item.sha256, received)
        with transaction(self.conn):
            if row is None:
                self.conn.execute(
                    "INSERT INTO evidence(id, space_id, kind, original_name, disk_name, incoming_path, mime, size, "
                    "sha256, received_at, message_date, channel, chat_id, message_id, update_id, "
                    "authenticated_subject, ingest_key, state, copy_state, tags) "
                    "VALUES (?, 'shared', 'text', ?, ?, ?, 'text/markdown', ?, ?, ?, ?, 'core', 0, 0, 0, ?, ?, "
                    "'processed', 'none', ?)",
                    (
                        evidence_id,
                        Path(item.path).name,
                        name,
                        path,
                        len(data),
                        item.sha256,
                        received,
                        int(datetime.fromisoformat(received).timestamp()),
                        self.owner,
                        key,
                        TAGS,
                    ),
                )
                self.conn.execute(
                    "INSERT INTO job(evidence_id, kind, state, pages, created_at, ended_at) "
                    "VALUES (?, 'text', 'done', 1, ?, ?)",
                    (evidence_id, _now(), _now()),
                )
            else:  # a new text version of the same note: its new bytes in a file of their own
                self.conn.execute(
                    # Telegram's id for the old text's upload would send the old text (sent_file_id, 2026-12-05)
                    "UPDATE evidence SET disk_name = ?, incoming_path = ?, size = ?, sha256 = ?, sent_file_id = NULL "
                    "WHERE id = ?",
                    (name, path, len(data), item.sha256, evidence_id),
                )
                self.conn.execute("DELETE FROM evidence_text WHERE evidence_id = ?", (evidence_id,))
            self.conn.execute(
                "INSERT INTO evidence_text(evidence_id, page, text, extractor, created_at) VALUES (?, 1, ?, ?, ?)",
                (evidence_id, item.text, "vault", _now()),
            )
            if row is None:
                index_names(self.conn, evidence_id, Path(item.path).name, None)
                index_pages(self.conn, evidence_id, [item.text])
            else:
                merge.reindex(self.conn, evidence_id)

    def _arrival(self, key: str) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self.conn.execute("SELECT 1 FROM arrival WHERE ingest_key = ?", (key,)).fetchone()
        return row

    def _add_arrival(self, key: str, evidence_id: str, item: vault.Original, person: str, received: str) -> None:
        self.conn.execute(
            "INSERT INTO arrival(ingest_key, evidence_id, update_id, chat_id, message_id, message_date, received_at, "
            "authenticated_subject, caption, tags) VALUES (?, ?, 0, 0, ?, ?, ?, ?, NULL, ?)",
            (
                key,
                evidence_id,
                item.message_id or 0,
                int(datetime.fromisoformat(received).timestamp()),
                received,
                person,
                TAGS,
            ),
        )

    def _write(self, name: str, data: bytes, digest: str, received: str) -> str:
        month = self.store.month(int(datetime.fromisoformat(received).timestamp()))
        directory = make_dirs_durably(self.cfg.incoming_dir, month)
        EvidenceStore._write_original(directory, name, data, digest)
        return f"{month}/{name}"


def _utc(stamp: str) -> str:
    """A sidecar's time as Core writes its own: UTC, milliseconds, so records sort by when they came."""
    return vault.parse_time(stamp).astimezone(UTC).isoformat(timespec="milliseconds")


def _now() -> float:
    return datetime.now(UTC).timestamp()


def _marks(items: tuple[str, ...]) -> str:
    return ",".join("?" * len(items))
