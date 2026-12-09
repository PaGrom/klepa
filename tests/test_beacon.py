"""Core's brief for the watchdog (docs/architecture.md: Watchdog): the heartbeat and what the watchdog needs."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import stat

import pytest

from klepa_core import __version__, db
from klepa_core.beacon import Beacon
from klepa_core.events import EventLog
from klepa_core.watchdog import ALERT_KEYS, BRIEF_NAME


@pytest.fixture
def beacon(make_config, tmp_path):
    token = tmp_path / "service.token"
    token.write_text("999:VERY-SECRET\n")
    token.chmod(0o600)
    cfg = make_config()
    cfg = dataclasses.replace(cfg, service_token_file=token)
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    db.seed(conn, cfg)
    now = [1_800_000_000.0]
    return Beacon(cfg, conn, EventLog(conn), clock=lambda: now[0], beat_seconds=0.0), cfg, conn, now


def test_the_brief_holds_what_the_watchdog_needs_and_never_the_token(beacon):
    b, cfg, conn, now = beacon
    owner = next(m for m in cfg.members if m.role == "owner")
    conn.execute("INSERT INTO service_binding(person_id, chat_id, bound_at) VALUES (?, 4242, 'x')", (owner.person_id,))
    b.write()
    path = cfg.data_dir / BRIEF_NAME
    raw = path.read_text()
    assert "VERY-SECRET" not in raw
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    brief = json.loads(raw)
    assert brief == {
        "version": 1,
        "beat_at": now[0],
        "chat_id": 4242,
        "token_file": str(cfg.service_token_file),
        "api_root": cfg.service_api_root,
        "texts": {key: cfg.locale.service_text(key) for key in ALERT_KEYS},
        "core_version": __version__,
        "host": None,
    }


def test_without_a_service_bot_the_brief_has_no_chat_and_no_token_file(make_config):
    cfg = make_config()
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    db.seed(conn, cfg)
    Beacon(cfg, conn, EventLog(conn)).write()
    brief = json.loads((cfg.data_dir / BRIEF_NAME).read_text())
    assert brief["chat_id"] is None
    assert brief["token_file"] is None


async def test_the_beat_loop_rewrites_the_brief_until_stopped(beacon):
    b, cfg, _, now = beacon
    stop = asyncio.Event()
    seen: list[float] = []
    original = b.write

    def write() -> None:
        original()
        seen.append(json.loads((cfg.data_dir / BRIEF_NAME).read_text())["beat_at"])
        now[0] += 30
        if len(seen) == 3:
            stop.set()

    b.write = write  # type: ignore[method-assign]
    await asyncio.wait_for(b.run(stop), 5)
    assert seen == [1_800_000_000.0, 1_800_000_030.0, 1_800_000_060.0]


async def test_a_brief_write_that_fails_is_logged_and_the_loop_goes_on(beacon):
    b, cfg, conn, now = beacon
    (cfg.data_dir / BRIEF_NAME).mkdir()  # the brief cannot replace a folder
    stop = asyncio.Event()
    rounds = [0]

    def tick() -> float:
        rounds[0] += 1
        if rounds[0] == 3:
            stop.set()
        return now[0]

    b.clock = tick
    await asyncio.wait_for(b.run(stop), 5)
    assert rounds[0] == 3
    kinds = [row["kind"] for row in conn.execute("SELECT kind FROM event_log WHERE kind='beacon_failed'")]
    assert kinds == ["beacon_failed"]


def test_the_brief_names_cores_version_and_the_gate(make_config):
    """An upgrade waits for these: the new version, and its gateway RUNNING (the installer design, section 6)."""
    cfg = make_config()
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    db.seed(conn, cfg)
    Beacon(cfg, conn, EventLog(conn), host_state=lambda: "RUNNING").write()
    brief = json.loads((cfg.data_dir / BRIEF_NAME).read_text())
    assert brief["core_version"] == __version__
    assert brief["host"] == "RUNNING"


def test_the_brief_without_a_host_has_no_gate(make_config):
    cfg = make_config()
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    db.seed(conn, cfg)
    Beacon(cfg, conn, EventLog(conn)).write()
    assert json.loads((cfg.data_dir / BRIEF_NAME).read_text())["host"] is None
