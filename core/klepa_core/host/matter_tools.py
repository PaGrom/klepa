"""The model's tools for matters and items (matters PR 2/4; design 2026-12-14-klepa-matters, §5.2 and §5.6).

`matters` finds and shows what Klepa keeps; `matter` makes, changes and closes a thing and links its records. Ids the
model sees carry a prefix, `m` for a matter and `i` for an item, so one is never taken for the other.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any

from .. import matters
from ..db import transaction
from ..recurrence import DEFAULT_TIME, FLEXIBLE, Rule, next_occurrence, place
from ..reminders import QuietHours, ReminderRefused, Reminders
from .tools import (
    ASK_NIGHT,
    REPEAT_SCHEMA,
    SAID_SET,
    Caller,
    Tool,
    ToolBox,
    ToolRefused,
    _comes_again,
    _deadline_fact,
    _night,
    _recipients,
    _record,
    _saw_a_record,
    _today,
)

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


# ---- plan: an item and its reminders ---------------------------------------------------------------------------------
SAME_ITEM = (
    "Not made: the same is there already (its id and reminders above). Asked again, it is most likely a change: ask "
    "whether to change it (plan with its id); a second one only if they say so, then call again with again: true"
)
NOT_TODO = "comes_again is for something to do (todo): something that just happens is told once"
REPEAT_LEAD = (
    "a repeating item reminds on its own days: days_before 0, and give the item the days the reminder should come"
)


@dataclass
class _Entry:
    """One wanted reminder of an item, worked out and checked before anything is written."""

    days_before: int
    recipients: list[str]
    start: date
    at: time
    exact: bool
    first_at: datetime | None
    until_done: bool
    every: str
    times: int | None
    night: bool
    first: datetime | None = None
    night_ok: bool = False

    def key(self) -> tuple[object, ...]:
        return (self.days_before, self.at.strftime("%H:%M"), self.exact, tuple(sorted(self.recipients)))

    def cadence(self) -> tuple[object, ...]:
        return (self.until_done, self.every if self.until_done else None, self.times if self.until_done else None)


def _day(value: object, name: str) -> date:
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise ToolRefused(f"{name} must be YYYY-MM-DD") from None


def _clock(params: dict[str, Any]) -> tuple[time, bool] | None:
    """A time asked: exact, or a part of the day."""
    if "time" in params:
        try:
            return time.fromisoformat(str(params["time"])), True
        except ValueError:
            raise ToolRefused("time must be HH:MM") from None
    if "part" in params:
        return FLEXIBLE[str(params["part"])], False
    return None


def _entries(
    box: ToolBox,
    caller: Caller,
    wanted: list[Any],
    rule: Rule,
    day: date | None,
    item_clock: tuple[time, bool] | None,
    todo: bool,
) -> list[_Entry]:
    reminders = _reminders(box)
    entries = []
    for raw in wanted:
        if not isinstance(raw, dict):
            raise ToolRefused("remind: a list of {days_before, time or part, for, comes_again, night}")
        if day is None:
            raise ToolRefused("a reminder needs the item's date: give it one, or plan it without remind")
        lead = raw.get("days_before", 0)
        if not isinstance(lead, int) or isinstance(lead, bool) or lead < 0:
            raise ToolRefused("days_before: a whole number of days, 0 or more")
        if lead and rule.kind != "once":
            raise ToolRefused(REPEAT_LEAD)
        if not todo and raw.get("comes_again") is not None:
            raise ToolRefused(NOT_TODO)
        every, times = _comes_again(raw.get("comes_again"))
        clock = _clock(raw) or item_clock or (DEFAULT_TIME, False)
        start = day - timedelta(days=lead)
        start, at, exact, first_at = _today(reminders, rule, start, clock[0], clock[1])
        entries.append(
            _Entry(
                lead,
                _recipients(box, caller, str(raw.get("for", "me"))),
                start,
                at,
                exact,
                first_at,
                todo,
                every,
                times,
                bool(raw.get("night", False)),
            )
        )
    return entries


def _checked(reminders: Reminders, caller: Caller, text: str, rule: Rule, entry: _Entry) -> dict[str, Any] | None:
    """Every check the reminder's making would make, now: None, or the answer that stops the whole call."""
    try:
        entry.first = reminders.prepare(
            caller.person_id, entry.recipients, text, rule, entry.start, entry.at, entry.exact, False
        )
    except QuietHours as exc:
        entry.first = exc.moment
        entry.night_ok = _night(reminders, caller, exc.moment, entry.night)
        if not entry.night_ok:
            return {"status": "not_set", "reason": "quiet hours", "when": reminders.moment(exc.moment),
                    "say": ASK_NIGHT}  # fmt: skip
    except ReminderRefused as exc:
        raise ToolRefused(str(exc)) from None
    return None


def _add(
    box: ToolBox, caller: Caller, item: int, text: str, rule: Rule, entry: _Entry, private: bool
) -> dict[str, Any]:
    reminders = _reminders(box)
    first = entry.first or entry.start
    if any(person != caller.person_id for person in entry.recipients) and _saw_a_record(box, caller):
        payload = {"recipients": entry.recipients, "text": text, "rule": rule.to_json(),
                   "start": entry.start.isoformat(), "at": entry.at.strftime("%H:%M"), "exact": entry.exact,
                   "night_ok": entry.night_ok, "private": private, "run_id": caller.run_id,
                   "first": (entry.first_at or first).isoformat(),
                   "first_at": None if entry.first_at is None else entry.first_at.isoformat(),
                   "until_done": entry.until_done, "fact": None, "again_every": entry.every,
                   "again_times": entry.times, "item": item, "days_before": entry.days_before}  # fmt: skip
        reminders.ask(caller.person_id, caller.chat_id, caller.message_id, payload)
        say = "Not set: Core adds its button under your answer for the person to press; never say it is set"
        return {"status": "waits_for_the_persons_button", "say": say}
    try:
        created = reminders.create(
            creator=caller.person_id, recipients=entry.recipients, text=text, rule=rule, start=entry.start,
            at=entry.at, exact=entry.exact, night_ok=entry.night_ok, private=private, run_id=caller.run_id,
            until_done=entry.until_done, again_every=entry.every, again_times=entry.times, first_at=entry.first_at,
            item=item, days_before=entry.days_before,
        )  # fmt: skip
    except ReminderRefused as exc:
        raise ToolRefused(str(exc)) from None
    answer = {"status": "set", "reminder": created.id, "when": reminders.moment(created.first),
              "for": reminders.names(entry.recipients),
              "comes_again": {"every": entry.every, "times": entry.times} if entry.until_done else None}  # fmt: skip
    if entry.first is not None and created.first != entry.first:  # its first time today, then the rule's
        answer["then"] = reminders.moment(entry.first)
    return answer


def _item_row(box: ToolBox, caller: Caller, value: object) -> sqlite3.Row:
    row: sqlite3.Row | None = box.conn.execute("SELECT * FROM item WHERE id = ?", (_ident(value, "i"),)).fetchone()
    if row is None or row["state"] == "cancelled" or not matters.item_visible(box.conn, caller.person_id, row):
        raise ToolRefused("no such item")
    return row


def _fact_day(box: ToolBox, fact: tuple[str, int] | None) -> date | None:
    if fact is None:
        return None
    row = box.conn.execute("SELECT field_value FROM fact WHERE key = ? AND version = ?", fact).fetchone()
    try:
        return None if row is None else date.fromisoformat(str(row[0]))
    except ValueError:
        return None


def _plan(box: ToolBox, caller: Caller, params: dict[str, Any]) -> Any:
    if "id" in params:
        return _change(box, caller, params)
    reminders = _reminders(box)
    text = str(params.get("text") or "").strip()
    if not text:
        raise ToolRefused("a new item needs its text")
    try:
        rule = Rule.parse(params["repeat"]) if "repeat" in params else Rule("once")
    except ValueError as exc:
        raise ToolRefused(str(exc)) from None
    fact = _deadline_fact(box, caller, params.get("fact"))
    day = _day(params["date"], "date") if "date" in params else _fact_day(box, fact)
    until = _day(params["until"], "until") if "until" in params else None
    if until is not None and (day is None or until < day):
        raise ToolRefused("until is the last day of a span: on or after its date")
    todo = bool(params.get("todo", True))
    clock = _clock(params)
    private = bool(params.get("private", False))
    matter = None if params.get("matter") is None else _open_matter(box, caller, params["matter"])
    space = str(matter["space_id"]) if matter is not None else (f"personal:{caller.person_id}" if private else "shared")
    entries = _entries(box, caller, list(params.get("remind", [])), rule, day, clock, todo)
    if not params.get("again"):
        same = matters.same_item(box.conn, caller.person_id, text, day)
        if same is not None:
            row = box.conn.execute("SELECT * FROM item WHERE id = ?", (same,)).fetchone()
            return {"status": "already there", "id": f"i{same}", "item": item_view(box, row), "say": SAME_ITEM}
    for entry in entries:
        stop = _checked(reminders, caller, text, rule, entry)
        if stop is not None:
            return stop
    now = box.clock()
    with transaction(box.conn):
        item = matters.new_item(
            box.conn, space_id=space, created_by=caller.person_id, text=text, on_date=day,
            rule=None if day is None else rule, todo=todo, fact=fact, now=now,
        )  # fmt: skip
        matters.update_item(
            box.conn, item, now,
            at_time=clock[0].strftime("%H:%M") if clock is not None and clock[1] else None,
            end_date=None if until is None else until.isoformat(),
            matter_id=None if matter is None else int(matter["id"]),
        )  # fmt: skip
    answers = [_add(box, caller, item, text, rule, entry, private) for entry in entries]
    first = next((answer["reminder"] for answer in answers if "reminder" in answer), None)
    if fact is None and first is not None and box.deadlines is not None:  # #143 until PR 3 (the plan's ruling 8)
        box.deadlines.bind_new(int(first))
    return {"status": "planned", "id": f"i{item}", "matter": None if matter is None else f"m{matter['id']}",
            "reminders": answers, "say": SAID_SET}  # fmt: skip


def _open_matter(box: ToolBox, caller: Caller, value: object) -> sqlite3.Row:
    row = _matter_row(box, caller, value)
    if row["state"] != "open":
        raise ToolRefused("that thing is closed: open it again with matter (close: false) first")
    return row


def _change(box: ToolBox, caller: Caller, params: dict[str, Any]) -> Any:
    """The item changed: its fields, then every reminder follows its date, then the reminders' set if given. Each
    moment is checked first; a night not yet allowed changes nothing (the plan's ruling 6)."""
    reminders = _reminders(box)
    row = _item_row(box, caller, params["id"])
    item = int(row["id"])
    text = str(params.get("text") or row["text"]).strip()
    rule = Rule.from_json(row["rule"]) if row["rule"] else Rule("once")
    if "repeat" in params:
        try:
            wanted_rule = Rule.parse(params["repeat"])
        except ValueError as exc:
            raise ToolRefused(str(exc)) from None
        if wanted_rule != rule and reminders.on_item(item, ("active",)):
            raise ToolRefused("its repeat cannot change while it has reminders: drop it and plan it anew")
        rule = wanted_rule
    old_day = None if row["on_date"] is None else date.fromisoformat(str(row["on_date"]))
    day = _day(params["date"], "date") if "date" in params else old_day
    until = _day(params["until"], "until") if "until" in params else (
        None if row["end_date"] is None else date.fromisoformat(str(row["end_date"]))
    )  # fmt: skip
    if until is not None and (day is None or until < day):
        raise ToolRefused("until is the last day of a span: on or after its date")
    todo = bool(params.get("todo", bool(row["todo"])))
    clock = _clock(params)
    item_clock = clock or (None if row["at_time"] is None else (time.fromisoformat(str(row["at_time"])), True))
    matter = None if params.get("matter") is None else _open_matter(box, caller, params["matter"])
    fact = _deadline_fact(box, caller, params["fact"]) if "fact" in params else None
    moves: list[tuple[sqlite3.Row, _Entry]] = []
    if day != old_day and day is not None:
        for reminder in reminders.on_item(item):
            start = day - timedelta(days=int(reminder["days_before"]))
            anchored, at, exact = reminders.planned(caller.person_id, int(reminder["id"]), start, None, None)
            start, at, exact, first_at = _today(reminders, anchored, start, at, exact)
            entry = _Entry(int(reminder["days_before"]), json.loads(reminder["recipients"]), start, at, exact,
                           first_at, todo, str(reminder["again_every"]), reminder["again_times"],
                           bool(params.get("night", False)))  # fmt: skip
            stop = _checked(reminders, caller, text, anchored, entry)
            if stop is not None:
                return stop
            moves.append((reminder, entry))
    wanted = None if "remind" not in params else _entries(
        box, caller, list(params["remind"]), rule, day, item_clock, todo
    )  # fmt: skip
    plan = _reconciled(reminders, item, moves, wanted)
    for entry in plan["new"]:
        stop = _checked(reminders, caller, text, rule, entry)
        if stop is not None:
            return stop
    now = box.clock()
    fields: dict[str, object] = {"text": text, "todo": int(todo), "rule": None if day is None else rule.to_json()}
    fields |= {"on_date": None if day is None else day.isoformat(),
               "end_date": None if until is None else until.isoformat()}  # fmt: skip
    if clock is not None:
        fields["at_time"] = clock[0].strftime("%H:%M") if clock[1] else None
    if matter is not None:
        fields |= {"matter_id": int(matter["id"]), "space_id": str(matter["space_id"])}
    if fact is not None:
        fields |= {"fact_key": fact[0], "fact_version": fact[1]}
    with transaction(box.conn):
        matters.update_item(box.conn, item, now, **fields)
        box.conn.execute("UPDATE reminder SET text = ?, until_done = ? WHERE item_id = ? AND state != 'cancelled'",
                         (text, int(todo) and 1, item))  # fmt: skip
    answers: list[dict[str, Any]] = []
    try:
        for reminder, entry in moves:
            first, _ = reminders.move(caller.person_id, int(reminder["id"]), entry.start, entry.at, entry.exact,
                                      night_ok=entry.night_ok, first_at=entry.first_at)  # fmt: skip
            answers.append({"status": "moved", "reminder": int(reminder["id"]), "when": reminders.moment(first)})
        for reminder in plan["gone"]:
            reminders.cancel(caller.person_id, int(reminder["id"]), item_too=False)
        for reminder, entry in plan["cadence"]:
            meaning = reminders.set_again(caller.person_id, int(reminder["id"]),
                                          entry.every if entry.until_done else "never", entry.times)  # fmt: skip
            applies = {"now": "now: the last one comes again", "stopped": "now: it comes no more"}.get(
                meaning, "from its next time"
            )
            answers.append({"status": "changed", "reminder": int(reminder["id"]), "applies": applies})
    except ReminderRefused as exc:
        raise ToolRefused(str(exc)) from None
    answers += [_add(box, caller, item, text, rule, entry, False) for entry in plan["new"]]
    return {"status": "changed", "id": f"i{item}", "matter": None if row["matter_id"] is None and matter is None
            else f"m{matter['id'] if matter is not None else row['matter_id']}", "reminders": answers,
            "say": "Changed. Say it in your own words; Core adds nothing"}  # fmt: skip


def _reconciled(
    reminders: Reminders, item: int, moves: list[tuple[sqlite3.Row, _Entry]], wanted: list[_Entry] | None
) -> dict[str, Any]:
    """§5.9 call 5: the wanted set against what the item has. Same day, time and people: kept, its cadence changed
    in place if it differs; the rest of what it has goes; the rest of what is wanted comes."""
    if wanted is None:
        return {"gone": [], "cadence": [], "new": []}
    moved = {int(reminder["id"]): entry for reminder, entry in moves}
    have = []
    for reminder in reminders.on_item(item, ("active",)):
        entry = moved.get(int(reminder["id"]))
        key = entry.key() if entry is not None else (
            int(reminder["days_before"]), str(reminder["at_time"]), bool(reminder["exact"]),
            tuple(sorted(json.loads(reminder["recipients"]))),
        )  # fmt: skip
        cadence = (bool(reminder["until_done"]), str(reminder["again_every"]) if reminder["until_done"] else None,
                   reminder["again_times"] if reminder["until_done"] else None)  # fmt: skip
        have.append((reminder, key, cadence))
    gone, cadence_changes, new = [], [], []
    left = list(have)
    for entry in wanted:
        match = next((found for found in left if found[1] == entry.key()), None)
        if match is None:
            new.append(entry)
            continue
        left.remove(match)
        if match[2] != entry.cadence():
            cadence_changes.append((match[0], entry))
    gone = [found[0] for found in left]
    return {"gone": gone, "cadence": cadence_changes, "new": new}


REMIND_ENTRY: dict[str, Any] = {
    "type": "object",
    "properties": {
        "days_before": {"type": "integer", "description": "0: on the item's day; a repeat takes 0 only"},
        "time": {"type": "string"},
        "part": {"type": "string", "enum": ["morning", "day", "evening"]},
        "for": {"type": "string", "description": "me, a member or both"},
        "comes_again": {
            "type": "object",
            "properties": {
                "every": {"type": "string", "enum": ["hour", "day"]},
                "times": {"type": "integer"},
                "until_done": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
        "night": {"type": "boolean"},
    },
    "additionalProperties": False,
}
PLAN_TOOL = Tool(
    "plan",
    "Add a date or a to-do (an item), or change one by its id, with its reminders. date YYYY-MM-DD; time HH:MM only "
    "when it has one, else part or none; until: a span's last day. todo: true for what someone must do (pay, renew, "
    "call: it gets ✅ and comes again until done), false for what just happens (a flight, a visit). remind: the "
    "whole wanted set, each days_before the item at its time (else the item's, else 09:00); given with an id it "
    "replaces the set, [] removes all. comes_again {every: hour|day, times, or until_done: true} by the person's "
    "reminding habit and urgency; no habit fits: ask once with offer_answers, then learn_habit. Quiet hours: ask the "
    "person in words; on their yes, night: true. Never promise what Core did not set.",
    {
        "id": {"type": "string", "description": "An item's id, like i12, to change it"},
        "matter": {"type": "string", "description": "The thing it belongs to, like m3; none for a lone reminder"},
        "text": {"type": "string", "description": "What, as a line in their language, with an emoji if it fits"},
        "date": {"type": "string"},
        "time": {"type": "string"},
        "part": {"type": "string", "enum": ["morning", "day", "evening"]},
        "until": {"type": "string"},
        "repeat": REPEAT_SCHEMA,
        "todo": {"type": "boolean"},
        "fact": {"type": "string", "description": "The deadline's fact id (remember gives it)"},
        "private": {"type": "boolean"},
        "again": {"type": "boolean"},
        "night": {"type": "boolean"},
        "remind": {"type": "array", "items": REMIND_ENTRY},
    },
    (),
    _plan,
)


# ---- done and drop -----------------------------------------------------------------------------------------------
SAID_DONE_ITEM = "Done. Say it in your own words, in one line; Core adds nothing"


def _done(box: ToolBox, caller: Caller, params: dict[str, Any]) -> Any:
    row = _item_row(box, caller, params["id"])
    undo = bool(params.get("undo", False))
    day = _day(params["date"], "date") if "date" in params else None
    try:
        what = _reminders(box).done_item(caller.person_id, int(row["id"]), day, undo=undo)
    except ReminderRefused as exc:
        raise ToolRefused(str(exc)) from None
    # not a removal (no `removes`): reversible, and one receipt may close several things (the owner: "she decides")
    return {"status": "open" if undo else "done", "id": f"i{row['id']}", **what, "say": SAID_DONE_ITEM}


def _drop(box: ToolBox, caller: Caller, params: dict[str, Any]) -> Any:
    undo = bool(params.get("undo", False))
    reminders = _reminders(box)
    row = box.conn.execute("SELECT * FROM item WHERE id = ?", (_ident(params["id"], "i"),)).fetchone()
    if row is None or not matters.item_visible(box.conn, caller.person_id, row):
        raise ToolRefused("no such item")
    try:
        what = reminders.drop_item(caller.person_id, int(row["id"]), undo=undo)
    except ReminderRefused as exc:
        raise ToolRefused(str(exc)) from None
    if not undo:
        return {"status": "dropped", "id": f"i{row['id']}", "say": SAID_DONE_ITEM}
    answer: dict[str, Any] = {"status": "restored", "id": f"i{row['id']}", "say": SAID_DONE_ITEM}
    if what["next"] is not None:
        answer["next"] = reminders.moment(what["next"])
    if what["passed"]:
        answer["passed"] = what["passed"]
        answer["say"] = "Back, but a reminder whose time has passed stays off: offer to set it anew with plan"
    return answer


DONE_TOOL = Tool(
    "done",
    'Mark an item done (its id) when a file or the person\'s words show it (a receipt, "paid", "I renewed it"): '
    "Klepa decides and says so in one line. A repeat: its latest day up to today, else its next; date names "
    "another of its days. undo opens Klepa's own mark again.",
    {"id": {"type": "string"}, "date": {"type": "string"}, "undo": {"type": "boolean"}},
    ("id",),
    _done,
)
DROP_TOOL = Tool(
    "drop",
    "Remove an item (its id) with its reminders, when the person asks; undo brings it back.",
    {"id": {"type": "string"}, "undo": {"type": "boolean"}},
    ("id",),
    _drop,
    removes=lambda params: not params.get("undo", False),
)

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
MATTER_TOOLS: tuple[Tool, ...] = (MATTERS_TOOL, MATTER_TOOL, PLAN_TOOL, DONE_TOOL, DROP_TOOL)
