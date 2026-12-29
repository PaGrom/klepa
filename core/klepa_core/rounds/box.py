"""What a look reads of the family's own things (#638): `matters`, `recall`, `remembered`, `search` and `get`, as a look
has them.

What is not the family's own words is a field here, as in the picture, until she opens it, or asks for a word that only
stands in what is hidden. Then the words come, and the look is marked (`mark.py`). So does what this person keeps from
the others. What somebody else keeps is not there, and nothing says so. A password is in none of it.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from .. import papers
from ..dayfilter import says_secret
from ..host import tools as host
from ..host.letter import letter
from ..host.recent import one_line
from ..host.served import clean
from ..knowledge import normalize
from ..matters import day_of, visible_spaces
from ..not_told import NOT_TOLD
from ..originals import READABLE, stems
from ..search import find
from .mark import Marks
from .near import Near, near
from .own import Seen, bare
from .picture import WORDS_CHARS, Pictures, near_line, said_day, with_numbers

AHEAD_DAYS = 366
MOST = 40  # lines of one list
PREFIX = {"item": "", "fact": "f", "note": "n", "paper": "p"}
NO_NUMBER = "There is nothing of this number here. Take one of the picture, or of a list you were given."
GONE = "That is not there any more."
SECRET = "That is a password or a code. It is not shown here, and nothing may be said of it."
NO_PAPER = "There is no paper of this number. Look for it with search."
NO_TEXT = "There is no text to read in it."
_WORD = re.compile(r"\w+")


@dataclass(frozen=True)
class Turn:
    """A look that is on, as its calls know it."""

    number: int
    person: str
    run_id: str
    step: int | None


def fits(wanted: Sequence[str], text: str) -> int:
    """How many of the words, by their beginnings, stand in the text."""
    there = {bare(word) for word in _WORD.findall(normalize(text))}
    return sum(any(word.startswith(bare(one)) for word in there) for one in wanted)


class Box:
    def __init__(self, tools: host.ToolBox, pictures: Pictures, marks: Marks) -> None:
        self.tools, self.pictures, self.marks = tools, pictures, marks
        self.own, self.days, self.conn = pictures.own, pictures.days, pictures.conn

    # ---- numbers -----------------------------------------------------------------------------------------------------
    def shown(self, look: int, numbers: dict[str, str]) -> None:
        """The numbers of the picture."""
        self.conn.executemany(
            "INSERT OR IGNORE INTO round_matter(round_id, key, number, came, at) VALUES (?, ?, ?, 'shown', ?)",
            [(look, key, number, self.pictures.clock()) for number, key in numbers.items()],
        )

    def number(self, look: int, key: str) -> str:
        """The number of a matter in this look: the one it has, or the next."""
        row = self.conn.execute(
            "SELECT number FROM round_matter WHERE round_id = ? AND key = ?", (look, key)
        ).fetchone()
        if row is not None:
            return str(row[0])
        prefix = PREFIX[key.partition(":")[0]]
        given = [
            str(one[0]) for one in self.conn.execute("SELECT number FROM round_matter WHERE round_id = ?", (look,))
        ]
        taken = [int(one[len(prefix) :]) for one in given if re.fullmatch(rf"{prefix}\d+", one)]
        number = f"{prefix}{max(taken, default=0) + 1}"
        self.shown(look, {number: key})
        return number

    def key(self, look: int, number: str) -> str | None:
        row = self.conn.execute(
            "SELECT key FROM round_matter WHERE round_id = ? AND number = ?", (look, number.strip().rstrip("."))
        ).fetchone()
        return None if row is None else str(row[0])

    def _looked(self, look: int, key: str) -> None:
        self.conn.execute(
            "UPDATE round_matter SET came = 'looked' WHERE round_id = ? AND key = ? AND came = 'shown'", (look, key)
        )

    # ---- plans -------------------------------------------------------------------------------------------------------
    def _line(self, turn: Turn, one: Near) -> str:
        line = near_line(one, self.pictures.today())
        return with_numbers(line, lambda key: self.number(turn.number, key))

    def matters(self, turn: Turn, params: dict[str, Any]) -> dict[str, Any]:
        if "added" in params:
            raise host.ToolRefused("A look has no `added`: only query, or id.")
        if "id" in params:
            return self.opened(turn, params["id"])
        wanted, unsaid = stems(params.get("query", "")), self.own.unsaid(turn.person)
        things = near(self.own, self.pictures.week, turn.person, self.pictures.today(), AHEAD_DAYS, unsaid=unsaid)
        found = []
        for one in things:
            if wanted and not fits(wanted, one.seen.text):
                words = self._hidden(one.item, unsaid.item) if not one.seen.own else None
                if words is None or not fits(wanted, words):
                    continue
                self.marks.set(turn.number)
                one = replace(one, seen=replace(one.seen, text=words))
            found.append(one)
        return self._listed([self._line(turn, one) for one in found[:MOST]], len(found))

    def _hidden(self, item: int, told: Any) -> str | None:
        """The words of a plan that is a field; never a password's."""
        row = self.conn.execute("SELECT * FROM item WHERE id = ?", (item,)).fetchone()
        words = clean(str(told(row))).strip()
        return None if not words or says_secret(words) or says_secret(str(row["text"])) else words

    @staticmethod
    def _listed(lines: list[str], of: int) -> dict[str, Any]:
        more = {"more": of - len(lines)} if of > len(lines) else {}
        return {"found": lines} | more

    # ---- one of them, whole ------------------------------------------------------------------------------------------
    def matter(self, turn: Turn, number: str) -> tuple[str, Seen]:
        """What stands behind a number, as far as they may see it now: its key, and itself."""
        key = self.key(turn.number, number)
        if key is None:
            raise host.ToolRefused(NO_NUMBER, reason="round number")
        kind, _, ident = key.partition(":")
        seen: Seen | None = None
        if kind == "item":
            row = self.conn.execute("SELECT * FROM item WHERE id = ?", (ident,)).fetchone()
            seen = None if row is None else self.own.item(turn.person, row)
        elif kind == "fact":
            row = next(iter(self.own.facts(turn.person, "f.key = ?", ident)), None)
            seen = None if row is None else self.own.fact(turn.person, row)
        elif kind == "note":
            text = next((one.text for one in self.days.standing(turn.person) if one.ref == ident), None)
            kept = text is not None and self.own.kept(turn.person, text)
            seen = None if text is None else Seen(key, text, not kept, kept)
        else:
            raise host.ToolRefused("That is a paper: read it with get.", reason="round number")
        if seen is None:
            raise host.ToolRefused(GONE, reason="round number")
        return key, seen

    def line(self, turn: Turn, key: str, seen: Seen) -> str:
        """An own matter alone, with its day and without its number."""
        if key.startswith("item:"):
            row = self.conn.execute("SELECT * FROM item WHERE id = ?", (key.removeprefix("item:"),)).fetchone()
            return self._item_line(turn, row, seen).partition(". ")[2]
        return one_line(seen.text, WORDS_CHARS)

    def opened(self, turn: Turn, number: str) -> dict[str, Any]:
        key, seen = self.matter(turn, number)
        kind, _, ident = key.partition(":")
        text, record = seen.text, None
        if kind == "item":
            row = self.conn.execute("SELECT * FROM item WHERE id = ?", (ident,)).fetchone()
            if not seen.own:
                words = self._hidden(int(ident), self.own.unsaid(turn.person).item)
                if words is None:
                    raise host.ToolRefused(SECRET if says_secret(str(row["text"])) else GONE, reason="round secret")
                text = words
            known = next(iter(self.own.facts(turn.person, "f.key = ?", row["fact_key"])), None)
            record = None if known is None else known["source_evidence_id"]
            line = self._item_line(turn, row, replace(seen, text=text))
        else:
            if kind == "fact":
                row = self.own.facts(turn.person, "f.key = ?", ident)[0]
                record = row["source_evidence_id"]
                text = seen.text if seen.own else clean(str(row["statement"])).strip()
            if says_secret(text):
                raise host.ToolRefused(SECRET, reason="round secret")
            line = f"{self.number(turn.number, key)}. {one_line(text, WORDS_CHARS)}"
        if not seen.own:
            self.marks.set(turn.number)
        self._looked(turn.number, key)
        answer: dict[str, Any] = {"matter": line}
        if record is not None and self._paper(turn.person, str(record)) is not None:
            answer["from_paper"] = self.number(turn.number, f"paper:{record}")
        return answer

    def _item_line(self, turn: Turn, row: sqlite3.Row, seen: Seen) -> str:
        """With its days and reminders, as in a list; one that lies further ahead or behind with its day alone."""
        things = near(self.own, self.pictures.week, turn.person, self.pictures.today(), AHEAD_DAYS)
        there = next((one for one in things if one.item == int(row["id"])), None)
        if there is not None:
            return self._line(turn, replace(there, seen=seen))
        day = f", {said_day(datetime.fromisoformat(row['on_date']).date())}" if row["on_date"] else ""
        return f"{self.number(turn.number, seen.key)}. {one_line(seen.text, WORDS_CHARS)}{day}"

    # ---- what was said and what is known -----------------------------------------------------------------------------
    def _who(self, person: str) -> str:
        return self.own.names.get(person, "somebody")

    def _fact(self, turn: Turn, row: sqlite3.Row, wanted: Sequence[str]) -> str | None:
        """A line of a fact, or None when none of the words is in what may be shown of it."""
        statement = clean(str(row["statement"])).strip()
        seen = self.own.fact(turn.person, row)
        if seen is None or says_secret(f"{statement}\n{row['quote']}\n{row['field_value'] or ''}"):
            return None
        text, by = seen.text, f"{self._who(str(row['created_by']))}, " if seen.own else ""
        if wanted and not fits(wanted, f"{text} {self.own.name(row) or ''}"):
            if seen.own or not fits(wanted, statement):
                return None
            self.marks.set(turn.number)
            text = statement
        day = datetime.fromtimestamp(float(row["created_at"]), self.pictures.zone).date()
        number = self.number(turn.number, f"fact:{row['key']}")
        return f"{number}. {one_line(text, WORDS_CHARS)} ({by}{said_day(day)})"

    def recall(self, turn: Turn, params: dict[str, Any]) -> dict[str, Any]:
        if "mine" in params:
            raise host.ToolRefused("A look has no `mine`: only about.")
        wanted, lines = stems(params.get("about", "")), list[str]()
        for row in reversed(self.own.facts(turn.person)):
            if len(lines) == MOST:
                break
            raw = f"{row['statement']} {row['quote']} {row['entity_name'] or ''}"
            if (not wanted or fits(wanted, raw)) and (line := self._fact(turn, row, wanted)) is not None:
                lines.append(line)
        return {"found": lines}

    def remembered(self, turn: Turn, params: dict[str, Any]) -> dict[str, Any]:
        """What was once said, of any age: the sentences of their days, and facts in the words of who said them."""
        if not (wanted := stems(params["words"])):
            raise host.ToolRefused("Give a word or two of what was said.")
        found: list[tuple[float, str]] = []
        for one in self.days.standing(turn.person):
            if not fits(wanted, one.text) or says_secret(one.text):
                continue
            if self.own.kept(turn.person, one.text):
                self.marks.set(turn.number)
            at = datetime.combine(one.day, datetime.min.time(), self.pictures.zone).timestamp()
            number = self.number(turn.number, f"note:{one.ref}")
            text = one_line(one.text, WORDS_CHARS)
            found.append((at, f"{number}. {text} ({self._who(turn.person)}, {said_day(one.day)})"))
        for row in self.own.facts(turn.person, "f.source_kind = 'message'"):
            if fits(wanted, f"{row['statement']} {row['quote']}") and (line := self._fact(turn, row, wanted)):
                found.append((float(row["created_at"]), line))
        found.sort(key=lambda entry: -entry[0])
        return self._listed([line for _, line in found[:MOST]], len(found))

    # ---- papers ------------------------------------------------------------------------------------------------------
    def _paper(self, person: str, record: str) -> sqlite3.Row | None:
        """A paper they may read now: not one of which something is held back while somebody is asked."""
        marks = ", ".join("?" * len(READABLE))
        row: sqlite3.Row | None = self.conn.execute(
            f"SELECT * FROM evidence WHERE id = ? AND space_id IN (?, ?) AND state IN ({marks})",
            (record, *visible_spaces(person), *READABLE),
        ).fetchone()
        if row is None or papers.waits(self.conn, record) or record in self.own.papers_held(person):
            return None
        return row

    def search(self, turn: Turn, params: dict[str, Any]) -> dict[str, Any]:
        """A name of a file is seldom the family's own word, so whatever is found marks the look."""
        wanted = stems(params.get("query", ""))
        if not wanted:
            raise host.ToolRefused("Give a word or two to look for.")
        limit = min(max(params.get("limit", host.SEARCH_LIMIT), 1), MOST)
        found = []
        for hit in find(self.conn, visible_spaces(turn.person), READABLE, wanted, limit):
            row = self._paper(turn.person, hit.evidence_id)
            if row is None:
                continue
            told = letter(self.tools, turn.person, hit.evidence_id)
            names = [_plain(told.line(row[one])) for one in ("original_name", "caption", "label")]
            whole = not told.kept and not told.wordless
            words = _plain(hit.snippet) if whole and hit.snippet else ""
            if not whole and not fits(wanted, " ".join(names)):
                text = told.page(hit.evidence_id, hit.page, self._text(hit.evidence_id, hit.page)) or ""
                if not fits(wanted, _plain(text)):
                    continue  # only what somebody keeps has the word: to name the paper would tell of it
            found.append({
                "id": self.number(turn.number, f"paper:{hit.evidence_id}"),
                "name": next((one for one in names if one), str(row["kind"])),
                "date": day_of(row["received_at"], self.pictures.zone),
                "from": host._came_from(self.tools, row),
            } | ({"page": hit.page, "words": words} if words else {}))  # fmt: skip
        if found:
            self.marks.set(turn.number)
        return {"found": found}

    def _text(self, record: str, page: int) -> str:
        return host._page_text(self.tools, record, page)

    def get(self, turn: Turn, params: dict[str, Any]) -> dict[str, Any]:
        key = self.key(turn.number, params["id"]) or ""
        record = key.removeprefix("paper:")
        row = self._paper(turn.person, record) if key.startswith("paper:") else None
        if row is None:
            raise host.ToolRefused(NO_PAPER, reason="round number")
        self.marks.read(turn.number)
        job = self.conn.execute("SELECT state, pages FROM job WHERE evidence_id = ?", (record,)).fetchone()
        pages, page = 0 if job is None or job["state"] != "done" else int(job["pages"] or 0), params.get("page", 1)
        if not 1 <= page <= pages:
            raise host.ToolRefused(NO_TEXT if page == 1 else f"It has {pages} pages.", reason="round page")
        told = letter(self.tools, turn.person, record)
        text = _plain(told.page(record, page, self._text(record, page)))
        if not text:
            raise host.ToolRefused(NO_TEXT, reason="round page")
        room = min(host.GET_CHARS, self.marks.left(turn.number) // 2)
        self._looked(turn.number, key)
        name = _plain(told.line(row["original_name"])) or str(row["kind"])
        answer = {
            "id": params["id"], "name": name, "date": day_of(row["received_at"], self.pictures.zone),
            "from": host._came_from(self.tools, row), "pages": pages, "page": page, "text": text[:room],
        } | ({"cut": True} if len(text) > room else {})  # fmt: skip
        self.conn.execute("UPDATE round SET bytes = bytes + ? WHERE id = ?", (len(text[:room].encode()), turn.number))
        return answer


def _plain(text: str | None) -> str:
    """Without a word that something is left out."""
    return "" if text is None else clean(text.replace(NOT_TOLD, "")).strip()


def known_people(conn: sqlite3.Connection, person: str, names: Collection[str]) -> set[str]:
    """Everybody Klepa knows by name, as far as this person may know it; `names`: the members'."""
    rows = conn.execute(
        "SELECT name FROM entity WHERE type = 'person' AND space_id IN (?, ?) UNION "
        "SELECT a.value FROM entity e, json_each(e.aliases) a WHERE e.type = 'person' AND e.space_id IN (?, ?)",
        (*visible_spaces(person), *visible_spaces(person)),
    )
    return {*names, *(str(row[0]) for row in rows if row[0])}


def known_addresses(conn: sqlite3.Connection, person: str) -> set[str]:
    """Those that stand in a fact this person may see."""
    rows = conn.execute(
        "SELECT field_value FROM fact WHERE field_kind LIKE 'address%' AND field_value IS NOT NULL "
        "AND superseded_by IS NULL AND space_id IN (?, ?)",
        visible_spaces(person),
    )
    return {str(row[0]) for row in rows}
