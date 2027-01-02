"""The program that asks one site for one page (#737): what it sends, what it makes of the answer, where it ends."""

import asyncio
import gzip
import importlib.util
import json
import ssl
import sys
import time
import tracemalloc
import zlib
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

import klepa_core.links
from fakeimap import certificate
from klepa_core.events import EventLog
from klepa_core.host.egress import EgressProxy, open_tcp

PROGRAM = Path(klepa_core.links.__file__).parent / "program" / "page.py"
_spec = importlib.util.spec_from_file_location("links_page", PROGRAM)
page = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(page)

HTML = "Content-Type: text/html; charset=utf-8"


def told(html, *, words=1500, header="text/html"):
    return page.read_page(html if isinstance(html, bytes) else html.encode(), header, words)


def lines(html, **more):
    return told(html, **more)["lines"]


def offers(html):
    return [list(one) for one in told(f"<title>T</title>{html}")["offers"]]


def data(*things):
    return "".join(f'<script type="application/ld+json">{json.dumps(one)}</script>' for one in things)


def offer(price, stock="InStock", **more):
    return {
        "@type": "Offer",
        "price": price,
        "priceCurrency": "EUR",
        "availability": f"https://schema.org/{stock}",
    } | more


# --- what it makes of a page ---


def test_title_and_description_in_their_order():
    both = """<html><head><title> Plain
      title </title><meta name="description" content="plain"><meta name="twitter:title" content="bird">
      <meta property="og:description" content="a &quot;tall&quot; one"><meta property="og:title" content="Open">
      <meta property="og:title" content="second"></head></html>"""
    assert told(both) == {"title": "Open", "description": 'a "tall" one', "lines": [], "offers": []}
    assert told(both.replace("og:", "x:"))["title"] == "bird"
    assert told("<title>Plain\n title</title><meta property='og:title' content=' '>x")["title"] == "Plain title"


def test_what_is_long_is_cut():
    html = f"<title>{'t' * 300}</title><meta name=description content='{'d' * 900}'><p>{'w' * 9000}"
    seen = told(html)
    assert (len(seen["title"]), len(seen["description"])) == (200, 500)
    assert [len(line) for line in seen["lines"]] == [300] * 5
    assert sum(map(len, lines(html, words=6100))) == 6100


def test_hidden_parts_are_no_words():
    html = """<title>T</title><style>s1</style><nav>n1<div>n2</div></nav><header>h1</header><p>Bake <b>s</b>lowly<br>for
      an hour.<script>var x = "<p>s2</p>";</script><div hidden>h2<div>h3</div>h4</div><span aria-hidden="true">h5</span>
      <input hidden><noscript>n3</noscript><svg><title>v1</title></svg><template>t1</template>
      <li>Eat.<footer>f1</footer>"""
    assert told(html) == {
        "title": "T",
        "description": "",
        "lines": ["Bake slowly", "for an hour.", "Eat."],
        "offers": [],
    }


def test_a_line_is_what_stands_together_on_the_page():
    html = """<div><span>249</span><sup>.00</sup> <b>&euro;</b></div><div>In
      <a href=x>stock</a> since <time>May</time></div><table><tr><td>Mon<td>10:00</table>x<br>y<img>z<hr><p> </p>"""
    assert lines(html) == ["249.00 \u20ac", "In stock since May", "Mon", "10:00", "x", "y z"]


def test_a_button_says_how_it_stands():
    """ "Sold out" often stands nowhere else."""
    assert lines("<p>A lamp<button>Sold <b>out</b></button>White<nav><button>Menu</button></nav>") == [
        "A lamp",
        "Sold out",
        "White",
    ]


def test_a_long_line_is_cut_between_words():
    long = " ".join(f"word{n}" for n in range(200))
    found = lines(f"<p>{long}", words=60_000)
    assert " ".join(found) == long
    assert all(250 < len(line) <= 300 for line in found[:-1])


def test_as_many_lines_as_are_read_and_no_more():
    found = lines("<p>a" * 5000, words=60_000)
    assert found == ["a"] * 3000


def test_a_page_of_one_endless_line_is_read_in_time():
    began = time.monotonic()
    assert sum(map(len, lines("<p>" + "w" * (4 << 20), words=60_000))) == 60_000
    assert lines("<p>" + "a b" * (1 << 20), words=10) == ["a ba ba ba"]
    assert lines("<p>a<br>" * (4 << 17), words=10) == ["a"] * 10
    assert time.monotonic() - began < 20  # a busy CI machine took 5.3; square time takes minutes


# --- what its data says of a price ---


def test_the_offer_of_a_product():
    product = {"@type": "Product", "name": "A chair", "offers": offer("199.00")}
    assert offers(data({"@graph": [{"@type": "WebSite"}, product]})) == [
        ["199.00", "EUR", "https://schema.org/InStock"]
    ]


def test_a_price_struck_through_is_none():
    struck = {"price": "59.99", "priceCurrency": "EUR", "priceType": "https://schema.org/StrikethroughPrice"}
    now = {"price": 49.99, "priceCurrency": "EUR"}
    assert offers(data({"offers": offer("19.99", priceSpecification=struck)})) == [
        ["19.99", "EUR", "https://schema.org/InStock"]
    ]
    bare = {"@type": "Offer", "availability": "InStock", "priceSpecification": [now, struck]}
    assert offers(data({"offers": bare})) == [["49.99", "EUR", "InStock"]]


def test_all_the_offers_there_are():
    both = [offer(20), offer("30", "SoldOut")]
    assert [row[0] for row in offers(data({"offers": both}))] == ["20", "30"]
    span = {"@type": "AggregateOffer", "lowPrice": 5, "highPrice": "9", "priceCurrency": "EUR"}
    assert offers(data({"offers": span})) == [["5", "EUR", ""], ["9", "EUR", ""]]
    assert [row[0] for row in offers(data({"offers": {**span, "offers": both}}))] == ["5", "9", "20", "30"]


@pytest.mark.parametrize("one", ["lowPrice", "highPrice"])
def test_a_price_from_which_it_begins_is_not_the_price(one):
    """Of what many shops sell, or of a thing in many sizes."""
    assert offers(data({"offers": {"@type": "AggregateOffer", one: 100, "priceCurrency": "EUR"}})) == [
        ["from 100", "EUR", ""]
    ]
    assert offers(f"<meta itemprop={one} content=100>") == [["from 100", "", ""]]
    assert offers(data({"offers": offer(100, **{one: "100"})}))[0][0] == "100"


def test_a_price_for_a_part_of_it_is_not_the_price():
    litre = {"price": "3.98", "priceCurrency": "EUR", "referenceQuantity": {"unitCode": "LTR"}}
    assert [row[0] for row in offers(data({"offers": offer("1.99", priceSpecification=litre)}))] == ["1.99"]


@pytest.mark.parametrize(
    "where",
    [
        "isAccessoryOrSparePartFor",
        "isConsumableFor",
        "isRelatedTo",
        "isSimilarTo",
        "itemListElement",
        "review",
        "shippingDetails",
    ],
)
def test_what_else_a_shop_shows_is_not_the_pages_own(where):
    others = {where: [{"item": {"offers": offer(1)}}]}
    assert [row[0] for row in offers(data(others, {"offers": offer(200), **others}))] == ["200"]


@pytest.mark.parametrize("kind", ["StrikethroughPrice", "https://schema.org/ListPrice", "MSRP", "SRP"])
def test_what_it_is_said_to_have_cost_is_no_price(kind):
    both = [{"price": 5, "priceCurrency": "EUR"}, {"price": 9, "priceCurrency": "EUR", "priceType": kind}]
    assert offers(data({"offers": {"priceSpecification": both}})) == [["5", "EUR", ""]]


@pytest.mark.parametrize(
    "html",
    [
        "<meta property='product:price:amount' content=' 99.99 '><meta property='product:price:currency' content=EUR>",
        "<meta property='og:price:amount' content='99.99'><meta property='og:price:currency' content=EUR>",
        "<p style='display: none;'><meta itemprop=priceCurrency content=EUR><meta itemprop=price content='99.99'></p>",
    ],
)
def test_a_price_in_the_metas(html):
    assert offers(html) == [["99.99", "EUR", ""]]
    assert offers(data({"offers": offer(5)}) + html)[0][0] == "5"  # the product's own offer comes first
    assert offers(data({"@type": "WebSite"}) + html)[0][0] == "99.99"


def test_the_stock_in_the_metas():
    assert offers("<meta property='product:availability' content='oos'>") == [["", "", "oos"]]
    html = "<meta itemprop=price content=5><link itemprop=availability href='https://schema.org/InStock'>"
    assert offers(html) == [["5", "", "https://schema.org/InStock"]]


def test_a_price_in_the_metas_that_differs_is_another():
    regular = "<meta property='product:price:amount' content=1000>"
    lower = "<meta property='product:sale_price:amount' content=800>"
    assert [row[0] for row in offers(regular + lower)] == ["1000", "800"]
    other = "<meta property='og:price:amount' content=900><meta itemprop=price content=5>"
    assert [row[0] for row in offers(regular + other)] == ["1000", "900"]


@pytest.mark.parametrize("main", ["<span itemprop=price>1 299</span>", "<a itemprop=price href=123>x</a>"])
def test_a_price_that_stands_in_the_text_is_not_read_and_hides_no_other(main):
    """Else that of a thing beside it would be the only one."""
    assert [row[0] for row in offers(f"{main}<meta itemprop=price content=499>")] == ["?", "499"]


def test_two_prices_in_the_metas_are_two():
    html = "<meta itemprop=price content=5><meta itemprop=price content=6><meta itemprop=priceCurrency content=EUR>"
    assert [row[:2] for row in offers(html)] == [["5", "EUR"], ["6", "EUR"]]


@pytest.mark.parametrize(
    "broken", ["{", "[" * 100_000, '"x"', "5", "null", '{"offers": 5}', '{"offers": [null, "x"]}', ""]
)
def test_data_that_is_none(broken):
    good = data({"offers": offer(5)})
    html = f'<script type="application/ld+json">{broken}</script>'
    assert offers(html) == []
    assert offers(html + good)[0][0] == "5"


def test_a_page_full_of_offers_says_so_in_short():
    found = offers(data({"offers": [offer(f"{n}{'9' * 500}", "x" * 500) for n in range(900)]}))
    assert len(found) == 20
    assert all(len(part) <= 60 for row in found for part in row)


def test_a_script_is_never_a_line():
    assert lines(f"<p>a{data({'offers': offer(5)})}<script>var x</script>b") == ["ab"]


@pytest.mark.parametrize(
    "hidden",
    [
        "<p hidden>a<p>",
        "<p hidden>a<div>",
        "<li hidden>a<li>",
        "<li hidden>a<ul><li>b</li><li>c</li></ul>d</li>",
        "<td hidden>a<table><tr><td>b</td></tr></table>c</td>",
        "<param hidden>",
        '<div style="color:red; DISPLAY : none">a<div>b</div></div>',
        "<span style='visibility:hidden'>a</span>",
    ],
)
def test_what_is_hidden_ends_where_a_browser_ends_it(hidden):
    assert told(f"{hidden}seen")["lines"] == ["seen"]


def test_control_and_direction_characters_are_taken_out():
    assert told("<title>a\u202eb\u0000c\u200bd &#x202e;e\u2028f</title>x")["title"] == "abcd e f"


@pytest.mark.parametrize(
    ("data", "header"),
    [
        ("<title>\u0411\u043e\u0440\u0449</title>".encode("cp1251"), "text/html"),  # an old page that says nothing
        ("<title>\u0411\u043e\u0440\u0449</title>".encode("cp1251"), "text/html; charset=windows-1251"),
        ("<title>\u0411\u043e\u0440\u0449</title>".encode("koi8-r"), 'text/html; charset="KOI8-R"'),
        ("<meta charset=koi8-r><title>\u0411\u043e\u0440\u0449</title>".encode("koi8-r"), "text/html"),
        ("<title>\u0411\u043e\u0440\u0449</title>".encode(), "text/html"),
        ("<title>\u0411\u043e\u0440\u0449</title>".encode(), "text/html; charset=hex"),  # Python's own, no charset
        ("<title>\u0411\u043e\u0440\u0449</title>".encode(), "text/html; charset=nonsense"),
        ("\ufeff<title>\u0411\u043e\u0440\u0449</title>".encode(), "text/html; charset=latin1"),
        ("\ufeff<title>\u0411\u043e\u0440\u0449</title>".encode("utf-16-le"), "text/html"),
        ("<title>\u0411\u043e\u0440\u0449</title>\u0431".encode()[:-1], "text/html"),  # cut in the middle of a letter
    ],
)
def test_a_page_is_readable_in_its_charset(data, header):
    assert told(data, header=header)["title"] == "\u0411\u043e\u0440\u0449"


def test_a_page_cut_in_the_middle_of_a_tag():
    assert told("<title>T</title><p>first<p>second<a href='https://example.org/lo")["lines"] == ["first", "second"]


@pytest.mark.parametrize("html", ["", "<html><body><script>1</script></body></html>", "<title> </title>"])
def test_a_page_that_shows_nothing(html):
    assert told(html) == {"end": "nothing"}


def test_an_oembed_answer():
    def told(**answer):
        return page.read_oembed(json.dumps(answer).encode())

    assert told(author_name="Anna", title="A cat", html="<b>x</b>") == {
        "title": "Anna",
        "description": "A cat",
        "lines": [],
        "offers": [],
    }
    assert told(author_name="Anna", html="<p>A <b>cat</b></p>&mdash; Anna<script>x</script>")["description"] == (
        "A cat \u2014 Anna"
    )
    assert told(author_name=5, title=None) == {"end": "nothing"}
    assert page.read_oembed(b"<html>") == {"end": "file"}
    assert page.read_oembed(b"[1]") == {"end": "nothing"}


def test_what_unpacks_into_gigabytes_ends_at_four_megabytes():
    packed = gzip.compress(b" " * (200 << 20))
    tracemalloc.start()
    try:
        assert len(page.unpacked(packed)) == 4 << 20
        assert tracemalloc.get_traced_memory()[1] < 20 << 20
    finally:
        tracemalloc.stop()


# --- what goes to a site, and what comes back ---


@asynccontextmanager
async def site(answer, *, tls=None):
    """A server that says what it is told to, whatever it is asked."""
    asked = []

    async def talk(reader, writer):
        try:
            asked.append((await reader.readuntil(b"\r\n\r\n")).decode())
            await answer(writer) if callable(answer) else writer.write(answer)
            await writer.drain()
        except (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(talk, "127.0.0.1", 0, ssl=tls)
    async with server:
        yield server.sockets[0].getsockname()[1], asked


async def ask(core_db, server, url="http://example.org/a?b=1", *, seconds=8.0, kind="page", env=None):
    async def resolve(host, port):
        return ["93.184.216.34"]

    async def connect(address, port):
        return await open_tcp("127.0.0.1", server)

    proxy = EgressProxy(
        0, [("example.org", 80), ("example.org", 443)], EventLog(core_db[1]), resolve=resolve, connect=connect
    )
    await proxy.start()
    try:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-B", str(PROGRAM), stdin=-1, stdout=-1, stderr=-1, env=env or {}
        )
        order = {"url": url, "proxy": proxy.port, "kind": kind, "words": 1500, "seconds": seconds}
        out, err = await asyncio.wait_for(process.communicate(json.dumps(order).encode() + b"\n"), 20)
    finally:
        await proxy.stop()
    assert err == b""
    assert out.count(b"\n") == 1
    return json.loads(out)


def http(body=b"", *headers, status="200 OK"):
    return "\r\n".join([f"HTTP/1.1 {status}", *headers, "", ""]).encode() + body


async def test_one_request_and_what_it_says(core_db):
    async with site(http("<title>\u0411</title>".encode(), HTML)) as (port, asked):
        assert await ask(core_db, port) == {"title": "\u0411", "description": "", "lines": [], "offers": []}
    [request] = asked
    first, *headers = request.strip().split("\r\n")
    assert first == "GET /a?b=1 HTTP/1.1"
    assert sorted(headers) == [
        "Accept-Encoding: gzip",
        "Accept: text/html, application/json",
        "Connection: close",
        "Host: example.org",
        "User-Agent: Klepa",
    ]


@pytest.mark.parametrize("status", ["301 Moved", "302 Found", "303 See", "307 T", "308 P"])
async def test_a_redirect_is_told_and_not_followed(core_db, status):
    async with site(http(b"<title>x</title>", HTML, "Location: ../c?d#e", status=status)) as (port, asked):
        assert await ask(core_db, port, "http://example.org/a/b/") == {"to": "http://example.org/a/c?d#e"}
        assert len(asked) == 1


async def test_a_redirect_in_letters_of_its_own(core_db):
    async with site(http(b"", status="302 F").replace(b"\r\n\r\n", "\r\nLocation: /\u0411\r\n\r\n".encode())) as (
        port,
        _,
    ):
        assert await ask(core_db, port) == {"to": "http://example.org/\u0411"}


@pytest.mark.parametrize(
    ("answer", "end"),
    [
        (http(b"x", "Content-Type: image/png"), "file"),
        (http(b"%PDF", "Content-Type: application/pdf"), "file"),
        (http(b"<title>Not found</title>", HTML, status="404 Not Found"), "gone"),
        (http(b"<title>Not found</title>", HTML, status="410 Gone"), "gone"),
        (http(b"<title>Sign in</title>", HTML, status="401 Unauthorized"), "shut"),
        (http(b"<title>Sign in</title>", HTML, status="403 Forbidden"), "shut"),
        (http(b"<title>Slowly</title>", HTML, status="429 Too Many Requests"), "shut"),
        (http(b"<title>Not here</title>", HTML, status="451 Unavailable"), "shut"),
        (http(b"<title>Oops</title>", HTML, status="500 Oops"), "unreachable"),
        (http(b"", status="302 Found"), "unreachable"),
        (http(b"", HTML), "nothing"),
        (http(b"<title>x</title>", HTML, "Content-Encoding: gzip"), "unreachable"),
        (http(b"<title>x</title>", HTML, "Content-Encoding: br"), "unreachable"),
        (b"SSH-2.0-x\r\n", "unreachable"),
        (b"", "unreachable"),
    ],
)
async def test_how_else_it_may_end(core_db, answer, end):
    async with site(answer) as (port, _):
        assert await ask(core_db, port) == {"end": end}


async def test_a_packed_page_cut_short_is_read(core_db):
    packed = gzip.compress(b"<title>T</title><p>" + b"".join(b"%d " % n for n in range(9000)))
    async with site(http(packed[:-500], HTML, "Content-Encoding: gzip", f"Content-Length: {len(packed)}")) as (port, _):
        answer = await ask(core_db, port)
    assert answer["title"] == "T"
    assert answer["lines"][0].startswith("0 1 2 3 ")


async def test_a_page_without_an_end_is_left(core_db):
    async def endless(writer):
        writer.write(http(b"<title>T</title><p>", HTML))
        while True:
            writer.write(b"word " * 10000)
            await writer.drain()

    async with site(endless) as (port, _):
        assert (await ask(core_db, port))["title"] == "T"


async def test_a_page_that_drips_is_left_in_time_with_what_came(core_db):
    async def drip(writer):
        writer.write(http(b"<title>T</title><p>begins", HTML))
        while True:
            await writer.drain()
            await asyncio.sleep(0.05)
            writer.write(b".")

    async with site(drip) as (port, _):
        async with asyncio.timeout(5):
            answer = await ask(core_db, port, seconds=1.0)
    assert answer["title"] == "T"
    assert answer["lines"][0].startswith("begins..")


async def test_a_site_that_drips_its_headers_is_left_in_time(core_db):
    async def drip(writer):
        writer.write(b"HTTP/1.1 200 OK\r\n")
        while True:
            await writer.drain()
            await asyncio.sleep(0.05)
            writer.write(b"X: y\r\n")

    async with site(drip) as (port, _):
        async with asyncio.timeout(5):
            assert await ask(core_db, port, seconds=1.0) == {"end": "unreachable"}


async def test_the_certificate_must_be_the_sites_own(core_db, tmp_path):
    trusted, key = certificate(tmp_path, "example.org")
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(trusted, key)
    async with site(http(b"<title>T</title>", HTML), tls=tls) as (port, asked):
        env = {"SSL_CERT_FILE": str(trusted)}
        assert await ask(core_db, port, "https://example.org/", env=env) == {
            "title": "T",
            "description": "",
            "lines": [],
            "offers": [],
        }
        assert "Host: example.org\r\n" in asked[0]
        assert await ask(core_db, port, "https://example.org/") == {"end": "unreachable"}  # nobody vouches for it
        assert await ask(core_db, port, "https://EXAMPLE.org./", env=env) == {"end": "unreachable"}  # not its name
        assert len(asked) == 1


async def test_an_order_it_cannot_read_ends_without_a_word_of_it():
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-B", str(PROGRAM), stdin=-1, stdout=-1, stderr=-1
    )
    assert await process.communicate(b"https://example.org/\n") == (b'{"end": "unreachable"}\n', b"")


def test_a_broken_gzip_is_an_error():
    with pytest.raises(zlib.error):
        page.unpacked(b"no gzip")
