"""Quick answers (the owner, 2026-12-04): buttons under Klepa's question that can be answered in a word. A press is the
person's own message with that text; their own words take the buttons away."""

import json
import re

import pytest

from helpers import MEMBER, OWNER, Clock, host_peers
from klepa_core.buttons import button_id
from klepa_core.events import EventLog
from klepa_core.gatekeeper.attachments import Attachments
from klepa_core.gatekeeper.intake import Classified
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.host.answers import QuickAnswers, answer_text
from klepa_core.host.queue import HostQueue
from klepa_core.host.tools import ToolRefused
from klepa_core.processing.jobs import Jobs
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture)


class Api:
    def __init__(self):
        self.answered = []

    async def answer_callback_query(self, callback_query_id, text=None, *, show_alert=False):
        self.answered.append((callback_query_id, text))


@pytest.fixture
def setup(core_db):
    cfg, conn, journal = core_db
    clock = Clock()
    events = EventLog(conn)
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers(cfg, 2**51 + 7), clock=clock)
    outbox = Outbox(conn, None, events, clock=clock)
    api = Api()
    attachments = Attachments(
        conn, queue, outbox, api, cfg.locale, events, jobs=Jobs(conn, events, clock=clock), clock=clock
    )
    answers = QuickAnswers(conn, outbox, queue, clock=clock)
    attachments.answers = answers
    queue.answered = answers.withdraw
    return answers, attachments, queue, journal, conn, api


def offered(answers, conn, labels, *, chat=OWNER, reply_to=10, telegram_id=900, key="host:abc"):
    """The model offered answers in its turn for the person's message; its answer went out with them."""
    answers.offer(chat, reply_to, labels)
    extra = answers.addendum(chat, reply_to)
    conn.execute(
        "INSERT INTO outbound(idempotency_key, origin, bot, method, chat_id, payload, state, telegram_message_id, "
        "created_at, updated_at) VALUES (?, 'host', 'family', 'sendMessage', ?, ?, 'CONFIRMED', ?, 'x', 'x')",
        (key, chat, json.dumps({"reply_markup": extra.markup}), telegram_id),  # what a sent answer keeps
    )
    extra.placed(key)
    return extra


def press(journal, extra, index, *, update_id=77, chat=OWNER, message_id=900):
    data = [button for row in extra.markup["inline_keyboard"] for button in row][index]["callback_data"]
    journal.append_batch(
        [{"update_id": update_id, "callback_query": {"id": "cb", "data": data, "from": {"id": chat},
                                                    "message": {"message_id": message_id, "chat": {"id": chat}}}}],
        "t",
    )  # fmt: skip
    row_id = button_id(data)  # as intake reads it
    return Classified("press", chat_id=chat, from_id=chat, message_id=message_id, callback_id="cb", data=row_id)


def test_the_offered_answers_go_under_the_models_answer_as_buttons(setup):
    answers, _, _, _, conn, _ = setup
    extra = offered(answers, conn, ["Set it", "At 22:00"])
    assert extra.text == ""
    assert [button["text"] for button in extra.markup["inline_keyboard"][0]] == ["Set it", "At 22:00"]
    assert conn.execute("SELECT COUNT(*) FROM button_action WHERE outbound_key = 'host:abc'").fetchone()[0] == 2
    assert answers.addendum(OWNER, 10) is None  # once


async def test_a_press_is_the_persons_own_message_with_its_text(setup):
    answers, attachments, queue, journal, conn, api = setup
    extra = offered(answers, conn, ["Set it", "At 22:00"])
    await attachments.press(press(journal, extra, 1), update_id=77)
    assert api.answered == [("cb", None)]
    [served] = queue.serve(None, 100, lambda *_: True)
    assert served["message"]["text"] == "At 22:00"
    assert served["message"]["from"]["first_name"] == "Owner"
    # the buttons stay, disabled, and the one pressed is marked (the owner, 2026-12-04)
    answered = conn.execute(
        "SELECT method, payload FROM outbound WHERE idempotency_key LIKE 'retired:host:abc|%' ORDER BY id DESC"
    ).fetchone()
    assert answered["method"] == "editMessageReplyMarkup"
    assert json.loads(answered["payload"]) == {
        "message_id": 900,
        "reply_markup": {
            "inline_keyboard": [
                [{"text": "Set it", "disabled": {}}, {"text": "✓ At 22:00", "disabled": {}, "style": "success"}]
            ]
        },
    }


async def test_a_press_answered_already_is_not_answered_again(setup):
    """#116: the poller answered the callback when it put the press behind the chat's queue."""
    answers, attachments, queue, journal, conn, api = setup
    extra = offered(answers, conn, ["Set it", "At 22:00"])
    c = press(journal, extra, 0)
    assert attachments.is_answer(c)
    await attachments.press(c, update_id=77, answered=True)
    assert api.answered == []
    [served] = queue.serve(None, 100, lambda *_: True)
    assert served["message"]["text"] == "Set it"


def test_a_cancel_or_unknown_press_is_no_answer(setup):
    _, attachments, _, _, _, _ = setup
    assert not attachments.is_answer(Classified("press", chat_id=OWNER, callback_id="cb", data="z" * 32))


async def test_long_answers_go_one_to_a_row_and_stay_so_when_answered(setup):
    """The owner's test (2026-12-04): three in a row cut a long answer short on the phone."""
    answers, attachments, _, journal, conn, _ = setup
    extra = offered(answers, conn, ["Yes, at 23:30", "At 22:00", "The morning will do"])
    rows = extra.markup["inline_keyboard"]
    assert [[button["text"] for button in row] for row in rows] == [
        ["Yes, at 23:30"],
        ["At 22:00"],
        ["The morning will do"],
    ]
    await attachments.press(press(journal, extra, 2), update_id=77)
    answered = conn.execute(
        "SELECT payload FROM outbound WHERE idempotency_key LIKE 'retired:host:abc|%' ORDER BY id DESC"
    ).fetchone()
    marked = json.loads(answered["payload"])["reply_markup"]["inline_keyboard"]
    assert [[button["text"] for button in row] for row in marked] == [
        ["Yes, at 23:30"],
        ["At 22:00"],
        ["✓ The morning will do"],
    ]


def test_short_answers_share_a_row(setup):
    answers, _, _, _, conn, _ = setup
    extra = offered(answers, conn, ["At 23:30", "At 22:00", "No"])
    assert len(extra.markup["inline_keyboard"]) == 1


async def test_a_message_takes_one_press_only(setup):
    answers, attachments, queue, journal, conn, api = setup
    extra = offered(answers, conn, ["Set it", "At 22:00"])
    await attachments.press(press(journal, extra, 0), update_id=77)
    await attachments.press(press(journal, extra, 1, update_id=78), update_id=78)
    assert api.answered[1] == ("cb", "This button no longer works.")
    assert len(queue.serve(None, 100, lambda *_: True)) == 1


async def test_another_persons_press_is_nothing(setup):
    answers, attachments, queue, journal, conn, api = setup
    extra = offered(answers, conn, ["Yes"])
    await attachments.press(press(journal, extra, 0, chat=MEMBER), update_id=77)
    assert api.answered == [("cb", "This button no longer works.")]
    assert queue.serve(None, 100, lambda *_: True) == []


def test_the_persons_own_words_disable_the_buttons(setup):
    answers, _, queue, journal, conn, _ = setup
    offered(answers, conn, ["Yes", "No"])
    journal.append_batch(
        [
            {
                "update_id": 80,
                "message": {"message_id": 11, "chat": {"id": OWNER}, "from": {"id": OWNER}, "text": "later"},
            }
        ],
        "t",
    )
    queue.enqueue(80, OWNER, 11, OWNER, 1)
    # they stay in sight, disabled, none marked (the owner, 2026-12-04)
    answered = conn.execute(
        "SELECT method, payload FROM outbound WHERE idempotency_key LIKE 'retired:host:abc|%' ORDER BY id DESC"
    ).fetchone()
    assert answered["method"] == "editMessageReplyMarkup"
    assert json.loads(answered["payload"])["reply_markup"] == {
        "inline_keyboard": [[{"text": "Yes", "disabled": {}}, {"text": "No", "disabled": {}}]]
    }
    assert conn.execute("SELECT COUNT(*) FROM button_action WHERE used_at IS NULL").fetchone()[0] == 0


def test_the_model_offers_answers_through_its_tool(mem):  # noqa: F811
    box = mem[0]
    box.answers = QuickAnswers(box.conn, box.outbox, None)
    turn(mem, OWNER, "run-1", "remind me at 23:30", 10)
    assert call(mem, "offer_answers", {"answers": ["Set it"]})["status"] == "offered"
    extra = box.answers.addendum(OWNER, 10)
    assert [button["text"] for button in extra.markup["inline_keyboard"][0]] == ["Set it"]


@pytest.mark.parametrize("labels", [[], ["a", "b", "c", "d"], ["x" * 31], [" "]])
def test_answers_are_few_and_short(mem, labels):  # noqa: F811
    mem[0].answers = QuickAnswers(mem[0].conn, mem[0].outbox, None)
    turn(mem, OWNER, "run-1", "hi", 10)
    with pytest.raises(ToolRefused):
        call(mem, "offer_answers", {"answers": labels})


def test_a_yes_or_no_may_come_as_a_word(mem):  # noqa: F811
    """The owner's test (2026-12-04): the model passed night as "true" and gave up when it was refused."""
    from klepa_core.host.tools import TOOLS

    [plan] = [tool for tool in TOOLS if tool.name == "plan"]
    assert plan.check({"text": "x", "date": "2027-01-15", "night": "true"})["night"] is True
    assert plan.check({"text": "x", "date": "2027-01-15", "night": "false"})["night"] is False


def test_an_answer_button_is_in_klepas_namespace_and_old_ones_still_resolve(setup):
    answers, _, _, _, conn, _ = setup
    extra = offered(answers, conn, ["Set it"])
    data = extra.markup["inline_keyboard"][0][0]["callback_data"]
    assert re.fullmatch(r"klepa:[0-9a-f]{32}", data)
    assert answer_text(conn, {"data": data}) == "Set it"
    assert answer_text(conn, {"data": button_id(data)}) == "Set it"


# ---- channel mode (1b-8, #350): OpenClaw sends the model's answer; Core puts the buttons on it, and a press is the
# person's word the replay brings to the model ----
def test_in_channel_mode_the_offered_answers_go_on_the_sent_answer(setup):
    answers, _, _, _, conn, _ = setup
    answers.channel = True
    answers.offer(OWNER, 10, ["Set it", "At 22:00"])
    assert answers.attach(OWNER, 10, 4321) is True
    edit = conn.execute("SELECT method, chat_id, payload FROM outbound WHERE idempotency_key = ?",
                        (f"answers:{OWNER}:4321",)).fetchone()  # fmt: skip
    assert edit["method"] == "editMessageReplyMarkup"
    payload = json.loads(edit["payload"])
    assert payload["message_id"] == 4321
    labels = [button["text"] for row in payload["reply_markup"]["inline_keyboard"] for button in row]
    assert labels == ["Set it", "At 22:00"]
    keys = {row[0] for row in conn.execute("SELECT outbound_key FROM button_action")}
    assert keys == {f"answers:{OWNER}:4321"}
    assert answers.attach(OWNER, 10, 4322) is False  # once: a long answer's later parts get none


def test_in_channel_mode_nothing_is_attached_without_an_offer(setup):
    answers, _, _, _, conn, _ = setup
    answers.channel = True
    assert answers.attach(OWNER, 10, 4321) is False
    assert conn.execute("SELECT COUNT(*) FROM outbound").fetchone()[0] == 0


async def test_in_channel_mode_a_press_is_a_message_the_replay_takes_at_once(setup):
    answers, attachments, queue, journal, conn, _ = setup
    answers.channel = True
    attachments.channel = True
    answers.offer(OWNER, 10, ["Set it", "At 22:00"])
    answers.attach(OWNER, 10, 900)
    conn.execute("UPDATE outbound SET state = 'CONFIRMED', telegram_message_id = 900")  # as the send loop confirms
    # an edit: by the message it edited (Outbox._unbutton)
    markup = json.loads(conn.execute("SELECT payload FROM outbound").fetchone()[0])["reply_markup"]
    extra = type("Extra", (), {"markup": markup})
    await attachments.press(press(journal, extra, 1), update_id=77)
    row = conn.execute("SELECT * FROM host_message WHERE source_update_id = 77").fetchone()
    assert row["kind"] == "text"
    assert row["spooled_at"] is not None
    assert row["spooled_at"] <= queue.clock() - 15  # no spool grace to wait out
    assert row["forwarded"] == 0
    retired = conn.execute(
        "SELECT payload FROM outbound WHERE idempotency_key LIKE ? ORDER BY id DESC",
        (f"retired:answers:{OWNER}:900|%",),
    ).fetchone()
    assert retired is not None  # greyed, the pressed one ticked
