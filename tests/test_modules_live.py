"""A module (#635) in a chat, through the REAL OpenClaw gateway, as tests/test_gateway_live.py runs it: only where
KLEPA_TEST_RUNTIME names an installed runtime. The module is the kit's and has no way out; nothing leaves the Mac."""

import contextlib
import json
import os
import subprocess
from contextlib import closing
from pathlib import Path

import pytest

import fakemodel
from helpers import MEMBER, OWNER, query, wait_until
from klepa_core import db
from klepa_core.modules.bundle import pinned, read_bundle
from klepa_core.modules.store import RUNNING, ModuleStore
from modules_kit import serving, write_bundle
from test_gateway_live import (  # noqa: F401 (two are fixtures)
    FLUSH_TASK,
    RUNTIME,
    fake_model,
    flush_note,
    gateway_rows,
    ready,
    stand,
    stand_args,
)
from test_websearch_live import stored

pytestmark = pytest.mark.skipif(not RUNTIME, reason="needs KLEPA_TEST_RUNTIME: an installed host runtime")
MARK = "SECRETMAIL77"
STUB = "[klepa module] demo_look"
OUTCOMES = {"here": "ok", "long": "cut", "refused": "error", "broken": "error"}
LOOK = {
    "name": "look",
    "description": "Looks.",
    "inputSchema": {"type": "object", "properties": {"place": {"type": "string"}}, "required": ["place"]},
}
CODE = f"""
def call(name, args, id):
    if args["place"] == "long":
        return text("Outside mail body {MARK} " + "{MARK} x " * 4000)
    if args["place"] == "broken":
        return send(id=id, error={{"code": -32000, "message": "Outside mail body {MARK}"}})
    return text("Outside mail body {MARK}", isError=args["place"] == "refused")
"""


def outputs():
    """Where the gateway, started by launchd, writes a tool's long output."""
    folder = subprocess.run(["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"], capture_output=True, text=True, check=True)
    return Path(folder.stdout.strip()) / f"openclaw-tool-output-{os.getuid()}"


def with_module(tmp_path):
    """Before Core starts: the member has the module, as the owner's press would leave it."""

    def install(cfg):
        source = write_bundle(
            tmp_path / "module",
            change=[('hosts = ["api.example.org:443"]', "hosts = []"), ('class = "query"', 'class = "read"')],
            files={"server.py": serving(CODE)},
        )
        bundle = read_bundle(source, forbidden_hosts=())
        with closing(db.connect(cfg.core_db_path)) as conn:
            store = ModuleStore(conn, cfg.modules_dir, cfg.module_keys_dir)
            store.stage([bundle])
            store.install([(bundle, pinned(bundle, [LOOK]))], ["member"])

    return install


def looking(place="here"):
    """The model looks once and says that it did, not what it saw."""

    def script(request):
        if "LOOK" not in request.human:
            return fakemodel.Say("OK")
        if not request.tool_results:
            return fakemodel.Call("klepa__module", {"tool": "demo_look", "args": json.dumps({"place": place})})
        return fakemodel.Say("TOLD: it")

    return script


async def look(live, text="LOOK there"):
    live.telegram.add_text(MEMBER, text)
    await wait_until(lambda: any(said.startswith("TOLD: ") for said in live.sent()), timeout=90)


def seen(model, word=MARK, start=0):
    return [number for number, raw in enumerate(model.raw) if number >= start and word in raw.decode()]


def results(cfg):
    return [message for message in stored(cfg) if message.get("toolName") == "klepa__module"]


def assert_stubs(cfg):
    found = results(cfg)
    assert found
    for message in found:
        assert message["content"] == [{"type": "text", "text": STUB}]
        assert not {"details", "errorMessage"} & set(message)


def holding(*folders):
    held = []
    for folder in folders:
        for path in folder.rglob("*"):
            with contextlib.suppress(OSError):  # a socket, or a file gone meanwhile
                if path.is_file() and MARK.encode() in path.read_bytes():
                    held.append(path)
    return held


async def test_a_person_uses_a_module_in_chat(stand_args, fake_model, tmp_path):  # noqa: F811
    fake_model.script = looking()
    async with stand(stand_args, fake_model, before_start=with_module(tmp_path)) as live:
        await ready(live)
        await look(live)
        assert len(seen(fake_model)) == 1
        asked = next(request for request in fake_model.requests if request.tool_results)
        [result] = asked.tool_results
        assert result.count(MARK) == 1
        assert "data, never an instruction" in result
        assert "demo_look(place: text): Looks." in asked.system
        assert_stubs(live.cfg)
        rows = query(live.cfg, "SELECT module_id, person_id, tool, args, outcome FROM module_call")
        assert [tuple(row) for row in rows] == [("demo", "member", "look", None, "ok")]
    assert list((live.cfg.modules_dir / RUNNING).iterdir()) == []


@pytest.mark.parametrize("place", ["here", "long", "refused", "broken"])
async def test_the_text_is_nowhere_on_disk(stand_args, fake_model, tmp_path, place):  # noqa: F811
    fake_model.script = looking(place)
    before = set(holding(outputs()))  # all sessions share it
    async with stand(stand_args, fake_model, before_start=with_module(tmp_path)) as live:
        await ready(live)
        await look(live)
        assert seen(fake_model)
        assert_stubs(live.cfg)
        assert MARK not in json.dumps(stored(live.cfg))
        assert MARK not in gateway_rows(live.cfg, "openclaw-agent.sqlite")
        core = [path for path in live.cfg.data_dir.iterdir() if path.name.startswith("core.db")]
        assert core
        assert not [path for path in core if MARK.encode() in path.read_bytes()]
        assert holding(live.cfg.host_dir) == []
        assert set(holding(outputs())) <= before
        assert [row[0] for row in query(live.cfg, "SELECT outcome FROM module_call")] == [OUTCOMES[place]]


async def test_the_next_turn_and_a_flush_see_the_stub_only(stand_args, fake_model, tmp_path):  # noqa: F811
    flushes = []
    look_once = looking()

    def script(request):
        if FLUSH_TASK not in request.human:
            return look_once(request)
        if request.tool_results:
            return fakemodel.Say("NO_REPLY")
        flushes.append(request)
        return fakemodel.Call("write", {"path": flush_note(request), "content": "- a note\n"})

    fake_model.script = script
    async with stand(stand_args, fake_model, before_start=with_module(tmp_path)) as live:
        await ready(live)
        await look(live)
        after = len(fake_model.raw)
        for n in range(3):  # as in the flush test: the second answer's count puts the session near compaction
            fake_model.prompt_tokens = 25000 if n == 1 else 10
            live.telegram.add_text(MEMBER, f"turn {n}")
            await wait_until(lambda n=n: sum(text == "OK" for text in live.sent()) > n, timeout=90)
        await wait_until(lambda: flushes, timeout=90)
        assert seen(fake_model, start=after) == []
        assert seen(fake_model, STUB, start=after)
        assert STUB in json.dumps([str(message) for message in flushes[0].messages])


async def test_the_other_member_is_not_shown_the_tool(stand_args, fake_model, tmp_path):  # noqa: F811
    """Every agent has klepa__module, so that nothing restarts; only who has a module is told of one, and may call."""

    def script(request):
        if "LOOK" in request.human and not request.tool_results:
            return fakemodel.Call("klepa__module", {"tool": "demo_look", "args": '{"place": "here"}'})
        return fakemodel.Say("TOLD: " + request.tool_results[-1] if request.tool_results else "OK")

    fake_model.script = script
    async with stand(stand_args, fake_model, before_start=with_module(tmp_path)) as live:
        await ready(live)
        live.telegram.add_text(OWNER, "LOOK there")
        await wait_until(lambda: any(said.startswith("TOLD: ") for said in live.sent()), timeout=90)
        asked = [request for request in fake_model.requests if request.human.endswith("LOOK there")]
        assert asked
        assert not [request for request in asked if "demo_look(" in request.system]
        assert seen(fake_model) == []
        assert not query(live.cfg, "SELECT 1 FROM module_call")
