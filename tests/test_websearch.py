"""Web search (#63): what a query may say, and Core's log of each one."""

from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from klepa_core.events import EventLog
from klepa_core.host.websearch import (
    DAY_LIMIT,
    LOG_DAYS,
    MONTH_DAYS,
    REASONS,
    RUN_LIMIT,
    WORDS_DAYS,
    WebSearches,
    problem,
    unhidden,
)
from test_tools import NOW

ZONE = ZoneInfo("Europe/Berlin")  # NOW is Fri 2027-01-15 09:00 there
DAY = 86400.0


@pytest.mark.parametrize(
    "query",
    [
        "weather tomorrow",
        "museum opening hours 26.12.2026",
        "events 2026-12-24",
        "tax rates 2026 2027",
        "iphone 17 price",
        "flight 123456",
        "x" * 200,
        "rtx 5090 2026 price",
        "python 3.12.7 2026",
        "events 2026-12-24 18:00",
        "concert 24.12.2026 19 h",
        "26 12 2026 concert",
        "2026-12 2027",
        "01.02.2026 events",
        "sizes 38, 40, 42, 44",
        "surname origin",
        "user manual 2026",
        "c++ 20 2026 2027",
        "train 09:00 24.12.2026",
        "events 05.01.2026 18:00",
        "bus 08:15 09:45 timetable",
    ],
)
def test_an_ordinary_query_may_leave(query):
    assert problem(query) is None


@pytest.mark.parametrize(
    ("query", "why"),
    [
        ("", "empty"),
        ("   ", "empty"),
        ("\u200b", "empty"),
        (None, "empty"),
        (7, "empty"),
        ("x" * 201, "long"),
        ("who is member2", "stand_in"),
        ("Member12 birthday", "stand_in"),
        ("Surname2 family", "stand_in"),
        ("page of @user3", "stand_in"),
        ("x_member2 permit", "stand_in"),
        ("call 064 12:34 2026", "digits"),
        ("06:41:23:45:67", "digits"),
        ("\uff4dember2", "stand_in"),
        ("member2 555-010-0199", "stand_in"),
        ("mail of a.b@example.org", "email"),
        ("parcel 1234567", "digits"),
        ("call (064) 123-45-67", "digits"),
        ("+1 555.010.0199", "digits"),
        ("555\u00a0010\u00a00199", "digits"),
        ("555\u200b0100199", "digits"),
        ("\uff15\uff15\uff15\uff10\uff11\uff10\uff10", "digits"),
        ("GB82 WEST 1234 5698 7654 32", "digits"),
        ("1990 2026 1234567", "digits"),
        ("+381 64 2026 1990", "digits"),
        ("+(381) 64 2026 1990", "digits"),
        ("call + 381 64 2026 1990", "digits"),
        ("064 2026 1990", "digits"),
        ("1234 2026 5678", "digits"),
        ("555,010,0199", "digits"),
        ("555:010:0199", "digits"),
        ("555_010_0199", "digits"),
        ("555+010+0199", "digits"),
        ("555\u2212010\u22120199", "digits"),
        ("555\u00b7010\u00b70199", "digits"),
        ("555'010'0199", "digits"),
        ("44.8125,20.4612", "digits"),
    ],
)
def test_what_may_not_leave(query, why):
    assert problem(query) == why
    assert REASONS[why].isascii()


@pytest.fixture
def scene(core_db):
    _, conn, _ = core_db
    clock = SimpleNamespace(now=NOW)
    searches = WebSearches(conn, EventLog(conn), zone=ZONE, clock=lambda: clock.now)
    return SimpleNamespace(conn=conn, searches=searches, clock=clock)


def rows(scene):
    return [dict(row) for row in scene.conn.execute("SELECT * FROM web_search_log ORDER BY id")]


def test_an_allowed_search_is_logged_with_its_words(scene):
    assert scene.searches.ask("member", "run-1", "call-1", "weather tomorrow") is None
    (row,) = rows(scene)
    assert (row["person_id"], row["day"], row["query"], row["refused"]) == (
        "member",
        "2027-01-15",
        "weather tomorrow",
        None,
    )
    (event,) = scene.conn.execute("SELECT data FROM event_log WHERE kind = 'web_search'").fetchall()
    assert event["data"] == '{"person": "member", "refused": null}'
    assert scene.searches.today("member") == 1
    assert scene.searches.today("owner") == 0


def test_a_refused_search_keeps_no_words(scene):
    assert scene.searches.ask("member", "run-1", "call-1", "parcel 1234567") == "digits"
    (row,) = rows(scene)
    assert (row["query"], row["refused"]) == (None, "digits")
    (event,) = scene.conn.execute("SELECT data FROM event_log WHERE kind = 'web_search'").fetchall()
    assert event["data"] == '{"person": "member", "refused": "digits"}'
    assert scene.searches.today("member") == 0


def test_the_same_call_asked_twice_counts_once(scene):
    for _ in range(2):
        assert scene.searches.ask("member", "run-1", "call-1", "weather") is None
    assert len(rows(scene)) == 1
    assert scene.searches.today("member") == 1


def test_the_same_call_with_other_words_is_refused(scene):
    ask = scene.searches.ask
    assert ask("member", "run-1", "call-1", "weather") is None
    assert ask("member", "run-1", "call-1", "parcel 1234567") == "changed"
    assert ask("member", "run-1", "call-1", "news") == "changed"
    assert ask("member", "run-1", "call-2", "parcel 1234567") == "digits"
    assert ask("member", "run-1", "call-2", "weather") == "digits"
    assert [(row["query"], row["refused"]) for row in rows(scene)] == [("weather", None), (None, "digits")]


def test_more_than_a_persons_day_is_refused(scene):
    ask = scene.searches.ask
    assert all(ask("member", f"run-{n // 3}", f"call-{n}", "weather") is None for n in range(DAY_LIMIT))
    assert ask("member", "run-x", "call-x", "weather") == "day_limit"
    assert ask("owner", "run-y", "call-y", "weather") is None
    scene.clock.now = NOW + 15 * 3600 - 1  # a second before midnight there
    assert ask("member", "run-z", "call-z", "weather") == "day_limit"
    scene.clock.now += 1
    assert ask("member", "run-z", "call-z2", "weather") is None


def test_the_sixth_of_a_run_is_refused(scene):
    ask = scene.searches.ask
    assert ask("member", "run-1", "bad", "parcel 1234567") == "digits"  # a refused one takes no place
    assert all(ask("member", "run-1", f"call-{n}", "weather") is None for n in range(RUN_LIMIT))
    assert ask("member", "run-1", "call-x", "weather") == "run_limit"
    assert ask("member", "run-2", "call-x", "weather") is None


def month_of(scene, number):
    return WebSearches(scene.conn, EventLog(scene.conn), zone=ZONE, month=number, clock=scene.searches.clock)


def test_the_month_is_one_for_the_household(scene):
    searches = month_of(scene, 3)
    assert searches.ask("member", "run-1", "bad", "parcel 1234567") == "digits"  # a refused one takes no place
    for day, person in enumerate(("member", "owner", "member")):
        scene.clock.now = NOW + day * DAY
        assert searches.ask(person, f"run-{day}", "call", "weather") is None
    assert searches.in_month() == 3
    assert searches.ask("owner", "run-x", "call-x", "weather") == "month_limit"
    assert searches.ask("member", "run-y", "call-y", "weather") == "month_limit"
    assert searches.in_month() == 3


def test_what_was_used_comes_back_day_by_day(scene):
    searches = month_of(scene, 2)
    assert searches.ask("member", "run-0", "call", "weather") is None
    scene.clock.now = NOW + DAY
    assert searches.ask("member", "run-1", "call", "weather") is None
    scene.clock.now = NOW + MONTH_DAYS * DAY - 1
    searches.forget_old()  # what still counts is not dropped
    assert searches.ask("member", "run-2", "call", "weather") == "month_limit"
    assert "from 2027-02-15 09:00." in searches.reason("month_limit")  # 31 days after the first one
    scene.clock.now += 1
    assert searches.ask("member", "run-3", "call", "weather") is None
    assert searches.ask("member", "run-4", "call", "weather") == "month_limit"
    assert "from 2027-02-16 09:00." in searches.reason("month_limit")


def test_the_minute_it_names_is_never_too_early(scene):
    searches = month_of(scene, 1)
    scene.clock.now = NOW + 30
    assert searches.ask("member", "run-0", "call", "weather") is None
    assert "from 2027-02-15 09:01." in searches.reason("month_limit")


def test_a_smaller_month_names_the_day_it_has_room_again(scene):
    """The owner lowered the number: more were made than it allows now."""
    for day in range(4):
        scene.clock.now = NOW + day * DAY
        assert scene.searches.ask("member", f"run-{day}", "call", "weather") is None
    fewer = month_of(scene, 2)
    assert fewer.ask("member", "run-x", "call", "weather") == "month_limit"
    assert "from 2027-02-17 09:00." in fewer.reason("month_limit")  # the third of four has to go too


def test_the_words_go_before_the_count(scene):
    scene.searches.ask("member", "run-1", "call-1", "older")
    scene.searches.ask("member", "run-1", "call-2", "old")
    scene.clock.now = NOW + WORDS_DAYS * DAY + 1
    assert scene.searches.forget_old() == 0
    assert [row["query"] for row in rows(scene)] == [None, None]
    assert scene.searches.in_month() == 2


def test_the_log_is_forgotten_after_its_days(scene):
    scene.searches.ask("member", "run-1", "call-1", "old")
    scene.clock.now = NOW + 5 * DAY
    scene.searches.ask("member", "run-2", "call-2", "newer")
    scene.clock.now = NOW + LOG_DAYS * DAY + 1
    assert scene.searches.forget_old() == 1
    assert [row["query"] for row in rows(scene)] == ["newer"]


def test_a_search_is_known_as_long_as_the_session_it_was_made_in(scene):
    """#802: that there was one, never its words."""
    scene.searches.ask("member", "run-1", "call-1", "older")
    scene.searches.ask("member", "run-1", "call-2", "old")
    scene.searches.ask("member", "run-1", "bad", "parcel 1234567")
    scene.clock.now = NOW + LOG_DAYS * DAY + 1
    assert scene.searches.forget_old() == 2
    assert [(row["tool_call_id"], row["query"], row["refused"]) for row in rows(scene)] == [("call-2", None, None)]
    since = "INSERT INTO host_setting(key, value) VALUES ('session_forgotten:member', ?)"
    scene.searches.conn.execute(since, (str(scene.clock.now),))
    assert scene.searches.forget_old() == 1


def test_every_reason_is_a_line_for_the_model():
    assert set(REASONS) == {
        "empty", "long", "stand_in", "email", "digits", "changed", "day_limit", "month_limit", "run_limit", "off",
    }  # fmt: skip
    assert all(reason.isascii() and reason.endswith(".") and len(reason) <= 200 for reason in REASONS.values())


@pytest.mark.parametrize("hidden", ["\u034f", "\ufe0f", "\U000e0101", "\u115f", "\u1160", "\u3164", "\uffa0", "\u180b"])
def test_what_no_eye_sees_hides_no_number(hidden):
    assert problem(f"call 5551{hidden}23{hidden}4567") == "digits"
    assert unhidden(f"Quax{hidden}ley") == "Quaxley"


# ---- a look of the rounds (#638) ----
def looks(conn, *people):
    for person in people:
        conn.execute("INSERT INTO round_pref(person_id, on_since) VALUES (?, 1)", (person,))


def a_look(conn, run_id, person="member"):
    conn.execute(
        "INSERT INTO round(person_id, slot, state, run_id, queued_at) VALUES (?, ?, 'running', ?, 1)",
        (person, run_id, run_id),
    )


def ask_as_a_look(log, conn, run_id, count, person="member"):
    a_look(conn, run_id, person)
    return [log.ask(person, run_id, f"c{n}", "tide tables", a_round=True) for n in range(count)]


def with_month(conn, clock, month):
    return WebSearches(conn, EventLog(conn), zone=ZONE, month=month, clock=clock)


def test_one_look_searches_ten_times_at_most(core_db):
    _, conn, _ = core_db
    looks(conn, "member")
    log = with_month(conn, lambda: NOW, 1000)
    assert ask_as_a_look(log, conn, "job-1", 11) == [None] * 10 + ["run_limit"]


def test_looks_leave_the_last_fifth_of_the_month_to_the_people(core_db):
    _, conn, _ = core_db
    looks(conn, "member")
    now = [NOW]
    log = with_month(conn, lambda: now[0], 10)
    assert [log.ask("member", f"run-{n}", "c", "tide tables") for n in range(8)] == [None] * 8
    now[0] += DAY
    assert ask_as_a_look(log, conn, "job-1", 1) == ["month_limit"]
    assert [log.ask("member", "run-x", f"c{n}", "tide tables") for n in range(3)] == [None, None, "month_limit"]


def test_the_looks_of_a_day_share_three_days_parts_evenly(core_db):
    _, conn, _ = core_db
    looks(conn, "member", "owner")
    now = [NOW]
    log = with_month(conn, lambda: now[0], 100)  # 80 a month for looks: 7.7 in three days' parts, for two people
    assert ask_as_a_look(log, conn, "job-1", 5) == [None] * 4 + ["day_limit"]
    assert ask_as_a_look(log, conn, "job-2", 1, "owner") == [None]
    now[0] += DAY
    assert ask_as_a_look(log, conn, "job-3", 1) == [None]


def test_what_looks_search_is_not_taken_from_the_persons_own_day(core_db):
    _, conn, _ = core_db
    looks(conn, "member")
    log = with_month(conn, lambda: NOW, 1000)
    ask_as_a_look(log, conn, "job-1", 5)
    assert log.today("member") == 0
    assert log.ask("member", "run-1", "c", "tide tables") is None
    assert log.today("member") == 1
