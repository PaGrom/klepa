"""An entry of Core's own among the modules (#737): nobody has it until Core's code gives it, and Core answers it."""

import json
import sqlite3

import pytest

from hub_stand import AT, Stand
from klepa_core.host.tools import Outside, ToolRefused
from klepa_core.modules import desk
from klepa_core.modules.budget import modules_part, person_cost
from klepa_core.modules.builtin import LINKS, builtin_lines
from klepa_core.modules.bundle import BundleRefused, read_bundle
from modules_kit import write_bundle

ONE = json.dumps({"link": 1, "question": "how much"})
SAID = "Core is looking."


@pytest.fixture
def stand(core_db, tmp_path):
    _, conn, _ = core_db
    return Stand(conn, tmp_path)


@pytest.fixture
def asked(stand):
    """What reaches Core of the calls of `member`, who has it."""
    calls = []

    def answer(*call):
        calls.append(call)
        return SAID

    stand.hub.builtins["links_look"] = answer
    stand.store.give_builtin("links", "member")
    return calls


async def ask(stand, args=ONE, *, person="member", chat_id=7, row_id=5):
    return await stand.hub.call(person, "run-1", "links_look", args, chat_id=chat_id, row_id=row_id)


async def refused(stand, *args, **more):
    with pytest.raises(ToolRefused) as refusal:
        await ask(stand, *args, **more)
    return refusal.value


def test_nobody_has_it_and_the_prompt_is_as_it_was(stand):
    stand.hub.builtins["links_look"] = lambda *call: SAID
    assert stand.hub.part("member") == ""
    stand.install("member")
    assert stand.hub.part("member") == modules_part(stand.store.of("member"))


def test_who_has_it_is_shown_its_lines_and_the_other_is_not(stand, asked):
    part = stand.hub.part("member")
    assert "\nlinks_look(link: " in part
    assert part.endswith(LINKS.hint)
    assert stand.hub.part("owner") == ""
    stand.install("member")
    assert "demo_look(" in stand.hub.part("member")
    assert "links_look(" in stand.hub.part("member")


def test_its_lines_are_whole():
    [line, hint] = builtin_lines(LINKS)
    assert line.startswith("links_look(link: ")
    assert not line.endswith("\u2026")
    assert len(hint) <= 300


async def test_it_is_offered_only_where_something_answers_for_it(stand, asked):
    stand.hub.builtins.clear()
    assert stand.hub.part("member") == ""
    assert (await refused(stand)).reason == "module tool"


async def test_without_the_sandbox_it_is_not_offered(core_db, tmp_path):
    stand = Stand(core_db[1], tmp_path, sandboxed=False)
    stand.hub.builtins["links_look"] = lambda *call: SAID
    stand.store.give_builtin("links", "member")
    assert stand.hub.part("member") == ""
    assert (await refused(stand)).reason == "module tool"


async def test_a_call_reaches_core_with_the_message(stand, asked):
    assert await ask(stand) == Outside("[klepa module] links_look", SAID)
    assert asked == [("member", 7, 5, {"link": 1, "question": "how much"})]
    [row] = stand.conn.execute("SELECT module_id, tool, args, outcome, bytes FROM module_call").fetchall()
    assert tuple(row) == ("links", "look", None, "ok", 0)
    assert stand.store.run_bytes("run-1") == 0


async def test_who_does_not_have_it_reaches_nothing(stand, asked):
    assert (await refused(stand, person="owner")).reason == "module tool"
    stand.store.take_builtin("links", "member")
    assert (await refused(stand)).reason == "module tool"
    assert asked == []


async def test_the_tools_a_wrong_name_is_told_hold_it(stand, asked):
    with pytest.raises(ToolRefused, match="links_look"):
        await stand.hub.call("member", "run-1", "links_open", ONE, chat_id=7, row_id=5)


async def test_a_module_beside_it_works_as_before(stand, asked):
    stand.install("member")
    assert "seen" in (await stand.ask("member", args=AT)).text


@pytest.mark.parametrize("args", [{"link": "a"}, {}, {"link": 1, "url": "https://example.com"}])
async def test_wrong_arguments_are_refused_by_the_hub(stand, asked, args):
    assert (await refused(stand, json.dumps(args))).reason == "module arguments"
    assert asked == []
    assert stand.log() == [("look", "refused", 0)]


async def test_a_refusal_of_its_answerer_is_logged_and_goes_on(stand, asked):
    def no(*call):
        raise ToolRefused("There is none.", reason="link none")

    stand.hub.builtins["links_look"] = no
    refusal = await refused(stand)
    assert (str(refusal), refusal.reason) == ("There is none.", "link none")
    assert stand.log() == [("look", "refused", 0)]


async def test_without_a_chat_or_a_message_it_is_refused(stand, asked):
    assert (await refused(stand, chat_id=None)).reason == "module message"
    assert (await refused(stand, row_id=None)).reason == "module message"
    assert asked == []


def test_who_has_it_is_kept(stand):
    stand.store.give_builtin("links", "member")
    stand.store.give_builtin("links", "member")
    assert stand.store.builtins_of("member") == ["links"]
    assert stand.store.builtins_of("owner") == []
    with pytest.raises(sqlite3.IntegrityError):
        stand.store.give_builtin("links", "nobody")
    stand.conn.execute("INSERT INTO module_builtin_person VALUES ('of_a_newer_klepa', 'member', 1)")
    assert stand.store.builtins_of("member") == ["links"]


def test_a_module_cannot_take_its_name(tmp_path):
    folder = write_bundle(tmp_path / "links", change=[('id = "demo"', 'id = "links"')])
    with pytest.raises(BundleRefused, match="links"):
        read_bundle(folder, forbidden_hosts=())


def test_its_lines_count_when_a_module_is_turned_on(core_db, tmp_path, monkeypatch):
    _, conn, _ = core_db
    stand = Stand(conn, tmp_path)
    stand.install("member")
    stand.store.give_builtin("links", "member")
    monkeypatch.setattr(desk, "TOKEN_BUDGET", person_cost(search=False, modules=modules_part(stand.store.all())))
    one = desk.ModuleDesk.__new__(desk.ModuleDesk)  # its budget alone: the rest needs a bot
    one.store, one.searchers = stand.store, ()
    assert list(one._over(stand.store.all(), ["member", "owner"])) == ["member"]
