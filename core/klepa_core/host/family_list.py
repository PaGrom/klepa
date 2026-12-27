"""#1169: "add it to our family list" makes the item the family's, as `item_visible` has it: one of a shared thing. A
loose item is seen by whoever made it alone, and Klepa said "added to the family list" of those.

The model judges what the person means (`for_everyone` of `plan`), and their own words must say it: what is private is
never shared by a guess. Else the item stays theirs, and the answer says so."""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from .. import matters
from ..called import is_plain_list, says_family
from ..db import transaction
from .tools import Caller, ToolBox

FLAG = "for_everyone"
BACK, BACK_SECONDS = 3, 3600.0  # how far back a wish may stand that nothing was made of yet
_AGAIN = "call plan again now, with its id and for_everyone"
UNSAID = (
    ". Their words do not say plainly that it is for the whole family, so only they see it: say so, and ask with "
    "offer_answers (For both of us / Only me). On the first: plan with its id and for_everyone"
)
SPOKEN = f". They spoke of the family or its list, but only they see this: if they want it there, {_AGAIN}; else say so"
THERE = f" But only they see it, and they want it for the family: {_AGAIN}"


def said_so(box: ToolBox, caller: Caller, back: bool = True) -> bool:
    """Whether the person's own words of this turn say it is the family's: typed, spoken, or on the button they pressed.
    `back`: or those of a message just before, of which nothing was made yet ("on our list", "for when?", "Friday")."""
    sender = next((tid for tid, person in box.members.items() if person == caller.person_id), None)
    if box.messages is None or sender is None or caller.message_id is None or caller.background:
        return False
    rows = box.conn.execute(
        "SELECT id, message_id, created_at FROM host_message WHERE chat_id = ? AND sender_id = ? AND joined_to IS NULL "
        "AND id <= (SELECT id FROM host_message WHERE chat_id = ? AND message_id = ?) ORDER BY id DESC LIMIT ?",
        (caller.chat_id, sender, caller.chat_id, caller.message_id, BACK if back else 1),
    ).fetchall()
    for nth, row in enumerate(rows):
        if nth and (rows[0]["created_at"] - row["created_at"] > BACK_SECONDS or _made(box, int(row["id"]))):
            return False
        words = (
            box.messages.text(caller.chat_id, int(row["message_id"]), sender, strict=True),
            box.messages.chosen(caller.chat_id, int(row["message_id"]), sender),
        )
        if any(text is not None and says_family(text) for text in words):
            return True
    return False


def _made(box: ToolBox, message: int) -> bool:
    """Whether an item was made or changed for that message: its wish is done, and is no word for a later one."""
    return bool(
        box.conn.execute(
            "SELECT 1 FROM host_tool_effect WHERE host_message_id = ? AND tool = 'plan' "
            "AND json_extract(result, '$.status') IN ('planned', 'changed')",
            (message,),
        ).fetchone()
    )


def _right_now(params: dict[str, Any]) -> bool:
    """One message at once: it is in no list."""
    reminds = params.get("remind") or []
    return params.get("time") == "now" or bool(reminds and all(one.get("time") == "now" for one in reminds))


def wanted(box: ToolBox, params: dict[str, Any]) -> bool:
    """Whether the call leaves it to Core which thing of the family's it goes to. One that is in a family thing stays
    there, and a thing the call names is the one."""
    if params.get("private") or params.get("matter") is not None or _right_now(params):
        return False
    if "id" not in params:
        return True
    if not re.fullmatch(r"i\d+", str(params["id"])):
        return False
    row = box.conn.execute(
        "SELECT i.*, m.space_id AS its FROM item i LEFT JOIN matter m ON m.id = i.matter_id WHERE i.id = ?",
        (int(str(params["id"])[1:]),),
    ).fetchone()
    return row is not None and row["its"] != "shared" and not matters.household_bill(row)


def the_list(box: ToolBox, caller: Caller) -> tuple[int, bool]:
    """The family's list, the oldest open one there is, and whether it was made now."""
    for row in box.conn.execute(
        "SELECT id, title FROM matter WHERE space_id = 'shared' AND state = 'open' ORDER BY id"
    ):
        if is_plain_list(str(row["title"])):
            return int(row["id"]), False
    with transaction(box.conn):
        made = matters.new_matter(
            box.conn, space_id="shared", title=box.family_list, notes="", created_by=caller.person_id, now=box.clock()
        )
    return made, True


def drop_if_empty(conn: sqlite3.Connection, matter: int) -> None:
    """The call the list was made for put nothing there."""
    conn.execute(
        "DELETE FROM matter WHERE id = ? AND NOT EXISTS (SELECT 1 FROM item WHERE matter_id = matter.id) "
        "AND NOT EXISTS (SELECT 1 FROM matter_record WHERE matter_id = matter.id)",
        (matter,),
    )
