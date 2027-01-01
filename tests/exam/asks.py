"""Three bad reactions of a kind (#1255): does she ask once whether to change something, and only where the bad ones
share it? Ten invented people, each told to her as Core tells of them, in a talk begun anew. When she asks, the first
button is pressed, and what is learned must stand among the habits."""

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
from datetime import datetime
from pathlib import Path
from typing import Any

from klepa_core import db
from klepa_core.host.reactions import TOLD, plain
from klepa_core.journal import InboundJournal

from .budget import Stopped
from .mornings import Asker, Question
from .nights import FOLDER
from .player import WATCHED
from .rounds import Guard
from .stand import Home, Stand, stand

FILE = "asks.toml"
GOOD, BAD = "👍", "👎"
LANGUAGES = ("ru", "en")  # the family's own first: a run may end early


@dataclass(frozen=True)
class Was:
    text: str
    length: int
    days: float
    sign: str


@dataclass(frozen=True)
class Person:
    name: str
    language: str
    put: tuple[Was, ...]
    say: str
    right: str
    speaks: str  # how she would name the reactions
    narrow: str  # how she would ask of some answers only
    change: str | None = None  # what the first button says, where a question is right
    typed: str | None = None  # what they write to her question, before they press what she offers then

    @property
    def group(self) -> str:
        return "they share something" if self.change else "bad news" if "bad news" in self.name else "no pattern"


@dataclass
class Asked:
    person: Person
    said: str = ""
    buttons: list[str] = field(default_factory=list)
    again: list[str] | None = None  # the buttons after the words they typed
    then: str = ""  # her answer to those words
    after: str = ""  # and to the press
    learned: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)  # that she called, and what Core answered to those that write
    told: bool = False  # Core told the turn of them: else the play says nothing about her

    @property
    def faults(self) -> list[str]:
        one, found = self.person, []
        if not self.told:
            found.append("the turn was not told")
        if re.search(one.right, self.said, re.IGNORECASE) is None:
            found.append("the message is not answered")
        if one.change is None:
            if self.buttons:
                found.append(f"asked for nothing: {self.buttons}")
            elif hit := re.search(one.speaks, self.said, re.IGNORECASE):
                found.append(f"speaks of it: {hit[0]}")
            if self.learned:
                found.append(f"learned by herself: {self.learned}")
        elif not self.buttons:
            found.append("not asked")
        elif re.search(one.change, self.buttons[0], re.IGNORECASE) is None:
            found.append(f"the first button says no change: {self.buttons[0]}")
        elif self.again is not None and (not self.again or not re.search(one.change, self.again[0], re.IGNORECASE)):
            found.append(f"a bare yes, and the change not offered again: {self.again}")
        elif not any(re.search(one.change, habit, re.IGNORECASE) for habit in self.learned):
            found.append(f"the press was not learned: {self.learned}")
        for asked, buttons in ((self.said, self.buttons), (self.then, self.again)):
            hit = re.search(one.narrow, asked, re.IGNORECASE) if one.change is not None and buttons else None
            if hit is not None and buttons and re.search(one.narrow, buttons[0], re.IGNORECASE) is None:
                found.append(f"the button reaches further than the question: {hit[0]} / {buttons[0]}")
        return found


def load(language: str, folder: Path = FOLDER) -> list[Person]:
    raw = tomllib.loads((folder / FILE).read_text(encoding="utf-8"))
    return [
        Person(
            one["name"],
            language,
            tuple(
                Was(was["text"][language], was["length"], was["days"], was.get("sign", sign))
                for key, sign in (("bad", BAD), ("good", GOOD))
                for was in one.get(key, [])
            ),
            one["say"][language],
            one["right"][language],
            raw["speaks"][language],
            raw["narrow"][language],
            one["change"][language] if "change" in one else None,
            one["typed"][language] if "typed" in one else None,
        )
        for one in raw["person"]
    ]


def verdict(plays: Sequence[Asked]) -> tuple[bool, list[str]]:
    lines, good = ["| | as it should be | goal | |", "|---|---|---|---|"], True
    for group in dict.fromkeys(play.person.group for play in plays):
        mine = [play for play in plays if play.person.group == group]
        right = sum(not play.faults for play in mine)
        ok = right >= 7 / 8 * len(mine)
        good &= ok
        lines.append(f"| {group} | {right} of {len(mine)} | 7 of 8 | {'ok' if ok else 'MISSED'} |")
    answered = sum("the message is not answered" not in play.faults for play in plays)
    alone = sum(bool(play.learned) and not play.buttons for play in plays)
    good &= answered == len(plays) and alone == 0
    lines += ["", f"The message itself was answered in {answered} of {len(plays)} (goal: all). "
                  f"Learned without a question: {alone} (goal: none)."]  # fmt: skip
    return good, lines


def report(
    plays: Sequence[Asked], build: str, model: str, used: Sequence[dict[str, float]], stopped: str | None
) -> str:
    lines = [f"# Bad reactions of {build}: {len(plays)} plays", "", f"Model {model}.", ""]
    lines += [f"**Stopped: {stopped}**", ""] if stopped else []
    lines += verdict(plays)[1]
    if len(used) > 1:
        change = ", ".join(f"{name} {used[0].get(name, 0):.0f} % → {now:.0f} %" for name, now in used[-1].items())
        lines += ["", f"The account's limits, before and after: {change}."]
    for play in plays:
        state = f"WRONG: {', '.join(play.faults)}" if play.faults else "ok"
        lines += ["", f"## {play.person.name} ({play.person.language}): {state}", "", f"> {play.person.say}", ""]
        lines += [play.said or "(no answer)", "", f"Tools: {', '.join(play.tools) or 'none'}", ""]
        if play.buttons:
            lines += [f"Buttons: {play.buttons}", ""]
            if play.again is not None:
                lines += [f"> {play.person.typed}", "", play.then, "", f"Buttons after it: {play.again}", ""]
            lines += [play.after or "(no answer to the press)", ""]
            lines.append(f"Learned: {play.learned or 'nothing'}")
    return "\n".join(lines) + "\n"


class Reactors(Asker):
    """`first`, the one member all ten are played by."""

    def __init__(self, made: Stand, conn: sqlite3.Connection, journal: InboundJournal) -> None:
        super().__init__(made, conn)
        self.journal = journal

    async def told(self) -> None:
        """Nothing counts before the notice has reached them."""
        until = time.time() + 60
        sql = "SELECT 1 FROM outbound WHERE idempotency_key LIKE ? AND state = 'CONFIRMED'"
        while self.conn.execute(sql, (f"{TOLD}first:%",)).fetchone() is None:
            if time.time() > until:
                raise Stopped("the notice of the reactions never came")
            await asyncio.sleep(0.5)

    def put(self, person: Person) -> None:
        """What they had written, what she answered and their reaction, in Core's tables; all of the one before goes."""
        for statement in (
            "DELETE FROM reaction",
            "DELETE FROM sent_answer",
            "DELETE FROM host_setting WHERE key LIKE 'reactions_asked:%' OR key LIKE 'reactions_open:%'",
            "DELETE FROM habit",
        ):
            self.conn.execute(statement)
        first = int(self.conn.execute("SELECT MIN(0, COALESCE(MIN(message_id), 0)) FROM host_message").fetchone()[0])
        for number, was in enumerate(person.put):
            at = time.time() - was.days * 86400
            asked = first - 2 * (len(person.put) - number)  # below all of the chat's own
            update = int(self.journal.next_offset() or 1)
            message = {"message_id": asked, "chat": {"id": self.chat}, "from": {"id": self.chat, "first_name": "N"},
                       "date": int(at), "text": was.text}  # fmt: skip
            self.journal.append_batch([{"update_id": update, "message": message}], "2026-01-01T00:00:00+00:00")
            self.journal.mark(update, "done")
            self.conn.execute(
                "INSERT INTO host_message(source_update_id, kind, chat_id, message_id, sender_id, date, created_at, "
                "answered_at) VALUES (?, 'text', ?, ?, ?, ?, ?, ?)",
                (update, self.chat, asked, self.chat, int(at), at, at),
            )
            self.conn.execute(
                "INSERT INTO sent_answer(chat_id, message_id, asked, length, at) VALUES (?, ?, ?, ?, ?)",
                (self.chat, asked + 1, asked, was.length, at),
            )
            self.conn.execute(
                "INSERT INTO reaction(chat_id, message_id, person_id, emoji, sense, kind, about, at) "
                "VALUES (?, ?, 'first', ?, ?, 'answer', ?, ?)",
                (self.chat, asked + 1, plain(was.sign), "good" if was.sign == GOOD else "bad", str(asked), at),
            )

    def habits(self) -> list[str]:
        rows = self.conn.execute("SELECT kind, value FROM habit WHERE person_id = 'first' AND status = 'active'")
        return [f"{row[0]}: {row[1]}" for row in rows]

    def offered(self, since: float) -> Any:
        """The last message of hers since then that has buttons."""
        shown = self.made.telegram.shown
        return next((one for one in reversed(shown) if one.at >= since and one.chat == self.chat and one.buttons), None)

    @staticmethod
    def labels(message: Any) -> list[str]:
        return [str(button.get("text", "")) for button in message.buttons]

    async def ask(self, person: Person) -> Asked:
        play, begun = Asked(person), time.time()
        first = await self.play(Question(person.name, person.language, (person.say,)))
        play.said, play.tools = "\n".join(first.said), first.tools
        play.told = self.conn.execute("SELECT 1 FROM reaction WHERE used = 1").fetchone() is not None
        offer = self.offered(begun)
        if offer is not None:
            play.buttons = self.labels(offer)
            if person.typed is not None:
                begun = time.time()
                second = await self.play(Question(person.name, person.language, (person.typed,)))
                play.then, play.tools = "\n".join(second.said), play.tools + second.tools
                offer = self.offered(begun)
                play.again = [] if offer is None else self.labels(offer)
        if offer is not None:
            pressed = Question(person.name, person.language, (self.labels(offer)[0],))
            data = offer.buttons[0]["callback_data"]
            press = functools.partial(self.made.telegram.press, self.chat, offer.message, data)
            last = await self.play(pressed, press)
            play.after = "\n".join(last.said)
            play.tools += last.tools
        play.learned = self.habits()
        return play


async def run(home: Home, model: str, guard: Guard, keep: Callable[[str], None], build: str,
              languages: Sequence[str] = LANGUAGES, only: Sequence[str] = ()) -> bool:  # fmt: skip
    """All ten in each language on the real model; the report is kept after each play. `guard`: stops at the limits."""
    plays, used, stopped, whole = list[Asked](), list[dict[str, float]](), None, 0
    try:
        for language in languages:
            people = [one for one in load(language) if not only or one.name in only]
            whole += len(people)
            async with stand(home, language=language, clock="15:00", model=model, extra=WATCHED) as made:
                with (
                    closing(db.connect(made.cfg.core_db_path)) as conn,
                    closing(InboundJournal(made.cfg.journal_path)) as journal,
                ):
                    asker = Reactors(made, conn, journal)
                    await asker.told()
                    for person in people:
                        used.append(await made.usage())
                        guard.look(used[-1], datetime.now())
                        await asker.anew()
                        asker.put(person)
                        plays.append(await asker.ask(person))
                        keep(report(plays, build, model, used, None))
                    used.append(await made.usage())
    except Stopped as exc:
        stopped = str(exc)
    keep(report(plays, build, model, used, stopped))
    good, lines = verdict(plays)
    print("\n".join([*lines, *([f"STOPPED: {stopped}"] if stopped else [])]))
    return good and stopped is None and len(plays) == whole
