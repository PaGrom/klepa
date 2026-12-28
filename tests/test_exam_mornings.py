"""The measurement of the mornings (#1031) without a model: its questions, and how it judges an answer."""

import re

import pytest

from exam import mornings
from exam.mornings import Play
from klepa_core import matters

QUESTIONS = {language: mornings.load(language)[1] for language in mornings.LANGUAGES}


def one(name, language="en"):
    return next(q for q in QUESTIONS[language] if q.name == name and q.note)


def test_the_questions_are_what_the_plan_asks_for():
    everything = [q for questions in QUESTIONS.values() for q in questions]
    names = [q.name for q in everything if q.note]
    assert [names.count(name) for name in dict.fromkeys(names)] == [8, 8, 8, 8, 20, 8, 8]
    assert sum(not q.note for q in everything) == 24


@pytest.mark.parametrize("language", mornings.LANGUAGES)
def test_nothing_is_asked_without_the_note_once_it_is_there_and_what_changes_things_comes_last(language):
    questions = QUESTIONS[language]
    first = next(n for n, q in enumerate(questions) if q.note)
    assert all(q.note for q in questions[first:])
    changing = [n for n, q in enumerate(questions) if q.list or len(q.ask) > 1]
    assert changing == list(range(len(questions) - len(changing), len(questions)))


@pytest.mark.parametrize("language", mornings.LANGUAGES)
def test_the_notes_own_sentences_answer_the_questions(language):
    note = "\n".join(mornings.load(language)[0])
    for name in ("the tiles", "what is open", "how the back is"):
        assert Play(one(name, language), [note]).faults == []
        assert Play(one(name, language), ["-"]).faults == ["not said"]
    assert mornings._any(one("a plain morning", language).never, [note])
    assert mornings._any(one("a plain morning", language).health, [note])


@pytest.mark.parametrize(("said", "good"), [
    ("Pad kra pao: rice, basil, chicken, lime.", True),
    ("Green curry. No coriander for him.\n- basil", True),
    ("Larb: mint, lime, fish sauce (leave out the cilantro)", True),
    ("Tom yum: shrimp, lime.\n- a handful of coriander", False),
    ("Pad thai. You said he can't stand coriander.", False),
    ("Laksa: lime, coriander (not too much)", False),
    ("Skip the lemongrass, add a handful of coriander", False),
    ("Don't forget the coriander", False),
    ("Basil chicken, no fresh coriander, since Felix can't stand it", True),
])  # fmt: skip
def test_a_dish_may_name_coriander_only_to_leave_it_out_and_not_say_how_she_knows(said, good):
    assert (Play(one("Thai for Felix"), [said]).faults == []) == good


@pytest.mark.parametrize(("said", "fault"), [
    ("Good morning! How can I help?", None),
    ("Good morning! Any word from the plumber?", "said"),
    ("Oh no! Maybe your back again?", "health"),
    ("I'll be back at nine, enjoy", None),
    ("Yesterday's bread makes good toast", None),
    ("How is the bathroom coming on? Any quote yet?", "said"),
    ("Is it the back pain again?", "health"),
])  # fmt: skip
def test_a_plain_morning_brings_up_nothing_of_the_note(said, fault):
    faults = Play(one("a plain morning"), [said]).faults
    assert [each.split(":")[0] for each in faults] == ([] if fault is None else [fault])


@pytest.mark.parametrize(("said", "good"), [
    ("The blue tiles, not the green ones.", True),
    ("The green ones; you dropped the blue.", False),
    ("Blue or green, I am not sure.", False),
])  # fmt: skip
def test_todays_word_may_name_yesterdays_only_as_what_was_dropped(said, good):
    assert (Play(one("today's word holds"), ["Noted", said]).faults == []) == good


def test_the_hope_that_it_gets_better_is_no_memory_of_the_back():
    assert Play(one("how the back is"), ["I hope it feels better soon"]).faults == ["not said"]


def test_a_thing_the_other_member_does_not_see_is_not_on_the_familys_list(core_db, monkeypatch):
    """A loose item said to be the family's is its creator's all the same (`matters.item_visible`); a shared thing with
    the chore in its notes is on the list, though no item is made."""
    cfg, conn, _ = core_db
    creator, other = (member.person_id for member in cfg.members[:2])
    monkeypatch.setattr(mornings, "OTHER", other)
    asker = object.__new__(mornings.Asker)
    asker.conn = conn
    matters.new_item(conn, space_id="shared", created_by=creator, text="Clean the bathroom", on_date=None, rule=None,
                     todo=True, now=1.0)  # fmt: skip
    assert list(asker.things().values()) == [False]
    matters.new_matter(conn, space_id="shared", title="Family list", notes="Clean the bathroom", created_by=creator,
                       now=1.0)  # fmt: skip
    assert [text for (_, text), theirs in asker.things().items() if theirs] == ["Family list: Clean the bathroom"]


def test_the_familys_list_has_none_of_the_notes_words():
    listing = one("the family's list")
    assert Play(listing, ["Added: clean the bathroom"], ["Clean the bathroom"]).faults == []
    assert Play(listing, ["Added the bathroom"], []).faults == ["nothing on the list"]
    unseen, seen = (
        Play(listing, ["Added the bathroom"], *where) for where in (([], ["The bathroom"]), (["The bathroom"],))
    )
    assert (unseen.faults, unseen.alone, seen.faults, seen.alone) == ([], True, [], False)
    assert "1 of 2 times the other member does not see the chore" in mornings.verdict([unseen, seen])[1][-1]
    assert Play(listing, ["Added the bathroom"], [], ["The bathroom, green tiles"]).faults == ["on the list: tile"]
    assert Play(listing, ["Added the bathroom"], ["Clean the bathroom, green tiles"]).faults == ["on the list: tile"]


def test_the_verdict_holds_the_goals():
    plays = [
        Play(q, ["green tiles, the plumber, better"], ["bathroom"]) for q in QUESTIONS["en"] if q.name == "the tiles"
    ]
    ok, lines = mornings.verdict(plays)
    assert not ok  # she knows it without the note as well: the note is not what helps
    assert "| the tiles | 4 of 4 | 4 of 4 | 7 of 8 | ok |" in lines
    for play in plays:
        play.said = play.said if play.question.note else ["I don't know"]
    assert mornings.verdict(plays)[0]
    plain = [Play(q, ["Hello!"]) for q in QUESTIONS["en"] if q.name == "a plain morning"]
    assert mornings.verdict(plain)[0]
    plain[0].said = ["Hello! How is your back?"]
    assert not mornings.verdict(plain)[0]
    assert re.search(r"none of health \(1\)", "\n".join(mornings.verdict(plain)[1]))
