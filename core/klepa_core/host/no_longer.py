"""#1142: Klepa's own message of today may say what somebody has had forgotten since, or keeps from its reader since.
The reader has read it, and Klepa does not say it again: it goes out of what a turn is told of her messages.

By the thing or the paper it was made of, where the message is tied to one, all of it goes; by a fact, the sentences
that tell it, as out of a letter (#1108). What is asked is only what was forgotten or kept after the message went out,
so a word too many taken out costs one line of context for a day."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime

from .. import keeping
from ..knowledge import KEPT, Said
from ..matters import KEPT_OUT, item_visible
from ..not_told import NOT_TOLD, without
from ..originals import READABLE

_FACT = "SELECT statement, quote, field_kind, field_value, repeat FROM fact"


def left_of(conn: sqlite3.Connection, person: str, key: str, text: str, sent: str) -> str:
    """What this person's turn is still told of the message with this key, sent then; "" when nothing."""
    if _its_things_gone(conn, person, key):
        return ""
    facts = _since(conn, person, sent)
    if not facts:
        return text
    names = tuple(str(row[0]) for row in conn.execute("SELECT name FROM member"))
    known = conn.execute(  # the reader's by now all the same, theirs or the family's
        "SELECT statement FROM fact WHERE space_id IN ('shared', ?) AND superseded_by IS NULL AND status != 'hidden' "
        "AND (quote IN (SELECT value FROM json_each(?)) OR statement IN (SELECT value FROM json_each(?)))",
        (f"personal:{person}", json.dumps([one.quote for one in facts]), json.dumps([one.statement for one in facts])),
    ).fetchall()
    left = without(text, facts, "\n".join(str(row[0]) for row in known), names, its_page=False) or ""
    return left if any(char.isalnum() for char in left.replace(NOT_TOLD, "")) else ""


def _since(conn: sqlite3.Connection, person: str, sent: str) -> list[Said]:
    """Each way a fact was said that was forgotten, or kept by another, after this moment, and still is."""
    at = datetime.fromisoformat(sent).timestamp()
    rows = conn.execute(
        f"SELECT {keeping.WORDS} {keeping.FROM} WHERE s.statement IS NOT NULL AND s.quote IS NOT NULL "
        "AND k.person_id != ? AND MAX(k.since, COALESCE(k.forgotten_at, 0)) >= ?",
        (person, at),
    ).fetchall()
    last = conn.execute(
        "SELECT item, action, person_id, detail, at, MAX(seq) FROM privacy_journal "
        "WHERE item LIKE 'fact:%' OR item LIKE 'record:%' GROUP BY item"
    ).fetchall()
    for one in last:
        if one["action"] != "hide" or datetime.fromisoformat(one["at"]).timestamp() < at:
            continue
        kind, _, ident = str(one["item"]).partition(":")
        if one["person_id"] == person and (kind == "record" or one["detail"] == KEPT):
            continue  # kept from the others, and theirs to hear
        column = "key" if kind == "fact" else "source_evidence_id"
        rows += conn.execute(f"{_FACT} WHERE {column} = ?", (ident,)).fetchall()
    return list(dict.fromkeys(Said(*row) for row in rows))


def _its_things_gone(conn: sqlite3.Connection, person: str, key: str) -> bool:
    """Whether a thing or a paper the message was made of is not this person's to see any more."""
    kind, _, rest = key.partition(":")
    if kind == "reminder":  # its recipients heard it, whoever's the thing is
        row = conn.execute(
            "SELECT r.recipients FROM reminder_firing f JOIN reminder r ON r.id = f.reminder_id WHERE f.id = ?",
            (rest.partition(":")[0],),
        ).fetchone()
        return row is not None and KEPT_OUT + person in json.loads(row["recipients"])
    effects = [
        one
        for row in conn.execute("SELECT effects FROM filing_notice WHERE outbound_key = ?", (key,))
        for one in json.loads(row["effects"])
    ]
    items = conn.execute(
        "SELECT i.*, f.evidence_id AS paper FROM filing_effect e JOIN filing f ON f.extraction_id = e.filing_id "
        "JOIN item i ON i.id = e.item_id WHERE e.id IN (SELECT value FROM json_each(?)) "
        "UNION SELECT i.*, f.evidence_id FROM payment_question q JOIN filing f ON f.extraction_id = q.filing_id "
        "JOIN item i ON i.id = q.item_id WHERE q.outbound_key = ?",
        (json.dumps(effects), key),
    ).fetchall()
    return any(not item_visible(conn, person, item) or not _open(conn, person, str(item["paper"])) for item in items)


def _open(conn: sqlite3.Connection, person: str, record: str) -> bool:
    row = conn.execute("SELECT space_id, state FROM evidence WHERE id = ?", (record,)).fetchone()
    return row is not None and row["state"] in READABLE and row["space_id"] in ("shared", f"personal:{person}")
