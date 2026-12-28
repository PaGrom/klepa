"""What the owner can read of the modules at any time (#1144): Details after a press, and the card "Modules"."""

import dataclasses
import json

import pytest

from helpers import MEMBER, OWNER
from klepa_core.host.tools import ToolRefused
from klepa_core.modules import desk as desk_module
from klepa_core.modules.builtin import MODULES_CARD, builtin_lines
from klepa_core.modules.bundle import digest, read_bundle
from klepa_core.modules.card import OWN_MODULES
from klepa_core.modules.desk import SHIPPED
from modules_kit import ABOUT, CONNECT, write_bundle
from test_links_card import new_hub
from test_module_desk import LISTED, stand  # noqa: F401  the fixture
from test_module_needs import build, install

pytestmark = pytest.mark.usefixtures("core_db")


@pytest.fixture
def desk(stand, tmp_path, monkeypatch):  # noqa: F811
    (tmp_path / "none").mkdir()
    monkeypatch.setattr(desk_module, "SHIPPED", tmp_path / "none")
    stand.bot.on_modules = stand.desk.list_pressed
    return stand


@pytest.fixture
def linked(desk):
    """Where Core reads links too."""
    desk.bot.on_own = desk.desk.own_pressed
    return desk


async def pressed(stand, service_tg, service_api, label):  # noqa: F811
    """The newest message with this button, pressed in Telegram; the fake one gives the older presses again."""
    await stand.outbox.send_due()
    for message in reversed(service_tg.sent):
        rows = message["params"].get("reply_markup", {}).get("inline_keyboard", [])
        for button in (one for row in rows for one in row):
            if button["text"] == label:
                service_tg.press(OWNER, message["message"], button["callback_data"])
                await stand.bot.handle((await service_api.get_updates(None, 0))[-1])
                return
    raise AssertionError(f"no button {label}")


def live(stand, start):  # noqa: F811
    """The buttons that can still be pressed, of the message whose key starts so."""
    return [
        row["action"].rsplit(":", 1)[1]
        for row in stand.conn.execute(
            "SELECT action FROM button_action WHERE outbound_key LIKE ? AND used_at IS NULL ORDER BY rowid",
            (f"{start}%",),
        )
    ]


# ---- Details after a press -------------------------------------------------------------------------------------------
@pytest.mark.parametrize("choice", ["Only me", "The whole family", "No"])
async def test_details_can_be_read_after_every_press(desk, service_tg, service_api, choice):
    desk.ask()
    await desk.desk.look()
    await pressed(desk, service_tg, service_api, "Details")
    first = desk.last()
    assert "api.example.org:443" in first
    [card] = [message for message in service_tg.sent if "stranger" in message["params"].get("text", "").lower()][:1]
    await pressed(desk, service_tg, service_api, choice)
    assert desk.requests() == []
    assert live(desk, "module_card:") == ["more"]
    [button] = [
        one for row in card["params"]["reply_markup"]["inline_keyboard"] for one in row if one["text"] == "Details"
    ]
    for _ in range(2):  # on the old card itself, as often as they like
        service_tg.press(OWNER, card["message"], button["callback_data"])
        await desk.bot.handle((await service_api.get_updates(None, 0))[-1])
        assert desk.last() == first


async def test_the_spent_buttons_go_grey_and_details_does_not(desk, service_tg, service_api):
    desk.ask()
    await desk.desk.look()
    await pressed(desk, service_tg, service_api, "No")
    [edit] = [
        json.loads(row["payload"])
        for row in desk.conn.execute("SELECT payload FROM outbound WHERE method = 'editMessageReplyMarkup'")
    ]
    buttons = [one for row in edit["reply_markup"]["inline_keyboard"] for one in row]
    alive = [one.get("callback_data", "").startswith("klepa:") for one in buttons]
    assert alive == [False, False, False, True]
    assert buttons[-1]["text"] == "Details"


async def test_details_show_the_version_that_was_decided_on(desk):
    desk.ask()
    await desk.desk.look()
    await desk.press("Only me")
    desk.ask("two", change=[('version = "0.1.0"', 'version = "0.2.0"')], files={"new.txt": "x"})
    await desk.desk.look()
    details = desk.buttons()["Details"]
    before, _ = await desk.desk.pressed(details)
    _, more = await desk.desk.pressed(desk.buttons()["Update"])
    assert [label for [(label, _)] in more] == ["Details"]  # under the answer, by the clock of the same second
    after, _ = await desk.new_desk().pressed(details)  # after a restart too
    assert after == before


async def test_a_press_is_answered_when_its_details_cannot_be_kept(desk, monkeypatch):
    def full(*_):
        raise OSError("no space")

    monkeypatch.setattr(desk.desk, "_keep_details", full)
    desk.ask()
    await desk.desk.look()
    details = desk.buttons()["Details"]
    assert "Done." in await desk.press("Only me")
    assert (await desk.desk.pressed(details))[0] == desk.cfg.locale.service_text("module_gone")


async def test_what_was_kept_for_details_goes_with_its_button(desk):
    desk.ask()
    await desk.desk.look()
    await desk.press("No")
    kept = desk.store.root / "_details"
    await desk.desk.look()
    assert len(list(kept.iterdir())) == 1
    for name in ("0", "z"):  # whichever comes first, a folder there keeps no other
        (kept / name).mkdir()
    desk.now += 9 * 86_400
    await desk.desk.look()
    assert {one.name for one in kept.iterdir()} == {"0", "z"}


# ---- the answer after a press ----------------------------------------------------------------------------------------
async def test_the_answer_brings_details_too(desk, service_tg, service_api):
    desk.ask()
    await desk.desk.look()
    await pressed(desk, service_tg, service_api, "Only me")
    assert "Done." in desk.last()
    assert list(desk.buttons()) == ["Details"]
    await pressed(desk, service_tg, service_api, "Details")
    assert "api.example.org:443" in desk.last()


async def test_an_update_says_what_is_new_in_words(desk, monkeypatch):
    desk.listed = [LISTED, {"name": "check"}]
    desk.ask()
    await desk.desk.look()
    await desk.press("Only me")
    desk.ask("two", add=CONNECT, change=[('hosts = ["api.example.org:443"]', 'hosts = ["other.example.org:443"]')])
    await desk.desk.look()
    said = (await desk.press("Update")).split("\n")
    assert said[0] == "Done. Demo is updated."
    assert said[1:] == ["New: it can connect to other.example.org too.", "New: it asks for an account of yours."]


async def test_an_update_with_nothing_new_says_so(desk):
    desk.ask()
    await desk.desk.look()
    await desk.press("Only me")
    desk.ask("two", files={"new.txt": "x"})
    await desk.desk.look()
    said = await desk.press("Update")
    assert said.split("\n") == [
        "Done. Demo is updated.",
        "Klepa will be able to do the same as before. It connects to the same places.",
    ]


# ---- the card "Modules" ----------------------------------------------------------------------------------------------
async def test_modules_stands_beside_the_status_at_any_time(desk, service_tg, service_api):
    desk.ask()
    await desk.desk.look()
    await desk.press("Only me")
    await desk.bot.send_status("s1")
    assert set(desk.buttons()) == {"Status", "Modules"}
    for _ in range(2):
        await pressed(desk, service_tg, service_api, "Modules")
        assert "Demo" in desk.last()
        assert "On for: Owner" in desk.last()
        assert set(desk.buttons()) == {"Details: Demo"}
    for _ in range(2):
        await pressed(desk, service_tg, service_api, "Details: Demo")
        assert "api.example.org:443" in desk.last()
        assert "0.1.0" in desk.last()


async def test_the_links_moved_in_there(linked, service_tg, service_api):
    await linked.bot.send_status("s1")
    assert set(linked.buttons()) == {"Status", "Modules"}
    await pressed(linked, service_tg, service_api, "Modules")
    assert "Links" in linked.last()
    assert "Off for everyone" in linked.last()
    assert set(linked.buttons()) == {"Details: Links"}
    await pressed(linked, service_tg, service_api, "Details: Links")
    assert set(linked.buttons()) == {"Turn on: Owner", "Turn on: Member"}
    await pressed(linked, service_tg, service_api, "Turn on: Member")
    await pressed(linked, service_tg, service_api, "Modules")
    assert "On for: Member" in linked.last()


async def test_a_module_of_klepas_own_is_described_by_klepa(desk, monkeypatch):
    text, _ = await _card_with(desk, monkeypatch, "weather")
    assert desk.cfg.locale.service_text("module_does_weather") in text
    assert "author" not in text.lower()


async def _card_with(desk, monkeypatch, module_id):
    """The card with one module installed under this name, known as Klepa's own."""
    root = write_bundle(desk.tmp_path / "own", add=ABOUT, change=[('id = "demo"', f'id = "{module_id}"')])
    bundle = read_bundle(root, forbidden_hosts=())
    monkeypatch.setattr(desk_module, "RELEASED", {module_id: {digest(root)}})
    desk.store.stage([bundle])
    desk.store.install([(bundle, {"look": {"class": "query", "description": "Looks.", "schema": {}}})], ["owner"])
    return await desk.desk._list()


async def test_the_mail_without_files_is_not_said_to_open_them(desk, monkeypatch):
    text, _ = await _card_with(desk, monkeypatch, "mail")
    say = desk.cfg.locale.service_text
    assert say("module_does_mail") in text
    assert say("module_does_mail_files") not in text
    [module] = desk.store.all()
    newer = dataclasses.replace(module, tools={**module.tools, "file": {}})
    monkeypatch.setattr(desk.store, "all", lambda: [newer])
    assert say("module_does_mail_files") in (await desk.desk._list())[0]


async def test_a_strangers_words_stand_as_a_quotation(desk):
    desk.ask(add=ABOUT)
    await desk.desk.look()
    await desk.press("The whole family")
    text, rows = await desk.desk._list()
    assert "The author writes: \u201c" in text
    assert "On for: Owner, Member" in text
    [[(_, action)]] = rows
    said, _ = await desk.desk.list_pressed(action)
    assert "It is a stranger's module." in said


async def test_one_that_is_off_for_everyone_and_one_whose_files_are_gone(desk):
    desk.ask()
    await desk.desk.look()
    await desk.press("Only me")
    desk.do(action="off", module="demo", person="owner")
    await desk.desk.look()
    [[(_, action)]] = (await desk.desk._list())[1]
    assert "Off for everyone" in (await desk.desk._list())[0]
    (desk.store.get("demo").bundle / "server.py").write_text("other")
    assert "Demo" in (await desk.desk._list())[0]
    assert "gone or changed" in (await desk.desk.list_pressed(action))[0]
    desk.do(action="remove", module="demo")
    await desk.desk.look()
    assert (await desk.desk.list_pressed(action))[0] == desk.cfg.locale.service_text("module_unknown")
    assert await desk.desk._list() == (desk.cfg.locale.service_text("module_list_none"), [])


async def test_many_modules_still_fit_one_message(desk, monkeypatch):
    desk.ask(add=ABOUT)
    await desk.desk.look()
    await desk.press("Only me")
    module = desk.store.get("demo")
    monkeypatch.setattr(desk.store, "all", lambda: [module] * 60)
    text, _ = await desk.desk._list()
    assert len(text) <= 4000
    assert "The author writes" not in text
    assert text.count("On for: Owner") == 60


async def test_a_card_that_cannot_be_made_is_answered(desk, service_tg, service_api, monkeypatch):
    await desk.bot.send_status("s1")
    monkeypatch.setattr(desk.desk, "_list", lambda: 1 / 0)
    await pressed(desk, service_tg, service_api, "Modules")
    assert desk.last() == desk.cfg.locale.service_text("module_failed")


async def test_a_pinned_card_with_the_old_button_gets_the_new_one_by_itself(linked, service_tg):
    linked.bot.cfg = dataclasses.replace(linked.cfg, daily_line_at="09:00")
    linked.bot.on_modules = None
    await linked.bot.send_status("s1")
    await linked.outbox.send_due()
    await linked.bot.tend_card()
    assert set(linked.buttons()) == {"Status", "Links"}
    linked.bot.on_modules = linked.desk.list_pressed  # the newer Core
    await linked.bot.tend_card()
    assert set(linked.buttons()) == {"Status", "Modules"}
    after = len(linked.sent())
    await linked.outbox.send_due()
    await linked.bot.tend_card()
    assert len(linked.sent()) == after  # once


# ---- a sentence of the owner's ---------------------------------------------------------------------------------------
@pytest.fixture
def hub(linked):
    hub = new_hub(linked)
    linked.desk.offer_by_word(hub)
    return hub


async def test_asked_what_modules_there_are_klepa_sends_the_card(linked, hub):
    assert "modules_card(which: all|links)" in hub.part("owner")
    assert "modules_card" not in hub.part("member")
    assert "\u2026" not in "".join(builtin_lines(MODULES_CARD))  # the whole sentence reaches the model
    for _ in range(2):  # the model tries the same message again: one card
        said = await hub.call("owner", "run", "modules_card", '{"which": "all"}', chat_id=OWNER, row_id=7)
    assert "service chat" in said.text
    assert len([1 for _, item in linked.sent() if "Off for everyone" in item["text"]]) == 1
    await hub.call("owner", "run", "modules_card", '{"which": "links"}', chat_id=OWNER, row_id=7)
    assert set(linked.buttons()) == {"Turn on: Owner", "Turn on: Member"}
    with pytest.raises(ToolRefused):
        await hub.call("member", "run", "modules_card", '{"which": "all"}', chat_id=MEMBER, row_id=7)


async def test_the_model_hears_what_the_card_offers_to_add(linked, hub, monkeypatch):
    """Asked for one of them next, she said there is none (#1168)."""
    monkeypatch.setattr(desk_module, "SHIPPED", SHIPPED)
    [line] = builtin_lines(MODULES_CARD)
    assert "for a new one" in line
    said = await hub.call("owner", "run", "modules_card", '{"which": "all"}', chat_id=OWNER, row_id=7)
    assert "They can add there: Mail, Weather." in said.text


async def test_with_nothing_to_add_the_model_hears_that_too(linked, hub):
    said = await hub.call("owner", "run", "modules_card", '{"which": "all"}', chat_id=OWNER, row_id=7)
    assert "nothing more to add" in said.text


async def test_who_has_no_links_can_be_told_that_the_owner_turns_them_on(linked, hub):
    assert hub.not_theirs("member") == ""  # where Core reads no links there is nothing to turn on
    hub.builtins["links_look"] = linked.desk._asked
    assert "the owner" in hub.not_theirs("member")
    assert hub.not_theirs("owner") == ""  # who has the card for it
    linked.store.give_builtin("links", "member")
    assert hub.not_theirs("member") == ""


@pytest.mark.parametrize("why", ["sandboxed", "_closed"])
async def test_nobody_is_sent_to_the_owner_where_the_owner_has_no_card(linked, hub, why, monkeypatch):
    hub.builtins["links_look"] = linked.desk._asked
    assert hub.not_theirs("member")
    monkeypatch.setattr(hub, why, why == "_closed")
    assert "modules_card" not in hub.part("owner")
    assert hub.not_theirs("member") == ""


async def test_the_members_line_counts_only_where_they_get_it(linked, hub, monkeypatch):
    bare = desk_module.person_cost(search="member" in linked.desk.searchers, modules="")
    monkeypatch.setattr(desk_module, "TOKEN_BUDGET", bare)
    assert "member" in linked.desk._over([], ["member"])
    linked.bot.on_own = None  # Core reads no links here
    assert linked.desk._over([], ["member"]) == {}


async def test_where_core_reads_no_links_the_model_hears_so(linked, hub):
    linked.bot.on_own = None
    said = await hub.call("owner", "run", "modules_card", '{"which": "links"}', chat_id=OWNER, row_id=7)
    assert "no links" in said.text
    assert linked.sent() == []


# ---- what comes with Klepa and is not installed ----------------------------------------------------------------------
@pytest.fixture
def shipped(desk, monkeypatch):
    """Klepa comes with one module, `weather`."""
    root = desk.tmp_path / "with-klepa"
    write_bundle(root / "weather", add=ABOUT, change=[('id = "demo"', 'id = "weather"')])
    monkeypatch.setattr(desk_module, "SHIPPED", root)
    return desk


async def test_what_can_be_added_stands_at_the_end(shipped):
    shipped.ask()
    await shipped.desk.look()
    await shipped.press("Only me")
    text, rows = await shipped.desk._list()
    does = shipped.cfg.locale.service_text("module_does_weather")
    assert text.endswith(f"On for: Owner\n\nCan be added:\n\nLookout\n{does}")
    assert rows == [[("Details: Demo", "modules:demo")], [("Add: Lookout", "modules:+weather")]]


async def test_with_nothing_installed_it_still_says_what_can_be_added(shipped):
    text, rows = await shipped.desk._list()
    assert shipped.cfg.locale.service_text("module_list_none") in text
    assert "Can be added:" in text
    assert [label for [(label, _)] in rows] == ["Add: Lookout"]


async def test_add_brings_the_install_card_and_nothing_else(shipped, service_tg, service_api):
    await shipped.bot.send_status("s1")
    await pressed(shipped, service_tg, service_api, "Modules")
    before = len(shipped.sent())
    await pressed(shipped, service_tg, service_api, "Add: Lookout")
    [(key, card)] = shipped.sent()[before:]  # one message for one press
    assert key.startswith("module_card:")
    assert card["text"].startswith("Lookout: may Klepa look around?")
    assert shipped.store.all() == []  # nothing by itself
    await shipped.desk.look()
    assert len(shipped.sent()) == before + 1
    await pressed(shipped, service_tg, service_api, "Only me")
    assert shipped.store.people("weather") == ["owner"]
    text, rows = await shipped.desk._list()
    assert "Can be added" not in text
    assert [label for [(label, _)] in rows] == ["Details: Lookout"]


async def test_pressed_again_the_card_comes_anew_and_the_older_one_goes(shipped, service_tg, service_api):
    await shipped.bot.send_status("s1")
    await pressed(shipped, service_tg, service_api, "Modules")
    for _ in range(2):
        await pressed(shipped, service_tg, service_api, "Add: Lookout")
    cards = [key for key, _ in shipped.sent() if key.startswith("module_card:")]
    assert len(cards) == 2
    assert (live(shipped, cards[0]), len(live(shipped, cards[1]))) == ([], 4)
    assert len(shipped.requests()) == 1


async def test_what_was_added_meanwhile_or_never_came_with_klepa(shipped):
    _, [[(_, action)]] = await shipped.desk._list()
    await shipped.desk.list_pressed(action)
    await shipped.press("Only me")
    said, _ = await shipped.desk.list_pressed(action)
    assert "0.1.0" in said
    assert shipped.requests() == []
    assert (await shipped.desk.list_pressed("modules:+../weather"))[0] == shipped.cfg.locale.service_text(
        "module_unknown"
    )
    assert shipped.requests() == []


async def test_one_that_cannot_be_started_is_told(shipped):
    shipped.listed = RuntimeError("broken")
    said, _ = await shipped.desk.list_pressed("modules:+weather")
    assert said == shipped.cfg.locale.service_text("module_unusable")
    assert shipped.requests() == []


# ---- what the review found -------------------------------------------------------------------------------------------
def test_klepa_says_of_each_that_comes_with_her_what_it_does():
    assert {folder.name for folder in SHIPPED.iterdir() if (folder / "plugin.json").is_file()} == OWN_MODULES


@pytest.mark.parametrize("short", [False, True])
async def test_a_stranger_that_calls_itself_klepas_own_is_told_from_it(desk, monkeypatch, short):
    desk.ask(change=[('id = "demo"', 'id = "mail"'), ('title = "Demo"', 'title = "Mail (comes with Klepa)"')])
    await desk.desk.look()
    await desk.press("Only me")
    if short:  # so many modules that only the shortest list fits
        monkeypatch.setattr(desk_module, "fits", lambda text: False)
    text, _ = await desk.desk._list()
    assert "Mail (comes with Klepa)\nIt is a stranger's module.\nOn for: Owner" in text


async def test_one_whose_files_changed_is_not_said_to_work(desk):
    desk.ask()
    await desk.desk.look()
    await desk.press("Only me")
    [module] = desk.store.all()
    with (module.bundle / "module.toml").open("a", encoding="utf-8") as file:
        file.write("# changed\n")
    text, _ = await desk.desk._list()
    assert desk.cfg.locale.service_text("module_lost", title="Demo") in text


async def test_details_of_two_that_came_together(desk, tmp_path):
    base = build(tmp_path / "given", "base")
    await install(desk, base, build(tmp_path / "given", "top", {"base": ">=0.1,<1"}))
    [name] = [path.name for path in (desk.store.root / desk_module.DETAILS).iterdir()]
    first, second = desk.desk._kept_details(name)
    assert "The base" in first
    assert "The top" in second
    before = len(desk.sent())
    [more] = desk.conn.execute("SELECT DISTINCT action FROM button_action WHERE action LIKE '%:more'").fetchall()
    said, _ = await desk.desk.pressed(more["action"])
    assert (desk.last(), said) == (first, second)
    assert len(desk.sent()) == before + 1
