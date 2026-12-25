"""The channel Core (#442 PR 2): `run_service` in channel mode, in the plain suite.

Channel mode needs Core's own gateway under launchd and OpenClaw's command line for the channel, the gate's probes,
the agent RPC and session deletes. The plain suite has neither, so the app's factories for them are stubbed here, each
recording what Core asked, and anything else that would reach OpenClaw's command line is refused and recorded
(`unexpected`). The plugin's side of the signed socket is the scripted `FakeAdapter`: it beats, and hands Core the
messages the channel feed builds (tests/channelfeed.py). Nothing here changes Core.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import secrets
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from channelfeed import album_facts, facts_of, press_of
from channelfeed import session_key as main_session_key
from fakeadapter import CHANNEL_REGISTRATIONS, HOOKS, FakeAdapter
from faketg import FakeTelegram
from gatefakes import FakeControl
from helpers import query, wait_until
from klepa_core import app, botapi, db
from klepa_core.host import runtime as rt
from klepa_core.host import standins
from klepa_core.host.agents import Agents
from klepa_core.host.channel import ChannelGate
from klepa_core.host.supervisor import Expectations, HostTiming
from klepa_core.topics import tab_of

CHANNEL_SECTION = (
    '\n[host]\nmode = "channel"\nmodel = "anthropic/claude-test"\nsocket = "{socket}"\n'
    'runtime_dir = "{runtime}"\nproxy_port = {proxy_port}\ngateway_port = {gateway_port}\n'
)


def channel_telegram(text: str, fake_tg: FakeTelegram) -> str:
    """Config text whose family bot is on the own Bot API server, which is the fake Telegram (config.py:528)."""
    port = fake_tg.url.rsplit(":", 1)[1]
    return text.replace("[telegram]\n", f'[telegram]\nbot_api = "local"\nbot_api_port = {port}\n', 1)


_real_gateway = app._gateway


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
        relay: bool = True,
        lacks: tuple[str, ...] = (),
        open_door: bool = False,
    ) -> None:
        self.cfg, self.monkeypatch, self.tg = cfg, monkeypatch, fake_tg
        if cfg.host is None:
            raise ValueError("ChannelCore needs a [host]")
        self.timing = timing or HostTiming(tick=0.05, channel_status=0.2, process_check=0.1)
        self.start_running = start_running
        self.agent = agent  # answers the agent RPC's params (a replay or a job); default: accepted, no text
        self.calls: list[tuple[str, Any]] = []
        self.unexpected: list[tuple[str, ...]] = []
        self.raw: dict[int, dict[str, Any]] = {}
        self.channel_running = False
        self.control = FakeControl()
        self.stop = asyncio.Event()
        self.core: asyncio.Task[bool] | None = None
        self.plugin: FakeAdapter | None = None
        self._beat: asyncio.Task[None] | None = None
        self._beat_stop = asyncio.Event()
        self.relay = relay  # OpenClaw's poll: what the fake Telegram holds goes to Core through the plugin
        self.lacks = lacks  # registrations the scripted plugin's heartbeat leaves out
        self.open_door = open_door  # OpenClaw's allowlist and group policy drop nothing: Core's own refusal is left
        self.expect: Expectations | None = None
        self.relayed: list[dict[str, Any]] = []
        self.failed: list[str] = []  # what the plugin handed a running Core that got no 200, and why
        self._relay: asyncio.Task[None] | None = None
        self._attaching: asyncio.Task[None] | None = None
        self._dispatched: set[tuple[Any, Any]] = set()

    # ---- the stubs ----------------------------------------------------------------------------------------------
    def _patch(self) -> None:
        mp = self.monkeypatch
        mp.setattr(app, "_gateway", self._gateway)
        mp.setattr(app, "_channel", self._channel)
        mp.setattr(app, "_agent_probes", lambda cfg, events: (self._probe, self._forget))
        mp.setattr(app, "_agent_rpc", lambda cfg: self._agent_rpc)
        mp.setattr(app, "_turn_rpc", lambda cfg, turns: self._agent_rpc)
        mp.setattr(app, "_notes_search", lambda cfg: self._found_nothing)
        mp.setattr(app, "_raw_updates", lambda cfg: self._raw)
        mp.setattr(app, "_raw_album", lambda cfg: self._raw_album)
        mp.setattr(app, "_memory_search", lambda cfg, alerts: True)
        mp.setattr(app, "_main_prune", lambda *a, **k: None)
        mp.setattr(app, "_job_reset", lambda cfg: self._yes)
        mp.setattr(app, "_forget_chat", lambda cfg: self._begun)
        mp.setattr(app, "_remake_chat", lambda cfg: self._begun)
        mp.setattr(app, "_gateway_made", lambda cfg: self._none_made)
        mp.setattr(app.sessions, "delete_one", lambda *args: True)  # a reminder's words turn
        mp.setattr(
            app.sessions, "begin_anew", lambda *args, **kw: app.sessions.Begun("reset")
        )  # a cut turn OpenClaw gave up
        mp.setattr(rt, "openclaw_json", self._refused)
        mp.setattr(app.gatewaycall, "call", self._refused)
        mp.setattr(app.gatewaycall, "call_followed", self._refused)
        mp.setattr(app.gatewaycall, "call_blocking", self._refused)

    def _gateway(self, cfg: Any, *, indexes: Any = None) -> tuple[Expectations, FakeControl]:
        """The gate holds the plugin to the reference table, as in production (#564); launchd is faked."""
        self.expect, _ = _real_gateway(cfg, indexes=indexes)
        return self.expect, self.control

    def _refused(self, *args: Any, **kw: Any) -> Any:
        # openclaw_json(runtime, layout, *words), or gatewaycall.call(gateway, method, params): the words name the call
        self.unexpected.append(tuple(a for a in args if isinstance(a, str))[:3])
        raise rt.HostRuntimeError("the plain suite has no OpenClaw")

    async def _yes(self, *args: Any) -> bool:
        return True

    async def _begun(self, *args: Any) -> Any:
        return app.sessions.Begun("reset")

    async def _none_made(self) -> set[str]:
        return set()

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
        self._took("turn_start", *await self.plugin.send("turn_start", run_id=run_id, session_key=key))
        if kind == "model_probe":
            self._took("turn_reply", *await self.plugin.turn_reply(run_id))
            return {"status": "ok", "result": {"payloads": [{"text": "ok"}]}}
        return {"status": "ok"}

    def _took(self, what: str, status: int, answer: dict[str, Any]) -> None:
        if status != 200:
            self.failed.append(f"{what}: {status} {answer}")

    async def _forget(self, key: str) -> bool:
        self.calls.append(("forget", key))
        return True

    async def _found_nothing(self, agent: str, query: str) -> dict[str, Any]:
        return {"agentId": agent, "results": []}

    async def _agent_rpc(self, params: dict[str, object]) -> dict[str, object]:
        self.calls.append(("job", params))
        if self.agent is not None:
            answer: dict[str, object] = await self.agent(params)
            return answer
        return {"status": "accepted", "runId": f"run-{secrets.token_hex(6)}"}

    async def _raw(self, update_id: int) -> dict[str, Any] | None:
        return self.raw.get(update_id)

    async def _raw_album(self, chat: int, group: str) -> list[dict[str, Any]]:
        """The parts of the album OpenClaw is dispatching: it drops an update's payload once its dispatch ends."""
        parts = [m for m in self.raw.values() if m["chat"]["id"] == chat and m.get("media_group_id") == group]
        return sorted(parts, key=lambda message: int(message["message_id"]))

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
        self._attaching = asyncio.create_task(self._attach())
        if self.start_running:
            await asyncio.wait({self._attaching, self.core}, timeout=20, return_when=asyncio.FIRST_COMPLETED)
            if self.core.done():
                self.core.result()  # Core failed to start: its error is the test's
            await wait_until(lambda: self.state() == "RUNNING" and self.channel_running, timeout=20)
        return self

    async def __aexit__(self, *exc: Any) -> None:
        self.stop.set()
        self._beat_stop.set()
        if self._attaching is not None and not self._attaching.done():
            self._attaching.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._attaching
        if self._relay is not None:
            self._relay.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._relay
        try:
            if self.core is not None and not self.core.done():
                await asyncio.wait_for(self.core, 30)
        finally:
            if self._beat is not None:
                # Core is gone, and nobody answers a heartbeat its closing socket took (#566)
                await asyncio.wait({self._beat}, timeout=0.2)
                self._beat.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._beat
        if exc[0] is None:  # else the test's own failure is the one to read
            if self.core is not None and self.core.done() and not self.core.cancelled():
                self.core.result()  # a Core that broke down during the test, which nobody looked at
            assert self.failed == [], self.failed  # Core took every hand-over (#565)
            assert self.unexpected == [], self.unexpected  # and nothing reached for OpenClaw's command line

    async def _attach(self) -> None:
        """The plugin connects once Core's socket is up: at once, or after a restore's hold, which runs first."""
        key_path: Path = self.cfg.adapter_key_path
        socket: Path = self.cfg.host.socket_path
        while not (key_path.exists() and socket.exists()):
            await asyncio.sleep(0.02)
        self.plugin = FakeAdapter(socket, key_path.read_bytes())
        assert self.expect is not None
        self.plugin.heartbeat_fields = {
            "registrations": [name for name in [*HOOKS, *CHANNEL_REGISTRATIONS] if name not in self.lacks],
            "plugin_sha256": rt.adapter_sha256(),
            "policy": dict(self.expect.policy),  # the plugin reads it from the config Core wrote
            "model": self.cfg.host.model,
            "runtime": self.expect.runtime,
            "version": rt.OPENCLAW_VERSION,
        }
        self._beat = asyncio.create_task(self.plugin.beat(self._beat_stop))
        if self.relay:
            self._relay = asyncio.create_task(self._poll())

    async def _poll(self) -> None:
        """OpenClaw's poll of the family bot, while it holds the token Core gave it: each update the fake Telegram
        holds goes to Core once, through the plugin, in order; a redelivery (faketg's `forced`) goes again.

        Harder than production after a restart (#565): a new ChannelCore hands over again all the fake Telegram holds.
        The real OpenClaw keeps its offset, and what Core did not take comes back through the plugin's spool."""
        seen: set[int] = set()
        while True:
            if self.channel_running and self.cfg.channel_token_path.exists():
                forced, self.tg.forced = self.tg.forced, []
                fresh = [update for update in self.tg.updates if update["update_id"] not in seen]
                for update in [*forced, *fresh]:
                    seen.add(update["update_id"])
                for parts in self._dispatches([*forced, *fresh]):
                    self.relayed.extend(parts)
                    try:
                        status, answer = await (self.send(parts[0]) if len(parts) == 1 else self.send_album(parts))
                    except Exception as exc:  # OpenClaw goes on with the next; a Core that is gone fails nothing
                        logging.getLogger(__name__).debug("dispatch failed", exc_info=True)
                        if not self.stop.is_set() and self.core is not None and not self.core.done():
                            self.failed.append(f"dispatch: {exc!r}")
                    else:
                        self._took("dispatch", status, answer)
            await asyncio.sleep(0.02)

    def _dispatches(self, updates: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
        """What of a poll OpenClaw hands the plugin: a member's private message or press (dmPolicy allowlist,
        groupPolicy disabled; nothing else reaches the plugin, but with `open_door`), an album's parts in a row as one
        dispatch."""
        members = {member.telegram_id for member in self.cfg.members}
        out: list[list[dict[str, Any]]] = []
        for update in updates:
            message = update.get("message")
            if isinstance(message, dict):  # OpenClaw's inbound dedupe: a message it dispatched goes once a run
                key = ((message.get("chat") or {}).get("id"), message.get("message_id"))
                if key in self._dispatched:
                    continue
                self._dispatched.add(key)
            if "callback_query" in update:
                if update["callback_query"]["from"]["id"] in members:
                    out.append([update])
                continue
            message = update.get("message")
            if not isinstance(message, dict):
                continue
            private = message.get("chat", {}).get("type") == "private"
            if not self.open_door and not (private and (message.get("from") or {}).get("id") in members):
                continue
            group = message.get("media_group_id")
            last = out[-1][-1].get("message") if out else None
            if group is not None and isinstance(last, dict) and last.get("media_group_id") == group:
                out[-1].append(update)
            else:
                out.append([update])
        return out

    async def send_album(self, parts: list[dict[str, Any]]) -> tuple[int, dict[str, Any]]:
        """The plugin's hand-over of an album: one dispatch under its last part's ids."""
        assert self.plugin is not None
        for part in parts:
            self.raw[int(part["update_id"])] = dict(part["message"])
        last = parts[-1]["message"]
        facts = album_facts(parts, inbound=self._inbound(), files=self.tg.files)
        facts["session_key"] = self.session_key(int(last["chat"]["id"]), last.get("message_thread_id"))
        try:
            return await self.plugin.send("dispatch", **facts)
        finally:
            for part in parts:
                self.raw.pop(int(part["update_id"]), None)

    # ---- what a test asks ---------------------------------------------------------------------------------------
    def state(self) -> str | None:
        rows = query(self.cfg, "SELECT data FROM event_log WHERE kind = 'host_state' ORDER BY id DESC LIMIT 1")
        return json.loads(rows[0]["data"])["state"] if rows else None

    def events(self) -> list[str]:
        return [row["kind"] for row in query(self.cfg, "SELECT kind FROM event_log ORDER BY id")]

    def sent(self) -> list[str]:
        return [item["params"].get("text", "") for item in self.tg.sent]

    def session_key(self, chat: int, thread: int | None = None) -> str:
        """OpenClaw's session of a member's chat: on the member's own agent (#494); any other chat's is main's."""
        if chat not in {member.telegram_id for member in self.cfg.members}:
            return main_session_key(chat, thread)
        agents = Agents.of_members(self.cfg.members, standins.stored(self.cfg.core_db_path))
        with contextlib.closing(sqlite3.connect(self.cfg.journal_path)) as topics:  # bound, as the plugin does (#718)
            agents.tab_of = functools.partial(tab_of, topics)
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
        try:
            return await self.plugin.send("dispatch", **facts)
        finally:
            self.raw.pop(int(update["update_id"]), None)

    def _inbound(self) -> Path:
        from klepa_core.host import reference

        folder: Path = reference.layout_of(self.cfg).inbound_media
        folder.mkdir(parents=True, exist_ok=True)
        return folder


async def channel_run_until(
    cfg: Any, monkeypatch: Any, fake_tg: FakeTelegram, predicate: Any, *, timeout: float = 15.0, **kw: Any
) -> None:
    """helpers.run_until in channel mode: Core runs until `predicate()`, OpenClaw's poll relaying the fake Telegram."""
    async with ChannelCore(cfg, monkeypatch, fake_tg, start_running=False, **kw) as core:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while not predicate():
            assert core.core is not None
            if core.core.done():
                core.core.result()
                raise AssertionError("Core stopped before the condition was reached")
            if loop.time() > deadline:
                raise AssertionError("condition not reached in time")
            await asyncio.sleep(0.05)


def model_turns(cfg: Any) -> list[tuple[int, int | None]]:
    """Channel mode: the messages that went to the model, as (chat, thread): a ledger row each, its thread the one
    the journaled update carries. OpenClaw answers them, not Core's outbox, so the fake Telegram never sees it."""
    try:
        with closing(sqlite3.connect(cfg.journal_path)) as conn:
            raws = [json.loads(row[0]).get("message") or {} for row in conn.execute("SELECT raw FROM inbound_update")]
    except sqlite3.OperationalError:  # Core has not made its journal yet
        return []
    threads = {(m["chat"]["id"], m["message_id"]): m.get("message_thread_id") for m in raws if m}
    rows = query(cfg, "SELECT chat_id, message_id FROM host_message WHERE kind = 'text' ORDER BY id")
    return [(row["chat_id"], threads.get((row["chat_id"], row["message_id"]))) for row in rows]


def file_turns(cfg: Any) -> int:
    """Channel mode: how many file turns went to the model (a ledger row of kind 'attachment' each)."""
    return int(query(cfg, "SELECT COUNT(*) FROM host_message WHERE kind = 'attachment'")[0][0])


async def channel_kill_at(
    cfg: Any, monkeypatch: Any, fake_tg: FakeTelegram, reached: Any, *, timeout: float = 15.0, **kw: Any
) -> None:
    """Core runs until `reached()`, then dies there: its task is cancelled, as power loss or kill -9 would stop it.
    The plugin is gone with it; the next ChannelCore's relay is OpenClaw's poll after the restart, which delivers
    again what Core never answered (the intake's journal makes a second delivery change nothing)."""
    async with ChannelCore(cfg, monkeypatch, fake_tg, start_running=False, **kw) as core:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        assert core.core is not None
        while not reached():
            if core.core.done():
                core.core.result()
                raise AssertionError("Core stopped before the point it was to die at")
            if loop.time() > deadline:
                raise AssertionError("the point Core was to die at was not reached in time")
            await asyncio.sleep(0.02)
        core.core.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await core.core
        core.failed.clear()  # the point it died at may be in a hand-over: that failure is the test's own


def file_turn_sizes(cfg: Any) -> list[int]:
    """Channel mode: each file turn's number of files, in order: v2's receipt "got N files" is a turn of N."""
    rows = query(
        cfg,
        "SELECT COUNT(i.position) FROM host_message m LEFT JOIN host_message_item i ON i.host_message_id = m.id "
        "WHERE m.kind = 'attachment' GROUP BY m.id ORDER BY m.id",
    )
    return [int(row[0]) for row in rows]
