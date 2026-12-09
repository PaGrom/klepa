"""Moving an installed Klepa to a newer release (the installer design, section 6; docs/architecture.md: Upgrade).

The new release goes into a venv of its own beside the current one, so a version that does not pass the start gate
is undone by pointing the agents back: nothing of the old version was changed. Core's databases are copied aside
while Core is stopped, since the new Core may migrate them; when the pinned OpenClaw changes, so is the gateway's state.
"""

from __future__ import annotations

import json
import plistlib
import re
import shutil
import sqlite3
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .config import Config
from .instance import label
from .keys import ensure_private_dir
from .watchdog import BRIEF_NAME

GATE_SECONDS = 600.0  # the new Core passes its start gate within ten minutes, or is rolled back
GATE_POLL_SECONDS = 5.0
ASIDE_PREFIX = "before-upgrade-"
KEEP_ASIDE = 2
# The venvs an install has had: `venv` from before versioned venvs, then one per version. An instance's folder never
# matches, since instance names have no dots.
VENV = re.compile(r"venv(-\d+\.\d+\.\d+)?")
HOST_STATE = "host-state"

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


class UpgradeError(Exception):
    """The upgrade cannot start or go on. The message says what to do."""


def _agent(instance: str | None, agents_dir: Path | None) -> dict[str, Any]:
    agents = agents_dir or Path.home() / "Library" / "LaunchAgents"
    path = agents / f"{label(instance, 'core')}.plist"
    try:
        agent: dict[str, Any] = plistlib.loads(path.read_bytes())
    except FileNotFoundError:
        raise UpgradeError(f"Klepa is not installed here: no {path}") from None
    return agent


def core_python(instance: str | None, agents_dir: Path | None = None) -> Path:
    """The python Core's agent runs: the venv of the version installed now."""
    return Path(_agent(instance, agents_dir)["ProgramArguments"][0])


def core_config(instance: str | None, agents_dir: Path | None = None) -> Path:
    argv = _agent(instance, agents_dir)["ProgramArguments"]
    return Path(argv[argv.index("--config") + 1])


def _ask(python: Path, code: str, run: Runner, what: str) -> str:
    result = run([str(python), "-I", "-c", code], timeout=120)
    answer = result.stdout.strip() if result.returncode == 0 else ""
    if not answer:
        raise UpgradeError(f"{python} cannot tell its {what}: {result.stderr.strip()[-300:]}")
    return answer


def installed_version(python: Path, run: Runner) -> str:
    return _ask(python, "import klepa_core; print(klepa_core.__version__)", run, "Klepa version")


def pinned_openclaw(python: Path, run: Runner) -> str:
    code = "from klepa_core.host.runtime import OPENCLAW_VERSION; print(OPENCLAW_VERSION)"
    return _ask(python, code, run, "pinned OpenClaw")


def gate_passed(brief: Mapping[str, Any] | None, version: str, since: float, has_host: bool) -> bool:
    """The new Core's own brief, written after the switch, with its gateway RUNNING: a brief the old Core left never
    passes."""
    if not isinstance(brief, Mapping) or brief.get("core_version") != version:
        return False
    beat = brief.get("beat_at")
    if not isinstance(beat, int | float) or beat <= since:
        return False
    return not has_host or brief.get("host") == "RUNNING"


def _read_brief(data_dir: Path) -> Any:
    try:
        return json.loads((data_dir / BRIEF_NAME).read_text())
    except (OSError, ValueError):
        return None


def wait_for_gate(
    data_dir: Path,
    version: str,
    since: float,
    has_host: bool,
    *,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
    timeout: float = GATE_SECONDS,
) -> bool:
    while True:
        if gate_passed(_read_brief(data_dir), version, since, has_host):
            return True
        if clock() - since >= timeout:
            return False
        sleep(GATE_POLL_SECONDS)


def _databases(cfg: Config) -> list[Path]:
    return [cfg.core_db_path, cfg.journal_path]


def copy_aside(
    cfg: Config, from_version: str, *, with_host_state: bool, clock: Callable[[], float] = time.time
) -> Path:
    """Copies of Core's databases, taken while Core is stopped, and of the gateway's state when OpenClaw changes."""
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(clock()))
    aside = cfg.data_dir / f"{ASIDE_PREFIX}{from_version}-{stamp}"
    aside.mkdir(mode=0o700)
    ensure_private_dir(aside)
    for path in _databases(cfg):
        if not path.exists():
            continue
        source = sqlite3.connect(path)
        target = sqlite3.connect(aside / path.name)
        try:
            source.backup(target)  # one self-contained file, whatever the WAL holds
        finally:
            target.close()
            source.close()
    state = cfg.host_dir / "state"
    if with_host_state and state.is_dir():
        shutil.copytree(state, aside / HOST_STATE, symlinks=True)
    return aside


def restore_aside(cfg: Config, aside: Path) -> None:
    """Put the copies back, Core stopped: the old Core starts on the schema it knows."""
    for path in _databases(cfg):
        copy = aside / path.name
        if not copy.exists():
            continue
        for suffix in ("-wal", "-shm"):
            Path(f"{path}{suffix}").unlink(missing_ok=True)
        shutil.copy2(copy, path)
    state = aside / HOST_STATE
    if state.is_dir():
        target = cfg.host_dir / "state"
        shutil.rmtree(target, ignore_errors=True)
        shutil.copytree(state, target, symlinks=True)


def prune(root: Path, data_dir: Path, keep: Sequence[Path]) -> list[Path]:
    """Remove the venvs no agent uses and all but the last two copies aside."""
    removed: list[Path] = []
    kept = {path.resolve() for path in keep}
    for path in sorted(root.iterdir()) if root.is_dir() else []:
        if VENV.fullmatch(path.name) and path.is_dir() and not path.is_symlink() and path.resolve() not in kept:
            shutil.rmtree(path)
            removed.append(path)
    asides = [path for path in data_dir.glob(f"{ASIDE_PREFIX}*") if path.is_dir()]
    asides.sort(key=lambda path: path.name.rsplit("-", 1)[-1])  # by when, whatever version each came from
    for path in asides[:-KEEP_ASIDE]:
        shutil.rmtree(path)
        removed.append(path)
    return removed
