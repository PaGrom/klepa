"""#1164: the account's usage limit is used up. Klepa runs, keeps what people write, says once until when, and answers
by herself once the limit is back."""

import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from helpers import wait_until
from klepa_core.db import transaction
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.host import supervisor as module
from klepa_core.host.ledger import after_pause
from klepa_core.host.limits import LOOK_SECONDS, PATIENCE_SECONDS, Limit, LimitWords, left
from klepa_core.host.replay import ENDED_GRACE_SECONDS
from klepa_core.host.supervisor import GatewayState
from test_replay import stand  # noqa: F401 (the fixture)
from test_supervisor import FULL, AgentProbes, FakeAlerts, failed_call, make, running  # noqa: F401 (the fixture)

NOW = 1_800_000_000.0
ZONE = ZoneInfo("Europe/Belgrade")
# OpenClaw 2026.12.16's answer to the agent RPC when ChatGPT's limit was used up, as a live gateway's log has it from
# 2026-12-27: sixteen model probes, all in these words, with the provider's status 429, code and type usage_limit_reached
USED_UP = failed_call(
    "\u26a0\ufe0f You have hit your ChatGPT usage limit (plus plan). Try again in ~74 min. | usage_limit_reached"
)


@pytest.mark.parametrize(
    ("text", "seconds"),
    [
        (USED_UP, 74 * 60),
        (
            "You have hit your ChatGPT usage limit (plus plan). Try again in ~74 min.; Retry-After: 4440 seconds",
            74 * 60,
        ),
        ("You have hit your ChatGPT usage limit. | usage_limit_reached", 0),
        ("You have hit your ChatGPT usage limit. Try again in ~0 min. | usage_limit_reached", 60),
        # OpenClaw words any 429 of ChatGPT's so: only the code tells a busy one, or a plan without any usage
        ("You have hit your ChatGPT usage limit.", None),
        ("You have hit your ChatGPT usage limit (plus plan). | rate_limit_exceeded", None),
        ("You have hit your ChatGPT usage limit (free plan). | usage_not_included", None),
        # and what is to be paid does not come back by itself
        (
            "\u26a0\ufe0f A returned a billing error: check your account for subscription or usage limits. | 402",
            None,
        ),
        ("Check your account's credit balance and usage limits before trying again.", None),
        ("429 usage_limit_reached", 0),
        ("\u26a0\ufe0f The AI service needs a short break. Please try again in ~74 min.", 74 * 60),  # a later turn's
        ("\u26a0\ufe0f The AI service needs a short break. Please try again in ~30s.", None),  # it is only busy
        ("\u26a0\ufe0f The AI service needs a short break. Please try again shortly.", None),
        ("The AI service is busy. | 529", None),
        ("Try again in ~74 min.", None),
        ("", None),
        (None, None),
    ],
)
def test_the_providers_words_tell_whether_the_limit_is_used_up_and_for_how_long(text, seconds):
    assert left(text) == seconds


def test_a_limit_told_again_is_news_only_when_it_ends_later(core_db):
    now = [NOW]
    limit = Limit(core_db[1], clock=lambda: now[0])
    assert limit.on is False
    assert limit.since is None
    assert limit.used_up(74 * 60) is True
    assert (limit.on, limit.since, limit.until) == (True, NOW, NOW + 75 * 60)  # its minutes are rounded
    now[0] += 600
    assert limit.used_up(64 * 60) is False
    assert limit.used_up(0) is False
    assert limit.until == NOW + 75 * 60
    assert limit.used_up(3 * 86400) is True  # the week's limit is used up too
    assert limit.since == NOW


def test_it_is_looked_at_again_when_it_ends_and_now_and_then_before(core_db):
    now = [NOW]
    limit = Limit(core_db[1], clock=lambda: now[0])
    limit.used_up(3600)
    assert limit.due() is False
    now[0] += LOOK_SECONDS
    assert limit.due() is True  # the owner may have bought more, or the provider given it back
    limit.look_later()
    assert limit.due() is False
    limit.look_soon()  # something was answered
    assert limit.due() is True


def test_a_new_core_knows_since_when_it_was_used_up(core_db):
    conn = core_db[1]
    Limit(conn, clock=lambda: NOW).used_up(3600)
    limit = Limit(conn, clock=lambda: NOW + 600)
    assert (limit.on, limit.since) == (False, NOW)  # whether it still is, the start gate asks
    with transaction(conn):
        assert limit.over() == NOW
    assert Limit(conn).since is None


async def through_the_hooks(supervisor):
    supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
    await wait_until(lambda: supervisor.probe_key is not None)
    supervisor.on_probe_turn(supervisor.probe_id)
    supervisor.on_probe_blocked()


def models(probes):
    return [key for key in probes.keys if ":klepa-modelprobe:" in key]


async def test_a_used_up_limit_passes_the_start_gate_at_once(make):  # noqa: F811
    """It proves that the way to the model works. Klepa stood still until the owner pressed Resume."""
    supervisor, alerts, _ = make()
    probes = AgentProbes(model_error=USED_UP)
    supervisor.agent_probe, supervisor.forget_session = probes.run, probes.forget
    async with running(supervisor):
        await through_the_hooks(supervisor)
        await wait_until(lambda: supervisor.state is not GatewayState.STARTING, timeout=5)
        assert supervisor.state is GatewayState.RUNNING
        assert supervisor.limit.on
        assert supervisor.answers is False
        assert supervisor.may_release()
        assert not supervisor.turns_blocked()
        assert len(models(probes)) == 1
    assert alerts.raised == []  # the words for the owner are LimitWords'


async def test_she_goes_on_by_herself_once_the_limit_is_back(make):  # noqa: F811
    supervisor, _, _ = make()
    probes = AgentProbes(model_error=USED_UP)
    supervisor.agent_probe, supervisor.forget_session = probes.run, probes.forget
    skipped = []
    supervisor.skip_old = lambda since, now: skipped.append(since) or 0
    async with running(supervisor):
        await through_the_hooks(supervisor)
        await wait_until(lambda: supervisor.limit.on, timeout=5)
        since = supervisor.limit.since
        supervisor.limit.look_soon()
        await wait_until(lambda: len(models(probes)) == 2, timeout=5)
        await wait_until(lambda: not supervisor.limit.due(), timeout=5)
        assert supervisor.limit.on  # still used up
        probes.model_error, probes.answer = None, {"payloads": [{"text": "ok"}]}
        supervisor.limit.look_soon()
        await wait_until(lambda: supervisor.answers, timeout=5)
        assert supervisor.state is GatewayState.RUNNING
        assert len(models(probes)) == 3
    assert skipped == [since]
    assert supervisor.limit.since is None


@pytest.mark.parametrize("seconds", [0, 1])
async def test_a_look_without_an_answer_does_not_end_the_limit(make, seconds):  # noqa: F811
    """What waits would be run in vain, and its second try is the last."""
    now = [NOW]
    supervisor, _, _ = make()
    supervisor.limit.clock = lambda: now[0]
    probes = AgentProbes(model_error=USED_UP)
    supervisor.agent_probe, supervisor.forget_session = probes.run, probes.forget
    async with running(supervisor):
        await through_the_hooks(supervisor)
        await wait_until(lambda: supervisor.limit.on, timeout=5)
        supervisor.limit.until = None if seconds == 0 else NOW + seconds
        probes.model_error = failed_call("no answer within 75 s", "TIMEOUT")
        now[0] += LOOK_SECONDS
        await wait_until(lambda: len(models(probes)) == 2 and not supervisor.limit.due(), timeout=5)
        assert supervisor.limit.on
        now[0] += PATIENCE_SECONDS  # but not for ever: then people's turns tell what else is wrong
        await wait_until(lambda: supervisor.answers, timeout=5)


async def test_a_refused_sign_in_ends_the_limit(make):  # noqa: F811
    """The owner has to do something: that is told by a turn that fails, as ever."""
    supervisor, _, _ = make()
    probes = AgentProbes(model_error=USED_UP)
    supervisor.agent_probe, supervisor.forget_session = probes.run, probes.forget
    async with running(supervisor):
        await through_the_hooks(supervisor)
        await wait_until(lambda: supervisor.limit.on, timeout=5)
        probes.model_error = failed_call("Couldn't sign in to the AI service | 401")
        supervisor.limit.look_soon()
        await wait_until(lambda: supervisor.answers, timeout=5)


async def test_a_new_core_whose_model_errs_otherwise_still_keeps_the_limit(make):  # noqa: F811
    supervisor, _, _ = make()
    supervisor.limit.used_up(3600)
    supervisor.limit.on = False  # as a new Core reads it
    probes = AgentProbes(model_error=failed_call("The AI service is busy. | 529"))
    supervisor.agent_probe, supervisor.forget_session = probes.run, probes.forget
    async with running(supervisor):
        await through_the_hooks(supervisor)
        await wait_until(lambda: supervisor.state is GatewayState.RUNNING, timeout=5)
        assert supervisor.limit.on


async def test_a_limit_the_plugin_told_passes_the_gate_though_the_call_was_silent(make):  # noqa: F811
    supervisor, _, _ = make()
    probes = AgentProbes(model_error=failed_call("no answer within 75 s", "TIMEOUT"))
    told = probes.run

    async def run(*args, **kwargs):
        if supervisor.model_probe_key is not None:
            supervisor.limit_used_up(3600)
        return await told(*args, **kwargs)

    supervisor.agent_probe, supervisor.forget_session = run, probes.forget
    async with running(supervisor):
        await through_the_hooks(supervisor)
        await wait_until(lambda: supervisor.state is not GatewayState.STARTING, timeout=5)
        assert supervisor.state is GatewayState.RUNNING
        assert supervisor.limit.on


async def test_a_silent_model_does_not_end_a_limit_whose_end_is_known(make):  # noqa: F811
    supervisor, _, _ = make()
    probes = AgentProbes(model_error=USED_UP)
    supervisor.agent_probe, supervisor.forget_session = probes.run, probes.forget
    async with running(supervisor):
        await through_the_hooks(supervisor)
        await wait_until(lambda: supervisor.limit.on, timeout=5)
        probes.model_error = failed_call("no answer within 75 s", "TIMEOUT")
        supervisor.limit.look_soon()
        await wait_until(lambda: len(models(probes)) == 2 and not supervisor.limit.due(), timeout=5)
        assert supervisor.limit.on


async def test_the_owners_pause_ends_the_look_at_the_limit(make):  # noqa: F811
    supervisor, _, _ = make()
    probes = AgentProbes(model_error=USED_UP)
    supervisor.agent_probe, supervisor.forget_session = probes.run, probes.forget
    async with running(supervisor):
        await through_the_hooks(supervisor)
        await wait_until(lambda: supervisor.limit.on, timeout=5)
        probes.model_error = None  # the model takes its time
        supervisor.limit.look_soon()
        await wait_until(lambda: supervisor.model_probe_key is not None, timeout=5)
        supervisor.pause()
        await wait_until(lambda: supervisor.model_probe_key is None, timeout=5)
        assert supervisor.state is GatewayState.HOLD
        assert supervisor.limit.on


@pytest.mark.parametrize(
    ("error", "outcome"),
    [
        (USED_UP, "limit"),
        (failed_call("The AI service needs a short break. Try again shortly. | rate_limit_exceeded"), "rate_limit"),
        (failed_call("You have hit your ChatGPT usage limit. | rate_limit_exceeded"), "rate_limit"),
        (failed_call("You have hit your ChatGPT usage limit. | usage_not_included"), "rate_limit"),
        (failed_call("Provider a is in cooldown | auth_profile_cooldown"), "rate_limit"),
        (failed_call("A returned a billing error: check your account for usage limits. | 402"), "other"),
    ],
)  # fmt: skip
def test_the_gate_reads_a_limit_told_with_a_word_for_a_code(error, outcome):
    assert module._model_outcome({"error": error}) == outcome


def test_the_gate_reads_a_limit_told_as_the_runs_reply():
    told = {"payloads": [{"text": "You have hit your ChatGPT usage limit. Try again in ~9 min.", "isError": True}]}
    assert module._model_outcome(told) == "limit"
    assert module._model_outcome({"payloads": [{"text": "Your usage limit is 5 GB."}]}) == "ok"  # the model's own words


# ---- who is told ---------------------------------------------------------------------------------------------------
@pytest.fixture
def words(stand, make_config):  # noqa: F811
    """The replay's stand while the limit is used up."""
    stand.locale = make_config().locale
    stand.alerts = FakeAlerts()
    stand.limit = Limit(stand.conn, clock=stand.clock)
    stand.words = LimitWords(
        stand.conn, stand.journal, stand.queue, Outbox(stand.conn, None, stand.events), stand.alerts, stand.locale,
        ZONE, stand.limit,
    )  # fmt: skip
    return stand


def sent(stand):  # noqa: F811
    rows = stand.conn.execute("SELECT payload FROM outbound WHERE idempotency_key LIKE 'limited:%' ORDER BY id")
    return [json.loads(row[0]) for row in rows]


def at(stand, seconds):  # noqa: F811
    return datetime.fromtimestamp(stand.clock() + seconds, ZONE)


async def test_who_waits_reads_once_until_when(words):
    words.limit.used_up(74 * 60)
    assert words.words.people() == 0  # nobody wrote
    row = await words.message("hello")
    words.run("run-1", row, ended=True)
    assert words.words.people() == 1
    (told,) = sent(words)
    assert told["reply_to"] == 10
    # 75 minutes from then, rounded up to five
    assert told["text"] == words.locale.text("limited").format(until=at(words, 75 * 60).strftime("%H:%M"))
    words.later(1200)
    await words.message("are you there?", message_id=11)
    assert words.words.people() == 0
    words.limit.used_up(6 * 3600)  # it takes longer than they were told
    assert words.words.people() == 1
    assert sent(words)[1]["reply_to"] == 11


async def test_a_new_core_tells_nobody_the_same_again(words):
    words.limit.used_up(5 * 3600)
    await words.message("hello")
    assert words.words.people() == 1
    words.later(600)
    words.words.limit = again = Limit(words.conn, clock=words.clock)
    assert again.used_up(5 * 3600 - 600) is False
    assert words.words.people() == 0
    assert again.used_up(9 * 3600) is True
    assert words.words.people() == 1


async def test_whoever_was_told_a_time_that_is_past_is_told_again(words):
    words.limit.used_up(600)
    await words.message("hello")
    words.words.people()
    words.later(700)
    assert words.limit.used_up(0) is True
    assert words.words.people() == 1
    assert words.limit.used_up(0) is False


async def test_nobody_is_told_a_time_that_is_past(words):
    """It should be back, and no look has said so yet."""
    words.limit.used_up(600)
    words.later(700)
    await words.message("hello")
    assert words.words.people() == 1
    assert sent(words)[0]["text"] == words.locale.text("limited_open")


async def test_the_promise_goes_by_the_age_of_the_message(words):
    words.limit.used_up(20 * 3600)
    await words.message("hello")
    words.words.people()
    words.later(20 * 3600)
    words.limit.used_up(10 * 3600)  # thirty hours old by then: it is not answered any more
    words.words.people()
    first, second = (told["text"] for told in sent(words))
    assert first.startswith(words.locale.text("limited").split("{until}")[0])
    assert second.startswith(words.locale.text("limited_long").split("{until}")[0])


async def test_who_wrote_long_before_the_turn_met_the_limit_is_told_too(words):
    """A long turn, or a file read for a while: its message is kept, and no words of failure left."""
    row = await words.message("hello")
    words.later(1500)
    words.run("run-1", row, ended=True)
    words.limit.used_up(3600)
    assert words.words.people() == 1


async def test_who_is_answered_right_now_is_not_told(words):
    row = await words.message("hello")
    words.run("run-1", row)
    words.limit.used_up(600)
    assert words.words.people() == 0
    words.conn.execute("UPDATE host_run SET ended_at = 1, succeeded = 1")
    assert words.words.people() == 0


async def test_nobody_is_promised_an_answer_that_will_not_come(words):
    """What waited for more than a day is not answered (host/skipped.py)."""
    words.limit.used_up(3 * 86400)
    await words.message("hello")
    assert words.words.people() == 1
    until = words.locale.moment(at(words, 3 * 86400 + 60).replace(second=0) + timedelta(minutes=4))
    assert sent(words)[0]["text"] == words.locale.text("limited_long").format(until=until)


async def test_without_a_time_nobody_is_told_one(words):
    words.limit.used_up(0)
    words.words.owner()
    await words.message("hello")
    words.words.people()
    assert sent(words)[0]["text"] == words.locale.text("limited_open")
    assert words.alerts.raised == [("host_model_limited_open", {})]


def test_the_owner_reads_the_day_too(words):
    words.limit.used_up(74 * 60)
    words.words.owner()
    assert words.alerts.raised == [("host_model_limited", {"until": words.locale.moment(at(words, 75 * 60))})]


async def test_what_waited_for_the_limit_is_answered_without_writing_again(words):
    """The whole way: blocked at its start, kept for hours, given its time back, run by Core."""
    row = await words.message("hello")
    words.limit.used_up(5 * 3600)
    words.ready = False
    words.run("run-1", row, ended=True)
    for _ in range(5):
        words.later(3600)
        await words.replay.tick()
    assert words.calls == []
    with transaction(words.conn):
        after_pause(words.conn, words.limit.over(), words.clock())
    words.ready = True
    await words.replay.tick()
    assert [call["idempotencyKey"] for call in words.calls] == [f"replay-{row}"]


async def test_a_message_of_cores_own_run_that_met_the_limit_is_run_a_second_time(words):
    row = await words.message("hello")
    words.conn.execute("UPDATE host_message SET replayed_at = 1 WHERE id = ?", (row,))
    words.run(f"replay-{row}", row)
    words.turns.refused(f"replay-{row}")
    words.later(ENDED_GRACE_SECONDS)
    await words.replay.tick()
    assert [call["idempotencyKey"] for call in words.calls] == [f"replay-{row}-again"]
