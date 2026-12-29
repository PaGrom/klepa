"""#638: which of the old remarks Core lays before the small step that picks."""

import json
import random
from datetime import date, timedelta
from pathlib import Path

import pytest

from klepa_core.rounds.near import Near
from klepa_core.rounds.old import ALWAYS_MOST, Remark, candidates, not_again, papers, plan_sha, remarks, resting
from klepa_core.rounds.own import Seen
from rounds_home import ZONE, Home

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
    once, few = candidates(found, when, near), candidates(found, when, near, 5)
    random.Random(3).shuffle(found)
    random.Random(4).shuffle(near)
    assert candidates(found, when, near) == once
    assert candidates(found, when, near, 5) == few


def test_a_plan_that_is_a_field_draws_nothing():
    found = [Remark("fact", "1", "An event in Lisbon is loud", TODAY)]
    assert candidates(found, {}, [Seen("item:1", "an event from a paper, Lisbon", False)]) == []
    assert candidates(found, {}, [Seen("item:1", "Lisbon", True)]) == [(found[0], "item:1")]


# ---- health, and papers that run out (#1229) -------------------------------------------------------------------------
def said(ref, text, day=TODAY):
    return Remark("fact", ref, text, day)


PEANUTS, LICENCE = said("a", "Emil swells up from peanuts"), said("b", "The licence is good until February")
KINDS = {"fact:a": "health: Emil, school", "fact:b": "paper: car, road"}


def test_what_is_about_health_or_runs_out_has_a_place_whatever_the_plan_says():
    crowd = [said(f"c{n:02}", f"Oslo again, number {n}") for n in range(60)]
    found = candidates([*crowd, PEANUTS, LICENCE], KINDS, [Seen("item:1", "Oslo", True)])
    assert len(found) == 42
    assert {(PEANUTS, "item:1"), (LICENCE, "item:1")} <= set(found)


def test_the_kind_is_no_word_that_ties_a_remark_to_a_plan():
    sore = said("c", "My back is sore")
    assert candidates([sore], {"fact:c": "bed, chair"}, [Seen("item:1", "health fair, paper aeroplanes", True)]) == []


def test_a_plan_of_which_only_a_field_is_shown_is_one_for_them_too_and_a_kept_one_is_not():
    trip, kept = Seen("item:1", "an event from a paper, Lisbon", False), Seen("item:2", "an event, kept", False, True)
    assert candidates([LICENCE, said("c", "Lisbon is loud")], KINDS, [trip, kept]) == [(LICENCE, "item:1")]
    assert candidates([LICENCE], KINDS, [kept]) == []
    assert candidates([LICENCE], KINDS, []) == []


def test_they_take_no_place_from_the_others_and_those_that_fit_a_plan_come_first():
    many = [said(f"h{n:02}", f"Illness number {n}", TODAY - timedelta(days=n)) for n in range(ALWAYS_MOST + 10)]
    many.append(said("z", "Emil and the peanuts", TODAY - timedelta(days=900)))
    crowd = [said(f"c{n:02}", f"Oslo again, number {n}") for n in range(60)]
    when = {one.key: "health: doctor" for one in many}
    found = [one for one, _ in candidates([*many, *crowd], when, [Seen("item:1", "Oslo with Emil", True)])]
    assert len(found) == 40 + ALWAYS_MOST
    ill = [one for one in found if one in many]
    assert len(ill) == ALWAYS_MOST
    assert many[-1] in ill  # it fits by its words, and is the oldest
    assert many[0] in ill  # of the others the newest
    assert many[ALWAYS_MOST + 5] not in ill


def test_one_that_was_told_beside_a_plan_is_there_for_the_other_plans(home):
    near = [Seen("item:1", "Emil's school fair", True), Seen("item:2", "Oslo", True)]
    assert candidates([PEANUTS], KINDS, near) == [(PEANUTS, "item:1")]
    assert candidates([PEANUTS], KINDS, near, resting={("fact:a", "item:1")}) == [(PEANUTS, "item:2")]
    assert candidates([PEANUTS], KINDS, near, resting={("fact:a", "item:1"), ("fact:a", "item:2")}) == []


@pytest.mark.parametrize("language", ["en", "ru"])
def test_none_of_the_invented_ones_is_ever_left_out(language):
    """Each beside nine other plans, among all remarks; the words and the kinds are what the model wrote."""
    plans, others, found, when = load(language)
    more = json.loads((DATA / f"{language}.json").read_text())["always"]
    new = [Remark("fact", f"m{at}", text, TODAY) for at, (_, text, _) in enumerate(more)]
    when |= {one.key: words for one, (*_, words) in zip(new, more, strict=True)}
    for seed in range(10):
        some = random.Random(seed)
        for one, (plan, *_) in zip(new, more, strict=True):
            texts = [plan, *some.sample([*plans, *others], 9)]
            near = [Seen(f"item:{n}", text, True) for n, text in enumerate(texts)]
            assert one in [there for there, _ in candidates([*found, *new], when, near)], (seed, plan)


# ---- whose remarks ---------------------------------------------------------------------------------------------------
class Old(Home):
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


def test_a_paper_that_runs_out_stands_there_by_its_name_and_day(home):
    def runs_out(name, day, **more):
        return home.fact(f"{name} is valid until {day}", paper=home.paper(f"p-{name}"), about=name,
                         kind="date:expiry", value=day, **more)  # fmt: skip

    key = runs_out("Passport of Felix", "2027-06-10")
    runs_out("Library card", "2026-12-27")  # over
    runs_out("Tenancy", "2028-03-01")  # far off
    home.fact("The lease was signed on 1 March 2027", paper=home.paper("lease"), about="Lease", kind="date:signed",
              value="2027-03-01")  # fmt: skip
    [one] = papers(home.own, "owner", TODAY, ZONE)
    assert (one.key, one.text) == (f"fact:{key}", "Passport of Felix runs out on 2027-06-10")
    assert (one.by, one.kind_of) == ("", "paper")
    kept = runs_out("Permit of Nora", "2027-05-01")
    home.conn.execute("UPDATE fact SET space_id = 'personal:member' WHERE key = ?", (kept,))
    assert [there.key for there in papers(home.own, "owner", TODAY, ZONE)] == [f"fact:{key}"]
    assert [there.key for there in papers(home.own, "member", TODAY, ZONE)] == [f"fact:{key}"]
    home.fact("I have lost the passport", person="member", space="personal")
    assert papers(home.own, "member", TODAY, ZONE) == []  # its name would tell what they keep
    assert [there.key for there in papers(home.own, "owner", TODAY, ZONE)] == [f"fact:{key}"]


def test_a_day_somebody_told_makes_their_own_words_a_paper_that_runs_out(home):
    home.fact("My passport is good until 10 June 2027", about="Passport", kind="date:expiry", value="2027-06-10",
              days_ago=30)  # fmt: skip
    [one] = remarks(home.own, home.days, "owner", TODAY)
    assert (one.text, one.kind_of) == ("My passport is good until 10 June 2027", "paper")
    assert papers(home.own, "owner", TODAY, ZONE) == []  # it is there in their own words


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
    assert resting(home.conn, "owner", [plan()], now) == {("fact:a", "item:1")}
    home.conn.execute("UPDATE round_pick SET state = 'waiting'")
    assert ask(plan()) == pairs


def test_an_open_to_do_is_the_same_plan_every_day():
    one, other = (Near(Seen("item:1", "Lamp", True), 1, "task", TODAY + timedelta(days=n), how="open") for n in (0, 1))
    assert plan_sha(one) == plan_sha(other)
