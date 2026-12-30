"""Channel mode (v3 phase 1b-2): a message OpenClaw read from the family bot enters Core.

OpenClaw polls Telegram in channel mode, so Core learns of a person's message only from the adapter's before_dispatch.
Core rebuilds the update Telegram sent, journals it, and runs its own gatekeeper on it: members, strangers, commands,
unknown topics and the cancel word keep v2's rules. A member's text becomes a host_message, which is the message's
ledger row: one row per (chat, message id), claimed by the one run that answers it (TurnRegistry).
"""

from __future__ import annotations

import asyncio
import contextlib
import filecmp
import hashlib
import logging
import os
import re
import shutil
import sqlite3
import stat
import time
import unicodedata
from collections.abc import Callable, Collection, Coroutine, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..aio import wake_or_stop
from ..botapi import LOCAL_MAX_BYTES
from ..buttons import button_id
from ..gatekeeper.service import CHANNEL_FILE, OVERSIZE_FILE, UNREAD_ALBUM, Gatekeeper, taken_at_dispatch
from ..journal import InboundJournal, is_press, message_of, thread_of
from ..links.sent import MAX_LINKS, links_of
from ..locale import pointing_words
from ..topics import CHAT, SERVICE, kept_thread, tab_of, topic_purpose
from .adapter import as_id
from .agents import Agents
from .answers import PRESS_SPOOLED_AGO
from .queue import PART_STRIDE, HostQueue
from .turns import REPLAY_PREFIX

# A message's own update id when OpenClaw gave none: negative, so it never meets one of Telegram's, and one per message.
SYNTHETIC_BASE = 2**62
# 1b-5: OpenClaw makes an album one message, under its last photo's id. Each file is its own part for v2's batch: part
# i > 0 has this id plus i strides, above any Telegram message id, and part 0 the real one that the answer replies to.
log = logging.getLogger(__name__)

UNKNOWN_SECONDS = 600.0  # after a reset or a tab's binding, a message whose coming is not known may be from before
RAW_SECONDS = 1.0  # for the raw message at a dispatch, which OpenClaw waits for only 5 s
RECEIVED_SECONDS = 0.5  # and for when it came
FILE_TICK_SECONDS = 5.0  # the file loop looks again for a file whose keep waits for its retry
ORPHAN_SECONDS = 24 * 3600.0  # a file Core took and never journaled: its message's spooled copy came long ago
# #342: the most a text waits for its sender's file before it goes on alone, through the replay: well under the
# ledger's ten minutes (final review of 1b-7b, I1), and counted, as those are, while the gateway runs
FILE_HOLD_SECONDS = 300.0
KEEP_HELD = 1000
TOGETHER_SECONDS = 5  # a file sent this soon after a text, by Telegram's dates, is what the text is about (#728)
COMING_SECONDS = 60.0  # a text waits this long for a file OpenClaw still fetches; its dispatch ends the wait before
LOOK_SECONDS = 2.5  # words that point at something: a file may still come. OpenClaw waits 5 s for the whole dispatch
LOOK_EVERY = 0.25
POINTING_MAX = 80  # characters: a longer text says itself what it is about
JOIN_SECONDS = 15  # a held text goes with files dated this much later: several forwards come under the last one's date
SERVED_SECONDS = 3600  # the own Bot API server's copy of a file OpenClaw read: nobody's an hour after it came
# OpenClaw's envelope stands for the caption of a file sent without one (1b-5 live capture), with what the file replies
# to or from whom it was forwarded behind it: none of it is the person's words (#755)
_ENVELOPE = re.compile(r"\A\[Telegram [^\]\n]*(?:\bid:-?\d[^\]\n]*\]|\][^\n]*:\s*\Z)")
CUT_STEM = 50  # a saved name this long may be the person's cut short (OpenClaw cuts at 60 and trims)
_SAVED_NAME = re.compile(r"\A(?P<stem>.+)---[0-9a-fA-F-]+(?P<ext>\.[A-Za-z0-9]{1,10})?\Z")


def synthetic_update_id(chat_id: int, message_id: int) -> int:
    return -1 - (chat_id * 10_000_000 + message_id) % SYNTHETIC_BASE


def press_update_id(chat_id: int, callback_id: str) -> int:
    """A press's own update id: below every message's synthetic one, and one per chat's Telegram callback (1b-3)."""
    digest = int.from_bytes(hashlib.sha256(f"{chat_id}:{callback_id}".encode()).digest()[:8], "big")
    return -SYNTHETIC_BASE - 1 - digest % (SYNTHETIC_BASE // 2)


def press_update(
    update_id: int, callback_id: str, data: str, sender: int, chat: int, message_id: int | None, thread: int | None
) -> dict[str, Any]:
    """The callback_query Telegram sent OpenClaw, as far as the gatekeeper reads one."""
    message: dict[str, Any] = {"message_id": message_id, "chat": {"id": chat, "type": "private"}}
    if thread is not None:
        message |= {"message_thread_id": thread, "is_topic_message": True}
    callback = {"id": callback_id, "from": {"id": sender, "is_bot": False}, "message": message, "data": data}
    return {"update_id": update_id, "callback_query": callback | {"chat_instance": ""}}


def thread_of_session(session_key: object, chat: int) -> int | None:
    """The topic of OpenClaw's session agent:<agent>:telegram:direct:<chat>:thread:<chat>:<topic>, if it is one."""
    parts = session_key.split(":") if isinstance(session_key, str) else []
    if len(parts) == 8 and parts[5] == "thread" and parts[6] == str(chat) and parts[7].isdigit():
        return int(parts[7])
    return None


# a Telegram message's own file, one at most (an album is one message per part)
OWN_FILE = ("photo", "document", "voice", "audio", "video", "video_note", "animation", "sticker")
# the media kind OpenClaw gives each, where one is sure; a document may be any
_OWN_KIND = {"photo": "image", "voice": "audio", "audio": "audio", "video": "video", "video_note": "video"}
# what a text Core takes from its quote's files keeps of the raw message: its chain, and whether it was forwarded
_CHAIN_KEYS = ("reply_to_message", "quote", "external_reply", "forward_origin", "via_bot")


def _fits(sent: str, fact: Any) -> bool:
    """Whether OpenClaw's file can be the raw message's own, by its kind (#550 review I2)."""
    kind = fact.get("kind") if isinstance(fact, dict) else None
    return sent not in _OWN_KIND or not isinstance(kind, str) or kind == _OWN_KIND[sent]


class ChannelIntake:
    def __init__(
        self,
        gatekeeper: Gatekeeper,
        journal: InboundJournal,
        queue: HostQueue,
        *,
        clock: Callable[[], float] = time.time,
        holding: Callable[[], bool] = lambda: False,
        inbound: Path | None = None,
        kept: Path | None = None,
        botapi: Path | None = None,
    ) -> None:
        self.gatekeeper = gatekeeper
        self.journal = journal
        self.queue = queue
        self.clock = clock
        self.holding = holding  # the owner paused Klepa: Core answers, and the message waits for Resume (1b-3)
        self.inbound = inbound  # 1b-5: OpenClaw's folder of the files it saved, which Core takes them from
        self.kept = kept  # and Core's own, where each waits under its update's id until the store keeps it
        self.botapi = botapi  # the own Bot API server's folder, whose copies OpenClaw read (swept at settle)
        if gatekeeper.attachments is not None:
            gatekeeper.attachments.coming = self.file_coming
        self._served_at = 0.0  # when the server's copies were last looked through
        self.files_waiting = asyncio.Event()  # a dispatch took files: the file loop keeps them
        self._files_lock = asyncio.Lock()
        self._lock = asyncio.Lock()  # one message at a time through the gatekeeper, as its own loop takes them
        # 1b-8 (#350): a quick answer pressed is the person's word, which the replay runs at once (Replay.press)
        self.pressed: Callable[[int], Coroutine[Any, Any, object]] | None = None
        self.starting: Collection[int] = ()  # the chats whose files' turn is being started (FileTurns.starting)
        self.boot: Callable[[], str | None] = lambda: None  # the gateway's now: a run of another died with it
        self.agents = Agents()  # whose key a chat's session has (#494)
        self.running_time: Callable[[], float] = clock  # the replay's: the gateway's running time
        self._held_from: dict[int, float] = {}  # row id: the running time its hold for a file was first asked about
        # #818: rows of texts Core took from OpenClaw itself, which no run of OpenClaw's brings: the replay's, in order
        self.own: set[int] = set()
        self.before: Callable[[sqlite3.Row], bool] = lambda row: False  # an older one still waits (Replay.before)
        self._replays: set[asyncio.Task[object]] = set()  # kept till they end: the loop holds tasks only weakly
        # #353, #364: the raw Telegram message OpenClaw keeps until the dispatch ends (host/ingress.read_update)
        self.updates: Callable[[int], Coroutine[Any, Any, dict[str, Any] | None]] | None = None
        # #859: when OpenClaw took an update in (read_received), and when a chat's last reset was over
        self.received: Callable[[int], Coroutine[Any, Any, float | None]] | None = None
        self.begun: Callable[[int], float | None] = lambda chat: None
        # #388, #560: the raw messages of an album's parts, by its chat and Telegram's media_group_id (read_album)
        self.album: Callable[[int, str], Coroutine[Any, Any, list[dict[str, Any]]]] | None = None
        # #728: the raw messages of a chat behind one, which OpenClaw has not handed over yet (read_later)
        self.later: Callable[[int, int], Coroutine[Any, Any, list[dict[str, Any]]]] | None = None
        # a text's row that waits for a file OpenClaw still fetches: its chat, the file's message, and until when
        self._coming: dict[int, tuple[int, int, float]] = {}
        self._comments: dict[int, None] = {}  # the rows of texts held for a file behind them, not for one before
        self.pointing = pointing_words()
        self.mono: Callable[[], float] = time.monotonic
        self.sleep: Callable[[float], Coroutine[Any, Any, None]] = asyncio.sleep
        self.keeps_links: Callable[[int], bool] = lambda sender: False  # #737: whose links the journal keeps
        self.claim: Callable[[dict[str, Any]], Coroutine[Any, Any, bool]] | None = None  # modules/link.py
        self.claim_key: Callable[..., Coroutine[Any, Any, bool]] | None = None  # searchsetup.py

    async def dispatch(self, facts: dict[str, Any]) -> bool:
        handled = await self._dispatch(facts)
        chat, message_id = as_id(facts.get("chat_id")), as_id(facts.get("message_id"))
        if chat is not None and message_id is not None and (facts.get("media") is True or facts.get("files")):
            self._file_came(chat, message_id)
        return handled

    async def _dispatch(self, facts: dict[str, Any]) -> bool:
        """True: handled, no turn (Core answered, or nobody may be); False: the turn goes on to the gate, which admits
        it only with this message's ledger row."""
        sender, chat, message_id = (
            as_id(facts.get("sender_id")),
            as_id(facts.get("chat_id")),
            as_id(facts.get("message_id")),
        )
        text = facts.get("text")
        if sender is None or chat is None or message_id is None or not isinstance(text, str):
            # nothing to answer or to give a turn: told, so a change in OpenClaw's facts is seen (the test Klepa's
            # topics, 2026-12-15: <chat>:topic:<topic> left every message unread)
            missing = [
                name for name, value in (("sender", sender), ("chat", chat), ("message", message_id)) if value is None
            ]
            self._unread("message", missing or ["text"], facts)
            return True
        # The message's topic, if Klepa made it. The plugin's memory of the update may be gone: then its session says.
        # A thread Klepa did not make (a plain reply's thread id makes a thread session too) is no topic: the message
        # is a turn in the chat's root conversation, never refused (#330); topic_unknown is for forum topics.
        thread = as_id(facts.get("thread_id"))
        if thread is None:
            thread = thread_of_session(facts.get("session_key"), chat)
        purpose = None if thread is None else topic_purpose(self.journal.conn, chat, thread)
        # what OpenClaw's facts do not say, while it still has the message as Telegram sent it
        as_sent = await self._read(facts, chat)
        sent_as = as_sent if facts.get("media") is True else None
        raw = _alone(sent_as, message_id)
        group = _group(sent_as)
        parts = await self._parts(chat, group) if group is not None else []
        if (self.claim is not None or self.claim_key is not None) and purpose in (None, CHAT, SERVICE):
            # a text that answers a picture comes with the picture's file (#550), and is a text all the same
            texts = raw is not None and not any(key in raw for key in OWN_FILE)
            mine = _alone(as_sent, message_id)
            if mine is None:  # an album comes under its last part's id, and its words stand under another
                mine = next((part for part in parts if _typed(part)), None)
            known = {"typed": _typed(mine), "typed_in": None if mine is None else mine.get("message_id")} | (
                {"media": None, "files": None} if texts else {}
            )
            if await self._claimed(facts | known, service=purpose == SERVICE):
                self._drop_held(facts.get("files"))
                return True  # #635: a secret the person was asked for: nothing of it is read, written or answered here
        facts = facts | {"thread_id": thread if purpose is not None else None}
        update_id = as_id(facts.get("update_id"))
        synthetic = synthetic_update_id(chat, message_id)
        if update_id is None or not self._same(update_id, chat, message_id) or self.journal.get(synthetic) is not None:
            update_id = synthetic  # also when the message came first without its real id: a peek (#322), a lost memory
        files = facts.get("files")
        # an album is forwarded whole, so one part tells it of all; and OpenClaw makes several forwards one message,
        # under the last one's id with the first one's update. Any other message's copy says nothing of these files
        theirs = sent_as is not None and (raw is not None or group is not None or "forward_origin" in sent_as)
        whose = _file_as_sent(sent_as) if sent_as is not None and theirs else {}
        if isinstance(files, list) and files and raw is not None and _answers(raw):
            # #550: OpenClaw 2026.12 appends a quoted message's media after a reply's own, with no mark the plugin
            # sees. The raw message says what is its own: one file, or none. Another message's copy is removed, so
            # OpenClaw stages nothing of it for the model, and nothing is stored twice
            sent = next((key for key in OWN_FILE if key in raw), None)
            # the first is its own only if OpenClaw saved it: not too large, and of its kind (review I2)
            own = files[:1] if sent is not None and _oversize(raw) is None and _fits(sent, files[0]) else []
            if len(own) < len(files):
                self._drop_quoted(files[len(own) :], first=self.journal.get(update_id) is None)
                files = own
                words = raw.get("text")
                if sent is None and isinstance(words, str) and words.strip():  # a text: OpenClaw's turn would show
                    return await self._quoting(update_id, chat, sender, message_id, text, facts, raw)  # the quote
        large = {int(part["message_id"]) for part in parts if _oversize(part) is not None}
        kept = [int(part["message_id"]) for part in parts if int(part["message_id"]) not in large]
        if isinstance(files, list) and len(files) > len(kept) and any(_answers(part) for part in parts):
            # #552: an album in reply to a photo: the quote's file comes last
            self._drop_quoted(files[len(kept) :], first=self.journal.get(update_id) is None)
            files = files[: len(kept)]
        if isinstance(files, list) and files and self.inbound is not None and self.kept is not None:
            known_parts = [raw] if raw is not None and len(files) == 1 else parts
            if message_id in large and kept:
                # an album comes under its last part's id. That part is told too large under it, so the files that were
                # saved go under the last of theirs before it: under one id the two would be one record, a file lost.
                # Never a later part's: OpenClaw may hold one already, for a dispatch of its own
                message_id = max((part for part in kept if part < message_id), default=min(kept))
                update_id = synthetic_update_id(chat, message_id)
            took = await self._take_files(
                update_id, chat, sender, message_id, text, facts, files, group, known_parts, whose
            )
            if await self._too_large_parts(chat, sender, facts, parts) or took:
                return True  # the message is Core's: its turn comes once its files are read (host/files.py)
            facts = facts | {"media": True}  # none of its files could be taken: unsupported, as before 1b-5
        elif await self._too_large_parts(chat, sender, facts, parts):
            return True
        if facts.get("media") is True:
            unread = self.updates is not None and sent_as is None
            facts = facts | {
                "album": group if group is not None else _unread_album(chat, message_id) if unread else None
            }
            oversize = _oversize(raw)
            if oversize is not None:  # #364: OpenClaw could not take it: too large, said as v2 said it
                facts = facts | {"oversize": oversize}
        # what a text answers and whether it was forwarded no hook tells (#558, #561): read while OpenClaw has it
        text_as_sent = as_sent if facts.get("media") is not True else None
        sent_text = _alone(text_as_sent, message_id)
        links = {} if sent_text is None else self._links(sender, [sent_text])
        if sent_text is None and text_as_sent is not None and "forward_origin" in text_as_sent:
            # several forwards made one, as for files: held for a file, no run of OpenClaw's would mark them (#755)
            sent_text = {key: text_as_sent[key] for key in ("forward_origin", "via_bot") if key in text_as_sent}
        coming = (
            None
            if facts.get("media") is True
            else await self._file_behind(
                chat,
                sender,
                message_id,
                text,
                sent_text if sent_text is not None else self._sent(facts),
                again=facts.get("spooled") is not True,
            )
        )
        # only where it matters. A reset that ends from here on finds the time not known, which counts as before it
        known_reset = self._new_since(chat, facts.get("tab_bound_at")) is not None
        received = await self._received(facts) if known_reset else None
        async with self._lock:
            if self.journal.get(update_id) is None:
                update = self._update(update_id, chat, sender, message_id, text, facts)
                if sent_text is not None:
                    update["message"] |= _as_sent(sent_text) | links
                elif facts.get("media") is True:
                    update["message"] |= whose
                self.journal.append_batch([update], self._now())
            if self.journal.state(update_id) == "new":
                update = self.journal.get(update_id) or {}
                if taken_at_dispatch(update):  # its files came at a dispatch before: the file loop keeps them
                    self.files_waiting.set()
                    return True
                await self.gatekeeper.process(update_id, update)
            row = self.queue.conn.execute(
                "SELECT * FROM host_message WHERE chat_id = ? AND message_id = ? AND kind = 'text' "
                "AND answered_at IS NULL AND missed_at IS NULL",  # told lost: the person sends it again
                (chat, message_id),
            ).fetchone()
            if row is None or row["joined_to"] is not None:  # joined to a file turn: that turn answers it (I2)
                return True
            # paused, a restore's forget waits (1b-7a), or the talk begins anew (#627): no turn; the replay answers it
            # once the hold ends (spec §7).
            # Or its sender's file of that chat and topic is still read, or comes right behind it (#728): its words go
            # with the file's turn (#342)
            # With a file on both sides a question is about the one before it, and so is a cancel word
            attachments = self.gatekeeper.attachments
            of_before = "?" in text or (attachments is not None and attachments.is_cancel_word(text))
            if coming is not None and not (of_before and self._file_before(row)):
                self._coming[int(row["id"])] = (chat, coming, self.mono() + COMING_SECONDS)
                self._comments[int(row["id"])] = None
                while len(self._comments) > KEEP_HELD:
                    del self._comments[next(iter(self._comments))]
            # Or an older text of the conversation still waits for its turn: this one goes behind it (#818). One of the
            # spool may have a run of OpenClaw's of its own, which Core cannot hold back any more
            taken = facts.get("spooled") is not True
            if self._held_back(row) or (taken and self.before(row)):
                self.queue.conn.execute(
                    "UPDATE host_message SET spooled_at = COALESCE(spooled_at, ?) WHERE id = ?",
                    (self.clock(), row["id"]),
                )
                if taken:
                    self.own.add(int(row["id"]))
                return True
            if self._replaying(row):
                return True  # handed over again while Core's own turn of it is on: that turn answers it
            stray = self._stray(facts.get("session_key"), chat, thread)
            if stray or self._looked_up_before(chat, received, facts.get("tab_bound_at")):
                # Klepa's tab is not bound to the chat's session just now (a start, a forget): OpenClaw's own turn would
                # open a second conversation. Core's runs it on the one there is, and answers in the tab (#718). Or the
                # turn would bring messages from before the talk began anew: Core's brings none (#859)
                self.gatekeeper.events.log("tab_message_joined" if stray else "old_context_left_out", None)
                self.queue.conn.execute(
                    "UPDATE host_message SET spooled_at = ? WHERE id = ?", (self.clock() - PRESS_SPOOLED_AGO, row["id"])
                )
                self._replay_now(update_id)
                return True
            # the run's prompt is this text: its digest pairs the run with this row
            self.queue.handed_over(int(row["id"]), text)
            return False

    async def _claimed(self, facts: dict[str, Any], *, service: bool) -> bool:
        """The message is a secret's (modules/link.py), or web search's key (#1238), which the System tab takes."""
        if service and self.secret_taken(facts):
            return True  # brought again, or seen again by the peek
        if self.claim_key is not None and await self.claim_key(facts, service=service):
            return True
        return not service and self.claim is not None and await self.claim(facts)

    def secret_taken(self, facts: Mapping[str, Any]) -> bool:
        """The plugin clears such a message from OpenClaw's own cache."""
        row = self.queue.conn.execute(
            "SELECT 1 FROM module_secret_message WHERE chat_id = ? AND message_id = ?",
            (as_id(facts.get("chat_id")), as_id(facts.get("message_id"))),
        ).fetchone()
        return row is not None

    def _held_back(self, row: sqlite3.Row) -> bool:
        """No turn of the text now: Klepa is paused, its chat waits (`HostQueue.held`), or a file comes first."""
        return self.holding() or self.queue.held(int(row["chat_id"])) or self.waits_for_files(row)

    def _replaying(self, row: sqlite3.Row) -> bool:
        live = self.queue.conn.execute(
            "SELECT 1 FROM host_run WHERE host_message_id = ? AND ended_at IS NULL AND expires_at > ? AND boot_id = ? "
            "AND substr(run_id, 1, ?) = ?",
            (row["id"], self.clock(), self.boot(), len(REPLAY_PREFIX), REPLAY_PREFIX),
        ).fetchone()
        return live is not None

    def _stray(self, session_key: object, chat: int, thread: int | None) -> bool:
        """A message in Klepa's tab that did not come on the chat's session: on one of the tab's own, or on that of an
        agent the person had before."""
        in_tab = thread is not None and thread == tab_of(self.journal.conn, chat)
        return in_tab and session_key != self.agents.person_key(chat)

    def _looked_up_before(self, chat: int, received: float | None, bound_at: object) -> bool:
        """#859: OpenClaw's plugin puts the chat's last messages before a message, from the session's start on. It looks
        that start up when the message comes, and starts the turn later: it waits for more texts, 0.3 seconds or more.
        So a message that came before the chat's last reset was over, or before Klepa's tab was bound again (the tab's
        own session has no start), would bring what was forgotten into the new talk."""
        since = self._new_since(chat, bound_at)
        if since is None:
            return False
        return self.clock() < since + UNKNOWN_SECONDS if received is None else received <= since

    def _new_since(self, chat: int, bound_at: object) -> float | None:
        """The later of the end of the chat's last reset and the tab's last binding, which the plugin tells."""
        bound = bound_at / 1000 if isinstance(bound_at, int | float) else None
        return max((at for at in (self.begun(chat), bound) if at is not None), default=None)

    async def _received(self, facts: dict[str, Any]) -> float | None:
        """When OpenClaw took the message in; of several it joined, the first."""
        update_id = as_id(facts.get("update_id"))
        if self.received is None or update_id is None:
            return None
        try:
            return await asyncio.wait_for(self.received(update_id), RECEIVED_SECONDS)
        except Exception:  # OpenClaw's table, not a contract
            log.warning("when OpenClaw took a message in could not be read")
            return None

    def _talk(self, chat: int, thread: int | None) -> int | None:
        """The conversation of a chat and topic: Klepa's own tab and the chat itself are one (#718)."""
        thread = kept_thread(self.journal.conn, chat, thread)
        return None if thread is not None and thread == tab_of(self.journal.conn, chat) else thread

    def waits_for_files(self, row: sqlite3.Row, *, started: bool = False) -> bool:
        """#342 (v2's #198): a text whose sender's file, sent before it in that conversation, is not yet the model's:
        taken and still journaled 'new' (until the batcher makes its batch), or a batch not yet issued. It waits for
        the file's turn, which takes it (host/files.py), at most FILE_HOLD_SECONDS; a cancelled batch lets it go on
        alone. Klepa's tab and the chat itself are one conversation (#718): a text in one waits for a file in the other,
        and then has a turn of its own behind the file's, for its answer goes where it was asked. So does any text while
        the files' turn is being started, which takes seconds; `started`: it was. A press of a quick answer waits for
        none (#385): no turn had the file yet, so its question is of a turn without it, and a button is to work at
        once."""
        if row["kind"] != "text" or self._hold_over(row) or self._press(row):
            return False
        if int(row["chat_id"]) in self.starting and not started:
            return True
        return self.is_comment(row) or self._file_before(row)

    def waits_for_later_file(self, row: sqlite3.Row, file: int) -> bool:
        """#733: another file of the sender's, sent after this one and before the text, is still on its way to its own
        turn: the text goes with that one."""
        return not self._hold_over(row) and self._file_before(row, after=file)

    def _press(self, row: sqlite3.Row) -> bool:
        return is_press(self.journal.get(int(row["source_update_id"])))

    def _file_before(self, row: sqlite3.Row, after: int = 0) -> bool:
        chat, sender, message_id = int(row["chat_id"]), int(row["sender_id"]), int(row["message_id"])
        thread = self._thread(row["source_update_id"])
        if self.file_coming(chat, message_id, thread, sender, after=after):
            return True
        talk = self._talk(chat, thread)
        for batch in self.queue.conn.execute(
            "SELECT m.* FROM host_message m WHERE m.kind = 'attachment' AND m.chat_id = ? AND m.sender_id = ? "
            "AND m.answered_at IS NULL AND m.cancelled_at IS NULL AND m.missed_at IS NULL AND m.joined_to IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM host_update u WHERE u.host_message_id = m.id)",
            (chat, sender),
        ):
            if (
                after < int(batch["message_id"]) % PART_STRIDE < message_id
                and self._talk(chat, self._thread(batch["source_update_id"])) == talk
            ):
                return True
        return False

    def is_comment(self, row: sqlite3.Row) -> bool:
        """#728: a comment comes before the files it is about. Held for one, it waits while OpenClaw fetches that, and
        then as long as it is not yet the model's. No turn of a file before it takes it meanwhile (FileTurns)."""
        if int(row["id"]) not in self._comments:
            return False
        coming = self._coming.get(int(row["id"]))
        if coming is not None:
            if self.mono() < coming[2]:
                return True
            del self._coming[int(row["id"])]
        return self._file_after(row)

    def goes_with_files(self, row: sqlite3.Row) -> bool:
        """Whether a file's turn still to come takes the text, as words after a file or as a comment before it: when the
        owner presses Resume after days, one goes as the other does (host/skipped.py). Core may have forgotten that it
        was a comment, over a restart. Only a held text no run ever had, as FileTurns._join_held takes them: nothing
        would answer another, nor tell its person."""
        ran = self.queue.conn.execute(
            "SELECT 1 FROM host_run WHERE host_message_id = ? UNION ALL SELECT 1 FROM host_update WHERE "
            "host_message_id = ? LIMIT 1",
            (row["id"], row["id"]),
        ).fetchone()
        if row["spooled_at"] is None or ran is not None or self._press(row):
            return False
        if int(row["chat_id"]) in self.starting:  # it starts right behind the files whose turn starts just now
            return True
        if self._file_before(row):
            return True
        if not self._file_after(row):
            return False
        self._comments[int(row["id"])] = None
        return True

    def _file_after(self, row: sqlite3.Row) -> bool:
        chat, sender, message_id = int(row["chat_id"]), int(row["sender_id"]), int(row["message_id"])
        thread = self._thread(row["source_update_id"])
        for _, update in self.journal.pending():
            message = update.get("message") or {}
            if (
                taken_at_dispatch(update)
                and _behind(message, chat, sender, message_id, row["date"], JOIN_SECONDS)
                and thread_of(message) == thread
            ):
                return True
        batches = self.queue.conn.execute(
            "SELECT m.* FROM host_message m WHERE m.kind = 'attachment' AND m.chat_id = ? AND m.sender_id = ? "
            "AND m.answered_at IS NULL AND m.cancelled_at IS NULL AND m.missed_at IS NULL AND m.joined_to IS NULL "
            "AND m.date BETWEEN ? AND ? AND NOT EXISTS (SELECT 1 FROM host_update u WHERE u.host_message_id = m.id)",
            (row["chat_id"], row["sender_id"], row["date"], int(row["date"]) + JOIN_SECONDS),
        )
        return any(
            int(batch["message_id"]) % PART_STRIDE > int(row["message_id"])
            and self._thread(batch["source_update_id"]) == thread
            for batch in batches
        )

    def _file_came(self, chat: int, message_id: int) -> None:
        """A dispatch brought the file a text waits for, or a later one: OpenClaw joins several forwards under the
        last one's message. From here Core's own rows say whether a text waits. One whose file gets no turn (too
        large, a kind Core cannot read) is answered now."""
        waited = [row_id for row_id, (of, file, _) in self._coming.items() if of == chat and file <= message_id]
        for row_id in waited:
            del self._coming[row_id]
            row = self.queue.conn.execute("SELECT * FROM host_message WHERE id = ?", (row_id,)).fetchone()
            if row is not None and not self._held_back(row):
                self._replay_now(int(row["source_update_id"]))

    def _sent(self, facts: dict[str, Any]) -> dict[str, Any]:
        """When and where a text was sent, by the hooks alone: of several OpenClaw joined there is no one message."""
        return self._update(0, 0, 0, 0, "", facts | {"media": False})["message"]  # type: ignore[no-any-return]

    async def look_again(self) -> None:
        """A big file takes OpenClaw minutes to fetch: its comment waits on while the file is in OpenClaw's queue, as
        long as any text waits for a file (FILE_HOLD_SECONDS). The replay's tick asks."""
        for row_id, (chat, file, until) in list(self._coming.items()):
            if self.later is None or until - self.mono() > COMING_SECONDS / 2:
                continue
            row = self.queue.conn.execute(
                "SELECT 1 FROM host_message WHERE id = ? AND answered_at IS NULL AND missed_at IS NULL "
                "AND joined_to IS NULL AND replayed_at IS NULL",
                (row_id,),
            ).fetchone()
            if row is None:  # it waits no more
                del self._coming[row_id]
                continue
            try:
                later = await asyncio.wait_for(self.later(chat, file - 1), RAW_SECONDS)
            except Exception:  # not known now: the next tick asks again
                continue
            if row_id not in self._coming:
                continue  # it came meanwhile
            if any(message["message_id"] == file for message in later):
                self._coming[row_id] = (chat, file, self.mono() + COMING_SECONDS)
            elif self.mono() >= until:
                del self._coming[row_id]

    async def _file_behind(
        self, chat: int, sender: int, message_id: int, text: str, raw: dict[str, Any], *, again: bool
    ) -> int | None:
        """#728: the message of the last file its sender sent right after this text, if one is on its way: OpenClaw
        has it from Telegram, and hands it over next. One look, for a plain message must not wait; words that point at
        something are worth a short wait (`again`; never for a message Core got late). A forwarded text is no comment:
        OpenClaw joins it with the forwards behind it itself."""
        if self.later is None or "forward_origin" in raw:
            return None
        ends = self.mono() + LOOK_SECONDS if again and self._points(text, raw) else None
        while True:
            try:
                later = await asyncio.wait_for(self.later(chat, message_id), RAW_SECONDS)
            except Exception:  # OpenClaw's table, not a contract: the message goes on as before
                log.warning("OpenClaw's later updates could not be read")
                return None
            files = [
                int(message["message_id"])
                for message in later
                if any(key in message for key in OWN_FILE if key != "sticker")
                and _behind(message, chat, sender, message_id, raw.get("date"), TOGETHER_SECONDS)
                and thread_of(message) == thread_of(raw)
            ]
            if files:
                self.gatekeeper.events.log("text_waits_for_file", None)
                return max(files)
            if ends is None or self.mono() + LOOK_EVERY > ends:
                return None
            await self.sleep(LOOK_EVERY)

    def _points(self, text: str, raw: dict[str, Any]) -> bool:
        """Whether the words point at something that is not there: "add this too". No question, which is answered at
        once, and no reply, which points at the message it answers."""
        if len(text) > POINTING_MAX or "?" in text or _answers(raw):
            return False
        words = set(re.findall(r"\w+", text.casefold()))
        return not words.isdisjoint(self.pointing)

    def file_coming(
        self, chat: int, message_id: int, thread: int | None, sender: int | None = None, after: int = 0
    ) -> bool:
        """The person's file, sent before this message in that conversation, is taken and has no batch yet. `after`:
        sent after that one."""
        talk = self._talk(chat, thread)
        return any(
            taken_at_dispatch(update)
            and self._before(update.get("message") or {}, chat, sender or chat, message_id, talk, after)
            for _, update in self.journal.pending()
        )

    def _hold_over(self, row: sqlite3.Row) -> bool:
        """The hold is over by the wall clock and by the gateway's running time: after the Mac's sleep the file's turn
        has not had its time yet, and the text goes with it."""
        if self.clock() - float(row["created_at"]) < FILE_HOLD_SECONDS:
            self._held_from.setdefault(int(row["id"]), self.running_time())
            return False
        ran = self.running_time() - self._held_from.setdefault(int(row["id"]), self.running_time())
        while len(self._held_from) > KEEP_HELD:
            del self._held_from[next(iter(self._held_from))]
        return ran >= FILE_HOLD_SECONDS

    def _thread(self, update_id: object) -> int | None:
        return thread_of(message_of(self.journal.get(update_id))) if isinstance(update_id, int) else None

    def _before(
        self, message: dict[str, Any], chat: int, sender: int, message_id: int, talk: int | None, after: int
    ) -> bool:
        """The journaled file's message is the sender's, in that chat's conversation, and came before the text."""
        mine = (message.get("chat") or {}).get("id") == chat and (message.get("from") or {}).get("id") == sender
        part = message.get("message_id")
        before = mine and isinstance(part, int) and after < part % PART_STRIDE < message_id
        return before and self._talk(chat, thread_of(message)) == talk

    def _unread(self, what: str, missing: list[str], facts: dict[str, Any]) -> None:
        """#331: OpenClaw handed over a message or a press Core cannot read, so nobody answers it. The log keeps which
        facts were missing and the chat id's shape, digits masked; the owner hears of it, at most once a day."""
        shape = _shape(facts.get("chat_id"))
        self.gatekeeper.events.log(f"channel_{'dispatch' if what == 'message' else what}_unread",
                                   {"missing": missing, "chat": shape})  # fmt: skip
        if self.gatekeeper.alerts is not None:
            self.gatekeeper.alerts.raise_("host_update_unread", shape=f"{what} {shape}")

    async def _read(self, facts: dict[str, Any], chat: int) -> dict[str, Any] | None:
        """The raw message of the dispatch's Telegram update, while OpenClaw still keeps it: an album's may be any of
        its parts (`_alone`)."""
        update_id = as_id(facts.get("update_id"))
        if self.updates is None or update_id is None:
            return None
        try:
            raw = await asyncio.wait_for(self.updates(update_id), RAW_SECONDS)
        except Exception:  # OpenClaw's table, not a contract: the message goes on as before
            log.warning("OpenClaw's raw update could not be read")
            return None
        return raw if raw is not None and (raw.get("chat") or {}).get("id") == chat else None

    def _links(self, sender: int, raws: Sequence[dict[str, Any]]) -> dict[str, Any]:
        """#737: the links of a person's message, for who has Klepa look at them: none is said too, and nothing is where
        Telegram's own copy could not be read. And whether it answers another message, whose link may be meant."""
        if not raws or not self.keeps_links(sender):
            return {}
        links = [link for raw in raws for link in links_of(raw)][:MAX_LINKS]
        return {"links": links} | ({"answers": True} if any(map(_answers, raws)) else {})

    async def _parts(self, chat: int, group: str) -> list[dict[str, Any]]:
        """The raw messages of the album's parts this dispatch carries, in the order sent; none if they cannot be
        read."""
        if self.album is None:
            return []
        try:
            return await asyncio.wait_for(self.album(chat, group), RAW_SECONDS)
        except Exception:  # as in _read
            log.warning("OpenClaw's raw album could not be read")
            return []

    async def press(self, facts: dict[str, Any]) -> bool:
        """Channel mode (1b-3): a press of Core's button, which the plugin took from OpenClaw, goes through the
        gatekeeper as the callback_query Telegram sent: its press path checks the button's row, chat, message and
        expiry, and Core answers through its outbox. OpenClaw already answered the callback itself. Always True: a
        press never reaches the model."""
        callback_id, data = facts.get("callback_id"), facts.get("data")
        sender, chat = as_id(facts.get("sender_id")), as_id(facts.get("chat_id"))
        missing = [name for name, value in (("sender", sender), ("chat", chat)) if value is None]
        if not isinstance(callback_id, str) or not callback_id:
            missing.append("callback")
        if not isinstance(data, str):
            missing.append("data")
        if missing or sender is None or chat is None or not isinstance(callback_id, str) or not isinstance(data, str):
            self._unread("press", missing, facts)  # #331: told, as an unreadable message is
            return True
        message_id = as_id(facts.get("message_id"))
        if message_id is None:  # an old bare button: OpenClaw lost the press's message, so it is the button's own
            message_id = self._button_message(data)
        update_id = press_update_id(chat, callback_id)
        update = press_update(update_id, callback_id, data, sender, chat, message_id, as_id(facts.get("thread_id")))
        async with self._lock:
            if self.journal.get(update_id) is None:
                self.journal.append_batch([update], self._now())
            if self.journal.state(update_id) == "new":
                await self.gatekeeper.process(update_id, self.journal.get(update_id) or {})
        if self.pressed is not None:  # in the background: the gateway call outlasts the plugin's 5 s for the answer
            self._replay_now(update_id)
        return True

    async def settle(self) -> None:
        """At the start: updates journaled but left 'new' by a stop or a failure go through the gatekeeper
        (review of 1b-3, I4). Then the files Core took that no update needs any
        more go."""
        async with self._lock, self._files_lock:  # the file loop's parts are its own (re-review of 1b-5, N1)
            await self._left(self.gatekeeper.process_pending)
            self._sweep()

    async def _left(self, process: Callable[[], Coroutine[Any, Any, None]]) -> None:
        """Take updates no dispatch brings again. A text among them gets no run of OpenClaw's, so its row is the
        replay's, as a spooled one's: a member was told in the hold that it will be answered."""
        newest = self.queue.conn.execute("SELECT COALESCE(MAX(id), 0) FROM host_message").fetchone()[0]
        await process()
        self.queue.conn.execute(
            "UPDATE host_message SET spooled_at = ? WHERE id > ? AND kind = 'text' AND spooled_at IS NULL "
            "AND answered_at IS NULL AND missed_at IS NULL",
            (self.clock(), newest),
        )

    # ---- 1b-5: a message's files ----

    async def _take_files(
        self,
        update_id: int,
        chat: int,
        sender: int,
        message_id: int,
        text: str,
        facts: dict[str, Any],
        files: list[Any],
        group: str | None,
        sent: list[dict[str, Any]],
        whose: dict[str, Any],
    ) -> bool:
        """Move each file OpenClaw saved into Core's folder, journal it as its own part of the message and take it
        through the gatekeeper. OpenClaw awaits this before it stages a file for a turn, and it runs no turn: no model
        gets the file itself. False when no file could be taken. An album is Telegram's `group` when the raw update
        told it, so a part OpenClaw hands over later joins it (#560); `sent`: the raw messages the files came in;
        `whose`: whether they were forwarded (#755)."""
        caption = _caption(text)
        if len(sent) == 1 and sent[0].get("media_group_id") is None and not str(sent[0].get("caption") or "").strip():
            caption = None  # Telegram's copy says so; of an album it may be another part's, whose copy is not here
        # the raw update could not be read (Core was down, OpenClaw's table was busy): the gatekeeper finds the album
        # by when its parts were sent (#657), a lone file's too
        unread = self.updates is not None and not sent
        album = group if group is not None else _unread_album(chat, message_id) if unread or len(files) > 1 else None
        names = _SentNames(sent)
        parts: list[int] = []
        # a caption with a copy missing may be of the part that is not here: its links are not known
        whole = caption is None or (len(files) <= len(sent) and any(map(_typed, sent)))
        links = self._links(sender, sent if whole else [])
        if links and caption is None:  # words in a copy are then of a part that comes in a dispatch of its own
            links["links"] = []
        async with self._lock:
            for index, fact in enumerate(files):
                part = message_id + index * PART_STRIDE
                part_update = update_id if index == 0 else synthetic_update_id(chat, part)
                if self.journal.get(part_update) is None:
                    size = self._take(part_update, fact)
                    if size is None:
                        continue
                    named = facts | {"file_name": names.of(fact, size)}
                    update = self._file_update(part_update, chat, sender, part, fact, size, named)
                    if not parts and caption is not None:  # the first that was taken: a refused one keeps no words
                        update["message"]["caption"] = caption
                    if album is not None:
                        update["message"]["media_group_id"] = album
                    # the first that was taken has the links, as it has the caption
                    update["message"] |= whose | ({"links": []} if links and parts else links)
                    self.journal.append_batch([update], self._now())
                parts.append(part_update)
        self.files_waiting.set()  # kept off the dispatch, which OpenClaw waits for only 5 s (final review I1)
        self._sweep_served()  # Core settles only when it starts: the server's copies go as more files come
        return bool(parts)

    async def _too_large_parts(
        self, chat: int, sender: int, facts: dict[str, Any], parts: list[dict[str, Any]]
    ) -> bool:
        """#388: an album's files OpenClaw could not take, over the server's limit: each told too large and recorded
        under its own message, in its album. False when there is none."""
        found = False
        for raw in parts:
            oversize = _oversize(raw)
            if oversize is None:
                continue
            found = True
            message_id = int(raw["message_id"])
            update_id = synthetic_update_id(chat, message_id)
            async with self._lock:
                if self.journal.get(update_id) is None:
                    update = self._update(update_id, chat, sender, message_id, "", facts | {"oversize": oversize})
                    update["message"] |= {"media_group_id": raw["media_group_id"]} | _file_as_sent(raw)
                    self.journal.append_batch([update], self._now())
                if self.journal.state(update_id) == "new":
                    await self.gatekeeper.process(update_id, self.journal.get(update_id) or {})
        return found

    async def process_files(self) -> None:
        """One pass of the file loop: the files taken at dispatch go through the gatekeeper, one at a time, while
        people's texts go on (they wait on the intake's lock, never on this one)."""
        if self.clock() - self._served_at > SERVED_SECONDS:  # with no new file too: one may show a password (#890)
            self._sweep_served()
        if self.gatekeeper.holding is not None:  # in the HOLD of restore what came in waits in the journal
            return
        async with self._files_lock:
            await self.gatekeeper.process_taken()
        if self.gatekeeper.waiting():  # a retry is due, or what waited behind one may go on
            async with self._lock, self._files_lock:  # in settle's order
                await self._left(self.gatekeeper.process_waiting)

    async def run_files(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            self.files_waiting.clear()
            try:
                await self.process_files()
            except Exception:  # one bad pass must not end Core's other loops
                log.exception("the file loop failed")
            await wake_or_stop(self.files_waiting, stop, FILE_TICK_SECONDS)

    async def _quoting(
        self,
        update_id: int,
        chat: int,
        sender: int,
        message_id: int,
        text: str,
        facts: dict[str, Any],
        raw: dict[str, Any],
    ) -> bool:
        """#550: a text whose only files are its quote's. Core journals it with what it replies to and whether it was
        forwarded, as Telegram sent them, and runs the person's turn itself, as a pressed answer's (Replay.press):
        OpenClaw runs none. The turn gets the reply chain v2's served texts got (host/replies.py)."""
        update = self._update(update_id, chat, sender, message_id, text, facts | {"media": False})
        update["message"] |= _as_sent(raw) | {"core_turn": True} | self._links(sender, [raw])
        async with self._lock:
            if self.journal.get(update_id) is None:
                self.journal.append_batch([update], self._now())
            if self.journal.state(update_id) == "new":
                await self.gatekeeper.process(update_id, self.journal.get(update_id) or {})
            row = self.queue.conn.execute(
                "SELECT * FROM host_message WHERE chat_id = ? AND message_id = ? AND kind = 'text' "
                "AND answered_at IS NULL AND missed_at IS NULL",
                (chat, message_id),
            ).fetchone()
            if row is None or row["joined_to"] is not None:
                return True
            # no run of OpenClaw's brings it: the ticks replay it if the turn below is not run now
            self.queue.conn.execute(
                "UPDATE host_message SET spooled_at = COALESCE(spooled_at, ?) WHERE id = ?", (self.clock(), row["id"])
            )
            # paused, a restore's forget waits, or its sender's file before it is still read (#342, review I1)
            if self._held_back(row):
                return True
        if self.pressed is not None:  # in the background: the gateway call outlasts the plugin's 5 s for the answer
            self._replay_now(update_id)
        return True

    def _replay_now(self, update_id: int) -> None:
        """The replay runs the message at once; without one yet, its ticks take it."""
        if self.pressed is not None:
            task = asyncio.create_task(self.pressed(update_id))
            self._replays.add(task)
            task.add_done_callback(self._replays.discard)

    def _drop_quoted(self, quoted: list[Any], *, first: bool) -> None:
        """Keep a quoted message's files out of the turn (#550). A copy OpenClaw saved in its folder is removed: never
        Core's, never the model's. One that names the earlier message's own file by a relative path is that
        message's, which Core took or is taking: never touched."""
        if self.inbound is None:
            return
        removed = 0
        for fact in quoted:
            source = self._saved(fact)
            if source is not None:
                with contextlib.suppress(OSError):
                    source.unlink()
                    removed += 1
        if first:  # once: a dispatch of it again finds the same (review M7)
            self.gatekeeper.events.log("channel_quote_dropped", {"files": len(quoted), "removed": removed})

    def _drop_held(self, files: Any) -> None:
        """A picture that came while a password was waited for (#890) may show it: OpenClaw's copy goes, and the own Bot
        API server's, which is the same file."""
        if self.inbound is None or not isinstance(files, list):
            return
        for source in (path for path in map(self._saved, files) if path is not None):
            for served in self._served_files():
                with contextlib.suppress(OSError):  # one that is gone meanwhile keeps no other
                    if filecmp.cmp(source, served, shallow=False):
                        served.unlink()
            with contextlib.suppress(OSError):
                source.unlink()

    def _served_files(self) -> list[Path]:
        if self.botapi is None:
            return []
        kinds = (kind for bot in _folders(self.botapi) for kind in _folders(bot) if kind.name != "temp")
        found = []
        with contextlib.suppress(OSError):
            for path in (path for kind in kinds for path in kind.iterdir()):
                with contextlib.suppress(OSError):
                    if stat.S_ISREG(path.lstat().st_mode):
                        found.append(path)
        return found

    def _take(self, part_update: int, fact: Any) -> int | None:
        """Move one file into Core's folder; its size, or None if it is not one OpenClaw saved. A file moved before a
        stop is there already (the message's spooled copy names a path that is gone)."""
        assert self.inbound is not None
        assert self.kept is not None
        target = self.kept / str(part_update)
        if target.is_file() and not target.is_symlink():
            return target.stat().st_size
        source = self._saved(fact)
        if source is None:
            self.gatekeeper.events.log("channel_file_refused", {"reason": "not_saved_by_openclaw"})
            return None
        self.kept.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.kept, 0o700)
        try:
            try:
                os.replace(source, target)  # one volume: OpenClaw's state and Core's data are both in data_dir
            except OSError as exc:
                if exc.errno != 18:  # EXDEV: another volume after all
                    raise
                shutil.copyfile(source, target, follow_symlinks=False)
                source.unlink()
            info = target.lstat()
            if not stat.S_ISREG(info.st_mode):  # swapped for a link between the look and the move
                target.unlink()
                self.gatekeeper.events.log("channel_file_refused", {"reason": "not_a_file"})
                return None
            os.chmod(target, 0o600)
        except OSError as exc:
            with contextlib.suppress(OSError):
                target.unlink()
            self.gatekeeper.events.log("channel_file_refused", {"reason": type(exc).__name__})
            return None
        return info.st_size

    def _saved(self, fact: Any) -> Path | None:
        """The path, if it is a regular file directly in OpenClaw's folder of saved files: no link, no other folder."""
        assert self.inbound is not None
        raw = fact.get("path") if isinstance(fact, dict) else None
        if not isinstance(raw, str) or not os.path.isabs(raw):
            return None
        path = Path(raw)
        try:
            info = path.lstat()
            inside = path.resolve(strict=True).parent == self.inbound.resolve(strict=True)
        except OSError:
            return None
        return path if inside and stat.S_ISREG(info.st_mode) else None

    def _file_update(
        self, part_update: int, chat: int, sender: int, part: int, fact: Any, size: int, facts: dict[str, Any]
    ) -> dict[str, Any]:
        """The part's update, as Telegram would have sent the file on its own, with the file's id naming Core's copy."""
        update = self._update(part_update, chat, sender, part, "", facts | {"media": True})
        kind = fact.get("kind") if isinstance(fact, dict) else None
        mime = fact.get("content_type") if isinstance(fact, dict) else None
        mime = mime if isinstance(mime, str) and mime else None
        file: dict[str, Any] = {"file_id": f"{CHANNEL_FILE}{part_update}", "file_size": size}
        if mime is not None:
            file["mime_type"] = mime
        if kind == "image":
            update["message"]["photo"] = [file]
            return update
        if kind == "audio" and mime == "audio/ogg":
            update["message"]["voice"] = file
            return update
        name = facts.get("file_name")
        if not isinstance(name, str) or not name:
            name = _saved_name(fact.get("path")) if isinstance(fact, dict) else None
        if name is not None:
            file["file_name"] = name
        field = {"audio": "audio", "video": "video"}.get(str(kind), "document")
        update["message"][field] = file
        return update

    def _sweep(self) -> None:
        """Core's taken files that no update needs: its update ended (kept, or given up), or none names it and its
        message's spooled copy would have come long ago."""
        self._sweep_served()
        if self.kept is None or not self.kept.is_dir():
            return
        now = self.clock()
        for path in self.kept.iterdir():
            update_id = as_id(path.name)
            state = None if update_id is None else self.journal.state(update_id)
            orphan = state is None and now - path.lstat().st_mtime > ORPHAN_SECONDS
            if orphan or state not in (None, "new"):
                with contextlib.suppress(OSError):
                    path.unlink()

    def _sweep_served(self) -> None:
        """The own Bot API server's copies of members' files (<folder>/<bot>/<kind>/<file>): OpenClaw reads one and
        saves its own copy, which Core takes, so the server's is nobody's once read. Never the server's databases,
        its folder for downloads under way, nor what a link points to."""
        if self.botapi is None or not self.botapi.is_dir():
            return
        now = self._served_at = self.clock()
        for kind in (kind for bot in _folders(self.botapi) for kind in _folders(bot) if kind.name != "temp"):
            with contextlib.suppress(OSError):
                for path in kind.iterdir():
                    info = path.lstat()
                    if (
                        stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)
                    ) and now - info.st_mtime > SERVED_SECONDS:
                        path.unlink()

    def _button_message(self, data: str) -> int | None:
        """The message that carries the button `data` names (ruling of 1b-3: its id is 128 random bits)."""
        row = self.queue.conn.execute(
            "SELECT o.telegram_message_id FROM button_action b JOIN outbound o ON o.idempotency_key = b.outbound_key "
            "WHERE b.id = ?",
            (button_id(data),),
        ).fetchone()
        return None if row is None or row[0] is None else int(row[0])

    def _same(self, update_id: int, chat: int, message_id: int) -> bool:
        """The journal has no other message under this update id (a restore may bring back an older journal)."""
        known = (self.journal.get(update_id) or {}).get("message")
        if not isinstance(known, dict):
            return True
        return known.get("message_id") == message_id and (known.get("chat") or {}).get("id") == chat

    def _now(self) -> str:
        return datetime.fromtimestamp(self.clock(), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _update(
        self, update_id: int, chat: int, sender: int, message_id: int, text: str, facts: dict[str, Any]
    ) -> dict[str, Any]:
        """The update as Telegram sent it to OpenClaw, as far as the gatekeeper reads one."""
        date = facts.get("date")
        seconds = date // 1000 if isinstance(date, int) and not isinstance(date, bool) else int(self.clock())
        message: dict[str, Any] = {
            "message_id": message_id,
            "date": seconds,
            "chat": {"id": chat, "type": "private"},  # OpenClaw takes no group (groupPolicy disabled)
            "from": {"id": sender, "is_bot": False},
        }
        if facts.get("media") is not True:  # a file, a voice note, a sticker: none Core can read yet (1b-5)
            message["text"] = text
        elif (caption := _caption(text)) is not None:  # a file that could not be taken: its private word counts (#657)
            message["caption"] = caption
        if facts.get("album") is not None:
            message["media_group_id"] = facts["album"]
        oversize = facts.get("oversize")
        if isinstance(oversize, dict):  # the gatekeeper answers it too large and keeps its record (v2's way)
            kind, file, caption = oversize["kind"], oversize["file"], oversize.get("caption")
            message[kind] = {"file_id": f"{OVERSIZE_FILE}{update_id}", "file_unique_id": f"oversize{update_id}",
                             **file}  # fmt: skip
            if isinstance(caption, str) and caption:
                message["caption"] = caption
        thread = as_id(facts.get("thread_id"))
        if thread is not None:
            message |= {"message_thread_id": thread, "is_topic_message": True}
        return {"update_id": update_id, "message": message}


def _caption(text: str) -> str | None:
    """A file's own words: OpenClaw's envelope stands for none."""
    return None if _ENVELOPE.match(text) or not text.strip() else text


def _unread_album(chat: int, message_id: int) -> str:
    return f"{UNREAD_ALBUM}{chat}:{message_id}"


def _as_sent(raw: dict[str, Any]) -> dict[str, Any]:
    """What the hooks do not tell of a message, from Telegram's own copy of it, and that it was read there."""
    kept = {key: raw[key] for key in _CHAIN_KEYS if key in raw} | {"as_sent": True}
    if "via_bot" in kept:  # that an inline bot wrote it, never which one
        kept["via_bot"] = True
    if "forward_origin" in kept:  # that it is a forward, never whose words they were
        origin = kept["forward_origin"]
        kept["forward_origin"] = {"type": origin.get("type")} if isinstance(origin, dict) else {}
    return kept


def _file_as_sent(raw: dict[str, Any]) -> dict[str, Any]:
    """Whether a file was forwarded or came by an inline bot (#755), from its raw message. Nothing of what it replies
    to."""
    kept = _as_sent(raw)
    return {key: kept[key] for key in ("forward_origin", "via_bot", "as_sent") if key in kept}


def _behind(message: dict[str, Any], chat: int, sender: int, message_id: int, date: object, within: int) -> bool:
    """The message was sent by the same person into that chat right after the text of `message_id` and `date`."""
    mine = (message.get("chat") or {}).get("id") == chat and (message.get("from") or {}).get("id") == sender
    part, sent = message.get("message_id"), message.get("date")
    if not mine or not isinstance(part, int) or not isinstance(sent, int) or not isinstance(date, int):
        return False
    return part % PART_STRIDE > message_id and 0 <= sent - date <= within


_SHAPE_TOKENS = frozenset({"telegram", "tg", "group", "topic", "direct", "thread"})


def _shape(raw: object) -> str:
    """An id's shape for the log, never the id: digits are N, letters x, the known tokens kept; at most 40 characters
    (review M7: a username form would be a name)."""
    if raw is None:
        return "none"

    def word(match: re.Match[str]) -> str:
        if match.group(0).lower() in _SHAPE_TOKENS:
            return match.group(0)
        return re.sub(r"\d+|[^\W\d_]+", lambda run: "N" if run.group(0)[0].isdigit() else "x", match.group(0))

    return re.sub(r"\w+", word, str(raw))[:40]


_FILE_KINDS = ("document", "video", "audio", "voice", "animation", "video_note")


def _sent_file(raw: dict[str, Any] | None) -> tuple[str, dict[str, Any]] | None:
    """The raw message's file and the key it came under."""
    for kind in _FILE_KINDS:
        item = raw.get(kind) if raw is not None else None
        if isinstance(item, dict):
            return kind, item
    return None


def _sent_name(raw: dict[str, Any] | None) -> str | None:
    """#353: the file's name as the person sent it; OpenClaw's saved name has `_` for its spaces."""
    sent = _sent_file(raw)
    name = sent[1].get("file_name") if sent is not None else None
    return name if isinstance(name, str) and name.strip() and "/" not in name else None


def _answers(message: Mapping[str, Any]) -> bool:
    """Whether the message replies to another. In a topic Telegram marks every one as a reply to the topic itself; a
    plain reply in the chat has a thread id too, and is one."""
    quoted, topic = message.get("reply_to_message"), thread_of(message)
    if topic is not None and isinstance(quoted, dict) and quoted.get("message_id") == topic:
        quoted = None
    return quoted is not None or "external_reply" in message


def _oversize(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    """#364: a file OpenClaw could not take, over what Telegram gives even the own Bot API server: its kind, size,
    name, type and caption, as v2 recorded it."""
    sent = _sent_file(raw)
    if raw is None or sent is None:
        return None
    kind, item = sent
    size = item.get("file_size")
    if not isinstance(size, int) or isinstance(size, bool) or size <= LOCAL_MAX_BYTES:
        return None
    file: dict[str, Any] = {"file_size": size}
    name, mime = _sent_name(raw), item.get("mime_type")
    if name is not None:
        file["file_name"] = name
    if isinstance(mime, str) and mime:
        file["mime_type"] = mime
    return {"kind": kind, "file": file, "caption": raw.get("caption")}


def _alone(raw: dict[str, Any] | None, message_id: int) -> dict[str, Any] | None:
    """The raw message, only when it is the dispatched message itself and no album's: an album's update may be another
    part's (final review of 1b-5, I1)."""
    own = raw is not None and raw.get("message_id") == message_id and raw.get("media_group_id") is None
    return raw if own else None


def _typed(raw: dict[str, Any] | None) -> str | None:
    """The person's own words, with no marks of their formatting: in `text` bold is **...**, and that is no part of a
    password (#890)."""
    words = None if raw is None else raw.get("text", raw.get("caption"))
    return words if isinstance(words, str) else None


def _group(raw: dict[str, Any] | None) -> str | None:
    group = raw.get("media_group_id") if raw is not None else None
    return group if isinstance(group, str) and group else None


class _SentNames:
    """The names the person gave an album's files (#388). OpenClaw leaves out a part it could not fetch, so a file is
    matched to the next part whose name it saved this one under, and whose size it has; a lone file only by its
    message, as its name is all the raw update adds (#353)."""

    def __init__(self, sent: list[dict[str, Any]]) -> None:
        self.sent = sent
        self.next = 0

    def of(self, fact: Any, size: int) -> str | None:
        if len(self.sent) == 1 and self.sent[0].get("media_group_id") is None:
            return _sent_name(self.sent[0])
        saved = _saved_name(fact.get("path")) if isinstance(fact, dict) else None
        if saved is None:
            return None
        for index in range(self.next, len(self.sent)):
            name, item = _sent_name(self.sent[index]), _sent_file(self.sent[index])
            told = item[1].get("file_size") if item is not None else None
            if name is not None and told in (None, size) and _saved_as(name, saved):
                self.next = index + 1
                return name
        return None


def _saved_as(name: str, saved: str) -> bool:
    """OpenClaw saves a name with `_` for what is no letter, digit, dot or dash, and cuts it at 60."""
    stem = Path(saved).stem
    own, kept = (
        "".join(ch for ch in unicodedata.normalize("NFC", text) if ch.isalnum()) for text in (Path(name).stem, stem)
    )
    return own == kept or (len(stem) >= CUT_STEM and own.startswith(kept))


def _saved_name(raw: object) -> str | None:
    """A document's own name from OpenClaw's file name: `<stem>---<uuid><ext>` (1b-5 live capture)."""
    if not isinstance(raw, str):
        return None
    match = _SAVED_NAME.match(os.path.basename(raw))
    if match is None:
        return None
    return match["stem"] + (match["ext"] or "")


def _folders(parent: Path) -> list[Path]:
    """The real folders in `parent`, never a link to one, and not the server's folder for temp files."""
    try:
        return [p for p in parent.iterdir() if p.name != "tmp" and stat.S_ISDIR(p.lstat().st_mode)]
    except OSError:
        return []
