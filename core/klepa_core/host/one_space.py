"""#1009: one thing said in one message has one space, and the fact's space decides. The model writes the same words
into the memory and into a matter in one step, before it can read either answer; so the call that comes second sees to
it that a fact kept for one person alone does not stand where the family reads it, and that what Klepa is told to say
of it is true.

What the message wrote is read from the stored answers of its calls (`host_tool_effect`), whatever run made them. A key
of Core's own in them (`WAS`) holds what the way back needs; `ToolBox.call` takes it off every answer."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import date
from itertools import pairwise
from typing import Any

from .. import held, matters
from ..db import transaction
from ..knowledge import Said
from ..still_says import gives_away, named, says_all
from .tools import Caller, ToolBox, ToolRefused

WAS = held.WAS
ALONE = "only the person who writes to you"  # as `matter_tools` says it
REFUSED = (
    "not written: {thing} is the whole family's to read, and {words} would tell there what is kept for this person "
    "alone. Call again without that, in other words if it is about something else. If nothing of the call remains, "
    "tell them that it was not put there, and that nobody is reminded by it"
)
THEIRS_TOO = "It tells what is kept for this person alone ({words}), so only they see it: say so"
TOLD_TOO = (
    ". {who} reads it too, in an item of theirs or by its reminder: say so, and never that the person alone knows it"
)
WITH_IT = "{thing} is theirs alone too now"
PUT_BACK = (
    "its words are out of {thing} again, which the whole family reads. It said “{text}”: write there now what else "
    "is in that, without {words}"
)
TAKEN_OUT = "{thing} is taken out of the family's matter and is theirs alone"
SINCE = "What this wrote was taken back when the fact was kept for them alone: see the answer to remember"
STANDS = (
    "kept in this person's own memory, but the family reads it in {things}: take just that out there now (matter with "
    "title or notes, plan with text), or say in the line where it stands, and never say that it is theirs alone while "
    "it does"
)


Writes = dict[str, list[dict[str, Any]]]  # by the thing's id, what each write of this message was and found there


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
    known already keeps its older words. What the family's memory has too is no secret."""
    facts = []
    for _, answer in _effects(box, caller, "remember"):
        key, now = str(answer.get("fact", "")).removeprefix("fact:"), answer.get(WAS)
        row = box.conn.execute(
            "SELECT f.statement, f.quote, f.field_kind, f.field_value, f.repeat, n.name FROM fact f "
            "LEFT JOIN evidence e ON e.id = f.source_evidence_id LEFT JOIN entity n ON n.id = f.entity_id "
            "WHERE f.key = ? AND f.space_id = ? AND f.superseded_by IS NULL AND f.status != 'hidden' "
            "AND (f.source_kind = 'message' OR e.space_id = 'shared')",
            (key, f"personal:{caller.person_id}"),
        ).fetchone()
        if row is None:
            continue
        said = [Said(*row[:5])] + ([Said(now["statement"], now["quote"], *row[2:5])] if now else [])
        facts += [(key, one) for one in said if family_has(box, one, row["name"]) is None]
    return facts


def family_has(box: ToolBox, fact: Said, about: str | None, but: Collection[str] = ()) -> sqlite3.Row | None:
    """The family's own fact that says all of this one. Another fact of the same thing's same day may say more: "on her
    birthday I am giving a ring"; and a statement that says no more may stand with a quote that does."""
    if box.knowledge is None:
        return None
    for row in box.knowledge.known_to_all(fact.statement, about, fact.kind, fact.value):
        if row["key"] in but:
            continue
        its = " ".join((row["statement"], row["quote"], row["field_value"] or "", about or ""))
        beside = Said(fact.quote, "", fact.kind, fact.value)
        if says_all(fact.statement, its) and not gives_away(fact.quote, its, beside, _names(box)):
            found: sqlite3.Row = row
            return found
    return None


def _names(box: ToolBox) -> Collection[str]:
    return box.names.values()


def quoted(found: Collection[str]) -> str:
    return ", ".join(f"“{word}”" for word in dict.fromkeys(found))


def told_by(
    box: ToolBox, caller: Caller, text: str, before: str, *,
    day: date | None = None, known: Collection[date] = (), fact: str | None = None,
) -> list[str]:  # fmt: skip
    """What in a text tells something this message keeps for its person alone. `fact`: the one an item is bound to."""
    found: list[str] = []
    for key, one in _own_facts(box, caller):
        its = gives_away(text, before, one, _names(box), day=day, known=known)
        found += its or ([one.statement] if key == fact else [])
    return list(dict.fromkeys(found))


def _items_there(box: ToolBox, matter: int, but: Collection[int] = ()) -> tuple[str, list[date]]:
    """What the other items of a matter tell its readers: their texts, and their days. Not the small one that only
    says such an item right now (`matters.AT_ONCE`): it is in no list."""
    rows = box.conn.execute(
        f"SELECT id, text, on_date FROM item i WHERE matter_id = ? AND state != 'cancelled' AND NOT {matters.AT_ONCE}",
        (matter,),
    )
    items = [row for row in rows if row["id"] not in but]
    days = [day for day in map(_day, items) if day is not None]
    return "\n".join(str(row["text"]) for row in items), days


def item_there(box: ToolBox, caller: Caller, item: Any) -> list[Any] | None:
    """An item's text and its day, as they stand now, and who else reads them there."""
    if not re.fullmatch(r"i\d+", str(item)):
        return None
    row = box.conn.execute("SELECT * FROM item WHERE id = ?", (int(str(item)[1:]),)).fetchone()
    return None if row is None else [row["text"], row["on_date"], _readers(box, caller, row)]


def _readers(box: ToolBox, caller: Caller, item: sqlite3.Row) -> list[str]:
    return ["the family"] if _family_reads(box, item) else others_reading(box, caller, item)


def keep_out_of(
    box: ToolBox, caller: Caller, matter: int | None, text: str, before: str = "", *,
    day: date | None = None, fact: str | None = None,
) -> None:  # fmt: skip
    """Refused, before anything is written, when the text would tell the family what is kept for one person. Without a
    matter: a household's bill."""
    known: list[date] = []
    if matter is not None:
        items, known = _items_there(box, matter)
        there = box.conn.execute("SELECT title, notes FROM matter WHERE id = ?", (matter,)).fetchone()
        before = "\n".join((*there, items, before))
    if found := told_by(box, caller, text, before, day=day, known=known, fact=fact):
        thing = "that bill" if matter is None else f"m{matter}"
        raise ToolRefused(REFUSED.format(thing=thing, words=quoted(found)))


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


def others_reading(box: ToolBox, caller: Caller, item: sqlite3.Row) -> list[str]:
    """The other members who see a loose item: whoever made it, and whom it reminds or would."""
    members = () if box.reminders is None else box.reminders.members
    seeing = {person for person in members if matters.item_visible(box.conn, person, item)}
    return sorted((seeing | set(others_told(box, caller, int(item["id"])))) - {caller.person_id})


def of_a_loose_one(box: ToolBox, caller: Caller, answer: dict[str, Any]) -> dict[str, Any]:
    """The person's order that another member be reminded stands, and so does what they write into another's item; but
    then that member knows it."""
    ident = str(answer.get("id", ""))
    if caller.background or not ident.startswith("i"):
        return answer
    row = box.conn.execute("SELECT * FROM item WHERE id = ?", (int(ident[1:]),)).fetchone()
    if row is None or _family_reads(box, row) or not (others := others_reading(box, caller, row)):
        return answer
    if told_by(box, caller, str(row["text"]), "", day=_day(row), fact=row["fact_key"]):
        answer["say"] = str(answer.get("say", "")) + TOLD_TOO.format(who=_called(box, others))
    return answer


def settle(box: ToolBox, caller: Caller, key: str, facts: list[Said]) -> Settled:
    """The message has just kept this fact for its person alone: what it wrote before for the family to read, and tells
    the fact, goes to the person too or is taken back. What cannot be is named."""
    found, writes = Settled(), Writes()
    for _, answer in _effects(box, caller, "matter", "plan"):
        if WAS in answer:
            writes.setdefault(str(answer["id"]), []).append(answer[WAS])
    with transaction(box.conn):
        for ident in writes:
            if ident.startswith("m"):
                _settle_matter(box, caller, int(ident[1:]), writes, facts, found)
        for ident in writes:
            if ident.startswith("i"):
                _settle_item(box, caller, int(ident[1:]), writes, key, facts, found)
    return found


def _tells(
    box: ToolBox, facts: list[Said], text: str, before: str, day: date | None = None, known: Collection[date] = ()
) -> list[str]:
    return [word for one in facts for word in gives_away(text, before, one, _names(box), day=day, known=known)]


def _settle_matter(
    box: ToolBox, caller: Caller, matter: int, writes: Writes, facts: list[Said], found: Settled
) -> None:
    row = box.conn.execute("SELECT * FROM matter WHERE id = ?", (matter,)).fetchone()
    if row is None or row["space_id"] != "shared" or row["state"] == "removed":
        return
    first = writes[f"m{matter}"][0]
    before, made = first["before"], bool(first["made"])
    items, days = _items_there(box, matter, _written_items(writes))
    text = f"{row['title']}\n{row['notes']}"
    words = _tells(box, facts, text, "\n".join((*(before or ()), items)), known=days)
    if not words:
        return
    untouched = _untouched(writes[f"m{matter}"], [row["title"], row["notes"]])
    if made and untouched and _all_theirs(box, caller, matter, writes):
        own = f"personal:{caller.person_id}"
        box.conn.execute("UPDATE matter SET space_id = ? WHERE id = ?", (own, matter))
        inside = [f"i{one[0]}" for one in box.conn.execute("SELECT id FROM item WHERE matter_id = ?", (matter,))]
        box.conn.execute("UPDATE item SET space_id = ? WHERE matter_id = ?", (own, matter))
        _answers_put_right(box, caller, [f"m{matter}", *inside], {"seen_by": ALONE})
        found.done.append(WITH_IT.format(thing=f"m{matter} (“{row['title']}”)"))
    elif before is not None and untouched:
        box.conn.execute("UPDATE matter SET title = ?, notes = ? WHERE id = ?", (*before, matter))
        was = [new for new, old in zip((row["title"], row["notes"]), before, strict=True) if new != old]
        _answers_put_right(box, caller, [f"m{matter}"], {"say": SINCE})
        found.done.append(PUT_BACK.format(thing=f"m{matter}", text=" / ".join(was), words=quoted(words)))
    else:
        found.stands.append((f"m{matter}", text.strip()))


def _settle_item(
    box: ToolBox, caller: Caller, item: int, writes: Writes, key: str, facts: list[Said], found: Settled
) -> None:
    row = box.conn.execute("SELECT * FROM item WHERE id = ?", (item,)).fetchone()
    if row is None or row["state"] == "cancelled":
        return
    there, its = _family_reads(box, row), writes[f"i{item}"]
    had, made = its[0].get("before"), any(one.get("made") for one in its)
    if had is not None and had[2] != _readers(box, caller, row):  # whoever reads it now did not read it then
        had = None
    before, day, known = "" if had is None else str(had[0]), _day(row), list[date]()
    if had is not None and had[1] == row["on_date"]:
        day = None
    if there and row["matter_id"] is not None:
        matter = int(row["matter_id"])
        first = writes.get(f"m{matter}")
        now = box.conn.execute("SELECT title, notes FROM matter WHERE id = ?", (matter,)).fetchone()
        items, known = _items_there(box, matter, _written_items(writes))
        before = "\n".join((before, *(now if first is None else first[0]["before"] or ()), items))
    if not _tells(box, facts, str(row["text"]), before, day, known) and row["fact_key"] != key:
        return
    small = [] if row["matter_id"] is None else [int(one[0]) for one in box.conn.execute(
        f"SELECT id FROM item i WHERE matter_id = ? AND text = ? AND id != ? AND {matters.AT_ONCE}",
        (row["matter_id"], row["text"], item),
    )]  # fmt: skip
    if not there:
        found.told.update(others_reading(box, caller, row))
    elif (
        made and row["matter_id"] is not None and not others_told(box, caller, item)
        and _untouched(its, [row["text"], row["on_date"], _readers(box, caller, row)])
    ):  # fmt: skip
        box.conn.executemany("UPDATE item SET matter_id = NULL WHERE id = ?", [(one,) for one in (item, *small)])
        _answers_put_right(box, caller, [f"i{item}"], {"seen_by": ALONE, "matter": None})
        found.done.append(TAKEN_OUT.format(thing=f"i{item} (“{row['text']}”)"))
    else:
        found.stands.append((f"i{item}", str(row["text"])))


def _written_items(writes: Writes) -> set[int]:
    return {int(one[1:]) for one in writes if one.startswith("i")}


def _untouched(writes: list[dict[str, Any]], now: list[Any]) -> bool:
    """Nobody else wrote there between this message's writes, or since. A further time of an item writes no text."""
    return writes[-1]["written"] == now and all(
        then["written" if then["before"] is None else "before"] == one["written"] for one, then in pairwise(writes)
    )


def _all_theirs(box: ToolBox, caller: Caller, matter: int, writes: Writes) -> bool:
    """Nobody else has a part in a matter of this message: every item is of this message, as it wrote it, and reminds
    nobody else; and no record in it is the family's, whose matter would go from them for one
    detail of it (#944)."""
    others_record = box.conn.execute(
        "SELECT 1 FROM matter_record r JOIN evidence e ON e.id = r.evidence_id WHERE r.matter_id = ? "
        "AND (r.added_by != ? OR e.space_id = 'shared')",
        (matter, caller.person_id),
    ).fetchone()
    if others_record is not None:
        return False
    items = box.conn.execute(
        f"SELECT i.*, {matters.AT_ONCE} AS small FROM item i WHERE matter_id = ?", (matter,)
    ).fetchall()
    return all(
        (
            item["small"]
            or (
                any(one.get("made") for one in writes.get(f"i{item['id']}", ()))
                and _untouched(writes[f"i{item['id']}"], [item["text"], item["on_date"], _readers(box, caller, item)])
            )
        )
        and not others_told(box, caller, int(item["id"]))
        for item in items
    )


def _answers_put_right(box: ToolBox, caller: Caller, things: Collection[str], now: Mapping[str, Any]) -> None:
    """A replay is given the stored answers again: they say how it is now."""
    for row, answer in _effects(box, caller, "matter", "plan"):
        if answer.get("id") in things:
            answer.update({name: one for name, one in now.items() if name in answer or name == "say"})
            box.conn.execute(
                "UPDATE host_tool_effect SET result = ? WHERE rowid = ?", (json.dumps(answer, ensure_ascii=False), row)
            )


def _family_reads(box: ToolBox, item: sqlite3.Row) -> bool:
    if item["matter_id"] is None:
        return matters.household_bill(item)
    where = box.conn.execute("SELECT space_id FROM matter WHERE id = ?", (item["matter_id"],)).fetchone()
    return bool(where["space_id"] == "shared")


def texts(box: ToolBox, thing: str) -> list[str]:
    """What an item ("i7") or a matter ("m3") says now."""
    if thing[0] == "m":
        rows = box.conn.execute("SELECT title, notes FROM matter WHERE id = ? AND state != 'removed'", (thing[1:],))
        return [str(text) for row in rows for text in row]
    return [
        str(row[0])
        for row in box.conn.execute(
            "SELECT text FROM item WHERE id = :item AND state != 'cancelled' UNION ALL "
            "SELECT text FROM reminder WHERE item_id = :item AND state = 'active'",
            {"item": thing[1:]},
        )
    ]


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


def beside(settled: Settled, still: str, box: ToolBox) -> str:
    """The same, for a fact of a family record, of which the answer has said already whose it is; `still`: what it says
    of the things tied to the record."""
    stands = [one for one in settled.stands if f"{one[0]} (" not in still]
    said = [f"; the family reads it in {named(stands)}: take just that out there"] if stands else []
    said += [f"; {_called(box, sorted(settled.told))} reads it too"] if settled.told else []
    return "".join(said + [f"; done with it by Core: {'; '.join(settled.done)}"] * bool(settled.done))


def without(answer: Any) -> Any:
    """An answer as the model gets it."""
    return {name: one for name, one in answer.items() if name != WAS} if isinstance(answer, dict) else answer


def carried(new: Mapping[str, Any], old: str | None) -> Mapping[str, Any]:
    """The answer to store: of an identical call made twice in one turn the first knows what was there before.
    What another member wrote between the two goes unseen: the second call has written over it."""
    was = None if old is None else json.loads(old).get(WAS)
    return new if was is None else {**new, WAS: was}
