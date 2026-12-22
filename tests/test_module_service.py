"""Core with modules (#635): what it ends at its start, what it runs, and what it leaves behind when it stops."""

import json
import subprocess
import time
from types import SimpleNamespace

import pytest

from channelcore import ChannelCore
from klepa_core import app, db
from klepa_core.events import EventLog
from klepa_core.modules.bundle import pinned, read_bundle
from klepa_core.modules.store import CALL_LOG_SECONDS, RUNNING, ModuleStore
from klepa_core.processing.sandbox import sandbox_available
from modules_kit import serving, write_bundle

LOOK = {
    "name": "look",
    "description": "Looks.",
    "inputSchema": {"type": "object", "properties": {"place": {"type": "string"}}, "required": ["place"]},
}


@pytest.mark.skipif(not sandbox_available(), reason="sandbox-exec exists on macOS only")
async def test_core_with_a_module_starts_and_stops_its_processes(fake_tg, channel_config, monkeypatch, tmp_path):
    cfg = channel_config()
    app.init_layout(cfg)
    conn = db.connect(cfg.core_db_path)
    try:
        store = ModuleStore(conn, cfg.modules_dir, cfg.module_keys_dir)
        code = serving("""
            def call(name, args, id):
                return text(str(os.getpid()))
        """)
        bundle = read_bundle(
            write_bundle(
                tmp_path / "source", change=[('class = "query"', 'class = "read"')], files={"server.py": code}
            ),
            forbidden_hosts=(),
        )
        store.stage([bundle])
        store.install([(bundle, pinned(bundle, [LOOK]))], ["member"])
    finally:
        conn.close()
    left = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)  # a killed Core's
    (cfg.modules_dir / RUNNING / str(left.pid)).write_text(str(time.time()))
    parts = []
    real = app._host
    monkeypatch.setattr(app, "_host", lambda *args: parts.append(real(*args)) or parts[0])
    try:
        async with ChannelCore(cfg, monkeypatch, fake_tg):
            assert left.wait(5) != 0
            assert "demo_look" in parts[0].adapter.modules.part("member")
            answer = await parts[0].tools.modules.call("member", "run-1", "demo_look", json.dumps({"place": "x"}))
            pid = int(answer.text.splitlines()[-1])
            assert subprocess.run(["/bin/ps", "-p", str(pid)], capture_output=True).returncode == 0
        assert subprocess.run(["/bin/ps", "-p", str(pid)], capture_output=True).returncode != 0
        assert list((cfg.modules_dir / RUNNING).iterdir()) == []
    finally:
        left.kill()


def test_the_parts_of_modules_know_each_other(core_db):
    cfg, conn, _ = core_db
    host = SimpleNamespace(tools=SimpleNamespace(), adapter=SimpleNamespace(masks=SimpleNamespace(table=lambda: None)))
    bot = SimpleNamespace(on_module=None, conn=conn)
    loops = dict(app._modules(cfg, conn, host, bot, None, EventLog(conn)))
    hub = host.tools.modules
    assert host.adapter.modules is hub
    assert loops["modules"] == hub.run
    desk = loops["module_desk"].__self__
    assert loops["module_desk"] == desk.run
    assert bot.on_module == desk.pressed
    assert desk.on_drop == hub.drop
    assert desk.store is hub.store
    # with no service bot there is nobody to ask, and what is installed runs
    assert [name for name, _ in app._modules(cfg, conn, host, None, None, EventLog(conn))] == ["modules"]


async def test_old_calls_go_with_the_days_retention(core_db):
    """And go even when the voice notes' removal fails."""
    cfg, conn, _ = core_db
    for days_ago in (31, 1):
        clock = time.time() - days_ago * 86_400
        store = ModuleStore(conn, cfg.modules_dir, cfg.module_keys_dir, clock=lambda now=clock: now)
        store.log("demo", "member", f"run-{days_ago}", "look", "read", {}, "ok", 1)
    assert CALL_LOG_SECONDS == 30 * 86_400
    with pytest.raises(AttributeError):  # a store without its folder
        await app._voice_retention(cfg, SimpleNamespace(conn=conn, events=EventLog(conn)), None, "2026-01-01")
    assert [row[0] for row in conn.execute("SELECT run_id FROM module_call")] == ["run-1"]
