"""Old things that fit what is near (#638): Core's part, without a model.

Everything a person may see of what they and the family once said, however old, is measured against the plans of the
next weeks: by its own words, and by the words a run wrote beside it on when it would matter. Up to forty go to the
small step that picks. What is about somebody's health, and a paper that runs out, goes there besides, whatever words
the plan uses (#1229): they matter most, and share the fewest words with it.
"""

from __future__ import annotations

import functools
import hashlib
import json
import math
import re
import sqlite3
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from ..daynotes import DayNotes
from ..locale import common_words, day_glue, little_words, month_words, weekday_words
from ..originals import stems
from .near import EXPIRY, Near
from .own import Own, Seen

OLD_DAYS = 7  # what is younger stands in the picture anyway
MOST = 40
ALWAYS_MOST = 20  # besides, of health and of papers that run out: they take no place from the others
PAPER_DAYS = 365  # how far ahead the end of one counts
HEALTH, PAPER = "health", "paper"
PLACE = "place"  # where somebody lives or stays: for `places.py`, and tied to no plan
AGAIN_DAYS = 30  # before a remark that was told or left beside a plan is laid there again
_WORD = re.compile(r"\w+")


@dataclass(frozen=True)
class Remark:
    kind: str  # "note" or "fact"
    ref: str
    text: str
    said_on: date
    by: str = ""  # the member who said it; nobody: Core read it in a paper
    kind_of: str = ""  # HEALTH or PAPER, when Core knows it by itself; else the words beside it may say so

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.ref}"


def remarks(own: Own, days: DayNotes, person: str, today: date) -> list[Remark]:
    """What of theirs may be laid into a picture in words: nothing kept or secret, for that would stand there without
    the mark. The oldest first."""
    last = today - timedelta(days=OLD_DAYS)
    found = [Remark("note", one.ref, one.text, one.day, person) for one in days.standing(person) if one.day < last]
    found = [one for one in found if not own.kept(person, one.text)]
    for row in own.facts(person):
        day = datetime.fromtimestamp(float(row["created_at"]), days.zone).date()
        if day < last and (seen := own.fact(person, row)) is not None and seen.own:
            ends = PAPER if _ends(row, today) is not None else ""
            found.append(Remark("fact", str(row["key"]), seen.text, day, str(row["created_by"]), ends))
    return sorted(found, key=lambda one: (one.said_on, one.key))


def _ends(row: sqlite3.Row, today: date) -> date | None:
    """The day on which what this fact is of runs out, when that is within a year."""
    if not EXPIRY.match(str(row["field_kind"])):
        return None
    try:
        day = date.fromisoformat(str(row["field_value"]))
    except ValueError:
        return None
    return day if today <= day <= today + timedelta(days=PAPER_DAYS) else None


def papers(own: Own, person: str, today: date, zone: ZoneInfo) -> list[Remark]:
    """The papers that run out within a year, as fields: a name Klepa knows and the day. What somebody told of one in
    their own words is among the `remarks`."""
    found = []
    for row in own.facts(person, "f.field_kind LIKE 'date:%'"):
        day, name = _ends(row, today), own.name(row)
        if day is None or name is None or (seen := own.fact(person, row)) is None or seen.own:
            continue
        # of a paper's fact only its name is shown: "valid until", as another fact may say too, gives nothing away
        if not (own.kept(person, name) if row["source_kind"] == "record" else seen.kept):
            said = datetime.fromtimestamp(float(row["created_at"]), zone).date()
            found.append(Remark("fact", str(row["key"]), f"{name} runs out on {day}", said, kind_of=PAPER))
    return found


# ---- the measure -----------------------------------------------------------------------------------------------------
def _plain(word: str) -> str:
    return word.casefold().replace("\u0451", "\u0435")


@functools.cache
def _everyday() -> frozenset[str]:
    """Words that stand in every other remark and tie it to nothing."""
    words = common_words() | little_words() | day_glue() | month_words().keys() | weekday_words()
    return frozenset(map(_plain, words))


def telling(text: str) -> frozenset[str]:
    """The words that may tie a remark to a plan, by their beginnings as the search takes them. Everyday words go as
    whole ones: by its beginning "help" would take "Helga" with it."""
    words = [word for word in map(_plain, _WORD.findall(text)) if word not in _everyday() and len(word) > 2]
    return frozenset(stem for word in words if not word.isdigit() for stem in stems(word))


def named(kind: str, words: str) -> str:
    """The words beside a remark with the kind it is of, as they are kept; `_kind_and_words` takes them apart."""
    return f"{kind}: {words}".strip()


def _kind_and_words(kept: str) -> tuple[str, str]:
    kind, there, words = kept.partition(":")  # nothing else in the words has a colon
    return (kind, words) if there else ("", kept)


def kind_beside(kept: str) -> str:
    return _kind_and_words(kept)[0]


def stands_first(one: Remark, when: Mapping[str, str]) -> bool:
    """It is about somebody's health, or a paper that runs out."""
    return bool(one.kind_of) or kind_beside(when.get(one.key, "")) in (HEALTH, PAPER)


def candidates(
    found: Sequence[Remark],
    when: Mapping[str, str],
    near: Sequence[Seen],
    most: int = MOST,
    resting: Collection[tuple[str, str]] = frozenset(),
) -> list[tuple[Remark, str]]:
    """The remarks that share a word with a plan, each with the plan it fits best; the rarer the word among the remarks,
    the higher. Those on health and on papers that run out need no such word: they have places of their own, the ones
    that fit by their words first and then the newest. `when`: the words on when each would matter, by its key;
    `resting`: the pairs of a remark and a plan that are not to come again yet, by their keys."""
    beside = {one.key: _kind_and_words(when.get(one.key, "")) for one in found}
    its = [telling(f"{one.text} {beside[one.key][1]}") for one in found]
    often = Counter(stem for words in its for stem in words)
    plans = [(plan.key, telling(plan.text) if plan.own else frozenset()) for plan in near if not plan.kept]
    always, others = [], []
    for one, words in zip(found, its, strict=True):
        free = [(key, words & plan) for key, plan in plans if (one.key, key) not in resting]
        fits = [
            (math.fsum(math.log(len(found) / often[stem]) for stem in sorted(both)), key) for key, both in free if both
        ]
        score, key = max(fits, default=(-1.0, min((key for key, _ in free), default="")))
        if key and stands_first(one, when):
            always.append((-score, -one.said_on.toordinal(), one.key, one, key))
        elif fits:
            others.append((-score, 0, one.key, one, key))
    always.sort(key=lambda entry: entry[:3])
    first, rest = always[:ALWAYS_MOST], [entry for entry in always[ALWAYS_MOST:] if entry[0] <= 0]
    others = sorted([*others, *rest], key=lambda entry: (entry[0], entry[2]))[:most]
    chosen = sorted([*first, *others], key=lambda entry: (entry[0], entry[2]))
    return [(one, key) for *_, one, key in chosen]


# ---- what was laid beside a plan before ------------------------------------------------------------------------------
def plan_sha(plan: Near) -> str:
    """The plan as it stands: with another text or day a remark may be laid beside it once more."""
    until = None if plan.until is None else plan.until.isoformat()
    day = None if plan.how == "open" else plan.day.isoformat()
    said = json.dumps([plan.seen.text, day, plan.hour, until], ensure_ascii=False)
    return hashlib.sha256(said.encode()).hexdigest()


def resting(conn: sqlite3.Connection, person: str, near: Sequence[Near], now: float) -> set[tuple[str, str]]:
    """The pairs, by their keys, that were told or left in the last weeks, while the plan is as it was."""
    shas = {plan.seen.key: plan_sha(plan) for plan in near}
    rows = conn.execute(
        "SELECT * FROM round_pick WHERE person_id = ? AND state IN ('told', 'left') AND at >= ?",
        (person, now - AGAIN_DAYS * 86400),
    )
    return {(f"{row['kind']}:{row['ref']}", row["plan"]) for row in rows if shas.get(row["plan"]) == row["plan_sha"]}


def not_again(
    conn: sqlite3.Connection, person: str, pairs: Collection[tuple[Remark, str]], near: Sequence[Near], now: float
) -> list[tuple[Remark, str]]:
    over = resting(conn, person, near, now)
    return [(one, key) for one, key in pairs if (one.key, key) not in over]
