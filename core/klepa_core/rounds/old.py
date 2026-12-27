"""Old things that fit what is near (#638): Core's part, without a model.

Everything a person may see of what they and the family once said, however old, is measured against the plans of the
next weeks: by its own words, and by the words a run wrote beside it on when it would matter. Up to forty go to the
small step that picks.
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

from ..daynotes import DayNotes
from ..locale import common_words, day_glue, little_words, month_words, weekday_words
from ..originals import stems
from .near import Near
from .own import Own, Seen

OLD_DAYS = 7  # what is younger stands in the picture anyway
MOST = 40
AGAIN_DAYS = 30  # before a remark that was told or left beside a plan is laid there again
_WORD = re.compile(r"\w+")


@dataclass(frozen=True)
class Remark:
    kind: str  # "note" or "fact"
    ref: str
    text: str
    said_on: date
    by: str = ""  # the member who said it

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
            found.append(Remark("fact", str(row["key"]), seen.text, day, str(row["created_by"])))
    return sorted(found, key=lambda one: (one.said_on, one.key))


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


def candidates(
    found: Sequence[Remark], when: Mapping[str, str], near: Sequence[Seen], most: int = MOST
) -> list[tuple[Remark, str]]:
    """The remarks that share a word with a plan, each with the plan it fits best; the rarer the word among the remarks,
    the higher. `when`: the words on when each would matter, by its key."""
    its = [telling(f"{one.text} {when.get(one.key, '')}") for one in found]
    often = Counter(stem for words in its for stem in words)
    plans = [(plan.key, telling(plan.text)) for plan in near if plan.own]
    scored = []
    for one, words in zip(found, its, strict=True):
        best = max(
            ((math.fsum(math.log(len(found) / often[stem]) for stem in sorted(words & plan)), key)
             for key, plan in plans if words & plan),
            default=None,
        )  # fmt: skip
        if best is not None:
            scored.append((-best[0], one.key, one, best[1]))
    return [(one, key) for *_, one, key in sorted(scored, key=lambda entry: entry[:2])[:most]]


# ---- what was laid beside a plan before ------------------------------------------------------------------------------
def plan_sha(plan: Near) -> str:
    """The plan as it stands: with another text or day a remark may be laid beside it once more."""
    until = None if plan.until is None else plan.until.isoformat()
    day = None if plan.how == "open" else plan.day.isoformat()
    said = json.dumps([plan.seen.text, day, plan.hour, until], ensure_ascii=False)
    return hashlib.sha256(said.encode()).hexdigest()


def not_again(
    conn: sqlite3.Connection, person: str, pairs: Collection[tuple[Remark, str]], near: Sequence[Near], now: float
) -> list[tuple[Remark, str]]:
    """Without the pairs that were told or left in the last weeks, while the plan is as it was."""
    shas = {plan.seen.key: plan_sha(plan) for plan in near}
    over = {
        (row["kind"], row["ref"], row["plan"], row["plan_sha"])
        for row in conn.execute(
            "SELECT * FROM round_pick WHERE person_id = ? AND state IN ('told', 'left') AND at >= ?",
            (person, now - AGAIN_DAYS * 86400),
        )
    }
    return [(one, key) for one, key in pairs if (one.kind, one.ref, key, shas.get(key)) not in over]
