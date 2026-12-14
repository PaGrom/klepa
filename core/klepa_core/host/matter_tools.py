"""The model's tools for matters and items (matters PR 2/4; design 2026-12-14-klepa-matters, §5.2 and §5.6).

`matters` finds and shows what Klepa keeps; `matter` makes, changes and closes a thing and links its records. Ids the
model sees carry a prefix, `m` for a matter and `i` for an item, so one is never taken for the other.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, time, timedelta
from typing import Any

from .. import matters
from ..recurrence import Rule, next_occurrence, place
from ..reminders import Reminders
from .tools import Caller, Tool, ToolBox, ToolRefused, _record

KINDS = {"m": "a matter", "i": "an item"}
MATTERS_SHOWN = 20
ITEMS_PER_MATTER = 5
LOOSE_SHOWN = 50


def _ident(value: object, prefix: str) -> int:
    text = str(value).strip()
    if text[:1] in KINDS and text[1:].isdigit():
        if text[0] == prefix:
            return int(text[1:])
        raise ToolRefused(f"{text} is {KINDS[text[0]]}; {KINDS[prefix]}'s id starts with {prefix}")
    raise ToolRefused(f"{KINDS[prefix]}'s id is like {prefix}12")


def _reminders(box: ToolBox) -> Reminders:
    if box.reminders is None:
        raise ToolRefused("Klepa keeps no reminders here")
    return box.reminders


def _next(rule: Rule, on_date: date, today: date, zone: Any) -> date | None:
    after = place(today, time(0), zone) - timedelta(microseconds=1)
    found = next_occurrence(rule, on_date, time(0), zone, after)
    return None if found is None else found.date()


def _waits(conn: sqlite3.Connection, item: int) -> str | None:
    """The occurrence its latest ✅ still waits for, if any."""
    row = conn.execute(
        "SELECT f.item_occurrence FROM reminder_firing f JOIN reminder r ON r.id = f.reminder_id "
        f"WHERE r.item_id = ? AND r.until_done = 1 AND r.state != 'cancelled' AND f.state = 'sent' "
        f"AND {matters.FIRING_OPEN} ORDER BY f.due_at DESC, f.id DESC LIMIT 1",
        (item,),
    ).fetchone()
    return None if row is None else str(row[0])


def item_view(box: ToolBox, item: sqlite3.Row) -> dict[str, Any]:
    reminders = _reminders(box)
    today = reminders.zone_now().date()
    rule = Rule.from_json(item["rule"]) if item["rule"] else Rule("once")
    on_date = None if item["on_date"] is None else date.fromisoformat(str(item["on_date"]))
    following = None if on_date is None else _next(rule, on_date, today, reminders.zone)
    shown = []
    for row in box.conn.execute(
        "SELECT * FROM reminder WHERE item_id = ? AND state = 'active' ORDER BY days_before DESC, id", (item["id"],)
    ):
        shown.append(
            {
                "days_before": int(row["days_before"]),
                "time": str(row["at_time"]),
                "for": reminders.names(json.loads(row["recipients"])),
                "comes_again": {"every": row["again_every"], "times": row["again_times"]}
                if row["until_done"]
                else None,
                "next": None if row["next_due"] is None else reminders.moment(reminders._local(float(row["next_due"]))),
            }
        )
    return {
        "id": f"i{item['id']}",
        "text": str(item["text"]),
        "date": item["on_date"],
        "time": item["at_time"],
        "until": item["end_date"],
        "repeat": None if rule.kind == "once" else json.loads(rule.to_json()),
        "todo": bool(item["todo"]),
        "next": None if following is None else following.isoformat(),
        "waits_done": _waits(box.conn, int(item["id"])),
        "reminders": shown,
    }


def _matter_view(box: ToolBox, caller: Caller, matter: sqlite3.Row, items_limit: int | None) -> dict[str, Any]:
    items = matters.items_of(box.conn, int(matter["id"]), caller.person_id)
    return {
        "id": f"m{matter['id']}",
        "title": matters.title_of(box.conn, matter),
        "notes": str(matter["notes"]),
        "state": str(matter["state"]),
        "records": [
            {"id": str(row["id"]), "label": str(row["label"])}
            for row in matters.records_of(box.conn, int(matter["id"]))
        ],
        "items": [item_view(box, row) for row in items[:items_limit]],
    }


def _matter_row(box: ToolBox, caller: Caller, value: object) -> sqlite3.Row:
    row: sqlite3.Row | None = box.conn.execute(
        "SELECT * FROM matter WHERE id = ? AND state != 'removed'", (_ident(value, "m"),)
    ).fetchone()
    if row is None or not matters.matter_visible(row, caller.person_id):
        raise ToolRefused("no such matter")
    return row


def _matters(box: ToolBox, caller: Caller, params: dict[str, Any]) -> Any:
    _reminders(box)
    if "id" in params:
        return {"matter": _matter_view(box, caller, _matter_row(box, caller, params["id"]), None)}
    query = str(params.get("query") or "").strip()
    rows = (
        matters.find(box.conn, caller.person_id, query, MATTERS_SHOWN)
        if query
        else matters.open_matters(box.conn, caller.person_id)[:MATTERS_SHOWN]
    )
    answer: dict[str, Any] = {"matters": [_matter_view(box, caller, row, ITEMS_PER_MATTER) for row in rows]}
    if not query:
        loose = matters.items_of(box.conn, None, caller.person_id)[:LOOSE_SHOWN]
        answer["loose"] = [item_view(box, row) for row in loose]
    return answer


def _link(box: ToolBox, caller: Caller, matter: int, space: str, records: list[str], now: float) -> None:
    for ident in records:
        record = _record(box, caller, ident)
        if space == "shared" and record["space_id"] != "shared":
            raise ToolRefused("a family thing takes only family records")
        matters.link_record(box.conn, matter, str(record["id"]), caller.person_id, now)


def _matter(box: ToolBox, caller: Caller, params: dict[str, Any]) -> Any:
    from ..db import transaction

    title = str(params["title"]).strip()
    notes = None if params.get("notes") is None else str(params["notes"]).strip()
    if not title or len(title) > matters.TITLE_CHARS:
        raise ToolRefused(f"title: one line of at most {matters.TITLE_CHARS} characters")
    if notes is not None and len(notes) > matters.NOTES_CHARS:
        raise ToolRefused(f"notes: at most {matters.NOTES_CHARS} characters; keep them short and current")
    records = [str(item) for item in params.get("records", [])]
    now = box.clock()
    with transaction(box.conn):
        if "id" in params:
            row = _matter_row(box, caller, params["id"])
            matter, space = int(row["id"]), str(row["space_id"])
            state = None if "close" not in params else ("closed" if params["close"] else "open")
            matters.update_matter(box.conn, matter, title=title, notes=notes, state=state, now=now)
            _link(box, caller, matter, space, records, now)
            status = state or "changed"
        else:
            space = f"personal:{caller.person_id}" if params.get("private") else "shared"
            found = matters.same_title(box.conn, space, title)
            if found is not None:
                return {"status": "already there", "id": f"m{found}", "say": "Use this one; change it with its id"}
            matter = matters.new_matter(
                box.conn, space_id=space, title=title, notes=notes or "", created_by=caller.person_id, now=now
            )
            _link(box, caller, matter, space, records, now)
            status = "made"
    return {"status": status, "id": f"m{matter}"}


MATTERS_TOOL = Tool(
    "matters",
    "What Klepa keeps: things (a trip, a bill, a policy) with their dates, to-dos and reminders, and loose items. "
    "query finds things by words; id shows one whole. Look here before making a thing: use one that fits.",
    {"query": {"type": "string"}, "id": {"type": "string", "description": "A matter's id, like m3"}},
    (),
    _matters,
)
MATTER_TOOL = Tool(
    "matter",
    "Make a thing, or change one by its id: its title in the person's words, short notes Klepa keeps current, "
    "records to link. A family thing takes only family records. close: true when it is over; false opens it again.",
    {
        "id": {"type": "string"},
        "title": {"type": "string", "description": "One line, in the person's language"},
        "notes": {"type": "string"},
        "records": {"type": "array", "items": {"type": "string"}},
        "private": {"type": "boolean", "description": "Only the person's own thing"},
        "close": {"type": "boolean"},
    },
    ("title",),
    _matter,
)
MATTER_TOOLS: tuple[Tool, ...] = (MATTERS_TOOL, MATTER_TOOL)
