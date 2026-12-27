"""#1104: whether something about to be the family's is what a person keeps to themselves: the one rule every door asks.
What the family's memory has already is held back by nobody."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from ..knowledge import KeptOf, Said, _same_day, _value_key
from ..still_says import another_part, says_all, tells
from . import one_space

if TYPE_CHECKING:
    from .tools import ToolBox


def holds(box: ToolBox, said: Said, about: str | None, kept: Sequence[KeptOf], *, reading: bool) -> KeptOf | None:
    """The first of these that a new fact of their source tells. A reading has nobody to ask, so the same value at
    another place of the paper is enough for it; in a person's turn another part of the same sentence goes through."""
    for one in kept:
        if not (one.said.told_by(said, at_a_guess=reading)
                or any(tells(text, one.said) for text in (said.statement, said.quote))):  # fmt: skip
            continue
        if one_space.family_has(box, one.said, None) is not None:
            continue
        if not reading and (
            another_part(said, one.said, box.names.values()) or one_space.family_has(box, said, about) is not None
        ):
            continue
        return one
    return None


def open_what_it_says(box: ToolBox, person: str, said: Said) -> list[str]:
    """By their own word the family has this now: what they kept of it is open, forgotten too. It is open when the new
    fact says all of it as it stands, or tells it with the same value. The statements of those it only touches."""
    if box.knowledge is None:
        return []
    known, open_now, left = " ".join((said.statement, said.quote, said.value or "")), [], []
    for one in box.knowledge.kept_by(person):
        its = one.said
        if another_part(said, its, box.names.values()):
            continue  # "tell everyone: the guests come on 14 March", and the operation of that day stays theirs
        same = its.value is not None and said.value is not None and (
            _value_key(its.value, its.kind) == _value_key(said.value, said.kind)
            or _same_day(its.value, said.value, its.repeat or said.repeat)
        )  # fmt: skip
        told = its.told_by(said, at_a_guess=False)
        if says_all(its.statement, known) or (told and same):
            open_now.append(one.key)
        elif told:
            left.append(its.statement)
    box.knowledge.open_kept(person, open_now)
    return left
