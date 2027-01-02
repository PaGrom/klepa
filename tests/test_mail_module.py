"""The mail module that comes with Klepa (#635): against a small IMAP server over TLS."""

import asyncio
import base64
import importlib
import json
import os
import quopri
import shutil
import ssl
import subprocess
import sys
import time
from dataclasses import replace
from datetime import UTC, datetime
from email import message_from_bytes
from pathlib import Path

import pytest

import fakeimap
from fakeimap import FOLDER, PASSWORD, FakeImap, certificate
from klepa_core.events import EventLog
from klepa_core.host.egress import EgressProxy, open_tcp
from klepa_core.modules import desk
from klepa_core.modules.budget import TOKEN_BUDGET, accounts_room, modules_part, person_cost, tokens
from klepa_core.modules.builtin import LINKS, MODULES_CARD, NEWS, builtin_lines
from klepa_core.modules.bundle import pinned, read_bundle
from klepa_core.modules.process import ModuleProcess
from klepa_core.modules.store import described
from klepa_core.processing.checked import kind_of
from klepa_core.processing.sandbox import sandbox_available

SHIPPED = desk.SHIPPED / "mail"
FILES = (
    "plugin.json",
    "mcp.json",
    "server.py",
    "mail_box.py",
    "mail_text.py",
    "io.github.pagrom.klepa/klepa-module.toml",
)
# Cyrillic, written so that this file holds none: "privet", "schyot za gaz", "Ivan"
HELLO = "\u043f\u0440\u0438\u0432\u0435\u0442"
BILL = "\u0441\u0447\u0451\u0442 \u0437\u0430 \u0433\u0430\u0437"
IVAN = "\u0418\u0432\u0430\u043d"

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl makes the server's certificate")


def word(text, charset="utf-8"):
    return f"=?{charset}?B?{base64.b64encode(text.encode(charset)).decode()}?="


def mail(body="hello", *, subject="Hi", sender="Ann <ann@example.org>", head="", kind="text/plain; charset=utf-8"):
    top = f"From: {sender}\r\nTo: someone@gmail.com\r\nSubject: {subject}\r\nDate: Sun, 20 Dec 2026 14:05:00 +0100\r\n"
    head = head or f"Content-Type: {kind}\r\nContent-Transfer-Encoding: 8bit\r\n"
    return (top + head + "\r\n").encode() + (body if isinstance(body, bytes) else body.encode())


def parts(*inner, sub="mixed"):
    """(head, body), each a part."""
    text = b"".join(b"--x\r\n" + head.encode() + b"\r\n\r\n" + body + b"\r\n" for head, body in inner)
    return mail(text + b"--x--\r\n", head=f'MIME-Version: 1.0\r\nContent-Type: multipart/{sub}; boundary="x"\r\n')


PLAIN = "Content-Type: text/plain; charset=utf-8"
HTML = "Content-Type: text/html; charset=utf-8"


@pytest.fixture(scope="session")
def certs(tmp_path_factory):
    folder = tmp_path_factory.mktemp("certs")
    return certificate(folder, "imap.gmail.com", "imap.yandex.com"), certificate(folder, "other.example.org")


@pytest.fixture
def imap(certs):
    server = FakeImap(certs[0])
    yield server
    server.stop()


@pytest.fixture
def server(imap, certs, monkeypatch):
    """The module's own code, as its process would run it."""
    monkeypatch.syspath_prepend(str(SHIPPED))
    names = ("server", "mail_box", "mail_text")
    for name in names:
        monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.setenv("KLEPA_ADDRESS", "someone@gmail.com")
    monkeypatch.setenv("KLEPA_APP_PASSWORD", "abcd efgh ijkl mnop")
    monkeypatch.setenv("KLEPA_SERVER", "imap.gmail.com:993")
    monkeypatch.setenv("KLEPA_LOGIN", "someone@gmail.com")
    ports = {"imap.gmail.com:993": imap.port, "imap.yandex.com:993": imap.port}
    monkeypatch.setenv("KLEPA_FORWARD", json.dumps(ports))
    module = importlib.import_module("server")
    trusting = ssl.create_default_context(cafile=str(certs[0][0]))
    trusting.load_verify_locations(cafile=str(certs[1][0]))
    monkeypatch.setattr(importlib.import_module("mail_box"), "tls", lambda: trusting)
    yield module
    module.close()
    for name in names:
        sys.modules.pop(name, None)


def call(server, name, **args):
    result = server.call({"name": name, "arguments": args})
    [part] = result["content"]
    return part["text"], result


def said(server, name, **args):
    text, result = call(server, name, **args)
    assert not result.get("isError"), text
    return text


def refused(server, name, **args):
    text, result = call(server, name, **args)
    assert result["isError"] is True, text
    return text


# --- search ---


def test_search(server, imap):
    imap.add(5, mail(subject="Old", sender="Bob <bob@example.net>"), at="01-Dec-2026 09:00:00 +0000")
    imap.add(9, mail(f"{BILL} 12", subject=word(HELLO), sender=f"{word(IVAN)} <ivan@example.org>"), seen=False)

    text, result = call(server, "search")

    assert text.splitlines() == [
        "77.9 | 2026-12-20 14:05 +0100 | unread",
        f"{IVAN} <ivan@example.org>: {HELLO}",
        "77.5 | 2026-12-01 09:00 +0000 | read",
        "Bob <bob@example.net>: Old",
    ]
    assert result["structuredContent"] == {
        "items": ["77.9", "77.5"],
        "things": [{"id": "77.9", "from": "ivan@example.org"}, {"id": "77.5", "from": "bob@example.net"}],
    }
    assert f"EXAMINE {FOLDER}" in imap.asked
    assert not [one for one in imap.asked if one.startswith(("SELECT", "UID STORE", "STORE", "UID SEARCH"))]


@pytest.mark.parametrize(
    ("args", "found"),
    [
        ({"text": BILL}, ["77.9"]),
        ({"text": 'a "quoted\\ word'}, ["77.7"]),
        ({"from": "bob@example.net"}, ["77.5"]),
        ({"from": IVAN}, ["77.9"]),
        ({"from": IVAN, "text": BILL}, ["77.9"]),
        ({"from": IVAN, "text": HELLO + HELLO}, []),
        ({"since": "2026-12-10"}, ["77.9", "77.7"]),
        ({"unread": True}, ["77.9"]),
        ({"unread": False}, ["77.9", "77.7", "77.5"]),
        ({"unread": True, "from": "bob"}, []),
        ({"count": 1}, ["77.9"]),
        ({"since": "2026-12-01", "count": 2}, ["77.9", "77.7"]),
        ({"text": "  ", "from": ""}, ["77.9", "77.7", "77.5"]),
    ],
)
def test_search_by(server, imap, args, found):
    imap.add(5, mail(subject="Old", sender="Bob <bob@example.net>"), at="01-Dec-2026 09:00:00 +0000")
    imap.add(7, mail('a "quoted\\ word'))
    imap.add(9, mail(f"{BILL} 12", subject=word(HELLO), sender=f"{word(IVAN)} <ivan@example.org>"), seen=False)

    text, result = call(server, "search", **args)

    assert result["structuredContent"]["items"] == found
    assert not result.get("isError")
    if not found:
        assert text == "No mail matches."


@pytest.mark.parametrize(
    ("writer", "thing"),
    [
        ("Ann <Ann@Example.org>", {"id": "77.9", "from": "ann@example.org"}),
        ("ann@example.org, bob@example.net", {"id": "77.9", "from": "ann@example.org"}),
        ("Ann", {"id": "77.9"}),
        ("", {"id": "77.9"}),
    ],
)
def test_each_mail_names_its_writer_apart_from_the_text(server, imap, writer, thing):  # #638
    imap.add(9, mail(sender=writer))
    assert call(server, "search")[1]["structuredContent"]["things"] == [thing]
    assert call(server, "read", id="77.9")[1]["structuredContent"] == {"things": [thing]}


def test_a_search_cannot_be_two_commands(server, imap):
    imap.add(1, mail())
    said(server, "search", text="a\r\nZ1 STORE 1 +FLAGS (\\Deleted)")
    assert not [one for one in imap.asked if one.startswith("STORE")]


@pytest.mark.parametrize(
    "args",
    [{"since": "yesterday"}, {"since": "2026-13-01"}, {"count": 0}, {"count": 21}, {"count": True}, {"text": 5}],
)
def test_a_bad_search_asks_the_server_nothing(server, imap, args):
    refused(server, "search", **args)
    assert imap.asked == []


# --- what is new (#1174) ---

NOW = datetime(2026, 12, 20, 18, 0, tzinfo=UTC)


@pytest.fixture
def at_six(server, monkeypatch):
    monkeypatch.setattr(server.time, "time", NOW.timestamp)


def told(server, **core):
    """The answer to what is new, with what Core says beside the call."""
    params = {"name": "search", "arguments": {"new": True}}
    result = server.call(params | ({"_meta": {"klepa": core}} if core else {}))
    assert not result.get("isError"), result
    more = result["structuredContent"]
    assert [one["id"] for one in more.pop("things")] == more["items"]
    return result["content"][0]["text"], more


def test_new_is_what_came_after_the_mark(server, imap):
    for uid in (5, 7, 9):
        imap.add(uid, mail(subject=f"no {uid}"))
    text, more = told(server, after="77.5")
    assert more == {"items": ["77.9", "77.7"], "new": 2, "newest": "77.9", "newsletters": 0}
    assert "no 7" in text
    assert "no 5" not in text


def test_nothing_new_though_the_server_names_the_last_mail(server, imap):
    imap.add(5, mail())
    text, more = told(server, after="77.5")
    assert (text, more) == ("No new mail.", {"items": [], "new": 0, "newest": "77.5", "newsletters": 0})
    imap.mails.clear()
    assert told(server, after="77.5")[1]["newest"] == "77.5"


@pytest.mark.usefixtures("at_six")
def test_the_first_time_it_is_the_last_24_hours(server, imap):
    imap.add(4, mail(), at="18-Dec-2026 09:00:00 +0000")
    imap.add(5, mail(), at="19-Dec-2026 17:59:00 +0000")
    imap.add(6, mail(), at="19-Dec-2026 19:01:00 +0100")
    imap.add(7, mail(), at="20-Dec-2026 09:00:00 +0000")
    assert told(server)[1] == {"items": ["77.7", "77.6"], "new": 2, "newest": "77.7", "newsletters": 0}


@pytest.mark.usefixtures("at_six")
def test_a_mailbox_that_was_numbered_anew_goes_by_the_time(server, imap):
    imap.add(1, mail(), at="20-Dec-2026 09:00:00 +0000")
    imap.add(2, mail(), at="20-Dec-2026 12:00:00 +0000")
    more = told(server, after="12.900", asked_at="2026-12-20T10:00:00+00:00")[1]
    assert (more["items"], more["newest"]) == (["77.2"], "77.2")


def test_the_first_mail_of_a_mailbox_that_was_empty(server, imap):
    imap.add(1, mail())
    assert told(server, after="77.0")[1]["items"] == ["77.1"]
    assert "UID SEARCH UID 1:*" in imap.asked


@pytest.mark.usefixtures("at_six")
def test_the_first_time_with_nothing_new_there_is_a_mark_all_the_same(server, imap):
    assert told(server)[1]["newest"] == "77.0"
    imap.add(4, mail(), at="01-Dec-2026 09:00:00 +0000")
    assert told(server)[1] == {"items": [], "new": 0, "newest": "77.4", "newsletters": 0}


def test_at_gmail_drafts_and_what_they_sent_are_not_new(server, imap):
    imap.add(6, mail(), labels='"\\\\Draft"')
    imap.add(7, mail(), labels='"\\\\Sent" "\\\\Important"')
    imap.add(8, mail(), labels='"\\\\Sent" "\\\\Inbox"')  # to themselves, or to a list
    imap.add(9, mail(), labels="bills")
    imap.add(10, mail(), flags="\\Draft")
    more = told(server, after="77.5")[1]
    assert (more["items"], more["new"], more["newest"]) == (["77.9", "77.8"], 2, "77.10")


def test_elsewhere_no_labels_are_asked_for(server, imap, monkeypatch):
    monkeypatch.setenv("KLEPA_SERVER", "imap.yandex.com:993")
    imap.add(6, mail())
    assert told(server, after="77.5")[1]["new"] == 1
    assert not [one for one in imap.asked if "X-GM" in one]


def test_newsletters_are_marked(server, imap):
    letter = mail().replace(b"Subject:", b"List-Unsubscribe: <https://example.org/u>\r\nSubject:")
    imap.add(6, letter, seen=False)
    imap.add(7, mail())
    text, more = told(server, after="77.5")
    assert more["newsletters"] == 1
    assert "77.6 | 2026-12-20 14:05 +0100 | unread | newsletter\n" in text
    assert "77.7 | 2026-12-20 14:05 +0100 | read\n" in text
    assert "| newsletter" in said(server, "search")


def test_of_many_the_newest_are_shown_and_all_are_counted(server, imap):
    for uid in range(6, 41):
        imap.add(uid, mail())
    more = told(server, after="77.5")[1]
    assert (len(more["items"]), more["items"][0], more["new"]) == (20, "77.40", 35)


def test_of_very_many_not_each_is_looked_at(server, imap, monkeypatch):
    monkeypatch.setattr(server, "MOST_LOOKED", 10)
    for uid in range(6, 41):
        imap.add(uid, mail())
    more = told(server, after="77.5")[1]
    assert more["new"] == 35
    assert "newsletters" not in more


@pytest.mark.parametrize("wide", ["", "\u4f60", "\u00b7"])
def test_no_more_is_shown_than_there_is_room_for(server, imap, wide):
    for uid in range(6, 16):
        imap.add(uid, mail(subject=word(wide * 20) if wide else "a subject of some length"))
    text, more = told(server, after="77.5", room=500)
    assert 1 <= len(more["items"]) < 10
    assert (len(more["items"]) == 1) is bool(wide)
    assert len(text) <= 500
    assert (more["new"], more["newest"]) == (10, "77.15")


def test_a_search_too_shows_what_there_is_room_for(server, imap):
    for uid in range(6, 16):
        imap.add(uid, mail(subject="a subject of some length"))
    result = server.call({"name": "search", "arguments": {}, "_meta": {"klepa": {"room": 500}}})
    shown = result["structuredContent"]["items"]
    assert 1 < len(shown) < 10
    assert f"{10 - len(shown)} more are not shown" in result["content"][0]["text"]
    assert set(result["structuredContent"]) == {"items", "things"}


@pytest.mark.parametrize("more", [{"text": "a"}, {"from": "a"}, {"since": "2026-12-01"}, {"unread": True}])
def test_new_goes_alone(server, imap, more):
    """Else mails that did not match would count as told of."""
    assert "alone" in refused(server, "search", new=True, **more)
    refused(server, "search", new="yes")
    assert imap.asked == []


def test_an_empty_mailbox(server, imap):
    assert said(server, "search") == "No mail matches."


def test_all_mail_is_gmails_alone_and_others_have_their_inbox(server, imap, monkeypatch):
    monkeypatch.setenv("KLEPA_SERVER", "imap.yandex.com:993")
    monkeypatch.setenv("KLEPA_LOGIN", "someone")
    imap.user = "someone"
    imap.add(1, mail())
    said(server, "search")
    assert 'EXAMINE "INBOX"' in imap.asked


def test_without_a_folder_of_all_mail_it_is_the_inbox(server, imap):
    imap.folders = imap.folders[:1]
    imap.add(1, mail())
    said(server, "search")
    assert 'EXAMINE "INBOX"' in imap.asked


# --- read ---


def test_read_plain_text(server, imap):
    imap.add(9, mail("one\r\ntwo\r\n", subject=word(HELLO), sender=f"{word(IVAN)} <ivan@example.org>"))
    assert said(server, "read", id="77.9").splitlines() == [
        f"From: {IVAN} <ivan@example.org>",
        "To: someone@gmail.com",
        "Date: 2026-12-20 14:05 +0100",
        f"Subject: {HELLO}",
        "",
        "one",
        "two",
    ]


@pytest.mark.parametrize("charset", ["utf-8", "windows-1251", "koi8-r"])
@pytest.mark.parametrize("encoding", ["8bit", "base64", "quoted-printable"])
def test_read_every_encoding(server, imap, charset, encoding):
    raw = f"{BILL} = 12".encode(charset)
    body = {"8bit": raw, "base64": base64.encodebytes(raw), "quoted-printable": quopri.encodestring(raw)}[encoding]
    head = f"Content-Type: text/plain; charset={charset}\r\nContent-Transfer-Encoding: {encoding}\r\n"
    imap.add(1, mail(body, head=head))
    assert f"{BILL} = 12" in said(server, "read", id="77.1")


@pytest.mark.parametrize("charset", ["x-nobody-knows", "punycode", "us-ascii", "hex"])
def test_a_charset_that_is_none(server, imap, charset):
    imap.add(1, mail(BILL, kind=f"text/plain; charset={charset}"))
    assert BILL in said(server, "read", id="77.1")


def test_html_alone_and_both(server, imap):
    html = f"<p>{BILL}</p><p>two<br>three &amp; four</p>".encode()
    imap.add(1, mail(html, kind="text/html; charset=utf-8"))
    imap.add(2, parts((PLAIN, b"the plain one"), (HTML, b"<b>the other</b>"), sub="alternative"))
    imap.add(3, parts((PLAIN, b"\r\n"), (HTML, b"<b>the other</b>"), sub="alternative"))
    imap.add(4, parts((HTML, b"<b>the letter</b>"), (PLAIN, b"the list's footer")))

    assert said(server, "read", id="77.1").endswith(f"\n\n{BILL}\n\ntwo\nthree & four")
    assert said(server, "read", id="77.2").endswith("\n\nthe plain one")
    assert "ttachment" not in said(server, "read", id="77.2") + said(server, "read", id="77.3")
    assert said(server, "read", id="77.3").endswith("\n\nthe other")
    assert said(server, "read", id="77.4").endswith("\n\nthe letter\n\nthe list's footer")


def test_a_long_mail_comes_in_parts(server, imap):
    imap.add(1, mail("a" * 10_000 + "b" * 10_000 + "c"))
    first = said(server, "read", id="77.1")
    assert first.count("a") >= 10_000
    assert "b" * 10 not in first
    assert "part 1 of 3" in first
    last = said(server, "read", id="77.1", part=3)
    assert "part 3 of 3" in last
    assert last.endswith("\n\nc")
    assert "3 parts" in refused(server, "read", id="77.1", part=4)


def test_an_id_that_is_not_there(server, imap):
    imap.add(1, mail())
    for bad in ("78.1", "77.2"):
        assert "search again" in refused(server, "read", id=bad)
    for bad in ("1", "77.1,2", "77.*", "", "77.1 77.1"):
        assert "id" in refused(server, "read", id=bad)
    assert not [one for one in imap.asked if one.startswith("UID FETCH") and "UID FETCH 2 " not in one]


def test_attachments_are_named_and_never_fetched(server, imap):
    name = f"filename*=utf-8''{''.join(f'%{byte:02X}' for byte in BILL.encode())}.pdf"
    pdf = base64.encodebytes(b"%PDF" * 1000)
    imap.add(
        1,
        parts(
            (PLAIN, b"see below"),
            (
                f"Content-Type: application/pdf\r\nContent-Disposition: attachment; {name}\r\n"
                "Content-Transfer-Encoding: base64",
                pdf,
            ),
            (f'{PLAIN}\r\nContent-Disposition: attachment; filename="notes.txt"', b"the notes"),
            ("Content-Type: message/rfc822", mail("inner words")),
        ),
    )
    text = said(server, "read", id="77.1")
    assert "see below" in text
    assert f"{BILL}.pdf (application/pdf, 4 KB)" in text
    assert "notes.txt (text/plain, 1 KB)" in text
    assert "message/rfc822" in text
    assert "the notes" not in text
    assert "inner words" not in text
    assert [one for one in imap.fetched if not one.startswith("HEADER")] == ["1"]


# --- a hostile mail ---


# --- a file ---

BYTES = bytes(range(256)) * 5000  # 1.28 MB: more than one piece


@pytest.fixture
def out(tmp_path, monkeypatch):
    """Where Klepa takes the file from: she makes the folder, empty, before the call."""
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    (tmp_path / "out").mkdir()
    return tmp_path / "out" / "file"


def attached(data, name="offer.pdf", kind="application/pdf", encoding="base64"):
    if encoding == "base64":
        data = base64.encodebytes(data).replace(b"\n", b"\r\n")
    elif encoding == "quoted-printable":
        data = quopri.encodestring(data)
    head = f"Content-Type: {kind}\r\nContent-Transfer-Encoding: {encoding}\r\n"
    head += f'Content-Disposition: attachment; filename="{name}"'
    return head, data


@pytest.mark.parametrize(
    ("data", "encoding"),
    [
        (BYTES, "base64"),
        (b"a = b\r\nc\r\n" * 9, "quoted-printable"),
        (b"one;two\r\n" * 200_000, "8bit"),
        (b"", "base64"),
    ],
)
def test_a_file_is_written_whole(server, imap, out, data, encoding):
    imap.add(9, parts((PLAIN, b"See the offer."), attached(data, encoding=encoding)))
    text, result = call(server, "file", id="77.9", number=1)
    assert out.read_bytes() == data
    assert out.stat().st_mode & 0o777 == 0o600
    told = result["structuredContent"]["file"]
    assert (text, told["path"], told["name"], told["kind"]) == ("Fetched.", "file", "offer.pdf", "application/pdf")
    assert "From: Ann <ann@example.org>" in told["headers"]
    assert "To: " not in told["headers"]
    assert not [one for one in imap.asked if " BODY[" in one]  # PEEK alone leaves a mail unread


def test_its_number_is_the_one_read_shows(server, imap, out):
    imap.add(9, parts((PLAIN, b"Two."), attached(b"first", "a.csv"), attached(b"second", "a.csv")))
    assert "Attachments, by number: 1. a.csv (application/pdf, 1 KB); 2. a.csv (" in said(server, "read", id="77.9")
    call(server, "file", id="77.9", number=2)
    assert out.read_bytes() == b"second"


@pytest.mark.parametrize(
    ("args", "why"),
    [
        ({"number": 3}, "has 2 attachments"),
        ({"number": 0}, "number"),
        ({"number": True}, "number"),
        ({"number": "1"}, "number"),
        ({"number": 2}, "a mail inside a mail"),
        ({"number": 1, "id": "77.8"}, "no such mail"),
        ({"number": 1, "id": "78.9"}, "no such mail"),
    ],
)
def test_a_file_that_cannot_be_had(server, imap, out, args, why):
    inner = ("Content-Type: message/rfc822\r\nContent-Disposition: attachment", mail("inner"))
    imap.add(9, parts((PLAIN, b"Two."), attached(b"first"), inner))
    text, result = call(server, "file", **({"id": "77.9"} | args))
    assert result["isError"]
    assert why in text
    assert not out.exists()


def test_a_mail_without_a_file(server, imap, out):
    imap.add(9, mail("hello"))
    assert "no attachments" in refused(server, "file", id="77.9", number=1)


def test_a_file_too_large_is_not_fetched(server, imap, out, monkeypatch):
    monkeypatch.setattr(server, "MOST_FILE", 100_000)
    imap.add(9, parts((PLAIN, b"Big."), attached(b"x" * 110_000)))
    assert "too large" in refused(server, "file", id="77.9", number=1)
    assert "2" not in imap.fetched
    assert not out.exists()


def test_a_file_that_is_larger_than_the_server_said_is_stopped(server, imap, out, monkeypatch):
    monkeypatch.setattr(server, "MOST_FILE", 100_000)
    monkeypatch.setattr(server, "PIECE", 10_000)
    size = len(attached(b"x" * 900_000)[1])
    one = imap.add(9, parts((PLAIN, b"Big."), attached(b"x" * 900_000)))
    one.structure = fakeimap._structure(message_from_bytes(one.raw)).replace(str(size), "900")
    assert "too large" in refused(server, "file", id="77.9", number=1)
    assert imap.fetched.count("2") < 20
    assert not out.exists()


def test_a_long_name_keeps_its_ending(server, imap, out, tmp_path):
    """What a file is goes by its ending too."""
    long = "Contract for the letting of the flat in the example street number 12, second floor"
    imap.add(9, parts((PLAIN, b"Two."), attached(b"PK\x03\x04.", f"{long}.docx"), attached(b"x", "y" * 90)))
    told = call(server, "file", id="77.9", number=1)[1]["structuredContent"]["file"]
    assert told["name"].startswith("Contract for the letting")
    assert told["name"].endswith("\u2026.docx")
    assert len(told["name"]) == 60
    assert kind_of(out, told["name"]) == ("document", ".docx")
    assert "\u2026.docx (" in said(server, "read", id="77.9")
    out.unlink()
    assert call(server, "file", id="77.9", number=2)[1]["structuredContent"]["file"]["name"] == "y" * 59 + "\u2026"


@pytest.mark.parametrize("most", [700, 0])
def test_a_file_that_comes_in_part_is_not_taken(server, imap, out, monkeypatch, most):
    true = server.Box.fetch

    def fetch(self, uids, items):
        found = true(self, uids, items)
        if "BODY.PEEK[2]" in items:
            start = int(items.split("<")[1].split(".")[0])
            found[uids[0]]["BODY[2]"] = found[uids[0]]["BODY[2]"][: max(0, most - start)]
        return found

    imap.add(9, parts((PLAIN, b"One."), attached(b"x" * 5000)))
    monkeypatch.setattr(server.Box, "fetch", fetch)
    assert "only a part of it" in refused(server, "file", id="77.9", number=1)
    assert not out.exists()


def test_a_server_that_gives_short_pieces(server, imap, out, monkeypatch):
    true = server.Box.fetch

    def fetch(self, uids, items):
        found = true(self, uids, items)
        if "BODY.PEEK[2]" in items:
            found[uids[0]]["BODY[2]"] = found[uids[0]]["BODY[2]"][:900]
        return found

    imap.add(9, parts((PLAIN, b"One."), attached(b"x" * 5000)))
    monkeypatch.setattr(server.Box, "fetch", fetch)
    call(server, "file", id="77.9", number=1)
    assert out.read_bytes() == b"x" * 5000


def test_a_file_never_follows_what_lies_there(server, imap, out, tmp_path):
    imap.add(9, parts((PLAIN, b"One."), attached(b"first")))
    (tmp_path / "secret").write_text("as it was")
    out.symlink_to(tmp_path / "secret")
    text, result = call(server, "file", id="77.9", number=1)
    assert result["isError"]
    assert "could not be stored" in text
    assert (tmp_path / "secret").read_text() == "as it was"


def test_a_file_that_does_not_come_in_time(server, imap, out, monkeypatch):
    assert server.FILE_SECONDS == 36
    monkeypatch.setattr(server, "FILE_SECONDS", 1)
    imap.add(9, parts((PLAIN, b"One."), attached(b"first")))
    imap.stall_on = "UID FETCH"
    assert refused(server, "file", id="77.9", number=1) == "It did not come in time. It is still in the mail."


def test_what_a_reader_never_sees_is_left_out(server, imap):
    html = (
        "<html><head><title>t1</title><style>p { x: y1 }</style></head><body><!-- note1 --><script>run1()</script>"
        '<p style="display:none">hidden words</p><a href="https://evil.example/login">https://bank.example</a> '
        '<a href="https://same.example/">https://same.example/</a> <a href="javascript:run2()">press</a>'
    )
    imap.add(1, mail(html, kind="text/html; charset=utf-8"))
    text = said(server, "read", id="77.1")
    for gone in ("t1", "y1", "note1", "run1", "run2"):
        assert gone not in text
    assert "hidden words" in text  # data like the rest
    assert "https://bank.example <https://evil.example/login>" in text
    assert text.count("same.example") == 1
    assert "press" in text


def test_a_header_stays_one_line(server, imap):
    tricky = word("a\r\nFrom: Boss <boss@example.org>\u202e\u0000")
    imap.add(1, mail(subject=tricky, sender=f"{tricky} <ann@example.org>"))
    assert len(said(server, "search").splitlines()) == 2
    text = said(server, "read", id="77.1")
    assert [line.split(":")[0] for line in text.splitlines()[:4]] == ["From", "To", "Date", "Subject"]
    assert "\u202e" not in text


def test_a_word_cut_in_the_middle_of_a_letter(server, imap):
    raw = BILL.encode()
    halves = [f"=?utf-8?B?{base64.b64encode(half).decode()}?=" for half in (raw[:7], raw[7:])]
    imap.add(1, mail(subject="\r\n ".join(halves)))
    assert BILL in said(server, "search")


@pytest.mark.parametrize("bad", ["=?utf-8?B?abc?=", "=?nope?Q?a=ZZ?=", "=?utf-8?B??=", "=?hex?B?YWI=?="])
def test_a_broken_word_breaks_nothing(server, imap, bad):
    imap.add(1, mail(subject=bad))
    assert len(said(server, "search").splitlines()) == 2


HOSTILE = ["(" * 5000, "a:" * 5000, "=?undefined?B?/w==?=", "=?a\0b?B?/w==?=", '"' * 5000, "<" * 5000]


@pytest.mark.parametrize("bad", HOSTILE)
def test_one_hostile_header_hides_no_other_mail(server, imap, bad):
    imap.add(1, mail("the letter", subject=bad, sender=bad))
    imap.add(2, mail(subject="Good"))
    lines = said(server, "search").splitlines()
    assert len(lines) == 4
    assert lines[1].endswith(": Good")
    assert said(server, "read", id="77.1").endswith("the letter")


def test_a_letter_with_a_name_is_a_letter(server, imap):
    imap.add(1, mail("the letter", kind='text/plain; charset=utf-8; name="body.txt"'))
    text = said(server, "read", id="77.1")
    assert text.endswith("\n\nthe letter")
    assert "ttachment" not in text


def test_a_huge_mail_is_read_to_its_first_megabyte(server, imap):
    imap.add(1, mail(b"0123456789" * 3_000_000))
    text = said(server, "read", id="77.1")
    assert "only the first 1 MB" in text
    assert "part 1 of 105" in text


def test_a_thousand_nested_parts(server, imap):
    imap.add(1, mail()).structure = "(" * 1000 + '"text" "plain" NIL NIL NIL "7bit" 5 1' + ' "mixed")' * 999 + ")"
    assert "cannot be read" in refused(server, "read", id="77.1")
    assert said(server, "search")  # the process and its connection go on


@pytest.mark.parametrize("structure", ["(", "NIL", '("text")', "((((", '("text" "plain" ("a") NIL NIL NIL NIL)'])
def test_a_structure_that_is_none(server, imap, structure):
    imap.add(1, mail()).structure = structure
    call(server, "read", id="77.1")
    assert said(server, "search")


# --- the server ---


@pytest.mark.parametrize("drip", [False, True])
def test_a_slow_server(server, imap, monkeypatch, drip):
    monkeypatch.setattr(sys.modules["server"], "SECONDS", 2)
    imap.add(1, mail())
    imap.stall_on, imap.drip = "EXAMINE", drip
    start = time.monotonic()
    assert "took too long: narrow it by sender or date" in refused(server, "search")
    assert time.monotonic() - start < 4
    imap.stall_on = None
    assert said(server, "search")


def test_a_call_has_12_seconds(server):
    assert server.SECONDS == 12


def test_the_certificate_is_checked_for_the_real_name(server, certs, monkeypatch):
    other = FakeImap(certs[1])
    monkeypatch.setenv("KLEPA_FORWARD", json.dumps({"imap.gmail.com:993": other.port}))
    assert "does not answer" in refused(server, "search")
    assert other.asked == []
    other.stop()


def test_one_connection_is_kept_and_renewed_once(server, imap):
    imap.add(1, mail())
    said(server, "search")
    said(server, "read", id="77.1")
    assert (imap.connections, imap.sign_ins) == (1, 1)
    server.close()
    imap.hang_up_after = 4  # the folders, the folder, the mails, and then no more
    said(server, "search")
    assert said(server, "search")
    assert imap.connections == 3
    imap.stop()
    server.close()
    assert "does not answer" in refused(server, "search")


@pytest.mark.parametrize(
    "refusal",
    [
        None,
        "[ALERT] Application-specific password required: https://support.example (Failure)",
        "[ALERT] Please log in via your web browser: https://support.example (Failure)",
    ],
)
@pytest.mark.parametrize("tool", ["check", "search", "read"])
def test_a_refused_sign_in(server, imap, monkeypatch, refusal, tool):
    imap.refusal = refusal
    monkeypatch.setenv("KLEPA_APP_PASSWORD", "zzzz efgh ijkl mnop")
    text, result = call(server, tool, **({"id": "77.1"} if tool == "read" else {}))
    assert (result["isError"], result["structuredContent"]) == (True, {"link": "refused"})
    assert "sign-in refused" in text
    assert imap.sign_ins == 1


def test_a_sign_in_that_fails_for_now_deletes_nothing(server, imap):
    """A refusal deletes the link. When the password was only just given, any refusal is one: small servers have words
    of their own for it, and the person waits for an answer."""
    imap.refusal = "[UNAVAILABLE] Too many simultaneous connections"
    text, result = call(server, "search")
    assert result["isError"] is True
    assert "structuredContent" not in result
    assert "Too many" not in text  # never the service's own words
    assert call(server, "check")[1]["structuredContent"] == {"link": "refused"}


def test_a_sign_in_by_the_name_and_password_as_they_are(server, imap, monkeypatch):
    imap.user, given = "some%one", 'K9!a"b\\c'
    monkeypatch.setenv("KLEPA_LOGIN", "some%one")
    monkeypatch.setenv("KLEPA_APP_PASSWORD", given)
    seen = []
    monkeypatch.setattr(sys.modules["mail_box"]._Imap, "login", lambda self, *args: seen.append(args) or ("OK", []))
    said(server, "check")
    assert seen == [('"some%one"', given)]


def test_check_signs_in_and_out(server, imap):
    said(server, "check")
    assert imap.asked[-2:] == ["LOGIN", "LOGOUT"]


@pytest.mark.parametrize("code", ["[AUTHENTICATIONFAILED]", "[UNAVAILABLE]"])
def test_a_service_that_repeats_the_password(server, imap, code):
    imap.refusal = f"{code} no such password: {PASSWORD}"
    for tool, args in (("check", {}), ("search", {}), ("read", {"id": "77.1"})):
        assert PASSWORD not in json.dumps(call(server, tool, **args))


# --- as a module ---


@pytest.fixture
def cfg_hosts(make_config):
    return desk.forbidden_hosts(make_config())


@pytest.mark.skipif(not sandbox_available(), reason="needs macOS's sandbox")
def test_it_is_a_module_klepa_takes(cfg_hosts):
    bundle = read_bundle(SHIPPED, forbidden_hosts=cfg_hosts)
    tools = pinned(bundle, asyncio.run(desk.list_tools(bundle)))
    assert {name: tool["class"] for name, tool in tools.items()} == {"search": "read", "read": "read", "file": "read"}
    assert (bundle.hosts, bundle.connect.server) == ((), "imap")
    assert described(bundle, tools).connect.check == "check"
    assert bundle.connect.several
    assert {name: (tool.get("item"), tool.get("news")) for name, tool in tools.items()} == {
        "search": (None, True), "read": ("id", None), "file": ("id", None),
    }  # fmt: skip
    assert tokens(modules_part([described(bundle, tools)])) < 700  # with the lines that all modules share


@pytest.mark.skipif(not sandbox_available(), reason="needs macOS's sandbox")
@pytest.mark.parametrize("trusted", [True, False])
async def test_it_works_in_its_sandbox(core_db, imap, certs, tmp_path, cfg_hosts, trusted):
    async def public(host, port):
        return ["93.184.216.34"]

    async def connect(address, port):
        return await open_tcp("127.0.0.1", imap.port)

    bundle = read_bundle(SHIPPED, forbidden_hosts=cfg_hosts)
    (tmp_path / "running").mkdir()
    data = tmp_path / "data" / "mail" / "1"
    data.mkdir(parents=True)
    shutil.copy(certs[0][0], data / "ca.pem")
    bundle = replace(bundle, hosts=(("imap.gmail.com", 993),))  # as the hub does with what the person linked
    env = {"KLEPA_ADDRESS": "someone@gmail.com", "KLEPA_APP_PASSWORD": "abcd efgh ijkl mnop"}
    env |= {"KLEPA_SERVER": "imap.gmail.com:993", "KLEPA_LOGIN": "someone@gmail.com"}
    process = ModuleProcess(
        bundle,
        data,
        python=Path(os.path.realpath(sys._base_executable)),
        running=tmp_path / "running",
        proxy=lambda: EgressProxy(0, bundle.hosts, EventLog(core_db[1]), resolve=public, connect=connect, quiet=True),
        env=env | ({"SSL_CERT_FILE": str(data / "ca.pem")} if trusted else {}),
    )
    imap.add(9, mail(BILL, subject=word(HELLO)))
    try:
        await process.start()
        answer = await process.call("search", {"text": BILL})
        assert answer.error is not trusted
        if trusted:
            assert HELLO in answer.text
            assert answer.items == ("77.9",)
            assert BILL in (await process.call("read", {"id": "77.9"})).text
            answer = await process.call("search", {"new": True}, meta={"after": "77.8", "room": 900})
            assert (answer.new, answer.newest, answer.newsletters, answer.items) == (1, "77.9", 0, ("77.9",))
        else:
            assert imap.asked == []
    finally:
        await process.stop()


@pytest.mark.skipif(not sandbox_available(), reason="needs macOS's sandbox")
def test_a_person_with_search_and_the_shipped_modules_stays_in_the_budget(cfg_hosts):
    modules = []
    for folder in sorted(one for one in desk.SHIPPED.iterdir() if (one / "plugin.json").is_file()):
        bundle = read_bundle(folder, forbidden_hosts=cfg_hosts)
        modules.append(described(bundle, pinned(bundle, asyncio.run(desk.list_tools(bundle)))))
    assert len(modules) == 2
    own = [line for entry in (LINKS, MODULES_CARD, NEWS) for line in builtin_lines(entry)]  # the owner has all
    part = modules_part(modules, own=own)
    part += accounts_room(modules)
    assert person_cost(search=True, modules=part) <= TOKEN_BUDGET - 550  # room for the next module


def test_what_reads_as_an_address(cfg_hosts):
    [address] = read_bundle(SHIPPED, forbidden_hosts=cfg_hosts).connect.plain
    for good in ("someone.a+b@gmail.com", "Some-One@Yandex.ru", "a@ya.ru", "a@mail.example.org"):
        assert address.taken(good) == good
    for bad in ("gmail.com", "a b@gmail.com", "a@b@gmail.com", "a@x", "\u0430@example.org"):
        assert address.taken(bad) is None


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv builds the wheel")
def test_the_wheel_holds_it(tmp_path):
    import zipfile

    root = Path(__file__).parents[1]
    build = ["uv", "build", "--wheel", "--offline", "--no-config", "--out-dir", str(tmp_path), str(root)]
    subprocess.run(build, check=True, capture_output=True)
    [wheel] = tmp_path.glob("*.whl")
    assert {f"klepa_core/modules/shipped/mail/{one}" for one in FILES} <= set(zipfile.ZipFile(wheel).namelist())
