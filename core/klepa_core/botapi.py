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
import sys
import time
import tomllib
import urllib.error
import urllib.request
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

import aiohttp

from .aio import sleep_or_stop
from .botqueue import QUEUE_FILE, tidy
from .config import Config
from .db import transaction
from .instance import label, program_root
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
KEYS_FILE = "botapi.toml"  # in the keys folder: the owner's api_id and api_hash from my.telegram.org

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


class BotApiError(Exception):
    """What the own Bot API server needs and does not have, said plainly. `why` names it for setup, which says it in
    the person's language (#569): its text `botapi_<why>`, with `fields`."""

    def __init__(self, text: str, why: str | None = None, **fields: str) -> None:
        super().__init__(text)
        self.why, self.fields = why, fields


def _run(argv: Sequence[str], **kw: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(argv), capture_output=True, text=True, check=False, **kw)


def missing(run: Runner = _run, *, which: Callable[[str], object] = shutil.which) -> tuple[list[str], bool]:
    """What the build needs and this Mac lacks: Homebrew's programs, and whether Xcode's command line tools are."""
    programs = [tool for tool in ("cmake", "gperf") if not which(tool)]
    try:
        openssl = run(["brew", "--prefix", "--installed", "openssl@3"]).returncode == 0
    except FileNotFoundError:  # no Homebrew here
        openssl = False
    if not openssl:
        programs.append("openssl@3")
    return programs, run(["xcode-select", "-p"]).returncode != 0


def prerequisites(run: Runner = _run, *, which: Callable[[str], object] = shutil.which) -> list[str]:
    """The same for `klepa botapi install`, each with how to get it."""
    programs, xcode = missing(run, which=which)
    said = ["openssl@3 (brew install openssl@3)" if name == "openssl@3" else name for name in programs]
    return [*said, "Xcode command line tools (xcode-select --install)"] if xcode else said


def server_root(cfg: Config) -> Path:
    """Where this Klepa builds and keeps Telegram's server: in its own program folder (instance.py)."""
    return program_root(cfg.instance) / "botapi"


def binary(build_root: Path) -> Path:
    return build_root / COMMIT / "bin" / "telegram-bot-api"


def build(build_root: Path, run: Runner = _run, *, say: Callable[[str], None] = print) -> Path:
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
            said = (result.stderr or result.stdout).strip()[-400:]
            raise BotApiError(f"{step[0]} failed: {said}", "build_failed", step=step[0], said=said)
    return target


def write_keys(cfg: Config, api_id: str, api_hash: str) -> None:
    """The owner's api_id and api_hash, checked for their form and kept private (0600)."""
    api_id, api_hash = api_id.strip(), api_hash.strip().lower()
    if not re.fullmatch(r"[0-9]{3,12}", api_id) or not re.fullmatch(r"[0-9a-f]{32}", api_hash):
        raise BotApiError(
            "that is not an api_id (digits) and an api_hash (32 hex characters) from my.telegram.org", "keys_shape"
        )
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
        raise BotApiError(f"no Bot API keys; first run:\n{cfg.locale.run('botapi keys')}") from None
    return str(data.get("api_id", "")), str(data.get("api_hash", ""))


def serve(
    cfg: Config,
    *,
    build_root: Path | None = None,
    execve: Callable[[str, list[str], dict[str, str]], object] = os.execve,
) -> None:
    """What the agent runs: Telegram's server with the owner's keys in its environment, never in its arguments or the
    agent's plist. Loopback only."""
    api_id, api_hash = read_keys(cfg)
    program = binary(build_root or server_root(cfg))
    if not program.exists():
        raise BotApiError(f"the server is not built; first run:\n{cfg.locale.run('botapi install')}")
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
        # what it prints into botapi.err.log when it crashes: at 3, its default, the messages it received too (#893)
        "--memory-verbosity=1",
    ]
    try:
        went = tidy(cfg.botapi_dir / QUEUE_FILE)  # #893: the words of handled messages, while nobody has the file
    except Exception as exc:  # the server starts all the same
        went = f"left: {type(exc).__name__}"
    with contextlib.suppress(Exception):  # a full disk
        print(f"klepa: the Bot API server's queue file: {went}", file=sys.stderr, flush=True)
    env = {"PATH": "/usr/bin:/bin", "TELEGRAM_API_ID": api_id, "TELEGRAM_API_HASH": api_hash}
    execve(str(program), argv, env)


def exclude_from_backups(cfg: Config, *, run: Runner = _run) -> list[str]:
    """The server keeps the bot's token and its session under its folder, and may name it in its log: neither goes
    into Time Machine (spec 5.3). What could not be excluded."""
    from .macos import exclude_from_time_machine

    ensure_private_dir(cfg.botapi_dir)
    logs = cfg.data_dir / "logs"
    ensure_private_dir(logs)
    paths = [cfg.botapi_dir, logs / "botapi.log", logs / "botapi.out.log", logs / "botapi.err.log"]
    for path in paths[1:]:
        path.touch(mode=0o600, exist_ok=True)
    return [problem for path in paths if (problem := exclude_from_time_machine(path, run=run)) is not None]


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
        "Label": label(cfg.instance, "botapi"),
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
    name = label(cfg.instance, "botapi")
    path = agents / f"{name}.plist"
    path.write_bytes(plistlib.dumps(plist))
    path.chmod(0o644)
    target = f"gui/{os.getuid() if uid is None else uid}"
    run(["launchctl", "enable", f"{target}/{name}"])
    run(["launchctl", "bootout", f"{target}/{name}"])
    result = run(["launchctl", "bootstrap", target, str(path)])
    if result.returncode != 0:
        said = result.stderr.strip()
        raise BotApiError(f"launchctl bootstrap failed: {said}", "agent_failed", said=said)
    return path


def set_agent(
    enabled: bool,
    *,
    instance: str | None = None,
    agents_dir: Path | None = None,
    run: Runner = _run,
    uid: int | None = None,
) -> None:
    """Start the agent and let it start at login, or stop it so that neither a login nor a restart starts it."""
    target = f"gui/{os.getuid() if uid is None else uid}"
    name = label(instance, "botapi")
    path = (agents_dir or Path.home() / "Library" / "LaunchAgents") / f"{name}.plist"
    if enabled:
        run(["launchctl", "enable", f"{target}/{name}"])
        run(["launchctl", "bootstrap", target, str(path)])
    else:
        run(["launchctl", "bootout", f"{target}/{name}"])
        run(["launchctl", "disable", f"{target}/{name}"])


# ---- in use: switching and watching ---------------------------------------------------------------------------------
CHECK_SECONDS = 30.0
DOWN_ALERT_SECONDS = 120.0
LISTEN_SECONDS = 120.0  # how long `use` waits for the server to answer before the bot moves to it
CLOUD_BACK_MINUTES = 10  # Telegram: the cloud takes a bot back 10 minutes after its logOut

Http = Callable[..., tuple[int, str]]


def set_mode(conn: sqlite3.Connection, value: str, why: str) -> None:
    """Which server the family bot is on, and why, in one transaction."""
    with transaction(conn):
        conn.execute(
            "INSERT INTO host_setting(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (MODE_KEY, value),
        )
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
    """Core's side loop over the own Bot API server: one that does not answer at all, drops requests or refuses the bot
    for two minutes is told, once until it is up again. One that is slow or answers 5xx is the home internet: the clock
    neither starts nor stops. The bot is never moved: OpenClaw polls this server by its fixed apiRoot, and the owner
    decides."""

    def __init__(
        self,
        alerts: Any,
        events: Any,
        *,
        probe: Callable[[], Awaitable[str]],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.alerts, self.events, self.probe, self.clock = alerts, events, probe, clock
        self.down_since: float | None = None
        self.told = False

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.step()
            except Exception as exc:  # logged, and tried again at the next check
                self.events.log("botapi_watch_failed", {"error": type(exc).__name__})
            await sleep_or_stop(stop, CHECK_SECONDS)

    async def step(self) -> None:
        now = self.clock()
        state = await self.probe()
        if state == "up":
            self.down_since, self.told = None, False
            return
        if state != "down":  # slow or 5xx: neither starts nor stops the clock
            return
        self.down_since = now if self.down_since is None else self.down_since
        if now - self.down_since >= DOWN_ALERT_SECONDS and not self.told:
            self.told = self.alerts.raise_("botapi_down") or True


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
    core = label(cfg.instance, "core")
    core_plist = Path.home() / "Library" / "LaunchAgents" / f"{core}.plist"
    local = local_root(cfg)
    if action == "use":
        set_agent(True, instance=cfg.instance, run=run, uid=uid)
        deadline = time.monotonic() + wait
        while not _answers(http, local + "/"):
            if time.monotonic() >= deadline:
                raise _silent(cfg)
            time.sleep(2.0)
        say("klepa: stopping Core; messages sent in the next seconds may be lost")
        run(["launchctl", "bootout", f"{target}/{core}"])
        try:
            if not _ok(http, f"{cfg.api_root}/bot{token}/logOut", "POST"):
                raise BotApiError("the cloud did not let the bot go; nothing changed")
            if not _ok(http, f"{local}/bot{token}/getMe"):
                say(f"klepa: the own server did not take the bot; the cloud takes it back in {CLOUD_BACK_MINUTES} "
                    "minutes, and Core stays on the cloud")  # fmt: skip
                return 7
            conn = db.connect(cfg.core_db_path)
            try:
                set_mode(conn, "local", "use")
            finally:
                conn.close()
            say("klepa: the family bot is on the own Bot API server")
            return 0
        finally:
            run(["launchctl", "bootstrap", target, str(core_plist)])
    if action == "leave":
        say("klepa: stopping Core; messages sent in the next seconds may be lost")
        run(["launchctl", "bootout", f"{target}/{core}"])
        try:
            _ok(http, f"{local}/bot{token}/logOut", "POST")  # a server that is down has nothing to give back
            set_agent(False, instance=cfg.instance, run=run, uid=uid)
            conn = db.connect(cfg.core_db_path)
            try:
                set_mode(conn, "cloud", "leave")
            finally:
                conn.close()
            say(f"klepa: the family bot is back on the cloud; Telegram lets it in {CLOUD_BACK_MINUTES} minutes "
                "after it left the cloud, so it may answer late until then")  # fmt: skip
            return 0
        finally:
            run(["launchctl", "bootstrap", target, str(core_plist)])
    raise BotApiError(f"no such action: {action}")


class BotRefused(BotApiError):
    """The own server would not take the bot after the cloud let it go: most likely its api_id and api_hash."""


def _silent(cfg: Config) -> BotApiError:
    logs = str(cfg.data_dir / "logs")
    return BotApiError(
        f"the own Bot API server does not answer for the bot: see its logs, {logs}/botapi*.log", "server_silent",
        logs=logs,
    )  # fmt: skip


def on_own_server(cfg: Config) -> bool:
    """Core's own word on where the family bot is: the config allows the own server and core.db says it is on it."""
    return cfg.bot_api == "local" and moved(cfg.core_db_path)


def moved(core_db: Path) -> bool:
    """core.db says the family bot is on the own server; a core.db not there yet, or older than its schema, does not."""
    from . import db

    if not core_db.exists():
        return False
    conn = db.connect(core_db)
    try:
        return mode(conn) == "local"
    except sqlite3.OperationalError:
        return False
    finally:
        conn.close()


def take(cfg: Config, *, http: Http = _http, wait: float = LISTEN_SECONDS, left_cloud: bool = False) -> None:
    """A fresh install's family bot onto its own server (setup's botapi step, #536): no Core runs yet, so none is
    stopped. The cloud lets the bot go only once the own server answers; Core's state then says it is on it. Run
    again it changes nothing for a bot already there; `left_cloud`: a run before let the bot go and the own server
    refused it, so the cloud is not asked again (it would refuse for ten minutes, then take the bot back)."""
    from . import db
    from .config import read_token

    if cfg.bot_api != "local":
        raise BotApiError('set bot_api = "local" under [telegram] in the config first')
    token = read_token(cfg)
    local = local_root(cfg)
    deadline = time.monotonic() + wait
    while not _answers(http, local + "/"):  # setup restarted its agent just before: it may not listen yet
        if time.monotonic() >= deadline:
            raise _silent(cfg)
        time.sleep(2.0)
    # a bot Core's state puts on the own server is never sent to the cloud's logOut again: within ten minutes it is
    # refused, after them the cloud would take the bot back only to let it go (re-review of #567, N1)
    there = on_own_server(cfg)
    left_cloud = left_cloud or there
    if not left_cloud and not _ok(http, f"{cfg.api_root}/bot{token}/logOut", "POST"):
        raise BotApiError(
            "the cloud did not let the bot go; nothing changed: check the internet and run setup again", "cloud_kept"
        )
    if not _ok(http, f"{local}/bot{token}/getMe"):
        if there:  # it took the bot with these keys before: they are not what is wrong (#569, P2)
            raise _silent(cfg)
        raise BotRefused(
            "the own Bot API server did not take the bot: its api_id and api_hash are most likely wrong. Run setup "
            "again: it asks for them anew and finishes the move",
            "refused",
        )
    if there:
        return
    conn = db.connect(cfg.core_db_path)
    try:
        db.migrate(conn)
        set_mode(conn, "local", "use")
    finally:
        conn.close()


def give_back(cfg: Config, token: str, *, http: Http = _http) -> None:
    """The family bot's token changes while the bot is on the own server (setup --from bot): the old bot leaves the
    own server, and Core's state says cloud, so the new bot is moved there from the cloud as a fresh one is."""
    from . import db

    _ok(http, f"{local_root(cfg)}/bot{token}/logOut", "POST")  # a server that is down has nothing to give back
    conn = db.connect(cfg.core_db_path)
    try:
        set_mode(conn, "cloud", "leave")
    finally:
        conn.close()


# ---- Core's probes ------------------------------------------------------------------------------------------------
async def probe(session: aiohttp.ClientSession, cfg: Config, token: str) -> str:
    """ "up" when the own server answers getMe. "down" when nothing listens, it drops the request without an answer
    (it crashed on it), or it refuses the bot (its keys, a logOut elsewhere). "unsure" when it is slow or answers 5xx:
    Telegram out of its reach, the home internet, which the cloud would not help (the final review's I1)."""
    try:
        async with session.get(f"{local_root(cfg)}/bot{token}/getMe", timeout=aiohttp.ClientTimeout(total=20)) as resp:
            if resp.status == 200:
                return "up"
            return "unsure" if resp.status >= 500 else "down"
    except TimeoutError:
        return "unsure"
    except aiohttp.ClientError:  # refused, reset, disconnected: no answer at all
        return "down"
