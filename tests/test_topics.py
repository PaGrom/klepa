"""Topics (docs/architecture.md: Topics): the family bot's private chats have tabs, and Core talks in its own."""

import aiohttp
import pytest

from helpers import MEMBER, OWNER, STRANGER, TEST_TOKEN
from klepa_core import db
from klepa_core.events import EventLog
from klepa_core.journal import InboundJournal
from klepa_core.telegram.client import BadRequest, BotApi
from klepa_core.topics import CHAT, Topics

NAMES = {CHAT: "Klepa tab"}


@pytest.fixture
async def topics_for(tmp_path):
    async with aiohttp.ClientSession() as session:
        made: list[InboundJournal] = []

        def build(fake_tg, *, journal_name="inbound.db"):
            journal = InboundJournal(tmp_path / journal_name)
            made.append(journal)
            conn = db.connect(tmp_path / "core.db")
            db.migrate(conn)
            events = EventLog(conn)
            api = BotApi(session, fake_tg.url, TEST_TOKEN)
            return Topics(journal.conn, api, NAMES, {OWNER, MEMBER}, events)

        yield build
        for journal in made:
            journal.close()


async def test_topic_mode_is_turned_on_once(fake_tg, topics_for):
    fake_tg.topics_allowed = True
    assert await topics_for(fake_tg).start() is True
    assert fake_tg.settings == [{"has_topics_enabled": True, "allows_users_to_create_topics": False}]
    fake_tg.has_topics_enabled = False  # the owner turned them off in BotFather
    assert await topics_for(fake_tg).start() is False
    assert len(fake_tg.settings) == 1  # not turned on again


async def test_a_members_chat_gets_one_topic(fake_tg, topics_for):
    fake_tg.topics_allowed = True
    topics = topics_for(fake_tg)
    await topics.start()
    first = await topics.thread(OWNER)
    assert first is not None
    assert await topics.thread(OWNER) == first
    assert fake_tg.created_topics == [(OWNER, "Klepa tab")]
    assert topics.purpose_of(OWNER, first) == CHAT
    assert topics.purpose_of(OWNER, first + 1) is None
    assert topics.purpose_of(MEMBER, first) is None


async def test_no_topic_outside_members_or_with_topics_off(fake_tg, topics_for):
    topics = topics_for(fake_tg)  # the fake does not allow topics: getMe says they are off
    assert await topics.start() is False
    assert await topics.thread(OWNER) is None
    fake_tg.topics_allowed = True
    on = topics_for(fake_tg, journal_name="other.db")
    await on.start()
    assert await on.thread(STRANGER) is None
    assert fake_tg.created_topics == []


async def test_a_topic_that_cannot_be_made_is_none(fake_tg, topics_for):
    fake_tg.topics_allowed = True
    topics = topics_for(fake_tg)
    await topics.start()
    fake_tg.fail("createForumTopic", status=403, description="Forbidden: bot was blocked by the user")
    assert await topics.thread(OWNER) is None
    assert await topics.thread(OWNER) is not None  # tried again on the next send


async def test_a_forgotten_topic_is_made_again(fake_tg, topics_for):
    fake_tg.topics_allowed = True
    topics = topics_for(fake_tg)
    await topics.start()
    first = await topics.thread(OWNER)
    topics.forget(OWNER, first)
    assert await topics.thread(OWNER) not in (None, first)


async def test_topic_ids_live_in_the_journal_file(fake_tg, topics_for, tmp_path):
    """A restore swaps core.db for a snapshot, never the journal: the tabs stay known (Review Focus 1)."""
    fake_tg.topics_allowed = True
    topics = topics_for(fake_tg)
    await topics.start()
    thread = await topics.thread(OWNER)
    (tmp_path / "core.db").unlink()
    again = topics_for(fake_tg)
    assert await again.start() is True
    assert again.purpose_of(OWNER, thread) == CHAT
    assert await again.thread(OWNER) == thread


async def family(fake_tg, topics_for):
    """A family BotApi in topic mode: every send asks its Topics for the chat's tab."""
    fake_tg.topics_allowed = True
    topics = topics_for(fake_tg)
    await topics.start()
    topics.api.topics = topics
    return topics.api, topics


async def test_family_sends_go_into_the_chats_topic(fake_tg, topics_for):
    api, topics = await family(fake_tg, topics_for)
    await api.send_message(OWNER, "hello")
    await api.send_document(OWNER, b"%PDF-1", "a.pdf", "application/pdf")
    await api.send_chat_action(OWNER, "typing")
    thread = await topics.thread(OWNER)
    assert fake_tg.sent[-1]["params"]["message_thread_id"] == thread
    assert int(fake_tg.documents[-1]["params"]["message_thread_id"]) == thread
    assert fake_tg.actions[-1]["message_thread_id"] == thread


async def test_an_explicit_thread_wins(fake_tg, topics_for):
    api, topics = await family(fake_tg, topics_for)
    other = await topics.thread(MEMBER)
    fake_tg.topics[other] = OWNER  # a tab of the owner's chat Core was told to use
    await api.send_message(OWNER, "here", thread=other)
    assert fake_tg.sent[-1]["params"]["message_thread_id"] == other


async def test_a_deleted_topic_is_made_again_once(fake_tg, topics_for):
    api, topics = await family(fake_tg, topics_for)
    first = await topics.thread(OWNER)
    fake_tg.topics.pop(first)  # deleted in Telegram
    await api.send_message(OWNER, "again")
    second = fake_tg.sent[-1]["params"]["message_thread_id"]
    assert second != first
    assert topics.purpose_of(OWNER, second) == CHAT
    fake_tg.fail("sendMessage", status=400, description="Bad Request: message thread not found", times=2)
    with pytest.raises(BadRequest):
        await api.send_message(OWNER, "refused twice")
    assert fake_tg.calls.count("sendMessage") == 2 + 2  # two sends before, then exactly one retry


async def test_a_topic_that_cannot_be_made_sends_without_a_thread(fake_tg, topics_for):
    api, _ = await family(fake_tg, topics_for)
    fake_tg.fail("createForumTopic", status=403, description="Forbidden: bot was blocked by the user")
    await api.send_message(OWNER, "no tab")
    assert "message_thread_id" not in fake_tg.sent[-1]["params"]


async def test_a_bot_without_topics_sends_as_before(fake_tg, api):
    fake_tg.topics_allowed = True
    await api.send_message(OWNER, "plain")
    assert "message_thread_id" not in fake_tg.sent[-1]["params"]
