"""What the setup run finds on this Mac: other Klepas, the tokens they use, the ports they take, the Mac's language
and time zone. It only reads; another install, and the old Klepa, are never changed."""

from __future__ import annotations

import contextlib
import hashlib
import json
import plistlib
import re
import socket
import subprocess
import tomllib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from ..config import DEFAULT_EGRESS_PORT, DEFAULT_GATEWAY_PORT, DEFAULT_HOST_API_PORT

LOCALES = ("en", "ru", "uk", "sr")
_CORE = re.compile(r"klepa(?:\.([a-z][a-z0-9-]{0,15}))?\.core")


@dataclass(frozen=True)
class Install:
    label: str
    instance: str | None
    config: Path | None


def installs(agents_dir: Path) -> list[Install]:
    """Every Klepa whose Core has a launchd agent here, with the config its agent runs."""
    found = []
    for path in agents_dir.glob("klepa*.core.plist"):
        match = _CORE.fullmatch(path.name.removesuffix(".plist"))
        if match is None:
            continue
        try:
            args = plistlib.loads(path.read_bytes()).get("ProgramArguments", [])
        except (OSError, plistlib.InvalidFileException, ValueError):
            args = []
        config = Path(args[args.index("--config") + 1]) if "--config" in args[:-1] else None
        found.append(Install(match.group(0), match.group(1), config))
    return found


def _raw(config: Path) -> dict[str, object]:
    try:
        loaded = tomllib.loads(config.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        return {}
    return loaded


def _table(raw: dict[str, object], name: str) -> dict[str, object]:
    table = raw.get(name)
    return table if isinstance(table, dict) else {}


def _hash(token: str) -> str:
    return hashlib.sha256(token.strip().encode()).hexdigest()


def token_hashes(configs: Iterable[Path], old_openclaw: Path | None) -> set[str]:
    """The SHA-256 of every bot token another install or the old Klepa uses: a new install must not take one."""
    hashes = set()
    files = []
    for config in configs:
        raw = _raw(config)
        for section in ("telegram", "service_bot"):
            file = _table(raw, section).get("token_file")
            if isinstance(file, str):
                files.append(Path(file))
    if old_openclaw is not None:
        with contextlib.suppress(OSError, ValueError):
            telegram = json.loads(old_openclaw.read_text()).get("channels", {}).get("telegram", {})
            if isinstance(telegram.get("botToken"), str):
                hashes.add(_hash(telegram["botToken"]))
            if isinstance(telegram.get("tokenFile"), str):
                files.append(Path(telegram["tokenFile"]))
    for file in files:
        with contextlib.suppress(OSError, UnicodeDecodeError):
            text = file.read_text()
            if text.strip():
                hashes.add(_hash(text))
    return hashes


def ports_in(configs: Iterable[Path]) -> set[int]:
    """The ports other installs' configs take (their defaults included)."""
    ports: set[int] = set()
    for config in configs:
        raw = _raw(config)
        bot_api = _table(raw, "telegram").get("bot_api_port", 8081)
        if isinstance(bot_api, int):
            ports.add(bot_api)
        if "host" in raw:
            host = _table(raw, "host")
            for key, default in (
                ("api_port", DEFAULT_HOST_API_PORT),
                ("proxy_port", DEFAULT_EGRESS_PORT),
                ("gateway_port", DEFAULT_GATEWAY_PORT),
            ):
                value = host.get(key, default)
                if isinstance(value, int):
                    ports.add(value)
    return ports


def _bound(port: int) -> bool:
    with contextlib.closing(socket.socket()) as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return True
    return False


def free_ports(start: int, taken: set[int], count: int, *, bound: Callable[[int], bool] = _bound) -> list[int]:
    """`count` ports from `start` up that no other install names and nothing listens on."""
    ports: list[int] = []
    port = start
    while len(ports) < count and port < 65535:
        if port not in taken and not bound(port):
            ports.append(port)
        port += 1
    return ports


def _apple_languages() -> str:
    result = subprocess.run(["defaults", "read", "-g", "AppleLanguages"], capture_output=True, text=True, check=False)
    return result.stdout


def mac_locale(*, read: Callable[[], str] = _apple_languages) -> str:
    """Klepa's own language from the Mac's first language, when Klepa has it; English otherwise."""
    first = re.search(r'"?([A-Za-z]{2})[-_"\s]', read() + " ")
    code = first.group(1).lower() if first else "en"
    return code if code in LOCALES else "en"


def mac_timezone(link: Path = Path("/etc/localtime")) -> str:
    try:
        target = str(link.readlink())
    except OSError:
        return "UTC"
    return target.split("zoneinfo/", 1)[1] if "zoneinfo/" in target else "UTC"
