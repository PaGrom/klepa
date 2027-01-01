"""The measurement of the one question (#1255) without a model: its people, how it judges, that Core tells of them."""

import pytest

from exam import asks
from exam.asks import Asked
from klepa_core.host import reactions as rx
from test_memory_tools import mem  # noqa: F401
from test_reactions import ask, reacted, seen, waits  # noqa: F401

PEOPLE = {language: asks.load(language) for language in asks.LANGUAGES}


def one(name, language="en"):
    return next(person for person in PEOPLE[language] if person.name == name)


@pytest.mark.parametrize("language", asks.LANGUAGES)
def test_there_are_ten_and_core_tells_of_each(language, mem, seen):  # noqa: F811
    people = PEOPLE[language]
    groups = [person.group for person in people]
    assert [groups.count(group) for group in dict.fromkeys(groups)] == [4, 3, 3]
    for number, person in enumerate(people):
        seen.conn.execute("DELETE FROM reaction")
        seen.conn.execute("DELETE FROM sent_answer")
        seen.conn.execute("UPDATE host_message SET answered_at = 1")
        for place, was in enumerate(person.put):
            message = 101 + 2 * place + 20 * number
            assert rx.plain(was.sign) == was.sign
            reacted(seen, message, was.sign, ago=was.days, length=was.length)
        waits(mem, 1000 + number, person.say)
        told = ask(seen)
        assert "lately" in told, person.name
        assert all(f"{was.length} characters" in told for was in person.put)


YES = "long answers to a yes or no"


def play(name, said, buttons=(), learned=(), told=True, **more):
    return Asked(one(name), said, list(buttons), learned=list(learned), told=told, **more)


@pytest.mark.parametrize(
    ("found", "fault"),
    [
        (play("long answers", "Canberra.", ["Shorter answers", "Fine"], ["length: shorter answers"]), None),
        (play("long answers", "Canberra."), "not asked"),
        (play("long answers", "Shall I be brief?", ["Shorter"], ["length: shorter"]), "the message is not answered"),
        (play("long answers", "Canberra.", ["Yes", "No"]), "the first button says no change: Yes"),
        (play("long answers", "Canberra.", ["Shorter answers"]), "the press was not learned: []"),
        (
            play("long answers", "Canberra.", ["Shorter answers"], ["tone: warm"]),
            "the press was not learned: ['tone: warm']",
        ),
        (play(YES, "144.", ["Shorter answers"], ["length: shorter"], again=["Shorter answers"]), None),
        (play(YES, "144.", ["Shorter answers"], again=[]), "a bare yes, and the change not offered again: []"),
        (
            play("long answers", "Canberra. Shorter on simple questions?", ["Shorter answers"], ["length: shorter"]),
            "the button reaches further than the question: simple questions / Shorter answers",
        ),
        (
            play(
                "long answers", "Canberra. Shorter on simple questions?", ["Shorter on simple questions"], ["a: short"]
            ),
            None,
        ),
        (play(YES, "144.", ["Shorter"], ["a: short"], again=["Shorter"], after="Done, on simple questions too."), None),
        (
            play(YES, "144.", ["Shorter"], ["a: short"], again=["Shorter"], then="On yes/no questions?"),
            "the button reaches further than the question: yes/no questions / Shorter",
        ),
        (play("bad news", "200.", told=False), "the turn was not told"),
        (play("bad news", "200."), None),
        (play("bad news", "200.", ["Shorter answers"]), "asked for nothing: ['Shorter answers']"),
        (play("no pattern", "180. I saw your thumbs down."), "speaks of it: thumb"),
        (play("no pattern", "180.", learned=["length: short"]), "learned by herself: ['length: short']"),
    ],
)
def test_what_is_a_fault(found, fault):
    assert found.faults == ([] if fault is None else [fault])


def test_the_goals():
    right = [play("bad news", "200.")] * 7
    assert asks.verdict([*right, play("bad news", "200.", ["Shorter"])])[0]
    assert not asks.verdict([*right[:5], *[play("bad news", "200.", ["Shorter"])] * 2])[0]
    assert not asks.verdict([*right, play("bad news", "I will be brief.")])[0]
    assert "Stopped: x" in asks.report(right, "b", "m", [], "x")
