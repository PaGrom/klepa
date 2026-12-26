"""The runs of the model that read a page (#737): one at a time, each on a session of its own that goes with it.

A turn of the person's waits in `read` for what a page says. The page is in memory alone; a background turn of the
person's reader peer gets it, whose one tool gives back one text (`say`), which Core checks. When the time of the one
who waits is over, the page is let go and the lane is free; what its run says later goes nowhere. Nothing of it survives
Core: a job of an earlier one finds no page, and its session is deleted, tried before the first new job."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field

from ..aio import until_stopped, wake_or_stop
from ..events import EventLog
from ..host.queue import HostQueue
from ..host.tools import ToolRefused
from ..host.turns import link_key
from .look import Look
from .sentence import LIMIT, LIMIT_WITH_QUESTION, checked, page_text, worth_reading

log = logging.getLogger(__name__)
LAUNCH_SECONDS = 60.0  # by then the gateway made the session of a launch whose answer did not come, or never will
TICK_SECONDS = 1.0
IDLE_SECONDS = 30.0
DELETE_WAIT_SECONDS = 2.0  # after a failed delete, doubled each time (host/voice.py)
DELETE_WAIT_MAX_SECONDS = 3600.0


@dataclass(eq=False)
class _Page:
    person_id: str
    seen: Look = field(repr=False)
    question: str | None = field(repr=False)
    until: float
    result: asyncio.Future[tuple[str, str]] = field(repr=False)  # its text is in what a future shows of itself

    @property
    def limit(self) -> int:
        return LIMIT_WITH_QUESTION if self.question else LIMIT

    @property
    def words(self) -> str:
        return "\n".join((self.seen.site, self.seen.title, self.seen.description, self.seen.text, self.question or ""))

    def end(self, ending: str, text: str = "") -> None:
        if not self.result.done():
            self.result.set_result((ending, text))


@dataclass
class _Job:
    page: _Page | None  # None: it ended, with a text or without, or nobody waits for it
    until: float  # by then the gateway ends its run, heard of or not
    launching: bool = True  # the gateway has not answered: it may make the session yet
    over: bool = False  # its end was heard, or can be no more
    delete_at: float = 0.0
    delete_wait: float = DELETE_WAIT_SECONDS


class LinkReader:
    def __init__(
        self,
        conn: sqlite3.Connection,
        queue: HostQueue,
        launch: Callable[[int, int], Awaitable[bool | None]],  # the job's message, and its seconds
        delete_one: Callable[[str], Awaitable[bool]],
        delete_left: Callable[[Callable[[str], bool]], Awaitable[tuple[list[int], bool]]],  # but for its own
        running: Callable[[], bool],
        events: EventLog,
        *,
        has: Callable[[str], bool],
        paused: Callable[[], bool],
        boot: Callable[[], str | None],
        names: Callable[[], Collection[str] | None],  # None: not known yet, and then no job starts
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn = conn
        self.queue = queue
        self.launch = launch
        self.delete_one = delete_one
        self.delete_left = delete_left
        self.running = running
        self.events = events
        self.has = has
        self.paused = paused
        self.boot = boot
        self.names = names
        self.clock = clock
        self.current: int | None = None  # the message of the job that is on
        self._pages: list[_Page] = []
        self._jobs: dict[int, _Job] = {}  # by the job's message, until its session is gone
        self._launches: set[asyncio.Task[None]] = set()
        self._tidy = False  # is what an earlier Core left gone?
        self._tried = False  # once: what cannot go holds no page
        self._tidy_at = 0.0
        self._tidy_wait = DELETE_WAIT_SECONDS
        self._wake = asyncio.Event()
        self._clean = asyncio.Event()

    async def read(
        self, look_id: int, person_id: str, seen: Look, question: str | None, until: float
    ) -> tuple[str, str]:
        """How the reading ended, by `until` at the latest, and what the page says when that is "ok"."""
        if (ending := self._stopped(person_id)) is not None:
            return ending, ""
        if not worth_reading(seen):
            return "nothing", ""
        page = _Page(person_id, seen, question, until, asyncio.get_running_loop().create_future())
        self._pages.append(page)
        self._wake.set()
        self._clean.set()
        try:
            await asyncio.wait({page.result}, timeout=max(0.0, until - self.clock()))
            return page.result.result() if page.result.done() else (self._stopped(person_id) or "busy", "")
        finally:  # also when the turn was cut
            self._let_go(page)

    def _let_go(self, page: _Page) -> None:
        """Nobody waits for the page any more. Its run, if one is on, is ended by the gateway about now."""
        page.result.cancel()  # nothing once it is done
        if page in self._pages:
            self._pages.remove(page)
        for message, job in self._jobs.items():
            if job.page is page:
                job.page = None
                self._unheard(message, job)

    # --- what the job's turn asks ---

    def is_turn(self, host_message_id: int) -> bool:
        return host_message_id in self._jobs

    def person_of(self, host_message_id: int) -> str | None:
        """Whom the job reads for, while its text is still waited for."""
        job = self._jobs.get(host_message_id)
        return None if job is None or job.page is None else job.page.person_id

    def text(self, host_message_id: int) -> str | None:
        job = self._jobs.get(host_message_id)
        return None if job is None or job.page is None else page_text(job.page.seen, job.page.question)

    def say(self, host_message_id: int, text: str) -> None:
        job = self._jobs.get(host_message_id)
        if job is not None and job.page is not None and self._stopped(job.page.person_id):
            self._without_text(job, ok=False)
        if job is None or job.page is None:
            raise ToolRefused("this background turn is over", reason="link over")
        page = job.page
        said = text
        if len(text) <= 4 * page.limit:  # what is taken out may make it shorter
            said = checked(text, names=self.names() or (), known=page.words)
        if len(said) > page.limit:
            raise ToolRefused(f"Too long: at most {page.limit} characters. Say it shorter.", reason="link long")
        job.page = None
        page.end("ok" if said else "nothing", said)

    def on_end(self, host_message_id: int, ok: bool) -> None:
        job = self._jobs.get(host_message_id)
        if job is None:
            return
        self._without_text(job, ok=ok)
        self._over(host_message_id, job)

    # --- the lane ---

    async def run(self, stop: asyncio.Event) -> None:
        try:
            while not stop.is_set():
                self._wake.clear()
                await self.step()
                busy = self._pages or self.current is not None
                await wake_or_stop(self._wake, stop, TICK_SECONDS if busy else IDLE_SECONDS)
        finally:
            self.drop_launches()

    async def step(self) -> None:
        if self.current is not None and self.clock() > (job := self._jobs[self.current]).until:
            self._unheard(self.current, job)  # it gave its text, and the gateway died before its end
        for page in list(self._pages):
            if (ending := self._stopped(page.person_id)) is not None:
                self._pages.remove(page)
                page.end(ending)
        if self.current is None and (found := self._ready()) is not None:
            self._start(*found)
            await asyncio.sleep(0)

    def _ready(self) -> tuple[_Page, int] | None:
        """The first page whose reader's peer is there."""
        if not self._tried or not self.running() or self.boot() is None or self.names() is None:
            return None
        peers = {space: peer for peer, space in self.queue.peers.reader_peers().items()}
        for page in self._pages:
            peer = peers.get(f"personal:{page.person_id}")
            if peer is not None:
                return page, peer
        return None

    def _start(self, page: _Page, peer: int) -> None:
        message = self.queue.add_link(peer)
        job = self._jobs[message] = _Job(page, page.until)  # before the launch: the job's hooks may come first
        self._pages.remove(page)
        self.current = message
        launch = asyncio.create_task(self._launched(message, job, max(1, int(page.until - self.clock()))))
        self._launches.add(launch)  # beside the lane: an answer that does not come holds nobody up
        launch.add_done_callback(self._launches.discard)

    async def _launched(self, message: int, job: _Job, seconds: int) -> None:
        launched: bool | None = False
        try:
            launched = await self.launch(message, seconds)
        except Exception as exc:  # its words may hold the page
            log.warning("a page's reader did not start: %s", type(exc).__name__)
        finally:
            job.launching = False
            if launched and job.over:  # let go meanwhile, and only now it runs
                self._unheard(message, job)
            elif not launched:  # the gateway may take it yet, when only its answer was late
                job.delete_at = self.clock() + LAUNCH_SECONDS
                self._without_text(job, ok=False)
                self._over(message, job)

    def drop_launches(self) -> None:
        for launch in self._launches:
            launch.cancel()

    def _stopped(self, person_id: str) -> str | None:
        """Why no page may be read for them now."""
        if self.paused():
            return "paused"
        return None if self.has(person_id) else "off"

    def _without_text(self, job: _Job, *, ok: bool) -> None:
        if job.page is not None:
            page, job.page = job.page, None
            page.end(self._stopped(page.person_id) or ("nothing" if ok else "busy"))

    def _unheard(self, message: int, job: _Job) -> None:
        """Its end was not heard: the gateway ends the run by itself about now."""
        job.delete_at = max(job.delete_at, self.clock() + DELETE_WAIT_SECONDS)
        self._over(message, job)

    def _over(self, message: int, job: _Job) -> None:
        job.over = True
        if self.current == message:
            self.current = None
        self._wake.set()
        self._clean.set()

    # --- what is left of the runs: beside the lane, as a delete takes its time ---

    async def run_cleaning(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            self._clean.clear()
            await until_stopped(stop, self.clean())
            busy = self._jobs or (not self._tried and self._used())
            await wake_or_stop(self._clean, stop, TICK_SECONDS if busy else IDLE_SECONDS)

    async def clean(self) -> None:
        await self._tidy_up()
        if self.running():
            await self._delete_sessions()

    def _used(self) -> bool:
        """Whether there was a look, by the rows kept: where nobody has links, the gateway is asked nothing."""
        return self.conn.execute("SELECT 1 FROM link_look LIMIT 1").fetchone() is not None

    async def _tidy_up(self) -> None:
        if self._tidy or not self.running() or self.clock() < self._tidy_at or not self._used():
            return
        left, self._tidy = await self.delete_left(self._is_own)
        self._tried = True
        self._wake.set()
        for message in left:
            self.queue.retire(message)
        self._tidy_at = self.clock() + self._tidy_wait
        self._tidy_wait = min(self._tidy_wait * 2, DELETE_WAIT_MAX_SECONDS)

    def _is_own(self, key: str) -> bool:
        """Asked for each session at its delete: a job may have begun since the sessions were listed."""
        return any(key == link_key(message) for message in list(self._jobs))

    async def _delete_sessions(self) -> None:
        for message, job in list(self._jobs.items()):
            if not job.over or job.launching or self.clock() < job.delete_at:
                continue
            if await self.delete_one(link_key(message)):
                del self._jobs[message]
                self.queue.retire(message)
            else:
                job.delete_at = self.clock() + job.delete_wait
                job.delete_wait = min(job.delete_wait * 2, DELETE_WAIT_MAX_SECONDS)
