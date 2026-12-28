"""How a module is installed (#635). `klepa module` only leaves a request below `modules/_requests/`; Core checks it,
shows the owner a card in the service chat with all the module asks for, and the owner's press installs exactly what the
card showed. The button carries a hash of that: of the files, and of the tools as the module listed them for the card.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import secrets
import stat
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from ..aio import sleep_or_stop
from ..config import BRAVE_API, OPENAI_HOSTS, Config
from ..db import owner_service_chat
from ..events import EventLog, utc_now_iso
from ..links.desk import Said
from ..processing.removal import remove as remove_folder
from ..recurrence import in_quiet_hours
from ..servicebot import (
    BUTTON_TTL_SECONDS,
    MODULE_ACTION,
    MODULE_DETAILS,
    MODULES_ACTION,
    OWN_ACTION,
    Rows,
    ServiceBot,
)
from ..signing import canonical_json
from ..upgrade_job import running as upgrade_running
from . import keeper
from .budget import TOKEN_BUDGET, accounts_room, module_lines, modules_part, person_cost
from .builtin import BUILTINS, LINKS, MAIL_KEEP, MODULES_CARD, NO_LINKS, builtin_lines
from .bundle import ID, Bundle, BundleRefused, copy_bundle, digest, pinned, read_bundle
from .card import OWN_MODULES, PROVIDERS, Before, Card, fits
from .hub import ModuleHub
from .needs import MAX_PLAN, NeedsRefused, needed_by, needs_of, plan
from .process import ModuleProcess
from .released import RELEASED
from .schema import plain
from .store import REQUESTS, Installed, ModuleStore, described

LOOK_SECONDS = 3.0
HALF_WRITTEN_SECONDS = 3600.0
SOURCE_CHARS = 100
SHIPPED = Path(__file__).parent / "shipped"
UPDATES_SECONDS = 600.0  # between two looks for an update of Klepa's own modules
UPDATE_OFFERED = "module_offer"  # alert_state: when the last one was offered, and with :<id>:<hash> each version
ADD = "+"  # before the id of one that is not installed, in a button of the list
DETAILS = "_details"  # beside the requests: what Details says of a card that was decided on (#1144)
_NAME = re.compile(r"[0-9a-f]{16}")
_SHOWN = "shown.json"
_REQUEST = "request.json"
_REQUEST_BYTES = 1024 * 1024

Lister = Callable[[Bundle], Awaitable[Sequence[Mapping[str, Any]]]]


class RequestRefused(ValueError):
    """What lies in the requests folder is no request of the command's."""


@dataclass(frozen=True)
class Request:
    name: str
    folder: Path
    action: str  # install, on, off or remove
    modules: tuple[str, ...]  # of an install: the whole plan, the one the owner asked for last
    sources: tuple[str, ...] = ()  # the name of the folder each came from; empty for a module shipped with Klepa
    person: str = ""
    offered: bool = False  # Core made it itself, for an update of Klepa's own module (#882)


def forbidden_hosts(cfg: Config) -> set[str]:
    """Hosts that are Klepa's own way to Telegram, to the model and to search: no module may ask for them."""
    allowed = cfg.host.egress_allow if cfg.host is not None else ()
    known = (("api.telegram.org", 443), ("api.anthropic.com", 443), BRAVE_API, *OPENAI_HOSTS, *allowed)
    return {host for host, _ in known} | {
        urlsplit(root).hostname or "" for root in (cfg.api_root, cfg.service_api_root)
    }


async def list_tools(bundle: Bundle) -> list[dict[str, Any]]:
    """The tools a bundle's server lists, from one start with no network and in a folder thrown away after it."""
    folder = Path(await asyncio.to_thread(tempfile.mkdtemp, prefix="klepa-module-"))
    try:
        (folder / "running").mkdir()
        process = ModuleProcess(
            bundle, folder / "data", python=Path(sys.executable), running=folder / "running", proxy=None
        )
        try:
            return await process.start()
        finally:
            await asyncio.shield(process.stop())
    finally:
        with contextlib.suppress(OSError):
            await asyncio.to_thread(remove_folder, folder)


def leave_request(root: Path, what: Mapping[str, Any], bundles: Iterable[Bundle] = ()) -> str:
    """A request for Core, whole or not at all: it is written under a name Core passes over, then renamed."""
    requests = root / REQUESTS
    for folder in (root, requests):
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    name = secrets.token_hex(8)
    half = requests / f".{name}"
    half.mkdir(mode=0o700)
    try:
        for bundle in bundles:
            copy_bundle(bundle, half / bundle.id)
        _write(half / _REQUEST, dict(what))
        os.rename(half, requests / name)
    except BaseException:
        with contextlib.suppress(OSError):
            remove_folder(half)
        raise
    return name


def source_name(folder: Path) -> str:
    """What the card says of where a module came from: the folder's name, never its path."""
    name = "".join(char if plain(char) else " " for char in folder.name)
    return name.strip()[:SOURCE_CHARS] or "?"


def ships(bundle: Bundle) -> bool:
    """It comes with Klepa: by its files, whatever it or the request says of it."""
    return _holds(SHIPPED / bundle.id, bundle)


def whole_plan(folder: Path, there: Mapping[str, Installed], forbidden: set[str]) -> list[Bundle]:
    """The module in `folder` and what it needs: of those that come with Klepa, else from the folder of that name
    beside it."""
    first = read_bundle(folder, forbidden_hosts=forbidden)

    def find(module_id: str) -> Bundle | None:
        for place in (SHIPPED / module_id, first.root.parent / module_id):
            if place.is_dir():
                try:
                    found = read_bundle(place, forbidden_hosts=forbidden)
                except BundleRefused as refused:
                    raise BundleRefused(f"{module_id}: {refused}") from None
                if found.id != module_id:
                    raise BundleRefused(f"the folder {module_id} holds another module, {found.id}")
                return found
        return None

    return plan(first, there, find)


class ModuleDesk:
    def __init__(
        self,
        cfg: Config,
        store: ModuleStore,
        bot: ServiceBot,
        events: EventLog,
        *,
        lister: Lister = list_tools,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.bot = bot
        self.events = events
        self.lister = lister
        self.clock = clock
        self.searchers: tuple[str, ...] = cfg.searchers
        self.names = {member.person_id: member.name for member in cfg.members}
        self.requests = store.root / REQUESTS
        # the hub stops what runs of a module, for one person or for all, before its files go
        self.on_drop: Callable[[str, str | None], Awaitable[None]] | None = None
        self._one = asyncio.Lock()  # requests and presses, one at a time: each counts the budget and then writes
        self._pressed_now: set[str] = set()
        self._by_word: str | None = None  # the owner, once their turn has the line for the card
        self._stuck: set[str] = set()  # what could not be deleted: said once, and passed over
        self._updates_at = float("-inf")
        self._no_update: set[str] = set()  # modules whose new version is unusable: not tried again by this Core

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.look()
            except Exception as exc:  # one request must not end the loop
                self.events.log("module_desk_failed", {"error": type(exc).__name__})
            await sleep_or_stop(stop, LOOK_SECONDS)

    async def look(self) -> None:
        async with self._one:
            for path in sorted(self.requests.iterdir()):
                if path.name not in self._stuck and path.name not in self._pressed_now:
                    await self._look_at(path)
            await self._offer_an_update()
            self._purge_details()

    async def pressed(self, action: str) -> tuple[str, Rows]:
        """The owner pressed a card's button; what to tell them, with which buttons. When Core is stopped in the middle
        the request stays, and the next start tells the owner so."""
        name, shown, choice = action.removeprefix(MODULE_ACTION).split(":")
        self._pressed_now.add(name)  # its button is spent already, which the desk would take for a press cut short
        try:
            async with self._one:
                try:
                    request = _read_request(self.requests / name)
                except (RequestRefused, OSError):  # Details may be asked for after it was decided
                    kept = self._kept_details(name) if choice == MODULE_DETAILS else []
                    return self._told(name, kept) if kept else self._say("module_gone"), []
                if choice == MODULE_DETAILS:  # it leaves the card as it is
                    texts = await self._details(request, shown)
                    return self._told(name, texts) if texts else self._say("module_changed"), []
                kept = await self._keep_for_later(request, shown)
                installed = False
                try:
                    text, installed = await self._answer(request, shown, choice)
                except Exception as exc:
                    self.events.log("module_install_failed", {"error": type(exc).__name__})
                    text = self._say("module_failed")
                await self._forget(request.folder)
                more = [[(self._say("module_more_button"), f"{MODULE_ACTION}{name}:{shown}:{MODULE_DETAILS}")]]
                return text, more if installed and kept else []
        finally:
            self._pressed_now.discard(name)

    # --- Details (#1144): of a card that waits from its request, of one that was decided on as they were then ---

    async def _details(self, request: Request, shown: str) -> list[str]:
        """Of each module that comes with the card; none when its files are not those the card showed."""
        try:
            bundles = await asyncio.to_thread(self._bundles, request)
            tools = _read_json(request.folder / _SHOWN)
        except (BundleRefused, RequestRefused, OSError):
            return []
        if not secrets.compare_digest(_hash(request, bundles, tools), shown):
            return []
        cards = await asyncio.to_thread(self._cards, request, bundles, tools, self._there())
        return [card.details() for card in cards]

    def _told(self, name: str, texts: Sequence[str]) -> str:
        """Says all but the last, which is the answer. The button stays, and each press is answered."""
        press = secrets.token_hex(8)
        for number, text in enumerate(texts[:-1]):
            self.bot.say(f"module_details:{name}:{number}:{press}", text)
        return texts[-1]

    async def _keep_for_later(self, request: Request, shown: str) -> list[str]:
        """Before anything changes: an update's details name the version it came from. No press fails for it."""
        try:
            texts = await self._details(request, shown)
            if texts:
                await asyncio.to_thread(self._keep_details, request.name, texts)
            return texts
        except Exception as exc:
            self.events.log("module_details_not_kept", {"error": type(exc).__name__})
            return []

    def _keep_details(self, name: str, texts: Sequence[str]) -> None:
        folder = self.store.root / DETAILS
        folder.mkdir(mode=0o700, exist_ok=True)
        _write(folder / name, texts)
        os.utime(folder / name, (self.clock(), self.clock()))

    def _purge_details(self) -> None:
        """They live as long as a button."""
        folder = self.store.root / DETAILS
        for old in list(folder.iterdir()) if folder.is_dir() else []:
            with contextlib.suppress(OSError):  # one that stays does not keep the others
                if self.clock() - old.stat().st_mtime > BUTTON_TTL_SECONDS:
                    old.unlink()

    def _kept_details(self, name: str) -> list[str]:
        try:
            texts = _read_json(self.store.root / DETAILS / name) if _NAME.fullmatch(name) else []
        except (RequestRefused, OSError):
            return []
        return [text for text in texts if isinstance(text, str)] if isinstance(texts, list) else []

    # --- what is installed, for the owner to read at any time (#1144) ---

    async def list_pressed(self, action: str) -> tuple[str, Rows]:
        """The button beside the status, or one of a module in the list."""
        module_id = action.removeprefix(MODULES_ACTION)
        try:
            if not module_id:
                return await self._list()
            if module_id.startswith(ADD):
                async with self._one:
                    return await self._add(module_id.removeprefix(ADD)), []
            return await asyncio.to_thread(self._installed_details, self._there().get(module_id)), []
        except Exception as exc:
            self.events.log("module_list_failed", {"error": type(exc).__name__})
            return self._say("module_failed"), []

    async def _list(self) -> tuple[str, Rows]:
        """Each module, what it does and for whom it is on, with a button for its details; the links among them, whose
        details are the card that turns them on and off. Then what comes with Klepa and is not installed."""
        modules = self.store.all()
        said, more = await asyncio.to_thread(
            lambda: ([self._does(one) for one in modules], self._not_installed({one.id for one in modules}))
        )
        actions = [(module.title, f"{MODULES_ACTION}{module.id}") for module in modules]
        parts = [
            ("\n".join([module.title, *mark]), does, self._on_for(self.store.people(module.id), module.id))
            for module, (mark, does) in zip(modules, said, strict=True)
        ]
        if self.bot.on_own is not None:
            title = self._say("module_links_button")
            parts.append((title, self._say("module_does_links"), self._on_for(self.store.builtin_people(LINKS.id))))
            actions.append((title, f"{OWN_ACTION}{LINKS.id}"))
        rows = [[(self._say("module_list_more_button", title=title), action)] for title, action in actions]
        rows += [
            [(self._say("module_list_add_button", title=bundle.title), f"{MODULES_ACTION}{ADD}{bundle.id}")]
            for bundle in more
        ]
        to_add = [(bundle.title, self._own_does(bundle.id, {rule.name for rule in bundle.tools})) for bundle in more]

        def text(whole: bool) -> str:
            blocks = [self._say("module_list" if parts else "module_list_none")]
            blocks += ["\n".join([title, *([does] if does and whole else []), on]) for title, does, on in parts]
            blocks += [self._say("module_list_can_add")] if to_add else []
            blocks += ["\n".join([title, *([does] if does and whole else [])]) for title, does in to_add]
            return "\n\n".join(blocks)

        return text(True) if fits(text(True)) else text(False), rows

    def _not_installed(self, there: Collection[str]) -> list[Bundle]:
        """What comes with Klepa, by the title the owner reads."""
        found = []
        for folder in sorted(SHIPPED.iterdir()):
            if folder.name not in there and (folder / "plugin.json").is_file():
                with contextlib.suppress(BundleRefused, OSError):  # one bad folder does not hide the list
                    found.append(read_bundle(folder, forbidden_hosts=()).named(self.cfg.locale.code))
        return found

    async def _add(self, module_id: str) -> str:
        """Sends the card that asks whether to install it, as `klepa module install` does; "" when it went out. An
        older one that waits goes grey: one card is the live one."""
        if not ID.fullmatch(module_id) or not (SHIPPED / module_id).is_dir():
            return self._say("module_unknown")
        there = self._there()
        if module_id in there:
            return await asyncio.to_thread(self._installed_details, there[module_id])
        bundles = await asyncio.to_thread(whole_plan, SHIPPED / module_id, there, forbidden_hosts(self.cfg))
        older = [one for one, own in await asyncio.to_thread(self._waiting, module_id) if own]
        what = {"action": "install", "modules": [one.id for one in bundles], "sources": [""] * len(bundles)}
        name = await asyncio.to_thread(leave_request, self.store.root, what, bundles)
        request = _read_request(self.requests / name)
        if (failed := await self._offer(request)) is not None:
            await self._forget(request.folder)
            return failed
        for one in older:
            await self._withdraw(one)
        return ""

    def _on_for(self, people: Collection[str], module_id: str = "") -> str:
        """Beside who has linked more than one account, how many: never which, as this is the owner's chat."""
        names, unit = [], "mailboxes" if module_id == "mail" else "accounts"
        for person_id, name in self.names.items():
            if person_id in people:
                linked = len(self.store.accounts(module_id, person_id)) if module_id else 0
                names.append(f"{name} ({self.cfg.locale.count(unit, linked)})" if linked > 1 else name)
        return self._say("module_list_on", people=", ".join(names)) if names else self._say("module_list_off")

    def _does(self, module: Installed) -> tuple[list[str], str]:
        """What must stand under its title, whatever the title says; then in one line what it does, which of a
        stranger's module only its author can say."""
        mark = [] if self._is_own(module) else [self._say("module_card_details_stranger")]
        try:
            bundle = read_bundle(module.bundle, forbidden_hosts=())
        except (BundleRefused, OSError):
            bundle = None
        if bundle is None or bundle.sha256 != module.sha256:
            return [*mark, self._say("module_lost", title=module.title)], ""
        if not mark:
            return [], self._own_does(module.id, module.tools)
        about = bundle.said(self.cfg.locale.code)
        return mark, self._say("module_card_author_says", text=about["does"]) if about else ""

    def _own_does(self, module_id: str, tools: Collection[str]) -> str:
        files = "_files" if module_id == "mail" and "file" in tools else ""
        return self._say(f"module_does_{module_id}{files}") if module_id in OWN_MODULES else ""

    @staticmethod
    def _is_own(module: Installed) -> bool:
        return module.sha256 in RELEASED.get(module.id, ())

    def _installed_details(self, module: Installed | None) -> str:
        if module is None:
            return self._say("module_unknown")
        try:
            bundle = read_bundle(module.bundle, forbidden_hosts=()).named(self.cfg.locale.code)
        except (BundleRefused, OSError):
            bundle = None
        if bundle is None or bundle.sha256 != module.sha256:
            return self._say("module_lost", title=module.title)
        return Card(self.cfg.locale, bundle, module.tools, source="", own=self._is_own(module), provider=None).details()

    # --- the card of what is a part of Klepa (#1112) ---

    def offer_by_word(self, hub: ModuleHub) -> None:
        """The owner's own turn may ask for a card. It changes nothing: that is their press alone."""
        self._by_word = self.bot.owner.person_id
        hub.of_owner = (self._by_word, MODULES_CARD)
        hub.builtins[f"{MODULES_CARD.id}_card"] = self._asked

    async def _asked(self, person_id: str, chat_id: int, row_id: int, attempt: str, args: dict[str, Any]) -> Said:
        which = str(args["which"])
        if which == "links" and self.bot.on_own is None:
            return Said("Klepa looks at no links in this home.")
        key = f"own_card:{which}:{row_id}"  # one card for a message, however often the model tries
        text, rows = self._own_card(LINKS.id) if which == "links" else await self._list()
        if not self.bot.queued(key) and not (self.bot.ask(key, text, rows) if rows else self.bot.say(key, text)):
            return Said("There is no service chat yet, so the card cannot be shown.")
        if which == "all":
            more = await asyncio.to_thread(self._not_installed, {one.id for one in self.store.all()})
            titles = ", ".join(one.title for one in more)
            adds = f"They can add there: {titles}." if more else "There is nothing more to add."
            return Said(f"The card with the modules is in their service chat now, with buttons. {adds}")
        return Said("The card is in their service chat now. Nothing has changed yet: they choose there with a button.")

    async def own_pressed(self, action: str) -> tuple[str, Rows]:
        """The button beside the status, or one of the card's: `own:<entry>`, `own:<entry>:<on or off>:<person>`."""
        entry_id, _, change = action.removeprefix(OWN_ACTION).partition(":")
        if entry_id not in BUILTINS:
            return self._say("module_unknown"), []
        if not change:
            return self._own_card(entry_id)
        does, _, person_id = change.partition(":")
        async with self._one:
            return self._own_changed(entry_id, does, person_id)

    def _own_card(self, entry_id: str) -> tuple[str, Rows]:
        """Who has it now, what it means, and a button for each person."""
        have = self.store.builtin_people(entry_id)
        people = [
            self._say(f"module_own_{'has' if one in have else 'has_not'}", person=name)
            for one, name in self.names.items()
        ]
        text = self._say(f"module_{entry_id}_card", people="\n".join(people))
        if (provider := None if self.cfg.host is None else self.cfg.host.provider) is not None:
            text += "\n" + self._say(f"module_{entry_id}_provider", provider=PROVIDERS.get(provider, provider))
        return text, [row for one in self.names for row in self._own_button(entry_id, one)]

    def _own_button(self, entry_id: str, person_id: str) -> Rows:
        """What a press changes of what this person has now."""
        does = "off" if person_id in self.store.builtin_people(entry_id) else "on"
        label = self._say(f"module_own_{does}_button", person=self.names[person_id])
        return [[(label, f"{OWN_ACTION}{entry_id}:{does}:{person_id}")]]

    # --- the updates of Klepa's own modules (#882) ---

    async def _offer_an_update(self) -> None:
        """An installed module that came with Klepa, whose files are others in the Klepa that runs now: its update card,
        as if the owner had asked for it. One a day, not at night, and once for each version. Not while an upgrade of
        Klepa runs: a rollback puts the database back, and the older Core would find the request."""
        if self.clock() < self._updates_at:
            return
        self._updates_at = self.clock() + UPDATES_SECONDS
        zone = ZoneInfo(self.cfg.timezone)
        now = datetime.fromtimestamp(self.clock(), zone)
        if in_quiet_hours(now, self.cfg.quiet_hours, zone) or upgrade_running(self.cfg):
            return
        last = self._offered_at(UPDATE_OFFERED)
        if last is not None and datetime.fromtimestamp(last, zone).date() == now.date():
            return
        if owner_service_chat(self.bot.conn, self.bot.cfg) is None:
            return
        there = self._there()
        for module in there.values():
            if module.sha256 not in RELEASED.get(module.id, ()) or module.id in self._no_update:
                continue
            waiting = await asyncio.to_thread(self._waiting, module.id)
            older = [one for one, own in waiting if own and not self._as_shipped(one)]
            if len(older) == len(waiting) and await self._offer_update(module, there):  # else one of them is to stay
                for request in older:
                    await self._withdraw(request)
                self._offered(UPDATE_OFFERED)
                return

    def _waiting(self, module_id: str) -> list[tuple[Request, bool]]:
        """The requests for this module that wait for the owner, and whether Klepa may take each back (#1138): not one
        that is pressed just now, that is for another module which needs this one, or from a folder the owner chose."""
        found = []
        for folder in {path.parent for path in self.requests.glob(f"*/{module_id}")}:
            with contextlib.suppress(RequestRefused, OSError):  # the next look puts it away
                request = _read_request(folder)
                own = request.modules[-1] == module_id and not any(request.sources)
                found.append((request, own and request.name not in self._pressed_now))
        return found

    @staticmethod
    def _as_shipped(request: Request) -> bool:
        """Whether it brings the very files that come with the Klepa that runs now."""
        module_id = request.modules[-1]
        try:
            return digest(request.folder / module_id) == digest(SHIPPED / module_id)
        except (BundleRefused, OSError):
            return False

    async def _withdraw_others(self, request: Request, bundle: Bundle) -> None:
        """What was just installed needs no other card. One of a newer version stays: it is offered once only."""
        for other, own in await asyncio.to_thread(self._waiting, bundle.id):
            newer = self._as_shipped(other) and not self._as_shipped(request)
            if own and other.name != request.name and not newer:
                await self._withdraw(other)

    async def _withdraw(self, request: Request) -> None:
        """Its buttons go grey, and a press that comes all the same finds nothing. Not when it was pressed meanwhile, or
        was typed just now and has no card yet: that one is answered. The request goes first: a stop after it leaves
        a card that does nothing, where one before it would look like a press cut short."""
        if request.name in self._pressed_now or self._card(request) != "waits":
            return
        await self._forget(request.folder)
        if request.name in self._stuck:  # it could not be deleted: the card stays as it is
            return
        key, chat_id = f"module_card:{request.name}:{request.modules[-1]}", owner_service_chat(self.bot.conn, self.cfg)
        self.bot.conn.execute(
            "UPDATE button_action SET used_at = ? WHERE outbound_key = ? AND used_at IS NULL", (utc_now_iso(), key)
        )
        if chat_id is not None:
            self.bot.outbox.retire_buttons(key, chat_id)
        self.events.log("module_card_withdrawn", {"module": request.modules[-1]})

    async def _offer_update(self, module: Installed, there: Mapping[str, Installed]) -> bool:
        try:
            if not await asyncio.to_thread((SHIPPED / module.id).is_dir):
                return False
            bundles = await asyncio.to_thread(whole_plan, SHIPPED / module.id, there, forbidden_hosts(self.cfg))
            new = bundles[-1]
            if new.sha256 == module.sha256 or self._offered_at(_version_mark(new)) is not None:
                return False
            what = {"action": "install", "modules": [one.id for one in bundles], "sources": [""] * len(bundles)}
            what["offered"] = "yes"
            name = await asyncio.to_thread(leave_request, self.store.root, what, bundles)
            request = _read_request(self.requests / name)
        except NeedsRefused:  # it may be met later, by the update of another
            return False
        except (BundleRefused, RequestRefused, OSError) as exc:
            self._no_update.add(module.id)
            self.events.log("module_update_failed", {"module": module.id, "error": type(exc).__name__})
            return False
        if await self._offer(request) is None:
            return True
        # the owner asked for nothing, so they are not told: the log says why
        self._no_update.add(module.id)
        self.events.log("module_update_failed", {"module": module.id})
        await self._forget(request.folder)
        return False

    def _offered_at(self, mark: str) -> float | None:
        row = self.bot.conn.execute("SELECT last_sent_at FROM alert_state WHERE class = ?", (mark,)).fetchone()
        return None if row is None else float(row["last_sent_at"])

    def _offered(self, mark: str) -> None:
        self.bot.conn.execute(
            "INSERT INTO alert_state(class, last_sent_at) VALUES (?, ?) "
            "ON CONFLICT(class) DO UPDATE SET last_sent_at = excluded.last_sent_at",
            (mark, self.clock()),
        )

    # --- one request ---

    async def _look_at(self, path: Path) -> None:
        if path.name.startswith("."):  # the command is writing it, or was stopped at it
            with contextlib.suppress(FileNotFoundError):
                if self.clock() - path.lstat().st_mtime > HALF_WRITTEN_SECONDS:
                    await self._forget(path)
            return
        try:
            request = _read_request(path)
        except (RequestRefused, OSError):
            self.events.log("module_request_refused")
            await self._forget(path)
            return
        if request.offered and self._card(request) == "none":
            await self._forget(path)  # Core was stopped before the card went out: it is offered anew, by the rules
            return
        if owner_service_chat(self.bot.conn, self.bot.cfg) is None:
            return  # nobody to ask or tell yet
        text: str | None
        if request.modules[0] in BUILTINS and request.action != "install":
            if not self.bot.queued(f"module_done:{request.name}"):  # else done and told: a press since then stands
                self._own_requested(request)
            await self._forget(path)
            return
        if request.action != "install":
            text = await self._change(request)
        else:
            card = self._card(request)
            if card == "waits":
                return
            if card == "expired":
                await self._forget(path)
                return
            text = self._say("module_gone") if card == "pressed" else await self._offer(request)
            if text is None:
                return
        self.bot.say(f"module_done:{request.name}", text)
        await self._forget(path)

    def _card(self, request: Request) -> str:
        """What became of its card: none, waits, expired, or pressed when Core stopped before it was done with it."""
        rows = self.bot.conn.execute(
            "SELECT used_at, expires_at FROM button_action WHERE action LIKE ?", (f"{MODULE_ACTION}{request.name}:%",)
        ).fetchall()
        if not rows:
            return "none"
        if any(row["expires_at"] <= self.clock() for row in rows):
            return "expired"
        return "pressed" if any(row["used_at"] is not None for row in rows) else "waits"

    async def _offer(self, request: Request) -> str | None:
        """Sends the card. None when the request now waits for the press; else what to tell the owner of it."""
        try:
            bundles = await asyncio.to_thread(self._bundles, request)
            shown = {one.id: pinned(one, await self.lister(one)) for one in bundles}
        except Exception as exc:  # whatever a module did: its own words are never in what Core says
            self.events.log("module_unusable", {"error": type(exc).__name__})
            return self._say("module_unusable")
        bundle = bundles[-1]
        if not self._still(bundles):
            return self._say("module_needs_changed", title=bundle.title)
        before = self.store.get(bundle.id)
        if (
            len(bundles) == 1
            and before is not None
            and before.tools == shown[bundle.id]
            and await asyncio.to_thread(_holds, before.bundle, bundle)
        ):
            self.store.asked_for(bundle.id)
            await self._drop(bundle.id, None)  # the hub may have refused it since
            return self._say("module_same", title=bundle.title, version=bundle.version)
        cards = await asyncio.to_thread(self._cards, request, bundles, shown, self._there())
        choices, over = self._choices([described(one, shown[one.id]) for one in bundles], before)
        texts = [card.text() for card in cards]
        if over:
            texts[-1] += "\n\n" + self._say("module_card_over", limit=TOKEN_BUDGET) + "\n" + self._over_lines(over)
        for card, text in zip(cards, texts, strict=True):
            if not (fits(text) and card.fits()):
                return self._say("module_too_long", title=card.bundle.title)
        _write(request.folder / _SHOWN, shown)
        asked = _hash(request, bundles, shown)
        for one, text in zip(bundles[:-1], texts, strict=False):
            # with the hash: were Core stopped before the last card, and the tools others by then, this is said again
            self.bot.say(f"module_card:{request.name}:{one.id}:{asked[:16]}", text)
        action = f"{MODULE_ACTION}{request.name}:{asked}"
        buttons = [(self._say(f"module_{choice}_button"), f"{action}:{choice}") for choice in choices]
        self.bot.ask(
            f"module_card:{request.name}:{bundle.id}", texts[-1], [row for row in (buttons[:-2], buttons[-2:]) if row]
        )
        if cards[-1].own:  # whoever asked for this card, the owner has seen this version: a No to it stays
            self._offered(_version_mark(bundle))
        self.events.log("module_card_sent", {"modules": list(request.modules)})
        return None

    def _cards(
        self, request: Request, bundles: Sequence[Bundle], shown: Mapping[str, Any], there: Mapping[str, Installed]
    ) -> list[Card]:
        """In a thread, as it reads files: so the database was asked before (`there`)."""
        provider = None if self.cfg.host is None else self.cfg.host.provider
        cards = []
        for one, source in zip(bundles, request.sources, strict=True):
            before = there.get(one.id)
            cards.append(
                Card(
                    self.cfg.locale,
                    one,
                    shown[one.id],
                    source=source or one.id,
                    own=ships(one),
                    provider=provider,
                    old=None if before is None else before.version,
                    before=None if before is None else self._before(before),
                    others=bundles,
                )
            )
        return cards

    def _before(self, module: Installed) -> Before | None:
        """None when its files are not those the owner allowed, or are of an interface this Core does not read."""
        try:
            bundle = read_bundle(module.bundle, forbidden_hosts=())
        except (BundleRefused, OSError):
            return None
        return Before(bundle, module_lines(module)) if bundle.sha256 == module.sha256 else None

    def _still(self, bundles: Sequence[Bundle]) -> bool:
        """These are the whole plan for the last of them, with what is installed now."""
        try:
            return plan(bundles[-1], self._there(), {one.id: one for one in bundles}.get) == list(bundles)
        except NeedsRefused:
            return False

    def _there(self) -> dict[str, Installed]:
        return {module.id: module for module in self.store.all()}

    def _needed(self, new: Sequence[Installed]) -> list[Installed]:
        """What the last of `new` needs and is there already: who gets the one gets the others too."""
        there = self._there()
        after = {**there, **{one.id: one for one in new}}
        return [there[one] for one in needs_of(new[-1].id, after) if one not in {module.id for module in new}]

    def _choices(self, new: Sequence[Installed], before: Installed | None) -> tuple[list[str], dict[str, int]]:
        """The buttons that put nobody over the budget, and who would be over it."""
        all_of_it = [*new, *self._needed(new)]
        if before is not None:
            over = self._over(all_of_it, self.store.people(before.id))
            return ["no", MODULE_DETAILS] if over else ["update", "no", MODULE_DETAILS], over
        over = self._over(all_of_it, list(self.names))
        choices = [] if self.bot.owner.person_id in over else ["me"]
        if not over:
            choices.append("all")
        return [*choices, "no", MODULE_DETAILS], over

    async def _answer(self, request: Request, shown: str, choice: str) -> tuple[str, bool]:
        """What to say, and whether anything was installed."""
        if choice == "no":
            said = "module_declined" if self.store.get(request.modules[-1]) is None else "module_kept"
            return self._say(said), False
        try:
            bundles = await asyncio.to_thread(self._bundles, request)
            tools = _read_json(request.folder / _SHOWN)
        except (BundleRefused, RequestRefused):
            return self._say("module_changed"), False
        if not secrets.compare_digest(_hash(request, bundles, tools), shown):
            return self._say("module_changed"), False
        bundle = bundles[-1]
        if not self._still(bundles):
            return self._say("module_needs_changed", title=bundle.title), False
        before = self.store.get(bundle.id)
        if choice == "update" and before is None:
            return self._say("module_gone"), False
        people = {"all": list(self.names), "me": [self.bot.owner.person_id]}.get(choice, [])
        new = [(one, tools[one.id]) for one in bundles]
        everyone = sorted({*people, *self.store.people(bundle.id)})
        modules = [described(one, its) for one, its in new]
        needed = self._needed(modules)
        if over := self._over([*modules, *needed], everyone):
            return self._say("module_full", title=bundle.title) + "\n" + self._over_lines(over), False
        cards = await asyncio.to_thread(self._cards, request, bundles, tools, self._there())
        await asyncio.to_thread(self.store.stage, bundles)
        needs_before = needs_of(bundle.id, self._there())
        for one in bundles:
            await self._drop(one.id, None)
        self.store.install(new, everyone, needed=[module.id for module in needed])
        for one in bundles:
            self.events.log("module_installed", {"module": one.id, "version": one.version, "people": everyone})
        await self._withdraw_others(request, bundle)
        if choice == "update":
            text = "\n".join([self._say("module_updated", title=bundle.title), *cards[-1].now()])
        else:
            text = self._installed(bundle, choice, everyone, await asyncio.to_thread(ships, bundle))
        return text + self._too([*modules[:-1], *needed]) + self._unneeded(needs_before), True

    async def _change(self, request: Request) -> str:
        """`on`, `off` and `remove` ask nothing: the owner typed them at the Mac. Each may run twice, after a crash."""
        try:
            return await self._changed(request)
        except Exception as exc:
            self.events.log("module_change_failed", {"error": type(exc).__name__})
            return self._say("module_failed")

    async def _changed(self, request: Request) -> str:
        (module_id,) = request.modules
        module = self.store.get(module_id)
        if module is None or (request.action != "remove" and request.person not in self.names):
            return self._say("module_unknown")
        there = self._there()
        needing = needed_by(module_id, there.values())
        if request.action == "off":
            needing = [one for one in needing if request.person in self.store.people(one)]
        if request.action != "on" and needing:
            return self._say("module_needed", title=module.title, modules=_named(there[one] for one in needing))
        needs = needs_of(module_id, there)
        if request.action == "remove":
            for person_id in self.store.people(module_id):  # first, so that no call starts it again
                self.store.turn_off(module_id, person_id)
            await self._drop(module_id, None)
            await asyncio.to_thread(remove_folder, self.store.root / module_id)  # it may be large
            self.store.remove(module_id)
            self.events.log("module_removed", {"module": module_id})
            return self._say("module_removed", title=module.title) + self._unneeded(needs)
        if request.action == "on" and (over := self._over([module, *(there[one] for one in needs)], [request.person])):
            return self._say("module_full", title=module.title) + "\n" + self._over_lines(over)
        if request.action == "on":
            self.store.turn_on(module_id, request.person, needed=needs)
        else:
            self.store.turn_off(module_id, request.person)
            await self._drop(module_id, request.person)
        self.events.log(f"module_turned_{request.action}", {"module": module_id, "person": request.person})
        text = self._say(f"module_{request.action}", title=module.title, person=self.names[request.person])
        return text + (self._too([there[one] for one in needs]) if request.action == "on" else "")

    def _own_requested(self, request: Request) -> None:
        """By the command. Who typed it saw no card, so what it means comes with the answer."""
        key, entry_id = f"module_done:{request.name}", request.modules[0]
        told, rows = self._own_changed(entry_id, request.action, request.person)
        if rows:
            try:
                card, rows = self._own_card(entry_id)
                told = f"{told}\n\n{card}"
            except Exception as exc:
                self.events.log("module_card_failed", {"error": type(exc).__name__})  # what is told is true without it
        if rows and self.bot.on_own is not None:
            self.bot.ask(key, told, rows)
        else:  # nothing would take a press
            self.bot.say(key, told)

    def _own_changed(self, entry_id: str, does: str, person_id: str) -> tuple[str, Rows]:
        """An entry of Core's own (builtin.py), by a press or by the command: there is nothing of it to stop or to
        remove. What to tell the owner, with the button that changes it back."""
        if does not in ("on", "off") or person_id not in self.names:
            return self._say("module_unknown"), []
        try:
            text = self._own_change(entry_id, does, person_id)
        except Exception as exc:
            self.events.log("module_change_failed", {"error": type(exc).__name__})
            text = self._say("module_failed")
        return text, self._own_button(entry_id, person_id)

    def _own_change(self, entry_id: str, does: str, person_id: str) -> str:
        if does == "off":
            self.store.take_builtin(entry_id, person_id)
        elif over := self._over([], [person_id], entry_id):
            return self._say("module_full", title=self._say(f"module_{entry_id}_title")) + "\n" + self._over_lines(over)
        else:
            self.store.give_builtin(entry_id, person_id)
        self.events.log(f"module_turned_{does}", {"module": entry_id, "person": person_id})
        return self._say(f"module_{entry_id}_{does}", person=self.names[person_id])

    # --- its parts ---

    def _installed(self, bundle: Bundle, choice: str, people: Sequence[str], own: bool) -> str:
        """It is on, and what to do now. Only a module of Klepa's own may word that."""
        text = self._say(f"module_installed_{choice}", title=bundle.title, people=self._people(people))
        following = bundle.said(self.cfg.locale.code).get("next") if own else None
        if following is None and bundle.connect is not None:
            following = self._say("module_next_account", title=bundle.title)
        return text if following is None else text + "\n" + self._say(f"module_next_{choice}", next=following)

    def _too(self, modules: Sequence[Installed]) -> str:
        return "\n" + self._say("module_too", modules=_named(modules)) if modules else ""

    def _unneeded(self, needs: Iterable[str]) -> str:
        """Of what a module needed before: what only came for others, and none needs now. It is named, not removed."""
        there = self._there()
        left = [there[one] for one in needs if one in there and not there[one].by_itself]
        left = [module for module in left if not needed_by(module.id, there.values())]
        return "\n" + self._say("module_unneeded", modules=_named(left)) if left else ""

    def _bundles(self, request: Request) -> list[Bundle]:
        own = forbidden_hosts(self.cfg)
        code = self.cfg.locale.code
        found = [read_bundle(request.folder / one, forbidden_hosts=own).named(code) for one in request.modules]
        if tuple(bundle.id for bundle in found) != request.modules:
            raise BundleRefused("the folder is of another module")
        return found

    def _over(self, new: Sequence[Installed], people: Iterable[str], entry_id: str | None = None) -> dict[str, int]:
        """Who would pass the budget with `new`, or with an entry of Core's own, and by how many tokens."""
        over = {}
        for person_id in people:
            modules = {module.id: module for module in (*self.store.of(person_id), *new)}
            entries = {*self.store.builtins_of(person_id), *([] if entry_id is None else [entry_id])}
            own = [line for one in sorted(entries) for line in builtin_lines(BUILTINS[one])]
            if person_id == self._by_word:
                own += builtin_lines(MODULES_CARD)
            if keeper.KEEPS and MAIL_KEEP.id in modules:
                own += builtin_lines(MAIL_KEEP)
            part = modules_part([modules[one] for one in sorted(modules)], own=own)
            part += accounts_room(modules.values())
            told = self._by_word not in (None, person_id) and self.bot.on_own is not None
            if told and LINKS.id not in entries:
                part += NO_LINKS
            more = person_cost(search=person_id in self.searchers, modules=part) - TOKEN_BUDGET
            if more > 0:
                over[person_id] = more
        return over

    def _over_lines(self, over: Mapping[str, int]) -> str:
        return "\n".join(
            self._say("module_over_line", person=self.names[person_id], over=more) for person_id, more in over.items()
        )

    def _people(self, people: Iterable[str]) -> str:
        return ", ".join(self.names.get(person_id, person_id) for person_id in people)

    def _say(self, key: str, **fields: Any) -> str:
        return self.cfg.locale.service_text(key, **fields)

    async def _drop(self, module_id: str, person_id: str | None) -> None:
        if self.on_drop is not None:
            await self.on_drop(module_id, person_id)

    async def _forget(self, path: Path) -> None:
        try:
            await asyncio.to_thread(_delete, path)
        except OSError as exc:
            self._stuck.add(path.name)
            self.events.log("module_request_stuck", {"error": type(exc).__name__})


def _version_mark(bundle: Bundle) -> str:
    return f"{UPDATE_OFFERED}:{bundle.id}:{bundle.sha256}"


def _named(modules: Iterable[Installed]) -> str:
    """Each by its title and by the name the commands take."""
    return ", ".join(f"{module.title} ({module.id})" for module in modules)


def _holds(folder: Path, bundle: Bundle) -> bool:
    """These very files are in `folder`; after a restore they are not."""
    try:
        return digest(folder) == bundle.sha256
    except BundleRefused:
        return False


def _hash(request: Request, bundles: Sequence[Bundle], tools: Any) -> str:
    """Of all the card showed: which files, from where, and the tools as the module listed them then."""
    files = sorted((bundle.id, bundle.sha256) for bundle in bundles)
    return hashlib.sha256(canonical_json([list(request.sources), files, tools])).hexdigest()


def _read_request(folder: Path) -> Request:
    if not _NAME.fullmatch(folder.name) or not stat.S_ISDIR(folder.lstat().st_mode):
        raise RequestRefused("no request")
    what = _read_json(folder / _REQUEST)
    if not isinstance(what, dict) or not all(isinstance(value, (str, list)) for value in what.values()):
        raise RequestRefused("no request")
    action = what.pop("action", None)
    sources, person = what.pop("sources", []), what.pop("person", "")
    offered = what.pop("offered", "")
    modules = what.pop("modules", None) if action == "install" else [what.pop("module", None)]
    if (
        what
        or action not in ("install", "on", "off", "remove")
        or not isinstance(modules, list)
        or not 1 <= len(modules) <= MAX_PLAN
        or not all(isinstance(one, str) and ID.fullmatch(one) for one in modules)
        or len(set(modules)) != len(modules)
        or not isinstance(sources, list)
        or len(sources) != (len(modules) if action == "install" else 0)
        or not all(isinstance(one, str) and len(one) <= SOURCE_CHARS and plain(one) for one in sources)
        or not isinstance(person, str)
        or offered not in ("", "yes")
    ):
        raise RequestRefused("no request")
    return Request(folder.name, folder, action, tuple(modules), tuple(sources), person, offered == "yes")


def _read_json(path: Path) -> Any:
    """Of a plain file only, and never through a link."""
    try:
        with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise RequestRefused("no plain file")
            return json.loads(file.read(_REQUEST_BYTES + 1))
    except (OSError, ValueError, RecursionError) as error:
        raise RequestRefused("no request") from error


def _write(path: Path, content: Any) -> None:
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600), "wb") as file:
        file.write(canonical_json(content))


def _delete(path: Path) -> None:
    if path.is_symlink() or not path.is_dir():
        path.unlink(missing_ok=True)
    else:
        remove_folder(path)
