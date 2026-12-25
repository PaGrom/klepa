"""#1028: the quote of a fact shows its speaker's words to the speaker alone, in their own chat. Everybody else gets of
it only what the fact says itself: one sentence may hold a thing for the family and one for its speaker."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

import klepa_core
from klepa_core.knowledge import cut_to
from test_memory_tools import MEMBER, OWNER, call, mem, read_as, store, turn  # noqa: F401  (mem is a fixture)
from test_plan_tools import box  # noqa: F401  (a fixture)

GROUP = -100500  # Klepa answers in no group today; the rule asks whose chat it is all the same
SAID = "The guests come on 5 March, and only for me: I am giving Felix a ring"
GUESTS = {"statement": "The guests come on 5 March", "quote": SAID, "about": "the guests"}
RING = {"statement": "Olga is giving Felix a ring", "quote": SAID, "about": "the ring", "private": True}


def tell(stand, *facts, words=SAID, run="told", message=10):
    turn(stand, OWNER, run, words, message)
    return [call(stand, "remember", fact, run) for fact in facts]


def asked(stand, who, tool="recall", params=None, *, chat=None, run="asks", message=50):
    turn(stand, who, run, "what do we know?", message)
    if chat is not None:
        stand[0].conn.execute("UPDATE host_run SET chat_id = ? WHERE run_id = ?", (chat, run))
    return call(stand, tool, {} if params is None else params, run)


def quotes(answer):
    return {item["statement"]: item.get("quote") for item in answer["items"] if item["kind"] == "fact"}


@pytest.mark.parametrize("facts", [(GUESTS, RING), (RING, GUESTS)])
def test_the_other_member_reads_only_what_the_fact_says(mem, facts):  # noqa: F811
    assert [one["space"] for one in tell(mem, *facts)] == ["personal" if one is RING else "shared" for one in facts]
    assert quotes(asked(mem, MEMBER)) == {GUESTS["statement"]: "The guests come on 5 March"}
    found = asked(mem, MEMBER, "search", {"query": "guests"}, run="searches", message=51)
    assert "The guests come on 5 March" in json.dumps(found)
    assert "ring" not in json.dumps(found)


def test_the_speaker_reads_all_they_said_in_their_own_chat(mem):  # noqa: F811
    tell(mem, GUESTS, RING)
    assert quotes(asked(mem, OWNER)) == {GUESTS["statement"]: SAID, RING["statement"]: SAID}


def test_a_group_reads_the_part_too_when_the_speaker_asks(mem):  # noqa: F811
    tell(mem, GUESTS, RING)
    assert quotes(asked(mem, OWNER, chat=GROUP))[GUESTS["statement"]] == "The guests come on 5 March"


def test_a_fact_in_other_words_comes_with_no_quote_at_all(mem):  # noqa: F811
    """No empty one: the model would write quotation marks around nothing."""
    tell(mem, GUESTS | {"statement": "Visitors arrive on 5 March"})
    [item] = asked(mem, MEMBER)["items"]
    assert item["statement"] == "Visitors arrive on 5 March"
    assert "quote" not in item
    assert "ring" not in json.dumps(item)


def test_a_fact_that_was_there_before_is_shown_so_too(mem):  # noqa: F811
    """The rule is at showing: what is stored stays whole."""
    tell(mem, GUESTS)
    assert mem[0].conn.execute("SELECT quote FROM fact").fetchone()[0] == SAID
    mem[0].conn.execute("UPDATE fact SET migrated_from = 'MEMORY.md', source_chat_id = NULL, source_message_id = NULL")
    assert quotes(asked(mem, MEMBER)) == {GUESTS["statement"]: "The guests come on 5 March"}


def test_a_record_of_the_family_keeps_its_quote(mem):  # noqa: F811
    store(mem[0].conn, "letter", "owner", "Letter.pdf")
    read_as(mem[0].conn, "letter", "Valid until 7 November 2026, bring the card")
    turn(mem, OWNER, "told", "remember when it ends", 10)
    quote = "Valid until 7 November 2026, bring the card"
    call(mem, "remember", {"statement": "The pass ends on 7 November 2026", "quote": quote, "record": "letter"}, "told")
    assert quotes(asked(mem, MEMBER)) == {"The pass ends on 7 November 2026": quote}


def test_nothing_the_other_member_can_ask_brings_the_words(box):  # noqa: F811
    tell(box, GUESTS, RING)
    answers = [
        asked(box, MEMBER, tool, params, run=f"asks-{number}", message=60 + number)
        for number, (tool, params) in enumerate([
            ("recall", {}), ("recall", {"about": "guests"}), ("recall", {"about": "ring"}), ("recall", {"mine": True}),
            ("search", {"query": "ring"}), ("search", {"query": "guests"}), ("matters", {}),
            ("matters", {"query": "ring"}),
        ])
    ]  # fmt: skip
    turn(box, MEMBER, "tells", "the guests come on 5 March", 80)
    answers.append(call(box, "remember", GUESTS | {"quote": "the guests come on 5 March"}, "tells"))
    assert not re.search(r"\bring\b|only for me", json.dumps(answers))


def test_a_habit_in_a_group_shows_its_value_and_no_more(mem):  # noqa: F811
    words = "answer me short, and never tell Felix that I am tired"
    turn(mem, OWNER, "told", words, 10)
    call(mem, "learn_habit", {"kind": "length", "value": "short", "quote": words}, "told")
    alone = asked(mem, OWNER, params={"mine": True})["items"]
    assert [item["quote"] for item in alone] == [words]
    group = asked(mem, OWNER, params={"mine": True}, chat=GROUP, run="group", message=51)["items"]
    assert "tired" not in json.dumps(group)


# ---- the cut ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("quote", "says", "left"),
    [
        ("The visit is at 10:30.", "The visit is at 10:30", "The visit is at 10:30."),
        ("The visit is at 10:30", "The visit is soon", None),
        ("Otto pays, not Felix", "Otto pays. Felix pays", "Otto pays"),
        ("The rent is 1.250,50 - a secret", "The rent is 1.250,50", "The rent is 1.250,50"),
        ("The key: under the mat; do not tell", "The key: under the mat", "The key: under the mat"),
        ("Tea. I am ill. The guests drink tea", "The guests drink tea", "The guests drink tea"),
        ("...", "The guests drink tea", None),
        ("", "", None),
    ],
)
def test_of_a_quote_the_longest_run_of_parts_the_fact_says(quote, says, left):
    assert cut_to(quote, says) == left


# ---- no other way out ------------------------------------------------------------------------------------------------
READERS = {
    "knowledge.py": "shows it by `_words`, compares it",
    "still_says.py": "compares",
    "host/one_space.py": "compares",
    "host/tools.py": "what the caller itself has just said, and a comparison when a fact is forgotten",
    "filing.py": "a record's own facts, for the filing of that record",
    "periods.py": "a record's own facts, compared",
    "payments.py": "a record's own facts, compared",
    "forgetting.py": "a background look through notes, which answers with the numbers of lines",
    "db.py": "the schema",
    "move/movefile.py": "the owner's file of a move, checked",
    "move/apply.py": "the same, written",
    "host/replies.py": "the message a person replies to, in the same chat",
    "host/intake.py": "the same",
}


def test_whoever_reads_a_quote_is_known():
    """A new reader has to say here who sees it: the words are their speaker's."""
    root = Path(klepa_core.__file__).parent
    reads = re.compile(r"""["'.]quote["'\]]|\bquote(?:,| FROM)|\.quote\b""")
    found = {
        str(path.relative_to(root)) for path in root.rglob("*.py")
        if any(reads.search(line) and "shlex" not in line and "import" not in line and "urllib" not in line
               for line in path.read_text().splitlines())
    }  # fmt: skip
    assert found <= set(READERS), found - set(READERS)
