"""1b-7b-3 (#322): one-bot channel mode. While OpenClaw's channel is closed, nothing polls the family bot, and the
owner's System tab would be deaf. Core peeks at the updates, never confirming one, and takes only the owner's
System-tab presses and texts; it stops before the channel opens again."""

import asyncio
import functools
import json
from types import SimpleNamespace

import pytest

from helpers import MEMBER, OWNER, Clock, host_peers
from klepa_core.events import EventLog
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.gatekeeper.receipts import ReceiptBatcher
from klepa_core.gatekeeper.service import Gatekeeper
from klepa_core.host.channel import ChannelGate
from klepa_core.host.intake import ChannelIntake, press_update_id, synthetic_update_id
from klepa_core.host.peek import WAITED_SECONDS, ServicePeek
from klepa_core.host.queue import HostQueue

SYSTEM = 7  # the owner's System tab
CHAT_TAB = 5


class Api:
    def __init__(self, updates):
        self.updates = updates
        self.offsets = []
        self.answered = []

    async def get_updates(self, offset, timeout):
        self.offsets.append(offset)
        return list(self.updates)

    async def answer_callback_query(self, callback_query_id, text=None, *, show_alert=False):
        self.answered.append(callback_query_id)


class Gate:
    def __init__(self, *, is_open=False, quiet=True):
        self.is_open, self.quiet = is_open, quiet
        self.lock = asyncio.Lock()


def topics(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS topic (chat_id INTEGER NOT NULL, purpose TEXT NOT NULL, "
        "thread_id INTEGER NOT NULL, PRIMARY KEY (chat_id, purpose))"
    )
    conn.executemany(
        "INSERT INTO topic(chat_id, purpose, thread_id) VALUES (?, ?, ?)",
        [(OWNER, "service", SYSTEM), (OWNER, "chat", CHAT_TAB)],
    )


@pytest.fixture
def stand(core_db, monkeypatch):
    cfg, conn, journal = core_db
    events = EventLog(conn)
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers())
    outbox = Outbox(conn, None, events)
    batcher = ReceiptBatcher(journal, 0.0, host=queue)
    gatekeeper = Gatekeeper(cfg, None, journal, None, outbox, batcher, events, host=queue)
    seen = []

    async def process(update_id, update):
        seen.append(update_id)
        journal.mark(update_id, "done")

    monkeypatch.setattr(gatekeeper, "process", process)
    topics(journal.conn)
    intake = ChannelIntake(gatekeeper, journal, queue)
    return intake, journal, seen, events, conn


def message(sender, thread, *, text="status", message_id=50, update_id=900, chat=None):
    body = {
        "message_id": message_id,
        "date": 1797320655,
        "chat": {"id": sender if chat is None else chat, "type": "private"},
        "from": {"id": sender, "is_bot": False},
        "text": text,
    }
    if thread is not None:
        body |= {"message_thread_id": thread, "is_topic_message": True}
    return {"update_id": update_id, "message": body}


def press(sender, thread, *, callback="cb1", update_id=901, data="klepa:" + "a" * 32):
    pressed = message(sender, thread, text="Status", message_id=40, update_id=0)["message"]
    return {
        "update_id": update_id,
        "callback_query": {"id": callback, "from": {"id": sender}, "message": pressed, "data": data},
    }


async def test_the_owners_system_tab_press_and_text_are_taken_once_and_nothing_is_confirmed(stand):
    intake, journal, seen, _, _ = stand
    api = Api([press(OWNER, SYSTEM), message(OWNER, SYSTEM)])
    peek = ServicePeek(Gate(), api, intake, OWNER, journal.conn, EventLog(stand[4]))
    assert await peek.tick() == 2
    assert await peek.tick() == 0  # the same updates come back: Telegram keeps what nobody confirmed
    assert api.offsets == [None, None]
    assert seen == [press_update_id(OWNER, "cb1"), synthetic_update_id(OWNER, 50)]
    assert api.answered == ["cb1"]  # nobody else answers it while OpenClaw is down


async def test_openclaw_delivering_the_peeked_press_later_changes_nothing(stand):
    intake, journal, seen, _, conn = stand
    peek = ServicePeek(Gate(), Api([press(OWNER, SYSTEM)]), intake, OWNER, journal.conn, EventLog(conn))
    await peek.tick()
    facts = {"callback_id": "cb1", "data": "klepa:" + "a" * 32, "chat_id": str(OWNER), "sender_id": str(OWNER),
             "message_id": "40", "thread_id": str(SYSTEM)}  # fmt: skip
    assert await intake.press(facts) is True
    assert seen == [press_update_id(OWNER, "cb1")]


@pytest.mark.parametrize(
    "update",
    [
        message(MEMBER, None),  # a member's message is OpenClaw's, once its channel opens
        message(OWNER, CHAT_TAB),  # the owner's words to the model
        message(OWNER, None),
        press(OWNER, CHAT_TAB),  # a press on a reminder: the family part's
        press(MEMBER, SYSTEM),
        message(OWNER, SYSTEM, chat=MEMBER),
        {"update_id": 5, "edited_message": message(OWNER, SYSTEM)["message"]},
    ],
)
async def test_nothing_but_the_owners_system_tab_is_taken(stand, update):
    intake, journal, seen, _, conn = stand
    api = Api([update])
    assert await ServicePeek(Gate(), api, intake, OWNER, journal.conn, EventLog(conn)).tick() == 0
    assert seen == []
    assert api.answered == []


@pytest.mark.parametrize(("is_open", "quiet"), [(True, False), (False, False), (True, True)])
async def test_no_peek_unless_the_channel_is_closed_for_sure(stand, is_open, quiet):
    intake, journal, _, _, conn = stand
    api = Api([press(OWNER, SYSTEM)])
    assert (
        await ServicePeek(Gate(is_open=is_open, quiet=quiet), api, intake, OWNER, journal.conn, EventLog(conn)).tick()
        == 0
    )
    assert api.offsets == []


async def test_a_failed_peek_is_logged_and_tried_again(stand):
    intake, journal, _, _, conn = stand

    class Down(Api):
        async def get_updates(self, offset, timeout):
            raise OSError("down")

    peek = ServicePeek(Gate(), Down([]), intake, OWNER, journal.conn, EventLog(conn))
    assert await peek.tick() == 0
    assert "service_peek_failed" in EventLog(conn).kinds()


# ---- the gate: the channel opens only once no peek runs ----
class Rpc:
    def __init__(self, running=False):
        self.calls, self.running_answer = [], running

    async def __call__(self, method, params):
        self.calls.append(method)
        if method == "channels.status":
            return {"channelAccounts": {"telegram": [{"running": self.running_answer}]}}
        return {}


def gate_of(tmp_path, rpc, **kw):
    source = tmp_path / "token"
    source.write_text("123:abc")
    return ChannelGate(source, tmp_path / "run" / "tg.token", rpc, EventLog.__new__(EventLog), **kw)


async def test_the_gate_opens_only_after_a_running_peek(tmp_path, monkeypatch):
    rpc = Rpc()
    gate = gate_of(tmp_path, rpc)
    monkeypatch.setattr(gate.events, "log", lambda *a, **k: None, raising=False)
    await gate.lock.acquire()  # a peek is asking Telegram
    opening = asyncio.create_task(gate.open())
    await asyncio.sleep(0.05)
    assert not gate.token_file.exists()
    assert rpc.calls == []
    gate.lock.release()
    assert await asyncio.wait_for(opening, 5)
    assert gate.token_file.exists()
    assert not gate.quiet


async def test_the_gate_is_quiet_only_once_a_close_is_confirmed(tmp_path, monkeypatch):
    async def no_wait(_):
        return None

    rpc = Rpc(running=True)
    gate = gate_of(tmp_path, rpc, stop_wait=0.0, sleep=no_wait)
    monkeypatch.setattr(gate.events, "log", lambda *a, **k: None, raising=False)
    assert not gate.quiet  # nothing is known at first
    assert not await gate.close()  # still running: unconfirmed
    assert not gate.quiet
    rpc.running_answer = False
    assert await gate.close()
    assert gate.quiet


@pytest.mark.parametrize("update_id", ["900", None])
async def test_openclaw_delivering_the_peeked_text_later_changes_nothing(stand, update_id):
    """Review of 1b-7b-3, M1: the plugin names the real update id only while it remembers the update."""
    intake, journal, seen, _, conn = stand
    await ServicePeek(Gate(), Api([message(OWNER, SYSTEM)]), intake, OWNER, journal.conn, EventLog(conn)).tick()
    facts = {"sender_id": str(OWNER), "chat_id": str(OWNER), "message_id": "50", "text": "status",
             "thread_id": str(SYSTEM), "update_id": update_id}  # fmt: skip
    await intake.dispatch(facts)
    assert len(seen) == 1


async def test_a_full_window_is_logged(stand):
    """Review of 1b-7b-3, I3: with no offset Telegram gives the oldest 100; the owner's press may be past them."""
    intake, journal, _, _, conn = stand
    backlog = [message(MEMBER, None, update_id=1000 + n, message_id=n + 1) for n in range(100)]
    raised, limited, now = [], [True], [1000.0]
    alerts = SimpleNamespace(raise_=lambda name: raised.append(name) or not limited[0])
    api = Api(backlog)
    peek = ServicePeek(Gate(), api, intake, OWNER, journal.conn, EventLog(conn), alerts=alerts, mono=lambda: now[0])
    for _ in range(3):  # every 3 s, while the gateway is down
        await peek.tick()
    assert EventLog(conn).kinds().count("service_peek_full") == 1
    assert raised == []  # a restart with many messages waiting is over in a moment
    now[0] += WAITED_SECONDS
    await peek.tick()  # the owner presses and nothing happens (#375), but heard of another such day hours ago
    limited[0] = False
    for _ in range(3):
        await peek.tick()
    assert raised == ["service_peek_full"] * 2
    api.updates = []
    await peek.tick()
    api.updates = backlog
    await peek.tick()
    assert EventLog(conn).kinds().count("service_peek_full") == 2


@pytest.mark.parametrize(
    ("bot", "presser", "taken"), [("service", OWNER, 1), ("family", OWNER, 0), ("service", MEMBER, 0)]
)
async def test_a_press_on_a_status_line_too_old_for_telegram_is_known_by_its_button(stand, bot, presser, taken):
    """#376: of an old message Telegram tells only the chat and the id, so the press names no tab."""
    intake, journal, seen, events, conn = stand
    conn.execute(
        "INSERT INTO outbound(idempotency_key, origin, method, chat_id, payload, state, created_at, updated_at, "
        "telegram_message_id, bot) VALUES ('status:1', 'core', 'sendMessage', ?, '{}', 'CONFIRMED', 'x', 'x', 40, ?)",
        (OWNER, bot),
    )
    conn.execute(
        "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) "
        "VALUES (?, 'resume', ?, 'status:1', 1e12)",
        ("a" * 32, OWNER),
    )
    update = press(presser, None)
    update["callback_query"]["message"] = {"message_id": 40, "date": 0, "chat": {"id": presser, "type": "private"}}
    api = Api([update])
    peek = ServicePeek(Gate(), api, intake, OWNER, journal.conn, events)
    assert await peek.tick() == taken
    assert await peek.tick() == 0  # once
    assert len(seen) == len(api.answered) == taken


# ---- #557: a member who writes while the channel is closed for long hears that Klepa is not here ---------------------
NOW = 1797320655  # each message's date


def telling(stand, updates, *, now, closed=3600):
    """A peek at these updates `now`, the channel closed for so long, and the texts sent so far as (chat, text)."""
    intake, journal, _, events, conn = stand
    clock = Clock(now)
    intake.queue.clock = clock
    outbox = Outbox(conn, None, events)
    peek = ServicePeek(Gate(), Api(updates), intake, OWNER, journal.conn, events, members={OWNER, MEMBER},
                       tell=functools.partial(intake.queue.closed_reply, outbox, "not here"),
                       clock=clock, mono=clock)  # fmt: skip
    peek.closed_at = now - closed

    def sent():
        rows = conn.execute("SELECT chat_id, payload FROM outbound WHERE method = 'sendMessage' ORDER BY id")
        return [(row[0], json.loads(row[1])["text"]) for row in rows]

    return peek, clock, sent


async def test_a_member_who_wrote_long_ago_hears_it_once(stand):
    peek, clock, sent = telling(stand, [message(MEMBER, None), message(MEMBER, None, message_id=51, update_id=902)],
                                now=NOW + 60)  # fmt: skip
    await peek.tick()
    assert sent() == []  # a short stop is not worth a word
    clock.advance(60)
    await peek.tick()
    await peek.tick()
    clock.advance(3600)
    await peek.tick()
    assert sent() == [(MEMBER, "not here")]
    assert stand[1].get(synthetic_update_id(MEMBER, 50)) is None  # nothing is taken: OpenClaw gets it as ever


async def test_a_new_message_after_the_notice_is_told_again_but_not_within_ten_minutes(stand):
    updates = [message(MEMBER, None)]
    peek, clock, sent = telling(stand, updates, now=NOW + 120)
    await peek.tick()
    later = message(MEMBER, None, message_id=52, update_id=903)
    later["message"]["date"] = NOW + 180
    updates.append(later)
    peek.api.updates = updates
    clock.advance(300)
    await peek.tick()
    assert len(sent()) == 1
    clock.advance(400)
    await peek.tick()
    assert len(sent()) == 2


async def test_a_voice_message_counts_and_a_stranger_a_group_and_the_system_tab_do_not(stand):
    voice = message(MEMBER, None)
    voice["message"].pop("text")
    voice["message"]["voice"] = {"file_id": "f", "duration": 1}
    others = [message(999, None, update_id=904), message(MEMBER, None, chat=-5, update_id=905), message(OWNER, SYSTEM)]
    peek, _, sent = telling(stand, [voice, *others], now=NOW + 300)
    await peek.tick()
    assert sent() == [(MEMBER, "not here")]


async def test_a_message_openclaw_had_delivered_is_not_told(stand):
    """Its last batch is confirmed only by its next poll: Telegram gives an answered message again."""
    stand[1].append_batch([message(MEMBER, None)], "2026-12-15T00:00:00Z")
    peek, _, sent = telling(stand, [message(MEMBER, None)], now=NOW + 300)
    await peek.tick()
    assert sent() == []


async def test_what_came_in_the_night_gets_no_word_before_its_answer(stand):
    """The review's I1: an old message, and a channel closed only since Core's start."""
    peek, clock, sent = telling(stand, [message(MEMBER, None)], now=NOW + 4 * 3600)
    peek.closed_at = None
    await peek.tick()
    clock.advance(100)
    await peek.tick()
    assert sent() == []
    peek.gate.is_open = True  # it opened, and closed again
    await peek.tick()
    peek.gate.is_open = False
    clock.advance(60)
    await peek.tick()
    assert sent() == []
    clock.advance(120)
    await peek.tick()
    assert sent() == [(MEMBER, "not here")]


async def test_a_pin_or_a_new_tab_is_nothing_to_answer(stand):
    """The review's I3."""
    updates = []
    for number, extra in enumerate(({"forum_topic_created": {"name": "x"}}, {"pinned_message": {"message_id": 1}})):
        service = message(MEMBER, None, message_id=60 + number, update_id=910 + number)
        service["message"].pop("text")
        service["message"] |= extra
        updates.append(service)
    peek, _, sent = telling(stand, updates, now=NOW + 300)
    await peek.tick()
    assert sent() == []


async def test_the_word_is_a_reply_in_the_messages_own_tab(stand):
    peek, _, _ = telling(stand, [message(MEMBER, 9)], now=NOW + 300)
    await peek.tick()
    payload = json.loads(stand[4].execute("SELECT payload FROM outbound").fetchone()[0])
    assert (payload["thread"], payload["reply_to"]) == (9, 50)


async def test_a_word_that_fails_holds_up_nothing(stand):
    peek, _, _ = telling(stand, [message(MEMBER, None), press(OWNER, SYSTEM)], now=NOW + 300)

    def broken(*args):
        raise ValueError

    peek.tell = broken
    assert await peek.tick() == 1
    assert stand[4].execute("SELECT COUNT(*) FROM event_log WHERE kind = 'closed_channel_failed'").fetchone()[0] == 1
