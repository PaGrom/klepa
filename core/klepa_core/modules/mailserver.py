"""Which server a mailbox is at (#880), found from its address. The person is asked before anything is sent there, and
what is found here is what they are asked about: so a mistyped address of a large service is never guessed at, as
whoever holds that name would get the password."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import ssl
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from xml.etree import ElementTree

import aiohttp

from ..events import EventLog
from ..host.egress import Connect, EgressProxy, Refused, Resolve, Target, open_tcp, stranger_resolve
from .bundle import HOST, spaced

PORT = 993
SEARCH_SECONDS = 20.0
FETCH_SECONDS = 6.0
LOOK_SECONDS = 6.0
MOST_BYTES = 64 * 1024
MOST_LINES = 50
MX_URL = "https://cloudflare-dns.com/dns-query?type=MX&name="  # over HTTPS: plain DNS can be forged on the way
LIST_URL = "https://autoconfig.thunderbird.net/v1.1/"

Fetch = Callable[[str], Awaitable[tuple[int, bytes]]]  # a URL's status and body
Look = Callable[[str], Awaitable[str]]  # a host: ok, no_password, private or dead


@dataclass(frozen=True)
class Service:
    name: str
    host: str
    domains: tuple[str, ...]
    pattern: str | None = None  # what its app passwords look like; None: it does not say
    part: bool = False  # it wants the part before the @ as the name, at its own domains
    mx: tuple[str, ...] = ()  # where the mail of a domain of one's own goes when it is here
    between: str = ""  # its groups of letters in the plain form, which is what it is sent


# 16 letters in four groups, as most app passwords are. A phone's keyboard makes the first one a capital, and a person
# puts any spaces or hyphens between the groups (#890)
LETTERS = "[A-Za-z]{4}[ -]{0,3}[A-Za-z]{4}[ -]{0,3}[A-Za-z]{4}[ -]{0,3}[A-Za-z]{4}"
LETTERS_LONG = 16
SERVICES = (
    Service("gmail", "imap.gmail.com", ("gmail.com", "googlemail.com"), LETTERS, mx=(".google.com", ".googlemail.com")),
    Service(
        "yandex",
        "imap.yandex.com",
        ("yandex.ru", "yandex.com", "ya.ru", *(f"yandex.{end}" for end in ("by", "kz", "uz", "ua", "com.tr"))),
        LETTERS,
        part=True,
        mx=(".yandex.net", ".yandex.ru"),
    ),
    # no mx: for a domain of one's own it wants the Apple account's name, which the address does not tell
    Service(
        "icloud",
        "imap.mail.me.com",
        ("icloud.com", "me.com", "mac.com"),
        LETTERS,
        part=True,
        between="-",
    ),
    Service("mailru", "imap.mail.ru", ("mail.ru", "inbox.ru", "list.ru", "bk.ru", "internet.ru"), mx=(".mail.ru",)),
)
OTHER = Service("other", "", ())
LOGIN = re.compile(r"[!#-\[\]-~]{1,200}")  # it goes to the server between quotes
# those that let nobody in with a password: only by a sign-in in the browser, or not by IMAP at all
CLOSED = {
    "browser": ("outlook.com", "hotmail.com", "live.com", "msn.com", "windowslive.com"),
    "no_imap": ("protonmail.com", "proton.me", "pm.me", "tuta.com", "tutanota.com"),
}
CLOSED_MX = {"browser": (".protection.outlook.com", ".mx.microsoft"), "no_imap": (".protonmail.ch", ".tutanota.de")}
MICROSOFT = {"outlook", "hotmail"}  # with any ending, as hotmail.co.uk
MICROSOFT_HOSTS = (".outlook.com", ".office365.com")
TABLE = (*(one for service in SERVICES for one in service.domains), *(one for kind in CLOSED.values() for one in kind))
ONE_ENDING = {"gmail", "googlemail", "icloud"}  # in every country the same
NEIGHBOURS = {"mail.com", "ymail.com", "email.com"}  # services of their own, one letter from a large one
MOST_DOMAIN = 64  # of a slip that is told: a message has its limit
DISTINCT = {"gmail", "googlemail", "yandex", "icloud", "protonmail"}  # as no other service is called


@dataclass(frozen=True)
class Found:
    server: str  # host:993
    login: str  # the name to sign in by
    service: str  # one of SERVICES, or other
    known: bool  # by the table or the list; else it is a guess, or what the person said


@dataclass(frozen=True)
class Ending:
    """No server to ask about: near, later, browser, no_imap, home or none."""

    kind: str
    near: str = ""  # the address that may have been meant


def service_named(name: str) -> Service:
    return next((one for one in SERVICES if one.name == name), OTHER)


def letters(text: str, service: Service = OTHER, *, any_groups: bool = False) -> str | None:
    """The app password of 16 letters that the whole text is, in its plain form. The plugin tells one by the same rule
    (tests/adapter/word_cases.json), but for `any_groups`: split in other places than after every fourth letter."""
    line = " ".join(spaced(text).split())
    bare = re.sub("[ -]", "", line)
    if not re.fullmatch("[A-Za-z]{16}" if any_groups else LETTERS, bare if any_groups else line):
        return None
    return service.between.join(bare[at : at + 4] for at in range(0, LETTERS_LONG, 4)).lower()


def of_table(address: str) -> tuple[str, str] | None:
    """The server and the name of an address at a service Core knows by itself."""
    part, _, domain = address.rpartition("@")
    service = next((one for one in SERVICES if domain.lower() in one.domains), None)
    return None if service is None else (f"{service.host}:{PORT}", part if service.part else address)


def near_miss(domain: str) -> str | None:
    """The large service's domain this one looks like a slip of. Short names are too near to each other to say."""
    near = []
    for known in TABLE:
        slips = _slips(domain, known)
        if slips <= (2 if len(known) >= 10 else 1 if len(known) >= 7 else 0):
            near.append((slips, known))
    name = domain.partition(".")[0]
    if not near and name in DISTINCT:
        near = [(_slips(domain, known), known) for known in TABLE if known.partition(".")[0] == name]
    return min(near, key=lambda one: one[0])[1] if near else None


def slip(words: Collection[str], address: str) -> str | None:
    """The address a person wrote with a slip, when this one is theirs with it put right (#985). Only towards a large
    service's domain, by Core's own look: the model may have the address from a letter, and Klepa must not say that a
    right one was wrong. The whole of it, since Telegram makes a link of a domain alone, and that may be a trap."""
    part, _, domain = address.casefold().rpartition("@")
    for word in sorted(words):
        theirs, at, wrote = word.casefold().rpartition("@")
        if not at or theirs != part or wrote == domain or len(wrote) > MOST_DOMAIN or near_miss(wrote) != domain:
            continue
        name, _, ending = wrote.partition(".")
        # yandex.fr and outlook.cz are there, gmail.co is not
        abroad = name == domain.partition(".")[0] and len(ending) == 2 and name not in ONE_ENDING
        if not abroad and wrote not in NEIGHBOURS:
            return word
    return None


def _slips(one: str, other: str) -> int:
    """How many letters left out, put in, changed or swapped with the next lie between them."""
    rows = [list(range(len(other) + 1))]
    for i, a in enumerate(one, 1):
        row = [i]
        for j, b in enumerate(other, 1):
            best = min(rows[-1][j] + 1, row[-1] + 1, rows[-1][j - 1] + (a != b))
            if i > 1 and j > 1 and a == other[j - 2] and one[i - 2] == b:
                best = min(best, rows[-2][j - 2] + 1)
            row.append(best)
        rows.append(row)
    return rows[-1][-1]


class Finder:
    def __init__(self, fetch: Fetch, look: Look, *, forbidden_hosts: Collection[str] = ()) -> None:
        self.fetch, self.look = fetch, look
        self.forbidden_hosts = {host.lower().removesuffix(".") for host in forbidden_hosts}

    async def find(self, address: str, named: str | None = None) -> Found | Ending:
        """`named`: a server the person themselves wrote."""
        try:
            async with asyncio.timeout(SEARCH_SECONDS):
                return await self._find(address, named)
        except TimeoutError:
            return Ending("later")

    async def _find(self, address: str, named: str | None) -> Found | Ending:
        part, _, domain = address.rpartition("@")
        domain = domain.lower()
        if kind := _closed(domain):
            return Ending(kind)
        if found := of_table(address):
            return await self._known(*found)
        if not HOST.fullmatch(domain):
            return Ending("none")
        if named is not None:
            return await self._guessed([named.lower().removesuffix(".")], address, named=True)
        goes_to = await self._mx(domain)
        for kind, ends in CLOSED_MX.items():
            if goes_to.endswith(ends):
                return Ending(kind)
        for service in SERVICES:
            if service.mx and goes_to.endswith(service.mx):
                return await self._known(f"{service.host}:{PORT}", address)
        listed = await self._listed(domain, part)
        if isinstance(listed, tuple):
            return await self._known(*listed)
        if listed == "browser":
            return Ending("browser")
        if near := near_miss(domain):
            return Ending("later") if listed == "silent" else Ending("near", f"{part}@{near}")
        return await self._guessed([f"imap.{domain}", f"mail.{domain}"], address)

    async def _known(self, server: str, login: str) -> Found | Ending:
        host = server.rpartition(":")[0]
        if f".{host}".endswith(MICROSOFT_HOSTS):
            return Ending("browser")
        seen = await self.look(host)
        if seen == "ok":
            return Found(server, login, _service_at(host), known=True)
        return Ending("browser" if seen == "no_password" else "later")

    async def _guessed(self, hosts: Collection[str], address: str, *, named: bool = False) -> Found | Ending:
        for host in hosts:
            if not self._may_be(host):
                continue
            if f".{host}".endswith(MICROSOFT_HOSTS):
                return Ending("browser")
            seen = await self.look(host)
            if seen == "ok":
                return Found(f"{host}:{PORT}", address, _service_at(host), known=False)
            if seen == "no_password":
                return Ending("browser")
            if seen == "private" and named:
                return Ending("home")
        return Ending("none")

    def _may_be(self, host: str) -> bool:
        return HOST.fullmatch(host) is not None and host not in self.forbidden_hosts

    async def _ask(self, url: str) -> tuple[int, bytes] | None:
        try:
            async with asyncio.timeout(FETCH_SECONDS):
                return await self.fetch(url)
        except (OSError, aiohttp.ClientError, ValueError):  # TimeoutError is an OSError
            return None

    async def _mx(self, domain: str) -> str:
        """Where the domain's mail goes first, with a dot before it; empty when that is not known."""
        answer = await self._ask(MX_URL + domain)
        if answer is None or answer[0] != 200:
            return ""
        try:
            found = [
                (int(rank), host.lower().removesuffix("."))
                for one in json.loads(answer[1])["Answer"]
                if one["type"] == 15
                for rank, host in [one["data"].split()]
            ]
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            return ""
        return f".{min(found)[1]}" if found else ""

    async def _listed(self, domain: str, part: str) -> tuple[str, str] | str:
        """The server and the name by Thunderbird's list; or browser; none, when it knows no server that will do; or
        silent, when it did not answer."""
        answer = await self._ask(LIST_URL + domain)
        if answer is None or answer[0] >= 500:
            return "silent"
        if answer[0] != 200:
            return "none"
        try:
            text = answer[1].decode()
            if "<!" in text.replace("<!--", ""):  # a DTD may hold entities that never end
                return "none"
            servers = ElementTree.fromstring(text).findall(".//incomingServer[@type='imap']")
        except (ValueError, ElementTree.ParseError):
            return "none"
        browser = False
        for one in servers:
            said = {name: (one.findtext(name) or "").strip() for name in ("hostname", "port", "socketType", "username")}
            ways = {(way.text or "").strip() for way in one.findall("authentication")}
            if (said["port"], said["socketType"]) != (str(PORT), "SSL"):
                continue
            host, login = (_filled(said[name], domain, part) for name in ("hostname", "username"))
            if "password-cleartext" not in ways:
                browser = browser or "OAuth2" in ways
            elif host is not None and login is not None and LOGIN.fullmatch(login) and self._may_be(host.lower()):
                return f"{host.lower()}:{PORT}", login
        return "browser" if browser else "none"


def _closed(domain: str) -> str | None:
    if domain.partition(".")[0] in MICROSOFT:
        return "browser"
    return next((kind for kind, domains in CLOSED.items() if domain in domains), None)


def _service_at(host: str) -> str:
    return next((one.name for one in SERVICES if one.host == host), OTHER.name)


def _filled(text: str, domain: str, part: str) -> str | None:
    """A text of the list with what it leaves open; None when it wants what Core does not know."""
    for name, value in (("ADDRESS", f"{part}@{domain}"), ("LOCALPART", part), ("DOMAIN", domain)):
        text = text.replace(f"%EMAIL{name}%", value)
    known = f"{part}@{domain}", part
    return None if not text or ("%" in text and text not in known) else text


# --- the network ---


def fetching(session: aiohttp.ClientSession) -> Fetch:
    async def fetch(url: str) -> tuple[int, bytes]:
        headers = {"Accept": "application/dns-json"} if url.startswith(MX_URL) else {}
        async with session.get(url, headers=headers, allow_redirects=False) as answer:
            body = b""
            async for some in answer.content.iter_chunked(8192):
                body += some
                if len(body) > MOST_BYTES:
                    raise ValueError("too long")
            return answer.status, body

    return fetch


async def look(
    host: str,
    events: EventLog,
    *,
    tls: ssl.SSLContext | None = None,
    resolve: Resolve = stranger_resolve,
    connect: Connect = open_tcp,
) -> str:
    """Whether a mail server that takes a password answers there, by the way a module would go: every address of the
    name must be public, and its certificate be for this name. Nobody signs in."""
    proxy = EgressProxy(0, [(host, PORT)], events, resolve=resolve, connect=connect, quiet=True)
    try:
        async with asyncio.timeout(LOOK_SECONDS):
            reader, writer = await proxy.open(Target(host, PORT))
            with contextlib.closing(writer):
                await writer.start_tls(tls or ssl.create_default_context(), server_hostname=host)
                if not (await reader.readline()).startswith(b"* OK"):
                    return "dead"
                writer.write(b"k1 CAPABILITY\r\n")
                await writer.drain()
                for _ in range(MOST_LINES):
                    line = await reader.readline()
                    if b"LOGINDISABLED" in line.upper():
                        return "no_password"
                    if not line or line.startswith(b"k1 "):
                        return "ok" if line[3:].upper().startswith(b"OK") else "dead"
                return "dead"
    except Refused as refused:
        return "private" if refused.reason == "not_public" and refused.status == 403 else "dead"
    except (OSError, ValueError):  # ssl.SSLError and TimeoutError are OSErrors; a line without end is a ValueError
        return "dead"
