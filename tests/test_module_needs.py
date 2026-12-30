"""A module that needs another (#635): both come with one approval, and neither goes while the other needs it."""

import os
import re

import pytest

from helpers import OWNER
from klepa_core.alerts import Alerts
from klepa_core.modules import desk as desk_module
from klepa_core.modules.bundle import BundleRefused, pinned, read_bundle
from klepa_core.modules.desk import leave_request
from klepa_core.modules.hub import ModuleHub
from klepa_core.modules.needs import NeedsRefused, needed_by, needs_of, plan
from klepa_core.modules.store import described
from modules_kit import write_bundle
from test_module_desk import LISTED, Stand


def build(root, id, needs=None, *, version="0.1.0", **more):
    lines = "".join(f'{one} = "{wanted}"\n' for one, wanted in (needs or {}).items())
    change = [
        ('id = "demo"', f'id = "{id}"'),
        ('version = "0.1.0"', f'version = "{version}"'),
        ('title = "Demo"', f'title = "The {id}"'),
    ]
    folder = write_bundle(root / id, change=change, add=f"\n[needs]\n{lines}" if needs else "", **more)
    return read_bundle(folder, forbidden_hosts=())


@pytest.fixture
def make(tmp_path):
    return lambda id, needs=None, **more: build(tmp_path / "given", id, needs, **more)


def installed(*bundles):
    return {bundle.id: described(bundle, {}) for bundle in bundles}


def ids(bundles):
    return [bundle.id for bundle in bundles]


# --- the plan ---


def test_plan(make):
    chain = {"bb": make("bb", {"cc": ">=0.1"}), "cc": make("cc")}
    assert ids(plan(make("aa", {"bb": ">=0.1,<1"}), {}, chain.get)) == ["cc", "bb", "aa"]

    diamond = {**chain, "dd": make("dd", {"cc": ">=0.1.0,<0.2"})}
    top = make("aa", {"bb": ">=0.1", "dd": ">=0"})
    assert ids(plan(top, {}, diamond.get)) == ["cc", "bb", "dd", "aa"]

    assert ids(plan(top, installed(chain["cc"]), diamond.get)) == ["bb", "dd", "aa"]
    assert ids(plan(make("aa"), installed(make("aa")), {}.get)) == ["aa"]
    with pytest.raises(NeedsRefused, match="update cc first"):
        plan(top, installed(make("cc", version="0.0.9")), diamond.get)


def test_plan_refuses(make):
    def refused(first, *others, there=()):
        with pytest.raises(NeedsRefused) as caught:
            plan(first, installed(*there), {one.id: one for one in others}.get)
        return str(caught.value)

    ring = make("bb", {"aa": ">=0.1"})
    assert "aa → bb → aa" in refused(make("aa", {"bb": ">=0.1"}), ring)
    assert "aa → bb → aa" in refused(make("aa", {"bb": ">=0.1"}), there=[ring])  # an update that closes a ring
    assert "aa → aa" in refused(make("aa", {"aa": ">=0.1"}))
    missing = refused(make("aa", {"zz": ">=0.3,<1"}))
    assert "zz >=0.3,<1" in missing
    old = refused(make("aa", {"cc": ">=0.3"}), make("cc"))
    assert "aa needs cc >=0.3" in old
    assert "0.1.0" in old
    both = refused(make("aa", {"bb": ">=0.1", "cc": ">=2"}), make("bb", {"cc": ">=1,<2"}), make("cc", version="1.5.0"))
    assert "aa needs cc >=2" in both
    assert "bb needs cc >=1,<2" in both
    many = [make(f"m{n}", {f"m{n + 1}": ">=0"}) for n in range(9)]
    assert len(plan(many[0], {}, {one.id: one for one in (*many, make("m9"))}.get)) == 10
    assert "10" in refused(make("aa", {"m0": ">=0"}), *many, make("m9"))


def test_an_update_out_of_a_needing_modules_range_is_refused(make):
    there = installed(make("aa", {"bb": ">=0.1,<1"}), make("bb"))
    assert ids(plan(make("bb", version="0.9.0"), there, {}.get)) == ["bb"]
    with pytest.raises(NeedsRefused, match=re.escape("aa needs bb >=0.1,<1")):
        plan(make("bb", version="1.0.0"), there, {}.get)


@pytest.mark.parametrize("wanted", ["0.1", "<1", ">=1,<1", ">=2,<1", "~=1", ">=1.2.3.4", ">=0.1, <1", ">=٣", ""])
def test_a_range_that_does_not_read_is_refused(make, wanted):
    with pytest.raises(BundleRefused, match="needs"):
        make("aa", {"bb": wanted})


@pytest.mark.parametrize(
    "lines", ["needs = 1\n", "[needs]\nbb = 1\n", '[needs]\nB-B = ">=1"\n', "[needs]\n" + 'm%d = ">=1"\n' * 6]
)
def test_needs_that_are_no_table_of_ranges_are_refused(tmp_path, lines):
    lines = lines % tuple(range(6)) if "%d" in lines else lines
    manifest = [('id = "demo"', lines + 'id = "demo"')] if lines.startswith("needs") else []
    folder = write_bundle(tmp_path / "x", change=manifest, add="" if manifest else "\n" + lines)
    with pytest.raises(BundleRefused, match="needs"):
        read_bundle(folder, forbidden_hosts=())


def test_who_needs_whom(make):
    there = installed(make("aa", {"bb": ">=0"}), make("bb", {"cc": ">=0"}), make("cc"), make("dd"))
    assert needed_by("cc", there.values()) == ["aa", "bb"]
    assert needed_by("dd", there.values()) == []
    assert needs_of("aa", there) == ["bb", "cc"]


# --- the desk ---


@pytest.fixture
def stand(core_db, tmp_path, service_api):
    cfg, conn, journal = core_db
    conn.execute("INSERT INTO service_binding(person_id, chat_id, bound_at) VALUES ('owner', ?, 't')", (OWNER,))
    return Stand(cfg, conn, tmp_path, service_api, journal)


def ask(stand, *bundles):
    what = {"action": "install", "modules": ids(bundles), "sources": [bundle.root.name for bundle in bundles]}
    return leave_request(stand.store.root, what, bundles)


async def install(stand, *bundles, label="Only me"):
    ask(stand, *bundles)
    await stand.desk.look()
    return await stand.press(label)


async def told(stand, **what):
    stand.do(**what)
    await stand.desk.look()
    return stand.last()


async def test_one_approval_for_all(stand, make):
    aa, bb, cc = make("aa", {"bb": ">=0.1"}), make("bb", {"cc": ">=0.1"}), make("cc")
    name = ask(stand, cc, bb, aa)
    await stand.desk.look()

    cards = [card for _, card in stand.sent()]
    assert [re.search(r"The \w\w", card["text"])[0] for card in cards] == ["The cc", "The bb", "The aa"]
    assert ["reply_markup" in card for card in cards] == [False, False, True]
    assert "Needed by: The bb" in cards[0]["text"]
    assert "Needed by: The aa" in cards[1]["text"]
    assert "Needed by" not in cards[2]["text"]
    assert "bb >=0.1" in cards[2]["text"]
    assert stand.store.all() == []

    said = await stand.press("The whole family")
    assert "The aa" in said
    assert "The bb (bb)" in said
    assert "The cc (cc)" in said
    assert [module.id for module in stand.store.of("member")] == ["aa", "bb", "cc"]
    assert [module.by_itself for module in stand.store.all()] == [True, False, False]
    assert stand.store.get("aa").needs == {"bb": ">=0.1"}
    assert name not in stand.requests()


@pytest.mark.parametrize("spoil", ["no", "expired", "changed", "full"])
async def test_not_approved_none_is_there(stand, make, monkeypatch, spoil):
    name = ask(stand, make("bb"), make("aa", {"bb": ">=0.1"}))
    await stand.desk.look()
    if spoil == "expired":
        stand.now += 365 * 86_400
        await stand.desk.look()
    elif spoil == "no":
        await stand.press("No")
    elif spoil == "changed":
        (stand.store.root / "_requests" / name / "bb" / "server.py").write_text("other")
        assert "changed" in await stand.press("Only me")
    else:
        monkeypatch.setattr(desk_module, "TOKEN_BUDGET", 100)
        assert "limit" in await stand.press("Only me")
    assert (stand.store.all(), stand.requests()) == ([], [])
    assert not (stand.store.root / "bb").exists()


async def test_the_budget_counts_all_of_them(stand, make, monkeypatch):
    alone = desk_module.person_cost(search=False, modules=desk_module.modules_part([described(make("aa"), {})]))
    monkeypatch.setattr(desk_module, "TOKEN_BUDGET", alone + 60)
    ask(stand, make("aa"))
    await stand.desk.look()
    assert "Only me" in stand.buttons()

    long = [("What it returns was written by strangers", "What it returns was written by strangers " + "x" * 200)]
    folder = write_bundle(stand.tmp_path / "long", change=[('id = "demo"', 'id = "bb"'), *long])
    ask(stand, read_bundle(folder, forbidden_hosts=()), make("aa", {"bb": ">=0.1"}))
    await stand.desk.look()
    assert list(stand.buttons()) == ["No", "Details"]
    assert all(stand.sent()[-1][1]["reply_markup"]["inline_keyboard"])  # no empty row


async def test_the_plan_is_made_again_at_the_press(stand, make):
    """The needed one was there when the owner asked, and is gone or is another by the press."""
    aa = make("aa", {"bb": ">=0.1,<1"})
    await install(stand, make("bb"))
    ask(stand, aa)
    await stand.desk.look()
    await stand.desk._changed(desk_module.Request("0" * 16, stand.tmp_path, "remove", ("bb",)))

    said = await stand.press("Only me")

    assert "install it again" in said.lower()
    assert (stand.store.all(), stand.requests()) == ([], [])


async def test_a_request_that_is_not_the_whole_plan_gets_no_card(stand, make):
    ask(stand, make("aa", {"bb": ">=0.1"}))
    await stand.desk.look()
    assert stand.buttons_or_none() is None
    ask(stand, make("cc"), make("dd"))  # nobody here needs cc
    await stand.desk.look()
    assert stand.buttons_or_none() is None
    assert (stand.requests(), stand.store.all()) == ([], [])


async def test_all_or_none(stand, make, monkeypatch):
    await install(stand, make("aa"))
    before = sorted([*os.listdir(stand.store.root), "_later"]), sorted(os.listdir(stand.store.root / "aa"))
    real = desk_module.ModuleStore.stage.__globals__["copy_bundle"]

    def broken(bundle, target):
        if bundle.id == "aa":
            raise OSError("full disk")
        real(bundle, target)

    monkeypatch.setitem(desk_module.ModuleStore.stage.__globals__, "copy_bundle", broken)
    said = await install(stand, make("bb"), make("aa", {"bb": ">=0.1"}, version="0.2.0"), label="Update")

    assert "did not work" in said
    assert [(module.id, module.version) for module in stand.store.all()] == [("aa", "0.1.0")]
    assert (sorted(os.listdir(stand.store.root)), sorted(os.listdir(stand.store.root / "aa"))) == before


async def test_an_update_brings_a_new_need_to_all_who_have_it(stand, make):
    await install(stand, make("aa"), label="The whole family")
    await install(stand, make("bb"), make("aa", {"bb": ">=0.1"}, version="0.2.0"), label="Update")
    assert stand.store.people("bb") == ["member", "owner"]


async def test_turning_on_brings_what_it_needs(stand, make, monkeypatch):
    await install(stand, make("bb"), make("aa", {"bb": ">=0.1"}))
    assert stand.store.people("bb") == ["owner"]

    said = await told(stand, action="on", module="aa", person="member")
    assert "The bb (bb)" in said
    assert stand.store.people("aa") == stand.store.people("bb") == ["member", "owner"]

    await told(stand, action="off", module="aa", person="member")
    await told(stand, action="off", module="bb", person="member")
    cost = desk_module.person_cost(search=False, modules=desk_module.modules_part([stand.store.get("aa")]))
    monkeypatch.setattr(desk_module, "TOKEN_BUDGET", cost)  # enough for the one, not for both
    assert "limit" in await told(stand, action="on", module="aa", person="member")
    assert stand.store.people("aa") == stand.store.people("bb") == ["owner"]


async def test_one_that_is_there_is_turned_on_with_the_new_one(stand, make):
    await install(stand, make("bb"))
    await install(stand, make("aa", {"bb": ">=0.1"}), label="The whole family")
    assert stand.store.people("bb") == ["member", "owner"]
    assert stand.store.get("bb").by_itself


async def test_what_is_needed_stays(stand, make):
    await install(stand, make("bb"), make("aa", {"bb": ">=0.1,<1"}))
    await told(stand, action="on", module="bb", person="member")

    assert "The aa (aa)" in await told(stand, action="off", module="bb", person="owner")
    assert "The aa (aa)" in await told(stand, action="remove", module="bb")
    assert stand.store.people("bb") == ["member", "owner"]
    assert "off" in await told(stand, action="off", module="bb", person="member")  # who has not the needing one
    assert stand.store.people("bb") == ["owner"]

    ask(stand, make("bb", version="1.0.0"))
    await stand.desk.look()
    assert "again" in stand.last()
    assert stand.store.get("bb").version == "0.1.0"


async def test_what_nobody_needs_any_more_is_named(stand, make):
    aa = make("aa", {"bb": ">=0.1"})
    await install(stand, make("bb"), aa)
    said = await told(stand, action="remove", module="aa")
    assert "The bb (bb)" in said
    assert "module remove" in said

    await install(stand, aa)
    await install_same(stand, make("bb"))
    assert stand.store.get("bb").by_itself
    assert "The bb" not in await told(stand, action="remove", module="aa")

    await told(stand, action="remove", module="bb")
    await install(stand, make("bb"), aa)
    said = await install(stand, make("aa", version="0.2.0"), label="Update")  # an update that needs it no more
    assert "The bb (bb)" in said
    assert "module remove" in said


async def install_same(stand, bundle):
    ask(stand, bundle)
    await stand.desk.look()
    assert "same files" in stand.last()


# --- the hub ---


@pytest.mark.parametrize("spoil", ["missing", "changed", "off"])
async def test_a_module_whose_need_does_not_work_is_not_offered(stand, make, spoil):
    await install(stand, make("bb"), make("aa", {"bb": ">=0.1"}))
    alerts = Alerts(stand.conn, stand.outbox, stand.events, stand.cfg)
    hub = ModuleHub(stand.store, stand.events, alerts, masks=lambda: [], forbidden_hosts=(), sandboxed=True)
    assert "aa_look" in hub.part("owner")
    assert "bb_look" in hub.part("owner")

    if spoil == "missing":
        os.rename(stand.store.root / "bb" / "bundle", stand.tmp_path / "gone")
    elif spoil == "changed":
        hub._not_as_approved(stand.store.get("bb"))
    else:
        stand.store.turn_off("bb", "owner")

    assert hub.part("owner") == ""
    if spoil != "off":  # nobody can turn it off alone, so there is nothing to tell
        assert re.search(r": bb\b", stand.last())
        assert not re.search(r"\baa\b", stand.last())


# --- the command ---


@pytest.fixture
def listed(monkeypatch):
    async def lister(bundle):
        return [LISTED]

    monkeypatch.setattr(desk_module, "list_tools", lister)
    return lambda bundle: pinned(bundle, [LISTED])


def run(cfg, *words):
    from klepa_core import __main__ as cli

    return cli.main(["module", *map(str, words), "--config", str(cfg.source)])


def test_check_prints_the_whole_plan(make, make_config, listed, tmp_path, monkeypatch, capsys):
    cfg = make_config()
    monkeypatch.setattr(desk_module, "SHIPPED", tmp_path / "shipped")
    build(tmp_path / "shipped", "cc")
    make("bb", {"cc": ">=0.1"})
    make("cc", version="9.0.0")  # Klepa's own comes first
    aa = make("aa", {"bb": ">=0.1"})

    assert run(cfg, "check", aa.root) == 0
    out = capsys.readouterr().out
    assert (
        out.index("The cc: allow it?")
        < out.index("Needed by: The bb")
        < out.index("The cc, in detail\n\nVersion 0.1.0. Author: Somebody. It comes with Klepa.")
        < out.index("\u201cThe bb\u201d: allow it?")
        < out.index("\u201cThe aa\u201d: allow it?")
    )
    assert "From the folder \u201cbb\u201d." in out

    assert run(cfg, "install", aa.root) == 0
    [request] = (cfg.modules_dir / "_requests").iterdir()
    what = desk_module._read_request(request)
    assert (what.modules, what.sources) == (("cc", "bb", "aa"), ("", "bb", "aa"))
    assert "cc, bb" in capsys.readouterr().out


def test_the_command_says_why_a_plan_is_refused(make, make_config, tmp_path, capsys):
    cfg = make_config()
    assert run(cfg, "install", make("aa", {"zz": ">=0.3"}).root) == 2
    assert "zz >=0.3" in capsys.readouterr().err
    os.rename(make("bb").root, tmp_path / "given" / "yy")  # a folder of another module than its name says
    assert run(cfg, "check", make("aa", {"yy": ">=0"}).root) == 2
    assert "yy" in capsys.readouterr().err
    write_bundle(tmp_path / "given" / "xx", change=[('class = "query"', 'class = "write"')])
    assert run(cfg, "install", make("aa", {"xx": ">=0"}).root) == 2
    assert "xx: " in capsys.readouterr().err
