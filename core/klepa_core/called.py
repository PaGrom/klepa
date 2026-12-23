"""#786: whether a person's own words ask for a reminder for a member of the family. A family says a name in its cases,
by its short forms, and in either script ("Daria" in the config, "to Dasha" in Cyrillic in the chat), so each locale
lists the short names that go together and the endings a name takes. Whole words are compared, never beginnings. A miss
only costs a button and a false match may let a document set a reminder alone, so in doubt nobody is named: a form that
is an everyday word too ("doubtful") counts only with a capital letter inside a sentence."""

from __future__ import annotations

import functools
import re
import unicodedata
from collections.abc import Sequence
from typing import NamedTuple

from .locale import available_locales, common_words, load_locale, month_words
from .search import fold, has_cyrillic, plain

SHORTEST = 3  # letters of a name's form, in its own script
SHORTEST_ACROSS = 4  # and in the other one, where more words look alike
KEPT = "-"  # the endings of a name that keeps its last letter
# one sound's spellings in Latin letters, as people and passports write a Cyrillic name
_SPELT = (("sh", "s"), ("zh", "z"), ("kh", "h"), ("ch", "c"), ("ts", "c"), ("x", "ks"), ("w", "v"), ("y", "i"),
          ("j", "i"))  # fmt: skip
_LINK = re.compile(r"\S*(?:://|@|www\.)\S*|\b[\w-]+\.[a-z]{2,}\b\S*", re.ASCII)  # an address names nobody
# a full stop inside a sentence ("e.g. about") ends none: what follows one begins with no small letter and no digit
_SENTENCE = re.compile(r"(?<=[!?])\s+|(?<=[.\u2026])\s+(?![^\W\d_A-Z\u0400-\u042f]|\d)")
_TOKEN = re.compile(r"[^\W\d_]+|[,:;()\u2013\u2014]|(?<=\s)-(?=\s)")
_WORD = re.compile(r"[^\W\d_]+")
_INSIDE = re.compile(
    r"[\w,;)\"'\u00bb\u201d\u2019-]\s*[\"'(\u00ab\u201c\u201e\u2018]?$"
)  # what stands before a word inside a sentence


class _Forms(NamedTuple):
    written: frozenset[str]  # every form, in its own script
    bases: frozenset[str]  # the names themselves, by sound: for a Latin word against a Cyrillic name
    cases: frozenset[str]  # every form of a Latin name, by sound: for a Cyrillic word
    names: frozenset[str]  # the names themselves in no case, by sound: for one given alone


def _folded(text: str) -> str:
    """Lower case, Latin letters without their marks, Cyrillic ones as they are."""
    folded = fold(unicodedata.normalize("NFC", text)).casefold()
    return folded if has_cyrillic(folded) else plain(folded)


def _words(text: str) -> list[str]:
    return [_folded(word) for word in _WORD.findall(unicodedata.normalize("NFC", text))]


def _sound(word: str) -> str:
    """The word in one spelling, whatever its script."""
    text = plain(word)
    for spelt, sound in _SPELT:
        text = text.replace(spelt, sound)
    return re.sub(r"(.)\1+", r"\1", text)


def _forms(name: str, code: str) -> set[str]:
    """The name and its cases in that language: by its longest ending the locale lists."""
    endings = load_locale(code).name_endings
    for size in (2, 1):
        if len(name) > size and name[-size:] in endings:
            return {name, *(name[:-1] + ending for ending in endings[name[-size:]])}
    alike = [ending for ending in endings.get(KEPT, ()) if has_cyrillic(ending) == has_cyrillic(name)]
    return {name, *(name + ending for ending in alike)}


@functools.cache
def _groups() -> tuple[tuple[str, tuple[str, ...]], ...]:
    return tuple((code, tuple(_words(group))) for code in available_locales()
                 for group in load_locale(code).short_names)  # fmt: skip


@functools.cache
def _doubtful() -> frozenset[str]:
    return frozenset(_folded(word) for code in available_locales() for word in load_locale(code).doubtful)


@functools.cache
def _nobody() -> frozenset[str]:
    return frozenset(common_words() | month_words().keys()) - _doubtful()


@functools.cache
def _everyone() -> tuple[str, ...]:
    return tuple(f" {' '.join(_words(said))} " for code in available_locales() for said in load_locale(code).everyone)


@functools.cache
def _asking() -> tuple[str, ...]:
    return tuple(_folded(word) for code in available_locales() for word in load_locale(code).asking)


@functools.cache
def _forms_of(name: str) -> _Forms:
    """What a member of this name is called. In a name of several words one that is a known first name stands alone;
    else its first word does, so a surname the family shares names nobody."""
    own = _words(name)
    sounds = {_sound(word) for word in own}
    known = [(code, group) for code, group in _groups() if sounds & {_sound(word) for word in group}]
    listed = {_sound(word) for _, group in known for word in group}
    bases = {word for word in own if _sound(word) in listed} or set(own[:1])
    forms = {word: {word} for word in bases}
    for code, group in known:
        for word in group:
            forms.setdefault(word, set()).update(_forms(word, code))
    if not known:  # a name no locale lists: any language of its script may bend it
        for word in bases:
            forms[word].update(*(_forms(word, code) for code in available_locales()))
    written = {form for those in forms.values() for form in those if len(form) >= SHORTEST and form not in _nobody()}
    return _Forms(
        frozenset(written),
        frozenset(_sound(word) for word in forms if word in written and has_cyrillic(word)),
        frozenset(_sound(form) for form in written if not has_cyrillic(form)),
        frozenset(_sound(word) for word in forms),
    )


def _unlinked(said: str) -> str:
    return _LINK.sub(" ", unicodedata.normalize("NFC", said))


def called(said: str, name: str) -> bool:
    """Whether what was said names this member."""
    forms = _forms_of(name)
    text = _unlinked(said)
    for found in _WORD.finditer(text):
        word = _folded(found.group())
        if word in _nobody():
            continue
        across = forms.cases if has_cyrillic(word) else forms.bases
        if word not in forms.written and (len(_sound(word)) < SHORTEST_ACROSS or _sound(word) not in across):
            continue
        capital = found.group()[0].isupper() and not found.group().isupper()  # a whole word shouted tells nothing
        if word not in _doubtful() or (capital and _INSIDE.search(text[: found.start()])):
            return True
    return False


def is_name_of(given: str, name: str) -> bool:
    """Whether a name given alone, not in a sentence, is this member's, as written or a short form, in either script.
    Never by its cases: "Aleksandra" is a woman's name as well as a case of "Aleksandar". Nothing else may stand beside
    it but the rest of their name, so neither "Kate Jones" nor "Kate's aunt" is Kate Smith."""
    names, rest = _forms_of(name).names, {_sound(word) for word in _words(name)}
    sounds = [_sound(word) for word in _words(given)]
    return any(sound in names for sound in sounds) and all(sound in names or sound in rest for sound in sounds)


def called_all(said: str) -> bool:
    """Whether what was said asks for everyone of the family ("remind us"): by a phrase, for "us" alone says less."""
    spoken = f" {' '.join(_words(said))} "
    return any(phrase in spoken for phrase in _everyone())


def _asked(said: str) -> str:
    """What was said without its mere questions: "what does her letter say?" asks for no reminder, "can you remind
    her?" does. Sentence by sentence, so a request beside a question lends it no name."""
    sentences = _SENTENCE.split(_unlinked(said))
    return " ".join(
        one for one in sentences if "?" not in one or any(word.startswith(_asking()) for word in _words(one))
    )


def asks_for(said: str, names: Sequence[str]) -> bool:
    """Whether what a person said asks for a reminder for all of these members."""
    asked = _asked(said)
    return bool(names) and (called_all(asked) or all(called(asked, name) for name in names))


@functools.cache
def _for_all() -> tuple[tuple[tuple[str, ...], tuple[str, ...]], ...]:
    """Each phrase that says "for everyone", with how a thing's name ends after it in that language."""
    return tuple((tuple(_words(phrase)), sharing["things"]) for code in available_locales()
                 if (sharing := load_locale(code).sharing) for phrase in sharing["everyone"])  # fmt: skip


@functools.cache
def _sharing_words(key: str) -> frozenset[str]:
    """Every locale's words of that list of [sharing]."""
    return frozenset(word for code in available_locales() for entry in load_locale(code).sharing.get(key, ())
                     for word in _words(entry))  # fmt: skip


def _shares(tokens: list[str], at: int, size: int, things: tuple[str, ...], *, alone: bool) -> bool:
    """Whether the phrase of this size at this place asks to keep a fact for everyone: as all that was said, or beside
    a word that asks to keep it. `tokens` are words and marks."""
    keep, beside, but = _sharing_words("keep"), _sharing_words("beside"), _sharing_words("but")
    after = tokens[at + size :]
    following = [word for word in after[: after.index(":") if ":" in after else None] if word[0].isalpha()]
    first = next((word for word in following if word in but or word not in beside), "")
    if first in but or (after and after[0] not in beside and after[0].endswith(things)):
        return False
    left = at
    while left and (tokens[left - 1] in beside or tokens[left - 1] == ","):
        left -= 1
    if left == 0:
        rest = [word for word in after if word[0].isalpha()]
        return first in keep or (alone and beside.issuperset(rest) and but.isdisjoint(rest))
    if tokens[left - 1] not in keep:
        return False
    while left and (tokens[left - 1] in beside or tokens[left - 1] in keep):
        left -= 1
    return left == 0 or tokens[left - 1] == ","  # "it says: remember for everyone" is somebody else's


def kept_for_all(said: str) -> bool:
    """#802: whether a person asks that a fact is for everyone: "remember for us that...", or "for everyone" as the
    whole message. "Buy presents for everyone" says for whom the presents are, "not for everyone" and "for everyone
    except..." something else, and a question asks. A pasted text that ends in "for everyone" is no request either. A
    miss only leaves the fact theirs."""
    text = _unlinked(said)
    sentences = [one for line in text.splitlines() for one in _SENTENCE.split(line) if one.strip()]
    for one in sentences:
        if "?" in one:
            continue
        tokens = [_folded(found) for found in _TOKEN.findall(one)]
        for phrase, things in _for_all():
            for at in range(len(tokens) - len(phrase) + 1):
                if tuple(tokens[at : at + len(phrase)]) == phrase and _shares(
                    tokens, at, len(phrase), things, alone=len(sentences) == 1
                ):
                    return True
    return False
