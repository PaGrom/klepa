"""A scripted model behind an OpenAI-compatible API, for the real gateway's tests. Never used in production.

The gateway reaches it as the provider `klepatest` through Core's egress proxy. A test sets `script`: it gets the
request as `Request` and returns `Say(text)` or `Call(tool, arguments)`. Every request is kept in `requests`.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from aiohttp import web

PROVIDER = "klepatest"
MODEL = f"{PROVIDER}/scripted"
OTHER_MODEL = f"{PROVIDER}/scripted-two"  # the same script answers: for a change of the model
INTERNAL = "OPENCLAW_INTERNAL_CONTEXT"  # OpenClaw's own context messages are not the person's
CARRIER = "OpenClaw runtime context:"  # since 2026.10 OpenClaw's context comes as a user message starting so
SYSTEM_UPDATE = "System prompt update."  # since 2026.12: a changed instruction's sections, after the person's message


def _plain(call_id: object) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", str(call_id))


def text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(part.get("text", "") for part in content if isinstance(part, dict))
    return ""


@dataclass
class Request:
    messages: list[dict[str, Any]]
    tools: list[str]
    body: str = ""  # the whole request's JSON, for a canary: a tool's description can carry a secret too (#455)

    @property
    def system(self) -> str:
        """The instruction as the model has it: since OpenClaw 2026.12 a changed system prompt keeps its first version
        (the prompt cache) and the changed sections follow as a user message of their own (#485)."""
        return "\n".join(
            text_of(m.get("content"))
            for m in self.messages
            if m.get("role") in ("system", "developer")
            or (m.get("role") == "user" and text_of(m.get("content")).startswith(SYSTEM_UPDATE))
        )

    @property
    def human_index(self) -> int:
        for index in range(len(self.messages) - 1, -1, -1):
            message = self.messages[index]
            text = text_of(message.get("content"))
            person = not text.lstrip().startswith(CARRIER) and not text.startswith(SYSTEM_UPDATE)
            if message.get("role") == "user" and INTERNAL not in text and person:
                return index
        return -1

    @property
    def human(self) -> str:
        """The person's own words: OpenClaw wraps them in a conversation-info block and a runtime line."""
        index = self.human_index
        raw = text_of(self.messages[index].get("content")) if index >= 0 else ""
        body = raw.split("```", 2)[2] if raw.count("```") >= 2 else raw
        return body.split("\nRuntime:", 1)[0].strip()

    @property
    def images(self) -> list[tuple[int, int, int]]:
        """Every picture the request carries, as (bytes, width, height): OpenClaw puts a tool's image in a user message
        of its own after the tool's result (stage 2c-2)."""
        import base64
        import io

        from PIL import Image

        found = []
        for message in self.messages:
            content = message.get("content")
            for part in content if isinstance(content, list) else []:
                url = (part.get("image_url") or {}).get("url", "") if isinstance(part, dict) else ""
                if url.startswith("data:"):
                    data = base64.b64decode(url.split(",", 1)[1])
                    with Image.open(io.BytesIO(data)) as picture:
                        found.append((len(data), picture.width, picture.height))
        return found

    @property
    def tool_results(self) -> list[str]:
        """What tools answered since the person's last message, oldest first."""
        return [text_of(m.get("content")) for m in self.messages[self.human_index + 1 :] if m.get("role") == "tool"]


@dataclass
class Say:
    text: str
    delay: float = 0.0  # seconds the model "thinks" before it answers


@dataclass
class Call:
    tool: str
    arguments: dict[str, Any] = field(default_factory=dict)
    raw: str | None = None  # the arguments exactly as the model writes them, when a test needs odd JSON
    delay: float = 0.0


@dataclass
class Calls:
    """Several tools in one step of the model's (#789)."""

    calls: list[Call]
    delay: float = 0.0
    text: str | None = None  # what it writes beside them


@dataclass
class Fail:
    status: int  # what the provider answers instead: 401 for a token that stopped working, 529 when it is busy
    code: str | None = None  # the provider's own word for it (#815)
    message: str = "refused by the test"
    type: str | None = None  # the status's, when it says nothing else


# The error type a provider gives with each status: OpenClaw's report, and so the failure's kind, depends on it.
ERROR_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    429: "rate_limit_error",
    500: "api_error",
    529: "overloaded_error",
}


def echo(request: Request) -> Say | Call | Calls | Fail:
    return Say(f"STUB: {request.human[:200]}")


def provider_table(url: str) -> dict[str, Any]:
    """The reference-table entries that make the gateway use this model."""
    return {
        "models.mode": "merge",
        f"models.providers.{PROVIDER}": {
            "baseUrl": f"{url}/v1",
            "apiKey": "not-a-secret",
            "api": "openai-completions",
            "models": [
                {
                    "id": name,
                    "name": "Scripted",
                    "reasoning": False,
                    "input": ["text", "image"],  # stage 2c-2: it sees pictures, as Opus 5.5 does
                    "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
                    "contextWindow": 32000,
                    "maxTokens": 1000,
                    "api": "openai-completions",  # OpenClaw 2026.10 writes the provider's into each model
                }
                for name in ("scripted", "scripted-two")
            ],
        },
    }


class FakeModel:
    def __init__(self) -> None:
        self.script: Callable[[Request], Say | Call | Calls | Fail] = echo
        self.held: Callable[[Request], bool] | None = None  # a request waits while this is true of it
        self.answer_probes = True  # the gate's model probe gets "OK" whatever the script says for people
        # what each answer says its prompt took: a high count puts the session near compaction, where OpenClaw
        # would have its memory flush, were it on (#1031), and a higher one makes it shorten the talk
        self.prompt_tokens = 10
        self.call_ids: Callable[[int], str] = lambda n: f"call_{n}_{int(time.time() * 1000)}"
        self.own_ids_only = False  # as OpenAI: a request whose tool calls bear an id it never gave is refused (#815)
        self.refused: list[str] = []  # and the ids it was refused for
        self._given: set[str] = set()
        self.requests: list[Request] = []
        self.raw: list[bytes] = []  # every request body exactly as it left the gateway
        self.searched: list[dict[str, str]] = []  # #63: what the web search provider's plugin asked, stood in for here
        self.found: list[dict[str, Any]] = []  # and what it is answered
        self.url = ""
        self.port = 0
        self.busy = 0  # requests not answered yet
        self.failed = 0  # and those answered with an error
        self.crashes: list[str] = []  # what a test's script broke on
        self._calls = 0
        self._runner: web.AppRunner | None = None

    async def start(self) -> None:
        app = web.Application(client_max_size=64 * 1024 * 1024)  # a request may carry pictures
        app.router.add_get("/v1/models", self._models)
        app.router.add_post("/v1/chat/completions", self._complete)
        app.router.add_get("/brave/{path:.*}", self._search)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", self.port)
        await site.start()
        self.port = self._runner.addresses[0][1]
        self.url = f"http://127.0.0.1:{self.port}"

    async def move(self, port: int) -> None:
        """To the port a kept gateway asks (tests/keptgateway.py)."""
        await self.stop()
        self.port = port
        await self.start()

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _models(self, request: web.Request) -> web.Response:
        return web.json_response({"object": "list", "data": [{"id": "scripted", "object": "model", "owned_by": "t"}]})

    async def _search(self, request: web.Request) -> web.Response:
        self.searched.append(dict(request.query))
        return web.json_response({"web": {"results": self.found}})

    async def _complete(self, http: web.Request) -> web.StreamResponse:
        self.busy += 1
        try:
            return await self._answer(http)
        finally:
            self.busy -= 1

    async def _answer(self, http: web.Request) -> web.StreamResponse:
        raw = await http.read()
        self.raw.append(raw)
        body = json.loads(raw)
        tools = [t.get("function", {}).get("name") for t in body.get("tools") or [] if isinstance(t, dict)]
        names = [name for name in tools if isinstance(name, str)]
        request = Request(list(body.get("messages") or []), names, json.dumps(body, ensure_ascii=False))
        self.requests.append(request)
        ids = [call.get("id") for m in request.messages for call in m.get("tool_calls") or []]
        ids += [m["tool_call_id"] for m in request.messages if "tool_call_id" in m]
        # OpenClaw itself takes everything but letters and digits out of an id for this API
        foreign = [str(call_id) for call_id in ids if _plain(call_id) not in self._given]
        if self.own_ids_only and foreign:
            self.refused += foreign
            return web.json_response(
                {"error": {"message": f"Invalid call id: {foreign[0]}", "type": "invalid_request_error"}}, status=400
            )
        # The gate's model probe gets its answer whatever the test scripts for people.
        probe = self.answer_probes and "Klepa start check" in request.human
        while not probe and self.held is not None and self.held(request):
            await asyncio.sleep(0.05)
        try:
            decision = Say("OK") if probe else self.script(request)
        except Exception as exc:  # the script did not expect this: the provider's 500 alone would not say what
            self.failed += 1
            self.crashes.append(f"{exc!r} on {request.human[:80]!r} after {request.tool_results[-1:]}"[:600])
            raise
        self._calls += 1
        if not isinstance(decision, Fail) and decision.delay:
            await asyncio.sleep(decision.delay)
        if isinstance(decision, Fail):
            self.failed += 1
            kind = decision.type or ERROR_TYPES.get(decision.status, "api_error")
            error = {"error": {"message": decision.message, "type": kind, "code": decision.code}}
            return web.json_response(error, status=decision.status)
        if isinstance(decision, (Call, Calls)):
            calls = []
            for wanted in [decision] if isinstance(decision, Call) else decision.calls:
                self._calls += bool(calls)  # each its own id
                arguments = wanted.raw if wanted.raw is not None else json.dumps(wanted.arguments)
                call = {"id": self.call_ids(self._calls), "type": "function"}
                self._given.add(_plain(call["id"]))
                calls.append(call | {"function": {"name": wanted.tool, "arguments": arguments}})
            beside = decision.text if isinstance(decision, Calls) else None
            message: dict[str, Any] = {"role": "assistant", "content": beside, "tool_calls": calls}
            finish = "tool_calls"
        else:
            message = {"role": "assistant", "content": decision.text}
            finish = "stop"
        created, model = int(time.time()), body.get("model", "scripted")
        usage = {"prompt_tokens": self.prompt_tokens, "completion_tokens": 5, "total_tokens": self.prompt_tokens + 5}
        if not body.get("stream"):
            choice = {"index": 0, "message": message, "finish_reason": finish}
            return web.json_response(
                {"id": "chatcmpl-t", "object": "chat.completion", "created": created, "model": model}
                | {"choices": [choice], "usage": usage}
            )
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
        await response.prepare(http)

        async def chunk(delta: dict[str, Any], finish_reason: str | None = None) -> None:
            choice = {"index": 0, "delta": delta, "finish_reason": finish_reason}
            data = {"id": "chatcmpl-t", "object": "chat.completion.chunk", "created": created, "model": model}
            await response.write(f"data: {json.dumps(data | {'choices': [choice]}, ensure_ascii=False)}\n\n".encode())

        if finish == "tool_calls":
            await chunk({"role": "assistant", "content": message["content"]})
            for index, call in enumerate(message["tool_calls"]):
                head = {"index": index, "id": call["id"], "type": "function"}
                await chunk({"tool_calls": [head | {"function": {"name": call["function"]["name"], "arguments": ""}}]})
                rest = {"index": index, "function": {"arguments": call["function"]["arguments"]}}
                await chunk({"tool_calls": [rest]})
        else:
            await chunk({"role": "assistant", "content": ""})
            await chunk({"content": message["content"]})
        await chunk({}, finish)
        if (body.get("stream_options") or {}).get("include_usage"):
            data = {"id": "chatcmpl-t", "object": "chat.completion.chunk", "created": created, "model": model}
            await response.write(f"data: {json.dumps(data | {'choices': [], 'usage': usage})}\n\n".encode())
        await response.write(b"data: [DONE]\n\n")
        await response.write_eof()
        return response
