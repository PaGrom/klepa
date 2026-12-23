"""A gateway that speaks as much of OpenClaw's WebSocket protocol as Core's calls need (host/gatewaycall.py).
Never used in production. A test sets what it answers; every frame it got is kept."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

from aiohttp import web

TOKEN = "TEST-GATEWAY-TOKEN"
STARTING = {
    "code": "UNAVAILABLE",
    "message": "gateway starting; retry shortly",
    "retryable": True,
    "retryAfterMs": 100,
    "details": {"reason": "startup-sidecars"},
}


def refusal(code: str, message: str, **more: Any) -> dict[str, Any]:
    return {"code": code, "message": message} | more


class FakeGateway:
    def __init__(self) -> None:
        self.frames: list[dict[str, Any]] = []
        self.headers: list[dict[str, str]] = []
        self.connects: list[dict[str, Any]] = []  # answers to the next connects: an error each, else hello-ok
        self.scopes: list[str] | None = None  # what hello grants; None: what was asked for
        self.answer: Callable[[web.WebSocketResponse, dict[str, Any]], Awaitable[None]] = self.ok
        self.goodbyes = 0  # so many connections are closed cleanly before the challenge
        self.open = 0  # connections now
        self.port = 0
        self._runner: web.AppRunner | None = None

    @property
    def asked(self) -> list[tuple[str, Any]]:
        return [(frame["method"], frame["params"]) for frame in self.frames if frame["method"] != "connect"]

    async def ok(self, ws: web.WebSocketResponse, frame: dict[str, Any], payload: Any = None) -> None:
        await self.say(ws, frame, payload={"done": frame["method"]} if payload is None else payload)

    async def say(self, ws: web.WebSocketResponse, frame: dict[str, Any], **answer: Any) -> None:
        await ws.send_json({"type": "res", "id": frame["id"], "ok": "error" not in answer} | answer)

    async def start(self) -> FakeGateway:
        app = web.Application()
        app.router.add_get("/", self._serve)
        self._runner = web.AppRunner(app, access_log=None, shutdown_timeout=0.1)
        await self._runner.setup()
        await web.TCPSite(self._runner, "127.0.0.1", 0).start()
        self.port = self._runner.addresses[0][1]
        return self

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _serve(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(max_msg_size=64 << 20)
        await ws.prepare(request)
        self.headers.append(dict(request.headers))
        self.open += 1
        try:
            await self._speak(ws)
        finally:
            self.open -= 1
        return ws

    async def _speak(self, ws: web.WebSocketResponse) -> None:
        if self.goodbyes:
            self.goodbyes -= 1
            await ws.close()
            return
        await ws.send_json({"type": "event", "event": "connect.challenge", "payload": {"nonce": "n", "ts": 1}})
        async for message in ws:
            frame = json.loads(message.data)
            self.frames.append(frame)
            if frame["method"] != "connect":
                await self.answer(ws, frame)
            elif self.connects:
                await self.say(ws, frame, error=self.connects.pop(0))
                await ws.close()
            else:
                granted = frame["params"]["scopes"] if self.scopes is None else self.scopes
                await self.say(ws, frame, payload={"type": "hello-ok", "protocol": 4, "auth": {"scopes": granted}})
