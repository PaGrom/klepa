"""A paper Klepa kept out of a person's mail (#986): a record of the channel `mail`, which is theirs until they said
whose it is. While it waits for that nothing is built on it: no facts, no filing, no copy, no merging; so it can still
go to the family's space as if it had come there."""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime

from . import merge

KINDS = ("bill", "receipt", "ticket", "contract", "certificate", "other")
SENT = "('telegram', 'mail')"  # the channels of what people gave Klepa themselves: not the old Klepa's, not Core's own
_WAITING = "EXISTS (SELECT 1 FROM mail_paper w WHERE w.evidence_id = {record} AND w.settled_at IS NULL)"


@dataclass(frozen=True)
class Paper:
    """What the mail said of it."""

    sender: str | None  # whom the mail service vouches for (modules/sender.py)
    shown: str  # the name and address written there: a stranger's words, as the subject is
    subject: str
    kind: str  # one of KINDS, as the model took it


def key_of(person: str, space: str, message_id: str, number: int, sha256: str) -> str:
    digest = hashlib.sha256()
    for part in (person, space, message_id, str(number), sha256):
        raw = part.encode("utf-8", "surrogatepass")
        digest.update(len(raw).to_bytes(8, "big") + raw)
    return f"mail:{digest.hexdigest()}"


def waiting(record: str) -> str:
    """In SQL: the record of that column waits."""
    return _WAITING.format(record=record)


def waits(conn: sqlite3.Connection, evidence_id: str) -> bool:
    return bool(conn.execute(f"SELECT {waiting('?')}", (evidence_id,)).fetchone()[0])


# the record, and what it was cut out of or made from
_MAIL = (
    "WITH RECURSIVE of(id) AS (SELECT ? UNION SELECT s.value FROM of JOIN evidence e ON e.id = of.id, "
    "json_each(e.derived_from) s) "
    "SELECT e.id FROM of JOIN evidence e ON e.id = of.id WHERE e.channel = 'mail'"
)


def of_a_mail(conn: sqlite3.Connection, record: str | None) -> bool:
    """Its words are a stranger's: it came out of a mail, or was cut or made from what did, and nobody sent it here."""
    return conn.execute(f"{_MAIL} LIMIT 1", (record,)).fetchone() is not None


def told_of_a_mail(conn: sqlite3.Connection, run_id: str) -> bool:
    """The run was given what such a record says. Its session keeps nothing of that (`tools.Outside`): to guard this run
    is enough."""
    given = conn.execute(
        "SELECT DISTINCT item FROM disclosure_log WHERE run_id = ? AND kind = 'record' "
        "AND tool IN ('get', 'view_page')",
        (run_id,),
    ).fetchall()
    return any(of_a_mail(conn, str(row["item"])) for row in given)


def unconfirmed(conn: sqlite3.Connection, record: str | None) -> bool:
    """It is of a mail, and its person never pressed a button for it as a bill, or for anything of its sender's."""
    return any(
        conn.execute(
            "SELECT 1 FROM mail_paper p WHERE p.evidence_id = ? AND (p.accepted_at IS NOT NULL "
            "OR EXISTS (SELECT 1 FROM mail_answer a WHERE a.person_id = p.person_id AND a.sender = p.sender) "
            "OR EXISTS (SELECT 1 FROM mail_payee y WHERE y.person_id = p.person_id AND y.sender = p.sender))",
            (row["id"],),
        ).fetchone()
        is None
        for row in conn.execute(_MAIL, (record,)).fetchall()
    )


def settle(conn: sqlite3.Connection, evidence_id: str, space_id: str, now: float) -> bool:
    """It is this space's from now on, and came now: what is found in it is new to them, however long they thought. In
    the caller's transaction; False when it was settled before."""
    changed = conn.execute(
        "UPDATE mail_paper SET settled_at = ? WHERE evidence_id = ? AND settled_at IS NULL", (now, evidence_id)
    ).rowcount
    if changed:
        came = datetime.fromtimestamp(now, UTC).isoformat(timespec="milliseconds")
        conn.execute("UPDATE evidence SET space_id = ?, received_at = ? WHERE id = ?", (space_id, came, evidence_id))
    return bool(changed)


def already(conn: sqlite3.Connection, person: str, sha256: str) -> sqlite3.Row | None:
    """The record this person has with these bytes: their own that waits, then the family's, then their own. One that
    only another member has is not told of."""
    row: sqlite3.Row | None = conn.execute(
        f"SELECT * FROM evidence e WHERE channel IN {merge.IN_ORIGINALS} AND sha256 = ? "
        f"AND space_id IN ('shared', ?) AND state IN ({', '.join('?' * len(merge.LIVE))}) "
        f"ORDER BY {waiting('e.id')} DESC, space_id = 'shared' DESC, received_at LIMIT 1",
        (sha256, f"personal:{person}", *merge.LIVE),
    ).fetchone()
    return row
