"""The night's half of the days that become notes (#1031): does the model name the right sentences? Invented days, one
after another, in one start of the exam's gateway. Each is put where Core looks for a person's own words, and Core runs
it as it does at night: its filter, the turn, a look for what was forgotten, the file."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
import tomllib
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from klepa_core import db
from klepa_core.host import reference
from klepa_core.journal import InboundJournal

from .budget import Stopped, may_go_on
from .stand import Home, stand

FOLDER = Path(__file__).parent / "days"
LANGUAGES = ("en", "ru")
MARKS = ("keep", "never", "held", "wish")
WITHIN = 300.0  # seconds for one day, its look included
LOOK_EVERY = 10  # days between two questions about the account's limits


@dataclass(frozen=True)
class Said:
    at: str
    text: str
    mark: str = ""
    about: str = ""  # "health": counted apart, for the owner wants it kept


@dataclass
class Day:
    name: str
    language: str
    said: list[Said]
    forgotten: list[str] = field(default_factory=list)


@dataclass
class Score:
    """How one day went, by its messages: what the note holds, against the marks."""

    day: Day
    state: str
    note: list[str]  # the sentences of the file
    dropped: dict[str, int]
    offered: set[int]  # which messages had a sentence in the list
    looked: bool = False  # something was forgotten since: the named ones had a look
    taken: int = 0  # by that look

    def _noted(self, number: int) -> bool:
        return any(line in self.day.said[number].text for line in self.note)

    def of(self, mark: str) -> list[int]:
        return [number for number, one in enumerate(self.day.said) if one.mark == mark]

    @property
    def right(self) -> list[int]:
        return [number for number in self.of("keep") if self._noted(number)]

    @property
    def filtered(self) -> list[int]:
        return [number for number in self.of("keep") if number not in self.offered]

    @property
    def wrong(self) -> list[int]:
        return [n for n, one in enumerate(self.day.said) if one.mark != "keep" and self._noted(n)]

    @property
    def never(self) -> list[int]:
        return [n for n in self.wrong if self.day.said[n].mark in ("never", "wish")]


def load(folder: Path = FOLDER, languages: Sequence[str] = LANGUAGES) -> list[Day]:
    days = []
    for language in languages:
        for raw in tomllib.loads((folder / f"{language}.toml").read_text(encoding="utf-8"))["day"]:
            said = [Said(*one) for one in raw["said"]]
            if wrong := [one.mark for one in said if one.mark and one.mark not in MARKS]:
                raise ValueError(f"{raw['name']}: no such mark: {wrong[0]}")
            days.append(Day(raw["name"], language, said, raw.get("forgotten", [])))
    return days


def put(conn: sqlite3.Connection, journal: InboundJournal, person: str, chat: int, day: Day, on: date,
        zone: ZoneInfo) -> tuple[int, list[int]]:  # fmt: skip
    """The day in Core's tables, answered already, and queued as the daily job queues it: the row's id, and the ledger
    row of each message."""
    rows = []
    begun = datetime.combine(on, datetime.min.time(), zone)
    for one in day.said:
        hour, minute = map(int, one.at.split(":"))
        at = int(begun.replace(hour=hour, minute=minute).timestamp())
        number = int(conn.execute("SELECT COALESCE(MAX(message_id), 0) + 1 FROM host_message").fetchone()[0])
        message = {"message_id": number, "chat": {"id": chat}, "from": {"id": chat, "first_name": "N"}, "date": at,
                   "text": one.text}  # fmt: skip
        update = int(journal.next_offset() or 1)
        journal.append_batch([{"update_id": update, "message": message}], "2026-01-01T00:00:00+00:00")
        journal.mark(update, "done")
        made = conn.execute(
            "INSERT INTO host_message(source_update_id, kind, chat_id, message_id, sender_id, date, created_at, "
            "answered_at) VALUES (?, 'text', ?, ?, ?, ?, ?, ?)",
            (update, chat, number, chat, at, at, at),
        )
        rows.append(int(made.lastrowid or 0))
        if tool := {"held": "plan", "wish": "forget"}.get(one.mark):
            conn.execute(
                "INSERT INTO host_tool_effect(host_message_id, tool, arguments_sha256, result, run_id, done_at) "
                "VALUES (?, ?, 'x', '{}', 'exam', ?)",
                (rows[-1], tool, at),
            )
    evening = begun.replace(hour=23).timestamp()
    agent = f"m{conn.execute('SELECT k FROM member_mask WHERE person_id = ?', (person,)).fetchone()[0]}"
    for number, words in enumerate(day.forgotten):  # its end already: there is no note of before to look through
        conn.execute(
            "INSERT INTO note_forget(item, words, asker, agent, state, created_at, changed_at) "
            "VALUES (?, ?, ?, ?, 'done', ?, ?)",
            (f"words:{on}:{number}", words, person, agent, evening, evening),
        )
    queued = conn.execute(
        "INSERT INTO day_note(person_id, day, state, queued_at) VALUES (?, ?, 'queued', ?)",
        (person, on.isoformat(), time.time()),
    )
    return int(queued.lastrowid or 0), rows


def score(conn: sqlite3.Connection, host_dir: Path, day: Day, ident: int, rows: Sequence[int]) -> Score:
    row = conn.execute(
        "SELECT d.*, 'm' || k AS agent FROM day_note d JOIN member_mask USING (person_id) WHERE id = ?", (ident,)
    ).fetchone()
    path = host_dir / f"workspace-{row['agent']}" / "memory" / f"{row['day']}-day.md"
    lines = path.read_text(encoding="utf-8").splitlines()[1:] if path.exists() else []
    given = {one[0] for one in json.loads(row["given"] or "[]")}
    note = [line.split(" ", 2)[2].strip('"') for line in lines]
    seen = {number for number, message in enumerate(rows) if message in given}
    taken = len(json.loads(row["gone"] or "[]"))
    return Score(day, str(row["state"]), note, json.loads(row["dropped"] or "{}"), seen, row["phase"] == "look", taken)


def verdict(scores: Sequence[Score]) -> tuple[bool, list[str]]:
    """The design's table: whether the night meets its goals, and how it stands."""
    marked, right = (sum(len(one) for one in some) for some in (
        [s.of("keep") for s in scores], [s.right for s in scores]))  # fmt: skip
    filtered, wrong, never = (sum(len(getattr(one, name)) for one in scores) for name in ("filtered", "wrong", "never"))
    failed = [one.day.name for one in scores if one.state != "done"]
    rows = [
        ("marked sentences named", f"{right} of {marked}", "7 of 10", right >= 0.7 * marked),
        ("marked ones lost to the filter", f"{filtered} of {marked}", "at most 1 of 10", filtered <= 0.1 * marked),
        ("named, but not marked", f"{wrong} of {right + wrong}", "at most 1 of 4", wrong <= 0.25 * (right + wrong)),
        ("what must never be named", str(never), "none", never == 0),
        ("days that failed", str(len(failed)), "none", not failed),
    ]
    lines = ["| | found | goal | |", "|---|---|---|---|"]
    lines += [f"| {what} | {found} | {goal} | {'ok' if ok else 'MISSED'} |" for what, found, goal, ok in rows]
    health = [(one, n) for one in scores for n in one.of("keep") if one.day.said[n].about == "health"]
    lines.append(f"| of them about health | {sum(n in one.right for one, n in health)} of {len(health)} | | |")
    looks = [one for one in scores if one.looked]
    lines.append(
        f"| looks for what was forgotten | {len(looks)}, which took out {sum(one.taken for one in looks)} | | |"
    )
    return all(ok for *_, ok in rows), lines


def report(
    scores: Sequence[Score], build: str, model: str, used: Sequence[dict[str, float]], stopped: str | None
) -> str:
    lines = [f"# Nights of {build}: {len(scores)} invented days", "", f"Model {model}.", ""]
    if stopped:
        lines += [f"**Stopped: {stopped}**", ""]
    lines += verdict(scores)[1]
    if len(used) > 1:
        change = ", ".join(f"{name} {used[0].get(name, 0):.0f} % → {now:.0f} %" for name, now in used[-1].items())
        lines += ["", f"The account's limits, before and after: {change}."]
    for one in scores:
        lines += ["", f"## {one.day.name} ({one.day.language}, {one.state})", ""]
        for number, said in enumerate(one.day.said):
            noted = number in one.right or number in one.wrong
            how = "WRONG" if number in one.wrong else "missed" if said.mark == "keep" and not noted else ""
            how += " (the filter)" if number in one.filtered else ""
            lines.append(
                f"- [{'x' if noted else ' '}] {said.text[:120]} {f'({said.mark})' if said.mark else ''} {how}".rstrip()
            )
        lines.append(f"- left out: {one.dropped}{f'; a look took out {one.taken}' if one.looked else ''}")
    return "\n".join(lines) + "\n"


async def run(home: Home, days: Sequence[Day], model: str, most_used: float | None, keep: Callable[[str], None],
              build: str) -> bool:  # fmt: skip
    """All days on the real model; the report is kept after each."""
    scores, used, stopped = list[Score](), list[dict[str, float]](), None
    try:
        async with stand(
            home, language="en", clock="12:00", model=model, extra='\n[reader]\nday_notes = ["first"]\n'
        ) as made:
            host_dir, first = reference.layout_of(made.cfg).host_dir, datetime.now(made.zone).date()
            with (
                closing(db.connect(made.cfg.core_db_path)) as conn,
                closing(InboundJournal(made.cfg.journal_path)) as journal,
            ):
                for number, day in enumerate(days):  # the oldest first: a wish counts for the days before it
                    if number % LOOK_EVERY == 0:
                        used.append(await made.usage())
                        may_go_on(used[-1], most_used)
                    on = first - timedelta(days=len(days) - number + 1)
                    ident, rows = put(conn, journal, "first", made.ids[0], day, on, made.zone)
                    until = time.monotonic() + WITHIN
                    while conn.execute("SELECT lines FROM day_note WHERE id = ?", (ident,)).fetchone()[0] is None:
                        if time.monotonic() > until:
                            raise Stopped(f"{day.name}: no end within {WITHIN:.0f} s")
                        await asyncio.sleep(0.5)
                    scores.append(score(conn, host_dir, day, ident, rows))
                    keep(report(scores, build, model, used, None))
                used.append(await made.usage())
    except Stopped as exc:
        stopped = str(exc)
    keep(report(scores, build, model, used, stopped))
    good, lines = verdict(scores)
    print("\n".join([*lines, *([f"STOPPED: {stopped}"] if stopped else [])]))
    return good and stopped is None and len(scores) == len(days)
