"""#1028: the quote of a fact shows its speaker's words to the speaker alone, in their own chat. Everybody else reads
the fact without it: one sentence may hold a thing for the family and one for its speaker."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

import klepa_core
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
def test_the_other_member_reads_the_fact_without_the_words(mem, facts):  # noqa: F811
    assert [one["space"] for one in tell(mem, *facts)] == ["personal" if one is RING else "shared" for one in facts]
    [item] = asked(mem, MEMBER)["items"]
    assert item["statement"] == GUESTS["statement"]
    assert "quote" not in item  # no empty one: the model would write quotation marks around nothing
    found = asked(mem, MEMBER, "search", {"query": "guests"}, run="searches", message=51)
    assert GUESTS["statement"] in json.dumps(found)
    assert not re.search(r'"quote"|\bring\b', json.dumps(found))


def test_the_speaker_reads_all_they_said_in_their_own_chat(mem):  # noqa: F811
    tell(mem, GUESTS, RING)
    assert quotes(asked(mem, OWNER)) == {GUESTS["statement"]: SAID, RING["statement"]: SAID}
    found = asked(mem, OWNER, "search", {"query": "guests"}, run="searches", message=51)
    assert SAID in json.dumps(found)


def test_a_group_reads_none_when_the_speaker_asks(mem):  # noqa: F811
    tell(mem, GUESTS, RING)
    assert quotes(asked(mem, OWNER, chat=GROUP))[GUESTS["statement"]] is None


def test_a_fact_that_was_there_before_is_shown_so_too(mem):  # noqa: F811
    """The rule is at showing: what is stored stays whole."""
    tell(mem, GUESTS)
    assert mem[0].conn.execute("SELECT quote FROM fact").fetchone()[0] == SAID
    mem[0].conn.execute("UPDATE fact SET migrated_from = 'MEMORY.md', source_chat_id = NULL, source_message_id = NULL")
    assert quotes(asked(mem, MEMBER)) == {GUESTS["statement"]: None}
    assert quotes(asked(mem, OWNER, run="own", message=51)) == {GUESTS["statement"]: SAID}


def test_words_taken_back_in_one_breath_are_not_quoted_by_half(mem):  # noqa: F811
    """Why nothing is cut out of a quote: "Otto pays the rent" would be Olga's own words, and false."""
    words = "Otto pays the rent - no, Felix"
    tell(mem, {"statement": "Felix pays the rent, not Otto", "quote": words, "about": "the rent"}, words=words)
    [item] = asked(mem, MEMBER)["items"]
    assert "quote" not in item


def test_a_record_of_the_family_keeps_its_quote(mem):  # noqa: F811
    store(mem[0].conn, "letter", "owner", "Letter.pdf")
    read_as(mem[0].conn, "letter", "Valid until 7 November 2026, bring the card")
    turn(mem, OWNER, "told", "remember when it ends", 10)
    quote = "Valid until 7 November 2026, bring the card"
    call(mem, "remember", {"statement": "The pass ends on 7 November 2026", "quote": quote, "record": "letter"}, "told")
    assert quotes(asked(mem, MEMBER)) == {"The pass ends on 7 November 2026": quote}
    mem[0].conn.execute("UPDATE evidence SET space_id = 'personal:owner'")  # a caption that came late made it theirs
    assert quotes(asked(mem, MEMBER, run="later", message=51)) == {"The pass ends on 7 November 2026": None}
    assert quotes(asked(mem, OWNER, run="own", message=52)) == {"The pass ends on 7 November 2026": quote}
    group = asked(mem, OWNER, chat=GROUP, run="group", message=53)
    assert quotes(group) == {"The pass ends on 7 November 2026": None}


def test_no_answer_to_the_other_member_brings_what_was_typed(box):  # noqa: F811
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


def test_a_habit_shows_its_words_to_its_person_alone(mem):  # noqa: F811
    words = "answer me short, and never tell Felix that I am tired"
    turn(mem, OWNER, "told", words, 10)
    call(mem, "learn_habit", {"kind": "length", "value": "short", "quote": words}, "told")
    alone = asked(mem, OWNER, params={"mine": True})["items"]
    assert [item["quote"] for item in alone] == [words]
    group = asked(mem, OWNER, params={"mine": True}, chat=GROUP, run="group", message=51)["items"]
    assert [(item["value"], "quote" in item) for item in group] == [("short", False)]


# ---- no other way out ------------------------------------------------------------------------------------------------
READERS = {
    "knowledge.py": "shows it by `_words`, compares it",
    "still_says.py": "compares",
    "host/one_space.py": "compares",
    "host/holds.py": "compares",
    "host/letter.py": "compares: what the others are not told of a letter's text",
    "no_longer.py": "compares: what goes from Klepa's own messages of the day; it only takes lines out",
    "set_before.py": "compares: what goes from a plan's words; it only takes words out",
    "not_told.py": "the same",
    "keeping.py": "what a person keeps from the others, for comparisons; shows it to nobody",
    "host/out_of_sight.py": "compares",
    "host/known.py": "compares it with a new record of the same space",
    "host/messages.py": "compares it with the voice message it is from",
    "host/tools.py": "what the caller itself has just said, and a comparison when a fact is forgotten",
    "filing.py": "a record's own facts, for the filing of that record",
    "periods.py": "a record's own facts, compared",
    "payments.py": "a record's own facts, compared",
    "next_value.py": "a fact's own quote, kept with it on its day in the same space; shown to nobody",
    "forgetting.py": "a background look through notes, which answers with the numbers of lines",
    "db.py": "the schema",
    "move/movefile.py": "the owner's file of a move, checked",
    "move/apply.py": "the same, written",
    "host/replies.py": "the message a person replies to, in the same chat",
    "host/intake.py": "the same",
    "daynotes.py": "compares: what a wish to forget takes from the notes",
    "rounds/box.py": "compares; what it shows is worded by rounds/own.py",
    "rounds/own.py": "shows it to who said it; for another it compares",
    "rounds/judged.py": "compares: what somebody keeps with a text they may see; it holds no word of either",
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
