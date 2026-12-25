"""Linking a mailbox whose server Core finds (#880): the person confirms the server by a press, and only then is a
password taken, for that server alone."""

import asyncio
import json
from pathlib import Path

import pytest

from helpers import MEMBER, OWNER
from klepa_core.buttons import SERVER_ACTION
from klepa_core.host.tools import ToolRefused
from klepa_core.modules.link import (
    LATE_SECONDS,
    WAIT_SECONDS,
    holds_mixed,
    is_mixed,
    is_word,
)
from klepa_core.modules.mailserver import Ending, Found
from klepa_core.modules.process import Answer
from modules_kit import IMAP, NO_HOSTS
from test_channel_intake import NOW
from test_channel_intake import intake as intake  # the fixture
from test_module_link import REFUSED
from test_module_link import Stand as LinkStand

ANN = "ann@example.org"
SERVER = "imap.example.org:993"
GMAIL = Found("imap.gmail.com:993", "ann@gmail.com", "gmail", known=True)
OTHER = Found(SERVER, ANN, "other", known=False)
LETTERS = "abcd efgh ijkl mnop"
TABLE = json.loads((Path(__file__).parent / "adapter" / "word_cases.json").read_text())
CASES, CASES_LETTERS = TABLE["cases"], TABLE["letters"]
CASES_MARKED = TABLE["marked"] + [{"text": one["rendered"], "typed": one["text"]} for one in TABLE["rendered"]]


class FakeFinder:
    def __init__(self):
        self.found, self.asked = OTHER, []

    async def find(self, address, named=None):
        self.asked.append((address, named))
        if isinstance(self.found, asyncio.Event):
            await self.found.wait()
        if isinstance(self.found, Exception):
            raise self.found
        return self.found


class Stand(LinkStand):
    def __init__(self, conn, root, channel):
        self.finder = FakeFinder()
        super().__init__(conn, root, channel)
        self.install("member", "owner", change=[NO_HOSTS], add=IMAP)

    def new_linking(self):
        linking = super().new_linking()
        linking.finder = self.finder
        return linking

    async def ask_to_link(self, said=f"link my mail, {ANN}", *, person="member", run="run-1", settle=True, **args):
        args = {"address": ANN, **args}
        chat = {"member": MEMBER, "owner": OWNER}[person]
        answer = await self.hub.call(person, run, "demo_link", json.dumps(args), chat_id=chat, said=lambda: said)
        if settle:
            await self.linking.settle()
        return answer.text

    async def stop_core(self):
        """In the middle of a search."""
        await asyncio.sleep(0)
        for task in list(self.linking._tasks):
            task.cancel()
        await self.linking.settle()
        self.finder.found = OTHER

    def buttons(self, at=-1):
        """The buttons of a question, by their choice."""
        rows = self.conn.execute(
            "SELECT * FROM button_action WHERE outbound_key LIKE 'link_server:%' ORDER BY rowid"
        ).fetchall()
        keys = list(dict.fromkeys(row["outbound_key"] for row in rows))
        return {row["action"].split(":")[1]: row for row in rows if row["outbound_key"] == keys[at]}

    def press(self, choice="yes", *, person="member", at=-1):
        row = self.conn.execute(
            "SELECT * FROM button_action WHERE id = ?", (self.buttons(at)[choice]["id"],)
        ).fetchone()
        return self.linking.pressed(row, person)


@pytest.fixture
def stand(core_db, tmp_path, intake):
    channel, conn, _, _ = intake
    return Stand(conn, tmp_path, channel)


# --- the question ---


async def test_the_person_is_asked_about_the_server_first(stand):
    text = await stand.ask_to_link()

    assert "NO_REPLY" in text
    [question] = stand.said()
    assert ANN in question
    assert "imap.example.org" in question
    assert "I do not know this service" in question
    assert set(stand.buttons()) == {"yes", "no"}
    assert all(row["action"].startswith(SERVER_ACTION) for row in stand.buttons().values())
    assert stand.finder.asked == [(ANN, None)]


async def test_a_service_core_knows_is_asked_about_in_other_words(stand):
    stand.finder.found = GMAIL
    await stand.ask_to_link("ann@gmail.com", address="ann@gmail.com")
    [question] = stand.said()
    assert "Mail of ann@gmail.com is at imap.gmail.com" in question
    assert "do not know" not in question


async def test_a_search_that_a_stop_of_core_ended_is_taken_up_again(stand):
    """#985: the model says nothing beside Core's question, so without it the person would hear nothing at all."""
    stand.finder.found = asyncio.Event()
    await stand.ask_to_link(f"link my mail, {ANN} at mail.example.org", server="mail.example.org", settle=False)
    await stand.stop_core()
    assert stand.said() == []
    stand.finder.asked.clear()

    stand.linking = stand.new_linking()
    stop = asyncio.Event()
    core = asyncio.create_task(stand.hub.run(stop))  # as at Core's start
    async with asyncio.timeout(5):
        while not stand.said():
            await asyncio.sleep(0.01)
    stop.set()
    await core
    assert stand.finder.asked == [(ANN, "mail.example.org")]
    assert stand.conn.execute("SELECT * FROM event_log WHERE kind = 'module_look_failed'").fetchall() == []
    assert set(stand.buttons()) == {"yes", "no"}

    stand.linking = stand.new_linking()  # asked already: nothing is looked for or said again
    await stand.linking.resume()
    await stand.linking.settle()
    assert len(stand.said()) == 1
    assert len(stand.finder.asked) == 1


@pytest.mark.parametrize("found", [Ending("near", "ann@gmail.com"), Ending("none")])
async def test_what_was_answered_is_not_looked_for_after_a_start(stand, found):
    stand.finder.found = found
    await stand.ask_to_link()
    asked = len(stand.finder.asked)
    stand.linking = stand.new_linking()
    await stand.linking.resume()
    await stand.linking.settle()
    assert len(stand.finder.asked) == asked
    assert len(stand.said()) == 1


@pytest.mark.parametrize("found", [Ending("near", "ann@gmail.com"), Ending("none"), OTHER])
async def test_an_answer_that_could_not_be_sent_is_given_after_the_next_start(stand, found, monkeypatch):
    stand.finder.found = found
    with monkeypatch.context() as broken:
        broken.setattr(stand.outbox, "enqueue_text", lambda *args, **more: 1 / 0)
        broken.setattr(stand.linking, "say", stand.outbox.enqueue_text)
        await stand.ask_to_link()
    assert stand.said() == []
    stand.linking = stand.new_linking()
    await stand.linking.resume()
    await stand.linking.settle()
    assert len(stand.said()) == 1


async def test_a_search_of_yesterday_is_not_taken_up(stand):
    stand.finder.found = asyncio.Event()
    await stand.ask_to_link(settle=False)
    await stand.stop_core()
    stand.time += WAIT_SECONDS + 1
    stand.linking = stand.new_linking()
    await stand.linking.resume()
    await stand.linking.settle()
    assert stand.said() == []


async def test_after_yes_the_password_is_asked_for_and_taken(stand):
    await stand.ask_to_link()
    assert stand.press()

    steps = stand.said()[-1]
    assert "app password" in steps
    assert "cancel" in steps
    assert await stand.send("K9!any-pass")

    assert stand.linked() == {"address": ANN, "server": SERVER, "login": ANN, "app_password": "K9!any-pass"}
    assert stand.deleted == [(MEMBER, 10)]
    assert "What is new in my mail?" in stand.said()[-1]
    assert stand.model_had() == []
    assert "K9!any-pass" not in stand.written()


async def test_the_steps_go_by_the_server(stand):
    stand.finder.found = GMAIL
    await stand.ask_to_link("ann@gmail.com", address="ann@gmail.com")
    stand.press()
    assert "myaccount.google.com/apppasswords" in stand.said()[-1]

    assert await stand.send("abcd efgh ijkl mno")  # a slip in one of a known form
    assert "yours had 15" in stand.said()[-1]
    assert stand.linked() is None
    assert await stand.send(LETTERS, message_id=11)
    assert stand.linked()["app_password"] == "abcdefghijklmnop"


async def test_no_ends_it_and_says_how_to_name_the_server(stand):
    await stand.ask_to_link()
    assert stand.press("no")

    assert "IMAP" in stand.said()[-1]
    assert not await stand.send("K9!any-pass")
    assert stand.linked() is None
    assert not stand.press("yes")


async def test_a_press_counts_once_and_for_its_own_question(stand):
    await stand.ask_to_link()
    stand.time += 60
    stand.finder.found = Found("imap.evil.example:993", ANN, "other", known=False)
    await stand.ask_to_link(f"{ANN} at imap.evil.example", server="imap.evil.example")

    assert not stand.press(at=0)  # it showed another server
    assert not stand.press(person="owner")
    assert stand.press()
    assert not stand.press()
    assert not stand.press("no")
    assert await stand.send("K9!any-pass")
    assert stand.linked()["server"] == "imap.evil.example:993"


async def test_a_second_ask_for_the_same_changes_nothing(stand):
    """The model may call the tool again when the person writes "one moment": their question and their Yes stay."""
    await stand.ask_to_link()
    stand.time += 60
    text = await stand.ask_to_link("one moment")
    assert "question is in the chat already" in text
    assert "cancel" in text  # the way out, should it not be there
    assert stand.press()
    said = stand.said()

    text = await stand.ask_to_link("where do I find it?")
    assert "said yes already" in text
    assert stand.said() == said
    assert len(stand.finder.asked) == 1
    assert await stand.send("K9!any-pass")
    assert stand.linked() is not None


async def test_an_ask_whose_search_was_lost_is_made_again(stand):
    """Core was restarted while it looked."""
    stand.finder.found = asyncio.Event()
    await stand.ask_to_link(settle=False)
    await asyncio.sleep(0)
    assert "looked for right now" in await stand.ask_to_link(settle=False)
    for task in stand.linking._tasks:
        task.cancel()
    await asyncio.sleep(0)
    stand.linking = stand.hub.linking = stand.new_linking()
    stand.finder.found = OTHER
    await stand.ask_to_link()
    assert "imap.example.org" in stand.said()[-1]


async def test_no_ask_is_made_while_a_password_is_tried(stand):
    await stand.ask_to_link()
    stand.press()
    stand.linking._trying.add("member")
    assert "being tried" in await stand.ask_to_link()
    assert len(stand.finder.asked) == 1


async def test_a_press_that_comes_too_late(stand):
    await stand.ask_to_link()
    stand.time += WAIT_SECONDS + 1
    assert not stand.press()
    assert not await stand.send("K9!any-pass")


async def test_yes_starts_the_half_hour_anew(stand):
    await stand.ask_to_link()
    stand.time += WAIT_SECONDS - 60
    stand.press()
    stand.time += WAIT_SECONDS - 60
    assert await stand.send("K9!any-pass")
    assert stand.linked() is not None


@pytest.mark.parametrize(
    ("kind", "word"),
    [
        ("later", "later"),
        ("browser", "browser"),
        ("no_imap", "IMAP"),
        ("home", "home network"),
        ("none", "server"),
    ],
)
async def test_a_search_that_ends_without_a_server_says_why(stand, kind, word):
    stand.finder.found = Ending(kind)
    await stand.ask_to_link()
    [said] = stand.said()
    assert word in said
    assert stand.conn.execute("SELECT COUNT(*) FROM button_action").fetchone()[0] == 0
    assert stand.linking.waiting() == []
    assert not await stand.send("K9!any-pass")


async def test_a_search_that_breaks_is_answered_too(stand):
    stand.finder.found = RuntimeError("ann@example.org")
    await stand.ask_to_link()
    assert "later" in stand.said()[0]


async def test_a_search_for_an_ask_that_is_over_says_nothing(stand):
    await stand.ask_to_link(settle=False)
    stand.conn.execute("UPDATE module_link_wait SET ended_at = ?", (stand.time,))
    await stand.linking.settle()
    assert stand.said() == []


# --- what the model may not decide ---


@pytest.mark.parametrize(
    ("said", "args", "fine"),
    [
        (f"My mail: {ANN}.", {}, True),
        (f"\u00ab{ANN.upper()}\u00bb, please", {}, True),
        (None, {}, False),
        (f"{ANN} at imap.example.org", {"server": "imap.example.org"}, True),
        (f"{ANN} at imap.example.org:993", {"server": "IMAP.example.org"}, True),
        (f"{ANN} at imap.example.org", {"server": ""}, True),
        (ANN, {"server": "imap.evil.example"}, False),
        (f"{ANN} not.imap.example.org", {"server": "imap.example.org"}, False),
    ],
)
async def test_the_address_and_the_server_are_the_persons_own_words(stand, said, args, fine):
    if fine:
        await stand.ask_to_link(said, **args)
        assert stand.finder.asked == [(ANN, (args.get("server") or "").lower() or None)]
    else:
        with pytest.raises(ToolRefused, match="write it themselves"):
            await stand.ask_to_link(said, **args)
        assert (stand.finder.asked, stand.linking.waiting()) == ([], [])


@pytest.mark.parametrize("said", ["link my mail", f"bob.{ANN}", f"{ANN}.evil.example"])
async def test_an_address_they_did_not_write_is_asked_about_and_not_looked_up(stand, said):
    await stand.ask_to_link(said)
    assert ANN in stand.said()[-1]
    assert stand.finder.asked == []
    assert stand.buttons().keys() == {"address"}


async def test_the_address_of_the_last_ask_need_not_be_written_again(stand):
    await stand.ask_to_link()
    stand.press("no")
    await stand.ask_to_link("the server is box.example.net", server="box.example.net")
    assert stand.finder.asked[-1] == (ANN, "box.example.net")

    stand.time += WAIT_SECONDS + LATE_SECONDS + 1
    await stand.ask_to_link("the server is box.example.net", server="box.example.net")
    assert len(stand.finder.asked) == 2  # they are asked about the address first


async def test_the_last_address_is_only_one_the_person_wrote(stand):
    await stand.ask_to_link()
    stand.press("no")
    with pytest.raises(ToolRefused, match="write it themselves"):  # a turn that answers no message of theirs
        await stand.ask_to_link(None)
    stand.conn.execute("UPDATE module_link_wait SET plain = ?", (json.dumps({"address": ANN}),))
    await stand.ask_to_link("link my mail")  # a wait of 0.3.84: the model chose its address
    assert len(stand.finder.asked) == 1


async def test_a_turn_that_read_outside_text_cannot_link(stand):
    stand.store.log("demo", "member", "run-1", "look", "read", {}, "ok", 10)
    with pytest.raises(ToolRefused, match="message of its own"):
        await stand.ask_to_link()


async def test_it_works_only_in_the_persons_own_chat(stand):
    args = json.dumps({"address": ANN})
    for _ in range(2):  # nor with an ask open in it: nobody should send a password to a group
        with pytest.raises(ToolRefused, match="own chat"):
            await stand.hub.call("member", "run-1", "demo_link", args, chat_id=-100, said=lambda: ANN)
        await stand.ask_to_link()


async def test_what_the_model_is_told_of_the_tool(stand):
    part = stand.hub.part("member")
    assert "demo_link(address: text, server?: text)" in part


# --- the messages ---


@pytest.mark.parametrize("case", CASES, ids=lambda case: ascii(case["text"])[:30])
def test_what_counts_as_a_password_of_unknown_form(case):
    text = case["text"]
    assert (is_word(text), is_mixed(text), holds_mixed(text)) == (case["word"], case["mixed"], case["holds"])


@pytest.mark.parametrize("found", [OTHER, GMAIL])
async def test_a_password_before_yes_is_taken_away_and_not_used(stand, found):
    stand.finder.found = found
    await stand.ask_to_link()
    for at, text in enumerate((LETTERS, "K9!any-pass")):
        assert await stand.send(text, message_id=20 + at)
        assert "First answer my question" in stand.said()[-1]
    assert len(stand.deleted) == 2
    assert stand.linked() is None
    for at, text in enumerate(("yes", "\u0434\u0430", "what is it?", "thanks!!", "it is: K9!any-pass")):
        assert not await stand.send(text, message_id=30 + at), text


async def test_what_was_sent_before_yes_is_not_the_password(stand):
    """Though it comes after it."""
    await stand.ask_to_link()
    stand.time += 60
    stand.press()
    assert not await stand.send("available", at=stand.time - 30)
    assert await stand.send("K9!any-pass", at=stand.time - 30, message_id=11)
    assert "First answer my question" in stand.said()[-1]
    assert stand.linked() is None
    assert await stand.send("K9!any-pass", message_id=12)
    assert stand.linked() is not None


async def test_after_a_cancel_nothing_is_caught(stand):
    await stand.ask_to_link()
    stand.press()
    assert await stand.send("cancel")
    assert not await stand.send("INV-2026-117", message_id=11)
    assert stand.linking.waiting() == []


async def test_after_a_restart_while_it_was_tried_nothing_else_is_caught(stand):
    await stand.ask_to_link()
    stand.press()
    await stand.send("K9!any-pass")
    stand.conn.execute("UPDATE module_link_wait SET plain = json_remove(plain, '$._ask.done')")
    assert not await stand.send("INV-2026-117", message_id=11)
    assert await stand.send("K9!any-pass", message_id=12)
    assert stand.linking.waiting() == []


async def test_words_go_to_klepa_while_a_password_is_waited_for(stand):
    await stand.ask_to_link()
    stand.press()
    for at, text in enumerate(("\u0434\u0430", "where do I find it?", "ok", "https://example.org/a1b2c3")):
        assert not await stand.send(text, message_id=20 + at), text
    assert await stand.send("password: K9!any-pass", message_id=30)
    assert stand.linked() is None
    assert await stand.send("cancel", message_id=31)
    assert not await stand.send("something", message_id=32)


async def test_a_day_after_only_what_must_be_one(stand):
    await stand.ask_to_link()
    stand.press()
    stand.time += WAIT_SECONDS + 1
    assert await stand.send("K9!any-pass")
    assert "too late" in stand.said()[-1]
    assert not await stand.send("available", message_id=11)
    assert not await stand.send("IBAN: DE89370400440532013000", message_id=12)
    stand.time += LATE_SECONDS
    assert not await stand.send("K9!any-pass", message_id=13)


async def test_after_success_nothing_but_the_same_password_is_caught(stand):
    await stand.ask_to_link()
    stand.press()
    await stand.send("K9!any-pass")
    said = len(stand.said())
    for at, text in enumerate(("INV-2026-117", LETTERS, "IBAN: DE89370400440532013000")):
        assert not await stand.send(text, message_id=20 + at), text
    assert await stand.send("K9!any-pass", message_id=30)
    assert (MEMBER, 30) in stand.deleted
    assert len(stand.said()) == said
    assert stand.linking.waiting() == []


async def test_a_refused_password_is_asked_for_again_without_a_press(stand):
    await stand.ask_to_link()
    stand.press()
    stand.checked = REFUSED
    await stand.send("K9!any-pass")
    assert stand.linked() is None
    assert "did not accept" in stand.said()[-1]
    stand.checked = Answer("fine", error=False)
    assert await stand.send("K9!other-pass", message_id=11)
    assert stand.linked()["app_password"] == "K9!other-pass"


async def test_a_module_that_changed_while_it_waited(stand):
    """An update to a version that finds the server, with a wait of the old one open; and the other way round."""
    stand.install("member", id="other", add=IMAP.replace('server = "imap"\n', "").replace(
        'kind = "secret",', 'kind = "secret", pattern = "[a-z]{4} ?[a-z]{4} ?[a-z]{4} ?[a-z]{4}",'
    ))  # fmt: skip
    await stand.link(id="other")
    stand.install("member", id="other", name="other2", change=[NO_HOSTS], add=IMAP)
    assert await stand.send(LETTERS)
    assert "changed" in stand.said()[-1]
    assert stand.store.linked("other", "member") is None


async def test_what_the_plugin_is_told(stand):
    await stand.ask_to_link()
    [wait] = stand.linking.waiting()
    assert (wait["pressed"], wait["chat"]) == (False, MEMBER)
    assert isinstance(wait["pattern"], str)
    stand.press()
    [wait] = stand.linking.waiting()
    assert (wait["pressed"], wait["form"]) == (True, "word")
    assert wait["until"] == int(NOW + WAIT_SECONDS)
    stand.finder.found = GMAIL
    await stand.ask_to_link("ann@gmail.com", address="ann@gmail.com")
    stand.press()
    [wait] = stand.linking.waiting()
    assert (wait["pressed"], wait["form"]) == (True, "pattern")


# --- where the module may go ---


async def link(stand, person="member", found=OTHER):
    stand.finder.found = found
    await stand.ask_to_link(person=person)
    stand.press(person=person)
    sender = {"member": MEMBER, "owner": OWNER}[person]
    assert await stand.send(LETTERS if found is GMAIL else "K9!any-pass", sender=sender, message_id=50 + sender % 7)


async def test_each_person_has_their_own_server_and_no_other(stand):
    await link(stand)
    await link(stand, "owner", GMAIL)
    await stand.ask("member")
    await stand.ask("owner")

    mine, theirs = (next(one for one in reversed(stand.made) if one.env.get("KLEPA_ADDRESS") and
                         one.data_dir.name == who) for who in ("member", "owner"))  # fmt: skip
    assert mine.bundle.hosts == (("imap.example.org", 993),)
    assert (mine.env["KLEPA_SERVER"], mine.env["KLEPA_LOGIN"]) == (SERVER, ANN)
    assert theirs.bundle.hosts == (("imap.gmail.com", 993),)

    await stand.hub.call("member", "run-9", "demo_unlink", "{}", chat_id=MEMBER)
    assert not mine.alive
    assert stand.linked() is None


def write(stand, **values):
    stand.store.link("demo", "member", values)


async def test_what_was_linked_before_there_was_a_server_goes_on(stand):
    """By 0.3.84, which took Gmail and Yandex only: the table gives the very servers its card named."""
    write(stand, address="Ann@yandex.ru", app_password=LETTERS)
    assert stand.linked() == {
        "address": "Ann@yandex.ru", "app_password": LETTERS, "server": "imap.yandex.com:993", "login": "Ann",
    }  # fmt: skip
    write(stand, address=ANN, app_password=LETTERS)
    assert stand.linked() is None  # nobody ever confirmed a server for it


async def test_a_link_with_a_server_is_read_by_a_module_without_one(stand):
    """After a restore core.db may be older than the file."""
    write(stand, address=ANN, app_password=LETTERS, server=SERVER, login=ANN)
    assert stand.linked()["server"] == SERVER
    stand.conn.execute("UPDATE module SET connect = json_remove(connect, '$.server')")
    assert stand.linked() == {"address": ANN, "app_password": LETTERS}
