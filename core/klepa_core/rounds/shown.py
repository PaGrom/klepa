"""What a look has been shown so far (#638): the picture, what its tools answered, and what came from outside.

A find is measured against it, so that no day, time or sum in it is of the model's own making. It is kept in memory
alone, as long as the look is on: it holds strangers' words, and those are written nowhere. A restart ends the look.
"""

from __future__ import annotations

import json
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

OWN, PAPER, WEB = "", "paper", "web"


@dataclass(frozen=True)
class Piece:
    source: str  # OWN, PAPER, WEB, or a module's id
    text: str
    hosts: frozenset[str] = frozenset()  # of WEB: the sites that were found
    results: int = 0  # and how many results there were


def bare_host(address: str) -> str:
    """The site of an address, or of a bare name; "" when it is none."""
    address = address.strip().lower()
    try:
        host = urlsplit(address if "://" in address else f"//{address}").hostname
    except ValueError:
        return ""
    return (host or "").rstrip(".").removeprefix("www.")


def of_search(text: str) -> Piece:
    """What a search of the web brought: the results alone. Her own question stands around them and proves nothing, and
    a site that a result only speaks of is not where it is from. What cannot be read as results is none."""
    try:
        answer: Any = json.loads(text)
    except ValueError:
        answer = None
    lists = [one for one in answer.values() if isinstance(one, list)] if isinstance(answer, dict) else []
    urls = [one["url"] for found in lists for one in found if isinstance(one, dict) and isinstance(one.get("url"), str)]
    return Piece(WEB, json.dumps(lists, ensure_ascii=False), frozenset(map(bare_host, urls)) - {""}, len(urls))


class Shown:
    def __init__(self) -> None:
        self._of: dict[int, list[Piece]] = {}

    def add(self, look: int, text: str, source: str = OWN) -> None:
        self.put(look, Piece(source, text))

    def put(self, look: int, piece: Piece) -> None:
        self._of.setdefault(look, []).append(piece)

    def ended(self, look: int) -> None:
        self._of.pop(look, None)

    def text(self, look: int, of: Collection[str] | None = None) -> str:
        """All of it, or what the family has itself, its papers with it, and what is from these sources."""
        return "\n".join(one.text for one in self._of.get(look, ()) if _is_of(one, of))

    def loose(self, look: int, of: Collection[str] | None = None) -> str:
        """What others wrote, who write an hour in ways of their own."""
        return "\n".join(one.text for one in self._of.get(look, ()) if one.source != OWN and _is_of(one, of))

    def outside(self, look: int) -> set[str]:
        """Where something came from: WEB, and modules by id."""
        return {one.source for one in self._of.get(look, ())} - {OWN, PAPER}

    def hosts(self, look: int) -> set[str]:
        """The sites that the searches of this look found."""
        return {host for one in self._of.get(look, ()) for host in one.hosts}


def _is_of(piece: Piece, of: Collection[str] | None) -> bool:
    return of is None or piece.source in (OWN, PAPER) or piece.source in of
