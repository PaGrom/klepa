"""The links of a message, taken from what Telegram marked in it and never searched for in its text (#737)."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from typing import Any

ENTRY = "links"  # the entry's id among the modules (modules/builtin.py), here for who may not import that
MAX_LINKS = 3
_SCHEME = re.compile(r"[a-z][a-z0-9+.-]*://", re.IGNORECASE)


def links_of(message: Mapping[str, Any]) -> list[str]:
    """The first three addresses of a message as Telegram sent it, in order, repeats too. A bare name is one only where
    no full address stands beside it: Telegram marks "readme.md" as well."""
    found = [*_marked(message, "text", "entities"), *_marked(message, "caption", "caption_entities")]
    full = any(map(_SCHEME.match, found))
    links = [one for one in found if _SCHEME.match(one) or not full or any(sign in one for sign in "/?#")]
    return [one if _SCHEME.match(one) else f"https://{one}" for one in links[:MAX_LINKS]]


def _marked(message: Mapping[str, Any], words: str, marks: str) -> Iterator[str]:
    text, entities = message.get(words), message.get(marks)
    if not isinstance(text, str) or not isinstance(entities, list):
        return
    units = text.encode("utf-16-le", "surrogatepass")  # as Telegram counts
    for entity in entities:
        if not isinstance(entity, dict):
            continue
        if entity.get("type") == "text_link":
            url = entity.get("url")
            if isinstance(url, str) and url and url.isprintable():  # half a sign could not be journaled
                yield url
        elif entity.get("type") == "url" and (part := _part(units, entity.get("offset"), entity.get("length"))):
            yield part


def _part(units: bytes, offset: object, length: object) -> str | None:
    if type(offset) is not int or type(length) is not int or offset < 0 or not 0 < length <= len(units) // 2 - offset:
        return None
    try:
        return units[2 * offset : 2 * (offset + length)].decode("utf-16-le")
    except UnicodeDecodeError:  # it cuts a sign in two
        return None
