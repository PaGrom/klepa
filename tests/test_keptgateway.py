"""What a live test may leave to the next one (tests/keptgateway.py), as far as no gateway is needed for it."""

import asyncio
import contextlib
import os
import shlex
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import conftest
import keptgateway
import test_gateway_live
from helpers import MEMBER, OWNER
from klepa_core import db
from klepa_core.host import gateway as gw
from klepa_core.host import reference, standins, workspaces
from klepa_core.host import runtime as rt


async def test_two_gateways_start_at_once_and_a_third_waits(tmp_path):
    """#359: a turn ends with the start, or with the block, and the next one goes."""
    begun = []

    async def third():
        async with keptgateway.turn_to_start(tmp_path):
            begun.append("third")

    async with keptgateway.turn_to_start(tmp_path) as over, keptgateway.turn_to_start(tmp_path):
        waiting = asyncio.create_task(third())
        await asyncio.sleep(0.1)
        assert begun == []
        over()
        await asyncio.wait_for(waiting, 10)
        assert begun == ["third"]
    async with keptgateway.turn_to_start(tmp_path), keptgateway.turn_to_start(tmp_path):
        pass  # both turns are free again


class Server:
    def __init__(self):
        self.port, self.tests = None, 0

    async def move(self, port):
        self.port = port

    def later(self, tests):
        self.tests = tests


async def test_the_next_test_finds_nothing_of_the_last_one(tmp_path):
    data, documents, outside = tmp_path / "data", tmp_path / "documents", tmp_path / "outside"
    for folder in (data / "keys", data / "host/state/media/inbound", data / "incoming", documents / "2026", outside):
        folder.mkdir(parents=True)
    for file in (data / "keys/adapter.key", data / "host/openclaw.json", outside / "theirs"):
        file.write_text("stays")
    (data / "keys/modules/demo").mkdir(parents=True)
    for file in (
        data / "keys/modules/demo/member.json",
        data / "core.db",
        data / "incoming/a.pdf",
        data / "host/state/media/inbound/b.jpg",
        documents / "c",
    ):
        file.write_text("goes")
    (data / "link").symlink_to(outside)
    paths = {"data_dir": data, "documents_dir": documents, "token_file": data / "t", "service_token_file": data / "s"}
    ports = {"telegram": 1, "service": 2, "model": 3}
    kept = keptgateway.KeptGateway("label", paths, None, tmp_path, ports, tests=2)
    install, telegram, service, model = {"tmp": tmp_path}, Server(), Server(), Server()
    await keptgateway.move_in(kept, install, telegram, service, model)
    left = {str(path.relative_to(tmp_path)) for path in tmp_path.rglob("*") if path.is_file()}
    assert left == {"data/keys/adapter.key", "data/host/openclaw.json", "outside/theirs"}  # a link is not followed
    assert install["data_dir"] == data
    assert (telegram.port, service.port, model.port, telegram.tests) == (1, 2, 3, 2)


def test_the_members_keep_their_agents_and_the_numbers_go_on(core_db, tmp_path):
    cfg, conn, _ = core_db
    first = standins.assign(conn, cfg.members)
    masks = [tuple(row) for row in conn.execute("SELECT person_id, k, assigned_at FROM member_mask")]
    fresh = tmp_path / "fresh.db"
    new = db.connect(fresh)
    db.migrate(new)
    keptgateway.restore_agents(keptgateway.KeptGateway("l", {}, None, Path(), {}, tests=3, masks=masks), fresh)
    assert standins.assign(new, cfg.members, taken={1, 2}) == first  # the folders on the disk would push them on
    new.execute(
        "INSERT INTO host_message(kind, chat_id, message_id, sender_id, date, created_at) "
        "VALUES ('text', 1, 1, 1, 1, 1)"
    )
    assert new.execute("SELECT id FROM host_message").fetchone()[0] == 30_001  # OpenClaw runs `job-1` once


async def test_a_gateway_is_kept_only_after_a_test_that_left_nothing(core_db, monkeypatch):
    cfg, conn, _ = core_db
    monkeypatch.setattr(keptgateway, "SETTLE_SECONDS", 0.6)
    monkeypatch.setattr(keptgateway, "QUIET_SECONDS", 0.2)
    cfg = SimpleNamespace(core_db_path=Path(conn.execute("PRAGMA database_list").fetchone()[2]))
    core = asyncio.get_running_loop().create_future()
    live = SimpleNamespace(cfg=cfg, core=core, state=lambda: "RUNNING")
    model = SimpleNamespace(busy=0, failed=0)
    assert await keptgateway.quiet(live, model)
    model.failed = 1  # OpenClaw keeps away from a provider that refused it: the next test met that
    assert not await keptgateway.quiet(live, model)
    model.failed, model.busy = 0, 1
    assert not await keptgateway.quiet(live, model)
    model.busy = 0
    live.state = lambda: "STOPPED"
    assert not await keptgateway.quiet(live, model)
    live.state = lambda: "RUNNING"
    conn.execute(
        "INSERT INTO host_message(kind, chat_id, message_id, sender_id, date, created_at) "
        "VALUES ('text', ?, 1, ?, 1, 1)",
        (MEMBER, OWNER),
    )
    assert not await keptgateway.quiet(live, model)  # a turn is open
    conn.execute("UPDATE host_message SET answered_at = 1")
    assert await keptgateway.quiet(live, model)
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("locked")))
    assert not await keptgateway.quiet(live, model)  # not known is not quiet


class Sessions:
    """The gateway's sessions, as far as the emptying calls them."""

    def __init__(self, *keys, owners=(), comes_back=None, refuses=None):
        self.refuses = refuses
        self.keys, self.owners, self.comes_back, self.changes = list(keys), owners, comes_back, []

    def __call__(self, method, params, seconds):
        key = params.get("key")
        if method == self.refuses:
            raise rt.HostRuntimeError("refused")
        if method == "sessions.list":
            made = {"createdActor": {"identity": {"type": "profile"}}}
            rows = [{"key": each, "sessionId": "s"} | (made if each in self.owners else {}) for each in self.keys]
            return {"sessions": rows}
        self.changes.append((method, key))
        if method == "sessions.delete":
            self.keys.remove(key)
            if self.comes_back == key:
                self.keys.append(key)
        return {"ok": True}


def test_a_chat_is_reset_and_every_other_session_deleted(tmp_path):
    """#766: a chat deleted and made again is the gateway owner's, and its tools change their names: the next test's
    model did not find the search."""
    layout = SimpleNamespace(host_dir=tmp_path)
    chat, tab, job = "agent:m2:telegram:direct:2", "agent:m2:telegram:direct:2:thread:2:7", "agent:main:klepa-job:4"
    gateway = Sessions(chat, tab, job, "agent:main:main")
    assert keptgateway._emptied(gateway, layout) is None
    assert gateway.changes == [("sessions.reset", chat), ("sessions.reset", tab), ("sessions.delete", job)]
    assert keptgateway._emptied(Sessions(chat, owners=[chat]), layout) == "a chat is the gateway owner's"
    assert keptgateway._emptied(Sessions(job, comes_back=job), layout) == "a session came back"
    assert "did not answer" in keptgateway._emptied(lambda *args: {}, layout)
    for method in ("sessions.reset", "sessions.delete"):
        assert keptgateway._emptied(Sessions(chat, job, refuses=method), layout) is not None


async def test_what_openclaw_has_not_ended_or_sent_keeps_no_gateway(tmp_path, monkeypatch):
    layout = SimpleNamespace(state_dir=tmp_path)
    monkeypatch.setattr(reference, "layout_of", lambda cfg: layout)
    monkeypatch.setattr(keptgateway.core_app, "_session_call", lambda cfg: None)
    monkeypatch.setattr(keptgateway, "_emptied", lambda call, layout: None)
    model = SimpleNamespace(busy=0)
    assert not await keptgateway.emptied(None, model)  # no store to read: not known, and the test does not fail
    (tmp_path / "state").mkdir()
    with contextlib.closing(sqlite3.connect(tmp_path / "state/openclaw.sqlite", isolation_level=None)) as conn:
        conn.execute("CREATE TABLE channel_ingress_events(channel_id, status)")
        conn.execute("CREATE TABLE delivery_queue_entries(status)")
        conn.execute("INSERT INTO channel_ingress_events VALUES ('telegram', 'completed')")
        conn.execute("INSERT INTO delivery_queue_entries VALUES ('failed')")
        assert await keptgateway.emptied(None, model)
        model.busy = 1
        assert not await keptgateway.emptied(None, model)
        model.busy = 0
        conn.execute("INSERT INTO delivery_queue_entries VALUES ('pending')")
        assert not await keptgateway.emptied(None, model)
        conn.execute("DELETE FROM delivery_queue_entries")
        conn.execute("UPDATE channel_ingress_events SET status = 'claimed'")
        assert not await keptgateway.emptied(None, model)


def test_telling_never_takes_the_failures_place(capsys):
    keptgateway.tell(SimpleNamespace(cfg=None), SimpleNamespace(crashes=[]))
    assert "cannot be told" in capsys.readouterr().out
    with keptgateway.telling_the_stop(None, True):
        pass
    assert "cannot be told" in capsys.readouterr().out


def test_a_failed_test_tells_of_the_delivery_queue_and_of_the_gateways_stop(tmp_path, monkeypatch, capsys):
    log = tmp_path / "gateway.log"
    log.write_text('{"0": "before the stop"}\n')
    layout = SimpleNamespace(state_dir=tmp_path, gateway_log=log)
    monkeypatch.setattr(reference, "layout_of", lambda cfg: layout)
    monkeypatch.setattr(keptgateway, "query", lambda *args: [])
    (tmp_path / "state").mkdir()
    with contextlib.closing(sqlite3.connect(tmp_path / "state/openclaw.sqlite", isolation_level=None)) as conn:
        conn.execute(
            "CREATE TABLE delivery_queue_entries(id, status, recovery_state, retry_count, enqueued_at, "
            "last_attempt_at, updated_at, entry_json)"
        )
        conn.execute("INSERT INTO delivery_queue_entries VALUES ('e1', 'pending', NULL, 1, 5, 6, 7, 'THE TEXT')")
    keptgateway.tell(SimpleNamespace(cfg=None), SimpleNamespace(crashes=[]))
    out = capsys.readouterr().out
    assert "before the stop" in out
    assert "delivery queue: e1 pending None 1 5 6 7" in out
    assert "THE TEXT" not in out
    for failed in (True, False):
        with keptgateway.telling_the_stop(None, failed), log.open("a") as more:
            more.write('{"0": "recovery is still pending"}\n')
        out = capsys.readouterr().out
        assert ("still pending" in out) is failed
        assert "before the stop" not in out

    def stop():
        log.write_text(log.read_text() + '{"0": "the stop itself fails"}\n')
        raise TimeoutError

    with pytest.raises(TimeoutError), keptgateway.telling_the_stop(None, False):
        stop()
    assert "the stop itself fails" in capsys.readouterr().out


def test_half_of_the_workers_take_the_tests_with_a_gateway_of_their_own():
    """Every test is given out once, whoever asks: those that take a kept gateway from the front, the rest from the
    end."""
    given = {}

    def worker(name):
        def send(tests):
            given.setdefault(name, []).extend(tests)

        node = Mock(send_runtest_some=send)  # a dict's key
        node.gateway.id = name
        return node

    order = keptgateway.FromBothEnds.__new__(keptgateway.FromBothEnds)
    first, second = worker("gw0"), worker("gw1")
    order.pending, order.node2pending = list(range(10)), {first: [], second: []}
    for node, count in ((first, 2), (second, 3), (first, 2), (second, 9)):
        order._send_tests(node, count)
    assert given == {"gw0": [0, 1, 2, 3], "gw1": [9, 8, 7, 6, 5, 4]}
    assert order.pending == []


def test_the_live_suite_is_dealt_from_both_ends_with_the_repos_own_settings(pytestconfig, monkeypatch):
    """`pytest -n 4 tests/test_gateway_live.py` as CONTRIBUTING.md has it: pyproject.toml chooses worksteal."""
    words = shlex.split(" ".join(pytestconfig.getini("addopts")))
    dist = words[words.index("--dist") + 1]
    config = Mock()
    config.getvalue.side_effect = lambda name: {"dist": dist, "tx": ["popen"] * 4}.get(name)
    monkeypatch.setenv("KLEPA_TEST_RUNTIME", "/somewhere")
    order = conftest.pytest_xdist_make_scheduler(config, None)
    assert isinstance(order, keptgateway.FromBothEnds)
    assert order.maxschedchunk == 2
    monkeypatch.delenv("KLEPA_TEST_RUNTIME")
    assert conftest.pytest_xdist_make_scheduler(config, None) is None  # the plain suite keeps xdist's own


def test_the_tests_that_may_take_a_kept_gateway_come_first():
    async def own(stand):
        """Its stand has no such word."""

    async def takes(stand):
        stand(kept=True)

    items = [
        SimpleNamespace(path=Path(name), function=function)
        for name, function in (
            ("test_db.py", takes),
            ("test_gateway_live.py", own),
            ("test_gateway_live.py", takes),
            ("test_modules_live.py", takes),
        )
    ]
    assert keptgateway.in_order(items) == [items[2], items[3], items[0], items[1]]


def test_the_notes_go_and_are_searched_for_until_the_index_has_lost_them(tmp_path, monkeypatch):
    monkeypatch.setattr(keptgateway, "SETTLE_SECONDS", 0.0)
    monkeypatch.setattr(keptgateway.time, "sleep", lambda seconds: None)
    layout = SimpleNamespace(host_dir=tmp_path)
    asked = []

    def noted():
        (tmp_path / "workspace-m1/memory").mkdir(parents=True, exist_ok=True)
        (tmp_path / "workspace-m1/memory/2026-12-01.md").write_bytes(b"- plums\n- the last \xff line\n")
        (tmp_path / "workspace-m1/MEMORY.md").write_text("")
        workspaces._seen(tmp_path / "workspace-m1").touch()  # Core's mark: without the notes, a loss to tell (#969)

    def index(*answers):
        left = list(answers)

        def call(method, params, seconds):
            asked.append((method, params["agentId"], params["query"]))
            return left.pop(0) if len(left) > 1 else left[0]

        return call

    noted()
    assert keptgateway._notes_gone(index({"results": []}), layout)
    assert asked == [("memory.search", "m1", "- the last \ufffd line")]
    assert [path for path in tmp_path.rglob("*") if path.is_file()] == []
    (tmp_path / "workspace-m1/memory").rmdir()
    (tmp_path / "workspace-m1/MEMORY.md").write_text("- plums\n")
    assert keptgateway._notes_gone(index({"results": []}), layout)
    assert [path.name for path in (tmp_path / "workspace-m1").iterdir()] == ["memory"]  # empty, it would count as lost
    (tmp_path / "workspace-m1/memory").rmdir()
    workspaces._seen(tmp_path / "workspace-m1").touch()  # a test deleted the last note itself
    assert keptgateway._notes_gone(index({"results": []}), layout)
    assert sorted(path.name for path in tmp_path.rglob("*")) == ["memory", "workspace-m1"]
    for still in ({"results": [{"text": "- plums"}]}, {"results": [], "stale": True}):
        noted()
        assert not keptgateway._notes_gone(index(still), layout)
    monkeypatch.setattr(keptgateway, "SETTLE_SECONDS", 60.0)
    noted()
    assert keptgateway._notes_gone(index({"results": [{"text": "- plums"}]}, {"results": []}), layout)


def test_the_table_of_a_live_run():
    lines = keptgateway.table(
        [
            ("quick", 10.0, {"kept": True, "start": 6.0, "test": 3.0, "end": 1.0, "to the model": [0.4]}),
            ("slow", 60.0, {"kept": False, "turn": 20.0, "test": 40.0, "left": "the model failed", "to the model": []}),
        ]
    )
    assert [line.split() for line in lines[:2]] == [
        ["all", "turn", "prepare", "start", "test", "end"],
        ["70", "20", "0", "6", "43", "1", "of", "all", "workers"],
    ]
    assert lines[2].endswith("own   slow  (left none: the model failed)")
    assert lines[3].endswith("kept  quick")
    assert "(1 texts)" in lines[4]


def test_a_damaged_store_costs_only_its_numbers_in_the_table(tmp_path):
    (tmp_path / "core.db").write_bytes(b"no database at all, and longer than its head would be" * 9)
    keptgateway.split_start(SimpleNamespace(core_db_path=tmp_path / "core.db"), 0.0)
    assert "start" not in keptgateway.SPENT


STARTS = """
import pathlib
import keptgateway

async def start(name, text, times):
    tried = pathlib.Path(__file__).with_name(name)
    tried.write_text(tried.read_text() + "x" if tried.exists() else "x")
    if len(tried.read_text()) <= times:
        raise keptgateway.NotUp(text)

async def test_slow_once():
    await start("slow", "the start was SLOW", 1)

async def test_never_up():
    await start("never", "the start was SLOW", 9)

async def test_wrong():
    await start("wrong", "", 0)
    assert False, "of its own"
"""


@pytest.mark.parametrize("path", [os.environ["PATH"], "/nowhere"], ids=["here", "without launchctl"])
def test_a_live_test_whose_gateway_did_not_come_up_runs_once_more(tmp_path, path):
    """#834: on a busy Mac eight live tests failed before any check of their own. A test's own failure is never run
    again, and the last line of the run counts what was."""
    (tmp_path / "test_starts.py").write_text(STARTS)
    tests = Path(__file__).parent
    env = os.environ | {"KLEPA_TEST_RUNTIME": "/nowhere", "PYTHONPATH": str(tests)}
    env = {name: value for name, value in env.items() if not name.startswith(("PYTEST_", "KLEPA_TEST_PROCESSORS"))}
    argv = ["-m", "pytest", "-c", str(tests.parent / "pyproject.toml"), "--rootdir", str(tmp_path), "-p", "conftest"]
    argv += ["-p", "no:cacheprovider", "-n", "2", str(tmp_path)]
    env["PATH"] = path
    done = subprocess.run([sys.executable, *argv], env=env, cwd=tmp_path, capture_output=True, text=True, timeout=120)
    assert "2 failed, 1 passed, 2 started again" in done.stdout.splitlines()[-1], done.stdout + done.stderr
    assert "test_slow_once: the start was SLOW" in done.stdout
    assert [len((tmp_path / name).read_text()) for name in ("slow", "never", "wrong")] == [2, 2, 1]


async def test_only_a_start_that_ran_out_of_time_is_called_slow(monkeypatch):
    monkeypatch.setattr(test_gateway_live, "START_SECONDS", 0.2)
    monkeypatch.setattr(test_gateway_live, "events", lambda cfg: [])
    running = asyncio.get_running_loop().create_future()
    ended = asyncio.get_running_loop().create_future()
    ended.set_result(None)

    async def start(*states, core=running, runs=1, last_exit=None, kept=False):
        monkeypatch.setitem(keptgateway.SPENT, "kept", kept)
        rows = [{"state": state, "reason": reason} for state, reason in states]
        live = SimpleNamespace(
            cfg=None,
            core=core,
            agent=lambda: gw.AgentState(loaded=True, last_exit=last_exit, runs=runs),
            states=lambda: rows,
            state=lambda: rows[-1]["state"] if rows else None,
        )
        with pytest.raises(AssertionError) as raised:
            await test_gateway_live.channel_open(live)
        return isinstance(raised.value, keptgateway.NotUp)

    assert await start()
    assert await start(("STARTING", None))
    assert await start(("STOPPED", "no_heartbeat"))
    assert not await start(("STOPPED", "probe_refused"))
    assert not await start(("STOPPED", "model_auth"), ("STARTING", "repair"))  # Core tries a second time by itself
    assert not await start(("STARTING", None), core=ended)
    assert not await start(("STARTING", None), ("RUNNING", None))  # it was up, and the channel stayed closed
    assert not await start(("STARTING", None), ("RUNNING", None), ("HOLD", "silent"))
    assert not await start(("STOPPED", "no_heartbeat"), runs=2)  # launchd brought it back: it died on the way
    assert not await start(("STARTING", None), last_exit=0)  # it ended by itself, and launchd leaves it
    assert await start(("STOPPED", "no_heartbeat"), last_exit=0)  # Core ended that one
    assert await start(("STARTING", None), runs=2, kept=True)  # what a kept one had before is no death


@pytest.mark.parametrize(
    ("runs", "kept", "dead"),
    [
        ([], False, False),
        ([0, 1, 1], False, False),
        ([0, 1, 2], False, True),
        ([2], False, True),
        ([1, 1, 2], True, True),
        ([3, 3], True, False),
        ([3, 0, 1], True, False),  # Core loaded it anew for another config
        ([3, 1, 2], True, True),
        ([3, 0, 2], True, True),
    ],
)
def test_a_gateway_that_died_on_the_way_is_seen_by_launchds_count(runs, kept, dead):
    assert test_gateway_live.died([(count, False) for count in runs], kept) is dead
