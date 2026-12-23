"""A refused conversation (#815) and a forgotten thing (#627) both begin a talk anew, and hold its chat meanwhile: never
at once, no message answered while either is under way, and none held for ever."""

import asyncio

import pytest

import test_file_turns
import test_replay
from helpers import MEMBER
from klepa_core.host.forgetreset import AFTER_FAILURE_SECONDS, QUIET_SECONDS
from klepa_core.host.repair import Repairs
from klepa_core.host.replay import ENDED_GRACE_SECONDS, SPOOL_GRACE_SECONDS
from klepa_core.host.sessions import Begun
from test_forget_reset import MINE, joined, replay_of, returned, said, talk  # noqa: F401 (the fixture)

CODE = "string_above_max_length"


def repaired(made, stand, replay):
    """Repairs beside the forget's resets, as `app._repairs` and `app._restore_forget` join them. `made.begun`: what was
    called for by then, at each new beginning; `made.how`: what the next ones answer, else "reset"."""
    made.begun, made.how, made.replay = [], [], replay

    async def begin(key):
        made.begun.append(list(said(made)))
        how = made.how.pop(0) if made.how else "reset"
        if how == "raises":
            raise RuntimeError("the gateway went away")
        return Begun(how, (key,) if how == "reset" else ())

    async def sleep(seconds):
        await asyncio.sleep(0)

    made.repairs = Repairs(
        made.conn, made.turns, stand.reset.repaired(begin), lambda row: MINE, made.events, clock=made.clock, sleep=sleep
    )
    replay.repairing = made.repairs.repairing
    stand.reset.told = made.repairs.begun_anew
    made.queue.held = lambda chat: chat is not None and (stand.reset.holds(chat) or made.repairs.repairing(chat))


async def over(made):
    await asyncio.gather(*(task for _, task in made.repairs.busy.values()))


async def ticks(made, count=6):
    for _ in range(count):
        made.later(SPOOL_GRACE_SECONDS)
        await made.replay.tick()
        for row in made.conn.execute("SELECT id FROM host_message WHERE replayed_at IS NOT NULL").fetchall():
            made.turns.replied(f"replay-{row['id']}", True)
            made.conn.execute("UPDATE host_message SET answered_at = 1 WHERE id = ?", (row["id"],))


async def test_what_a_forget_keeps_is_not_answered_when_a_repair_is_over(talk):  # noqa: F811
    """The member was away: nothing of theirs is served before the old talk is gone, whatever mends it meanwhile."""
    made, stand = talk
    row = await made.message("the old one")
    returned(made, stand)
    repaired(made, stand, made.replay)
    made.run("run-1", row)
    assert made.repairs.refused("run-1", CODE) is True
    await over(made)
    assert await made.intake.dispatch(test_replay.facts("one more", message_id=11)) is True
    await ticks(made)
    assert (len(made.begun), said(made)) == (1, [])
    await stand.reset.tick()
    await ticks(made)
    assert sorted(said(made)) == ["one more", "the old one"]  # each once
    assert not made.queue.held(MEMBER)


async def test_a_forgets_reset_and_a_repairs_never_overlap_and_nothing_runs_between_them(talk):  # noqa: F811
    """Let go by the forget, a message would be started, and the repair's reset right after it would end its turn."""
    made, stand = talk
    row = await made.message("the old one")
    returned(made, stand)
    repaired(made, stand, made.replay)
    made.run("run-1", row)
    await made.intake.dispatch(test_replay.facts("one more", message_id=11))
    stand.pausing, stand.sessions = True, [MINE]
    forget = asyncio.create_task(stand.reset.tick())
    await stand.asked.wait()
    assert stand.resets == [MINE]
    assert made.repairs.refused("run-1", CODE) is True
    for _ in range(20):
        await asyncio.sleep(0)
    assert made.begun == []  # it waits for the forget's
    stand.go_on.set()
    await forget
    await over(made)
    assert made.begun == [[]]
    assert not made.queue.held(MEMBER)
    await ticks(made)
    assert sorted(said(made)) == ["one more", "the old one"]


async def test_a_refusal_told_late_does_not_begin_the_emptied_talk_anew_once_more(talk):  # noqa: F811
    """Its run was of the talk the forget put away. A second reset would end the turn that runs in the new one."""
    made, stand = talk
    row = await made.message("the old one")
    returned(made, stand)
    repaired(made, stand, made.replay)
    made.run("run-1", row)
    made.later(1)
    await made.intake.dispatch(test_replay.facts("one more", message_id=11))
    await stand.reset.tick()
    assert said(made) == ["one more"]  # it runs in the new talk
    assert made.repairs.refused("run-1", CODE) is True  # and the old one is answered there too
    await over(made)
    assert made.begun == []
    await ticks(made)
    assert said(made) == ["one more", "the old one"]
    later = await made.message("and now?", message_id=12)
    made.run("run-2", later)
    assert made.repairs.refused("run-2", CODE) is True  # a refusal of the new talk is a new fault
    await over(made)
    assert len(made.begun) == 1


async def test_a_repairs_own_reset_forgives_no_refusal(talk):  # noqa: F811
    """Refused by the new talk too, the message itself is at fault: no third turn, and its person reads so."""
    made, stand = talk
    repaired(made, stand, made.replay)
    row = await made.message("look at this")
    for run, again in (("run-1", True), (f"replay-{row}", False)):
        made.later(ENDED_GRACE_SECONDS)
        made.run(run, row)
        assert made.repairs.refused(run, CODE) is again
        await over(made)
    assert len(made.begun) == 2


async def test_what_a_forget_still_owes_the_chat_stays_owed_after_a_repair(talk):  # noqa: F811
    """A repair begins one session anew, and the forget means the chat's every one."""
    made, stand = talk
    repaired(made, stand, made.replay)
    stand.cleaned()
    row = await made.message("hello")
    made.run("run-1", row)
    assert made.repairs.refused("run-1", CODE) is True
    await over(made)
    assert stand.rows()["m2"] == ("cleaned", False)
    await ticks(made)
    made.later(2 * QUIET_SECONDS)
    await stand.reset.tick()
    assert stand.resets == [MINE]
    assert stand.rows()["m2"][1] is True


@pytest.mark.parametrize("how", ["failed", "raises"])
async def test_a_repair_that_does_not_come_about_holds_nobody_for_long(talk, how):  # noqa: F811
    made, stand = talk
    repaired(made, stand, made.replay)
    made.how = [how] * 3
    row = await made.message("hello")
    made.run("run-1", row)
    assert made.repairs.refused("run-1", CODE) is True
    await over(made)
    assert made.queue.held(MEMBER)  # the gateway may be at it all the same
    made.later(max(AFTER_FAILURE_SECONDS, ENDED_GRACE_SECONDS))
    assert not made.queue.held(MEMBER)
    await ticks(made, 2)
    assert said(made) == ["hello"]
    assert stand.reset.lock.locked() is False


async def test_a_file_waits_for_a_repair_too_and_its_turn_comes_after(core_db, tmp_path):
    made = test_file_turns.Stand(core_db, tmp_path)
    stand = joined(made, tmp_path)
    repaired(made, stand, replay_of(made))
    made.files.release, stand.release = made.replay.press, made.replay.release
    gate = asyncio.Event()
    made.repairs.sleep = lambda seconds: gate.wait()
    await made.text("hello", message_id=9)
    row = made.conn.execute("SELECT id FROM host_message WHERE message_id = 9").fetchone()[0]
    made.turns.preregister("run-1", made.boot, row)
    assert made.repairs.refused("run-1", CODE) is True
    await made.photo()
    await made.files.tick()
    assert made.calls == []
    gate.set()
    await over(made)
    await made.files.tick()
    assert ["the gas meter" in call["message"] for call in made.calls] == [True]


async def test_nothing_of_a_chat_held_for_long_is_told_lost(core_db, tmp_path):
    """The member was away, and the gateway takes no reset: the file loop starts the batch once more after the hold."""
    made = test_file_turns.Stand(core_db, tmp_path)
    stand = joined(made, tmp_path)
    repaired(made, stand, replay_of(made))
    made.ledger.owes, made.ledger.gone = made.replay.owes, made.replay.gone
    row = await made.photo()
    await made.files.tick()
    made.turns.ended(f"replay-{row}")
    held = [True]
    made.queue.held = lambda chat: chat is not None and held[0]
    lost = 0
    for _ in range(150):
        made.later(5)
        await made.files.tick()
        await made.replay.tick()
        lost += made.ledger.sweep()
    assert (lost, len(made.calls)) == (0, 1)
    held[0] = False
    made.later(5)
    await made.files.tick()
    assert len(made.calls) == 2


async def test_what_a_forget_let_go_is_answered_when_the_first_of_it_is_refused(talk):  # noqa: F811
    """A forget starts all that waited, one behind another: the repair's reset cuts the second off."""
    made, stand = talk
    returned(made, stand)
    repaired(made, stand, made.replay)
    await made.intake.dispatch(test_replay.facts("one", message_id=10))
    await made.intake.dispatch(test_replay.facts("two", message_id=11))
    await stand.reset.tick()
    assert said(made) == ["one", "two"]
    first, second = (int(made.row(number)["id"]) for number in (10, 11))
    made.later(1)
    assert made.repairs.refused(f"replay-{first}", CODE) is True
    await over(made)
    for _ in range(4):
        made.later(SPOOL_GRACE_SECONDS)
        await made.replay.tick()
        made.turns.replied(f"replay-{first}-again", True)
        made.conn.execute("UPDATE host_message SET answered_at = 1 WHERE id = ?", (first,))
    keys = [call["idempotencyKey"] for call in made.calls]
    assert keys[2:] == [f"replay-{first}-again", f"replay-{second}-again"]
