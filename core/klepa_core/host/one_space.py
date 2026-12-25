"""#1009: one thing said in one message has one space, and the fact's space decides. The model writes the same words
into the memory and into a matter in one step, before it can read either answer; so the call that comes second sees to
it that a fact kept for one person alone does not stand where the family reads it, and that what Klepa is told to say
of it is true.

What the message wrote is read from the stored answers of its calls (`host_tool_effect`), whatever run made them. A key
of Core's own in them (`WAS`) holds what the way back needs; `ToolBox.call` takes it off every answer."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from .. import matters
from ..db import transaction
from ..knowledge import Said, normalize
from ..still_says import gives_away, named
from .tools import Caller, ToolBox, ToolRefused

WAS = "_was"
ALONE = "only the person who writes to you"  # as `matter_tools` says it
REFUSED = (
    "not written: {thing} is the whole family's to read, and {words} would tell there what is kept for this person "
    "alone. Call again without that, in other words if it is about something else. If nothing of the call remains, "
    "tell them that it was not put there, and that nobody is reminded by it"
)
THEIRS_TOO = "It tells what is kept for this person alone ({words}), so only they see it: say so"
TOLD_TOO = ". {who} reads it too, by its reminder: say so, and never that the person alone knows it"
WITH_IT = "{thing} is theirs alone too now"
PUT_BACK = (
    "its words are out of {thing} again, which the whole family reads. It said “{text}”: write there now what else "
    "is in that, without {words}"
)
TAKEN_OUT = "{thing} is taken out of the family's matter and is theirs alone"
STANDS = (
    "kept in this person's own memory, but the family reads it in {things}: take just that out there now (matter with "
    "title or notes, plan with text), or say in the line where it stands, and never say that it is theirs alone while "
    "it does"
)


@dataclass
class Settled:
    """What became of the message's other writes, once a fact is its person's own."""

    done: list[str] = field(default_factory=list)  # what Core has put right
    stands: list[tuple[str, str]] = field(default_factory=list)  # the family's things that tell it still
    told: set[str] = field(default_factory=set)  # the members a loose thing of it reminds


def _effects(box: ToolBox, caller: Caller, *names: str) -> list[tuple[int, dict[str, Any]]]:
    """The answers of this message's calls, by their rows, in the order they were made."""
    if caller.row_id is None or caller.background:
        return []
    rows = box.conn.execute(
        "SELECT rowid, result FROM host_tool_effect WHERE host_message_id = ? "
        "AND tool IN (SELECT value FROM json_each(?)) ORDER BY rowid",
        (caller.row_id, json.dumps(names)),
    ).fetchall()
    return [(int(row[0]), json.loads(row[1])) for row in rows]


def _own_facts(box: ToolBox, caller: Caller) -> list[tuple[str, Said]]:
    """What this message keeps for its person alone, each by its key: as it stands and as it was said now, for a fact
    known already keeps its older words. One the message shares too is no secret."""
    facts, shared = [], set()
    for _, answer in _effects(box, caller, "remember"):
        key, now = str(answer.get("fact", "")).removeprefix("fact:"), answer.get(WAS) or {}
        if answer.get("space") != "personal":
            shared.add(normalize(now.get("quote", "")))
            continue
        row = box.conn.execute(
            "SELECT f.statement, f.quote, f.field_kind, f.field_value, f.repeat FROM fact f "
            "LEFT JOIN evidence e ON e.id = f.source_evidence_id WHERE f.key = ? AND f.space_id = ? "
            "AND f.superseded_by IS NULL AND f.status != 'hidden' "
            "AND (f.source_kind = 'message' OR e.space_id = 'shared')",
            (key, f"personal:{caller.person_id}"),
        ).fetchone()
        if row is not None:
            facts.append((key, Said(*row)))
            if now:
                facts.append((key, Said(now["statement"], now["quote"], *row[2:])))
    return [(key, one) for key, one in facts if normalize(one.quote) not in shared]


def _names(box: ToolBox) -> Collection[str]:
    return box.names.values()


def quoted(found: Collection[str]) -> str:
    return ", ".join(f"“{word}”" for word in dict.fromkeys(found))


def told_by(
    box: ToolBox, caller: Caller, text: str, before: str, *, day: date | None = None, fact: str | None = None
) -> list[str]:
    """What in a text tells something this message keeps for its person alone. `fact`: the one an item is bound to."""
    found: list[str] = []
    for key, one in _own_facts(box, caller):
        found += gives_away(text, before, one, _names(box), day=day) or ([one.statement] if key == fact else [])
    return list(dict.fromkeys(found))


def read_there(box: ToolBox, matter: int) -> str:
    """All that a matter's readers have in it."""
    row = box.conn.execute("SELECT title, notes FROM matter WHERE id = ?", (matter,)).fetchone()
    items = box.conn.execute("SELECT text FROM item WHERE matter_id = ? AND state != 'cancelled'", (matter,))
    return "\n".join([str(row["title"]), str(row["notes"]), *(str(item[0]) for item in items)])


def keep_out_of(
    box: ToolBox, caller: Caller, matter: int, text: str, before: str = "", *,
    day: date | None = None, fact: str | None = None,
) -> None:  # fmt: skip
    """Refused, before anything is written, when the text would tell the family what is kept for one person."""
    if found := told_by(box, caller, text, f"{read_there(box, matter)}\n{before}", day=day, fact=fact):
        raise ToolRefused(REFUSED.format(thing=f"m{matter}", words=quoted(found)))


def others_told(box: ToolBox, caller: Caller, item: int) -> list[str]:
    """The other members an item reminds, or would once a button is pressed."""
    if box.reminders is None:
        return []
    people: set[str] = set()
    for reminder in box.reminders.on_item(item, ("active", "done")):  # one that came may come again until ✅
        people.update(json.loads(reminder["recipients"]))
    for asked in box.reminders.waiting(item):
        people.update(asked["recipients"])
    return sorted(people - {caller.person_id})


def of_a_loose_one(box: ToolBox, caller: Caller, answer: dict[str, Any]) -> dict[str, Any]:
    """The person's order that another member be reminded stands; but then that member knows it."""
    ident = str(answer.get("id", ""))
    if caller.background or not ident.startswith("i"):
        return answer
    row = box.conn.execute("SELECT * FROM item WHERE id = ?", (int(ident[1:]),)).fetchone()
    if row is None or _family_reads(box, row) or not (others := others_told(box, caller, int(row["id"]))):
        return answer
    if told_by(box, caller, str(row["text"]), "", day=_day(row), fact=row["fact_key"]):
        answer["say"] = str(answer.get("say", "")) + TOLD_TOO.format(who=_called(box, others))
    return answer


def settle(box: ToolBox, caller: Caller, key: str, facts: list[Said]) -> Settled:
    """The message has just kept this fact for its person alone: what it wrote before for the family to read, and tells
    the fact, goes to the person too or is taken back. What cannot be is named."""
    found = Settled()
    written = [(row, answer) for row, answer in _effects(box, caller, "matter", "plan") if WAS in answer]
    ids = dict.fromkeys(str(answer["id"]) for _, answer in written)
    with transaction(box.conn):
        for ident in (one for one in ids if one.startswith("m")):
            _settle_matter(box, caller, int(ident[1:]), [one for one in written if one[1]["id"] == ident], facts, found)
        for ident in (one for one in ids if one.startswith("i")):
            made = any(answer[WAS].get("made") for _, answer in written if answer["id"] == ident)
            _settle_item(box, caller, int(ident[1:]), made, key, facts, found)
    return found


def _tells(box: ToolBox, facts: list[Said], text: str, before: str, day: date | None = None) -> list[str]:
    return [word for one in facts for word in gives_away(text, before, one, _names(box), day=day)]


def _settle_matter(
    box: ToolBox, caller: Caller, matter: int, writes: list[tuple[int, dict[str, Any]]], facts: list[Said],
    found: Settled,
) -> None:  # fmt: skip
    row = box.conn.execute("SELECT * FROM matter WHERE id = ?", (matter,)).fetchone()
    if row is None or row["space_id"] != "shared" or row["state"] == "removed":
        return
    first = writes[0][1][WAS]
    before = first["before"]
    text = f"{row['title']}\n{row['notes']}"
    words = _tells(box, facts, text, "\n".join(before or ()))
    if not words:
        return
    own = f"personal:{caller.person_id}"
    if first.get("made") and _all_theirs(box, caller, matter):
        box.conn.execute("UPDATE matter SET space_id = ? WHERE id = ?", (own, matter))
        box.conn.execute("UPDATE item SET space_id = ? WHERE matter_id = ?", (own, matter))
        _answers_put_right(box, caller, matter)
        found.done.append(WITH_IT.format(thing=f"m{matter} (“{row['title']}”)"))
    elif before is not None and len(writes) == 1 and [row["title"], row["notes"]] == first["written"]:
        title, notes = before
        box.conn.execute("UPDATE matter SET title = ?, notes = ? WHERE id = ?", (title, notes, matter))
        was = [new for new, old in zip(first["written"], before, strict=True) if new != old]
        found.done.append(PUT_BACK.format(thing=f"m{matter}", text=" / ".join(was), words=quoted(words)))
    else:
        found.stands.append((f"m{matter}", text.strip()))


def _settle_item(
    box: ToolBox, caller: Caller, item: int, made: bool, key: str, facts: list[Said], found: Settled
) -> None:
    row = box.conn.execute("SELECT * FROM item WHERE id = ?", (item,)).fetchone()
    if row is None or row["state"] == "cancelled":
        return
    there, where = _family_reads(box, row), None
    if row["matter_id"] is not None:
        where = box.conn.execute("SELECT title, notes FROM matter WHERE id = ?", (row["matter_id"],)).fetchone()
    before = "" if where is None or not there else "\n".join(where)
    if not _tells(box, facts, str(row["text"]), before, _day(row)) and row["fact_key"] != key:
        return
    others = others_told(box, caller, item)
    if not there:
        found.told.update(others)
    elif made and not others and row["matter_id"] is not None:
        box.conn.execute("UPDATE item SET matter_id = NULL WHERE id = ?", (item,))
        found.done.append(TAKEN_OUT.format(thing=f"i{item} (“{row['text']}”)"))
    else:
        found.stands.append((f"i{item}", str(row["text"])))


def _all_theirs(box: ToolBox, caller: Caller, matter: int) -> bool:
    """Nobody else has a part in a matter of this message: no item of another's or that reminds one, nothing joined."""
    items = box.conn.execute("SELECT id, created_by FROM item WHERE matter_id = ?", (matter,)).fetchall()
    joined = box.conn.execute("SELECT 1 FROM matter WHERE joined_to = ?", (matter,)).fetchone()
    return joined is None and all(
        item["created_by"] == caller.person_id and not others_told(box, caller, int(item["id"])) for item in items
    )


def _answers_put_right(box: ToolBox, caller: Caller, matter: int) -> None:
    """A replay is given the stored answers again: they say who sees the matter now."""
    inside = {f"i{row[0]}" for row in box.conn.execute("SELECT id FROM item WHERE matter_id = ?", (matter,))}
    for row, answer in _effects(box, caller, "matter", "plan"):
        if answer.get("id") in inside | {f"m{matter}"} and "seen_by" in answer:
            answer["seen_by"] = ALONE
            box.conn.execute(
                "UPDATE host_tool_effect SET result = ? WHERE rowid = ?", (json.dumps(answer, ensure_ascii=False), row)
            )


def _family_reads(box: ToolBox, item: sqlite3.Row) -> bool:
    if item["matter_id"] is None:
        return matters.household_bill(item)
    where = box.conn.execute("SELECT space_id FROM matter WHERE id = ?", (item["matter_id"],)).fetchone()
    return bool(where["space_id"] == "shared")


def _day(item: sqlite3.Row) -> date | None:
    return None if item["on_date"] is None else date.fromisoformat(str(item["on_date"]))


def _called(box: ToolBox, people: Collection[str]) -> str:
    return ", ".join(box.names.get(one, one) for one in people)


def line(settled: Settled, kept: str, box: ToolBox) -> str:
    """What Klepa is told to say of the fact: `kept`, when it is the person's alone, and what Core has put right."""
    if settled.stands:
        kept = STANDS.format(things=named(settled.stands))
    elif settled.told:
        kept = "kept in this person's own memory" + TOLD_TOO.format(who=_called(box, sorted(settled.told)))
    return f"{kept}. Done with it by Core: {'; '.join(settled.done)}" if settled.done else kept


def without(answer: Any) -> Any:
    """An answer as the model gets it."""
    return {name: one for name, one in answer.items() if name != WAS} if isinstance(answer, dict) else answer


def carried(new: Mapping[str, Any], old: str | None) -> Mapping[str, Any]:
    """The answer to store: of an identical call made twice in one turn the first knows what was there before."""
    was = None if old is None else json.loads(old).get(WAS)
    return new if was is None else {**new, WAS: was}
