"""Quick answers (the owner, 2026-12-04): buttons under Klepa's question that can be answered in a word. A press is the
person's own message with that text; their own words take the buttons away."""

import json
import re

import pytest

from helpers import MEMBER, OWNER, Clock, host_peers, issue_waiting, told
from klepa_core.buttons import button_id
from klepa_core.events import EventLog
from klepa_core.gatekeeper.attachments import Attachments
from klepa_core.gatekeeper.intake import Classified
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.host.answers import OFFER_SECONDS, QuickAnswers, answer_text
from klepa_core.host.messages import OwnMessages
from klepa_core.host.queue import HostQueue
from klepa_core.host.tools import ToolRefused
from klepa_core.processing.jobs import Jobs
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture)


@pytest.fixture
def setup(core_db):
    cfg, conn, journal = core_db
    clock = Clock()
    events = EventLog(conn)
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers(), clock=clock)
    outbox = Outbox(conn, None, events, clock=clock)
    attachments = Attachments(
        conn, queue, outbox, cfg.locale, events, jobs=Jobs(conn, events, clock=clock), clock=clock
    )
    answers = QuickAnswers(conn, outbox, queue, clock=clock)
    attachments.answers = answers
    queue.answered = answers.withdraw
    return answers, attachments, queue, journal, conn


def offered(answers, conn, labels, *, chat=OWNER, reply_to=10, telegram_id=900):
    """The model offered answers in its turn for the person's message; OpenClaw sent its answer, and Core put the
    buttons on it. Their markup."""
    answers.offer(chat, reply_to, labels)
    assert answers.attach(chat, reply_to, telegram_id)
    row = conn.execute("SELECT id, payload FROM outbound WHERE idempotency_key = ?",
                       (f"answers:{chat}:{telegram_id}",)).fetchone()  # fmt: skip
    conn.execute(
        "UPDATE outbound SET state = 'CONFIRMED', telegram_message_id = ? WHERE id = ?", (telegram_id, row["id"])
    )
    return json.loads(row["payload"])["reply_markup"]


def press(journal, extra, index, *, update_id=77, chat=OWNER, message_id=900):
    data = [button for row in extra["inline_keyboard"] for button in row][index]["callback_data"]
    journal.append_batch(
        [{"update_id": update_id, "callback_query": {"id": "cb", "data": data, "from": {"id": chat},
                                                    "message": {"message_id": message_id, "chat": {"id": chat}}}}],
        "t",
    )  # fmt: skip
    row_id = button_id(data)  # as intake reads it
    return Classified("press", chat_id=chat, from_id=chat, message_id=message_id, callback_id="cb", data=row_id)


async def test_a_press_is_the_persons_own_message_with_its_text(setup):
    answers, attachments, queue, journal, conn = setup
    extra = offered(answers, conn, ["Set it", "At 22:00"])
    await attachments.press(press(journal, extra, 1), update_id=77)
    assert told(conn) == []
    [served] = issue_waiting(queue)
    assert served["text"] == "At 22:00"
    assert served["from"]["first_name"] == "Owner"
    # the buttons stay, disabled, and the one pressed is marked (the owner, 2026-12-04)
    answered = conn.execute(
        "SELECT method, payload FROM outbound WHERE idempotency_key LIKE 'retired:answers:%' ORDER BY id DESC"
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


def test_a_cancel_or_unknown_press_is_no_answer(setup):
    _, attachments, _, _, _ = setup
    assert not attachments.is_answer(Classified("press", chat_id=OWNER, callback_id="cb", data="z" * 32))


async def test_long_answers_go_one_to_a_row_and_stay_so_when_answered(setup):
    """The owner's test (2026-12-04): three in a row cut a long answer short on the phone."""
    answers, attachments, _, journal, conn = setup
    extra = offered(answers, conn, ["Yes, at 23:30", "At 22:00", "The morning will do"])
    rows = extra["inline_keyboard"]
    assert [[button["text"] for button in row] for row in rows] == [
        ["Yes, at 23:30"],
        ["At 22:00"],
        ["The morning will do"],
    ]
    await attachments.press(press(journal, extra, 2), update_id=77)
    answered = conn.execute(
        "SELECT payload FROM outbound WHERE idempotency_key LIKE 'retired:answers:%' ORDER BY id DESC"
    ).fetchone()
    marked = json.loads(answered["payload"])["reply_markup"]["inline_keyboard"]
    assert [[button["text"] for button in row] for row in marked] == [
        ["Yes, at 23:30"],
        ["At 22:00"],
        ["✓ The morning will do"],
    ]


def test_short_answers_share_a_row(setup):
    answers, _, _, _, conn = setup
    extra = offered(answers, conn, ["At 23:30", "At 22:00", "No"])
    assert len(extra["inline_keyboard"]) == 1


async def test_a_message_takes_one_press_only(setup):
    answers, attachments, queue, journal, conn = setup
    extra = offered(answers, conn, ["Set it", "At 22:00"])
    await attachments.press(press(journal, extra, 0), update_id=77)
    await attachments.press(press(journal, extra, 1, update_id=78), update_id=78)
    assert told(conn) == []  # the second of two quick taps is told nothing (#377)
    assert len(issue_waiting(queue)) == 1


async def test_another_persons_press_is_nothing(setup):
    answers, attachments, queue, journal, conn = setup
    extra = offered(answers, conn, ["Yes"])
    await attachments.press(press(journal, extra, 0, chat=MEMBER), update_id=77)
    assert told(conn) == ["This button no longer works."]
    assert issue_waiting(queue) == []


def test_the_persons_own_words_disable_the_buttons(setup):
    answers, _, queue, journal, conn = setup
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
        "SELECT method, payload FROM outbound WHERE idempotency_key LIKE 'retired:answers:%' ORDER BY id DESC"
    ).fetchone()
    assert answered["method"] == "editMessageReplyMarkup"
    assert json.loads(answered["payload"])["reply_markup"] == {
        "inline_keyboard": [[{"text": "Yes", "disabled": {}}, {"text": "No", "disabled": {}}]]
    }
    assert conn.execute("SELECT COUNT(*) FROM button_action WHERE used_at IS NULL").fetchone()[0] == 0


async def test_core_tells_a_pressed_answer_from_what_was_typed(setup):
    """#890: an address on a button is one the person confirmed, though the model wrote it."""
    answers, attachments, _, journal, conn = setup
    messages = OwnMessages(conn, journal)
    extra = offered(answers, conn, ["ann@example.org", "No"])
    await attachments.press(press(journal, extra, 0), update_id=77)
    [(message_id,)] = conn.execute("SELECT message_id FROM host_message").fetchall()
    assert messages.chosen(OWNER, message_id, OWNER) == "ann@example.org"
    assert messages.text(OWNER, message_id, OWNER, strict=True) is None
    assert messages.chosen(OWNER, message_id, MEMBER) is None
    assert messages.chosen(OWNER, 11, OWNER) is None


def test_the_model_offers_answers_through_its_tool(mem):  # noqa: F811
    box = mem[0]
    box.answers = QuickAnswers(box.conn, box.outbox, None)
    turn(mem, OWNER, "run-1", "remind me at 23:30", 10)
    assert call(mem, "offer_answers", {"answers": ["Set it"]})["status"] == "offered"
    assert box.answers.attach(OWNER, 10, 900)
    markup = json.loads(box.conn.execute("SELECT payload FROM outbound").fetchone()[0])["reply_markup"]
    assert [button["text"] for button in markup["inline_keyboard"][0]] == ["Set it"]


def test_the_model_takes_its_buttons_back(mem):  # noqa: F811
    """#789: offered in one step with a change that Core then refused, they do not fit the answer any more."""
    box = mem[0]
    box.answers = QuickAnswers(box.conn, box.outbox, None)
    turn(mem, OWNER, "run-1", "remind me at 23:30", 10)
    assert "[] for none" in call(mem, "offer_answers", {"answers": ["Set it"]})["say"]
    assert call(mem, "offer_answers", {"answers": []}) == {"status": "taken back"}
    assert call(mem, "offer_answers", {"answers": []}) == {"status": "taken back"}  # none there: nothing to say
    assert not box.answers.attach(OWNER, 10, 900)
    call(mem, "offer_answers", {"answers": ["Yes", "No"]})
    box.answers.take_back(OWNER, 10, "replay-1")  # another run of the message: these are not its own
    assert box.answers.attach(OWNER, 10, 901)


def test_a_replay_that_offers_the_same_answers_gets_its_buttons(mem):  # noqa: F811
    """The first run's answer never left: what its run offered does not go on the replay's, so the replay's own must."""
    box = mem[0]
    box.answers = QuickAnswers(box.conn, box.outbox, None)
    turn(mem, OWNER, "run-1", "remind me at 23:30", 10)
    call(mem, "offer_answers", {"answers": ["Yes", "No"]})
    box.conn.execute(
        "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at, host_message_id, registered_at, "
        "expires_at) SELECT 'replay-1', boot_id, chat_id, sender_id, prompt_built_at + 9, host_message_id, "
        "registered_at + 9, expires_at + 9 FROM host_run WHERE run_id = 'run-1'"
    )
    assert call(mem, "offer_answers", {"answers": ["Yes", "No"]}, "replay-1")["status"] == "offered"
    assert box.answers.answered_by(OWNER, 10, "replay-1", 900)


@pytest.mark.parametrize("labels", [["a", "b", "c", "d"], ["x" * 31], [" "]])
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
    answers, _, _, _, conn = setup
    extra = offered(answers, conn, ["Set it"])
    data = extra["inline_keyboard"][0][0]["callback_data"]
    assert re.fullmatch(r"klepa:[0-9a-f]{32}", data)
    assert answer_text(conn, {"data": data}) == "Set it"
    assert answer_text(conn, {"data": button_id(data)}) == "Set it"


# ---- channel mode (1b-8, #350): OpenClaw sends the model's answer; Core puts the buttons on it, and a press is the
# person's word the replay brings to the model ----
def test_the_offered_answers_go_on_the_sent_answer(setup):
    answers, _, _, _, conn = setup
    answers.offer(OWNER, 10, ["Set it", "At 22:00"])
    assert answers.attach(OWNER, 10, None) is False  # a send whose id is not known keeps them for the next part (#548)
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
    assert answers.attach(OWNER, 10, 4322) is False  # once


def test_an_offer_goes_only_on_the_answer_of_the_run_that_made_it(setup):
    """#383: the first run's answer never left; the replay answers the same message and offers nothing."""
    answers = setup[0]
    answers.offer(OWNER, 10, ["Set it", "At 22:00"], "run-1")
    assert answers.answered_by(OWNER, 10, "replay-7", 4321) is False
    answers.offer(OWNER, 10, ["Tonight"], "replay-7")
    assert answers.answered_by(OWNER, 10, "run-1", 4320) is False  # the first one's answer, told of late
    assert answers.answered_by(OWNER, 10, "replay-7", 4322) is True


@pytest.mark.parametrize(
    "other",
    [
        None,
        "a live turn",
        "a turn whose answer is not told of yet",
        "a turn answered meanwhile",
        "a turn before",
        "a reading",
    ],
)
def test_the_buttons_of_a_long_answer_go_on_its_last_message(setup, monkeypatch, other):
    """#383: OpenClaw names the first. Not when another turn of the chat may have sent the last one."""
    answers, _, _, _, conn = setup
    asked = []
    answers.sent_after = lambda chat, first: asked.append((chat, first)) or 4323
    if other is not None:
        now = answers.clock()
        ago = now - 1
        monkeypatch.setattr(answers, "clock", lambda: now)
        ended, sent = {"a live turn": (None, None), "a reading": (None, None),
                       "a turn whose answer is not told of yet": (now + 1, None),
                       "a turn answered meanwhile": (ago, now + 1)}.get(other, (ago, ago))  # fmt: skip
        conn.execute(
            "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, registered_at, expires_at, ended_at, "
            "reply_sent_at) VALUES (?, 'b', ?, ?, ?, ?, ?, ?)",
            ("job-3" if other == "a reading" else "other", OWNER, OWNER, ago, now + 600, ended, sent),
        )
    answers.offer(OWNER, 10, ["Set it"], "run-1")
    now = answers.clock()
    monkeypatch.setattr(answers, "clock", lambda: now + 300)  # the report comes late
    assert answers.answered_by(OWNER, 10, "run-1", 4321, in_parts=True) is True
    last = other in (None, "a turn before", "a reading")
    keys = [row[0] for row in conn.execute("SELECT idempotency_key FROM outbound")]
    assert keys == [f"answers:{OWNER}:{4323 if last else 4321}"]
    assert asked == ([(OWNER, 4321)] if last else [])


def test_a_short_answer_is_its_own_last_message_and_so_is_one_whose_parts_are_not_known(setup):
    answers, _, _, _, conn = setup
    answers.offer(OWNER, 10, ["Set it"], "run-1")
    assert answers.answered_by(OWNER, 10, "run-1", 4321, in_parts=True) is True  # none was found behind it
    answers.sent_after = lambda chat, first: 4400
    answers.offer(OWNER, 11, ["Set it"], "run-2")
    assert answers.answered_by(OWNER, 11, "run-2", 4330) is True
    keys = [row[0] for row in conn.execute("SELECT idempotency_key FROM outbound ORDER BY id")]
    assert keys == [f"answers:{OWNER}:4321", f"answers:{OWNER}:4330"]


def test_an_offer_whose_answer_came_too_late_is_dropped(setup, monkeypatch):
    answers, _, queue, _, _ = setup
    now = [queue.clock()]
    monkeypatch.setattr(answers, "clock", lambda: now[0])
    answers.offer(OWNER, 10, ["Set it"], "run-1")
    now[0] += OFFER_SECONDS + 1
    assert answers.answered_by(OWNER, 10, "run-1", 4321) is False


def test_nothing_is_attached_without_an_offer(setup):
    answers, _, _, _, conn = setup
    assert answers.attach(OWNER, 10, 4321) is False
    assert conn.execute("SELECT COUNT(*) FROM outbound").fetchone()[0] == 0


async def test_a_press_is_a_message_the_replay_takes_at_once(setup):
    answers, attachments, queue, journal, conn = setup
    answers.offer(OWNER, 10, ["Set it", "At 22:00"])
    answers.attach(OWNER, 10, 900)
    conn.execute("UPDATE outbound SET state = 'CONFIRMED', telegram_message_id = 900")  # as the send loop confirms
    # an edit: by the message it edited (Outbox._unbutton)
    markup = json.loads(conn.execute("SELECT payload FROM outbound").fetchone()[0])["reply_markup"]
    await attachments.press(press(journal, markup, 1), update_id=77)
    row = conn.execute("SELECT * FROM host_message WHERE source_update_id = 77").fetchone()
    assert row["kind"] == "text"
    assert row["message_id"] > 10  # later than the message whose turn asked: a press is the night's yes too (#409)
    assert row["spooled_at"] is not None
    assert row["spooled_at"] <= queue.clock() - 15  # no spool grace to wait out
    assert row["forwarded"] == 0
    retired = conn.execute(
        "SELECT payload FROM outbound WHERE idempotency_key LIKE ? ORDER BY id DESC",
        (f"retired:answers:{OWNER}:900|%",),
    ).fetchone()
    assert retired is not None  # greyed, the pressed one ticked
