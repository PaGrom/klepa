"""#638: the small step that picks, of what was said once, what a near plan needs."""

import re

import pytest

from klepa_core.events import EventLog
from klepa_core.knowledge import Refused
from klepa_core.rounds.pick import FIRST_MOST, MOST, Picking
from klepa_core.rounds.picture import Pictures
from klepa_core.rounds.sorts import HELD, NICE
from rounds_home import CHATS, ZONE, Home


class Words(dict):
    """The when-words, as `When.words` gives them."""

    def __call__(self, person):
        return dict(self)


class Table(Home):
    def __init__(self, core_db, tmp_path):
        super().__init__(core_db, tmp_path)
        self.pictures = Pictures(self.own, self.days, self.week, ZONE, clock=self.clock)
        self.words = Words()
        self.pick = Picking(self.pictures, self.words, EventLog(self.conn), clock=self.clock)
        self.slots = 0

    def round(self, person="owner"):
        self.slots += 1
        return self.conn.execute(
            "INSERT INTO round(person_id, slot, state, queued_at) VALUES (?, ?, 'queued', ?)",
            (person, str(self.slots), self.now[0]),
        ).lastrowid

    def begin(self):
        found = self.pick.next(CHATS)
        if found is not None:
            self.pick.started(found[0], 1000 + found[0])
        return found

    def state(self, number):
        row = self.conn.execute("SELECT state, near_sha, picture FROM round WHERE id = ?", (number,)).fetchone()
        return row["state"], row["near_sha"], row["picture"]

    def place(self, number, words):
        """Of the plan or the remark that holds these words, in the step's text."""
        return re.search(rf"^r?(\d+)[. ].*{re.escape(words)}", self.pick.prompt(number), re.MULTILINE)[1]

    def picked(self, number):
        return [(remark.text, key) for remark, key in self.pick.picked(number)]


@pytest.fixture
def table(core_db, tmp_path):
    return Table(core_db, tmp_path)


def lisbon(table):
    trip = table.plan("trip to Lisbon with Nora", "2027-01-14")
    fado = table.fact("Some day I want to hear fado live in Lisbon", days_ago=60)
    return trip, fado


def test_a_pair_lands_beside_its_plan(table):
    trip, _ = lisbon(table)
    table.fact("The Lisbon street in our town is closed", days_ago=50)
    number = table.round()
    assert table.begin() == (number, "owner")
    assert table.state(number)[0] == "picking"
    text = table.pick.prompt(number)
    assert text.startswith("Plans:\n1. trip to Lisbon with Nora, Thursday, 14 January 2027\n\nRemarks:\n")
    remark = table.place(number, "fado")
    assert re.search(rf"^r{remark} \(2026-10-29\): Some day I want to hear fado live in Lisbon$", text, re.MULTILINE)
    assert table.pick.note(number, f"1: r{remark}") == {"status": "noted", "pairs": 1}
    table.pick.over(number, "ok")
    assert table.picked(number) == [("Some day I want to hear fado live in Lisbon", f"item:{trip}")]
    state, sha, kept = table.state(number)
    assert (state, kept, len(sha)) == ("queued", None, 64)
    assert table.pick.next(CHATS) is None  # it is ready for the look itself
    shown = table.pictures.make("owner", old=table.pick.picked(number)).text
    assert 'o1, for 1: "Some day I want to hear fado live in Lisbon"' in shown


def test_without_candidates_nothing_runs(table):
    table.plan("dentist", "2027-01-04")
    table.fact("Some day I want to hear fado live in Lisbon", days_ago=60)
    number = table.round()
    assert table.begin() is None
    assert table.state(number)[:2] == ("queued", "none")
    assert table.picked(number) == []


def test_the_when_words_make_a_candidate(table):
    table.plan("flight to Oslo", "2027-01-14")
    key = table.fact("My passport runs out in March", days_ago=60)
    table.words[f"fact:{key}"] = "trip, flight, border"
    number = table.round()
    assert table.begin() == (number, "owner")
    assert "border" not in table.pick.prompt(number)  # they are nobody's words, and are shown to nobody


def test_a_paper_that_runs_out_and_an_illness_reach_the_step_whatever_the_plan_says(table):
    """#1229"""
    table.plan("book the ferry to Tallinn for May", "2027-01-14")
    nuts = table.fact("Emil swells up from peanuts", days_ago=60)
    table.words[f"fact:{nuts}"] = "health: Emil, school"
    card = table.fact("The card is valid until 2027-06-10", paper=table.paper("card"), about="Card of Vera",
                      kind="date:expiry", value="2027-06-10")  # fmt: skip
    number = table.round()
    assert table.begin() == (number, "owner")
    text = table.pick.prompt(number)
    assert "Emil swells up from peanuts" in text
    assert "health:" not in text  # its kind and its words are Core's own
    assert "\n\nRemarks on health, and papers that run out:\nr1 " in text
    assert "Card of Vera runs out on 2027-06-10" in text
    table.pick.note(number, f"1: {table.place(number, 'Card of Vera')}")
    table.pick.over(number, "ok")
    assert table.picked(number)[0][0] == "Card of Vera runs out on 2027-06-10"
    shown = table.pictures.make("owner", old=table.pick.picked(number)).text
    assert 'o1, for 1: "Card of Vera runs out on 2027-06-10" (from a paper, ' in shown
    table.keep(card)
    assert table.picked(number) == []


def test_the_same_day_s_second_round_uses_the_first_ones_answer(table):
    trip, _ = lisbon(table)
    first = table.round()
    table.begin()
    table.pick.note(first, "1: 1")
    table.pick.over(first, "ok")
    table.conn.execute("UPDATE round SET state = 'done' WHERE id = ?", (first,))
    second = table.round()
    assert table.begin() is None
    assert [key for _, key in table.picked(second)] == [f"item:{trip}"]
    assert table.picked(first) == []


def test_after_a_new_plan_it_runs_anew(table):
    lisbon(table)
    first = table.round()
    table.begin()
    table.pick.note(first, "-")
    table.pick.over(first, "ok")
    assert table.picked(first) == []
    table.conn.execute("UPDATE round SET state = 'done' WHERE id = ?", (first,))
    table.plan("dentist", "2027-01-04")
    second = table.round()
    assert table.begin() == (second, "owner")


def test_a_pair_that_was_told_does_not_come_again(table):
    lisbon(table)
    first = table.round()
    table.begin()
    table.pick.note(first, "1: 1")
    table.pick.over(first, "ok")
    table.conn.execute("UPDATE round SET state = 'done' WHERE id = ?", (first,))
    table.conn.execute("UPDATE round_pick SET state = 'told', at = ?", (table.now[0],))
    second = table.round()
    assert table.begin() is None
    assert table.picked(second) == []


def test_a_remark_kept_or_forgotten_meanwhile_is_not_shown(table):
    _, fado = lisbon(table)
    number = table.round()
    table.begin()
    table.pick.note(number, "1: 1")
    table.pick.over(number, "ok")
    table.knowledge.forget(("shared", "personal:owner"), "owner", f"fact:{fado}")
    assert table.picked(number) == []


def test_one_forgotten_between_question_and_text_is_not_in_the_text(table):
    _, fado = lisbon(table)
    number = table.round()
    table.pick.next(CHATS)
    table.knowledge.forget(("shared", "personal:owner"), "owner", f"fact:{fado}")
    assert "fado" not in table.pick.prompt(number)


def test_five_pairs_give_the_first_four(table):
    table.plan("trip to Lisbon with Nora", "2027-01-14")
    for n in range(6):
        table.fact(f"Lisbon thing of number {n}", days_ago=60)
    number = table.round()
    table.begin()
    lines = dict(re.findall(r"^r(\d) .*: (.*)$", table.pick.prompt(number), re.MULTILINE))
    assert table.pick.note(number, "1: 3\n1: 1\n1: 6\n1: 3\n1: 2\n1: 4") == {"status": "noted", "pairs": MOST}
    table.pick.over(number, "ok")
    assert [text for text, _ in table.picked(number)] == [lines[one] for one in "3162"]


def test_health_and_papers_have_a_list_and_places_of_their_own(table):
    """#1229: with the real model they lay among the forty and were passed over for what shares a word."""
    table.plan("trip to Lisbon with Nora", "2027-01-14")
    for n in range(8):
        table.fact(f"Lisbon thing of number {n}", days_ago=60)
        table.words[f"fact:{table.fact(f'Nora has illness number {n}', days_ago=60)}"] = "health: Nora"
    number = table.round()
    table.begin()
    text = table.pick.prompt(number)
    first, others = text.split("\n\n")[1:]
    assert first.splitlines()[0] == "Remarks on health, and papers that run out:"
    assert others.splitlines()[0] == "Remarks:"
    assert (first.count("illness"), others.count("illness")) == (8, 0)
    assert re.findall(r"^r(\d+) ", text, re.MULTILINE) == [str(one) for one in range(1, 17)]
    answer = "\n".join(f"1: r{one}" for one in range(16, 0, -1))
    assert table.pick.note(number, answer) == {"status": "noted", "pairs": FIRST_MOST + MOST}
    table.pick.over(number, "ok")
    assert ["illness" in one for one, _ in table.picked(number)] == [True] * FIRST_MOST + [False] * MOST


def test_a_number_that_is_in_neither_list_is_refused_once(table):
    lisbon(table)
    number = table.round()
    table.begin()
    with pytest.raises(Refused, match="numbers in the two lists"):
        table.pick.note(number, "1: 9")
    assert table.pick.note(number, "1: 9\n1: 1") == {"status": "noted", "pairs": 1}


def test_a_second_answer_takes_the_first_ones_place(table):
    lisbon(table)
    number = table.round()
    table.begin()
    table.pick.note(number, "1: 1")
    table.pick.note(number, "-")
    table.pick.over(number, "ok")
    assert table.picked(number) == []


@pytest.mark.parametrize("how", ["failed", "busy", "not started"])
def test_one_that_fails_gives_a_look_without_old_things(table, how):
    lisbon(table)
    number = table.round()
    table.begin()
    table.pick.over(number, how)
    assert table.state(number) == ("queued", "failed", None)
    assert table.picked(number) == []
    table.conn.execute("UPDATE round SET state = 'done' WHERE id = ?", (number,))
    second = table.round()
    assert table.begin() == (second, "owner")  # the next look asks again


def test_what_is_kept_or_a_strangers_stands_there_as_a_field(table):
    table.plan("trip to Lisbon with Nora", "2027-01-14")
    table.plan("Acme final notice, call us", "2027-01-05", said="put that down for the fifth", kind="due")
    table.fact("Some day I want to hear fado live in Lisbon", days_ago=60)
    number = table.round()
    table.begin()
    text = table.pick.prompt(number)
    assert "Acme" not in text
    assert "a due day, by Tuesday, 5 January 2027" in text


def test_the_other_members_note_is_never_there(table):
    table.plan("trip to Lisbon with Nora", "2027-01-14")
    table.note("The Lisbon guide is my gift for Tom.", "2026-12-01", "member")
    table.round()
    assert table.begin() is None


def test_the_order_of_the_remarks_tells_nothing(table):
    table.plan("trip to Lisbon with Nora", "2027-01-14")
    for n in range(12):
        table.fact(f"Lisbon thing of number {n}", days_ago=60 + n)
    orders = set()
    for _ in range(3):
        number = table.round()
        table.pick.next(CHATS)
        orders.add(tuple(re.findall(r"number (\d+)$", table.pick.prompt(number), re.MULTILINE)))
        table.conn.execute("UPDATE round SET state = 'done', near_sha = 'failed' WHERE id = ?", (number,))
    assert len(orders) == 3


def test_a_restart_begins_the_step_anew(table):
    lisbon(table)
    number = table.round()
    table.begin()
    table.pick.recover()
    assert table.state(number)[:2] == ("queued", None)
    assert table.begin() == (number, "owner")


def test_nothing_is_noted_once_it_is_over(table):
    lisbon(table)
    number = table.round()
    table.begin()
    table.pick.over(number, "ok")
    with pytest.raises(Refused, match="over"):
        table.pick.note(number, "1: 1")


def test_one_that_was_held_back_leaves_the_picture_while_the_week_has_had_its_two(table):
    """Else the look that is told nothing brings it again and again, and says nothing of what else there is."""
    _, fado = lisbon(table)
    number = table.round()
    table.begin()
    table.pick.note(number, "1: 1")
    table.pick.over(number, "ok")
    for name, state, why in (("a", "sent", None), ("b", "sent", None), (f"fact:{fado}", "dropped", HELD)):
        table.conn.execute(
            "INSERT INTO find(round_id, person_id, about, sort, state, why, made_at) "
            "VALUES (?, 'owner', ?, ?, ?, ?, ?)",
            (number, name, NICE, state, why, table.now[0]),
        )
    assert table.picked(number) == []
    table.now[0] += 8 * 86400
    assert len(table.picked(number)) == 1  # a place is free: it may come after all


def test_a_pair_that_was_told_is_not_made_again_though_the_step_names_it(table):
    """The remark is a candidate for another plan, and the step names it beside the one it was told with."""
    table.plan("trip to Lisbon with Nora", "2027-01-14")
    first = table.round()
    table.fact("Some day I want to hear fado live in Lisbon", days_ago=60)
    table.begin()
    table.pick.note(first, "1: 1")
    table.pick.over(first, "ok")
    table.conn.execute("UPDATE round SET state = 'done' WHERE id = ?", (first,))
    table.conn.execute("UPDATE round_pick SET state = 'told', at = ?", (table.now[0],))
    table.plan("fado concert", "2027-01-20")
    second = table.round()
    assert table.begin() == (second, "owner")
    assert table.pick.note(second, f"{table.place(second, 'trip to Lisbon')}: 1") == {"status": "noted", "pairs": 0}
    assert [row[0] for row in table.conn.execute("SELECT state FROM round_pick")] == ["told"]


def test_a_plan_made_while_it_thinks_moves_no_number(table):
    gone = table.plan("haircut", "2026-12-30")
    trip, _ = lisbon(table)
    number = table.round()
    table.begin()
    assert "\n2. trip to Lisbon" in table.pick.prompt(number)
    table.plan("dentist", "2027-01-02")
    table.conn.execute("UPDATE item SET state = 'done' WHERE id = ?", (gone,))
    again = table.pick.prompt(number)  # asked for once more by the host
    assert "\n2. trip to Lisbon" in again
    assert "dentist" not in again
    assert "haircut" not in again
    table.pick.note(number, "2: 1")
    table.pick.over(number, "ok")
    assert [key for _, key in table.picked(number)] == [f"item:{trip}"]


def test_what_waited_of_an_older_look_goes_with_a_new_answer(table):
    lisbon(table)
    for lines in ("1: 1", "-"):
        number = table.round()
        table.begin()
        table.pick.note(number, lines)
        table.pick.over(number, "ok")
        table.conn.execute("UPDATE round SET state = 'done' WHERE id = ?", (number,))
        table.plan("dentist", "2027-01-04")
    assert table.conn.execute("SELECT COUNT(*) FROM round_pick").fetchone()[0] == 0


def test_a_round_of_somebody_without_a_reader_ends(table):
    lisbon(table)
    number = table.round()
    assert table.pick.next(["member"]) is None
    assert table.state(number)[0] == "queued"
    table.now[0] += 3601
    assert table.pick.next(["member"]) is None
    row = table.conn.execute("SELECT state, why FROM round").fetchone()
    assert tuple(row) == ("failed", "no reader")
