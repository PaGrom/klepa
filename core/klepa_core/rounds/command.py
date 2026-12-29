"""`klepa rounds picture` (#638): what a round of this person would begin with now, for the owner at the Mac."""

from __future__ import annotations

import argparse
import sqlite3
from contextlib import closing
from pathlib import Path
from zoneinfo import ZoneInfo

from ..config import Config, ConfigError
from ..daynotes import DayNotes
from ..events import EventLog
from ..forgetting import Forgetting
from ..gatekeeper.outbox import Outbox
from ..host import reference
from ..host.messages import OwnMessages
from ..journal import InboundJournal
from ..week import Week
from .own import Own
from .picture import Picture, Pictures


class _Copied(InboundJournal):
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn


def _copy(path: Path) -> sqlite3.Connection:
    """The database as it is now, in memory: Core may run, and nothing done here can reach the file."""
    if not path.is_file():
        raise ConfigError("this install has no database yet: start Klepa first")
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as there:
            there.backup(conn)
    except sqlite3.OperationalError as exc:  # Core did not end cleanly, and only it may put that right
        conn.close()
        raise ConfigError(f"the database cannot be read now ({exc}): start Klepa and try again") from None
    return conn


def picture(cfg: Config, person: str) -> Picture:
    known = [member.person_id for member in cfg.members]
    if person not in known:
        raise ConfigError(f"no member {person!r} in the config; it has: {', '.join(known)}")
    if next(member.role for member in cfg.members if member.person_id == person) != "owner":
        raise ConfigError(
            "only the owner's own can be looked at: what others wrote and wish is not the owner's to read"
        )
    if cfg.host is None:
        raise ConfigError("this install has no [host]: there is nobody to look around")
    zone, members = ZoneInfo(cfg.timezone), {member.person_id: member for member in cfg.members}
    chats = {member.person_id: member.telegram_id for member in cfg.members}
    with closing(_copy(cfg.core_db_path)) as conn, closing(_copy(cfg.journal_path)) as journal:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'round'").fetchone() is None:
            raise ConfigError("Core has not brought its database to this version yet: start Klepa first")
        events, messages = EventLog(conn), OwnMessages(conn, _Copied(journal))
        host_dir = reference.layout_of(cfg).host_dir
        forgetting = Forgetting(conn, host_dir, known)
        days = DayNotes(conn, messages, host_dir, zone, chats, cfg.day_notes, forgetting, events)
        week = Week(conn, Outbox(conn, None, events), cfg.locale, members, zone, cfg.quiet_hours, False, events)
        own = Own(conn, messages, chats, {member.person_id: member.name for member in cfg.members})
        return Pictures(own, days, week, zone, town=cfg.rounds_town).make(person)


def run(cfg: Config, args: argparse.Namespace) -> int:
    made = picture(cfg, args.person)
    print(made.text)
    return 0
