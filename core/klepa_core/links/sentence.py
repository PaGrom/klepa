"""What the reader of a page is given (#737), and what is kept of the text it gives back. The page is a stranger's, and
the reader may do whatever it says: so its words stand between marks they cannot close, and nothing that a tap follows,
no number to call and no name of the family comes out of the reader's text."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection

from ..host.served import CLOSE, OPEN, clean
from .look import Look

LIMIT = 200
LIMIT_WITH_QUESTION = 600
GONE = "\u2026"

_LINK_WITH_WORDS = re.compile(r"\[([^\[\]]*)\]\([^()\s]*\)")
_SIGNS = re.compile(r"\*|`|~~|__|\|\|")
_NOT_KEPT = re.compile(
    r"""
      \b[a-z][a-z0-9+.-]*://\S+                       # an address
    | \S*@\w[\w.-]*                                   # a mail address, a @name
    | (?<![\w/])/\w+                                  # a bot's command
    | (?<![\w.])\d+(?:\.\d+){3}(?![\w.])(?:[/:]\S*)?  # an address in numbers
    | [^\s.]+(?:\.[^\s.]+)*\.(?=[^\W\d_])[^\s.]{2,}\S*  # a bare name of a site: Telegram makes a link of many
    # the same written around: "evil[.]com", "evil (dot) com", "evil . com", or with another script's full stop
    | [^\s.\[({]+\s?[\[({]\s?(?:\.|dot)\s?[\])}]\s?\w\S*
    | (?-i:\b[a-z0-9-]+[ ]\.[ ]?[a-z]{2,}\b)\S*  # small letters: no new sentence begins there
    | [^\s.]+[\u3002\uff0e\uff61]\w\S*
    | \#\w*[^\W\d_]\w*|\$[^\W\d_]\w*                  # a tag
    # a number of 7 or more digits, with up to three signs between them; hours, shares, sizes and a row of numbers
    # are none
    | \+?\(?\d(?:(?:(?![:%\u00d7]|[,;]\s)[\W_]){0,3}\d){6,}
    """,
    re.VERBOSE | re.IGNORECASE,
)


def worth_reading(seen: Look) -> bool:
    """False for a page that shows no more than its site's name ("VK"): there is nothing to say of it."""
    if seen.description or seen.text or seen.own:
        return True
    title = _letters(seen.title)
    return title not in {_letters(part) for part in (seen.site, *seen.site.split("."))}


def page_text(seen: Look, question: str | None) -> str:
    """The message of the reader's run."""
    asked = f"Answer from this page: {_line(question)}" if question else "Say what this page is."
    page = [f"{name}: {_line(words)}" for name, words in _parts(seen) if words]
    if seen.text:
        page += ["text:", *(f"- {_line(line)}" for line in seen.text.split("\n"))]
    return "\n".join([asked, "", f"{OPEN}page of {_line(seen.site)}{CLOSE}", *page, f"{OPEN}end of the page{CLOSE}"])


def _parts(seen: Look) -> list[tuple[str, str]]:
    parts = [("title", seen.title), ("description", seen.description)]
    if seen.own is not None:
        price = f"{seen.own.price} {seen.own.currency}" if seen.own.price else ""
        stock = {True: "in stock", False: "sold out", None: ""}[seen.own.there]
        parts += [("price, by the page's data", price), ("stock, by the page's data", stock)]
    return parts


def checked(text: str, *, names: Collection[str] = (), known: str = "") -> str:
    """One paragraph, without formatting, links, @names, commands, long numbers and the family's names; "" when nothing
    is left. `names`: what the plugin may have put in the place of a stand-in the page had the model write. One that is
    in `known`, the page and the question, may stay, in another form of the word too."""
    text = _visible(text)
    for name in sorted({_visible(name) for name in names}, key=len, reverse=True):  # first: as the plugin wrote it
        if name and not _knows(known, name):
            text = re.sub(rf"(?<!\w){re.escape(name)}(?!\w)", GONE, text, flags=re.IGNORECASE)
    text = _NOT_KEPT.sub(GONE, _line(_SIGNS.sub("", _LINK_WITH_WORDS.sub(r"\1", text))))
    return text if any(char.isalnum() for char in text) else ""


def _knows(known: str, name: str) -> bool:
    """Whether a name stands in the page's own words; a longer one with another ending too, as the plugin knows it."""
    word = rf"{re.escape(name)}" if len(name) < 5 else rf"{re.escape(name[:-1])}\w{{0,3}}"
    return re.search(rf"(?<!\w){word}(?!\w)", known, re.IGNORECASE) is not None


def _line(text: str) -> str:
    """`clean` comes last: what it looks for may come together only when the line does."""
    return clean(_visible(text))


def _visible(text: str) -> str:
    """One line, without control and direction characters."""
    seen = "".join(char for char in text if char.isspace() or not unicodedata.category(char).startswith("C"))
    return " ".join(seen.split())


def _letters(text: str) -> str:
    return "".join(char for char in text.casefold() if char.isalnum())
