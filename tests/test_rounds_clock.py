"""#638: when a round is due, and what stands against it."""

from datetime import time as time_of_day

import pytest

from klepa_core.events import EventLog
from klepa_core.rounds.clock import MOST_A_DAY, Clock, Limit, five_hours
from rounds_home import CHATS, ZONE, Home, at


class Ticking(Home):
    def __init__(self, core_db, tmp_path):
        super().__init__(core_db, tmp_path)
        self.percent = 12.0
        self.asked = 0
        self.start()

    def start(self):
        """Core begins (again)."""
        self.ticks = Clock(self.conn, CHATS, ZONE, (time_of_day(22), time_of_day(7)), self.used,
                           EventLog(self.conn), clock=self.clock)  # fmt: skip

    async def used(self):
        self.asked += 1
        return self.percent

    def on(self, person="owner", since="2026-12-01 09:00", **pref):
        self.conn.execute("INSERT INTO round_pref(person_id, on_since) VALUES (?, ?)", (person, at(since)))
        for column, value in pref.items():
            self.conn.execute(f"UPDATE round_pref SET {column} = ? WHERE person_id = ?", (value, person))

    async def tick(self, moment):
        self.now[0] = at(moment)
        return await self.ticks.tick()

    def rounds(self, person="owner"):
        """The rows since the times under test began."""
        sql = "SELECT slot, state, why FROM round WHERE person_id = ? ORDER BY id"
        return [tuple(row) for row in self.conn.execute(sql, (person,))]

    def ended(self):
        self.conn.execute("UPDATE round SET state = 'done' WHERE state = 'queued'")

    def find(self, state, moment, person="owner"):
        sql = "INSERT INTO round(person_id, slot, state, queued_at) VALUES (?, ?, 'done', 1)"
        made = self.conn.execute(sql, (person, f"find {state} {moment}")).lastrowid
        self.conn.execute(
            "INSERT INTO find(round_id, person_id, about, sort, state, made_at, sent_at) "
            "VALUES (?, ?, 'item:1', 'deadline', ?, ?, ?)",
            (made, person, state, at(moment), at(moment) if state == "sent" else None),
        )

    def again(self, moment, person="owner"):
        self.conn.execute(
            "INSERT INTO round_again(person_id, about, set_by, at, because, questions, state, made_at) "
            "VALUES (?, 'item:1', 'klepa', ?, 'x', '[]', 'waiting', 1)", (person, at(moment)),
        )  # fmt: skip


DAY = "2026-12-28"
DUE = f"{DAY} 11:00"
QUEUED = [(DUE, "queued", None)]


@pytest.fixture
def home(core_db, tmp_path):
    return Ticking(core_db, tmp_path)


# ---- the times -------------------------------------------------------------------------------------------------------
async def test_nobody_has_it_until_it_is_on(home):
    assert await home.tick(DUE) == 0
    home.conn.execute("INSERT INTO round_pref(person_id) VALUES ('owner')")
    assert await home.tick(DUE) == 0
    assert (home.rounds(), home.asked) == ([], 0)


async def test_twice_a_day_and_once_for_each_time(home):
    home.on(since=f"{DAY} 08:00")
    assert await home.tick(f"{DAY} 10:59") == 0
    assert await home.tick(DUE) == 1
    home.ended()
    assert await home.tick(f"{DAY} 11:01") == 0
    home.start()  # a restart gives none twice
    assert await home.tick(f"{DAY} 11:02") == 0
    assert await home.tick(f"{DAY} 18:00") == 1
    assert home.rounds() == [(DUE, "done", None), (f"{DAY} 18:00", "queued", None)]


async def test_a_restart_before_it_ran_leaves_the_one_round(home):
    home.on(since=f"{DAY} 08:00")
    await home.tick(DUE)
    home.start()
    assert await home.tick(f"{DAY} 11:01") == 0
    assert home.rounds() == QUEUED


async def test_each_persons_own_times_and_days(home):
    home.on(since=f"{DAY} 08:00", times='["09:30"]')
    home.on("member", since=f"{DAY} 08:00", days="[2]", times='["09:30"]')  # a Tuesday; today is a Monday
    assert await home.tick(f"{DAY} 09:30") == 1
    assert await home.tick("2026-12-29 09:30") == 1
    assert [slot for slot, *_ in home.rounds("member")] == ["2026-12-29 09:30"]


async def test_two_people_at_one_time_each_have_theirs(home):
    home.on(since=f"{DAY} 08:00")
    home.on("member", since=f"{DAY} 08:00")
    assert await home.tick(DUE) == 2
    assert home.rounds() == home.rounds("member") == QUEUED


async def test_no_time_from_before_it_was_turned_on(home):
    home.on(since=f"{DAY} 11:30")
    assert await home.tick(f"{DAY} 11:31") == 0
    assert home.rounds() == []


async def test_somebody_who_left_the_config_has_none(home):
    home.on()
    home.ticks.chats = {}
    assert await home.tick(DUE) == 0


async def test_the_hour_that_summer_time_leaves_out_and_the_one_it_gives_twice(home):
    home.on(since="2027-03-01 08:00", times='["02:30"]')
    home.ticks.quiet = (time_of_day(22), time_of_day(1))
    assert await home.tick("2027-03-28 03:29") == 0
    assert await home.tick("2027-03-28 03:30") == 1  # there is no 02:30 that night
    home.ended()
    assert await home.tick("2027-10-31 02:30") == 1
    home.ended()
    home.now[0] += 3600  # 02:30 once more
    assert await home.ticks.tick() == 0


async def test_a_mac_that_slept_makes_up_for_three_hours_once(home):
    home.on(since=f"{DAY} 08:00")
    assert await home.tick(f"{DAY} 13:59") == 1
    home.ended()
    assert await home.tick("2026-12-30 14:30") == 0  # two days on
    assert home.rounds()[1:] == [
        (f"{day} {hour}", "skipped", "late")
        for day, hour in (("2026-12-29", "11:00"), ("2026-12-29", "18:00"), ("2026-12-30", "11:00"))
    ]


async def test_a_look_that_was_set(home):
    home.on(since=f"{DAY} 08:00", times="[]")
    home.again(f"{DAY} 09:15")
    home.again(f"{DAY} 12:00")
    assert await home.tick(f"{DAY} 09:14") == 0
    assert await home.tick(f"{DAY} 09:15") == 1
    home.ended()
    assert await home.tick(f"{DAY} 16:00") == 0  # the second one's three hours are over
    assert home.rounds() == [("again:1", "done", None), ("again:2", "skipped", "late")]
    assert [row[0] for row in home.conn.execute("SELECT state FROM round_again ORDER BY id")] == ["done", "waiting"]


async def test_a_set_look_that_missed_its_time_goes_along_with_the_next_round_for_a_day(home):
    home.on(since=f"{DAY} 08:00", times='["18:00"]')
    home.on("member", since=f"{DAY} 08:00", times="[]")
    home.again(f"{DAY} 14:00")
    home.again(f"{DAY} 14:00", "member")
    home.percent = 80.0
    assert await home.tick(f"{DAY} 14:00") == 0
    assert await home.tick(f"{DAY} 17:05") == 0
    assert home.rounds() == [("again:1", "skipped", "limit")]
    home.percent = 10.0
    assert await home.tick(f"{DAY} 18:00") == 1
    await home.tick("2026-12-29 14:01")
    looks = home.conn.execute("SELECT a.state, r.slot FROM round_again a LEFT JOIN round r ON r.id = a.round_id")
    assert [tuple(row) for row in looks] == [("done", f"{DAY} 18:00"), ("dropped", None)]


async def test_a_set_look_goes_along_with_a_round_of_their_own_time(home):
    home.on(since=f"{DAY} 08:00")
    home.again(f"{DAY} 10:59")
    home.again(f"{DAY} 11:00")
    home.again(f"{DAY} 11:01")
    home.again(f"{DAY} 11:00", "member")
    assert await home.tick(DUE) == 1
    home.ended()
    looks = home.conn.execute("SELECT state, round_id IS NOT NULL FROM round_again ORDER BY id").fetchall()
    assert [tuple(row) for row in looks] == [("done", 1), ("done", 1), ("waiting", 0), ("waiting", 0)]
    assert await home.tick(f"{DAY} 11:00") == 0


async def test_new_times_give_no_more_rounds_a_day_than_there_are_times(home):
    home.on(since=f"{DAY} 08:00")
    assert await home.tick(DUE) == 1
    home.ended()
    home.conn.execute("""UPDATE round_pref SET times = '["11:30","18:00"]'""")
    assert await home.tick(f"{DAY} 11:30") == 1
    home.ended()
    assert await home.tick(f"{DAY} 18:00") == 0
    assert home.rounds()[-1] == (f"{DAY} 18:00", "skipped", "enough")
    assert await home.tick("2026-12-29 11:30") == 1


async def test_three_times_are_three_looks_and_still_two_messages_a_day(home):
    home.on(since=f"{DAY} 08:00", times='["11:00","15:00","18:00"]')
    for hour in ("11:00", "15:00", "18:00"):
        assert await home.tick(f"{DAY} {hour}") == 1
        home.ended()
    assert MOST_A_DAY == 2


@pytest.mark.parametrize(("why", "given"), [("not started", 1), ("no ending", 0)])
async def test_a_look_that_never_began_takes_no_look_of_the_day(home, why, given):
    home.on(since=f"{DAY} 08:00")
    for hour in ("11:00", "11:30"):
        home.conn.execute("UPDATE round_pref SET times = ?", (f'["{hour}","18:00"]',))
        assert await home.tick(f"{DAY} {hour}") == 1
        home.conn.execute("UPDATE round SET state = 'failed', why = ? WHERE state = 'queued'", (why,))
    assert await home.tick(f"{DAY} 18:00") == given


@pytest.mark.parametrize("broken", [{"times": '["noon"]'}, {"times": "[1]"}, {"times": "x"}, {"days": '["Mo"]'}])
async def test_times_that_cannot_be_read_stop_nobody_elses_round(home, broken):
    home.on(since=f"{DAY} 08:00", **broken)
    home.on("member", since=f"{DAY} 08:00")
    assert await home.tick(DUE) == 1
    await home.tick(DUE)
    assert home.rounds() == []
    assert home.conn.execute("SELECT COUNT(*) FROM event_log WHERE kind = 'round_times_unread'").fetchone()[0] == 1


# ---- what stands against it ------------------------------------------------------------------------------------------
def _quiet(home):
    home.ticks.quiet = (time_of_day(10), time_of_day(15))


def _running(home):
    home.conn.execute("INSERT INTO round(person_id, slot, state, queued_at) VALUES ('owner', 'x', 'running', 1)")


def _waiting(home):
    home.find("waiting", "2026-12-27 18:10")


def _enough(home):
    home.find("sent", f"{DAY} 08:00")
    home.find("sent", f"{DAY} 09:00")


def _unknown(home):
    home.percent = None


def _limit(home):
    home.percent = 60.5


@pytest.mark.parametrize("hinder", [_quiet, _running, _waiting, _enough, _unknown, _limit])
async def test_it_waits_three_hours_and_then_says_why_there_was_none(home, hinder):
    home.on(since=f"{DAY} 08:00")
    hinder(home)
    others = len(home.rounds())
    assert await home.tick(DUE) == 0
    assert await home.tick(f"{DAY} 13:59") == 0
    assert len(home.rounds()) == others
    assert await home.tick(f"{DAY} 14:00") == 0
    assert home.rounds()[others:] == [(DUE, "skipped", hinder.__name__.strip("_"))]


async def test_it_goes_on_as_soon_as_nothing_is_in_the_way(home):
    home.on(since=f"{DAY} 08:00")
    home.percent = 80.0
    assert await home.tick(DUE) == 0
    home.percent = 60.0
    assert await home.tick(f"{DAY} 12:10") == 1
    assert home.rounds() == QUEUED


async def test_what_was_sent_yesterday_or_to_the_other_does_not_count(home):
    home.on(since=f"{DAY} 08:00")
    home.find("sent", "2026-12-27 18:00")
    home.find("sent", f"{DAY} 08:00")
    home.find("sent", f"{DAY} 08:00", "member")
    home.find("waiting", f"{DAY} 08:00", "member")
    assert await home.tick(DUE) == 1


async def test_a_talk_goes_first(home):
    home.on(since=f"{DAY} 08:00")
    home.on("member", since=f"{DAY} 08:00")
    home.says("Good morning", when=f"{DAY} 10:58")
    assert await home.tick(DUE) == 1
    assert home.rounds() == []  # the other one's round went ahead
    assert home.asked == 1
    home.conn.execute("UPDATE host_message SET answered_at = ?", (at(DUE),))
    assert await home.tick(f"{DAY} 11:02") == 0
    assert await home.tick(f"{DAY} 11:04") == 1


async def test_a_message_without_an_answer_holds_it_up_for_an_hour(home):
    home.on(since=f"{DAY} 08:00")
    home.says("What is on today?", when=f"{DAY} 10:30")
    assert await home.tick(DUE) == 0
    assert await home.tick(f"{DAY} 11:31") == 1


async def test_a_turn_that_runs_goes_first(home):
    home.on(since=f"{DAY} 08:00")
    home.conn.execute(
        "INSERT INTO host_run(boot_id, run_id, sender_id, expires_at) VALUES ('b', 'r', ?, ?)",
        (CHATS["owner"], at(f"{DAY} 11:10")),
    )
    assert await home.tick(DUE) == 0
    home.conn.execute("UPDATE host_run SET ended_at = 2")
    assert await home.tick(DUE) == 1


# ---- the plan's limit ------------------------------------------------------------------------------------------------
def answer(*windows):
    return {"providers": [{"provider": "x", "plan": "a secret", "windows": list(windows)}]}


@pytest.mark.parametrize(
    ("said", "known"),
    [
        ({}, None),
        ({"providers": None}, None),
        ({"providers": ["?", {"windows": None}, {"windows": ["?"]}]}, None),
        (answer({"label": "Week", "usedPercent": 90}), None),
        (answer({"label": "5h"}), None),
        (answer({"label": "5h", "usedPercent": True}), None),
        (answer({"label": "5h", "usedPercent": 41.5}, {"label": "Week", "usedPercent": 90}), 41.5),
        ({"providers": [*answer({"label": "5h", "usedPercent": 0})["providers"], {"error": "x"}]}, 0.0),
    ],
)
def test_the_five_hours_of_the_gateways_answer(said, known):
    assert five_hours(said) == known


async def test_the_limit_is_asked_for_once_in_five_minutes(home):
    said, asked = [answer({"label": "5h", "usedPercent": 10}), OSError("no"), answer()], []

    async def ask():
        asked.append(1)
        one = said[len(asked) - 1]
        if isinstance(one, Exception):
            raise one
        return one

    limit = Limit(ask, clock=home.clock)
    assert [await limit.used(), await limit.used(), len(asked)] == [10, 10, 1]
    home.now[0] += 300
    assert [await limit.used(), await limit.used(), len(asked)] == [None, None, 2]
    home.now[0] += 300
    assert await limit.used() is None


async def test_a_round_that_waits_stands_not_in_its_own_way(home):
    """#1260: before a look is tried again the clock is asked anew."""
    home.on()
    assert await home.tick(DUE) == 1
    number = home.conn.execute("SELECT id FROM round WHERE state = 'queued'").fetchone()[0]
    assert await home.ticks.against("owner") == "running"
    assert await home.ticks.against("owner", number) is None
    home.percent = 80.0
    home.now[0] += 600
    assert await home.ticks.against("owner", number) == "limit"
