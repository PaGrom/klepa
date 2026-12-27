"""#944: a fact somebody keeps to themselves from a family record may stand on in the family's things: in the text of
the appointment the same letter made, or in a matter's notes. Here they are found, and a text with just that fact taken
out is told from any other new text."""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from collections.abc import Collection, Sequence
from datetime import date

from . import keeping
from .called import called, is_name_of
from .kept import names_day
from .knowledge import (
    TELLING_DIGITS,
    Said,
    _backs,
    _months_of,
    _numbers,
    _repeat_of,
    normalize,
    numbers_held,
    of_its_record,
)
from .locale import (
    NUMBERED,
    birth_words,
    common_words,
    day_glue,
    little_words,
    month_words,
    own_words,
    private_words,
    weekday_words,
)
from .matters import household_bill, item_visible
from .originals import stems
from .recurrence import date_parts
from .search import has_cyrillic
from .spaces import is_private_caption

SHOWN = 5  # things named in one answer
LONGEST = 160  # and characters of each
_WORD = re.compile(r"\w+")
_CLAUSES = re.compile(r"(?<!\d)[^\w\s]\s")  # where one ends and another follows; not "14. marta"


def _says(text: str, fact: Said, *, linked: bool, names: Collection[str] | None = None) -> bool:
    """Whether a text tells the fact: by its quote's words, or by its value. In a thing that nothing ties to the record,
    a short number ("12") is more likely another one. With `names`, what is tied to it tells the fact by one word of it,
    as in `gives_away`; that somebody has a birthday is no secret (#1032)."""
    if linked and names is not None:
        births = tuple(birth_words())
        if any(not normalize(word).startswith(births) for word in gives_away(text, "", fact, names)):
            return True
    if re.search(r"[^\W\d_]{3}", fact.quote) and _within(fact.quote, text):  # not a bare "7"
        return True
    value = fact.value
    if value is None:
        return linked and any(ch.isdigit() for ch in fact.quote) and _backs(text, None, _figures(fact.quote))
    if not linked and sum(ch.isdigit() for ch in value) < TELLING_DIGITS:
        return False
    if any(ch.isdigit() for ch in value):
        return _backs(text, fact.kind, value)
    return _within(value, text)


def _called_so(text: str, fact: Said) -> bool:
    """A number of the fact stands in the text beside a word it stands beside in the fact, or by the fact's name for
    it: "room 7", and not "7 rolls" or "row 7". For a text of which it is not known that it is of the record."""
    numbers = set(_figures(normalize(fact.quote if fact.value is None else fact.value)).split())
    names = _beside(fact.quote, numbers) | _beside(fact.statement, numbers)
    names |= set(_WORD.findall(normalize((fact.kind or "").partition(":")[2])))
    if fact.value is not None and not _backs(text, fact.kind, fact.value):
        return False
    return any(_one_label(one, other) for one in _beside(text, numbers) for other in names)


def _one_label(one: str, other: str) -> bool:
    """Two words call a number the same: one in another form, or both the same kind of thing, in whatever language."""
    return _same_word(one, other) or bool(_numbered(one) & _numbered(other))


def _numbered(word: str) -> set[str]:
    """What kind of thing a number beside this word is the number of (`locale.NUMBERED`): "room", "office"."""
    return {kind for kind in NUMBERED if any(_one_word(word, normalize(its)) for its in own_words(kind))}


def _beside(text: str, numbers: Collection[str]) -> set[str]:
    """The word before each of these numbers, a small one skipped, and the one right after it with no mark between."""
    text = normalize(text)
    words, found = list(_WORD.finditer(text)), set()
    for at, word in enumerate(words):
        if word[0] not in numbers:
            continue
        telling = (one[0] for one in reversed(words[:at]) if len(one[0]) > 2 and one[0] not in day_glue())
        before = next(telling, "")
        found |= {before, next(telling, "") if before in own_words("number") else ""}  # "the room number is 7"
        if at + 1 < len(words) and text[word.end() : words[at + 1].start()].isspace():
            found.add(words[at + 1][0])
    return {word for word in found if len(word) > 2 and not any(ch.isdigit() for ch in word)}


def _same_word(one: str, other: str) -> bool:
    """In another form, or cut short ("tel" of "telephone")."""
    return bool(_forms(one) & _forms(other)) or one.startswith(other) or other.startswith(one)


def naming_words(text: str) -> set[str]:
    """The words that may name a thing, in their forms: no small or everyday one, and none of a day."""
    small = common_words() | day_glue() | month_words().keys() | weekday_words()
    words = {word for word in _WORD.findall(normalize(text)) if len(word) > 3 and word.isalpha()}
    return {form for word in words - small for form in _forms(word)}


def tells(text: str, fact: Said) -> bool:
    """Whether words of the same record tell this fact as well. A day alone does not: the record may have two things on
    it."""
    if (fact.kind or "").startswith("date"):
        return _within(fact.quote, text)
    return _says(text, fact, linked=False) or _called_so(text, fact)


def gives_away(
    text: str, before: str, fact: Said, names: Collection[str], *, day: date | None = None, known: Collection[date] = ()
) -> list[str]:
    """#1009: what in a new text tells a fact that is kept for one person alone, as it stands there; nothing when it
    tells none of it. What the readers have in `before` gives nothing away, nor a day `known` to them, nor the
    members' names. A miss shows a secret and a false hit costs another word, so one telling word is enough; but a day
    (also the thing's own, `day`) or a number of few digits is many things', and counts only beside a word of the
    fact."""
    dated = (fact.kind or "").startswith("date")
    own = "\n".join((fact.statement, fact.quote, "" if dated else fact.value or ""))
    its = [
        low
        for part in own.split("\n")
        for word, low in _telling(part, names)
        if len(low) > 2 or (word.isupper() and not (part.isupper() and " " in part.strip()))  # "a TV", but not "of"
    ]
    old, now = ([low for _, low in _telling(one, names)] for one in (before, text))
    found = [
        word for word in now
        if any(_one_word(word, one) for one in its) and not any(_one_word(word, one) for one in old)
    ]  # fmt: skip
    (kept, years), (had, years_had), (long, years_now) = (long_numbers(one) for one in (own, before, text))
    kept, years = ([one for one in some if not (dated and len(one) == 4)] for some in (kept, years))
    numbers = [
        one for one in long
        if any(_one_number(one, its_own) for its_own in kept) and not any(_one_number(one, other) for other in had)
    ]  # fmt: skip
    found += [one for one in numbers if not any(one != other and one in other for other in numbers)]

    def new(value: str, kind: str | None = None) -> bool:
        return _backs(text, kind, value) and not _backs(before, kind, value)

    if any(_one_word(word, one) for word in (*old, *now) for one in its):
        on = _iso(fact.value) if dated else None
        few = " ".join(one for one in _figures(fact.quote).split() if sum(ch.isdigit() for ch in one) < TELLING_DIGITS)
        if day is not None and day not in known and not names_day(before, day):
            found += [day.isoformat()] if day == on or names_day(f"{fact.statement}\n{fact.quote}", day) else []
        if on is not None:
            told = names_day(text, on) and not names_day(before, on) and on not in known
            found += [on.isoformat()] if told else []
        elif fact.value is not None and 0 < sum(ch.isdigit() for ch in fact.value) < TELLING_DIGITS:
            found += [fact.value] if new(fact.value, fact.kind) else []
        elif few and new(few):
            found.append(few)
        found += [one for one in years_now if one in years and one not in years_had]
    if not found and re.search(r"[^\W\d_]{3}", fact.quote) and _within(fact.quote, text):
        found += [] if _within(fact.quote, before) else [fact.quote]
    return list(dict.fromkeys(found))


def another_part(new: Said, kept: Said, names: Collection[str]) -> bool:
    """#1089: whether a new fact plainly tells another part of the words a kept one is from: "the guests come on 14
    March, and only for me: I have an operation on 14 March". The quote of either may be the whole sentence, so what
    each says decides. That can be compared only where each speaks as its quote does; in doubt it is the kept one."""
    if not all(gives_away(fact.quote, "", Said(fact.statement, ""), names) for fact in (new, kept)):
        return False
    its = "" if _CLAUSES.search(kept.quote) else kept.quote  # a quote of one clause is all of the kept fact
    return not gives_away(new.statement, "", Said(kept.statement, its, kept.kind, kept.value), names)


def says_all(statement: str, known: str) -> bool:
    """#1009: whether what is known says every word and number of a statement, a "not", a name and an hour too: whoever
    calls news known loses it, and a wrong no costs a second copy."""
    said, its = ({word.lstrip("0") for word in _WORD.findall(normalize(one))} for one in (statement, known))
    return said <= its


def says_more(fact: Said, about: str | None, speaker: str, names: Collection[str]) -> bool:
    """#1034: whether a fact says anything its quote, the person's own words, does not: then it may come from what they
    were given before. Word by word, for a like word is another one ("cancel", "cancer"). A few that tell nothing may
    differ (`own_words`): "my" becomes "your" or the speaker's name, and a member's name stands in any case. A "not"
    that is lost turns the fact round, so it counts as more; so do a month and a repeat nobody said. The name of the
    field is not looked at, for nobody is shown it; its value is, for a search finds the fact by it."""
    said = _exact(fact.quote)
    date_said = (fact.kind or "").startswith("date") and date_parts((fact.value or "").strip()) is not None
    all_of_it = "\n".join((fact.statement, about or "", "" if date_said else fact.value or ""))
    told = _exact(all_of_it)
    in_quote = {name for name in names if any(called(word, name) for word in said.values())}
    known = said.keys() | own_words("links") | _months_in_words(fact.quote)
    speaks = bool(own_words("me") & said.keys())
    if own_words("i") & said.keys() and own_words("you") & told.keys():  # not "she left me the keys"
        told = {_as_one_says(low, said.keys()): word for low, word in told.items()}
    new = {low: word for low, word in told.items()
           if low not in known and not any(called(word, name) for name in in_quote)}  # fmt: skip
    of_them = {low for low, word in told.items() if low in own_words("you") or called(word, speaker)}
    if new.keys() - (of_them if speaks else set()):
        return True
    of_somebody = (speaks and of_them) or any(called(word, name) for word in told.values() for name in names)
    if of_somebody and _left_out(_exact(_without_asks(fact.quote)), told, names):
        return True
    if _signs(all_of_it) - _signs(fact.quote) or _nots(fact.statement) < _nots(fact.quote):
        return True
    if fact.repeat is not None and _repeat_of(fact.kind, fact.value, None) != fact.repeat:
        return True
    return date_said and not _month_said(fact.value or "", fact.quote)


def _as_one_says(word: str, said: Collection[str]) -> str:
    """A verb of the past as the person said it of themselves, for the one that tells them so with a "you" as of many
    (`own_words`, `was` and `were`); any other word as it is."""
    for many in own_words("were"):
        stem = word.removesuffix(many)
        if stem != word:
            return next((stem + one for one in own_words("was") if stem + one in said), word)
    return word


def _left_out(said: dict[str, str], told: dict[str, str], names: Collection[str]) -> bool:
    """Whether a word of the quote that may tell something is missing: "my mother has an operation" is not theirs, and
    who "she" is nobody said."""
    small = little_words() | day_glue() | own_words("links") | own_words("me")
    small -= own_words("others")
    return any(
        low not in told
        and low not in small
        and not any(called(word, name) and called(other, name) for name in names for other in told.values())
        for low, word in said.items()
    )


def _exact(text: str) -> dict[str, str]:
    """The words of a text in small letters, each with how it was written; a number without its zeros and its ending
    ("07", "14th"), and what follows an apostrophe as a word of its own ("isn", "'t")."""
    return dict(_words(text))


def _words(text: str) -> list[tuple[str, str]]:
    text = text.replace("\u2019", "'")
    ends = "|".join(re.escape(end) for end in sorted(own_words("ends"), key=len, reverse=True))
    text = re.sub(rf"(?<=\d)(?:{ends})(?!\w)", "", text, flags=re.IGNORECASE)
    return [(normalize(word).lstrip("0") or "0", word) for word in re.findall(r"(?<=\w)'\w+|\w+", text)]


def _nots(text: str) -> int:
    """How often a text says no; "don't forget" does not."""
    return sum(low in own_words("not") for low, _ in _words(_without_asks(text)))


def _without_asks(text: str) -> str:
    """A text without what only asks to remember it ("keep that in mind")."""
    text = text.replace("\u2019", "'")
    for asks in sorted(own_words("asks"), key=len, reverse=True):
        text = re.sub(rf"(?<!\w){re.escape(asks)}(?!\w)", " ", text, flags=re.IGNORECASE)
    return text


_PLAIN_SIGNS = frozenset(
    ".,;:!?()[]'`\"\u00ab\u00bb\u2018\u2019\u201a\u201c\u201d\u201e\u2026-\u2010\u2011\u2013\u2014/"
)


def _signs(text: str) -> set[str]:
    """The signs of a text that are neither letters nor numbers nor plain marks: one may tell something as well."""
    text = unicodedata.normalize("NFC", text)
    return {sign for sign in text if not (sign.isalnum() or sign.isspace() or sign in _PLAIN_SIGNS)}


def _months_in_words(quote: str) -> set[str]:
    """The names of the months a quote writes in numbers beside their day: "04.01.2027" is "4 January 2027"."""
    days = {int(number) for number in _numbers(quote) if len(number) < 3}
    said = {month for day in days for month in _months_of(quote, day)[0]}
    return {word for word, month in month_words().items() if month in said}


def _month_said(value: str, quote: str) -> bool:
    """The month of a date stands in the quote beside the day, by its name or as a number. `_backs` lets one pass that
    does not; and "Jan called, the 14th" names nobody's month."""
    parts = date_parts(value.strip())
    if parts is None or parts[1] is None:  # a day of every month
        return True
    return parts[1] in _months_of(quote, parts[2])[0]


def theirs_word_for_word(quote: str, said: str) -> bool:
    """#1034: whether a quote stands in what was said as whole words ("ill" is not in "still"), and nothing around it
    says no to it ("It is not true that Felix is ill")."""
    whole = re.search(rf"(?<!\w){re.escape(normalize(quote))}(?!\w)", normalize(said)) is not None
    return whole and _nots(said) <= _nots(quote)


def is_asked(quote: str, said: str) -> bool:
    """#1034: whether the sentence with the quote is a question, or the next one is ("Right?"): what the person asks
    they do not say, and the answer may come from what they keep."""
    after = normalize(said).partition(normalize(quote))[2]
    return "?" in quote or any("?" in part for part in re.split(r"(?<=[.!?\u2026])\s+", after)[:2])


def keeps_it_to_themselves(said: str) -> bool:
    """Whether what was said holds a word that it is for its speaker alone, or a secret; or that somebody is not to
    know, wherever in it the two words stand."""
    plain = said.replace("\u2019", "'")
    return is_private_caption(plain, private_words()) or (
        _nots(plain) > 0 and is_private_caption(plain, tuple(own_words("knows")))
    )


def of_a_present(statement: str, about: str | None, said: str, speaker: str, names: Collection[str]) -> bool:
    """#1034: whether a fact out of what somebody said tells of a present or a surprise they have for another member:
    what the family has been told of one cannot be taken back. It does when it says so itself, or shares a telling word
    with the words that do ("I am giving Felix a ring", "the ring is in the cellar"), or when these only point at it
    ("The ring is in the cellar. It is a present for Felix"). What else was said is no part of it. Its quote is not
    asked: it may be the whole of "Felix's party is on 5 March, we need a present for him"."""
    another = [name for name in names if not called(name, speaker)]
    if any(_a_present(sentence, another) for sentence in _sentences(statement)):
        return True
    phrases = own_words("gives") | own_words("it")
    small = {low for one in phrases for low, _ in _words(one)}.union(
        *map(own_words, ("gift", "surprise", "links", "me", "you", "others", "not", "kin", "whom"))
    )

    def telling(text: str) -> set[str]:
        return {low for _, low in _telling(text, names) if not low.startswith(tuple(birth_words()))} - small

    of_fact = telling(f"{statement}\n{about or ''}")
    before = ""
    for sentence in _sentences(said):
        if (found := _a_present(sentence, another)) is not None:
            start = max(sentence.rfind(",", 0, found[0]), sentence.rfind(":", 0, found[0])) + 1
            part, *after = re.split(r"[,:]", sentence[found[1] :])
            its = sentence[start : found[1]] + part
            of_it = telling(its)
            if not of_it and is_private_caption(its, tuple(own_words("it"))):
                of_it = telling(sentence[:start] or before)
            if after and len(_words(after[0])) <= 3:  # "a present for Felix, a ring"
                of_it |= telling(after[0])
            if any(_one_word(one, other) for one in of_it for other in of_fact):
                return True
        before = sentence
    return False


def what_is_given(said: str, speaker: str, names: Collection[str]) -> set[str]:
    """#1073: the thing itself, where a sentence says that its speaker gives it to another member: "a ring" of "I am
    giving Felix a ring for his birthday", or of "a present for Felix, a ring". No other word of it, as the place."""
    another, things = [name for name in names if not called(name, speaker)], set()
    for sentence in map(_no_gifts_out, _sentences(said)):
        if (found := _a_present(sentence, another)) is None:
            continue
        starts = [re.escape(phrase.removesuffix("\u2026").strip()) for phrase in own_words("gives")]
        gives = re.search(rf"(?<!\w)(?:{'|'.join(sorted(starts, key=len, reverse=True))})(?!\w)", sentence, flags=re.I)
        part, *after = re.split(r"[,:]", sentence[gives.end() if gives else found[1] :])
        if gives is None:
            part = after[0] if after and len(_words(after[0])) <= 3 else ""
        thing, whom = "", own_words("kin") | own_words("whom") | own_words("gift")
        its = {low for _, low in _telling(part, names)} - whom
        for _, low in ((word[0], normalize(word[0])) for word in _WORD.finditer(part)):
            if low in its and not low.startswith(tuple(birth_words())):
                thing = low  # "a red bike": the last word of it
            elif thing:
                break
        things |= {thing} - {""}
    return things


def where_it_is(text: str, quote: str, given: str, speaker: str, names: Collection[str]) -> bool:
    """#1073: whether a text tells of a thing its speaker gives ("I am giving Felix a red bike") where it is, that it
    comes or has come, or that it was bought or hidden: "the red bike is in the cellar", "I hid the bike". Not where the
    thing is a part of another's name ("the phone bill", "Olga's bike"), nor what else is told of it: in doubt the
    text is the family's."""
    things = what_is_given(given, speaker, names)
    if not things:
        return False
    its = {normalize(word) for word in _WORD.findall(given)}
    whom = [name for name in names if any(called(word, name) for word in _WORD.findall(given))]
    its |= {normalize(word) for word in _WORD.findall(text) if any(called(word, name) for name in whom)}  # in any case
    mine = own_words("me") - own_words("i") - own_words("around")
    said = [low for low, _ in _words(quote)]  # "my bike": the speaker's own
    theirs = any(one in mine and any(_one_word(low, thing) for low in said[at + 1 : at + 3] for thing in things)
                 for at, one in enumerate(said))  # fmt: skip
    return any(_told_where(sentence, things, its, whom, theirs, speaker, names) for sentence in _sentences(text))


def _told_where(
    sentence: str, things: set[str], its: set[str], whom: list[str], theirs: bool, speaker: str, names: Collection[str]
) -> bool:
    words = [word for _, word in _words(sentence)]
    low = [normalize(word) for word in words]
    named = {at: called(word, speaker) for at, word in enumerate(words) if any(called(word, name) for name in names)}
    owner = {  # "Felix's ring" when it is for Felix: by the "'s", or by a case of the name
        at
        for at, mine in named.items()
        if not mine and any(called(words[at], name) for name in whom)
        and (low[at + 1 : at + 2] == ["'s"] or not any(is_name_of(words[at], name) for name in whom))
    }  # fmt: skip
    places, verbs = own_words("places"), own_words("comes") | own_words("hides")
    stands = own_words("stands")  # and "costs" in some languages: only a place tells which
    small = own_words("around") | own_words("links") | own_words("i")
    when = weekday_words() | month_words().keys()
    whose = (own_words("me") | own_words("you")) - small  # "your ring", "Nora's ring": any thing is called so

    def follows(at: int) -> bool:
        """What stands after the thing says where it is, or that it comes, is bought or hidden."""
        while at < len(low):
            if low[at] in verbs - stands:
                return True
            if low[at] in places:
                rest = next((one for one in range(at + 1, len(low)) if low[one] not in small), None)
                if rest is None or not (low[rest] in when or low[rest][0].isdigit()):
                    return rest is not None
                at = rest  # "on Friday"
            elif low[at] not in small | stands:
                return False
            at += 1
        return False

    for at, word in enumerate(low):
        if not any(_one_word(word, thing) for thing in things):
            continue
        start = at
        while start and start - 1 not in named and low[start - 1] in its | small:  # "the red bike"
            start -= 1
        if (
            start and not theirs and (low[start - 1] in whose or (named.get(start - 1) and low[start] == "'s"))
        ) or start - 1 in owner:
            start -= 1
        if own_words("others") & set(low[:start]) or not all(named[one] for one in named if one < start):
            continue  # "he hid the ring", "Olga's ring"
        end = at + 1
        if low[end : end + 1] and low[end] in own_words("to") and low[end + 1 : end + 2] and low[end + 1] in its:
            end += 2  # "the ring for Felix"
        elif end in owner:
            end += 1
        if start == 0 and follows(end):
            return True
        told = start and low[start - 1] in (verbs if places & set(low) else verbs - stands)
        if told and (end == len(low) or low[end] in small | places | when):
            return True
    return False


def _sentences(text: str) -> list[str]:
    return [part for part in re.split(r"[.!?;\u2026\n]+", text.replace("\u2019", "'")) if part.strip()]


def _no_gifts_out(sentence: str) -> str:
    """Blank where it says "a gift card", or "a lift" that somebody is given; what follows keeps its place."""
    for phrase in own_words("no_gift"):
        sentence = re.sub(rf"(?<!\w){re.escape(phrase)}(?!\w)", lambda found: " " * len(found[0]), sentence, flags=re.I)
    return sentence


def _a_present(sentence: str, another: Collection[str]) -> tuple[int, int] | None:
    """Where a sentence says that its speaker has a present or a surprise for one of these, or for a husband, a child:
    a word for it and beside it whom it is for ("for Felix", "Felix's", a dative), or "I give" and whom."""
    sentence = _no_gifts_out(sentence)
    words = list(re.finditer(r"(?<=\w)'\w+|\w+", sentence))
    low = [normalize(word[0]) for word in words]
    named = {at for at, word in enumerate(words) if any(called(word[0], name) for name in another)}
    whom = {at for at, word in enumerate(low) if word in own_words("whom")}
    persons = named | whom | {at for at, word in enumerate(low) if word in own_words("kin")}
    whom |= {at for at in named if not any(is_name_of(words[at][0], name) for name in another)}  # "Feliksu"

    def apart(one: int, other: int, signs: str) -> bool:
        first, last = sorted((one, other))
        return any(sign in sentence[words[first].end() : words[last].start()] for sign in signs)

    def is_for(gift: int, person: int) -> bool:
        if apart(gift, person, ",:"):
            return False
        if low[person + 1 : person + 2] == ["'s"] and 2 <= gift - person <= 3:
            return True
        to = [at for at in range(max(gift + 1, person - 3), person) if low[at] in own_words("to")]
        if to:
            return to[0] - gift <= 4
        if low[person + 1 : person + 2] and low[person + 1] in own_words("a") and 2 <= gift - person <= 4:
            return True  # "I bought Felix a present"
        beside = (
            person in named and abs(person - gift) == 1 and has_cyrillic(words[person][0])
        )  # a name that never bends
        if not (person in whom or beside) or own_words("from") & set(low[max(0, person - 1) : person]):
            return False
        between = low[min(gift, person) + 1 : max(gift, person)]  # "a present for the birthday to Felix"
        birthday = len(between) < 5 and any(word.startswith(tuple(birth_words())) for word in between)
        return birthday or abs(person - gift) <= 3

    for at, word in enumerate(low):
        for person in sorted(persons):
            surprise = word in own_words("surprise") and (person in named and not apart(at, person, ":"))
            if surprise or (word in own_words("gift") | own_words("surprise") and is_for(at, person)):
                return words[min(at, person)].start(), words[max(at, person)].end()
    for at, word in enumerate(low):  # #1073: "his present is in the wardrobe", "I hid her birthday present"
        if word not in own_words("gift") or not (
            his := [one for one in range(max(0, at - 2), at) if low[one] in own_words("his")]
        ):
            continue
        then = low[at + 1 : at + 3]
        if word in own_words("may_be_gift") and then and then[0] not in own_words("after_gift"):
            continue  # "his present dose"
        if set(then) & own_words("me") and then[0] not in own_words("from"):
            continue  # "his present to me"
        before = set(low[: his[0]])
        by_another = before & own_words("others") or any(one < his[0] for one in named)
        opens = all(one in common_words() | little_words() for one in before)
        if (opens or before & own_words("hides")) and not by_another:
            return words[his[0]].start(), words[at].end()
    feast = any(word in own_words("feast") or word.startswith(tuple(birth_words())) for word in low)
    for phrase in own_words("gives") if persons else ():
        start = re.escape(phrase.removesuffix("\u2026").strip())
        if (found := re.search(rf"(?<!\w){start}(?!\w)", sentence, flags=re.I)) is None:
            continue
        after = [at for at in range(len(words)) if words[at].start() >= found.end()]
        thing = {at - 1 for at in after if low[at] in own_words("a")}  # where "a" thing follows
        if (
            not phrase.endswith("\u2026")
            or (feast and persons & set(after))
            or persons & set(after[:3]) & thing  # "I'll give my son a bike", but not "his pills", nor "the key"
            or (after and after[0] - 1 in thing and persons & set(after[1:7]))  # "a bike to my son"
        ):
            return found.start(), found.end()
    return None


_DAY, _MONTH = r"(?:0?[1-9]|[12]\d|3[01])", r"(?:0?[1-9]|1[0-2])"
_A_DATE = re.compile(
    rf"(?<![\d.:])(?:\d{{4}}-\d\d-\d\d|{_DAY}([./-]){_MONTH}\1(?:\d{{4}}|\d\d)|{_MONTH}([./-]){_DAY}\2(?:\d{{4}}|\d\d)"
    r"|(?:[01]?\d|2[0-3])[:.][0-5]\d)(?![\d.:]*\d)"
)
_A_RUN = re.compile(
    r"\d+(?:(?:[ \u00a0\u202f/()-]{1,3}|\.(?=\d\d)|,(?=\d{3}(?!\d)))\d+)*"
)  # "064 123 45 67", "120.000"
_A_YEAR = re.compile(r"20[2-4]\d")  # "Taxes 2027"; one long gone may as well be a code, or tell when somebody was born


def long_numbers(text: str) -> tuple[list[str], list[str]]:
    """The numbers of four digits or more, each group of them and all that stand together, without the days and the
    hours; and those that may be a year of now, which are many things'."""
    months, long, years = month_words().keys(), list[str](), list[str]()
    text = _A_DATE.sub("|", text)
    text = re.sub(r"(?<!\d)(?<!\d )(\d{1,2}) (?=(?:19|20)\d\d\b)", r"\1|", text)  # "February 20 2027"
    for run in _A_RUN.finditer(text):
        groups = re.findall(r"\d+", run[0])
        whole = [] if len(groups) == 2 and max(map(len, groups)) < 3 else ["".join(groups)]  # "10-12"
        before = _WORD.findall(normalize(text[: run.start()]))[-1:]
        for one in dict.fromkeys(whole + groups):
            if len(one) == 4 and one == groups[0] and before and before[0] in months:  # "May 2015"
                continue
            if len(one) >= TELLING_DIGITS:
                (years if _A_YEAR.fullmatch(one) else long).append(one)
    return long, years


def _one_number(one: str, other: str) -> bool:
    """The same number, perhaps with more before or after it: a country's code, the next number of a list."""
    short, long = sorted((one, other), key=len)
    return one == other or (len(short) >= 6 and (short in long or (len(short) >= 9 and short[-7:] == long[-7:])))


def _iso(value: str | None) -> date | None:
    try:
        return None if value is None else date.fromisoformat(value.strip())
    except ValueError:  # one without its year, or a day of each month
        return None


def _telling(text: str, names: Collection[str]) -> list[tuple[str, str]]:
    """The words of a text that may tell something, as written and in small letters: no small one, none of a day, no
    member's name. One of two letters is for the caller to judge; "PS5" is a word."""
    small = common_words() | little_words() | day_glue() | month_words().keys() | weekday_words()
    words = [(word, normalize(word)) for word in _WORD.findall(text)]
    return [(word, low) for word, low in words if len(low) > 1 and low[0].isalpha() and low.isalnum()
            and low not in small and not any(called(word, name) for name in names)]  # fmt: skip


def _one_word(one: str, other: str) -> bool:
    """One word in two forms: they begin alike and differ in an ending ("ring" and "rings", but not "car" and
    "carpet"), or only one has the vowel before its last letter. Not by `stems`, for which "ring" and "rink" are one."""
    if one == other:
        return True
    short, long = sorted((one, other), key=len)
    if len(short) < 3 or not (one + other).isalpha():
        return False
    alike = next((at for at, (a, b) in enumerate(zip(one, other, strict=False)) if a != b), len(short))
    if alike >= 3 and alike >= 0.7 * len(short) and len(long) - alike <= (2 if len(short) < 5 else 3):
        return True
    return _with_a_vowel(one, other) or _with_a_vowel(other, one)


_LET_IN = ("A", "E", "I", "IE", "IO", "O")  # as Unicode calls them, in either script


def _with_a_vowel(whole: str, bare: str) -> bool:
    """Whether the second is the first without its ending and with a vowel let in, as many of a thing are in Slavic
    languages; a soft sign goes then."""
    if len(bare) < 4 or unicodedata.name(bare[-2], "").rsplit(" ", 1)[-1] not in _LET_IN:
        return False
    stem, let_in = whole[:-1], bare[:-2] + bare[-1]
    return let_in in (stem, stem[:-2] + stem[-1:])


def _figures(text: str) -> str:
    return " ".join(word for word in _WORD.findall(text) if any(ch.isdigit() for ch in word))


def _within(part: str, text: str) -> bool:
    """The words of one stand in the other, one after another."""
    mine, its = (f" {' '.join(_WORD.findall(normalize(one)))} " for one in (part, text))
    return bool(mine.strip()) and mine in its


def _family_sees(conn: sqlite3.Connection, item: sqlite3.Row, others: Collection[str]) -> bool:
    """Others of the family see the thing; one of a family matter is the family's with nobody else in it yet."""
    if household_bill(item):
        return True
    if item["matter_id"] is not None:
        matter = conn.execute("SELECT space_id FROM matter WHERE id = ?", (item["matter_id"],)).fetchone()
        return bool(matter["space_id"] == "shared")
    return any(item_visible(conn, person, item) for person in others)


def _on_a_day_of(letter: str, item: sqlite3.Row) -> bool:
    """The record names the thing's day. A filing that gave a thing already there only other words leaves no trace of
    it, nor does a turn that read the record."""
    return item["on_date"] is not None and names_day(letter, date.fromisoformat(str(item["on_date"])))


_TIED = f"""SELECT i.id FROM item i JOIN matter_record r ON r.matter_id = i.matter_id WHERE r.evidence_id = :record
    UNION SELECT e.item_id FROM filing_effect e JOIN filing f ON f.extraction_id = e.filing_id
        WHERE f.evidence_id = :record
    UNION SELECT i.id FROM item i JOIN fact ON fact.key = i.fact_key
        WHERE fact.source_evidence_id = :record AND {of_its_record()}"""


# the items another paper made or touched, or a fact of it stands behind, and this one did not
_OF_ANOTHER = """SELECT i.id, i.text FROM item i JOIN matter_record r ON r.matter_id = i.matter_id
    WHERE r.evidence_id = :record
    AND (EXISTS (SELECT 1 FROM filing_effect e JOIN filing f ON f.extraction_id = e.filing_id WHERE e.item_id = i.id)
        OR EXISTS (SELECT 1 FROM fact WHERE key = i.fact_key AND source_evidence_id IS NOT NULL))
    AND i.id NOT IN (SELECT e.item_id FROM filing_effect e JOIN filing f ON f.extraction_id = e.filing_id
        WHERE f.evidence_id = :record)
    AND NOT EXISTS (SELECT 1 FROM fact WHERE key = i.fact_key AND source_evidence_id = :record)"""


def share_a_word(text: str, said: Collection[str]) -> bool:
    """A word that may name a thing stands in both, in another form or cut short too."""
    words = {word for one in said for word in naming_words(one)}
    return any(one.startswith(other) or other.startswith(one) for one in naming_words(text) for other in words)


def of_another_paper(conn: sqlite3.Connection, record: str, said: Collection[str]) -> set[int]:
    """The items in the things this record lies in that are surely not about it (#983): another paper's, with no word in
    common with what this one says. One that has such a word may be about both: a filing adds nothing that is there."""
    rows = conn.execute(_OF_ANOTHER, {"record": record})
    return {int(row["id"]) for row in rows if not share_a_word(str(row["text"]), said)}


def still_says(
    conn: sqlite3.Connection,
    record: str,
    fact: Said,
    person: str,
    others: Collection[str],
    names: Collection[str] | None = None,
) -> list[tuple[str, str]]:
    """The things this person and others of the family see that tell the fact of this record, in their text, in a
    reminder's that keeps older words, or by standing on that day: each one's id and the text that does. What only
    another member sees is theirs: it is not told. A thing that shares no more than a day with the record tells a short
    number only by its name."""
    tied = {int(row[0]) for row in conn.execute(_TIED, {"record": record})}
    pages = conn.execute("SELECT text FROM evidence_text WHERE evidence_id = ? ORDER BY page", (record,))
    letter = "\n".join(str(row[0]) for row in pages)
    others_paper = of_another_paper(conn, record, (letter, fact.statement))
    found = []
    for item in conn.execute("SELECT * FROM item WHERE state != 'cancelled' ORDER BY id").fetchall():
        if not item_visible(conn, person, item) or not _family_sees(conn, item, others):
            continue
        its_day = _on_a_day_of(letter, item)  # then it may be about both papers, whatever its words (#983)
        linked = int(item["id"]) in tied and (its_day or int(item["id"]) not in others_paper)
        that_day = not linked and its_day
        reminds = conn.execute(
            "SELECT text FROM reminder WHERE item_id = ? AND state = 'active' ORDER BY id", (item["id"],)
        )
        texts = [str(item["text"]), *(str(row[0]) for row in reminds)]
        dated = (fact.kind or "").startswith("date") and item["on_date"] == fact.value
        dated = dated and (linked or bool(naming_words(texts[0]) & naming_words(fact.statement)))
        said = (
            text
            for text in texts
            if _says(text, fact, linked=linked, names=names) or (that_day and _called_so(text, fact))
        )
        told = texts[0] if dated else next(said, None)
        if told is not None:
            found.append((f"i{item['id']}", told))
    for matter in conn.execute(
        "SELECT m.*, EXISTS (SELECT 1 FROM matter_record r WHERE r.matter_id = m.id AND r.evidence_id = ?) AS tied "
        "FROM matter m WHERE m.space_id = 'shared' AND m.state != 'removed' ORDER BY m.id",
        (record,),
    ).fetchall():
        for text in (str(matter["title"]), str(matter["notes"])):
            if text and _says(text, fact, linked=bool(matter["tied"]), names=names):
                found.append((f"m{matter['id']}", text))
    return found


def named(found: list[tuple[str, str]]) -> str:
    """Those things in one line for the model, the many cut short."""
    line = ", ".join(
        f"{ident} (“{text if len(text) <= LONGEST else text[:LONGEST] + '…'}”)" for ident, text in found[:SHOWN]
    )
    return line + (f" and {len(found) - SHOWN} more" if len(found) > SHOWN else "")


_FACT = (
    "SELECT f.statement, f.quote, f.field_kind, f.field_value, f.repeat, COALESCE(n.name, '') AS about FROM fact f "
    "LEFT JOIN entity n ON n.id = f.entity_id "
)


def only_without_it(conn: sqlite3.Connection, person: str, before: str, after: str) -> bool:
    """Whether a new text is the old one with nothing but a fact taken out that this person keeps to themselves from a
    family record."""
    kept = conn.execute(
        f"SELECT {keeping.WORDS}, COALESCE(n.name, '') AS about {keeping.FROM} "
        "JOIN evidence v ON v.id = s.evidence_id AND v.space_id = 'shared' "
        "JOIN fact now ON now.key = k.fact_key AND now.superseded_by IS NULL AND now.status != 'hidden' "
        "LEFT JOIN entity n ON n.id = now.entity_id WHERE k.person_id = ?",
        (person,),
    )
    return _only_one_gone(kept.fetchall(), before, after)


def only_without_one_of(conn: sqlite3.Connection, keys: Collection[str], before: str, after: str) -> bool:
    """The same of these facts of the family's, hidden now or not."""
    return _only_one_gone(_of(conn, keys), before, after)


def _of(conn: sqlite3.Connection, keys: Collection[str]) -> list[sqlite3.Row]:
    marks = ", ".join("?" * len(keys))
    return conn.execute(f"{_FACT} WHERE f.key IN ({marks}) AND f.superseded_by IS NULL", tuple(keys)).fetchall()


def lost_just_it(conn: sqlite3.Connection, keys: Collection[str], before: str, after: str) -> bool:
    """Whether a line has lost one of these facts and nothing else, for a text a letter may want changed (#1071). All
    of the line may have been it."""
    text = normalize(before)
    gone = _gone(text, normalize(after))
    return bool(gone) and any(
        all(_is_the_fact(text, first, end, row) for first, end in gone or ()) for row in _of(conn, keys)
    )


def _only_one_gone(facts: Sequence[sqlite3.Row], before: str, after: str) -> bool:
    """No word is new or moved, something is left, and all that is gone is one of the facts, which the new text does
    not say any more."""
    text = normalize(before)
    gone = _gone(text, normalize(after))
    return bool(gone and _WORD.search(after)) and any(
        not _says(after, Said(*row[:5]), linked=True)
        and all(_is_the_fact(text, first, end, row) for first, end in gone or ())
        for row in facts
    )


def _gone(old: str, new: str) -> list[tuple[int, int]] | None:
    """The stretches of the old text whose words the new one lacks, from and to; None when a word is new or moved."""
    found: list[tuple[int, int]] = []
    rest, stood = iter(_WORD.findall(new)), True
    ahead = next(rest, None)
    for word in _WORD.finditer(old):
        if word[0] == ahead:
            ahead, stood = next(rest, None), True
            continue
        found.append((word.start(), word.end()) if stood else (found.pop()[0], word.end()))
        stood = False
    return found if ahead is None else None


# a number goes on over one mark or space ("12 500", "10:30"), and not over a comma and a space ("room 12, 2nd floor")
_ON_BEFORE, _ON_AFTER = re.compile(r"\d[\s.,:/-]?$"), re.compile(r"[\s.,:/-]?\d")


def _is_the_fact(text: str, first: int, end: int, row: sqlite3.Row) -> bool:
    """What stands from `first` to `end` is the fact: its whole value, however a sum or a day is written, made of the
    fact's own words and numbers, but for the name of what it is about. A short number may be anything's, so it goes
    only beside a word that names it, which its unit does not: "room 12", and not "12 drops", a bare "12" or the 12 of
    "12 500 euro". A word of its own ("caries") names itself."""
    fact, gone = Said(*row[:5]), text[first:end]
    value, dated = fact.quote if fact.value is None else fact.value, (fact.kind or "").startswith("date")
    digits = sum(ch.isdigit() for ch in value)
    if digits and fact.value is not None:
        held = _backs(gone, fact.kind, value)
    else:  # its words, also in another form of theirs
        there = _forms(gone)
        held = _within(value, gone) or (not digits and all(_forms(word) & there for word in _WORD.findall(value)))
    if not held:
        return False
    goes_on = (gone[0].isdigit() and _ON_BEFORE.search(text[:first])) or (
        gone[-1].isdigit() and _ON_AFTER.match(text[end:])
    )
    day = _iso(value) if dated else None
    own = normalize(f"{value} {fact.statement}") + ("" if day is None else f" {day.day} {day.month} {day.year}")
    mixed = {word for word in _WORD.findall(gone) if any(ch.isdigit() for ch in word) and not word.isdigit()}
    if goes_on or not numbers_held(gone, own) or not mixed <= set(_WORD.findall(own)):  # "room 12a" is another one
        return False
    figures = set(_figures(normalize(value)).split())
    units = {word[1] for one in (fact.quote, fact.statement, value) for word in _UNIT.finditer(normalize(one))}
    what = " ".join(_beside(fact.quote, figures) | _beside(fact.statement, figures))
    what += f" {normalize((fact.kind or '').partition(':')[2])}"
    rest = [word for word in _WORD.findall(gone) if not any(ch.isdigit() for ch in word)]
    names = {word for word in _WORD.findall(what) if word not in units and word not in common_words()}
    told = digits >= TELLING_DIGITS or (not digits and bool(naming_words(value)))
    if not told and not any(_same_word(word, name) for word in rest for name in names):
        return False
    its = {form for each in (fact.statement, value, what) for form in _forms(each)} - _forms(row["about"])
    months = month_words().keys() if dated else set()
    return all(word in day_glue() or word in months or _forms(word) <= its for word in rest)


_UNIT = re.compile(r"\d\s?([^\W\d_]+)")


def _forms(text: str) -> set[str]:
    return {stem for word in _WORD.findall(normalize(text)) for stem in (stems(word) or {word})}
