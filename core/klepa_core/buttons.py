"""The wire form of Core's buttons (#273, v3 phase 1a).

Every button carries `klepa:<id>`, where `<id>` is its `button_action` row: 128 random bits, with the chat, the
message, the expiry and `used_at` kept in the row. Under OpenClaw's Telegram channel the Klepa plugin claims presses
by this namespace. Bare ids, sent before the change, are still read.
"""

from datetime import datetime
from typing import Final

PREFIX: Final = "klepa:"
# #377: a second tap this soon after a button was used is the same press, told nothing (one tap often lands twice)
DOUBLE_TAP_SECONDS: Final = 10.0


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
