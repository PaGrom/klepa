"""Restore from a snapshot (docs/architecture.md: Storage, Restore; spec 9.1, D22, D24, acceptance 22).

The owner runs it in the Mac's terminal while Core is stopped. It checks the snapshot's signature and the privacy
journal's mirror against the numbers the owner types from the status card; loads the snapshot under a new epoch; applies
what the journal hid or showed after the snapshot; recreates the originals that came after it from their signed cards;
and never sends again what may already have gone out. Core then holds until the owner leaves the hold by a button.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import re
import secrets
import shutil
import sqlite3
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from . import cards, keeping, next_value, notes, statuscard
from .config import Config
from .daynotes import OFF
from .db import VOICE_SUFFIXES, connect, migrate, owner_service_chat, seed, transaction
from .durable import fsync_dir, sha256_of
from .events import EventLog, utc_now_iso
from .evidence import ingest_key
from .forgetting import Forgetting, after_restore, take_out_again
from .gatekeeper.outbox import Outbox
from .host import arrange, reactions
from .host.agents import Agents
from .host.sessions import RESTORE_MARK
from .knowledge import MANY_HABITS, newer_value
from .locale import Locale
from .matters import moment
from .merge import resolve
from .own_voice import make_theirs
from .privacy import MIRROR_SUBDIR, ZERO, PrivacyJournal, entry_hash, mirror_name, read_mirror, verify_entry
from .reminders import restart_repeats, skip_through
from .rounds import store as rounds
from .search import index_names, index_pages
from .signing import verify
from .snapshot import DOCUMENTS_SUBDIR, SnapshotError, verify_snapshot
from .topics import tab_of, threads_of
from .watch import store as watches

HOLD_ANSWER_SECONDS = 3600.0  # a member hears the fixed answer once an hour at most
_HEAD = re.compile(r"^\s*(?:#|№|br\.)?\s*(\d+)\s+([0-9a-fA-F]{8})\s*$")


@dataclass(frozen=True)
class Typed:
    """What the owner typed from the status card."""

    generation: int
    seq: int
    hash8: str


@dataclass
class Chain:
    apply: list[dict[str, Any]]  # entries after the snapshot's head, verified as an unbroken chain
    verified_to: dict[str, Any]  # the head of that chain
    broken_at: int | None = None  # the first seq that does not verify
    extra_hides: list[dict[str, Any]] = field(default_factory=list)  # signed hides after the break
    beyond: list[Path] = field(default_factory=list)  # mirror files past the verified chain
    refused: list[dict[str, Any]] = field(default_factory=list)  # what may be back: hidden there, and not taken over


def parse_typed(generation: str, head: str) -> Typed:
    """The owner's numbers: a generation, and the journal's head as `<seq> <8 hex>` with a # before it or not."""
    if not generation.strip().isdigit() or int(generation) < 1:
        raise ValueError("the snapshot number is a positive whole number")
    match = _HEAD.match(head)
    if match is None:
        raise ValueError("the journal is a number and 8 characters, as on the status card")
    return Typed(int(generation), int(match.group(1)), match.group(2).lower())


def zero_head(start: dict[str, Any] | None) -> dict[str, Any]:
    """A manifest from before the journal carries null: the zero head."""
    return {"seq": 0, "hash": ZERO} if start is None else {"seq": int(start["seq"]), "hash": str(start["hash"])}


def _signed_alone(key: bytes, obj: dict[str, Any]) -> bool:
    """A mirrored entry is the journal's own, whatever comes before it: its hash and signature hold."""
    try:
        body = {k: v for k, v in obj.items() if k != "signature"}
        return obj["hash"] == entry_hash(obj) and verify(key, body, str(obj["signature"]))
    except (KeyError, TypeError, ValueError):
        return False


def check_chain(key: bytes, documents_dir: Path, start: dict[str, Any] | None) -> Chain:
    """Walk the mirror from the snapshot's head. The unbroken, verified part is applied; after a break only hides
    whose own signature holds (a hide can only add privacy), and the files past the chain are set aside."""
    head = zero_head(start)
    later = [obj for obj in read_mirror(documents_dir) if obj["seq"] > head["seq"]]
    chain = Chain(apply=[], verified_to=head)
    expected, prev = head["seq"] + 1, head["hash"]
    folder = Path(documents_dir) / MIRROR_SUBDIR
    for obj in later:
        if chain.broken_at is None and obj["seq"] == expected and verify_entry(key, obj, prev):
            chain.apply.append(obj)
            chain.verified_to = {"seq": obj["seq"], "hash": obj["hash"]}
            expected, prev = expected + 1, obj["hash"]
            continue
        if chain.broken_at is None:
            chain.broken_at = expected
        if obj.get("action") == "hide" and _signed_alone(key, obj):
            chain.extra_hides.append(obj)
    if chain.broken_at is not None:
        last = {str(obj.get("item")): obj for obj in later}
        taken = {str(obj["item"]): obj["action"] for obj in [*chain.apply, *chain.extra_hides]}
        chain.refused = [obj for item, obj in last.items() if obj.get("action") == "hide" != taken.get(item)]
        chain.beyond = sorted(
            folder / mirror_name(obj["seq"]) for obj in later if obj["seq"] > chain.verified_to["seq"]
        )
    return chain


def problems(manifest: dict[str, Any], typed: Typed, chain: Chain, start: dict[str, Any] | None) -> list[str]:
    """What the owner must decide on at the Mac (`ROLLBACK`): an older snapshot than the last one known, or a journal
    that does not reach the head the owner typed, or one that breaks."""
    found = []
    if int(manifest["generation"]) < typed.generation:
        found.append("generation_lower")
    known = [zero_head(start), *({"seq": obj["seq"], "hash": obj["hash"]} for obj in chain.apply)]
    if typed.seq < known[0]["seq"]:
        pass  # the line is older than the snapshot, whose signed manifest already holds a later head
    elif not any(h["seq"] == typed.seq and str(h["hash"]).startswith(typed.hash8) for h in known):
        found.append("journal_short")
    if chain.broken_at is not None:
        found.append("journal_broken")
    return found


# ---- prepare: steps 3 to 6 of spec 9.1, on a stopped Core ----------------------------------------------------------
class RestoreError(Exception):
    """The restore cannot go on; nothing of the current state was lost (the old db is put back)."""


@dataclass
class Report:
    epoch: int
    generation: int
    snapshot_at: str
    window_hours: int
    hides_applied: int = 0
    unhides_applied: int = 0
    unmatched_hides: int = 0
    records_recreated: int = 0
    records_quarantined: int = 0
    records_not_extracted: int = 0
    sends_failed: int = 0
    reminders_skipped: int = 0
    journal_quarantined: int = 0
    rollback: bool = False
    window_messages: dict[str, int] = field(default_factory=dict)
    members: list[dict[str, Any]] = field(default_factory=list)
    settings: dict[str, str] = field(default_factory=dict)
    # told in the terminal only, and not kept with the others: the db is restored before the notes are
    notes: notes.Taken = field(default_factory=notes.Taken)

    def to_json(self) -> str:
        kept = {name: value for name, value in asdict(self).items() if name != "notes"}
        return json.dumps(kept, ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_json(cls, text: str) -> Report:
        return cls(**json.loads(text))


def _stamp(now: float) -> str:
    return datetime.fromtimestamp(now, UTC).strftime("%Y%m%dT%H%M%SZ")


def _swap_in(db_path: Path, source: Path, sha256: str, aside: Path) -> None:
    """Move the current db (and its WAL files) aside, never deleting it, and copy the snapshot's in."""
    aside.mkdir(mode=0o700)
    moved = []
    for suffix in ("", "-wal", "-shm"):
        current = db_path.with_name(db_path.name + suffix)
        if current.exists():
            os.rename(current, aside / current.name)
            moved.append(current)
    fsync_dir(db_path.parent)
    try:
        shutil.copyfile(source, db_path)
        os.chmod(db_path, 0o600)
        if sha256_of(db_path) != sha256:
            raise RestoreError("the copied snapshot does not match its manifest")
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            db_path.unlink()
        for current in moved:
            os.rename(aside / current.name, current)
        raise


GENERATION_NAME = re.compile(r"-g(\d{6})$")


def _generations_on_disk(cfg: Config) -> int:
    """The highest generation any snapshot folder carries, here or in the documents: never handed out again."""
    found = 0
    for root in (cfg.data_dir / "snapshots", cfg.documents_dir / DOCUMENTS_SUBDIR):
        for path in root.iterdir() if root.is_dir() else ():
            match = GENERATION_NAME.search(path.name)
            if match:
                found = max(found, int(match.group(1)))
    return found


def _last_epoch(old_db: Path) -> int:
    """The last epoch of the db the restore replaces, read without changing it; 0 when it has none."""
    if not old_db.exists():
        return 0
    try:
        with contextlib.closing(sqlite3.connect(f"{old_db.as_uri()}?mode=ro", uri=True)) as conn:
            return int(conn.execute("SELECT COALESCE(MAX(epoch), 0) FROM restore").fetchone()[0])
    except sqlite3.Error:  # an old db from before restores existed, or a broken one: the snapshot's count holds
        return 0


def _swap_back(db_path: Path, aside: Path) -> None:
    """Undo `_swap_in` after a restore that broke: the restored db goes, the old one comes back as it was."""
    for suffix in ("", "-wal", "-shm"):
        with contextlib.suppress(FileNotFoundError):
            db_path.with_name(db_path.name + suffix).unlink()
    for path in aside.iterdir():
        os.rename(path, db_path.parent / path.name)
    aside.rmdir()
    fsync_dir(db_path.parent)


Moves = list[tuple[Path, Path]]  # files to set aside, and where to: done only once the restored db is committed


def _move_aside(path: Path, folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / path.name
    if target.exists():
        target = folder / f"{path.stem}-{secrets.token_hex(4)}{path.suffix}"
    os.rename(path, target)


def _apply(conn: sqlite3.Connection, entry: dict[str, Any]) -> str:
    """One journal entry on the restored db: 'applied', 'unmatched' (no such item there), 'kept' (an unhide that would
    put two current values of one field side by side), or 'later' (`_make_private`)."""
    kind, _, ident = str(entry["item"]).partition(":")
    if kind in ("record", "line"):  # a line of the notes, once they are back (`_take_out`)
        return "later"
    hide = entry["action"] == "hide"
    if kind == "day_notes":  # #1031: somebody's word that they want no notes of their days
        conn.execute("DELETE FROM host_setting WHERE key = ?", (f"{OFF}{ident}",))
        if hide:
            conn.execute("INSERT INTO host_setting(key, value) VALUES (?, ?)", (f"{OFF}{ident}", str(entry["at"])))
        return "applied"
    if kind in ("reactions", "reactions_gone"):  # #1255: somebody's word that theirs are not heeded, or are erased
        if kind == "reactions" and not hide:
            conn.execute("DELETE FROM host_setting WHERE key = ?", (f"{reactions.OFF}{ident}",))
        elif kind == "reactions":
            reactions.turn_off(conn, ident, str(entry["at"]))
        else:
            reactions.erase(conn, ident)
        return "applied"
    if kind == "fact":
        row = conn.execute("SELECT * FROM fact WHERE key = ? AND superseded_by IS NULL", (ident,)).fetchone()
        if row is None:
            return "unmatched"
        if hide:
            conn.execute("UPDATE fact SET status = 'hidden' WHERE id = ?", (row["id"],))
            keeping.forgotten(conn, ident, time.time())
            if entry.get("source"):  # #1126
                next_value.forgotten(conn, row, str(resolve(conn, str(entry["source"])) or entry["source"]))
            return "applied"
        if row["field_kind"] is not None and row["conflict_with"] is None and newer_value(conn, row) is not None:
            return "kept"
        shown = "confirmed" if row["source_kind"] == "message" else "extracted"
        conn.execute("UPDATE fact SET status = ? WHERE id = ?", (shown, row["id"]))
        keeping.back(conn, ident)
        return "applied"
    if kind == "keep":  # #1120
        source, at = entry.get("source"), moment(str(entry["at"])) or time.time()
        return keeping.after_restore(conn, entry, source and resolve(conn, str(source)), at)
    if kind == "habit" and ident.isdigit():
        changed = conn.execute(
            "UPDATE habit SET status = ? WHERE id = ?", ("hidden" if hide else "active", int(ident))
        ).rowcount
        # #161: a newer version was hidden; so is the snapshot's. A wish for the summary has no versions (#1209)
        if not changed and hide and entry.get("detail") and entry["detail"] not in MANY_HABITS:
            changed = conn.execute(
                "UPDATE habit SET status = 'hidden' WHERE person_id = ? AND kind = ? AND superseded_by IS NULL",
                (entry["person_id"], entry["detail"]),
            ).rowcount
        return "applied" if changed else "unmatched"
    return "unmatched"


def _settle_daily_jobs(conn: sqlite3.Connection, cfg: Config, zone: ZoneInfo, now: float) -> None:
    """A daily job due by now today may have run since the snapshot: it counts as done today, never run twice. One
    due later today runs at its time (#161). A job this list does not know counts as done."""
    from .filing import CATCHUP_AT
    from .host.sessions import PRUNE_AT
    from .nudges import NUDGE_AT
    from .periods import ENSURE_AT
    from .week import WEEK_AT
    from .workflows import SUMMARY_AT

    local = datetime.fromtimestamp(now, UTC).astimezone(zone)
    today = local.date().isoformat()
    times = {"snapshot": cfg.snapshot_at, "daily_line": cfg.daily_line_at, "forget_sessions": PRUNE_AT,
             "full_path": cfg.full_path_at, "week_summary": WEEK_AT, "workflows": SUMMARY_AT,
             "periods": ENSURE_AT, "catchup": CATCHUP_AT, "bill_nudges": NUDGE_AT}  # fmt: skip
    known = {str(row[0]) for row in conn.execute("SELECT name FROM job_run")}
    for name in known | {name for name, at in times.items() if at is not None}:
        at = times.get(name)
        if at is None and name in times:
            continue  # off
        if at is None or at <= local.time():
            conn.execute(
                "INSERT INTO job_run(name, last_day) VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET last_day = ?",
                (name, today, today),
            )


def _apply_journal(
    conn: sqlite3.Connection, key: bytes, chain: Chain, report: Report, quarantine: Path, moves: Moves
) -> None:
    for path in chain.beyond:  # set aside before Core writes entries under these numbers again
        if path.exists():
            moves.append((path, quarantine / "privacy"))
            report.journal_quarantined += 1
    copied = utc_now_iso()
    for entry in chain.apply:
        _count(conn, report, entry, _apply(conn, entry))
        conn.execute(
            "INSERT INTO privacy_journal(seq, at, action, item, space_id, person_id, source, prev, v, detail, hash, "
            "signature, copied_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (*(entry[k] for k in ("seq", "at", "action", "item", "space_id", "person_id", "source", "prev")),
             entry.get("v"), entry.get("detail"), entry["hash"], entry["signature"], copied),
        )  # fmt: skip
    journal = PrivacyJournal(conn, key)
    for entry in chain.extra_hides:  # the chain broke: the hide is kept, as a new entry of the chain
        _count(conn, report, entry, _apply(conn, entry))
        journal.record(
            "hide",
            entry["item"],
            entry["space_id"],
            entry["person_id"],
            entry.get("source"),
            detail=entry.get("detail"),
        )


def _make_private(conn: sqlite3.Connection, chain: Chain, report: Report) -> None:
    """#1032: the voice messages that became their speaker's alone, once the records newer than the snapshot are back:
    the card one came back from may still be the family's."""
    for entry in [*chain.apply, *chain.extra_hides]:
        kind, _, ident = str(entry["item"]).partition(":")
        if kind != "record" or entry["action"] != "hide":
            continue
        record = resolve(conn, ident)
        conn.execute("INSERT OR IGNORE INTO no_extract(evidence_id) VALUES (?)", (record,))
        make_theirs(conn, record, str(entry["person_id"]), EventLog(conn), None)  # its entry is in the journal already
        there = conn.execute("SELECT space_id FROM evidence WHERE id = ?", (record,)).fetchone()
        _count(conn, report, entry, "applied" if there is not None and there[0] != "shared" else "unmatched")


def _count(conn: sqlite3.Connection, report: Report, entry: dict[str, Any], outcome: str) -> None:
    if outcome == "applied":
        if entry["action"] == "hide":
            report.hides_applied += 1
        else:
            report.unhides_applied += 1
    elif outcome == "unmatched" and entry["action"] == "hide":
        report.unmatched_hides += 1
        if entry.get("source"):
            conn.execute("INSERT OR IGNORE INTO no_extract(evidence_id) VALUES (?)", (entry["source"],))


def _recreate(
    conn: sqlite3.Connection, cfg: Config, key: bytes, report: Report, quarantine: Path, moves: Moves, now: float
) -> None:
    """Originals that came after the snapshot, from their signed cards; anything unsigned or broken is set aside. A
    voice record whose audio went (#392) comes back from its card alone, with its transcript."""
    root = cfg.documents_dir
    recreated: set[str] = set()
    for path in sorted(root.rglob("*" + cards.card_file_name(""))):
        relative = path.relative_to(root)
        if relative.parts[0] == "_klepa":
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            evidence_id, disk_name = str(raw["evidence_id"]), str(raw["disk_name"])
        except (OSError, ValueError, KeyError, TypeError):
            moves.append((path, quarantine / "cards"))
            report.records_quarantined += 1
            continue
        known = conn.execute("SELECT state FROM evidence WHERE id = ?", (evidence_id,)).fetchone()
        merged = conn.execute("SELECT 1 FROM merged_record WHERE old_id = ?", (evidence_id,)).fetchone()
        if merged is not None or (known is not None and "expired" not in raw):
            continue
        original = path.parent / disk_name
        card = cards.read_card(path, key)
        expired = card is not None and isinstance(card.get("expired"), dict)
        if known is not None:  # the snapshot is older than the removal: the row ends as the card says
            if expired and card is not None and known["state"] != "expired":
                _expire(conn, card)
            continue
        if (
            card is None
            or not _fits(conn, card)
            or (not expired and (not original.is_file() or sha256_of(original) != card["sha256"]))
        ):
            for item in (path, original):
                if item.is_file():
                    moves.append((item, quarantine / "cards"))
            report.records_quarantined += 1
            continue
        incoming = "/".join((*relative.parent.parts[1:], disk_name))
        target = cfg.incoming_dir / incoming
        if not expired and not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(original, target)
        _insert(conn, card, incoming, str(relative.parent / disk_name), now)
        name = card["original_name"] or (disk_name if expired else None)
        index_names(conn, evidence_id, name, card["caption"])  # #473: found by its name before it is read again
        if expired:
            _expire(conn, card)
        recreated.add(evidence_id)
        report.records_recreated += 1
    arrange.end_made(conn, recreated, now)


def _expire(conn: sqlite3.Connection, card: dict[str, Any]) -> None:
    """#392: the row as the expired card says, its transcript's missing pages added and its search index built once."""
    evidence_id = str(card["evidence_id"])
    conn.execute(
        "UPDATE evidence SET state = 'expired', removed_at = ?, imported_at = COALESCE(imported_at, ?) WHERE id = ?",
        (card["expired"].get("removed_at"), card.get("imported_at"), evidence_id),
    )
    conn.executemany(
        "INSERT OR IGNORE INTO evidence_text(evidence_id, page, text, extractor, created_at) VALUES (?, ?, ?, ?, ?)",
        [
            (evidence_id, int(text["page"]), str(text["text"]), str(text["extractor"]), time.time())
            for text in card.get("texts") or ()
            if isinstance(text, dict) and int(text.get("page", 0)) >= 1
        ],
    )
    pages = dict(conn.execute("SELECT page, text FROM evidence_text WHERE evidence_id = ?", (evidence_id,)).fetchall())
    conn.execute(  # get reads a done reading's pages (the review's I1); a reading the snapshot queued is over
        "INSERT INTO job(evidence_id, kind, state, pages, created_at) VALUES (?, 'voice', 'done', ?, ?) "
        "ON CONFLICT(evidence_id) DO UPDATE SET state = 'done', pages = excluded.pages, error = NULL",
        (evidence_id, max(pages, default=0), time.time()),
    )
    conn.execute("DELETE FROM evidence_fts WHERE evidence_id = ? AND page > 0", (evidence_id,))
    index_pages(conn, evidence_id, [pages.get(n, "") for n in range(1, max(pages, default=0) + 1)])


def _fits(conn: sqlite3.Connection, card: dict[str, Any]) -> bool:
    space = conn.execute("SELECT 1 FROM space WHERE space_id = ?", (card["space_id"],)).fetchone()
    member = conn.execute("SELECT 1 FROM member WHERE person_id = ?", (card["authenticated_subject"],)).fetchone()
    return space is not None and member is not None


def _insert(conn: sqlite3.Connection, card: dict[str, Any], incoming: str, documents: str, now: float) -> None:
    key = f"restored:{card['evidence_id']}"
    if card["channel"] == "telegram":
        candidate = ingest_key(int(card["chat_id"]), int(card["message_id"]))
        taken = conn.execute(
            "SELECT 1 FROM evidence WHERE ingest_key = ? UNION SELECT 1 FROM arrival WHERE ingest_key = ?",
            (candidate, candidate),
        ).fetchone()
        key = key if taken else candidate
    tags = json.dumps(card.get("tags") or [])
    derived = json.dumps(card["derived_from"]) if card.get("derived_from") else None
    kind = card["kind"]
    vault = card["channel"] == "vault"
    if vault and kind == "voice" and not str(card["original_name"] or "").lower().endswith(VOICE_SUFFIXES):
        kind = "audio"  # #392: a card written before the upgrade; only Telegram's own voice formats are voice notes
    imported = (card.get("imported_at") or now) if vault else None  # #392: an old vault card counts from here
    conn.execute(
        "INSERT INTO evidence(id, space_id, kind, original_name, disk_name, incoming_path, documents_path, mime, size, "
        "sha256, received_at, channel, chat_id, message_id, update_id, authenticated_subject, ingest_key, state, "
        "copy_state, caption, tags, derived_from, imported_at, message_date) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 'stored', 'copied', ?, ?, ?, ?, "
        "CAST(strftime('%s', ?) AS INTEGER))",  # the card has no date of the message but this one
        (card["evidence_id"], card["space_id"], kind, card["original_name"], card["disk_name"], incoming,
         documents, card["mime"], card["size"], card["sha256"], card["received_at"], card["channel"],
         card["chat_id"], card["message_id"], card["authenticated_subject"], key, card["caption"], tags, derived,
         imported, card["received_at"]),
    )  # fmt: skip

    conn.execute(
        "INSERT INTO arrival(ingest_key, evidence_id, update_id, chat_id, message_id, received_at, "
        "authenticated_subject, caption, tags) VALUES (?, ?, 0, ?, ?, ?, ?, ?, ?)",
        (key, card["evidence_id"], card["chat_id"], card["message_id"], card["received_at"],
         card["authenticated_subject"], card["caption"], tags),
    )  # fmt: skip


def _talks(cfg: Config, conn: sqlite3.Connection) -> dict[str, set[str]]:
    """#627: the sessions the gateway can have of each member's chat, by the members' agents of the restored db and the
    topics Core knows now."""
    indexes = {str(row[0]): int(row[1]) for row in conn.execute("SELECT person_id, k FROM member_mask")}
    agents = Agents.of_members(cfg.members, indexes)
    if not cfg.journal_path.exists():
        return agents.talks(lambda chat: ())
    with contextlib.closing(sqlite3.connect(f"{cfg.journal_path.resolve().as_uri()}?mode=ro", uri=True)) as journal:
        agents.tab_of = functools.partial(tab_of, journal)
        return agents.talks(functools.partial(threads_of, journal))


def _window_messages(cfg: Config, since: str) -> dict[str, int]:
    """Member messages that came in after the snapshot: counted per person, never their text."""
    if not cfg.journal_path.exists():
        return {}
    members = {member.telegram_id: member.person_id for member in cfg.members}
    counts: dict[str, int] = {}
    with contextlib.closing(sqlite3.connect(f"{cfg.journal_path.resolve().as_uri()}?mode=ro", uri=True)) as journal:
        for (raw,) in journal.execute("SELECT raw FROM inbound_update WHERE received_at > ?", (since,)):
            try:
                sender = json.loads(raw)["message"]["from"]["id"]
            except (ValueError, KeyError, TypeError):
                continue
            if sender in members:
                counts[members[sender]] = counts.get(members[sender], 0) + 1
    return counts


def prepare(
    cfg: Config, key: bytes, snapshot_dir: Path, typed: Typed, chain: Chain, *, rollback: bool, now: float
) -> Report:
    """Steps 3 to 6 of spec 9.1. Core must be stopped. The old db is kept beside, in `before-restore-<stamp>/`."""
    manifest = verify_snapshot(snapshot_dir, key)
    stamp = _stamp(now)
    aside = cfg.data_dir / f"before-restore-{stamp}"
    _swap_in(cfg.core_db_path, snapshot_dir / "core.db", manifest["sha256"], aside)
    epoch_floor = _last_epoch(aside / cfg.core_db_path.name)
    moves: Moves = []
    shown: list[str] = []
    try:
        report = _restore_db(
            cfg,
            key,
            manifest,
            typed,
            chain,
            rollback=rollback,
            now=now,
            stamp=stamp,
            moves=moves,
            shown=shown,
            epoch_floor=epoch_floor,
        )
    except BaseException:
        _swap_back(cfg.core_db_path, aside)
        raise
    for path, folder in moves:
        if path.exists():
            _move_aside(path, folder)
    # last, and on its own: core.db is restored by now, and a note that cannot be put back takes nothing with it
    try:
        report.notes = notes.bring_back(cfg.host_dir, snapshot_dir / "core.db")
    except (OSError, sqlite3.Error) as exc:
        report.notes = notes.Taken(failed=1, why=type(exc).__name__)
    _put_back(cfg, shown, report)
    _take_out(cfg, key, [*chain.apply, *chain.extra_hides], report)
    return report


def _take_out(cfg: Config, key: bytes, entries: Sequence[dict[str, Any]], report: Report) -> None:
    """#1031: the notes' lines that were forgotten after the snapshot."""
    try:
        with contextlib.closing(connect(cfg.core_db_path)) as conn:
            take_out_again(conn, cfg.host_dir, key, entries)
    except (OSError, sqlite3.Error) as exc:
        report.notes = replace(report.notes, failed=report.notes.failed + 1, why=report.notes.why or type(exc).__name__)


def _put_back(cfg: Config, shown: Sequence[str], report: Report) -> None:
    """#627: the notes' lines about things that were forgotten and then, after the snapshot, wanted back."""
    with contextlib.closing(connect(cfg.core_db_path)) as conn:
        forgetting = Forgetting(conn, cfg.host_dir, [member.person_id for member in cfg.members])
        lost: list[str] = []
        for item in shown:
            try:
                with transaction(conn):
                    forgetting.undo(item, lost=lost)
            except sqlite3.Error as exc:
                lost.append(type(exc).__name__)
    if lost:
        failed, why = report.notes.failed + len(lost), report.notes.why or lost[0]
        report.notes = replace(report.notes, failed=failed, why=why)


def _restore_db(
    cfg: Config,
    key: bytes,
    manifest: dict[str, Any],
    typed: Typed,
    chain: Chain,
    *,
    rollback: bool,
    now: float,
    stamp: str,
    moves: Moves,
    shown: list[str],
    epoch_floor: int = 0,
) -> Report:
    """The restored db's own changes, in one transaction; file moves are only collected."""
    zone = ZoneInfo(cfg.timezone)
    quarantine = cfg.documents_dir / "_klepa" / "quarantine" / stamp
    taken = datetime.fromisoformat(str(manifest["created_at"])).timestamp()
    with contextlib.closing(connect(cfg.core_db_path)) as conn:
        migrate(conn)
        seed(conn, cfg)
        events = EventLog(conn)
        with transaction(conn):
            notes.forget(conn)  # the snapshot's own table: the live db keeps none
            epoch = max(int(conn.execute("SELECT COALESCE(MAX(epoch), 0) FROM restore").fetchone()[0]), epoch_floor) + 1
            report = Report(epoch, int(manifest["generation"]), str(manifest["created_at"]),
                            max(0, round((now - taken) / 3600)), rollback=rollback)  # fmt: skip
            conn.execute("INSERT OR IGNORE INTO sqlite_sequence(name, seq) VALUES ('snapshot', 0)")
            conn.execute(
                "UPDATE sqlite_sequence SET seq = MAX(seq, ?, ?, ?) WHERE name = 'snapshot'",
                (typed.generation, int(manifest["generation"]), _generations_on_disk(cfg)),
            )
            # a new epoch: every registration and button of before is void, and every night question (#576)
            conn.execute("DELETE FROM night_question")
            conn.execute("UPDATE button_action SET used_at = ? WHERE used_at IS NULL", (utc_now_iso(),))
            conn.execute(
                "UPDATE host_run SET ended_at = COALESCE(ended_at, ?), succeeded = COALESCE(succeeded, 0), "
                "expires_at = MIN(COALESCE(expires_at, ?), ?)",
                (now, now, now),
            )
            conn.execute(
                "UPDATE host_message SET cancelled_at = ? WHERE answered_at IS NULL AND cancelled_at IS NULL", (now,)
            )
            # D22, no repeats: what may have gone out since the snapshot never goes again
            report.sends_failed = conn.execute(
                "UPDATE outbound SET state = 'FAILED', last_error = 'restore', next_attempt_at = NULL, updated_at = ? "
                "WHERE state IN ('PENDING', 'SENDING', 'RETRY_WAIT', 'UNKNOWN')",
                (utc_now_iso(),),
            ).rowcount
            # #1031: what was forgotten after the snapshot is not known here, so no day of before becomes a note
            conn.execute("DELETE FROM host_setting WHERE key LIKE 'day_notes_from:%'")
            conn.execute("UPDATE day_note SET state = 'cancelled', ended_at = ? WHERE lines IS NULL", (now,))
            rounds.after_restore(conn, now)  # #638: nobody has the mode until they turn it on again
            watches.after_restore(conn, now)  # #1125: no page is looked at until its person says so
            # the gateway's sessions hold turns from after the snapshot: forgotten before anything is served
            conn.execute(
                "INSERT INTO host_setting(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (RESTORE_MARK, str(epoch)),
            )
            conn.execute("UPDATE reader_peer SET needs_reset = 1")
            statuscard.restored(conn)
            report.reminders_skipped = skip_through(conn, zone, now, events)
            restart_repeats(conn, zone, now)
            _settle_daily_jobs(conn, cfg, zone, now)
            _apply_journal(conn, key, chain, report, quarantine, moves)
            people = [member.person_id for member in cfg.members]
            entries = [*chain.apply, *chain.extra_hides]
            shown += after_restore(conn, cfg.host_dir, people, entries, now, _talks(cfg, conn))
            _recreate(conn, cfg, key, report, quarantine, moves, now)
            _make_private(conn, chain, report)
            # C1: an extraction the snapshot queued would remember again a fact hidden since
            conn.execute(
                "UPDATE extraction SET state = 'cancelled', ended_at = ?, error = 'restore' "
                "WHERE state IN ('queued', 'running') AND evidence_id IN (SELECT evidence_id FROM no_extract)",
                (now,),
            )
            report.records_not_extracted = int(
                conn.execute("SELECT COUNT(*) FROM no_extract n JOIN evidence e ON e.id = n.evidence_id").fetchone()[0]
            )
            report.window_messages = _window_messages(cfg, str(manifest["created_at"]))
            report.members = [  # the config's, which Core serves from now: a member removed since is not listed
                {"name": member.name, "role": member.role} for member in sorted(cfg.members, key=lambda m: m.person_id)
            ]
            report.settings = {row["key"]: row["value"] for row in conn.execute("SELECT * FROM host_setting")}
            conn.execute(
                "INSERT INTO restore(epoch, at, generation, typed_generation, typed_seq, rollback, state, report) "
                "VALUES (?, ?, ?, ?, ?, ?, 'hold', ?)",
                (epoch, utc_now_iso(), report.generation, typed.generation, typed.seq, int(rollback), report.to_json()),
            )
            events.log("restored", {"epoch": epoch, "generation": report.generation, "rollback": rollback})
    return report


# ---- the owner's command -------------------------------------------------------------------------------------------
_PROBLEMS = {
    "generation_lower": "This snapshot is older than the last one the status card named: restoring it rolls Klepa back "
    "further than the last snapshot.",
    "journal_short": "The privacy journal in the documents folder does not reach the entry the status card named: it "
    "may have been cut short or swapped for an older one.",
    "journal_broken": "The privacy journal in the documents folder breaks: an entry does not verify. Entries after "
    "the break are set aside; only the hides among them are kept.",
}


_REFUSED = {
    "fact": "forgotten fact",
    "habit": "forgotten habit",
    "record": "recording made private",
    "keep": "thing kept from the others",  # #1120
}


def _not_taken(refused: Sequence[dict[str, Any]]) -> str:
    """#1131: which kinds, never what: the entry does not say it."""
    kinds = Counter(_REFUSED.get(str(entry.get("item")).partition(":")[0], "other hidden thing") for entry in refused)
    told = ", ".join(f"{count} {_many(kind) if count > 1 else kind}" for kind, count in kinds.items())
    return (
        f"Not taken over, for their signature does not hold: {told}. If you go on, these may be back and shown again "
        "to everyone who saw them before: forget or hide them once more. A newer snapshot may already have them."
    )


def _many(kind: str) -> str:
    first, _, rest = kind.partition(" ")
    return f"{first}s {rest}" if first in ("recording", "thing") else f"{kind}s"


def run_cli(
    cfg: Config,
    key: bytes,
    snapshot_dir: Path,
    *,
    ask: Callable[[str], str] = input,
    say: Callable[[str], object] = print,
    agent_loaded: Callable[[], bool],
    now: Callable[[], float] | float = time.time,
) -> int:
    """The dialogue in the Mac's terminal: 0 restored, 1 the owner stopped, 2 Core runs, 3 the snapshot is bad."""
    from .app import AlreadyRunning, acquire_lock  # here: the app imports this module

    if agent_loaded():
        say(f"Core is running. Stop it first:\n{cfg.locale.run('service uninstall')}")
        return 2
    try:
        lock = acquire_lock(cfg.data_dir / "core.lock")
    except AlreadyRunning:
        say(STILL_STOPPING)
        return 2
    try:
        try:
            manifest = verify_snapshot(snapshot_dir, key)
        except SnapshotError as exc:
            say(f"The snapshot cannot be used: {exc}.")
            return 3
        start = zero_head(manifest.get("privacy_journal_head"))
        say(
            f"Snapshot #{manifest['generation']} of {manifest['day']}, privacy journal "
            f"#{start['seq']} {start['hash'][:8]}."
        )
        say(
            f"Open {_service_place(cfg)} and find the pinned status card, or the latest status message or daily line "
            "if none is pinned."
        )
        typed = _ask_typed(ask, say)
        chain = check_chain(key, cfg.documents_dir, start)
        found = problems(manifest, typed, chain, start)
        for problem in found:
            say(_PROBLEMS[problem])
        if chain.refused:
            say(_not_taken(chain.refused))
        if found:
            if (
                ask("This can bring back what was changed since. To go on anyway, type ROLLBACK: ").strip()
                != "ROLLBACK"
            ):
                say("Nothing was changed.")
                return 1
        elif ask("Restore now? Type yes: ").strip().lower() != "yes":
            say("Nothing was changed.")
            return 1
        moment = now() if callable(now) else now
        report = prepare(cfg, key, snapshot_dir, typed, chain, rollback=bool(found), now=moment)
        say(describe(report))
        say(f"Start Core again:\n{cfg.locale.run('service install')}\nIt holds until you press "
            f"the button under the report in {_service_place(cfg)}.")  # fmt: skip
        if not _bound(cfg):
            leaving = ("service uninstall", "restore --done", "service install")
            say("\n".join([LEAVE_HINT, *(cfg.locale.run(words) for words in leaving)]))
        return 0
    finally:
        os.close(lock)


STILL_STOPPING = "Core is still stopping. Wait a few seconds and run the command again."

LEAVE_HINT = (
    "No service bot is bound, so the report and its button will not come. To leave the hold, stop Core, end the "
    "hold and start Core again, one after another:"
)


def _service_place(cfg: Config) -> str:
    return "the System tab of your chat with the family bot" if cfg.service_in_family else "the service bot"


def _bound(cfg: Config) -> bool:
    if cfg.service_in_family:  # Core binds the owner's chat itself at start
        return True
    with contextlib.closing(connect(cfg.core_db_path)) as conn:
        return owner_service_chat(conn, cfg) is not None


def leave_hold(cfg: Config, *, say: Callable[[str], object] = print, agent_loaded: Callable[[], bool]) -> int:
    """`restore --done`: the hold ends from the terminal, for an install without a service bot (the final review's
    I3). 0 left, 1 nothing holds, 2 Core runs."""
    from .app import AlreadyRunning, acquire_lock  # here: the app imports this module

    if agent_loaded():
        say(f"Core is running. Stop it first:\n{cfg.locale.run('service uninstall')}")
        return 2
    try:
        lock = acquire_lock(cfg.data_dir / "core.lock")
    except AlreadyRunning:
        say(STILL_STOPPING)
        return 2
    try:
        with contextlib.closing(connect(cfg.core_db_path)) as conn, transaction(conn):
            left = conn.execute("UPDATE restore SET state = 'done' WHERE state = 'hold'").rowcount
            if left:
                EventLog(conn).log("restore_left", {"from": "terminal"})
        if not left:
            say("No restore holds Klepa.")
            return 1
        say(f"The hold is over. Start Core again:\n{cfg.locale.run('service install')}")
        return 0
    finally:
        os.close(lock)


def _ask_typed(ask: Callable[[str], str], say: Callable[[str], object]) -> Typed:
    while True:
        generation = ask("Snapshot number from there: ")
        head = ask("Privacy journal from there (number and 8 characters): ")
        try:
            return parse_typed(generation, head)
        except ValueError as exc:
            say(f"{exc}. Once more, please.")


def describe(report: Report) -> str:
    """The report as plain lines for the terminal (the service bot sends its own, in the family's language)."""
    lines = [
        f"Restored snapshot #{report.generation} ({report.snapshot_at}); about {report.window_hours} h since it.",
        f"Privacy: {report.hides_applied} hidden and {report.unhides_applied} shown again after it; "
        f"{report.unmatched_hides} hides of things the snapshot never had; "
        f"{report.records_not_extracted} records are not read for facts again.",
        f"Originals: {report.records_recreated} recreated from their cards, {report.records_quarantined} set aside.",
        f"Not sent again: {report.sends_failed} messages; reminders passed over: {report.reminders_skipped}.",
        "Messages since the snapshot, not handled again: "
        + (", ".join(f"{person} {count}" for person, count in sorted(report.window_messages.items())) or "none"),
        f"Members' notes: {report.notes.done} put back, {report.notes.stayed} were there and stayed"
        + (f", {report.notes.failed} failed ({report.notes.why})." if report.notes.failed else "."),
        "Members: " + ", ".join(f"{member['name']} ({member['role']})" for member in report.members),
    ]
    if report.rollback:
        lines.append("This was a rollback by your decision.")
    return "\n".join(lines)


def report_text(locale: Locale, report: Report, names: Mapping[str, str], zone: tzinfo) -> str:
    """The report as the service bot sends it, in the family's language; people by their names, never their text."""
    none, at = locale.service_text("restore_none"), moment(report.snapshot_at)
    messages = ", ".join(
        f"{names.get(person, person)}: {count}" for person, count in sorted(report.window_messages.items())
    )
    members = ", ".join(f"{member['name']} ({member['role']})" for member in report.members)
    return locale.service_text(
        "restore_report",
        generation=report.generation,
        snapshot_at=report.snapshot_at if at is None else f"{datetime.fromtimestamp(at, zone):%Y-%m-%d %H:%M}",
        hours=report.window_hours,
        hidden=report.hides_applied,
        shown=report.unhides_applied,
        unmatched=report.unmatched_hides,
        not_read=report.records_not_extracted,
        recreated=report.records_recreated,
        set_aside=report.records_quarantined,
        not_sent=report.sends_failed,
        skipped=report.reminders_skipped,
        messages=messages or none,
        members=members or none,
        rollback=locale.service_text("restore_rollback") if report.rollback else "",
    )


def pending_report(conn: sqlite3.Connection) -> tuple[int, Report] | None:
    """The restore whose HOLD Core is in, if any: its epoch and report."""
    row = conn.execute("SELECT epoch, report FROM restore WHERE state = 'hold' ORDER BY epoch DESC LIMIT 1").fetchone()
    return None if row is None else (int(row["epoch"]), Report.from_json(str(row["report"])))


class HoldReplies:
    """In the HOLD of restore a member's private message gets the fixed answer, once an hour per chat; strangers and
    groups get nothing. The update stays in the journal, to be served once the owner leaves the hold."""

    def __init__(self, cfg: Config, outbox: Outbox, events: EventLog, *, clock: Callable[[], float] = time.monotonic):
        self.members = {member.telegram_id for member in cfg.members}
        self.text = cfg.locale.text("hold")
        self.outbox = outbox
        self.events = events
        self.clock = clock
        self._answered: dict[int, float] = {}

    async def __call__(self, update_id: int, update: dict[str, Any]) -> None:
        msg = update.get("message") or {}
        chat, sender = msg.get("chat") or {}, msg.get("from") or {}
        if chat.get("type") != "private" or sender.get("id") not in self.members or chat.get("id") != sender.get("id"):
            return
        chat_id, now = int(chat["id"]), self.clock()
        if now - self._answered.get(chat_id, float("-inf")) < HOLD_ANSWER_SECONDS:
            return
        self._answered[chat_id] = now
        self.outbox.enqueue_text(f"restore_hold:{update_id}", chat_id, self.text)
        self.events.log("restore_hold_answered", {"update_id": update_id})
