"""The channel feed (#442 PR 2): what the plugin hands Core, built from faketg-shaped updates.

In channel mode OpenClaw polls the family bot, and the plugin's `before_dispatch` hands Core each message's facts over
the signed socket (`index.ts`). These build the same facts for the scripted plugin (tests/channelcore.py), so the plain
suite tests Core on channel mode's own path.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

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
    """The plugin's press facts for a `callback_query` update. A button from before the `klepa:` prefix comes to the
    plugin as a text (`BARE_PRESS`), which does not say which message it was under; what is unknown is left out, as
    JSON leaves out the plugin's `undefined`."""
    callback = update["callback_query"]
    known = str(callback["data"]).startswith("klepa:")
    message = callback.get("message") or {}
    thread = message.get("message_thread_id")
    facts = {
        "callback_id": str(callback["id"]),
        "data": str(callback["data"]),
        "chat_id": str((message.get("chat") or {}).get("id", callback["from"]["id"])),
        "sender_id": str(callback["from"]["id"]),
        "message_id": str(message["message_id"]) if known and "message_id" in message else None,
        "thread_id": str(thread) if thread is not None else None,
    }
    return {name: value for name, value in facts.items() if value is not None}
