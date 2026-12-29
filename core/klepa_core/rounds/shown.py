"""What a look has been shown so far (#638): the picture, what its tools answered, and what came from outside.

A find is measured against it, so that no day, time or sum in it is of the model's own making. It is kept in memory
alone, as long as the look is on: it holds strangers' words, and those are written nowhere. A restart ends the look.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

OWN, PAPER, WEB = "", "paper", "web"
_HOST = re.compile(r"https?://(?:[^\s/@\"'<>\\]*@)?([a-z0-9.-]+\.[a-z]{2,})", re.IGNORECASE)


@dataclass(frozen=True)
class Piece:
    source: str  # OWN, PAPER, WEB, or a module's id
    text: str


def bare_host(text: str) -> str:
    return text.strip().lower().rstrip(".").removeprefix("www.")


class Shown:
    def __init__(self) -> None:
        self._of: dict[int, list[Piece]] = {}

    def add(self, look: int, text: str, source: str = OWN) -> None:
        self._of.setdefault(look, []).append(Piece(source, text))

    def ended(self, look: int) -> None:
        self._of.pop(look, None)

    def text(self, look: int, *, outside: bool = True) -> str:
        """All of it; without `outside` what the family has itself, its papers with it."""
        own = (OWN, PAPER)
        return "\n".join(one.text for one in self._of.get(look, ()) if outside or one.source in own)

    def loose(self, look: int, *, outside: bool = True) -> str:
        """What others wrote, who write an hour in ways of their own."""
        return "\n".join(
            one.text for one in self._of.get(look, ()) if one.source == PAPER or (outside and one.source != OWN)
        )

    def outside(self, look: int) -> set[str]:
        """Where something came from: WEB, and modules by id."""
        return {one.source for one in self._of.get(look, ())} - {OWN, PAPER}

    def hosts(self, look: int) -> set[str]:
        """The sites that the searches of this look named."""
        found = [one.text for one in self._of.get(look, ()) if one.source == WEB]
        return {bare_host(host) for text in found for host in _HOST.findall(text)}
