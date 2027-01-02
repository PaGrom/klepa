"""A lane of short runs of the model beside the reader's units: one at a time, each on a session of its own that goes
with it (#737, #638).

A turn waits in `ask` for what a run answers. The run's text is in memory alone; a background turn of the person's
reader peer gets it, whose one tool gives back one text, which the lane's owner checks. When the time of the one who
waits is over, the text is let go and the lane is free; what its run says later goes nowhere. Nothing of it survives
Core: a job of an earlier one finds no text, and its session is deleted, tried before the first new job."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from ..aio import until_stopped, wake_or_stop
from ..events import EventLog
from .queue import HostQueue
from .tools import ToolRefused

log = logging.getLogger(__name__)
LAUNCH_SECONDS = 60.0  # by then the gateway made the session of a launch whose answer did not come, or never will
TICK_SECONDS = 1.0
IDLE_SECONDS = 30.0
DELETE_WAIT_SECONDS = 2.0  # after a failed delete, doubled each time (host/voice.py)
DELETE_WAIT_MAX_SECONDS = 3600.0


@dataclass(eq=False)
class Asked:
    """What one run is given, and who waits for it."""

    person_id: str
    text: str = field(repr=False)  # what the run reads
    until: float
    result: asyncio.Future[tuple[str, str]] = field(repr=False)  # its text is in what a future shows of itself
    patient: bool = field(default=False, kw_only=True)  # nobody sits waiting: it goes after all others, and for them

    def end(self, ending: str, text: str = "") -> None:
        if not self.result.done():
            self.result.set_result((ending, text))


@dataclass
class _Job[A: Asked]:
    asked: A | None  # None: it ended, with a text or without, or nobody waits for it
    until: float  # by then the gateway ends its run, heard of or not
    patient: bool = False
    launching: bool = True  # the gateway has not answered: it may make the session yet
    over: bool = False  # its end was heard, or can be no more
    delete_at: float = 0.0
    delete_wait: float = DELETE_WAIT_SECONDS


class Lane[A: Asked]:
    """`key`: the session of a job, by its message; `used`: whether there may be sessions of an earlier Core."""

    def __init__(
        self,
        queue: HostQueue,
        launch: Callable[[int, int], Awaitable[bool | None]],  # the job's message, and its seconds
        delete_one: Callable[[str], Awaitable[bool]],
        delete_left: Callable[[Callable[[str], bool]], Awaitable[tuple[list[int], bool]]],  # but for its own
        running: Callable[[], bool],
        events: EventLog,
        *,
        key: Callable[[int], str],
        used: Callable[[], bool],
        has: Callable[[str], bool],
        paused: Callable[[], bool],
        boot: Callable[[], str | None],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.queue = queue
        self.launch = launch
        self.delete_one = delete_one
        self.delete_left = delete_left
        self.running = running
        self.events = events
        self.key = key
        self.used = used
        self.has = has
        self.paused = paused
        self.boot = boot
        self.clock = clock
        self.current: int | None = None  # the message of the job that is on
        self._waiting: list[A] = []
        self._jobs: dict[int, _Job[A]] = {}  # by the job's message, until its session is gone
        self._launches: set[asyncio.Task[None]] = set()
        self._tidy = False  # is what an earlier Core left gone?
        self._tried = False  # once: what cannot go holds nobody up
        self._tidy_at = 0.0
        self._tidy_wait = DELETE_WAIT_SECONDS
        self._wake = asyncio.Event()
        self._clean = asyncio.Event()

    async def ask(self, asked: A) -> tuple[str, str]:
        """How it ended, by its time at the latest, and what the run gave when that is "ok"; "later": its run was let
        go, as a person asks."""
        if not asked.patient:
            self._go_first()
        self._waiting.append(asked)
        self._wake.set()
        self._clean.set()
        try:
            await asyncio.wait({asked.result}, timeout=max(0.0, asked.until - self.clock()))
            return asked.result.result() if asked.result.done() else (self._stopped(asked.person_id) or "busy", "")
        finally:  # also when the turn was cut
            self._let_go(asked)

    def _go_first(self) -> None:
        for message, job in self._jobs.items():
            if job.patient and not job.over:  # also one that has answered, and talks on
                if job.asked is not None:
                    job.asked.end("later")
                    job.asked = None
                self._unheard(message, job)

    def _let_go(self, asked: A) -> None:
        """Nobody waits for it any more. Its run, if one is on, is ended by the gateway about now."""
        asked.result.cancel()  # nothing once it is done
        if asked in self._waiting:
            self._waiting.remove(asked)
        for message, job in self._jobs.items():
            if job.asked is asked:
                job.asked = None
                self._unheard(message, job)

    # --- what the job's turn asks ---

    def is_turn(self, host_message_id: int) -> bool:
        return host_message_id in self._jobs

    def person_of(self, host_message_id: int) -> str | None:
        """Whom the job reads for, while its text is still waited for."""
        job = self._jobs.get(host_message_id)
        return None if job is None or job.asked is None else job.asked.person_id

    def text(self, host_message_id: int) -> str | None:
        job = self._jobs.get(host_message_id)
        return None if job is None or job.asked is None else job.asked.text

    def waited(self, host_message_id: int) -> A:
        """What this job was given, while its text is still waited for; its turn is refused otherwise."""
        job = self._jobs.get(host_message_id)
        if job is not None and job.asked is not None and self._stopped(job.asked.person_id):
            self._without_text(job, ok=False)
        if job is None or job.asked is None:
            raise ToolRefused("this background turn is over", reason="link over")
        return job.asked

    def answered(self, host_message_id: int, ending: str, text: str) -> None:
        job = self._jobs[host_message_id]
        if job.asked is not None:
            asked, job.asked = job.asked, None
            asked.end(ending, text)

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
                busy = self._waiting or self.current is not None
                await wake_or_stop(self._wake, stop, TICK_SECONDS if busy else IDLE_SECONDS)
        finally:
            self.drop_launches()

    async def step(self) -> None:
        if self.current is not None and self.clock() > (job := self._jobs[self.current]).until:
            self._unheard(self.current, job)  # it gave its text, and the gateway died before its end
        for asked in list(self._waiting):
            if (ending := self._stopped(asked.person_id)) is not None:
                self._waiting.remove(asked)
                asked.end(ending)
        if self.current is None and (found := self._ready()) is not None:
            self._start(*found)
            await asyncio.sleep(0)

    def _ready(self) -> tuple[A, int] | None:
        """The first whose reader's peer is there; a patient one only when nobody else waits."""
        if not self._tried or not self.running() or self.boot() is None or not self.ready():
            return None
        peers = {space: peer for peer, space in self.queue.peers.reader_peers().items()}
        first = [asked for asked in self._waiting if not asked.patient]
        for asked in first or self._waiting:
            peer = peers.get(f"personal:{asked.person_id}")
            if peer is not None:
                return asked, peer
        return None

    def _start(self, asked: A, peer: int) -> None:
        message = self.queue.add_link(peer)
        job = _Job(asked, asked.until, asked.patient)
        self._jobs[message] = job  # before the launch: the job's hooks may come first
        self._waiting.remove(asked)
        self.current = message
        launch = asyncio.create_task(self._launched(message, job, max(1, int(asked.until - self.clock()))))
        self._launches.add(launch)  # beside the lane: an answer that does not come holds nobody up
        launch.add_done_callback(self._launches.discard)

    async def _launched(self, message: int, job: _Job[A], seconds: int) -> None:
        launched: bool | None = False
        try:
            launched = await self.launch(message, seconds)
        except Exception as exc:  # its words may hold the text
            log.warning("a run beside the reader did not start: %s", type(exc).__name__)
        finally:
            job.launching = False
            if launched and job.over:  # let go meanwhile, and only now it runs
                self._unheard(message, job)
            elif not launched:  # the gateway may take it yet, when only its answer was late
                job.delete_at = self.clock() + LAUNCH_SECONDS
                self._without_text(job, ok=False)
                self._over(message, job)

    def ready(self) -> bool:
        return True

    def drop_launches(self) -> None:
        for launch in self._launches:
            launch.cancel()

    def _stopped(self, person_id: str) -> str | None:
        """Why nothing may be asked for them now."""
        if self.paused():
            return "paused"
        return None if self.has(person_id) else "off"

    def _without_text(self, job: _Job[A], *, ok: bool) -> None:
        if job.asked is not None:
            asked, job.asked = job.asked, None
            asked.end(self._stopped(asked.person_id) or ("nothing" if ok else "busy"))

    def _unheard(self, message: int, job: _Job[A]) -> None:
        """Its end was not heard: the gateway ends the run by itself about now."""
        job.delete_at = max(job.delete_at, self.clock() + DELETE_WAIT_SECONDS)
        self._over(message, job)

    def _over(self, message: int, job: _Job[A]) -> None:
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
            busy = self._jobs or (not self._tried and self.used())
            await wake_or_stop(self._clean, stop, TICK_SECONDS if busy else IDLE_SECONDS)

    async def clean(self) -> None:
        await self._tidy_up()
        if self.running():
            await self._delete_sessions()

    async def _tidy_up(self) -> None:
        if self._tidy or not self.running() or self.clock() < self._tidy_at or not self.used():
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
        return any(key == self.key(message) for message in list(self._jobs))

    async def _delete_sessions(self) -> None:
        for message, job in list(self._jobs.items()):
            if not job.over or job.launching or self.clock() < job.delete_at:
                continue
            if await self.delete_one(self.key(message)):
                del self._jobs[message]
                self.queue.retire(message)
            else:
                job.delete_at = self.clock() + job.delete_wait
                job.delete_wait = min(job.delete_wait * 2, DELETE_WAIT_MAX_SECONDS)
