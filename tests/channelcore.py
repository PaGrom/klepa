"""The channel Core (#442 PR 2): `run_service` in channel mode, in the plain suite.

Channel mode needs Core's own gateway under launchd and OpenClaw's command line for the channel, the gate's probes,
the agent RPC and session deletes. The plain suite has neither, so the app's factories for them are stubbed here, each
recording what Core asked, and anything else that would reach OpenClaw's command line is refused and recorded
(`unexpected`). The plugin's side of the signed socket is the scripted `FakeAdapter`: it beats, and hands Core the
messages the channel feed builds (tests/channelfeed.py). Nothing here changes Core.
"""

from __future__ import annotations

import asyncio
import json
import secrets
from pathlib import Path
from typing import Any

from channelfeed import facts_of, press_of
from fakeadapter import FakeAdapter
from faketg import FakeTelegram
from helpers import query, wait_until
from klepa_core import app, botapi, db
from klepa_core.host import runtime as rt
from klepa_core.host import standins
from klepa_core.host.agents import Agents
from klepa_core.host.channel import ChannelGate
from klepa_core.host.supervisor import GatewayUnknown, HostTiming

CHANNEL_SECTION = (
    '\n[host]\nmode = "channel"\ngateway = "launchd"\nmodel = "anthropic/claude-test"\nsocket = "{socket}"\n'
    'runtime_dir = "{runtime}"\napi_port = {api_port}\nproxy_port = {proxy_port}\ngateway_port = {gateway_port}\n'
)


def channel_telegram(text: str, fake_tg: FakeTelegram) -> str:
    """Config text whose family bot is on the own Bot API server, which is the fake Telegram (config.py:528)."""
    port = fake_tg.url.rsplit(":", 1)[1]
    return text.replace("[telegram]\n", f'[telegram]\nbot_api = "local"\nbot_api_port = {port}\n', 1)


class FakeControl:
    """Core's control of the gateway. Managed: Core starts it and watches its process, as with launchd."""

    def __init__(self, ready: Any = None, *, managed: bool = False, start: Any = None) -> None:
        self.answer = ready
        self.managed = managed
        self.start_answer = start
        self.stops = 0
        self.starts = 0
        self.running: str | None = None
        self.login: str | None = None  # host login: "busy" while it runs, "stopped" once it stopped the gateway

    def login_state(self) -> str | None:
        state = self.login
        if state == "stopped":
            self.login = None  # read once, as the mark is removed
        return state

    async def start(self) -> Any:
        self.starts += 1
        if isinstance(self.start_answer, Exception):
            raise self.start_answer
        if self.start_answer is None and self.running is None:
            self.running = f"process-{self.starts}"
        return self.start_answer

    async def ready(self) -> Any:
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    async def stop(self) -> None:
        self.stops += 1
        self.running = None

    async def process(self) -> Any:
        if self.running == "unknown":
            raise GatewayUnknown("launchctl print failed")
        return self.running


class ChannelCore:
    """`run_service(cfg)` in channel mode, with the scripted plugin on its socket. `calls` is every step Core asked of
    the gateway's side, in order: ("probe" | "model_probe", key), (an RPC method, params), ("job", params)."""

    def __init__(
        self,
        cfg: Any,
        monkeypatch: Any,
        fake_tg: FakeTelegram,
        *,
        timing: HostTiming | None = None,
        start_running: bool = True,
        agent: Any = None,
    ) -> None:
        self.cfg, self.monkeypatch, self.tg = cfg, monkeypatch, fake_tg
        self.timing = timing or HostTiming(tick=0.05, channel_status=0.2, process_check=0.1)
        self.start_running = start_running
        self.agent = agent  # answers the agent RPC's params (a replay or a job); default: accepted, no text
        self.calls: list[tuple[str, Any]] = []
        self.unexpected: list[tuple[str, ...]] = []
        self.raw: dict[int, dict[str, Any]] = {}
        self.channel_running = False
        self.control = FakeControl(managed=True)
        self.stop = asyncio.Event()
        self.core: asyncio.Task[bool] | None = None
        self.plugin: FakeAdapter | None = None
        self._beat: asyncio.Task[None] | None = None
        self._beat_stop = asyncio.Event()

    # ---- the stubs ----------------------------------------------------------------------------------------------
    def _patch(self) -> None:
        mp = self.monkeypatch
        mp.setattr(app, "_gateway", lambda cfg, key, indexes=None: (None, self.control))
        mp.setattr(app, "_channel", self._channel)
        mp.setattr(app, "_agent_probes", lambda cfg: (self._probe, self._forget))
        mp.setattr(app, "_agent_rpc", lambda cfg: self._agent_rpc)
        mp.setattr(app, "_raw_updates", lambda cfg: self._raw)
        mp.setattr(app, "_memory_search", lambda cfg, alerts: True)
        mp.setattr(app, "_main_prune", lambda *a, **k: None)
        mp.setattr(app, "_job_reset", lambda cfg: self._yes)
        mp.setattr(app, "_forget_chat", lambda cfg: self._yes)
        mp.setattr(app, "_forget", lambda cfg: self._yes)
        mp.setattr(rt, "openclaw_json", self._refused)
        mp.setattr(rt, "gateway_call", self._refused)

    def _refused(self, *args: Any, **kw: Any) -> Any:
        self.unexpected.append(tuple(str(a) for a in args[2:5]))
        raise rt.HostRuntimeError("the plain suite has no OpenClaw")

    async def _yes(self, *args: Any) -> bool:
        return True

    def _channel(self, cfg: Any, events: Any) -> ChannelGate:
        async def rpc(method: str, params: dict[str, object]) -> dict[str, object]:
            self.calls.append((method, params))
            if method == "channels.start":
                self.channel_running = True
            elif method == "channels.stop":
                self.channel_running = False
            return {"channelAccounts": {"telegram": [{"running": self.channel_running}]}}

        return ChannelGate(cfg.token_file, cfg.channel_token_path, rpc, events)

    async def _probe(self, key: str, budget: float) -> dict[str, object]:
        """The gate's probe runs: OpenClaw's hooks run in the plugin, which reports the run's start to Core."""
        kind = "model_probe" if ":klepa-modelprobe:" in key else "probe"
        self.calls.append((kind, key))
        assert self.plugin is not None
        run_id = f"run-{secrets.token_hex(6)}"
        await self.plugin.send("turn_start", run_id=run_id, session_key=key)
        if kind == "model_probe":
            await self.plugin.turn_reply(run_id)
            return {"status": "ok", "result": {"payloads": [{"text": "ok"}]}}
        return {"status": "ok"}

    async def _forget(self, key: str) -> bool:
        self.calls.append(("forget", key))
        return True

    async def _agent_rpc(self, params: dict[str, object]) -> dict[str, object]:
        self.calls.append(("job", params))
        if self.agent is not None:
            answer: dict[str, object] = await self.agent(params)
            return answer
        return {"status": "accepted", "runId": f"run-{secrets.token_hex(6)}"}

    async def _raw(self, update_id: int) -> dict[str, Any] | None:
        return self.raw.get(update_id)

    # ---- the run ------------------------------------------------------------------------------------------------
    async def __aenter__(self) -> ChannelCore:
        self._patch()
        app.init_layout(self.cfg)
        conn = db.connect(self.cfg.core_db_path)
        try:
            botapi.set_mode(conn, "local", "use")  # as `klepa-core botapi use` leaves it
        finally:
            conn.close()
        self.tg.local_dir = self.cfg.botapi_dir
        self.core = asyncio.create_task(
            app.run_service(
                self.cfg, self.stop, copy_interval=0.2, retry_seconds=1.0, documents_grace=0.0, host_timing=self.timing
            )
        )
        key_path: Path = self.cfg.adapter_key_path
        socket: Path = self.cfg.host.socket_path
        await wait_until(lambda: (key_path.exists() and socket.exists()) or self.core.done(), timeout=20)
        if self.core.done():
            self.core.result()  # Core failed to start: its error is the test's
        self.plugin = FakeAdapter(socket, key_path.read_bytes())
        self.plugin.heartbeat_fields["channel"] = True
        self._beat = asyncio.create_task(self.plugin.beat(self._beat_stop))
        if self.start_running:
            await wait_until(lambda: self.state() == "RUNNING" and self.channel_running, timeout=20)
        return self

    async def __aexit__(self, *exc: Any) -> None:
        self.stop.set()
        self._beat_stop.set()
        if self._beat is not None:
            await self._beat
        if self.core is not None and not self.core.done():
            await asyncio.wait_for(self.core, 30)

    # ---- what a test asks ---------------------------------------------------------------------------------------
    def state(self) -> str | None:
        rows = query(self.cfg, "SELECT data FROM event_log WHERE kind = 'host_state' ORDER BY id DESC LIMIT 1")
        return json.loads(rows[0]["data"])["state"] if rows else None

    def events(self) -> list[str]:
        return [row["kind"] for row in query(self.cfg, "SELECT kind FROM event_log ORDER BY id")]

    def sent(self) -> list[str]:
        return [message.get("text", "") for message in self.tg.sent]

    def session_key(self, chat: int, thread: int | None = None) -> str:
        """OpenClaw's session of a member's chat: on the member's own agent (#494)."""
        agents = Agents.of_members(self.cfg.members, standins.stored(self.cfg.core_db_path))
        return agents.person_key(chat, thread)

    async def send(self, update: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """The plugin's hand-over of one update: a press, or a message's dispatch (its raw message kept first)."""
        assert self.plugin is not None
        if "callback_query" in update:
            return await self.plugin.send("press", **press_of(update))
        message = update["message"]
        self.raw[int(update["update_id"])] = dict(message)
        inbound = self._inbound()
        facts = facts_of(update, inbound=inbound, files=self.tg.files)
        facts["session_key"] = self.session_key(int(message["chat"]["id"]), message.get("message_thread_id"))
        return await self.plugin.send("dispatch", **facts)

    def _inbound(self) -> Path:
        from klepa_core.host import reference

        folder: Path = reference.layout_of(self.cfg).inbound_media
        folder.mkdir(parents=True, exist_ok=True)
        return folder
