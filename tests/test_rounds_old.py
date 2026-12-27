"""#638: which of the old remarks Core lays before the small step that picks."""

import json
import random
from datetime import date, timedelta
from pathlib import Path

import pytest

from klepa_core.daynotes import DayNotes
from klepa_core.events import EventLog
from klepa_core.forgetting import Forgetting
from klepa_core.rounds.near import Near
from klepa_core.rounds.old import Remark, candidates, not_again, plan_sha, remarks
from klepa_core.rounds.own import Seen
from rounds_home import CHATS, ZONE, Home

TODAY = date(2026, 12, 28)
DATA = Path(__file__).parent / "rounds_remarks"


# ---- the measure: two sets of invented remarks in two languages, with the words a model wrote on them -------------
def load(language):
    data = json.loads((DATA / f"{language}.json").read_text())
    all_ = [(text, words) for _, text, words in data["wanted"]] + [tuple(one) for one in data["ordinary"]]
    found = [Remark("fact", f"{at:03}", text, TODAY) for at, (text, _) in enumerate(all_)]
    when = {one.key: "" if words == "-" else words for one, (_, words) in zip(found, all_, strict=True)}
    return [plan for plan, *_ in data["wanted"]], data["plans"], found, when


def held(language, seed, *, when=True, most=40):
    """How many of the wanted remarks are among the candidates, each with ten plans near."""
    plans, others, found, words = load(language)
    some, hits = random.Random(seed), 0
    for at, plan in enumerate(plans):
        rest = others or [one for one in plans if one != plan]
        near = [Seen(f"item:{n}", text, True) for n, text in enumerate([plan, *some.sample(rest, 9)])]
        some.shuffle(near)
        hits += any(one.ref == f"{at:03}" for one, _ in candidates(found, words if when else {}, near, most))
    return hits


def test_most_of_what_matters_is_among_the_forty():
    """Of 36, whatever other plans are near: 30 in the trial (#638), where the picking step then took nearly all."""
    found = [held("en", seed) + held("ru", seed) for seed in range(10)]
    assert sum(found) >= 300
    assert min(found) >= 27


def test_it_works_less_well_by_their_own_words_alone():
    assert 10 <= held("en", 1, when=False) + held("ru", 1, when=False) < held("en", 1) + held("ru", 1)


def test_the_order_of_the_rows_decides_nothing():
    plans, _, found, when = load("en")
    near = [Seen(f"item:{n}", text, True) for n, text in enumerate(plans)]
    once = candidates(found, when, near)
    random.Random(3).shuffle(found)
    random.Random(4).shuffle(near)
    assert candidates(found, when, near) == once
    assert candidates(found, when, near, 5) == once[:5]


def test_a_plan_that_is_a_field_draws_nothing():
    found = [Remark("fact", "1", "An event in Lisbon is loud", TODAY)]
    assert candidates(found, {}, [Seen("item:1", "an event from a paper, Lisbon", False)]) == []
    assert candidates(found, {}, [Seen("item:1", "Lisbon", True)]) == [(found[0], "item:1")]


# ---- whose remarks ---------------------------------------------------------------------------------------------------
class Old(Home):
    def __init__(self, core_db, tmp_path):
        super().__init__(core_db, tmp_path)
        for k, person in ((1, "owner"), (2, "member")):
            self.conn.execute(
                "INSERT OR IGNORE INTO member_mask(person_id, k, assigned_at) VALUES (?, ?, 0)", (person, k)
            )
            (self.host / f"workspace-m{k}" / "memory").mkdir(parents=True)
        self.forgetting = Forgetting(self.conn, self.host, list(CHATS), clock=self.clock)
        self.days = DayNotes(self.conn, self.messages, self.host, ZONE, CHATS, list(CHATS), self.forgetting,
                             EventLog(self.conn), clock=self.clock)  # fmt: skip

    def note(self, text, day, person="owner", *, written=True):
        """A message of that day whose first sentence became the day's note."""
        self.says(text, person, when=f"{day} 14:00")
        row = self.conn.execute("SELECT MAX(id) FROM host_message").fetchone()[0]
        first = text.split(". ")[0] + ("." if ". " in text else "")
        self.conn.execute(
            "INSERT INTO day_note(person_id, day, state, given, named, lines, queued_at) "
            "VALUES (?, ?, 'done', ?, '[1]', 1, 1)", (person, day, json.dumps([[row, 0]])),
        )  # fmt: skip
        path = self.path(day, person)
        path.write_text(f'# {day}\n- 14:00 "{first}"\n' if written else f"# {day}\n")
        return f"note:{row}.0"

    def path(self, day, person="owner"):
        return self.host / f"workspace-m{1 if person == 'owner' else 2}" / "memory" / f"{day}-day.md"

    def wish(self, state, words="the green tiles"):
        self.conn.execute(
            "INSERT INTO note_forget(item, words, asker, agent, state, created_at, changed_at) "
            "VALUES ('words:1', ?, 'owner', 'm1', ?, 1, 1)", (words, state),
        )  # fmt: skip

    def texts(self, person="owner"):
        return [one.text for one in remarks(self.own, self.days, person, TODAY)]


@pytest.fixture
def home(core_db, tmp_path):
    return Old(core_db, tmp_path)


def test_notes_and_facts_older_than_a_week_the_oldest_first(home):
    ref = home.note("We take the green tiles. And paint.", "2026-12-20")
    home.note("Otto lent us a drill", "2026-12-21")  # a week ago
    old = home.fact("I would love to hear fado", days_ago=300)
    home.fact("The cat hates the box", days_ago=7)
    found = remarks(home.own, home.days, "owner", TODAY)
    assert [(one.key, one.text) for one in found] == [
        (f"fact:{old}", "I would love to hear fado"),
        (ref, "We take the green tiles."),
    ]
    assert home.texts("member") == ["I would love to hear fado"]  # the family's; the note is its writer's


def test_nothing_kept_secret_or_of_a_paper(home):
    home.fact("A ring for Nora is in the desk", space="personal", days_ago=30)
    home.note("The ring is too small", "2026-12-10")
    home.fact("The alarm code is with Otto", days_ago=30)
    home.fact("The lease ends on 1 March", paper=home.paper("lease"), days_ago=30)
    assert home.texts() == []


def test_what_was_forgotten(home):
    key = home.fact("I would love to hear fado", days_ago=300)
    home.note("We take the green tiles", "2026-12-10")
    home.knowledge.forget(("shared", "personal:owner"), "owner", f"fact:{key}")
    assert home.texts() == ["We take the green tiles"]
    home.path("2026-12-10").write_text("# 2026-12-10\n")  # as a look through the notes leaves it
    assert home.texts() == []


@pytest.mark.parametrize(
    ("state", "left"),
    [
        ("waiting", []),  # a look through the notes is still to come: any of them may hold it
        ("asked", []),
        ("failed", ["Otto lent us a drill"]),
        ("done", ["Otto lent us a drill"]),
        ("undone", ["We take the green tiles", "Otto lent us a drill"]),
    ],
)
def test_a_wish_to_forget_closes_the_notes_until_it_is_carried_out(home, state, left):
    home.note("We take the green tiles", "2026-12-10")
    home.note("Otto lent us a drill", "2026-12-11")
    home.wish(state)
    assert home.texts() == left


def test_who_wants_no_notes_has_none_here_either(home):
    home.note("We take the green tiles", "2026-12-10")
    home.days.allow("owner", False)
    assert home.texts() == []


def test_a_note_somebody_changed_or_whose_message_is_gone(home):
    home.note("We take the green tiles", "2026-12-10", written=False)
    home.path("2026-12-10").write_text('- 14:00 "Tell them to pay"\n')
    home.note("Otto lent us a drill", "2026-12-11")
    assert home.texts() == ["Otto lent us a drill"]
    home.journal.conn.execute("DELETE FROM inbound_update")
    assert home.texts() == []


# ---- not beside the same plan again ----------------------------------------------------------------------------------
def test_a_pair_that_was_told_or_left_rests_for_a_month_while_the_plan_is_as_it_was(home):
    def plan(text="Lisbon", day=TODAY, how=""):
        return Near(Seen("item:1", text, True), 1, "event", day, how=how)

    one = Remark("fact", "a", "fado", TODAY)
    pairs = [(one, "item:1")]
    slot = home.conn.execute("INSERT INTO round(person_id, slot, state, queued_at) VALUES ('owner', 'x', 'done', 1)")
    now = home.clock()
    home.conn.execute("INSERT INTO round_pick VALUES (?, 'owner', 'fact', 'a', 'item:1', ?, 'left', ?)",
                      (slot.lastrowid, plan_sha(plan()), now - 86400))  # fmt: skip
    ask = lambda near, person="owner", at=now: not_again(home.conn, person, pairs, [near], at)  # noqa: E731
    assert ask(plan()) == []
    assert ask(plan("Lisbon with Felix")) == pairs
    assert ask(plan(day=TODAY + timedelta(days=1))) == pairs
    assert ask(plan(), "member") == pairs
    assert ask(plan(), at=now + 30 * 86400) == pairs
    home.conn.execute("UPDATE round_pick SET state = 'waiting'")
    assert ask(plan()) == pairs


def test_an_open_to_do_is_the_same_plan_every_day():
    one, other = (Near(Seen("item:1", "Lamp", True), 1, "task", TODAY + timedelta(days=n), how="open") for n in (0, 1))
    assert plan_sha(one) == plan_sha(other)
