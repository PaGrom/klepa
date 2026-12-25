"""Which addresses Klepa may open (#737): asked before the first request and again at each redirect.

Two things are never opened: what is no ordinary public web address, and a link made for one person or one use, since
to open that may confirm, join or unsubscribe. The second cannot be known for sure. The rule was measured on public
addresses: it refuses some two in a hundred ordinary ones, a sign-in page or an article about a reset for instance.
"""

from __future__ import annotations

import re
import string
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import pairwise
from urllib.parse import quote, unquote, unquote_plus, urlsplit

MAX_CHARS = 2000
_PORTS = {"http": 80, "https": 443}
_NOT_PUBLIC = ("local", "localhost", "internal", "home.arpa", "onion")
_LABEL = re.compile(r"(?!-)[a-z0-9_-]{1,63}(?<!-)")
_NUMBER = re.compile(r"[0-9]+|0x[0-9a-f]*")  # a last label like this makes an IP address of the name
# Python knows the names of 2003 only, where these four become others or vanish; a browser would go elsewhere.
_READ_TWO_WAYS = re.compile("[\u00df\u03c2\u200c\u200d]")

# What a share adds to an address. It is taken off and not sent.
_MARKS = re.compile(
    r"utm_.*|igsh|igshid|si|fbclid|gclid|yclid|ref|ref_|ref_src|mc_cid|mc_eid|feature|share_id|unique_share_id"
    r"|source_impression_id|pvs"
)
# Of one site alone: elsewhere they may mean something.
_YOUTUBE = {"list", "index", "pp", "ab_channel"}
_X = {"s", "t"}
_SITE_MARKS = {
    "youtube.com": _YOUTUBE,
    "m.youtube.com": _YOUTUBE,
    "music.youtube.com": _YOUTUBE,
    "youtu.be": _YOUTUBE,
    "x.com": _X,
    "twitter.com": _X,
    "mobile.twitter.com": _X,
    "threads.net": {"xmt", "slof"},
    "threads.com": {"xmt", "slof"},
    "linkedin.com": {"rcm"},
}

# Words that hardly stand in an ordinary address: refused as a part of a step of the path, of a parameter's name, or
# of a short value. The last ones are Serbian and Russian in Latin letters.
_RARE = {
    "reset",
    "password",
    "verify",
    "verification",
    "verified",
    "validate",
    "confirm",
    "confirmation",
    "confirmed",
    "activate",
    "activation",
    "invite",
    "invitation",
    "unsubscribe",
    "unsub",
    "optout",
    "login",
    "signin",
    "oauth",
    "token",
    "otp",
    "recover",
    "recovery",
    "forgot",
    "approve",
    "accept",
    "potvrda",
    "potvrdi",
    "aktivacija",
    "odjava",
    "lozinka",
    "podtverzhdenie",
    "otpiska",
    "otpisatsya",
    "vosstanovlenie",
    "priglashenie",
    "oplata",
    "parol",
}
_JOINED = {"unsubscribe", "optout", "signin", "resetpassword", "confirmemail"}  # also as two neighbours: sign-in
# Words that do ("key lime pie"): only as a whole step or a whole parameter's name.
_WHOLE = {
    "magic",
    "magic-link",
    "magiclink",
    "key",
    "code",
    "sig",
    "signature",
    "auth",
    "session",
    "join",
    "pay",
    "payment",
    "cancel",
    "delete",
    "rsvp",
    "manage-subscription",
    "remove",
    "leave",
    "refund",
    "extend",
    "email-preferences",
}
_WHOLE_STEP = _WHOLE | {"checkout"}  # as a parameter it is the day one leaves a hotel
_INVITATIONS = {
    "chat.whatsapp.com",
    "discord.gg",
    "zoom.us",
    "meet.google.com",
    "teams.microsoft.com",
    "teams.live.com",
    "meet.jit.si",
    "join.skype.com",
    "invite.viber.com",
}
_TELEGRAM = {"t.me", "telegram.me"}

_UUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", re.IGNORECASE)
_TURN = re.compile(r"(?<=[a-z])(?=[A-Z0-9])|(?<=[0-9])(?=[A-Za-z])|(?<=[A-Z])(?=[0-9])")
_COUNTRY = r"(?:com|[a-z]{2}|com?\.[a-z]{2})"
# Where a long random part is ordinary.
_LONG_IDS = re.compile(
    rf"(?:maps\.)?google\.{_COUNTRY}/maps/(?:place|dir|search)/|yandex\.(?:ru|com)/maps/"
    rf"|(?:[a-z]+\.)?airbnb\.{_COUNTRY}/rooms/|rutube\.ru/video/"
    r"|open\.spotify\.com/(?:[a-z-]+/)?(?:track|album|playlist|artist|episode|show)/"
)


_FACEBOOK_POST = re.compile(r"pfbid[A-Za-z0-9]+")  # this one part, not the address it stands in


@dataclass(frozen=True)
class Address:
    """`url` is what is sent: no marks of a share, no fragment, ASCII alone."""

    scheme: str
    host: str
    port: int
    url: str

    def __repr__(self) -> str:  # logs and exceptions show it
        return "Address()"


def read(url: str) -> Address | None:
    """None when it is no ordinary public web address. It never raises: an exception would name the address."""
    if len(url) > MAX_CHARS or "\\" in url or any(not char.isprintable() or char.isspace() for char in url):
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
        host = _host(parts.hostname or "")
    except ValueError:  # UnicodeError is one
        return None
    if host is None or "@" in parts.netloc or parts.scheme not in _PORTS:
        return None
    if port not in (None, _PORTS[parts.scheme]):
        return None
    marks = _SITE_MARKS.get(host.removeprefix("www."), set())
    kept = [
        pair
        for pair in parts.query.split("&")
        if not _MARKS.fullmatch(name := unquote_plus(pair.partition("=")[0]).lower()) and name not in marks
    ]
    query = "&".join(kept)
    path = _ascii(parts.path or "/") + (f"?{_ascii(query)}" if query else "")
    return Address(parts.scheme, host, _PORTS[parts.scheme], f"{parts.scheme}://{host}{path}")


def _host(name: str) -> str | None:
    if _READ_TWO_WAYS.search(name):
        return None
    host = name.encode("idna").decode("ascii").lower().removesuffix(".")
    labels = host.split(".")
    if len(labels) < 2 or len(host) > 253 or not all(map(_LABEL.fullmatch, labels)) or _NUMBER.fullmatch(labels[-1]):
        return None
    return None if f".{host}".endswith(tuple(f".{end}" for end in _NOT_PUBLIC)) else host


def _ascii(text: str) -> str:
    return quote(text, safe=string.punctuation)


def one_time(address: Address) -> bool:
    """Whether it looks like a link for one person or one use: a reset, an invitation, a payment."""
    parts = urlsplit(address.url)
    host = address.host.removeprefix("www.")
    steps = [step for step in re.split("[/;]", unquote(parts.path)) if step]
    pairs = [pair.partition("=") for pair in parts.query.split("&") if pair]
    names = [unquote_plus(name) for name, _, _ in pairs]
    values = [unquote_plus(value) for _, _, value in pairs]
    if any(host == known or host.endswith(f".{known}") for known in _INVITATIONS):
        return True
    if host in _TELEGRAM and (
        (steps and (steps[0].startswith("+") or steps[0].lower() in ("joinchat", "c", "addlist")))
        or any(name.lower() in ("start", "startapp", "startgroup") for name in names)
    ):
        return True
    if any(map(_says_so, [*steps, *names])):
        return True
    if any(step.lower() in _WHOLE_STEP for step in steps) or any(name.lower() in _WHOLE for name in names):
        return True
    if any(len(value) <= 40 and " " not in value and len(_words(value)) <= 3 and _says_so(value) for value in values):
        return True
    if _LONG_IDS.match(host + parts.path):
        return False
    posts = host == "facebook.com" or host.endswith(".facebook.com")
    return any(_random(part) for part in [*steps, *values] if not (posts and _FACEBOOK_POST.fullmatch(part)))


def _words(text: str) -> list[str]:
    split = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "-", text)
    return [word.lower() for word in re.split(r"[\W_]+", split) if word]


def _says_so(text: str) -> bool:
    words = _words(text)
    if any(word in _RARE or word in _JOINED or "unsubscribe" in word for word in words):
        return True
    return len(words) <= 3 and any(first + second in _JOINED for first, second in pairwise(words))


def _random(text: str) -> bool:
    return bool(_UUID.search(text)) or any(_runs(text))


def _runs(text: str) -> Iterator[bool]:
    """A token turns between small and capital letters and digits all the time, a title hardly."""
    for run in re.findall(r"[A-Za-z0-9]{20,}", text):
        yield bool(re.search("[0-9]", run) and re.search("[A-Za-z]", run))
    for run in re.findall(r"[A-Za-z0-9_-]{24,}", text):
        yield bool(re.search("[a-z]", run) and re.search("[A-Z]", run)) and len(_TURN.findall(run)) >= 6
