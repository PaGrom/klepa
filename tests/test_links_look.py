"""One look at a link (#737): what is asked for, what is not, and what is left when it ends."""

import asyncio
import json
import logging
import os
import ssl
import tempfile
from pathlib import Path

import pytest

from fakeimap import certificate
from klepa_core.events import EventLog
from klepa_core.host.egress import open_tcp
from klepa_core.links import look as looking
from klepa_core.links.look import Look, look
from klepa_core.links.price import Own
from klepa_core.processing.sandbox import sandbox_available

PAGE = {"title": "T", "description": "D", "lines": ["words", "more"], "offers": []}
sandboxed = pytest.mark.skipif(not sandbox_available(), reason="sandbox-exec exists on macOS only")


@pytest.fixture
def site(monkeypatch, core_db):
    """The answers of the program by address, and what it was asked."""

    class Site:
        answers, asked = {}, []
        events = EventLog(core_db[1])

        async def ask(self, address, kind, words, seconds, **_):
            self.asked.append((address.url, kind, words))
            answer = self.answers.get(address.url, PAGE)
            if isinstance(answer, Exception):
                raise answer
            return answer

        async def look(self, url, question=None, **more):
            return await look(
                url, question=question, events=self.events, forbidden={"api.telegram.org", "Klepa.Example.org."}, **more
            )

    found = Site()
    found.answers, found.asked = {}, []
    monkeypatch.setattr(looking, "_ask", found.ask)
    monkeypatch.setattr(looking, "sandbox_available", lambda: True)
    return found


async def test_a_page(site):
    assert await site.look("https://www.example.org/a?utm_source=x") == Look("ok", "example.org", "T", "D", "")
    assert site.asked == [("https://www.example.org/a", "page", 1500)]
    assert await site.look("https://example.org/a", question="why?") == Look(
        "ok", "example.org", "T", "D", "words\nmore"
    )
    assert site.asked[1][2] == 60_000
    site.answers["https://example.org/a"] = {**PAGE, "description": ""}
    assert (await site.look("https://example.org/a")).text == "words\nmore"


@pytest.mark.parametrize(
    ("url", "ending"),
    [
        ("http://192.168.1.1/", "refused"),
        ("https://nas.local/", "refused"),
        ("https://api.telegram.org/x", "refused"),
        ("https://klepa.example.org/x", "refused"),
        ("https://chat.whatsapp.com/abc", "one_time"),
        ("https://example.org/unsubscribe?u=1", "one_time"),
    ],
)
async def test_what_may_not_be_opened_is_not_asked_for_at_first_nor_by_a_redirect(site, url, ending):
    assert (await site.look(url)).ending == ending
    assert site.asked == []
    site.answers["http://example.org/"] = {"to": url}
    assert (await site.look("http://example.org/")).ending == ending
    assert len(site.asked) == 1


async def test_a_redirect_never_leaves_https(site):
    site.answers["https://example.org/"] = {"to": "http://example.org/"}
    assert (await site.look("https://example.org/")).ending == "refused"
    assert len(site.asked) == 1


@pytest.mark.parametrize("to", ["https://example.org/accounts/login/?next=a", "https://sso.example.org/sign-in"])
async def test_a_page_that_leads_to_a_sign_in_shows_nothing(site, to):
    """It is not that the person's link was for one use."""
    site.answers["https://example.org/a"] = {"to": to}
    assert (await site.look("https://example.org/a")).ending == "nothing"
    assert len(site.asked) == 1


async def test_four_redirects_and_no_more(site):
    for step in range(5):
        site.answers[f"https://s{step}.example.org/"] = {"to": f"https://s{step + 1}.example.org/"}
    assert (await site.look("https://s0.example.org/")).ending == "unreachable"
    assert len(site.asked) == 5
    assert await site.look("https://s1.example.org/") == Look("ok", "s5.example.org", "T", "D", "")


@pytest.mark.parametrize(
    ("url", "asked"),
    [
        (
            "https://x.com/anna/status/12?lang=en&s=20",
            "https://publish.twitter.com/oembed?omit_script=1&url=https%3A%2F%2Fx.com%2Fanna%2Fstatus%2F12%3Flang%3Den",
        ),
        (
            "https://www.tiktok.com/@anna/video/7123456789012345678",
            "https://www.tiktok.com/oembed?url=https%3A%2F%2Fwww.tiktok.com%2F%40anna%2Fvideo%2F7123456789012345678",
        ),
        (
            "https://old.reddit.com/r/a/comments/1abc/b/",
            "https://www.reddit.com/oembed?url=https%3A%2F%2Fold.reddit.com%2Fr%2Fa%2Fcomments%2F1abc%2Fb%2F",
        ),
    ],
)
async def test_a_post_is_asked_for_where_the_site_shows_posts(site, url, asked):
    seen = await site.look(url)
    assert site.asked == [(asked, "oembed", 1500)]
    assert seen.site in ("x.com", "tiktok.com", "old.reddit.com")
    site.answers[asked] = {"to": "https://chat.whatsapp.com/abc"}
    assert (await site.look(url)).ending == "one_time"


async def test_the_place_for_posts_may_have_moved(site):
    post = "url=https%3A%2F%2Fx.com%2Fanna%2Fstatus%2F12"
    asked, moved = f"https://publish.twitter.com/oembed?omit_script=1&{post}", f"https://publish.x.com/oembed?{post}"
    site.answers[asked] = {"to": moved}
    assert (await site.look("https://x.com/anna/status/12")).site == "x.com"
    assert site.asked == [(asked, "oembed", 1500), (moved, "oembed", 1500)]


@pytest.mark.parametrize(
    "url", ["https://x.com/anna", "https://notx.com/anna/status/12", "https://x.com.example.org/status/1"]
)
async def test_what_is_no_post_there_is_a_page(site, url):
    await site.look(url)
    assert site.asked == [(url, "page", 1500)]


async def test_what_the_program_says_is_cleaned_again(site):
    site.answers["https://example.org/"] = {
        "title": "a\u202e\u0000b\nc" + "t" * 300,
        "description": "d" * 9000,
        "lines": ["a\nb\u200b", " ", 5, None, *("w" * 9000 for _ in range(5000))],
        "offers": "none",
    }
    seen = await site.look("https://example.org/", question="why?")
    assert seen.title.startswith("ab c")
    assert [len(part) for part in (seen.title, seen.description)] == [200, 500]
    first, *others, last = seen.text.split("\n")
    assert (first, last, {len(line) for line in others}) == ("a b", "\u2026", {300})
    assert 11_500 < len(seen.text) <= 12_000
    assert len((await site.look("https://example.org/x")).text) == 0  # its description says what it is
    site.answers["https://example.org/"]["description"] = ""
    assert sum(map(len, (await site.look("https://example.org/")).text.split("\n"))) == 1500


async def test_the_price_of_the_pages_own_data(site):
    offer = ["249.00", "EUR", "https://schema.org/SoldOut"]
    site.answers["https://example.org/"] = {**PAGE, "offers": [offer]}
    for question in (None, "how much?"):
        assert (await site.look("https://example.org/", question=question)).own == Own("249", "EUR", False)
    site.answers["https://example.org/"] = {"title": "T", "description": "", "lines": [], "offers": [offer, 5]}
    assert await site.look("https://example.org/") == Look("ok", "example.org", "T", own=Own("249", "EUR", False))


async def test_a_program_that_says_more_than_it_may_is_cut(site):
    site.answers["https://example.org/"] = {**PAGE, "lines": ["a"] * 2999 + ["b", "c"]}
    assert "c" not in (await site.look("https://example.org/", question="why?")).text
    words = ["w" * 300] * 199 + ["x" * 300, "money 5 EUR"]
    site.answers["https://example.org/"] = {**PAGE, "lines": words}
    text = (await site.look("https://example.org/", question="money?")).text
    assert "money" not in text


async def test_all_lines_of_a_page_that_is_watched(site):
    """#1125: also beside a description, and as many as a question may choose from."""
    lines = [f"Line {n}" for n in range(1600)]
    site.answers["https://example.org/"] = {**PAGE, "description": "A shop", "lines": lines}
    assert (await site.look("https://example.org/", whole=True)).text.split("\n") == lines


async def test_of_a_long_page_what_is_asked_about(site):
    lines = [f"Filler words stand here, number {n}" for n in range(1600)]
    lines[1500] = "Closed on Mondays"
    site.answers["https://example.org/"] = {**PAGE, "lines": lines}
    assert "\nClosed on Mondays\n" in (await site.look("https://example.org/", question="closed on Mondays?")).text


@pytest.mark.parametrize(
    "answer",
    [
        None,
        [],
        "x",
        {},
        {"end": "ok"},
        {"end": ["file"]},
        {"to": 5},
        {**PAGE, "title": 5},
        {"title": "T"},
        {**PAGE, "lines": "words"},
        OSError("x"),
    ],
)
async def test_a_program_that_says_anything_else_is_unreachable(site, answer):
    site.answers["https://example.org/"] = answer
    assert await site.look("https://example.org/") == Look("unreachable")


@pytest.mark.parametrize("end", ["file", "nothing", "shut", "gone", "unreachable"])
async def test_how_the_program_ends_it(site, end):
    site.answers["https://example.org/"] = {"end": end}
    assert (await site.look("https://example.org/")).ending == end


async def test_nothing_is_opened_without_the_sandbox(site, monkeypatch):
    monkeypatch.setattr(looking, "sandbox_available", lambda: False)
    assert await site.look("https://example.org/") == Look("unreachable")
    assert site.asked == []


async def test_ten_seconds_for_all_of_it(site, monkeypatch):
    left = []

    async def slow(address, kind, words, seconds, **_):
        left.append(seconds)
        await asyncio.sleep(0.2)
        return {"to": f"https://example.org/{len(left)}"}

    monkeypatch.setattr(looking, "_ask", slow)
    monkeypatch.setattr(looking, "SECONDS", 0.5)
    async with asyncio.timeout(2):
        assert (await site.look("https://example.org/")).ending == "unreachable"
    assert len(left) == 3


async def test_no_address_in_the_log_or_in_a_repr(site, core_db, caplog):
    caplog.set_level(logging.DEBUG)
    site.answers["https://secret.example.org/b"] = ValueError("https://secret.example.org/b")
    site.answers["https://secret.example.org/c"] = {"to": "https://nas.secret.local/"}
    for path in "abc":
        assert "ecret" not in repr(await site.look(f"https://secret.example.org/{path}"))
    rows = [(row["kind"], json.loads(row["data"])) for row in core_db[1].execute("SELECT * FROM event_log")]
    assert [(kind, data["ending"]) for kind, data in rows] == [
        ("link_look", "ok"),
        ("link_look", "unreachable"),
        ("link_look", "refused"),
    ]
    assert all(set(data) == {"ending", "ms", "host_sha256"} and len(data["host_sha256"]) == 12 for _, data in rows)
    assert "ecret" not in str(rows) + caplog.text


# --- through the sandbox and the proxy ---


@pytest.fixture
async def real(core_db, tmp_path, monkeypatch):
    """A site on this Mac, reached as if it stood at a public address."""

    class Real:
        address, dials, asked, answer = "93.184.216.34", [], [], b""

        async def resolve(self, host, port):
            return [self.address]

        async def connect(self, address, port):
            self.dials.append((address, port))
            return await open_tcp("127.0.0.1", self.port)

        async def look(self, url, question=None):
            return await look(
                url,
                question=question,
                events=EventLog(core_db[1]),
                forbidden=(),
                resolve=self.resolve,
                connect=self.connect,
            )

    real = Real()
    real.dials, real.asked = [], []

    async def talk(reader, writer):
        request = (await reader.readuntil(b"\r\n\r\n")).decode()
        real.asked.append(request)
        if real.answer is None:
            await reader.read()  # never answers, until the other side goes
        else:
            writer.write(real.answer.pop(0))
            await writer.drain()
        writer.close()

    folder = tmp_path / "tmp"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    real.folder = folder
    processes = []
    start = looking.start_module

    async def noted(*args, **more):
        processes.append(await start(*args, **more))
        return processes[-1]

    monkeypatch.setattr(looking, "start_module", noted)
    real.processes = processes
    server = await asyncio.start_server(talk, "127.0.0.1", 0)
    real.port = server.sockets[0].getsockname()[1]
    async with server:
        yield real


def nothing_is_left(real):
    assert list(real.folder.iterdir()) == []
    assert real.processes
    for process in real.processes:
        assert process.returncode is not None
        with pytest.raises(ProcessLookupError):
            os.kill(process.pid, 0)


@sandboxed
async def test_a_page_through_all_of_it(real):
    real.answer = [
        b"HTTP/1.1 302 Found\r\nLocation: http://www.example.net/b\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n\r\n<title>A cake</title><p>Bake it.",
    ]
    assert await real.look("http://example.org/a") == Look("ok", "example.net", "A cake", "", "Bake it.")
    assert [request.split("\r\n")[0] for request in real.asked] == ["GET /a HTTP/1.1", "GET /b HTTP/1.1"]
    assert real.dials == [("93.184.216.34", 80)] * 2
    nothing_is_left(real)


@sandboxed
@pytest.mark.parametrize("place", ["at_home", "private"])
async def test_an_address_at_home_is_never_dialled(real, monkeypatch, core_db, caplog, place):
    caplog.set_level(logging.DEBUG)
    if place == "private":
        real.address = "192.168.1.1"
    else:
        monkeypatch.setattr(looking, "at_home", lambda address: address == real.address)
    assert (await real.look("http://secret.example.org/")).ending == "unreachable"
    assert (real.dials, real.asked) == ([], [])
    rows = [tuple(row) for row in core_db[1].execute("SELECT kind, data FROM event_log")]
    assert [kind for kind, _ in rows] == ["egress_denied", "link_look"]
    assert "ecret" not in str(rows) + caplog.text


@sandboxed
async def test_a_certificate_nobody_vouches_for_ends_it_in_the_sandbox_too(real, tmp_path):
    names = []
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(*certificate(tmp_path, "example.org"))
    tls.sni_callback = lambda _, name, __: names.append(name)
    asked = []
    server = await asyncio.start_server(lambda reader, writer: asked.append(1), "127.0.0.1", 0, ssl=tls)
    real.port = server.sockets[0].getsockname()[1]
    async with server:
        assert (await real.look("https://example.org/a")).ending == "unreachable"
    assert (names, asked, real.dials) == (["example.org"], [], [("93.184.216.34", 443)])
    nothing_is_left(real)


@sandboxed
async def test_a_server_that_never_answers(real, monkeypatch):
    real.answer = None
    proxies = []

    class Noted(looking.EgressProxy):
        async def start(self):
            await super().start()
            proxies.append(self.port)

    monkeypatch.setattr(looking, "EgressProxy", Noted)
    monkeypatch.setattr(looking, "SECONDS", 2.0)
    monkeypatch.setattr(looking, "LEFT_TO_READ", -20.0)  # the program thinks it has more time than Core gives it
    async with asyncio.timeout(6):
        assert (await real.look("http://example.org/")).ending == "unreachable"
    assert len(real.asked) == 1
    nothing_is_left(real)
    [port] = proxies
    with pytest.raises(OSError):  # noqa: PT011 -- refused, by whatever name
        await asyncio.open_connection("127.0.0.1", port)


def test_the_program_is_there():
    assert Path(looking.__file__).parent / "program" / "page.py" == looking.PROGRAM
    assert looking.PROGRAM.is_file()
