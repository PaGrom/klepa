"""#638: an old thing is needed or nice to have, and Core alone holds how many nice ones a week brings."""

import pytest

from klepa_core.rounds.sorts import NEEDED, NICE, NICE_A_WEEK, SORTS, holds, unsorted
from rounds_home import Home, at

DAY = 86400


@pytest.fixture
def home(core_db, tmp_path):
    return Home(core_db, tmp_path)


def find(home, sort, days_ago, state="sent", person="owner"):
    made = home.now[0] - days_ago * DAY
    number = home.conn.execute(
        "INSERT INTO round(person_id, slot, state, queued_at) VALUES (?, ?, 'done', ?)",
        (person, f"{sort}{days_ago}{state}{home.number}", made),
    ).lastrowid
    home.number += 1
    home.conn.execute(
        "INSERT INTO find(round_id, person_id, about, sort, text, state, made_at, sent_at) "
        "VALUES (?, ?, 'item:1', ?, 'x', ?, ?, ?)",
        (number, person, sort, state, made, made if state == "sent" else None),
    )


def test_what_rests_on_an_old_thing_is_one_of_two_sorts():
    for sort in SORTS:
        assert (unsorted(["item:1", "fact:k"], ["fact:k"], sort) is None) is (sort in (NEEDED, NICE))
    assert "needed" in unsorted(["fact:k"], ["fact:k"], "other")
    assert unsorted(["item:1"], ["fact:k"], "weather") is None


def test_and_nothing_else_is():
    """Else a new thing could go under the week's two, or a nice one pass as something that has changed."""
    assert unsorted(["item:1"], ["fact:k"], NICE) is not None
    assert unsorted(["item:1"], [], NEEDED) is not None
    assert unsorted(["item:1"], [], "whatever") is not None


def test_two_nice_ones_a_week_and_no_more(home):
    assert not holds(home.conn, "owner", NICE, home.now[0])
    for days in range(NICE_A_WEEK):
        find(home, NICE, days + 1)
    assert holds(home.conn, "owner", NICE, home.now[0])
    home.now[0] += 6 * DAY  # the older of the two is a week old
    assert not holds(home.conn, "owner", NICE, home.now[0])


def test_a_needed_one_is_never_held(home):
    for days in range(5):
        find(home, NICE, days)
        find(home, NEEDED, days)
    for sort in SORTS:
        assert holds(home.conn, "owner", sort, home.now[0]) is (sort == NICE)


def test_one_that_waits_to_be_sent_counts_and_one_that_was_dropped_does_not(home):
    find(home, NICE, 1, "waiting")
    find(home, NICE, 1, "dropped")
    assert not holds(home.conn, "owner", NICE, home.now[0])
    find(home, NICE, 2, "waiting")
    assert holds(home.conn, "owner", NICE, home.now[0])


def test_each_person_has_two_of_their_own(home):
    for days in (1, 2):
        find(home, NICE, days, person="member")
    assert not holds(home.conn, "owner", NICE, home.now[0])
    assert at("2026-12-28 11:00") == home.now[0]
