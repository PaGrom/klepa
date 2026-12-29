"""`klepa module` (#635): it checks a module and leaves requests; only Core installs."""

import json

import pytest

from klepa_core import __main__ as cli
from klepa_core import db
from klepa_core.modules import desk
from klepa_core.modules.bundle import read_bundle
from klepa_core.modules.store import ModuleStore
from klepa_core.processing.sandbox import sandbox_available
from modules_kit import serving, write_bundle


@pytest.fixture
def cfg(make_config):
    return make_config()


@pytest.fixture
def folder(tmp_path):
    return write_bundle(tmp_path / "my-folder", files={"server.py": serving()})


@pytest.fixture
def run(cfg):
    return lambda *words: cli.main(["module", *map(str, words), "--config", str(cfg.source)])


def requests(cfg):
    found = sorted((cfg.data_dir / "modules" / "_requests").glob("*"))
    return [(path, json.loads((path / "request.json").read_text())) for path in found]


@pytest.fixture
def installed(cfg, folder):
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    db.seed(conn, cfg)
    store = ModuleStore(conn, cfg.modules_dir, cfg.module_keys_dir)
    bundle = read_bundle(folder, forbidden_hosts=())
    store.stage([bundle])
    store.install([(bundle, {})], ["owner"])
    conn.close()


@pytest.mark.skipif(not sandbox_available(), reason="needs macOS's sandbox")
def test_module_check_prints_the_card_and_installs_nothing(run, cfg, folder, capsys):
    assert run("check", folder) == 0

    out = capsys.readouterr().out
    assert "\u201cDemo\u201d: allow it?" in out
    assert "Version 0.1.0" in out
    assert "demo_look(place: text): Looks." in out
    assert "api.example.org:443" in out
    assert requests(cfg) == []
    assert not (cfg.data_dir / "modules" / "demo").exists()


@pytest.mark.skipif(not sandbox_available(), reason="needs macOS's sandbox")
def test_module_check_prints_the_whole_log(run, tmp_path, capsys):
    """#1226: its author sees each sentence as the owner will."""
    log = "".join(f'[changes."0.0.{n}"]\nen = "Change {n}."\n' for n in range(1, 12))
    log += '[changes."0.1.0"]\nen = "The newest."\n'
    assert run("check", write_bundle(tmp_path / "logged", add=log, files={"server.py": serving()})) == 0
    out = capsys.readouterr().out
    assert "\u2022 0.1.0: \u201cThe newest.\u201d" in out
    assert "\u2022 0.0.1: \u201cChange 1.\u201d" in out  # on the second page


@pytest.mark.skipif(not sandbox_available(), reason="needs macOS's sandbox")
def test_check_says_what_is_wrong(run, tmp_path, capsys):
    broken = write_bundle(tmp_path / "broken", files={"server.py": "raise SystemExit(1)"})
    assert run("check", broken) == 2
    assert "did not start" in capsys.readouterr().err

    long = [
        (
            '"api.example.org:443"',
            ", ".join(f'"{"h" * 60}.{"o" * 60}.{"s" * 60}.{"t" * 40}{n}.org:443"' for n in range(20)),
        )
    ]
    assert run("check", write_bundle(tmp_path / "long", change=long, files={"server.py": serving()})) == 2
    assert "one message" in capsys.readouterr().err


def test_module_install_leaves_one_request(run, cfg, folder, capsys):
    assert run("install", folder) == 0

    [(path, what)] = requests(cfg)
    assert what == {"action": "install", "modules": ["demo"], "sources": ["my-folder"]}
    assert (path / "demo" / "server.py").read_text() == serving()
    assert path.stat().st_mode & 0o777 == 0o700
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert "Allow" in capsys.readouterr().out


def test_a_shipped_module_goes_by_its_name(run, cfg, tmp_path, monkeypatch):
    write_bundle(tmp_path / "shipped" / "demo")
    monkeypatch.setattr(desk, "SHIPPED", tmp_path / "shipped")

    assert run("install", "demo") == 0

    [(_, what)] = requests(cfg)
    assert what["sources"] == [""]


def test_what_is_no_module_is_refused_here(run, cfg, tmp_path, capsys):
    odd = write_bundle(tmp_path / "odd")
    (odd / "a\x1b[2Jb").symlink_to("/etc")
    assert run("install", odd) == 2
    assert "\x1b" not in capsys.readouterr().err
    assert run("install", tmp_path / "none") == 2
    telegram = write_bundle(tmp_path / "telegram", change=[("api.example.org", "api.telegram.org")])
    assert run("install", telegram) == 2
    assert requests(cfg) == []


def test_module_on_off_remove_list(run, cfg, installed, capsys):
    assert run("list") == 0
    assert "demo 0.1.0 (Demo): owner" in capsys.readouterr().out

    assert run("on", "demo", "--person", "member") == 0
    assert run("off", "demo", "--person", "owner") == 0
    assert run("remove", "demo") == 0

    assert sorted((what for _, what in requests(cfg)), key=str) == [
        {"action": "off", "module": "demo", "person": "owner"},
        {"action": "on", "module": "demo", "person": "member"},
        {"action": "remove", "module": "demo"},
    ]


def test_an_entry_of_cores_own_is_turned_on_and_off_and_listed(run, cfg, installed, capsys):
    """#737: it is there with nothing installed, and there is nothing of it to install or to remove."""
    assert run("on", "links", "--person", "member") == 0
    assert run("off", "links", "--person", "owner") == 0
    assert [what["module"] for _, what in requests(cfg)] == ["links", "links"]
    assert run("list") == 0
    assert "links (Links, part of Klepa): nobody" in capsys.readouterr().out
    assert run("remove", "links") == 2
    assert "module off links" in capsys.readouterr().err
    assert run("install", "links") == 2
    assert "module on links" in capsys.readouterr().err
    assert len(requests(cfg)) == 2


def test_before_core_brought_the_database_up_only_its_own_entries_wait(run, cfg, installed, capsys):
    """Between an update of Klepa and Core's next start; the installed modules answer as ever."""
    conn = db.connect(cfg.core_db_path)
    conn.execute("DROP TABLE module_builtin_person")
    conn.close()
    assert run("list") == 0
    assert capsys.readouterr().out == "demo 0.1.0 (Demo): owner\n"
    assert run("on", "demo", "--person", "member") == 0
    assert run("on", "links", "--person", "member") == 2
    assert "start Klepa first" in capsys.readouterr().err
    assert len(requests(cfg)) == 1


def test_an_entry_of_cores_own_waits_for_cores_first_start(run, cfg, capsys):
    assert run("on", "links", "--person", "member") == 2
    assert "start Klepa first" in capsys.readouterr().err


def test_an_unknown_person_or_module_is_an_error(run, cfg, installed, capsys):
    assert run("on", "demo", "--person", "stranger") == 2
    assert "stranger" in capsys.readouterr().err
    assert run("remove", "none") == 2
    assert "none" in capsys.readouterr().err
    assert requests(cfg) == []


def test_list_before_core_ever_ran(run, capsys):
    assert run("list") == 0
    assert "no modules" in capsys.readouterr().out
