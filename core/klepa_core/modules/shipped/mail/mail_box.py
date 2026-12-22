"""One mailbox over IMAP, for reading only: its folder is opened with EXAMINE, and nothing here can change a mail."""

import contextlib
import imaplib
import re
import socket
import ssl
from datetime import date
from typing import Any

from mail_text import Unreadable, parse

SOCKET_SECONDS = 12
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
GMAIL = {"gmail.com", "googlemail.com"}
YANDEX = {"ya.ru", *(f"yandex.{end}" for end in ("ru", "com", "by", "kz", "uz", "ua", "com.tr"))}
# what a service says when the password is wrong, or is not an app password. Anything else may pass by itself
WRONG = re.compile(
    r"AUTHENTICATIONFAILED|application-specific password|WEBALERT|via your web browser|web login required",
    re.IGNORECASE,
)
ALL_MAIL = re.compile(rb'\((?=[^)]*\\All\b)[^)]*\) (?:"[^"]*"|NIL) "?(.+?)"?$')
imaplib._MAXLINE = 10_000_000  # type: ignore[attr-defined]  # a search that finds all of a large mailbox is one line


class SignInRefused(Exception):
    """The service does not take the password."""


class Failed(Exception):
    """It does not answer, or not as it should."""


def host_of(address: str) -> tuple[str, str | None] | None:
    """The server of an address, and its folder: None for the one that is found by its mark."""
    domain = address.rpartition("@")[2].lower()
    if domain in GMAIL:
        return "imap.gmail.com", None
    return ("imap.yandex.com", "INBOX") if domain in YANDEX else None


def tls() -> ssl.SSLContext:
    return ssl.create_default_context()


class _Imap(imaplib.IMAP4_SSL):
    """By way of a port of Klepa's on this Mac, with the certificate checked for the server's own name."""

    def __init__(self, host: str, near: int) -> None:
        self.near = near
        super().__init__(host, 993, ssl_context=tls(), timeout=SOCKET_SECONDS)

    def _create_socket(self, timeout: float | None) -> Any:
        plain = socket.create_connection(("127.0.0.1", self.near), timeout)
        return self.ssl_context.wrap_socket(plain, server_hostname=self.host)


class Box:
    def __init__(self, address: str, password: str, ports: dict[str, int]) -> None:
        found = host_of(address)
        if found is None:
            raise Failed
        host, self.folder = found
        self.used = False  # whether it has answered: one that then breaks off is worth a new one
        self.imap = _Imap(host, ports[f"{host}:993"])
        try:
            # Yandex takes the part before the @ (its help page, 2026-12-22), Google the whole address
            self.imap.login(address if self.folder is None else address.partition("@")[0], password.replace(" ", ""))
        except imaplib.IMAP4.abort:
            self.close()
            raise
        except imaplib.IMAP4.error as error:
            self.close()
            raise (SignInRefused if WRONG.search(str(error)) else Failed) from None
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        with contextlib.suppress(OSError, imaplib.IMAP4.error):
            self.imap.shutdown()

    def leave(self) -> None:
        with contextlib.suppress(OSError, imaplib.IMAP4.error):
            self.imap.logout()

    def open(self) -> tuple[int, int]:
        """The folder now: its uidvalidity, without which a mail's number means nothing, and how many mails it has."""
        if self.folder is None:
            self.folder = self._all_mail()
        found = self._ok(self.imap.select(f'"{self.folder}"', readonly=True))
        validity = self.imap.response("UIDVALIDITY")[1]
        self.used = True
        return _number(validity), _number(found)

    def _all_mail(self) -> str:
        """The folder of all mail: its name is in the person's language, its mark is not."""
        for line in self._ok(self.imap.list()):
            match = ALL_MAIL.match(line) if isinstance(line, bytes) else None
            if match:
                return match[1].decode("ascii", "replace")
        return "INBOX"

    def search(self, *, text: str, sender: str, since: date | None, unread: bool) -> list[int]:
        """The numbers of the mails that match, the oldest first."""
        common = ["UNSEEN"] if unread else []
        if since is not None:
            common += ["SINCE", f"{since.day}-{MONTHS[since.month - 1]}-{since.year}"]
        far = []  # imaplib sends one literal a command, so each of these is a search of its own
        for key, value in (("TEXT", text), ("FROM", sender)):
            if value.isascii():
                common += [key, '"' + re.sub(r'(["\\])', r"\\\1", value) + '"'] if value else []
            else:
                far.append((key, value))
        if not far:
            return sorted(self._search(*common))
        found = []
        for key, value in far:
            self.imap.literal = value.encode()  # type: ignore[assignment]
            found.append(self._search("CHARSET", "UTF-8", *common, key))
        return sorted(set.intersection(*found))

    def _search(self, *criteria: str) -> set[int]:
        answer = self._ok(self.imap.uid("SEARCH", *criteria))
        return {int(one) for line in answer if isinstance(line, bytes) for one in line.split() if one.isdigit()}

    def fetch(self, uids: list[int], items: str) -> dict[int, dict[str, Any]]:
        return self._mails(self.imap.uid("FETCH", ",".join(map(str, uids)), items))

    def newest(self, there: int, count: int, items: str) -> dict[int, dict[str, Any]]:
        """By their place in the folder: to search for all of them would name each."""
        return self._mails(self.imap.fetch(f"{max(1, there - count + 1)}:{there}", items)) if there else {}

    def _mails(self, answer: tuple[str, list[Any]]) -> dict[int, dict[str, Any]]:
        found: dict[int, dict[str, Any]] = {}
        for said in parse(self._ok(answer)):
            if not isinstance(said, list):
                continue
            named = {}
            for name, value in zip(said[::2], said[1::2], strict=False):
                if isinstance(name, bytes):
                    named[re.sub(r"<\d+>$", "", name.decode("ascii", "replace").upper())] = value
            uid = named.get("UID")  # an answer without it is news of another mail, which nobody asked for
            if isinstance(uid, bytes) and uid.isdigit():
                found.setdefault(int(uid), {}).update(named)
        return found

    @staticmethod
    def _ok(answer: tuple[str, list[Any]]) -> list[Any]:
        if answer[0] != "OK":
            raise Failed
        return [one for one in answer[1] if one is not None]


def _number(answer: list[Any]) -> int:
    if not answer or not isinstance(answer[-1], bytes) or not answer[-1].isdigit():
        raise Unreadable
    return int(answer[-1])
