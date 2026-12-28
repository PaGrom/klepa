"""Whose a paper out of a mail is (#986): the person says so, by a button or in words, and Core remembers it for that
sender and kind of paper."""

import json

import pytest

from helpers import MEMBER, OWNER
from klepa_core import papers
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.modules.whose import WAIT_SECONDS, Whose, named, says, unfollowed
from test_mail_papers import KEY, NOW, TICKET, keep, ready, sending, store  # noqa: F401  (store is a fixture)

SENDER = TICKET.sender


class Stand:
    def __init__(self, store, cfg):  # noqa: F811
        self.store, self.conn, self.time = store, store.conn, NOW
        self.outbox = Outbox(store.conn, None, store.events)
        people = {member.telegram_id: member.person_id for member in cfg.members}
        self.whose = Whose(store.conn, self.outbox, cfg.locale, people, store.events, clock=lambda: self.time)

    def sent(self, message_id=50):
        """Telegram took what was queued."""
        self.conn.execute(
            "UPDATE outbound SET state = 'CONFIRMED', telegram_message_id = COALESCE(telegram_message_id, ?) "
            "WHERE state = 'PENDING'",
            (message_id,),
        )

    def outbound(self):
        rows = self.conn.execute("SELECT method, chat_id, payload FROM outbound WHERE state != 'FAILED' ORDER BY id")
        return [(row["method"], row["chat_id"], json.loads(row["payload"])) for row in rows]

    def last(self):
        return self.outbound()[-1][2]["text"]

    def button(self, choice):
        return self.conn.execute(
            "SELECT * FROM button_action WHERE action LIKE ? ORDER BY rowid DESC", (f"%:{choice}:%",)
        ).fetchone()

    def press(self, choice, person="owner"):
        return self.whose.pressed(self.button(choice), person)

    def record(self, row):
        return self.conn.execute("SELECT * FROM evidence WHERE id = ?", (row["id"],)).fetchone()

    def remembered(self):
        return [tuple(row) for row in self.conn.execute("SELECT person_id, sender, kind, shared FROM mail_answer")]

    def remember(self, shared, *, person="owner", sender=SENDER, kind="ticket"):
        self.conn.execute("INSERT INTO mail_answer VALUES (?, ?, ?, ?, 1)", (person, sender, kind, int(shared)))

    def decide(self, says, *, for_all=False, sender=SENDER, kind="ticket", person="owner"):
        return self.whose.decide(person, sender, kind, says, for_all)


@pytest.fixture
def stand(store, core_db):  # noqa: F811
    return Stand(store, core_db[0])


async def asked(stand, tmp_path, **more):
    row, _ = await keep(stand.store, tmp_path, **more)
    stand.whose.ask(row["id"])
    return row


# ---- what Core decides itself ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("remembered", [None, True, False])
@pytest.mark.parametrize(
    ("says", "for_all", "none", "for_everyone", "for_them"),
    [
        ("mine", False, False, False, False),
        ("mine", True, False, False, False),  # "not for all, only me": the words are there, and mean the opposite
        ("everyone", True, True, True, True),
        ("everyone", False, None, None, False),  # no such words of theirs
        ("household", False, None, True, False),
        ("household", True, None, True, False),
        ("unsure", False, None, None, False),
        ("unsure", True, None, None, False),
    ],
)
def test_the_table(stand, remembered, says, for_all, none, for_everyone, for_them):
    if remembered is not None:
        stand.remember(remembered)
    assert stand.decide(says, for_all=for_all) is {None: none, True: for_everyone, False: for_them}[remembered]


def test_their_words_end_what_was_remembered_the_other_way(stand):
    stand.remember(True)
    stand.decide("mine")
    assert stand.remembered() == []
    stand.remember(False)
    stand.decide("everyone", for_all=True)
    assert stand.remembered() == []
    stand.remember(True)
    stand.decide("everyone", for_all=True)
    stand.decide("unsure")
    assert len(stand.remembered()) == 1


def test_an_answer_is_for_that_person_sender_and_kind(stand):
    stand.remember(True)
    for other in ({"person": "member"}, {"sender": "other@rail.example"}, {"kind": "contract"}, {"sender": None}):
        assert stand.decide("household", **other) is None


async def test_a_bill_has_a_question_of_its_own(stand, tmp_path):
    await asked(stand, tmp_path, paper=papers.Paper(SENDER, "Rail", "s", "bill"))
    stand.whose.step()
    assert stand.outbound() == []


# ---- the question ----------------------------------------------------------------------------------------------------
async def test_the_question(stand, tmp_path):
    row = await asked(stand, tmp_path)
    [(method, chat, payload)] = stand.outbound()
    assert (method, chat) == ("sendMessage", OWNER)
    assert payload["text"] == (
        "Kept from the mail: ticket \u201cTicket\u201d\nFrom: tickets@rail.example\n\nWho is it for?"
    )
    [line] = payload["reply_markup"]["inline_keyboard"]
    assert [button["text"] for button in line] == ["For all", "Only me"]
    stand.whose.ask(row["id"])
    assert len(stand.outbound()) == 1


async def test_one_that_does_not_wait_is_not_asked_about(stand, tmp_path):
    await asked(stand, tmp_path, waits=False)
    assert stand.outbound() == []


async def test_a_sender_nobody_vouches_for_is_told_so(stand, tmp_path):
    shown = papers.Paper(None, "Your bank www.bank.example", "s", "contract")
    await asked(stand, tmp_path, paper=shown)
    assert "\nFrom: \u201cYour bank\u201d (the sender is not confirmed)\n" in stand.last()
    await asked(stand, tmp_path, paper=papers.Paper(None, "", "s", "other"), data=b"other")
    assert "\nFrom: the sender is not confirmed\n" in stand.last()


async def test_for_all_makes_it_shared_and_is_remembered(stand, tmp_path):
    row = await asked(stand, tmp_path)
    stand.sent()
    assert stand.press("all")
    assert stand.record(row)["space_id"] == "shared"
    assert not papers.waits(stand.conn, row["id"])
    assert stand.remembered() == [("owner", SENDER, "ticket", 1)]
    method, chat, payload = stand.outbound()[-1]
    assert (method, chat, payload["message_id"]) == ("editMessageText", OWNER, 50)
    assert payload["text"] == "Kept for all: ticket \u201cTicket\u201d"
    assert "reply_markup" not in payload


async def test_only_me_is_theirs_and_remembered(stand, tmp_path):
    row = await asked(stand, tmp_path)
    stand.sent()
    stand.remember(True)
    assert stand.press("mine")
    assert stand.record(row)["space_id"] == "personal:owner"
    assert stand.remembered() == [("owner", SENDER, "ticket", 0)]
    assert stand.last() == "Kept for you alone: ticket \u201cTicket\u201d"


async def test_a_sender_nobody_vouches_for_is_not_remembered(stand, tmp_path):
    row = await asked(stand, tmp_path, paper=papers.Paper(None, "Rail", "s", "ticket"))
    assert stand.press("all")
    assert stand.record(row)["space_id"] == "shared"
    assert stand.remembered() == []


async def test_two_presses_have_one_outcome(stand, tmp_path):
    row = await asked(stand, tmp_path)
    stand.sent()
    assert stand.press("mine")
    before = stand.outbound()
    assert not stand.press("all")
    assert stand.record(row)["space_id"] == "personal:owner"
    assert stand.remembered() == [("owner", SENDER, "ticket", 0)]
    assert stand.outbound() == before


@pytest.mark.parametrize("person", ["member", None])
async def test_the_press_of_another_person_does_nothing(stand, tmp_path, person):
    row = await asked(stand, tmp_path)
    assert not stand.press("all", person)
    assert papers.waits(stand.conn, row["id"])


async def test_a_press_that_comes_while_the_question_is_still_on_its_way(stand, tmp_path):
    """Telegram had it, and Core has not heard so yet: the message is not taken back, only not rewritten."""
    row = await asked(stand, tmp_path)
    stand.conn.execute("UPDATE outbound SET state = 'UNKNOWN'")
    assert stand.press("all")
    assert stand.record(row)["space_id"] == "shared"


async def test_an_answer_in_words(stand, tmp_path):
    row = await asked(stand, tmp_path)
    stand.sent()
    assert stand.whose.settle(row["id"], True, "words")
    assert stand.record(row)["space_id"] == "shared"
    assert stand.last() == "Kept for all: ticket \u201cTicket\u201d"
    assert not stand.press("mine")
    assert not stand.whose.settle(row["id"], False, "words")


async def test_an_answer_in_words_before_the_question_left_takes_it_back(stand, tmp_path):
    row = await asked(stand, tmp_path)
    assert stand.whose.settle(row["id"], False, "words")
    assert stand.outbound() == []


async def test_sent_in_the_chat_the_question_goes(stand, tmp_path):
    row = await asked(stand, tmp_path)
    stand.sent()
    stand.whose.closed(row["id"])  # it waits on
    assert len(stand.outbound()) == 1
    await stand.store.ingest(sending(), ready(stand.store))
    stand.whose.closed(row["id"])
    assert stand.last() == "Kept for all: paper \u201cTicket\u201d"
    assert not stand.press("mine")
    after = stand.outbound()
    stand.whose.closed(row["id"])
    assert stand.outbound() == after


@pytest.mark.parametrize("left", [True, False])
async def test_a_stop_after_the_sending_leaves_no_dead_question(stand, tmp_path, left):
    await asked(stand, tmp_path)
    if left:
        stand.sent()
    await stand.store.ingest(sending(), ready(stand.store))  # and Core stops before it says so
    stand.whose.step()
    assert not stand.press("mine")
    assert stand.conn.execute("SELECT COUNT(*) FROM button_action WHERE used_at IS NULL").fetchone()[0] == 0
    if left:
        assert stand.last() == "Kept for all: paper \u201cTicket\u201d"
    else:
        assert stand.outbound() == []
    after = stand.outbound()
    stand.whose.step()
    assert stand.outbound() == after


async def test_a_question_whose_paper_became_part_of_another_never_leaves(stand, tmp_path):
    row = await asked(stand, tmp_path)
    stand.conn.execute("PRAGMA foreign_keys = OFF")
    stand.conn.execute("DELETE FROM mail_paper WHERE evidence_id = ?", (row["id"],))
    stand.conn.execute("DELETE FROM evidence WHERE id = ?", (row["id"],))
    stand.whose.step()
    assert stand.outbound() == []
    assert stand.conn.execute("SELECT COUNT(*) FROM button_action WHERE used_at IS NULL").fetchone()[0] == 0


async def test_who_has_no_chat_any_more_keeps_it_to_themselves(stand, tmp_path):
    row, _ = await keep(stand.store, tmp_path)
    stand.whose.chats.clear()
    stand.whose.step()
    assert not papers.waits(stand.conn, row["id"])
    assert stand.record(row)["space_id"] == "personal:owner"


# ---- no answer -------------------------------------------------------------------------------------------------------
async def test_a_day_without_an_answer(stand, tmp_path):
    row = await asked(stand, tmp_path)
    stand.sent()
    stand.whose.step()
    stand.time += WAIT_SECONDS - 60
    stand.whose.step()
    assert papers.waits(stand.conn, row["id"])
    stand.time += 61
    stand.whose.step()
    assert not papers.waits(stand.conn, row["id"])
    assert stand.record(row)["space_id"] == "personal:owner"
    assert stand.last() == "You did not answer, so it is yours alone: ticket \u201cTicket\u201d"
    assert stand.remembered() == []


async def test_a_day_counts_from_the_question(stand, tmp_path):
    row = await asked(stand, tmp_path)
    stand.time += 2 * WAIT_SECONDS  # the net was away
    stand.whose.step()
    assert papers.waits(stand.conn, row["id"])
    stand.sent()
    stand.whose.step()
    stand.time += WAIT_SECONDS - 1
    assert stand.press("all")


async def test_a_question_that_could_not_be_sent_does_not_wait_for_ever(stand, tmp_path):
    row = await asked(stand, tmp_path)
    stand.conn.execute("UPDATE outbound SET state = 'FAILED'")
    stand.whose.step()
    stand.time += WAIT_SECONDS + 1
    stand.whose.step()
    assert not papers.waits(stand.conn, row["id"])


async def test_a_stop_before_the_question_asks_at_the_next_start(stand, tmp_path):
    await keep(stand.store, tmp_path)
    stand.whose.step()
    stand.whose.step()
    assert len(stand.outbound()) == 1


async def test_of_the_other_member_it_is_asked_in_their_chat(stand, tmp_path):
    row = await asked(stand, tmp_path, person="member")
    assert stand.outbound()[0][1] == MEMBER
    assert stand.press("mine", "member")
    assert stand.record(row)["space_id"] == "personal:member"


# ---- a stranger's words ----------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("Ticket.pdf", "Ticket"),
        ("Rechnung 27.12.2026.pdf", "Rechnung 27.12.2026"),
        ("pay at https://evil.example/x now.pdf", "pay at now"),
        ("evil.example.pdf", "evil example"),
        ("call +49 151 23456789.pdf", "call"),
        ("write to a@evil.example please.pdf", "write to please"),
        ("www.evil.example.pdf", ""),
        ("say /start #now @bot.pdf", "say start now bot"),
        ('a \u201cquoted\u201d \u00abname\u00bb "x".pdf', "a quoted name x"),
        ("line\nbreak\u202egnp.\u200bpdf", "line breakgnp"),
        ("x" * 100 + ".pdf", "x" * 60),
        ("evil\uff0eexample.pdf", "evil example"),
        ("evil\u3002example.pdf", "evil example"),
        (".pdf", ""),
    ],
)
def test_a_strangers_file_name_brings_no_link(name, shown):
    assert named(name) == shown


def test_and_a_strangers_name_neither():
    assert unfollowed("Bank bank.example +491511234567 (a@b.example)") == "Bank bank example"


async def test_what_a_filing_says_of_a_mail_is_not_cut_within_its_words(stand, tmp_path):
    row, _ = await keep(stand.store, tmp_path)
    line = " ".join(["December"] * 33)  # 296 characters: a filing's line may have 300
    assert says(stand.whose.locale, stand.conn, row["id"], line).endswith(line)
    assert says(stand.whose.locale, stand.conn, row["id"], f"{line} {line}").endswith(f" {line}\u2026")


async def test_a_name_that_is_nothing_but_a_link_leaves_the_kind(stand, tmp_path):
    row, _ = await keep(stand.store, tmp_path)
    stand.conn.execute("UPDATE evidence SET original_name = 'www.evil.example.pdf'")
    stand.whose.ask(row["id"])
    assert stand.last().startswith("Kept from the mail: ticket\nFrom: ")
