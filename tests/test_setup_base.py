"""The setup run's parts that need no Telegram: its progress, what it finds on this Mac, and how it asks."""

import hashlib
import json
import plistlib
import socket
import stat
from contextlib import closing

import pytest

from klepa_core.setup import discover, state, ui


def test_progress_survives_a_reload(tmp_path):
    path = tmp_path / "setup.json"
    progress = state.Progress(path)
    progress.set_answer("instance", "family")
    progress.mark("checks")
    again = state.Progress(path)
    assert again.done("checks")
    assert not again.done("folders")
    assert again.answers["instance"] == "family"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.parametrize("key", ["token", "bot_token", "api_hash", "setup_token", "secret"])
def test_progress_never_keeps_a_secret(tmp_path, key):
    with pytest.raises(ValueError, match="secret"):
        state.Progress(tmp_path / "setup.json").set_answer(key, "x")


def test_progress_can_redo_a_step(tmp_path):
    progress = state.Progress(tmp_path / "setup.json")
    for step in ("checks", "folders", "bot"):
        progress.mark(step)
    progress.redo("folders")
    assert progress.done("checks")
    assert not progress.done("folders")
    assert progress.done("bot")  # one step again: a new bot token keeps the members paired after it


def _plist(agents, label, config):
    args = ["/py", "-m", "klepa_core", "run", "--config", str(config)]
    (agents / f"{label}.plist").write_bytes(plistlib.dumps({"Label": label, "ProgramArguments": args}))


def test_installs_are_found_by_their_core_agents(tmp_path):
    agents = tmp_path / "agents"
    agents.mkdir()
    _plist(agents, "klepa.core", tmp_path / "test.toml")
    _plist(agents, "klepa.family.core", tmp_path / "family.toml")
    (agents / "klepa.watchdog.plist").write_bytes(plistlib.dumps({"Label": "klepa.watchdog"}))
    (agents / "other.plist").write_bytes(b"not a plist")
    found = sorted(discover.installs(agents), key=lambda i: i.label)
    assert [(i.label, i.instance, i.config) for i in found] == [
        ("klepa.core", None, tmp_path / "test.toml"),
        ("klepa.family.core", "family", tmp_path / "family.toml"),
    ]


def test_token_hashes_of_other_installs_and_the_old_klepa(tmp_path):
    family, service = tmp_path / "family.token", tmp_path / "service.token"
    family.write_text("111:AAA\n")
    service.write_text("222:BBB")
    config = tmp_path / "config.toml"
    config.write_text(f'[telegram]\ntoken_file = "{family}"\n[service_bot]\ntoken_file = "{service}"\n')
    old = tmp_path / "openclaw.json"
    old.write_text(json.dumps({"channels": {"telegram": {"botToken": "333:CCC"}}}))
    hashes = discover.token_hashes([config, tmp_path / "missing.toml"], old)
    assert hashes == {hashlib.sha256(t.encode()).hexdigest() for t in ("111:AAA", "222:BBB", "333:CCC")}


def test_a_stored_token_of_the_old_klepa_is_hashed(tmp_path):
    """Stage 6: the old Klepa keeps its token in its secret store, and a new install must not take it unasked."""
    from fakeold import make_old

    root = make_old(tmp_path / "old", token="444:DDD", token_mode="store")
    hashes = discover.token_hashes([], root / "openclaw.json")
    assert hashes == {hashlib.sha256(b"444:DDD").hexdigest()}


def test_ports_of_other_installs(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text("[telegram]\nbot_api_port = 8090\n[host]\napi_port = 19211\n")
    assert discover.ports_in([config]) >= {8090, 19211, 19202, 19300}


def test_free_ports_skip_taken_and_bound():
    with closing(socket.socket()) as held:
        held.bind(("127.0.0.1", 0))
        bound = held.getsockname()[1]
        ports = discover.free_ports(bound, taken={bound + 1}, count=2)
    assert bound not in ports
    assert bound + 1 not in ports
    assert len(ports) == 2


@pytest.mark.parametrize(
    ("printed", "code"),
    [
        ('(\n    "ru-RS",\n    "en-RS"\n)', "ru"),
        ('(\n    "de-DE"\n)', "en"),
        ('(\n    "sr-Latn-RS"\n)', "sr"),
        ("", "en"),
    ],
)
def test_the_macs_language_picks_the_locale(printed, code):
    assert discover.mac_locale(read=lambda: printed) == code


def test_the_macs_time_zone(tmp_path):
    link = tmp_path / "localtime"
    link.symlink_to("/var/db/timezone/zoneinfo/Europe/Belgrade")
    assert discover.mac_timezone(link) == "Europe/Belgrade"
    assert discover.mac_timezone(tmp_path / "none") == "UTC"


def test_a_scripted_run_names_the_flag_it_lacks():
    asker = ui.Scripted({"instance": "family"}, secrets={})
    assert asker.text("instance", default=None) == "family"
    assert asker.text("timezone", default="UTC") == "UTC"
    with pytest.raises(ui.Missing, match="--data-dir"):
        asker.text("data_dir", default=None)
    with pytest.raises(ui.Missing, match="stdin"):
        asker.secret("bot_token")


def test_setup_command_passes_its_answers_without_a_config(monkeypatch: pytest.MonkeyPatch) -> None:
    import klepa_core.__main__ as cli
    import klepa_core.setup as setup

    seen = {}

    def fake_run(args: object) -> int:
        seen["args"] = args
        return 0

    monkeypatch.setattr(setup, "run", fake_run)
    code = cli.main(
        [
            "setup",
            "--instance",
            "trial",
            "--yes",
            "--model",
            "chatgpt",
            "--model-id",
            "openai/gpt-6.1-sol",
            "--no-reading",
            "--from",
            "bot",
        ]
    )
    assert code == 0
    args = seen["args"]
    assert args.instance == "trial"
    assert args.yes is True
    assert args.model == "chatgpt"
    assert args.model_id == "openai/gpt-6.1-sol"
    assert args.reading is False
    assert args.from_step == "bot"


def test_setup_command_refuses_an_unknown_step() -> None:
    import klepa_core.__main__ as cli

    with pytest.raises(SystemExit):
        cli.main(["setup", "--from", "nowhere"])


def test_progress_keeps_the_path_of_a_token_file(tmp_path) -> None:
    progress = state.Progress(tmp_path / "setup.json")
    progress.set_answer("token_file", "/x/keys/family-bot.token")
    assert progress.answers["token_file"] == "/x/keys/family-bot.token"
