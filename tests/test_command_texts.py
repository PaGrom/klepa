"""#242: every text that tells a person to run something names this install's own `klepa` command and its config,
so it can be pasted as is."""

import re
import shlex
from pathlib import Path

from klepa_core import instance
from klepa_core.config import load_config
from klepa_core.locale import SERVICE_FIELDS, load_locale

ROOT = Path(__file__).resolve().parent.parent
COMMANDS = re.compile(
    r"klepa-core (host|service|setup|move|upgrade|botapi|import-vault|status|restore|backup|init)\b|klepa-core: "
)
# lines that may still say klepa-core: the old name described, never a command to paste
ALLOWED = ("User-Agent",)


def test_command_is_the_quoted_program_root_klepa():
    assert instance.command("family") == shlex.quote(str(instance.PROGRAMS_HOME / "family" / "klepa"))
    assert instance.command(None) == shlex.quote(str(instance.PROGRAMS_HOME / "klepa"))
    assert instance.command("family").startswith("'")  # Application Support has a space


def test_service_texts_name_the_installs_command_and_config(make_config, install):
    make_config()
    path = install["tmp"] / "with space" / "config.toml"
    path.parent.mkdir()
    path.write_text((install["tmp"] / "config.toml").read_text(encoding="utf-8"), encoding="utf-8")
    cfg = load_config(path)
    text = cfg.locale.service_text("upgrade_not_started", version="1.0")
    assert instance.command(cfg.instance) in text
    assert shlex.quote(str(path.resolve())) in text
    assert "<name>" not in text
    assert "<config>" not in text


def test_every_command_text_takes_klepa_and_config():
    for key in ("model_gone_unlisted", "model_switch_failed", "upgrade_not_started", "upgrade_stuck",
                "alert_host_turn_failed", "alert_host_model_auth", "alert_reader_reset_failed",
                "alert_jobs_not_starting"):  # fmt: skip
        assert {"klepa", "config"} <= set(SERVICE_FIELDS[key]), key


def test_a_locale_without_a_config_shows_the_generic_command():
    text = load_locale("en").service_text("alert_host_model_auth")
    assert instance.GENERIC_COMMAND in text
    assert "--config <config>" in text


def test_the_command_stands_on_its_own_line():
    text = load_locale("en").service_text("upgrade_not_started", version="1.0")
    assert f"\n{instance.GENERIC_COMMAND} upgrade --config <config>" in text


def test_no_text_names_klepa_core_as_a_command():
    files = [
        *sorted((ROOT / "core" / "klepa_core" / "locales").glob("*.toml")),
        *sorted((ROOT / "core" / "klepa_core" / "setup" / "texts").glob("*.toml")),
        *sorted((ROOT / "core" / "klepa_core").rglob("*.py")),
        ROOT / "install.sh",
        *sorted((ROOT / "docs").glob("*.md")),
    ]
    found = [
        f"{path.relative_to(ROOT)}:{number}: {line.strip()}"
        for path in files
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if COMMANDS.search(line) and not any(word in line for word in ALLOWED)
    ]
    assert found == []


# ---- setup and the command line (#242, part 3) -----------------------------------------------------------------------
def test_setup_texts_name_the_instances_command_once_it_is_chosen():
    from klepa_core.setup.texts import Texts

    texts = Texts("en")
    assert instance.GENERIC_COMMAND in texts.get("models_unknown")
    texts.use_instance("rehearsal")
    text = texts.get("models_unknown")
    assert f"{instance.command('rehearsal')} setup --instance rehearsal --from model" in text
    assert f"--config {shlex.quote('/a b/config.toml')}" in texts.get("not_running", config="/a b/config.toml")


def test_the_command_line_calls_itself_klepa(capsys):
    import pytest

    from klepa_core.__main__ import main

    with pytest.raises(SystemExit):
        main(["setup", "--from", "nonsense"])
    err = capsys.readouterr().err
    assert "klepa setup: error:" in err
    assert "klepa-core" not in err
