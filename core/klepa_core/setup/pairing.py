"""A family member joins by sending the family bot a one-time code (installer design, section 3).

Core is not running yet, so the setup run reads the bot's updates itself. Only `/start <code>` or the bare code in a
private chat counts; anyone else's message and a wrong code are passed over, and nobody's id is guessed.
"""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import Callable

from ..telegram.client import Ambiguous, BotApi, NotSent, TooManyRequests

PAIRING_SECONDS = 15 * 60.0


def new_code() -> str:
    return f"{secrets.randbelow(10_000):04d}"


async def pair(
    api: BotApi,
    *,
    code: str,
    taken: set[int],
    reply: str,
    seconds: float = PAIRING_SECONDS,
    poll_timeout: int = 30,
    clock: Callable[[], float] = time.monotonic,
    retry_seconds: float = 2.0,
) -> tuple[int, str] | None:
    """The Telegram id and first name of whoever sends the code first; None when the time is up."""
    wanted = {code, f"/start {code}"}
    offset: int | None = None
    deadline = clock() + seconds
    while clock() < deadline:
        try:
            updates = await api.get_updates(offset, poll_timeout)
        except TooManyRequests as exc:
            await asyncio.sleep(exc.retry_after or 1.0)
            continue
        except (Ambiguous, NotSent):  # a dropped connection: try again until the time is up
            await asyncio.sleep(retry_seconds)
            continue
        for update in updates:
            offset = int(update["update_id"]) + 1
            message = update.get("message") or {}
            chat = message.get("chat") or {}
            sender = message.get("from") or {}
            if (message.get("text") or "").strip() not in wanted or chat.get("type") != "private":
                continue
            if not isinstance(sender.get("id"), int) or sender["id"] in taken or sender.get("is_bot"):
                continue
            await api.get_updates(offset, 0)  # acknowledge: Core never sees the code
            await api.send_message(sender["id"], reply)
            return sender["id"], str(sender.get("first_name") or "")
    if offset is not None:
        await api.get_updates(offset, 0)
    return None
