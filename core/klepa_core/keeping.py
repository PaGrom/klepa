"""#1104: the one record of what a person keeps from the others. `keeping` says who keeps which fact of theirs, since
when, whether they had it forgotten and when it was opened to the family; `keeping_said` each way it was said and where.
A source is written because the person asked, whatever else the memory made of it, and is never taken away. Every door
that gives something to the family asks here (`host/holds.py` has the rules for "the same")."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection, Mapping
from datetime import datetime, tzinfo
from typing import Any

from .gatekeeper.outbox import Outbox
from .locale import Locale
from .matters import moment
from .privacy import PrivacyJournal

# The versions of a fact that say where it was said: a message, or a record. A recording is a message. Of a fact a
# reading took from a paper only the messages, for nobody asked to keep that; `:all` once they had it forgotten. The id
# follows from the version, so that a database restored and migrated again has the same (#1120); and a
# keeping that lost its words has them again. A version number comes again after a restore: then it is another paper's.
_SAID = """
INSERT OR REPLACE INTO keeping_said(id, keeping_id, statement, quote, field_kind, field_value, repeat, evidence_id,
    page, chat_id, message_id, at)
SELECT CASE WHEN EXISTS (SELECT 1 FROM keeping_said o WHERE o.id = f.key || '-' || f.version
    AND o.evidence_id IS NOT f.source_evidence_id) THEN lower(hex(randomblob(8))) ELSE f.key || '-' || f.version END,
    k.id, f.statement, f.quote, f.field_kind, f.field_value, f.repeat,
    f.source_evidence_id, f.source_page, f.source_chat_id, f.source_message_id, f.created_at
FROM keeping k JOIN fact f ON f.key = k.fact_key AND f.space_id = 'personal:' || k.person_id
WHERE f.migrated_from IS NULL AND (:key IS NULL OR f.key = :key) AND (:all OR f.source_kind = 'message'
    OR EXISTS (SELECT 1 FROM evidence e WHERE e.id = f.source_evidence_id AND e.kind = 'voice')
    OR NOT EXISTS (SELECT 1 FROM extraction_fact n WHERE n.fact_key = f.key AND n.created = 1))
ORDER BY f.id"""


def keep(conn: sqlite3.Connection, person: str, key: str, now: float) -> int:
    """This person keeps this fact of theirs from the others, once more too: then it is open no longer. Where Core kept
    it by itself before they asked (#1034), it is kept too."""
    known = conn.execute("SELECT 1 FROM keeping WHERE person_id = ? AND fact_key = ?", (person, key)).fetchone()
    conn.execute(
        "INSERT INTO keeping(person_id, fact_key, since) VALUES (?, ?, ?) "
        "ON CONFLICT(person_id, fact_key) DO UPDATE SET until = NULL",
        (person, key, now),
    )
    row = conn.execute("SELECT id FROM keeping WHERE person_id = ? AND fact_key = ?", (person, key)).fetchone()
    if known is None:
        conn.execute(_SAID, {"key": key, "all": False})
    return int(row[0])


def said(
    conn: sqlite3.Connection, keeping: int, words: tuple[str, str, str | None, str | None, str | None], now: float, *,
    record: str | None = None, page: int | None = None, chat: int | None = None, message: int | None = None,
) -> None:  # fmt: skip
    """One more way it was said (statement, quote, field, value, repeat), and where; the same twice is one."""
    values = (keeping, *words, record, page, chat, message)
    same = " AND ".join(
        f"{name} IS ?" for name in ("keeping_id", "statement", "quote", "field_kind", "field_value", "repeat",
                                    "evidence_id", "page", "chat_id", "message_id")
    )  # fmt: skip
    if conn.execute(f"SELECT 1 FROM keeping_said WHERE {same}", values).fetchone() is None:
        conn.execute(
            "INSERT INTO keeping_said(id, keeping_id, statement, quote, field_kind, field_value, repeat, evidence_id, "
            "page, chat_id, message_id, at) VALUES (lower(hex(randomblob(8))), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (*values, now),
        )


def forgotten(conn: sqlite3.Connection, key: str, now: float) -> None:
    """Their own copy is forgotten: it stays kept from the others, wherever it was said, though they never asked to keep
    it: Core's caution did (#1034), or a reading took it. If it was opened, that is over: what the family still has is
    held by nobody, and what they had forgotten there too is not to come back."""
    row = conn.execute(
        "SELECT substr(space_id, 10) AS person FROM fact WHERE key = ? AND superseded_by IS NULL "
        "AND space_id LIKE 'personal:%'",
        (key,),
    ).fetchone()
    if row is None:
        return
    added = conn.execute(
        "INSERT OR IGNORE INTO keeping(person_id, fact_key, since) VALUES (?, ?, ?)", (row["person"], key, now)
    ).rowcount
    if added:
        conn.execute(_SAID, {"key": key, "all": True})
    conn.execute("UPDATE keeping SET forgotten_at = ?, until = NULL WHERE fact_key = ?", (now, key))


def back(conn: sqlite3.Connection, key: str) -> None:
    """The "forget" is taken back; what Core kept by itself is again only that."""
    by_core = "SELECT 1 FROM fact WHERE key = ? AND superseded_by IS NULL AND by_core = 1"
    if conn.execute(by_core, (key,)).fetchone() is not None:
        conn.execute("DELETE FROM keeping_said WHERE keeping_id IN (SELECT id FROM keeping WHERE fact_key = ?)", (key,))
        conn.execute("DELETE FROM keeping WHERE fact_key = ?", (key,))
    conn.execute("UPDATE keeping SET forgotten_at = NULL WHERE fact_key = ?", (key,))


def joined(conn: sqlite3.Connection, key: str, into: str) -> None:
    """Two facts are one now (#1123): it is kept as the first was, with each way that one was said."""
    for row in conn.execute("SELECT id, person_id FROM keeping WHERE fact_key = ?", (key,)).fetchall():
        there = conn.execute(
            "SELECT id FROM keeping WHERE person_id = ? AND fact_key = ?", (row["person_id"], into)
        ).fetchone()
        if there is None:
            conn.execute("UPDATE keeping SET fact_key = ? WHERE id = ?", (into, row["id"]))
            continue
        conn.execute("UPDATE keeping_said SET keeping_id = ? WHERE keeping_id = ?", (there["id"], row["id"]))
        conn.execute("UPDATE keeping SET until = NULL WHERE id = ?", (there["id"],))
        conn.execute("DELETE FROM keeping WHERE id = ?", (row["id"],))


def opened(conn: sqlite3.Connection, person: str, keys: Collection[str], now: float) -> None:
    """The family has it now, by their word: it holds nothing back any more."""
    conn.execute(
        "UPDATE keeping SET until = ? WHERE person_id = ? AND until IS NULL "
        "AND fact_key IN (SELECT value FROM json_each(?))",
        (now, person, json.dumps(list(keys))),
    )


FROM = "FROM keeping_said s JOIN keeping k ON k.id = s.keeping_id AND k.until IS NULL"  # what is still kept
WORDS = "s.statement, s.quote, s.field_kind, s.field_value, s.repeat"


def of(
    conn: sqlite3.Connection, person: str, records: Collection[str], message: tuple[int, int] | None = None
) -> list[sqlite3.Row]:
    """What this person keeps, forgotten too, out of these records and this message (its chat and its id): each way it
    was said there, in the order they said it."""
    chat, number = message or (None, None)
    return conn.execute(
        f"SELECT k.fact_key AS key, k.forgotten_at IS NOT NULL AS hidden, {WORDS} {FROM} WHERE k.person_id = ? "
        "AND s.statement IS NOT NULL "
        "AND (s.evidence_id IN (SELECT value FROM json_each(?)) OR (s.chat_id = ? AND s.message_id = ?)) "
        "ORDER BY k.id, s.rowid",
        (person, json.dumps(list(records)), chat, number),
    ).fetchall()


def by_others(conn: sqlite3.Connection, viewer: str | None, record: str) -> list[sqlite3.Row]:
    """What others than this reader keep to themselves out of this record, forgotten too: that tells nobody more."""
    return conn.execute(
        f"SELECT {WORDS} {FROM} WHERE s.evidence_id = ? AND s.statement IS NOT NULL "
        "AND k.person_id IS NOT ? ORDER BY k.id, s.rowid",
        (record, viewer),
    ).fetchall()


# ---- the signed journal (#1120) ----
_NEWS = """
WITH last AS (SELECT substr(item, 6) AS id, action, person_id, source, MAX(seq) FROM privacy_journal
    WHERE item LIKE 'keep:%' GROUP BY item),
now AS (SELECT s.id, k.person_id, k.until IS NULL AS kept, COALESCE(s.evidence_id,
    (SELECT e.id FROM last l JOIN evidence e ON e.id = l.source WHERE l.id = s.id AND e.chat_id = s.chat_id
        AND e.message_id = s.message_id AND e.space_id = 'shared'),
    (SELECT e.id FROM evidence e WHERE e.chat_id = s.chat_id AND e.message_id = s.message_id
        AND e.space_id = 'shared' ORDER BY e.channel = 'core', e.id LIMIT 1)
    ) AS source FROM keeping_said s JOIN keeping k ON k.id = s.keeping_id)
SELECT now.id, now.person_id, now.source, CASE WHEN now.kept THEN 'hide' ELSE 'unhide' END AS action
FROM now LEFT JOIN last ON last.id = now.id
WHERE now.source IS NOT NULL AND (now.kept != (COALESCE(last.action, '') = 'hide')
    OR (now.kept AND last.source IS NOT now.source))
UNION ALL SELECT last.id, last.person_id, last.source, 'unhide' FROM last
WHERE last.action = 'hide' AND last.id NOT IN (SELECT id FROM keeping_said)"""


def journalled(conn: sqlite3.Connection, journal: PrivacyJournal | None) -> None:
    """The journal says of which paper something is kept, and never what: a restore to a snapshot from before it would
    tell the letter to all. What it does not say yet is written, in the caller's transaction; at each start too, for a
    migration has no key to sign with."""
    if journal is None:
        return
    for row in conn.execute(_NEWS).fetchall():
        person = str(row["person_id"])
        journal.record(row["action"], f"keep:{row['id']}", f"personal:{person}", person, row["source"])


def after_restore(conn: sqlite3.Connection, entry: dict[str, Any], record: str | None, at: float) -> str:
    """One such entry on the restored database. Where the snapshot is from before, it is a keeping without words."""
    ident = str(entry["item"]).partition(":")[2]
    row = conn.execute(
        "SELECT s.keeping_id, k.fact_key FROM keeping_said s JOIN keeping k ON k.id = s.keeping_id WHERE s.id = ?",
        (ident,),
    ).fetchone()
    hide = entry["action"] == "hide"
    if row is not None and hide and record is not None:  # merged since: it is of that paper now
        conn.execute(
            "UPDATE keeping_said SET evidence_id = ? WHERE id = ? AND evidence_id IS NOT NULL", (record, ident)
        )
    if row is not None and (hide or row["fact_key"] is not None):
        conn.execute("UPDATE keeping SET until = ? WHERE id = ?", (None if hide else at, row["keeping_id"]))
    elif row is not None:
        conn.execute("DELETE FROM keeping_said WHERE id = ?", (ident,))
        conn.execute("DELETE FROM keeping WHERE id = ?", (row["keeping_id"],))
    elif hide and record is not None:
        kept = conn.execute("INSERT INTO keeping(person_id, since) VALUES (?, ?)", (entry["person_id"], at)).lastrowid
        conn.execute(
            "INSERT INTO keeping_said(id, keeping_id, evidence_id, at) VALUES (?, ?, ?, ?)", (ident, kept, record, at)
        )
    else:
        return "unmatched"
    return "applied"


def wordless(conn: sqlite3.Connection, records: Collection[str], *, but: str | None = None) -> bool:
    """Whether something is kept of these records and a restore lost what it was."""
    return (
        conn.execute(
            f"SELECT 1 {FROM} WHERE s.statement IS NULL AND s.evidence_id IN (SELECT value FROM json_each(?)) "
            "AND k.person_id IS NOT ? LIMIT 1",
            (json.dumps(list(records)), but),
        ).fetchone()
        is not None
    )


def _lost(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT s.id, s.keeping_id, s.evidence_id, k.person_id, COALESCE(e.label, e.original_name) AS name, "
        "e.kind, e.received_at "
        f"{FROM} JOIN evidence e ON e.id = s.evidence_id WHERE s.statement IS NULL ORDER BY s.at, s.id"
    ).fetchall()


def lost_of(conn: sqlite3.Connection, person: str, records: Collection[str]) -> list[sqlite3.Row]:
    return [row for row in _lost(conn) if row["person_id"] == person and row["evidence_id"] in records]


def open_lost(conn: sqlite3.Connection, person: str, records: Collection[str]) -> bool:
    """Its keeper lets the others hear these papers again."""
    its = lost_of(conn, person, records)
    for row in its:
        conn.execute("DELETE FROM keeping_said WHERE id = ?", (row["id"],))
        conn.execute("DELETE FROM keeping WHERE id = ?", (row["keeping_id"],))
    return bool(its)


def tell_lost(conn: sqlite3.Connection, outbox: Outbox, chats: Mapping[str, int], locale: Locale, zone: tzinfo) -> None:
    """At each start, and the outbox sends one key once: once after each restore."""
    epoch = conn.execute("SELECT COALESCE(MAX(epoch), 0) FROM restore").fetchone()[0]
    lost: dict[str, list[str]] = {}
    for row in _lost(conn):
        at = moment(row["received_at"])
        day = "" if at is None else datetime.fromtimestamp(at, zone).strftime(" %d.%m.%Y")
        kind = row["kind"] if row["kind"] in ("photo", "voice", "video") else "file"
        name = " ".join(str(row["name"] or "").split()) or f"{locale.text(f'label_{kind}')}{day}"
        lost.setdefault(str(row["person_id"]), []).append(name)
    for person, names in lost.items():
        if person in chats:
            text = locale.text("kept_lost").format(papers=", ".join(dict.fromkeys(names)))
            outbox.enqueue_text(f"kept_lost:{epoch}:{person}", chats[person], text)
