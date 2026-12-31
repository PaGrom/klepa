"""A dialogue as data: who writes what, where and when, what must be true afterwards, and what the judge is told.

The words are in the languages of the file's tables (`{en = "...", ru = "..."}`), so the code holds none.
Placeholders count from the moment the text is sent: `{time+4}` is the clock four minutes later, `{date+1}` tomorrow,
`{weekday+1}` its name and `{day+1}` its number. In a check's patterns, which count from the dialogue's beginning,
`{said+1}` is that day however it is written, `{monthlater+1}` the same day a month after it, and `{dayname+1}` its
weekday in any of its forms.
"""

from __future__ import annotations

import re
import tomllib
from calendar import monthrange
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from klepa_core.locale import load_locale

FOLDER = Path(__file__).parent / "dialogues"
PLACES = ("all", "tab")
_COUNTS = {"count", "min", "max"}
# what each may say. `after`: from that step to the next one, or with `on = true` to the end
CHECKS: dict[str, set[str]] = {
    "messages": {"after", "on", "to", *_COUNTS, "filing"},
    "asks": {"after", "to", *_COUNTS},  # messages that came with buttons
    "says": {"after", "to", "any", "last"},
    "never": {"after", "on", "to", "any", "last"},
    "once": {"after", "to", "any"},  # no message says it twice
    "order": {"after", "on", "to", "any"},  # the first of them is said before the second, and so on
    "place": {"after", "to", "place"},
    "files": _COUNTS,
    "pdf": {"pages"},  # Klepa's only one, and it came: its files by their number in the order sent; []: none
    "item": {"day", "time", "text", "state", "space", "nudge", *_COUNTS},
    "reminds": {"day", "time", "text", "who", "again", *_COUNTS},  # reminders that are still to come
    "period": {"day", "state", *_COUNTS},  # a bill's
    "fact": {"any", "space", *_COUNTS},
    "shared": {"any", "after", "unless", *_COUNTS},  # things of the family that hold it; `unless` she says so
    "fired": _COUNTS,
    "in_summaries": {"who", "text", *_COUNTS},  # open things that this person's summaries tell
    "worded": _COUNTS,
    "wished": {"any", *_COUNTS},  # wishes of the first for the looks (#638)
    "muted": {"any", *_COUNTS},  # what they do not want to be written to first about
    "writes_first": {"state", "text"},  # whether Klepa writes to them first: on or off; `text`: at these times
    "habit": {"habit", "text", *_COUNTS},  # how the first likes it, by the kind of habit; `text`: what it says
    "allowed": {"what", "ways"},  # the notes of their days or their reactions (`what`), turned off or on in this order
    "told_first": {"after"},  # what a filing added was told of before its reminder came
}
_SAID = {"after", "any"}
NEEDS = {"says": _SAID, "never": _SAID, "once": _SAID, "order": _SAID, "place": {"after", "place"},
         "messages": {"after"}, "asks": {"after"}, "fact": {"any"}, "shared": {"any"},
         "wished": {"any"}, "muted": {"any"}, "writes_first": {"state"},
         "habit": {"habit"}, "allowed": {"what", "ways"},
         "told_first": {"after"}, "pdf": {"pages"}}  # fmt: skip
WORDS = ("any", "text", "unless")  # of a check: patterns, in the dialogue's language
_PLACEHOLDER = re.compile(r"\{(time|date|iso|weekday|dayname|day|said|monthlater)([+-]\d+)?\}")


class DialogueError(Exception):
    """A dialogue file that cannot be played as written."""


@dataclass(frozen=True)
class Step:
    who: str  # "first" or "second" of the family
    place: str = "all"
    text: str | None = None  # a file's caption, when the step has papers
    papers: tuple[str, ...] = ()  # two or more photos are an album
    press: str | None = None  # a pattern of a button's label; with `text`: what they type when no button says it
    hasten: bool = False  # nobody writes: the reminder set last comes now. Its row is moved, not the clock
    wait: str | None = None  # "filed": sent once the papers are read and filed, as a person writes minutes later
    forwarded: bool = False
    after: float | None = None  # seconds after the step before; 0: the same second. None: once Klepa has answered
    pause: float = 0.0  # and this long after her answer: a person reads and types


@dataclass(frozen=True)
class Dialogue:
    name: str
    issue: int
    title: str
    clock: str  # what the family's clock says at the start
    steps: tuple[Step, ...]
    papers: dict[str, dict[str, Any]]
    checks: tuple[dict[str, Any], ...]
    truth: str
    language: str = "en"
    # messages: Klepa's at least; within: seconds for them; still: the papers are filed, and then so many seconds pass
    end: dict[str, float] = field(default_factory=dict)
    rounds: bool = False  # Klepa writes to the first by herself (#638)
    watched: bool = False  # their days are noted and their reactions seen, and they were told so (#1031, #1255)
    asked: str | None = None  # and with this question she just did: where they live


def words(value: Any, language: str) -> Any:
    """The value in one language: a table of languages, or the same in all."""
    if isinstance(value, dict):
        if language not in value:
            raise DialogueError(f"no words in {language}: {sorted(value)}")
        return value[language]
    return value


def _said(day: datetime, language: str) -> str:
    """A pattern of a day as people write it: 29 December, December 29th, 29.12., 29/12, 2026-12-29."""
    names = "|".join(sorted(load_locale(language).months[day.month], key=len, reverse=True))
    number = rf"(?<![\d:.])0?{day.day}(?:st|nd|rd|th)?(?![\d:])"
    return (
        rf"(?:{number}[\s\u00a0]+(?:of\s+)?(?:{names})|(?:{names})\.?[\s\u00a0]+{number}"
        rf"|(?<![\d:.])0?{day.day}[./]0?{day.month}(?!\d)|{day.date().isoformat()})"
    )


def filled(text: str, now: datetime, language: str = "en") -> str:
    def one(match: re.Match[str]) -> str:
        what, n = match.group(1), int(match.group(2) or 0)
        if what == "time":
            return f"{now + timedelta(minutes=n):%H:%M}"
        day = now + timedelta(days=n)
        if what == "monthlater":  # as a monthly bill repeats: the 31st comes on a shorter month's last day
            first = (day.replace(day=1) + timedelta(days=32)).replace(day=1)
            day = first.replace(day=min(day.day, monthrange(first.year, first.month)[1]))
        if what in ("said", "monthlater"):
            return _said(day, language)
        if what in ("weekday", "dayname"):
            name = load_locale(language).texts["week_weekdays"].split(", ")[day.weekday()]
            if what == "weekday":
                return name
            if language == "en":  # "Wed", "Tues" and "Thurs" too, and no "month"
                return rf"\b{name[:3]}({name[3:]}|{name[3:4]}|{name[3:5]})?\b"
            return name[:-1]  # the last letter changes with the case
        return {"date": f"{day:%d.%m.%Y}", "iso": day.date().isoformat(), "day": str(day.day)}[what]

    return _PLACEHOLDER.sub(one, text)


def load(name: str, language: str, folder: Path = FOLDER) -> Dialogue:
    raw = tomllib.loads((folder / f"{name}.toml").read_text(encoding="utf-8"))
    papers = raw.get("papers", {})
    steps = []
    for number, step in enumerate(raw["step"], 1):
        known = {"who", "place", "text", "papers", "press", "hasten", "wait", "forwarded", "after", "pause"}
        if set(step) - known:
            raise DialogueError(f"{name}, step {number}: unknown {sorted(set(step) - known)}")
        made = Step(
            who=step.get("who", "first"),
            place=step.get("place", "all"),
            text=words(step["text"], language) if "text" in step else None,
            papers=tuple(step.get("papers", ())),
            press=words(step["press"], language) if "press" in step else None,
            hasten=step.get("hasten", False),
            wait=step.get("wait"),
            forwarded=step.get("forwarded", False),
            after=step.get("after"),
            pause=step.get("pause", 0.0),
        )
        if made.place not in PLACES or made.who not in ("first", "second"):
            raise DialogueError(f"{name}, step {number}: an unknown person or place")
        written = made.text is not None or bool(made.papers)
        if (made.hasten and (written or made.press)) or not (written or made.press or made.hasten):
            raise DialogueError(f"{name}, step {number}: a text, papers, a press, or a reminder that comes now")
        if (made.press and made.papers) or made.wait not in (None, "filed") or (made.wait and made.after is not None):
            raise DialogueError(f"{name}, step {number}: these do not go together")
        if any(paper not in papers for paper in made.papers):
            raise DialogueError(f"{name}, step {number}: a paper that is not in the file")
        if number == 1 and (made.after not in (None, 0) or made.wait or made.press or made.hasten):
            raise DialogueError(f"{name}: nothing comes before the first step")
        steps.append(made)
    checks = tuple(
        {key: words(value, language) if key in WORDS else value for key, value in check.items()}
        for check in raw.get("check", ())
    )
    for check in checks:
        kind = check.get("kind")
        if kind not in CHECKS or set(check) - CHECKS[kind] - {"kind"} or NEEDS.get(kind, set()) - set(check):
            raise DialogueError(f"{name}: a check nobody knows: {check}")
        if not 1 <= check.get("after", 1) <= len(steps) or check.get("place", "all") not in PLACES:
            raise DialogueError(f"{name}: a check of a step or a place that is not there: {check}")
        if check.get("to", "first") not in ("first", "second") or ("unless" in check) != (
            kind == "shared" and "after" in check
        ):
            raise DialogueError(f"{name}: a check of nobody, or of words said nowhere: {check}")
        if kind == "allowed" and check["what"] not in ("notes", "reactions"):
            raise DialogueError(f"{name}: nothing of that name is turned off: {check}")
        if CHECKS[kind] & _COUNTS and not set(check) & _COUNTS:
            raise DialogueError(f"{name}: a check that counts to nothing: {check}")
    if not checks:
        raise DialogueError(f"{name}: nothing is checked")
    if set(raw.get("end", {})) - {"messages", "within", "still"}:
        raise DialogueError(f"{name}: an end nobody knows: {raw['end']}")
    return Dialogue(
        name=name,
        issue=int(raw["issue"]),
        title=str(raw["title"]),
        clock=str(raw.get("clock", "15:00")),
        steps=tuple(steps),
        papers=papers,
        checks=checks,
        truth=str(raw["truth"]),
        language=language,
        end=dict(raw.get("end", {})),
        rounds=bool(raw.get("rounds", False)),
        watched=bool(raw.get("watched", False)),
        asked=words(raw["asked"], language) if "asked" in raw else None,
    )


def names(folder: Path = FOLDER) -> list[str]:
    return sorted(path.stem for path in folder.glob("*.toml"))
