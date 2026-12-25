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
    | (?<!\w)(?:[\w-]+\.)+[^\W\d_]{2,}(?:[/:?\#]\S*)?   # a bare name of a site: Telegram makes a link of many
    | (?<![\w.])\d+(?:\.\d+){3}(?![\w.])              # an address in numbers
    | [\#$][^\W\d_]\w*                                # a tag
    | \+?\(?\d(?:[\s().\-/\u2010-\u2015]*\d){6,}      # a number of 7 or more digits
    """,
    re.VERBOSE | re.IGNORECASE,
)


def worth_reading(seen: Look) -> bool:
    """False for a page that shows no more than its site's name ("VK"): there is nothing to say of it."""
    if seen.description or seen.text:
        return True
    title = _letters(seen.title)
    return title not in {_letters(part) for part in (seen.site, *seen.site.split("."))}


def page_text(seen: Look, question: str | None) -> str:
    """The message of the reader's run."""
    asked = f"Answer from this page: {_line(question)}" if question else "Say what this page is."
    parts = (("title", seen.title), ("description", seen.description), ("text", seen.text))
    page = [f"{name}: {_line(words)}" for name, words in parts if words]
    return "\n".join([asked, "", f"{OPEN}page of {_line(seen.site)}{CLOSE}", *page, f"{OPEN}end of the page{CLOSE}"])


def checked(text: str, *, names: Collection[str] = (), known: str = "") -> str:
    """One paragraph, without formatting, links, @names, commands, long numbers and the family's names; "" when nothing
    is left. `names`: what the plugin may have put in the place of a stand-in the page had the model write. One that is
    in `known`, the page and the question, may stay, in another form of the word too."""
    text = _line(_SIGNS.sub("", _LINK_WITH_WORDS.sub(r"\1", _visible(text))))
    text = _NOT_KEPT.sub(GONE, text)
    words = known.casefold()
    for name in sorted(names, key=len, reverse=True):
        if name and name.casefold() not in words:
            text = re.sub(rf"(?<!\w){re.escape(name)}(?!\w)", GONE, text, flags=re.IGNORECASE)
    return text if any(char.isalnum() for char in text) else ""


def _line(text: str) -> str:
    """`clean` comes last: what it looks for may come together only when the line does."""
    return clean(_visible(text))


def _visible(text: str) -> str:
    """One line, without control and direction characters."""
    seen = "".join(char for char in text if char.isspace() or not unicodedata.category(char).startswith("C"))
    return " ".join(seen.split())


def _letters(text: str) -> str:
    return "".join(char for char in text.casefold() if char.isalnum())
