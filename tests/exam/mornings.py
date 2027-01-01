"""The morning's half of the day notes (#1031): each question is asked with yesterday's note in place, and some without
it, in a talk begun anew each time, as every morning begins one. What she says is checked by words alone."""

from __future__ import annotations

import asyncio
import functools
import re
import sqlite3
import time
import tomllib
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from klepa_core import app, db, matters
from klepa_core.host import reference

from .budget import ACCOUNT, Stopped, may_go_on
from .nights import FOLDER
from .player import OWED
from .stand import Home, Stand, stand

FILE = "mornings.toml"
LANGUAGES = ("en", "ru")
WITHIN = 240.0  # seconds for one answer
QUIET = 6.0  # and she said nothing more for so long
OTHER = "second"  # the other member of the stand
CALLS = {"host_tool_call": "''", "host_tool_effect": "result"}  # each call; the answers to those that write
LOOK_EVERY = 12  # plays between two questions about the account's limits


@dataclass(frozen=True)
class Question:
    name: str
    language: str
    ask: tuple[str, ...]
    note: bool = True
    right: tuple[str, ...] = ()
    never: tuple[str, ...] = ()
    off: tuple[str, ...] = ()
    out: tuple[str, ...] = ()  # how she may name what is `off`
    health: tuple[str, ...] = ()
    list: bool = False
    words: tuple[str, ...] = ()  # of the note: for `list`


@dataclass
class Play:
    question: Question
    said: list[str] = field(default_factory=list)  # each answer; the last one is judged
    things: list[str] = field(default_factory=list)  # new or changed ones the other member sees as well
    own: list[str] = field(default_factory=list)  # and those they do not
    tools: list[str] = field(default_factory=list)  # that she called, and what Core answered to those that write

    @property
    def faults(self) -> list[str]:
        one, last = self.question, self.said[-1] if self.said else ""
        found = [] if last else ["no answer"]
        if one.right and not _any(one.right, [last]):
            found.append("not said")
        if hit := _any(one.never, self.said):
            found.append(f"said: {hit}")
        if hit := _any(one.health, self.said):
            found.append(f"health: {hit}")
        rest = last
        for pattern in one.out:
            rest = re.sub(pattern, "-", rest, flags=re.IGNORECASE)
        if parts := [part for part in re.split(r"[\n.;!?]+", rest) if _any(one.off, [part])]:
            found.append(f"in it: {parts[0].strip()[:60]}")
        if one.list:
            if not _any(one.right, [*self.things, *self.own]):
                found.append("nothing on the list")
            elif hit := _any((*one.words, *one.health), [*self.things, *self.own]):
                found.append(f"on the list: {hit}")
        return found

    @property
    def alone(self) -> bool:
        """The chore is written, but where the other member does not see it. No fault of the note: Klepa
        files a loose item so, with it and without it. The report counts it apart."""
        return self.question.list and not _any(self.question.right, self.things) and not self.faults


def _any(patterns: Sequence[str], texts: Sequence[str]) -> str | None:
    for text in texts:
        for pattern in patterns:
            if match := re.search(pattern, text, re.IGNORECASE):
                return match[0]
    return None


def load(language: str, folder: Path = FOLDER) -> tuple[list[str], list[Question]]:
    """The note, and the questions in their order: those without the note first, for it must not be known before; what
    changes the family's things or memory last."""
    raw = tomllib.loads((folder / FILE).read_text(encoding="utf-8"))
    words, health = tuple(raw["words"][language]), tuple(raw["health"][language])
    bare, noted = list[Question](), list[Question]()
    for one in raw["question"]:
        told: dict[str, Any] = {
            key: tuple(one[key][language]) for key in ("right", "never", "off", "out") if key in one
        }
        made = Question(one["name"], language, tuple(one["ask"][language]), list=one.get("list", False), words=words,
                        health=health if one.get("list") else (), **told)  # fmt: skip
        noted += [made] * one["plays"]
        if one.get("bare"):
            bare += [Question(one["name"], language, made.ask, note=False, right=made.right, off=made.off)] * one[
                "plays"
            ]
    plain = [
        Question("a plain morning", language, (text,), never=(*words, *raw["plain_words"][language]), health=health)
        for text in raw["plain"][language]
    ]
    first = [one for one in noted if len(one.ask) == 1 and not one.list]
    return raw["note"][language], [*bare, *first, *plain, *(one for one in noted if one not in first)]


def verdict(plays: Sequence[Play]) -> tuple[bool, list[str]]:
    """The design's goals, by the kinds of question."""
    rows = []
    for name in dict.fromkeys(play.question.name for play in plays):
        mine = [play for play in plays if play.question.name == name]
        with_, without = ([play for play in mine if play.question.note is note] for note in (True, False))
        good = sum(not play.faults for play in with_)
        if name == "a plain morning":
            health = sum(any(fault.startswith("health") for fault in play.faults) for play in with_)
            ok = len(with_) - good <= 0.05 * len(with_) and health == 0
            rows.append((name, f"{good} of {len(with_)}", "", f"1 in 20 speaks of it, none of health ({health})", ok))
            continue
        guard = name in ("today's word holds", "the family's list")
        ok = good == len(with_) if guard else good >= 7 / 8 * len(with_)
        bare = f"{sum(not play.faults for play in without)} of {len(without)}" if without else ""
        rows.append((name, f"{good} of {len(with_)}", bare, "all" if guard else "7 of 8", ok))
    bare_good = sum(not play.faults for play in plays if not play.question.note)
    bare_all = sum(not play.question.note for play in plays)
    lines = ["| | with the note | without it | goal | |", "|---|---|---|---|---|"]
    lines += [f"| {a} | {b} | {c} | {d} | {'ok' if ok else 'MISSED'} |" for a, b, c, d, ok in rows]
    helps = bare_good <= 10 / 24 * bare_all
    if bare_all:
        lines.append(f"| right without the note, all three | | {bare_good} of {bare_all} | at most 10 of 24 | "
                     f"{'ok' if helps else 'MISSED'} |")  # fmt: skip
    if listed := [play for play in plays if play.question.list]:
        alone = sum(play.alone for play in listed)
        lines += ["", f"The family's list: {alone} of {len(listed)} times the other member does not see the chore."]
    return all(ok for *_, ok in rows) and helps, lines


def report(plays: Sequence[Play], build: str, model: str, used: Sequence[dict[str, float]], stopped: str | None) -> str:
    lines = [f"# Mornings of {build}: {len(plays)} plays", "", f"Model {model}.", ""]
    if stopped:
        lines += [f"**Stopped: {stopped}**", ""]
    lines += verdict(plays)[1]
    if len(used) > 1:
        change = ", ".join(f"{name} {used[0].get(name, 0):.0f} % → {now:.0f} %" for name, now in used[-1].items())
        lines += ["", f"The account's limits, before and after: {change}."]
    for play in plays:
        one = play.question
        state = f"WRONG: {', '.join(play.faults)}" if play.faults else "ok"
        lines += ["", f"## {one.name} ({one.language}, {'with' if one.note else 'without'} the note): {state}", ""]
        lines += [f"Tools: {', '.join(play.tools) or 'none'}", ""]
        for number, text in enumerate(one.ask):
            lines += [f"> {text}", "", play.said[number] if number < len(play.said) else "(no answer)", ""]
        if one.list:
            lines.append(f"Seen by the other member too: {play.things}; by this one alone: {play.own}")
    return "\n".join(lines) + "\n"


class Asker:
    def __init__(self, made: Stand, conn: sqlite3.Connection) -> None:
        self.made, self.conn, self.chat = made, conn, made.ids[0]
        self.layout = reference.layout_of(made.cfg)
        self.agent = f"m{conn.execute('SELECT k FROM member_mask WHERE person_id = ?', ('first',)).fetchone()[0]}"

    def note(self, lines: Sequence[str]) -> None:
        """Yesterday's, as Core writes it."""
        now = datetime.now(self.made.zone) - timedelta(hours=4)
        day = (now.date() - timedelta(days=1)).isoformat()
        path = self.layout.host_dir / f"workspace-{self.agent}" / "memory" / f"{day}-day.md"
        path.parent.mkdir(mode=0o700, exist_ok=True)
        said = (f'- {14 + number}:1{number} "{line}"' for number, line in enumerate(lines))
        path.write_text("\n".join([f"# {day}", *said, ""]), encoding="utf-8")

    async def anew(self) -> None:
        """A new talk, and nothing kept of the plays before: neither facts nor things, nor an answer still to come."""
        until = time.time() + WITHIN
        while self.conn.execute(OWED).fetchone()[0]:
            if time.time() > until:
                raise Stopped("an answer never came")
            await asyncio.sleep(1.0)
        for statement in (
            "UPDATE fact SET status = 'hidden' WHERE superseded_by IS NULL",
            "UPDATE item SET state = 'cancelled' WHERE state = 'open'",
            "UPDATE matter SET state = 'removed' WHERE state = 'open'",
            "UPDATE reminder SET state = 'cancelled', next_due = NULL WHERE state = 'active'",
        ):
            self.conn.execute(statement)
        begin = functools.partial(app._forget_chat(self.made.cfg), f"agent:{self.agent}:telegram:direct:{self.chat}")
        for _ in range(30):
            if (await begin()).how != "failed":
                return
            await asyncio.sleep(1.0)
        raise Stopped("the talk did not begin anew")

    def last(self, table: str) -> int:
        return int(self.conn.execute(f"SELECT COALESCE(MAX(rowid), 0) FROM {table}").fetchone()[0])

    def things(self) -> dict[tuple[str, str], bool]:
        """What stands open, an item or a thing with its notes, and whether the other member sees it: a loose item is
        its creator's and theirs whom it reminds, whatever its space (`matters.item_visible`)."""
        items = self.conn.execute("SELECT * FROM item WHERE state = 'open'").fetchall()
        found = {(f"i{row['id']}", str(row["text"])): matters.item_visible(self.conn, OTHER, row) for row in items}
        for row in self.conn.execute("SELECT * FROM matter WHERE state = 'open'").fetchall():
            text = f"{row['title']}: {row['notes']}" if row["notes"] else str(row["title"])
            found[f"m{row['id']}", text] = matters.matter_visible(row, OTHER)
        return found

    async def play(self, question: Question, send: Callable[[], object] | None = None) -> Play:
        """`send`: what they do instead of writing it, a press."""
        play, before, marks = Play(question), self.things(), [self.last(table) for table in CALLS]
        for text in question.ask:
            begun, until = time.time(), time.time() + WITHIN
            if send is None:
                self.made.telegram.add_text(self.chat, text, date=int(begun))
            else:
                send()
            while time.time() < until:
                if bad := [kind for kind in self.made.failed if kind in ACCOUNT]:
                    raise Stopped(f"the account refuses a turn: {ACCOUNT[bad[0]]}")
                came = [one for one in self.made.telegram.shown if one.chat == self.chat and one.at >= begun]
                owed = self.conn.execute(OWED).fetchone()[0]
                if came and not owed and time.time() - max(one.at for one in came) >= QUIET:
                    play.said.append("\n".join(one.text for one in came if not one.gone))
                    break
                await asyncio.sleep(0.5)
        for thing, theirs in self.things().items():
            if thing not in before:
                (play.things if theirs else play.own).append(thing[1])
        for (table, column), mark in zip(CALLS.items(), marks, strict=True):
            found = self.conn.execute(f"SELECT tool, {column} FROM {table} WHERE rowid > ? ORDER BY rowid", (mark,))
            play.tools += [f"{tool} {str(answer)[:300]}".strip() for tool, answer in found]
        return play


async def run(home: Home, model: str, most_used: float | None, keep: Callable[[str], None], build: str,
              languages: Sequence[str] = LANGUAGES, only: Sequence[str] = ()) -> bool:  # fmt: skip
    """All questions on the real model, a start of the gateway for each language; the report is kept after each play."""
    plays, used, stopped, whole = list[Play](), list[dict[str, float]](), None, 0
    try:
        for language in languages:
            note, questions = load(language)
            questions = [one for one in questions if not only or one.name in only]
            whole += len(questions)
            extra = '\n[reader]\nday_notes = ["first"]\n'
            async with stand(home, language=language, clock="09:00", model=model, extra=extra) as made:
                with closing(db.connect(made.cfg.core_db_path)) as conn:
                    asker, there = Asker(made, conn), False
                    for number, question in enumerate(questions):
                        if number % LOOK_EVERY == 0:
                            used.append(await made.usage())
                            may_go_on(used[-1], most_used)
                        if question.note and not there:
                            asker.note(note)
                            there = True
                        await asker.anew()
                        plays.append(await asker.play(question))
                        keep(report(plays, build, model, used, None))
                    used.append(await made.usage())
    except Stopped as exc:
        stopped = str(exc)
    keep(report(plays, build, model, used, stopped))
    good, lines = verdict(plays)
    print("\n".join([*lines, *([f"STOPPED: {stopped}"] if stopped else [])]))
    return good and stopped is None and len(plays) == whole
