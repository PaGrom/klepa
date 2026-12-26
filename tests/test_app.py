import asyncio
from types import SimpleNamespace

from helpers import BASE_CONFIG, channel_host
from klepa_core import app
from klepa_core.host.gateway import LaunchdGateway
from klepa_core.host.runtime import adapter_sha256


def test_the_open_file_limit_is_raised_from_launchds_256(monkeypatch):
    limits = {"soft": 256, "hard": app.resource.RLIM_INFINITY}

    def getrlimit(which):
        return limits["soft"], limits["hard"]

    def setrlimit(which, values):
        limits["soft"] = values[0]

    monkeypatch.setattr(app.resource, "getrlimit", getrlimit)
    monkeypatch.setattr(app.resource, "setrlimit", setrlimit)
    assert app.raise_file_limit() == app.OPEN_FILES
    limits.update(soft=256, hard=1024)
    assert app.raise_file_limit() == 1024
    limits.update(soft=20000, hard=app.resource.RLIM_INFINITY)
    assert app.raise_file_limit() == 20000  # never lowered


def test_a_launchd_host_gets_cores_own_gateway_held_to_the_reference(make_config, short_dir, tmp_path):
    section = (
        f'\n[host]\nsocket = "{short_dir / "run" / "adapter.sock"}"\nruntime_dir = "{tmp_path / "runtime"}"\n'
        'model = "anthropic/claude-x-1"\n'
    )
    cfg = make_config(text=channel_host(BASE_CONFIG + section))
    expect, control = app._gateway(cfg)
    assert isinstance(control, LaunchdGateway)
    assert control.port == 19300
    assert expect is not None
    assert expect.plugin_sha256 == adapter_sha256()
    assert expect.policy["gateway.reload.mode"] == "off"
    # channel mode: OpenClaw polls the family bot itself, and admits the members' Telegram ids, no peers
    assert expect.policy["channels.telegram.allowFrom"] == ["111111", "222222"]
    assert (expect.model, expect.runtime, expect.version) == ("anthropic/claude-x-1", "openclaw", "2026.12.16")


def test_cores_gateway_waits_for_a_chosen_model(make_config, short_dir, tmp_path):
    import pytest

    from klepa_core.config import ConfigError

    section = (
        f'\n[host]\nsocket = "{short_dir / "run" / "adapter.sock"}"\nruntime_dir = "{tmp_path / "runtime"}"\n'
        'provider = "anthropic"\n'
    )
    text = channel_host(BASE_CONFIG + section)
    with pytest.raises(ConfigError, match="setup --instance test --from model"):
        app._gateway(make_config(text='instance = "test"\n' + text))
    with pytest.raises(ConfigError, match="host models"):  # setup serves named installs only
        app._gateway(make_config(text=text))


def test_a_person_hears_in_the_installs_language_when_an_original_did_not_go(make_config, short_dir, tmp_path):
    """send_original answers "sent" when Core queues the file; a send that then fails is told to the person."""
    import json

    from helpers import MEMBER
    from klepa_core import botapi, db
    from klepa_core.alerts import Alerts
    from klepa_core.events import EventLog
    from klepa_core.gatekeeper.outbox import Outbox
    from klepa_core.journal import InboundJournal

    section = (
        f'\n[host]\nmodel = "anthropic/claude-test"\n'
        f'socket = "{short_dir / "run" / "adapter.sock"}"\nruntime_dir = "{tmp_path / "runtime"}"\n'
    )
    cfg = make_config(text=channel_host(BASE_CONFIG + section))
    app.init_layout(cfg)
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    botapi.set_mode(conn, "local", "use")  # channel mode: the family bot on the own Bot API server
    events = EventLog(conn)
    outbox = Outbox(conn, None, events)
    journal = InboundJournal(tmp_path / "journal.db")
    try:
        alerts = Alerts(conn, None, events, cfg)
        app._host(cfg, conn, journal, None, outbox, alerts, events, "123:abc", None, frozenset)
        assert outbox.on_failed is not None
        outbox.on_failed("original:run-1:ev-1", MEMBER, {"name": "scan.pdf"})
        row = conn.execute("SELECT chat_id, payload FROM outbound WHERE idempotency_key='failed:original:run-1:ev-1'")
        notice = row.fetchone()
        assert (notice["chat_id"], json.loads(notice["payload"])["text"]) == (
            MEMBER,
            cfg.locale.text("original_failed").format(name="<code>scan.pdf</code>"),  # HTML: never a link
        )
    finally:
        journal.close()
        conn.close()


def processing_setup(make_config, tmp_path, monkeypatch, **changes):
    """Core's database, alerts and a [processing] section of stand-ins, with sandbox-exec taken as present."""
    import dataclasses

    from fakereaders import processing_config, processing_section
    from klepa_core import db
    from klepa_core.alerts import Alerts
    from klepa_core.events import EventLog

    monkeypatch.setattr(app, "sandbox_available", lambda: True)
    processing = dataclasses.replace(processing_config(tmp_path), **changes)
    cfg = make_config(text=BASE_CONFIG + processing_section(processing))
    app.init_layout(cfg)
    conn = db.connect(cfg.core_db_path)
    events = EventLog(conn)
    return cfg, conn, Alerts(conn, None, events, cfg), events


def test_the_notes_a_restore_put_back_are_off_in_every_way_to_them(make_config, short_dir, tmp_path):
    """#627: the member's tools, the part of their prompt that shows the notes, and the owner's alert."""
    from klepa_core import botapi, db
    from klepa_core.alerts import Alerts
    from klepa_core.events import EventLog
    from klepa_core.gatekeeper.outbox import Outbox
    from klepa_core.journal import InboundJournal

    section = (
        f'\n[host]\nmodel = "anthropic/claude-test"\n'
        f'socket = "{short_dir / "run" / "adapter.sock"}"\nruntime_dir = "{tmp_path / "runtime"}"\n'
    )
    cfg = make_config(text=channel_host(BASE_CONFIG + section))
    app.init_layout(cfg)
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    botapi.set_mode(conn, "local", "use")
    events = EventLog(conn)
    journal = InboundJournal(tmp_path / "journal.db")
    try:
        alerts = Alerts(conn, None, events, cfg)
        parts = app._host(cfg, conn, journal, None, Outbox(conn, None, events), alerts, events, "1:a", None, frozenset)
        for k in (1, 2):
            workspace = cfg.host_dir / f"workspace-m{k}"
            workspace.mkdir(parents=True, exist_ok=True)
            (workspace / "MEMORY.md").write_text("the plumber comes on Friday\n")
        conn.execute("INSERT INTO note_forget(item, words, asker, agent, state, restored, created_at, changed_at) "
                     "VALUES ('words:1', 'tea', 'owner', 'm1', 'waiting', 1, 1, 1)")  # fmt: skip
        assert [parts.adapter.notes_off(agent) for agent in ("m1", "m2")] == [True, False]
        assert ["plumber" in parts.adapter.memory_part(agent) for agent in ("m1", "m2")] == [False, True]
        before = alerts_logged(conn)
        parts.tools.forgetting.alert()
        assert alerts_logged(conn) == [*before, "notes_still_off"]
    finally:
        journal.close()
        conn.close()


def alerts_logged(conn):
    import json

    rows = conn.execute("SELECT data FROM event_log WHERE kind IN ('alert_unsent', 'alert_queued')")
    return [json.loads(row[0])["alert"] for row in rows]


def test_processing_whose_sandbox_would_open_a_hidden_folder_reads_nothing_and_says_so(
    make_config, tmp_path, monkeypatch
):
    """A program configured as the home folder itself would make all of it readable (finding I3)."""
    from pathlib import Path

    cfg, conn, alerts, events = processing_setup(make_config, tmp_path, monkeypatch, pdftoppm=Path.home())
    parts = app._processing(cfg, conn, alerts, events)
    assert parts is not None
    assert (parts.workers, parts.loops, parts.readable()) == ((), [], frozenset())
    assert alerts_logged(conn) == ["processing_unavailable"]


def test_a_jobs_folder_that_cannot_be_made_ready_reads_nothing_and_says_so(make_config, tmp_path, monkeypatch):
    """Core still starts and receives (finding I4)."""
    from klepa_core.processing.jobs import Worker

    cfg, conn, alerts, events = processing_setup(make_config, tmp_path, monkeypatch)

    def refuse(worker):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(Worker, "sweep", refuse)
    parts = app._processing(cfg, conn, alerts, events)
    assert parts is not None
    assert (parts.workers, parts.loops) == ((), [])
    assert alerts_logged(conn) == ["processing_unavailable"]


def test_a_program_gone_since_start_takes_its_kind_from_what_get_says_is_read_and_tells_the_owner(
    make_config, tmp_path, monkeypatch
):
    """Homebrew replaced a program while Core ran (finding M8)."""
    cfg, conn, alerts, events = processing_setup(make_config, tmp_path, monkeypatch)
    parts = app._processing(cfg, conn, alerts, events)
    assert parts is not None
    recordings, documents = parts.workers
    assert parts.readable() == recordings.kinds | documents.kinds
    assert "voice" in parts.readable()
    assert recordings.on_missing is not None
    recordings.kinds -= {"voice"}
    recordings.on_missing("voice", "whisper-cli")
    assert "voice" not in parts.readable()
    assert alerts_logged(conn) == ["processing_unavailable"]


def test_recordings_and_the_rest_are_read_by_two_workers(make_config, tmp_path, monkeypatch):
    """The owner's choice after review 1 (I3): a voice note never waits behind a scan another person sent."""
    from klepa_core.processing.jobs import KINDS, RECORDING_KINDS

    cfg, conn, alerts, events = processing_setup(make_config, tmp_path, monkeypatch)
    parts = app._processing(cfg, conn, alerts, events)
    assert parts is not None
    recordings, documents = parts.workers
    assert (recordings.kinds, documents.kinds) == (RECORDING_KINDS, KINDS - RECORDING_KINDS)
    assert [name for name, _ in parts.loops] == ["recordings", "documents"]
    stopped = []
    recordings.stop_reading = documents.stop_reading = stopped.append
    parts.stop_reading([7])
    assert stopped == [[7], [7]]  # whichever reads the job kills its reader


def test_the_tools_learn_what_core_reads_now(make_config, short_dir, tmp_path):
    """get tells "waiting" for a kind the worker does not read (finding I8): the host is built after processing."""
    from klepa_core import botapi, db
    from klepa_core.alerts import Alerts
    from klepa_core.events import EventLog
    from klepa_core.gatekeeper.outbox import Outbox
    from klepa_core.journal import InboundJournal

    section = (
        f'\n[host]\nmodel = "anthropic/claude-test"\n'
        f'socket = "{short_dir / "run" / "adapter.sock"}"\nruntime_dir = "{tmp_path / "runtime"}"\n'
    )
    cfg = make_config(text=channel_host(BASE_CONFIG + section).replace('locale = "en"', 'locale = "uk"'))
    app.init_layout(cfg)
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    botapi.set_mode(conn, "local", "use")  # channel mode: the family bot on the own Bot API server
    events = EventLog(conn)
    journal = InboundJournal(tmp_path / "journal.db")
    try:
        alerts = Alerts(conn, None, events, cfg)
        outbox = Outbox(conn, None, events)
        readable = lambda: frozenset({"pdf"})  # noqa: E731
        host = app._host(cfg, conn, journal, None, outbox, alerts, events, "123:abc", None, readable)
        assert host is not None
        assert host.tools.zone.key == host.queue.knowledge.zone.key == cfg.timezone  # #1040: the days they give
        assert host.tools.readable() == frozenset({"pdf"})
        assert host.tools.put_back == cfg.locale.text("fact_back_button")  # #1039: in the family's language
        assert isinstance(host.supervisor.upgrading, app.upgrade_job.UnderWay)  # #840
        assert host.queue.replies is not None  # a reply is served with its chain (the owner, 2026-12-02)
        assert host.queue.burst_seconds == 1.0  # a comment and its forwards are one message (the owner, 2026-12-09)
    finally:
        journal.close()
        conn.close()


async def test_core_restarts_for_its_gateway_when_the_familys_offset_changes():
    """The gateway knows the family's offset, not its place (OpenClaw 2026.10 sends the zone with every turn): when
    summer time begins or ends, Core stops cleanly and asks launchd to start it again with the new offset."""
    from klepa_core.app import watch_zone

    offsets = iter(["+01:00", "+01:00", "+02:00"])
    stop = asyncio.Event()
    asked = await asyncio.wait_for(watch_zone("+01:00", lambda: next(offsets), stop, every=0.01), 5)
    assert asked is True
    assert stop.is_set()


async def test_the_zone_watch_ends_quietly_when_core_stops():
    from klepa_core.app import watch_zone

    stop = asyncio.Event()
    stop.set()
    assert await watch_zone("+01:00", lambda: "+01:00", stop, every=0.01) is False


def test_a_restart_for_the_zone_exits_so_that_launchd_starts_core_again(monkeypatch):
    """launchd's KeepAlive starts Core again after a failed exit only: the restart's own exit code says so."""
    from klepa_core import __main__ as cli

    async def restarting(cfg, stop):
        return True

    monkeypatch.setattr(cli, "run_service", restarting)
    assert asyncio.run(cli._run_with_signals(object())) == cli.EXIT_RESTART != 0


def test_the_start_clears_the_sheets_no_draft_sends_any_more(make_config):
    """Stage 2c-1's deferred minor: sheets were drawn into <data_dir>/drafts until 2026-10-27; nothing reads them."""
    cfg = make_config()
    (cfg.data_dir / "drafts" / "2").mkdir(parents=True)
    (cfg.data_dir / "drafts" / "2" / "sheet-2.jpg").write_bytes(b"jpeg")
    app.init_layout(cfg)
    assert not (cfg.data_dir / "drafts").exists()


async def test_the_final_flush_is_bounded_so_a_clean_stop_is_never_read_as_a_crash(tmp_path):
    """Stage 1b's deferred minor: launchd kills Core 20 s after asking it to stop; a flush that hangs must give way so
    that core_stopped is logged in time."""
    from klepa_core import db
    from klepa_core.events import EventLog

    conn = db.connect(tmp_path / "core.db")
    db.migrate(conn)
    events = EventLog(conn)

    class Hanging:
        async def send_due(self):
            await asyncio.sleep(3600)

    await asyncio.wait_for(app._final_flush(Hanging(), Hanging(), events, seconds=0.05), 2)
    assert events.kinds() == ["final_flush_cut"]


async def test_a_daily_snapshot_that_failed_is_taken_again_a_few_times(tmp_path):
    """Stage 1b's deferred minor: the day is marked before its job runs, so a caught failure cost the day's snapshot.
    The copier's loop takes it again, a few times at most."""
    from klepa_core import db
    from klepa_core.events import EventLog
    from klepa_core.snapshot import SnapshotError

    conn = db.connect(tmp_path / "core.db")
    db.migrate(conn)
    events = EventLog(conn)
    takes = []

    class Snapshots:
        def take(self):
            takes.append(1)
            raise SnapshotError("busy")

        def copy_pending(self):
            return 0

        def prune(self):
            pass

    class Documents:
        async def call(self, function, *args, timeout=None):
            return function(*args)

    class Alerts:
        def __init__(self):
            self.raised = []

        def raise_(self, name, **fields):
            self.raised.append(name)

        def documents_ok(self):
            pass

    alerts = Alerts()
    backups = app.Backups(Snapshots(), Documents(), alerts, events)
    await backups.daily("2026-12-02")
    for _ in range(5):
        await backups.retry()
    assert len(takes) == app.SNAPSHOT_TAKES
    assert alerts.raised == ["snapshot_failed"] * app.SNAPSHOT_TAKES


async def test_notes_a_snapshot_went_without_are_told_and_the_snapshot_is_copied(tmp_path):
    """#494 part E."""
    from klepa_core import notes
    from klepa_core.snapshot import SnapshotInfo

    copied, raised = [], []

    class Snapshots:
        def take(self):
            return SnapshotInfo(
                1, "2026-12-02", "2026-12-02-g000001", "h", 1, "ok", notes.Taken(3, failed=2, why="OSError")
            )

        def copy_pending(self):
            copied.append(1)
            return 1

        def prune(self):
            pass

    class Documents:
        async def call(self, function, *args, timeout=None):
            return function(*args)

    class Alerts:
        def raise_(self, name, **fields):
            raised.append((name, fields))

        def documents_ok(self):
            pass

    await app.Backups(Snapshots(), Documents(), Alerts(), None).daily("2026-12-02")
    assert raised == [("notes_not_saved", {"count": 2, "error": "OSError"})]
    assert copied == [1]


async def test_backups_copy_mirrors_the_journal(tmp_path):
    """Stage 4c part 4A: each copy pass also mirrors the privacy journal into the documents folder; a conflict there
    alerts like a snapshot conflict."""
    from klepa_core import db
    from klepa_core.events import EventLog
    from klepa_core.privacy import PrivacyJournalError

    conn = db.connect(tmp_path / "core.db")
    db.migrate(conn)
    events = EventLog(conn)
    mirrored = []

    class Snapshots:
        def copy_pending(self):
            return 0

    class Documents:
        async def call(self, function, *args, timeout=None):
            return function(*args)

    class Alerts:
        def __init__(self):
            self.raised = []

        def raise_(self, name, **fields):
            self.raised.append(name)

        def documents_ok(self):
            self.raised.append("ok")

    def mirror():
        mirrored.append(1)
        if len(mirrored) == 2:
            raise PrivacyJournalError("another file")
        return 1

    alerts = Alerts()
    backups = app.Backups(Snapshots(), Documents(), alerts, events, privacy=mirror)
    await backups.copy()
    assert (mirrored, alerts.raised) == ([1], ["ok"])
    await backups.copy()  # the final review's I2: a conflict in the mirror is named as such
    assert alerts.raised == ["ok", "privacy_mirror_failed"]


async def test_the_journal_is_mirrored_while_snapshot_copies_fail(tmp_path):
    """The final review's I1: a snapshot copy that keeps failing must not stop the privacy journal's mirror."""
    from klepa_core import db
    from klepa_core.events import EventLog
    from klepa_core.snapshot import SnapshotError

    conn = db.connect(tmp_path / "core.db")
    db.migrate(conn)
    mirrored = []

    class Snapshots:
        def copy_pending(self):
            raise SnapshotError("another snapshot under our name")

    class Documents:
        async def call(self, function, *args, timeout=None):
            return function(*args)

    class Alerts:
        def __init__(self):
            self.raised = []

        def raise_(self, name, **fields):
            self.raised.append(name)

        def documents_ok(self):
            self.raised.append("ok")

    alerts = Alerts()
    backups = app.Backups(Snapshots(), Documents(), alerts, EventLog(conn), privacy=lambda: mirrored.append(1) or 1)
    await backups.copy()
    assert mirrored == [1]
    assert alerts.raised == ["snapshot_failed", "ok"]


def test_the_owners_model_pick_is_written_and_core_starts_again_with_it(make_config, short_dir):
    from klepa_core.config import load_config

    section = (
        f'\n[host]\nsocket = "{short_dir / "run" / "adapter.sock"}"\nmodel = "anthropic/claude-x-1"\n'
        'egress_allow = ["api.anthropic.com:443"]\n'
    )
    cfg = make_config(text=channel_host(BASE_CONFIG + section))
    stop = asyncio.Event()
    pick = app.ModelPick(cfg, stop)
    pick("anthropic/claude-x-2")
    assert load_config(cfg.source).host.model == "anthropic/claude-x-2"
    assert stop.is_set()
    assert pick.picked


def test_a_pick_of_another_providers_model_keeps_core_running(make_config, short_dir):
    import pytest

    from klepa_core.config import ConfigError

    section = f'\n[host]\nsocket = "{short_dir / "run" / "adapter.sock"}"\nmodel = "anthropic/claude-x-1"\n'
    cfg = make_config(text=channel_host(BASE_CONFIG + section))
    stop = asyncio.Event()
    pick = app.ModelPick(cfg, stop)
    with pytest.raises(ConfigError):
        pick("openai/gpt-x-1")
    assert not stop.is_set()
    assert not pick.picked


def test_a_missing_model_is_wired_to_the_account_list_and_the_owners_pick(make_config, short_dir, monkeypatch):
    from types import SimpleNamespace

    from klepa_core.host import install

    section = f'\n[host]\nsocket = "{short_dir / "run" / "adapter.sock"}"\nmodel = "anthropic/claude-x-1"\n'
    cfg = make_config(text=channel_host(BASE_CONFIG + section))
    monkeypatch.setattr(install, "available_models", lambda cfg: [("anthropic/claude-x-2", "Claude X 2")])
    supervisor, bot = SimpleNamespace(), SimpleNamespace()
    pick = app.ModelPick(cfg, asyncio.Event())
    app._offer_models_when_gone(cfg, supervisor, bot, pick, events=None)
    assert supervisor.model_offered() is False  # the account's list lacks the configured model
    assert bot.models() == [("anthropic/claude-x-2", "Claude X 2")]
    assert bot.on_model_chosen is pick
    assert callable(supervisor.on_model_gone)


def test_the_owners_press_on_a_release_starts_the_upgrade_job_for_this_config(make_config, monkeypatch):
    from klepa_core import app, upgrade_job

    cfg = make_config()
    started = []
    monkeypatch.setattr(upgrade_job, "start", lambda cfg, path, version: started.append((path, version)))
    app._start_upgrade(cfg)("0.4.0")
    assert started == [(cfg.source, "0.4.0")]


def test_channel_mode_gives_the_gateway_the_launcher_and_the_supervisor_its_gate(make_config, short_dir, tmp_path):
    from klepa_core import db
    from klepa_core.events import EventLog
    from klepa_core.host.channel import ChannelGate

    section = (
        f'\n[host]\nsocket = "{short_dir / "run" / "adapter.sock"}"\nruntime_dir = "{tmp_path / "runtime"}"\n'
        'model = "anthropic/claude-x-1"\nmode = "channel"\n'
    )
    cfg = make_config(text=BASE_CONFIG.replace("[telegram]\n", '[telegram]\nbot_api = "local"\n', 1) + section)
    expect, control = app._gateway(cfg)
    assert isinstance(control, LaunchdGateway)
    assert control.channel_token == cfg.channel_token_path
    assert expect is not None
    assert expect.policy["channels.telegram.tokenFile"] == str(cfg.channel_token_path)
    app.init_layout(cfg)
    conn = db.connect(cfg.core_db_path)
    try:
        gate = app._channel(cfg, EventLog(conn))
        assert isinstance(gate, ChannelGate)
        assert (gate.token_source, gate.token_file) == (cfg.token_file, cfg.channel_token_path)
    finally:
        conn.close()


def test_channel_mode_refuses_a_bot_that_fell_back_to_the_cloud(make_config, short_dir, tmp_path):
    # review I3: OpenClaw would poll the own server, which no longer holds the bot
    import pytest

    from klepa_core import botapi, db
    from klepa_core.alerts import Alerts
    from klepa_core.config import ConfigError
    from klepa_core.events import EventLog
    from klepa_core.gatekeeper.outbox import Outbox
    from klepa_core.journal import InboundJournal

    section = (
        f'\n[host]\nsocket = "{short_dir / "run" / "adapter.sock"}"\nruntime_dir = "{tmp_path / "runtime"}"\n'
        'model = "anthropic/claude-x-1"\nmode = "channel"\n'
    )
    cfg = make_config(text=BASE_CONFIG.replace("[telegram]\n", '[telegram]\nbot_api = "local"\n', 1) + section)
    app.init_layout(cfg)
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    botapi.set_mode(conn, "cloud", "fallback")
    events = EventLog(conn)
    journal = InboundJournal(tmp_path / "journal.db")
    try:
        alerts = Alerts(conn, None, events, cfg)
        with pytest.raises(ConfigError) as refused:
            app._host(cfg, conn, journal, None, Outbox(conn, None, events), alerts, events, "123:abc", None, frozenset)
        said = str(refused.value)  # review of #570, M6: a fresh hand install never fell back, and v2 is gone
        assert "the family bot is on the cloud" in said
        assert "/klepa' botapi use --config " in said
        assert "fake_api" not in said
        assert "fallback" not in said
    finally:
        journal.close()
        conn.close()


# ---- 1b-7b-3 (#279): a restore in channel mode silences the gateway before its own intake polls ----
def channel_cfg(make_config, short_dir, tmp_path):
    section = (
        f'\n[host]\nsocket = "{short_dir / "run" / "adapter.sock"}"\nruntime_dir = "{tmp_path / "runtime"}"\n'
        'model = "anthropic/claude-x-1"\nmode = "channel"\n'
    )
    return make_config(text=BASE_CONFIG.replace("[telegram]\n", '[telegram]\nbot_api = "local"\n', 1) + section)


class StoppedGateway:
    def __init__(self, *, stays=False):
        self.stopped = 0
        self.stays = stays  # launchd's stop gives up quietly: the process may still run

    async def stop(self):
        self.stopped += 1

    async def process(self):
        return "process-1" if self.stays or not self.stopped else None


async def test_a_restore_takes_the_token_and_stops_the_gateway(make_config, short_dir, tmp_path, monkeypatch):
    from klepa_core import db
    from klepa_core.events import EventLog

    cfg = channel_cfg(make_config, short_dir, tmp_path)
    app.init_layout(cfg)
    cfg.channel_token_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.channel_token_path.write_text("123:abc")  # a gateway that outlived Core may still hold it
    gateway = StoppedGateway()
    monkeypatch.setattr(app, "_gateway", lambda cfg: (None, gateway))
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    try:
        await app._quiet_channel(cfg, EventLog(conn))
        assert not cfg.channel_token_path.exists()
        assert gateway.stopped == 1
        assert "restore_gateway_stopped" in EventLog(conn).kinds()
    finally:
        conn.close()


async def test_a_restore_whose_gateway_will_not_stop_says_so(make_config, short_dir, tmp_path, monkeypatch):
    from klepa_core import db
    from klepa_core.events import EventLog

    cfg = channel_cfg(make_config, short_dir, tmp_path)
    app.init_layout(cfg)
    monkeypatch.setattr(app, "_gateway", lambda cfg: (None, StoppedGateway(stays=True)))
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    try:
        await app._quiet_channel(cfg, EventLog(conn))
        kinds = EventLog(conn).kinds()
        assert "restore_gateway_stop_unconfirmed" in kinds
        assert "restore_gateway_stopped" not in kinds
    finally:
        conn.close()


async def test_a_restore_whose_gateway_cannot_be_built_still_holds(make_config, short_dir, tmp_path, monkeypatch):
    from klepa_core import db
    from klepa_core.events import EventLog

    cfg = channel_cfg(make_config, short_dir, tmp_path)
    app.init_layout(cfg)

    def broken(cfg):
        raise ValueError("the reference table")

    monkeypatch.setattr(app, "_gateway", broken)
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    try:
        await app._quiet_channel(cfg, EventLog(conn))  # the hold must start all the same
        assert "restore_gateway_unknown" in EventLog(conn).kinds()
    finally:
        conn.close()


def test_cores_channel_gateway_gives_each_member_their_agent(make_config, short_dir, tmp_path):
    """#494: at its start Core stores each member's index and binds their messages to their own agent; a hold or an
    install, which run before Core, read what it stored."""
    from klepa_core import db
    from klepa_core.host import standins

    section = (
        f'\n[host]\nsocket = "{short_dir / "run" / "adapter.sock"}"\nruntime_dir = "{tmp_path / "runtime"}"\n'
        'model = "anthropic/claude-x-1"\nmode = "channel"\n'
    )
    cfg = make_config(text=BASE_CONFIG.replace("[telegram]\n", '[telegram]\nbot_api = "local"\n', 1) + section)
    owner, member = cfg.members
    expect, _ = app._gateway(cfg, indexes={owner.person_id: 4, member.person_id: 2})
    assert expect is not None
    peers = {b["match"]["peer"]["id"]: b["agentId"] for b in expect.policy["bindings"] if "peer" in b["match"]}
    assert peers == {str(owner.telegram_id): "m4", str(member.telegram_id): "m2"}
    app.init_layout(cfg)
    conn = db.connect(cfg.core_db_path)
    try:
        db.migrate(conn)
        stored = standins.assign(conn, cfg.members)
    finally:
        conn.close()
    expect, _ = app._gateway(cfg)  # no indexes given: the stored ones
    assert expect is not None
    assert sorted(expect.policy["agents.entries"]) == sorted(["main", *(f"m{k}" for k in stored.values())])


def test_channel_mode_puts_each_member_on_their_agent_and_probes_the_model_on_one(make_config, short_dir, tmp_path):
    """#494: Core stores the indexes at its start, routes each member's sessions to their agent, and runs the gate's
    model probe on the first member's, whose sign-in is inherited from main (spec 5.1)."""
    from klepa_core import botapi, db
    from klepa_core.alerts import Alerts
    from klepa_core.events import EventLog
    from klepa_core.gatekeeper.outbox import Outbox
    from klepa_core.host import standins
    from klepa_core.journal import InboundJournal

    cfg = channel_cfg(make_config, short_dir, tmp_path)
    app.init_layout(cfg)
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    botapi.set_mode(conn, "local", "use")  # the family bot on the own server, as channel mode needs
    events = EventLog(conn)
    journal = InboundJournal(tmp_path / "journal.db")
    try:
        alerts = Alerts(conn, None, events, cfg)
        host = app._host(
            cfg, conn, journal, None, Outbox(conn, None, events), alerts, events, "123:abc", None, frozenset
        )
        stored = standins.stored(cfg.core_db_path)
        first = cfg.members[0]
        assert host.supervisor.model_probe_agent == f"m{stored[first.person_id]}"
        for member in cfg.members:
            assert host.adapter.turns.agents.of(member.telegram_id) == f"m{stored[member.person_id]}"
    finally:
        journal.close()
        conn.close()


def test_core_says_once_at_start_when_a_members_search_is_keyword_only(make_config, short_dir, tmp_path, monkeypatch):
    """#494 part C (spec 5.4): the local search's files missing or changed: the owner hears why and what to run."""
    from klepa_core.host import memoryassets

    section = (
        f'\n[host]\nsocket = "{short_dir / "run" / "adapter.sock"}"\nruntime_dir = "{tmp_path / "runtime"}"\n'
        'model = "anthropic/claude-x-1"\nmode = "channel"\n'
    )
    local = BASE_CONFIG.replace("[telegram]\n", '[telegram]\nbot_api = "local"\n', 1)
    cfg = make_config(text=local + section)

    class Alerts:
        def __init__(self):
            self.raised = []

        def raise_(self, name, **fields):
            self.raised.append((name, fields))

    alerts = Alerts()
    assert app._memory_search(cfg, alerts) is False
    assert [name for name, _ in alerts.raised] == ["memory_search_degraded"]
    assert alerts.raised[0][1]["command"] == cfg.locale.command
    monkeypatch.setattr(memoryassets, "ready", lambda root: object())
    alerts.raised.clear()
    assert app._memory_search(cfg, alerts) is True
    assert alerts.raised == []


def test_search_with_no_key_is_told_to_the_owner(make_config, short_dir):
    """#63: people are named for web search and there is no key: Core starts without it, and the owner hears."""
    raised = []
    alerts = SimpleNamespace(raise_=lambda name, **fields: raised.append((name, fields)))
    section = f'\n[host]\nsocket = "{short_dir / "run" / "adapter.sock"}"\nmodel = "anthropic/claude-x-1"\n'
    text = channel_host(BASE_CONFIG + section)
    app._web_search(make_config(text=text), alerts)
    assert raised == []  # nobody is named
    text += '\n[web_search]\npeople = ["member"]\n'
    cfg = make_config(text=text)
    app._web_search(cfg, alerts)
    assert raised == [("web_search_no_key", {"command": cfg.locale.command, "config": str(cfg.locale.config_path)})]
    cfg.keys_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    cfg.brave_key_path.write_text("not-a-key")
    raised.clear()
    app._web_search(make_config(text=text), alerts)
    assert raised == []


def test_a_sent_answers_follow_ups_run_in_order_and_one_failing_holds_no_other():
    """#541: once OpenClaw sent an answer, the quick answers' buttons go on it first, then Core's lines and cards; a
    callback that raises leaves the others to run."""
    from klepa_core import app as core_app

    calls = []

    def fails(chat_id, reply_to, sent):
        calls.append("attach")
        raise RuntimeError("the database is locked")

    sent = core_app._each(fails, lambda *a: calls.append(("reminders", *a)), lambda *a: calls.append(("flows", *a)))
    sent(1, 10, 501)
    assert calls == ["attach", ("reminders", 1, 10, 501), ("flows", 1, 10, 501)]


async def test_old_searches_go_with_the_days_retention(core_db):
    """#63: what was searched is kept 30 days, and goes even when the voice notes' removal fails."""
    from zoneinfo import ZoneInfo

    import pytest

    from klepa_core.events import EventLog
    from klepa_core.host.websearch import WebSearches

    cfg, conn, _ = core_db
    events = EventLog(conn)
    WebSearches(conn, events, zone=ZoneInfo("UTC"), clock=lambda: 1.0).ask("member", "run-1", "call-1", "tide tables")
    WebSearches(conn, events, zone=ZoneInfo("UTC")).ask("member", "run-2", "call-2", "bus times")
    with pytest.raises(AttributeError):  # a store without its folder
        await app._voice_retention(cfg, SimpleNamespace(conn=conn, events=events), None, "2026-01-01")
    assert [row[0] for row in conn.execute("SELECT query FROM web_search_log")] == ["bus times"]


def test_a_restore_accepts_what_the_running_klepa_signs(make_config, short_dir, tmp_path):
    from klepa_core import botapi, db
    from klepa_core.alerts import Alerts
    from klepa_core.events import EventLog
    from klepa_core.gatekeeper.outbox import Outbox
    from klepa_core.journal import InboundJournal
    from klepa_core.keys import load_or_create_key
    from klepa_core.privacy import PrivacyJournal
    from klepa_core.restore import check_chain

    section = (
        f'\n[host]\nmodel = "anthropic/claude-test"\n'
        f'socket = "{short_dir / "run" / "adapter.sock"}"\nruntime_dir = "{tmp_path / "runtime"}"\n'
    )
    cfg = make_config(text=channel_host(BASE_CONFIG + section))
    app.init_layout(cfg)
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    botapi.set_mode(conn, "local", "use")
    events = EventLog(conn)
    journal = InboundJournal(tmp_path / "journal.db")
    try:
        alerts = Alerts(conn, None, events, cfg)
        parts = app._host(cfg, conn, journal, None, Outbox(conn, None, events), alerts, events, "1:a", None, frozenset)
        with db.transaction(conn):
            parts.tools.knowledge.journal.record("hide", "fact:k1", "shared", "owner")
        key = load_or_create_key(cfg.signing_key_path)  # as the mirror and `klepa restore` take it
        PrivacyJournal(conn, key).copy_pending(cfg.documents_dir)
        chain = check_chain(key, cfg.documents_dir, None)
        assert (len(chain.apply), chain.broken_at, len(chain.extra_hides)) == (1, None, 0)
    finally:
        journal.close()
        conn.close()
