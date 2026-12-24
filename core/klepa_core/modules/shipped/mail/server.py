"""Finds and reads the mails of one person: an MCP server on stdin and stdout, with Python's own library only. It keeps
nothing and changes nothing in the mailbox. Klepa gives it the mail server the person said yes to, the name to sign in
by, the password and the port that leads there, by KLEPA_SERVER, KLEPA_LOGIN, KLEPA_APP_PASSWORD and KLEPA_FORWARD."""

import imaplib
import json
import os
import re
import signal
import sys
from collections.abc import Callable
from datetime import date
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # python -I leaves it out

from mail_box import Box, Failed, SignInRefused
from mail_text import LETTER, Part, Unreadable, body, headers, one_line, people, structure, words

SECONDS = 12  # for all of a call: Klepa waits 20, the start of the process among them
PART_CHARS = 10_000
MOST_BYTES = 1 << 20
MOST_TEXTS = 20
MOST_FILES = 8
HEAD = "UID FLAGS INTERNALDATE BODY.PEEK[HEADER.FIELDS ({})]<0.16384>"
ID = re.compile(r"([0-9]{1,10})\.([0-9]{1,10})")
AT = re.compile(r"\s*(\d{1,2})-(\w{3})-(\d{4}) (\d\d:\d\d):\d\d ([+-]\d{4})")
MONTHS = "JanFebMarAprMayJunJulAugSepOctNovDec"
TOOLS = [
    {
        "name": "search",
        "description": "The newest mails: of the inbox, at Gmail of all mail. text: words in it. from: an "
        "address or a name. since: YYYY-MM-DD. count: 1 to 20, 10 if left out.",
        "inputSchema": {
            "type": "object",
            "properties": {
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
        "description": "One mail. id: as the search gives it. part: of a long one, 1 if left out.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}, "part": {"type": "integer"}},
            "required": ["id"],
        },
    },
    {"name": "check", "description": "Signs in and out.", "inputSchema": {"type": "object", "properties": {}}},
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


def search(args: dict[str, Any]) -> dict[str, Any]:
    text, sender = (" ".join(_text(args, key).split()) for key in ("text", "from"))
    since, unread, count = _day(_text(args, "since").strip()), args.get("unread", False), args.get("count", 10)
    if not isinstance(unread, bool):
        raise Refused("unread must be true or false.")
    if not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= 20:
        raise Refused("count must be a number from 1 to 20.")

    def work(box: Box) -> tuple[int, dict[int, dict[str, Any]]]:
        items = f"({HEAD.format('FROM SUBJECT')})"
        validity, there = box.open()
        if not (text or sender or since or unread):
            return validity, box.newest(there, count, items)
        uids = box.search(text=text, sender=sender, since=since, unread=unread)[-count:]
        return validity, box.fetch(uids, items) if uids else {}

    validity, mails = with_box(work)
    lines, ids = [], []
    for uid, mail in sorted(mails.items(), reverse=True):
        head = headers(_head(mail))
        ids.append(f"{validity}.{uid}")
        seen = "read" if b"\\Seen" in (mail.get("FLAGS") or []) else "unread"
        lines.append(f"{ids[-1]} | {_when(mail)} | {seen}")
        lines.append(f"{people(head.get('from', ''))}: {_subject(head)}")
    return _said("\n".join(lines) or "No mail matches.", structuredContent={"items": ids})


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


def read(args: dict[str, Any]) -> dict[str, Any]:
    match, wanted = ID.fullmatch(_text(args, "id").strip()), args.get("part", 1)
    if match is None:
        raise Refused("id must be one the search gave, as 12.345.")
    if not isinstance(wanted, int) or isinstance(wanted, bool) or wanted < 1:
        raise Refused("part must be a number from 1.")
    uid = int(match[2])

    def work(box: Box) -> tuple[dict[str, Any], Part, list[Part], dict[str, Any]]:
        validity, _ = box.open()
        items = f"({HEAD.format('FROM TO CC SUBJECT')} BODYSTRUCTURE)"
        mail = box.fetch([uid], items).get(uid) if validity == int(match[1]) else None
        if mail is None:
            raise Refused("There is no such mail now: search again.")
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
    if files := [part for part in whole.leaves() if part.attached or (part.kind not in LETTER and part.size > 2)]:
        lines.append("Attachments, which you cannot open: " + "; ".join(map(_file, files[:MOST_FILES])))
        if len(files) > MOST_FILES:
            lines[-1] += f"; and {len(files) - MOST_FILES} more"
    if sum(part.size for part in texts) > MOST_BYTES:
        lines.append("It is very long: only the first 1 MB is here.")
    if count > 1:
        lines.append(f"This is part {wanted} of {count}.")
    return _said("\n".join([*lines, "", text[(wanted - 1) * PART_CHARS : wanted * PART_CHARS].strip("\n")]))


def _file(part: Part) -> str:
    size = part.size * (0.75 if part.encoding == "base64" else 1)
    return f"{part.name or 'no name'} ({one_line(part.kind, 60)}, {max(1, round(size / 1024))} KB)"


# --- check ---


def check(args: dict[str, Any]) -> dict[str, Any]:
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
    tool = {"search": search, "read": read, "check": check}.get(name if isinstance(name, str) else "")
    more: dict[str, Any] = {}
    before = signal.signal(signal.SIGALRM, _late)
    try:
        signal.setitimer(signal.ITIMER_REAL, SECONDS)
        try:
            if tool is None:
                raise Refused("There is no such tool.")
            return tool(params.get("arguments") or {})
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
    except Refused as refused:
        text = str(refused)
    except SignInRefused:
        text, more = "The mail service: sign-in refused.", {"structuredContent": {"link": "refused"}}
    except (TookLong, TimeoutError):
        close()
        text = "It took too long: narrow it by sender or date." if name == "search" else "It took too long. Try later."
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
                "serverInfo": {"name": "mail", "version": "0.2.0"},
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
