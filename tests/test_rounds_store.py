"""#638: what the rounds keep, how long, and what a restore leaves of it."""

import json

import pytest

from klepa_core import db
from klepa_core.rounds import store

NOW = 1_830_000_000.0
DAY = 86400.0
TABLES = {
    "round", "round_matter", "round_question", "round_again", "find", "taste", "round_interest", "round_pref",
    "round_mark", "module_seen", "when_words", "when_run", "round_pick",
}  # fmt: skip


def a_round(conn, person="owner", *, slot="2027-12-28 11:00", state="done", at=NOW, picture=None):
    return conn.execute(
        "INSERT INTO round(person_id, slot, state, picture, queued_at) VALUES (?, ?, ?, ?, ?)",
        (person, slot, state, picture, at),
    ).lastrowid


def a_find(conn, one, *, person="owner", state="sent", at=NOW, text="The pool opens on Sunday."):
    return conn.execute(
        "INSERT INTO find(round_id, person_id, about, sort, text, do, also, state, made_at) "
        "VALUES (?, ?, 'item:1', 'chance', ?, 'Put it in', 'also', ?, ?)",
        (one, person, text, state, at),
    ).lastrowid


def of_everything(conn, at, slot):
    one = a_round(conn, slot=slot, at=at)
    a_find(conn, one, at=at)
    conn.execute("INSERT INTO round_matter VALUES (?, 'item:1', '1', 'told', ?)", (one, at))
    conn.execute(
        "INSERT INTO round_question(round_id, tool, about, words, state, at) "
        "VALUES (?, 'web_search', 'item:1', 'pool opening hours', 'asked', ?)",
        (one, at),
    )
    conn.execute("INSERT INTO round_pick VALUES (?, 'owner', 'fact', ?, 'item:1', 'aa', 'told', ?)", (one, slot, at))
    conn.execute("INSERT INTO module_seen VALUES ('owner', 'letters', ?, NULL, 'round', ?, ?)", (slot, one, at))
    return one


def test_the_schema_has_the_tables_of_the_rounds(core_db):
    _, conn, _ = core_db
    assert {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")} >= TABLES


def test_an_install_of_before_gets_the_tables_and_keeps_its_things(tmp_path, monkeypatch, make_config):
    conn = db.connect(tmp_path / "core.db")
    monkeypatch.setattr(db, "_v67", lambda conn: None)
    monkeypatch.setattr(db, "_v68", lambda conn: None)
    monkeypatch.setattr(db, "_v69", lambda conn: None)
    monkeypatch.setattr(db, "_v70", lambda conn: None)
    monkeypatch.setattr(db, "_v71", lambda conn: None)
    monkeypatch.setattr(db, "_v72", lambda conn: None)
    monkeypatch.setattr(db, "_v73", lambda conn: None)
    monkeypatch.setattr(db, "_v74", lambda conn: None)
    monkeypatch.setattr(db, "_v75", lambda conn: None)
    db.migrate(conn)
    db.seed(conn, make_config())
    assert not TABLES & {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    monkeypatch.undo()
    assert db.migrate(conn) == 75
    assert {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")} >= TABLES
    assert conn.execute("SELECT COUNT(*) FROM member").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM round_pref").fetchone()[0] == 0  # nobody has it


def test_one_round_for_a_person_and_a_time(core_db):
    _, conn, _ = core_db
    a_round(conn)
    a_round(conn, "member")
    with pytest.raises(db.sqlite3.IntegrityError):
        a_round(conn)


def test_words_go_after_thirty_days_and_the_rest_after_sixty(core_db):
    _, conn, _ = core_db
    ages = {"young": 29, "middle": 31, "old": 61}
    made = {name: of_everything(conn, NOW - days * DAY, name) for name, days in ages.items()}
    store.forget_old(conn, NOW)
    kept = {row["round_id"]: row for row in conn.execute("SELECT * FROM find")}
    assert set(kept) == {made["young"], made["middle"]}
    assert None not in [kept[made["young"]][name] for name in ("text", "do", "also")]
    assert [kept[made["middle"]][name] for name in ("text", "do", "also")] == [None, None, None]
    words = dict(conn.execute("SELECT round_id, words FROM round_question").fetchall())
    assert words == {made["young"]: "pool opening hours", made["middle"]: None}
    assert [row[0] for row in conn.execute("SELECT number FROM module_seen")] == ["young"]
    for table in ("round_matter", "round_pick"):
        assert {row[0] for row in conn.execute(f"SELECT round_id FROM {table}")} == {made["young"], made["middle"]}
    assert {row[0] for row in conn.execute("SELECT id FROM round")} == {made["young"], made["middle"]}


def test_set_looks_and_wishes_that_are_over_go_too(core_db):
    _, conn, _ = core_db
    old, new = NOW - 31 * DAY, NOW - 29 * DAY
    for state, at in (("waiting", old), ("done", old), ("dropped", old), ("done", new)):
        conn.execute(
            "INSERT INTO round_again(person_id, about, set_by, at, because, questions, state, made_at) "
            "VALUES ('owner', 'item:1', 'klepa', ?, 'then it is known', '[]', ?, 1)", (at, state),
        )  # fmt: skip
    for ended in (None, old, new):
        conn.execute("INSERT INTO round_interest(person_id, words, chat_id, message_id, at, ended_at) "
                     "VALUES ('owner', 'the ferry', 1, 1, 1, ?)", (ended,))  # fmt: skip
        conn.execute("INSERT INTO taste(person_id, kind, value, at, undone_at) VALUES ('owner', 'sort', 'x', 1, ?)",
                     (ended,))  # fmt: skip
    store.forget_old(conn, NOW)
    assert [row[0] for row in conn.execute("SELECT state FROM round_again ORDER BY id")] == ["waiting", "done"]
    assert [row[0] for row in conn.execute("SELECT ended_at FROM round_interest ORDER BY id")] == [None, new]
    assert [row[0] for row in conn.execute("SELECT undone_at FROM taste ORDER BY id")] == [None, new]


def test_a_round_that_ended_keeps_no_picture(core_db):
    """Also one whose end a crash cut off before its picture went."""
    _, conn, _ = core_db
    for state in ("queued", "picking", "running", "done", "failed", "skipped"):
        a_round(conn, slot=state, state=state, picture="1 dentist on Tuesday")
    store.forget_old(conn, NOW)
    held = {row["state"] for row in conn.execute("SELECT * FROM round WHERE picture IS NOT NULL")}
    assert held == {"queued", "picking", "running"}


def test_a_restore_turns_the_mode_off_and_nothing_of_before_goes_out(core_db):
    _, conn, _ = core_db
    conn.execute("INSERT INTO round_pref(person_id, given_at, on_since, told_at) VALUES ('owner', 1, 2, 3)")
    conn.execute(
        "INSERT INTO round_pref(person_id, given_at, off_why, told_at) VALUES ('member', 1, 'word', 3)"
    )  # said no: not told a second time
    going = a_round(conn, slot="going", state="running", picture="1 dentist on Tuesday")
    ended = a_round(conn, slot="ended")
    a_find(conn, going, state="waiting")
    a_find(conn, ended)
    of_everything(conn, NOW - DAY, "before")
    conn.execute("INSERT INTO when_words VALUES ('fact', 'a', 'owner', 'opera, travel', 'words', 1, NULL, 1)")
    conn.execute(
        "INSERT INTO round_again(person_id, about, set_by, at, because, questions, state, made_at) "
        "VALUES ('owner', 'item:1', 'klepa', ?, 'then it is known', ?, 'waiting', ?)",
        (NOW, json.dumps(["weather in Oslo"]), NOW),
    )
    conn.execute("INSERT INTO when_run(person_id, given, state, queued_at) VALUES ('owner', '[]', 'running', 1)")
    store.after_restore(conn, NOW)
    prefs = {row["person_id"]: row for row in conn.execute("SELECT * FROM round_pref")}
    assert [prefs["owner"][name] for name in ("on_since", "off_why", "told_at")] == [None, "restore", None]
    assert [prefs["member"][name] for name in ("on_since", "off_why", "told_at")] == [None, "word", 3]
    assert prefs["owner"]["given_at"] == 1  # the owner's giving stands
    states = {row["slot"]: (row["state"], row["picture"]) for row in conn.execute("SELECT * FROM round")}
    assert states == {"going": ("failed", None), "ended": ("done", None), "before": ("done", None)}
    assert [row[0] for row in conn.execute("SELECT state FROM find ORDER BY id")] == [
        "dropped", "sent", "sent",
    ]  # fmt: skip
    # nothing of what may have been forgotten after the snapshot
    assert {tuple(row) for row in conn.execute("SELECT text, do, also FROM find")} == {(None, None, None)}
    assert {row[0] for row in conn.execute("SELECT why FROM find")} == {"restore"}  # no turn is told of them
    assert {row[0] for row in conn.execute("SELECT words FROM round_question")} == {None}
    assert tuple(conn.execute("SELECT state, because, questions FROM round_again").fetchone()) == ("dropped", "", "[]")
    assert conn.execute("SELECT COUNT(*) FROM when_words").fetchone()[0] == 0
    assert conn.execute("SELECT state FROM when_run").fetchone()[0] == "failed"
