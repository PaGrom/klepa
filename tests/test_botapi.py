"""An own Telegram Bot API server (part b of #137, 2026-12-05): built from pinned sources, run as a launchd agent with
the owner's keys, never printed or written into the agent."""

import os
import plistlib
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from klepa_core import botapi


class Runner:
    """Records each command and answers as told: the commands' exits by their first word."""

    def __init__(self, fail=()):
        self.calls = []
        self.fail = set(fail)

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        code = 1 if argv[0] in self.fail or " ".join(argv[:2]) in self.fail else 0
        out = "/opt/homebrew/opt/openssl@3\n" if argv[:2] == ["brew", "--prefix"] else ""
        return subprocess.CompletedProcess(argv, code, out, "")


def test_missing_prerequisites_are_named():
    missing = botapi.prerequisites(Runner(fail={"xcode-select", "brew --prefix"}), which=lambda tool: tool == "cmake")
    assert missing == [
        "gperf",
        "openssl@3 (brew install openssl@3)",
        "Xcode command line tools (xcode-select --install)",
    ]


def test_openssl_is_missing_until_homebrew_has_installed_it():
    """`brew --prefix openssl@3` names a folder and exits 0 for a formula it only knows."""

    def run(argv, **kw):
        code = 1 if argv == ["brew", "--prefix", "--installed", "openssl@3"] else 0
        return subprocess.CompletedProcess(argv, code, "/opt/homebrew/opt/openssl@3\n", "")

    assert botapi.missing(run, which=lambda tool: tool) == (["openssl@3"], False)


def test_a_failed_build_and_a_refused_agent_say_which_they_are(tmp_path, make_config, install):
    with pytest.raises(botapi.BotApiError) as info:
        botapi.build(tmp_path, Runner(fail={"git"}), say=lambda text: None)
    assert (info.value.why, info.value.fields) == ("build_failed", {"step": "git", "said": ""})
    cfg = make_config()
    botapi.write_keys(cfg, "12345", "0123456789abcdef" * 2)
    with pytest.raises(botapi.BotApiError) as info:
        botapi.install_agent(
            cfg, install["tmp"] / "config.toml", tmp_path / "python", agents_dir=tmp_path / "agents",
            run=Runner(fail={"launchctl bootstrap"}), uid=501,
        )  # fmt: skip
    assert (info.value.why, info.value.fields) == ("agent_failed", {"said": ""})


def test_without_homebrew_its_programs_are_missing_and_nothing_breaks():
    def run(argv, **kw):
        if argv[0] == "brew":
            raise FileNotFoundError(argv[0])
        return subprocess.CompletedProcess(argv, 0, "", "")

    assert botapi.missing(run, which=lambda tool: None) == (["cmake", "gperf", "openssl@3"], False)


def test_the_build_runs_pinned_cmake_steps(tmp_path):
    run = Runner()
    binary = botapi.build(tmp_path, run)
    assert binary == tmp_path / botapi.COMMIT / "bin" / "telegram-bot-api"
    words = [" ".join(call) for call in run.calls]
    assert any(word.startswith(f"git clone --recursive {botapi.REPO}") for word in words)
    assert any(f"checkout {botapi.COMMIT}" in word for word in words)
    assert any("-DCMAKE_BUILD_TYPE=Release" in word and "-DOPENSSL_ROOT_DIR=/opt/homebrew/opt/openssl@3" in word
               for word in words)  # fmt: skip
    assert any(word.startswith("cmake --build") and "--target install" in word for word in words)


def test_a_built_binary_is_not_built_again(tmp_path):
    binary = tmp_path / botapi.COMMIT / "bin" / "telegram-bot-api"
    binary.parent.mkdir(parents=True)
    binary.write_text("")
    run = Runner()
    assert botapi.build(tmp_path, run) == binary
    assert run.calls == []


def test_keys_are_written_private_and_never_printed(make_config, capsys):
    cfg = make_config()
    botapi.write_keys(cfg, "1234567", "0123456789abcdef0123456789abcdef")
    path = cfg.keys_dir / botapi.KEYS_FILE
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert botapi.read_keys(cfg) == ("1234567", "0123456789abcdef0123456789abcdef")
    assert "0123456789abcdef" not in capsys.readouterr().out


@pytest.mark.parametrize(("api_id", "api_hash"), [("12ab", "0" * 32), ("123", "short"), ("123", "g" * 32)])
def test_keys_that_are_not_telegrams_are_refused(make_config, api_id, api_hash):
    with pytest.raises(botapi.BotApiError):
        botapi.write_keys(make_config(), api_id, api_hash)


def test_the_agent_carries_no_secret(make_config, tmp_path):
    cfg = make_config()
    botapi.write_keys(cfg, "1234567", "0123456789abcdef0123456789abcdef")
    run = Runner()
    path = botapi.install_agent(
        cfg, tmp_path / "config.toml", Path("/py/python"), agents_dir=tmp_path, run=run, uid=501
    )
    plist = plistlib.loads(path.read_bytes())
    assert plist["Label"] == "klepa.botapi"
    assert plist["ProgramArguments"] == ["/py/python", "-m", "klepa_core", "botapi", "serve", "--config",
                                         str((tmp_path / "config.toml").resolve())]  # fmt: skip
    assert "0123456789abcdef" not in path.read_text()
    assert "1234567" not in path.read_text()
    assert ["launchctl", "bootstrap", "gui/501", str(path)] in run.calls


def test_serve_passes_the_keys_in_the_environment(make_config, tmp_path):
    cfg = make_config()
    botapi.write_keys(cfg, "1234567", "0123456789abcdef0123456789abcdef")
    binary = tmp_path / botapi.COMMIT / "bin" / "telegram-bot-api"
    binary.parent.mkdir(parents=True)
    binary.write_text("")
    seen = {}

    def execve(path, argv, env):
        seen.update(path=path, argv=argv, env=env)

    botapi.serve(cfg, build_root=tmp_path, execve=execve)
    assert seen["path"] == str(binary)
    assert "--local" in seen["argv"]
    assert "--http-ip-address=127.0.0.1" in seen["argv"]
    # #893: it writes its log from memory into botapi.err.log when it crashes, at 3 with the messages it received
    assert "--memory-verbosity=1" in seen["argv"]
    assert f"--http-port={cfg.bot_api_port}" in seen["argv"]
    assert f"--dir={cfg.botapi_dir}" in seen["argv"]
    assert (seen["env"]["TELEGRAM_API_ID"], seen["env"]["TELEGRAM_API_HASH"]) == (
        "1234567", "0123456789abcdef0123456789abcdef")  # fmt: skip
    assert not any("0123456789abcdef" in word for word in seen["argv"])
    assert stat.S_IMODE(os.stat(cfg.botapi_dir).st_mode) == 0o700


@pytest.mark.parametrize("broken", [False, True])
def test_the_queue_is_cleaned_before_the_server_starts_and_never_holds_it(
    make_config, tmp_path, monkeypatch, broken, capsys
):
    cfg = make_config()
    botapi.write_keys(cfg, "1234567", "0123456789abcdef0123456789abcdef")
    binary = tmp_path / botapi.COMMIT / "bin" / "telegram-bot-api"
    binary.parent.mkdir(parents=True)
    binary.write_text("")
    done = []

    def tidy(path):
        done.append(path)
        if broken:
            raise RuntimeError("words of a message")
        return "cleaned"

    monkeypatch.setattr(botapi, "tidy", tidy)
    botapi.serve(cfg, build_root=tmp_path, execve=lambda *_: done.append("server"))
    assert done == [cfg.botapi_dir / "tqueue.binlog", "server"]
    said = capsys.readouterr()
    assert ("left: RuntimeError" if broken else "cleaned") in said.err
    assert "words" not in said.err + said.out


def test_a_log_that_cannot_be_written_does_not_hold_the_server(make_config, tmp_path, monkeypatch):
    """A full disk."""
    cfg = make_config()
    botapi.write_keys(cfg, "1234567", "0123456789abcdef0123456789abcdef")
    binary = tmp_path / botapi.COMMIT / "bin" / "telegram-bot-api"
    binary.parent.mkdir(parents=True)
    binary.write_text("")

    class Full:
        def write(self, text):
            raise OSError(28, "No space left on device")

        def flush(self):
            raise OSError(28, "No space left on device")

    monkeypatch.setattr(sys, "stderr", Full())
    started = []
    botapi.serve(cfg, build_root=tmp_path, execve=lambda *_: started.append(True))
    assert started == [True]


def test_the_servers_folder_and_logs_stay_out_of_time_machine(make_config):
    """The final review's I5: the server keeps the bot's token and session under its folder (spec 5.3)."""
    cfg = make_config()
    run = Runner()
    botapi.exclude_from_backups(cfg, run=run)
    excluded = [call[2] for call in run.calls if call[:2] == ["tmutil", "addexclusion"]]
    assert str(cfg.botapi_dir) in excluded
    assert str(cfg.data_dir / "logs" / "botapi.log") in excluded


def test_a_named_instance_has_its_own_agent_and_server_folder(make_config, tmp_path):
    from helpers import BASE_CONFIG
    from klepa_core.instance import PROGRAMS_HOME

    cfg = make_config(text='instance = "family"\n' + BASE_CONFIG)
    botapi.write_keys(cfg, "1234567", "0123456789abcdef0123456789abcdef")
    path = botapi.install_agent(
        cfg, tmp_path / "config.toml", Path("/py/python"), agents_dir=tmp_path, run=Runner(), uid=501
    )
    assert path.name == "klepa.family.botapi.plist"
    assert plistlib.loads(path.read_bytes())["Label"] == "klepa.family.botapi"
    assert botapi.server_root(cfg) == PROGRAMS_HOME / "family" / "botapi"
    assert botapi.server_root(make_config()) == PROGRAMS_HOME / "botapi"
