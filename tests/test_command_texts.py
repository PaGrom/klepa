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
                "alert_jobs_not_starting", "alert_module_missing", "alert_module_changed", "module_unusable",
                "module_unneeded", "alert_tools_missing", "alert_talk_reset_failed",
                "alert_notes_still_off"):  # fmt: skip
        assert {"klepa", "config"} <= set(SERVICE_FIELDS[key]), key


def test_a_locale_without_a_config_shows_the_generic_command():
    text = load_locale("en").service_text("alert_host_model_auth")
    assert instance.GENERIC_COMMAND in text
    assert "--config <config>" in text


def test_the_command_stands_on_its_own_line():
    text = load_locale("en").service_text("upgrade_not_started", version="1.0")
    assert f"\n{instance.GENERIC_COMMAND} upgrade --config <config>" in text


def test_a_module_text_gives_its_command_on_its_own_line():
    for language in ("en", "ru", "sr", "uk"):
        locale = load_locale(language)
        for key, action in (
            ("alert_module_missing", "install"),
            ("alert_module_changed", "install"),
            ("module_unneeded", "remove"),
            ("module_unusable", "check"),
        ):
            fields = {"modules": "demo"} if "modules" in SERVICE_FIELDS[key] else {}
            text = locale.service_text(key, **fields)
            assert re.search(
                rf"\n{re.escape(instance.GENERIC_COMMAND)} module {action} <[^<>]+> --config <config>$", text
            )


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
    assert not found, "\n".join(found)


def test_no_message_of_core_names_a_bare_klepa_command():
    """#466: `klepa host install` without its path is "command not found" for someone who has not put it on PATH."""
    import ast

    bare = re.compile(r"\bklepa (host|service|setup|move|upgrade|botapi|import-vault|restore|init)\b")
    allowed = {"Written by klepa setup"}  # a comment in the config: who wrote it, nothing to run
    found = []
    for path in sorted((ROOT / "core" / "klepa_core").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docs = {
            id(node.body[0].value)
            for node in ast.walk(tree)
            if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
            and node.body
            and isinstance(node.body[0], ast.Expr)
        }
        for node in ast.walk(tree):
            said = node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else ""
            if id(node) not in docs and bare.search(said) and not any(word in said for word in allowed):
                found.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert not found, "\n".join(found)


def test_a_message_of_core_gives_a_command_with_its_klepa():
    """Review of #466: "run host login again" is no command either, and names no install."""
    import ast

    words = re.compile(
        r"\b(host (install|login|models)|service (install|uninstall|restart)|move --(check|back|draft)"
        r"|botapi (keys|install|use|status)|setup --)\b"
    )
    found = []
    for path in sorted((ROOT / "core" / "klepa_core").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        if path.name == "compose.py":  # a comment in the config, nothing to paste
            continue
        docs = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}
        inside = {id(part) for node in ast.walk(tree) if isinstance(node, ast.JoinedStr) for part in node.values}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Constant) or not isinstance(node.value, str) or id(node) in docs:
                continue
            if re.search(r".<(this )?config>", node.value):  # Core knows its config, so it says it
                found.append(f"{path.relative_to(ROOT)}:{node.lineno}: a config to fill in")
            for match in words.finditer(node.value):
                after_the_program = match.start() == 1 and id(node) in inside  # f"{klepa} host login"
                if match.start() > 0 and not after_the_program:
                    found.append(f"{path.relative_to(ROOT)}:{node.lineno}: {match[0]}")
    assert not found, "\n".join(found)


def test_a_setup_command_is_pasted_whole_and_nothing_more():
    """#466: a full stop after the command was pasted with it. A command ends its line, or a word follows it."""
    from klepa_core.setup.texts import Texts

    for code in ("en", "ru", "uk", "sr"):
        for key, text in Texts(code).raw.items():
            for line in text.splitlines():
                if re.search(r"(\{klepa\}|\bsetup) .*--", line):
                    assert not re.search(r"--[a-z-]+( [^\s]+)?[.,;]( |$)", line), (code, key)


def test_a_path_is_quoted_in_a_command_and_plain_in_a_sentence():
    from klepa_core.setup.texts import Texts

    said = Texts("en").get("other_install", label="klepa.test.core", config="/a b/config.toml")
    assert "(/a b/config.toml)" in said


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
