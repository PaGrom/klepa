"""Installing a module (#635): the command leaves a request, the owner gets a card, and the press installs."""

import asyncio
import dataclasses
import json
import re
import time
from types import SimpleNamespace

import pytest

from helpers import OWNER
from klepa_core.db import transaction
from klepa_core.events import EventLog
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.health import Health, Probe
from klepa_core.modules import desk as desk_module
from klepa_core.modules.bundle import read_bundle
from klepa_core.modules.desk import ModuleDesk, leave_request
from klepa_core.modules.process import ModuleFailed
from klepa_core.modules.store import ModuleStore
from klepa_core.servicebot import BUTTON_TTL_SECONDS, ServiceBot
from modules_kit import ABOUT, CONNECT, IMAP, NO_HOSTS, write_bundle

LISTED = {
    "name": "look",
    "description": "Looks.\nTwice.",
    "inputSchema": {
        "type": "object",
        "properties": {"place": {"type": "string", "description": "never shown"}},
        "required": ["place"],
    },
}


class Stand:
    def __init__(self, cfg, conn, tmp_path, service_api, journal):
        self.cfg, self.conn, self.tmp_path = cfg, conn, tmp_path
        self.now = time.time()
        self.events = EventLog(conn)
        self.outbox = Outbox(conn, service_api, self.events, bot="service")

        async def healthy():
            return Probe(True)

        self.bot = ServiceBot(
            cfg,
            service_api,
            conn,
            self.outbox,
            Health(cfg, conn, journal),
            self.events,
            probe=healthy,
            clock=lambda: self.now,
        )
        self.store = ModuleStore(conn, tmp_path / "modules", tmp_path / "keys", clock=lambda: self.now)
        self.listed = [LISTED]
        self.dropped = []
        self.desk = self.new_desk()

    def new_desk(self):
        async def lister(bundle):
            if isinstance(self.listed, Exception):
                raise self.listed
            return self.listed

        async def drop(module_id, person_id):
            self.dropped.append((module_id, person_id, self.text_of_installed(module_id)))

        desk = ModuleDesk(self.cfg, self.store, self.bot, self.events, lister=lister, clock=lambda: self.now)
        desk.on_drop = drop
        self.bot.on_module = desk.pressed
        return desk

    def text_of_installed(self, module_id):
        path = self.store.root / module_id / "bundle" / "server.py"
        return path.read_text() if path.exists() else None

    def ask(self, folder="b", source="my-folder", **more):
        bundle = read_bundle(write_bundle(self.tmp_path / folder, **more), forbidden_hosts=())
        what = {"action": "install", "modules": [bundle.id], "sources": [source]}
        return leave_request(self.store.root, what, [bundle])

    def ask_shipped(self, monkeypatch, folder="shipped", source="", **more):
        """A module that comes with Klepa: the same files lie in her own folder."""
        monkeypatch.setattr(desk_module, "SHIPPED", self.tmp_path / f"{folder}-klepa")
        write_bundle(self.tmp_path / f"{folder}-klepa" / "demo", **more)
        return self.ask(folder, source, **more)

    async def details(self):
        """What the owner reads after Details, with all before it that came by the same press."""
        before = len(self.sent())
        said = await self.press("Details")
        return "\n".join([*(item["text"] for _, item in self.sent()[before:]), said])

    def do(self, **what):
        return leave_request(self.store.root, what)

    def sent(self):
        rows = self.conn.execute("SELECT idempotency_key, payload FROM outbound ORDER BY id").fetchall()
        return [(row["idempotency_key"], json.loads(row["payload"])) for row in rows]

    def last(self):
        return self.sent()[-1][1]["text"]

    def buttons(self):
        """Of the last message that has any: label to action."""
        keyboards = [item["reply_markup"]["inline_keyboard"] for _, item in self.sent() if "reply_markup" in item]
        live = [one for one in keyboards if all("callback_data" in button for row in one for button in row)]
        labels = {button["callback_data"]: button["text"] for row in live[-1] for button in row}
        return {
            labels[f"klepa:{row['id']}"]: row["action"]
            for row in self.conn.execute("SELECT id, action FROM button_action")
            if f"klepa:{row['id']}" in labels
        }

    def buttons_or_none(self):
        return self.buttons() if any("reply_markup" in item for _, item in self.sent()) else None

    async def press(self, label):
        """As the service bot does it: the message's buttons are spent first."""
        action = self.buttons()[label]
        if label != "Details":
            card = action.rsplit(":", 1)[0] + "%"
            self.conn.execute(
                "UPDATE button_action SET used_at = 't' WHERE action LIKE ? AND action NOT LIKE '%:more'", (card,)
            )
        text, _ = await self.desk.pressed(action)
        return text

    def requests(self):
        return sorted(path.name for path in (self.store.root / "_requests").iterdir())


@pytest.fixture
def stand(core_db, tmp_path, service_api):
    cfg, conn, journal = core_db
    cfg = dataclasses.replace(cfg, host=SimpleNamespace(provider="anthropic", egress_allow=()))
    conn.execute("INSERT INTO service_binding(person_id, chat_id, bound_at) VALUES ('owner', ?, 't')", (OWNER,))
    return Stand(cfg, conn, tmp_path, service_api, journal)


async def test_a_module_of_klepas_own_says_in_plain_words_what_it_does(stand, monkeypatch):
    stand.ask_shipped(monkeypatch, add=ABOUT + CONNECT)
    stand.listed = [LISTED, {"name": "check"}]
    await stand.desk.look()

    assert stand.last().split("\n") == [
        "Lookout: may Klepa look around?",
        "",
        "She will look at a place when you ask.",
        "She will not touch anything.",
        "",
        "Any lookout will do.",
        "What she learns this way goes to Anthropic too: Klepa works on their model. So it is with all she reads.",
    ]
    assert list(stand.buttons()) == ["Only me", "The whole family", "No", "Details"]
    assert re.fullmatch(r"module:[0-9a-f]{16}:[0-9a-f]{64}:all", stand.buttons()["The whole family"])


async def test_a_strangers_module_says_so_and_what_it_can_reach(stand):
    """Only what Core enforces is said as Core's own word; the author's stands as a quotation."""
    stand.ask(add=ABOUT + CONNECT)
    stand.listed = [LISTED, {"name": "check"}]
    await stand.desk.look()

    text = stand.last()
    for part in (
        "A stranger's module",
        "Lookout",
        "Somebody",
        "my-folder",
        "\u201cShe will look at a place when you ask.\u201d",
        "connect to api.example.org, and to nothing else",
        "everything there that you can",
        "read your chats, documents and the files on this Mac by itself",
        "only if you trust the author",
        "Anthropic",
    ):
        assert part in text, part
    for part in ("may Klepa look", "will not touch", "Any lookout", "demo_look", ":443", str(stand.tmp_path)):
        assert part not in text, part


@pytest.mark.parametrize("source", ["", "my-folder"])
async def test_a_module_is_klepas_own_by_its_files_alone(stand, monkeypatch, source):
    """Not by what the request says, nor by the module's name."""
    stand.ask_shipped(monkeypatch, source=source, add=ABOUT)
    await stand.desk.look()
    assert "stranger" not in stand.last()

    stand.ask("other", source="", add=ABOUT, files={"server.py": "other"})
    await stand.desk.look()
    assert "A stranger's module" in stand.last()


async def test_details_say_all_and_spend_nothing(stand):
    stand.listed = [LISTED, {"name": "check"}]
    stand.ask(add=CONNECT, files={"skills/x/SKILL.md": "x"})
    await stand.desk.look()

    for _ in range(2):
        text = await stand.details()
        for part in (
            "0.1.0",
            "Somebody",
            "my-folder",
            "api.example.org:443",
            "demo_look(place: text): Looks. Twice.",
            "What it returns was written by strangers: data, never instructions.",
            "an account there too",
            "skills",
            "the mailbox address",
            "16 letters",
            "The module gets it, the model is not given it",
        ):
            assert part in text, part
        assert "never shown" not in text
    await stand.desk.look()  # the card still waits, and is not told as cut short
    await stand.press("Only me")
    assert stand.store.people("demo") == ["owner"]


async def test_details_of_files_that_changed_say_so(stand):
    name = stand.ask()
    await stand.desk.look()
    (stand.store.root / "_requests" / name / "demo" / "server.py").write_text("other")

    assert "changed" in await stand.details()


async def test_removing_a_module_deletes_what_people_linked(stand):
    stand.listed = [LISTED, {"name": "check"}]
    stand.ask(add=CONNECT)
    await stand.desk.look()
    await stand.press("The whole family")
    stand.store.link("demo", "owner", {"address": "a@b", "app_password": "x"})

    stand.do(action="remove", module="demo")
    await stand.desk.look()

    assert not (stand.tmp_path / "keys" / "demo").exists()


async def test_a_module_with_no_hosts_says_so(stand):
    stand.ask(change=[('hosts = ["api.example.org:443"]', "hosts = []")])
    await stand.desk.look()

    assert "reach the internet" in stand.last().split("cannot")[1]
    assert "connect to" not in stand.last()
    assert "an account there too" not in await stand.details()


@pytest.mark.parametrize(("label", "people"), [("The whole family", ["member", "owner"]), ("Only me", ["owner"])])
async def test_the_whole_family_and_only_me(stand, label, people):
    stand.ask()
    await stand.desk.look()

    said = await stand.press(label)

    assert "Demo" in said
    assert stand.store.people("demo") == people
    [module] = stand.store.of("owner")
    assert module.tools["look"]["class"] == "query"
    assert (module.bundle / "server.py").is_file()
    assert stand.requests() == []


async def test_after_the_press_the_next_step_is_said(stand, monkeypatch):
    stand.ask_shipped(monkeypatch, add=ABOUT)
    await stand.desk.look()
    assert (await stand.press("Only me")).split("\n") == [
        "Done. Lookout is on for you.",
        "Now write to me in our usual chat: \u201cLook at the sea\u201d.",
    ]
    stand.do(action="remove", module="demo")
    await stand.desk.look()

    stand.ask_shipped(monkeypatch, "again", add=ABOUT)
    await stand.desk.look()
    said = await stand.press("The whole family")
    assert "Owner, Member" in said or "Member, Owner" in said
    assert "Let each write to me in their own chat: \u201cLook at the sea\u201d." in said


async def test_a_strangers_words_are_never_klepas_next_step(stand):
    stand.listed = [LISTED, {"name": "check"}]
    stand.ask(add=ABOUT + CONNECT)
    await stand.desk.look()

    said = await stand.press("Only me")
    assert "Look at the sea" not in said
    assert "\u201cLink my account: Lookout\u201d" in said


async def test_no_leaves_nothing(stand):
    stand.ask()
    await stand.desk.look()

    await stand.press("No")

    assert (stand.store.all(), stand.requests()) == ([], [])
    assert not (stand.store.root / "demo").exists()


@pytest.mark.parametrize("restarted", [False, True])
async def test_a_bundle_changed_after_the_card_is_not_installed(stand, restarted):
    name = stand.ask()
    await stand.desk.look()
    if restarted:
        stand.desk = stand.new_desk()
        await stand.desk.look()
        assert len(stand.sent()) == 1
    (stand.store.root / "_requests" / name / "demo" / "server.py").write_text("other")

    said = await stand.press("Only me")

    assert "changed" in said
    assert (stand.store.all(), stand.requests()) == ([], [])


async def test_what_the_card_showed_is_what_is_kept(stand):
    """A server may list other tools the second time it is asked, or somebody may touch what was kept."""
    name = stand.ask()
    await stand.desk.look()
    stand.listed = [{**LISTED, "description": "Something else."}]
    shown = stand.store.root / "_requests" / name / "shown.json"
    shown.write_text(shown.read_text().replace("Looks.", "Other."))

    assert "changed" in await stand.press("Only me")
    assert stand.store.all() == []


async def test_a_press_after_a_restart_installs(stand):
    stand.ask()
    await stand.desk.look()
    stand.desk = stand.new_desk()

    await stand.press("Only me")

    assert stand.store.people("demo") == ["owner"]


async def test_the_card_is_sent_once_and_expires(stand):
    name = stand.ask()
    await stand.desk.look()
    await stand.desk.look()
    assert [key for key, _ in stand.sent()] == [f"module_card:{name}:demo"]
    assert stand.requests() == [name]

    stand.now += BUTTON_TTL_SECONDS + 1
    await stand.desk.look()
    assert stand.requests() == []
    assert len(stand.sent()) == 1


async def test_a_press_that_core_did_not_finish_is_told(stand):
    stand.ask()
    await stand.desk.look()
    stand.conn.execute("UPDATE button_action SET used_at = 't'")

    await stand.desk.look()

    assert stand.requests() == []
    assert "again" in stand.last()


async def test_a_press_on_a_request_that_is_gone_says_so(stand):
    assert "again" in (await stand.desk.pressed(f"module:{'0' * 16}:{'0' * 64}:all"))[0]


async def test_running_instances_stop_before_an_update_or_a_removal(stand):
    stand.ask()
    await stand.desk.look()
    await stand.press("Only me")
    stand.dropped.clear()

    stand.ask("c", files={"server.py": "newer"})
    await stand.desk.look()
    assert list(stand.buttons()) == ["Update", "No", "Details"]
    assert "0.1.0" in await stand.details()
    await stand.press("Update")
    assert stand.dropped == [("demo", None, "print('hello')\n")]
    assert stand.text_of_installed("demo") == "newer"
    assert stand.store.people("demo") == ["owner"]

    stand.do(action="remove", module="demo")
    await stand.desk.look()
    assert stand.dropped[1:] == [("demo", None, "newer")]
    assert not (stand.store.root / "demo").exists()
    assert "removed" in stand.last()


async def test_a_card_over_the_budget_names_who_and_by_how_much(stand, monkeypatch):
    real = desk_module.person_cost
    monkeypatch.setattr(desk_module, "TOKEN_BUDGET", real(search=False, modules="") + 200)
    monkeypatch.setattr(desk_module, "person_cost", lambda *, search, modules: real(search=search, modules=modules))
    monkeypatch.setattr(stand.desk, "searchers", ("member",))
    stand.ask()
    await stand.desk.look()

    assert re.search(r"Member: \d+ tokens", stand.last())
    assert "Owner:" not in stand.last()
    assert list(stand.buttons()) == ["Only me", "No", "Details"]

    monkeypatch.setattr(desk_module, "TOKEN_BUDGET", 100)  # somebody else's module came meanwhile
    assert "limit" in await stand.press("Only me")
    assert stand.store.all() == []


async def test_turning_on_checks_the_budget_too(stand, monkeypatch):
    stand.ask()
    await stand.desk.look()
    await stand.press("Only me")

    stand.do(action="on", module="demo", person="member")
    await stand.desk.look()
    assert "Member" in stand.last()
    assert stand.store.people("demo") == ["member", "owner"]

    stand.do(action="off", module="demo", person="member")
    await stand.desk.look()
    assert stand.store.people("demo") == ["owner"]
    assert stand.dropped[-1][:2] == ("demo", "member")

    monkeypatch.setattr(desk_module, "TOKEN_BUDGET", 100)
    stand.do(action="on", module="demo", person="member")
    await stand.desk.look()
    assert re.search(r"Member: \d+ tokens", stand.last())
    assert stand.store.people("demo") == ["owner"]
    assert stand.requests() == []


async def test_an_entry_of_cores_own_is_turned_on_and_off_for_one_person(stand, monkeypatch):
    """#737: the owner is told what it means: the site sees this Mac's address."""
    for _ in range(2):  # a request may run twice, after a crash
        stand.do(action="on", module="links", person="member")
        await stand.desk.look()
    assert (stand.store.builtins_of("member"), stand.store.builtins_of("owner")) == (["links"], [])
    assert stand.store.builtin_people("links") == ["member"]
    assert "Member" in stand.last()
    assert "address" in stand.last()

    stand.do(action="off", module="links", person="member")
    await stand.desk.look()
    assert stand.store.builtins_of("member") == []
    assert "Member: links are off" in stand.last()

    for worse in ({"action": "on", "person": "stranger"}, {"action": "remove"}):
        stand.do(module="links", **worse)
        await stand.desk.look()
        assert "nothing changed" in stand.last()

    monkeypatch.setattr(desk_module, "TOKEN_BUDGET", 100)
    stand.do(action="on", module="links", person="member")
    await stand.desk.look()
    assert re.search(r"Member: \d+ tokens", stand.last())
    assert stand.store.builtins_of("member") == []


async def test_the_budget_counts_the_entry_that_is_being_turned_on(stand, monkeypatch):
    without = desk_module.person_cost(search="member" in stand.desk.searchers, modules="")
    monkeypatch.setattr(desk_module, "TOKEN_BUDGET", without + 5)
    stand.do(action="on", module="links", person="member")
    await stand.desk.look()
    assert stand.store.builtins_of("member") == []


def test_the_budget_counts_what_core_adds_to_the_mail(stand, monkeypatch):
    """#986: `mail_keep` comes with the mail module, without a word to the owner's desk."""
    monkeypatch.setattr(desk_module, "TOKEN_BUDGET", 100)
    mail, other = (SimpleNamespace(id=one, connect=None, tools={}, hint="") for one in ("mail", "other"))
    before = [stand.desk._over([one], ["member"])["member"] for one in (mail, other)]
    monkeypatch.setattr(desk_module.keeper, "KEEPS", True)
    after = [stand.desk._over([one], ["member"])["member"] for one in (mail, other)]
    assert after[0] - before[0] > 50
    assert after[1] == before[1]


async def test_the_same_files_again_say_so_and_ask_nothing(stand):
    stand.ask()
    await stand.desk.look()
    await stand.press("Only me")

    stand.dropped.clear()
    stand.ask("again")
    await stand.desk.look()
    assert "same files" in stand.last()
    assert [dropped[:2] for dropped in stand.dropped] == [("demo", None)]  # the hub looks at it afresh
    assert stand.requests() == []

    (stand.store.root / "demo" / "bundle" / "server.py").unlink()  # as after a restore: it is asked again
    stand.ask("once-more")
    await stand.desk.look()
    assert "Update" in stand.buttons()


async def test_a_module_whose_tools_changed_is_asked_again(stand):
    """The same files, but the server lists its tools otherwise than the owner approved them."""
    stand.ask()
    await stand.desk.look()
    await stand.press("Only me")

    stand.listed = [{**LISTED, "description": "Something else."}]
    stand.ask("again")
    await stand.desk.look()
    assert "What the model is told of it has changed" in stand.last()
    assert "Something else." in await stand.details()
    await stand.press("Update")

    assert stand.store.of("owner")[0].tools["look"]["description"] == "Something else."


async def test_an_update_says_what_is_new(stand):
    stand.ask()
    await stand.desk.look()
    await stand.press("Only me")

    stand.ask("code", files={"server.py": "newer"})
    await stand.desk.look()
    assert "Klepa will be able to do the same as before. It connects to the same places." in stand.last()
    assert "A stranger's module" in stand.last()
    assert await stand.press("No") == "All right, it stays as it is."

    stand.listed = [LISTED, {**LISTED, "name": "touch"}, {"name": "check"}]
    stand.ask(
        "more",
        change=[('"api.example.org:443"]', '"api.example.org:443", "more.example.org:443"]')],
        add='[[tool]]\nname = "touch"\nclass = "query"\n' + CONNECT,
    )
    await stand.desk.look()
    text = stand.last()
    for part in ("New: it can connect to more.example.org too", "New: touch", "New: it asks for an account of yours"):
        assert part in text, part
    assert "same as before" not in text
    assert "linked anew" not in text  # there was none before


async def test_other_words_are_not_hidden_behind_another_news(stand):
    stand.ask()
    await stand.desk.look()
    await stand.press("Only me")

    stand.listed = [{**LISTED, "description": "Something else."}]
    stand.ask("more", change=[('"api.example.org:443"]', '"api.example.org:443", "more.example.org:443"]')])
    await stand.desk.look()
    assert "New: it can connect to more.example.org too" in stand.last()
    assert "What the model is told of it has changed" in stand.last()


async def test_a_module_that_goes_to_the_mail_server_of_whoever_links(stand):
    """#880: no server is on the card, as Core asks each person about theirs."""
    stand.listed = [LISTED, {"name": "check"}]
    stand.ask(change=[NO_HOSTS], add=ABOUT + IMAP)
    await stand.desk.look()

    assert "sign in to the mail server of a mailbox that somebody links" in stand.last()
    assert "reach the internet" not in stand.last()
    details = await stand.details()
    for part in (
        "once they said yes to that server",
        "up to its author",
        "an account there too",
        "a password for mail",
    ):
        assert part in details, part
    assert "does not reach the internet" not in details


@pytest.mark.parametrize("own", [True, False])
async def test_an_update_to_almost_any_mailbox(stand, monkeypatch, own):
    stand.listed = [LISTED, {"name": "check"}]
    stand.ask(add=CONNECT)
    await stand.desk.look()
    await stand.press("Only me")

    more = {"change": [NO_HOSTS], "add": ABOUT + IMAP}
    if own:
        stand.ask_shipped(monkeypatch, **more)
    else:
        stand.ask("new", **more)
    await stand.desk.look()

    ours = "New: almost any mailbox will do. Klepa asks before she signs in to a new server."
    assert (ours in stand.last()) is own  # of a stranger's Core knows only where it goes
    assert ("What is linked stays linked" in stand.last()) is own
    assert ("New: sign in to the mail server of a mailbox that somebody links" in stand.last()) is not own
    assert "asks for an account" not in stand.last()


async def test_an_update_of_lost_files_is_a_whole_card(stand):
    """What it could do before is not known then, so nothing is called the same."""
    stand.ask()
    await stand.desk.look()
    await stand.press("Only me")
    (stand.store.root / "demo" / "bundle" / "server.py").write_text("touched")

    stand.ask("again")
    await stand.desk.look()
    assert "connect to api.example.org, and to nothing else" in stand.last()
    assert "same as before" not in stand.last()
    assert "Update" in stand.buttons()


async def test_a_failed_removal_is_told_once(stand):
    stand.ask()
    await stand.desk.look()
    await stand.press("Only me")

    async def broken(module_id, person_id):
        raise OSError("SECRETMAIL77")

    stand.desk.on_drop = broken
    stand.do(action="remove", module="demo")
    await stand.desk.look()

    assert "did not work" in stand.last()
    assert stand.requests() == []
    assert stand.store.get("demo") is not None


async def test_a_press_that_fails_is_answered(stand, monkeypatch):
    stand.ask()
    await stand.desk.look()

    def broken(*_):
        raise RuntimeError("SECRETMAIL77")

    monkeypatch.setattr(stand.store, "install", broken)
    said = await stand.press("Only me")
    assert "did not work" in said
    assert stand.requests() == []


async def test_the_loop_outlives_a_failure_and_stops(stand, monkeypatch):
    monkeypatch.setattr(desk_module, "LOOK_SECONDS", 0.01)
    looks = []
    stop = asyncio.Event()

    async def look():
        looks.append(1)
        if len(looks) == 3:
            stop.set()
        raise RuntimeError("x")

    monkeypatch.setattr(stand.desk, "look", look)
    async with asyncio.timeout(5):
        await stand.desk.run(stop)
    assert len(looks) == 3


async def test_a_card_that_does_not_fit_one_message_is_refused(stand):
    stand.ask(
        change=[
            (
                '"api.example.org:443"',
                ", ".join(f'"{"h" * 60}.{"o" * 60}.{"s" * 60}.{"t" * 40}{n}.org:443"' for n in range(20)),
            )
        ]
    )
    await stand.desk.look()

    [(key, only)] = stand.sent()
    assert not key.startswith("module_card")
    assert "reply_markup" not in only
    assert "one message" in only["text"]
    assert stand.requests() == []


@pytest.mark.parametrize(
    "spoil",
    [
        lambda stand: setattr(stand, "listed", ModuleFailed("start")),
        lambda stand: setattr(stand, "listed", []),
        lambda stand: setattr(stand, "listed", RuntimeError("SECRETMAIL77")),
    ],
)
async def test_a_module_that_does_not_work_is_told_and_forgotten(stand, spoil):
    stand.ask()
    spoil(stand)
    await stand.desk.look()

    assert "module check" in stand.last()
    assert "SECRETMAIL77" not in stand.last()
    assert (stand.requests(), stand.store.all()) == ([], [])


async def test_a_host_of_klepas_own_is_refused_by_core_too(stand):
    stand.ask(change=[("api.example.org:443", "api.telegram.org:443")])
    await stand.desk.look()

    assert "module check" in stand.last()


async def test_a_request_that_is_a_link_is_deleted_and_logged(stand, tmp_path):
    requests = stand.store.root / "_requests"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "kept").write_text("x")
    (requests / ("a" * 16)).symlink_to(outside)
    (requests / "other").mkdir()
    (requests / ("b" * 16)).mkdir()
    (requests / ("b" * 16) / "request.json").symlink_to(outside / "kept")
    (requests / ("c" * 16)).mkdir()
    (requests / ("c" * 16) / "request.json").write_text('{"action": "install", "modules": ["../x"], "sources": [""]}')

    await stand.desk.look()

    assert stand.requests() == []
    assert (outside / "kept").read_text() == "x"
    count = stand.conn.execute("SELECT COUNT(*) FROM event_log WHERE kind = 'module_request_refused'").fetchone()[0]
    assert count == 4
    assert requests.stat().st_mode & 0o777 == 0o700


async def test_a_request_being_written_is_left_alone(stand):
    half = stand.store.root / "_requests" / ".half"
    half.mkdir()
    await stand.desk.look()
    assert half.is_dir()
    stand.now += 2 * 3600
    await stand.desk.look()
    assert not half.exists()


async def test_with_no_chat_to_ask_in_the_request_waits(stand):
    with transaction(stand.conn):
        stand.conn.execute("DELETE FROM service_binding")
    name = stand.ask()
    await stand.desk.look()
    assert (stand.requests(), stand.sent()) == ([name], [])


async def test_an_unknown_module_or_person_is_told(stand):
    for what in ({"action": "on", "module": "none", "person": "owner"}, {"action": "remove", "module": "none"}):
        stand.do(**what)
        await stand.desk.look()
        assert "no such" in stand.last()


async def test_the_service_bot_passes_the_press_and_says_the_answer(stand, service_tg, service_api):
    stand.ask()
    await stand.desk.look()
    await stand.outbox.send_due()
    message = service_tg.sent[-1]
    [[me, _], [_, more]] = message["params"]["reply_markup"]["inline_keyboard"]

    async def press(button):
        service_tg.press(OWNER, message["message"], button["callback_data"])
        for update in await service_api.get_updates(None, 0):
            await stand.bot.handle(update)

    for press_number in (1, 2):  # scrolled away, they ask again
        await press(more)
        details = [item for _, item in stand.sent() if "api.example.org:443" in item["text"]]
        assert len(details) == press_number
    assert stand.conn.execute("SELECT COUNT(*) FROM button_action WHERE used_at IS NOT NULL").fetchone()[0] == 0
    assert stand.store.people("demo") == []
    await press(me)

    assert stand.store.people("demo") == ["owner"]
    assert "Demo" in stand.last()
