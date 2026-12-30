"""Web search (#63) through the REAL OpenClaw gateway and its Brave plugin, as tests/test_gateway_live.py runs them:
only where KLEPA_TEST_RUNTIME names an installed runtime, and nothing leaves the Mac. The key is no key, and Brave's
host is taken out of what the gateway may reach."""

import asyncio
import contextlib
import dataclasses
import hashlib
import json
import time
from datetime import date, timedelta
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

import fakemodel
from helpers import MEMBER, OWNER, query, wait_until
from klepa_core import config, db, matters, rounds, searchsetup
from klepa_core.app import run_service
from klepa_core.host import reference
from klepa_core.host.adapter import AdapterServer
from klepa_core.host.websearch import REASONS
from klepa_core.rounds import mark
from test_gateway_live import (  # noqa: F401 (two are fixtures)
    RUNTIME,
    channel_open,
    channel_readers_stand,
    channel_stand,
    events,
    fake_model,
    member_session,
    ready,
    stand,
    stand_args,
    status_lines,
    transcript,
)
from test_instruction import WEB_SEARCH_TOOL_TOKENS, tokens
from test_modules_live import databases, rows_with

pytestmark = pytest.mark.skipif(not RUNTIME, reason="needs KLEPA_TEST_RUNTIME: an installed host runtime")
PEOPLE = '\n[web_search]\npeople = ["member"]\n'
FOUND = "HIGHWATER at noon"
BAD, GOOD = "BSAmade-up_key0123456789abcdef", "bsk_live_madeupkey9876543210zyx"  # nobody's
OTHER = "some0other1service2token3abcd"


async def press_in_tab(live, label, tab):
    """The newest button with these words, in the System tab."""

    def found():
        for item in reversed(live.telegram.sent):
            for row in (item["params"].get("reply_markup") or {}).get("inline_keyboard") or []:
                for button in row:
                    if button.get("text") == label and "callback_data" in button:
                        return item["message"] | tab, button["callback_data"]
        return None

    await wait_until(found, timeout=60)
    live.telegram.press(OWNER, *found())


def plain_files_with(cfg, secrets):
    """The files that are no databases and hold one of them."""
    found, stores = set(), set(databases(cfg))
    for folder in (cfg.data_dir, cfg.host_dir, cfg.botapi_dir):
        for path in folder.rglob("*"):
            with contextlib.suppress(OSError):  # a socket, or a file gone meanwhile
                if path.is_file() and path not in stores and any(one in path.read_bytes() for one in secrets):
                    found.add(str(path.relative_to(cfg.data_dir)))
    return found


@pytest.fixture
def no_brave(monkeypatch):
    monkeypatch.setattr(config, "BRAVE_API", ("nowhere.invalid", 443))


@pytest.fixture
def key(install, no_brave):
    """A key file that holds no key, there before the config is read."""
    path = Path(install["data_dir"]) / "keys" / "brave.key"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text("not-a-key")
    path.chmod(0o600)
    return path


def searching(searches, silent=()):
    """The model searches once for each of these words of the person's and repeats what it was told, or only that it
    was. Any other text it echoes."""

    def script(request):
        word = next((word for word in searches if word in request.human), None)
        if word is None:
            return fakemodel.echo(request)
        if not request.tool_results:
            return fakemodel.Call("web_search", searches[word])
        return fakemodel.Say("TOLD: it" if word in silent else "TOLD: " + request.tool_results[-1])

    return script


async def told(live, text):
    before = len(live.sent())
    live.telegram.add_text(MEMBER, text)
    await wait_until(lambda: any(said.startswith("TOLD: ") for said in live.sent()[before:]), timeout=90)
    return next(said for said in live.sent()[before:] if said.startswith("TOLD: "))


async def answered(live, person, text):
    live.telegram.add_text(person, text)
    await wait_until(lambda: f"STUB: {text}" in live.sent(), timeout=120)


def stored(live):
    """The member's messages of this test as OpenClaw keeps them."""
    cfg = live.cfg
    agent = member_session(cfg, MEMBER).split(":")[1]
    store = reference.layout_of(cfg).state_dir / "agents" / agent / "agent" / "openclaw-agent.sqlite"
    return [row["message"] for row in transcript(live, store) if row.get("type") == "message"]


def results(live):
    return [message for message in stored(live) if message.get("toolName") == "web_search"]


def denied(cfg):
    rows = query(cfg, "SELECT data FROM event_log WHERE kind = 'egress_denied'")
    return [json.loads(row["data"])["host_sha256"] for row in rows]


def assert_stubs(live, count):
    found = results(live)
    assert len(found) == count
    for message in found:
        assert message["content"] == [{"type": "text", "text": "web_search"}]
        assert not {"details", "errorMessage"} & set(message)


async def test_a_search_with_a_stand_in_for_brave(stand_args, fake_model, key):  # noqa: F811
    """One gateway for all that needs Brave to answer: a start with search in the config takes most of such a test."""
    fake_model.found = [
        {"title": f"Tides {n}", "url": f"https://tides{n}.example/", "description": FOUND} for n in range(2)
    ]
    tides = {"query": "tide tables", "count": "3", "country": "Germany", "language": "de", "freshness": "week",
             "ui_lang": "de-DE", "domain_filter": ["private.example"], "date_after": "2026-01-01"}  # fmt: skip
    searches = {"NUMBER": {"query": "who has 555 0199 12"}, "TIDES": tides, "AGAIN": {"query": "high tide"}}
    fake_model.script = searching(searches, silent=("TIDES",))
    change = {"plugins.entries.brave.config.webSearch.baseUrl": f"{fake_model.url}/brave"}
    async with stand(stand_args, fake_model, extra=PEOPLE, table_change=change) as live:
        await ready(live)

        # the other member is not shown it
        await answered(live, MEMBER, "one")
        await answered(live, OWNER, "two")
        shown = {request.human: "web_search" in request.tools for request in fake_model.requests}
        assert (shown["one"], shown["two"]) == (True, False)

        # a query with a number never leaves
        assert REASONS["digits"] in await told(live, "NUMBER")
        assert fake_model.searched == []
        assert denied(live.cfg) == []
        assert_stubs(live, 1)

        # what Brave is sent
        await told(live, "TIDES")
        assert any(FOUND in raw.decode() for raw in fake_model.raw)
        assert len(fake_model.searched) == 1
        asked = fake_model.searched[0]
        assert (asked["q"], asked["count"]) == ("tide tables", "3")
        assert "Germany" not in asked.values()
        sent = json.dumps(asked)
        assert not [word for word in ("de-DE", "private.example", "2026-01-01") if word in sent], sent
        assert_stubs(live, 2)

        # what was found is in no transcript and no plain file of the host
        assert FOUND not in json.dumps(stored(live))
        held = []
        for path in live.cfg.host_dir.rglob("*"):
            with contextlib.suppress(OSError):  # a socket, or a file gone meanwhile
                if path.is_file() and FOUND.encode() in path.read_bytes():
                    held.append(path)
        assert held == []

        # what the model says of Brave's answer reaches the person and is kept as any answer: nothing else may hold it
        assert FOUND in await told(live, "AGAIN")
        assert_stubs(live, 3)
        assert not [m for m in stored(live) if m["role"] != "assistant" and FOUND in json.dumps(m)]


async def test_a_search_goes_only_to_brave_until_its_key_is_removed(stand_args, fake_model, key):  # noqa: F811
    fake_model.script = searching({"TIDES": {"query": "tide tables"}})
    async with stand(stand_args, fake_model, extra=PEOPLE) as live:
        await ready(live)
        answer = await told(live, "TIDES")
        assert "error" in answer.lower() or "fail" in answer.lower(), answer  # what the model was told
        assert set(denied(live.cfg)) == {hashlib.sha256(b"api.search.brave.com").hexdigest()[:12]}
        assert_stubs(live, 1)
        rows = query(live.cfg, "SELECT person_id, query, refused FROM web_search_log")
        assert [tuple(row) for row in rows] == [("member", "tide tables", None)]
        # the tool as the gateway describes it to the model, within its share of the prompt's budget
        bodies = [json.loads(raw) for raw in fake_model.raw]
        tools = [tool for body in bodies for tool in body.get("tools") or [] if "web_search" in json.dumps(tool)]
        assert tools
        assert max(tokens(json.dumps(tool)) for tool in tools) <= WEB_SEARCH_TOOL_TOKENS

        # with the key gone, search is off at Core's next start
        key.unlink()
        live.stop.set()
        await asyncio.wait_for(live.core, 30)
        seen, asked = len(live.states()), len(fake_model.requests)
        loaded = config.load_config(live.cfg.source)
        assert loaded.searchers == ()
        live.cfg = dataclasses.replace(live.cfg, searchers=())  # the stand's own names the scripted model
        live.stop = asyncio.Event()
        live.core = asyncio.create_task(
            run_service(live.cfg, live.stop, copy_interval=0.2, retry_seconds=1.0, documents_grace=0.0)
        )
        await wait_until(lambda: any(s["state"] == "RUNNING" for s in live.states()[seen:]), timeout=120)
        await answered(live, MEMBER, "after")
        after = [request for request in fake_model.requests[asked:] if request.human == "after"]
        assert after
        assert not any("web_search" in request.tools for request in after)


async def test_what_a_look_of_the_rounds_may_ask(stand_args, fake_model, key, tmp_path, monkeypatch):  # noqa: F811
    """#638, with the rounds switched on. The plugin counts the model's steps and signs each call with its own: two
    searches of one step leave, one of the next does not, and then only what a run of its own wrote, word for word. What
    was found reaches Core before the model: a find with a time that stood nowhere is not taken, and the mended one goes
    to the person with Core's line under it."""
    monkeypatch.setattr(rounds, "ROUNDS", True)
    monkeypatch.setattr("klepa_core.rounds.clock.TALK_SECONDS", 0.0)
    monkeypatch.setattr("klepa_core.rounds.send.in_quiet_hours", lambda *of: False)
    monkeypatch.setattr("klepa_core.rounds.run.TICK_SECONDS", 1.0)
    shown = f"{FOUND}, ask for ZEBRA, from 10.30 only"
    fake_model.found = [{"title": "Tides", "url": "https://tides.example/", "description": shown}]
    find = {"about": ["1"], "sort": "changed", "from": "tides.example"}
    steps = [
        fakemodel.Calls([
            fakemodel.Call("web_search", {"query": "harbour open"}),
            fakemodel.Call("web_search", {"query": "boat trips"}),
            fakemodel.Call("klepa__matters", {}),
        ]),
        fakemodel.Call("web_search", {"query": "ZEBRA"}),
        fakemodel.Call("klepa__ask_outside", {"about": "1", "tool": "web_search"}),
        fakemodel.Call("web_search", {"query": "harbour in winter"}),
        fakemodel.Call("klepa__bring", find | {"text": "The boats go from 10:45 only."}),
        fakemodel.Call("klepa__bring", find | {"text": "The boats go from 10:30 only, the harbour says."}),
        fakemodel.Say("done"),
    ]  # fmt: skip
    results = [0, 3, 4, 5, 6, 7, 8]  # how many each of them has seen
    heard = []

    def script(request):
        if "# Klepa asks outside" in request.system:
            if request.tool_results:
                return fakemodel.Say("done")
            heard.append(request)
            return fakemodel.Call("klepa__questions", {"lines": "harbour in winter"})
        if "# Klepa looks around" in request.system:
            heard.append(request)
            return steps[results.index(len(request.tool_results))]
        return fakemodel.echo(request)

    fake_model.script = script
    change = {"plugins.entries.brave.config.webSearch.baseUrl": f"{fake_model.url}/brave"}
    more = '\n[reader]\nday_notes = ["member"]\n' + PEOPLE
    async with channel_readers_stand(stand_args, fake_model, tmp_path, more=more, table_change=change) as live:
        await channel_open(live)
        await answered(live, MEMBER, "Put down the boat trip.")  # else the plan below is in nobody's own words
        now = time.time()
        with contextlib.closing(db.connect(live.cfg.core_db_path)) as conn:
            matters.new_item(conn, space_id="shared", created_by="member", text="boat trip", rule=None, todo=False,
                             on_date=date.today() + timedelta(days=5), kind="event", now=now)  # fmt: skip
            conn.execute("INSERT INTO round_pref(person_id, on_since, times) VALUES ('member', 1, '[]')")
            conn.execute(
                "INSERT INTO round(person_id, slot, state, near_sha, queued_at) VALUES ('member', 'x', 'queued', "
                "'none', ?)", (now,),
            )  # fmt: skip
        ended = lambda: [row["state"] for row in query(live.cfg, "SELECT state FROM round")]  # noqa: E731
        await wait_until(lambda: ended() == ["done"], timeout=240)
        assert sorted(one["q"] for one in fake_model.searched[:2]) == ["boat trips", "harbour open"]
        assert [one["q"] for one in fake_model.searched[2:]] == ["harbour in winter"]
        looks = [request for request in heard if "# Klepa looks around" in request.system]
        assert looks[2].tool_results[-1].count(mark.CHOOSE) == 1
        assert "harbour in winter" in looks[3].tool_results[-1]
        [clean] = [request for request in heard if "# Klepa asks outside" in request.system]
        told = json.dumps(clean.messages)
        assert "Matter: " in told
        assert not [word for word in ("ZEBRA", FOUND, "boat trips") if word in told]
        asked = [tuple(row) for row in query(live.cfg, "SELECT words, state, why FROM round_question ORDER BY id")]
        assert sorted(asked[:2]) == [("boat trips", "asked", None), ("harbour open", "asked", None)]
        assert asked[2:] == [(None, "refused", "mark"), ("harbour in winter", "asked", None)]
        assert "turn_refused" not in events(live.cfg)
        assert "10:45" in looks[5].tool_results[-1]
        await wait_until(lambda: len(live.sent()) == 2, timeout=60)
        line = live.cfg.locale.text("find_from").format(source="tides.example")
        assert live.sent()[1] == f"The boats go from 10:30 only, the harbour says.\n\n{line}"
        assert [tuple(row) for row in query(live.cfg, "SELECT state, picture FROM round")] == [("done", None)]


async def test_with_no_key_nobody_is_shown_it(stand_args, fake_model, no_brave):  # noqa: F811
    async with stand(stand_args, fake_model, extra=PEOPLE, kept=True) as live:  # its config is the ordinary one
        await ready(live)
        await answered(live, MEMBER, "hello")
        assert any(request.human == "hello" for request in fake_model.requests)
        assert not any("web_search" in request.tools for request in fake_model.requests)


async def test_the_owner_sends_the_key_in_the_system_tab(stand_args, fake_model, no_brave, monkeypatch):  # noqa: F811
    """#1238: through the real Telegram plugin of OpenClaw. The key reaches no model, no transcript and no row of a
    database, whether Core is there or away, and Core asks to be started again once search is on for somebody."""
    monkeypatch.setattr(searchsetup, "CALM_SECONDS", 1.0)
    tried, down, real = [], {"on": False}, AdapterServer._channel_dispatch

    async def failing(self, message):
        if down["on"]:
            raise RuntimeError("Core is away")
        return await real(self, message)

    monkeypatch.setattr(AdapterServer, "_channel_dispatch", failing)

    async def brave(request):
        tried.append(request.headers["X-Subscription-Token"])
        return web.json_response({}, status=200 if tried[-1] == GOOD else 422)

    app = web.Application()
    app.router.add_get("/search", brave)
    stand_args[2].has_topics_enabled = True
    async with TestServer(app) as server, channel_stand(stand_args, fake_model, one_bot=True, kept=True) as live:
        monkeypatch.setattr(searchsetup, "TRY_URL", str(server.make_url("/search?q=weather&count=1")))
        say = live.cfg.locale.service_text
        await channel_open(live)
        await wait_until(lambda: status_lines(live), timeout=120)
        thread = status_lines(live)[-1]["params"]["message_thread_id"]
        tab = {"message_thread_id": thread, "is_topic_message": True}

        def said(key, **fields):
            return wait_until(lambda: any(say(key, **fields) in text for text in live.sent()), timeout=60)

        word = live.cfg.locale.cancel_words[0]
        await press_in_tab(live, say("module_list_button"), tab)
        await press_in_tab(live, say("module_list_more_button", title=say("module_web_search_title")), tab)
        await press_in_tab(live, say("web_search_connect_button"), tab)
        await said("web_search_steps", word=word)
        updates = [live.telegram.add_text(OWNER, BAD, **tab)]
        await said("web_search_key_unknown", word=word)

        await asyncio.sleep(5)  # the plugin hears of the wait with Core's next answer
        down["on"] = True
        live.telegram.add_text(OWNER, GOOD, **tab)
        held = live.cfg.locale.text("link_held")
        await wait_until(lambda: any(held in text for text in live.sent()), timeout=60)
        assert list(live.cfg.spool_dir.glob("*.json")) == []
        down["on"] = False
        assert tried == [BAD]

        updates.append(live.telegram.add_text(OWNER, GOOD, **tab))
        await said("web_search_key_works")
        assert tried == [BAD, GOOD]
        assert live.cfg.brave_key_path.read_text() == GOOD
        updates.append(live.telegram.add_text(OWNER, f"see {OTHER}", **tab))
        await said("web_search_key_unasked")
        ids = {(OWNER, update["message"]["message_id"]) for update in updates}
        await wait_until(lambda: ids <= set(live.telegram.deleted), timeout=30)

        await answered(live, OWNER, "a word in between")
        secrets = [one.encode() for one in (BAD, GOOD, OTHER)]
        assert not [raw for raw in fake_model.raw if any(secret in raw for secret in secrets)]
        await wait_until(lambda: rows_with(live.cfg, secrets) == [], timeout=30)
        assert plain_files_with(live.cfg, secrets) == {"keys/brave.key"}

        await press_in_tab(live, say("module_own_on_button", person="Member"), tab)
        assert await asyncio.wait_for(live.core, 60) is True
        assert config.load_config(live.cfg.source).searchers == ("member",)
