"""#1148: what is new in Klepa after an upgrade, in her own words. The author of a change writes one English sentence
into `news/<number of the pull request>.toml`; the owner's reader makes one to three of them into the family's
language, and the message that the upgrade is done brings them (upgrade_job.News). It waits three minutes at most, and
goes without them then: an upgrade never waits on the model, nor fails by it."""

from __future__ import annotations

import json
import re
import sqlite3
import time
import tomllib
import unicodedata
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from .events import EventLog

if TYPE_CHECKING:
    from .modules.store import ModuleStore

FOLDER = Path(__file__).parent / "news"
WAIT_SECONDS = 180.0  # from the upgrade's end to the message, whatever the model does
SHOWN = 12  # lines the model chooses from
TOLD = 3
TEXT_CHARS = 500
LINE_CHARS = (10, 200)
# what Telegram would make a link, a mention, a command or a phone number of
_LEADS = re.compile(
    r"\S*://\S*|\S+@\S+|\bwww\.\S*|\w[\w-]*\.[^\W\d_]{2,}\S*|\+?\d[\d ()./-]{7,}\d|\$[A-Z]+|[/\\@#<>|]", re.IGNORECASE
)
_DIGITS = re.compile(r"\d+")


class Line(NamedTuple):
    name: str  # the number of the pull request
    text: str
    needs: str | None  # a module that somebody must have


class NewsRefused(Exception):
    """The turn must write it anew: the message says why."""


def read(path: Path) -> Line:
    told = tomllib.loads(path.read_text(encoding="utf-8"))
    needs = told.get("needs")
    return Line(path.stem, str(told["text"]), None if needs is None else str(needs))


def check(path: Path) -> Line:
    """What the authors keep to; the tests hold every file that ships to it."""
    line = read(path)
    least, most = LINE_CHARS
    if not line.text.isascii() or not line.text.isprintable() or not line.text.endswith("."):
        raise ValueError(f"news {line.name}: one line of plain English, with a full stop")
    if not least <= len(line.text) <= most:
        raise ValueError(f"news {line.name}: {least} to {most} characters")
    if (found := leads_away(line.text)) is not None:
        raise ValueError(f"news {line.name}: no link, command or number of an issue: {found}")
    return line


def names(folder: Path = FOLDER) -> list[str]:
    return [path.stem for path in folder.glob("*.toml") if path.stem.isdecimal()]


def is_on(store: ModuleStore, module_id: str) -> bool:
    return bool(store.people(module_id) or store.builtin_people(module_id))


def leads_away(text: str) -> str | None:
    found = _LEADS.search(unicodedata.normalize("NFKC", text))
    return None if found is None else found[0].strip()


class WhatsNew:
    def __init__(
        self,
        conn: sqlite3.Connection,
        events: EventLog,
        owner: str,
        on: Callable[[str], bool] = lambda module: False,
        *,
        folder: Path = FOLDER,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn, self.events, self.owner, self.on = conn, events, owner, on
        self.folder, self.clock = folder, clock
        self.turns = False  # a reader writes them
        self.limited: Callable[[], bool] = lambda: False  # the account's usage limit is used up

    def fresh(self) -> list[Line]:
        """What was not told here and concerns this family, the newest first."""
        told = {str(row[0]) for row in self.conn.execute("SELECT name FROM news_told")}
        found = []
        for name in sorted(set(names(self.folder)) - told, key=int, reverse=True):
            try:
                line = read(self.folder / f"{name}.toml")
            except (OSError, ValueError, KeyError):  # one broken line costs the others nothing
                continue
            if line.needs is None or self.on(line.needs):
                found.append(line)
        return found[:SHOWN]

    # ---- the message that waits for it -------------------------------------------------------------------------------
    def words(self, at: float) -> str | None:
        """What to say with the word of the upgrade that ended `at`; "" when there is nothing, None while it is
        written."""
        late = self.clock() - at >= WAIT_SECONDS
        row = self.conn.execute("SELECT id, state, text FROM news_unit WHERE kept_at = ?", (at,)).fetchone()
        if row is None:
            if late or not self.turns or self.limited():
                return ""
            lines = self.fresh()
            if not lines:
                return ""
            self.conn.execute(
                "INSERT INTO news_unit(kept_at, lines, state, queued_at) VALUES (?, ?, 'queued', ?)",
                (at, json.dumps([line.text for line in lines]), self.clock()),
            )
            return None
        if row["state"] in ("queued", "running"):
            if not late:
                return None
            self.conn.execute(  # no turn is spent on it any more, and one that runs can write nothing
                "UPDATE news_unit SET state = 'failed', error = 'late', ended_at = ? WHERE id = ?",
                (self.clock(), row["id"]),
            )
        return str(row["text"]) if row["state"] == "written" else ""

    def done(self, at: float) -> None:
        """The message goes out (in its transaction): what it told, or need not tell, is never offered again. Lines
        that no words were found for stay new."""
        row = self.conn.execute("SELECT state FROM news_unit WHERE kept_at = ?", (at,)).fetchone()
        if self.fresh() and (row is None or row["state"] not in ("written", "nothing")):
            return
        self.conn.executemany(
            "INSERT OR IGNORE INTO news_told(name, at) VALUES (?, ?)",
            [(name, self.clock()) for name in names(self.folder)],
        )

    # ---- the turn ----------------------------------------------------------------------------------------------------
    def _lines(self, unit: int) -> dict[str, str]:
        row = self.conn.execute("SELECT lines FROM news_unit WHERE id = ?", (unit,)).fetchone()
        return {} if row is None else {f"n{n}": str(text) for n, text in enumerate(json.loads(row[0]), 1)}

    def turn_text(self, unit: int) -> str:
        listed = "\n".join(f"{ident}: {text}" for ident, text in self._lines(unit).items())
        return f"What is new, a line each. Write it and call klepa__write_news.\n\n{listed}"

    def write(self, unit: int, text: str, ids: Sequence[str]) -> None:
        row = self.conn.execute("SELECT state FROM news_unit WHERE id = ?", (unit,)).fetchone()
        if row is None or row["state"] != "running":
            raise NewsRefused("the news are over")
        text = "".join(ch for ch in text if ch == "\n" or unicodedata.category(ch)[0] != "C").strip()
        if bool(text) != bool(ids):
            raise NewsRefused("text and ids: both, or both empty when nothing is worth telling")
        lines = self._lines(unit)
        if strange := [one for one in ids if one not in lines]:
            raise NewsRefused(f"ids: {', '.join(strange)} is not listed")
        if len(set(ids)) != len(ids) or len(ids) > TOLD:
            raise NewsRefused(f"ids: each once, at most {TOLD}")
        if len(text) > TEXT_CHARS:
            raise NewsRefused(f"text: at most {TEXT_CHARS} characters")
        for said in text.splitlines():
            if (found := leads_away(said)) is not None:
                raise NewsRefused(f"text: no link, address, command or long number, but it has “{found}”")
        known = {number for one in ids for number in _DIGITS.findall(lines[one])}
        for number in _DIGITS.findall(unicodedata.normalize("NFKC", text)):
            if number not in known:
                raise NewsRefused(f"text: “{number}” stands in no line you told of")
        self.conn.execute(
            "UPDATE news_unit SET state = ?, text = ?, ended_at = ? WHERE id = ? AND state = 'running'",
            ("written" if text else "nothing", text, self.clock(), unit),
        )
        self.events.log("news_written", {"told": len(ids)})
