"""Channel mode (v3 phase 1b-2b): a write tool a second run of the same message calls again changes nothing.

OpenClaw resumes a turn a gateway restart cut, and Core replays a message whose answer never reached the person. Each
is a new run with new call ids over the same message, and the model may call what the first run already did. A
write is keyed by the message it answers, the tool and its normalised arguments (spec 7, review N3): a repeat gets
the first call's answer and writes nothing.
"""

from helpers import OWNER
from klepa_core.host.turns import TurnRegistry
from test_memory_tools import PERMIT, call, mem, turn  # noqa: F401  (mem is a fixture)
from test_plan_tools import box  # noqa: F401  (a fixture)
from test_tools import store


def again(mem, run_id, first="run-1"):  # noqa: F811
    """A second run of the message the first run answers: OpenClaw's resume, or Core's replay."""
    conn = mem[0].conn
    conn.execute(
        "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at, host_message_id, registered_at, "
        "expires_at) SELECT ?, 'boot-2', chat_id, sender_id, prompt_built_at, host_message_id, registered_at, "
        "expires_at FROM host_run WHERE run_id = ?",
        (run_id, first),
    )


def test_remember_repeated_by_a_second_run_of_the_message_writes_nothing(mem):  # noqa: F811
    turn(mem, OWNER, "run-1", "my permit is valid until 07.11.2026, remember", 10)
    first = call(mem, "remember", PERMIT)
    again(mem, "10")
    assert call(mem, "remember", PERMIT, run_id="10") == first
    assert tuple(mem[0].conn.execute("SELECT COUNT(*), MAX(version) FROM fact").fetchone()) == (1, 1)


def test_plan_repeated_by_a_second_run_of_the_message_makes_no_second_item(box):  # noqa: F811
    turn(box, OWNER, "run-1", "pay the bill on the 20th", 10)
    params = {"text": "pay the bill", "date": "2027-01-20", "remind": [{}]}
    first = call(box, "plan", params)
    again(box, "replay-1")
    assert call(box, "plan", dict(reversed(params.items())), run_id="replay-1") == first  # the same, in any order
    assert box[0].conn.execute("SELECT COUNT(*) FROM item").fetchone()[0] == 1


def test_send_original_repeated_by_a_second_run_sends_once(mem):  # noqa: F811
    turn(mem, OWNER, "run-1", "send me my passport", 10)
    store(mem[0].conn, "ev-1", "owner", "passport.pdf", private=True)
    first = call(mem, "send_original", {"id": "ev-1"})
    again(mem, "10")
    assert call(mem, "send_original", {"id": "ev-1"}, run_id="10") == first
    assert mem[0].conn.execute("SELECT COUNT(*) FROM outbound WHERE method = 'sendDocument'").fetchone()[0] == 1


def test_a_second_message_asking_the_same_is_its_own(mem):  # noqa: F811
    turn(mem, OWNER, "run-1", "send me my passport", 10)
    turn(mem, OWNER, "run-2", "send it again please", 11)
    store(mem[0].conn, "ev-1", "owner", "passport.pdf", private=True)
    call(mem, "send_original", {"id": "ev-1"})
    call(mem, "send_original", {"id": "ev-1"}, run_id="run-2")
    assert mem[0].conn.execute("SELECT COUNT(*) FROM outbound WHERE method = 'sendDocument'").fetchone()[0] == 2


def test_a_read_repeated_by_a_second_run_is_read_again(mem):  # noqa: F811
    turn(mem, OWNER, "run-1", "my permit is valid until 07.11.2026, what do you know of it", 10)
    call(mem, "recall", {"about": "permit"})
    call(mem, "remember", PERMIT)
    again(mem, "10")
    assert call(mem, "recall", {"about": "permit"}, run_id="10")["items"]  # the fact the first run remembered


def test_a_second_attempt_under_the_same_run_id_repeats_nothing(box):  # noqa: F811
    """OpenClaw asks a busy provider again as the same run, from the start of the turn (#301)."""
    turn(box, OWNER, "57", "pay the bill on the 20th", 10)
    params = {"text": "pay the bill", "date": "2027-01-20", "remind": [{}]}
    first = call(box, "plan", params, run_id="57")
    TurnRegistry(box[0].conn, None, clock=box[0].clock).prompt_built("57", "boot", OWNER, OWNER)  # attempt 2
    assert call(box, "plan", params, run_id="57") == first
    assert box[0].conn.execute("SELECT COUNT(*) FROM item").fetchone()[0] == 1
