"""An own Bot API server in use (part b of #137, 2026-12-05): switched to on the owner's command and watched
by Core, which tells of one that is down and never moves the bot."""

import asyncio

import pytest

from helpers import Clock
from klepa_core import botapi, db
from klepa_core.events import EventLog


class Alerts:
    def __init__(self):
        self.raised = []

    def raise_(self, name, **fields):
        self.raised.append(name)
        return True


class Server:
    """The own server as Core's probes see it: "up"; "down" (nothing listens, a dropped request, a refusal); "unsure"
    (slow, 5xx)."""

    def __init__(self):
        self.state = "up"

    async def probe(self):
        return self.state


@pytest.fixture
def watch(core_db):
    _, conn, _ = core_db
    clock, alerts, server = Clock(), Alerts(), Server()
    return botapi.Watch(alerts, EventLog(conn), probe=server.probe, clock=clock), clock, alerts, server


def step(w):
    return asyncio.run(w.step())


def test_use_logs_out_of_the_cloud_only_after_the_server_answers(make_config):
    from helpers import BASE_CONFIG

    cfg = make_config(text=BASE_CONFIG.replace('api_root = "{api_root}"', 'api_root = "{api_root}"\nbot_api = "local"'))
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    db.seed(conn, cfg)
    conn.close()
    calls = []

    def http(url, *, method="GET", timeout=10.0):
        calls.append(url.split("/bot")[-1].split("/")[-1] if "/bot" in url else url)
        if "127.0.0.1" in url and "getMe" not in url:
            raise OSError("refused")  # nothing listens yet
        return 200, '{"ok": true, "result": {}}'

    with pytest.raises(botapi.BotApiError, match="does not answer"):
        botapi.switch(cfg, "use", say=lambda text: None, http=http, run=lambda argv, **kw: None, wait=0)
    assert "logOut" not in calls
    calls.clear()
    ok = botapi.switch(cfg, "use", say=lambda text: None, http=lambda url, **kw: (200, '{"ok": true, "result": {}}'),
                       run=lambda argv, **kw: None, wait=0)  # fmt: skip
    assert ok == 0
    conn = db.connect(cfg.core_db_path)
    assert botapi.mode(conn) == "local"


def test_a_fresh_install_takes_the_bot_once_its_server_answers(make_config):
    """#536: setup's botapi step. No Core runs yet, so none is stopped; the cloud lets the bot go only once the own
    server answers, and Core's state says it is on the own server."""
    from helpers import BASE_CONFIG

    cfg = make_config(text=BASE_CONFIG.replace('api_root = "{api_root}"', 'api_root = "{api_root}"\nbot_api = "local"'))
    calls = []

    def refused(url, *, method="GET", timeout=10.0):
        calls.append(url)
        if "127.0.0.1" in url and "getMe" not in url:
            raise OSError("refused")
        return 200, '{"ok": true, "result": {}}'

    with pytest.raises(botapi.BotApiError, match="does not answer"):
        botapi.take(cfg, http=refused, wait=0)
    assert not any("logOut" in url for url in calls)
    calls.clear()

    def http(url, *, method="GET", timeout=10.0):
        calls.append(url.rsplit("/", 1)[-1] if "/bot" in url else "listening")
        return 200, '{"ok": true, "result": {}}'

    botapi.take(cfg, http=http, wait=0)
    assert calls == ["listening", "logOut", "getMe"]
    conn = db.connect(cfg.core_db_path)
    assert botapi.mode(conn) == "local"
    conn.close()


def test_a_fresh_install_whose_server_refuses_the_bot_stays_off_it(make_config):
    from helpers import BASE_CONFIG

    cfg = make_config(text=BASE_CONFIG.replace('api_root = "{api_root}"', 'api_root = "{api_root}"\nbot_api = "local"'))

    def http(url, *, method="GET", timeout=10.0):
        if url.endswith("/getMe"):
            return 401, '{"ok": false}'
        return 200, '{"ok": true, "result": {}}'

    with pytest.raises(botapi.BotRefused, match="api_id and api_hash") as info:
        botapi.take(cfg, http=http, wait=0)
    assert info.value.why == "refused"
    with pytest.raises(botapi.BotApiError) as info:
        botapi.take(cfg, http=lambda url, **kw: (400, '{"ok": false}'), wait=0)
    assert info.value.why == "cloud_kept"
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    assert botapi.mode(conn) != "local"
    conn.close()


def _local_cfg(make_config):
    from helpers import BASE_CONFIG

    return make_config(
        text=BASE_CONFIG.replace('api_root = "{api_root}"', 'api_root = "{api_root}"\nbot_api = "local"')
    )


def test_take_again_changes_nothing_for_a_bot_already_on_the_own_server(make_config):
    """Review of #567, I2: a rerun (setup --from botapi, a stop after the move) never asks the cloud again: within ten
    minutes it would refuse, after them it would take the bot back only to let it go."""
    cfg = _local_cfg(make_config)
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    botapi.set_mode(conn, "local", "use")
    conn.close()
    calls = []

    def http(url, *, method="GET", timeout=10.0):
        calls.append(url.rsplit("/", 1)[-1])
        return 200, '{"ok": true, "result": {}}'

    botapi.take(cfg, http=http, wait=0)
    assert "logOut" not in calls
    assert calls[-1] == "getMe"


@pytest.mark.parametrize("answers", [True, False])
def test_take_again_writes_nothing_and_never_blames_the_keys(make_config, answers):
    """#569, P2: the server took the bot with these keys before, so another failure is not theirs; and the mode it has
    already is not set again, which would also forget how long the last fallback lasted."""
    cfg = _local_cfg(make_config)
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    botapi.set_mode(conn, "local", "use")
    events = "SELECT COUNT(*) FROM event_log WHERE kind = 'botapi_mode'"
    before = conn.execute(events).fetchone()[0]

    def http(url, *, method="GET", timeout=10.0):
        return (200, '{"ok": true, "result": {}}') if answers or "/bot" not in url else (502, "")

    if answers:
        botapi.take(cfg, http=http, wait=0)
    else:
        with pytest.raises(botapi.BotApiError) as info:
            botapi.take(cfg, http=http, wait=0)
        assert not isinstance(info.value, botapi.BotRefused)
        assert info.value.why == "server_silent"
        assert info.value.fields == {"logs": str(cfg.data_dir / "logs")}
    assert conn.execute(events).fetchone()[0] == before
    conn.close()


def test_a_bot_already_on_the_own_server_waits_for_it_after_a_restart_and_never_asks_the_cloud(make_config):
    """Re-review of #567, N1: setup's botapi step restarts the server's agent just before the take; a server that
    does not listen yet must not send a bot that core.db says is on it back to the cloud's logOut."""
    cfg = _local_cfg(make_config)
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    botapi.set_mode(conn, "local", "use")
    conn.close()
    calls = []
    refused = {"left": 1}

    def http(url, *, method="GET", timeout=10.0):
        calls.append(url.rsplit("/", 1)[-1] if "/bot" in url else "listening")
        if "127.0.0.1" in url and refused["left"]:
            refused["left"] -= 1
            raise OSError("refused: the agent is starting")
        return 200, '{"ok": true, "result": {}}'

    botapi.take(cfg, http=http, wait=5)
    assert "logOut" not in calls
    assert calls[-1] == "getMe"


def test_after_the_own_server_refused_the_bot_the_cloud_is_not_asked_again(make_config):
    """Review of #567, I1: the run before let the bot go and the own server refused it; with the keys typed anew the
    next run asks only the own server."""
    cfg = _local_cfg(make_config)
    calls = []

    def http(url, *, method="GET", timeout=10.0):
        calls.append(url.rsplit("/", 1)[-1] if "/bot" in url else "listening")
        return 200, '{"ok": true, "result": {}}'

    botapi.take(cfg, http=http, wait=0, left_cloud=True)
    assert calls == ["listening", "getMe"]
    conn = db.connect(cfg.core_db_path)
    assert botapi.mode(conn) == "local"
    conn.close()


def test_leave_goes_back_to_the_cloud(make_config):
    from helpers import BASE_CONFIG

    cfg = make_config(text=BASE_CONFIG.replace('api_root = "{api_root}"', 'api_root = "{api_root}"\nbot_api = "local"'))
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    db.seed(conn, cfg)
    botapi.set_mode(conn, "local", "use")
    conn.close()
    said, launchctl = [], []
    ok = botapi.switch(cfg, "leave", say=said.append, http=lambda url, **kw: (200, '{"ok": true, "result": true}'),
                       run=lambda argv, **kw: launchctl.append(argv), wait=0)  # fmt: skip
    assert ok == 0
    conn = db.connect(cfg.core_db_path)
    assert botapi.mode(conn) == "cloud"
    assert any(argv[:2] == ["launchctl", "disable"] for argv in launchctl)
    assert any("10 minutes" in text for text in said)


def test_the_service_bot_never_uses_the_local_root(make_config):
    from helpers import BASE_CONFIG

    text = BASE_CONFIG.replace('api_root = "{api_root}"', 'api_root = "{api_root}"\nbot_api = "local"')
    cfg = make_config(api_root="https://api.telegram.org", text=text)
    assert cfg.service_api_root == "https://api.telegram.org"
    assert "127.0.0.1" not in cfg.service_api_root


def test_a_server_that_drops_requests_while_it_restarts_is_down(watch):
    """The final review's I1: launchd restarts a server that crashes on each request; probes see it gone or dropping
    the request, never an answer, and the clock runs on."""
    w, clock, alerts, server = watch
    for state in ["down", "unsure"] * 3:
        server.state = state
        step(w)
        clock.advance(30)
    assert alerts.raised == ["botapi_down"]


def test_a_slow_server_is_told_nothing_of(watch):
    w, clock, alerts, server = watch
    server.state = "unsure"
    for _ in range(40):
        step(w)
        clock.advance(30)
    assert alerts.raised == []


def test_a_server_down_again_is_told_again(watch):
    w, clock, alerts, server = watch
    for state in ("down", "down", "up", "down", "down"):
        server.state = state
        step(w)
        clock.advance(121)
    assert alerts.raised == ["botapi_down", "botapi_down"]


def test_a_failing_step_never_ends_the_watch(watch, monkeypatch):
    w, *_ = watch

    async def broken():
        raise RuntimeError("boom")

    monkeypatch.setattr(w, "step", broken)
    stop = asyncio.Event()

    async def run():
        task = asyncio.create_task(w.run(stop))
        await asyncio.sleep(0.05)
        stop.set()
        await task

    asyncio.run(run())
    assert "botapi_watch_failed" in w.events.kinds()


def test_leave_on_a_named_instance_stops_its_own_core(make_config):
    from helpers import BASE_CONFIG

    text = 'instance = "family"\n' + BASE_CONFIG.replace(
        'api_root = "{api_root}"', 'api_root = "{api_root}"\nbot_api = "local"'
    )
    cfg = make_config(text=text)
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    db.seed(conn, cfg)
    botapi.set_mode(conn, "local", "use")
    conn.close()
    launchctl = []
    botapi.switch(cfg, "leave", say=lambda text: None, http=lambda url, **kw: (200, '{"ok": true, "result": true}'),
                  run=lambda argv, **kw: launchctl.append(argv), wait=0)  # fmt: skip
    targets = [argv[-1] for argv in launchctl]
    assert any(t.endswith("/klepa.family.core") for t in targets)
    assert any(t.endswith("/klepa.family.botapi") for t in targets)
    assert any(t.endswith("klepa.family.core.plist") for t in targets)
    assert not any(t.endswith("/klepa.core") or t.endswith("/klepa.botapi") for t in targets)


def test_a_dead_server_is_told_once_after_two_minutes_and_the_bot_never_moved(watch, core_db):
    """OpenClaw's apiRoot is fixed in its config (v3 phase 1b): moving the bot would leave it polling a server that has
    logged the bot out."""
    _, conn, _ = core_db
    botapi.set_mode(conn, "local", "use")
    w, clock, alerts, server = watch
    server.state = "down"
    step(w)
    clock.advance(119)
    step(w)
    assert alerts.raised == []
    clock.advance(2)
    step(w)
    clock.advance(3600)
    step(w)
    assert alerts.raised == ["botapi_down"]
    assert botapi.mode(conn) == "local"


def test_the_owner_can_no_longer_send_the_bot_back_to_the_cloud(make_config, monkeypatch, capsys):
    """#442: Klepa runs only on its own Bot API server, so `klepa botapi leave` is refused and changes nothing."""
    from klepa_core import __main__ as cli

    cfg = _local_cfg(make_config)
    monkeypatch.setattr(botapi, "switch", lambda *a, **k: pytest.fail("leave must not run"))
    assert cli.main(["botapi", "leave", "--config", str(cfg.source)]) == 7
    assert "only on its own Bot API server" in capsys.readouterr().err
