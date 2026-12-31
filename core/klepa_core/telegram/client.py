"""Minimal Telegram Bot API client for the gatekeeper (docs/architecture.md: Intake, D33).

Error messages never include the request URL, because the URL carries the bot token.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiohttp

if TYPE_CHECKING:
    from ..topics import Topics

# the methods that put a message (or a chat action) in a chat: in topic mode each goes into a topic
THREADED = frozenset(
    {
        "sendMessage",
        "sendDocument",
        "sendPhoto",
        "sendChatAction",
        "sendVoice",
        "sendAudio",
        "sendVideo",
        "sendAnimation",
        "copyMessage",
        "forwardMessage",
    }
)

# How long a message may take, as OpenClaw has it (#999). While Telegram has trouble the own Bot API server holds a call
# for half a minute and then refuses it for now; whoever hangs up earlier does not learn whether the message left.
SEND_SECONDS = 60.0


class TelegramError(Exception):
    def __init__(self, method: str, code: int, description: str, retry_after: float | None = None) -> None:
        super().__init__(f"{method}: {code} {description}")
        self.method = method
        self.code = code
        self.description = description
        self.retry_after = retry_after


class Unauthorized(TelegramError):
    """401: the token was revoked or is wrong."""


class Conflict(TelegramError):
    """409: someone else polls with the same token."""


class TooManyRequests(TelegramError):
    """429: wait retry_after seconds."""


class BadRequest(TelegramError):
    """Another 4xx: the request itself is wrong; do not retry blindly."""


class NotSent(Exception):
    """The request never reached Telegram; retrying is safe."""


class Ambiguous(Exception):
    """The request may have reached Telegram; the outcome is unknown."""


class DownloadFailed(Exception):
    """A file download failed or arrived incomplete; retry later."""


def upload_seconds(size: int) -> float:
    """How long an upload may take: two minutes, and a second for every 100 KB, so that a 50 MB document has some ten
    minutes on a slow home line instead of ending UNKNOWN (the final review's M4)."""
    return 120.0 + size / 100_000


class BotApi:
    def __init__(
        self, session: aiohttp.ClientSession, api_root: str, token: str, *, local_dir: Path | None = None
    ) -> None:
        self._session = session
        self._base = api_root.rstrip("/")
        self.local_dir = local_dir  # an own Bot API server's folder (2026-12-05): files are taken from its disk
        self._token = token
        self.bot_id = token.split(":", 1)[0]  # the bot's public number
        self.topics: Topics | None = None  # the family bot's tabs (docs/architecture.md: Topics); never the service bot

    async def call(
        self, method: str, params: dict[str, Any], *, timeout: float, form: aiohttp.FormData | None = None
    ) -> Any:
        if form is None and method in THREADED:
            if "message_thread_id" in params and params["message_thread_id"] is None:  # no tab, on purpose
                bare = {key: value for key, value in params.items() if key != "message_thread_id"}
                return await self._post(method, bare, timeout, None)
            return await self._in_topic(
                params.get("chat_id"),
                params.get("message_thread_id"),
                lambda thread: self._post(
                    method, params if thread is None else {**params, "message_thread_id": thread}, timeout, None
                ),
            )
        return await self._post(method, params, timeout, form)

    async def _in_topic(self, chat_id: object, explicit: object, send: Callable[[int | None], Awaitable[Any]]) -> Any:
        """Send into the chat's topic: an explicit one as it is; otherwise the chat's own, made again once when
        Telegram says it is gone. So is an explicit one that is, or was, Klepa's own tab (#719); only then is it looked
        up, for a send must not be lost to the looking. Without topics, or when none can be made, the send goes without
        one."""
        if self.topics is None or not isinstance(chat_id, int):
            return await send(explicit if isinstance(explicit, int) else None)
        thread = explicit if isinstance(explicit, int) else await self.topics.thread(chat_id)
        try:
            return await send(thread)
        except BadRequest as exc:
            if thread is None or "thread not found" not in exc.description.lower():
                raise
            if explicit is not None and not self.topics.own_tab(chat_id, thread):
                raise
            self.topics.forget(chat_id, thread)
            return await send(await self.topics.thread(chat_id))

    async def _post(self, method: str, params: dict[str, Any], timeout: float, form: aiohttp.FormData | None) -> Any:
        url = f"{self._base}/bot{self._token}/{method}"
        body: dict[str, Any] = {"json": params} if form is None else {"data": form}
        try:
            async with self._session.post(url, **body, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
                status = resp.status
                raw = await resp.read()
        except aiohttp.ClientConnectorError as exc:
            raise NotSent(f"{method}: cannot connect ({type(exc).__name__})") from None
        except (TimeoutError, aiohttp.ClientError) as exc:
            raise Ambiguous(f"{method}: {type(exc).__name__}") from None
        try:
            body = json.loads(raw)
        except ValueError:
            raise Ambiguous(f"{method}: HTTP {status} with a non-JSON body") from None
        if body.get("ok") is True:
            return body.get("result")
        code = int(body.get("error_code") or status)
        description = str(body.get("description", ""))
        parameters = body.get("parameters") or {}
        if code == 401:
            raise Unauthorized(method, code, description)
        if code == 409:
            raise Conflict(method, code, description)
        if code == 429:
            raise TooManyRequests(method, code, description, float(parameters.get("retry_after", 1)))
        if 400 <= code < 500:
            raise BadRequest(method, code, description)
        raise Ambiguous(f"{method}: server error {code}")

    async def get_updates(self, offset: int | None, timeout: int) -> list[dict[str, Any]]:
        """Without an offset and a wait it is a look beside OpenClaw's poll, which confirms nothing. Telegram keeps the
        kinds of updates a bot named last and drops all others at once, so a look names none: OpenClaw's stand, and a
        reaction of that time is not lost (#1255)."""
        params: dict[str, Any] = {"timeout": timeout}
        if offset is not None or timeout:
            params["allowed_updates"] = ["message", "callback_query"]
        if offset is not None:
            params["offset"] = offset
        result = await self.call("getUpdates", params, timeout=timeout + 15)
        if not isinstance(result, list):
            raise Ambiguous("getUpdates: unexpected result")
        return result

    async def get_file(self, file_id: str, *, timeout: float = 30) -> dict[str, Any]:
        """On an own Bot API server (--local), getFile returns once the whole file is on its disk: minutes for 2 GB."""
        return await self._call_for_object("getFile", {"file_id": file_id}, timeout=timeout)

    def local_file(self, file_path: str) -> Path:
        """The file an own Bot API server put on its disk: a regular file inside its folder, nothing else."""
        if self.local_dir is None:
            raise DownloadFailed("not on an own Bot API server")
        try:
            path = Path(file_path).resolve(strict=True)
        except (OSError, RuntimeError):
            raise DownloadFailed("the server's file is missing") from None
        if not path.is_relative_to(self.local_dir.resolve()) or not path.is_file():
            raise DownloadFailed("the server's file is outside its folder")
        return path

    async def download(self, file_path: str, max_bytes: int, *, read_timeout: float = 60.0) -> bytes:
        """A silent connection fails after `read_timeout`, so one stalled download cannot hold intake for long."""
        url = f"{self._base}/file/bot{self._token}/{file_path}"
        chunks: list[bytes] = []
        total = 0
        timeout = aiohttp.ClientTimeout(total=600, sock_connect=30, sock_read=read_timeout)
        try:
            async with self._session.get(url, timeout=timeout) as resp:
                if resp.status != 200:
                    raise DownloadFailed(f"download: HTTP {resp.status}")
                expected = resp.content_length
                async for chunk in resp.content.iter_chunked(65536):
                    total += len(chunk)
                    if total > max_bytes:
                        raise DownloadFailed("download: larger than the limit")
                    chunks.append(chunk)
        except (TimeoutError, aiohttp.ClientError) as exc:
            raise DownloadFailed(f"download: {type(exc).__name__}") from None
        if expected is not None and total != expected:
            raise DownloadFailed("download: truncated")
        return b"".join(chunks)

    async def send_message(
        self,
        chat_id: int,
        text: str,
        reply_to_message_id: int | None = None,
        reply_markup: dict[str, Any] | None = None,
        *,
        parse_mode: str | None = None,
        thread: int | None = None,
        auto_topic: bool = True,
        silent: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"chat_id": chat_id, "text": text, "link_preview_options": {"is_disabled": True}}
        if silent:
            params["disable_notification"] = True
        if thread is not None:  # a tab Core chose itself; otherwise the chat's own (docs/architecture.md: Topics)
            params["message_thread_id"] = thread
        elif not auto_topic:  # the service part without its tab: never the conversation's
            params["message_thread_id"] = None
        if parse_mode is not None:
            params["parse_mode"] = parse_mode
        if reply_to_message_id is not None:
            params["reply_parameters"] = {"message_id": reply_to_message_id, "allow_sending_without_reply": True}
        if reply_markup is not None:
            params["reply_markup"] = reply_markup
        return await self._call_for_object("sendMessage", params, timeout=SEND_SECONDS)

    async def send_by_id(
        self, method: str, field: str, chat_id: int, file_id: str, reply_to_message_id: int | None = None
    ) -> dict[str, Any]:
        """A file Telegram holds for this bot, sent again by its id: no upload, any size (the owner, 2026-12-05)."""
        params: dict[str, Any] = {"chat_id": chat_id, field: file_id}
        if reply_to_message_id is not None:  # the message it came in, if the person has not deleted it
            params["reply_parameters"] = {"message_id": reply_to_message_id, "allow_sending_without_reply": True}
        return await self._call_for_object(method, params, timeout=SEND_SECONDS)

    async def send_document(
        self,
        chat_id: int,
        data: bytes,
        filename: str,
        mime: str,
        reply_to_message_id: int | None = None,
        *,
        caption: str | None = None,
    ) -> dict[str, Any]:
        """Upload these bytes as a document named `filename`: the person gets back the name the file came with."""

        def build(thread: int | None) -> aiohttp.FormData:  # a form is spent once sent: a retry builds it again
            form = aiohttp.FormData(quote_fields=False)  # the name as UTF-8: percent-encoding would reach the person
            form.add_field("chat_id", str(chat_id))
            if thread is not None:
                form.add_field("message_thread_id", str(thread))
            if reply_to_message_id is not None:
                reply = {"message_id": reply_to_message_id, "allow_sending_without_reply": True}
                form.add_field("reply_parameters", json.dumps(reply))
            if caption is not None:
                form.add_field("caption", caption)
            form.add_field("document", data, filename=filename.replace('"', "'"), content_type=mime)
            return form

        result = await self._in_topic(
            chat_id, None, lambda thread: self._post("sendDocument", {}, upload_seconds(len(data)), build(thread))
        )
        if not isinstance(result, dict):
            raise Ambiguous("sendDocument: unexpected result")
        return result

    async def send_photo(
        self,
        chat_id: int,
        data: bytes,
        caption: str,
        reply_to_message_id: int | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Upload a picture Core drew (a draft's sheet), with its caption and buttons."""

        def build(thread: int | None) -> aiohttp.FormData:
            form = aiohttp.FormData(quote_fields=False)
            form.add_field("chat_id", str(chat_id))
            if thread is not None:
                form.add_field("message_thread_id", str(thread))
            form.add_field("caption", caption)
            if reply_to_message_id is not None:
                reply = {"message_id": reply_to_message_id, "allow_sending_without_reply": True}
                form.add_field("reply_parameters", json.dumps(reply))
            if reply_markup is not None:
                form.add_field("reply_markup", json.dumps(reply_markup))
            form.add_field("photo", data, filename="sheet.jpg", content_type="image/jpeg")
            return form

        result = await self._in_topic(
            chat_id, None, lambda thread: self._post("sendPhoto", {}, upload_seconds(len(data)), build(thread))
        )
        if not isinstance(result, dict):
            raise Ambiguous("sendPhoto: unexpected result")
        return result

    async def edit_message_reply_markup(
        self, chat_id: int, message_id: int, reply_markup: dict[str, Any] | None = None
    ) -> None:
        """Take the buttons off one of Core's messages, or put others in their place; its text or picture stays."""
        params: dict[str, Any] = {"chat_id": chat_id, "message_id": message_id}
        if reply_markup is not None:
            params["reply_markup"] = reply_markup
        await self.call("editMessageReplyMarkup", params, timeout=SEND_SECONDS)

    async def edit_message_text(
        self, chat_id: int, message_id: int, text: str, *, reply_markup: dict[str, Any] | None = None
    ) -> None:
        """Rewrite one of Core's own messages. Without reply_markup Telegram drops its buttons."""
        params: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "link_preview_options": {"is_disabled": True},
        }
        if reply_markup is not None:
            params["reply_markup"] = reply_markup
        await self.call("editMessageText", params, timeout=SEND_SECONDS)

    async def delete_message(self, chat_id: int, message_id: int) -> None:
        """In a private chat a bot may delete the person's messages too, for two days after they were sent."""
        await self.call("deleteMessage", {"chat_id": chat_id, "message_id": message_id}, timeout=30)

    async def pin_message(self, chat_id: int, message_id: int) -> None:
        """Pin one of the chat's messages, in the tab it stands in. In a private chat Telegram notifies of no pin."""
        params = {"chat_id": chat_id, "message_id": message_id, "disable_notification": True}
        await self.call("pinChatMessage", params, timeout=30)

    async def unpin_message(self, chat_id: int, message_id: int) -> None:
        await self.call("unpinChatMessage", {"chat_id": chat_id, "message_id": message_id}, timeout=30)

    async def get_me(self) -> dict[str, Any]:
        return await self._call_for_object("getMe", {}, timeout=30)

    async def answer_callback_query(
        self, callback_query_id: str, text: str | None = None, *, show_alert: bool = False
    ) -> None:
        params: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text is not None:
            params["text"] = text
        if show_alert:  # a dialog the person closes, not a toast that fades
            params["show_alert"] = True
        await self.call("answerCallbackQuery", params, timeout=30)

    async def _call_for_object(self, method: str, params: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        result = await self.call(method, params, timeout=timeout)
        if not isinstance(result, dict):
            raise Ambiguous(f"{method}: unexpected result")
        return result
