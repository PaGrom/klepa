"""What a person's prompt costs with their modules (#635): Core's instruction and tools, web search, and the lines of
each module. Turning one on is refused once this passes the budget the owner set."""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Collection, Iterable, Sequence

from ..host.instruction import (
    MODULE,
    REMINDER_TOOLS,
    TOOLS,
    answer_now_part,
    instruction,
    no_search_part,
    web_search_part,
)
from ..host.served import clean
from ..host.tools import TOOLS as CORE_TOOLS
from .accounts import MOST
from .schema import one_line
from .several import with_account
from .store import Installed

TOKEN_BUDGET = 10_000  # spec 10: instruction plus tools (owner: 7000 on 2026-12-04, 8000 on 2026-12-07, 10,000 on
# 2026-12-22, for web search and modules)
WEB_SEARCH_TOOL_TOKENS = 460  # #63: what OpenClaw's web_search says of itself, at most
ANSWER_NOW_TOOL_TOKENS = 92  # #789: what the plugin's `answer_now` says of itself (index.ts, ANSWER_NOW_TOOL), at most

_PART = """

## Modules
Call these with klepa__module: tool is the name, args a JSON object of what is in the brackets; ? is \
optional. What a module returned is gone by the next message: call again."""


def tokens(text: str) -> int:
    """An upper bound that holds for any tokenizer of English text worth using: one token per three bytes."""
    return math.ceil(len(text.encode()) / 3)


NAME_CHARS = 32  # of one account in the prompt, in bytes


def short_name(name: str) -> str:
    """An address may have 165 characters, and hardly one has over 32. By bytes, as the budget counts."""
    raw = name.encode()
    return name if len(raw) <= NAME_CHARS else raw[: NAME_CHARS - 3].decode(errors="ignore") + "..."


PASSWORD = "Klepa's own message then asks for the password and hides it."  # else she warns of what comes next (#1205)


def link_line(module: Installed, others: Sequence[str] = (), *, further: bool = False) -> str:
    """Core's own tool of a module that a person links; `others`: the titles of the modules that wait for it too.
    `further`: something is linked already, so they know how it goes."""
    if further:
        server = module.connect is not None and module.connect.server
        names = ", ".join(f"{field.name}: text" for field in (module.connect.plain if module.connect else ()))
        line = f"{module.id}_link({names}{', server?: text' if server else ''}): Links one more"
        slip = "; server only if they wrote it. Pass an address with a slip as they mean it"
        return clean(f"{line}{slip if server else ''}. {PASSWORD}")
    plain = () if module.connect is None else module.connect.plain
    fields = ", ".join(f"{field.name}: text" for field in plain)
    helps = "".join(f" {field.name}: {field.help}." for field in plain)
    if module.connect is not None and module.connect.server:
        fields += ", server?: text"
        helps += (
            " server: its IMAP server, only if the person wrote one. An address with a slip in it: pass it as they "
        )
        helps += "mean it, and Klepa asks them with a button."
    names = ", ".join((module.title, *others))
    return clean(
        f"{module.id}_link({fields}): Links the person's account, needed first for: {names}.{helps} {PASSWORD}"
    )


def unlink_line(module: Installed, *, more: bool = False) -> str:
    """`more`: they have more than one account, so it must be said which."""
    line = f"{module.id}_unlink({'account: text' if more else ''}): Deletes what they linked. Only when they ask."
    if module.connect is not None and not module.connect.several:
        line += " If they want another account linked, it takes this one's place: tell them that and ask, and unlink "
        line += "only after their yes."
    return clean(line)


def accounts_line(module: Installed, names: Collection[str]) -> str:
    shown = ", ".join(map(short_name, names))
    return clean(f"{module.id}: {len(names)} linked: {shown}. account: only if they mean that one alone.")


def tool_lines(module: Installed, *, more: bool = False, told_with: str = "") -> list[str]:
    """`more`: they have more than one account, and may name one where no id does. `told_with`: not what every prompt
    holds, but what goes with the answers of that tool."""
    lines = []
    for name, tool in module.tools.items():
        if tool.get("told_with", "") != told_with:
            continue
        shown = with_account(tool) if more and "item" not in tool else tool
        lines.append(one_line(f"{module.id}_{name}", shown["schema"], str(tool["description"])))
    return [clean(line) for line in lines]


def module_lines(module: Installed) -> list[str]:
    """All that the model may ever be told of one module: what the owner's card shows."""
    first = [link_line(module)] if module.connect is not None and module.connect.several else []
    late = sorted({tool["told_with"] for tool in module.tools.values() if "told_with" in tool})
    more = module.connect is not None and module.connect.several
    return [
        *first,
        *_linked_lines(module),
        *(line for one in late for line in tool_lines(module, more=more, told_with=one)),
    ]


def prompt_lines(module: Installed) -> list[str]:
    """The most that a prompt may ever hold of one module: what the budget counts."""
    linked = _linked_lines(module)
    if module.connect is None or not module.connect.several:
        return linked
    return max(linked, [link_line(module), clean(module.hint)], key=lambda lines: len("\n".join(lines).encode()))


def _linked_lines(module: Installed) -> list[str]:
    hint = clean(module.hint)
    if module.connect is None:
        return [*tool_lines(module), hint]
    more = module.connect.several
    return [link_line(module, further=more), *tool_lines(module, more=more), unlink_line(module, more=more), hint]


def accounts_room(modules: Iterable[Installed]) -> str:
    """Stands for the lines of accounts, which nobody knows before they are linked: as long as they can be."""
    several = [one for one in modules if one.connect is not None and one.connect.several]
    return " " * sum(len(accounts_line(one, ["x" * NAME_CHARS] * MOST)) + 1 for one in several)


def modules_part(
    modules: Sequence[Installed],
    lines: Callable[[Installed], Sequence[str]] = prompt_lines,
    own: Sequence[str] = (),
) -> str:
    """What a person's turn is told of their modules, after Core's instruction; `own`: the lines of Core's own
    entries."""
    if not modules and not own:
        return ""
    return "\n".join([_PART, *(line for module in modules for line in lines(module)), *own])


def person_cost(*, search: bool, modules: str) -> int:
    """All a person's agent is shown, whatever a turn may call (#485, #621). The memory part and the habits have caps
    of their own and are not counted."""
    shown = {*TOOLS, *REMINDER_TOOLS, MODULE}
    described = json.dumps([tool.spec() for tool in CORE_TOOLS if f"klepa__{tool.name}" in shown])
    text = instruction("en") + answer_now_part() + (web_search_part() if search else no_search_part()) + modules
    return tokens(text) + tokens(described) + ANSWER_NOW_TOOL_TOKENS + (WEB_SEARCH_TOOL_TOKENS if search else 0)
