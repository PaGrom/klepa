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
from typing import Any, Protocol
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from ..aio import sleep_or_stop
from ..config import BRAVE_API, OPENAI_HOSTS, Config
from ..db import owner_service_chat
from ..events import EventLog, utc_now_iso
from ..gatekeeper.outbox import GONE
from ..links.desk import Said
from ..processing.removal import remove as remove_folder
from ..recurrence import in_quiet_hours
from ..servicebot import (
    BUTTON_TTL_SECONDS,
    MODULE_ACTION,
    MODULE_DETAILS,
    MODULE_PAGE,
    MODULES_ACTION,
    OWN_ACTION,
    SEARCH_ACTION,
    Rows,
    ServiceBot,
)
from ..signing import canonical_json
from ..upgrade_job import running as upgrade_running
from .budget import TOKEN_BUDGET, accounts_room, module_lines, modules_part, person_cost
from .builtin import BUILTINS, LINKS, MODULES_CARD, NEWS, NO_LINKS, builtin_lines
from .bundle import ID, Bundle, BundleRefused, copy_bundle, digest, pinned, read_bundle
from .card import PROVIDERS, Before, Card, fits, log_page, own_does
from .hub import ModuleHub
from .needs import MAX_PLAN, NeedsRefused, needed_by, needs_of, plan
from .news import newer
from .process import ModuleProcess
from .released import RELEASED
from .schema import plain
from .store import LATER, REQUESTS, Installed, ModuleStore, described

LOOK_SECONDS = 3.0
HALF_WRITTEN_SECONDS = 3600.0
SOURCE_CHARS = 100
SHIPPED = Path(__file__).parent / "shipped"
UPDATES_SECONDS = 600.0  # between two looks for an update of Klepa's own modules
UPDATE_OFFERED = "module_offer"  # alert_state: when the last one was offered, and with :<id>:<hash> each version
ADD = "+"  # before the id of one that is not installed, in a button of the list
LOG = "log:"  # before the id of one whose log is wanted, in a message of its own
BRING = "update:"  # before the id of one whose newer version was passed over: its card comes again
DETAILS = "_details"  # beside the requests: what Details says of a card that was decided on (#1144)
_NAME = re.compile(r"[0-9a-f]{16}")
_SHOWN = "shown.json"
_REQUEST = "request.json"
_CHOICE = "choice.json"  # what was pressed on an update's card, before anything is done of it
_RESULT = "module_result:"  # what that card says afterwards, by its request
IN_PLACE = ("update", "skip")  # their answer is the card itself
_REQUEST_BYTES = 1024 * 1024


class Entry(Protocol):
    """An entry of Core's own that stands otherwise than given or not: another person may only be asked (#638)."""

    def line(self, person: str) -> str: ...  # how it stands with them, on the card

    def button(self, person: str) -> tuple[str, str]: ...  # what a press does next: its label, `on` or `off`

    def is_on(self, person: str) -> bool: ...

    def is_asked(self, person: str) -> bool: ...  # offered, and not answered yet

    def turned(self, does: str, person: str) -> str: ...  # done; what the owner is told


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
    offered: bool = False  # Core made it itself: an update of Klepa's own module (#882), or one that was passed over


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
        self.searchers: Collection[str] = cfg.searchers  # who will have web search too, once Core started again
        self.names = {member.person_id: member.name for member in cfg.members}
        self.requests = store.root / REQUESTS
        # the hub stops what runs of a module, for one person or for all, before its files go
        self.on_drop: Callable[[str, str | None], Awaitable[None]] | None = None
        self._one = asyncio.Lock()  # requests and presses, one at a time: each counts the budget and then writes
        self._pressed_now: set[str] = set()
        self.entries: dict[str, Entry] = {}  # by id: those that tell themselves how they stand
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
            self._tell_where_the_card_is_gone()

    async def pressed(self, action: str) -> tuple[str, Rows]:
        """The owner pressed a card's button; what to tell them, with which buttons; nothing when the card itself says
        it now. When Core is stopped in the middle the request stays, and the next start tells the owner so."""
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
                    if not texts:
                        return self._say("module_changed"), []
                    return self._told(name, texts), await self._log_button(self.store.get(request.modules[-1]))
                if choice in IN_PLACE:
                    await self._decided(request, shown, choice)
                    return "", []
                kept = await self._keep_for_later(request, shown)
                installed = False
                try:
                    text, installed = await self._answer(request, shown, choice)
                except Exception as exc:
                    self.events.log("module_install_failed", {"error": type(exc).__name__})
                    text = self._say("module_failed")
                await self._put_away(request)
                more = [[(self._say("module_more_button"), f"{MODULE_ACTION}{name}:{shown}:{MODULE_DETAILS}")]]
                return text, more if installed and kept else []
        finally:
            self._pressed_now.discard(name)

    # --- the card of an update becomes its result (#1226) ---

    async def _decided(self, request: Request, shown: str, choice: str) -> None:
        installed = self.store.get(request.modules[-1])
        old = "" if installed is None else installed.version
        _write(request.folder / _CHOICE, {"choice": choice, "shown": shown, "old": old})
        try:
            text = await self._outcome(request, shown, choice)
        except Exception as exc:
            self.events.log("module_install_failed", {"error": type(exc).__name__})
            text = await self._not_updated(request, self._say("module_failed"))
        await self._end(request, text)

    async def _outcome(self, request: Request, shown: str, choice: str) -> str:
        if choice == "update":
            text, done = await self._answer(request, shown, choice)
            return text if done else await self._not_updated(request, text)
        module = self.store.get(request.modules[-1])
        try:
            bundle = (await asyncio.to_thread(self._bundles, request))[-1]
        except BundleRefused:
            return await self._not_updated(request, self._say("module_changed"))
        if module is None:
            return self._say("module_gone")
        await self._skip(module, bundle)
        said = self._say("module_skipped", title=bundle.title, version=bundle.version, old=module.version)
        return said + await self._way_back(module, bundle)

    async def _skip(self, module: Installed, bundle: Bundle) -> None:
        """A stranger's bundle by the name of one of Klepa's own says nothing of her versions."""
        other = self._is_own(module) and not await asyncio.to_thread(ships, bundle)
        if newer(bundle.version, module.version) and not other:
            self.store.skip(module.id, bundle.version)

    async def _not_updated(self, request: Request, why: str) -> str:
        module = self.store.get(request.modules[-1])
        if module is None:
            return why
        text = self._say("module_not_updated", title=module.title, old=module.version) + "\n\n" + why
        try:
            bundle = (await asyncio.to_thread(self._bundles, request))[-1]
        except (BundleRefused, OSError):
            return text
        return text + await self._way_back(module, bundle)

    async def _way_back(self, module: Installed, bundle: Bundle) -> str:
        """Where this version can still be had, said only when it will be there (`_put_away`)."""
        there = await asyncio.to_thread(self._newer, module)
        kept = not self._is_own(module) and newer(bundle.version, module.version)
        if kept and (there is None or newer(bundle.version, there.version)):
            there = bundle
        if there is None or there.version != bundle.version:
            return ""
        return "\n\n" + self._say("module_way_back", version=bundle.version)

    async def _end(self, request: Request, text: str) -> None:
        """One answer for each card, whoever comes to it: the press, or the next start of Core."""
        key, module_id = f"{_RESULT}{request.name}", request.modules[-1]
        chat_id = owner_service_chat(self.bot.conn, self.cfg)
        rows = [[(self._say("module_about_button"), f"{MODULES_ACTION}{module_id}")]]
        card = self.bot.outbox.message_id(f"module_card:{request.name}:{module_id}")
        if card is None or chat_id is None:
            self.bot.ask(key, text, rows)
        else:
            self.bot.replace(key, chat_id, card, text, rows)
        await self._put_away(request)

    async def _finish(self, request: Request) -> bool:
        """The card of an update was pressed, and Core stopped before it was done with it. False: another card."""
        spent = "SELECT 1 FROM button_action WHERE action LIKE ? LIMIT 1"
        if self.bot.conn.execute(spent, (f"{MODULE_ACTION}{request.name}:%:skip",)).fetchone() is None:
            return False
        if self.bot.queued(f"{_RESULT}{request.name}"):
            await self._put_away(request)
            return True
        text = await self._not_updated(request, self._say("module_failed"))
        with contextlib.suppress(RequestRefused, BundleRefused, OSError):
            chosen = _read_json(request.folder / _CHOICE)
            if chosen["choice"] == "skip":
                text = await self._outcome(request, chosen["shown"], "skip")
            else:
                bundle = (await asyncio.to_thread(self._bundles, request))[-1]
                module = self.store.get(bundle.id)
                if module is not None and module.sha256 == bundle.sha256:
                    text = self._card_of(bundle, module.tools, old=chosen["old"]).result()
        await self._end(request, text)
        return True

    def _card_of(self, bundle: Bundle, tools: Mapping[str, Any], *, old: str | None = None) -> Card:
        """Of what is installed already, so nobody knows any more from which folder it came."""
        own = bundle.sha256 in RELEASED.get(bundle.id, ())
        return Card(self.cfg.locale, bundle, tools, source="", own=own, provider=None, old=old)

    def _tell_where_the_card_is_gone(self) -> None:
        """The owner deleted the card they pressed: the same words come as a message, once."""
        for row in self.bot.conn.execute(
            "SELECT o.idempotency_key AS key, json_extract(o.payload, '$.text') AS text, b.action AS action "
            "FROM outbound o JOIN button_action b ON b.outbound_key = o.idempotency_key "
            "WHERE o.idempotency_key GLOB ? AND o.method = 'editMessageText' AND o.last_error = ? "
            "AND NOT EXISTS (SELECT 1 FROM outbound a WHERE a.idempotency_key = o.idempotency_key || ':again')",
            (f"{_RESULT}*", GONE),
        ).fetchall():
            about = [[(self._say("module_about_button"), str(row["action"]))]]
            self.bot.ask(f"{row['key']}:again", str(row["text"]), about)

    # --- a version that was passed over (#1226): the way back to it ---

    async def _put_away(self, request: Request) -> None:
        """The request goes. But a stranger's newer version, which lies nowhere else, is kept beside its module."""
        try:
            if await self._keep_later(request):
                return
        except (BundleRefused, RequestRefused, OSError) as exc:
            self.events.log("module_not_kept", {"error": type(exc).__name__})
        await self._forget(request.folder)

    async def _keep_later(self, request: Request) -> bool:
        module = self.store.get(request.modules[-1]) if request.action == "install" else None
        if module is None or self._is_own(module):
            return False
        bundle = (await asyncio.to_thread(self._bundles, request))[-1]
        there = await asyncio.to_thread(self._kept, module)
        if not newer(bundle.version, module.version) or (there and newer(there[1].version, bundle.version)):
            return False
        place = self.store.root / LATER / module.id
        place.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.rename(request.folder, place / request.name)
        for older in [one for one in place.iterdir() if one.name != request.name]:
            await asyncio.to_thread(remove_folder, older)
        return True

    def _kept(self, module: Installed) -> tuple[Request, Bundle] | None:
        """A stranger's version that is newer than the installed one and was passed over."""
        place, found = self.store.root / LATER / module.id, None
        for folder in place.iterdir() if place.is_dir() else ():
            with contextlib.suppress(BundleRefused, RequestRefused, OSError):
                request = _read_request(folder)
                bundle = self._bundles(request)[-1]
                if bundle.id == module.id and newer(
                    bundle.version, module.version if found is None else found[1].version
                ):
                    found = request, bundle
        return found

    def _shipped(self, module_id: str) -> Bundle | None:
        try:
            return read_bundle(SHIPPED / module_id, forbidden_hosts=()).named(self.cfg.locale.code)
        except (BundleRefused, OSError):
            return None

    def _newer(self, module: Installed) -> Bundle | None:
        """The version the owner could have: of Klepa's own what ships now, else what was kept."""
        if not self._is_own(module):
            kept = self._kept(module)
            return None if kept is None else kept[1]
        bundle = self._shipped(module.id)
        return bundle if bundle is not None and newer(bundle.version, module.version) else None

    async def _bring(self, module: Installed) -> tuple[str, Rows]:
        """Sends the card of the newer version again; nothing is installed before the press there. An earlier one that
        waits goes grey."""
        there = self._there()
        kept = None if self._is_own(module) else await asyncio.to_thread(self._kept, module)
        if self._is_own(module) and await asyncio.to_thread(self._newer, module) is not None:
            bundles = await asyncio.to_thread(whole_plan, SHIPPED / module.id, there, forbidden_hosts(self.cfg))
            sources = [""] * len(bundles)
        elif kept is not None:
            bundles, sources = await asyncio.to_thread(self._bundles, kept[0]), list(kept[0].sources)
        else:
            return await self._about(module)
        older = [one for one, own in await asyncio.to_thread(self._waiting, module.id) if own]
        what = {"action": "install", "modules": [one.id for one in bundles], "sources": sources, "offered": "yes"}
        name = await asyncio.to_thread(leave_request, self.store.root, what, bundles)
        request = _read_request(self.requests / name)
        if (failed := await self._offer(request)) is not None:
            await self._forget(request.folder)
            if kept is not None:  # no button that never works
                await asyncio.to_thread(remove_folder, self.store.root / LATER / module.id)
            return failed, []
        for one in older:
            await self._withdraw(one)
        return "", []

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
        cards = await asyncio.to_thread(self._cards, request, bundles, tools, *self._now(bundles))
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
        """The button beside the status, or one of a module: in the list, under its description, or of its log."""
        module_id = action.removeprefix(MODULES_ACTION)
        try:
            if not module_id:
                return await self._list()
            if module_id.startswith(ADD):
                async with self._one:
                    return await self._add(module_id.removeprefix(ADD))
            what, _, rest = module_id.rpartition(":") if module_id.startswith(MODULE_PAGE) else ("", "", module_id)
            if what:
                return await self._log(self.store.get(what.removeprefix(MODULE_PAGE)), int(rest))
            if module_id.startswith(LOG):
                return await self._log(self.store.get(module_id.removeprefix(LOG)), 1)
            if module_id.startswith(BRING):
                async with self._one:
                    module = self.store.get(module_id.removeprefix(BRING))
                    return await self._about(None) if module is None else await self._bring(module)
            return await self._about(self.store.get(module_id))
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
        for one in self._own():
            title = self._say(f"module_{one}_button")
            entry, stands = self.entries.get(one), self._on_for(self._have(one))
            if entry is not None:  # "off for everyone" alone would read as an offer that was lost (#1296)
                stands = "\n".join([stands, *(entry.line(who) for who in self.names if entry.is_asked(who))])
            parts.append((title, self._say(f"module_does_{one}"), stands))
            actions.append((title, f"{OWN_ACTION}{one}"))
        if self.bot.on_search is not None:
            title = self._say("module_web_search_title")
            parts.append((title, self._say("module_does_web_search"), self._on_for(self.searchers)))
            actions.append((title, f"{SEARCH_ACTION}card"))
        rows = [[(self._say("module_list_more_button", title=title), action)] for title, action in actions]
        rows += [
            [(self._say("module_list_add_button", title=bundle.title), f"{MODULES_ACTION}{ADD}{bundle.id}")]
            for bundle in more
        ]
        says = self.cfg.locale
        to_add = [(bundle.title, own_does(says, bundle.id, {rule.name for rule in bundle.tools})) for bundle in more]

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

    async def _add(self, module_id: str) -> tuple[str, Rows]:
        """Sends the card that asks whether to install it, as `klepa module install` does; "" when it went out. An
        older one that waits goes grey: one card is the live one."""
        if not ID.fullmatch(module_id) or not (SHIPPED / module_id).is_dir():
            return self._say("module_unknown"), []
        there = self._there()
        if module_id in there:
            return await self._about(there[module_id])
        bundles = await asyncio.to_thread(whole_plan, SHIPPED / module_id, there, forbidden_hosts(self.cfg))
        older = [one for one, own in await asyncio.to_thread(self._waiting, module_id) if own]
        what = {"action": "install", "modules": [one.id for one in bundles], "sources": [""] * len(bundles)}
        name = await asyncio.to_thread(leave_request, self.store.root, what, bundles)
        request = _read_request(self.requests / name)
        if (failed := await self._offer(request)) is not None:
            await self._forget(request.folder)
            return failed, []
        for one in older:
            await self._withdraw(one)
        return "", []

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
            return [], own_does(self.cfg.locale, module.id, module.tools)
        about = bundle.said(self.cfg.locale.code)
        return mark, self._say("module_card_author_says", text=about["does"]) if about else ""

    @staticmethod
    def _is_own(module: Installed) -> bool:
        return module.sha256 in RELEASED.get(module.id, ())

    async def _about(self, module: Installed | None) -> tuple[str, Rows]:
        """All there is to know of an installed module, with the way to a newer version and to its log."""
        if module is None:
            return self._say("module_unknown"), []
        bundle = await asyncio.to_thread(self._files_of, module)
        if bundle is None:
            return self._say("module_lost", title=module.title), []
        there = await asyncio.to_thread(self._newer, module)
        text = self._card_of(bundle, module.tools).details("" if there is None else there.version)
        label = "" if there is None else self._say("module_bring_button", version=there.version)
        return text, [
            *([[(label, f"{MODULES_ACTION}{BRING}{module.id}")]] if label else []),
            *await self._log_button(module),
        ]

    def _files_of(self, module: Installed) -> Bundle | None:
        """As the owner allowed them, else none."""
        try:
            bundle = read_bundle(module.bundle, forbidden_hosts=()).named(self.cfg.locale.code)
        except (BundleRefused, OSError):
            return None
        return bundle if bundle.sha256 == module.sha256 else None

    async def _log_button(self, module: Installed | None) -> Rows:
        if module is None or await asyncio.to_thread(self._log_of, module) is None:
            return []
        return [[(self._say("module_log_button"), f"{MODULES_ACTION}{LOG}{module.id}")]]

    def _log_of(self, module: Installed) -> Bundle | None:
        """Whose log is shown: of Klepa's own what ships now, whatever else goes by that name; of a stranger's the one
        that was kept, else of a card that waits, else what is installed."""
        found = [self._shipped(module.id)] if self._is_own(module) else [self._newer(module)]
        if not self._is_own(module):
            for request, _ in self._waiting(module.id):
                with contextlib.suppress(BundleRefused, OSError):
                    if request.modules[-1] == module.id:
                        found.append(self._bundles(request)[-1])
        return next((one for one in (*found, self._files_of(module)) if one is not None and one.changes), None)

    async def _log(self, module: Installed | None, page: int) -> tuple[str, Rows]:
        bundle = None if module is None else await asyncio.to_thread(self._log_of, module)
        if module is None or bundle is None:
            return await self._about(module)
        own = await asyncio.to_thread(ships, bundle) or bundle.sha256 in RELEASED.get(bundle.id, ())
        text, page, pages = log_page(
            self.cfg.locale,
            bundle,
            page,
            own=own,
            skipped=self.store.skipped(module.id),
            installed=module.version,
        )
        turn = f"{MODULES_ACTION}{MODULE_PAGE}{module.id}:"
        row = [(self._say("module_log_newer_button"), f"{turn}{page - 1}")] if page > 1 else []
        row += [(self._say("module_log_older_button"), f"{turn}{page + 1}")] if page < pages else []
        return text, [row] if row else []

    # --- the card of what is a part of Klepa (#1112) ---

    def offer_by_word(self, hub: ModuleHub) -> None:
        """The owner's own turn may ask for a card. It changes nothing: that is their press alone."""
        self._by_word = self.bot.owner.person_id
        hub.of_owner = (self._by_word, MODULES_CARD)
        hub.builtins[f"{MODULES_CARD.id}_card"] = self._asked

    async def _asked(self, person_id: str, chat_id: int, row_id: int, attempt: str, args: dict[str, Any]) -> Said:
        which = str(args["which"])
        search = self.bot.on_search if which == "search" else None
        if which != "all" and which not in self._own() and search is None:
            if which == "search":
                return Said("Web search cannot be set up from the chat in this home.")
            does = "looks at no links" if which == "links" else "does not write first"
            return Said(f"Klepa {does} in this home.")
        key = f"own_card:{which}:{row_id}"  # one card for a message, however often the model tries
        if search is not None:
            text, rows = await search(f"{SEARCH_ACTION}card")
        else:
            text, rows = self._own_card(which) if which != "all" else await self._list()
        if not self.bot.queued(key) and not (self.bot.ask(key, text, rows) if rows else self.bot.say(key, text)):
            return Said("There is no service chat yet, so the card cannot be shown.")
        if which == "all":
            more = await asyncio.to_thread(self._not_installed, {one.id for one in self.store.all()})
            titles = ", ".join(one.title for one in more)
            adds = f"They can add there: {titles}." if more else "There is nothing more to add."
            return Said(f"The card with the modules is in their service chat now, with buttons. {adds}")
        there = f"The card \u201c{text.partition(chr(10))[0]}\u201d is in their service chat now."
        if not rows:
            return Said(f"{there} It has no buttons now, and nothing has changed.")
        labels = ", ".join(f"\u201c{label}\u201d" for row in rows for label, _ in row)  # else she guesses them (#1238)
        return Said(f"{there} Nothing has changed yet: they choose there with a button. Its buttons: {labels}.")

    async def own_pressed(self, action: str) -> tuple[str, Rows]:
        """The button beside the status, or one of the card's: `own:<entry>`, `own:<entry>:<on or off>:<person>`."""
        entry_id, _, change = action.removeprefix(OWN_ACTION).partition(":")
        if entry_id not in self._own():
            return self._say("module_unknown"), []
        if not change:
            return self._own_card(entry_id)
        does, _, person_id = change.partition(":")
        async with self._one:
            return self._own_changed(entry_id, does, person_id)

    def _own(self) -> list[str]:
        """The entries that there is something to give of."""
        return [] if self.bot.on_own is None else [LINKS.id, *self.entries]

    def _have(self, entry_id: str) -> list[str]:
        if (entry := self.entries.get(entry_id)) is not None:
            return [one for one in self.names if entry.is_on(one)]
        return self.store.builtin_people(entry_id)

    def _own_card(self, entry_id: str) -> tuple[str, Rows]:
        """Who has it now, what it means, and a button for each person."""
        have, entry = self._have(entry_id), self.entries.get(entry_id)
        people = [
            self._say(f"module_own_{'has' if one in have else 'has_not'}", person=name)
            if entry is None
            else entry.line(one)
            for one, name in self.names.items()
        ]
        text = self._say(f"module_{entry_id}_card", people="\n".join(people))
        if (provider := None if self.cfg.host is None else self.cfg.host.provider) is not None:
            text += "\n" + self._say(f"module_{entry_id}_provider", provider=PROVIDERS.get(provider, provider))
        return text, [row for one in self.names for row in self._own_button(entry_id, one)]

    def _own_button(self, entry_id: str, person_id: str) -> Rows:
        """What a press changes of what this person has now."""
        if (entry := self.entries.get(entry_id)) is not None:
            label, does = entry.button(person_id)
        else:
            does = "off" if person_id in self._have(entry_id) else "on"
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
                own = request.modules[-1] == module_id and (request.offered or not any(request.sources))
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
                await self._put_away(request)
                return
            if card == "pressed" and await self._finish(request):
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
        cards = await asyncio.to_thread(self._cards, request, bundles, shown, *self._now(bundles))
        choices, over = self._choices([described(one, shown[one.id]) for one in bundles], before)
        more = self._say("module_card_over", limit=TOKEN_BUDGET) + "\n" + self._over_lines(over) if over else ""
        texts = [*(card.text() for card in cards[:-1]), cards[-1].text(more)]
        for card, text in zip(cards, texts, strict=True):
            if not (fits(text) and card.fits()):
                return self._say("module_too_long", title=card.bundle.title)
        _write(request.folder / _SHOWN, shown)
        asked = _hash(request, bundles, shown)
        for one, text in zip(bundles[:-1], texts, strict=False):
            # with the hash: were Core stopped before the last card, and the tools others by then, this is said again
            self.bot.say(f"module_card:{request.name}:{one.id}:{asked[:16]}", text)
        action = f"{MODULE_ACTION}{request.name}:{asked}"
        named = {} if before is None else {MODULE_DETAILS: "about"}
        buttons = [(self._say(f"module_{named.get(one, one)}_button"), f"{action}:{one}") for one in choices]
        rows = [buttons[:-2], buttons[-2:]] if before is None else [[button] for button in buttons]  # long labels
        self.bot.ask(f"module_card:{request.name}:{bundle.id}", texts[-1], [row for row in rows if row])
        if cards[-1].own:  # whoever asked for this card, the owner has seen this version: a No to it stays
            self._offered(_version_mark(bundle))
        self.events.log("module_card_sent", {"modules": list(request.modules)})
        return None

    def _cards(
        self,
        request: Request,
        bundles: Sequence[Bundle],
        shown: Mapping[str, Any],
        there: Mapping[str, Installed],
        skipped: Mapping[str, Collection[str]],
    ) -> list[Card]:
        """In a thread, as it reads files: so the database was asked before (`there`, `skipped`)."""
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
                    skipped=skipped[one.id],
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

    def _now(self, bundles: Sequence[Bundle]) -> tuple[dict[str, Installed], dict[str, list[str]]]:
        """What is installed, and what the owner passed over of these since."""
        return self._there(), {one.id: self.store.skipped(one.id) for one in bundles}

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
            return ["skip", MODULE_DETAILS] if over else ["update", "skip", MODULE_DETAILS], over
        over = self._over(all_of_it, list(self.names))
        choices = [] if self.bot.owner.person_id in over else ["me"]
        if not over:
            choices.append("all")
        return [*choices, "no", MODULE_DETAILS], over

    async def _answer(self, request: Request, shown: str, choice: str) -> tuple[str, bool]:
        """What to say, and whether anything was installed."""
        if choice == "no":
            module = self.store.get(request.modules[-1])
            if module is not None:  # the card of a Klepa from before "Skip this version"
                with contextlib.suppress(BundleRefused):
                    await self._skip(module, (await asyncio.to_thread(self._bundles, request))[-1])
            return self._say("module_declined" if module is None else "module_kept"), False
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
        cards = await asyncio.to_thread(self._cards, request, bundles, tools, *self._now(bundles))
        await asyncio.to_thread(self.store.stage, bundles)
        needs_before = needs_of(bundle.id, self._there())
        for one in bundles:
            await self._drop(one.id, None)
        self.store.install(new, everyone, needed=[module.id for module in needed])
        for one in bundles:
            self.events.log("module_installed", {"module": one.id, "version": one.version, "people": everyone})
        await self._withdraw_others(request, bundle)
        for now in modules:  # what was kept of an older version is of no use now
            if await asyncio.to_thread(self._kept, now) is None:
                await asyncio.to_thread(remove_folder, self.store.root / LATER / now.id)
        more = self._too([*modules[:-1], *needed]) + self._unneeded(needs_before)
        if choice == "update":
            return cards[-1].result(more), True
        return self._installed(bundle, choice, everyone, await asyncio.to_thread(ships, bundle)) + more, True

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
        there = entry_id == LINKS.id or entry_id in self.entries
        if not there or does not in ("on", "off") or person_id not in self.names:
            return self._say("module_unknown"), []
        try:
            text = self._own_change(entry_id, does, person_id)
        except Exception as exc:
            self.events.log("module_change_failed", {"error": type(exc).__name__})
            text = self._say("module_failed")
        people = list(self.names) if entry_id in self.entries else [person_id]  # the card's own take no second press
        return text, [row for one in people for row in self._own_button(entry_id, one)]

    def _own_change(self, entry_id: str, does: str, person_id: str) -> str:
        entry, text = self.entries.get(entry_id), None
        if does == "off":  # what it does ends first: with the words for it gone alone, nobody could stop it any more
            text = None if entry is None else entry.turned(does, person_id)
            self.store.take_builtin(entry_id, person_id)
        elif over := self._over([], [person_id], entry_id):
            return self._say("module_full", title=self._say(f"module_{entry_id}_title")) + "\n" + self._over_lines(over)
        else:
            self.store.give_builtin(entry_id, person_id)
        self.events.log(f"module_turned_{does}", {"module": entry_id, "person": person_id})
        if entry is not None:
            return text or entry.turned(does, person_id)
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

    def over_with_search(self, person_id: str) -> str | None:
        """What to say when this person's prompt has no room for web search (#1238)."""
        if not (over := self._over([], [person_id], search=True)):
            return None
        return self._say("module_full", title=self._say("module_web_search_title")) + "\n" + self._over_lines(over)

    def _over(
        self, new: Sequence[Installed], people: Iterable[str], entry_id: str | None = None, *, search: bool = False
    ) -> dict[str, int]:
        """Who would pass the budget with `new`, with an entry of Core's own or with web search, and by how many
        tokens."""
        over = {}
        for person_id in people:
            modules = {module.id: module for module in (*self.store.of(person_id), *new)}
            entries = {*self.store.builtins_of(person_id), *([] if entry_id is None else [entry_id])}
            own = [line for one in sorted(entries) for line in builtin_lines(BUILTINS[one])]
            if person_id == self._by_word:
                own += builtin_lines(MODULES_CARD)
            own += builtin_lines(NEWS)
            part = modules_part([modules[one] for one in sorted(modules)], own=own)
            part += accounts_room(modules.values())
            told = self._by_word not in (None, person_id) and self.bot.on_own is not None
            if told and LINKS.id not in entries:
                part += NO_LINKS
            more = person_cost(search=search or person_id in self.searchers, modules=part) - TOKEN_BUDGET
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
