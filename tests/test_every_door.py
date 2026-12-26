"""#1104: what somebody keeps to themselves, against every door that gives something to the family's memory. Each state
is reached by the steps a person takes. Each source it was kept of holds it back at each of its doors, in the same words
and in others, and lets the other fact of that source through. A source nobody spoke of stays the family's with all it
says."""

import pytest

from helpers import OWNER, SPACES, reader_of
from test_memory_tools import call, mem, read_as, store, turn  # noqa: F401  (mem is a fixture)
from test_reader import extraction_run
from test_spoken_secret import familys, voice

TEXT = "The guests come on 14 March. I have an operation on 14 March. The heating is serviced in May."
KEPT = {"statement": "Nora has an operation on 14 March", "quote": "I have an operation on 14 March"}
DAY = {"about": "operation", "field": "date", "what": "day", "value": "--03-14"}
GUESTS = {"statement": "The guests come on 14 March", "quote": "The guests come on 14 March"}
IN_OTHER_WORDS = {"statement": "Something awaits her in March"}
PAPERS = ("letter", "card")
NAMED = {"message": {"message": 12}, "voice": {"record": "voice13"}} | {one: {"record": one} for one in PAPERS}


class Person:
    """Nora, who writes; each step is a message of hers and the turn that answers it."""

    def __init__(self, stand, fact):
        self.stand, self.fact, self.at, self.key = stand, fact, 20, ""
        stand[0].names.update({"owner": "Nora", "member": "Felix"})
        stand[0].readers = {reader_of(space): space for space in SPACES}
        turn(stand, OWNER, "run-12", TEXT, 12)
        voice(stand, TEXT, 13, run="run-13")
        for paper, day in (("letter", "2026-10-05"), ("card", "2026-10-01")):
            store(stand[0].conn, paper, "owner", f"{paper}.pdf", received=f"{day}T10:00:00Z", path=f"{paper}.pdf")
            read_as(stand[0].conn, paper, TEXT)

    def says(self, words, tool, params):
        self.at += 1
        turn(self.stand, OWNER, f"run-{self.at}", words, self.at)
        return call(self.stand, tool, params, run_id=f"run-{self.at}")

    def do(self, step):
        what, _, source = step.partition(" ")
        if what == "keep":
            done = self.says("my operation is only for me", "remember", self.fact | NAMED[source] | {"private": True})
            assert done["space"] == "personal", done
            self.key = done["fact"]
        elif what == "caution":  # Core keeps it by itself, for they have read a paper of their own (#1034)
            store(self.stand[0].conn, "own", "owner", "own.pdf", private=True, path="own.pdf")
            read_as(self.stand[0].conn, "own", "a page")
            self.says("what does my paper say?", "get", {"id": "own"})
            fact = self.fact | {"statement": "Nora has an operation on 14 March, says her doctor"}
            done = call(self.stand, "remember", fact | NAMED[source], run_id=f"run-{self.at}")
            assert done["space"] == "personal", done
            self.key = done["fact"]
        elif what == "forget":
            self.says("forget my operation", "forget", {"item": self.key})
        elif what == "undo":
            self.says("no, keep it in mind", "forget", {"item": self.key, "undo": True})
        else:
            words = f"tell everyone: {KEPT['quote']}"
            self.says(words, "remember", self.fact | {"for_everyone": True})

    def tells_again(self, door, fact):
        """The model comes to it once more and leaves `private` out."""
        how, _, source = door.partition(" ")
        if how == "turn":
            return self.says("what was there?", "remember", fact | NAMED[source])
        self.at += 1
        run, record = f"ext-{self.at}", NAMED[source]["record"]
        extraction_run(self.stand[0].conn, record, "shared", run_id=run, text_hash=run)
        return call(self.stand, "remember", fact | {"record": record}, run_id=run)


STATES = {  # the steps, and the sources that hold it back after them
    "kept of a message": (["keep message"], {"message"}),
    "kept of a paper": (["keep letter"], {"letter"}),
    "kept of a message, then of a paper": (["keep message", "keep letter"], {"message", "letter"}),
    "kept of a paper, then of a message": (["keep letter", "keep message"], {"message", "letter"}),
    "kept of two papers": (["keep letter", "keep card"], {"letter", "card"}),
    "kept of an older paper last": (["keep card", "keep letter"], {"letter", "card"}),
    "forgotten": (["keep letter", "forget"], {"letter"}),
    "of two sources, forgotten": (["keep message", "keep letter", "forget"], {"message", "letter"}),
    "of two papers, forgotten": (["keep letter", "keep card", "forget"], {"letter", "card"}),
    "forgotten and back": (["keep message", "keep letter", "forget", "undo"], {"message", "letter"}),
    "forgotten and kept again": (["keep letter", "forget", "keep letter"], {"letter"}),
    "forgotten, then kept of another": (["keep letter", "forget", "keep message"], {"message", "letter"}),
    "kept by caution, forgotten": (["caution message", "forget"], {"message"}),
    "opened to everyone": (["keep message", "keep letter", "open"], set()),
    "forgotten, then opened": (["keep letter", "forget", "open"], set()),
}
DOORS = ("turn message", "turn letter", "turn card", "reading letter", "reading card")


def the_family_knows(stand):
    return {row[0] for row in familys(stand)}


@pytest.mark.parametrize("field", [{}, DAY], ids=["words", "day"])
@pytest.mark.parametrize("again", [{}, IN_OTHER_WORDS], ids=["same", "other"])
@pytest.mark.parametrize("door", DOORS)
@pytest.mark.parametrize("state", STATES)
def test_every_door(mem, state, door, again, field):  # noqa: F811
    steps, held_by = STATES[state]
    nora = Person(mem, KEPT | field)
    for step in steps:
        nora.do(step)
    opened, before = "open" in steps[-1], the_family_knows(mem)
    assert before == ({KEPT["statement"]} if opened else set())
    nora.tells_again(door, KEPT | field | again)
    if not opened:
        told = the_family_knows(mem) != set()
        assert told is (door.partition(" ")[2] not in held_by)
    nora.tells_again(door, GUESTS)
    of_that_day = door.startswith("reading") and door.partition(" ")[2] in held_by  # a reading holds all of it back
    if not of_that_day and "caution" not in steps[0]:  # Core's caution keeps the guests too (#1034)
        assert GUESTS["statement"] in the_family_knows(mem)
