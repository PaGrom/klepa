"""An own Telegram Bot API server for files up to 2 GB (part b of #137; design
2026-12-05-klepa-own-bot-api-server-design.md).

Telegram's open-source server in --local mode gives a bot files up to 2 GB and puts each on its own disk. It is an
optional add-on: the config allows it (`[telegram] bot_api = "local"`), and Core's own state (`host_setting`
`botapi_mode`) says whether the family bot is on it now. Core never writes the owner's config. The service bot always
stays on the cloud: it is the channel that says the own server is down.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from .config import Config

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
