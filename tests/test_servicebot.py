import asyncio
import json
import re
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from gatefakes import supervisor_of
from helpers import MEMBER, OWNER, STRANGER, host_peers, wait_until
from klepa_core import __version__, db, upgrade_job
from klepa_core.alerts import DEFAULT_LIMITS, WITH_RESUME, Alerts
from klepa_core.buttons import button_id
from klepa_core.events import EventLog
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.health import Health, Probe
from klepa_core.host.queue import HostQueue
from klepa_core.host.supervisor import GatewayState
from klepa_core.journal import InboundJournal
from klepa_core.locale import load_locale
from klepa_core.releases import Release
from klepa_core.servicebot import (
    BUTTON_TTL_SECONDS,
    RELEASE_BUTTON_TTL_SECONDS,
    ServiceBot,
    bind_owner_chat,
    new_bind_code,
    tell_unbound,
)


@pytest.fixture
def setup(make_config):
    cfg = make_config()
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    db.seed(conn, cfg)
    return cfg, conn


def test_bind_codes_are_long_and_unique():
    codes = {new_bind_code() for _ in range(100)}
    assert len(codes) == 100
    assert all(len(code) >= 22 for code in codes)


async def test_binding_needs_the_code_from_the_owner_and_a_terminal_yes(setup, service_tg, service_api):
    cfg, conn = setup
    service_tg.add_text(STRANGER, "/start CODE")
    service_tg.add_text(MEMBER, "/start CODE")
    service_tg.add_text(OWNER, "/start CODE", chat_id=-100123, chat_type="group")
    service_tg.add_text(OWNER, "/start WRONG")
    service_tg.add_text(OWNER, "/start CODE")
    questions = []

    def confirm(question):
        questions.append(question)
        return True

    chat = await bind_owner_chat(cfg, service_api, conn, "CODE", confirm, deadline_seconds=5, poll_timeout=1)
    assert chat == OWNER
    assert db.owner_service_chat(conn, cfg) == OWNER
    assert len(questions) == 1
    assert str(OWNER) in questions[0]
    assert await service_api.get_updates(None, 0) == []  # the code was acknowledged: Core never sees it


async def test_binding_declined_in_the_terminal_stores_nothing(setup, service_tg, service_api):
    cfg, conn = setup
    service_tg.add_text(OWNER, "/start CODE")
    chat = await bind_owner_chat(cfg, service_api, conn, "CODE", lambda q: False, deadline_seconds=5, poll_timeout=1)
    assert chat is None
    assert db.owner_service_chat(conn, cfg) is None


async def test_binding_gives_up_after_the_deadline(setup, service_tg, service_api):
    cfg, conn = setup
    chat = await bind_owner_chat(cfg, service_api, conn, "CODE", lambda q: True, deadline_seconds=0.5, poll_timeout=0)
    assert chat is None


EXPIRED = "This button no longer works."


@pytest.fixture
def running(setup, service_api, tmp_path):
    cfg, conn = setup
    conn.execute("INSERT INTO service_binding(person_id, chat_id, bound_at) VALUES ('owner', ?, 't')", (OWNER,))
    events = EventLog(conn)
    outbox = Outbox(conn, service_api, events, bot="service")
    health = Health(cfg, conn, InboundJournal(tmp_path / "inbound.db"))
    now = [time.time()]

    async def healthy():
        return Probe(True)

    bot = ServiceBot(cfg, service_api, conn, outbox, health, events, probe=healthy, clock=lambda: now[0])
    return bot, outbox, events, now


async def deliver(service_api, bot):
    updates = await service_api.get_updates(None, 0)
    for update in updates:
        await bot.handle(update)
    if updates:
        await service_api.get_updates(updates[-1]["update_id"] + 1, 0)


async def test_status_button_works_once_and_only_for_the_owner(running, service_tg, service_api):
    bot, outbox, _, _ = running
    assert await bot.send_status("daily:2026-10-05")
    assert not await bot.send_status("daily:2026-10-05")  # once per key
    await outbox.send_due()
    first = service_tg.sent[-1]
    button = first["params"]["reply_markup"]["inline_keyboard"][0][0]
    assert button["text"] == "Status"
    assert re.fullmatch(r"klepa:[0-9a-f]{32}", button["callback_data"])
    assert first["params"]["text"].startswith("✅ All good")
    service_tg.press(MEMBER, first["message"], button["callback_data"])  # not the owner
    service_tg.press(OWNER, first["message"], button["callback_data"])
    service_tg.press(OWNER, first["message"], button["callback_data"])  # the same button again
    await deliver(service_api, bot)
    await outbox.send_due()
    assert len(service_tg.sent) == 2
    assert [answer.get("text") for answer in service_tg.answered] == [EXPIRED, None, EXPIRED]


async def test_moved_group_and_expired_presses_do_nothing(running, service_tg, service_api):
    bot, outbox, _, now = running
    assert await bot.send_status("daily:2026-10-05")
    await outbox.send_due()
    first = service_tg.sent[-1]
    data = first["params"]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    other = await service_api.send_message(OWNER, "a message the button does not belong to")
    service_tg.press(OWNER, other, data)
    service_tg.press(OWNER, {**first["message"], "chat": {"id": -100123, "type": "group"}}, data)
    await deliver(service_api, bot)
    now[0] += BUTTON_TTL_SECONDS + 1
    service_tg.press(OWNER, first["message"], data)  # the right message, a week too late
    await deliver(service_api, bot)
    await outbox.send_due()
    assert len(service_tg.sent) == 2  # the line and the other message: no second status
    assert [answer.get("text") for answer in service_tg.answered] == [EXPIRED] * 3


async def test_words_get_the_fixed_reply_and_strangers_nothing(running, service_tg, service_api):
    bot, outbox, events, _ = running
    service_tg.add_text(STRANGER, "/status")
    service_tg.add_text(STRANGER, "/status")  # logged once an hour per sender, not per message
    service_tg.add_text(MEMBER, "/status")
    service_tg.add_text(OWNER, "/status", chat_id=-100123, chat_type="group")  # the owner, but not in private
    service_tg.add_text(OWNER, "how are you?")
    service_tg.add_text(OWNER, "/status")
    await deliver(service_api, bot)
    await outbox.send_due()
    texts = [item["params"]["text"] for item in service_tg.sent]
    assert texts[0].startswith("The mechanic arrives")
    assert texts[1].startswith("✅ All good")
    assert len(texts) == 2
    assert all(item["params"]["chat_id"] == OWNER for item in service_tg.sent)
    assert events.kinds().count("service_update_rejected") == 3  # the stranger, the member, the owner's group


async def test_an_update_that_fails_is_skipped_and_the_bot_goes_on(running, service_tg, monkeypatch):
    bot, outbox, events, _ = running
    handle = bot.handle
    calls = []

    async def flaky(update):
        calls.append(update["update_id"])
        if len(calls) == 1:
            raise RuntimeError("a bug in a handler")
        await handle(update)

    monkeypatch.setattr(bot, "handle", flaky)
    service_tg.add_text(OWNER, "/status")
    service_tg.add_text(OWNER, "/status")
    stop = asyncio.Event()
    task = asyncio.create_task(bot.poll_forever(stop))
    try:
        await wait_until(lambda: outbox.conn.execute("SELECT COUNT(*) FROM outbound").fetchone()[0] == 1)
    finally:
        stop.set()
        await asyncio.wait_for(task, 5)
    assert events.kinds().count("service_update_failed") == 1
    assert len(calls) == 2


async def test_pause_and_resume_buttons_hold_and_restart_the_host(running, setup, service_tg, service_api, tmp_path):
    bot, outbox, events, _ = running
    cfg, conn = setup
    queue = HostQueue(conn, InboundJournal(tmp_path / "host-inbound.db"), cfg.members_by_telegram_id(), host_peers())
    bot.supervisor = supervisor_of(conn, queue, events)
    bot.health.host_state = bot.supervisor.describe
    assert await bot.send_status("status:1")
    await outbox.send_due()
    first = service_tg.sent[-1]
    buttons = first["params"]["reply_markup"]["inline_keyboard"][0]
    assert [button["text"] for button in buttons] == ["Status", "Pause"]
    service_tg.press(MEMBER, first["message"], buttons[1]["callback_data"])  # not the owner: nothing happens
    await deliver(service_api, bot)
    assert not bot.supervisor.paused
    service_tg.press(OWNER, first["message"], buttons[1]["callback_data"])
    await deliver(service_api, bot)
    await outbox.send_due()
    assert (bot.supervisor.state, bot.supervisor.paused) == (GatewayState.HOLD, True)
    second = service_tg.sent[-1]
    assert "Klepa is paused" in second["params"]["text"]
    buttons = second["params"]["reply_markup"]["inline_keyboard"][0]
    assert [button["text"] for button in buttons] == ["Status", "Resume"]
    service_tg.press(OWNER, second["message"], buttons[1]["callback_data"])
    await deliver(service_api, bot)
    assert (bot.supervisor.state, bot.supervisor.paused) == (GatewayState.STARTING, False)


def with_host(bot, setup, events, tmp_path):
    cfg, conn = setup
    queue = HostQueue(conn, InboundJournal(tmp_path / "host-inbound.db"), cfg.members_by_telegram_id(), host_peers())
    bot.supervisor = supervisor_of(conn, queue, events)
    bot.health.host_state = bot.supervisor.describe
    return bot.supervisor


async def test_a_word_gets_the_fixed_reply_with_the_buttons(running, setup, service_tg, service_api, tmp_path):
    """A person who types "pause" finds Pause one tap away, under the reply."""
    bot, outbox, events, _ = running
    supervisor = with_host(bot, setup, events, tmp_path)
    service_tg.add_text(OWNER, "pause")
    await deliver(service_api, bot)
    await outbox.send_due()
    reply = service_tg.sent[-1]
    assert reply["params"]["text"].startswith("The mechanic arrives")
    buttons = reply["params"]["reply_markup"]["inline_keyboard"][0]
    assert [button["text"] for button in buttons] == ["Status", "Pause"]
    service_tg.press(OWNER, reply["message"], buttons[1]["callback_data"])
    await deliver(service_api, bot)
    assert (supervisor.state, supervisor.paused) == (GatewayState.HOLD, True)


async def test_a_host_core_stopped_offers_resume(running, setup, service_tg, service_api, tmp_path):
    """After a failed check the host is STOPPED until Resume, so the line offers Resume, not Pause."""
    bot, outbox, events, _ = running
    supervisor = with_host(bot, setup, events, tmp_path)
    await supervisor._fail("probe")
    assert await bot.send_status("status:1")
    await outbox.send_due()
    line = service_tg.sent[-1]
    buttons = line["params"]["reply_markup"]["inline_keyboard"][0]
    assert [button["text"] for button in buttons] == ["Status", "Resume"]
    service_tg.press(OWNER, line["message"], buttons[1]["callback_data"])
    await deliver(service_api, bot)
    assert (supervisor.state, supervisor.reason) == (GatewayState.STARTING, "resumed")


async def test_a_status_that_fails_still_answers_the_press(running, service_tg, service_api):
    """Stage 1b's deferred minor: the press is spent before the status is built; when building it fails, the press is
    still answered, and the failure is logged."""
    bot, outbox, events, _ = running
    assert await bot.send_status("daily:2026-10-05")
    await outbox.send_due()
    first = service_tg.sent[-1]
    button = first["params"]["reply_markup"]["inline_keyboard"][0][0]

    async def broken():
        raise RuntimeError("probe broke")

    bot.probe = broken
    service_tg.press(OWNER, first["message"], button["callback_data"])
    await deliver(service_api, bot)
    assert [answer.get("text") for answer in service_tg.answered] == [None]
    assert "status_failed" in events.kinds()


async def test_the_status_line_probes_the_mac_off_the_event_loop(setup, service_api, tmp_path):
    """Final review I2: pmset may hang for its timeout; the loop must not."""
    import threading

    cfg, conn = setup
    conn.execute("INSERT INTO service_binding(person_id, chat_id, bound_at) VALUES ('owner', ?, 't')", (OWNER,))
    events = EventLog(conn)
    threads: list[int] = []

    def sleep_disabled() -> bool:
        threads.append(threading.get_ident())
        return True

    health = Health(
        cfg, conn, InboundJournal(tmp_path / "inbound.db"), disk_free=lambda path: 10**12, sleep_disabled=sleep_disabled
    )

    async def healthy():
        return Probe(True)

    bot = ServiceBot(
        cfg, service_api, conn, Outbox(conn, service_api, events, bot="service"), health, events, probe=healthy
    )
    assert await bot.send_status("status:probe")
    assert threads
    assert threading.get_ident() not in threads


OFFERED = [("openai/gpt-x-1", "X 1"), ("openai/gpt-x-2", "X 2")]


async def test_a_gone_model_offers_the_accounts_models_and_the_owners_press_picks_one(running, service_tg, service_api):
    """The owner picks the next model (2026-12-08): Klepa never picks one itself."""
    bot, outbox, _, _ = running
    chosen: list[str] = []
    bot.models, bot.on_model_chosen = (lambda: OFFERED), chosen.append
    assert await bot.offer_models("openai/gpt-old")
    assert not await bot.offer_models("openai/gpt-old")  # once an hour
    await outbox.send_due()
    offer = service_tg.sent[-1]
    assert "openai/gpt-old" in offer["params"]["text"]
    rows = offer["params"]["reply_markup"]["inline_keyboard"]
    assert [[button["text"] for button in row] for row in rows] == [["X 1"], ["X 2"]]
    service_tg.press(MEMBER, offer["message"], rows[1][0]["callback_data"])  # not the owner: nothing
    service_tg.press(OWNER, offer["message"], rows[1][0]["callback_data"])
    service_tg.press(OWNER, offer["message"], rows[0][0]["callback_data"])  # one pick per offer
    await deliver(service_api, bot)
    await outbox.send_due()
    assert chosen == ["openai/gpt-x-2"]
    assert "openai/gpt-x-2" in service_tg.sent[-1]["params"]["text"]
    assert [answer.get("text") for answer in service_tg.answered] == [EXPIRED, None, EXPIRED]


async def test_a_gone_model_without_the_accounts_list_says_how_to_pick_by_hand(running, service_tg):
    bot, outbox, _, _ = running
    bot.models, bot.on_model_chosen = (lambda: []), (lambda model: None)
    assert await bot.offer_models("openai/gpt-old")
    await outbox.send_due()
    sent = service_tg.sent[-1]["params"]
    assert "host models" in sent["text"]
    assert "reply_markup" not in sent or not sent["reply_markup"]


# A new release (the installer design, section 6): one offer per version, the press starts the upgrade outside Core.

NEWER = Release("99.0.0", "https://github.com/PaGrom/klepa/releases/tag/v99.0.0")


async def test_a_newer_release_is_offered_once_with_two_buttons(running, service_tg):
    bot, outbox, _, now = running
    assert bot.offer_release(NEWER)
    assert not bot.offer_release(NEWER)  # once per version
    await outbox.send_due()
    offer = service_tg.sent[-1]["params"]
    assert offer["text"] == bot.cfg.locale.service_text("release_offer", version="99.0.0", url=NEWER.url)
    rows = offer["reply_markup"]["inline_keyboard"]
    loc = bot.cfg.locale
    assert [[b["text"] for b in row] for row in rows] == [
        [loc.service_text("upgrade_button"), loc.service_text("upgrade_later_button")]
    ]
    expires = bot.conn.execute("SELECT MIN(expires_at) FROM button_action").fetchone()[0]
    assert expires == pytest.approx(now[0] + RELEASE_BUTTON_TTL_SECONDS)


def test_the_same_or_an_older_release_is_not_offered(running):
    bot, _, _, _ = running
    assert not bot.offer_release(Release(__version__, "u"))
    assert not bot.offer_release(Release("0.0.1", "u"))


async def test_upgrade_press_starts_the_job_and_says_so(running, service_tg, service_api):
    bot, outbox, _, _ = running
    started: list[str] = []
    bot.on_upgrade = started.append
    bot.offer_release(NEWER)
    await outbox.send_due()
    offer = service_tg.sent[-1]
    rows = offer["params"]["reply_markup"]["inline_keyboard"]
    service_tg.press(MEMBER, offer["message"], rows[0][0]["callback_data"])
    service_tg.press(OWNER, offer["message"], rows[0][0]["callback_data"])
    service_tg.press(OWNER, offer["message"], rows[0][1]["callback_data"])  # the offer's other button is spent too
    await deliver(service_api, bot)
    await outbox.send_due()
    assert started == ["99.0.0"]
    assert service_tg.sent[-1]["params"]["text"] == bot.cfg.locale.service_text("upgrade_starting", version="99.0.0")
    assert [answer.get("text") for answer in service_tg.answered] == [EXPIRED, None, EXPIRED]


async def test_later_press_waits_for_the_next_release(running, service_tg, service_api):
    bot, outbox, _, _ = running
    started: list[str] = []
    bot.on_upgrade = started.append
    bot.offer_release(NEWER)
    await outbox.send_due()
    offer = service_tg.sent[-1]
    service_tg.press(OWNER, offer["message"], offer["params"]["reply_markup"]["inline_keyboard"][0][1]["callback_data"])
    await deliver(service_api, bot)
    await outbox.send_due()
    assert started == []
    assert service_tg.sent[-1]["params"]["text"] == bot.cfg.locale.service_text("upgrade_later")
    assert not bot.offer_release(NEWER)
    assert bot.offer_release(Release("99.0.1", "u"))


async def test_which_offer_still_waits_for_a_press(running, service_tg, service_api):
    """#1267: asked what is new, Klepa can tell the owner that a card waits."""
    bot, outbox, _, now = running
    assert bot.offer_waits() is None
    bot.offer_release(NEWER)
    bot.offer_release(Release("99.0.10", "u"))
    bot.offer_release(Release("99.0.9", "u"))
    assert bot.offer_waits() == "99.0.10"
    await outbox.send_due()
    offer = service_tg.sent[-2]
    service_tg.press(OWNER, offer["message"], offer["params"]["reply_markup"]["inline_keyboard"][0][1]["callback_data"])
    await deliver(service_api, bot)
    assert bot.offer_waits() == "99.0.9"  # put off is no longer waiting
    bot.version = "99.0.9"
    assert bot.offer_waits() is None
    bot.version = __version__
    now[0] += RELEASE_BUTTON_TTL_SECONDS
    assert bot.offer_waits() is None


async def test_a_job_that_cannot_start_is_reported(running, service_tg, service_api):
    bot, outbox, _, _ = running

    def broken(version):
        raise OSError("launchctl refused")

    bot.on_upgrade = broken
    bot.offer_release(NEWER)
    await outbox.send_due()
    offer = service_tg.sent[-1]
    service_tg.press(OWNER, offer["message"], offer["params"]["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
    await deliver(service_api, bot)
    await outbox.send_due()
    assert service_tg.sent[-1]["params"]["text"] == bot.cfg.locale.service_text("upgrade_not_started", version="99.0.0")


async def test_an_offer_pressed_after_the_version_is_installed_does_nothing(running, service_tg, service_api):
    bot, outbox, _, _ = running
    started: list[str] = []
    bot.on_upgrade = started.append
    stale = Release("99.0.0", "u")
    bot.offer_release(stale)
    await outbox.send_due()
    offer = service_tg.sent[-1]
    bot.version = "99.0.0"  # upgraded at the Mac meanwhile
    service_tg.press(OWNER, offer["message"], offer["params"]["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
    await deliver(service_api, bot)
    await outbox.send_due()
    assert started == []
    assert service_tg.sent[-1]["params"]["text"] == bot.cfg.locale.service_text("upgrade_current", version="99.0.0")


async def test_the_daily_check_offers_what_github_names(running, service_tg):
    bot, outbox, _, _ = running
    await bot.check_releases("2026-12-10", latest=lambda: NEWER)
    await bot.check_releases("2026-12-11", latest=lambda: None)

    def offline():
        raise OSError("no network")

    await bot.check_releases("2026-12-12", latest=offline)
    await outbox.send_due()
    assert len(service_tg.sent) == 1
    kinds = [row[0] for row in bot.conn.execute("SELECT kind FROM event_log")]
    assert "release_check_failed" in kinds


async def test_a_press_while_an_upgrade_runs_starts_nothing(running, service_tg, service_api):
    bot, outbox, _, _ = running

    def busy(version):
        raise upgrade_job.UpgradeRunning()

    bot.on_upgrade = busy
    bot.offer_release(NEWER)
    await outbox.send_due()
    offer = service_tg.sent[-1]
    service_tg.press(OWNER, offer["message"], offer["params"]["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
    await deliver(service_api, bot)
    await outbox.send_due()
    assert service_tg.sent[-1]["params"]["text"] == bot.cfg.locale.service_text("upgrade_running")


async def test_one_upgrade_press_spends_every_release_offer(running, service_tg, service_api):
    """Offers for two versions may both wait: a press on one retires the other, so it cannot start a second job."""
    bot, outbox, _, _ = running
    started: list[str] = []
    bot.on_upgrade = started.append
    bot.offer_release(NEWER)
    await outbox.send_due()
    first = service_tg.sent[-1]
    bot.offer_release(Release("99.0.1", "u"))
    await outbox.send_due()
    second = service_tg.sent[-1]
    service_tg.press(OWNER, first["message"], first["params"]["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
    service_tg.press(
        OWNER, second["message"], second["params"]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    )
    await deliver(service_api, bot)
    await outbox.send_due()
    assert started == ["99.0.0"]
    # the other offer greys too, none ticked (the review of #183, M3)
    other = next(edit for edit in service_tg.unbuttoned if edit["message_id"] == second["message"]["message_id"])
    assert all("style" not in button and "disabled" in button for button in other["reply_markup"]["inline_keyboard"][0])


def _unsent(conn):
    rows = conn.execute("SELECT idempotency_key FROM outbound WHERE state IN ('PENDING', 'RETRY_WAIT')")
    return [str(row[0]).split(":")[0] for row in rows]


async def test_the_upgrading_line_is_queued_before_the_job_starts(running, service_tg, service_api):
    """#189: the job may stop Core at any moment after its start, so the line must be in the database by then; it
    leaves only once the job has started, since a job that cannot start gets another answer."""
    bot, outbox, _, now = running
    seen: list[list[str]] = []
    bot.on_upgrade = lambda version: seen.append(_unsent(db.connect(bot.cfg.core_db_path)))
    bot.offer_release(NEWER)
    outbox.clock = lambda: now[0]
    await outbox.send_due()
    offer = service_tg.sent[-1]
    held = []
    start = bot.on_upgrade

    async def sending():
        held.append(await outbox.send_due())

    def starting(version):
        start(version)
        asyncio.run_coroutine_threadsafe(sending(), loop).result(5)

    loop = asyncio.get_running_loop()
    bot.on_upgrade = starting
    service_tg.press(OWNER, offer["message"], offer["params"]["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
    await deliver(service_api, bot)
    assert "upgrade_starting" in seen[0]
    text = bot.cfg.locale.service_text("upgrade_starting", version="99.0.0")
    assert text not in [sent["params"].get("text") for sent in service_tg.sent]  # held while the job was starting
    await outbox.send_due()
    assert service_tg.sent[-1]["params"]["text"] == text


@pytest.mark.parametrize("error", [upgrade_job.UpgradeRunning(), OSError("launchctl refused")])
async def test_a_job_that_did_not_start_never_says_upgrading(running, service_tg, service_api, error):
    bot, outbox, _, now = running

    def broken(version):
        raise error

    bot.on_upgrade = broken
    bot.offer_release(NEWER)
    await outbox.send_due()
    offer = service_tg.sent[-1]
    service_tg.press(OWNER, offer["message"], offer["params"]["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
    await deliver(service_api, bot)
    outbox.clock = lambda: now[0] + 3600
    await outbox.send_due()
    text = bot.cfg.locale.service_text("upgrade_starting", version="99.0.0")
    assert text not in [sent["params"].get("text") for sent in service_tg.sent]


# ---- a dead service bot is told by the family bot (#228) --------------------------------------------------------
@pytest.fixture
def covered(running, fake_tg, api, monkeypatch):
    """The service bot with the family bot's outbox beside it, polling without its waits."""
    bot, _, events, now = running
    waits = []

    async def at_once(stop, seconds):
        waits.append(seconds)
        now[0] += seconds
        await asyncio.sleep(0)

    monkeypatch.setattr("klepa_core.servicebot.sleep_or_stop", at_once)
    bot.family = Outbox(bot.conn, api, events)
    return bot, waits, now


async def poll_until(bot, done):
    stop = asyncio.Event()
    task = asyncio.create_task(bot.poll_forever(stop))
    try:
        await wait_until(done)
    finally:
        stop.set()
        await asyncio.wait_for(task, 5)


@pytest.mark.parametrize(("status", "description"), [(401, "Unauthorized"), (404, "Not Found")])
async def test_a_refused_service_token_is_told_by_the_family_bot_once_a_day(
    covered, fake_tg, service_tg, status, description
):
    """401: a revoked token. 404: one of no token's shape, a bad paste."""
    bot, waits, now = covered
    service_tg.fail("getUpdates", status=status, description=description, times=1000)
    await poll_until(bot, lambda: len(waits) > 60)  # an hour of refusals
    await bot.family.send_due()
    [notice] = fake_tg.sent
    assert notice["params"]["chat_id"] == OWNER
    assert notice["params"]["text"] == bot.cfg.locale.service_text(
        "service_bot_refused", path=bot.cfg.service_token_file
    )
    assert service_tg.sent == []
    now[0] += 24 * 3600
    before = len(waits)  # it may have polled past the hour by now
    await poll_until(bot, lambda: len(waits) > before)
    await bot.family.send_due()
    assert len(fake_tg.sent) == 2  # a day later, again


async def test_another_program_on_the_service_bot_is_told_when_it_goes_on(covered, fake_tg, service_tg):
    bot, waits, _ = covered
    service_tg.fail("getUpdates", status=409, description="Conflict: terminated by other getUpdates", times=3)
    await poll_until(bot, lambda: len(waits) >= 3)
    await bot.family.send_due()
    assert fake_tg.sent == []  # a poll left from before a restart ends by itself
    service_tg.fail("getUpdates", status=409, description="Conflict: terminated by other getUpdates", times=4)
    before = len(waits)
    await poll_until(bot, lambda: len(waits) >= before + 4)
    await bot.family.send_due()
    [notice] = fake_tg.sent
    assert notice["params"]["text"] == bot.cfg.locale.service_text("service_bot_taken")


async def test_in_one_bot_mode_there_is_no_other_bot_to_tell(covered, fake_tg, service_tg):
    bot, waits, _ = covered
    bot.family = None
    service_tg.fail("getUpdates", status=401, description="Unauthorized", times=5)
    await poll_until(bot, lambda: len(waits) >= 5)
    assert _unsent(bot.conn) == []


# ---- after a press: the buttons grey, the choice ticked (#183) ----------------------------------------------------
def grey(text):
    return {"text": text, "disabled": {}}


def ticked(text):
    return {"text": f"✓ {text}", "disabled": {}, "style": "success"}


async def test_a_model_pick_greys_the_offer_and_ticks_the_choice(running, service_tg, service_api):
    """#183, the owner's live trial (2026-12-08): the offer kept all its buttons and did not say which was pressed."""
    bot, outbox, _, _ = running
    bot.models, bot.on_model_chosen = (lambda: OFFERED), (lambda model: None)
    await bot.offer_models("openai/gpt-old")
    await outbox.send_due()
    offer = service_tg.sent[-1]
    rows = offer["params"]["reply_markup"]["inline_keyboard"]
    service_tg.press(OWNER, offer["message"], rows[1][0]["callback_data"])
    await deliver(service_api, bot)
    await outbox.send_due()
    [edit] = service_tg.unbuttoned
    assert edit["message_id"] == offer["message"]["message_id"]
    assert edit["reply_markup"] == {"inline_keyboard": [[grey("X 1")], [ticked("X 2")]]}


async def test_an_upgrade_press_greys_the_offer_and_ticks_it(running, service_tg, service_api):
    bot, outbox, _, _ = running
    bot.on_upgrade = lambda version: None
    bot.offer_release(NEWER)
    await outbox.send_due()
    offer = service_tg.sent[-1]
    [[upgrade, later]] = offer["params"]["reply_markup"]["inline_keyboard"]
    service_tg.press(OWNER, offer["message"], upgrade["callback_data"])
    await deliver(service_api, bot)
    await outbox.send_due()
    [edit] = service_tg.unbuttoned
    assert edit["reply_markup"] == {"inline_keyboard": [[ticked(upgrade["text"]), grey(later["text"])]]}


async def test_a_status_press_spends_the_lines_buttons_and_ticks_it(running, setup, service_tg, service_api, tmp_path):
    """A status line answers one press; the fresh line below has its own buttons."""
    bot, outbox, events, _ = running
    with_host(bot, setup, events, tmp_path)
    await bot.send_status("daily:2026-10-05")
    await outbox.send_due()
    line = service_tg.sent[-1]
    [[status, pause]] = line["params"]["reply_markup"]["inline_keyboard"]
    service_tg.press(OWNER, line["message"], status["callback_data"])
    service_tg.press(OWNER, line["message"], pause["callback_data"])  # the line's other button is spent with it
    await deliver(service_api, bot)
    await outbox.send_due()
    assert [answer.get("text") for answer in service_tg.answered] == [None, EXPIRED]
    edit = next(edit for edit in service_tg.unbuttoned if edit["message_id"] == line["message"]["message_id"])
    assert edit["reply_markup"] == {"inline_keyboard": [[ticked(status["text"]), grey(pause["text"])]]}


async def test_an_expired_press_greys_the_buttons_without_a_tick(running, service_tg, service_api):
    bot, outbox, _, now = running
    await bot.send_status("daily:2026-10-05")
    await outbox.send_due()
    line = service_tg.sent[-1]
    [[status]] = line["params"]["reply_markup"]["inline_keyboard"]
    now[0] += BUTTON_TTL_SECONDS + 1
    service_tg.press(OWNER, line["message"], status["callback_data"])
    await deliver(service_api, bot)
    await outbox.send_due()
    assert [answer.get("text") for answer in service_tg.answered] == [EXPIRED]
    [edit] = service_tg.unbuttoned
    assert edit["reply_markup"] == {"inline_keyboard": [[grey(status["text"])]]}


async def test_a_status_button_sent_before_the_prefix_still_works(running, service_tg, service_api):
    bot, outbox, _, _ = running
    assert await bot.send_status("daily:2026-10-06")
    await outbox.send_due()
    first = service_tg.sent[-1]
    data = first["params"]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    service_tg.press(OWNER, first["message"], button_id(data))  # the bare id old buttons carry
    await deliver(service_api, bot)
    await outbox.send_due()
    assert len(service_tg.sent) == 2
    assert [answer.get("text") for answer in service_tg.answered] == [None]


# ---- 1b-7b-3 (#319): one-bot channel mode: OpenClaw answered the callback; Core's word goes in the System tab ----
async def test_an_expired_press_is_told_in_the_chat_and_answers_no_callback(running, service_tg, service_api):
    bot, outbox, _, now = running
    bot.channel = True
    await bot.send_status("daily:2026-10-05")
    await outbox.send_due()
    line = service_tg.sent[-1]
    [[status]] = line["params"]["reply_markup"]["inline_keyboard"]
    now[0] += BUTTON_TTL_SECONDS + 1
    service_tg.press(OWNER, line["message"], status["callback_data"])
    await deliver(service_api, bot)
    await outbox.send_due()
    assert service_tg.answered == []
    notice = service_tg.sent[-1]["params"]
    assert (notice["text"], notice["reply_parameters"]["message_id"]) == (EXPIRED, line["message"]["message_id"])
    [edit] = service_tg.unbuttoned  # still greyed, as without channel mode
    assert edit["reply_markup"] == {"inline_keyboard": [[grey(status["text"])]]}


async def test_a_double_tap_is_told_nothing(running, service_tg, service_api):
    """#377: the second of two quick taps finds its button used: no "no longer works" under it."""
    bot, outbox, _, now = running
    bot.channel = True
    await bot.send_status("daily:2026-10-07")
    await outbox.send_due()
    line = service_tg.sent[-1]
    data = line["params"]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    service_tg.press(OWNER, line["message"], data)
    await deliver(service_api, bot)
    await outbox.send_due()
    bot.conn.execute("UPDATE button_action SET used_at = ? WHERE used_at IS NOT NULL", (str(now[0] - 1),))
    service_tg.press(OWNER, line["message"], data)
    await deliver(service_api, bot)
    await outbox.send_due()
    assert all(sent["params"].get("text") != EXPIRED for sent in service_tg.sent)


async def test_a_good_press_answers_no_callback(running, service_tg, service_api):
    bot, outbox, _, _ = running
    bot.channel = True
    await bot.send_status("daily:2026-10-06")
    await outbox.send_due()
    first = service_tg.sent[-1]
    data = first["params"]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    service_tg.press(OWNER, first["message"], data)
    await deliver(service_api, bot)
    await outbox.send_due()
    assert service_tg.answered == []
    assert all(sent["params"].get("text") != EXPIRED for sent in service_tg.sent)


def _failed_reading(conn, evidence_id, name, space="shared", who="owner", at="2026-10-05T06:00:00.000+00:00"):
    conn.execute(
        "INSERT INTO evidence(id, space_id, kind, original_name, received_at, channel, chat_id, message_id, update_id, "
        "authenticated_subject, ingest_key, state) VALUES (?, ?, 'file', ?, ?, 'telegram', 1, ?, 1, ?, ?, 'failed')",
        (evidence_id, space, name, at, abs(hash(evidence_id)) % 100000, who, evidence_id),
    )


def _failed_send(conn, key, chat_id, error, updated_at, bot="family", origin="core", method="sendMessage"):
    conn.execute(
        "INSERT INTO outbound(idempotency_key, origin, method, chat_id, payload, state, last_error, bot, created_at, "
        "updated_at) VALUES (?, ?, ?, ?, '{\"text\": \"SECRET-text\"}', 'FAILED', ?, ?, ?, ?)",
        (key, origin, method, chat_id, error, bot, updated_at, updated_at),
    )


def _attention_texts(conn):
    return [
        json.loads(row["payload"])["text"]
        for row in conn.execute(
            "SELECT payload FROM outbound WHERE bot = 'service' AND idempotency_key LIKE 'attention:%'"
        )
    ]


async def test_needs_attention_lists_unread_originals_and_undelivered_messages(running, setup):
    """#398, owner 2026-12-17: the list the old Klepa sent; another member's private file is not named, and a message
    that did not arrive is told by whom and when, never by its text."""
    bot, _, _, now = running
    _, conn = setup
    now[0] = datetime(2026, 10, 5, 9, 0, tzinfo=UTC).timestamp()
    bot.health.clock = lambda: now[0]
    conn.execute("INSERT OR IGNORE INTO space(space_id, kind, owner_person_id, folder) "
                 "VALUES ('personal:member', 'personal', 'member', 'Member')")  # fmt: skip
    _failed_reading(conn, "e1", "bill.pdf")
    _failed_reading(conn, "e2", "diary.pdf", space="personal:member", who="member")
    _failed_reading(conn, "e3", "mine.pdf", space="personal:owner")
    _failed_send(conn, "r1", 222222, "NotSent", "2026-10-05T07:00:00.000+00:00")
    _failed_send(conn, "r2", 222222, "blocked", "2026-10-05T07:00:00.000+00:00")
    assert bot.send_attention()
    [text] = _attention_texts(conn)
    assert "bill.pdf" in text
    assert "mine.pdf" in text
    assert "diary.pdf" not in text
    assert "Member" in text
    assert "SECRET" not in text
    assert text.count("•") == 4, text


async def test_needs_attention_repeats_a_day_later_or_when_the_list_changes(running, setup):
    bot, _, _, now = running
    _, conn = setup
    assert not bot.send_attention()  # nothing to say
    _failed_reading(conn, "e1", "bill.pdf")
    assert bot.send_attention()
    now[0] += 3600
    assert not bot.send_attention()  # the same list, an hour later
    _failed_reading(conn, "e2", "card.pdf")
    assert bot.send_attention()  # the list changed
    now[0] += 23 * 3600
    assert not bot.send_attention()
    now[0] += 2 * 3600
    assert bot.send_attention()  # a day after the last
    assert len(_attention_texts(conn)) == 3
    conn.execute("UPDATE evidence SET state = 'processed'")
    now[0] += 25 * 3600
    assert not bot.send_attention()  # read again: nothing left


async def test_needs_attention_keeps_a_long_list_short(running, setup):
    bot, _, _, _ = running
    _, conn = setup
    for i in range(30):
        _failed_reading(conn, f"e{i}", f"scan-{i}.pdf")
    assert bot.send_attention()
    [text] = _attention_texts(conn)
    assert text.count("•") == 20
    assert "and 10 more" in text


async def test_the_attention_list_is_checked_while_core_runs(running, setup):
    """#398: the loop Core runs for it sends the list without anyone pressing anything."""
    from klepa_core.app import _service_loops

    bot, outbox, _, _ = running
    cfg, conn = setup
    names = [name for name, _ in _service_loops(cfg, bot, outbox)]
    assert "attention" in names
    _failed_reading(conn, "e1", "bill.pdf")
    stop = asyncio.Event()
    task = asyncio.create_task(dict(_service_loops(cfg, bot, outbox))["attention"](stop))
    await wait_until(lambda: _attention_texts(conn))
    stop.set()
    await task


async def test_only_messages_core_failed_to_send_are_told(running, setup):
    """#398 review I1, I2: a failed edit or unbutton lost nothing; a host's refusal has its own alert and a held answer
    was asked again of the person; a snapshot's mark is not a failure."""
    bot, _, _, now = running
    _, conn = setup
    now[0] = datetime(2026, 10, 5, 9, 0, tzinfo=UTC).timestamp()
    bot.health.clock = lambda: now[0]
    at = "2026-10-05T07:00:00.000+00:00"
    _failed_send(conn, "edit", 222222, "400", at, method="editMessageText")
    _failed_send(conn, "unbutton", 222222, "400", at, method="editMessageReplyMarkup")
    _failed_send(conn, "host", 222222, "held_expired", at, origin="host")
    _failed_send(conn, "copy", 222222, "snapshot", at)
    assert not bot.send_attention()
    assert "not delivered" not in bot.health.check(Probe(True)).card
    _failed_send(conn, "card", 222222, "400", at, method="sendDocument")
    assert bot.send_attention()


async def test_a_new_item_shows_above_a_long_list(running, setup):
    """#398 review I3: with more items than fit, the newest are the ones shown."""
    bot, _, _, now = running
    _, conn = setup
    now[0] = datetime(2026, 10, 5, 9, 0, tzinfo=UTC).timestamp()
    bot.health.clock = lambda: now[0]
    for i in range(25):
        _failed_reading(conn, f"e{i}", f"scan-{i}.pdf", at=f"2026-10-0{1 + i % 4}T06:{i:02d}:00.000+00:00")
    _failed_send(conn, "r1", 222222, "NotSent", "2026-10-05T07:00:00.000+00:00")
    assert bot.send_attention()
    [text] = _attention_texts(conn)
    assert text.splitlines()[1].startswith("• Not delivered")


async def test_a_long_file_name_is_cut(running, setup):
    """#398 review M2: twenty long names must still fit one Telegram message."""
    bot, _, _, _ = running
    _, conn = setup
    for i in range(30):
        _failed_reading(conn, f"e{i}", f"{i}-" + "x" * 300 + ".pdf")
    assert bot.send_attention()
    [text] = _attention_texts(conn)
    assert len(text) < 4096


# ---- #401: set aside an unreadable original; the list again only for a new item -------------------------------------
def _attention_buttons(service_tg):
    sent = [s for s in service_tg.sent if "•" in (s["params"].get("text") or "")]
    markup = sent[-1]["params"].get("reply_markup") or {}
    return sent[-1], [button for row in markup.get("inline_keyboard", []) for button in row]


async def test_an_unreadable_original_can_be_set_aside_from_the_list(running, setup, service_tg, service_api):
    """#401: a damaged or locked file fails again on every try; the owner takes it off the list and the count."""
    bot, outbox, _, now = running
    cfg, conn = setup
    _failed_reading(conn, "e1", "locked.pdf")
    assert bot.send_attention()
    await outbox.send_due()
    message, buttons = _attention_buttons(service_tg)
    [button] = [b for b in buttons if b["text"] == cfg.locale.service_text("attention_set_aside_button")]
    service_tg.press(OWNER, message["message"], button["callback_data"])
    await deliver(service_api, bot)
    await outbox.send_due()
    assert conn.execute("SELECT unread_set_aside_at FROM evidence WHERE id = 'e1'").fetchone()[0] is not None
    assert bot.health.unread() == 0
    assert any(cfg.locale.service_text("attention_set_aside_done", count=1) == s["params"].get("text")
               for s in service_tg.sent)  # fmt: skip
    now[0] += 25 * 3600
    assert not bot.send_attention()  # off the list for good
    _failed_reading(conn, "e2", "new.pdf", at="2099-01-01T00:00:00.000+00:00")  # a later one is listed again
    assert bot.send_attention()


async def test_the_button_sets_aside_only_the_files_its_list_showed(running, setup, service_tg, service_api):
    """Review of #401: a file received before the list but failing after it was never shown, so the press leaves it
    alone."""
    bot, outbox, _, _ = running
    cfg, conn = setup
    _failed_reading(conn, "e1", "locked.pdf")
    conn.execute(
        "INSERT INTO evidence(id, space_id, kind, original_name, received_at, channel, chat_id, message_id, update_id, "
        "authenticated_subject, ingest_key, state) VALUES ('e2', 'shared', 'file', 'scan.pdf', "
        "'2026-10-05T05:00:00.000+00:00', 'telegram', 1, 777, 1, 'owner', 'e2', 'stored')"
    )
    assert bot.send_attention()
    await outbox.send_due()
    conn.execute("UPDATE evidence SET state = 'failed' WHERE id = 'e2'")  # its reading fails after the list went
    message, buttons = _attention_buttons(service_tg)
    [button] = [b for b in buttons if b["text"] == cfg.locale.service_text("attention_set_aside_button")]
    service_tg.press(OWNER, message["message"], button["callback_data"])
    await deliver(service_api, bot)
    await outbox.send_due()
    aside = conn.execute("SELECT id FROM evidence WHERE unread_set_aside_at IS NOT NULL").fetchall()
    assert [row[0] for row in aside] == ["e1"]
    assert bot.health.unread() == 1


async def test_no_set_aside_button_when_the_list_shows_no_unread_file(running, setup, service_tg):
    bot, outbox, _, now = running
    _, conn = setup
    lately = datetime.fromtimestamp(now[0] - 3600, UTC).isoformat(timespec="milliseconds")
    _failed_send(conn, "r1", 222222, "NotSent", lately)
    assert bot.send_attention()
    await outbox.send_due()
    _, buttons = _attention_buttons(service_tg)
    assert buttons == []


@pytest.mark.parametrize(("sends", "shown"), [(19, ["e2"]), (20, []), (25, [])])
async def test_the_button_and_its_hint_go_with_the_files_the_list_has_room_for(running, setup, sends, shown):
    """#456: undelivered messages come first, so a long run of them leaves room for few unread files, or none."""
    bot, _, _, now = running
    _, conn = setup
    now[0] = datetime(2026, 10, 5, 9, 0, tzinfo=UTC).timestamp()
    bot.health.clock = lambda: now[0]
    for i in range(sends):
        _failed_send(conn, f"r{i}", 222222, "NotSent", f"2026-10-05T07:{i:02d}:00.000+00:00")
    for i in range(3):  # the newest first
        _failed_reading(conn, f"e{i}", f"scan-{i}.pdf", at=f"2026-10-05T06:{i:02d}:00.000+00:00")
    assert bot.send_attention()
    actions = [str(row[0]) for row in conn.execute("SELECT action FROM button_action WHERE action LIKE 'attention%'")]
    assert actions == ([f"attention_set_aside:{','.join(shown)}"] if shown else [])
    [text] = _attention_texts(conn)
    assert (bot.cfg.locale.service_text("attention_unread_hint") in text) is bool(shown)


async def test_an_item_leaving_the_list_sends_it_no_sooner(running, setup):
    """#401: a send aging out of its window, or one file read again, changes the list but tells nothing new."""
    bot, _, _, now = running
    _, conn = setup
    _failed_reading(conn, "e1", "bill.pdf")
    _failed_reading(conn, "e2", "card.pdf")
    assert bot.send_attention()
    conn.execute("UPDATE evidence SET state = 'processed' WHERE id = 'e2'")
    now[0] += 600
    assert not bot.send_attention()
    _failed_reading(conn, "e3", "visa.pdf")
    assert bot.send_attention()  # a new item: at once
    assert len(_attention_texts(conn)) == 2


async def test_an_undelivered_message_aging_out_tells_nothing_new(running, setup):
    bot, _, _, now = running
    _, conn = setup
    now[0] = datetime(2026, 10, 5, 9, 0, tzinfo=UTC).timestamp()
    bot.health.clock = lambda: now[0]
    _failed_send(conn, "r1", 222222, "NotSent", "2026-10-03T10:00:00.000+00:00")  # 47 h ago
    _failed_reading(conn, "e1", "bill.pdf")
    assert bot.send_attention()
    now[0] += 2 * 3600  # the send leaves the 48 h window
    assert not bot.send_attention()


async def test_a_time_that_is_not_iso_does_not_stop_the_list(running, setup):
    bot, _, _, _ = running
    _, conn = setup
    _failed_reading(conn, "e1", "bill.pdf", at="yesterday")
    assert bot.send_attention()
    [text] = _attention_texts(conn)
    assert "bill.pdf" in text


async def test_the_list_waits_for_the_owners_service_chat(running, setup):
    """#401: with the service bot not bound yet, nothing is sent or marked; once bound, the list goes."""
    bot, _, _, _ = running
    _, conn = setup
    conn.execute("DELETE FROM service_binding")
    _failed_reading(conn, "e1", "bill.pdf")
    assert not bot.send_attention()
    assert conn.execute("SELECT COUNT(*) FROM alert_state WHERE class LIKE 'attention%'").fetchone()[0] == 0
    conn.execute("INSERT INTO service_binding(person_id, chat_id, bound_at) VALUES ('owner', ?, 't')", (OWNER,))
    assert bot.send_attention()


async def test_the_call_for_help_after_crashes_brings_its_button(running, service_tg, service_api):
    """The owner reads "press Resume": it hangs under that very message."""
    bot, outbox, events, _ = running
    resumed = []
    bot.supervisor = SimpleNamespace(
        paused=False,
        gave_up=False,
        state=GatewayState.STOPPED,
        resume=lambda: resumed.append(1),
        describe=lambda: ("STOPPED", None),
    )
    alerts = Alerts(bot.conn, outbox, events, bot.cfg)
    alerts.with_resume = bot.queue_with_resume
    assert alerts.raise_("host_crashes_go_on")
    assert alerts.raise_("host_crashing")
    await outbox.send_due()
    help_, other = service_tg.sent
    [[button]] = help_["params"]["reply_markup"]["inline_keyboard"]
    assert button["text"] == "Resume"
    assert "reply_markup" not in other["params"]
    service_tg.press(OWNER, help_["message"], button["callback_data"])
    await deliver(service_api, bot)
    assert resumed == [1]


@pytest.mark.parametrize("language", ["en", "ru", "sr", "uk"])
def test_every_alert_that_names_resume_brings_the_button(language):
    """#904: named by the button's own label, which is not "Resume" in every language."""
    locale = load_locale(language)
    label = locale.service_text("resume_button")
    alerts = {name: locale.service[f"alert_{name}"] for name in DEFAULT_LIMITS}
    assert {name for name, text in alerts.items() if label in text} == set(WITH_RESUME)
    assert language == "en" or not any("Resume" in text for text in alerts.values())


async def test_resume_under_an_alert_does_nothing_to_a_host_that_runs(
    running, setup, service_tg, service_api, tmp_path
):
    """The refused sign-in is told while the gateway runs too: a press must not send it through the gate."""
    bot, outbox, events, _ = running
    supervisor = with_host(bot, setup, events, tmp_path)
    supervisor._set(GatewayState.RUNNING, None)
    alerts = Alerts(bot.conn, outbox, events, bot.cfg)
    alerts.with_resume = bot.queue_with_resume
    assert alerts.raise_("host_model_auth", reason="auth")
    await outbox.send_due()
    alert = service_tg.sent[-1]
    [[button]] = alert["params"]["reply_markup"]["inline_keyboard"]
    service_tg.press(OWNER, alert["message"], button["callback_data"])
    await deliver(service_api, bot)
    assert supervisor.state is GatewayState.RUNNING


async def test_resume_helps_a_silent_gateway_that_repair_gave_up_on(running, setup, service_tg, service_api, tmp_path):
    """It is on hold, not stopped: the button under "repair did not help" and the card's bring it back too."""
    bot, outbox, events, _ = running
    supervisor = with_host(bot, setup, events, tmp_path)
    supervisor._set(GatewayState.HOLD, "silent")
    assert bot._actions() == ["status", "pause"]  # repair is at it
    supervisor._gave_up = True
    assert bot._actions() == ["status", "resume"]
    alerts = Alerts(bot.conn, outbox, events, bot.cfg)
    alerts.with_resume = bot.queue_with_resume
    assert alerts.raise_("repair_gave_up", reason="silent", attempts=3)
    await outbox.send_due()
    alert = service_tg.sent[-1]
    [[button]] = alert["params"]["reply_markup"]["inline_keyboard"]
    service_tg.press(OWNER, alert["message"], button["callback_data"])
    await deliver(service_api, bot)
    assert (supervisor.state, supervisor.reason, supervisor.gave_up) == (GatewayState.STARTING, "resumed", False)


# ---- a service bot that is not bound to the config's owner (#903) --------------------------------------------------
async def test_an_owner_the_service_bot_does_not_know_reads_it_once(covered, fake_tg):
    bot, _, _ = covered
    conn, cfg, family, events = bot.conn, bot.cfg, bot.family, bot.events
    assert not tell_unbound(cfg, conn, family, events, 1.0)  # bound
    conn.execute("DELETE FROM service_binding")
    assert tell_unbound(cfg, conn, family, events, 2.0)
    assert not tell_unbound(cfg, conn, family, events, 2.0 + 400 * 86400)  # each start of Core looks
    await family.send_due()
    [notice] = fake_tg.sent
    assert (notice["params"]["chat_id"], notice["params"]["text"]) == (
        OWNER, cfg.locale.service_text("service_bot_unbound"),
    )  # fmt: skip
    bind = "INSERT INTO service_binding(person_id, chat_id, bound_at) VALUES ('owner', ?, 't')"
    conn.execute(bind, (OWNER,))
    assert not tell_unbound(cfg, conn, family, events, 3.0)
    conn.execute("UPDATE service_binding SET chat_id = ?", (STRANGER,))  # and once more when it is so again
    assert tell_unbound(cfg, conn, family, events, 4.0)
