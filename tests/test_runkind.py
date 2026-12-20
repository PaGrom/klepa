"""#494 part C: which kind of run the gateway started, by its session key, run id and trigger (spike round 3, V5)."""

from klepa_core.host.runkind import INTERNAL_KINDS, RunKind, agent_of, run_kind

FLUSH_KEY = "agent:m1:internal-session-effects:3f2a9c1e-77aa-4c1b-9d1e-0a1b2c3d4e5f-ab12cd"
REVIEW_KEY = "agent:m2:internal-session-effects:skill-workshop-review_9a8b7c6d"
PERSON_KEY = "agent:m1:telegram:direct:222222"
PROBES = frozenset({"agent:m1:klepa-modelprobe:00ff00ff00ff", "agent:main:klepa-probe:11aa11aa11aa"})


def kind(key, run_id="0b0f6c2e-1d2a-4f5e-9a8b-7c6d5e4f3a2b", trigger=None):
    return run_kind(key, run_id, trigger, probes=PROBES)


def test_a_persons_turn_on_a_member_agent_is_a_member_run():
    assert kind(PERSON_KEY, trigger="user") is RunKind.MEMBER


def test_a_flush_is_told_by_its_trigger_and_session():
    assert kind(FLUSH_KEY, trigger="memory") is RunKind.FLUSH


def test_a_review_is_told_by_its_run_id():
    review = "skill-workshop-review:9a8b7c6d-0000-4000-8000-000000000000"
    assert kind("agent:m2:whatever", run_id=review) is RunKind.REVIEW


def test_a_review_without_the_run_id_is_told_by_its_session():
    assert kind(REVIEW_KEY) is RunKind.REVIEW


def test_a_trigger_memory_on_a_persons_session_is_not_a_flush():
    assert kind(PERSON_KEY, trigger="memory") is RunKind.MEMBER


def test_internal_runs_on_main_are_still_internal_for_core_to_refuse():
    assert kind(FLUSH_KEY.replace("agent:m1:", "agent:main:"), trigger="memory") is RunKind.FLUSH
    assert kind(REVIEW_KEY.replace("agent:m2:", "agent:main:")) is RunKind.REVIEW


def test_everything_else_on_main_is_cores():
    assert kind("agent:main:klepa-job:7") is RunKind.CORE
    assert kind("agent:main:telegram:direct:222222") is RunKind.CORE


def test_the_gates_probes_are_probes_on_any_agent():
    assert kind("agent:m1:klepa-modelprobe:00ff00ff00ff") is RunKind.PROBE
    assert kind("agent:main:klepa-probe:11aa11aa11aa") is RunKind.PROBE


def test_a_run_with_no_key_is_cores():
    assert kind(None) is RunKind.CORE


def test_the_agent_is_read_from_the_key():
    assert agent_of(PERSON_KEY) == "m1"
    assert agent_of("agent:main:klepa-job:7") == "main"
    assert agent_of("telegram:direct:5") is None
    assert agent_of(None) is None


def test_a_flushs_prompt_build_names_no_trigger_and_is_still_a_flush():
    """Live (G8): OpenClaw gives before_prompt_build no trigger; the internal session alone says it is no person's."""
    key = "agent:m1:internal-session-effects:0b9e-4f2a"
    assert run_kind(key, "run-1", None, probes=frozenset()) is RunKind.FLUSH
    assert run_kind(key, "run-1", "memory", probes=frozenset()) is RunKind.FLUSH


def test_an_internal_run_with_another_trigger_is_never_a_persons_turn():
    """The review of PR C: such a run got the person's path at turn_start (it could send, or tell a person "refused");
    it is an internal run of no kind Core runs, refused quietly."""
    key = "agent:m1:internal-session-effects:0b9e-4f2a"
    for trigger in ("heartbeat", "user", "cron"):
        assert run_kind(key, "run-1", trigger, probes=frozenset()) is RunKind.OTHER_INTERNAL
    assert RunKind.OTHER_INTERNAL in INTERNAL_KINDS


def test_internal_is_read_at_the_keys_third_segment_only():
    """OpenClaw's isInternalSessionEffectsKey reads the third segment; the marker further on is no internal run."""
    key = "agent:m1:telegram:direct:5:internal-session-effects:x"
    assert run_kind(key, "run-1", None, probes=frozenset()) is RunKind.MEMBER
