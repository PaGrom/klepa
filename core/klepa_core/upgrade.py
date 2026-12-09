"""Moving an installed Klepa to a newer release (the installer design, section 6; docs/architecture.md: Upgrade).

The new release goes into a venv of its own beside the current one, so a version that does not pass the start gate
is undone by pointing the agents back: nothing of the old version was changed. Core's databases are copied aside
while Core is stopped, since the new Core may migrate them; when the pinned OpenClaw changes, so is the gateway's state.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import plistlib
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from . import releases
from .app import AlreadyRunning, acquire_lock
from .config import Config, ConfigError, read_service_token
from .instance import label, program_root
from .keys import ensure_private_dir
from .watchdog import BRIEF_NAME, _send, note_planned_restart

GATE_SECONDS = 600.0  # the new Core passes its start gate within ten minutes, or is rolled back
GATE_POLL_SECONDS = 5.0
ASIDE_PREFIX = "before-upgrade-"
KEEP_ASIDE = 2
# The venvs an install has had: `venv` from before versioned venvs, then one per version. An instance's folder never
# matches, since instance names have no dots.
VENV = re.compile(r"venv(-\d+\.\d+\.\d+)?")
HOST_STATE = "host-state"
LOCK_NAME = "upgrade.lock"
LOG_NAME = "upgrade.log"
BUILD_SECONDS = 1800.0  # Python, the locked dependencies and Core's wheel; a slow line takes long
STOP_SECONDS = 60.0  # launchd's bootout gives Core 20 s before it kills it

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


class Outcome(StrEnum):
    UPGRADED = "upgraded"
    CURRENT = "current"  # nothing newer than what runs
    FAILED_EARLY = "failed_early"  # the new version could not be made ready; Core was never stopped
    ROLLED_BACK = "rolled_back"
    STUCK = "stuck"  # the rollback failed too: the owner is needed at the Mac


def _run(argv: Sequence[str], *, timeout: float = 600.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(argv), capture_output=True, text=True, check=False, timeout=timeout)


class _Steps:
    """What the upgrade does, said to the person (or the job's log) and kept in logs/upgrade.log."""

    def __init__(self, cfg: Config, say: Callable[[str], None], clock: Callable[[], float]) -> None:
        self.say, self.clock = say, clock
        logs = cfg.data_dir / "logs"
        ensure_private_dir(logs)
        self.path = logs / LOG_NAME

    def __call__(self, line: str) -> None:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.clock()))
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as log:
            log.write(f"{stamp} {line}\n")
        self.say(line)

    def ran(self, what: str, result: subprocess.CompletedProcess[str]) -> bool:
        if result.returncode == 0:
            return True
        self(f"{what} failed ({result.returncode}): {(result.stderr or '').strip()[-2000:]}")
        return False


class _Owner:
    """Tells the owner through the service bot, the way the watchdog does: Core is down or restarting meanwhile."""

    def __init__(self, cfg: Config, send: Callable[[str, int, str], bool], steps: _Steps) -> None:
        self.cfg, self.send, self.steps = cfg, send, steps
        brief = _read_brief(cfg.data_dir)
        self.chat = brief.get("chat_id") if isinstance(brief, dict) else None
        self.api_root = str(brief.get("api_root") or cfg.service_api_root) if isinstance(brief, dict) else ""

    def tell(self, key: str, **values: object) -> None:
        if not isinstance(self.chat, int) or self.cfg.service_token_file is None:
            self.steps("the owner is not told: no service bot bound")
            return
        try:
            token = read_service_token(self.cfg)
        except ConfigError as exc:
            self.steps(f"the owner is not told: {exc}")
            return
        text = self.cfg.locale.service_text(key, **values)
        url = f"{self.api_root.rstrip('/')}/bot{token}/sendMessage"
        if not self.send(url, self.chat, text):
            self.steps("the owner could not be told: sendMessage failed")


@contextlib.contextmanager
def _held(path: Path) -> Iterator[None]:
    try:
        fd = acquire_lock(path)
    except AlreadyRunning:
        raise UpgradeError("an upgrade is running already") from None
    try:
        yield
    finally:
        os.close(fd)


def _download_installer(version: str, work: Path, get: Callable[[str], bytes]) -> Path:
    """The release's install.sh, checked against its SHA256SUMS before it may run."""
    script = get(releases.asset_url(version, "install.sh"))
    wanted = releases.sums(get(releases.asset_url(version, "SHA256SUMS")).decode("utf-8", "replace"))
    if wanted.get("install.sh") != hashlib.sha256(script).hexdigest():
        raise UpgradeError(f"install.sh of {version} does not match the release's SHA-256; nothing was changed")
    path = work / "install.sh"
    path.write_bytes(script)
    return path


def _wait_stopped(cfg: Config, clock: Callable[[], float], sleep: Callable[[float], None]) -> bool:
    """Core is gone once its lock is free."""
    started = clock()
    while True:
        try:
            os.close(acquire_lock(cfg.data_dir / "core.lock"))
            return True
        except AlreadyRunning:
            if clock() - started >= STOP_SECONDS:
                return False
            sleep(1.0)


def upgrade(
    cfg: Config,
    config_path: Path,
    *,
    to: str | None = None,
    venv: Path | None = None,
    say: Callable[[str], None] = print,
    run: Runner = _run,
    get: Callable[[str], bytes] = releases._get,
    send: Callable[[str, int, str], bool] = _send,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
    agents_dir: Path | None = None,
    root: Path | None = None,
    uid: int | None = None,
) -> Outcome:
    """Move this Klepa to `to` (the latest release when None); the steps of the installer design, section 6."""
    ensure_private_dir(cfg.data_dir)
    with _held(cfg.data_dir / LOCK_NAME):
        steps = _Steps(cfg, say, clock)
        root = root or program_root(cfg.instance)
        old_py = core_python(cfg.instance, agents_dir)
        current = installed_version(old_py, run)
        if to is None:
            latest = releases.latest(get=get)
            to = current if latest is None else latest.version
        if not releases.newer(to, current):
            steps(f"Klepa {current} is installed; {to} is not newer")
            return Outcome.CURRENT
        steps(f"upgrade {current} -> {to}")
        owner = _Owner(cfg, send, steps)
        new_py = (venv or root / f"venv-{to}") / "bin" / "python"
        if venv is None:
            with tempfile.TemporaryDirectory(prefix="klepa-upgrade-") as work:
                script = _download_installer(to, Path(work), get)
                steps(f"building {new_py.parent.parent} with the release's install.sh")
                built = run(["/bin/bash", str(script), "--root", str(root), "--build-venv"], timeout=BUILD_SECONDS)
            if not steps.ran("install.sh --build-venv", built):
                owner.tell("upgrade_not_done", version=to, log=steps.path)
                return Outcome.FAILED_EARLY
        try:
            ready = installed_version(new_py, run)
        except UpgradeError as exc:
            ready = str(exc)
        if ready != to:
            steps(f"the new venv is not Klepa {to}: {ready}")
            owner.tell("upgrade_not_done", version=to, log=steps.path)
            return Outcome.FAILED_EARLY
        own_gateway = cfg.host is not None and cfg.host.gateway == "launchd"
        pin_changed = own_gateway and pinned_openclaw(new_py, run) != pinned_openclaw(old_py, run)
        return _switch(cfg, config_path, steps, owner, run, clock, sleep, uid,
                       old_py=old_py, new_py=new_py, current=current, to=to, pin_changed=pin_changed,
                       root=root)  # fmt: skip


def _stop(cfg: Config, run: Runner, uid: int | None) -> None:
    target = f"gui/{os.getuid() if uid is None else uid}"
    for part in ("watchdog", "core"):  # the watchdog first: Core's stop is no outage
        run(["launchctl", "bootout", f"{target}/{label(cfg.instance, part)}"])
    note_planned_restart(cfg.data_dir)


def _start(python: Path, config_path: Path, run: Runner, steps: _Steps, *, host: bool) -> bool:
    base = [str(python), "-m", "klepa_core"]
    if host and not steps.ran(
        f"{python} host install", run([*base, "host", "install", "--config", str(config_path)], timeout=BUILD_SECONDS)
    ):
        return False
    service = [*base, "service", "install", "--config", str(config_path), "--python", str(python)]
    return steps.ran(f"{python} service install", run(service, timeout=600.0))


def _switch(
    cfg: Config,
    config_path: Path,
    steps: _Steps,
    owner: _Owner,
    run: Runner,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    uid: int | None,
    *,
    old_py: Path,
    new_py: Path,
    current: str,
    to: str,
    pin_changed: bool,
    root: Path,
) -> Outcome:
    steps("stopping Core")
    stopped_at = clock()
    _stop(cfg, run, uid)
    if not _wait_stopped(cfg, clock, sleep):
        steps("Core did not stop; starting it again as it was")
        if not _start(old_py, config_path, run, steps, host=False):
            owner.tell("upgrade_stuck", version=to, log=steps.path)
            return Outcome.STUCK
        owner.tell("upgrade_not_done", version=to, log=steps.path)
        return Outcome.FAILED_EARLY
    aside = copy_aside(cfg, current, with_host_state=pin_changed, clock=clock)
    steps(f"databases copied aside into {aside}")
    since = clock()
    if _start(new_py, config_path, run, steps, host=pin_changed):
        steps(f"waiting up to {int(GATE_SECONDS)} s for Klepa {to} to pass its start gate")
        if wait_for_gate(cfg.data_dir, to, since, cfg.host is not None, clock=clock, sleep=sleep):
            steps(f"Klepa {to} passed its start gate")
            owner.tell("upgrade_done", version=to)
            for path in prune(root, cfg.data_dir, keep=[new_py.parent.parent, old_py.parent.parent]):
                steps(f"removed {path}")
            return Outcome.UPGRADED
        steps(f"Klepa {to} did not pass its start gate")
    steps(f"rolling back to {current}")
    _stop(cfg, run, uid)
    if not _wait_stopped(cfg, clock, sleep):
        steps("the new Core did not stop")
        owner.tell("upgrade_stuck", version=to, log=steps.path)
        return Outcome.STUCK
    restore_aside(cfg, aside)
    if not _start(old_py, config_path, run, steps, host=pin_changed):
        owner.tell("upgrade_stuck", version=to, log=steps.path)
        return Outcome.STUCK
    local = datetime.fromtimestamp(stopped_at, ZoneInfo(cfg.timezone)).strftime("%H:%M")
    owner.tell("upgrade_rolled_back", version=to, previous=current, since=local, log=steps.path)
    return Outcome.ROLLED_BACK
