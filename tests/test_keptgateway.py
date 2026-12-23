"""What a live test may leave to the next one (tests/keptgateway.py), as far as no gateway is needed for it."""

import asyncio
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import keptgateway
from helpers import MEMBER, OWNER
from klepa_core import db
from klepa_core.host import standins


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
    for file in (data / "core.db", data / "incoming/a.pdf", data / "host/state/media/inbound/b.jpg", documents / "c"):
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

    def __init__(self, *keys, owners=(), comes_back=None):
        self.keys, self.owners, self.comes_back, self.changes = list(keys), owners, comes_back, []

    def __call__(self, method, params, seconds):
        key = params.get("key")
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
