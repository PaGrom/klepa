"""`klepa module` (#635), typed by the owner at the Mac. It reads, checks and leaves requests; only Core changes what is
installed (modules/desk.py)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import sqlite3
from collections.abc import Iterator
from pathlib import Path

from ..config import Config, ConfigError
from . import desk
from .bundle import ID, BundleRefused, pinned, read_bundle
from .process import ModuleFailed
from .store import ModuleStore


def run(cfg: Config, args: argparse.Namespace) -> int:
    try:
        if args.action == "check":
            return _check(cfg, args.module)
        if args.action == "install":
            return _install(cfg, args.module)
    except BundleRefused as refused:
        raise ConfigError(f"this module cannot be installed: {refused}") from None
    with _store(cfg) as store:
        if args.action == "list":
            return _list(store)
        if store is None or store.get(args.module) is None:
            raise ConfigError(f"no module {args.module!r} is installed: see `module list`")
    what = {"action": args.action, "module": args.module}
    if args.action != "remove":
        known = [member.person_id for member in cfg.members]
        if args.person not in known:
            raise ConfigError(f"no member {args.person!r} in the config; it has: {', '.join(known)}")
        what["person"] = args.person
    desk.leave_request(_root(cfg), what)
    print("klepa: Core does it within seconds while it runs, and says so in your service chat")
    return 0


def _check(cfg: Config, word: str) -> int:
    """The card the owner would get, from one start of the module with no network. Nothing is left behind."""
    folder, source = _find(word)
    bundle = read_bundle(folder, forbidden_hosts=desk.forbidden_hosts(cfg))
    try:
        tools = pinned(bundle, asyncio.run(desk.list_tools(bundle)))
    except ModuleFailed:
        raise ConfigError("the module did not start, or did not list its tools in time") from None
    text = desk.card_text(cfg.locale, bundle, tools, source=source, old=None)
    print(text)
    if not desk.fits(text):
        raise ConfigError("this card does not fit one message, so Core would refuse the module: make it shorter")
    return 0


def _install(cfg: Config, word: str) -> int:
    folder, source = _find(word)
    bundle = read_bundle(folder, forbidden_hosts=desk.forbidden_hosts(cfg))
    desk.leave_request(_root(cfg), {"action": "install", "modules": [bundle.id], "source": source}, [bundle])
    print(f"klepa: {bundle.id} {bundle.version} waits for you: Core sends a card to your service chat while it runs.")
    print("Nothing is installed before you press Allow there.")
    return 0


def _list(store: ModuleStore | None) -> int:
    modules = [] if store is None else store.all()
    if store is None or not modules:
        print("klepa: no modules are installed")
        return 0
    for module in modules:
        print(f"{module.id} {module.version} ({module.title}): {', '.join(store.people(module.id)) or 'nobody'}")
    return 0


def _find(word: str) -> tuple[Path, str]:
    """A module shipped with Klepa by its name, else a folder; `./name` is always the folder."""
    if ID.fullmatch(word) and (desk.SHIPPED / word).is_dir():
        return desk.SHIPPED / word, ""
    folder = Path(word).expanduser().resolve()
    if not folder.is_dir():
        raise ConfigError(f"no folder {word!r}, and no module of this name comes with Klepa")
    return folder, desk.source_name(folder)


def _root(cfg: Config) -> Path:
    return cfg.data_dir / "modules"


@contextlib.contextmanager
def _store(cfg: Config) -> Iterator[ModuleStore | None]:
    """What is installed, read only; None before Core ever ran with modules."""
    try:
        conn = sqlite3.connect(f"{cfg.core_db_path.as_uri()}?mode=ro", uri=True)
    except sqlite3.OperationalError:
        yield None
        return
    with contextlib.closing(conn):
        conn.row_factory = sqlite3.Row
        store = ModuleStore(conn, _root(cfg))
        try:
            store.all()
        except sqlite3.OperationalError:  # a database from before modules
            yield None
            return
        yield store
