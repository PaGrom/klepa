"""An entry of Core's own among the modules (#737): it has no folder and no process. Core answers for it, in its own
words or with a stranger's, which are outside text as a module's are. A person has it only when it was given to them,
and it is there only where Core answers for it."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from ..host.served import clean
from ..links.desk import Said
from ..links.sent import ENTRY
from ..papers import DEBITED, KINDS
from .schema import one_line

DOES = ("show", "on", "off", "times", "days", "without", "with", "wish", "quiet", "undo")  # of rounds_mine
SAYS = ("mine", "everyone", "household", "unsure")  # whose the model takes a paper to be

# person, chat, the ledger row of the message the turn answers, the turn's attempt, the checked arguments -> what the
# model is told. It raises ToolRefused when it does not do it.
Ask = Callable[[str, int, int, str, dict[str, Any]], Awaitable[Said]]


@dataclass(frozen=True)
class Builtin:
    id: str
    title: str
    hint: str
    tools: Mapping[str, Mapping[str, Any]]  # as Installed.tools
    told_with: str = ""  # the tool of the module of that id with whose answers its lines go, not in every prompt
    changes: bool = False  # it changes or keeps something: refused, it did not (#1251, host/tools.py NOT_DONE)


LINKS = Builtin(
    ENTRY,
    "Links",
    "links_look: when the message is only a link, when a link is saved without words about it, or when they ask about "
    "it. Not for a link inside another request. Look before you save it, but do all else they ask first, or in "
    "the same step.",
    {
        "look": {
            "class": "builtin",
            "description": "Looks at a link of the person's message, by its number in it, from 1, and tells you what "
            "is there. All they ask goes into one question.",
            "logged": ("link",),
            "schema": {
                "type": "object",
                "properties": {"link": {"type": "integer"}, "question": {"type": "string"}},
                "required": ["link"],
            },
        }
    },
)
# Whether Klepa writes to a person first (#638): what they set of it themselves, in words (rounds/mine.py).
ROUNDS = Builtin(
    "rounds",
    "Writing first",
    "You look by yourself, at their times, whether there is something they should know, and write first: all they ask "
    "or change of that goes through rounds_mine. times: 09:00, 15:00, 20:00. days: 1, 2 (1 is Monday). without, with: "
    "mail, weather, web_search. wish: they want to hear when something outside happens or is known (tickets go on "
    "sale, a rink opens) and name no day; else it is a reminder. Their sentence, word for word. quiet, no more about "
    "it: this (your last one) or a sort. undo: w3, m5 from show.",
    {
        "mine": {
            "class": "builtin",
            "description": "How you write to them first. show: how it is set, what you looked at and wrote.",
            "logged": ("does",),
            "schema": {
                "type": "object",
                "properties": {
                    "does": {"type": "string", "enum": list(DOES)},
                    "value": {"type": "string"},
                },
                "required": ["does"],
            },
        }
    },
    changes=True,
)
BUILTINS: Mapping[str, Builtin] = {LINKS.id: LINKS, ROUNDS.id: ROUNDS}

# Of who has the mail module that came with Klepa, once a mailbox is linked (#986).
MAIL_KEEP = Builtin(
    "mail",
    "Mail",
    "mail_keep: debited is a bill whose money is plainly taken by itself (a direct debit that is set up, a card on "
    "file). When the mail does not say how a bill is paid, look in the file first: mail_file. In doubt, or when that "
    "is only offered or stands under an if: bill.",
    {
        "keep": {
            "class": "builtin",
            "description": "Keeps a file they ask for, or unasked a paper of the mail you talk about. "
            "mine, everyone: they say so now. household: the home's. Bill: sum, due 2027-01-20.",
            "logged": ("whose",),
            "schema": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "number": {"type": "integer"},
                    "kind": {"type": "string", "enum": [*KINDS, DEBITED]},
                    "whose": {"type": "string", "enum": list(SAYS)},
                    "sum": {"type": "string"},
                    "due": {"type": "string"},
                },
                "required": ["id", "number", "kind", "whose"],
            },
        }
    },
    told_with="read",
    changes=True,
)

# Of the owner alone, whether they have any or not (#1112, #1144): it changes nothing, a press on the card does.
MODULES_CARD = Builtin(
    "modules",
    "Modules",
    "",
    {
        "card": {
            "class": "builtin",
            "description": "A card in their service chat. all: what modules there are, or a new one. "
            "links, rounds (you write first), search (web): on, off.",
            "logged": ("which",),
            "schema": {
                "type": "object",
                "properties": {"which": {"type": "string", "enum": ["all", "links", "rounds", "search"]}},
                "required": ["which"],
            },
        }
    },
)

# Of everybody, given to nobody (#1267): what is new in Klepa herself (newsdesk.py).
NEWS = Builtin(
    "klepa",
    "Klepa",
    "",
    {
        "news": {
            "class": "builtin",
            "description": "What is new in Klepa. A month is 30.",
            "logged": ("days",),
            "schema": {"type": "object", "properties": {"days": {"type": "integer"}}, "required": ["days"]},
        }
    },
)

# To a member without links, who else hears only that she cannot (#1168).
NO_LINKS = "\n\nLinks are not looked at for them yet. If they want it, say that the owner can turn it on by asking you."


def builtin_lines(entry: Builtin) -> list[str]:
    """What the model is told of it."""
    lines = [one_line(f"{entry.id}_{name}", tool["schema"], tool["description"]) for name, tool in entry.tools.items()]
    return [clean(line) for line in (*lines, entry.hint) if line]
