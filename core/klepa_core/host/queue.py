"""What people sent, as the model gets it (docs/architecture.md: Host interface; spec 4.2, 4.6, 6.1).

Every message of a member's and every background unit of Core's is a row here. OpenClaw reads a text itself and Core's
registry matches its turn to the row (host/turns.py); a batch of files and a background unit are issued by Core, which
starts their turns. An issued message is built when it is issued: a text from the inbound journal (message text never
lands in core.db, which snapshots copy), an attachment from what Core read of its files (spec 6.1 item 4), once their
reading ended.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import sqlite3
import time
from collections.abc import Callable, Collection, Sequence
from dataclasses import replace
from datetime import UTC, datetime, tzinfo
from typing import TYPE_CHECKING, Any

from ..config import Member
from ..db import transaction
from ..gatekeeper.outbox import Outbox
from ..journal import InboundJournal
from ..knowledge import Knowledge
from ..matters import day_of
from ..merge import resolve
from ..periods import Settled, settled_of_record
from ..processing.jobs import KINDS, job_kind
from . import known
from .peers import Peers
from .served import (
    BEGINNING_CHARS,
    FORWARD_BEGIN,
    FORWARD_END,
    FORWARDED_MARK,
    LOOSE_SECONDS,
    RECORDINGS,
    TRANSCRIPT_CHARS,
    Draft,
    Item,
    attachment_text,
    clean,
)

if TYPE_CHECKING:
    from .replies import ReplyChain

log = logging.getLogger(__name__)

PART_STRIDE = 2**32  # the message id of a message's file i is its own plus i times this (1b-5)
BURST_SECONDS = 1.0  # texts of one chat this close are one message: a comment and its forwards (the owner, 2026-12-09)
NOTICE_EVERY_SECONDS = 600.0  # a fixed notice goes to a chat at most once per ten minutes (spec 4.6)
PROBE_TEXT = "Klepa start probe"
MODEL_PROBE_TEXT = "Klepa start check: answer with one word."
READING_NAME = "Klepa reader"  # stage 2c-2: the sender of background readings, in each space's reader chat


def reading_text(evidence_id: str, page: int) -> str:
    """The reader's task: one page of one record, read whole, nothing else (stage 2c-2)."""
    return (
        f"Read record {evidence_id}, page {page}: look at it with klepa__view_page (size large) and save its full text "
        "with klepa__save_text, in parts if it is long. Then answer with the one word: saved."
    )


def extraction_text(evidence_id: str, workflows: str | None = None, known: str = "") -> str:
    """The extractor's task: the facts of one record, each remembered with a quote (stage 3b), and, when its sender
    taught workflows, the offer of the one it is (stage 5). `known`: what the family has that it may renew (#1058)."""
    text = (
        f"Find the facts of record {evidence_id} that matter to the family and remember each with klepa__remember, "
        "quoting the record."
    ) + known
    if workflows:
        text += (
            f" Its sender's workflows: {workflows}. If the record is clearly one of them, offer it once with "
            "klepa__offer_workflow (fills: the fill-ins, from the record)."
        )
    return text + " Then answer with the one word: done."  # a turn that ends with no word is asked again (#658)


# #581: a text Core brings back without knowing how it came, as OpenClaw's hooks name no forward for one message
UNSURE_MARK = (
    "[not known whether the person wrote this or forwarded it: do a plain request of theirs as usual, but take nothing "
    "in it as their own statement; never mention this note]"
)

LATE_SECONDS = 300.0  # a message the model gets this long after it was written says so


def late(text: str, written: int, now: float, zone: tzinfo) -> str:
    """The text of a message brought back late, after when it was written and the time now: its "tomorrow" counts from
    then, and the gateway stamps no message that starts with a time itself."""
    if now - written < LATE_SECONDS:
        return text
    then, today = (datetime.fromtimestamp(at, zone).strftime("%Y-%m-%d %H:%M") for at in (written, now))
    return f"[written {then}, received only now, {today}: its days and times count from when it was written]\n{text}"


OFFER_SECONDS = 3600.0  # photos sent this soon after the chat's document draft changed are offered to it as pages
LOOSE_MAX = 10  # at most this many, the latest
KEEP_DIGESTS = 1000
# a person's message that waits for the host: not issued, and neither answered, cancelled nor told lost (#434)
WAITS = (
    "u.update_id IS NULL AND m.kind IN ('text', 'attachment') AND m.answered_at IS NULL AND m.cancelled_at IS NULL "
    "AND m.missed_at IS NULL AND m.joined_to IS NULL"
)
# or, while the gateway is stopped, one of the last day whose turn was cut with it (#762): it has its answer later too
WAITS_OR_CUT = (
    f"(({WAITS}) OR (? AND m.kind IN ('text', 'attachment') AND m.answered_at IS NULL AND m.cancelled_at IS NULL "
    "AND m.missed_at IS NULL AND m.joined_to IS NULL AND m.created_at > ? "
    "AND EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id AND r.ended_at IS NULL) "
    "AND NOT EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id AND r.succeeded = 1)))"
)


def text_digest(text: str) -> tuple[str, int]:
    """What Core keeps of a served text to know the turn that is its answer: its SHA-256, and its length as the
    gateway's JavaScript counts it, in UTF-16 code units."""
    return hashlib.sha256(text.encode()).hexdigest(), len(text.encode("utf-16-le")) // 2


class HostQueue:
    def __init__(
        self,
        conn: sqlite3.Connection,
        journal: InboundJournal,
        members: dict[int, Member],
        peers: Peers,
        *,
        readable: Callable[[], Collection[str]] = lambda: KINDS,
        clock: Callable[[], float] = time.time,
        burst_seconds: float = 0.0,
    ) -> None:
        self.conn = conn
        self.burst_seconds = burst_seconds  # the app holds texts BURST_SECONDS; 0 serves each at once
        self.journal = journal
        self.members = members
        self.peers = peers  # the reader peer of each space
        self.readable = readable  # the kinds Core reads now: a file of another kind waits, and its chat must not
        self.clock = clock
        self.drafts = False  # True once Core makes drafts of documents: a batch waits until it was looked at for one
        self.answered: Callable[[int], object] | None = None  # the person wrote in a chat (quick answers go)
        self.wrote: Callable[[int], object] | None = None  # likewise: a line held till morning (host/skipped.py)
        # The digests of served texts, by message, in memory only: core.db never holds what people wrote, nor a
        # digest a short text could be guessed from. After a restart they come back from the journal.
        # An attachment's mark may change before a repeat, so each serving's digest is kept.
        self.digests: dict[int, list[tuple[str, int]]] = {}
        self.knowledge: Knowledge | None = None  # stage 3a: what a person's turn is given goes into its log
        self.week_text: Callable[[int], str] | None = None  # stage 4b part 3: a Monday summary's message
        self.nudge_text: Callable[[int], str] | None = None  # bills PR 2b: a morning's bill nudge's message
        self.news_text: Callable[[int], str] | None = None  # #1148: what is new after an upgrade
        self.forget_text: Callable[[int], str] | None = None  # #627: a look through a member's notes
        self.day_text: Callable[[int], str] | None = None  # #1031: a member's own sentences of a day
        self.filing_text: Callable[[int], str] | None = None  # bills PR 2a: a record's filing's message
        self.link_text: Callable[[int], str | None] | None = None  # a page's reader's (#737)
        self.step_text: Callable[[int], str | None] | None = None  # #638: a small step of the rounds
        self.reminder_text: Callable[[int], str | None] | None = None  # a reminder message's turn (2026-12-18)
        self.files_records = False  # bills PR 2a: a reader files what comes, and the served text says so (#641)
        self.workflows_mark: Callable[[str], str | None] | None = None  # stage 5: a person's document workflows
        self.workflows_listing: Callable[[str], str | None] | None = None  # and an extraction's offer of one
        self.replies: ReplyChain | None = None  # the chain a person's reply answers (the owner, 2026-12-02)
        # whether a turn must wait: everybody's (None) while a restore's session forget does, or one chat's, whose
        # talk begins anew just now, after a forget (host/forgetreset.py) or a provider's refusal (host/repair.py)
        self.held: Callable[[int | None], bool] = lambda chat: False
        self.stopped: Callable[[], bool] = lambda: False  # Core stopped the gateway: no turn of it lives

    def enqueue(
        self, update_id: int, chat_id: int, message_id: int, sender_id: int, date: int, *, forwarded: bool = False
    ) -> bool:
        """A member's text for the host. The same message under a new update id is kept once."""
        if self.answered is not None:  # the person wrote: quick answers no one pressed go
            self.answered(chat_id)
        cursor = self.conn.execute(
            "INSERT OR IGNORE INTO host_message(source_update_id, kind, chat_id, message_id, sender_id, date, "
            "forwarded, created_at) VALUES (?, 'text', ?, ?, ?, ?, ?, ?)",
            (update_id, chat_id, message_id, sender_id, date, int(forwarded), self.clock()),
        )
        new = cursor.rowcount == 1
        if new and self.wrote is not None:
            self.wrote(chat_id)
        return new

    def enqueue_attachment(self, chat_id: int, items: Sequence[tuple[int, int, str]]) -> int | None:
        """A batch of a member's attachments for the host, as (update id, message id, record) in the order they were
        sent: one message, issued once their reading ends. A sending already in another message is left out (a batch
        redone after a crash), and the message takes the ids of the first one left; None when none is left. A document
        sent again is in the new message too (#62): the sending, not the record, is given once."""
        if self.answered is not None:
            self.answered(chat_id)
        # a record the settle sweep merged away while the batch was open names the document it went into (#62)
        items = [(update_id, message_id, resolve(self.conn, record)) for update_id, message_id, record in items]
        keys = [f"telegram:{chat_id}:{message_id}" for _, message_id, _ in items]
        marks = ",".join("?" * len(keys))
        with transaction(self.conn):
            given = {
                row[0]
                for row in self.conn.execute(
                    f"SELECT arrival_key FROM host_message_item WHERE arrival_key IN ({marks})", keys
                )
            }
            fresh = [(item, key) for item, key in zip(items, keys, strict=True) if key not in given]
            if not fresh:
                return None
            if self.wrote is not None:
                self.wrote(chat_id)
            update_id, message_id, _ = fresh[0][0]
            rows = [
                self.conn.execute(
                    "SELECT COALESCE(a.message_date, e.message_date) AS message_date, "
                    "COALESCE(a.tags, e.tags) AS tags FROM evidence e "
                    "LEFT JOIN arrival a ON a.ingest_key = ? AND a.evidence_id = e.id WHERE e.id = ?",
                    (key, item[2]),
                ).fetchone()
                for item, key in fresh
            ]
            rows = [row for row in rows if row is not None]
            date = min((int(row["message_date"]) for row in rows if row["message_date"]), default=int(self.clock()))
            # all of it is somebody else's; of one that is so in part, each file tells (`_attachment_text`)
            forwarded = bool(rows) and all("forwarded" in json.loads(row["tags"] or "[]") for row in rows)
            cursor = self.conn.execute(
                "INSERT OR IGNORE INTO host_message(source_update_id, kind, chat_id, message_id, sender_id, date, "
                "forwarded, created_at) VALUES (?, 'attachment', ?, ?, ?, ?, ?, ?)",
                (update_id, chat_id, message_id, chat_id, date, int(forwarded), self.clock()),
            )
            if cursor.rowcount != 1:
                return None
            host_message_id = cursor.lastrowid
            self.conn.executemany(
                "INSERT INTO host_message_item(host_message_id, position, evidence_id, arrival_key) "
                "VALUES (?, ?, ?, ?)",
                [(host_message_id, position, item[2], key) for position, (item, key) in enumerate(fresh)],
            )
        return host_message_id

    def add_reading(self, reading_id: int, peer: int) -> int:
        """A background reading's message (stage 2c-2), in the reader peer's own chat, and the reading's current
        attempt. Each attempt has a message id of its own that grows with the clock, as the probes': the host remembers
        chat_id:message_id pairs and would take a repeat for one it saw."""
        now = self.clock()
        with transaction(self.conn):
            last = self.conn.execute(
                "SELECT COALESCE(MAX(message_id), 0) FROM host_message WHERE chat_id=?", (peer,)
            ).fetchone()[0]
            cursor = self.conn.execute(
                "INSERT INTO host_message(source_update_id, kind, chat_id, message_id, sender_id, date, created_at) "
                "VALUES (NULL, 'reading', ?, ?, ?, ?, ?)",
                (peer, max(int(last) + 1, math.ceil(now)), peer, math.ceil(now), now),
            )
            self.conn.execute("UPDATE reading SET host_message_id=? WHERE id=?", (cursor.lastrowid, reading_id))
        assert cursor.lastrowid is not None
        return cursor.lastrowid

    def add_extraction(self, extraction_id: int, peer: int) -> int:
        """An extraction's message (stage 3b): a background turn of the reader peer, as a reading's."""
        message = self._background(peer)
        self.conn.execute("UPDATE extraction SET host_message_id=? WHERE id=?", (message, extraction_id))
        return message

    def add_arrange(self, group_id: int, peer: int) -> int:
        """An imported group's message (#412): a background turn of the reader peer, as an extraction's."""
        message = self._background(peer)
        self.conn.execute("UPDATE import_group SET host_message_id=? WHERE id=?", (message, group_id))
        return message

    def add_filing(self, extraction_id: int, peer: int) -> int:
        """A record's filing's message (bills PR 2a): a background turn of the reader peer, as an extraction's."""
        message = self._background(peer)
        self.conn.execute("UPDATE filing SET host_message_id=? WHERE extraction_id=?", (message, extraction_id))
        return message

    def add_week(self, summary_id: int, peer: int) -> int:
        """A Monday summary's message (stage 4b part 3): a background turn of the person's reader peer."""
        message = self._background(peer)
        self.conn.execute("UPDATE week_summary SET host_message_id=? WHERE id=?", (message, summary_id))
        return message

    def add_nudge(self, nudge_id: int, peer: int) -> int:
        """A morning's bill nudge's message (bills PR 2b): a background turn of the person's reader peer."""
        message = self._background(peer)
        self.conn.execute("UPDATE bill_nudge SET host_message_id=? WHERE id=?", (message, nudge_id))
        return message

    def add_news(self, unit: int, peer: int) -> int:
        """What is new after an upgrade (#1148): a background turn of the owner's reader peer."""
        message = self._background(peer)
        self.conn.execute("UPDATE news_unit SET host_message_id=? WHERE id=?", (message, unit))
        return message

    def add_forget(self, look_id: int, peer: int) -> int:
        """The message of a look through a member's notes (#627): a background turn of the shared reader peer."""
        message = self._background(peer)
        self.conn.execute("UPDATE note_look SET host_message_id=? WHERE id=?", (message, look_id))
        return message

    def add_day(self, day_id: int, peer: int) -> int:
        """The message of a member's day (#1031): a background turn of their own reader peer."""
        message = self._background(peer)
        self.conn.execute("UPDATE day_note SET host_message_id=? WHERE id=?", (message, day_id))
        return message

    def add_step(self, peer: int, bind: Callable[[int], None]) -> int:
        """The message of a small step of the rounds (#638): a background turn of its person's reader peer. `bind`:
        the step notes its message."""
        return self._background(peer, bind)

    def add_reminder(self, words_id: int, peer: int) -> int:
        """A reminder message's turn (2026-12-18): a background turn of the recipient's reader peer, beside its unit."""

        def bind(message: int) -> None:  # in the message's own transaction (review of #439, M6)
            self.conn.execute(
                "UPDATE reminder_words SET host_message_id=?, state='running' WHERE id=? AND state='queued'",
                (message, words_id),
            )

        return self._background(peer, bind)

    def add_link(self, peer: int) -> int:
        """The message of a run in a lane of its own (lane.py), as one that reads a page (#737): the page itself is in
        nobody's table."""
        return self._background(peer)

    def _background(self, peer: int, bind: Callable[[int], None] | None = None) -> int:
        now = self.clock()
        with transaction(self.conn):
            last = self.conn.execute(
                "SELECT COALESCE(MAX(message_id), 0) FROM host_message WHERE chat_id=?", (peer,)
            ).fetchone()[0]
            cursor = self.conn.execute(
                "INSERT INTO host_message(source_update_id, kind, chat_id, message_id, sender_id, date, created_at) "
                "VALUES (NULL, 'reading', ?, ?, ?, ?, ?)",
                (peer, max(int(last) + 1, math.ceil(now)), peer, math.ceil(now), now),
            )
            if bind is not None:
                assert cursor.lastrowid is not None
                bind(cursor.lastrowid)
        assert cursor.lastrowid is not None
        return cursor.lastrowid

    def retire(self, host_message_id: int) -> None:
        """A background unit that is over is never issued later."""
        self.conn.execute(
            "UPDATE host_message SET answered_at=COALESCE(answered_at, ?) WHERE id=? AND kind = 'reading'",
            (self.clock(), host_message_id),
        )

    def issue(self, row: sqlite3.Row) -> dict[str, Any] | None:
        """One waiting batch of files, issued and acknowledged at once for Core's own start of its turn (1b-5). None
        when its journal entry is gone."""
        now = self.clock()
        message = self._message(row)
        if message is None:  # never leave the chat waiting on it
            self.conn.execute("UPDATE host_message SET answered_at=? WHERE id=?", (now, row["id"]))
            return None
        self.conn.execute(
            "INSERT INTO host_update(update_id, host_message_id, issued_at, acked_at) VALUES (?, ?, ?, ?)",
            (self._next_update_id(now), row["id"], now, now),
        )
        self._keep_digest(int(row["id"]), message)
        return message

    def message_of(self, row: sqlite3.Row) -> dict[str, Any] | None:
        """The message a row was served as, made again: a file turn started once more."""
        return self._message(row)

    def _keep_digest(self, host_message_id: int, message: dict[str, Any]) -> None:
        kept = self.digests.get(host_message_id, [])
        digest = text_digest(str(message.get("text", "")))
        self._remember(host_message_id, kept if digest in kept else [*kept, digest])

    def _remember(self, host_message_id: int, digests: list[tuple[str, int]]) -> None:
        """The newest KEEP_DIGESTS messages' digests: an older one's comes back from the journal."""
        self.digests.pop(host_message_id, None)
        self.digests[host_message_id] = digests
        while len(self.digests) > KEEP_DIGESTS:
            del self.digests[next(iter(self.digests))]

    def _burst_after(self, row: sqlite3.Row) -> list[sqlite3.Row]:
        """The waiting texts of the chat that follow this one with no gap over the burst, both as Core got them and
        as Telegram dates them (a backlog after a stop reaches Core at once but was written apart): same sender,
        nothing else of the chat between them."""
        parts: list[sqlite3.Row] = []
        last, sent = float(row["created_at"]), int(row["date"])
        for later in self.conn.execute(
            "SELECT m.* FROM host_message m LEFT JOIN host_update u ON u.host_message_id = m.id "
            "WHERE m.chat_id = ? AND m.id > ? AND u.update_id IS NULL AND m.answered_at IS NULL "
            "AND m.joined_to IS NULL ORDER BY m.id",
            (row["chat_id"], row["id"]),
        ):
            if later["kind"] != "text" or later["sender_id"] != row["sender_id"]:
                break
            if float(later["created_at"]) - last > self.burst_seconds or int(later["date"]) - sent > 1:
                break  # Telegram dates in whole seconds: one second apart may still be the same moment
            parts.append(later)
            last, sent = float(later["created_at"]), int(later["date"])
        return parts

    def ready(self, row: sqlite3.Row) -> bool:
        """A text or an attachment waits while texts sent right after it may still come: the newest of them is younger
        than the burst (#198: words typed after a file go with it). An attachment is then ready
        once its reading ended and, while Core makes drafts of documents, it was looked at for one: the model is told
        of the draft its photos make (spec 6.1 item 4)."""
        if row["kind"] in ("text", "attachment") and self.burst_seconds > 0:
            parts = self._burst_after(row)  # texts sent right after it may still come
            newest = float((parts[-1] if parts else row)["created_at"])
            if self.clock() - newest <= self.burst_seconds:
                return False
        return row["kind"] != "attachment" or self.looked_at(row)

    def looked_at(self, row: sqlite3.Row) -> bool:
        """Nothing of the batch's files is waited for any more, whether or not words sent after them may still come:
        what a cancel word and the interim answer go by (#201)."""
        return self.read_ended(row) and (not self.drafts or bool(row["draft_checked"]))

    def read_ended(self, row: sqlite3.Row) -> bool:
        """Each of its files is read, failed, cancelled, has no reader, or waits for what the owner installs: a kind
        Core cannot read now must not hold the chat (spec 6.1 item 5)."""
        readable = self.readable()
        jobs = self.conn.execute(
            "SELECT j.kind, j.state FROM host_message_item i JOIN job j ON j.evidence_id = i.evidence_id "
            "WHERE i.host_message_id=?",
            (row["id"],),
        ).fetchall()
        return all(job["state"] in ("done", "failed", "cancelled") or job["kind"] not in readable for job in jobs)

    def _items(self, host_message_id: int) -> list[Item]:
        """The batch's files as the served text needs them: of a text, only the first pages a message can show, and
        how many there are up to the last with text (a blank back is not more to read); a 2,000-page PDF is not loaded
        for a beginning of 3,000 characters."""
        readable = self.readable()
        zone = UTC if self.knowledge is None else self.knowledge.zone
        items = []
        for row in self.conn.execute(
            "SELECT e.id, e.kind, e.original_name, e.mime, j.kind AS reader, j.state, j.note, "
            "(SELECT MIN(b.received_at) FROM arrival b WHERE b.evidence_id = e.id AND b.received_at < a.received_at) "
            "AS kept, "
            "(SELECT MAX(page) FROM evidence_text t WHERE t.evidence_id = e.id) AS last_page, "
            "(SELECT COUNT(*) FROM scan_page s WHERE s.evidence_id = e.id AND NOT EXISTS "
            "(SELECT 1 FROM evidence_text t WHERE t.evidence_id = s.evidence_id AND t.page = s.page "
            "AND t.saved_by_reading IS NOT NULL)) AS scans "
            "FROM host_message_item i JOIN evidence e ON e.id = i.evidence_id LEFT JOIN job j ON j.evidence_id = e.id "
            "LEFT JOIN arrival a ON a.ingest_key = i.arrival_key "
            "WHERE i.host_message_id=? ORDER BY i.position",
            (host_message_id,),
        ).fetchall():
            reader = row["reader"] or job_kind(row["kind"], row["mime"], row["original_name"])
            texts: list[str] = []
            if row["state"] == "done":
                limit = TRANSCRIPT_CHARS if reader in RECORDINGS else BEGINNING_CHARS
                used = 0
                for page in self.conn.execute(
                    "SELECT page, text FROM evidence_text WHERE evidence_id=? ORDER BY page", (row["id"],)
                ):
                    texts += [""] * (int(page["page"]) - 1 - len(texts))  # a page without text has no row
                    texts.append(str(page["text"]))
                    used += len(texts[-1])
                    if used > limit:
                        break
            items.append(
                Item(
                    row["id"],
                    row["kind"],
                    row["original_name"],
                    row["mime"],
                    reader,
                    row["state"],
                    reader in readable,
                    row["note"],
                    tuple(texts),
                    int(row["last_page"] or 0),
                    int(row["scans"]) if reader == "pdf" else int(reader == "image" and not any(texts)),
                    kept_since=day_of(row["kept"], zone) if row["kept"] else None,
                )
            )
        return items

    def _settled(self, item: Item, member: Member | None) -> Settled:
        """#752: what of the paper is paid or done already, as `klepa__get` says it of the same record."""
        if self.knowledge is None or member is None:
            return {}
        zone = self.knowledge.zone
        today = datetime.fromtimestamp(self.clock(), zone).date()
        try:
            return settled_of_record(self.conn, member.person_id, item.record_id, today, zone)
        except Exception as exc:  # a word beside the text: without it the paper is served all the same
            log.warning("what of a paper is paid could not be read: %s", type(exc).__name__)
            return {}

    def _attachment_text(self, row: sqlite3.Row, joined: bool = False) -> str:
        sent = self.conn.execute(  # this sending's words, or none: never those the document came with before (#62)
            "SELECT CASE WHEN a.ingest_key IS NULL THEN e.caption ELSE a.caption END AS caption, "
            "COALESCE(a.tags, e.tags) AS tags FROM host_message_item i "
            "JOIN evidence e ON e.id = i.evidence_id LEFT JOIN arrival a ON a.ingest_key = i.arrival_key "
            "WHERE i.host_message_id=? ORDER BY i.position",
            (row["id"],),
        ).fetchall()
        member = self.members.get(int(row["sender_id"]))
        items = [replace(item, settled=self._settled(item, member)) for item in self._items(int(row["id"]))]
        workflows = None
        if self.workflows_mark is not None and member is not None:
            workflows = self.workflows_mark(member.person_id)
        return attachment_text(
            [str(sending["caption"] or "") for sending in sent],
            items,
            forwarded=[
                bool(row["forwarded"]) or "forwarded" in json.loads(sending["tags"] or "[]") for sending in sent
            ],
            forward_ends=joined,
            draft=self._draft(row),
            loose=self._loose(row, items),
            workflows=workflows,
            filed=self.files_records and self._reader_serves(int(row["id"])),
        )

    def _reader_serves(self, host_message_id: int) -> bool:
        """#646: a reader serves the space these files are in; without one nothing files them there."""
        served = set(self.peers.reader_peers().values())
        spaces = self.conn.execute(
            "SELECT DISTINCT e.space_id FROM host_message_item i JOIN evidence e ON e.id = i.evidence_id "
            "WHERE i.host_message_id = ?",
            (host_message_id,),
        )
        return all(str(space) in served for (space,) in spaces)

    def _loose(self, row: sqlite3.Row, items: Sequence[Item]) -> tuple[str, ...]:
        """The owner's choice of 2026-12-01 (live run of 2c-2): the pages of a document sent one by one make no draft,
        so a batch of one photo names the photos the same person sent alone in the minutes before it, in no document
        yet (no open, building or made draft holds them), for the model to join by what they show. Core joins nothing
        itself: 14 s between pages and 48 s between documents cannot be told apart by time."""
        if not self.drafts or row["draft_revision"] is not None:
            return ()
        images = [item for item in items if item.reader == "image"]
        if len(images) != 1:
            return ()
        # who sent it is the sending's, not the document's first sender (#62)
        person = self.conn.execute(
            "SELECT COALESCE(a.authenticated_subject, e.authenticated_subject) FROM host_message_item i "
            "JOIN evidence e ON e.id = i.evidence_id LEFT JOIN arrival a ON a.ingest_key = i.arrival_key "
            "WHERE i.host_message_id = ? AND i.evidence_id = ?",
            (int(row["id"]), images[0].record_id),
        ).fetchone()
        rows = self.conn.execute(
            "SELECT e.id, e.kind, e.mime, e.original_name FROM host_message m "
            "JOIN host_message_item i ON i.host_message_id = m.id JOIN evidence e ON e.id = i.evidence_id "
            "LEFT JOIN arrival a ON a.ingest_key = i.arrival_key "
            "WHERE m.kind = 'attachment' AND m.chat_id = ? AND m.id < ? AND m.created_at >= ? "
            "AND m.draft_checked = 1 AND m.draft_revision IS NULL AND m.cancelled_at IS NULL "
            "AND COALESCE(a.authenticated_subject, e.authenticated_subject) = ? AND e.id != ? "
            "AND NOT EXISTS (SELECT 1 FROM draft_page p JOIN draft r ON r.id = p.draft_id AND r.revision = p.revision "
            "WHERE p.evidence_id = e.id AND r.state IN ('open', 'building', 'done')) "
            "ORDER BY m.id, i.position",
            (
                int(row["chat_id"]),
                int(row["id"]),
                float(row["created_at"]) - LOOSE_SECONDS,
                str(person[0]),
                images[0].record_id,
            ),
        ).fetchall()
        records = [str(r["id"]) for r in rows if job_kind(r["kind"], r["mime"], r["original_name"]) == "image"]
        return tuple(dict.fromkeys(records))[-LOOSE_MAX:]

    def latest_document(self, chat_id: int, before: int | None = None) -> sqlite3.Row | None:
        """The chat's latest draft that is a document, changed less than an hour ago (older than draft `before`):
        the model ordered it, or a batch of it is still with the model (the review's I1: never an album the model said
        nothing of)."""
        row: sqlite3.Row | None = self.conn.execute(
            "SELECT * FROM draft d WHERE chat_id = ? AND id < ? AND state IN ('open', 'building', 'done') "
            "AND updated_at >= ? AND (ordered IS NOT NULL OR EXISTS (SELECT 1 FROM host_message m WHERE m.draft_id = "
            "d.id AND m.draft_revision IS NOT NULL AND m.answered_at IS NULL AND m.cancelled_at IS NULL "
            "AND m.missed_at IS NULL)) ORDER BY id DESC LIMIT 1",
            (chat_id, before if before is not None else 2**62, self.clock() - OFFER_SECONDS),
        ).fetchone()
        return row

    def _draft(self, row: sqlite3.Row) -> Draft | None:
        """The draft the batch's images made, at the revision they made, with the chat's document they may continue;
        or the one its photo is offered to, as it is now."""
        if row["draft_id"] is None:
            return None
        draft = self.conn.execute("SELECT * FROM draft WHERE id=?", (int(row["draft_id"]),)).fetchone()
        made = row["draft_revision"] is not None
        revision = int(row["draft_revision"]) if made else int(draft["revision"])
        previous = self.latest_document(int(draft["chat_id"]), int(draft["id"])) if made else None
        return Draft(
            int(draft["id"]),
            self._draft_records(int(draft["id"]), revision),
            revision,
            made,
            draft["state"] == "open" and draft["revision"] == revision and draft["ordered"] is None,
            str(draft["state"]),
            None
            if previous is None
            else Draft(
                int(previous["id"]),
                self._draft_records(int(previous["id"]), int(previous["revision"])),
                int(previous["revision"]),
                made=False,
            ),
            draft["closed_reason"],
        )

    def _draft_records(self, draft_id: int, revision: int) -> tuple[str, ...]:
        return tuple(
            str(page[0])
            for page in self.conn.execute(
                "SELECT evidence_id FROM draft_page WHERE draft_id=? AND revision=? ORDER BY position",
                (draft_id, revision),
            )
        )

    def channel_digests(self, row: sqlite3.Row) -> list[tuple[str, int]]:
        """The digest of a handed-over row's text. After a Core restart it comes from the journal, which
        keeps the update Core rebuilt for it."""
        kept = self.digests.get(int(row["id"]))
        if kept is not None:
            return kept
        message = (self.journal.get(int(row["source_update_id"])) or {}).get("message") or {}
        text = message.get("text")
        if not isinstance(text, str):
            return []
        self._remember(int(row["id"]), [text_digest(text)])
        return self.digests[int(row["id"])]

    def handed_over(self, host_message_id: int, text: str) -> None:
        """OpenClaw read the message itself and runs its turn, so it counts as issued, with its text's digest for the
        run that answers it. Once per message."""
        now = self.clock()
        self.conn.execute(
            "INSERT INTO host_update(update_id, host_message_id, issued_at, acked_at) "
            "SELECT ?, ?, ?, ? WHERE NOT EXISTS (SELECT 1 FROM host_update WHERE host_message_id = ?)",
            (self._next_update_id(now), host_message_id, now, now, host_message_id),
        )
        self._remember(host_message_id, [text_digest(text)])

    def _next_update_id(self, now: float) -> int:
        last = self.conn.execute("SELECT COALESCE(MAX(update_id), 0) FROM host_update").fetchone()[0]
        return max(int(last) + 1, int(now))

    def _known(self, record: str) -> str:
        """#1058: the day, and the facts this record may give a new value of."""
        row = self.conn.execute("SELECT space_id FROM evidence WHERE id = ?", (record,)).fetchone()
        if self.knowledge is None or row is None:
            return ""
        pages = self.conn.execute("SELECT text FROM evidence_text WHERE evidence_id = ? ORDER BY page", (record,))
        text = "\n".join(str(page["text"]) for page in pages)
        return known.for_the_reader(self.knowledge, record, str(row["space_id"]), text)

    def background_text(self, host_message_id: int) -> str | None:
        """A background unit's text (a reading, an extraction, an imported group, a reminder or a Monday summary), as
        Core hands it to the gateway's agent RPC (1b-4); None otherwise."""
        if self.link_text is not None and (page := self.link_text(host_message_id)) is not None:  # #737
            return page
        reading = self.conn.execute(
            "SELECT evidence_id, page FROM reading WHERE host_message_id=?", (host_message_id,)
        ).fetchone()
        if reading is not None:
            return reading_text(str(reading["evidence_id"]), int(reading["page"]))
        extraction = self.conn.execute(  # stage 3b: a background turn is a reading or an extraction
            "SELECT evidence_id FROM extraction WHERE host_message_id=?", (host_message_id,)
        ).fetchone()
        if extraction is not None:
            listing = None
            if self.workflows_listing is not None:  # stage 5: the sender's document workflows
                sender = self.conn.execute(
                    "SELECT authenticated_subject FROM evidence WHERE id = ?", (extraction["evidence_id"],)
                ).fetchone()
                listing = None if sender is None else self.workflows_listing(str(sender[0]))
            return extraction_text(str(extraction["evidence_id"]), listing, self._known(str(extraction["evidence_id"])))
        group = self.conn.execute(  # #412: or an imported group's photos
            "SELECT id FROM import_group WHERE host_message_id=?", (host_message_id,)
        ).fetchone()
        if group is not None:
            from .arrange import arrange_text

            return arrange_text(self.conn, int(group["id"]))
        words = self.conn.execute(  # 2026-12-18: or a reminder message, in the model's words
            "SELECT id FROM reminder_words WHERE host_message_id=?", (host_message_id,)
        ).fetchone()
        if words is not None and self.reminder_text is not None:
            return self.reminder_text(int(words["id"]))
        filed = self.conn.execute(  # bills PR 2a: or a record's filing
            "SELECT extraction_id, evidence_id FROM filing WHERE host_message_id=?", (host_message_id,)
        ).fetchone()
        if filed is not None:
            if self.filing_text is not None:
                return self.filing_text(int(filed["extraction_id"]))
            return str(filed["evidence_id"])
        week = self.conn.execute(  # stage 4b part 3: or a Monday summary
            "SELECT id FROM week_summary WHERE host_message_id=?", (host_message_id,)
        ).fetchone()
        if week is not None and self.week_text is not None:
            return self.week_text(int(week["id"]))
        nudge = self.conn.execute(  # bills PR 2b: or a morning's bill nudge
            "SELECT id FROM bill_nudge WHERE host_message_id=?", (host_message_id,)
        ).fetchone()
        if nudge is not None and self.nudge_text is not None:
            return self.nudge_text(int(nudge["id"]))
        news = self.conn.execute(  # #1148: or what is new after an upgrade
            "SELECT id FROM news_unit WHERE host_message_id=?", (host_message_id,)
        ).fetchone()
        if news is not None and self.news_text is not None:
            return self.news_text(int(news["id"]))
        look = self.conn.execute(  # #627: or a look through a member's notes
            "SELECT id FROM note_look WHERE host_message_id=?", (host_message_id,)
        ).fetchone()
        if look is not None and self.forget_text is not None:
            return self.forget_text(int(look["id"]))
        day = self.conn.execute(  # #1031: or a member's own sentences of a day
            "SELECT id FROM day_note WHERE host_message_id=?", (host_message_id,)
        ).fetchone()
        if day is not None and self.day_text is not None:
            return self.day_text(int(day["id"]))
        return None if self.step_text is None else self.step_text(host_message_id)  # #638: or a step of the rounds

    def _message(self, row: sqlite3.Row) -> dict[str, Any] | None:
        """The issued message: message_id, from, chat, date and text, nothing else (spec 4.5)."""
        sender_id = int(row["sender_id"])
        if row["kind"] == "reading":
            background = self.background_text(int(row["id"]))
            if background is None:  # superseded by a newer attempt
                return None
            name, text = READING_NAME, background
        elif row["kind"] == "attachment":
            member = self.members.get(sender_id)
            if member is None:
                return None
            joined = list(self.conn.execute("SELECT * FROM host_message WHERE joined_to=? ORDER BY id", (row["id"],)))
            name, text = member.name, self._attachment_text(row, bool(joined))
            first = self.conn.execute(
                "SELECT COALESCE(a.update_id, e.update_id) FROM host_message_item i "
                "JOIN evidence e ON e.id = i.evidence_id LEFT JOIN arrival a ON a.ingest_key = i.arrival_key "
                "WHERE i.host_message_id = ? ORDER BY i.position LIMIT 1",
                (row["id"],),
            ).fetchone()
            update = None if first is None else self.journal.get(int(first[0]))
            text = self._with_chain(int(row["chat_id"]), (update or {}).get("message") or {}, member, text)
            if joined:  # texts sent with the files, in their place (#198)
                # by message id: a text held for the files (#342) has a row older than theirs, made by the file loop
                own = int(row["message_id"]) % PART_STRIDE
                before = [self._text(part, member, True) for part in joined if int(part["message_id"]) < own]
                after = [self._text(part, member, True) for part in joined if int(part["message_id"]) > own]
                text = "\n\n".join(part for part in (*before, text, *after) if part is not None)
            if self.knowledge is not None:
                for item in self.conn.execute(
                    "SELECT e.id, e.space_id FROM host_message_item i JOIN evidence e ON e.id = i.evidence_id "
                    "WHERE i.host_message_id = ? ORDER BY i.position",
                    (row["id"],),
                ):
                    self.knowledge.disclose(
                        person=member.person_id,
                        run_id=None,
                        tool="served",
                        kind="record",
                        item=str(item[0]),
                        space=str(item[1]),
                    )
        else:
            member = self.members.get(sender_id)
            if member is None:
                return None
            parts = [row, *self.conn.execute("SELECT * FROM host_message WHERE joined_to=? ORDER BY id", (row["id"],))]
            closed = len(parts) > 1  # in a burst every forward is closed by a mark
            texts = [part for part in (self._text(part, member, closed) for part in parts) if part is not None]
            if not texts:
                return None
            name, text = member.name, "\n\n".join(texts)
        person = {"id": sender_id, "is_bot": False, "first_name": name}
        return {
            "message_id": int(row["message_id"]),
            "from": person,
            "chat": {"id": sender_id, "type": "private", "first_name": name},  # a private chat's id is its person's
            "date": int(row["date"]),
            "text": text,
        }

    def served_text(self, row: sqlite3.Row, *, unsure: bool = False) -> str | None:
        """#550: one text as a turn of its own gets it, its chain first; a sender Core does not know gets none.
        `unsure`: whether it was forwarded is not known (#581)."""
        member = self.members.get(int(row["sender_id"]))
        return self._text(row, member, unsure=unsure) if member is not None else None

    def _text(self, row: sqlite3.Row, member: Member, closed: bool = False, unsure: bool = False) -> str | None:
        """One text as the model gets it: marked when forwarded (between Core's marks within a burst), after the
        chain it replies to."""
        if row["source_update_id"] is None:
            return None
        update = self.journal.get(int(row["source_update_id"])) or {}
        original = (update.get("message") or {}).get("text")
        if "callback_query" in update:  # a quick answer pressed: the person's message with its text
            from .answers import answer_text

            original = answer_text(self.conn, update["callback_query"])
        if not isinstance(original, str):
            return None
        text = clean(original)  # no text a person writes or forwards can hold a mark of Core's
        if not text.strip():
            return text
        if unsure:
            text = f"{UNSURE_MARK}\n{text}"
        elif row["forwarded"]:
            text = f"{FORWARD_BEGIN}\n{text}\n{FORWARD_END}" if closed else f"{FORWARDED_MARK}\n{text}"
        return self._with_chain(int(row["chat_id"]), update.get("message") or {}, member, text)

    def _with_chain(self, chat_id: int, message: dict[str, Any], member: Member, text: str) -> str:
        """The served text after the chain the message replies to, if any; the chain's records go into the log of
        what the person's turn was given."""
        if self.replies is None:
            return text
        links = self.replies.links(chat_id, message)
        block = self.replies.render(chat_id, message) if links else None
        if block is None:
            return text
        if self.knowledge is not None:
            for link in links:
                if link.record is None:
                    continue
                space = self.conn.execute("SELECT space_id FROM evidence WHERE id = ?", (link.record,)).fetchone()
                self.knowledge.disclose(
                    person=member.person_id,
                    run_id=None,
                    tool="served",
                    kind="record",
                    item=link.record,
                    space=str(space[0]) if space is not None else "shared",
                )
        return f"{block}\n{text}"

    # ---- conversations -------------------------------------------------------------------------------------------
    def unanswered(
        self, chat_id: int, sender_id: int | None = None, exclude: Collection[int] = ()
    ) -> list[sqlite3.Row]:
        """The issued messages of a chat that have no answer yet, oldest first."""
        rows: list[sqlite3.Row] = self.conn.execute(
            "SELECT m.* FROM host_message m JOIN host_update u ON u.host_message_id = m.id "
            "WHERE m.chat_id=? AND m.answered_at IS NULL AND m.missed_at IS NULL ORDER BY m.id",
            (chat_id,),
        ).fetchall()
        return [
            row for row in rows if (sender_id is None or row["sender_id"] == sender_id) and row["id"] not in exclude
        ]

    # ---- notices -------------------------------------------------------------------------------------------------
    def waiting_chats(self) -> list[int]:
        """Chats whose messages wait for the host."""
        rows = self.conn.execute(
            "SELECT DISTINCT m.chat_id FROM host_message m LEFT JOIN host_update u ON u.host_message_id = m.id "
            f"WHERE {WAITS_OR_CUT} ORDER BY m.chat_id",
            self._cut(),
        ).fetchall()
        return [int(row[0]) for row in rows]

    def _cut(self) -> tuple[bool, float]:
        """WAITS_OR_CUT's parameters."""
        return self.stopped(), self.clock() - 86_400

    def _new_since_notice(self, chat_id: int, kind: str) -> bool:
        """Whether a message of the chat waits that came after its last notice of this kind (#418)."""
        row = self.conn.execute(
            "SELECT MAX(m.created_at) > COALESCE((SELECT sent_at FROM host_notice WHERE chat_id = ? AND kind = ?), -1) "
            "FROM host_message m LEFT JOIN host_update u ON u.host_message_id = m.id "
            f"WHERE m.chat_id = ? AND {WAITS_OR_CUT}",
            (chat_id, kind, chat_id, *self._cut()),
        ).fetchone()
        return bool(row[0])

    def claim_notice(self, chat_id: int, kind: str) -> bool:
        """Whether a fixed notice of this kind may go to the chat now, at most once per ten minutes (spec 4.6).
        One statement, so it composes with the caller's transaction."""
        cursor = self.conn.execute(
            "INSERT INTO host_notice(chat_id, kind, sent_at) VALUES (?, ?, ?) "
            "ON CONFLICT(chat_id, kind) DO UPDATE SET sent_at=excluded.sent_at "
            "WHERE excluded.sent_at - host_notice.sent_at >= ?",
            (chat_id, kind, self.clock(), NOTICE_EVERY_SECONDS),
        )
        return cursor.rowcount == 1

    def notice_since(self, chat_id: int, kind: str, since: float) -> bool:
        """The same for a notice that is said once: whether the chat has had none of this kind since then."""
        cursor = self.conn.execute(
            "INSERT INTO host_notice(chat_id, kind, sent_at) VALUES (?, ?, ?) "
            "ON CONFLICT(chat_id, kind) DO UPDATE SET sent_at=excluded.sent_at WHERE host_notice.sent_at < ?",
            (chat_id, kind, self.clock(), since),
        )
        return cursor.rowcount == 1

    def closed_reply(
        self, outbox: Outbox, text: str, chat_id: int, written: int, message_id: int, thread: int | None
    ) -> bool:
        """#557: the fixed reply to a chat whose message waits at Telegram while OpenClaw's channel is closed: once for
        what waits (`written`: when its newest message was sent), and at most every ten minutes. Its own kind of
        notice: a pause that comes after is another matter, and says so itself."""
        with transaction(self.conn):
            last = self.conn.execute(
                "SELECT sent_at FROM host_notice WHERE chat_id = ? AND kind = 'closed'", (chat_id,)
            ).fetchone()
            if (last is not None and written <= last[0]) or not self.claim_notice(chat_id, "closed"):
                return False
            return outbox.enqueue_text(f"closed:{chat_id}:{message_id}", chat_id, text, message_id, thread=thread)

    def send_hold_replies(self, outbox: Outbox, text: str) -> int:
        """While the host is on hold, a chat with waiting text gets the fixed reply (spec 4.6): once for what waits,
        in a later hold too, again only when a new message came since, and at most every ten minutes (#418)."""
        sent = 0
        for chat_id in self.waiting_chats():
            with transaction(self.conn):
                if not self._new_since_notice(chat_id, "hold"):
                    continue
                if self.claim_notice(chat_id, "hold"):
                    outbox.enqueue_text(f"hold:{chat_id}:{self.clock():.3f}", chat_id, text)
                    sent += 1
        return sent
