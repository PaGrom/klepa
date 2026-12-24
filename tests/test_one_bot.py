"""One-bot mode (docs/architecture.md: Service bot and health; the owner, 2026-12-13): the service part lives in the
family bot's System tab in the owner's chat. The family poller hands it what is its own: a message in that tab, a
reply to one of its messages, a press of its buttons. The model never sees any of it."""

import asyncio
import sqlite3
from contextlib import closing

import pytest

from channelcore import channel_run_until, model_turns
from helpers import BASE_CONFIG, MEMBER, OWNER, in_family, query
from klepa_core import db
from klepa_core.app import init_layout
from klepa_core.locale import load_locale
from klepa_core.restore import Report

EN = load_locale("en")


def one_bot_cfg(channel_config, *, daily_line_at="00:00"):
    cfg = channel_config(base=in_family(BASE_CONFIG, daily_line_at=daily_line_at))
    init_layout(cfg)
    return cfg


def system_tab(fake_tg):
    """The System tab's thread: threads are numbered in the order the tabs were made."""
    made = zip(sorted(fake_tg.topics), fake_tg.created_topics, strict=True)
    return next(thread for thread, (chat, name) in made if chat == OWNER and name == "System")


def lines(fake_tg):
    """Status lines: they come with the Status button."""

    def status(item):
        rows = (item["params"].get("reply_markup") or {}).get("inline_keyboard") or [[{}]]
        return rows[0][0].get("text") == "Status"

    return [item for item in fake_tg.sent if status(item)]


def journal_states(cfg):
    with closing(sqlite3.connect(cfg.journal_path)) as conn:
        return [row[0] for row in conn.execute("SELECT state FROM inbound_update ORDER BY update_id")]


def journal_notes(cfg):
    with closing(sqlite3.connect(cfg.journal_path)) as conn:
        return [row[0] for row in conn.execute("SELECT note FROM inbound_update ORDER BY update_id")]


async def test_the_status_card_comes_into_the_system_tab_and_is_pinned(
    fake_tg, make_config, channel_config, monkeypatch
):
    """The first start brings one card, whether the daily check or the tab's first status comes first."""
    cfg = one_bot_cfg(channel_config)
    monkeypatch.setattr("klepa_core.servicebot.CARD_CHECK_SECONDS", 0.05)
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: bool(fake_tg.pins))
    (card,) = lines(fake_tg)
    assert card["params"]["message_thread_id"] == system_tab(fake_tg)
    assert not card["params"]["text"].startswith("🔧")
    assert [params["message_id"] for _, params in fake_tg.pins] == [card["message"]["message_id"]]
    assert [name for _, name in fake_tg.created_topics] == ["System"]
    assert [icon for _, _, icon in fake_tg.topic_icons] == ["c2"]


async def test_a_message_in_the_system_tab_reaches_the_service_part(fake_tg, make_config, channel_config, monkeypatch):
    cfg = one_bot_cfg(channel_config, daily_line_at="off")  # the first start's status line is the one
    asked: list[int] = []

    def progress():
        if lines(fake_tg) and not asked:
            asked.append(system_tab(fake_tg))
            fake_tg.add_text(OWNER, "/status", message_thread_id=asked[0], is_topic_message=True)
        return len(lines(fake_tg)) == 2

    await channel_run_until(cfg, monkeypatch, fake_tg, progress)
    assert {item["params"]["message_thread_id"] for item in lines(fake_tg)} == {asked[0]}
    assert "service" in journal_notes(cfg)
    assert query(cfg, "SELECT COUNT(*) FROM event_log WHERE kind = 'unknown_topic'")[0][0] == 0


async def test_a_status_in_the_system_tab_is_no_message_from_the_family(
    fake_tg, make_config, channel_config, monkeypatch
):
    """#865: the card is written while the question it answers is still being served."""
    cfg = one_bot_cfg(channel_config, daily_line_at="off")
    asked: list[int] = []

    def progress():
        if lines(fake_tg) and not asked:
            asked.append(system_tab(fake_tg))
            fake_tg.add_text(OWNER, "/status", message_thread_id=asked[0], is_topic_message=True)
        return len(lines(fake_tg)) == 2

    await channel_run_until(cfg, monkeypatch, fake_tg, progress)
    assert not [item for item in lines(fake_tg) if "Last message from the family" in item["params"]["text"]]


async def test_a_service_button_press_reaches_the_service_part(fake_tg, make_config, channel_config, monkeypatch):
    cfg = one_bot_cfg(channel_config, daily_line_at="off")  # the first start's status line is the one
    pressed: list[str] = []

    def progress():
        if lines(fake_tg) and not pressed:
            item = lines(fake_tg)[0]
            status = item["params"]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
            fake_tg.press(OWNER, item["message"], status)
            pressed.append(status)
        return len(lines(fake_tg)) == 2

    await channel_run_until(cfg, monkeypatch, fake_tg, progress)
    assert pressed[0].startswith("klepa:")
    # channel mode: OpenClaw answered the callback; Core would say a stale button in a message of its own
    assert not [i for i in fake_tg.sent if i["params"].get("text") == EN.text("button_expired")]


async def test_without_tabs_a_reply_to_a_service_message_is_the_service_parts(
    fake_tg, make_config, channel_config, monkeypatch
):
    fake_tg.topics_allowed = False
    cfg = one_bot_cfg(channel_config, daily_line_at="off")  # the first start's status line is the one
    replied: list[int] = []

    def progress():
        if lines(fake_tg) and not replied:
            first = lines(fake_tg)[0]
            replied.append(first["message"]["message_id"])
            fake_tg.add_text(OWNER, "/status", reply_to_message=dict(first["message"]))
        return len(lines(fake_tg)) == 2

    await channel_run_until(cfg, monkeypatch, fake_tg, progress)
    mark = EN.service_text("service_mark")
    assert all(item["params"]["text"].startswith(mark) for item in lines(fake_tg))
    assert all("message_thread_id" not in item["params"] for item in lines(fake_tg))


async def test_another_members_update_never_reaches_the_service_part(fake_tg, make_config, channel_config, monkeypatch):
    cfg = one_bot_cfg(channel_config, daily_line_at="off")  # the first start's status line is the one
    sent: list[int] = []

    def progress():
        if lines(fake_tg) and not sent:
            tab = system_tab(fake_tg)
            first = lines(fake_tg)[0]
            fake_tg.add_text(MEMBER, "/status", message_thread_id=tab, is_topic_message=True)
            fake_tg.add_text(MEMBER, "/status", reply_to_message=dict(first["message"]))
            sent.append(tab)
        return bool(sent) and journal_states(cfg).count("new") == 0 and len(journal_states(cfg)) == 2

    await channel_run_until(cfg, monkeypatch, fake_tg, progress)
    assert len(lines(fake_tg)) == 1
    # channel mode (#330): a thread Klepa did not make in her chat is no topic, so both are ordinary messages
    assert journal_notes(cfg) == [None, None]


async def test_a_plain_message_still_reaches_the_model(fake_tg, make_config, channel_config, monkeypatch):
    cfg = one_bot_cfg(channel_config, daily_line_at="off")
    fake_tg.add_text(OWNER, "hello")
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: bool(model_turns(cfg)))
    # channel mode: a turn of the model's, never the service part's; which tab OpenClaw answers in is its own
    assert model_turns(cfg) == [(OWNER, None)]
    assert journal_notes(cfg) == [None]


async def test_one_bot_alerts_go_into_the_system_tab(fake_tg, make_config, channel_config, monkeypatch):
    cfg = one_bot_cfg(channel_config, daily_line_at="off")
    cfg.documents_dir.rmdir()  # its volume is not mounted
    alert = "⚠️ The documents folder is not available"
    await channel_run_until(
        cfg, monkeypatch, fake_tg, lambda: any(i["params"]["text"].startswith(alert) for i in fake_tg.sent)
    )
    item = next(i for i in fake_tg.sent if i["params"]["text"].startswith(alert))
    assert item["params"]["message_thread_id"] == system_tab(fake_tg)


async def test_one_bot_hold_lets_the_service_part_through(fake_tg, make_config, channel_config, monkeypatch):
    cfg = one_bot_cfg(channel_config, daily_line_at="off")
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    report = Report(
        epoch=1,
        generation=3,
        snapshot_at="2027-01-15T02:30:00.000+00:00",
        window_hours=7,
        hides_applied=1,
        window_messages={"member": 2},
        members=[{"name": "Owner", "role": "owner"}, {"name": "Member", "role": "member"}],
    )
    conn.execute(
        "INSERT INTO restore(epoch, at, generation, typed_generation, typed_seq, rollback, state, report) "
        "VALUES (1, 't', 3, 3, 0, 0, 'hold', ?)",
        (report.to_json(),),
    )
    conn.close()
    pressed: list[str] = []

    def report_item():
        return next((i for i in fake_tg.sent if "Snapshot #3" in i["params"]["text"]), None)

    def progress():
        item = report_item()
        if item is not None and not pressed:
            row = item["params"]["reply_markup"]["inline_keyboard"][0]
            leave = next(b["callback_data"] for b in row if b["text"] == "Leave the restore")
            fake_tg.press(OWNER, item["message"], leave)
            pressed.append(leave)
        return bool(query(cfg, "SELECT 1 FROM restore WHERE state != 'hold'"))

    await channel_run_until(cfg, monkeypatch, fake_tg, progress, timeout=30)
    assert report_item()["params"]["message_thread_id"] == system_tab(fake_tg)
    assert "answerCallbackQuery" in fake_tg.calls  # Core polls in the hold: nobody else answers the press


async def test_a_reply_to_a_marked_notice_without_a_record_is_the_service_parts(
    fake_tg, make_config, channel_config, monkeypatch
):
    """The review's I1: the watchdog's notice has no outbound row; a reply to it must not reach the model."""
    fake_tg.topics_allowed = False
    cfg = one_bot_cfg(channel_config, daily_line_at="off")
    notice = {
        "message_id": 999,
        "from": {"id": 123, "is_bot": True, "first_name": "Klepa"},
        "chat": {"id": OWNER, "type": "private"},
        "text": EN.service_text("service_mark") + "Core hung",
    }
    fake_tg.add_text(OWNER, "what happened?", reply_to_message=notice)
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: bool(lines(fake_tg)))
    assert journal_notes(cfg) == ["service"]


async def test_after_one_bot_mode_the_system_tab_is_no_conversation(
    fake_tg, make_config, install, channel_config, monkeypatch
):
    """The review's I2: back to no service part in the family bot, the old System tab is an unknown tab."""
    cfg = one_bot_cfg(channel_config)
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: bool(lines(fake_tg)))
    tab = system_tab(fake_tg)
    plain = channel_config()
    fake_tg.add_text(OWNER, "hello", message_thread_id=tab, is_topic_message=True)
    await channel_run_until(plain, monkeypatch, fake_tg, lambda: "unknown_topic" in journal_notes(plain))
    assert journal_notes(plain)[-1] == "unknown_topic"


def test_binding_a_service_bot_is_refused_in_one_bot_mode(fake_tg, make_config, capsys, channel_config):
    """The review's I3: binding would poll the family bot and lose family messages."""
    from klepa_core import __main__ as cli

    cfg = one_bot_cfg(channel_config, daily_line_at="off")
    assert cli._bind_service_bot(cfg) != 0
    assert "one-bot" in capsys.readouterr().err
    assert fake_tg.offsets_seen == []


async def test_the_system_tab_comes_with_a_status_line_once(fake_tg, make_config, channel_config, monkeypatch):
    """The owner has somewhere to write from the first start; a second start sends no second line."""
    cfg = one_bot_cfg(channel_config, daily_line_at="off")
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: bool(lines(fake_tg)))
    assert lines(fake_tg)[0]["params"]["message_thread_id"] == system_tab(fake_tg)
    fake_tg.add_text(OWNER, "hello")
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: bool(model_turns(cfg)))  # channel mode: the model's turn
    assert len(lines(fake_tg)) == 1


async def test_the_first_status_line_waits_for_the_gateway():
    """The review's I1: queued while the gateway starts, the line would say "Needs attention"."""
    from klepa_core.app import _first_status
    from klepa_core.host.supervisor import GatewayState

    class Bot:
        def __init__(self):
            self.sent = []
            self.supervisor = type("S", (), {"state": GatewayState.STARTING})()

        def has_card(self):
            return False

        async def send_status(self, key):
            self.sent.append((key, self.supervisor.state))
            return True

        def queued(self, key):
            return any(sent == key for sent, _ in self.sent)

    bot = Bot()
    stop = asyncio.Event()
    task = asyncio.create_task(_first_status(bot, tick=0.01, patience=5.0)(stop))
    await asyncio.sleep(0.05)
    assert bot.sent == []
    bot.supervisor.state = GatewayState.RUNNING
    await asyncio.wait_for(task, 2)
    assert bot.sent == [("status:system-tab", GatewayState.RUNNING)]
    await _first_status(bot, tick=0.01, patience=5.0)(stop)  # already queued once: never again
    assert len(bot.sent) == 1


async def test_the_first_status_line_waits_for_the_tabs():
    """Family trial 2026-12-14: sent before the tabs started, the line landed in the plain chat."""
    from klepa_core.app import _first_status
    from klepa_core.host.supervisor import GatewayState

    class Bot:
        supervisor = type("S", (), {"state": GatewayState.RUNNING})()

        def __init__(self):
            self.sent = []

        def has_card(self):
            return False

        async def send_status(self, key):
            self.sent.append(key)
            return True

        def queued(self, key):
            return key in self.sent

    tabs = type("T", (), {"started": False})()
    bot = Bot()
    task = asyncio.create_task(_first_status(bot, tabs, tick=0.01, patience=5.0)(asyncio.Event()))
    await asyncio.sleep(0.05)
    assert bot.sent == []
    tabs.started = True
    await asyncio.wait_for(task, 2)
    assert bot.sent == ["status:system-tab"]


async def test_the_first_status_line_goes_out_when_the_tabs_never_start():
    """#252: Telegram never answered about the tabs; after its patience the line goes all the same."""
    from klepa_core.app import _first_status
    from klepa_core.host.supervisor import GatewayState

    class Bot:
        supervisor = type("S", (), {"state": GatewayState.RUNNING})()

        def __init__(self):
            self.sent = []

        def has_card(self):
            return False

        async def send_status(self, key):
            self.sent.append(key)
            return True

        def queued(self, key):
            return key in self.sent

    tabs = type("T", (), {"started": False})()
    bot = Bot()
    await asyncio.wait_for(_first_status(bot, tabs, tick=0.01, patience=0.05)(asyncio.Event()), 2)
    assert bot.sent == ["status:system-tab"]


async def test_the_first_status_line_comes_without_a_tab_when_tabs_are_refused(
    fake_tg, make_config, channel_config, monkeypatch
):
    """#252: a refusal is an answer: the line does not wait out its patience, and carries the mark."""
    fake_tg.fail("setMySettings", status=400, description="Bad Request: method is not available")
    cfg = one_bot_cfg(channel_config, daily_line_at="off")
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: bool(lines(fake_tg)))
    [line] = lines(fake_tg)
    assert line["params"]["text"].startswith(EN.service_text("service_mark"))
    assert "message_thread_id" not in line["params"]


async def test_a_slow_service_part_holds_up_nothing_and_runs_once(fake_tg, make_config, monkeypatch, channel_config):
    """#232 M1, M2: the poller hands the service part its update without waiting, and only one loop takes it."""
    from klepa_core.servicebot import ServiceBot

    cfg = one_bot_cfg(channel_config, daily_line_at="off")
    released = asyncio.Event()
    calls: list[int] = []
    real = ServiceBot.handle

    async def slow(self, update):
        calls.append(update["update_id"])
        await released.wait()  # pmset or the documents probe, slow
        return await real(self, update)

    monkeypatch.setattr(ServiceBot, "handle", slow)
    asyncio.get_running_loop().call_later(5.0, released.set)  # in any case
    sent: list[int] = []
    seen: dict[str, bool] = {}

    def progress():
        if lines(fake_tg) and not sent:
            sent.append(system_tab(fake_tg))
            fake_tg.add_text(OWNER, "/status", message_thread_id=sent[0], is_topic_message=True)
            fake_tg.add_text(MEMBER, "hello")
        if any(chat == MEMBER for chat, _ in model_turns(cfg)) and "member_first" not in seen:  # channel: her turn
            seen["member_first"] = not released.is_set()
            released.set()
        return "member_first" in seen and len(lines(fake_tg)) == 2

    await channel_run_until(cfg, monkeypatch, fake_tg, progress)
    assert seen["member_first"]
    assert len(calls) == 1


async def test_the_binding_follows_the_owners_id(fake_tg, make_config, channel_config, monkeypatch):
    """#232 M5: an owner's Telegram id changed in the config moves the binding with it."""
    cfg = one_bot_cfg(channel_config, daily_line_at="off")
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    db.seed(conn, cfg)
    conn.execute("INSERT INTO service_binding(person_id, chat_id, bound_at) VALUES ('owner', 999, 't')")
    conn.close()
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: bool(lines(fake_tg)))
    assert query(cfg, "SELECT chat_id FROM service_binding WHERE person_id = 'owner'")[0][0] == OWNER


async def test_the_owners_message_to_the_service_part_unblocks_the_chat(
    fake_tg, make_config, channel_config, monkeypatch
):
    """#232 M6: writing to the bot again, in the System tab too, means it reaches her again."""
    from klepa_core import blocked

    cfg = one_bot_cfg(channel_config, daily_line_at="off")
    sent: list[int] = []

    def progress():
        if lines(fake_tg) and not sent:
            conn = db.connect(cfg.core_db_path)
            blocked.mark(conn, OWNER, "owner")
            conn.close()
            sent.append(system_tab(fake_tg))
            fake_tg.add_text(OWNER, "/status", message_thread_id=sent[0], is_topic_message=True)
        return len(lines(fake_tg)) == 2

    await channel_run_until(cfg, monkeypatch, fake_tg, progress)
    assert query(cfg, "SELECT COUNT(*) FROM blocked_chat")[0][0] == 0


def test_queued_reads_the_outbox(make_config):
    """The re-review: the first status line's check, against the real table."""
    from klepa_core.events import EventLog
    from klepa_core.gatekeeper.outbox import Outbox
    from klepa_core.servicebot import ServiceBot

    cfg = make_config()
    init_layout(cfg)
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    outbox = Outbox(conn, None, EventLog(conn), bot="service")
    bot = ServiceBot(cfg, None, conn, outbox, None, EventLog(conn), probe=None)
    assert not bot.queued("status:system-tab")
    outbox.enqueue_text("status:system-tab", OWNER, "line")
    assert bot.queued("status:system-tab")


async def test_the_service_parts_answers_keep_their_order(fake_tg, make_config, monkeypatch, channel_config):
    """The review of #232: a slow status line first, a quick answer second: they come in that order."""
    from klepa_core.servicebot import ServiceBot

    cfg = one_bot_cfg(channel_config, daily_line_at="off")
    real = ServiceBot.send_status

    async def slow(self, key):
        if key.startswith("status:msg:"):
            await asyncio.sleep(1.0)  # pmset
        return await real(self, key)

    monkeypatch.setattr(ServiceBot, "send_status", slow)
    sent: list[int] = []
    not_yet = EN.service_text("not_yet")

    def progress():
        if lines(fake_tg) and not sent:
            sent.append(system_tab(fake_tg))
            fake_tg.add_text(OWNER, "/status", message_thread_id=sent[0], is_topic_message=True)
            fake_tg.add_text(OWNER, "pause please", message_thread_id=sent[0], is_topic_message=True)
        return any(i["params"]["text"] == not_yet for i in fake_tg.sent)

    await channel_run_until(cfg, monkeypatch, fake_tg, progress)
    texts = [i["params"]["text"] for i in fake_tg.sent]
    status = [n for n, text in enumerate(texts) if text.startswith("✅")]
    assert len(status) == 2  # the first start's line and the asked one
    assert texts.index(not_yet) > status[1]


async def test_a_failure_around_the_service_part_stops_core(fake_tg, make_config, monkeypatch, channel_config):
    """The review of #232: not swallowed and served again every second; Core stops and launchd starts it again."""
    import sqlite3

    from klepa_core import blocked

    cfg = one_bot_cfg(channel_config, daily_line_at="off")

    def broken(conn, chat_id):
        raise sqlite3.OperationalError("disk I/O error")

    sent: list[int] = []

    def progress():
        if lines(fake_tg) and not sent:
            monkeypatch.setattr(blocked, "clear", broken)
            sent.append(system_tab(fake_tg))
            fake_tg.add_text(OWNER, "/status", message_thread_id=sent[0], is_topic_message=True)
        return False

    with pytest.raises(BaseExceptionGroup) as info:
        await channel_run_until(cfg, monkeypatch, fake_tg, progress)

    def leaves(exc):
        return (
            [leaf for inner in exc.exceptions for leaf in leaves(inner)]
            if isinstance(exc, BaseExceptionGroup)
            else [exc]
        )

    assert any("disk I/O error" in str(leaf) for leaf in leaves(info.value))


async def test_one_bot_mode_tabs_only_the_owner(fake_tg, make_config, channel_config, monkeypatch):
    """The owner, 2026-12-17: tabs only in the owner's chat; every other member's chat stays plain."""
    cfg = one_bot_cfg(channel_config)
    fake_tg.add_text(OWNER, "hello")
    fake_tg.add_text(MEMBER, "hello")

    def answered():  # channel mode: both reached the model; its answers are OpenClaw's
        return {chat for chat, _ in model_turns(cfg)}

    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: answered() == {OWNER, MEMBER} and bool(lines(fake_tg)))
    assert {chat for chat, _ in fake_tg.created_topics} == {OWNER}
    assert (MEMBER, None) in model_turns(cfg)  # the member's turn is the plain chat's
    assert [item for item in fake_tg.sent if item["params"]["chat_id"] == MEMBER] == []  # and Core says nothing there


async def test_a_members_plain_chat_goes_to_the_model(fake_tg, make_config, channel_config, monkeypatch):
    cfg = one_bot_cfg(channel_config)
    fake_tg.add_text(MEMBER, "a question")
    await channel_run_until(cfg, monkeypatch, fake_tg, lambda: bool(model_turns(cfg)))
    assert model_turns(cfg) == [(MEMBER, None)]  # channel mode: the model's turn, in her plain chat
