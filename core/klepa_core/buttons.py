"""The wire form of Core's buttons (#273, v3 phase 1a).

Every button carries `klepa:<id>`, where `<id>` is its `button_action` row: 128 random bits, with the chat, the
message, the expiry and `used_at` kept in the row. Under OpenClaw's Telegram channel the Klepa plugin claims presses
by this namespace. Bare ids, sent before the change, are still read.
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Final

PREFIX: Final = "klepa:"
SERVER_ACTION: Final = "module_server:"  # yes or no to a mailbox's server (#880), and the ask it is of
MAIL_ACTION: Final = "mail_whose:"  # for all, or only the person's: a paper out of their mail (#986)
ROUNDS_ACTION: Final = "rounds:"  # whether she may write first, asked of the person (#638)
FIND_ACTION: Final = "find:"  # under what she wrote first, by the find's number (#638)
WATCH_ACTION: Final = "watch:"  # whether pages are watched on after a restore (#1125)
BILL_ACTION: Final = "mail_bill:"  # theirs, for all or alone, or not theirs: a bill out of their mail (#986)
# #377: a second tap this soon after a button was used is the same press, told nothing (one tap often lands twice)
DOUBLE_TAP_SECONDS: Final = 3.0
LABEL_ROOM: Final = 34  # what a phone shows of a button as wide as its message; past it the label is cut


def callback_data(action_id: str) -> str:
    """What a button carries for the row `action_id`."""
    return PREFIX + action_id


def button_id(data: object) -> str:
    """The row id a press carries, in either form; anything else reads as itself and matches no row."""
    text = str(data or "")
    return text[len(PREFIX) :] if text.startswith(PREFIX) else text


def used_lately(used_at: object, now: float, seconds: float = DOUBLE_TAP_SECONDS) -> bool:
    """A button used within `seconds` before `now`. `used_at` is either form Core writes: Core's clock as a number,
    or an ISO time; anything else, or a time ahead of `now`, is not lately."""
    if not isinstance(used_at, str):
        return False
    try:
        at = float(used_at)
    except ValueError:
        try:
            at = datetime.fromisoformat(used_at).timestamp()
        except ValueError:
            return False
    return 0 <= now - at <= seconds


def named_labels(
    template: str, alone: str | None, names: Sequence[str], room: int, *, numbers: bool = False
) -> tuple[list[str], list[str]]:
    """The labels of a message's buttons, one per thing named, and the lines to add to its text. A label is never cut
    in the middle (the owner, 2026-12-22): names that all fit are on the buttons; the only one that does not needs no
    name (`alone`, None when the message names other things too), the message says it; several are numbered in the
    text, and the buttons carry the numbers. Only when the text has no `room` (characters) for that list are the names
    cut. `numbers`: never the names, which read as what a press does ("Pay the tax", the owner, 2026-12-22)."""
    labels = [template.format(text=name) for name in names]
    if not numbers and all(len(label) <= LABEL_ROOM for label in labels):
        return labels, []
    if alone is not None and len(names) == 1:
        return [alone], []
    numbered = [f"{n}. {name}" for n, name in enumerate(names, 1)]
    if sum(len(line) + 1 for line in numbered) > room:
        return [label if len(label) <= LABEL_ROOM else label[: LABEL_ROOM - 1].rstrip() + "…" for label in labels], []
    return [template.format(text=n) for n in range(1, len(names) + 1)], numbered
