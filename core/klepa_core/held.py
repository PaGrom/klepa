"""#1039: a fact of the family's that may tell what somebody keeps to themselves is held back from the others while that
person is asked. What the others have read cannot be taken back; a day without a fact can. The fact itself stays as it
is: the answers of the calls (`host_tool_effect`) say what is held, for whom and since when, so it ends by itself."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection, Mapping, Sequence
from typing import Any

WAS = "_was"  # in a stored answer: what Core keeps of a call for itself
HELD = "held"  # there, by `remember`: {"for": who is asked, "at": when, "keys": the facts}
FREED = "freed"  # there: {"at": when, "keys": the facts the others have again}
SECONDS = 24 * 3600  # they were asked and did not answer: then it is as it was


def back(conn: sqlite3.Connection, now: float, *, keeper: str | None = None) -> dict[str, set[str]]:
    """The facts held now, each with those it is held for; `keeper`: for this person alone."""
    held: dict[str, set[str]] = {}
    for key, person in conn.execute(
        f"""WITH answer AS (SELECT json_extract(result, '$.{WAS}') AS was FROM host_tool_effect
                            WHERE done_at > :since AND result LIKE '%"{WAS}"%')
        SELECT k.value, json_extract(a.was, '$.{HELD}.for') FROM answer a, json_each(a.was, '$.{HELD}.keys') k
        JOIN fact ON fact.key = k.value AND fact.superseded_by IS NULL
            AND fact.created_at <= json_extract(a.was, '$.{HELD}.at')  -- what came later was not asked about
        WHERE json_extract(a.was, '$.{HELD}.at') > :since AND NOT EXISTS (
            SELECT 1 FROM answer b, json_each(b.was, '$.{FREED}.keys') f
            WHERE f.value = k.value AND json_extract(b.was, '$.{FREED}.at') >= json_extract(a.was, '$.{HELD}.at'))""",
        {"since": now - SECONDS},
    ):
        if keeper in (None, person):
            held.setdefault(str(key), set()).add(str(person))
    return held


def hidden_from(conn: sqlite3.Connection, now: float, spaces: Sequence[str]) -> str:
    """The facts nobody who reads these spaces is told now, as a JSON list for `json_each`."""
    return json.dumps([
        key for key, people in back(conn, now).items() if any(f"personal:{person}" not in spaces for person in people)
    ])  # fmt: skip


def hold(person: str, now: float, keys: Collection[str]) -> Mapping[str, Any]:
    return {HELD: {"for": person, "at": now, "keys": list(keys)}} if keys else {}


def free(now: float, keys: Collection[str]) -> Mapping[str, Any]:
    return {FREED: {"at": now, "keys": list(keys)}} if keys else {}
