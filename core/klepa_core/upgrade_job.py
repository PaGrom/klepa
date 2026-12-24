"""The upgrade the owner's press starts (the installer design, section 6): a launchd job of its own, run once.

Core cannot run its own upgrade: the upgrade stops Core and starts another one. So Core writes a one-shot agent that
runs `klepa_core upgrade` from Core's own python and loads it; the job outlives Core and tells the owner the outcome
itself (upgrade.py). Its plist lives in the data folder, never in LaunchAgents: launchd loads that folder at every
login, and would run the upgrade again, a failed one too. The next upgrade replaces it.
"""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Callable
from pathlib import Path

from .config import Config
from .instance import label
from .keys import ensure_private_dir
from .macos import Runner, _load, _runner

STARTING_KEY = "upgrade_starting:"  # the outbox key of Core's "upgrading" line, unsent when Core stops: withdrawn


OVER_AFTER = 660.0  # the ten minutes an upgrade waits for Core's gate, and one more


class UnderWay:
    """An upgrade that began before this Core did is still under way (#840): it holds its lock for its whole run. Not
    for ever, for one that hangs, or that builds for half an hour while Core restarts, says nothing of the gateway."""

    def __init__(self, cfg: Config, mono: Callable[[], float] = time.monotonic) -> None:
        from .upgrade import LOCK_NAME

        self.lock, self.mono = cfg.data_dir / LOCK_NAME, mono
        self.until = mono() + OVER_AFTER
        self.on = self._held()

    def __call__(self) -> bool:
        self.on = self.on and self.mono() < self.until and self._held()
        return self.on

    def _held(self) -> bool:
        from .app import AlreadyRunning, acquire_lock

        if not self.lock.exists():
            return False
        try:
            os.close(acquire_lock(self.lock))
        except AlreadyRunning:
            return True
        except OSError:  # nobody can tell: the alarms are said
            return False
        return False


class UpgradeRunning(Exception):
    """An upgrade holds its lock: loading the job again would boot it out halfway."""


def start(
    cfg: Config,
    config_path: Path,
    version: str,
    *,
    python: Path | None = None,
    run: Runner | None = None,
    uid: int | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> Path:
    from .app import AlreadyRunning, acquire_lock  # the app imports the service bot, which imports this module
    from .upgrade import LOCK_NAME

    try:
        os.close(acquire_lock(cfg.data_dir / LOCK_NAME))
    except AlreadyRunning:
        raise UpgradeRunning() from None
    logs = cfg.data_dir / "logs"
    ensure_private_dir(logs)
    name = label(cfg.instance, "upgrade")
    job = {
        "Label": name,
        "ProgramArguments": [
            str(python or Path(sys.executable)),
            "-m",
            "klepa_core",
            "upgrade",
            "--config",
            str(config_path.resolve()),
            "--to",
            version,
            "--report",  # the owner pressed a button: every outcome is told in the service chat
        ],
        "RunAtLoad": True,
        "StandardOutPath": str(logs / "upgrade.out.log"),
        "StandardErrorPath": str(logs / "upgrade.out.log"),
    }
    folder = cfg.data_dir / "launchd"
    ensure_private_dir(folder)
    return _load(_runner(run), folder, name, job, uid, sleep)
