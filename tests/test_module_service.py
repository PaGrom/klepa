"""Core with modules (#635): what it ends at its start, what it runs, and what it leaves behind when it stops."""

import dataclasses
import json
import subprocess
import time
from types import SimpleNamespace

import pytest

from channelcore import ChannelCore
from helpers import MEMBER, OWNER, STRANGER, wait_until
from klepa_core import app, db
from klepa_core.events import EventLog
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.host.messages import OwnMessages
from klepa_core.modules.bundle import pinned, read_bundle
from klepa_core.modules.desk import forbidden_hosts
from klepa_core.modules.store import CALL_LOG_SECONDS, RUNNING, ModuleStore
from klepa_core.processing.sandbox import sandbox_available
from modules_kit import CONNECT, serving, write_bundle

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


@pytest.mark.skipif(not sandbox_available(), reason="sandbox-exec exists on macOS only")
async def test_a_person_links_an_account_with_core_running(fake_tg, channel_config, monkeypatch, tmp_path, caplog):
    cfg = channel_config()
    app.init_layout(cfg)
    password = "abcd efgh ijkl mnop"
    code = serving("""
        TOOLS = [*TOOLS, {"name": "check"}]

        def call(name, args, id):
            if name == "check":
                right = os.environ["KLEPA_APP_PASSWORD"][:4] == "abcd"
                return text("" if right else "no", isError=not right)
            return text("mail of " + os.environ["KLEPA_ADDRESS"])
    """)
    source = write_bundle(
        tmp_path / "source", change=[('class = "query"', 'class = "read"')], add=CONNECT, files={"server.py": code}
    )
    bundle = read_bundle(source, forbidden_hosts=())
    conn = db.connect(cfg.core_db_path)
    try:
        store = ModuleStore(conn, cfg.modules_dir, cfg.module_keys_dir)
        store.stage([bundle])
        store.install([(bundle, pinned(bundle, [LOOK, {"name": "check"}]))], ["member"])
    finally:
        conn.close()
    parts = []
    real = app._host
    monkeypatch.setattr(app, "_host", lambda *args: parts.append(real(*args)) or parts[0])
    async with ChannelCore(cfg, monkeypatch, fake_tg) as core:
        await wait_until(lambda: parts[0].adapter.intake is not None and parts[0].tools.modules is not None)
        hub = parts[0].tools.modules
        await hub.call("member", "run-1", "demo_link", '{"address": "a@example.org"}', chat_id=MEMBER)

        update = fake_tg.add_text(MEMBER, password)
        status, answer = await core.send(update)
        assert (status, answer["handled"], answer["secret"]) == (200, True, True)  # the plugin wipes its traces

        await wait_until(lambda: any("linked" in text for text in core.sent()))
        assert fake_tg.deleted == [(MEMBER, update["message"]["message_id"])]
        read = await hub.call("member", "run-2", "demo_look", '{"place": "x"}', chat_id=MEMBER)
        assert read.text.endswith("mail of a@example.org")
    held = [
        str(path.relative_to(cfg.data_dir))
        for path in cfg.data_dir.rglob("*")
        if path.is_file() and password.encode() in path.read_bytes()
    ]
    assert held == ["keys/modules/demo/member.json"]
    assert "ijkl" not in caplog.text


def test_the_parts_of_modules_know_each_other(core_db, monkeypatch):
    monkeypatch.setattr(app, "_agent_rpc", lambda cfg: None)  # of a host, which this configuration has not
    cfg, conn, journal = core_db
    intake = SimpleNamespace(claim=None, journal=journal)
    host = SimpleNamespace(
        tools=SimpleNamespace(),
        adapter=SimpleNamespace(
            masks=SimpleNamespace(table=lambda: None),
            intake=intake,
            turns=SimpleNamespace(),
            boots=SimpleNamespace(boot_id="boot-1"),
            searchers=set(),
        ),
        supervisor=SimpleNamespace(paused=False, answers=True, channel=SimpleNamespace(is_open=True)),
        queue=SimpleNamespace(held=lambda chat: False),
        reader=None,
    )
    family = SimpleNamespace(api=SimpleNamespace(delete_message=None), enqueue_text=None)
    waits = []
    bot = SimpleNamespace(on_module=None, conn=conn, owner=SimpleNamespace(person_id="owner"))
    bot.offer_waits = lambda: waits[0] if waits else None
    loops = dict(app._modules(cfg, conn, host, family, bot, None, EventLog(conn)))
    hub = host.tools.modules
    assert host.adapter.modules is hub
    assert intake.claim == hub.linking.claim
    assert not intake.keeps_links(MEMBER)
    hub.store.give_builtin("links", "member")
    assert [one for one in (MEMBER, OWNER, STRANGER) if intake.keeps_links(one)] == [MEMBER]
    looks = loops["links"].__self__
    assert loops["links"] == looks.run
    desk = loops["module_desk"].__self__
    news = hub.builtins["klepa_news"].__self__
    assert hub.builtins == {"links_look": looks.ask, "modules_card": desk._asked, "klepa_news": news.ask}
    assert (news.owner, news.locale, str(news.zone), news.card()) == ("owner", cfg.locale, cfg.timezone, True)
    assert news.offer() is None
    waits.append("99.0.0")
    assert news.offer() == "99.0.0"
    assert [news.has(person, "links") for person in ("member", "owner")] == [True, False]
    assert not news.has("member", "web-search")
    assert not news.has("member", "reactions")
    with_them = dataclasses.replace(cfg, host=SimpleNamespace(reactions=True))
    assert app._news_desk(with_them, host, hub, bot, EventLog(conn)).has("member", "reactions")
    host.adapter.searchers.add("member")  # the running set: the setup card changes it without a restart
    assert news.has("member", "web-search")
    assert bot.on_modules == desk.list_pressed
    assert bot.on_own == desk.own_pressed  # the button beside the status (#1112)
    hub.sandboxed = True  # Linux has no sandbox, and so no modules
    assert "modules_card" in hub.part("owner")
    assert "modules_card" not in hub.part("member")
    assert [looks.has(person) for person in ("member", "owner")] == [True, False]
    assert looks.paused() is False
    host.supervisor.paused = True
    assert looks.paused() is True
    assert looks.forbidden == forbidden_hosts(cfg)
    reads = loops["link_reader"].__self__
    assert loops["link_reader"] == reads.run
    assert looks.read == reads.read
    assert loops["link_sessions"] == reads.run_cleaning
    assert (host.adapter.links, host.tools.links) == (reads, reads)
    assert (host.queue.link_text, host.adapter.turns.is_link) == (reads.text, reads.is_turn)
    assert (reads.has("member"), reads.has("owner"), reads.paused(), reads.boot()) == (True, False, True, "boot-1")
    assert reads.launch.key(7) == "agent:main:klepa-link:7"
    assert reads.running() is True
    watching = loops["watched_pages"].__self__  # #1125
    assert loops["watched_pages"] == watching.run
    assert watching.judge == reads.judge
    assert [watching.has(person) for person in ("member", "owner")] == [True, False]
    assert (watching.paused(), watching.forbidden) == (True, forbidden_hosts(cfg))
    assert (watching.quiet, str(watching.zone)) == (cfg.quiet_hours, cfg.timezone)
    host.supervisor.channel.is_open = False
    assert reads.running() is False
    assert reads.names() is None  # not read yet
    rows = [("Quaxley", "", ["Oldname"], ["old_99"]), ("", "", ["Gone"], [])]
    host.adapter.masks.table = lambda: [
        dict(zip(("last_name", "username", "last_names", "usernames"), row, strict=True)) for row in rows
    ]
    assert reads.names() == {"Quaxley", "Oldname", "old_99", "Gone"}
    assert hub.linking.attempt == hub.try_link
    assert loops["modules"] == hub.run
    desk = loops["module_desk"].__self__
    assert loops["module_desk"] == desk.run
    assert bot.on_module == desk.pressed
    assert desk.on_drop == hub.drop
    assert desk.store is hub.store
    # with no service bot there is nobody to ask, and what is installed runs
    assert [name for name, _ in app._modules(cfg, conn, host, family, None, None, EventLog(conn))] == [
        "modules",
        "links",
        "link_reader",
        "link_sessions",
        "watched_pages",
    ]


def test_a_watched_page_is_forgotten_and_its_button_is_heard(core_db, monkeypatch):
    """#1125: `forget` reaches the pages, and the buttons after a restore reach the watch."""
    monkeypatch.setattr(app, "_agent_rpc", lambda cfg: None)
    cfg, conn, journal = core_db
    host = SimpleNamespace(
        tools=SimpleNamespace(),
        adapter=SimpleNamespace(
            masks=SimpleNamespace(table=lambda: None),
            intake=SimpleNamespace(claim=None, journal=journal),
            turns=SimpleNamespace(),
            boots=SimpleNamespace(boot_id="boot-1"),
            searchers=set(),
        ),
        supervisor=SimpleNamespace(paused=False, answers=True, channel=SimpleNamespace(is_open=True)),
        queue=SimpleNamespace(held=lambda chat: False),
        reader=None,
    )
    family = SimpleNamespace(api=SimpleNamespace(delete_message=None), enqueue_text=None)
    bot = SimpleNamespace(on_module=None, conn=conn, owner=SimpleNamespace(person_id="owner"))
    attachments = SimpleNamespace()
    loops = dict(app._modules(cfg, conn, host, family, bot, None, EventLog(conn), attachments=attachments))
    assert attachments.watch_pressed == loops["watched_pages"].__self__.say.pressed
    conn.execute(
        "INSERT INTO watch(person_id, message_id, words, address, title, host, what, place, seen, state, until_at, "
        "ok_at, made_at) VALUES ('member', 1, 'when are the dates known', 'https://example.org/', 'Festival', "
        "'example.org', 'words', '{}', '{}', 'on', 9e9, 1, 1)"
    )
    host.tools.forget_watched("member", "festival")
    assert tuple(conn.execute("SELECT state, why, words FROM watch").fetchone()) == ("ended", "forgotten", None)


async def test_old_calls_go_with_the_days_retention(core_db):
    """And go even when the voice notes' removal fails."""
    cfg, conn, _ = core_db
    for days_ago in (31, 1):
        clock = time.time() - days_ago * 86_400
        store = ModuleStore(conn, cfg.modules_dir, cfg.module_keys_dir, clock=lambda now=clock: now)
        store.log("demo", "member", f"run-{days_ago}", "look", "read", {}, "ok", 1)
    assert CALL_LOG_SECONDS == 30 * 86_400
    conn.execute("INSERT INTO module_secret_message(chat_id, message_id, at) VALUES (1, 1, 5)")
    conn.execute("INSERT INTO event_log(at, kind, data) VALUES ('2001-01-01', 'link_look', '{}')")
    conn.execute(
        "INSERT INTO watch(person_id, message_id, what, state, until_at, ok_at, made_at, ended_at) "
        "VALUES ('member', 1, 'words', 'told', 1, 1, 1, 1)"
    )
    with pytest.raises(AttributeError):  # a store without its folder
        await app._voice_retention(cfg, SimpleNamespace(conn=conn, events=EventLog(conn)), None, "2026-01-01")
    assert [row[0] for row in conn.execute("SELECT run_id FROM module_call")] == ["run-1"]
    assert conn.execute("SELECT COUNT(*) FROM module_secret_message").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM event_log WHERE kind = 'link_look'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM watch").fetchone()[0] == 0


def test_the_papers_of_a_mail_are_wired(core_db, monkeypatch):
    """#986: the question and its answer always; the tool itself only once it is switched on."""
    cfg, conn, journal = core_db
    messages = OwnMessages(conn, journal)
    host = SimpleNamespace(tools=SimpleNamespace(messages=messages))
    attachments, gatekeeper = SimpleNamespace(), SimpleNamespace()
    outbox, events = Outbox(conn, None, EventLog(conn)), EventLog(conn)
    evidence, jobs = SimpleNamespace(conn=conn, incoming_dir=cfg.incoming_dir), SimpleNamespace()
    for on in (False, True):
        monkeypatch.setattr(app.keeper, "KEEPS", on)
        hub = SimpleNamespace(builtins={}, opener=SimpleNamespace())
        [(name, run)] = app._papers(cfg, conn, host, hub, outbox, events, attachments, gatekeeper, evidence, jobs)
        whose = run.__self__
        assert (name, run) == ("mail_papers", whose.run)
        assert attachments.whose_pressed == whose.pressed
        assert gatekeeper.on_kept == whose.closed
        assert whose.chats["member"] == MEMBER
        assert (whose.bills.jobs, whose.bills.incoming_dir) == (jobs, cfg.incoming_dir)
        assert list(hub.builtins) == (["mail_keep"] if on else [])
    kept = hub.builtins["mail_keep"].__self__
    assert (kept.evidence, kept.jobs, kept.whose, kept.opener) == (evidence, jobs, whose, hub.opener)
    row = conn.execute(
        "INSERT INTO host_message(source_update_id, kind, chat_id, message_id, sender_id, date, created_at) "
        "VALUES (1, 'text', ?, 7, ?, 1, 1)",
        (MEMBER, MEMBER),
    ).lastrowid
    asked = []
    monkeypatch.setattr(messages, "text", lambda *args, **more: asked.append((args, more)) or "for all")
    assert kept.said("member", MEMBER, row) == "for all"
    assert asked == [((MEMBER, 7, MEMBER), {"strict": True})]
    assert kept.said("member", OWNER, row) is None  # no message of that chat
    assert kept.said("member", MEMBER, row + 1) is None
    hub = SimpleNamespace(builtins={}, opener=None)  # no readers on this Mac: nothing can be looked into
    app._papers(cfg, conn, host, hub, outbox, events, attachments, gatekeeper, evidence, jobs)
    assert hub.builtins == {}
