"""Linking a mailbox as a person on a phone does it (#890): the keyboard makes the first letter a capital, a picture of
the password comes instead of the password, the address has a slip, and questions come in between."""

import filecmp
import json
import os
import re
import shutil
import time
from pathlib import Path

import pytest

from helpers import MEMBER
from klepa_core.host.intake import SERVED_SECONDS
from klepa_core.host.tools import ToolRefused
from klepa_core.modules.budget import tokens
from klepa_core.modules.link import LATE_SECONDS, OFFERS, WAIT_SECONDS
from klepa_core.modules.linkwords import unmarked
from klepa_core.modules.mailserver import Ending, Finder, Found
from klepa_core.modules.process import Answer, ModuleFailed
from modules_kit import CONNECT
from test_channel_intake import NOW, facts
from test_channel_intake import intake as intake  # the fixture
from test_mail_module import call as call_mail
from test_mail_module import certs as certs  # the fixtures of the made-up IMAP server
from test_mail_module import imap as imap
from test_mail_module import server as server
from test_module_link import REFUSED
from test_module_link_server import ANN, CASES_LETTERS, CASES_MARKED, GMAIL, LETTERS, OTHER, Stand

PLAIN = "abcdefghijklmnop"
ICLOUD = Found("imap.mail.me.com:993", "ann", "icloud", known=True)
ENVELOPE = "[Telegram Member id:222222 Thu 2026-12-24 17:00 UTC] <media:image>"
REPLY = {"message_id": 1, "date": 1, "text": "Ask"}


class Phone(Stand):
    def __init__(self, conn, root, channel):
        super().__init__(conn, root, channel)
        self.inbound = root / "state" / "media" / "inbound"
        self.inbound.mkdir(parents=True)
        channel.inbound, channel.kept = self.inbound, root / "kept"
        channel.botapi = root / "botapi"
        self.served = channel.botapi / "bot" / "photos"
        self.served.mkdir(parents=True)
        self.raw = None

        async def read(update_id):
            return self.raw

        channel.updates = read

    def typed(self, text, *, message_id=10, kept=True):
        """What Telegram sent, while OpenClaw keeps it."""
        self.raw = {"message_id": message_id, "chat": {"id": MEMBER}, "date": 1, "text": text} if kept else None

    def file(self, name="file_1---9a10.jpg", data=b"\xff\xd8 abcd efgh", kind="image", mime="image/jpeg"):
        (self.inbound / name).write_bytes(data)
        return {"path": str(self.inbound / name), "content_type": mime, "kind": kind}

    async def picture(self, *files, text=ENVELOPE, message_id=40, **more):
        files = files or (self.file(),)
        return await self.send(text, message_id=message_id, media=True, files=list(files), **more)

    async def wait_for_password(self, found=GMAIL, address="ann@gmail.com"):
        self.finder.found = found
        await self.ask_to_link(address, address=address)
        assert self.press()

    def state(self):
        return self.hub.part("member")


@pytest.fixture
def phone(core_db, tmp_path, intake):
    channel, conn, _, _ = intake
    return Phone(conn, tmp_path, channel)


# --- the password as a phone types it ---


@pytest.mark.parametrize("case", CASES_LETTERS, ids=lambda case: ascii(case["text"])[:30])
async def test_capitals_spaces_and_hyphens_do_not_matter(phone, case):
    await phone.wait_for_password()
    await phone.send(case["text"])
    linked = phone.linked()
    assert (None if linked is None else linked["app_password"]) == case["plain"]


# OpenClaw writes a message's formatting into its text: bold gives **...**


@pytest.mark.parametrize("case", CASES_MARKED, ids=lambda case: ascii(case["text"])[:30])
def test_the_marks_of_formatting_are_no_part_of_it(case):
    assert unmarked(case["text"]) == case["typed"]


@pytest.mark.parametrize(
    "rendered", ["**Abcd efgh ijkl mnop**", "`Abcd efgh ijkl mnop`", "```\nAbcd efgh ijkl mnop\n```"]
)
@pytest.mark.parametrize("kept", [True, False])
async def test_a_password_pasted_with_its_formatting(phone, rendered, kept):
    await phone.wait_for_password()
    phone.typed("Abcd efgh ijkl mnop", kept=kept)
    assert await phone.send(rendered)
    assert phone.linked()["app_password"] == PLAIN
    assert phone.deleted == [(MEMBER, 10)]
    assert phone.model_had() == []


async def test_signs_the_person_typed_stay_in_a_password(phone):
    await phone.wait_for_password(OTHER, ANN)
    phone.typed("**K9q7Zt4w**")
    assert await phone.send("**K9q7Zt4w**")
    assert phone.linked()["app_password"] == "**K9q7Zt4w**"


async def test_formatting_changes_no_other_message_either(phone):
    """An early one, one of a wrong length, a question and the word that ends it."""
    phone.finder.found = GMAIL
    await phone.ask_to_link("ann@gmail.com", address="ann@gmail.com")
    phone.typed("Abcd efgh ijkl mnop", message_id=11)
    assert await phone.send("**Abcd efgh ijkl mnop**", message_id=11)
    assert "First answer my question" in phone.said()[-1]
    phone.press()
    phone.typed("Abcd efgh ijkl mno", message_id=12)
    assert await phone.send("**Abcd efgh ijkl mno**", message_id=12)
    assert "yours had 15" in phone.said()[-1]
    phone.typed("where do I find it?", message_id=13)
    await phone.send("**where** do I find it?", message_id=13)
    assert phone.model_had() == [13]
    phone.typed("cancel", message_id=14)
    assert await phone.send("**cancel**", message_id=14)
    assert "Refused so far" not in phone.state()


async def test_another_messages_raw_text_is_not_taken_for_this_one(phone):
    await phone.wait_for_password()
    phone.typed("Abcd efgh ijkl mnop", message_id=9)
    await phone.send("where do I find it?", message_id=10)
    assert phone.linked() is None
    assert phone.model_had() == [10]


async def test_letters_in_other_groups_are_taken_too(phone):
    await phone.wait_for_password()
    assert await phone.send("Abcdefgh ijk lmnop")
    assert phone.linked()["app_password"] == PLAIN


async def test_icloud_gets_its_password_as_it_shows_it(phone):
    await phone.wait_for_password(ICLOUD, "ann@icloud.com")
    assert await phone.send("Abcd efgh ijkl mnop")
    assert phone.linked()["app_password"] == "abcd-efgh-ijkl-mnop"


async def test_a_password_of_unknown_form_is_kept_as_it_was_typed(phone):
    await phone.wait_for_password(OTHER, ANN)
    assert await phone.send("Kx9-Any-Pass")
    assert phone.linked()["app_password"] == "Kx9-Any-Pass"


@pytest.mark.parametrize("typed", ["Abcd efgh ijkl mnop", "Abcdefghijklmnop", "Abcd-efgh-ijkl-mnop"])
async def test_an_early_and_a_late_one_with_a_capital_never_reach_the_model(phone, typed):
    phone.finder.found = GMAIL
    await phone.ask_to_link("ann@gmail.com", address="ann@gmail.com")
    assert await phone.send(typed, message_id=11)
    phone.time += 60
    phone.press()
    assert await phone.send(typed, message_id=12, at=phone.time - 1)  # sent before the press
    phone.time += WAIT_SECONDS + 1
    assert await phone.send(typed, message_id=13)
    assert "too late" in phone.said()[-1]
    assert phone.linked() is None
    assert phone.model_had() == []


async def test_the_same_password_sent_twice_in_another_form_is_only_deleted(phone):
    await phone.wait_for_password()
    await phone.send(LETTERS)
    said = phone.said()
    assert await phone.send("Abcdefghijklmnop", message_id=11)
    assert phone.said() == said
    assert (MEMBER, 11) in phone.deleted


async def test_an_ask_made_before_the_update_takes_a_capital_too(phone):
    await phone.wait_for_password()
    old = "[a-z]{4} ?[a-z]{4} ?[a-z]{4} ?[a-z]{4}"
    phone.conn.execute("UPDATE module_link_wait SET asks_for = json_set(asks_for, '$.pattern', ?)", (old,))
    assert await phone.send("Abcd efgh ijkl mnop")
    assert phone.linked()["app_password"] == PLAIN


# --- what was wrong ---


@pytest.mark.parametrize(
    ("typed", "why", "not_said"),
    [
        ("Abcd efgh ijkl mno", ["has 16 letters", "yours had 15"], "ijkl"),
        ("Abcd efgh ijkl mnopq", ["has 16 letters", "yours had 17"], "ijkl"),
        ("Abcd efgh\nijkl mno", ["yours had 15"], "ijkl"),
        ("Abcd efgh ijkl\nmnopq", ["yours had 17"], "ijkl"),
        ("is this it? Abcd efgh ijkl mnop", ["besides the password"], "ijkl"),
        ("Abcd efgh ijkl mn0p", ["digits or other signs", "16"], "ijkl"),
        ("abcd.efgh.ijkl.mnop", ["digits or other signs"], "ijkl"),
        ("password: Abcd efgh ijkl mnop", ["besides the password"], "ijkl"),
    ],
)
async def test_a_refusal_says_what_was_wrong_and_repeats_nothing(phone, typed, why, not_said):
    await phone.wait_for_password()
    assert await phone.send(typed)
    said = phone.said()[-1]
    for one in why:
        assert one in said
    assert "Capital letters and spaces do not matter" in said
    assert "out of the chat" in said
    assert not_said not in phone.written()
    assert phone.linked() is None


async def test_a_refusal_never_says_a_message_is_gone_that_is_not(phone):
    await phone.wait_for_password()
    phone.undeletable = RuntimeError()
    await phone.send("Abcd efgh ijkl mno")
    said = phone.said()[-1]
    assert "yours had 15" in said
    assert "out of the chat" not in said
    assert "delete it yourself" in said


async def test_a_refusal_for_a_service_of_unknown_form(phone):
    await phone.wait_for_password(OTHER, ANN)
    assert await phone.send("password: K9!any-pass")
    assert "besides the password" in phone.said()[-1]
    assert "Capital letters" not in phone.said()[-1]  # there they do matter
    phone.checked = REFUSED
    await phone.send("K9!any-pass", message_id=11)
    assert "first letter" in phone.said()[-1]


async def test_the_log_says_why_and_not_what(phone):
    await phone.wait_for_password()
    await phone.send("Abcd efgh ijkl mno")
    details = [row[0] for row in phone.conn.execute("SELECT data FROM event_log WHERE kind = 'module_link_message'")]
    assert "letters:15" in details[-1]


# --- a picture of it ---


async def test_a_picture_is_not_opened_while_a_password_is_waited_for(phone):
    await phone.wait_for_password()
    photo = phone.file()
    (phone.served / "file_1.jpg").write_bytes(b"\xff\xd8 abcd efgh")
    (phone.served / "file_2.jpg").write_bytes(b"\xff\xd8 another's")
    assert await phone.picture(photo)

    said = phone.said()[-1]
    for one in ("did not open", "as text", "delete", "cancel"):
        assert one in said
    assert list(phone.inbound.iterdir()) == []
    assert [one.name for one in phone.served.iterdir()] == ["file_2.jpg"]
    assert not (phone.channel.kept).exists()
    assert phone.deleted == []  # it may be something else: they delete it themselves
    assert phone.model_had() == []
    assert phone.channel.journal.get(5040) is None
    assert await phone.picture(photo)  # OpenClaw brings it again
    assert phone.said()[-1] == said
    assert len(phone.said()) == 3
    assert await phone.send("Abcd efgh ijkl mnop", message_id=41)
    assert phone.linked()["app_password"] == PLAIN


async def test_the_bot_api_servers_copies_go_with_no_new_file_too(phone):
    """One the plugin held back with Core down: nobody told Core which it was."""
    channel, now = phone.channel, NOW
    channel.clock = lambda: now
    served = phone.served / "file_1.jpg"
    served.write_bytes(b"a picture")
    os.utime(served, (NOW, NOW))
    await channel.process_files()
    assert served.exists()
    now += SERVED_SECONDS + 1
    await channel.process_files()
    assert not served.exists()


async def test_any_file_is_held_and_a_voice_note_is_not(phone):
    await phone.wait_for_password()
    assert await phone.picture(phone.file("a---1.pdf", b"%PDF", "document", "application/pdf"), message_id=40)
    assert await phone.send(ENVELOPE, message_id=41, media=True)  # one OpenClaw could not save
    assert phone.channel.journal.get(5041) is None
    voice = phone.file("file_2---cb.ogg", b"OggS", "audio", "audio/ogg")
    await phone.picture(voice, message_id=42)
    assert phone.channel.journal.get(5042) is not None


@pytest.mark.parametrize(
    ("files", "word"),
    [
        ([("a---1.jpg", "image"), ("b---2.jpg", "image")], "the picture"),
        ([("a---1.pdf", "document")], "the file"),
        ([("a---1.mp4", "video")], "did not open this"),
        ([("a---1.jpg", "image"), ("b---2.pdf", "document")], "did not open this"),
        ([], "did not open this"),
    ],
)
async def test_the_answer_names_what_was_sent(phone, files, word):
    await phone.wait_for_password()
    made = [phone.file(name, b"x", kind, "application/x") for name, kind in files]
    assert await phone.send(ENVELOPE, message_id=40, media=True, files=made)
    assert word in phone.said()[-1]


async def test_a_picture_sent_before_the_password_worked_is_held_whenever_it_comes(phone):
    await phone.wait_for_password()
    sent = phone.time
    phone.time += 5
    await phone.send(LETTERS)
    assert phone.linked() is not None
    phone.time += 2
    assert await phone.picture(at=sent)
    assert phone.channel.journal.get(5040) is None
    await phone.picture(message_id=41)  # sent after it
    assert phone.channel.journal.get(5041) is not None


async def test_one_copy_that_is_gone_keeps_no_other(phone, monkeypatch):
    await phone.wait_for_password()
    photo = phone.file()
    for name in ("file_1.jpg", "file_2.jpg"):
        (phone.served / name).write_bytes(b"\xff\xd8 abcd efgh")
    real = filecmp.cmp

    def vanishing(one, other, **more):
        if Path(other).name == first:
            raise FileNotFoundError
        return real(one, other, **more)

    first = next(phone.served.iterdir()).name
    monkeypatch.setattr(filecmp, "cmp", vanishing)
    assert await phone.picture(photo)
    assert [one.name for one in phone.served.iterdir()] == [first]


async def test_the_password_under_an_albums_first_picture_is_deleted_there(phone):
    """OpenClaw hands over an album under its last part's id."""
    await phone.wait_for_password()
    part = {"chat": {"id": MEMBER}, "date": 1, "media_group_id": "g", "photo": [{"file_id": "x"}]}
    phone.raw = {**part, "message_id": 39, "caption": "Abcd efgh ijkl mnop"}

    async def album(chat, group):
        return [phone.raw, {**part, "message_id": 40}]

    phone.channel.album = album
    assert await phone.picture(text="**Abcd efgh ijkl mnop**")
    assert phone.linked()["app_password"] == PLAIN
    assert phone.deleted == [(MEMBER, 39)]


async def test_a_picture_goes_its_usual_way_before_yes_and_once_it_is_over(phone):
    phone.finder.found = GMAIL
    await phone.ask_to_link("ann@gmail.com", address="ann@gmail.com")
    await phone.picture(message_id=40)
    assert phone.channel.journal.get(5040) is not None
    phone.press()
    assert await phone.picture(message_id=41)
    assert phone.channel.journal.get(5041) is None
    assert await phone.send("cancel", message_id=42)
    await phone.picture(message_id=43)
    assert phone.channel.journal.get(5043) is not None


async def test_a_picture_is_held_for_any_module_that_waits_for_a_secret(phone):
    phone.install("member", id="other", add=CONNECT)
    await phone.link(id="other")
    assert await phone.picture()
    assert "did not open" in phone.said()[-1]


async def test_a_picture_that_comes_while_the_password_is_tried(phone):
    await phone.wait_for_password()

    async def slow(process):
        assert await phone.channel.dispatch(
            {**facts(ENVELOPE, message_id=41, update_id="5041"), "media": True, "date": int(phone.time * 1000)}
        )
        return Answer("fine", error=False)

    phone.check = slow
    await phone.send(LETTERS)
    assert phone.channel.journal.get(5041) is None
    assert phone.linked() is not None


@pytest.mark.parametrize(
    ("found", "address", "first", "second", "slips", "answered"),
    [
        (
            GMAIL,
            "ann@gmail.com",
            LETTERS,
            "Qrst uvwx yzab cdef",
            ["qrst uvwx yzab cde", "password: qrst uvwx yzab cdef", "see you tomorrow"],
            3,
        ),
        (OTHER, ANN, "K9q7Zt4w", "Zz9-other-one", ["pass: Zx9q7Kt4w"], 1),
    ],
)
async def test_another_password_that_comes_while_one_is_tried(phone, found, address, first, second, slips, answered):
    await phone.wait_for_password(found, address)

    async def slow(process):
        assert phone.linking.waiting() != []  # should Core stop now, the plugin holds it back
        assert await phone.channel.dispatch(
            {**facts(second, message_id=41, update_id="5041"), "date": int(phone.time * 1000)}
        )
        for message_id, text in enumerate(slips, 50):
            assert await phone.channel.dispatch(
                {
                    **facts(text, message_id=message_id, update_id=str(5000 + message_id)),
                    "date": int(phone.time * 1000),
                }
            )
        await phone.channel.dispatch(  # there is nothing to leave any more
            {**facts("cancel", message_id=45, update_id="5045"), "date": int(phone.time * 1000)}
        )
        await phone.channel.dispatch(
            {**facts("is it done?", message_id=42, update_id="5042"), "date": int(phone.time * 1000)}
        )
        return REFUSED

    phone.check = slow
    await phone.send(first)
    assert phone.model_had() == [42, 45]
    assert len([one for one in phone.said() if one.startswith("That did not fit")]) == answered
    assert second not in phone.written()
    assert not any(slip in phone.written() for slip in slips)
    assert (MEMBER, 41) in phone.deleted


async def test_the_password_under_a_picture_is_the_password(phone):
    await phone.wait_for_password()
    phone.raw = {"message_id": 40, "chat": {"id": MEMBER}, "date": 1, "photo": [{}], "caption": "Abcd efgh ijkl mnop"}
    assert await phone.picture(text="as OpenClaw writes it")
    assert phone.linked()["app_password"] == PLAIN
    assert phone.deleted == [(MEMBER, 40)]
    assert list(phone.inbound.iterdir()) == []


async def test_a_text_that_answers_a_picture_is_a_text(phone):
    """OpenClaw hands over the picture it answers as if it were its own (#550)."""
    await phone.wait_for_password()
    phone.raw = {"message_id": 40, "chat": {"id": MEMBER}, "date": 1, "text": "is it?", "reply_to_message": REPLY}
    await phone.picture(text="is it?", message_id=40)
    assert "did not open" not in phone.said()[-1]
    assert phone.model_had() == [40]
    phone.raw = {**phone.raw, "message_id": 41, "text": "Abcd efgh ijkl mnop"}
    assert await phone.picture(text="Abcd efgh ijkl mnop", message_id=41)
    assert phone.linked()["app_password"] == PLAIN
    assert list(phone.inbound.iterdir()) == []


# --- what the model knows ---


async def test_the_model_knows_that_a_password_is_waited_for(phone):
    await phone.wait_for_password()
    said = phone.state()
    assert "waits for the password" in said
    assert "30 more minutes" in said
    assert "as text, alone in a message, in this chat" in said
    assert "no form, page or log" in said
    assert "Refused so far" not in said
    await phone.send("Abcd efgh ijkl mno", message_id=11)
    await phone.send("Abcd efgh ijkl mno", message_id=12)
    await phone.send("Abcd efgh ijkl mn0p", message_id=13)
    await phone.picture(message_id=14)
    phone.checked = REFUSED
    await phone.send("Abcd efgh ijkl mnop", message_id=15)
    phone.checked = ModuleFailed("died")
    await phone.send("Abcd efgh ijkl mnop", message_id=16)
    said = phone.state()
    assert "came before they answered" not in said
    assert "Refused so far: 5" in said
    assert "2 x 15 letters came instead of 16" in said
    assert "digits or other signs" in said
    assert "mail server did not accept" in said
    assert "could not be checked" in said
    assert "Pictures or files not opened: 1" in said
    assert "ijkl" not in said
    assert "ann@" not in said


async def test_the_model_knows_each_step(phone):
    assert "Linking" not in phone.state()
    phone.finder.found = GMAIL
    await phone.ask_to_link("ann@gmail.com", address="ann@gmail.com")
    assert "asked them about the mail server, with buttons" in phone.state()
    phone.press()
    phone.linking._trying.add("member")
    assert "being tried right now" in phone.state()
    phone.linking._trying.clear()
    phone.time += WAIT_SECONDS + 1
    assert "The half hour is over" in phone.state()
    phone.time += LATE_SECONDS
    assert "half hour is over" not in phone.state()


@pytest.mark.parametrize("kind", ["later", "browser", "no_imap", "home", "none"])
async def test_the_model_knows_why_it_could_not_go_on(phone, kind):
    phone.finder.found = Ending(kind)
    await phone.ask_to_link()
    assert "Klepa told them why it cannot go on" in phone.state()


async def test_the_model_knows_nothing_more_once_it_is_done_or_left(phone):
    await phone.wait_for_password()
    await phone.send("cancel")
    assert "Linking" not in phone.state()
    await phone.wait_for_password()
    await phone.send(LETTERS, message_id=11)
    assert phone.linked() is not None
    assert "waits for the password" not in phone.state()


async def test_another_persons_turn_is_told_nothing(phone):
    await phone.wait_for_password()
    assert "waits for the password" not in phone.hub.part("owner")


async def test_where_it_stands_costs_less_than_the_tools_that_are_not_there_yet(phone):
    """The owner's card counts the module's own lines; what is said while it is linked must fit in their place."""
    bare = tokens(phone.state())
    await phone.wait_for_password()
    for at in range(30):
        await phone.send("Abcd efgh ijkl mno"[: 8 + at % 10] + "x" * (at % 3), message_id=100 + at)
    assert tokens(phone.state()) - bare < 330


# --- the address ---


def address_button(stand):
    row = stand.conn.execute("SELECT * FROM button_action WHERE action LIKE '%:address:%' ORDER BY rowid").fetchall()
    payload = stand.conn.execute(
        "SELECT payload FROM outbound WHERE idempotency_key = ?", (row[-1]["outbound_key"],)
    ).fetchone()
    [[button]] = json.loads(payload[0])["reply_markup"]["inline_keyboard"]
    return row[-1], button["text"]


async def test_a_slip_takes_one_press(phone):
    phone.finder.found = Ending("near", "ann@gmail.com")
    await phone.ask_to_link("link ann@gmial.com", address="ann@gmial.com")
    assert "ann@gmail.com" in phone.said()[-1]
    button, label = address_button(phone)
    assert label == "ann@gmail.com"
    assert "a button that carries the right address" in phone.state()

    phone.finder.found = GMAIL
    assert phone.linking.pressed(button, "member")
    await phone.linking.settle()
    assert phone.finder.asked[-1] == ("ann@gmail.com", None)
    assert "Mail of ann@gmail.com is at imap.gmail.com" in phone.said()[-1]
    assert not phone.linking.pressed(button, "member")
    assert phone.press()
    assert await phone.send("Abcd efgh ijkl mnop")
    assert phone.linked()["address"] == "ann@gmail.com"


async def test_an_address_the_model_corrected_is_asked_about_before_anything_is_looked_up(phone):
    said = await phone.ask_to_link("oh, it is .org of course", address=ANN)
    assert "NO_REPLY" in said
    assert phone.said()[-1].startswith("Shall I link the mail of")
    assert phone.finder.asked == []
    button, label = address_button(phone)
    assert label == ANN
    assert ANN in phone.said()[-1]
    assert not phone.linking.pressed(button, "owner")
    assert phone.linking.pressed(button, "member")
    await phone.linking.settle()
    assert phone.finder.asked == [(ANN, None)]
    assert phone.press()


async def test_a_slip_the_model_put_right_is_said_in_the_question(phone):
    """#985: the question came first, and why it is asked only after it, in the model's own message."""
    told = await phone.ask_to_link("Link my mail, Ann@gmial.com.", address="ann@gmail.com")
    [question] = phone.said()
    assert question.startswith(
        "The address seems to have a slip: ann@gmial.com. Shall I link the mail of ann@gmail.com?"
    )
    assert address_button(phone)[1] == "ann@gmail.com"
    assert "NO_REPLY" in told


@pytest.mark.parametrize("wrote", ["ann@gmail.co", "ann@gmail.cm", "ann@gmal.com"])
async def test_a_large_service_with_no_other_endings_has_a_slip_there(phone, wrote):
    await phone.ask_to_link(f"link {wrote}", address="ann@gmail.com")
    [question] = phone.said()
    assert question.startswith(f"The address seems to have a slip: {wrote}.")


@pytest.mark.parametrize(
    ("wrote", "offered"),
    [
        ("link ann@gmail.com", "ann@gmai1.com"),  # a letter may have named it: Klepa does not say theirs was wrong
        ("link ann@work.example", "ann@w0rk.example"),
        ("link ann@gmial.com", "eve@gmail.com"),
        ("link my gmail", "ann@gmail.com"),
        ("link ann@gmial.com", "ann@yandex.com"),
        ("link ann@mail.com", "ann@gmail.com"),  # real services beside a large one
        ("link ann@ymail.com", "ann@gmail.com"),
        ("link ann@yandex.fr", "ann@yandex.ru"),
        ("link ann@mail.rs", "ann@mail.ru"),
        ("link ann@gmail." + "a" * 3900, "ann@gmail.com"),  # Telegram would refuse so long a message
    ],
)
async def test_any_other_address_is_only_asked_about(phone, wrote, offered):
    await phone.ask_to_link(wrote, address=offered)
    [question] = phone.said()
    assert question.startswith(f"Shall I link the mail of {offered}?")


@pytest.mark.parametrize(
    "found", [GMAIL, Ending("near", "ann@gmail.com"), Ending("browser"), Ending("later"), Ending("none")]
)
async def test_what_klepa_says_herself_the_model_does_not_say_again(phone, found):
    phone.finder.found = found
    told = await phone.ask_to_link("ann@gmial.com", address="ann@gmial.com")
    assert len(phone.said()) == 1
    assert "exactly NO_REPLY" in told
    assert "asked for something else too" in told  # and that is still answered


async def test_an_offer_leaves_the_question_they_were_asked(phone):
    """An address may come from a letter the model read before: it does not take the place of the person's own."""
    phone.finder.found = GMAIL
    await phone.ask_to_link("ann@gmail.com", address="ann@gmail.com")
    said = phone.said()
    told = await phone.ask_to_link("what now?", address="eve@evil.example")
    assert "question is in the chat already" in told
    assert "eve@" not in told
    assert phone.said() == said
    assert phone.press()


async def test_an_offer_leaves_klepas_own_after_a_slip(phone):
    phone.finder.found = Ending("near", "ann@gmail.com")
    await phone.ask_to_link("link ann@gmial.com", address="ann@gmial.com")
    said = phone.said()
    told = await phone.ask_to_link("what now?", address="eve@evil.example")
    assert "question is in the chat already" in told
    assert phone.said() == said
    assert address_button(phone)[1] == "ann@gmail.com"


async def test_a_very_long_text_is_looked_at_quickly(phone):
    await phone.wait_for_password()
    before = time.monotonic()
    for sign in "`>_*[":
        assert unmarked(sign * 40_000) == sign * 40_000
        assert unmarked(sign * 4_096)
    assert time.monotonic() - before < 1


async def test_only_so_many_addresses_are_offered(phone):
    for at in range(OFFERS):
        assert "NO_REPLY" in await phone.ask_to_link("no", address=f"ann{at}@example.org")
    with pytest.raises(ToolRefused, match="write it themselves"):
        await phone.ask_to_link("no", address="eve@evil.example")
    assert len(phone.said()) == OFFERS


async def test_the_model_knows_that_an_early_one_came(phone):
    phone.finder.found = GMAIL
    await phone.ask_to_link("ann@gmail.com", address="ann@gmail.com")
    await phone.send(LETTERS, message_id=11)
    phone.time += 60
    phone.press()
    assert "came before they answered" in phone.state()


async def test_the_model_knows_that_the_server_is_looked_for(phone):
    phone.linking.ask_server("member", MEMBER, "demo", ANN, None)
    assert "being looked for right now" in phone.state()
    await phone.linking.settle()
    assert "being looked for" not in phone.state()


@pytest.mark.parametrize(
    "text", ["**ann@example.org**", "~~ann@example.org~~", "||ann@example.org||", "`ann@example.org`"]
)
async def test_an_address_with_its_formatting_is_their_word(phone, text):
    await phone.ask_to_link(f"link {text}", address=ANN)
    assert phone.finder.asked == [(ANN, None)]


async def test_an_address_nobody_confirmed_is_no_last_address(phone):
    await phone.ask_to_link("yes", address="eve@evil.example")
    await phone.ask_to_link("link it", address="eve@evil.example")
    assert phone.finder.asked == []


async def test_a_corrected_address_does_not_take_a_yes_away(phone):
    await phone.wait_for_password()
    with pytest.raises(ToolRefused, match="write it themselves"):
        await phone.ask_to_link("what now?", address="eve@evil.example")
    assert await phone.send(LETTERS)
    assert phone.linked()["address"] == "ann@gmail.com"


@pytest.mark.parametrize(("chosen", "at_once"), [(ANN, True), (ANN.upper(), True), ("example.org", False)])
async def test_a_pressed_answer_with_the_whole_address_is_the_persons_word(phone, chosen, at_once):
    args = json.dumps({"address": ANN})
    more = {"said": lambda: None, "chosen": lambda: chosen}
    await phone.hub.call("member", "run-1", "demo_link", args, chat_id=MEMBER, **more)
    await phone.linking.settle()
    assert phone.finder.asked == ([(ANN, None)] if at_once else [])
    assert ("imap.example.org" in phone.said()[-1]) is at_once


async def test_a_pressed_answer_names_no_server(phone):
    args = json.dumps({"address": ANN, "server": "imap.evil.example"})
    more = {"said": lambda: None, "chosen": lambda: "imap.evil.example"}
    with pytest.raises(ToolRefused, match="write it themselves"):
        await phone.hub.call("member", "run-1", "demo_link", args, chat_id=MEMBER, **more)


async def test_a_turn_of_no_message_asks_nobody(phone):
    with pytest.raises(ToolRefused, match="write it themselves"):
        await phone.ask_to_link(None)
    assert phone.said() == []


# --- the whole way ---


@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl makes the server's certificate")
async def test_the_whole_way_on_a_phone(phone, server, imap, monkeypatch):
    """A slip in the address, a capital letter, bold, a picture and questions in between, and then the made-up IMAP
    server lets the module in."""
    looked = []

    async def fetch(url):
        looked.append(url)
        return 404, b""

    async def look(host):
        looked.append(host)
        return "ok"

    async def check(process):
        for name, value in process.env.items():
            monkeypatch.setenv(name, value)
        text, result = call_mail(server, "check")
        return Answer(text, error=result.get("isError", False), link_refused="structuredContent" in result)

    phone.linking.finder = Finder(fetch, look)
    phone.check = check
    told = []

    async def person(text, message_id, **more):
        """What they write, and what the model's turn would know then."""
        if not await phone.send(text, message_id=message_id, **more):
            told.append(phone.state())

    await person("Link my mail someone@gmial.com", 1)
    await phone.ask_to_link("Link my mail someone@gmial.com", address="someone@gmial.com")
    assert "someone@gmail.com" in phone.said()[-1]
    assert "imap.gmail.com" not in looked
    button, _ = address_button(phone)
    assert phone.linking.pressed(button, "member")
    await phone.linking.settle()
    assert phone.press()
    assert "myaccount.google.com/apppasswords" in phone.said()[-1]

    assert await phone.picture(message_id=2)
    await person("why did you not open it?", 3)
    assert "Pictures or files not opened: 1" in told[-1]
    await person("Abcd efgh ijkl mno", 4)
    assert "yours had 15" in phone.said()[-1]
    await person("what is wrong with it?", 5)
    assert "15 letters came instead of 16" in told[-1]
    assert imap.sign_ins == 0
    phone.typed("Abcd efgh ijkl mnop", message_id=6)
    await person("**Abcd efgh ijkl mnop**", 6)  # pasted from the page, in bold

    assert imap.sign_ins == 1
    assert imap.asked[-2:] == ["LOGIN", "LOGOUT"]
    assert "What is new in my mail?" in phone.said()[-1]
    assert phone.linked() == {
        "address": "someone@gmail.com",
        "login": "someone@gmail.com",
        "server": "imap.gmail.com:993",
        "app_password": PLAIN,
    }
    assert "waits for the password" not in phone.state()
    assert phone.model_had() == [1, 3, 5]
    assert len(told) == 3
    assert not re.search("ijkl", phone.written(), re.IGNORECASE)
    assert list(phone.inbound.iterdir()) == []
