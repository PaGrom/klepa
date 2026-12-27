"""`klepa web-search` (#63): the owner stores Brave's key and turns web search on for a person, at the Mac."""

import contextlib
import io
import stat
import sys

import pytest

from helpers import BASE_CONFIG
from klepa_core import __main__ as cli
from klepa_core import db
from klepa_core.config import ConfigError, load_config, set_web_search
from klepa_core.events import EventLog
from klepa_core.host.websearch import WebSearches


@pytest.fixture
def path(make_config):
    return make_config().source


def run(path, *words):
    return cli.main(["web-search", *words, "--config", str(path)])


def test_the_config_gets_the_people_and_keeps_the_rest(path):
    before = path.read_text()
    path.chmod(0o640)
    set_web_search(path, ["member"])
    assert path.read_text() == before + '\n[web_search]\npeople = ["member"]\n'
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert load_config(path).web_search == ("member",)
    set_web_search(path, ["member", "owner"])
    assert path.read_text() == before + '\n[web_search]\npeople = ["member", "owner"]\n'
    set_web_search(path, [])
    assert path.read_text() == before + "\n[web_search]\npeople = []\n"
    assert load_config(path).web_search == ()


def test_a_list_written_by_hand_is_replaced_whole(path):
    head, members = BASE_CONFIG.split("[[members]]", 1)
    text = path.read_text()
    at = text.index("[[members]]")
    by_hand = '# who may search\n[web_search]\n# the two of us\npeople = [\n  "owner",\n  "member",\n]\n\n'
    path.write_text(text[:at] + by_hand + text[at:])
    assert head
    assert members
    set_web_search(path, ["owner"])
    expected = '# who may search\n[web_search]\n# the two of us\npeople = ["owner"]\n\n'
    assert path.read_text() == text[:at] + expected + text[at:]


def test_a_table_with_no_people_gets_them(path):
    text = path.read_text()
    path.write_text(text + "\n[web_search]\n")
    set_web_search(path, ["owner"])
    assert path.read_text() == text + '\n[web_search]\npeople = ["owner"]\n'


def test_an_unknown_person_changes_nothing(path):
    before = path.read_bytes()
    with pytest.raises(ConfigError, match="stranger"):
        set_web_search(path, ["stranger"])
    assert path.read_bytes() == before
    assert [item.name for item in path.parent.glob(".config*")] == []


def test_on_and_off_for_a_person(path, capsys):
    assert run(path, "on", "--person", "member") == 0
    assert load_config(path).web_search == ("member",)
    out = capsys.readouterr().out
    assert "service restart --config" in out
    assert "web-search key --config" in out  # none is stored yet
    assert run(path, "on", "--person", "member") == 0
    assert run(path, "on", "--person", "owner") == 0
    assert load_config(path).web_search == ("member", "owner")
    assert run(path, "off", "--person", "member") == 0
    assert load_config(path).web_search == ("owner",)
    capsys.readouterr()
    assert run(path, "on", "--person", "stranger") == 2
    assert run(path, "off", "--person", "stranger") == 2
    assert load_config(path).web_search == ("owner",)
    assert "stranger" in capsys.readouterr().err


def test_the_key_is_stored_and_never_shown(path, capsys, monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.StringIO("not-a-key\n"))
    assert run(path, "key") == 0
    key = load_config(path).brave_key_path
    assert key.read_text() == "not-a-key"
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    shown = capsys.readouterr()
    assert "not-a-key" not in shown.out + shown.err
    assert "service restart --config" in shown.out


@pytest.mark.parametrize("paste", ["", " \n", "qx1 qx2\n", "qx1\nqx2\n", "qx\u00f61"])
def test_a_paste_that_is_no_key_is_refused(path, capsys, monkeypatch, paste):
    monkeypatch.setattr(sys, "stdin", io.StringIO(paste))
    assert run(path, "key") == 2
    assert not load_config(path).brave_key_path.exists()
    shown = capsys.readouterr()
    assert all(word not in shown.out + shown.err for word in paste.split())


def test_status_says_who_has_it_and_never_what_was_searched(path, capsys, monkeypatch):
    set_web_search(path, ["member"])
    assert run(path, "status") == 0  # before Core ever ran
    out = capsys.readouterr().out
    assert "no Brave key" in out
    monkeypatch.setattr(sys, "stdin", io.StringIO("not-a-key"))
    assert run(path, "key") == 0
    cfg = load_config(path)
    with contextlib.closing(db.connect(cfg.core_db_path)) as conn:
        db.migrate(conn)
        db.seed(conn, cfg)
        searches = WebSearches(conn, EventLog(conn), zone=cli.ZoneInfo(cfg.timezone))
        assert searches.ask("member", "run-1", "call-1", "tide tables") is None
    capsys.readouterr()
    assert run(path, "status") == 0
    out = capsys.readouterr().out
    assert "owner: off" in out
    assert "member: on, searches today: 1" in out
    assert "the household: 1 of 1000 searches in the last 31 days" in out
    assert "a Brave key is stored" in out
    assert "tide" not in out
    assert "not-a-key" not in out
