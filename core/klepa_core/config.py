"""Installation config (TOML). Installation data never goes into the repository."""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import shlex
import stat
import tempfile
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import time as time_of_day
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .instance import GENERIC_COMMAND, command, program_root
from .instance import validate as valid_instance
from .locale import Locale, LocaleError, available_locales, load_locale, private_keywords_of_all

_PERSON_ID = re.compile(r"^[a-z0-9_-]{1,32}$")
_FORBIDDEN_DATA_ROOTS = ("Library/CloudStorage", "Library/Mobile Documents")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
# iCloud's "Desktop & Documents Folders" option syncs these; Core cannot tell whether it is on.
_SYNCABLE_HOME_FOLDERS = ("Desktop", "Documents")
_HOSTNAME = re.compile(
    r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)
_MAX_SOCKET_PATH_BYTES = 103  # sun_path on macOS holds 104 bytes with the closing NUL
DEFAULT_EGRESS_PORT = 19202
DEFAULT_GATEWAY_PORT = 19300  # OpenClaw also takes the next ports (spec 12); 18789 and up is a default install's
NO_HOST = (
    "this config has no [host]: Klepa runs only with Core's own gateway in channel mode; run "
    f"{GENERIC_COMMAND} setup --instance <name> (docs/setup.md) or add [host] as docs/configuration.md says"
)
CHANNEL_ONLY = (
    'set host.mode = "channel": Klepa runs only in channel mode, on its own gateway and its own Bot API server. '
    "An install set up before that: under 0.3.65, "
    f"{GENERIC_COMMAND} setup --instance <name> --from botapi writes it and moves "
    "the family bot; one made by hand: the by-hand steps in docs/configuration.md (docs/upgrading.md)"
)
# The provider is Anthropic's API, or a ChatGPT account (OpenClaw's Codex login), through the proxy (installer design,
# section 2). The gateway's settings keep a model id whole, so an OpenAI id may hold dots.
MODEL_ID = _MODEL = re.compile(r"^(anthropic/[a-z0-9][a-z0-9-]{0,63}|openai/[a-z0-9][a-z0-9.-]{0,63})$")
# Klepa names no model: the person picks one of those the account offers, as OpenClaw lists them, and a name of ours
# would outlive the model (the owner, 2026-12-08). The config keeps the provider, and the model once picked.
PROVIDERS = ("anthropic", "openai")
# What the ChatGPT route reaches: the model's endpoint, and the sign-in service that refreshes the login.
OPENAI_HOSTS = (("chatgpt.com", 443), ("auth.openai.com", 443))
BRAVE_API = ("api.search.brave.com", 443)  # web search (#63)
HOMEBREW_BIN = Path("/opt/homebrew/bin")
# Keys of [processing] from before stage 2c-2, when the model began to read photos and scans: an old config still loads.
_GONE_PROCESSING = ("ocr_languages", "ocrmypdf", "tessdata", "tesseract")

log = logging.getLogger("klepa_core")


class ConfigError(Exception):
    """The installation config is invalid. Messages never include secrets."""


@dataclass(frozen=True)
class Member:
    person_id: str
    telegram_id: int
    name: str
    role: str


@dataclass(frozen=True)
class HostConfig:
    """The agent host behind the gatekeeper (docs/architecture.md: Host interface)."""

    proxy_port: int
    egress_allow: tuple[tuple[str, int], ...]
    socket_path: Path
    gateway_port: int = DEFAULT_GATEWAY_PORT
    provider: Literal["anthropic", "openai"] = "anthropic"  # whose model: Anthropic's API, or a ChatGPT account
    model: str | None = None  # none until the person picks one: Core then starts no gateway
    runtime_dir: Path = program_root(None) / "openclaw"  # Node, OpenClaw and the adapter: program files, not data
    reactions: bool = False  # #1255: a member's reactions to Klepa's messages are seen, once each was told so


@dataclass(frozen=True)
class ProcessingConfig:
    """Attachments read in a sandbox (spec 6.1 item 4, stage 2b): the programs that read them and their data. The
    programs are installed beside Core, not by it: Homebrew's."""

    whisper: Path
    whisper_model: Path | None  # without a model, voice messages are kept but not transcribed
    ffmpeg: Path
    ffprobe: Path  # reads an image's size before it is drawn, and whether a video has sound
    pdftotext: Path
    pdftoppm: Path  # draws a PDF's page for the model (stage 2c-2)
    textutil: Path = Path("/usr/bin/textutil")  # macOS's: Word, RTF, OpenDocument and HTML documents as text
    pdfseparate: Path = HOMEBREW_BIN / "pdfseparate"  # #126: poppler's, a PDF's pages copied out one by one
    pdfunite: Path = HOMEBREW_BIN / "pdfunite"  # and joined again, without drawing them
    pdfinfo: Path = HOMEBREW_BIN / "pdfinfo"  # #986: whether a PDF of a mail holds a program, before it is kept
    gone: tuple[str, ...] = ()  # keys of the OCR that is gone (#191, #480), which an older config may still have


@dataclass(frozen=True)
class RetentionConfig:
    voice_days: int = 30  # #392: a voice note's audio is removed after this many days; its transcript stays


@dataclass(frozen=True)
class Config:
    data_dir: Path
    documents_dir: Path
    token_file: Path
    api_root: str
    service_token_file: Path | None
    service_api_root: str
    timezone: str
    locale: Locale
    default_space: str
    shared_folder: str
    members: tuple[Member, ...]
    max_file_bytes: int
    batch_window_seconds: float
    album_quiet_seconds: float
    snapshot_at: time_of_day | None
    full_path_at: time_of_day | None  # stage 4c: the daily full path in the `test` space; None: off
    daily_line_at: time_of_day | None
    release_check_at: time_of_day | None  # the daily look for a newer release (installer design, section 6)
    poll_timeout_seconds: int
    private_keywords: tuple[str, ...]
    host: HostConfig | None = None
    processing: ProcessingConfig | None = None  # absent: attachments are kept, not read
    quiet_hours: tuple[time_of_day, time_of_day] = (time_of_day(23), time_of_day(8))  # stage 4a, the owner's
    archive_per_hour: int = 12  # #419: the archive's background turns an hour (its readings, groups and extractions)
    day_notes: tuple[str, ...] = ()  # #1031: whose days become a note of their own sentences, by person id
    day_notes_notice: bool = False  # each of them is told once, before the first night
    reminders_for_others: bool = True  # stage 4a: members may set reminders for each other (spec 6.3)
    # stage 4b part 3: whether a summary goes also when nothing is planned. False (the owner, 2026-12-14): only when its
    # writer finds something worth a message (#1209). A person's own choice, by a message to Klepa, wins over it
    week_summary_when_empty: bool = False
    # an own Telegram Bot API server (part b of #137, 2026-12-05): "local" allows it; Core's state says if it is used
    bot_api: str = "cloud"
    bot_api_port: int = 8081
    instance: str | None = None  # one of several Klepas on this Mac; None: the unnamed install (instance.py)
    source: Path | None = None  # the file it was read from: the owner's pick of a model is written back into it
    retention: RetentionConfig = RetentionConfig()
    service_in_family: bool = False  # one-bot mode: the service part lives in the family bot's System tab
    web_search_month: int = 1000  # #638: the searches the household has in any 31 days
    rounds_town: str | None = None  # #638: where the family lives, as a look around may name it in a question outside
    web_search: tuple[str, ...] = ()  # #63: the people the owner turned web search on for; nobody by default
    # those of them who have it now: nobody while there is no key. Read once, with the config, so that the gateway's
    # config, its proxy and the turns never disagree
    searchers: tuple[str, ...] = ()

    @property
    def gateway_egress(self) -> tuple[tuple[str, int], ...]:
        """The hosts the gateway may reach: the config's, and the search provider's while someone has web search."""
        allowed = self.host.egress_allow if self.host is not None else ()
        return (*allowed, BRAVE_API) if self.searchers and BRAVE_API not in allowed else allowed

    @property
    def brave_key_path(self) -> Path:
        return _brave_key(self.data_dir)

    @property
    def botapi_dir(self) -> Path:
        """The own Bot API server's working folder: the files it fetched for Core, until Core takes them."""
        return self.data_dir / "botapi"

    @property
    def keys_dir(self) -> Path:
        return _keys_dir(self.data_dir)

    @property
    def incoming_dir(self) -> Path:
        return self.data_dir / "incoming"

    @property
    def jobs_dir(self) -> Path:
        """Each processing job's own folder, the only place its sandbox may write."""
        return self.data_dir / "jobs"

    @property
    def module_keys_dir(self) -> Path:
        """What people linked to their modules, each one's secret in a file of its own (#635)."""
        return self.keys_dir / "modules"

    @property
    def modules_dir(self) -> Path:
        """What the owner installed (#635): each module's files, and what it keeps for each person."""
        return self.data_dir / "modules"

    @property
    def journal_path(self) -> Path:
        return self.data_dir / "inbound-journal" / "inbound.db"

    @property
    def core_db_path(self) -> Path:
        return self.data_dir / "core.db"

    @property
    def signing_key_path(self) -> Path:
        return self.keys_dir / "snapshot-signing.key"

    @property
    def channel_token_path(self) -> Path:
        """The family bot's real token as OpenClaw reads it in channel mode (v3): written by Core only while the
        plugin and the start gate stand, and deleted before every gateway start."""
        return self.keys_dir / "channel-bot.token"

    @property
    def channel_files_dir(self) -> Path:
        """Channel mode (v3 phase 1b-5): the files Core took from OpenClaw at dispatch, each under its update's id until
        the store keeps it. People's files: 0700."""
        return self.data_dir / "channel-files"

    @property
    def spool_dir(self) -> Path:
        """The messages Core did not take while it was down, one file each, written by
        the adapter and read by Core. People's words: data, 0700."""
        return self.data_dir / "spool"

    @property
    def host_dir(self) -> Path:
        """The gateway's config, state, workspace and logs: people's messages live there, so it is data."""
        return self.data_dir / "host"

    @property
    def adapter_key_path(self) -> Path:
        """The key that signs messages between the adapter plugin and Core (spec 4.5)."""
        return self.keys_dir / "adapter.key"

    def members_by_telegram_id(self) -> dict[int, Member]:
        return {m.telegram_id: m for m in self.members}


def _abs_path(value: object, key: str) -> Path:
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{key} must be a non-empty string")
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ConfigError(f"{key} must be an absolute path")
    return path


def _inside(path: Path, folder: Path) -> bool:
    """Whether `path` is `folder` or lies below it, ignoring case like the default macOS volume format."""
    parts = [part.casefold() for part in path.parts]
    prefix = [part.casefold() for part in folder.parts]
    return parts[: len(prefix)] == prefix


def _check_data_dir(data_dir: Path) -> None:
    """Keys and databases must never leave the machine through iCloud or a sync client (#9)."""
    resolved = data_dir.resolve()  # follows symlinks in the part of the path that exists
    if any(root.casefold() in str(resolved).casefold() for root in _FORBIDDEN_DATA_ROOTS):
        raise ConfigError("paths.data_dir must not be inside iCloud or CloudStorage")
    home = Path.home().resolve()
    for folder in _SYNCABLE_HOME_FOLDERS:
        if _inside(resolved, home / folder):
            raise ConfigError(f"paths.data_dir must not be inside ~/{folder}: iCloud may sync it")


def _members(items: object) -> tuple[Member, ...]:
    members: list[Member] = []
    for i, item in enumerate(items if isinstance(items, list) else []):
        try:
            member = Member(
                str(item["person_id"]), int(item["telegram_id"]), str(item["name"]), str(item.get("role", "member"))
            )
        except (KeyError, TypeError, ValueError):
            raise ConfigError(f"members[{i}] needs person_id, telegram_id and name") from None
        if not _PERSON_ID.match(member.person_id):
            raise ConfigError(f"members[{i}].person_id must match {_PERSON_ID.pattern}")
        if member.role not in ("owner", "member"):
            raise ConfigError(f"members[{i}].role must be 'owner' or 'member'")
        if not member.name.strip():
            raise ConfigError(f"members[{i}].name must not be empty")
        members.append(member)
    if not members:
        raise ConfigError("at least one member is required")
    if len({m.telegram_id for m in members}) != len(members) or len({m.person_id for m in members}) != len(members):
        raise ConfigError("members must have unique telegram_id and person_id")
    if sum(m.role == "owner" for m in members) != 1:
        raise ConfigError("exactly one member must have role 'owner'")
    for i, m in enumerate(members):
        if _is_test_folder(m.name):
            raise ConfigError(f"members[{i}].name would make the folder {TEST_FOLDER}, the self-check's own")
    return tuple(members)


TEST_FOLDER = "_test"  # the daily full path's space (stage 4c); no person's or shared folder may take it


def _is_test_folder(name: str) -> bool:
    from .names import sanitize_original_name

    return sanitize_original_name(name).casefold() == TEST_FOLDER


def _safe_api_root(url: str) -> bool:
    """https anywhere; plain http only to a loopback host, because the URL carries the bot token."""
    parts = urlsplit(url)
    if parts.scheme == "https":
        return bool(parts.hostname)
    return parts.scheme == "http" and parts.hostname in _LOOPBACK_HOSTS


def _port(value: object, key: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 65535:
        raise ConfigError(f"{key} must be a port number")
    return value


def _egress_entry(item: object, i: int) -> tuple[str, int]:
    """One exact 'name:port' entry: a host name, never an address and never a mask (spec 4.3)."""
    text = item.strip().lower() if isinstance(item, str) else ""
    name, _, port = text.rpartition(":")
    name = name.removesuffix(".")
    try:
        ipaddress.ip_address(name.strip("[]"))
    except ValueError:
        pass
    else:
        raise ConfigError(f"host.egress_allow[{i}] must name a host, not an address")
    if not _HOSTNAME.match(name) or not (port.isascii() and port.isdigit()) or not 1 <= int(port) <= 65535:
        raise ConfigError(f"host.egress_allow[{i}] must be an exact 'name:port', for example 'api.anthropic.com:443'")
    return name, int(port)


def _host(raw: object, data_dir: Path, name: str | None = None) -> HostConfig | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ConfigError("[host] must be a table")
    proxy_port = _port(raw.get("proxy_port", DEFAULT_EGRESS_PORT), "host.proxy_port")
    items = raw.get("egress_allow", [])
    if not isinstance(items, list):
        raise ConfigError("host.egress_allow must be a list")
    egress_allow = tuple(_egress_entry(item, i) for i, item in enumerate(items))
    gateway = raw.get("gateway", "launchd")
    if gateway == "external":
        raise ConfigError(
            'host.gateway = "external" is no longer supported: remove it, Core runs its own gateway (#442)'
        )
    if gateway != "launchd":
        raise ConfigError("host.gateway must be 'launchd'")
    gateway_port = _port(raw.get("gateway_port", DEFAULT_GATEWAY_PORT), "host.gateway_port")
    if gateway_port == proxy_port:
        raise ConfigError("host.gateway_port and host.proxy_port must differ")
    model = raw.get("model")
    if model is not None and (not isinstance(model, str) or not _MODEL.match(model)):
        raise ConfigError("host.model must be an Anthropic or a ChatGPT model: 'anthropic/<id>' or 'openai/<id>'")
    provider = raw.get("provider")
    if model is not None:
        implied = model.split("/", 1)[0]
        if provider not in (None, implied):
            raise ConfigError("host.provider and host.model name different providers")
        provider = implied
    if provider not in PROVIDERS:
        raise ConfigError("host.provider must be 'anthropic' or 'openai' (or set host.model)")
    if provider == "openai":
        missing = [f"{host}:{port}" for host, port in OPENAI_HOSTS if (host, port) not in egress_allow]
        if missing:
            raise ConfigError(f"a ChatGPT model needs host.egress_allow to hold {', '.join(missing)}")
    runtime_dir = (
        _abs_path(raw["runtime_dir"], "host.runtime_dir") if "runtime_dir" in raw else program_root(name) / "openclaw"
    )
    socket_path = _abs_path(raw["socket"], "host.socket") if "socket" in raw else data_dir / "run" / "adapter.sock"
    if len(str(socket_path).encode()) > _MAX_SOCKET_PATH_BYTES:
        raise ConfigError(f"the adapter socket path is longer than {_MAX_SOCKET_PATH_BYTES} bytes; set host.socket")
    parent = socket_path.parent
    if parent.is_dir() and stat.S_IMODE(parent.stat().st_mode) & 0o077:
        raise ConfigError("host.socket must be in a directory of its own, mode 0700")
    mode = raw.get("mode")
    if mode != "channel":  # #442: a missing mode is refused, not defaulted: it would change an old config's meaning
        raise ConfigError(
            CHANNEL_ONLY if mode in (None, "fake_api") else f"host.mode must be 'channel'; {CHANNEL_ONLY}"
        )
    if not isinstance(raw.get("channel_preview", False), bool):  # an old key: read, and not used
        raise ConfigError("host.channel_preview must be true or false")
    if not isinstance(raw.get("reactions", False), bool):
        raise ConfigError("host.reactions must be true or false")
    return HostConfig(
        proxy_port=proxy_port,
        egress_allow=egress_allow,
        socket_path=socket_path,
        gateway_port=gateway_port,
        provider=provider,
        model=model,
        runtime_dir=runtime_dir,
        reactions=raw.get("reactions", False),
    )


def _keys_dir(data_dir: Path) -> Path:
    return data_dir / "keys"


def _brave_key(data_dir: Path) -> Path:
    return _keys_dir(data_dir) / "brave.key"


def _web_search_month(raw: object) -> int:
    """[web_search] month = 1000 (#638): what the household may search in any 31 days."""
    month = raw.get("month", 1000) if isinstance(raw, dict) else 1000
    if isinstance(month, bool) or not isinstance(month, int) or month < 1:
        raise ConfigError("web_search.month must be a whole number of searches, at least 1")
    return month


def _rounds_town(raw: object) -> str | None:
    """[rounds] town = "..." (#638)."""
    if raw is None:
        return None
    town = raw.get("town") if isinstance(raw, dict) else 0
    if town is not None and not (isinstance(town, str) and 0 < len(town.strip()) <= 40 and town.isprintable()):
        raise ConfigError("rounds.town must be the name of a town, 40 characters at most")
    return None if town is None else town.strip()


def _web_search(raw: object, members: tuple[Member, ...]) -> tuple[str, ...]:
    """[web_search] people = ["<person_id>", ...] (#63)."""
    if raw is None:
        return ()
    people = raw.get("people", []) if isinstance(raw, dict) else None
    if not isinstance(people, list) or not all(isinstance(person, str) for person in people):
        raise ConfigError("web_search.people must be a list of members' person_id")
    unknown = sorted(set(people) - {member.person_id for member in members})
    if unknown or len(set(people)) != len(people):
        what = f": {unknown[0]!r}" if unknown else ""
        raise ConfigError(f"web_search.people must name members, each once{what}")
    return tuple(people)


def _stored(path: Path) -> bool:
    """Whether a key is there; what it says is not looked at."""
    try:
        return bool(path.read_bytes().strip())
    except OSError:
        return False


def brave_key_stored(cfg: Config) -> bool:
    return _stored(cfg.brave_key_path)


def _processing(raw: object) -> ProcessingConfig | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ConfigError("[processing] must be a table")

    def program(key: str, default: Path) -> Path:
        return _abs_path(raw[key], f"processing.{key}") if key in raw else default

    model = raw.get("whisper_model")
    poppler = program("pdftotext", HOMEBREW_BIN / "pdftotext").parent  # its other tools sit beside it
    return ProcessingConfig(
        whisper=program("whisper", HOMEBREW_BIN / "whisper-cli"),
        whisper_model=None if model is None else _abs_path(model, "processing.whisper_model"),
        ffmpeg=program("ffmpeg", HOMEBREW_BIN / "ffmpeg"),
        ffprobe=program("ffprobe", HOMEBREW_BIN / "ffprobe"),
        pdftotext=program("pdftotext", HOMEBREW_BIN / "pdftotext"),
        pdftoppm=program("pdftoppm", poppler / "pdftoppm"),
        textutil=program("textutil", Path("/usr/bin/textutil")),
        pdfseparate=program("pdfseparate", poppler / "pdfseparate"),
        pdfunite=program("pdfunite", poppler / "pdfunite"),
        pdfinfo=program("pdfinfo", poppler / "pdfinfo"),
        gone=tuple(key for key in _GONE_PROCESSING if key in raw),
    )


def log_gone(cfg: Config) -> None:
    """One line at Core's start. Not while the config is read: that comes before the log is set up."""
    if cfg.processing is not None and cfg.processing.gone:
        keys = ", ".join(cfg.processing.gone)
        log.info("the config's [processing] keys %s do nothing now and may be removed", keys)


def parse_time_of_day(text: str) -> time_of_day | None:
    """'HH:MM' in local time, or 'off' to disable a daily job."""
    if text == "off":
        return None
    try:
        hours, minutes = text.split(":")
        return time_of_day(int(hours), int(minutes))
    except ValueError:
        raise ValueError(f"expected HH:MM or 'off', got {text!r}") from None


def load_config(path: Path) -> Config:
    try:
        raw = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"cannot read config: {type(exc).__name__}") from None
    name: str | None = None
    if "instance" in raw:
        try:
            name = valid_instance(raw["instance"])
        except ValueError as exc:
            raise ConfigError(f"instance {exc}") from None
    paths = raw.get("paths", {})
    telegram = raw.get("telegram", {})
    spaces = raw.get("spaces", {})
    intake = raw.get("intake", {})

    data_dir = _abs_path(paths.get("data_dir"), "paths.data_dir")
    _check_data_dir(data_dir)
    api_root = str(telegram.get("api_root", "https://api.telegram.org")).rstrip("/")
    if not _safe_api_root(api_root):
        raise ConfigError("telegram.api_root must be https (or plain http to a loopback address, for tests)")
    token_file = _abs_path(telegram.get("token_file"), "telegram.token_file")
    service = raw.get("service_bot")
    service_token_file: Path | None = None
    service_api_root = api_root
    service_in_family = isinstance(service, dict) and service.get("in_family") is True
    if service_in_family and isinstance(service, dict):  # one-bot mode (2026-12-13): the family bot's System tab
        if service.get("token_file") is not None or service.get("api_root") is not None:
            raise ConfigError("service_bot.in_family takes no token_file or api_root: it is the family bot")
        service_token_file = token_file
    elif service is not None:
        service_token_file = _abs_path(service.get("token_file"), "service_bot.token_file")
        if service_token_file == token_file:
            raise ConfigError("service_bot.token_file must differ from telegram.token_file")
        service_api_root = str(service.get("api_root", api_root)).rstrip("/")
        if not _safe_api_root(service_api_root):
            raise ConfigError("service_bot.api_root must be https (or plain http to a loopback address, for tests)")
    timezone = raw.get("timezone")
    if not isinstance(timezone, str):
        raise ConfigError('timezone is required, for example "Europe/Berlin"')
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError(f"unknown timezone: {timezone}") from None
    code = raw.get("locale")
    if not isinstance(code, str):
        raise ConfigError(f"locale is required, one of: {', '.join(available_locales())}")
    try:
        locale = load_locale(code)
    except LocaleError as exc:
        raise ConfigError(f"locale: {exc}") from None
    default_space = str(spaces.get("default", "shared"))
    if default_space not in ("shared", "personal"):
        raise ConfigError("spaces.default must be 'shared' or 'personal'")

    album_quiet_seconds = float(intake.get("album_quiet_seconds", 60.0))
    if album_quiet_seconds < 0:
        raise ConfigError("intake.album_quiet_seconds must not be negative")

    reader = raw.get("reader", {})
    archive_per_hour = reader.get("archive_per_hour", 12)
    if isinstance(archive_per_hour, bool) or not isinstance(archive_per_hour, int) or archive_per_hour < 1:
        raise ConfigError("reader.archive_per_hour must be a whole number of turns, at least 1")

    voice_days = raw.get("retention", {}).get("voice_days", 30)
    if isinstance(voice_days, bool) or not isinstance(voice_days, int) or voice_days < 1:
        raise ConfigError("retention.voice_days must be a whole number of days, at least 1")

    schedule = raw.get("schedule", {})
    try:
        snapshot_at = parse_time_of_day(str(schedule.get("snapshot_at", "03:30")))
    except ValueError as exc:
        raise ConfigError(f"schedule.snapshot_at: {exc}") from None
    try:
        full_path_at = parse_time_of_day(str(schedule.get("full_path_at", "03:50")))
    except ValueError as exc:
        raise ConfigError(f"schedule.full_path_at: {exc}") from None
    try:
        daily_line_at = parse_time_of_day(str(schedule.get("daily_line_at", "09:00")))
    except ValueError as exc:
        raise ConfigError(f"schedule.daily_line_at: {exc}") from None
    try:
        release_check_at = parse_time_of_day(str(schedule.get("release_check_at", "10:30")))
    except ValueError as exc:
        raise ConfigError(f"schedule.release_check_at: {exc}") from None

    reminders = raw.get("reminders", {})
    try:
        begin, _, end = str(reminders.get("quiet_hours", "23:00-08:00")).partition("-")
        quiet = (parse_time_of_day(begin.strip()), parse_time_of_day(end.strip()))
        if quiet[0] is None or quiet[1] is None:
            raise ValueError("both ends are needed")
    except ValueError as exc:
        raise ConfigError(f"reminders.quiet_hours: {exc}") from None
    for_others = reminders.get("for_others", True)
    if not isinstance(for_others, bool):
        raise ConfigError("reminders.for_others must be true or false")
    week_when_empty = reminders.get("week_summary_when_empty", False)
    if not isinstance(week_when_empty, bool):
        raise ConfigError("reminders.week_summary_when_empty must be true or false")

    bot_api = str(telegram.get("bot_api", "cloud"))
    if bot_api not in ("cloud", "local"):
        raise ConfigError('telegram.bot_api must be "cloud" or "local"')
    bot_api_port = telegram.get("bot_api_port", 8081)
    if not isinstance(bot_api_port, int) or isinstance(bot_api_port, bool) or not 1024 <= bot_api_port <= 65535:
        raise ConfigError("telegram.bot_api_port must be a port number from 1024 to 65535")
    shared_folder = str(spaces.get("shared_folder", locale.shared_folder))
    if _is_test_folder(shared_folder):
        raise ConfigError(f"spaces.shared_folder must not be {TEST_FOLDER}, the self-check's own")
    host = _host(raw.get("host"), data_dir, name)
    if host is not None and bot_api != "local":
        # OpenClaw's apiRoot is the own server's address, fixed in its config (review of 1b-1, I3)
        raise ConfigError(
            "host.mode = 'channel' needs the family bot on the own Bot API server (telegram.bot_api = 'local')"
        )
    members = _members(raw.get("members"))
    day_notes = reader.get("day_notes", [])
    if not isinstance(day_notes, list) or not all(isinstance(person, str) for person in day_notes):
        raise ConfigError("reader.day_notes must be a list of the members' ids")
    for person in day_notes:
        if person not in {member.person_id for member in members}:
            raise ConfigError(f"reader.day_notes: nobody is called {person}")
    day_notes_notice = reader.get("day_notes_notice", False)
    if not isinstance(day_notes_notice, bool):
        raise ConfigError("reader.day_notes_notice must be true or false")
    web_search = _web_search(raw.get("web_search"), members)
    return Config(
        bot_api=bot_api,
        bot_api_port=bot_api_port,
        data_dir=data_dir,
        documents_dir=_abs_path(paths.get("documents_dir"), "paths.documents_dir"),
        token_file=token_file,
        api_root=api_root,
        service_token_file=service_token_file,
        service_api_root=service_api_root,
        service_in_family=service_in_family,
        timezone=timezone,
        locale=replace(locale, command=command(name), config_path=shlex.quote(str(path.resolve()))),
        default_space=default_space,
        shared_folder=shared_folder,
        members=members,
        max_file_bytes=int(intake.get("max_file_bytes", 20 * 1024 * 1024)),
        batch_window_seconds=float(intake.get("batch_window_seconds", 2.0)),
        album_quiet_seconds=album_quiet_seconds,
        archive_per_hour=archive_per_hour,
        day_notes=tuple(day_notes),
        day_notes_notice=day_notes_notice,
        retention=RetentionConfig(voice_days=voice_days),
        snapshot_at=snapshot_at,
        full_path_at=full_path_at,
        daily_line_at=daily_line_at,
        release_check_at=release_check_at,
        poll_timeout_seconds=int(intake.get("poll_timeout_seconds", 30)),
        private_keywords=tuple(str(k) for k in intake.get("private_keywords", private_keywords_of_all(locale))),
        host=host,
        processing=_processing(raw.get("processing")),
        instance=name,
        quiet_hours=(quiet[0], quiet[1]),
        reminders_for_others=for_others,
        week_summary_when_empty=week_when_empty,
        source=Path(path),
        rounds_town=_rounds_town(raw.get("rounds")),
        web_search=web_search,
        web_search_month=_web_search_month(raw.get("web_search")),
        searchers=web_search if web_search and _stored(_brave_key(data_dir)) else (),
    )


_TABLE = re.compile(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$")
_MODEL_LINE = re.compile(r"^\s*model\s*=")
_PEOPLE_LINE = re.compile(r"^\s*people\s*=")


def set_model(path: Path, model: str) -> None:
    """The owner's pick from the account's models, written as host.model; the rest of the file stays as it was. A
    model the config would refuse (another provider's, a malformed id) changes nothing: the file is replaced only by
    one that loads."""
    if not _MODEL.fullmatch(model):
        raise ConfigError("host.model must be an Anthropic or a ChatGPT model: 'anthropic/<id>' or 'openai/<id>'")
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    entry = f"model = {json.dumps(model)}\n"
    table, header, replaced = None, None, False
    for i, line in enumerate(lines):
        found = _TABLE.match(line)
        if found:
            table = found.group(1).strip()
            header = i if table == "host" else header
        elif table == "host" and _MODEL_LINE.match(line):
            lines[i], replaced = entry, True
            break
    if not replaced:
        if header is None:
            raise ConfigError("the config has no [host] section")
        lines.insert(header + 1, entry)
    _replace_config(path, "".join(lines))


def set_web_search(path: Path, people: Sequence[str]) -> None:
    """The people who may search the web (#63), written as web_search.people; the rest of the file stays as it was."""
    entry = f"people = {json.dumps(list(people))}\n"
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    header = next(
        (i for i, line in enumerate(lines) if (m := _TABLE.match(line)) and m[1].strip() == "web_search"), None
    )
    if header is None:
        end = "" if not lines or lines[-1].endswith("\n") else "\n"
        _replace_config(path, "".join(lines) + f"{end}\n[web_search]\n{entry}")
        return
    first, last = header + 1, header + 1  # with no people yet: right under the header
    for i in range(header + 1, len(lines)):
        if lines[i].lstrip().startswith("["):
            break
        if _PEOPLE_LINE.match(lines[i]):
            first, last = i, _value_end(lines, i)
            break
    _replace_config(path, "".join([*lines[:first], entry, *lines[last:]]))


def _value_end(lines: Sequence[str], start: int) -> int:
    """The line after a value that may take several: a list written by hand, one person a line."""
    for end in range(start + 1, len(lines) + 1):
        try:
            tomllib.loads("".join(lines[start:end]))
        except tomllib.TOMLDecodeError:
            continue
        return end
    raise ConfigError("cannot read config: web_search.people")


def _replace_config(path: Path, text: str) -> None:
    """Replace the config by one that loads; else it stays as it was."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        os.fchmod(fd, stat.S_IMODE(path.stat().st_mode))
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
        load_config(Path(tmp))
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _read_secret(path: Path, what: str) -> str:
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        raise ConfigError(f"{what} is missing") from None
    if mode & 0o077:
        raise ConfigError(f"{what} must be mode 0600")
    secret = path.read_text(encoding="utf-8").strip()
    if not secret:
        raise ConfigError(f"{what} is empty")
    return secret


def read_token(cfg: Config) -> str:
    """Read the family bot token from its 0600 file. Errors never include the token."""
    return _read_secret(cfg.token_file, "token file")


class SameBot(ConfigError):
    """The service bot was given the family bot's token."""


def read_service_token(cfg: Config) -> str:
    """Read the service bot token from its 0600 file. Errors never include the token."""
    if cfg.service_token_file is None:
        raise ConfigError("service_bot is not configured")
    if cfg.service_in_family:  # one-bot mode: the family bot's own token
        return read_token(cfg)
    token = _read_secret(cfg.service_token_file, "service bot token file")
    if bot_id(token) == bot_id(read_token(cfg)):
        # Two pollers on one bot would each take updates meant for the other: family files would go missing.
        raise SameBot("the service bot token belongs to the family bot; the service bot needs a bot of its own")
    return token


def bot_id(token: str) -> str:
    """The bot's numeric id, the part of a token before the colon; not a secret on its own."""
    return token.split(":", 1)[0]
