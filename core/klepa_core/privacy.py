"""The signed privacy journal (docs/architecture.md: Storage, D24; spec 9.1).

Every hide and unhide a person asks for is an entry of a hash chain: each entry's hash covers the previous one's, and
the entry with its hash is signed with the snapshot key. The rows live in core.db, written in the same transaction as
the change. Each entry is also mirrored as a file into the documents folder, so a restore from an older snapshot can
apply what was hidden after it; the chain's head is in every snapshot manifest and on the status card, so a journal cut
short or swapped for an older one is seen. Entries hold ids, actions and spaces only, never a family's text.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import hmac
import json
import os
import sqlite3
from collections.abc import Collection
from pathlib import Path
from typing import Any

from .db import connect
from .durable import fsync_dir, partial_name, write_exclusive
from .events import utc_now_iso
from .signing import canonical_json, sign, verify

ZERO = "0" * 64
MIRROR_SUBDIR = Path("_klepa/privacy")
ACTIONS = ("hide", "unhide")
_ENTRY = ("seq", "at", "action", "item", "space_id", "person_id", "source", "prev")
# The entry's format (#161): `v` names it, and `detail` says what the item alone does not (a habit's kind, which a
# newer version of the habit keeps). Entries from before it have neither and still verify. A format this Klepa does
# not know never verifies: a newer journal is not applied as if it were understood.
FORMAT = 1
_FORMAT_FIELDS = ("v", "detail")


LINE = "line:"  # an item: a line of an agent's notes, by its print
DAY_NOTES = "day_notes:"  # an item: that a person wants no notes of their days (daynotes.py)
REACTIONS = "reactions:"  # an item: that a person wants none of their reactions heeded (host/reactions.py)
REACTIONS_GONE = "reactions_gone:"  # an item: that a person had those there were erased


def line_print(key: bytes, agent: str, line: str) -> str:
    return hmac.new(key, f"klepa-note-line-v1\n{agent}\n{line}".encode(), hashlib.sha256).hexdigest()


class PrivacyJournalError(Exception):
    """The documents folder holds something else under an entry's name."""


def _fields(entry: dict[str, Any]) -> tuple[str, ...]:
    return (*_ENTRY, *_FORMAT_FIELDS) if "v" in entry else _ENTRY


def entry_hash(entry: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json({key: entry[key] for key in _fields(entry)})).hexdigest()


def verify_entry(key: bytes, obj: dict[str, Any], prev: str) -> bool:
    """The entry is whole, follows `prev`, and carries its own hash under a valid signature."""
    if not isinstance(obj, dict) or set(obj) != {*_fields(obj), "hash", "signature"}:
        return False
    if "v" in obj and obj["v"] != FORMAT:
        return False
    if obj["prev"] != prev or obj["hash"] != entry_hash(obj):
        return False
    body = {k: v for k, v in obj.items() if k != "signature"}
    return isinstance(obj["signature"], str) and verify(key, body, obj["signature"])


def privacy_head(conn: sqlite3.Connection) -> dict[str, Any]:
    """The chain's head, `{"seq": 0, "hash": ZERO}` while it is empty; reading it needs no key."""
    last = conn.execute("SELECT seq, hash FROM privacy_journal ORDER BY seq DESC LIMIT 1").fetchone()
    return {"seq": 0, "hash": ZERO} if last is None else {"seq": int(last["seq"]), "hash": str(last["hash"])}


def holds(key: bytes, entry: dict[str, Any]) -> bool:
    """Whether its signature is of this key, wherever it stands in the chain."""
    return verify(key, {k: v for k, v in entry.items() if k != "signature"}, str(entry["signature"]))


def refused_after(conn: sqlite3.Connection, key: bytes, seq: int) -> int:
    """How many entries after this one a restore would not take."""
    rows = conn.execute("SELECT * FROM privacy_journal WHERE seq > ?", (seq,))
    return sum(not holds(key, _row_entry(row)) for row in rows)


def mirror_pending(db_path: Path, key: bytes, documents_dir: Path) -> int:
    """`PrivacyJournal.copy_pending` on a connection of its own, for a worker thread (as the snapshot copies)."""
    with contextlib.closing(connect(db_path)) as conn:
        return PrivacyJournal(conn, key).copy_pending(documents_dir)


def mirror_name(seq: int) -> str:
    return f"{seq:08d}.json"


def read_mirror(documents_dir: Path) -> list[dict[str, Any]]:
    """The mirrored entries, by seq; unreadable files are skipped (a restore verifies the chain itself)."""
    folder = Path(documents_dir) / MIRROR_SUBDIR
    if not folder.is_dir():
        return []
    entries = []
    for path in folder.iterdir():
        if path.name.startswith(".") or not path.name.endswith(".json"):
            continue
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(obj, dict) and isinstance(obj.get("seq"), int):
            entries.append(obj)
    return sorted(entries, key=lambda obj: obj["seq"])


def _row_entry(row: sqlite3.Row) -> dict[str, Any]:
    fields = _ENTRY if row["v"] is None else (*_ENTRY, *_FORMAT_FIELDS)
    return {key: row[key] for key in (*fields, "hash", "signature")}


class PrivacyJournal:
    def __init__(self, conn: sqlite3.Connection, key: bytes, *, clock: Any = utc_now_iso) -> None:
        self.conn = conn
        self.key = key
        self.clock = clock

    def record(
        self,
        action: str,
        item: str,
        space_id: str,
        person_id: str,
        source: str | None = None,
        *,
        detail: str | None = None,
    ) -> int:
        """Append an entry; called inside the caller's transaction, so it stands or falls with the change."""
        if action not in ACTIONS:
            raise ValueError(f"unknown privacy action {action!r}")
        last = self.conn.execute("SELECT seq, hash FROM privacy_journal ORDER BY seq DESC LIMIT 1").fetchone()
        seq, prev = (1, ZERO) if last is None else (int(last["seq"]) + 1, str(last["hash"]))
        entry: dict[str, Any] = {
            "seq": seq,
            "at": self.clock(),
            "action": action,
            "item": item,
            "space_id": space_id,
            "person_id": person_id,
            "source": source,
            "prev": prev,
            "v": FORMAT,
            "detail": detail,
        }
        entry["hash"] = entry_hash(entry)
        signature = sign(self.key, entry)
        self.conn.execute(
            "INSERT INTO privacy_journal(seq, at, action, item, space_id, person_id, source, prev, v, detail, hash, "
            "signature) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                seq,
                entry["at"],
                action,
                item,
                space_id,
                person_id,
                source,
                prev,
                FORMAT,
                detail,
                entry["hash"],
                signature,
            ),
        )
        return seq

    def lines(self, action: str, agent: str, lines: Collection[str], person_id: str) -> None:
        """#1031: lines that left an agent's notes, or came back: each by its print, which tells neither its words nor
        whose notes they are. A restore of an older snapshot takes them out again."""
        for line in dict.fromkeys(lines):
            self.record(action, f"{LINE}{line_print(self.key, agent, line)}", "shared", person_id)

    def head(self) -> dict[str, Any]:
        return privacy_head(self.conn)

    def entries_after(self, seq: int) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM privacy_journal WHERE seq > ? ORDER BY seq", (seq,)).fetchall()
        return [_row_entry(row) for row in rows]

    def copy_pending(self, documents_dir: Path) -> int:
        """Mirror the entries not yet in the documents folder, oldest first; return how many were marked copied.

        The documents root is never created (it may live on a volume not mounted yet): FileNotFoundError. A file
        already under an entry's name with the same bytes counts as copied; with other bytes it is a conflict,
        PrivacyJournalError, and is left untouched.
        """
        rows = self.conn.execute("SELECT * FROM privacy_journal WHERE copied_at IS NULL ORDER BY seq").fetchall()
        if not rows:
            return 0
        documents_dir = Path(documents_dir)
        if not documents_dir.is_dir():
            raise FileNotFoundError(errno.ENOENT, "documents folder is missing")
        folder = documents_dir
        for part in MIRROR_SUBDIR.parts:
            folder = folder / part
            folder.mkdir(exist_ok=True)
        copied = 0
        for row in rows:
            data = canonical_json(_row_entry(row))
            name = mirror_name(int(row["seq"]))
            target = folder / name
            if target.exists() or target.is_symlink():
                if target.is_symlink() or target.read_bytes() != data:
                    raise PrivacyJournalError(f"the documents folder holds another {name}")
            else:
                temp = folder / partial_name(name)
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(temp)
                write_exclusive(folder, temp.name, data)
                os.rename(temp, target)
                fsync_dir(folder)
            self.conn.execute("UPDATE privacy_journal SET copied_at = ? WHERE seq = ?", (utc_now_iso(), row["seq"]))
            copied += 1
        return copied
