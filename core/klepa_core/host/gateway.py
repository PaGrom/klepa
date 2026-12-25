"""The gateway as a launchd agent that Core loads, unloads and watches (spec 4.6, D26).

The agent's plist lives with the gateway's other files in the data folder, not in ~/Library/LaunchAgents: launchd
never starts the gateway by itself at login, only Core does. KeepAlive brings it back after a crash; a clean exit
leaves it down, and Core notices (the spike report, points 32 to 35). Stopping is only ever `launchctl bootout`.

Before every start Core writes the gateway's config from the reference table and the adapter it ships. After every
load it keeps a digest of what the gateway was started with: config, adapter, plist and Core's tools, which the
gateway lists once, at its own start (#212). A running gateway whose digest matches is left running, so a restart
of Core alone does not restart the gateway, and the start gate proves it again. Files that changed since, whoever
wrote them (`host install` too), are validated by OpenClaw and reloaded, and a Core whose tools changed starts a new
gateway.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hashlib
import json
import logging
import os
import plistlib
import re
import secrets
import subprocess
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp

from .. import macos
from ..instance import GENERIC_COMMAND
from ..keys import KeyFileError, ensure_private_dir
from ..notes import is_folder
from . import runtime as rt
from .reference import PLUGIN_ID, HostLayout, provider_of, render
from .supervisor import GatewayUnknown

LOGIN_SECONDS = 120.0  # how long host login's mark explains a stopped gateway
BOOTSTRAP_ATTEMPTS = 5
READY_SECONDS = 60.0  # after a long outage of Core the gateway may wait 30 s before it polls again
LOG_TAIL_BYTES = 16 * 1024 * 1024
NOT_LOADED = 113  # what `launchctl print` exits with for an agent it does not know
_STARTUP_MARK = "loading configuration"  # the first line the gateway logs on each start
_HOOK_PROBLEM = re.compile(r'typed hook "[^"]+" (?:blocked|ignored)|unknown typed hook')
log = logging.getLogger("klepa_core")

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def _run(argv: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(argv), capture_output=True, text=True, check=False, timeout=60)


@dataclass(frozen=True)
class GatewayProcess:
    pid: int
    runs: int  # launchd counts starts: a new process even when the pid is reused


@dataclass(frozen=True)
class AgentState:
    loaded: bool
    process: GatewayProcess | None = None
    last_exit: int | None = None
    runs: int = 0
    crashed: bool = False  # it died of a signal or an error: launchd brings it back by itself
    state: str = ""


def parse_print(result: subprocess.CompletedProcess[str]) -> AgentState:
    """`launchctl print` of the agent: only the agent's own lines, which have one tab; nested sections have more.
    Raises GatewayUnknown for an answer that is neither "not loaded" nor readable: that is never a reason to act."""
    if result.returncode == NOT_LOADED:
        return AgentState(loaded=False)
    if result.returncode != 0:
        raise GatewayUnknown(f"launchctl print exited with {result.returncode}")
    fields: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if line.startswith("\t") and not line.startswith("\t\t") and " = " in line:
            key, _, value = line.strip().partition(" = ")
            fields.setdefault(key, value)
    pid, runs_text = fields.get("pid", ""), fields.get("runs", "0")
    runs = int(runs_text) if runs_text.isdigit() else 0
    process = GatewayProcess(int(pid), runs) if pid.isdigit() else None
    code = fields.get("last exit code", "")
    last_exit = int(code) if code.lstrip("-").isdigit() else None
    crashed = "last terminating signal" in fields or last_exit not in (None, 0)
    state = fields.get("state", "")
    if state == "running" and process is None:
        raise GatewayUnknown("launchd says the agent runs but names no pid")
    return AgentState(loaded=True, process=process, last_exit=last_exit, runs=runs, crashed=crashed, state=state)


# Every exec of the gateway, launchd's KeepAlive after a crash too, first deletes the family bot's
# token file, so a gateway comes up with its channel stopped and only Core gives it the token (design §6, T1).
LAUNCHER = 'rm -f -- "$0"; exec "$@"'


def plist_for(runtime: rt.Runtime, layout: HostLayout, channel_token: Path) -> dict[str, object]:
    argv = ["/bin/sh", "-c", LAUNCHER, str(channel_token), *rt.openclaw_argv(runtime, "gateway", "run")]
    return {
        "Label": layout.label,
        "ProgramArguments": argv,
        "EnvironmentVariables": rt.gateway_env(runtime, layout),
        "WorkingDirectory": str(layout.host_dir),
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},  # back after a crash; a clean exit is Core's to notice
        "ThrottleInterval": 10,
        "StandardOutPath": str(layout.logs_dir / "gateway.out.log"),
        "StandardErrorPath": str(layout.logs_dir / "gateway.err.log"),
    }


def _keep_from_empty(workspace: Path) -> str | None:
    """A notes folder in an agent's workspace, None when it is there; else what is wrong. OpenClaw runs no turn in a
    workspace that is empty or gone within a day of having seen something in it, and the person gets no answer (#969).
    A folder in it is enough. Nothing is made behind a link."""
    try:
        workspace.mkdir(mode=0o700, exist_ok=True)
        if not is_folder(workspace):
            return "it is a link"
        if not os.path.lexists(workspace / "memory"):
            (workspace / "memory").mkdir(mode=0o700)
    except OSError as exc:
        return type(exc).__name__
    return None


def prepare_host(
    runtime: rt.Runtime,
    layout: HostLayout,
    reference: dict[str, Any],
    *,
    exclude: Callable[[Path], str | None] = macos.exclude_from_time_machine,
    warn: Callable[[str], object] = log.warning,
) -> bool:
    """Write what the gateway runs from: its folders, its token, its config and the adapter. True when the config
    or the adapter changed. The folder holds the model's token and the host's sessions: out of Time Machine, every
    time, so a folder made again is excluded again."""
    for folder in (layout.host_dir, layout.home, layout.state_dir, layout.workspace, layout.logs_dir):
        ensure_private_dir(folder)
    problem = exclude(layout.host_dir)
    if problem is not None:
        warn(f"the gateway's folder is not excluded from Time Machine: {problem}")
    if not layout.gateway_token.exists():
        rt.write_private(layout.gateway_token, secrets.token_hex(32).encode())
    adapter_changed = rt.install_adapter(runtime)
    # An OpenClaw that ran before skipBootstrap seeded its first-run ritual: while this file is there, every turn's
    # system prompt tells the model to follow it before it answers. OpenClaw's own way out is to delete it.
    with contextlib.suppress(FileNotFoundError):
        (layout.workspace / "BOOTSTRAP.md").unlink()
    for agent, entry in reference.get("agents.entries", {}).items():
        problem = _keep_from_empty(Path(entry["workspace"]))
        if problem is not None:  # the gateway starts for everybody else
            warn(
                f"the workspace of the agent {agent} has no notes folder, OpenClaw may answer nothing there: {problem}"
            )
    config = (json.dumps(render(reference), indent=2, ensure_ascii=False) + "\n").encode()
    config_changed = not layout.config_path.exists() or layout.config_path.read_bytes() != config
    if config_changed:
        rt.write_private(layout.config_path, config)
    for name in ("gateway.out.log", "gateway.err.log"):
        log = layout.logs_dir / name
        log.touch(mode=0o600, exist_ok=True)
    return adapter_changed or config_changed


class LoginMark:
    """Held by host login from before it may stop the gateway until it has done with OpenClaw's state."""

    def __init__(self, path: Path, fd: int) -> None:
        self.path = path
        self.fd = fd
        self.stopped_gateway = False

    def stopped(self) -> None:
        """The gateway is down for the token: once login ends, Core starts it again without an alert."""
        os.ftruncate(self.fd, 0)
        os.pwrite(self.fd, b"stopped\n", 0)
        self.stopped_gateway = True


@contextlib.contextmanager
def login_lock(layout: HostLayout) -> Iterator[LoginMark]:
    """host login and Core take OpenClaw's state in turns (OpenClaw 2026.10 lets one offline command at a time have
    it, and none while a gateway owns it): while login holds this lock, Core starts no gateway. A mark that says
    "stopped" stays when login ends; Core reads it once (login_state)."""
    ensure_private_dir(layout.host_dir)
    fd = os.open(layout.login_mark, os.O_RDWR | os.O_CREAT, 0o600)
    mark = LoginMark(layout.login_mark, fd)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        os.ftruncate(fd, 0)
        os.pwrite(fd, f"login {os.getpid()}\n".encode(), 0)
        yield mark
    finally:
        with contextlib.suppress(OSError):
            if mark.stopped_gateway:
                os.utime(layout.login_mark)  # the mark counts from the end of login, however long it took
            else:
                layout.login_mark.unlink()
        os.close(fd)


def login_state(layout: HostLayout) -> str | None:
    """ "busy" while host login holds the lock; "stopped" once, after a login that stopped the gateway ended within
    LOGIN_SECONDS (the mark is removed); None otherwise. A mark that explains nothing is removed."""
    try:
        fd = os.open(layout.login_mark, os.O_RDONLY)
    except OSError:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return "busy"
        stopped = os.read(fd, 64).startswith(b"stopped")
        fresh = time.time() - os.fstat(fd).st_mtime < LOGIN_SECONDS
        with contextlib.suppress(OSError):
            layout.login_mark.unlink()
        return "stopped" if stopped and fresh else None
    finally:
        os.close(fd)


def hook_problem(log: Path, tail_bytes: int = LOG_TAIL_BYTES) -> str | None:
    """A registration OpenClaw refused since the gateway last started (spec 4.6), from the gateway's own log."""
    try:
        with log.open("rb") as handle:
            handle.seek(max(0, log.stat().st_size - tail_bytes))
            lines = handle.read().decode("utf-8", "replace").splitlines()
    except FileNotFoundError:
        return None
    texts = [_message(line) for line in lines]
    starts = [i for i, text in enumerate(texts) if _STARTUP_MARK in text]
    if not starts:
        return None  # the start is older than the tail; the live probe still proves the hooks
    for text in texts[starts[-1] :]:
        found = _HOOK_PROBLEM.search(text)
        if found and f"plugin={PLUGIN_ID}" in text:  # another plugin's problem is not this gate's
            return found.group(0)
    return None


def _message(line: str) -> str:
    """The text of one JSON log record: its numbered fields."""
    try:
        record = json.loads(line)
    except ValueError:
        return line
    if not isinstance(record, dict):
        return line
    return " ".join(value for key, value in sorted(record.items()) if key.isdigit() and isinstance(value, str))


def _core_tools() -> bytes:
    """Core's tools as the gateway lists them."""
    from .tools import specs

    return json.dumps(specs(), sort_keys=True).encode()


class LaunchdGateway:
    """Core's GatewayControl for its own gateway."""

    def __init__(
        self,
        runtime: rt.Runtime,
        layout: HostLayout,
        reference: dict[str, Any],
        port: int,
        *,
        channel_token: Path,
        run: Runner | None = None,
        uid: int | None = None,
        ready_seconds: float = READY_SECONDS,
        validate: Callable[[], None] | None = None,
        model_access: Callable[[], bool | None] | None = None,
        command: str = GENERIC_COMMAND,
        config: str = "<config>",
    ) -> None:
        self.runtime = runtime
        self.command, self.config = command, config  # #242: the install's own command and config, ready to paste
        self.channel_token = channel_token  # the token file every start deletes first
        self.layout = layout
        self.reference = reference
        self.port = port
        self.run = run or _run  # looked up now, so the test suite can replace _run once
        self.target = f"gui/{os.getuid() if uid is None else uid}"
        self.ready_seconds = ready_seconds
        self.retry_seconds = 1.0  # right after a bootout launchd may still be tearing the old agent down
        self.validate = validate or (lambda: rt.validate_config(runtime, layout))
        self.model_access = model_access or (lambda: rt.model_token_stored(runtime, layout, provider_of(reference)))
        # the gateway reads Core's tools once, at its own start: a Core whose tools changed needs a new gateway (seen
        # live, 2026-12-11: after an upgrade it refused every call by a tool's old fields)
        self.tools: Callable[[], bytes] = _core_tools

    @property
    def plist_path(self) -> Path:
        return self.layout.host_dir / f"{self.layout.label}.plist"

    @property
    def applied_path(self) -> Path:
        """The digest of the files the loaded gateway was started with."""
        return self.layout.host_dir / "applied.sha256"

    def _digest(self, plist: bytes) -> str:
        parts = [self.layout.config_path.read_bytes(), plist]
        parts += [(self.runtime.adapter_dir / name).read_bytes() for name in rt.ADAPTER_FILES]
        parts.append(self.tools())
        digest = hashlib.sha256()
        for part in parts:
            digest.update(hashlib.sha256(part).digest())
        return digest.hexdigest()

    async def _launchctl(self, *args: str) -> subprocess.CompletedProcess[str]:
        """launchctl's answer. One that hangs or cannot run is an answer that cannot be read, like any other failure."""
        argv = ["launchctl", *args]
        try:
            return await asyncio.to_thread(self.run, argv)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return subprocess.CompletedProcess(argv, -1, "", f"launchctl did not answer: {type(exc).__name__}")

    async def state(self) -> AgentState:
        return parse_print(await self._launchctl("print", f"{self.target}/{self.layout.label}"))

    async def process(self) -> GatewayProcess | None:
        """The running process; a crashed one launchd is bringing back counts as a new process (pid 0), and only
        a clean exit or an unloaded agent is no process at all."""
        state = await self.state()
        if state.process is None and state.loaded and state.crashed:
            return GatewayProcess(0, state.runs)
        return state.process

    async def start(self) -> str | None:
        """Write the gateway's files and load the agent unless it already runs exactly them. None, or why not."""
        if not self.runtime.openclaw_entry.exists():
            return f"OpenClaw is not installed: run {self.command} host install --config {self.config}"
        if not rt.state_ready(self.layout):
            return (
                f"the gateway's state predates OpenClaw {rt.OPENCLAW_VERSION}; run these one after another:\n"
                f"{self.command} service uninstall --config {self.config}\n"
                f"{self.command} host install --config {self.config}\n"
                f"{self.command} service install --config {self.config}"
            )
        try:
            await asyncio.to_thread(prepare_host, self.runtime, self.layout, self.reference)
            plist = plistlib.dumps(plist_for(self.runtime, self.layout, self.channel_token))
            if not self.plist_path.exists() or self.plist_path.read_bytes() != plist:
                await asyncio.to_thread(rt.write_private, self.plist_path, plist)
            current = await asyncio.to_thread(self._digest, plist)
            applied = self.applied_path.read_text().strip() if self.applied_path.exists() else ""
            if current != applied:
                await asyncio.to_thread(self.validate)
        except (OSError, KeyFileError, rt.HostRuntimeError) as exc:
            return f"config: {exc}"[:200]
        try:
            state: AgentState | None = await self.state()
        except GatewayUnknown:
            state = None
        if state is not None and state.loaded and state.process is not None and current == applied:
            return None
        if state is None or state.loaded:
            await self.stop()
        # While the gateway is down its state is free to read (OpenClaw 2026.10 refuses it to others while one runs).
        if await asyncio.to_thread(self.model_access) is False:
            return f"no model token: run {self.command} host login --config {self.config}"
        error = ""
        for _ in range(BOOTSTRAP_ATTEMPTS):
            result = await self._launchctl("bootstrap", self.target, str(self.plist_path))
            if result.returncode == 0:
                try:
                    await asyncio.to_thread(rt.write_private, self.applied_path, current.encode())
                except OSError as exc:  # the gateway runs the current files; the next start loads them once more
                    log.warning("the gateway's digest was not written: %s", type(exc).__name__)
                return None
            error = result.stderr.strip()
            await asyncio.sleep(self.retry_seconds)
        return f"launchctl bootstrap: {error}"[:200]

    def login_state(self) -> str | None:
        """What host login is doing to the gateway (login_state below)."""
        return login_state(self.layout)

    async def stop(self) -> None:
        await self._launchctl("bootout", f"{self.target}/{self.layout.label}")
        for _ in range(50):
            try:
                if not (await self.state()).loaded:
                    return
            except GatewayUnknown:
                pass
            await asyncio.sleep(0.2)

    async def started(self) -> bool:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=2)) as session:
            return await self._probe(session) is None

    async def ready(self, within: float | None = None) -> str | None:
        """The gateway started (spec 4.6), and OpenClaw
        refused none of the hooks."""
        seconds = self.ready_seconds if within is None else min(within, self.ready_seconds)
        deadline = asyncio.get_running_loop().time() + seconds
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=2)) as session:
            while (problem := await self._probe(session)) is not None:  # asked once at the least
                if asyncio.get_running_loop().time() + 0.5 >= deadline:
                    break
                await asyncio.sleep(0.5)
        if problem is not None:
            return problem
        problem = await asyncio.to_thread(hook_problem, self.layout.gateway_log)
        if problem is not None:
            return problem
        if await asyncio.to_thread(self.model_access) is False:  # None: a running gateway owns the state
            # OpenClaw refuses every turn before the hooks
            return f"no model token: run {self.command} host login --config {self.config}"
        return None

    async def _probe(self, session: aiohttp.ClientSession) -> str | None:
        base = f"http://127.0.0.1:{self.port}"
        # not /readyz: it waits for the Telegram channel, which starts only once the gate has passed (live run)
        try:
            async with session.get(f"{base}/startupz") as response:
                body = await response.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError):
            return "startupz"
        started = response.status == 200 and isinstance(body, dict) and body.get("status") == "started"
        return None if started else "startupz"
