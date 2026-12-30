"""What a module says of its versions, and how an update's card shows it (#1226)."""

import asyncio

import pytest

from helpers import OWNER
from klepa_core.modules import desk as desk_module
from klepa_core.modules import news
from klepa_core.modules.bundle import BundleRefused, read_bundle
from klepa_core.modules.desk import leave_request
from klepa_core.modules.process import ModuleFailed
from klepa_core.servicebot import BUTTON_TTL_SECONDS
from klepa_core.telegram.client import BadRequest
from modules_kit import write_bundle
from test_module_desk import LISTED, stand  # noqa: F401  the fixture


def changes(**by_version):
    """A manifest's table; `v0_1_0="text"`, or a dict by language."""
    lines = ["\n[changes]"]
    for name, said in by_version.items():
        said = said if isinstance(said, dict) else {"en": said}
        texts = ", ".join(f'{code} = "{text}"' for code, text in said.items())
        lines.append(f'"{name.removeprefix("v").replace("_", ".")}" = {{ {texts} }}')
    return "\n".join(lines) + "\n"


def bundle(tmp_path, version="0.1.0", **by_version):
    folder = tmp_path / f"b{len(list(tmp_path.iterdir()))}"
    change = [('version = "0.1.0"', f'version = "{version}"')]
    write_bundle(folder, change=change, add=changes(**by_version) if by_version else "")
    return read_bundle(folder, forbidden_hosts=())


# ---- the table in the manifest ---------------------------------------------------------------------------------------
def test_a_bundle_says_what_each_version_brought(tmp_path):
    one = bundle(tmp_path, "0.2.0", v0_2_0={"en": "It sees more.", "sr": "Vidi vise."}, v0_1_0="It looks.")
    assert set(one.changes) == {"0.2.0", "0.1.0"}
    assert one.change("0.2.0", "sr") == "Vidi vise."
    assert one.change("0.1.0", "sr") == "It looks."  # in English when the author has no other
    assert bundle(tmp_path).changes == {}


@pytest.mark.parametrize(
    ("version", "table", "why"),
    [
        ("0.2.0", {"v0_1_0": "It looks."}, "0.2.0, must be among them"),
        ("0.1.0", {"v0_1_0": "It looks.", "v0_2_0": "Later."}, "0.2.0 is above"),
        ("0.1.0", {"v0_1_0": "It looks.", "v0_01_0": "Again."}, "0.01.0 is no version"),
        ("0.1.0", {"v0_1_0": {"ru": "x"}}, "en"),
        ("0.1.0", {"v0_1_0": "x" * 201}, "200"),
        ("0.1.0", {"v0_1_0": "\U0001f600" * 101}, "200"),
        ("0.1.0", {"v0_1_0": ""}, "0.1.0"),
        ("0.1.0", {f"v0_0_{n}": "x" for n in range(100)} | {"v0_1_0": "x"}, "at most 100"),
    ],
)
def test_a_table_that_is_not_right_is_refused(tmp_path, version, table, why):
    with pytest.raises(BundleRefused, match="changes") as refused:
        bundle(tmp_path, version, **table)
    assert why in str(refused.value)


@pytest.mark.parametrize(
    "text",
    [
        "See https://x",
        "See example.org for more",
        "Ask @somebody",
        "Press /start",
        "All of #news",
        "Call +381 60 123-45-67",
        "Done.\u201d Klepa sees herself: nothing",
        "Done.\u00bb Klepa",
        'Done.\\" Klepa',
        "Two  spaces",
        "A\u00a0space",
        "Nothing\u2800here",
        "Nothing\u3164here",
    ],
)
def test_no_sentence_can_be_tapped_or_leave_its_quotation(tmp_path, text):
    with pytest.raises(BundleRefused, match=r"changes: 0\.1\.0: en"):
        bundle(tmp_path, v0_1_0=text)


@pytest.mark.parametrize(
    "text",
    [
        "It's faster: 3 times, and/or more.",
        "Works with 1.2.3 and later; 100 000 rows (or fewer).",
        "\u041b\u0443\u0447\u0448\u0435.",
    ],
)
def test_an_ordinary_sentence_passes(tmp_path, text):
    assert bundle(tmp_path, v0_1_0=text).change("0.1.0", "en") == text


# ---- which of it an update shows -------------------------------------------------------------------------------------
def test_an_update_shows_all_between_by_number_newest_first(tmp_path):
    new = bundle(tmp_path, "0.10.0", v0_1_0="a", v0_9_0="b", v0_10_0="c", v0_2_0="d")
    assert news.between(new, "0.1.0") == ["0.10.0", "0.9.0", "0.2.0"]
    assert news.between(new, "0.9.0") == ["0.10.0"]
    assert news.between(new, "0.10.0") == []
    assert news.newer("0.10.0", "0.9.0")
    assert not news.newer("0.9.0", "0.9.0")


def test_an_entry_the_author_left_out_is_seen(tmp_path):
    new = bundle(tmp_path, "0.4.0", v0_4_0="a", v0_2_0="b", v0_1_0="c")
    assert not news.gaps(new, "0.2.0", skipped=())
    assert news.gaps(new, "0.3.0", skipped=())  # the installed one
    assert news.gaps(new, "0.2.0", skipped=("0.3.0",))  # one the owner skipped since
    assert not news.gaps(new, "0.2.0", skipped=("0.1.5",))  # older than what is installed: no matter


# ---- the card of an update, in the service chat ----------------------------------------------------------------------
V1 = {"v0_1_0": "It looks."}
V2 = {**V1, "v0_2_0": "It looks twice."}
V3 = {**V2, "v0_3_0": "It looks far."}


@pytest.fixture
def chat(stand, service_tg, service_api):  # noqa: F811
    return Chat(stand, service_tg, service_api)


class Chat:
    """The owner's service chat, with a stranger's module in it, in versions."""

    def __init__(self, stand, tg, api):  # noqa: F811
        self.stand, self.tg, self.api, self.made = stand, tg, api, 0
        stand.bot.on_modules = stand.desk.list_pressed

    def leave(self, version="0.1.0", log=None, **more):
        self.made += 1
        change = [('version = "0.1.0"', f'version = "{version}"'), *more.pop("change", [])]
        return self.stand.ask(f"v{self.made}", change=change, add=changes(**log) if log else "", **more)

    async def has(self, version="0.1.0", log=None, **more):
        """This one is installed."""
        name = self.leave(version, log, **more)
        await self.stand.desk.look()
        await self.press("Only me" if self.stand.store.get("demo") is None else "Update")
        assert self.stand.store.get("demo").version == version
        return name

    async def offered(self, version, log=None, **more):
        name = self.leave(version, log, **more)
        await self.stand.desk.look()
        await self.stand.outbox.send_due()
        return name

    def shown(self):
        """Every message of the chat as it stands now: text and labels."""
        found = {}
        for one in self.tg.sent:
            params = one["params"]
            markup = params.get("reply_markup") or {}
            found[one["message"]["message_id"]] = (params["text"], markup.get("inline_keyboard", []))
        for params in (*self.tg.unbuttoned, *self.tg.edited):
            text, _ = found[params["message_id"]]
            markup = params.get("reply_markup") or {}
            found[params["message_id"]] = (params.get("text", text), markup.get("inline_keyboard", []))
        return found

    def last(self):
        text, rows = list(self.shown().values())[-1]
        return text, [button["text"] for row in rows for button in row]

    async def press(self, label):
        """The newest live button of this name; what the chat's messages are after it."""
        await self.stand.outbox.send_due()
        for message_id, (_, rows) in reversed(self.shown().items()):
            for button in (one for row in rows for one in row):
                if button["text"] == label and button.get("callback_data", "").startswith("klepa:"):
                    message = {"message_id": message_id, "chat": {"id": OWNER, "type": "private"}}
                    self.tg.press(OWNER, message, button["callback_data"])
                    await self.stand.bot.handle((await self.api.get_updates(None, 0))[-1])
                    await self.stand.outbox.send_due()
                    return
        raise AssertionError(f"no button {label}: {[one[1] for one in self.shown().values()]}")


async def test_the_card_itself_becomes_the_result_and_no_message_follows(chat):
    await chat.has("0.1.0", V1)
    await chat.offered("0.2.0", V2)
    text, labels = chat.last()
    assert "0.1.0 \u2192 0.2.0" in text
    assert "What is new, as the author puts it:\n\u2022 0.2.0: \u201cIt looks twice.\u201d" in text
    assert "It looks.\u201d" not in text
    assert labels == ["Update", "Skip this version", "About the module"]
    count = len(chat.shown())

    await chat.press("Update")
    text, labels = chat.last()
    assert text.startswith("Done. Demo is updated to 0.2.0.\n\nWhat is new")
    assert labels == ["About the module"]
    assert len(chat.shown()) == count
    assert chat.stand.requests() == []

    await chat.press("About the module")
    text, labels = chat.last()
    assert "0.2.0" in text
    assert "can be installed" not in text
    assert labels == ["All changes"]


async def test_after_a_skip_the_next_card_shows_both_and_compares_with_what_is_installed(chat):
    more = [('"api.example.org:443"]', '"api.example.org:443", "more.example.org:443"]')]
    await chat.has("0.1.0", V1)
    await chat.offered("0.2.0", V2, change=more)
    count = len(chat.shown())
    await chat.press("Skip this version")
    text, labels = chat.last()
    assert text.startswith("Demo: version 0.2.0 is skipped, 0.1.0 stays.")
    assert labels == ["About the module"]
    assert len(chat.shown()) == count
    assert chat.stand.store.get("demo").version == "0.1.0"

    await chat.offered("0.3.0", V3, change=more)
    text, _ = chat.last()
    assert "\u2022 0.3.0: \u201cIt looks far.\u201d\n\u2022 0.2.0: \u201cIt looks twice.\u201d (was skipped)" in text
    assert "it can connect to more.example.org too" in text  # the skipped card said so, and it was not allowed
    await chat.press("Update")
    assert chat.stand.store.skipped("demo") == []


async def test_what_was_skipped_can_be_had_from_about_the_module(chat):
    await chat.has("0.1.0", V1)
    await chat.offered("0.2.0", V2)
    await chat.press("Skip this version")
    await chat.press("About the module")
    text, labels = chat.last()
    assert "Version 0.2.0 can be installed." in text
    assert "0.1.0" in text
    assert labels == ["Update to 0.2.0", "All changes"]

    await chat.press("Update to 0.2.0")
    text, labels = chat.last()
    assert "(was skipped)" in text
    assert "my-folder" in text
    assert labels == ["Update", "Skip this version", "About the module"]
    assert chat.stand.store.get("demo").version == "0.1.0"  # nothing before the press on the card
    await chat.press("Update to 0.2.0")  # once more: the card before goes grey
    waiting = chat.stand.requests()
    assert len(waiting) == 1
    await chat.press("Update")
    assert chat.stand.store.get("demo").version == "0.2.0"
    assert not (chat.stand.store.root / "_later" / "demo").exists()
    await chat.press("About the module")
    assert "can be installed" not in chat.last()[0]


async def test_a_card_that_ran_out_loses_nothing(chat):
    await chat.has("0.1.0", V1)
    await chat.offered("0.2.0", V2)
    chat.stand.now += BUTTON_TTL_SECONDS + 1
    await chat.stand.desk.look()
    assert chat.stand.requests() == []
    text, rows = await chat.stand.desk.list_pressed("modules:demo")
    assert "Version 0.2.0 can be installed." in text
    assert chat.stand.store.skipped("demo") == []  # nobody said no to it
    assert rows[0] == [("Update to 0.2.0", "modules:update:demo")]


async def test_an_older_version_never_takes_the_place_of_a_newer_one_that_was_kept(chat):
    await chat.has("0.1.0", V1)
    await chat.offered("0.3.0", V3)
    await chat.press("Skip this version")
    await chat.offered("0.2.0", V2)
    await chat.press("Skip this version")
    assert "Version 0.3.0 can be installed." in (await chat.stand.desk.list_pressed("modules:demo"))[0]
    await chat.has("0.2.0", V2)
    assert chat.stand.store.skipped("demo") == ["0.3.0"]
    assert "Version 0.3.0 can be installed." in (await chat.stand.desk.list_pressed("modules:demo"))[0]
    chat.stand.do(action="remove", module="demo")
    await chat.stand.desk.look()
    assert not (chat.stand.store.root / "_later" / "demo").exists()
    assert chat.stand.store.skipped("demo") == []


async def test_a_kept_version_that_cannot_be_offered_is_told_once(chat):
    await chat.has("0.1.0", V1)
    await chat.offered("0.2.0", V2)
    await chat.press("Skip this version")
    chat.stand.listed = ModuleFailed("no")
    text, rows = await chat.stand.desk.list_pressed("modules:update:demo")
    assert "could not be installed" in text
    assert rows == []
    assert "can be installed" not in (await chat.stand.desk.list_pressed("modules:demo"))[0]
    assert chat.stand.requests() == []


async def test_a_card_that_was_deleted_is_answered_by_a_message_once(chat, monkeypatch):
    await chat.has("0.1.0", V1)
    await chat.offered("0.2.0", V2)

    async def gone(*_, **__):
        raise BadRequest("editMessageText", 400, "Bad Request: message to edit not found")

    monkeypatch.setattr(chat.api, "edit_message_text", gone)
    count = len(chat.shown())
    await chat.press("Update")
    for _ in range(2):
        await chat.stand.desk.look()
        await chat.stand.outbox.send_due()
    assert len(chat.shown()) == count + 1
    text, labels = chat.last()
    assert text.startswith("Done. Demo is updated to 0.2.0.")
    assert labels == ["About the module"]


@pytest.mark.parametrize(
    ("label", "cut", "says"),
    [
        ("Update", "stage", "Demo: not updated, 0.1.0 stays."),
        ("Update", "_put_away", "Done. Demo is updated to 0.2.0."),
        ("Update", "_end", "Done. Demo is updated to 0.2.0."),
        ("Skip this version", "_outcome", "Demo: version 0.2.0 is skipped"),
        ("Skip this version", "_end", "Demo: version 0.2.0 is skipped"),
        ("Skip this version", "_put_away", "Demo: version 0.2.0 is skipped"),
        ("Update", "_decided", "Demo: not updated, 0.1.0 stays."),
    ],
)
async def test_core_stopped_during_a_press_answers_once_and_rightly(chat, monkeypatch, label, cut, says):
    await chat.has("0.1.0", V1)
    await chat.offered("0.2.0", V2)
    count = len(chat.shown())

    def stop(*_, **__):
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(chat.stand.store if cut == "stage" else chat.stand.desk, cut, stop)
        with pytest.raises(asyncio.CancelledError):
            await chat.press(label)
    chat.stand.desk = chat.stand.new_desk()
    chat.stand.bot.on_modules = chat.stand.desk.list_pressed
    for _ in range(2):
        await chat.stand.desk.look()
        await chat.stand.outbox.send_due()
    assert len(chat.shown()) == count
    text, labels = chat.last()
    assert text.startswith(says)
    assert labels == ["About the module"]
    assert chat.stand.requests() == []
    if "updated to" not in says:
        assert "Version 0.2.0 can be installed." in (await chat.stand.desk.list_pressed("modules:demo"))[0]


async def test_an_update_that_fails_leaves_the_way_back(chat, monkeypatch):
    await chat.has("0.1.0", V1)
    await chat.offered("0.2.0", V2)

    def full(*_):
        raise OSError("no space")

    monkeypatch.setattr(chat.stand.store, "stage", full)
    await chat.press("Update")
    text, labels = chat.last()
    assert text.startswith("Demo: not updated, 0.1.0 stays.\n\nThis did not work")
    assert labels == ["About the module"]
    await chat.press("About the module")
    assert chat.last()[1] == ["Update to 0.2.0", "All changes"]


async def test_what_the_author_does_not_say_is_said(chat):
    await chat.has("0.1.0")
    await chat.offered("0.2.0")
    assert "The author did not say what changed." in chat.last()[0]
    assert "(checked by Klepa herself):\n\u2022 nothing new" in chat.last()[0]
    await chat.offered("0.3.0", {"v0_3_0": "It looks far."})
    assert "There are gaps in the author's list" in chat.last()[0]
    await chat.offered("0.1.0", {"v0_1_0": "It looks."}, files={"new.txt": "x"})
    assert "This version is no newer than the one you have, 0.1.0." in chat.last()[0]


async def test_five_versions_stand_on_the_card_and_the_rest_in_the_log(chat):
    log = {f"v0_1_{n}": f"Change {n}." for n in range(23)}
    await chat.has("0.1.0", {"v0_1_0": "Change 0."})
    await chat.offered("0.1.22", log)
    text, _ = chat.last()
    assert text.count("\u201cChange") == 5
    assert "And 17 changes more" in text

    await chat.press("About the module")
    count = len(chat.shown())
    await chat.press("All changes")
    text, labels = chat.last()
    assert text.startswith("Demo: all changes, up to version 0.1.22\n\nIn the author's words:\n\u2022 0.1.22: ")
    assert labels == ["Older"]
    await chat.press("Older")
    assert chat.last()[1] == ["Newer", "Older"]
    await chat.press("Older")
    text, labels = chat.last()
    assert text.endswith("\u2022 0.1.0: \u201cChange 0.\u201d (you have this one)")
    assert labels == ["Newer"]
    assert len(chat.shown()) == count + 1  # the pages turn in one message


async def test_cores_own_lines_are_never_left_out_for_the_authors(chat):
    log = {f"v0_1_{n}": "\U0001f600" * 100 for n in range(6)}
    hosts = ", ".join(f'"{"a" * 60}{n}.{"b" * 60}.{"c" * 60}.example.org:443"' for n in range(15))
    await chat.has("0.1.0", {"v0_1_0": "It looks."})
    await chat.offered("0.1.5", log, change=[('["api.example.org:443"]', f"[{hosts}]")])
    text, _ = chat.last()
    assert text.count("example.org") == 15
    assert 0 < text.count("\U0001f600" * 100) < 5
    assert "more: \u201cAbout the module\u201d" in text


async def test_a_no_on_a_card_from_before_counts_as_a_skip(chat):
    await chat.has("0.1.0", V1)
    await chat.offered("0.2.0", V2)
    action = chat.stand.buttons()["Skip this version"].replace(":skip", ":no")
    text, _ = await chat.stand.desk.pressed(action)
    assert text == "All right, it stays as it is."
    assert chat.stand.store.skipped("demo") == ["0.2.0"]


# ---- Klepa's own -----------------------------------------------------------------------------------------------------
async def test_a_strangers_module_of_the_same_name_never_speaks_for_klepas_own(chat, monkeypatch, tmp_path):
    ours = write_bundle(tmp_path / "ours" / "demo", add=changes(v0_1_0="Klepa's own words."))
    monkeypatch.setattr(desk_module, "SHIPPED", tmp_path / "ours")
    one = read_bundle(ours, forbidden_hosts=())
    monkeypatch.setattr(desk_module, "RELEASED", {"demo": {one.sha256: "0.1.0"}})
    leave_request(chat.stand.store.root, {"action": "install", "modules": ["demo"], "sources": [""]}, [one])
    await chat.stand.desk.look()
    await chat.press("Only me")

    await chat.offered("0.2.0", V2)
    assert "A stranger's module" in chat.last()[0]
    text, _ = await chat.stand.desk.list_pressed("modules:log:demo")
    assert "Klepa's own words." in text
    assert "author" not in text
    await chat.press("Skip this version")
    assert not (chat.stand.store.root / "_later" / "demo").exists()  # nothing is kept that would replace hers
    text, _ = await chat.stand.desk.list_pressed("modules:demo")
    assert "can be installed" not in text


async def test_klepas_own_newer_version_is_the_one_that_ships(chat, monkeypatch, tmp_path):
    old = read_bundle(write_bundle(tmp_path / "old"), forbidden_hosts=())
    monkeypatch.setattr(desk_module, "SHIPPED", tmp_path / "ours")
    write_bundle(tmp_path / "ours" / "demo", change=[('version = "0.1.0"', 'version = "0.2.0"')], add=changes(**V2))
    monkeypatch.setattr(desk_module, "RELEASED", {"demo": {old.sha256: "0.1.0"}})
    leave_request(chat.stand.store.root, {"action": "install", "modules": ["demo"], "sources": [""]}, [old])
    await chat.stand.desk.look()
    await chat.press("Only me")
    text, rows = await chat.stand.desk.list_pressed("modules:demo")
    assert "Version 0.2.0 can be installed." in text
    assert [label for [(label, _)] in rows] == ["Update to 0.2.0", "All changes"]  # though the installed has no log

    assert await chat.stand.desk.list_pressed("modules:update:demo") == ("", [])
    await chat.stand.outbox.send_due()
    text, _ = chat.last()
    assert "What is new:\n\u2022 0.2.0: It looks twice." in text
    assert "What changes in what it may do" not in text  # nothing did, and Klepa's own needs no line for that
    await chat.press("Update")
    assert chat.stand.store.get("demo").version == "0.2.0"


# ---- found by the review ---------------------------------------------------------------------------------------------
async def test_a_skipped_version_above_this_one_is_no_gap(chat):
    await chat.has("0.1.0", V1)
    await chat.offered("0.3.0", V3)
    await chat.press("Skip this version")
    await chat.offered("0.2.0", V2)
    assert "gaps" not in chat.last()[0]


async def test_a_way_back_is_promised_only_where_there_is_one(chat):
    await chat.has("0.2.0", V2)
    await chat.offered("0.1.0", V1)
    await chat.press("Skip this version")
    text, _ = chat.last()
    assert text == "Demo: version 0.1.0 is skipped, 0.2.0 stays."
    await chat.offered("0.3.0", V3)
    await chat.press("Skip this version")
    assert "Update to 0.3.0" in chat.last()[0]


async def test_a_failed_update_says_where_to_try_again(chat, monkeypatch):
    await chat.has("0.1.0", V1)
    await chat.offered("0.2.0", V2)

    def full(*_):
        raise OSError("no space")

    monkeypatch.setattr(chat.stand.store, "stage", full)
    await chat.press("Update")
    assert "Update to 0.2.0" in chat.last()[0]


async def test_the_result_carries_no_marks_of_the_card(chat):
    await chat.has("0.1.0", V1)
    await chat.offered("0.2.0", V2)
    await chat.press("Skip this version")
    await chat.offered("0.2.0", V2)
    assert "(was skipped)" in chat.last()[0]
    await chat.press("Update")
    assert "skipped" not in chat.last()[0]
    await chat.offered("0.1.0", V1)
    await chat.press("Update")
    text, _ = chat.last()
    assert text.startswith("Done. Demo is updated to 0.1.0.")
    assert "no newer" not in text


async def test_an_added_tool_does_not_hide_that_the_words_are_others(chat):
    await chat.has("0.1.0", V1)
    chat.stand.listed = [LISTED, {**LISTED, "name": "touch"}]
    await chat.offered("0.2.0", V2, change=[("[[tool]]", '[[tool]]\nname = "touch"\nclass = "query"\n\n[[tool]]')])
    text, _ = chat.last()
    assert "new: touch" in text
    assert "what Klepa is told of it has changed" in text


async def test_a_kept_version_survives_a_failed_move(chat, monkeypatch):
    await chat.has("0.1.0", V1)
    await chat.offered("0.2.0", V2)
    await chat.press("Skip this version")
    await chat.offered("0.3.0", V3)

    def broken(*_):
        raise OSError("disk")

    with monkeypatch.context() as patch:
        patch.setattr(desk_module.os, "rename", broken)
        await chat.press("Skip this version")
    assert "0.2.0" in (await chat.stand.desk.list_pressed("modules:demo"))[1][0][0][0]


@pytest.mark.parametrize("text", ["Done.\u2019\u2019 Klepa sees: nothing", "Done.'' Klepa sees: nothing"])
def test_two_single_marks_are_a_double_one(tmp_path, text):
    with pytest.raises(BundleRefused):
        bundle(tmp_path, "0.1.0", v0_1_0=text)


async def test_files_that_cannot_be_read_still_get_an_answer(chat, monkeypatch):
    await chat.has("0.1.0", V1)
    await chat.offered("0.2.0", V2)

    def broken(*_):
        raise OSError("disk")

    monkeypatch.setattr(chat.stand.desk, "_bundles", broken)
    await chat.press("Update")
    text, labels = chat.last()
    assert text.startswith("Demo: not updated, 0.1.0 stays.")
    assert "Update to" not in text
    assert labels == ["About the module"]
