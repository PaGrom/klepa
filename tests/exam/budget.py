"""What a run may spend of the account's plan. The family's Klepa may be on the same account, and an account at its
limit leaves them without answers (#419): so a run counts its turns, reads the plan's own numbers, and stops."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, time
from typing import Any


class Stopped(Exception):
    """The run ends here, whatever dialogue is played: nothing after it is asked of the model."""


# The gate's hook probe is blocked before the model; every other run costs. `internal_run`: OpenClaw's own memory turns.
# Core keeps no row of the gate's model probe: one for each start of the gateway, and so one for each dialogue.
TURNS = (
    "SELECT (SELECT COUNT(*) FROM host_run r LEFT JOIN host_message m ON m.id = r.host_message_id "
    "WHERE COALESCE(m.kind, '') != 'probe' AND r.run_id NOT LIKE 'klepa-probe%') "
    "+ (SELECT COUNT(*) FROM event_log WHERE kind = 'internal_run')"
)

ACCOUNT = {"rate_limit": "its limit is reached", "billing": "its limit is reached", "auth": "its sign-in is gone"}


@dataclass
class Budget:
    turns: int  # the most turns of the model in this run
    hours: str | None = None  # when it may run, by this Mac's clock: `01:00-06:00`; None: any time
    used: int = 0  # by the dialogues before this one
    now: int = 0  # by this one

    @property
    def total(self) -> int:
        return self.used + self.now

    def look(self, conn: sqlite3.Connection, failed: Sequence[str] = ()) -> None:
        """Count this dialogue's turns, and stop at the limit, at the end of the hours, or when a turn of any kind
        `failed` for the account: a person's, a reading's, a reminder's words."""
        self.on_time()
        self.now = 1 + int(conn.execute(TURNS).fetchone()[0])
        for kind in failed:
            if kind in ACCOUNT:
                raise Stopped(f"the account refuses a turn: {ACCOUNT[kind]}")
        if self.total >= self.turns:
            raise Stopped(f"{self.total} turns of the model: this run's limit is {self.turns}")

    def on_time(self) -> None:
        if not in_hours(self.hours, datetime.now()):
            raise Stopped(f"runs go at {self.hours} only")

    def next(self) -> None:
        self.used, self.now = self.total, 0


def windows(answer: Mapping[str, Any]) -> dict[str, float]:
    """The plan's windows and how much of each is used, in percent, from the gateway's `usage.status`."""
    found = {}
    for provider in answer.get("providers") or []:
        if isinstance(provider, Mapping):
            for window in provider.get("windows") or []:
                used = window.get("usedPercent") if isinstance(window, Mapping) else None
                if isinstance(used, (int, float)) and not isinstance(used, bool):
                    found[str(window.get("label"))] = float(used)
    return found


def may_go_on(used: Mapping[str, float], most: float | None, next_one: Mapping[str, float] | None = None) -> None:
    """`most`: the share a run may use the plan up to, in percent; None: the owner lets it run without knowing.
    `next_one`: what the dearest dialogue so far took, for the next one shall not go past that share either."""
    if most is None:
        return
    if not used:
        raise Stopped("the gateway cannot say how much of the account's limits is used; --most-used any goes on")
    for label, percent in used.items():
        more = (next_one or {}).get(label, 0.0)
        if percent + more >= most:
            why = f", and a dialogue may take {more:.0f} points" if more else ""
            raise Stopped(f"{percent:.0f} % of the account's {label} limit is used{why}: this run goes to {most:.0f} %")


def in_hours(hours: str | None, now: datetime) -> bool:
    """`01:00-06:00` by the Mac's clock; None: any time."""
    if hours is None:
        return True
    begin, end = (time.fromisoformat(part) for part in hours.split("-"))
    at = now.time()
    return begin <= at < end if begin < end else at >= begin or at < end
