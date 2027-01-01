"""The status card (#858): one silent, pinned message that Core edits; a message of its own only when something is
wrong (docs/architecture.md: The status card)."""

import asyncio
import json
import time
from contextlib import closing

import pytest

from helpers import BASE_CONFIG, OWNER, wait_until
from klepa_core import db, statuscard
from klepa_core.events import EventLog
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.health import Health, Probe
from klepa_core.host.supervisor import GatewayState
from klepa_core.journal import InboundJournal
from klepa_core.servicebot import BUTTON_TTL_SECONDS, CARD_AGAIN_SECONDS, ServiceBot


class Stand:
    def __init__(self, cfg, conn, api, tg, journal):
        self.conn, self.tg, self.api, self.probe = conn, tg, api, Probe(True)
        self.events = EventLog(conn)
        self.now = time.time()
        self.outbox = Outbox(conn, api, self.events, clock=lambda: self.now, bot="service")
        self.health = Health(cfg, conn, journal, clock=lambda: self.now, sleep_disabled=lambda: True)
        self.cfg = cfg
        self.bot = self.again()

    def again(self):
        """Core starts again on the same database."""

        async def look():
            return self.probe

        self.bot = ServiceBot(
            self.cfg, self.api, self.conn, self.outbox, self.health, self.events, probe=look, clock=lambda: self.now
        )
        return self.bot

    async def settle(self):
        """What the outbox and the card's loop do in the seconds after."""
        for _ in range(3):
            await self.outbox.send_due()
            await self.bot.tend_card()
        await self.outbox.send_due()

    async def morning(self, day):
        self.now += 24 * 3600
        await self.bot.send_daily_line(day)
        await self.settle()

    async def press(self, message, label, keyboard=None):
        rows = keyboard or (self.tg.edited[-1] if self.tg.edited else self.tg.sent[-1]["params"])["reply_markup"]
        data = next(b["callback_data"] for row in rows["inline_keyboard"] for b in row if b["text"] == label)
        self.tg.press(OWNER, message, data)
        await self.deliver()

    async def deliver(self):
        updates = await self.api.get_updates(None, 0)
        for update in updates:
            await self.bot.handle(update)
        await self.api.get_updates(updates[-1]["update_id"] + 1, 0)
        await self.settle()

    @property
    def pins(self):
        return [(method, params["message_id"]) for method, params in self.tg.pins]

    def state(self):
        return json.loads(self.conn.execute("SELECT value FROM host_setting WHERE key = 'status_card'").fetchone()[0])


@pytest.fixture
def stand(make_config, service_api, service_tg, tmp_path):
    cfg = make_config(text=BASE_CONFIG.replace('daily_line_at = "off"', 'daily_line_at = "09:00"'))
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    db.seed(conn, cfg)
    conn.execute("INSERT INTO service_binding(person_id, chat_id, bound_at) VALUES ('owner', ?, 't')", (OWNER,))
    return Stand(cfg, conn, service_api, service_tg, InboundJournal(tmp_path / "inbound.db"))


async def test_when_all_is_well_one_silent_card_is_pinned_and_then_only_edited(stand):
    await stand.morning("2026-10-05")
    (card,) = stand.tg.sent
    assert card["params"]["disable_notification"] is True
    assert card["params"]["text"].startswith("✅ All good\nChecked ")
    message = card["message"]["message_id"]
    assert stand.pins == [("pinChatMessage", message)]
    assert stand.tg.pins[0][1]["disable_notification"] is True
    for day in ("2026-10-06", "2026-10-07"):
        await stand.morning(day)
    assert len(stand.tg.sent) == 1
    assert len(stand.pins) == 1
    assert [edit["message_id"] for edit in stand.tg.edited] == [message] * 2
    texts = {edit["text"] for edit in stand.tg.edited}
    assert len(texts) == 2  # each says when it was checked
    assert [b["text"] for b in stand.tg.edited[-1]["reply_markup"]["inline_keyboard"][0]] == ["Status"]


async def test_a_trouble_comes_as_a_message_of_its_own_and_the_card_says_it_too(stand):
    await stand.morning("2026-10-05")
    stand.probe = Probe(False, "OSError")
    await stand.morning("2026-10-06")
    _, message = stand.tg.sent
    assert "disable_notification" not in message["params"]
    assert message["params"]["text"].startswith("⚠️ Needs attention\n\n• The documents folder is not available")
    assert "Free on the disk" not in message["params"]["text"]
    assert stand.tg.edited[-1]["text"].startswith("⚠️ Needs attention\nChecked ")
    await stand.press(message["message"], "Status", message["params"]["reply_markup"])
    assert len(stand.tg.sent) == 3  # its button answers under it


async def test_what_the_attention_list_tells_is_not_told_twice(stand):
    await stand.morning("2026-10-05")
    stand.conn.execute(
        "INSERT INTO evidence(id, space_id, kind, received_at, channel, chat_id, message_id, update_id, "
        "authenticated_subject, ingest_key, state) VALUES ('e', 'shared', 'file', 't', 'telegram', 1, 1, 1, 'owner', "
        "'k', 'failed')"
    )
    await stand.morning("2026-10-06")
    assert len(stand.tg.sent) == 1
    assert "Files that could not be read: 1." in stand.tg.edited[-1]["text"]


async def test_a_press_on_the_card_edits_it_in_place_again_and_again(stand):
    await stand.morning("2026-10-05")
    message = stand.tg.sent[0]["message"]
    for count in (1, 2, 3):
        stand.now += 60
        await stand.press(message, "Status")
        assert len(stand.tg.edited) == count
    assert len(stand.tg.sent) == 1
    assert stand.tg.unbuttoned == []  # new buttons come with the text: nothing is greyed
    assert [answer.get("text") for answer in stand.tg.answered] == [None] * 3


@pytest.mark.parametrize("channel", [False, True])
async def test_a_dead_button_on_the_card_shows_the_status_and_does_nothing_else(stand, channel):
    """The Mac was off for a week, or a restore voided the buttons: the card must never have only dead ones."""

    class Paused:
        gave_up = False
        paused, state, pauses = False, GatewayState.RUNNING, 0

        def pause(self):
            self.pauses += 1

    stand.bot.supervisor, stand.bot.channel = Paused(), channel
    await stand.morning("2026-10-05")
    stand.now += BUTTON_TTL_SECONDS + 1
    for _ in range(2):
        await stand.press(stand.tg.sent[0]["message"], "Pause", stand.tg.sent[0]["params"]["reply_markup"])
    assert stand.bot.supervisor.pauses == 0
    assert len(stand.tg.edited) == 2
    assert len(stand.tg.sent) == 1  # no "button expired"
    assert stand.tg.unbuttoned == []


async def test_a_press_right_after_the_card_came_is_the_cards(stand):
    await stand.bot.send_daily_line("2026-10-05")
    await stand.outbox.send_due()  # sent, and the loop has not looked yet
    await stand.press(stand.tg.sent[0]["message"], "Status")
    assert len(stand.tg.sent) == 1
    assert len(stand.tg.edited) == 1
    assert len(stand.pins) == 1


@pytest.mark.parametrize(
    "description", ["Bad Request: message to edit not found", "Bad Request: message can't be edited"]
)
async def test_a_card_that_is_gone_comes_again_silently_once(stand, description):
    await stand.morning("2026-10-05")
    stand.tg.fail("editMessageText", status=400, description=description)
    await stand.morning("2026-10-06")
    first, second = stand.tg.sent
    assert second["params"]["disable_notification"] is True
    assert stand.pins == [("pinChatMessage", item["message"]["message_id"]) for item in (first, second)]
    await stand.morning("2026-10-07")
    assert len(stand.tg.sent) == 2
    assert stand.tg.edited[-1]["message_id"] == second["message"]["message_id"]


def gone(stand):
    stand.tg.fail("editMessageText", status=400, description="Bad Request: message to edit not found")


async def test_status_after_the_card_was_deleted_brings_one_card_and_it_is_the_answer(stand):
    """#865: the answer, and five seconds later a second, silent card, which got the pin."""
    await stand.morning("2026-10-05")
    gone(stand)
    stand.tg.add_text(OWNER, "/status")
    await stand.deliver()
    old, answer = stand.tg.sent
    message = answer["message"]["message_id"]
    assert "disable_notification" not in answer["params"]
    assert stand.pins == [("pinChatMessage", item["message"]["message_id"]) for item in (old, answer)]
    await stand.press(answer["message"], "Status", answer["params"]["reply_markup"])
    await stand.morning("2026-10-06")
    assert [edit["message_id"] for edit in stand.tg.edited] == [message] * 2
    assert len(stand.tg.sent) == 2
    assert len(stand.pins) == 2


async def test_a_second_status_before_the_loop_looks_is_the_one_card(stand):
    await stand.morning("2026-10-05")
    gone(stand)
    for key in ("status:1", "status:2"):
        assert await stand.bot.send_status(key)
        await stand.outbox.send_due()
    await stand.settle()
    assert len(stand.tg.sent) == 3  # each question has its answer
    assert not [item for item in stand.tg.sent[1:] if "disable_notification" in item["params"]]
    assert [message for _, message in stand.pins[1:]] == [stand.tg.sent[2]["message"]["message_id"]]


async def test_an_answer_still_on_its_way_becomes_the_card_when_it_arrives(stand):
    await stand.morning("2026-10-05")
    gone(stand)
    stand.tg.fail("sendMessage", status=429, description="Too Many Requests", retry_after=60)
    await stand.bot.send_status("status:1")
    await stand.settle()
    assert len(stand.tg.sent) == 1
    stand.now += 61
    await stand.settle()
    assert len(stand.tg.sent) == 2
    assert stand.pins[-1] == ("pinChatMessage", stand.tg.sent[1]["message"]["message_id"])


async def test_a_check_right_after_the_card_was_found_gone_takes_the_answer(stand):
    """Review of #865: 09:00 came before the loop had looked, and brought the second card after all."""
    await stand.morning("2026-10-05")
    gone(stand)
    await stand.bot.send_status("status:1")
    await stand.outbox.send_due()
    await stand.bot.send_daily_line("2026-10-06")
    await stand.settle()
    _, answer = stand.tg.sent
    message = answer["message"]["message_id"]
    assert stand.pins[1:] == [("pinChatMessage", message)]
    assert [edit["message_id"] for edit in stand.tg.edited] == [message]


async def test_an_answer_replaced_while_it_waits_is_still_an_answer(stand):
    await stand.morning("2026-10-05")
    gone(stand)
    stand.tg.fail("sendMessage", status=429, description="Too Many Requests", retry_after=60)
    await stand.bot.send_status("status:1")
    await stand.settle()
    await stand.bot.send_daily_line("2026-10-06")
    stand.now += 61
    await stand.settle()
    assert len(stand.tg.sent) == 2
    assert "disable_notification" not in stand.tg.sent[1]["params"]


async def test_a_lost_answer_is_not_waited_for(stand):
    await stand.morning("2026-10-05")
    gone(stand)
    stand.tg.fail("sendMessage", drop=True)
    await stand.bot.send_status("status:1")
    await stand.settle()
    _, card = stand.tg.sent
    assert card["params"]["disable_notification"] is True
    assert stand.pins[-1] == ("pinChatMessage", card["message"]["message_id"])


async def test_an_answer_of_yesterday_does_not_become_the_card(stand):
    """It says how things were then, and may be gone too."""
    await stand.morning("2026-10-05")
    await stand.bot.send_status("status:1")
    await stand.settle()
    gone(stand)
    await stand.morning("2026-10-06")
    assert len(stand.tg.sent) == 3
    assert stand.tg.sent[2]["params"]["disable_notification"] is True
    assert stand.pins[-1] == ("pinChatMessage", stand.tg.sent[2]["message"]["message_id"])


async def test_a_question_while_the_card_is_being_sent_is_answered(stand):
    await stand.bot.send_daily_line("2026-10-05")
    key = stand.state()["key"]
    stand.conn.execute("UPDATE outbound SET state = 'SENDING' WHERE idempotency_key = ?", (key,))
    stand.tg.add_text(OWNER, "/start")
    await stand.deliver()
    assert len(stand.tg.sent) == 1
    assert stand.state()["key"] == key  # the card is the one on its way


async def test_another_refusal_is_no_reason_for_a_second_card(stand):
    await stand.morning("2026-10-05")
    stand.tg.fail("editMessageText", status=400, description="Bad Request: message is too long")
    await stand.morning("2026-10-06")
    stand.tg.fail("editMessageText", status=403, description="Forbidden: bot was blocked by the user")
    await stand.morning("2026-10-07")
    await stand.morning("2026-10-08")
    assert len(stand.tg.sent) == 1
    assert len(stand.tg.edited) == 1


async def test_core_started_again_keeps_the_card(stand):
    await stand.bot.send_daily_line("2026-10-05")
    await stand.outbox.send_due()  # Core stops before the loop saw it arrive
    stand.again()
    await stand.settle()
    assert len(stand.pins) == 1
    await stand.morning("2026-10-06")
    assert len(stand.tg.sent) == 1
    assert len(stand.tg.edited) == 1


async def test_a_card_that_never_left_comes_the_next_day_and_only_once(stand):
    stand.tg.fail("sendMessage", drop=True)  # it may have arrived: never sent again by itself
    await stand.morning("2026-10-05")
    assert stand.tg.sent == []
    await stand.morning("2026-10-06")
    assert len(stand.tg.sent) == 1
    assert stand.tg.sent[0]["params"]["text"].startswith("✅ All good")  # the lost card is no lost message


async def test_a_card_waiting_for_the_network_is_replaced_by_the_fresh_one(stand):
    await stand.bot.send_daily_line("2026-10-05")
    stand.now += 24 * 3600
    await stand.bot.send_daily_line("2026-10-06")
    await stand.settle()
    assert len(stand.tg.sent) == 1


async def test_a_late_edit_never_covers_a_newer_one(stand):
    await stand.morning("2026-10-05")
    stand.tg.fail("editMessageText", status=429, description="Too Many Requests", retry_after=100000)
    await stand.morning("2026-10-06")  # waits
    await stand.morning("2026-10-07")
    stand.now += 200000
    await stand.settle()
    assert len(stand.tg.edited) == 1
    # one that was on its way while a newer one was queued, and fell back to waiting
    late = stand.state()["key"]
    await stand.morning("2026-10-08")
    stand.conn.execute(
        "UPDATE outbound SET state = 'RETRY_WAIT', next_attempt_at = 0 WHERE idempotency_key = ?", (late,)
    )
    await stand.bot.tend_card()
    await stand.outbox.send_due()
    assert len(stand.tg.edited) == 2


async def test_an_older_edit_is_dropped_even_before_the_loop_looks(stand):
    """Review 2: "all good" with Pause came two seconds after "paused" with Resume."""
    await stand.morning("2026-10-05")
    await stand.morning("2026-10-06")
    older = stand.state()["key"]
    await stand.morning("2026-10-07")
    stand.conn.execute(
        "UPDATE outbound SET state = 'RETRY_WAIT', next_attempt_at = 0 WHERE idempotency_key = ?", (older,)
    )
    await stand.outbox.send_due()
    assert len(stand.tg.edited) == 2
    assert stand.outbox.error(older) == "withdrawn"


async def test_a_refused_pin_is_tried_with_the_next_edit(stand):
    stand.tg.fail("pinChatMessage", status=400, description="Bad Request: no")
    await stand.morning("2026-10-05")
    assert stand.pins == []
    await stand.morning("2026-10-06")
    await stand.morning("2026-10-07")
    assert stand.pins == [("pinChatMessage", stand.tg.sent[0]["message"]["message_id"])]


async def test_another_bots_card_is_never_edited(stand):
    """Message ids are each bot's own: after a change of bot the number may be any message of the new one."""
    await stand.morning("2026-10-05")
    stand.api.bot_id = "789"
    await stand.morning("2026-10-06")
    assert stand.tg.edited == []
    assert len(stand.tg.sent) == 2


async def test_a_card_moves_into_the_system_tab_once_there_is_one(stand):
    """One-bot mode: Telegram gave no tab at first, so the card went into the conversation, marked."""

    class Topics:
        made, started, enabled = None, True, True

        async def thread(self, chat_id, purpose):
            return self.made

        def stored(self, chat_id, purpose):
            return self.made

    stand.api.topics = Topics()
    stand.outbox.topic, stand.outbox.mark = "service", "SYSTEM "
    await stand.morning("2026-10-05")
    await stand.morning("2026-10-06")
    assert stand.tg.sent[0]["params"]["text"].startswith("SYSTEM ✅ All good")
    assert stand.tg.edited[0]["text"].startswith("SYSTEM ✅ All good")
    stand.tg.topics[7] = OWNER
    Topics.made = 7
    await stand.morning("2026-10-07")
    await stand.morning("2026-10-08")
    old, new = stand.tg.sent
    assert new["params"]["message_thread_id"] == 7
    assert new["params"]["disable_notification"] is True
    assert ("unpinChatMessage", old["message"]["message_id"]) in stand.pins
    assert stand.tg.edited[-1]["text"].startswith("✅ All good")
    assert stand.tg.edited[-1]["message_id"] == new["message"]["message_id"]
    Topics.started = Topics.enabled = False  # Core started before the network: nothing is known of the tabs yet
    await stand.morning("2026-10-09")
    assert len(stand.tg.sent) == 2
    Topics.started = True  # the owner turned the tabs off
    Topics.thread = lambda self, chat_id, purpose: asyncio.sleep(0)
    await stand.morning("2026-10-10")
    await stand.morning("2026-10-11")
    assert len(stand.tg.sent) == 3
    assert stand.tg.sent[2]["params"]["text"].startswith("SYSTEM ")
    assert stand.tg.edited[-1]["text"].startswith("SYSTEM ")


async def test_status_in_words_answers_below_and_refreshes_the_card(stand):
    await stand.morning("2026-10-05")
    stand.now += 60
    stand.tg.add_text(OWNER, "/status")
    await stand.deliver()
    assert len(stand.tg.sent) == 2
    assert "disable_notification" not in stand.tg.sent[1]["params"]
    assert stand.tg.sent[1]["params"]["text"] == stand.tg.edited[-1]["text"]
    assert len(stand.pins) == 1


async def test_a_status_before_the_first_card_becomes_it(stand):
    assert await stand.bot.send_status("status:system-tab")
    assert not await stand.bot.send_status("status:system-tab")
    await stand.settle()
    assert len(stand.tg.sent) == 1
    assert "disable_notification" not in stand.tg.sent[0]["params"]  # the owner asked, or it is the first start
    assert len(stand.pins) == 1


async def test_start_brings_a_new_card_and_unpins_the_old(stand):
    """The owner cleared the chat: Telegram tells the bot nothing, and its edits go on into the void."""
    await stand.morning("2026-10-05")
    stand.tg.add_text(OWNER, "/start")
    await stand.deliver()
    old, new = (item["message"]["message_id"] for item in stand.tg.sent)
    assert sorted(stand.pins[1:]) == [("pinChatMessage", new), ("unpinChatMessage", old)]
    await stand.morning("2026-10-06")
    assert stand.tg.edited[-1]["message_id"] == new
    assert len(stand.tg.sent) == 2


async def test_a_start_that_comes_twice_brings_one_card(stand):
    stand.tg.add_text(OWNER, "/start")
    (update,) = await stand.api.get_updates(None, 0)
    await stand.bot.handle(update)
    await stand.bot.handle(update)
    await stand.settle()
    await stand.bot.handle(update)
    await stand.settle()
    assert len(stand.tg.sent) == 1
    assert len(stand.pins) == 1


async def test_a_lost_answer_that_was_to_be_the_card_is_no_lost_message(stand):
    stand.tg.fail("sendMessage", drop=True)
    await stand.bot.send_status("status:system-tab")
    await stand.settle()
    await stand.morning("2026-10-06")
    assert [item["params"]["text"][:10] for item in stand.tg.sent] == ["✅ All good"]


@pytest.mark.parametrize("fields", [{"of_a_later_version": 1}, {"chat_id": None}, None])
async def test_a_state_this_version_cannot_read_harms_nothing(stand, fields):
    """After a rollback to an older Core, or a restore under one."""
    await stand.morning("2026-10-05")
    value = {**stand.state(), **fields} if fields else "?"
    if fields == {"chat_id": None}:
        del value["chat_id"]
    stand.conn.execute("UPDATE host_setting SET value = ? WHERE key = 'status_card'", (json.dumps(value),))
    await stand.morning("2026-10-06")
    assert len(stand.tg.sent) == (1 if fields == {"of_a_later_version": 1} else 2)
    stand.conn.execute("UPDATE host_setting SET value = ? WHERE key = 'status_card'", (json.dumps(value),))
    statuscard.restored(stand.conn)
    card = statuscard.load(stand.conn, stand.api.bot_id, OWNER)
    assert (card is None) == (fields != {"of_a_later_version": 1})


async def test_without_a_daily_check_there_is_no_card(stand, make_config):
    stand.cfg = make_config()  # daily_line_at = "off"
    stand.again()
    for key in ("status:1", "status:2"):
        assert await stand.bot.send_status(key)
    await stand.settle()
    assert len(stand.tg.sent) == 2
    assert stand.pins == []


async def test_after_a_restore_a_new_card_comes_once_klepa_runs(stand):
    """The snapshot's card may be an old one, unpinned since, whose edits nobody sees; and its buttons are void."""
    await stand.morning("2026-10-05")
    old = stand.tg.sent[0]["message"]["message_id"]
    statuscard.restored(stand.conn)

    class Host:
        gave_up = False
        paused, state = False, GatewayState.STARTING

    stand.again()
    stand.bot.on_restore_done = lambda: None  # the hold: no card, and no «Leave the restore» on it for good
    await stand.settle()
    assert await stand.bot.send_status("status:1")
    await stand.settle()
    assert (len(stand.tg.sent), len(stand.tg.edited)) == (2, 0)
    stand.again().supervisor = Host()
    await stand.settle()
    assert len(stand.tg.sent) == 2  # "Klepa is starting" is nothing to put on it
    Host.state = GatewayState.RUNNING
    await stand.settle()
    assert len(stand.tg.sent) == 3
    assert stand.tg.sent[2]["params"]["disable_notification"] is True
    new = stand.tg.sent[2]["message"]["message_id"]
    assert sorted(stand.pins[1:]) == [("pinChatMessage", new), ("unpinChatMessage", old)]


def test_a_restore_of_a_snapshot_without_a_card_leaves_nothing(tmp_path):
    with closing(db.connect(tmp_path / "core.db")) as conn:
        db.migrate(conn)
        statuscard.restored(conn)
        assert conn.execute("SELECT 1 FROM host_setting WHERE key = 'status_card'").fetchone() is None


async def test_a_card_made_during_a_start_is_edited_once_klepa_is_up(stand):
    """After a boot late in the morning, or a press of Resume, it would say "is starting" until the next day."""

    class Host:
        gave_up = False
        paused, state = False, GatewayState.STARTING

    stand.again().supervisor = Host()
    stand.health.host_state = lambda: f"host_{Host.state.value.lower()}"
    await stand.morning("2026-10-05")
    assert "Klepa is starting" in stand.tg.sent[0]["params"]["text"]
    assert stand.tg.edited == []
    Host.state = GatewayState.RUNNING
    await stand.settle()
    await stand.settle()
    (edit,) = stand.tg.edited
    assert edit["text"].startswith("✅ All good")
    assert len(stand.tg.sent) == 1


async def test_a_card_out_of_date_is_edited_at_once_and_only_then(stand):
    """#999: the line about a slow Telegram comes and goes with it, not with the next morning's check."""
    await stand.morning("2026-10-05")
    await stand.settle()
    line = stand.bot.cfg.locale.service_text("trouble_telegram_slow")
    for slow in (True, False):
        stand.health.telegram_slow = lambda slow=slow: slow
        await stand.settle()
        await stand.settle()
        await stand.settle()
        assert (line in stand.tg.edited[-1]["text"]) is slow
    assert (len(stand.tg.edited), len(stand.tg.sent)) == (2, 1)


async def test_the_line_goes_though_core_started_anew_or_the_edit_was_not_answered(stand, monkeypatch):
    """#999: otherwise it would stand there until the next morning."""
    await stand.morning("2026-10-05")
    line = stand.bot.cfg.locale.service_text("trouble_telegram_slow")
    stand.health.telegram_slow = lambda: True
    await stand.settle()
    await stand.settle()
    assert line in stand.tg.edited[-1]["text"]
    stand.again()  # a new Core knows of no slow time
    stand.health.telegram_slow = lambda: False
    monkeypatch.setattr("klepa_core.telegram.client.SEND_SECONDS", 0.1)
    stand.tg.fail("editMessageText", status=200, hold=0.3)
    await stand.settle()
    stand.now += CARD_AGAIN_SECONDS
    await stand.settle()
    await stand.settle()
    assert line not in stand.tg.edited[-1]["text"]
    [state] = stand.bot.conn.execute("SELECT state FROM outbound ORDER BY id DESC LIMIT 1").fetchone()
    assert state == "CONFIRMED"


async def test_edits_nobody_answers_are_few(stand, monkeypatch):
    """#999: each holds the service bot's other sends for a minute."""
    await stand.morning("2026-10-05")
    monkeypatch.setattr("klepa_core.telegram.client.SEND_SECONDS", 0.02)
    stand.tg.fail("editMessageText", status=200, hold=0.1, times=100)
    stand.health.telegram_slow = lambda: True
    tried, call = [], stand.api.call

    async def counted(method, params, **options):
        """Counted where Klepa tries: on a slow machine an edit's 20 ms can be over before it is at Telegram (#1276)."""
        tried.append(method)
        return await call(method, params, **options)

    monkeypatch.setattr(stand.api, "call", counted)
    for _ in range(20):  # twenty minutes
        stand.now += 60
        await stand.outbox.send_due()
        await stand.bot.tend_card()
    assert tried.count("editMessageText") in (2, 3)


async def test_the_loop_pins_the_card_by_itself(stand, monkeypatch):
    monkeypatch.setattr("klepa_core.servicebot.CARD_CHECK_SECONDS", 0.01)
    await stand.bot.send_daily_line("2026-10-05")
    stop = asyncio.Event()
    tasks = [asyncio.create_task(stand.outbox.run(stop)), asyncio.create_task(stand.bot.card_forever(stop))]
    try:
        await wait_until(lambda: len(stand.pins) == 1)
    finally:
        stop.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 5)
