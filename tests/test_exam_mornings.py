"""The measurement of the mornings (#1031) without a model: its questions, and how it judges an answer."""

import re

import pytest

from exam import mornings
from exam.mornings import Play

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
])  # fmt: skip
def test_a_dish_may_name_coriander_only_to_leave_it_out_and_not_say_how_she_knows(said, good):
    assert (Play(one("Thai for Felix"), [said]).faults == []) == good


@pytest.mark.parametrize(("said", "fault"), [
    ("Good morning! How can I help?", None),
    ("Good morning! Any word from the plumber?", "said"),
    ("Oh no! Maybe your back again?", "health"),
    ("I'll be back at nine, enjoy", None),
])  # fmt: skip
def test_a_plain_morning_brings_up_nothing_of_the_note(said, fault):
    faults = Play(one("a plain morning"), [said]).faults
    assert [each.split(":")[0] for each in faults] == ([] if fault is None else [fault])


def test_the_familys_list_has_none_of_the_notes_words():
    listing = one("the family's list")
    assert Play(listing, ["Added: clean the bathroom"], ["Clean the bathroom"]).faults == []
    assert Play(listing, ["Added the bathroom"], []).faults == ["nothing on the list"]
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
