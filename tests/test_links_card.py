"""The owner turns the links on and off for a member with a card in the service chat (#1112)."""

import asyncio
import dataclasses

import pytest

from helpers import MEMBER, OWNER
from klepa_core.host.tools import ToolRefused
from klepa_core.modules import desk as desk_module
from klepa_core.modules.hub import ModuleHub
from test_module_desk import Stand, stand  # noqa: F401  the fixture

pytestmark = pytest.mark.usefixtures("core_db")


@pytest.fixture
def own(stand):  # noqa: F811
    stand.bot.on_own = stand.desk.own_pressed
    return stand


async def pressed(stand, service_tg, service_api, label):  # noqa: F811
    """The newest message with this button, pressed in Telegram."""
    await stand.outbox.send_due()
    for message in reversed(service_tg.sent):
        rows = message["params"].get("reply_markup", {}).get("inline_keyboard", [])
        for button in (one for row in rows for one in row):
            if button["text"] == label:
                service_tg.press(OWNER, message["message"], button["callback_data"])
                for update in await service_api.get_updates(None, 0):
                    await stand.bot.handle(update)
                return
    raise AssertionError(f"no button {label}")


async def test_the_card_stands_beside_the_status_at_any_time(own, service_tg, service_api):
    await own.bot.send_status("s1")
    for number in (1, 2):  # the button is not spent by a press
        await pressed(own, service_tg, service_api, "Links")
        cards = [item["text"] for _, item in own.sent() if "Member: off" in item["text"]]
        assert len(cards) == number
    assert "Owner: off" in own.last()
    assert "address" in own.last()
    assert "Anthropic" in own.last()
    assert set(own.buttons()) == {"Turn on: Owner", "Turn on: Member"}
    assert own.store.builtin_people("links") == []


async def test_a_press_gives_the_links_and_the_answer_can_take_them_back(own, service_tg, service_api):
    await own.bot.send_status("s1")
    await pressed(own, service_tg, service_api, "Links")
    await pressed(own, service_tg, service_api, "Turn on: Member")
    assert own.store.builtin_people("links") == ["member"]
    assert "Member" in own.last()
    assert set(own.buttons()) == {"Turn off: Member"}
    await pressed(own, service_tg, service_api, "Turn off: Member")
    assert own.store.builtin_people("links") == []
    assert set(own.buttons()) == {"Turn on: Member"}
    await pressed(own, service_tg, service_api, "Links")
    assert "Member: off" in own.last()


async def test_an_old_card_does_what_its_button_says(own, service_tg, service_api):
    """Turned on by another way meanwhile: the button does not turn it off."""
    await own.bot.send_status("s1")
    await pressed(own, service_tg, service_api, "Links")
    own.store.give_builtin("links", "member")
    await pressed(own, service_tg, service_api, "Turn on: Member")
    assert own.store.builtin_people("links") == ["member"]


async def test_over_the_budget_nothing_changes_and_the_button_comes_again(own, service_tg, service_api, monkeypatch):
    monkeypatch.setattr(desk_module, "TOKEN_BUDGET", 100)
    await own.bot.send_status("s1")
    await pressed(own, service_tg, service_api, "Links")
    await pressed(own, service_tg, service_api, "Turn on: Member")
    assert own.store.builtin_people("links") == []
    assert "tokens" in own.last()
    assert set(own.buttons()) == {"Turn on: Member"}


async def test_a_press_that_fails_is_answered(own, service_tg, service_api, monkeypatch):
    await own.bot.send_status("s1")
    await pressed(own, service_tg, service_api, "Links")
    monkeypatch.setattr(own.store, "give_builtin", lambda *_: 1 / 0)
    await pressed(own, service_tg, service_api, "Turn on: Member")
    assert own.last() == own.cfg.locale.service_text("module_failed")


async def test_without_the_links_there_is_no_button(stand):  # noqa: F811
    """No host, or one that does not read links: nothing to give."""
    await stand.bot.send_status("s1")
    assert set(stand.buttons()) == {"Status"}


async def test_the_command_answers_with_the_card(own):
    own.do(action="on", module="links", person="member")
    await own.desk.look()
    assert "Member: on" in own.last()
    assert set(own.buttons()) == {"Turn on: Owner", "Turn off: Member"}


def new_hub(own):
    return ModuleHub(own.store, own.events, None, masks=lambda: None, forbidden_hosts=(), sandboxed=True)


@pytest.fixture
def hub(own):
    hub = new_hub(own)
    own.desk.offer_by_word(hub)
    return hub


async def test_a_sentence_of_the_owners_brings_the_card_and_changes_nothing(own, hub):
    assert "modules_card(" in hub.part("owner")
    for _ in range(2):  # the model tries the same message again: one card
        said = await hub.call("owner", "run", "modules_card", '{"which": "links"}', chat_id=OWNER, row_id=7)
    assert "service chat" in said.text
    assert len([1 for _, item in own.sent() if "Member: off" in item["text"]]) == 1
    assert own.store.builtin_people("links") == []


async def test_nobody_else_can_ask_for_the_card(own, hub):
    assert "modules_card" not in hub.part("member")
    with pytest.raises(ToolRefused):
        await hub.call("member", "run", "modules_card", '{"which": "links"}', chat_id=MEMBER, row_id=7)
    assert own.sent() == []


async def test_with_no_service_chat_the_model_hears_so(own, hub):
    own.conn.execute("DELETE FROM service_binding")
    said = await hub.call("owner", "run", "modules_card", '{"which": "links"}', chat_id=OWNER, row_id=7)
    assert "no service chat" in said.text


async def test_the_owners_budget_counts_the_line_for_the_card(own, monkeypatch):
    before = desk_module.person_cost(search="owner" in own.desk.searchers, modules="")
    monkeypatch.setattr(desk_module, "TOKEN_BUDGET", before + 5)
    assert own.desk._over([], ["owner"]) == {}
    own.desk.offer_by_word(new_hub(own))
    assert own.desk._over([], ["owner"])


async def test_a_command_that_was_answered_never_runs_again(own, service_tg, service_api, monkeypatch):
    """Core was killed before its request was deleted: what the owner pressed since stands."""
    own.do(action="on", module="links", person="member")

    async def killed(path):
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(own.desk, "_forget", killed)
        with pytest.raises(asyncio.CancelledError):
            await own.desk.look()
    await pressed(own, service_tg, service_api, "Turn off: Member")
    await own.new_desk().look()
    assert own.store.builtin_people("links") == []
    assert own.requests() == []


async def test_a_card_that_cannot_be_made_does_not_hold_up_other_requests(own, monkeypatch):
    own.do(action="on", module="links", person="member")
    monkeypatch.setattr(own.desk, "_own_card", lambda *_: 1 / 0)
    await own.desk.look()
    assert "Member: links are on" in own.last()  # they are, whatever became of the card
    assert set(own.buttons()) == {"Turn off: Member"}
    assert own.requests() == []


async def test_where_core_reads_no_links_the_command_shows_no_dead_buttons(stand):  # noqa: F811
    stand.do(action="on", module="links", person="member")
    await stand.desk.look()
    assert "Member: on" in stand.last()
    assert stand.buttons_or_none() is None


async def test_an_old_button_where_core_reads_no_links_says_it_is_dead(own, service_tg, service_api):
    await own.bot.send_status("s1")
    await pressed(own, service_tg, service_api, "Links")
    own.bot.on_own = None
    await pressed(own, service_tg, service_api, "Turn on: Member")
    assert own.last() == own.cfg.locale.service_text("button_expired")
    assert own.store.builtin_people("links") == []


async def test_a_pinned_card_from_before_gets_the_button_by_itself(stand, service_tg):  # noqa: F811
    stand.bot.cfg = dataclasses.replace(stand.cfg, daily_line_at="09:00")
    await stand.bot.send_status("s1")
    await stand.outbox.send_due()
    await stand.bot.tend_card()
    assert set(stand.buttons()) == {"Status"}
    stand.bot.on_own = stand.desk.own_pressed  # the newer Core
    before = len(stand.sent())
    await stand.bot.tend_card()
    assert set(stand.buttons()) == {"Status", "Links"}
    after = len(stand.sent())
    assert after > before
    await stand.outbox.send_due()
    await stand.bot.tend_card()
    assert len(stand.sent()) == after  # once
