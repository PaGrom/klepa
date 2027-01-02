"""Several accounts of one person in one module (#1173), and up to where they were told what is new (#1174)."""

import json

import pytest

from klepa_core import db
from klepa_core.modules import accounts as accounts_module
from klepa_core.modules import bundle as bundle_module
from klepa_core.modules.accounts import MOST, Mark
from klepa_core.modules.bundle import BundleRefused, pinned, read_bundle
from klepa_core.modules.store import ModuleStore
from modules_kit import CONNECT, write_bundle

SEVERAL = CONNECT.replace("[connect]\n", "[connect]\nseveral = true\n")
API = ('klepa = ">=1.0,<2"', 'klepa = ">=1.2,<2"')
RULES = ('name = "look"\nclass = "query"', 'name = "look"\nclass = "read"\nnews = true')
READ = '\n[[tool]]\nname = "read"\nclass = "read"\nitem = "id"\n\n'
LISTED = [
    {
        "name": "look",
        "description": "Looks at a place.",
        "inputSchema": {"type": "object", "properties": {"place": {"type": "string"}, "new": {"type": "boolean"}}},
    },
    {
        "name": "read",
        "description": "Reads one.",
        "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
    },
    {"name": "check", "description": "Core's own.", "inputSchema": {"type": "object"}},
]
WORD = "abcdefghijklmnop"


def bundle_of(root, *, change=(API, RULES), add=READ + SEVERAL):
    return read_bundle(write_bundle(root, change=change, add=add), forbidden_hosts=())


def account(name):
    return {"address": f"{name}@example.org", "app_password": WORD}


# --- the manifest ---


def test_a_module_says_that_it_can_have_several(tmp_path):
    bundle = bundle_of(tmp_path / "a")
    assert bundle.connect.several
    assert [(tool.name, tool.item, tool.news) for tool in bundle.tools] == [("look", "", True), ("read", "id", False)]
    tools = pinned(bundle, LISTED)
    assert tools["read"]["item"] == "id"
    assert tools["look"]["news"] is True
    assert not bundle_of(tmp_path / "b", change=(), add=CONNECT).connect.several


TOLD = READ.replace('item = "id"', 'item = "id"\ntold_with = "look"')
API_3 = (API[0], API[1].replace("1.2", "1.3"))


def test_a_tool_may_be_told_of_with_the_answers_of_another(tmp_path):
    bundle = bundle_of(tmp_path / "a", change=(API_3, RULES), add=TOLD + SEVERAL)
    tools = pinned(bundle, LISTED)
    assert tools["read"]["told_with"] == "look"
    assert "told_with" not in tools["look"]


@pytest.mark.parametrize(("name", "why"), [("read", "another tool"), ("nothing", "another tool"), ("", "told_with")])
def test_told_with_names_another_tool(tmp_path, name, why):
    with pytest.raises(BundleRefused, match=why):
        bundle_of(tmp_path / "a", change=(API_3, RULES), add=TOLD.replace('"look"', f'"{name}"') + SEVERAL)


def test_what_is_told_with_an_answer_is_short(tmp_path, monkeypatch):
    bundle = bundle_of(tmp_path / "a", change=(API_3, RULES), add=TOLD + SEVERAL)
    line = "demo_read(id: text): Reads one."
    monkeypatch.setattr(bundle_module, "MAX_TOLD", len(line))
    pinned(bundle, LISTED)
    monkeypatch.setattr(bundle_module, "MAX_TOLD", len(line) - 1)
    with pytest.raises(BundleRefused, match="told_with"):
        pinned(bundle, LISTED)


def test_what_was_approved_before_stays_the_same(tmp_path):
    bundle = bundle_of(tmp_path / "a", change=(), add=CONNECT)
    assert set(pinned(bundle, LISTED)["look"]) == {"class", "description", "schema"}


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (('item = "id"', 'item = "number"'), "item number"),
        (('item = "id"', "item = 5"), "item"),
        (("news = true", 'news = "yes"'), "news"),
        (('item = "id"', "news = true"), "two tools with news"),
        (("several = true", "several = 1"), "several"),
    ],
)
def test_a_manifest_that_is_wrong(tmp_path, change, why):
    old, new = change
    rules = (RULES[0], RULES[1].replace(old, new))
    with pytest.raises(BundleRefused, match=why):
        pinned(bundle_of(tmp_path / "a", change=(API, rules), add=(READ + SEVERAL).replace(old, new)), LISTED)


def test_what_answers_news_takes_new(tmp_path):
    listed = json.loads(json.dumps(LISTED))
    del listed[0]["inputSchema"]["properties"]["new"]
    with pytest.raises(BundleRefused, match="new"):
        pinned(bundle_of(tmp_path / "a"), listed)


def test_the_name_account_is_cores(tmp_path):
    listed = json.loads(json.dumps(LISTED))
    listed[0]["inputSchema"]["properties"]["account"] = {"type": "string"}
    with pytest.raises(BundleRefused, match="account"):
        pinned(bundle_of(tmp_path / "a"), listed)


# --- what is linked ---


@pytest.fixture
def store(core_db, tmp_path):
    _, conn, _ = core_db
    store = ModuleStore(conn, tmp_path / "modules", tmp_path / "keys", clock=lambda: 1000.0)
    put(store, tmp_path / "several")
    return store


def put(store, root, **more):
    bundle = bundle_of(root, **more)
    store.stage([bundle])
    store.install([(bundle, pinned(bundle, LISTED))], ["member", "owner"])


def add(store, name, person="member"):
    number = store.free_number("demo", person)
    store.link("demo", person, account(name), number)
    store.worked("demo", person, number)
    return number


def names(store, person="member"):
    return {number: values["address"].partition("@")[0] for number, values in store.accounts("demo", person).items()}


def files(tmp_path):
    return sorted(path.name for path in (tmp_path / "keys" / "demo").iterdir())


def test_what_was_linked_before_is_the_first_and_is_not_written(store, tmp_path):
    store.link("demo", "member", account("old"))
    path = tmp_path / "keys" / "demo" / "member.json"
    before = path.stat().st_mtime_ns, path.read_bytes()

    store.tidy_accounts()

    assert names(store) == {1: "old"}
    assert add(store, "new") == 2
    assert names(store) == {1: "old", 2: "new"}
    assert (path.stat().st_mtime_ns, path.read_bytes()) == before
    assert files(tmp_path) == ["member.2.json", "member.json"]
    assert names(store, "owner") == {}


def test_a_number_is_not_used_again(store, tmp_path):
    assert [add(store, name) for name in "abc"] == [1, 2, 3]
    store.unlink("demo", "member", 3)
    store.unlink("demo", "member", 1)
    assert names(store) == {2: "b"}
    assert add(store, "d") == 4
    assert files(tmp_path) == ["member.2.json", "member.4.json"]


def test_a_first_link_without_a_row_leaves_its_number_used(store):
    store.link("demo", "member", account("old"))  # as an older Core did
    store.unlink("demo", "member", 1)
    assert store.free_number("demo", "member") == 2


def test_a_try_that_fails_uses_up_no_number(store):
    add(store, "a")
    number = store.free_number("demo", "member")
    store.link("demo", "member", account("b"), number)
    store.drop_try("demo", "member", number)
    assert store.free_number("demo", "member") == number == 2


def test_core_deletes_a_further_one_nobody_tried(store, tmp_path):
    """Of a try that Core's stop cut off, or of a database set back: a mailbox unlinked meanwhile must not come back."""
    add(store, "a")
    store.link("demo", "member", account("b"), 2)
    add(store, "o", "owner")

    store.tidy_accounts()

    assert files(tmp_path) == ["member.json", "owner.json"]


def test_a_folder_that_is_still_written_to_holds_up_no_unlinking(store, tmp_path, monkeypatch):
    """Its process ends a moment later; what is left of the folder goes at Core's next start."""
    for name in "abc":
        add(store, name)
    left = store.data_dir("demo", "member", 2)
    left.mkdir(parents=True)

    def busy(folder):
        raise OSError("not empty")

    with monkeypatch.context() as patch:
        patch.setattr(accounts_module, "remove_folder", busy)
        store.unlink("demo", "member")
    assert files(tmp_path) == []
    assert store.accounts("demo", "member") == {}
    store.data_dir("demo", "member").mkdir()
    store.tidy_accounts()
    assert not left.exists()
    assert store.data_dir("demo", "member").exists()


def test_turning_off_takes_all_of_theirs(store, tmp_path):
    for name in "ab":
        add(store, name)
        add(store, name, "owner")
    store.turn_off("demo", "member")
    assert files(tmp_path) == ["owner.2.json", "owner.json"]
    store.turn_on("demo", "member")
    assert names(store) == {}
    assert store.free_number("demo", "member") == 3


def test_removing_the_module_forgets_the_numbers(store):
    add(store, "a")
    store.remove("demo")
    assert store.conn.execute("SELECT COUNT(*) FROM module_account").fetchone()[0] == 0


def test_a_module_for_one_account_keeps_the_first_number(store, tmp_path):
    put(store, tmp_path / "one", change=(), add=CONNECT)
    assert add(store, "a") == 1
    store.unlink("demo", "member", 1)
    assert add(store, "b") == 1
    assert names(store) == {1: "b"}


def test_the_table_holds_no_address(store):
    add(store, "someone")
    rows = [str(tuple(row)) for row in store.conn.execute("SELECT * FROM module_account")]
    assert rows
    assert "someone" not in "".join(rows)
    assert MOST == 5


# --- the mark ---


def test_the_mark_moves_when_the_answer_reached_them(store):
    add(store, "a")
    assert store.mark("demo", "member", 1) == Mark(None, None)
    store.pend("demo", "member", 1, "11.40", "run-1")
    assert store.mark("demo", "member", 1) == Mark(None, None)

    store.told("run-2", 2000.0)
    store.told("run-1", 999.0)  # what went out was said before it looked
    assert store.mark("demo", "member", 1) == Mark(None, None)

    store.told("run-1", 1001.0)
    assert store.mark("demo", "member", 1) == Mark("11.40", 1000.0)


def test_a_turn_that_never_answered_leaves_the_mark(store):
    add(store, "a")
    store.pend("demo", "member", 1, "11.40", "run-1")
    store.pend("demo", "member", 1, "11.41", "run-2")
    store.told("run-1", 1001.0)
    assert store.mark("demo", "member", 1) == Mark(None, None)
    store.told("run-2", 1001.0)
    assert store.mark("demo", "member", 1) == Mark("11.41", 1000.0)


def test_the_first_link_of_an_older_core_has_a_mark_too(store):
    store.link("demo", "member", account("old"))
    store.tidy_accounts()
    store.pend("demo", "member", 1, "11.40", "run-1")
    store.told("run-1", 1001.0)
    assert store.mark("demo", "member", 1).upto == "11.40"


def test_schema_66_adds_the_accounts(tmp_path, make_config):
    conn = db.connect(tmp_path / "older.db")
    with pytest.MonkeyPatch.context() as older:
        older.setattr(db, "_v66", lambda conn: None)
        older.setattr(db, "_v67", lambda conn: None)
        older.setattr(db, "_v68", lambda conn: None)
        older.setattr(db, "_v69", lambda conn: None)
        older.setattr(db, "_v70", lambda conn: None)
        older.setattr(db, "_v71", lambda conn: None)
        older.setattr(db, "_v72", lambda conn: None)
        older.setattr(db, "_v73", lambda conn: None)
        older.setattr(db, "_v74", lambda conn: None)
        older.setattr(db, "_v75", lambda conn: None)
        db.migrate(conn)
    db.seed(conn, make_config())
    assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] < 66
    assert db.migrate(conn) == 75
    conn.execute("INSERT INTO module_account(module_id, person_id, number, since) VALUES ('mail', 'owner', 1, 1)")
