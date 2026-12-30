"""#638: the words beside a remark on when it would matter: who gets them, when, and that they go with the remark."""

import asyncio
import json
import re

import pytest

from helpers import OWNER
from klepa_core.events import EventLog
from klepa_core.knowledge import Refused
from klepa_core.rounds.when import MOST_A_RUN, RUNS_A_NIGHT, When
from rounds_home import CHATS, ZONE, Home, at
from test_reader import box  # noqa: F401
from test_tools import issue, signed

NIGHT = "2026-12-29 04:35"


class Night(Home):
    def __init__(self, core_db, tmp_path):
        super().__init__(core_db, tmp_path)
        self.used = 10.0
        self.when = When(self.own, self.days, ZONE, self.limit, EventLog(self.conn), clock=self.clock)
        self.on("owner")

    async def limit(self):
        return self.used

    def on(self, person):
        self.conn.execute("INSERT INTO round_pref(person_id, on_since) VALUES (?, 1)", (person,))

    def tick(self, when=NIGHT):
        self.now[0] = at(when)
        return asyncio.run(self.when.tick())

    def begin(self):
        """The reader takes the next run."""
        found = self.when.next(CHATS)
        if found is not None:
            self.when.started(found[0], 1000 + found[0])
        return found

    def answer(self, run, words="trip, flight"):
        """A model that writes these words beside every remark it is shown."""
        numbers = re.findall(r"^(\d+)\. ", self.when.prompt(run), re.MULTILINE)
        return self.when.note(run, "\n".join(f"{n}: {words}" for n in numbers))

    def item_no(self, run, ref):
        given = json.loads(self.conn.execute("SELECT given FROM when_run WHERE id = ?", (run,)).fetchone()[0])
        return next(n for n, one in enumerate(given, 1) if one[1] == ref)

    def rows(self, person="owner"):
        sql = "SELECT ref, words, state, tries FROM when_words WHERE person_id = ? ORDER BY ref"
        return [tuple(row) for row in self.conn.execute(sql, (person,))]

    def runs(self):
        return [row[0] for row in self.conn.execute("SELECT state FROM when_run ORDER BY id")]


@pytest.fixture
def night(core_db, tmp_path):
    return Night(core_db, tmp_path)


def test_a_remark_gets_its_words_once(night):
    key = night.fact("My passport runs out in March", days_ago=20)
    assert night.tick() == 1
    run, person = night.begin()
    assert person == "owner"
    assert night.when.prompt(run) == "1. My passport runs out in March"
    assert night.answer(run) == {"status": "all noted"}
    night.when.over(run, "ok")
    assert night.rows() == [(key, "trip, flight", "words", 0)]
    assert night.when.words("owner") == {f"fact:{key}": "trip, flight"}
    assert night.tick("2026-12-30 04:35") == 0  # nothing is new


@pytest.mark.parametrize(
    ("said", "kept"),
    [
        ("HEALTH: Emil, school", "health: Emil, school"),
        ("PLACE: home, address", "place: home, address"),
        ("health - Emil, school", "health: Emil, school"),
        ("Paper: car, road", "paper: car, road"),
        ("PAPER:", "paper:"),  # what it is counts without a word, too
        ("healthy food, cooking", "healthy, food, cooking"),
        ("paper, scissors", "paper, scissors"),
        ("HEALTH: -", None),
    ],
)
def test_what_is_about_health_or_runs_out_is_named_so(night, said, kept):
    """#1229: for these a place among the candidates is kept."""
    night.fact("Emil swells up from peanuts", days_ago=20)
    night.tick()
    run, _ = night.begin()
    night.answer(run, said)
    assert [row[1] for row in night.rows()] == [kept]


def test_many_remarks_go_in_runs_the_newest_first(night):
    for n in range(MOST_A_RUN * 2 + 10):
        night.fact(f"Remark of number {n} about the kettle", days_ago=200 - n)
    seen = []
    for minute in range(3):
        assert night.tick(f"2026-12-29 04:{35 + minute}") == 1
        run, _ = night.begin()
        seen.append(night.when.prompt(run).splitlines())
        night.answer(run)
        night.when.over(run, "ok")
    assert [len(lines) for lines in seen] == [MOST_A_RUN, MOST_A_RUN, 10]
    assert seen[0][0] == "1. Remark of number 129 about the kettle"
    assert night.tick("2026-12-29 04:40") == 0


def test_a_night_has_so_many_runs_and_one_at_a_time(night, monkeypatch):
    monkeypatch.setattr("klepa_core.rounds.when.MOST_A_RUN", 1)
    for n in range(RUNS_A_NIGHT + 2):
        night.fact(f"Remark of number {n} about the kettle", days_ago=20)
    assert night.tick() == 1
    assert night.tick() == 0  # one waits
    for _ in range(RUNS_A_NIGHT):
        run, _ = night.begin()
        night.answer(run)
        night.when.over(run, "ok")
        night.tick()
    assert len(night.runs()) == RUNS_A_NIGHT
    assert night.tick("2026-12-30 04:35") == 1  # the rest tomorrow


@pytest.mark.parametrize("when", ["2026-12-29 04:10", "2026-12-29 07:00", "2026-12-29 11:00"])
def test_only_at_night(night, when):
    night.fact("My passport runs out in March", days_ago=20)
    assert night.tick(when) == 0


@pytest.mark.parametrize("used", [None, 60.5])
def test_not_while_the_plans_limit_is_high_or_not_known(night, used):
    night.fact("My passport runs out in March", days_ago=20)
    night.used = used
    assert night.tick() == 0


def test_only_for_somebody_with_the_mode(night):
    night.conn.execute("UPDATE round_pref SET on_since = NULL")
    night.fact("My passport runs out in March", days_ago=20)
    assert night.tick() == 0
    assert night.runs() == []


def test_a_run_holds_one_persons_remarks_and_its_words_are_theirs_alone(night):
    night.on("member")
    mine = night.note("I am tired of the green tiles.", "2026-12-01")
    night.note("The gift for Tom is a kettle.", "2026-12-01", "member")
    shown = {}
    for _ in range(2):
        night.tick()
        run, person = night.begin()
        shown[person] = night.when.prompt(run)
        night.answer(run, words=person)
        night.when.over(run, "ok")
    assert shown == {"owner": "1. I am tired of the green tiles.", "member": "1. The gift for Tom is a kettle."}
    assert night.when.words("owner") == {mine: "owner"}


def test_what_the_answer_may_hold(night):
    for n in range(5):
        night.fact(f"Remark of number {n} about the kettle", days_ago=20 + n)
    night.tick()
    run, _ = night.begin()
    many = ", ".join(["word"] * 14)
    said = night.when.note(run, f"1: {many}\n2: -\n3: call 0151 2345678, a@b.example <x>\n9: trip\nnonsense")
    assert said == {"status": "noted", "still missing": [4, 5]}
    assert night.when.note(run, "4: " + "x" * 80 + "\n5: 12") == {"status": "all noted"}
    night.when.over(run, "ok")
    states = {night.item_no(run, ref): (words, state) for ref, words, state, _ in night.rows()}
    assert states == {
        1: (", ".join(["word"] * 10), "words"), 2: (None, "hardly"), 3: ("call, a, b, example, x", "words"),
        4: (None, "hardly"), 5: (None, "hardly"),
    }  # fmt: skip
    assert all(len(words or "") <= 60 for _, words, _, _ in night.rows())


def test_what_is_missing_twice_hardly_matters(night):
    night.fact("My passport runs out in March", days_ago=20)
    night.fact("The kettle leaks", days_ago=30)
    for tries in (1, 2):
        night.tick(f"2026-12-29 04:{35 + tries}")
        run, _ = night.begin()
        night.when.note(run, "1: trip")  # the newest each time; the older one is left out
        night.fact("The lamp flickers", days_ago=9)
        night.when.over(run, "ok")
    assert sorted((state, tries) for _, _, state, tries in night.rows()) == [("hardly", 2), ("words", 0), ("words", 0)]


def test_a_night_without_a_word_is_the_runs_fault_and_no_remarks(night):
    """The model that says "done" and calls nothing has judged nothing: else its two nights would be for good."""
    night.fact("My passport runs out in March", days_ago=20)
    for day in ("29", "30", "31"):
        assert night.tick(f"2026-12-{day} 04:35") == 1
        run, _ = night.begin()
        night.when.over(run, "ok")
        assert night.rows() == []
        assert night.tick(f"2026-12-{day} 04:36") == 0  # not again tonight
    assert night.runs() == ["failed"] * 3


def test_an_empty_line_takes_no_words_of_the_next(night):
    for n in range(3):
        night.fact(f"Remark of number {n} about the kettle", days_ago=20 + n)
    night.tick()
    run, _ = night.begin()
    night.when.note(run, "1:\n2: trip, flight\n\n3:   \n")
    assert {night.item_no(run, ref): words for ref, words, *_ in night.rows()} == {1: None, 2: "trip, flight", 3: None}


def test_the_remarks_are_not_gathered_every_minute(night, monkeypatch):
    night.fact("My passport runs out in March", days_ago=20)
    night.tick()
    run, _ = night.begin()
    night.answer(run)
    night.when.over(run, "ok")
    asked, found = [], night.when._found
    monkeypatch.setattr(night.when, "_found", lambda person: asked.append(person) or found(person))
    for minute in range(120):  # two hours of the night
        night.now[0] = at("2026-12-29 04:36") + minute * 60
        asyncio.run(night.when.tick())
    assert len(asked) <= 6


def test_a_run_of_somebody_without_a_reader_stands_in_nobodys_way(night):
    night.fact("My passport runs out in March", days_ago=20)
    night.tick("2026-12-29 04:35")
    assert night.when.next(["member"]) is None
    assert night.runs() == ["queued"]
    night.now[0] += 3601
    assert night.when.next(["member"]) is None
    assert night.runs() == ["failed"]


def test_a_busy_provider_costs_no_try_and_waits(night):
    night.fact("My passport runs out in March", days_ago=20)
    night.tick()
    run, _ = night.begin()
    night.when.over(run, "busy")
    assert night.runs() == ["queued"]
    assert night.when.next(CHATS) is None  # it backs off
    night.now[0] += 61
    assert night.begin() == (run, "owner")


def test_a_run_that_fails_three_times_is_given_up_till_the_next_night(night):
    night.fact("My passport runs out in March", days_ago=20)
    night.tick()
    for _ in range(3):
        run, _ = night.begin()
        night.when.over(run, "failed")
    assert night.runs() == ["failed"]
    assert night.rows() == []
    assert night.tick() == 0  # not again and again in one night
    assert night.tick("2026-12-30 04:35") == 1


def test_one_that_answered_and_then_failed_has_answered(night):
    night.fact("My passport runs out in March", days_ago=20)
    night.tick()
    run, _ = night.begin()
    night.answer(run)
    night.when.over(run, "failed")
    assert night.runs() == ["done"]


def test_one_that_waited_into_the_day_does_not_run_there(night):
    night.fact("My passport runs out in March", days_ago=20)
    night.tick()
    night.now[0] = at("2026-12-29 09:00")
    assert night.when.next(CHATS) is None
    assert night.runs() == ["failed"]


def test_a_remark_forgotten_or_kept_between_question_and_answer_leaves_no_row(night):
    gone = night.fact("My passport runs out in March", days_ago=20)
    stays = night.fact("The kettle leaks", days_ago=30)
    night.tick()
    run, _ = night.begin()
    night.knowledge.forget(("shared", "personal:owner"), "owner", f"fact:{gone}")
    assert "passport" not in night.when.prompt(run)
    night.when.note(run, "1: trip\n2: kitchen")
    night.when.over(run, "ok")
    assert [ref for ref, *_ in night.rows()] == [stays]


def test_words_go_with_their_remark(night):
    key = night.fact("My passport runs out in March", days_ago=20)
    ref = night.note("I am tired of the green tiles.", "2026-12-01")
    night.tick()
    run, _ = night.begin()
    night.answer(run)
    night.when.over(run, "ok")
    assert set(night.when.words("owner")) == {f"fact:{key}", ref}
    night.knowledge.forget(("shared", "personal:owner"), "owner", f"fact:{key}")
    night.wish("done")
    assert set(night.when.words("owner")) == set()  # at once, not only when they are taken out
    night.tick("2026-12-29 11:00")  # at any hour
    assert night.rows() == []


def test_words_of_somebody_who_left_the_mode_stay_only_while_the_remark_does(night):
    key = night.fact("My passport runs out in March", days_ago=20)
    night.tick()
    run, _ = night.begin()
    night.answer(run)
    night.when.over(run, "ok")
    night.conn.execute("UPDATE round_pref SET on_since = NULL")
    night.tick("2026-12-29 11:00")
    assert [ref for ref, *_ in night.rows()] == [key]
    night.knowledge.forget(("shared", "personal:owner"), "owner", f"fact:{key}")
    assert night.when.words("owner") == {}
    night.tick("2026-12-29 12:01")
    assert night.rows() == []


def test_a_fact_said_anew_gets_new_words(night):
    key = night.fact("The passport of Nora ends in March", about="passport", days_ago=60)
    night.tick()
    run, _ = night.begin()
    night.answer(run)
    night.when.over(run, "ok")
    night.conn.execute("UPDATE when_words SET at = ?", (at("2026-11-10 05:00"),))
    night.conn.execute("UPDATE fact SET created_at = ? WHERE key = ?", (at("2026-12-10 12:00"), key))
    assert night.when.words("owner") == {}
    assert night.tick("2026-12-30 04:35") == 1


def test_nothing_is_noted_once_the_run_is_over(night):
    night.fact("My passport runs out in March", days_ago=20)
    night.tick()
    run, _ = night.begin()
    night.when.over(run, "ok")
    with pytest.raises(Refused, match="over"):
        night.when.note(run, "1: trip")


def test_a_restart_begins_a_run_anew(night):
    night.fact("My passport runs out in March", days_ago=20)
    night.tick()
    run, _ = night.begin()
    night.when.recover()
    assert night.runs() == ["queued"]
    assert night.begin() == (run, "owner")


def test_the_words_are_told_to_nobody(night, box):  # noqa: F811
    """They are Core's own: no tool a person's turn may call gives them, though they lead to the remark."""
    night.fact("My passport runs out in March", days_ago=20)
    night.tick()
    run, _ = night.begin()
    night.answer(run, words="zebracrossing")
    night.when.over(run, "ok")
    box.knowledge, box.messages, box.clock = night.knowledge, night.messages, night.clock
    issue(night.conn, OWNER, "run-1", expires=night.now[0] + 600)
    asked = [("recall", {}), ("recall", {"about": "zebracrossing"}), ("search", {"query": "zebracrossing"})]
    for number, (tool, params) in enumerate(asked):
        said = json.dumps(box.call(tool, signed(tool, params, "run-1", f"call_{number}")), default=str)
        assert ("passport" in said) == (number == 0), said
        assert "zebracrossing" not in said
