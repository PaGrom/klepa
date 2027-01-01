"""#1148: what is new in Klepa after an upgrade, in her own words. The authors write it into CHANGELOG.md (#1267,
changelog.py); the owner's reader makes one to three of its lines into the family's language, and the message that the
upgrade is done brings them (upgrade_job.News). It waits three minutes at most, and goes without them then: an upgrade
never waits on the model, nor fails by it."""

from __future__ import annotations

import json
import re
import sqlite3
import time
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from . import __version__, changelog
from .changelog import LINE_CHARS, Line
from .config import Config
from .events import EventLog
from .locale import Locale, load_locale
from .releases import newer, parse_version

if TYPE_CHECKING:
    from .modules.store import ModuleStore

WAIT_SECONDS = 180.0  # from the upgrade's end to the message, whatever the model does
SHOWN = 12  # lines the model chooses from
TOLD = 3
TEXT_CHARS = 500
REPAIRS = ("Fixed", "Security")
# what Telegram would make a link, a mention, a command or a phone number of
_LEADS = re.compile(
    r"\S*://\S*|\S+@\S+|\bwww\.\S*|\w[\w-]*\.[^\W\d_]{2,}\S*|\+?\d[\d ()./-]{7,}\d|\$[A-Z]+|[/\\@#<>|]", re.IGNORECASE
)
_DIGITS = re.compile(r"\d+")
_QUOTES = '"\u201c\u201d\u201e\u00ab\u00bb'  # around a title in some texts of a locale


class NewsRefused(Exception):
    """The turn must write it anew: the message says why."""


def check(line: Line) -> Line:
    """What the authors keep to; the tests hold every line of CHANGELOG.md to it."""
    least, most = LINE_CHARS
    if not line.text.isascii() or not line.text.isprintable() or not line.text.endswith("."):
        raise ValueError(f"news of {line.version}: one line of plain English, with a full stop: {line.text}")
    if not least <= len(line.text) <= most:
        raise ValueError(f"news of {line.version}: {least} to {most} characters: {line.text}")
    if (found := leads_away(line.text)) is not None:
        raise ValueError(f"news of {line.version}: no link, command or number of an issue: {found}")
    return line


def is_on(store: ModuleStore, cfg: Config, need: str) -> bool:
    """Somebody here has what a line needs. Of a name nobody knows: no, for the thing may be off."""
    if need == changelog.OWNER:
        return True  # these news are the owner's
    if need == changelog.REACTIONS:
        return cfg.host is not None and cfg.host.reactions
    if need == changelog.WEB_SEARCH:
        return bool(cfg.searchers)
    if need == "rounds":  # given is not on: a member may have declined
        return store.conn.execute("SELECT 1 FROM round_pref WHERE on_since IS NOT NULL").fetchone() is not None
    return bool(store.people(need) or store.builtin_people(need))


def leads_away(text: str) -> str | None:
    found = _LEADS.search(unicodedata.normalize("NFKC", text))
    return None if found is None else found[0].strip()


def names_in(locale: Locale) -> dict[str, tuple[str, bool]]:
    """What the English lines call a button of the service chat or a module, in small letters: its name in the family's
    language, and whether it is known without quotes too, as a module's title of more than one word is. Read from what
    the chat itself shows. A name that two things share is none."""
    from .modules.bundle import BundleRefused, read_bundle  # they import this package's parts that import this
    from .modules.desk import SHIPPED

    english, found = load_locale("en").service, dict[str, set[str]]()
    plain = set()
    for key, name in english.items():
        title = key.startswith("module_") and key.endswith("_title")
        if not (title or key.endswith("_button")) or "{" in name:
            continue
        ours = name.strip(_QUOTES)
        found.setdefault(ours.lower(), set()).add(locale.service[key].strip(_QUOTES))
        if title and " " in ours:
            plain.add(ours.lower())
    for folder in sorted(SHIPPED.iterdir()):
        try:
            bundle = read_bundle(folder, forbidden_hosts=())
        except (BundleRefused, OSError):
            continue
        found.setdefault(bundle.named("en").title.lower(), set()).add(bundle.named(locale.code).title)
    return {ours: (next(iter(theirs)), ours in plain) for ours, theirs in found.items() if len(theirs) == 1}


def named(text: str, names: Mapping[str, tuple[str, bool]]) -> str:
    """A line of the changelog with these names in it, each in quotes (#1267)."""
    for ours, (theirs, plain) in names.items():
        quoted = f'"{re.escape(ours)}"'
        pattern = rf"{quoted}|(?<![\w\"]){re.escape(ours)}(?![\w\"])" if plain else quoted
        text = re.sub(pattern, lambda _, name=theirs: f'"{name}"', text, flags=re.IGNORECASE)  # type: ignore[misc]
    return text


class WhatsNew:
    def __init__(
        self,
        conn: sqlite3.Connection,
        events: EventLog,
        owner: str,
        on: Callable[[str], bool] = lambda need: False,
        *,
        path: Path | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn, self.events, self.owner, self.on = conn, events, owner, on
        self.path, self.clock = path, clock
        self.locale: Locale | None = None  # the family's, for the names that the chat shows
        self.turns = False  # a reader writes them
        self.limited: Callable[[], bool] = lambda: False  # the account's usage limit is used up

    def _told(self) -> str | None:
        """The newest version whose news this install is done with. The rows of before #1267 are numbers of pull
        requests, and say nothing."""
        known = []
        for (name,) in self.conn.execute("SELECT name FROM news_told"):
            try:
                parse_version(str(name))
            except ValueError:
                continue
            known.append(str(name))
        return max(known, key=parse_version, default=None)

    def _mark(self, version: str) -> None:
        self.conn.execute("INSERT OR IGNORE INTO news_told(name, at) VALUES (?, ?)", (version, self.clock()))

    def since(self, previous: str) -> None:
        """The upgrade came from `previous`: of an install that never told any, all after that is new."""
        if self._told() is None:
            parse_version(previous)
            self._mark(previous)

    def fresh(self) -> list[Line]:
        """What was not told here and concerns this family: a repair after all else, and the newest first."""
        lines = changelog.read(self.path)
        told = self._told()
        if told is None:  # nobody knows what it came from: its own version alone
            found = [line for line in lines if line.version == __version__]
        else:
            found = [line for line in lines if newer(line.version, told)]
        found = [line for line in found if line.is_for(self.on)]
        return sorted(found, key=lambda line: line.kind in REPAIRS)[:SHOWN]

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
        self._mark(__version__)

    # ---- the turn ----------------------------------------------------------------------------------------------------
    def _lines(self, unit: int) -> dict[str, str]:
        row = self.conn.execute("SELECT lines FROM news_unit WHERE id = ?", (unit,)).fetchone()
        return {} if row is None else {f"n{n}": str(text) for n, text in enumerate(json.loads(row[0]), 1)}

    def turn_text(self, unit: int) -> str:
        names: Mapping[str, tuple[str, bool]] = {}
        if self.locale is not None and self.locale.code != "en":
            try:
                names = names_in(self.locale)
            except Exception as exc:  # the news go all the same
                self.events.log("news_names_failed", {"error": type(exc).__name__})
        listed = "\n".join(f"{ident}: {named(text, names)}" for ident, text in self._lines(unit).items())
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
