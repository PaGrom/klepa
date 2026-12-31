"""Fake Telegram Bot API for tests (docs/architecture.md: Testing). Never used in production."""

from __future__ import annotations

import asyncio
import copy
import json
import time
from pathlib import Path
from typing import Any

from aiohttp import web

MAX_BOT_FILE = 20 * 1024 * 1024
LOCAL_MAX_FILE = 2000 * 1024 * 1024


def _in_its_topic(message: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
    """The sent message names its topic, as Telegram says it: OpenClaw checks the topic it landed in."""
    if params.get("message_thread_id") is not None:
        message.update(message_thread_id=int(params["message_thread_id"]), is_topic_message=True)
    return message


class FakeTelegram:
    def __init__(self, token: str, username: str = "test_bot") -> None:
        self.token = token
        self.username = username
        self.chats: dict[int, dict[str, Any]] = {}  # what getChat says of a private chat, by its id (1b-6)
        self.names: dict[int, str] = {}  # what a person calls themself, by their id; anybody else is "Test"
        self.avatars: dict[int, bytes] = {}  # a person's profile photo, as getUserProfilePhotos gives it (#354)
        self._avatar_files: dict[int, dict[str, Any]] = {}
        self.bot_id = 1  # what getMe says; the canary test sets one no other number in a request contains
        self.answered: list[dict[str, Any]] = []
        self._next_callback_id = 0
        self.token_valid = True
        self.updates: list[dict[str, Any]] = []
        self.forced: list[dict[str, Any]] = []
        self.offsets_seen: list[int | None] = []
        self.files: dict[str, dict[str, Any]] = {}
        self.sent: list[dict[str, Any]] = []
        self.edited: list[dict[str, Any]] = []
        self.deleted: list[tuple[int, int]] = []
        self.documents: list[dict[str, Any]] = []
        # an own Bot API server in --local mode (2026-12-05): getFile puts the file in this folder and gives its path
        self.local_dir: Path | None = None
        self.get_file_delay = 0.0  # seconds a getFile takes: the own server downloading a big file (#381)
        self.by_id: list[dict[str, Any]] = []  # files Core sent by Telegram's id for them, without an upload
        self.photos: list[dict[str, Any]] = []  # the pictures Core sent: a draft's sheets
        self.unbuttoned: list[dict[str, Any]] = []  # editMessageReplyMarkup calls
        self.pins: list[tuple[str, dict[str, Any]]] = []  # pinChatMessage and unpinChatMessage calls
        self.calls: list[str] = []
        self.refused: list[tuple[str, dict[str, Any]]] = []  # calls refused for a thread not in their chat
        # topics in private chats (Bot API 9.3, setMySettings 10.5): a test turns this off for a Telegram that refuses
        self.topics_allowed = True
        self.has_topics_enabled = False
        self.settings: list[dict[str, Any]] = []
        self.created_topics: list[tuple[int, str]] = []
        self.topic_icons: list[tuple[int, str, str | None]] = []  # (chat, name, icon_custom_emoji_id)
        self.edited_topics: list[dict[str, Any]] = []
        self.actions: list[dict[str, Any]] = []  # sendChatAction calls
        self.topics: dict[int, int] = {}  # thread id -> chat
        self._next_thread_id = 5000
        self.failures: dict[str, list[dict[str, Any]]] = {}
        self.url = ""
        self._port = 0
        self._next_update_id = 1000
        self._next_message_id = 1
        self._next_sent_id = 900000
        self._wakeup = asyncio.Event()
        self._closing = False
        self._runner: web.AppRunner | None = None
        self.allowed_updates: list[str] = []

    async def start(self) -> None:
        app = web.Application(client_max_size=64 * 1024 * 1024)
        app.router.add_post("/bot{token}/{method}", self._api)
        app.router.add_get("/file/bot{token}/{path:.+}", self._file)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", self._port)
        await site.start()
        self._port = self._runner.addresses[0][1]
        self.url = f"http://127.0.0.1:{self._port}"

    async def move(self, port: int) -> None:
        """To the port a kept gateway polls (tests/keptgateway.py)."""
        await self.stop()
        self._closing, self._port = False, port
        await self.start()

    def later(self, tests: int) -> None:
        """Ids past those of the tests before: OpenClaw keeps its offset, and the ids it has dispatched."""
        for name in ("update", "message", "sent", "thread", "callback"):
            attribute = f"_next_{name}_id"
            setattr(self, attribute, getattr(self, attribute) + tests * 10_000)

    async def stop(self) -> None:
        self._closing = True  # a long poll Core walked away from ends now, not after its timeout (#71)
        self._wakeup.set()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    # ---- building updates ------------------------------------------------------------------
    def message(
        self,
        from_id: int,
        *,
        chat_id: int | None = None,
        chat_type: str = "private",
        date: int | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        msg: dict[str, Any] = {
            "message_id": self._next_message_id,
            "date": date or int(time.time()),
            "chat": {"id": from_id if chat_id is None else chat_id, "type": chat_type},
            "from": {"id": from_id, "is_bot": False, "first_name": self.names.get(from_id, "Test")},
        }
        self._next_message_id += 1
        msg.update(fields)
        return msg

    def push(self, fields: dict[str, Any]) -> dict[str, Any]:
        update = {"update_id": self._next_update_id, **fields}
        self._next_update_id += 1
        self.updates.append(update)
        self._wakeup.set()
        return update

    def add_text(self, from_id: int, text: str, **kw: Any) -> dict[str, Any]:
        return self.push({"message": self.message(from_id, text=text, **kw)})

    def edit_text(self, update: dict[str, Any], text: str) -> dict[str, Any]:
        """The person corrects a message they sent."""
        message = {**update["message"], "text": text, "edit_date": int(time.time())}
        return self.push({"edited_message": message})

    def _register_file(self, data: bytes, name: str | None, size: int | None) -> dict[str, Any]:
        n = len(self.files) + 1
        file_id = f"FILE{n}"
        real_size = len(data) if size is None else size
        self.files[file_id] = {"data": data, "path": f"documents/file_{n}", "size": real_size}
        meta: dict[str, Any] = {"file_id": file_id, "file_unique_id": f"U{n}", "file_size": real_size}
        if name is not None:
            meta["file_name"] = name
        return meta

    def _attachment(
        self, from_id: int, fields: dict[str, Any], caption: str | None, media_group_id: str | None, kw: dict[str, Any]
    ) -> dict[str, Any]:
        if caption is not None:
            fields["caption"] = caption
        if media_group_id is not None:
            fields["media_group_id"] = media_group_id
        return self.push({"message": self.message(from_id, **fields, **kw)})

    def add_document(
        self,
        from_id: int,
        name: str,
        data: bytes,
        *,
        mime: str = "application/pdf",
        caption: str | None = None,
        media_group_id: str | None = None,
        file_size: int | None = None,
        **kw: Any,
    ) -> dict[str, Any]:
        document = self._register_file(data, name, file_size) | {"mime_type": mime}
        return self._attachment(from_id, {"document": document}, caption, media_group_id, kw)

    def add_photo(
        self, from_id: int, data: bytes, *, caption: str | None = None, media_group_id: str | None = None, **kw: Any
    ) -> dict[str, Any]:
        big = self._register_file(data, None, None) | {"width": 1280, "height": 960}
        small = {
            "file_id": big["file_id"] + "-thumb",
            "file_unique_id": big["file_unique_id"] + "-thumb",
            "file_size": 1,
            "width": 90,
            "height": 67,
        }
        return self._attachment(from_id, {"photo": [small, big]}, caption, media_group_id, kw)

    def add_voice(self, from_id: int, data: bytes, *, duration: int = 5, **kw: Any) -> dict[str, Any]:
        voice = self._register_file(data, None, None) | {"duration": duration, "mime_type": "audio/ogg"}
        return self._attachment(from_id, {"voice": voice}, None, None, kw)

    def redeliver(self, update: dict[str, Any], *, new_update_id: bool = False) -> dict[str, Any]:
        """Deliver a copy again: the same update_id (ignoring offsets) or the same message under a new id."""
        if new_update_id:
            return self.push({k: copy.deepcopy(v) for k, v in update.items() if k != "update_id"})
        self.forced.append(copy.deepcopy(update))
        self._wakeup.set()
        return update

    def press(self, from_id: int, message: dict[str, Any], data: str) -> dict[str, Any]:
        """A button press on `message`, a message the bot sent (as returned by sendMessage)."""
        self._next_callback_id += 1
        callback = {
            "id": f"cb{self._next_callback_id}",
            "from": {"id": from_id, "is_bot": False, "first_name": self.names.get(from_id, "Test")},
            "message": copy.deepcopy(message),
            "chat_instance": "test",
            "data": data,
        }
        return self.push({"callback_query": callback})

    def react(self, from_id: int, message_id: int, emoji: str | None, before: str | None = None) -> bool:
        """The person's reaction to a message, or None to take it off. As the server does it, it is dropped at once when
        the bot's last poll that named the kinds did not name this one; whether it was taken."""
        if "message_reaction" not in self.allowed_updates:
            return False
        sign = lambda one: [] if one is None else [{"type": "emoji", "emoji": one}]  # noqa: E731
        reaction = {
            "chat": {"id": from_id, "type": "private", "first_name": self.names.get(from_id, "Test")},
            "message_id": message_id,
            "user": {"id": from_id, "is_bot": False, "first_name": self.names.get(from_id, "Test")},
            "date": int(time.time()),
            "old_reaction": sign(before),
            "new_reaction": sign(emoji),
        }
        self.push({"message_reaction": reaction})
        return True

    def fail(
        self,
        method: str,
        *,
        status: int = 500,
        description: str = "Internal Server Error",
        retry_after: float | None = None,
        drop: bool = False,
        stall: bool = False,
        times: int = 1,
        file_id: str | None = None,
        hold: float = 0.0,
    ) -> None:
        """The next calls of the method fail; with `file_id`, only the calls for that file. `hold`: each is answered
        after so many seconds, as the own Bot API server does while Telegram has trouble (#999); status 200: well."""
        for _ in range(times):
            self.failures.setdefault(method, []).append(
                {
                    "status": status,
                    "description": description,
                    "retry_after": retry_after,
                    "drop": drop,
                    "stall": stall,
                    "file_id": file_id,
                    "hold": hold,
                }
            )

    # ---- HTTP --------------------------------------------------------------------------------
    async def _api(self, request: web.Request) -> web.StreamResponse:
        method = request.match_info["method"]
        self.calls.append(method)
        if request.match_info["token"] != self.token or not self.token_valid:
            return web.json_response({"ok": False, "error_code": 401, "description": "Unauthorized"}, status=401)
        if request.content_type.startswith("multipart/"):
            form = await request.post()
            params = {key: (value.file.read() if hasattr(value, "file") else value) for key, value in form.items()}
            params["_filenames"] = {key: value.filename for key, value in form.items() if hasattr(value, "filename")}
        else:
            params = await request.json() if request.body_exists else {}
        queue = self.failures.get(method) or []
        failure = next((f for f in queue if f["file_id"] in (None, params.get("file_id"))), None)
        if failure is not None:
            queue.remove(failure)
            await asyncio.sleep(failure.get("hold", 0.0))
            if failure["drop"]:
                request.transport.close()
                return web.Response(status=500)
        if failure is not None and failure["status"] != 200:  # 200: held, and taken all the same (#999)
            body: dict[str, Any] = {"ok": False, "error_code": failure["status"], "description": failure["description"]}
            if failure["retry_after"] is not None:
                body["parameters"] = {"retry_after": failure["retry_after"]}
            return web.json_response(body, status=failure["status"])
        handler = {
            "getUpdates": self._get_updates,
            "getFile": self._get_file,
            "sendMessage": self._send_message,
            "sendDocument": self._send_document,
            "sendPhoto": self._send_photo,
            "sendVideo": self._by_id("sendVideo", "video"),
            "sendVoice": self._by_id("sendVoice", "voice"),
            "sendAudio": self._by_id("sendAudio", "audio"),
            "editMessageReplyMarkup": self._edit_markup,
            "answerCallbackQuery": self._answer_callback,
            "editMessageText": self._edit_message,
            "deleteMessage": self._delete_message,
            "pinChatMessage": self._pin("pinChatMessage"),
            "unpinChatMessage": self._pin("unpinChatMessage"),
            "getMe": self._get_me,
            "getChat": self._get_chat,
            "getUserProfilePhotos": self._profile_photos,
            "setMySettings": self._set_my_settings,
            "sendChatAction": self._chat_action,
            "createForumTopic": self._create_topic,
            "getForumTopicIconStickers": self._topic_icons,
            "deleteForumTopic": self._delete_topic,
            "editForumTopic": self._edit_topic,
        }.get(method)
        thread = params.get("message_thread_id")
        if thread is not None and self.topics.get(int(thread)) != int(params.get("chat_id", 0)):
            self.refused.append((method, params))
            return web.json_response(
                {"ok": False, "error_code": 400, "description": "Bad Request: message thread not found"}, status=400
            )
        result = await handler(params) if handler else True
        if isinstance(result, web.StreamResponse):
            return result
        return web.json_response({"ok": True, "result": result})

    async def _get_updates(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        offset = params.get("offset")
        self.offsets_seen.append(offset)
        if "allowed_updates" in params:  # else those named last stand
            named = params["allowed_updates"]
            self.allowed_updates = json.loads(named) if isinstance(named, str) else list(named)
        if isinstance(offset, int) and offset > 0:
            self.updates = [u for u in self.updates if u["update_id"] >= offset]
        deadline = time.monotonic() + min(float(params.get("timeout", 0)), 1.0)
        while not self.updates and not self.forced and not self._closing:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self._wakeup.clear()
            try:
                await asyncio.wait_for(self._wakeup.wait(), remaining)
            except TimeoutError:
                break
        batch = self.forced + self.updates[:100]
        self.forced = []
        return copy.deepcopy(batch)

    async def _get_file(self, params: dict[str, Any]) -> Any:
        if self.get_file_delay:
            await asyncio.sleep(self.get_file_delay)
        entry = self.files.get(params.get("file_id"))
        if entry is None:
            return web.json_response(
                {"ok": False, "error_code": 400, "description": "Bad Request: invalid file_id"}, status=400
            )
        if self.local_dir is not None:
            if entry["size"] > LOCAL_MAX_FILE:
                return web.json_response(
                    {"ok": False, "error_code": 400, "description": "Bad Request: file is too big"}, status=400
                )
            local = self.local_dir / self.token / entry["path"]
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(entry["data"])
            return {"file_id": params["file_id"], "file_unique_id": "U" + params["file_id"],
                    "file_size": entry["size"], "file_path": str(local)}  # fmt: skip
        if entry["size"] > MAX_BOT_FILE:
            return web.json_response(
                {"ok": False, "error_code": 400, "description": "Bad Request: file is too big"}, status=400
            )
        return {
            "file_id": params["file_id"],
            "file_unique_id": "U" + params["file_id"],
            "file_size": entry["size"],
            "file_path": entry["path"],
        }

    async def _answer_callback(self, params: dict[str, Any]) -> Any:
        """A callback is answered once, as real Telegram does (#319): a second answer is refused."""
        if any(answer.get("callback_query_id") == params.get("callback_query_id") for answer in self.answered):
            self.refused.append(("answerCallbackQuery", params))
            return web.json_response(
                {
                    "ok": False,
                    "error_code": 400,
                    "description": "Bad Request: query is too old and response timeout expired or query ID is invalid",
                },
                status=400,
            )
        self.answered.append(params)
        return True

    async def _get_chat(self, params: dict[str, Any]) -> dict[str, Any]:
        """A private chat as the Bot API gives it: its person's names (1b-6: Core masks the last name, username)."""
        chat = int(params.get("chat_id", 0))
        return copy.deepcopy(
            self.chats.get(chat, {"id": chat, "type": "private", "first_name": self.names.get(chat, "Test")})
        )

    async def _profile_photos(self, params: dict[str, Any]) -> dict[str, Any]:
        """A person's profile photos as the Bot API gives them: none, unless the test gave one (#354)."""
        user = int(params.get("user_id", 0))
        data = self.avatars.get(user)
        if data is None:
            return {"total_count": 0, "photos": []}
        if user not in self._avatar_files:
            meta = self._register_file(data, None, None)
            self.files[meta["file_id"]]["path"] = f"profile_photos/file_{len(self.files)}.jpg"
            self._avatar_files[user] = meta | {"width": 160, "height": 160}
        return {"total_count": 1, "photos": [[copy.deepcopy(self._avatar_files[user])]]}

    async def _get_me(self, params: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": self.bot_id,
            "is_bot": True,
            "first_name": "Test bot",
            "username": self.username,
            "has_topics_enabled": self.topics_allowed and self.has_topics_enabled,
        }

    async def _chat_action(self, params: dict[str, Any]) -> bool:
        self.actions.append(params)
        return True

    async def _set_my_settings(self, params: dict[str, Any]) -> bool:
        self.settings.append(params)
        if "has_topics_enabled" in params:
            self.has_topics_enabled = bool(params["has_topics_enabled"])
        return True

    async def _create_topic(self, params: dict[str, Any]) -> Any:
        if not (self.topics_allowed and self.has_topics_enabled):
            return web.json_response(
                {"ok": False, "error_code": 400, "description": "Bad Request: the chat is not a forum"}, status=400
            )
        self._next_thread_id += 1
        self.topics[self._next_thread_id] = int(params["chat_id"])
        self.created_topics.append((int(params["chat_id"]), str(params["name"])))
        self.topic_icons.append((int(params["chat_id"]), str(params["name"]), params.get("icon_custom_emoji_id")))
        return {"message_thread_id": self._next_thread_id, "name": params["name"], "icon_color": 7322096}

    async def _edit_topic(self, params: dict[str, Any]) -> Any:
        if self.topics.get(int(params["message_thread_id"])) != int(params["chat_id"]):  # as Telegram says it
            return web.json_response(
                {"ok": False, "error_code": 400, "description": "Bad Request: TOPIC_ID_INVALID"}, status=400
            )
        self.edited_topics.append(dict(params))
        return True

    async def _topic_icons(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {"emoji": "\U0001f4ac", "custom_emoji_id": "c1", "type": "custom_emoji"},
            {"emoji": "\U0001f916", "custom_emoji_id": "c2", "type": "custom_emoji"},
        ]

    async def _delete_topic(self, params: dict[str, Any]) -> bool:
        self.topics.pop(int(params["message_thread_id"]), None)
        return True

    async def _send_message(self, params: dict[str, Any]) -> dict[str, Any]:
        self._next_sent_id += 1
        message = {
            "message_id": self._next_sent_id,
            "date": int(time.time()),
            "chat": {"id": params["chat_id"], "type": "private"},
            "text": params.get("text", ""),
        }
        message = _in_its_topic(message, params)
        reply = params.get("reply_parameters") or {}
        quoted = reply.get("message_id", params.get("reply_to_message_id"))
        for update in self.updates:  # Telegram answers with the quoted message, its text too
            told = update.get("message") or {}
            if (
                quoted is not None
                and told.get("message_id") == int(quoted)
                and told["chat"]["id"] == int(params["chat_id"])
            ):
                message["reply_to_message"] = told
        self.sent.append({"params": params, "message": message})
        return message

    async def _delete_message(self, params: dict[str, Any]) -> bool:
        self.deleted.append((params["chat_id"], params["message_id"]))
        return True

    async def _edit_message(self, params: dict[str, Any]) -> dict[str, Any]:
        self.edited.append(params)
        message = {"message_id": params["message_id"], "date": int(time.time()), "text": params.get("text", "")}
        edited = next(
            (item["message"] for item in self.sent if item["message"]["message_id"] == message["message_id"]), {}
        )
        return _in_its_topic(message, edited) | {"chat": {"id": params["chat_id"], "type": "private"}}

    def _pin(self, method: str) -> Any:
        async def pin(params: dict[str, Any]) -> bool:
            self.pins.append((method, params))
            return True

        return pin

    def _by_id(self, method: str, field: str) -> Any:
        async def send(params: dict[str, Any]) -> dict[str, Any]:
            self._next_sent_id += 1
            message = {
                "message_id": self._next_sent_id,
                "date": int(time.time()),
                "chat": {"id": int(params["chat_id"]), "type": "private"},
                field: {"file_id": params[field]},
            }
            self.by_id.append({"method": method, "params": params, "message": _in_its_topic(message, params)})
            return message

        return send

    async def _send_document(self, params: dict[str, Any]) -> dict[str, Any]:
        if isinstance(params.get("document"), str):  # by Telegram's id for a file it holds
            return await self._by_id("sendDocument", "document")(params)
        self._next_sent_id += 1
        name = params.get("_filenames", {}).get("document")
        message = {
            "message_id": self._next_sent_id,
            "date": int(time.time()),
            "chat": {"id": int(params["chat_id"]), "type": "private"},
            "document": {
                "file_name": name,
                "file_size": len(params.get("document", b"")),
                "file_id": f"uploaded-{self._next_sent_id}",
            },
        }
        self.documents.append(
            {"params": params, "message": _in_its_topic(message, params), "name": name, "data": params.get("document")}
        )
        return message

    async def _send_photo(self, params: dict[str, Any]) -> dict[str, Any]:
        if isinstance(params.get("photo"), str):  # by Telegram's id for a photo it holds
            return await self._by_id("sendPhoto", "photo")(params)
        self._next_sent_id += 1
        markup = json.loads(params["reply_markup"]) if "reply_markup" in params else None
        message = {
            "message_id": self._next_sent_id,
            "date": int(time.time()),
            "chat": {"id": int(params["chat_id"]), "type": "private"},
            "photo": [{"file_id": f"SENT{self._next_sent_id}", "width": 1, "height": 1}],
            "caption": params.get("caption"),
        }
        self.photos.append(
            {"params": params, "message": _in_its_topic(message, params), "data": params.get("photo"), "markup": markup}
        )
        return message

    async def _edit_markup(self, params: dict[str, Any]) -> bool:
        self.unbuttoned.append(params)
        return True

    async def _file(self, request: web.Request) -> web.StreamResponse:
        if request.match_info["token"] != self.token or not self.token_valid:
            return web.Response(status=404)
        entry = next((e for e in self.files.values() if e["path"] == request.match_info["path"]), None)
        if entry is None:
            return web.Response(status=404)
        queue = self.failures.get("download")
        if queue:
            failure = queue.pop(0)
            response = web.StreamResponse(status=200)
            response.content_length = len(entry["data"])
            await response.prepare(request)
            await response.write(entry["data"][: len(entry["data"]) // 2])
            if failure["stall"]:
                await asyncio.sleep(2)  # the connection stays open and silent
            request.transport.close()
            return response
        return web.Response(body=entry["data"], content_type="application/octet-stream")
