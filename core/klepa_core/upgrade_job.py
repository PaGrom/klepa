"""The upgrade the owner's press starts (the installer design, section 6): a launchd job of its own, run once.

Core cannot run its own upgrade: the upgrade stops Core and starts another one. So Core writes a one-shot agent that
runs `klepa_core upgrade` from Core's own python and loads it; the job outlives Core and tells the owner the outcome
itself (upgrade.py). The agent stays after it has run; the next upgrade replaces it.
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from pathlib import Path

from .config import Config
from .instance import label
from .keys import ensure_private_dir
from .macos import Runner, _agents, _load, _runner


def start(
    cfg: Config,
    config_path: Path,
    version: str,
    *,
    python: Path | None = None,
    agents_dir: Path | None = None,
    run: Runner | None = None,
    uid: int | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> Path:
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
        ],
        "RunAtLoad": True,
        "StandardOutPath": str(logs / "upgrade.out.log"),
        "StandardErrorPath": str(logs / "upgrade.out.log"),
    }
    agents = _agents(agents_dir)
    agents.mkdir(parents=True, exist_ok=True)
    return _load(_runner(run), agents, name, job, uid, sleep)
