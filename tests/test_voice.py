"""Reminders in the model's words (2026-12-18): the voice starts a turn per message as a reminder fires, apart from the
reader's queue, and Core's template goes when the turn cannot start, ends without words, or takes too long."""

import asyncio
import json
from datetime import time

import pytest

from helpers import OWNER, Clock, host_peers, reader_of
from klepa_core.events import EventLog
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.host.queue import HostQueue
from klepa_core.host.turns import say_key
from klepa_core.host.voice import LAUNCHES_AT_ONCE, SESSION_GRACE_SECONDS, ReminderVoice
from klepa_core.recurrence import Rule
from klepa_core.reminders import WORDS_SECONDS, Reminders
from test_reminders import ZONE, at, make, sent


class Launch:
    def __init__(self, ok=True):
        self.ok, self.launched = ok, []

    async def __call__(self, message):
        self.launched.append(message)
        return self.ok


class Sessions:
    def __init__(self):
        self.deleted, self.ok = [], True

    async def __call__(self, key):
        self.deleted.append(key)
        return self.ok


@pytest.fixture
def voice(core_db):
    cfg, conn, journal = core_db
    clock = Clock()
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers(), clock=clock)
    outbox = Outbox(conn, None, EventLog(conn), clock=clock)
    members = {member.person_id: member for member in cfg.members}
    reminders = Reminders(conn, outbox, cfg.locale, members, ZONE, (time(23), time(8)), True, EventLog(conn),
                          clock=clock)  # fmt: skip
    launch, sessions, running = Launch(), Sessions(), [True]
    voice = ReminderVoice(conn, queue, reminders, launch, sessions, lambda: running[0], EventLog(conn), clock=clock)
    queue.reminder_text = reminders.words_text
    reminders.words, reminders.words_wake = True, voice.wake.set
    return voice, reminders, conn, clock, launch, sessions, running, queue


def fired(reminders, clock, **kwargs):
    make(reminders, **kwargs)
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()


def test_a_firing_starts_a_turn_on_the_persons_reader_with_the_facts(voice):
    voice_, reminders, conn, clock, launch, _, _, queue = voice
    fired(reminders, clock, creator="member", recipients=("owner",))
    asyncio.run(voice_.step())
    row = conn.execute("SELECT * FROM reminder_words").fetchone()
    assert row["state"] == "running"
    assert launch.launched == [row["host_message_id"]]
    message = conn.execute("SELECT chat_id FROM host_message WHERE id = ?", (row["host_message_id"],)).fetchone()
    assert message[0] == reader_of("personal:owner")
    text = queue.background_text(row["host_message_id"])
    assert "pay the bill" in text
    assert "Set by: Member" in text
    assert "Owner" in text
    assert voice_.is_turn(row["host_message_id"])
    assert sent(conn) == []


def test_a_turn_that_cannot_start_sends_the_template_at_once(voice):
    voice_, reminders, conn, clock, launch, _, _, _ = voice
    launch.ok = False
    fired(reminders, clock)
    asyncio.run(voice_.step())
    assert [(chat, text) for chat, text, _ in sent(conn)] == [(OWNER, "Reminder: pay the bill")]


def test_a_stopped_host_sends_the_template_at_once(voice):
    voice_, reminders, conn, clock, launch, _, running, _ = voice
    running[0] = False
    fired(reminders, clock)
    asyncio.run(voice_.step())
    assert launch.launched == []
    assert len(sent(conn)) == 1


def test_a_turn_that_ends_without_words_sends_the_template(voice):
    voice_, reminders, conn, clock, _, _, _, _ = voice
    fired(reminders, clock)
    asyncio.run(voice_.step())
    message = conn.execute("SELECT host_message_id FROM reminder_words").fetchone()[0]
    voice_.on_end(message, True)
    assert len(sent(conn)) == 1
    voice_.on_end(message, False)  # once
    assert len(sent(conn)) == 1


def test_words_in_time_go_and_the_session_is_deleted_once_the_turn_is_over(voice):
    voice_, reminders, conn, clock, _, sessions, _, _ = voice
    fired(reminders, clock)
    asyncio.run(voice_.step())
    row = conn.execute("SELECT id, host_message_id FROM reminder_words").fetchone()
    reminders.say(row["id"], "Owner, the bill")
    asyncio.run(voice_.step())
    assert [text for _, text, _ in sent(conn)] == ["Owner, the bill"]
    assert sessions.deleted == []  # the turn still says its closing word: its session stays until it is over
    voice_.on_end(row["host_message_id"], True)
    asyncio.run(voice_.step())
    assert sessions.deleted == [say_key(row["host_message_id"])]
    asyncio.run(voice_.step())
    assert len(sessions.deleted) == 1


def test_a_turn_whose_end_never_came_has_its_session_deleted_later(voice):
    voice_, reminders, _, clock, _, sessions, _, _ = voice
    fired(reminders, clock)
    asyncio.run(voice_.step())
    clock.now += WORDS_SECONDS
    asyncio.run(voice_.step())  # the template went; the turn may still run
    assert sessions.deleted == []
    clock.now += SESSION_GRACE_SECONDS
    asyncio.run(voice_.step())
    assert len(sessions.deleted) == 1


def test_sessions_are_deleted_only_while_the_host_runs_and_a_failed_delete_waits(voice):
    voice_, reminders, conn, clock, _, sessions, running, _ = voice
    fired(reminders, clock)
    asyncio.run(voice_.step())
    message = conn.execute("SELECT host_message_id FROM reminder_words").fetchone()[0]
    voice_.on_end(message, True)  # the template went
    running[0] = False
    asyncio.run(voice_.step())
    assert sessions.deleted == []
    running[0] = True
    sessions.ok = False
    asyncio.run(voice_.step())
    asyncio.run(voice_.step())
    assert len(sessions.deleted) == 1  # not again at once
    clock.now += 2.1  # soon: the gateway puts the run away a moment after the turn's end (#803)
    asyncio.run(voice_.step())
    clock.now += 2.1
    asyncio.run(voice_.step())
    assert len(sessions.deleted) == 2  # then longer each time
    sessions.ok = True
    clock.now += 2.0
    asyncio.run(voice_.step())
    assert len(sessions.deleted) == 3
    asyncio.run(voice_.step())
    assert len(sessions.deleted) == 3


def test_a_slow_failed_delete_is_not_asked_again_at_once(voice):
    """The wait counts from the failure, or deletes of 30 s each would follow one another and make reminders late."""
    voice_, reminders, conn, clock, _, _, _, _ = voice
    fired(reminders, clock)
    asyncio.run(voice_.step())
    voice_.on_end(conn.execute("SELECT host_message_id FROM reminder_words").fetchone()[0], True)
    asked = []

    async def slow(key):
        asked.append(key)
        clock.now += 30
        return False

    voice_.delete_session = slow
    asyncio.run(voice_.step())
    asyncio.run(voice_.step())
    assert len(asked) == 1


def test_a_message_that_fails_holds_no_other(voice):
    voice_, reminders, conn, clock, launch, _, _, _ = voice
    fired(reminders, clock, recipients=("owner", "member"))
    reminders.members = {key: value for key, value in reminders.members.items() if key != "owner"}
    asyncio.run(voice_.step())
    assert [row[0] for row in conn.execute("SELECT state FROM reminder_words ORDER BY id")] == ["dropped", "running"]
    assert len(launch.launched) == 1


def test_a_message_no_longer_wanted_starts_no_turn(voice):
    voice_, reminders, conn, clock, launch, _, _, _ = voice
    created = make(reminders, rule=Rule("daily"))
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    reminders.cancel("owner", created.id)
    asyncio.run(voice_.step())
    assert launch.launched == []
    assert conn.execute("SELECT state FROM reminder_words").fetchone()[0] == "dropped"


def test_a_message_too_old_for_words_gets_the_template_without_a_turn(voice):
    voice_, reminders, conn, clock, launch, _, _, _ = voice
    fired(reminders, clock)
    clock.now += WORDS_SECONDS
    asyncio.run(voice_.step())
    assert launch.launched == []
    assert len(sent(conn)) == 1


def test_a_slow_turn_gives_way_to_the_template(voice):
    voice_, reminders, conn, clock, _, _, _, _ = voice
    fired(reminders, clock)
    asyncio.run(voice_.step())
    clock.now += WORDS_SECONDS
    asyncio.run(voice_.step())
    assert len(sent(conn)) == 1
    with pytest.raises(Exception, match="went already"):
        reminders.say(conn.execute("SELECT id FROM reminder_words").fetchone()[0], "late")


def test_a_restart_sends_the_template_for_a_turn_it_cut(voice):
    voice_, reminders, conn, clock, _, _, _, _ = voice
    fired(reminders, clock)
    asyncio.run(voice_.step())
    voice_.recover()
    assert len(sent(conn)) == 1
    assert json.loads(conn.execute("SELECT facts FROM reminder_words").fetchone()[0])["to"] == "Owner"


def test_a_reminders_words_run_and_end_on_the_recipients_agent(voice):
    """#494: the voice's turn runs on the recipient's own agent, and that session is the one deleted."""
    from klepa_core.host.agents import Agents
    from klepa_core.host.turns import TurnRegistry

    voice_, reminders, conn, clock, _, sessions, _, queue = voice
    fired(reminders, clock)
    asyncio.run(voice_.step())
    row = conn.execute("SELECT id, host_message_id, person_id FROM reminder_words").fetchone()
    turns = TurnRegistry(conn, queue, clock=clock, agents=Agents(by_person={row["person_id"]: "m2"}))
    voice_.key = turns.say_key
    assert turns.say_key(row["host_message_id"]) == f"agent:m2:klepa-say:{row['host_message_id']}"
    reminders.say(row["id"], "Owner, the bill")
    voice_.on_end(row["host_message_id"], True)
    asyncio.run(voice_.step())
    asyncio.run(voice_.step())
    assert sessions.deleted == [f"agent:m2:klepa-say:{row['host_message_id']}"]


def test_a_stopped_host_waits_for_no_launch(voice):
    """#440: behind four launches that hang, the template of a message that starts no turn still goes at once."""
    voice_, reminders, conn, clock, _, _, running, _ = voice
    fired(reminders, clock)
    running[0] = False

    async def busy():
        for _ in range(LAUNCHES_AT_ONCE):
            await voice_._launching.acquire()
        await asyncio.wait_for(voice_.step(), 1)

    asyncio.run(busy())
    assert len(sent(conn)) == 1


def test_a_job_is_only_its_own_kinds_session(voice):
    """#440: a reminder's words run on their own session, never on a reading's."""
    from klepa_core.host.turns import TurnRegistry, job_key

    voice_, reminders, conn, clock, _, _, _, queue = voice
    fired(reminders, clock)
    asyncio.run(voice_.step())
    message = conn.execute("SELECT host_message_id FROM reminder_words").fetchone()[0]
    turns = TurnRegistry(conn, queue, clock=clock)
    turns.preregister(f"job-{message}", "boot", message)
    assert turns.job_person(f"job-{message}", turns.say_key(message)) is not None
    assert turns.job_person(f"job-{message}", job_key(message)) is None
