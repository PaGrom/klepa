"""Klepa looks around by herself (#638; docs/architecture.md: The rounds).

Twice a day Core looks at what is near for one person, and a run of its own may tell them one thing, or nothing.
"""

ROUNDS = False  # off everywhere until the exam's numbers are in (#638): no agent, no tool, no run
# Core's tools that nobody but the rounds' agent is shown: what the small steps answer with, and those of a look alone
TOOLS = (
    "places", "pick", "when_it_matters", "questions", "remembered", "ask_outside", "bring", "leave", "look_again",
)  # fmt: skip
# and those of a person's turn that a look has too, each in a way of its own (box.py)
BOX = ("matters", "recall", "search", "get", "module")
NOT_A_ROUND = "NOT IN (SELECT run_id FROM round WHERE run_id IS NOT NULL)"  # SQL, after a `run_id`
