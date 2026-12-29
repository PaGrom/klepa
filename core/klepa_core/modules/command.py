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
from .builtin import BUILTINS
from .bundle import ID, Bundle, BundleRefused, pinned
from .card import Card, log_page
from .needs import NeedsRefused
from .process import ModuleFailed
from .store import ModuleStore


def run(cfg: Config, args: argparse.Namespace) -> int:
    if args.action in ("check", "install", "remove") and args.module in BUILTINS:
        raise ConfigError(
            f"{args.module} is a part of Klepa: `module on {args.module}` and `module off {args.module}`, with --person"
        )
    try:
        if args.action == "check":
            return _check(cfg, args.module)
        if args.action == "install":
            return _install(cfg, args.module)
    except (BundleRefused, NeedsRefused) as refused:
        raise ConfigError(f"this module cannot be installed: {refused}") from None
    with _store(cfg) as store:
        if args.action == "list":
            return _list(store)
        if args.module in BUILTINS:
            if store is None or _has(store, args.module) is None:
                raise ConfigError(f"start Klepa first: Core has not made its database ready for {args.module} yet")
        elif store is None or store.get(args.module) is None:
            raise ConfigError(f"no module {args.module!r} is installed: see `module list`")
    what = {"action": args.action, "module": args.module}
    if args.action != "remove":
        known = [member.person_id for member in cfg.members]
        if args.person not in known:
            raise ConfigError(f"no member {args.person!r} in the config; it has: {', '.join(known)}")
        what["person"] = args.person
    desk.leave_request(cfg.modules_dir, what)
    print("klepa: Core does it within seconds while it runs, and says so in your service chat")
    return 0


def _check(cfg: Config, word: str) -> int:
    """The cards the owner would get, with their details and the log of changes, from one start of each module with no
    network. Nothing is left behind."""
    bundles = [one.named(cfg.locale.code) for one in _plan(cfg, word)]
    provider = None if cfg.host is None else cfg.host.provider
    for number, bundle in enumerate(bundles):
        try:
            tools = pinned(bundle, asyncio.run(desk.list_tools(bundle)))
        except ModuleFailed:
            raise ConfigError(f"the module {bundle.id} did not start, or did not list its tools in time") from None
        own = desk.ships(bundle)
        source = _source(bundle) or bundle.id
        card = Card(cfg.locale, bundle, tools, source=source, own=own, provider=provider, others=bundles)
        print(("" if number == 0 else "\n---\n\n") + card.text() + "\n\n---\n\n" + card.details())
        pages = 1 if bundle.changes else 0
        page = 0
        while page < pages:
            text, page, pages = log_page(cfg.locale, bundle, page + 1, own=own, skipped=(), installed="")
            print("\n---\n\n" + text)
        if not card.fits():
            raise ConfigError("this card does not fit one message, so Core would refuse the module: make it shorter")
    return 0


def _install(cfg: Config, word: str) -> int:
    bundles = _plan(cfg, word)
    bundle, others = bundles[-1], ", ".join(one.id for one in bundles[:-1])
    what = {"action": "install", "modules": [one.id for one in bundles], "sources": [_source(one) for one in bundles]}
    desk.leave_request(cfg.modules_dir, what, bundles)
    print(f"klepa: {bundle.id} {bundle.version} waits for you: Core sends a card to your service chat while it runs.")
    if others:
        print(f"It needs these too, each with a card of its own: {others}.")
    print("Nothing is installed before you press Allow there.")
    return 0


def _list(store: ModuleStore | None) -> int:
    modules = [] if store is None else store.all()
    if not modules:
        print("klepa: no modules are installed")
    for entry in BUILTINS.values():
        if store is not None and (people := _has(store, entry.id)) is not None:
            print(f"{entry.id} ({entry.title}, part of Klepa): {', '.join(people) or 'nobody'}")
    for module in modules:
        assert store is not None
        print(f"{module.id} {module.version} ({module.title}): {', '.join(store.people(module.id)) or 'nobody'}")
    return 0


def _has(store: ModuleStore, entry_id: str) -> list[str] | None:
    """Who has an entry of Core's own; None in a database from before there were any."""
    try:
        return store.builtin_people(entry_id)
    except sqlite3.OperationalError:
        return None


def _plan(cfg: Config, word: str) -> list[Bundle]:
    """The module and what it needs: of those that come with Klepa, else from the folder of that name beside it."""
    folder = _find(word)
    with _store(cfg) as store:
        there = {} if store is None else {module.id: module for module in store.all()}
        return desk.whole_plan(folder, there, desk.forbidden_hosts(cfg))


def _source(bundle: Bundle) -> str:
    return "" if bundle.root.parent == desk.SHIPPED else desk.source_name(bundle.root)


def _find(word: str) -> Path:
    """A module shipped with Klepa by its name, else a folder; `./name` is always the folder."""
    if ID.fullmatch(word) and (desk.SHIPPED / word).is_dir():
        return desk.SHIPPED / word
    folder = Path(word).expanduser().resolve()
    if not folder.is_dir():
        raise ConfigError(f"no folder {word!r}, and no module of this name comes with Klepa")
    return folder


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
        store = ModuleStore(conn, cfg.modules_dir, cfg.module_keys_dir)
        try:
            store.all()
        except sqlite3.OperationalError:  # a database from before modules
            yield None
            return
        yield store
