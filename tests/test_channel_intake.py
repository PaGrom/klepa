"""Channel mode (v3 phase 1b-2): a message OpenClaw read reaches Core through before_dispatch, goes through v2's own
gatekeeper, and becomes a ledger row (a host_message) that one run of the sender's session claims."""

import asyncio
import hashlib
import json

import pytest

from helpers import MEMBER, OWNER, STRANGER, host_peers, topic_table
from klepa_core.events import EventLog
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.gatekeeper.receipts import ReceiptBatcher
from klepa_core.gatekeeper.service import Gatekeeper
from klepa_core.host.agents import Agents
from klepa_core.host.answers import PRESS_SPOOLED_AGO
from klepa_core.host.intake import UNKNOWN_SECONDS, ChannelIntake, synthetic_update_id
from klepa_core.host.queue import HostQueue
from klepa_core.host.turns import Prompt, TurnRegistry, channel_session_of
from klepa_core.topics import Topics

NOW = 1_800_000_000.0
SESSION = f"agent:main:telegram:direct:{MEMBER}"


@pytest.fixture
def intake(core_db):
    cfg, conn, journal = core_db
    events = EventLog(conn)
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers())
    outbox = Outbox(conn, None, events)
    batcher = ReceiptBatcher(journal, 0.0, host=queue)
    gatekeeper = Gatekeeper(cfg, None, journal, None, outbox, batcher, events, host=queue)
    return ChannelIntake(gatekeeper, journal, queue, clock=lambda: NOW), conn, queue, gatekeeper


def facts(text="hello", *, message_id=10, sender=MEMBER, chat=None, update_id="5001", thread_id=None):
    return {
        "sender_id": str(sender),
        "chat_id": str(sender if chat is None else chat),
        "message_id": str(message_id),
        "session_key": SESSION,
        "text": text,
        "date": 1797320655000,
        "update_id": update_id,
        "thread_id": thread_id,
    }


def rows(conn):
    return [tuple(row) for row in conn.execute("SELECT kind, chat_id, message_id, answered_at FROM host_message")]


def sent(conn):
    return [row[0] for row in conn.execute("SELECT idempotency_key FROM outbound ORDER BY rowid")]


async def test_a_members_text_becomes_one_unanswered_text_row_and_the_turn_goes_on(intake):
    channel, conn, queue, _ = intake
    assert await channel.dispatch(facts("hello")) is False
    assert rows(conn) == [("text", MEMBER, 10, None)]
    (row_id,) = conn.execute("SELECT id FROM host_message").fetchone()
    assert queue.digests[row_id] == [(hashlib.sha256(b"hello").hexdigest(), 5)]  # as v2's serve keeps them


async def test_the_journal_keeps_the_message_as_telegram_would_have_sent_it(intake):
    channel, _, _, gatekeeper = intake
    topic_table(gatekeeper.journal.conn, (MEMBER, "chat", 77))  # a topic Klepa made (#330)
    await channel.dispatch(facts("hello", thread_id="77"))
    update = gatekeeper.journal.get(5001)
    assert update["message"]["text"] == "hello"
    assert update["message"]["chat"] == {"id": MEMBER, "type": "private"}
    assert (update["message"]["message_thread_id"], update["message"]["is_topic_message"]) == (77, True)
    assert update["message"]["date"] == 1797320655


@pytest.mark.parametrize("update_id", ["5001", None])
async def test_the_same_message_twice_is_one_row_and_its_turn_still_goes_on(intake, update_id):
    channel, conn, _, _ = intake
    assert await channel.dispatch(facts(update_id=update_id)) is False
    assert await channel.dispatch(facts(update_id=update_id)) is False  # OpenClaw's bounded replay
    assert len(rows(conn)) == 1


async def test_an_answered_message_seen_again_is_handled(intake):
    channel, conn, _, _ = intake
    await channel.dispatch(facts())
    conn.execute("UPDATE host_message SET answered_at = 1")
    assert await channel.dispatch(facts()) is True


async def test_an_update_id_the_journal_holds_for_another_message_is_not_reused(intake):
    channel, conn, _, gatekeeper = intake
    await channel.dispatch(facts("first", message_id=10, update_id="5001"))
    assert await channel.dispatch(facts("second", message_id=11, update_id="5001")) is False
    assert gatekeeper.journal.get(synthetic_update_id(MEMBER, 11))["message"]["text"] == "second"
    assert len(rows(conn)) == 2


def test_a_synthetic_update_id_is_negative_and_one_per_message():
    assert synthetic_update_id(MEMBER, 10) < 0
    assert synthetic_update_id(MEMBER, 10) == synthetic_update_id(MEMBER, 10)
    assert synthetic_update_id(MEMBER, 10) != synthetic_update_id(MEMBER, 11)


async def test_a_strangers_message_is_handled_and_makes_no_row(intake):
    channel, conn, _, _ = intake
    assert await channel.dispatch(facts(sender=STRANGER)) is True
    assert rows(conn) == []


async def test_start_is_answered_by_core_and_handled(intake):
    channel, conn, _, _ = intake
    assert await channel.dispatch(facts("/start")) is True
    assert rows(conn) == []
    assert sent(conn) == [f"reply:{MEMBER}:10"]


async def test_a_text_in_a_private_thread_klepa_did_not_make_is_a_turn_in_the_chat(intake):
    """#330: a plain reply's thread id is a thread Klepa did not make. A person's reply is never refused: it is a turn
    in the chat's root conversation; topic_unknown is for forum topics, which channel mode never takes."""
    channel, conn, _, gatekeeper = intake
    # Topics keeps its table in the journal's database, as app.py makes it
    gatekeeper.topics = Topics(gatekeeper.journal.conn, None, {"chat": "Klepa"}, {MEMBER}, EventLog(conn))
    topic_table(gatekeeper.journal.conn, (MEMBER, "chat", 5))
    assert await channel.dispatch(facts(thread_id="77")) is False
    assert sent(conn) == []
    assert "message_thread_id" not in gatekeeper.journal.get(5001)["message"]
    assert await channel.dispatch(facts(message_id=11, update_id="5002", thread_id="5")) is False  # Klepa's own tab
    assert gatekeeper.journal.get(5002)["message"]["message_thread_id"] == 5


async def test_a_message_without_its_ids_is_handled_and_makes_no_row(intake):
    channel, conn, _, _ = intake
    assert await channel.dispatch(facts() | {"message_id": None}) is True
    assert await channel.dispatch(facts() | {"sender_id": "x"}) is True
    assert await channel.dispatch(facts() | {"text": None}) is True
    assert rows(conn) == []


def test_the_channel_session_is_the_senders_own_chat_or_one_of_its_topics():
    assert channel_session_of(f"agent:main:telegram:direct:{MEMBER}", MEMBER)
    assert channel_session_of(f"agent:main:telegram:direct:{MEMBER}:thread:{MEMBER}:77", MEMBER)
    assert not channel_session_of(f"agent:main:telegram:direct:{STRANGER}", MEMBER)
    assert not channel_session_of(f"agent:main:telegram:direct:{MEMBER}:thread:{STRANGER}:77", MEMBER)
    assert not channel_session_of(f"agent:main:telegram:direct:{MEMBER}:thread:{MEMBER}", MEMBER)
    assert not channel_session_of(f"agent:other:telegram:direct:{MEMBER}", MEMBER)
    assert not channel_session_of(None, MEMBER)


async def test_a_channel_run_on_the_senders_session_claims_the_row_by_its_prompt_digest(intake):
    channel, conn, queue, _ = intake
    turns = TurnRegistry(conn, queue, clock=lambda: NOW)
    await channel.dispatch(facts("first", message_id=10, update_id="5001"))
    await channel.dispatch(facts("second", message_id=11, update_id="5002"))
    turns.prompt_built("run-2", "boot", MEMBER, MEMBER)
    prompt = Prompt(hashlib.sha256(b"second").hexdigest(), 6)
    turn = turns.start("run-2", "boot", MEMBER, MEMBER, SESSION, prompt)
    assert (turn.registered, turn.reason) == (True, "registered")
    taken = conn.execute("SELECT message_id FROM host_message WHERE id = ?", (turn.host_message_id,)).fetchone()[0]
    assert taken == 11


async def test_a_channel_run_on_another_persons_session_is_refused(intake):
    channel, conn, queue, _ = intake
    turns = TurnRegistry(conn, queue, clock=lambda: NOW)
    await channel.dispatch(facts())
    turns.prompt_built("run-1", "boot", MEMBER, MEMBER)
    turn = turns.start("run-1", "boot", MEMBER, MEMBER, f"agent:main:telegram:direct:{STRANGER}")
    assert (turn.registered, turn.reason) == (False, "session")


async def test_a_channel_photo_is_answered_unsupported_and_handled(intake):
    channel, conn, _, gatekeeper = intake
    assert await channel.dispatch(facts("<media:image>") | {"media": True}) is True
    assert rows(conn) == []
    assert sent(conn) == [f"reply:{MEMBER}:10"]
    assert "text" not in gatekeeper.journal.get(5001)["message"]  # no file Core could read: until 1b-5


async def test_after_a_restart_a_run_claims_its_own_row_not_an_older_open_one(intake):
    channel, conn, queue, _ = intake
    turns = TurnRegistry(conn, queue, clock=lambda: NOW)
    await channel.dispatch(facts("first", message_id=10, update_id="5001"))  # its run was blocked: still open
    queue.digests.clear()  # Core restarted: what it kept in memory is gone
    await channel.dispatch(facts("second", message_id=11, update_id="5002"))
    turns.prompt_built("run-2", "boot", MEMBER, MEMBER)
    turn = turns.start("run-2", "boot", MEMBER, MEMBER, SESSION, Prompt(hashlib.sha256(b"second").hexdigest(), 6))
    taken = conn.execute("SELECT message_id FROM host_message WHERE id = ?", (turn.host_message_id,)).fetchone()[0]
    assert taken == 11


async def test_after_a_restart_the_older_rows_text_is_still_known(intake):
    channel, conn, queue, _ = intake
    turns = TurnRegistry(conn, queue, clock=lambda: NOW)
    await channel.dispatch(facts("first", message_id=10, update_id="5001"))
    await channel.dispatch(facts("second", message_id=11, update_id="5002"))
    queue.digests.clear()
    turns.prompt_built("run-1", "boot", MEMBER, MEMBER)
    turn = turns.start("run-1", "boot", MEMBER, MEMBER, SESSION, Prompt(hashlib.sha256(b"first").hexdigest(), 5))
    taken = conn.execute("SELECT message_id FROM host_message WHERE id = ?", (turn.host_message_id,)).fetchone()[0]
    assert taken == 10


async def test_a_missed_row_is_never_claimed_and_a_joined_prompt_takes_the_newest(intake):
    channel, conn, queue, _ = intake
    turns = TurnRegistry(conn, queue, clock=lambda: NOW)
    await channel.dispatch(facts("first", message_id=10, update_id="5001"))
    await channel.dispatch(facts("second", message_id=11, update_id="5002"))
    await channel.dispatch(facts("third", message_id=12, update_id="5003"))
    conn.execute("UPDATE host_message SET missed_at = 1 WHERE message_id = 10")  # told lost: the person resends it
    turns.prompt_built("run-1", "boot", MEMBER, MEMBER)
    turn = turns.start("run-1", "boot", MEMBER, MEMBER, SESSION, Prompt("0" * 64, 100))  # longer than any one text
    taken = conn.execute("SELECT message_id FROM host_message WHERE id = ?", (turn.host_message_id,)).fetchone()[0]
    assert taken == 12


async def test_a_replay_of_a_message_told_lost_is_handled(intake):
    channel, conn, _, _ = intake
    await channel.dispatch(facts())
    conn.execute("UPDATE host_message SET missed_at = 1")  # the person was asked to send it again
    assert await channel.dispatch(facts()) is True


# ---- 1b-3: presses of Core's buttons, as OpenClaw hands them to the plugin ----


def press(data="klepa:" + "a" * 32, *, callback_id="cb1", message_id="4242", sender=MEMBER, thread_id=None):
    return {
        "callback_id": callback_id,
        "data": data,
        "chat_id": str(sender),
        "sender_id": str(sender),
        "message_id": message_id,
        "thread_id": thread_id,
    }


@pytest.fixture
def pressed(intake, monkeypatch):
    channel, conn, _, gatekeeper = intake
    seen = []

    async def process(update_id, update):
        seen.append((update_id, update))
        gatekeeper.journal.mark(update_id, "done")

    monkeypatch.setattr(gatekeeper, "process", process)
    return channel, conn, seen


async def test_a_press_goes_through_the_gatekeeper_as_telegram_sent_it(pressed):
    channel, conn, seen = pressed
    assert await channel.press(press(thread_id="77")) is True
    [(update_id, update)] = seen
    assert update_id < 0  # never one of Telegram's
    callback = update["callback_query"]
    assert (callback["id"], callback["data"], callback["from"]["id"]) == ("cb1", "klepa:" + "a" * 32, MEMBER)
    assert callback["message"]["message_id"] == 4242
    assert callback["message"]["chat"] == {"id": MEMBER, "type": "private"}
    assert (callback["message"]["message_thread_id"], callback["message"]["is_topic_message"]) == (77, True)
    assert conn.execute("SELECT COUNT(*) FROM host_message").fetchone()[0] == 0  # a press is no ledger row


async def test_the_same_press_twice_is_taken_once(pressed):
    channel, _, seen = pressed
    await channel.press(press())
    await channel.press(press())
    assert len(seen) == 1


async def test_an_old_bare_buttons_press_is_on_the_message_that_carries_the_button(pressed):
    channel, conn, seen = pressed
    conn.execute(
        "INSERT INTO outbound(idempotency_key, origin, method, chat_id, payload, state, created_at, updated_at, "
        "telegram_message_id) VALUES ('k1', 'core', 'sendMessage', ?, '{}', 'CONFIRMED', 'x', 'x', 4242)",
        (MEMBER,),
    )
    conn.execute(
        "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, 'x', ?, 'k1', 1e12)",
        ("b" * 32, MEMBER),
    )
    await channel.press(press("b" * 32, message_id=None, callback_id="cb2"))
    assert seen[0][1]["callback_query"]["message"]["message_id"] == 4242


async def test_a_press_without_an_id_or_a_chat_is_dropped(pressed):
    channel, _, seen = pressed
    assert await channel.press(press(callback_id=None)) is True
    assert await channel.press({**press(), "chat_id": None}) is True
    assert seen == []


# ---- 1b-3 review fixes ----


async def test_paused_a_members_text_is_kept_for_after_resume_and_never_starts_a_turn(core_db):
    cfg, conn, journal = core_db
    events = EventLog(conn)
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers())
    outbox = Outbox(conn, None, events)
    batcher = ReceiptBatcher(journal, 0.0, host=queue)
    gatekeeper = Gatekeeper(cfg, None, journal, None, outbox, batcher, events, host=queue)
    channel = ChannelIntake(gatekeeper, journal, queue, clock=lambda: NOW, holding=lambda: True)
    assert await channel.dispatch(facts("hello")) is True
    assert conn.execute("SELECT spooled_at FROM host_message").fetchone()[0] == NOW  # the replay sends it later
    assert queue.digests == {}


async def test_a_known_topic_lost_from_the_plugins_memory_comes_from_the_session_key(intake):
    channel, _, _, gatekeeper = intake
    topic_table(gatekeeper.journal.conn, (MEMBER, "service", 77))  # Topics keeps its table beside the journal
    await channel.dispatch({**facts("hello"), "session_key": f"{SESSION}:thread:{MEMBER}:77"})
    message = gatekeeper.journal.get(5001)["message"]
    assert (message["message_thread_id"], message["is_topic_message"]) == (77, True)


@pytest.mark.parametrize("given", [False, True])
async def test_a_thread_core_does_not_know_is_no_topic(intake, given):
    """#330: whether the plugin remembers the update's thread or only its session names it."""
    channel, _, _, gatekeeper = intake
    topic_table(gatekeeper.journal.conn)
    thread = "78" if given else None
    await channel.dispatch({**facts("hello", thread_id=thread), "session_key": f"{SESSION}:thread:{MEMBER}:78"})
    assert "message_thread_id" not in gatekeeper.journal.get(5001)["message"]


async def test_a_quick_answer_press_goes_through_the_gatekeeper(pressed):
    """1b-8 (#350): the press is the person's word, which the replay brings to the model; one from before the switch
    too, as the button still says what the person chose."""
    channel, conn, seen = pressed
    conn.execute(
        "INSERT INTO outbound(idempotency_key, origin, method, chat_id, payload, state, created_at, updated_at, "
        "telegram_message_id) VALUES ('k1', 'core', 'sendMessage', ?, '{}', 'CONFIRMED', 'x', 'x', 4242)",
        (MEMBER,),
    )
    conn.execute(
        "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) "
        "VALUES (?, 'answer:Yes', ?, 'k1', 1e12)",
        ("c" * 32, MEMBER),
    )
    assert await channel.press(press("klepa:" + "c" * 32)) is True
    assert len(seen) == 1


async def test_a_press_is_handed_to_the_replay_once_the_gatekeeper_took_it(pressed):
    """1b-8 (#350): a quick answer's press is the person's word the replay runs at once."""
    channel, _, seen = pressed
    handed = []

    async def replay(update_id):
        handed.append(update_id)

    channel.pressed = replay
    await channel.press(press())
    for _ in range(3):
        await asyncio.sleep(0)
    assert handed == [seen[0][0]]


async def test_a_press_is_answered_before_its_replay_ends(pressed):
    """The replay's call to the gateway may take longer than the plugin waits for the press's answer (5 s)."""
    channel, _, _ = pressed
    go, handed = asyncio.Event(), []

    async def replay(update_id):
        await go.wait()
        handed.append(update_id)

    channel.pressed = replay
    assert await asyncio.wait_for(channel.press(press()), 1) is True
    assert handed == []
    go.set()
    for _ in range(3):
        await asyncio.sleep(0)
    assert len(handed) == 1


async def test_presses_of_two_chats_with_one_callback_id_are_two_presses(pressed):
    channel, _, seen = pressed
    await channel.press(press(callback_id="cb9"))
    await channel.press({**press(callback_id="cb9"), "chat_id": str(OWNER), "sender_id": str(OWNER)})
    assert len(seen) == 2


def test_the_rebuilt_press_is_a_members_press_and_a_strangers_is_refused(core_db):
    from klepa_core.gatekeeper.intake import classify
    from klepa_core.host.intake import press_update

    cfg, _, _ = core_db
    members = cfg.members_by_telegram_id()
    member = classify(press_update(-1, "cb1", "klepa:" + "a" * 32, MEMBER, MEMBER, 4242, None), members)
    assert (member.action, member.chat_id, member.message_id, member.data) == ("press", MEMBER, 4242, "a" * 32)
    stranger = classify(press_update(-1, "cb1", "klepa:" + "a" * 32, STRANGER, STRANGER, 4242, None), members)
    assert stranger.action != "press"


async def test_journaled_presses_left_new_are_finished_at_the_start(pressed):
    channel, _, seen = pressed
    channel.journal.append_batch([{"update_id": -(2**62) - 5, "callback_query": {"id": "x"}}], "t")
    await channel.settle()
    assert [update_id for update_id, _ in seen] == [-(2**62) - 5]


# A thread Core does not know may be a plain reply's: OpenClaw makes a thread session of any message_thread_id
@pytest.mark.parametrize(("purpose", "registered"), [("chat", True), ("service", False), (None, True)])
async def test_the_system_tab_has_no_turns_whatever_the_dispatch_did(intake, purpose, registered):
    channel, conn, queue, gatekeeper = intake
    topics = gatekeeper.journal.conn  # Topics keeps its table beside the journal, not in core.db (the test Klepa)
    topic_table(topics, *([(MEMBER, purpose, 77)] if purpose is not None else []))
    turns = TurnRegistry(conn, queue, clock=lambda: NOW, topics=topics)
    await channel.dispatch(facts("hello", thread_id="77"))
    if purpose != "chat":  # as if the System tab's text had come through as a chat's
        conn.execute("UPDATE host_message SET answered_at = NULL")
        if not conn.execute("SELECT 1 FROM host_message").fetchone():
            pytest.skip("the dispatch already kept it from the model")
    turns.prompt_built("run-1", "boot", MEMBER, MEMBER)
    session = f"{SESSION}:thread:{MEMBER}:77"
    turn = turns.start("run-1", "boot", MEMBER, MEMBER, session, Prompt(hashlib.sha256(b"hello").hexdigest(), 5))
    assert turn.registered is registered
    if not registered:
        assert turn.reason == "topic"


async def test_a_failure_of_the_service_part_still_stops_core(intake):
    import asyncio

    _, _, _, gatekeeper = intake
    gatekeeper._service_failure = RuntimeError("the journal")
    gatekeeper._service_failed.set()
    with pytest.raises(RuntimeError, match="the journal"):
        await asyncio.wait_for(gatekeeper.serve_forever(asyncio.Event()), 5)


async def test_one_bot_the_owners_press_on_a_system_tab_button_goes_to_the_service_part(intake):
    import asyncio

    channel, conn, _, gatekeeper = intake
    served = []

    async def service(update):
        served.append(update["callback_query"]["data"])

    gatekeeper.service = service
    conn.execute(
        "INSERT INTO outbound(idempotency_key, origin, method, chat_id, payload, state, created_at, updated_at, "
        "telegram_message_id, bot) VALUES ('s1', 'core', 'sendMessage', ?, '{}', 'CONFIRMED', 'x', 'x', 77, 'service')",
        (OWNER,),
    )
    conn.execute(
        "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, 'pause', ?, 's1', 1e12)",
        ("d" * 32, OWNER),
    )
    owner_press = {**press("klepa:" + "d" * 32, message_id="77"), "chat_id": str(OWNER), "sender_id": str(OWNER)}
    assert await channel.press(owner_press) is True
    for _ in range(50):
        if served:
            break
        await asyncio.sleep(0.02)
    assert served == ["klepa:" + "d" * 32]


async def test_a_dispatch_core_cannot_read_is_logged_never_dropped_unseen(intake):
    channel, conn, _, _ = intake
    assert await channel.dispatch({**facts("hello"), "chat_id": f"{MEMBER}:topic:77"}) is True
    assert rows(conn) == []
    assert "channel_dispatch_unread" in [row[0] for row in conn.execute("SELECT kind FROM event_log")]


async def test_while_a_restores_forget_waits_a_members_text_is_kept_and_starts_no_turn(core_db):
    """1b-7a (F5): after a restore the members' sessions still hold turns from after the snapshot; until Core forgot
    them, a text is kept for the replay, as while paused."""
    cfg, conn, journal = core_db
    events = EventLog(conn)
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers())
    queue.held = lambda chat: True
    outbox = Outbox(conn, None, events)
    batcher = ReceiptBatcher(journal, 0.0, host=queue)
    gatekeeper = Gatekeeper(cfg, None, journal, None, outbox, batcher, events, host=queue)
    channel = ChannelIntake(gatekeeper, journal, queue, clock=lambda: NOW)
    assert await channel.dispatch(facts("hello")) is True
    assert conn.execute("SELECT spooled_at FROM host_message").fetchone()[0] == NOW
    assert queue.digests == {}


# ---- 1b-7b-2 (#331): a message or a press Core cannot read is seen, and the owner is told ----
class FakeAlerts:
    def __init__(self):
        self.raised = []

    def raise_(self, name, **fields):
        self.raised.append((name, fields))
        return True


def unread_events(conn):
    return [
        (row[0], json.loads(row[1]))
        for row in conn.execute("SELECT kind, data FROM event_log WHERE kind LIKE 'channel_%_unread'")
    ]


async def test_an_unreadable_dispatch_logs_its_shape_and_tells_the_owner(intake):
    channel, conn, _, gatekeeper = intake
    gatekeeper.alerts = FakeAlerts()
    assert await channel.dispatch({**facts("hello"), "chat_id": f"tg:{MEMBER}:x"}) is True
    # the shape, never the id: digits are masked
    assert unread_events(conn) == [("channel_dispatch_unread", {"missing": ["chat"], "chat": "tg:N:x"})]
    assert gatekeeper.alerts.raised == [("host_update_unread", {"shape": "message tg:N:x"})]


async def test_an_unreadable_press_logs_its_shape_and_tells_the_owner(pressed):
    channel, conn, seen = pressed
    channel.gatekeeper.alerts = FakeAlerts()
    assert await channel.press({**press(), "chat_id": "telegram:group:-100x"}) is True
    assert seen == []
    assert unread_events(conn) == [("channel_press_unread", {"missing": ["chat"], "chat": "telegram:group:-Nx"})]
    assert channel.gatekeeper.alerts.raised == [("host_update_unread", {"shape": "press telegram:group:-Nx"})]


async def test_a_press_without_its_data_is_logged_too(pressed):
    channel, conn, _ = pressed
    assert await channel.press({**press(), "data": None}) is True
    assert unread_events(conn) == [("channel_press_unread", {"missing": ["data"], "chat": "N"})]


async def test_an_unreadable_chat_name_is_masked_too(intake):
    """Review M7: a username-shaped chat id keeps only the known tokens of its shape."""
    channel, conn, _, _ = intake
    assert await channel.dispatch({**facts("hello"), "chat_id": "telegram:@someone_42"}) is True
    assert unread_events(conn) == [("channel_dispatch_unread", {"missing": ["chat"], "chat": "telegram:@x_N"})]


# ---- #238: the service part's press at a stop ----


def service_press(gatekeeper, conn, service, monkeypatch):
    """The owner's press of a service button, handed to `service` and still in hand when Core stops."""
    monkeypatch.setattr("klepa_core.gatekeeper.service.SERVICE_GRACE_SECONDS", 0.05)
    gatekeeper.service = service
    Outbox(conn, None, EventLog(conn), bot="service").enqueue_text("status:1", OWNER, "line")
    conn.execute(
        "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) "
        "VALUES ('b1', 'pause', ?, 'status:1', 9e12)",
        (OWNER,),
    )
    update = {
        "update_id": 7001,
        "callback_query": {
            "id": "cb",
            "from": {"id": OWNER},
            "message": {"message_id": 5, "chat": {"id": OWNER, "type": "private"}},
            "data": "klepa:b1",
        },
    }
    gatekeeper.journal.append_batch([update], "t")
    return update


@pytest.mark.parametrize("claimed", [True, False])
async def test_a_press_cut_off_at_a_stop_is_not_called_expired_later(intake, monkeypatch, claimed):
    """Its button was taken, so the pause took effect; served again, it would read "button expired". One not taken yet
    waits for the next start."""
    _, conn, _, gatekeeper = intake

    async def slow(_update):
        if claimed:
            conn.execute("UPDATE button_action SET used_at = 't' WHERE id = 'b1'")
        await asyncio.sleep(60)

    await gatekeeper.process(7001, service_press(gatekeeper, conn, slow, monkeypatch))
    await asyncio.sleep(0.01)
    stop = asyncio.Event()
    stop.set()
    await gatekeeper.serve_forever(stop)
    assert gatekeeper.journal.state(7001) == ("done" if claimed else "new")


# ---- #393: an untabbed chat has no unknown tab ----


async def test_a_members_old_tab_is_no_unknown_tab_where_none_are_made(intake):
    """The answer said to write in the "Klepa" tab, which her chat does not have."""
    _, conn, _, gatekeeper = intake
    gatekeeper.topics = Topics(
        gatekeeper.journal.conn, None, {"chat": "K"}, {OWNER, MEMBER}, gatekeeper.events, tabbed={OWNER}
    )
    message = {"message_id": 5, "date": 1, "text": "hello", "message_thread_id": 77, "is_topic_message": True}
    for number, person in ((7002, MEMBER), (7003, OWNER)):
        chat = {"id": person, "type": "private"}
        update = {"update_id": number, "message": {**message, "from": {"id": person}, "chat": chat}}
        gatekeeper.journal.append_batch([update], "t")
        await gatekeeper.process(number, update)
    assert sent(conn) == [f"topic:{OWNER}:5"]


# ---- #718: Klepa's tab and the chat itself are one conversation ----
async def test_a_message_on_a_session_of_the_tabs_own_opens_no_second_conversation(intake):
    """The tab is not bound just now (a start, a forget): Core's turn runs it at once on the chat's session."""
    channel, conn, _, gatekeeper = intake
    topic_table(channel.journal.conn, (MEMBER, "chat", 77))
    replayed = []

    async def pressed(update_id):
        replayed.append(update_id)

    channel.pressed = pressed
    stray = facts(thread_id="77") | {"session_key": f"{SESSION}:thread:{MEMBER}:77"}
    assert await channel.dispatch(stray) is True  # OpenClaw runs no turn of it
    await asyncio.sleep(0)
    assert replayed == [5001]
    row = conn.execute("SELECT spooled_at, answered_at FROM host_message").fetchone()
    assert (row["spooled_at"], row["answered_at"]) == (NOW - PRESS_SPOOLED_AGO, None)
    assert gatekeeper.events.kinds().count("tab_message_joined") == 1


@pytest.mark.parametrize("thread", ["77", "4321"], ids=["bound", "a thread of another"])
async def test_a_message_of_the_chats_session_or_of_another_thread_is_openclaws_turn(intake, thread):
    channel, _, _, _ = intake
    topic_table(channel.journal.conn, (MEMBER, "chat", 77))
    key = SESSION if thread == "77" else f"{SESSION}:thread:{MEMBER}:{thread}"
    assert await channel.dispatch(facts(thread_id=thread) | {"session_key": key}) is False


# ---- #859: what OpenClaw's plugin looked up before the talk began anew ----
@pytest.mark.parametrize(
    ("came", "begun", "bound", "ours"),
    [
        (NOW - 1.0, NOW - 0.5, None, True),
        (NOW - 1.0, NOW - 1.0, None, True),
        (NOW - 0.4, NOW - 0.5, None, False),
        (NOW - 1.0, None, NOW - 0.5, True),
        (NOW - 1.0, NOW - 3.0, NOW - 0.5, True),
        (NOW - 1.0, NOW - 0.5, NOW - 3.0, True),
        (NOW - 1.0, NOW - 3.0, NOW - 2.0, False),
        (NOW - 1.0, None, None, False),
        (None, NOW - UNKNOWN_SECONDS + 1, None, True),
        (None, NOW - UNKNOWN_SECONDS - 1, None, False),
        (None, None, None, False),
    ],
)
async def test_a_message_from_before_the_talk_began_anew_or_the_tab_was_bound_is_cores_turn(
    intake, came, begun, bound, ours
):
    channel, conn, _, gatekeeper = intake
    topic_table(channel.journal.conn, (MEMBER, "chat", 77))
    asked, replayed = [], []

    async def received(update_id):
        asked.append(update_id)
        return came

    async def pressed(update_id):
        replayed.append(update_id)

    channel.received, channel.pressed = received, pressed
    channel.begun = {MEMBER: begun}.get
    told = facts(thread_id="77") | ({} if bound is None else {"tab_bound_at": int(bound * 1000)})
    assert await channel.dispatch(told) is ours
    await asyncio.sleep(0)
    assert asked == ([] if begun is bound is None else [5001])
    assert replayed == ([5001] if ours else [])
    [row] = conn.execute("SELECT spooled_at FROM host_message").fetchall()
    assert row["spooled_at"] == (NOW - PRESS_SPOOLED_AGO if ours else None)
    assert gatekeeper.events.kinds().count("old_context_left_out") == ours


@pytest.mark.parametrize("before", [None, NOW - 9])
async def test_a_reset_that_ends_while_core_looks_at_the_message_counts(intake, before):
    channel, _, _, _ = intake
    ends = [before, NOW - 0.1]

    async def received(update_id):
        return NOW - 1

    channel.received, channel.begun = received, lambda chat: ends.pop(0)
    assert await channel.dispatch(facts()) is True
    assert ends == []


async def test_a_table_of_openclaws_that_cannot_be_read_is_a_message_whose_coming_is_not_known(intake):
    channel, _, _, _ = intake

    async def received(update_id):
        raise OSError

    channel.received, channel.begun = received, {MEMBER: NOW - 5}.get
    assert await channel.dispatch(facts()) is True


async def test_a_tab_bound_to_an_agent_the_person_had_before_is_not_theirs(intake):
    channel, _, _, _ = intake
    topic_table(channel.journal.conn, (MEMBER, "chat", 77))
    channel.agents = Agents({MEMBER: "m2"})
    assert await channel.dispatch(facts(thread_id="77")) is True  # it came on main's session, whose run Core refuses
    mine = facts(thread_id="77", message_id=11, update_id="5002")
    assert await channel.dispatch(mine | {"session_key": SESSION.replace("main", "m2")}) is False


async def test_a_message_handed_over_again_while_cores_turn_of_it_is_on_is_that_turns(intake):
    channel, conn, queue, _ = intake
    topic_table(channel.journal.conn, (MEMBER, "chat", 77))
    stray = facts(thread_id="77") | {"session_key": f"{SESSION}:thread:{MEMBER}:77"}
    assert await channel.dispatch(stray) is True
    [row] = conn.execute("SELECT id FROM host_message").fetchone()
    turns = TurnRegistry(conn, queue, clock=lambda: NOW)
    turns.preregister(f"replay-{row}", "boot-1", row)
    channel.boot = lambda: "boot-1"
    assert await channel.dispatch(facts(thread_id="77")) is True  # the tab is bound by now
    channel.boot = lambda: "boot-2"  # that gateway died, and its turn with it: OpenClaw's own answers
    assert await channel.dispatch(facts(thread_id="77")) is False
