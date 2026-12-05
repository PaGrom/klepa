"""An own Telegram Bot API server for files up to 2 GB (part b of #137; design
2026-12-05-klepa-own-bot-api-server-design.md).

Telegram's open-source server in --local mode gives a bot files up to 2 GB and puts each on its own disk. It is an
optional add-on: the config allows it (`[telegram] bot_api = "local"`), and Core's own state (`host_setting`
`botapi_mode`) says whether the family bot is on it now. Core never writes the owner's config. The service bot always
stays on the cloud: it is the channel that says the own server is down.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import plistlib
import re
import shutil
import sqlite3
import stat
import subprocess
import time
import tomllib
import urllib.error
import urllib.request
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

import aiohttp

from .config import Config
from .keys import ensure_private_dir

CLOUD_MAX_BYTES = 20 * 1024 * 1024  # what the cloud Bot API hands a bot
LOCAL_MAX_BYTES = 2000 * 1024 * 1024  # what an own server in --local mode does
MODE_KEY = "botapi_mode"


def mode(conn: sqlite3.Connection) -> str:
    """Which server the family bot is on now: "local" or "cloud" (unset: cloud)."""
    row = conn.execute("SELECT value FROM host_setting WHERE key = ?", (MODE_KEY,)).fetchone()
    return "local" if row is not None and row[0] == "local" else "cloud"


def local_root(cfg: Config) -> str:
    return f"http://127.0.0.1:{cfg.bot_api_port}"


def family_root(cfg: Config, conn: sqlite3.Connection) -> tuple[str, Path | None]:
    """The family bot's API root, and the own server's folder when it is on it."""
    if cfg.bot_api == "local" and mode(conn) == "local":
        return local_root(cfg), cfg.botapi_dir
    return cfg.api_root, None


# ---- build, keys, the agent -----------------------------------------------------------------------------------------
REPO = "https://github.com/tdlib/telegram-bot-api.git"
COMMIT = "5df614c91dab8662cfbb24a501ec89949fdcfebb"  # pinned: a build is reproducible, and a new one is a choice
BUILD_ROOT = Path.home() / "Library" / "Application Support" / "Klepa" / "botapi"
KEYS_FILE = "botapi.toml"  # in the keys folder: the owner's api_id and api_hash from my.telegram.org
LABEL = "klepa.botapi"

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


class BotApiError(Exception):
    """What the own Bot API server needs and does not have, said plainly."""


def _run(argv: Sequence[str], **kw: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(argv), capture_output=True, text=True, check=False, **kw)


def prerequisites(run: Runner = _run, *, which: Callable[[str], object] = shutil.which) -> list[str]:
    """What the build needs and this Mac lacks, each with how to get it."""
    missing = [tool for tool in ("cmake", "gperf") if not which(tool)]
    if run(["brew", "--prefix", "openssl@3"]).returncode != 0:
        missing.append("openssl@3 (brew install openssl@3)")
    if run(["xcode-select", "-p"]).returncode != 0:
        missing.append("Xcode command line tools (xcode-select --install)")
    return missing


def binary(build_root: Path = BUILD_ROOT) -> Path:
    return build_root / COMMIT / "bin" / "telegram-bot-api"


def build(build_root: Path = BUILD_ROOT, run: Runner = _run, *, say: Callable[[str], None] = print) -> Path:
    """Build Telegram's server at the pinned commit, once: some ten to twenty minutes."""
    target = binary(build_root)
    if target.exists():
        return target
    source, work = build_root / f"src-{COMMIT[:12]}", build_root / f"build-{COMMIT[:12]}"
    openssl = run(["brew", "--prefix", "openssl@3"]).stdout.strip()
    steps: list[list[str]] = []
    if not source.exists():
        steps.append(["git", "clone", "--recursive", REPO, str(source)])
    steps += [
        ["git", "-C", str(source), "checkout", COMMIT],
        ["git", "-C", str(source), "submodule", "update", "--init", "--recursive"],
        ["cmake", "-S", str(source), "-B", str(work), "-DCMAKE_BUILD_TYPE=Release",
         f"-DOPENSSL_ROOT_DIR={openssl}", f"-DCMAKE_INSTALL_PREFIX={build_root / COMMIT}"],
        ["cmake", "--build", str(work), "--target", "install", "-j", str(os.cpu_count() or 2)],
    ]  # fmt: skip
    build_root.mkdir(parents=True, exist_ok=True)
    for step in steps:
        say(" ".join(step[:4]) + " …")
        result = run(step)
        if result.returncode != 0:
            raise BotApiError(f"{step[0]} failed: {(result.stderr or result.stdout).strip()[-400:]}")
    return target


def write_keys(cfg: Config, api_id: str, api_hash: str) -> None:
    """The owner's api_id and api_hash, checked for their form and kept private (0600)."""
    api_id, api_hash = api_id.strip(), api_hash.strip().lower()
    if not re.fullmatch(r"[0-9]{3,12}", api_id) or not re.fullmatch(r"[0-9a-f]{32}", api_hash):
        raise BotApiError("that is not an api_id (digits) and an api_hash (32 hex characters) from my.telegram.org")
    ensure_private_dir(cfg.keys_dir)
    path = cfg.keys_dir / KEYS_FILE
    path.unlink(missing_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        file.write(f'api_id = "{api_id}"\napi_hash = "{api_hash}"\n')


def read_keys(cfg: Config) -> tuple[str, str]:
    path = cfg.keys_dir / KEYS_FILE
    try:
        if stat.S_IMODE(path.stat().st_mode) & 0o077:
            raise BotApiError(f"{path} must be readable by its owner only (chmod 600)")
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        raise BotApiError("no Bot API keys: run klepa-core botapi keys first") from None
    return str(data.get("api_id", "")), str(data.get("api_hash", ""))


def serve(
    cfg: Config,
    *,
    build_root: Path = BUILD_ROOT,
    execve: Callable[[str, list[str], dict[str, str]], object] = os.execve,
) -> None:
    """What the agent runs: Telegram's server with the owner's keys in its environment, never in its arguments or the
    agent's plist. Loopback only."""
    api_id, api_hash = read_keys(cfg)
    program = binary(build_root)
    if not program.exists():
        raise BotApiError("the server is not built: run klepa-core botapi install first")
    ensure_private_dir(cfg.botapi_dir)
    ensure_private_dir(cfg.botapi_dir / "tmp")
    argv = [
        str(program),
        "--local",
        "--http-ip-address=127.0.0.1",
        f"--http-port={cfg.bot_api_port}",
        f"--dir={cfg.botapi_dir}",
        f"--temp-dir={cfg.botapi_dir / 'tmp'}",
        f"--log={cfg.data_dir / 'logs' / 'botapi.log'}",
        "--verbosity=1",
    ]
    env = {"PATH": "/usr/bin:/bin", "TELEGRAM_API_ID": api_id, "TELEGRAM_API_HASH": api_hash}
    execve(str(program), argv, env)


def install_agent(
    cfg: Config,
    config_path: Path,
    python: Path,
    *,
    agents_dir: Path | None = None,
    run: Runner = _run,
    uid: int | None = None,
) -> Path:
    """Write the agent and load it: KeepAlive, so launchd starts the server again when it dies."""
    read_keys(cfg)  # no keys, no agent: it would only fail in a loop
    logs = cfg.data_dir / "logs"
    ensure_private_dir(logs)
    agents = agents_dir or Path.home() / "Library" / "LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    plist = {
        "Label": LABEL,
        "ProgramArguments": [
            str(python),
            "-m",
            "klepa_core",
            "botapi",
            "serve",
            "--config",
            str(config_path.resolve()),
        ],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        "StandardOutPath": str(logs / "botapi.out.log"),
        "StandardErrorPath": str(logs / "botapi.err.log"),
    }
    path = agents / f"{LABEL}.plist"
    path.write_bytes(plistlib.dumps(plist))
    path.chmod(0o644)
    target = f"gui/{os.getuid() if uid is None else uid}"
    run(["launchctl", "enable", f"{target}/{LABEL}"])
    run(["launchctl", "bootout", f"{target}/{LABEL}"])
    result = run(["launchctl", "bootstrap", target, str(path)])
    if result.returncode != 0:
        raise BotApiError(f"launchctl bootstrap failed: {result.stderr.strip()}")
    return path


def set_agent(enabled: bool, *, agents_dir: Path | None = None, run: Runner = _run, uid: int | None = None) -> None:
    """Start the agent and let it start at login, or stop it so that neither a login nor a restart starts it."""
    target = f"gui/{os.getuid() if uid is None else uid}"
    path = (agents_dir or Path.home() / "Library" / "LaunchAgents") / f"{LABEL}.plist"
    if enabled:
        run(["launchctl", "enable", f"{target}/{LABEL}"])
        run(["launchctl", "bootstrap", target, str(path)])
    else:
        run(["launchctl", "bootout", f"{target}/{LABEL}"])
        run(["launchctl", "disable", f"{target}/{LABEL}"])


# ---- in use: switching, watching, falling back, coming back ---------------------------------------------------------
NEXT_TRY_KEY = "botapi_next_try"  # after a fallback: when Core tries its own server again
DELAY_KEY = "botapi_delay"
CHECK_SECONDS = 30.0
DOWN_ALERT_SECONDS = 120.0
FALLBACK_SECONDS = 900.0  # the owner, 2026-12-05: 15 minutes without the server, then the cloud
FIRST_TRY_SECONDS = 3600.0
MAX_TRY_SECONDS = 24 * 3600.0
LISTEN_SECONDS = 120.0  # the server must answer this long, without the bot's token, before the bot moves to it
LISTEN_EVERY = 10.0
CLOUD_BACK_MINUTES = 10  # Telegram: the cloud takes a bot back 10 minutes after its logOut

Http = Callable[..., tuple[int, str]]


def _setting(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM host_setting WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row[0])


def _put(conn: sqlite3.Connection, key: str, value: str | None) -> None:
    if value is None:
        conn.execute("DELETE FROM host_setting WHERE key = ?", (key,))
    else:
        conn.execute(
            "INSERT INTO host_setting(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def set_mode(conn: sqlite3.Connection, value: str, why: str, *, next_try: float | None = None) -> None:
    """Which server the family bot is on, and why. The owner's own choice (use, leave) ends any coming back; a
    fallback schedules it."""
    _put(conn, MODE_KEY, value)
    _put(conn, NEXT_TRY_KEY, None if next_try is None else repr(next_try))
    if next_try is None:
        _put(conn, DELAY_KEY, None)
    conn.execute(
        "INSERT INTO event_log(at, kind, data) VALUES (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), 'botapi_mode', ?)",
        (f'{{"mode": "{value}", "why": "{why}"}}',),
    )


def status(cfg: Config) -> str:
    from . import db

    conn = db.connect(cfg.core_db_path)
    try:
        return "own Bot API server" if mode(conn) == "local" else "cloud Bot API"
    finally:
        conn.close()


class Watch:
    """Core's side loop while the config allows an own server. On it: a server that does not answer at all (nothing
    listens) for two minutes is told; for 15, Core falls back to the cloud and restarts. A server that answers but
    cannot reach Telegram is the home internet: the cloud would not help. Fallen back: Core tries its server again in
    an hour, then two, four, up to a day; only once it has answered for two minutes, without the bot's token, does
    the bot move to it."""

    def __init__(
        self,
        cfg: Config,
        conn: sqlite3.Connection,
        alerts: Any,
        events: Any,
        *,
        probe: Callable[[], Awaitable[str]],
        listening: Callable[[], Awaitable[bool]],
        log_out_cloud: Callable[[], Awaitable[bool]],
        set_agent: Callable[[bool], None],
        clock: Callable[[], float] = time.time,
        pause: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.cfg, self.conn, self.alerts, self.events = cfg, conn, alerts, events
        self.probe, self.listening, self.log_out_cloud, self.set_agent = probe, listening, log_out_cloud, set_agent
        self.clock, self.pause = clock, pause
        self.down_since: float | None = None
        self.told = False

    async def run(self, stop: asyncio.Event) -> bool:
        """True when the bot moved and Core must restart on the other server."""
        while not stop.is_set():
            if await self.step():
                stop.set()
                return True
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=CHECK_SECONDS)
        return False

    async def step(self) -> bool:
        if self.cfg.bot_api != "local":
            return False
        if mode(self.conn) == "local":
            return await self._watch()
        return await self._try_again()

    async def _watch(self) -> bool:
        now = self.clock()
        if await self.probe() != "refused":
            self.down_since, self.told = None, False
            return False
        self.down_since = now if self.down_since is None else self.down_since
        down = now - self.down_since
        if down >= DOWN_ALERT_SECONDS and not self.told:
            self.told = self.alerts.raise_("botapi_down") or True
        if down < FALLBACK_SECONDS:
            return False
        self.set_agent(False)  # a server that comes back by itself must not take the bot from the cloud
        set_mode(self.conn, "cloud", "fallback", next_try=now + FIRST_TRY_SECONDS)
        _put(self.conn, DELAY_KEY, repr(FIRST_TRY_SECONDS))
        self.alerts.raise_("botapi_fallback")
        return True

    async def _try_again(self) -> bool:
        due = _setting(self.conn, NEXT_TRY_KEY)
        if due is None or self.clock() < float(due):
            return False
        self.set_agent(True)
        for _ in range(int(LISTEN_SECONDS / LISTEN_EVERY)):
            if not await self.listening():
                break
            await self.pause(LISTEN_EVERY)
        else:
            if await self.log_out_cloud():
                set_mode(self.conn, "local", "back")
                self.alerts.raise_("botapi_back")
                return True
        self.set_agent(False)
        delay = min(float(_setting(self.conn, DELAY_KEY) or FIRST_TRY_SECONDS) * 2, MAX_TRY_SECONDS)
        _put(self.conn, DELAY_KEY, repr(delay))
        _put(self.conn, NEXT_TRY_KEY, repr(self.clock() + delay))
        self.events.log("botapi_try_failed", {"next_in": delay})
        return False


def _http(url: str, *, method: str = "GET", timeout: float = 10.0) -> tuple[int, str]:
    """One request; an HTTP error is an answer (its status), a refused connection an OSError."""
    request = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return int(response.status), response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read().decode("utf-8", "replace")


def _answers(http: Http, url: str) -> bool:
    try:
        http(url, timeout=5.0)
    except OSError:
        return False
    return True


def _ok(http: Http, url: str, method: str = "GET") -> bool:
    try:
        status_code, body = http(url, method=method, timeout=30.0)
    except OSError:
        return False
    return status_code == 200 and '"ok":true' in body.replace(" ", "")


def switch(
    cfg: Config,
    action: str,
    *,
    say: Callable[[str], None],
    http: Http = _http,
    run: Runner = _run,
    wait: float = LISTEN_SECONDS,
    uid: int | None = None,
) -> int:
    """The owner's own move of the family bot: `use` onto the own server, `leave` back to the cloud. Core is stopped
    meanwhile, so nothing polls the server the bot is leaving; a few seconds of messages may be at risk."""
    from . import db
    from .config import read_token

    if cfg.bot_api != "local":
        raise BotApiError('set bot_api = "local" under [telegram] in the config first')
    token = read_token(cfg)
    target = f"gui/{os.getuid() if uid is None else uid}"
    core_plist = Path.home() / "Library" / "LaunchAgents" / "klepa.core.plist"
    local = local_root(cfg)
    if action == "use":
        set_agent(True, run=run, uid=uid)
        deadline = time.monotonic() + wait
        while not _answers(http, local + "/"):
            if time.monotonic() >= deadline:
                raise BotApiError("the own Bot API server does not answer: check klepa-core botapi status and its log")
            time.sleep(2.0)
        say("klepa-core: stopping Core; messages sent in the next seconds may be lost")
        run(["launchctl", "bootout", f"{target}/klepa.core"])
        try:
            if not _ok(http, f"{cfg.api_root}/bot{token}/logOut", "POST"):
                raise BotApiError("the cloud did not let the bot go; nothing changed")
            if not _ok(http, f"{local}/bot{token}/getMe"):
                say(f"klepa-core: the own server did not take the bot; the cloud takes it back in {CLOUD_BACK_MINUTES} "
                    "minutes, and Core stays on the cloud")  # fmt: skip
                return 7
            conn = db.connect(cfg.core_db_path)
            try:
                set_mode(conn, "local", "use")
            finally:
                conn.close()
            say("klepa-core: the family bot is on the own Bot API server")
            return 0
        finally:
            run(["launchctl", "bootstrap", target, str(core_plist)])
    if action == "leave":
        say("klepa-core: stopping Core; messages sent in the next seconds may be lost")
        run(["launchctl", "bootout", f"{target}/klepa.core"])
        try:
            _ok(http, f"{local}/bot{token}/logOut", "POST")  # a server that is down has nothing to give back
            set_agent(False, run=run, uid=uid)
            conn = db.connect(cfg.core_db_path)
            try:
                set_mode(conn, "cloud", "leave")
            finally:
                conn.close()
            say(f"klepa-core: the family bot is back on the cloud; Telegram lets it in {CLOUD_BACK_MINUTES} minutes "
                "after it left the cloud, so it may answer late until then")  # fmt: skip
            return 0
        finally:
            run(["launchctl", "bootstrap", target, str(core_plist)])
    raise BotApiError(f"no such action: {action}")


# ---- Core's probes ------------------------------------------------------------------------------------------------
async def probe(session: aiohttp.ClientSession, cfg: Config, token: str) -> str:
    """ "up" when the own server answers getMe, "unreachable" when it answers anything else or slowly (Telegram out of
    its reach), "refused" when nothing listens."""
    try:
        async with session.get(f"{local_root(cfg)}/bot{token}/getMe", timeout=aiohttp.ClientTimeout(total=20)) as resp:
            return "up" if resp.status == 200 else "unreachable"
    except aiohttp.ClientConnectorError:
        return "refused"
    except (TimeoutError, aiohttp.ClientError):
        return "unreachable"


async def listening(session: aiohttp.ClientSession, cfg: Config) -> bool:
    """Any answer from the own server, without the bot's token: that takes nothing from the cloud."""
    try:
        async with session.get(f"{local_root(cfg)}/", timeout=aiohttp.ClientTimeout(total=5)):
            return True
    except (TimeoutError, aiohttp.ClientError):
        return False


async def log_out_cloud(session: aiohttp.ClientSession, cfg: Config, token: str) -> bool:
    try:
        url = f"{cfg.api_root}/bot{token}/logOut"
        async with session.post(url, timeout=aiohttp.ClientTimeout(total=30)) as resp:
            return resp.status == 200
    except (TimeoutError, aiohttp.ClientError):
        return False
