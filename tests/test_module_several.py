"""Several mailboxes of one person (#1173): how a call goes to them, how one is linked and unlinked; and what is new in
each (#1174)."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from helpers import MEMBER
from hub_stand import CUT, HEAD, FakeProcess
from klepa_core.host.tools import ToolRefused
from klepa_core.modules import hub as hub_module
from klepa_core.modules.accounts import MOST, Mark
from klepa_core.modules.budget import NAME_CHARS, accounts_line, accounts_room, link_line, module_lines, prompt_lines
from klepa_core.modules.bundle import pinned, read_bundle
from klepa_core.modules.link import WAIT_SECONDS
from klepa_core.modules.mailserver import Found
from klepa_core.modules.process import Answer, ModuleFailed
from klepa_core.modules.released import RELEASED
from klepa_core.modules.several import News, news_line
from klepa_core.modules.store import described
from klepa_core.servicebot import MODULES_ACTION
from modules_kit import IMAP, NO_HOSTS, write_bundle
from test_channel_intake import NOW
from test_channel_intake import intake as intake  # the fixture
from test_module_accounts import API, LISTED, READ, RULES
from test_module_desk import stand as service_stand  # noqa: F401 - the fixture
from test_module_link import REFUSED
from test_module_link_server import Stand as ServerStand

SEVERAL = IMAP.replace("[connect]\n", "[connect]\nseveral = true\n")
WORD = "K9!any-pass"


class Stand(ServerStand):
    def __init__(self, conn, root, channel):
        super().__init__(conn, root, channel)
        self.store.clock = lambda: self.time
        rules = (RULES[0], RULES[1])
        source = write_bundle(root / "source-several", change=[API, rules, NO_HOSTS], add=READ + SEVERAL)
        bundle = read_bundle(source, forbidden_hosts=())
        self.listed = LISTED
        self.store.stage([bundle])
        self.store.install([(bundle, pinned(bundle, LISTED))], ["member", "owner"])
        self.boxes, self.runs, self.sent = {}, 0, 100

    async def answer(self, process, args):
        said = self.boxes[process.env["KLEPA_ADDRESS"].partition("@")[0]]
        if isinstance(said, Exception):
            raise said
        return said(process, args) if callable(said) else said

    async def link_box(self, name, *, word=WORD, settle=True):
        address = f"{name}@example.org"
        self.finder.found = Found(f"imap.{name}.example.org:993", address, "other", known=False)
        self.runs += 1
        await self.ask_to_link(f"link my mail {address}", address=address, run=f"link-{self.runs}")
        self.press()
        self.sent += 1
        self.boxes.setdefault(name, Answer(f"mail of {name}", error=False))
        assert await self.send(word, message_id=self.sent)

    async def look(self, run="run-1", tool="demo_look", **args):
        return await self.hub.call("member", run, tool, json.dumps(args), chat_id=MEMBER)

    def numbers(self):
        return self.store.names("demo", "member")

    def calls(self):
        """The last call of each account."""
        return {one.env["KLEPA_ADDRESS"].partition("@")[0]: one.calls[-1] for one in self.made if one.alive}


@pytest.fixture
def stand(core_db, tmp_path, intake):
    channel, conn, _, _ = intake
    return Stand(conn, tmp_path, channel)


@pytest.fixture
async def two(stand):
    await stand.link_box("ann")
    await stand.link_box("work")
    return stand


def listing(*ids, **more):
    return Answer("\n".join(f"{one} | a mail" for one in ids) or "No mail matches.", error=False, items=ids, **more)


# --- linking ---


async def test_a_further_mailbox_is_added(two):
    assert two.numbers() == {1: "ann@example.org", 2: "work@example.org"}
    assert two.said()[-1] == (
        "This mailbox is linked too. From now on I look into all of yours: ann@example.org, work@example.org."
    )


async def test_what_the_model_is_told_of_them(stand):
    await stand.link_box("ann")
    part = stand.hub.part("member")
    assert "demo_look(place?: text, new?: true|false)" in part
    assert "demo_link(address: text, server?: text): Links one more" in part
    assert "Klepa's own message then asks for the password and hides it." in part  # #1205: else she warns of sending it
    assert "demo_unlink():" in part
    assert "takes this one's place" not in part
    assert "ann@example.org" not in part

    await stand.link_box("work")
    part = stand.hub.part("member")
    assert "demo_look(place?: text, new?: true|false, account?: text)" in part
    assert "demo_read(id: text):" in part
    assert "demo_unlink(account: text)" in part
    assert "demo: 2 linked: ann@example.org, work@example.org." in part
    assert "example.org" not in stand.hub.part("owner")


def told_with(stand, tool, other):
    """As a module of the interface 1.3 has it."""
    row = json.loads(stand.conn.execute("SELECT tools FROM module").fetchone()["tools"])
    row[tool]["told_with"] = other
    stand.conn.execute("UPDATE module SET tools = ?", (json.dumps(row),))


async def test_a_tool_told_of_with_an_answer_is_not_in_every_prompt(stand):
    await stand.link_box("ann")
    told_with(stand, "read", "look")
    assert "demo_read" not in stand.hub.part("member")
    answer = await stand.look()
    line = "demo_read(id: text): Reads one."
    assert answer.text == f"{hub_module.NEXT}{line}\n{HEAD}mail of ann"
    assert line not in (await stand.look(tool="demo_read", id="1.1")).text  # it works, whoever knows of it


async def test_several_accounts_tell_of_it_once(two):
    told_with(two, "read", "look")
    line = "demo_read(id: text): Reads one."
    text = (await two.look()).text
    assert text.startswith(f"{hub_module.NEXT}{line}\n{HEAD}")
    assert text.count(line) == 1  # not for each account


async def test_an_answer_that_is_none_tells_of_no_tool(stand):
    await stand.link_box("ann")
    told_with(stand, "read", "look")
    stand.boxes["ann"] = Answer("no such place", error=True)
    assert (await stand.look()).text == f"{hub_module.FAILED}{HEAD}no such place"


async def test_a_long_address_is_shortened_in_the_prompt_and_can_be_named_so(stand):
    long = "ann-" + "x" * 50
    await stand.link_box(long)
    await stand.link_box("work")
    part = stand.hub.part("member")
    short = f"{long}@example.org"[: NAME_CHARS - 3] + "..."
    assert f"{short}, work@example.org." in part
    for name in (short, f"{long}@example.org"):
        assert (await stand.look(account=name)).text.endswith(f"mail of {long}")


async def test_two_that_look_alike_when_shortened_must_be_named_whole(stand):
    for end in "ab":
        await stand.link_box("ann-" + "x" * 50 + end)
    with pytest.raises(ToolRefused, match=r"xa@example\.org, .*xb@example\.org"):
        await stand.look(account=("ann-" + "x" * 50)[: NAME_CHARS - 3] + "...")


async def test_the_same_mailbox_is_not_linked_twice(two):
    with pytest.raises(ToolRefused, match="linked already"):
        await two.ask_to_link("link Work@Example.org", address="Work@Example.org", run="again")


async def test_the_same_mailbox_by_two_ways_is_kept_once(stand):
    """The address on a button passes by the check at the ask."""
    await stand.link_box("ann")
    stand.finder.found = Found("imap.b.example.org:993", "b@example.org", "other", known=False)
    await stand.ask_to_link("link b@example.org", address="b@example.org", run="b")
    stand.press()
    stand.store.link("demo", "member", {"address": "B@example.org", "app_password": "x" * 9, "server": "s:993",
                                        "login": "b"}, 2)  # fmt: skip
    stand.store.worked("demo", "member", 2)

    assert await stand.send(WORD, message_id=400)

    assert set(stand.numbers()) == {1, 2}
    assert "b@example.org is linked already" in stand.said()[-1]


async def test_five_are_the_most(stand):
    for name in "abcde":
        await stand.link_box(name)
    assert "demo_link(" not in stand.hub.part("member")
    with pytest.raises(ToolRefused, match="5 accounts are the most"):
        await stand.ask_to_link("link f@example.org", address="f@example.org", run="f")


async def test_a_refused_one_leaves_the_others_and_its_number(stand):
    await stand.link_box("ann")
    stand.checked = REFUSED
    await stand.link_box("work")
    assert stand.numbers() == {1: "ann@example.org"}
    assert "did not accept" in stand.said()[-1]

    stand.checked = Answer("fine", error=False)
    assert await stand.send("K8!other-one", message_id=301)
    assert stand.numbers() == {1: "ann@example.org", 2: "work@example.org"}


async def test_the_second_ones_password_sent_twice_is_not_the_models(two):
    assert await two.send(WORD, message_id=302, at=NOW)
    assert 302 not in two.model_had()


async def test_a_password_after_a_further_ask_ran_out_is_not_the_models(stand):
    await stand.link_box("ann")
    stand.finder.found = Found("imap.b.example.org:993", "b@example.org", "other", known=False)
    await stand.ask_to_link("link b@example.org", address="b@example.org", run="b")
    stand.press()
    stand.time += WAIT_SECONDS + 60
    assert "that account is not linked" in stand.hub.part("member")
    assert await stand.send(WORD, message_id=303)
    assert set(stand.numbers()) == {1}


async def test_a_try_cores_stop_cut_off_is_asked_for_again(stand):
    await stand.link_box("ann")
    stopped = asyncio.Event()

    async def check(process):
        stopped.set()
        await asyncio.Event().wait()

    fine, stand.check = stand.check, check
    linking = asyncio.create_task(stand.link_box("work"))
    await stopped.wait()
    for task in list(stand.linking._tasks):
        task.cancel()
    await linking
    stand.check = fine
    stand.linking = stand.new_linking()

    stand.store.tidy_accounts()
    await stand.linking.resume()
    await stand.linking.resume()

    assert set(stand.numbers()) == {1}
    assert sum("Send it again" in text for text in stand.said()) == 1
    assert await stand.send(WORD, message_id=304)
    assert set(stand.numbers()) == {1, 2}


async def test_a_first_password_that_is_refused_uses_up_no_number(stand):
    """An older Core, after a rollback, knows number 1 alone."""
    stand.checked = REFUSED
    await stand.link_box("ann")
    stand.checked = Answer("fine", error=False)
    assert await stand.send("K8!other-one", message_id=305)
    assert stand.numbers() == {1: "ann@example.org"}


async def test_what_was_linked_and_unlinked_is_not_asked_for_again(stand):
    await stand.link_box("ann")
    wait = stand.conn.execute("SELECT plain FROM module_link_wait").fetchone()[0]
    state = json.loads(wait)
    state["_ask"].pop("done")
    stand.conn.execute("UPDATE module_link_wait SET plain = ?", (json.dumps(state),))
    await stand.look(tool="demo_unlink")
    said = stand.said()
    await stand.linking.resume()
    assert stand.said() == said


async def test_one_that_is_still_tried_is_not_asked(two):
    two.store.link("demo", "member", two.store.linked("demo", "member", 2) | {"address": "c@example.org"}, 3)
    assert set(two.numbers()) == {1, 2}


# --- a call ---


async def test_all_are_asked_and_each_by_itself(two):
    answer = await two.look(place="x")

    assert answer.text == (HEAD + "Account ann@example.org:\nmail of ann\n\nAccount work@example.org:\nmail of work")
    assert two.calls() == {"ann": ("look", {"place": "x"}), "work": ("look", {"place": "x"})}
    for process in two.made:
        name = process.env["KLEPA_ADDRESS"].partition("@")[0]
        assert process.bundle.hosts == ((f"imap.{name}.example.org", 993),)
        others = {"ann", "work"} - {name}
        assert not any(other in str(process.env) for other in others)
    folders = {one.data_dir for one in two.made}
    assert len(folders) == 2
    assert two.log()[-1][:2] == ("look", "ok")


async def test_one_that_is_named(two):
    answer = await two.look(place="x", account="WORK@example.org")
    assert answer.text == HEAD + "mail of work"
    assert two.calls()["work"] == ("look", {"place": "x"})
    with pytest.raises(ToolRefused, match=r"one of: ann@example.org, work@example.org"):
        await two.look(place="x", account="other@example.org")


async def test_an_id_leads_to_its_mailbox(two):
    two.boxes |= {"ann": listing("11.5", "11.4"), "work": listing("11.5")}
    answer = await two.look(place="x")
    assert "11.5 | a mail\n11.4 | a mail" in answer.text
    assert "2-11.5 | a mail" in answer.text
    assert answer.stub == "[klepa module] demo_look: 11.5 2-11.5 11.4"

    two.boxes |= {"ann": Answer("ann's", error=False), "work": Answer("work's", error=False)}
    assert (await two.look(tool="demo_read", id="2-11.5")).text == HEAD + "work's"
    assert two.calls()["work"] == ("read", {"id": "11.5"})
    assert (await two.look(tool="demo_read", id="11.5")).text == HEAD + "ann's"


async def test_a_file_is_fetched_from_the_mailbox_its_mail_is_in(two, monkeypatch):
    """And is known by its whole id: the other mailbox may have a mail of that number too."""
    opened = []

    class Reads:
        async def open(self, person, attempt, args, fetch, deadline):
            opened.append(args)
            return await fetch(two.store.root / "file")

    monkeypatch.setattr(hub_module, "HANDS_OVER", ("demo", "read"))
    monkeypatch.setitem(RELEASED, "demo", {two.store.get("demo").sha256})
    two.hub.opener = Reads()
    two.boxes |= {"ann": Answer("ann's", error=True), "work": Answer("work's", error=True)}
    assert "work's" in (await two.look(tool="demo_read", id="2-11.5")).text
    assert "ann's" in (await two.look(tool="demo_read", id="11.5")).text
    assert opened == [{"id": "2-11.5"}, {"id": "11.5"}]

    deadline = asyncio.get_running_loop().time() + 40
    fetched = await two.hub.fetched("member", {"id": "2-11.5"}, two.store.root / "file", deadline)
    assert fetched.text == "work's"
    assert two.calls()["work"] == ("read", {"id": "11.5"})
    assert two.hub.mail_server("member", "2-11.5") == "imap.work.example.org"
    assert two.hub.mail_server("member", "11.5") == "imap.ann.example.org"
    assert two.hub.mail_server("member", "3-11.5") == ""


async def test_only_an_id_at_the_start_of_a_line_gets_the_number(two):
    text = "11.5 | from 11.5 euro\n11.55 | other"
    two.boxes["work"] = Answer(text, error=False, items=("11.5",))
    assert "2-11.5 | from 11.5 euro\n11.55 | other" in (await two.look(place="x")).text


async def test_an_id_of_one_that_is_gone(two):
    await two.look(tool="demo_unlink", account="ann@example.org")
    with pytest.raises(ToolRefused, match="not linked any more: search again"):
        await two.look(tool="demo_read", id="11.5")

    two.boxes["work"] = listing("11.5")  # the only one, and still not number 1
    answer = await two.look(place="x")
    assert answer.text == HEAD + "2-11.5 | a mail"
    assert answer.stub == "[klepa module] demo_look: 2-11.5"
    await two.look(tool="demo_read", id="2-11.5")


async def test_one_that_fails_does_not_stop_the_other(two):
    two.boxes["ann"] = ModuleFailed("timeout")
    answer = await two.look(place="x")
    assert "Account ann@example.org:\nThe module did not answer." in answer.text
    assert "mail of work" in answer.text
    assert not answer.error

    two.boxes["work"] = ModuleFailed("timeout")
    with pytest.raises(ToolRefused, match="did not answer"):
        await two.look(place="x")
    assert [row[1] for row in two.log()[-2:]] == ["ok", "failed"]


async def test_one_that_breaks_does_not_stop_the_other(two):
    two.boxes["ann"] = OSError("no room")
    assert "mail of work" in (await two.look(place="x")).text
    two.boxes["work"] = OSError("no room")
    with pytest.raises(ToolRefused, match="did not answer"):
        await two.look(place="x")
    assert two.log()[-1][1] == "failed"


async def test_what_is_unlinked_is_deleted_before_its_process_is_stopped(two, monkeypatch):
    """Else a call that comes between the two starts a new one with the password."""
    there, drop = [], two.hub.drop

    async def dropped(*key):
        there.append(two.store.linked("demo", "member", 2))
        await drop(*key)

    monkeypatch.setattr(two.hub, "drop", dropped)
    await two.look(tool="demo_unlink", account="work@example.org")
    assert there == [None]


async def test_one_that_is_refused_is_unlinked_alone(two):
    two.boxes["work"] = REFUSED
    answer = await two.look(place="x")
    assert "Account work@example.org:\nThe link no longer works" in answer.text
    assert "mail of ann" in answer.text
    assert two.numbers() == {1: "ann@example.org"}


async def test_they_share_the_length_of_an_answer(two):
    two.boxes |= {"ann": Answer("a" * 20_000, error=False, items=("1.1",)), "work": Answer("short", error=False)}
    answer = await two.look(place="x")
    assert 5_900 < answer.text.count("a") < 6_100
    assert CUT in answer.text
    assert "short" in answer.text
    assert answer.stub == "[klepa module] demo_look"
    rooms = [one.metas[-1]["room"] for one in two.made if one.alive]
    assert all(5_000 < room < 6_000 for room in rooms)


async def test_unlinking_one(two):
    with pytest.raises(ToolRefused, match="account"):
        await two.look(tool="demo_unlink")
    answer = await two.look(tool="demo_unlink", account="work@example.org")
    assert "Still linked: ann@example.org." in answer.text
    assert two.numbers() == {1: "ann@example.org"}
    assert not two.store.data_dir("demo", "member", 2).exists()
    assert "demo_look(place?: text, new?: true|false):" in two.hub.part("member")


# --- what is new ---


def new(count, *ids, newest="11.40"):
    return listing(*ids, new=count, newest=newest)


async def test_the_first_time_it_is_of_a_day(stand):
    await stand.link_box("ann")
    stand.boxes["ann"] = new(2, "11.40", "11.39")
    answer = await stand.look(new=True)
    assert "New in the last 24 hours: 2. They never asked before" in answer.text
    assert set(stand.made[-1].metas[-1]) == {"room"}


async def test_the_second_time_it_is_since_the_first(stand):
    await stand.link_box("ann")
    stand.boxes["ann"] = new(1, "11.40")
    await stand.look(new=True)
    stand.store.told("run-1", stand.time + 5)

    stand.time += 3600
    stand.boxes["ann"] = new(0, newest="11.40")
    answer = await stand.look(new=True, run="run-2")

    meta = stand.made[-1].metas[-1]
    assert meta["after"] == "11.40"
    assert meta["asked_at"].startswith("20")
    assert answer.text.startswith(HEAD + "Nothing new since ")
    assert "No mail matches" not in answer.text


async def test_until_the_answer_reached_them_it_counts_from_before(stand):
    await stand.link_box("ann")
    stand.boxes["ann"] = new(1, "11.40")
    await stand.look(new=True)
    await stand.look(new=True, run="run-2")
    assert "after" not in stand.made[-1].metas[-1]


async def test_a_busy_day_is_told_whole(stand):
    await stand.link_box("ann")
    stand.boxes["ann"] = new(35, "11.40", "11.39")
    text = (await stand.look(new=True)).text
    assert "New in the last 24 hours: 35." in text
    assert "The newest 2 are here, 33 older ones are not shown." in text
    stand.store.told("run-1", stand.time)
    assert stand.store.mark("demo", "member", 1).upto == "11.40"


async def test_more_than_anybody_counts(stand):
    await stand.link_box("ann")
    stand.boxes["ann"] = new(12_000, "11.40")
    assert "New in the last 24 hours: 9999." in (await stand.look(new=True)).text
    stand.store.told("run-1", stand.time)
    assert stand.store.mark("demo", "member", 1).upto == "11.40"


async def test_each_mailbox_has_its_own_mark(two):
    two.boxes |= {"ann": new(1, "11.40"), "work": new(2, "7.9", newest="7.9")}
    text = (await two.look(new=True)).text
    assert "older one" in text
    assert "ask this account alone" in text
    two.store.told("run-1", two.time)
    assert [two.store.mark("demo", "member", number).upto for number in (1, 2)] == ["11.40", "7.9"]


@pytest.mark.parametrize(
    "answer",
    [
        Answer("a" * 20_000, error=False, new=1, newest="11.40"),  # cut
        Answer("no", error=True, new=1, newest="11.40"),
        Answer("a mail", error=False, new=1, newest="11.40; DROP"),
        Answer("a mail", error=False, new=-1, newest="11.40"),
        Answer("a mail", error=False),
    ],
)
async def test_what_moves_no_mark(two, answer):
    two.boxes |= {"ann": answer, "work": answer}
    await two.look(new=True)
    await two.look(new=True, account="work@example.org")
    two.store.told("run-1", two.time)
    assert [two.store.mark("demo", "member", number).upto for number in (1, 2)] == [None, None]


async def test_a_search_moves_no_mark(stand):
    await stand.link_box("ann")
    stand.boxes["ann"] = new(1, "11.40")
    text = (await stand.look(place="x")).text
    assert "New" not in text
    await stand.look(new=False)
    stand.store.told("run-1", stand.time)
    assert stand.store.mark("demo", "member", 1).upto is None


async def test_core_may_count_from_where_it_likes(two):
    """#638: a look has its own way through the mail, and the person's mark stays."""
    two.boxes |= {"ann": new(1, "11.40"), "work": new(1, "7.9", newest="7.9")}
    marks = {1: Mark("11.30", NOW - 60.0), 2: Mark(None, NOW - 60.0)}
    await two.hub.call("member", "look-1", "demo_look", '{"new": true}', marks=marks)
    metas = {one.env["KLEPA_ADDRESS"]: one.metas[-1] for one in two.made if one.alive}
    assert metas["ann@example.org"]["after"] == "11.30"
    assert "after" not in metas["work@example.org"]
    assert "asked_at" in metas["work@example.org"]
    two.store.told("look-1", two.time)
    assert two.store.mark("demo", "member", 1) == Mark(None, None)


async def test_a_count_for_core_alone(two):
    two.boxes |= {"ann": new(3, "11.40"), "work": ModuleFailed("timeout")}
    assert await two.hub.news("member") == {"demo": {1: News(3, "11.40", None, ("11.40",))}}
    assert await two.hub.news("owner") == {}
    two.boxes["work"] = REFUSED
    await two.hub.news("member")
    assert set(two.numbers()) == {1, 2}  # that a link is over is said to the person, in their own turn


async def test_the_count_gives_way_to_the_person(two, monkeypatch):
    go = asyncio.Event()

    async def call(self, tool, args, *, seconds=None, meta=None):
        await go.wait()
        return new(1, "11.40")

    monkeypatch.setattr(FakeProcess, "call", call)
    asked = asyncio.create_task(two.look(place="x", account="ann@example.org"))
    await asyncio.sleep(0.05)
    counting = asyncio.create_task(two.hub.news("member"))
    await asyncio.sleep(0.05)
    go.set()
    assert set((await counting)["demo"]) == {2}
    await asked


def test_what_everybody_is_told_of_the_news():
    zone = ZoneInfo("Europe/Berlin")
    since = Mark("1.1", datetime(2026, 12, 19, 18, 40, tzinfo=UTC).timestamp())
    line = news_line(News(7, "1.9", None), since, 7, zone, among=False)
    assert line == "New since Saturday, 2026-12-19 19:40: 7."
    assert (
        news_line(News(0, "1.9", None), since, 0, zone, among=False) == "Nothing new since Saturday, 2026-12-19 19:40."
    )


@pytest.mark.parametrize("several", [True, False])
async def test_the_owners_list_says_how_many_and_the_update_what_is_new(service_stand, several):  # noqa: F811
    desk = service_stand.desk
    source = write_bundle(service_stand.tmp_path / "s", change=[API, RULES, NO_HOSTS], add=READ + SEVERAL)
    bundle = read_bundle(source, forbidden_hosts=())
    desk.store.stage([bundle])
    desk.store.install([(bundle, pinned(bundle, LISTED))], ["member", "owner"])
    for number in (1, 2) if several else (1,):
        desk.store.link("demo", "member", {"address": f"n{number}@gmail.com", "app_password": "x"}, number)
        desk.store.worked("demo", "member", number)
    text, _ = await desk.list_pressed(MODULES_ACTION)
    assert ("(2 accounts)" in text) is several
    assert "@" not in text


async def test_of_mail_the_owners_list_counts_mailboxes(service_stand, monkeypatch):  # noqa: F811
    desk = service_stand.desk
    monkeypatch.setattr(desk.store, "accounts", lambda module, person: {1: "linked", 2: "linked"})
    assert "(2 mailboxes)" in desk._on_for(["member"], "mail")
    assert "(2 accounts)" in desk._on_for(["member"], "demo")


@pytest.mark.parametrize("module_id", ["mail", "a" * 16])
@pytest.mark.parametrize("letter", ["a", "\u044f", "\U0001f600"])
def test_the_longest_line_of_accounts_is_in_the_budget(module_id, letter):
    module = SimpleNamespace(id=module_id, connect=SimpleNamespace(several=True))
    longest = [f"{n}{letter * 63}@{'b' * 100}" for n in range(MOST)]
    assert len(f"\n{accounts_line(module, longest)}".encode()) <= len(accounts_room([module]))


def described_with_help(tmp_path, words):
    helped = SEVERAL.replace("the mailbox address", words)
    bundle = read_bundle(
        write_bundle(tmp_path / "h", change=[API, RULES, NO_HOSTS], add=READ + helped), forbidden_hosts=()
    )
    return described(bundle, pinned(bundle, LISTED))


def test_the_card_shows_what_who_has_linked_nothing_is_told(tmp_path):
    module = described_with_help(tmp_path, "as they wrote it")
    lines = module_lines(module)
    assert link_line(module) in lines
    assert "as they wrote it" in link_line(module)
    assert link_line(module, further=True) in lines


def test_the_budget_counts_the_longer_of_the_two_states(tmp_path):
    module = described_with_help(tmp_path, "x" * 150)
    counted = "\n".join(prompt_lines(replace(module, tools={})))
    assert counted == "\n".join([link_line(module), module.hint])
