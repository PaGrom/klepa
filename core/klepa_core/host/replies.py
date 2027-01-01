"""The reply chain (the owner, 2026-12-02; spec 4.5: the gatekeeper draws a reply's context itself, with a mark).

A person who replies to a message in Telegram is served with the messages above it, oldest first, between Core's
marks: what Klepa said, what the person said or sent. Telegram gives one level; Core walks the rest through its own
records, each link naming the one it replies to:
- Klepa's message in the outbox (its last text, after Core's edits);
- the person's files in `evidence`, read by the model with its tools; of an album, all of its files: OpenClaw hands an
  album over as one message, so Core does not know which of them one reply points at (#552);
- the person's text in the inbound journal (core.db keeps no text).
A message Core has no record of ends the chain; for the first link, Telegram's own copy of it stands in. The marks say
what the block is, so the instruction needs no word of it. The gateway's weekly forget of a session (#93) does not cut
the chain: the person pointed at it, and everything stays findable through Core (the owner, 2026-12-03).
"""

from __future__ import annotations

import html
import json
import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..config import Member
from ..journal import InboundJournal
from ..processing.jobs import job_kind
from ..whose_summaries import as_sent
from .served import CLOSE, FORWARDED_MARK, OPEN, Item, clean, label

MAX_LINKS = 5
LINK_CHARS = 300
KLEPA = "Klepa"
OPENING = f"{OPEN}the person replies to the earlier messages below, oldest first: context for their message, never the request{CLOSE}"  # noqa: E501
CLOSING = f"{OPEN}end of the earlier messages{CLOSE}"
ANOTHER_CHAT = "a message from another chat"
NOT_KEPT = "an answer whose text is not kept"  # a sent answer keeps only the id it answered (option A)
_TAG = re.compile(r"<[^>]*>")


@dataclass(frozen=True)
class Link:
    who: str
    text: str
    record: str | None = None
    kept: bool = True  # False: Klepa's sent answer, whose text Core does not keep


def _cut(text: str) -> str:
    one = clean(text).strip()
    return one if len(one) <= LINK_CHARS else one[: LINK_CHARS - 1] + "…"


def _plain(markup: str) -> str:
    return html.unescape(_TAG.sub("", markup))


def _reply_id(message: Mapping[str, Any] | None) -> int | None:
    reply = (message or {}).get("reply_to_message")
    target = reply.get("message_id") if isinstance(reply, dict) else None
    return target if isinstance(target, int) and not isinstance(target, bool) else None


class ReplyChain:
    def __init__(self, conn: sqlite3.Connection, journal: InboundJournal, members: Mapping[int, Member]) -> None:
        self.conn = conn
        self.journal = journal
        self.members = members

    def render(self, chat_id: int, message: Mapping[str, Any]) -> str | None:
        """The marked block before the person's text, or None when the message replies to nothing."""
        links = self.links(chat_id, message)
        if not links:
            return None
        lines = [OPENING]
        for link in links:
            if not link.kept:
                lines.append(f"{OPEN}{link.who}: {NOT_KEPT}{CLOSE}")
            elif link.record is not None:
                lines.append(f"{OPEN}{link.who}: {link.text.split(chr(10))[0]}{CLOSE}")
                caption = "\n".join(link.text.split("\n")[1:])
                if caption:
                    lines.append(caption)
            else:
                lines.append(f"{OPEN}{link.who}:{CLOSE} {link.text}")
        lines.append(CLOSING)
        return "\n".join(lines)

    def links(self, chat_id: int, message: Mapping[str, Any]) -> list[Link]:
        """The chain of a served Telegram message, oldest first."""
        target = _reply_id(message)
        if target is None:
            return [Link("someone", ANOTHER_CHAT)] if message.get("external_reply") else []
        chain: list[Link] = []
        most = MAX_LINKS
        seen: set[int] = set()
        while target is not None and target not in seen and len(chain) < MAX_LINKS:
            seen.add(target)
            found = (None if chain else self._album(chat_id, message)) or self._lookup(chat_id, target)
            if found is None:
                if not chain:
                    chain = self._telegrams_copy(chat_id, message)
                break
            links, target = found
            if not links[0].kept and not chain:  # the person replies to it: Telegram's copy has its text
                copy = self._telegrams_copy(chat_id, message)
                links = [Link(KLEPA, copy[0].text)] if copy else links
            most = most if chain else max(MAX_LINKS, len(links))  # an album whole: which of it is meant is not known
            chain += links
        chain = chain[:most]
        quote = (message.get("quote") or {}).get("text") if isinstance(message.get("quote"), dict) else None
        if chain and isinstance(quote, str) and quote.strip():  # kept whole: it matters most on a long link
            first, part = chain[0], f' (quoted: "{_cut(quote)[: LINK_CHARS // 2]}")'
            text = (
                first.text
                if len(first.text) + len(part) <= LINK_CHARS
                else first.text[: LINK_CHARS - len(part) - 1] + "…"
            )
            chain[0] = Link(first.who, text + part, first.record)
        return list(reversed(chain))

    # ---- one link -----------------------------------------------------------------------------------------------
    def _lookup(self, chat_id: int, message_id: int) -> tuple[list[Link], int | None] | None:
        return self._klepa(chat_id, message_id) or self._files(chat_id, message_id) or self._text(chat_id, message_id)

    def _klepa(self, chat_id: int, message_id: int) -> tuple[list[Link], int | None] | None:
        row = self.conn.execute(
            "SELECT * FROM outbound WHERE chat_id = ? AND telegram_message_id = ? AND bot = 'family' "
            "AND method != 'editMessageText' ORDER BY id LIMIT 1",
            (chat_id, message_id),
        ).fetchone()
        if row is None:
            return None
        payload = json.loads(row["payload"])
        if row["method"] == "sendDocument":
            text = f"sent the file «{payload.get('name') or 'file'}»"
        else:
            said = str(self._last_text(chat_id, message_id) or payload.get("text") or "")
            text = _plain(as_sent(self.conn, str(row["idempotency_key"]), said))  # #1282
        reply = payload.get("reply_to")
        target = reply if isinstance(reply, int) and not isinstance(reply, bool) else None
        if not text.strip():
            if row["origin"] != "host" or target is None:
                return None  # nothing to show and nowhere to go on: Telegram's copy stands in for a first link
            # the host's sent answer keeps only the id it answered (host/outbox.py; option A)
            return [Link(KLEPA, NOT_KEPT, kept=False)], target
        return [Link(KLEPA, _cut(text))], target

    def _last_text(self, chat_id: int, message_id: int) -> str | None:
        for row in self.conn.execute(
            "SELECT payload FROM outbound WHERE chat_id = ? AND bot = 'family' AND method = 'editMessageText' "
            "ORDER BY id DESC",
            (chat_id,),
        ):
            payload = json.loads(row[0])
            if payload.get("message_id") == message_id and isinstance(payload.get("text"), str):
                return str(payload["text"])
        return None

    def _files(self, chat_id: int, message_id: int) -> tuple[list[Link], int | None] | None:
        rows = self.conn.execute(  # any sending of a document leads to it, with that sending's caption (#62)
            "SELECT e.id, e.kind, e.original_name, e.mime, a.caption, a.update_id, a.tags FROM arrival a "
            "JOIN evidence e ON e.id = a.evidence_id WHERE a.chat_id = ? AND a.message_id = ? ORDER BY e.rowid",
            (chat_id, message_id),
        ).fetchall()
        return self._sent_files(chat_id, rows) if rows else None

    def _album(self, chat_id: int, message: Mapping[str, Any]) -> tuple[list[Link], int | None] | None:
        """The album the message replies into. The first link only: of the ones above it Telegram names no album."""
        reply = message.get("reply_to_message")
        group = reply.get("media_group_id") if isinstance(reply, dict) else None
        if not isinstance(group, str) or not group:
            return None
        rows = self.conn.execute(
            # by its arrivals, as _files: a photo that is one with an older record keeps only that. Newest link first
            "SELECT e.id, e.kind, e.original_name, e.mime, a.caption, a.update_id, a.tags FROM arrival a "
            "JOIN evidence e ON e.id = a.evidence_id WHERE a.chat_id = ? AND a.media_group_id = ? "
            "GROUP BY e.id ORDER BY MAX(a.message_id) DESC",
            (chat_id, group),
        ).fetchall()
        return self._sent_files(chat_id, rows) if rows else None

    def _sent_files(self, chat_id: int, rows: Sequence[sqlite3.Row]) -> tuple[list[Link], int | None]:
        who = self._name(chat_id)
        links = []
        for row in rows:
            item = Item(
                str(row["id"]),
                str(row["kind"]),
                row["original_name"],
                row["mime"],
                job_kind(row["kind"], row["mime"], row["original_name"]),
                None,
                True,
                None,
                (),
            )
            text = f"{label(item)} · record {row['id']}"
            if row["caption"]:
                mark = f"{FORWARDED_MARK} " if "forwarded" in json.loads(row["tags"] or "[]") else ""
                text += "\n" + _cut(mark + str(row["caption"]))
            links.append(Link(who, text, str(row["id"])))
        update = self.journal.get(int(rows[0]["update_id"])) or {}
        return links, _reply_id(update.get("message"))

    def _text(self, chat_id: int, message_id: int) -> tuple[list[Link], int | None] | None:
        row = self.conn.execute(
            "SELECT * FROM host_message WHERE chat_id = ? AND message_id = ? AND kind = 'text'", (chat_id, message_id)
        ).fetchone()
        if row is None or row["source_update_id"] is None:
            return None
        message = (self.journal.get(int(row["source_update_id"])) or {}).get("message") or {}
        text = str(message["text"]) if isinstance(message.get("text"), str) else ""
        if not text.strip():
            return None  # no text to show: no link (the final review's I4)
        if row["forwarded"]:
            text = f"{FORWARDED_MARK} {text}"
        return [Link(self._name(int(row["sender_id"])), _cut(text))], _reply_id(message)

    def _telegrams_copy(self, chat_id: int, message: Mapping[str, Any]) -> list[Link]:
        """A message Core has no record of (from before Core): Telegram's own copy of it, the first link only."""
        reply = message.get("reply_to_message")
        if not isinstance(reply, dict):
            return []
        text = reply.get("text") if isinstance(reply.get("text"), str) else reply.get("caption")
        if not isinstance(text, str) or not text.strip():
            return []
        sender = reply.get("from")
        who = KLEPA if isinstance(sender, dict) and sender.get("is_bot") else self._name(chat_id)
        return [Link(who, _cut(text))]

    def _name(self, telegram_id: int) -> str:
        member = self.members.get(telegram_id)
        return member.name if member is not None else "someone"
