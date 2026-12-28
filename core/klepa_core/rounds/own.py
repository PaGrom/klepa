"""What is the family's own (#638): the one place that decides which words a round may have in view from the start.

A plan's text is the model's writing. It is own when the words that name something in it stand in what a member wrote or
said shortly before the plan was made or changed; a fact stands by its quote, a day's note by the message it is of.
Everything else, and all that somebody keeps to themselves, is a field: a kind, a day, the name of a thing Klepa knows.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from .. import held, keeping, matters
from ..dayfilter import is_pasted, says_secret
from ..host.messages import OwnMessages
from ..host.served import clean
from ..knowledge import Said, normalize, quoted_in
from ..locale import common_words, day_glue, little_words, month_words, weekday_words
from ..search import fold, has_cyrillic, plain
from ..set_before import Unsaid
from ..still_says import _forms, gives_away

FIELD_CHARS = 40  # the name of a thing: a sentence is none
FIELD_WORDS = 5
BEFORE_SECONDS = 1800.0  # a plan is made in the talk about it
AFTER_SECONDS = 5.0
_WORD = re.compile(r"\w+")
FIELD_DIGITS = 5  # a year and a little: more is a number to call or to pay to
_ADDRESS = re.compile(r"[^\W\d][./][^\W\d]{2}")  # a site's
_NAME = re.compile(r"[\w][\w .,'&/+-]*")


@dataclass(frozen=True)
class Seen:
    """A thing this person may see. `text`: its own words, or, when it is not own, what kind of thing it is."""

    key: str  # "item:12", "fact:<key>", "note:<row>.<n>"
    text: str
    own: bool
    kept: bool = False


def field(name: str | None) -> str | None:
    """The name of a thing Klepa knows, as a field: short, and with nothing in it that is no name."""
    text = " ".join(clean(name or "").split())
    if not text or len(text) > FIELD_CHARS or len(text.split()) > FIELD_WORDS or not _NAME.fullmatch(text):
        return None
    if sum(ch.isdigit() for ch in text) > FIELD_DIGITS or _ADDRESS.search(text):
        return None
    return text


def _words(text: str) -> tuple[set[str], set[str]]:
    """The words and numbers of a text that name something, and the everyday ones beside them; small words and those of
    a day are neither."""
    none = little_words() | day_glue() | month_words().keys() | weekday_words()
    words = {word for word in _WORD.findall(normalize(text)) if len(word) > 2 or any(ch.isdigit() for ch in word)}
    everyday = (words - none) & common_words()
    return words - none - everyday, everyday


def _bare(word: str) -> str:
    """Without the marks that people leave out when they type ("skoli" for "školi")."""
    return fold(word) if has_cyrillic(word) else plain(word)


def _said_as(word: str, one: str) -> bool:
    """The same word in another form. Only the ending may differ, and the less the shorter the word is: "con" is not
    "contract", for a stranger's word must not become a member's by three letters."""
    if word == one or any(ch.isdigit() for ch in word):
        return word == one
    short = min(len(word), len(one))
    same = next((at for at, (a, b) in enumerate(zip(word, one, strict=False)) if a != b), short)
    ending = 1 if same < 4 else 2 if same < 5 else 3 if same < 7 else 4
    if _forms(word) & _forms(one):  # a word that changes inside, as many do in Russian and Serbian
        return True
    return same >= max(3, short - (1 if short < 8 else 2)) and max(len(word), len(one)) - same <= ending


def stands_in(text: str, said: str, names: str = "") -> bool:
    """Whether every telling word of the text stands in what was said, in some form; the members' `names` are known. Of
    everyday words nobody said it may have as many as telling ones, and one in any case: with more, one name that was
    said would carry a stranger's whole sentence."""
    telling, everyday = _words(text)
    named, small = _words(said)
    there = {_bare(one) for one in named | set(_WORD.findall(normalize(names)))}
    if not telling or not all(any(_said_as(_bare(word), one) for one in there) for word in telling):
        return False
    return sum(not any(_said_as(_bare(word), _bare(one)) for one in small) for word in everyday) <= len(telling)


class Own:
    """`members`: each member's Telegram id; `names`: what each is called."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        messages: OwnMessages,
        members: Mapping[str, int],
        names: Mapping[str, str],
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn = conn
        self.messages = messages
        self.members = members
        self.names = names
        self.clock = clock

    # ---- a plan ------------------------------------------------------------------------------------------------------
    def unsaid(self, person: str) -> Unsaid:
        """What a plan is told this person without, as its reminder is (#1153)."""
        return Unsaid(self.conn, person, self.clock())

    def item(self, person: str, row: sqlite3.Row, unsaid: Unsaid | None = None) -> Seen | None:
        """None: it is not theirs to see. Who reads many hands in `unsaid`, which reads all that is gone."""
        if not matters.item_visible(self.conn, person, row):
            return None
        key, text = f"item:{row['id']}", clean(str(row["text"])).strip()
        kept = self._private(row) or self.kept(person, text)
        if kept:
            return Seen(key, self._kind_of(row, kept, None), False, True)
        unsaid = self.unsaid(person) if unsaid is None else unsaid
        told = clean(unsaid.item(row)).strip()
        if told and row["source"] == "person" and self._said(row, told):
            return Seen(key, told, True)
        name = self._name_of(person, row["fact_key"]) if told else None  # with no words left, none of its thing's
        # by when the plan was made and not when it was named: a name too few is no harm
        if name is not None and unsaid.left(name, float(row["created_at"])) != name:
            name = None
        return Seen(key, self._kind_of(row, kept, name), False)

    def _private(self, row: sqlite3.Row) -> bool:
        space = row["space_id"]
        if row["matter_id"] is not None:
            space = self.conn.execute("SELECT space_id FROM matter WHERE id = ?", (row["matter_id"],)).fetchone()[0]
        return str(space) != "shared"

    def _said(self, row: sqlite3.Row, text: str) -> bool:
        """Nothing tells which message changed a thing, so what counts is that its words are a member's own, and of the
        talk in which it got them."""
        times = {float(row[at]) for at in ("created_at", "person_at", "named_at") if row[at] is not None}
        said = "\n".join(self._around(at) for at in sorted(times))
        return stands_in(text, said, " ".join(self.names.values()))

    def _around(self, at: float) -> str:
        chats = json.dumps(sorted(self.members.values()))
        rows = self.conn.execute(
            "SELECT chat_id, message_id FROM host_message WHERE date BETWEEN ? AND ? AND joined_to IS NULL "
            "AND cancelled_at IS NULL AND sender_id = chat_id AND chat_id IN (SELECT value FROM json_each(?)) "
            "ORDER BY id",
            (at - BEFORE_SECONDS, at + AFTER_SECONDS, chats),
        ).fetchall()
        return "\n".join(self._typed(int(row["chat_id"]), int(row["message_id"])) for row in rows)

    def _typed(self, chat: int, message: int) -> str:
        """The member's own words in this message of their chat, but for what they may have pasted there."""
        parts = self.messages.own_parts(chat, message, chat)
        return "\n".join(words for _, words, spoken in parts if spoken or not is_pasted(words))

    @staticmethod
    def _kind_of(row: sqlite3.Row, kept: bool, name: str | None) -> str:
        what = "a bill" if row["nudge"] else {"event": "an event", "task": "a to-do"}.get(str(row["kind"]), "a due day")
        if kept:
            return f"{what}, kept"
        origin = " from a paper" if row["source"] == "document" else ""
        return f"{what}{origin}" + (f", {name}" if name else "")

    def _name_of(self, person: str, key: str | None) -> str | None:
        row = None if key is None else self._fact(person, key)
        return None if row is None else self.name(row)

    # ---- a fact ------------------------------------------------------------------------------------------------------
    def facts(self, person: str, where: str = "1", *given: object) -> list[sqlite3.Row]:
        """The facts this person is told in their own turn, as `Knowledge.recall` gives them, the oldest first."""
        spaces = matters.visible_spaces(person)
        return self.conn.execute(
            "SELECT f.*, e.name AS entity_name FROM fact f LEFT JOIN entity e ON e.id = f.entity_id "
            "WHERE f.superseded_by IS NULL AND f.status != 'hidden' AND f.space_id IN (?, ?) "
            f"AND f.key NOT IN (SELECT value FROM json_each(?)) AND ({where}) ORDER BY f.id",
            (*spaces, held.hidden_from(self.conn, self.clock(), spaces), *given),
        ).fetchall()

    def _fact(self, person: str, key: str) -> sqlite3.Row | None:
        return next(iter(self.facts(person, "f.key = ?", key)), None)

    def fact(self, person: str, row: sqlite3.Row) -> Seen | None:
        """A row of `facts`. The quote is shown to who said it (#1028); another reads Klepa's sentence, which is own
        when its words are the quote's."""
        known = self._fact(person, str(row["key"]))
        if known is None or known["id"] != row["id"]:
            return None
        key, statement, quote = f"fact:{row['key']}", clean(str(row["statement"])), clean(str(row["quote"]))
        if row["space_id"] != "shared" or self.kept(person, f"{statement}\n{quote}"):
            return Seen(key, "something kept", False, True)
        if quote.strip() and self._told(row):
            if row["created_by"] == person:
                return Seen(key, quote.strip(), True)
            if stands_in(statement, quote, " ".join(self.names.values())):
                return Seen(key, statement.strip(), True)
        name = self.name(row)
        return Seen(key, "a fact" + (f", {name}" if name else ""), False)

    def _told(self, row: sqlite3.Row) -> bool:
        """The quote stands in what a member wrote or said, and it can still be read there."""
        if row["source_kind"] != "message" or row["derived_under_external"] or row["migrated_from"] is not None:
            return False
        chat, message = row["source_chat_id"], row["source_message_id"]
        if message is None or chat not in self.members.values():
            return False
        return quoted_in(str(row["quote"]), self._typed(int(chat), int(message)))

    def name(self, row: sqlite3.Row) -> str | None:
        """What the fact is about, as a field. Of a paper of which somebody keeps something none is said, and not why:
        that would tell the others that there is something."""
        record = row["source_evidence_id"]
        kept = row["space_id"] != "shared" or (record is not None and self.paper_kept(str(record)))
        return None if kept else field(row["entity_name"])

    def paper_kept(self, record: str, but: str | None = None) -> bool:
        """`but`: what this person keeps themselves does not count."""
        return bool(keeping.by_others(self.conn, but, record)) or keeping.wordless(self.conn, [record], but=but)

    def papers_held(self, person: str) -> set[str]:
        """The papers of which something is held back from this person while its keeper is asked."""
        rows = self.conn.execute(
            "SELECT source_evidence_id FROM fact WHERE key IN (SELECT value FROM json_each(?)) "
            "AND source_evidence_id IS NOT NULL",
            (held.hidden_from(self.conn, self.clock(), matters.visible_spaces(person)),),
        )
        return {str(row[0]) for row in rows}

    # ---- what is kept ------------------------------------------------------------------------------------------------
    def kept(self, person: str, text: str) -> bool:
        """The text gives away what this person keeps to themselves, or is about a password or a code (`dayfilter`)."""
        if says_secret(text):
            return True
        rows = self.conn.execute(
            "SELECT statement, quote, field_kind, field_value, repeat FROM fact WHERE space_id = ? "
            "AND superseded_by IS NULL AND status != 'hidden' AND by_core = 0",
            (f"personal:{person}",),
        )
        return any(gives_away(text, "", Said(*row), self.names.values()) for row in rows)
