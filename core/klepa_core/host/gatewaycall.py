"""One call of a gateway method, over OpenClaw's documented WebSocket protocol (#749; its docs/gateway/protocol).

Until 2026-12-22 every call started Node and loaded OpenClaw's client: 1.4 s of CPU, twice a minute for the channel's
status alone. Core opens a connection for each call instead, makes it and closes it. What it sends is what OpenClaw's
own client sends (tests/test_gatewaycall_frames.py compares them), and it behaves as that client does:

- *Never twice.* Once the request may have left, the call is not made again. The one exception is the starting
  gateway's own word that it did not take it; every method here is keyed or harmless to repeat, for that word can also
  come from a method that had begun. (A reset or delete that names its session is refused the second time.)
- *A refusal is final*, and a gateway that is not there fails at once: the supervisor's loop and Core's stop wait.
- *Nothing private in an error or the log:* the token is read for the call and goes to the loopback port alone; an
  error has the method, a code and the gateway's own words, which callers log only by kind.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp

from .runtime import OPENCLAW_VERSION, HostRuntimeError

log = logging.getLogger(__name__)

PROTOCOL = 4
# the least a method needs (OpenClaw's method scopes); one that is not here is not Core's to call
SCOPES = {
    "channels.status": "operator.read",
    "sessions.list": "operator.read",
    "usage.status": "operator.read",
    "memory.search": "operator.read",
    "agent": "operator.write",
    "channels.start": "operator.admin",
    "channels.stop": "operator.admin",
    "sessions.delete": "operator.admin",
    "sessions.reset": "operator.admin",
}
# as OpenClaw's own client: a session records them with each run, and another set could change a turn's tools
CAPS = ["ultrafast", "question-form-message", "personal-session-pins", "session-scoped-events"]
MAX_ANSWER_BYTES = 32 * 1024 * 1024  # above the gateway's own limit of 25 MB; aiohttp's is 4
CLOSE_SECONDS = 1.0  # for the gateway's goodbye, once the answer is there
FOLLOW_SECONDS = 1800.0  # for the end of a run the gateway accepted: it may wait behind the chat's other turns
STARTING = "startup-sidecars"  # OpenClaw's reason for "not yet"

_following: set[asyncio.Task[None]] = set()  # kept till they end: the loop holds tasks only weakly


@dataclass(frozen=True)
class Gateway:
    """Where Core's own gateway listens, and the file with the token Core made for it."""

    port: int
    token_file: Path


class GatewayCallError(HostRuntimeError):
    """`code`: OpenClaw's, or one of ours. `sent`: the gateway may have the request."""

    def __init__(self, method: str, code: str, message: str, *, sent: bool) -> None:
        super().__init__(f"gateway call {method} failed: {message}")
        self.code, self.sent = code, sent


def failure(exc: Exception) -> dict[str, str]:
    """What an event says of a call that failed: its kind, and the code of a gateway's. Never its text, which may
    carry a person's words."""
    kind = {"error": type(exc).__name__}
    return kind | {"code": exc.code} if isinstance(exc, GatewayCallError) else kind


class _Closed(Exception):
    def __init__(self, code: int | None, reason: str) -> None:
        super().__init__()
        self.code, self.reason = code, reason


class _NotYet(Exception):
    def __init__(self, seconds: float) -> None:
        super().__init__()
        self.seconds = seconds


async def call(
    gateway: Gateway, method: str, params: Mapping[str, Any], *, seconds: float, expect_final: bool = False
) -> dict[str, Any]:
    """The method's answer, or GatewayCallError. `seconds` is for all of it. `expect_final`: a run's end, not the word
    that it was accepted."""
    if method not in SCOPES:
        raise ValueError(f"{method} is not a gateway method Core calls")
    return await _Call(gateway, method, params, expect_final).made_within(seconds)


async def call_followed(
    gateway: Gateway, params: Mapping[str, Any], *, seconds: float, ended: Callable[[dict[str, Any]], None]
) -> dict[str, Any]:
    """An `agent` call: the gateway's word that it accepted the run. The connection stays open behind it, for `ended`
    gets the run's last frame, which alone says how the send of its answer ended (#797). A connection that closes
    before says nothing: no request is made twice for it."""
    return await _Call(gateway, "agent", params, False, ended).made_within(seconds)


# OpenClaw's error of a send names the call and Telegram's answer to it (grammY's words). 408 and 429 are no refusals
_SENT_AGAIN = "OPENCLAW_PLATFORM_MESSAGE_NOT_DISPATCHED"  # its delivery queue sends such a message again by itself
_REFUSED = re.compile(r"Call to 'send\w+' failed! \(4(?!08|29)\d\d: ")


def telegram_refused(frame: Mapping[str, Any]) -> bool:
    """The last frame of a run says that Telegram refused a message of its answer, and OpenClaw does not send it again.
    A lost connection, or an error of Telegram's own, is no refusal: the message may have arrived. Nor is one after
    which OpenClaw tries again (a topic not found): how the last try ended is not told."""
    message = str(_object(frame.get("error")).get("message"))
    return _REFUSED.search(message) is not None and _SENT_AGAIN not in message


def topic_gone(frame: Mapping[str, Any]) -> bool:
    """The last frame of a run says that the topic its answer goes to is gone (#719). OpenClaw sends the answer there
    again and again by itself, in vain."""
    return "message thread not found" in str(_object(frame.get("error")).get("message"))


def call_blocking(gateway: Gateway, method: str, params: Mapping[str, Any], *, seconds: float) -> dict[str, Any]:
    """`call` from a worker thread, which has no event loop (host/sessions.py)."""
    return asyncio.run(call(gateway, method, params, seconds=seconds))


class _Call:
    def __init__(
        self,
        gateway: Gateway,
        method: str,
        params: Mapping[str, Any],
        expect_final: bool,
        ended: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.gateway, self.method, self.params, self.expect_final = gateway, method, params, expect_final
        self.sent = False
        self.ended = ended
        self.asked = ""  # the id of the last request

    def _error(self, code: str, message: str) -> GatewayCallError:
        return GatewayCallError(self.method, code, message, sent=self.sent)

    async def made_within(self, seconds: float) -> dict[str, Any]:
        try:
            token = self.gateway.token_file.read_text(encoding="ascii").strip()
        except (OSError, UnicodeDecodeError) as exc:
            raise self._error("NO_TOKEN", f"the gateway's token: {type(exc).__name__}") from None
        session = aiohttp.ClientSession(trust_env=False)  # never through a proxy of the environment
        followed = False
        try:
            async with asyncio.timeout(seconds):
                ws = await self._connected(session, token)
                answer = await self._answered(ws)
            if self.ended is not None and answer.get("status") == "accepted":
                task = asyncio.create_task(self._follow(session, ws, self.ended))
                _following.add(task)
                task.add_done_callback(_following.discard)
                followed = True
                return answer
            await ws.close()  # outside the call's time: the answer counts, however the goodbye goes
            return answer
        except TimeoutError:
            raise self._error("TIMEOUT", f"no answer within {seconds:g} s") from None
        except _Closed as exc:
            raise self._error("CLOSED", f"the gateway closed the connection ({exc.code})") from None
        except (aiohttp.ClientError, OSError) as exc:
            raise self._error("UNREACHABLE", type(exc).__name__) from None
        finally:
            if not followed:
                await session.close()

    async def _follow(
        self,
        session: aiohttp.ClientSession,
        ws: aiohttp.ClientWebSocketResponse,
        ended: Callable[[dict[str, Any]], None],
    ) -> None:
        try:
            async with asyncio.timeout(FOLLOW_SECONDS):
                while True:
                    frame = await self._frame(ws)
                    if frame.get("type") == "res" and frame.get("id") == self.asked:
                        break
            ended(frame)
            await ws.close()
        except (TimeoutError, _Closed, GatewayCallError, aiohttp.ClientError, OSError):
            pass  # not known: whoever asked goes by what the plugin reports
        except Exception as exc:
            log.warning("the end of a run could not be taken: %s", type(exc).__name__)  # it may carry a person's words
        finally:
            await session.close()

    async def _connected(self, session: aiohttp.ClientSession, token: str) -> aiohttp.ClientWebSocketResponse:
        closed_cleanly = False
        while True:
            ws = await session.ws_connect(
                f"ws://127.0.0.1:{self.gateway.port}",
                max_msg_size=MAX_ANSWER_BYTES,
                timeout=aiohttp.ClientWSTimeout(ws_close=CLOSE_SECONDS),
            )
            try:
                await self._greet(ws, token)
                return ws
            except _NotYet as exc:
                await ws.close()
                await asyncio.sleep(exc.seconds)
            except _Closed as exc:  # a gateway that is just coming up: once, as OpenClaw's client
                if closed_cleanly or exc.code != aiohttp.WSCloseCode.OK or exc.reason:
                    raise
                closed_cleanly = True

    async def _greet(self, ws: aiohttp.ClientWebSocketResponse, token: str) -> None:
        while (await self._frame(ws)).get("event") != "connect.challenge":
            pass
        scope = SCOPES[self.method]
        hello = await self._ask(
            ws,
            "connect",
            {
                "minProtocol": PROTOCOL,
                "maxProtocol": PROTOCOL,
                # with this very id and mode a local client keeps its scopes; any other is let in without them
                "client": {
                    "id": "cli",
                    "version": OPENCLAW_VERSION,
                    "platform": "macos",
                    "deviceFamily": "Mac",
                    "mode": "cli",
                    "instanceId": str(uuid.uuid4()),
                },
                "caps": CAPS,
                "auth": {"token": token},
                "role": "operator",
                "scopes": [scope],
            },
        )
        error = _object(hello.get("error"))
        if hello.get("ok") is not True:
            if _starting(error):
                raise _NotYet(_retry_after(error, most=2.0))
            raise self._refused(error)
        granted = _object(_object(hello.get("payload")).get("auth")).get("scopes")
        if not isinstance(granted, list) or scope not in granted:
            raise self._error("SCOPES_NOT_GRANTED", f"the gateway did not grant {scope}")

    async def _answered(self, ws: aiohttp.ClientWebSocketResponse) -> dict[str, Any]:
        pause = 0.25
        while True:
            self.sent = True  # before it leaves: a failed send does not say that nothing did
            answer = await self._ask(ws, self.method, self.params, final=self.expect_final)
            if answer.get("ok") is True:
                payload = answer.get("payload")
                if not isinstance(payload, dict):
                    raise self._error("BAD_ANSWER", "the answer is no object")
                return payload
            error = _object(answer.get("error"))
            if not _starting(error) or _object(error.get("details")).get("method") != self.method:
                raise self._refused(error)
            await asyncio.sleep(max(_retry_after(error, most=8.0), pause))
            pause = min(8.0, 2 * pause)

    def _refused(self, error: Mapping[str, Any]) -> GatewayCallError:
        code = _object(error.get("details")).get("code") or error.get("code")
        return self._error(str(code or "REFUSED")[:80], str(error.get("message") or "refused")[-300:])

    async def _ask(
        self, ws: aiohttp.ClientWebSocketResponse, method: str, params: Mapping[str, Any], *, final: bool = False
    ) -> dict[str, Any]:
        """One request, and the answer to it: events and other answers are passed over."""
        self.asked = asked = str(uuid.uuid4())
        await ws.send_str(json.dumps({"type": "req", "id": asked, "method": method, "params": params}))
        while True:
            frame = await self._frame(ws)
            if frame.get("type") != "res" or frame.get("id") != asked:
                continue
            accepted = frame.get("ok") is True and _object(frame.get("payload")).get("status") == "accepted"
            if not (final and accepted):
                return frame

    async def _frame(self, ws: aiohttp.ClientWebSocketResponse) -> dict[str, Any]:
        message = await ws.receive()
        if message.type is not aiohttp.WSMsgType.TEXT:
            raise _Closed(ws.close_code, str(message.extra or ""))
        try:
            frame = json.loads(message.data)
        except ValueError:
            frame = None
        if not isinstance(frame, dict):
            raise self._error("BAD_ANSWER", "the gateway sent no JSON object")
        return frame


def _object(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _starting(error: Mapping[str, Any]) -> bool:
    details = _object(error.get("details"))
    return error.get("code") == "UNAVAILABLE" and error.get("retryable") is True and details.get("reason") == STARTING


def _retry_after(error: Mapping[str, Any], *, most: float) -> float:
    asked = error.get("retryAfterMs")
    seconds = asked / 1000 if isinstance(asked, int | float) and not isinstance(asked, bool) else 0.5
    return min(most, max(0.1, seconds))
