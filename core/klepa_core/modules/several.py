"""One answer out of several accounts (#1173), and what is said of what is new (#1174).

An id of a thing carries its account's number: `2-11.345`. Account 1's has none, as it was when there was one alone.
Core puts the number there and takes it away again; the module knows of its own account only."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, tzinfo
from itertools import chain, zip_longest
from typing import Any

from .accounts import Mark
from .process import Answer

# the names of what a result was of, all that a later turn may know of it: numbers, so that nothing else gets in
ITEM = re.compile(r"[0-9]{1,10}\.[0-9]{1,10}")
MAX_ITEMS = 20
_FULL = re.compile(rf"(?:([0-9]{{1,3}})-)?({ITEM.pattern})")
MOST_NEW = 9_999
SENDER_CHARS = 254
_SENDER = re.compile(r"[^\s@<>\"',;|]+@[^\s@<>\"',;|]+")
LINE_CHARS = 200  # what Core writes above an account's part, but for the address


@dataclass(frozen=True)
class News:
    """What a module says is new, for Core's own use: no word of a stranger's."""

    new: int
    newest: str | None
    newsletters: int | None
    items: tuple[str, ...] = ()  # the ids it listed, the newest at the most


def with_account(tool: Mapping[str, Any]) -> dict[str, Any]:
    """The tool as it is offered to who has more than one account."""
    schema = tool["schema"]
    fields = {**schema.get("properties", {}), "account": {"type": "string"}}
    return {**tool, "schema": {**schema, "properties": fields}}


def split(item: str) -> tuple[int, str] | None:
    """The account's number, and the id as its module knows it."""
    match = _FULL.fullmatch(item.strip())
    return None if match is None else (int(match[1] or 1), match[2])


def joined(number: int, item: str) -> str:
    return item if number == 1 else f"{number}-{item}"


def numbered(text: str, items: Sequence[str], number: int) -> str:
    """The number before each id the module named, where one begins a line; elsewhere it may be anything."""
    if number == 1 or not items:
        return text
    named = "|".join(re.escape(one) for one in sorted(set(items), key=len, reverse=True))
    return re.sub(rf"^(?:{named})(?![0-9.])", lambda found: joined(number, found[0]), text, flags=re.MULTILINE)


def shared_out(items: Sequence[Sequence[str]]) -> list[str]:
    """The first of each account, then the second of each, as many as a stub may hold."""
    return [one for one in chain.from_iterable(zip_longest(*items)) if one is not None][:MAX_ITEMS]


def things_of(answer: Answer) -> list[tuple[str, str | None]]:
    """What the answer returned, by id, and the address each is from (#638): numbers and an address, and no other word
    of the module's."""
    found: dict[str, str | None] = {}
    for one in answer.things[:MAX_ITEMS]:
        if isinstance(one, dict) and isinstance(one.get("id"), str) and ITEM.fullmatch(one["id"]):
            sender = one.get("from")
            if not isinstance(sender, str) or len(sender) > SENDER_CHARS or not _SENDER.fullmatch(sender):
                sender = None
            found[one["id"]] = None if sender is None else sender.lower()
    return list(found.items())


def news_of(answer: Answer) -> News | None:
    if answer.new is None or answer.new < 0:
        return None
    newest = answer.newest if answer.newest is not None and ITEM.fullmatch(answer.newest) else None
    letters = answer.newsletters
    return News(
        min(answer.new, MOST_NEW),
        newest,
        letters if letters is not None and 0 <= letters <= MOST_NEW else None,
        tuple(one for one in answer.items if ITEM.fullmatch(one))[:MAX_ITEMS],
    )


def news_line(news: News, mark: Mark, shown: int, zone: tzinfo, *, among: bool) -> str:
    """`among`: other accounts share the answer, so this one alone would show more."""
    if mark.at is None:
        since, why = "in the last 24 hours", " They never asked before, so say that it is of these 24 hours."
    else:
        since, why = f"since {datetime.fromtimestamp(mark.at, zone):%A, %Y-%m-%d %H:%M}", ""
    if news.new == 0:
        return f"Nothing new {since}.{why}"
    line = f"New {since}: {news.new}.{why}"
    if shown < news.new:
        line += f" The newest {shown} are here, {news.new - shown} older ones are not shown."
        line += " For more of them ask this account alone." if among else ""
    return line
