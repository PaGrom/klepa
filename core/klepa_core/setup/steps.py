"""The setup run's steps, in order (installer design, section 3). Each asks what it needs, does it, and keeps its
answers in the progress file; the run marks a step done only after it returned, so a stop means doing it again."""

from __future__ import annotations

import contextlib
import hashlib
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiohttp

from .. import db, macos
from ..app import init_layout
from ..config import (
    DEFAULT_EGRESS_PORT,
    DEFAULT_GATEWAY_PORT,
    DEFAULT_HOST_API_PORT,
    DEFAULT_MODEL,
    DEFAULT_OPENAI_MODEL,
    Config,
    ConfigError,
    _check_data_dir,
    bot_id,
    load_config,
)
from ..durable import partial_name, sha256_of, write_exclusive
from ..host import install as host
from ..instance import program_root
from ..keys import ensure_private_dir, load_key, paper_copy
from ..servicebot import bind_owner_chat, new_bind_code
from ..telegram.client import BotApi, Conflict, NotSent, TelegramError, Unauthorized
from . import compose, discover, pairing
from .state import Progress
from .texts import Texts
from .ui import Asker


class StepFailed(Exception):
    """A step could not finish; its text says why and what to do. The run stops, and goes on from here next time."""


class StepSkipped(Exception):
    """The person chose to do this step later: it stays undone, the run goes on, and the end names it."""


SPEECH_MODEL_URL = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo-q8_0.bin"
SPEECH_MODEL_NAME = "ggml-large-v3-turbo-q8_0.bin"
SPEECH_MODEL = (874188075, "317eb69c11673c9de1e1f0d459b253999804ec71ac4c23c17ecf5fbe24e259a1")
READING_PROGRAMS = ("whisper-cpp", "ffmpeg", "poppler")
START_SECONDS = 600.0


def _run_attached(argv: list[str]) -> int:
    return subprocess.run(argv, check=False).returncode  # the person sees brew's own output


def _download(url: str, dest: Path) -> None:
    with urllib.request.urlopen(url, timeout=60) as response, dest.open("wb") as out:
        shutil.copyfileobj(response, out, 1024 * 1024)


def _wait_running(cfg: Config, seconds: float) -> bool:
    """True once Core's gateway reports RUNNING after `since` (the model answered its probe), within `seconds`."""
    since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        with contextlib.suppress(sqlite3.Error):
            conn = sqlite3.connect(f"file:{cfg.core_db_path}?mode=ro", uri=True)
            try:
                row = conn.execute(
                    "SELECT data FROM event_log WHERE kind = 'host_state' AND at >= ? ORDER BY id DESC LIMIT 1",
                    (since,),
                ).fetchone()
            finally:
                conn.close()
            if row is not None and '"RUNNING"' in row[0]:
                return True
        time.sleep(3)
    return False


@dataclass
class Context:
    instance: str
    ask: Asker
    progress: Progress
    texts: Texts
    agents_dir: Path = field(default_factory=lambda: Path.home() / "Library" / "LaunchAgents")
    old_openclaw: Path | None = field(default_factory=lambda: Path.home() / ".openclaw" / "openclaw.json")
    api_root: str = "https://api.telegram.org"
    service_api_root: str | None = None
    pair_code: Callable[[], str] = pairing.new_code
    bind_code: Callable[[], str] = new_bind_code
    pairing_seconds: float = pairing.PAIRING_SECONDS
    poll_timeout: int = 30
    is_mac: Callable[[], bool] = lambda: platform.system() == "Darwin"
    host_install: Callable[[Config], object] = host.install
    host_login: Callable[[Config, str], str] = host.login
    host_login_device: Callable[[Config], str] = host.login_device
    run_attached: Callable[[list[str]], int] = _run_attached
    which: Callable[[str], str | None] = shutil.which
    download: Callable[[str, Path], None] = _download
    speech_model: tuple[int, str] = SPEECH_MODEL
    programs: Path | None = None
    service_install: Callable[[Config, Path], object] = lambda cfg, path: macos.install(cfg, path, Path(sys.executable))
    wait_running: Callable[[Config, float], bool] = _wait_running
    paper: Callable[[Config], list[str]] = lambda cfg: paper_copy(load_key(cfg.signing_key_path))

    def __post_init__(self) -> None:
        if self.programs is None:
            self.programs = program_root(self.instance)

    @property
    def answers(self) -> dict[str, Any]:
        return self.progress.answers

    def say(self, key: str, **values: Any) -> None:
        self.ask.say(self.texts.get(key, **values))

    def fail(self, key: str, **values: Any) -> StepFailed:
        return StepFailed(self.texts.get(key, **values))

    def others(self) -> list[discover.Install]:
        return [found for found in discover.installs(self.agents_dir) if found.instance != self.instance]

    def write_config(self) -> Path:
        path = Path(self.answers["data_dir"]) / "config.toml"
        roots = {"api_root": self.api_root}
        if self.service_api_root is not None:
            roots["service_api_root"] = self.service_api_root
        compose.write(path, {"instance": self.instance, **roots, **self.answers})
        self.progress.set_answer("config", str(path))
        return path


@dataclass(frozen=True)
class Step:
    name: str
    run: Callable[[Context], Awaitable[None]]


def token_hash(token: str) -> str:
    return hashlib.sha256(token.strip().encode()).hexdigest()


def _store_secret(path: Path, secret: str) -> None:
    """A token file, 0600, replaced whole (a new bot for `--from bot`)."""
    ensure_private_dir(path.parent)
    temp = path.parent / partial_name(path.name)
    with contextlib.suppress(FileNotFoundError):
        temp.unlink()
    write_exclusive(path.parent, temp.name, secret.strip().encode(), mode=0o600)
    os.replace(temp, path)


async def checks(ctx: Context) -> None:
    if not ctx.is_mac():
        raise ctx.fail("not_a_mac")
    for found in ctx.others():
        ctx.say("other_install", label=found.label, config=found.config or "?")
    taken = discover.ports_in([found.config for found in ctx.others() if found.config is not None])
    names = ("api_port", "proxy_port", "gateway_port", "bot_api_port")
    starts = (DEFAULT_HOST_API_PORT, DEFAULT_EGRESS_PORT, DEFAULT_GATEWAY_PORT, 8081)
    ports: dict[str, int] = {}
    for name, start in zip(names, starts, strict=True):
        port = discover.free_ports(start, taken | set(ports.values()), 1)[0]
        ports[name] = port
    ctx.progress.set_answer("ports", ports)
    ctx.progress.set_answer("locale", discover.mac_locale())
    zone = ctx.ask.text("timezone", discover.mac_timezone())
    try:
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError):
        raise ctx.fail("bad_timezone", zone=zone) from None
    ctx.progress.set_answer("timezone", zone)


async def folders(ctx: Context) -> None:
    home = Path.home()
    data = Path(ctx.ask.text("data_dir", str(home / "Klepa" / ctx.instance))).expanduser()
    documents = Path(
        ctx.ask.text("documents_dir", str(home / "Documents" / f"Klepa {ctx.instance.capitalize()}"))
    ).expanduser()
    if not data.is_absolute() or not documents.is_absolute():
        raise ctx.fail("folder_not_absolute")
    try:
        _check_data_dir(data)
    except ConfigError:
        raise ctx.fail("data_dir_synced", path=data) from None
    ensure_private_dir(data)
    documents.mkdir(parents=True, exist_ok=True)
    ctx.progress.set_answer("data_dir", str(data))
    ctx.progress.set_answer("documents_dir", str(documents))


async def _check_bot(ctx: Context, api: BotApi, token: str, *, kind: str) -> str:
    """The bot's @name, confirmed by the person; a token some other program uses needs a typed yes."""
    try:
        me = await api.get_me()
    except Unauthorized:
        raise ctx.fail("token_refused") from None
    except (TelegramError, NotSent) as exc:
        raise ctx.fail("telegram_unreachable", why=type(exc).__name__) from None
    username = str(me.get("username") or "")
    ctx.say("bot_found", kind=ctx.texts.get(kind), username=username, name=me.get("first_name", ""))
    if not ctx.ask.confirm("bot_is_right", True):
        raise ctx.fail("bot_not_right")
    configs = [found.config for found in ctx.others() if found.config is not None]
    in_use = token_hash(token) in discover.token_hashes(configs, ctx.old_openclaw)
    if not in_use:
        try:
            await api.get_updates(None, 0)  # nothing is confirmed: whoever else polls it still gets every update
        except Conflict:
            in_use = True
    if in_use:
        ctx.say("token_in_use", username=username)
        if ctx.ask.text("token_in_use", "").strip().lower() != "yes":
            raise ctx.fail("token_in_use_stopped")
    return username


async def bot(ctx: Context) -> None:
    token = ctx.ask.secret("bot_token")
    async with aiohttp.ClientSession() as session:
        username = await _check_bot(ctx, BotApi(session, ctx.api_root, token), token, kind="family_bot")
    path = Path(ctx.answers["data_dir"]) / "keys" / "family-bot.token"
    _store_secret(path, token)
    ctx.progress.set_answer("token_file", str(path))
    ctx.progress.set_answer("bot_username", username)


def _family_token(ctx: Context) -> str:
    return Path(ctx.answers["token_file"]).read_text(encoding="utf-8").strip()


async def members(ctx: Context) -> None:
    paired: list[dict[str, Any]] = list(ctx.answers.get("members", []))
    async with aiohttp.ClientSession() as session:
        api = BotApi(session, ctx.api_root, _family_token(ctx))
        while True:
            owner_missing = not any(member["role"] == "owner" for member in paired)
            if not owner_missing and not ctx.ask.confirm("add_member", False):
                break
            code = ctx.pair_code()
            ctx.say(
                "owner_pairing" if owner_missing else "member_pairing",
                username=ctx.answers.get("bot_username", ""),
                code=code,
            )
            found = await pairing.pair(
                api,
                code=code,
                taken={member["telegram_id"] for member in paired},
                reply=ctx.texts.get("paired_reply"),
                seconds=ctx.pairing_seconds,
                poll_timeout=ctx.poll_timeout,
            )
            if found is None:
                raise ctx.fail("pairing_expired")
            telegram_id, first_name = found
            name = ctx.ask.text("member_name", first_name or None).strip()
            if not name:
                raise ctx.fail("member_needs_name")
            role = "owner" if owner_missing else "member"
            person_id = "owner" if owner_missing else f"member{len(paired) + 1}"
            paired.append({"person_id": person_id, "telegram_id": telegram_id, "name": name, "role": role})
            ctx.progress.set_answer("members", paired)  # kept at once: a stop after this never pairs them again
            ctx.say("paired", name=name)


async def service_bot(ctx: Context) -> None:
    token = ctx.ask.secret("service_token")
    if bot_id(token.strip()) == bot_id(_family_token(ctx)):
        raise ctx.fail("service_is_family")
    root = ctx.service_api_root or ctx.api_root
    async with aiohttp.ClientSession() as session:
        api = BotApi(session, root, token.strip())
        username = await _check_bot(ctx, api, token, kind="service_bot")
        path = Path(ctx.answers["data_dir"]) / "keys" / "service-bot.token"
        _store_secret(path, token)
        ctx.progress.set_answer("service_token_file", str(path))
        config = ctx.write_config()
        cfg = load_config(config)
        init_layout(cfg)
        code = ctx.bind_code()
        ctx.say("service_binding", username=username, code=code)
        conn = db.connect(cfg.core_db_path)
        try:
            chat = await bind_owner_chat(
                cfg, api, conn, code, lambda _question: ctx.ask.confirm("bind_service_bot", True),
                deadline_seconds=ctx.pairing_seconds, poll_timeout=ctx.poll_timeout,
            )  # fmt: skip
        finally:
            conn.close()
    if chat is None:
        raise ctx.fail("service_not_bound")
    ctx.say("service_bound")


def _config(ctx: Context) -> tuple[Path, Config]:
    path = ctx.write_config()
    return path, load_config(path)


async def model(ctx: Context) -> None:
    choice = ctx.ask.choose("model", ("claude", "chatgpt"), "claude")
    ctx.progress.set_answer("model", DEFAULT_OPENAI_MODEL if choice == "chatgpt" else DEFAULT_MODEL)
    _, cfg = _config(ctx)
    ctx.say("host_installing")
    ctx.host_install(cfg)
    if choice == "chatgpt":
        ctx.say("chatgpt_warning")
        if ctx.ask.choose("chatgpt_when", ("now", "later"), "now") == "later":
            raise StepSkipped
        ctx.host_login_device(cfg)
    else:
        ctx.say("claude_how")
        ctx.host_login(cfg, ctx.ask.secret("setup_token"))
    ctx.say("model_ready")


async def reading(ctx: Context) -> None:
    if not ctx.ask.confirm("reading", True):
        ctx.say("reading_skipped")
        return
    brew = ctx.which("brew")
    if brew is None:
        raise ctx.fail("no_brew")
    if ctx.run_attached([brew, "install", *READING_PROGRAMS]) != 0:
        raise ctx.fail("brew_failed")
    assert ctx.programs is not None
    folder = ctx.programs / "models"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / SPEECH_MODEL_NAME
    size, digest = ctx.speech_model
    if not (target.exists() and target.stat().st_size == size and sha256_of(target) == digest):
        partial = folder / partial_name(SPEECH_MODEL_NAME)
        ctx.say("speech_model_downloading", megabytes=size // 1_000_000)
        try:
            ctx.download(SPEECH_MODEL_URL, partial)
        except OSError as exc:
            partial.unlink(missing_ok=True)
            raise ctx.fail("speech_model_unreachable", why=type(exc).__name__) from None
        if partial.stat().st_size != size or sha256_of(partial) != digest:
            partial.unlink(missing_ok=True)
            raise ctx.fail("speech_model_wrong")
        os.replace(partial, target)
    ctx.progress.set_answer("whisper_model", str(target))
    ctx.write_config()
    ctx.say("reading_ready")


async def own_botapi(ctx: Context) -> None:
    if ctx.ask.confirm("own_botapi", False):
        ctx.say("botapi_commands", config=ctx.write_config())


async def paper(ctx: Context) -> None:
    _, cfg = _config(ctx)
    init_layout(cfg)
    ctx.say("paper_note")
    for line in ctx.paper(cfg):
        ctx.ask.say(line)
    if not ctx.ask.confirm("paper_written", True):
        raise ctx.fail("paper_later")


async def start(ctx: Context) -> None:
    if not ctx.progress.done("model"):
        ctx.say("start_after_model")
        raise StepSkipped
    path, cfg = _config(ctx)
    ctx.service_install(cfg, path)
    ctx.say("starting")
    if not ctx.wait_running(cfg, START_SECONDS):
        raise ctx.fail("not_running", config=path)
    ctx.say("ready", username=ctx.answers.get("bot_username", ""))


STEPS: tuple[Step, ...] = (
    Step("checks", checks),
    Step("folders", folders),
    Step("bot", bot),
    Step("members", members),
    Step("service-bot", service_bot),
    Step("model", model),
    Step("reading", reading),
    Step("botapi", own_botapi),
    Step("paper", paper),
    Step("start", start),
)
