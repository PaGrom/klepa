import shutil
import subprocess
import tempfile
from pathlib import Path

import aiohttp
import pytest

from faketg import FakeTelegram
from helpers import BASE_CONFIG, SERVICE_TOKEN, TEST_TOKEN
from klepa_core import db, macos
from klepa_core.config import load_config
from klepa_core.host import gateway
from klepa_core.journal import InboundJournal
from klepa_core.telegram.client import BotApi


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
    import os

    from helpers import live_suite_refusal

    refusal = live_suite_refusal(os.environ, getattr(config.option, "numprocesses", None))
    if refusal:
        raise pytest.UsageError(refusal)


def pytest_sessionfinish(session, exitstatus):
    """After a live gateway run, once every worker is done: no test's gateway agent may stay loaded."""
    import os
    import subprocess

    from helpers import agents_left_behind

    if hasattr(session.config, "workerinput") or not os.environ.get("KLEPA_TEST_RUNTIME"):
        return
    listed = subprocess.run(["launchctl", "list"], capture_output=True, text=True, check=False).stdout
    left = agents_left_behind(listed)
    if left:
        session.config.get_terminal_writer().line(f"live tests left these agents loaded: {', '.join(left)}", red=True)
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
