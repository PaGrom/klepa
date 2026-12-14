"""The wire form of Core's buttons (#273, v3 phase 1a).

Every button carries `klepa:<id>`, where `<id>` is its `button_action` row: 128 random bits, with the chat, the
message, the expiry and `used_at` kept in the row. Under OpenClaw's Telegram channel the Klepa plugin claims presses
by this namespace. Bare ids, sent before the change, are still read.
"""

from typing import Final

PREFIX: Final = "klepa:"


def callback_data(action_id: str) -> str:
    """What a button carries for the row `action_id`."""
    return PREFIX + action_id


def button_id(data: object) -> str:
    """The row id a press carries, in either form; anything else reads as itself and matches no row."""
    text = str(data or "")
    return text[len(PREFIX) :] if text.startswith(PREFIX) else text
