"""The service bot's press starts the upgrade as a launchd job of its own: Core is what it restarts."""

from __future__ import annotations

import os
import plistlib
import subprocess
from pathlib import Path

import pytest

from klepa_core import upgrade_job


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
    from klepa_core.app import acquire_lock
    from klepa_core.upgrade import LOCK_NAME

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
    from klepa_core.app import acquire_lock
    from klepa_core.upgrade import LOCK_NAME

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
    from klepa_core.app import acquire_lock
    from klepa_core.upgrade import GATE_SECONDS, LOCK_NAME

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
