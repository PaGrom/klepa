"""The stand: the real Core and the real gateway on the fake Telegram, as tests/test_gateway_live.py has it, with one
difference: with the real model its home stays, for the sign-in in it. What a dialogue leaves is wiped before the next.

The install has a name of its own, so its launchd agents, ports and folders are never another Klepa's."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import time
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest import mock
from zoneinfo import ZoneInfo

import fakemodel
from helpers import SERVICE_TOKEN, TEST_TOKEN, free_gateway_port, free_port, wait_until
from klepa_core import app, botapi, db, instance
from klepa_core.config import OPENAI_HOSTS, Config, load_config
from klepa_core.host import adapter, gateway, memoryassets, reference, sessions
from klepa_core.host import install as host
from klepa_core.host import runtime as rt
from klepa_core.host import supervisor as watched
from klepa_core.host.supervisor import HostTiming, Supervisor
from weekfakes import WeekOnRequest

from . import pace
from .budget import ACCOUNT, Stopped, windows
from .telegram import ExamTelegram

MARK = ".klepa-exam"  # only a folder with it is ever wiped
SCRIPTED_TOKEN = "sk-ant-oat01-TEST-ONLY-NOT-A-TOKEN-" + "x" * 64
PEOPLE = {"en": ("Nora", "Felix"), "ru": ("Nora", "Felix")}
READY_SECONDS = 400.0
PATIENT = HostTiming(first_heartbeat=200.0, probe=150.0)  # as the live suite: a busy Mac is no fault of a dialogue
ASK_AGAIN_SECONDS = 3.0
TAB_SECONDS = 12.0  # two heartbeats: the plugin has bound the tab
# One zone for each hour of the day: the family lives where it is the dialogue's hour now, so no clock is faked.
ZONES = (
    "Pacific/Pago_Pago", "Pacific/Honolulu", "America/Anchorage", "America/Los_Angeles", "America/Denver",
    "America/Chicago", "America/New_York", "America/Halifax", "America/Sao_Paulo", "Atlantic/South_Georgia",
    "Atlantic/Cape_Verde", "UTC", "Europe/Berlin", "Europe/Athens", "Europe/Istanbul", "Asia/Dubai", "Asia/Karachi",
    "Asia/Dhaka", "Asia/Bangkok", "Asia/Singapore", "Asia/Tokyo", "Australia/Brisbane", "Pacific/Noumea",
    "Pacific/Auckland",
)  # fmt: skip


def zone_for(clock: str, now: datetime) -> str:
    """The zone whose clock is nearest to `clock` now."""
    hour, minute = (int(part) for part in clock.split(":"))

    def off(name: str) -> int:
        there = now.astimezone(ZoneInfo(name))
        apart = abs(there.hour * 60 + there.minute - hour * 60 - minute)
        return min(apart, 24 * 60 - apart)

    return min(ZONES, key=off)


def missing(source: Path) -> str | None:
    """What an installed runtime lacks of what this build pins; None when it is whole."""
    real = rt.Runtime(source)
    if rt._node_version(real, rt._run) != f"v{rt.NODE_VERSION}":
        return f"no Node {rt.NODE_VERSION} that answers"
    for name in rt.RUNTIME_FILES:
        theirs = real.openclaw_dir / name
        if not theirs.exists() or theirs.read_bytes() != rt.packaged("runtime", name).read_bytes():
            return f"another {name} than this build's"
    if rt._openclaw_version(real, rt._run) != rt.OPENCLAW_VERSION:
        return f"no OpenClaw {rt.OPENCLAW_VERSION} that answers"
    return None if memoryassets.ready(source) is not None else "no search files of this build"


def installed(cfg: Config) -> None:
    """`host install` for the exam's home. It mends what it finds broken, and here that is another install's: a
    download or an npm run ends the exam instead."""

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if any(Path(part).name in ("npm", "npm-cli.js") for part in argv[:2]):
            raise Stopped("the installed OpenClaw does not answer: its own install mends it, not the exam")
        return rt._run(argv, **kwargs)

    def fetch(url: str, target: Path, most: int) -> None:
        raise Stopped("the installed runtime is not whole: its own install mends it, not the exam")

    host.install(cfg, say=lambda line: None, run=run, fetch=fetch)


@dataclass(frozen=True)
class Home:
    root: Path

    @property
    def instance(self) -> str:
        """The install's name, and so its launchd agent's: this folder's alone. No run stops another's gateway."""
        return f"exam-{hashlib.sha256(str(self.root.resolve()).encode()).hexdigest()[:6]}"

    @property
    def label(self) -> str:
        """Its gateway's launchd agent."""
        return instance.label(self.instance, "gateway")

    @property
    def config(self) -> Path:
        return self.root / "config.toml"

    @property
    def data(self) -> Path:
        return self.root / "data"

    def make(self, source: Path, whole: Callable[[Path], str | None] = missing) -> None:
        """The folders, and a runtime of its own that reads the installed Node, OpenClaw and search files. They are
        another Klepa's: what is not `whole` there is that install's to mend, never the exam's, through these links."""
        self.look(whole, source)
        if self.root.exists() and any(self.root.iterdir()) and not (self.root / MARK).exists():
            raise Stopped(f"{self.root} holds something that is not the exam's")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.root.chmod(0o700)
        (self.root / MARK).touch()
        mine, real = rt.Runtime(self.root / "runtime"), rt.Runtime(source)
        mine.root.mkdir(mode=0o700, exist_ok=True)
        for path in (real.node_dir, real.openclaw_dir, source / "memory"):
            link = mine.root / path.name
            if link.is_symlink() and link.readlink() == path:
                continue  # a run that plays now reads through it
            if link.is_symlink():
                link.unlink()
            link.symlink_to(path)

    def look(self, whole: Callable[[Path], str | None], source: Path | None = None) -> None:
        lacks = whole(source or self.root / "runtime")
        if lacks is not None:
            raise Stopped(f"the installed runtime has {lacks}; `klepa host install` of this version puts it right")

    @contextlib.contextmanager
    def held(self) -> Iterator[None]:
        """One run at a time: there is one sign-in, and so one gateway."""
        with (self.root / "run.lock").open("w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise Stopped("another exam runs in this home") from None
            yield

    def wipe(self) -> None:
        """Everything a dialogue left, but for the gateway's folder: the sign-in is its `main` agent's. The members'
        agents go with what they remember; the next people have ids of their own."""
        if not (self.root / MARK).exists():
            raise Stopped(f"{self.root} is not the exam's")
        for path in (self.data, self.data / "host", self.data / "host" / "state", self.data / "host/state/agents"):
            if path.is_symlink():
                raise Stopped(f"{path} is a link: what it leads to is not the exam's")
        for path in [*self.data.glob("*"), self.root / "documents"]:
            if path.name != "host":
                shutil.rmtree(path) if path.is_dir() and not path.is_symlink() else path.unlink(missing_ok=True)
        gone = [*self.data.glob("host/workspace-m*"), *self.data.glob("host/state/agents/m[0-9]*")]
        for path in [*gone, self.data / "host" / "state" / "media"]:
            shutil.rmtree(path, ignore_errors=True)
        for mark in self.data.glob("host/seen-m*"):  # Core's, of notes it saw: the next owner would read of a loss
            mark.unlink()


def config_text(home: Home, *, language: str, zone: str, model: str, telegram: int, service: str, ids: tuple[int, int],
                scripted: bool) -> str:  # fmt: skip
    """An install as a family has it: the defaults, but for the daily jobs, which nobody waits for here."""
    first, second = PEOPLE.get(language, PEOPLE["en"])
    allow = "" if scripted else ", ".join(f'"{name}:{port}"' for name, port in OPENAI_HOSTS)
    keys = home.data / "keys"
    return f"""
instance = "{home.instance}"
timezone = "{zone}"
locale = "{language}"

[paths]
data_dir = "{home.data}"
documents_dir = "{home.root / "documents"}"

[telegram]
token_file = "{keys / "family-bot.token"}"
api_root = "http://127.0.0.1:{telegram}"
bot_api = "local"
bot_api_port = {telegram}

[intake]
poll_timeout_seconds = 1

[schedule]
snapshot_at = "off"
daily_line_at = "off"
full_path_at = "off"
release_check_at = "off"

[service_bot]
token_file = "{keys / "service-bot.token"}"
api_root = "{service}"

[[members]]
person_id = "first"
telegram_id = {ids[0]}
name = "{first}"
role = "member"

[[members]]
person_id = "second"
telegram_id = {ids[1]}
name = "{second}"
role = "owner"

[processing]

[host]
mode = "channel"
model = "{model}"
egress_allow = [{allow}]
runtime_dir = "{home.root / "runtime"}"
proxy_port = {free_port()}
gateway_port = {free_gateway_port()}
"""


def configure(home: Home, text: str) -> Config:
    home.data.mkdir(mode=0o700, exist_ok=True)
    (home.root / "documents").mkdir(exist_ok=True)
    keys = home.data / "keys"
    keys.mkdir(mode=0o700, exist_ok=True)
    for name, token in (("family-bot.token", TEST_TOKEN), ("service-bot.token", SERVICE_TOKEN)):
        path = keys / name
        path.touch(mode=0o600)
        path.write_text(token)
    home.config.touch(mode=0o600)
    home.config.write_text(text, encoding="utf-8")
    return load_config(home.config)


@dataclass
class Stand:
    cfg: Config
    telegram: ExamTelegram
    service: ExamTelegram
    ids: tuple[int, int]
    zone: ZoneInfo
    failed: list[str]  # why turns failed, of any kind, as the gateway told Core
    tab: int | None = None

    @contextlib.contextmanager
    def core(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(f"file:{self.cfg.core_db_path}?mode=ro", uri=True, timeout=10)
        try:
            yield conn
        finally:
            conn.close()

    def events(self) -> set[str]:
        with self.core() as conn:
            return {row[0] for row in conn.execute("SELECT DISTINCT kind FROM event_log")}

    async def usage(self) -> dict[str, float]:
        """How much of each of the plan's limits is used, asked by the gateway with its own sign-in: Core's proxy, in
        this loop, carries the question. Empty when it cannot tell; its first answer may come before it has asked."""
        assert self.cfg.host is not None
        runtime, layout = rt.Runtime(self.cfg.host.runtime_dir), reference.layout_of(self.cfg)
        argv = ("gateway", "call", "usage.status", "--params", "{}")
        for _ in range(3):
            with contextlib.suppress(rt.HostRuntimeError):
                if found := windows(await asyncio.to_thread(rt.openclaw_json, runtime, layout, *argv)):
                    return found
            await asyncio.sleep(3.0)
        return {}

    async def steps(self) -> list[pace.Step]:
        """The model's steps in the people's conversations. A run is worth its checks without them."""
        assert self.cfg.host is not None
        state, node = reference.layout_of(self.cfg).state_dir, rt.Runtime(self.cfg.host.runtime_dir).node
        try:
            return await asyncio.to_thread(pace.steps, state, node)
        except (OSError, sqlite3.Error, subprocess.SubprocessError, ValueError):
            return []


def hearing(failed: list[str]) -> list[Any]:
    """Every turn the gateway tells Core it failed, with the reason: a person's by its reply, and by its end alone a
    background one's (a reading, a reminder's words), which has no reply and which Core only tries again."""
    server = adapter.AdapterServer
    reply, end = server._turn_reply, server._turn_end

    def replied(self: adapter.AdapterServer, boot_id: str, message: dict[str, Any]) -> dict[str, Any]:
        if message.get("error") is not False:
            failed.append(adapter._reason(message))
        return reply(self, boot_id, message)

    def ended(self: adapter.AdapterServer, boot_id: str, message: dict[str, Any]) -> dict[str, Any]:
        reason = adapter._reason(message)
        blocked = ":klepa-probe:" in str(message.get("session_key"))  # the start gate's, by Core and on purpose (#1191)
        # an attempt refused once is tried with a new sign-in
        if message.get("success") is not True and reason != "auth" and not blocked:
            failed.append(reason)
        return end(self, boot_id, message)

    return [mock.patch.object(server, "_turn_reply", replied), mock.patch.object(server, "_turn_end", ended)]


def _scripted(cfg: Config, model: fakemodel.FakeModel) -> tuple[Config, list[Any]]:
    """The scripted model in the real one's place. It is on this Mac, and OpenClaw asks it past Core's proxy."""
    assert cfg.host is not None
    cfg = replace(cfg, host=replace(cfg.host, model=fakemodel.MODEL))
    table = reference.FIXED | fakemodel.provider_table(model.url)
    return cfg, [mock.patch.object(reference, "FIXED", table)]


def _tab(cfg: Config, telegram: ExamTelegram, chat: int) -> int:
    """Klepa's tab in the first person's chat, as every family has it: Core makes one with its first line there."""
    with contextlib.closing(sqlite3.connect(cfg.journal_path, timeout=10)) as conn, conn:
        row = conn.execute("SELECT thread_id FROM topic WHERE chat_id = ? AND purpose = 'chat'", (chat,)).fetchone()
        if row is not None:
            return int(row[0])
        thread = 777
        telegram.topics[thread] = chat
        conn.execute("INSERT INTO topic(chat_id, purpose, thread_id) VALUES (?, 'chat', ?)", (chat, thread))
        return thread


async def _signed_in(cfg: Config) -> bool:
    """OpenClaw cannot tell while something else holds its state for a moment: that is not "not signed in"."""
    for _ in range(5):
        found = await asyncio.to_thread(host.has_model_access, cfg)
        if found is not None:
            return found
        await asyncio.sleep(ASK_AGAIN_SECONDS)
    raise Stopped("OpenClaw cannot say whether this home is signed in: run it again")


Turn = Callable[[], contextlib.AbstractAsyncContextManager[object]]


@contextlib.asynccontextmanager
async def stand(home: Home, *, language: str, clock: str, model: str | fakemodel.FakeModel,
                turn: Turn = contextlib.nullcontext, extra: str = "") -> AsyncIterator[Stand]:  # fmt: skip
    """`model`: the account's (`openai/<id>`), with the home's sign-in, or a scripted one. `turn`: held while the
    gateway starts, for a run beside the live suite's. `extra`: what the config has besides."""
    scripted = isinstance(model, fakemodel.FakeModel)
    await _down(home)  # one that a killed run left
    home.wipe()
    home.look(missing)  # again: the install may have been upgraded since the run began
    zone = zone_for(clock, datetime.now().astimezone())
    first = 1_000_000_000 + int(time.time()) % 1_000_000_000  # nobody the gateway has met
    ids = (first, first + 1)
    telegram, service = ExamTelegram(TEST_TOKEN), ExamTelegram(SERVICE_TOKEN, "klepa_service_test_bot")
    # with one name for both the model took the writer for somebody else (#1252)
    telegram.names = service.names = dict(zip(ids, PEOPLE.get(language, PEOPLE["en"]), strict=True))
    telegram.has_topics_enabled = True
    probed: list[str | None] = []
    failed: list[str] = []
    whys: list[str] = []
    ask, outcome, refusal = Supervisor._ask_model, watched._model_outcome, watched._refusal

    async def recorded(self: Supervisor, boot: str | None) -> str | None:
        probed.append(await ask(self, boot))
        return probed[-1]

    def told(answer: Any) -> str:
        if isinstance(answer, dict) and isinstance(answer.get("error"), str):
            whys.append(answer["error"])
        return outcome(answer)

    def refused(run: asyncio.Task[Any]) -> str | None:
        if (kind := refusal(run)) is not None:
            whys.append(run.result()["error"])
        return kind

    patches: list[Any] = [
        mock.patch.object(watched, "_model_outcome", told),
        mock.patch.object(watched, "_refusal", refused),
        mock.patch.object(Supervisor, "_ask_model", recorded),
        mock.patch.object(app, "Week", WeekOnRequest),
        *hearing(failed),
    ]
    await telegram.start()
    await service.start()
    try:
        text = config_text(
            home, language=language, zone=zone, model="anthropic/claude-test" if scripted else str(model),
            telegram=int(telegram.url.rsplit(":", 1)[1]), service=service.url, ids=ids, scripted=scripted,
        )  # fmt: skip
        cfg = configure(home, text + extra)
        if isinstance(model, fakemodel.FakeModel):
            cfg, more = _scripted(cfg, model)
            patches += more
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            app.init_layout(cfg)
            conn = db.connect(cfg.core_db_path)
            conn.execute(
                "INSERT INTO service_binding(person_id, chat_id, bound_at) VALUES ('second', ?, 't')", (ids[1],)
            )
            botapi.set_mode(conn, "local", "use")
            conn.close()
            telegram.local_dir = cfg.botapi_dir
            await asyncio.to_thread(installed, cfg)
            if scripted:
                await asyncio.to_thread(host.login, cfg, SCRIPTED_TOKEN)
            elif not await _signed_in(cfg):
                raise Stopped("this home is not signed in: python -m exam signin")
            stop = asyncio.Event()
            made = Stand(cfg, telegram, service, ids, ZoneInfo(zone), failed)
            core: asyncio.Task[bool] | None = None
            try:
                async with turn():
                    core = asyncio.create_task(app.run_service(cfg, stop, documents_grace=0.0, host_timing=PATIENT))
                    await _open(made, core, probed, whys)
                # a job the last dialogue's end cut left its session, and this one's first job may have its number
                call = app._session_call(cfg)  # Core's own way to its gateway
                if not await asyncio.to_thread(sessions.delete_jobs, call, reference.layout_of(cfg)):
                    raise Stopped("the last dialogue's sessions could not be deleted")
                made.tab = _tab(cfg, telegram, ids[0])
                await asyncio.sleep(TAB_SECONDS)
                yield made
            finally:
                stop.set()
                if core is not None:
                    with contextlib.suppress(asyncio.TimeoutError):  # wait_for cancels one that does not end
                        await asyncio.wait_for(core, 60)
                await _down(home)
    finally:
        await telegram.stop()
        await service.stop()


async def _down(home: Home) -> None:
    """This home's gateway is stopped, and no other: its launchd label carries the home's own name."""
    agent = f"gui/{os.getuid()}/{home.label}"
    rt._run(["launchctl", "bootout", agent])
    await wait_until(lambda: not gateway.parse_print(rt._run(["launchctl", "print", agent])).loaded, timeout=60)


async def _open(made: Stand, core: asyncio.Task[bool], probed: list[str | None], whys: list[str]) -> None:
    """Until the family's chat is open. The gate asks the model once; Core opens the chat to a family even when the
    account is at its limit, but an exam has nothing to ask then."""
    deadline = time.monotonic() + READY_SECONDS
    while "channel_opened" not in made.events() or "getUpdates" not in made.telegram.calls:
        if core.done():
            core.result()
            raise Stopped("Core stopped while it started")
        bad = [kind for kind in probed if kind not in ("ok", None)]
        if bad:
            # what the kind tells, then the end of OpenClaw's last words, which may be of an earlier probe
            why = [ACCOUNT[bad[-1]]] if bad[-1] in ACCOUNT else []
            why += [" ".join(said.split())[-400:] for said in whys[-1:]]
            raise Stopped(f"the model does not answer ({bad[-1]}): {'; '.join(why) or 'nobody said why'}")
        if time.monotonic() > deadline:
            with made.core() as conn:
                states = [json.loads(row[0]) for row in conn.execute(
                    "SELECT data FROM event_log WHERE kind = 'host_state' ORDER BY id")]  # fmt: skip
            raise Stopped(f"the gateway did not start: {states[-3:]}")
        await asyncio.sleep(0.2)
