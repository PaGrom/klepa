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
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..aio import sleep_or_stop
from ..config import BRAVE_API, OPENAI_HOSTS, Config
from ..db import owner_service_chat
from ..events import EventLog
from ..locale import Locale
from ..processing.jobs import remove as remove_folder
from ..servicebot import MODULE_ACTION, ServiceBot
from ..signing import canonical_json
from .budget import TOKEN_BUDGET, module_lines, modules_part, person_cost
from .bundle import ID, Bundle, BundleRefused, copy_bundle, digest, pinned, read_bundle
from .process import ModuleProcess
from .schema import plain
from .store import REQUESTS, Installed, ModuleStore, described

LOOK_SECONDS = 3.0
HALF_WRITTEN_SECONDS = 3600.0
CARD_UNITS = 4000  # Telegram takes 4096 UTF-16 units in one message
SOURCE_CHARS = 100
SHIPPED = Path(__file__).parent / "shipped"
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
    modules: tuple[str, ...]
    source: str = ""  # the name of the folder it came from; empty for a module shipped with Klepa
    person: str = ""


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


def card_text(locale: Locale, bundle: Bundle, tools: Mapping[str, Any], *, source: str, old: str | None) -> str:
    """All a module asks for and all Klepa will be told of it. Nothing of it is ever cut."""
    say = locale.service_text
    head = {
        "title": bundle.title,
        "version": bundle.version,
        "author": bundle.author,
        "source": source or say("module_source_shipped"),
    }
    lines = [say("module_card", **head) if old is None else say("module_card_update", old=old, **head), ""]
    if bundle.hosts:
        lines.append(say("module_card_hosts", hosts=", ".join(f"{host}:{port}" for host, port in bundle.hosts)))
        lines.append(say("module_card_tenants"))
    else:
        lines.append(say("module_card_no_hosts"))
    lines += ["", say("module_card_tools")]
    lines += [f"• {rule.name}: {say(f'module_tool_{rule.cls}')}" for rule in bundle.tools]
    lines += ["", say("module_card_words"), *module_lines(described(bundle, tools)), "", say("module_card_provider")]
    if bundle.has_skills:
        lines.append(say("module_card_skills"))
    return "\n".join(lines)


def fits(text: str) -> bool:
    return len(text.encode("utf-16-le")) // 2 <= CARD_UNITS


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
        self._stuck: set[str] = set()  # what could not be deleted: said once, and passed over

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

    async def pressed(self, action: str) -> str:
        """The owner pressed a card's button; what to tell them. When Core is stopped in the middle the request stays,
        and the next start tells the owner so."""
        name, shown, choice = action.removeprefix(MODULE_ACTION).split(":")
        self._pressed_now.add(name)  # its button is spent already, which the desk would take for a press cut short
        try:
            async with self._one:
                try:
                    request = _read_request(self.requests / name)
                except (RequestRefused, OSError):
                    return self._say("module_gone")
                try:
                    text = await self._answer(request, shown, choice)
                except Exception as exc:
                    self.events.log("module_install_failed", {"error": type(exc).__name__})
                    text = self._say("module_failed")
                await self._forget(request.folder)
                return text
        finally:
            self._pressed_now.discard(name)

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
        if owner_service_chat(self.bot.conn) is None:
            return  # nobody to ask or tell yet
        text: str | None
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
            (bundle,) = await asyncio.to_thread(self._bundles, request)
            tools = pinned(bundle, await self.lister(bundle))
        except Exception as exc:  # whatever a module did: its own words are never in what Core says
            self.events.log("module_unusable", {"error": type(exc).__name__})
            return self._say("module_unusable")
        before = self.store.get(bundle.id)
        if before is not None and before.tools == tools and await asyncio.to_thread(_holds, before.bundle, bundle):
            await self._drop(bundle.id, None)  # the hub may have refused it since
            return self._say("module_same", title=bundle.title, version=bundle.version)
        text = card_text(
            self.cfg.locale, bundle, tools, source=request.source, old=None if before is None else before.version
        )
        choices, over = self._choices(described(bundle, tools), before)
        if over:
            text += "\n\n" + self._say("module_card_over", limit=TOKEN_BUDGET) + "\n" + self._over_lines(over)
        if not fits(text):
            return self._say("module_too_long", title=bundle.title)
        shown = {bundle.id: tools}
        _write(request.folder / _SHOWN, shown)
        action = f"{MODULE_ACTION}{request.name}:{_hash(request, [bundle], shown)}"
        rows = [[(self._say(f"module_{choice}_button"), f"{action}:{choice}")] for choice in choices]
        self.bot.ask(f"module_card:{request.name}:{bundle.id}", text, rows)
        self.events.log("module_card_sent", {"module": bundle.id})
        return None

    def _choices(self, new: Installed, before: Installed | None) -> tuple[list[str], dict[str, int]]:
        """The buttons that put nobody over the budget, and who would be over it."""
        if before is not None:
            over = self._over([new], self.store.people(new.id))
            return ["no"] if over else ["update", "no"], over
        over = self._over([new], list(self.names))
        choices = [] if over else ["all"]
        if self.bot.owner.person_id not in over:
            choices.append("me")
        return [*choices, "no"], over

    async def _answer(self, request: Request, shown: str, choice: str) -> str:
        if choice == "no":
            return self._say("module_declined")
        try:
            bundles = await asyncio.to_thread(self._bundles, request)
            tools = _read_json(request.folder / _SHOWN)
        except (BundleRefused, RequestRefused):
            return self._say("module_changed")
        if not secrets.compare_digest(_hash(request, bundles, tools), shown):
            return self._say("module_changed")
        (bundle,) = bundles
        before = self.store.get(bundle.id)
        if choice == "update" and before is None:
            return self._say("module_gone")
        people = {"all": list(self.names), "me": [self.bot.owner.person_id]}.get(choice, [])
        new = [(one, tools[one.id]) for one in bundles]
        everyone = {*people, *self.store.people(bundle.id)}
        if over := self._over([described(one, its) for one, its in new], sorted(everyone)):
            return self._say("module_full", title=bundle.title) + "\n" + self._over_lines(over)
        await asyncio.to_thread(self.store.stage, bundles)
        for one in bundles:
            await self._drop(one.id, None)
        self.store.install(new, people)
        self.events.log("module_installed", {"module": bundle.id, "version": bundle.version, "people": sorted(people)})
        if choice == "update":
            return self._say("module_updated", title=bundle.title, version=bundle.version)
        return self._say("module_installed", title=bundle.title, people=self._people(self.store.people(bundle.id)))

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
        if request.action == "remove":
            for person_id in self.store.people(module_id):  # first, so that no call starts it again
                self.store.turn_off(module_id, person_id)
            await self._drop(module_id, None)
            await asyncio.to_thread(remove_folder, self.store.root / module_id)  # it may be large
            self.store.remove(module_id)
            self.events.log("module_removed", {"module": module_id})
            return self._say("module_removed", title=module.title)
        if request.action == "on" and (over := self._over([module], [request.person])):
            return self._say("module_full", title=module.title) + "\n" + self._over_lines(over)
        if request.action == "on":
            self.store.turn_on(module_id, request.person)
        else:
            self.store.turn_off(module_id, request.person)
            await self._drop(module_id, request.person)
        self.events.log(f"module_turned_{request.action}", {"module": module_id, "person": request.person})
        return self._say(f"module_{request.action}", title=module.title, person=self.names[request.person])

    # --- its parts ---

    def _bundles(self, request: Request) -> list[Bundle]:
        own = forbidden_hosts(self.cfg)
        found = [read_bundle(request.folder / one, forbidden_hosts=own) for one in request.modules]
        if tuple(bundle.id for bundle in found) != request.modules:
            raise BundleRefused("the folder is of another module")
        return found

    def _over(self, new: Sequence[Installed], people: Iterable[str]) -> dict[str, int]:
        """Who would pass the budget with `new`, and by how many tokens."""
        over = {}
        for person_id in people:
            modules = {module.id: module for module in (*self.store.of(person_id), *new)}
            part = modules_part([modules[one] for one in sorted(modules)])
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


def _holds(folder: Path, bundle: Bundle) -> bool:
    """These very files are in `folder`; after a restore they are not."""
    try:
        return digest(folder) == bundle.sha256
    except BundleRefused:
        return False


def _hash(request: Request, bundles: Sequence[Bundle], tools: Any) -> str:
    """Of all the card showed: which files, from where, and the tools as the module listed them then."""
    files = sorted((bundle.id, bundle.sha256) for bundle in bundles)
    return hashlib.sha256(canonical_json([request.source, files, tools])).hexdigest()


def _read_request(folder: Path) -> Request:
    if not _NAME.fullmatch(folder.name) or not stat.S_ISDIR(folder.lstat().st_mode):
        raise RequestRefused("no request")
    what = _read_json(folder / _REQUEST)
    if not isinstance(what, dict) or not all(isinstance(value, (str, list)) for value in what.values()):
        raise RequestRefused("no request")
    action = what.pop("action", None)
    source, person = what.pop("source", ""), what.pop("person", "")
    modules = what.pop("modules", None) if action == "install" else [what.pop("module", None)]
    if (
        what
        or action not in ("install", "on", "off", "remove")
        or not isinstance(modules, list)
        or len(modules) != 1
        or not all(isinstance(one, str) and ID.fullmatch(one) for one in modules)
        or not isinstance(source, str)
        or len(source) > SOURCE_CHARS
        or not plain(source)
        or not isinstance(person, str)
    ):
        raise RequestRefused("no request")
    return Request(folder.name, folder, action, tuple(modules), source, person)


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
