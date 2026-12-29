"""#638: the rounds' small steps run on an agent of their own, and with the mode off nothing knows of it."""

from dataclasses import replace

import pytest

from helpers import BASE_CONFIG, HOST_KEY, channel_host, host_peers
from klepa_core import rounds
from klepa_core.host import reference as ref
from klepa_core.host import sessions
from klepa_core.host.agents import CORES, MAIN, ROUNDS_AGENT, Agents
from klepa_core.host.instruction import BACKGROUND_TOOLS
from klepa_core.host.queue import HostQueue
from klepa_core.host.runkind import RunKind, run_kind
from klepa_core.host.turns import TurnRegistry, job_key, rounds_key
from klepa_core.host.websearch import WEB_SEARCH


@pytest.fixture
def cfg(make_config, short_dir):
    text = f'\n[host]\nsocket = "{short_dir / "run" / "adapter.sock"}"\nmodel = "anthropic/claude-x-1"\n'
    return make_config(text=channel_host(BASE_CONFIG + text))


@pytest.fixture
def settings(cfg):
    return ref.settings_of(cfg, indexes={"owner": 1, "member": 2}), ref.layout_of(cfg)


def table(settings, on):
    return ref.table(replace(settings[0], rounds=on), settings[1])


def test_it_is_off():
    assert rounds.ROUNDS is False


def test_the_settings_follow_the_switch(cfg, monkeypatch):
    assert ref.settings_of(cfg).rounds is False
    monkeypatch.setattr(rounds, "ROUNDS", True)
    assert ref.settings_of(cfg).rounds is True


def test_off_there_is_no_agent_and_no_tool_of_theirs(settings):
    off = table(settings, False)
    assert ROUNDS_AGENT not in off["agents.entries"]
    assert not [name for name in off["tools.alsoAllow"] if name.removeprefix("klepa__") in rounds.TOOLS]


def test_on_their_agent_has_their_tools_alone_and_every_other_agent_what_it_had(settings):
    off, on = table(settings, False), table(settings, True)
    entry = on["agents.entries"].pop(ROUNDS_AGENT)
    assert on["agents.entries"] == off["agents.entries"]  # to the byte: who is not of it sees nothing of it
    names = [f"klepa__{name}" for name in rounds.TOOLS]
    assert entry["tools"]["alsoAllow"] == [*names, *(f"klepa__{name}" for name in rounds.BOX)]
    assert not set(names) & BACKGROUND_TOOLS
    assert entry["memory"] == {"search": {"enabled": False}}
    assert entry["workspace"] == str(ref.agent_workspace(settings[1], ROUNDS_AGENT))
    assert entry["workspace"] not in {one["workspace"] for one in on["agents.entries"].values()}
    assert set(on["tools.alsoAllow"]) - set(off["tools.alsoAllow"]) == set(names)
    assert set(on["gateway.tools.deny"]) - set(off["gateway.tools.deny"]) == set(names)
    changed = {key for key in on if on[key] != off.get(key)}
    assert changed == {"tools.alsoAllow", "gateway.tools.deny"}  # and nothing else of the gateway's


def test_their_agent_is_shown_the_web_search_where_somebody_has_it(settings):
    searching = replace(settings[0], search_agents=("m1",)), settings[1]
    off, on = table(searching, False), table(searching, True)
    assert WEB_SEARCH in on["agents.entries"].pop(ROUNDS_AGENT)["tools"]["alsoAllow"]
    assert on["agents.entries"] == off["agents.entries"]


def test_without_agents_of_the_members_main_keeps_its_own_list(settings):
    alone = replace(settings[0], member_agents=()), settings[1]
    off, on = table(alone, False), table(alone, True)
    assert on["agents.entries"][MAIN]["tools"] == {"alsoAllow": off["tools.alsoAllow"]}


def test_its_runs_are_cores_and_never_a_persons():
    assert run_kind(rounds_key(7), "job-7", probes=frozenset()) is RunKind.CORE
    assert {MAIN, ROUNDS_AGENT} == CORES
    assert ROUNDS_AGENT not in Agents.of_members([], {}).by_chat.values()


def test_a_small_steps_session_is_on_their_agent_and_every_other_jobs_on_main(core_db):
    _, conn, _ = core_db
    turns = TurnRegistry(conn, HostQueue(conn, None, {}, host_peers(HOST_KEY)))
    assert turns.job_session(7) == job_key(7) == "agent:main:klepa-job:7"
    turns.is_round = lambda message: message == 7
    assert turns.job_session(7) == "agent:rounds:klepa-job:7"
    assert turns.job_session(8) == job_key(8)


def test_their_sessions_go_with_every_other_jobs():
    assert rounds_key(7).startswith(sessions.JOB_SESSIONS)
    assert job_key(7).startswith(sessions.JOB_SESSIONS)
    assert not "agent:m1:klepa-say:7".startswith(sessions.JOB_SESSIONS)
