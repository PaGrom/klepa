"""The fake Telegram, with what a person's chat looks like: every message of the bot with its moment, an edited message
as it reads now, a deleted one gone."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from html import unescape
from typing import Any

from faketg import FakeTelegram

_TAG = re.compile(r"</?[a-z][^>]*>")


@dataclass
class Shown:
    """One message of Klepa's in a chat."""

    at: float
    chat: int
    thread: int | None
    kind: str
    text: str
    buttons: list[dict[str, Any]] = field(default_factory=list)
    message: dict[str, Any] = field(default_factory=dict)
    edits: int = 0
    gone: bool = False
    asked: bool = False  # it came with buttons, or was given some: they go when one is pressed


def _buttons(params: dict[str, Any]) -> list[dict[str, Any]]:
    markup = params.get("reply_markup")
    if isinstance(markup, str):
        markup = json.loads(markup)
    rows = (markup or {}).get("inline_keyboard") or []
    return [button for row in rows for button in row]


def _plain(text: Any) -> str:
    return unescape(_TAG.sub("", str(text or "")))


class ExamTelegram(FakeTelegram):
    def __init__(self, token: str, username: str = "test_bot") -> None:
        super().__init__(token, username)
        self.shown: list[Shown] = []
        # a gateway that stays between runs remembers the last update it took: the ids go on, as Telegram's do
        self._next_update_id = int(time.time())
        self._next_message_id = 1000

    def _show(self, kind: str, params: dict[str, Any], message: dict[str, Any]) -> None:
        thread = params.get("message_thread_id")
        text = _plain(params.get("text") or params.get("caption"))
        self.shown.append(
            Shown(time.time(), int(params["chat_id"]), None if thread is None else int(thread), kind, text,
                  _buttons(params), message, asked=bool(_buttons(params)))
        )  # fmt: skip

    async def _send_message(self, params: dict[str, Any]) -> dict[str, Any]:
        message = await super()._send_message(params)
        self._show("text", params, message)
        return message

    async def _send_document(self, params: dict[str, Any]) -> dict[str, Any]:
        message = await super()._send_document(params)
        if not isinstance(params.get("document"), str):  # by its id it went through _by_id, which shows it
            self._show("file", params, message)
        return message

    async def _send_photo(self, params: dict[str, Any]) -> dict[str, Any]:
        message = await super()._send_photo(params)
        if not isinstance(params.get("photo"), str):
            self._show("photo", params, message)
        return message

    def _by_id(self, method: str, field: str) -> Any:
        send = super()._by_id(method, field)

        async def shown(params: dict[str, Any]) -> dict[str, Any]:
            message: dict[str, Any] = await send(params)
            self._show("file", params, message)
            return message

        return shown

    def _of(self, params: dict[str, Any]) -> Shown | None:
        wanted = (int(params.get("chat_id", 0)), int(params.get("message_id", 0)))
        return next((one for one in self.shown if (one.chat, one.message.get("message_id")) == wanted), None)

    async def _edit_message(self, params: dict[str, Any]) -> dict[str, Any]:
        one = self._of(params)
        if one is not None:
            one.text, one.edits = _plain(params.get("text")), one.edits + 1
            one.buttons = _buttons(params)
            one.asked = one.asked or bool(one.buttons)
        return await super()._edit_message(params)

    async def _edit_markup(self, params: dict[str, Any]) -> bool:
        one = self._of(params)
        if one is not None:
            one.buttons = _buttons(params)
            one.asked = one.asked or bool(one.buttons)
        return await super()._edit_markup(params)

    async def _api(self, request: Any) -> Any:
        if request.match_info["method"] == "deleteMessage" and request.body_exists:
            one = self._of(await request.json())  # aiohttp keeps the body: the fake reads it again
            if one is not None:
                one.gone = True
        return await super()._api(request)
