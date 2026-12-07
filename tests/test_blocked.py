"""Fenced delivery closed (2026-12-06): a member who blocked the family bot is recorded, shown and cleared."""

from klepa_core import db
from klepa_core.blocked import blocked_people, clear, mark


def test_marking_is_new_once_and_clearing_is_new_once(make_config):
    cfg = make_config()
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    db.seed(conn, cfg)
    assert mark(conn, 222222, "member") is True
    assert mark(conn, 222222, "member") is False
    assert blocked_people(conn) == ["member"]
    assert clear(conn, 222222) is True
    assert clear(conn, 222222) is False
    assert blocked_people(conn) == []


def test_schema_25_has_the_blocked_chats(make_config):
    cfg = make_config()
    conn = db.connect(cfg.core_db_path)
    assert db.migrate(conn) == 27
    assert conn.execute("SELECT COUNT(*) FROM blocked_chat").fetchone()[0] == 0
