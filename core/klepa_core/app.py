"""Core process wiring."""

from __future__ import annotations

import asyncio
import fcntl
import functools
import logging
import os
import resource
import sqlite3
import time
from collections.abc import Awaitable, Callable, Collection, Coroutine, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from datetime import time as dt_time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp

from . import (
    botapi,
    db,
    filing,
    keeping,
    newsdesk,
    next_value,
    periods,
    restore,
    retention,
    searchsetup,
    upgrade_job,
    whatsnew,
    whose_summaries,
)
from .aio import keep_running, sleep_or_stop, until_stopped
from .alerts import DOCUMENTS_GRACE_SECONDS, Alerts
from .beacon import Beacon
from .config import NO_HOST, Config, ConfigError, SameBot, read_service_token, read_token, set_model
from .daynotes import DAY_AT, NOTICE_AT, DayNotes
from .documents import DocumentsFolder
from .events import EventLog, utc_now_iso
from .evidence import EvidenceStore
from .fact_moves import FactMoves
from .forgetting import Forgetting, Question, after_quiet, unsure
from .gatekeeper.attachments import Attachments
from .gatekeeper.drafts import Drafts
from .gatekeeper.outbox import Outbox, tell_failed_original
from .gatekeeper.receipts import ReceiptBatcher
from .gatekeeper.service import Gatekeeper
from .health import Health, check_documents
from .host import gatewaycall, memoryassets, memorypart, reference, sessions, standins
from .host.adapter import AdapterServer
from .host.agents import MAIN, ROUNDS_AGENT, Agents
from .host.answers import QuickAnswers
from .host.channel import ChannelGate
from .host.cut import Cutter
from .host.egress import EgressProxy
from .host.files import FileTurns
from .host.forgetreset import ForgetReset
from .host.forgetsearch import ForgetSearch
from .host.gateway import LaunchdGateway
from .host.ingress import IngressWatch, read_album, read_last_sent, read_later, read_received, read_update
from .host.instruction import LANGUAGES, instruction, no_search_part
from .host.intake import ChannelIntake
from .host.jobs import JobLauncher
from .host.ledger import Ledger
from .host.limits import LimitWords
from .host.masks import Masks
from .host.matter_tools import read_a_stranger
from .host.messages import OwnMessages
from .host.peek import ServicePeek
from .host.peers import Peers
from .host.pictures import Pictures
from .host.queue import BURST_SECONDS, MODEL_PROBE_TEXT, PROBE_TEXT, HostQueue
from .host.reactions import Reactions
from .host.reactions import forget_old as forget_old_reactions
from .host.reader import Reader
from .host.recent import Recent
from .host.repair import Repairs
from .host.replay import Replay
from .host.replies import ReplyChain
from .host.runtime import OPENCLAW_VERSION, HostRuntimeError, Runtime, adapter_sha256
from .host.skipped import Skipped
from .host.supervisor import Expectations, GatewayControl, GatewayState, GatewayUnknown, HostTiming, Supervisor
from .host.tools import ToolBox
from .host.turns import TurnRegistry, clean_key, link_key
from .host.voice import ReminderVoice
from .host.websearch import WebSearches
from .host.workspaces import Workspaces
from .journal import InboundJournal
from .keys import KeyFileError, ensure_private_dir, load_or_create_key
from .knowledge import Knowledge
from .links.asked import AskedLinks
from .links.desk import LinkDesk
from .links.desk import forget_old as forget_old_looks
from .links.reader import LinkReader
from .modules import keeper, link, mailserver
from .modules.bills import Bills
from .modules.builtin import LINKS, MODULES_CARD, NEWS, ROUNDS
from .modules.desk import ModuleDesk, forbidden_hosts
from .modules.hub import ModuleHub
from .modules.link import Linking
from .modules.opener import Opener
from .modules.process import end_leftovers
from .modules.store import RUNNING, ModuleStore
from .modules.whose import Whose
from .newsdesk import NewsDesk
from .notices import Notices
from .nudges import NUDGE_AT, Nudges
from .privacy import PrivacyJournal, PrivacyJournalError, mirror_pending
from .processing.jobs import KINDS, RECORDING_KINDS, Jobs, Worker
from .processing.readers import PAGES, Readers
from .processing.removal import remove as remove_folder
from .processing.sandbox import sandbox_available, sandbox_for
from .recurrence import in_quiet_hours
from .releasecard import ReleaseCard
from .reminders import Reminders
from .rounds import store as rounds_store
from .rounds.around import Arounds
from .rounds.box import Box, known_addresses, known_people
from .rounds.clean import Clean
from .rounds.clock import LIMIT_CALL_SECONDS, Clock, Limit
from .rounds.forget import Forgotten
from .rounds.look import Look
from .rounds.mark import Marks
from .rounds.mine import Mine
from .rounds.new import New
from .rounds.own import Own
from .rounds.people import People as RoundsPeople
from .rounds.pick import Picking
from .rounds.picture import Pictures as RoundPictures
from .rounds.run import keep
from .rounds.send import Sending
from .rounds.steps import Steps
from .rounds.when import When
from .schedule import DailyJob, Scheduler
from .searchsetup import SearchSetup
from .selfcheck import FullPath
from .servicebot import ServiceBot, tell_dead, tell_unbound
from .silence import Silence
from .slowsends import SlowSends
from .snapshot import SnapshotError, Snapshotter
from .telegram.client import BotApi
from .topics import CHAT, SERVICE, Topics, tab_of, threads_of
from .watch import store as watch_store
from .watch.clock import Watching
from .watch.say import Saying
from .week import WEEK_AT, Around, Week
from .whatsnew import WhatsNew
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
        with db.transaction(conn):
            owner = next(member.person_id for member in cfg.members if member.role == "owner")
            whose_summaries.left_behind(conn, [member.person_id for member in cfg.members], owner, time.time())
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


def _stopped_unexpectedly(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT kind FROM event_log WHERE kind IN ('core_started', 'core_stopped') ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return row is not None and row["kind"] == "core_started"


def _no_token_why(cfg: Config) -> str:
    """Why the service bot has no token of its own, for `tell_dead`."""
    try:
        read_service_token(cfg)
    except SameBot:
        return "same"
    except ConfigError:
        pass
    return "unread"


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
    deferred minor): a send cut off is one whose answer never came."""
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

    async def at_start(self) -> None:
        """#1131: one more than the daily one, when a restore would lose what somebody had forgotten."""
        if await asyncio.to_thread(self.snapshots.owed):
            await self._take()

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
            taken = await asyncio.to_thread(self.snapshots.take)
        except (SnapshotError, OSError, sqlite3.Error) as exc:
            self._failed = True
            self.alerts.raise_("snapshot_failed", error=type(exc).__name__)
            return
        self._failed = False
        if taken.notes.failed:
            self.alerts.raise_("notes_not_saved", count=taken.notes.failed, error=taken.notes.why)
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
        await until_stopped(stop, self.at_start())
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


def _release_card(
    cfg: Config, conn: sqlite3.Connection, bot: ServiceBot, events: EventLog, supervisor: Supervisor | None
) -> ReleaseCard:
    """#1267. Before any loop runs: what an earlier run had asked for is over."""
    owner = next(member.person_id for member in cfg.members if member.role == "owner")
    on = functools.partial(whatsnew.is_on, ModuleStore(conn, cfg.modules_dir, cfg.module_keys_dir), cfg)
    news = WhatsNew(conn, events, owner, on, locale=cfg.locale)
    news.begin()

    def paused() -> bool:
        return supervisor is not None and supervisor.paused

    bot.card = ReleaseCard(cfg, news, bot.offer_release, events, paused=paused, busy=bot.upgrading)
    return bot.card


def _first_status(
    bot: ServiceBot, topics: Topics | None = None, *, tick: float = 1.0, patience: float = FIRST_STATUS_PATIENCE_SECONDS
) -> Loop:
    """One-bot mode: a status once for good (its key is fixed), so the owner's System tab is made at the first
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
        if not stop.is_set() and not bot.has_card():  # the daily check may have brought it first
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
    loops: list[tuple[str, Loop]] = [("service_outbox", service_outbox.run), ("attention", bot.attention_forever),
                                    ("status_card", bot.card_forever)]  # fmt: skip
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
    searchsetup.forget(conn)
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
        bot.family = None if cfg.service_in_family else outbox
        names = {member.person_id: member.name for member in cfg.members}
        sent = bot.send_restore_report(
            f"restore_report:{epoch}", restore.report_text(cfg.locale, report, names, ZoneInfo(cfg.timezone))
        )
        side_loops += _service_loops(cfg, bot, service_outbox)
    if sent:
        conn.execute(
            "UPDATE restore SET reported_at = COALESCE(reported_at, ?) WHERE epoch = ?", (utc_now_iso(), epoch)
        )
    else:
        events.log("restore_report_unsent", {"epoch": epoch})
    await _quiet_channel(cfg, events)  # #279: before the hold's own poller takes the family bot's token
    batcher = ReceiptBatcher(journal, cfg.batch_window_seconds)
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


def _received_at(cfg: Config) -> Callable[[int], Coroutine[Any, Any, float | None]]:
    """When OpenClaw took an update in, read off the loop (#859)."""
    db_path = _openclaw_db(cfg)

    async def received(update_id: int) -> float | None:
        return await asyncio.to_thread(read_received, db_path, update_id)

    return received


def _raw_updates(cfg: Config) -> Callable[[int], Coroutine[Any, Any, dict[str, Any] | None]]:
    """The raw message of an update OpenClaw still keeps, read off the loop."""
    db_path = _openclaw_db(cfg)

    async def updates(update_id: int) -> dict[str, Any] | None:
        return await asyncio.to_thread(read_update, db_path, update_id)

    return updates


def _raw_album(cfg: Config) -> Callable[[int, str], Coroutine[Any, Any, list[dict[str, Any]]]]:
    """The raw messages of an album's parts OpenClaw still keeps, read off the loop."""
    db_path = _openclaw_db(cfg)

    async def album(chat: int, group: str) -> list[dict[str, Any]]:
        return await asyncio.to_thread(read_album, db_path, chat, group)

    return album


def _raw_later(cfg: Config) -> Callable[[int, int], Coroutine[Any, Any, list[dict[str, Any]]]]:
    """The raw messages of a chat behind one, which OpenClaw has not handed over yet, read off the loop."""
    db_path = _openclaw_db(cfg)

    async def later(chat: int, after: int) -> list[dict[str, Any]]:
        return await asyncio.to_thread(read_later, db_path, chat, after)

    return later


def _ingress_watch(
    cfg: Config, host: HostParts | None, api: BotApi, outbox: Outbox, events: EventLog
) -> IngressWatch | None:
    """A member's big file is told at once while OpenClaw downloads it (#381)."""
    if host is None or api.local_dir is None:
        return None
    db_path = _openclaw_db(cfg)
    members = [member.telegram_id for member in cfg.members]
    return IngressWatch(db_path, members, outbox, lambda: cfg.locale.text("big_file_downloading"), events)


def _service_peek(
    cfg: Config,
    host: HostParts | None,
    api: BotApi,
    journal: InboundJournal,
    outbox: Outbox,
    events: EventLog,
    alerts: Alerts | None = None,
) -> ServicePeek | None:
    """One-bot channel mode (#322): Core peeks at the owner's System tab while OpenClaw's channel is closed, and tells
    whoever has written meanwhile that Klepa is not here now (#557)."""
    if not cfg.service_in_family or host is None or host.adapter.intake is None:
        return None
    gate = host.supervisor.channel
    if not isinstance(gate, ChannelGate):  # a test's
        return None
    owner = next(member.telegram_id for member in cfg.members if member.role == "owner")
    queue = host.adapter.intake.queue
    tell = functools.partial(queue.closed_reply, outbox, cfg.locale.text("closed_channel"))
    return ServicePeek(gate, api, host.adapter.intake, owner, journal.conn, events,
                       members={member.telegram_id for member in cfg.members}, tell=tell,
                       alerts=alerts)  # fmt: skip


async def _quiet_channel(cfg: Config, events: EventLog | None) -> None:
    """#279: a gateway that outlived Core may hold the family bot's token, and a poller of Core's
    beside it would share the token (Telegram answers 409). Its token file goes, and Core's own gateway is stopped;
    the usual run after the hold starts it again, as at every start, and forgets people's sessions first."""
    cfg.channel_token_path.unlink(missing_ok=True)
    try:
        _, control = _gateway(cfg)
    except Exception as exc:  # no gateway of Core's to stop; the hold must start all the same (review, I2)
        if events is not None:
            events.log("restore_gateway_unknown", {"error": type(exc).__name__})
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
    adapter: AdapterServer
    reader: Reader | None = None  # background readings by the model (stage 2c-2), with pictures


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
    if botapi.mode(conn) != "local":  # review of 1b-1, I3: a restored core.db may say so
        raise ConfigError(
            f"the family bot is on the cloud; move it onto the own server:\n{cfg.locale.run('botapi use')}"
        )
    key = load_or_create_key(cfg.adapter_key_path)
    members = cfg.members_by_telegram_id()
    peers = Peers(key, reference.reader_spaces(cfg))  # each space's reader (stage 2c-2)
    queue = HostQueue(conn, journal, members, peers, readable=readable, burst_seconds=BURST_SECONDS)
    layout = reference.layout_of(cfg)  # #494: each member's agent, by the index their stand-in keeps for good
    indexes = standins.assign(conn, cfg.members, taken=standins.taken_on_disk(layout.state_dir, layout.host_dir))
    agents = Agents.of_members(cfg.members, indexes)
    agents.tab_of = functools.partial(tab_of, journal.conn)  # #718: Klepa's tab and the chat are one conversation
    turns = TurnRegistry(conn, queue, topics=journal.conn, agents=agents)
    hold_text = cfg.locale.text("hold")
    expect, control = _gateway(cfg, indexes=indexes)
    _memory_search(cfg, alerts)
    _web_search(cfg, alerts)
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
    supervisor.upgrading = upgrade_job.UnderWay(cfg)
    queue.stopped = lambda: supervisor.state is GatewayState.STOPPED
    supervisor.agent_probe, supervisor.forget_session = _agent_probes(
        cfg, events
    )  # the gate's probes, by the agent RPC
    # #494: the model probe on a member's agent, whose sign-in is inherited from main (spec 5.1)
    supervisor.model_probe_agent = next(iter(agents.by_chat.values()), MAIN)
    persons = {member.telegram_id: member.person_id for member in cfg.members}
    names = {member.person_id: member.name for member in cfg.members}
    tools = ToolBox(conn, key, persons, names, outbox, cfg.incoming_dir, readable=readable)
    tools.readers = peers.reader_peers()
    tools.model = cfg.host.model or "model"  # named in what the model reads (extractor "model <id>")
    tools.blocked = supervisor.turns_blocked
    tools.put_back = cfg.locale.text("fact_back_button")  # #1039
    tools.family_list = cfg.locale.text("family_list")  # #1169
    knowledge = Knowledge(conn, events, zone=ZoneInfo(cfg.timezone))  # Klepa's memory (stage 3a)
    knowledge.members = list(names.values())
    knowledge.surnames = lambda: {
        names[person]: read["last_name"] for person, read in standins.forms(conn).items() if person in names
    }
    # a person's hides are journalled (stage 4c part 4A), signed with the key a restore checks them by (#1131)
    knowledge.journal = PrivacyJournal(conn, load_or_create_key(cfg.signing_key_path))
    with db.transaction(conn):
        keeping.journalled(conn, knowledge.journal)  # #1120: what a migration found kept
    tools.knowledge, tools.messages, queue.knowledge = knowledge, OwnMessages(conn, journal), knowledge
    chats = {member.person_id: member.telegram_id for member in cfg.members}
    forgetting = Forgetting(  # #627: a forgotten thing leaves the notes of every member it concerns
        conn,
        layout.host_dir,
        [member.person_id for member in cfg.members],
        unsure=unsure(
            outbox,
            cfg.locale.text("forget_unsure"),
            chats,
            cfg.quiet_hours,
            ZoneInfo(cfg.timezone),
        ),
        question=Question(
            outbox,
            cfg.locale.text("forget_many"),
            cfg.locale.text("forget_many_button"),
            chats,
            cfg.quiet_hours,
            ZoneInfo(cfg.timezone),
        ),
    )
    knowledge.forgetting = tools.forgetting = forgetting
    days = DayNotes(  # #1031: a member's own sentences of a day become their note
        conn, tools.messages, layout.host_dir, ZoneInfo(cfg.timezone), chats, cfg.day_notes, forgetting, events
    )
    tools.days, queue.day_text = days, days.prompt
    if cfg.day_notes_notice:
        days.notice = lambda person, key: outbox.enqueue_text(
            key,
            chats[person],
            cfg.locale.text("day_notes_notice"),
            not_before=after_quiet(time.time(), cfg.quiet_hours, ZoneInfo(cfg.timezone)),
        )
    forgetting.journal = days.journal = knowledge.journal
    queue.forget_text = forgetting.prompt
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
        instruction(cfg.locale.code),
        tools,
        alerts=alerts,
    )
    forgetting.busy = adapter.notes_busy
    adapter.day_phase, adapter.morning = days.phase, days.morning
    adapter.notes_search_off = forgetting.search_off
    running = lambda: supervisor.state is GatewayState.RUNNING  # noqa: E731
    notes_search = ForgetSearch(forgetting, _notes_search(cfg), running, alerts.raise_, events)
    adapter.knowledge = knowledge  # each person's habits after Core's instruction (stage 3a)
    # 1b-6: Core's own lines reach a person past OpenClaw, so its turns are told of them
    adapter.recent = Recent(conn, ZoneInfo(cfg.timezone))
    if cfg.host.reactions:  # #1255
        people = {member.telegram_id: member.person_id for member in cfg.members}
        reactions = Reactions(conn, tools.messages, people, events, ZoneInfo(cfg.timezone))
        reactions.journal = knowledge.journal
        reactions.notice = lambda chat, key: outbox.enqueue_text(
            key,
            chat,
            cfg.locale.text("reactions_notice"),
            not_before=after_quiet(time.time(), cfg.quiet_hours, ZoneInfo(cfg.timezone)),
        )
        adapter.reactions = tools.reactions = reactions
        adapter.recent.reactions = reactions.part
    # #494 part C: each member's own memory after Core's instruction
    adapter.memory_part = lambda agent: memorypart.memory_part(
        reference.agent_workspace(layout, agent), notes_off=forgetting.notes_off(agent)
    )
    adapter.notes_off = forgetting.notes_off  # #627: after a restore
    forgetting.alert = functools.partial(alerts.raise_, "notes_still_off")
    adapter.searches = WebSearches(conn, events, zone=ZoneInfo(cfg.timezone), month=cfg.web_search_month)  # #63
    adapter.searchers = set(cfg.searchers)
    egress = EgressProxy(cfg.host.proxy_port, cfg.gateway_egress, events, alerts=alerts)
    loops: list[tuple[str, Loop]] = [
        ("adapter", adapter.serve_forever),
        ("egress", egress.serve_forever),
        ("supervisor", supervisor.run),
        ("notes_search", notes_search.run),
    ]
    return HostParts(queue, supervisor, tools, loops, adapter)


def _modules(
    cfg: Config,
    conn: sqlite3.Connection,
    host: HostParts,
    outbox: Outbox,
    bot: ServiceBot | None,
    alerts: Alerts,
    events: EventLog,
    *,
    attachments: Attachments | None = None,
    session: aiohttp.ClientSession | None = None,
    readers: Readers | None = None,
    search: SearchSetup | None = None,
    rounds_of: RoundsParts | None = None,
) -> list[tuple[str, Loop]]:
    """#635: the modules the owner installed, for the people who have them; and the desk where the owner allows one."""
    store = ModuleStore(conn, cfg.modules_dir, cfg.module_keys_dir)
    masks = host.adapter.masks
    hub = ModuleHub(
        store,
        events,
        alerts,
        masks=lambda: None if masks is None else masks.table(),
        forbidden_hosts=forbidden_hosts(cfg),
    )
    hub.zone = ZoneInfo(cfg.timezone)
    hub.opener = None if readers is None else Opener(readers, cfg.jobs_dir)  # #986
    host.tools.modules = host.adapter.modules = hub
    steps = None if host.reader is None else host.reader.steps
    if steps is not None and steps.look is not None:  # #638: a look has the modules its person linked
        steps.look.join(hub, New(conn, hub, hub.zone))
    if rounds_of is not None:
        hub.builtins[f"{ROUNDS.id}_mine"] = rounds_of.mine.ask
        if attachments is not None:
            attachments.rounds_pressed, attachments.find_pressed = rounds_of.people.pressed, rounds_of.pressed
    if outbox.api is not None and host.adapter.intake is not None:
        hub.linking = Linking(
            store,
            hub.try_link,
            outbox,
            outbox.api.delete_message,
            events,
            cfg.locale,
            {member.telegram_id: member.person_id for member in cfg.members},
            finder=None  # #880: which server a mailbox is at
            if session is None
            else mailserver.Finder(
                mailserver.fetching(session),
                functools.partial(mailserver.look, events=events),
                forbidden_hosts=forbidden_hosts(cfg),
            ),
        )
        if attachments is not None:
            attachments.server_pressed = hub.linking.pressed
        host.adapter.intake.claim = hub.linking.claim
    loops: list[tuple[str, Loop]] = [("modules", hub.run)]
    if host.adapter.intake is not None:
        looks, reads = _links(cfg, conn, host, store, hub, host.adapter.intake, events)
        loops += [("links", looks.run), ("link_reader", reads.run), ("link_sessions", reads.run_cleaning)]
        watching = _watching(cfg, conn, host, looks, reads, outbox, events)
        loops.append(("watched_pages", watching.run))
        if attachments is not None:
            attachments.watch_pressed = watching.say.pressed
    if bot is not None:
        desk = ModuleDesk(cfg, store, bot, events)
        desk.on_drop, bot.on_module = hub.drop, desk.pressed
        if f"{LINKS.id}_look" in hub.builtins:  # Core reads links here: there is something to give (#1112)
            bot.on_own = desk.own_pressed
            if rounds_of is not None:
                desk.entries[ROUNDS.id] = rounds_of.people
        bot.on_modules = desk.list_pressed
        if search is not None:  # #1238: the budget counts who will have it after the restart too
            search.over, desk.searchers = desk.over_with_search, search.wanted
            loops.append(("search_setup", search.run))
        desk.offer_by_word(hub)
        loops.append(("module_desk", desk.run))
    hub.builtins[f"{NEWS.id}_news"] = _news_desk(cfg, host, hub, bot, events).ask
    return loops


def _news_desk(cfg: Config, host: HostParts, hub: ModuleHub, bot: ServiceBot | None, events: EventLog) -> NewsDesk:
    """#1267: "what is new?", of everybody."""
    return NewsDesk(
        events,
        next(member.person_id for member in cfg.members if member.role == "owner"),
        functools.partial(
            newsdesk.has,
            hub.store,
            searchers=host.adapter.searchers,
            reactions=cfg.host is not None and cfg.host.reactions,
        ),
        locale=cfg.locale,
        zone=hub.zone,
        offer=lambda: None if bot is None else bot.offer_waits(),
        card=lambda: f"{MODULES_CARD.id}_card" in hub.builtins,
    )


def _search_setup(
    cfg: Config,
    conn: sqlite3.Connection,
    host: HostParts,
    outbox: Outbox,
    bot: ServiceBot,
    events: EventLog,
    stop: asyncio.Event,
    session: aiohttp.ClientSession,
    topics: Topics | None,
) -> SearchSetup | None:
    """#1238: Brave's key and who has web search, from the service chat."""
    adapter, supervisor, service_api = host.adapter, host.supervisor, bot.api
    if outbox.api is None or adapter.intake is None:
        return None
    one_bot = cfg.service_in_family
    setup = SearchSetup(
        cfg,
        conn,
        bot,
        events,
        adapter.searchers,
        stop=stop,
        attempt=functools.partial(searchsetup.try_key, session),
        delete=service_api.delete_message,
        family=outbox,
        family_delete=outbox.api.delete_message,
        over=lambda person: None,  # the desk's (`_modules`)
        running=lambda: supervisor.answers,
        quiet=functools.partial(_nobody_talks, conn, list(cfg.members_by_telegram_id()), lambda: adapter.boots.boot_id),
        upgrading=functools.partial(upgrade_job.running, cfg),
        tab=lambda: topics.stored(bot.owner.telegram_id, SERVICE) if topics is not None and one_bot else None,
        one_chat=lambda: one_bot and topics is not None and topics.started and not topics.enabled,
    )
    bot.on_search, bot.on_text, bot.waits_for = setup.pressed, setup.message, setup.waits_for
    adapter.intake.claim_key, adapter.keys_waited = setup.claim, setup.waiting
    owner = bot.owner.person_id
    adapter.no_search = lambda person: "" if person in setup.wanted else no_search_part(owner=person == owner)
    return setup


def _nobody_talks(
    conn: sqlite3.Connection, chats: Sequence[int], boot: Callable[[], str | None], waiting: bool
) -> bool:
    """No turn of a person's runs and, with `waiting`, no message of theirs waits for one."""
    marks, now, on = ", ".join("?" * len(chats)), time.time(), boot()
    found = conn.execute(
        f"SELECT 1 FROM host_run WHERE sender_id IN ({marks}) AND ended_at IS NULL AND expires_at > ? "
        "AND (? IS NULL OR boot_id = ?) "
        f"UNION ALL SELECT 1 FROM host_message m WHERE m.chat_id IN ({marks}) AND m.kind IN ('text', 'attachment') "
        "AND m.created_at > ? AND m.answered_at IS NULL AND m.cancelled_at IS NULL AND m.missed_at IS NULL "
        "AND m.joined_to IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = m.id AND r.succeeded = 1) AND ? LIMIT 1",
        (*chats, now, on, on, *chats, now - TALK_LOOKBACK_SECONDS, waiting),
    ).fetchone()
    return found is None


def _own_words(cfg: Config, conn: sqlite3.Connection, host: HostParts) -> Callable[[str, int, int], str | None]:
    """What a person surely wrote themselves in the message that a turn answers."""
    messages = host.tools.messages
    ids = {member.person_id: member.telegram_id for member in cfg.members}

    def said(person: str, chat_id: int, row_id: int) -> str | None:
        row = conn.execute(
            "SELECT message_id FROM host_message WHERE id = ? AND chat_id = ?", (row_id, chat_id)
        ).fetchone()
        if row is None or messages is None:
            return None
        return messages.text(chat_id, int(row["message_id"]), ids[person], strict=True)

    return said


def _papers(
    cfg: Config,
    conn: sqlite3.Connection,
    host: HostParts,
    hub: ModuleHub,
    outbox: Outbox,
    events: EventLog,
    attachments: Attachments,
    gatekeeper: Gatekeeper,
    evidence: EvidenceStore,
    jobs: Jobs,
) -> list[tuple[str, Loop]]:
    """#986: a file of a person's mail kept as a paper of theirs, and the question whose it is."""
    people = {member.telegram_id: member.person_id for member in cfg.members}
    whose = Whose(conn, outbox, cfg.locale, people, events)
    whose.bills = Bills(whose, jobs, evidence.incoming_dir, ZoneInfo(cfg.timezone))
    attachments.whose_pressed, gatekeeper.on_kept = whose.pressed, whose.closed
    said = _own_words(cfg, conn, host)
    if keeper.KEEPS and hub.opener is not None:
        hub.builtins["mail_keep"] = keeper.Keeper(hub, hub.opener, evidence, jobs, whose, said).ask
    return [("mail_papers", whose.run)]


def _links(
    cfg: Config,
    conn: sqlite3.Connection,
    host: HostParts,
    store: ModuleStore,
    hub: ModuleHub,
    intake: ChannelIntake,
    events: EventLog,
) -> tuple[LinkDesk, LinkReader]:
    """#737: the links of who has the entry are kept with their messages, and looked at when a turn of theirs asks;
    what a look brings is read by a run of its own."""
    adapter = host.adapter
    people = {member.telegram_id: member.person_id for member in cfg.members}

    def has(person_id: str) -> bool:
        return LINKS.id in store.builtins_of(person_id)

    def paused() -> bool:
        return host.supervisor.paused

    def boot() -> str | None:
        return adapter.boots.boot_id

    intake.keeps_links = lambda sender: has(people.get(sender, ""))
    reader = LinkReader(
        conn,
        host.queue,
        JobLauncher(adapter.turns, host.queue, _agent_rpc(cfg), boot, events, key=link_key),
        *_deleting(cfg, sessions.LINK_SESSIONS),
        _open_to_jobs(host),
        events,
        has=has,
        paused=paused,
        boot=boot,
        names=functools.partial(_other_names, adapter),
    )
    desk = LinkDesk(
        conn,
        AskedLinks(conn, intake.journal, time.time),
        events,
        members=people,
        has=has,
        paused=paused,
        forbidden=forbidden_hosts(cfg),
        read=reader.read,
    )
    hub.builtins[f"{LINKS.id}_look"] = desk.ask
    host.queue.link_text, adapter.turns.is_link = reader.text, reader.is_turn
    adapter.links = host.tools.links = reader
    return desk, reader


def _watching(
    cfg: Config,
    conn: sqlite3.Connection,
    host: HostParts,
    looks: LinkDesk,
    reads: LinkReader,
    outbox: Outbox,
    events: EventLog,
) -> Watching:
    """#1125: the pages that somebody asked to be told of, for who has links. Nothing sets one yet."""
    limit = Limit(lambda: gatewaycall.call(_own_gateway(cfg), "usage.status", {}, seconds=LIMIT_CALL_SECONDS))
    chats = {member.person_id: member.telegram_id for member in cfg.members}

    def forget(person: str, words: str) -> None:
        watch_store.forget_words(conn, person, words, time.time())

    host.tools.forget_watched = forget
    return Watching(
        conn,
        Saying(conn, outbox, cfg.locale, chats, events),
        reads.judge,
        events,
        has=looks.has,
        paused=looks.paused,
        used=limit.used,
        forbidden=looks.forbidden,
        zone=ZoneInfo(cfg.timezone),
        quiet=cfg.quiet_hours,
    )


def _other_names(adapter: AdapterServer) -> set[str] | None:
    """The members' last names and usernames, of who left and of before too: what the plugin puts in the place of a
    stand-in. None until every member was read."""
    table = None if adapter.masks is None else adapter.masks.table()
    if table is None:
        return None
    found = [name for row in table for name in (row["last_name"], row["username"])]
    found += [name for row in table for name in (*row["last_names"], *row["usernames"])]
    return {name for name in found if name}


def _deleting(
    cfg: Config, of: str
) -> tuple[Callable[[str], Awaitable[bool]], Callable[[Callable[[str], bool]], Awaitable[tuple[list[int], bool]]]]:
    """How a lane's sessions (`of`: how their keys begin) are deleted: one of them, and all but its own."""

    async def deleted(takes: Callable[[str], bool]) -> tuple[list[int], bool]:
        call, layout = _session_call(cfg), reference.layout_of(cfg)
        return await asyncio.to_thread(functools.partial(sessions.delete_links, call, layout, takes, of=of))

    async def one(key: str) -> bool:
        _, gone = await deleted(lambda listed: listed == key)
        return gone

    async def left(is_own: Callable[[str], bool]) -> tuple[list[int], bool]:
        return await deleted(lambda listed: not is_own(listed))

    return one, left


def _open_to_jobs(host: HostParts) -> Callable[[], bool]:
    """Whether a job of a lane of its own may start: beside the reader's, and beside people's turns."""

    def ready() -> bool:
        gate = host.supervisor.channel
        open_ = host.supervisor.answers and gate is not None and gate.is_open
        return open_ and not host.queue.held(None)

    return ready


ZONE_CHECK_SECONDS = 300.0
TALK_LOOKBACK_SECONDS = 86_400.0  # an older message without an answer is told lost by now, as in the ledger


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


# how long each kind of call to Core's own gateway may take in all
CHANNEL_CALL_SECONDS = 10.0  # the supervisor's loop and Core's stop wait for these
AGENT_CALL_SECONDS = 30.0  # until the gateway has taken the run
NOTES_CALL_SECONDS = 15.0  # a search of one member's notes; asked again when it took longer
# a probe's call outlives the gate's own time for it, and the gate ends it: one that gave up at the same moment would
# read as OpenClaw's refusal where the hooks were silent
PROBE_EXTRA_SECONDS = 5.0


def _own_gateway(cfg: Config) -> gatewaycall.Gateway:
    assert cfg.host is not None
    return gatewaycall.Gateway(cfg.host.gateway_port, reference.layout_of(cfg).gateway_token)


def _session_call(cfg: Config) -> sessions.Call:
    """The gateway's session methods, for the worker threads of host/sessions.py."""
    gateway = _own_gateway(cfg)

    def made(method: str, params: dict[str, object], seconds: float) -> dict[str, Any]:
        return gatewaycall.call_blocking(gateway, method, params, seconds=seconds)

    return made


def _channel(cfg: Config, events: EventLog) -> ChannelGate:
    """The gate on the family bot's token, which only Core gives OpenClaw (v3 phase 1b)."""
    gateway = _own_gateway(cfg)

    async def rpc(method: str, params: dict[str, object]) -> dict[str, object]:
        return await gatewaycall.call(gateway, method, params, seconds=CHANNEL_CALL_SECONDS)

    return ChannelGate(cfg.token_file, cfg.channel_token_path, rpc, events)


def _agent_rpc(cfg: Config) -> Callable[[dict[str, object]], Awaitable[dict[str, object]]]:
    """The gateway's agent RPC: Core's replays (1b-2b) and background jobs (1b-4). Its error may name a person's
    words, so callers log only the error's kind."""
    gateway = _own_gateway(cfg)

    async def rpc(params: dict[str, object]) -> dict[str, object]:
        return await gatewaycall.call(gateway, "agent", params, seconds=AGENT_CALL_SECONDS)

    return rpc


def _turn_rpc(cfg: Config, adapter: AdapterServer) -> Callable[[dict[str, object]], Awaitable[dict[str, object]]]:
    """The same for a person's turn that Core starts, whose answer OpenClaw sends: Core also hears whether Telegram
    refused it, or that its topic is gone, which the plugin is not told (#797, #719)."""
    gateway = _own_gateway(cfg)

    async def rpc(params: dict[str, object]) -> dict[str, object]:
        def ended(frame: dict[str, Any]) -> None:
            run_id = str(params["idempotencyKey"])
            refused = gatewaycall.telegram_refused(frame)
            if refused:
                adapter.turns.send_refused(run_id)
            elif gatewaycall.topic_gone(frame) and "threadId" in params:
                adapter.tab_gone(run_id, int(str(params["to"])), int(str(params["threadId"])))
            if frame.get("ok") is not True:
                adapter.send_ended(run_id, refused=refused)
            else:
                adapter.answer_left(run_id)

        return await gatewaycall.call_followed(gateway, params, seconds=AGENT_CALL_SECONDS, ended=ended)

    return rpc


def _notes_search(cfg: Config) -> Callable[[str, str], Awaitable[dict[str, Any]]]:
    """The gateway's own search of an agent's notes (#627). `minScore`: a piece that holds the line but scores low must
    not be left out, or it would read as gone."""
    gateway = _own_gateway(cfg)

    async def search(agent: str, query: str) -> dict[str, Any]:
        params = {"agentId": agent, "query": query, "maxResults": 20, "minScore": 0}
        return await gatewaycall.call(gateway, "memory.search", params, seconds=NOTES_CALL_SECONDS)

    return search


def _job_reset(cfg: Config) -> Callable[[int], Awaitable[bool]]:
    """Before a reader peer's next unit, every background job's session is deleted with its
    transcript. Only one unit runs at a time, so each is over, or Core gave up on it: a delete stops a run first, and
    fails when it does not stop, so the next unit waits."""
    assert cfg.host is not None
    layout = reference.layout_of(cfg)

    async def reset(peer: int) -> bool:
        return await asyncio.to_thread(sessions.delete_jobs, _session_call(cfg), layout)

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
    """Core's replay (v3 phase 1b-2b) of what OpenClaw lost, through the gateway's agent RPC, and the
    adapter's spool folder, which only Core and the gateway (one user) read."""
    cfg.spool_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    cfg.spool_dir.chmod(0o700)
    supervisor, adapter = host.supervisor, host.adapter
    rpc = _turn_rpc(cfg, adapter)

    def ready() -> bool:  # and not while a restore's forget waits (1b-7a, F5)
        gate = supervisor.channel
        open_ = supervisor.answers and gate is not None and gate.is_open
        return open_ and not host.queue.held(None)

    return Replay(
        conn, adapter.intake, adapter.turns, journal, rpc, events, ready, lambda: adapter.boots.boot_id,
        spool_dir=cfg.spool_dir, zone=ZoneInfo(cfg.timezone),
    )  # fmt: skip


def _around(cfg: Config, conn: sqlite3.Connection, tools: ToolBox) -> Around | None:
    """What the time of a summary is like, for the turn that writes it (#1209)."""
    if tools.knowledge is None or tools.messages is None or tools.days is None:
        return None
    chats = {member.person_id: member.telegram_id for member in cfg.members}
    own = Own(conn, tools.messages, chats, {member.person_id: member.name for member in cfg.members})
    return Arounds(own, tools.days, tools.knowledge, ZoneInfo(cfg.timezone)).make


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
    """2026-12-18: each reminder message in the model's words, written by a turn as it fires, beside the
    reader's units; while the gate is shut or Core holds the host, the template goes at once."""
    assert cfg.host is not None
    adapter = host.adapter
    layout = reference.layout_of(cfg)

    async def delete(key: str) -> bool:
        return await asyncio.to_thread(sessions.delete_one, _session_call(cfg), layout, key)

    key = adapter.turns.say_key  # #494: on the recipient's agent
    launch = JobLauncher(adapter.turns, host.queue, _agent_rpc(cfg), lambda: adapter.boots.boot_id, events, key=key)
    voice = ReminderVoice(conn, host.queue, reminders, launch, delete, _open_to_jobs(host), events, key=key)
    reminders.words, reminders.words_wake = True, voice.wake.set
    host.queue.reminder_text, adapter.voice = reminders.words_text, voice
    return voice


@dataclass
class RoundsParts:
    """What of the rounds the owner's card, a person's turn and their presses need (`_modules`)."""

    people: RoundsPeople
    mine: Mine
    pressed: Callable[[sqlite3.Row, str | None], bool]
    loops: list[tuple[str, Loop]]


def _rounds(
    cfg: Config, conn: sqlite3.Connection, host: HostParts | None, week: Week, outbox: Outbox, events: EventLog
) -> RoundsParts | None:
    """#638: the steps of the rounds, as units of the reader, and the lane of the one that a look waits for. The first
    loop queues the night's runs, the second the rounds, and sends what they found. The modules join it with the hub
    (`_modules`). All of it is there for everybody, and does nothing for who has not turned it on; none where nobody
    reads in the background or keeps the days' notes."""
    from .host.round_tools import ROUND_TOOLS

    if host is None or host.reader is None or host.tools.days is None:
        return None
    zone, gateway, tools = ZoneInfo(cfg.timezone), _own_gateway(cfg), host.tools
    messages, days = tools.messages, tools.days
    assert messages is not None
    assert days is not None
    assert tools.knowledge is not None
    own = Own(
        conn,
        messages,
        {member.person_id: member.telegram_id for member in cfg.members},
        {member.person_id: member.name for member in cfg.members},
    )
    limit = Limit(lambda: gatewaycall.call(gateway, "usage.status", {}, seconds=LIMIT_CALL_SECONDS))
    words = When(own, days, zone, limit.used, events)
    pictures = RoundPictures(own, days, week, zone, town=cfg.rounds_town)
    picking = Picking(pictures, words.words, events)
    reader, adapter, supervisor = host.reader, host.adapter, host.supervisor

    def people(person: str) -> set[str] | None:
        others = _other_names(adapter)
        return None if others is None else known_people(own, person, {*own.names.values(), *others})

    def boot() -> str | None:
        return adapter.boots.boot_id

    spent = ModuleStore(conn, cfg.modules_dir, cfg.module_keys_dir).run_bytes
    marks = Marks(conn, people, spent, addresses=functools.partial(known_addresses, own))
    clean = Clean(
        conn,
        marks,
        pictures,
        host.queue,
        JobLauncher(adapter.turns, host.queue, _agent_rpc(cfg), boot, events, key=clean_key),
        *_deleting(cfg, sessions.CLEAN_SESSIONS),
        _open_to_jobs(host),
        events,
        paused=lambda: supervisor.paused,
        boot=boot,
    )
    look = Look(picking, Box(tools, pictures, marks), None, clean, events, searches=adapter.searches,
                searchers=adapter.searchers, wake=reader.wake.set, quiet=cfg.quiet_hours,
                language=LANGUAGES.get(cfg.locale.code, "English"),
                web_title=cfg.locale.text("rounds_search"))  # fmt: skip
    clock = Clock(conn, own.members, zone, cfg.quiet_hours, limit.used, events, again=look.again)
    look.against = clock.against  # before one that could not start is tried again
    look.sending = Sending(conn, outbox, cfg.locale, own.members, zone, cfg.quiet_hours, look.still,
                           look.town, tools.knowledge, events)  # fmt: skip
    if tools.reactions is not None:  # #1255
        tools.reactions.on_find = look.sending.buttons.reacted
    steps = Steps(picking, words, look)
    reader.steps = tools.steps = steps
    tools.tools |= {tool.name: tool for tool in ROUND_TOOLS}
    host.queue.step_text = steps.text
    adapter.turns.is_round, adapter.turns.is_clean = steps.is_step, steps.is_clean
    people_of = RoundsPeople(
        conn, outbox, cfg.locale, own.members, own.names,
        next(one.person_id for one in cfg.members if one.role == "owner"), zone, cfg.quiet_hours,
        events, sees=look.sees,
    )  # fmt: skip
    tools.finds = Forgotten(conn, look.still, events)
    going = functools.partial(keep, clock, look.sending, people_of, tools.finds, reader.wake.set)
    mine = Mine(
        people_of, look, _own_words(cfg, conn, host), functools.partial(read_a_stranger, conn), tools.finds.sweep
    )
    loops: list[tuple[str, Loop]] = [
        ("when_words", words.run),
        ("rounds", going),
        ("round_clean", clean.run),
        ("round_clean_sessions", clean.run_cleaning),
    ]
    return RoundsParts(people_of, mine, look.sending.buttons.pressed, loops)


def _file_turns(
    cfg: Config, conn: sqlite3.Connection, host: HostParts, journal: InboundJournal, events: EventLog
) -> FileTurns:
    """Core starts the turn of a member's files once they are read, through the gateway's
    agent RPC, as its replay does."""
    supervisor, adapter = host.supervisor, host.adapter

    def ready() -> bool:
        gate = supervisor.channel
        return supervisor.answers and gate is not None and gate.is_open

    return FileTurns(
        conn, host.queue, adapter.turns, journal, _turn_rpc(cfg, adapter), events, ready,
        lambda: adapter.boots.boot_id,
        holding=lambda: supervisor.paused, zone=ZoneInfo(cfg.timezone),
    )  # fmt: skip


def _slow_sends(
    cfg: Config, events: EventLog, health: Health, outbox: Outbox, service_outbox: Outbox | None, host: HostParts | None
) -> SlowSends:
    """#999: the family bot's sends, by whoever makes them. The service bot is another one, on Telegram's own server."""
    slow = SlowSends(events)
    health.telegram_slow = lambda: slow.shown
    outbox.slow = slow
    if service_outbox is not None and cfg.service_in_family:
        service_outbox.slow = slow
    if host is not None:
        host.adapter.slow = slow
    return slow


def _workspaces(
    cfg: Config, conn: sqlite3.Connection, turns: TurnRegistry, alerts: Alerts, events: EventLog
) -> Workspaces:
    """#969: every agent's workspace, looked after while the gateway runs."""
    layout, by_chat = reference.layout_of(cfg), turns.agents.by_chat
    cores = (MAIN, ROUNDS_AGENT)
    folders = {agent: reference.agent_workspace(layout, agent) for agent in (*cores, *by_chat.values())}
    people = {by_chat[m.telegram_id]: m.name for m in cfg.members if m.telegram_id in by_chat}
    return Workspaces(conn, turns, folders, people, alerts, events)


def _ledger_parts(
    cfg: Config, host: HostParts | None
) -> tuple[Callable[[], str | None], Callable[[str], Awaitable[sessions.Begun]] | None]:
    """The gateway's boot now, and the reset of a session whose cut turn OpenClaw gave up (1b-2b)."""
    if cfg.host is None or host is None:
        return (lambda: None), None
    layout, adapter = reference.layout_of(cfg), host.adapter

    async def reset(key: str) -> sessions.Begun:  # one that is gone has no cut turn any more: no failure
        return await asyncio.to_thread(sessions.begin_anew, _session_call(cfg), layout, key, topics=False)

    return (lambda: adapter.boots.boot_id), reset


def _each(*calls: Callable[..., object]) -> Callable[..., None]:
    """These calls in order, as one. Once OpenClaw sent the model's answer to a person's message: the quick answers'
    buttons on it (1b-8), then Core's lines and cards for that message alone under it (#541); once its run ended with
    perhaps no answer, those lines and cards soon (#548)."""

    def told(*args: int | None) -> None:
        for call in calls:  # one that fails holds no other: what it kept goes by its own loop's fallback
            try:
                call(*args)
            except Exception:
                log.exception("a turn's follow-up failed")

    return told


def _agent_probes(
    cfg: Config, events: EventLog
) -> tuple[Callable[[str, float], Awaitable[dict[str, object]]], Callable[[str], Awaitable[bool]]]:
    """One run of the gate's probe on its own session (deliver: false), and the session's forget."""
    assert cfg.host is not None
    layout, gateway = reference.layout_of(cfg), _own_gateway(cfg)

    running: set[str] = set()

    async def probe(key: str, budget: float) -> dict[str, object]:
        text = MODEL_PROBE_TEXT if ":klepa-modelprobe:" in key else PROBE_TEXT
        params = {"message": text, "sessionKey": key, "deliver": False, "idempotencyKey": key.rsplit(":", 1)[-1]}
        running.add(key)
        try:
            seconds = budget + PROBE_EXTRA_SECONDS
            return await gatewaycall.call(gateway, "agent", params, seconds=seconds, expect_final=True)
        except gatewaycall.GatewayCallError as exc:
            if not exc.sent:  # the gate only sees that no turn came: a refused token, or no gateway, is told here
                events.log("probe_not_sent", {"code": exc.code})
            raise
        finally:
            running.discard(key)

    async def forget(key: str) -> bool:
        """Deleted, not reset: a reset would make the probe's session again. With it every one an earlier gate left: one
        that ends early leaves its run to the gateway, which may keep the session, or make it, after the delete."""
        call = _session_call(cfg)
        again = sessions.DELETE_AGAIN_SECONDS  # its run has only just ended
        gone = await asyncio.to_thread(sessions.delete_one, call, layout, key, again=again)
        # `running` itself and no copy: a probe that begins while the gateway lists them is in it by then
        return await asyncio.to_thread(sessions.delete_probes, call, layout, running) and gone

    return probe, forget


def _memory_search(cfg: Config, alerts: Any) -> bool:
    """#494 part C (spec 5.4): False, and the owner told, when Core's own gateway lacks the local search's
    files: a member's memory search is then keyword-only. The alert's period keeps restarts from repeating it."""
    assert cfg.host is not None
    if memoryassets.ready(cfg.host.runtime_dir) is not None:
        return True
    alerts.raise_("memory_search_degraded", command=cfg.locale.command, config=str(cfg.locale.config_path))
    return False


def _web_search(cfg: Config, alerts: Any) -> None:
    """#63: people are named for web search and there is no key: Core runs without it, and the owner is told."""
    if cfg.web_search and not cfg.searchers:
        alerts.raise_("web_search_no_key", command=cfg.locale.command, config=str(cfg.locale.config_path))


def _gateway(cfg: Config, *, indexes: Mapping[str, int] | None = None) -> tuple[Expectations, GatewayControl]:
    """Core's own gateway under launchd, held to the reference table (spec 4.6, 7.1). `indexes`: the members' stand-in
    indexes Core just stored, for their agents (#494); else the ones stored before, read without writing."""
    assert cfg.host is not None
    if cfg.host.model is None:
        if cfg.instance is None:  # setup serves named installs only
            raise ConfigError(f"host.model is not chosen; the account offers these:\n{cfg.locale.run('host models')}")
        pick = f"{cfg.locale.command} setup --instance {cfg.instance} --from model"
        raise ConfigError(f"host.model is not chosen; pick one the account offers:\n{pick}")
    layout = reference.layout_of(cfg)
    if indexes is None:
        indexes = standins.stored(cfg.core_db_path)
    table = reference.table(reference.settings_of(cfg, indexes=indexes), layout)
    control = LaunchdGateway(
        Runtime(cfg.host.runtime_dir), layout, table, cfg.host.gateway_port, channel_token=cfg.channel_token_path,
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


def _forget_chat(cfg: Config) -> Callable[[str], Awaitable[sessions.Begun]]:
    """Begin a person's chat anew, by its id, its topics' sessions too (1b-7a, F5)."""
    assert cfg.host is not None
    layout = reference.layout_of(cfg)

    async def forget(key: str) -> sessions.Begun:
        return await asyncio.to_thread(sessions.begin_anew, _session_call(cfg), layout, key)

    return forget


def _repairs(
    cfg: Config, host: HostParts, conn: sqlite3.Connection, events: EventLog, alerts: Alerts, reset: ForgetReset
) -> Repairs:
    """#815: a conversation the model's provider refuses is begun anew, one session of it, never beside a reset."""
    layout, adapter = reference.layout_of(cfg), host.adapter
    assert adapter.replay is not None

    async def begin(key: str) -> sessions.Begun:
        return await asyncio.to_thread(sessions.begin_anew, _session_call(cfg), layout, key, topics=False)

    def session(row: sqlite3.Row) -> str:  # the one a person's message runs on: the chat's own, or its topic's
        return adapter.turns.agents.person_key(int(row["chat_id"]), adapter.files.intake_thread(row))

    made = adapter.repairs = Repairs(conn, adapter.turns, reset.repaired(begin), session, events, alerts=alerts)
    adapter.replay.repairing = made.repairing
    reset.told = made.begun_anew
    return made


def _remake_chat(cfg: Config) -> Callable[[str, Collection[str], bool], Awaitable[sessions.Begun]]:
    """#766: the sessions of a person's chat that a gateway call created, `made`, become theirs again; with `others` the
    rest begins anew too."""
    assert cfg.host is not None
    layout = reference.layout_of(cfg)

    async def remake(key: str, made: Collection[str], others: bool) -> sessions.Begun:
        return await asyncio.to_thread(sessions.begin_anew, _session_call(cfg), layout, key, remake=made, others=others)

    return remake


def _gateway_made(cfg: Config) -> Callable[[], Awaitable[set[str]]]:
    async def made() -> set[str]:
        return await asyncio.to_thread(sessions.gateway_made_keys, _session_call(cfg))

    return made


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
    adapter = host.adapter
    host.reader = adapter.reader = Reader(
        conn,
        host.queue,
        host.supervisor,
        _job_reset(cfg),
        # Core starts each unit as a job of the agent RPC (v3 phase 1b-4)
        JobLauncher(
            adapter.turns,
            host.queue,
            _agent_rpc(cfg),
            lambda: adapter.boots.boot_id,
            events,
            key=adapter.turns.job_session,
        ),
        events,
        alerts=alerts,
        album_quiet=cfg.album_quiet_seconds,
        archive_per_hour=cfg.archive_per_hour,  # #419
    )
    host.reader.failing = adapter.failing
    host.reader.limited = lambda: host.supervisor.limit.on
    host.reader.forgetting, host.reader.days = host.tools.forgetting, host.tools.days
    host.reader.knowledge = host.tools.knowledge  # stage 3b: a new text version retires older extracted facts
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
        cfg.locale,
        events,
        jobs=None if processing is None else processing.jobs,
        stop_reading=None if processing is None or not workers else processing.stop_reading,
        background=host.reader is not None,
    )

    def ended() -> None:  # a job ended: its batch may make a draft, go to the host, have its interim answer edited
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
    """Each member's Telegram id and the session key of their chat in Core's own gateway: OpenClaw keys it by the
    chat's id (1b-7a, F5), on each member's own agent (#494)."""
    agents = host.adapter.turns.agents
    return {m.person_id: (m.telegram_id, agents.person_key(m.telegram_id)) for m in cfg.members}


def _restore_forget(
    cfg: Config, host: HostParts, conn: sqlite3.Connection, events: EventLog, reset: ForgetReset
) -> sessions.RestoreForget:
    """After a restore, Core's own gateway forgets people's sessions before any of their messages is served. One chat
    alone waits while its talk begins anew after a forget (#627)."""
    forget = sessions.RestoreForget(
        conn, _member_sessions(cfg, host), reset.put_away(_forget_chat(cfg)), events, ready=host.supervisor.may_release
    )
    reset.ready = lambda: host.supervisor.may_release() and not forget.pending()
    repairs = host.adapter.repairs
    assert repairs is not None

    def held(chat: int | None) -> bool:
        """Every reason a chat's messages wait for its conversation: whoever starts a turn asks here, and only here."""
        return forget.pending() or (chat is not None and (reset.holds(chat) or repairs.repairing(chat)))

    host.queue.held = held
    host.supervisor.channel_waits = forget.before_channel
    assert host.tools.forgetting is not None
    host.tools.forgetting.held = forget.pending  # what was to be forgotten is looked for once the talks begin anew
    return forget


def _forget_reset(
    cfg: Config, host: HostParts, journal: InboundJournal, events: EventLog, alerts: Alerts
) -> ForgetReset:
    """#627: after a forget each member's talk begins anew in Core's own gateway, at its next quiet hour."""
    assert cfg.host is not None
    replay = host.adapter.replay
    assert host.tools.forgetting is not None
    assert replay is not None
    layout, agents = reference.layout_of(cfg), host.adapter.turns.agents

    async def listed() -> list[str] | None:
        try:
            return await asyncio.to_thread(sessions.listed_keys, _session_call(cfg))
        except (HostRuntimeError, OSError):
            return None

    async def reset(key: str) -> bool:
        return await asyncio.to_thread(sessions.reset, _session_call(cfg), layout, key)

    made = ForgetReset(
        host.tools.forgetting,
        {agent: (chat, agents.person_key(chat)) for chat, agent in agents.by_chat.items()},
        listed,
        reset,
        events,
        ready=host.supervisor.may_release,
        busy=host.adapter.notes_busy,
        boot=lambda: host.adapter.boots.boot_id,
        release=replay.release,
        alerts=alerts,
        wake=(lambda: None) if host.reader is None else host.reader.wake.set,
    )
    made.expect(agents.talks(functools.partial(threads_of, journal.conn)))
    assert host.adapter.intake is not None
    host.adapter.intake.begun = made.begun  # what OpenClaw looked up before a reset is not for the new talk (#859)
    return made


def _main_prune(cfg: Config, host: HostParts, conn: sqlite3.Connection, events: EventLog) -> sessions.MainPrune | None:
    """#494: once members have agents of their own, people's sessions left on Core's own gateway's main go, once."""
    assert cfg.host is not None
    if not host.adapter.turns.agents.by_chat:
        return None
    layout = reference.layout_of(cfg)

    async def prune() -> bool:
        return await asyncio.to_thread(sessions.prune_person_sessions, _session_call(cfg), layout)

    return sessions.MainPrune(conn, prune, events, ready=host.supervisor.may_release)


RETENTION_AT = dt_time(4, 45)  # local: after the snapshot (03:30) and the sessions' pruning (04:15)


async def _voice_retention(cfg: Config, store: EvidenceStore, alerts: Alerts, day: str) -> None:
    """#392: the day's removal of voice notes' audio past `[retention] voice_days`; and of old web searches (#63) and
    modules' calls (#635)."""
    events = store.events
    ModuleStore(store.conn, cfg.modules_dir, cfg.module_keys_dir).forget_old()
    link.forget_old(store.conn, now=time.time())
    forget_old_looks(store.conn, now=time.time())
    rounds_store.forget_old(store.conn, time.time())
    watch_store.forget_old(store.conn, time.time())
    forget_old_reactions(store.conn, time.time())
    WebSearches(store.conn, events, zone=ZoneInfo(cfg.timezone)).forget_old()
    removed = await retention.remove_expired(
        store.conn, incoming_dir=store.incoming_dir, documents=store.documents, key=store.key,
        voice_days=cfg.retention.voice_days, events=events, now=time.time(),
        alert=lambda **fields: alerts.raise_("voice_no_transcript", **fields),
    )  # fmt: skip
    if removed.count or removed.skipped or removed.alerted:
        events.log("voice_retention", {"day": day, "removed": removed.count, "skipped": removed.skipped,
                                       "alerted": removed.alerted})  # fmt: skip


def _gate_of(host: HostParts | None) -> Callable[[], str | None]:
    """The gateway's gate for the watchdog's brief: what an upgrade waits for. None without a host. While the owner's
    Pause lasts the gate waits for Resume, and a gateway that is well counts as one that passed it (#842). It says so in
    the word an older version's upgrade knows."""
    if host is None:
        return lambda: None
    supervisor = host.supervisor
    return lambda: GatewayState.RUNNING.value if supervisor.well_while_paused() else supervisor.state.value


def _failure_of(host: HostParts | None) -> Callable[[], str | None]:
    """Why its gateway failed last, for the same brief."""
    if host is None:
        return lambda: None
    supervisor = host.supervisor
    return lambda: supervisor.last_failure


def _daily_jobs(
    cfg: Config,
    backups: Backups,
    service_bot: ServiceBot | None,
    host: HostParts | None = None,
    conn: sqlite3.Connection | None = None,
    *,
    full_path: FullPath | None = None,
    forget_reset: ForgetReset | None = None,
) -> list[DailyJob]:
    jobs: list[DailyJob] = []
    if cfg.snapshot_at is not None:
        jobs.append(DailyJob("snapshot", cfg.snapshot_at, backups.daily))
    if cfg.daily_line_at is not None and service_bot is not None:
        jobs.append(DailyJob("daily_line", cfg.daily_line_at, service_bot.send_daily_line))
    if cfg.release_check_at is not None and service_bot is not None:
        jobs.append(DailyJob("release_check", cfg.release_check_at, service_bot.check_releases))
    if host is not None and conn is not None and forget_reset is not None:  # with or without a reader (#93)
        agents, keeps = host.adapter.turns.agents, forget_reset.forgetting.keeps
        pruner = sessions.SessionPruner(
            conn, _member_sessions(cfg, host), forget_reset.put_away(_forget_chat(cfg)), cfg.timezone, EventLog(conn),
            ready=host.supervisor.may_release, made=_gateway_made(cfg), remake=forget_reset.remade(_remake_chat(cfg)),
            keeps=lambda person: keeps(agents.by_person.get(person, MAIN)), readable=host.queue.readable,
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
        repairs: Repairs | None = None
        try:
            events = EventLog(conn)
            crashed = _stopped_unexpectedly(conn)
            # #635: a killed Core's modules are not Core's children any more; first, before a restore's hold too
            if left := await asyncio.to_thread(end_leftovers, cfg.modules_dir / RUNNING):
                events.log("module_leftovers_ended", {"count": left})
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
                        tell_unbound(cfg, conn, outbox, events, time.time())  # #903
                    service_outbox.recover()
                elif cfg.service_token_file is not None and not cfg.service_in_family:
                    tell_dead(cfg, outbox, events, _no_token_why(cfg), time.time())  # #228
                alerts = Alerts(conn, service_outbox, events, cfg, documents_grace=documents_grace)
                outbox.on_blocked = functools.partial(_member_blocked, cfg, alerts)
                topics = await _topics(cfg, journal, api, alerts, events)
                held = restore.pending_report(conn)
                if held is not None:  # stage 4c part 4B: after a restore Core holds until the owner leaves it
                    return await _restore_hold(
                        cfg, conn, journal, store, api, outbox, service_api, service_outbox, documents, alerts, events,
                        held, stop, copy_interval=copy_interval, retry_seconds=retry_seconds,
                    )  # fmt: skip
                keeping.tell_lost(  # #1120: once by the outbox's key; not in the hold
                    conn,
                    outbox,
                    {member.person_id: member.telegram_id for member in cfg.members},
                    cfg.locale,
                    ZoneInfo(cfg.timezone),
                )
                processing = _processing(cfg, conn, alerts, events)  # first: the host's tools learn what is read
                readable = frozenset if processing is None else processing.readable
                try:
                    host = _host(cfg, conn, journal, api, outbox, alerts, events, token, host_timing, readable)
                except (KeyFileError, OSError, ValueError) as exc:
                    # Broken host secrets turn the host off. OpenClaw does not run, so messages wait at Telegram.
                    events.log("host_off", {"error": type(exc).__name__})
                    log.warning("the host is off: %s", type(exc).__name__)
                    alerts.raise_("host_failed", reason=f"secrets:{type(exc).__name__}")
                    host = None
                supervisor = None if host is None else host.supervisor
                health = Health(cfg, conn, journal, host_state=None if supervisor is None else supervisor.describe)
                slow = _slow_sends(cfg, events, health, outbox, service_outbox, host)
                service_bot: ServiceBot | None = None
                if service_api is not None and service_outbox is not None:
                    probe = functools.partial(check_documents, documents)
                    service_bot = ServiceBot(
                        cfg, service_api, conn, service_outbox, health, events, probe=probe, supervisor=supervisor
                    )
                    alerts.with_resume = service_bot.queue_with_resume
                    service_bot.on_upgrade = _start_upgrade(cfg)
                    service_bot.family = None if cfg.service_in_family else outbox  # #228
                    # one-bot mode: OpenClaw answers each press's callback (#319); in a restore hold Core does
                    service_bot.channel = cfg.service_in_family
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
                batcher = ReceiptBatcher(journal, cfg.batch_window_seconds, host=None if host is None else host.queue)
                drafts = _drafts(conn, host, processing, outbox, store, cfg, events, alerts)
                attachments = _attachments(conn, host, processing, outbox, cfg, events, drafts)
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
                if host is not None:
                    gatekeeper.channel_files = cfg.channel_files_dir  # 1b-5: the files Core takes from OpenClaw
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
                    host.adapter.replay.topics = topics  # #719: an answer to a message of a deleted tab
                    host.adapter.intake.pressed = host.adapter.replay.press  # 1b-8 (#350): a quick answer at once
                    host.adapter.intake.running_time = host.adapter.replay.running_time
                    host.adapter.intake.before = host.adapter.replay.before  # #818: behind what waits already
                    host.adapter.intake.agents = host.adapter.turns.agents
                    host.adapter.intake.updates = _raw_updates(cfg)  # #353, #364: a file's own name and size
                    host.adapter.intake.received = _received_at(cfg)  # #859
                    host.adapter.intake.album = _raw_album(cfg)  # #388, #560: and an album's parts
                    host.adapter.intake.later = _raw_later(cfg)  # #728: a file on its way behind its comment
                    files = _file_turns(cfg, conn, host, journal, events)  # 1b-5: and its files' turns
                    host.adapter.files = files  # by its own name here, so that the type check sees what is set
                    files.place = host.adapter.replay.place
                    files.release = host.adapter.replay.press  # #718: a question asked in the other place
                    files.waits = functools.partial(host.adapter.intake.waits_for_files, started=True)
                    files.is_comment = host.adapter.intake.is_comment  # #728: not with a file before it
                    files.later_file = host.adapter.intake.waits_for_later_file  # #733
                    host.adapter.intake.starting = files.starting
                    host.adapter.intake.boot = host.adapter.replay.boot
                    host_layout = reference.layout_of(cfg)
                    host.adapter.masks = Masks(  # 1b-6: what the provider never sees; #494: stable indexes
                        cfg.members,
                        api,
                        events,
                        alerts=alerts,
                        conn=conn,
                        roots=(host_layout.state_dir, host_layout.host_dir),
                    )
                if cfg.service_in_family and service_bot is not None:
                    gatekeeper.service = service_bot.handle
                full_path = None
                if processing is not None and cfg.full_path_at is not None:
                    owner = next(member.person_id for member in cfg.members if member.role == "owner")
                    full_path = FullPath(
                        conn, processing.jobs, cfg.incoming_dir, events, alerts, owner, locale=cfg.locale
                    )
                forget_reset = None if host is None else _forget_reset(cfg, host, journal, events, alerts)
                if host is not None and forget_reset is not None:
                    repairs = _repairs(cfg, host, conn, events, alerts, forget_reset)
                daily = _daily_jobs(
                    cfg, backups, service_bot, host, conn, full_path=full_path, forget_reset=forget_reset
                )
                scheduler = Scheduler(conn, cfg.timezone, daily, events)
                scheduler.jobs.append(  # #392: a voice note's audio goes after its days; its transcript stays
                    DailyJob("voice_retention", RETENTION_AT, functools.partial(_voice_retention, cfg, store, alerts))
                )
                if host is not None:
                    host.tools.voice_days = cfg.retention.voice_days
                    if host.tools.knowledge is not None:  # #1126
                        begin_values = functools.partial(next_value.on_day, host.tools.knowledge)
                        scheduler.jobs.append(DailyJob("next_values", next_value.BEGIN_AT, begin_values))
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
                    conn,
                    outbox,
                    cfg.locale,
                    {member.person_id: member for member in cfg.members},
                    reminders,
                    events,
                    alerts=alerts,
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
                scheduler.jobs.append(DailyJob("week_summary", WEEK_AT, week.on_day))
                if host is not None:
                    week.around = _around(cfg, conn, host.tools)
                keeper = periods.Keeper(conn, ZoneInfo(cfg.timezone))  # schema 46: each bill's periods, 35 days ahead
                keeper.run_now()
                scheduler.jobs.append(DailyJob("periods", periods.ENSURE_AT, keeper.daily))
                scheduler.jobs.append(DailyJob("bill_nudges", NUDGE_AT, nudges.on_day))  # after the week's, at 09:00
                if host is not None:
                    if host.tools.reactions is not None:  # #1255: at the start, and each evening who still knows not
                        host.tools.reactions.tell()
                        scheduler.jobs.append(DailyJob("reactions_notice", NOTICE_AT, host.tools.reactions.on_day))
                    if host.reader is not None and host.tools.days is not None:  # #1031: a reader names the sentences
                        host.tools.days.begin()
                        scheduler.jobs.append(DailyJob("day_notes", DAY_AT, host.tools.days.on_day))
                        if cfg.day_notes_notice:
                            scheduler.jobs.append(DailyJob("day_notes_notice", NOTICE_AT, host.tools.days.tell))
                    host.queue.week_text, host.tools.week = week.turn_text, week
                    host.queue.nudge_text, host.tools.nudges = nudges.turn_text, nudges
                    if host.reader is not None:  # a reader writes it; without one Core's template goes at once
                        host.reader.week, week.turns = week, True
                        host.reader.nudges, nudges.turns = nudges, True
                if host is not None and host.reader is not None:  # bills PR 2a: what Klepa holds is filed
                    _filing_wiring(cfg, conn, scheduler, host.reader)
                    host.queue.files_records = True
                    names = {member.person_id: member.name for member in cfg.members}
                    host.queue.filing_text = lambda unit: filing.filing_text(
                        conn, unit, names, datetime.now(ZoneInfo(cfg.timezone)).date(), ZoneInfo(cfg.timezone)
                    )
                rounds_of = _rounds(cfg, conn, host, week, outbox, events)
                voice = None
                if host is not None and host.reader is not None:
                    voice = _voice(cfg, conn, host, reminders, events)  # 2026-12-18: reminders in the model's words
                if host is not None:
                    host.tools.reminders = reminders
                    if host.tools.knowledge is not None:  # bills PR 2a: a deadline's new date moves its item
                        host.tools.knowledge.date_changed = fact_moves.changed
                    # quick answers: buttons under the model's question, a press its person's message (2026-12-04)
                    answers = QuickAnswers(conn, outbox, host.queue)
                    host.tools.answers, host.queue.answered = answers, answers.withdraw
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
                    # once OpenClaw sent the answer: its buttons on it (#350), then Core's lines under it (#541)
                    answers.sent_after = functools.partial(read_last_sent, _openclaw_db(cfg))  # #383
                    host.adapter.answered_by = _each(answers.answered_by)
                    host.adapter.answer_sent = _each(reminders.say_now, workflow_buttons.say_now)
                    host.adapter.run_ended = _each(reminders.run_ended, workflow_buttons.run_ended)  # #548
                    if attachments is not None:
                        attachments.answers = answers
                        attachments.forgetting = host.tools.forgetting
                        attachments.workflow_buttons = workflow_buttons
                if attachments is not None:
                    attachments.reminders, attachments.fact_moves = reminders, fact_moves
                    attachments.notices = notices
                    attachments.nudges = nudges
                side_loops: list[tuple[str, Loop]] = [
                    (  # the own Bot API server, watched
                        "botapi_watch",
                        botapi.Watch(alerts, events, probe=functools.partial(botapi.probe, session, cfg, token)).run,
                    ),
                    ("documents_check", functools.partial(_check_documents_at_start, documents, alerts)),
                    ("scheduler", scheduler.run_forever),
                    ("snapshot_copy", backups.copy_forever),
                    ("reminders", reminders.run),
                    ("slow_sends", slow.run),
                    *([("reminder_voice", voice.run)] if voice is not None else []),
                    *([] if rounds_of is None else rounds_of.loops),
                    ("week", week.run),
                    ("filing_notices", notices.run),
                    ("bill_nudges", nudges.run),
                    ("topics_start", topics.keep_starting),  # returns at once when the start has answered
                    (
                        "beacon",
                        Beacon(
                            cfg,
                            conn,
                            events,
                            host_state=_gate_of(host),
                            host_reason=_failure_of(host),
                            paused=lambda: host is not None and host.supervisor.paused,
                            thread=_system_tab(cfg, topics),
                        ).run,
                    ),
                ]
                if service_bot is not None and service_outbox is not None:
                    side_loops += _service_loops(cfg, service_bot, service_outbox)
                    news = upgrade_job.News(cfg, conn, service_outbox, events)
                    news.with_resume = service_bot.queue_with_resume
                    card = _release_card(cfg, conn, service_bot, events, supervisor)
                    side_loops.append(("release_card", card.run))
                    new = card.news
                    if host is not None and host.reader is not None:  # #1148: the owner's reader says what is new
                        new.turns, new.limited = True, host.reader.limited
                        host.reader.news = host.tools.news = news.whatsnew = new
                        host.queue.news_text = new.turn_text
                    if supervisor is not None:
                        news.paused = functools.partial(getattr, supervisor, "paused")
                    side_loops.append(("upgrade_news", news.run))
                    if cfg.service_in_family:  # the System tab is there from the first start, with the status card
                        side_loops.append(("system_tab", _first_status(service_bot, topics)))
                search_setup: SearchSetup | None = None
                if host is not None:
                    side_loops += host.loops + loops_of_workflows
                    if service_bot is not None:
                        search_setup = _search_setup(
                            cfg, conn, host, outbox, service_bot, events, stop, session, topics
                        )
                    side_loops += _modules(
                        cfg,
                        conn,
                        host,
                        outbox,
                        service_bot,
                        alerts,
                        events,
                        attachments=attachments,
                        session=session,
                        readers=None if processing is None else processing.readers,
                        search=search_setup,
                        rounds_of=rounds_of,
                    )
                    if processing is not None and attachments is not None and host.tools.modules is not None:
                        side_loops += _papers(
                            cfg,
                            conn,
                            host,
                            host.tools.modules,
                            outbox,
                            events,
                            attachments,
                            gatekeeper,
                            store,
                            processing.jobs,
                        )
                    assert forget_reset is not None
                    restore_forget = _restore_forget(cfg, host, conn, events, forget_reset)
                    side_loops.append(("forget_reset", forget_reset.run))
                    if restore_forget.pending():
                        side_loops.append(("restore_sessions", restore_forget.run))
                    main_prune = _main_prune(cfg, host, conn, events)
                    if main_prune is not None and not main_prune.done():
                        side_loops.append(("main_sessions", main_prune.run))
                if host is not None:  # stage 4c: a person's message without an answer for ten minutes
                    adapter, gateway = host.adapter, host.supervisor
                    silence = Silence(conn, alerts, lambda: gateway.answers)
                    gateway.limit_words = LimitWords(conn, journal, host.queue, outbox, alerts, cfg.locale,
                                                     ZoneInfo(cfg.timezone), gateway.limit)  # fmt: skip
                    boot, begin = _ledger_parts(cfg, host)  # v3: a lost message is told to the person
                    alone = None if begin is None or forget_reset is None else forget_reset.alone(begin)
                    skipped = Skipped(conn, journal, outbox, cfg.locale, events, cfg.quiet_hours,
                                      ZoneInfo(cfg.timezone), adapter.turns.agents, host.queue.read_ended,
                                      boot, adapter.intake.goes_with_files)  # fmt: skip
                    host.supervisor.skip_old = skipped.at_resume
                    host.queue.wrote = skipped.wrote
                    skipped.settled = adapter.replay.window_over
                    adapter.replay.sweep_old = adapter.files.sweep_old = skipped.sweep
                    workspaces = _workspaces(cfg, conn, adapter.turns, alerts, events)
                    workspaces.at_start()
                    ledger = Ledger(conn, journal, outbox, cfg.locale, events, silence.running,
                                    boot=boot, reset=alone, waits=adapter.intake.waits_for_files,
                                    owes=adapter.replay.owes, gone=adapter.replay.gone,
                                    agents=adapter.turns.agents,
                                    ran=adapter.replay.running_time,
                                    mend=workspaces.mend,
                                    quiet=cfg.quiet_hours, zone=ZoneInfo(cfg.timezone))  # fmt: skip
                    side_loops += [
                        ("silence", silence.run),
                        ("ledger", ledger.run),
                        ("replay", adapter.replay.run),
                        ("file_turns", adapter.files.run),
                        ("channel_files", adapter.intake.run_files),
                        ("masks", adapter.masks.run),
                    ]
                    ingress = _ingress_watch(cfg, host, api, outbox, events)
                    if ingress is not None:  # #381: a big file is told while it downloads
                        side_loops.append(("ingress", ingress.run))
                    peek = _service_peek(cfg, host, api, journal, outbox, events, alerts)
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
                try:
                    async with asyncio.TaskGroup() as tasks:
                        if host is not None:
                            zone = reference.placeless_zone(cfg.timezone)
                            now = functools.partial(reference.placeless_zone, cfg.timezone)
                            zone_watch = tasks.create_task(watch_zone(zone, now, stop))
                        # Family intake: when it fails, Core stops and launchd starts it again. OpenClaw polls the
                        # family bot, and a second poller on one token would conflict.
                        if host is not None:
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
                if search_setup is not None and search_setup.restart:
                    restart = True  # #1238: the gateway learns who has web search, and of a new key
                    events.log("core_restart_for_search")
                events.log("core_stopped")
                return restart
        finally:
            if repairs is not None:
                await repairs.stop()
            journal.close()
            conn.close()
    finally:
        os.close(lock_fd)
