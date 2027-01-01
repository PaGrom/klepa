"""The upgrade the owner's press starts (the installer design, section 6): a launchd job of its own, run once.

Core cannot run its own upgrade: the upgrade stops Core and starts another one. So Core writes a one-shot agent that
runs `klepa_core upgrade` from Core's own python and loads it; the job outlives Core and tells the owner the outcome
itself (upgrade.py). Its plist lives in the data folder, never in LaunchAgents: launchd loads that folder at every
login, and would run the upgrade again, a failed one too. The next upgrade replaces it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import sys
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import __version__
from .aio import sleep_or_stop
from .config import Config
from .db import owner_service_chat, transaction
from .events import EventLog
from .gatekeeper.outbox import Outbox
from .instance import label
from .keys import ensure_private_dir
from .macos import Runner, _load, _runner
from .watchdog import write_private_json
from .whatsnew import WhatsNew

log = logging.getLogger(__name__)

STARTING_KEY = "upgrade_starting:"  # the outbox key of Core's "upgrading" line, unsent when Core stops: withdrawn


OVER_AFTER = 660.0  # the ten minutes an upgrade waits for Core's gate, and one more


class UnderWay:
    """An upgrade that began before this Core did is still under way (#840): it holds its lock for its whole run. Not
    for ever, for one that hangs, or that builds for half an hour while Core restarts, says nothing of the gateway."""

    def __init__(self, cfg: Config, mono: Callable[[], float] = time.monotonic) -> None:
        self.cfg, self.mono = cfg, mono
        self.until = mono() + OVER_AFTER
        self.on = running(cfg)

    def __call__(self) -> bool:
        self.on = self.on and self.mono() < self.until and running(self.cfg)
        return self.on


def running(cfg: Config) -> bool:
    """An upgrade holds its lock."""
    from .app import AlreadyRunning, acquire_lock
    from .upgrade import LOCK_NAME

    lock = cfg.data_dir / LOCK_NAME
    if not lock.exists():
        return False
    try:
        os.close(acquire_lock(lock))
    except AlreadyRunning:
        return True
    except OSError:  # nobody can tell: the alarms are said
        return False
    return False


NEWS_NAME = "upgrade_news.json"  # what an upgrade could not tell the owner itself (#841)
NEWS_DONE = "upgrade_done"  # Core tells this one too, with what is new (#1148)
NEWS_WITH_RESUME = "upgrade_done_paused"  # Core tells this one, not the upgrade: only Core can hang a button under it
NEWS_SECONDS = 5.0  # often: the word that an upgrade is done waits here too (#1148)
NEWS_OLD_SECONDS = 7 * 86_400.0  # nobody could be told for a week: it is no news any more


def keep_news(cfg: Config, key: str, values: dict[str, object], now: float) -> None:
    """Telegram could not be reached when the upgrade ended: Core says it, once it runs. The newest word replaces an
    older one."""
    kept = {name: value if isinstance(value, int | float) else str(value) for name, value in values.items()}
    write_private_json(cfg.data_dir / NEWS_NAME, {"key": key, "values": kept, "at": now})


class News:
    """Core's side of it: the text goes through the service bot's outbox, which tries until Telegram takes it."""

    def __init__(
        self, cfg: Config, conn: sqlite3.Connection, outbox: Outbox, events: EventLog,
        clock: Callable[[], float] = time.time,
    ) -> None:  # fmt: skip
        self.cfg, self.conn, self.outbox, self.events, self.clock = cfg, conn, outbox, events, clock
        self.path = cfg.data_dir / NEWS_NAME
        self._unread = self._from_unknown = False
        self.with_resume: Callable[[str, int, str], bool] | None = None  # as for an alert that names Resume (#904)
        self.paused: Callable[[], bool] = lambda: True  # whether Klepa still is, for the word that says so
        self.whatsnew: WhatsNew | None = None  # #1148

    def tell(self) -> bool:
        """What was kept is queued now, and its file goes. Not while an upgrade runs: a rollback would undo it."""
        if not self.path.exists() or running(self.cfg):
            return False
        chat = owner_service_chat(self.conn, self.cfg)
        if chat is None:
            return False
        try:
            kept = self.path.read_text(encoding="utf-8")
        except OSError as exc:  # said once, not at every look
            if not self._unread:
                self.events.log("upgrade_news_unread", {"error": type(exc).__name__})
            self._unread = True
            return False
        try:
            news = json.loads(kept)
            at = float(news["at"])
            fresh = self.clock() - at < NEWS_OLD_SECONDS
            named = str(news["key"])
            if named == NEWS_WITH_RESUME and not self.paused():  # the owner pressed Resume meanwhile
                named = NEWS_DONE
            text = self._text(named, dict(news["values"])) if fresh else None
        except (ValueError, KeyError, TypeError, OverflowError) as exc:
            self.events.log("upgrade_news_unread", {"error": type(exc).__name__})
            self.path.unlink(missing_ok=True)
            return False
        key = f"upgrade_news:{at}"
        if text is not None and named in (NEWS_DONE, NEWS_WITH_RESUME) and self.whatsnew is not None:
            try:
                self.whatsnew.since(came_from(self.cfg))
            except Exception as exc:  # then the news are of this version alone
                if not self._from_unknown:  # said once, not at every look
                    self.events.log("upgrade_from_unknown", {"error": type(exc).__name__})
                self._from_unknown = True
        if text is not None and named == NEWS_DONE and self.whatsnew is not None and not self.paused():
            whatsnew, new = self.whatsnew, None
            try:
                new = whatsnew.words(at)
            except Exception:  # the word that it is done goes, whatever ails the news
                log.exception("what is new could not be found out")
                self.whatsnew = None
            if new is None and self.whatsnew is not None:
                return False  # it is being written
            with transaction(self.conn):
                told = self.outbox.enqueue_text(key, chat, f"{text}\n\n{new}" if new else text)
                if self.whatsnew is not None:
                    try:
                        whatsnew.done(at)
                    except Exception:  # at worst they are told once more
                        log.exception("what was told of the news could not be marked")
        else:
            told = text is not None and self._queue(key, chat, text, named == NEWS_WITH_RESUME)
        self.path.unlink(missing_ok=True)
        return told

    def _queue(self, key: str, chat: int, text: str, resume: bool) -> bool:
        if not resume or self.with_resume is None:
            return self.outbox.enqueue_text(key, chat, text)
        with transaction(self.conn):
            return self.with_resume(key, chat, text)

    def _text(self, key: str, values: dict[str, object]) -> str | None:
        """None for a word that is true no more: another version runs by now."""
        runs = {"upgrade_done": "version", "upgrade_done_paused": "version", "upgrade_rolled_back": "previous"}.get(key)
        if runs is not None and values[runs] != __version__:
            return None
        stopped = values.get("stopped_at")
        if isinstance(stopped, int | float):  # an hour alone would be read as today's
            zone = ZoneInfo(self.cfg.timezone)
            since = datetime.fromtimestamp(stopped, zone)
            if since.date() != datetime.fromtimestamp(self.clock(), zone).date():
                values["since"] = self.cfg.locale.moment(since)
        return self.cfg.locale.service_text(key, **values)

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                self.tell()
            except Exception:  # no word of an upgrade may end Core's other loops
                log.exception("the kept news of an upgrade could not be told")
            await sleep_or_stop(stop, NEWS_SECONDS)


def came_from(cfg: Config) -> str:
    """The version before this one, by the newest copy of the databases that an upgrade made: that holds also where an
    older version ran the upgrade."""
    from .upgrade import ASIDE_PREFIX

    named = (path.name.removeprefix(ASIDE_PREFIX).rsplit("-", 1) for path in cfg.data_dir.glob(f"{ASIDE_PREFIX}*-*"))
    copies = [(stamp, version) for version, stamp in named if version != __version__]  # not one of a later, failed one
    return max(copies)[1]


class UpgradeRunning(Exception):
    """An upgrade holds its lock: loading the job again would boot it out halfway."""


def start(
    cfg: Config,
    config_path: Path,
    version: str,
    *,
    python: Path | None = None,
    run: Runner | None = None,
    uid: int | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> Path:
    from .app import AlreadyRunning, acquire_lock  # the app imports the service bot, which imports this module
    from .upgrade import LOCK_NAME

    try:
        os.close(acquire_lock(cfg.data_dir / LOCK_NAME))
    except AlreadyRunning:
        raise UpgradeRunning() from None
    logs = cfg.data_dir / "logs"
    ensure_private_dir(logs)
    name = label(cfg.instance, "upgrade")
    job = {
        "Label": name,
        "ProgramArguments": [
            str(python or Path(sys.executable)),
            "-m",
            "klepa_core",
            "upgrade",
            "--config",
            str(config_path.resolve()),
            "--to",
            version,
            "--report",  # the owner pressed a button: every outcome is told in the service chat
        ],
        "RunAtLoad": True,
        "StandardOutPath": str(logs / "upgrade.out.log"),
        "StandardErrorPath": str(logs / "upgrade.out.log"),
    }
    folder = cfg.data_dir / "launchd"
    ensure_private_dir(folder)
    return _load(_runner(run), folder, name, job, uid, sleep)
