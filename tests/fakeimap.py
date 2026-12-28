"""A small IMAP server over TLS for the mail module's tests (#635): one account, one folder of mails, and what
the module asked of it. It answers from the mails' own bytes, as a real server would."""

from __future__ import annotations

import contextlib
import re
import socket
import ssl
import subprocess
import threading
import time
from datetime import UTC, datetime
from email import message_from_bytes, policy
from pathlib import Path
from typing import Any

PASSWORD = "abcdefghijklmnop"
FOLDER = '"[Gmail]/&BBIEQQRP- &BD8EPgRHBEIEMA-"'  # its name in modified UTF-7
LIST = [
    '* LIST (\\HasNoChildren) "/" "INBOX"',
    '* LIST (\\HasChildren \\Noselect) "/" "[Gmail]"',
    '* LIST (\\HasNoChildren \\Junk) "/" "[Gmail]/&BCEEPwQwBDw-"',
    f'* LIST (\\All \\HasNoChildren) "/" {FOLDER}',
]


def certificate(folder: Path, *names: str) -> tuple[Path, Path]:
    """A certificate for these names, signed by itself, and its key."""
    cert, key = folder / f"{names[0]}.crt", folder / f"{names[0]}.key"
    config = folder / f"{names[0]}.cnf"
    alt = ",".join(f"DNS:{name}" for name in names)
    config.write_text(
        f"[req]\ndistinguished_name=dn\nx509_extensions=ext\nprompt=no\n[dn]\nCN={names[0]}\n[ext]\nsubjectAltName={alt}\n"
        "basicConstraints=critical,CA:true\n"
    )
    command = ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "30", "-config", str(config)]
    subprocess.run([*command, "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
    return cert, key


class Mail:
    def __init__(
        self,
        raw: bytes,
        *,
        at: str = "20-Dec-2026 14:05:09 +0100",
        seen: bool = True,
        labels: str = '"\\\\Inbox"',
        flags: str = "",
    ) -> None:
        self.raw, self.at, self.seen, self.labels, self.flags = raw, at, seen, labels, flags
        self.structure: str | None = None  # instead of the true one

    @property
    def day(self) -> Any:
        return datetime.strptime(self.at, "%d-%b-%Y %H:%M:%S %z").date()


class FakeImap:
    def __init__(self, cert: tuple[Path, Path]) -> None:
        self.mails: dict[int, Mail] = {}
        self.uidvalidity = 77
        self.folders = LIST
        self.asked: list[str] = []  # every command of the module's, its literals in it, without the password
        self.fetched: list[str] = []
        self.sign_ins = 0
        self.user = "someone@gmail.com"
        self.refusal: str | None = None  # what LOGIN answers instead of OK
        self.stall_on: str | None = None  # the command that is never answered
        self.drip = False  # and which sends a byte now and then
        self.hang_up_after = 0  # that many commands after a sign-in, once
        self._context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._context.load_cert_chain(*map(str, cert))
        self._closing = threading.Event()
        self._socket = socket.create_server(("127.0.0.1", 0))
        self.port = self._socket.getsockname()[1]
        self.connections = 0
        self._thread = threading.Thread(target=self._accept, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._closing.set()
        with contextlib.suppress(OSError):  # Linux: a waiting accept() would take one more after the close
            self._socket.shutdown(socket.SHUT_RDWR)
        self._socket.close()

    def add(self, uid: int, raw: bytes, **more: Any) -> Mail:
        self.mails[uid] = Mail(raw, **more)
        return self.mails[uid]

    # --- the wire ---

    def _accept(self) -> None:
        while not self._closing.is_set():
            try:
                plain, _ = self._socket.accept()
            except OSError:
                return
            threading.Thread(target=self._client, args=(plain,), daemon=True).start()

    def _client(self, plain: socket.socket) -> None:
        self.connections += 1
        try:
            with self._context.wrap_socket(plain, server_side=True) as wire:
                self._serve(wire)
        except OSError:
            pass
        finally:
            plain.close()

    def _serve(self, wire: ssl.SSLSocket) -> None:
        lines = wire.makefile("rb")

        def say(text: str | bytes) -> None:
            wire.sendall((text.encode() if isinstance(text, str) else text) + b"\r\n")

        say("* OK ready")
        left = 0
        while line := lines.readline():
            command = line.rstrip(b"\r\n")
            while found := re.search(rb"\{(\d+)\}$", command):
                say("+ go on")
                command = command[: found.start()] + b'"' + lines.read(int(found[1])) + b'"' + lines.readline().rstrip()
            text = command.decode()
            tag, _, rest = text.partition(" ")
            verb = rest.split(" ")[0].upper()
            verb = rest.upper() if verb == "UID" else verb
            if verb == "CAPABILITY":  # imaplib's own, once or again after a sign-in by its version: never the module's
                for answer in (*self._capability(rest), f"{tag} OK done"):
                    say(answer)
                continue
            self.asked.append("LOGIN" if verb == "LOGIN" else rest)
            if self.stall_on is not None and verb.startswith(self.stall_on):
                while not self._closing.wait(0.3):
                    if self.drip:
                        wire.sendall(b"*")
                return
            if left:
                left -= 1
                if not left:
                    return
            if verb == "LOGIN":
                self.sign_ins += 1
                name, password = re.findall(r'"([^"]*)"|(\S+)', rest)[1:3]
                right = (name[0] or name[1]) == self.user and (password[0] or password[1]) == PASSWORD
                if self.refusal is not None or not right:
                    say(f"{tag} NO {self.refusal or '[AUTHENTICATIONFAILED] Invalid credentials (Failure)'}")
                    continue
                left, self.hang_up_after = self.hang_up_after, 0
            answers = getattr(self, "_" + verb.split(" ")[0].lower(), lambda rest: [])(rest)
            for answer in answers:
                say(answer)
            say(f"{tag} OK done")
            if verb == "LOGOUT":
                return

    def _capability(self, rest: str) -> list[str]:
        return ["* CAPABILITY IMAP4rev1"]

    def _logout(self, rest: str) -> list[str]:
        return ["* BYE"]

    def _list(self, rest: str) -> list[str]:
        return self.folders

    def _examine(self, rest: str) -> list[str]:
        ok = f"* OK [UIDVALIDITY {self.uidvalidity}] ."
        return [f"* {len(self.mails)} EXISTS", ok, "* OK [READ-ONLY] ."]

    def _uid(self, rest: str) -> list[Any]:
        _, verb, more = rest.split(" ", 2)
        if verb.upper() == "SEARCH":
            low = re.search(r"\bUID (\d+):\*", more)  # which means the last mail too, however low its number is
            first = min(int(low[1]), max(self.mails, default=0)) if low else 0
            found = [(uid, mail) for uid, mail in sorted(self.mails.items()) if uid >= first]
            uids = [str(uid) for uid, mail in found if self._matches(mail, more)]
            return ["* SEARCH " + " ".join(uids)]
        numbers, items = more.split(" ", 1)
        return self._fetched({int(one) for one in numbers.split(",")} & self.mails.keys(), items)

    def _fetch(self, rest: str) -> list[Any]:
        _, numbers, items = rest.split(" ", 2)
        low, high = numbers.split(":")
        order = sorted(self.mails)
        return self._fetched(set(order[int(low) - 1 : int(high)]), items)

    # --- what is in a mail ---

    @staticmethod
    def _matches(mail: Mail, criteria: str) -> bool:
        message: Any = message_from_bytes(mail.raw, policy=policy.default)
        body = message.get_body(("plain", "html"))
        words = (str(message["subject"]) + " " + (body.get_content() if body else "")).lower()
        criteria = criteria.removeprefix("CHARSET UTF-8 ")
        for key, quoted, bare in re.findall(
            r'(UNSEEN|(?:TEXT|FROM|SINCE)(?= ))(?:(?<!UNSEEN) (?:"((?:[^"\\]|\\.)*)"|(\S+)))?', criteria
        ):
            value = re.sub(r"\\(.)", r"\1", quoted or bare).lower()
            if key == "TEXT" and value not in words:
                return False
            if key == "FROM" and value not in str(message["from"]).lower():
                return False
            if key == "SINCE" and mail.day < datetime.strptime(value, "%d-%b-%Y").date():
                return False
            if key == "UNSEEN" and mail.seen:
                return False
        return True

    def _fetched(self, uids: set[int], items: str) -> list[bytes]:
        found = []
        for uid in sorted(uids):
            mail = self.mails[uid]
            flags = " ".join(one for one in ("\\Seen" if mail.seen else "", mail.flags) if one)
            place = sorted(self.mails).index(uid) + 1
            out = f'* {place} FETCH (UID {uid} FLAGS ({flags}) INTERNALDATE "{mail.at}"'.encode()
            if "X-GM-LABELS" in items:
                out += f" X-GM-LABELS ({mail.labels})".encode()
            for what, start, count in re.findall(r"BODY\.PEEK\[([^\]]*)\](?:<(\d+)\.(\d+)>)?", items):
                self.fetched.append(what)
                data = self._section(mail.raw, what)
                data = data[int(start) :][: int(count)] if count else data
                out += f" BODY[{what}]{f'<{start}>' if count else ''} {{{len(data)}}}\r\n".encode() + data
            if "BODYSTRUCTURE" in items:
                out += b" BODYSTRUCTURE " + (mail.structure or _structure(message_from_bytes(mail.raw))).encode()
            found.append(out + b")")
        return found

    @staticmethod
    def _section(raw: bytes, what: str) -> bytes:
        head, _, body = raw.partition(b"\r\n\r\n")
        if what.startswith("HEADER.FIELDS"):
            wanted = what[what.index("(") + 1 : -1].lower().split(" ")
            fields = re.findall(rb"(?m)^([^\s:]+:.*(?:\r?\n[ \t].*)*)", head)
            return (
                b"\r\n".join(f.rstrip(b"\r") for f in fields if f.split(b":")[0].decode().lower() in wanted)
                + b"\r\n\r\n"
            )
        part: Any = message_from_bytes(raw)
        if not part.is_multipart():
            return body
        for number in what.split("."):
            part = part.get_payload()[int(number) - 1]
        return str(part._payload).encode("ascii", "surrogateescape")  # get_payload() would decode it


def _quoted(value: str | None) -> str:
    if value is None:
        return "NIL"
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _structure(part: Any) -> str:
    if part.get_content_maintype() == "multipart":
        inner = "".join(_structure(one) for one in part.get_payload())
        return f'({inner} "{part.get_content_subtype()}" ("BOUNDARY" "x") NIL NIL)'

    def params(header: str) -> str:
        pairs = [(k, v) for k, v in re.findall(r';\s*([\w*-]+)=(?:"([^"]*)"|[^\s;]+)', part.get(header, ""))]
        bare = dict(re.findall(r";\s*([\w*-]+)=([^\s;\"]+)", part.get(header, "")))
        said = [f"{_quoted(k)} {_quoted(v or bare.get(k, ''))}" for k, v in pairs]
        return f"({' '.join(said)})" if said else "NIL"

    kind, sub = part.get_content_maintype(), part.get_content_subtype()
    payload = part._payload
    size = len(payload.encode("utf-8", "surrogateescape")) if isinstance(payload, str) else 100
    said = f'"{kind}" "{sub}" {params("content-type")} NIL NIL "{part.get("content-transfer-encoding", "7bit")}" {size}'
    if kind == "message":
        said += f' ("d" "s" NIL NIL NIL NIL NIL NIL NIL NIL) {_structure(payload[0])} 3'
    elif kind == "text":
        said += " 3"
    where = part.get("content-disposition", "").split(";")[0].strip()
    disposition = f'("{where}" {params("content-disposition")})' if where else "NIL"
    return f"({said} NIL {disposition} NIL NIL)"


def now() -> str:
    return datetime.fromtimestamp(time.time(), UTC).strftime("%d-%b-%Y %H:%M:%S +0000")
