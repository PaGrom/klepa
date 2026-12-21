"""Core process wiring."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import functools
import json
import logging
import os
import resource
import sqlite3
import time
from collections.abc import Awaitable, Callable, Collection, Coroutine, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from datetime import time as dt_time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp

from . import botapi, db, filing, periods, restore, retention, upgrade_job
from .aio import keep_running, sleep_or_stop, until_stopped
from .alerts import DOCUMENTS_GRACE_SECONDS, Alerts
from .beacon import Beacon
from .config import NO_HOST, Config, ConfigError, bot_id, read_service_token, read_token, set_model
from .documents import DocumentsFolder
from .events import EventLog, utc_now_iso
from .evidence import EvidenceStore
from .fact_moves import FactMoves
from .gatekeeper.attachments import Attachments
from .gatekeeper.drafts import Drafts
from .gatekeeper.outbox import Outbox, tell_failed_original
from .gatekeeper.receipts import ReceiptBatcher
from .gatekeeper.service import Gatekeeper
from .health import Health, check_documents
from .host import memoryassets, memorypart, reference, sessions, standins
from .host import runtime as rt
from .host.adapter import AdapterServer
from .host.agents import MAIN, Agents
from .host.answers import QuickAnswers
from .host.api import HostApi
from .host.channel import ChannelGate
from .host.cut import Cutter
from .host.egress import EgressProxy
from .host.files import FileTurns
from .host.gateway import LaunchdGateway
from .host.ingress import IngressWatch, read_update
from .host.instruction import instruction
from .host.intake import ChannelIntake
from .host.jobs import JobLauncher
from .host.ledger import Ledger
from .host.masks import Masks
from .host.messages import OwnMessages
from .host.outbox import HostOutbox, joined
from .host.peek import ServicePeek
from .host.peers import Peers, probe_peer
from .host.pictures import Pictures
from .host.queue import BURST_SECONDS, MODEL_PROBE_TEXT, PROBE_TEXT, HostQueue
from .host.reader import Reader, session_key
from .host.recent import Recent
from .host.replay import Replay
from .host.replies import ReplyChain
from .host.runtime import OPENCLAW_VERSION, Runtime, adapter_sha256
from .host.supervisor import Expectations, GatewayControl, GatewayState, GatewayUnknown, HostTiming, Supervisor
from .host.tools import ToolBox
from .host.turns import TurnRegistry
from .host.voice import ReminderVoice
from .journal import InboundJournal
from .keys import KeyFileError, ensure_host_token, ensure_private_dir, load_or_create_key
from .knowledge import Knowledge
from .notices import Notices
from .nudges import NUDGE_AT, Nudges
from .privacy import PrivacyJournal, PrivacyJournalError, mirror_pending
from .processing.jobs import KINDS, RECORDING_KINDS, Jobs, Worker
from .processing.jobs import remove as remove_folder
from .processing.readers import PAGES, Readers
from .processing.sandbox import sandbox_available, sandbox_for
from .recurrence import in_quiet_hours
from .reminders import Reminders
from .schedule import DailyJob, Scheduler
from .selfcheck import FullPath
from .servicebot import ServiceBot
from .silence import Silence
from .snapshot import SnapshotError, Snapshotter
from .telegram.client import BotApi
from .topics import CHAT, SERVICE, Topics
from .week import WEEK_AT, Week
from .workflow_buttons import WorkflowButtons
from .workflows import SUMMARY_AT, Runner, Workflows

SNAPSHOT_COPY_RETRY_SECONDS = 300.0
SNAPSHOT_TAKES = 3  # a day's snapshot that fails is taken at most this often
OPEN_FILES = 8192  # launchd gives an agent 256; sockets, the host's tunnels and SQLite need more
SNAPSHOT_FOLDER_TIMEOUT_SECONDS = 600.0  # copying a snapshot may take a while on a slow volume
Loop = Callable[[asyncio.Event], Awaitable[None]]
log = logging.getLogger("klepa_core")


class AlreadyRunning(Exception):
    """Another Core instance holds the lock on this data directory."""


def init_layout(cfg: Config) -> None:
    """Create the service data layout (0700), the signing key and core.db. Idempotent.

    The documents folder is not touched: it may live on a volume that is not mounted yet.
    """
    for directory in (cfg.data_dir, cfg.keys_dir, cfg.incoming_dir, cfg.journal_path.parent):
        ensure_private_dir(directory)
    (cfg.data_dir / ".metadata_never_index").touch(exist_ok=True)
    # sheets drawn for drafts until 2026-10-27, which nothing sends or reads now (stage 2c-1's deferred minor)
    remove_folder(cfg.data_dir / "drafts")
    load_or_create_key(cfg.signing_key_path)
    conn = db.connect(cfg.core_db_path)
    try:
        db.migrate(conn)
        db.seed(conn, cfg)
    finally:
        conn.close()


def raise_file_limit(wanted: int = OPEN_FILES) -> int:
    """Raise the soft limit on open files towards `wanted`; returns the limit in force."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = wanted if hard == resource.RLIM_INFINITY else min(wanted, hard)
    if soft < target:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
        except (ValueError, OSError) as exc:
            log.warning("cannot raise the open file limit: %s", type(exc).__name__)
    return resource.getrlimit(resource.RLIMIT_NOFILE)[0]


def acquire_lock(path: Path) -> int:
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise AlreadyRunning(str(path)) from None
    return fd


async def _sleep_unless(stop: asyncio.Event, seconds: float) -> None:
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=seconds)


def _stopped_unexpectedly(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT kind FROM event_log WHERE kind IN ('core_started', 'core_stopped') ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return row is not None and row["kind"] == "core_started"


def _service_token(cfg: Config, events: EventLog) -> str | None:
    """A broken service bot token turns the service bot off; it never keeps family intake down."""
    if cfg.service_token_file is None:
        return None
    try:
        return read_service_token(cfg)
    except ConfigError as exc:
        events.log("service_bot_off", {"reason": str(exc)})  # the message never carries the token
        log.warning("the service bot is off: %s", exc)
        return None


async def _sweep_snapshots(snapshots: Snapshotter, events: EventLog) -> None:
    """Clean up half-built snapshots of a crash (the data disk only). A failure here never keeps intake down."""
    try:
        await asyncio.to_thread(snapshots.sweep)
    except Exception as exc:
        events.log("snapshot_sweep_failed", {"error": type(exc).__name__})
        log.warning("the snapshot sweep failed: %s", type(exc).__name__)


FINAL_FLUSH_SECONDS = 10.0  # launchd kills Core 20 s after asking it to stop


async def _final_flush(
    outbox: Outbox, service_outbox: Outbox | None, events: EventLog, *, seconds: float = FINAL_FLUSH_SECONDS
) -> None:
    """The last sends before a clean stop, bounded so that core_stopped is logged before launchd's kill (stage 1b's
    deferred minor): a send cut off stays SENDING and is resolved at the next start."""
    try:
        async with asyncio.timeout(seconds):
            await outbox.send_due()
            if service_outbox is not None:
                await service_outbox.send_due()
    except TimeoutError:
        events.log("final_flush_cut")


class Backups:
    """The daily snapshot, and retries of its copy into the documents folder."""

    def __init__(
        self,
        snapshots: Snapshotter,
        documents: DocumentsFolder,
        alerts: Alerts,
        events: EventLog,
        *,
        privacy: Callable[[], int] | None = None,
    ) -> None:
        self.snapshots = snapshots
        self.privacy = privacy  # mirrors the privacy journal into the documents folder (stage 4c part 4A)
        self.documents = documents
        self.alerts = alerts
        self.events = events
        self._takes = 0  # of today's snapshot, while it fails
        self._failed = False

    async def daily(self, day: str) -> None:
        self._takes = 0
        await self._take()

    async def retry(self) -> None:
        """The scheduler marks a day before its job runs; a snapshot that failed with an error Core caught is taken
        again from the copier's loop, SNAPSHOT_TAKES times in all (stage 1b's deferred minor)."""
        if self._failed and self._takes < SNAPSHOT_TAKES:
            await self._take()

    async def _take(self) -> None:
        self._takes += 1
        try:
            await asyncio.to_thread(self.snapshots.take)
        except (SnapshotError, OSError, sqlite3.Error) as exc:
            self._failed = True
            self.alerts.raise_("snapshot_failed", error=type(exc).__name__)
            return
        self._failed = False
        await self.copy()
        try:
            await self.documents.call(self.snapshots.prune, timeout=SNAPSHOT_FOLDER_TIMEOUT_SECONDS)
        except OSError as exc:
            self.events.log("snapshot_prune_deferred", {"error": type(exc).__name__})

    async def copy(self) -> None:
        try:
            copied = await self.documents.call(self.snapshots.copy_pending, timeout=SNAPSHOT_FOLDER_TIMEOUT_SECONDS)
        except SnapshotError as exc:
            self.alerts.raise_("snapshot_failed", error=type(exc).__name__)
        except OSError as exc:
            self.alerts.documents_failed(type(exc).__name__, exc.errno)
        else:
            if copied:
                self.alerts.documents_ok()
        if self.privacy is not None:  # the final review's I1: on its own, so a failing snapshot copy never stops it
            await self._mirror(self.privacy)

    async def _mirror(self, mirror: Callable[[], int]) -> None:
        try:
            copied = await self.documents.call(mirror)
        except PrivacyJournalError as exc:  # the final review's I2: named as the privacy journal's own trouble
            self.alerts.raise_("privacy_mirror_failed", error=type(exc).__name__)
        except OSError as exc:
            self.alerts.documents_failed(type(exc).__name__, exc.errno)
        else:
            if copied:
                self.alerts.documents_ok()

    async def copy_forever(self, stop: asyncio.Event) -> None:
        """A copy that failed while the folder was unavailable is retried every few minutes."""
        while not stop.is_set():
            await until_stopped(stop, self.retry())
            await until_stopped(stop, self.copy())
            await sleep_or_stop(stop, SNAPSHOT_COPY_RETRY_SECONDS)


async def _check_documents_at_start(documents: DocumentsFolder, alerts: Alerts, stop: asyncio.Event) -> None:
    """Probe the documents folder at start, and again after the grace period if that failed: at login the
    volume that holds it may mount a little after Core starts."""
    while not stop.is_set():
        probe = await until_stopped(stop, check_documents(documents))
        if probe is None:
            return
        if probe.ok:
            alerts.documents_ok()
            return
        if alerts.documents_failed(probe.error or "OSError", probe.code):
            return
        await sleep_or_stop(stop, alerts.documents_grace)


async def _topics(cfg: Config, journal: InboundJournal, api: BotApi, alerts: Alerts, events: EventLog) -> Topics:
    """The family bot's tabs (docs/architecture.md: Topics): turned on once, then read. The map is always there, so
    a message in a tab Core does not know never reaches the model, even when Telegram has not answered yet; a start
    without an answer is tried again on its own (`keep_starting`) and on a later send."""
    names = {CHAT: cfg.locale.text("topic_chat")}
    tabbed = None
    if cfg.service_in_family:  # one-bot mode: the owner's System tab, and tabs only in the owner's chat (2026-12-17)
        names[SERVICE] = cfg.locale.text("topic_service")
        tabbed = {member.telegram_id for member in cfg.members if member.role == "owner"}
    topics = Topics(journal.conn, api, names, set(cfg.members_by_telegram_id()), events, tabbed=tabbed)

    def refused(_reason: str) -> None:
        alerts.raise_("topics_unavailable")

    topics.on_refused = refused
    await topics.ensure_started()
    api.topics = topics
    return topics


def _system_tab(cfg: Config, topics: Topics | None) -> Callable[[], int | None]:
    """The owner's System tab for the watchdog's brief, once it is made (one-bot mode)."""
    owner = next(member.telegram_id for member in cfg.members if member.role == "owner")
    return lambda: None if topics is None or not topics.enabled else topics.stored(owner, SERVICE)


FIRST_STATUS = "status:system-tab"
FIRST_STATUS_PATIENCE_SECONDS = 600.0  # the start gate's own limit: after it the line says what is wrong (and goes
# without a tab when the tabs never started: the intake alert tells a refused token)


def _first_status(
    bot: ServiceBot, topics: Topics | None = None, *, tick: float = 1.0, patience: float = FIRST_STATUS_PATIENCE_SECONDS
) -> Loop:
    """One-bot mode: a status line once for good (its key is fixed), so the owner's System tab is made at the first
    start and the owner has somewhere to write. It waits for the gateway to pass its start gate, or it would say
    "Needs attention" about a start that is going well (the final review's I1), and for the tabs to start, or it
    lands in the plain chat (family trial 2026-12-14)."""

    async def send(stop: asyncio.Event) -> None:
        if bot.queued(FIRST_STATUS):
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + patience
        while (bot.supervisor is not None and bot.supervisor.state is not GatewayState.RUNNING) or (
            topics is not None and not topics.started
        ):
            if stop.is_set() or loop.time() >= deadline:
                break
            await sleep_or_stop(stop, tick)
        if not stop.is_set():
            await bot.send_status(FIRST_STATUS)

    return send


async def _channel_intake(intake: ChannelIntake, gatekeeper: Gatekeeper, stop: asyncio.Event) -> None:
    """Channel mode's family intake around OpenClaw's dispatches: what a stop left 'new' first, then the service
    part's watch (review of 1b-3, I4)."""
    await intake.settle()
    await gatekeeper.serve_forever(stop)


def _bind_in_family(cfg: Config, conn: sqlite3.Connection) -> None:
    """One-bot mode: the owner's chat with the family bot is the service chat; no binding step is needed."""
    owner = next(member for member in cfg.members if member.role == "owner")
    conn.execute(  # an owner's id changed in the config moves the binding with it (#232 M5)
        "INSERT INTO service_binding(person_id, chat_id, bound_at) VALUES (?, ?, ?) "
        "ON CONFLICT(person_id) DO UPDATE SET chat_id = excluded.chat_id, bound_at = excluded.bound_at "
        "WHERE service_binding.chat_id != excluded.chat_id",
        (owner.person_id, owner.telegram_id, utc_now_iso()),
    )


def _service_loops(cfg: Config, bot: ServiceBot, service_outbox: Outbox) -> list[tuple[str, Loop]]:
    """The service bot polls its own bot; in one-bot mode the family poller hands it its updates instead."""
    loops: list[tuple[str, Loop]] = [("service_outbox", service_outbox.run), ("attention", bot.attention_forever)]
    if not cfg.service_in_family:
        loops.insert(0, ("service_bot", bot.poll_forever))
    return loops


async def _restore_hold(
    cfg: Config,
    conn: sqlite3.Connection,
    journal: InboundJournal,
    store: EvidenceStore,
    api: BotApi,
    outbox: Outbox,
    service_api: BotApi | None,
    service_outbox: Outbox | None,
    documents: DocumentsFolder,
    alerts: Alerts,
    events: EventLog,
    held: tuple[int, restore.Report],
    stop: asyncio.Event,
    *,
    copy_interval: float,
    retry_seconds: float,
) -> bool:
    """The HOLD of restore (spec 9.1 steps 1, 7, 8): updates are journalled and members hear a fixed answer; no host,
    no reminders, no processing. The owner gets the report with a button; pressing it ends the hold, and True asks
    for Core to start again into its usual run, which serves what was journalled meanwhile."""
    epoch, report = held
    events.log("restore_hold", {"epoch": epoch})
    left = asyncio.Event()

    def leave() -> None:
        conn.execute("UPDATE restore SET state = 'done' WHERE epoch = ?", (epoch,))
        events.log("restore_done", {"epoch": epoch})
        left.set()

    side_loops: list[tuple[str, Loop]] = [
        ("beacon", Beacon(cfg, conn, events, thread=_system_tab(cfg, api.topics)).run)
    ]
    if api.topics is not None:  # the report and its button go into the System tab once the tabs start (#251 I3)
        side_loops.append(("topics_start", api.topics.keep_starting))
    sent = False
    bot: ServiceBot | None = None
    if service_api is not None and service_outbox is not None:
        health = Health(cfg, conn, journal)
        bot = ServiceBot(
            cfg, service_api, conn, service_outbox, health, events, probe=functools.partial(check_documents, documents)
        )
        bot.on_restore_done = leave
        names = {member.person_id: member.name for member in cfg.members}
        sent = bot.send_restore_report(f"restore_report:{epoch}", restore.report_text(cfg.locale, report, names))
        side_loops += _service_loops(cfg, bot, service_outbox)
    if sent:
        conn.execute(
            "UPDATE restore SET reported_at = COALESCE(reported_at, ?) WHERE epoch = ?", (utc_now_iso(), epoch)
        )
    else:
        events.log("restore_report_unsent", {"epoch": epoch})
    await _quiet_channel(cfg, events)  # #279: before the hold's own poller takes the family bot's token
    batcher = ReceiptBatcher(outbox, journal, cfg.batch_window_seconds, cfg.locale, host=None)
    gatekeeper = Gatekeeper(
        cfg, api, journal, store, outbox, batcher, events,
        copy_interval=copy_interval, retry_seconds=retry_seconds, alerts=alerts,
    )  # fmt: skip
    gatekeeper.holding = restore.HoldReplies(cfg, outbox, events)
    gatekeeper.topics = api.topics
    if cfg.service_in_family and bot is not None:  # the owner's press of the report's button passes the hold
        gatekeeper.service = bot.handle
    inner = asyncio.Event()

    async def until_left() -> None:
        stopped, waiting = asyncio.create_task(stop.wait()), asyncio.create_task(left.wait())
        await asyncio.wait({stopped, waiting}, return_when=asyncio.FIRST_COMPLETED)
        stopped.cancel()
        waiting.cancel()
        inner.set()

    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(until_left())
        tasks.create_task(gatekeeper.poll_forever(inner))
        tasks.create_task(outbox.run(inner))
        for name, loop in side_loops:
            tasks.create_task(keep_running(name, loop, inner, events))
    await _final_flush(outbox, service_outbox, events)
    events.log("core_stopped")
    return left.is_set()


def _openclaw_db(cfg: Config) -> Path:
    """OpenClaw's state database, where it admits each raw Telegram update (#381, #353, #364)."""
    return reference.layout_of(cfg).state_dir / "state" / "openclaw.sqlite"


def _raw_updates(cfg: Config) -> Callable[[int], Coroutine[Any, Any, dict[str, Any] | None]]:
    """The raw message of an update OpenClaw still keeps, read off the loop."""
    db_path = _openclaw_db(cfg)

    async def updates(update_id: int) -> dict[str, Any] | None:
        return await asyncio.to_thread(read_update, db_path, update_id)

    return updates


def _ingress_watch(
    cfg: Config, host: HostParts | None, api: BotApi, outbox: Outbox, events: EventLog
) -> IngressWatch | None:
    """Channel mode with an own Bot API server (#381): a member's big file is told at once while OpenClaw downloads
    it."""
    if host is None or host.adapter is None or not host.adapter.channel or api.local_dir is None:
        return None
    db_path = _openclaw_db(cfg)
    members = [member.telegram_id for member in cfg.members]
    return IngressWatch(db_path, members, outbox, lambda: cfg.locale.text("big_file_downloading"), events)


def _service_peek(
    cfg: Config, host: HostParts | None, api: BotApi, journal: InboundJournal, events: EventLog
) -> ServicePeek | None:
    """One-bot channel mode (#322): Core peeks at the owner's System tab while OpenClaw's channel is closed."""
    if not cfg.service_in_family or host is None or host.adapter is None or host.adapter.intake is None:
        return None
    gate = host.supervisor.channel
    if not isinstance(gate, ChannelGate):
        return None
    owner = next(member.telegram_id for member in cfg.members if member.role == "owner")
    return ServicePeek(gate, api, host.adapter.intake, owner, journal.conn, events)


async def _quiet_channel(cfg: Config, events: EventLog | None) -> None:
    """#279: in channel mode a gateway that outlived Core may hold the family bot's token, and a poller of Core's
    beside it would share the token (Telegram answers 409). Its token file goes, and Core's own gateway is stopped;
    the usual run after the hold starts it again, as at every start, and forgets people's sessions first."""
    if cfg.host is None or cfg.host.mode != "channel":
        return
    cfg.channel_token_path.unlink(missing_ok=True)
    try:
        _, control = _gateway(cfg, load_or_create_key(cfg.adapter_key_path))
    except Exception as exc:  # no gateway of Core's to stop; the hold must start all the same (review, I2)
        if events is not None:
            events.log("restore_gateway_unknown", {"error": type(exc).__name__})
        return
    if control is None:  # a gateway somebody else runs: the token file was its only way to the token
        return
    await control.stop()
    try:  # launchd's stop gives up quietly: the hold's poller may meet 409s, so say why
        stopped = await control.process() is None
    except GatewayUnknown:
        stopped = False
    if events is not None:
        events.log("restore_gateway_stopped" if stopped else "restore_gateway_stop_unconfirmed", None)


@dataclass
class HostParts:
    queue: HostQueue
    supervisor: Supervisor
    tools: ToolBox
    loops: list[tuple[str, Loop]]
    adapter: AdapterServer | None = None
    reader: Reader | None = None  # background readings by the model (stage 2c-2), with pictures
    outbox: HostOutbox | None = None  # the host's sends: Core's line about a reminder joins its answer (stage 4a)


def _host(
    cfg: Config,
    conn: sqlite3.Connection,
    journal: InboundJournal,
    api: BotApi,
    outbox: Outbox,
    alerts: Alerts,
    events: EventLog,
    token: str,
    timing: HostTiming | None,
    readable: Callable[[], frozenset[str]],
) -> HostParts | None:
    """The host behind the gatekeeper (docs/architecture.md: Host interface). None when no host is set up.
    `readable`: the kinds of original Core reads now, for the tools to tell a text that waits."""
    if cfg.host is None:
        return None
    if cfg.host.mode == "channel" and botapi.mode(conn) != "local":  # review of 1b-1, I3
        raise ConfigError(
            "host.mode = 'channel': the family bot is on the cloud; move it onto the own server with klepa botapi use"
        )
    if cfg.host.mode != "channel":
        cfg.channel_token_path.unlink(missing_ok=True)  # left by an earlier channel mode: nobody else removes it
    host_token = ensure_host_token(cfg.host_token_path, bot_id(token))
    key = load_or_create_key(cfg.adapter_key_path)
    members = cfg.members_by_telegram_id()
    probe = probe_peer(key)
    peers = Peers(key, members, probe, reference.reader_spaces(cfg))  # each space's reader too (stage 2c-2)
    queue = HostQueue(conn, journal, members, peers, readable=readable, burst_seconds=BURST_SECONDS)
    indexes: dict[str, int] | None = None
    agents = Agents()
    if cfg.host.mode == "channel":  # #494: each member's agent, by the index their stand-in keeps for good
        host_layout = reference.layout_of(cfg)
        indexes = standins.assign(
            conn, cfg.members, taken=standins.taken_on_disk(host_layout.state_dir, host_layout.host_dir)
        )
        agents = Agents.of_members(cfg.members, indexes)
    turns = TurnRegistry(conn, queue, channel=cfg.host.mode == "channel", topics=journal.conn, agents=agents)
    hold_text = cfg.locale.text("hold")
    expect, control = _gateway(cfg, key, indexes=indexes)
    _memory_search(cfg, alerts)
    supervisor = Supervisor(
        conn,
        queue,
        events,
        alerts=alerts,
        expect=expect,
        control=control,
        timing=timing,
        on_hold=functools.partial(queue.send_hold_replies, outbox, hold_text),
        channel=_channel(cfg, events),
    )
    if cfg.host.mode == "channel":  # the gate's probes through the agent RPC: OpenClaw no longer polls the fake API
        supervisor.agent_probe, supervisor.forget_session = _agent_probes(cfg)
        # #494: the model probe on a member's agent, whose sign-in is inherited from main (spec 5.1)
        supervisor.model_probe_agent = next(iter(agents.by_chat.values()), MAIN)
    host_outbox = HostOutbox(
        conn, api, supervisor, queue, turns, outbox, events, cfg.locale, timing=timing, alerts=alerts
    )
    host_api = HostApi(host_token, cfg.host.api_port, queue, supervisor, host_outbox, api, events, alerts=alerts)
    persons = {member.telegram_id: member.person_id for member in cfg.members}
    names = {member.person_id: member.name for member in cfg.members}
    tools = ToolBox(conn, key, persons, names, outbox, cfg.incoming_dir, readable=readable)
    tools.readers = peers.reader_peers()
    tools.model = cfg.host.model or "model"  # named in what the model reads (extractor "model <id>")
    tools.blocked = supervisor.turns_blocked
    knowledge = Knowledge(conn, events, zone=ZoneInfo(cfg.timezone))  # Klepa's memory (stage 3a)
    knowledge.journal = PrivacyJournal(conn, key)  # a person's hides are journalled (stage 4c part 4A)
    tools.knowledge, tools.messages, queue.knowledge = knowledge, OwnMessages(conn, journal), knowledge
    queue.replies = ReplyChain(conn, journal, cfg.members_by_telegram_id())  # a reply's chain (the owner, 2026-12-02)
    # send_original answers once Core has queued the file: a send that then fails is told to the person.
    outbox.on_failed = functools.partial(tell_failed_original, outbox, cfg.locale.text("original_failed"))
    adapter = AdapterServer(
        cfg.host.socket_path,
        key,
        supervisor,
        turns,
        queue,
        events,
        cfg.locale,
        instruction(cfg.locale.code, channel=cfg.host.mode == "channel"),
        tools,
        alerts=alerts,
    )
    adapter.knowledge = knowledge  # each person's habits after Core's instruction (stage 3a)
    adapter.channel = cfg.host.mode == "channel"  # its intake comes with the gatekeeper
    if adapter.channel:  # 1b-6: Core's own lines reach a person past OpenClaw, so its turns are told of them
        adapter.recent = Recent(conn, ZoneInfo(cfg.timezone))
        layout = reference.layout_of(cfg)  # #494 part C: each member's own memory after Core's instruction
        adapter.memory_part = lambda agent: memorypart.memory_part(reference.agent_workspace(layout, agent))
    gatekeeper = [("127.0.0.1", cfg.host.api_port)]
    egress = EgressProxy(cfg.host.proxy_port, cfg.host.egress_allow, gatekeeper, events, alerts=alerts)
    loops: list[tuple[str, Loop]] = [
        ("host_api", host_api.serve_forever),
        ("adapter", adapter.serve_forever),
        ("egress", egress.serve_forever),
        ("supervisor", supervisor.run),
        ("host_outbox", host_outbox.run),
    ]
    return HostParts(queue, supervisor, tools, loops, adapter, outbox=host_outbox)


ZONE_CHECK_SECONDS = 300.0


async def watch_zone(
    zone: str, now: Callable[[], str], stop: asyncio.Event, *, every: float = ZONE_CHECK_SECONDS
) -> bool:
    """The gateway has the family's offset (reference.placeless_zone), fixed when Core started it. When the offset
    changes, at the start or end of summer time, Core stops cleanly so that launchd starts it again, and the gateway
    with the new offset. True when it asked for that."""
    while not stop.is_set():
        await sleep_or_stop(stop, every)
        if not stop.is_set() and now() != zone:
            stop.set()
            return True
    return False


class ModelPick:
    """The owner's press on one of the account's models (2026-12-08): written into the config as host.model, and Core
    stops to be started again with it. A pick the config would refuse changes nothing and Core runs on."""

    def __init__(self, cfg: Config, stop: asyncio.Event) -> None:
        self.cfg, self.stop, self.picked = cfg, stop, False

    def __call__(self, model: str) -> None:
        if self.cfg.source is None:
            raise ConfigError("the config's file is unknown")
        set_model(self.cfg.source, model)
        self.picked = True
        self.stop.set()


def _start_upgrade(cfg: Config) -> Callable[[str], None]:
    """The owner's press on a new release: the upgrade runs as a launchd job of its own, since it restarts Core."""

    def start(version: str) -> None:
        if cfg.source is None:
            raise ConfigError("the config's file is unknown")
        upgrade_job.start(cfg, cfg.source, version)

    return start


def _offer_models_when_gone(
    cfg: Config, supervisor: Supervisor, bot: ServiceBot, pick: ModelPick, events: EventLog
) -> None:
    """A model the account no longer has: the service bot offers the account's models, off the event loop."""
    from .host.install import available_models, model_offered  # install imports this module

    assert cfg.host is not None
    current = cfg.host.model or ""
    offers: set[asyncio.Task[None]] = set()

    async def offer() -> None:
        try:
            await bot.offer_models(current)
        except Exception as exc:  # an offer that failed is offered again at the next failure
            events.log("model_offer_failed", {"error": type(exc).__name__})

    def gone() -> None:
        task = asyncio.get_running_loop().create_task(offer())
        offers.add(task)
        task.add_done_callback(offers.discard)

    bot.models = functools.partial(available_models, cfg)
    bot.on_model_chosen = pick
    supervisor.on_model_gone = gone
    supervisor.model_offered = functools.partial(model_offered, cfg)


def _channel(cfg: Config, events: EventLog) -> ChannelGate | None:
    """Channel mode (v3 phase 1b): the gate on the family bot's token, which only Core gives OpenClaw."""
    assert cfg.host is not None
    if cfg.host.mode != "channel":
        return None
    runtime, layout = Runtime(cfg.host.runtime_dir), reference.layout_of(cfg)

    async def rpc(method: str, params: dict[str, object]) -> dict[str, object]:
        args = ("gateway", "call", method, "--params", json.dumps(params))
        return await asyncio.to_thread(rt.openclaw_json, runtime, layout, *args, timeout=30)

    return ChannelGate(cfg.token_file, cfg.channel_token_path, rpc, events)


def _agent_rpc(cfg: Config) -> Callable[[dict[str, object]], Awaitable[dict[str, object]]]:
    """The gateway's agent RPC, off the event loop (a call starts Node): Core's replays (1b-2b) and background jobs
    (1b-4). The words go through the call's stdin, never a command line `ps` shows to every local user of the Mac
    (#310, #337). Its error may name them, so callers log only the error's kind."""
    assert cfg.host is not None
    runtime, layout = Runtime(cfg.host.runtime_dir), reference.layout_of(cfg)

    async def rpc(params: dict[str, object]) -> dict[str, object]:
        return await asyncio.to_thread(rt.gateway_call, runtime, layout, "agent", params, timeout_ms=30000, timeout=45)

    return rpc


def _job_reset(cfg: Config) -> Callable[[int], Awaitable[bool]]:
    """Channel mode (1b-4): before a reader peer's next unit, every background job's session is deleted with its
    transcript. Only one unit runs at a time, so each is over."""
    assert cfg.host is not None
    runtime, layout = Runtime(cfg.host.runtime_dir), reference.layout_of(cfg)

    async def reset(peer: int) -> bool:
        return await asyncio.to_thread(sessions.delete_jobs, runtime, layout)

    return reset


def _spool_held(
    cfg: Config, outbox: Outbox, alerts: Alerts, chat: int | None, message_id: int | None, thread: int | None
) -> None:
    """A spooled message Core could not take (#371): the plugin promised its person an answer, so they are asked to
    send it again in its topic, as a lost message is (the same key: never both notes); the owner hears that one was
    put aside, and where. An entry with a name not of the plugin's names nobody to tell but the owner."""
    if chat is not None and message_id is not None:
        outbox.enqueue_text(
            f"lost:{chat}:{message_id}",
            chat,
            cfg.locale.text("message_lost"),
            reply_to=message_id,
            thread=thread,
        )
    alerts.raise_("spool_held", folder=str(cfg.spool_dir))


def _replay(
    cfg: Config, conn: sqlite3.Connection, host: HostParts, journal: InboundJournal, events: EventLog
) -> Replay:
    """Channel mode (v3 phase 1b-2b): Core's replay of what OpenClaw lost, through the gateway's agent RPC, and the
    adapter's spool folder, which only Core and the gateway (one user) read."""
    assert cfg.host is not None
    assert host.adapter is not None
    cfg.spool_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    cfg.spool_dir.chmod(0o700)
    supervisor, adapter = host.supervisor, host.adapter
    rpc = _agent_rpc(cfg)

    def ready() -> bool:  # and not while a restore's forget waits (1b-7a, F5)
        gate = supervisor.channel
        open_ = supervisor.state is GatewayState.RUNNING and gate is not None and gate.is_open
        return open_ and not host.queue.held()

    return Replay(
        conn, adapter.intake, adapter.turns, journal, rpc, events, ready, lambda: adapter.boots.boot_id,
        spool_dir=cfg.spool_dir,
    )  # fmt: skip


def _filing_wiring(cfg: Config, conn: sqlite3.Connection, scheduler: Scheduler, reader: Reader) -> None:
    """Bills PR 2a: silent filings wait out quiet hours; the documents Klepa holds are caught up at start and daily at
    10:00, from the current month on."""
    zone = ZoneInfo(cfg.timezone)
    reader.quiet = lambda: in_quiet_hours(datetime.now(zone), cfg.quiet_hours, zone)

    async def catch_up(day: str) -> None:
        if filing.catch_up(conn, date.fromisoformat(day), time.time()):
            reader.wake.set()

    filing.catch_up(conn, datetime.now(zone).date(), time.time())
    scheduler.jobs.append(DailyJob("catchup", filing.CATCHUP_AT, catch_up))


def _voice(
    cfg: Config, conn: sqlite3.Connection, host: HostParts, reminders: Reminders, events: EventLog
) -> ReminderVoice:
    """Channel mode (2026-12-18): each reminder message in the model's words, written by a turn as it fires, beside the
    reader's units; while the gate is shut or Core holds the host, the template goes at once."""
    assert cfg.host is not None
    assert host.adapter is not None
    supervisor, adapter = host.supervisor, host.adapter
    runtime, layout = Runtime(cfg.host.runtime_dir), reference.layout_of(cfg)

    def ready() -> bool:
        gate = supervisor.channel
        open_ = supervisor.state is GatewayState.RUNNING and gate is not None and gate.is_open
        return open_ and not host.queue.held()

    async def delete(key: str) -> bool:
        return await asyncio.to_thread(sessions.delete_one, runtime, layout, key)

    key = adapter.turns.say_key  # #494: on the recipient's agent
    launch = JobLauncher(adapter.turns, host.queue, _agent_rpc(cfg), lambda: adapter.boots.boot_id, events, key=key)
    voice = ReminderVoice(conn, host.queue, reminders, launch, delete, ready, events, key=key)
    reminders.words, reminders.words_wake = True, voice.wake.set
    host.queue.reminder_text, adapter.voice = reminders.words_text, voice
    return voice


def _file_turns(
    cfg: Config, conn: sqlite3.Connection, host: HostParts, journal: InboundJournal, events: EventLog
) -> FileTurns:
    """Channel mode (v3 phase 1b-5): Core starts the turn of a member's files once they are read, through the gateway's
    agent RPC, as its replay does."""
    assert host.adapter is not None
    supervisor, adapter = host.supervisor, host.adapter

    def ready() -> bool:
        gate = supervisor.channel
        return supervisor.state is GatewayState.RUNNING and gate is not None and gate.is_open

    return FileTurns(
        conn, host.queue, adapter.turns, journal, _agent_rpc(cfg), events, ready, lambda: adapter.boots.boot_id,
        holding=lambda: supervisor.paused,
    )  # fmt: skip


def _ledger_parts(
    cfg: Config, host: HostParts | None
) -> tuple[Callable[[], str | None], Callable[[str], Awaitable[bool]] | None]:
    """Channel mode: the gateway's boot now, and the reset of a session whose cut turn OpenClaw gave up (1b-2b)."""
    if cfg.host is None or host is None or host.adapter is None:
        return (lambda: None), None
    runtime, layout, adapter = Runtime(cfg.host.runtime_dir), reference.layout_of(cfg), host.adapter

    async def reset(key: str) -> bool:
        return await asyncio.to_thread(sessions.reset, runtime, layout, key)

    return (lambda: adapter.boots.boot_id), reset


def _each(*calls: Callable[[int, int, int], object]) -> Callable[[int, int, int], None]:
    """Channel mode: what goes once OpenClaw sent the model's answer to a person's message, in order: the quick answers'
    buttons on it (1b-8), then Core's lines and cards for that message alone under it (#541)."""

    def sent(chat_id: int, reply_to: int, sent_message_id: int) -> None:
        for call in calls:  # one that fails holds no other: what it kept goes by its own loop's fallback
            try:
                call(chat_id, reply_to, sent_message_id)
            except Exception:
                log.exception("a sent answer's follow-up failed")

    return sent


def _agent_probes(
    cfg: Config,
) -> tuple[Callable[[str, float], Awaitable[dict[str, object]]], Callable[[str], Awaitable[bool]]]:
    """Channel mode: one run of the gate's probe on its own session (deliver: false), and the session's forget."""
    assert cfg.host is not None
    runtime, layout = Runtime(cfg.host.runtime_dir), reference.layout_of(cfg)

    async def probe(key: str, budget: float) -> dict[str, object]:
        text = MODEL_PROBE_TEXT if ":klepa-modelprobe:" in key else PROBE_TEXT
        params = {"message": text, "sessionKey": key, "deliver": False, "idempotencyKey": key.rsplit(":", 1)[-1]}
        timeout_ms = str(int(budget * 1000))
        args = ("gateway", "call", "agent", "--params", json.dumps(params), "--expect-final", "--timeout", timeout_ms)
        return await asyncio.to_thread(rt.openclaw_json, runtime, layout, *args, timeout=budget + 15)

    async def forget(key: str) -> bool:  # deleted, not reset: a reset would make the probe's session again
        return await asyncio.to_thread(sessions.delete_one, runtime, layout, key)

    return probe, forget


def _memory_search(cfg: Config, alerts: Any) -> bool:
    """#494 part C (spec 5.4): False, and the owner told, when Core's own channel-mode gateway lacks the local search's
    files: a member's memory search is then keyword-only. The alert's period keeps restarts from repeating it."""
    assert cfg.host is not None
    if cfg.host.mode != "channel" or cfg.host.gateway != "launchd":
        return True
    if memoryassets.ready(cfg.host.runtime_dir) is not None:
        return True
    alerts.raise_("memory_search_degraded", command=cfg.locale.command, config=str(cfg.locale.config_path))
    return False


def _gateway(
    cfg: Config, key: bytes, *, indexes: Mapping[str, int] | None = None
) -> tuple[Expectations | None, GatewayControl | None]:
    """Core's own gateway under launchd, held to the reference table (spec 4.6, 7.1); or one somebody else runs,
    which only the heartbeat and the live probe gate. `indexes`: the members' stand-in indexes Core just stored, for
    their agents (#494); else the ones stored before, read without writing."""
    assert cfg.host is not None
    if cfg.host.gateway != "launchd":
        return None, None
    if cfg.host.model is None:
        raise ConfigError("host.model is not chosen: pick one the account offers with klepa setup --from model")
    layout = reference.layout_of(cfg)
    if indexes is None:
        indexes = standins.stored(cfg.core_db_path)
    table = reference.table(reference.settings_of(cfg, key, indexes=indexes), layout)
    channel_token = cfg.channel_token_path if cfg.host.mode == "channel" else None
    control = LaunchdGateway(
        Runtime(cfg.host.runtime_dir), layout, table, cfg.host.gateway_port, channel_token=channel_token,
        command=cfg.locale.command, config=cfg.locale.config_path,
    )  # fmt: skip
    return reference.expectations(table, adapter_sha256(), OPENCLAW_VERSION), control


@dataclass(frozen=True)
class ProcessingParts:
    jobs: Jobs
    workers: tuple[Worker, ...]  # none: nothing is read now, and the jobs wait
    loops: list[tuple[str, Loop]]
    readers: Readers | None = None  # in the sandbox: they and Core's renderer of pages

    def readable(self) -> frozenset[str]:
        """The kinds of original read now; the tools tell that the others' texts wait (finding I8)."""
        return frozenset().union(*(worker.kinds for worker in self.workers))

    def stop_reading(self, job_ids: Collection[int]) -> None:
        """Jobs the person cancelled: whichever worker reads one kills its reader."""
        for worker in self.workers:
            worker.stop_reading(job_ids)


def _processing(cfg: Config, conn: sqlite3.Connection, alerts: Alerts, events: EventLog) -> ProcessingParts | None:
    """Attachments read in a sandbox (spec 6.1 item 4). None without [processing]: then nothing is read.

    What cannot be read now waits in the queue: the owner is told what is missing, and after a start that has it,
    the waiting originals are read. So it is with a sandbox that would open a hidden folder to the readers and with a
    jobs folder that cannot be made ready (findings I3, I4): Core still starts and receives."""
    if cfg.processing is None:
        return None
    jobs = Jobs(conn, events)
    jobs.pictures_dir = cfg.data_dir / "pictures"  # stage 2c-2: photos drawn once for the model
    jobs.recover()
    jobs.backfill()
    if not sandbox_available():
        alerts.raise_("processing_unavailable", missing="sandbox-exec")
        return ProcessingParts(jobs, (), [])
    try:
        sandbox = sandbox_for(cfg.processing, (cfg.data_dir, cfg.documents_dir))
    except ValueError as exc:
        alerts.raise_("processing_unavailable", missing=str(exc))
        return ProcessingParts(jobs, (), [])
    readers = Readers(cfg.processing, sandbox)
    lacking = readers.unavailable()
    if lacking:
        missing = "; ".join(f"{kind}: {', '.join(names)}" for kind, names in sorted(lacking.items()))
        alerts.raise_("processing_unavailable", missing=missing)

    def gone(kind: str, program: str) -> None:  # since the start: Homebrew replaced it (finding M8)
        alerts.raise_("processing_unavailable", missing=f"{kind}: {program}")

    # Two workers, one for recordings and one for the rest (the owner's choice, review 1's I3): a voice note never
    # waits behind a scan another person sent; each reads its own kinds in the order they came.
    readable = KINDS - set(lacking)
    workers = tuple(
        Worker(conn, jobs, readers, cfg.incoming_dir, cfg.jobs_dir, events, kinds=readable & part, on_missing=gone)
        for part in (RECORDING_KINDS, KINDS - RECORDING_KINDS)
    )
    try:
        workers[0].sweep()  # one jobs folder for both
    except OSError as exc:
        alerts.raise_("processing_unavailable", missing=f"the jobs folder: {type(exc).__name__}")
        return ProcessingParts(jobs, (), [])
    loops: list[tuple[str, Loop]] = [("recordings", workers[0].run), ("documents", workers[1].run)]
    return ProcessingParts(jobs, workers, loops, readers)


def _session_reset(cfg: Config) -> Callable[[int], Awaitable[bool]]:
    """Forget a reader peer's session in Core's own gateway after each reading: deleted with its transcript, the
    archive removed, then reset (#93, proven live): off the event loop, as a CLI call starts Node."""
    forget = _forget(cfg)

    async def reset(peer: int) -> bool:
        return await forget(session_key(peer))

    return reset


def _forget_chat(cfg: Config) -> Callable[[str], Awaitable[bool]]:
    """Channel mode (1b-7a): forget a person's chat, its topics' sessions too."""
    assert cfg.host is not None
    runtime, layout = Runtime(cfg.host.runtime_dir), reference.layout_of(cfg)

    async def forget(key: str) -> bool:
        return await asyncio.to_thread(sessions.forget_chat, runtime, layout, key)

    return forget


def _channel_mode(cfg: Config) -> bool:
    return cfg.host is not None and getattr(cfg.host, "mode", "fake_api") == "channel"


def _forget_people(cfg: Config) -> Callable[[str], Awaitable[bool]]:
    """What forgets a person's sessions: in channel mode their chat's, by its id (1b-7a, F5)."""
    return _forget_chat(cfg) if _channel_mode(cfg) else _forget(cfg)


def _forget(cfg: Config) -> Callable[[str], Awaitable[bool]]:
    assert cfg.host is not None
    runtime, layout = Runtime(cfg.host.runtime_dir), reference.layout_of(cfg)

    async def forget(key: str) -> bool:
        return await asyncio.to_thread(sessions.forget, runtime, layout, key)

    return forget


def _drafts(
    conn: sqlite3.Connection,
    host: HostParts | None,
    processing: ProcessingParts | None,
    outbox: Outbox,
    store: EvidenceStore,
    cfg: Config,
    events: EventLog,
    alerts: Alerts | None = None,
) -> Drafts | None:
    """With a host and the sandbox: drafts of documents from photos (spec 6.1 item 4). A batch then waits until it
    was looked at for one, and the model's make_pdf changes them."""
    if host is None or processing is None or processing.readers is None:
        return None
    if PAGES in processing.readers.unavailable():  # no Pillow: the owner's alert named it, and no draft is made
        return None
    # Stage 2c-2: pages shown to the model as pictures, drawn in the readers' sandbox; with Core's own gateway, the
    # background reader, whose sessions Core resets after every reading
    host.tools.pictures = Pictures(
        conn,
        processing.readers,
        cfg.incoming_dir,
        cfg.jobs_dir,
        album_quiet=cfg.album_quiet_seconds,
        pictures_dir=cfg.data_dir / "pictures",
    )
    if cfg.host is not None and cfg.host.gateway == "launchd":
        channel = cfg.host.mode == "channel"
        host.reader = Reader(
            conn,
            host.queue,
            host.supervisor,
            _job_reset(cfg) if channel else _session_reset(cfg),
            events,
            alerts=alerts,
            album_quiet=cfg.album_quiet_seconds,
            archive_per_hour=cfg.archive_per_hour,  # #419
        )
        host.reader.knowledge = host.tools.knowledge  # stage 3b: a new text version retires older extracted facts
        if host.adapter is not None:
            host.adapter.reader = host.reader
            if channel:  # no fake chat serves a unit: Core starts each as a job of the agent RPC (v3 phase 1b-4)
                adapter = host.adapter
                host.reader.launch = JobLauncher(
                    adapter.turns, host.queue, _agent_rpc(cfg), lambda: adapter.boots.boot_id, events
                )
    drafts = Drafts(
        conn,
        host.queue,
        outbox,
        store,
        processing.readers,
        cfg.locale,
        events,
        jobs_dir=cfg.jobs_dir,
        album_quiet_seconds=cfg.album_quiet_seconds,
        channel=_channel_mode(cfg),
    )
    host.queue.drafts = True
    host.tools.drafts = drafts
    host.tools.cutter = Cutter(conn, store, host.tools.pictures)  # #126: pages of a long PDF, as a PDF of their own
    return drafts


def _attachments(
    conn: sqlite3.Connection,
    host: HostParts | None,
    processing: ProcessingParts | None,
    outbox: Outbox,
    api: BotApi,
    cfg: Config,
    events: EventLog,
    drafts: Drafts | None = None,
) -> Attachments | None:
    """With a host: Core's interim answer while a file is read, and the person's cancel (spec 6.1 items 4-6)."""
    if host is None:
        return None
    workers = () if processing is None else processing.workers
    attachments = Attachments(
        conn,
        host.queue,
        outbox,
        api,
        cfg.locale,
        events,
        jobs=None if processing is None else processing.jobs,
        stop_reading=None if processing is None or not workers else processing.stop_reading,
        background=host.reader is not None,
    )
    queue = host.queue

    def ended() -> None:  # a job ended: its batch may make a draft, go to the host, have its interim answer edited
        queue.wake()
        attachments.wake.set()
        if drafts is not None:
            drafts.wake.set()

    for worker in workers:
        worker.on_end = ended
    return attachments


def _member_blocked(cfg: Config, alerts: Alerts, person_id: str) -> None:
    """A member blocked the family bot: the owner hears it from the service bot (fenced delivery closed)."""
    names = {m.person_id: m.name for m in cfg.members}
    alerts.raise_("member_blocked", person=names.get(person_id, person_id))


def _member_sessions(cfg: Config, host: HostParts) -> dict[str, tuple[int, str]]:
    """Each member's Telegram id and the session key of their chat in Core's own gateway: in channel mode OpenClaw keys
    it by the chat's id (1b-7a, F5), in fake_api mode by the member's stand-in."""
    if _channel_mode(cfg):  # on each member's own agent (#494)
        agents = host.adapter.turns.agents if host.adapter is not None else Agents()
        return {m.person_id: (m.telegram_id, agents.person_key(m.telegram_id)) for m in cfg.members}
    members = {}
    for member in cfg.members:
        peer = host.queue.peers.host_id(member.telegram_id)
        if peer is not None:
            members[member.person_id] = (member.telegram_id, session_key(peer))
    return members


def _restore_forget(
    cfg: Config, host: HostParts, conn: sqlite3.Connection, events: EventLog
) -> sessions.RestoreForget | None:
    """After a restore, Core's own gateway forgets people's sessions before any of their messages is served; a
    gateway somebody else runs keeps them (Core cannot reach its sessions)."""
    if cfg.host is None or cfg.host.gateway != "launchd":
        return None
    forget = sessions.RestoreForget(
        conn, _member_sessions(cfg, host), _forget_people(cfg), events, ready=host.supervisor.may_release
    )
    host.queue.held = forget.pending
    return forget


def _main_prune(cfg: Config, host: HostParts, conn: sqlite3.Connection, events: EventLog) -> sessions.MainPrune | None:
    """#494: once members have agents of their own, people's sessions left on Core's own gateway's main go, once."""
    if cfg.host is None or cfg.host.gateway != "launchd" or cfg.host.mode != "channel" or host.adapter is None:
        return None
    if not host.adapter.turns.agents.by_chat:
        return None
    runtime, layout = Runtime(cfg.host.runtime_dir), reference.layout_of(cfg)

    async def prune() -> bool:
        return await asyncio.to_thread(sessions.prune_person_sessions, runtime, layout)

    return sessions.MainPrune(conn, prune, events, ready=host.supervisor.may_release)


RETENTION_AT = dt_time(4, 45)  # local: after the snapshot (03:30) and the sessions' pruning (04:15)


async def _voice_retention(cfg: Config, store: EvidenceStore, alerts: Alerts, day: str) -> None:
    """#392: the day's removal of voice notes' audio past `[retention] voice_days`."""
    events = store.events
    removed = await retention.remove_expired(
        store.conn, incoming_dir=store.incoming_dir, documents=store.documents, key=store.key,
        voice_days=cfg.retention.voice_days, events=events, now=time.time(),
        alert=lambda **fields: alerts.raise_("voice_no_transcript", **fields),
    )  # fmt: skip
    if removed.count or removed.skipped or removed.alerted:
        events.log("voice_retention", {"day": day, "removed": removed.count, "skipped": removed.skipped,
                                       "alerted": removed.alerted})  # fmt: skip


def _gate_of(host: HostParts | None) -> Callable[[], str | None]:
    """The gateway's gate for the watchdog's brief: what an upgrade waits for. None without a host."""
    if host is None:
        return lambda: None
    supervisor = host.supervisor
    return lambda: supervisor.state.value


def _daily_jobs(
    cfg: Config,
    backups: Backups,
    service_bot: ServiceBot | None,
    host: HostParts | None = None,
    conn: sqlite3.Connection | None = None,
    *,
    full_path: FullPath | None = None,
) -> list[DailyJob]:
    jobs: list[DailyJob] = []
    if cfg.snapshot_at is not None:
        jobs.append(DailyJob("snapshot", cfg.snapshot_at, backups.daily))
    if cfg.daily_line_at is not None and service_bot is not None:
        jobs.append(DailyJob("daily_line", cfg.daily_line_at, service_bot.send_daily_line))
    if cfg.release_check_at is not None and service_bot is not None:
        jobs.append(DailyJob("release_check", cfg.release_check_at, service_bot.check_releases))
    own = cfg.host is not None and cfg.host.gateway == "launchd"  # Core's own gateway (#93), with or without a reader
    if own and host is not None and conn is not None:
        pruner = sessions.SessionPruner(
            conn, _member_sessions(cfg, host), _forget_people(cfg), cfg.timezone, EventLog(conn),
            ready=host.supervisor.may_release,
        )  # fmt: skip
        jobs.append(DailyJob("forget_sessions", sessions.PRUNE_AT, pruner.run))
    # stage 4c: a test file through the live queue, reader and search, then deleted. Last: a catch-up run waits for
    # it, and it may wait on a busy queue (the final review's I1)
    if full_path is not None and cfg.full_path_at is not None:
        jobs.append(DailyJob("full_path", cfg.full_path_at, full_path.run))
    return jobs


async def run_service(
    cfg: Config,
    stop: asyncio.Event | None = None,
    *,
    copy_interval: float = 5.0,
    retry_seconds: float = 30.0,
    documents_grace: float = DOCUMENTS_GRACE_SECONDS,
    host_timing: HostTiming | None = None,
) -> bool:
    """Run Core until `stop`. True when Core stopped to be started again: the family's offset changed (watch_zone)."""
    if cfg.host is None:  # #442: refused before anything runs, so a host-less Core never enters a restore hold
        raise ConfigError(NO_HOST)
    ensure_private_dir(cfg.data_dir)
    raise_file_limit()
    lock_fd = acquire_lock(cfg.data_dir / "core.lock")
    try:
        init_layout(cfg)
        token = read_token(cfg)
        key = load_or_create_key(cfg.signing_key_path)
        snapshots = Snapshotter(cfg, key)
        documents = DocumentsFolder(cfg.documents_dir)
        conn = db.connect(cfg.core_db_path)
        journal = InboundJournal(cfg.journal_path)
        try:
            events = EventLog(conn)
            crashed = _stopped_unexpectedly(conn)
            await _sweep_snapshots(snapshots, events)
            service_token = _service_token(cfg, events)
            store = EvidenceStore(
                conn, cfg.incoming_dir, cfg.documents_dir, key, cfg.timezone, events, documents=documents
            )
            store.retry_failed_copies()
            stop = stop or asyncio.Event()
            async with aiohttp.ClientSession() as session:
                root, local_dir = botapi.family_root(cfg, conn)  # an own Bot API server, when in use (#137)
                api = BotApi(session, root, token, local_dir=local_dir)
                outbox = Outbox(conn, api, events)
                outbox.recover()
                service_outbox: Outbox | None = None
                service_api: BotApi | None = None
                if service_token is not None:
                    if cfg.service_in_family:  # one-bot mode: the family bot, into the owner's System tab
                        service_api = api
                        _bind_in_family(cfg, conn)
                        mark = cfg.locale.service_text("service_mark")
                        service_outbox = Outbox(conn, api, events, bot="service", topic=SERVICE, mark=mark)
                    else:
                        service_api = BotApi(session, cfg.service_api_root, service_token)
                        service_outbox = Outbox(conn, service_api, events, bot="service")
                    service_outbox.recover()
                alerts = Alerts(conn, service_outbox, events, cfg.locale, documents_grace=documents_grace)
                outbox.on_blocked = functools.partial(_member_blocked, cfg, alerts)
                topics = await _topics(cfg, journal, api, alerts, events)
                held = restore.pending_report(conn)
                if held is not None:  # stage 4c part 4B: after a restore Core holds until the owner leaves it
                    return await _restore_hold(
                        cfg, conn, journal, store, api, outbox, service_api, service_outbox, documents, alerts, events,
                        held, stop, copy_interval=copy_interval, retry_seconds=retry_seconds,
                    )  # fmt: skip
                processing = _processing(cfg, conn, alerts, events)  # first: the host's tools learn what is read
                readable = frozenset if processing is None else processing.readable
                try:
                    host = _host(cfg, conn, journal, api, outbox, alerts, events, token, host_timing, readable)
                except (KeyFileError, OSError, ValueError) as exc:
                    # Broken host secrets turn the host off. Core keeps receiving and answers text itself.
                    events.log("host_off", {"error": type(exc).__name__})
                    log.warning("the host is off: %s", type(exc).__name__)
                    alerts.raise_("host_failed", reason=f"secrets:{type(exc).__name__}")
                    host = None
                supervisor = None if host is None else host.supervisor
                health = Health(cfg, conn, journal, host_state=None if supervisor is None else supervisor.describe)
                service_bot: ServiceBot | None = None
                if service_api is not None and service_outbox is not None:
                    probe = functools.partial(check_documents, documents)
                    service_bot = ServiceBot(
                        cfg, service_api, conn, service_outbox, health, events, probe=probe, supervisor=supervisor
                    )
                    service_bot.on_upgrade = _start_upgrade(cfg)
                model_pick = ModelPick(cfg, stop)
                if service_bot is not None and supervisor is not None and cfg.host is not None:
                    _offer_models_when_gone(cfg, supervisor, service_bot, model_pick, events)
                backups = Backups(
                    snapshots,
                    documents,
                    alerts,
                    events,
                    privacy=functools.partial(mirror_pending, cfg.core_db_path, key, cfg.documents_dir),
                )
                batcher = ReceiptBatcher(
                    outbox, journal, cfg.batch_window_seconds, cfg.locale, host=None if host is None else host.queue
                )
                drafts = _drafts(conn, host, processing, outbox, store, cfg, events, alerts)
                attachments = _attachments(conn, host, processing, outbox, api, cfg, events, drafts)
                gatekeeper = Gatekeeper(
                    cfg,
                    api,
                    journal,
                    store,
                    outbox,
                    batcher,
                    events,
                    copy_interval=copy_interval,
                    retry_seconds=retry_seconds,
                    alerts=alerts,
                    host=None if host is None else host.queue,
                    jobs=None if processing is None else processing.jobs,
                    attachments=attachments,
                )
                gatekeeper.topics = topics
                if (
                    host is not None
                    and host.adapter is not None
                    and cfg.host is not None
                    and cfg.host.mode == "channel"
                ):
                    gatekeeper.channel_files = cfg.channel_files_dir  # 1b-5: the files Core takes from OpenClaw
                    if gatekeeper.attachments is not None:  # #319: OpenClaw answered each press's callback already
                        gatekeeper.attachments.channel = True
                    if cfg.service_in_family and service_bot is not None:
                        service_bot.channel = True
                    host.adapter.intake = ChannelIntake(  # v3: OpenClaw read it
                        gatekeeper,
                        journal,
                        host.queue,
                        holding=lambda: host.supervisor.paused,
                        inbound=reference.layout_of(cfg).inbound_media,
                        kept=cfg.channel_files_dir,
                        botapi=cfg.botapi_dir,
                    )
                    host.adapter.replay = _replay(cfg, conn, host, journal, events)  # v3 1b-2b: and what it lost
                    host.adapter.replay.held = functools.partial(_spool_held, cfg, outbox, alerts)  # #307, #371
                    host.adapter.intake.pressed = host.adapter.replay.press  # 1b-8 (#350): a quick answer at once
                    host.adapter.intake.updates = _raw_updates(cfg)  # #353, #364: a file's own name and size
                    host.adapter.files = _file_turns(cfg, conn, host, journal, events)  # 1b-5: and its files' turns
                    host_layout = reference.layout_of(cfg)
                    host.adapter.masks = Masks(  # 1b-6: what the provider never sees; #494: stable indexes
                        cfg.members, api, events, conn=conn, roots=(host_layout.state_dir, host_layout.host_dir)
                    )
                if cfg.service_in_family and service_bot is not None:
                    gatekeeper.service = service_bot.handle
                full_path = None
                if processing is not None and cfg.full_path_at is not None:
                    owner = next(member.person_id for member in cfg.members if member.role == "owner")
                    full_path = FullPath(
                        conn, processing.jobs, cfg.incoming_dir, events, alerts, owner, locale=cfg.locale
                    )
                scheduler = Scheduler(
                    conn, cfg.timezone, _daily_jobs(cfg, backups, service_bot, host, conn, full_path=full_path), events
                )
                scheduler.jobs.append(  # #392: a voice note's audio goes after its days; its transcript stays
                    DailyJob("voice_retention", RETENTION_AT, functools.partial(_voice_retention, cfg, store, alerts))
                )
                if host is not None:
                    host.tools.voice_days = cfg.retention.voice_days
                reminders = Reminders(  # stage 4a: sent by Core itself, also while the host is held
                    conn,
                    outbox,
                    cfg.locale,
                    {member.person_id: member for member in cfg.members},
                    ZoneInfo(cfg.timezone),
                    cfg.quiet_hours,
                    cfg.reminders_for_others,
                    events,
                )
                fact_moves = FactMoves(  # bills PR 2a: a deadline's new date moves its item, with "Put back"
                    conn, outbox, cfg.locale, {member.person_id: member for member in cfg.members}, reminders, events
                )
                notices = Notices(  # bills PR 2a: what a fresh filing did, once per sender, "Not needed" for both
                    conn, outbox, cfg.locale, {member.person_id: member for member in cfg.members}, reminders, events
                )
                nudges = Nudges(  # bills PR 2b: each morning's bills to pay, one message, a ✅ per bill
                    conn, outbox, cfg.locale, {member.person_id: member for member in cfg.members}, reminders, events
                )
                week = Week(  # stage 4b part 3: what's on this week, every Monday at 09:00
                    conn,
                    outbox,
                    cfg.locale,
                    {member.person_id: member for member in cfg.members},
                    ZoneInfo(cfg.timezone),
                    cfg.quiet_hours,
                    cfg.week_summary_when_empty,
                    events,
                )
                scheduler.jobs.append(DailyJob("week_summary", WEEK_AT, week.on_monday))
                keeper = periods.Keeper(conn, ZoneInfo(cfg.timezone))  # schema 46: each bill's periods, 35 days ahead
                keeper.run_now()
                scheduler.jobs.append(DailyJob("periods", periods.ENSURE_AT, keeper.daily))
                scheduler.jobs.append(DailyJob("bill_nudges", NUDGE_AT, nudges.on_day))  # after the week's, at 09:00
                if host is not None:
                    host.queue.week_text, host.tools.week = week.turn_text, week
                    host.queue.nudge_text, host.tools.nudges = nudges.turn_text, nudges
                    if host.reader is not None:  # a reader writes it; without one Core's template goes at once
                        host.reader.week, week.turns = week, True
                        host.reader.nudges, nudges.turns = nudges, True
                if host is not None and host.reader is not None:  # bills PR 2a: what Klepa holds is filed
                    _filing_wiring(cfg, conn, scheduler, host.reader)
                    names = {member.person_id: member.name for member in cfg.members}
                    host.queue.filing_text = lambda unit: filing.filing_text(
                        conn, unit, names, datetime.now(ZoneInfo(cfg.timezone)).date()
                    )
                voice = None
                if host is not None and host.adapter is not None and host.adapter.channel and host.reader is not None:
                    voice = _voice(cfg, conn, host, reminders, events)  # 2026-12-18: reminders in the model's words
                if host is not None:
                    host.tools.reminders = reminders
                    if host.tools.knowledge is not None:  # bills PR 2a: a deadline's new date moves its item
                        host.tools.knowledge.date_changed = fact_moves.changed
                    # quick answers: buttons under the model's question, a press its person's message (2026-12-04)
                    answers = QuickAnswers(conn, outbox, host.queue)
                    host.tools.answers, host.queue.answered = answers, answers.withdraw
                    if host.adapter is not None and host.adapter.channel:  # 1b-8 (#350): on OpenClaw's sent answer
                        answers.channel = True
                        host.adapter.answer_sent = answers.attach
                    # stage 5: workflows the family taught; Core runs them on a person's press
                    head = next(member.person_id for member in cfg.members if member.role == "owner")
                    flows = Workflows(conn, events, owner=head, members={m.person_id: m.name for m in cfg.members})
                    people = {m.person_id: m for m in cfg.members}
                    runner = Runner(conn, flows, outbox, reminders, host.tools.knowledge, cfg.incoming_dir, people,
                                    cfg.locale, tz=ZoneInfo(cfg.timezone))  # fmt: skip
                    workflow_buttons = WorkflowButtons(conn, outbox, flows, runner, cfg.locale, members=people,
                                                       owner=head)  # fmt: skip
                    host.tools.workflows, host.tools.workflow_buttons = flows, workflow_buttons
                    host.queue.workflows_mark, host.queue.workflows_listing = flows.mark, flows.listing
                    scheduler.jobs.append(DailyJob("workflows", SUMMARY_AT, runner.on_day))
                    loops_of_workflows: list[tuple[str, Loop]] = [("workflows", workflow_buttons.run)]
                    if host.outbox is not None:
                        host.outbox.addenda = joined(reminders.addendum, workflow_buttons.addendum, answers.addendum)
                    if host.adapter is not None and host.adapter.channel:  # #541: OpenClaw's answer takes no addendum
                        host.adapter.answer_sent = _each(answers.attach, reminders.say_now, workflow_buttons.say_now)
                    if attachments is not None:
                        attachments.answers = answers
                        attachments.workflow_buttons = workflow_buttons
                if attachments is not None:
                    attachments.reminders, attachments.fact_moves = reminders, fact_moves
                    attachments.notices = notices
                    attachments.nudges = nudges
                side_loops: list[tuple[str, Loop]] = [
                    ("documents_check", functools.partial(_check_documents_at_start, documents, alerts)),
                    ("scheduler", scheduler.run_forever),
                    ("snapshot_copy", backups.copy_forever),
                    ("reminders", reminders.run),
                    *([("reminder_voice", voice.run)] if voice is not None else []),
                    ("week", week.run),
                    ("filing_notices", notices.run),
                    ("bill_nudges", nudges.run),
                    ("topics_start", topics.keep_starting),  # returns at once when the start has answered
                    (
                        "beacon",
                        Beacon(cfg, conn, events, host_state=_gate_of(host), thread=_system_tab(cfg, topics)).run,
                    ),
                ]
                if service_bot is not None and service_outbox is not None:
                    side_loops += _service_loops(cfg, service_bot, service_outbox)
                    if cfg.service_in_family:  # the System tab is there from the first start, with a status line
                        side_loops.append(("system_tab", _first_status(service_bot, topics)))
                if host is not None:
                    side_loops += host.loops + loops_of_workflows
                    restore_forget = _restore_forget(cfg, host, conn, events)
                    if restore_forget is not None and restore_forget.pending():
                        side_loops.append(("restore_sessions", restore_forget.run))
                    main_prune = _main_prune(cfg, host, conn, events)
                    if main_prune is not None and not main_prune.done():
                        side_loops.append(("main_sessions", main_prune.run))
                if supervisor is not None:  # stage 4c: a person's message without an answer for ten minutes
                    gateway = supervisor
                    silence = Silence(conn, alerts, lambda: gateway.state is GatewayState.RUNNING)
                    side_loops.append(("silence", silence.run))
                    if cfg.host is not None and cfg.host.mode == "channel":  # v3: a lost message is told to the person
                        boot, reset_session = _ledger_parts(cfg, host)
                        intake = host.adapter.intake if host is not None and host.adapter is not None else None
                        waits = intake.waits_for_files if intake is not None else (lambda row: False)
                        agents = host.adapter.turns.agents if host is not None and host.adapter is not None else None
                        ledger = Ledger(conn, journal, outbox, cfg.locale, events, silence.running,
                                        boot=boot, reset=reset_session, waits=waits, agents=agents)  # fmt: skip
                        side_loops.append(("ledger", ledger.run))
                        if host is not None and host.adapter is not None and host.adapter.replay is not None:
                            side_loops.append(("replay", host.adapter.replay.run))
                        if host is not None and host.adapter is not None and host.adapter.files is not None:
                            side_loops.append(("file_turns", host.adapter.files.run))
                            side_loops.append(("channel_files", host.adapter.intake.run_files))
                        if host is not None and host.adapter is not None and host.adapter.masks is not None:
                            side_loops.append(("masks", host.adapter.masks.run))
                        ingress = _ingress_watch(cfg, host, api, outbox, events)
                        if ingress is not None:  # #381: a big file is told while it downloads
                            side_loops.append(("ingress", ingress.run))
                        peek = _service_peek(cfg, host, api, journal, events)
                        if peek is not None:  # #322: the System tab hears the owner while the channel is closed
                            side_loops.append(("service_peek", peek.run))
                if processing is not None:
                    side_loops += processing.loops
                if attachments is not None:
                    side_loops.append(("attachments", attachments.run))
                if drafts is not None:
                    side_loops += [("drafts", drafts.run), ("drafts_drawing", drafts.draw)]
                if host is not None and host.reader is not None:
                    side_loops.append(("reader", host.reader.run))
                events.log("core_started")
                if crashed:
                    alerts.raise_("restarted")
                zone_watch: asyncio.Task[bool] | None = None
                botapi_watch: asyncio.Task[bool] | None = None
                try:
                    async with asyncio.TaskGroup() as tasks:
                        if cfg.host is not None and cfg.host.gateway == "launchd" and host is not None:
                            zone = reference.placeless_zone(cfg.timezone)
                            now = functools.partial(reference.placeless_zone, cfg.timezone)
                            zone_watch = tasks.create_task(watch_zone(zone, now, stop))
                        if cfg.bot_api == "local":  # an own Bot API server: watched, fallen back from, come back to
                            watch = botapi.Watch(
                                cfg,
                                conn,
                                alerts,
                                events,
                                probe=functools.partial(botapi.probe, session, cfg, token),
                                listening=functools.partial(botapi.listening, session, cfg),
                                log_out_cloud=functools.partial(botapi.log_out_cloud, session, cfg, token),
                                set_agent=lambda enabled: botapi.set_agent(enabled, instance=cfg.instance),
                                pause=functools.partial(_sleep_unless, stop),
                            )
                            watch.may_fall_back = cfg.host is None or cfg.host.mode != "channel"
                            botapi_watch = tasks.create_task(watch.run(stop))
                        # Family intake: when it fails, Core stops and launchd starts it again. In channel mode
                        # OpenClaw polls the family bot, and a second poller on one token would conflict.
                        if cfg.host is None or cfg.host.mode != "channel":
                            tasks.create_task(gatekeeper.poll_forever(stop))
                        elif host is not None and host.adapter is not None and host.adapter.intake is not None:
                            tasks.create_task(_channel_intake(host.adapter.intake, gatekeeper, stop))
                        tasks.create_task(gatekeeper.copy_forever(stop))
                        tasks.create_task(outbox.run(stop))
                        # Everything else must never take intake down.
                        for name, loop in side_loops:
                            tasks.create_task(keep_running(name, loop, stop, events))
                except BaseException:
                    batcher.cancel_all()  # like a crash: unfinished batches are redone after restart
                    raise
                batcher.flush_all()
                await _final_flush(outbox, service_outbox, events)
                restart = zone_watch is not None and zone_watch.result()
                if restart:
                    events.log("core_restart_for_zone")
                if model_pick.picked:
                    restart = True  # the owner picked the next model: Core starts again with it
                    events.log("core_restart_for_model")
                if botapi_watch is not None and botapi_watch.result():
                    restart = True  # the family bot moved: Core starts again on the other server
                    events.log("core_restart_for_botapi")
                events.log("core_stopped")
                return restart
        finally:
            journal.close()
            conn.close()
    finally:
        os.close(lock_fd)
