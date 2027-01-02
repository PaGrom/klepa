"""Whose week and month summaries tell a thing (#1241). `item.in_summary` holds for everybody; a row of `item_summary`
is a word about one member, and it counts before that. Only summaries ask here: a question, the thing's papers, its
reminders and its morning line go on as they are."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Collection, Mapping, Sequence

from . import matters
from .locale import month_words
from .recurrence import Rule

# of an item i, for one person (one parameter)
TOLD = "COALESCE((SELECT s.told FROM item_summary s WHERE s.item_id = i.id AND s.person_id = ?), i.in_summary) = 1"


def told_to(conn: sqlite3.Connection, item: int, person: str) -> bool:
    return bool(conn.execute(f"SELECT {TOLD} FROM item i WHERE i.id = ?", (person, item)).fetchone()[0])


def kept_out_by(conn: sqlite3.Connection, item: int, person: str) -> str | None:
    """Who else took it out of this person's summaries, if somebody did."""
    row = conn.execute(
        "SELECT by_person FROM item_summary WHERE item_id = ? AND person_id = ? AND told = 0 "
        "AND by_person != person_id",
        (item, person),
    ).fetchone()
    return None if row is None else str(row[0])


def on_whom(
    conn: sqlite3.Connection, item: sqlite3.Row, owner: str, waiting: Collection[str] = ()
) -> str | None:  # fmt: skip
    """The one person the thing is on, who may say it for the others too: the one a bill's morning line asks, else the
    only one its reminders are for (also those that came already; of a thing that repeats those that still come, if any
    do, for whom it reminded last year says nothing), else who planned it, or for a paper's repeating bill of the
    family's the owner. Of several, nobody. `waiting`: whom those are for that were asked for and wait for a press
    (`Reminders.waiting`); they count as set (#1243)."""
    if item["nudge"]:
        return matters.bill_person(item, owner)
    if reminded := _reminded(conn, item) | set(waiting):
        return reminded.pop() if len(reminded) == 1 else None
    space = str(item["space_id"])
    if space.startswith("personal:"):
        return space.removeprefix("personal:")
    if item["source"] == "person":
        return str(item["created_by"])
    return owner if _repeats(item) and item["kind"] == "due" else None


def _repeats(item: sqlite3.Row) -> bool:
    return item["rule"] is not None and Rule.from_json(str(item["rule"])).kind != "once"


def _reminded(conn: sqlite3.Connection, item: sqlite3.Row) -> set[str]:
    rows = conn.execute(
        "SELECT r.recipients, r.state = 'active' OR EXISTS (SELECT 1 FROM reminder_firing f WHERE f.reminder_id = r.id "
        f"AND f.next_repeat_at IS NOT NULL AND {matters.FIRING_OPEN}) AS comes "
        "FROM reminder r WHERE r.item_id = ? AND r.state != 'cancelled'",
        (item["id"],),
    ).fetchall()
    if _repeats(item) and any(row["comes"] for row in rows):  # also one that came and comes again until its ✅ (#1243)
        rows = [row for row in rows if row["comes"]]
    return {person for row in rows for person in json.loads(row["recipients"])}


def others_alone(
    conn: sqlite3.Connection, item: sqlite3.Row, person: str, owner: str, members: Collection[str]
) -> tuple[str, ...]:
    """Whom alone the thing reminds, a bill by its morning line, when this person is none of them (#1282). Nobody when
    it reminds this person too, or no member at all."""
    reminded = _reminded(conn, item) | ({matters.bill_person(item, owner)} if item["nudge"] else set())
    return () if person in reminded else tuple(sorted(reminded.intersection(members)))


# In what the model reads and writes of a summary no other member is named (#1282): each has a place there, and Core
# puts the name in as the text goes out.
_PLACE = re.compile(r"(?<!\w)\{who[1-9]\d*\}(?![\w{]|[-\u2010\u2011]\w)")
_BEFORE_PLACE = re.compile(r"(\w+)\s+\{who[1-9]")
_NO_PLACE = re.compile(r"\{\s*who|\bwho\d", re.IGNORECASE)


def places(people: Collection[str]) -> dict[str, str]:
    return {person: f"{{who{n}}}" for n, person in enumerate(sorted(people), 1)}


def misplaced(text: str, given: Collection[str], before: Collection[str] = ()) -> bool:
    """Whether a place is written in another way than it was given, or after a word that gives a name another form
    (`before`, the language's own): no name could be put there."""
    if any(found.lower() in before for found in _BEFORE_PLACE.findall(text)):
        return True
    return any(found not in given for found in _PLACE.findall(text)) or bool(_NO_PLACE.search(_PLACE.sub("", text)))


def put_in(text: str, names: Mapping[str, str]) -> str:
    """`names`: by their places."""
    return _PLACE.sub(lambda found: names.get(found[0], found[0]), text)


def as_sent(conn: sqlite3.Connection, key: str, text: str) -> str:
    """A message of Core's as a later turn may read it: of a summary, without the names that Core put in."""
    kind, _, number = key.partition(":")
    if kind != "week_summary":
        return text
    row = conn.execute("SELECT COALESCE(text, template) FROM week_summary WHERE id = ?", (number,)).fetchone()
    if row is None or not _PLACE.search(str(row[0])):
        return text
    return _PLACE.sub("another member", str(row[0]))


def say(
    conn: sqlite3.Connection, item: int, speaker: str, people: Sequence[str], told: bool, now: float, *,
    everybody: bool, decides: bool,
) -> list[str]:  # fmt: skip
    """A person's word that these people's summaries are to tell the thing or not. Whom it changed nothing for, because
    only they can say so: a member decides for themself, and that counts before anybody else's word. One who decides for
    nobody else hears it of every other, however it stands with them: else they would hear what those chose."""
    own = {
        str(row["person_id"]): bool(row["told"])
        for row in conn.execute("SELECT * FROM item_summary WHERE item_id = ? AND by_person = person_id", (item,))
        if row["person_id"] != speaker
    }
    if everybody and decides:  # the others' own words about themselves stay, the speaker's own earlier one does not
        conn.execute("UPDATE item SET in_summary = ?, updated_at = ? WHERE id = ?", (int(told), now, item))
        conn.execute(
            "DELETE FROM item_summary WHERE item_id = ? AND (by_person != person_id OR person_id = ?)", (item, speaker)
        )
        return [person for person in people if own.get(person, told) != told]
    left = []
    for person in people:
        if person == speaker or (decides and person not in own):
            conn.execute(
                "INSERT INTO item_summary(item_id, person_id, told, by_person, at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(item_id, person_id) DO UPDATE SET told = excluded.told, by_person = excluded.by_person, "
                "at = excluded.at",
                (item, person, int(told), speaker, now),
            )
        elif not decides or own[person] != told:
            left.append(person)
    return left


def paid_by(conn: sqlite3.Connection, item: int, person: str, now: float) -> None:
    """Who takes a bill over (#1250) has it in their summaries, whatever others said of those; their own word stays."""
    conn.execute("DELETE FROM item_summary WHERE item_id = ? AND person_id = ? AND by_person != ?",
                 (item, person, person))  # fmt: skip
    own = conn.execute("SELECT 1 FROM item_summary WHERE item_id = ? AND person_id = ?", (item, person)).fetchone()
    if own is None and not told_to(conn, item, person):
        say(conn, item, person, [person], True, now, everybody=False, decides=False)


def falls_back(conn: sqlite3.Connection, item: int, owner: str, members: Collection[str], now: float) -> str:
    """A bill that somebody had taken over goes back, and into the summaries of whose it is now."""
    person = matters.give_back(conn, item, owner, members, now)
    if person in members:
        paid_by(conn, item, person, now)
    return person


def left_behind(conn: sqlite3.Connection, members: Collection[str], owner: str, now: float) -> None:
    """The bills of one who is a member no more are somebody's all the same (#1250)."""
    for row in conn.execute(
        "SELECT * FROM item WHERE space_id = 'shared' AND (nudge = 1 OR payer IS NOT NULL)"
    ).fetchall():
        payer = matters.bill_person(row, owner)
        if payer not in members and (row["payer"] is not None or matters.item_visible(conn, owner, row)):
            falls_back(conn, int(row["id"]), owner, members, now)


def _words(text: str, months: Collection[str]) -> list[str]:
    return [word for word in re.findall(r"[^\W\d_]+", text.casefold()) if word not in months]


def as_the_one_before(conn: sqlite3.Connection, item: int) -> bool:
    """A new thing to be paid keeps who pays it (#1250) and what was said of the last one of the same name in the same
    matter ("Internet (December)", "Internet, January"), also when that one is over. Other words take nothing over:
    rather shown once too often than hidden unasked. Whether there was such a one."""
    new = conn.execute("SELECT * FROM item WHERE id = ?", (item,)).fetchone()
    months = month_words().keys()
    name = _words(str(new["text"]), months)
    if new["matter_id"] is None or new["kind"] != "due" or not name:
        return False
    for old in conn.execute(
        "SELECT * FROM item WHERE matter_id = ? AND kind = 'due' AND space_id = ? AND id < ? ORDER BY id DESC",
        (new["matter_id"], new["space_id"], item),
    ).fetchall():
        if _words(str(old["text"]), months) == name:
            conn.execute(
                "UPDATE item SET in_summary = ?, payer = ? WHERE id = ?", (old["in_summary"], old["payer"], item)
            )
            conn.execute(
                "INSERT INTO item_summary(item_id, person_id, told, by_person, at) "
                "SELECT ?, person_id, told, by_person, at FROM item_summary WHERE item_id = ?",
                (item, old["id"]),
            )
            return True
    return False
