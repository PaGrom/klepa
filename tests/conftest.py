import asyncio
import importlib
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import aiohttp
import pytest
from _pytest.runner import runtestprotocol

from faketg import FakeTelegram
from helpers import BASE_CONFIG, LIVE_SUITES, SERVICE_TOKEN, TEST_TOKEN
from klepa_core import db, durable, macos
from klepa_core.config import load_config
from klepa_core.host import gateway
from klepa_core.journal import InboundJournal
from klepa_core.telegram.client import BotApi
from weekfakes import WeekOnRequest

# what takes Core's flushes by name: loaded here, so that none is first loaded in a test and keeps the quick ones
for _module in ("journal", "privacy", "restore", "snapshot"):
    importlib.import_module(f"klepa_core.{_module}")


@pytest.fixture
def install(tmp_path):
    """Directories and a 0600 token file for a test installation."""
    data_dir = tmp_path / "data"
    data_dir.mkdir(mode=0o700)
    keys = data_dir / "keys"
    keys.mkdir(mode=0o700)
    token_file = keys / "family-bot.token"
    token_file.write_text(TEST_TOKEN)
    token_file.chmod(0o600)
    service_token_file = keys / "service-bot.token"
    service_token_file.write_text(SERVICE_TOKEN)
    service_token_file.chmod(0o600)
    documents_dir = tmp_path / "documents"
    documents_dir.mkdir()
    return {
        "data_dir": data_dir,
        "documents_dir": documents_dir,
        "token_file": token_file,
        "service_token_file": service_token_file,
        "tmp": tmp_path,
    }


@pytest.fixture
def make_config(install):
    def make(api_root="https://api.telegram.org", text=None):
        body = (text or BASE_CONFIG).format(
            api_root=api_root,
            data_dir=install["data_dir"],
            documents_dir=install["documents_dir"],
            token_file=install["token_file"],
        )
        path = install["tmp"] / "config.toml"
        path.write_text(body, encoding="utf-8")
        return load_config(path)

    return make


@pytest.fixture
def short_dir():
    """A short directory for Unix sockets: their path holds 104 bytes on macOS, and tmp_path is longer."""
    path = Path(tempfile.mkdtemp(prefix="klepa-", dir="/tmp"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def core_db(tmp_path, make_config):
    """A migrated and seeded core.db with its inbound journal, for units that work on both."""
    cfg = make_config()
    conn = db.connect(tmp_path / "core.db")
    db.migrate(conn)
    db.seed(conn, cfg)
    journal = InboundJournal(tmp_path / "inbound-journal.db")
    yield cfg, conn, journal
    journal.close()
    conn.close()


@pytest.fixture
async def fake_tg():
    telegram = FakeTelegram(token=TEST_TOKEN)
    await telegram.start()
    yield telegram
    await telegram.stop()


@pytest.fixture
async def api(fake_tg):
    async with aiohttp.ClientSession() as session:
        yield BotApi(session, fake_tg.url, TEST_TOKEN)


@pytest.fixture
async def service_tg():
    telegram = FakeTelegram(token=SERVICE_TOKEN, username="klepa_service_test_bot")
    await telegram.start()
    yield telegram
    await telegram.stop()


@pytest.fixture
async def service_api(service_tg):
    async with aiohttp.ClientSession() as session:
        yield BotApi(session, service_tg.url, SERVICE_TOKEN)


_TEMPLATE: sqlite3.Connection | None = None
_TEMPLATE_LOCK = threading.Lock()


def _migration_steps() -> dict[str, object]:
    """Everything db.migrate runs: a test that holds a step back (an old schema's fixture) patches one of these."""
    from klepa_core.migrations import v31

    steps = {name: getattr(db, name) for name in dir(db) if name.startswith(("SCHEMA_V", "_v"))}
    steps["v31.migrate_reminders"] = v31.migrate_reminders
    import klepa_core.merge as merge

    steps["latin_copy"], steps["merge.merge_all"] = db.latin_copy, merge.merge_all  # what V11 and V12 call
    return steps


_ORIGINAL_STEPS: dict[str, object] = {}
_real_migrate = db.migrate


def _template_migrate(conn: sqlite3.Connection) -> int:
    """#478: a fresh database gets a copy of one migrated template instead of every step again (0.6 s a test). Any
    patched step, or a database that is not empty, takes the real path, so the migration tests test migrating."""
    global _TEMPLATE
    fresh = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type = 'table'").fetchone()[0] == 0
    steps = _migration_steps()
    if not fresh or any(steps[name] is not original for name, original in _ORIGINAL_STEPS.items()):
        return _real_migrate(conn)
    with _TEMPLATE_LOCK:  # a setup step migrates from a worker thread
        if _TEMPLATE is None:
            template = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
            _real_migrate(template)
            _TEMPLATE = template
        _TEMPLATE.backup(conn)
    conn.execute("PRAGMA foreign_keys=ON")  # as the real migration leaves even a raw connection (review of #512)
    return int(conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0])


@pytest.fixture(autouse=True)
def migrate_from_a_template(monkeypatch):
    if not _ORIGINAL_STEPS:  # the first test, before any test could patch a step: collection imported everything
        _ORIGINAL_STEPS.update(_migration_steps())
    monkeypatch.setattr(db, "migrate", _template_migrate)


_real_connect, _real_flush = db.connect, durable.full_fsync


def _connect_unflushed(path: Path) -> sqlite3.Connection:
    conn = _real_connect(path)
    conn.execute("PRAGMA synchronous=OFF")
    return conn


def _flush_nothing(fd: int) -> None:
    os.fstat(fd)  # a closed file is an error still


@pytest.fixture(autouse=True)
def no_flushes(request, monkeypatch):
    """#478: Core flushes every write through the disk's own cache, for a power cut. No test here can cut the power (a
    killed process loses nothing it wrote), yet the four workers spent half of the plain suite waiting for the disk.
    The tests of the flushes themselves are marked `flushes`; the live suites keep them all, as a family's Core does."""
    if any(os.environ.get(name) for name in LIVE_SUITES) or request.node.get_closest_marker("flushes"):
        return
    for name, module in list(sys.modules.items()):  # each module that took the name with `from .db import connect`
        if name.startswith("klepa_core."):
            if getattr(module, "connect", None) is _real_connect:
                monkeypatch.setattr(module, "connect", _connect_unflushed)
            if getattr(module, "full_fsync", None) is _real_flush:
                monkeypatch.setattr(module, "full_fsync", _flush_nothing)


@pytest.fixture(autouse=True)
def no_summary_of_its_own(monkeypatch):
    if (app := sys.modules.get("klepa_core.app")) is not None:  # collection imported it for whoever runs a service
        monkeypatch.setattr(app, "Week", WeekOnRequest)


@pytest.fixture(autouse=True)
def no_asset_download(monkeypatch):
    """No test downloads the local search's llama-server and model (#494 part C; the owner approves that download):
    the real fetch is refused, so a live stand's search is keyword-only, as a family's without the assets. A test's
    own fake fetch still runs."""
    from klepa_core.host import memoryassets
    from klepa_core.host import runtime as rt

    real = memoryassets.ensure

    def guarded(root, *, fetch=None, **kw):
        if memoryassets.ready(root) is not None:  # fetched before, with the owner's approval: nothing is downloaded
            return real(root, fetch=fetch, **kw)
        if fetch is None or fetch is rt._fetch:
            raise memoryassets.AssetError("tests never download the memory assets")
        return real(root, fetch=fetch, **kw)

    monkeypatch.setattr(memoryassets, "ensure", guarded)


@pytest.fixture(autouse=True)
def no_launchctl_or_tmutil(monkeypatch, tmp_path_factory):
    """No test ever changes the machine's launchd agents or Time Machine settings, the gateway's included: launchctl
    is faked, and the launch agents folder is a test's own (a CLI test of `service uninstall` once deleted the real
    klepa.core.plist on every run, so Core did not come back after a reboot)."""

    def pretend(argv):
        return subprocess.CompletedProcess(list(argv), 0, stdout="", stderr="")

    agents = tmp_path_factory.mktemp("LaunchAgents")
    monkeypatch.setattr(macos, "_run", pretend)
    monkeypatch.setattr(macos, "_agents", lambda agents_dir: agents_dir or agents)
    monkeypatch.setattr(gateway, "_run", lambda argv, **kwargs: pretend(argv))


def pytest_configure(config):
    from helpers import agents_of_run, live_suite_refusal

    agents_of_run()  # named before the workers start
    refusal = live_suite_refusal(os.environ, getattr(config.option, "numprocesses", None))
    if refusal:
        raise pytest.UsageError(refusal)


@pytest.fixture(scope="session", autouse=True)
def no_gateway_is_left():
    """The gateway this worker kept between two live tests goes with its last one."""
    yield
    if os.environ.get("KLEPA_TEST_RUNTIME"):
        import keptgateway

        asyncio.run(keptgateway.drop())


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    from helpers import silent_hang

    not_up = False
    if call.when == "call" and os.environ.get("KLEPA_TEST_RUNTIME"):
        import keptgateway

        if keptgateway.SPENT:
            item.user_properties.append(("spent", dict(keptgateway.SPENT)))
            keptgateway.SPENT.clear()
        not_up = call.excinfo is not None and call.excinfo.errisinstance(keptgateway.NotUp)
    report = yield
    if not_up:
        report.not_up = str(call.excinfo.value)  # a text: it goes to xdist's controller
    why = silent_hang(os.environ, call.duration) if report.passed else None
    if why:
        report.outcome, report.longrepr = "failed", f"{item.nodeid} ({call.when}): {why}"
    return report


STARTED_AGAIN = "started again"


def pytest_runtest_protocol(item, nextitem):
    """A live test whose gateway was too slow to come up has checked nothing of its own yet: it runs once more, and the
    run's last line counts it (#834). Any other failure, and a second start that is too slow, stands."""
    if not os.environ.get("KLEPA_TEST_RUNTIME"):
        return None
    where = {"nodeid": item.nodeid, "location": item.location}
    item.ihook.pytest_runtest_logstart(**where)
    reports = runtestprotocol(item, log=False, nextitem=nextitem)
    again = any(hasattr(report, "not_up") for report in reports) and all(
        report.passed or hasattr(report, "not_up") for report in reports
    )
    for report in reports:
        if again and report.when == "call":
            report.outcome = STARTED_AGAIN
            dict(report.user_properties).get("spent", {})["again"] = True
        item.ihook.pytest_runtest_logreport(report=report)
    if again:
        item._report_sections.clear()  # the first start's log is in its own report
        runtestprotocol(item, nextitem=nextitem)
    item.ihook.pytest_runtest_logfinish(**where)
    return True


def pytest_report_teststatus(report):
    return (STARTED_AGAIN, "S", "STARTED AGAIN") if report.outcome == STARTED_AGAIN else None


def pytest_collection_modifyitems(items):
    import os

    if os.environ.get("KLEPA_TEST_RUNTIME"):
        from keptgateway import in_order

        items[:] = in_order(items)


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_make_scheduler(config, log):
    import os

    if not os.environ.get("KLEPA_TEST_RUNTIME") or config.getvalue("dist") not in ("load", "worksteal"):
        return None  # worksteal: pyproject.toml's own choice for the plain suite
    from keptgateway import FromBothEnds

    return FromBothEnds(config, log)


def pytest_terminal_summary(terminalreporter):
    """After a live run: where its time went, test by test (#478)."""
    done = [report for reports in terminalreporter.stats.values() for report in reports]
    calls = [report for report in done if getattr(report, "when", None) == "call"]
    if not any("spent" in dict(report.user_properties) for report in calls):
        calls = []  # no live run
    spent = [  # the exam's tests have a stand of their own, which does not split its seconds
        (report.nodeid, report.duration, dict(report.user_properties).get("spent", {}))
        for report in calls
        if "spent" in dict(report.user_properties) or "test_exam_live.py" in report.nodeid
    ]
    again = terminalreporter.stats.get(STARTED_AGAIN, [])
    if again:
        terminalreporter.section("tests run again: their gateway was too slow to come up")
        for report in again:
            terminalreporter.line(f"{report.nodeid}: {report.not_up}")
            terminalreporter.line(report.capstdout)  # what Core and the gateway did (keptgateway.tell)
    if spent:
        from keptgateway import table

        terminalreporter.section("the live tests' seconds")
        for line in table(spent):
            terminalreporter.line(line)


def pytest_sessionfinish(session, exitstatus):
    """After a live gateway run, once every worker is done: no test's gateway agent may stay loaded."""
    from helpers import agents_left_behind

    if hasattr(session.config, "workerinput") or not os.environ.get("KLEPA_TEST_RUNTIME"):
        return
    if shutil.which("launchctl") is None:  # Linux, where no gateway of the live tests can start
        return
    listed = subprocess.run(["launchctl", "list"], capture_output=True, text=True, check=False).stdout
    left = agents_left_behind(listed)
    writer = session.config.get_terminal_writer()
    others = [label for label in agents_left_behind(listed, "klepa.gateway.test-") if label not in left]
    if others:
        writer.line(f"gateways of another run beside this one, or of one that was killed: {', '.join(others)}")
    if left:
        writer.line(
            f"live tests left these agents loaded: {', '.join(left)}. Each takes some 700 MB; unload it:", red=True
        )
        for label in left:
            writer.line(f"  launchctl bootout gui/{os.getuid()}/{label}", red=True)
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.fixture
def channel_config(make_config, fake_tg, short_dir, tmp_path):
    """#442 PR 2: a config in channel mode on Core's own gateway, the family bot on the fake Telegram as its own Bot
    API server (tests/channelcore.py). `base` and `extra` as for make_config's text."""
    from channelcore import CHANNEL_SECTION, channel_telegram
    from helpers import free_ports

    def build(*, base=None, extra=""):
        proxy_port, gateway_port = free_ports(2)  # all different (#574)
        section = CHANNEL_SECTION.format(
            socket=short_dir / "run" / "adapter.sock",
            runtime=tmp_path / "runtime",
            proxy_port=proxy_port,
            gateway_port=gateway_port,
        )
        return make_config(api_root=fake_tg.url, text=channel_telegram(base or BASE_CONFIG, fake_tg) + section + extra)

    return build
