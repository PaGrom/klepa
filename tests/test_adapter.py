import asyncio
import functools
import json
import os
import socket
import sqlite3
import stat
import types
from types import SimpleNamespace

import pytest

from fakeadapter import FakeAdapter
from gatefakes import supervisor_of
from helpers import MEMBER, OWNER, host_peers, topic_table, wait_until
from klepa_core.events import EventLog
from klepa_core.host.adapter import (
    ATTEMPT_SECONDS,
    REPLAYED_SENDER,
    SIGNATURE_HEADER,
    TABS_GRACE_SECONDS,
    UNHEARD_REFUSED_SECONDS,
    UNHEARD_SECONDS,
    AdapterServer,
    BootSequence,
    sign_body,
)
from klepa_core.host.agents import Agents
from klepa_core.host.asked import SAID
from klepa_core.host.instruction import ANSWER_NOW, TOOLS, answer_now_part, instruction
from klepa_core.host.matter_tools import SAID_DONE_ITEM
from klepa_core.host.queue import HostQueue, text_digest
from klepa_core.host.supervisor import PROBE_BLOCK, HostTiming
from klepa_core.host.tools import ToolBox, signature
from klepa_core.host.turns import REPORT_SECONDS, TurnRegistry
from klepa_core.slowsends import LATE_SECONDS, SlowSends

KEY = b"k" * 32


class FakeAlerts:
    def __init__(self):
        self.raised = []

    def raise_(self, name, **fields):
        self.raised.append((name, fields))
        return True


def server_for(path, cfg, conn, queue, turns, events, supervisor, alerts=None):
    persons = {member.telegram_id: member.person_id for member in cfg.members}
    names = {member.person_id: member.name for member in cfg.members}
    tools = ToolBox(conn, KEY, persons, names)
    return AdapterServer(
        path, KEY, supervisor, turns, queue, events, cfg.locale, instruction("en"), tools, alerts=alerts
    )


@pytest.fixture
async def server(core_db, short_dir):
    cfg, conn, journal = core_db
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers(KEY))
    turns = TurnRegistry(conn, queue)
    events = EventLog(conn)
    supervisor = supervisor_of(conn, queue, events, timing=HostTiming(first_heartbeat=60, probe=60, tick=0.01))
    path = short_dir / "run" / "adapter.sock"
    adapter_server = server_for(path, cfg, conn, queue, turns, events, supervisor, FakeAlerts())
    stop = asyncio.Event()
    task = asyncio.create_task(adapter_server.serve_forever(stop))
    await wait_until(path.exists)
    yield adapter_server, FakeAdapter(path, KEY), conn, journal
    stop.set()
    await asyncio.wait_for(task, 5)


@pytest.fixture
def channel(server):
    return server


async def test_an_unsigned_or_foreign_message_changes_nothing(server):
    adapter_server, adapter, conn, journal = server
    channel_row(adapter_server, journal, 1, 10, "hi")
    body = json.dumps({"type": "prompt_built", "boot_id": "boot-aaaaaaaa", "seq": 1, "run_id": "r1"}).encode()
    assert (await adapter.post(body, None))[0] == 401
    assert (await adapter.post(body, sign_body(b"x" * 32, body)))[0] == 401
    assert conn.execute("SELECT COUNT(*) FROM host_run").fetchone()[0] == 0
    assert adapter_server.boots.boot_id is None  # the sequence did not move either
    assert "adapter_rejected" in EventLog(conn).kinds()


async def test_a_signature_header_that_is_not_ascii_is_refused_cleanly(server):
    _, adapter, _, _ = server
    body = json.dumps({"type": "heartbeat", "boot_id": "boot-aaaaaaaa", "seq": 1}).encode()
    assert (await adapter.post(body, "é" * 64))[0] == 401


async def test_answers_are_signed_and_carry_the_pair(server):
    _, adapter, _, _ = server
    status, body = await adapter.heartbeat()
    assert (status, body["ok"], body["boot_id"], body["seq"]) == (200, True, adapter.boot_id, 1)


async def test_a_repeat_is_refused_and_a_replaced_boot_never_comes_back(server):
    _, adapter, _, _ = server

    def signed(seq, boot_id=None):
        body = json.dumps({"type": "heartbeat", "boot_id": boot_id or adapter.boot_id, "seq": seq}).encode()
        return body, sign_body(KEY, body)

    assert (await adapter.post(*signed(5)))[0] == 200
    assert (await adapter.post(*signed(5)))[0] == 409  # a repeat
    assert (await adapter.post(*signed(4)))[0] == 200  # sent at the same moment, arrived later: fine
    old = adapter.boot_id
    adapter.restart()
    assert (await adapter.heartbeat())[0] == 200
    assert (await adapter.post(*signed(6, old)))[0] == 409


@pytest.mark.parametrize(
    "message",
    [
        {"type": "heartbeat", "boot_id": "short", "seq": 1},
        {"type": "heartbeat", "boot_id": "boot-aaaaaaaa"},
        {"type": "heartbeat", "boot_id": "boot-aaaaaaaa", "seq": True},
        {"type": "reboot", "boot_id": "boot-aaaaaaaa", "seq": 1},
        ["not", "an", "object"],
    ],
)
async def test_malformed_messages_are_refused(server, message):
    _, adapter, _, _ = server
    body = json.dumps(message).encode()
    assert (await adapter.post(body, sign_body(KEY, body)))[0] == 400


async def test_before_dispatch_lets_every_issued_message_go_on_to_a_turn(server):
    _, adapter, _, _ = server
    assert (await adapter.dispatch(OWNER, 10))[1]["handled"] is False


async def test_a_built_prompt_gets_cores_instruction_its_tools_and_the_failure_text(server):
    _, adapter, _, _ = server
    _, answer = await adapter.send("prompt_built", run_id="run-1", **CHANNEL_IDS)
    assert answer["instruction"] == instruction("en")
    assert answer["tools_allow"] == list(TOOLS)
    assert answer["failure"].startswith("I couldn't answer just now")


async def test_a_registered_turn_reaches_the_model(server):
    adapter_server, adapter, conn, journal = server
    channel_row(adapter_server, journal, 1, 10, "hi")
    turn = await channel_turn(adapter, "run-1", "hi")
    assert turn["outcome"] == "pass"
    assert conn.execute("SELECT host_message_id FROM host_run WHERE run_id='run-1'").fetchone()[0] is not None
    assert "turn_registered" in EventLog(conn).kinds()


@pytest.mark.parametrize(
    ("facts", "taken"),
    [
        ("the first", 0),
        ("the second", 1),
        # a prompt Core cannot tell: the newest, which a prompt OpenClaw joined from several texts most likely answers
        ({"prompt_sha256": "not hex", "prompt_units": 10}, 1),
        ({"prompt_sha256": "0" * 64, "prompt_units": -1}, 1),
        ({"prompt_sha256": "0" * 64, "prompt_units": True}, 1),
    ],
)
async def test_a_turn_takes_the_message_its_prompt_reports(server, facts, taken):
    adapter_server, adapter, conn, journal = server
    channel_row(adapter_server, journal, 1, 10, "the first")
    channel_row(adapter_server, journal, 2, 11, "the second")
    if isinstance(facts, str):
        sha, units = text_digest(facts)
        facts = {"prompt_sha256": sha, "prompt_units": units}
    await adapter.send("prompt_built", run_id="run-1", **CHANNEL_IDS)
    status, turn = await adapter.send("turn_start", run_id="run-1", **CHANNEL_IDS, **facts)
    assert (status, turn["outcome"]) == (200, "pass")
    ids = [row[0] for row in conn.execute("SELECT id FROM host_message ORDER BY id")]
    assert conn.execute("SELECT host_message_id FROM host_run WHERE run_id='run-1'").fetchone()[0] == ids[taken]


async def test_a_turn_on_hold_is_blocked_with_the_hold_text(server):
    adapter_server, adapter, _, journal = server
    channel_row(adapter_server, journal, 1, 10, "hi")
    adapter_server.supervisor.pause()
    turn = await channel_turn(adapter, "run-1", "hi")
    assert (turn["outcome"], turn["message"]) == ("block", adapter_server.locale.text("hold"))


async def test_a_failed_turn_of_a_person_alerts_the_owner_and_a_blocked_one_does_not(server):
    adapter_server, adapter, conn, journal = server
    channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    await adapter.turn_reply("run-1", error=True, error_kind="auth")
    await adapter.turn_reply("run-unknown", error=True, error_kind="auth")  # a run Core never registered
    # A refused token also raises its own alert: an hourly host_turn_failed of another reason must not hide it.
    assert adapter_server.alerts.raised == [
        ("host_turn_failed", {"reason": "auth"}),
        ("host_model_auth", {"reason": "auth"}),
    ]
    assert conn.execute("SELECT succeeded FROM host_run WHERE run_id='run-1'").fetchone()[0] == 0


@pytest.mark.parametrize("sent_first", [False, True])
async def test_an_answer_not_reported_as_sent_is_a_slow_send(server, sent_first):
    """#999. OpenClaw's two reports of an answer may come in either order."""
    adapter_server, adapter, conn, journal = server
    now = [1000.0]
    adapter_server.slow = slow = SlowSends(EventLog(conn), clock=lambda: now[0])
    channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    if sent_first:
        await adapter.send("turn_sent", run_id="run-1", success=True)
    await adapter.turn_reply("run-1")
    now[0] += LATE_SECONDS
    slow.look()
    assert slow.shown is not sent_first
    await adapter.send("turn_sent", run_id="run-1", success=True)
    slow.look()
    assert not slow.shown


async def test_a_gateway_that_starts_anew_reports_no_old_answers(server):
    adapter_server, adapter, conn, journal = server
    now = [1000.0]
    adapter_server.slow = slow = SlowSends(EventLog(conn), clock=lambda: now[0])
    channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    await adapter.turn_reply("run-1")
    adapter.restart()
    await adapter.heartbeat()
    now[0] += LATE_SECONDS
    slow.look()
    assert not slow.shown


async def test_a_model_gone_in_a_persons_turn_asks_the_owner_to_pick_one(server):
    adapter_server, adapter, _, journal = server
    gone: list[bool] = []
    adapter_server.supervisor.on_model_gone = lambda: gone.append(True)
    channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    await adapter.turn_reply("run-1", error=True, error_kind="model")
    assert gone == [True]


async def test_a_busy_provider_in_a_persons_turn_is_no_token_alert(server):
    adapter_server, adapter, _, journal = server

    class Reader:
        def __init__(self):
            self.person_errors = []

        def on_person_error(self, kind):
            self.person_errors.append(kind)

    adapter_server.reader = reader = Reader()
    channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    await adapter.turn_reply("run-1", error=True, error_kind="rate_limit")
    assert adapter_server.alerts.raised == [("host_turn_failed", {"reason": "rate_limit"})]
    assert reader.person_errors == ["rate_limit"]  # a person's turn that met a busy provider pauses the readings


async def test_a_tool_that_breaks_tells_the_model_and_core_goes_on(server, short_dir, monkeypatch):
    import aiohttp

    adapter_server, _, conn, _ = server

    def broken(name, arguments):
        raise KeyError("a bug")

    monkeypatch.setattr(adapter_server.tools, "call", broken)
    connector = aiohttp.UnixConnector(path=str(short_dir / "run" / "adapter.sock"))
    call = {"name": "search", "arguments": {}}
    async with (
        aiohttp.ClientSession(connector=connector) as session,
        session.post("http://core/v1/tool", json=call) as response,
    ):
        answer = (response.status, await response.json())
    assert answer == (200, {"isError": True, "content": [{"type": "text", "text": "Klepa's tool failed."}]})
    assert EventLog(conn).kinds().count("tool_failed") == 1


async def test_a_change_done_as_asked_bears_its_mark_to_the_plugin(server, short_dir, monkeypatch):
    """#789: the plugin sends the model's words by it. A replay is given the kept answer, and so the mark again."""
    adapter_server, _, _, _ = server
    dropped = {"status": "dropped", "id": "i1", "say": SAID_DONE_ITEM}
    for answer, bears in ((dropped, True), (dropped | {"course": []}, False)):
        monkeypatch.setattr(adapter_server.tools, "call", lambda name, arguments, answer=answer: answer)
        call = {"name": "drop", "arguments": {"id": "i1", "_klepa": {"run_id": "run-1"}}}
        for _ in range(2):
            status, said = await post_tool(short_dir, call)
            assert (status, said["isError"]) == (200, False)
            assert json.loads(said["content"][0]["text"]) == (
                {"as_asked": True} | answer | {"say": SAID} if bears else answer
            )


async def post_tool(short_dir, call):
    import aiohttp

    connector = aiohttp.UnixConnector(path=str(short_dir / "run" / "adapter.sock"))
    async with (
        aiohttp.ClientSession(connector=connector) as session,
        session.post("http://core/v1/tool", json=call) as response,
    ):
        return response.status, await response.json()


async def test_a_tool_may_answer_with_a_picture_and_may_wait(server, short_dir, monkeypatch):
    """Stage 2c-2: a picture goes to the model as an MCP image block beside its meta; a tool may await (a page drawn
    in the sandbox); a refusal raised after the await is a refusal, not a failure."""
    import base64

    from klepa_core.host.tools import Picture, ToolRefused

    adapter_server, _, conn, _ = server

    async def drawn():
        return Picture({"id": "r1", "page": 1}, b"\xff\xd8\xff" + b"x" * 1000)

    async def refused():
        raise ToolRefused("no such record")

    answers = {"view": drawn, "late": refused}
    monkeypatch.setattr(adapter_server.tools, "call", lambda name, arguments: answers[name]())
    status, answer = await post_tool(short_dir, {"name": "view", "arguments": {}})
    assert status == 200
    assert answer["isError"] is False
    text, image = answer["content"]
    assert json.loads(text["text"]) == {"id": "r1", "page": 1}
    assert image == {
        "type": "image",
        "data": base64.b64encode(b"\xff\xd8\xff" + b"x" * 1000).decode(),
        "mimeType": "image/jpeg",
    }
    _, answer = await post_tool(short_dir, {"name": "late", "arguments": {}})
    assert answer == {"isError": True, "content": [{"type": "text", "text": "no such record"}]}
    assert EventLog(conn).kinds().count("tool_refused") == 1
    assert EventLog(conn).kinds().count("tool_failed") == 0


async def test_a_picture_the_mcp_shim_would_drop_is_refused_by_core_first(server, short_dir, monkeypatch):
    """The shim drops answers over 1 MiB (mcp.ts); base64 grows a picture by a third: Core refuses above ANSWER_MAX."""
    from klepa_core.host.tools import ANSWER_MAX, Picture

    adapter_server, _, _, _ = server
    big = Picture({"id": "r1"}, b"\xff\xd8\xff" + b"x" * 700_000)
    monkeypatch.setattr(adapter_server.tools, "call", lambda name, arguments: big)
    _, answer = await post_tool(short_dir, {"name": "view", "arguments": {}})
    assert answer == {"isError": True, "content": [{"type": "text", "text": "the picture is too large"}]}
    assert ANSWER_MAX <= 900_000


async def test_cores_tools_are_listed_and_a_signed_call_runs(server, short_dir):
    import aiohttp

    adapter_server, adapter, conn, journal = server
    channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    connector = aiohttp.UnixConnector(path=str(short_dir / "run" / "adapter.sock"))
    async with aiohttp.ClientSession(connector=connector) as session:
        async with session.get("http://core/v1/tools") as response:
            listed = await response.json()
        params = {"query": "insurance"}
        sig = signature(KEY, "run-1", "call-1", "search", params)
        call = {
            "name": "search",
            "arguments": params | {"_klepa": {"run_id": "run-1", "tool_call_id": "call-1", "sig": sig}},
        }
        async with session.post("http://core/v1/tool", json=call) as response:
            ran = await response.json()
        async with session.post("http://core/v1/tool", json={"name": "search", "arguments": params}) as response:
            refused = await response.json()
    assert sorted(tool["name"] for tool in listed["tools"]) == [
        "ask_payment",
        "cut_pdf",
        "done",
        "drop",
        "drop_note_lines",
        "forget",
        "get",
        "judge_lines",
        "label_record",
        "learn_habit",
        "link_text",
        "make_pdf",
        "matter",
        "matters",
        "module",
        "name_sentences",
        "offer_answers",
        "offer_workflow",
        "plan",
        "recall",
        "remember",
        "save_text",
        "say_filed",
        "say_reminder",
        "search",
        "send_original",
        "view_draft",
        "view_page",
        "week",
        "week_summary",
        "workflows",
        "write_news",
        "write_nudge",
        "write_week",
    ]
    assert ran == {"isError": False, "content": [{"type": "text", "text": '{"facts": [], "results": []}'}]}
    assert refused["isError"] is True
    assert EventLog(conn).kinds().count("tool_refused") == 1


async def test_a_turn_without_an_issued_message_is_refused_and_logged(server):
    adapter_server, adapter, conn, _ = server
    ids = {"chat_id": str(OWNER), "sender_id": str(OWNER), "session_key": f"agent:main:telegram:direct:{OWNER}"}
    await adapter.send("prompt_built", run_id="run-1", **ids)
    _, turn = await adapter.send("turn_start", run_id="run-1", **ids)
    # not the hold text: it promises an answer later, which nothing keeps here (the final review of 2a); the owner's
    # own text names no owner (#334)
    assert (turn["outcome"], turn["message"]) == ("block", adapter_server.locale.text("turn_failed_owner"))
    row = conn.execute("SELECT data FROM event_log WHERE kind='turn_refused'").fetchone()
    assert json.loads(row[0])["reason"] == "no_issued_message"


async def test_the_socket_is_private(server, short_dir):
    assert stat.S_IMODE(os.stat(short_dir / "run" / "adapter.sock").st_mode) == 0o600
    assert stat.S_IMODE(os.stat(short_dir / "run").st_mode) == 0o700


async def test_a_file_in_the_sockets_place_is_never_removed(core_db, short_dir):
    cfg, conn, journal = core_db
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers(KEY))
    events = EventLog(conn)
    supervisor = supervisor_of(conn, queue, events)
    (short_dir / "run").mkdir(mode=0o700)
    path = short_dir / "run" / "adapter.sock"
    path.write_text("not a socket")
    adapter_server = server_for(path, cfg, conn, queue, TurnRegistry(conn, queue), events, supervisor)
    with pytest.raises(OSError):  # noqa: PT011 - the bind fails, whatever errno the platform picks
        await adapter_server.serve_forever(asyncio.Event())
    assert path.read_text() == "not a socket"


async def test_a_socket_left_by_a_stopped_core_is_replaced(core_db, short_dir):
    (short_dir / "run").mkdir(mode=0o700)
    path = short_dir / "run" / "adapter.sock"
    leftover = socket.socket(socket.AF_UNIX)
    leftover.bind(str(path))
    leftover.close()
    cfg, conn, journal = core_db
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers(KEY))
    events = EventLog(conn)
    adapter_server = server_for(
        path, cfg, conn, queue, TurnRegistry(conn, queue), events, supervisor_of(conn, queue, events)
    )
    stop = asyncio.Event()
    task = asyncio.create_task(adapter_server.serve_forever(stop))
    adapter = FakeAdapter(path, KEY)
    await wait_until(lambda: adapter_server.boots.boot_id is None and path.exists())
    for _ in range(50):
        try:
            assert (await adapter.heartbeat())[0] == 200
            break
        except OSError:
            await asyncio.sleep(0.02)
    stop.set()
    await asyncio.wait_for(task, 5)


async def test_a_core_that_goes_down_while_its_socket_opens_leaves_none_behind(core_db, short_dir):
    """The start was cut half-way: the socket stayed open, and answered with Core's databases closed."""
    cfg, conn, journal = core_db
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers(KEY))
    events = EventLog(conn)
    supervisor = supervisor_of(conn, queue, events)
    path = short_dir / "run" / "adapter.sock"
    for steps in range(1, 8):  # wherever in its start it is cut
        server = server_for(path, cfg, conn, queue, TurnRegistry(conn, queue), events, supervisor)
        task = asyncio.create_task(server.serve_forever(asyncio.Event()))
        for _ in range(steps):
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(OSError):  # noqa: PT011 - no socket, or nobody behind it
            await FakeAdapter(path, KEY).heartbeat()


def test_boot_sequence_takes_each_seq_once_within_a_window():
    boots = BootSequence(keep=2, window=4)
    assert boots.accept("a" * 8, 10)
    assert not boots.accept("a" * 8, 10)
    assert boots.accept("a" * 8, 8)
    assert not boots.accept("a" * 8, 6)  # too far behind the newest
    assert boots.accept("b" * 8, 0)
    assert not boots.accept("a" * 8, 11)  # a replaced boot


async def test_a_refusal_is_logged_without_what_the_model_wrote(server, short_dir):
    """Events keep reasons, never parameters: a parameter name the model made up may carry a person's data, and
    core.db goes into the snapshots. The model still learns what it got wrong."""
    import aiohttp

    adapter_server, adapter, conn, journal = server
    channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    params = {"query": "x", "passport 4509 123456": "1"}
    sig = signature(KEY, "run-1", "call-1", "search", params)
    call = {
        "name": "search",
        "arguments": params | {"_klepa": {"run_id": "run-1", "tool_call_id": "call-1", "sig": sig}},
    }
    connector = aiohttp.UnixConnector(path=str(short_dir / "run" / "adapter.sock"))
    async with (
        aiohttp.ClientSession(connector=connector) as session,
        session.post("http://core/v1/tool", json=call) as response,
    ):
        answer = await response.json()
    assert answer["isError"] is True
    assert "passport 4509 123456" in answer["content"][0]["text"]
    logged = [row[0] for row in conn.execute("SELECT data FROM event_log WHERE kind='tool_refused'")]
    assert logged == ['{"reason": "unknown parameters"}']


async def test_a_turn_gets_its_persons_habits_and_no_one_elses(server):
    """Stage 3a: the writing person's habits of answering come after Core's instruction, rendered by Core as data."""
    from klepa_core.knowledge import Knowledge, MessageSource

    adapter_server, adapter, conn, _ = server
    knowledge = Knowledge(conn, EventLog(conn))
    adapter_server.knowledge = knowledge
    knowledge.learn_habit(
        person="member",
        kind="length",
        value="short answers",
        quote="short answers",
        source=MessageSource(MEMBER, 1, "short answers"),
    )
    knowledge.learn_habit(
        person="owner", kind="tone", value="formal", quote="be formal", source=MessageSource(OWNER, 2, "be formal")
    )
    _, answer = await adapter.send("prompt_built", run_id="run-1", **CHANNEL_IDS)
    name = next(member.name for member in adapter_server.queue.members.values() if member.person_id == "member")
    assert answer["instruction"] == instruction("en") + f"\n## How {name} likes answers\n- length: short answers\n"
    assert "formal" not in answer["instruction"]


async def test_a_wish_for_the_summary_is_not_in_a_persons_turn(server):
    """#1209: it is for the summary's own turn; a chat's turn has no use for it."""
    from klepa_core.knowledge import Knowledge, MessageSource

    adapter_server, adapter, conn, _ = server
    knowledge = Knowledge(conn, EventLog(conn))
    adapter_server.knowledge = knowledge
    for kind, value in (("tone", "formal"), ("summary", "no training")):
        knowledge.learn_habit(
            person="member", kind=kind, value=value, quote=value, source=MessageSource(MEMBER, 1, value)
        )
    _, answer = await adapter.send("prompt_built", run_id="run-1", **CHANNEL_IDS)
    assert "- tone: formal" in answer["instruction"]
    assert "no training" not in answer["instruction"]


async def test_the_habit_block_stays_within_400_characters(server):
    from klepa_core.knowledge import Knowledge, MessageSource

    adapter_server, adapter, conn, _ = server
    knowledge = Knowledge(conn, EventLog(conn))
    adapter_server.knowledge = knowledge
    for kind in ("language", "length", "format", "naming", "tone"):
        value = " ".join([kind] * 12)[:120]
        knowledge.learn_habit(
            person="member", kind=kind, value=value, quote=value, source=MessageSource(MEMBER, 1, value)
        )
    _, answer = await adapter.send("prompt_built", run_id="run-1", **CHANNEL_IDS)
    block = answer["instruction"][len(instruction("en")) :]
    assert 0 < len(block) <= 400
    assert block.endswith("\n")  # whole lines only


async def test_a_reading_turn_gets_no_habits(server):
    from helpers import reader_of
    from klepa_core.host.instruction import reader_instruction
    from klepa_core.knowledge import Knowledge, MessageSource

    adapter_server, adapter, conn, _ = server
    adapter_server.knowledge = Knowledge(conn, EventLog(conn))
    adapter_server.knowledge.learn_habit(
        person="owner", kind="tone", value="formal", quote="be formal", source=MessageSource(OWNER, 2, "be formal")
    )
    peer = reader_of("shared", KEY)
    adapter_server.reader = KindReader(peer, "reading")
    message = job_message(conn, peer)
    adapter_server.turns.preregister(f"job-{message}", adapter.boot_id, message)
    key = f"agent:main:klepa-job:{message}"
    _, answer = await adapter.send("prompt_built", run_id=f"job-{message}", session_key=key)
    assert answer["instruction"] == reader_instruction()


async def test_a_billing_failure_is_no_token_alert_and_its_text_says_what_to_check(server):
    """The final review of 2a's deferred minor: a billing problem was told as a token to log in again."""
    adapter_server, adapter, _, journal = server
    channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    await adapter.turn_reply("run-1", error=True, error_kind="billing")
    assert adapter_server.alerts.raised == [("host_turn_failed", {"reason": "billing"})]
    assert "credit" in adapter_server.locale.service_text("alert_host_turn_failed", reason="billing")


async def test_channel_mode_knows_the_gates_probes_by_their_sessions(server):
    """Channel mode (v3 phase 1b): the gate's probes are agent RPC runs on sessions of their own, with no chat."""
    adapter_server, adapter, _, _ = server
    supervisor = adapter_server.supervisor
    supervisor.probe_id, supervisor.probe_key = -1, "agent:main:klepa-probe:0a1b2c3d4e5f"
    facts = {"session_key": supervisor.probe_key}
    _, built = await adapter.send("prompt_built", run_id="run-p", **facts)
    assert (built["ok"], built["tools_allow"]) == (True, [])
    _, turn = await adapter.send("turn_start", run_id="run-p", **facts)
    assert (turn["outcome"], turn["message"]) == ("block", PROBE_BLOCK)
    assert supervisor._probe_turn == supervisor._probe_blocked == -1  # nothing is sent: the block is the proof

    supervisor.model_probe_id, supervisor.model_probe_key = -2, "agent:main:klepa-modelprobe:0a1b2c3d4e5f"
    supervisor._model_reply = None
    facts = {"session_key": supervisor.model_probe_key}
    _, built = await adapter.send("prompt_built", run_id="run-m", **facts)
    assert (built["ok"], built["tools_allow"]) == (True, [])
    _, turn = await adapter.send("turn_start", run_id="run-m", **facts)
    assert turn["outcome"] == "pass"  # the model probe reaches the model
    await adapter.turn_reply("run-m", error=True, error_kind="auth")
    assert supervisor._model_reply == (False, "auth")
    assert adapter_server.alerts.raised == []


async def test_a_session_that_only_looks_like_a_probe_is_no_probe(server):
    adapter_server, adapter, _, _ = server
    supervisor = adapter_server.supervisor
    supervisor.probe_id, supervisor.probe_key = -1, "agent:main:klepa-probe:0a1b2c3d4e5f"
    _, turn = await adapter.send("turn_start", run_id="run-x", session_key="agent:main:klepa-probe:ffffffffffff")
    assert turn["outcome"] == "block"
    assert turn["message"] != PROBE_BLOCK
    assert supervisor._probe_turn is None


# ---- channel mode (v3 phase 1b-2) -----------------------------------------------------------------------------------


class StubIntake:
    def __init__(self, handled):
        self.handled = handled
        self.seen = []

    async def dispatch(self, facts):
        self.seen.append(facts)
        return self.handled

    def secret_taken(self, facts):
        return False


@pytest.mark.parametrize("handled", [True, False])
async def test_a_channel_message_goes_through_the_intake(server, handled):
    adapter_server, adapter, _, _ = server
    adapter_server.channel, adapter_server.intake = True, StubIntake(handled)
    status, answer = await adapter.send(
        "dispatch", sender_id=str(MEMBER), chat_id=str(MEMBER), message_id="10", text="hi"
    )
    assert (status, answer["handled"]) == (200, handled)
    assert adapter_server.intake.seen[0]["text"] == "hi"


async def test_a_channel_turn_on_the_members_own_session_reaches_the_model(server):
    adapter_server, adapter, conn, journal = server
    message = {"message_id": 10, "date": 1, "chat": {"id": MEMBER}, "from": {"id": MEMBER}, "text": "hi"}
    journal.append_batch([{"update_id": 1, "message": message}], "t")
    adapter_server.queue.enqueue(1, MEMBER, 10, MEMBER, 1)
    adapter_server.queue.handed_over(1, "hi")
    ids = {"chat_id": str(MEMBER), "sender_id": str(MEMBER), "session_key": f"agent:main:telegram:direct:{MEMBER}"}
    built = (await adapter.send("prompt_built", run_id="run-1", **ids))[1]
    assert built["tools_allow"]  # a person's turn gets Core's tools
    sha, units = text_digest("hi")
    status, turn = await adapter.send("turn_start", run_id="run-1", **ids, prompt_sha256=sha, prompt_units=units)
    assert (status, turn["outcome"]) == (200, "pass")
    row = conn.execute("SELECT chat_id, sender_id, host_message_id FROM host_run WHERE run_id = 'run-1'").fetchone()
    assert tuple(row) == (MEMBER, MEMBER, 1)


async def test_a_channel_turn_on_a_stand_in_is_refused(server):
    adapter_server, adapter, _, journal = server
    channel_row(adapter_server, journal, 1, 10, "hi")
    _, turn = await adapter.turn_start("run-1", 2**51 + 5)  # no member's id
    assert turn["outcome"] == "block"


CHANNEL_IDS = {"chat_id": str(MEMBER), "sender_id": str(MEMBER), "session_key": f"agent:main:telegram:direct:{MEMBER}"}


def channel_row(adapter_server, journal, update_id, message_id, text):
    """A member's text as the channel intake leaves it: enqueued and handed over to OpenClaw's own turn."""
    message = {"message_id": message_id, "date": 1, "chat": {"id": MEMBER}, "from": {"id": MEMBER}, "text": text}
    journal.append_batch([{"update_id": update_id, "message": message}], "t")
    adapter_server.queue.enqueue(update_id, MEMBER, message_id, MEMBER, 1)
    sql = "SELECT id FROM host_message WHERE message_id = ?"
    row_id = adapter_server.queue.conn.execute(sql, (message_id,)).fetchone()[0]
    adapter_server.queue.handed_over(row_id, text)
    return row_id


async def channel_turn(adapter, run_id, text):
    await adapter.send("prompt_built", run_id=run_id, **CHANNEL_IDS)
    sha, units = text_digest(text)
    return (await adapter.send("turn_start", run_id=run_id, **CHANNEL_IDS, prompt_sha256=sha, prompt_units=units))[1]


def answered(conn, row_id):
    return conn.execute("SELECT answered_at FROM host_message WHERE id = ?", (row_id,)).fetchone()[0] is not None


@pytest.mark.parametrize("error", [False, True])
async def test_a_channel_turns_reply_closes_its_row(channel, error):
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    assert (await channel_turn(adapter, "run-1", "hi"))["outcome"] == "pass"
    assert not answered(conn, row)
    await adapter.send("turn_reply", run_id="run-1", error=error)  # an error's failure text went to the person
    assert answered(conn, row)


async def test_a_channel_turn_that_ends_without_a_reply_closes_its_row(channel):
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    status, _ = await adapter.send("turn_end", run_id="run-1", session_key=CHANNEL_IDS["session_key"], success=True)
    assert status == 200
    assert answered(conn, row)
    assert "turn_closed" in EventLog(conn).kinds()


async def test_core_hears_of_tools_a_turn_could_not_use_and_of_later_names(channel):
    """#766: it went unseen for days. The owner is told of tools that were missing, not of those that work under
    another name; each once for a run, by names Core knows alone."""
    adapter_server, adapter, conn, _ = channel
    ends = functools.partial(adapter.send, "turn_end", session_key=CHANNEL_IDS["session_key"], success=True)
    await ends(run_id="run-1", tools_renamed=["klepa__search"])
    assert adapter_server.alerts.raised == []
    odd = ["klepa__search", "klepa__get", "a person's words", "klepa__x; more", 7]
    for _ in range(2):  # sent again: the answer was lost
        await ends(run_id="run-2", tools_missing=odd, tools_renamed="klepa__search")
    assert adapter_server.alerts.raised == [("tools_missing", {"tools": "get, search"})]
    rows = conn.execute("SELECT kind, data FROM event_log WHERE kind LIKE 'tools_%' ORDER BY id").fetchall()
    assert [(row[0], json.loads(row[1])["tools"]) for row in rows] == [
        ("tools_renamed", ["search"]),
        ("tools_missing", ["get", "search"]),
    ]
    assert "get, search" in adapter_server.locale.service_text("alert_tools_missing", tools="get, search")
    await ends(run_id="job-7", tools_missing=["klepa__save_text"])  # a background job tries again by itself
    await ends(run_id="run-3", tools_missing=["klepa__get"], success=False)  # and OpenClaw after a failed attempt
    assert len(adapter_server.alerts.raised) == 1
    await ends(run_id="run-3", tools_missing=["klepa__get"])  # which had them no more than the first
    assert len(adapter_server.alerts.raised) == 2


async def test_a_blocked_channel_turn_leaves_its_row_open(channel):
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    adapter_server.supervisor.turns_blocked = lambda: True
    assert (await channel_turn(adapter, "run-1", "hi"))["outcome"] == "block"
    await adapter.send("turn_end", run_id="run-1", session_key=CHANNEL_IDS["session_key"], success=False)
    assert not answered(conn, row)  # nobody answered it: what comes next for it is the recovery's (1b-2b)


async def test_a_second_channel_run_claims_the_next_row_not_the_closed_one(channel):
    adapter_server, adapter, conn, journal = channel
    first = channel_row(adapter_server, journal, 1, 10, "one")
    second = channel_row(adapter_server, journal, 2, 11, "two")
    await channel_turn(adapter, "run-1", "one")
    await adapter.send("turn_reply", run_id="run-1", error=False)
    assert (await channel_turn(adapter, "run-2", "something else"))["outcome"] == "pass"  # an unknown prompt: oldest
    taken = conn.execute("SELECT host_message_id FROM host_run WHERE run_id = 'run-2'").fetchone()[0]
    assert (answered(conn, first), taken) == (True, second)


async def test_channel_tools_offer_quick_answers_too(channel):
    """1b-8 (#350): Core puts them on OpenClaw's sent answer."""
    _, adapter, _, _ = channel
    built = (await adapter.send("prompt_built", run_id="run-1", **CHANNEL_IDS))[1]
    assert "klepa__offer_answers" in built["tools_allow"]
    assert "klepa__remember" in built["tools_allow"]


@pytest.mark.parametrize("kind", ["turn_reply", "turn_end"])
async def test_a_forwarded_channel_run_marks_its_row_even_without_a_tool_call(channel, kind):
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    extra = {"error": False} if kind == "turn_reply" else {"session_key": CHANNEL_IDS["session_key"], "success": True}
    await adapter.send(kind, run_id="run-1", forwarded=True, **extra)
    assert conn.execute("SELECT forwarded FROM host_message WHERE id = ?", (row,)).fetchone()[0] == 1


async def test_a_channel_run_not_told_of_a_forward_leaves_its_row_the_persons_own(channel):
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    await adapter.send("turn_reply", run_id="run-1", error=False, forwarded="yes")
    assert conn.execute("SELECT forwarded FROM host_message WHERE id = ?", (row,)).fetchone()[0] == 0


# ---- 1b-2b: recovery ----


async def test_a_failed_send_reopens_the_row_its_run_closed(channel):
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    await adapter.send("turn_end", run_id="run-1", session_key=CHANNEL_IDS["session_key"], success=True)
    await adapter.send("turn_reply", run_id="run-1", error=False)
    assert answered(conn, row)
    status, answer = await adapter.send("turn_sent", run_id="run-1", success=False, refused=True)
    assert (status, answer["ok"]) == (200, True)
    assert not answered(conn, row)  # the person got nothing: the replay answers it
    assert "turn_reopened" in EventLog(conn).kinds()


@pytest.mark.parametrize("closed", [True, False], ids=["after its end", "before its end"])
@pytest.mark.parametrize("known", [{}, {"one_message": True}])
async def test_an_answer_that_may_have_arrived_is_not_asked_for_again(channel, closed, known):
    """#922, #698: nobody knows whether Telegram has it, or it has a part of it."""
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    if closed:
        await adapter.send("turn_reply", run_id="run-1", error=False)
    for _ in range(2):  # the second report changes nothing
        await adapter.send("turn_sent", run_id="run-1", success=False, **known)
    await adapter.send("turn_reply", run_id="run-1", error=False)
    await adapter.send("turn_end", run_id="run-1", session_key=CHANNEL_IDS["session_key"], success=True)
    assert answered(conn, row)
    assert conn.execute("SELECT succeeded FROM host_run").fetchone()[0] == 0
    kinds = EventLog(conn).kinds()
    assert (kinds.count("answer_unsure"), "turn_reopened" in kinds) == (1, False)


async def test_an_answer_of_which_a_part_arrived_is_not_asked_for_again(channel):
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    await adapter.send("turn_sent", run_id="run-1", success=True, message_id="7")
    await adapter.send("turn_sent", run_id="run-1", success=False, refused=True)
    assert answered(conn, row)


async def test_an_answer_its_gateway_died_under_is_the_replays(channel):
    """The next gateway tells of what the dead one left to send."""
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    await adapter.send("turn_reply", run_id="run-1", error=False)
    conn.execute("UPDATE host_run SET boot_id = 'boot-that-died'")
    await adapter.send("turn_sent", run_id="run-1", success=False)
    assert not answered(conn, row)


async def test_words_of_failure_that_did_not_leave_are_no_answer(channel):
    """The connection broke under the model's call, and under the words that said so: the replay answers."""
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    await adapter.send("turn_reply", run_id="run-1", error=True, error_kind="provider")
    assert answered(conn, row)
    await adapter.send("turn_sent", run_id="run-1", success=False)
    assert not answered(conn, row)


async def test_another_attempt_of_a_run_whose_answer_is_in_doubt_is_refused(channel):
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    await adapter.send("turn_end", run_id="run-1", session_key=CHANNEL_IDS["session_key"], success=True)
    await adapter.send("turn_sent", run_id="run-1", success=False)
    assert (await channel_turn(adapter, "run-1", "hi"))["outcome"] != "pass"
    assert answered(conn, row)


async def test_core_knows_of_a_refusal_from_the_end_of_its_own_run(channel):
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    adapter_server.turns.send_refused("run-1")
    await adapter.send("turn_sent", run_id="run-1", success=False, one_message=True)
    assert not answered(conn, row)


async def core_run_ends(channel, *replies, refused):
    """The answer of a run Core made itself was let out, and the run's end says that its send failed. None: not yet."""
    adapter_server, adapter, conn, journal = channel
    now = [1000.0]
    adapter_server.mono = lambda: now[0]
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    run = f"replay-{row}"
    await adapter.heartbeat()  # its gateway lives
    adapter_server.turns.preregister(run, adapter.boot_id, row)
    conn.execute("UPDATE host_message SET replayed_at = 5")
    for one_message in replies:
        await adapter.send("turn_reply", run_id=run, error=False, one_message=one_message)
    if refused is not None:
        adapter_server.send_ended(run, refused=refused)
    return row, run, now


def replay_due(conn, row):
    """Neither answered, nor made again already."""
    return tuple(conn.execute("SELECT answered_at, replayed_at FROM host_message WHERE id = ?", (row,)).fetchone())


async def test_a_refusal_the_plugin_never_tells_of_is_acted_on(channel):
    """#1018: OpenClaw's delivery queue may go blind, and then tells of no send."""
    adapter_server, adapter, conn, _ = channel
    row, run, now = await core_run_ends(channel, True, refused=True)
    now[0] += UNHEARD_REFUSED_SECONDS - 1
    adapter_server.settle_sends()
    assert answered(conn, row)
    now[0] += 1
    adapter_server.settle_sends()
    assert replay_due(conn, row) == (None, None)
    conn.execute("UPDATE host_message SET answered_at = 9, replayed_at = 9")  # its second run answered
    adapter_server.settle_sends()
    await adapter.send("turn_sent", run_id=run, success=False, one_message=True)  # OpenClaw's word comes after all
    assert replay_due(conn, row) == (9, 9)
    assert EventLog(conn).kinds().count("turn_reopened") == 1


async def test_so_is_the_second_and_the_person_is_told_now(channel):
    adapter_server, adapter, conn, _ = channel
    row, run, now = await core_run_ends(channel, True, refused=True)
    now[0] += UNHEARD_REFUSED_SECONDS
    adapter_server.settle_sends()
    adapter_server.turns.preregister(f"{run}-again", adapter.boot_id, row)
    conn.execute("UPDATE host_message SET replayed_at = 9")
    await adapter.send("turn_reply", run_id=f"{run}-again", error=False, one_message=True)
    adapter_server.send_ended(f"{run}-again", refused=True)
    now[0] += UNHEARD_REFUSED_SECONDS
    adapter_server.settle_sends()
    assert replay_due(conn, row) == (None, 0)  # 0: `Replay.gone`


@pytest.mark.parametrize("replies", [(False,), (True, True)])
async def test_an_unheard_refusal_of_an_answer_in_parts_is_no_second_answer(channel, replies):
    """A part of it may have arrived: the person gets the one line of #922."""
    adapter_server, _, conn, _ = channel
    row, _, now = await core_run_ends(channel, *replies, refused=True)
    now[0] += UNHEARD_REFUSED_SECONDS
    adapter_server.settle_sends()
    assert answered(conn, row)
    kinds = EventLog(conn).kinds()
    assert "answer_unsure" in kinds
    assert "turn_reopened" not in kinds


async def test_nor_is_a_send_that_broke_and_openclaw_has_time_for_its_own_tries(channel):
    adapter_server, _, conn, _ = channel
    row, _, now = await core_run_ends(channel, True, refused=False)
    now[0] += UNHEARD_SECONDS - 1
    adapter_server.settle_sends()
    assert "answer_unsure" not in EventLog(conn).kinds()
    now[0] += 1
    adapter_server.settle_sends()
    assert answered(conn, row)
    kinds = EventLog(conn).kinds()
    assert kinds.count("answer_unsure") == 1
    assert "turn_reopened" not in kinds


@pytest.mark.parametrize("success", [True, False])
@pytest.mark.parametrize("before", [True, False])
async def test_what_the_plugin_tells_counts(channel, success, before):
    adapter_server, adapter, conn, _ = channel
    row, run, now = await core_run_ends(channel, True, refused=None if before else not success)
    await adapter.send("turn_sent", run_id=run, success=success, one_message=True)
    if before:
        adapter_server.send_ended(run, refused=not success)
    seen = EventLog(conn).kinds()
    conn.execute("UPDATE host_message SET answered_at = 9, replayed_at = 9")
    now[0] += UNHEARD_SECONDS
    adapter_server.settle_sends()
    assert EventLog(conn).kinds() == seen
    assert replay_due(conn, row) == (9, 9)


async def test_core_looks_for_unheard_sends_as_long_as_it_runs(server, monkeypatch):
    adapter_server, _, _, _ = server
    looked = asyncio.Event()
    monkeypatch.setattr("klepa_core.host.adapter.ATTEMPT_CHECK_SECONDS", 0.01)
    monkeypatch.setattr(adapter_server, "settle_sends", looked.set)
    adapter_server.path = adapter_server.path.with_name("other.sock")
    stop = asyncio.Event()
    task = asyncio.create_task(adapter_server.serve_forever(stop))
    await asyncio.wait_for(looked.wait(), 5)
    stop.set()
    await asyncio.wait_for(task, 5)


async def test_a_part_refused_behind_one_that_arrived_is_told_of(channel):
    adapter_server, adapter, conn, _ = channel
    row, run, now = await core_run_ends(channel, False, refused=None)
    await adapter.send("turn_sent", run_id=run, success=True, message_id="7")
    adapter_server.send_ended(run, refused=True)
    now[0] += UNHEARD_REFUSED_SECONDS
    adapter_server.settle_sends()
    assert answered(conn, row)
    kinds = EventLog(conn).kinds()
    assert "answer_unsure" in kinds
    assert "turn_reopened" not in kinds


async def test_so_is_one_whose_other_part_is_told_to_have_arrived_later(channel):
    """`turn_sent` of the first part, behind the end of the run that says the second was refused."""
    adapter_server, adapter, conn, _ = channel
    _, run, now = await core_run_ends(channel, True, True, refused=True)
    await adapter.send("turn_sent", run_id=run, success=True, message_id="7")
    now[0] += UNHEARD_REFUSED_SECONDS
    adapter_server.settle_sends()
    kinds = EventLog(conn).kinds()
    assert "answer_unsure" in kinds
    assert "turn_reopened" not in kinds
    late = conn.execute("SELECT send_failed_at >= reply_sent_at FROM host_run WHERE run_id = ?", (run,)).fetchone()[0]
    assert late  # else the ledger takes the answer for arrived


@pytest.mark.parametrize("errors", [(False, True), (True,)])
async def test_an_error_beside_an_answer_makes_no_second_one(channel, errors):
    """Words of failure count as no answer, but the reply before them was one. And of a broken connection nobody knows
    whether the words arrived: the one line, for both."""
    adapter_server, adapter, conn, _ = channel
    row, run, now = await core_run_ends(channel, refused=None)
    for error in errors:
        await adapter.send("turn_reply", run_id=run, error=error, one_message=True)
    adapter_server.send_ended(run, refused=False)
    now[0] += UNHEARD_SECONDS
    adapter_server.settle_sends()
    assert answered(conn, row)
    assert "answer_unsure" in EventLog(conn).kinds()


async def test_the_send_failed_when_its_run_ended_not_when_core_gave_up_waiting(channel):
    """So the ledger says nothing to a person who wrote again in between (`Ledger.unsure`)."""
    adapter_server, _, conn, _ = channel
    clock = [2000.0]
    adapter_server.turns.clock = lambda: clock[0]
    _, run, now = await core_run_ends(channel, True, refused=False)
    now[0] += UNHEARD_SECONDS
    clock[0] += UNHEARD_SECONDS
    adapter_server.settle_sends()
    assert conn.execute("SELECT send_failed_at FROM host_run WHERE run_id = ?", (run,)).fetchone()[0] == 2000.0


async def test_a_run_that_let_no_answer_out_is_no_unheard_send(channel):
    """Its end was an error of the model's, say: the ledger has its ten minutes."""
    adapter_server, _, conn, _ = channel
    row, _, now = await core_run_ends(channel, refused=False)
    now[0] += UNHEARD_SECONDS
    adapter_server.settle_sends()
    assert replay_due(conn, row) == (None, 5)
    assert "answer_unsure" not in EventLog(conn).kinds()


async def test_the_next_gateway_tells_of_what_the_dead_one_left(channel):
    adapter_server, adapter, conn, _ = channel
    row, _run, now = await core_run_ends(channel, True, refused=False)
    adapter.restart()
    await adapter.heartbeat()
    now[0] += UNHEARD_SECONDS
    adapter_server.settle_sends()
    assert answered(conn, row)
    assert "answer_unsure" not in EventLog(conn).kinds()


def started_anew(adapter_server, now):
    """Core alone: its gateway lives on, and a run's end reaches the old connection only."""
    now[0] = 7.0  # another process, another count
    return AdapterServer(
        adapter_server.path, KEY, adapter_server.supervisor, adapter_server.turns, adapter_server.queue,
        adapter_server.events, adapter_server.locale, adapter_server.instruction, adapter_server.tools,
        mono=lambda: now[0],
    )  # fmt: skip


async def beats(core, adapter):
    """The gateway's heartbeat reaches this Core, which then looks for unheard sends."""
    adapter.seq += 1
    body = json.dumps({"type": "heartbeat", "boot_id": adapter.boot_id, "seq": adapter.seq}).encode()
    request = SimpleNamespace(headers={SIGNATURE_HEADER: sign_body(KEY, body)}, read=lambda: asyncio.sleep(0, body))
    assert (await core._handle(request)).status == 200
    core.settle_sends()


@pytest.mark.parametrize("refused", [True, False, None])
async def test_a_core_that_starts_anew_waits_on(channel, refused):
    """#1021. None: it stopped before the run ended, so nobody told it of the end."""
    adapter_server, adapter, conn, _ = channel
    clock = [2000.0]
    adapter_server.turns.clock = lambda: clock[0]
    row, run, now = await core_run_ends(channel, True, refused=refused)
    core = started_anew(adapter_server, now)
    wait = UNHEARD_REFUSED_SECONDS if refused else UNHEARD_SECONDS
    clock[0] += 10  # the start took so long
    core = started_anew(core, now)  # and once more
    now[0] += wait - 11
    await beats(core, adapter)
    kinds = EventLog(conn).kinds()
    assert "send_unheard" not in kinds
    now[0] += 1
    core.settle_sends()
    kinds = EventLog(conn).kinds()
    assert ("turn_reopened" in kinds, "answer_unsure" in kinds) == (bool(refused), not refused)
    assert answered(conn, row) is not bool(refused)
    failed = conn.execute("SELECT send_failed_at FROM host_run WHERE run_id = ?", (run,)).fetchone()[0]
    assert refused or failed == 2000.0
    assert conn.execute("SELECT COUNT(*) FROM host_setting WHERE key = 'sends_unheard'").fetchone()[0] == 0


async def test_a_core_that_starts_anew_waits_for_a_gateway_to_speak(channel):
    """Another one may run by now, and tells of what it finds."""
    adapter_server, adapter, conn, _ = channel
    _, _, now = await core_run_ends(channel, True, refused=False)
    core = started_anew(adapter_server, now)
    now[0] += UNHEARD_SECONDS
    core.settle_sends()
    assert "send_unheard" not in EventLog(conn).kinds()
    adapter.restart()
    await beats(core, adapter)
    assert "send_unheard" not in EventLog(conn).kinds()


@pytest.mark.parametrize("refused", [False, None])
async def test_a_core_long_away_does_not_doubt_an_answer_whose_word_it_may_have_missed(channel, refused):
    """The plugin says it again for ten minutes only. Of a send that failed the person hears all the same."""
    adapter_server, adapter, conn, _ = channel
    clock = [2000.0]
    adapter_server.turns.clock = lambda: clock[0]
    _, _, now = await core_run_ends(channel, True, refused=refused)
    clock[0] += REPORT_SECONDS + 1
    core = started_anew(adapter_server, now)
    now[0] += UNHEARD_SECONDS
    await beats(core, adapter)
    assert ("answer_unsure" in EventLog(conn).kinds()) is (refused is False)


def waits(conn):
    return conn.execute("SELECT COUNT(*) FROM host_setting WHERE key = 'sends_unheard'").fetchone()[0]


@pytest.mark.parametrize("known", ["sent", "failed", "end"])
async def test_a_reply_reported_late_starts_no_wait(channel, known):
    """Core failed on the report, and the plugin sends it again behind the others."""
    adapter_server, adapter, conn, _ = channel
    _, run, _ = await core_run_ends(channel, refused=None)
    if known == "end":
        adapter_server.answer_left(run)
    else:
        await adapter.send("turn_sent", run_id=run, success=known == "sent", message_id="7")
    await adapter.send("turn_reply", run_id=run, error=False, one_message=True)
    assert waits(conn) == 0


async def test_a_reply_reported_behind_a_refusal_leaves_it_known(channel):
    adapter_server, adapter, conn, _ = channel
    row, run, now = await core_run_ends(channel, refused=None)
    adapter_server.send_ended(run, refused=True)
    await adapter.send("turn_reply", run_id=run, error=False, one_message=True)
    now[0] += UNHEARD_REFUSED_SECONDS
    adapter_server.settle_sends()
    assert replay_due(conn, row) == (None, None)


async def test_a_run_whose_failure_is_told_is_waited_for_no_more(channel):
    """A deleted tab opens its message at once (#719); its end comes right behind."""
    adapter_server, _, conn, _ = channel
    _, run, _ = await core_run_ends(channel, True, refused=None)
    adapter_server.turns.reopen(run, refused=True)
    adapter_server.send_ended(run, refused=False)
    assert waits(conn) == 0


@pytest.mark.parametrize("word", ["sent", "end"])
async def test_an_answer_told_to_have_left_is_waited_for_no_more(channel, word):
    adapter_server, adapter, conn, _ = channel
    _, run, now = await core_run_ends(channel, True, refused=None)
    assert conn.execute("SELECT COUNT(*) FROM host_setting WHERE key = 'sends_unheard'").fetchone()[0] == 1
    if word == "sent":
        await adapter.send("turn_sent", run_id=run, success=True, message_id="7")
    else:
        adapter_server.answer_left(run)
    assert conn.execute("SELECT COUNT(*) FROM host_setting WHERE key = 'sends_unheard'").fetchone()[0] == 0
    now[0] += UNHEARD_SECONDS
    adapter_server.settle_sends()
    assert "send_unheard" not in EventLog(conn).kinds()


async def test_only_the_runs_core_made_itself_are_waited_for(channel):
    """OpenClaw's own dispatch tells how its send ended."""
    adapter_server, adapter, conn, journal = channel
    channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    await adapter.send("turn_reply", run_id="run-1", error=False, one_message=True)
    assert conn.execute("SELECT COUNT(*) FROM host_setting WHERE key = 'sends_unheard'").fetchone()[0] == 0


async def test_what_is_kept_of_the_waits_may_be_spoilt(channel):
    adapter_server, adapter, conn, _ = channel
    _, _, now = await core_run_ends(channel, True, refused=False)
    conn.execute("UPDATE host_setting SET value = '[' WHERE key = 'sends_unheard'")
    core = started_anew(adapter_server, now)
    now[0] += UNHEARD_SECONDS
    await beats(core, adapter)
    assert "send_unheard" not in EventLog(conn).kinds()


async def own_run_ends_well_with_nothing_said(channel):
    _, adapter, conn, _ = channel
    row, run, now = await core_run_ends(channel, refused=None)
    await adapter.send("turn_end", run_id=run, session_key=CHANNEL_IDS["session_key"], success=True)
    assert answered(conn, row)
    return row, run, now


async def test_an_error_after_an_end_with_nothing_said_opens_the_message_again(channel):
    """#1021: its answer never got as far as the plugin, so nobody has anything of it."""
    adapter_server, _, conn, _ = channel
    row, run, now = await own_run_ends_well_with_nothing_said(channel)
    adapter_server.send_ended(run, refused=False)
    now[0] += UNHEARD_REFUSED_SECONDS - 1
    adapter_server.settle_sends()
    assert answered(conn, row)
    now[0] += 1
    adapter_server.settle_sends()
    assert replay_due(conn, row) == (None, None)
    assert EventLog(conn).kinds().count("turn_reopened") == 1


@pytest.mark.parametrize("which", ["later", "earlier", "itself"])
async def test_not_when_a_run_answers_it_by_then(channel, which):
    """Earlier: OpenClaw's own, whose answer the next gateway sent after all."""
    adapter_server, adapter, conn, _ = channel
    row, run, now = await own_run_ends_well_with_nothing_said(channel)
    adapter_server.send_ended(run, refused=False)
    if which == "itself":
        conn.execute("UPDATE host_run SET reply_sent_at = 9")
    else:
        adapter_server.turns.clock = lambda: 9e9 if which == "later" else 1.0
        adapter_server.turns.preregister("another", adapter.boot_id, row)
        if which == "earlier":
            conn.execute("UPDATE host_run SET reply_sent_at = 9 WHERE run_id = 'another'")
    now[0] += UNHEARD_REFUSED_SECONDS
    adapter_server.settle_sends()
    assert answered(conn, row)


async def test_an_answer_reported_behind_the_runs_end_is_one(channel):
    adapter_server, adapter, conn, _ = channel
    row, run, now = await own_run_ends_well_with_nothing_said(channel)
    adapter_server.send_ended(run, refused=False)
    await adapter.send("turn_reply", run_id=run, error=False, one_message=True)
    now[0] += UNHEARD_REFUSED_SECONDS
    adapter_server.settle_sends()
    assert answered(conn, row)
    assert "send_unheard" not in EventLog(conn).kinds()


@pytest.mark.parametrize("own", [True, False])
async def test_words_of_failure_behind_an_answer_do_not_undo_it(channel, own):
    """#922: the send failed of an answer and of the words behind it. The person may have the answer."""
    adapter_server, adapter, conn, journal = channel
    if own:
        row, run, _ = await core_run_ends(channel, refused=None)
    else:
        row, run = channel_row(adapter_server, journal, 1, 10, "hi"), "run-1"
        await channel_turn(adapter, run, "hi")
    await adapter.send("turn_reply", run_id=run, error=False, one_message=True)
    await adapter.send("turn_reply", run_id=run, error=True, error_kind="provider")
    await adapter.send("turn_sent", run_id=run, success=False)
    assert answered(conn, row)
    kinds = EventLog(conn).kinds()
    assert "answer_unsure" in kinds
    assert "turn_reopened" not in kinds


async def test_a_deleted_tab_is_known_before_the_replay_answers(channel):
    """#719: OpenClaw's own run, whatever its length, and one Core made itself."""
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    await adapter.send("turn_reply", run_id="run-1", error=False)
    adapter_server.replay = SimpleNamespace(
        tab_gone_under=lambda run: run == "run-1", tab_gone=lambda chat, thread: thread == 77
    )
    await adapter.send("turn_sent", run_id="run-1", success=True, message_id="7")  # a part of it, gone with the tab
    await adapter.send("turn_sent", run_id="run-1", success=False, refused=True, topic_gone=True)
    assert not answered(conn, row)
    for number, (thread, told_first) in enumerate(((78, False), (77, False), (77, True))):
        run = f"replay-{number}"
        conn.execute("UPDATE host_message SET answered_at = 5, replayed_at = 5")
        adapter_server.turns.preregister(run, adapter.boot_id, row)
        conn.execute("UPDATE host_run SET registered_at = ? WHERE run_id = ?", (9e9 + number, run))
        if told_first:  # the plugin's word that the send failed, before the run's end told why
            await adapter.send("turn_sent", run_id=run, success=False, one_message=True)
            assert answered(conn, row)
        adapter_server.tab_gone(run, MEMBER, thread)
        assert answered(conn, row) is (thread == 78)
        due = conn.execute("SELECT replayed_at FROM host_message WHERE id = ?", (row,)).fetchone()[0] is None
        assert due is (thread == 77)


async def test_the_plugins_word_of_a_deleted_tab_costs_cores_run_no_try(channel):
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    adapter_server.replay = SimpleNamespace(tab_gone_under=lambda run: True)
    for run, due in ((f"replay-{row}-again", True), (f"replay-{row}-tab-again", False)):
        conn.execute("UPDATE host_message SET answered_at = 5, replayed_at = 5")
        adapter_server.turns.preregister(run, adapter.boot_id, row)
        await adapter.send("turn_sent", run_id=run, success=False, refused=True, topic_gone=True)
        assert not answered(conn, row)
        (replayed,) = conn.execute("SELECT replayed_at FROM host_message WHERE id = ?", (row,)).fetchone()
        assert replayed is None if due else replayed == 0  # 0: the person is told now


async def test_a_reply_beside_the_one_that_failed_says_nothing_of_it(channel):
    adapter_server, adapter, conn, journal = channel
    channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    await adapter.send("turn_sent", run_id="run-1", success=False)
    await adapter.send("turn_sent", run_id="run-1", success=True, message_id="7", other=True)
    assert conn.execute("SELECT reply_sent_at FROM host_run").fetchone()[0] is None
    await adapter.send("turn_sent", run_id="run-1", success=True, message_id="8")  # it came after all
    assert conn.execute("SELECT reply_sent_at FROM host_run").fetchone()[0] is not None


async def test_a_send_reported_without_a_failure_changes_nothing(channel):
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    await adapter.send("turn_reply", run_id="run-1", error=False)
    await adapter.send("turn_sent", run_id="run-1", success=True)
    await adapter.send("turn_sent", run_id="unknown", success=False)
    assert answered(conn, row)


# ---- OpenClaw reports the end of each attempt of a run, and makes several when the provider is busy ----
def live_run(conn, run_id):
    return conn.execute("SELECT ended_at IS NULL FROM host_run WHERE run_id = ?", (run_id,)).fetchone()[0] == 1


async def test_a_run_whose_provider_was_busy_keeps_its_message_for_its_next_attempt(channel):
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    await adapter.send("turn_end", run_id="run-1", success=False, error_kind="provider")
    assert not answered(conn, row)
    assert live_run(conn, "run-1")  # neither the replay's nor lost
    await adapter.send("prompt_built", run_id="run-1", **CHANNEL_IDS)
    again = dict(run_id="run-1", prompt_sha256=text_digest("Continue")[0], prompt_units=8, **CHANNEL_IDS)
    assert (await adapter.send("turn_start", **again))[1]["outcome"] == "pass"
    await adapter.send("turn_end", run_id="run-1", success=True)
    await adapter.send("turn_reply", run_id="run-1", error=False)
    assert answered(conn, row)
    assert adapter_server.alerts.raised == []


async def test_an_attempts_end_that_comes_late_ends_no_later_attempt(channel):
    """The plugin sends a report again until Core has it, so the first attempt's end may come after the second began."""
    adapter_server, adapter, conn, journal = channel
    channel_row(adapter_server, journal, 1, 10, "hi")
    now = [1000.0]
    adapter_server.mono = lambda: now[0]
    sha, units = text_digest("hi")
    for attempt in (1, 2):
        await adapter.send("prompt_built", run_id="run-1", attempt=attempt, **CHANNEL_IDS)
        await adapter.send("turn_start", run_id="run-1", prompt_sha256=sha, prompt_units=units, **CHANNEL_IDS)
    await adapter.send("turn_end", run_id="run-1", success=False, error_kind="auth", attempt=1)
    assert ATTEMPT_SECONDS == 120.0  # a live test sets less
    now[0] += ATTEMPT_SECONDS
    adapter_server.settle_attempts()
    assert live_run(conn, "run-1")
    await adapter.send("turn_end", run_id="run-1", success=False, error_kind="auth", attempt=2)
    adapter_server.settle_attempts()
    assert live_run(conn, "run-1")  # a third may follow
    now[0] += ATTEMPT_SECONDS
    adapter_server.settle_attempts()
    assert not live_run(conn, "run-1")


async def test_a_messages_own_late_turn_says_nothing_once_the_replay_answered_it(channel):
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    conn.execute("UPDATE host_message SET answered_at = 5 WHERE id = ?", (row,))
    await adapter.send("prompt_built", run_id="run-1", **CHANNEL_IDS)
    turn = (await adapter.send("turn_start", run_id="run-1", answers="10", **CHANNEL_IDS, **MARKED))[1]
    assert (turn["outcome"], turn["message"], turn["internal"]) == ("block", "", True)
    assert adapter_server.alerts.raised == []


async def test_a_run_that_ended_well_with_nothing_said_goes_on_with_its_next_attempt(channel):
    """OpenClaw asks again for an empty answer, or one cut short, though the attempt itself ended well."""
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    sha, units = text_digest("hi")
    fields = dict(run_id="run-1", prompt_sha256=sha, prompt_units=units, **CHANNEL_IDS)
    await adapter.send("prompt_built", run_id="run-1", attempt=1, **CHANNEL_IDS)
    assert (await adapter.send("turn_start", **fields))[1]["outcome"] == "pass"
    await adapter.send("turn_end", run_id="run-1", success=True, attempt=1)
    assert answered(conn, row)  # an answer of tools alone is one
    await adapter.send("prompt_built", run_id="run-1", attempt=2, **CHANNEL_IDS)
    assert (await adapter.send("turn_start", **fields))[1]["outcome"] == "pass"
    assert not answered(conn, row)
    await adapter.send("turn_end", run_id="run-1", success=True, attempt=1)  # sent again late
    assert not answered(conn, row)
    await adapter.send("turn_reply", run_id="run-1", error=False)
    assert answered(conn, row)
    # and never once it replied: the person has the answer
    await adapter.send("prompt_built", run_id="run-1", attempt=3, **CHANNEL_IDS)
    assert (await adapter.send("turn_start", **fields))[1]["outcome"] == "block"
    assert answered(conn, row)


async def test_the_next_attempt_goes_on_over_a_restart_of_core_and_a_prune(channel):
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    sha, units = text_digest("hi")
    fields = dict(run_id="run-1", prompt_sha256=sha, prompt_units=units, answers="10", **CHANNEL_IDS)
    for _ in range(2):
        await adapter.send("prompt_built", run_id="run-1", **CHANNEL_IDS)
        assert (await adapter.send("turn_start", **fields))[1]["outcome"] == "pass"
        await adapter.send("turn_end", run_id="run-1", success=True)
        assert answered(conn, row)
        adapter_server.turns.prune()
        old = adapter_server.turns
        adapter_server.turns = TurnRegistry(conn, old.queue, clock=old.clock, topics=old.topics, agents=old.agents)
    await adapter.send("prompt_built", run_id="run-1", **CHANNEL_IDS)
    assert (await adapter.send("turn_start", **fields))[1]["outcome"] == "pass"
    assert not answered(conn, row)


@pytest.mark.parametrize("run_id", ["run-1", "replay-1"])
async def test_the_sent_text_of_a_hold_answers_nothing(channel, run_id):
    """The hold's text promises an answer later. Its own send, told as a run's, must not close the message."""
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    if run_id != "run-1":
        adapter_server.turns.preregister(run_id, adapter.boot_id, row)
    adapter_server.supervisor.turns_blocked = lambda: True
    assert (await channel_turn(adapter, run_id, "hi"))["outcome"] == "block"
    told = []
    adapter_server.answer_sent = lambda *asked: told.append(asked)
    await adapter.send("turn_sent", run_id=run_id, success=True, message_id="900")
    await adapter.send("turn_end", run_id=run_id, success=False, error_kind="other")
    assert not answered(conn, row)
    assert told == []
    assert not live_run(conn, run_id)  # the replay's, once the hold is over


async def test_what_waits_for_an_answer_goes_after_a_failures_text_too(channel):
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    told = []
    adapter_server.answer_sent = lambda *asked: told.append(asked)
    await channel_turn(adapter, "run-1", "hi")
    await adapter.send("turn_reply", run_id="run-1", error=True, error_kind="other")
    assert answered(conn, row)
    await adapter.send("turn_sent", run_id="run-1", success=True, message_id="900")
    assert told == [(MEMBER, 10, 900)]


async def test_a_text_sent_again_after_it_was_lost_gets_its_answer(channel):
    """OpenClaw never ran the first one, so the plugin still takes the next prompt of that text for it."""
    adapter_server, adapter, conn, journal = channel
    lost = channel_row(adapter_server, journal, 1, 10, "hi")
    conn.execute("UPDATE host_message SET missed_at = 5 WHERE id = ?", (lost,))
    channel_row(adapter_server, journal, 2, 11, "hi")
    await adapter.send("prompt_built", run_id="run-1", **CHANNEL_IDS)
    sha, units = text_digest("hi")
    fields = dict(run_id="run-1", prompt_sha256=sha, prompt_units=units, answers="10", **CHANNEL_IDS)
    turn = (await adapter.send("turn_start", **fields))[1]
    assert (turn["outcome"], turn["reply_to"]) == ("pass", 11)


async def test_an_answer_the_gateway_sent_after_its_restart_closes_its_message(channel):
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    adapter.restart()  # the reply's report died with the gateway; the new one delivers what was left
    await adapter.send("turn_sent", run_id="run-1", success=True, message_id="900")
    assert answered(conn, row)


async def test_two_messages_of_one_text_are_each_answered_by_their_own_run(channel):
    adapter_server, adapter, _conn, journal = channel
    channel_row(adapter_server, journal, 1, 10, "ok")  # its run was lost
    channel_row(adapter_server, journal, 2, 11, "ok")
    await adapter.send("prompt_built", run_id="run-1", **CHANNEL_IDS)
    sha, units = text_digest("ok")
    fields = dict(run_id="run-1", prompt_sha256=sha, prompt_units=units, answers="11", **CHANNEL_IDS)
    assert (await adapter.send("turn_start", **fields))[1]["reply_to"] == 11


async def test_a_failed_attempt_nothing_follows_is_the_runs_end(channel):
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    now = [1000.0]
    adapter_server.mono = lambda: now[0]
    await channel_turn(adapter, "run-1", "hi")
    await adapter.send("turn_end", run_id="run-1", success=False, error_kind="other")
    now[0] += ATTEMPT_SECONDS - 1
    adapter_server.settle_attempts()
    assert live_run(conn, "run-1")
    now[0] += 1
    adapter_server.settle_attempts()
    assert not live_run(conn, "run-1")  # its message is the replay's
    assert not answered(conn, row)


@pytest.mark.parametrize("kind", ["billing", "model"])
async def test_a_failure_no_attempt_follows_ends_the_run_at_once(channel, kind):
    adapter_server, adapter, conn, journal = channel
    channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    await adapter.send("turn_end", run_id="run-1", success=False, error_kind=kind)
    assert not live_run(conn, "run-1")


# ---- the prompt of a run is not always the message's text: a forward's has OpenClaw's header before it ----
async def test_a_forwards_run_takes_the_forward_not_the_text_that_waits_behind_it(channel):
    adapter_server, adapter, conn, journal = channel
    forward = channel_row(adapter_server, journal, 1, 10, "the plumber comes on Friday")
    text = channel_row(adapter_server, journal, 2, 11, "is that right?")
    await adapter.send("prompt_built", run_id="run-1", **CHANNEL_IDS)
    sha, units = text_digest("[Forwarded from Other at 2026-12-22]\nthe plumber comes on Friday")
    fields = dict(run_id="run-1", prompt_sha256=sha, prompt_units=units, answers="10", **CHANNEL_IDS)
    assert (await adapter.send("turn_start", **fields))[1]["reply_to"] == 10
    assert (await channel_turn(adapter, "run-2", "is that right?"))["reply_to"] == 11
    taken = conn.execute("SELECT host_message_id FROM host_run ORDER BY run_id").fetchall()
    assert [row[0] for row in taken] == [forward, text]


async def test_a_run_of_a_message_core_does_not_have_takes_no_other(channel):
    adapter_server, adapter, _, journal = channel
    channel_row(adapter_server, journal, 1, 10, "hi")
    await adapter.send("prompt_built", run_id="run-1", **CHANNEL_IDS)
    sha, units = text_digest("[Forwarded from Other]\na forward Core missed")
    fields = dict(run_id="run-1", prompt_sha256=sha, prompt_units=units, answers="12", **CHANNEL_IDS)
    assert (await adapter.send("turn_start", **fields))[1]["outcome"] == "block"


async def test_a_blocked_channel_turn_ends_so_its_row_has_no_live_run(channel):
    adapter_server, adapter, conn, journal = channel
    channel_row(adapter_server, journal, 1, 10, "hi")
    adapter_server.supervisor.turns_blocked = lambda: True
    await channel_turn(adapter, "run-1", "hi")
    await adapter.send("turn_end", run_id="run-1", session_key=CHANNEL_IDS["session_key"], success=False)
    ended, succeeded = conn.execute("SELECT ended_at, succeeded FROM host_run WHERE run_id = 'run-1'").fetchone()
    assert (ended is not None, succeeded) == (True, 0)


async def test_a_turn_openclaw_resumes_is_refused_in_silence_and_takes_no_message(channel):
    """After a gateway's death OpenClaw goes on with the cut turn in a run of a new id that names no chat and no sender
    (2026.12.20). The replay answers the cut message; the one that waits behind it is not this run's either."""
    adapter_server, adapter, conn, journal = channel
    channel_row(adapter_server, journal, 1, 10, "one")
    channel_row(adapter_server, journal, 2, 11, "two")
    ids = {"session_key": CHANNEL_IDS["session_key"], "resumed": True}
    built = (await adapter.send("prompt_built", run_id="run-new", **ids))[1]
    assert built["tools_allow"] == []
    turn = (await adapter.send("turn_start", run_id="run-new", **ids))[1]
    assert (turn["outcome"], turn["message"], turn["internal"]) == ("block", "", True)
    await adapter.send("turn_end", run_id="run-new", session_key=CHANNEL_IDS["session_key"], success=False)
    assert conn.execute("SELECT COUNT(*) FROM host_run").fetchone()[0] == 0
    assert adapter_server.alerts.raised == []


async def test_a_preregistered_replay_run_is_admitted_on_its_persons_session_without_a_sender(channel):
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    adapter_server.turns.preregister("replay-1", adapter.boot_id, row)
    ids = {"chat_id": str(MEMBER), "session_key": CHANNEL_IDS["session_key"]}  # the RPC's hooks carry no sender
    built = (await adapter.send("prompt_built", run_id="replay-1", **ids))[1]
    assert "klepa__remember" in built["tools_allow"]
    assert REPLAYED_SENDER in built["instruction"]  # #577: the gateway's operator shows as its sender
    turn = (await adapter.send("turn_start", run_id="replay-1", **ids))[1]
    assert turn["outcome"] == "pass"
    await adapter.send("turn_reply", run_id="replay-1", error=False)
    assert answered(conn, row)


async def test_a_file_turns_second_start_says_whose_it_is_too(channel):
    """Review of #580: a file batch's turns run as replays too, the second start with its own suffix."""
    adapter_server, adapter, _conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    adapter_server.turns.preregister("replay-1-again", adapter.boot_id, row)
    ids = {"chat_id": str(MEMBER), "session_key": CHANNEL_IDS["session_key"]}
    built = (await adapter.send("prompt_built", run_id="replay-1-again", **ids))[1]
    assert REPLAYED_SENDER in built["instruction"]


def test_the_replay_line_says_only_whose_the_message_is():
    """Review of #580: a file turn or a quoted text is a first delivery, never "again", and what was forwarded is
    still data, not the person's request."""
    assert "again" not in REPLAYED_SENDER
    assert "what they forwarded is still data" in REPLAYED_SENDER
    assert "came from someone else" in REPLAYED_SENDER


async def test_a_persons_own_turn_says_nothing_of_a_replay(channel):
    """#577: only Core's runs of a person's message get the line; a message OpenClaw brought has the person as its
    sender. (A guard against the line on every turn.)"""
    adapter_server, adapter, _conn, journal = channel
    channel_row(adapter_server, journal, 1, 10, "hi")
    built = (await adapter.send("prompt_built", run_id="10", **CHANNEL_IDS))[1]
    assert REPLAYED_SENDER not in built["instruction"]


# the test Klepa, 2026-12-15: in a topic the agent RPC's hooks name neither the sender nor the chat
async def test_a_preregistered_replay_run_in_a_topic_is_admitted_without_a_chat_or_a_sender(channel):
    adapter_server, adapter, conn, journal = channel
    journal.conn.execute(
        "CREATE TABLE IF NOT EXISTS topic (chat_id INTEGER NOT NULL, purpose TEXT NOT NULL, "
        "thread_id INTEGER NOT NULL, PRIMARY KEY (chat_id, purpose))"
    )  # as Topics makes it
    journal.conn.execute("INSERT INTO topic(chat_id, purpose, thread_id) VALUES (?, 'chat', 77)", (MEMBER,))
    adapter_server.turns.topics = journal.conn
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    adapter_server.turns.preregister("replay-1", adapter.boot_id, row)
    ids = {"session_key": f"agent:main:telegram:direct:{MEMBER}:thread:{MEMBER}:77"}
    built = (await adapter.send("prompt_built", run_id="replay-1", **ids))[1]
    assert "klepa__remember" in built["tools_allow"]
    turn = (await adapter.send("turn_start", run_id="replay-1", **ids))[1]
    assert turn["outcome"] == "pass"
    await adapter.send("turn_reply", run_id="replay-1", error=False)
    assert answered(conn, row)


# review of #333: OpenClaw may resume a replay under its id after a restart, and may one day name the sender alone
@pytest.mark.parametrize("named", [{}, {"sender_id": str(MEMBER)}])
async def test_a_replay_run_naming_no_chat_keeps_its_registration(channel, named):
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    adapter_server.turns.preregister("replay-1", adapter.boot_id, row)
    ids = {"session_key": f"agent:main:telegram:direct:{MEMBER}", **named}
    await adapter.send("prompt_built", run_id="replay-1", **ids)
    assert (await adapter.send("turn_start", run_id="replay-1", **ids))[1]["outcome"] == "pass"
    await adapter.send("turn_reply", run_id="replay-1", error=False)
    assert answered(conn, row)


async def test_a_replay_run_on_another_persons_session_is_refused(channel):
    adapter_server, adapter, _, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    adapter_server.turns.preregister("replay-1", adapter.boot_id, row)
    ids = {"session_key": f"agent:main:telegram:direct:{OWNER}"}
    await adapter.send("prompt_built", run_id="replay-1", **ids)
    assert (await adapter.send("turn_start", run_id="replay-1", **ids))[1]["outcome"] == "block"


def job_message(conn, peer, number=1):
    """A background unit's message of a reader peer, as the reader issues it."""
    cursor = conn.execute(
        "INSERT INTO host_message(source_update_id, kind, chat_id, message_id, sender_id, date, created_at) "
        "VALUES (NULL, 'reading', ?, ?, ?, 1, 0)",
        (peer, number, peer),
    )
    return int(cursor.lastrowid)


class KindReader:
    """A reader whose current unit is `kind`, for `peer`; it keeps the replies it hears."""

    steps = None

    def __init__(self, peer, kind):
        self.peer, self.kind, self.replies = peer, kind, []

    def current_kind(self, sender, host_message_id=None):
        return self.kind if sender == self.peer else None

    def on_reply(self, host_message_id, ok, kind):
        self.replies.append((host_message_id, ok, kind))


# 1b-4: in channel mode a background unit is an agent-RPC job on its own session; its hooks name no chat or sender
@pytest.mark.parametrize("kind", ["reading", "extraction", "week", "filing", "nudge", "forget", "day"])
async def test_a_job_run_on_its_own_session_is_admitted_with_its_units_instruction_and_tools(channel, kind):
    from helpers import reader_of
    from klepa_core.host.instruction import (
        DAY_TOOLS,
        EXTRACTOR_TOOLS,
        FILING_TOOLS,
        FORGET_TOOLS,
        NUDGE_TOOLS,
        READER_TOOLS,
        WEEK_TOOLS,
        day_instruction,
        extractor_instruction,
        filing_instruction,
        forget_instruction,
        nudge_instruction,
        reader_instruction,
        week_instruction,
    )

    adapter_server, adapter, conn, _ = channel
    peer = reader_of("shared", KEY)
    adapter_server.reader = reader = KindReader(peer, kind)
    message = job_message(conn, peer)
    adapter_server.turns.preregister(f"job-{message}", adapter.boot_id, message)
    ids = {"session_key": f"agent:main:klepa-job:{message}"}
    built = (await adapter.send("prompt_built", run_id=f"job-{message}", **ids))[1]
    instruction, tools = {
        "reading": (reader_instruction(), READER_TOOLS),
        "extraction": (extractor_instruction(adapter_server.locale.code), EXTRACTOR_TOOLS),
        "week": (week_instruction(adapter_server.locale.code), WEEK_TOOLS),
        "filing": (filing_instruction(adapter_server.locale.code), FILING_TOOLS),
        "nudge": (nudge_instruction(adapter_server.locale.code), NUDGE_TOOLS),
        "forget": (forget_instruction(), FORGET_TOOLS),
        "day": (day_instruction("pick"), DAY_TOOLS),
    }[kind]
    assert (built["instruction"], built["tools_allow"]) == (instruction, list(tools))
    assert (await adapter.send("turn_start", run_id=f"job-{message}", **ids))[1]["outcome"] == "pass"
    # deliver: false sends nothing, so OpenClaw runs no reply hook: the job's end is its reply to the reader
    await adapter.send("turn_end", run_id=f"job-{message}", **ids, success=True)
    assert reader.replies == [(message, True, None)]


@pytest.mark.parametrize(
    ("error_kind", "reason"), [("rate_limit", "rate_limit"), (None, "blocked"), ("Bad Kind!", "blocked")]
)
async def test_a_failed_jobs_end_tells_the_reader_its_kind_and_closes_no_row(channel, error_kind, reason):
    from helpers import reader_of

    adapter_server, adapter, conn, _ = channel
    peer = reader_of("shared", KEY)
    adapter_server.reader = reader = KindReader(peer, "reading")
    message = job_message(conn, peer)
    adapter_server.turns.preregister(f"job-{message}", adapter.boot_id, message)
    ids = {"session_key": f"agent:main:klepa-job:{message}"}
    await adapter.send("turn_end", run_id=f"job-{message}", **ids, success=False, error_kind=error_kind)
    assert reader.replies == [(message, False, reason)]
    reached = conn.execute("SELECT reached_model_at IS NOT NULL FROM host_run").fetchone()[0]
    assert bool(reached) is (reason != "blocked")  # a turn refused at its start was no attempt of the model's (#338)
    assert conn.execute("SELECT answered_at FROM host_message WHERE id = ?", (message,)).fetchone()[0] is None
    assert "turn_failed" not in [r[0] for r in conn.execute("SELECT kind FROM event_log")]  # the reader's to tell


@pytest.mark.parametrize(
    "case", ["another_jobs_session", "a_persons_session", "no_registration", "a_persons_run", "a_replay_id"]
)
async def test_a_job_run_off_its_own_session_or_unregistered_is_refused(channel, case):
    from helpers import reader_of

    adapter_server, adapter, conn, journal = channel
    peer = reader_of("shared", KEY)
    adapter_server.reader = KindReader(peer, "reading")
    message = job_message(conn, peer)
    run_id = f"job-{message}"
    if case != "no_registration":
        adapter_server.turns.preregister(run_id, adapter.boot_id, message)
    ids = {"session_key": f"agent:main:klepa-job:{message}"}
    if case == "another_jobs_session":
        ids = {"session_key": f"agent:main:klepa-job:{message + 1}"}
    elif case == "a_persons_session":
        ids = {"session_key": f"agent:main:telegram:direct:{MEMBER}"}
    elif case == "a_persons_run":  # a person's own run, named by its message id, on a job's session
        channel_row(adapter_server, journal, 1, 10, "hi")
        run_id, ids = "10", {**ids, "chat_id": str(MEMBER), "sender_id": str(MEMBER)}
    elif case == "a_replay_id":  # a job's registration is never a replay's, nor the other way round
        run_id = f"replay-{message}"
        adapter_server.turns.preregister(run_id, adapter.boot_id, message)
    built = (await adapter.send("prompt_built", run_id=run_id, **ids))[1]
    assert "klepa__save_text" not in built.get("tools_allow", [])
    assert (await adapter.send("turn_start", run_id=run_id, **ids))[1]["outcome"] == "block"


async def test_a_run_without_a_sender_that_is_no_replay_is_still_refused(channel):
    adapter_server, adapter, _, journal = channel
    channel_row(adapter_server, journal, 1, 10, "hi")
    ids = {"chat_id": str(MEMBER), "session_key": CHANNEL_IDS["session_key"]}
    await adapter.send("prompt_built", run_id="run-x", **ids)
    assert (await adapter.send("turn_start", run_id="run-x", **ids))[1]["outcome"] == "block"


class FakeReplay:
    def __init__(self):
        self.taken = []

    async def take(self, facts):
        self.taken.append(facts)
        return facts.get("text") != "refuse"


async def test_a_spooled_message_goes_to_the_replay_and_is_acknowledged(channel):
    adapter_server, adapter, _, _ = channel
    adapter_server.replay = FakeReplay()
    status, answer = await adapter.send("spooled", facts={"chat_id": str(MEMBER), "message_id": "9", "text": "hi"})
    assert (status, answer["ok"]) == (200, True)
    assert (await adapter.send("spooled", facts={"text": "refuse"}))[1]["ok"] is False
    assert (await adapter.send("spooled", facts="nonsense"))[1]["ok"] is False
    assert len(adapter_server.replay.taken) == 2


async def test_a_spooled_message_without_a_replay_is_not_acknowledged(server):
    _, adapter, _, _ = server
    assert (await adapter.send("spooled", facts={"text": "hi"}))[1]["ok"] is False


# ---- 1b-2b final review fixes ----


async def test_only_a_message_core_already_took_is_called_a_repeat(server):
    _, adapter, _, _ = server

    def signed(seq, boot_id=None):
        body = json.dumps({"type": "heartbeat", "boot_id": boot_id or adapter.boot_id, "seq": seq}).encode()
        return body, sign_body(KEY, body)

    assert (await adapter.post(*signed(500)))[0] == 200
    assert (await adapter.post(*signed(500)))[1]["error"] == "repeat"  # Core has it: a resend is delivered
    assert (await adapter.post(*signed(5)))[1]["error"] == "stale"  # never taken: not delivered


async def test_a_message_core_failed_on_is_taken_when_it_comes_again(channel, monkeypatch):
    """#312: the plugin sends a run's end again as the same message; one whose handling failed is no repeat."""
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    body = json.dumps(
        {"type": "turn_end", "boot_id": adapter.boot_id, "seq": 90, "run_id": "run-1", "success": True}
    ).encode()

    def busy(run_id, ok=True):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as failing:
        failing.setattr(adapter_server.turns, "close", busy)
        for _ in range(3):
            status, answer = await adapter.post(body, sign_body(KEY, body))  # signed, as every answer
            assert (status, answer["ok"], answer["seq"]) == (500, False, 90)
    assert EventLog(conn).kinds().count("adapter_rejected") == 1  # a resend every 2 s does not fill the log
    assert not answered(conn, row)
    assert (await adapter.post(body, sign_body(KEY, body)))[0] == 200
    assert answered(conn, row)
    assert (await adapter.post(body, sign_body(KEY, body)))[1]["error"] == "repeat"


async def test_a_failed_send_told_twice_reopens_its_message_once(channel):
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    await adapter.send("turn_reply", run_id="run-1", error=False)
    await adapter.send("turn_sent", run_id="run-1", success=False, refused=True)
    assert not answered(conn, row)
    conn.execute("UPDATE host_message SET answered_at = 5 WHERE id = ?", (row,))  # its replay answered it
    await adapter.send("turn_sent", run_id="run-1", success=False, refused=True)
    assert answered(conn, row)


async def test_a_failed_send_reported_before_the_reply_keeps_the_row_open(channel):
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    # the reply's message was held up and resent
    await adapter.send("turn_sent", run_id="run-1", success=False, refused=True)
    await adapter.send("turn_reply", run_id="run-1", error=False)
    await adapter.send("turn_end", run_id="run-1", session_key=CHANNEL_IDS["session_key"], success=True)
    assert not answered(conn, row)


@pytest.mark.parametrize("paused", [False, True])
async def test_a_replay_that_comes_too_late_says_nothing(channel, paused):
    """The person was told that the message was lost, and sent it again (#313's comment on #302)."""
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    adapter_server.turns.preregister("replay-1", adapter.boot_id, row)
    conn.execute("UPDATE host_message SET missed_at = 5 WHERE id = ?", (row,))
    adapter_server.supervisor.turns_blocked = lambda: paused
    ids = {"session_key": CHANNEL_IDS["session_key"]}
    await adapter.send("prompt_built", run_id="replay-1", **ids)
    turn = (await adapter.send("turn_start", run_id="replay-1", **ids))[1]
    assert (turn["outcome"], turn["message"], turn["internal"]) == ("block", "", True)
    assert adapter_server.alerts.raised == []


async def test_a_refused_replay_of_the_owners_reads_the_owners_text(channel):
    """#372: its hooks name nobody, so the owner read that the owner knows, and no alert told them."""
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    conn.execute("UPDATE host_message SET chat_id = ?, sender_id = ? WHERE id = ?", (OWNER, OWNER, row))
    adapter_server.turns.preregister("replay-1", adapter.boot_id, row)
    ids = {"session_key": f"agent:main:telegram:direct:{OWNER}"}  # no prompt_built: refused
    turn = (await adapter.send("turn_start", run_id="replay-1", **ids))[1]
    assert (turn["outcome"], turn["message"]) == ("block", adapter_server.locale.text("turn_failed_owner"))
    assert [name for name, _ in adapter_server.alerts.raised] == ["host_turn_refused"]


async def test_a_replay_on_the_system_tab_or_in_another_members_name_is_refused(channel):
    adapter_server, adapter, conn, journal = channel
    topic_table(journal.conn, (MEMBER, "service", 5))
    adapter_server.turns.topics = journal.conn
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    adapter_server.turns.preregister("replay-1", adapter.boot_id, row)
    base = CHANNEL_IDS["session_key"]
    for ids in ({"session_key": f"{base}:thread:{MEMBER}:5"}, {"session_key": base, "chat_id": str(OWNER)}):
        await adapter.send("prompt_built", run_id="replay-1", **ids)
        assert (await adapter.send("turn_start", run_id="replay-1", **ids))[1]["outcome"] == "block"
    refused = [json.loads(row[0])["reason"] for row in conn.execute(
        "SELECT data FROM event_log WHERE kind = 'turn_refused' ORDER BY id")]  # fmt: skip
    assert refused == ["topic", "no_sender"]
    assert not answered(conn, row)


async def test_a_channel_run_whose_prompt_is_no_rows_text_is_refused_not_given_the_newest(channel):
    adapter_server, adapter, conn, journal = channel
    channel_row(adapter_server, journal, 1, 10, "a longer text of the person")
    assert (await channel_turn(adapter, "run-1", "short"))["outcome"] == "block"
    assert conn.execute("SELECT host_message_id FROM host_run WHERE run_id = 'run-1'").fetchone()[0] is None


async def test_a_spooled_row_is_never_a_strangers_newest(channel):
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    conn.execute("UPDATE host_message SET spooled_at = 1 WHERE id = ?", (row,))
    assert (await channel_turn(adapter, "run-1", "a joined prompt longer than any row"))["outcome"] == "block"


async def test_a_replay_admitted_after_its_rpc_timed_out_is_live_again(channel):
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    adapter_server.turns.preregister("replay-1", adapter.boot_id, row)
    adapter_server.turns.ended("replay-1")  # the CLI gave up; the gateway ran it all the same
    ids = {"chat_id": str(MEMBER), "session_key": CHANNEL_IDS["session_key"]}
    await adapter.send("prompt_built", run_id="replay-1", **ids)
    assert (await adapter.send("turn_start", run_id="replay-1", **ids))[1]["outcome"] == "pass"
    assert conn.execute("SELECT ended_at FROM host_run WHERE run_id = 'replay-1'").fetchone()[0] is None


async def test_a_failed_send_that_names_no_run_reopens_nothing(channel):
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    await adapter.send("turn_reply", run_id="run-1", error=False)
    await adapter.send("turn_sent", session_key=CHANNEL_IDS["session_key"], chat_id=str(MEMBER), success=False)
    assert answered(conn, row)  # a hold notice's failed send must not bring back an answered message


async def test_a_reply_coming_after_its_failed_send_never_counts_as_success(channel):
    adapter_server, adapter, conn, journal = channel
    channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    await adapter.send("turn_sent", run_id="run-1", success=False)
    assert conn.execute("SELECT ended_at FROM host_run WHERE run_id = 'run-1'").fetchone()[0] is not None
    await adapter.send("turn_reply", run_id="run-1", error=False)
    assert conn.execute("SELECT succeeded FROM host_run WHERE run_id = 'run-1'").fetchone()[0] == 0


async def test_a_replay_admitted_again_after_its_row_was_told_lost_is_refused(channel):
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    adapter_server.turns.preregister("replay-1", adapter.boot_id, row)
    conn.execute("UPDATE host_message SET missed_at = 1 WHERE id = ?", (row,))
    ids = {"chat_id": str(MEMBER), "session_key": CHANNEL_IDS["session_key"]}
    await adapter.send("prompt_built", run_id="replay-1", **ids)
    assert (await adapter.send("turn_start", run_id="replay-1", **ids))[1]["outcome"] == "block"


async def test_a_reply_marks_that_core_heard_from_the_model(channel):
    adapter_server, adapter, conn, journal = channel
    channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    await adapter.send("turn_reply", run_id="run-1", error=False)
    assert conn.execute("SELECT reached_model_at FROM host_run WHERE run_id = 'run-1'").fetchone()[0] is not None


async def test_a_press_from_the_plugin_reaches_the_channel_intake(channel):
    adapter_server, adapter, _, _ = channel
    taken = []

    async def press(facts):
        taken.append(facts["callback_id"])
        return True

    adapter_server.intake = types.SimpleNamespace(press=press)
    status, answer = await adapter.send("press", callback_id="cb1", data="klepa:" + "a" * 32, chat_id=str(MEMBER))
    assert (status, answer["ok"], taken) == (200, True, ["cb1"])


async def test_a_send_the_plugin_cancelled_is_logged_by_its_kind_alone(channel):
    _server, adapter, conn, _journal = channel
    for kind in ("notice", "no_run", "error", "unapproved"):
        status, answer = await adapter.send("send_cancelled", reason=kind, chat_id=str(MEMBER))
        assert (status, answer["ok"]) == (200, True)
    await adapter.send("send_cancelled", reason="made up", chat_id=str(MEMBER))
    rows = conn.execute("SELECT data FROM event_log WHERE kind = 'send_cancelled' ORDER BY id").fetchall()
    assert [json.loads(row[0]) for row in rows] == [
        {"kind": "notice"},
        {"kind": "no_run"},
        {"kind": "error"},
        {"kind": "unapproved"},
        {"kind": "other"},
    ]


class FixedMasks:
    def table(self):
        return [{"id": str(MEMBER), "stand_in": "member1", "name": "M", "last_name": "Q", "username": "u"}]


async def test_a_heartbeat_answer_carries_the_mask_table(server):
    adapter_server, adapter, _conn, _journal = server
    adapter_server.masks = FixedMasks()
    _, body = await adapter.heartbeat()
    assert body["mask"] == FixedMasks().table()
    adapter_server.masks = None
    _, body = await adapter.heartbeat()
    assert "mask" not in body  # no table: the plugin blocks people's turns until one comes


class FixedRecent:
    def block(self, telegram_id):  # as host/recent.py: nothing for anyone but a member
        return "" if telegram_id is None else f"\n## What Klepa itself sent {telegram_id} lately\n- a reminder\n"


async def test_a_persons_channel_turn_learns_what_klepa_itself_sent_them_lately(server):
    adapter_server, adapter, _conn, _journal = server
    adapter_server.recent = FixedRecent()
    _, answer = await adapter.send("prompt_built", run_id="run-2", **CHANNEL_IDS)
    assert answer["instruction"].endswith(f"\n## What Klepa itself sent {MEMBER} lately\n- a reminder\n")
    _, other = await adapter.send("prompt_built", run_id="run-3", chat_id="999999", sender_id="999999")
    assert "itself sent" not in other.get("instruction", "")


# ---- 1b-7a (F2, F3): each answer replies to its own message; what waits for the answer waits for its send ----


async def test_a_channel_turn_passes_with_the_telegram_message_it_answers(channel):
    adapter_server, adapter, _, journal = channel
    channel_row(adapter_server, journal, 1, 10, "first")
    answer = await channel_turn(adapter, "run-1", "first")
    assert (answer["outcome"], answer["reply_to"]) == ("pass", 10)  # a queued message's answer quotes it too
    # an album whose first file was refused is known by the id Core gave its second (#344)
    row = channel_row(adapter_server, journal, 2, 11, "second")
    adapter_server.queue.conn.execute("UPDATE host_message SET message_id = ? WHERE id = ?", (11 + 2**32, row))
    assert (await channel_turn(adapter, "run-2", "second"))["reply_to"] == 11


async def test_a_channel_runs_reply_telegram_took_is_marked_on_its_run(channel):
    adapter_server, adapter, conn, journal = channel
    channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    sql = "SELECT reply_sent_at FROM host_run WHERE run_id = 'run-1'"
    assert conn.execute(sql).fetchone()[0] is None
    await adapter.send("turn_sent", run_id="run-1", success=True)
    assert conn.execute(sql).fetchone()[0] is not None
    await adapter.send("turn_sent", run_id="unknown", success=True)  # no run of Core's: nothing to mark


# ---- 1b-7b-2: what the person reads when Core cannot answer (#293, #297, #334) ----
OWNER_IDS = {"chat_id": str(OWNER), "sender_id": str(OWNER), "session_key": f"agent:main:telegram:direct:{OWNER}"}


async def test_a_channel_turn_whose_dispatch_was_spooled_is_held_with_the_spooled_text(channel):
    """#293: Core missed the dispatch, the plugin spooled the message and Core's replay will answer it: the person is
    told so, not "ask again later", and the owner is not alerted."""
    adapter_server, adapter, _, _ = channel
    await adapter.send("prompt_built", run_id="run-1", **CHANNEL_IDS)
    _, turn = await adapter.send("turn_start", run_id="run-1", **CHANNEL_IDS, spooled=True)
    assert (turn["outcome"], turn["message"]) == ("block", adapter_server.locale.text("spooled"))
    assert adapter_server.alerts.raised == []


MARKED = {"spooled": True, "spooled_messages": ["10"], "in_spool": False}


@pytest.mark.parametrize("over", ["answered_at", "missed_at", "cancelled_at", None])
async def test_a_mark_of_a_message_already_settled_promises_nothing(channel, over):
    """#373: a mark no turn took (OpenClaw joined two spooled messages into one run, or ran one as a command: None)
    meets a later turn refused for a reason of its own: nothing will answer that one, so the person reads that it
    failed, and the owner hears."""
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    if over is None:
        conn.execute("DELETE FROM host_update")
        conn.execute("DELETE FROM host_message WHERE id = ?", (row,))
    else:
        conn.execute(f"UPDATE host_message SET {over} = 5 WHERE id = ?", (row,))
        conn.execute("DELETE FROM host_update")
    await adapter.send("prompt_built", run_id="run-1", **CHANNEL_IDS)
    _, turn = await adapter.send("turn_start", run_id="run-1", **CHANNEL_IDS, **MARKED)
    assert (turn["outcome"], turn["message"]) == ("block", adapter_server.locale.text("turn_failed"))
    assert [name for name, _ in adapter_server.alerts.raised] == ["host_turn_refused"]


@pytest.mark.parametrize("where", ["a row", "the spool"])
async def test_a_message_core_still_owes_an_answer_is_promised_it(channel, where):
    """Among the marks one is enough: an older one of a settled message may be left beside it (review of the PR)."""
    adapter_server, adapter, conn, journal = channel
    settled = channel_row(adapter_server, journal, 1, 10, "hi")
    conn.execute("UPDATE host_message SET answered_at = 5 WHERE id = ?", (settled,))
    if where == "a row":  # back from the spool, not handed over
        row = channel_row(adapter_server, journal, 2, 11, "there")
        conn.execute("DELETE FROM host_update WHERE host_message_id = ?", (row,))
    marked = MARKED | {"spooled_messages": ["10", "11"], "in_spool": where == "the spool"}
    await adapter.send("prompt_built", run_id="run-1", **CHANNEL_IDS)
    _, turn = await adapter.send("turn_start", run_id="run-1", **CHANNEL_IDS, **marked)
    assert turn["message"] == adapter_server.locale.text("spooled")
    assert adapter_server.alerts.raised == []


async def test_a_spooled_turn_refused_for_a_reason_no_replay_mends_gets_the_failure_text(channel):
    """Review M1: only a turn refused for want of its row is the replay's; a session or topic refusal is not."""
    adapter_server, adapter, _, _ = channel
    ids = {**CHANNEL_IDS, "session_key": "agent:main:telegram:group:-100"}  # no session of a person's chat
    await adapter.send("prompt_built", run_id="run-1", **ids)
    _, turn = await adapter.send("turn_start", run_id="run-1", **ids, spooled=True)
    assert turn["message"] == adapter_server.locale.text("turn_failed")
    assert [name for name, _ in adapter_server.alerts.raised] == ["host_turn_refused"]


def run_row(conn, run_id):
    return conn.execute("SELECT * FROM host_run WHERE run_id = ?", (run_id,)).fetchone()


@pytest.mark.parametrize("heard", ["nothing", "the prompt", "the start"])
async def test_a_run_whose_start_core_missed_is_an_ended_run_of_its_message(channel, heard):
    """#1262: the plugin refused the run for want of Core's answer. Core learns of which message it was, whatever it
    had taken in of the run by then, so the replay sees a message with no answer."""
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    if heard != "nothing":
        await adapter.send("prompt_built", run_id="run-1", **CHANNEL_IDS)
    if heard == "the start":
        await adapter.send("turn_start", run_id="run-1", **CHANNEL_IDS, answers="10")
    assert (await adapter.send("start_missed", run_id="run-1", **CHANNEL_IDS, answers="10"))[1]["ok"] is True
    run = run_row(conn, "run-1")
    assert (run["host_message_id"], run["succeeded"], run["ended_at"] is None) == (row, 0, False)
    assert not answered(conn, row)
    assert adapter_server.alerts.raised == []  # its answer comes
    await adapter.send("turn_end", run_id="run-1", success=False)  # OpenClaw's word of the block, at once
    assert run_row(conn, "run-1")["ended_at"] == run["ended_at"]


async def test_a_start_core_reads_late_wakes_no_run_the_plugin_gave_up(channel):
    adapter_server, adapter, conn, journal = channel
    channel_row(adapter_server, journal, 1, 10, "hi")
    await adapter.send("prompt_built", run_id="run-1", **CHANNEL_IDS)
    await adapter.send("start_missed", run_id="run-1", **CHANNEL_IDS, answers="10")
    _, turn = await adapter.send("turn_start", run_id="run-1", **CHANNEL_IDS, answers="10")
    assert (turn["outcome"], turn["message"]) == ("block", "")
    assert run_row(conn, "run-1")["ended_at"] is not None
    await adapter.send("prompt_built", run_id="run-1", **CHANNEL_IDS)  # another attempt of it is another matter
    _, turn = await adapter.send("turn_start", run_id="run-1", **CHANNEL_IDS, answers="10")
    assert turn["outcome"] == "pass"


async def test_a_missed_start_of_an_earlier_attempt_ends_no_later_one(channel):
    adapter_server, adapter, conn, journal = channel
    channel_row(adapter_server, journal, 1, 10, "hi")
    await adapter.send("prompt_built", run_id="run-1", attempt=2, **CHANNEL_IDS)
    _, turn = await adapter.send("turn_start", run_id="run-1", **CHANNEL_IDS, answers="10")
    assert turn["outcome"] == "pass"
    await adapter.send("start_missed", run_id="run-1", attempt=1, **CHANNEL_IDS, answers="10")
    assert run_row(conn, "run-1")["ended_at"] is None


async def test_a_missed_start_with_no_message_to_open_is_in_the_log(channel):
    _, adapter, conn, _ = channel
    await adapter.send("start_missed", run_id="run-1", **CHANNEL_IDS, answers="10")
    data = conn.execute("SELECT data FROM event_log WHERE kind = 'start_missed'").fetchone()[0]
    assert json.loads(data)["open"] is False


async def test_a_message_left_to_openclaws_run_comes_with_the_text_of_a_missed_start(channel):
    """The plugin may need it before its first heartbeat was answered."""
    adapter_server, adapter, _, _ = channel

    class Intake:
        handled = False

        async def dispatch(self, facts):
            return self.handled

        def secret_taken(self, facts):
            return False

    adapter_server.intake = Intake()
    assert (await adapter.dispatch(MEMBER, 10))[1]["spooled_text"] == adapter_server.locale.text("spooled")
    Intake.handled = True
    assert "spooled_text" not in (await adapter.dispatch(MEMBER, 11))[1]


@pytest.mark.parametrize("why", ["answered", "another run has it", "another chat", "no message named", "a job"])
async def test_a_missed_start_takes_no_message_that_is_not_its_own_to_open(channel, why):
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    ids, run_id, answers = CHANNEL_IDS, "run-1", {"answers": "10"}
    if why == "answered":
        conn.execute("UPDATE host_message SET answered_at = 5 WHERE id = ?", (row,))
    elif why == "another run has it":
        assert (await channel_turn(adapter, "run-0", "hi"))["outcome"] == "pass"
    elif why == "another chat":
        ids = OWNER_IDS
    elif why == "no message named":
        answers = {}
    else:
        run_id = "job-9"
    assert (await adapter.send("start_missed", run_id=run_id, **ids, **answers))[1]["ok"] is True
    assert conn.execute("SELECT COUNT(*) FROM host_run WHERE run_id = ?", (run_id,)).fetchone()[0] == 0


async def test_a_later_attempt_whose_start_core_missed_opens_its_message_again(channel):
    """The first attempt ended with nothing said and closed the message, as `start` knows it."""
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    await adapter.send("turn_end", run_id="run-1", success=True)
    assert answered(conn, row)
    await adapter.send("start_missed", run_id="run-1", **CHANNEL_IDS, answers="10")
    assert not answered(conn, row)
    assert run_row(conn, "run-1")["succeeded"] == 0


@pytest.mark.parametrize(("run", "again"), [("replay-{}", True), ("replay-{}-again", False)])
async def test_a_replay_whose_start_core_missed_is_made_once_more_and_never_a_third_time(channel, run, again):
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    run_id = run.format(row)
    conn.execute("UPDATE host_message SET replayed_at = 5 WHERE id = ?", (row,))
    adapter_server.turns.preregister(run_id, adapter.boot_id, row)
    await adapter.send("start_missed", run_id=run_id, session_key=CHANNEL_IDS["session_key"])  # it names nobody
    assert run_row(conn, run_id)["ended_at"] is not None
    replayed = conn.execute("SELECT replayed_at FROM host_message WHERE id = ?", (row,)).fetchone()[0]
    assert replayed == (None if again else 5)


async def test_a_refused_channel_turn_of_a_person_alerts_the_owner(channel):
    """#334: turn_failed says the owner knows: a refused turn of a person's message tells the owner."""
    adapter_server, adapter, _, _ = channel
    await adapter.send("prompt_built", run_id="run-1", **CHANNEL_IDS)
    _, turn = await adapter.send("turn_start", run_id="run-1", **CHANNEL_IDS)
    assert (turn["outcome"], turn["message"]) == ("block", adapter_server.locale.text("turn_failed"))
    assert adapter_server.alerts.raised == [("host_turn_refused", {"reason": "no_issued_message"})]


async def test_a_refused_request_is_told_with_its_code_and_no_advice_to_sign_in(channel):
    """#815: "other" told the owner to sign in again or to look at the balance."""
    adapter_server, adapter, conn, journal = channel
    channel_row(adapter_server, journal, 1, 10, "hi")
    await adapter.send("prompt_built", run_id="run-1", **CHANNEL_IDS)
    await adapter.send("turn_start", run_id="run-1", **CHANNEL_IDS)
    failed = {"error": True, "error_kind": "request", "error_code": "string_above_max_length"}
    await adapter.send("turn_reply", run_id="run-1", **failed)
    assert adapter_server.alerts.raised == [("host_request_refused", {"reason": "string_above_max_length"})]
    row = conn.execute("SELECT data FROM event_log WHERE kind = 'turn_failed'").fetchone()
    assert json.loads(row[0]) == {"reason": "request", "code": "string_above_max_length"}


async def test_the_plugin_hears_whether_a_refused_message_is_answered_again(channel):
    adapter_server, adapter, _, _ = channel
    _, answer = await adapter.send("turn_refused", run_id="run-1", error_code="x")
    assert answer["again"] is False  # no repairs here
    asked = []
    adapter_server.repairs = SimpleNamespace(refused=lambda run, code: asked.append((run, code)) or True)
    _, answer = await adapter.send("turn_refused", run_id="run-1", error_code="words of theirs")
    assert (answer["again"], asked) == (True, [("run-1", "invalid_request")])


async def test_the_owner_is_never_told_that_the_owner_knows(channel):
    """#334: the owner's own failed turn says what broke without naming the owner."""
    adapter_server, adapter, _, _ = channel
    _, built = await adapter.send("prompt_built", run_id="run-1", **OWNER_IDS)
    assert built["failure"] == adapter_server.locale.text("turn_failed_owner")
    _, turn = await adapter.send("turn_start", run_id="run-1", **OWNER_IDS)
    assert turn["message"] == adapter_server.locale.text("turn_failed_owner")
    assert "owner" not in adapter_server.locale.text("turn_failed_owner")


async def test_the_heartbeat_answer_carries_the_spooled_text(channel):
    """#297: with Core down at the turn the plugin says it itself, so it keeps Core's last word for it."""
    adapter_server, adapter, _, _ = channel
    _, answer = await adapter.send("heartbeat", registrations=[])
    assert answer["spooled_text"] == adapter_server.locale.text("spooled")


async def _true():
    return True


async def test_waits_are_in_the_four_answers(channel):
    """#635: the plugin holds back a secret itself while Core is down, so it knows who was asked for one."""
    adapter_server, adapter, _, _ = channel
    text = adapter_server.locale.text("link_held")
    asked = [("heartbeat", {"registrations": []}), ("turn_reply", {"run_id": "r", "error": False}), ("turn_end", {})]
    press = {"callback_id": "cb1", "data": "klepa:" + "a" * 32, "chat_id": str(MEMBER)}
    asked.append(("press", press))  # their Yes: from then on a password is waited for
    adapter_server.intake = SimpleNamespace(press=lambda facts: _true())
    for kind, fields in asked:
        _, answer = await adapter.send(kind, **fields)
        assert answer["waits"] == {"text": text, "chats": []}
    wait = {"chat": 7, "since": 1, "asked": 1, "until": 2, "late": 3, "pattern": "[a-z]{4}"}
    adapter_server.modules = SimpleNamespace(
        linking=SimpleNamespace(waiting=lambda: [wait], file_texts=lambda: {"image": "NOT OPENED"})
    )
    for kind, fields in asked:
        _, answer = await adapter.send(kind, **fields)
        assert answer["waits"] == {"text": text, "files": {"image": "NOT OPENED"}, "chats": [wait]}
    adapter_server.modules = SimpleNamespace(linking=None)
    _, answer = await adapter.send("turn_end")
    assert answer["waits"]["chats"] == []


def closes(conn):
    return [
        json.loads(row[0])["outcome"] for row in conn.execute("SELECT data FROM event_log WHERE kind = 'turn_closed'")
    ]


@pytest.mark.parametrize(
    ("order", "outcome"),
    [
        (["end", "reply"], "ended"),  # OpenClaw's usual order: the end cannot know a reply follows
        (["end", "error"], "ended"),  # the error itself is turn_failed's
        (["reply"], "replied"),
        (["reply", "end"], "replied"),  # a retried turn_end lands second
        (["error", "end"], "error"),
        (["end"], "ended"),
    ],
)
async def test_a_channel_turn_logs_one_close_by_whichever_closed_it(channel, order, outcome):
    """#334: OpenClaw ends a run and sends its reply, in either order: one turn_closed, by the first that closed it."""
    adapter_server, adapter, conn, journal = channel
    channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    for step in order:
        if step == "end":
            await adapter.send("turn_end", run_id="run-1", session_key=CHANNEL_IDS["session_key"], success=True)
        else:
            await adapter.send("turn_reply", run_id="run-1", error=step == "error")
    assert closes(conn) == [outcome]


# ---- 1b-8 (#350): OpenClaw sent the model's answer; Core puts the offered quick answers on it ----
async def test_a_sent_answer_tells_core_its_telegram_id_for_the_quick_answers(channel):
    adapter_server, adapter, _, journal = channel
    channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    seen, buttons = [], []
    adapter_server.answer_sent = lambda chat, asked, sent: seen.append((chat, asked, sent))
    adapter_server.answered_by = lambda *answer: buttons.append(answer)
    await adapter.send("turn_sent", run_id="run-1", success=True, message_id="4321")
    await adapter.send("turn_sent", run_id="run-1", success=True)  # no id: no buttons, but Core's lines go (#548)
    await adapter.send("turn_sent", run_id="run-1", success=True, message_id="4323", in_parts=True)  # #383
    await adapter.send("turn_sent", run_id="run-1", success=False, message_id="4322")
    assert seen == [(MEMBER, 10, 4321), (MEMBER, 10, None), (MEMBER, 10, 4323)]
    assert buttons == [(MEMBER, 10, "run-1", 4321, False), (MEMBER, 10, "run-1", None, False),
                       (MEMBER, 10, "run-1", 4323, True)]  # fmt: skip


async def test_a_run_that_ended_well_is_told_for_the_lines_that_wait_for_its_answer(channel):
    """#548: it may have sent nothing; a failed one is the replay's, and its lines wait on."""
    adapter_server, adapter, _, journal = channel
    seen = []
    adapter_server.run_ended = lambda chat, asked: seen.append((chat, asked))
    for number, text, success in ((1, "one", False), (2, "two", True)):
        channel_row(adapter_server, journal, number, 10 * number, text)
        await channel_turn(adapter, f"run-{number}", text)
        await adapter.send("turn_end", run_id=f"run-{number}", session_key=CHANNEL_IDS["session_key"], success=success)
    await adapter.send("turn_end", run_id="unknown", session_key=CHANNEL_IDS["session_key"], success=True)
    assert seen == [(MEMBER, 20)]
    channel_row(adapter_server, journal, 3, 30, "three")
    await channel_turn(adapter, "run-3", "three")
    # its send failed before its end: the replay's
    await adapter.send("turn_sent", run_id="run-3", success=False, refused=True)
    await adapter.send("turn_end", run_id="run-3", session_key=CHANNEL_IDS["session_key"], success=True)
    assert seen == [(MEMBER, 20)]
    channel_row(adapter_server, journal, 4, 40, "four")
    await channel_turn(adapter, "run-4", "four")
    await adapter.send("turn_sent", run_id="run-4", success=False)  # it may have arrived: no other answer comes
    assert seen == [(MEMBER, 20), (MEMBER, 40)]


async def test_a_reminders_words_job_gets_its_instruction_and_one_tool_while_the_reader_reads(channel):
    """2026-12-18: a reminder's turn runs beside the reader's unit on the same reader peer, on a session of its own."""
    from helpers import reader_of
    from klepa_core.host.instruction import REMINDER_TOOLS, reminder_instruction

    adapter_server, adapter, conn, _ = channel
    peer = reader_of("personal:owner", KEY)
    adapter_server.reader = reader = KindReader(peer, "extraction")
    message = job_message(conn, peer)

    class Voice:
        def __init__(self):
            self.ended = []

        def is_turn(self, host_message_id):
            return host_message_id == message

        def on_end(self, host_message_id, ok):
            self.ended.append((host_message_id, ok))

    adapter_server.voice = voice = Voice()
    adapter_server.turns.job_person = lambda run_id, key: (peer, peer)  # its row in reminder_words, which is not here
    adapter_server.turns.preregister(f"job-{message}", adapter.boot_id, message)
    ids = {"session_key": f"agent:main:klepa-say:{message}"}
    built = (await adapter.send("prompt_built", run_id=f"job-{message}", **ids))[1]
    assert (built["instruction"], built["tools_allow"]) == (
        reminder_instruction(adapter_server.locale.code),
        list(REMINDER_TOOLS),
    )
    await adapter.send("turn_end", run_id=f"job-{message}", **ids, success=False)
    assert voice.ended == [(message, False)]
    assert reader.replies == [(message, False, "blocked")]  # the reader's own check ignores what is not its unit


MEMBER_IDS = {"chat_id": str(MEMBER), "sender_id": str(MEMBER), "session_key": f"agent:m1:telegram:direct:{MEMBER}"}


async def test_a_members_turn_on_their_agent_may_use_their_memory_and_view_skills(channel):
    """#494 part C (spec 5.2): the member's own notes and learned skills, read only; Core's tools as before."""
    from klepa_core.host.instruction import MEMBER_EXTRA, TOOLS

    adapter_server, adapter, _, _ = channel
    adapter_server.turns.agents = Agents({MEMBER: "m1"})
    built = (await adapter.send("prompt_built", run_id="run-1", **MEMBER_IDS))[1]
    assert built["tools_allow"] == [*TOOLS, *MEMBER_EXTRA, ANSWER_NOW]
    assert MEMBER_EXTRA == ("memory_search", "memory_get", "skill_workshop:list", "skill_workshop:view")


async def test_while_a_members_notes_are_off_their_turn_cannot_search_them(channel):
    """#627: after a restore, until what was to be forgotten is out of them."""
    from klepa_core.host.instruction import TOOLS

    adapter_server, adapter, _, _ = channel
    adapter_server.turns.agents = Agents({MEMBER: "m1"})
    asked = []
    adapter_server.notes_off = lambda agent: asked.append(agent) or True
    built = (await adapter.send("prompt_built", run_id="run-1", **MEMBER_IDS))[1]
    assert built["tools_allow"] == [*TOOLS, "skill_workshop:list", "skill_workshop:view", ANSWER_NOW]
    assert asked == ["m1"]


async def test_a_turn_on_main_gets_no_memory_tool(channel):
    from klepa_core.host.instruction import MEMBER_EXTRA

    _, adapter, _, _ = channel
    built = (await adapter.send("prompt_built", run_id="run-1", **CHANNEL_IDS))[1]
    assert not {*MEMBER_EXTRA, ANSWER_NOW} & set(built["tools_allow"])
    assert "## At once" not in built["instruction"]


async def test_a_members_notes_are_not_searched_while_the_index_knows_a_forgotten_line(channel):
    """#627: asked at each call, so a turn that began before the line went is refused too."""
    from klepa_core.host.forgetsearch import SEARCH_OFF

    adapter_server, adapter, _, _ = channel
    off = set()

    async def allowed(**facts):
        answer = (await adapter.send("memory_search", run_id="run-1", tool_call_id="call-1", **facts))[1]
        return {key: answer[key] for key in ("ok", "allow", "reason")}

    mine, theirs = MEMBER_IDS["session_key"], f"agent:m2:telegram:direct:{OWNER}"
    assert (await allowed(session_key=mine))["allow"] is False  # nobody to say that the index is clean
    adapter_server.notes_search_off = off.__contains__
    await adapter.send("prompt_built", run_id="run-1", **MEMBER_IDS)
    assert await allowed(session_key=mine) == {"ok": True, "allow": True, "reason": ""}
    off.add("m1")
    assert await allowed(session_key=mine) == {"ok": True, "allow": False, "reason": SEARCH_OFF}
    assert (await allowed(session_key=theirs))["allow"] is True
    for unknown in (None, 5, "main", ""):
        assert (await allowed(session_key=unknown))["allow"] is False
    off.clear()
    assert (await allowed(session_key=mine))["allow"] is True


FLUSH_IDS = {"session_key": "agent:m1:internal-session-effects:3f2a9c1e-77aa-ab12cd", "trigger": "memory"}
REVIEW_RUN = "skill-workshop-review:9a8b7c6d-0000-4000-8000-000000000000"
REVIEW_IDS = {"chat_id": str(MEMBER), "sender_id": str(MEMBER),
              "session_key": "agent:m1:internal-session-effects:skill-workshop-review_9a8b7c6d"}  # fmt: skip


def events_of(conn, kind):
    return [
        json.loads(row[0]) for row in conn.execute("SELECT data FROM event_log WHERE kind = ? ORDER BY id", (kind,))
    ]


async def test_openclaws_own_run_for_notes_is_refused(channel):
    """#1031: Core alone writes the notes. The flush is off in the config; one that came all the same gets no tool, and
    nothing of it is sent."""
    adapter_server, adapter, conn, _ = channel
    adapter_server.turns.agents = Agents({MEMBER: "m1"})
    built = (await adapter.send("prompt_built", run_id="flush-1", **FLUSH_IDS))[1]
    assert built["tools_allow"] == []
    turn = (await adapter.send("turn_start", run_id="flush-1", **FLUSH_IDS))[1]
    assert (turn["outcome"], turn["message"], turn.get("internal")) == ("block", "", True)
    assert events_of(conn, "internal_run_refused") == [{"kind": "other_internal", "agent": "m1"}]
    assert not adapter_server.notes_busy("m1")


async def test_a_review_inherits_a_chat_but_is_no_persons_turn(channel):
    from klepa_core.host.instruction import REVIEW_TOOLS, internal_instruction

    adapter_server, adapter, conn, journal = channel
    adapter_server.turns.agents = Agents({MEMBER: "m1"})
    channel_row(adapter_server, journal, 1, 10, "hi")  # a person's message waits in that chat
    built = (await adapter.send("prompt_built", run_id=REVIEW_RUN, **REVIEW_IDS))[1]
    assert (built["instruction"], built["tools_allow"]) == (
        internal_instruction("workshop_review", "m1"),
        list(REVIEW_TOOLS),
    )
    turn = (await adapter.send("turn_start", run_id=REVIEW_RUN, **REVIEW_IDS))[1]
    assert (turn["outcome"], turn.get("internal")) == ("pass", True)
    assert conn.execute("SELECT COUNT(*) FROM host_run").fetchone()[0] == 0  # the person's row is not claimed
    assert events_of(conn, "internal_run") == [{"kind": "workshop_review", "agent": "m1"}]
    assert (adapter_server.notes_busy("m1"), adapter_server.notes_busy("m2")) == (True, False)  # #627: a look waits
    await adapter.send("turn_end", run_id=REVIEW_RUN, session_key=REVIEW_IDS["session_key"], success=True)
    assert not adapter_server.notes_busy("m1")
    assert events_of(conn, "internal_run_ended") == [{"kind": "workshop_review", "agent": "m1", "ok": True}]


async def test_an_internal_run_on_main_is_refused_without_an_alert(channel):
    adapter_server, adapter, conn, _ = channel
    raised = []
    adapter_server.alerts = SimpleNamespace(raise_=lambda kind, **fields: raised.append(kind))
    ids = {**FLUSH_IDS, "session_key": FLUSH_IDS["session_key"].replace("agent:m1:", "agent:main:")}
    built = (await adapter.send("prompt_built", run_id="flush-2", **ids))[1]
    assert built["tools_allow"] == []
    turn = (await adapter.send("turn_start", run_id="flush-2", **ids))[1]
    assert (turn["outcome"], turn["message"], turn.get("internal")) == (
        "block",
        "",
        True,
    )  # the plugin issues no text for it
    assert events_of(conn, "internal_run_refused") == [{"kind": "other_internal", "agent": "main"}]
    assert raised == []


def test_the_internal_instruction_names_the_member_by_stand_in_and_is_short():
    from klepa_core.host.instruction import internal_instruction

    text = internal_instruction("workshop_review", "m3")
    assert "member3" in text
    assert len(text) < 600
    assert "no person" in text.lower()


async def test_a_members_turn_ends_with_their_memory_part_after_cores_instruction(channel):
    """#494 part C (spec 5.3): Core's instruction first and unchanged, then the member's own memory part."""

    adapter_server, adapter, _, _ = channel
    adapter_server.turns.agents = Agents({MEMBER: "m1"})
    asked = []
    adapter_server.memory_part = lambda agent: asked.append(agent) or "# This member's memory\nPART"
    built = (await adapter.send("prompt_built", run_id="run-1", **MEMBER_IDS))[1]
    assert built["instruction"].startswith(adapter_server.instruction)
    assert built["instruction"].endswith("\n\n# This member's memory\nPART")
    assert asked == ["m1"]
    on_main = (await adapter.send("prompt_built", run_id="run-2", **CHANNEL_IDS))[1]
    assert "PART" not in on_main["instruction"]


async def test_a_members_own_turn_has_their_day_before_after_the_memory_part(channel):
    """#1031: at the very end, on a member's own agent alone, and never while their notes are off."""
    adapter_server, adapter, _, _ = channel
    adapter_server.turns.agents = Agents({MEMBER: "m1"})
    adapter_server.memory_part = lambda agent: "PART"
    adapter_server.morning = lambda agent: f"DAY of {agent}"
    built = (await adapter.send("prompt_built", run_id="run-1", **MEMBER_IDS))[1]
    assert built["instruction"].endswith("\n\nPART\n\nDAY of m1")
    on_main = (await adapter.send("prompt_built", run_id="run-2", **CHANNEL_IDS))[1]
    assert "DAY of" not in on_main["instruction"]
    adapter_server.notes_off = lambda agent: True
    built = (await adapter.send("prompt_built", run_id="run-3", **MEMBER_IDS))[1]
    assert "DAY of" not in built["instruction"]


async def test_an_internal_run_of_another_kind_gets_no_tool_and_is_refused_quietly(channel):
    """The review of PR C: an internal session with a trigger Core does not run (here "user") is no person's turn: no
    tool, no ledger row, no text for anyone; Core's answer says internal, so the plugin lets nothing out."""
    adapter_server, adapter, conn, _ = channel
    raised = []
    adapter_server.alerts = SimpleNamespace(raise_=lambda kind, **fields: raised.append(kind))
    ids = {**FLUSH_IDS, "trigger": "user"}
    built = (await adapter.send("prompt_built", run_id="other-1", **ids))[1]
    assert built["tools_allow"] == []
    turn = (await adapter.send("turn_start", run_id="other-1", **ids))[1]
    assert (turn["outcome"], turn["message"], turn.get("internal")) == ("block", "", True)
    assert conn.execute("SELECT COUNT(*) FROM host_run").fetchone()[0] == 0
    assert events_of(conn, "internal_run_refused") == [{"kind": "other_internal", "agent": "m1"}]
    assert raised == []


async def test_an_internal_run_on_an_agent_core_does_not_know_is_refused_quietly(channel):
    """The final review of PR C (#518): only a stored member's own agent runs a review; m7, of no member,
    gets no tool and is refused like one on main."""
    adapter_server, adapter, conn, _ = channel
    adapter_server.turns.agents = Agents({MEMBER: "m1"})
    ids = {**REVIEW_IDS, "session_key": REVIEW_IDS["session_key"].replace("agent:m1:", "agent:m7:")}
    built = (await adapter.send("prompt_built", run_id=REVIEW_RUN, **ids))[1]
    assert built["tools_allow"] == []
    turn = (await adapter.send("turn_start", run_id=REVIEW_RUN, **ids))[1]
    assert (turn["outcome"], turn["message"], turn.get("internal")) == ("block", "", True)
    assert events_of(conn, "internal_run_refused") == [{"kind": "workshop_review", "agent": "m7"}]


async def test_a_hold_does_not_stop_a_members_review(channel):
    """The final review of #529: a review proposes drafts only and sends nothing, so a hold lets it run (#530)."""
    adapter_server, adapter, conn, _ = channel
    adapter_server.turns.agents = Agents({MEMBER: "m1"})
    adapter_server.supervisor.turns_blocked = lambda: True
    turn = (await adapter.send("turn_start", run_id=REVIEW_RUN, **REVIEW_IDS))[1]
    assert (turn["outcome"], turn.get("internal")) == ("pass", True)
    assert events_of(conn, "internal_run") == [{"kind": "workshop_review", "agent": "m1"}]


# ---- #63: web search, for the people it is on for ----
def searching(adapter_server, conn, *people):
    from zoneinfo import ZoneInfo

    from klepa_core.host.websearch import WebSearches

    adapter_server.turns.agents = Agents({MEMBER: "m1", OWNER: "m2"})
    adapter_server.searches = WebSearches(conn, EventLog(conn), zone=ZoneInfo("UTC"))
    adapter_server.searchers = set(people)


def logged(conn):
    return [tuple(row) for row in conn.execute("SELECT person_id, run_id, query, refused FROM web_search_log")]


def having_modules(adapter_server, *people):
    adapter_server.turns.agents = Agents({MEMBER: "m1", OWNER: "m2"})
    adapter_server.modules = SimpleNamespace(
        part=lambda person: "\n\n## Modules\nx" if person in people else "",
        not_theirs=lambda person: "",
    )


def offered(built):
    return "web_search" in built["tools_allow"], "## Web search" in built["instruction"]


async def search(adapter, run_id, query="tide tables", call="call-1"):
    return (await adapter.send("web_search", run_id=run_id, tool_call_id=call, query=query))[1]


OWNER_IDS = {"chat_id": str(OWNER), "sender_id": str(OWNER), "session_key": f"agent:m2:telegram:direct:{OWNER}"}


async def test_a_searchers_own_turn_may_search(channel):
    from klepa_core.host.instruction import MEMBER_EXTRA, web_search_part

    adapter_server, adapter, conn, _ = channel
    searching(adapter_server, conn, "member")
    built = (await adapter.send("prompt_built", run_id="run-1", **MEMBER_IDS))[1]
    assert built["tools_allow"] == [*TOOLS, *MEMBER_EXTRA, ANSWER_NOW, "web_search"]
    assert built["instruction"] == instruction("en") + answer_now_part() + web_search_part()


async def test_who_has_no_search_hears_where_it_is_turned_on(channel):
    """#1238: only in a turn of their own, and only where the service chat has the card."""
    adapter_server, adapter, conn, _ = channel
    searching(adapter_server, conn, "owner")
    adapter_server.no_search = lambda person: f"\n\nno search for {person}"
    built = (await adapter.send("prompt_built", run_id="run-1", **MEMBER_IDS))[1]
    assert built["instruction"] == instruction("en") + answer_now_part() + "\n\nno search for member"
    assert "web_search" not in built["tools_allow"]
    built = (await adapter.send("prompt_built", run_id="run-2", **OWNER_IDS))[1]
    assert "no search for" not in built["instruction"]


async def test_the_plugin_hears_of_a_key_that_is_waited_for_too(channel):
    adapter_server, adapter, _, _ = channel
    key = {"chat": OWNER, "form": "key"}
    adapter_server.keys_waited = lambda: [key]
    assert (await adapter.heartbeat())[1]["waits"]["chats"] == [key]
    wait = {"chat": MEMBER}
    linking = SimpleNamespace(waiting=lambda: [wait], file_texts=dict)
    adapter_server.modules = SimpleNamespace(linking=linking)
    assert (await adapter.heartbeat())[1]["waits"]["chats"] == [wait, key]


async def test_a_secret_is_told_to_the_plugin(server):
    adapter_server, adapter, _, _ = server
    adapter_server.intake = StubIntake(True)
    adapter_server.intake.secret_taken = lambda facts: facts["message_id"] == "10"
    ids = {"sender_id": str(OWNER), "chat_id": str(OWNER), "text": "hi"}
    assert (await adapter.send("dispatch", message_id="10", **ids))[1]["secret"] is True
    assert "secret" not in (await adapter.send("dispatch", message_id="11", **ids))[1]


async def test_who_lacks_an_entry_hears_whom_to_ask_and_gets_no_tool(channel):
    adapter_server, adapter, _, _ = channel
    having_modules(adapter_server)
    adapter_server.modules.not_theirs = lambda person: "\n\nask the owner"
    built = (await adapter.send("prompt_built", run_id="run-1", **MEMBER_IDS))[1]
    assert "ask the owner" in built["instruction"]
    assert "klepa__module" not in built["tools_allow"]


class LookSteps:
    """What the adapter asks the rounds' steps (#638), here of three jobs."""

    look = None

    def __init__(self, look, small, clean):
        self.of_look, self.small, self.of_clean = look, small, clean
        self.asked, self.says = [], None

    def told(self, message, run_id):
        from klepa_core.rounds.steps import Told

        told = {self.of_look: Told("look", ["klepa__matters", "web_search"], True),
                self.small: Told("pick", ["klepa__pick"], False)}  # fmt: skip
        return told.get(message)

    def search(self, message, run_id, call, query, step):
        if message != self.of_look:
            return False
        self.asked.append((message, run_id, call, query, step))
        return self.says


def told(answer):
    """An answer of Core's without what every one has."""
    return {name: value for name, value in answer.items() if name not in ("boot_id", "seq")}


async def of_the_rounds(channel):
    """The adapter with a reader that has steps, and three jobs: a look, a small step and the clean step."""
    from helpers import reader_of

    adapter_server, adapter, conn, _ = channel
    peer = reader_of("shared", KEY)
    adapter_server.reader = reader = KindReader(peer, "look")
    searching(adapter_server, conn, "member")
    jobs = [job_message(conn, peer, number) for number in (1, 2, 3)]
    reader.steps = LookSteps(*jobs)
    adapter_server.turns.is_round = lambda message: message in jobs[:2]
    built = []
    for job in jobs[:2]:
        adapter_server.turns.preregister(f"job-{job}", adapter.boot_id, job)
        ids = {"session_key": f"agent:rounds:klepa-job:{job}"}
        built.append(told((await adapter.send("prompt_built", run_id=f"job-{job}", **ids))[1]))
    return adapter, conn, reader.steps, jobs, built


async def test_a_look_is_told_to_count_its_steps_and_no_other_run_is(channel):
    *_, (look, small) = await of_the_rounds(channel)
    assert look == {"ok": True, "instruction": "look", "tools_allow": ["klepa__matters", "web_search"],
                    "failure": "", "steps": True}  # fmt: skip
    assert small == {"ok": True, "instruction": "pick", "tools_allow": ["klepa__pick"], "failure": ""}


async def test_a_looks_search_is_answered_by_the_rounds_alone(channel):
    from klepa_core.host.websearch import REASONS

    adapter, conn, steps, (look, small, clean), _ = await of_the_rounds(channel)
    ask = lambda job, **more: adapter.send(  # noqa: E731
        "web_search", run_id=f"job-{job}", tool_call_id="call-1", query="tide tables", **more)  # fmt: skip
    assert told((await ask(look, step=2))[1]) == {"ok": True, "allow": True, "reason": ""}
    assert steps.asked == [(look, f"job-{look}", "call-1", "tide tables", 2)]
    steps.says = "choose"
    assert told((await ask(look))[1]) == {"ok": True, "allow": False, "reason": "choose"}
    assert steps.asked[-1][-1] is None  # of a plugin that counts nothing
    assert told((await ask(small, step=1))[1]) == {"ok": True, "allow": False, "reason": REASONS["off"]}
    assert told((await ask(clean, step=1))[1]) == {"ok": True, "allow": False, "reason": REASONS["off"]}
    assert logged(conn) == []


async def test_what_a_looks_search_found_is_given_to_the_rounds(channel):
    adapter, _, steps, (look, *_), _ = await of_the_rounds(channel)
    given = steps.found = []
    steps.found = lambda *found: given.append(found)
    assert told((await adapter.send("web_found", run_id=f"job-{look}", text="Open at 12:30"))[1]) == {"ok": True}
    assert told((await adapter.send("web_found", run_id="run-of-nobody", text="x"))[1]) == {"ok": True}
    assert given == [(look, f"job-{look}", "Open at 12:30"), (None, "run-of-nobody", "x")]
    assert told((await adapter.send("web_found", run_id=7, text="x"))[1]) == {"ok": False}


def either(built):
    tools = {"web_search", "klepa__module"} & set(built["tools_allow"])
    return bool(tools), any(part in built["instruction"] for part in ("## Web search", "## Modules"))


@pytest.mark.parametrize("judges", [False, True])  # a run of a watched page (#1125)
async def test_a_links_reader_gets_its_instruction_and_one_tool_while_the_reader_reads(channel, judges):
    """#737: on a session of its own on main, with no memory; its end is its lane's, whatever the peer's unit."""
    from helpers import reader_of
    from klepa_core.host.instruction import judge_instruction, link_instruction

    adapter_server, adapter, conn, _ = channel
    peer = reader_of("personal:member", KEY)
    adapter_server.reader = KindReader(peer, "extraction")
    message, ended = job_message(conn, peer), []
    links = SimpleNamespace(
        is_turn=lambda job: job == message,
        on_end=lambda job, ok: ended.append((job, ok)),
        judges=lambda job: judges and job == message,
    )
    adapter_server.links = links
    adapter_server.turns.is_link = links.is_turn
    adapter_server.turns.preregister(f"job-{message}", adapter.boot_id, message)
    ids = {"session_key": f"agent:main:klepa-link:{message}"}
    built = (await adapter.send("prompt_built", run_id=f"job-{message}", **ids))[1]
    own = judge_instruction() if judges else link_instruction(adapter_server.locale.code)
    assert built["instruction"] == own
    assert built["tools_allow"] == ["klepa__judge_lines" if judges else "klepa__link_text"]
    assert (await adapter.send("turn_start", run_id=f"job-{message}", **ids))[1]["outcome"] == "pass"
    await adapter.send("turn_end", run_id=f"job-{message}", **ids, success=False)  # no other attempt is waited for
    assert ended == [(message, False)]


@pytest.mark.parametrize("why", ["another session", "a page that is gone"])
async def test_a_job_nobody_is_behind_gets_no_tool(channel, why):
    """#737: a page's reader after Core's restart; its prompt was a person's, with all the tools."""
    from helpers import reader_of

    adapter_server, adapter, conn, _ = channel
    message = job_message(conn, reader_of("personal:member", KEY))
    adapter_server.turns.is_link = lambda job: why == "another session"
    adapter_server.turns.preregister(f"job-{message}", adapter.boot_id, message)
    ids = {"session_key": f"agent:main:klepa-{'job' if why == 'another session' else 'link'}:{message}"}
    built = (await adapter.send("prompt_built", run_id=f"job-{message}", **ids))[1]
    assert built["tools_allow"] == []
    assert (await adapter.send("turn_start", run_id=f"job-{message}", **ids))[1]["outcome"] == "block"


async def test_nobody_else_is_offered_search_or_modules(channel):
    """Only a person's own turn on their own agent: never a turn no person started, nor one on main."""
    from helpers import reader_of

    adapter_server, adapter, conn, _ = channel
    searching(adapter_server, conn, "member")
    having_modules(adapter_server, "member")
    asked = {
        "another-person": OWNER_IDS,
        "on-main": CHANNEL_IDS,
        "flush-1": FLUSH_IDS,
        REVIEW_RUN: REVIEW_IDS,
    }
    for run_id, ids in asked.items():
        assert either((await adapter.send("prompt_built", run_id=run_id, **ids))[1]) == (False, False), run_id
        assert (await search(adapter, run_id))["allow"] is False
    peer = reader_of("personal:member", KEY)
    message = job_message(conn, peer)
    adapter_server.turns.preregister(f"job-{message}", adapter.boot_id, message)
    ids = {"session_key": f"agent:main:klepa-job:{message}"}
    for kind in ("reading", "extraction", "week", "filing", "nudge", "arrange"):
        adapter_server.reader = KindReader(peer, kind)
        built = (await adapter.send("prompt_built", run_id=f"job-{message}", **ids))[1]
        assert either(built) == (False, False), kind
    adapter_server.voice = SimpleNamespace(is_turn=lambda host_message_id: host_message_id == message)
    ids = {**MEMBER_IDS, "session_key": f"agent:m1:klepa-say:{message}"}  # a reminder's words, on their own agent
    built = (await adapter.send("prompt_built", run_id=f"job-{message}", **ids))[1]
    assert "klepa__say_reminder" in built["tools_allow"]
    assert either(built) == (False, False)
    adapter_server.voice = None  # a job Core no longer knows is still no person's turn
    assert either((await adapter.send("prompt_built", run_id=f"job-{message}", **ids))[1]) == (False, False)
    others = {**MEMBER_IDS, "session_key": f"agent:m2:telegram:direct:{MEMBER}"}  # never on another's agent
    assert either((await adapter.send("prompt_built", run_id="run-9", **others))[1]) == (False, False)
    adapter_server.supervisor.probe_id, adapter_server.supervisor.probe_key = -1, "agent:m1:klepa-probe:0a1b2c3d4e5f"
    built = (await adapter.send("prompt_built", run_id="probe-1", session_key="agent:m1:klepa-probe:0a1b2c3d4e5f"))[1]
    assert either(built) == (False, False)
    assert logged(conn) == []


async def test_core_answers_for_each_query(channel):
    from klepa_core.host.websearch import REASONS

    adapter_server, adapter, conn, _ = channel
    searching(adapter_server, conn, "member")
    await adapter.send("prompt_built", run_id="run-1", **MEMBER_IDS)
    answer = await search(adapter, "run-1")
    assert (answer["ok"], answer["allow"], answer["reason"]) == (True, True, "")
    refused = await search(adapter, "run-1", "who has 5550199", "call-2")
    assert (refused["ok"], refused["allow"], refused["reason"]) == (True, False, REASONS["digits"])
    assert logged(conn) == [("member", "run-1", "tide tables", None), ("member", "run-1", None, "digits")]


async def test_a_used_up_month_is_told_with_its_end(channel):
    adapter_server, adapter, conn, _ = channel
    searching(adapter_server, conn, "member")
    adapter_server.searches.month = 1
    await adapter.send("prompt_built", run_id="run-1", **MEMBER_IDS)
    assert (await search(adapter, "run-1"))["allow"] is True
    refused = await search(adapter, "run-1", call="call-2")
    assert (refused["allow"], refused["reason"]) == (False, adapter_server.searches.reason("month_limit"))
    assert "{" not in refused["reason"]


@pytest.mark.parametrize("call", [None, "", 7, "c" * 300])
async def test_a_search_with_no_call_id_is_refused(channel, call):
    adapter_server, adapter, conn, _ = channel
    searching(adapter_server, conn, "member")
    await adapter.send("prompt_built", run_id="run-1", **MEMBER_IDS)
    assert (await search(adapter, "run-1", call=call))["allow"] is False
    assert logged(conn) == []


@pytest.mark.parametrize("success", [True, False])
async def test_a_run_core_did_not_offer_search_is_refused(channel, success):
    from klepa_core.host.websearch import REASONS

    adapter_server, adapter, conn, _ = channel
    searching(adapter_server, conn, "member")
    await adapter.send("prompt_built", run_id="run-owner", **OWNER_IDS)
    for run_id in ("replay-7", "run-1"):
        await adapter.send("prompt_built", run_id=run_id, **MEMBER_IDS)
        await adapter.send("turn_end", run_id=run_id, session_key=MEMBER_IDS["session_key"], success=success)
    for run_id in ("unknown", "run-owner", "replay-7", "run-1", None):
        answer = await search(adapter, run_id)
        assert (answer["allow"], answer["reason"]) == (False, REASONS["off"]), run_id
    assert logged(conn) == []


async def test_runs_that_never_end_are_forgotten_in_time(channel):
    adapter_server, adapter, conn, _ = channel
    searching(adapter_server, conn, "member")
    for number in range(201):
        await adapter.send("prompt_built", run_id=f"run-{number}", **MEMBER_IDS)
    assert (await search(adapter, "run-0"))["allow"] is False
    assert (await search(adapter, "run-1"))["allow"] is True


async def test_the_owner_hears_once_of_a_tab_that_stays_unbound(server, monkeypatch):
    """#718: not at a start or a stop of the channel, and not with every heartbeat."""
    adapter_server, adapter, *_ = server
    now = [1000.0]
    adapter_server.mono = lambda: now[0]
    adapter_server.alerts = FakeAlerts()
    runs = {"on": False}
    monkeypatch.setattr(adapter_server.supervisor, "may_release", lambda: runs["on"])

    async def beats(seconds, **fields):
        for _ in range(3):
            now[0] += seconds
            await adapter.send("heartbeat", **fields)

    await beats(TABS_GRACE_SECONDS, tabs="unavailable")  # the gate is not passed yet
    runs["on"] = True
    await beats(TABS_GRACE_SECONDS / 4, tabs="unavailable")
    await beats(TABS_GRACE_SECONDS)  # bound
    assert adapter_server.alerts.raised == []
    await beats(TABS_GRACE_SECONDS, tabs="no getSessionBindingService")
    await beats(TABS_GRACE_SECONDS, tabs="no getSessionBindingService")
    assert [name for name, *_ in adapter_server.alerts.raised] == ["tabs_unbound"]


# ---- #1255: reactions ----
class Seen:
    def __init__(self):
        self.members = {OWNER: "owner", MEMBER: "member"}
        self.taken, self.sent = [], []

    def take(self, *found):
        self.taken.append(found)
        return "kept"

    def answered(self, *facts, run, in_parts):
        self.sent.append((*facts, run, in_parts))


async def test_reactions_come_from_the_plugin_and_the_heartbeat_names_the_sessions(channel):
    adapter_server, adapter, conn, _ = channel
    assert "reactions" not in (await adapter.send("heartbeat"))[1]  # an install that reads none
    found = [{"chat": str(MEMBER), "message": "42", "user": str(MEMBER), "emoji": "x"}, {"chat": True}, 5]
    assert (await adapter.send("reactions", found=found))[1]["ok"] is True
    adapter_server.reactions = seen = Seen()
    sessions = (await adapter.send("heartbeat"))[1]["reactions"]
    assert sessions == [adapter_server.turns.agents.person_key(chat) for chat in (OWNER, MEMBER)]
    assert (await adapter.send("reactions", found=found))[1]["ok"] is True
    assert seen.taken == [(MEMBER, 42, MEMBER, "x"), (None, None, None, None)]
    assert [data["what"] for data in events_of(conn, "reaction")] == ["kept", "kept"]


async def test_an_answer_that_was_sent_is_known_by_its_message(channel):
    adapter_server, adapter, _, journal = channel
    adapter_server.reactions = seen = Seen()
    channel_row(adapter_server, journal, 1, 10, "hello")
    await channel_turn(adapter, "run-1", "hello")
    await adapter.send("turn_reply", run_id="run-1", error=False, one_message=True)
    await adapter.send("turn_sent", run_id="run-1", success=True, message_id="11", length=1600, in_parts=True)
    assert [facts[1:] for facts in seen.sent] == [(10, 11, 1600, "run-1", True)]


async def test_only_a_persons_own_turn_may_be_told_to_ask_about_bad_ones(channel):
    adapter_server, adapter, conn, _ = channel
    adapter_server.turns.agents = Agents({MEMBER: "m1", OWNER: "m2"})
    adapter_server.reactions = seen = Seen()
    seen.asking = lambda run, chat, person: f"\n\n## Reactions\n{run} {chat} {person}\n"
    built = (await adapter.send("prompt_built", run_id="run-1", **MEMBER_IDS))[1]
    asking = f"\n\n## Reactions\nrun-1 {MEMBER} member\n"
    assert built["instruction"] == instruction("en") + answer_now_part() + asking
    for run_id, ids in {"another": OWNER_IDS | {"sender_id": "5"}, "main": CHANNEL_IDS, REVIEW_RUN: REVIEW_IDS}.items():
        built = (await adapter.send("prompt_built", run_id=run_id, **ids))[1]
        assert "## Reactions" not in built.get("instruction", ""), run_id
    message = job_message(conn, MEMBER)  # a reminder's words, on their own agent
    adapter_server.turns.preregister(f"job-{message}", adapter.boot_id, message)
    adapter_server.voice = SimpleNamespace(is_turn=lambda host_message_id: host_message_id == message)
    ids = {**MEMBER_IDS, "session_key": f"agent:m1:klepa-say:{message}"}
    built = (await adapter.send("prompt_built", run_id=f"job-{message}", **ids))[1]
    assert "## Reactions" not in built["instruction"]


async def test_the_owner_hears_once_that_reactions_come_no_more(channel):
    adapter_server, adapter, *_ = channel
    adapter_server.alerts = FakeAlerts()
    await adapter.send("heartbeat", reactions="no peekSystemEventEntries")  # nobody asked for them
    adapter_server.reactions = Seen()
    await adapter.send("heartbeat")
    assert adapter_server.alerts.raised == []
    for _ in range(3):
        await adapter.send("heartbeat", reactions="no peekSystemEventEntries")
    assert [name for name, *_ in adapter_server.alerts.raised] == ["reactions_unseen"]


# ---- #635: modules ----
async def test_tools_allow_and_the_part_for_a_person_with_a_module(channel):
    from klepa_core.host.instruction import MEMBER_EXTRA, web_search_part

    adapter_server, adapter, conn, _ = channel
    having_modules(adapter_server, "member")
    built = (await adapter.send("prompt_built", run_id="run-1", **MEMBER_IDS))[1]
    assert built["tools_allow"] == [*TOOLS, *MEMBER_EXTRA, ANSWER_NOW, "klepa__module"]
    assert built["instruction"] == instruction("en") + answer_now_part() + "\n\n## Modules\nx"
    searching(adapter_server, conn, "member")
    built = (await adapter.send("prompt_built", run_id="run-2", **MEMBER_IDS))[1]
    assert built["tools_allow"] == [*TOOLS, *MEMBER_EXTRA, ANSWER_NOW, "web_search", "klepa__module"]
    assert built["instruction"] == instruction("en") + answer_now_part() + web_search_part() + "\n\n## Modules\nx"


async def test_a_person_without_one_has_neither(channel):
    adapter_server, adapter, _, _ = channel
    having_modules(adapter_server, "owner")
    built = (await adapter.send("prompt_built", run_id="run-1", **MEMBER_IDS))[1]
    assert either(built) == (False, False)
    assert built["instruction"] == instruction("en") + answer_now_part()


@pytest.mark.parametrize("error", [False, True])
async def test_outside_text_is_two_blocks_stub_first(server, short_dir, monkeypatch, error):
    from klepa_core.host.tools import Outside

    adapter_server, _, conn, _ = server

    async def answered_so():
        return Outside("[klepa module] demo_look", "what a stranger wrote", error=error)

    monkeypatch.setattr(adapter_server.tools, "call", lambda name, arguments: answered_so())
    status, answer = await post_tool(short_dir, {"name": "module", "arguments": {}})
    assert status == 200
    assert answer == {
        "isError": error,
        "content": [
            {"type": "text", "text": "[klepa module] demo_look"},
            {"type": "text", "text": "what a stranger wrote"},
        ],
    }
    kept = "".join(str(tuple(row)) for row in conn.execute("SELECT * FROM event_log"))
    assert "tool_called" in kept
    assert "stranger" not in kept


async def test_a_page_of_a_mails_paper_goes_stub_first(server, short_dir, monkeypatch):
    from klepa_core.host.tools import Picture

    adapter_server, _, _, _ = server

    async def shown(stub):
        return Picture({"page": 1}, b"jpeg", stub=stub)

    kinds = []
    for stub in ("[klepa module] mail_page", None):
        monkeypatch.setattr(adapter_server.tools, "call", lambda name, arguments, stub=stub: shown(stub))
        _, answer = await post_tool(short_dir, {"name": "view_page", "arguments": {}})
        kinds.append([one.get("text", one["type"]) for one in answer["content"]])
    assert kinds == [["[klepa module] mail_page", '{"page": 1}', "image"], ['{"page": 1}', "image"]]


# ---- the account's usage limit is used up (#1164) --------------------------------------------------------------------
async def test_a_turn_that_meets_the_used_up_limit_keeps_its_message(channel):
    adapter_server, adapter, conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    assert (await channel_turn(adapter, "run-1", "hi"))["outcome"] == "pass"
    ended = {"run_id": "run-1", "success": False, "attempt": 1, "error_kind": "rate_limit", "limit_seconds": 4440}
    await adapter.send("turn_end", **ended)
    assert adapter_server.supervisor.limit.on is False  # OpenClaw may make another attempt
    _, answer = await adapter.send("turn_refused", run_id="run-1", limit_seconds=4440)
    assert answer["again"] is True  # no words of failure leave
    assert adapter_server.supervisor.limit.on is True
    assert not answered(conn, row)
    assert adapter_server.alerts.raised == []  # the owner reads of the limit, and of no failed turn
    row = channel_row(adapter_server, journal, 2, 11, "are you there?")
    blocked = await channel_turn(adapter, "run-2", "are you there?")
    assert (blocked["outcome"], blocked["message"], blocked["internal"]) == ("block", "", True)
    assert not answered(conn, row)
    assert conn.execute("SELECT succeeded FROM host_run WHERE run_id = 'run-2'").fetchone()[0] == 0


async def test_a_second_run_that_meets_the_limit_again_is_told_as_failed(channel):
    adapter_server, adapter, _conn, journal = channel
    row = channel_row(adapter_server, journal, 1, 10, "hi")
    adapter_server.turns.preregister(f"replay-{row}-again", adapter.boot_id, row)
    _, answer = await adapter.send("turn_refused", run_id=f"replay-{row}-again", limit_seconds=0)
    assert answer["again"] is False
    assert adapter_server.supervisor.limit.on is True


async def test_a_background_job_that_meets_the_limit_says_so_for_everybody(channel):
    adapter_server, adapter, _conn, _ = channel
    end = {"run_id": "job-1", "success": False, "error_kind": "rate_limit", "limit_seconds": 0}
    await adapter.send("turn_end", **end)
    assert adapter_server.supervisor.limit.on is True
    adapter_server.supervisor.limit.used_up(3600)
    await adapter.send("turn_end", run_id="job-2", success=True)
    assert adapter_server.supervisor.limit.due() is True  # something got through: it is looked at now


@pytest.mark.parametrize(("seconds", "used_up"), [(60, False), (4440, True), (0, True)])
async def test_a_limit_told_of_an_attempt_is_as_old_as_the_attempt(channel, seconds, used_up):
    """Core waits two minutes for another attempt: a limit that is back by then is not used up once more."""
    adapter_server, adapter, _, journal = channel
    channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    now = [1000.0]
    adapter_server.mono = lambda: now[0]
    end = {"run_id": "run-1", "success": False, "attempt": 1, "error_kind": "rate_limit", "limit_seconds": seconds}
    await adapter.send("turn_end", **end)
    now[0] += ATTEMPT_SECONDS
    adapter_server.settle_attempts()
    limit = adapter_server.supervisor.limit
    assert limit.on is used_up
    if seconds == 4440:
        assert limit.until - limit.since == pytest.approx(4440 - ATTEMPT_SECONDS + 60, abs=1)


@pytest.mark.parametrize("seconds", [-1, 10**9, True, "60", None, 1.5])
async def test_an_end_of_the_limit_of_another_form_says_nothing(channel, seconds):
    adapter_server, adapter, _, _ = channel
    await adapter.send("turn_end", run_id="job-1", success=False, error_kind="rate_limit", limit_seconds=seconds)
    assert adapter_server.supervisor.limit.on is False


# ---- #1174: what a module told is new counts as told only with the model's own answer in the chat ----


def telling(adapter_server, now):
    told = []
    adapter_server.modules = SimpleNamespace(
        store=SimpleNamespace(told=lambda run, at: told.append((run, at))), linking=None
    )
    adapter_server.turns.clock = lambda: now[0]
    return told


@pytest.mark.parametrize("run", ["run-1", "replay-1"])
async def test_an_answer_that_arrived_was_told(server, run):
    adapter_server, adapter, _, journal = server
    now = [1000.0]
    told = telling(adapter_server, now)
    channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, run, "hi")
    await adapter.turn_reply(run)
    assert told == []
    now[0] += 5
    await adapter.send("turn_sent", run_id=run, success=True)
    assert told == [(run, 1000.0)]


async def test_told_too_when_the_two_reports_come_the_other_way_round(server):
    adapter_server, adapter, _, journal = server
    told = telling(adapter_server, [1000.0])
    channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    await adapter.send("turn_sent", run_id="run-1", success=True)
    assert told == []
    await adapter.turn_reply("run-1")
    assert told == [("run-1", 1000.0)]


async def test_one_moment_that_arrived_is_not_the_answer_to_come(server):
    adapter_server, adapter, _, journal = server
    now = [1000.0]
    told = telling(adapter_server, now)
    channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    await adapter.turn_reply("run-1")
    await adapter.send("turn_sent", run_id="run-1", success=True)
    now[0] += 9
    await adapter.turn_reply("run-1")  # let out, and not in the chat yet
    assert told == [("run-1", 1000.0)]


@pytest.mark.parametrize(
    ("error", "sent"),
    [(False, {"success": False}), (True, {"success": True}), (False, {"success": True, "other": True})],
)
async def test_what_was_not_told(server, error, sent):
    adapter_server, adapter, _, journal = server
    told = telling(adapter_server, [1000.0])
    channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    await adapter.turn_reply("run-1", error=error, **({"error_kind": "other"} if error else {}))
    await adapter.send("turn_sent", run_id="run-1", **sent)
    assert told == []


async def test_each_word_that_it_arrived_is_of_its_own_reply(server):
    """The word of "one moment" may come when the answer is let out already, and is not in the chat."""
    adapter_server, adapter, _, journal = server
    now = [1000.0]
    told = telling(adapter_server, now)
    channel_row(adapter_server, journal, 1, 10, "hi")
    await channel_turn(adapter, "run-1", "hi")
    await adapter.turn_reply("run-1")
    now[0] += 9
    await adapter.turn_reply("run-1")
    await adapter.send("turn_sent", run_id="run-1", success=True)
    assert told == [("run-1", 1000.0)]
    await adapter.send("turn_sent", run_id="run-1", success=True)
    assert told[-1] == ("run-1", 1009.0)
