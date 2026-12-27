"""#1142: Klepa's own message of today may say what somebody has had forgotten since, or keeps from its reader since.
The reader has read it, and Klepa does not say it again: it goes out of what a turn is told of her messages.

Where the message is tied to the thing, the paper or the fact it was made of, all of it goes with them. Else a fact goes
by its words, as out of a letter (#1108), and by its day or number alone too, for a message seldom has the words it was
said in. This asks only for what was forgotten or kept after the message went out, so on most days it takes nothing."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Collection
from datetime import datetime
from typing import NamedTuple

from .. import held, keeping
from ..kept import names_day
from ..knowledge import KEPT, Said
from ..matters import KEPT_OUT, item_visible
from ..not_told import NOT_TOLD, _names_its_day, _pieces, without
from ..originals import READABLE
from ..still_says import _iso, tells

_SAID = "SELECT statement, quote, field_kind, field_value, repeat FROM fact"
_DAY = re.compile(r"\d{4}-\d\d-\d\d")
_DAY_IN_ANY_YEAR = re.compile(r"(?:\d{4}|-)-\d\d-\d\d")
_NUMBER = re.compile(r"(?<![\d/-])(?<!\d[.,:])\d+(?:[.,:]\d+)*(?![/-]?\d)")  # "7", "89,90" and "15:30", each whole


class _Gone(NamedTuple):
    keys: set[str]  # the facts themselves
    facts: list[Said]  # each way they were said
    private: list[Said]  # what another said in their own chat for themselves alone: the message seldom can tell it


def left_of(conn: sqlite3.Connection, person: str, key: str, text: str, sent: str, now: float) -> str:
    """What this person's turn is still told of the message with this key, sent then; "" when nothing."""
    gone = _since(conn, person, datetime.fromisoformat(sent).timestamp(), now)
    if _goes_whole(conn, person, key, gone.keys):
        return ""
    if not (gone.facts or gone.private):
        return text
    names = tuple(str(row[0]) for row in conn.execute("SELECT name FROM member"))
    known = _known(conn, person, gone)
    private = [fact for fact in gone.private if not tells(known, fact)]
    left = without(text, gone.facts, known, names, its_page=False) or ""
    left = _without_lines(left, lambda line: any(_says_its_number(line, fact, known) for fact in gone.facts))
    left = _without_lines(left, lambda line: any(tells(line, fact) for fact in private))
    return left if any(char.isalnum() for char in left.replace(NOT_TOLD, "")) else ""


def _without_lines(text: str, goes: Callable[[str], bool]) -> str:
    for start, end in reversed(_pieces(text)):
        if goes(text[start:end]):
            text = text[:start] + NOT_TOLD + text[end:]
    return text


def _says_its_number(line: str, fact: Said, known: str) -> bool:
    """Whether a line says the fact's day or number, in whatever other words or language, and nothing known does."""
    words = f"{fact.value or ''}\n{fact.statement}"
    days = [day for one in _DAY.findall(words) if (day := _iso(one)) is not None]
    if any(names_day(line, day) and not names_day(known, day) for day in days):
        return True
    if _names_its_day(line, fact) and not _names_its_day(known, fact):  # a birthday's, of any year
        return True
    return bool(set(_numbers(_DAY_IN_ANY_YEAR.sub(" ", words))) & set(_numbers(line)) - set(_numbers(known)))


def _numbers(text: str) -> list[str]:
    """However a sum or an hour is written: "89,90" and "89.90", "1.200,00" and "1200", "15:30" and "15.30"."""
    return [re.sub(r"\D", "", re.sub(r"[.,]00$", "", one)).lstrip("0") for one in _NUMBER.findall(text)]


def _known(conn: sqlite3.Connection, person: str, gone: _Gone) -> str:
    """What the reader may still hear all the same, theirs or the family's, of what was said in those words."""
    facts = [*gone.facts, *gone.private]
    rows = conn.execute(
        "SELECT statement FROM fact WHERE space_id IN ('shared', ?) AND superseded_by IS NULL AND status != 'hidden' "
        "AND key NOT IN (SELECT value FROM json_each(?)) "
        "AND (quote IN (SELECT value FROM json_each(?)) OR statement IN (SELECT value FROM json_each(?)))",
        (
            f"personal:{person}",
            json.dumps(sorted(gone.keys)),
            json.dumps([one.quote for one in facts]),
            json.dumps([one.statement for one in facts]),
        ),
    ).fetchall()
    return "\n".join(str(row[0]) for row in rows)


def _since(conn: sqlite3.Connection, person: str, at: float, now: float) -> _Gone:
    """What this person was told by then and is not to be told now."""
    keys = {key for key, people in held.back(conn, now).items() if people - {person}}  # #1039: a day at most
    papers = []
    for one in conn.execute(
        "SELECT item, action, space_id, person_id, detail, at, MAX(seq) FROM privacy_journal "
        "WHERE item LIKE 'fact:%' OR item LIKE 'record:%' GROUP BY item"
    ).fetchall():
        kind, _, ident = str(one["item"]).partition(":")
        if one["action"] != "hide" or datetime.fromisoformat(one["at"]).timestamp() < at:
            continue
        if kind == "record":
            papers += [ident] if one["person_id"] != person else []  # made private: theirs to hear
        elif one["space_id"] in ("shared", f"personal:{person}") and (
            one["person_id"] != person or one["detail"] != KEPT  # kept from the others, and theirs to hear
        ):
            keys.add(ident)
    ways = conn.execute(
        f"{_SAID} WHERE key IN (SELECT value FROM json_each(?)) "
        "OR source_evidence_id IN (SELECT value FROM json_each(?))",
        (json.dumps(sorted(keys)), json.dumps(papers)),
    ).fetchall()
    kept = conn.execute(
        f"SELECT {keeping.WORDS}, EXISTS (SELECT 1 FROM evidence e WHERE e.id = s.evidence_id "
        f"AND e.space_id = 'shared') AS familys {keeping.FROM} WHERE s.statement IS NOT NULL AND s.quote IS NOT NULL "
        "AND k.person_id != ? AND MAX(k.since, COALESCE(k.forgotten_at, 0)) >= ?",
        (person, at),
    ).fetchall()
    facts = [Said(*row) for row in ways] + [Said(*row[:5]) for row in kept if row["familys"]]
    private = [Said(*row[:5]) for row in kept if not row["familys"]]
    return _Gone(keys, list(dict.fromkeys(facts)), list(dict.fromkeys(private)))


def _goes_whole(conn: sqlite3.Connection, person: str, key: str, facts: Collection[str]) -> bool:
    """Whether a thing or a paper the message was made of is not this person's to see any more, or rests on a fact that
    is gone. The week's summary is of many things and keeps no list of them: it goes by its words."""
    kind, _, rest = key.partition(":")
    if kind == "reminder":  # its recipients heard it, whoever's the thing is
        row = conn.execute(
            "SELECT r.recipients, r.item_id FROM reminder_firing f JOIN reminder r ON r.id = f.reminder_id "
            "WHERE f.id = ?",
            (rest.partition(":")[0],),
        ).fetchone()
        if row is None:
            return False
        item = conn.execute("SELECT * FROM item WHERE id = ?", (row["item_id"],)).fetchone()
        if item is not None and item["fact_key"] in facts:
            return True
        out = KEPT_OUT + person in json.loads(row["recipients"])
        return out and (item is None or not item_visible(conn, person, item))
    return any(
        item["fact_key"] in facts
        or not item_visible(conn, person, item)
        or (item["paper"] is not None and not _open(conn, person, str(item["paper"])))
        for item in _its_items(conn, kind, key, rest)
    )


def _its_items(conn: sqlite3.Connection, kind: str, key: str, rest: str) -> list[sqlite3.Row]:
    if kind == "fact_moved":  # the item, the fact and its version
        return conn.execute(
            "SELECT i.*, NULL AS paper FROM item i WHERE i.id = ?", (rest.partition(":")[0],)
        ).fetchall()
    if kind == "nudge":  # the person and the day
        return conn.execute(
            "SELECT i.*, NULL AS paper FROM bill_nudge n JOIN bill_nudge_line l ON l.nudge_id = n.id "
            "JOIN item i ON i.id = l.item_id WHERE n.person_id = ? AND n.day = ?",
            tuple(rest.rpartition(":")[::2]),
        ).fetchall()
    return conn.execute(
        "SELECT i.*, f.evidence_id AS paper FROM filing_notice n, json_each(n.effects) one "
        "JOIN filing_effect e ON e.id = one.value JOIN filing f ON f.extraction_id = e.filing_id "
        "JOIN item i ON i.id = e.item_id WHERE n.outbound_key = :key "
        "UNION SELECT i.*, f.evidence_id FROM payment_question q JOIN filing f ON f.extraction_id = q.filing_id "
        "JOIN item i ON i.id = q.item_id WHERE q.outbound_key = :key",
        {"key": key},
    ).fetchall()


def _open(conn: sqlite3.Connection, person: str, record: str) -> bool:
    """The paper is this person's to see, and nobody keeps something of it whose words a restore lost (#1120)."""
    row = conn.execute("SELECT space_id, state FROM evidence WHERE id = ?", (record,)).fetchone()
    if row is None or row["state"] not in READABLE or row["space_id"] not in ("shared", f"personal:{person}"):
        return False
    lost = f"SELECT 1 {keeping.FROM} WHERE s.evidence_id = ? AND s.statement IS NULL AND k.person_id != ?"
    return conn.execute(lost, (record, person)).fetchone() is None
