"""#786: whether a person's own words ask for a reminder for a member of the family. A family says a name in its cases,
by its short forms, and in either script ("Ekaterina" in the config, "to Katya" in Cyrillic in the chat), so each locale
lists the short names that go together and the endings a name takes. Whole words are compared, never beginnings. A miss
only costs a button and a false match may let a document set a reminder alone, so in doubt nobody is named: a form that
is an everyday word too ("doubtful") counts only with a capital letter inside a sentence."""

from __future__ import annotations

import difflib
import functools
import itertools
import re
import unicodedata
from collections.abc import Collection, Sequence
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
_CLAUSE = re.compile(r"[,;:.!?()\u2026\u2013\u2014]|\s-\s")
_CLAUSE_OF_TEXT = re.compile(r"[,;:.!?()\u2026\u2013\u2014](?=\s|$)|\s-\s")  # but no point inside "1.5"
_EDGES = " .,;:!?()\"'\u00ab\u00bb\u201c\u201d\u201e\u2018\u2019\u2026\u2013\u2014"
_WORD = re.compile(r"[^\W\d_]+")
_NUMBER = re.compile(r"\d+|\b[IVXLCDM]+\b")
# by their sound: a surname that says that a man bears it, or a woman, and a patronymic
_HIS, _HERS = re.compile(r"(?:ov|ev)$"), re.compile(r"(?:ova|eva|ina|aia)$")
_FATHERS = re.compile(r"(?:[oe]vic|ic|[oe]vna|icna)$")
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


def is_full_name_of(given: str, name: str, surnames: Collection[str]) -> bool:
    """Whether a full name, as a paper has it, is this member's: a first name of theirs with one of these surnames, and
    a patronymic at the most. The short forms of a man's and a woman's name may be the same, and then the surname has to
    tell which of them it is: neither her father Aleksandr nor her brother is Sasha."""
    names, own = _forms_of(name).names, {_sound(word) for word in _words(name)}
    heard = sounds(given)
    theirs = [each for each in map(sounds, surnames) if each and all(sound in heard for sound in each)]
    if not theirs:
        return False
    first = [sound for sound in heard if sound not in theirs[0]]
    if len(first) == 2:  # the patronymic stands behind the first name
        first = first[:1] if _FATHERS.search(first[1]) else []
    if len(first) != 1 or first[0] not in names:
        return False
    woman = first[0].endswith("a")
    twins = [name for name in names if name.endswith("a") != woman and _alike(name, first[0])]
    says = _HERS if woman else _HIS
    return first[0] in own or not twins or any(says.search(sound) for sound in theirs[0])


def _alike(one: str, other: str) -> bool:
    """Whether two first names differ in their endings alone: Aleksandar and Aleksandra, Eugene and Eugenia."""
    shared = max(3, min(len(one), len(other)) - 2)
    return one[:shared] == other[:shared]


def sounds(text: str) -> list[str]:
    """The words of a text by their sound, so that one written in either script is the same."""
    return [_sound(word) for word in _words(text)]


def same_across(one: str, other: str) -> bool:
    """Whether two names of anything are the same one in two scripts. In one script a letter more is another name, and
    a number is the same one in either, a Roman one too: by its sound "II" would be "I"."""
    if has_cyrillic(one) == has_cyrillic(other) or _NUMBER.findall(one) != _NUMBER.findall(other):
        return False
    heard = sounds(one)
    return heard == sounds(other) and len("".join(heard)) >= SHORTEST_ACROSS


Surnames = tuple[tuple[str, tuple[str, ...]], ...]


@functools.lru_cache(maxsize=4096)
def member_of(given: str, names: tuple[str, ...], surnames: Surnames = ()) -> str | None:
    """The one of these names a name given alone is; None when it is nobody's, or could be two people's. `surnames`: by
    the name, those that member has beside it."""
    known = dict(surnames)
    found = [
        name
        for name in names
        if is_name_of(given, name) or is_full_name_of(given, name, [*known.get(name, ()), *_rest(name)])
    ]
    return found[0] if len(found) == 1 else None


def _rest(name: str) -> list[str]:
    """What a member's name has beside the first name."""
    first = _forms_of(name).names
    return [word for word in _words(name) if _sound(word) not in first]


def written_as(text: str, name: str, names: tuple[str, ...], surnames: Surnames) -> str | None:
    """How a page calls this member: the longest name on it that is theirs. A first name is not theirs alone beside
    another word with a capital, for that may be a stranger's surname."""
    words, firsts = list(_WORD.finditer(text)), _forms_of(name).names

    def beside(at: int) -> bool:
        """The word at this place and the one before it stand in one name."""
        return 0 < at < len(words) and not text[words[at - 1].end() : words[at].start()].strip(" ") and (
            words[at].group()[0].isupper() and words[at - 1].group()[0].isupper()
        )  # fmt: skip

    for at, word in enumerate(words):
        if _sound(_folded(word.group())) not in firsts:
            continue
        begin, end = at, at
        while beside(begin) and at - begin < 2:
            begin -= 1
        while beside(end + 1) and end - at < 2:
            end += 1
        for start, stop in sorted(
            ((one, two) for one in range(begin, at + 1) for two in range(at, end + 1)),
            key=lambda span: span[0] - span[1],
        ):
            if start == stop and begin != end:
                continue
            found = text[words[start].start() : words[stop].end()]
            if member_of(found, names, surnames) == name:
                return found
    return None


def stands_in(text: str, name: str) -> bool:
    """Whether a text has each word of this name as it is written."""
    return set(_words(name)) <= set(_words(text))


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
def _for_all() -> tuple[str, ...]:
    return tuple(f" {' '.join(_words(said))} " for code in available_locales() for said in load_locale(code).for_all)


def says_for_all(said: str) -> bool:
    """#802: whether "for everyone" stands in what was said at all. What the person means by it the model judges."""
    spoken = f" {' '.join(_words(_unlinked(said)))} "
    return any(phrase in spoken for phrase in _for_all())


APART = 2  # "our shopping list", but not "our doctor has sent a list"


class _Listing(NamedTuple):
    """How one language puts a thing before the family (#1169)."""

    phrases: tuple[str, ...]
    both: tuple[str, ...]  # what a button may say for it, which says nothing else
    ours: frozenset[str]
    lists: frozenset[str]
    plain: frozenset[str]  # with `ours` and `lists`, all a title may say that tells no more than "a list"
    nots: frozenset[str]
    but: frozenset[str]  # "do not forget" is no refusal


@functools.cache
def _listings() -> tuple[_Listing, ...]:
    def words(given: Sequence[str]) -> frozenset[str]:
        return frozenset(_folded(word) for word in given)

    def phrases(given: Sequence[str]) -> tuple[str, ...]:
        return tuple(f" {' '.join(_words(phrase))} " for phrase in given)

    return tuple(
        _Listing(phrases(one.for_family), phrases(one.both),
                 *map(words, (one.ours, one.lists, one.list_words, one.nots, one.forgetting)))
        for one in map(load_locale, available_locales())
    )  # fmt: skip


def _refuses(words: Sequence[str]) -> bool:
    """Whether a clause says no, in any language: "not on our list", but not "do not forget"."""
    nots = frozenset().union(*(one.nots for one in _listings()))
    but = frozenset().union(*(one.but for one in _listings()))
    return any(word in nots and not but & set(words[nth + 1 : nth + 3]) for nth, word in enumerate(words))


def says_family(said: str) -> bool:
    """#1169: whether what a person said puts a thing before the whole family: "for us", "for both", or a list that is
    called the family's. Clause by clause, so a "not" is heard. What they mean by it the model judges."""
    for clause in _CLAUSE_OF_TEXT.split(_unlinked(said)):
        words = _joined(_words(clause))
        if _refuses(words):
            continue
        spoken = f" {' '.join(words)} "
        for one in _listings():
            near = any(
                word in one.ours and one.lists & set(words[nth + 1 : nth + 1 + APART]) for nth, word in enumerate(words)
            )
            if near or any(phrase in spoken for phrase in one.phrases):
                return True
    return False


def chooses_family(button: str) -> bool:
    """The same of the button they pressed, where "both of us" is all that it says."""
    words = _words(button)
    spoken = f" {' '.join(words)} "
    return not _refuses(words) and (
        says_family(button) or any(phrase in spoken for one in _listings() for phrase in one.both)
    )


def _joined(words: Sequence[str]) -> list[str]:
    """With a word for a list that is written in two made one: "to-do"."""
    lists = frozenset().union(*(one.lists for one in _listings()))
    pairs = {nth for nth, (one, other) in enumerate(itertools.pairwise(words)) if one + other in lists}
    return [word + words[nth + 1] if nth in pairs else word for nth, word in enumerate(words) if nth - 1 not in pairs]


def is_plain_list(title: str) -> bool:
    """Whether a title says "a list" of the family or the home, and of nothing in particular: no packing list."""
    words = set(_joined(_words(title)))
    return any(words & one.lists and words <= one.ours | one.lists | one.plain for one in _listings())


@functools.cache
def _anyones() -> tuple[str, ...]:
    return tuple(f" {' '.join(_words(said))} " for code in available_locales() for said in load_locale(code).anyones)


def speaks_for(said: str, names: Sequence[str]) -> bool:
    """Whether what a person said ends a thing for all of these members: it names them, or whoever it is for (#937)."""
    asked = _asked(said)
    spoken = f" {' '.join(_words(asked))} "
    return bool(names) and (
        asks_for(said, names) or says_for_all(asked) or any(phrase in spoken for phrase in _anyones())
    )


def bent(word: str) -> frozenset[str]:
    """A word in the cases a name of its ending has, in every language of its script."""
    return frozenset().union(*(_forms(word, code) for code in available_locales()))


@functools.cache
def _table(key: str) -> frozenset[tuple[str, ...]]:
    """Every locale's phrases of this kind (`locale.ASKS`), each as its words."""
    return frozenset(
        tuple(_words(said)) for code in available_locales() for said in load_locale(code).asks.get(key, ())
    )


def _has(words: Sequence[str], key: str) -> bool:
    return any(tuple(words[at : at + len(one)]) == one for one in _table(key) for at in range(len(words)))


def _begins(word: str, key: str) -> bool:
    return any(word.startswith(one[0]) for one in _table(key))


def _refused(words: Sequence[str]) -> bool:
    """Whether the clause asks for the contrary: "do not remind her", "cancel her reminder". "Do not forget to" is no
    refusal, nor is a "not" after "until", which some languages say for "until she has done it"; but one before the
    request is: "for now do not remind her" begins with the same word there."""
    for at, word in enumerate(words):
        if (word,) not in _table("refusing") or _has(words[at + 1 : at + 3], "forget"):
            continue
        if not _has(words[:at], "until") or any(after.startswith(_asking()) for after in words[at + 1 :]):
            return True
    return False


def _asks_here(words: Sequence[str]) -> bool:
    """Whether this clause asks for a reminder, or for something right now, for another person. Not one that is about
    the person themself ("I will remind her", "remind me now"), or about what was ("you reminded her")."""
    if _has(words, "self") or any(_begins(word, "past") for word in words) or _refused(words):
        return False
    asking = any(word.startswith(_asking()) and not _begins(word, "noun") for word in words)
    if not _has(words, "them"):  # "remind again what the letter says" is for the person
        return asking and (_has(words, "at_once") or _has(words, "again")) and not _has(words, "about")
    # "call her now" and "she is at her mother's now" ask for no reminder
    return asking or (_has(words, "at_once") and (_has(words, "tell") or _nothing_else(words)))


def _nothing_else(words: Sequence[str]) -> bool:
    """Whether the clause is "and her now too" and no more."""
    small = {one[0] for key in ("them", "at_once", "also") for one in _table(key) if len(one) == 1}
    return all(word in small for word in words)


def _now_alone(words: Sequence[str]) -> bool:
    """Whether the clause is nothing but "right now too", with or without "and every hour" or "until she does"."""
    for one in _table("alone"):
        rest = tuple(words[len(one) :])
        if tuple(words[: len(one)]) == one and (
            not rest or any(rest[: len(more)] == more for more in _table("every") | _table("until"))
        ):
            return True
    return False


def asks(said: str) -> bool:
    """Whether what a person said asks for a reminder, or for something right now, for somebody they do not name:
    "remind her too", or "right now, and every hour until she does" (#832). Who that is, their words do not say. A
    word of it alone asks for nothing: "I am at home now", "the reminder came", "remind me", "do not remind her". A
    miss costs a press; a false match may let a document add a reminder of what they set for that person themself."""
    for sentence in _SENTENCE.split(_unlinked(said)):
        if "?" in sentence and not _has(_words(sentence), "can"):
            continue
        split = [[word for word in _words(clause) if (word,) not in _table("polite")]
                 for clause in _CLAUSE.split(sentence)]  # fmt: skip
        clauses = [words for words in split if words]
        if not clauses:
            continue
        if _now_alone(clauses[0]):
            return True
        for words, after in zip(clauses, [*clauses[1:], []], strict=True):
            if _asks_here(words) and (_has(words, "them") or not _has(after[:1], "about")):
                return True
    return False


def _wished(said: str) -> list[str]:
    """What was said, clause by clause, without mere questions and without what is refused."""
    clauses = []
    for sentence in _SENTENCE.split(_unlinked(said)):
        words = _words(sentence)
        if "?" in sentence and (
            _has(words, "about")  # "can you read what it says about 1234?"
            or not (_has(words, "can") or any(word.startswith(_asking()) for word in words))
        ):
            continue
        clauses += [clause for clause in _CLAUSE_OF_TEXT.split(sentence) if not _refused(_words(clause))]
    return clauses


def wished(said: str) -> str:
    """What was said without its mere questions and what it refuses: "do not move the dentist" wishes nothing of it."""
    return ", ".join(_wished(said))


def _bits(text: str) -> list[str]:
    """A text's words as written, signs and all: "1.5" is no "15", and an emoji may be a number or a "do not"."""
    folded = unicodedata.normalize("NFC", text).casefold().replace("\ufe0f", "")
    return [bit for bit in (one.strip(_EDGES) for one in folded.split()) if bit]


def _has_digit(bit: str) -> bool:
    return any(sign.isdigit() for sign in bit)


def _is_said(bit: str, said: Sequence[str]) -> bool:
    """A plain word in any of its forms (as `tools.names` has it), anything else as it is."""
    if bit.isalpha() and len(bit) >= 4:
        return any(one.isalpha() and one.startswith(bit[: max(4, len(bit) - 2)]) for one in said)
    return bit in said


def is_of_noting(word: str) -> bool:
    """#743: whether a word only asks to write something down ("write", "do not forget"), so that it names no thing."""
    return any(plain(word).startswith(plain(one[0])) for one in _table("noting"))


def _beside(bits: Sequence[str], at: int) -> list[str]:
    return [bits[near] for near in (at - 1, at + 1) if 0 <= near < len(bits)]


def _number_said(after: Sequence[str], at: int, wish: Sequence[str]) -> bool:
    """A number is said of what stands beside it: "in 15 minutes" gives no "15 ml"."""
    near = [bit for nth, bit in enumerate(wish) if bit == after[at] for bit in _beside(wish, nth)]
    return any(_is_said(bit, near) for bit in _beside(after, at))


def only_says(said: str, old: str, new: str) -> bool:
    """#793: whether a new text differs from the old one by the person's own words alone ("and milk too": "buy bread
    and milk"), so that nothing of it can come from a document. What is new in it they said, in no mere question and
    in nothing they refused; what is gone they said too, or it made way for what they said: a number for a number, never
    a "not". A miss costs a press."""
    before, after = _bits(old), _bits(new)
    without = {one[0] for one in _table("without")}
    wish = []
    for clause in _wished(said):
        bits = _bits(clause)
        if without.isdisjoint(after):  # "something without aspirin" asks for no aspirin
            bits = list(itertools.takewhile(lambda bit: bit not in without, bits))
        wish += bits
    spoken = _bits(_unlinked(said))
    small = {one[0] for one in _table("also") if len(one) == 1}
    for change, i, j, k, m in difflib.SequenceMatcher(None, before, after, autojunk=False).get_opcodes():
        if change == "equal":
            continue
        added = [bit for bit in after[k:m] if bit not in small]
        if not all(_is_said(bit, wish) for bit in added):
            return False
        if any(_has_digit(after[at]) and not _number_said(after, at, wish) for at in range(k, m)):
            return False
        numbers = any(_has_digit(bit) for bit in added)
        for bit in before[i:j]:
            makes_way = (
                numbers if _has_digit(bit) else bool(added) and bit.isalpha() and (bit,) not in _table("refusing")
            )
            if not (makes_way or bit in small or _is_said(bit, spoken)):
                return False
    return True
