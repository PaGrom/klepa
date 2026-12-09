"""The service bot's press starts the upgrade as a launchd job of its own: Core is what it restarts."""

from __future__ import annotations

import plistlib
import subprocess
from pathlib import Path

from klepa_core import upgrade_job


def test_the_upgrade_job_runs_outside_core_from_cores_python(make_config, tmp_path):
    cfg = make_config()
    calls = []

    def run(argv):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    python = Path("/Klepa/venv-0.3.0/bin/python")
    config = tmp_path / "config.toml"
    path = upgrade_job.start(cfg, config, "0.4.0", python=python, agents_dir=tmp_path / "agents", run=run, uid=501)
    job = plistlib.loads(path.read_bytes())
    assert path.name == "klepa.upgrade.plist"
    assert job["Label"] == "klepa.upgrade"
    assert job["ProgramArguments"] == [
        str(python), "-m", "klepa_core", "upgrade", "--config", str(config.resolve()), "--to", "0.4.0",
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
        cfg, tmp_path / "c.toml", "0.4.0", agents_dir=tmp_path / "a",
        run=lambda argv: subprocess.CompletedProcess(argv, 0, "", ""), uid=501,
    )  # fmt: skip
    assert path.name == "klepa.family.upgrade.plist"
