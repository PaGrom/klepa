"""One look at a link (#737): every address is asked of the rule before it is asked for, a redirect's too.

Each request is a program of its own in the sandbox, with a folder thrown away afterwards and a proxy that lets it reach
one host. What it found is held in memory alone. No log, no exception and no repr here holds an address or the words
of a page.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import unicodedata
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, urlsplit

from ..events import EventLog
from ..host.egress import Connect, EgressProxy, Resolve, at_home, open_tcp, stranger_resolve
from ..processing.sandbox import module_profile, sandbox_available, start_module, stop_module
from .choose import chosen
from .price import Own, own_of
from .rule import Address, one_time, read

PROGRAM = Path(__file__).parent / "program" / "page.py"
SECONDS = 10.0  # for the whole look
LEFT_TO_READ = 1.5  # of it the program keeps for reading what came
REDIRECTS = 4
TITLE = 200
DESCRIPTION = 500
WORDS = 1500
WORDS_FOR_A_QUESTION = 12_000
PAGE = 60_000  # characters of a page, of which those are chosen
LINES = 3000
LINE = 300
MAX_LINE = 512 << 10  # of the program's answer

Ending = Literal["ok", "refused", "one_time", "nothing", "file", "shut", "gone", "unreachable"]
_ENDS: dict[str, Ending] = {
    "file": "file",
    "nothing": "nothing",
    "shut": "shut",
    "gone": "gone",
    "unreachable": "unreachable",
}

# Sites that show a post to nobody without a script, but tell its words at an address of theirs made for that.
_POSTS = (
    (
        re.compile(r"(?:mobile\.)?(?:x|twitter)\.com/.*/status/"),
        "https://publish.twitter.com/oembed?omit_script=1&url=",
    ),
    (re.compile(r"(?:m\.)?tiktok\.com/.*/video/"), "https://www.tiktok.com/oembed?url="),
    (re.compile(r"(?:(?:old|new|m)\.)?reddit\.com/.*/comments/"), "https://www.reddit.com/oembed?url="),
)
_SIGN_IN = re.compile(r"\b(?:log|sign)[-_]?in\b", re.IGNORECASE)


@dataclass(frozen=True)
class Look:
    """How it ended; and when it ended well, whose words these are and what they say. `text`: lines of the page; `own`:
    its price and stock, by its own data."""

    ending: Ending
    site: str = ""
    title: str = ""
    description: str = ""
    text: str = ""
    own: Own | None = None

    def __repr__(self) -> str:
        return f"Look({self.ending})"


async def look(
    url: str,
    *,
    question: str | None,
    whole: bool = False,
    events: EventLog,
    forbidden: Collection[str],
    resolve: Resolve = stranger_resolve,
    connect: Connect = open_tcp,
) -> Look:
    """`question`: what somebody wants to know of the page, so more of its words are read, and those about it. `whole`:
    all its lines, for a page that is watched (#1125)."""
    began = time.monotonic()
    hosts = [""]
    try:
        async with asyncio.timeout(SECONDS):
            seen = await _follow(url, question, whole, forbidden, hosts, began + SECONDS, events, resolve, connect)
    except Exception:  # whatever it was, its words may hold the address
        seen = Look("unreachable")
    digest = hashlib.sha256(hosts[-1].encode()).hexdigest()[:12]
    ms = round((time.monotonic() - began) * 1000)
    events.log("link_look", {"ending": seen.ending, "ms": ms, "host_sha256": digest})
    return seen


async def _follow(
    url: str,
    question: str | None,
    whole: bool,
    forbidden: Collection[str],
    hosts: list[str],
    until: float,
    events: EventLog,
    resolve: Resolve,
    connect: Connect,
) -> Look:
    own = {host.lower().removesuffix(".") for host in forbidden}
    if not sandbox_available():
        return Look("unreachable")
    before: Address | None = None
    writer = ""  # the site of a post, while it is asked for at the place its site has for that
    words = PAGE if question or whole else WORDS
    for _ in range(REDIRECTS + 1):
        address = read(url)
        if address is None or address.host in own:
            return Look("refused")
        if before is not None and before.scheme == "https" and address.scheme != "https":
            return Look("refused")
        hosts.append(address.host)
        if one_time(address):
            to_sign_in = before is not None and _SIGN_IN.search(urlsplit(address.url).path)
            return Look("nothing" if to_sign_in else "one_time")
        post = _post(address)
        if post is not None:
            writer = address.host
        answer = await _ask(
            post or address,
            "oembed" if writer else "page",
            words,
            until - time.monotonic() - LEFT_TO_READ,
            events=events,
            resolve=resolve,
            connect=connect,
        )
        if isinstance(answer, dict) and isinstance(to := answer.get("to"), str):
            before, url = address, to
            continue
        return _seen(answer, (writer or address.host).removeprefix("www."), question, whole)
    return Look("unreachable")


def _post(address: Address) -> Address | None:
    place = address.host.removeprefix("www.") + urlsplit(address.url).path
    for pattern, asked in _POSTS:
        if pattern.match(place):
            url = asked + quote(address.url, safe="")
            return Address("https", urlsplit(asked).hostname or "", 443, url)
    return None


def _seen(answer: Any, site: str, question: str | None, whole: bool) -> Look:
    """The page may have got the better of the program, so what it says is outside text of any shape."""
    if not isinstance(answer, dict):
        return Look("unreachable")
    title, description, said = (answer.get(name) for name in ("title", "description", "lines"))
    if not (isinstance(title, str) and isinstance(description, str) and isinstance(said, list)):
        end = answer.get("end")
        return Look(_ENDS.get(end, "unreachable") if isinstance(end, str) else "unreachable")
    title, description = _clean(title)[:TITLE], _clean(description)[:DESCRIPTION]
    lines, left = list[str](), PAGE if question or whole else WORDS
    for line in (_clean(one)[:LINE] for one in said[:LINES] if isinstance(one, str)):
        if line[:left]:
            lines.append(line[:left])
            left -= len(lines[-1])
    if not (title or description or lines):
        return Look("nothing")
    if question:
        lines = chosen(lines, question, WORDS_FOR_A_QUESTION)
    elif description and not whole:
        lines = []
    return Look("ok", site, title, description, "\n".join(lines), own_of(answer.get("offers")))


def _clean(text: str) -> str:
    """One line, without control and direction characters."""
    return "".join(char for char in " ".join(text.split()) if not unicodedata.category(char).startswith("C"))


async def _ask(
    address: Address, kind: str, words: int, seconds: float, *, events: EventLog, resolve: Resolve, connect: Connect
) -> Any:
    """What the program says of one request. Its process, its proxy and its folder are gone afterwards."""
    folder = Path(os.path.realpath(tempfile.mkdtemp(prefix="klepa-link-")))
    proxy = EgressProxy(
        0, [(address.host, address.port)], events, resolve=resolve, connect=connect, quiet=True, own=at_home
    )
    process = None
    try:
        await proxy.start()
        python = Path(os.path.realpath(sys.executable))
        process = await start_module(
            [str(python), "-I", "-B", str(PROGRAM)],
            module_profile(python, PROGRAM.parent, folder, [proxy.port]),
            cwd=folder,
            env={"PATH": "/usr/bin:/bin", "HOME": str(folder), "TMPDIR": str(folder), "LANG": "en_US.UTF-8"},
            limit=MAX_LINE,
        )
        assert process.stdin is not None
        assert process.stdout is not None
        order = {"url": address.url, "proxy": proxy.port, "kind": kind, "words": words, "seconds": max(seconds, 0.1)}
        process.stdin.write(json.dumps(order).encode() + b"\n")
        await process.stdin.drain()
        answer = json.loads(await process.stdout.readline())
        return {"end": "unreachable"} if proxy.has_refused else answer  # to the program its 403 looks like the site's
    finally:
        await asyncio.shield(_end(process, proxy, folder))


async def _end(process: asyncio.subprocess.Process | None, proxy: EgressProxy, folder: Path) -> None:
    if process is not None:
        await stop_module(process)
    await proxy.stop()
    await asyncio.to_thread(shutil.rmtree, folder, ignore_errors=True)
