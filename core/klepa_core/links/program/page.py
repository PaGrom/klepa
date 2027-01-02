"""Asks one site for one page and says what stands on it (#737).

Core runs this file in the sandbox its modules run in, `python -I -B page.py`, once for each request. It has nothing but
the standard library, a folder thrown away afterwards, and one way out: Core's proxy, which lets it reach one host.

One JSON line comes in: `url`, `proxy` (the port), `kind` (page or oembed), `words` (how many characters of its lines),
`seconds`. One goes out: `{"to"}` for a redirect, which is not followed; `{"title", "description", "lines", "offers"}`;
or `{"end"}`: file, nothing, shut, gone or unreachable. A line is what stands together on the page; an offer is a price,
its currency and its stock as the page's own data has them (#1125), for programs and seen by nobody. Core believes none
of it: a page may have got the better of this program.
"""

from __future__ import annotations

import codecs
import http.client
import json
import re
import signal
import ssl
import sys
import unicodedata
import zlib
from collections.abc import Mapping
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit

MAX_SENT = 2 << 20
MAX_UNPACKED = 4 << 20
TITLE = 200
DESCRIPTION = 500
MAX_ADDRESS = 4000  # Core takes no longer ones
HEADERS = {
    "User-Agent": "Klepa",
    "Accept": "text/html, application/json",
    "Accept-Encoding": "gzip",
    "Connection": "close",
}
PAGES = {"", "text/html", "application/xhtml+xml"}
SHUT = {401, 403, 429, 451}  # to programs, or to who is not signed in
GONE = {404, 410}
MAX_LINES = 3000
LINE = 300
MAX_OFFERS = 20
OFFER = 60  # characters of each of its parts
NO_CHARSET = {"idna", "punycode", "undefined", "unicode_escape", "raw_unicode_escape", "utf-7", "mbcs", "oem"}
CHARSET = re.compile(rb"<meta[^>]{0,200}charset\s*=\s*[\"']?([A-Za-z0-9_:-]{1,40})", re.IGNORECASE)

UNSEEN = {"script", "style", "noscript", "template", "nav", "header", "footer", "svg", "select", "textarea"}
NO_BREAK = {"script", "style", "noscript", "template", "svg"}  # what stands around them stands together
EMPTY = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
IN_A_LINE = {
    "a",
    "abbr",
    "b",
    "bdi",
    "bdo",
    "big",
    "cite",
    "code",
    "data",
    "del",
    "dfn",
    "em",
    "font",
    "i",
    "ins",
    "kbd",
    "mark",
    "q",
    "s",
    "samp",
    "small",
    "span",
    "strong",
    "sub",
    "sup",
    "time",
    "u",
    "var",
}
# A browser ends these by itself, where the next one begins; and a paragraph at whatever is no part of a line.
ENDED_BY_THE_NEXT = {"dd", "dt", "li", "option", "p", "td", "th", "tr"}
LISTS = {"dl", "ol", "select", "table", "ul"}
IN_A_PARAGRAPH = IN_A_LINE | EMPTY
ENDS_NO_LINE = IN_A_LINE | NO_BREAK
HIDDEN = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.IGNORECASE)
TITLES = ("og:title", "twitter:title")
DESCRIPTIONS = ("og:description", "twitter:description", "description")
PRICES = ("price", "lowPrice", "highPrice")
METAS = {
    "price": ("product:price:amount", "product:sale_price:amount", "og:price:amount"),
    "lowPrice": (),
    "highPrice": (),
    "currency": ("product:price:currency", "og:price:currency"),
    "stock": ("product:availability", "og:availability"),
}
MICRODATA = {**{name: (name,) for name in PRICES}, "currency": ("priceCurrency",), "stock": ("availability",)}
STRUCK = re.compile(r"strikethrough|listprice|srp$", re.IGNORECASE)  # what it is said to have cost
NOT_ITS_OWN = {  # other things the shop has, and prices of other kinds
    "isAccessoryOrSparePartFor",
    "isConsumableFor",
    "isRelatedTo",
    "isSimilarTo",
    "itemListElement",
    "review",
    "shippingDetails",
}

Answer = dict[str, Any]
Offer = tuple[str, str, str]  # price, currency, stock


class OutOfTime(Exception):
    pass


def ask(url: str, proxy: int, seconds: float) -> tuple[int, http.client.HTTPMessage, bytes]:
    """The status, the headers, and of the body what came in time, MAX_SENT at most. The clock is for the site alone:
    how long the page itself takes to read, Core sees to."""

    def ring(*_: object) -> None:
        raise OutOfTime

    signal.signal(signal.SIGALRM, ring)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    parts = urlsplit(url)
    way: http.client.HTTPConnection
    if parts.scheme == "https":
        way = http.client.HTTPSConnection("127.0.0.1", proxy, context=ssl.create_default_context())
        way.set_tunnel(parts.netloc, 443)
        asked = url.removeprefix(f"https://{parts.netloc}")
    else:
        way = http.client.HTTPConnection("127.0.0.1", proxy)
        asked = url
    way.request("GET", asked, headers=HEADERS)
    answer = way.getresponse()
    body = b""
    try:
        while len(body) < MAX_SENT and (some := answer.read1(1 << 16)):
            body += some
    except (OutOfTime, OSError, http.client.HTTPException):  # what is here is read
        pass
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    return answer.status, answer.headers, body[:MAX_SENT]


def unpacked(body: bytes) -> bytes:
    return zlib.decompressobj(31).decompress(body, MAX_UNPACKED)


def said(url: str, status: int, headers: http.client.HTTPMessage, body: bytes, kind: str, words: int) -> Answer:
    if status in (301, 302, 303, 307, 308) and (to := headers.get("Location")):
        # headers are read as Latin-1, and some sites write their own letters there
        return {"to": urljoin(url, to.encode("latin-1", "replace").decode("utf-8", "replace"))[:MAX_ADDRESS]}
    if status in SHUT:
        return {"end": "shut"}
    if status in GONE:
        return {"end": "gone"}
    if status // 100 != 2:
        return {"end": "unreachable"}
    if kind == "page" and headers.get("Content-Type", "").partition(";")[0].strip().lower() not in PAGES:
        return {"end": "file"}
    packing = headers.get("Content-Encoding", "identity").strip().lower()
    if packing in ("gzip", "x-gzip") and body:
        body = unpacked(body)
    elif packing not in ("identity", "") and body:
        return {"end": "unreachable"}
    return read_oembed(body) if kind == "oembed" else read_page(body, headers.get("Content-Type", ""), words)


# --- a page ---


def read_page(body: bytes, content_type: str, words: int) -> Answer:
    html = decoded(body, content_type)
    if html.rfind("<") > html.rfind(">"):  # cut in the middle of a tag
        html = html[: html.rfind("<")]
    seen = Page(html, words)
    title = first(seen.metas, TITLES) or clean(seen.title)
    return shown(title, first(seen.metas, DESCRIPTIONS), seen.lines, offers_of(seen))


def read_oembed(body: bytes) -> Answer:
    """What a site gives to those who show its posts: who wrote it, and the words."""
    try:
        post = json.loads(body)
    except ValueError:
        return {"end": "file"}
    if not isinstance(post, dict):
        return {"end": "nothing"}

    def told(name: str) -> str:
        return value if isinstance(value := post.get(name), str) else ""

    return shown(clean(told("author_name")), clean(told("title")) or " ".join(Page(told("html"), DESCRIPTION).lines))


def shown(title: str, description: str, lines: list[str] | None = None, offers: list[Offer] | None = None) -> Answer:
    if not (title or description or lines):
        return {"end": "nothing"}
    return {
        "title": title[:TITLE],
        "description": description[:DESCRIPTION],
        "lines": lines or [],
        "offers": offers or [],
    }


# --- its data ---


def offers_of(page: Page) -> list[Offer]:
    """Every price the page's data gives for its own thing, each once; of the first kind of data that gives any."""
    found: dict[Offer, None] = {}
    for text in page.data:
        try:
            _walk(json.loads(text, strict=False), found)
        except (ValueError, RecursionError):
            continue
    return list(found) or _in_metas(page.said, METAS) or _in_metas(page.said, MICRODATA)


def _walk(data: object, found: dict[Offer, None]) -> None:
    left: list[tuple[object, str, str]] = [(data, "", "")]  # with the currency and the stock of the offer it is in
    while left and len(found) < MAX_OFFERS:
        one, currency, stock = left.pop()
        if isinstance(one, list):
            left += [(part, currency, stock) for part in reversed(one)]
        if not isinstance(one, dict) or STRUCK.search(_said(one.get("priceType"))):
            continue
        currency, stock = _said(one.get("priceCurrency")) or currency, _said(one.get("availability")) or stock
        prices = _prices({name: _said(one.get(name)) for name in PRICES})
        for price in prices:
            found[price, currency, stock] = None
        passed = NOT_ITS_OWN | {"priceSpecification"} if prices else NOT_ITS_OWN
        left += [(part, currency, stock) for name, part in reversed(one.items()) if name not in passed]


def _prices(said: dict[str, str]) -> list[str]:
    """A lowest or a highest price alone is none: it is that of many shops, or of many sizes."""
    there = list(dict.fromkeys(price for price in said.values() if price))
    alone = not said["price"] and not (said["lowPrice"] and said["highPrice"])
    return [f"from {price}"[:OFFER] for price in there] if alone else there


def _said(value: object) -> str:
    return clean(str(value))[:OFFER] if isinstance(value, (str, int, float)) and not isinstance(value, bool) else ""


def _in_metas(said: list[tuple[str, str]], names: Mapping[str, tuple[str, ...]]) -> list[Offer]:
    found: dict[str, list[str]] = {name: [value for one, value in said if one in of] for name, of in names.items()}
    low, high = found["lowPrice"], found["highPrice"]
    prices = dict.fromkeys(
        [*found["price"], *low, *high] if found["price"] or (low and high) else [f"from {one}" for one in low + high]
    )
    if not prices and not found["stock"]:
        return []
    currency, stock = next(iter(found["currency"]), ""), next(iter(found["stock"]), "")
    return [(price[:OFFER], currency, stock) for price in prices or [""]][:MAX_OFFERS]


# --- its words ---


def first(metas: dict[str, str], names: tuple[str, ...]) -> str:
    return next((metas[name] for name in names if metas.get(name)), "")


def clean(text: str) -> str:
    """One line, without control and direction characters."""
    return "".join(char for char in " ".join(text.split()) if not unicodedata.category(char).startswith("C"))


def decoded(body: bytes, content_type: str) -> str:
    for mark, charset in (
        (codecs.BOM_UTF8, "utf-8-sig"),
        (codecs.BOM_UTF16_LE, "utf-16"),
        (codecs.BOM_UTF16_BE, "utf-16"),
    ):
        if body.startswith(mark):
            return body.decode(charset, "replace")
    _, _, named = content_type.lower().partition("charset=")
    in_page = CHARSET.search(body[:4096])
    for name in (named.partition(";")[0].strip(" \"'"), in_page[1].decode() if in_page else ""):
        if (found := known(name)) is not None:
            return body.decode(found, "replace")
    try:
        return codecs.getincrementaldecoder("utf-8")().decode(body)  # it may be cut in the middle of a letter
    except UnicodeDecodeError:
        return body.decode("cp1251", "replace")


def known(name: str) -> str | None:
    try:
        found = codecs.lookup(name)
        "".encode(found.name)  # Python's own that make no text of bytes are refused here
    except (LookupError, ValueError):
        return None
    if found.name in NO_CHARSET:
        return None
    if found.name.startswith("utf-16"):  # it could not have been read this far
        return "utf-8"
    return "cp1252" if found.name in ("iso8859-1", "ascii") else found.name  # as every browser does


class Page(HTMLParser):
    """The title, the metas, the lines a reader would see, as far as plain HTML shows them, and the data beside them.
    `most`: how many characters of its lines are read."""

    def __init__(self, html: str, most: int) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.metas: dict[str, str] = {}
        self.lines: list[str] = []
        self.data: list[str] = []  # each of its JSON-LD scripts
        self.said: list[tuple[str, str]] = []  # what its metas and microdata say of a price
        self._left = most
        self._line: list[str] = []
        self._in_title = self._in_data = False
        self._unseen: tuple[str, int] | None = None  # the element that hides, and how many of its name are open
        self._holds_a_list = False  # it does, so the next of its name may be a part of it
        self.feed(html)
        self.close()
        self._ends()

    def _ends(self) -> None:
        """A line does: what came of it since the last one is kept, cut between words where it is long."""
        line, self._line, at = clean("".join(self._line)), [], 0
        while at < len(line) and self._left > 0 and len(self.lines) < MAX_LINES:
            most = min(LINE, self._left)
            end = at + most
            if end < len(line) and most == LINE and (space := line.rfind(" ", at, end + 1)) > at:
                end = space
            self.lines.append(line[at:end])
            self._left -= len(self.lines[-1])
            at = end + (line[end : end + 1] == " ")

    def _told(self, tag: str, has: dict[str, str]) -> None:
        """What is there for programs, hidden or not. A price that stands in the text alone is told as a "?": it is not
        read, and one of a thing beside it must not pass for the only one."""
        if tag not in ("meta", "script") and "itemprop" not in has:
            return
        name, value = (has.get("property") or has.get("name") or "").lower(), clean(has.get("content", ""))
        if tag == "script":
            self._in_data = has.get("type", "").partition(";")[0].strip().lower() == "application/ld+json"
            if self._in_data:
                self.data.append("")
        if tag == "meta" and value and name.startswith(("product:", "og:")):
            self.said.append((name, value[:OFFER]))
        for one in has.get("itemprop", "").split():
            if one == "availability":
                value = value or clean(has.get("href", ""))
            if value or one in PRICES:
                self.said.append((one, value[:OFFER] or "?"))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        has = {name: value or "" for name, value in attrs}
        self._told(tag, has)
        if self._unseen is not None:
            name, open_ = self._unseen
            self._holds_a_list = self._holds_a_list or tag in LISTS
            ends = (tag == name in ENDED_BY_THE_NEXT and not self._holds_a_list) or (
                name == "p" and tag not in IN_A_PARAGRAPH
            )
            self._unseen = None if ends else (name, open_ + (tag == name))
            if not ends:
                return
        if tag == "meta":
            name = (has.get("property") or has.get("name") or "").lower()
            if content := clean(has.get("content", "")):
                self.metas.setdefault(name, content)
        elif tag == "title":
            self._in_title = not self.title
        elif tag in ("br", "hr"):
            self._ends()
        elif tag in EMPTY:
            self._line.append(" ")
        else:
            if tag not in ENDS_NO_LINE:
                self._ends()
            if (
                tag in UNSEEN
                or "hidden" in has
                or has.get("aria-hidden", "").lower() == "true"
                or HIDDEN.search(has.get("style", ""))
            ):
                self._unseen, self._holds_a_list = (tag, 1), False

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in EMPTY:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._in_data = False
        if self._unseen is not None:
            name, open_ = self._unseen
            if tag == name:
                self._unseen = (name, open_ - 1) if open_ > 1 else None
        elif tag == "title":
            self._in_title = False
        elif tag not in IN_A_LINE:
            self._ends()

    def handle_data(self, data: str) -> None:
        if self._in_data:
            self.data[-1] += data
        elif self._in_title:
            self.title += data
        elif self._unseen is None:
            self._line.append(data)


def main() -> None:
    answer: Any
    try:
        order = json.loads(sys.stdin.buffer.readline())
        url = order["url"]
        answer = said(url, *ask(url, order["proxy"], order["seconds"]), order["kind"], order["words"])
    except Exception:  # whatever it was, its words may hold the address
        answer = {"end": "unreachable"}
    sys.stdout.buffer.write(json.dumps(answer, ensure_ascii=False).encode("utf-8", "replace") + b"\n")


if __name__ == "__main__":
    main()
