"""An own Bot API server in use (part b of #137, 2026-12-05): switched to and away from on the owner's command; watched
by Core, which falls back to the cloud after 15 minutes without it and comes back to it by itself (the owner)."""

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
    """The own server as Core's probes see it."""

    def __init__(self):
        self.state = "up"  # "up"; "down" (nothing listens, a dropped request, a refusal); "unsure" (slow, 5xx)
        self.takes_bot = True  # getMe with the bot's token, once the bot is on it
        self.logged_out = []
        self.agent = []

    async def probe(self):
        if self.state == "up" and not self.takes_bot:
            return "down"
        return self.state

    async def listening(self):
        return self.state != "down"

    async def log_out_cloud(self):
        self.logged_out.append("cloud")
        return True

    def set_agent(self, enabled):
        self.agent.append(enabled)


async def no_pause(seconds):
    return None


@pytest.fixture
def watch(core_db):
    cfg, conn, _ = core_db
    cfg = cfg.__class__(**{**{f: getattr(cfg, f) for f in cfg.__dataclass_fields__}, "bot_api": "local"})
    clock, alerts, server = Clock(), Alerts(), Server()
    botapi.set_mode(conn, "local", "use")
    w = botapi.Watch(
        cfg, conn, alerts, EventLog(conn),
        probe=server.probe, listening=server.listening, log_out_cloud=server.log_out_cloud,
        set_agent=server.set_agent, clock=clock, pause=no_pause,
    )  # fmt: skip
    return w, conn, clock, alerts, server


def step(w):
    return asyncio.run(w.step())


def test_a_dead_server_alerts_then_falls_back_after_15_minutes(watch):
    w, conn, clock, alerts, server = watch
    server.state = "down"
    assert not step(w)
    clock.advance(121)
    assert not step(w)
    assert alerts.raised == ["botapi_down"]
    clock.advance(780)
    assert step(w)  # Core restarts on the cloud
    assert botapi.mode(conn) == "cloud"
    assert server.agent == [False]
    assert alerts.raised == ["botapi_down", "botapi_fallback"]


def test_a_server_that_answers_starts_no_fallback(watch):
    w, conn, clock, alerts, server = watch
    server.state = "unsure"
    for _ in range(40):
        clock.advance(30)
        assert not step(w)
    assert botapi.mode(conn) == "local"
    assert "botapi_fallback" not in alerts.raised


def test_a_fallback_survives_a_restart(watch, core_db):
    w, conn, clock, _alerts, server = watch
    server.state = "down"
    step(w)
    clock.advance(901)
    assert step(w)
    cfg = w.cfg
    assert botapi.family_root(cfg, conn) == (cfg.api_root, None)  # the next start is on the cloud
    server.state = "up"
    assert not step(w)  # not yet time to try again
    assert server.agent == [False]


def test_klepa_comes_back_when_the_server_stays_up(watch):
    w, conn, clock, alerts, server = watch
    server.state = "down"
    step(w)
    clock.advance(901)
    step(w)
    server.state = "up"
    clock.advance(3601)
    assert step(w)
    assert server.agent == [False, True]
    assert server.logged_out == ["cloud"]
    assert botapi.mode(conn) == "local"
    assert alerts.raised[-1] == "botapi_back"


def test_a_server_that_does_not_stay_up_is_not_switched_to(watch):
    w, conn, clock, _alerts, server = watch
    server.state = "down"
    step(w)
    clock.advance(901)
    step(w)
    clock.advance(3601)
    assert not step(w)  # it never answered: the bot stays on the cloud, never logged out of it
    assert server.logged_out == []
    assert server.agent == [False, True, False]
    assert botapi.mode(conn) == "cloud"
    clock.advance(3601)
    assert not step(w)  # the next try is two hours after the last
    assert server.agent == [False, True, False]
    clock.advance(3600)
    step(w)
    assert server.agent == [False, True, False, True, False]


def test_the_owners_leave_means_no_coming_back(watch):
    w, conn, clock, _alerts, server = watch
    botapi.set_mode(conn, "cloud", "leave")
    clock.advance(10 * 3600)
    assert not step(w)
    assert server.agent == []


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

    with pytest.raises(botapi.BotRefused, match="api_id and api_hash"):
        botapi.take(cfg, http=http, wait=0)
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
    w, conn, clock, alerts, server = watch
    for state in ["down", "unsure"] * 16:
        server.state = state
        step(w)
        clock.advance(30)
    assert botapi.mode(conn) == "cloud"
    assert "botapi_fallback" in alerts.raised


def test_coming_back_checks_the_server_takes_the_bot(watch):
    """The final review's I2: it listened two minutes but refuses the bot's token: the bot stays on the cloud."""
    w, conn, clock, alerts, server = watch
    server.state = "down"
    step(w)
    clock.advance(901)
    step(w)
    server.state, server.takes_bot = "up", False
    clock.advance(3601)
    assert not step(w)
    assert botapi.mode(conn) == "cloud"
    assert server.agent == [False, True, False]
    assert alerts.raised[-1] == "botapi_fallback"


def test_a_server_that_comes_back_and_dies_again_is_tried_less_often(watch):
    """The final review's I3: the back-off does not start over after each short return."""
    w, _conn, clock, _alerts, server = watch
    server.state = "down"
    step(w)
    clock.advance(901)
    step(w)
    server.state = "up"
    clock.advance(3601)
    assert step(w)  # back on it
    server.state = "down"
    step(w)
    clock.advance(901)
    assert step(w)  # fallen back again soon after coming back
    server.state = "up"
    clock.advance(3601)
    assert not step(w)  # not after one hour this time
    clock.advance(3600)
    assert step(w)


def test_a_stop_during_a_try_ends_it_at_once_and_disables_the_server(watch):
    """The final review's I6: Core stopping is not held up by the two minutes of listening."""
    w, _conn, clock, _alerts, server = watch
    server.state = "down"
    step(w)
    clock.advance(901)
    step(w)
    server.state = "up"
    clock.advance(3601)
    stop = asyncio.Event()
    stop.set()
    w.stop = stop
    assert not step(w)
    assert server.agent[-1] is False
    assert server.logged_out == []


def test_a_failing_step_never_ends_the_watch(watch, monkeypatch):
    w, _conn, _clock, _alerts, _server = watch

    async def broken():
        raise RuntimeError("boom")

    monkeypatch.setattr(w, "step", broken)
    stop = asyncio.Event()

    async def run():
        task = asyncio.create_task(w.run(stop))
        await asyncio.sleep(0.05)
        stop.set()
        return await task

    assert asyncio.run(run()) is False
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


def test_channel_mode_tells_of_a_dead_server_but_never_falls_back(watch):
    # OpenClaw's apiRoot is fixed in its config in channel mode (v3 phase 1b): moving the bot would leave it polling
    # a server that has logged the bot out
    w, conn, clock, alerts, server = watch
    w.may_fall_back = False
    server.state = "down"
    assert not step(w)
    clock.advance(121)
    assert not step(w)
    clock.advance(3600)
    assert not step(w)
    assert alerts.raised == ["botapi_down"]
    assert botapi.mode(conn) == "local"


def test_the_owner_can_no_longer_send_the_bot_back_to_the_cloud(make_config, monkeypatch, capsys):
    """#442: Klepa runs only on its own Bot API server, so `klepa botapi leave` is refused and changes nothing."""
    from klepa_core import __main__ as cli

    cfg = _local_cfg(make_config)
    monkeypatch.setattr(botapi, "switch", lambda *a, **k: pytest.fail("leave must not run"))
    assert cli.main(["botapi", "leave", "--config", str(cfg.source)]) == 7
    assert "only on its own Bot API server" in capsys.readouterr().err
