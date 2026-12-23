"""The facts of a dialogue, checked by code: what was stored, what came, where and how often."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .telegram import Shown


@dataclass(frozen=True)
class Played:
    """A dialogue as it went. `sent`: the moment of each step."""

    sent: tuple[float, ...]
    begun: datetime  # by the family's clock
    shown: tuple[Shown, ...]  # Klepa's messages to the people of the dialogue
    tab: int | None
    notices: frozenset[int] = frozenset()  # the messages that only said a file is being read, by their ids


@dataclass(frozen=True)
class Verdict:
    what: str
    ok: bool
    found: str


def after(played: Played, step: int) -> list[Shown]:
    """What Klepa wrote between a step and the next one, and is still in the chat. Steps of one second are one."""
    begin = played.sent[step - 1]
    later = [at for at in played.sent[step:] if at - begin >= 1.0]
    return [one for one in played.shown if not one.gone and begin <= one.at < (later[0] if later else float("inf"))]


def _count(check: dict[str, Any], found: int) -> bool:
    if "count" in check:
        return bool(found == check["count"])
    return bool(check.get("min", 0) <= found <= check.get("max", float("inf")))


def _wanted(check: dict[str, Any]) -> str:
    return str(check["count"]) if "count" in check else f"{check.get('min', 0)} to {check.get('max', 'any')}"


def _any(patterns: Sequence[str], texts: Sequence[str]) -> str | None:
    texts = [re.sub(r"\b(\d{1,2})\.00\b", r"\1:00", text) for text in texts]  # a time written with a dot, and no date
    return next((p for p in patterns if any(re.search(p, text, re.IGNORECASE) for text in texts)), None)


def check(one: dict[str, Any], played: Played, conn: sqlite3.Connection) -> Verdict:
    kind = one["kind"]
    if kind in ("messages", "says", "never", "place"):
        step = int(one["after"])
        said = after(played, step)
        if one.get("last"):  # the last of them alone: a reminder, after the answer that promised it
            said = said[-1:]
        texts, which = [message.text for message in said], "the last " if one.get("last") else ""
        if kind == "messages":
            said = [message for message in said if message.message.get("message_id") not in played.notices]
            return Verdict(f"messages after step {step}: {_wanted(one)}", _count(one, len(said)), str(len(said)))
        if kind == "says":
            missing = [pattern for pattern in one["any"] if _any([pattern], texts) is None]
            ok = len(missing) < len(one["any"])
            return Verdict(f"after step {step} {which}says one of {one['any']}", ok, "said" if ok else "none of them")
        if kind == "never":
            hit = _any(one["any"], texts)
            ok = hit is None and bool(texts)  # silence is no good answer
            return Verdict(
                f"after step {step} {which}never says {one['any']}", ok, hit or ("not said" if ok else "nothing")
            )
        wanted = played.tab if one["place"] == "tab" else None
        ok = bool(said) and all(message.thread == wanted for message in said)
        return Verdict(f"answered in {one['place']}", ok, "yes" if ok else str([message.thread for message in said]))
    if kind == "files":
        [found] = conn.execute("SELECT COUNT(*) FROM evidence WHERE channel = 'telegram'").fetchone()
        return Verdict(f"files stored: {_wanted(one)}", _count(one, found), str(found))
    if kind == "fired":
        [found] = conn.execute("SELECT COUNT(*) FROM reminder_firing WHERE state = 'sent'").fetchone()
        return Verdict(f"reminders sent: {_wanted(one)}", _count(one, found), str(found))
    if kind == "worded":  # by the model, and not Core's own template, which goes when the model's turn fails
        [found] = conn.execute("SELECT COUNT(*) FROM reminder_words WHERE state = 'said'").fetchone()
        return Verdict(f"reminders in the model's words: {_wanted(one)}", _count(one, found), str(found))
    if kind == "item":
        rows = conn.execute("SELECT on_date, at_time FROM item WHERE state = 'open'").fetchall()
        day = (played.begun.date() + timedelta(days=int(one["day"]))).isoformat()
        found = sum(row[0] == day and (one.get("time") is None or (row[1] or "")[:5] == one["time"]) for row in rows)
        all_of_them = [f"{row[0]} {row[1]}" for row in rows]
        return Verdict(
            f"dates kept on {day} {one.get('time', '')}: {_wanted(one)}", _count(one, found), str(all_of_them)
        )
    raise ValueError(f"no check is called {kind}")
