"""Klepa looks around by herself (#638; docs/architecture.md: The rounds).

Twice a day Core looks at what is near for one person, and a run of its own may tell them one thing, or nothing.
"""

ROUNDS = False  # off everywhere until the exam's numbers are in (#638): no agent, no tool, no run
TOOLS = ("pick", "when_it_matters")  # what their small steps answer with
