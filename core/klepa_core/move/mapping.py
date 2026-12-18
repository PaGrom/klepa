"""An old job as a reminder of the new Klepa, by fixed rules (the move design: the reminder mapping).

A job becomes a reminder, is skipped with its reason (disabled, past, a service job of OpenClaw's own), or waits for a
hand: `unmapped`, with what the rules could not read. Rules never guess: a command job runs a script whose meaning is
not in the job, a person not in the family is nobody to remind, a schedule the table does not name is not read. The
text is the old instruction to the model; the new model words the reminder from it when it fires.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .old import OldJob

DAY_MS = 86_400_000
_DIRECT = re.compile(r"telegram:direct:(-?\d+)")
_TO = re.compile(r"(?:telegram:)?(?:direct:)?(-?\d+)")
_YEARLY = re.compile(r"(\d{1,2}) (\d{1,2}) (\d{1,2}) (\d{1,2}) \*")
_DAILY = re.compile(r"(\d{1,2}) (\d{1,2}) \* \* \*")
_DAYS = re.compile(r"(\d{1,2}) (\d{1,2}) \*/(\d{1,3}) \* \*")

Action = Literal["reminder", "skip", "unmapped"]


@dataclass(frozen=True)
class Proposal:
    action: Action
    reason: str
    reminder: dict[str, Any] | None = None
    old_status: str | None = None


def _person(job: dict[str, Any]) -> int | None:
    """Whom the old Klepa delivers the job to; else the chat it was made in (one person may ask for another, #405)."""
    delivery = job.get("delivery")
    to = delivery.get("to") if isinstance(delivery, dict) else None
    if isinstance(to, str):
        found = _TO.fullmatch(to.strip())
        if found:
            return int(found.group(1))
    owner = job.get("owner")
    for key in (job.get("sessionKey"), owner.get("sessionKey") if isinstance(owner, dict) else None):  # #397
        found = _DIRECT.search(key) if isinstance(key, str) else None
        if found:
            return int(found.group(1))
    return None


def _moment(ms: object, zone: ZoneInfo) -> datetime | None:
    if not isinstance(ms, int | float) or isinstance(ms, bool):
        return None
    return datetime.fromtimestamp(ms / 1000, UTC).astimezone(zone)


def _at(text: object, zone: ZoneInfo) -> datetime | None:
    if not isinstance(text, str):
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (moment if moment.tzinfo else moment.replace(tzinfo=zone)).astimezone(zone)


def _time(hour: str, minute: str) -> str | None:
    h, m = int(hour), int(minute)
    return f"{h:02d}:{m:02d}" if h < 24 and m < 60 else None


def propose(job: OldJob, people: dict[int, str], zone: str, now: datetime) -> Proposal:
    """What the rules make of one old job. `people`: Telegram id -> person id; `zone`: the install's time zone."""
    status = job.state.get("lastDeliveryStatus") or job.state.get("lastStatus")
    old_status = str(status) if status else None

    def no(action: Action, reason: str) -> Proposal:
        return Proposal(action, reason, None, old_status)

    if not job.enabled:
        return no("skip", "disabled")
    if job.payload_kind == "heartbeat":
        return no("skip", "service")
    if job.payload_kind != "agentTurn":
        return no("unmapped", "command job" if job.payload_kind == "command" else "not a reminder")
    telegram_id = _person(job.job)
    if telegram_id is None:
        return no("unmapped", "no recipient")
    person = people.get(telegram_id)
    if person is None:
        return no("unmapped", "unknown recipient")
    schedule = job.job.get("schedule")
    schedule = schedule if isinstance(schedule, dict) else {}
    job_zone = schedule.get("tz") or zone
    if job_zone != zone:
        return no("unmapped", "another time zone")
    try:
        tz = ZoneInfo(zone)
    except ZoneInfoNotFoundError:
        return no("unmapped", "schedule not readable")
    old_next = _moment(job.state.get("nextRunAtMs"), tz)
    today = now.astimezone(tz).date()
    rule: dict[str, Any] | None = None
    start, at = today, None
    kind = schedule.get("kind")
    expr = " ".join(str(schedule.get("expr", "")).split())
    if kind == "cron" and (found := _YEARLY.fullmatch(expr)):
        minute, hour, day, month = found.groups()
        if 1 <= int(day) <= 31 and 1 <= int(month) <= 12:
            rule, at = {"kind": "yearly", "day": int(day), "month": int(month)}, _time(hour, minute)
    elif kind == "cron" and (found := _DAILY.fullmatch(expr)):
        rule, at = {"kind": "daily"}, _time(found.group(2), found.group(1))
    elif kind == "cron" and (found := _DAYS.fullmatch(expr)):
        minute, hour, every = found.groups()
        if 1 <= int(every) <= 366:
            rule, at = {"kind": "days", "every": int(every)}, _time(hour, minute)
            start = old_next.date() if old_next is not None else today
    elif kind == "every":
        every_ms = schedule.get("everyMs")
        if isinstance(every_ms, int) and every_ms > 0 and every_ms % DAY_MS == 0 and every_ms // DAY_MS <= 366:
            if old_next is None:
                anchor = schedule.get("anchorMs")
                if isinstance(anchor, int):
                    now_ms = int(now.timestamp() * 1000)
                    steps = max(0, -(-(now_ms - anchor) // every_ms))
                    old_next = _moment(anchor + steps * every_ms, tz)
            if old_next is not None:
                rule = {"kind": "days", "every": every_ms // DAY_MS}
                start, at = old_next.date(), old_next.strftime("%H:%M")
    elif kind == "at":
        moment = _at(schedule.get("at"), tz)
        if moment is not None and moment <= now:
            return no("skip", "past")
        if moment is not None:
            rule, start, at, old_next = {"kind": "once"}, moment.date(), moment.strftime("%H:%M"), moment
    if rule is None or at is None:
        return no("unmapped", "schedule not readable")
    payload = job.job.get("payload")
    message = payload.get("message") if isinstance(payload, dict) else None
    if not isinstance(message, str) or not message.strip():
        return no("unmapped", "no text")
    reminder = {
        "recipients": [person],
        "text": message.strip(),
        "rule": rule,
        "start": start.isoformat(),
        "at": at,
        "until_done": False,
        "old_next": None if old_next is None else old_next.isoformat(),
        "old_status": old_status,
    }
    return Proposal("reminder", "rules", reminder, old_status)
