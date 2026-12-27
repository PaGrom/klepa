"""Asks one site for one page and says what stands on it (#737).

Core runs this file in the sandbox its modules run in, `python -I -B page.py`, once for each request. It has nothing but
the standard library, a folder thrown away afterwards, and one way out: Core's proxy, which lets it reach one host.

One JSON line comes in: `url`, `proxy` (the port), `kind` (page or oembed), `words` (how many characters of the text),
`seconds`. One goes out: `{"to"}` for a redirect, which is not followed; `{"title", "description", "text"}`; or
`{"end"}`: file, nothing or unreachable. Core believes none of it: a page may have got the better of this program.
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
SHOWN_TO_SOME = {401, 403, 404, 410, 429, 451}  # to who is signed in, or to nobody any more
NO_CHARSET = {"idna", "punycode", "undefined", "unicode_escape", "raw_unicode_escape", "utf-7", "mbcs", "oem"}
CHARSET = re.compile(rb"<meta[^>]{0,200}charset\s*=\s*[\"']?([A-Za-z0-9_:-]{1,40})", re.IGNORECASE)

UNSEEN = {"script", "style", "noscript", "template", "nav", "header", "footer", "svg", "select", "button", "textarea"}
EMPTY = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
IN_A_LINE = {
    "a",
    "abbr",
    "b",
    "bdi",
    "code",
    "em",
    "font",
    "i",
    "mark",
    "s",
    "small",
    "span",
    "strong",
    "sub",
    "sup",
    "u",
}
# A browser ends these by itself, where the next one begins; and a paragraph at whatever is no part of a line.
ENDED_BY_THE_NEXT = {"dd", "dt", "li", "option", "p", "td", "th", "tr"}
LISTS = {"dl", "ol", "select", "table", "ul"}
HIDDEN = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.IGNORECASE)
TITLES = ("og:title", "twitter:title")
DESCRIPTIONS = ("og:description", "twitter:description", "description")

Answer = dict[str, str]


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
    if status in SHOWN_TO_SOME:
        return {"end": "nothing"}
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
    seen = Page(html)
    title = first(seen.metas, TITLES) or clean(seen.title)
    return shown(title, first(seen.metas, DESCRIPTIONS), clean("".join(seen.words))[:words])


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

    return shown(clean(told("author_name")), clean(told("title")) or clean("".join(Page(told("html")).words)), "")


def shown(title: str, description: str, text: str) -> Answer:
    if not (title or description or text):
        return {"end": "nothing"}
    return {"title": title[:TITLE], "description": description[:DESCRIPTION], "text": text}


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
    """The title, the metas and the words a reader would see, as far as plain HTML shows it."""

    def __init__(self, html: str) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.metas: dict[str, str] = {}
        self.words: list[str] = []
        self._in_title = False
        self._unseen: tuple[str, int] | None = None  # the element that hides, and how many of its name are open
        self._holds_a_list = False  # it does, so the next of its name may be a part of it
        self.feed(html)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._unseen is not None:
            name, open_ = self._unseen
            self._holds_a_list = self._holds_a_list or tag in LISTS
            ends = (tag == name in ENDED_BY_THE_NEXT and not self._holds_a_list) or (
                name == "p" and tag not in IN_A_LINE | EMPTY
            )
            self._unseen = None if ends else (name, open_ + (tag == name))
            if not ends:
                return
        has = {name: value or "" for name, value in attrs}
        if tag == "meta":
            name = (has.get("property") or has.get("name") or "").lower()
            if content := clean(has.get("content", "")):
                self.metas.setdefault(name, content)
        elif tag == "title":
            self._in_title = not self.title
        elif tag in EMPTY:
            self.words.append(" ")
        elif (
            tag in UNSEEN
            or "hidden" in has
            or has.get("aria-hidden", "").lower() == "true"
            or HIDDEN.search(has.get("style", ""))
        ):
            self._unseen, self._holds_a_list = (tag, 1), False
        elif tag not in IN_A_LINE:
            self.words.append(" ")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in EMPTY:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if self._unseen is not None:
            name, open_ = self._unseen
            if tag == name:
                self._unseen = (name, open_ - 1) if open_ > 1 else None
        elif tag == "title":
            self._in_title = False
        elif tag not in IN_A_LINE:
            self.words.append(" ")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        elif self._unseen is None:
            self.words.append(data)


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
