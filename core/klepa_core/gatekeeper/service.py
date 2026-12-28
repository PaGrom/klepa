"""Gatekeeper: Core owns the family bot (docs/architecture.md: Intake, D33).

Members' text goes to the model (docs/architecture.md: Host interface). Commands, attachments and everything else stay
with Core.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .. import blocked, papers
from ..aio import sleep_or_stop, until_stopped
from ..alerts import Alerts
from ..botapi import CLOUD_MAX_BYTES, LOCAL_MAX_BYTES
from ..buttons import button_id
from ..config import Config, Member
from ..events import EventLog, utc_now_iso
from ..evidence import EvidenceStore, IncomingFile, ingest_key
from ..host.queue import PART_STRIDE, HostQueue
from ..journal import InboundJournal
from ..processing.jobs import Jobs, job_kind
from ..spaces import decide_space, is_private_caption
from ..telegram.client import (
    Ambiguous,
    BadRequest,
    BotApi,
    Conflict,
    DownloadFailed,
    NotSent,
    TooManyRequests,
    Unauthorized,
)
from ..topics import SERVICE, Topics
from .attachments import Attachments
from .intake import Classified, classify
from .outbox import Outbox
from .receipts import ReceiptBatcher

SERVICE_GRACE_SECONDS = 5.0  # at stop, the service part's update in hand may finish
# Channel mode (v3 1b-5): a file Core took from OpenClaw at dispatch, kept in its own folder under its update's id.
CHANNEL_FILE = "channel:"
OVERSIZE_FILE = "oversize:"  # channel mode (#364): a file OpenClaw could not take, over the own server's 2000 MB
# #657: the album of a file whose raw update could not be read: the key of its own dispatch, never one of Telegram's
UNREAD_ALBUM = "channel:"
CLOCKS_APART_SECONDS = 3600  # Telegram's clock and this Mac's
ALBUM_SECONDS = 1  # Telegram gives an album's parts one time; a second for one that falls between two
MAX_FILE_ATTEMPTS = 5  # failed downloads or saves of one file before the sender is asked to send it again
CONFLICT_RETRY_SECONDS = 30.0  # after Telegram said another getUpdates holds the bot
# Conflicts in a row before the owner is told (~2 minutes): one right after a poll the network dropped is Core's own
# request Telegram still holds (the owner's alert of 2026-12-02); conflicts that go on mean another program polls.
CONFLICT_ALERT_AFTER = 4


LOCAL_GET_FILE_SECONDS = 900.0  # a 2 GB file, fetched by an own Bot API server before its getFile answers


class Gatekeeper:
    def __init__(
        self,
        cfg: Config,
        api: BotApi,
        journal: InboundJournal,
        store: EvidenceStore,
        outbox: Outbox,
        batcher: ReceiptBatcher,
        events: EventLog,
        *,
        copy_interval: float = 5.0,
        retry_seconds: float = 30.0,
        alerts: Alerts | None = None,
        host: HostQueue | None = None,
        jobs: Jobs | None = None,
        attachments: Attachments | None = None,
    ) -> None:
        self.cfg = cfg
        self.api = api
        self.journal = journal
        # the HOLD of restore (stage 4c part 4B): updates are only journalled, and this answers them
        self.holding: Callable[[int, dict[str, Any]], Awaitable[None]] | None = None
        self.store = store
        self.outbox = outbox
        self.batcher = batcher
        self.events = events
        self.copy_interval = copy_interval
        self.retry_seconds = retry_seconds
        self.alerts = alerts
        self.host = host
        self.jobs = jobs  # None: the installation reads no attachment (no [processing])
        self.attachments = attachments  # with a host: interim answers and cancel (spec 6.1 items 4-6)
        self._album_alerted: set[tuple[int, str]] = set()
        self.members: dict[int, Member] = cfg.members_by_telegram_id()
        self._retry_at: dict[int, float] = {}
        self._retry_chat: dict[int, int] = {}  # update id -> its chat, while its file waits to be fetched again
        self._behind: dict[int, int | None] = {}  # updates that wait behind a retry of their chat: update id -> chat
        self._attempts: dict[int, int] = {}
        self.on_kept: Callable[[str], None] | None = None  # #986: a record took a sending: a question of it may be over
        self.topics: Topics | None = None  # the family bot's tabs, when Telegram has them on
        self.channel_files: Path | None = None  # the files Core took from OpenClaw, until it keeps them
        # one-bot mode (2026-12-13): the service part takes the owner's System tab, replies to its messages and
        # presses of its buttons; none of it reaches the model
        self.service: Callable[[dict[str, Any]], Awaitable[None]] | None = None
        self._owner_id = next((m.telegram_id for m in cfg.members if m.role == "owner"), None)
        self._serving: dict[int, asyncio.Task[None]] = {}  # the service part's updates being handled, by update id
        self._last_served: asyncio.Task[None] | None = None  # each waits for the one before: answers keep their order
        self._service_failure: BaseException | None = None  # raised by poll_forever: Core stops, launchd starts it
        self._service_failed = asyncio.Event()

    async def process_pending(self) -> None:
        """Finish journaled updates left 'new' by a crash or a failed attempt. A file taken at dispatch is
        process_taken's: a large one would hold the first dispatches after a start (#346)."""
        now = time.monotonic()
        for update_id, update in self.journal.pending():
            if taken_at_dispatch(update):
                continue
            if self.batcher.has_update(update_id) or self._retry_at.get(update_id, 0.0) > now:
                continue
            if self.journal.state(update_id) != "new":  # the other loop took it meanwhile
                continue
            await self.process(update_id, update)

    async def process_taken(self) -> None:
        """The files Core took (1b-5) at dispatch, kept off the dispatch, which OpenClaw waits for only
        5 s. In the messages' order, an album's parts after its first; one waiting for its retry is passed over."""
        now = time.monotonic()
        taken = [(update_id, update) for update_id, update in self.journal.pending() if taken_at_dispatch(update)]
        # by message, not by update id: an album's later parts have synthetic ids, below its first part's; a part's
        # message id is its message's plus its index times PART_STRIDE (re-review of 1b-5, N3)
        taken.sort(
            key=lambda item: divmod(int((item[1].get("message") or {}).get("message_id") or 0), PART_STRIDE)[::-1]
        )
        for update_id, update in taken:
            if self.batcher.has_update(update_id) or self._retry_at.get(update_id, 0.0) > now:
                continue
            if self.journal.state(update_id) == "new":
                await self.process(update_id, update)

    def waiting(self) -> list[int]:
        """The updates no dispatch brings again and whose time has come: a file Core fetches itself whose retry is due,
        and what waited behind a chat's retry that is over. A file taken at dispatch is process_taken's."""
        now = time.monotonic()
        due = {u for u, at in self._retry_at.items() if at <= now and not taken_at_dispatch(self.journal.get(u) or {})}
        free = {u for u, chat in self._behind.items() if not self._behind_a_retry(u, chat)}
        return sorted(due | free)

    async def process_waiting(self) -> None:
        """Take them in order; what one lets go on is taken in the same pass."""
        taken: set[int] = set()
        while due := [update_id for update_id in self.waiting() if update_id not in taken]:
            update_id = due[0]
            taken.add(update_id)
            self._behind.pop(update_id, None)
            if self.journal.state(update_id) != "new":
                self._settled(update_id)  # settled another way: nothing of it waits
            elif not self.batcher.has_update(update_id):
                await self.process(update_id, self.journal.get(update_id) or {})

    def _is_answer(self, c: Classified) -> bool:
        return self.attachments is not None and self.attachments.is_answer(c)

    def _for_service(self, update: dict[str, Any]) -> bool:
        """The owner's update in the owner's chat that belongs to the service part (one-bot mode)."""
        if self.service is None or self._owner_id is None:
            return False
        owner, conn = self._owner_id, self.outbox.conn
        press = update.get("callback_query")
        if isinstance(press, dict):
            chat = ((press.get("message") or {}).get("chat") or {}).get("id")
            if (press.get("from") or {}).get("id") != owner or chat != owner:
                return False
            row = conn.execute(
                "SELECT 1 FROM button_action b JOIN outbound o ON o.idempotency_key = b.outbound_key "
                "WHERE b.id = ? AND o.bot = 'service'",
                (button_id(press.get("data")),),
            ).fetchone()
            return row is not None
        msg = update.get("message")
        if not isinstance(msg, dict) or (msg.get("from") or {}).get("id") != owner:
            return False
        if (msg.get("chat") or {}).get("id") != owner:
            return False
        thread = msg.get("message_thread_id")
        if msg.get("is_topic_message") is True and isinstance(thread, int) and self.topics is not None:
            return self.topics.purpose_of(owner, thread) == SERVICE or self._replies_to_service(owner, msg)
        return self._replies_to_service(owner, msg)

    def _replies_to_service(self, owner: int, msg: dict[str, Any]) -> bool:
        conn = self.outbox.conn
        reply = msg.get("reply_to_message") or {}
        replied = reply.get("message_id")
        if not isinstance(replied, int):
            return False
        if (reply.get("from") or {}).get("is_bot") is True:  # one of no record: the watchdog's, say (review's I1)
            mark = self.cfg.locale.service_text("service_mark")
            text = reply.get("text")
            if isinstance(text, str) and text.startswith(mark):
                return True
            thread = reply.get("message_thread_id")
            if isinstance(thread, int) and self.topics is not None and self.topics.purpose_of(owner, thread) == SERVICE:
                return True
        row = conn.execute(
            "SELECT 1 FROM outbound WHERE bot = 'service' AND chat_id = ? AND telegram_message_id = ?", (owner, replied)
        ).fetchone()
        return row is not None

    def _to_service(self, update_id: int, update: dict[str, Any]) -> None:
        """Handed over, not awaited: a status probes the disk and pmset, and the family's updates and presses
        do not wait for it; the other loop never takes the same update meanwhile (#232 M1, M2)."""
        if update_id not in self._serving:
            self.journal.mark(update_id, "new", "service")  # the status it may ask for is no word from the family
            task = asyncio.create_task(self._serve(update_id, update, self._last_served))
            self._serving[update_id] = self._last_served = task

    async def _serve(self, update_id: int, update: dict[str, Any], before: asyncio.Task[None] | None) -> None:
        assert self.service is not None
        try:
            if before is not None:
                await asyncio.wait({before})
            if self._owner_id is not None and blocked.clear(self.outbox.conn, self._owner_id):  # #232 M6
                self.events.log("member_unblocked_bot", {"person": "owner", "by": "service"})
            try:
                await self.service(update)
            except Exception as exc:  # the service part's failure never holds up the family's updates
                self.events.log("service_failed", {"update_id": update_id, "error": type(exc).__name__})
            self.journal.mark(update_id, "done", "service")
        except asyncio.CancelledError:  # a stop: a press whose button was taken took effect, and served again at the
            if self._press_taken(update):  # next start it would read "button expired" (#238)
                self.journal.mark(update_id, "done", "service_cancelled")
            raise
        except Exception as exc:  # the journal or the database: as when the poller itself fails, Core stops
            self.events.log("service_unsettled", {"update_id": update_id, "error": type(exc).__name__})
            self._service_failure = exc
            self._service_failed.set()
        finally:
            self._serving.pop(update_id, None)

    def _press_taken(self, update: dict[str, Any]) -> bool:
        """The update is a press of a button already used."""
        used = self.outbox.conn.execute(
            "SELECT 1 FROM button_action WHERE id = ? AND used_at IS NOT NULL",
            (button_id((update.get("callback_query") or {}).get("data")),),
        ).fetchone()
        return used is not None

    async def process(self, update_id: int, update: dict[str, Any]) -> None:
        if self._for_service(update):
            self._to_service(update_id, update)
            return
        c = classify(update, self.members)
        own_chat = c.person_id is not None and c.from_id is not None and c.chat_id == c.from_id
        if own_chat and blocked.clear(self.outbox.conn, c.from_id or 0):  # she wrote to the bot: it reaches her again
            self.events.log("member_unblocked_bot", {"person": c.person_id, "by": "message"})
        if self._unknown_topic(update_id, c):
            return
        if c.action not in ("ignore", "reject", "press") and self._behind_a_retry(update_id, c.chat_id):
            self._behind[update_id] = c.chat_id  # stays 'new' until the chat's earlier file is settled
            return  # (spec 6.1 item 5): process_waiting takes it
        if c.action == "ignore":
            self.events.log("update_ignored", {"update_id": update_id, "reason": c.reason})
            self.journal.mark(update_id, "done", c.reason)
        elif c.action == "reject":
            self.events.log("update_rejected", {"update_id": update_id, "reason": c.reason, "from_id": c.from_id})
            self.journal.mark(update_id, "rejected", c.reason)
        elif c.action == "command":
            self._reply(update_id, c, "start" if c.command == "start" else "no_commands")
        elif c.action == "press":
            await self._press(update_id, c)
        elif c.action == "text":
            self._text_for_host(update_id, c)
        elif c.action == "unsupported":
            if is_private_caption(
                c.caption, self.cfg.private_keywords
            ):  # its file is not kept, its word still is (#657)
                self._space_for(c)
                self._tell_left_shared(c)
            self._reply(update_id, c, "unsupported")
        else:
            await self._ingest(update_id, c)

    def _unknown_topic(self, update_id: int, c: Classified) -> bool:
        """A message in a tab Core did not make, or forgot, is never the model's: a fixed answer goes there instead
        (docs/architecture.md: Topics)."""
        if self.topics is None or c.thread_id is None or c.chat_id is None or c.message_id is None:
            return False
        if c.action in ("ignore", "reject", "press") or not self.topics.tabs(c.chat_id):  # no tabs there (#393)
            return False
        if self.topics.purpose_of(c.chat_id, c.thread_id) in self.topics.names:  # a System tab after one-bot mode
            return False  # is not one (the final review's I2)
        self.outbox.enqueue_text(
            f"topic:{c.chat_id}:{c.message_id}",
            c.chat_id,
            self.cfg.locale.text("topic_unknown").format(tab=self.cfg.locale.text("topic_chat")),
            reply_to=c.message_id,
            thread=c.thread_id,
        )
        self.events.log("unknown_topic", {"update_id": update_id})
        self.journal.mark(update_id, "done", "unknown_topic")
        return True

    def _behind_a_retry(self, update_id: int, chat_id: int | None) -> bool:
        """An earlier update of this chat waits to keep its file again, or waits behind one: nothing of the chat may
        overtake it."""
        earlier = (*self._retry_chat.items(), *self._behind.items())
        return any(chat == chat_id and waits < update_id for waits, chat in earlier)

    def _settled(self, update_id: int) -> None:
        """The update's file was stored, refused or given up: the chat's later updates go on."""
        self._retry_at.pop(update_id, None)
        self._retry_chat.pop(update_id, None)
        self._attempts.pop(update_id, None)

    def _reply(self, update_id: int, c: Classified, text_key: str) -> None:
        assert c.chat_id is not None
        assert c.message_id is not None
        self.outbox.enqueue_text(
            f"reply:{c.chat_id}:{c.message_id}", c.chat_id, self.cfg.locale.text(text_key), reply_to=c.message_id
        )
        self.journal.mark(update_id, "done")

    async def _press(self, update_id: int, c: Classified) -> None:
        """A press of Core's button: handled at once, past the chat's queue (spec 6.1 item 6)."""
        if self.attachments is not None:
            if c.chat_id is not None and self._is_answer(c):
                self.batcher.flush(
                    c.chat_id
                )  # the person's message: the chat's open batch came first (spec 6.1 item 5)
            await self.attachments.press(c, update_id)
        self.journal.mark(update_id, "done")

    def _text_for_host(self, update_id: int, c: Classified) -> None:
        assert c.chat_id is not None
        assert c.message_id is not None
        self.batcher.flush(c.chat_id)  # a voice note sent just before is one the word may cancel
        word = self.attachments is not None and not c.forwarded  # a forwarded "stop" is someone else's word
        if (
            word
            and self.attachments is not None
            and self.attachments.cancel_word(c.chat_id, c.message_id, c.text or "", c.thread_id)
        ):
            self.events.log("cancel_word", {"update_id": update_id})
            self.journal.mark(update_id, "done", "cancel")
            return
        self._to_host(update_id, c)

    def _to_host(self, update_id: int, c: Classified) -> None:
        assert self.host is not None
        assert c.chat_id is not None
        assert c.message_id is not None
        assert c.from_id is not None
        self.batcher.flush(c.chat_id)  # the chat's open batch came first: its message must too (spec 6.1 item 5)
        self.host.enqueue(
            update_id, c.chat_id, c.message_id, c.from_id, c.date or int(time.time()), forwarded=c.forwarded
        )
        self.journal.mark(update_id, "done")

    def _space_for(self, c: Classified) -> str:
        """The caption decides the space (D32). Telegram puts an album's caption on one of its items,
        so a private caption on any item of an album makes the whole album personal."""
        assert c.person_id is not None
        assert c.chat_id is not None
        personal = f"personal:{c.person_id}"
        space_id = decide_space(c.caption, c.person_id, self.cfg.default_space, self.cfg.private_keywords)
        if c.media_group_id is None:
            return space_id
        albums = self._albums_of(c)
        if space_id != personal and (
            self._album_caption_is_private(c)
            or any(personal in self.store.album_spaces(c.chat_id, album) for album in albums)
        ):
            space_id = personal
        if space_id == personal:
            for album in albums:
                self.store.move_album(c.chat_id, album, personal)
                copied = self.store.album_copied_count(c.chat_id, album)
                if copied and self.alerts is not None and (c.chat_id, album) not in self._album_alerted:
                    self._album_alerted.add((c.chat_id, album))
                    self.alerts.raise_("album_private_after_copy", count=copied)
        return space_id

    def _albums_of(self, c: Classified) -> list[str]:
        """The albums this item is of, its own first. #657: an item whose raw update could not be read does not know
        its album (UNREAD_ALBUM). Telegram gives an album's items one time, so it may be of any album the person sent
        then, and any of them may have its private caption: they are all kept as private as the most private one."""
        if c.media_group_id is None or c.chat_id is None:
            return []
        mine = c.media_group_id
        if c.date is None:
            return [mine]
        then = self.store.albums_sent(c.chat_id, c.date - ALBUM_SECONDS, c.date + ALBUM_SECONDS)
        return [mine, *(album for album in then if album != mine and _may_be_one(album, mine))]

    def _tell_left_shared(self, c: Classified) -> None:
        """A private caption that came too late for some of its album (copied, or merged into a document the family
        has): the person is told how many of the files the family still sees (#657)."""
        if c.chat_id is None or c.message_id is None or not is_private_caption(c.caption, self.cfg.private_keywords):
            return
        left = self.store.albums_left_shared(c.chat_id, self._albums_of(c))
        if left:
            self.outbox.enqueue_text(
                f"left_shared:{c.chat_id}:{c.message_id}",
                c.chat_id,
                self.cfg.locale.text("album_left_shared").format(count=left),
                reply_to=c.message_id % PART_STRIDE,
                thread=c.thread_id,
            )

    def _album_caption_is_private(self, c: Classified) -> bool:
        """Look at every journaled item of the album: one not kept yet, and one whose file was lost or could not be
        taken, too. None came before it was sent, but for a clock that is off."""
        since = datetime.fromtimestamp(max(0, (c.date or 0) - CLOCKS_APART_SECONDS), UTC).strftime("%Y-%m-%dT%H:%M:%S")
        for update in self.journal.received_since(since):
            msg = update.get("message") or {}
            album, sent = msg.get("media_group_id"), msg.get("date")
            if (
                album is None
                or (msg.get("chat") or {}).get("id") != c.chat_id
                or not is_private_caption(msg.get("caption"), self.cfg.private_keywords)
            ):
                continue
            together = c.date is not None and sent is not None and abs(sent - c.date) <= ALBUM_SECONDS
            if album == c.media_group_id or (together and _may_be_one(album, str(c.media_group_id))):
                return True
        return False

    def _ready_to_copy(self, row: Any) -> bool:
        """Copy only closed batches, and album items only after the album has been quiet for a while:
        until then a late item may still carry a private caption (#15). A record Core made from others came in no
        batch: it waits for its sources' albums (stage 2c-2)."""
        if row["channel"] == "core":
            return bool(self.store.derived_ready(row, self.cfg.album_quiet_seconds))
        if row["channel"] == "vault":  # the old Klepa's original (stage 3c): no batch, no album, no update
            return True
        if row["channel"] == "mail":  # #986: theirs from their mail; until they said whose it is it goes nowhere
            return not papers.waits(self.store.conn, str(row["id"]))
        if row["documents_path"] is not None:  # it was let through once and goes to another folder now (#1032)
            return True
        if self.journal.state(row["update_id"]) != "done":
            return False
        if row["media_group_id"] is None:
            return True
        last = self.store.album_last_received(row["chat_id"], row["media_group_id"])
        return last is not None and time.time() - last >= self.cfg.album_quiet_seconds

    def _incoming(self, update_id: int, c: Classified, data: bytes, space_id: str) -> IncomingFile:
        att = c.attachment
        assert att is not None
        assert c.chat_id is not None
        assert c.message_id is not None
        assert c.person_id is not None
        return IncomingFile(
            update_id=update_id,
            chat_id=c.chat_id,
            message_id=c.message_id,
            message_date=c.date or int(time.time()),
            person_id=c.person_id,
            space_id=space_id,
            kind=att.kind,
            original_name=att.file_name,
            mime=att.mime,
            data=data,
            file_id=att.file_id,
            file_unique_id=att.file_unique_id,
            media_group_id=c.media_group_id,
            caption=c.caption,
            tags=("forwarded", "external") if c.forwarded else (),
        )

    async def _ingest(self, update_id: int, c: Classified) -> None:
        att = c.attachment
        assert att is not None
        assert c.chat_id is not None
        assert c.message_id is not None
        space_id = self._space_for(c)  # before the download: a failed download must not reopen the album
        self._tell_left_shared(c)
        if att.file_id.startswith(CHANNEL_FILE):
            await self._ingest_taken(update_id, c, space_id)
            return
        if att.file_id.startswith(OVERSIZE_FILE):
            self._too_large(update_id, c, space_id)
            return
        local = self.api.local_dir is not None  # an own Bot API server (#137): files up to 2 GB, from its disk
        limit = LOCAL_MAX_BYTES if local else self.cfg.max_file_bytes
        if att.file_size is not None and att.file_size > limit:
            self._too_large(update_id, c, space_id)
            return
        self.batcher.hold(c.chat_id)  # a slow download must not split an album in two
        source: Path | None = None
        data = b""
        try:
            if local and att.file_size is not None and att.file_size > CLOUD_MAX_BYTES:
                # the owner, 2026-12-05: intake waits for a big download, so the person hears why at once
                self.outbox.enqueue_text(
                    f"big:{c.chat_id}:{c.message_id}",
                    c.chat_id,
                    self.cfg.locale.text("big_file_downloading"),
                    reply_to=c.message_id,
                )
            info = await self.api.get_file(att.file_id, timeout=LOCAL_GET_FILE_SECONDS if local else 30)
            if local:
                source = self.api.local_file(str(info["file_path"]))
            else:
                data = await self.api.download(info["file_path"], self.cfg.max_file_bytes)
        except BadRequest as exc:
            self.batcher.release(c.chat_id)
            if "too big" in exc.description.lower():
                self._too_large(update_id, c, space_id)
                return
            self._give_up(update_id, c, f"getFile {exc.code}")
            return
        except (NotSent, Ambiguous, TooManyRequests, Unauthorized, DownloadFailed) as exc:
            self._retry_later(update_id, c, exc)
            return
        await self._keep(update_id, c, space_id, data, source)

    async def _ingest_taken(self, update_id: int, c: Classified, space_id: str) -> None:
        """Channel mode (1b-5): the file is already on Core's disk, taken from OpenClaw at dispatch. Nothing to fetch;
        a file gone from Core's folder will not come back."""
        att = c.attachment
        assert att is not None
        assert c.chat_id is not None
        source = None if self.channel_files is None else self.channel_files / att.file_id.removeprefix(CHANNEL_FILE)
        if source is None or not source.is_file() or source.is_symlink():
            assert c.message_id is not None
            if self.store.by_ingest_key(ingest_key(c.chat_id, c.message_id)) is None:
                self._give_up(update_id, c, "channel_file_missing")
                return
            # the store has it: Core stopped before its batch closed (#559), and the store gives its record back
            self.batcher.hold(c.chat_id)
            await self._keep(update_id, c, space_id, b"", None)
            return
        if source.stat().st_size > LOCAL_MAX_BYTES:
            source.unlink()
            self._too_large(update_id, c, space_id)
            return
        self.batcher.hold(c.chat_id)
        await self._keep(update_id, c, space_id, b"", source)

    async def _keep(self, update_id: int, c: Classified, space_id: str, data: bytes, source: Path | None) -> None:
        """The file is here: into the store, then its reading, then its batch."""
        att = c.attachment
        assert att is not None
        assert c.chat_id is not None
        assert c.message_id is not None
        try:
            # a document the space holds and that is settled takes this sending as an arrival (#62)
            incoming = self._incoming(update_id, c, data, space_id)
            if source is not None:
                incoming = dataclasses.replace(incoming, source=source)
            row = await self.store.ingest(incoming, self._ready_to_copy)
        except OSError as exc:  # a full or failing data disk: keep the update and try again later
            self._retry_later(update_id, c, exc)
            return
        if row["space_id"] == "shared":  # a private word that came while it was written (#657)
            self._space_for(c)
        if self.on_kept is not None:
            self.on_kept(str(row["id"]))
        if source is not None:
            with contextlib.suppress(OSError):  # the server's copy, or the one taken from OpenClaw: Core keeps its own
                source.unlink()
        self._settled(update_id)
        if self.jobs is not None:
            kind = job_kind(row["kind"], row["mime"], row["original_name"])
            # once per original, a crash before this made good at start; a known document read already is not read
            # again, and one whose reading failed or was cancelled is (#62)
            if kind is not None and not self.jobs.add(row["id"], kind):
                self.jobs.requeue(row["id"])
        arrival = self.store.arrival(ingest_key(c.chat_id, c.message_id))
        first = arrival["update_id"] if arrival is not None else row["update_id"]
        if first != update_id and self.journal.state(first) == "done":
            # The same message came again under a new update_id after its receipt was queued.
            self.batcher.release(c.chat_id)
            self.journal.mark(update_id, "done", "repeat")
            return
        self.batcher.add(c.chat_id, update_id, c.message_id, att.kind, row["id"])

    def _retry_later(self, update_id: int, c: Classified, exc: Exception) -> None:
        # The chat's batch stays held while the file waits for its next try: an album stays one message.
        assert c.chat_id is not None
        if isinstance(exc, (DownloadFailed, Ambiguous, OSError)):  # trouble with this file, not with the channel
            self._attempts[update_id] = self._attempts.get(update_id, 0) + 1
            if self._attempts[update_id] >= MAX_FILE_ATTEMPTS:
                self._give_up(update_id, c, type(exc).__name__)
                return
        # Type and errno only: an OSError's text carries a file path.
        self.events.log(
            "attachment_retry",
            {"update_id": update_id, "error": type(exc).__name__, "errno": getattr(exc, "errno", None)},
        )
        self._retry_at[update_id] = time.monotonic() + self.retry_seconds
        self._retry_chat[update_id] = c.chat_id

    def _give_up(self, update_id: int, c: Classified, reason: str) -> None:
        assert c.chat_id is not None
        assert c.message_id is not None
        self._settled(update_id)
        att = c.attachment
        if att is not None and att.file_id.startswith(CHANNEL_FILE) and self.channel_files is not None:
            with contextlib.suppress(OSError):  # the sender is asked to send it again: this copy is nobody's (#344)
                (self.channel_files / att.file_id.removeprefix(CHANNEL_FILE)).unlink()
        self.batcher.release(c.chat_id)  # the file will not come: the batch closes on what it has
        self.events.log("attachment_failed", {"update_id": update_id, "reason": reason})
        self.outbox.enqueue_text(
            f"failed:{c.chat_id}:{c.message_id}", c.chat_id, self.cfg.locale.text("failed"), reply_to=c.message_id
        )
        self.journal.mark(update_id, "failed", reason)

    def _too_large(self, update_id: int, c: Classified, space_id: str) -> None:
        assert c.attachment is not None
        assert c.chat_id is not None
        assert c.message_id is not None
        self._settled(update_id)
        self.store.record_too_large(self._incoming(update_id, c, b"", space_id), c.attachment.file_size)
        self.outbox.enqueue_text(
            f"too_large:{c.chat_id}:{c.message_id}",
            c.chat_id,
            self.cfg.locale.text("too_large_local" if self._own_server() else "too_large"),
            reply_to=c.message_id,
        )
        self.journal.mark(update_id, "done", "too_large")

    def _own_server(self) -> bool:
        """Files come from the own Bot API server, up to 2 GB: always, but in a test."""
        return self.channel_files is not None or self.api.local_dir is not None

    async def _fail_with_the_service_part(self, stop: asyncio.Event) -> None:
        """A failure around the service part's update (the journal, the database) goes up like the poller's own."""
        await until_stopped(stop, self._service_failed.wait())
        if self._service_failure is not None:
            raise self._service_failure

    async def _get_updates_or_stop(self, stop: asyncio.Event, offset: int | None) -> list[dict[str, Any]] | None:
        # Updates of a cancelled poll were not acknowledged; Telegram delivers them again.
        return await until_stopped(stop, self.api.get_updates(offset, self.cfg.poll_timeout_seconds))

    async def poll_forever(self, stop: asyncio.Event) -> None:
        """The restore hold's own intake (#279): OpenClaw does not run, so Core polls the family bot, journals what
        comes and answers it with `holding`; the journal's rest is taken after the hold (`ChannelIntake.settle`)."""
        try:
            # one fails, both stop and the failure goes up, as the single loop's did
            async with asyncio.TaskGroup() as loops:
                loops.create_task(self._poll(stop))
                loops.create_task(self._fail_with_the_service_part(stop))
        finally:  # a press that just left the HOLD still answers its button; the rest stays 'new' for the next start
            await self._drain_serving()

    async def serve_forever(self, stop: asyncio.Event) -> None:
        """OpenClaw polls, so no poller runs here; the service part's failures still stop Core, and its
        updates still finish at a stop, as poll_forever's do (review of 1b-3, I4)."""
        try:
            await self._fail_with_the_service_part(stop)
        finally:
            await self._drain_serving()

    async def _drain_serving(self) -> None:
        serving = list(self._serving.values())
        if serving:
            await asyncio.wait(serving, timeout=SERVICE_GRACE_SECONDS)
        for task in serving:
            task.cancel()
        await asyncio.gather(*serving, return_exceptions=True)

    async def _poll(self, stop: asyncio.Event) -> None:
        offset = self.journal.next_offset()
        backoff = 1.0
        conflicts = 0  # in a row
        while not stop.is_set():
            try:
                updates = await self._get_updates_or_stop(stop, offset)
                backoff = 1.0
                conflicts = 0
            except Unauthorized:
                self.events.log("channel_unauthorized")
                if self.alerts is not None:
                    self.alerts.raise_("channel_dead", error="Unauthorized")
                await sleep_or_stop(stop, 30)
                continue
            except Conflict:
                self.events.log("channel_conflict")
                conflicts += 1
                if self.alerts is not None and conflicts >= CONFLICT_ALERT_AFTER:
                    self.alerts.raise_("channel_dead", error="Conflict")
                await sleep_or_stop(stop, CONFLICT_RETRY_SECONDS)
                continue
            except TooManyRequests as exc:
                await sleep_or_stop(stop, exc.retry_after or 1.0)
                continue
            except (NotSent, Ambiguous, BadRequest) as exc:
                self.events.log("poll_error", {"error": type(exc).__name__})
                await sleep_or_stop(stop, backoff)
                backoff = min(backoff * 2, 60.0)
                continue
            if not updates:
                continue
            # Durable before the next getUpdates offset acknowledges them to Telegram.
            new_ids = self.journal.append_batch(updates, utc_now_iso())
            offset = max(int(update["update_id"]) for update in updates) + 1
            by_id = {int(update["update_id"]): update for update in updates}
            for update_id in sorted(new_ids):
                if self._for_service(by_id[update_id]):  # the owner's Status or restore button passes the HOLD too
                    self._to_service(update_id, by_id[update_id])
                elif self.holding is not None:
                    await self.holding(update_id, by_id[update_id])

    async def copy_forever(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            # A copy may wait on the documents folder; stopping Core must not wait with it.
            self.store.merge_settled(self._ready_to_copy)  # #62: twins merge once settled, before anything is copied
            await until_stopped(stop, self.store.clean_merged())
            copied = await until_stopped(stop, self.store.copy_pending(ready=self._ready_to_copy))
            if copied is not None and self.alerts is not None:
                if self.store.last_copy_error is not None:
                    self.alerts.documents_failed(*self.store.last_copy_error)
                elif copied:
                    self.alerts.documents_ok()
            await sleep_or_stop(stop, self.copy_interval)


def _may_be_one(album: str, other: str) -> bool:
    """Two of Telegram's own ids are two albums; the key of an item that could not be read may stand for any (#657)."""
    return album.startswith(UNREAD_ALBUM) or other.startswith(UNREAD_ALBUM)


def taken_at_dispatch(update: dict[str, Any]) -> bool:
    """A channel file's update (1b-5): its file is one Core took from OpenClaw's folder."""
    message = update.get("message") or {}
    photos = message.get("photo")
    files = [photos[-1] if isinstance(photos, list) and photos else None]
    files += [message.get(kind) for kind in ("document", "voice", "audio", "video")]
    return any(isinstance(f, dict) and str(f.get("file_id", "")).startswith(CHANNEL_FILE) for f in files)
