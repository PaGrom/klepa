"""#944: a fact somebody keeps to themselves from a family record may stand on in the family's things: in the text of
the appointment the same letter made, or in a matter's notes. Here they are found, and a text with just that fact taken
out is told from any other new text."""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from collections.abc import Collection, Sequence
from datetime import date

from .called import called
from .kept import names_day
from .knowledge import TELLING_DIGITS, Said, _backs, normalize, numbers_held, of_its_record
from .locale import common_words, day_glue, little_words, month_words, weekday_words
from .matters import household_bill, item_visible
from .originals import stems

SHOWN = 5  # things named in one answer
LONGEST = 160  # and characters of each
_WORD = re.compile(r"\w+")


def _says(text: str, fact: Said, *, linked: bool) -> bool:
    """Whether a text tells the fact: by its quote's words, or by its value. In a thing that nothing ties to the record,
    a short number ("12") is more likely another one."""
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
    return any(_same_word(one, other) for one in _beside(text, numbers) for other in names)


def _beside(text: str, numbers: Collection[str]) -> set[str]:
    """The word before each of these numbers, a small one skipped, and the one right after it with no mark between."""
    text = normalize(text)
    words, found = list(_WORD.finditer(text)), set()
    for at, word in enumerate(words):
        if word[0] not in numbers:
            continue
        telling = (one[0] for one in reversed(words[:at]) if len(one[0]) > 2 and one[0] not in day_glue())
        found.add(next(telling, ""))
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
    (kept, years), (had, years_had), (long, years_now) = (_long_numbers(one) for one in (own, before, text))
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


def says_all(statement: str, known: str) -> bool:
    """#1009: whether what is known says every word and number of a statement, a "not", a name and an hour too: whoever
    calls news known loses it, and a wrong no costs a second copy."""
    said, its = ({word.lstrip("0") for word in _WORD.findall(normalize(one))} for one in (statement, known))
    return said <= its


_DAY, _MONTH = r"(?:0?[1-9]|[12]\d|3[01])", r"(?:0?[1-9]|1[0-2])"
_A_DATE = re.compile(
    rf"(?<![\d.:])(?:\d{{4}}-\d\d-\d\d|{_DAY}([./-]){_MONTH}\1(?:\d{{4}}|\d\d)|{_MONTH}([./-]){_DAY}\2(?:\d{{4}}|\d\d)"
    r"|(?:[01]?\d|2[0-3])[:.][0-5]\d)(?![\d.:]*\d)"
)
_A_RUN = re.compile(
    r"\d+(?:(?:[ \u00a0\u202f/()-]{1,3}|\.(?=\d\d)|,(?=\d{3}(?!\d)))\d+)*"
)  # "064 123 45 67", "120.000"
_A_YEAR = re.compile(r"20[2-4]\d")  # "Taxes 2027"; one long gone may as well be a code, or tell when somebody was born


def _long_numbers(text: str) -> tuple[list[str], list[str]]:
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
    conn: sqlite3.Connection, record: str, fact: Said, person: str, others: Collection[str]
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
        said = (text for text in texts if _says(text, fact, linked=linked) or (that_day and _called_so(text, fact)))
        told = texts[0] if dated else next(said, None)
        if told is not None:
            found.append((f"i{item['id']}", told))
    for matter in conn.execute(
        "SELECT m.*, EXISTS (SELECT 1 FROM matter_record r WHERE r.matter_id = m.id AND r.evidence_id = ?) AS tied "
        "FROM matter m WHERE m.space_id = 'shared' AND m.state != 'removed' ORDER BY m.id",
        (record,),
    ).fetchall():
        for text in (str(matter["title"]), str(matter["notes"])):
            if text and _says(text, fact, linked=bool(matter["tied"])):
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
        f"{_FACT} JOIN evidence v ON v.id = f.source_evidence_id AND v.space_id = 'shared' "
        "WHERE f.space_id = ? AND f.source_kind = 'record' AND f.superseded_by IS NULL AND f.status != 'hidden'",
        (f"personal:{person}",),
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
