"""The move file applied: the reminders, habits and facts the old Klepa had, made once in the new one.

Everything is checked before anything is made, against the old Klepa's texts as they are at the cut-over. A run
again makes nothing twice: a moved reminder carries `move:<job id>` as its run id, a moved habit is found by its
person, kind, value and file, and a fact already known is "the same" to the memory. What was made is recorded in
`move_applied`. A reminder whose old next time fell while both Klepas were silent comes once, a minute after.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from ..config import Config
from ..events import EventLog
from ..gatekeeper.outbox import Outbox
from ..knowledge import Knowledge, MigratedSource
from ..recurrence import Rule
from ..reminders import Reminders
from .movefile import _fact_problem, _habit_problem

SOON = timedelta(seconds=60)  # a reminder missed while silent comes this long after the move


class ApplyError(Exception):
    """The move file does not fit the old Klepa as it is now: nothing was made."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass
class Applied:
    reminders: list[tuple[str, list[str], dict[str, Any], datetime]] = field(default_factory=list)
    habits: dict[str, int] = field(default_factory=dict)
    facts: dict[str, int] = field(default_factory=dict)
    skipped: list[tuple[str, str, str | None]] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)


def _record(conn: sqlite3.Connection, kind: str, ref: str, made: str, now: datetime) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO move_applied(kind, ref, made, at) VALUES (?, ?, ?, ?)",
        (kind, ref, made, now.timestamp()),
    )


def apply(
    cfg: Config,
    conn: sqlite3.Connection,
    entries: list[dict[str, Any]],
    move: dict[str, Any],
    sources: dict[str, str],
    *,
    now: datetime,
    silent_from: datetime,
) -> Applied:
    members = {member.person_id for member in cfg.members}
    problems = [f"habit {i}: {p}" for i, h in enumerate(move["habits"]) if (p := _habit_problem(h, members, sources))]
    problems += [f"fact {i}: {p}" for i, f in enumerate(move["facts"]) if (p := _fact_problem(f, members, sources))]
    if problems:
        raise ApplyError(problems)
    events = EventLog(conn)
    zone = ZoneInfo(cfg.timezone)
    reminders = Reminders(
        conn,
        Outbox(conn, None, events),
        cfg.locale,
        {member.person_id: member for member in cfg.members},
        zone,
        cfg.quiet_hours,
        True,  # the old Klepa reminded each of the other: the family's own choice, moved as it was
        events,
        clock=now.timestamp,
    )
    names = {member.person_id: member.name for member in cfg.members}
    applied = Applied()
    for entry in entries:
        if entry.get("changed"):
            applied.changed.append(str(entry["name"]))
        if entry["action"] != "reminder":
            applied.skipped.append((str(entry["name"]), str(entry.get("reason") or ""), entry.get("old_status")))
            continue
        made = _reminder(reminders, conn, entry, zone, now, silent_from)
        _record(conn, "reminder", str(entry["job_id"]), str(made[0]), now)
        spec = entry["reminder"]
        applied.reminders.append((str(entry["name"]), [names[p] for p in spec["recipients"]], spec["rule"], made[1]))
    knowledge = Knowledge(conn, events, clock=now.timestamp)
    for index, habit in enumerate(move["habits"]):
        person = str(habit["person"])
        row = conn.execute(
            "SELECT id FROM habit WHERE person_id = ? AND kind = ? AND value = ? AND migrated_from = ?",
            (person, habit["kind"], str(habit["value"]).strip(), habit["source"]),
        ).fetchone()
        made_habit = int(row[0]) if row is not None else knowledge.learn_habit(
            person=person,
            kind=str(habit["kind"]),
            value=str(habit["value"]),
            quote=str(habit["quote"]),
            source=MigratedSource(str(habit["source"]), sources[str(habit["source"])]),
        )  # fmt: skip
        _record(conn, "habit", str(index), str(made_habit), now)
        applied.habits[person] = applied.habits.get(person, 0) + 1
    for index, fact in enumerate(move["facts"]):
        person = str(fact["person"])
        remembered = knowledge.remember(
            person=person,
            space=str(fact["space"]),
            statement=str(fact["statement"]),
            source=MigratedSource(str(fact["source"]), sources[str(fact["source"])]),
            quote=str(fact["quote"]),
            entity=fact.get("entity"),
            field_kind=fact.get("field_kind"),
            field_value=fact.get("field_value"),
            external=False,
            by_core=str(fact["space"]) != "shared",  # #1034: nobody asked for it, it came with the move
        )
        _record(conn, "fact", str(index), remembered.key, now)
        applied.facts[person] = applied.facts.get(person, 0) + 1
    return applied


def _reminder(
    reminders: Reminders,
    conn: sqlite3.Connection,
    entry: dict[str, Any],
    zone: ZoneInfo,
    now: datetime,
    silent_from: datetime,
) -> tuple[int, datetime]:
    run_id = f"move:{entry['job_id']}"
    row = conn.execute("SELECT id, next_due FROM reminder WHERE run_id = ?", (run_id,)).fetchone()
    if row is not None:  # made by an earlier run of the move
        return int(row[0]), datetime.fromtimestamp(float(row[1]), zone)
    spec = entry["reminder"]
    rule = Rule.parse(spec["rule"])
    start, at = date.fromisoformat(spec["start"]), time.fromisoformat(spec["at"])
    old_next = datetime.fromisoformat(spec["old_next"]) if spec.get("old_next") else None
    first_at = None
    if old_next is not None and silent_from <= old_next <= now:  # due while both were silent: once, soon
        soon = (now + SOON).astimezone(zone)
        if rule.kind == "once":
            start, at = soon.date(), soon.time().replace(second=0, microsecond=0)
            if datetime.combine(start, at, zone) <= now:
                start, at = (soon + SOON).date(), (soon + SOON).time().replace(second=0, microsecond=0)
        else:
            first_at = soon
    until_done = bool(spec["until_done"])
    created = reminders.create(
        creator=spec["recipients"][0],
        recipients=spec["recipients"],
        text=spec["text"],
        rule=rule,
        start=start,
        at=at,
        exact=True,
        night_ok=True,  # the old Klepa had no quiet hours: a time it kept is the family's
        private=False,
        run_id=run_id,
        until_done=until_done,
        again_every="day",
        again_times=None,
        first_at=first_at,
        source="import",
    )
    return created.id, created.first
