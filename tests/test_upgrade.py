"""An upgrade's parts (the installer design, section 6): the agent's python, the gate, copies aside, pruning."""

from __future__ import annotations

import dataclasses
import functools
import hashlib
import json
import os
import plistlib
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from helpers import BASE_CONFIG, with_host
from klepa_core import __main__ as cli
from klepa_core import __version__, db, macos, upgrade, upgrade_job
from klepa_core.app import acquire_lock
from klepa_core.host.limits import used_up_until
from klepa_core.host.runtime import HostRuntimeError
from klepa_core.watchdog import BRIEF_NAME, write_private_json

SINCE = 1_800_000_000.0


def test_the_core_python_is_the_one_the_agent_names(tmp_path):
    agents = tmp_path / "agents"
    agents.mkdir()
    python = tmp_path / "Klepa" / "venv-0.2.0" / "bin" / "python"
    plist = macos.plist_for(tmp_path / "config.toml", python, tmp_path / "logs", "family")
    (agents / "klepa.family.core.plist").write_bytes(plistlib.dumps(plist))
    assert upgrade.core_python("family", agents) == python
    assert upgrade.core_config("family", agents) == tmp_path / "config.toml"
    with pytest.raises(upgrade.UpgradeError, match="not installed"):
        upgrade.core_python("other", agents)


def test_versions_are_read_from_each_python():
    seen = []

    def run(argv, **kwargs):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="0.3.0\n", stderr="")

    assert upgrade.installed_version(upgrade.Path("/v/bin/python"), run) == "0.3.0"
    assert upgrade.runtime_pins(upgrade.Path("/v/bin/python"), run) == "0.3.0"
    assert all(argv[:2] == ["/v/bin/python", "-I"] for argv in seen)
    assert all(pin in seen[1][-1] for pin in ("NODE_VERSION", "OPENCLAW_VERSION", "lock_tag()"))


def test_a_python_that_cannot_answer_is_an_error():
    def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="no module")

    with pytest.raises(upgrade.UpgradeError, match="cannot tell its Klepa version"):
        upgrade.installed_version(upgrade.Path("/v/bin/python"), run)


def _brief(**fields):
    base = {"version": 1, "beat_at": SINCE + 30, "core_version": "0.3.0", "host": "RUNNING"}
    base.update(fields)
    return base


@pytest.mark.parametrize(
    ("brief", "has_host", "passed"),
    [
        (_brief(), True, True),
        (_brief(host=None), False, True),
        (_brief(core_version=__version__ if __version__ != "0.3.0" else "0.2.0"), True, False),
        (_brief(beat_at=SINCE - 1), True, False),
        (_brief(host="HOLD"), True, False),
        ({"version": 1, "beat_at": SINCE + 30}, False, False),  # an old Core's brief
        (None, True, False),
    ],
)
def test_a_stale_or_other_versions_brief_never_passes_the_gate(brief, has_host, passed):
    assert upgrade.gate_passed(brief, "0.3.0", SINCE, has_host) is passed


@pytest.mark.parametrize(
    ("brief", "reason"),
    [
        (_brief(host="STOPPED", host_reason="no_heartbeat"), "no_heartbeat"),
        (_brief(host="STARTING", host_reason=None), None),
        (_brief(host="STARTING"), None),
        (_brief(host_reason=["x"]), None),
        (_brief(beat_at=SINCE - 1, host_reason="old"), None),  # the old Core's
        (_brief(core_version="0.2.0", host_reason="old"), None),
        (None, None),
    ],
)
def test_the_reason_is_the_new_cores_own(brief, reason):
    assert upgrade.gate_reason(brief, "0.3.0", SINCE) == reason


def test_waiting_for_the_gate_gives_up_after_ten_minutes(tmp_path):
    now = [SINCE]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    write_private_json(tmp_path / BRIEF_NAME, _brief(host="HOLD"))
    assert not upgrade.wait_for_gate(tmp_path, "0.3.0", SINCE, True, clock=lambda: now[0], sleep=sleep)
    assert now[0] - SINCE >= upgrade.GATE_SECONDS
    assert set(sleeps) == {upgrade.GATE_POLL_SECONDS}


def test_the_gate_passes_as_soon_as_the_brief_says_so(tmp_path):
    now = [SINCE]

    def sleep(seconds):
        now[0] += seconds
        write_private_json(tmp_path / BRIEF_NAME, _brief(beat_at=now[0]))

    assert upgrade.wait_for_gate(tmp_path, "0.3.0", SINCE, True, clock=lambda: now[0], sleep=sleep)
    assert now[0] == SINCE + upgrade.GATE_POLL_SECONDS


def _tables(path):
    conn = sqlite3.connect(path)
    try:
        return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()


def _make_db(path, table):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(f"CREATE TABLE {table}(x)")
    conn.commit()
    return conn


def test_a_copy_aside_restores_both_databases_over_a_migrated_schema(make_config):
    cfg = make_config()
    for path in (cfg.core_db_path, cfg.journal_path):
        _make_db(path, "t").close()
    aside = upgrade.copy_aside(cfg, "0.2.0", with_host_state=False, clock=lambda: SINCE)
    assert aside.parent == cfg.data_dir
    assert aside.name.startswith("before-upgrade-0.2.0-")
    assert oct(aside.stat().st_mode & 0o777) == "0o700"
    stale = {}
    for path in (cfg.core_db_path, cfg.journal_path):
        conn = _make_db(path, "u")  # the new Core's migration
        stale[path] = open(f"{path}-wal", "rb").read()  # noqa: SIM115
        conn.close()
    for path, wal in stale.items():  # a Core that did not close cleanly leaves its WAL behind
        with open(f"{path}-wal", "wb") as handle:
            handle.write(wal)
    upgrade.restore_aside(cfg, aside)
    for path in (cfg.core_db_path, cfg.journal_path):
        assert _tables(path) == {"t"}
        assert not os.path.exists(f"{path}-wal")
        assert not os.path.exists(f"{path}-shm")


def test_the_host_state_is_copied_only_when_asked(make_config):
    cfg = make_config()
    _make_db(cfg.core_db_path, "t").close()
    state = cfg.host_dir / "state"
    state.mkdir(parents=True)
    (state / "state.version").write_text("2026.10.33\n")
    plain = upgrade.copy_aside(cfg, "0.2.0", with_host_state=False, clock=lambda: SINCE)
    assert not (plain / "host-state").exists()
    kept = upgrade.copy_aside(cfg, "0.2.0", with_host_state=True, clock=lambda: SINCE + 1)
    (state / "state.version").write_text("2026.12.1\n")
    (state / "new-file").write_text("x")
    upgrade.restore_aside(cfg, kept)
    assert (state / "state.version").read_text() == "2026.10.33\n"
    assert not (state / "new-file").exists()


def test_a_missing_journal_is_no_error(make_config):
    cfg = make_config()
    _make_db(cfg.core_db_path, "t").close()
    aside = upgrade.copy_aside(cfg, "0.2.0", with_host_state=False, clock=lambda: SINCE)
    upgrade.restore_aside(cfg, aside)
    assert not cfg.journal_path.exists()


def test_prune_keeps_the_two_venvs_in_use_and_never_an_instances_folder(tmp_path):
    root, data = tmp_path / "Klepa", tmp_path / "data"
    for name in ("venv", "venv-0.2.0", "venv-0.3.0", "venv-0.4.0", "venv-x", "family", "python"):
        (root / name).mkdir(parents=True)
    (root / "venv-0.1.0").write_text("a file, not a venv")
    for stamp in ("20261201T000000Z", "20261202T000000Z", "20261203T000000Z"):
        (data / f"before-upgrade-0.2.0-{stamp}").mkdir(parents=True)
    removed = upgrade.prune(root, data, keep=[root / "venv-0.4.0", root / "venv-0.3.0"])
    assert sorted(p.name for p in removed) == ["before-upgrade-0.2.0-20261201T000000Z", "venv", "venv-0.2.0"]
    assert sorted(p.name for p in root.iterdir()) == ["family", "python", "venv-0.1.0", "venv-0.3.0", "venv-0.4.0",
                                                      "venv-x"]  # fmt: skip
    assert len(list(data.iterdir())) == 2


# ---- the gateway's older runtimes (#115) -----------------------------------------------------------------------------
NODES = ("node-v24.21.0", "node-v24.22.3", "node-v24.24.0")
CLAWS = (
    "openclaw-2026.9.4-a544ab5eb58b", "openclaw-2026.10.33-dbb169cda897", "openclaw-2026.12.16-9cdac4466f37",
)  # fmt: skip
OTHERS = (
    "adapter", "bin", "downloads", "memory", "node-v24.21.0.partial", "node", "openclaw-notes", "openclaw-2026.9.4",
    "node-v24.21", "my-node-v24.21.0", "openclaw-2026.9.4-a544ab5eb58b-old", "openclaw-2026.9.4-a544ab5eb58",
)  # fmt: skip


@pytest.fixture
def runtimes(world, monkeypatch):
    """An install on its third runtime, with other things in the same folder; each folder made a day after the last."""

    def make(**kwargs):
        w = world(own_gateway=True, **kwargs)
        folder = w.root / "openclaw"
        w.cfg = dataclasses.replace(w.cfg, host=dataclasses.replace(w.cfg.host, runtime_dir=folder))
        made = {}
        for names in (NODES, CLAWS, OTHERS):
            for day, name in enumerate(names):
                (folder / name / "inside").mkdir(parents=True)
                made[name] = SINCE + day * 86400
        monkeypatch.setattr(upgrade, "_made", lambda path: made[path.name])
        w.folders = ([NODES[1], CLAWS[1]], [NODES[2], CLAWS[2]])
        w.folder, w.made = folder, made
        return w

    return make


def _left(w):
    return {path.name for path in w.folder.iterdir()} - set(OTHERS)


ALL = set(NODES) | set(CLAWS)


def test_an_upgrade_removes_the_runtimes_neither_kept_version_uses(runtimes):
    w = runtimes()
    assert w.go() is upgrade.Outcome.UPGRADED
    assert _left(w) == {*NODES[1:], *CLAWS[1:]}
    assert {path.name for path in w.folder.iterdir()} >= set(OTHERS)
    log = (w.cfg.data_dir / "logs" / "upgrade.log").read_text()
    assert f"removed {w.folder / NODES[0]}" in log


def test_a_rolled_back_upgrade_removes_no_runtime(runtimes):
    w = runtimes(gate=False)
    assert w.go() is upgrade.Outcome.ROLLED_BACK
    assert _left(w) == ALL


@pytest.mark.parametrize(
    "ps",
    [
        None,  # what runs cannot be told
        f"/x/runtime/{NODES[0]}/bin/node /x/openclaw.mjs gateway",  # a test's gateway, through a link of its own
        f"node /x/{CLAWS[0]}/node_modules/openclaw/openclaw.mjs",
    ],
)
def test_no_runtime_goes_while_an_older_one_is_in_use(runtimes, ps):
    """A process may show its Node and not its OpenClaw, so one of them in use keeps them all."""
    w = runtimes()
    w.ps = ps
    assert w.go() is upgrade.Outcome.UPGRADED
    assert _left(w) == ALL


@pytest.mark.parametrize("name", ["openclaw-2027.1.5-a544ab5eb58b", "node-v25.0.1", "node-v24.100.0"])
def test_a_runtime_of_a_version_to_come_stays(runtimes, name):
    """Live tests of a coming version build into the test install's folder; it may be older than the last release."""
    w = runtimes()
    (w.folder / name).mkdir()
    w.made[name] = SINCE - 86400
    w.go()
    assert _left(w) == {*NODES[1:], *CLAWS[1:], name}


@pytest.mark.parametrize(("days", "stays"), [(-1, False), (1, True)])
def test_the_same_openclaw_with_another_lockfile_goes_by_when_it_was_made(runtimes, days, stays):
    w = runtimes()
    name = "openclaw-2026.12.16-000000000000"
    (w.folder / name).mkdir()
    w.made[name] = w.made[CLAWS[2]] + days * 86400
    w.go()
    assert (w.folder / name).exists() is stays


def test_an_old_openclaw_goes_when_the_node_stays_the_same(world):
    """The usual upgrade. The folder of a Node carries its archive's date, on macOS as the day it was made too, so the
    current Node looks older than every OpenClaw here."""
    w = world(own_gateway=True)
    folder = w.root / "openclaw"
    w.cfg = dataclasses.replace(w.cfg, host=dataclasses.replace(w.cfg.host, runtime_dir=folder))
    for name in (NODES[2], *CLAWS):
        (folder / name).mkdir(parents=True)
    os.utime(folder / NODES[2], (SINCE - 90 * 86400,) * 2)
    w.folders, w.folder = ([NODES[2], CLAWS[1]], [NODES[2], CLAWS[2]]), folder
    assert w.go() is upgrade.Outcome.UPGRADED
    assert _left(w) == {NODES[2], *CLAWS[1:]}


def test_a_version_that_cannot_name_its_folders_keeps_them_all(runtimes):
    w = runtimes()
    w.folders = ([], [NODES[2], CLAWS[2]])
    w.go()
    assert _left(w) == ALL


def test_the_wrappers_runtime_stays(runtimes):
    w = runtimes()
    (w.folder / "bin" / "klepa-openclaw").write_text(f"exec {w.folder / NODES[0]}/bin/node\n")
    w.go()
    assert _left(w) == {*NODES, *CLAWS[1:]}


def test_a_link_and_what_it_points_to_stay(runtimes, tmp_path):
    w = runtimes()
    elsewhere = tmp_path / "elsewhere"
    (w.folder / NODES[0]).rename(elsewhere)
    (w.folder / NODES[0]).symlink_to(elsewhere)
    w.go()
    assert (w.folder / NODES[0]).is_symlink()
    assert (elsewhere / "inside").is_dir()


def _another_install(w, tmp_path, config):
    other = tmp_path / "other.toml"
    if config is not None:
        other.write_text(config)
    plist = macos.plist_for(other, w.old_py, tmp_path / "logs", "other")
    (w.agents / "klepa.other.core.plist").write_bytes(plistlib.dumps(plist))


@pytest.mark.parametrize("config", ["[host]\nruntime_dir = '{folder}'\n", "not toml [", None])
def test_a_folder_another_install_shares_or_may_share_is_left_whole(runtimes, tmp_path, config):
    w = runtimes()
    _another_install(w, tmp_path, None if config is None else config.replace("{folder}", str(w.folder)))
    assert w.go() is upgrade.Outcome.UPGRADED
    assert _left(w) == ALL


def test_another_install_with_a_folder_of_its_own_does_not_matter(runtimes, tmp_path):
    w = runtimes()
    _another_install(w, tmp_path, "[host]\nport = 1\n")
    w.go()
    assert _left(w) == {*NODES[1:], *CLAWS[1:]}


def test_a_runtime_folder_the_config_chose_is_not_touched(runtimes, tmp_path):
    w = runtimes()
    chosen = tmp_path / "chosen"
    w.folder.rename(chosen)
    w.cfg = dataclasses.replace(w.cfg, host=dataclasses.replace(w.cfg.host, runtime_dir=chosen))
    w.folder = chosen
    w.go()
    assert _left(w) == ALL


def test_a_removal_that_stopped_halfway_is_finished_by_the_next(runtimes):
    w = runtimes()
    half = w.folder / f"{CLAWS[0]}.removing"
    (w.folder / CLAWS[0]).rename(half)
    w.go()
    assert not half.exists()


def test_a_removal_that_fails_never_undoes_the_upgrade(runtimes, monkeypatch):
    """The owner was told the upgrade is done by then."""

    w = runtimes()
    rmtree = upgrade.shutil.rmtree

    def refused(path, *args, **kwargs):
        if Path(path).is_relative_to(w.root):
            raise PermissionError(1, "Operation not permitted")
        rmtree(path, *args, **kwargs)

    monkeypatch.setattr(upgrade.shutil, "rmtree", refused)
    (w.root / "venv-0.1.0").mkdir()
    assert w.go() is upgrade.Outcome.UPGRADED
    assert (news(w)["key"], news(w)["values"]) == ("upgrade_done", {"version": NEW})


def test_core_finds_the_version_an_upgrade_came_from(world):
    """#1267: what is new is counted from there; the word of the upgrade itself does not say it."""
    w = world()
    assert w.go() is upgrade.Outcome.UPGRADED
    assert upgrade_job.came_from(w.cfg) == OLD


def test_a_log_that_cannot_be_written_never_undoes_the_upgrade(runtimes, monkeypatch):
    """The review of #115: the line about a failed removal failed too, and a finished upgrade was rolled back."""
    w = runtimes()
    (w.root / "venv-0.1.0").mkdir()
    write = upgrade._Steps.__call__

    def full(self, line):
        if line.startswith(("removed", "some old files stay")):
            raise OSError(28, "No space left on device")
        write(self, line)

    monkeypatch.setattr(upgrade._Steps, "__call__", full)
    assert w.go() is upgrade.Outcome.UPGRADED
    assert (news(w)["key"], news(w)["values"]) == ("upgrade_done", {"version": NEW})


def test_each_version_names_its_own_runtime_folders():
    from klepa_core.host.runtime import Runtime

    runtime = Runtime(Path("/"))
    names = upgrade.runtime_folders(Path(sys.executable), upgrade._run)
    assert names == {runtime.node_dir.name, runtime.openclaw_dir.name}
    assert all(upgrade.RUNTIME.fullmatch(name) for name in names)


# The whole upgrade, against a fake Mac: launchctl, the pythons of each venv, install.sh and GitHub.

OLD, NEW = "0.2.0", "0.3.0"


class World:
    def __init__(
        self, cfg, tmp_path, *, gate=True, new_version=NEW, pins=("2026.10.33", "2026.10.33"), fail=(), slow=0.0,
        raises=None,
    ):  # fmt: skip
        self.cfg, self.gate, self.new_version, self.pins, self.fail = cfg, gate, new_version, pins, set(fail)
        self.slow, self.raises = slow, raises  # seconds a host install takes; (words in argv, exception) to raise
        self.folders = ([], [])  # the runtime folders the old and the new version name
        self.ps = "/sbin/launchd\n"  # what runs on this Mac; None: ps fails
        self.usage = {}  # what the running gateway says of the account's usage limits, or how the call fails
        self.pending = None  # a gate the new Core passes only after the first poll
        self.root = tmp_path / "Klepa"
        self.agents = tmp_path / "agents"
        self.agents.mkdir()
        self.old_py = self.root / "venv" / "bin" / "python"
        self.new_py = self.root / f"venv-{NEW}" / "bin" / "python"
        self.config_path = tmp_path / "config.toml"
        plist = macos.plist_for(self.config_path, self.old_py, tmp_path / "logs", cfg.instance)
        (self.agents / f"{upgrade.label(cfg.instance, 'core')}.plist").write_bytes(plistlib.dumps(plist))
        self.old_py.parent.mkdir(parents=True)
        self.calls: list[list[str]] = []
        self.sent: list[tuple[str, int, str]] = []
        self.now = [SINCE]
        script = b"#!/bin/bash\necho install.sh\n"
        self.files = {
            "install.sh": script,
            "SHA256SUMS": f"{hashlib.sha256(script).hexdigest()}  install.sh\n".encode(),
        }
        write_private_json(
            cfg.data_dir / BRIEF_NAME,
            {"version": 1, "beat_at": SINCE - 10, "chat_id": 4242, "api_root": "https://api.test",
             "core_version": OLD, "host": "RUNNING"},
        )  # fmt: skip
        _make_db(cfg.core_db_path, "t").close()

    def get(self, url):
        if url == upgrade.releases.LATEST_URL:
            return json.dumps({"tag_name": f"v{NEW}", "html_url": "u", "body": ""}).encode()
        return self.files[url.rsplit("/", 1)[1]]

    def send(self, url, chat_id, text):
        self.sent.append((url, chat_id, text))
        return True

    def clock(self):
        return self.now[0]

    def sleep(self, seconds):
        self.now[0] += seconds
        if self.pending is not None:
            write_private_json(self.cfg.data_dir / BRIEF_NAME, {**self.pending, "beat_at": self.now[0]})
            self.pending = None

    def __call__(self, argv, **kwargs):
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        code, out = 0, ""
        if self.raises is not None and self.raises[0] in " ".join(argv):
            raise self.raises[1]
        if argv[0] == "ps":
            return subprocess.CompletedProcess(argv, 0 if self.ps is not None else 1, stdout=self.ps or "", stderr="")
        if argv[:2] == ["launchctl", "print"]:  # an agent booted out is no longer loaded
            return subprocess.CompletedProcess(argv, 113, stdout="", stderr="not found")
        if argv[1:5] == ["-m", "klepa_core", "host", "install"]:
            self.now[0] += self.slow
        if argv[0] == "/bin/bash":
            self.new_py.parent.mkdir(parents=True)
            out = f"{self.new_py}\n"
        elif argv[1:3] == ["-I", "-c"]:
            new = argv[0] == str(self.new_py)
            if "openclaw_dir" in argv[3]:
                out = json.dumps(self.folders[1] if new else self.folders[0])
            elif "OPENCLAW_VERSION" in argv[3]:
                out = self.pins[1] if new else self.pins[0]
            else:
                out = self.new_version if new else OLD
        elif argv[1:5] == ["-m", "klepa_core", "service", "install"]:
            new = argv[0] == str(self.new_py)
            if new and self.gate:
                _make_db(self.cfg.core_db_path, "migrated").close()
                brief = json.loads((self.cfg.data_dir / BRIEF_NAME).read_text())
                brief.update(core_version=NEW, beat_at=self.now[0] + 1, host="RUNNING")
                if self.slow:
                    self.pending = brief
                else:
                    write_private_json(self.cfg.data_dir / BRIEF_NAME, brief)
            elif new:
                _make_db(self.cfg.core_db_path, "migrated").close()
        if any(word in " ".join(argv) for word in self.fail):
            code = 1
        return subprocess.CompletedProcess(argv, code, stdout=out, stderr="boom" if code else "")

    def go(self, **kwargs):
        return upgrade.upgrade(
            self.cfg, self.config_path, run=self, get=self.get, send=self.send, clock=self.clock, sleep=self.sleep,
            agents_dir=self.agents, root=self.root, **{"say": lambda line: None, "usage": self.ask_usage, **kwargs},
        )  # fmt: skip

    def ask_usage(self, cfg):
        if isinstance(self.usage, BaseException):
            raise self.usage
        return self.usage

    def kinds(self):
        kinds = []
        for argv in self.calls:
            if argv[:2] == ["launchctl", "bootout"]:
                kinds.append(f"bootout {argv[2].rsplit('.', 1)[-1]}")
            elif argv[:2] == ["launchctl", "bootstrap"]:
                kinds.append(f"bootstrap {Path(argv[3]).stem.rsplit('.', 1)[-1]}")
            elif argv[0] == "/bin/bash":
                kinds.append("build")
            elif argv[1:3] == ["-m", "klepa_core"]:
                kinds.append(f"{'new' if argv[0] == str(self.new_py) else 'old'} {argv[3]} {argv[4]}")
        return kinds


@pytest.fixture
def world(make_config, tmp_path, short_dir):
    token = tmp_path / "service.token"
    token.write_text("999:SERVICE-SECRET\n")
    token.chmod(0o600)

    def make(*, own_gateway=False, **kwargs):
        text = with_host(BASE_CONFIG, short_dir / "a.sock", 2) if own_gateway else None
        cfg = dataclasses.replace(make_config(text=text), service_token_file=token)
        return World(cfg, tmp_path, **kwargs)

    return make


def test_an_upgrade_switches_the_agents_to_the_new_venv_after_the_databases_are_aside(world):
    w = world()
    assert w.go() is upgrade.Outcome.UPGRADED
    assert w.kinds() == ["build", "bootout watchdog", "bootout core", "new service install"]
    build = next(argv for argv in w.calls if argv[0] == "/bin/bash")
    assert build[2:] == ["--root", str(w.root), "--build-venv"]
    service = next(argv for argv in w.calls if "service" in argv)
    assert service[-2:] == ["--python", str(w.new_py)]
    assert [path.name for path in w.cfg.data_dir.glob("before-upgrade-*")] == [f"before-upgrade-{OLD}-20270115T080000Z"]
    assert _tables(w.cfg.core_db_path) == {"t", "migrated"}
    assert w.sent == []  # Core says it, with what is new (#1148)
    assert (news(w)["key"], news(w)["values"]) == ("upgrade_done", {"version": NEW})
    assert (w.root / "venv").is_dir()  # the version before stays, for going back by hand


def test_a_gate_that_never_passes_puts_the_old_venv_and_the_databases_back(world):
    w = world(gate=False)
    assert w.go() is upgrade.Outcome.ROLLED_BACK
    assert w.kinds() == [
        "build", "bootout watchdog", "bootout core", "new service install",
        "bootout watchdog", "bootout core", "old service install",
    ]  # fmt: skip
    assert w.now[0] - SINCE >= upgrade.GATE_SECONDS
    assert _tables(w.cfg.core_db_path) == {"t"}
    ((url, chat, text),) = w.sent
    assert (url, chat) == ("https://api.test/bot999:SERVICE-SECRET/sendMessage", 4242)
    since = datetime.fromtimestamp(SINCE, ZoneInfo(w.cfg.timezone)).strftime("%H:%M")
    log = w.cfg.data_dir / "logs" / "upgrade.log"
    assert text == w.cfg.locale.service_text("upgrade_rolled_back", version=NEW, previous=OLD, since=since, log=log)


def news(w):
    path = w.cfg.data_dir / upgrade_job.NEWS_NAME
    return json.loads(path.read_text()) if path.exists() else None


def test_a_rollback_telegram_did_not_take_is_kept_for_core(world):
    """#841: the network was away, the one message was only logged, and the owner heard nothing."""
    w = world(gate=False)
    w.send = lambda *args: False
    assert w.go() is upgrade.Outcome.ROLLED_BACK
    kept = news(w)
    assert kept["key"] == "upgrade_rolled_back"
    assert (kept["values"]["version"], kept["values"]["previous"], kept["values"]["stopped_at"]) == (NEW, OLD, SINCE)
    assert (w.cfg.data_dir / upgrade_job.NEWS_NAME).stat().st_mode & 0o777 == 0o600


def test_a_call_for_help_nobody_got_is_told_as_a_rollback_later(world):
    """Core can only say it once the old version runs after all."""
    w = world(gate=False, fail={"venv/bin/python -m klepa_core service install"})
    w.send = lambda *args: False
    assert w.go() is upgrade.Outcome.STUCK
    assert news(w)["key"] == "upgrade_rolled_back"


def test_what_the_owner_was_told_is_not_kept_nor_an_older_word(world):
    w = world(gate=False)
    upgrade_job.keep_news(w.cfg, "upgrade_not_done", {"version": "0.0.1", "log": "l"}, SINCE)
    assert w.go() is upgrade.Outcome.ROLLED_BACK
    assert news(w) is None


def test_a_word_that_cannot_even_be_kept_undoes_nothing(world, monkeypatch):
    w = world()
    w.send = lambda *args: False
    monkeypatch.setattr(upgrade, "keep_news", lambda *args: (_ for _ in ()).throw(OSError("full")))
    assert w.go() is upgrade.Outcome.UPGRADED


def test_an_older_word_that_cannot_be_removed_undoes_nothing(world):
    """The owner has just read that it is done: a rollback now would make that a lie."""
    w = world()
    (w.cfg.data_dir / upgrade_job.NEWS_NAME).mkdir()
    assert w.go() is upgrade.Outcome.UPGRADED


def test_the_owner_reads_that_klepa_is_still_paused(world):
    """#842: it never passed the gate, and was rolled back though nothing was wrong."""
    w = world(own_gateway=True)
    w.pending = {"version": 1, "chat_id": 4242, "core_version": NEW, "host": "RUNNING", "paused": True}
    w.gate = False
    assert w.go() is upgrade.Outcome.UPGRADED
    assert w.sent == []  # Core says it, with the button it names (#904)
    assert (news(w)["key"], news(w)["values"]) == ("upgrade_done_paused", {"version": NEW})


def test_when_it_cannot_be_left_to_core_the_upgrade_says_it_itself(world, monkeypatch):
    w = world(own_gateway=True)
    w.pending = {"version": 1, "chat_id": 4242, "core_version": NEW, "host": "RUNNING", "paused": True}
    w.gate = False
    monkeypatch.setattr(upgrade, "keep_news", lambda *args: (_ for _ in ()).throw(OSError("full")))
    assert w.go() is upgrade.Outcome.UPGRADED
    assert [text for _, _, text in w.sent] == [w.cfg.locale.service_text("upgrade_done_paused", version=NEW)]


@pytest.mark.parametrize("fault", [OSError("full"), RuntimeError("odd")])
def test_that_it_is_done_is_said_by_the_upgrade_when_it_cannot_be_left_to_core(world, monkeypatch, fault):
    """#1148: and no fault of it takes back an upgrade that passed."""
    w = world()
    monkeypatch.setattr(upgrade, "keep_news", lambda *args: (_ for _ in ()).throw(fault))
    assert w.go() is upgrade.Outcome.UPGRADED
    assert [text for _, _, text in w.sent] == [w.cfg.locale.service_text("upgrade_done", version=NEW)]


def test_a_fault_before_it_can_be_left_to_core_takes_nothing_back(world, monkeypatch):
    w = world()
    went = upgrade.withdraw_starting
    calls = []

    def withdraw(cfg):
        calls.append(cfg)
        if len(calls) > 1:  # the first is the upgrade's own, before the copy
            raise RuntimeError("odd")
        return went(cfg)

    monkeypatch.setattr(upgrade, "withdraw_starting", withdraw)
    assert w.go() is upgrade.Outcome.UPGRADED
    assert len(calls) > 1


def test_the_log_says_why_the_gate_did_not_pass(world):
    w = world(gate=False, own_gateway=True)
    failed = {"version": 1, "chat_id": 4242, "core_version": NEW, "host": "STOPPED", "host_reason": "no_heartbeat"}
    w.pending = failed
    assert w.go() is upgrade.Outcome.ROLLED_BACK
    log = (w.cfg.data_dir / "logs" / "upgrade.log").read_text()
    assert f"Klepa {NEW} did not pass its start gate: no_heartbeat" in log


def test_a_service_install_that_fails_is_rolled_back_at_once(world):
    w = world(fail={f"venv-{NEW}/bin/python -m klepa_core service install"})
    assert w.go() is upgrade.Outcome.ROLLED_BACK
    assert w.kinds()[-1] == "old service install"
    assert w.now[0] == SINCE  # no waiting for a gate that cannot pass


def test_a_rolled_back_upgrade_removes_the_venv_that_failed(world):
    """#242's final review I1: the klepa command falls back to the newest venv that imports Core; the one that just
    failed must not be it (after a later service uninstall, say)."""
    w = world(fail={f"venv-{NEW}/bin/python -m klepa_core service install"})
    assert w.go() is upgrade.Outcome.ROLLED_BACK
    assert not w.new_py.parent.parent.exists()
    assert w.old_py.parent.parent.is_dir()


def test_a_rollback_never_removes_a_venv_outside_the_program_folder(world):
    """The re-review of #242's I1: --venv may name a source checkout's own venv; only Klepa's venv-X goes."""
    w = world(fail={".venv/bin/python -m klepa_core service install"})
    outside = w.root.parent / "src" / ".venv"
    w.new_py = outside / "bin" / "python"
    w.new_py.parent.mkdir(parents=True)
    assert w.go(venv=outside) is upgrade.Outcome.ROLLED_BACK
    assert outside.is_dir()


def test_a_changed_openclaw_pin_runs_host_install_with_each_side_and_keeps_the_host_state(world):
    w = world(own_gateway=True, gate=False, pins=("2026.10.33", "2026.12.1"))
    state = w.cfg.host_dir / "state"
    state.mkdir(parents=True)
    (state / "state.version").write_text("2026.10.33\n")
    (w.cfg.host_dir / "state.version").write_text("2026.10.33\n")
    real = w.__call__

    def migrating(argv, **kwargs):  # the new host install's Doctor makes the state ready for the new OpenClaw
        if "host" in [str(a) for a in argv] and str(argv[0]) == str(w.new_py):
            (w.cfg.host_dir / "state.version").write_text("2026.12.1\n")
        return real(argv, **kwargs)

    w.go = functools.partial(
        upgrade.upgrade, w.cfg, w.config_path, run=migrating, get=w.get, send=w.send, clock=w.clock, sleep=w.sleep,
        agents_dir=w.agents, root=w.root, say=lambda line: None,
    )  # fmt: skip
    assert w.go() is upgrade.Outcome.ROLLED_BACK
    assert w.kinds() == [
        "build", "bootout watchdog", "bootout core", "bootout gateway", "new host install", "new service install",
        "bootout watchdog", "bootout core", "bootout gateway", "old host install", "old service install",
    ]  # fmt: skip
    assert (state / "state.version").read_text() == "2026.10.33\n"
    assert (w.cfg.host_dir / "state.version").read_text() == "2026.10.33\n"


def test_without_its_own_gateway_the_pin_is_not_asked(world):
    w = world(pins=("2026.10.33", "2026.12.1"))
    assert w.go() is upgrade.Outcome.UPGRADED
    assert not any("OPENCLAW_VERSION" in argv[-1] for argv in w.calls)


def test_a_rollback_that_fails_too_asks_for_help(world):
    w = world(gate=False, fail={"venv/bin/python -m klepa_core service install"})
    assert w.go() is upgrade.Outcome.STUCK
    (_, _, text), = w.sent  # fmt: skip
    assert text == w.cfg.locale.service_text("upgrade_stuck", version=NEW, log=w.cfg.data_dir / "logs" / "upgrade.log")


def test_a_venv_that_reports_another_version_stops_nothing(world):
    w = world(new_version="0.2.9")
    assert w.go() is upgrade.Outcome.FAILED_EARLY
    assert not any(argv[0] == "launchctl" for argv in w.calls)
    (_, _, text), = w.sent  # fmt: skip
    assert text == w.cfg.locale.service_text(
        "upgrade_not_done", version=NEW, log=w.cfg.data_dir / "logs" / "upgrade.log"
    )


def test_nothing_newer_changes_nothing(world):
    w = world()
    assert w.go(to=OLD) is upgrade.Outcome.CURRENT
    assert w.go(to="0.1.0") is upgrade.Outcome.CURRENT
    assert w.kinds() == []
    assert w.sent == []


def test_a_built_venv_is_taken_as_it_is(world):
    w = world()
    w.new_py.parent.mkdir(parents=True)
    assert w.go(to=NEW, venv=w.new_py.parent.parent) is upgrade.Outcome.UPGRADED
    assert "build" not in w.kinds()


def test_install_sh_with_a_wrong_hash_is_never_run(world):
    w = world()
    w.files["install.sh"] = b"#!/bin/bash\nrm -rf ~\n"
    with pytest.raises(upgrade.UpgradeError, match="SHA-256"):
        w.go()
    assert not any(argv[0] == "/bin/bash" for argv in w.calls)


def test_a_second_upgrade_is_refused_while_one_holds_the_lock(world):
    w = world()
    held = acquire_lock(w.cfg.data_dir / upgrade.LOCK_NAME)
    try:
        with pytest.raises(upgrade.UpgradeError, match="running already"):
            w.go()
    finally:
        os.close(held)
    assert w.calls == []


def test_the_steps_go_into_the_upgrade_log(world):
    w = world()
    w.go()
    log = (w.cfg.data_dir / "logs" / "upgrade.log").read_text()
    assert f"{OLD} -> {NEW}" in log
    assert "SERVICE-SECRET" not in log


def test_the_cli_finds_the_config_from_the_instances_agent(world, monkeypatch):
    w = world()
    seen = {}

    def fake(cfg, config_path, **kwargs):
        seen.update(config_path=config_path, **kwargs)
        return upgrade.Outcome.CURRENT

    monkeypatch.setattr(upgrade, "upgrade", fake)
    monkeypatch.setattr(upgrade, "core_config", lambda instance, agents_dir=None: w.config_path)
    monkeypatch.setattr(cli, "load_config", lambda path: w.cfg)
    assert cli.main(["upgrade", "--instance", "family", "--to", NEW]) == 0
    assert seen == {"config_path": w.config_path, "to": NEW, "venv": None}


def test_any_runtime_pin_runs_host_install(world):
    """The runtime's folder is keyed by Node, OpenClaw and the lockfile: a change of any one needs host install."""
    w = world(own_gateway=True, pins=("24.22.3 2026.10.33 aaaa", "24.22.3 2026.10.33 bbbb"))
    assert w.go() is upgrade.Outcome.UPGRADED
    assert "new host install" in w.kinds()


def test_a_slow_host_install_does_not_eat_the_gates_ten_minutes(world):
    w = world(own_gateway=True, pins=("a", "b"), slow=900.0)
    assert w.go() is upgrade.Outcome.UPGRADED


@pytest.mark.parametrize(
    "raises",
    [
        (f"venv-{NEW}/bin/python -m klepa_core service install", subprocess.TimeoutExpired("x", 600)),
        (f"venv-{NEW}/bin/python -m klepa_core service install", KeyboardInterrupt()),
    ],
)
def test_a_step_that_raises_after_the_stop_still_puts_the_old_version_back(world, raises):
    w = world(raises=raises)
    assert w.go() is upgrade.Outcome.ROLLED_BACK
    assert w.kinds()[-1] == "old service install"
    assert _tables(w.cfg.core_db_path) == {"t"}
    assert len(w.sent) == 1


def test_a_copy_that_fails_starts_the_old_version_again(world, monkeypatch):
    w = world()

    def full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(upgrade, "copy_aside", full)
    assert w.go() is upgrade.Outcome.ROLLED_BACK
    assert w.kinds() == [
        "build", "bootout watchdog", "bootout core", "bootout watchdog", "bootout core", "old service install",
    ]  # fmt: skip


def test_a_rollback_that_raises_asks_for_help(world):
    w = world(gate=False, raises=("venv/bin/python -m klepa_core service install", OSError("gone")))
    assert w.go() is upgrade.Outcome.STUCK
    ((_, _, text),) = w.sent
    assert text == w.cfg.locale.service_text("upgrade_stuck", version=NEW, log=w.cfg.data_dir / "logs" / "upgrade.log")


def test_the_own_bot_api_servers_agent_moves_with_the_venv_and_back(world):
    w = world(gate=False)
    plist = {"Label": "klepa.botapi", "ProgramArguments": [str(w.old_py), "-m", "klepa_core", "botapi", "serve"]}
    if w.cfg.instance:
        plist["Label"] = f"klepa.{w.cfg.instance}.botapi"
    path = w.agents / f"{plist['Label']}.plist"
    path.write_bytes(plistlib.dumps(plist))
    seen = []
    real = w.__call__

    def watching(argv, **kwargs):
        if argv[:2] == ["launchctl", "bootstrap"] and argv[-1] == str(path):
            seen.append(plistlib.loads(path.read_bytes())["ProgramArguments"][0])
        return real(argv, **kwargs)

    assert upgrade.upgrade(
        w.cfg, w.config_path, run=watching, get=w.get, send=w.send, clock=w.clock, sleep=w.sleep, agents_dir=w.agents,
        root=w.root, say=lambda line: None,
    ) is upgrade.Outcome.ROLLED_BACK  # fmt: skip
    assert seen == [str(w.new_py), str(w.old_py)]


def test_a_version_written_with_a_v_is_the_same_version(world):
    w = world()
    assert w.go(to=f"v{NEW}") is upgrade.Outcome.UPGRADED
    assert w.new_py.parent.is_dir()


def test_a_release_that_cannot_be_reached_stops_nothing(world):
    w = world()

    def offline(url):
        raise OSError("no network")

    with pytest.raises(upgrade.UpgradeError, match="no network"):
        upgrade.upgrade(w.cfg, w.config_path, run=w, get=offline, send=w.send, clock=w.clock, sleep=w.sleep,
                        agents_dir=w.agents, root=w.root, say=lambda line: None)  # fmt: skip
    assert not any(argv[0] == "launchctl" for argv in w.calls)


def test_a_given_venv_without_a_python_stops_nothing(world, tmp_path):
    w = world()

    def missing(argv, **kwargs):
        if str(argv[0]).startswith(str(tmp_path / "nowhere")):
            raise FileNotFoundError(argv[0])
        return w(argv, **kwargs)

    assert upgrade.upgrade(
        w.cfg, w.config_path, to=NEW, venv=tmp_path / "nowhere", run=missing, get=w.get, send=w.send, clock=w.clock,
        sleep=w.sleep, agents_dir=w.agents, root=w.root, say=lambda line: None,
    ) is upgrade.Outcome.FAILED_EARLY  # fmt: skip


def test_a_failure_before_anything_changed_is_told_when_the_job_asks(world, monkeypatch):
    """The button promised a report: the job (--report) tells the owner also when the upgrade cannot start."""
    w = world()
    monkeypatch.setattr(cli, "load_config", lambda path: w.cfg)
    told = []
    monkeypatch.setattr(upgrade, "upgrade", lambda *a, **k: (_ for _ in ()).throw(upgrade.UpgradeError("offline")))
    monkeypatch.setattr(upgrade, "tell_owner", lambda cfg, key, **values: told.append((key, values)))
    assert cli.main(["upgrade", "--config", str(w.config_path), "--to", NEW, "--report"]) == 2
    assert told == [("upgrade_not_done", {"version": NEW, "log": w.cfg.data_dir / "logs" / "upgrade.log"})]
    told.clear()
    assert cli.main(["upgrade", "--config", str(w.config_path), "--to", NEW]) == 2  # at the Mac: the terminal says it
    assert told == []


def test_the_owner_is_told_in_the_system_tab_in_one_bot_mode(make_config):
    from helpers import BASE_CONFIG, in_family

    cfg = make_config(text=in_family(BASE_CONFIG))
    write_private_json(
        cfg.data_dir / BRIEF_NAME, {"chat_id": 7, "api_root": "https://api.example", "thread": 55, "mark": None}
    )
    sent = []
    owner = upgrade._Owner(cfg, lambda *args, **kw: sent.append((args, kw)) or True, lambda line: None)
    owner.tell("upgrade_starting", version="9.9.9")
    [(args, kw)] = sent
    assert args[1:] == (7, cfg.locale.service_text("upgrade_starting", version="9.9.9"))
    assert kw == {"thread": 55}


def test_with_new_pins_the_gateway_is_booted_out_only_once_core_has_stopped(world):
    """#511: booted out together, Core's shutdown ran with its gateway gone, failed before core_stopped, and the new
    Core's start told the owner it had restarted after a crash. The gateway goes only after Core's lock is free."""
    w = world(own_gateway=True, pins=("24.22.3 2026.10.33 aaaa", "24.22.3 2026.10.33 bbbb"))
    held = [acquire_lock(w.cfg.data_dir / "core.lock")]  # Core still shutting down
    order = []
    real_run, real_sleep = w.__call__, w.sleep

    def run(argv, **kwargs):
        if [str(a) for a in argv][:2] == ["launchctl", "bootout"] and str(argv[2]).endswith("gateway"):
            order.append("bootout gateway" if not held else "bootout gateway while Core runs")
        return real_run(argv, **kwargs)

    def sleep(seconds):
        if held:  # Core finishes its shutdown during the first wait
            os.close(held.pop())
            order.append("core gone")
        real_sleep(seconds)

    w.go = functools.partial(
        upgrade.upgrade, w.cfg, w.config_path, run=run, get=w.get, send=w.send, clock=w.clock, sleep=sleep,
        agents_dir=w.agents, root=w.root, say=lambda line: None,
    )  # fmt: skip
    assert w.go() is upgrade.Outcome.UPGRADED
    assert order == ["core gone", "bootout gateway"]


def _starting(cfg, *states):
    """Core's own outbox with the "upgrading" line in each of `states`."""
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    for i, state in enumerate(states):
        conn.execute(
            "INSERT INTO outbound(idempotency_key, origin, bot, method, chat_id, payload, state, created_at, "
            "updated_at) VALUES (?, 'core', 'service', 'sendMessage', 1, '{}', ?, 't', 't')",
            (f"{upgrade_job.STARTING_KEY}{i}", state),
        )
    conn.execute(
        "INSERT INTO outbound(idempotency_key, origin, bot, method, chat_id, payload, state, created_at, updated_at) "
        "VALUES ('daily:1', 'core', 'service', 'sendMessage', 1, '{}', 'PENDING', 't', 't')"
    )
    conn.close()


def _states(path):
    conn = sqlite3.connect(path)
    try:
        return dict(conn.execute("SELECT idempotency_key, state FROM outbound").fetchall())
    finally:
        conn.close()


@pytest.mark.parametrize("gate", [True, False])
def test_an_upgrading_line_still_unsent_never_comes_after_the_outcome(world, gate):
    """#189: Core stopped before its outbox sent the line; neither the new Core nor the old one put back says it."""
    w = world(gate=gate)
    w.cfg.core_db_path.unlink()
    _starting(w.cfg, "PENDING", "RETRY_WAIT", "CONFIRMED")
    w.go()
    assert _states(w.cfg.core_db_path) == {
        f"{upgrade_job.STARTING_KEY}0": "FAILED",
        f"{upgrade_job.STARTING_KEY}1": "FAILED",
        f"{upgrade_job.STARTING_KEY}2": "CONFIRMED",
        "daily:1": "PENDING",
    }
    # a rollback puts this copy back and starts the old Core on it before the owner is told
    [aside] = w.cfg.data_dir.glob(f"{upgrade.ASIDE_PREFIX}*/core.db")
    assert _states(aside)[f"{upgrade_job.STARTING_KEY}0"] == "FAILED"


def test_a_core_db_that_cannot_be_opened_never_stops_the_word_to_the_owner(world, monkeypatch):
    w = world()
    connect = sqlite3.connect

    def refused(path, *args, **kwargs):
        if kwargs.get("timeout") == 10:  # the withdraw's own
            raise sqlite3.OperationalError("unable to open database file")
        return connect(path, *args, **kwargs)

    monkeypatch.setattr(upgrade.sqlite3, "connect", refused)
    assert w.go() is upgrade.Outcome.UPGRADED
    assert (news(w)["key"], news(w)["values"]) == ("upgrade_done", {"version": NEW})


def test_an_upgrade_that_failed_early_withdraws_the_upgrading_line_too(world):
    w = world(fail=("--build-venv",))
    w.cfg.core_db_path.unlink()
    _starting(w.cfg, "RETRY_WAIT")
    assert w.go() is upgrade.Outcome.FAILED_EARLY
    assert _states(w.cfg.core_db_path)[f"{upgrade_job.STARTING_KEY}0"] == "FAILED"


# ---- the account's usage limit is used up (#1164) --------------------------------------------------------------------
def usage(percent, *, provider="anthropic", ends=SINCE + 74 * 60):
    """The gateway's `usage.status`, as OpenClaw 2026.12.16 answers."""
    window = {"label": "5h", "usedPercent": percent, "resetAt": int(ends * 1000)}
    week = {"label": "Week", "usedPercent": 40, "resetAt": int((SINCE + 5 * 86400) * 1000)}
    return {"updatedAt": int(SINCE * 1000), "providers": [{"provider": provider, "windows": [window, week]}]}


def of_the_model(w):
    return w.cfg.host.model.split("/", 1)[0]


def test_an_upgrade_does_not_begin_while_the_limit_is_used_up(world):
    w = world(own_gateway=True)
    w.usage = usage(100, provider=of_the_model(w))
    said = []
    assert w.go(say=said.append) is upgrade.Outcome.LIMITED
    assert w.kinds() == []  # nothing is built, and Core was never stopped
    until = w.cfg.locale.moment(datetime.fromtimestamp(SINCE + 74 * 60, ZoneInfo(w.cfg.timezone)))
    (_, _, text), = w.sent  # fmt: skip
    assert text == w.cfg.locale.service_text("upgrade_limited", version=NEW, until=until)
    assert any("usage limit is used up until" in line for line in said)


@pytest.mark.parametrize("case", ["enough", "another provider's", "over by now", "no answer"])
def test_an_upgrade_begins_when_the_limit_is_not_known_to_be_used_up(world, case):
    w = world(own_gateway=True)
    w.usage = {
        "enough": usage(99, provider=of_the_model(w)),
        "another provider's": usage(100, provider="another"),
        "over by now": usage(100, provider=of_the_model(w), ends=SINCE - 1),
        "no answer": HostRuntimeError("the gateway does not answer"),
    }[case]
    assert w.go() is upgrade.Outcome.UPGRADED


def test_what_the_gateway_asked_long_ago_is_asked_for_again(world):
    """OpenClaw answers with what it has, and asks the provider meanwhile."""
    w = world(own_gateway=True)
    old = usage(3, provider=of_the_model(w)) | {"updatedAt": int((SINCE - 86400) * 1000)}
    answers = [old, usage(100, provider=of_the_model(w))]
    assert w.go(usage=lambda cfg: answers.pop(0)) is upgrade.Outcome.LIMITED
    assert answers == []


def test_an_end_that_is_no_time_stops_no_upgrade(world):
    w = world(own_gateway=True)
    w.usage = usage(100, provider=of_the_model(w), ends=SINCE * 1e6)
    assert w.go() is upgrade.Outcome.UPGRADED


def test_without_its_own_gateway_no_limit_is_asked_for(world):
    w = world()
    w.usage = AssertionError("nobody to ask")
    assert w.go() is upgrade.Outcome.UPGRADED


@pytest.mark.parametrize("answer", [{}, {"providers": 5}, {"providers": [5, {"provider": "a", "windows": [5, {}]}]},
                                    {"providers": [{"provider": "a", "windows": [{"usedPercent": 100}]}]}])  # fmt: skip
def test_an_answer_of_another_form_says_nothing_of_the_limit(answer):
    assert used_up_until(answer, "a", SINCE) is None


def test_the_later_of_two_used_up_windows_counts():
    answer = usage(100, provider="a")
    answer["providers"][0]["windows"][1]["usedPercent"] = 100
    assert used_up_until(answer, "a", SINCE) == SINCE + 5 * 86400
