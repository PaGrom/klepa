"""What the rounds' small steps answer with (#638), and two tools that only a look has. They are no tools of anybody's
while the rounds are switched off."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ..knowledge import Refused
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
)
