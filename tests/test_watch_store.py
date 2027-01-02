"""The table of the watched pages (#1125): what is kept, for how long, and what ends one."""

import json
import re
from pathlib import Path

import pytest

import klepa_core
from klepa_core import db
from klepa_core.links.price import Own
from klepa_core.modules.builtin import LINKS
from klepa_core.watch import store
from klepa_core.watch.place import Place, Spot, mark

NOW = 1_800_000_000.0
DAY = 86_400.0
WORDS = ("words", "address", "title", "host", "place", "seen", "wall", "so")
CHAIR = Place((Spot("249 €", ((-1, mark("Chair")),)),), Own("249", "EUR", True))


def add(conn, person="member", address="https://example.org/chair", **given):
    its = {
        "message": 7,
        "words": "tell me when it is cheaper",
        "title": "Armchair Oslo",
        "host": "example.org",
        "what": "price",
        "below": 236.55,
        "place": CHAIR,
        "lines": ["Chair", "249 €"],
        "until": NOW + 90 * DAY,
        "next_at": NOW + 3600,
        "now": NOW,
        **given,
    }
    return store.add(conn, person=person, address=address, **its)


@pytest.fixture
def conn(core_db):
    return core_db[1]


def row(conn, watch):
    return conn.execute("SELECT * FROM watch WHERE id = ?", (watch,)).fetchone()


def erased(conn, watch):
    its = row(conn, watch)
    return all(its[name] is None for name in WORDS)


def test_one_is_kept(conn):
    its = row(conn, add(conn))
    assert (its["state"], its["ok_at"], its["what"], its["below"]) == ("on", NOW, "price", 236.55)
    assert Place.read(its["place"]) == CHAIR
    assert json.loads(its["seen"]).keys() == {mark("Chair"), mark("249 €")}


def test_the_same_page_again_replaces_the_older_one(conn):
    first, other, theirs = add(conn), add(conn, address="https://example.org/lamp"), add(conn, person="owner")
    second = add(conn, below=200.0)
    assert [row(conn, one)["state"] for one in (first, other, theirs, second)] == ["stopped", "on", "on", "on"]
    assert erased(conn, first)


def test_ten_at_most(conn):
    for number in range(store.MOST):
        assert add(conn, address=f"https://example.org/{number}") is not None
    assert add(conn, address="https://example.org/more") is None
    assert add(conn, address="https://example.org/3") is not None  # in the place of its own older one
    assert add(conn, person="owner") is not None


def test_what_is_ended_is_erased_at_once_and_its_number_is_never_given_again(conn):
    watch = add(conn)
    store.end(conn, watch, "stopped", None, NOW)
    assert (row(conn, watch)["state"], row(conn, watch)["ended_at"]) == ("stopped", NOW)
    assert erased(conn, watch)
    conn.execute("DELETE FROM watch")
    assert add(conn) > watch


# --- forgetting ---


@pytest.mark.parametrize("state", ["on", "so", "told", "ended", "restored"])
@pytest.mark.parametrize("words", ["CHEAPER", "armchair"])
def test_what_they_have_forgotten_is_watched_no_more(conn, state, words):
    """By their sentence, or by the name of the thing: else she would write of what she was to forget."""
    mine, other = add(conn), add(conn, address="https://e.org", words="are there dates?", title="Festival")
    theirs = add(conn, person="owner")
    conn.execute("UPDATE watch SET state = ?, tell = 'so' WHERE id = ?", (state, mine))
    store.forget_words(conn, "member", words, NOW)
    assert erased(conn, mine)
    assert (row(conn, mine)["state"], row(conn, mine)["why"], row(conn, mine)["tell"]) == ("ended", "forgotten", None)
    assert [row(conn, one)["state"] for one in (other, theirs)] == ["on", "on"]


def test_a_part_of_a_word_in_the_things_name_ends_nothing(conn):
    watch = add(conn)
    store.forget_words(conn, "member", "arm", NOW)
    assert row(conn, watch)["state"] == "on"


def test_its_message_that_has_not_left_yet_never_does(conn):
    watch = add(conn)
    for key in (f"watch:{watch}:1", f"watch_day:{watch}:1", f"watch:{watch}1:1"):
        conn.execute(
            "INSERT INTO outbound(idempotency_key, origin, method, chat_id, payload, state, created_at, updated_at) "
            "VALUES (?, 'core', 'sendMessage', 1, '{}', 'PENDING', '', '')",
            (key,),
        )
    store.forget_words(conn, "member", "cheaper", NOW)
    assert [one[0] for one in conn.execute("SELECT state FROM outbound ORDER BY id")] == ["FAILED", "FAILED", "PENDING"]


# --- what time takes away ---


def test_words_stay_thirty_days_after_the_end_and_the_row_sixty(conn):
    watches = [add(conn, address=f"https://example.org/{number}") for number in range(4)]
    on, told, day, older = watches
    for watch, state, ended in ((told, "told", 29), (day, "ended", 31), (older, "ended", 61)):
        conn.execute("UPDATE watch SET state = ?, ended_at = ? WHERE id = ?", (state, NOW - ended * DAY, watch))
    conn.execute("UPDATE watch SET tell = 'day' WHERE id = ?", (day,))
    store.forget_old(conn, NOW)
    assert not erased(conn, on)
    assert not erased(conn, told)
    assert erased(conn, day)
    assert row(conn, day)["tell"] is None
    assert row(conn, older) is None


# --- after a restore ---


def test_after_a_restore_all_stand_still(conn):
    on, so, told, stopped = (add(conn, address=f"https://example.org/{number}") for number in range(4))
    conn.execute("UPDATE watch SET state = 'so', tell = 'so', so = '{}', so_at = 1 WHERE id = ?", (so,))
    conn.execute("UPDATE watch SET state = 'told', ended_at = 1 WHERE id = ?", (told,))
    store.end(conn, stopped, "stopped", None, NOW)
    store.after_restore(conn, NOW + 5)
    for watch in (on, so):
        its = row(conn, watch)
        assert (its["state"], its["tell"], its["restored_at"], its["next_at"]) == (
            "restored",
            "restored",
            NOW + 5,
            None,
        )
        assert (its["so"], its["address"] is None) == (None, False)
    assert erased(conn, told)  # what was told may have been forgotten since
    store.forget_old(conn, NOW + 5 + 29 * DAY)
    assert row(conn, on)["state"] == "restored"
    store.forget_old(conn, NOW + 5 + 31 * DAY)  # nobody answered
    assert (row(conn, on)["state"], row(conn, on)["why"]) == ("ended", "restore")
    assert erased(conn, on)


# --- nothing sets one yet ---


def test_nothing_can_set_a_watch_yet():
    """Until part 3 of #1125 the table stays empty: no code of the product calls `add`, and no other one inserts."""
    core = Path(klepa_core.__file__).parent
    texts = {path.relative_to(core).as_posix(): path.read_text(encoding="utf-8") for path in core.rglob("*.py")}
    assert [name for name, text in texts.items() if re.search(r"INSERT[^\"]*INTO watch\b", text)] == ["watch/store.py"]
    users = [
        name
        for name, text in texts.items()
        if re.search(r"\bwatch(es|_store|ed_store)?\.add\(|store import .*\badd\b", text)
    ]
    assert users == []
    assert "watch" not in LINKS.tools["look"]["schema"]["properties"]


def test_schema_74_changes_nothing_that_was_there(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "_v75", lambda conn: None)  # of 74 alone
    with monkeypatch.context() as older:
        older.setattr(db, "_v74", lambda conn: None)
        conn = db.connect(tmp_path / "core.db")
        db.migrate(conn)
    before = {tuple(one) for one in conn.execute("SELECT name, sql FROM sqlite_master")}
    assert db.migrate(conn) == 75
    after = {tuple(one) for one in conn.execute("SELECT name, sql FROM sqlite_master")}
    assert before <= after
    assert {name for name, _ in after - before} == {"watch", "watch_due", "watch_person"}
    conn.close()
