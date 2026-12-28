"""The account's usage limit is used up (#1164). It comes back by itself, so it is no failure of Klepa's: the gateway
runs, what people write is kept, each of them and the owner reads once until when, and the answers come by themselves
once the limit is back.

The provider says so in the words of its error, and mostly for how long. Core believes that, and looks now and then all
the same (`Supervisor`): the owner may have bought more, or the provider given it back early. While the limit is used
up no turn of a person's begins, no message counts as lost, and nobody is told so.
"""

from __future__ import annotations

import re
import sqlite3
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from ..db import transaction
from ..journal import InboundJournal, message_of, thread_of
from ..locale import Locale
from .ledger import LOOKBACK_SECONDS, MISS_SECONDS
from .queue import PART_STRIDE

if TYPE_CHECKING:
    from ..alerts import Alerts
    from ..gatekeeper.outbox import Outbox
    from .queue import HostQueue

# host_setting, for a Core started meanwhile: it gives the time back from the first, and tells nobody the same again
SINCE_KEY, UNTIL_KEY, TOLD_KEY = KEYS = ("limited_since", "limited_until", "limited_told")
LOOK_SECONDS = 900.0
OPEN_LOOK_SECONDS = 300.0  # when it should be back, or nobody said when
PATIENCE_SECONDS = 3600.0  # so long after it should be back, a model that still does not answer has another trouble
MORE_SECONDS = 60.0  # the provider's minutes are rounded
LATER_SECONDS = 900.0  # an end later than the one told by this much is told again
SHORT_SECONDS = 300  # a provider that is only busy asks for less
MOST_SECONDS = 60 * 86400.0  # an end later than that is no end
KEPT_SECONDS = 23 * 3600.0  # what waited for a day is not answered any more (host/skipped.py)
ROUND_MINUTES = 5

# the plugin reads them in the same way (index.ts, limitSeconds)
_USED_UP = re.compile(r"\busage_limit_reached\b", re.IGNORECASE)  # the provider's own code
# OpenClaw's words for any 429 of ChatGPT's, a busy one too, and for a turn after the one that met it: only a long time
# to wait tells a used-up limit. Its words for what is to be paid speak of "usage limits"
_WORDS = re.compile(r"\busage limit\b|needs a short break", re.IGNORECASE)
_LEFT = re.compile(r"try again in ~?(\d{1,6}) ?(s|min|h)", re.IGNORECASE)
_UNITS = {"s": 1, "min": 60, "h": 3600}


def left(error: object) -> int | None:
    """What a failure's text says of the usage limit: the seconds until it is back, 0 when it is used up for a time not
    told, None when it is not used up."""
    text = error if isinstance(error, str) else ""
    found = _LEFT.search(text)
    seconds = 0 if found is None else max(int(found[1]) * _UNITS[found[2].lower()], 60)
    if _USED_UP.search(text) is not None:
        return seconds
    return seconds if _WORDS.search(text) is not None and seconds >= SHORT_SECONDS else None


def used_up_until(answer: Mapping[str, Any], provider: str, now: float) -> float | None:
    """When the limit is back that the gateway's `usage.status` calls used up; None when it names none, or no end."""
    ends = [0.0]
    providers = answer.get("providers")
    for one in providers if isinstance(providers, list) else []:
        windows = one.get("windows") if isinstance(one, Mapping) and one.get("provider") == provider else None
        for window in windows if isinstance(windows, list) else []:
            if not isinstance(window, Mapping):
                continue
            used, end = window.get("usedPercent"), window.get("resetAt")  # in milliseconds
            if isinstance(used, int | float) and used >= 100 and isinstance(end, int | float):
                ends.append(end / 1000)
    return max((end for end in ends if now < end <= now + MOST_SECONDS), default=None)


class Limit:
    """Since when it is used up, and until when as far as the provider said."""

    def __init__(self, conn: sqlite3.Connection, *, clock: Callable[[], float] = time.time) -> None:
        self.conn = conn
        self.clock = clock
        kept = dict(conn.execute("SELECT key, value FROM host_setting WHERE key IN (?, ?, ?)", KEYS).fetchall())
        self.since: float | None = float(kept[SINCE_KEY]) if SINCE_KEY in kept else None
        self.on = False  # a new Core's start gate asks the model
        self.until: float | None = float(kept[UNTIL_KEY]) if UNTIL_KEY in kept else None
        self.told_from = float(kept.get(TOLD_KEY, 0.0))  # who was told before it has not read the present end
        self.heard_at = 0.0  # when the provider said so last
        self._look_at = 0.0

    def used_up(self, seconds: int) -> bool:
        """The provider said so, for `seconds` more (0: it did not say). True when that is news."""
        now = self.clock()
        until = now + seconds + MORE_SECONDS if seconds > 0 else None
        if until is None and self.until is not None and self.until > now:
            until = self.until  # not said this time
        if until is None or self.until is None:
            news = self.since is None or until != self.until
        else:
            news = until - self.until > LATER_SECONDS
        self.since = now if self.since is None else self.since
        self.on, self.until, self.heard_at = True, until, now
        if news:
            self.told_from = now
        for key, value in zip(KEYS, (self.since, self.until, self.told_from), strict=True):
            self.conn.execute("DELETE FROM host_setting WHERE key = ?", (key,))
            if value is not None:
                self.conn.execute("INSERT INTO host_setting(key, value) VALUES (?, ?)", (key, str(value)))
        self.look_later()
        return news

    def ends_with(self, outcome: str) -> bool:
        """Whether this answer to a look says that it is over. One that says nothing of it does not: what waits would be
        run in vain. A sign-in or a model that is gone is the owner's to mend, and a turn that fails tells them."""
        if outcome in ("ok", "auth", "model"):
            return True
        return self.clock() - max(self.until or 0.0, self.heard_at, self.told_from) > PATIENCE_SECONDS

    def go_on(self) -> None:
        """A new Core's model erred otherwise: the limit it was told of is not over yet."""
        self.on = True
        self.look_later()

    def due(self) -> bool:
        return self.on and self.clock() >= self._look_at

    def look_later(self) -> None:
        now = self.clock()
        if self.until is None or self.until <= now:
            self._look_at = now + OPEN_LOOK_SECONDS
        else:
            self._look_at = min(self.until, now + LOOK_SECONDS)

    def look_soon(self) -> None:
        self._look_at = 0.0

    def over(self) -> float:
        """It is back; since when it was used up. In the transaction that gives the time back."""
        since = self.clock() if self.since is None else self.since
        self.conn.execute("DELETE FROM host_setting WHERE key IN (?, ?, ?)", KEYS)
        self.on, self.since, self.until = False, None, None
        return since


class LimitWords:
    """Who is told of it, and in which words."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        journal: InboundJournal,
        queue: HostQueue,
        outbox: Outbox,
        alerts: Alerts,
        locale: Locale,
        zone: ZoneInfo,
        limit: Limit,
    ) -> None:
        self.conn = conn
        self.journal = journal
        self.queue = queue
        self.outbox = outbox  # the family bot's
        self.alerts = alerts
        self.locale = locale
        self.zone = zone
        self.limit = limit

    def owner(self) -> None:
        until = self.limit.until
        if until is None:
            self.alerts.raise_("host_model_limited_open")
        else:
            self.alerts.raise_("host_model_limited", until=self.locale.moment(self._local(until)))

    def people(self) -> int:
        """Whoever waits for an answer and has not read it yet; how many were told now. A turn that runs may have got
        through: its person is told when it did not."""
        limit = self.limit
        if not limit.on or limit.since is None:
            return 0
        now = self.queue.clock()
        begun = limit.since - MISS_SECONDS  # written since, or its turn met the limit
        rows = self.conn.execute(
            "SELECT m.* FROM host_message m WHERE m.id IN (SELECT MAX(w.id) FROM host_message w "
            "WHERE w.kind IN ('text', 'attachment') AND w.answered_at IS NULL AND w.missed_at IS NULL "
            "AND w.cancelled_at IS NULL AND w.joined_to IS NULL AND w.created_at >= ? AND (w.created_at >= ? "
            "OR EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = w.id AND r.ended_at >= ?)) "
            "AND NOT EXISTS (SELECT 1 FROM host_run r WHERE r.host_message_id = w.id "
            "AND (r.succeeded = 1 OR (r.ended_at IS NULL AND r.expires_at > ?))) GROUP BY w.chat_id) ORDER BY m.id",
            (now - LOOKBACK_SECONDS, begun, begun, now),
        ).fetchall()
        told = 0
        for row in rows:
            chat, message_id = int(row["chat_id"]), int(row["message_id"]) % PART_STRIDE
            with transaction(self.conn):
                if not self.queue.notice_since(chat, "limited", limit.told_from):
                    continue
                self.outbox.enqueue_text(
                    f"limited:{chat}:{message_id}:{limit.told_from:.0f}",
                    chat,
                    self._words(now, float(row["date"])),
                    reply_to=message_id,
                    thread=thread_of(message_of(self.journal.get(int(row["source_update_id"])))),
                )
            told += 1
        return told

    def _words(self, now: float, written: float) -> str:
        until = self.limit.until
        if until is None or until <= now:
            return self.locale.text("limited_open")
        local = self._local(until)
        today = local.date() == datetime.fromtimestamp(now, self.zone).date()
        at = local.strftime("%H:%M") if today else self.locale.moment(local)
        return self.locale.text("limited" if until - written <= KEPT_SECONDS else "limited_long").format(until=at)

    def _local(self, until: float) -> datetime:
        """Rounded up: a time that is told is not to be too early."""
        local = datetime.fromtimestamp(until, self.zone)
        over = timedelta(minutes=local.minute % ROUND_MINUTES, seconds=local.second, microseconds=local.microsecond)
        return local if not over else local - over + timedelta(minutes=ROUND_MINUTES)
