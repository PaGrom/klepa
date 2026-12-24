"""What was wrong with a message that should have been a password, and where a linking stands (#890). Core takes such
messages before the model sees them, so without this the model would guess. Nothing here holds a word of them: a try is
kept as a code alone, `letters:15` or `signs`."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Any

from .bundle import Field, spaced
from .mailserver import LETTERS_LONG, Service, letters

MOST_REASONS = 4  # the model is told the last kinds of them
_REASONS = {
    "signs": f"it had digits or other signs, and it is {LETTERS_LONG} letters",
    "words": "there was something besides the password in it",
    "form": "it did not look like what was asked for",
    "early": "it came before they answered Klepa's question",
    "server": "the mail server did not accept it",
    "service": "the service did not accept it",
    "failed": "it could not be checked just then",
}
_ENDINGS = {
    "later": "its mail server could not be found out just now, and they may ask again later",
    "browser": "that service lets nobody in with a password, only by a sign-in in the browser",
    "no_imap": "that service has no IMAP, so no other program can read its mail",
    "home": "that server is in a home network, which Klepa cannot reach",
    "none": "no mail server was found, and they should write its name",
}
_ONLY_THIS = "Answer questions about it from these lines alone; what they do not say, you do not know."


def wrong(text: str, service: Service | None, secret: Field) -> str:
    """The code of what was wrong. `service`: of a mailbox, else None."""
    if service is None:
        return "form"
    if service.pattern is None or secret.among(text, anywhere=True):
        return "words"
    bare = re.sub("[ -]", "", "".join(spaced(text).split()))
    return f"letters:{len(bare)}" if re.fullmatch("[A-Za-z]+", bare) else "signs"


def standing(
    title: str,
    tool: str,
    state: Mapping[str, Any] | None,
    tries: Mapping[str, int],
    *,
    left: float,
    trying: bool,
    ended: bool,
    cancel: str,
) -> str | None:
    """Where it stands, for the model. `left`: seconds till the wait is over; None when there is nothing to say."""
    here = f"Linking of {title}: "
    if trying:
        return here + "the password they sent is being tried right now. Klepa's own message says how it went."
    if ended:
        why = _ENDINGS.get(str((state or {}).get("ending")))
        return None if why is None else f"{here}Klepa told them why it cannot go on: {why}. {_ONLY_THIS}"
    if left <= 0:
        return f"{here}The half hour is over, and nothing is linked. If they want to go on, call {tool} again."
    leave = f"To leave it they write: {cancel}."
    if state is not None and state.get("offered"):
        return f"{here}Klepa sent them a button that carries the right address. The next step is their press. {leave}"
    if state is not None and not state["pressed"]:
        return f"{here}Klepa asked them about the mail server, with buttons. The next step is their Yes or No. {leave}"
    pictures = tries.get("file", 0)
    refused = {code: count for code, count in tries.items() if code != "file"}
    parts = [
        f"{here}Klepa waits for the password, for {math.ceil(left / 60)} more minutes. The next step: the person sends "
        "it as text, alone in a message, in this chat. Klepa takes such messages before you see them, and answers "
        "them herself."
    ]
    if refused:
        whys = "; ".join(_reason(code, count) for code, count in list(refused.items())[-MOST_REASONS:])
        parts.append(f"Refused so far: {sum(refused.values())} ({whys}).")
    if pictures:
        parts.append(f"Pictures or files not opened: {pictures}, as the password may be on them.")
    parts.append(
        f"There is no form, page or log for it. {_ONLY_THIS} Never ask to see it, never say that one was right, and do "
        f"not call {tool} again. {leave}"
    )
    return " ".join(parts)


def _reason(code: str, count: int) -> str:
    kind, _, many = code.partition(":")
    why = f"{many} letters came instead of {LETTERS_LONG}" if kind == "letters" else _REASONS.get(kind, kind)
    return why if count == 1 else f"{count} x {why}"


def unmarked(text: str) -> str:
    """OpenClaw writes a message's formatting into its text as Markdown, and a password copied from a page often has
    some: bold comes as **...**. This is for when the message as Telegram sent it is not at hand. The plugin's
    Waits.unmarked is the same (tests/adapter/word_cases.json)."""
    bare = text
    while (inner := _inside(bare.strip())) is not None:
        bare = inner
    loose = re.sub("[*_~|`]", "", bare)  # a part of it may be bold
    return loose if letters(loose) is not None else bare


def _inside(text: str) -> str | None:
    """What the marks around the whole text hold; None when there are none."""
    if text and all(line.startswith(">") for line in text.split("\n")):
        return "\n".join(line[1:].removeprefix(" ") for line in text.split("\n"))
    block = re.fullmatch(r"(`{3,})[^\n`]*\n(.+?)\n?\1", text, re.DOTALL)
    code = re.fullmatch(r"(`+)(?!`)(.+?)(?<!`)\1", text, re.DOTALL)
    if (found := block or code) is not None:
        return found[2].strip()
    other = re.fullmatch(r"(\*\*|__|~~|\|\||_)(.+)\1", text, re.DOTALL)
    return None if other is None or other[1] in other[2] else other[2]
