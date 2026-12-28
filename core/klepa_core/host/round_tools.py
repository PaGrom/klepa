"""What the rounds' small steps answer with (#638). They are no tools of anybody's while the rounds are switched off."""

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
            return box.steps.of_kind[kind].note(caller.step[1], params["lines"])
        except Refused as exc:
            raise ToolRefused(str(exc)) from None

    return run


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
)
