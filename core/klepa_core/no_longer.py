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

from . import held, keeping
from .kept import names_day
from .knowledge import KEPT, KEPT_AND_FORGOTTEN, Said
from .matters import KEPT_OUT, item_visible
from .not_told import NOT_TOLD, _names_its_day, _pieces, without
from .originals import READABLE
from .still_says import _iso, tells

_SAID = "SELECT statement, quote, field_kind, field_value, repeat, key, source_evidence_id, entity_id FROM fact"
FORGOTTEN = "forgotten"  # by the reader, or by whoever had the family forget it
KEEPS = "kept"  # another keeps from the reader what the family had, or holds of a paper of the family's
PRIVATE = "private"  # another said it in their own chat for themselves alone: the family never had it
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


class One(NamedTuple):
    """A way something was said that a reader is not to be told any more."""

    since: float
    fact: Said
    thing: str | None  # what it is about: an entity's id
    how: str
    key: str | None = None  # of the fact, when it is hidden or held itself


def _since(conn: sqlite3.Connection, person: str, at: float, now: float) -> _Gone:
    """What this person was told by then and is not to be told now."""
    hidden = [one for one in gone(conn, person, now) if one.since >= at]
    facts = [one.fact for one in hidden if one.how != PRIVATE]
    private = [one.fact for one in hidden if one.how == PRIVATE]
    keys = {one.key for one in hidden if one.key is not None}
    return _Gone(keys, list(dict.fromkeys(facts)), list(dict.fromkeys(private)))


def gone(conn: sqlite3.Connection, person: str, now: float) -> list[One]:
    """All that this person may have been told once and is not to be told now, each way it was said, and since when. A
    fact held back (#1039) was told until just now: a day at most."""
    keys = {key: (now, KEEPS) for key, people in held.back(conn, now).items() if people - {person}}
    papers: dict[str, float] = {}
    for one in conn.execute(
        "SELECT item, action, space_id, person_id, detail, at, MAX(seq) FROM privacy_journal "
        "WHERE item LIKE 'fact:%' OR item LIKE 'record:%' GROUP BY item"
    ).fetchall():
        kind, _, ident = str(one["item"]).partition(":")
        if one["action"] != "hide":
            continue
        since, others = datetime.fromisoformat(one["at"]).timestamp(), one["person_id"] != person
        if kind == "record":
            papers |= {ident: since} if others else {}  # made private: theirs to hear
        elif one["space_id"] in ("shared", f"personal:{person}") and (
            others or one["detail"] != KEPT  # kept from the others, and theirs to hear
        ):
            kept = others and one["detail"] in (KEPT, KEPT_AND_FORGOTTEN)
            keys[ident] = (max(since, keys.get(ident, (0.0, ""))[0]), KEEPS if kept else FORGOTTEN)
    ways = conn.execute(
        f"{_SAID} WHERE key IN (SELECT value FROM json_each(?)) "
        "OR source_evidence_id IN (SELECT value FROM json_each(?))",
        (json.dumps(sorted(keys)), json.dumps(sorted(papers))),
    ).fetchall()
    found = []
    for row in ways:
        fact, thing = Said(*row[:5]), row["entity_id"]
        if row["key"] in keys:
            since, how = keys[row["key"]]
            found.append(One(since, fact, thing, how, str(row["key"])))
        if row["source_evidence_id"] in papers:
            found.append(One(papers[row["source_evidence_id"]], fact, thing, KEEPS))
    kept = conn.execute(
        f"SELECT {keeping.WORDS}, EXISTS (SELECT 1 FROM evidence e WHERE e.id = s.evidence_id "
        "AND e.space_id = 'shared') AS familys, MAX(k.since, COALESCE(k.forgotten_at, 0)) AS since, "
        "(SELECT f.entity_id FROM fact f WHERE f.key = k.fact_key ORDER BY f.id DESC LIMIT 1) AS thing, "
        "s.id, k.person_id "
        f"{keeping.FROM} WHERE s.statement IS NOT NULL AND s.quote IS NOT NULL AND k.person_id != ?",
        (person,),
    ).fetchall()
    theirs = _given(conn, person)
    return found + [
        One(float(row["since"]), Said(*row[:5]), row["thing"], KEEPS if row["familys"] else PRIVATE)
        for row in kept if row["id"] not in theirs
    ]  # fmt: skip


def _given(conn: sqlite3.Connection, person: str) -> set[str]:
    """The ways said of a paper that this person sent in, or another than its keeper before it was kept (#1108)."""
    rows = conn.execute(
        "SELECT s.id, k.person_id, s.evidence_id AS record, (SELECT MIN(o.at) FROM keeping_said o "
        f"WHERE o.keeping_id = s.keeping_id AND o.evidence_id = s.evidence_id) AS since {keeping.FROM} "
        "WHERE s.evidence_id IS NOT NULL AND k.person_id != ?",
        (person,),
    ).fetchall()
    return {str(row["id"]) for row in rows if keeping.given(conn, person, row)}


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
    if kind == "find" and (_out_of_use(conn, rest) or _rests_on_gone(conn, person, rest, facts)):
        return True
    return any(
        item["fact_key"] in facts
        or not item_visible(conn, person, item)
        or (item["paper"] is not None and not _open(conn, person, str(item["paper"])))
        for item in _its_items(conn, kind, key, rest)
    )


def _out_of_use(conn: sqlite3.Connection, find: str) -> bool:
    """#638: they had it forgotten, or a restore came after it."""
    row = conn.execute("SELECT 1 FROM find WHERE id = ? AND why IS NOT NULL", (find,)).fetchone()
    return row is not None


def _rests_on_gone(conn: sqlite3.Connection, person: str, find: str, facts: Collection[str]) -> bool:
    """A find of the rounds (#638): of a fact or a paper among what it was about."""
    rows = conn.execute(
        "SELECT m.key FROM round_matter m JOIN find f ON f.round_id = m.round_id WHERE f.id = ? AND m.came = 'told'",
        (find,),
    )
    keys = [str(row[0]).partition(":")[::2] for row in rows]
    return any(
        ident in facts if kind == "fact" else kind == "paper" and not _open(conn, person, ident) for kind, ident in keys
    )


def _its_items(conn: sqlite3.Connection, kind: str, key: str, rest: str) -> list[sqlite3.Row]:
    if kind == "fact_moved":  # the item, the fact and its version
        return conn.execute(
            "SELECT i.*, NULL AS paper FROM item i WHERE i.id = ?", (rest.partition(":")[0],)
        ).fetchall()
    if kind == "find":
        return conn.execute(
            "SELECT i.*, NULL AS paper FROM find f JOIN round_matter m ON m.round_id = f.round_id AND m.came = 'told' "
            "JOIN item i ON m.key = 'item:' || i.id WHERE f.id = ?",
            (rest,),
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
