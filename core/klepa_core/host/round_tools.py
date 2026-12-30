"""What the rounds' small steps answer with (#638), and the tools that only a look has. Nobody else is shown
them."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ..knowledge import Refused
from ..rounds.again import BECAUSE
from ..rounds.endings import DO, LEAVE
from ..rounds.sorts import SORTS
from .tools import Caller, Tool, ToolBox, ToolRefused


def _answer(kind: str) -> Callable[[ToolBox, Caller, dict[str, Any]], Any]:
    def run(box: ToolBox, caller: Caller, params: dict[str, Any]) -> Any:
        if box.steps is None or caller.step is None or caller.step[0] != kind:
            raise ToolRefused("no such step here")
        try:
            return box.steps.answer(caller.step, params["lines"])
        except Refused as exc:
            raise ToolRefused(str(exc)) from None

    return run


def _in_a_look(box: ToolBox, caller: Caller, params: dict[str, Any]) -> Any:
    raise ToolRefused("only a look of the rounds has this")  # a look's calls go to it by another way (ToolBox._called)


ROUND_TOOLS: tuple[Tool, ...] = (
    Tool(
        "pick",
        "Name the remarks that matter to a plan.",
        {
            "lines": {
                "type": "string",
                "description": 'one line for each: "plan\'s number: remark\'s number"; "-" for none',
            }
        },
        ("lines",),
        _answer("pick"),
    ),
    Tool(
        "places",
        "Where this person lives, and where they are on which days.",
        {"lines": {"type": "string", "description": 'one line for each place, as you were told; "-" for none'}},
        ("lines",),
        _answer("places"),
    ),
    Tool(
        "when_it_matters",
        "Beside each remark, when it would matter.",
        {"lines": {"type": "string", "description": 'one line for each: "number: words, words"'}},
        ("lines",),
        _answer("when"),
    ),
    Tool(
        "questions",
        "The questions worth asking outside, each as the tool takes it.",
        {"lines": {"type": "string", "description": 'one on each line, three at most; "-" for none'}},
        ("lines",),
        _answer("clean"),
    ),
    Tool(
        "remembered",
        "What the person and the family once said, of any age, by a word or two of it.",
        {"words": {"type": "string"}},
        ("words",),
        _in_a_look,
    ),
    Tool(
        "ask_outside",
        "Questions to put outside once somebody else's words are in view: about one matter, for one tool. You are "
        "given up to three, to be put word for word.",
        {
            "about": {"type": "string", "description": "the matter's number"},
            "tool": {"type": "string", "description": "web_search, or a module's tool that asks outside"},
        },
        ("about", "tool"),
        _in_a_look,
    ),
    Tool(
        "bring",
        "The one find of this look; it ends the look.",
        {
            "about": {
                "type": "array",
                "items": {"type": "string"},
                "description": "the numbers of the matters or mails it is about",
            },
            "sort": {
                "type": "string",
                "enum": list(SORTS),
                "description": "needed and nice to have are for a find that rests on an old thing, and only for it",
            },
            "text": {"type": "string", "description": "the whole message, 500 characters at most"},
            "until": {"type": "string", "description": "YYYY-MM-DD HH:MM, after which it is of no use"},
            "do": {"type": "string", "enum": list(DO), "description": "what they may want done with it"},
            "from": {
                "type": "string",
                "description": "what it rests on, once anything outside was asked or read: the site's bare name, the "
                "module, or several with commas; family, when all of it is from the family's own things",
            },
            "interest": {"type": "string", "description": "the wish it answers, by its number (w1)"},
            "also": {
                "type": "array",
                "items": {"type": "string"},
                "description": "up to three other matters worth a look the next time, by number",
            },
        },
        ("about", "sort", "text"),
        _in_a_look,
    ),
    Tool(
        "leave",
        "Nothing deserves a message; it ends the look.",
        {"why": {"type": "string", "enum": list(LEAVE)}},
        ("why",),
        _in_a_look,
    ),
    Tool(
        "look_again",
        "It is not known yet, and you know when it will be: look again then. It ends the look.",
        {
            "about": {"type": "string", "description": "the matter's number"},
            "at": {"type": "string", "description": "YYYY-MM-DD HH:MM"},
            "because": {"type": "string", "enum": list(BECAUSE)},
        },
        ("about", "at", "because"),
        _in_a_look,
    ),
    Tool(
        "ask_town",
        "Ask them where they live, once, where you were told that you may. It ends the look.",
        {
            "about": {"type": "string", "description": "the number of the matter that needs it"},
            "text": {"type": "string", "description": "the whole question, short"},
        },
        ("about", "text"),
        _in_a_look,
    ),
)
