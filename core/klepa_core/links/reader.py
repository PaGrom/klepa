"""The runs of the model that read a page (#737): one at a time, each on a session of its own that goes with it.

A page a look brought waits here, in memory alone, until the turn that asked for it is over. Then a background turn of
the person's reader peer gets it, whose one tool gives back one text (`say`); Core checks the text, and `ended` hears of
each page once. Nothing of it survives Core: a job of an earlier one finds no page, and its session is deleted, tried
before the first new job. A turn's end is `host_run`'s word: that no run is live does not say that the answer is out."""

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
RUN_SECONDS = (
    60.0  # a job without its text by then is late; and so long a page waits for what a job needs (a host, a peer)
)
TURN_SECONDS = 600.0  # a turn that is not over by then lets its page go
TICK_SECONDS = 1.0
IDLE_SECONDS = 30.0
DELETE_WAIT_SECONDS = 2.0  # after a failed delete, doubled each time (host/voice.py)
DELETE_WAIT_MAX_SECONDS = 3600.0


@dataclass
class _Page:
    look_id: int
    person_id: str
    asked_row: int
    seen: Look = field(repr=False)
    question: str | None = field(repr=False)
    taken_at: float
    free_since: float | None = None  # since when its turn is over and no other's job is on

    @property
    def limit(self) -> int:
        return LIMIT_WITH_QUESTION if self.question else LIMIT

    @property
    def words(self) -> str:
        return "\n".join((self.seen.site, self.seen.title, self.seen.description, self.seen.text, self.question or ""))


@dataclass
class _Job:
    page: _Page | None  # None: it ended, with a text or without
    launched_at: float
    over: bool = False  # its end was heard, or can be no more
    delete_at: float = 0.0
    delete_wait: float = DELETE_WAIT_SECONDS


class LinkReader:
    def __init__(
        self,
        conn: sqlite3.Connection,
        queue: HostQueue,
        launch: Callable[[int], Awaitable[bool | None]],
        delete_one: Callable[[str], Awaitable[bool]],
        delete_left: Callable[[Collection[str]], Awaitable[tuple[list[int], bool]]],  # but for these keys
        running: Callable[[], bool],
        events: EventLog,
        *,
        has: Callable[[str], bool],
        paused: Callable[[], bool],
        boot: Callable[[], str | None],
        names: Callable[[], Collection[str] | None],  # None: not known yet, and then no job starts
        ended: Callable[[int, str, str], None],  # the look, how it ended, and the text when that is "ok"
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
        self.ended = ended
        self.clock = clock
        self.current: int | None = None  # the message of the job that is on
        self._pages: list[_Page] = []
        self._jobs: dict[int, _Job] = {}  # by the job's message, until its session is gone
        self._tidy = False  # is what an earlier Core left gone?
        self._tried = False  # once: what cannot go holds no page
        self._tidy_at = 0.0
        self._tidy_wait = DELETE_WAIT_SECONDS
        self._wake = asyncio.Event()

    def take(self, look_id: int, person_id: str, asked_row: int, seen: Look, question: str | None) -> None:
        self._pages.append(_Page(look_id, person_id, asked_row, seen, question, self.clock()))
        self._wake.set()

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
        if job is not None and job.page is not None and (self._stopped(job.page) or self._late(job)):
            self._without_text(job, ok=False)
        if job is None or job.page is None:
            raise ToolRefused("this background turn is over", reason="link over")
        page = job.page
        said = text
        if len(text) <= 4 * page.limit:  # what is taken out may make it shorter
            said = checked(text, names=self.names() or (), known=page.words)
        if len(said) > page.limit:
            raise ToolRefused(f"Too long: at most {page.limit} characters. Say it shorter.", reason="link long")
        self._end(job, "ok" if said else "nothing", said)

    def on_end(self, host_message_id: int, ok: bool) -> None:
        job = self._jobs.get(host_message_id)
        if job is None:
            return
        self._without_text(job, ok=ok)
        self._over(host_message_id, job)

    # --- the lane ---

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            self._wake.clear()
            await until_stopped(stop, self.step())
            busy = self._pages or self._jobs or (not self._tried and self._used())
            await wake_or_stop(self._wake, stop, TICK_SECONDS if busy else IDLE_SECONDS)

    async def step(self) -> None:
        if self.current is not None and self._late(job := self._jobs[self.current]):
            self._without_text(job, ok=False)
            self._over(self.current, job)  # the gateway ends it by itself about now
        await self._tidy_up()
        self._let_go()
        if self.current is None and (found := self._ready()) is not None:
            await self._start(*found)
        if self.running():
            await self._delete_sessions()

    def _used(self) -> bool:
        """Whether there was a look, by the rows kept: where nobody has links, the gateway is asked nothing."""
        return self.conn.execute("SELECT 1 FROM link_look LIMIT 1").fetchone() is not None

    async def _tidy_up(self) -> None:
        if self._tidy or not self.running() or self.clock() < self._tidy_at or not self._used():
            return
        left, self._tidy = await self.delete_left({link_key(message) for message in self._jobs})
        self._tried = True
        for message in left:
            self.queue.retire(message)
        self._tidy_at = self.clock() + self._tidy_wait
        self._tidy_wait = min(self._tidy_wait * 2, DELETE_WAIT_MAX_SECONDS)

    def _let_go(self) -> None:
        """The pages no job will read."""
        now = self.clock()
        for page in list(self._pages):
            if self._live(page.asked_row):  # also again: the turn is run once more
                page.free_since = None
            elif page.free_since is None:
                page.free_since = now
            if page.free_since is None:
                ending = "busy" if now - page.taken_at > TURN_SECONDS else None
            elif (ending := self._stopped(page)) is None:
                if not worth_reading(page.seen):
                    ending = "nothing"
                elif self.current is None and now - page.free_since > RUN_SECONDS:
                    ending = "busy"
            if ending is not None:
                self.ended(page.look_id, ending, "")  # first: what cannot be written now is told again
                self._pages.remove(page)

    def _live(self, row_id: int) -> bool:
        """Whether a turn on the message is still on. Without a gateway nobody can say; a run of an earlier boot is
        not: its end never comes."""
        boot = self.boot()
        if boot is None:
            return False  # `_ready` waits for one
        row = self.conn.execute(
            "SELECT 1 FROM host_run WHERE host_message_id = ? AND ended_at IS NULL AND boot_id = ? LIMIT 1",
            (row_id, boot),
        ).fetchone()
        return row is not None

    def _ready(self) -> tuple[_Page, int] | None:
        """The first page whose turn is over, and the peer that reads it."""
        if not self._tried or not self.running() or self.boot() is None or self.names() is None:
            return None
        peers = {space: peer for peer, space in self.queue.peers.reader_peers().items()}
        for page in self._pages:
            peer = peers.get(f"personal:{page.person_id}")
            if page.free_since is not None and peer is not None:
                return page, peer
        return None

    async def _start(self, page: _Page, peer: int) -> None:
        message = self.queue.add_link(peer)
        job = self._jobs[message] = _Job(page, self.clock())  # before the launch: the job's hooks may come first
        self._pages.remove(page)
        self.current = message
        launched: bool | None = False
        try:
            launched = await self.launch(message)
        except Exception as exc:  # its words may hold the page
            log.warning("a page's reader did not start: %s", type(exc).__name__)
        if not launched:  # the gateway may take it yet, when only its answer was late
            job.delete_at = self.clock() + RUN_SECONDS
            self._without_text(job, ok=False)
            self._over(message, job)

    def _stopped(self, page: _Page) -> str | None:
        """Why the page may not be read any more: the person is told nothing then."""
        if self.paused():
            return "paused"
        return None if self.has(page.person_id) else "off"

    def _late(self, job: _Job) -> bool:
        return self.clock() - job.launched_at > RUN_SECONDS

    def _without_text(self, job: _Job, *, ok: bool) -> None:
        if job.page is not None:
            self._end(job, self._stopped(job.page) or ("nothing" if ok else "busy"), "")

    def _end(self, job: _Job, ending: str, text: str) -> None:
        assert job.page is not None
        self.ended(job.page.look_id, ending, text)  # first: what cannot be written now is told again
        job.page = None

    def _over(self, message: int, job: _Job) -> None:
        job.over = True
        if self.current == message:
            self.current = None
            for page in self._pages:  # the time behind another's job does not count
                page.free_since = page.free_since and self.clock()
        self._wake.set()

    async def _delete_sessions(self) -> None:
        for message, job in list(self._jobs.items()):
            if not job.over or self.clock() < job.delete_at:
                continue
            if await self.delete_one(link_key(message)):
                del self._jobs[message]
                self.queue.retire(message)
            else:
                job.delete_at = self.clock() + job.delete_wait
                job.delete_wait = min(job.delete_wait * 2, DELETE_WAIT_MAX_SECONDS)
