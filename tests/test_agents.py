"""#494: each member's turns run on their own OpenClaw agent; everything else stays on main."""

from klepa_core.config import Member
from klepa_core.host.agents import MAIN, Agents

A = Member("p-a", 111, "A", "member")
B = Member("p-b", 222, "B", "member")


def test_a_member_chat_keys_on_its_agent():
    agents = Agents.of_members([A, B], {"p-a": 1, "p-b": 4})
    assert agents.of(111) == "m1"
    assert agents.person_key(111) == "agent:m1:telegram:direct:111"
    assert agents.person_key(222, 7) == "agent:m4:telegram:direct:222:thread:222:7"
    assert agents.person_key(333) == "agent:main:telegram:direct:333"  # no member: main, as before


def test_a_reminders_words_run_on_the_recipients_agent():
    agents = Agents.of_members([A, B], {"p-a": 1, "p-b": 4})
    assert agents.say_key(9, "p-b") == "agent:m4:klepa-say:9"
    assert agents.say_key(9, None) == "agent:main:klepa-say:9"


def test_a_member_without_an_index_stays_on_main():
    agents = Agents.of_members([A, B], {"p-a": 1})
    assert agents.of(222) == MAIN
    assert Agents().of(111) == MAIN
