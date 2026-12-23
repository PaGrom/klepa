import functools

import pytest

from helpers import MEMBER, OWNER, Clock, host_peers, issue_waiting, job_of, mark_answered, record, topic_table
from klepa_core.host.agents import Agents
from klepa_core.host.queue import HostQueue, text_digest
from klepa_core.host.turns import TURN_TTL_SECONDS, Prompt, TurnRegistry
from klepa_core.topics import tab_of

PEER = 2**51 + 7
BOOT = "boot-aaaaaaaa"


@pytest.fixture
def setup(core_db):
    cfg, conn, journal = core_db
    clock = Clock()
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers(), clock=clock)
    return TurnRegistry(conn, queue, clock=clock), queue, journal, clock


def issue(queue, journal, update_id, sender, message_id, text="hi"):
    """The text of the message, as Core issued it."""
    message = {"message_id": message_id, "date": 1, "chat": {"id": sender}, "from": {"id": sender}, "text": text}
    journal.append_batch([{"update_id": update_id, "message": message}], "t")
    queue.enqueue(update_id, sender, message_id, sender, 1)
    served = [message["text"] for message in issue_waiting(queue)]
    return served[-1] if served else None


def prompt_of(*texts):
    """What before_agent_run gets as the prompt of a run of these texts: the gateway joins the fragments of a long
    text with nothing between them."""
    return Prompt(*text_digest("".join(texts)))


def key(peer):
    """OpenClaw's session of a member's chat, by the chat's id."""
    return f"agent:main:telegram:direct:{peer}"


def start(turns, run_id, peer=OWNER, *, prompt=True, text=None):
    if prompt:
        turns.prompt_built(run_id, BOOT, peer, peer)
    return turns.start(run_id, BOOT, peer, peer, key(peer), text)


def test_a_turn_that_answers_an_issued_message_registers(setup):
    turns, queue, journal, _ = setup
    issue(queue, journal, 1, OWNER, 10)
    turn = start(turns, "run-1")
    assert (turn.registered, turn.reason) == (True, "registered")


def test_without_before_prompt_build_the_turn_is_refused(setup):
    turns, queue, journal, _ = setup
    issue(queue, journal, 1, OWNER, 10)
    assert start(turns, "run-1", prompt=False).reason == "no_prompt_build"


def test_a_turn_with_no_issued_message_is_refused(setup):
    turns, _, _, _ = setup
    assert start(turns, "run-1").reason == "no_issued_message"  # like a synthetic turn after a host restart


@pytest.mark.parametrize(
    ("args", "reason"),
    [
        (("run-1", BOOT, OWNER, None, key(OWNER)), "no_sender"),
        (("run-1", BOOT, MEMBER, OWNER, key(OWNER)), "not_private"),
        (("run-1", BOOT, OWNER, OWNER, key(MEMBER)), "session"),
        (("run-1", BOOT, OWNER, OWNER, "agent:main:main"), "session"),
    ],
)
def test_sender_chat_and_session_must_agree(setup, args, reason):
    turns, queue, journal, _ = setup
    issue(queue, journal, 1, OWNER, 10)
    turns.prompt_built("run-1", BOOT, OWNER, OWNER)
    assert turns.start(*args).reason == reason


def test_a_run_prompted_for_one_chat_cannot_start_in_another(setup):
    turns, queue, journal, _ = setup
    issue(queue, journal, 1, MEMBER, 10)
    turns.prompt_built("run-1", BOOT, OWNER, OWNER)
    assert turns.start("run-1", BOOT, MEMBER, MEMBER, key(MEMBER)).reason == "run_mismatch"


def test_the_same_run_may_start_again_only_while_its_message_waits(setup):
    turns, queue, journal, _ = setup
    issue(queue, journal, 1, OWNER, 10)
    first = start(turns, "run-1")
    again = start(turns, "run-1")  # a continuation, or the host's recovery after a restart
    assert (again.registered, again.reason, again.host_message_id) == (True, "repeated", first.host_message_id)
    mark_answered(queue, OWNER, first.host_message_id)
    assert start(turns, "run-1").reason == "answered"


def test_two_turns_take_two_messages_and_a_third_finds_none(setup):
    turns, queue, journal, _ = setup
    issue(queue, journal, 1, OWNER, 10)
    issue(queue, journal, 2, OWNER, 11)
    first, second = start(turns, "run-1"), start(turns, "run-2")
    assert first.host_message_id != second.host_message_id
    assert start(turns, "run-3").reason == "no_issued_message"


def test_an_expired_registration_frees_its_message(setup):
    turns, queue, journal, clock = setup
    issue(queue, journal, 1, OWNER, 10)
    first = start(turns, "run-1")
    clock.advance(TURN_TTL_SECONDS + 1)
    assert start(turns, "run-2").host_message_id == first.host_message_id


def test_a_turn_of_a_gateway_process_that_died_does_not_hold_its_message(setup):
    """Scenario 32: the gateway crashed mid-turn; its own queue runs the turn again in the new process, under a new
    boot, and that run takes the message the dead run still names."""
    turns, queue, journal, _ = setup
    issue(queue, journal, 1, OWNER, 10)
    assert start(turns, "run-old").registered
    turns.prompt_built("run-new", "boot-bbbbbbbb", OWNER, OWNER)
    recovered = turns.start("run-new", "boot-bbbbbbbb", OWNER, OWNER, key(OWNER))
    assert (recovered.registered, recovered.reason) == (True, "registered")
    # within one boot the message stays taken: two live turns never answer one message
    turns.prompt_built("run-same", "boot-bbbbbbbb", OWNER, OWNER)
    assert turns.start("run-same", "boot-bbbbbbbb", OWNER, OWNER, key(OWNER)).reason == "no_issued_message"


def test_a_reply_records_how_the_turn_ended_and_names_what_it_answers(setup):
    turns, queue, journal, _ = setup
    issue(queue, journal, 1, OWNER, 10)
    turn = start(turns, "run-1")
    assert turns.replied("run-1", False) == ("text", turn.host_message_id)
    row = turns.conn.execute("SELECT ended_at, succeeded FROM host_run WHERE run_id='run-1'").fetchone()
    assert row["ended_at"] is not None
    assert row["succeeded"] == 0
    assert turns.replied("run-unknown", True) is None


def test_a_turn_on_a_read_attachment_is_its_senders_like_any_message(setup, core_db):
    """Scenario 18: a turn on a processed attachment registers for the person who sent it; another member's run finds
    nothing of theirs to answer."""
    turns, queue, _, _ = setup
    _, conn, _ = core_db
    record(conn, "ev1", chat_id=OWNER, message_id=10, kind="voice")
    job_of(conn, "ev1", "voice", "done", "buy milk")
    queue.enqueue_attachment(OWNER, [(1, 10, "ev1")])
    issue_waiting(queue)
    assert start(turns, "run-m", MEMBER).reason == "no_issued_message"
    turn = start(turns, "run-1")
    assert (turn.registered, turn.reason) == (True, "registered")


def test_two_messages_of_one_text_are_taken_in_turn(setup):
    turns, queue, journal, _ = setup
    one = issue(queue, journal, 1, OWNER, 10, "ok")
    issue(queue, journal, 2, OWNER, 11, "ok")
    first = start(turns, "run-1", text=prompt_of(one))
    second = start(turns, "run-2", text=prompt_of(one))
    assert second.host_message_id == first.host_message_id + 1


def test_a_message_served_again_with_another_text_is_known_by_either(setup):
    """The review's M4: an attachment's mark may change before the host takes it again after a hiccup."""
    turns, queue, journal, _ = setup
    issue(queue, journal, 1, OWNER, 10, "left behind")
    text = issue(queue, journal, 2, OWNER, 11, "as first served")
    newer = int(queue.conn.execute("SELECT MAX(id) FROM host_message").fetchone()[0])
    queue._keep_digest(newer, {"text": "as served again"})
    assert start(turns, "run-1", text=prompt_of(text)).host_message_id == newer


def test_tool_calls_go_with_their_run(core_db):
    """The final review of 2a's deferred minor: host_tool_call was never pruned, while host_run is after seven days."""
    from klepa_core.host.turns import KEEP_RUNS_SECONDS

    cfg, conn, journal = core_db
    clock = Clock()
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers(), clock=clock)
    registry = TurnRegistry(conn, queue, clock=clock)
    registry.prompt_built("run-old", "boot", None, None)
    conn.execute("INSERT INTO host_tool_call(run_id, tool_call_id, tool, used_at) VALUES ('run-old', 'c1', 'get', 0)")
    conn.execute("INSERT INTO host_tool_call(run_id, tool_call_id, tool, used_at) VALUES ('run-new', 'c2', 'get', 0)")
    clock.advance(KEEP_RUNS_SECONDS + 1)
    registry.prompt_built("run-new", "boot", None, None)
    TurnRegistry(conn, queue, clock=clock)
    assert [row[0] for row in conn.execute("SELECT run_id FROM host_tool_call")] == ["run-new"]


def test_close_answers_the_runs_message_and_its_joined_parts_and_ends_the_run(setup):
    turns, queue, journal, _ = setup
    issue(queue, journal, 1, MEMBER, 10, "one")
    issue(queue, journal, 2, MEMBER, 11, "two")
    first, second = (row[0] for row in queue.conn.execute("SELECT id FROM host_message ORDER BY id"))
    queue.conn.execute("UPDATE host_message SET joined_to = ? WHERE id = ?", (first, second))
    turns.prompt_built("run-1", BOOT, MEMBER, MEMBER)
    turns.start("run-1", BOOT, MEMBER, MEMBER, key(MEMBER), prompt_of("one"))
    assert turns.close("run-1") == first
    answered = [row[0] is not None for row in queue.conn.execute("SELECT answered_at FROM host_message ORDER BY id")]
    assert answered == [True, True]
    run = queue.conn.execute("SELECT ended_at, succeeded FROM host_run WHERE run_id = 'run-1'").fetchone()
    assert run["ended_at"] is not None
    assert run["succeeded"] == 1


def test_close_of_an_unknown_run_is_none(setup):
    turns, *_ = setup
    assert turns.close("run-x") is None


def test_a_turn_on_another_agents_session_is_refused():
    """#494: a member's turn is theirs only on their own agent's session; after the upgrade main's is refused too."""
    from klepa_core.host.turns import channel_session_of

    assert channel_session_of("agent:m1:telegram:direct:111", 111, "m1")
    assert channel_session_of("agent:m1:telegram:direct:111:thread:111:7", 111, "m1")
    assert not channel_session_of("agent:m2:telegram:direct:111", 111, "m1")
    assert not channel_session_of("agent:main:telegram:direct:111", 111, "m1")
    assert channel_session_of("agent:main:telegram:direct:111", 111)  # no agent of their own: main, as before


def test_klepas_tab_and_the_chat_are_one_session_and_any_other_topic_its_own(core_db):
    """#718: what the plugin binds, and the key of every turn Core starts itself."""
    cfg, conn, journal = core_db
    topic_table(journal.conn, (MEMBER, "chat", 77), (MEMBER, "week", 88))
    agents = Agents({MEMBER: "m2"})
    agents.tab_of = functools.partial(tab_of, journal.conn)
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers())
    turns = TurnRegistry(conn, queue, topics=journal.conn, agents=agents)
    chat = f"agent:m2:telegram:direct:{MEMBER}"
    assert turns.tabs() == [{"topic": f"{MEMBER}:topic:77", "session": chat}]
    keys = [agents.person_key(MEMBER, thread) for thread in (None, 77, 88)]
    assert keys == [chat, chat, f"{chat}:thread:{MEMBER}:88"]


def test_an_install_without_tabs_binds_nothing(core_db):
    cfg, conn, journal = core_db
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers())
    assert TurnRegistry(conn, queue).tabs() == []
    assert TurnRegistry(conn, queue, topics=journal.conn).tabs() == []
    assert tab_of(journal.conn, MEMBER) is None
