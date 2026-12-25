"""The service bot's press starts the upgrade as a launchd job of its own: Core is what it restarts."""

from __future__ import annotations

import asyncio
import json
import os
import plistlib
import subprocess
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from klepa_core import __version__, db, upgrade_job
from klepa_core.app import acquire_lock
from klepa_core.events import EventLog
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.upgrade import GATE_SECONDS, LOCK_NAME


def test_the_upgrade_job_runs_outside_core_from_cores_python(make_config, tmp_path):
    cfg = make_config()
    calls = []

    def run(argv):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    python = Path("/Klepa/venv-0.3.0/bin/python")
    config = tmp_path / "config.toml"
    path = upgrade_job.start(cfg, config, "0.4.0", python=python, run=run, uid=501)
    job = plistlib.loads(path.read_bytes())
    assert path.name == "klepa.upgrade.plist"
    # never in LaunchAgents: launchd would run it again at every login, and a failed upgrade with it
    assert path.parent == cfg.data_dir / "launchd"
    assert job["Label"] == "klepa.upgrade"
    assert job["ProgramArguments"] == [
        str(python), "-m", "klepa_core", "upgrade", "--config", str(config.resolve()), "--to", "0.4.0", "--report",
    ]  # fmt: skip
    assert job["RunAtLoad"] is True
    assert "KeepAlive" not in job  # once: a failed upgrade is not tried again in a loop
    assert job["StandardOutPath"] == str(cfg.data_dir / "logs" / "upgrade.out.log")
    assert calls == [
        ["launchctl", "bootout", "gui/501/klepa.upgrade"],
        ["launchctl", "bootstrap", "gui/501", str(path)],
    ]


def test_a_named_klepas_job_carries_its_name(make_config, tmp_path):
    cfg = make_config()
    import dataclasses

    cfg = dataclasses.replace(cfg, instance="family")
    path = upgrade_job.start(
        cfg, tmp_path / "c.toml", "0.4.0", run=lambda argv: subprocess.CompletedProcess(argv, 0, "", ""), uid=501,
    )  # fmt: skip
    assert path.name == "klepa.family.upgrade.plist"


def test_no_second_job_while_an_upgrade_runs(make_config, tmp_path):
    """Loading the job again would boot out the one that runs: Core stopped, nothing rolled back."""

    cfg = make_config()
    calls = []
    held = acquire_lock(cfg.data_dir / LOCK_NAME)
    try:
        with pytest.raises(upgrade_job.UpgradeRunning):
            upgrade_job.start(cfg, tmp_path / "c.toml", "0.4.0", run=calls.append, uid=501)
    finally:
        os.close(held)
    assert calls == []


def test_core_sees_an_upgrade_that_began_before_it_until_it_is_over(make_config):
    """#840: the upgrade tells its own end, so Core keeps its alarms of the gateway back while it runs."""

    cfg = make_config()
    now = [0.0]
    lock = cfg.data_dir / LOCK_NAME
    assert not upgrade_job.UnderWay(cfg, mono=lambda: now[0])()
    assert not lock.exists()  # a look makes nothing

    held = acquire_lock(lock)
    under_way = upgrade_job.UnderWay(cfg, mono=lambda: now[0])
    assert under_way()
    os.close(held)
    assert not under_way()
    held = acquire_lock(lock)  # the look let it go, and the next upgrade is not one that Core began in
    try:
        assert not under_way()
    finally:
        os.close(held)


def test_an_upgrade_that_hangs_keeps_the_alarms_back_no_longer_than_its_gate_lasts(make_config):

    cfg = make_config()
    now = [0.0]
    held = acquire_lock(cfg.data_dir / LOCK_NAME)
    try:
        under_way = upgrade_job.UnderWay(cfg, mono=lambda: now[0])
        now[0] = GATE_SECONDS + 30
        assert under_way()
        now[0] = GATE_SECONDS + 61
        assert not under_way()
    finally:
        os.close(held)


# ---- what an upgrade could not tell the owner itself (#841) ----
NOW = 1_800_000_000.0


@pytest.fixture
def news(make_config):
    cfg = make_config()
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    db.seed(conn, cfg)
    events = EventLog(conn)
    owner = next(member for member in cfg.members if member.role == "owner")

    def bind():
        conn.execute(
            "INSERT INTO service_binding(person_id, chat_id, bound_at) VALUES (?, ?, 't')",
            (owner.person_id, owner.telegram_id),
        )

    core = upgrade_job.News(cfg, conn, Outbox(conn, None, events, bot="service"), events, clock=lambda: NOW)
    return core, cfg, conn, bind


def texts(conn):
    return [json.loads(row[0])["text"] for row in conn.execute("SELECT payload FROM outbound WHERE bot = 'service'")]


def rolled_back(cfg, stopped_at=NOW - 600, previous=__version__):
    values = {"version": "9.9.9", "previous": previous, "since": "03:10", "stopped_at": stopped_at, "log": Path("/l")}
    upgrade_job.keep_news(cfg, "upgrade_rolled_back", values, NOW - 60)


def test_core_tells_a_kept_word_once(news):
    core, cfg, conn, bind = news
    bind()
    assert not core.tell()
    rolled_back(cfg)
    assert core.tell()
    assert not core.tell()
    said = {"version": "9.9.9", "previous": __version__, "since": "03:10", "log": "/l"}
    assert texts(conn) == [cfg.locale.service_text("upgrade_rolled_back", **said)]


def test_the_word_that_names_resume_brings_the_button(news):
    core, cfg, conn, bind = news
    bind()
    queued = []
    core.with_resume = lambda *args: queued.append(args) or True
    upgrade_job.keep_news(cfg, "upgrade_done_paused", {"version": __version__}, NOW - 60)
    assert core.tell()
    [(_, _, text)] = queued
    assert text == cfg.locale.service_text("upgrade_done_paused", version=__version__)
    assert texts(conn) == []


def test_one_who_pressed_resume_meanwhile_reads_only_that_it_is_done(news):
    core, cfg, conn, bind = news
    bind()
    core.paused = lambda: False
    upgrade_job.keep_news(cfg, "upgrade_done_paused", {"version": __version__}, NOW - 60)
    assert core.tell()
    assert texts(conn) == [cfg.locale.service_text("upgrade_done", version=__version__)]


def test_a_word_told_on_another_day_names_the_day(news):
    core, cfg, conn, bind = news
    bind()
    rolled_back(cfg, stopped_at=NOW - 2 * 86_400)
    assert core.tell()
    [text] = texts(conn)
    since = datetime.fromtimestamp(NOW - 2 * 86_400, ZoneInfo(cfg.timezone))
    assert cfg.locale.moment(since) in text
    assert "03:10" not in text


def test_a_kept_word_waits_for_the_owners_chat_and_for_the_upgrades_end(news):
    core, cfg, _, bind = news
    rolled_back(cfg)
    assert not core.tell()
    bind()
    held = acquire_lock(cfg.data_dir / LOCK_NAME)
    try:
        assert not core.tell()  # a rollback would put the outbox back as it was
    finally:
        os.close(held)
    assert core.tell()


def test_a_kept_word_that_cannot_be_opened_is_logged_once(news):
    core, _, conn, bind = news
    bind()
    core.path.mkdir()
    for _ in range(3):
        assert not core.tell()
    assert conn.execute("SELECT COUNT(*) FROM event_log WHERE kind = 'upgrade_news_unread'").fetchone()[0] == 1


@pytest.mark.parametrize("why", ["another version runs", "a week ago", "not readable"])
def test_a_kept_word_that_is_no_news_any_more_goes_in_silence(news, why):
    core, cfg, conn, bind = news
    bind()
    rolled_back(cfg, previous="0.0.1" if why == "another version runs" else __version__)
    if why == "a week ago":
        core.clock = lambda: NOW + upgrade_job.NEWS_OLD_SECONDS
    if why == "not readable":
        core.path.write_text("[]")
    assert not core.tell()
    assert texts(conn) == []
    assert not core.path.exists()


async def test_a_look_that_fails_ends_nothing(news, monkeypatch):
    core, _, _, _ = news
    monkeypatch.setattr(upgrade_job, "NEWS_SECONDS", 0.0)
    stop, looks = asyncio.Event(), []

    def tell():
        looks.append(1)
        if len(looks) == 3:
            stop.set()
        raise RuntimeError("no")

    core.tell = tell
    await asyncio.wait_for(core.run(stop), 5)
    assert len(looks) == 3
