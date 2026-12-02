"""Core forgets the gateway's sessions itself (#93).

In OpenClaw 2026.10.33 a reset only puts a boundary into a session: the old rows stay in the gateway's store, every
picture the model saw among them, until the store reaches its 10 GB budget. A delete with the transcript removes
them, but keeps the transcript as a compressed archive whose path the answer names; and with no reset after it, the
next turn would carry earlier messages from the Telegram plugin's message cache (proven live). So a forget is all
three: delete with the transcript, unlink the archive, reset.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import time as time_of_day
from pathlib import Path

from . import runtime as rt
from .reference import HostLayout
from .runtime import Runner, Runtime

PRUNE_AT = time_of_day(4, 15)  # local: after the snapshot (03:30), while the family sleeps
KEEP_SECONDS = 7 * 86_400.0  # a person's session lives at most a week in the gateway (the owner, 2026-12-02)


def forget(runtime: Runtime, layout: HostLayout, key: str, *, run: Runner = rt._run) -> bool:
    """Forget one session of Core's own gateway: True once it was deleted with its transcript, its archive removed,
    and it was reset. A missing session is reset all the same; anything that fails fails the forget, to be tried
    again."""
    try:
        deleted = rt.openclaw_json(
            runtime,
            layout,
            "gateway",
            "call",
            "sessions.delete",
            "--params",
            json.dumps({"key": key, "deleteTranscript": True}),
            run=run,
        )
        if deleted.get("ok", True) is False:
            return False
        state = (layout.host_dir / "state").resolve()
        archived = deleted.get("archived")
        for name in archived if isinstance(archived, list) else []:
            path = Path(str(name)).resolve()
            if path.is_relative_to(state) and ".deleted." in path.name:  # the gateway's own archive, nothing else
                path.unlink(missing_ok=True)
        reset = rt.openclaw_json(
            runtime,
            layout,
            "gateway",
            "call",
            "sessions.reset",
            "--params",
            json.dumps({"key": key, "reason": "reset"}),
            run=run,
        )
    except (rt.HostRuntimeError, OSError):
        return False
    return reset.get("ok", True) is not False


class SessionPruner:
    """People's sessions, forgotten in the gateway once a week at night: the model forgets the last few turns, and
    everything stays findable through Core. `members`: each person's Telegram id and session key."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        members: Mapping[str, tuple[int, str]],
        forget: Callable[[str], Awaitable[bool]],
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn = conn
        self.members = members
        self.forget = forget
        self.clock = clock

    async def run(self, day: str) -> None:
        for person, (telegram_id, key) in self.members.items():
            name = f"session_forgotten:{person}"
            row = self.conn.execute("SELECT value FROM host_setting WHERE key = ?", (name,)).fetchone()
            if row is not None and self.clock() - float(row[0]) < KEEP_SECONDS:
                continue
            if self._live(telegram_id):
                continue  # the person is talking: the next night
            if await self.forget(key):
                self.conn.execute(
                    "INSERT INTO host_setting(key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (name, repr(self.clock())),
                )

    def _live(self, telegram_id: int) -> bool:
        return (
            self.conn.execute(
                "SELECT 1 FROM host_run WHERE sender_id = ? AND ended_at IS NULL AND expires_at > ? LIMIT 1",
                (telegram_id, self.clock()),
            ).fetchone()
            is not None
        )
