import os
import plistlib
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from helpers import BASE_CONFIG
from klepa_core import __main__ as cli
from klepa_core import instance, macos, watchdog
from klepa_core.config import ConfigError


class FakeRun:
    """Stands in for launchctl, tmutil and the interpreter check."""

    def __init__(self, fail=(), *, failures=1000, stdout=""):
        self.calls: list[list[str]] = []
        self.fail = set(fail)
        self.failures = failures  # how many calls of a failing command fail before one works
        self.stdout = stdout

    def __call__(self, argv):
        argv = list(argv)
        self.calls.append(argv)
        seen = sum(call[1] == argv[1] for call in self.calls)
        code = 1 if argv[1] in self.fail and seen <= self.failures else 0
        return subprocess.CompletedProcess(argv, code, stdout=self.stdout, stderr="boom" if code else "")


def no_sleep(seconds):
    return None


def test_install_checks_first_then_writes_the_agent_and_bootstraps_it(make_config, tmp_path):
    cfg = make_config()
    run = FakeRun()
    python = tmp_path / "venv" / "bin" / "python"
    config = tmp_path / "config.toml"
    plist_path = macos.install(cfg, config, python, agents_dir=tmp_path / "agents", run=run, uid=501)
    plist = plistlib.loads(plist_path.read_bytes())
    assert plist["Label"] == "klepa.core"
    assert "ProcessType" not in plist
    assert plist["ThrottleInterval"] == 60
    assert plist["KeepAlive"] == {"SuccessfulExit": False}
    assert plist["RunAtLoad"] is True
    assert plist["ProgramArguments"] == [str(python), "-m", "klepa_core", "run", "--config", str(config.resolve())]
    logs = cfg.data_dir / "logs"
    assert stat.S_IMODE(logs.stat().st_mode) == 0o700
    for name in ("core.out.log", "core.err.log"):
        assert stat.S_IMODE((logs / name).stat().st_mode) == 0o600
    assert run.calls == [
        [str(python), "-I", "-c", "import klepa_core"],
        ["launchctl", "bootout", "gui/501/klepa.core"],
        ["launchctl", "bootstrap", "gui/501", str(plist_path)],
        ["launchctl", "bootout", "gui/501/klepa.watchdog"],
        ["launchctl", "bootstrap", "gui/501", str(tmp_path / "agents" / "klepa.watchdog.plist")],
    ]


def test_install_writes_the_watchdog_agent(make_config, tmp_path):
    cfg = make_config()
    python = tmp_path / "venv" / "bin" / "python"
    macos.install(cfg, tmp_path / "config.toml", python, agents_dir=tmp_path / "agents", run=FakeRun(), uid=501)
    plist = plistlib.loads((tmp_path / "agents" / "klepa.watchdog.plist").read_bytes())
    script = Path(watchdog.__file__).resolve()
    assert plist["Label"] == "klepa.watchdog"
    assert plist["ProgramArguments"] == [
        str(python),
        "-I",
        str(script),
        "--brief",
        str(cfg.data_dir / watchdog.BRIEF_NAME),
        "--state",
        str(cfg.data_dir / watchdog.STATE_NAME),
        "--label",
        "klepa.core",
    ]
    assert plist["StartInterval"] == 300
    assert plist["RunAtLoad"] is True
    assert "KeepAlive" not in plist
    logs = cfg.data_dir / "logs"
    assert plist["StandardOutPath"] == str(logs / "watchdog.out.log")
    assert plist["StandardErrorPath"] == str(logs / "watchdog.err.log")
    for name in ("watchdog.out.log", "watchdog.err.log"):
        assert stat.S_IMODE((logs / name).stat().st_mode) == 0o600


def test_install_retries_bootstrap_while_launchd_tears_the_old_agent_down(make_config, tmp_path):
    run = FakeRun({"bootstrap"}, failures=2)
    config, python = tmp_path / "c.toml", tmp_path / "python"
    macos.install(make_config(), config, python, agents_dir=tmp_path, run=run, uid=501, sleep=no_sleep)
    assert [call[1] for call in run.calls].count("bootstrap") == 4  # Core three times, then the watchdog once


def test_install_reports_a_failed_bootstrap(make_config, tmp_path):
    config, python = tmp_path / "c.toml", tmp_path / "python"
    run = FakeRun({"bootstrap"})
    with pytest.raises(macos.ServiceError, match="boom"):
        macos.install(make_config(), config, python, agents_dir=tmp_path, run=run, uid=501, sleep=no_sleep)


def test_install_refuses_an_interpreter_without_the_engine(make_config, tmp_path):
    config, python = tmp_path / "c.toml", tmp_path / "python"
    with pytest.raises(macos.ServiceError, match="cannot import klepa_core"):
        macos.install(make_config(), config, python, agents_dir=tmp_path, run=FakeRun({"-I"}), uid=501)
    assert not (tmp_path / "klepa.core.plist").exists()


def test_install_refuses_a_token_file_core_could_not_read(make_config, install, tmp_path):
    install["token_file"].chmod(0o644)
    config, python = tmp_path / "c.toml", tmp_path / "python"
    with pytest.raises(ConfigError, match="0600"):
        macos.install(make_config(), config, python, agents_dir=tmp_path, run=FakeRun(), uid=501)


def test_uninstall_restart_and_status(tmp_path):
    (tmp_path / "klepa.core.plist").write_text("x")
    (tmp_path / "klepa.watchdog.plist").write_text("x")
    run = FakeRun()
    macos.uninstall(instance=None, agents_dir=tmp_path, run=run, uid=501)
    macos.restart(instance=None, run=run, uid=501)
    assert run.calls == [
        ["launchctl", "bootout", "gui/501/klepa.upgrade"],  # an upgrade left loaded never runs against a removal
        ["launchctl", "bootout", "gui/501/klepa.watchdog"],
        ["launchctl", "bootout", "gui/501/klepa.core"],
        ["launchctl", "kickstart", "-k", "gui/501/klepa.core"],
    ]
    assert not (tmp_path / "klepa.core.plist").exists()
    assert not (tmp_path / "klepa.watchdog.plist").exists()
    printed = "gui/501/klepa.core = {\n\tstate = running\n\tpid = 4242\n\tendpoints = {\n\t\tstate = active\n\t}\n}"
    assert macos.status(instance=None, run=FakeRun(stdout=printed), uid=501) == "running, pid 4242"
    assert macos.status(instance=None, run=FakeRun({"print"}), uid=501) == "not installed"


def test_keys_are_excluded_from_time_machine_and_a_failure_is_reported(tmp_path):
    run = FakeRun()
    assert macos.exclude_from_time_machine(tmp_path, run=run) is None
    assert run.calls == [["tmutil", "addexclusion", str(tmp_path)]]
    assert macos.exclude_from_time_machine(tmp_path, run=FakeRun({"addexclusion"})) == "boom"


def test_init_keeps_token_files_outside_keys_out_of_time_machine(make_config, install, monkeypatch):
    from helpers import BASE_CONFIG
    from klepa_core.__main__ import main

    elsewhere = install["tmp"] / "secrets" / "family-bot.token"  # the config may keep a token outside keys/
    elsewhere.parent.mkdir()
    elsewhere.write_text("123:TEST-TOKEN")
    elsewhere.chmod(0o600)
    make_config(text=BASE_CONFIG.replace("{token_file}", str(elsewhere)))
    calls = []

    def record(argv):
        calls.append(list(argv))
        return subprocess.CompletedProcess(list(argv), 0, stdout="", stderr="")

    monkeypatch.setattr(macos, "_run", record)
    previous = os.umask(0o022)
    try:
        assert main(["init", "--config", str(install["tmp"] / "config.toml")]) == 0
    finally:
        os.umask(previous)
    assert calls == [
        ["tmutil", "addexclusion", str(install["data_dir"] / "keys")],
        ["tmutil", "addexclusion", str(install["data_dir"] / "modules")],
        ["tmutil", "addexclusion", str(elsewhere)],
    ]


def test_the_gateway_is_unloaded_with_core(monkeypatch):
    run = FakeRun()
    macos.unload_gateway(instance=None, run=run, uid=501)
    assert run.calls == [["launchctl", "bootout", "gui/501/klepa.gateway"]]
    calls: list[list[str]] = []
    monkeypatch.setattr(macos, "_run", lambda argv: calls.append(list(argv)) or subprocess.CompletedProcess(argv, 0))
    monkeypatch.setattr(sys, "prefix", "/somewhere/else/.venv")  # a Python from no install's folder (#488)
    assert cli.main(["service", "uninstall"]) == 0
    assert [call[:2] for call in calls] == [["launchctl", "bootout"]] * 4
    assert [call[2].rsplit("/", 1)[1] for call in calls] == [
        "klepa.upgrade", "klepa.watchdog", "klepa.core", "klepa.gateway",
    ]  # fmt: skip


def test_no_test_touches_the_real_launch_agents_folder(tmp_path):
    """The CLI test of `service uninstall` once deleted the real ~/Library/LaunchAgents/klepa.core.plist on every full
    run (the launchctl calls were faked, the unlink was not): Core kept running, and did not come back after a reboot
    (2026-10-23 and 2026-12-05). Tests get a launch agents folder of their own."""
    from pathlib import Path

    assert macos._agents(None) != Path.home() / "Library" / "LaunchAgents"
    assert Path.home() / "Library" not in macos._agents(None).parents


def _named(make_config):
    from helpers import BASE_CONFIG

    return make_config(text='instance = "family"\n' + BASE_CONFIG)


def test_named_install_writes_named_plists(make_config, tmp_path):
    cfg = _named(make_config)
    python = tmp_path / "venv" / "bin" / "python"
    agents = tmp_path / "agents"
    macos.install(cfg, tmp_path / "config.toml", python, agents_dir=agents, run=FakeRun(), uid=501)
    core = plistlib.loads((agents / "klepa.family.core.plist").read_bytes())
    dog = plistlib.loads((agents / "klepa.family.watchdog.plist").read_bytes())
    assert core["Label"] == "klepa.family.core"
    assert dog["Label"] == "klepa.family.watchdog"
    assert dog["ProgramArguments"][-2:] == ["--label", "klepa.family.core"]
    assert not (agents / "klepa.core.plist").exists()


def test_legacy_install_keeps_names(make_config, tmp_path):
    agents = tmp_path / "agents"
    macos.install(
        make_config(), tmp_path / "config.toml", tmp_path / "python", agents_dir=agents, run=FakeRun(), uid=501
    )
    dog = plistlib.loads((agents / "klepa.watchdog.plist").read_bytes())
    assert (agents / "klepa.core.plist").exists()
    assert dog["ProgramArguments"][-2:] == ["--label", "klepa.core"]


def test_restart_and_status_use_the_instance_label():
    run = FakeRun()
    macos.restart(instance="family", run=run, uid=501)
    macos.status(instance="family", run=run, uid=501)
    macos.unload_gateway(instance="family", run=run, uid=501)
    assert [call[-1] for call in run.calls] == [
        "gui/501/klepa.family.core",
        "gui/501/klepa.family.core",
        "gui/501/klepa.family.gateway",
    ]


def test_uninstall_named_leaves_legacy_plist(tmp_path):
    for name in ("klepa.core.plist", "klepa.family.core.plist", "klepa.family.watchdog.plist"):
        (tmp_path / name).write_text("x")
    run = FakeRun()
    macos.uninstall(instance="family", agents_dir=tmp_path, run=run, uid=501)
    assert (tmp_path / "klepa.core.plist").exists()
    assert not (tmp_path / "klepa.family.core.plist").exists()
    assert [call[-1] for call in run.calls] == [
        "gui/501/klepa.family.upgrade", "gui/501/klepa.family.watchdog", "gui/501/klepa.family.core",
    ]  # fmt: skip


def test_service_status_with_config_names_instance(make_config, install, monkeypatch, capsys):
    _named(make_config)
    path = install["tmp"] / "config.toml"
    seen: list[list[str]] = []
    monkeypatch.setattr(macos, "_run", lambda argv: seen.append(list(argv)) or subprocess.CompletedProcess(argv, 1))
    assert cli.main(["service", "status", "--config", str(path)]) == 0
    assert capsys.readouterr().out.startswith("klepa (family): not installed")
    assert seen[-1][-1].endswith("/klepa.family.core")


def test_service_status_outside_any_install_names_the_unnamed_one(monkeypatch, capsys):
    """A Python from no install's folder (a checkout's venv) keeps the unnamed install, and now says so (#488)."""
    monkeypatch.setattr(macos, "_run", lambda argv: subprocess.CompletedProcess(argv, 1))
    monkeypatch.setattr(sys, "prefix", "/somewhere/else/.venv")
    assert cli.main(["service", "status"]) == 0
    assert capsys.readouterr().out == "klepa (the unnamed install): not installed\n"


@pytest.mark.parametrize(
    ("venv", "name"),
    [
        ("family/venv-0.3.56", "family"),
        ("venv-0.3.56", None),
        ("family/venv", "family"),
        ("Family/venv-1", None),
        ("python/cpython-3.13", None),  # a reserved folder: the unnamed install's own Python
        ("family/python/cpython-3.13", None),  # one level deeper: no venv of an install
    ],
)
def test_an_installs_own_command_acts_on_its_own_install(monkeypatch, capsys, tmp_path, venv, name):
    """#488: the command in an install's folder runs that folder's venv; without --config, `service` acts on the
    install whose folder holds the running Python, not on the unnamed one."""
    monkeypatch.setattr(instance, "PROGRAMS_HOME", tmp_path)
    monkeypatch.delenv("KLEPA_INSTANCE", raising=False)
    (tmp_path / venv).mkdir(parents=True)
    monkeypatch.setattr(sys, "prefix", str(tmp_path / venv))
    seen: list[list[str]] = []
    monkeypatch.setattr(macos, "_run", lambda argv: seen.append(list(argv)) or subprocess.CompletedProcess(argv, 1))
    assert cli.main(["service", "status"]) == 0
    assert seen[-1][-1].endswith(f"/{instance.label(name, 'core')}")
    who = "klepa (the unnamed install)" if name is None else f"klepa ({name})"
    assert capsys.readouterr().out == f"{who}: not installed\n"


@pytest.mark.parametrize("told", ["test", ""])
def test_the_command_of_another_install_is_refused(monkeypatch, capsys, tmp_path, make_config, told):
    """Review of #464: `klepa host install --config <test's>` ran the family's Python, and `service install` would
    have written that Python into the test install's agent: the family's next upgrade removes it."""
    cfg = make_config(text='instance = "family"\n' + BASE_CONFIG)
    monkeypatch.setenv("KLEPA_INSTANCE", told)
    monkeypatch.setattr(macos, "install", lambda *args: pytest.fail("the agent was written"))
    monkeypatch.setattr(instance, "PROGRAMS_HOME", tmp_path)
    config = str(cfg.data_dir.parent / "config.toml")
    assert cli.main(["service", "install", "--config", config]) == 2
    assert "it has no command here" in capsys.readouterr().err
    (tmp_path / "family").mkdir()
    (tmp_path / "family" / "klepa").touch()
    assert cli.main(["service", "install", "--config", config]) == 2
    said = capsys.readouterr().err
    assert instance.command("family") in said
    monkeypatch.setenv("KLEPA_INSTANCE", "family")
    assert cli.main(["init", "--config", config]) == 0


@pytest.mark.parametrize(("told", "name"), [("family", "family"), ("", None), ("Not A Name", "rehearsal")])
def test_the_commands_own_word_comes_before_the_pythons_folder(monkeypatch, capsys, tmp_path, told, name):
    """#501: the agent of one install may run a Python of another folder; the command typed knows its install."""
    monkeypatch.setattr(instance, "PROGRAMS_HOME", tmp_path)
    (tmp_path / "rehearsal" / "venv-1").mkdir(parents=True)
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "rehearsal" / "venv-1"))
    monkeypatch.setenv("KLEPA_INSTANCE", told)
    monkeypatch.setattr(macos, "_run", lambda argv: subprocess.CompletedProcess(argv, 1))
    assert cli.main(["service", "status"]) == 0
    who = "klepa (the unnamed install)" if name is None else f"klepa ({name})"
    assert capsys.readouterr().out == f"{who}: not installed\n"


def test_restore_checks_its_own_instance_core(make_config, install, monkeypatch):
    _named(make_config)
    seen: list[list[str]] = []

    def run(argv):
        seen.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="state = running\npid = 7\n", stderr="")

    monkeypatch.setattr(macos, "_run", run)
    cli.main(["restore", "--config", str(install["tmp"] / "config.toml"), "--done"])
    printed = [argv[-1] for argv in seen if argv[:2] == ["launchctl", "print"]]
    assert printed
    assert all(target.endswith("/klepa.family.core") for target in printed)


def test_service_install_refuses_a_config_without_a_host(make_config, monkeypatch, capsys):
    """#442: Klepa runs only with Core's own gateway in channel mode; a Core with no host is never installed."""
    cfg = make_config()
    monkeypatch.setattr(macos, "install", lambda *a, **k: pytest.fail("a host-less Core must not be installed"))
    assert cli.main(["service", "install", "--config", str(cfg.source)]) == 2
    assert "[host]" in capsys.readouterr().err


def test_an_upgrade_through_another_installs_command_stops_nothing(monkeypatch, capsys, make_config):
    """Re-review of #464: its `host install` and `service install` children were refused once Core was stopped."""
    from klepa_core import upgrade

    cfg = make_config(text='instance = "test"\n' + BASE_CONFIG)
    monkeypatch.setenv("KLEPA_INSTANCE", "family")
    monkeypatch.setattr(upgrade, "upgrade", lambda *args, **kwargs: pytest.fail("the upgrade began"))
    assert cli.main(["upgrade", "--config", str(cfg.data_dir.parent / "config.toml")]) == 2
    assert "this config is of the Klepa 'test'" in capsys.readouterr().err
