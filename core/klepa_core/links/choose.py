"""Which lines of a long page its reader gets with a question (#1125): the beginning, then those that share words with
the question, then those with a price or a day, for a question in another language shares no word with them; each with
the lines beside it, which say what it is the price of. What room is left goes to the page from its top."""

from __future__ import annotations

import re
from collections.abc import Sequence

from ..locale import common_words, little_words, month_words
from ..payments import names_money
from ..rounds.own import bare, said_as
from ..still_says import _forms

BEGINNING = 3000  # characters: on every page that shows a price the first one stood within these
BESIDE = (0, 1, -1, 2, -2)
MOST_ASKED = 12  # words of the question: each is held against every word of the page
GAP = "\u2026"
_WORD = re.compile(r"\w+")
_DAY = re.compile(r"(?<![\d.,])(?:\d{4}-\d\d-\d\d|\d{1,2}[./]\d{1,2}[./](?:\d{4}|\d\d)?)(?!\d)")


def chosen(lines: Sequence[str], question: str, most: int) -> list[str]:
    """In the page's order, `most` characters at most, with a mark where something is left out."""
    if sum(len(line) + 1 for line in lines) <= most:
        return list(lines)
    taken, left = set[int](), most

    def take(at: int) -> bool:
        nonlocal left
        if at in taken or not 0 <= at < len(lines):
            return True
        if (costs := len(lines[at]) + 3) > left:  # with its end, and a mark that may stand beside it
            return False
        taken.add(at)
        left -= costs
        return True

    read = 0
    for at, line in enumerate(lines):
        read += len(line)
        if read > BEGINNING or not take(at):
            break
    for at in _about(lines, question):
        for beside in BESIDE:
            take(at + beside)
    for at, line in enumerate(lines):
        if names_money(line) or _names_a_day(line):
            for beside in BESIDE[:3]:
                take(at + beside)
    for at in range(len(lines)):
        if not take(at):
            break
    found, before = list[str](), -1
    for at in sorted(taken):
        found += [GAP, lines[at]] if at > before + 1 else [lines[at]]
        before = at
    return [*found, GAP] if before < len(lines) - 1 else found


def _about(lines: Sequence[str], question: str) -> list[int]:
    """The lines with words of the question, in any form; those first whose words stand in few others."""
    asked = _words(question) - little_words()
    asked = {
        bare(word) for word in sorted(asked - common_words() or asked, key=lambda word: (-len(word), word))[:MOST_ASKED]
    }
    where: dict[str, list[int]] = {}
    for at, line in enumerate(lines):
        for word in _words(line):
            where.setdefault(bare(word), []).append(at)
    worth: dict[int, float] = {}
    # `said_as` holds only for words with a form in common or the same three letters first: no other pair is asked of it
    of_page, of_asked = {word: _forms(word) for word in where}, {word: _forms(word) for word in asked}
    for one in asked:
        near = (word for word in where if word[:3] == one[:3] or not of_page[word].isdisjoint(of_asked[one]))
        there = {at for word in near if said_as(word, one) for at in where[word]}
        for at in there:
            worth[at] = worth.get(at, 0.0) + 1 / len(there)
    return sorted(worth, key=lambda at: (-worth[at], at))


def _words(text: str) -> set[str]:
    return {word for word in _WORD.findall(text.casefold()) if len(word) > 2 or word.isdigit()}


def _names_a_day(line: str) -> bool:
    if _DAY.search(line):
        return True
    return any(char.isdigit() for char in line) and not month_words().keys().isdisjoint(_WORD.findall(line.casefold()))
