"""CHANGELOG.md as Klepa reads it (#1267): the one place where the authors write what a family notices. It ships inside
the package. A line may end in `<!-- needs: mail -->`, which GitHub does not show: whoever lacks one of the things
named there hears nothing of the line. `owner or rounds` is for the owner, and for whoever has it."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from .releases import parse_version

NAME = "CHANGELOG.md"
LINE_CHARS = (10, 250)
OWNER, REACTIONS, WEB_SEARCH = "owner", "reactions", "web-search"
NEEDS = frozenset({OWNER, REACTIONS, WEB_SEARCH})  # beside the modules and Core's own entries
_HEADING = re.compile(r"## (.+) - .*?(\d{4}-\d{2}-\d{2})")
_NAME = r"[a-z]+(?:-[a-z]+)*"
_NEED = rf"{_NAME}(?: or {_NAME})*"
_LINE = re.compile(rf"- (.+?)(?: <!-- needs: ({_NEED}(?:, {_NEED})*) -->)?")


class Line(NamedTuple):
    version: str  # of several under one heading the last
    day: str
    kind: str  # "Added", "Changed", "Fixed", "Security"
    text: str
    needs: tuple[frozenset[str], ...]  # of each set one

    def is_for(self, on: Callable[[str], bool]) -> bool:
        return all(any(on(name) for name in names) for names in self.needs)


def shipped() -> Path:
    """Beside the code in a wheel (pyproject.toml puts it there), at the top of a checkout."""
    here = Path(__file__).resolve().parent
    return here / NAME if (here / NAME).exists() else here.parents[1] / NAME


def parse(text: str) -> list[Line]:
    """The newest first, as they stand. A line whose remark cannot be read is left out: it may be for somebody else."""
    found: list[Line] = []
    version = day = kind = ""
    for row in text.splitlines():
        if row.startswith("## "):
            head = _HEADING.fullmatch(row.strip())
            named = [] if head is None else re.findall(r"\[(\d+\.\d+\.\d+)\]", head[1])
            version, day = (max(named, key=parse_version), head[2]) if head is not None and named else ("", "")
            kind = ""
        elif row.startswith("### "):
            kind = row.removeprefix("### ").strip()
        elif version and (line := _LINE.fullmatch(row.strip())) is not None and "<!--" not in line[1]:
            needs = tuple(frozenset(need.split(" or ")) for need in line[2].split(", ")) if line[2] else ()
            found.append(Line(version, day, kind, line[1], needs))
    return found


def read(path: Path | None = None) -> list[Line]:
    return parse((path or shipped()).read_text(encoding="utf-8"))
