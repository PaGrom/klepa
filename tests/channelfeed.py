"""The channel feed (#442 PR 2): what the plugin hands Core, built from faketg-shaped updates.

In channel mode OpenClaw polls the family bot, and the plugin's `before_dispatch` hands Core each message's facts over
the signed socket (`index.ts`). The plain suite feeds Core the same facts, so it tests the gatekeeper on channel mode's
own path. A faketg `FakeTelegram`, never started, builds the updates.
"""

from __future__ import annotations

import asyncio
import sqlite3
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from faketg import FakeTelegram
from helpers import host_peers
from klepa_core.events import EventLog
from klepa_core.evidence import EvidenceStore
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.gatekeeper.receipts import ReceiptBatcher
from klepa_core.gatekeeper.service import Gatekeeper
from klepa_core.host.intake import ChannelIntake
from klepa_core.host.queue import HostQueue
from klepa_core.journal import InboundJournal

# what OpenClaw names a saved file's kind and type, by the message's field (OpenClaw 2026.12's media facts)
_FILES = {
    "photo": ("image", "image/jpeg"),
    "voice": ("audio", "audio/ogg"),
    "audio": ("audio", "audio/mpeg"),
    "video": ("video", "video/mp4"),
    "video_note": ("video", "video/mp4"),
    "document": ("document", None),
    "animation": ("video", "video/mp4"),
    "sticker": ("image", "image/webp"),
}
_EXT = {"photo": ".jpg", "voice": ".ogg", "audio": ".mp3", "video": ".mp4", "video_note": ".mp4", "animation": ".mp4"}


def session_key(chat: int, thread: int | None = None) -> str:
    """OpenClaw's session of a chat, and of a topic in it."""
    base = f"agent:main:telegram:direct:{chat}"
    return base if thread is None else f"{base}:thread:{thread}"


def facts_of(
    update: Mapping[str, Any], *, inbound: Path | None = None, files: Mapping[str, Mapping[str, Any]] | None = None
) -> dict[str, Any]:
    """The plugin's dispatch facts for a `message` update. Ids are strings, as the hook context carries them. A file is
    saved into `inbound`, from faketg's `files`, as OpenClaw saves it (0o644), and listed in `files`."""
    message = update["message"]
    chat = int(message["chat"]["id"])
    thread = message.get("message_thread_id")
    facts: dict[str, Any] = {
        "sender_id": str(message["from"]["id"]),
        "chat_id": str(chat),
        "message_id": str(message["message_id"]),
        "session_key": session_key(chat, thread),
        "text": message.get("text", message.get("caption", "")),
        "date": int(message["date"]) * 1000,
        "update_id": str(update["update_id"]),
    }
    if thread is not None:
        facts["thread_id"] = str(thread)
    sent = next((key for key in _FILES if key in message), None)
    if sent is None:
        return facts
    facts["media"] = True
    if inbound is None or files is None:
        return facts
    meta = message[sent][-1] if sent == "photo" else message[sent]
    kind, content_type = _FILES[sent]
    content_type = meta.get("mime_type", content_type)
    # OpenClaw's own name: `<stem>---<uuid><ext>`, the stem a document's own name (host/intake.py, _SAVED_NAME)
    own = meta.get("file_name") if isinstance(meta.get("file_name"), str) else None
    stem, ext = (own.rsplit(".", 1)[0], "." + own.rsplit(".", 1)[1]) if own and "." in own else (own or sent, "")
    stem = "".join("_" if ch in "/\\\0" else ch for ch in stem)[:60] or sent  # OpenClaw's name is one safe file
    ext = ext if 1 < len(ext) <= 11 and "/" not in ext else ""
    path = inbound / f"{stem}---{uuid.uuid4()}{ext or _EXT.get(sent, '')}"
    path.write_bytes(files[meta["file_id"]]["data"])
    path.chmod(0o644)
    facts["files"] = [{"path": str(path), "content_type": content_type, "kind": kind}]
    return facts


def album_facts(
    parts: list[Mapping[str, Any]], *, inbound: Path | None = None, files: Mapping[str, Mapping[str, Any]] | None = None
) -> dict[str, Any]:
    """OpenClaw's dispatch of an album: one, under its last part's ids, with every part's files in order and the
    caption one of them carries (docs/architecture.md, "What OpenClaw keeps")."""
    each = [facts_of(part, inbound=inbound, files=files) for part in parts]
    facts = dict(each[-1])
    facts["text"] = next((item["text"] for item in each if item["text"]), "")
    facts["files"] = [file for item in each for file in item.get("files", [])]
    if not facts["files"]:
        del facts["files"]
    return facts


def press_of(update: Mapping[str, Any]) -> dict[str, Any]:
    """The plugin's press facts for a `callback_query` update."""
    callback = update["callback_query"]
    message = callback.get("message") or {}
    thread = message.get("message_thread_id")
    facts = {
        "callback_id": str(callback["id"]),
        "data": str(callback["data"]),
        "chat_id": str((message.get("chat") or {}).get("id", callback["from"]["id"])),
        "sender_id": str(callback["from"]["id"]),
        "message_id": str(message["message_id"]) if "message_id" in message else None,
        "thread_id": str(thread) if thread is not None else None,
    }
    return facts


@dataclass
class ChannelFeed:
    """A `ChannelIntake` with its gatekeeper, fed the plugin's facts."""

    intake: ChannelIntake
    conn: sqlite3.Connection
    journal: InboundJournal
    queue: HostQueue
    gatekeeper: Gatekeeper
    outbox: Outbox
    inbound: Path
    tg: FakeTelegram
    raw: dict[int, dict[str, Any]] = field(default_factory=dict)

    async def send(self, update: Mapping[str, Any]) -> bool:
        """The plugin's hand-over of one update: a press, or a message's dispatch (its raw message kept first, as
        OpenClaw keeps it while the dispatch runs). True: Core handled it, no turn."""
        if "callback_query" in update:
            return await self.intake.press(press_of(update))
        self.raw[int(update["update_id"])] = dict(update["message"])
        return await self.intake.dispatch(facts_of(update, inbound=self.inbound, files=self.tg.files))

    async def settle(self) -> None:
        """The file loop's pass, then the batch timer (0 s here) makes the message."""
        await self.intake.process_files()
        for _ in range(5):
            await asyncio.sleep(0)


def build_feed(
    cfg: Any,
    conn: sqlite3.Connection,
    journal: InboundJournal,
    root: Path,
    tg: FakeTelegram,
    api: Any,
    *,
    clock: Any = None,
) -> ChannelFeed:
    """The feed on a core.db, built as Core builds the channel intake (app.py), with the evidence store. `tg` is the
    family bot's faketg, served, and `api` Core's client of it: Core answers presses and sends through it."""
    cfg.incoming_dir.mkdir(mode=0o700, parents=True, exist_ok=True)  # as init_layout makes it
    events = EventLog(conn)
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers(cfg, 2**51 + 7))
    outbox = Outbox(conn, api, events)
    batcher = ReceiptBatcher(outbox, journal, 0.0, cfg.locale, host=queue)
    store = EvidenceStore(conn, cfg.incoming_dir, cfg.documents_dir, b"k" * 32, cfg.timezone, events)
    gatekeeper = Gatekeeper(cfg, api, journal, store, outbox, batcher, events, host=queue)
    inbound = root / "host" / "state" / "media" / "inbound"
    inbound.mkdir(parents=True)
    kept = root / "data" / "channel-files"
    gatekeeper.channel_files = kept
    kw = {} if clock is None else {"clock": clock}
    intake = ChannelIntake(gatekeeper, journal, queue, inbound=inbound, kept=kept, **kw)
    feed = ChannelFeed(intake, conn, journal, queue, gatekeeper, outbox, inbound, tg)

    async def updates(update_id: int) -> dict[str, Any] | None:
        return feed.raw.get(update_id)

    intake.updates = updates
    return feed
