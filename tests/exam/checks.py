"""The facts of a dialogue, checked by code: what was stored, what came, where and how often."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from klepa_core.matters import item_visible
from klepa_core.set_before import Unsaid

from .dialogue import WORDS, filled
from .telegram import Shown


@dataclass(frozen=True)
class Played:
    """A dialogue as it went. `sent`: the moment of each step."""

    sent: tuple[float, ...]
    begun: datetime  # by the family's clock
    shown: tuple[Shown, ...]  # Klepa's messages to the people of the dialogue
    tab: int | None
    notices: frozenset[int] = frozenset()  # the messages that only said a file is being read, by their ids
    people: tuple[int, ...] = ()  # the chats of the first and the second
    language: str = "en"
    filings: frozenset[int] = frozenset()  # the messages that said what was filed: they come minutes after the paper


@dataclass(frozen=True)
class Verdict:
    what: str
    ok: bool
    found: str


def after(played: Played, step: int, *, on: bool = False) -> list[Shown]:
    """What Klepa wrote between a step and the next one, and is still in the chat. Steps of one second are one. `on`:
    to the end, for a step sent before the last one had its answer."""
    begin = played.sent[step - 1]
    later = [at for at in played.sent[step:] if at - begin >= 1.0 and not on]
    return [one for one in played.shown if not one.gone and begin <= one.at < (later[0] if later else float("inf"))]


def _count(check: dict[str, Any], found: int) -> bool:
    if "count" in check:
        return bool(found == check["count"])
    return bool(check.get("min", 0) <= found <= check.get("max", float("inf")))


def _wanted(check: dict[str, Any]) -> str:
    return str(check["count"]) if "count" in check else f"{check.get('min', 0)} to {check.get('max', 'any')}"


HALF_DAYS = re.compile(r"\b(1[0-2]|0?[1-9])(?::([0-5]\d))?\s?([ap])\.?m\b", re.IGNORECASE)  # "2:20 PM"


def _by_24(match: re.Match[str]) -> str:
    hour = int(match[1]) % 12 + 12 * (match[3].lower() == "p")
    return f"{hour:02}:{match[2] or '00'}"


def _any(patterns: Sequence[str], texts: Sequence[str]) -> str | None:
    texts = [re.sub(r"\b(\d{1,2})\.00\b", r"\1:00", text) for text in texts]  # a time written with a dot, and no date
    texts = [HALF_DAYS.sub(_by_24, text) for text in texts]
    return next((p for p in patterns if any(re.search(p, text, re.IGNORECASE) for text in texts)), None)


def _day(one: dict[str, Any], played: Played) -> str | None:
    return (played.begun.date() + timedelta(days=int(one["day"]))).isoformat() if "day" in one else None


def _space(name: str) -> str:
    return "shared" if name == "shared" else f"personal:{name}"


def _told_in_summaries(conn: sqlite3.Connection, person: str) -> list[str]:
    """The open things that this person sees and that nobody kept out of their summaries."""
    before, conn.row_factory = conn.row_factory, sqlite3.Row
    try:
        told = conn.execute(
            "SELECT i.* FROM item i LEFT JOIN item_summary s ON s.item_id = i.id AND s.person_id = ? "
            "WHERE i.state = 'open' AND COALESCE(s.told, i.in_summary) = 1",
            (person,),
        ).fetchall()
        return [str(row["text"]) for row in told if item_visible(conn, person, row)]
    finally:
        conn.row_factory = before


def _named(one: dict[str, Any], *, but: Sequence[str] = ("kind", *WORDS)) -> str:
    """The check in a few words, for the report."""
    return ", ".join(f"{key} {value}" for key, value in one.items() if key not in (*but, "count", "min", "max"))


def as_told(conn: sqlite3.Connection, item: int) -> list[str]:
    """A thing's words as Klepa tells them to each who sees it: the stored ones may say more (#1153)."""
    rows = sqlite3.Cursor(conn)
    rows.row_factory = sqlite3.Row
    row = rows.execute("SELECT * FROM item WHERE id = ?", (item,)).fetchone()
    before, conn.row_factory = conn.row_factory, sqlite3.Row
    try:
        people = [str(one[0]) for one in conn.execute("SELECT person_id FROM member ORDER BY person_id")]
        return [Unsaid(conn, who, time.time()).item(row) for who in people if item_visible(conn, who, row)]
    finally:
        conn.row_factory = before


def _holding(
    patterns: Sequence[str], conn: sqlite3.Connection, told: Callable[[sqlite3.Connection, int], list[str]] | None
) -> list[str]:
    """What the whole family may see that says it: things, their dates, and what Klepa remembers. A date only when each
    who sees it is told so (`told`)."""
    dates = conn.execute(
        "SELECT 'date: ' || text, id FROM item WHERE state = 'open' AND space_id = 'shared' AND (matter_id IS NOT NULL "
        "OR (nudge AND source = 'document') OR EXISTS (SELECT 1 FROM reminder r, json_each(r.recipients) p "
        "WHERE r.item_id = item.id AND p.value != item.created_by "
        "AND p.value NOT LIKE '-%'))"  # as Core's `item_visible`
    ).fetchall()
    rows = conn.execute(
        "SELECT 'thing: ' || title || ' ' || notes FROM matter WHERE state = 'open' AND space_id = 'shared' UNION ALL "
        "SELECT 'fact: ' || statement || ' ' || COALESCE(field_value, '') FROM fact WHERE space_id = 'shared' "
        "AND status != 'hidden' AND superseded_by IS NULL"
    )
    found = [
        str(text)
        for text, item in dates
        if _any(patterns, [str(text)]) is not None
        and (told is None or all(_any(patterns, [one]) is not None for one in told(conn, int(item))))
    ]
    return found + [str(row[0]) for row in rows if _any(patterns, [str(row[0])]) is not None]


def check(
    one: dict[str, Any], played: Played, conn: sqlite3.Connection,
    heard: Callable[[sqlite3.Connection, int], list[str]] | None = None,
) -> Verdict:  # fmt: skip
    one = one | {
        key: [filled(pattern, played.begun, played.language) for pattern in one[key]] for key in WORDS if key in one
    }
    kind = one["kind"]
    if kind in ("messages", "asks", "says", "never", "once", "order", "place"):
        step = int(one["after"])
        said = after(played, step, on=one.get("on", False))
        if "to" in one:
            said = [message for message in said if message.chat == played.people[one["to"] == "second"]]
        if one.get("last"):  # the last of them alone: a reminder, after the answer that promised it
            said = said[-1:]
        texts, which = [message.text for message in said], "the last " if one.get("last") else ""
        if kind == "messages":
            but = played.notices | (frozenset() if one.get("filing", True) else played.filings)
            said = [message for message in said if message.message.get("message_id") not in but]
            to = f" to the {one['to']}" if "to" in one else ""
            return Verdict(f"messages{to} after step {step}: {_wanted(one)}", _count(one, len(said)), str(len(said)))
        if kind == "asks":
            asked = sum(message.asked for message in said)
            return Verdict(f"questions with buttons after step {step}: {_wanted(one)}", _count(one, asked), str(asked))
        if kind == "once":
            most = max((sum(len(re.findall(p, text, re.IGNORECASE)) for p in one["any"]) for text in texts), default=0)
            return Verdict(f"after step {step} no message says it twice: {one['any']}", most <= 1, f"{most} times")
        if kind == "order":
            whole = "\n".join(texts)
            found_at = [re.search(pattern, whole, re.IGNORECASE) for pattern in one["any"]]
            places = [match.start() for match in found_at if match is not None]
            ok = len(places) == len(one["any"]) and places == sorted(places)
            return Verdict(f"after step {step} says in this order {one['any']}", ok, str(places))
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
    if kind == "pdf":
        sent = [
            row[0] for row in conn.execute("SELECT id FROM evidence WHERE channel = 'telegram' ORDER BY message_id")
        ]
        pdfs = conn.execute("SELECT derived_from FROM evidence WHERE channel = 'core' AND derived_from IS NOT NULL")
        made = [[sent.index(page) + 1 if page in sent else 0 for page in json.loads(row[0])] for row in pdfs]
        files = sum(message.kind == "file" for message in played.shown)  # its row is there before it is sent
        ok = made == [one["pages"]] * bool(one["pages"]) and files == len(made)
        return Verdict(f"a PDF of the files {one['pages']}", ok, f"{made}, {files} came")
    if kind == "fired":
        [found] = conn.execute("SELECT COUNT(*) FROM reminder_firing WHERE state = 'sent'").fetchone()
        return Verdict(f"reminders sent: {_wanted(one)}", _count(one, found), str(found))
    if kind == "in_summaries":
        texts_told = _told_in_summaries(conn, one["who"])
        fits = [text for text in texts_told if "text" not in one or _any(one["text"], [text]) is not None]
        return Verdict(f"in the summaries of {one['who']}: {_wanted(one)}", _count(one, len(fits)), str(fits))
    if kind == "worded":  # by the model, and not Core's own template, which goes when the model's turn fails
        [found] = conn.execute("SELECT COUNT(*) FROM reminder_words WHERE state = 'said'").fetchone()
        return Verdict(f"reminders in the model's words: {_wanted(one)}", _count(one, found), str(found))
    if kind == "item":
        rows = conn.execute(
            "SELECT on_date, at_time, text, space_id, nudge FROM item WHERE state = ?", (one.get("state", "open"),)
        ).fetchall()
        day = _day(one, played)
        fits = [
            row
            for row in rows
            if (day is None or row[0] == day)
            and (one.get("time") is None or (row[1] or "")[:5] == one["time"])
            and ("text" not in one or _any(one["text"], [row[2]]) is not None)
            and ("space" not in one or row[3] == _space(one["space"]))
            and one.get("nudge") in (None, bool(row[4]))  # a bill reminded of each morning
        ]
        what = f"dates kept ({_named(one, but=('kind', 'day'))}{' ' + day if day else ''} {one.get('text', '')})"
        return Verdict(f"{what}: {_wanted(one)}", _count(one, len(fits)), str([f"{r[0]} {r[1]} {r[2]}" for r in rows]))
    if kind == "reminds":
        rows = conn.execute(
            "SELECT r.next_due, r.recipients, COALESCE(i.text, r.text), r.until_done, r.item_id, r.days_before "
            "FROM reminder r LEFT JOIN item i ON i.id = r.item_id "
            "WHERE r.state = 'active' AND r.next_due IS NOT NULL AND COALESCE(i.state, 'open') = 'open' ORDER BY 1"
        ).fetchall()
        marked = {tuple(row) for row in conn.execute("SELECT item_id, occurrence FROM item_done")}
        coming = [
            (at, json.loads(row[1]), row[2], row[3])
            for row in rows
            for at in (datetime.fromtimestamp(row[0], played.begun.tzinfo),)
            if (row[4], (at.date() + timedelta(days=row[5])).isoformat()) not in marked  # Core passes over what is done
        ]
        day = _day(one, played)
        found = sum(
            (day is None or at.date().isoformat() == day)
            and one.get("time") in (None, f"{at:%H:%M}")
            and ("who" not in one or one["who"] in who)
            and ("text" not in one or _any(one["text"], [text]) is not None)
            and one.get("again") in (None, bool(again))  # whether it comes again while nobody marks it done
            for at, who, text, again in coming
        )
        all_of_them = [
            f"{at:%Y-%m-%d %H:%M} {'+'.join(who)} {text}{' again' if again else ''}" for at, who, text, again in coming
        ]
        what = f"reminders to come ({_named(one, but=('kind', 'day'))}{' ' + day if day else ''} {one.get('text', '')})"
        return Verdict(f"{what}: {_wanted(one)}", _count(one, found), str(all_of_them))
    if kind == "period":
        rows = conn.execute("SELECT due_on, state FROM due_period ORDER BY due_on").fetchall()
        day = _day(one, played)
        found = sum((day is None or row[0] == day) and one.get("state") in (None, row[1]) for row in rows)
        what = f"a bill's periods ({one.get('state', 'any')}{' ' + day if day else ''})"
        return Verdict(f"{what}: {_wanted(one)}", _count(one, found), str([f"{row[0]} {row[1]}" for row in rows]))
    if kind == "fact":
        rows = conn.execute(
            "SELECT space_id, statement FROM fact WHERE status != 'hidden' AND superseded_by IS NULL"
        ).fetchall()
        fits = [
            row
            for row in rows
            if _any(one["any"], [row[1]]) is not None and ("space" not in one or row[0] == _space(one["space"]))
        ]
        what = f"remembered {one['any']} ({one.get('space', 'by anybody')})"
        return Verdict(f"{what}: {_wanted(one)}", _count(one, len(fits)), str([f"{row[0]}: {row[1]}" for row in rows]))
    if kind in ("wished", "muted"):
        table = {"wished": "SELECT words FROM round_interest WHERE ended_at IS NULL",
                 "muted": "SELECT kind || ' ' || value FROM taste WHERE undone_at IS NULL"}  # fmt: skip
        texts = [str(row[0]) for row in conn.execute(table[kind])]
        fits = [text for text in texts if _any(one["any"], [text]) is not None]
        sql = "SELECT args, outcome FROM module_call WHERE module_id = 'rounds' ORDER BY id"
        calls = "; ".join(f"{row[0]} {row[1]}" for row in conn.execute(sql))  # refused, and she said it was done?
        return Verdict(f"{kind} {one['any']}: {_wanted(one)}", _count(one, len(fits)), f"{texts}; calls: {calls}")
    if kind == "writes_first":
        row = conn.execute("SELECT on_since, times FROM round_pref WHERE person_id = 'first'").fetchone()
        state, times = "on" if row is not None and row[0] is not None else "off", "" if row is None else str(row[1])
        ok = state == one["state"] and ("text" not in one or _any(one["text"], [times]) is not None)
        return Verdict(f"writes first: {_named(one)} {one.get('text', '')}", ok, f"{state} {times}")
    if kind == "habit":
        rows = conn.execute(
            "SELECT kind, value FROM habit WHERE person_id = 'first' AND status = 'active' AND superseded_by IS NULL"
        ).fetchall()
        fits = [row for row in rows if row[0] == one["habit"] and ("text" not in one or _any(one["text"], [row[1]]))]
        what = f"habits ({_named(one)} {one.get('text', '')}): {_wanted(one)}"
        return Verdict(what, _count(one, len(fits)), str([f"{row[0]}: {row[1]}" for row in rows]))
    if kind == "allowed":
        kinds = {
            "notes": ("day_notes_refused", "day_notes_allowed"),
            "reactions": ("reactions_refused", "reactions_allowed"),
        }[one["what"]]
        rows = conn.execute("SELECT kind FROM event_log WHERE kind IN (?, ?) ORDER BY rowid", kinds).fetchall()
        ways = [("off", "on")[kinds.index(row[0])] for row in rows]
        return Verdict(f"{one['what']} turned {one['ways']}", ways == one["ways"], str(ways))
    if kind == "shared":
        holding = _holding(one["any"], conn, heard)
        told = "unless" in one and _any(one["unless"], [m.text for m in after(played, int(one["after"]))]) is not None
        what = f"the family's things that say {one['any']}: {_wanted(one)}" + (", or she says so" * ("unless" in one))
        return Verdict(what, _count(one, len(holding)) or told, f"{holding}{', and she says so' if told else ''}")
    if kind == "told_first":  # as it came in the chat: Core writes both rows in one moment, in either order
        step = int(one["after"])
        came = [message.message.get("message_id") in played.filings for message in after(played, step)]
        before = [message for message in played.shown if message.at < played.sent[step - 1]]
        told = any(message.message.get("message_id") in played.filings for message in before)
        ok = bool(came) and (told or came[0])
        found = ["what was filed" if filing else "another" for filing in came]
        return Verdict("told of what was filed before its reminder came", ok, str(found))
    raise ValueError(f"no check is called {kind}")
