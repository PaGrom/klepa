"""#815: a conversation the model's provider refuses is begun anew, and the message that failed gets its answer."""

import asyncio

import pytest

from helpers import MEMBER, topic_table
from klepa_core.host.repair import NO_USE_SECONDS, TRY_AFTER_SECONDS, Repairs, refusal_code
from klepa_core.host.replay import ENDED_GRACE_SECONDS, SPOOL_GRACE_SECONDS
from klepa_core.journal import message_of, thread_of
from test_replay import SESSION, facts, stand  # noqa: F401 (the fixture)

CODE = "string_above_max_length"


class Alerts:
    def __init__(self):
        self.raised = []

    def raise_(self, name, **fields):
        self.raised.append((name, fields))


@pytest.fixture
def repair(stand):  # noqa: F811
    """The stand with repairs, whose new beginning is `begun` and answers as `answers` says, else True."""
    stand.begun, stand.answers, stand.slept, stand.alerts = [], [], [], Alerts()

    async def begin(key):
        stand.begun.append(key)
        return stand.answers.pop(0) if stand.answers else True

    def session(row):
        return stand.turns.agents.person_key(
            int(row["chat_id"]), thread_of(message_of(stand.journal.get(row["source_update_id"])))
        )

    stand.session = session

    async def sleep(seconds):
        stand.slept.append(seconds)
        stand.clock.advance(seconds + 1)

    stand.repairs = Repairs(
        stand.conn, stand.turns, begin, stand.session, stand.events, alerts=stand.alerts, clock=stand.clock, sleep=sleep
    )
    stand.replay.repairing = stand.queue.held = stand.repairs.repairing
    return stand


async def over(repair):
    await asyncio.gather(*(task for _, task in repair.repairs.busy.values()))


async def test_the_refused_message_is_answered_from_a_conversation_begun_anew(repair):
    row = await repair.message("what is on today?")
    repair.run("run-1", row)
    assert repair.repairs.refused("run-1", CODE) is True
    repair.later(ENDED_GRACE_SECONDS)
    await repair.replay.tick()
    assert repair.calls == []  # not before the new beginning
    assert repair.replay.owes(repair.row()) is True  # and nobody is told it was lost
    await over(repair)
    assert repair.begun == [SESSION]
    assert repair.alerts.raised == [("host_conversation_begun_anew", {"reason": CODE})]
    await repair.replay.tick()
    assert [(call["message"], call["idempotencyKey"]) for call in repair.calls] == [
        ("what is on today?", f"replay-{row}")
    ]


async def test_a_message_core_ran_itself_is_run_a_second_time_under_a_key_of_its_own(repair):
    """The gateway remembers the first run's key, and would run nothing for it."""
    row = await repair.message("yes, please")
    repair.conn.execute("UPDATE host_message SET replayed_at = 1 WHERE id = ?", (row,))
    repair.run(f"replay-{row}", row)
    assert repair.repairs.refused(f"replay-{row}", CODE) is True
    await over(repair)
    repair.later(ENDED_GRACE_SECONDS)
    await repair.replay.tick()
    assert [call["idempotencyKey"] for call in repair.calls] == [f"replay-{row}-again"]
    assert repair.repairs.refused(f"replay-{row}-again", CODE) is False  # and never a third time


async def test_messages_refused_while_it_begins_anew_or_just_before_are_answered_too_with_one_beginning(repair):
    first, second, third = [await repair.message(f"m{n}", message_id=10 + n) for n in range(3)]
    for n, row in enumerate((first, second, third)):
        repair.run(f"run-{n}", row)
    assert repair.repairs.refused("run-0", CODE) is True
    assert repair.repairs.refused("run-1", CODE) is True
    await over(repair)
    repair.later(ENDED_GRACE_SECONDS)
    assert repair.repairs.refused("run-2", CODE) is True  # it ran in the old conversation, and its end came late
    assert repair.begun == [SESSION]


async def refused_again(repair, run, row):
    repair.later(ENDED_GRACE_SECONDS)
    repair.run(run, row)
    again = repair.repairs.refused(run, CODE)
    await over(repair)
    return again


async def test_a_message_that_is_itself_refused_does_not_stay_in_the_conversation(repair):
    """The review's I3: run again, it stood in the new history, and every later message failed for hours."""
    row = await repair.message("look at this")
    assert await refused_again(repair, "run-1", row) is True
    assert await refused_again(repair, f"replay-{row}", row) is False  # its person reads the words of failure
    assert len(repair.begun) == 2  # and the history is freed of it
    assert repair.alerts.raised == [("host_conversation_begun_anew", {"reason": CODE})]  # its failure has its own
    repair.later(1)
    later = await repair.message("and now?", message_id=11)
    repair.run("run-2", later)
    repair.repairs.worked("run-2")
    assert await refused_again(repair, "run-3", later) is True  # an answer since: a new fault, and a new beginning


async def test_a_refused_message_sent_once_more_does_not_break_the_conversation(repair):
    """The second review's R1: the words of failure invite to ask again; then harmless messages failed for an hour."""
    row = await repair.message("look at this")
    assert await refused_again(repair, "run-1", row) is True
    assert await refused_again(repair, f"replay-{row}", row) is False
    for n in range(4):
        same = await repair.message("look at this", message_id=20 + n)
        assert await refused_again(repair, f"same-{n}", same) is False
        assert len(repair.begun) == 3 + n  # each time the history is freed of it
    assert len(repair.alerts.raised) == 1


async def test_what_every_request_carries_costs_one_conversation_and_not_everybodys(repair):
    row = await repair.message("hello")
    for n, again in enumerate((True, False, False)):  # refused without the message too
        assert await refused_again(repair, f"run-{n}", row) is again
    begun = len(repair.begun)
    repair.conn.execute("UPDATE host_message SET chat_id = 333333 WHERE id = ?", (row,))  # somebody else's
    for n in range(6):  # a message now and then does not put the end of the hour off
        repair.later(500)
        assert await refused_again(repair, f"other-{n}", row) is False
    assert len(repair.begun) == begun
    repair.later(NO_USE_SECONDS - 6 * 500)
    assert await refused_again(repair, "other-9", row) is True


async def test_somebodys_answer_shows_that_requests_are_taken(repair):
    row = await repair.message("hello")
    for n in range(3):
        await refused_again(repair, f"run-{n}", row)
    fine = await repair.message("fine", message_id=30)
    repair.conn.execute("UPDATE host_message SET chat_id = 333333 WHERE id = ?", (fine,))
    repair.run("fine-1", fine)
    repair.repairs.worked("fine-1")
    assert await refused_again(repair, "fine-2", fine) is True


async def test_a_second_run_that_is_refused_first_frees_the_history_and_promises_nothing(repair):
    """Its first run died with the gateway: there is no third."""
    row = await repair.message("hello")
    assert await refused_again(repair, f"replay-{row}-again", row) is False
    assert (len(repair.begun), repair.alerts.raised) == (1, [])


async def test_two_topics_of_a_chat_are_two_conversations(repair):
    topic_table(repair.journal.conn, (MEMBER, "chat", 77))
    chat, topic = await repair.message("one"), await repair.message("two", message_id=11, thread_id="77")
    assert await refused_again(repair, "run-1", chat) is True
    assert await refused_again(repair, "run-2", topic) is True
    assert repair.begun == [SESSION, f"{SESSION}:thread:{MEMBER}:77"]


async def test_asked_twice_of_a_run_it_says_the_same(repair):
    """Each registration of the plugin may ask."""
    row = await repair.message("hello")
    repair.run("run-1", row)
    assert [repair.repairs.refused("run-1", CODE) for _ in range(2)] == [True, True]
    await over(repair)
    repair.later(ENDED_GRACE_SECONDS)
    repair.run(f"replay-{row}", row)
    assert [repair.repairs.refused(f"replay-{row}", CODE) for _ in range(2)] == [False, False]
    await over(repair)


async def test_nothing_of_the_chat_is_started_while_it_begins_anew(repair):
    """The review's I2: the reset ends a run started meanwhile, and its message was told lost."""
    row = await repair.message("hello")
    repair.run("run-1", row)
    assert repair.repairs.refused("run-1", CODE) is True
    assert await repair.intake.dispatch(facts("one more", message_id=11)) is True  # kept: OpenClaw runs no turn
    assert await repair.replay.press(5011) is False  # as a pressed quick answer comes
    assert repair.calls == []
    await over(repair)
    repair.later(SPOOL_GRACE_SECONDS)
    await repair.replay.tick()
    repair.turns.replied(f"replay-{row}", True)
    repair.conn.execute("UPDATE host_message SET answered_at = 1 WHERE id = ?", (row,))
    repair.later(SPOOL_GRACE_SECONDS)  # the next one behind it, in order
    await repair.replay.tick()
    assert [call["idempotencyKey"] for call in repair.calls] == [f"replay-{row}", f"replay-{int(repair.row(11)['id'])}"]


async def test_a_beginning_that_fails_is_tried_again_and_then_given_up(repair):
    row = await repair.message("hello")
    repair.run("run-1", row)
    repair.answers = [False, False, True]
    assert repair.repairs.refused("run-1", CODE) is True
    await over(repair)
    assert repair.slept == list(TRY_AFTER_SECONDS)
    assert repair.alerts.raised != []
    repair.later(NO_USE_SECONDS)
    repair.alerts.raised, repair.answers = [], [False] * 3
    repair.run("run-2", row)
    assert repair.repairs.refused("run-2", CODE) is True
    await over(repair)
    assert repair.alerts.raised == []  # nothing was begun anew
    repair.run(f"replay-{row}", row)
    assert repair.repairs.refused(f"replay-{row}", CODE) is False  # its person reads the words of failure
    await over(repair)
    assert repair.repairs.repairing(MEMBER) is False


@pytest.mark.parametrize("code", ["unsupported_parameter", "model_not_available", "invalid_function_parameters"])
async def test_what_no_conversation_mends_begins_none_anew(repair, code):
    row = await repair.message("hello")
    repair.run("run-1", row)
    assert repair.repairs.refused("run-1", code) is False
    assert repair.begun == []


async def test_a_job_and_an_unknown_run_are_nobodys_message(repair):
    row = await repair.message("hello")
    repair.conn.execute("UPDATE host_message SET kind = 'reading' WHERE id = ?", (row,))
    repair.run("job-1", row)
    assert [repair.repairs.refused(run, CODE) for run in ("job-1", "run-9")] == [False, False]


def test_the_code_is_a_word_of_the_providers_and_never_a_text():
    assert refusal_code(CODE) == CODE
    assert {refusal_code(value) for value in (None, 5, "", "a text of theirs", "x" * 65)} == {"invalid_request"}
