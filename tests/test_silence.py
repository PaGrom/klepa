"""Silence (spec 9.3, acceptance 20): a person's message issued to the host and not answered for ten minutes."""

from __future__ import annotations

import asyncio
import json

import pytest

from helpers import OWNER
from klepa_core import db
from klepa_core.alerts import Alerts
from klepa_core.events import EventLog
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.silence import Silence

T0 = 1_800_000_000.0


class World:
    def __init__(self, make_config) -> None:
        cfg = make_config()
        self.conn = db.connect(cfg.core_db_path)
        db.migrate(self.conn)
        db.seed(self.conn, cfg)
        self.conn.execute(
            "INSERT INTO service_binding(person_id, chat_id, bound_at) VALUES ('owner', ?, 't')", (OWNER,)
        )
        self.wall = [T0]
        self.mono = [100.0]
        self.running = [True]
        events = EventLog(self.conn)
        self.alerts = Alerts(
            self.conn, Outbox(self.conn, None, events, bot="service"), events, cfg.locale, clock=lambda: self.wall[0]
        )
        self.silence = Silence(
            self.conn, self.alerts, lambda: self.running[0], clock=lambda: self.wall[0], mono=lambda: self.mono[0]
        )
        self.locale = cfg.locale
        self._next = 1

    def message(self, kind: str = "text", *, issued: bool = True) -> int:
        n = self._next
        self._next += 1
        cursor = self.conn.execute(
            "INSERT INTO host_message(source_update_id, kind, chat_id, message_id, sender_id, date, created_at) "
            "VALUES (?, ?, 5, ?, 5, 0, ?)",
            (n, kind, n, self.wall[0]),
        )
        if issued:
            self.conn.execute(
                "INSERT INTO host_update(update_id, host_message_id, issued_at) VALUES (?, ?, ?)",
                (10_000 + n, cursor.lastrowid, self.wall[0]),
            )
        return int(cursor.lastrowid)

    def tick(self, seconds: float, *, wall: float | None = None) -> int:
        self.mono[0] += seconds
        self.wall[0] += seconds if wall is None else wall
        return self.silence.check()

    def texts(self) -> list[str]:
        return [
            json.loads(row["payload"])["text"]
            for row in self.conn.execute("SELECT payload FROM outbound WHERE bot='service' ORDER BY id")
        ]


@pytest.fixture
def world(make_config):
    return World(make_config)


def test_an_unanswered_message_alerts_after_ten_minutes(world):
    world.message()
    assert world.tick(0) == 0
    assert world.tick(599) == 0
    assert world.texts() == []
    assert world.tick(1) == 1
    assert world.texts() == [world.locale.service_text("alert_silence", count=1)]
    kinds = [r["data"] for r in world.conn.execute("SELECT data FROM event_log WHERE kind='alert_queued'")]
    assert any('"silence"' in k for k in kinds)


def test_an_answered_message_is_not_silent(world):
    answered = world.message()
    cancelled = world.message()
    world.tick(0)
    world.conn.execute("UPDATE host_message SET answered_at=? WHERE id=?", (world.wall[0], answered))
    world.conn.execute("UPDATE host_message SET cancelled_at=? WHERE id=?", (world.wall[0], cancelled))
    assert world.tick(700) == 0
    assert world.texts() == []


def test_probes_readings_and_waiting_messages_are_not_counted(world):
    for kind in ("probe", "model_probe", "reading"):
        world.message(kind)
    world.message("text", issued=False)
    world.tick(0)
    assert world.tick(3600) == 0
    assert world.texts() == []


def test_an_attachment_counts_like_a_text(world):
    world.message("attachment")
    world.tick(0)
    assert world.tick(600) == 1


def test_no_silence_check_outside_running(world):
    world.message()
    world.running[0] = False
    world.tick(0)
    assert world.tick(700) == 0
    world.running[0] = True
    assert world.tick(60) == 0  # first seen while RUNNING now
    assert world.tick(540) == 0
    assert world.tick(60) == 1


def test_sleep_does_not_count_toward_silence(world):
    world.message()
    world.tick(0)
    assert world.tick(60, wall=7200) == 0
    assert world.tick(539) == 0
    assert world.tick(1) == 1


def test_each_silent_message_is_alerted_once(world):
    world.message()
    world.message()
    world.tick(0)
    assert world.tick(600) == 2
    assert world.texts() == [world.locale.service_text("alert_silence", count=2)]
    assert world.tick(3600) == 0
    world.message()
    world.tick(0)
    assert world.tick(600) == 1
    assert world.texts()[-1] == world.locale.service_text("alert_silence", count=1)


def test_a_silence_inside_the_hour_waits_for_the_next_allowed_alert(world):
    world.message()
    world.tick(0)
    assert world.tick(600) == 1
    world.message()
    world.tick(0)
    assert world.tick(600) == 0  # the class was alerted less than an hour ago
    assert world.tick(3000) == 1
    assert len(world.texts()) == 2


async def test_the_loop_checks_until_stopped(world):
    calls: list[int] = []
    stop = asyncio.Event()

    def check() -> int:
        calls.append(1)
        if len(calls) == 2:
            stop.set()
        return 0

    world.silence.check = check  # type: ignore[method-assign]
    world.silence.tick_seconds = 0.0
    await asyncio.wait_for(world.silence.run(stop), 5)
    assert len(calls) == 2


def test_a_message_whose_turn_ended_is_not_silent(world):
    """Final review I1: a turn that ended normally decided the answer (a document sent, offered answers, no words)."""
    ended = world.message()
    failed = world.message()
    for run_id, message, succeeded in (("run-ok", ended, 1), ("run-failed", failed, 0)):
        world.conn.execute(
            "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, host_message_id, ended_at, succeeded) "
            "VALUES (?, 'b', 5, 5, ?, ?, ?)",
            (run_id, message, world.wall[0], succeeded),
        )
    world.tick(0)
    assert world.tick(600) == 1  # only the message whose turn failed


def test_old_silences_are_not_alerted_again_after_a_restart(world):
    """Final review I1: what is remembered as alerted lives in memory; a day bounds what a new Core counts."""
    world.message()
    world.tick(0)
    assert world.tick(600) == 1
    world.wall[0] += 24 * 3600
    restarted = Silence(world.conn, world.alerts, lambda: True, clock=lambda: world.wall[0], mono=lambda: world.mono[0])
    restarted.check()
    world.mono[0] += 600
    world.wall[0] += 600
    assert restarted.check() == 0
