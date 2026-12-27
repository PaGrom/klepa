"""The links of a message, as Telegram marks them (#737), and what of them the journal keeps, and for whom."""

import logging

import pytest

from helpers import MEMBER
from klepa_core.links.sent import links_of
from test_channel_files import ch, facts, picture, quoted_photo, raw_album, raw_updates, runs_now, settled  # noqa: F401  (ch: a fixture)
from test_forwarded_files import several

A, B = "https://example.org/a", "https://example.com/b?x=1"


def marked(text, *links, kind="url", key="text"):
    """A message whose `links` Telegram marked, counted as it counts: in UTF-16."""
    marks, at = [], 0
    for link in links:
        start = text.index(link, at)
        at = start + len(link)
        before = len(text[:start].encode("utf-16-le")) // 2
        marks.append({"type": kind, "offset": before, "length": len(link.encode("utf-16-le")) // 2})
    return {key: text, "entities" if key == "text" else "caption_entities": marks}


def test_the_links_come_in_the_order_of_the_text():
    assert links_of(marked(f"{A} and {B}", A, B)) == [A, B]


def test_telegram_counts_an_emoji_as_two():
    assert links_of(marked(f"\U0001f600 \U0001f468\u200d\U0001f469 {A}!", A)) == [A]


def test_a_link_behind_words_and_one_in_a_caption():
    behind = {"text": "look here", "entities": [{"type": "text_link", "offset": 5, "length": 4, "url": B}]}
    assert links_of(behind) == [B]
    assert links_of(marked(f"see {A}", A, key="caption")) == [A]


def test_three_at_most_and_a_repeat_counts():
    text = f"{A} {A} {B} https://example.net/c"
    assert links_of(marked(text, A, A, B, "https://example.net/c")) == [A, A, B]


@pytest.mark.parametrize("bare", ["example.com", "example.com/x", "example.com/r?u=https://example.org/a"])
def test_an_address_without_a_scheme_gets_one(bare):
    assert links_of(marked(bare, bare)) == [f"https://{bare}"]


def test_a_scheme_in_capitals_is_one():
    assert links_of(marked("HTTPS://example.com/x", "HTTPS://example.com/x")) == ["HTTPS://example.com/x"]


def test_a_bare_name_does_not_count_beside_a_full_address():
    assert links_of(marked(f"See readme.md: {A}", "readme.md", A)) == [A]
    assert links_of(marked(f"example.com/x {A}", "example.com/x", A)) == ["https://example.com/x", A]
    assert links_of(marked(f"a.example b.example c.example {A}", "a.example", "b.example", "c.example", A)) == [A]


@pytest.mark.parametrize("kind", ["mention", "email", "phone_number", "bold", "code"])
def test_nothing_else_is_a_link(kind):
    assert links_of(marked("someone@example.com", "someone@example.com", kind=kind)) == []


@pytest.mark.parametrize(
    "marks",
    [
        None,
        "url",
        [None],
        [{}],
        [{"type": "url"}],
        [{"type": "url", "offset": -1, "length": 5}],
        [{"type": "url", "offset": 0, "length": 10**9}],
        [{"type": "url", "offset": 0, "length": 0}],
        [{"type": "url", "offset": "1", "length": 5}],
        [{"type": "url", "offset": True, "length": 5}],
        [{"type": "url", "offset": 1, "length": 3}],  # cuts the emoji in two
        [{"type": "text_link", "offset": 0, "length": 1, "url": 5}],
        [{"type": "text_link", "offset": 0, "length": 1}],
        [
            {"type": "text_link", "offset": 0, "length": 1, "url": "https://example.org/\ud800"}
        ],  # the journal cannot hold it
    ],
)
def test_what_is_not_as_telegram_sends_it_is_left_out(marks):
    assert links_of({"text": "\U0001f600 example.com", "entities": marks}) == []
    assert links_of({"entities": [{"type": "url", "offset": 0, "length": 3}]}) == []


# --- what the journal keeps ---


@pytest.fixture
def kept(ch):  # noqa: F811
    """Only the member has the entry."""
    ch[0].keeps_links = lambda sender: sender == MEMBER
    return ch


async def test_a_part_has_no_links_of_one_that_comes_in_a_later_dispatch(kept):
    """OpenClaw holds the copies of the whole album: the caption, and its links, are the later part's (#560)."""
    intake, _, journal, inbound, _ = kept
    raw_album(intake, (5000, 9, {"reply_to_message": {"message_id": 3}}), (5001, 10, marked(A, A, key="caption")))
    await intake.dispatch(facts([picture(inbound, 1)], message_id=9, update_id="5000"))
    await intake.dispatch(facts([picture(inbound, 2)], text=A, message_id=10))
    await settled(intake)
    first, second = journaled(journal, 9, 10)
    assert (first["links"], first["answers"], second["links"]) == ([], True, [A])


async def test_a_caption_beside_another_parts_copy_says_nothing(kept):
    """Two captions, and the copy of only one part: the first one's links are not known."""
    intake, _, journal, inbound, _ = kept
    raw_album(intake, (5001, 10, marked(B, B, key="caption")))
    await intake.dispatch(facts([picture(inbound, 1), picture(inbound, 2)], text=f"{A}\n{B}"))
    await settled(intake)
    assert not any("links" in one for one in journaled(journal))


async def test_a_too_large_file_says_nothing(kept):
    intake, _, journal, _, _ = kept
    film = {"video": {"file_id": "f", "file_size": 3 * 1024**3, "file_name": "film.mov"}}
    intake.updates, _ = raw_updates(film | marked(A, A, key="caption"))
    await intake.dispatch(facts([], text=A))
    await settled(intake)
    assert not any("links" in one for one in journaled(journal))


def journaled(journal, *message_ids):
    rows = journal.conn.execute("SELECT update_id FROM inbound_update").fetchall()
    found = {one["message"]["message_id"]: one["message"] for one in (journal.get(row[0]) for row in rows)}
    return [found[one] for one in message_ids] if message_ids else [found[one] for one in sorted(found)]


async def text(intake, raw, said):
    intake.updates = None if raw is None else raw_updates(raw)[0]
    await intake.dispatch(facts([], text=said) | {"media": False})


async def test_a_texts_links_are_kept(kept, caplog):
    caplog.set_level(logging.DEBUG)
    intake, conn, journal, _, _ = kept
    await text(intake, marked(f"see {A}", A), f"see {A}")
    [message] = journaled(journal)
    assert message["links"] == [A]
    assert "answers" not in message
    assert "example.org" not in caplog.text
    assert not conn.execute("SELECT 1 FROM event_log WHERE data LIKE '%example.org%'").fetchall()


async def test_that_there_are_none_is_kept_too(kept):
    await text(kept[0], {"text": "hello"}, "hello")
    assert journaled(kept[2])[0]["links"] == []


async def test_a_message_core_could_not_read_says_nothing_of_its_links(kept):
    await text(kept[0], None, f"see {A}")
    assert "links" not in journaled(kept[2])[0]


async def test_several_forwards_made_one_say_nothing(kept):
    intake, _, journal, _, _ = kept
    first = marked(A, A) | {"message_id": 9, "forward_origin": {"type": "user"}}
    intake.updates = several(u5001=first)
    await intake.dispatch(facts([], text=f"{A}\n{B}") | {"media": False})
    [message] = journaled(journal)
    assert message["as_sent"] is True
    assert "links" not in message


async def test_who_does_not_have_it_has_the_journal_of_before(ch):  # noqa: F811
    intake, _, journal, inbound, _ = ch
    quoted = {"message_id": 3, "text": "x"}
    await text(intake, marked(f"see {A}", A) | {"reply_to_message": quoted}, f"see {A}")
    photo = {"message_id": 11, "photo": [{"file_id": "f"}], "reply_to_message": quoted} | marked(A, A, key="caption")
    intake.updates, _ = raw_updates(photo)
    await intake.dispatch(facts([picture(inbound, 1)], text=A, message_id=11, update_id="5002"))
    await settled(intake)
    plain = {"date": 1797320655, "chat": {"id": MEMBER, "type": "private"}, "from": {"id": MEMBER, "is_bot": False}}
    first, second = journaled(journal)
    assert first == plain | {"message_id": 10, "text": f"see {A}", "reply_to_message": quoted, "as_sent": True}
    assert second.pop("photo")
    assert second == plain | {"message_id": 11, "caption": A, "as_sent": True}


async def test_that_it_answers_another_is_kept(kept):
    intake, _, journal, _, _ = kept
    await text(intake, {"text": "what is it?", "reply_to_message": {"message_id": 3, "text": "x"}}, "what is it?")
    assert journaled(journal)[0]["answers"] is True


async def test_in_a_topic_only_a_real_reply_answers(kept):
    intake, _, journal, _, _ = kept
    topic = {"text": "hi", "message_thread_id": 3, "is_topic_message": True, "reply_to_message": {"message_id": 3}}
    await text(intake, topic, "hi")
    assert "answers" not in journaled(journal)[0]


async def test_a_text_that_answers_a_photo_has_its_links(kept):
    intake, _, journal, inbound, _ = kept
    runs_now(intake)
    photo = {"message_id": 3, "photo": [{"file_id": "q"}]}
    intake.updates, _ = raw_updates(marked(f"like {A}", A) | {"reply_to_message": photo})
    assert await intake.dispatch(facts([quoted_photo(inbound)], text=f"like {A}")) is True
    [message] = journaled(journal)
    assert (message["links"], message["answers"]) == ([A], True)


async def test_a_photos_caption_has_its_links(kept):
    intake, _, journal, inbound, _ = kept
    raw = {"photo": [{"file_id": "f"}], "reply_to_message": {"message_id": 3}} | marked(A, A, key="caption")
    intake.updates, _ = raw_updates(raw)
    await intake.dispatch(facts([picture(inbound, 1)], text=A))
    await settled(intake)
    [message] = journaled(journal)
    assert (message["links"], message["answers"]) == ([A], True)


async def test_an_albums_links_are_on_the_part_that_gets_the_caption(kept):
    intake, _, journal, inbound, _ = kept
    raw_album(intake, (5000, 9, {}), (5001, 10, marked(f"{A} {B}", A, B, key="caption")))
    await intake.dispatch(facts([picture(inbound, 1), picture(inbound, 2)], text=f"{A} {B}"))
    await settled(intake)
    messages = journaled(journal)
    assert [(one.get("caption"), one["links"]) for one in messages] == [(f"{A} {B}", [A, B]), (None, [])]


async def test_an_album_core_could_not_read_says_nothing(kept):
    intake, _, journal, inbound, _ = kept
    await intake.dispatch(facts([picture(inbound, 1), picture(inbound, 2)], text=A))
    await settled(intake)
    assert len(journaled(journal)) == 2
    assert not any("links" in one for one in journaled(journal))


async def test_a_caption_whose_own_copy_is_missing_says_nothing(kept):
    """The caption is another part's, which OpenClaw did not show."""
    intake, _, journal, inbound, _ = kept
    raw_album(intake, (5001, 10, {}))
    await intake.dispatch(facts([picture(inbound, 1), picture(inbound, 2)], text=A))
    await settled(intake)
    assert not any("links" in one for one in journaled(journal))
