"""#1169: "add it to our family list" makes the item the family's, as `item_visible` has it: one of a shared thing. A
loose item is seen by whoever made it alone, and Klepa said "added to the family list" of those.

The model judges what the person means (`for_everyone` of `plan`), and their own words of this very message must say it:
what is private is never shared by a guess. Else the item stays theirs, and the answer says so."""

from __future__ import annotations

import sqlite3
from typing import Any

from .. import matters
from ..called import chooses_family, is_plain_list, says_family
from ..db import transaction
from . import one_space
from .tools import Caller, ToolBox

FLAG = "for_everyone"
OTHERS = 8  # of the family's things named beside a list made now
_ASK = (
    "say so, and ask with offer_answers (For both of us / Only me) whether the family is to see it. Once they press "
    "the first: plan with its id and for_everyone"
)
UNSAID = f". This message of theirs does not say plainly that it is for the family, so only they see it: {_ASK}"
PRIVATE = f". It is private, so it did not go on the family's list: {_ASK}"
NOT_YOURS = ". Somebody else made it, so it did not go on the family's list: that is theirs to say. Tell them so"
KEPT = (PRIVATE, NOT_YOURS)
SPOKEN = (
    ". Only they see it. If this message asks to have it on the family's list or for both, call plan again now, with "
    "its id and for_everyone"
)
THERE = (
    " But only they see it, and they want it for the family: call plan now with its id, for_everyone and what else "
    "they asked to change"
)
MADE = (
    ". The family had no list of a plain name, so this one was made: if they meant one of family_things, plan with its "
    "id and that matter"
)


def said_so(box: ToolBox, caller: Caller) -> bool:
    """Whether the person's own words say it is the family's: typed or spoken in this message, or on the button they
    pressed."""
    return in_words(box, caller) or pressed(box, caller)


def in_words(box: ToolBox, caller: Caller) -> bool:
    """The same in full: a button "Both" may answer another question, so no order is made of it."""
    sender = _sender(box, caller)
    if box.messages is None or sender is None or caller.message_id is None:
        return False
    said = (
        box.messages.text(caller.chat_id, caller.message_id, sender, strict=True),
        box.messages.chosen(caller.chat_id, caller.message_id, sender),
    )
    return any(text is not None and says_family(text) for text in said)


def pressed(box: ToolBox, caller: Caller) -> bool:
    """Whether they pressed a button that says it: such a message says nothing else."""
    sender = _sender(box, caller)
    if box.messages is None or sender is None or caller.message_id is None:
        return False
    text = box.messages.chosen(caller.chat_id, caller.message_id, sender)
    return text is not None and chooses_family(text)


def _sender(box: ToolBox, caller: Caller) -> int | None:
    if caller.background:
        return None
    return next((tid for tid, person in box.members.items() if person == caller.person_id), None)


def right_now(params: dict[str, Any]) -> bool:
    """One message at once: it is in no list."""
    reminds = params.get("remind") or []
    return params.get("time") == "now" or bool(reminds and all(one.get("time") == "now" for one in reminds))


def stays(box: ToolBox, caller: Caller, item: sqlite3.Row) -> str | None:
    """Why an item that is there is not moved to the family's list by a word in the message, which may be about another
    thing of it: it is private and no button was pressed for it, or somebody else made it and not all see it yet."""
    if item["created_by"] != caller.person_id:
        seeing = {caller.person_id, *one_space.others_reading(box, caller, item)}
        return None if item["space_id"] == "shared" and seeing >= set(box.members.values()) else NOT_YOURS
    return PRIVATE if item["space_id"] != "shared" and not pressed(box, caller) else None


def the_list(box: ToolBox, caller: Caller) -> tuple[int, bool]:
    """The family's list, the oldest open one there is, and whether it was made now."""
    for row in _things(box.conn, "id"):
        if is_plain_list(str(row["title"])):
            return int(row["id"]), False
    with transaction(box.conn):
        made = matters.new_matter(
            box.conn, space_id="shared", title=box.family_list, notes="", created_by=caller.person_id, now=box.clock()
        )
    return made, True


def named(box: ToolBox, answer: dict[str, Any], thing: int, made: bool) -> dict[str, Any]:
    """The answer with the name of the list it went to, and of what else it could have been when that list is new."""
    if answer.get("matter") != f"m{thing}":
        return answer
    title = box.conn.execute("SELECT title FROM matter WHERE id = ?", (thing,)).fetchone()[0]
    answer = answer | {"list": title}
    others = [row for row in _things(box.conn, "updated_at DESC, id") if row["id"] != thing][:OTHERS] if made else []
    if not others:
        return answer
    return answer | {
        "family_things": [{"id": f"m{row['id']}", "title": row["title"]} for row in others],
        "say": f"{answer.get('say', '')}{MADE}",
    }


def _things(conn: sqlite3.Connection, order: str) -> list[sqlite3.Row]:
    return conn.execute(
        f"SELECT id, title FROM matter WHERE space_id = 'shared' AND state = 'open' ORDER BY {order}"
    ).fetchall()


def drop_if_empty(conn: sqlite3.Connection, matter: int) -> None:
    """The call the list was made for put nothing there."""
    conn.execute(
        "DELETE FROM matter WHERE id = ? AND NOT EXISTS (SELECT 1 FROM item WHERE matter_id = matter.id) "
        "AND NOT EXISTS (SELECT 1 FROM matter_record WHERE matter_id = matter.id)",
        (matter,),
    )
