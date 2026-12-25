"""An entry of Core's own among the modules (#737): it has no folder and no process, and its answers are Core's words,
not outside text. A person has it only when it was given to them, and it is there only where Core answers for it."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from ..host.served import clean
from .schema import one_line

# person, chat, the ledger row of the message the turn answers, the checked arguments -> what the model is told.
# It raises ToolRefused when it does not do it.
Ask = Callable[[str, int, int, dict[str, Any]], str]


@dataclass(frozen=True)
class Builtin:
    id: str
    title: str
    hint: str
    tools: Mapping[str, Mapping[str, Any]]  # as Installed.tools


LINKS = Builtin(
    "links",
    "Links",
    "links_look: when the message is only a link, when a link is saved with no words about it, or when they ask about "
    "it. Not for a link inside another request. Do not call again for the same question. A bare name without https:// "
    "does not count beside a full address.",
    {
        "look": {
            "class": "builtin",
            "description": "Looks at a link of the person's message, by its number in it, from 1. All they ask goes "
            "into one question. Core tells them what is there.",
            "schema": {
                "type": "object",
                "properties": {"link": {"type": "integer"}, "question": {"type": "string"}},
                "required": ["link"],
            },
        }
    },
)
BUILTINS: Mapping[str, Builtin] = {LINKS.id: LINKS}


def builtin_lines(entry: Builtin) -> list[str]:
    """What the model is told of it."""
    lines = [one_line(f"{entry.id}_{name}", tool["schema"], tool["description"]) for name, tool in entry.tools.items()]
    return [clean(line) for line in (*lines, entry.hint)]
