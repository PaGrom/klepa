"""#638: the small steps as the reader runs them, on the person's own reader peer, and what their turns may do."""

import asyncio

import pytest

from helpers import HOST_KEY, OWNER, host_peers, reader_of
from klepa_core import rounds
from klepa_core.events import EventLog
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.host.queue import HostQueue
from klepa_core.host.reader import Reader
from klepa_core.host.round_tools import ROUND_TOOLS
from klepa_core.host.tools import TOOLS, ToolBox, ToolRefused
from klepa_core.host.turns import TurnRegistry, job_key, rounds_key
from klepa_core.rounds.pick import Picking
from klepa_core.rounds.picture import Pictures
from klepa_core.rounds.steps import Steps
from klepa_core.rounds.when import When
from rounds_home import CHATS, NAMES, ZONE, Home, at
from test_reader import Alerts, Gate, Resets
from test_tools import KEY, issue, signed


class Work(Home):
    def __init__(self, core_db, tmp_path):
        super().__init__(core_db, tmp_path)
        events = EventLog(self.conn)
        self.pictures = Pictures(self.own, self.days, self.week, ZONE, clock=self.clock)
        self.when = When(self.own, self.days, ZONE, self.limit, events, clock=self.clock)
        self.pick = Picking(self.pictures, self.when.words, events, clock=self.clock)
        self.pictures.places.next = lambda served: None  # the step before it: test_rounds_places
        self.steps = Steps(self.pick, self.when)
        self.queue = HostQueue(self.conn, self.journal, self.cfg.members_by_telegram_id(), host_peers(HOST_KEY),
                               clock=self.clock)  # fmt: skip
        self.turns = TurnRegistry(self.conn, self.queue, clock=self.clock)
        self.gate, self.resets, self.taken = Gate(), Resets(), True
        self.reader = Reader(self.conn, self.queue, self.gate, self.resets, self.launch, events, alerts=Alerts(),
                             clock=self.clock)  # fmt: skip
        self.reader.steps = self.steps
        self.queue.step_text, self.turns.is_round = self.steps.text, self.steps.is_step
        self.box = ToolBox(self.conn, KEY, {chat: who for who, chat in CHATS.items()}, NAMES, clock=self.clock)
        self.box.readers = {reader_of(f"personal:{who}"): f"personal:{who}" for who in CHATS}
        self.box.steps = self.steps
        self.box.tools |= {tool.name: tool for tool in ROUND_TOOLS}
        self.launches = []
        self.calls = 0

    async def limit(self):
        return 10.0

    async def launch(self, message):
        self.launches.append((self.turns.job_session(message), self.queue.background_text(message)))
        return self.taken

    def step(self):
        asyncio.run(self.reader.step())
        return self.reader.current

    def reply(self, ok=True, kind=None):
        self.reader.on_reply(self.reader.current.message_id, ok, kind)
        return self.step()

    def call(self, tool, params):
        """The current step's turn calls this tool."""
        self.calls += 1
        current, run = self.reader.current, f"job-{self.reader.current.message_id}"
        self.conn.execute(
            "INSERT OR IGNORE INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at, host_message_id, "
            "registered_at, expires_at) VALUES (?, 'boot', ?, ?, ?, ?, ?, ?)",
            (run, current.peer, current.peer, self.now[0], current.message_id, self.now[0], self.now[0] + 600),
        )
        return self.box.call(tool, signed(tool, params, run, f"call_{self.calls}"))

    def round(self):
        self.plan("trip to Lisbon with Nora", "2027-01-14")
        self.fact("Some day I want to hear fado live in Lisbon", days_ago=60)
        self.conn.execute(
            "INSERT INTO round(person_id, slot, state, queued_at) VALUES ('owner', 'a', 'queued', ?)", (self.now[0],)
        )

    def night(self):
        self.now[0] = at("2026-12-29 04:35")
        self.conn.execute("INSERT INTO round_pref(person_id, on_since) VALUES ('owner', 1)")
        self.fact("My passport runs out in March", days_ago=20)
        assert asyncio.run(self.when.tick()) == 1


@pytest.fixture
def work(core_db, tmp_path):
    return Work(core_db, tmp_path)


def test_a_pick_runs_on_the_persons_own_reader_and_the_rounds_agent(work):
    work.round()
    current = work.step()
    assert (current.kind, current.peer) == ("pick", reader_of("personal:owner"))
    ((session, text),) = work.launches
    assert session == rounds_key(current.message_id) != job_key(current.message_id)
    assert "r1 (2026-10-29): Some day I want to hear fado live in Lisbon" in text
    assert work.reader.current_kind(current.peer, current.message_id) == "pick"
    assert work.call("pick", {"lines": "1: 1"}) == {"status": "noted", "pairs": 1}
    assert work.reply() is None
    assert len(work.pick.picked(1)) == 1
    assert work.resets.calls == [current.peer]  # its session goes before anything else is issued


def test_the_when_words_run_the_same_way(work):
    work.night()
    current = work.step()
    assert (current.kind, current.peer) == ("when", reader_of("personal:owner"))
    assert work.launches == [(rounds_key(current.message_id), "1. My passport runs out in March")]
    assert work.call("when_it_matters", {"lines": "1: trip, flight"}) == {"status": "all noted"}
    assert work.reply() is None
    assert list(work.when.words("owner").values()) == ["trip, flight"]


@pytest.mark.parametrize(("tool", "params"), [("recall", {"query": "x"}), ("when_it_matters", {"lines": "1: a"})])
def test_a_step_may_only_give_its_own_answer(work, tool, params):
    work.round()
    work.step()
    with pytest.raises(ToolRefused, match="this step may only answer with pick"):
        work.call(tool, params)


@pytest.mark.parametrize("tool", rounds.TOOLS)
def test_nobody_else_s_turn_calls_them(work, tool):
    issue(work.conn, OWNER, "run-1", expires=work.now[0] + 600)
    with pytest.raises(ToolRefused, match="only a step of the rounds"):
        work.box.call(tool, signed(tool, {"lines": "1: 1"}, "run-1", "call_1"))


def test_a_step_that_is_over_may_do_nothing(work):
    work.round()
    current = work.step()
    run = f"job-{current.message_id}"
    work.call("pick", {"lines": "-"})
    work.reply()
    with pytest.raises(ToolRefused, match="over"):
        work.box.call("pick", signed("pick", {"lines": "1: 1"}, run, "call_9"))


def test_a_pick_that_takes_too_long_is_over(work):
    work.round()
    work.step()
    work.reader.current.running_seconds = 59.0
    assert work.step() is not None
    work.reader.current.running_seconds = 60.0
    assert work.step() is None
    assert work.conn.execute("SELECT state, near_sha FROM round").fetchone()[:] == ("queued", "failed")


def test_one_the_gateway_does_not_take_costs_a_pick_and_not_the_night(work):
    work.taken = False
    work.night()
    assert work.step() is None
    assert work.conn.execute("SELECT state FROM when_run").fetchone()[0] == "queued"
    work.now[0] += 3600
    work.taken = True
    assert work.step().kind == "when"


def test_a_usage_limit_pauses_every_background_run(work):
    work.night()
    work.step()
    work.reply(ok=False, kind="rate_limit")
    assert work.reader._busy_until > work.now[0]
    assert work.conn.execute("SELECT state FROM when_run").fetchone()[0] == "queued"


def test_a_restart_retires_the_messages_and_begins_anew(work):
    work.round()
    old = work.step().message_id
    again = Reader(work.conn, work.queue, work.gate, work.resets, work.launch, EventLog(work.conn), clock=work.clock)
    again.steps = work.steps
    again.recover()
    assert work.conn.execute("SELECT answered_at FROM host_message WHERE id = ?", (old,)).fetchone()[0] is not None
    asyncio.run(again.step())
    assert again.current.kind == "pick"
    assert again.current.message_id != old


def test_a_member_without_a_reader_costs_nobody_else_anything(work):
    work.round()
    work.queue.peers.reader_peers = lambda: {reader_of("shared"): "shared"}  # a member removed since
    assert work.step() is None
    assert work.conn.execute("SELECT state, near_sha FROM round").fetchone()[:] == ("queued", None)


def test_with_the_mode_off_there_is_neither_step_nor_tool(work):
    names = {tool.name for tool in ROUND_TOOLS}
    assert names == set(rounds.TOOLS)
    assert not names & {tool.name for tool in TOOLS}
    work.round()
    work.reader.steps = None
    assert work.step() is None


def test_each_step_has_an_instruction_of_its_own_and_one_tool(work):
    for queue, tool in ((work.round, "pick"), (work.night, "when_it_matters")):
        queue()
        message = work.step().message_id
        told = work.steps.told(message, "job-1")
        assert told.tools == [f"klepa__{tool}"]  # as the gateway names it, or it lets no call through
        assert told.tools[0] in told.instruction
        assert told.counted is False
        work.reply()
        assert work.steps.told(message, "job-1") is None  # it is over
        work.conn.execute("DELETE FROM round")


def test_the_app_connects_them_where_there_is_a_reader(work, monkeypatch, tmp_path):
    from types import SimpleNamespace

    from klepa_core import app
    from klepa_core.host import gateway

    monkeypatch.setattr(app, "_own_gateway", lambda cfg: None)
    work.reader.steps = work.box.steps = work.queue.step_text = work.turns.is_round = None
    work.box.tools = {tool.name: tool for tool in TOOLS}
    work.box.messages, work.box.days = work.messages, work.days
    host = SimpleNamespace(
        reader=work.reader,
        tools=work.box,
        queue=work.queue,
        supervisor=None,
        adapter=SimpleNamespace(turns=work.turns, masks=None, searches=None, searchers=()),
    )
    work.box.knowledge, work.box.reactions = work.knowledge, SimpleNamespace(on_find=None)
    given = (work.week, Outbox(work.conn, None, None), EventLog(work.conn))
    parts = app._rounds(work.cfg, work.conn, host, *given)
    assert [name for name, _ in parts.loops] == ["when_words", "rounds", "round_clean", "round_clean_sessions"]
    assert work.reader.steps.look.sending.still is work.reader.steps.look.still
    assert work.box.reactions.on_find == work.reader.steps.look.sending.buttons.reacted  # #1255
    assert work.reader.steps.look.against == dict(parts.loops)["rounds"].args[0].against  # the clock's
    assert work.turns.is_clean == work.reader.steps.is_clean
    assert work.reader.steps is work.box.steps is not None
    assert set(rounds.TOOLS) < set(work.box.tools)
    assert work.box.finds is not None
    assert b"when_it_matters" in gateway._core_tools()  # the gateway starts anew when they come
    for reader, days in ((None, 1), (1, None)):
        there = SimpleNamespace(reader=reader, tools=SimpleNamespace(days=days))
        assert app._rounds(work.cfg, work.conn, there, *given) is None
    assert app._rounds(work.cfg, work.conn, None, *given) is None
