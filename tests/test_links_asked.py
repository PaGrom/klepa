"""Which link a number means for the message a turn answers (#737). Not known is not none: where Core could not read the
links of a message, it never takes another link for them."""

import pytest

from helpers import MEMBER, OWNER
from klepa_core.links.asked import AskedLinks
from test_channel_files import ch, facts, picture, raw_album, raw_updates, settled  # noqa: F401  (ch: a fixture)
from test_forwarded_files import several
from test_links_sent import A, B, kept, marked  # noqa: F401  (kept: a fixture)

NOW = 1_800_000_000.0
C, D = "https://example.net/c", "https://example.net/d"
BOT = {"id": 99, "is_bot": True}


@pytest.fixture
def family(kept):  # noqa: F811
    """The member looked at B a minute ago."""
    look(kept[1], B, NOW - 60)
    return kept


def look(conn, address, at, *, person="member", message=None):
    row = conn.execute(
        "INSERT INTO host_message(kind, chat_id, message_id, sender_id, date, created_at) "
        "VALUES ('text', ?, ?, ?, 1, 1)",
        (MEMBER, message or 1, MEMBER if person == "member" else OWNER),
    ).lastrowid
    conn.execute(
        "INSERT INTO link_look(person_id, chat_id, host_message_id, link, address, created_at, ended_at, ending) "
        "VALUES (?, ?, ?, 1, ?, ?, ?, 'ok')",
        (person, MEMBER, row, address, at, at),
    )


async def send(family, raw, said, message_id=10):
    """A text, through the intake; `raw`: Telegram's own copy, None when it could not be read."""
    intake = family[0]
    intake.updates = None if raw is None else raw_updates(raw | {"message_id": message_id})[0]
    sent = facts([], text=said, message_id=message_id, update_id=str(5000 + message_id)) | {"media": False}
    await intake.dispatch(sent)


async def photo(family, raw, message_id=10):
    intake, _, _, inbound, _ = family
    raw = None if raw is None else raw | {"message_id": message_id, "photo": [{"file_id": "f"}]}
    intake.updates = None if raw is None else raw_updates(raw)[0]
    text = {} if raw is None or "caption" not in raw else {"text": raw["caption"]}
    await intake.dispatch(facts([picture(inbound, 1)], message_id=message_id, update_id=str(5000 + message_id), **text))
    await settled(intake)


def join(family, text_id, file_id):
    """As host/files.py joins a text to the files it came with."""
    family[1].execute(
        "UPDATE host_message SET joined_to = (SELECT id FROM host_message WHERE message_id = ?) WHERE message_id = ?",
        (file_id, text_id),
    )


def meant(family, message_id=10, *, person="member", sender=MEMBER, now=NOW):
    _, conn, journal, _, _ = family
    row = conn.execute("SELECT id FROM host_message WHERE message_id = ?", (message_id,)).fetchone()
    return AskedLinks(conn, journal, lambda: now).of(person, sender, MEMBER, row["id"])


# --- the message's own ---


async def test_a_texts_own_links(family):
    await send(family, marked(f"{A} or {C}", A, C), f"{A} or {C}")
    assert meant(family) == [A, C]


async def test_a_forwarded_posts(family):
    await send(family, marked(A, A) | {"forward_origin": {"type": "user"}}, A)
    assert meant(family) == [A]


async def test_a_photos_and_an_albums(family):
    await photo(family, marked(A, A, key="caption"))
    assert meant(family) == [A]
    intake, _, _, inbound, _ = family
    raw_album(intake, (5019, 19, marked(C, C, key="caption")), (5020, 20, {}))
    await intake.dispatch(facts([picture(inbound, 2), picture(inbound, 3)], text=C, message_id=20, update_id="5020"))
    await settled(intake)
    assert meant(family, 20) == [C]


@pytest.mark.parametrize(("text_id", "order"), [(9, [C, A]), (11, [A, C])])
async def test_a_text_that_came_with_a_photo_counts_where_it_was_sent(family, text_id, order):
    """Whichever row is older."""
    await send(family, marked(C, C), C, message_id=text_id)
    await photo(family, marked(A, A, key="caption"))
    join(family, text_id, 10)
    assert meant(family) == order


async def test_three_at_most_of_all(family):
    await photo(family, marked(f"{A} {C}", A, C, key="caption"))
    await send(family, marked(f"{D} {B}", D, B), f"{D} {B}", message_id=11)
    join(family, 11, 10)
    assert meant(family) == [A, C, D]


async def test_its_own_go_before_those_of_the_message_it_answers(family):
    quoted = marked(C, C) | {"message_id": 3, "from": {"id": MEMBER}}
    await send(family, marked(A, A) | {"reply_to_message": quoted}, A)
    assert meant(family) == [A]


# --- of the message it answers ---


@pytest.mark.parametrize("how", ["with its links", "before the entry", "not at all"])
async def test_a_reply_to_their_own_message(family, how):
    if how != "not at all":
        family[0].keeps_links = lambda sender: how == "with its links"
        await send(family, marked(A, A), A, message_id=3)
        family[0].keeps_links = lambda sender: True
    quoted = marked(A, A) | {"message_id": 3, "from": {"id": MEMBER}}
    await send(family, {"text": "what is it?", "reply_to_message": quoted}, "what is it?")
    assert meant(family) == [A]


async def test_a_reply_to_a_message_they_changed_since(family):
    """The person sees it as it is now, and Core's journal has it as it was."""
    await send(family, marked(A, A), A, message_id=3)
    for now, links in ((marked(C, C), [C]), ({"text": "never mind"}, [])):
        quoted = now | {"message_id": 3, "from": {"id": MEMBER}}
        await send(
            family, {"text": "what is it?", "reply_to_message": quoted}, "what is it?", message_id=10 + len(links)
        )
        assert meant(family, 10 + len(links)) == links


async def test_a_reply_to_their_own_photo(family):
    """Of an album Telegram may show a part without the words: the journal has them."""
    await photo(family, marked(A, A, key="caption"), message_id=3)
    quoted = {"message_id": 3, "from": {"id": MEMBER}}
    await send(family, {"text": "what is it?", "reply_to_message": quoted}, "what is it?")
    assert meant(family) == [A]


# --- the last look ---


async def test_a_plain_question_means_the_last_look_for_an_hour(family):
    await send(family, {"text": "how much is it?"}, "how much is it?")
    assert meant(family) == [B]
    assert meant(family, now=NOW - 60 + 3599) == [B]
    assert meant(family, now=NOW - 60 + 3601) == []
    look(family[1], D, NOW - 5, person="owner", message=2)
    assert meant(family) == [B]
    look(family[1], C, NOW - 3, message=3)
    assert meant(family) == [C]


async def test_a_plain_message_in_a_topic_answers_nothing(family):
    topic = {
        "text": "how much?",
        "message_thread_id": 3,
        "is_topic_message": True,
        "reply_to_message": {"message_id": 3},
    }
    await send(family, topic, "how much?")
    assert meant(family) == [B]


async def test_a_photo_without_a_link_may_ask_about_the_last_one(family):
    await photo(family, {"caption": "like this one?"})
    assert meant(family) == [B]


@pytest.mark.parametrize(("raw", "still"), [(marked(C, C), []), (None, []), ({"text": "thanks"}, [B])])
async def test_a_link_sent_since_the_last_look_is_what_they_mean(family, raw, still):
    """It was refused, or not asked about, or Core could not read the message: B is not it any more."""
    await send(family, raw, "some words", message_id=9)
    await send(family, {"text": "how much is it?"}, "how much is it?")
    assert meant(family) == still


async def test_a_photo_sent_before_the_question_whose_row_is_younger(family):
    await send(family, {"text": "how much is it?"}, "how much is it?")
    await photo(family, marked(C, C, key="caption"), message_id=9)
    assert meant(family) == []


async def test_a_photo_that_waits_for_its_turn_yet(family):
    await photo(family, marked(C, C, key="caption"), message_id=9)
    family[1].execute("DELETE FROM host_message_item")
    family[1].execute("DELETE FROM host_message WHERE message_id = 9")
    await send(family, {"text": "how much is it?"}, "how much is it?")
    assert meant(family) == []


async def test_a_text_sent_after_the_photo_looked_at_whose_row_is_older(family):
    await send(family, marked(C, C), C, message_id=6)
    await photo(family, marked(A, A, key="caption"), message_id=5)
    row = family[1].execute("SELECT id FROM host_message WHERE message_id = 5").fetchone()[0]
    family[1].execute(
        "INSERT INTO link_look(person_id, chat_id, host_message_id, link, address, created_at) "
        "VALUES ('member', ?, ?, 1, ?, ?)",
        (MEMBER, row, A, NOW - 5),
    )
    await send(family, {"text": "how much is it?"}, "how much is it?")
    assert meant(family) == []


async def test_a_link_sent_after_the_question_does_not_change_what_was_asked(family):
    await send(family, {"text": "how much is it?"}, "how much is it?")
    await send(family, marked(C, C), C, message_id=11)
    assert meant(family) == [B]


async def test_a_press_since_the_last_look_changes_nothing(family):
    a_press(family, 9)
    await send(family, {"text": "how much is it?"}, "how much is it?")
    assert meant(family) == [B]


async def test_a_text_that_came_with_the_message_looked_at_is_no_newer_one(family):
    await photo(family, marked(C, C, key="caption"), message_id=5)
    await send(family, marked(D, D), D, message_id=6)
    join(family, 6, 5)
    row = family[1].execute("SELECT id FROM host_message WHERE message_id = 5").fetchone()[0]
    family[1].execute(
        "INSERT INTO link_look(person_id, chat_id, host_message_id, link, address, created_at) "
        "VALUES ('member', ?, ?, 1, ?, ?)",
        (MEMBER, row, C, NOW - 5),
    )
    await send(family, {"text": "how much is it?"}, "how much is it?")
    assert meant(family) == [C]


# --- not known: never B ---


async def test_a_message_core_could_not_read(family):
    await send(family, None, A)
    assert meant(family) == []


async def test_a_photo_core_could_not_read_makes_every_number_doubtful(family):
    await photo(family, None)
    await send(family, marked(A, A), A, message_id=11)
    join(family, 11, 10)
    assert meant(family) == []


async def test_several_forwards_made_one(family):
    family[0].updates = several(u5010=marked(A, A) | {"message_id": 9, "forward_origin": {"type": "user"}})
    await family[0].dispatch(facts([], text=f"{A}\n{C}", update_id="5010") | {"media": False})
    assert meant(family) == []


def a_press(family, message_id):
    _, conn, journal, _, _ = family
    press = {"id": "p", "data": "x", "from": {"id": MEMBER}, "message": {"message_id": 5, "links": [A]}}
    journal.append_batch([{"update_id": 7, "callback_query": press}], "t")
    conn.execute(
        "INSERT INTO host_message(source_update_id, kind, chat_id, message_id, sender_id, date, created_at) "
        "VALUES (7, 'text', ?, ?, ?, 1, 1)",
        (MEMBER, message_id, MEMBER),
    )


async def test_a_press(family):
    a_press(family, 10)
    assert meant(family) == []


async def test_a_photo_that_answers_something(family):
    await photo(family, {"reply_to_message": {"message_id": 3}})
    assert meant(family) == []


async def test_a_reply_to_klepas_message_never_lends_its_links(family):
    quoted = marked(A, A) | {"message_id": 3, "from": BOT}
    await send(family, {"text": "and this?", "reply_to_message": quoted}, "and this?")
    assert meant(family) == []


async def test_a_reply_to_their_own_message_with_no_link(family):
    quoted = {"message_id": 3, "from": {"id": MEMBER}, "text": "hello"}
    await send(family, {"text": "and this?", "reply_to_message": quoted}, "and this?")
    assert meant(family) == []


async def test_a_reply_to_another_chat(family):
    await send(family, {"text": "and this?", "external_reply": {"origin": {}}}, "and this?")
    assert meant(family) == []


async def test_a_row_of_somebody_else(family):
    await send(family, marked(A, A), A)
    assert meant(family, person="owner", sender=OWNER) == []
