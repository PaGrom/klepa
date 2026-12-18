"""A record's original as Core sends it back, and the words search looks for: shared by the model's tools and by
workflows (stage 5), which Core runs without a turn."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any

from .names import sanitize_original_name

MIME = re.compile(r"[\w.+-]{1,64}/[\w.+-]{1,128}")
# what get reads and search lists; expired: a voice note whose audio went after 30 days, its transcript kept (#392)
READABLE = ("stored", "processing", "processed", "failed", "too_large", "expired")
SENDABLE = ("stored", "processing", "processed", "failed")  # failed: its text, never its file
# how a file Telegram holds goes back by its id, by what it came as (the owner, 2026-12-05)
BY_ID = {
    "file": ("sendDocument", "document"),
    "photo": ("sendPhoto", "photo"),
    "video": ("sendVideo", "video"),
    "voice": ("sendVoice", "voice"),
    "audio": ("sendAudio", "audio"),
}


def original_document(row: sqlite3.Row, incoming_dir: Path) -> dict[str, Any] | None:
    """The outbox payload that sends the record's original with the name it came with, by Telegram's id where it
    can; None when there is no file to send."""
    held = row["state"] == "too_large" and bool(row["file_id"]) and row["kind"] in BY_ID
    stored = row["state"] in SENDABLE and bool(row["incoming_path"])
    if not (held or stored):
        return None
    # The name and the type came from the sender's device: a control character in either would stop the upload.
    mime = row["mime"] if row["mime"] and MIME.fullmatch(row["mime"]) else "application/octet-stream"
    document: dict[str, Any] = {
        "evidence_id": row["id"],
        "path": str(incoming_dir / row["incoming_path"]) if stored else "",  # none: only Telegram's id
        "sha256": row["sha256"],
        "size": row["size"],
        "mime": mime,
        "name": sanitize_original_name(row["original_name"] or row["disk_name"]),
    }
    if row["sent_file_id"]:  # Core's own upload: kept only when an id it came with was missing or refused
        document["by_id"] = {"method": "sendDocument", "field": "document", "file_id": str(row["sent_file_id"])}
    elif row["file_id"] and row["kind"] in BY_ID:
        method, field = BY_ID[row["kind"]]
        document["by_id"] = {"method": method, "field": field, "file_id": str(row["file_id"])}
    return document


def stems(query: str) -> list[str]:
    """The query's words by their beginnings, so that another form of a word still matches ("insurances" finds
    "insurance"; Russian or Serbian endings likewise): a word keeps all but its last two letters, three at least, so
    that a short word loses its ending too ("cars" finds "car"; found in the live run of 2b-1). Words of one or two
    letters count only when there are no others."""
    words = re.findall(r"\w+", query.casefold())[:8]
    words = [word for word in words if len(word) >= 3] or words
    return sorted({word if len(word) <= 3 else word[: max(3, len(word) - 2)] for word in words})
