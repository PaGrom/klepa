"""Who sent a mail (#986). Its From line is written by whoever sent it, so it counts for nothing alone. The mail service
that took the mail in says what it could check (RFC 8601, `Authentication-Results`), on top of what came with it. A
sender is known here only when that service is one whose name in this header is documented, and vouches for the very
domain of From. In every doubt there is no sender: then Klepa asks, and remembers nothing."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from email import policy
from email.errors import HeaderParseError
from email.header import decode_header, make_header
from email.message import Message
from email.parser import HeaderParser
from email.utils import getaddresses

# The mailbox's IMAP server, and the name its service writes first into the header. Yandex, iCloud and Mail.ru write one
# too, but no page of theirs says how, and a wrong guess would let a sender vouch for themselves.
VOUCHES: Mapping[str, str] = {"imap.gmail.com": "mx.google.com"}
# Gmail's own, on what it fetched from another mailbox of theirs: what stands on top there may be the sender's (#1151)
FETCHED = "X-Gmail-Fetch-Info"
MOST_FROM = 998  # a line of a mail (RFC 5322); Python's parser goes a level deeper with every colon of a longer one
# no "/", "?" or "#", which a mail address may have: it stands in Klepa's question, and must not read as a link there
_LOCAL = re.compile(r"[a-z0-9.!$%&'*+=^_`{|}~-]{1,64}")
_DOMAIN = re.compile(r"(?=.{4,253}$)(?:[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}")


@dataclass(frozen=True)
class Letter:
    message_id: str
    sender: str | None  # vouched for: the whole address, in lower case
    address: str  # of From, as written; "" when there is not exactly one
    display: str  # the name written there: anybody's words, as the subject is
    subject: str


def letter(headers: str, host: str) -> Letter:
    """`headers`: as the mail module hands them over, in the mail's own order; `host`: the mailbox's server."""
    try:
        head = HeaderParser(policy=policy.compat32).parsestr(headers)
        written = [str(one) for one in head.get_all("From", [])]
        named = getaddresses(written) if len(written) == 1 and len(written[0]) <= MOST_FROM else []
    except (HeaderParseError, ValueError, IndexError, RecursionError):
        return Letter("", None, "", "", "")
    display, address = named[0] if len(named) == 1 else ("", "")
    sender = None
    if written and "@" in address and written[0].count("<") <= 1:
        sender = _vouched(head, address, host)
    return Letter(_plain(head.get("Message-ID")), sender, address, _decoded(display), _decoded(head.get("Subject")))


def _vouched(head: Message, address: str, host: str) -> str | None:
    local, _, domain = address.lower().rpartition("@")
    known, own = _ascii(domain), VOUCHES.get(host)
    results = head.get_all("Authentication-Results", [])
    if head.get(FETCHED) is not None:
        return None
    if own is None or known is None or not results or not _LOCAL.fullmatch(local):
        return None
    text = _without_comments(str(results[0]))
    if text is None:
        return None
    service, *checks = text.split(";")
    if service.split()[:1] != [own]:
        return None
    return f"{local}@{known}" if any(_passes(check, known) for check in checks) else None


def _passes(check: str, domain: str) -> bool:
    method, *properties = check.lower().split() or [""]
    said = dict(one.split("=", 1) for one in properties if "=" in one)
    if method == "dmarc=pass":
        return _ascii(said.get("header.from", "")) == domain
    if method == "dkim=pass":
        signer = said.get("header.d") or said.get("header.i", "").rpartition("@")[2]
        return _ascii(signer) == domain
    return False


def _without_comments(value: str) -> str | None:
    """None when it cannot be read for sure: the service repeats there what the sender chose, and a quotation or a
    parenthesis of theirs could make one check look like another."""
    if '"' in value or "\\" in value:
        return None
    text, depth = [], 0
    for char in value:
        depth += (char == "(") - (char == ")")
        if depth < 0:
            return None
        if depth == 0:
            text.append(" " if char == ")" else char)
    return "".join(text) if depth == 0 else None


def _ascii(domain: str) -> str | None:
    try:
        found = domain.strip().rstrip(".").encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None
    return found if _DOMAIN.fullmatch(found) else None


def _decoded(value: object) -> str:
    text = _plain(value)
    try:
        return _plain(make_header(decode_header(text)))
    except (HeaderParseError, LookupError, ValueError):  # it stays as it was written
        return text


def _plain(value: object) -> str:
    return " ".join(str(value or "").split())
