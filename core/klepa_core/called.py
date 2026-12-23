"""#786: whether a person's own words name a member of the family. A family says a name in its cases, by its short
forms, and in either script ("Daria" in the config, "to Dasha" in Cyrillic in the chat), so each locale lists the short
names that go together and the endings a name takes. Whole words are compared, never beginnings: a word that only
starts like a name names nobody."""

from __future__ import annotations

import functools
import re
import unicodedata

from .locale import all_words, common_words, month_words, name_endings, short_names
from .search import fold, has_cyrillic, plain

SHORTEST = 3  # letters of a name's form, in its own script
SHORTEST_ACROSS = 4  # and in the other one, where more words look alike
NO_VOWEL = "-"  # the endings of a name that loses no letter
# one sound's spellings in Latin letters, as people and passports write a Cyrillic name
_SPELT = (("sh", "s"), ("zh", "z"), ("kh", "h"), ("ch", "c"), ("ts", "c"), ("x", "ks"), ("w", "v"), ("y", "i"),
          ("j", "i"))  # fmt: skip


def _words(text: str) -> list[str]:
    """The text's words, folded: lower case, Latin letters without their marks, Cyrillic ones as they are."""
    folded = fold(unicodedata.normalize("NFC", text)).casefold()
    return [word if has_cyrillic(word) else plain(word) for word in re.findall(r"[^\W\d_]+", folded)]


def _sound(word: str) -> str:
    """The word in one spelling, whatever its script."""
    text = plain(word)
    for spelt, sound in _SPELT:
        text = text.replace(spelt, sound)
    return re.sub(r"(.)\1+", r"\1", text)


def _forms(name: str) -> set[str]:
    """The name and what it becomes with each ending its last letter takes."""
    endings = name_endings()
    if name[-1] in endings:
        return {name, *(name[:-1] + ending for ending in endings[name[-1]])}
    return {name, *(name + ending for ending in endings.get(NO_VOWEL, ()))}


@functools.cache
def _groups() -> tuple[tuple[str, ...], ...]:
    return tuple(tuple(_words(group)) for group in short_names())


@functools.cache
def _forms_of(name: str) -> tuple[frozenset[str], frozenset[str]]:
    """Every form of a member's name: as written, and by sound for words of the other script."""
    own = _words(name)
    sounds = {_sound(word) for word in own}
    known = {word for group in _groups() if any(_sound(word) in sounds for word in group) for word in group}
    nobody = common_words() | month_words().keys()
    forms = {form for word in {*own, *known} if len(word) >= SHORTEST for form in _forms(word)}
    forms = {form for form in forms if len(form) >= SHORTEST and form not in nobody}
    return frozenset(forms), frozenset(
        f"{int(has_cyrillic(form))}{_sound(form)}" for form in forms if len(_sound(form)) >= SHORTEST_ACROSS
    )


def called(said: str, name: str) -> bool:
    """Whether what was said names this member."""
    written, sounding = _forms_of(name)
    nobody = common_words() | month_words().keys()
    return any(
        word in written or f"{int(not has_cyrillic(word))}{_sound(word)}" in sounding
        for word in _words(said)
        if word not in nobody
    )


def called_all(said: str) -> bool:
    """Whether what was said asks for everyone of the family ("remind us"): by a phrase, for "us" alone says less."""
    spoken = f" {' '.join(_words(said))} "
    return any(f" {' '.join(_words(phrase))} " in spoken for phrase in all_words())
