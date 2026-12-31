"""Alerts to the owner through the service bot (docs/architecture.md: Service bot).

Fixed templates without family data, at most one alert per class per period, every send logged. Without a
bound service bot an alert is only logged, and its class stays open for when the bot is bound. A problem with
the documents folder is reported only once it has lasted a grace period: at login the volume that holds the
folder may mount a minute after Core starts.
"""

from __future__ import annotations

import errno
import secrets
import sqlite3
import sys
import time
from collections.abc import Callable
from pathlib import Path

from .config import Config
from .db import owner_service_chat, transaction
from .events import EventLog
from .gatekeeper.outbox import Outbox

DEFAULT_LIMITS: dict[str, float] = {
    "documents_unavailable": 6 * 3600,
    "documents_timeout": 6 * 3600,
    "documents_full": 6 * 3600,
    "permission_denied": 6 * 3600,
    "channel_dead": 3600,
    "snapshot_failed": 12 * 3600,
    "notes_not_saved": 12 * 3600,  # #494 part E
    "privacy_mirror_failed": 12 * 3600,
    "full_path_failed": 12 * 3600,
    "member_blocked": 24 * 3600,
    "restarted": 600,
    "album_private_after_copy": 0,
    "host_failed": 3600,
    "host_silent": 3600,
    "host_slow": 3600,  # #840: a gateway that is still coming up after two minutes
    "host_exited": 3600,
    "host_crashing": 0,  # #762: it goes by itself again and again; the supervisor says it once per trouble
    "host_crashes_over": 0,
    "host_crashes_go_on": 0,
    "host_request_refused": 3600,  # #815: the provider takes no request of the conversation, or of this message
    "host_conversation_begun_anew": 3600,  # and what Core did about it
    "channel_lost_paused": 6 * 3600,  # #323: Resume and every message come through the channel
    "host_turn_failed": 3600,
    "host_turn_refused": 3600,  # #334: a person was told the owner knows
    "names_unread": 6 * 3600,  # #349: without the names to mask nobody gets an answer
    "service_peek_full": 6 * 3600,  # #375: the owner's presses may not be seen while the gateway is down
    "spool_held": 3600,  # #371: a spooled message Core could not take; its person was asked to send it again
    "host_update_unread": 86400,  # #331
    "tools_missing": 86400,  # #766: a turn had not all of its tools; the person was answered without them
    "reactions_unseen": 30 * 86400,  # #1255: the same
    "tabs_unbound": 30 * 86400,  # #718: said once; nothing is lost by it
    "host_model_auth": 3600,
    "host_model_unavailable": 3600,
    "host_model_limited": 3600,  # #1164: the account's usage limit is used up; it comes back by itself
    "host_model_limited_open": 6 * 3600,  # and the provider did not say when
    "egress_failed": 3600,
    "processing_unavailable": 6 * 3600,
    "memory_search_degraded": 7 * 24 * 3600,  # #494 part C: said at a start; restarts do not repeat it
    "web_search_no_key": 7 * 24 * 3600,  # #63: the same
    "notes_search_off": 7 * 24 * 3600,  # #627: OpenClaw's index still holds a line that was to be forgotten
    "module_missing": 24 * 3600,  # #635: each names every module it is true of
    "module_changed": 24 * 3600,
    "module_data_emptied": 24 * 3600,
    "reading_stuck": 6 * 3600,  # stage 2c-2: the background reader
    "reader_reset_failed": 3600,
    "talk_reset_failed": 6 * 3600,  # #627: a member who came back waits for their talk to begin anew
    "notes_still_off": 7 * 24 * 3600,  # #627: after a restore, notes that cannot be looked through; tried each night
    "jobs_not_starting": 6 * 3600,  # v3 1b-4: the gateway refuses the background units' jobs
    "botapi_down": 3600,  # an own Bot API server (#137)
    "topics_unavailable": 24 * 3600,  # the family bot's tabs could not be turned on or read
    "notes_gone": 0,  # #969: it names the members, and host/workspaces.py says each loss once
    "silence": 3600,  # stage 4c: a person's message without an answer for ten minutes
    "repair_done": 0,  # stage 4c: repair step 1 (spec 9.4)
    "repair_gave_up": 0,
    "notice_set_aside": 24 * 3600,  # #913: what a document changed could not be told to somebody
    "voice_no_transcript": 0,  # #392: once per voice note, by its marker
}
# their texts say to press Resume: the button hangs under them (#904)
WITH_RESUME = ("host_crashes_go_on", "repair_gave_up", "channel_lost_paused", "host_model_auth")
DOCUMENTS_GRACE_SECONDS = 300.0
DENIED = (errno.EPERM, errno.EACCES)
FULL = (errno.ENOSPC, errno.EDQUOT)


class Alerts:
    def __init__(
        self,
        conn: sqlite3.Connection,
        outbox: Outbox | None,
        events: EventLog,
        cfg: Config,
        *,
        clock: Callable[[], float] = time.time,
        limits: dict[str, float] | None = None,
        documents_grace: float = DOCUMENTS_GRACE_SECONDS,
    ) -> None:
        self.conn = conn
        self.outbox = outbox
        self.events = events
        self.cfg = cfg
        self.clock = clock
        self.limits = DEFAULT_LIMITS if limits is None else limits
        self.documents_grace = documents_grace
        # the service bot's, once it is made: queues a text with a Resume button, in the caller's transaction
        self.with_resume: Callable[[str, int, str], object] | None = None
        self._unsent_logged: dict[str, float] = {}
        self._documents_failing_since: float | None = None
        self._documents_failed_at: float | None = None

    def raise_(self, name: str, **fields: object) -> bool:
        """Queue an alert for the owner, at most one per class per period. True when it was queued. The log keeps the
        `error` whether or not the text names it (#865: an exception's name tells the owner nothing)."""
        if name not in self.limits:
            raise ValueError(f"unknown alert: {name}")
        now = self.clock()
        period = self.limits[name]
        logged = {"alert": name} | ({"error": fields["error"]} if "error" in fields else {})
        row = self.conn.execute("SELECT last_sent_at FROM alert_state WHERE class=?", (name,)).fetchone()
        if row is not None and now - float(row["last_sent_at"]) < period:
            return False
        chat_id = owner_service_chat(self.conn, self.cfg)
        if self.outbox is None or chat_id is None:
            # Nobody to tell yet. Log it once per period; the class stays open for when the bot is bound.
            if now - self._unsent_logged.get(name, float("-inf")) >= period:
                self._unsent_logged[name] = now
                self.events.log("alert_unsent", logged)
            return False
        text = self.cfg.locale.service_text(f"alert_{name}", **fields)
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO alert_state(class, last_sent_at) VALUES (?, ?) "
                "ON CONFLICT(class) DO UPDATE SET last_sent_at=excluded.last_sent_at",
                (name, now),
            )
            key = f"alert:{name}:{secrets.token_hex(8)}"
            if name in WITH_RESUME and self.with_resume is not None:
                self.with_resume(key, chat_id, text)
            else:
                self.outbox.enqueue_text(key, chat_id, text)
        self.events.log("alert_queued", logged)
        return True

    def documents_failed(self, error: str, code: int | None) -> bool:
        """The documents folder failed. Alert once the problem has lasted the grace period; True from then on."""
        now = self.clock()
        last, self._documents_failed_at = self._documents_failed_at, now
        # a failure nothing followed for two grace periods is an old problem: a blip now starts a new clock (stage
        # 1b); the start's probe tries again after one grace period, and the copy pass every few seconds
        if self._documents_failing_since is None or (last is not None and now - last > 2 * self.documents_grace):
            self._documents_failing_since = now
        if now - self._documents_failing_since < self.documents_grace:
            return False
        if code is not None:  # a full disk reads "OSError: ENOSPC", not "OSError" (stage 1b)
            error = f"{error}: {errno.errorcode.get(code, code)}"
        interpreter = str(Path(sys.executable).resolve())  # the binary macOS asks about
        if code in DENIED:
            self.raise_("permission_denied", error=error, interpreter=interpreter)
        elif code == errno.ETIMEDOUT:  # a hang: often a macOS prompt waiting for an answer
            self.raise_("documents_timeout", error=error, interpreter=interpreter)
        elif code in FULL:
            self.raise_("documents_full", error=error)
        else:
            self.raise_("documents_unavailable", error=error)
        return True

    def documents_ok(self) -> None:
        self._documents_failing_since = self._documents_failed_at = None
