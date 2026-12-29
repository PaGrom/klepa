"""#1039: a person keeps something of a family record to themselves, and the family's memory has it already. It leaves
that memory at once, without a question, and "Put it back" stands under Klepa's answer. What another member gave stays
the family's: they know it, and count on Klepa to know it too. What only may be the same is named, and asked about."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .. import held
from ..called import called
from ..knowledge import Said, _backs, _comes_back, _same_day, _value_key, normalize
from ..locale import available_locales, day_glue, load_locale
from ..numbered import kinds, kinds_of
from ..spaces import is_private_caption
from ..still_says import _forms, _within, only_without_one_of, says_all, tells
from . import one_space
from .tools import NAMED_BY_A_WORD, Caller, ToolBox, ToolRefused, _own_message, names

HID = "hid"  # in `one_space.WAS`: the family's facts this message has hidden, by their keys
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
LEFT = (
    ". The family's memory still has {said}. What of that tells the same as well is still known to all: then say so "
    "and ask whether to forget it there. What is about something else you leave unsaid"
)
OLDER = "not kept: what they keep of it to themselves already is from a newer paper. Say so in the line"
GIVEN = (
    "kept in this person's own memory too, but {who} gave the family this, so it stays the family's: say in the line "
    "who gave it and that it stays the family's, never that they alone know it, and ask nothing about it"
)
GIVEN_AND_GONE = (
    "kept in this person's own memory too, but {who} gave the family this, and you have just forgotten it for "
    "everybody. Unless they asked for that: forget with undo now ({items}), and say in the line who gave it and that "
    "it stays the family's, never that they alone know it"
)
BACK = (
    "the family's memory has it again{own}. Write it again wherever you took it out when they kept it to themselves "
    "(plan with text, matter with title or notes), and say in the line that the family knows it again"
)
HELD_BACK = (
    "{first} The family's memory may tell the same in {said}. Core holds that back from the others till they answer, a "
    "day at most. What of it does tell the same: say that you hold it back until this time tomorrow, and that the "
    "family can have it from you again after that unless they answer, and ask whether to forget it for good (yes: "
    "forget; no: forget with undo, by its item). What is about something else: forget with undo now, so that the "
    "others have it again, and leave it unsaid"
)
WITHOUT = ", told without its sentence"  # #1061
WITHOUT_ITS_SENTENCE = (
    ". “Told without its sentence”: the others do not get the sentence it stands on, so never say that they read it "
    "there; it tells the same only if these words themselves give it away"
)
FREE = "the others have it again: nothing more to do"
HOLD_MOST = 5  # facts a message may hold back: a letter that asks for more empties no memory, not even for a day
KNOWN = (
    "nothing had to be put back: the family has been told the same since{own}. Say in the line that the family knows "
    "it, and write it again wherever you took it out (plan with text, matter with title or notes)"
)
OWN = "; they keep it themselves too ({items}): if they want it gone for good, forget that as well"
NEWER = (
    "another value is current now, so it is not put back: recall gives the family's value, tell them that one, and "
    "that theirs stays theirs alone"
)

_CURRENCY = re.compile(r"\b[A-Z]{3}\s*(?=\d)")  # "EUR 1500"
Known = tuple[str, Said]  # a fact of the family's, by its key


@dataclass
class Found:
    """What the family has already of a fact somebody keeps to themselves."""

    told: list[Known] = field(default_factory=list)  # what goes now
    again: list[Known] = field(default_factory=list)  # what this message has hidden before: said once more
    dropped: list[str] = field(default_factory=list)  # of these, by their keys: what this message only forgot
    lost: list[str] = field(default_factory=list)  # by their keys: another member gave it, and this message forgot it
    left: list[Known] = field(default_factory=list)  # what may be the same, and stays till they say so
    held: list[str] = field(default_factory=list)  # of these, by their keys: what the others are not told till then
    aside: list[str] = field(default_factory=list)  # of these: what only stands on a sentence that tells it
    givers: list[str] = field(default_factory=list)  # the other members who gave it: then all of it stays
    typed: sqlite3.Row | None = None  # its fact in the person's own words: that one stays, and is named


def look(box: ToolBox, caller: Caller, record: str, said: Said, about: str | None) -> Found:
    if box.knowledge is None:
        return Found()
    asked = (about, said.kind, said.value), (None, None, None)  # by its field, and by the words alone
    known = {str(row["key"]) for one in asked for row in box.knowledge.known_to_all(said.statement, *one)}
    there = {key for key, _ in box.knowledge.said_of(record, "shared")}
    others, gave = set(box.members.values()) - {caller.person_id}, _senders(box, record)
    text, found = _text(box, record), Found()
    for row in _rows(box, known | there):
        one = _said(row)
        same = _is_it(
            box, one, _called(row), said, about, text if row["source_evidence_id"] == record else "", caller.person_id
        )
        if same is None and row["source_kind"] != "record" and _same_thing(about, _called(row)) is not False:
            same = True  # they were told it once, so nobody says that the family does not know it
        if same and row["source_kind"] != "record":
            gave |= _said_it(box, [str(row["key"])])
            found.typed = row
        elif same:
            gave |= _senders(box, str(row["source_evidence_id"]))
            found.told.append((str(row["key"]), one))
        elif same is None:
            found.left.append((str(row["key"]), one))
            found.aside += [str(row["key"])] if _by_its_quote_alone(one, said) else []
    keys = [key for key, _ in found.told]
    found.givers = sorted(others & (gave | _said_it(box, keys) | _read_from(box, keys)))
    lost = [key for key, _ in _forgotten_first(box, caller, said, about, text, given=True)]
    found.givers = sorted({*found.givers, *(others & _gave(box, lost))})
    if found.givers or found.typed is not None:  # the family goes on knowing it: nothing is hidden
        return Found(givers=found.givers, typed=found.typed, lost=lost)
    _one_a_message(box, caller, found)
    found.again = [
        (str(row["key"]), _said(row)) for row in _rows(box, _hidden(box, caller))
        if row["status"] == "hidden" and _is_it(box, _said(row), _called(row), said, about, text) is not False
    ]  # fmt: skip
    dropped = _forgotten_first(box, caller, said, about, text)
    found.again += dropped
    found.dropped = [key for key, _ in dropped]
    return found


def _gave(box: ToolBox, keys: Sequence[str]) -> set[str]:
    """Who gave these facts of records to the family: said them, had them read, or sent the record."""
    records = {str(row["source_evidence_id"]) for row in _rows(box, keys) if row["source_evidence_id"]}
    return _said_it(box, keys) | _read_from(box, keys) | {one for record in records for one in _senders(box, record)}


def _forgotten_first(
    box: ToolBox, caller: Caller, said: Said, about: str | None, text: str, *, given: bool = False
) -> list[Known]:
    """The model forgets the family's fact itself, and then keeps the same for the person: kept from the others is what
    they asked for, not forgotten. What another member gave (`given`) has no keeper: that one is only forgotten."""
    known, others = [], set(box.members.values()) - {caller.person_id}
    answers = [answer for _, answer in one_space._effects(box, caller, "forget")]
    keys = [str(answer.get("item", "")).removeprefix("fact:") for answer in answers if answer["status"] == "hidden"]
    for row in _rows(box, set(keys) - set(_hidden(box, caller))):
        key, one = str(row["key"]), _said(row)
        if row["space_id"] != "shared" or row["status"] != "hidden" or row["source_kind"] != "record":
            continue
        same = _is_it(box, one, _called(row), said, about, text, caller.person_id) or _comes_back(
            one, said, reading=False
        )
        if same and bool(_gave(box, [key]) & others) is given:
            known.append((key, one))
    return known


def _by_its_quote_alone(one: Said, said: Said) -> bool:
    """#1061: "bring the insurance card" stands on the sentence with the room. The others are told that fact without its
    quote (`Knowledge._told_by_quote`). It may give the kept thing away without the number ("sertraline 50 mg", and the
    family's "the owner takes sertraline"): no list of words tells that apart, so the model does."""
    value, dated = said.value or "", (said.kind or "").startswith("date")
    if dated or not any(ch.isdigit() for ch in value):
        return False  # a day may be said in part ("in January"), and a name in another script
    told = f"{one.statement}\n{one.value or ''}"
    return said.told_by(Said("", one.quote), at_a_guess=False) and not _backs(told, said.kind, value)


def _has_a_number(one: Said) -> bool:
    """The day of the visit whose room is kept: named, but not held, for the family needs it."""
    return any(ch.isdigit() for ch in one.value or "")


def to_hold(box: ToolBox, caller: Caller, found: Found) -> None:
    """Once theirs is kept: only then is it known which facts the others are told without their sentence. A fact kept
    from another letter before hides no sentence of this one."""
    if box.knowledge is None:
        return
    found.aside = [
        str(row["key"]) for row in _rows(box, found.aside) if box.knowledge._told_by_quote(row, None)
    ]  # fmt: skip
    plain = [(key, one) for key, one in found.left if key not in found.aside or not _has_a_number(one)]
    found.held = _to_hold(box, caller, plain, set(box.members.values()) - {caller.person_id})


def _to_hold(box: ToolBox, caller: Caller, left: Sequence[Known], others: Collection[str]) -> list[str]:
    """What may tell it and came from nobody else: who gave a thing to the family knows it, and counts on Klepa. What
    they have freed in this message is of something else, and stays free."""
    was = [answer.get(one_space.WAS, {}) for _, answer in one_space._effects(box, caller, "remember", "forget")]
    before = {key for each in was for key in each.get(held.HELD, {}).get("keys", ())}
    freed = {key for each in was for key in each.get(held.FREED, {}).get("keys", ())}
    keys: list[str] = []
    for row in _rows(box, [key for key, _ in left if key not in freed]):
        key, record = str(row["key"]), row["source_evidence_id"]
        gave = _said_it(box, [key]) | _read_from(box, [key]) | (_senders(box, str(record)) if record else set())
        if not gave & set(others) and (key in before or len(before | set(keys)) < HOLD_MOST):
            keys.append(key)
    return keys


def held_back(found: Found, first: str) -> str:
    """What the answer says of the facts the others are not told till the person answers."""
    its = listed(found, held=True)
    return HELD_BACK.format(first=first, said=its) if its else ""


def listed(found: Found, *, held: bool) -> str:
    """The facts that may tell it, by their items: those held back, or those the family is still told."""
    return "; ".join(
        f"fact:{key} (“{one.statement}”{WITHOUT if key in found.aside else ''})"
        for key, one in found.left if (key in found.held) is held
    )  # fmt: skip


def _rows(box: ToolBox, keys: Collection[str]) -> list[sqlite3.Row]:
    return box.conn.execute(
        "SELECT f.*, e.name AS about, e.aliases FROM fact f LEFT JOIN entity e ON e.id = f.entity_id "
        "WHERE f.superseded_by IS NULL AND f.key IN (SELECT value FROM json_each(?)) ORDER BY f.id",
        (json.dumps(sorted(keys)),),
    ).fetchall()


def _said(row: sqlite3.Row) -> Said:
    return Said(*(row[one] for one in ("statement", "quote", "field_kind", "field_value", "repeat")))


def _called(row: sqlite3.Row) -> list[str]:
    """What the thing of a fact is called."""
    return [] if row["about"] is None else [str(row["about"]), *json.loads(row["aliases"] or "[]")]


def _text(box: ToolBox, record: str) -> str:
    pages = box.conn.execute("SELECT text FROM evidence_text WHERE evidence_id = ? ORDER BY page", (record,))
    return normalize("\n".join(str(page[0]) for page in pages))


def _is_it(
    box: ToolBox, one: Said, thing: Sequence[str], said: Said, about: str | None, text: str, keeper: str | None = None
) -> bool | None:
    """Whether a fact of the family's tells what is kept; None: it may, so it stays, is named, and they are asked. A
    question costs a line, a wrong yes takes from the family what nobody asked to hide: so yes needs a sign that it is
    the same, and nothing that speaks against it. `text`: the record's, when both are from it."""
    same_words = normalize(one.statement) == normalize(said.statement)
    dated = (said.kind or "").startswith("date")
    told = f"{one.statement}\n{one.value or ''}"
    same_field = one.value is not None and said.value is not None and one.kind == said.kind and (
        _value_key(one.value, one.kind) == _value_key(said.value, said.kind)
        or _same_day(one.value, said.value, one.repeat or said.repeat)
    )  # fmt: skip
    says_it = tells(told, said) or (dated and said.value is not None and _backs(told, said.kind, said.value))
    if not (same_words or same_field or says_it):  # it may say so in other words, or in another language
        return None if said.told_by(one, at_a_guess=True) else False
    if _of_others(box, one, said):
        return None
    same_field = same_field and ":" in (said.kind or "")  # "number" alone may be the rent and the deposit
    same_thing = _same_thing(about, thing)
    mine, its = normalize(said.quote), normalize(one.quote)
    short, long = sorted((mine, its), key=len)
    here = bool(short) and short in long and text.count(short) == 1  # one place, and it is known which
    two = same_thing is not True and _names_two(long, [one.statement, *thing], [said.statement, about or ""])
    if here and not two:  # a reading and a person's turn seldom call a thing alike
        if _labelled(one, said):
            return True
        if _of_one_kind(one, said):  # in two languages nobody sees two things in it, but a name of somebody else
            named = {who for who, name in box.names.items() if called(one.statement, name)}
            return None if named and keeper not in named else True  # one the keeper shares is theirs to keep
    if two or _apart(one, said):
        return None
    if not here:
        return True if same_thing and (same_words or same_field) else None
    if same_thing is False:
        return None
    whole = said.value is None and _within(said.quote, told)  # not by a number and its unit: "1500 euros each"
    if same_words or same_field or (dated and same_thing) or whole:
        return True
    return True if _alike(one, said, [*thing, about or ""]) else None


def _apart(one: Said, said: Said) -> bool:
    """Each names its field, and the names have no word in common: "number:rent" and "number:deposit"."""
    first, second = (_words((fact.kind or "").partition(":")[2]) for fact in (one, said))
    return bool(first and second) and not _share(first, second)


def _of_others(box: ToolBox, one: Said, said: Said) -> bool:
    """Each names a member, and not the same one."""
    first, second = ({name for name in box.names.values() if called(fact.statement, name)} for fact in (one, said))
    return bool(first and second) and not first & second


def _names_two(place: str, one: Sequence[str], other: Sequence[str]) -> bool:
    """That place holds a word that only the one says, and a word that only the other says: "Nora and Pavel go to room
    12"."""
    first, second = ([word for text in texts for word in _words(text)] for texts in (one, other))
    there = _words(place)
    return any(_share([word], first) and not _share([word], second) for word in there) and any(
        _share([word], second) and not _share([word], first) for word in there
    )


def _labelled(one: Said, said: Said) -> bool:
    """The number stands once in that place, and both facts call it by the same word, which is the name of the field in
    one of them: "room 12". Any other word may stand before two numbers: "costs 1500"."""
    value = normalize(said.value or "")
    if (said.kind or "").startswith("date") or not any(ch.isdigit() for ch in value):
        return False
    here = rf"(?<![\w.,:]){re.escape(value)}(?![.,:]?\w)"
    before = re.compile(rf"([^\W\d_]+)[\s№#:]*{here}")

    def label(text: str) -> list[str]:
        return [word for found in before.findall(normalize(text)) for word in _words(found)]

    place = max(one.quote, said.quote, key=len)
    both = [word for word in label(one.statement) if any(_bent(word, its) for its in label(said.statement))]
    fields = [word for fact in (one, said) for word in _words((fact.kind or "").partition(":")[2])]
    return len(re.findall(here, normalize(place))) == 1 and any(_bent(word, field) for word in both for field in fields)


def _of_one_kind(one: Said, said: Said) -> bool:
    """The number stands once in that place, and both facts and the place call it by words for the same kind of thing,
    in whatever languages: "room 7" and "soba 7", or by the name of their field where the words stand apart ("the room
    at the clinic: 7")."""
    value = said.value or said.statement
    number = {found[0].lstrip("0") for found in re.finditer(r"\d+(?:[^\W\d_]\b)?", normalize(value))}
    if (said.kind or "").startswith("date") or len(number) != 1:
        return False
    its, place = number.pop(), normalize(max(one.quote, said.quote, key=len))
    if len(re.findall(rf"(?<![\w.,:])0*{re.escape(its)}(?![.,:]?\w)", place)) != 1:
        return False
    return bool(kinds(place, its) & _kinds(one, its) & _kinds(said, its))


def _kinds(fact: Said, number: str) -> set[str]:
    """What the number is the number of in a fact, by its statement; by its field where that does not say it."""
    field = (fact.kind or "").partition(":")[2]
    mentioned = re.search(rf"(?<![\w.,:])0*{re.escape(number)}(?![.,:]?\w)", normalize(fact.statement))
    named = {kind for word in re.findall(r"\w+", field) for kind in kinds_of(word)}
    return kinds(fact.statement, number) or (named if mentioned else set())


def _alike(one: Said, said: Said, things: Sequence[str]) -> bool:
    """One place of the record may tell two facts of the same number or day: "rent and deposit, 1500 euros each". They
    are one when either says no word that the other has not, besides the number with its unit and what it is about."""
    of = [word for thing in things for word in _words(thing)]
    first, second = (
        [
            word for word in _words(re.sub(r"\d[\d.,:\s-]*\w*", " ", _CURRENCY.sub("", fact.statement)))
            if not _share([word], of)
        ]
        for fact in (one, said)
    )  # fmt: skip
    short, long = sorted((first, second), key=len)
    return bool(short) and all(_share([word], long) for word in short)


def _share(first: Sequence[str], second: Sequence[str]) -> bool:
    """A word in common, a longer one in any of its forms ("car" is no form of "card")."""
    return any(a == b or (min(len(a), len(b)) >= 5 and bool(_forms(a) & _forms(b))) for a in first for b in second)


def _bent(one: str, other: str) -> bool:
    """The same, or with an ending the stems of the two do not tell ("kabinet", "kabinetu"). Only for the name of a
    number: a person's name with an ending is another person's."""
    short, long = sorted((one, other), key=len)
    return _share([one], [other]) or (len(short) >= 5 and long.startswith(short) and len(long) - len(short) <= 2)


def _words(text: str) -> list[str]:
    """All but articles and prepositions: "visit" and "monthly" tell two facts apart, though they name no thing."""
    small = {word for glue in day_glue() for word in glue.split()}
    return [word for word in re.findall(r"[^\W\d_]+", normalize(text)) if len(word) > 2 and word not in small]


def _same_thing(about: str | None, thing: Sequence[str]) -> bool | None:
    """Whether both are about one thing; None: one does not say, or says more ("the car", "the car's insurance")."""
    if about is None or not thing:
        return None
    mine = _words(about)
    if any(normalize(name) == normalize(about) for name in thing):
        return True
    known = [_words(name) for name in thing]
    if any(mine and all(_share([a], its) for a in mine) and all(_share([b], mine) for b in its) and its
           for its in known):  # fmt: skip
        return True
    return None if any(_share(mine, its) for its in known) else False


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


def _hidden(box: ToolBox, caller: Caller) -> list[str]:
    """What this message has hidden, by the stored answers of its calls."""
    answers = [answer for _, answer in one_space._effects(box, caller, "remember")]
    return list(dict.fromkeys(key for answer in answers for key in answer.get(one_space.WAS, {}).get(HID, ())))


def _own_words(box: ToolBox, chat: int, message: int | None, sender: int | None) -> str:
    """Surely their own: no button's text, which the model wrote, and nothing that may be a forward."""
    if box.messages is None or message is None or sender is None:
        return ""
    return box.messages.text(chat, message, sender, strict=True) or ""


def _telegram_id(box: ToolBox, person: str) -> int | None:
    return next((tid for tid, one in box.members.items() if one == person), None)


def hidden_by_word(box: ToolBox, caller: Caller) -> list[str]:
    """The family's facts this message has hidden and that still are, when the person's own words say "only for me"
    (#1071): what a letter asks for is not their word. One word, as "private", may be about something else."""
    phrases = tuple(
        phrase for code in available_locales() for phrase in load_locale(code).private_keywords if " " in phrase
    )
    words = _own_words(box, caller.chat_id, caller.message_id, _telegram_id(box, caller.person_id))
    if not is_private_caption(words, phrases):
        return []
    return [str(row["key"]) for row in _rows(box, _hidden(box, caller)) if row["status"] == "hidden"]


TOOK = "took"  # in `one_space.WAS`: what an item and its reminders for others said before a kept fact was taken out


def took_out(before: Mapping[str, tuple[str, list[str]]]) -> dict[str, Any]:
    return {one_space.WAS: {TOOK: {key: list(one) for key, one in before.items()}}} if before else {}


def puts_back(box: ToolBox, caller: Caller, item: int, one: str, was: str, text: str, people: Sequence[str]) -> bool:
    """#1062: whether this text only gives back what the person had taken out: they said "Put it back" since, the
    family has the fact now, and the item, or this reminder of it (`one`), said just that before, to the same people.
    What went without a question comes back without one. For as long as the answers of the calls are kept."""
    sender = _telegram_id(box, caller.person_id)
    answers = (
        "SELECT e.result, e.done_at, m.chat_id, m.message_id FROM host_tool_effect e "
        "JOIN host_message m ON m.id = e.host_message_id WHERE m.sender_id = ? "
    )
    took = box.conn.execute(
        f"{answers} AND e.tool = 'plan' AND json_extract(e.result, '$.id') = ? "
        "AND json_extract(e.result, ?) IS NOT NULL ORDER BY e.done_at DESC, e.rowid DESC",
        (sender, f"i{item}", f"$.{one_space.WAS}.{TOOK}.{one}"),
    ).fetchall()
    for each in took:
        before, whom = json.loads(each["result"])[one_space.WAS][TOOK][one]
        if normalize(before) != normalize(text):
            continue
        if sorted(whom) != sorted(people):
            return False
        back = box.conn.execute(
            f"{answers} AND e.tool = 'forget' AND e.done_at >= ? "
            "AND json_extract(e.result, '$.status') IN ('restored', 'same')",
            (sender, each["done_at"]),
        ).fetchall()
        keys = [
            str(json.loads(row["result"]).get("item", "")).removeprefix("fact:") for row in back
            if _asked_back(box, int(row["chat_id"]), int(row["message_id"]), sender)
        ]  # fmt: skip
        known = [str(row["key"]) for row in _rows(box, keys) if _family_has_now(box, row)]
        return only_without_one_of(box.conn, known, before, was)  # what was asked for before it last went is over
    return False


def _asked_back(box: ToolBox, chat: int, message: int, sender: int | None) -> bool:
    """They pressed Core's own button, or wrote just what stands on it: else a letter could have it put back."""
    if box.messages is None or sender is None:
        return False
    said = (box.messages.chosen(chat, message, sender), _own_words(box, chat, message, sender))
    labels = {normalize(load_locale(code).text("fact_back_button")) for code in available_locales()}
    return any(normalize(one).strip(" .!") in labels for one in said if one)


def _family_has_now(box: ToolBox, row: sqlite3.Row) -> bool:
    """The fact itself, or the same told since by somebody."""
    if row["space_id"] != "shared" or box.knowledge is None:
        return False
    if row["status"] != "hidden":
        return True
    newer = box.knowledge.newer(row)
    return newer is not None and _value_key(row["field_value"], row["field_kind"]) == _value_key(
        newer["field_value"], newer["field_kind"]
    )


def _one_a_message(box: ToolBox, caller: Caller, found: Found) -> None:
    """The owner's rule for what leaves a list (2026-12-04, 2026-12-22): one fact a message, and a further one only when
    the person's own message names it, so no letter empties the family's memory. The others are asked about."""
    try:
        words = _own_message(box, caller, {}).text
    except ToolRefused:
        words = ""
    own = ["shared", f"personal:{caller.person_id}"]  # what they hold back themselves is on their list
    known = [] if box.knowledge is None else box.knowledge._current(own)
    theirs = [str(row["statement"]) for row in known if row["space_id"] == "shared"]
    named = {
        key for key, one in found.told
        if any(sum(bool(names(word, each)) for each in theirs) <= NAMED_BY_A_WORD
               for word in names(words, one.statement))
    }  # fmt: skip
    free = 0 if box._removed(caller.run_id) or _hidden(box, caller) else 1
    going = [one for one in found.told if one[0] in named]
    going += [one for one in found.told if one[0] not in named][: max(0, free - len(going))]
    found.left = [one for one in found.told if one not in going] + found.left
    found.told = going


def _quoted(facts: Sequence[Known]) -> str:
    return ", ".join(f"“{one.statement}”" for _, one in facts)


def gone(box: ToolBox, found: Found, said: Said) -> str:
    """What the answer says of the family's facts that are hidden, and of those that may tell it still."""
    facts = found.told + found.again
    line = GONE.format(
        said=_quoted(facts), button=box.put_back, items=", then ".join(f"fact:{key}" for key, _ in facts)
    )
    its = " ".join((said.statement, said.quote, said.value or ""))
    line += "" if all(says_all(one.statement, its) for _, one in facts) else REST
    left = listed(found, held=False)
    return line + (LEFT.format(said=left) if left else "") + held_back(found, ".")


def given(box: ToolBox, found: Found) -> str:
    who = " and ".join(box.names.get(one, one) for one in found.givers)
    if found.lost:
        return GIVEN_AND_GONE.format(who=who, items=", ".join(f"fact:{key}" for key in found.lost))
    return GIVEN.format(who=who)


def button(box: ToolBox, caller: Caller, answer: Mapping[str, Any]) -> None:
    """Under the answer of this run, also of one that is given what another run of the message did."""
    if box.answers is not None and caller.message_id is not None and answer.get(one_space.WAS, {}).get(HID):
        box.answers.offer_own(caller.chat_id, caller.message_id, box.put_back, caller.run_id)


def hidden_now(box: ToolBox, caller: Caller, params: Mapping[str, Any]) -> bool:
    """This message has hidden it already: to forget it too is no second removal."""
    return str(params.get("item", "")).removeprefix("fact:") in _hidden(box, caller)


def own_copies(box: ToolBox, caller: Caller, item: str) -> list[str]:
    """The person's own facts of that record that say no more than this one of the family's: with it back, a second copy
    would be called a secret. One an item stands on stays."""
    rows = [row for row in _rows(box, [item.removeprefix("fact:")]) if row["space_id"] == "shared"]
    if box.knowledge is None or not rows or box.knowledge.keeper(item) != caller.person_id:
        return []
    row, record = rows[0], str(rows[0]["source_evidence_id"])
    its, text = _said(row), _text(box, record)
    known = " ".join((its.statement, its.quote, its.value or ""))
    own = _rows(box, [key for key, _ in box.knowledge.said_of(record, f"personal:{caller.person_id}")])
    return [
        str(one["key"]) for one in own
        if _is_it(box, its, _called(row), _said(one), one["about"], text, caller.person_id)
        and says_all(one["statement"], known)
        and box.conn.execute("SELECT 1 FROM item WHERE fact_key = ?", (one["key"],)).fetchone() is None
    ]  # fmt: skip


def same_value(box: ToolBox, item: str, newer: sqlite3.Row) -> bool:
    """Whether the family's value now is the one that was hidden."""
    its = [_said(row) for row in _rows(box, [item.removeprefix("fact:")])]
    return bool(its) and _value_key(its[0].value, its[0].kind) == _value_key(newer["field_value"], newer["field_kind"])
