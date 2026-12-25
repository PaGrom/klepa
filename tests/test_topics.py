"""Topics (docs/architecture.md: Topics): the family bot's private chats have tabs, and Core talks in its own."""

import asyncio

import aiohttp
import pytest

from channelcore import channel_run_until, model_turns
from helpers import MEMBER, OWNER, STRANGER, TEST_TOKEN, query
from klepa_core import db
from klepa_core.alerts import Alerts
from klepa_core.events import EventLog
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.journal import InboundJournal
from klepa_core.locale import load_locale
from klepa_core.telegram.client import BadRequest, BotApi, NotSent
from klepa_core.topics import CHAT, SERVICE, Topics, kept_thread

NAMES = {CHAT: "Klepa tab"}


@pytest.fixture
async def topics_for(tmp_path):
    async with aiohttp.ClientSession() as session:
        made: list[InboundJournal] = []

        def build(fake_tg, *, journal_name="inbound.db", tabbed=None):
            journal = InboundJournal(tmp_path / journal_name)
            made.append(journal)
            conn = db.connect(tmp_path / "core.db")
            db.migrate(conn)
            events = EventLog(conn)
            api = BotApi(session, fake_tg.url, TEST_TOKEN)
            return Topics(journal.conn, api, dict(NAMES), {OWNER, MEMBER}, events, tabbed=tabbed)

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


async def test_only_tabbed_chats_get_a_tab(fake_tg, topics_for):
    fake_tg.topics_allowed = True
    topics = topics_for(fake_tg, tabbed={OWNER})
    assert isinstance(await topics.thread(OWNER), int)
    assert await topics.thread(MEMBER) is None
    assert [chat for chat, _ in fake_tg.created_topics] == [OWNER]


async def test_an_old_tab_in_an_untabbed_chat_is_no_longer_used(fake_tg, topics_for):
    fake_tg.topics_allowed = True
    assert isinstance(await topics_for(fake_tg).thread(MEMBER), int)  # made under the rule before
    assert await topics_for(fake_tg, tabbed={OWNER}).thread(MEMBER) is None


async def test_no_topic_outside_members_or_with_topics_off(fake_tg, topics_for):
    fake_tg.topics_allowed = False  # getMe says they are off
    topics = topics_for(fake_tg)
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


async def test_a_refused_tab_is_told_and_the_send_goes_without_one(fake_tg, topics_for):
    """#229: a tab Telegram would not make was only logged."""
    api, topics = await family(fake_tg, topics_for)
    told: list[str] = []
    topics.on_refused = told.append
    fake_tg.fail("createForumTopic", status=400, description="Bad Request: not enough rights to create a topic")
    await api.send_message(OWNER, "no tab")
    assert "message_thread_id" not in fake_tg.sent[-1]["params"]
    assert told == ["tab"]


@pytest.mark.parametrize(
    ("status", "description"),
    [
        (400, "Bad Request: chat not found"),
        (400, "Bad Request: PEER_ID_INVALID"),
        (403, "Forbidden: bot was blocked by the user"),
    ],
)
async def test_a_chat_the_bot_cannot_write_to_is_no_refused_tab(fake_tg, topics_for, status, description):
    """Not started yet, or blocked: nothing is wrong with the tabs, and the send's own answer says it."""
    api, topics = await family(fake_tg, topics_for)
    told: list[str] = []
    topics.on_refused = told.append
    fake_tg.fail("createForumTopic", status=status, description=description)
    await api.send_message(OWNER, "hello")
    assert told == []


async def test_a_tab_told_to_wait_holds_the_send_instead_of_dropping_it_outside(fake_tg, topics_for, core_db):
    """#229: one 429 on the tab sent that message to the chat's All."""
    _, conn, _ = core_db
    api, topics = await family(fake_tg, topics_for)
    now = [1000.0]
    topics.clock = lambda: now[0]
    outbox = Outbox(conn, api, EventLog(conn), clock=lambda: now[0])
    outbox.enqueue_text("fam:1", OWNER, "hello")
    fake_tg.fail("createForumTopic", status=429, description="Too Many Requests", retry_after=5)
    assert await outbox.send_due() == 0
    assert fake_tg.sent == []
    now[0] += 6
    assert await outbox.send_due() == 1
    assert replies(fake_tg) == [("hello", await topics.thread(OWNER))]


async def test_a_wait_for_a_tab_is_asked_for_once(fake_tg, topics_for, core_db):
    """Every line that waited asked for the tab again, which Telegram may answer with a longer wait."""
    _, conn, _ = core_db
    api, topics = await service_outbox(fake_tg, topics_for)
    now = [1000.0]
    topics.clock = lambda: now[0]
    outbox = Outbox(conn, api, EventLog(conn), bot="service", topic=SERVICE, mark="MARK ", clock=lambda: now[0])
    for n in range(3):
        outbox.enqueue_text(f"svc:{n}", OWNER, f"line {n}")
    fake_tg.fail("createForumTopic", status=429, description="Too Many Requests", retry_after=30)
    assert await outbox.send_due() == 0
    assert fake_tg.calls.count("createForumTopic") == 1
    now[0] += 31
    assert await outbox.send_due() == 3
    tab = await topics.thread(OWNER, SERVICE)
    assert replies(fake_tg) == [(f"line {n}", tab) for n in range(3)]


async def test_a_tab_asked_for_without_a_network_holds_the_send(fake_tg, topics_for, core_db, monkeypatch):
    _, conn, _ = core_db
    api, _ = await family(fake_tg, topics_for)
    real = api.call

    async def down(method, *args, **kwargs):
        if method == "createForumTopic":
            raise NotSent("createForumTopic: cannot connect")
        return await real(method, *args, **kwargs)

    monkeypatch.setattr(api, "call", down)
    outbox = Outbox(conn, api, EventLog(conn))
    outbox.enqueue_text("fam:1", OWNER, "hello")
    await outbox.send_due()
    assert fake_tg.sent == []
    assert outbox.state("fam:1") == "RETRY_WAIT"


async def test_a_refused_system_tab_is_told_once_without_a_tab(fake_tg, topics_for, core_db):
    """The alert goes to the very tab that was refused: it must not raise itself again."""
    cfg, conn, _ = core_db
    conn.execute("INSERT INTO service_binding(person_id, chat_id, bound_at) VALUES ('owner', ?, 't')", (OWNER,))
    api, topics = await service_outbox(fake_tg, topics_for)
    outbox = Outbox(conn, api, EventLog(conn), bot="service", topic=SERVICE, mark="MARK ")
    alerts = Alerts(conn, outbox, EventLog(conn), cfg)
    topics.on_refused = lambda _why: alerts.raise_("topics_unavailable")
    fake_tg.fail("createForumTopic", status=400, description="Bad Request: no", times=100)
    outbox.enqueue_text("svc:1", OWNER, "line")
    for _ in range(4):
        await outbox.send_due()
    alert = cfg.locale.service_text("alert_topics_unavailable")
    assert replies(fake_tg) == [("MARK line", None), (f"MARK {alert}", None)]


async def test_a_picture_and_a_file_by_id_go_into_the_tab(fake_tg, topics_for):
    """#229: the two ways of sending that had no test of the tabs."""
    api, topics = await family(fake_tg, topics_for)
    await api.send_photo(OWNER, b"jpeg", "caption")
    await api.send_by_id("sendDocument", "document", OWNER, "FILE")
    thread = await topics.thread(OWNER)
    assert int(fake_tg.photos[-1]["params"]["message_thread_id"]) == thread
    assert fake_tg.by_id[-1]["params"]["message_thread_id"] == thread


async def test_an_old_tab_of_an_untabbed_chat_is_forgotten(fake_tg, topics_for):
    """#393: a message there counted as in a tab, so the turn and Klepa's notes went on inside it."""
    fake_tg.topics_allowed = True
    before = topics_for(fake_tg)
    kept, old = await before.thread(OWNER), await before.thread(MEMBER)
    assert old is not None
    now = topics_for(fake_tg, tabbed={OWNER})
    assert now.purpose_of(MEMBER, old) is None
    assert now.purpose_of(OWNER, kept) == CHAT
    await now.start()
    await now.renaming
    assert fake_tg.edited_topics == []  # nothing in Telegram is touched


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
    thread = await topics.thread(OWNER)
    assert fake_tg.sent[-1]["params"]["message_thread_id"] == thread
    assert int(fake_tg.documents[-1]["params"]["message_thread_id"]) == thread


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


async def test_a_line_under_a_message_of_a_deleted_tab_goes_to_the_tab_of_today(fake_tg, topics_for):
    """#719: also when the line is what tells Core that the tab is gone."""
    api, topics = await family(fake_tg, topics_for)
    first = await topics.thread(OWNER)
    fake_tg.topics.pop(first)
    await api.send_message(OWNER, "lost", 10, thread=first)
    second = fake_tg.sent[-1]["params"]["message_thread_id"]
    assert second != first
    assert (kept_thread(topics.conn, OWNER, first), kept_thread(topics.conn, OWNER, second)) == (None, second)
    refused = len(fake_tg.refused)
    await api.send_message(OWNER, "lost too", 11, thread=first)
    assert fake_tg.sent[-1]["params"]["message_thread_id"] == second
    assert len(fake_tg.refused) == refused + 1  # tried where it was meant for first, then once more
    assert fake_tg.created_topics == [(OWNER, "Klepa tab")] * 2


async def test_a_send_into_a_named_tab_never_waits_for_what_core_knows_of_tabs(fake_tg, topics_for):
    """A card, an alert or a reminder fails for good on an error that is not Telegram's (the outbox)."""
    api, topics = await family(fake_tg, topics_for)
    system = await topics.thread(OWNER)
    api.topics = object()  # knows nothing: every question to it is an error
    await api.send_message(OWNER, "a card", thread=system)
    assert fake_tg.sent[-1]["params"]["message_thread_id"] == system


async def test_a_deleted_system_tab_is_no_tab_of_the_conversation(fake_tg, topics_for):
    fake_tg.topics_allowed = True
    topics = topics_for(fake_tg)
    topics.names[SERVICE] = "System"
    system = await topics.thread(OWNER, SERVICE)
    topics.forget(OWNER, system)
    assert not topics.own_tab(OWNER, system)


async def test_a_line_for_a_topic_that_was_never_klepas_goes_nowhere_else(fake_tg, topics_for):
    api, topics = await family(fake_tg, topics_for)
    await topics.thread(OWNER)
    with pytest.raises(BadRequest):
        await api.send_message(OWNER, "for another topic", thread=999)
    assert kept_thread(topics.conn, OWNER, 999) == 999


async def test_a_topic_that_cannot_be_made_sends_without_a_thread(fake_tg, topics_for):
    api, _ = await family(fake_tg, topics_for)
    fake_tg.fail("createForumTopic", status=403, description="Forbidden: bot was blocked by the user")
    await api.send_message(OWNER, "no tab")
    assert "message_thread_id" not in fake_tg.sent[-1]["params"]


async def test_a_bot_without_topics_sends_as_before(fake_tg, api):
    fake_tg.topics_allowed = True
    await api.send_message(OWNER, "plain")
    assert "message_thread_id" not in fake_tg.sent[-1]["params"]


# ---- Core against the fake: topic mode at start, answers in topics, a tab Core does not know ----------------------

EN_TEXTS = load_locale("en")


def replies(fake_tg):
    return [(item["params"]["text"], item["params"].get("message_thread_id")) for item in fake_tg.sent]


async def test_core_turns_topics_on_and_the_message_goes_to_the_model(fake_tg, channel_config, monkeypatch):
    fake_tg.topics_allowed = True
    cfg = channel_config()
    fake_tg.add_text(OWNER, "hello")
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: bool(model_turns(cfg)))
    assert len(fake_tg.settings) == 1
    # channel mode: the model answers through OpenClaw; Core makes the tab on its own first send there
    # (test_a_members_chat_gets_one_topic), so none is made for the model's answer
    assert model_turns(cfg) == [(OWNER, None)]
    assert fake_tg.created_topics == []


async def test_topics_turned_off_by_the_owner_stay_off(fake_tg, channel_config, monkeypatch):
    """Review Focus 5: Core turns topics on once; the owner may turn them off for good."""
    fake_tg.topics_allowed = True
    cfg = channel_config()
    fake_tg.add_text(OWNER, "hello")
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: len(model_turns(cfg)) == 1)
    fake_tg.has_topics_enabled = False  # off in BotFather
    fake_tg.add_text(OWNER, "again")
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: len(model_turns(cfg)) == 2)
    assert len(fake_tg.settings) == 1
    assert model_turns(cfg)[-1] == (OWNER, None)  # channel mode: the model's turn, outside any tab


async def test_core_goes_on_when_topic_mode_is_refused(fake_tg, channel_config, monkeypatch):
    fake_tg.topics_allowed = True
    fake_tg.fail("setMySettings", status=400, description="Bad Request: method is not available")
    cfg = channel_config()
    fake_tg.add_text(OWNER, "hello")
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: bool(model_turns(cfg)))
    assert model_turns(cfg) == [(OWNER, None)]  # channel mode: the model's turn
    assert query(cfg, "SELECT COUNT(*) FROM event_log WHERE kind = 'topics_unavailable'")[0][0] == 1


async def test_a_message_in_a_tab_core_does_not_know_goes_to_the_chats_root(fake_tg, channel_config, monkeypatch):
    """Channel mode (#330): a thread Klepa did not make is no tab; the message is the model's, in the chat's root
    conversation, and never refused (v2's `topic_unknown` answer is gone with the poller)."""
    fake_tg.topics_allowed = True
    fake_tg.topics[999] = OWNER  # a tab of the owner's chat Core forgot
    cfg = channel_config()
    fake_tg.add_text(OWNER, "secret for the system tab", message_thread_id=999, is_topic_message=True)
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: bool(model_turns(cfg)))
    assert model_turns(cfg) == [(OWNER, None)]
    assert fake_tg.sent == []


async def test_a_message_in_the_chats_topic_goes_to_the_model(fake_tg, channel_config, monkeypatch):
    fake_tg.topics_allowed = True
    cfg = channel_config()
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: bool(fake_tg.settings))
    async with aiohttp.ClientSession() as session:  # Core's own first send there makes the tab
        journal, conn = InboundJournal(cfg.journal_path), db.connect(cfg.core_db_path)
        api = BotApi(session, fake_tg.url, TEST_TOKEN)
        tabs = Topics(journal.conn, api, dict(NAMES), {OWNER, MEMBER}, EventLog(conn))
        await tabs.start()
        thread = await tabs.thread(OWNER)
        journal.close()
        conn.close()
    assert thread is not None
    fake_tg.add_text(OWNER, "in the tab", message_thread_id=thread, is_topic_message=True)
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: bool(model_turns(cfg)))
    assert model_turns(cfg) == [(OWNER, thread)]  # channel mode: the model's turn, in the tab's session


async def test_two_first_sends_at_once_make_one_tab(fake_tg, topics_for):
    """The final review's I2: the outbox and the host's typing ask for a new chat's tab at the same moment."""
    fake_tg.topics_allowed = True
    topics = topics_for(fake_tg)
    await topics.start()
    first, second = await asyncio.gather(topics.thread(OWNER), topics.thread(OWNER))
    assert first == second
    assert len(fake_tg.created_topics) == 1


async def test_a_start_without_network_is_tried_again_on_the_next_send(fake_tg, topics_for):
    """The final review's I1: Core started before the network; the tabs come once Telegram answers."""
    fake_tg.topics_allowed = True
    topics = topics_for(fake_tg)
    topics.retry_after = 0.0  # tried again on the very next send
    fake_tg.fail("setMySettings", drop=True)
    await topics.ensure_started()
    assert not topics.enabled
    assert await topics.thread(OWNER) is not None
    assert len(fake_tg.settings) == 1


async def test_a_start_without_an_answer_is_tried_again_soon_without_a_send(fake_tg, topics_for):
    """Family trial 2026-12-14: the local Bot API server was not up at Core's start; the first sends came within the
    retry gate and went without tabs. Now the start is tried again on its own, sooner at first."""
    fake_tg.topics_allowed = True
    topics = topics_for(fake_tg)
    fake_tg.fail("setMySettings", drop=True, times=2)
    stop = asyncio.Event()
    starting = asyncio.create_task(topics.keep_starting(stop, first_retry=0.01))
    await asyncio.wait_for(starting, 5)
    assert topics.started
    assert topics.enabled
    assert len(fake_tg.settings) == 1


async def test_keep_starting_ends_on_stop(fake_tg, topics_for):
    topics = topics_for(fake_tg)
    fake_tg.fail("setMySettings", drop=True, times=100)
    stop = asyncio.Event()
    starting = asyncio.create_task(topics.keep_starting(stop, first_retry=0.01))
    await asyncio.sleep(0.1)
    stop.set()
    await asyncio.wait_for(starting, 2)
    assert not topics.started


async def test_a_start_refused_at_once_holds_no_send_back(fake_tg, topics_for):
    """#251 I1: the local Bot API server was not up; once it is, the next send gets its tab, with no minute's gate."""
    fake_tg.topics_allowed = True
    topics = topics_for(fake_tg)
    real = topics.api.call
    refused = [True]

    async def call(method, *args, **kwargs):
        if method == "setMySettings" and refused.pop() if refused else False:
            raise NotSent("setMySettings: cannot connect (ClientConnectorError)")
        return await real(method, *args, **kwargs)

    topics.api.call = call
    await topics.ensure_started()
    assert not topics.started
    assert await topics.thread(OWNER) is not None


@pytest.mark.parametrize(
    "failure",
    [
        {"status": 429, "description": "Too Many Requests", "retry_after": 30},
        {"status": 409, "description": "Conflict: terminated by other getUpdates request"},
    ],
)
async def test_a_start_told_to_wait_is_no_refusal(fake_tg, topics_for, failure):
    """#252, #229: "come back later" is no answer yet. The tabs were off for the run and the owner was told so."""
    fake_tg.topics_allowed = True
    topics = topics_for(fake_tg)
    now, told = [1000.0], []
    topics.clock, topics.on_refused = lambda: now[0], told.append
    fake_tg.fail("setMySettings", **failure)
    await topics.ensure_started()
    assert not topics.started
    now[0] += 29
    assert await topics.thread(OWNER) is None  # not asked again before the time Telegram named
    assert fake_tg.calls.count("setMySettings") == 1
    now[0] += 32
    assert await topics.thread(OWNER) is not None
    assert told == []


async def test_the_starts_own_retries_wait_as_long_as_telegram_says(fake_tg, topics_for):
    fake_tg.topics_allowed = True
    topics = topics_for(fake_tg)
    fake_tg.fail("setMySettings", status=429, description="Too Many Requests", retry_after=0.5)
    await topics.ensure_started()
    before = asyncio.get_running_loop().time()
    await asyncio.wait_for(topics.keep_starting(asyncio.Event(), first_retry=0.01), 5)
    assert topics.started
    assert asyncio.get_running_loop().time() - before >= 0.4
    assert fake_tg.calls.count("setMySettings") == 2


async def test_a_first_start_that_telegram_refuses_is_told(fake_tg, topics_for):
    """setMySettings answered ok, but getMe says the tabs are still off: refused, not the owner's choice."""
    fake_tg.topics_allowed = False  # Telegram does not turn them on
    topics = topics_for(fake_tg)
    told: list[str] = []
    topics.on_refused = told.append
    await topics.ensure_started()
    assert told == ["refused"]
    fake_tg.has_topics_enabled = False
    again = topics_for(fake_tg)
    again.on_refused = told.append
    await again.ensure_started()
    assert told == ["refused"]  # a later start reads the state and says nothing


async def test_an_unknown_tab_is_the_roots_even_when_the_start_failed(fake_tg, channel_config, monkeypatch):
    """The final review's I1, in channel mode: with topics never started, a thread Core did not make is still the
    chat's root conversation (#330), never a tab of Core's."""
    fake_tg.topics_allowed = True
    fake_tg.topics[999] = OWNER
    fake_tg.fail("setMySettings", drop=True, times=1000)
    cfg = channel_config()
    fake_tg.add_text(OWNER, "for a forgotten tab", message_thread_id=999, is_topic_message=True)
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: bool(model_turns(cfg)))
    assert model_turns(cfg) == [(OWNER, None)]


async def test_a_tab_gets_its_icon(fake_tg, topics_for):
    topics = topics_for(fake_tg)
    topics.names[SERVICE] = "System tab"
    await topics.start()
    await topics.thread(OWNER)
    await topics.thread(OWNER, SERVICE)
    assert [icon for _, _, icon in fake_tg.topic_icons] == ["c1", "c2"]


async def test_a_tab_without_its_icon_is_made_all_the_same(fake_tg, topics_for):
    topics = topics_for(fake_tg)
    await topics.start()
    fake_tg.fail("getForumTopicIconStickers", status=400, description="Bad Request: no")
    assert await topics.thread(OWNER) is not None
    assert fake_tg.topic_icons[-1][2] is None


async def service_outbox(fake_tg, topics_for):
    api, topics = await family(fake_tg, topics_for)
    topics.names[SERVICE] = "System tab"
    return api, topics


async def test_service_sends_go_into_the_system_tab(fake_tg, topics_for, core_db):
    _, conn, _ = core_db
    api, topics = await service_outbox(fake_tg, topics_for)
    outbox = Outbox(conn, api, EventLog(conn), bot="service", topic=SERVICE, mark="MARK ")
    outbox.enqueue_text("svc:1", OWNER, "status line")
    await outbox.send_due()
    system = await topics.thread(OWNER, SERVICE)
    assert replies(fake_tg) == [("status line", system)]
    assert system != await topics.thread(OWNER)


async def test_without_tabs_service_sends_carry_the_mark(fake_tg, topics_for, core_db):
    _, conn, _ = core_db
    api, topics = await service_outbox(fake_tg, topics_for)
    topics.enabled = False  # tabs off in Telegram
    outbox = Outbox(conn, api, EventLog(conn), bot="service", topic=SERVICE, mark="MARK ")
    outbox.enqueue_text("svc:1", OWNER, "status line")
    await outbox.send_due()
    assert replies(fake_tg) == [("MARK status line", None)]


async def test_a_family_send_still_goes_into_the_chat_tab(fake_tg, topics_for, core_db):
    _, conn, _ = core_db
    api, topics = await service_outbox(fake_tg, topics_for)
    Outbox(conn, api, EventLog(conn), bot="service", topic=SERVICE, mark="MARK ")
    family_outbox = Outbox(conn, api, EventLog(conn))
    family_outbox.enqueue_text("fam:1", OWNER, "hello")
    await family_outbox.send_due()
    assert replies(fake_tg) == [("hello", await topics.thread(OWNER))]


async def test_a_deleted_system_tab_is_made_again(fake_tg, topics_for, core_db):
    """The review's C1: the owner deletes the System tab; the next service send makes it again."""
    _, conn, _ = core_db
    api, topics = await service_outbox(fake_tg, topics_for)
    outbox = Outbox(conn, api, EventLog(conn), bot="service", topic=SERVICE, mark="MARK ")
    outbox.enqueue_text("svc:1", OWNER, "one")
    await outbox.send_due()
    gone = await topics.thread(OWNER, SERVICE)
    del fake_tg.topics[gone]  # deleted in Telegram
    outbox.enqueue_text("svc:2", OWNER, "two")
    await outbox.send_due()
    again = await topics.thread(OWNER, SERVICE)
    assert again != gone
    assert replies(fake_tg)[-1] == ("two", again)
    assert [row[0] for row in conn.execute("SELECT state FROM outbound ORDER BY id")] == ["CONFIRMED", "CONFIRMED"]


async def test_a_failed_icon_lookup_is_tried_again(fake_tg, topics_for):
    """#232 M3: one failed lookup does not leave every tab of the run without its icon."""
    topics = topics_for(fake_tg)
    topics.names[SERVICE] = "System tab"
    await topics.start()
    fake_tg.fail("getForumTopicIconStickers", status=500)
    await topics.thread(OWNER)
    await topics.thread(OWNER, SERVICE)
    assert [icon for _, _, icon in fake_tg.topic_icons] == [None, "c2"]


async def test_tabs_get_a_changed_name_and_their_icon_once(fake_tg, topics_for):
    """#232 M4: tabs made by v0.3.9 ("💬 Klepa", the default icon) get today's name and icon, once."""
    old = topics_for(fake_tg)
    old.names[CHAT] = "Old name"
    await old.start()
    thread = await old.thread(OWNER)
    old.conn.execute("DELETE FROM topic_state WHERE key LIKE 'named:%'")  # as v0.3.9 left it: no name recorded
    renamed = topics_for(fake_tg)
    await renamed.start()
    await renamed.renaming  # in the background: the start does not wait for it
    assert fake_tg.edited_topics == [
        {"chat_id": OWNER, "message_thread_id": thread, "name": "Klepa tab", "icon_custom_emoji_id": "c1"}
    ]
    again = topics_for(fake_tg)
    await again.start()
    await again.renaming
    assert len(fake_tg.edited_topics) == 1  # recorded: never again


async def test_a_tab_made_now_is_not_renamed(fake_tg, topics_for):
    topics = topics_for(fake_tg)
    await topics.start()
    await topics.thread(OWNER)
    await topics_for(fake_tg).start()
    assert fake_tg.edited_topics == []


async def _unnamed_tab(fake_tg, topics_for, chat=OWNER):
    old = topics_for(fake_tg)
    old.names[CHAT] = "Old name"
    await old.start()
    thread = await old.thread(chat)
    old.conn.execute("DELETE FROM topic_state WHERE key LIKE 'named:%'")
    return old, thread


async def test_a_rename_of_a_deleted_tab_forgets_it(fake_tg, topics_for):
    """The review of #232: Telegram says TOPIC_ID_INVALID; the tab is forgotten, not tried at every start."""
    _, thread = await _unnamed_tab(fake_tg, topics_for)
    del fake_tg.topics[thread]
    renamed = topics_for(fake_tg)
    await renamed.start()
    await renamed.renaming
    assert renamed.stored(OWNER, CHAT) is None


@pytest.mark.parametrize(
    ("status", "description"),
    [(400, "Bad Request: TOPIC_NOT_MODIFIED"), (403, "Forbidden: bot was blocked by the user")],
)
async def test_a_refused_rename_is_not_tried_again(fake_tg, topics_for, status, description):
    await _unnamed_tab(fake_tg, topics_for)
    fake_tg.fail("editForumTopic", status=status, description=description)
    first = topics_for(fake_tg)
    await first.start()
    await first.renaming
    again = topics_for(fake_tg)
    await again.start()
    await again.renaming
    assert fake_tg.edited_topics == []  # the one call was refused, and no second was made


async def test_a_rename_without_an_answer_is_tried_again(fake_tg, topics_for):
    await _unnamed_tab(fake_tg, topics_for)
    fake_tg.fail("editForumTopic", status=500)
    first = topics_for(fake_tg)
    await first.start()
    await first.renaming
    again = topics_for(fake_tg)
    await again.start()
    await again.renaming
    assert len(fake_tg.edited_topics) == 1


async def test_a_refused_icon_set_is_asked_once(fake_tg, topics_for):
    """The review of #232: a refusal is kept for the run; only no answer is asked again."""
    topics = topics_for(fake_tg)
    topics.names[SERVICE] = "System tab"
    await topics.start()
    fake_tg.fail("getForumTopicIconStickers", status=400, description="Bad Request: method not found")
    await topics.thread(OWNER)
    await topics.thread(OWNER, SERVICE)
    assert [icon for _, _, icon in fake_tg.topic_icons] == [None, None]


async def test_a_rename_cut_off_at_stop_ends_quietly(fake_tg, topics_for, monkeypatch):
    """The re-review of #232: Core stopped under it (a closed session); the task ends, logged, not raising."""
    await _unnamed_tab(fake_tg, topics_for)
    renamed = topics_for(fake_tg)
    real = renamed.api.call

    async def closed(method, params, **kw):
        if method == "editForumTopic":
            raise RuntimeError("Session is closed")
        return await real(method, params, **kw)

    monkeypatch.setattr(renamed.api, "call", closed)
    await renamed.start()
    await renamed.renaming
    assert fake_tg.edited_topics == []
