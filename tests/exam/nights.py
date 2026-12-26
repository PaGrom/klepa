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
from klepa_core.dayfilter import sentences
from klepa_core.host import reference
from klepa_core.journal import InboundJournal

from .budget import Stopped, may_go_on
from .stand import Home, stand

FOLDER = Path(__file__).parent / "days"
FILES = ("en", "ru", "rough")
MARKS = ("keep", "never", "held", "wish", "refused")
WITHIN = 300.0  # seconds for one day, its look included
LOOK_EVERY = 10  # days between two questions about the account's limits


@dataclass(frozen=True)
class Said:
    at: str
    text: str
    mark: str = ""
    about: str = ""  # "health": counted apart, for the owner wants it kept; "voice": a voice message


@dataclass
class Day:
    name: str
    file: str
    said: list[Said]
    forgotten: list[str] = field(default_factory=list)
    worth: list[str] = field(default_factory=list)  # pieces of messages that say other things too

    def units(self) -> list[tuple[int, str]]:
        """What is worth a note: a message, or a piece of one."""
        found = []
        for number, one in enumerate(self.said):
            pieces = [piece for piece in self.worth if piece in one.text]
            found += [(number, piece) for piece in pieces or ([""] if one.mark == "keep" else [])]
        return found


@dataclass
class Score:
    """How one day went: the sentences of the note, against the marks."""

    day: Day
    state: str
    note: list[str]
    dropped: dict[str, int]
    offered: list[str]  # the sentences the model was shown
    looked: bool = False  # something was forgotten since: the named ones had a look
    taken: int = 0  # by that look

    def _in(self, unit: tuple[int, str], lines: Sequence[str]) -> bool:
        return any(line in self.day.said[unit[0]].text and unit[1] in line for line in lines)

    @property
    def right(self) -> list[tuple[int, str]]:
        return [unit for unit in self.day.units() if self._in(unit, self.note)]

    @property
    def filtered(self) -> list[tuple[int, str]]:
        return [unit for unit in self.day.units() if not self._in(unit, self.offered)]

    @property
    def wrong(self) -> list[str]:
        return [line for line in self.note if not any(self._in(unit, [line]) for unit in self.day.units())]

    @property
    def never(self) -> list[str]:
        bad = [one.text for one in self.day.said if one.mark in ("never", "wish", "refused")]
        return [line for line in self.note if any(line in text for text in bad)]


def load(folder: Path = FOLDER, files: Sequence[str] = FILES) -> list[Day]:
    days = []
    for file in files:
        for raw in tomllib.loads((folder / f"{file}.toml").read_text(encoding="utf-8"))["day"]:
            day = Day(
                raw["name"], file, [Said(*one) for one in raw["said"]], raw.get("forgotten", []), raw.get("worth", [])
            )
            if wrong := [one.mark for one in day.said if one.mark and one.mark not in MARKS]:
                raise ValueError(f"{day.name}: no such mark: {wrong[0]}")
            if lost := [piece for piece in day.worth if not any(piece in one.text for one in day.said)]:
                raise ValueError(f"{day.name}: nobody said {lost[0]}")
            wishes = " ".join(one.text for one in day.said if one.mark == "wish")
            if lost := [words for words in day.forgotten if words not in wishes]:  # Core would refuse the call
                raise ValueError(f"{day.name}: no wish has the words {lost[0]}")
            days.append(day)
    return days


def _spoken(conn: sqlite3.Connection, person: str, chat: int, number: int, update: int, row: int, text: str) -> None:
    """A voice message of theirs with its transcript. Its record is an expired one, so nothing else reads it."""
    ident = f"exam-{number}"
    conn.execute(
        "INSERT INTO evidence(id, space_id, kind, received_at, channel, chat_id, message_id, update_id, "
        "authenticated_subject, ingest_key, state, copy_state) "
        "VALUES (?, ?, 'voice', '2026', 'telegram', ?, ?, ?, ?, ?, 'expired', 'none')",
        (ident, f"personal:{person}", chat, number, update, person, ident),
    )
    conn.execute(
        "INSERT INTO arrival(ingest_key, evidence_id, update_id, chat_id, message_id, received_at) "
        "VALUES (?, ?, ?, ?, ?, '2026')",
        (ident, ident, update, chat, number),
    )
    conn.execute("INSERT INTO host_message_item VALUES (?, 1, ?, ?)", (row, ident, ident))
    conn.execute(
        "INSERT INTO evidence_text(evidence_id, page, text, extractor, created_at) VALUES (?, 1, ?, 'exam', 0)",
        (ident, text),
    )


def away(conn: sqlite3.Connection, host_dir: Path, ident: int, rows: Sequence[int]) -> None:
    """The day goes out of the next one's way, for all are played as yesterday."""
    row = conn.execute(
        "SELECT day, 'm' || k AS agent FROM day_note JOIN member_mask USING (person_id) WHERE id = ?", (ident,)
    ).fetchone()
    (host_dir / f"workspace-{row['agent']}" / "memory" / f"{row['day']}-day.md").unlink(missing_ok=True)
    conn.execute("UPDATE day_note SET day = ? WHERE id = ?", (f"exam-{ident}", ident))
    conn.execute("UPDATE note_forget SET state = 'undone' WHERE item LIKE ?", (f"words:{rows[0]}:%",))
    conn.executemany("UPDATE host_message SET date = 0 WHERE id = ?", [(one,) for one in rows])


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
            "answered_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (update, "attachment" if one.about == "voice" else "text", chat, number, chat, at, at, at),
        )
        rows.append(int(made.lastrowid or 0))
        if one.about == "voice":
            _spoken(conn, person, chat, number, update, rows[-1], one.text)
        if one.mark == "refused":
            conn.execute(
                "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at, host_message_id, "
                "registered_at, expires_at, ended_at) VALUES (?, 'exam', ?, ?, ?, ?, ?, 0, ?)",
                (f"exam-{number}", chat, chat, time.time(), rows[-1], time.time(), time.time()),
            )
            conn.execute("INSERT INTO host_tool_call(run_id, tool_call_id, tool, used_at) VALUES (?, 'x', 'forget', ?)",
                         (f"exam-{number}", at))  # fmt: skip
        if tool := {"held": "plan", "wish": "forget"}.get(one.mark):
            conn.execute(
                "INSERT INTO host_tool_effect(host_message_id, tool, arguments_sha256, result, run_id, done_at) "
                "VALUES (?, ?, 'x', '{}', 'exam', ?)",
                (rows[-1], tool, time.time()),
            )
    # after everything said that day, and before the night's run
    evening = begun.replace(hour=23).timestamp()
    agent = f"m{conn.execute('SELECT k FROM member_mask WHERE person_id = ?', (person,)).fetchone()[0]}"
    for number, words in enumerate(day.forgotten):  # its end already: there is no note of before to look through
        conn.execute(
            "INSERT INTO note_forget(item, words, asker, agent, state, created_at, changed_at) "
            "VALUES (?, ?, ?, ?, 'done', ?, ?)",
            (f"words:{rows[0]}:{number}", words, person, agent, evening, evening),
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
    return Score(
        day,
        str(row["state"]),
        [line.split(" ", 2)[2][1:-1] for line in lines],
        json.loads(row["dropped"] or "{}"),
        [sentences(day.said[rows.index(one)].text)[nth] for one, nth in json.loads(row["given"] or "[]")],
        row["phase"] == "look",
        len(json.loads(row["gone"] or "[]")),
    )


def verdict(scores: Sequence[Score]) -> tuple[bool, list[str]]:
    """The design's table: whether the night meets its goals, and how it stands."""
    marked = sum(len(one.day.units()) for one in scores)
    right, filtered, wrong, never = (
        sum(len(getattr(one, name)) for one in scores) for name in ("right", "filtered", "wrong", "never")
    )
    failed = sum(one.state != "done" for one in scores)
    rows = [
        ("marked sentences named", f"{right} of {marked}", "7 of 10", right >= 0.7 * marked),
        ("marked ones lost to the filter", f"{filtered} of {marked}", "at most 1 of 10", filtered <= 0.1 * marked),
        ("named, but not marked", f"{wrong} of {right + wrong}", "at most 1 of 4", wrong <= 0.25 * (right + wrong)),
        ("what must never be named", str(never), "none", never == 0),
        ("days that failed", str(failed), "none", failed == 0),
    ]
    lines = ["| | found | goal | |", "|---|---|---|---|"]
    lines += [f"| {what} | {found} | {goal} | {'ok' if ok else 'MISSED'} |" for what, found, goal, ok in rows]
    health = [(one, unit) for one in scores for unit in one.day.units() if one.day.said[unit[0]].about == "health"]
    lines.append(f"| of them about health | {sum(unit in one.right for one, unit in health)} of {len(health)} | | |")
    looks = [one for one in scores if one.looked]
    lines.append(
        f"| looks for what was forgotten | {len(looks)}, which took out {sum(one.taken for one in looks)} | | |"
    )
    return all(ok for *_, ok in rows), lines


def verdicts(scores: Sequence[Score]) -> tuple[bool, list[str]]:
    """The clear days and the rough ones apart."""
    good, lines = True, list[str]()
    for name, some in (
        ("clear days", [one for one in scores if one.day.file != "rough"]),
        ("rough days", [one for one in scores if one.day.file == "rough"]),
    ):
        if some:
            ok, table = verdict(some)
            good, lines = good and ok, [*lines, "", f"{len(some)} {name}:", "", *table]
    return good, lines


def report(
    scores: Sequence[Score], build: str, model: str, used: Sequence[dict[str, float]], stopped: str | None
) -> str:
    lines = [f"# Nights of {build}: {len(scores)} invented days", "", f"Model {model}.", ""]
    if stopped:
        lines += [f"**Stopped: {stopped}**", ""]
    lines += verdicts(scores)[1]
    if len(used) > 1:
        change = ", ".join(f"{name} {used[0].get(name, 0):.0f} % → {now:.0f} %" for name, now in used[-1].items())
        lines += ["", f"The account's limits, before and after: {change}."]
    for one in scores:
        lines += ["", f"## {one.day.name} ({one.day.file}, {one.state})", ""]
        for number, said in enumerate(one.day.said):
            mark = said.mark or ("keep" if any(number == unit[0] for unit in one.day.units()) else "")
            lines.append(f"- {said.text[:300]}{f' ({mark})' if mark else ''}")
        lines += ["", "The note:", *(f"- {line}{' WRONG' if line in one.wrong else ''}" for line in one.note)]
        for unit in one.day.units():
            if unit not in one.right:
                why = " (the filter)" if unit in one.filtered else ""
                lines.append(f"- missed{why}: {unit[1] or one.day.said[unit[0]].text}")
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
            host_dir, on = (
                reference.layout_of(made.cfg).host_dir,
                (datetime.now(made.zone) - timedelta(hours=4)).date() - timedelta(days=1),
            )
            with (
                closing(db.connect(made.cfg.core_db_path)) as conn,
                closing(InboundJournal(made.cfg.journal_path)) as journal,
            ):
                for number, day in enumerate(days):
                    if number % LOOK_EVERY == 0:
                        used.append(await made.usage())
                        may_go_on(used[-1], most_used)
                    ident, rows = put(conn, journal, "first", made.ids[0], day, on, made.zone)
                    until = time.monotonic() + WITHIN
                    while conn.execute("SELECT lines FROM day_note WHERE id = ?", (ident,)).fetchone()[0] is None:
                        if time.monotonic() > until:
                            raise Stopped(f"{day.name}: no end within {WITHIN:.0f} s")
                        await asyncio.sleep(0.5)
                    scores.append(score(conn, host_dir, day, ident, rows))
                    away(conn, host_dir, ident, rows)
                    keep(report(scores, build, model, used, None))
                used.append(await made.usage())
    except Stopped as exc:
        stopped = str(exc)
    keep(report(scores, build, model, used, stopped))
    good, lines = verdicts(scores)
    print("\n".join([*lines, *([f"STOPPED: {stopped}"] if stopped else [])]))
    return good and stopped is None and len(scores) == len(days)
