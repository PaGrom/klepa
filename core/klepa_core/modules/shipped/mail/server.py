"""Finds and reads the mails of one person: an MCP server on stdin and stdout, with Python's own library only. It
changes nothing in the mailbox, and keeps nothing but one file of a mail, which Klepa asked for and takes away at once.
She gives it the mail server the person said yes to, the name to sign in by, the password and the port that leads
there, by KLEPA_SERVER, KLEPA_LOGIN, KLEPA_APP_PASSWORD and KLEPA_FORWARD, and a folder of its own by PLUGIN_DATA."""

import imaplib
import json
import os
import re
import signal
import sys
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # python -I leaves it out

from mail_box import Box, Failed, SignInRefused
from mail_text import (
    LETTER,
    Part,
    Unreadable,
    body,
    decoded,
    headers,
    one_line,
    people,
    sender,
    structure,
    unencoded,
    words,
)

SECONDS = 12  # for all of a call: Klepa waits 20, the start of the process among them
FILE_SECONDS = 36  # for a file: Klepa waits 42, the start of the process among them
PART_CHARS = 10_000
MOST_BYTES = 1 << 20
MOST_TEXTS = 20
MOST_LOOKED = 500  # of what is new, to leave out what they wrote themselves and to know the newsletters
MOST_FILES = 8
MOST_FILE = 10 << 20
PIECE = 1 << 20
HEAD = "UID FLAGS INTERNALDATE BODY.PEEK[HEADER.FIELDS ({})]<0.16384>"
ID = re.compile(r"([0-9]{1,10})\.([0-9]{1,10})")
LETTERS = "BODY.PEEK[HEADER.FIELDS (LIST-UNSUBSCRIBE)]<0.64>"
FILE_HEAD = "AUTHENTICATION-RESULTS FROM DATE SUBJECT MESSAGE-ID LIST-ID LIST-UNSUBSCRIBE X-GMAIL-FETCH-INFO"
LATE = {
    "search": "It took too long: narrow it by sender or date.",
    "file": "It did not come in time. It is still in the mail.",
}
NO_MAIL = "There is no such mail now: search again."
TOO_LARGE = "It is too large to open: 10 MB is the most. It is still in the mail."
WIDE = re.compile("[\u00b7\u02c7\u02c9-\u02cb\u02d9\u02ea\u02eb\u0305\u0323\u1100-\U0010ffff]")
AT = re.compile(r"\s*(\d{1,2})-(\w{3})-(\d{4}) (\d\d:\d\d):\d\d ([+-]\d{4})")
MONTHS = "JanFebMarAprMayJunJulAugSepOctNovDec"
TOOLS = [
    {
        "name": "search",
        "description": "The newest mails. new: true, alone: all since they last asked. text: words in it. "
        "from: address or name. since: YYYY-MM-DD. count: 1 to 20.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "new": {"type": "boolean"},
                "text": {"type": "string"},
                "from": {"type": "string"},
                "since": {"type": "string"},
                "unread": {"type": "boolean"},
                "count": {"type": "integer"},
            },
        },
    },
    {
        "name": "read",
        "description": "One mail. id: as the search gives it. part: of a long one.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}, "part": {"type": "integer"}},
            "required": ["id"],
        },
    },
    {"name": "check", "description": "Signs in and out.", "inputSchema": {"type": "object", "properties": {}}},
    {
        "name": "file",
        "description": "The text of a mail's attachment. id: of the mail. number: of the attachment, as read lists it. "
        "part: as for read.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "number": {"type": "integer"},
                "part": {"type": "integer"},
            },
            "required": ["id", "number"],
        },
    },
]


class Refused(Exception):
    """Its text is the answer."""


class TookLong(Exception):
    pass


_box: Box | None = None


def close() -> None:
    global _box
    if _box is not None:
        _box.close()
    _box = None


def sign_in(*, trying: bool = False) -> Box:
    server, login, password = (os.environ[f"KLEPA_{name}"] for name in ("SERVER", "LOGIN", "APP_PASSWORD"))
    return Box(server, login, password, json.loads(os.environ["KLEPA_FORWARD"]), trying=trying)


def with_box[T](work: Callable[[Box], T]) -> T:
    """By the connection there is. One the service has closed meanwhile is renewed, once."""
    global _box
    if _box is not None and _box.used:
        try:
            return work(_box)
        except (OSError, imaplib.IMAP4.abort):
            close()
    if _box is None:
        _box = sign_in()
    return work(_box)


# --- search ---


def search(args: dict[str, Any], core: dict[str, Any]) -> dict[str, Any]:
    """`core`: what Klepa says beside the call: `room`, how much text will pass; `after`, the last mail they were told
    of, and `asked_at`, when."""
    text, writer = (" ".join(_text(args, key).split()) for key in ("text", "from"))
    since, unread, new = _day(_text(args, "since").strip()), args.get("unread", False), args.get("new", False)
    count = args.get("count", 20 if new else 10)
    if not isinstance(unread, bool) or not isinstance(new, bool):
        raise Refused("unread and new must be true or false.")
    if not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= 20:
        raise Refused("count must be a number from 1 to 20.")

    if new and (text or writer or since or unread):
        raise Refused("new goes alone, without text, from, since or unread.")
    items = f"({HEAD.format('FROM SUBJECT LIST-UNSUBSCRIBE')})"
    if new:
        validity, mails, more = with_box(lambda box: _new(box, core, count, items))
        lines, things = _listed(validity, mails, core.get("room"))
        return _said("\n".join(lines) or "No new mail.", structuredContent={**_named_by(things), **more})

    def work(box: Box) -> tuple[int, dict[int, dict[str, Any]]]:
        validity, there = box.open()
        if not (text or writer or since or unread):
            return validity, box.newest(there, count, items)
        uids = box.search(text=text, sender=writer, since=since, unread=unread)[-count:]
        return validity, box.fetch(uids, items) if uids else {}

    validity, mails = with_box(work)
    lines, things = _listed(validity, mails, core.get("room"))
    if left := len(mails) - len(things):
        lines.append(f"{left} more are not shown: narrow it, or ask this account alone.")
    return _said("\n".join(lines) or "No mail matches.", structuredContent=_named_by(things))


def _named_by(things: dict[str, str]) -> dict[str, Any]:
    """What a list is of, for Klepa herself: the ids for a later call, and who wrote each."""
    return {"items": list(things), "things": [_thing(id, writer) for id, writer in things.items()]}


def _thing(id: str, writer: str) -> dict[str, str]:
    return {"id": id} | ({"from": writer} if writer else {})


def _new(
    box: Box, core: dict[str, Any], count: int, items: str
) -> tuple[int, dict[int, dict[str, Any]], dict[str, Any]]:
    """The newest `count` of what came since they were told, and what Klepa is told of all of it. `newest` is the last
    one that this very search found: a mail that comes meanwhile is for the next time."""
    validity, there = box.open()
    after, start = ID.fullmatch(str(core.get("after", ""))), 0.0
    if after is not None and int(after[1]) == validity:
        last = int(after[2])
        uids = [uid for uid in box.search(after=last) if uid > last]  # a server names its last mail in any case
        newest = max(uids, default=last)
    else:  # never told, or the mailbox was numbered anew
        start = _moment(core.get("asked_at"))
        day = datetime.fromtimestamp(start, UTC).date() - timedelta(days=1)  # whose day it is differs by server
        uids = box.search(since=day)
        newest = max(uids or box.newest(there, 1, "(UID)"), default=0)
    looked, theirs = uids[-MOST_LOOKED:], box.labels and box.folder != "INBOX"
    ask = f"(UID FLAGS INTERNALDATE{' X-GM-LABELS' if theirs else ''} {LETTERS})"
    found = {uid: mail for uid, mail in _in_pieces(box, looked, ask).items() if _came(mail, start)}
    more: dict[str, Any] = {"new": len(uids) - len(looked) + len(found), "newest": f"{validity}.{newest}"}
    if looked == uids:
        more["newsletters"] = sum(bool(_head(mail).strip()) for mail in found.values())
    shown = sorted(found)[-count:]
    return validity, box.fetch(shown, items) if shown else {}, more


def _in_pieces(box: Box, uids: list[int], items: str) -> dict[int, dict[str, Any]]:
    found: dict[int, dict[str, Any]] = {}
    for at in range(0, len(uids), 100):
        found |= box.fetch(uids[at : at + 100], items)
    return found


def _came(mail: dict[str, Any], start: float) -> bool:
    """Whether it came to them, and since `start`: neither a draft nor what they sent, which Gmail keeps there too."""
    labels = {one for one in mail.get("X-GM-LABELS") or [] if isinstance(one, bytes)}
    if {b"\\Draft", b"\\Drafts"} & {*labels, *(mail.get("FLAGS") or [])}:
        return False
    if b"\\Sent" in labels and b"\\Inbox" not in labels:
        return False
    at = imaplib.Internaldate2tuple(b'INTERNALDATE "' + (mail.get("INTERNALDATE") or b"") + b'"')
    return at is None or time.mktime(at) >= start


def _moment(value: object) -> float:
    try:
        return datetime.fromisoformat(value).timestamp() if isinstance(value, str) else time.time() - 86_400
    except ValueError:
        return time.time() - 86_400


def _listed(validity: int, mails: dict[int, dict[str, Any]], room: object) -> tuple[list[str], dict[str, str]]:
    """The newest first, as many as there is room for, one at the least; and each id with its writer's address."""
    left = room - 80 if isinstance(room, int) else None  # for the line about those left out
    lines: list[str] = []
    things: dict[str, str] = {}
    for uid, mail in sorted(mails.items(), reverse=True):
        head = headers(_head(mail))
        marks = ["read" if b"\\Seen" in (mail.get("FLAGS") or []) else "unread"]
        marks += ["newsletter"] if "list-unsubscribe" in head else []
        said = [f"{validity}.{uid} | {_when(mail)} | {' | '.join(marks)}"]
        said.append(f"{people(head.get('from', ''))}: {_subject(head)}")
        if left is not None:
            left -= sum(16 if WIDE.match(char) else 1 for char in "".join(said)) + 6  # as Klepa weighs, or more
            if left < 0 and things:
                break
        things[f"{validity}.{uid}"] = sender(head.get("from", ""))
        lines += said
    return lines, things


def _text(args: dict[str, Any], key: str) -> str:
    value = args.get(key, "")
    if not isinstance(value, str):
        raise Refused(f"{key} must be a text.")
    return value.replace("\0", " ")


def _day(value: str) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise Refused("since must be a day as YYYY-MM-DD.") from None


def _head(mail: dict[str, Any]) -> bytes:
    return next((value for name, value in mail.items() if name.startswith("BODY[HEADER") and value), b"")


def _when(mail: dict[str, Any]) -> str:
    """When the service took it: what the mail itself says of its date is its writer's."""
    match = AT.match((mail.get("INTERNALDATE") or b"").decode("ascii", "replace"))
    if match is None:
        return "no date"
    return f"{match[3]}-{MONTHS.find(match[2]) // 3 + 1:02}-{int(match[1]):02} {match[4]} {match[5]}"


def _subject(head: dict[str, str]) -> str:
    return one_line(words(head.get("subject", ""))) or "(no subject)"


# --- read ---


def read(args: dict[str, Any], core: dict[str, Any]) -> dict[str, Any]:
    (validity_then, uid), wanted = _id(args), _count(args, "part", 1)

    def work(box: Box) -> tuple[dict[str, Any], Part, list[Part], dict[str, Any]]:
        validity, _ = box.open()
        mail = _mail(box, uid, "FROM TO CC SUBJECT") if validity == validity_then else None
        if mail is None:
            raise Refused(NO_MAIL)
        whole = structure(mail.get("BODYSTRUCTURE"))
        texts, left, ask = whole.to_read()[:MOST_TEXTS], MOST_BYTES, []
        for part in texts:
            if left > 0:
                ask.append(f"BODY.PEEK[{part.number}]<0.{left}>")
            left -= part.size
        return mail, whole, texts, box.fetch([uid], f"(UID {' '.join(ask)})").get(uid, {}) if ask else {}

    mail, whole, texts, given = with_box(work)
    said = [body(part, given.get(f"BODY[{part.number}]") or b"") for part in texts]
    text = "\n\n".join(one for one in said if one) or "(no text)"
    count = (len(text) - 1) // PART_CHARS + 1
    if wanted > count:
        raise Refused(f"The mail has {count} part{'s' if count > 1 else ''}.")
    head = headers(_head(mail))
    lines = [f"From: {people(head.get('from', ''))}", f"To: {people(head.get('to', ''))}"]
    if head.get("cc"):
        lines.append(f"Cc: {people(head['cc'])}")
    lines += [f"Date: {_when(mail)}", f"Subject: {_subject(head)}"]
    if files := _files(whole):
        shown = [f"{at}. {_named(part)}" for at, part in enumerate(files[:MOST_FILES], 1)]
        lines.append("Attachments, by number: " + "; ".join(shown))
        if len(files) > MOST_FILES:
            lines[-1] += f"; and {len(files) - MOST_FILES} more"
    if sum(part.size for part in texts) > MOST_BYTES:
        lines.append("It is very long: only the first 1 MB is here.")
    if count > 1:
        lines.append(f"This is part {wanted} of {count}.")
    thing = _thing(f"{validity_then}.{uid}", sender(head.get("from", "")))
    said_now = text[(wanted - 1) * PART_CHARS : wanted * PART_CHARS].strip("\n")
    return _said("\n".join([*lines, "", said_now]), structuredContent={"things": [thing]})


def _id(args: dict[str, Any]) -> tuple[int, int]:
    match = ID.fullmatch(_text(args, "id").strip())
    if match is None:
        raise Refused("id must be one the search gave, as 12.345.")
    return int(match[1]), int(match[2])


def _count(args: dict[str, Any], key: str, otherwise: int | None = None) -> int:
    value = args.get(key, otherwise)
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise Refused(f"{key} must be a number from 1.")
    return value


def _mail(box: Box, uid: int, head: str) -> dict[str, Any] | None:
    mails: dict[int, dict[str, Any]] = box.fetch([uid], f"({HEAD.format(head)} BODYSTRUCTURE)")
    return mails.get(uid)


def _files(whole: Part) -> list[Part]:
    """In the order `read` numbers them by."""
    return [part for part in whole.leaves() if part.attached or (part.kind not in LETTER and part.size > 2)]


def _size(part: Part) -> int:
    """About as large as the file is: a server tells how long it is as it was sent."""
    return int(part.size * (0.73 if part.encoding == "base64" else 1))


def _named(part: Part) -> str:
    return f"{part.name or 'no name'} ({one_line(part.kind, 60)}, {max(1, round(_size(part) / 1024))} KB)"


# --- a file ---


def file(args: dict[str, Any], core: dict[str, Any]) -> dict[str, Any]:
    """One attachment, for Klepa: into the folder she made for it, as it is. What it is she finds out, and she reads
    it; its text comes to nobody from here."""
    (validity_then, uid), number = _id(args), _count(args, "number")

    def work(box: Box) -> tuple[dict[str, Any], Part, bytes]:
        validity, _ = box.open()
        mail = _mail(box, uid, FILE_HEAD) if validity == validity_then else None
        if mail is None:
            raise Refused(NO_MAIL)
        files = _files(structure(mail.get("BODYSTRUCTURE")))
        if number > len(files):
            raise Refused(f"The mail has {len(files) or 'no'} attachment{'' if len(files) == 1 else 's'}.")
        part = files[number - 1]
        if part.kind.startswith("message/"):
            raise Refused("It is a mail inside a mail, which cannot be opened.")
        if part.encoding != "quoted-printable" and _size(part) > MOST_FILE:
            raise Refused(TOO_LARGE)
        return mail, part, _whole(box, uid, part)

    mail, part, data = with_box(work)
    _store(data)
    told = {"path": "file", "name": part.name, "kind": one_line(part.kind, 60), "headers": decoded(_head(mail), None)}
    return _said("Fetched.", structuredContent={"file": told})


def _whole(box: Box, uid: int, part: Part) -> bytes:
    """In pieces, so that no more comes than there may be, whatever the server said of its size."""
    raw, most = bytearray(), MOST_FILE * (3 if part.encoding == "quoted-printable" else 1.4) + PIECE
    while True:
        answer = box.fetch([uid], f"(UID BODY.PEEK[{part.number}]<{len(raw)}.{PIECE}>)").get(uid, {})
        piece = answer.get(f"BODY[{part.number}]") or b""
        raw += piece
        if len(raw) > most:
            raise Refused(TOO_LARGE)
        if not piece or (len(piece) < PIECE and len(raw) >= part.size):  # a server may give less than was asked for
            break
    if len(raw) < part.size:
        raise Refused("The mail service gave only a part of it. It is still in the mail.")
    data: bytes = unencoded(part, bytes(raw))
    if len(data) > MOST_FILE:
        raise Refused(TOO_LARGE)
    return data


def _store(data: bytes) -> None:
    where = os.path.join(os.environ.get("PLUGIN_DATA", ""), "out", "file")
    try:
        there = os.open(where, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(there, "wb") as target:
            target.write(data)
    except OSError:
        raise Refused("The file could not be stored to be read.") from None


# --- check ---


def check(args: dict[str, Any], core: dict[str, Any]) -> dict[str, Any]:
    close()
    sign_in(trying=True).leave()
    return _said("The mailbox opens.")


# --- the server ---


def _said(text: str, **more: Any) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], **more}


def _late(*_: object) -> None:
    raise TookLong


def call(params: dict[str, Any]) -> dict[str, Any]:
    """An answer to tools/call. What went wrong is said in words of its own, never in the service's."""
    name = params.get("name")
    tool = {"search": search, "read": read, "file": file, "check": check}.get(name if isinstance(name, str) else "")
    more: dict[str, Any] = {}
    before = signal.signal(signal.SIGALRM, _late)
    try:
        signal.setitimer(signal.ITIMER_REAL, FILE_SECONDS if name == "file" else SECONDS)
        try:
            if tool is None:
                raise Refused("There is no such tool.")
            return tool(params.get("arguments") or {}, (params.get("_meta") or {}).get("klepa") or {})
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
    except Refused as refused:
        text = str(refused)
    except SignInRefused:
        text, more = "The mail service: sign-in refused.", {"structuredContent": {"link": "refused"}}
    except (TookLong, TimeoutError):
        close()
        text = LATE.get(str(name), "It took too long. Try later.")
    except (Unreadable, RecursionError):
        close()
        text = "This cannot be read: it is not made as a mail should be."
    except (OSError, imaplib.IMAP4.error, Failed, KeyError, ValueError):
        close()
        text = "The mail service does not answer now."
    finally:
        signal.signal(signal.SIGALRM, before)
    return {**_said(text, **more), "isError": True}


def main() -> None:
    for line in sys.stdin:
        message = json.loads(line)
        if "id" not in message:
            continue
        method = message.get("method")
        answer: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"]}
        if method == "initialize":
            answer["result"] = {
                "protocolVersion": message["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "mail", "version": "0.5.0"},
            }
        elif method == "tools/list":
            answer["result"] = {"tools": TOOLS}
        elif method == "tools/call":
            answer["result"] = call(message["params"])
        else:
            answer["error"] = {"code": -32601, "message": "there is no such method"}
        print(json.dumps(answer), flush=True)


if __name__ == "__main__":
    main()
