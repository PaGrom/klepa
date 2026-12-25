"""Core's brief for the watchdog (docs/architecture.md: Watchdog).

Every 30 s Core writes the heartbeat together with what the watchdog needs to tell the owner: the service chat, the
path of the service bot's token file (never the token), the Bot API root and the alert texts in the family's
language; and for an upgrade, Core's version and the gateway's gate. It runs as a side loop, so a stalled event loop
stops the heartbeat too. The last brief stays valid while Core cannot start.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import Callable

from . import __version__, botapi
from .aio import sleep_or_stop
from .config import Config
from .db import owner_service_chat
from .events import EventLog
from .watchdog import ALERT_KEYS, BRIEF_NAME, BRIEF_VERSION, write_private_json

BEAT_SECONDS = 30.0


class Beacon:
    def __init__(
        self,
        cfg: Config,
        conn: sqlite3.Connection,
        events: EventLog,
        *,
        clock: Callable[[], float] = time.time,
        beat_seconds: float = BEAT_SECONDS,
        host_state: Callable[[], str | None] = lambda: None,
        host_reason: Callable[[], str | None] = lambda: None,
        paused: Callable[[], bool] = lambda: False,
        thread: Callable[[], int | None] = lambda: None,
    ) -> None:
        self.cfg = cfg
        self.conn = conn
        self.events = events
        self.clock = clock
        self.beat_seconds = beat_seconds
        self.host_state = host_state  # the gateway's gate, which an upgrade waits for (installer design, section 6)
        self.host_reason = host_reason  # why the gateway failed last: for the upgrade's log (#840)
        self.paused = paused  # the owner's Pause: an upgrade's word says that it still lasts (#842)
        self.thread = thread  # one-bot mode: the owner's System tab, once made
        self._failing = False

    def write(self) -> None:
        cfg = self.cfg
        token_file = cfg.service_token_file
        api_root, thread, mark = cfg.service_api_root, None, None
        if cfg.service_in_family:  # the family bot as it runs now: its own server or the cloud, and its tab
            api_root = botapi.family_root(cfg, self.conn)[0]
            thread = self.thread()
            mark = cfg.locale.service_text("service_mark")  # without the tab, or when it is gone
        write_private_json(
            cfg.data_dir / BRIEF_NAME,
            {
                "version": BRIEF_VERSION,
                "beat_at": self.clock(),
                "chat_id": owner_service_chat(self.conn, self.cfg) if token_file is not None else None,
                "token_file": None if token_file is None else str(token_file),
                "api_root": api_root,
                "texts": {key: cfg.locale.service_text(key) for key in ALERT_KEYS},
                "core_version": __version__,
                "host": self.host_state(),
                "host_reason": self.host_reason(),
                "paused": self.paused(),
                "thread": thread,
                "mark": mark,
            },
        )

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                self.write()
                self._failing = False
            except (OSError, sqlite3.Error) as exc:
                if not self._failing:  # once per failing spell, not every 30 s
                    self.events.log("beacon_failed", {"error": type(exc).__name__})
                self._failing = True
            await sleep_or_stop(stop, self.beat_seconds)
