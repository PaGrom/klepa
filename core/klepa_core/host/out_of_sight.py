"""#1039: a person keeps something of a family record to themselves, and the family's memory has it already. It leaves
that memory at once, without a question, and "Put it back" stands under Klepa's answer. What another member gave stays
the family's: they know it, and count on Klepa to know it too."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..knowledge import Said, _same_day, _value_key, normalize
from ..still_says import says_all, tells
from . import one_space
from .tools import NAMED_BY_A_WORD, Caller, ToolBox, ToolRefused, _own_message, names

HID = "hid"  # in `one_space.WAS`: the family's facts this call has hidden, by their keys
TYPED = "typed"  # there too: the fact was in the person's own words
GONE = (
    ". It was in the family's memory too ({said}) and is out of the family's memory now: ask nothing about that. Core "
    "puts the button “{button}” under your answer, so do not offer it. If they press or say it: forget with undo, item "
    "{items}, then write it again wherever you took it out"
)
REST = (
    ". If that says anything besides what they keep, the rest is still the family's: remember it from the record at "
    "once, without private, its statement and its quote free of what they keep to themselves"
)
GIVEN = (
    "kept in this person's own memory too, but {who} gave the family this, so it stays the family's: say in the line "
    "who gave it and that it stays the family's, never that they alone know it, and ask nothing about it"
)
BACK = (
    "the family's memory has it again{own}. Write it again wherever you took it out when they kept it to themselves "
    "(plan with text, matter with title or notes), and say in the line that the family knows it again"
)
NEWER = (
    "another value is current now, so it is not put back: recall gives the family's value, tell them that one, and "
    "that theirs stays theirs alone"
)


@dataclass
class Found:
    """What the family has already of a fact somebody keeps to themselves."""

    told: list[tuple[str, Said]] = field(default_factory=list)  # its facts that tell it, all from the person's records
    givers: list[str] = field(default_factory=list)  # the other members who gave it
    typed: sqlite3.Row | None = None  # its fact in the person's own words: that one stays, and is named


def look(
    box: ToolBox, caller: Caller, record: str, said: Said, about: str | None, shared: Sequence[tuple[str, Said]]
) -> Found:
    others = set(box.members.values()) - {caller.person_id}
    found = Found([(key, one) for key, one in shared if _tells(one, said)])
    gave = _senders(box, record)
    while row := _elsewhere(box, said, about, [key for key, _ in found.told]):
        if row["source_kind"] != "record":
            gave |= _said_it(box, [str(row["key"])])
            found.typed = row
            break
        gave |= _senders(box, str(row["source_evidence_id"]))
        its = Said(*(row[one] for one in ("statement", "quote", "field_kind", "field_value", "repeat")))
        found.told.append((str(row["key"]), its))
    keys = [key for key, _ in found.told]
    found.givers = sorted(others & (gave | _said_it(box, keys) | _read_from(box, keys)))
    if found.givers or found.typed is not None:
        found.told = []  # the family goes on knowing it: nothing is hidden
    return found


def _elsewhere(box: ToolBox, said: Said, about: str | None, but: Sequence[str]) -> sqlite3.Row | None:
    """The same in the family's memory from another source: of the same thing and value, or in the same words."""
    words = Said(said.statement, said.quote)
    return one_space.family_has(box, said, about, but) or one_space.family_has(box, words, about, but)


def _tells(one: Said, said: Said) -> bool:
    """Whether a family's fact of the record tells what is kept. Not by its quote alone: one sentence of a letter gives
    the day and the room, and to keep the room is no word on the day."""
    if normalize(one.statement) == normalize(said.statement) or tells(f"{one.statement}\n{one.value or ''}", said):
        return True
    same = one.value is not None and said.value is not None and (
        _value_key(one.value, one.kind) == _value_key(said.value, said.kind)
        or _same_day(one.value, said.value, one.repeat or said.repeat)
    )  # fmt: skip
    return same and said.told_by(one, at_a_guess=False)


def _read_from(box: ToolBox, keys: Sequence[str]) -> set[str]:
    """Whose records a reading found these facts in too: one known already keeps its first record alone."""
    records = box.conn.execute(
        "SELECT DISTINCT x.evidence_id FROM extraction_fact n JOIN extraction x ON x.id = n.extraction_id "
        "WHERE n.fact_key IN (SELECT value FROM json_each(?))",
        (json.dumps(list(keys)),),
    ).fetchall()
    return {person for row in records for person in _senders(box, str(row[0]))}


def _senders(box: ToolBox, record: str) -> set[str]:
    rows = box.conn.execute(
        "SELECT authenticated_subject FROM evidence WHERE id = ? "
        "UNION SELECT authenticated_subject FROM arrival WHERE evidence_id = ?",
        (record, record),
    )
    return {str(row[0]) for row in rows}


def _said_it(box: ToolBox, keys: Sequence[str]) -> set[str]:
    """Who told these facts in their own words. One said again leaves no trace on the fact: the answers of the calls
    tell it, for as long as they are kept."""
    marks = json.dumps([f"fact:{key}" for key in keys])
    said = box.conn.execute(
        "SELECT DISTINCT m.sender_id FROM host_tool_effect e JOIN host_message m ON m.id = e.host_message_id "
        "WHERE e.tool = 'remember' AND json_extract(e.result, '$.fact') IN (SELECT value FROM json_each(?)) "
        f"AND json_extract(e.result, '$.{one_space.WAS}.{TYPED}')",
        (marks,),
    )
    wrote = box.conn.execute(
        "SELECT DISTINCT created_by FROM fact WHERE source_kind = 'message' "
        "AND 'fact:' || key IN (SELECT value FROM json_each(?))",
        (marks,),
    )
    return {box.members.get(int(row[0]), "") for row in said} | {str(row[0]) for row in wrote}


def may_go(box: ToolBox, caller: Caller, said: Said) -> bool:
    """The owner's rule for what leaves a list (2026-12-04, 2026-12-22): one thing a message, and further ones only when
    the person's own message names them, so no letter empties the family's memory."""
    before = [answer for _, answer in one_space._effects(box, caller, "remember")]
    if not any(answer.get(one_space.WAS, {}).get(HID) for answer in before) and not box._removed(caller.run_id):
        return True
    try:
        words = _own_message(box, caller, {}).text
    except ToolRefused:
        return False
    if box.knowledge is None:
        return False
    listed = [str(row["statement"]) for row in box.knowledge._current(["shared"])]
    return any(
        sum(bool(names(word, one)) for one in listed) <= NAMED_BY_A_WORD for word in names(words, said.statement)
    )


def gone(box: ToolBox, told: Sequence[tuple[str, Said]], said: Said) -> str:
    """What the answer says of the family's facts that were hidden."""
    line = GONE.format(
        said=", ".join(f"“{one.statement}”" for _, one in told), button=box.put_back,
        items=", then ".join(f"fact:{key}" for key, _ in told),
    )  # fmt: skip
    its = " ".join((said.statement, said.quote, said.value or ""))
    return line if all(says_all(one.statement, its) for _, one in told) else line + REST


def given(box: ToolBox, givers: Sequence[str]) -> str:
    return GIVEN.format(who=" and ".join(box.names.get(one, one) for one in givers))


def button(box: ToolBox, caller: Caller, answer: Mapping[str, Any]) -> None:
    """Under the answer of this run, also of one that is given what another run of the message did."""
    if box.answers is not None and caller.message_id is not None and answer.get(one_space.WAS, {}).get(HID):
        box.answers.offer_own(caller.chat_id, caller.message_id, box.put_back, caller.run_id)


def hidden_now(box: ToolBox, caller: Caller, item: str) -> bool:
    """This message has hidden it already."""
    answers = [answer for _, answer in one_space._effects(box, caller, "remember")]
    return any(item.removeprefix("fact:") in answer.get(one_space.WAS, {}).get(HID, ()) for answer in answers)


def own_copies(box: ToolBox, caller: Caller, item: str) -> list[str]:
    """The person's own facts of that record that say no more than this one of the family's: with it back, a second copy
    would be called a secret. One an item stands on stays."""
    key = item.removeprefix("fact:")
    row: sqlite3.Row | None = box.conn.execute(
        "SELECT * FROM fact WHERE key = ? AND space_id = 'shared' AND superseded_by IS NULL", (key,)
    ).fetchone()
    if box.knowledge is None or row is None or box.knowledge.keeper(item) != caller.person_id:
        return []
    its = Said(*(row[one] for one in ("statement", "quote", "field_kind", "field_value", "repeat")))
    text = " ".join((its.statement, its.quote, its.value or ""))
    return [
        own for own, one in box.knowledge.said_of(str(row["source_evidence_id"]), f"personal:{caller.person_id}")
        if _tells(its, one) and says_all(one.statement, text)
        and box.conn.execute("SELECT 1 FROM item WHERE fact_key = ?", (own,)).fetchone() is None
    ]  # fmt: skip
