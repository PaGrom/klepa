"""The move file: what the move makes of the old Klepa, private to the install (`<data_dir>/move.json`, 0600).

`draft` writes what the rules make of every job, with the texts habits and facts may be taken from. A hand (Claude,
for the owner) completes it: what a command job means, a reminder's gist and its people, the habits and facts. `check`
says what is still wrong, naming jobs and items, never their text. At the cut-over `settle` takes each job as it is
then: unchanged, the file's entry; changed or new, the rules' (a job the rules cannot map stops the move).
"""

from __future__ import annotations

import json
from datetime import date, datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ..config import Config
from ..knowledge import (
    HABIT_KINDS,
    HABIT_MAX,
    QUOTE_MAX,
    _backs,
    _date_numbers,
    _numbers,
    _plain,
    normalize,
    numbers_held,
    quoted_in,
)
from ..recurrence import Rule, next_occurrence
from ..watchdog import write_private_json
from .mapping import propose
from .old import GATEWAY_LABEL, OldJob, OldKlepa

VERSION = 1
SETTLED = ("reminder", "skip")


class MoveFileError(Exception):
    """No move file, a file of another version or shape, or one that would be overwritten."""


class Unsettled(Exception):
    """Jobs neither the rules nor the file settle: a hand settles them in the file, then the move goes on."""

    def __init__(self, names: list[str]) -> None:
        super().__init__(", ".join(names))
        self.names = names


def path(cfg: Config) -> Path:
    return cfg.data_dir / "move.json"


def people(cfg: Config) -> dict[int, str]:
    return {member.telegram_id: member.person_id for member in cfg.members}


def _entry(job: OldJob, cfg: Config, now: datetime) -> dict[str, Any]:
    proposal = propose(job, people(cfg), cfg.timezone, now)
    return {
        "job_id": job.job_id,
        "name": job.name,
        "fingerprint": job.fingerprint,
        "action": proposal.action,
        "reason": proposal.reason,
        "reminder": proposal.reminder,
        "old_status": proposal.old_status,
        "by": "rules",
    }


def draft(old: OldKlepa, cfg: Config, now: datetime) -> dict[str, Any]:
    return {
        "version": VERSION,
        "old": str(old.root),
        "old_agents": [GATEWAY_LABEL],
        "jobs": [_entry(job, cfg, now) for job in old.jobs()],
        "habits": [],
        "facts": [],
        "left_out": [],
        "sources": old.sources(),
    }


def write_draft(cfg: Config, old: OldKlepa, now: datetime) -> Path:
    target = path(cfg)
    if target.exists():  # it holds a hand's work: never replaced
        raise MoveFileError(f"{target} exists; move it aside to draft again")
    target.parent.mkdir(parents=True, exist_ok=True)
    write_private_json(target, draft(old, cfg, now))
    return target


def load(cfg: Config) -> dict[str, Any]:
    try:
        move = json.loads(path(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MoveFileError(f"cannot read {path(cfg)}: {type(exc).__name__}") from None
    if not isinstance(move, dict) or move.get("version") != VERSION:
        raise MoveFileError(f"{path(cfg)} is not a move file of version {VERSION}")
    for key in ("jobs", "habits", "facts", "left_out", "old_agents"):
        if not isinstance(move.get(key), list):
            raise MoveFileError(f"{path(cfg)}: {key} must be a list")
    if not isinstance(move.get("sources"), dict):
        raise MoveFileError(f"{path(cfg)}: sources must be an object")
    try:
        json.dumps({key: move[key] for key in move if key != "sources"}, ensure_ascii=False).encode()
    except UnicodeEncodeError:  # half of a character, as "\\ud83d" alone: no database takes it (#449)
        raise MoveFileError(f"{path(cfg)}: a text holds a broken character (\\ud800 to \\udfff)") from None
    return move


def settle(
    move: dict[str, Any], jobs: list[OldJob], who: dict[int, str], zone: str, now: datetime
) -> list[dict[str, Any]]:
    """Each job as it is now: the file's entry when it did not change, the rules' otherwise; a job the file had
    and the old Klepa no longer has comes back as `gone`. Raises `Unsettled` naming what nobody settled."""
    by_id = {str(entry.get("job_id")): entry for entry in move["jobs"] if isinstance(entry, dict)}
    entries, unsettled = [], []
    for job in jobs:
        entry = by_id.pop(job.job_id, None)
        proposal = propose(job, who, zone, now)
        if entry is not None and entry.get("fingerprint") == job.fingerprint:
            entry = dict(entry, old_status=proposal.old_status)
            mine, fresh = entry.get("reminder"), proposal.reminder
            if isinstance(mine, dict) and fresh is not None:  # the old Klepa's next time as it is now, not the draft's
                mine = dict(mine, old_next=fresh["old_next"])
                if mine.get("rule") == fresh["rule"]:  # an every-N-days run counts from that time
                    mine["start"] = fresh["start"]
                entry["reminder"] = mine
        else:
            entry = {
                "job_id": job.job_id,
                "name": job.name,
                "fingerprint": job.fingerprint,
                "action": proposal.action,
                "reason": proposal.reason,
                "reminder": proposal.reminder,
                "old_status": proposal.old_status,
                "by": "rules",
                "changed": True,
            }
        if entry.get("action") not in SETTLED:
            unsettled.append(job.name)
        entries.append(entry)
    if unsettled:
        raise Unsettled(unsettled)
    for entry in by_id.values():
        entries.append(dict(entry, action="gone", reason="no longer in the old Klepa"))
    return entries


def changed(move: dict[str, Any], jobs: list[OldJob]) -> list[str]:
    """The jobs the rules will map again at the cut-over: changed since the draft, or new."""
    known = {str(e.get("job_id")): e.get("fingerprint") for e in move["jobs"] if isinstance(e, dict)}
    return [job.name for job in jobs if known.get(job.job_id) != job.fingerprint]


def _aware(text: object) -> bool:
    try:
        return datetime.fromisoformat(str(text)).tzinfo is not None
    except ValueError:
        return False


def _reminder_problem(reminder: object, members: set[str], zone: ZoneInfo, now: datetime) -> str | None:
    if not isinstance(reminder, dict):
        return "no reminder"
    if reminder.get("old_next") is not None and not _aware(reminder["old_next"]):
        return "old_next must be null or a time with its offset (2026-12-20T10:30:00+01:00)"
    recipients = reminder.get("recipients")
    if not isinstance(recipients, list) or not recipients or not set(recipients) <= members:
        return "recipients are not members"
    if not isinstance(reminder.get("text"), str) or not reminder["text"].strip():
        return "no text"
    if not isinstance(reminder.get("until_done"), bool):
        return "until_done must be true or false"
    if not isinstance(reminder.get("start"), str) or not isinstance(reminder.get("at"), str):
        return 'start and at must be texts ("2026-12-20", "10:30")'
    try:
        rule = Rule.parse(reminder.get("rule") or {})
        start = date.fromisoformat(str(reminder.get("start")))
        at = time.fromisoformat(str(reminder.get("at")))
    except ValueError as exc:
        return f"rule, start or at: {exc}"
    if next_occurrence(rule, start, at, zone, now) is None:
        return "it never comes again"
    return None


def _quote_problem(item: dict[str, Any], sources: dict[str, Any]) -> str | None:
    source = sources.get(str(item.get("source")))
    quote = item.get("quote")
    if not isinstance(source, str):
        return "its source is not in the file"
    if not isinstance(quote, str) or not normalize(quote) or len(quote) > QUOTE_MAX:
        return f"a quote of 1 to {QUOTE_MAX} characters is needed"
    if not quoted_in(quote, source):
        return "the quote is not in its source"
    return None


def _habit_problem(habit: object, members: set[str], sources: dict[str, Any]) -> str | None:
    if not isinstance(habit, dict) or habit.get("person") not in members:
        return "its person is not a member"
    value = habit.get("value")
    if habit.get("kind") not in HABIT_KINDS:
        return f"kind must be one of {', '.join(HABIT_KINDS)}"
    if not isinstance(value, str) or len(value) > HABIT_MAX or not _plain(value):
        return f"the value must be one plain line of at most {HABIT_MAX} characters"
    problem = _quote_problem(habit, sources)
    if problem is not None:
        return problem
    return None if _backs(str(habit["quote"]), None, value) else "the value is not in the quote"


def _fact_problem(fact: object, members: set[str], sources: dict[str, Any]) -> str | None:
    if not isinstance(fact, dict) or fact.get("person") not in members:
        return "its person is not a member"
    if fact.get("space") not in ("shared", f"personal:{fact['person']}"):
        return "space must be shared or the person's own"
    statement = fact.get("statement")
    if not isinstance(statement, str) or not statement.strip():
        return "no statement"
    problem = _quote_problem(fact, sources)
    if problem is not None:
        return problem
    quote, kind, value = str(fact["quote"]), fact.get("field_kind"), fact.get("field_value")
    if fact.get("entity") is not None and not isinstance(fact["entity"], str):
        return "entity must be a text, or left out"
    held = isinstance(value, str) and bool(value.strip()) and _backs(quote, kind, value)
    if not held and (kind is not None or value is not None):  # the memory asks it of a value without its kind too
        return "the field's value is not in the quote"
    more = _numbers(value or "") | _date_numbers(value if isinstance(value, str) else None)
    return None if numbers_held(statement, quote, more) else "the statement holds a number the quote does not"


MALFORMED = "not in the shape the draft wrote: fix it by hand, or write the draft again"


def check(move: dict[str, Any], old: OldKlepa, cfg: Config, now: datetime) -> list[str]:
    """What still keeps the move from applying, one line each; empty when it is ready."""
    members = {member.person_id for member in cfg.members}
    zone = ZoneInfo(cfg.timezone)
    jobs = move.get("jobs")
    stray = [  # settle passes over them: the rules would map their jobs again, unasked (review of #445)
        f"jobs entry {number}: {MALFORMED}"
        for number, entry in enumerate(jobs if isinstance(jobs, list) else [], 1)
        if not isinstance(entry, dict)
    ]
    try:
        entries = settle(move, old.jobs(), people(cfg), cfg.timezone, now)
    except Unsettled as exc:
        return stray + [
            f"job {name!r}: not settled: say what it becomes, or skip it with a reason" for name in exc.names
        ]
    problems = stray
    for entry in entries:
        name = entry.get("name") if isinstance(entry.get("name"), str) else None
        if name is None:
            problems.append(f"job {entry.get('job_id')!r}: {MALFORMED}")  # its id finds it in the file
            continue
        try:
            if entry["action"] == "reminder":
                problem = _reminder_problem(entry.get("reminder"), members, zone, now)
                if problem is not None:
                    problems.append(f"job {name!r}: {problem}")
            elif entry["action"] == "skip" and not str(entry.get("reason") or "").strip():
                problems.append(f"job {name!r}: a skip needs its reason")
        except (KeyError, TypeError, ValueError, AttributeError):  # a hand edit of the wrong shape (#397)
            problems.append(f"job {name!r}: {MALFORMED}")
    sources = old.sources()  # as the old Klepa has its notes now: it rewrites them itself
    kinds: set[tuple[object, object]] = set()
    for index, habit in enumerate(move["habits"]):
        try:
            problem = _habit_problem(habit, members, sources)
            if problem is None and (habit["person"], habit["kind"]) in kinds:
                problem = "a habit of this kind for this person is there already: keep one"
        except (KeyError, TypeError, ValueError, AttributeError):
            problem = MALFORMED
        if problem is not None:
            problems.append(f"habit {index}: {problem}")
        elif isinstance(habit, dict):
            kinds.add((habit["person"], habit["kind"]))
    for index, fact in enumerate(move["facts"]):
        try:
            problem = _fact_problem(fact, members, sources)
        except (KeyError, TypeError, ValueError, AttributeError):
            problem = MALFORMED
        if problem is not None:
            problems.append(f"fact {index}: {problem}")
    return problems
