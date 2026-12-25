"""Web search (#63) through the REAL OpenClaw gateway and its Brave plugin, as tests/test_gateway_live.py runs them:
only where KLEPA_TEST_RUNTIME names an installed runtime, and nothing leaves the Mac. The key is no key, and Brave's
host is taken out of what the gateway may reach."""

import asyncio
import contextlib
import dataclasses
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

import fakemodel
from helpers import MEMBER, OWNER, query, wait_until
from klepa_core import config
from klepa_core.app import run_service
from klepa_core.host import reference
from klepa_core.host.websearch import REASONS
from test_gateway_live import (  # noqa: F401 (two are fixtures)
    RUNTIME,
    fake_model,
    member_session,
    ready,
    stand,
    stand_args,
    stored_events,
)
from test_instruction import WEB_SEARCH_TOOL_TOKENS, tokens

pytestmark = pytest.mark.skipif(not RUNTIME, reason="needs KLEPA_TEST_RUNTIME: an installed host runtime")
PEOPLE = '\n[web_search]\npeople = ["member"]\n'
FOUND = "HIGHWATER at noon"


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


def searching(arguments):
    """The model searches once and repeats what it was told."""

    def script(request):
        if "SEARCH" not in request.human:
            return fakemodel.Say("OK")
        if not request.tool_results:
            return fakemodel.Call("web_search", arguments)
        return fakemodel.Say("TOLD: " + request.tool_results[-1])

    return script


async def told(live, person=MEMBER):
    live.telegram.add_text(person, "SEARCH it")
    await wait_until(lambda: any(text.startswith("TOLD: ") for text in live.sent()), timeout=90)
    return next(text for text in live.sent() if text.startswith("TOLD: "))


def stored(live):
    """The member's messages of this test as OpenClaw keeps them."""
    cfg = live.cfg
    agent = member_session(cfg, MEMBER).split(":")[1]
    store = reference.layout_of(cfg).state_dir / "agents" / agent / "agent" / "openclaw-agent.sqlite"
    with contextlib.closing(sqlite3.connect(f"file:{store}?mode=ro", uri=True)) as conn:
        mine = "SELECT event_json, event_zstd FROM transcript_events WHERE created_at >= ?"
        rows = stored_events(conn.execute(mine, (live.began * 1000,)).fetchall())
    return [row["message"] for row in rows if row.get("type") == "message"]


def results(live):
    return [message for message in stored(live) if message.get("toolName") == "web_search"]


def denied(cfg):
    rows = query(cfg, "SELECT data FROM event_log WHERE kind = 'egress_denied'")
    return [json.loads(row["data"])["host_sha256"] for row in rows]


def assert_stubs(live):
    found = results(live)
    assert found
    for message in found:
        assert message["content"] == [{"type": "text", "text": "web_search"}]
        assert not {"details", "errorMessage"} & set(message)


async def test_what_brave_is_sent(stand_args, fake_model, key):  # noqa: F811
    fake_model.found = [
        {"title": f"Tides {n}", "url": f"https://tides{n}.example/", "description": FOUND} for n in range(2)
    ]
    fake_model.script = searching(
        {"query": "tide tables", "count": "3", "country": "Germany", "language": "de", "freshness": "week",
         "ui_lang": "de-DE", "domain_filter": ["private.example"], "date_after": "2026-01-01"}
    )  # fmt: skip
    change = {"plugins.entries.brave.config.webSearch.baseUrl": f"{fake_model.url}/brave"}
    async with stand(stand_args, fake_model, extra=PEOPLE, table_change=change) as live:
        await ready(live)
        # what it says of Brave's answer reaches the person; its sources' text went to the model alone
        await told(live)
        assert any(FOUND in raw.decode() for raw in fake_model.raw)
        assert len(fake_model.searched) == 1
        asked = fake_model.searched[0]
        assert (asked["q"], asked["count"]) == ("tide tables", "3")
        assert "Germany" not in asked.values()
        sent = json.dumps(asked)
        assert not [word for word in ("de-DE", "private.example", "2026-01-01") if word in sent], sent
        assert_stubs(live)
        # the model's own answer repeats it, and is kept as any answer: nothing else may hold it
        assert not [m for m in stored(live) if m["role"] != "assistant" and FOUND in json.dumps(m)]


async def test_what_was_found_is_in_no_transcript_and_no_plain_file_of_the_host(stand_args, fake_model, key):  # noqa: F811
    fake_model.found = [{"title": "Tides", "url": "https://tides.example/", "description": FOUND}]

    def script(request):
        if "SEARCH" in request.human and not request.tool_results:
            return fakemodel.Call("web_search", {"query": "tide tables"})
        return fakemodel.Say("TOLD: it" if request.tool_results else "OK")

    fake_model.script = script
    change = {"plugins.entries.brave.config.webSearch.baseUrl": f"{fake_model.url}/brave"}
    async with stand(stand_args, fake_model, extra=PEOPLE, table_change=change) as live:
        await ready(live)
        await told(live)
        assert any(FOUND in raw.decode() for raw in fake_model.raw)
        assert FOUND not in json.dumps(stored(live))
        held = []
        for path in live.cfg.host_dir.rglob("*"):
            with contextlib.suppress(OSError):  # a socket, or a file gone meanwhile
                if path.is_file() and FOUND.encode() in path.read_bytes():
                    held.append(path)
        assert held == []


async def test_a_search_goes_only_to_brave_through_cores_proxy(stand_args, fake_model, key):  # noqa: F811
    fake_model.script = searching({"query": "tide tables"})
    async with stand(stand_args, fake_model, extra=PEOPLE) as live:
        await ready(live)
        answer = await told(live)
        assert "error" in answer.lower() or "fail" in answer.lower(), answer  # what the model was told
        assert set(denied(live.cfg)) == {hashlib.sha256(b"api.search.brave.com").hexdigest()[:12]}
        assert_stubs(live)
        rows = query(live.cfg, "SELECT person_id, query, refused FROM web_search_log")
        assert [tuple(row) for row in rows] == [("member", "tide tables", None)]
        # the tool as the gateway describes it to the model, within its share of the prompt's budget
        bodies = [json.loads(raw) for raw in fake_model.raw]
        tools = [tool for body in bodies for tool in body.get("tools") or [] if "web_search" in json.dumps(tool)]
        assert tools
        assert max(tokens(json.dumps(tool)) for tool in tools) <= WEB_SEARCH_TOOL_TOKENS


async def test_the_other_member_is_not_shown_it(stand_args, fake_model, key):  # noqa: F811
    async with stand(stand_args, fake_model, extra=PEOPLE) as live:
        await ready(live)
        for person, text in ((MEMBER, "one"), (OWNER, "two")):
            live.telegram.add_text(person, text)
            await wait_until(lambda text=text: f"STUB: {text}" in live.sent(), timeout=90)
        shown = {request.human: "web_search" in request.tools for request in fake_model.requests}
        assert (shown["one"], shown["two"]) == (True, False)


async def test_a_query_with_a_number_never_leaves(stand_args, fake_model, key):  # noqa: F811
    fake_model.script = searching({"query": "who has 555 0199 12"})
    async with stand(stand_args, fake_model, extra=PEOPLE) as live:
        await ready(live)
        assert REASONS["digits"] in await told(live)
        assert denied(live.cfg) == []
        assert_stubs(live)


async def test_the_gateway_starts_with_no_key(stand_args, fake_model, no_brave):  # noqa: F811
    async with stand(stand_args, fake_model, extra=PEOPLE) as live:
        await ready(live)
        live.telegram.add_text(MEMBER, "hello")
        await wait_until(lambda: "STUB: hello" in live.sent(), timeout=90)
        assert not any("web_search" in request.tools for request in fake_model.requests)


async def test_a_key_removed_turns_search_off_at_cores_next_start(stand_args, fake_model, key):  # noqa: F811
    async with stand(stand_args, fake_model, extra=PEOPLE) as live:
        await ready(live)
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
        live.telegram.add_text(MEMBER, "after")
        await wait_until(lambda: "STUB: after" in live.sent(), timeout=120)
        assert not any(
            "web_search" in request.tools for request in fake_model.requests[asked:] if request.human == "after"
        )
