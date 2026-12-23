"""A dialogue as data: who writes what, where and when, what must be true afterwards, and what the judge is told.

The words are in the languages of the file's tables (`{en = "...", ru = "..."}`), so the code holds none.
Placeholders count from the moment the text is sent: `{time+4}` is the clock four minutes later, `{date+1}` tomorrow.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

FOLDER = Path(__file__).parent / "dialogues"
PLACES = ("all", "tab")
_COUNTS = {"count", "min", "max"}
CHECKS: dict[str, set[str]] = {  # what each may say
    "messages": {"after", *_COUNTS},
    "says": {"after", "any", "last"},
    "never": {"after", "any", "last"},
    "place": {"after", "place"},
    "files": _COUNTS,
    "item": {"day", "time", *_COUNTS},
    "fired": _COUNTS,
    "worded": _COUNTS,
}
NEEDS = {"says": {"after", "any"}, "never": {"after", "any"}, "place": {"after", "place"}, "messages": {"after"},
         "item": {"day"}}  # fmt: skip
_PLACEHOLDER = re.compile(r"\{(time|date|iso)([+-]\d+)?\}")


class DialogueError(Exception):
    """A dialogue file that cannot be played as written."""


@dataclass(frozen=True)
class Step:
    who: str  # "first" or "second" of the family
    place: str = "all"
    text: str | None = None  # a file's caption, when the step has papers
    papers: tuple[str, ...] = ()  # two or more photos are an album
    press: str | None = None  # a part of a button's label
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
    end: dict[str, float] = field(default_factory=dict)  # messages: Klepa's at least; within: seconds for them


def words(value: Any, language: str) -> Any:
    """The value in one language: a table of languages, or the same in all."""
    if isinstance(value, dict):
        if language not in value:
            raise DialogueError(f"no words in {language}: {sorted(value)}")
        return value[language]
    return value


def filled(text: str, now: datetime) -> str:
    def one(match: re.Match[str]) -> str:
        n = int(match.group(2) or 0)
        if match.group(1) == "time":
            return f"{now + timedelta(minutes=n):%H:%M}"
        day = now + timedelta(days=n)
        return f"{day:%d.%m.%Y}" if match.group(1) == "date" else day.date().isoformat()

    return _PLACEHOLDER.sub(one, text)


def load(name: str, language: str, folder: Path = FOLDER) -> Dialogue:
    raw = tomllib.loads((folder / f"{name}.toml").read_text(encoding="utf-8"))
    papers = raw.get("papers", {})
    steps = []
    for number, step in enumerate(raw["step"], 1):
        known = {"who", "place", "text", "papers", "press", "forwarded", "after", "pause"}
        if set(step) - known:
            raise DialogueError(f"{name}, step {number}: unknown {sorted(set(step) - known)}")
        made = Step(
            who=step.get("who", "first"),
            place=step.get("place", "all"),
            text=words(step["text"], language) if "text" in step else None,
            papers=tuple(step.get("papers", ())),
            press=words(step["press"], language) if "press" in step else None,
            forwarded=step.get("forwarded", False),
            after=step.get("after"),
            pause=step.get("pause", 0.0),
        )
        if made.place not in PLACES or made.who not in ("first", "second"):
            raise DialogueError(f"{name}, step {number}: an unknown person or place")
        if (made.press is None) == (made.text is None and not made.papers):
            raise DialogueError(f"{name}, step {number}: a text, papers, or a press")
        if any(paper not in papers for paper in made.papers):
            raise DialogueError(f"{name}, step {number}: a paper that is not in the file")
        if number == 1 and made.after not in (None, 0):
            raise DialogueError(f"{name}: nothing comes before the first step")
        steps.append(made)
    checks = tuple(
        {key: words(value, language) if key == "any" else value for key, value in check.items()}
        for check in raw.get("check", ())
    )
    for check in checks:
        kind = check.get("kind")
        if kind not in CHECKS or set(check) - CHECKS[kind] - {"kind"} or NEEDS.get(kind, set()) - set(check):
            raise DialogueError(f"{name}: a check nobody knows: {check}")
        if not 1 <= check.get("after", 1) <= len(steps) or check.get("place", "all") not in PLACES:
            raise DialogueError(f"{name}: a check of a step or a place that is not there: {check}")
        if CHECKS[kind] & _COUNTS and not set(check) & _COUNTS:
            raise DialogueError(f"{name}: a check that counts to nothing: {check}")
    if not checks:
        raise DialogueError(f"{name}: nothing is checked")
    return Dialogue(
        name=name,
        issue=int(raw["issue"]),
        title=str(raw["title"]),
        clock=str(raw.get("clock", "15:00")),
        steps=tuple(steps),
        papers=papers,
        checks=checks,
        truth=str(raw["truth"]),
        end=dict(raw.get("end", {})),
    )


def names(folder: Path = FOLDER) -> list[str]:
    return sorted(path.stem for path in folder.glob("*.toml"))
