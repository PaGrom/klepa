"""Signed provenance cards next to each original (docs/architecture.md: Storage, D24)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .durable import replace_atomically, write_new_atomically
from .signing import sign, verify

CARD_VERSION = 1
# #392: a voice record whose audio was removed: its card keeps the transcript, the removal and the import date. Only
# such a card has the new version: a live record's card stays as it was, so a copy retried after the upgrade matches.
EXPIRED_CARD_VERSION = 2
_FIELDS = (
    "space_id",
    "kind",
    "original_name",
    "disk_name",
    "mime",
    "size",
    "sha256",
    "received_at",
    "channel",
    "chat_id",
    "message_id",
    "authenticated_subject",
    "caption",
)


def build_card(
    row: Mapping[str, Any] | sqlite3.Row, texts: Sequence[Mapping[str, Any]] | None = None
) -> dict[str, Any]:
    """The record's card. An expired one (#392) also holds `texts`, its transcript: the audio is gone."""
    columns = row.keys()  # a Row's `in` looks at its values
    expired = "state" in columns and row["state"] == "expired"
    card: dict[str, Any] = {"card_version": EXPIRED_CARD_VERSION if expired else CARD_VERSION, "evidence_id": row["id"]}
    for key in _FIELDS:
        card[key] = row[key]
    card["tags"] = json.loads(row["tags"] or "[]")
    if "derived_from" in columns and row["derived_from"]:  # a record Core made: its sources, in order
        card["derived_from"] = json.loads(row["derived_from"])
    if expired:
        card["expired"] = {"removed_at": row["removed_at"]}
        card["texts"] = [dict(text) for text in texts or ()]
        card["imported_at"] = row["imported_at"]
    return card


def texts_of(conn: sqlite3.Connection, evidence_id: str) -> list[dict[str, Any]]:
    return [
        {"page": int(row["page"]), "text": str(row["text"]), "extractor": str(row["extractor"])}
        for row in conn.execute(
            "SELECT page, text, extractor FROM evidence_text WHERE evidence_id = ? ORDER BY page", (evidence_id,)
        )
    ]


def card_for(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    """The card of the row as it is now: an expired one with its transcript."""
    columns = row.keys()  # a Row's `in` looks at its values
    expired = "state" in columns and row["state"] == "expired"
    return build_card(row, texts_of(conn, str(row["id"])) if expired else None)


def card_file_name(evidence_id: str) -> str:
    return f"{evidence_id}.card.json"


def write_card(directory: Path, card: dict[str, Any], key: bytes) -> Path:
    return write_new_atomically(directory, card_file_name(card["evidence_id"]), _signed(card, key))


def rewrite_card(directory: Path, card: dict[str, Any], key: bytes) -> Path:
    """Replace the record's card in place (#392), whole or not at all."""
    path = Path(directory) / card_file_name(card["evidence_id"])
    replace_atomically(path, _signed(card, key))
    return path


def _signed(card: dict[str, Any], key: bytes) -> bytes:
    signed = dict(card, signature=sign(key, card))
    return json.dumps(signed, ensure_ascii=False, indent=1, sort_keys=True).encode("utf-8")


def read_card(path: Path, key: bytes) -> dict[str, Any] | None:
    try:
        signed = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(signed, dict):
        return None
    signature = signed.pop("signature", None)
    if not isinstance(signature, str) or not verify(key, signed, signature):
        return None
    return signed
