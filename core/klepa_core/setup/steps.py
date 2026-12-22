"""The setup run's steps, in order (installer design, section 3). Each asks what it needs, does it, and keeps its
answers in the progress file; the run marks a step done only after it returned, so a stop means doing it again."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiohttp

from .. import botapi, db, importer, macos
from ..app import init_layout
from ..config import (
    DEFAULT_EGRESS_PORT,
    DEFAULT_GATEWAY_PORT,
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
from ..move.old import OldKlepa, OldKlepaError
from ..servicebot import bind_owner_chat, new_bind_code
from ..telegram.client import Ambiguous, BadRequest, BotApi, Conflict, NotSent, TelegramError, Unauthorized
from . import compose, discover, pairing
from .state import Progress
from .texts import Texts
from .ui import Asker, Scripted


class StepFailed(Exception):
    """A step could not finish; its text says why and what to do. The run stops, and goes on from here next time."""


class StepSkipped(Exception):
    """The person chose to do this step later: it stays undone, the run goes on, and the end names it."""


SPEECH_MODEL_URL = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo-q8_0.bin"
SPEECH_MODEL_NAME = "ggml-large-v3-turbo-q8_0.bin"
SPEECH_MODEL = (874188075, "317eb69c11673c9de1e1f0d459b253999804ec71ac4c23c17ecf5fbe24e259a1")
READING_PROGRAMS = ("whisper-cpp", "ffmpeg", "poppler")
START_SECONDS = 600.0


TOKEN_SHAPE = re.compile(r"\d+:[A-Za-z0-9_-]+")  # @BotFather's: the bot's id, a colon, the secret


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
    host_install: Callable[..., object] = host.install
    host_login: Callable[[Config, str], str] = host.login
    host_login_device: Callable[[Config], str] = host.login_device
    list_models: Callable[[Config], list[tuple[str, str]]] = host.available_models
    run_attached: Callable[[list[str]], int] = _run_attached
    which: Callable[[str], str | None] = shutil.which
    download: Callable[[str, Path], None] = _download
    speech_model: tuple[int, str] = SPEECH_MODEL
    programs: Path | None = None
    service_install: Callable[[Config, Path], object] = lambda cfg, path: macos.install(cfg, path, Path(sys.executable))
    wait_running: Callable[[Config, float], bool] = _wait_running
    paper: Callable[[Config], list[str]] = lambda cfg: paper_lines(cfg)
    private_screen: Callable[[], bool] = lambda: sys.stdout.isatty()
    clear_screen: Callable[[], None] = lambda: print("\033[2J\033[3J\033[H", end="", flush=True)
    stop_core: Callable[[], None] | None = None
    move_from: Path | None = None  # stage 6: the old Klepa's root (`~/.openclaw`), read only
    botapi_install: Callable[[Config, Path], object] = lambda cfg, path: _botapi_install(cfg, path)
    botapi_missing: Callable[[], tuple[list[str], bool]] = lambda: botapi.missing()
    botapi_take: Callable[..., object] = lambda cfg, **kw: botapi.take(cfg, **kw)
    import_vault: Callable[[Config, Path], object] = lambda cfg, root: _import_vault(cfg, root)

    def stop_running_core(self) -> None:
        """Before a step polls a bot Core polls: one poller per bot (setup --from on a started Klepa)."""
        if self.stop_core is not None:
            self.stop_core()
            return
        macos.uninstall(instance=self.instance)
        macos.unload_gateway(instance=self.instance)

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

    def config(self) -> Config:
        return load_config(self.write_config())


@dataclass(frozen=True)
class Step:
    name: str
    run: Callable[[Context], None]


def paper_lines(cfg: Config) -> list[str]:
    """The signing key's lines; the key is made first if it is not there: with one bot no step before made it
    (binding the second bot did), and paper stopped with KeyFileError (the family trial)."""
    init_layout(cfg)
    return paper_copy(load_key(cfg.signing_key_path))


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


def telegram(
    ctx: Context, work: Callable[[aiohttp.ClientSession], Coroutine[Any, Any, Any]], *, cloud_bot: str | None = None
) -> Any:
    """Telegram calls in a loop of their own, so every other part of a step is plain blocking code: questionary runs
    its own loop, and Ctrl-C stops a download or a wait at once. `cloud_bot`: the bot the cloud is asked about. One
    that left the cloud and is refused there is most likely not back yet, which is no wrong token (#569, M6)."""

    def refused(key: str, **values: str) -> StepFailed:
        away = cloud_bot is not None and ctx.answers.get("botapi_left_cloud") == cloud_bot
        return ctx.fail("botapi_cloud_later") if away else ctx.fail(key, **values)

    async def session() -> Any:
        async with aiohttp.ClientSession() as http:
            return await work(http)

    try:
        return asyncio.run(session())
    except Unauthorized:
        raise refused("token_refused") from None
    except BadRequest as exc:
        if exc.code == 404:  # Telegram's answer to a token of no bot: the token, not the internet
            raise refused("token_refused") from None
        raise refused("telegram_unreachable", why=type(exc).__name__) from None
    except Conflict:
        raise ctx.fail("token_in_use_stopped") from None
    except (TelegramError, NotSent, Ambiguous) as exc:
        raise ctx.fail("telegram_unreachable", why=type(exc).__name__) from None


class _FamilyApi(BotApi):
    """The family bot's API for a step. The cloud's first answer for a bot that left it means it has the bot back,
    whatever the step does next: the botapi step then asks the cloud to let the bot go (#567, N3)."""

    def __init__(self, http: aiohttp.ClientSession, ctx: Context, root: str, token: str) -> None:
        super().__init__(http, root, token)
        self._ctx, self._bot = ctx, bot_id(token) if root == ctx.api_root else None

    async def call(
        self, method: str, params: dict[str, Any], *, timeout: float, form: aiohttp.FormData | None = None
    ) -> Any:
        try:
            answer = await super().call(method, params, timeout=timeout, form=form)
        except Conflict:  # another program polls the bot there: the cloud has it
            self._back()
            raise
        self._back()
        return answer

    def _back(self) -> None:
        if self._bot is not None and self._ctx.answers.get("botapi_left_cloud") == self._bot:
            self._ctx.progress.set_answer("botapi_left_cloud", None)


def checks(ctx: Context) -> None:
    if not ctx.is_mac():
        raise ctx.fail("not_a_mac")
    for found in ctx.others():
        ctx.say("other_install", label=found.label, config=found.config or "?")
    names = ("proxy_port", "gateway_port", "bot_api_port")
    stored = ctx.answers.get("ports")
    if not (isinstance(stored, dict) and set(names) <= set(stored)):  # a rerun keeps them: its services hold them
        taken = discover.ports_in([found.config for found in ctx.others() if found.config is not None])
        starts = (DEFAULT_EGRESS_PORT, DEFAULT_GATEWAY_PORT, 8081)
        ports: dict[str, int] = {}
        for name, start in zip(names, starts, strict=True):
            port = discover.free_ports(start, taken | set(ports.values()), 1)[0]
            ports[name] = port
        ctx.progress.set_answer("ports", ports)
    locale = discover.mac_locale()
    if ctx.move_from is not None:  # the Mac's first language need not be the family's (the rehearsal, #414)
        shown = {code: ctx.texts.get(f"locale_{code}") for code in discover.LOCALES}
        chosen = ctx.answers.get("locale")  # a rerun keeps the family's language (review of #415)
        default = chosen if chosen in discover.LOCALES else locale
        locale = ctx.ask.choose("locale", discover.LOCALES, default, names=shown)
    ctx.progress.set_answer("locale", locale)
    zone = ctx.ask.text("timezone", discover.mac_timezone())
    try:
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError):
        raise ctx.fail("bad_timezone", zone=zone) from None
    ctx.progress.set_answer("timezone", zone)
    if ctx.move_from is not None and "config" in ctx.answers:  # a prepared move's language or zone, mended
        ctx.write_config()


def folders(ctx: Context) -> None:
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
    if ctx.move_from is not None:
        _not_in_old_workspace(ctx, documents)  # before it is made: the old Klepa's folder is never written to
    ensure_private_dir(data)
    documents.mkdir(parents=True, exist_ok=True)
    ctx.progress.set_answer("data_dir", str(data))
    ctx.progress.set_answer("documents_dir", str(documents))


def _check_bot(ctx: Context, root: str, token: str, *, kind: str) -> str:
    """The bot's @name, confirmed by the person; a token some other program uses needs a typed yes."""
    ctx.say("token_pasted", masked=f"{token[:4]}…{token[-3:]}")  # a wrong paste is seen; never all of it
    if not TOKEN_SHAPE.fullmatch(token):  # something else was on the clipboard: never sent to Telegram
        raise ctx.fail("not_a_token")
    cloud_bot = bot_id(token) if root == ctx.api_root else None
    me = telegram(ctx, lambda http: _FamilyApi(http, ctx, root, token).get_me(), cloud_bot=cloud_bot)
    username = str(me.get("username") or "")
    ctx.say("bot_found", kind=ctx.texts.get(kind), username=username, name=me.get("first_name", ""))
    if not ctx.ask.confirm("bot_is_right", True):
        raise ctx.fail("bot_not_right")
    configs = [found.config for found in ctx.others() if found.config is not None]
    in_use = token_hash(token) in discover.token_hashes(configs, ctx.old_openclaw)

    async def polled_elsewhere(http: aiohttp.ClientSession) -> bool:
        try:
            await BotApi(http, root, token).get_updates(None, 0)  # confirms nothing: the other poller loses nothing
        except Conflict:
            return True
        return False

    if not in_use and telegram(ctx, polled_elsewhere):
        in_use = True
    if in_use:
        ctx.say("token_in_use", username=username)
        if ctx.ask.text("token_in_use", "").strip().lower() != "yes":
            raise ctx.fail("token_in_use_stopped")
    return username


def bot(ctx: Context) -> None:
    token = ctx.ask.secret("bot_token").strip()
    # a new bot on a Klepa whose bot is on the own server: the new one is checked on the cloud, where it still is, and
    # the old one leaves the own server; the botapi step then moves the new one (review of #567, I3)
    new_bot = _on_own_server(ctx) and bot_id(token) != bot_id(_family_token(ctx))
    username = _check_bot(ctx, ctx.api_root if new_bot else _family_root(ctx), token, kind="family_bot")
    if new_bot:
        botapi.give_back(ctx.config(), _family_token(ctx))
    path = Path(ctx.answers["data_dir"]) / "keys" / "family-bot.token"
    _store_secret(path, token)
    ctx.progress.set_answer("token_file", str(path))
    ctx.progress.set_answer("bot_username", username)
    _channel_mode(ctx)


def _channel_mode(ctx: Context) -> None:
    """Channel mode, the only one (#442, #536), on the own Bot API server, which it needs in the same file: set before
    the model step loads the config."""
    ctx.progress.set_answer("bot_api", "local")
    ctx.progress.set_answer("host_mode", "channel")


def _on_own_server(ctx: Context) -> bool:
    """Core's state says the family bot is on the own server (#536): the answers allow it and core.db says so."""
    data = ctx.answers.get("data_dir")
    return ctx.answers.get("bot_api") == "local" and data is not None and botapi.moved(Path(data) / "core.db")


def _family_root(ctx: Context) -> str:
    """The family bot's API: its own server once the botapi step moved it there (#536). A call to the cloud after that
    would take the bot back from the own server ten minutes on."""
    if not _on_own_server(ctx):
        return ctx.api_root
    return f"http://127.0.0.1:{int(ctx.answers['ports']['bot_api_port'])}"  # botapi.local_root, before a config


def botapi_due(ctx: Context, from_step: str) -> bool:
    """setup --from on an ordinary install: the botapi step runs again when the family bot is not on the own server
    yet (an install set up before #536, or one whose step failed) or when the bot step may give it a new bot."""
    if ctx.move_from is not None or ctx.answers.get("move_from"):
        return False  # the move moves the bot at `klepa move`
    return from_step == "bot" or not _on_own_server(ctx)


def _family_token(ctx: Context) -> str:
    return Path(ctx.answers["token_file"]).read_text(encoding="utf-8").strip()


def members(ctx: Context) -> None:
    paired: list[dict[str, Any]] = list(ctx.answers.get("members", []))
    token = _family_token(ctx)
    root = _family_root(ctx)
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
        taken = {member["telegram_id"] for member in paired}

        async def wait_for_code(
            http: aiohttp.ClientSession, code: str = code, taken: set[int] = taken
        ) -> tuple[int, str] | None:
            api = _FamilyApi(http, ctx, root, token)
            return await pairing.pair(
                api,
                code=code,
                taken=taken,
                reply=ctx.texts.get("paired_reply"),
                seconds=ctx.pairing_seconds,
                poll_timeout=ctx.poll_timeout,
            )

        found = telegram(ctx, wait_for_code, cloud_bot=bot_id(token) if root == ctx.api_root else None)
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


def service_mode_default(ctx: Context) -> str:
    """One bot for a new install; an install with a service bot keeps it unless the person says otherwise."""
    answers = ctx.progress.answers
    return "separate" if answers.get("service_token_file") and not answers.get("service_in_family") else "family"


def service_bot(ctx: Context) -> None:
    """One bot or two (the owner, 2026-12-13): with one, the service part lives in the family bot's System tab."""
    ctx.say("service_mode_price")
    # Without a terminal the choice must be given (--service-bot): an older script pipes the service token next, and
    # a silent default would hand it to the model step as its setup-token (the final review's I3).
    default = None if isinstance(ctx.ask, Scripted) else service_mode_default(ctx)
    mode = ctx.ask.choose("service_mode", ("family", "separate"), default)
    if mode == "family":
        answers = ctx.progress.answers
        left = None if answers.get("service_in_family") else answers.get("service_token_file")
        ctx.progress.set_answer("service_in_family", True)
        ctx.progress.set_answer("service_token_file", None)
        ctx.config()  # written now: the config says so even if setup stops here
        ctx.say("service_in_family")
        if left:  # the second bot's token stays on disk, guarded no more: the person decides (#235)
            ctx.say("service_token_left", path=left)
        return
    token = ctx.ask.secret("service_token").strip()
    if bot_id(token) == bot_id(_family_token(ctx)):
        raise ctx.fail("service_is_family")
    root = ctx.service_api_root or ctx.api_root
    username = _check_bot(ctx, root, token, kind="service_bot")
    path = Path(ctx.answers["data_dir"]) / "keys" / "service-bot.token"
    _store_secret(path, token)
    ctx.progress.set_answer("service_token_file", str(path))
    ctx.progress.set_answer("service_in_family", False)  # only now: a refused token leaves one bot as it was (#235)
    cfg = ctx.config()
    init_layout(cfg)
    code = ctx.bind_code()
    ctx.say("service_binding", username=username, code=code)

    async def bind(http: aiohttp.ClientSession) -> int | None:
        conn = db.connect(cfg.core_db_path)
        try:
            # the code proves the sender, and only the configured owner's own private chat counts: no question here,
            # a terminal question cannot run inside this loop
            return await bind_owner_chat(
                cfg, BotApi(http, root, token), conn, code, lambda _question: True,
                deadline_seconds=ctx.pairing_seconds, poll_timeout=ctx.poll_timeout,
            )  # fmt: skip
        finally:
            conn.close()

    if telegram(ctx, bind) is None:
        raise ctx.fail("service_not_bound")
    ctx.say("service_bound")


def model(ctx: Context) -> None:
    default = "claude"
    if ctx.move_from is not None:  # the provider the old Klepa used
        default = (
            "chatgpt" if (_old(ctx).primary_model() or "").startswith("openai") else "claude"
        )  # #397: openai-codex too
    choice = ctx.ask.choose("model", ("claude", "chatgpt"), default)
    ctx.progress.set_answer("provider", "openai" if choice == "chatgpt" else "anthropic")
    ctx.progress.set_answer("model", None)  # a model picked before may be another provider's
    cfg = ctx.config()
    ctx.say("host_installing")
    ctx.host_install(cfg)
    if choice == "chatgpt" and ctx.move_from is not None:
        ctx.write_config()  # the sign-in and the model come at the move itself (klepa move)
        ctx.say("move_login_later")
        return
    if choice == "chatgpt":
        ctx.say("chatgpt_warning")
        if ctx.ask.choose("chatgpt_when", ("now", "later"), "now") == "later":
            raise StepSkipped
        ctx.host_login_device(cfg)
    else:
        ctx.say("claude_how")
        ctx.host_login(cfg, ctx.ask.secret("setup_token"))
    # The models this account offers, as OpenClaw lists them after the sign-in, and the person picks one: never a
    # list or a default of ours, which would outlive the model (the owner, 2026-12-07 and 2026-12-08).
    offered = dict(ctx.list_models(cfg))
    if not offered:
        ctx.say("models_unknown")
        raise StepSkipped
    ctx.progress.set_answer("model", ctx.ask.choose("model_id", tuple(offered), None, names=offered))
    ctx.write_config()
    ctx.say("model_ready")


def reading(ctx: Context) -> None:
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


def own_botapi(ctx: Context) -> None:
    """The own Bot API server, which channel mode needs (#536): its keys, its build, and the family bot moved onto
    it from the cloud before Core first starts."""
    _channel_mode(ctx)  # an install set up before #536 comes here by --from: its config says so now (review I4)
    cfg = ctx.config()
    family = bot_id(_family_token(ctx))
    left = ctx.answers.get("botapi_left_cloud") == family  # a run before let it go; the own server refused it
    _botapi_server(ctx, cfg, ask_keys=left or bool(ctx.answers.get("botapi_refused")))
    try:
        ctx.botapi_take(cfg, left_cloud=left)
    except botapi.BotRefused as exc:
        ctx.progress.set_answer("botapi_left_cloud", family)  # the next run does not ask the cloud
        ctx.progress.set_answer("botapi_refused", True)  # and asks the keys anew, even if the cloud has it back
        raise _botapi_failed(ctx, exc) from None
    except botapi.BotApiError as exc:
        raise _botapi_failed(ctx, exc) from None
    ctx.progress.set_answer("botapi_left_cloud", None)
    ctx.progress.set_answer("botapi_refused", None)
    ctx.say("botapi_taken")


def _botapi_server(ctx: Context, cfg: Config, *, ask_keys: bool = False) -> None:
    """The own server's keys, asked once and never shown (again after the server refused the bot), then its build
    and its agent. What setup cannot get itself is said before anything is asked."""
    try:
        botapi.read_keys(cfg)
    except botapi.BotApiError:
        ask_keys = True
    built = botapi.binary(botapi.server_root(cfg)).exists()
    if ask_keys:
        ctx.say("botapi_what_for")
    if not built:
        _botapi_programs(ctx)
    if ask_keys:
        ctx.say("botapi_keys")
        api_id, api_hash = ctx.ask.secret("botapi_api_id"), ctx.ask.secret("botapi_api_hash")
        try:
            botapi.write_keys(cfg, api_id, api_hash)
        except botapi.BotApiError as exc:
            raise _botapi_failed(ctx, exc) from None
    if not built:
        ctx.say("botapi_build")
    try:
        ctx.botapi_install(cfg, Path(ctx.answers["config"]))
    except botapi.BotApiError as exc:
        raise _botapi_failed(ctx, exc) from None


def _botapi_programs(ctx: Context) -> None:
    """The build's programs, installed from Homebrew as the reading step's are (#569)."""
    programs, xcode = ctx.botapi_missing()
    if xcode:
        raise ctx.fail("botapi_needs_xcode")
    if not programs:
        return
    brew = ctx.which("brew")
    if brew is None:
        raise ctx.fail("botapi_no_brew")
    ctx.say("botapi_programs", programs=", ".join(programs))
    if ctx.run_attached([brew, "install", *programs]) != 0:
        raise ctx.fail("brew_failed")


def _botapi_failed(ctx: Context, exc: botapi.BotApiError) -> StepFailed:
    if exc.why is None:
        return StepFailed(str(exc))
    return ctx.fail(f"botapi_{exc.why}", config=ctx.answers["config"], **exc.fields)


def paper(ctx: Context) -> None:
    if not ctx.private_screen():
        ctx.say("paper_not_shown", instance=ctx.instance)  # never into a log or a pipe
        raise StepSkipped
    lines = ctx.paper(ctx.config())
    ctx.say("paper_note")
    for line in lines:
        ctx.ask.say(line)
    written = ctx.ask.confirm("paper_written", True)
    ctx.clear_screen()
    if not written:
        raise ctx.fail("paper_later")


def start(ctx: Context) -> None:
    if not ctx.progress.done("model"):
        ctx.say("start_after_model")
        raise StepSkipped
    cfg = ctx.config()
    path = Path(ctx.answers["config"])
    ctx.service_install(cfg, path)
    ctx.say("starting")
    if not ctx.wait_running(cfg, START_SECONDS):
        raise ctx.fail("not_running", config=path)
    ctx.say("ready", username=ctx.answers.get("bot_username", ""))


def _old(ctx: Context) -> OldKlepa:
    assert ctx.move_from is not None
    try:
        return OldKlepa.open(ctx.move_from)
    except OldKlepaError:
        raise ctx.fail("move_old_missing", path=ctx.move_from) from None


def _old_token(ctx: Context) -> str:
    token = _old(ctx).token()
    if not token:
        raise ctx.fail("move_no_token")
    return token  # in memory only: the move writes it, when the old Klepa has stopped


def _not_in_old_workspace(ctx: Context, documents: Path) -> None:
    workspace = _old(ctx).workspace()
    if workspace is not None and documents.resolve().is_relative_to(workspace.resolve()):
        raise ctx.fail("move_documents_in_vault", path=documents)


def _botapi_install(cfg: Config, config_path: Path) -> None:
    botapi.build(botapi.server_root(cfg))
    botapi.exclude_from_backups(cfg)
    botapi.install_agent(cfg, config_path, Path(sys.executable))


def _import_vault(cfg: Config, root: Path) -> object:
    return importer.run(cfg, root)


def old_bot(ctx: Context) -> None:
    token = _old_token(ctx)
    root = _family_root(ctx)  # the own server after the move: the cloud, once asked, would take the bot back (#569)
    me = telegram(ctx, lambda http: BotApi(http, root, token).get_me())
    username = str(me.get("username") or "")
    ctx.say("bot_found", kind=ctx.texts.get("move_bot"), username=username, name=me.get("first_name", ""))
    if not ctx.ask.confirm("bot_is_right", True):
        raise ctx.fail("bot_not_right")
    ctx.progress.set_answer("token_file", str(Path(ctx.answers["data_dir"]) / "keys" / "family-bot.token"))
    ctx.progress.set_answer("bot_username", username)
    ctx.progress.set_answer("move_from", str(ctx.move_from))
    ctx.progress.set_answer("service_in_family", True)  # one bot: the System tab in the owner's chat
    _channel_mode(ctx)


def old_members(ctx: Context) -> None:
    ids = _old(ctx).allowed_ids()
    if not ids:
        raise ctx.fail("move_no_members")
    token, root = _old_token(ctx), _family_root(ctx)

    async def first_name(http: aiohttp.ClientSession, chat_id: int) -> str:
        try:  # read only: the person's name as Telegram has it
            chat = await BotApi(http, root, token).call("getChat", {"chat_id": chat_id}, timeout=30)
        except TelegramError:
            return ""
        return str(chat.get("first_name") or "") if isinstance(chat, dict) else ""

    names: dict[int, str] = {}
    for number, telegram_id in enumerate(ids, 1):
        default = telegram(ctx, functools.partial(first_name, chat_id=telegram_id)) or str(telegram_id)
        ctx.say("move_member", number=number, count=len(ids), telegram_id=telegram_id)
        names[telegram_id] = ctx.ask.text("move_member_name", default).strip() or default
    labels = {str(telegram_id): names[telegram_id] for telegram_id in ids}
    owner = int(ctx.ask.choose("move_owner", tuple(labels), None, names=labels))
    members, number = [], 2
    for telegram_id in ids:
        if telegram_id == owner:
            person, role = "owner", "owner"
        else:
            person, role, number = f"member{number}", "member", number + 1
        members.append({"person_id": person, "telegram_id": telegram_id, "name": names[telegram_id], "role": role})
    ctx.progress.set_answer("members", members)


def move_botapi(ctx: Context) -> None:
    """The move's own server: built now, the bot moved onto it at the move itself, once the old Klepa has stopped."""
    _botapi_server(ctx, ctx.config())


def prepare(ctx: Context) -> None:
    from ..move import movefile

    old = _old(ctx)
    cfg = ctx.config()
    _not_in_old_workspace(ctx, cfg.documents_dir)
    workspace = old.workspace()
    if workspace is None or not workspace.is_dir():  # a drive not mounted is not an empty archive
        raise ctx.fail("move_no_workspace")
    init_layout(cfg)
    ctx.say("move_importing")
    report = ctx.import_vault(cfg, workspace)
    if isinstance(report, importer.Report):
        ctx.say("move_imported", originals=report.originals_new, notes=report.notes_new + report.notes_changed,
                problems=len(report.problems))  # fmt: skip
    if not movefile.path(cfg).exists():  # a file a hand has completed is never drafted over
        movefile.write_draft(cfg, old, datetime.now(UTC))
    ctx.say("move_prepared", path=movefile.path(cfg), config=ctx.answers["config"])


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

MOVE_STEPS: tuple[Step, ...] = (
    Step("checks", checks),
    Step("folders", folders),
    Step("old-bot", old_bot),
    Step("old-members", old_members),
    Step("model", model),
    Step("reading", reading),
    Step("botapi", move_botapi),
    Step("paper", paper),
    Step("prepare", prepare),
)
