"""#494: each member's stand-in index is stored once and never reused, so memory stored with stand-ins keeps naming
the same person."""

import sqlite3
from pathlib import Path

from klepa_core import db
from klepa_core.config import Member
from klepa_core.host import standins

A = Member("p-a", 30, "A", "member")
B = Member("p-b", 10, "B", "member")
C = Member("p-c", 20, "C", "member")


def conn() -> sqlite3.Connection:
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    db.migrate(c)
    return c


def test_the_first_assignment_follows_telegram_id_order():
    assert standins.assign(conn(), [A, B, C]) == {"p-b": 1, "p-c": 2, "p-a": 3}


def test_an_index_is_kept_when_members_change():
    c = conn()
    first = standins.assign(c, [A, B])
    second = standins.assign(c, [B, C])
    assert second == {"p-b": first["p-b"], "p-c": 3}


def test_a_retired_index_is_never_reused():
    c = conn()
    standins.assign(c, [A, B])  # B 1, A 2
    standins.retire(c, "p-b", 5.0)
    assert standins.assign(c, [A, C]) == {"p-a": 2, "p-c": 3}


def test_a_new_member_never_takes_an_index_whose_folder_exists():
    c = conn()
    standins.assign(c, [A])
    assert standins.assign(c, [A, C], taken={5}) == {"p-a": 1, "p-c": 6}


def test_a_returning_member_gets_their_old_index_back():
    c = conn()
    standins.assign(c, [A, B])
    standins.retire(c, "p-a", 5.0)
    assert standins.assign(c, [A, B])["p-a"] == 2


def test_forms_keep_every_last_name_newest_first():
    c = conn()
    standins.see(c, "p-a", "Old", "", 1.0)
    standins.see(c, "p-a", "New", "newname", 2.0)
    standins.see(c, "p-a", "New", "", 3.0)
    assert standins.forms(c) == {"p-a": {"last_name": ["New", "Old"], "username": ["newname"]}}


def test_agent_ids_are_opaque(tmp_path: Path):
    assert standins.agent_id(3) == "m3"
    for name in ("agents/m3", "agents/main", "agents/m3x", "workspace-m7", "workspace"):
        (tmp_path / name).mkdir(parents=True)
    assert standins.taken_on_disk(tmp_path) == {3, 7}
    assert standins.taken_on_disk(tmp_path / "missing") == set()


def test_an_empty_table_beside_agent_folders_is_not_seeded_by_order():
    """A core.db from before the table (a restored snapshot) beside agents' folders: ordering by Telegram id could hand
    a member someone else's agent, so every member gets an index above the folders' (review of #507)."""
    assert standins.assign(conn(), [A, B, C], taken={1, 2, 3}) == {"p-b": 4, "p-c": 5, "p-a": 6}


def test_the_stored_indexes_are_read_without_writing(tmp_path: Path):
    """What install and a hold read: the indexes Core stored, from a database they never write."""
    path = tmp_path / "core.db"
    assert standins.stored(path) == {}  # no database yet: a first install
    c = db.connect(path)
    c.execute("CREATE TABLE other(x)")
    assert standins.stored(path) == {}  # a database from before the table
    db.migrate(c)
    standins.assign(c, [A, B])
    c.close()
    assert standins.stored(path) == {"p-b": 1, "p-a": 2}


def test_a_locked_database_is_not_taken_for_one_without_the_table(tmp_path: Path, monkeypatch):
    """Review of #513: only "no such table" means no indexes yet; a locked database is raised, not hidden."""
    import pytest

    path = tmp_path / "core.db"
    path.touch()

    class Locked:
        def execute(self, *args):
            raise sqlite3.OperationalError("database is locked")

        def close(self):
            pass

    monkeypatch.setattr(standins.sqlite3, "connect", lambda *args, **kwargs: Locked())
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        standins.stored(path)
