"""An upgrade's parts (the installer design, section 6): the agent's python, the gate, copies aside, pruning."""

from __future__ import annotations

import os
import plistlib
import sqlite3
import subprocess

import pytest

from klepa_core import __version__, macos, upgrade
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
    assert upgrade.pinned_openclaw(upgrade.Path("/v/bin/python"), run) == "0.3.0"
    assert all(argv[:2] == ["/v/bin/python", "-I"] for argv in seen)
    assert "OPENCLAW_VERSION" in seen[1][-1]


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
