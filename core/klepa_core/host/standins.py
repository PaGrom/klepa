"""#494: each member's stand-in index `k` (`member<k>`, `Surname<k>`, `user<k>`, and the agent `m<k>`).

The index is stored once in core.db and never renumbered or reused: OpenClaw keeps memory and learned skills written
with stand-ins, so an index that moved to another person would hand them someone else's memory. The first assignment
follows Telegram id order, as the masks numbered members before, unless agents' folders are already on disk (a
core.db from before the table, restored beside them: an order could hand a member someone else's agent); every later
one is greater than any index ever
assigned and than any `m<k>` folder on disk (an agent's state may outlive its row, as after a restore). A member who
leaves keeps their index retired, and gets it back if they return.

Every last name and username a member was read with is kept too: text stored under an old one still masks and
unmasks.
"""

from __future__ import annotations

import re
import sqlite3
import time
from collections.abc import Iterable, Sequence
from pathlib import Path

from ..config import Member
from ..db import transaction

AGENT = re.compile(r"m([1-9][0-9]*)")
WORKSPACE = re.compile(r"workspace-m([1-9][0-9]*)")


def agent_id(k: int) -> str:
    """The OpenClaw agent of the member with index k: opaque, never a name."""
    return f"m{k}"


def taken_on_disk(*roots: Path) -> set[int]:
    """Every index an agent's folder or workspace under these roots still names."""
    found: set[int] = set()
    for root in roots:
        for pattern, folder in ((AGENT, root / "agents"), (WORKSPACE, root)):
            try:
                names = [entry.name for entry in folder.iterdir() if entry.is_dir()]
            except OSError:
                continue
            found |= {int(m[1]) for name in names if (m := pattern.fullmatch(name))}
    return found


def stored(path: Path) -> dict[str, int]:
    """The indexes Core stored, read without writing: for install and a hold, which build the gateway's table before
    Core runs. None when there is no database or no table yet; Core assigns them at its start."""
    if not path.exists():
        return {}
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return {str(row[0]): int(row[1]) for row in conn.execute("SELECT person_id, k FROM member_mask")}
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):  # a database from before the table
            return {}
        raise  # locked or broken: not "no indexes yet"
    finally:
        conn.close()


def assign(conn: sqlite3.Connection, members: Sequence[Member], *, taken: Iterable[int] = ()) -> dict[str, int]:
    """Each current member's index, assigning the missing ones (a returning member's retirement ends)."""
    with transaction(conn):
        rows = {row[0]: int(row[1]) for row in conn.execute("SELECT person_id, k FROM member_mask")}
        now = time.time()
        taken = set(taken)
        if not rows and not taken:  # the first assignment: as the masks numbered members before
            for k, member in enumerate(sorted(members, key=lambda m: m.telegram_id), start=1):
                conn.execute(
                    "INSERT INTO member_mask(person_id, k, assigned_at) VALUES (?, ?, ?)", (member.person_id, k, now)
                )
                rows[member.person_id] = k
        top = max([*rows.values(), *taken], default=0)
        for member in sorted(members, key=lambda m: m.telegram_id):
            if member.person_id in rows:
                continue
            top += 1
            conn.execute(
                "INSERT INTO member_mask(person_id, k, assigned_at) VALUES (?, ?, ?)", (member.person_id, top, now)
            )
            rows[member.person_id] = top
        current = [m.person_id for m in members]
        conn.executemany(
            "UPDATE member_mask SET retired_at = NULL WHERE person_id = ? AND retired_at IS NOT NULL",
            [(person,) for person in current],
        )
    return {person: rows[person] for person in current}


def gone(conn: sqlite3.Connection, members: Sequence[Member], *, taken: Iterable[int] = ()) -> list[tuple[Member, int]]:
    """Everyone core.db knows who is no member now, with their index (#703): old texts name them still. One who left
    before the indexes were stored gets one here."""
    current = {member.person_id for member in members}
    people = [
        Member(str(row[0]), int(row[1]), str(row[2]), str(row[3]))
        for row in conn.execute("SELECT person_id, telegram_id, name, role FROM member ORDER BY telegram_id")
        if row[0] not in current
    ]
    known = {str(row[0]): int(row[1]) for row in conn.execute("SELECT person_id, k FROM member_mask")}
    new = [person for person in people if person.person_id not in known]
    if new:
        known |= assign(conn, new, taken=taken)
    return [(person, known[person.person_id]) for person in people]


def retire(conn: sqlite3.Connection, person_id: str, now: float) -> None:
    with transaction(conn):
        conn.execute(
            "UPDATE member_mask SET retired_at = ? WHERE person_id = ? AND retired_at IS NULL", (now, person_id)
        )


def see(conn: sqlite3.Connection, person_id: str, last_name: str, username: str, now: float) -> None:
    """Remember the forms a member was read with now; an empty one is none."""
    with transaction(conn):
        for kind, form in (("last_name", last_name.strip()), ("username", username.strip())):
            if form:
                conn.execute(
                    "INSERT INTO member_mask_form(person_id, kind, form, seen_at) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT (person_id, kind, form) DO UPDATE SET seen_at = excluded.seen_at",
                    (person_id, kind, form, now),
                )


def forms(conn: sqlite3.Connection) -> dict[str, dict[str, list[str]]]:
    """Every form each member was read with, newest first."""
    found: dict[str, dict[str, list[str]]] = {}
    for person, kind, form in conn.execute(
        "SELECT person_id, kind, form FROM member_mask_form ORDER BY seen_at DESC, form"
    ):
        found.setdefault(person, {"last_name": [], "username": []})[kind].append(form)
    return found
