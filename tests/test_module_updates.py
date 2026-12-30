"""Klepa offers the updates of her own modules by herself (#882)."""

import asyncio
import os
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from helpers import OWNER
from klepa_core.app import acquire_lock
from klepa_core.modules import desk as desk_module
from klepa_core.modules.bundle import digest, read_bundle
from klepa_core.modules.process import ModuleFailed
from klepa_core.modules.released import RELEASED
from klepa_core.upgrade import LOCK_NAME
from modules_kit import ABOUT, write_bundle
from test_module_desk import stand  # noqa: F401 (a fixture)

NEW = {"server.py": "new"}


def test_every_version_that_ships_is_known_as_klepas_own():
    """Whoever changes a module that comes with Klepa adds its new hash to released.py, and takes none of a released
    version away: by these an installed one is known, and gets the update."""
    shipped = {path.name for path in desk_module.SHIPPED.iterdir() if path.is_dir()}
    assert shipped
    for module_id in shipped:
        assert digest(desk_module.SHIPPED / module_id) in RELEASED[module_id], module_id
    assert RELEASED["mail"].keys() >= {"4a90efb406b0d54c505ed19742f769f757481a3c06edc68dba124fdb0f6404de"}  # 0.3.84's
    assert RELEASED["weather"].keys() >= {
        "39e76860d6a4fb63eb07abe8e99e3735caae58a910232ef5a026bde23c8f3140"
    }  # 0.3.79's


class Own:
    """Klepa's own modules: one version installed, another in the Klepa that runs now."""

    def __init__(self, stand, monkeypatch, tmp_path):  # noqa: F811
        self.stand, self.tmp_path, self.released = stand, tmp_path, {}
        self.shipped = tmp_path / "klepas-own"
        self.shipped.mkdir()
        monkeypatch.setattr(desk_module, "SHIPPED", self.shipped)
        monkeypatch.setattr(desk_module, "RELEASED", self.released)
        zone = ZoneInfo(stand.cfg.timezone)
        noon = datetime.fromtimestamp(stand.now, zone).replace(hour=12, minute=0, second=0, microsecond=0)
        self.at(noon)

    def at(self, moment):
        self.stand.now = moment.timestamp()
        self.moment = moment

    def later(self, **delta):
        self.at(self.moment + timedelta(**delta))

    def install(self, module_id="demo", people=("owner",), known=True):
        write = [('id = "demo"', f'id = "{module_id}"')]
        old = read_bundle(self._write(f"{module_id}-old", write, {}), forbidden_hosts=())
        if known:
            self.released[module_id] = {old.sha256}
        self.stand.store.stage([old])
        self.stand.store.install([(old, {"look": {"class": "query", "description": "Looks.", "schema": {}}})], people)
        return old

    def ship(self, module_id="demo", files=None, **more):
        write = [('id = "demo"', f'id = "{module_id}"'), *more.pop("change", [])]
        return self._write(self.shipped / module_id, write, NEW if files is None else files, **more)

    def _write(self, folder, change, files, **more):
        return write_bundle(self.tmp_path / folder, change=change, files=files, add=ABOUT, **more)

    def cfg_text(self, key):
        return self.stand.cfg.locale.service_text(key)

    def cards(self):
        return [item["text"] for key, item in self.stand.sent() if key.startswith("module_card:")]


@pytest.fixture
def own(stand, monkeypatch, tmp_path):  # noqa: F811
    return Own(stand, monkeypatch, tmp_path)


async def test_the_owner_gets_the_update_card_by_itself_and_the_press_updates(own):
    own.install(people=["owner", "member"])
    own.ship()
    await own.stand.desk.look()

    [card] = own.cards()
    assert "update" in card.lower()
    assert "stranger" not in card
    assert list(own.stand.buttons()) == ["Update", "Skip this version", "About the module"]
    assert own.stand.text_of_installed("demo") != "new"  # nothing by itself

    await own.stand.press("Update")
    assert own.stand.text_of_installed("demo") == "new"
    assert own.stand.store.people("demo") == ["member", "owner"]
    own.later(days=2)
    await own.stand.desk.look()
    assert len(own.cards()) == 1


async def test_a_no_is_remembered_until_the_next_version(own):
    own.install()
    own.ship()
    await own.stand.desk.look()
    await own.stand.press("Skip this version")
    own.later(days=30)
    own.stand.desk = own.stand.new_desk()  # by Core's next start as well
    await own.stand.desk.look()
    assert len(own.cards()) == 1

    (own.shipped / "demo" / "server.py").write_text("newer")
    own.later(minutes=11)
    await own.stand.desk.look()
    assert len(own.cards()) == 2


async def test_a_no_to_a_card_the_owner_asked_for_counts_too(own):
    own.install()
    own.ship()
    bundle = read_bundle(own.shipped / "demo", forbidden_hosts=())
    own.at(own.moment.replace(hour=3))  # the owner's own request does not wait for the morning
    desk_module.leave_request(
        own.stand.store.root, {"action": "install", "modules": ["demo"], "sources": [""]}, [bundle]
    )
    await own.stand.desk.look()
    await own.stand.press("Skip this version")
    own.later(days=1, hours=9)
    await own.stand.desk.look()
    assert len(own.cards()) == 1


async def test_the_same_files_and_a_strangers_module_are_left_alone(own):
    own.install("one")
    own.ship("one", files={})
    own.install("two", known=False)  # a stranger's, of the same name as one of Klepa's
    own.ship("two")
    own.install("three")  # it comes with Klepa no more
    await own.stand.desk.look()
    assert own.cards() == []
    assert own.stand.requests() == []


async def test_one_card_a_day_and_none_at_night(own):
    for one in ("aa", "bb"):
        own.install(one)
        own.ship(one)
    own.at(own.moment.replace(hour=23, minute=30))
    await own.stand.desk.look()
    assert own.cards() == []
    own.at(own.moment.replace(hour=9, minute=0) + timedelta(days=1))
    for _ in range(3):
        await own.stand.desk.look()
        own.later(minutes=11)
    assert len(own.cards()) == 1
    own.at(own.moment.replace(hour=8, minute=5) + timedelta(days=1))  # another day, though not 24 hours
    await own.stand.desk.look()
    assert len(own.cards()) == 2


async def test_no_card_while_an_upgrade_runs_or_the_chat_is_not_bound(own):
    """A rollback puts the database back, and the older Klepa would find the request of the newer one's module."""
    own.install()
    own.ship()
    own.stand.cfg.data_dir.mkdir(parents=True, exist_ok=True)
    lock = acquire_lock(own.stand.cfg.data_dir / LOCK_NAME)
    try:
        await own.stand.desk.look()
        assert (own.cards(), own.stand.requests()) == ([], [])
    finally:
        os.close(lock)
    own.stand.conn.execute("DELETE FROM service_binding")
    own.later(minutes=11)
    await own.stand.desk.look()
    assert own.stand.requests() == []


async def test_a_module_that_does_not_start_is_not_told_and_holds_up_no_other(own):
    for one in ("aa", "bb"):
        own.install(one)
        own.ship(one)
    good = own.stand.desk.lister

    async def lister(bundle):
        if bundle.id == "aa":
            raise ModuleFailed("no")
        return await good(bundle)

    own.stand.desk.lister = lister
    await own.stand.desk.look()
    assert len(own.cards()) == 1
    assert len(own.stand.sent()) == 1  # the owner asked for nothing: no word that it failed
    [name] = own.stand.requests()
    assert (own.stand.store.root / "_requests" / name / "bb").is_dir()


async def test_a_core_stopped_before_the_card_went_out_offers_it_again_by_the_same_rules(own):
    """What is left on disk is no request of the owner's: no card at night, and no word that a module failed."""
    own.install()
    own.ship()

    async def stopped(bundle):
        raise asyncio.CancelledError

    own.stand.desk.lister = stopped
    with pytest.raises(asyncio.CancelledError):
        await own.stand.desk.look()
    assert len(own.stand.requests()) == 1

    own.at(own.moment.replace(hour=23, minute=30))
    own.stand.desk = own.stand.new_desk()
    await own.stand.desk.look()
    assert (own.cards(), own.stand.requests()) == ([], [])
    own.at(own.moment.replace(hour=9, minute=0) + timedelta(days=1))
    await own.stand.desk.look()
    assert len(own.cards()) == 1
    own.stand.desk = own.stand.new_desk()  # once the card is out, it waits like any other
    await own.stand.desk.look()
    await own.stand.press("Update")
    assert own.stand.text_of_installed("demo") == "new"


async def test_what_the_new_version_needs_comes_with_it(own):
    own.install("aa")
    folder = own.ship("aa")
    manifest = Path(folder) / "io.github.pagrom.klepa" / "klepa-module.toml"
    manifest.write_text(manifest.read_text() + '\n[needs]\nbb = ">=0.1,<1"\n')
    own.ship("bb")
    await own.stand.desk.look()
    assert len(own.cards()) == 2
    await own.stand.press("Update")
    assert [module.id for module in own.stand.store.all()] == ["aa", "bb"]


async def test_the_looks_are_ten_minutes_apart(own, monkeypatch):
    own.install()
    own.ship()
    looks = []
    monkeypatch.setattr(desk_module, "whole_plan", lambda *args: looks.append(1) or (_ for _ in ()).throw(OSError()))
    for _ in range(3):
        await own.stand.desk.look()
        own.later(seconds=3)
    assert len(looks) == 1


def leave_own(own, source=""):
    """A request for the module as it ships now, as `module install` leaves it."""
    bundle = read_bundle(own.shipped / "demo", forbidden_hosts=())
    what = {"action": "install", "modules": ["demo"], "sources": [source]}
    return desk_module.leave_request(own.stand.store.root, what, [bundle])


async def test_a_newer_version_takes_the_place_of_a_card_nobody_answered(own, service_tg, service_api):
    """#1138: an old install card kept the update back for a week."""
    own.install()
    own.ship()
    old = leave_own(own)
    await own.stand.desk.look()
    await own.stand.outbox.send_due()
    message = service_tg.sent[-1]
    button = message["params"]["reply_markup"]["inline_keyboard"][0][0]
    (own.shipped / "demo" / "server.py").write_text("newer")
    own.later(days=1)
    await own.stand.desk.look()
    assert len(own.cards()) == 2
    assert old not in own.stand.requests()
    assert len(own.stand.requests()) == 1

    own.stand.bot.on_module = own.stand.desk.pressed
    service_tg.press(OWNER, message["message"], button["callback_data"])  # the old card is dead
    for update in await service_api.get_updates(None, 0):
        await own.stand.bot.handle(update)
    assert own.stand.text_of_installed("demo") not in ("new", "newer")
    await own.stand.press("Update")
    assert own.stand.text_of_installed("demo") == "newer"


async def test_a_waiting_card_of_these_very_files_or_from_a_folder_stays(own):
    own.install()
    own.ship()
    same = leave_own(own)
    await own.stand.desk.look()
    own.later(days=1)
    await own.stand.desk.look()
    assert (len(own.cards()), own.stand.requests()) == (1, [same])

    own.later(days=8)  # it is over
    await own.stand.desk.look()
    from_folder = leave_own(own, "my-folder")
    await own.stand.desk.look()
    (own.shipped / "demo" / "server.py").write_text("newer")
    own.later(days=1)
    await own.stand.desk.look()
    assert own.stand.requests() == [from_folder]  # the owner chose that folder


async def test_an_old_card_stays_when_the_new_version_cannot_be_offered(own):
    own.install()
    own.ship()
    old = leave_own(own)
    await own.stand.desk.look()
    (own.shipped / "demo" / "server.py").write_text("newer")
    own.stand.listed = ModuleFailed("start")
    own.later(days=1)
    await own.stand.desk.look()
    assert own.stand.requests() == [old]


async def test_a_press_on_its_way_is_not_overtaken_by_the_newer_card(own):
    """The press waits for the desk, which looks for updates just now: the owner gets what they pressed."""
    own.install()
    own.ship()
    old = leave_own(own)
    await own.stand.desk.look()
    (own.shipped / "demo" / "server.py").write_text("newer")
    own.later(days=1)
    own.stand.desk._pressed_now.add(old)
    await own.stand.desk.look()
    assert own.stand.requests() == [old]


async def test_an_old_version_that_is_installed_leaves_the_card_of_the_newer_one(own):
    own.install()
    own.ship()
    leave_own(own, "my-folder")
    await own.stand.desk.look()
    (own.shipped / "demo" / "server.py").write_text("newer")
    newer = leave_own(own)
    old_card = own.stand.buttons()
    await own.stand.desk.look()
    assert await own.stand.desk.pressed(old_card["Update"])
    assert own.stand.text_of_installed("demo") == "new"
    assert own.stand.requests() == [newer]


async def test_a_module_that_was_installed_needs_its_other_cards_no_more(own):
    own.ship()
    leave_own(own)
    await own.stand.desk.look()
    from_folder = leave_own(own, "my-folder")
    await own.stand.desk.look()
    leave_own(own)
    await own.stand.desk.look()
    assert len(own.cards()) == 3
    await own.stand.press("Only me")
    assert own.stand.text_of_installed("demo") == "new"
    assert own.stand.requests() == [from_folder]


async def test_a_press_while_the_newer_version_is_tried_is_not_lost(own):
    """The desk starts the new version, which takes seconds; the owner presses the old card meanwhile."""
    own.install()
    own.ship()
    old = leave_own(own)
    await own.stand.desk.look()
    old_card = own.stand.buttons()
    (own.shipped / "demo" / "server.py").write_text("newer")
    own.later(days=1)
    lister, presses = own.stand.desk.lister, []

    async def slow(bundle):
        presses.append(asyncio.create_task(own.stand.desk.pressed(old_card["Update"])))
        await asyncio.sleep(0)
        return await lister(bundle)

    own.stand.desk.lister = slow
    await own.stand.desk.look()
    own.stand.desk.lister = lister
    assert own.cfg_text("module_gone") not in [await one for one in presses]
    assert own.stand.text_of_installed("demo") == "new"
    assert old not in own.stand.requests()
    assert len(own.stand.requests()) == 1  # the newer version's card


async def test_a_request_that_has_no_card_yet_is_answered(own):
    own.ship()
    leave_own(own)
    await own.stand.desk.look()
    typed_again = leave_own(own)
    await own.stand.press("Only me")
    assert own.stand.requests() == [typed_again]


async def test_a_kill_while_a_card_is_withdrawn_tells_the_owner_nothing(own, monkeypatch):
    own.install()
    own.ship()
    old = leave_own(own)
    await own.stand.desk.look()
    (own.shipped / "demo" / "server.py").write_text("newer")
    own.later(days=1)
    forget = own.stand.desk._forget

    async def killed(path):
        if path.name == old:
            raise asyncio.CancelledError
        await forget(path)

    with monkeypatch.context() as patch:
        patch.setattr(own.stand.desk, "_forget", killed)
        with pytest.raises(asyncio.CancelledError):
            await own.stand.desk.look()
    own.stand.desk = own.stand.new_desk()
    await own.stand.desk.look()
    assert own.cfg_text("module_gone") not in [item["text"] for _, item in own.stand.sent()]


async def old_card_and_a_newer_version(own):
    own.install()
    own.ship()
    old = leave_own(own)
    await own.stand.desk.look()
    (own.shipped / "demo" / "server.py").write_text("newer")
    own.later(days=1)
    return old


async def test_a_card_whose_request_cannot_be_deleted_stays_alive(own, monkeypatch):
    old = await old_card_and_a_newer_version(own)
    forget = own.stand.desk._forget

    async def stuck(path):
        if path.name == old:
            own.stand.desk._stuck.add(old)
        else:
            await forget(path)

    with monkeypatch.context() as patch:
        patch.setattr(own.stand.desk, "_forget", stuck)
        await own.stand.desk.look()
    own.stand.desk = own.stand.new_desk()
    await own.stand.desk.look()
    assert own.cfg_text("module_gone") not in [item["text"] for _, item in own.stand.sent()]
    assert old in own.stand.requests()


async def test_a_stop_after_the_request_is_deleted_tells_the_owner_nothing(own, monkeypatch):
    old = await old_card_and_a_newer_version(own)
    forget = own.stand.desk._forget

    async def stopped(path):
        await forget(path)
        if path.name == old:
            raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(own.stand.desk, "_forget", stopped)
        with pytest.raises(asyncio.CancelledError):
            await own.stand.desk.look()
    own.stand.desk = own.stand.new_desk()
    await own.stand.desk.look()
    assert own.cfg_text("module_gone") not in [item["text"] for _, item in own.stand.sent()]
    assert len(own.stand.requests()) == 1  # the newer version's
