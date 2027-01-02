"""The card of a new version says what it brings, before its button (#1267). The text is not on this Mac yet, so Core
fetches the release's changelog, checks it against the release's own sums, and takes only lines that keep to the
authors' rules, of the versions after this one, and for this family. The owner's reader words them (whatsnew.py).

The daily look waits for none of that: it leaves the release here, and the loop sends the card. In the quiet hours it
holds it. Who pressed "Check for updates" waits for the answer, so they get it at any hour and sooner."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import NamedTuple, Protocol
from zoneinfo import ZoneInfo

from . import __version__, changelog, releases
from .aio import sleep_or_stop, until_stopped
from .changelog import Line
from .config import Config
from .events import EventLog
from .recurrence import in_quiet_hours
from .releases import Release, newer
from .whatsnew import TOLD, WAIT_SECONDS, WhatsNew, check

log = logging.getLogger(__name__)
LOOK_EVERY = 5.0
POLL_SECONDS = 0.5
SLOW_SECONDS = 8.0  # after them who pressed hears that she is looking; the words mostly take six
ASKED_SECONDS = 60.0  # and after these the card goes without words: somebody waits for it


class NotesRefused(Exception):
    """The changelog of the release is not the one it was published with."""


class Told(NamedTuple):
    text: str | None  # the card; None: as it was before #1267, for nothing is known of the news
    news: bool = False  # it told them, or that there are none: not again after the upgrade
    lasting: bool = False  # as good as it gets: the next one who asks gets the same


def _keeps_to_the_rules(line: Line) -> bool:
    """Else nobody is shown it: no link, no command, plain English (whatsnew.check)."""
    try:
        check(line)
    except ValueError:
        return False
    return True


class Offer(Protocol):
    def __call__(self, release: Release, asked: str | None = None, told: Told | None = None) -> bool: ...


class ReleaseCard:
    def __init__(
        self,
        cfg: Config,
        news: WhatsNew,
        offer: Offer,
        events: EventLog,
        *,
        paused: Callable[[], bool] = lambda: False,
        busy: Callable[[], bool] = lambda: False,  # an upgrade runs
        get: Callable[[str], bytes] = releases._get,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.cfg, self.news, self.offer, self.events = cfg, news, offer, events
        self.paused, self.busy, self.get, self.clock = paused, busy, get, clock
        self.found: Release | None = None  # by the daily look, and its card did not go yet
        self._held_up: Release | None = None  # a daily card, while the owner who asked waits for the same
        self._owes = True  # news that are told after the upgrade in any case, whatever the card says
        self._lines: tuple[str, list[Line]] = ("", [])  # of the version that is worded, for this family
        self._worded: tuple[str, asyncio.Task[Told]] | None = None  # one at a time, and the last one

    # ---- who asks ----------------------------------------------------------------------------------------------------
    def take(self, release: Release) -> None:
        """The daily look found it: the loop sends its card."""
        if self.found is None or newer(release.version, self.found.version):
            self.found = release

    async def asked(self, release: Release, looking: Callable[[], object]) -> Told:
        """For the owner who pressed. The daily card that waits does not come too, unless this one fails (`answered`).
        Nobody waits on once an upgrade runs."""
        if self.found is not None and not newer(self.found.version, release.version):
            self._held_up, self.found = self.found, None
        task, now = self._words(release), asyncio.get_running_loop().time
        slow, end, said = now() + SLOW_SECONDS, now() + ASKED_SECONDS, False
        while not task.done() and not self.busy() and now() < end:
            if not said and now() >= slow:
                said = True
                looking()
            until = end if said else min(slow, end)
            await asyncio.wait({task}, timeout=min(1.0, max(0.0, until - now())))
        # cancelled: a newer version took its place, and who waits for this one still gets its card
        return task.result() if task.done() and not task.cancelled() else self._plain(release)

    def sent(self) -> None:
        """The card of who asked went."""
        self._held_up = None

    def answered(self) -> None:
        """Their question is over. When no card came of it, the daily one still waits."""
        if self._held_up is not None:
            self.take(self._held_up)
            self._held_up = None

    async def run(self, stop: asyncio.Event) -> None:
        try:
            while not stop.is_set():
                release = self.found
                if release is not None and not self._held(WAIT_SECONDS) and not self.busy():
                    task = self._words(release)
                    if await until_stopped(stop, asyncio.wait({task})) is None:
                        return
                    if self.found is not release or task.cancelled():
                        continue  # somebody asked, and has the card
                    if not self._held() and not self.busy():  # it may have taken longer than the wait
                        self.offer(release, told=task.result())
                        self.found = None
                await sleep_or_stop(stop, LOOK_EVERY)
        finally:
            if self._worded is not None:
                self._worded[1].cancel()
                await asyncio.wait({self._worded[1]})  # it gives up its turn, while the database is open

    def _held(self, ahead: float = 0.0) -> bool:
        """The card would come in the quiet hours, now or `ahead` from now, after the wait for its words. But where
        the look itself is set into them, that is the time it is meant for."""
        zone, quiet, look = ZoneInfo(self.cfg.timezone), self.cfg.quiet_hours, self.cfg.release_check_at
        now = datetime.fromtimestamp(self.clock(), zone)
        if look is not None and in_quiet_hours(now.replace(hour=look.hour, minute=look.minute), quiet, zone):
            return False
        return any(in_quiet_hours(now + timedelta(seconds=wait), quiet, zone) for wait in (0.0, ahead))

    # ---- what it says ------------------------------------------------------------------------------------------------
    def _words(self, release: Release) -> asyncio.Task[Told]:
        if self._worded is not None:
            version, task = self._worded
            over = task.done() and (task.cancelled() or not task.result().lasting)
            if version == release.version and not over:
                return task
            task.cancel()
        task = asyncio.create_task(self._compose(release))
        self._worded = (release.version, task)
        return task

    async def _compose(self, release: Release) -> Told:
        try:
            return await self._tell(release)
        except NotesRefused:
            self.events.log("release_notes_refused", {"version": release.version})
        except Exception as exc:  # the offer itself never fails by its news
            log.exception("what a new version brings could not be told")
            self.events.log("release_news_failed", {"version": release.version, "error": type(exc).__name__})
        return Told(None)

    async def _tell(self, release: Release) -> Told:
        try:
            lines = await asyncio.to_thread(self._fetch, release.version)
        except NotesRefused:
            raise
        except Exception as exc:  # the network, GitHub, its answer
            self.events.log("release_notes_unread", {"version": release.version, "error": type(exc).__name__})
            return self._plain(release)
        if lines is None:
            return self._plain(release)
        good = list(filter(_keeps_to_the_rules, lines))
        if len(good) < len(lines):
            self.events.log("release_lines_left_out", {"version": release.version, "lines": len(lines) - len(good)})
        # held back, or left by an upgrade that told nothing: both are told after this one, and nothing is marked
        self._owes = len(good) < len(lines) or self.news.owes()
        theirs = self.news.theirs(good)
        self._lines = release.version, theirs
        if theirs and (not self.news.turns or self.news.limited() or self.paused()):
            return self._plain(release)
        at, state, text = self.clock(), "nothing", ""
        if theirs:
            try:
                while (told := self.news.for_card(at, theirs))[0] in ("queued", "running"):
                    await asyncio.sleep(POLL_SECONDS)
            except asyncio.CancelledError:
                self.news.give_up(at)
                raise
            state, text = told
        if state == "written":
            return Told(self._card(release, "release_new", news=text), news=not self._owes, lasting=True)
        if state == "nothing" and len(good) < len(lines):
            return Told(self._card(release, "release_unsaid"), lasting=True)  # not that there is nothing
        if state == "nothing":
            key = "release_safer" if any(line.kind == "Security" for line in theirs) else "release_nothing"
            return Told(self._card(release, key), news=not self._owes, lasting=True)
        return self._plain(release)

    def _fetch(self, version: str) -> list[Line] | None:
        """In a thread: no database here. None for a release from before its changelog was among its files."""
        listed = self.get(releases.asset_url(version, "SHA256SUMS")).decode("utf-8", "replace")
        wanted = releases.sums(listed).get(changelog.NAME)
        if wanted is None:
            return None
        body = self.get(releases.asset_url(version, changelog.NAME))
        if hashlib.sha256(body).hexdigest() != wanted:
            raise NotesRefused
        lines = changelog.parse(body.decode("utf-8"))
        return [line for line in lines if newer(line.version, __version__) and not newer(line.version, version)]

    def _plain(self, release: Release) -> Told:
        """Without Klepa's words. The lines are English, and go into no card of another language."""
        version, lines = self._lines
        if self.cfg.locale.code == "en" and version == release.version and lines:
            news = "\n".join(line.text for line in lines[:TOLD])
            return Told(self._card(release, "release_new", news=news), news=not self._owes)
        return Told(self._card(release, "release_unsaid"))

    def _card(self, release: Release, key: str, **fields: str) -> str:
        say = self.cfg.locale.service_text
        return say("release_card", version=release.version, news=say(key, url=release.url, **fields))
