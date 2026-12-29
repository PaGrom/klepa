"""#749: Core makes its calls to the gateway itself, over OpenClaw's documented WebSocket protocol."""

import asyncio
import logging
import re
from types import SimpleNamespace

import pytest

from fakegateway import STARTING, TOKEN, FakeGateway, refusal
from helpers import BASE_CONFIG, MEMBER, free_port, wait_until, with_host
from klepa_core import app
from klepa_core.host import gatewaycall, reference
from klepa_core.host import runtime as rt
from klepa_core.host.agents import Agents
from klepa_core.host.gatewaycall import Gateway, GatewayCallError, call
from klepa_core.host.replay import turn_params
from klepa_core.host.supervisor import NOT_ADMITTED, GatewayState
from test_supervisor import FULL, make, running  # noqa: F401 (the supervisor's fixture)

SECRET_WORDS = "the person's private words"


@pytest.fixture
async def fake():
    gateway = await FakeGateway().start()
    yield gateway
    await gateway.stop()


@pytest.fixture
def at(tmp_path):
    token = tmp_path / "gateway.token"
    token.write_text(TOKEN + "\n")
    return lambda port: Gateway(port, token)


async def test_a_call_shows_the_token_asks_for_the_least_scope_and_gives_the_payload(fake, at):
    answer = await call(at(fake.port), "channels.status", {"channel": "telegram"}, seconds=5)
    assert answer == {"done": "channels.status"}
    connect = fake.frames[0]["params"]
    assert connect["auth"] == {"token": TOKEN}
    assert (connect["role"], connect["scopes"]) == ("operator", ["operator.read"])
    assert (connect["client"]["id"], connect["client"]["mode"]) == ("cli", "cli")  # else the scopes are emptied
    # a run's tools by them
    assert connect["caps"] == ["ultrafast", "question-form-message", "personal-session-pins", "session-scoped-events"]
    assert "device" not in connect
    assert not {"Origin", "Cookie", "Authorization"} & set(fake.headers[0])
    assert fake.asked == [("channels.status", {"channel": "telegram"})]


@pytest.mark.parametrize(
    ("method", "scope"),
    [("sessions.list", "read"), ("memory.search", "read"), ("agent", "write"), ("channels.start", "admin"),
     ("channels.stop", "admin"), ("sessions.delete", "admin"), ("sessions.reset", "admin")],
)  # fmt: skip
async def test_each_method_has_its_scope(fake, at, method, scope):
    await call(at(fake.port), method, {}, seconds=5)
    assert fake.frames[0]["params"]["scopes"] == [f"operator.{scope}"]


async def test_a_method_core_does_not_use_is_never_sent(fake, at):
    with pytest.raises(ValueError, match=r"config\.patch"):
        await call(at(fake.port), "config.patch", {}, seconds=5)
    assert fake.frames == []


async def test_scopes_the_gateway_took_away_fail_the_call_before_it_is_made(fake, at):
    """OpenClaw lets an unknown client in and empties its scopes; the refusal would come later, and be swallowed."""
    fake.scopes = []
    with pytest.raises(GatewayCallError) as failed:
        await call(at(fake.port), "sessions.delete", {"key": "a"}, seconds=5)
    assert (failed.value.code, failed.value.sent) == ("SCOPES_NOT_GRANTED", False)
    assert fake.asked == []


async def test_events_other_answers_and_accepted_are_passed_over(fake, at):
    async def busy(ws, frame):
        await ws.send_json({"type": "event", "event": "chat", "payload": {}})
        await ws.send_json({"type": "res", "id": "someone else's", "ok": True, "payload": {"wrong": True}})
        await fake.say(ws, frame, payload={"status": "accepted", "runId": "r"})
        await fake.say(ws, frame, payload={"status": "accepted", "runId": "r"})
        await fake.say(ws, frame, payload={"status": "ok"})

    fake.answer = busy
    assert await call(at(fake.port), "agent", {}, seconds=5, expect_final=True) == {"status": "ok"}
    assert await call(at(fake.port), "agent", {}, seconds=5) == {"status": "accepted", "runId": "r"}


async def test_a_large_answer_comes_whole(fake, at):
    async def large(ws, frame):
        await fake.say(ws, frame, payload={"text": "x" * (20 << 20)})

    fake.answer = large
    assert len((await call(at(fake.port), "sessions.list", {}, seconds=20))["text"]) == 20 << 20


async def test_the_gateways_own_words_reach_the_caller(fake, at):
    """The supervisor reads the provider's status and OpenClaw's refusal of a run from them."""

    async def refused(ws, frame):
        await fake.say(ws, frame, error=refusal("UNAVAILABLE", "the provider refused the sign-in | 401"))

    fake.answer = refused
    with pytest.raises(GatewayCallError, match=r"\| 401$") as failed:
        await call(at(fake.port), "agent", {}, seconds=5)
    assert (failed.value.code, failed.value.sent) == ("UNAVAILABLE", True)
    assert isinstance(failed.value, rt.HostRuntimeError)  # what Core's callers catch


# ---- never twice ----
async def test_a_connection_lost_after_the_request_is_a_failure_and_no_second_request(fake, at):
    async def gone(ws, frame):
        await ws.close()

    fake.answer = gone
    with pytest.raises(GatewayCallError) as failed:
        await call(at(fake.port), "agent", {"message": "hi"}, seconds=5)
    assert failed.value.sent is True
    assert len(fake.asked) == 1


async def test_a_gateway_that_starts_is_asked_again(fake, at):
    fake.connects = [STARTING, STARTING]
    assert await call(at(fake.port), "sessions.list", {}, seconds=5) == {"done": "sessions.list"}
    assert len(fake.asked) == 1


async def test_a_clean_goodbye_before_the_challenge_is_tried_once_more(fake, at):
    """A gateway that is just coming up, as OpenClaw's client takes it."""
    fake.goodbyes = 1
    assert await call(at(fake.port), "agent", {}, seconds=5) == {"done": "agent"}
    fake.goodbyes, fake.headers = 99, []
    with pytest.raises(GatewayCallError) as failed:
        await call(at(fake.port), "agent", {}, seconds=5)
    assert (failed.value.code, failed.value.sent) == ("CLOSED", False)
    assert len(fake.headers) == 2


async def test_the_gateways_pause_has_a_limit(fake, at, monkeypatch):
    """Else one large number would cost the call its whole time."""
    pauses, sleep = [], asyncio.sleep

    async def noted(seconds):
        pauses.append(seconds)
        await sleep(0)

    monkeypatch.setattr(asyncio, "sleep", noted)
    fake.connects = [STARTING | {"retryAfterMs": 600_000}]
    answers = [STARTING | {"retryAfterMs": 600_000, "details": {"reason": "startup-sidecars", "method": "agent"}}]

    async def later(ws, frame):
        await (fake.say(ws, frame, error=answers.pop()) if answers else fake.ok(ws, frame))

    fake.answer = later
    await call(at(fake.port), "agent", {}, seconds=5)
    assert pauses == [2.0, 8.0]


async def test_a_request_the_starting_gateway_did_not_take_is_sent_again(fake, at):
    answers = [STARTING | {"details": {"reason": "startup-sidecars", "method": "agent"}}]

    async def later(ws, frame):
        await (fake.say(ws, frame, error=answers.pop()) if answers else fake.ok(ws, frame))

    fake.answer = later
    assert await call(at(fake.port), "agent", {"idempotencyKey": "k"}, seconds=5) == {"done": "agent"}
    assert fake.asked == [("agent", {"idempotencyKey": "k"})] * 2


@pytest.mark.parametrize(
    "error",
    [
        STARTING | {"details": {"reason": "startup-sidecars", "method": "another"}},
        STARTING | {"details": {"reason": "gateway-restarting", "method": "agent"}},
        STARTING | {"retryable": False, "details": {"reason": "startup-sidecars", "method": "agent"}},
        refusal("UNAVAILABLE", "server is busy", retryable=True),
    ],
)
async def test_any_other_refusal_of_a_request_is_final(fake, at, error):
    async def refused(ws, frame):
        await fake.say(ws, frame, error=error)

    fake.answer = refused
    with pytest.raises(GatewayCallError):
        await call(at(fake.port), "agent", {}, seconds=5)
    assert len(fake.asked) == 1


@pytest.mark.parametrize("code", ["AUTH_TOKEN_MISMATCH", "PROTOCOL_MISMATCH"])
async def test_a_refused_connect_is_final_and_names_its_reason(fake, at, code):
    fake.connects = [refusal("INVALID_REQUEST", "no", details={"code": code})]
    with pytest.raises(GatewayCallError) as failed:
        await call(at(fake.port), "agent", {}, seconds=5)
    assert (failed.value.code, failed.value.sent) == (code, False)
    assert len(fake.frames) == 1


async def test_no_gateway_fails_at_once(at):
    """The supervisor's loop and Core's stop wait for these calls."""
    begun = asyncio.get_running_loop().time()
    with pytest.raises(GatewayCallError) as failed:
        await call(at(free_port()), "channels.stop", {}, seconds=30)
    assert failed.value.sent is False
    assert asyncio.get_running_loop().time() - begun < 5


# ---- its time ----
async def test_a_silent_gateway_costs_the_calls_own_time(fake, at):
    async def silent(ws, frame):
        pass

    fake.answer = silent
    with pytest.raises(GatewayCallError, match="agent") as failed:
        await call(at(fake.port), "agent", {}, seconds=0.3)
    assert (failed.value.code, failed.value.sent) == ("TIMEOUT", True)


async def test_an_answer_counts_however_late_the_close_comes(fake, at, monkeypatch):
    """A launched turn must not be given up because the gateway was slow to say goodbye."""
    monkeypatch.setattr(gatewaycall, "CLOSE_SECONDS", 1.0)  # longer than the call's own time
    hold = asyncio.Event()

    async def answer_then_hang(ws, frame):
        await fake.ok(ws, frame)
        await hold.wait()  # it reads nothing any more, so it never answers the close

    fake.answer = answer_then_hang
    begun = asyncio.get_running_loop().time()
    assert await call(at(fake.port), "agent", {}, seconds=0.4) == {"done": "agent"}
    assert asyncio.get_running_loop().time() - begun < 5
    hold.set()


async def test_a_cancelled_call_ends_at_once(fake, at):
    """Core's stop during a probe of 150 s."""

    async def silent(ws, frame):
        pass

    fake.answer = silent
    task = asyncio.create_task(call(at(fake.port), "agent", {}, seconds=150))
    while not fake.asked:
        await asyncio.sleep(0.01)
    task.cancel()
    done, _ = await asyncio.wait({task}, timeout=5)
    assert done
    assert task.cancelled()


@pytest.mark.parametrize("ends", ["cancelled", "timeout", "refused", "not_let_in"])
async def test_no_connection_outlives_its_call(fake, at, ends):
    async def bad(ws, frame):
        if ends == "refused":
            await fake.say(ws, frame, error=refusal("INVALID_REQUEST", "no"))

    fake.answer = bad
    fake.scopes = [] if ends == "not_let_in" else None
    task = asyncio.create_task(call(at(fake.port), "agent", {}, seconds=0.3 if ends == "timeout" else 30))
    if ends == "cancelled":
        await wait_until(lambda: fake.asked)
        task.cancel()
    with pytest.raises((GatewayCallError, asyncio.CancelledError)) as failed:
        await task
    await wait_until(lambda: fake.open == 0)
    assert failed.value is not None  # held until here: its frames keep a session nobody closed alive


# ---- what nobody may read ----
@pytest.mark.parametrize("ends", ["refused", "lost", "silent", "not_json"])
async def test_neither_the_token_nor_the_words_reach_an_error_or_the_log(fake, at, ends, caplog):
    async def bad(ws, frame):
        if ends == "refused":
            await fake.say(ws, frame, error=refusal("INVALID_REQUEST", "bad params"))
        elif ends == "lost":
            await ws.close()
        elif ends == "not_json":
            await ws.send_str(SECRET_WORDS)

    fake.answer = bad
    with caplog.at_level(logging.DEBUG), pytest.raises(GatewayCallError) as failed:
        await call(at(fake.port), "agent", {"message": SECRET_WORDS}, seconds=0.5)
    told = str(failed.value) + repr(failed.value) + caplog.text
    assert TOKEN not in told
    assert SECRET_WORDS not in told


async def test_an_answer_that_is_no_object_is_refused(fake, at):
    async def listed(ws, frame):
        await fake.say(ws, frame, payload=["a"])

    fake.answer = listed
    with pytest.raises(GatewayCallError) as failed:
        await call(at(fake.port), "sessions.list", {}, seconds=5)
    assert failed.value.code == "BAD_ANSWER"


def test_a_missing_token_file_is_a_failed_call(tmp_path):
    with pytest.raises(GatewayCallError) as failed:
        gatewaycall.call_blocking(Gateway(1, tmp_path / "none"), "sessions.list", {}, seconds=1)
    assert (failed.value.code, failed.value.sent) == ("NO_TOKEN", False)


# ---- #797: the end of a run Core started, behind its first answer ----
SENT_IN_VAIN = "Call to 'sendMessage' failed! ({})"


@pytest.mark.parametrize(
    ("message", "refused"),
    [
        (SENT_IN_VAIN.format("400: Bad Request: chat not found"), True),
        (
            f"Telegram send failed: ... Telegram API said: {SENT_IN_VAIN.format('403: Forbidden: blocked')}. Fix: ...",
            True,
        ),
        (SENT_IN_VAIN.format("400: Bad Request: no topic") + " | OPENCLAW_PLATFORM_MESSAGE_NOT_DISPATCHED", False),
        (SENT_IN_VAIN.format("429: Too Many Requests: retry after 5"), False),
        (SENT_IN_VAIN.format("500: Internal Server Error"), False),
        ("Network request for 'sendMessage' failed!", False),
        ("the provider refused the request (400: invalid_request_error)", False),
    ],
)
async def test_the_end_of_an_accepted_run_says_whether_telegram_refused_its_answer(fake, at, message, refused):
    go_on, ends = asyncio.Event(), []

    async def runs(ws, frame):
        await fake.say(ws, frame, payload={"status": "accepted", "runId": "r"})
        await go_on.wait()
        await ws.send_json({"type": "event", "event": "chat", "payload": {}})
        await fake.say(ws, frame, payload={"status": "error"}, error=refusal("UNAVAILABLE", message))

    fake.answer = runs
    accepted = await gatewaycall.call_followed(at(fake.port), {"message": "hi"}, seconds=5, ended=ends.append)
    assert accepted == {"status": "accepted", "runId": "r"}
    assert (ends, fake.open) == ([], 1)
    go_on.set()
    await wait_until(lambda: ends and fake.open == 0)
    assert [gatewaycall.telegram_refused(frame) for frame in ends] == [refused]
    assert len(fake.asked) == 1


@pytest.mark.parametrize("how", ["the gateway goes", "it never ends", "whoever hears it fails"])
async def test_a_run_whose_end_is_not_heard_leaves_no_connection_and_no_second_request(
    fake, at, monkeypatch, caplog, how
):
    monkeypatch.setattr(gatewaycall, "FOLLOW_SECONDS", 0.2 if how == "it never ends" else 30)

    async def runs(ws, frame):
        await fake.say(ws, frame, payload={"status": "accepted"})
        if how == "the gateway goes":
            await ws.close()
        elif how != "it never ends":
            await fake.say(ws, frame, payload={"status": "ok"})

    def ended(frame):
        raise ValueError(SECRET_WORDS)

    fake.answer = runs
    await gatewaycall.call_followed(at(fake.port), {}, seconds=5, ended=ended)
    await wait_until(lambda: fake.open == 0 and not gatewaycall._following)
    assert len(fake.asked) == 1
    assert SECRET_WORDS not in caplog.text


# ---- Core's own calls (app.py) ----
@pytest.fixture
def core_cfg(make_config, short_dir, tmp_path, fake):
    text = with_host(BASE_CONFIG, short_dir / "run" / "adapter.sock", free_port(), model="anthropic/claude-x-1")
    text += f'runtime_dir = "{tmp_path / "runtime"}"\ngateway_port = {fake.port}\n'
    cfg = make_config(text=text)
    token = reference.layout_of(cfg).gateway_token
    token.parent.mkdir(parents=True)
    token.write_text(TOKEN)
    return cfg


class Events(list):
    def log(self, kind, data=None):
        self.append((kind, data))


async def test_the_channel_the_launches_and_the_forgets_go_to_cores_own_gateway(core_cfg, fake):
    async def running(ws, frame):
        rows = [{"key": "agent:m1:telegram:direct:1", "sessionId": "s1"}]
        payload = {"channelAccounts": {"telegram": [{"running": True}]}, "ok": True, "sessions": rows}
        await fake.say(ws, frame, payload=payload)

    fake.answer = running
    assert await app._channel(core_cfg, Events()).running() is True
    assert (await app._agent_rpc(core_cfg)({"message": "hi"}))["ok"] is True
    assert await app._forget_chat(core_cfg)("agent:m1:telegram:direct:1") == ("reset", ("agent:m1:telegram:direct:1",))
    methods = ["channels.status", "agent", "sessions.list", "sessions.reset"]
    assert [method for method, _ in fake.asked] == methods


async def test_core_hears_that_telegram_refused_the_answer_of_a_turn_it_started(core_cfg, fake):
    heard = []

    class Adapter:
        turns = SimpleNamespace(send_refused=heard.append)
        send_ended = staticmethod(lambda run, *, refused: heard.append((run, refused)))

    async def runs(ws, frame):
        await fake.say(ws, frame, payload={"status": "accepted"})
        await fake.say(ws, frame, error=refusal("UNAVAILABLE", SENT_IN_VAIN.format("400: Bad Request: no")))

    fake.answer = runs
    await app._turn_rpc(core_cfg, Adapter())({"message": "hi", "idempotencyKey": "replay-7"})
    await wait_until(lambda: len(heard) == 2)
    assert heard == ["replay-7", ("replay-7", True)]


@pytest.mark.parametrize("fails", [True, False])
async def test_core_hears_that_a_run_it_started_ended_with_an_error(core_cfg, fake, fails):
    """#1018: which may be that its answer did not leave."""
    heard = []

    class Adapter:
        turns = SimpleNamespace(send_refused=lambda run: heard.append("refused"))
        send_ended = staticmethod(lambda run, *, refused: heard.append((run, refused)))
        answer_left = staticmethod(lambda run: heard.append((run, "left")))

    async def runs(ws, frame):
        await fake.say(ws, frame, payload={"status": "accepted"})
        if fails:
            await fake.say(ws, frame, error=refusal("UNAVAILABLE", "the connection broke"))
        else:
            await fake.say(ws, frame, payload={"status": "ok"})

    fake.answer = runs
    await app._turn_rpc(core_cfg, Adapter())({"message": "hi", "idempotencyKey": "replay-7"})
    await wait_until(lambda: not gatewaycall._following)
    assert heard == [("replay-7", False if fails else "left")]


async def test_core_hears_that_the_topic_of_an_answer_it_started_is_gone(core_cfg, fake):
    heard = []

    class Adapter:
        turns = SimpleNamespace(send_refused=lambda run: heard.append("refused"))
        tab_gone = staticmethod(lambda *facts: heard.append(facts))
        send_ended = staticmethod(lambda run, *, refused: heard.append((run, refused)))

    async def runs(ws, frame):
        words = SENT_IN_VAIN.format("400: Bad Request: message thread not found")
        await fake.say(ws, frame, payload={"status": "accepted"})
        await fake.say(ws, frame, error=refusal("UNAVAILABLE", f"{words} | OPENCLAW_PLATFORM_MESSAGE_NOT_DISPATCHED"))

    fake.answer = runs
    call = {"message": "hi", "idempotencyKey": "replay-7", "to": "222222", "threadId": "77"}
    await app._turn_rpc(core_cfg, Adapter())(call)
    await wait_until(lambda: len(heard) == 2)
    assert heard == [("replay-7", 222222, 77), ("replay-7", False)]


async def test_the_notes_search_asks_for_one_agents_notes_whatever_the_score(core_cfg, fake):
    """#627: a piece that holds the line but scores low must not be left out, or it would read as gone."""
    asked = []

    async def answer(ws, frame):
        asked.append(frame["params"])
        await fake.say(ws, frame, payload={"agentId": "m1", "results": []})

    fake.answer = answer
    assert (await app._notes_search(core_cfg)("m1", "- likes tea"))["results"] == []
    assert asked == [{"agentId": "m1", "query": "- likes tea", "maxResults": 20, "minScore": 0}]


async def test_each_kind_of_call_has_its_limit(core_cfg, monkeypatch):
    limits = {}

    def blocking(gateway, method, params, *, seconds):
        limits[method] = seconds
        return {"sessions": [{"key": "agent:m1:telegram:direct:1"}]}

    async def awaited(gateway, method, params, *, seconds, expect_final=False):
        return blocking(gateway, method, params, seconds=seconds)

    monkeypatch.setattr(gatewaycall, "call", awaited)
    monkeypatch.setattr(gatewaycall, "call_blocking", blocking)
    await app._channel(core_cfg, Events()).rpc("channels.status", {})  # the supervisor's loop waits for it
    await app._agent_rpc(core_cfg)({})
    await app._forget_chat(core_cfg)("agent:m1:telegram:direct:1")
    assert limits.pop("sessions.list") == pytest.approx(30.0, abs=1)  # for all pages of it
    assert limits == {"channels.status": 10.0, "agent": 30.0, "sessions.reset": 30.0}
    await app._agent_probes(core_cfg, Events())[0]("agent:main:klepa-probe:ab12", 150.0)
    assert limits["agent"] == 155.0


async def test_a_probe_nobody_answers_is_silence_and_no_refusal(make, core_cfg, fake):  # noqa: F811
    """The gate's own time ends first. The owner reads that the hooks were silent, not that OpenClaw refused."""

    async def silent(ws, frame):
        if frame["method"] != "agent":
            await fake.ok(ws, frame)

    fake.answer = silent
    supervisor, _, _ = make()
    supervisor.agent_probe, supervisor.forget_session = app._agent_probes(core_cfg, Events())
    async with running(supervisor):
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED, timeout=10)
    assert supervisor.reason == "probe"


async def test_a_probes_session_is_deleted_with_those_an_earlier_gate_left(core_cfg, fake):
    """Review of #513: deleted, not reset: that would make the session again. #749: a gate cut short left its run to the
    gateway, and the session stayed. Never one that is running."""
    old, now, runs = (f"agent:m1:klepa-modelprobe:{name}" for name in ("old", "now", "runs"))
    listed = [old, "agent:main:klepa-probe:older", runs, "agent:m1:telegram:direct:1", "agent:main:klepa-job:7"]

    async def answer(ws, frame):
        if frame["method"] != "agent":  # the one that runs gets no answer
            rows = [{"key": key, "sessionId": "s"} for key in listed]
            await fake.say(ws, frame, payload={"ok": True, "sessions": rows})

    fake.answer = answer
    probe, forget = app._agent_probes(core_cfg, None)
    running = asyncio.create_task(probe(runs, 60.0))
    await wait_until(lambda: fake.asked)
    assert await forget(now) is True
    running.cancel()
    changed = [
        (method, params["key"]) for method, params in fake.asked if method.startswith("sessions.") and "key" in params
    ]
    assert changed == [("sessions.delete", key) for key in (now, old, "agent:main:klepa-probe:older")]


async def test_a_probe_that_begins_while_the_sessions_are_listed_keeps_its_own(core_cfg, fake):
    """The last review of #749: a slow gateway lists a session whose probe began after the clean-up did. Its delete
    would end the run, and the gate would fail for a model that was fine."""
    late, begun = "agent:m1:klepa-modelprobe:late", []
    probe, forget = app._agent_probes(core_cfg, None)

    async def answer(ws, frame):
        if frame["method"] == "sessions.list":
            begun.append(asyncio.create_task(probe(late, 60.0)))
            await wait_until(lambda: any(method == "agent" for method, _ in fake.asked))
        if frame["method"] != "agent":
            await fake.say(ws, frame, payload={"ok": True, "sessions": [{"key": late, "sessionId": "s"}]})

    fake.answer = answer
    assert await forget("agent:m1:klepa-modelprobe:ended") is True
    begun[0].cancel()
    assert late not in [params.get("key") for _, params in fake.asked]


async def test_a_probe_waits_for_the_runs_end_and_keeps_the_gateways_words(core_cfg, fake):
    events = Events()
    probe, _ = app._agent_probes(core_cfg, events)

    async def run(ws, frame):
        await fake.say(ws, frame, payload={"status": "accepted"})
        await fake.say(ws, frame, error=refusal("UNAVAILABLE", "agent turn was not durably admitted"))

    fake.answer = run
    with pytest.raises(rt.HostRuntimeError, match=NOT_ADMITTED):
        await probe("agent:main:klepa-probe:ab12", 5.0)
    [(_, params)] = fake.asked
    assert (params["idempotencyKey"], params["deliver"]) == ("ab12", False)
    assert events == []  # the gateway took the call: the gate says how the run went


async def test_a_gateway_that_does_not_let_core_in_says_why_in_the_log_of_events(core_cfg, fake):
    """Else the owner reads only that the gate's probe failed."""
    events = Events()
    probe, _ = app._agent_probes(core_cfg, events)
    fake.connects = [refusal("INVALID_REQUEST", "no", details={"code": "PROTOCOL_MISMATCH"})]
    with pytest.raises(GatewayCallError):
        await probe("agent:main:klepa-probe:ab12", 5.0)
    assert events == [("probe_not_sent", {"code": "PROTOCOL_MISMATCH"})]


def test_an_event_has_a_failures_kind_and_code_and_never_its_text():
    failed = GatewayCallError("agent", "INVALID_REQUEST", SECRET_WORDS, sent=True)
    assert gatewaycall.failure(failed) == {"error": "GatewayCallError", "code": "INVALID_REQUEST"}
    assert gatewaycall.failure(RuntimeError(SECRET_WORDS)) == {"error": "RuntimeError"}


@pytest.mark.parametrize("words", ["/new passport", "/reset", " /NEW\nphoto", "\ufeff/new x", "/new\ufeffx"])
def test_a_turn_core_starts_never_begins_with_openclaws_command(words):
    """#756: a file's turn begins with its caption, and OpenClaw would reset the person's conversation."""
    row = {"chat_id": MEMBER}
    said = turn_params(row, None, Agents(), words, "replay-1")["message"]
    assert not re.match(r"[\s\ufeff]*/(new|reset)", said, re.IGNORECASE)
    assert said.endswith(words)
    for plain in ("/newspaper", "a /new one", "the lease"):
        assert turn_params(row, None, Agents(), plain, "replay-1")["message"] == plain
