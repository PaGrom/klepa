"""What a tool's text leaves out, for Core says it anyway when it matters: each such rule is held where it is said. The
texts are in every turn of every person and have a budget (`modules/budget.py`); a rule goes back into one only
when the model is seen to need it before its first call."""

import re

import pytest

from klepa_core.host import tools
from klepa_core.host.instruction import extractor_instruction, instruction
from klepa_core.host.pictures import TURN_PICTURES
from klepa_core.host.served import Draft, _draft
from klepa_core.host.tools import TEXT_NOTES, TOOLS

TEXTS = {tool.name: str(tool.spec()) for tool in TOOLS}


def mark(**more):
    return _draft(Draft(**{"id": 7, "records": ("a", "b"), "revision": 3, "made": True, "waits": True,
                           "state": "open", "closed": None, "previous": None} | more))  # fmt: skip


@pytest.mark.parametrize(
    "rule",
    [
        "Look at the pages with klepa__view_draft",
        "strips to read their tops and bottoms",
        "a short title naming the document by what it is",
        "how a text runs on, headings, signatures, page numbers",
        "each page once, leaving a photo out only when it shows the same page as another",
        "when unsure, keep both, and keep the order they came in",
        "say which photos you left out",
        "a page is missing",
        "pass not_a_document with revision 3 instead, and none is made",
        "If no two are pages of one paper and the person does not ask for a PDF",  # #1043: a poster and a card
        "a PDF. When unsure whether they are one paper, make the PDF",
    ],
)
def test_the_mark_of_a_draft_says_what_to_do_with_it(rule):
    assert rule in mark()
    assert "do with it what Core's mark says" in TEXTS["make_pdf"]


def test_make_pdf_still_says_how_to_change_one():
    """Asked for later, with no mark beside the message."""
    for rule in ("call this with the draft", "numbered after the draft's pages", "Never show the draft's id",
                 "split the pages into two drafts", "No two are pages of one paper",
                 "when unsure, make the PDF"):  # fmt: skip
        assert rule in TEXTS["make_pdf"].replace("\\'", "'")


@pytest.mark.parametrize("tool", TOOLS, ids=lambda tool: tool.name)
def test_a_tools_text_is_whole_sentences(tool):
    """It is joined of many strings, and one cut out left half a sentence glued to the last."""
    assert re.search(r"[.;,):][A-Za-z]", tool.description.replace("e.g.", "")) is None
    assert tool.description.endswith((".", ")", "?"))


def test_view_page_says_how_many_pictures_a_turn_may_have():
    """All looks go in one step, so the model has to choose them before the refusal could tell it."""
    assert f"At most {TURN_PICTURES} pictures a turn" in TEXTS["view_page"]


def test_each_state_of_a_text_is_explained_in_the_answer():
    states = {*tools._TEXT_STATUS.values(), "waiting", "none", "being_read", "picture"} - {"read"}
    assert states | {"pages"} == set(TEXT_NOTES)


def test_what_is_worth_remembering_stands_in_the_instructions():
    """A person's turn and an extraction each have it in their own; the tool said it a second time."""
    assert "deadlines, numbers, addresses, who is who, decisions" in instruction("en")
    assert "On a conflict, ask which is right" in instruction("en")
    assert "document and account numbers, names and who is who, addresses, decisions" in extractor_instruction("en")
    assert "at most 300 characters" in extractor_instruction("en")
