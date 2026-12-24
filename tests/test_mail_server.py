"""Finding a mailbox's server (#880). A wrong answer sends a password to a stranger, so what is refused matters most.
Nothing here leaves this machine."""

import asyncio
import json
import shutil
import ssl

import pytest

from fakeimap import FakeImap, certificate
from klepa_core.events import EventLog
from klepa_core.host.egress import open_tcp
from klepa_core.modules import mailserver
from klepa_core.modules.mailserver import Ending, Finder, Found, look, near_miss, of_table

LIST = """<?xml version="1.0" encoding="UTF-8"?>
<clientConfig version="1.1"><emailProvider id="example.org">
  <incomingServer type="pop3"><hostname>pop.example.org</hostname><port>995</port><socketType>SSL</socketType>
    <username>%EMAILADDRESS%</username><authentication>password-cleartext</authentication></incomingServer>
  <incomingServer type="imap"><hostname>{host}</hostname><port>{port}</port><socketType>{socket}</socketType>
    <username>{user}</username><authentication>OAuth2</authentication><authentication>{auth}</authentication>
  </incomingServer>
</emailProvider></clientConfig>"""


def listed(host="mx7.example.org", port=993, socket="SSL", user="%EMAILADDRESS%", auth="password-cleartext"):
    return 200, LIST.format(host=host, port=port, socket=socket, user=user, auth=auth).encode()


class Net:
    """The two services Core asks, and the servers there are."""

    def __init__(self):
        self.mx, self.list, self.asked = [], (404, b""), []
        self.servers = {}  # host -> what a look at it finds; "dead" for all others
        self.looked = []

    async def fetch(self, url):
        self.asked.append(url)
        if url.startswith("https://cloudflare-dns.com/"):
            if self.mx is None:
                raise OSError
            answer = [{"name": "x", "type": 15, "data": one} for one in self.mx]
            return 200, json.dumps({"Status": 0, "Answer": answer}).encode()
        assert url.startswith("https://autoconfig.thunderbird.net/v1.1/")
        if self.list is None:
            raise TimeoutError
        return self.list

    async def look(self, host):
        self.looked.append(host)
        return self.servers.get(host, "dead")

    def find(self, address, named=None):
        return asyncio.run(Finder(self.fetch, self.look, forbidden_hosts={"api.klepa.example"}).find(address, named))


@pytest.fixture
def net():
    return Net()


@pytest.mark.parametrize(
    ("address", "server", "login", "service"),
    [
        ("Ann@Gmail.com", "imap.gmail.com:993", "Ann@Gmail.com", "gmail"),
        ("ann@yandex.com.tr", "imap.yandex.com:993", "ann", "yandex"),
        ("ann@ya.ru", "imap.yandex.com:993", "ann", "yandex"),
        ("ann@me.com", "imap.mail.me.com:993", "ann", "icloud"),
        ("ann@bk.ru", "imap.mail.ru:993", "ann@bk.ru", "mailru"),
    ],
)
def test_a_service_of_the_table_is_asked_of_nobody(net, address, server, login, service):
    net.servers[server.removesuffix(":993")] = "ok"
    assert net.find(address, "imap.evil.example") == Found(server, login, service, known=True)
    assert net.asked == []
    assert of_table(address) == (server, login)


def test_a_known_service_that_does_not_answer_is_for_later(net):
    assert net.find("ann@gmail.com") == Ending("later")


@pytest.mark.parametrize(
    ("address", "kind"),
    [
        ("ann@outlook.com", "browser"),
        ("ann@hotmail.co.uk", "browser"),
        ("ann@live.com", "browser"),
        ("ann@proton.me", "no_imap"),
    ],
)
def test_a_service_that_takes_no_password_is_said_at_once(net, address, kind):
    assert net.find(address, "imap.example.org") == Ending(kind)
    assert (net.asked, net.looked, of_table(address)) == ([], [], None)


@pytest.mark.parametrize(
    ("mx", "server", "service"),
    [
        (["20 alt1.aspmx.l.google.com.", "10 aspmx.l.google.com."], "imap.gmail.com:993", "gmail"),
        (["10 mx.yandex.net."], "imap.yandex.com:993", "yandex"),
        (["10 emx.mail.ru."], "imap.mail.ru:993", "mailru"),
    ],
)
def test_a_domain_of_ones_own_is_known_by_where_its_mail_goes(net, mx, server, service):
    net.mx, net.servers = mx, {server.removesuffix(":993"): "ok"}
    assert net.find("ann@example.org") == Found(server, "ann@example.org", service, known=True)


def test_a_domain_of_ones_own_at_a_service_that_takes_no_password(net):
    net.mx = ["0 example-org.mail.protection.outlook.com."]
    assert net.find("ann@example.org") == Ending("browser")
    net.mx = ["10 mail.protonmail.ch."]
    assert net.find("ann@example.org") == Ending("no_imap")


@pytest.mark.parametrize("mx", [["10 notgoogle.com."], ["10 l.google.com.evil.example."], ["nonsense"], [7], []])
def test_only_a_services_own_names_count_in_mx(net, mx):
    net.mx = mx
    assert net.find("ann@example.org") == Ending("none")


def test_the_list_says_the_server_and_the_name(net):
    net.list, net.servers = listed(), {"mx7.example.org": "ok"}
    assert net.find("ann@example.org") == Found("mx7.example.org:993", "ann@example.org", "other", known=True)
    net.list, net.servers = listed("mail.%EMAILDOMAIN%", user="%EMAILLOCALPART%"), {"mail.example.org": "ok"}
    assert net.find("ann@example.org") == Found("mail.example.org:993", "ann", "other", known=True)
    net.list, net.servers = listed("imap.yandex.com", user="%EMAILLOCALPART%"), {"imap.yandex.com": "ok"}
    assert net.find("ann@narod.ru") == Found("imap.yandex.com:993", "ann", "yandex", known=True)
    assert all("ann" not in url for url in net.asked)  # the domain goes out, and nothing else of the address


@pytest.mark.parametrize(
    "said",
    [
        listed(port=143),
        listed(socket="STARTTLS"),
        listed("%REALNAME%.example.org"),
        listed(user="%REALNAME%"),
        listed(user='a" "b'),
        listed(user="a\nb"),
        listed("localhost"),
        listed("10.0.0.1"),
        listed("api.klepa.example"),
        (200, b"<html>no list"),
        (200, b'<!DOCTYPE x [<!ENTITY a "b">]>' + listed()[1]),
        (200, LIST.format(host="mx7.example.org", port=993, socket="SSL", user="a", auth="x").encode("utf-16")),
        (302, b""),
    ],
)
def test_what_the_list_says_is_taken_only_whole(net, said):
    net.list = said
    net.servers = dict.fromkeys(("mx7.example.org", "localhost", "10.0.0.1", "api.klepa.example"), "ok")
    assert net.find("ann@example.org") == Ending("none")


def test_a_service_the_list_knows_to_want_a_browser(net):
    net.list = listed(auth="OAuth2")
    assert net.find("ann@example.org") == Ending("browser")


def test_a_listed_server_that_takes_no_password(net):
    net.list, net.servers = listed("outlook.office365.com"), {"outlook.office365.com": "ok"}
    assert net.find("ann@example.org") == Ending("browser")


@pytest.mark.parametrize("said", [(404, b""), None])
def test_a_guess_is_said_to_be_one(net, said):
    net.list, net.servers = said, {"mail.example.org": "ok"}
    assert net.find("ann@example.org") == Found("mail.example.org:993", "ann@example.org", "other", known=False)
    assert net.looked == ["imap.example.org", "mail.example.org"]


def test_dns_that_does_not_answer_does_not_stop_the_search(net):
    net.mx, net.servers = None, {"imap.example.org": "ok"}
    assert net.find("ann@example.org") == Found("imap.example.org:993", "ann@example.org", "other", known=False)


@pytest.mark.parametrize(
    ("domain", "meant"),
    [
        ("gmial.com", "gmail.com"),
        ("gmail.co", "gmail.com"),
        ("gmal.com", "gmail.com"),
        ("yandex.ry", "yandex.ru"),
        ("yandx.ru", "yandex.ru"),
        ("icloud.co", "icloud.com"),
        ("iclould.com", "icloud.com"),
        ("googlemial.com", "googlemail.com"),
        ("protonmail.co", "protonmail.com"),
        ("mail.example.org", None),
        ("mail.kz", None),
        ("vk.ru", None),
        ("me.co", None),
        ("example.org", None),
    ],
)
def test_a_mistyped_domain(domain, meant):
    assert near_miss(domain) == meant


def test_a_mistyped_domain_is_never_guessed_at(net):
    """Whoever holds gmial.com may well run a mail server there that takes any password."""
    net.servers = {"imap.gmial.com": "ok", "mail.gmial.com": "ok"}
    assert net.find("ann@gmial.com") == Ending("near", "ann@gmail.com")
    assert net.looked == []
    net.list = None  # it may be a real one that the list would know
    assert net.find("ann@gmial.com") == Ending("later")
    # the list knows a real one, and a person may name the server on purpose: they see it in the question
    net.list, net.servers = listed("imap.mail.example"), {"imap.mail.example": "ok", "imap.gmial.com": "ok"}
    assert net.find("ann@ymail.com").known
    assert net.find("ann@gmial.com", "imap.gmial.com") == Found("imap.gmial.com:993", "ann@gmial.com", "other", False)


def test_a_server_the_person_names(net):
    net.servers = {"box.example.net": "ok", "nas.example.net": "private", "imap.gmail.com": "ok"}
    assert net.find("ann@example.org", "Box.example.net.") == Found(
        "box.example.net:993", "ann@example.org", "other", False
    )
    assert net.find("ann@example.org", "imap.gmail.com").service == "gmail"
    assert net.find("ann@example.org", "nas.example.net") == Ending("home")
    for wrong in ("localhost", "10.0.0.1", "api.klepa.example", "gone.example.net"):
        assert net.find("ann@example.org", wrong) == Ending("none"), wrong
    assert net.asked == []
    assert net.find("ann@example.org", "outlook.office365.com") == Ending("browser")


def test_a_server_that_lets_nobody_in_with_a_password(net):
    net.servers = {"imap.example.org": "no_password"}
    assert net.find("ann@example.org") == Ending("browser")


def test_the_search_ends(net, monkeypatch):
    async def slow(url):
        await asyncio.sleep(60)

    monkeypatch.setattr(mailserver, "SEARCH_SECONDS", 0.05)
    net.fetch = slow
    assert net.find("ann@example.org") == Ending("later")


# --- a look at the server itself ---


@pytest.fixture(scope="module")
def certs(tmp_path_factory):
    if shutil.which("openssl") is None:
        pytest.skip("openssl makes the server's certificate")
    folder = tmp_path_factory.mktemp("certs")
    return certificate(folder, "imap.example.org"), certificate(folder, "other.example.org")


@pytest.fixture
def seen(certs, core_db):
    """`seen(host, addresses)`: a look at the test server, whose name gives these addresses."""
    server = FakeImap(certs[0])
    tls = ssl.create_default_context(cafile=str(certs[0][0]))

    def go(host="imap.example.org", addresses=("93.184.216.34",)):
        async def resolve(name, port):
            return list(addresses)

        async def connect(address, port):
            assert (address, port) == ("93.184.216.34", 993)
            return await open_tcp("127.0.0.1", server.port)

        return asyncio.run(look(host, EventLog(core_db[1]), tls=tls, resolve=resolve, connect=connect))

    go.server = server
    yield go
    server.stop()


def test_a_look_at_a_server(seen):
    assert seen() == "ok"
    assert seen.server.asked == []  # nobody signs in before the person said yes
    assert seen(addresses=("192.168.1.5",)) == "private"
    assert seen(addresses=("93.184.216.34", "127.0.0.1")) == "private"


def test_a_certificate_for_another_name_is_no_server(seen):
    assert seen("other.example.org") == "dead"


def test_a_server_that_says_it_takes_no_password(seen, monkeypatch):
    monkeypatch.setattr(FakeImap, "_capability", lambda self, rest: ["* CAPABILITY IMAP4rev1 LOGINDISABLED"])
    assert seen() == "no_password"
