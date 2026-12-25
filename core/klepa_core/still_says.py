"""#944: a fact somebody keeps to themselves from a family record may stand on in the family's things: in the text of
the appointment the same letter made, or in a matter's notes. Here they are found, and a text with just that fact taken
out is told from any other new text."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Collection
from datetime import date

from .kept import names_day
from .knowledge import TELLING_DIGITS, Said, _backs, normalize, of_its_record
from .locale import day_glue
from .matters import household_bill, item_visible
from .originals import stems

SHOWN = 5  # things named in one answer
LONGEST = 160  # and characters of each
_WORD = re.compile(r"\w+")


def _says(text: str, fact: Said, *, linked: bool) -> bool:
    """Whether a text tells the fact: by its quote's words, or by its value. In a thing that nothing ties to the record,
    a short number ("12") is more likely another one."""
    if _within(fact.quote, text):
        return True
    value = fact.value
    if value is None:
        return linked and any(ch.isdigit() for ch in fact.quote) and _backs(text, None, _figures(fact.quote))
    if not linked and sum(ch.isdigit() for ch in value) < TELLING_DIGITS:
        return False
    if any(ch.isdigit() for ch in value):
        return _backs(text, fact.kind, value)
    return _within(value, text)


def _figures(text: str) -> str:
    return " ".join(word for word in _WORD.findall(text) if any(ch.isdigit() for ch in word))


def _within(part: str, text: str) -> bool:
    """The words of one stand in the other, one after another."""
    mine, its = (f" {' '.join(_WORD.findall(normalize(one)))} " for one in (part, text))
    return bool(mine.strip()) and mine in its


def _family_sees(conn: sqlite3.Connection, item: sqlite3.Row, others: Collection[str]) -> bool:
    """Others of the family see the thing; one of a family matter is the family's with nobody else in it yet."""
    if household_bill(item):
        return True
    if item["matter_id"] is not None:
        matter = conn.execute("SELECT space_id FROM matter WHERE id = ?", (item["matter_id"],)).fetchone()
        return bool(matter["space_id"] == "shared")
    return any(item_visible(conn, person, item) for person in others)


def _on_a_day_of(letter: str, item: sqlite3.Row) -> bool:
    """The record names the thing's day. A filing that gave a thing already there only other words leaves no trace of
    it, nor does a turn that read the record."""
    return item["on_date"] is not None and names_day(letter, date.fromisoformat(str(item["on_date"])))


_TIED = f"""SELECT i.id FROM item i JOIN matter_record r ON r.matter_id = i.matter_id WHERE r.evidence_id = :record
    UNION SELECT e.item_id FROM filing_effect e JOIN filing f ON f.extraction_id = e.filing_id
        WHERE f.evidence_id = :record
    UNION SELECT i.id FROM item i JOIN fact ON fact.key = i.fact_key
        WHERE fact.source_evidence_id = :record AND {of_its_record()}"""


def still_says(
    conn: sqlite3.Connection, record: str, fact: Said, person: str, others: Collection[str]
) -> list[tuple[str, str]]:
    """The things this person and others of the family see that tell the fact of this record, in their text, in a
    reminder's that keeps older words, or by standing on that day: each one's id and the text that does. What only
    another member sees is theirs: it is not told."""
    tied = {int(row[0]) for row in conn.execute(_TIED, {"record": record})}
    pages = conn.execute("SELECT text FROM evidence_text WHERE evidence_id = ? ORDER BY page", (record,))
    letter = "\n".join(str(row[0]) for row in pages)
    found = []
    for item in conn.execute("SELECT * FROM item WHERE state != 'cancelled' ORDER BY id").fetchall():
        if not item_visible(conn, person, item) or not _family_sees(conn, item, others):
            continue
        linked = int(item["id"]) in tied or _on_a_day_of(letter, item)
        reminds = conn.execute(
            "SELECT text FROM reminder WHERE item_id = ? AND state = 'active' ORDER BY id", (item["id"],)
        )
        texts = [str(item["text"]), *(str(row[0]) for row in reminds)]
        dated = linked and (fact.kind or "").startswith("date") and item["on_date"] == fact.value
        told = texts[0] if dated else next((text for text in texts if _says(text, fact, linked=linked)), None)
        if told is not None:
            found.append((f"i{item['id']}", told))
    for matter in conn.execute(
        "SELECT m.*, EXISTS (SELECT 1 FROM matter_record r WHERE r.matter_id = m.id AND r.evidence_id = ?) AS tied "
        "FROM matter m WHERE m.space_id = 'shared' AND m.state != 'removed' ORDER BY m.id",
        (record,),
    ).fetchall():
        for text in (str(matter["title"]), str(matter["notes"])):
            if text and _says(text, fact, linked=bool(matter["tied"])):
                found.append((f"m{matter['id']}", text))
    return found


def named(found: list[tuple[str, str]]) -> str:
    """Those things in one line for the model, the many cut short."""
    line = ", ".join(
        f"{ident} (“{text if len(text) <= LONGEST else text[:LONGEST] + '…'}”)" for ident, text in found[:SHOWN]
    )
    return line + (f" and {len(found) - SHOWN} more" if len(found) > SHOWN else "")


def only_without_it(conn: sqlite3.Connection, person: str, before: str, after: str) -> bool:
    """Whether a new text is the old one with nothing but a fact taken out that this person keeps to themselves from a
    family record: no word is new or moved, and each stretch that is gone holds the value, or the quote when there is
    none, and is the fact's words, but for the name of what it is about."""
    old, new = (_WORD.findall(normalize(text)) for text in (before, after))
    gone: list[list[str]] = []
    rest, stood = iter(new), True
    ahead = next(rest, None)
    for word in old:
        if word == ahead:
            ahead, stood = next(rest, None), True
            continue
        if stood:
            gone.append([])
        gone[-1].append(word)
        stood = False
    if ahead is not None or not gone or not new:
        return False
    for row in conn.execute(
        "SELECT f.statement, f.quote, f.field_kind, f.field_value, f.repeat, COALESCE(e.name, '') AS about FROM fact f "
        "JOIN evidence v ON v.id = f.source_evidence_id AND v.space_id = 'shared' "
        "LEFT JOIN entity e ON e.id = f.entity_id WHERE f.space_id = ? AND f.source_kind = 'record' "
        "AND f.superseded_by IS NULL AND f.status != 'hidden'",
        (f"personal:{person}",),
    ).fetchall():
        fact = Said(*row[:5])
        if not _says(before, fact, linked=True) or _says(after, fact, linked=True):
            continue
        its = {one for text in (fact.statement, fact.quote, fact.value or "") for one in _forms(text)}
        its -= _forms(row["about"])
        core = _forms(fact.value or fact.quote)
        if all(
            any(_forms(word) <= core for word in stretch)
            and all(word in day_glue() or _forms(word) <= its for word in stretch)
            for stretch in gone
        ):
            return True
    return False


def _forms(text: str) -> set[str]:
    return {stem for word in _WORD.findall(normalize(text)) for stem in (stems(word) or {word})}
