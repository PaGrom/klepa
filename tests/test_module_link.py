"""Linking an account (#635): the person's next message is a secret. Core takes it before anything is written, and no
model, journal or log ever sees it."""

import json

import pytest

from helpers import MEMBER, OWNER, topic_table, wait_until
from hub_stand import Stand as HubStand
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.host.tools import ToolRefused
from klepa_core.modules.bundle import Field
from klepa_core.modules.link import LATE_SECONDS, WAIT_SECONDS, Linking, forget_old
from klepa_core.modules.process import Answer, ModuleFailed
from klepa_core.telegram.client import BadRequest, NotSent
from modules_kit import CONNECT
from test_channel_intake import NOW, facts
from test_channel_intake import intake as intake  # the fixture

PASSWORD = "abcd efgh ijkl mnop"
ADDRESS = '{"address": "someone@example.org"}'
REFUSED = Answer("no", error=True, link_refused=True)


class Stand(HubStand):
    """A hub, the linking and the intake together, on one clock."""

    def __init__(self, conn, root, channel):
        super().__init__(conn, root)
        self.channel, self.time = channel, NOW
        self.deleted, self.undeletable = [], None
        self.outbox = Outbox(conn, None, self.events)
        self.linking = self.new_linking()
        self.install("member", "owner", add=CONNECT)

    def new_linking(self):
        cfg = self.channel.gatekeeper.cfg
        linking = Linking(
            self.store,
            self.hub.try_link,
            self.outbox,
            self.delete,
            self.events,
            cfg.locale,
            {member.telegram_id: member.person_id for member in cfg.members},
            clock=lambda: self.time,
        )
        self.hub.linking = linking
        self.channel.claim = linking.claim
        return linking

    async def delete(self, chat_id, message_id):
        if self.undeletable is not None:
            raise self.undeletable
        self.deleted.append((chat_id, message_id))

    async def link(self, person="member", args=ADDRESS, run="run-1", id="demo"):
        chat = {"member": MEMBER, "owner": OWNER}[person]
        return (await self.hub.call(person, run, f"{id}_link", args, chat_id=chat)).text

    async def send(self, text, *, message_id=10, at=None, sender=MEMBER, **more):
        """True: Core took it. `at` is when the person sent it, now if not said."""
        date = None if at == "none" else int((self.time if at is None else at) * 1000)
        said = facts(text, message_id=message_id, sender=sender, update_id=str(5000 + message_id)) | more
        taken = await self.channel.dispatch({**said, "date": date})
        await self.linking.settle()
        return taken

    def said(self):
        return [json.loads(row[0])["text"] for row in self.conn.execute("SELECT payload FROM outbound ORDER BY id")]

    def linked(self, person="member"):
        return self.store.linked("demo", person)

    def model_had(self):
        return [row[0] for row in self.conn.execute("SELECT message_id FROM host_message ORDER BY message_id")]

    def written(self):
        """All that the databases hold, as one text."""
        found = []
        for conn in (self.conn, self.channel.journal.conn):
            for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
                found += [str(tuple(row)) for row in conn.execute(f'SELECT * FROM "{table}"')]
        return "\n".join(found)


@pytest.fixture
def stand(core_db, tmp_path, intake):
    channel, conn, _, _ = intake
    return Stand(conn, tmp_path, channel)


# --- the ask ---


async def test_link_starts_the_wait(stand):
    text = await stand.link()

    assert "16 letters" in text
    assert "Ask the person to send it here as their next message, alone. You will not see it." in text
    [row] = stand.conn.execute("SELECT * FROM module_link_wait").fetchall()
    assert (row["person_id"], row["chat_id"], row["module_id"]) == ("member", MEMBER, "demo")
    assert (row["asked_at"], row["until"], row["ended_at"]) == (NOW, NOW + 1800, None)
    assert (WAIT_SECONDS, LATE_SECONDS) == (1800, 86_400)


async def test_the_address_is_checked_before_anything_is_asked(stand):
    for args in ('{"address": "not one"}', "{}", '{"address": "a@b", "app_password": "x"}', '{"address": "a@b\\nc"}'):
        with pytest.raises(ToolRefused):
            await stand.link(args=args)
    with pytest.raises(ToolRefused, match="the mailbox address"):
        await stand.link(args='{"address": "not one"}')
    assert stand.linking.waiting() == []


async def test_link_without_a_chat_is_refused(stand):
    with pytest.raises(ToolRefused, match="chat"):
        await stand.hub.call("member", "run-1", "demo_link", ADDRESS)
    assert stand.linking.waiting() == []


async def test_a_new_request_replaces_the_old(stand):
    await stand.link()
    stand.time += 60
    await stand.link(args='{"address": "other@example.org"}')

    assert await stand.send(PASSWORD)
    assert stand.linked()["address"] == "other@example.org"


async def test_a_password_sent_for_the_first_ask_counts_after_a_second(stand):
    await stand.link()
    stand.time += 60
    await stand.link()

    assert await stand.send(PASSWORD, at=NOW + 30)
    assert stand.linked() is not None


async def test_a_password_for_an_ask_replaced_by_another_modules_is_not_the_models(stand):
    stand.install("member", id="other", add=CONNECT)
    await stand.link()
    stand.time += 60
    await stand.link(id="other")

    assert await stand.send(PASSWORD, at=NOW + 30)
    assert (stand.linked(), stand.store.linked("other", "member"), stand.model_had()) == (None, None, [])
    assert await stand.send(PASSWORD, message_id=11)
    assert stand.store.linked("other", "member") is not None


# --- the secret ---


async def test_the_next_text_is_claimed_before_anything_is_written(stand, caplog):
    await stand.link()

    assert await stand.send(PASSWORD)

    assert stand.linked() == {"address": "someone@example.org", "app_password": PASSWORD}
    assert stand.deleted == [(MEMBER, 10)]
    for word in (PASSWORD, "ijkl", PASSWORD.replace(" ", "")):
        assert word not in stand.written() + caplog.text
    assert stand.channel.journal.get(5010) is None
    assert stand.model_had() == []
    assert [process.calls for process in stand.made] == [[("check", {})]]
    assert stand.made[0].env == {"KLEPA_ADDRESS": "someone@example.org", "KLEPA_APP_PASSWORD": PASSWORD}
    taken, linked = stand.said()
    assert "Checking" in taken
    assert "Demo" in linked
    assert "linked" in linked


WITH_WORDS = [
    "\u043f\u0430\u0440\u043e\u043b\u044c: abcd efgh ijkl mnop",
    "\u0432\u043e\u0442 abcd efgh ijkl mnop, \u0442\u0430\u043a?",
    "abcd efgh ijkl mnop\n\u0433\u043e\u0442\u043e\u0432\u043e",
    "password: abcdefghijklmnop",
    "done\nabcd efgh ijkl mnop",
    "\u043f\u0430\u0440\u043e\u043b\u044c - abcd efgh ijkl mnop",
    "\u041f\u0430\u0440\u043e\u043b\u044c=abcdefghijklmnop",
    "[abcd efgh ijkl mnop]",
    "password - abcd efgh ijkl mnop",
    "\u0161ifra abcd efgh ijkl mnop",
    "\u0432\u043e\u0442\x1fabcd efgh ijkl mnop",
]


@pytest.mark.parametrize("text", [*WITH_WORDS, "\u0436 it is my abcd efgh ijkl mnop " + "\u0436" * 200])
async def test_a_password_among_words_is_taken_out_and_not_used(stand, text):
    """Not sent alone, so what it is cannot be told for sure: they are asked again."""
    await stand.link()
    assert await stand.send(text)
    assert (stand.linked(), stand.model_had(), stand.deleted) == (None, [], [(MEMBER, 10)])
    [said] = stand.said()
    assert "alone" in said
    assert "ijkl" not in stand.written()
    assert await stand.send(PASSWORD, message_id=11)
    assert stand.linked() is not None


@pytest.mark.parametrize("text", WITH_WORDS)
async def test_a_late_one_among_words_never_reaches_the_model(stand, text):
    await stand.link()
    stand.time = NOW + WAIT_SECONDS + 60
    assert await stand.send(text)
    assert (stand.linked(), stand.model_had(), stand.deleted) == (None, [], [(MEMBER, 10)])


@pytest.mark.parametrize(
    ("pattern", "text"),
    [
        (r"\w{8}", "\u043f\u043e\u0434\u043e\u0436\u0434\u0438\u0442\u0435 \u043d\u0435\u043c\u043d\u043e\u0433\u043e"),
        (r"\d{6}", "\u043a\u043e\u0434 \uff11\uff12\uff13\uff14\uff15\uff16"),
        (r"[^@ ]{6}", "\U0001f600\U0001f600\U0001f600 \u043e\u043a"),
    ],
)
def test_words_that_are_not_latin_are_no_secret(pattern, text):
    """A secret is ASCII, whatever a pattern's classes take."""
    assert Field("key", "secret", pattern, "a key").among(text, anywhere=True) is False


async def test_ordinary_words_of_four_letters_pass_the_day_after(stand):
    await stand.link()
    stand.time = NOW + WAIT_SECONDS + 60
    assert await stand.send("please send this mail when they come") is False


@pytest.mark.parametrize(
    "sent", ["\ufeffabcd efgh ijkl mnop", "abcd \u200befgh ijkl mnop", "abcd\u2009efgh\u2003ijkl mnop "]
)
async def test_what_cannot_be_seen_in_a_password_is_left_out(stand, sent):
    await stand.link()
    assert await stand.send(sent)
    assert stand.linked() is not None


async def test_the_model_can_say_how_to_leave_it(stand):
    said = await stand.link()
    assert "30 minutes" in said
    assert "cancel" in said


async def test_a_check_that_breaks_is_answered_too(stand):
    async def check(process):
        raise RuntimeError("no such thing")

    stand.check = check
    await stand.link()
    await stand.send(PASSWORD)
    assert stand.linked() is None
    assert "could not check it" in stand.said()[-1]


@pytest.mark.parametrize("sent", ["abcd\u00a0efgh\u00a0ijkl\u00a0mnop", "abcd\u00a0efgh\u00a0ijkl\u00a0mno"])
async def test_hard_spaces_do_not_let_a_password_through(stand, sent):
    await stand.link()
    assert await stand.send(sent)
    assert (stand.linked() is not None) == sent.endswith("mnop")
    assert stand.model_had() == []


async def test_after_linking_the_chat_goes_on_as_before(stand):
    await stand.link()
    await stand.send(PASSWORD)

    assert await stand.send("abc", message_id=11) is False
    assert stand.model_had() == [11]


@pytest.mark.parametrize("restarted", [False, True])
async def test_it_counts_when_the_person_sent_it(stand, restarted):
    await stand.link()
    stand.time += WAIT_SECONDS + 3600
    if restarted:
        stand.new_linking()

    assert await stand.send(PASSWORD, at=NOW + WAIT_SECONDS - 1)
    assert stand.linked() is not None


async def test_what_was_sent_before_the_ask_is_an_ordinary_message(stand):
    await stand.link()
    assert await stand.send(PASSWORD, at=NOW - 2) is False
    assert stand.linked() is None


async def test_one_with_no_date_counts_as_sent_now(stand):
    await stand.link()
    assert await stand.send(PASSWORD, at="none")
    assert stand.linked() is not None


@pytest.mark.parametrize("end", ["time", "linked", "stopped"])
@pytest.mark.parametrize("after", [1, 23 * 3600])
async def test_a_late_password_never_reaches_the_model(stand, end, after):
    await stand.link()
    ended = NOW + WAIT_SECONDS
    if end != "time":
        ended = stand.time = NOW + 60
        assert await stand.send(PASSWORD if end == "linked" else "cancel", message_id=9)
        stand.store.unlink("demo", "member")
    stand.time = ended + after
    before = len(stand.said())

    assert await stand.send("wxyz efgh ijkl mnop", message_id=20)

    assert (stand.linked(), stand.model_had()) == (None, [])
    assert (MEMBER, 20) in stand.deleted
    assert "wxyz" not in stand.written()
    [late] = stand.said()[before:]
    assert "too late" in late
    assert await stand.send("abc def", message_id=21) is False  # anything else is the model's again


async def test_a_day_later_nothing_is_caught(stand):
    await stand.link()
    stand.time = NOW + WAIT_SECONDS + LATE_SECONDS + 1
    assert await stand.send(PASSWORD) is False


async def test_a_reply_to_the_ask_is_claimed(stand):
    await stand.link()
    assert await stand.send(PASSWORD, thread_id="4242")  # a plain reply's thread is no tab of Klepa's
    assert stand.linked() is not None


async def test_the_conversations_own_tab_is_the_chat_and_the_system_tab_is_not(stand):
    topic_table(stand.channel.journal.conn, (OWNER, "chat", 77), (OWNER, "service", 78))
    await stand.link("owner")

    await stand.send(PASSWORD, sender=OWNER, thread_id="78")
    assert stand.linked("owner") is None

    assert await stand.send(PASSWORD, sender=OWNER, message_id=11, thread_id="77")
    assert stand.linked("owner") is not None


async def test_the_same_message_again_is_swallowed(stand):
    await stand.link()
    await stand.channel.dispatch(facts(PASSWORD) | {"date": int(NOW * 1000)})
    await stand.channel.dispatch(facts(PASSWORD) | {"date": int(NOW * 1000)})
    await stand.linking.settle()
    said = stand.said()

    assert await stand.send(PASSWORD)
    stand.new_linking()
    assert await stand.send(PASSWORD)

    assert stand.said() == said
    assert len(stand.made) == 1
    assert stand.channel.journal.get(5001) is None


# --- something else than the secret ---


async def test_a_mistyped_one_is_taken_too_and_the_wait_goes_on(stand):
    await stand.link()

    assert await stand.send("abcd efgh ijkl mno")

    [text] = stand.said()
    assert "16 letters" in text
    assert "cancel" in text
    assert stand.deleted == [(MEMBER, 10)]
    assert "ijkl" not in stand.written()
    assert await stand.send(PASSWORD, message_id=11)
    assert stand.linked() is not None


@pytest.mark.parametrize(
    "text", ["abcd\nefgh", "a" * 101, "/start", "wait, where do I find it?", "\u0433\u0434\u0435", "stop\u0436"]
)
async def test_what_is_no_password_goes_its_usual_way(stand, text):
    await stand.link()

    await stand.send(text)

    assert stand.channel.journal.get(5010) is not None
    assert stand.deleted == []
    assert await stand.send(PASSWORD, message_id=11)
    assert stand.linked() is not None


@pytest.mark.parametrize("word", ["cancel", "Stop.", "\u043e\u0442\u043c\u0435\u043d\u0430"])
async def test_a_cancel_word_ends_the_wait(stand, word):
    await stand.link()

    assert await stand.send(word)
    assert await stand.send(word)  # OpenClaw brings it again

    assert len(stand.said()) == 1
    assert stand.deleted == []
    assert stand.model_had() == []
    assert await stand.send("abcd efgh ijkl mno", message_id=11) is False


async def test_another_persons_message_is_never_claimed(stand):
    await stand.link()
    assert await stand.send(PASSWORD, sender=OWNER) is False
    assert (stand.linked(), stand.linked("owner")) == (None, None)


# --- what goes wrong ---


@pytest.mark.parametrize("checked", [REFUSED, Answer("oops", error=True), ModuleFailed("died")])
async def test_a_password_that_does_not_work_is_not_kept(stand, checked):
    async def check(process):
        if isinstance(checked, Exception):
            raise checked
        return checked

    stand.check = check
    await stand.link()
    stand.time += 1700

    assert await stand.send(PASSWORD)

    assert stand.linked() is None
    assert not stand.made[0].alive
    assert ("did not accept" in stand.said()[-1]) == (checked is REFUSED)
    stand.time += 1700  # it waits again, for the whole time
    stand.check = HubStand.check.__get__(stand)
    assert await stand.send(PASSWORD, message_id=11)
    assert stand.linked() is not None


@pytest.mark.parametrize("error", [BadRequest("deleteMessage", 400, "message can't be deleted"), NotSent("x")])
async def test_a_message_that_cannot_be_deleted(stand, error):
    await stand.link()
    stand.undeletable = error

    assert await stand.send(PASSWORD)

    assert stand.linked() is not None
    assert "delete" in " ".join(stand.said())
    assert "yourself" in " ".join(stand.said())


async def test_a_message_that_is_gone_already_is_not_asked_about(stand):
    await stand.link()
    stand.undeletable = BadRequest("deleteMessage", 400, "Bad Request: message to delete not found")
    await stand.send(PASSWORD)
    assert "yourself" not in " ".join(stand.said())


async def test_a_secret_that_cannot_be_stored_is_not_the_models_either(stand, monkeypatch, caplog):
    await stand.link()

    def full(*_):
        raise OSError(f"no room for {PASSWORD}")

    monkeypatch.setattr(stand.store, "link", full)
    assert await stand.send(PASSWORD)

    assert stand.deleted == [(MEMBER, 10)]
    assert stand.model_had() == []
    assert "ijkl" not in stand.written() + caplog.text
    assert len(stand.said()) == 1
    monkeypatch.undo()
    assert await stand.send(PASSWORD, message_id=11)
    assert stand.linked() is not None


async def test_a_module_turned_off_meanwhile_gets_nothing(stand):
    await stand.link()
    stand.store.turn_off("demo", "member")

    assert await stand.send(PASSWORD)

    assert not (stand.root / "keys" / "demo" / "member.json").exists()
    assert (stand.deleted, stand.made) == ([(MEMBER, 10)], [])
    assert "off" in stand.said()[0]


async def test_a_second_password_during_the_check_is_only_deleted(stand):
    await stand.link()
    go = []

    async def check(process):
        await wait_until(lambda: go)
        return Answer("fine", error=False)

    stand.check = check
    await stand.channel.dispatch(facts(PASSWORD) | {"date": int(NOW * 1000)})
    await stand.channel.dispatch(
        facts("wxyz efgh ijkl mnop", message_id=11, update_id="5011") | {"date": int(NOW * 1000)}
    )
    go.append(1)
    await stand.linking.settle()

    assert stand.linked()["app_password"] == PASSWORD
    assert len(stand.said()) == 2
    assert (MEMBER, 11) in stand.deleted


# --- what is kept ---


async def test_what_the_plugin_is_told_of_the_waits(stand):
    assert stand.linking.waiting() == []
    await stand.link()
    [wait] = stand.linking.waiting()
    assert wait == {
        "chat": MEMBER,
        "since": int(NOW),
        "asked": int(NOW),
        "until": int(NOW + WAIT_SECONDS),
        "late": int(NOW + WAIT_SECONDS + LATE_SECONDS),
        "pattern": "[a-z]{4} ?[a-z]{4} ?[a-z]{4} ?[a-z]{4}",
    }
    stand.time += 60
    await stand.send("cancel")
    [wait] = stand.linking.waiting()
    assert (wait["until"], wait["late"]) == (int(NOW + 60), int(NOW + 60 + LATE_SECONDS))
    stand.time += LATE_SECONDS + 1
    assert stand.linking.waiting() == []


async def test_old_waits_and_ids_go(stand):
    await stand.link()
    await stand.send("cancel")
    forget_old(stand.conn, now=stand.time)
    assert len(stand.linking.waiting()) == 1

    stand.time += LATE_SECONDS + 1
    forget_old(stand.conn, now=stand.time)

    for table in ("module_link_wait", "module_secret_message"):
        assert stand.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


# --- what a person's turn is told ---


async def test_an_unlinked_module_offers_only_to_link(stand):
    part = stand.hub.part("member")
    assert "demo_link(address: text)" in part
    assert "the mailbox address" in part
    assert "demo_look" not in part
    assert "demo_unlink" not in part

    with pytest.raises(ToolRefused, match=r"not linked yet.*demo_link"):
        await stand.ask("member")
    assert stand.made == []


async def test_a_linked_module_offers_its_tools_and_to_unlink(stand):
    await stand.link()
    await stand.send(PASSWORD)

    part = stand.hub.part("member")
    assert "demo_look(place: text" in part
    assert "demo_unlink()" in part
    assert "demo_link(" not in part
    assert "demo_link(" in stand.hub.part("owner")
    assert (await stand.ask("member")).text.endswith("seen")
    with pytest.raises(ToolRefused, match="demo_unlink"):
        await stand.link()


async def test_a_second_account_is_not_linked_before_they_said_yes(stand):
    await stand.link()
    await stand.send(PASSWORD)
    first = stand.linked()

    with pytest.raises(ToolRefused, match=r"takes the place of the one linked now.*ask whether to go on"):
        await stand.link(args='{"address": "other@example.org"}')
    [line] = [one for one in stand.hub.part("member").splitlines() if one.startswith("demo_unlink")]
    assert "tell them that and ask" in line
    assert stand.linked() == first


async def test_a_module_that_needs_an_unlinked_one_waits_for_it(stand):
    stand.install("member", id="other", needs=["demo"])

    part = stand.hub.part("member")

    assert "other_look" not in part
    assert "demo_look" not in part
    [line] = [line for line in part.split("\n") if line.startswith("demo_link(")]
    assert "Demo" in line
    assert "Other" in line
    with pytest.raises(ToolRefused, match="demo_link"):
        await stand.ask("member", tool="other_look")

    await stand.link()
    await stand.send(PASSWORD)
    assert "other_look" in stand.hub.part("member")


async def test_unlink(stand):
    await stand.link()
    await stand.send(PASSWORD)
    await stand.ask("member")
    process = stand.made[-1]

    answer = await stand.hub.call("member", "run-2", "demo_unlink", "{}", chat_id=MEMBER)

    assert "deleted" in answer.text
    assert not process.alive
    assert stand.linked() is None
    assert "demo_link(" in stand.hub.part("member")


async def test_unlinking_reminds_to_delete_the_secret_at_the_service(stand):
    """Core cannot: it goes on opening the account, and OpenClaw's database may hold its bytes a while longer."""
    await stand.link()
    await stand.send(PASSWORD)
    secret = stand.hub.store.get("demo").connect.secret

    answer = await stand.hub.call("member", "run-2", "demo_unlink", "{}", chat_id=MEMBER)

    assert "Tell the person to delete it at the service too" in answer.text
    assert secret.help in answer.text  # what it is, and where they got it
    assert PASSWORD not in answer.text


async def test_outside_text_cannot_unlink(stand):
    await stand.link()
    await stand.send(PASSWORD)
    await stand.ask("member", run="run-2")

    with pytest.raises(ToolRefused, match="message of its own"):
        await stand.hub.call("member", "run-2", "demo_unlink", "{}", chat_id=MEMBER)
    assert stand.linked() is not None


async def test_the_log_of_linking_holds_no_address(stand):
    await stand.link()
    await stand.send(PASSWORD)
    await stand.hub.call("member", "run-2", "demo_unlink", "{}", chat_id=MEMBER)

    assert stand.log() == [("link", "ok", 0), ("unlink", "ok", 0)]
    told = "".join(str(tuple(row)) for row in stand.conn.execute("SELECT * FROM event_log"))
    told += "".join(str(tuple(row)) for row in stand.conn.execute("SELECT * FROM module_call"))
    assert "someone" not in told
