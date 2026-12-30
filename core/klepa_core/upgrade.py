"""Moving an installed Klepa to a newer release (the installer design, section 6; docs/architecture.md: Upgrade).

The new release goes into a venv of its own beside the current one, so a version that does not pass the start gate
is undone by pointing the agents back: nothing of the old version was changed. Core's databases are copied aside
while Core is stopped, since the new Core may migrate them; when the pinned OpenClaw changes, so is the gateway's state.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import os
import plistlib
import re
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import threading
import time
import tomllib
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, TypeGuard
from zoneinfo import ZoneInfo

from . import releases
from .app import AlreadyRunning, _own_gateway, acquire_lock
from .config import Config, ConfigError, read_service_token
from .events import utc_now_iso
from .host import gatewaycall
from .host.limits import used_up_until
from .host.runtime import HostRuntimeError
from .instance import label, program_root
from .keys import ensure_private_dir
from .macos import _load
from .upgrade_job import NEWS_DONE, NEWS_NAME, NEWS_WITH_RESUME, STARTING_KEY, keep_news
from .watchdog import BRIEF_NAME, _send, note_planned_restart, send_to

GATE_SECONDS = 600.0  # the new Core passes its start gate within ten minutes, or is rolled back
GATE_POLL_SECONDS = 5.0
ASIDE_PREFIX = "before-upgrade-"
KEEP_ASIDE = 2
# The venvs an install has had: `venv` from before versioned venvs, then one per version. An instance's folder never
# matches, since instance names have no dots.
VENV = re.compile(r"venv(-\d+\.\d+\.\d+)?")
# The gateway's runtimes, one folder per Node and per OpenClaw lockfile (host/runtime.py: Runtime).
RUNTIME = re.compile(r"node-v\d+\.\d+\.\d+|openclaw-\d+\.\d+\.\d+-[0-9a-f]{12}")
REMOVING = ".removing"  # an old runtime on its way out: never taken for a whole one if that stops halfway
HOST_STATE = "host-state"
STATE_VERSION = "state.version"  # host/runtime.py keeps it in the host folder
LOCK_NAME = "upgrade.lock"
LOG_NAME = "upgrade.log"
BUILD_SECONDS = 1800.0  # Python, the locked dependencies and Core's wheel; a slow line takes long
USAGE_SECONDS = 30.0  # the gateway asks the provider
USAGE_FRESH_SECONDS = 120.0  # what the gateway asked the provider longer ago is asked for again
USAGE_AGAIN_SECONDS = 5.0
USAGE_TRIES = 2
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
    try:
        result = run([str(python), "-I", "-c", code], timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        raise UpgradeError(f"{python} cannot tell its {what}: {exc}") from None
    answer = result.stdout.strip() if result.returncode == 0 else ""
    if not answer:
        raise UpgradeError(f"{python} cannot tell its {what}: {result.stderr.strip()[-300:]}")
    return answer


def installed_version(python: Path, run: Runner) -> str:
    return _ask(python, "import klepa_core; print(klepa_core.__version__)", run, "Klepa version")


def runtime_pins(python: Path, run: Runner) -> str:
    """What the gateway's runtime folder is keyed by: Node, OpenClaw and the lockfile that ships with Core."""
    code = (
        "from klepa_core.host.runtime import NODE_VERSION, OPENCLAW_VERSION, lock_tag; "
        "print(NODE_VERSION, OPENCLAW_VERSION, lock_tag())"
    )
    return _ask(python, code, run, "pinned runtime")


def gate_passed(brief: Mapping[str, Any] | None, version: str, since: float, has_host: bool) -> bool:
    """The new Core's own brief, written after the switch, with its gateway RUNNING, or paused and well, which it calls
    the same (app._gate_of): a brief the old Core left never passes."""
    return _of_the_new_core(brief, version, since) and (not has_host or brief.get("host") == "RUNNING")


def gate_reason(brief: Mapping[str, Any] | None, version: str, since: float) -> str | None:
    """Why the new Core's gateway failed last, by its own brief: the rollback puts its events away (#840)."""
    reason = brief.get("host_reason") if _of_the_new_core(brief, version, since) else None
    return reason if isinstance(reason, str) else None


def _of_the_new_core(brief: Mapping[str, Any] | None, version: str, since: float) -> TypeGuard[Mapping[str, Any]]:
    if not isinstance(brief, Mapping) or brief.get("core_version") != version:
        return False
    beat = brief.get("beat_at")
    return isinstance(beat, int | float) and beat > since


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
    started: float | None = None,
) -> bool:
    """`since`: the switch, which the new brief must be newer than; `started`: when the new Core was started, from
    which its ten minutes count (a host install before it may take longer)."""
    begin = since if started is None else started
    while True:
        if gate_passed(_read_brief(data_dir), version, since, has_host):
            return True
        if clock() - begin >= timeout:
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
        if (cfg.host_dir / STATE_VERSION).exists():  # which OpenClaw the state was made ready for
            shutil.copy2(cfg.host_dir / STATE_VERSION, aside / STATE_VERSION)
    return aside


def restore_aside(cfg: Config, aside: Path) -> None:
    """Put the copies back, Core stopped: the old Core starts on the schema it knows."""
    for path in _databases(cfg):
        copy = aside / path.name
        if not copy.exists():
            continue
        for suffix in ("-wal", "-shm"):
            Path(f"{path}{suffix}").unlink(missing_ok=True)
        part = path.with_name(f".{path.name}.restoring")
        shutil.copy2(copy, part)
        os.replace(part, path)  # a run killed midway leaves the database whole, old or new
    state = aside / HOST_STATE
    if state.is_dir():
        target = cfg.host_dir / "state"
        shutil.rmtree(target, ignore_errors=True)
        shutil.copytree(state, target, symlinks=True)
        version = cfg.host_dir / STATE_VERSION
        if (aside / STATE_VERSION).exists():
            shutil.copy2(aside / STATE_VERSION, version)
        else:
            version.unlink(missing_ok=True)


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


def runtime_folders(python: Path, run: Runner) -> set[str]:
    """The names of the Node and the OpenClaw folder that this version's gateway runs from."""
    code = (
        "import json, pathlib; from klepa_core.host.runtime import Runtime; r = Runtime(pathlib.Path('/')); "
        "print(json.dumps([r.node_dir.name, r.openclaw_dir.name]))"
    )
    return set(json.loads(_ask(python, code, run, "runtime folders")))


def _made(path: Path) -> float:
    """When an OpenClaw folder was made here. A Node folder cannot be asked: unpacking gives it its archive's date, and
    on macOS that becomes its birth too."""
    stat = path.lstat()
    return float(getattr(stat, "st_birthtime", stat.st_ctime))


def _to_come(path: Path, current: Sequence[Path]) -> bool:
    """A folder of a version after the one that runs: live tests of a version to come build here too. The same
    OpenClaw with another lockfile goes by when it was made."""
    kind, version = _version(path)
    [now] = [each for each in current if _version(each)[0] == kind]
    running = _version(now)[1]
    return version > running or (version == running and _made(path) > _made(now))


def _version(path: Path) -> tuple[str, list[int]]:
    """node-v24.24.0 -> node, [24, 24, 0]; openclaw-2026.12.16-<hash> -> openclaw, [2026, 12, 16]."""
    kind, version = path.name.split("-")[:2]
    return kind, [int(part) for part in version.removeprefix("v").split(".")]


def _shared_runtime(cfg: Config, folder: Path, agents: Path) -> bool:
    """Another install on this Mac runs its gateway from `folder`, or its config cannot be read to say so."""
    own = f"{label(cfg.instance, 'core')}.plist"
    for plist in agents.glob("klepa*.core.plist"):
        if plist.name == own:
            continue
        try:
            argv = plistlib.loads(plist.read_bytes())["ProgramArguments"]
            config = tomllib.loads(Path(argv[argv.index("--config") + 1]).read_text())
            chosen = config.get("host", {}).get("runtime_dir")  # without it, the folder of its own program root
            if chosen is not None and Path(chosen).expanduser().resolve() == folder.resolve():
                return True
        except Exception:  # whatever is wrong with it: it cannot be asked
            return True
    return False


def prune_runtimes(cfg: Config, root: Path, agents: Path, old_py: Path, new_py: Path, run: Runner) -> list[Path]:
    """Remove the Node and OpenClaw folders of versions before the two kept ones (#115). A running gateway loads parts
    of its OpenClaw late, so nothing goes while any process runs from a folder that would. Only Klepa's own runtime
    folder is looked at, and only the names it gives there; in doubt everything stays, until the next upgrade."""
    folder = root / "openclaw"
    if cfg.host is None or cfg.host.runtime_dir != folder or folder.is_symlink() or not folder.is_dir():
        return []
    if _shared_runtime(cfg, folder, agents):
        return []
    current, before = runtime_folders(new_py, run), runtime_folders(old_py, run)
    if not all((folder / name).is_dir() and RUNTIME.fullmatch(name) for name in current):
        return []
    if len(current) != 2 or len(before) != 2:
        return []
    for half in folder.glob(f"*{REMOVING}"):
        if RUNTIME.fullmatch(half.name.removesuffix(REMOVING)) and half.is_dir() and not half.is_symlink():
            shutil.rmtree(half)
    wrapper = folder / "bin" / "klepa-openclaw"
    named = wrapper.read_text() if wrapper.is_file() else ""
    going = [
        path
        for path in sorted(folder.iterdir())
        if RUNTIME.fullmatch(path.name)
        and path.is_dir()
        and not path.is_symlink()
        and path.name not in current | before
        and path.name not in named
        and not _to_come(path, [folder / name for name in current])
    ]
    if not going:
        return []
    running = run(["ps", "-axww", "-o", "command="], timeout=60)
    if running.returncode != 0 or not running.stdout or any(path.name in running.stdout for path in going):
        return []
    for path in going:
        half = path.with_name(path.name + REMOVING)
        path.rename(half)
        shutil.rmtree(half)
    return going


class Outcome(StrEnum):
    UPGRADED = "upgraded"
    CURRENT = "current"  # nothing newer than what runs
    FAILED_EARLY = "failed_early"  # the new version could not be made ready; Core was never stopped
    ROLLED_BACK = "rolled_back"
    LIMITED = "limited"  # the model's usage limit is used up: it did not begin (#1164)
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

    def __init__(self, cfg: Config, send: Callable[..., bool | None], steps: _Steps) -> None:
        self.cfg, self.send, self.steps = cfg, send, steps
        brief = _read_brief(cfg.data_dir)
        self.chat = brief.get("chat_id") if isinstance(brief, dict) else None
        self.api_root = str(brief.get("api_root") or cfg.service_api_root) if isinstance(brief, dict) else ""
        # one-bot mode: the family bot's System tab, or the mark without it
        self.thread = brief.get("thread") if isinstance(brief, dict) else None
        self.mark = brief.get("mark") if isinstance(brief, dict) else None

    def tell(self, key: str, **values: object) -> None:
        """What cannot be sent is kept for Core (#841), which says it once it runs. So is what names a button, and that
        it is done: Core, which is up by then, says with it what is new (#1148)."""
        if key in (NEWS_WITH_RESUME, NEWS_DONE):
            with contextlib.suppress(Exception):  # else it is said here: no fault takes back an upgrade that passed
                withdraw_starting(self.cfg)
                keep_news(self.cfg, key, values, self.steps.clock())
                return
        if self._send(key, **values):
            with contextlib.suppress(OSError):  # an older upgrade's is no news any more
                (self.cfg.data_dir / NEWS_NAME).unlink(missing_ok=True)
            return
        try:
            # by the time Core can say it, the old version runs again after all: no call for help then
            later = "upgrade_rolled_back" if key == "upgrade_stuck" else key
            keep_news(self.cfg, later, values, self.steps.clock())
        except OSError as exc:
            self.steps(f"nor can it be kept for later: {type(exc).__name__}")

    def _send(self, key: str, **values: object) -> bool:
        if not isinstance(self.chat, int) or self.cfg.service_token_file is None:
            self.steps("the owner is not told: no service bot bound")
            return False
        withdraw_starting(self.cfg)
        try:
            token = read_service_token(self.cfg)
        except ConfigError as exc:
            self.steps(f"the owner is not told: {exc}")
            return False
        text = self.cfg.locale.service_text(key, **values)
        url = f"{self.api_root.rstrip('/')}/bot{token}/sendMessage"
        if send_to(self.send, url, self.chat, text, self.thread, self.mark):
            return True
        self.steps("the owner could not be told: sendMessage failed; Core tells them once it can")
        return False


def withdraw_starting(cfg: Config) -> None:
    """Core's own "upgrading" line, when it has not left by now, would come after the outcome: it never leaves
    (#189)."""
    if not cfg.core_db_path.exists():
        return
    try:
        with contextlib.closing(sqlite3.connect(cfg.core_db_path, timeout=10)) as conn, conn:
            conn.execute(
                "UPDATE outbound SET state='FAILED', last_error='withdrawn', updated_at=? "
                "WHERE substr(idempotency_key, 1, ?) = ? AND state IN ('PENDING', 'RETRY_WAIT')",
                (utc_now_iso(), len(STARTING_KEY), STARTING_KEY),
            )
    except sqlite3.Error:
        pass  # a line out of order is no reason to stop an upgrade


def tell_owner(cfg: Config, key: str, **values: object) -> None:
    """For the job the owner's press started: what went wrong before the upgrade could tell them itself."""
    steps = _Steps(cfg, lambda line: None, time.time)
    _Owner(cfg, _send, steps).tell(key, **values)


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


def _usage(cfg: Config) -> Mapping[str, Any]:
    """What the running gateway knows of the account's usage limits; no turn runs. It answers with what it asked the
    provider last, and asks anew meanwhile."""
    return gatewaycall.call_blocking(_own_gateway(cfg), "usage.status", {}, seconds=USAGE_SECONDS)


def _used_up_until(
    cfg: Config,
    usage: Callable[[Config], Mapping[str, Any]],
    steps: _Steps,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> float | None:
    """#1164: the new version's start gate asks the model, and people wait meanwhile: not while its limit is used up.
    What cannot be told stops no upgrade, for the gate takes a used-up limit too."""
    if cfg.host is None or cfg.host.model is None:
        return None
    try:
        answer = usage(cfg)
        for _ in range(USAGE_TRIES):
            asked = answer.get("updatedAt")
            if not isinstance(asked, int | float) or clock() - asked / 1000 <= USAGE_FRESH_SECONDS:
                break
            sleep(USAGE_AGAIN_SECONDS)
            answer = usage(cfg)
        return used_up_until(answer, cfg.host.model.split("/", 1)[0], clock())
    except (HostRuntimeError, ConfigError, OSError) as exc:
        steps(f"the model's usage limit could not be asked for: {type(exc).__name__}")
        return None


def upgrade(
    cfg: Config,
    config_path: Path,
    *,
    to: str | None = None,
    venv: Path | None = None,
    say: Callable[[str], None] = print,
    run: Runner = _run,
    get: Callable[[str], bytes] = releases._get,
    send: Callable[..., bool | None] = _send,
    usage: Callable[[Config], Mapping[str, Any]] = _usage,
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
        try:
            if to is None:
                latest = releases.latest(get=get)
                to = current if latest is None else latest.version
            to = "{}.{}.{}".format(*releases.parse_version(to))
        except (OSError, ValueError) as exc:
            raise UpgradeError(f"which release to install cannot be told: {exc}") from None
        if not releases.newer(to, current):
            steps(f"Klepa {current} is installed; {to} is not newer")
            return Outcome.CURRENT
        steps(f"upgrade {current} -> {to}")
        owner = _Owner(cfg, send, steps)
        until = _used_up_until(cfg, usage, steps, clock, sleep)
        if until is not None:
            at = cfg.locale.moment(datetime.fromtimestamp(until, ZoneInfo(cfg.timezone)))
            steps(f"not begun: the model's usage limit is used up until {at}; Klepa {current} runs as before")
            owner.tell("upgrade_limited", version=to, until=at)
            return Outcome.LIMITED
        new_py = (venv or root / f"venv-{to}") / "bin" / "python"
        if venv is None:
            with tempfile.TemporaryDirectory(prefix="klepa-upgrade-") as work:
                try:
                    script = _download_installer(to, Path(work), get)
                except (OSError, ValueError) as exc:
                    raise UpgradeError(f"the release {to} cannot be downloaded: {exc}") from None
                steps(f"building {new_py.parent.parent} with the release's install.sh")
                try:
                    built = run(["/bin/bash", str(script), "--root", str(root), "--build-venv"], timeout=BUILD_SECONDS)
                except (OSError, subprocess.SubprocessError) as exc:
                    built = subprocess.CompletedProcess([], 1, "", str(exc))
            if not steps.ran("install.sh --build-venv", built):
                owner.tell("upgrade_not_done", version=to, log=steps.path)
                return Outcome.FAILED_EARLY
        try:
            ready = installed_version(new_py, run)
            own_gateway = cfg.host is not None
            pins_changed = own_gateway and runtime_pins(new_py, run) != runtime_pins(old_py, run)
        except UpgradeError as exc:
            ready, pins_changed = str(exc), False
        if ready != to:
            steps(f"the new venv is not Klepa {to}: {ready}")
            owner.tell("upgrade_not_done", version=to, log=steps.path)
            return Outcome.FAILED_EARLY
        switch = _Switch(cfg, config_path, steps, owner, run, clock, sleep, uid, agents_dir,
                         old_py=old_py, new_py=new_py, current=current, to=to, pins_changed=pins_changed,
                         root=root)  # fmt: skip
        with _signals_held():
            return switch.go()


@contextlib.contextmanager
def _signals_held() -> Iterator[None]:
    """A closed terminal or Ctrl-C must not stop an upgrade between stopping Core and starting one again."""
    held = (signal.SIGINT, signal.SIGHUP, signal.SIGTERM)
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    before = {sig: signal.signal(sig, signal.SIG_IGN) for sig in held}
    try:
        yield
    finally:
        for sig, handler in before.items():
            signal.signal(sig, handler)


class _Switch:
    """From stopping Core to a Core running again: the new version, or the old one put back."""

    def __init__(
        self,
        cfg: Config,
        config_path: Path,
        steps: _Steps,
        owner: _Owner,
        run: Runner,
        clock: Callable[[], float],
        sleep: Callable[[float], None],
        uid: int | None,
        agents_dir: Path | None,
        *,
        old_py: Path,
        new_py: Path,
        current: str,
        to: str,
        pins_changed: bool,
        root: Path,
    ) -> None:
        self.cfg, self.config_path, self.steps, self.owner, self.run = cfg, config_path, steps, owner, run
        self.clock, self.sleep, self.uid, self.agents_dir = clock, sleep, uid, agents_dir
        self.target = f"gui/{os.getuid() if uid is None else uid}"
        self.old_py, self.new_py, self.current, self.to, self.pins_changed, self.root = (
            old_py, new_py, current, to, pins_changed, root,
        )  # fmt: skip
        self.stopped_at = clock()

    def go(self) -> Outcome:
        steps, cfg = self.steps, self.cfg
        steps("stopping Core")
        self.stopped_at = self.clock()
        aside: Path | None = None
        passed = False
        try:
            if not self._stop():
                steps("Core did not stop; starting it again as it was")
                if not self._start(self.old_py):
                    return self._stuck()
                self.owner.tell("upgrade_not_done", version=self.to, log=steps.path)
                return Outcome.FAILED_EARLY
            withdraw_starting(cfg)  # before the copy, which a rollback puts back
            aside = copy_aside(cfg, self.current, with_host_state=self.pins_changed, clock=self.clock)
            steps(f"databases copied aside into {aside}")
            since = self.clock()
            if self._start(self.new_py):
                steps(f"waiting up to {int(GATE_SECONDS)} s for Klepa {self.to} to pass its start gate")
                if wait_for_gate(cfg.data_dir, self.to, since, cfg.host is not None, clock=self.clock,
                                 sleep=self.sleep, started=self.clock()):  # fmt: skip
                    steps(f"Klepa {self.to} passed its start gate")
                    paused = (_read_brief(cfg.data_dir) or {}).get("paused") is True
                    passed = True  # first: no fault in telling it takes the upgrade back
                    self.owner.tell("upgrade_done_paused" if paused else "upgrade_done", version=self.to)
                else:
                    reason = gate_reason(_read_brief(cfg.data_dir), self.to, since)
                    steps(f"Klepa {self.to} did not pass its start gate" + (f": {reason}" if reason else ""))
        except BaseException as exc:  # anything at all: Core must not stay down
            steps(f"the upgrade stopped: {type(exc).__name__}: {exc}")
        if not passed:
            return self._roll_back(aside)
        self._prune()  # outside the try: nothing here may take back an upgrade the owner was told is done
        return Outcome.UPGRADED

    def _prune(self) -> None:
        """What no kept version needs goes. The owner was told the upgrade is done: a failure here is only logged."""
        keep = [self.new_py.parent.parent, self.old_py.parent.parent]
        agents = self.agents_dir or Path.home() / "Library" / "LaunchAgents"
        parts: tuple[Callable[[], list[Path]], ...] = (
            functools.partial(prune, self.root, self.cfg.data_dir, keep),
            functools.partial(prune_runtimes, self.cfg, self.root, agents, self.old_py, self.new_py, self.run),
        )
        for part in parts:
            try:
                for path in part():
                    self.steps(f"removed {path}")
            except Exception as exc:
                with contextlib.suppress(Exception):  # a full disk refuses the log too
                    self.steps(f"some old files stay: {type(exc).__name__}: {exc}")

    def _roll_back(self, aside: Path | None) -> Outcome:
        steps = self.steps
        steps(f"rolling back to {self.current}")
        try:
            if not self._stop():
                steps("the new Core did not stop")
                return self._stuck()
            if aside is not None:
                restore_aside(self.cfg, aside)
            if not self._start(self.old_py):
                return self._stuck()
        except BaseException as exc:
            steps(f"the rollback stopped: {type(exc).__name__}: {exc}")
            return self._stuck()
        self.owner.tell("upgrade_rolled_back", **self._undone())
        failed = self.new_py.parent.parent
        if (  # the klepa command's fallback takes the newest venv that imports Core: never the one that failed (#242)
            failed.parent.resolve() == self.root.resolve()  # Klepa's own venv-X only, never one --venv named
            and VENV.fullmatch(failed.name)
            and failed.resolve() != self.old_py.parent.parent.resolve()
            and failed.is_dir()
            and not failed.is_symlink()
        ):
            shutil.rmtree(failed, ignore_errors=True)  # after the owner was told: it may be this process's own venv
            steps(f"removed {failed}")
        return Outcome.ROLLED_BACK

    def _undone(self) -> dict[str, object]:
        since = datetime.fromtimestamp(self.stopped_at, ZoneInfo(self.cfg.timezone)).strftime("%H:%M")
        return {"version": self.to, "previous": self.current, "since": since, "stopped_at": self.stopped_at,
                "log": self.steps.path}  # fmt: skip

    def _stuck(self) -> Outcome:
        self.owner.tell("upgrade_stuck", **self._undone())
        return Outcome.STUCK

    def _stop(self) -> bool:
        """The watchdog first (Core's stop is no outage), then Core; with new runtime pins also the gateway, whose
        state is copied and may be migrated, but only once Core is gone: Core's shutdown with its gateway already
        gone failed before core_stopped, and the next start told the owner of a crash (#511). True once all of them
        are gone."""
        for part in ("watchdog", "core"):
            self.run(["launchctl", "bootout", f"{self.target}/{label(self.cfg.instance, part)}"])
        note_planned_restart(self.cfg.data_dir)
        started = self.clock()
        if not self._wait(started, lambda: _lock_free(self.cfg)):
            return False
        if not self.pins_changed:
            return True
        gateway = label(self.cfg.instance, "gateway")
        self.run(["launchctl", "bootout", f"{self.target}/{gateway}"])
        return self._wait(started, lambda: self._unloaded(gateway))

    def _wait(self, started: float, done: Callable[[], bool]) -> bool:
        while not done():
            if self.clock() - started >= STOP_SECONDS:
                return False
            self.sleep(1.0)
        return True

    def _unloaded(self, name: str) -> bool:
        return self.run(["launchctl", "print", f"{self.target}/{name}"]).returncode != 0

    def _start(self, python: Path) -> bool:
        base = [str(python), "-m", "klepa_core"]
        config = str(self.config_path)
        if self.pins_changed and not self.steps.ran(
            f"{python} host install", self.run([*base, "host", "install", "--config", config], timeout=BUILD_SECONDS)
        ):
            return False
        service = [*base, "service", "install", "--config", config, "--python", str(python)]
        if not self.steps.ran(f"{python} service install", self.run(service, timeout=600.0)):
            return False
        self._move_botapi(python)
        return True

    def _move_botapi(self, python: Path) -> None:
        """The own Bot API server's agent runs a venv's python too: it moves with Core."""
        agents = self.agents_dir or Path.home() / "Library" / "LaunchAgents"
        name = label(self.cfg.instance, "botapi")
        path = agents / f"{name}.plist"
        if not path.exists():
            return
        agent = plistlib.loads(path.read_bytes())
        if agent["ProgramArguments"][0] == str(python):
            return
        agent["ProgramArguments"][0] = str(python)
        _load(self.run, agents, name, agent, self.uid, self.sleep)
        self.steps(f"the Bot API server's agent now runs {python}")


def _lock_free(cfg: Config) -> bool:
    """Core is gone once its lock is free."""
    try:
        os.close(acquire_lock(cfg.data_dir / "core.lock"))
    except AlreadyRunning:
        return False
    return True
