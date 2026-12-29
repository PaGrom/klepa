"""What is in a mail, as plain text: its headers, its parts, its HTML. A stranger wrote all of it, so nothing here takes
it at its word: what does not read is left out or replaced, and nothing goes deeper or longer than its limit."""

import base64
import quopri
import re
import unicodedata
from dataclasses import dataclass, field
from email.parser import HeaderParser
from email.utils import getaddresses
from html.parser import HTMLParser
from typing import Any, ClassVar
from urllib.parse import unquote_to_bytes

MOST_DEPTH = 50
MOST_NAMED = 3  # receivers in one line
WORD = re.compile(r"=\?([^?\s]{1,60})\?([bBqQ])\?([^?\r\n]*)\?=")
TOKEN = re.compile(rb'\s*(?:(\()|(\))|"((?:[^"\\]|\\.)*)"|([^\s()"\[]+(?:\[[^\]]*\](?:<\d+>)?)?))', re.DOTALL)
NO_CHARSET = {"punycode", "idna", "undefined", "unicode_escape", "raw_unicode_escape"}  # Python has them, no mail does


LETTER = ("text/plain", "text/html")


class Unreadable(Exception):
    """A server's answer or a mail that is no such thing."""


# --- letters ---


def decoded(data: bytes, charset: str | None) -> str:
    """In its own charset if it is in it, else in UTF-8, else with a mark for each letter that does not read."""
    known = _known(charset)
    for name in (known, "utf-8"):
        if name is not None:
            try:
                return data.decode(name)
            except ValueError:
                pass
    try:
        return data.decode(known or "utf-8", "replace")
    except ValueError:  # Python has charsets that replace nothing
        return data.decode("utf-8", "replace")


def _known(charset: str | None) -> str | None:
    name = (charset or "utf-8").strip().lower().replace("-", "_")
    if not re.fullmatch(r"[a-z0-9_.:]{1,40}", name):
        return None
    try:
        b"a".decode(name)
    except LookupError:
        return None
    except ValueError:  # one of two bytes a letter
        pass
    return None if name in NO_CHARSET else name


def unbase64(data: bytes) -> bytes:
    """As much of it as there is: a mail may be cut anywhere."""
    data = re.sub(rb"[^A-Za-z0-9+/]", b"", data)
    data = data[: len(data) - 1] if len(data) % 4 == 1 else data
    return base64.b64decode(data + b"=" * (-len(data) % 4))


def one_line(text: str, most: int = 200) -> str:
    """With no line break, control character or change of direction in it."""
    kept = []
    for char in text:
        kind = unicodedata.category(char)
        if kind in ("Cc", "Zl", "Zp"):
            kept.append(" ")
        elif kind not in ("Cf", "Cn", "Co", "Cs") or char == "\u200d":
            kept.append(char)
    line = " ".join("".join(kept).split())
    return line if len(line) <= most else line[: most - 1] + "…"


def tidy(text: str) -> str:
    """Lines as they were, with at most one empty line in a row."""
    lines = [one_line(line, len(line) + 1) for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip("\n")


# --- headers ---


def words(value: str) -> str:
    """With its encoded words read. Two of one charset are joined first: some mailers cut a letter between them."""
    value = re.sub(r"\?=\s+=\?", "?==?", value)
    found: list[Any] = []
    at = 0
    for match in WORD.finditer(value):
        if match.start() > at:
            found.append(value[at : match.start()])
        at = match.end()
        said = match[3].encode("ascii", "replace")
        data = unbase64(said) if match[2] in "bB" else quopri.decodestring(said, header=True)
        charset = match[1].split("*")[0].lower()
        if found and isinstance(found[-1], tuple) and found[-1][0] == charset:
            found[-1] = (charset, found[-1][1] + data)
        else:
            found.append((charset, data))
    found.append(value[at:])
    return "".join(one if isinstance(one, str) else decoded(one[1], one[0]) for one in found)


def headers(raw: bytes) -> dict[str, str]:
    """Each header once, its first, and not yet decoded."""
    message = HeaderParser().parsestr(decoded(raw, None))
    found: dict[str, str] = {}
    for name, value in message.items():
        found.setdefault(name.lower(), re.sub(r"[\r\n]+", "", str(value)))
    return found


def people(value: str) -> str:
    """Names with their addresses. A name cannot pass for an address: it has no < or >."""
    found = []
    try:
        everyone = [one for one in getaddresses([value], strict=False) if one[1]]
    except (RecursionError, ValueError, IndexError):  # a header made to break its reader
        everyone = []
    for name, address in everyone[:MOST_NAMED]:
        shown = one_line(re.sub("[<>]", "", words(name)), 80)
        address = one_line(address, 100)
        found.append(f"{shown} <{address}>" if shown else address)
    if len(everyone) > MOST_NAMED:
        found.append(f"and {len(everyone) - MOST_NAMED} more")
    return ", ".join(found) or one_line(words(value)) or "unknown"


def sender(value: str) -> str:
    """The address of who a mail names as its writer, "" when there is none that is one."""
    try:
        found = [address for _, address in getaddresses([value], strict=False) if address]
    except (RecursionError, ValueError, IndexError):
        return ""
    return found[0].lower() if found and re.fullmatch(r"[^\s@<>\"',;|]+@[^\s@<>\"',;|]+", found[0]) else ""


# --- what IMAP says ---


def parse(data: list[Any]) -> list[Any]:
    """An answer as imaplib gives it, in lists: its words are bytes, and NIL is None."""
    stack: list[list[Any]] = [[]]
    for item in data:
        head, literal = item if isinstance(item, tuple) else (item or b"", None)
        if literal is not None:
            head = re.sub(rb"\{\d+\}$", b"", head)
        at = 0
        while match := TOKEN.match(head, at):
            at = match.end()
            if match[1]:
                if len(stack) > MOST_DEPTH:
                    raise Unreadable
                stack[-1].append([])
                stack.append(stack[-1][-1])
            elif match[2]:
                stack.pop()
                if not stack:
                    raise Unreadable
            elif match[3] is not None:
                stack[-1].append(re.sub(rb"\\(.)", rb"\1", match[3]))
            else:
                stack[-1].append(None if match[4].upper() == b"NIL" else match[4])
        if head[at:].strip():
            raise Unreadable
        if literal is not None:
            stack[-1].append(literal)
    if len(stack) != 1:
        raise Unreadable
    return stack[0]


# --- a mail's parts ---


@dataclass
class Part:
    number: str
    kind: str
    charset: str | None = None
    encoding: str = "7bit"
    size: int = 0
    name: str = ""
    attached: bool = False
    parts: list["Part"] = field(default_factory=list)

    def leaves(self) -> list["Part"]:
        return [leaf for part in self.parts for leaf in part.leaves()] if self.parts else [self]

    def to_read(self) -> list["Part"]:
        """The parts that are the letter. Of several ways to say the same, the plain one, unless it is empty."""
        if not self.parts:
            readable = self.kind in LETTER and not self.attached and self.size > 2
            return [self] if readable else []
        ways = [way for part in self.parts if (way := part.to_read())]
        if self.kind != "multipart/alternative":
            return [part for way in ways for part in way]
        return next((way for way in ways if all(part.kind == "text/plain" for part in way)), ways[-1] if ways else [])


def structure(tree: Any, number: str = "") -> Part:
    if not isinstance(tree, list) or not tree:
        raise Unreadable
    if isinstance(tree[0], list):
        inner = [one for one in tree if isinstance(one, list)]
        first = next((at for at, one in enumerate(tree) if not isinstance(one, list)), len(tree))
        sub = _word(tree[first]) if first < len(tree) else "mixed"
        parts = [structure(one, f"{number}{at}.") for at, one in enumerate(inner[:first], 1)]
        return Part(number, f"multipart/{sub}", parts=parts)
    if len(tree) < 7:
        raise Unreadable
    given = _pairs(tree[2])
    kind, size = f"{_word(tree[0])}/{_word(tree[1])}", _word(tree[6])
    where = next(
        (
            one
            for one in tree[7:]
            if isinstance(one, list) and len(one) > 1 and _word(one[0]) in ("attachment", "inline")
            and not isinstance(one[1], bytes)
        ),
        [b"", None],
    )  # fmt: skip
    name = _named(_pairs(where[1]), "filename") or _named(given, "name")
    charset = given.get("charset")
    return Part(
        number.removesuffix(".") or "1",
        kind,
        charset=None if charset is None else charset.decode("ascii", "replace"),
        encoding=_word(tree[5]),
        size=int(size) if size.isascii() and size.isdigit() else 0,
        name=name,
        attached=_word(where[0]) == "attachment" or bool(name and (where[0] or kind not in LETTER)),
    )


def _word(value: Any) -> str:
    return value.decode("ascii", "replace").lower() if isinstance(value, bytes) else ""


def _pairs(value: Any) -> dict[str, bytes]:
    pairs = zip(value[::2], value[1::2], strict=False) if isinstance(value, list) else ()
    return {_word(name): said for name, said in pairs if isinstance(said, bytes)}


def _named(given: dict[str, bytes], key: str) -> str:
    """A file's name in any of the ways a mail may give it (RFC 2231): in one piece or several, encoded or not."""
    pieces = [given[one] for one in (f"{key}*", key) if one in given][:1]
    encoded = f"{key}*" in given
    if not pieces:
        for at in range(20):
            one = next((one for one in (f"{key}*{at}*", f"{key}*{at}") if one in given), None)
            if one is None:
                break
            encoded = encoded or one.endswith("*")
            pieces.append(given[one])
    whole = b"".join(pieces)
    if encoded and whole.count(b"'") >= 2:
        charset, _, value = whole.split(b"'", 2)
        return file_name(decoded(unquote_to_bytes(value), charset.decode("ascii", "replace")))
    return file_name(words(decoded(whole, None)))


def file_name(text: str, most: int = 60) -> str:
    """A long one is cut before its ending, by which people and Klepa tell what the file is."""
    line = one_line(text, len(text) + 1)
    stem, dot, ending = line.rpartition(".")
    if len(line) > most and stem and len(ending) <= 10:
        return f"{stem[: most - len(ending) - 2]}\u2026{dot}{ending}"
    return one_line(line, most)


def unencoded(part: Part, data: bytes) -> bytes:
    if part.encoding == "base64":
        return unbase64(data)
    return quopri.decodestring(data) if part.encoding == "quoted-printable" else data


def body(part: Part, data: bytes) -> str:
    text = decoded(unencoded(part, data), part.charset)
    return tidy(from_html(text) if part.kind == "text/html" else text)


# --- HTML ---


class _Reader(HTMLParser):
    unseen: ClassVar = {"script", "style", "title"}
    breaks: ClassVar = {
        "br": "\n", "tr": "\n", "li": "\n", "div": "\n", "table": "\n", "p": "\n\n", "blockquote": "\n\n", "ul": "\n",
        "ol": "\n", "hr": "\n", "h1": "\n\n", "h2": "\n\n", "h3": "\n\n", "h4": "\n\n", "td": " ", "th": " ",
    }  # fmt: skip

    def __init__(self) -> None:
        super().__init__()
        self.found: list[str] = []
        self.skipping = ""
        self.link: tuple[str, int] | None = None  # where it leads, and where in `found` its words begin

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.unseen:
            self.skipping = tag
        elif tag == "body":
            self.skipping = ""
        elif tag == "a":
            self.link = (dict(attrs).get("href") or "", len(self.found))
        self.found.append(self.breaks.get(tag, ""))

    def handle_endtag(self, tag: str) -> None:
        if tag == self.skipping:
            self.skipping = ""
        if tag == "a" and self.link is not None:
            where, at = self.link[0].strip(), self.link[1]
            self.link = None
            said = "".join(self.found[at:]).strip()
            if said and said != where and re.match(r"(?i)https?://|mailto:", where):
                self.found.append(f" <{one_line(where, 500)}>")
        self.found.append(self.breaks.get(tag, "") if tag != "br" else "")

    def handle_data(self, data: str) -> None:
        if not self.skipping:
            self.found.append(re.sub(r"\s+", " ", data))


def from_html(text: str) -> str:
    """The words of a page and where its links really lead. What only a style hides stays: it is data like the rest."""
    reader = _Reader()
    reader.feed(text)
    reader.close()
    return "".join(reader.found)
