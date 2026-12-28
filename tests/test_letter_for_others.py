"""#1108: Nora keeps something of the family's letter to herself. Felix reads the letter through Klepa: by every way its
words go into a turn, without what she keeps, and with all the rest."""

import asyncio
import json
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

import klepa_core
from helpers import MEMBER, OWNER
from klepa_core import held
from klepa_core.merge import reindex
from klepa_core.not_told import NOT_TOLD
from test_every_door import DAY, GUESTS, IN_OTHER_WORDS, KEPT, TEXT, Person, the_family_knows
from test_memory_tools import call, mem, read_as, store, turn  # noqa: F401  (mem is a fixture)
from test_reader import extraction_run
from test_whose_words import GROUP, asked

LEFT = f"The guests come on 14 March. {NOT_TOLD} The heating is serviced in May."


@pytest.fixture
def nora(mem):  # noqa: F811
    return Person(mem, KEPT | DAY)


def reads(stand, record="letter", who=MEMBER, chat=None, run="asks", **params):
    return asked(stand, who, "get", {"id": record} | params, chat=chat, run=run, message=70)


@pytest.mark.parametrize("steps", [
    ["keep letter"], ["keep letter", "forget"], ["keep message", "keep letter"], ["keep letter", "forget", "undo"],
])  # fmt: skip
def test_another_member_is_given_the_letter_without_it(mem, nora, steps):  # noqa: F811
    for step in steps:
        nora.do(step)
    page = reads(mem)
    assert page["text"] == LEFT
    assert "a member keeps something" in page["not_told"]
    assert not any(name in json.dumps(page["not_told"]) for name in ("Nora", "operation"))


@pytest.mark.parametrize("steps", [[], ["keep card"], ["keep message"], ["keep letter", "open"], ["caution message"]])
def test_a_letter_of_which_nothing_is_kept_is_told_as_it_is(mem, nora, steps):  # noqa: F811
    for step in steps:
        nora.do(step)
    page = reads(mem)
    assert (page["text"], "not_told" in page) == (TEXT, False)


def test_who_keeps_it_reads_all_of_it(mem, nora):  # noqa: F811
    nora.do("keep letter")
    assert reads(mem, who=OWNER)["text"] == TEXT


def test_in_a_group_everybody_reads(mem, nora):  # noqa: F811
    nora.do("keep letter")
    assert reads(mem, who=OWNER, chat=GROUP)["text"] == LEFT


def test_what_the_family_knows_is_told(mem, nora):  # noqa: F811
    nora.do("keep letter")
    turn(mem, MEMBER, "told", KEPT["quote"], 60)
    done = call(mem, "remember", nora.fact | {"message": 60}, "told")
    assert done["space"] == "shared"
    assert reads(mem)["text"] == TEXT


def test_who_keeps_the_same_reads_it(mem, nora):  # noqa: F811
    nora.do("keep letter")
    turn(mem, MEMBER, "his", KEPT["quote"], 60)
    call(mem, "remember", nora.fact | {"message": 60, "private": True}, "his")
    assert reads(mem)["text"] == TEXT


@pytest.mark.parametrize(("sent", "text"), [("2020-01-01T10:00:00Z", TEXT), ("2099-01-01T10:00:00Z", TEXT)])
def test_who_sent_the_letter_in_reads_it(mem, nora, sent, text):  # noqa: F811
    """At any time: they have it."""
    nora.do("keep letter")
    arrives(mem, "member", sent)
    assert reads(mem)["text"] == text


@pytest.mark.parametrize(("sent", "text"), [("2020-01-01T10:00:00Z", TEXT), ("2099-01-01T10:00:00Z", LEFT)])
def test_given_to_the_family_by_another_it_is_told_only_if_that_was_before(mem, nora, sent, text):  # noqa: F811
    nora.do("keep letter")
    arrives(mem, "olga", sent)
    assert reads(mem)["text"] == text


def arrives(stand, who, at):
    stand[0].conn.execute(
        "INSERT INTO arrival(ingest_key, evidence_id, received_at, authenticated_subject) VALUES (?, 'letter', ?, ?)",
        (f"again-{who}", at, who),
    )


@pytest.mark.parametrize("made_of", [("copy", "letter"), ("letter", "copy")])
def test_what_was_cut_out_of_it_tells_it_neither(mem, nora, made_of):  # noqa: F811
    conn = mem[0].conn
    store(conn, "copy", "owner", "copy.pdf", path="copy.pdf")
    read_as(conn, "copy", "Page 3 of the letter. Your operation is on 14 March at nine. Bring your card.")
    conn.execute("UPDATE evidence SET derived_from = ? WHERE id = ?", (json.dumps([made_of[1]]), made_of[0]))
    nora.do("keep letter")
    assert reads(mem, "copy")["text"] == f"Page 3 of the letter. {NOT_TOLD} Bring your card."


def test_read_anew_in_other_words_the_page_is_not_given(mem, nora):  # noqa: F811
    nora.do("keep letter")
    mem[0].conn.execute("UPDATE evidence_text SET text = 'Something else' WHERE evidence_id = 'letter'")
    page = reads(mem)
    assert (page["text"], "not_told" in page) == ("", True)


def test_a_long_page_is_cut_before_it_is_shortened(mem, nora):  # noqa: F811
    from klepa_core.host.tools import GET_CHARS

    before = "x" * (GET_CHARS - 20)
    mem[0].conn.execute("UPDATE evidence_text SET text = ? WHERE evidence_id = 'letter'", (f"{before}\n{TEXT}",))
    nora.do("keep letter")
    mem[0].conn.execute(
        "UPDATE evidence_text SET text = ? WHERE evidence_id = 'letter'", (f"{before}\n{KEPT['quote']}. Bye",)
    )
    assert "operation" not in reads(mem)["text"]
    assert "I have" not in reads(mem, run="again")["text"]


@pytest.mark.parametrize(("label", "shown"), [("The clinic", "The clinic"), ("Clinic, my operation", NOT_TOLD)])
def test_its_name_caption_and_label_say_it_neither(mem, nora, label, shown):  # noqa: F811
    conn = mem[0].conn
    conn.execute("UPDATE evidence SET original_name = 'operation.pdf', caption = 'My operation', label = ? "
                 "WHERE id = 'letter'", (label,))  # fmt: skip
    arrives(mem, "owner", "2026-10-05T10:00:00Z")
    conn.execute("UPDATE arrival SET caption = 'about the operation'")
    conn.execute("INSERT INTO arrival(ingest_key, evidence_id, received_at, authenticated_subject) "
                 "VALUES ('one-more', 'letter', '2026-10-06T10:00:00Z', 'owner')")  # fmt: skip
    reindex(conn, "letter")
    nora.do("keep letter")
    page = reads(mem)
    assert (page["name"], page["caption"], page["label"]) == (NOT_TOLD, NOT_TOLD, shown)
    assert [one["caption"] for one in page["arrivals"]] == [NOT_TOLD, None]
    [hit] = asked(mem, MEMBER, "search", {"query": "clinic"}, run="s", message=71)["results"]
    assert (hit["name"], hit["caption"], hit["label"]) == (NOT_TOLD, NOT_TOLD, shown)


@pytest.mark.parametrize(("who", "query", "told"), [
    (MEMBER, "operation", False), (OWNER, "operation", True), (MEMBER, "heating", True),
])  # fmt: skip
def test_a_search_finds_the_letter_and_shows_only_what_is_told(mem, nora, who, query, told):  # noqa: F811
    reindex(mem[0].conn, "letter")
    nora.do("keep letter")
    hits = asked(mem, who, "search", {"query": query}, run="s", message=71)["results"]
    [hit] = [one for one in hits if one["id"] == "letter"]
    if told:
        assert query in hit["snippet"]
        assert "not_told" not in hit
    if who == MEMBER:
        assert "operation" not in hit["snippet"]
    if not told:
        assert "a member keeps something" in hit["not_told"]


class Pictures:
    def withheld(self, row, person):
        return False

    def check(self, run):
        pass

    async def page(self, *_):
        return b"picture"

    def record(self, *_):
        pass


def looks(stand, who=MEMBER, run="looks", message=72, **params):
    stand[0].pictures = Pictures()
    turn(stand, who, run, "show me", message)
    done = call(stand, "view_page", {"id": "letter"} | params, run)
    return asyncio.run(done) if asyncio.iscoroutine(done) else done


def test_the_picture_of_the_page_is_not_looked_at_for_the_others(mem, nora):  # noqa: F811
    conn = mem[0].conn
    assert looks(mem, run="before").data == b"picture"
    nora.do("keep letter")
    with pytest.raises(Exception, match="not looked at here"):
        looks(mem)
    assert looks(mem, OWNER, "hers", 73).data == b"picture"
    conn.execute("DELETE FROM evidence_text WHERE evidence_id = 'letter'")  # not read yet: nobody knows what it says
    with pytest.raises(Exception, match="not looked at here"):
        looks(mem, run="unread", message=74)


def test_a_keeping_without_words_closes_the_letter(mem, nora):  # noqa: F811
    """As a restore leaves it, where the words are lost."""
    nora.do("keep letter")
    mem[0].conn.execute("UPDATE keeping_said SET statement = NULL, quote = NULL")
    page = reads(mem)
    assert (page["text"], page["name"], "not_told" in page) == ("", NOT_TOLD, True)


def test_its_own_reading_and_its_extraction_see_all_of_it(mem, nora):  # noqa: F811
    from klepa_core.host.tools import _page_shown

    nora.do("keep letter")
    box = mem[0]
    box.members = {}
    reader = SimpleNamespace(person_id="member", chat_id=MEMBER, reading=("letter", 1), arrange=None)
    _page_shown(box, reader, "letter", 1)


READERS = {
    "host/tools.py": "`_page_text` for klepa__get, a search's words and the picture; send_original's transcript: all "
    "through `_letter_for`. `remember` and the reading's own writes compare",
    "host/queue.py": "the beginning of a file for the person who has just sent it: they have it",
    "host/reader.py": "whether a page was read",
    "host/extraction.py": "Core's own reading of the letter: what it remembers goes through `holds`",
    "host/arrange.py": "which photos make one document: it answers with their order",
    "host/cut.py": "copies pages into the cut PDF, a relative of the letter",
    "host/messages.py": "the person's own voice message, compared",
    "host/out_of_sight.py": "compares",
    "still_says.py": "compares",
    "notices.py": "compares",
    "periods.py": "compares",
    "workflows.py": "whether there is a text",
    "next_value.py": "the page a fact is from, for the same fact on its day, in the same space; shown to nobody",
    "search.py": "the index; `host/tools.py` looks at the words before they are shown",
    "evidence.py": "the page of a photo, for the PDF made of it",
    "modules/bills.py": "compares: the question to the person whose mail it came in names the sum and the day "
    "only when the bill has them",
    "merge.py": "the index, and two records made one",
    "retention.py": "whether there is a text",
    "restore.py": "the text put back",
    "cards.py": "the record's card in the archive, for the restore",
    "selfcheck.py": "a record of its own",
    "gatekeeper/attachments.py": "whether a page was read",
    "gatekeeper/drafts.py": "whether a page was read",
    "importer.py": "writes it",
    "processing/jobs.py": "writes it",
    "db.py": "the schema",
}


def test_whoever_reads_a_letters_text_is_known():
    """A new reader has to say here who is told of it."""
    root = Path(klepa_core.__file__).parent
    reads = re.compile(r"\b(?:FROM|JOIN|INTO|UPDATE) evidence_(?:text|fts)\b")
    found = {str(path.relative_to(root)) for path in root.rglob("*.py") if reads.search(path.read_text())}
    assert found - set(READERS) == set()
    ways = (root / "host/tools.py").read_text().count("_letter_for(")
    assert ways == 9  # its own line, the six ways out, and `remember` twice (#1120)


def takes(stand, fact, record="letter", who=MEMBER, run="takes", message=80):
    turn(stand, who, run, "what is in the letter?", message)
    return call(stand, "remember", fact | {"record": record}, run)


@pytest.mark.parametrize("steps", [["keep letter"], ["keep letter", "forget"]])
@pytest.mark.parametrize("again", [{}, IN_OTHER_WORDS], ids=["same", "other"])
def test_another_members_turn_takes_it_from_the_letter_neither(mem, nora, steps, again):  # noqa: F811
    """Read to them before it was kept, or said by the file they opened."""
    for step in steps:
        nora.do(step)
    done = takes(mem, nora.fact | again)
    assert (done["status"], "fact" in done) == ("withheld", False)
    assert not any(word in json.dumps(done) for word in ("Nora", "operation"))
    assert takes(mem, GUESTS, run="guests", message=81)["space"] == "shared"
    assert the_family_knows(mem) == {GUESTS["statement"]}


def test_what_they_say_themselves_is_their_word(mem, nora):  # noqa: F811
    nora.do("keep letter")
    turn(mem, MEMBER, "says", KEPT["quote"], 82)
    assert call(mem, "remember", nora.fact | {"message": 82}, "says")["space"] == "shared"


@pytest.mark.parametrize("how", ["reading", "turn"])
def test_a_copy_of_the_letter_is_held_like_it(mem, nora, how):  # noqa: F811
    conn = mem[0].conn
    store(conn, "copy", "owner", "copy.pdf", path="copy.pdf")
    read_as(conn, "copy", TEXT)
    conn.execute("""UPDATE evidence SET derived_from = '["letter"]' WHERE id = 'copy'""")
    nora.do("keep letter")
    if how == "reading":
        extraction_run(conn, "copy", "shared", run_id="ext-c", text_hash="c")
        call(mem, "remember", nora.fact | IN_OTHER_WORDS | {"record": "copy"}, run_id="ext-c")
    else:
        nora.says("what is in the copy?", "remember", nora.fact | {"record": "copy"})
    assert the_family_knows(mem) == set()


@pytest.mark.parametrize("steps", [["keep letter"], ["keep letter", "forget"]])
def test_a_fact_of_that_sentence_is_shown_without_it(mem, nora, steps):  # noqa: F811
    """Forgotten is not told to the others either."""
    words = TEXT.partition("14 March. ")[2]
    heating = {"statement": "The heating is serviced in May", "quote": words, "about": "heating"}
    takes(mem, heating, who=OWNER)
    for step in steps:
        nora.do(step)
    box, now = mem[0], mem[0].clock()
    box.knowledge.clock = lambda: now + held.SECONDS + 1  # till then they are asked whether the others may know it
    [fact] = asked(mem, MEMBER, params={"about": "heating"}, run="recalls", message=83)["items"]
    assert (fact["statement"], "quote" in fact) == (heating["statement"], False)


@pytest.mark.parametrize("quote", ["14 March", "I have an operation"])
def test_a_note_of_their_own_with_a_part_of_it_opens_nothing(mem, nora, quote):  # noqa: F811
    nora.do("keep letter")
    turn(mem, MEMBER, "his", quote, 60)
    note = {"statement": f"Felix notes: {quote}", "quote": quote, "private": True, "message": 60}
    assert call(mem, "remember", note, "his")["space"] == "personal"
    assert reads(mem)["text"] == LEFT


def test_the_module_can_be_the_first_that_is_loaded():
    done = subprocess.run([sys.executable, "-c", "import klepa_core.host.letter"], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_a_record_with_a_broken_list_of_sources_closes_no_other(mem, nora):  # noqa: F811
    nora.do("keep letter")
    mem[0].conn.execute("UPDATE evidence SET derived_from = 'x' WHERE id = 'card'")
    assert reads(mem)["text"] == LEFT


@pytest.mark.parametrize(("who", "name"), [(MEMBER, NOT_TOLD), (OWNER, "operation.pdf")])
def test_the_file_is_sent_and_its_name_is_not_said(mem, nora, tmp_path, who, name):  # noqa: F811
    nora.do("keep letter")
    box, sent = mem[0], []
    box.incoming_dir = tmp_path
    (tmp_path / "letter.pdf").write_bytes(b"%PDF")
    box.conn.execute("UPDATE evidence SET original_name = 'operation.pdf' WHERE id = 'letter'")
    box.outbox = SimpleNamespace(enqueue_document=lambda key, chat, document, **_: sent.append(document["name"]))
    assert asked(mem, who, "send_original", {"id": "letter"}, run="sends", message=84) == {"sent": True, "name": name}
    assert sent == ["operation.pdf"]


def test_pages_cut_out_of_a_pdf_made_of_it_tell_it_neither(mem, nora):  # noqa: F811
    conn = mem[0].conn
    for name, source in (("pdf", "letter"), ("cut", "pdf")):
        store(conn, name, "owner", f"{name}.pdf", path=f"{name}.pdf")
        conn.execute("UPDATE evidence SET derived_from = ? WHERE id = ?", (json.dumps([source]), name))
    read_as(conn, "cut", TEXT)
    nora.do("keep letter")
    assert reads(mem, "cut")["text"] == LEFT


def test_who_has_the_whole_sentence_in_a_note_of_their_own_reads_it(mem, nora):  # noqa: F811
    nora.do("keep letter")
    turn(mem, MEMBER, "his", KEPT["quote"], 60)
    note = {"statement": "Felix wrote this down", "quote": KEPT["quote"], "private": True, "message": 60}
    assert call(mem, "remember", note, "his")["space"] == "personal"
    assert reads(mem)["text"] == TEXT


def test_what_the_family_knows_of_the_letter_gives_nothing_away(mem, nora):  # noqa: F811
    """The room is kept, and the family knows of the visit: "dentist" alone tells nothing new."""
    visit, room, card = (
        "Your visit to the dentist is on 3 May.",
        "In room 12 the dentist sees you.",
        "Bring your card to the dentist.",
    )
    mem[0].conn.execute("UPDATE evidence_text SET text = ? WHERE evidence_id = 'letter'", (f"{visit} {room} {card}",))
    known = {"statement": "The visit to the dentist is on 3 May", "quote": visit}
    assert takes(mem, known, who=OWNER)["space"] == "shared"
    kept = {"statement": "The dentist is in room 12", "quote": room, "record": "letter", "private": True}
    nora.says("the room is only for me", "remember", kept)
    assert reads(mem)["text"] == f"{visit} {NOT_TOLD} {card}"


def second_page(conn, text):
    conn.execute("UPDATE job SET pages = 2 WHERE evidence_id = 'letter'")
    if text:
        conn.execute(
            "INSERT INTO evidence_text(evidence_id, page, text, extractor, created_at) "
            "VALUES ('letter', 2, ?, 'test', 'now')",
            (text,),
        )


def test_another_page_of_the_letter_is_told(mem, nora):  # noqa: F811
    second_page(mem[0].conn, "Parking is behind the house. Your operation takes an hour.")
    nora.do("keep letter")
    assert reads(mem, page=2)["text"] == f"Parking is behind the house. {NOT_TOLD}"


@pytest.mark.parametrize(("text", "seen"), [("Parking is behind the house.", True), ("", False)])
def test_the_picture_of_another_page_is_looked_at_once_it_is_read(mem, nora, text, seen):  # noqa: F811
    second_page(mem[0].conn, text)
    nora.do("keep letter")
    if seen:
        assert looks(mem, page=2).data == b"picture"
    else:
        with pytest.raises(Exception, match="not looked at here"):
            looks(mem, page=2)


def test_kept_in_the_message_the_letter_came_with_it_is_not_told_either(mem, nora):  # noqa: F811
    mem[0].conn.execute("UPDATE evidence SET chat_id = ?, message_id = 12 WHERE id = 'letter'", (OWNER,))
    nora.do("keep message")
    assert reads(mem)["text"] == LEFT


def test_kept_once_more_it_counts_from_the_first_time(mem, nora):  # noqa: F811
    """Olga sent the letter in too, after Nora had kept it and before she did so again."""
    conn = mem[0].conn
    for day, others in ((10, {}), (20, IN_OTHER_WORDS)):
        nora.fact |= others
        nora.do("keep letter")
        at = datetime(2027, 1, day, tzinfo=UTC).timestamp()
        conn.execute("UPDATE keeping_said SET at = ? WHERE statement = ?", (at, nora.fact["statement"]))
    assert conn.execute("SELECT COUNT(*) FROM keeping_said").fetchone()[0] == 2
    arrives(mem, "olga", "2027-01-15T10:00:00Z")
    assert reads(mem)["text"] == LEFT
